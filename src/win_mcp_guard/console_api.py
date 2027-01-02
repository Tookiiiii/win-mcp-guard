from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from . import __version__
from .approval import ApprovalOutcome
from .brand_icon import get_brand_ico_bytes, get_brand_png_bytes
from .config import PolicyMode, save_tunnel_config
from .event_bus import GuardEvent
from .json_fast import FastJSONResponse, dumps_str as _dumps_json_str
from .proxy import GuardRuntime

_PROXY_FORBIDDEN_HEADERS = (
    "cf-connecting-ip",
    "cf-ray",
    "x-forwarded-for",
    "x-forwarded-host",
    "forwarded",
    "true-client-ip",
)
_LOCAL_COOKIE_NAME = "wmg_console_session"
_ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]", "testserver")
_ALLOWED_CLIENT_IPS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _is_loopback_request(request: Request) -> bool:
    # 1. Never allow proxied / Cloudflare Tunnel traffic to touch the local console
    for hdr in _PROXY_FORBIDDEN_HEADERS:
        if request.headers.get(hdr):
            return False

    # 2. Enforce localhost Host header (fail-closed; prevents DNS rebinding / tunnel domain access)
    host_hdr = (request.headers.get("host") or "").strip().lower()
    if not host_hdr:
        return False
    host_only = host_hdr
    if host_only.startswith("["):
        host_only = host_only.split("]", 1)[0] + "]"
    elif ":" in host_only:
        host_only = host_only.split(":", 1)[0]
    if host_only not in _ALLOWED_HOSTS:
        return False

    # 3. Verify direct loopback peer (fail-closed)
    client_host = (request.client.host if request.client else "").strip().lower()
    if not client_host or client_host not in _ALLOWED_CLIENT_IPS:
        return False

    return True


def _has_valid_local_header_token(request: Request, expected_token: str) -> bool:
    hdr_val = (request.headers.get("x-guard-local-token") or "").strip()
    return bool(hdr_val and secrets.compare_digest(hdr_val, expected_token))


def _has_valid_local_token(request: Request, expected_token: str) -> bool:
    if _has_valid_local_header_token(request, expected_token):
        return True
    cookie_val = (request.cookies.get(_LOCAL_COOKIE_NAME) or "").strip()
    if cookie_val and secrets.compare_digest(cookie_val, expected_token):
        return True
    return False


def _serialize_event(ev: GuardEvent) -> dict[str, Any]:
    raw = asdict(ev)
    raw["time_str"] = time.strftime("%H:%M:%S", time.localtime(ev.timestamp))
    return raw


