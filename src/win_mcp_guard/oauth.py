from __future__ import annotations

import atexit
import base64
import contextlib
import hashlib
import hmac
import html as html_lib
import json
import math
import os
import re
import secrets
import sys
import threading
import time
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .config import GuardConfig
from .event_bus import EventBus
from .redactor import SecretRedactor

OAUTH_SCOPES = (
    "mcp:read",
    "mcp:write",
    "mcp:execute",
    "mcp:gui",
    "mcp:browser",
)

_PIN_FAIL_LIMIT = 5
_PIN_GLOBAL_FAIL_LIMIT = 15
_PIN_FAIL_WINDOW_S = 300
_REG_RATE_LIMIT = 20
_REG_GLOBAL_LIMIT = 60
_REG_RATE_WINDOW_S = 300
_MAX_CLIENTS = 256
_MAX_CODES = 512
_FORBIDDEN_REDIRECT_SCHEMES = frozenset({"javascript", "data", "vbscript", "file", "blob", "about"})
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]", "testserver"})
_SAFE_FORWARDED_HOST_RE = re.compile(
    r"^(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(?::\d{1,5})?$"
)
_LOCALHOST_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "forwarded",
    "cf-connecting-ip",
    "cf-ray",
    "true-client-ip",
)


@dataclass
class OAuthClient:
    client_id: str
    redirect_uris: list[str] = field(default_factory=list)
    client_name: str = "MCP Client"
    created_at: int = field(default_factory=lambda: int(time.time()))
    approved: bool = False


@dataclass
class AuthCodeRecord:
    code: str
    client_id: str
    redirect_uri: str
    scope: str
    resource: str
    code_challenge: str
    code_challenge_method: str
    created_at: int = field(default_factory=lambda: int(time.time()))
    used: bool = False


@dataclass
class RefreshTokenRecord:
    token: str
    client_id: str
    scope: str
    resource: str
    created_at: int = field(default_factory=lambda: int(time.time()))
    expires_at: int = 0


def _validate_redirect_uri(uri: str) -> str | None:
    if not uri or len(uri) > 2048:
        return "redirect_uri is empty or too long"
    parsed = urlsplit(uri)
    scheme = (parsed.scheme or "").casefold()
    if not scheme or parsed.fragment:
        return "redirect_uri must be absolute and must not contain a fragment"
    if scheme in _FORBIDDEN_REDIRECT_SCHEMES:
        return f"redirect_uri scheme '{scheme}' is not allowed"
    if scheme in {"http", "https"} and not parsed.netloc:
        return "HTTP redirect_uri must include a host"
    return None


def _verify_pkce_s256(code_challenge: str, code_verifier: str) -> bool:
    # RFC 7636 §4.1: code_verifier must be 43-128 unreserved ASCII characters only
    if not code_verifier or not _PKCE_VERIFIER_RE.fullmatch(code_verifier):
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    expected = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return hmac.compare_digest(expected, code_challenge)


def _is_loopback_origin_or_host(raw_value: str) -> bool:
    if not raw_value:
        return False
    val = raw_value.strip().lower()
    if "://" in val:
        parsed = urlsplit(val)
        host = (parsed.hostname or "").lower()
        return host in {"127.0.0.1", "localhost", "::1", "testserver"}
    if val.startswith("["):
        host_only = val.split("]", 1)[0] + "]"
    elif ":" in val:
        host_only = val.split(":", 1)[0]
    else:
        host_only = val
    return host_only in _LOOPBACK_HOSTS


def _intersect_requested_scopes(raw_scope: str | None) -> str:
    tokens = [s.strip() for s in str(raw_scope or "").split() if s.strip()]
    if not tokens:
        return " ".join(OAUTH_SCOPES)
    allowed = [s for s in OAUTH_SCOPES if s in tokens]
    return " ".join(allowed) if allowed else " ".join(OAUTH_SCOPES)


def _no_store_json(data: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers={"Cache-Control": "no-store"})


