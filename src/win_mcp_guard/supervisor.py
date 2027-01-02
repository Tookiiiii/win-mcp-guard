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
from .updater import detect_system_proxy_url

_QUICK_TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_QUICK_HOSTNAME_RE = re.compile(r"^[a-z0-9-]+\.trycloudflare\.com$", re.IGNORECASE)
_TRYCLOUDFLARE_API_URL = "https://api.trycloudflare.com/tunnel"
_TRYCLOUDFLARE_UA = "cloudflared/2026.3.0"
_TUNNEL_HEALTHY_RE = re.compile(r"Registered tunnel connection", re.IGNORECASE)
_TUNNEL_DEAD_RULES: tuple[tuple[re.Pattern[str], int], ...] = (
    # Clash/TUN stale Fake-IP (198.18.0.0/15) or exhausted edge pool -> heal quickly
    (re.compile(r"dial tcp 198\.18\.\d+\.\d+:\d+:.*timeout", re.IGNORECASE), 2),
    (re.compile(r"there are no free edge addresses left", re.IGNORECASE), 3),
    (re.compile(r"Unable to establish connection with Cloudflare edge", re.IGNORECASE), 1),
    (re.compile(r"dial tcp [^:\s]+:7844:\s*i/o timeout", re.IGNORECASE), 1),
)
_TUNNEL_DEAD_THRESHOLD = 3
_RATE_LIMIT_RE = re.compile(
    r"(?:error\s+code:\s*1015|429\s+Too\s+Many\s+Requests|status_code=\"?429\b)",
    re.IGNORECASE,
)
_NETWORK_ERR_RE = re.compile(
    r"(?:no such host|i/o timeout|connection refused|connection reset|unexpected eof|\beof\b|"
    r"tls handshake|proxyconnect|wsarecv|wsasend|no free edge addresses|unable to establish connection|"
    r"context deadline exceeded|client\.timeout)",
    re.IGNORECASE,
)
_CONFIG_ERR_RE = re.compile(
    r"(?:config file|credentials|failed to parse|invalid tunnel|unauthorized|authentication|"
    r"cannot determine default origin|no ingress rules)",
    re.IGNORECASE,
)
_PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_LOOPBACK_NO_PROXY = "127.0.0.1,localhost,::1"


def _kill_process_tree(pid: int, proc: subprocess.Popen[Any] | None = None) -> None:
    _kill_pid_tree(pid, proc=proc)


