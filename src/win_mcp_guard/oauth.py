from __future__ import annotations

import base64
import hashlib
import html as html_lib
import json
import math
import secrets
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

OAUTH_SCOPES = ("agent",)
AGENT_SCOPE = OAUTH_SCOPES[0]

_PIN_FAIL_LIMIT = 5
_PIN_FAIL_WINDOW_S = 300
_MAX_CODES = 512
_LOCALHOST = frozenset({"127.0.0.1", "localhost", "::1"})
_GOOGLE_REDIRECT_HOSTS = ("accounts.google.com", "gemini.google.com")
_GOOGLE_REDIRECT_DOMAINS = ("google.com", "googleusercontent.com")
_REFRESH_PREFIX = "wmg_rt_"


@dataclass
class OAuthClient:
    client_id: str
    redirect_uris: list[str] = field(default_factory=list)
    client_name: str = "MCP Client"
    created_at: int = field(default_factory=lambda: int(time.time()))
    approved: bool = False


@dataclass
class AuthCodeRecord:
    code_hash: str
    client_id: str
    redirect_uri: str
    scope: str
    resource: str
    code_challenge: str
    code_challenge_method: str
    created_at: int = field(default_factory=lambda: int(time.time()))


@dataclass
class RefreshTokenRecord:
    token_hash: str
    client_id: str
    resource: str
    created_at: int = field(default_factory=lambda: int(time.time()))
    expires_at: int = 0
    scope: str = AGENT_SCOPE
    family: str = ""
    rotated_at: int = 0
    replaced_by: str = ""


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _allowed_redirect_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    if host in _LOCALHOST:
        return True
    if host in _GOOGLE_REDIRECT_HOSTS:
        return True
    return any(host == d or host.endswith("." + d) for d in _GOOGLE_REDIRECT_DOMAINS)


def _validate_redirect_uri(uri: str) -> str | None:
    if not uri or len(uri) > 2048:
        return "redirect_uri is empty or too long"
    parsed = urlsplit(uri)
    if not parsed.scheme or parsed.fragment:
        return "redirect_uri must be absolute and must not contain a fragment"
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "redirect_uri must use http or https with a host"
    if parsed.username or parsed.password:
        return "redirect_uri must not embed credentials"
    host = parsed.hostname or ""
    if not _allowed_redirect_host(host):
        return "redirect_uri host is not allowlisted (loopback or Google hosts only)"
    if host in _LOCALHOST - {"localhost"}:
        try:
            parsed.port
        except ValueError:
            return "redirect_uri has an invalid port"
    if host == "localhost" and parsed.port is None:
        return "localhost redirect_uri must specify a loopback port"
    return None


def _verify_pkce_s256(code_challenge: str, code_verifier: str) -> bool:
    if not code_verifier or len(code_verifier) < 43 or len(code_verifier) > 128:
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii", errors="ignore")).digest()
    expected = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return secrets.compare_digest(expected, code_challenge)


def _no_store_json(data: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers={"Cache-Control": "no-store"})


