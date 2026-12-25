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
from typing import Any

import httpx

from .proxy import GuardRuntime
from .shell_pool import _kill_pid_tree

_QUICK_TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_TUNNEL_HEALTHY_RE = re.compile(r"Registered tunnel connection", re.IGNORECASE)
_TUNNEL_DEAD_RULES: tuple[tuple[re.Pattern[str], int], ...] = (
    # Clash/TUN stale Fake-IP (198.18.0.0/15) or exhausted edge pool -> heal quickly
    (re.compile(r"dial tcp 198\.18\.\d+\.\d+:\d+:.*timeout", re.IGNORECASE), 2),
    (re.compile(r"there are no free edge addresses left", re.IGNORECASE), 3),
    (re.compile(r"Unable to establish connection with Cloudflare edge", re.IGNORECASE), 1),
    (re.compile(r"dial tcp [^:\s]+:7844:\s*i/o timeout", re.IGNORECASE), 1),
)
_TUNNEL_DEAD_THRESHOLD = 3


def _kill_process_tree(pid: int, proc: subprocess.Popen[Any] | None = None) -> None:
    _kill_pid_tree(pid, proc=proc)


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
        self._cf_log_handles: list[object] = []
        self._active_tunnel_url: str | None = (
            self._cfg.server.public_base_url.rstrip("/")
            if self._cfg.server.public_base_url
            else None
        )
        self._reconnect_lock = threading.Lock()
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._err_log_offset: int = 0
        self._dead_score: int = 0
        self._last_tunnel_error: str = ""
        self._reconnect_backoff_s: float = 5.0
        self._next_reconnect_mono: float = 0.0
        self._tunnel_reconnect_count: int = 0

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

    def _close_cf_logs(self) -> None:
        for h in self._cf_log_handles:
            try:
                h.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        self._cf_log_handles.clear()

    def _close_logs(self) -> None:
        self._close_cf_logs()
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

    def _tunnel_err_log_path(self) -> Path:
        return self._cfg.resolve_local_path("logs") / "cloudflared.err.log"

    def _start_watchdog_if_enabled(self) -> None:
        if not self.manages_tunnel or not bool(getattr(self._tun_cfg, "auto_reconnect", True)):
            return
        with self._lock:
            if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
                return
            self._watchdog_stop.clear()
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                name="wmg-tunnel-watchdog",
                daemon=True,
            )
            self._watchdog_thread.start()

    def _stop_watchdog(self) -> None:
        self._watchdog_stop.set()
        with self._lock:
            th = self._watchdog_thread
            self._watchdog_thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)

    def check_tunnel_health_once(self) -> tuple[bool, str]:
        """Incrementally inspect cloudflared liveness & err log for Fake-IP / TUN dead-link patterns."""
        if not self.manages_tunnel or self._runtime.is_killed:
            return True, ""

        with self._lock:
            proc = self._cf_proc
        if proc is not None and proc.poll() is not None:
            return False, f"cloudflared exited unexpectedly (code={proc.returncode})"

        err_path = self._tunnel_err_log_path()
        if err_path.exists():
            try:
                size = err_path.stat().st_size
                if size < self._err_log_offset:
                    self._err_log_offset = 0
                if size > self._err_log_offset:
                    with err_path.open("rb") as fh:
                        fh.seek(self._err_log_offset)
                        chunk = fh.read(min(262_144, size - self._err_log_offset))
                        self._err_log_offset = fh.tell()
                    for raw_ln in chunk.decode("utf-8", errors="replace").splitlines():
                        line = raw_ln.strip()
                        if not line:
                            continue
                        if _TUNNEL_HEALTHY_RE.search(line):
                            self._dead_score = 0
                            self._last_tunnel_error = ""
                            self._reconnect_backoff_s = 5.0
                            continue
                        for pat, weight in _TUNNEL_DEAD_RULES:
                            if pat.search(line):
                                self._dead_score += weight
                                self._last_tunnel_error = line[:180]
                                break
            except OSError:
                pass

        if self._dead_score >= _TUNNEL_DEAD_THRESHOLD:
            return False, f"Tunnel dead-link detected ({self._last_tunnel_error})"
        return True, ""

    def _effective_tunnel_mode(self) -> str:
        return self._tun_cfg.mode if self._cfg.server.mode == "standalone" else "named"

    def _watchdog_loop(self) -> None:
        interval = max(0.05, float(getattr(self._tun_cfg, "watchdog_interval_s", 5.0)))
        while not self._watchdog_stop.wait(timeout=interval):
            if self._runtime.is_killed:
                continue
            healthy, reason = self.check_tunnel_health_once()
            if healthy:
                continue
            now = time.monotonic()
            if now < self._next_reconnect_mono:
                continue
            self._next_reconnect_mono = now + self._reconnect_backoff_s
            self._reconnect_backoff_s = min(60.0, self._reconnect_backoff_s * 2.0)

            mode = self._effective_tunnel_mode()
            allow_quick_auto = bool(getattr(self._tun_cfg, "auto_reconnect_quick", False))
            if mode == "quick" and not allow_quick_auto:
                # Never silently restart a Quick Tunnel: restarting rotates the random
                # *.trycloudflare.com URL and immediately breaks the bound Gemini client!
                self._dead_score = 0
                self._runtime.event_bus.emit(
                    kind="system",
                    tool="tunnel",
                    outcome="error",
                    risk="medium",
                    summary="临时隧道（Quick Tunnel）出现网络抖动或断链：为防止自动换域名导致 Gemini 失联，已保持当前地址；若持续无法连接请手动点「重连隧道」并更新 Gemini 中的 MCP 地址",
                    detail=reason[:180],
                )
                continue

            self._runtime.event_bus.emit(
                kind="system",
                tool="tunnel",
                outcome="error",
                risk="medium",
                summary=f"检测到隧道断链/假 IP 僵死，自动重连中（{reason[:120]}）",
            )
            res = self.reconnect_tunnel(reason=f"自动自愈：{reason[:100]}", _from_watchdog=True)
            if res.get("ok"):
                self._reconnect_backoff_s = 5.0

    def reconnect_tunnel(self, *, reason: str = "Manual tunnel reconnect", _from_watchdog: bool = False) -> dict[str, Any]:
        """Thread-safe tunnel restart that clears stale Fake-IP/TUN connections and refreshes quick/named URL."""
        if not self.manages_tunnel:
            return {"ok": False, "detail": "No managed Cloudflare tunnel is configured."}
        if self._runtime.is_killed:
            return {"ok": False, "detail": "Kill Switch is active; resume guard before reconnecting tunnel."}
        with self._reconnect_lock:
            mode = self._effective_tunnel_mode()
            prev_url = self.active_public_url
            if not _from_watchdog:
                self._runtime.event_bus.emit(
                    kind="system",
                    tool="tunnel",
                    outcome="info",
                    risk="low",
                    summary=f"正在重连 Cloudflare {mode} 隧道...",
                    detail=reason,
                )
            ok = self.start_tunnel(_start_watchdog=not _from_watchdog)
            if ok:
                self._tunnel_reconnect_count += 1
            pub = self.active_public_url
            if ok and mode == "quick" and pub and prev_url and pub != prev_url:
                self._runtime.event_bus.emit(
                    kind="system",
                    tool="tunnel",
                    outcome="info",
                    risk="medium",
                    summary="Quick Tunnel 已生成新地址，请在 Gemini 连接器中更新 MCP URL",
                    detail=f"{pub}/mcp",
                )
            return {
                "ok": ok,
                "mode": mode,
                "public_url": pub,
                "mcp_url": (pub.rstrip("/") + "/mcp") if pub else None,
                "reconnect_count": self._tunnel_reconnect_count,
                "detail": "Tunnel reconnected" if ok else "Tunnel restart did not reach ready state yet",
            }

    # ---------- Standalone / Proxy Cloudflare Tunnel ----------

    def start_tunnel(self, *, _start_watchdog: bool = True) -> bool:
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
            if self._runtime.is_killed:
                return False
            self.stop_cloudflared()
            self._err_log_offset = 0
            self._dead_score = 0
            self._last_tunnel_error = ""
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
            self._cf_log_handles.extend([out_f, err_f])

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

        try:
            self._err_log_offset = err_path.stat().st_size if err_path.exists() else 0
        except OSError:
            self._err_log_offset = 0

        if _start_watchdog:
            self._start_watchdog_if_enabled()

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
                _kill_process_tree(self._lsm_proc.pid, proc=self._lsm_proc)
                self._lsm_proc = None

    def stop_cloudflared(self) -> None:
        with self._lock:
            if self._cf_proc is not None:
                _kill_process_tree(self._cf_proc.pid, proc=self._cf_proc)
                self._cf_proc = None
            self._close_cf_logs()

    def start_all(self) -> bool:
        ok_up = self.start_upstream()
        ok_tun = self.start_tunnel() if ok_up else False
        return ok_up and ok_tun

    def stop_all(self) -> None:
        self._stop_watchdog()
        self.stop_cloudflared()
        self.stop_upstream()
        toolset = getattr(self._runtime, "toolset", None)
        if toolset is not None:
            toolset.kill_all_jobs()
        self._close_logs()

    def emergency_kill(self, reason: str = "User triggered Kill Switch") -> None:
        self._runtime.engage_kill_switch(reason)
        self._stop_watchdog()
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
        # Acquire _reconnect_lock so an in-flight watchdog reconnect_tunnel() can never revive cloudflared
        with self._reconnect_lock:
            self.stop_cloudflared()
            self.stop_upstream()

    def resume_after_kill(self) -> bool:
        self._runtime.reset_kill_switch()
        if self.enabled:
            return self.start_all()
        return True
