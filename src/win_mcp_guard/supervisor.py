from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from .proxy import GuardRuntime

_QUICK_TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def _kill_process_tree(pid: int) -> None:
    if pid <= 0:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _find_cloudflared(configured: str | None) -> str | None:
    if configured and Path(configured).exists():
        return configured
    found = shutil.which("cloudflared") or shutil.which("cloudflared.exe")
    if found:
        return found
    for candidate in (
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return None


class ProcessSupervisor:
    """Manages Cloudflare Tunnel (named or zero-domain quick tunnel) and optional proxy upstream."""

    def __init__(self, runtime: GuardRuntime):
        self._runtime = runtime
        self._cfg = runtime.config
        self._sup_cfg = runtime.config.supervisor
        self._tun_cfg = runtime.config.tunnel
        self._lock = threading.RLock()
        self._lsm_proc: subprocess.Popen[bytes] | None = None
        self._cf_proc: subprocess.Popen[bytes] | None = None
        self._log_handles: list[object] = []
        self._active_tunnel_url: str | None = (
            self._cfg.server.public_base_url.rstrip("/")
            if self._cfg.server.public_base_url
            else None
        )

    @property
    def manages_tunnel(self) -> bool:
        if self._cfg.server.mode == "standalone":
            return self._tun_cfg.mode in {"named", "quick"}
        return bool(self._sup_cfg.manage_cloudflared)

    @property
    def manages_upstream(self) -> bool:
        return self._cfg.server.mode == "proxy" and bool(self._sup_cfg.manage_upstream)

    @property
    def enabled(self) -> bool:
        return self.manages_tunnel or self.manages_upstream

    @property
    def active_public_url(self) -> str | None:
        with self._lock:
            return self._active_tunnel_url

    def _close_logs(self) -> None:
        for h in self._log_handles:
            try:
                h.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        self._log_handles.clear()

    def _sync_public_url(self, url: str | None) -> None:
        clean = url.rstrip("/") if url else None
        with self._lock:
            self._active_tunnel_url = clean
        oauth = getattr(self._runtime, "oauth", None)
        if oauth is not None and clean:
            oauth.set_public_base_url(clean)
        self._runtime._notify_status()

    # ---------- Standalone / Proxy Cloudflare Tunnel ----------

    def start_tunnel(self) -> bool:
        if not self.manages_tunnel:
            return True

        mode = self._tun_cfg.mode if self._cfg.server.mode == "standalone" else "named"
        cf_exe_hint = self._tun_cfg.cloudflared_exe or self._sup_cfg.cloudflared_exe
        cf_cfg_path = self._tun_cfg.cloudflared_config or self._sup_cfg.cloudflared_config
        proto = self._tun_cfg.protocol or self._sup_cfg.cloudflared_protocol or "http2"

        cf_exe = _find_cloudflared(cf_exe_hint)
        if not cf_exe:
            self._runtime.event_bus.emit(
                kind="system",
                tool="tunnel",
                outcome="error",
                risk="high",
                summary="cloudflared.exe not found (install Cloudflare Tunnel or set tunnel.mode='none')",
            )
            return False

        logs_dir = self._cfg.resolve_local_path("logs")
        logs_dir.mkdir(parents=True, exist_ok=True)
        out_path = logs_dir / "cloudflared.out.log"
        err_path = logs_dir / "cloudflared.err.log"

        with self._lock:
            self.stop_cloudflared()
            if mode == "named":
                if not cf_cfg_path or not Path(cf_cfg_path).exists():
                    self._runtime.event_bus.emit(
                        kind="system",
                        tool="tunnel",
                        outcome="error",
                        risk="high",
                        summary=f"Named tunnel config not found: {cf_cfg_path}",
                    )
                    return False
                cmd = [cf_exe, "tunnel", "--config", str(cf_cfg_path)]
                if proto:
                    cmd += ["--protocol", proto]
                cmd += ["--no-autoupdate", "run"]
            else:
                local_target = f"http://{self._cfg.server.listen_host}:{self._cfg.server.listen_port}"
                cmd = [cf_exe, "tunnel", "--url", local_target]
                if proto:
                    cmd += ["--protocol", proto]
                cmd += ["--no-autoupdate"]

            out_f = out_path.open("wb")
            err_f = err_path.open("wb")
            self._log_handles.extend([out_f, err_f])

            self._cf_proc = subprocess.Popen(
                cmd,
                stdout=out_f,
                stderr=err_f,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            pid = self._cf_proc.pid

        # Wait for readiness / quick tunnel URL
        deadline = time.monotonic() + 25.0
        ready_url: str | None = None
        while time.monotonic() < deadline:
            if self._cf_proc is None or self._cf_proc.poll() is not None:
                break
            try:
                txt = err_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                txt = ""
            if mode == "quick":
                m = _QUICK_TUNNEL_RE.search(txt)
                if m:
                    ready_url = m.group(0)
                    break
            else:
                if "Registered tunnel connection" in txt:
                    ready_url = (
                        self._cfg.server.public_base_url
                        or self._sup_cfg.public_base_url
                        or ""
                    ).rstrip("/")
                    break
            time.sleep(0.35)

        if ready_url:
            self._sync_public_url(ready_url)
            (logs_dir / "tunnel_url.txt").write_text(ready_url + "\n", encoding="utf-8")
            self._runtime.event_bus.emit(
                kind="system",
                tool="tunnel",
                outcome="info",
                risk="low",
                summary=f"Cloudflare {mode} tunnel online (PID {pid})",
                detail=f"{ready_url}/mcp",
            )
            return True

        self._runtime.event_bus.emit(
            kind="system",
            tool="tunnel",
            outcome="error",
            risk="medium",
            summary=f"Cloudflare {mode} tunnel started (PID {pid}) but readiness pattern not seen yet",
            detail=f"Check {err_path}",
        )
        return self._cf_proc is not None and self._cf_proc.poll() is None

    # ---------- Optional legacy proxy upstream ----------

    def _read_lsm_secrets(self, lsm_dir: Path) -> tuple[str, str]:
        secrets_path = lsm_dir / "secrets.json"
        if not secrets_path.exists():
            raise FileNotFoundError(f"secrets.json not found in {lsm_dir}")
        data = json.loads(secrets_path.read_text(encoding="utf-8"))
        pin = str(data.get("oauth_admin_pin") or "").strip()
        jwt_secret = str(data.get("oauth_jwt_secret") or "").strip()
        if not pin or not jwt_secret:
            raise ValueError("secrets.json is missing oauth_admin_pin or oauth_jwt_secret")
        self._runtime.redactor.add_exact_secret(pin)
        self._runtime.redactor.add_exact_secret(jwt_secret)
        return pin, jwt_secret

    def start_upstream(self) -> bool:
        if not self.manages_upstream:
            return True
        with self._lock:
            self.stop_upstream()
            lsm_dir = Path(self._sup_cfg.lsm_dir).resolve()
            exe = lsm_dir / "venv" / "Scripts" / "local-shell-mcp.exe"
            if not exe.exists():
                raise FileNotFoundError(f"local-shell-mcp.exe not found: {exe}")

            lsm_cfg_path = lsm_dir / "config.json"
            lsm_cfg = json.loads(lsm_cfg_path.read_text(encoding="utf-8")) if lsm_cfg_path.exists() else {}
            workspace_root = str(lsm_cfg.get("workspace_root") or self._runtime.policy.default_workspace)
            public_base = (self._sup_cfg.public_base_url or str(lsm_cfg.get("public_base_url") or "")).rstrip("/")
            pin, jwt_secret = self._read_lsm_secrets(lsm_dir)

            logs_dir = self._cfg.resolve_local_path("logs")
            logs_dir.mkdir(parents=True, exist_ok=True)
            state_dir = lsm_dir / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "agent_config").mkdir(parents=True, exist_ok=True)

            env = os.environ.copy()
            env.update({
                "LOCAL_SHELL_MCP_HOST": "127.0.0.1",
                "LOCAL_SHELL_MCP_PORT": str(self._sup_cfg.lsm_port),
                "LOCAL_SHELL_MCP_WORKSPACE_ROOT": workspace_root,
                "LOCAL_SHELL_MCP_STATE_DIR": str(state_dir),
                "LOCAL_SHELL_MCP_AUDIT_LOG_PATH": str(logs_dir / "lsm_audit.jsonl"),
                "LOCAL_SHELL_MCP_AGENT_CONFIG_DIR": str(state_dir / "agent_config"),
                "LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER": "true" if self._sup_cfg.lsm_allow_full_container else "false",
                "LOCAL_SHELL_MCP_AUTH_MODE": "oauth",
                "LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST": "false",
                "LOCAL_SHELL_MCP_REQUIRE_AUTH_FOR_MCP_DISCOVERY": "true",
                "LOCAL_SHELL_MCP_REMOTE_ENABLED": "true" if self._sup_cfg.lsm_remote_enabled else "false",
                "LOCAL_SHELL_MCP_UI_ENABLED": "true" if self._sup_cfg.lsm_ui_enabled else "false",
                "LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN": pin,
                "LOCAL_SHELL_MCP_OAUTH_JWT_SECRET": jwt_secret,
                "LOCAL_SHELL_MCP_OAUTH_ACCESS_TOKEN_TTL_S": str(self._sup_cfg.lsm_oauth_access_token_ttl_s),
                "LOCAL_SHELL_MCP_SHELL_ENV_BLOCKLIST": "CLOUDFLARE_TUNNEL_TOKEN",
                "LOCAL_SHELL_MCP_SHELL_ENV_BLOCKED_PREFIXES": "LOCAL_SHELL_MCP_,DOCKER_,WIN_MCP_GUARD_",
                "LOCAL_SHELL_MCP_LOG_LEVEL": "INFO",
                "PYTHONUTF8": "1",
            })
            if public_base:
                env["LOCAL_SHELL_MCP_PUBLIC_BASE_URL"] = public_base

            args = [str(exe), "--mode", "mcp"]
            if not self._sup_cfg.lsm_remote_enabled:
                args.append("--no-remote")

            out_f = (logs_dir / "upstream_lsm.out.log").open("wb")
            err_f = (logs_dir / "upstream_lsm.err.log").open("wb")
            self._log_handles.extend([out_f, err_f])

            self._lsm_proc = subprocess.Popen(
                args,
                cwd=str(lsm_dir),
                env=env,
                stdout=out_f,
                stderr=err_f,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

        health_url = f"http://127.0.0.1:{self._sup_cfg.lsm_port}/healthz"
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self._lsm_proc and self._lsm_proc.poll() is not None:
                return False
            try:
                r = httpx.get(health_url, timeout=1.5, trust_env=False)
                if r.status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            time.sleep(0.35)
        return False

    def stop_upstream(self) -> None:
        with self._lock:
            if self._lsm_proc is not None:
                _kill_process_tree(self._lsm_proc.pid)
                self._lsm_proc = None

    def stop_cloudflared(self) -> None:
        with self._lock:
            if self._cf_proc is not None:
                _kill_process_tree(self._cf_proc.pid)
                self._cf_proc = None

    def start_all(self) -> bool:
        ok_up = self.start_upstream()
        ok_tun = self.start_tunnel() if ok_up else False
        return ok_up and ok_tun

    def stop_all(self) -> None:
        self.stop_cloudflared()
        self.stop_upstream()
        toolset = getattr(self._runtime, "toolset", None)
        if toolset is not None:
            toolset.kill_all_jobs()
        self._close_logs()

    def emergency_kill(self, reason: str = "User triggered Kill Switch") -> None:
        self._runtime.engage_kill_switch(reason)
        toolset = getattr(self._runtime, "toolset", None)
        if toolset is not None:
            killed = toolset.kill_all_jobs()
            if killed:
                self._runtime.event_bus.emit(
                    kind="kill_switch",
                    tool="jobs",
                    outcome="denied",
                    risk="critical",
                    summary=f"Terminated {killed} running background job(s)",
                )
        self.stop_cloudflared()
        self.stop_upstream()

    def resume_after_kill(self) -> bool:
        self._runtime.reset_kill_switch()
        if self.enabled:
            return self.start_all()
        return True
