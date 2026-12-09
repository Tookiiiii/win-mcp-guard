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
from .config import PolicyMode
from .event_bus import GuardEvent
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

    # 2. Enforce localhost Host header (prevents DNS rebinding / tunnel domain access)
    host_hdr = (request.headers.get("host") or "").strip().lower()
    if host_hdr:
        host_only = host_hdr
        if host_only.startswith("["):
            host_only = host_only.split("]", 1)[0] + "]"
        elif ":" in host_only:
            host_only = host_only.split(":", 1)[0]
        if host_only not in _ALLOWED_HOSTS:
            return False

    # 3. Verify direct loopback peer
    client_host = (request.client.host if request.client else "").strip().lower()
    if client_host and client_host not in _ALLOWED_CLIENT_IPS:
        return False

    return True


def _has_valid_local_token(request: Request, expected_token: str) -> bool:
    cookie_val = (request.cookies.get(_LOCAL_COOKIE_NAME) or "").strip()
    if cookie_val and secrets.compare_digest(cookie_val, expected_token):
        return True
    hdr_val = (request.headers.get("x-guard-local-token") or "").strip()
    if hdr_val and secrets.compare_digest(hdr_val, expected_token):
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
    on_kill_switch_toggle: Callable[[bool, str], None] | None = None,
    on_pick_directory: Callable[[], str | None] | None = None,
) -> None:
    """Mount localhost-only desktop console UI, REST APIs, and live SSE stream."""

    def _require_local_api(request: Request) -> None:
        if not _is_loopback_request(request):
            raise HTTPException(status_code=403, detail="Local console is restricted to localhost only.")
        if not _has_valid_local_token(request, runtime.local_ui_token):
            raise HTTPException(status_code=401, detail="Invalid or missing local console session.")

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

    def _compute_counts() -> dict[str, int]:
        counts = {"allow": 0, "approved": 0, "denied": 0, "redacted": 0, "task": 0}
        for ev in runtime.event_bus.recent(500):
            if ev.kind == "task":
                counts["task"] += 1
            elif ev.outcome == "allow":
                counts["allow"] += 1
            elif ev.outcome == "approved":
                counts["approved"] += 1
            elif ev.outcome in {"denied", "deny", "timeout"}:
                counts["denied"] += 1
            elif ev.outcome == "redacted":
                counts["redacted"] += 1
        return counts

    def _build_guard_snapshot() -> dict[str, Any]:
        oauth = getattr(runtime, "oauth", None)
        toolset = getattr(runtime, "toolset", None)
        tool_count = len(toolset.tool_schemas()) if toolset is not None else len(runtime.native_tools.enabled_tool_schemas())
        return {
            "version": __version__,
            "server_mode": runtime.config.server.mode,
            "policy_mode": runtime.mode,
            "is_killed": runtime.is_killed,
            "kill_reason": runtime.kill_reason,
            "listen": f"http://{runtime.config.server.listen_host}:{runtime.config.server.listen_port}",
            "mcp_url": _resolve_mcp_url(),
            "oauth_enabled": bool(oauth is not None and runtime.config.oauth.enabled),
            "tool_count": tool_count,
            "default_workspace": str(runtime.policy.default_workspace),
            "writable_roots": [str(p) for p in runtime.policy.writable_roots],
            "session_writable_roots": [str(p) for p in runtime.policy.session_writable_roots],
            "pending_approvals": runtime.approval.list_pending(),
            "counts": _compute_counts(),
            "inline_spillover_chars": runtime.config.redactor.inline_spillover_chars,
            "can_pick_directory": on_pick_directory is not None,
        }

    def _build_full_state() -> dict[str, Any]:
        active_task = runtime.tasks.get_task()
        resume_brief = runtime.tasks.get_resume_brief() if active_task else None
        prompt_text, is_custom_prompt = runtime.tasks.get_custom_instructions()
        return {
            "guard": _build_guard_snapshot(),
            "control": runtime.tasks.get_control_state(),
            "active_task": active_task,
            "tasks": runtime.tasks.list_tasks(limit=30),
            "pending_notes": runtime.tasks.pending_user_notes(),
            "recent_notes": runtime.tasks.recent_user_notes(limit=25),
            "events": [_serialize_event(ev) for ev in runtime.event_bus.recent(160)],
            "prompts": {
                "gemini_system_prompt": prompt_text,
                "is_custom_prompt": is_custom_prompt,
                "active_handoff_prompt": (resume_brief or {}).get("handoff_prompt", ""),
            },
        }

    @app.get("/favicon.ico")
    async def brand_favicon_ico():
        return Response(
            content=get_brand_ico_bytes(),
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/ui/icon.png")
    async def brand_icon_png(request: Request):
        if not _is_loopback_request(request):
            raise HTTPException(status_code=403, detail="Local console asset only.")
        return Response(
            content=get_brand_png_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/ui/manifest.json")
    async def console_web_manifest(request: Request):
        if not _is_loopback_request(request):
            raise HTTPException(status_code=403, detail="Local console asset only.")
        return JSONResponse(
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
    async def console_ui_page(request: Request, token: str | None = None):
        if not _is_loopback_request(request):
            return HTMLResponse(
                "<!doctype html><meta charset='utf-8'><title>403</title>"
                "<body style='font-family:Segoe UI,sans-serif;padding:40px;background:#0e0f12;color:#e3e3e3;'>"
                "<h3>403 Forbidden</h3><p>WinMCP Guard 控制台仅允许在本机访问。</p></body>",
                status_code=403,
            )

        if token and secrets.compare_digest(token.strip(), runtime.local_ui_token):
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
        return JSONResponse(_build_full_state(), headers={"Cache-Control": "no-store"})

    @app.get("/api/local/events")
    async def api_local_events(request: Request):
        _require_local_api(request)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=200)
        closed = threading.Event()

        def _push(event_name: str, payload: dict[str, Any]) -> None:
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

        def _on_guard_event(ev: GuardEvent) -> None:
            _push("audit_event", {"event": _serialize_event(ev), "counts": _compute_counts()})

        def _on_task_change(msg: dict[str, Any]) -> None:
            active_task = runtime.tasks.get_task()
            handoff = runtime.tasks.get_resume_brief().get("handoff_prompt", "") if active_task else ""
            prompt_text, is_custom_prompt = runtime.tasks.get_custom_instructions()
            _push(
                "task_state",
                {
                    "change": msg.get("type"),
                    "control": runtime.tasks.get_control_state(),
                    "active_task": active_task,
                    "tasks": runtime.tasks.list_tasks(limit=30),
                    "pending_notes": runtime.tasks.pending_user_notes(),
                    "active_handoff_prompt": handoff,
                    "gemini_system_prompt": prompt_text,
                    "is_custom_prompt": is_custom_prompt,
                },
            )

        def _on_status_change() -> None:
            _push("guard_status", {"guard": _build_guard_snapshot()})

        runtime.event_bus.subscribe(_on_guard_event)
        runtime.tasks.subscribe(_on_task_change)
        runtime.add_status_listener(_on_status_change)

        async def _stream():
            try:
                yield f"event: hello\ndata: {json.dumps({'guard': _build_guard_snapshot()}, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev_name, payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                closed.set()
                runtime.event_bus.unsubscribe(_on_guard_event)
                runtime.tasks.unsubscribe(_on_task_change)
                runtime.remove_status_listener(_on_status_change)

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
        return {"ok": True, "task": task, "handoff_prompt": runtime.tasks.get_resume_brief(task["task_id"]).get("handoff_prompt", "")}

    @app.get("/api/local/tasks/{task_id}")
    async def api_get_task(task_id: str, request: Request):
        _require_local_api(request)
        task = runtime.tasks.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found.")
        brief = runtime.tasks.get_resume_brief(task_id)
        return {"ok": True, "task": task, "handoff_prompt": brief.get("handoff_prompt", "")}

    @app.post("/api/local/tasks/{task_id}/select")
    async def api_select_task(task_id: str, request: Request):
        _require_local_api(request)
        task = runtime.tasks.select_active_task(None if task_id == "__none__" else task_id)
        if task_id != "__none__" and task is None:
            raise HTTPException(status_code=404, detail="Task not found.")
        handoff = runtime.tasks.get_resume_brief(task["task_id"]).get("handoff_prompt", "") if task else ""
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
        return {
            "ok": True,
            "removed": removed,
            "active_task": runtime.tasks.get_task(),
            "tasks": runtime.tasks.list_tasks(limit=30),
        }

    @app.delete("/api/local/tasks/{task_id}")
    async def api_delete_task(task_id: str, request: Request):
        _require_local_api(request)
        if not runtime.tasks.delete_task(task_id):
            raise HTTPException(status_code=404, detail="Task not found.")
        active_task = runtime.tasks.get_task()
        handoff = runtime.tasks.get_resume_brief(active_task["task_id"]).get("handoff_prompt", "") if active_task else ""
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
        note = runtime.tasks.add_user_note(text, task_id=task_id, mode=mode)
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
