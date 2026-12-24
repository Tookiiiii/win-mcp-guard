from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import sys
from pathlib import Path

import httpx
import uvicorn

from . import __version__
from .approval import ApprovalRequest, show_tk_approval_dialog
from .config import load_config
from .everything import EverythingClient
from .mcp_server import create_guard_app
from .native_tools import send_windows_toast
from .oauth import OAuthServer
from .policy import PolicyEngine
from .proxy import GuardRuntime
from .supervisor import ProcessSupervisor
from .tools_builtin import BuiltinToolset
from .tray import GuardTrayApplication


_PLACEHOLDER_WORKSPACE = r"C:\\Users\\YOUR_USER\\Desktop\\workspace"


def _resolve_init_workspace(explicit: str | None = None) -> Path:
    if explicit and explicit.strip():
        return Path(explicit).expanduser().resolve()
    home = Path.home()
    desktop = home / "Desktop"
    if desktop.is_dir():
        return (desktop / "workspace").resolve()
    return (home / "workspace").resolve()


def _copy_template_with_workspace(src: Path, dst: Path, workspace: Path) -> None:
    yaml_escaped = str(workspace).replace("\\", "\\\\")
    raw = src.read_text(encoding="utf-8")
    rendered = raw.replace(_PLACEHOLDER_WORKSPACE, yaml_escaped)
    dst.write_text(rendered, encoding="utf-8")


def _cmd_init(args: argparse.Namespace) -> int:
    cfg_arg = getattr(args, "config", None)
    if cfg_arg:
        cfg_dst = Path(cfg_arg).expanduser().resolve()
        root = cfg_dst.parent
    else:
        root = Path(args.dir).resolve()
        cfg_dst = root / "config.local.yaml"
    prof_dst = root / "profile.local.yaml"
    sec_dst = root / "secrets.local.json"

    cfg_src = root / "config.example.yaml"
    prof_src = root / "profile.example.yaml"

    ws_dir = _resolve_init_workspace(getattr(args, "workspace", None))
    try:
        ws_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    if not cfg_dst.exists() and cfg_src.exists():
        _copy_template_with_workspace(cfg_src, cfg_dst, ws_dir)
        print(f"[init] Created {cfg_dst} (default workspace: {ws_dir})")
    else:
        print(f"[init] Kept existing {cfg_dst}")

    if not prof_dst.exists() and prof_src.exists():
        _copy_template_with_workspace(prof_src, prof_dst, ws_dir)
        print(f"[init] Created {prof_dst}")
    else:
        print(f"[init] Kept existing {prof_dst}")

    if not sec_dst.exists() or args.rotate_secrets:
        pin = secrets.token_urlsafe(12)
        jwt_secret = secrets.token_hex(32)
        sec_dst.write_text(
            json.dumps({"oauth_admin_pin": pin, "oauth_jwt_secret": jwt_secret}, indent=2) + "\n",
            encoding="utf-8",
        )
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                os.chmod(sec_dst, 0o600)
        print(f"[init] Generated fresh OAuth secrets at {sec_dst}")
        print(f"[init] OAUTH_ADMIN_PIN = {pin}  (keep private! Used when linking Gemini Web)")
    else:
        print(f"[init] Kept existing {sec_dst} (pass --rotate-secrets to regenerate)")

    print("\nNext steps:")
    print(f"  1. Edit {cfg_dst} to set your writable_roots & tunnel mode ('quick' needs no domain!).")
    print("  2. Run: win-mcp-guard tray --config config.local.yaml")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    runtime = GuardRuntime(cfg)
    supervisor = ProcessSupervisor(runtime)
    app = create_guard_app(
        runtime,
        get_public_mcp_url=(lambda: (supervisor.active_public_url + "/mcp") if supervisor.active_public_url else ""),
        on_reconnect_tunnel=(
            (lambda: supervisor.reconnect_tunnel(reason="控制台手动重连隧道"))
            if supervisor.manages_tunnel
            else None
        ),
    )
    if supervisor.enabled:
        supervisor.start_all()
    try:
        uvicorn.run(
            app,
            host=cfg.server.listen_host,
            port=cfg.server.listen_port,
            log_level=args.log_level,
        )
    finally:
        supervisor.stop_all()
    return 0