class OAuthServer:
    """Standalone RFC 9728 / 8414 / 7591 / 7636 OAuth 2.1 provider for Gemini Web & MCP clients."""

    def __init__(
        self,
        config: GuardConfig,
        *,
        event_bus: EventBus,
        redactor: SecretRedactor,
    ):
        self._config = config
        self._oauth_cfg = config.oauth
        self._event_bus = event_bus
        self._redactor = redactor

        self._state_dir = config.resolve_local_path(self._oauth_cfg.state_dir)
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._clients_file = self._state_dir / "oauth_clients.json"
        self._refresh_file = self._state_dir / "oauth_refresh.json"

        self._lock = threading.RLock()
        self._clients: dict[str, OAuthClient] = {}
        self._codes: dict[str, AuthCodeRecord] = {}
        self._refresh_tokens: dict[str, RefreshTokenRecord] = {}
        self._pin_failures: OrderedDict[str, deque[float]] = OrderedDict()
        self._pin_global_failures: deque[float] = deque()
        self._reg_attempts: OrderedDict[str, deque[float]] = OrderedDict()
        self._reg_global_attempts: deque[float] = deque()

        self._dynamic_public_base_url: str | None = (
            config.server.public_base_url.rstrip("/") if config.server.public_base_url else None
        )
        self._persist_lock = threading.Lock()
        self._persist_io_lock = threading.Lock()
        self._persist_event = threading.Event()
        self._persist_stop = threading.Event()
        self._persist_gen = 0
        self._persist_pending: dict[Path, tuple[int, bytes]] = {}
        self._persist_saved_gen: dict[Path, int] = {}
        self._persist_thread: threading.Thread | None = None
        atexit.register(self.close)

        self._admin_pin, self._jwt_secret = self._load_or_create_secrets()
        self._load_state()

    @property
    def admin_pin(self) -> str:
        return self._admin_pin

    @property
    def secrets_path(self) -> Path:
        return self._config.resolve_local_path(self._oauth_cfg.secrets_file)

    def set_public_base_url(self, url: str | None) -> None:
        with self._lock:
            self._dynamic_public_base_url = url.rstrip("/") if url else None

    def _client_source_ip(self, request: Request) -> str:
        # Only trust CF-Connecting-IP when traffic actually arrives through Cloudflare Tunnel
        if self._config.tunnel.mode in {"quick", "named"}:
            cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
            if cf_ip:
                return cf_ip
        return request.client.host if request.client else "unknown"

    def public_base_url(self, request: Request | None = None) -> str:
        with self._lock:
            configured = self._dynamic_public_base_url
        if configured:
            return configured
        if request is not None:
            raw_proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",", 1)[0].strip().lower()
            proto = raw_proto if raw_proto in {"http", "https"} else (request.url.scheme if request.url.scheme in {"http", "https"} else "http")
            raw_host = (
                request.headers.get("x-forwarded-host")
                or request.headers.get("host")
                or request.url.netloc
                or ""
            ).split(",", 1)[0].strip()
            if raw_host and _SAFE_FORWARDED_HOST_RE.fullmatch(raw_host):
                return f"{proto}://{raw_host}".rstrip("/")
        return f"http://{self._config.server.listen_host}:{self._config.server.listen_port}"

    def _load_or_create_secrets(self) -> tuple[str, str]:
        path = self.secrets_path
        pin = ""
        jwt_secret = ""
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                pin = str(raw.get("oauth_admin_pin") or raw.get("admin_pin") or "").strip()
                jwt_secret = str(raw.get("oauth_jwt_secret") or raw.get("jwt_secret") or "").strip()
            except Exception:
                pass

        changed = False
        if len(pin) < 6:
            pin = secrets.token_urlsafe(12)
            changed = True
        if len(jwt_secret.encode("utf-8")) < 32:
            jwt_secret = secrets.token_hex(32)
            changed = True

        if changed or not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "oauth_admin_pin": pin,
                        "oauth_jwt_secret": jwt_secret,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            if sys.platform != "win32":
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o600)

        # Register into outbound redaction vault so these values can NEVER leave the PC!
        self._redactor.add_exact_secret(pin)
        self._redactor.add_exact_secret(jwt_secret)
        return pin, jwt_secret

    def _load_state(self) -> None:
        with self._lock:
            if self._clients_file.exists():
                try:
                    data = json.loads(self._clients_file.read_text(encoding="utf-8"))
                    for cid, item in (data.get("clients") or {}).items():
                        self._clients[cid] = OAuthClient(
                            client_id=cid,
                            redirect_uris=list(item.get("redirect_uris") or []),
                            client_name=str(item.get("client_name") or "MCP Client"),
                            created_at=int(item.get("created_at") or time.time()),
                            approved=bool(item.get("approved", False)),
                        )
                except Exception:
                    pass

            if self._refresh_file.exists():
                try:
                    data = json.loads(self._refresh_file.read_text(encoding="utf-8"))
                    now = int(time.time())
                    for tok, item in (data.get("tokens") or {}).items():
                        exp = int(item.get("expires_at") or 0)
                        if exp == 0 or exp > now:
                            self._refresh_tokens[tok] = RefreshTokenRecord(
                                token=tok,
                                client_id=str(item.get("client_id") or ""),
                                scope=str(item.get("scope") or " ".join(OAUTH_SCOPES)),
                                resource=str(item.get("resource") or ""),
                                created_at=int(item.get("created_at") or now),
                                expires_at=exp,
                            )
                except Exception:
                    pass

    @staticmethod
    def _write_atomic_bytes(target: Path, data: bytes) -> bool:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(data)
            if sys.platform != "win32":
                with contextlib.suppress(OSError):
                    os.chmod(tmp, 0o600)
            for attempt in range(5):
                try:
                    os.replace(tmp, target)
                    return True
                except PermissionError:
                    time.sleep(0.015 * (attempt + 1))
            return False
        except OSError:
            return False
        finally:
            if tmp.exists():
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _drain_pending_writes(self) -> int:
        written = 0
        with self._persist_io_lock:
            while True:
                with self._persist_lock:
                    if not self._persist_pending:
                        break
                    batch = list(self._persist_pending.items())
                    self._persist_pending.clear()
                for target, (gen, data) in batch:
                    if gen <= self._persist_saved_gen.get(target, 0):
                        continue
                    if self._write_atomic_bytes(target, data):
                        self._persist_saved_gen[target] = gen
                        written += 1
        return written

    def _persist_worker_loop(self) -> None:
        while not self._persist_stop.is_set():
            self._persist_event.wait(timeout=5.0)
            self._persist_event.clear()
            try:
                self._drain_pending_writes()
            except Exception:
                pass

    def _atomic_write_json_bg(self, target: Path, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        with self._persist_lock:
            self._persist_gen += 1
            self._persist_pending[target] = (self._persist_gen, data)
            if self._persist_stop.is_set():
                sync_fallback = True
            else:
                sync_fallback = False
                if self._persist_thread is None or not self._persist_thread.is_alive():
                    self._persist_thread = threading.Thread(
                        target=self._persist_worker_loop,
                        name="wmg-oauth-writer",
                        daemon=True,
                    )
                    self._persist_thread.start()
                self._persist_event.set()
        if sync_fallback:
            self._drain_pending_writes()

    def flush(self) -> int:
        """Synchronously flush all pending OAuth client/refresh-token writes in generation order."""
        return self._drain_pending_writes()

    def close(self, timeout: float = 2.0) -> None:
        """Stop background persistence worker and synchronously flush pending OAuth state."""
        atexit.unregister(self.close)
        self._persist_stop.set()
        self._persist_event.set()
        th = self._persist_thread
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=timeout)
        try:
            self._drain_pending_writes()
        except Exception:
            pass

    def _save_clients_locked(self) -> None:
        payload = {"clients": {cid: asdict(c) for cid, c in self._clients.items()}}
        self._atomic_write_json_bg(self._clients_file, payload)

    def _save_refresh_locked(self) -> None:
        payload = {"tokens": {t: asdict(r) for t, r in self._refresh_tokens.items()}}
        self._atomic_write_json_bg(self._refresh_file, payload)

    def _prune_locked(self) -> None:
        now = int(time.time())
        for code, rec in list(self._codes.items()):
            if rec.used or now - rec.created_at > self._oauth_cfg.code_ttl_s:
                self._codes.pop(code, None)
        for tok, rec in list(self._refresh_tokens.items()):
            if rec.expires_at and now > rec.expires_at:
                self._refresh_tokens.pop(tok, None)

    def _pin_retry_after(self, source_ip: str) -> int:
        now = time.monotonic()
        cutoff = now - _PIN_FAIL_WINDOW_S
        with self._lock:
            ip_retry = 0
            q = self._pin_failures.get(source_ip)
            if q:
                while q and q[0] <= cutoff:
                    q.popleft()
                if len(q) >= _PIN_FAIL_LIMIT:
                    ip_retry = max(1, math.ceil(q[0] + _PIN_FAIL_WINDOW_S - now))

            global_retry = 0
            gq = self._pin_global_failures
            while gq and gq[0] <= cutoff:
                gq.popleft()
            if len(gq) >= _PIN_GLOBAL_FAIL_LIMIT:
                global_retry = max(1, math.ceil(gq[0] + _PIN_FAIL_WINDOW_S - now))

            return max(ip_retry, global_retry)

    def _record_pin_failure(self, source_ip: str) -> int:
        now = time.monotonic()
        with self._lock:
            q = self._pin_failures.setdefault(source_ip, deque())
            q.append(now)
            self._pin_global_failures.append(now)
            while len(self._pin_failures) > 1024:
                self._pin_failures.popitem(last=False)
        return self._pin_retry_after(source_ip)

    def _record_reg_attempt(self, source_ip: str) -> int:
        now = time.monotonic()
        cutoff = now - _REG_RATE_WINDOW_S
        with self._lock:
            q = self._reg_attempts.setdefault(source_ip, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            gq = self._reg_global_attempts
            while gq and gq[0] <= cutoff:
                gq.popleft()
            ip_retry = (
                max(1, math.ceil(q[0] + _REG_RATE_WINDOW_S - now))
                if len(q) >= _REG_RATE_LIMIT
                else 0
            )
            global_retry = (
                max(1, math.ceil(gq[0] + _REG_RATE_WINDOW_S - now))
                if len(gq) >= _REG_GLOBAL_LIMIT
                else 0
            )
            if ip_retry or global_retry:
                return max(ip_retry, global_retry)
            q.append(now)
            gq.append(now)
            while len(self._reg_attempts) > 1024:
                self._reg_attempts.popitem(last=False)
        return 0

    def _clear_pin_failures(self, source_ip: str) -> None:
        with self._lock:
            self._pin_failures.pop(source_ip, None)
            self._pin_global_failures.clear()

    def _protected_resource_metadata(self, request: Request, suffix: str = "") -> dict[str, Any]:
        base = self.public_base_url(request)
        resource = f"{base}/{suffix.lstrip('/')}" if suffix.strip("/") else base
        return {
            "resource": resource,
            "authorization_servers": [base],
            "scopes_supported": list(OAUTH_SCOPES),
            "bearer_methods_supported": ["header"],
        }

    def _authorization_server_metadata(self, request: Request) -> dict[str, Any]:
        base = self.public_base_url(request)
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(OAUTH_SCOPES),
            "authorization_response_iss_parameter_supported": True,
            "resource_parameter_supported": True,
        }

    def _render_consent_page(
        self,
        params: dict[str, str],
        *,
        client_name: str,
        error: str | None = None,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> HTMLResponse:
        hidden = "\n".join(
            f'<input type="hidden" name="{html_lib.escape(k, quote=True)}" '
            f'value="{html_lib.escape(v, quote=True)}" />'
            for k, v in params.items()
        )
        err_block = (
            f'<div class="err" role="alert">{html_lib.escape(error)}</div>' if error else ""
        )
        safe_client = html_lib.escape(client_name)
        safe_redirect = html_lib.escape(params.get("redirect_uri", ""))

        page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<link rel="icon" type="image/x-icon" href="/favicon.ico" />
<title>WinMCP Guard OAuth 2.1 授权确认</title>
<style>
  :root {{
    color-scheme: dark light;
    --bg: #0e0f12;
    --nebula-a: rgba(34, 70, 178, 0.34);
    --nebula-b: rgba(18, 35, 92, 0.16);
    --card: #1b1c20;
    --code: #141519;
    --border: rgba(255, 255, 255, 0.1);
    --text: #e8eaed;
    --muted: #9aa0a6;
    --accent: #8ab4f8;
    --accent-fg: #0b1324;
    --err-bg: rgba(248, 113, 113, 0.14);
    --err-fg: #fca5a5;
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --bg: #ffffff;
      --nebula-a: rgba(173, 211, 255, 0.45);
      --nebula-b: rgba(210, 232, 255, 0.22);
      --card: #ffffff;
      --code: #f5f7fa;
      --border: rgba(15, 23, 42, 0.1);
      --text: #1f1f1f;
      --muted: #5f6368;
      --accent: #1a73e8;
      --accent-fg: #ffffff;
      --err-bg: rgba(198, 40, 40, 0.08);
      --err-fg: #c62828;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 24px;
    background: radial-gradient(ellipse 68% 58% at 50% 42%, var(--nebula-a), var(--nebula-b) 52%, transparent 78%), var(--bg);
    font-family: "Segoe UI Variable Text", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", system-ui, sans-serif;
    color: var(--text); font-size: 14px; line-height: 1.55;
  }}
  .card {{
    width: min(448px, 100%); background: var(--card); border: 1px solid var(--border);
    border-radius: 26px; padding: 30px 28px; box-shadow: 0 18px 48px rgba(0, 0, 0, 0.22);
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; margin-bottom: 18px; font-size: 15px; font-weight: 600; }}
  h1 {{ margin: 0 0 8px; font-size: 20px; font-weight: 500; letter-spacing: -0.02em; }}
  p {{ margin: 0 0 18px; font-size: 14px; color: var(--muted); }}
  .meta {{
    background: var(--code); border: 1px solid var(--border); border-radius: 16px;
    padding: 12px 14px; font-size: 13px; color: var(--muted); margin-bottom: 18px; word-break: break-all;
  }}
  .meta strong {{ color: var(--text); font-weight: 500; }}
  .err {{
    background: var(--err-bg); color: var(--err-fg); border-radius: 14px;
    padding: 10px 14px; font-size: 13px; margin-bottom: 16px;
  }}
  label {{ display: block; font-size: 13px; color: var(--muted); margin-bottom: 8px; }}
  input[type=password] {{
    width: 100%; padding: 12px 16px; border-radius: 999px; border: 1px solid var(--border);
    background: var(--code); color: var(--text); font-size: 14px; outline: none; margin-bottom: 16px;
    transition: border-color 160ms cubic-bezier(0.22, 1, 0.36, 1);
  }}
  input[type=password]:focus {{ border-color: var(--accent); }}
  button {{
    width: 100%; padding: 12px 18px; border: 0; border-radius: 999px; cursor: pointer;
    background: var(--accent); color: var(--accent-fg); font-size: 14px; font-weight: 600;
    transition: opacity 160ms cubic-bezier(0.22, 1, 0.36, 1);
  }}
  button:hover {{ opacity: 0.92; }}
  .foot {{ margin-top: 16px; font-size: 13px; color: var(--muted); text-align: center; }}
</style>
</head>
<body>
  <div class="card">
    <div class="brand">
      <svg width="22" height="22" viewBox="0 0 28 28" fill="none" aria-hidden="true">
        <defs>
          <linearGradient id="g" x1="2" y1="2" x2="26" y2="26" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#06B6D4" />
            <stop offset="52%" stop-color="#22D3EE" />
            <stop offset="100%" stop-color="#2DD4BF" />
          </linearGradient>
        </defs>
        <path d="M14 1.8C15.2 9.4 18.6 12.8 26.2 14C18.6 15.2 15.2 18.6 14 26.2C12.8 18.6 9.4 15.2 1.8 14C9.4 12.8 12.8 9.4 14 1.8Z" fill="url(#g)" />
      </svg>
      <span>WinMCP Guard</span>
    </div>
    <h1>授权远程 AI 接入你的 Windows 电脑</h1>
    <p>验证本地管理员 PIN 后，客户端将通过策略防火墙与实时审批通道访问受控 MCP 工具。</p>
    <div class="meta">
      <div><strong>客户端：</strong>{safe_client}</div>
      <div style="margin-top:6px;"><strong>回调地址：</strong>{safe_redirect}</div>
    </div>
    {err_block}
    <form method="post" action="authorize">
      {hidden}
      <label for="pin">管理员 PIN（保存在本地 secrets.local.json）</label>
      <input id="pin" name="pin" type="password" autocomplete="current-password" placeholder="输入 Admin PIN" required autofocus />
      <button type="submit">批准授权并连接</button>
    </form>
    <div class="foot">高危操作、删除文件与越界写入仍受本地护栏与实时审批保护</div>
  </div>
</body>
</html>"""
        return HTMLResponse(
            content=page,
            status_code=status_code,
            headers={"Cache-Control": "no-store", **(headers or {})},
        )

    def _validate_authorize(self, params: dict[str, str]) -> tuple[OAuthClient | None, str | None]:
        if params.get("response_type") != "code":
            return None, "Only response_type=code is supported"
        cid = params.get("client_id", "")
        redirect_uri = params.get("redirect_uri", "")
        if not cid or not redirect_uri:
            return None, "Missing client_id or redirect_uri"
        with self._lock:
            client = self._clients.get(cid)
        if client is None:
            return None, "Unknown client_id (re-register via /oauth/register)"
        if redirect_uri not in client.redirect_uris:
            return client, "redirect_uri is not registered for this client"
        if not params.get("code_challenge"):
            return client, "Missing PKCE code_challenge"
        if params.get("code_challenge_method", "S256") != "S256":
            return client, "Only code_challenge_method=S256 is supported"
        return client, None

    def issue_access_token(
        self,
        *,
        client_id: str,
        scope: str,
        resource: str,
        issuer: str,
        subject: str = "win-mcp-owner",
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "iss": issuer.rstrip("/"),
            "sub": subject,
            "aud": resource.rstrip("/"),
            "iat": now,
            "client_id": client_id,
            "scope": scope,
        }
        if self._oauth_cfg.access_token_ttl_s > 0:
            payload["exp"] = now + self._oauth_cfg.access_token_ttl_s
        return jwt.encode(payload, self._jwt_secret, algorithm="HS256")

    def verify_request(self, request: Request) -> dict[str, Any]:
        if not self._oauth_cfg.enabled:
            return {"sub": "anonymous", "scope": " ".join(OAUTH_SCOPES), "auth": "disabled"}

        if self._oauth_cfg.allow_localhost_no_auth:
            client_host = request.client.host if request.client else ""
            has_fwd = any(
                request.headers.get(h)
                for h in _LOCALHOST_PROXY_HEADERS
            )
            host_ok = _is_loopback_origin_or_host(request.headers.get("host") or "")
            origin_hdr = (request.headers.get("origin") or "").strip()
            origin_ok = (not origin_hdr) or _is_loopback_origin_or_host(origin_hdr)
            if client_host in {"127.0.0.1", "::1", "testclient"} and not has_fwd and host_ok and origin_ok:
                return {"sub": "localhost", "scope": " ".join(OAUTH_SCOPES), "auth": "localhost"}

        auth_hdr = request.headers.get("authorization") or ""
        token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
        base = self.public_base_url(request)
        www_auth = (
            f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource", '
            f'scope="{" ".join(OAUTH_SCOPES)}"'
        )
        if not token:
            raise HTTPException(
                status_code=401,
                detail="Missing OAuth bearer token",
                headers={"WWW-Authenticate": www_auth},
            )

        valid_audiences = list({
            base,
            f"{base}/",
            f"{base}/mcp",
            f"{base}/mcp/",
        })
        try:
            claims = jwt.decode(
                token,
                self._jwt_secret,
                algorithms=["HS256"],
                audience=valid_audiences,
                issuer=base,
                options={"require": ["iat", "aud", "iss"]},
            )
        except jwt.PyJWTError as exc:
            self._event_bus.emit(
                kind="system",
                tool="oauth",
                outcome="denied",
                risk="medium",
                summary="Rejected invalid OAuth bearer token",
                detail=str(exc),
            )
            raise HTTPException(
                status_code=401,
                detail=f"Invalid or expired OAuth bearer token: {exc}",
                headers={"WWW-Authenticate": www_auth},
            ) from exc
        return claims

    def mount_routes(self, app: FastAPI) -> None:
        @app.get("/.well-known/oauth-protected-resource")
        async def well_known_resource_root(request: Request):
            return _no_store_json(self._protected_resource_metadata(request))

        @app.get("/.well-known/oauth-protected-resource/{resource_path:path}")
        async def well_known_resource_path(resource_path: str, request: Request):
            return _no_store_json(self._protected_resource_metadata(request, suffix=resource_path))

        @app.get("/.well-known/oauth-authorization-server")
        async def well_known_auth_server(request: Request):
            return _no_store_json(self._authorization_server_metadata(request))

        @app.get("/.well-known/openid-configuration")
        async def well_known_oidc(request: Request):
            return _no_store_json(self._authorization_server_metadata(request))

        @app.post("/oauth/register")
        async def oauth_register(request: Request):
            source_ip = self._client_source_ip(request)
            retry_after = self._record_reg_attempt(source_ip)
            if retry_after:
                return JSONResponse(
                    {
                        "error": "temporarily_unavailable",
                        "error_description": f"Too many registration requests; retry after {retry_after}s",
                    },
                    status_code=429,
                    headers={"Cache-Control": "no-store", "Retry-After": str(retry_after)},
                )
            try:
                body = await request.json()
            except Exception:
                return _no_store_json(
                    {"error": "invalid_client_metadata", "error_description": "Body must be JSON"},
                    status_code=400,
                )
            raw_redirects = body.get("redirect_uris")
            if not isinstance(raw_redirects, list) or not raw_redirects or len(raw_redirects) > 10:
                return _no_store_json(
                    {"error": "invalid_redirect_uri", "error_description": "Provide 1-10 redirect_uris"},
                    status_code=400,
                )
            redirect_uris: list[str] = []
            for item in raw_redirects:
                if not isinstance(item, str):
                    return _no_store_json(
                        {"error": "invalid_redirect_uri", "error_description": "redirect_uris must be strings"},
                        status_code=400,
                    )
                err = _validate_redirect_uri(item)
                if err:
                    return _no_store_json(
                        {"error": "invalid_redirect_uri", "error_description": err}, status_code=400
                    )
                redirect_uris.append(item)

            client_name = str(body.get("client_name") or "MCP Client")[:160]
            reg_key = (client_name, tuple(sorted(set(redirect_uris))))

            with self._lock:
                self._prune_locked()
                for existing in self._clients.values():
                    if (existing.client_name, tuple(sorted(set(existing.redirect_uris)))) == reg_key:
                        return _no_store_json(
                            {
                                "client_id": existing.client_id,
                                "client_id_issued_at": existing.created_at,
                                "client_name": existing.client_name,
                                "redirect_uris": existing.redirect_uris,
                                "grant_types": ["authorization_code", "refresh_token"],
                                "response_types": ["code"],
                                "token_endpoint_auth_method": "none",
                            },
                            status_code=200,
                        )

                if len(self._clients) >= _MAX_CLIENTS:
                    # Evict oldest unapproved client(s) first so anonymous spam can never DoS registration
                    unapproved = sorted(
                        (c for c in self._clients.values() if not c.approved),
                        key=lambda c: c.created_at,
                    )
                    if unapproved:
                        self._clients.pop(unapproved[0].client_id, None)
                    else:
                        return _no_store_json(
                            {"error": "temporarily_unavailable", "error_description": "Client registry full"},
                            status_code=503,
                        )

                client_id = "wmg-" + secrets.token_urlsafe(20)
                client = OAuthClient(
                    client_id=client_id,
                    redirect_uris=redirect_uris,
                    client_name=client_name,
                )
                self._clients[client_id] = client
                self._save_clients_locked()

            self._event_bus.emit(
                kind="system",
                tool="oauth",
                outcome="info",
                risk="low",
                summary=f"Registered OAuth client '{client_name}'",
                detail=client_id,
            )
            return _no_store_json(
                {
                    "client_id": client.client_id,
                    "client_id_issued_at": client.created_at,
                    "client_name": client.client_name,
                    "redirect_uris": client.redirect_uris,
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                },
                status_code=201,
            )

        @app.get("/oauth/authorize")
        async def oauth_authorize_get(request: Request) -> Response:
            params = {k: v for k, v in request.query_params.items()}
            client, err = self._validate_authorize(params)
            cname = client.client_name if client else "Unknown Client"
            return self._render_consent_page(params, client_name=cname, error=err)

        @app.post("/oauth/authorize")
        async def oauth_authorize_post(request: Request) -> Response:
            form = await request.form()
            params = {k: str(v) for k, v in form.items() if k != "pin"}
            client, err = self._validate_authorize(params)
            cname = client.client_name if client else "Unknown Client"
            if err or client is None:
                return self._render_consent_page(params, client_name=cname, error=err or "Invalid client")

            source_ip = self._client_source_ip(request)
            retry_after = self._pin_retry_after(source_ip)
            if retry_after:
                return self._render_consent_page(
                    params,
                    client_name=cname,
                    error=f"PIN 错误次数过多，请 {retry_after} 秒后重试。",
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )

            submitted_pin = str(form.get("pin") or "")
            if not hmac.compare_digest(submitted_pin, self._admin_pin):
                retry = self._record_pin_failure(source_ip)
                self._event_bus.emit(
                    kind="system",
                    tool="oauth",
                    outcome="denied",
                    risk="high",
                    summary=f"Failed OAuth PIN attempt from {source_ip}",
                    detail=cname,
                )
                if retry:
                    return self._render_consent_page(
                        params,
                        client_name=cname,
                        error=f"PIN 错误次数过多，请 {retry} 秒后重试。",
                        status_code=429,
                        headers={"Retry-After": str(retry)},
                    )
                return self._render_consent_page(params, client_name=cname, error="管理员 PIN 不正确，请重试。")

            self._clear_pin_failures(source_ip)

            code = secrets.token_urlsafe(32)
            base = self.public_base_url(request)
            resource = (params.get("resource") or base).rstrip("/")
            scope = _intersect_requested_scopes(params.get("scope"))

            with self._lock:
                self._prune_locked()
                if len(self._codes) >= _MAX_CODES:
                    return self._render_consent_page(
                        params, client_name=cname, error="Too many pending authorization requests"
                    )
                client.approved = True
                self._save_clients_locked()
                self._codes[code] = AuthCodeRecord(
                    code=code,
                    client_id=client.client_id,
                    redirect_uri=params["redirect_uri"],
                    scope=scope,
                    resource=resource,
                    code_challenge=params["code_challenge"],
                    code_challenge_method=params.get("code_challenge_method", "S256"),
                )

            self._event_bus.emit(
                kind="system",
                tool="oauth",
                outcome="approved",
                risk="low",
                summary=f"Issued OAuth auth code for '{cname}'",
                detail=resource,
            )

            query = {"code": code, "iss": base}
            if params.get("state"):
                query["state"] = params["state"]
            sep = "&" if "?" in params["redirect_uri"] else "?"
            return RedirectResponse(f"{params['redirect_uri']}{sep}{urlencode(query)}", status_code=302)

        @app.post("/oauth/token")
        async def oauth_token(request: Request) -> JSONResponse:
            form = await request.form()
            grant_type = str(form.get("grant_type") or "")
            base = self.public_base_url(request)

            # Support optional HTTP Basic client_id fallback per RFC 6749
            basic_client_id = ""
            auth_hdr = request.headers.get("authorization") or ""
            if auth_hdr.lower().startswith("basic "):
                try:
                    decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8", errors="ignore")
                    basic_client_id = decoded.split(":", 1)[0]
                except Exception:
                    pass

            if grant_type == "authorization_code":
                code = str(form.get("code") or "")
                client_id = str(form.get("client_id") or basic_client_id)
                redirect_uri = str(form.get("redirect_uri") or "")
                verifier = str(form.get("code_verifier") or "")

                with self._lock:
                    self._prune_locked()
                    rec = self._codes.get(code)
                    if not rec or rec.used:
                        return _no_store_json(
                            {"error": "invalid_grant", "error_description": "Unknown or used code"},
                            status_code=400,
                        )
                    if rec.client_id != client_id or rec.redirect_uri != redirect_uri:
                        return _no_store_json(
                            {"error": "invalid_grant", "error_description": "Client or redirect_uri mismatch"},
                            status_code=400,
                        )
                    if not _verify_pkce_s256(rec.code_challenge, verifier):
                        return _no_store_json(
                            {"error": "invalid_grant", "error_description": "PKCE S256 verification failed"},
                            status_code=400,
                        )
                    rec.used = True
                    self._codes.pop(code, None)

                    refresh_tok = "wmg_rt_" + secrets.token_urlsafe(32)
                    now = int(time.time())
                    exp = now + self._oauth_cfg.refresh_token_ttl_s if self._oauth_cfg.refresh_token_ttl_s > 0 else 0
                    self._refresh_tokens[refresh_tok] = RefreshTokenRecord(
                        token=refresh_tok,
                        client_id=client_id,
                        scope=rec.scope,
                        resource=rec.resource or base,
                        created_at=now,
                        expires_at=exp,
                    )
                    self._save_refresh_locked()

                access_tok = self.issue_access_token(
                    client_id=client_id,
                    scope=rec.scope,
                    resource=rec.resource or base,
                    issuer=base,
                )
                self._event_bus.emit(
                    kind="system",
                    tool="oauth",
                    outcome="approved",
                    risk="low",
                    summary=f"OAuth access token issued to {client_id}",
                )
                body: dict[str, Any] = {
                    "access_token": access_tok,
                    "token_type": "Bearer",
                    "scope": rec.scope,
                    "refresh_token": refresh_tok,
                }
                if self._oauth_cfg.access_token_ttl_s > 0:
                    body["expires_in"] = self._oauth_cfg.access_token_ttl_s
                return _no_store_json(body)

            if grant_type == "refresh_token":
                raw_rt = str(form.get("refresh_token") or "")
                client_id = str(form.get("client_id") or basic_client_id).strip()
                with self._lock:
                    self._prune_locked()
                    old = self._refresh_tokens.get(raw_rt)
                    if not old or not client_id or old.client_id != client_id:
                        return _no_store_json(
                            {"error": "invalid_grant", "error_description": "Invalid or expired refresh_token"},
                            status_code=400,
                        )
                    # Rotate refresh token
                    self._refresh_tokens.pop(raw_rt, None)
                    new_rt = "wmg_rt_" + secrets.token_urlsafe(32)
                    now = int(time.time())
                    exp = now + self._oauth_cfg.refresh_token_ttl_s if self._oauth_cfg.refresh_token_ttl_s > 0 else 0
                    self._refresh_tokens[new_rt] = RefreshTokenRecord(
                        token=new_rt,
                        client_id=old.client_id,
                        scope=old.scope,
                        resource=old.resource or base,
                        created_at=now,
                        expires_at=exp,
                    )
                    self._save_refresh_locked()

                access_tok = self.issue_access_token(
                    client_id=old.client_id,
                    scope=old.scope,
                    resource=old.resource or base,
                    issuer=base,
                )
                body = {
                    "access_token": access_tok,
                    "token_type": "Bearer",
                    "scope": old.scope,
                    "refresh_token": new_rt,
                }
                if self._oauth_cfg.access_token_ttl_s > 0:
                    body["expires_in"] = self._oauth_cfg.access_token_ttl_s
                return _no_store_json(body)

            return _no_store_json({"error": "unsupported_grant_type"}, status_code=400)