def _find_cloudflared(configured: str | None) -> str | None:
    if configured and Path(configured).exists():
        return configured
    found = shutil.which("cloudflared") or shutil.which("cloudflared.exe")
    if found:
        return found
    candidates: list[Path] = [
        Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
        Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
    ]
    local_app_data = os.environ.get("LOCALAPPDATA") or ""
    if local_app_data:
        candidates.append(Path(local_app_data) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe")
    user_profile = os.environ.get("USERPROFILE") or ""
    if user_profile:
        candidates.append(Path(user_profile) / "scoop" / "shims" / "cloudflared.exe")
        candidates.append(Path(user_profile) / "scoop" / "apps" / "cloudflared" / "current" / "cloudflared.exe")
    program_data = os.environ.get("ProgramData") or ""
    if program_data:
        candidates.append(Path(program_data) / "chocolatey" / "bin" / "cloudflared.exe")

    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue

    # Bounded fallback inside WinGet Packages (when PATH / Links shim hasn't refreshed after winget install)
    if local_app_data:
        wg_pkgs = Path(local_app_data) / "Microsoft" / "WinGet" / "Packages"
        try:
            if wg_pkgs.is_dir():
                for pkg_dir in sorted(wg_pkgs.glob("Cloudflare.cloudflared*"), reverse=True):
                    for exe in pkg_dir.rglob("cloudflared.exe"):
                        if exe.is_file():
                            return str(exe)
        except OSError:
            pass
    return None


def _extract_meaningful_error_line(err_text: str) -> str:
    """Return the most informative non-boilerplate error line from cloudflared.err.log."""
    lines = [ln.strip() for ln in str(err_text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    # Prefer lines carrying explicit ERR/FTL/error/failed/status_code markers from the tail
    for ln in reversed(lines):
        if "Thank you for trying Cloudflare Tunnel" in ln:
            continue
        if any(tok in ln for tok in ("ERR ", "FTL ", "error code:", "429", "failed to", "error=")):
            return ln[:220]
    for ln in reversed(lines):
        if "Thank you for trying Cloudflare Tunnel" in ln or "Requesting new quick Tunnel" in ln:
            continue
        return ln[:220]
    return lines[-1][:220]


def diagnose_cloudflared_log(
    err_text: str,
    *,
    mode: str = "quick",
    returncode: int | None = None,
    tried_dual_route: bool = False,
) -> dict[str, str]:
    """Classify cloudflared failure logs into actionable Chinese headline + guidance + raw detail."""
    raw = str(err_text or "")
    detail = _extract_meaningful_error_line(raw)
    if _RATE_LIMIT_RE.search(raw):
        route_note = "（已自动尝试直连与系统代理双路出口，均触发限流）" if tried_dual_route else ""
        return {
            "code": "rate_limited",
            "headline": "Cloudflare 临时隧道触发限流（Error 1015 / 429）",
            "hint": (
                f"当前出口 IP（常见于校园网/运营商共享 IP 或热门代理节点）被 trycloudflare.com 临时限流{route_note}。"
                "请勿连续狂点重连（会延长冷却）；建议切换冷门代理节点、开关 TUN 或换手机热点后再点「重连隧道」；"
                "长期使用推荐配置自有域名（Named Tunnel）彻底告别限流。"
            ),
            "detail": detail or "status_code=429 Too Many Requests (error code: 1015)",
        }
    if _CONFIG_ERR_RE.search(raw):
        return {
            "code": "config_error",
            "headline": "Cloudflare 隧道配置或凭据异常",
            "hint": "请检查 cloudflared 配置文件（或 ~/.cloudflared/config.yml 冲突）及本地凭据路径，修正后点击「重连隧道」。",
            "detail": detail or f"cloudflared exited with code={returncode}",
        }
    if _NETWORK_ERR_RE.search(raw):
        route_note = "（直连与系统代理均未接通）" if tried_dual_route else ""
        return {
            "code": "dns_or_network",
            "headline": "无法连接 Cloudflare 隧道服务（网络或代理异常）",
            "hint": (
                f"连接 Cloudflare 边缘节点或临时隧道接口失败{route_note}。"
                "请检查网络连接、切换代理节点或开关 TUN 模式后再点击「重连隧道」。"
            ),
            "detail": detail or f"cloudflared network error (code={returncode})",
        }
    if returncode is not None:
        return {
            "code": "exited",
            "headline": f"cloudflared 启动后立即退出（code={returncode}）",
            "hint": "请检查网络/代理设置并查看 logs/cloudflared.err.log，调整后点击「重连隧道」。",
            "detail": detail or f"cloudflared exited unexpectedly (code={returncode})",
        }
    return {
        "code": "timeout",
        "headline": "等待 Cloudflare 隧道分配公网地址超时",
        "hint": (
            "cloudflared 进程仍在运行但长时间未拿到公网地址，通常为网络握手缓慢或被拦截。"
            "建议切换代理节点或开关 TUN 后点击「重连隧道」。"
            if mode == "quick"
            else "Named Tunnel 长时间未注册到 Cloudflare 边缘节点，请检查网络/代理或隧道凭据后点击「重连隧道」。"
        ),
        "detail": detail or "readiness pattern not seen within startup window",
    }


def _env_has_proxy(env: dict[str, str]) -> bool:
    return any((env.get(k) or "").strip() for k in _PROXY_ENV_KEYS)


def _merge_no_proxy(existing: str | None) -> str:
    parts = [p.strip() for p in str(existing or "").split(",") if p.strip()]
    for item in ("127.0.0.1", "localhost", "::1"):
        if item not in parts:
            parts.append(item)
    return ",".join(parts)


def _build_tunnel_launch_attempts(
    mode: str,
    *,
    base_env: dict[str, str] | None = None,
    system_proxy: str | None = None,
) -> list[tuple[str, dict[str, str]]]:
    """Return ordered (route_label, env) attempts for launching cloudflared.

    For Quick Tunnels, if the primary route fails rapidly (e.g., 429/1015 on shared IP or
    direct ISP TLS reset), automatically provide the alternate route (Windows system proxy
    vs direct without proxy) while keeping loopback excluded via NO_PROXY.
    """
    env0 = dict(os.environ if base_env is None else base_env)
    has_env_proxy = _env_has_proxy(env0)
    if has_env_proxy:
        env0["NO_PROXY"] = _merge_no_proxy(env0.get("NO_PROXY") or env0.get("no_proxy"))
        env0["no_proxy"] = env0["NO_PROXY"]
        attempts: list[tuple[str, dict[str, str]]] = [("env_proxy", env0)]
    else:
        attempts = [("direct", env0)]

    if mode != "quick":
        return attempts

    if has_env_proxy:
        direct_env = dict(env0)
        for k in _PROXY_ENV_KEYS:
            direct_env.pop(k, None)
        attempts.append(("direct_no_proxy", direct_env))
    else:
        proxy_url = system_proxy if system_proxy is not None else detect_system_proxy_url()
        if proxy_url:
            proxy_env = dict(env0)
            proxy_env["HTTP_PROXY"] = proxy_url
            proxy_env["HTTPS_PROXY"] = proxy_url
            proxy_env["http_proxy"] = proxy_url
            proxy_env["https_proxy"] = proxy_url
            proxy_env["NO_PROXY"] = _merge_no_proxy(proxy_env.get("NO_PROXY") or proxy_env.get("no_proxy"))
            proxy_env["no_proxy"] = proxy_env["NO_PROXY"]
            attempts.append(("system_proxy", proxy_env))

    return attempts


def _build_quick_api_routes(*, system_proxy: str | None = None) -> list[tuple[str, str | None]]:
    """Return ordered (route_label, proxy_url) routes for Python Quick Tunnel API provisioning.

    cloudflared's built-in Quick Tunnel HTTP client ignores HTTPS_PROXY/HTTP_PROXY env vars
    (Go custom http.Transport without ProxyFromEnvironment), so provisioning via Python httpx
    with Windows system proxy FIRST bypasses mainland ISP 1015/429 blocks without needing TUN!
    """
    proxy_url = detect_system_proxy_url() if system_proxy is None else (system_proxy or None)
    if proxy_url:
        return [("system_proxy", proxy_url), ("direct", None)]
    return [("direct", None)]


def _provision_quick_tunnel_via_api(
    *,
    system_proxy: str | None = None,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Provision a Cloudflare Quick Tunnel via Python HTTP (respecting Windows system proxy)."""
    routes = _build_quick_api_routes(system_proxy=system_proxy)
    tried: list[str] = []
    errors: list[str] = []
    saw_rate_limit = False
    last_route = routes[0][0]
    headers = {
        "User-Agent": _TRYCLOUDFLARE_UA,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    for route_label, proxy_url in routes:
        tried.append(route_label)
        last_route = route_label
        client_kwargs: dict[str, Any] = {
            "trust_env": False,
            "timeout": timeout_s,
            "follow_redirects": False,
        }
        if proxy_url:
            client_kwargs["proxy"] = proxy_url
        try:
            with httpx.Client(**client_kwargs) as client:
                resp = client.post(_TRYCLOUDFLARE_API_URL, headers=headers, content=b"")
        except Exception as exc:
            errors.append(f"[{route_label}] {type(exc).__name__}: {exc}")
            continue

        body_preview = (resp.text or "").strip().replace("\r", " ").replace("\n", " ")[:220]
        if resp.status_code == 200:
            try:
                payload = resp.json()
                res = payload.get("result") if isinstance(payload, dict) else None
                if not isinstance(res, dict):
                    raise ValueError("missing result object")
                tid = str(res.get("id") or "").strip()
                account_tag = str(res.get("account_tag") or "").strip()
                secret = str(res.get("secret") or "").strip()
                hostname = str(res.get("hostname") or "").strip().lower()
                if not (tid and account_tag and secret and _QUICK_HOSTNAME_RE.match(hostname)):
                    raise ValueError("incomplete quick tunnel credentials")
                return {
                    "ok": True,
                    "route": route_label,
                    "tried_routes": tried,
                    "id": tid,
                    "account_tag": account_tag,
                    "secret": secret,
                    "hostname": hostname,
                }
            except Exception as exc:
                errors.append(f"[{route_label}] invalid JSON response: {exc} ({body_preview})")
                continue

        if resp.status_code == 429 or _RATE_LIMIT_RE.search(body_preview):
            saw_rate_limit = True
            errors.append(
                f'[{route_label}] ERR QuickTunnel API rate-limited: {body_preview} status_code="{resp.status_code} Too Many Requests"'
            )
        else:
            errors.append(
                f'[{route_label}] ERR QuickTunnel API HTTP {resp.status_code}: {body_preview}'
            )

    return {
        "ok": False,
        "tried_routes": tried,
        "last_route": last_route,
        "rate_limited": saw_rate_limit,
        "error_text": "\n".join(errors),
    }


def _strip_proxy_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    for k in _PROXY_ENV_KEYS:
        env.pop(k, None)
    return env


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
        self._tunnel_state: str = (
            "starting" if self.manages_tunnel else "disabled"
        )
        self._tunnel_error_code: str = ""
        self._tunnel_headline: str = (
            "正在连接 Cloudflare 公网隧道..." if self.manages_tunnel else ""
        )
        self._tunnel_hint: str = ""
        self._tunnel_detail: str = ""
        self._tunnel_route: str = ""
        # Attach back-reference so console_api can read live tunnel diagnostics without changing call signatures
        self._runtime.supervisor = self  # type: ignore[attr-defined]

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

    def _set_tunnel_status(
        self,
        *,
        state: str,
        error_code: str = "",
        headline: str = "",
        hint: str = "",
        detail: str = "",
        route: str | None = None,
        clear_public_url: bool = False,
        notify: bool = True,
    ) -> None:
        with self._lock:
            self._tunnel_state = state
            self._tunnel_error_code = error_code
            self._tunnel_headline = headline
            self._tunnel_hint = hint
            self._tunnel_detail = detail
            if route is not None:
                self._tunnel_route = route
            if clear_public_url:
                self._active_tunnel_url = None
        if notify:
            self._runtime._notify_status()

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            pub = self._active_tunnel_url
            mode = self._effective_tunnel_mode() if self.manages_tunnel else self._tun_cfg.mode
            ready = bool(pub) and self._tunnel_state == "online"
            return {
                "managed": self.manages_tunnel,
                "mode": mode,
                "state": self._tunnel_state,
                "ready": ready,
                "public_url": pub,
                "mcp_url": (pub.rstrip("/") + "/mcp") if pub else None,
                "error_code": self._tunnel_error_code,
                "headline": self._tunnel_headline,
                "hint": self._tunnel_hint,
                "detail": self._tunnel_detail,
                "route": self._tunnel_route,
                "err_log": str(self._tunnel_err_log_path()),
                "reconnect_count": self._tunnel_reconnect_count,
            }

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

    def _quick_tunnel_paths(self) -> tuple[Path, Path]:
        state_dir = self._cfg.resolve_local_path(self._cfg.oauth.state_dir)
        return (
            state_dir / "secrets.quick_tunnel.json",
            state_dir / "quick_tunnel_config.yml",
        )

    def _cleanup_quick_tunnel_files(self) -> None:
        for p in self._quick_tunnel_paths():
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass

    def _write_quick_tunnel_files(
        self,
        *,
        tunnel_id: str,
        account_tag: str,
        secret: str,
        local_target: str,
    ) -> Path:
        cred_path, cfg_path = self._quick_tunnel_paths()
        cred_path.parent.mkdir(parents=True, exist_ok=True)
        cred_payload = json.dumps(
            {
                "AccountTag": account_tag,
                "TunnelSecret": secret,
                "TunnelID": tunnel_id,
            },
            ensure_ascii=False,
        )
        cred_path.write_text(cred_payload, encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(cred_path, 0o600)
            except OSError:
                pass
        cfg_yaml = (
            f"tunnel: {json.dumps(tunnel_id)}\n"
            f"credentials-file: {json.dumps(str(cred_path.resolve()))}\n"
            "ingress:\n"
            f"  - service: {json.dumps(local_target)}\n"
        )
        cfg_path.write_text(cfg_yaml, encoding="utf-8")
        return cfg_path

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
                proc_exited = False
                exit_rc: int | None = None
                with self._lock:
                    if self._cf_proc is not None and self._cf_proc.poll() is not None:
                        proc_exited = True
                        exit_rc = self._cf_proc.returncode
                err_text = ""
                err_path = self._tunnel_err_log_path()
                if proc_exited and err_path.exists():
                    try:
                        err_text = err_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        err_text = ""
                if proc_exited:
                    diag = diagnose_cloudflared_log(err_text, mode="quick", returncode=exit_rc)
                    # Clear dead process handle so watchdog does not keep re-alerting every 60s
                    self.stop_cloudflared()
                    self._set_tunnel_status(
                        state="error",
                        error_code=diag["code"],
                        headline=diag["headline"],
                        hint=diag["hint"],
                        detail=diag["detail"],
                        clear_public_url=True,
                    )
                    detail_msg = diag["detail"] or reason[:180]
                else:
                    self._set_tunnel_status(
                        state="degraded",
                        error_code="dead_link",
                        headline="临时隧道（Quick Tunnel）出现网络抖动或断链",
                        hint="为防止自动换域名导致 Gemini 失联，已保持当前地址；若持续无法连接请手动点「重连隧道」并更新 Gemini 中的 MCP 地址。",
                        detail=reason[:180],
                    )
                    detail_msg = reason[:180]
                self._runtime.event_bus.emit(
                    kind="system",
                    tool="tunnel",
                    outcome="error",
                    risk="medium",
                    summary="临时隧道（Quick Tunnel）出现网络抖动或断链：为防止自动换域名导致 Gemini 失联，已保持当前地址；若持续无法连接请手动点「重连隧道」并更新 Gemini 中的 MCP 地址",
                    detail=detail_msg,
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
            snap = self.status_snapshot()
            if ok and mode == "quick" and pub and prev_url and pub != prev_url:
                self._runtime.event_bus.emit(
                    kind="system",
                    tool="tunnel",
                    outcome="info",
                    risk="medium",
                    summary="Quick Tunnel 已生成新地址，请在 Gemini 连接器中更新 MCP URL",
                    detail=f"{pub}/mcp",
                )
            fail_detail = (
                f"{snap['headline']}：{snap['hint']}"
                if snap.get("headline")
                else "Tunnel restart did not reach ready state yet"
            )
            return {
                "ok": ok,
                "mode": mode,
                "public_url": pub,
                "mcp_url": (pub.rstrip("/") + "/mcp") if pub else None,
                "reconnect_count": self._tunnel_reconnect_count,
                "tunnel": snap,
                "detail": "Tunnel reconnected" if ok else fail_detail,
            }

    # ---------- Standalone / Proxy Cloudflare Tunnel ----------

    def start_tunnel(self, *, _start_watchdog: bool = True) -> bool:
        if not self.manages_tunnel:
            return True

        mode = self._tun_cfg.mode if self._cfg.server.mode == "standalone" else "named"
        cf_exe_hint = self._tun_cfg.cloudflared_exe or self._sup_cfg.cloudflared_exe
        cf_cfg_path = self._tun_cfg.cloudflared_config or self._sup_cfg.cloudflared_config
        proto = self._tun_cfg.protocol or self._sup_cfg.cloudflared_protocol or "http2"

        self._set_tunnel_status(
            state="starting",
            error_code="",
            headline="正在连接 Cloudflare 公网隧道...",
            hint="",
            detail="",
            clear_public_url=(mode == "quick"),
        )

        cf_exe = _find_cloudflared(cf_exe_hint)
        if not cf_exe:
            self._set_tunnel_status(
                state="error",
                error_code="missing_binary",
                headline="未检测到 cloudflared.exe，无法建立公网隧道",
                hint="请在 PowerShell 运行：winget install --id Cloudflare.cloudflared -e，安装完成后点击「重连隧道」或重启 WinMCP Guard。",
                detail="cloudflared.exe not found in PATH or standard WinGet/Program Files locations",
                clear_public_url=(mode == "quick"),
            )
            self._runtime.event_bus.emit(
                kind="system",
                tool="tunnel",
                outcome="error",
                risk="high",
                summary="未检测到 cloudflared.exe，无法建立公网隧道（请先运行 winget install --id Cloudflare.cloudflared -e）",
                detail="Install Cloudflare Tunnel or set tunnel.mode='none'",
            )
            return False

        logs_dir = self._cfg.resolve_local_path("logs")
        logs_dir.mkdir(parents=True, exist_ok=True)
        out_path = logs_dir / "cloudflared.out.log"
        err_path = logs_dir / "cloudflared.err.log"

        local_target = f"http://{self._cfg.server.listen_host}:{self._cfg.server.listen_port}"
        provisioned_hostname: str | None = None
        provisioned_route: str | None = None
        provisioned_creds: dict[str, str] | None = None
        api_error_note = ""

        if mode == "named":
            resolved_cf_cfg = self._cfg.resolve_local_path(cf_cfg_path) if cf_cfg_path else None
            if resolved_cf_cfg is None or not resolved_cf_cfg.is_file():
                self._set_tunnel_status(
                    state="error",
                    error_code="missing_config",
                    headline="未找到 Named Tunnel 配置文件",
                    hint=f"请确认配置文件存在：{resolved_cf_cfg or '(未配置)'}，或在 config.local.yaml 中改为 tunnel.mode='quick'。",
                    detail=f"Named tunnel config not found: {cf_cfg_path}",
                )
                self._runtime.event_bus.emit(
                    kind="system",
                    tool="tunnel",
                    outcome="error",
                    risk="high",
                    summary=f"Named tunnel config not found: {cf_cfg_path}",
                )
                return False
            cmd = [cf_exe, "tunnel", "--config", str(resolved_cf_cfg)]
            if proto:
                cmd += ["--protocol", proto]
            cmd += ["--no-autoupdate", "run"]
            attempts = _build_tunnel_launch_attempts("named")
        else:
            # Step 1: Provision Quick Tunnel via Python httpx (respecting Windows system proxy!)
            # because cloudflared's built-in Quick Tunnel HTTP client ignores HTTPS_PROXY/HTTP_PROXY.
            prov = _provision_quick_tunnel_via_api()
            if prov.get("ok"):
                provisioned_hostname = str(prov["hostname"])
                provisioned_route = str(prov.get("route") or "direct")
                provisioned_creds = {
                    "id": str(prov["id"]),
                    "account_tag": str(prov["account_tag"]),
                    "secret": str(prov["secret"]),
                }
                self._runtime.redactor.add_exact_secret(provisioned_creds["secret"])
                attempts = [(provisioned_route, _strip_proxy_env())]
            else:
                api_error_note = str(prov.get("error_text") or "")
                tried_api = list(prov.get("tried_routes") or [])
                if prov.get("rate_limited"):
                    # Do NOT spawn native cloudflared --url on confirmed 429/1015 (extends penalty window!)
                    try:
                        err_path.write_text(api_error_note + "\n", encoding="utf-8")
                    except OSError:
                        pass
                    self.stop_cloudflared()
                    diag = diagnose_cloudflared_log(
                        api_error_note,
                        mode="quick",
                        returncode=1,
                        tried_dual_route=(len(tried_api) > 1),
                    )
                    self._set_tunnel_status(
                        state="error",
                        error_code=diag["code"],
                        headline=diag["headline"],
                        hint=diag["hint"],
                        detail=diag["detail"],
                        route=str(prov.get("last_route") or ""),
                        clear_public_url=True,
                    )
                    self._runtime.event_bus.emit(
                        kind="system",
                        tool="tunnel",
                        outcome="error",
                        risk="medium",
                        summary=f"公网隧道启动失败：{diag['headline']}",
                        detail=f"{diag['hint']} | 日志摘要: {diag['detail']} ({err_path})",
                    )
                    return False

                # Non-429 API error (e.g., unsupported SOCKS proxy in httpx): fall back to native cloudflared --url
                cmd = [cf_exe, "tunnel", "--url", local_target]
                if proto:
                    cmd += ["--protocol", proto]
                cmd += ["--no-autoupdate"]
                attempts = _build_tunnel_launch_attempts("quick")

        tried_routes: list[str] = []
        ready_url: str | None = None
        registered = False
        last_err_text = ""
        last_rc: int | None = None
        last_pid = 0
        last_route = attempts[0][0]
        still_running = False

        for idx, (route_label, launch_env) in enumerate(attempts):
            if self._runtime.is_killed:
                return False
            tried_routes.append(route_label)
            last_route = route_label

            with self._lock:
                if self._runtime.is_killed:
                    return False
                self.stop_cloudflared()
                self._err_log_offset = 0
                self._dead_score = 0
                self._last_tunnel_error = ""

                if provisioned_creds is not None:
                    quick_cfg_path = self._write_quick_tunnel_files(
                        tunnel_id=provisioned_creds["id"],
                        account_tag=provisioned_creds["account_tag"],
                        secret=provisioned_creds["secret"],
                        local_target=local_target,
                    )
                    cmd = [cf_exe, "tunnel", "--config", str(quick_cfg_path)]
                    if proto:
                        cmd += ["--protocol", proto]
                    cmd += ["--no-autoupdate", "run"]

                out_f = out_path.open("wb")
                err_f = err_path.open("wb")
                self._cf_log_handles.extend([out_f, err_f])

                self._cf_proc = subprocess.Popen(
                    cmd,
                    env=launch_env,
                    stdout=out_f,
                    stderr=err_f,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                last_pid = self._cf_proc.pid

            # Wait for readiness / quick tunnel URL
            t_start = time.monotonic()
            deadline = t_start + 25.0
            ready_url = None
            while time.monotonic() < deadline:
                if self._cf_proc is None or self._cf_proc.poll() is not None:
                    break
                try:
                    txt = err_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    txt = ""
                if mode == "quick" and provisioned_hostname is None:
                    m = _QUICK_TUNNEL_RE.search(txt)
                    if m:
                        ready_url = m.group(0)
                        break
                else:
                    if "Registered tunnel connection" in txt:
                        registered = True
                        ready_url = (
                            f"https://{provisioned_hostname}"
                            if provisioned_hostname
                            else (
                                self._cfg.server.public_base_url
                                or self._sup_cfg.public_base_url
                                or ""
                            ).rstrip("/")
                        )
                        break
                time.sleep(0.35)

            # Final log read after loop exit (captures last lines flushed right before process exit)
            try:
                last_err_text = err_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                last_err_text = ""

            if not ready_url:
                if mode == "quick" and provisioned_hostname is None:
                    m = _QUICK_TUNNEL_RE.search(last_err_text)
                    if m:
                        ready_url = m.group(0)
                elif "Registered tunnel connection" in last_err_text:
                    registered = True
                    ready_url = (
                        f"https://{provisioned_hostname}"
                        if provisioned_hostname
                        else (
                            self._cfg.server.public_base_url
                            or self._sup_cfg.public_base_url
                            or ""
                        ).rstrip("/")
                    )

            still_running = self._cf_proc is not None and self._cf_proc.poll() is None
            last_rc = None if still_running else (self._cf_proc.returncode if self._cf_proc is not None else None)

            if ready_url or (mode == "named" and registered and still_running):
                break

            # Native Quick Tunnel dual-route fallback when API provisioning was bypassed
            elapsed = time.monotonic() - t_start
            has_next = idx + 1 < len(attempts)
            if has_next and not still_running and elapsed < 15.0:
                prelim = diagnose_cloudflared_log(last_err_text, mode=mode, returncode=last_rc)
                if prelim["code"] in {"rate_limited", "dns_or_network"}:
                    next_route = attempts[idx + 1][0]
                    self._runtime.event_bus.emit(
                        kind="system",
                        tool="tunnel",
                        outcome="info",
                        risk="low",
                        summary=f"Quick Tunnel 首选出口失败（{prelim['headline']}），正在自动切换备用出口重试...",
                        detail=f"route {route_label} -> {next_route} | {prelim['detail'][:140]}",
                    )
                    continue
            break

        try:
            self._err_log_offset = err_path.stat().st_size if err_path.exists() else 0
        except OSError:
            self._err_log_offset = 0

        if ready_url or (mode == "named" and registered and still_running):
            if _start_watchdog:
                self._start_watchdog_if_enabled()
            if ready_url:
                self._set_tunnel_status(
                    state="online",
                    error_code="",
                    headline="公网隧道已在线",
                    hint="",
                    detail=f"{ready_url}/mcp",
                    route=last_route,
                    notify=False,
                )
                self._sync_public_url(ready_url)
                (logs_dir / "tunnel_url.txt").write_text(ready_url + "\n", encoding="utf-8")
            else:
                self._set_tunnel_status(
                    state="online",
                    error_code="",
                    headline="Named Tunnel 已注册（未配置 public_base_url）",
                    hint="请在 config.local.yaml 的 server.public_base_url 中填写固定域名以便显示完整 /mcp 地址。",
                    detail="registered without explicit public_base_url",
                    route=last_route,
                    notify=False,
                )
            if provisioned_hostname is not None:
                route_tag = "（经系统代理申领凭据，免 TUN 直连边缘）" if provisioned_route == "system_proxy" else "（直连申领凭据）"
            else:
                route_tag = "（经系统代理）" if last_route == "system_proxy" else ("（已自动切换直连）" if last_route == "direct_no_proxy" else "")
            self._runtime.event_bus.emit(
                kind="system",
                tool="tunnel",
                outcome="info",
                risk="low",
                summary=f"Cloudflare {mode} tunnel online (PID {last_pid}){route_tag}",
                detail=(f"{ready_url}/mcp" if ready_url else "registered without explicit public_base_url"),
            )
            return True

        combined_err = last_err_text or api_error_note
        diag = diagnose_cloudflared_log(
            combined_err,
            mode=mode,
            returncode=last_rc,
            tried_dual_route=(len(tried_routes) > 1),
        )
        if not still_running:
            # Clean up dead handle & ephemeral quick tunnel creds so watchdog does not spam every 60s
            self.stop_cloudflared()
        elif _start_watchdog:
            self._start_watchdog_if_enabled()

        self._set_tunnel_status(
            state="error",
            error_code=diag["code"],
            headline=diag["headline"],
            hint=diag["hint"],
            detail=diag["detail"],
            route=last_route,
            clear_public_url=(mode == "quick"),
        )
        self._runtime.event_bus.emit(
            kind="system",
            tool="tunnel",
            outcome="error",
            risk="medium",
            summary=f"公网隧道启动失败：{diag['headline']}",
            detail=f"{diag['hint']} | 日志摘要: {diag['detail']} ({err_path})",
        )
        return False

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
            self._cleanup_quick_tunnel_files()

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