def _cmd_tray(args: argparse.Namespace) -> int:
    import traceback

    cfg = load_config(args.config)
    # Under Windows pythonw.exe, sys.stdout/sys.stderr are None, which crashes libraries
    # calling .isatty() or .write(). Redirect them cleanly to logs/tray_stdio.log.
    if sys.stdout is None or sys.stderr is None:
        stdio_log = cfg.resolve_local_path("logs/tray_stdio.log")
        stdio_log.parent.mkdir(parents=True, exist_ok=True)
        fh = stdio_log.open("a", encoding="utf-8", errors="replace")
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh
    try:
        tray_app = GuardTrayApplication(cfg)
        tray_app.run(show_monitor_on_start=not args.minimized)
    except Exception:
        crash_log = cfg.resolve_local_path("logs/tray_crash.log")
        crash_log.parent.mkdir(parents=True, exist_ok=True)
        crash_log.write_text(traceback.format_exc(), encoding="utf-8")
        raise
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    runtime = GuardRuntime(cfg)
    toolset: BuiltinToolset | None = None
    try:
        ev = EverythingClient(cfg.native_tools.everything, runtime.policy)
        ev_res = ev.search(query=args.query, max_results=3)

        report: dict[str, object] = {
            "version": __version__,
            "server_mode": cfg.server.mode,
            "config_base_dir": str(cfg.base_dir),
            "listen": f"http://{cfg.server.listen_host}:{cfg.server.listen_port}",
            "public_base_url": cfg.server.public_base_url,
            "tunnel_mode": cfg.tunnel.mode,
            "policy_mode": runtime.policy.mode,
            "default_workspace": str(runtime.policy.default_workspace),
            "writable_roots": [str(p) for p in runtime.policy.writable_roots],
            "everything_check": ev_res,
        }

        if cfg.server.mode == "standalone":
            secrets_path = cfg.resolve_local_path(cfg.oauth.secrets_file)
            toolset = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
            schemas = toolset.tool_schemas()
            from .tools_builtin import _resolve_host_python

            report["oauth_enabled"] = cfg.oauth.enabled
            report["oauth_secrets_file_exists"] = secrets_path.exists()
            report["host_python"] = _resolve_host_python(cfg.native_tools.python_executable)
            report["builtin_tool_count"] = len(schemas)
            report["builtin_tools"] = [s["name"] for s in schemas]
        else:
            upstream_ok = False
            try:
                r = httpx.get(cfg.server.upstream_url.rstrip("/") + "/healthz", timeout=2.0, trust_env=False)
                upstream_ok = r.status_code == 200
            except httpx.HTTPError:
                upstream_ok = False
            report["upstream"] = cfg.server.upstream_url
            report["upstream_healthz_ok"] = upstream_ok

        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    finally:
        if toolset is not None:
            toolset.close()
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()


def _cmd_test_dialog(_args: argparse.Namespace) -> int:
    req = ApprovalRequest(
        request_id="cli-test",
        tool_name="file_delete",
        risk="high",
        rule_id="file_delete_approval",
        reason="Manual UI preview — no real file will be deleted.",
        summary="file_delete(C:\\temp\\example.txt, recursive=False)",
        arguments_preview='{\n  "path": "C:\\\\temp\\\\example.txt",\n  "recursive": false\n}',
        timeout_s=30,
        allow_session_option=True,
    )
    res = show_tk_approval_dialog(req)
    print(json.dumps({"outcome": res.outcome, "comment": res.comment}, ensure_ascii=False))
    return 0


def _cmd_test_toast(args: argparse.Namespace) -> int:
    res = send_windows_toast(args.title, args.message, level=args.level)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def _cmd_update(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    runtime = GuardRuntime(cfg)
    try:
        if args.check:
            res = runtime.updater.check_for_updates(force=True, notify=False)
        else:
            res = runtime.updater.apply_update()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    finally:
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="win-mcp-guard",
        description="Standalone Windows MCP Bridge & Security Guardian for remote AI agents (Gemini Web Task Mode, ChatGPT, Claude).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Generate config.local.yaml, profile.local.yaml, and random OAuth PIN/JWT secrets.")
    p_init.add_argument("--dir", default=".", help="Target project directory.")
    p_init.add_argument("-c", "--config", type=str, default=None, help="Optional target config file path (defaults to <dir>/config.local.yaml).")
    p_init.add_argument("--workspace", default=None, help="Default writable workspace path (defaults to your Desktop\\workspace).")
    p_init.add_argument("--rotate-secrets", action="store_true", help="Regenerate OAuth PIN and JWT secret.")
    p_init.set_defaults(func=_cmd_init)

    p_tray = sub.add_parser("tray", help="Launch System Tray Guardian + Live Monitor + Standalone MCP Server + Tunnel.")
    p_tray.add_argument("-c", "--config", type=str, default=None, help="Path to YAML config file.")
    p_tray.add_argument("--minimized", action="store_true", help="Start minimized to system tray.")
    p_tray.set_defaults(func=_cmd_tray)

    p_serve = sub.add_parser("serve", help="Run headless MCP Server (uses subprocess popups for HITL).")
    p_serve.add_argument("-c", "--config", type=str, default=None, help="Path to YAML config file.")
    p_serve.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    p_serve.set_defaults(func=_cmd_serve)

    p_check = sub.add_parser("check", help="Run diagnostics on config, OAuth, tools, and Everything search.")
    p_check.add_argument("-c", "--config", type=str, default=None, help="Path to YAML config file.")
    p_check.add_argument("--query", default="README", help="Sample query for Everything search check.")
    p_check.set_defaults(func=_cmd_check)

    p_dlg = sub.add_parser("test-dialog", help="Preview the native Windows HITL approval dialog.")
    p_dlg.set_defaults(func=_cmd_test_dialog)

    p_toast = sub.add_parser("test-toast", help="Send a test Windows Toast notification.")
    p_toast.add_argument("--title", default="WinMCP Guard 已就绪")
    p_toast.add_argument("--message", default="独立完全体 MCP 服务端与桌面通知通道工作正常！")
    p_toast.add_argument("--level", default="success", choices=["info", "success", "warning", "urgent"])
    p_toast.set_defaults(func=_cmd_test_toast)

    p_upd = sub.add_parser("update", help="Check for or apply a WinMCP Guard update from GitHub Releases.")
    p_upd.add_argument("-c", "--config", type=str, default=None, help="Path to YAML config file.")
    p_upd.add_argument("--check", action="store_true", help="Only check for updates without applying.")
    p_upd.set_defaults(func=_cmd_update)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