def _oauth_error(
    error: str,
    description: str,
    status_code: int = 400,
    *,
    extras: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {"error": error, "error_description": description}
    if extras:
        body.update(extras)
    response = _no_store_json(body, status_code=status_code)
    for key, value in (headers or {}).items():
        response.headers[key] = value
    return response


class OAuthServer:
    """Standalone RFC 9728 / 8414 / 7591 / 7636 OAuth 2.1 provider for remote AI agents.

    Single ``agent`` scope; owner password (or fallback admin PIN) consent; one-time
    authorization codes; JWT access tokens; hashed refresh tokens with a rotation grace
    window; permanent, idempotent revocation.
    """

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
        self._revoked_file = self._state_dir / "oauth_revoked.json"

        self._lock = threading.RLock()
        self._clients: dict[str, OAuthClient] = {}
        self._codes: dict[str, AuthCodeRecord] = {}
        self._refresh_tokens: dict[str, RefreshTokenRecord] = {}
        self._pin_failures: OrderedDict[str, deque[float]] = OrderedDict()
        # Verification cache: raw token -> (claims, valid_until). Values are copies.
        self._token_cache: OrderedDict[str, tuple[dict[str, Any], float]] = OrderedDict()
        # Revoked tokens: token hash -> expiry (epoch seconds, 0 = unknown).
        self._revoked_access: dict[str, int] = {}
        self._revoke_hits: dict[str, deque[float]] = {}
        # Grace replays are process-local; persistence stores only hashes.
        self._refresh_grace: dict[str, str] = {}

        self._dynamic_public_base_url: str | None = self._configured_base_url()
        self._admin_pin, self._jwt_secret = self._load_or_create_secrets()
        self._load_state()

    @property
    def admin_pin(self) -> str:
        return self._admin_pin

    @property
    def owner_password_configured(self) -> bool:
        return bool(self._oauth_cfg.owner_password)

    @property
    def secrets_path(self) -> Path:
        return self._config.resolve_local_path(self._oauth_cfg.secrets_file)

    def _configured_base_url(self) -> str | None:
        public = self._config.server.public_base_url or self._config.tunnel.public_base_url
        return public.rstrip("/") if public else None

    def set_public_base_url(self, url: str | None) -> None:
        with self._lock:
            self._dynamic_public_base_url = url.rstrip("/") if url else None
            self._token_cache.clear()

    def public_base_url(self, request: Request | None = None) -> str:
        with self._lock:
            configured = self._dynamic_public_base_url
        if configured:
            return configured
        if request is not None:
            proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
            host = (
                request.headers.get("x-forwarded-host")
                or request.headers.get("host")
                or request.url.netloc
            )
            return f"{proto}://{host}".rstrip("/")
        return f"http://{self._config.server.listen_host}:{self._config.server.listen_port}"

    def _load_or_create_secrets(self) -> tuple[str, str]:
        path = self.secrets_path
        pin = ""
        jwt_secret = ""
        if path.exists():
            try:
                raw = self._read_secrets_file(path)
                pin = raw.get("oauth_admin_pin") or raw.get("admin_pin") or ""
                jwt_secret = raw.get("oauth_jwt_secret") or raw.get("jwt_secret") or ""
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
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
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
            tmp.replace(path)

        # Register into outbound redaction vault so these values can NEVER leave the PC!
        self._redactor.add_exact_secret(pin)
        self._redactor.add_exact_secret(jwt_secret)
        return pin, jwt_secret

    @staticmethod
    def _read_secrets_file(path: Path) -> dict[str, Any]:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v).strip() for k, v in data.items() if v is not None}

    def _check_owner_secret(self, submitted: str) -> bool:
        configured = self._oauth_cfg.owner_password
        expected = configured if configured else self._admin_pin
        if not expected or not submitted:
            return False
        return secrets.compare_digest(submitted.encode("utf-8"), expected.encode("utf-8"))

    def _load_state(self) -> None:
        with self._lock:
            if self._clients_file.exists():
                try:
                    data = json.loads(self._clients_file.read_text(encoding="utf-8"))
                    for cid, item in (data.get("clients") or {}).items():
                        self._clients[str(cid)] = OAuthClient(
                            client_id=str(cid),
                            redirect_uris=list(item.get("redirect_uris") or []),
                            client_name=str(item.get("client_name") or "MCP Client"),
                            created_at=int(item.get("created_at") or time.time()),
                            approved=bool(item.get("approved", False)),
                        )
                except Exception:
                    self._clients.clear()

            if self._refresh_file.exists():
                try:
                    data = json.loads(self._refresh_file.read_text(encoding="utf-8"))
                    now = int(time.time())
                    for key, item in (data.get("tokens") or {}).items():
                        exp = int(item.get("expires_at") or 0)
                        if exp and exp <= now:
                            continue
                        self._refresh_tokens[str(key)] = RefreshTokenRecord(
                            token_hash=str(item.get("token_hash") or key),
                            client_id=str(item.get("client_id") or ""),
                            resource=str(item.get("resource") or ""),
                            created_at=int(item.get("created_at") or now),
                            expires_at=exp,
                            scope=str(item.get("scope") or AGENT_SCOPE),
                            family=str(item.get("family") or str(key)),
                            rotated_at=int(item.get("rotated_at") or 0),
                            replaced_by=str(item.get("replaced_by") or ""),
                        )
                except Exception:
                    self._refresh_tokens.clear()

            if self._revoked_file.exists():
                try:
                    data = json.loads(self._revoked_file.read_text(encoding="utf-8"))
                    now = int(time.time())
                    for token_hash, exp in (data.get("tokens") or {}).items():
                        expiry = int(exp or 0)
                        if expiry and expiry <= now:
                            continue
                        self._revoked_access[str(token_hash)] = expiry
                except Exception:
                    self._revoked_access.clear()

    def _save_clients_locked(self) -> None:
        payload = {"clients": {cid: asdict(c) for cid, c in self._clients.items()}}
        tmp = self._clients_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._clients_file)

    def _save_refresh_locked(self) -> None:
        payload = {"tokens": {h: asdict(r) for h, r in self._refresh_tokens.items()}}
        tmp = self._refresh_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._refresh_file)

    def _save_revoked_locked(self) -> None:
        payload = {"tokens": dict(self._revoked_access)}
        tmp = self._revoked_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._revoked_file)

    def _prune_locked(self) -> None:
        now = int(time.time())
        for code_hash, rec in list(self._codes.items()):
            if now - rec.created_at > self._oauth_cfg.code_ttl_s:
                self._codes.pop(code_hash, None)
        changed = False
        for token_hash, rec in list(self._refresh_tokens.items()):
            if rec.expires_at and now > rec.expires_at:
                self._refresh_tokens.pop(token_hash, None)
                self._refresh_grace.pop(token_hash, None)
                changed = True
            elif (
                rec.rotated_at
                and self._oauth_cfg.refresh_grace_s >= 0
                and now - rec.rotated_at > self._oauth_cfg.refresh_grace_s
            ):
                # Rotation replay window closed: the old token is now permanently invalid.
                self._refresh_tokens.pop(token_hash, None)
                self._refresh_grace.pop(token_hash, None)
                changed = True
        if changed:
            self._save_refresh_locked()
        revoked_changed = False
        for token_hash, exp in list(self._revoked_access.items()):
            if exp and exp <= now:
                self._revoked_access.pop(token_hash, None)
                revoked_changed = True
        if revoked_changed:
            self._save_revoked_locked()

    def _pin_retry_after(self, source_ip: str) -> int:
        now = time.monotonic()
        cutoff = now - _PIN_FAIL_WINDOW_S
        with self._lock:
            q = self._pin_failures.get(source_ip)
            if not q:
                return 0
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) < _PIN_FAIL_LIMIT:
                return 0
            return max(1, math.ceil(q[0] + _PIN_FAIL_WINDOW_S - now))

    def _record_pin_failure(self, source_ip: str) -> int:
        now = time.monotonic()
        with self._lock:
            q = self._pin_failures.setdefault(source_ip, deque())
            q.append(now)
            while len(self._pin_failures) > 1024:
                self._pin_failures.popitem(last=False)
        return self._pin_retry_after(source_ip)

    def _clear_pin_failures(self, source_ip: str) -> None:
        with self._lock:
            self._pin_failures.pop(source_ip, None)

    def _protected_resource_metadata(self, request: Request, suffix: str = "") -> dict[str, Any]:
        base = self.public_base_url(request)
        resource = f"{base}/{suffix.lstrip('/')}" if suffix.strip("/") else base
        return {
            "resource": resource,
            "authorization_servers": [base],
            "scopes_supported": list(OAUTH_SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": "WinMCP Guard MCP endpoint",
        }

    def _authorization_server_metadata(self, request: Request) -> dict[str, Any]:
        base = self.public_base_url(request)
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "registration_endpoint": f"{base}/register",
            "revocation_endpoint": f"{base}/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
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
        scope = AGENT_SCOPE
        pin_mode = not self.owner_password_configured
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
        auth_label = (
            "Owner password（config：oauth.owner_password）"
            if not pin_mode
            else "管理员 PIN（保存在本地 secrets.local.json）"
        )
        auth_placeholder = "输入 Owner Password" if not pin_mode else "输入 Admin PIN"
        safe_scope = html_lib.escape(scope)
        safe_resource = html_lib.escape(params.get("resource") or "默认 /mcp 端点")
        page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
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
    <p>验证 owner password 或本地管理员 PIN 后，客户端将通过策略防火墙与实时审批通道访问受控 MCP 工具（单一 scope）。</p>
    <div class="meta">
      <div><strong>客户端：</strong>{safe_client}</div>
      <div style="margin-top:6px;"><strong>Scope：</strong>{safe_scope}</div>
      <div style="margin-top:6px;"><strong>Resource：</strong>{safe_resource}</div>
      <div style="margin-top:6px;"><strong>回调地址：</strong>{safe_redirect}</div>
    </div>
    {err_block}
    <form method="post" action="/authorize">
      {hidden}
      <label for="pin">{auth_label}</label>
      <input id="pin" name="pin" type="password" autocomplete="current-password" placeholder="{auth_placeholder}" required autofocus />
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
            return None, "Unknown client_id (re-register via /register)"
        if redirect_uri not in client.redirect_uris:
            return client, "redirect_uri is not registered for this client"
        if not params.get("code_challenge"):
            return client, "Missing PKCE code_challenge"
        if params.get("code_challenge_method", "S256") != "S256":
            return client, "Only code_challenge_method=S256 is supported"
        scope = params.get("scope", "").strip()
        if scope and scope != AGENT_SCOPE:
            return client, f"Unsupported scope (only '{AGENT_SCOPE}' is available)"
        return client, None

    def issue_access_token(
        self,
        *,
        client_id: str,
        scope: str,
        resource: str,
        issuer: str,
        subject: str = "win-mcp-owner",
    ) -> tuple[str, int]:
        now = int(time.time())
        expires_in = self._oauth_cfg.access_token_ttl_s
        payload: dict[str, Any] = {
            "iss": issuer.rstrip("/"),
            "sub": subject,
            "aud": resource.rstrip("/"),
            "iat": now,
            "exp": now + expires_in,
            "client_id": client_id,
            "scope": scope,
        }
        return jwt.encode(payload, self._jwt_secret, algorithm="HS256"), expires_in

    def _audiences(self, base: str) -> list[str]:
        known = [base]
        with self._lock:
            configured = self._dynamic_public_base_url or self._configured_base_url() or base
        if configured not in known:
            known.append(configured)
        audiences: list[str] = []
        for item in known:
            item = item.rstrip("/")
            for candidate in (item, f"{item}/", f"{item}/mcp", f"{item}/mcp/"):
                if candidate not in audiences:
                    audiences.append(candidate)
        return audiences

    def _cache_put_locked(self, token: str, claims: dict[str, Any], valid_until: float) -> None:
        self._token_cache[token] = (claims, valid_until)
        self._token_cache.move_to_end(token)
        while len(self._token_cache) > self._oauth_cfg.token_cache_max:
            self._token_cache.popitem(last=False)

    def verify_request(self, request: Request) -> dict[str, Any]:
        oauth_enabled = self._oauth_cfg.enabled
        if not oauth_enabled:
            return {"sub": "anonymous", "scope": AGENT_SCOPE, "auth": "disabled"}

        if self._oauth_cfg.allow_localhost_no_auth:
            client_host = request.client.host if request.client else ""
            has_fwd = any(
                request.headers.get(h)
                for h in ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "forwarded")
            )
            if client_host in {"127.0.0.1", "::1"} and not has_fwd:
                return {"sub": "localhost", "scope": AGENT_SCOPE, "auth": "localhost"}

        auth_hdr = request.headers.get("authorization") or ""
        token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
        base = self.public_base_url(request)
        www_auth = (
            f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource", '
            f'scope="{AGENT_SCOPE}"'
        )
        if not token:
            raise HTTPException(
                status_code=401,
                detail="Missing OAuth bearer token",
                headers={"WWW-Authenticate": www_auth},
            )

        now = time.monotonic()
        token_hash = _hash_token(token)
        audiences = self._audiences(base)
        with self._lock:
            cached = self._token_cache.get(token)
            if cached is not None and cached[1] > now:
                self._token_cache.move_to_end(token)
                claims = dict(cached[0])
                return claims

            expired = self._revoked_access.get(token_hash)
            if expired or token_hash in self._revoked_access:
                raise HTTPException(
                    status_code=401,
                    detail="OAuth bearer token has been revoked",
                    headers={"WWW-Authenticate": www_auth},
                )

            try:
                claims = jwt.decode(
                    token,
                    self._jwt_secret,
                    algorithms=["HS256"],
                    audience=audiences,
                    issuer=base if not self._dynamic_public_base_url else self._dynamic_public_base_url,
                    options={"require": ["iat", "aud", "iss", "exp"]},
                )
            except jwt.ExpiredSignatureError as exc:
                raise HTTPException(
                    status_code=401,
                    detail="OAuth bearer token expired",
                    headers={"WWW-Authenticate": www_auth},
                ) from exc
            except jwt.PyJWTError as exc:
                claims = None
                decode_error = str(exc)
            else:
                decode_error = ""

            if claims is None:
                self._event_bus.emit(
                    kind="system",
                    tool="oauth",
                    outcome="denied",
                    risk="medium",
                    summary="Rejected invalid OAuth bearer token",
                    detail=decode_error,
                )
                raise HTTPException(
                    status_code=401,
                    detail=f"Invalid OAuth bearer token: {decode_error}",
                    headers={"WWW-Authenticate": www_auth},
                )

            granted = str(claims.get("scope") or "")
            if AGENT_SCOPE not in granted.split():
                raise HTTPException(
                    status_code=403,
                    detail="OAuth token lacks the required 'agent' scope",
                    headers={"WWW-Authenticate": www_auth},
                )

            ttl = self._oauth_cfg.token_cache_ttl_s
            if ttl > 0:
                remaining = float(claims["exp"]) - time.time()
                if remaining > 0:
                    self._cache_put_locked(token, claims, now + min(float(ttl), remaining))
            return claims

    def _request_allowed(self, request: Request) -> bool:
        host = (request.headers.get("host") or "").split(":", 1)[0].strip("[]").lower()
        parsed_host = request.url.hostname or ""
        host = host or (parsed_host or "").lower()
        allowed = {urlsplit(item).hostname for item in self._config.server.allowed_origins if urlsplit(item).hostname}
        public = self._dynamic_public_base_url or self._configured_base_url()
        if public:
            allowed.add(urlsplit(public).hostname)
        if not (host in _LOCALHOST or host in allowed):
            return False
        origin = request.headers.get("origin")
        if not origin:
            return True
        if origin == "*":
            return False
        parsed = urlsplit(origin)
        origin_host = (parsed.hostname or "").lower()
        return origin_host in _LOCALHOST or origin_host in allowed

    def _check_oauth_request(self, request: Request) -> None:
        if not self._request_allowed(request):
            raise HTTPException(status_code=403, detail="OAuth request host or origin is not allowed")

    def _revoke_rate_ok(self, request: Request) -> bool:
        source = request.client.host if request.client else "unknown"
        now = time.monotonic()
        with self._lock:
            q = self._revoke_hits.setdefault(source, deque())
            while q and q[0] <= now - 60:
                q.popleft()
            if len(q) >= 60:
                return False
            q.append(now)
            return True

    def mount_routes(self, app: FastAPI) -> None:
        @app.get("/.well-known/oauth-protected-resource")
        async def well_known_resource_root(request: Request) -> Response:
            return _no_store_json(self._protected_resource_metadata(request))

        @app.get("/.well-known/oauth-protected-resource/{resource_path:path}")
        async def well_known_resource_path(resource_path: str, request: Request) -> Response:
            return _no_store_json(self._protected_resource_metadata(request, suffix=resource_path))

        @app.get("/.well-known/oauth-authorization-server")
        async def well_known_auth_server(request: Request) -> Response:
            return _no_store_json(self._authorization_server_metadata(request))

        @app.get("/.well-known/oauth-authorization-server/{path:path}")
        async def well_known_auth_server_path(path: str, request: Request) -> Response:
            return _no_store_json(self._authorization_server_metadata(request))

        @app.get("/.well-known/openid-configuration")
        async def well_known_oidc(request: Request) -> Response:
            return _no_store_json(self._authorization_server_metadata(request))

        async def oauth_register(request: Request) -> Response:
            self._check_oauth_request(request)
            try:
                body = await request.json()
            except Exception:
                return _oauth_error(
                    "invalid_client_metadata",
                    "Body must be JSON",
                    status_code=400,
                )
            if not isinstance(body, dict):
                return _oauth_error(
                    "invalid_client_metadata", "Body must be a JSON object", status_code=400
                )
            raw_redirects = body.get("redirect_uris")
            if not isinstance(raw_redirects, list) or not raw_redirects or len(raw_redirects) > 10:
                return _oauth_error(
                    "invalid_redirect_uri", "Provide 1-10 redirect_uris", status_code=400
                )
            redirect_uris: list[str] = []
            for item in raw_redirects:
                if not isinstance(item, str):
                    return _oauth_error(
                        "invalid_redirect_uri", "redirect_uris must be strings", status_code=400
                    )
                err = _validate_redirect_uri(item)
                if err:
                    return _oauth_error("invalid_redirect_uri", err, status_code=400)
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

                if len(self._clients) >= self._oauth_cfg.max_clients:
                    return _oauth_error(
                        "temporarily_unavailable",
                        "Client registry full",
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

        async def oauth_authorize_get(request: Request) -> Response:
            self._check_oauth_request(request)
            params = {k: v for k, v in request.query_params.items()}
            client, err = self._validate_authorize(params)
            cname = client.client_name if client else "Unknown Client"
            return self._render_consent_page(params, client_name=cname, error=err)

        async def oauth_authorize_post(request: Request) -> Response:
            self._check_oauth_request(request)
            form = await request.form()
            params = {k: str(v) for k, v in form.items() if k != "pin"}
            client, err = self._validate_authorize(params)
            cname = client.client_name if client else "Unknown Client"
            if err or client is None:
                return self._render_consent_page(
                    params, client_name=cname, error=err or "Invalid client", status_code=400
                )

            source_ip = request.headers.get("cf-connecting-ip") or (
                request.client.host if request.client else "unknown"
            )
            retry_after = self._pin_retry_after(source_ip)
            if retry_after:
                return self._render_consent_page(
                    params,
                    client_name=cname,
                    error=f"验证失败次数过多，请 {retry_after} 秒后重试。",
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )

            submitted = str(form.get("pin") or "")
            if not self._check_owner_secret(submitted):
                self._record_pin_failure(source_ip)
                self._event_bus.emit(
                    kind="system",
                    tool="oauth",
                    outcome="denied",
                    risk="high",
                    summary=f"Failed OAuth owner verification from {source_ip}",
                    detail=cname,
                )
                return self._render_consent_page(
                    params,
                    client_name=cname,
                    error="owner password / PIN 不正确，请重试。",
                    status_code=401,
                )

            self._clear_pin_failures(source_ip)

            raw_code = secrets.token_urlsafe(32)
            base = self.public_base_url(request)
            resource = (params.get("resource") or base).rstrip("/")

            with self._lock:
                self._prune_locked()
                if len(self._codes) >= _MAX_CODES:
                    return self._render_consent_page(
                        params,
                        client_name=cname,
                        error="Too many pending authorization requests",
                        status_code=503,
                    )
                if not client.approved:
                    client.approved = True
                    self._save_clients_locked()
                self._codes[_hash_token(raw_code)] = AuthCodeRecord(
                    code_hash=_hash_token(raw_code),
                    client_id=client.client_id,
                    redirect_uri=params["redirect_uri"],
                    scope=AGENT_SCOPE,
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

            query = {"code": raw_code, "iss": base}
            if params.get("state"):
                query["state"] = params["state"]
            sep = "&" if "?" in params["redirect_uri"] else "?"
            return RedirectResponse(f"{params['redirect_uri']}{sep}{urlencode(query)}", status_code=302)

        def _basic_client_id(request: Request) -> str:
            auth_hdr = request.headers.get("authorization") or ""
            if not auth_hdr.lower().startswith("basic "):
                return ""
            try:
                decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8", errors="ignore")
            except Exception:
                return ""
            return decoded.split(":", 1)[0]

        def _mint_locked(
            *,
            client_id: str,
            resource: str,
            base: str,
            family: str,
        ) -> tuple[str, RefreshTokenRecord]:
            raw_rt = _REFRESH_PREFIX + secrets.token_urlsafe(32)
            now = int(time.time())
            record = RefreshTokenRecord(
                token_hash=_hash_token(raw_rt),
                client_id=client_id,
                resource=resource or base,
                created_at=now,
                expires_at=now + self._oauth_cfg.refresh_token_ttl_s
                if self._oauth_cfg.refresh_token_ttl_s > 0
                else 0,
                scope=AGENT_SCOPE,
                family=family,
            )
            self._refresh_tokens[record.token_hash] = record
            return raw_rt, record

        def _rotate_locked(old: RefreshTokenRecord, base: str) -> tuple[str, str, int, str] | None:
            """Rotate once; in-process grace replays return the same replacement."""
            now = int(time.time())
            scope = old.scope or AGENT_SCOPE
            if old.rotated_at:
                if (
                    self._oauth_cfg.refresh_grace_s > 0
                    and now - old.rotated_at <= self._oauth_cfg.refresh_grace_s
                    and old.replaced_by in self._refresh_tokens
                ):
                    raw_replay = self._refresh_grace.get(old.token_hash)
                    if raw_replay:
                        access_tok, expires_in = self.issue_access_token(
                            client_id=old.client_id,
                            scope=scope,
                            resource=old.resource or base,
                            issuer=base,
                        )
                        return access_tok, raw_replay, expires_in, scope
                return None

            access_tok, expires_in = self.issue_access_token(
                client_id=old.client_id,
                scope=scope,
                resource=old.resource or base,
                issuer=base,
            )
            raw_new = _REFRESH_PREFIX + secrets.token_urlsafe(32)
            replacement_hash = _hash_token(raw_new)
            self._refresh_tokens[replacement_hash] = RefreshTokenRecord(
                token_hash=replacement_hash,
                client_id=old.client_id,
                resource=old.resource or base,
                created_at=now,
                expires_at=now + self._oauth_cfg.refresh_token_ttl_s
                if self._oauth_cfg.refresh_token_ttl_s > 0
                else 0,
                scope=scope,
                family=old.family,
            )
            old.rotated_at = now
            old.replaced_by = replacement_hash
            self._refresh_grace[old.token_hash] = raw_new
            self._save_refresh_locked()
            return access_tok, raw_new, expires_in, scope

        def _token_response(
            access_tok: str, expires_in: int, refresh_raw: str, scope: str
        ) -> JSONResponse:
            return _no_store_json(
                {
                    "access_token": access_tok,
                    "token_type": "Bearer",
                    "expires_in": expires_in,
                    "scope": scope,
                    "refresh_token": refresh_raw,
                }
            )

        async def oauth_token(request: Request) -> Response:
            self._check_oauth_request(request)
            content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/x-www-form-urlencoded":
                return _oauth_error(
                    "invalid_request",
                    "Content-Type must be application/x-www-form-urlencoded",
                    status_code=415,
                )
            form = await request.form()
            grant_type = str(form.get("grant_type") or "")
            base = self.public_base_url(request)
            basic_client_id = _basic_client_id(request)

            if grant_type == "authorization_code":
                raw_code = str(form.get("code") or "")
                client_id = str(form.get("client_id") or basic_client_id)
                redirect_uri = str(form.get("redirect_uri") or "")
                verifier = str(form.get("code_verifier") or "")
                if not raw_code or not client_id or not redirect_uri or not verifier:
                    return _oauth_error(
                        "invalid_request",
                        "code, client_id, redirect_uri and code_verifier are required",
                    )

                with self._lock:
                    self._prune_locked()
                    key = _hash_token(raw_code)
                    rec = self._codes.pop(key, None)
                    if rec is None:
                        return _oauth_error("invalid_grant", "Unknown, used or expired code")
                    if rec.client_id != client_id or rec.redirect_uri != redirect_uri:
                        return _oauth_error("invalid_grant", "Client or redirect_uri mismatch")
                    if rec.code_challenge_method != "S256":
                        return _oauth_error("invalid_grant", "Only PKCE S256 is accepted")
                    if not _verify_pkce_s256(rec.code_challenge, verifier):
                        return _oauth_error("invalid_grant", "PKCE S256 verification failed")
                    resource = rec.resource or base
                    access_tok, expires_in = self.issue_access_token(
                        client_id=client_id,
                        scope=rec.scope,
                        resource=resource,
                        issuer=base,
                    )
                    raw_rt, _new_record = _mint_locked(
                        client_id=client_id,
                        resource=resource,
                        base=base,
                        family="wmg-fam-" + secrets.token_urlsafe(16),
                    )
                    self._save_refresh_locked()

                self._event_bus.emit(
                    kind="system",
                    tool="oauth",
                    outcome="approved",
                    risk="low",
                    summary=f"OAuth access token issued to {client_id}",
                )
                return _token_response(access_tok, expires_in, raw_rt, rec.scope)

            if grant_type == "refresh_token":
                raw_rt = str(form.get("refresh_token") or "")
                client_id = str(form.get("client_id") or basic_client_id)
                if not raw_rt:
                    return _oauth_error("invalid_request", "refresh_token is required")
                with self._lock:
                    self._prune_locked()
                    key = _hash_token(raw_rt)
                    if key in self._revoked_access:
                        return _oauth_error("invalid_grant", "refresh_token was revoked")
                    old = self._refresh_tokens.get(key)
                    if old is None:
                        return _oauth_error("invalid_grant", "Invalid or expired refresh_token")
                    if client_id and old.client_id != client_id:
                        return _oauth_error("invalid_grant", "refresh_token was issued to another client")

                    rotated = _rotate_locked(old, base)

                if rotated is None:
                    return _oauth_error(
                        "invalid_grant", "refresh_token expired, revoked or rotated"
                    )
                access_tok, new_rt, expires_in, scope = rotated
                self._event_bus.emit(
                    kind="system",
                    tool="oauth",
                    outcome="approved",
                    risk="low",
                    summary=f"OAuth refresh token rotated for {old.client_id}",
                )
                return _token_response(access_tok, expires_in, new_rt, scope)

            return _oauth_error("unsupported_grant_type", f"Unsupported grant_type '{grant_type}'")

        async def oauth_revoke(request: Request) -> Response:
            self._check_oauth_request(request)
            if not self._revoke_rate_ok(request):
                return _oauth_error("temporarily_unavailable", "too many revoke requests", status_code=429)
            content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if content_type == "application/x-www-form-urlencoded":
                form = await request.form()
                token = str(form.get("token") or "")
            else:
                return _oauth_error(
                    "invalid_request",
                    "Content-Type must be application/x-www-form-urlencoded",
                    status_code=415,
                )
            if not token:
                return _oauth_error("invalid_request", "token is required")
            self._revoke_raw_token(token)
            return Response(status_code=200, headers={"Cache-Control": "no-store"})

        for prefix in ("", "/oauth"):
            app.add_api_route(f"{prefix}/register", oauth_register, methods=["POST"], include_in_schema=False)
            app.add_api_route(f"{prefix}/authorize", oauth_authorize_get, methods=["GET"], include_in_schema=False)
            app.add_api_route(f"{prefix}/authorize", oauth_authorize_post, methods=["POST"], include_in_schema=False)
            app.add_api_route(f"{prefix}/token", oauth_token, methods=["POST"], include_in_schema=False)
            app.add_api_route(f"{prefix}/revoke", oauth_revoke, methods=["POST"], include_in_schema=False)

    def _revoke_raw_token(self, raw: str) -> None:
        token_hash = _hash_token(raw)
        revoked_refresh = False
        with self._lock:
            refresh = self._refresh_tokens.pop(token_hash, None)
            if refresh is not None:
                revoked_refresh = True
                self._refresh_grace.pop(token_hash, None)
                if refresh.replaced_by:
                    self._refresh_tokens.pop(refresh.replaced_by, None)
                    self._refresh_grace.pop(refresh.replaced_by, None)
                self._save_refresh_locked()
                exp = refresh.expires_at
            else:
                exp = self._peek_expiry(raw)
            if revoked_refresh or (exp and exp > int(time.time())):
                self._revoked_access[token_hash] = exp
                if len(self._revoked_access) > 10_000:
                    for stale in sorted(self._revoked_access, key=lambda key: self._revoked_access[key])[: len(self._revoked_access) - 10_000]:
                        self._revoked_access.pop(stale, None)
                self._save_revoked_locked()
            self._token_cache.pop(raw, None)
        self._event_bus.emit(
            kind="system",
            tool="oauth",
            outcome="info",
            risk="medium",
            summary="OAuth token revoked" + (" (refresh token removed)" if revoked_refresh else ""),
            detail="token",
        )

    def _peek_expiry(self, raw: str) -> int:
        try:
            claims = jwt.decode(
                raw,
                self._jwt_secret,
                algorithms=["HS256"],
                options={"verify_signature": True, "verify_exp": False, "verify_aud": False, "verify_iss": False},
            )
        except jwt.PyJWTError:
            return 0
        try:
            return int(claims.get("exp") or 0)
        except (TypeError, ValueError):
            return 0