def mount_console_routes(
    app: FastAPI,
    runtime: GuardRuntime,
    *,
    render_ui_html: Callable[[], str],
    get_public_mcp_url: Callable[[], str] | None = None,
    get_tunnel_status: Callable[[], dict[str, Any]] | None = None,
    on_kill_switch_toggle: Callable[[bool, str], None] | None = None,
    on_pick_directory: Callable[[], str | None] | None = None,
    on_reconnect_tunnel: Callable[[], dict[str, Any]] | None = None,
    on_restart_for_update: Callable[[dict[str, Any], str], bool] | None = None,
    on_app_shutdown: Callable[[], None] | None = None,
    close_grace_s: float = 2.5,
) -> None:
    """Mount localhost-only desktop console UI, REST APIs, and live SSE stream."""

    lifecycle_lock = threading.RLock()
    active_sse_clients = 0
    connect_seq = 0
    ever_connected = False
    shutdown_triggered = False
    close_timer: threading.Timer | None = None
    active_stream_wakers: list[Callable[[], None]] = []

    def _cancel_close_timer_locked() -> None:
        nonlocal close_timer
        if close_timer is not None:
            close_timer.cancel()
            close_timer = None

    def _trigger_shutdown_once(reason: str) -> None:
        nonlocal shutdown_triggered
        if on_app_shutdown is None:
            return
        with lifecycle_lock:
            if shutdown_triggered:
                return
            shutdown_triggered = True
            _cancel_close_timer_locked()
        runtime.event_bus.emit(
            kind="system",
            tool="console",
            outcome="info",
            risk="low",
            summary=reason,
        )
        runtime.tasks.flush()
        runtime.notify_shutdown()
        on_app_shutdown()

    def _schedule_close_shutdown_locked() -> None:
        nonlocal close_timer
        if (
            on_app_shutdown is None
            or shutdown_triggered
            or not ever_connected
            or not runtime.exit_on_console_close
        ):
            return
        _cancel_close_timer_locked()
        expected_seq = connect_seq

        def _check_and_exit() -> None:
            with lifecycle_lock:
                if (
                    shutdown_triggered
                    or not runtime.exit_on_console_close
                    or connect_seq != expected_seq
                    or active_sse_clients > 0
                ):
                    return
            _trigger_shutdown_once("控制台窗口已关闭，自动停止 WinMCP Guard 服务")

        timer = threading.Timer(max(0.05, float(close_grace_s)), _check_and_exit)
        timer.daemon = True
        timer.name = "wmg-console-close-exit"
        close_timer = timer
        timer.start()

    def _require_local_api(request: Request) -> None:
        if not _is_loopback_request(request):
            raise HTTPException(status_code=403, detail="Local console is restricted to localhost only.")
        if not _has_valid_local_token(request, runtime.local_ui_token):
            raise HTTPException(status_code=401, detail="Invalid or missing local console session.")
        # Block cross-port simple CSRF (e.g. text/plain POST with SameSite=Strict cookie from another localhost port)
        if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"} and not _has_valid_local_header_token(
            request, runtime.local_ui_token
        ):
            ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                raise HTTPException(
                    status_code=415,
                    detail="Cookie-authenticated state-changing requests require Content-Type: application/json.",
                )

    def _resolve_mcp_url() -> str:
        if get_public_mcp_url is not None:
            try:
                url = get_public_mcp_url()
                if url:
                    return url
            except Exception:
                pass
        oauth = getattr(runtime, "oauth", None)
        if oauth is not None:
            pub = oauth.public_base_url()
            if pub:
                return pub.rstrip("/") + "/mcp"
        return f"http://{runtime.config.server.listen_host}:{runtime.config.server.listen_port}/mcp"

    def _is_public_https_url(url: str) -> bool:
        low = str(url or "").strip().lower()
        return low.startswith("https://") and not any(
            host in low for host in ("://127.0.0.1", "://localhost", "://[::1]")
        )

    def _resolve_tunnel_status(mcp_url: str) -> dict[str, Any]:
        if get_tunnel_status is not None:
            try:
                snap = get_tunnel_status()
                if isinstance(snap, dict):
                    return snap
            except Exception:
                pass
        sup = getattr(runtime, "supervisor", None)
        if sup is not None and hasattr(sup, "status_snapshot"):
            try:
                snap = sup.status_snapshot()
                if isinstance(snap, dict):
                    return snap
            except Exception:
                pass
        mode = runtime.config.tunnel.mode if runtime.config.server.mode == "standalone" else (
            "named" if runtime.config.supervisor.manage_cloudflared else "none"
        )
        managed = mode in {"quick", "named"} and on_reconnect_tunnel is not None
        is_pub = _is_public_https_url(mcp_url)
        pub_base = mcp_url[:-4] if is_pub and mcp_url.endswith("/mcp") else (mcp_url if is_pub else None)
        return {
            "managed": managed,
            "mode": mode,
            "state": ("online" if is_pub else ("starting" if managed else "disabled")),
            "ready": is_pub if managed else True,
            "public_url": pub_base,
            "mcp_url": (pub_base.rstrip("/") + "/mcp") if pub_base else None,
            "error_code": "",
            "headline": "公网隧道已在线" if is_pub else ("正在连接 Cloudflare 公网隧道..." if managed else ""),
            "hint": "",
            "detail": "",
            "route": "",
            "err_log": str(runtime.config.resolve_local_path("logs") / "cloudflared.err.log"),
            "reconnect_count": 0,
        }

    def _compute_counts() -> dict[str, int]:
        return runtime.event_bus.counts()

    def _build_guard_snapshot() -> dict[str, Any]:
        oauth = getattr(runtime, "oauth", None)
        toolset = getattr(runtime, "toolset", None)
        tool_count = len(toolset.tool_schemas()) if toolset is not None else len(runtime.native_tools.enabled_tool_schemas())
        mcp_url = _resolve_mcp_url()
        tunnel_snap = _resolve_tunnel_status(mcp_url)
        public_mcp_url = str(tunnel_snap.get("mcp_url") or "")
        if not public_mcp_url and _is_public_https_url(mcp_url):
            public_mcp_url = mcp_url
        return {
            "version": __version__,
            "server_mode": runtime.config.server.mode,
            "policy_mode": runtime.mode,
            "is_killed": runtime.is_killed,
            "kill_reason": runtime.kill_reason,
            "listen": f"http://{runtime.config.server.listen_host}:{runtime.config.server.listen_port}",
            "mcp_url": mcp_url,
            "public_mcp_url": public_mcp_url,
            "has_public_url": bool(public_mcp_url) or not bool(tunnel_snap.get("managed")),
            "tunnel": tunnel_snap,
            "oauth_enabled": bool(oauth is not None and runtime.config.oauth.enabled),
            "tool_count": tool_count,
            "default_workspace": str(runtime.policy.default_workspace),
            "writable_roots": [str(p) for p in runtime.policy.writable_roots],
            "session_writable_roots": [str(p) for p in runtime.policy.session_writable_roots],
            "pending_approvals": runtime.approval.list_pending(),
            "counts": _compute_counts(),
            "inline_spillover_chars": runtime.config.redactor.inline_spillover_chars,
            "can_pick_directory": on_pick_directory is not None,
            "can_reconnect_tunnel": on_reconnect_tunnel is not None,
            "tunnel_mode": runtime.config.tunnel.mode,
            "exit_on_console_close": runtime.exit_on_console_close,
            "can_shutdown": on_app_shutdown is not None,
            "update": runtime.updater.snapshot(),
        }

    def _tools_snapshot() -> dict[str, Any]:
        registry = getattr(runtime, "toolset", runtime.native_tools)
        return runtime.tool_controls.snapshot(registry.all_tool_schemas())

    def _build_full_state() -> dict[str, Any]:
        active_task = runtime.tasks.get_task()
        handoff_md = runtime.tasks.get_handoff_markdown() if active_task else ""
        prompt_text, is_custom_prompt = runtime.tasks.get_custom_instructions()
        return {
            "guard": _build_guard_snapshot(),
            "tools_summary": _tools_snapshot()["summary"],
            "control": runtime.tasks.get_control_state(),
            "active_task": active_task,
            "tasks": runtime.tasks.list_tasks(limit=30),
            "pending_notes": runtime.tasks.pending_user_notes(),
            "recent_notes": runtime.tasks.recent_user_notes(limit=25),
            "events": [_serialize_event(ev) for ev in runtime.event_bus.recent(160)],
            "prompts": {
                "gemini_system_prompt": prompt_text,
                "is_custom_prompt": is_custom_prompt,
                "active_handoff_prompt": handoff_md,
            },
        }

    @app.get("/favicon.ico")
    async def brand_favicon_ico():
        ico_bytes = await asyncio.to_thread(get_brand_ico_bytes)
        return Response(
            content=ico_bytes,
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/ui/icon.png")
    async def brand_icon_png(request: Request):
        if not _is_loopback_request(request):
            raise HTTPException(status_code=403, detail="Local console asset only.")
        png_bytes = await asyncio.to_thread(get_brand_png_bytes)
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/ui/manifest.json")
    async def console_web_manifest(request: Request):
        if not _is_loopback_request(request):
            raise HTTPException(status_code=403, detail="Local console asset only.")
        return FastJSONResponse(
            {
                "name": "WinMCP Guard",
                "short_name": "WinMCP Guard",
                "start_url": "/ui",
                "display": "standalone",
                "background_color": "#0e0f12",
                "theme_color": "#0e0f12",
                "icons": [
                    {"src": "/ui/icon.png", "sizes": "256x256", "type": "image/png", "purpose": "any"},
                ],
            },
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/ui", response_class=HTMLResponse)
    async def console_ui_page(request: Request, token: str | None = None, code: str | None = None):
        if not _is_loopback_request(request):
            return HTMLResponse(
                "<!doctype html><meta charset='utf-8'><title>403</title>"
                "<body style='font-family:Segoe UI,sans-serif;padding:40px;background:#0e0f12;color:#e3e3e3;'>"
                "<h3>403 Forbidden</h3><p>WinMCP Guard 控制台仅允许在本机访问。</p></body>",
                status_code=403,
            )

        if (code and runtime.consume_console_exchange_code(code)) or (
            token and secrets.compare_digest(token.strip(), runtime.local_ui_token)
        ):
            resp = RedirectResponse(url="/ui", status_code=302)
            resp.set_cookie(
                key=_LOCAL_COOKIE_NAME,
                value=runtime.local_ui_token,
                httponly=True,
                samesite="strict",
                path="/",
            )
            return resp

        if not _has_valid_local_token(request, runtime.local_ui_token):
            return HTMLResponse(
                "<!doctype html><meta charset='utf-8'><title>WinMCP Guard</title>"
                "<body style='font-family:Segoe UI,sans-serif;padding:48px;background:#0e0f12;color:#e3e3e3;'>"
                "<h2>WinMCP Guard 本地控制台</h2>"
                "<p style='color:#9aa0a6'>出于安全保护，请从 Windows 系统托盘右键菜单点击「打开控制台」进入。</p>"
                "</body>",
                status_code=401,
            )

        return HTMLResponse(
            render_ui_html(),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/local/state")
    async def api_local_state(request: Request):
        _require_local_api(request)
        state = await asyncio.to_thread(_build_full_state)
        return FastJSONResponse(state, headers={"Cache-Control": "no-store"})

    @app.get("/api/local/tools")
    async def api_local_tools(request: Request):
        _require_local_api(request)
        return FastJSONResponse(_tools_snapshot(), headers={"Cache-Control": "no-store"})

    @app.post("/api/local/tools")
    async def api_update_tools(request: Request):
        _require_local_api(request)
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            if set(payload) == {"reset"} and payload["reset"] is True:
                runtime.tool_controls.update(reset=True)
            elif set(payload) == {"profile"}:
                runtime.tool_controls.set_profile(payload["profile"])
            elif set(payload) == {"tools"}:
                runtime.tool_controls.update(payload["tools"])
            elif set(payload) == {"name", "enabled"} and isinstance(payload["name"], str):
                runtime.tool_controls.update({payload["name"]: payload["enabled"]})
            else:
                raise ValueError("Expected exactly one of name/enabled, tools, profile or reset: true")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        runtime.event_bus.emit(kind="system", tool="tool_controls", outcome="info", risk="low",
                               summary=f"工具预设已切换为 {payload['profile']}，已清除单项覆写" if "profile" in payload else "工具开关已更新",
                               detail=_dumps_json_str(payload))
        runtime._notify_status()
        return FastJSONResponse(_tools_snapshot(), headers={"Cache-Control": "no-store"})

    # Shared SSE broadcast hub: serialize audit/status payloads ONCE and fan out to all console tabs
    sse_subscribers_lock = threading.Lock()
    sse_subscribers: list[Callable[[str, Any], None]] = []

    def _broadcast_sse(event_name: str, payload: Any) -> None:
        with sse_subscribers_lock:
            subs = list(sse_subscribers)
        if not subs:
            return
        for push_fn in subs:
            push_fn(event_name, payload)

    def _hub_on_guard_event(ev: GuardEvent) -> None:
        with sse_subscribers_lock:
            if not sse_subscribers:
                return
        frame = f"event: audit_event\ndata: {_dumps_json_str({'event': _serialize_event(ev), 'counts': _compute_counts()})}\n\n"
        _broadcast_sse("_raw_frame", frame)

    def _hub_on_task_change(msg: dict[str, Any]) -> None:
        _broadcast_sse("task_dirty", {"change": msg.get("type")})

    def _hub_on_status_change() -> None:
        with sse_subscribers_lock:
            if not sse_subscribers:
                return
        frame = f"event: guard_status\ndata: {_dumps_json_str({'guard': _build_guard_snapshot()})}\n\n"
        _broadcast_sse("_raw_frame", frame)

    def _hub_on_server_shutdown() -> None:
        frame = f"event: server_shutdown\ndata: {_dumps_json_str({'reason': 'WinMCP Guard 正在停止服务'})}\n\n"
        _broadcast_sse("_raw_shutdown", frame)

    runtime.event_bus.subscribe(_hub_on_guard_event)
    runtime.tasks.subscribe(_hub_on_task_change)
    runtime.add_status_listener(_hub_on_status_change)
    runtime.add_shutdown_listener(_hub_on_server_shutdown)

    @app.get("/api/local/events")
    async def api_local_events(request: Request):
        _require_local_api(request)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=200)
        closed = threading.Event()

        def _push(event_name: str, payload: Any) -> None:
            if closed.is_set():
                return

            def _enqueue() -> None:
                if closed.is_set():
                    return
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait((event_name, payload))
                except asyncio.QueueFull:
                    pass

            try:
                loop.call_soon_threadsafe(_enqueue)
            except RuntimeError:
                pass

        def _build_task_state_payload(change_type: str | None) -> dict[str, Any]:
            active_task = runtime.tasks.get_task()
            handoff = runtime.tasks.get_handoff_markdown() if active_task else ""
            prompt_text, is_custom_prompt = runtime.tasks.get_custom_instructions()
            return {
                "change": change_type,
                "control": runtime.tasks.get_control_state(),
                "active_task": active_task,
                "tasks": runtime.tasks.list_tasks(limit=30),
                "pending_notes": runtime.tasks.pending_user_notes(),
                "active_handoff_prompt": handoff,
                "gemini_system_prompt": prompt_text,
                "is_custom_prompt": is_custom_prompt,
            }

        def _wake_disconnect_check() -> None:
            _push("_check_disconnect", {})

        with sse_subscribers_lock:
            sse_subscribers.append(_push)

        nonlocal active_sse_clients, connect_seq, ever_connected
        with lifecycle_lock:
            active_sse_clients += 1
            connect_seq += 1
            ever_connected = True
            _cancel_close_timer_locked()
            active_stream_wakers.append(_wake_disconnect_check)

        async def _stream():
            nonlocal active_sse_clients
            last_keepalive = time.monotonic()
            try:
                hello_guard = await asyncio.to_thread(_build_guard_snapshot)
                yield f"event: hello\ndata: {_dumps_json_str({'guard': hello_guard})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev_name, payload = await asyncio.wait_for(queue.get(), timeout=2.0)
                        if ev_name == "_check_disconnect":
                            continue
                        if ev_name == "_raw_frame":
                            yield payload
                            last_keepalive = time.monotonic()
                            continue
                        if ev_name == "_raw_shutdown":
                            yield payload
                            break
                        if ev_name == "task_dirty":
                            last_change = payload.get("change")
                            deferred: list[tuple[str, Any]] = []
                            deadline = time.monotonic() + 0.08
                            while True:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    break
                                try:
                                    nxt_name, nxt_payload = await asyncio.wait_for(queue.get(), timeout=remaining)
                                except asyncio.TimeoutError:
                                    break
                                if nxt_name == "_check_disconnect":
                                    continue
                                if nxt_name == "task_dirty":
                                    last_change = nxt_payload.get("change") or last_change
                                else:
                                    deferred.append((nxt_name, nxt_payload))
                                    if nxt_name in {"server_shutdown", "_raw_shutdown"}:
                                        break
                            snap_json = await asyncio.to_thread(
                                lambda ch: _dumps_json_str(_build_task_state_payload(ch)),
                                last_change,
                            )
                            yield f"event: task_state\ndata: {snap_json}\n\n"
                            last_keepalive = time.monotonic()
                            should_break = False
                            for def_name, def_payload in deferred:
                                if def_name == "_raw_frame":
                                    yield def_payload
                                elif def_name == "_raw_shutdown":
                                    yield def_payload
                                    should_break = True
                                    break
                                else:
                                    yield f"event: {def_name}\ndata: {_dumps_json_str(def_payload)}\n\n"
                                    if def_name == "server_shutdown":
                                        should_break = True
                                        break
                                last_keepalive = time.monotonic()
                            if should_break:
                                break
                            continue
                        yield f"event: {ev_name}\ndata: {_dumps_json_str(payload)}\n\n"
                        last_keepalive = time.monotonic()
                        if ev_name == "server_shutdown":
                            break
                    except asyncio.TimeoutError:
                        now = time.monotonic()
                        if now - last_keepalive >= 14.0:
                            last_keepalive = now
                            yield ": keepalive\n\n"
            finally:
                closed.set()
                with sse_subscribers_lock:
                    if _push in sse_subscribers:
                        sse_subscribers.remove(_push)
                with lifecycle_lock:
                    if _wake_disconnect_check in active_stream_wakers:
                        active_stream_wakers.remove(_wake_disconnect_check)
                    active_sse_clients = max(0, active_sse_clients - 1)
                    if active_sse_clients == 0:
                        _schedule_close_shutdown_locked()

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/local/mode")
    async def api_set_mode(request: Request):
        _require_local_api(request)
        body = await request.json()
        mode = str(body.get("mode") or "").strip()
        if mode not in {"turbo", "guarded_workspace", "strict_readonly", "approval_all"}:
            raise HTTPException(status_code=400, detail=f"Invalid policy mode: {mode}")
        runtime.set_mode(mode)  # type: ignore[arg-type]
        return {"ok": True, "guard": _build_guard_snapshot()}

    @app.post("/api/local/kill-switch")
    async def api_kill_switch(request: Request):
        _require_local_api(request)
        body = await request.json()
        engage = bool(body.get("engage", not runtime.is_killed))
        reason = str(body.get("reason") or "Triggered from WinMCP Guard Console")
        if on_kill_switch_toggle is not None:
            await asyncio.to_thread(on_kill_switch_toggle, engage, reason)
        elif engage:
            runtime.engage_kill_switch(reason)
        else:
            runtime.reset_kill_switch()
        return {"ok": True, "guard": _build_guard_snapshot()}

    @app.post("/api/local/secrets/pin")
    async def api_copy_pin(request: Request):
        _require_local_api(request)
        oauth = getattr(runtime, "oauth", None)
        if oauth is None:
            raise HTTPException(status_code=404, detail="OAuth server is not enabled.")
        return JSONResponse({"ok": True, "pin": oauth.admin_pin}, headers={"Cache-Control": "no-store"})

    @app.post("/api/local/directories")
    async def api_add_directory(request: Request):
        _require_local_api(request)
        body = await request.json()
        raw_path = str(body.get("path") or "").strip()
        if not raw_path and body.get("pick") and on_pick_directory is not None:
            picked = await asyncio.to_thread(on_pick_directory)
            if not picked:
                return {"ok": False, "cancelled": True, "guard": _build_guard_snapshot()}
            raw_path = picked
        if not raw_path:
            raise HTTPException(status_code=400, detail="Directory path is required.")
        try:
            added = runtime.policy.add_session_writable_root(raw_path)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        runtime.event_bus.emit(
            kind="system",
            tool="policy",
            outcome="approved",
            risk="low",
            summary=f"热授权本会话可写目录：{added}",
        )
        runtime._notify_status()
        return {"ok": True, "added": str(added), "guard": _build_guard_snapshot()}

    @app.delete("/api/local/directories")
    async def api_remove_directory(request: Request):
        _require_local_api(request)
        raw_path = request.query_params.get("path")
        if raw_path:
            removed = runtime.policy.remove_session_writable_root(raw_path)
            if removed:
                runtime.event_bus.emit(
                    kind="system",
                    tool="policy",
                    outcome="info",
                    risk="low",
                    summary=f"已移除临时可写目录：{raw_path}",
                )
        else:
            runtime.policy.clear_session_writable_roots()
            runtime.event_bus.emit(
                kind="system",
                tool="policy",
                outcome="info",
                risk="low",
                summary="已清空全部本会话临时可写目录",
            )
        runtime._notify_status()
        return {"ok": True, "guard": _build_guard_snapshot()}

    @app.post("/api/local/approvals/{request_id}")
    async def api_resolve_approval(request_id: str, request: Request):
        _require_local_api(request)
        body = await request.json()
        outcome = str(body.get("outcome") or "deny").strip()
        if outcome not in {"allow_once", "allow_session", "allow_dir_session", "deny"}:
            raise HTTPException(status_code=400, detail=f"Invalid approval outcome: {outcome}")
        comment = str(body.get("comment") or f"Decided in desktop console ({outcome})")
        ok = runtime.approval.resolve_pending(
            request_id,
            outcome,  # type: ignore[arg-type]
            comment=comment,
            decided_by="web_console",
        )
        if not ok:
            raise HTTPException(status_code=404, detail="Pending approval not found or already resolved.")
        runtime._notify_status()
        return {"ok": True, "request_id": request_id, "outcome": outcome}

    @app.post("/api/local/tasks")
    async def api_create_task(request: Request):
        _require_local_api(request)
        body = await request.json()
        title = str(body.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="Task title is required.")
        raw_steps = body.get("steps")
        steps: list[str] = []
        if isinstance(raw_steps, list):
            steps = [str(s).strip() for s in raw_steps if str(s).strip()]
        elif isinstance(raw_steps, str):
            steps = [line.strip().lstrip("-*• ").strip() for line in raw_steps.splitlines() if line.strip()]
        task = runtime.tasks.begin_task(
            title=title,
            goal=str(body.get("goal") or ""),
            steps=steps or None,
            workspace=str(body.get("workspace") or ""),
            focus=str(body.get("focus") or ""),
        )
        return {
            "ok": True,
            "task": task,
            "handoff_prompt": runtime.tasks.get_handoff_markdown(task["task_id"]),
        }

    @app.get("/api/local/tasks/{task_id}")
    async def api_get_task(task_id: str, request: Request):
        _require_local_api(request)
        task = runtime.tasks.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found.")
        return {
            "ok": True,
            "task": task,
            "handoff_prompt": runtime.tasks.get_handoff_markdown(task_id),
        }

    @app.post("/api/local/tasks/{task_id}/select")
    async def api_select_task(task_id: str, request: Request):
        _require_local_api(request)
        task = runtime.tasks.select_active_task(None if task_id == "__none__" else task_id)
        if task_id != "__none__" and task is None:
            raise HTTPException(status_code=404, detail="Task not found.")
        handoff = runtime.tasks.get_handoff_markdown(task["task_id"]) if task else ""
        return {"ok": True, "active_task": task, "handoff_prompt": handoff}

    @app.post("/api/local/tasks/{task_id}/complete")
    async def api_complete_task(task_id: str, request: Request):
        _require_local_api(request)
        body = await request.json() if (await request.body()) else {}
        res = runtime.tasks.complete_task(task_id=task_id, summary=str(body.get("summary") or ""))
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=res.get("error") or "Task not found.")
        return res

    @app.delete("/api/local/tasks")
    async def api_clear_tasks(request: Request):
        _require_local_api(request)
        status_filter = (request.query_params.get("status") or "completed").strip().lower()
        if status_filter == "completed":
            removed = runtime.tasks.clear_completed_tasks()
        else:
            removed = 0
        active_task = runtime.tasks.get_task()
        handoff = runtime.tasks.get_handoff_markdown(active_task["task_id"]) if active_task else ""
        return {
            "ok": True,
            "removed": removed,
            "active_task": active_task,
            "tasks": runtime.tasks.list_tasks(limit=30),
            "active_handoff_prompt": handoff,
        }

    @app.delete("/api/local/tasks/{task_id}")
    async def api_delete_task(task_id: str, request: Request):
        _require_local_api(request)
        if not runtime.tasks.delete_task(task_id):
            raise HTTPException(status_code=404, detail="Task not found.")
        active_task = runtime.tasks.get_task()
        handoff = runtime.tasks.get_handoff_markdown(active_task["task_id"]) if active_task else ""
        return {
            "ok": True,
            "active_task": active_task,
            "tasks": runtime.tasks.list_tasks(limit=30),
            "active_handoff_prompt": handoff,
        }

    @app.post("/api/local/instructions")
    async def api_save_instructions(request: Request):
        _require_local_api(request)
        body = await request.json() if (await request.body()) else {}
        if body.get("reset"):
            text, is_custom = runtime.tasks.set_custom_instructions(None)
        else:
            text, is_custom = runtime.tasks.set_custom_instructions(str(body.get("text") or ""))
        runtime.event_bus.emit(
            kind="system",
            tool="console",
            outcome="info",
            risk="low",
            summary="已恢复默认全局指令" if not is_custom else "已更新自定义全局指令（已同步至 MCP 协议）",
        )
        return {"ok": True, "gemini_system_prompt": text, "is_custom_prompt": is_custom}

    @app.post("/api/local/steering")
    async def api_add_steering_note(request: Request):
        _require_local_api(request)
        body = await request.json()
        text = str(body.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Message text cannot be empty.")
        mode = str(body.get("mode") or "whisper").strip().lower()
        create_if_empty = bool(body.get("create_task_if_empty", False))
        task_id = str(body.get("task_id") or "") or None
        if create_if_empty and runtime.tasks.get_task() is None:
            first_line = text.splitlines()[0][:48]
            created = runtime.tasks.begin_task(title=first_line, goal=text, focus="控制台实时对话")
            task_id = created["task_id"]
        bound_sid = str(body.get("session_id") or "").strip() or runtime.tasks.find_session_for_task(task_id)
        note = runtime.tasks.add_user_note(text, task_id=task_id, session_id=bound_sid, mode=mode)
        summary_map = {
            "pause": "已踩下急刹车并发送叫停消息（执行工具已锁定，等待 Gemini 回复）",
            "reply": "已发送控制台对话（下次执行工具前将要求 Gemini 先回复）",
            "whisper": "已排队控制台实时指令（将在 Gemini 下次工具调用时自动送达）",
        }
        runtime.event_bus.emit(
            kind="task",
            tool="console",
            outcome="info",
            risk="low",
            summary=summary_map.get(note["mode"], summary_map["whisper"]),
            detail=text[:160],
        )
        return {
            "ok": True,
            "note": note,
            "control": runtime.tasks.get_control_state(),
            "active_task": runtime.tasks.get_task(),
        }

    @app.post("/api/local/pause")
    async def api_pause_ai(request: Request):
        _require_local_api(request)
        body = await request.json() if (await request.body()) else {}
        paused = bool(body.get("paused", True))
        reason = str(body.get("reason") or "").strip()
        if paused:
            ctrl = runtime.tasks.pause_ai(reason)
            runtime.event_bus.emit(
                kind="task",
                tool="console",
                outcome="pending",
                risk="low",
                summary="已在控制台暂停 AI 执行类工具",
                detail=ctrl.get("pause_reason", "")[:160],
            )
        else:
            ctrl = runtime.tasks.resume_ai(reason)
            runtime.event_bus.emit(
                kind="task",
                tool="console",
                outcome="approved",
                risk="low",
                summary="已恢复 AI 执行类工具权限",
            )
        return {"ok": True, "control": ctrl, "active_task": runtime.tasks.get_task()}

    @app.post("/api/local/preferences")
    async def api_update_preferences(request: Request):
        _require_local_api(request)
        body = await request.json() if (await request.body()) else {}
        if "exit_on_console_close" in body:
            enabled = bool(body.get("exit_on_console_close"))
            runtime.set_exit_on_console_close(enabled)
            if not enabled:
                with lifecycle_lock:
                    _cancel_close_timer_locked()
        return {"ok": True, "guard": _build_guard_snapshot()}

    @app.post("/api/local/console-closed")
    async def api_console_closed(request: Request):
        _require_local_api(request)
        with lifecycle_lock:
            wakers = list(active_stream_wakers)
            if runtime.exit_on_console_close and ever_connected and not shutdown_triggered:
                _schedule_close_shutdown_locked()
        for wake in wakers:
            try:
                wake()
            except Exception:
                pass
        return {"ok": True, "exit_on_console_close": runtime.exit_on_console_close}

    @app.get("/api/local/tunnel/config")
    async def api_get_tunnel_config(request: Request):
        _require_local_api(request)
        cfg = runtime.config
        cfg_file = cfg.config_path.name if cfg.config_path else "config.local.yaml"
        return JSONResponse(
            {
                "ok": True,
                "tunnel_config": {
                    "mode": cfg.tunnel.mode,
                    "public_base_url": cfg.server.public_base_url or "",
                    "cloudflared_config": cfg.tunnel.cloudflared_config or "",
                    "config_file": cfg_file,
                },
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/local/tunnel/config")
    async def api_save_tunnel_config(request: Request):
        _require_local_api(request)
        body = await request.json() if (await request.body()) else {}
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Invalid JSON body.")
        try:
            saved = await asyncio.to_thread(
                save_tunnel_config,
                runtime.config,
                mode=str(body.get("mode") or ""),
                public_base_url=body.get("public_base_url"),
                cloudflared_config=body.get("cloudflared_config"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        runtime.event_bus.emit(
            kind="task",
            tool="console",
            outcome="approved",
            risk="medium",
            summary=f"已保存隧道配置（模式：{saved['mode']}，重启服务后生效）",
        )
        return JSONResponse(
            {"ok": True, "tunnel_config": saved, "restart_required": True},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/local/tunnel/reconnect")
    async def api_reconnect_tunnel(request: Request):
        _require_local_api(request)
        if on_reconnect_tunnel is None:
            raise HTTPException(status_code=400, detail="Tunnel reconnect is unavailable (no managed tunnel).")
        result = await asyncio.to_thread(on_reconnect_tunnel)
        runtime._notify_status()
        payload = result if isinstance(result, dict) else {"ok": bool(result)}
        return JSONResponse(
            {"ok": bool(payload.get("ok", False)), **payload, "guard": _build_guard_snapshot()},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/local/update")
    async def api_update_status(request: Request):
        _require_local_api(request)
        return JSONResponse(
            {"ok": True, "update": runtime.updater.snapshot()},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/local/update/check")
    async def api_check_update(request: Request):
        _require_local_api(request)
        result = await asyncio.to_thread(runtime.updater.check_for_updates, force=True, notify=False)
        return JSONResponse(
            {**result, "guard": _build_guard_snapshot()},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/local/update/apply")
    async def api_apply_update(request: Request):
        _require_local_api(request)
        result = await asyncio.to_thread(
            runtime.updater.apply_update,
            on_restart=on_restart_for_update,
            pending_approvals=runtime.approval.pending_count,
        )
        return JSONResponse(
            {**result, "guard": _build_guard_snapshot()},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/local/update/dismiss")
    async def api_dismiss_update(request: Request):
        _require_local_api(request)
        upd = runtime.updater.dismiss_current()
        return JSONResponse(
            {"ok": True, "update": upd, "guard": _build_guard_snapshot()},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/local/shutdown")
    async def api_shutdown_app(request: Request):
        _require_local_api(request)
        if on_app_shutdown is None:
            raise HTTPException(status_code=400, detail="Shutdown is unavailable in this server mode.")
        threading.Timer(0.15, lambda: _trigger_shutdown_once("用户在控制台主动停止了 WinMCP Guard 服务")).start()
        return {"ok": True, "shutting_down": True}
