from __future__ import annotations

import argparse
import json
import secrets
import shutil
import sys
from pathlib import Path

import uvicorn

from . import __version__
from .agent_tools import build_tool_surface, create_tool_packs
from .config import load_config
from .process_utils import resolve_powershell


def _cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.dir).resolve()
    cfg_dst = root / "config.local.yaml"
    cfg_src = root / "config.example.yaml"
    if not cfg_dst.exists() and cfg_src.exists():
        shutil.copyfile(cfg_src, cfg_dst)
        print(f"[init] created {cfg_dst}")
    else:
        print(f"[init] kept {cfg_dst}")
    secrets_path = root / "secrets.local.json"
    if not secrets_path.exists() or args.rotate_secrets:
        payload = {
            "oauth_admin_pin": secrets.token_urlsafe(12),
            "oauth_jwt_secret": secrets.token_hex(32),
        }
        secrets_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"[init] wrote {secrets_path}")
        print(f"[init] OAuth PIN: {payload['oauth_admin_pin']}")
    else:
        print(f"[init] kept {secrets_path}")
    print("[init] edit policy.default_workspace and tunnel.mode, then run: win-mcp-guard serve")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from .mcp_server import create_guard_app
    from .runtime import GuardRuntime

    cfg = load_config(args.config)
    runtime = GuardRuntime(cfg)
    app = create_guard_app(runtime)
    if cfg.server.console_enabled:
        print(f"[serve] console: http://{cfg.server.listen_host}:{cfg.server.listen_port}/ui#token={runtime.local_ui_token}")
    else:
        print(f"[serve] local approval API token: {runtime.local_ui_token}")
    uvicorn.run(app, host=cfg.server.listen_host, port=cfg.server.listen_port, log_level=args.log_level)
    return 0


def _cmd_tray(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    from .tray import GuardTrayApplication

    GuardTrayApplication(cfg).run(show_monitor_on_start=not args.minimized)
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    packs = create_tool_packs(cfg)
    schemas, _specs, _pack_map = build_tool_surface(cfg, *packs)
    shell_error = ""
    shell = ""
    try:
        shell, shell_name = resolve_powershell(cfg.agent.allow_windows_powershell_5_1)
        shell = f"{shell_name}: {shell}"
    except Exception as exc:
        shell_error = str(exc)
    report = {
        "version": __version__,
        "config_base_dir": str(cfg.base_dir),
        "workspace": str(cfg.workspace),
        "server_mode": cfg.server.mode,
        "upstream_url": cfg.server.upstream_url if cfg.server.mode == "proxy" else None,
        "mode": cfg.policy.mode,
        "listen": f"http://{cfg.server.listen_host}:{cfg.server.listen_port}",
        "tunnel_mode": cfg.tunnel.mode,
        "oauth_enabled": cfg.oauth.enabled,
        "tool_count": len(schemas),
        "tools": [schema["name"] for schema in schemas],
        "shell": shell or None,
        "shell_error": shell_error or None,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="win-mcp-guard", description="Windows MCP bridge for web AI agents")
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init", help="create config and OAuth secrets")
    p_init.add_argument("--dir", default=".")
    p_init.add_argument("--rotate-secrets", action="store_true")
    p_init.set_defaults(func=_cmd_init)
    p_serve = sub.add_parser("serve", help="run the standalone MCP server")
    p_serve.add_argument("-c", "--config", default=None)
    p_serve.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    p_serve.set_defaults(func=_cmd_serve)
    p_tray = sub.add_parser("tray", help="run the system tray and local console")
    p_tray.add_argument("-c", "--config", default=None)
    p_tray.add_argument("--minimized", action="store_true")
    p_tray.set_defaults(func=_cmd_tray)
    p_check = sub.add_parser("check", help="validate config, tools, OAuth, and PowerShell")
    p_check.add_argument("-c", "--config", default=None)
    p_check.set_defaults(func=_cmd_check)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
