from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from . import __version__
from .brand_icon import get_brand_ico_bytes, get_brand_png_bytes
from .event_bus import GuardEvent
from .history import HistoryError
from .runtime import GuardRuntime
from .sse import SseHub
from .task_store import TaskRecord

_PROXY_HEADERS = ("cf-connecting-ip", "cf-ray", "x-forwarded-for", "x-forwarded-host", "forwarded", "true-client-ip")
_LOCAL_COOKIE = "wmg_console_session"
_SESSION_COOKIE = "wmg_console_ai_session"
_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}
_ALLOWED_PEERS = {"127.0.0.1", "::1", "localhost", "testclient"}
_CSP = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'"


def _is_loopback(request: Request) -> bool:
    for header in _PROXY_HEADERS:
        if request.headers.get(header):
            return False
    host = (request.headers.get("host") or "").strip().lower()
    if host:
        host_only = host
        if host_only.startswith("["):
            host_only = host_only.split("]", 1)[0] + "]"
        elif ":" in host_only:
            host_only = host_only.split(":", 1)[0]
        if host_only not in _ALLOWED_HOSTS:
            return False
    peer = (request.client.host if request.client else "").strip().lower()
    return not peer or peer in _ALLOWED_PEERS


def _valid_token(request: Request, expected: str) -> bool:
    cookie = (request.cookies.get(_LOCAL_COOKIE) or "").strip()
    if cookie and secrets.compare_digest(cookie, expected):
        return True
    header = (request.headers.get("x-guard-local-token") or "").strip()
    return bool(header and secrets.compare_digest(header, expected))


def _event_dict(event: GuardEvent) -> dict[str, Any]:
    return {
        "timestamp": event.timestamp,
        "time_str": time.strftime("%H:%M:%S", time.localtime(event.timestamp)),
        "kind": event.kind,
        "tool": event.tool,
        "outcome": event.outcome,
        "risk": event.risk,
        "summary": event.summary,
        "detail": event.detail,
        **event.extra,
    }


def _task_for_ui(task: dict[str, Any]) -> dict[str, Any]:
    record = TaskRecord.from_dict(task)
    return record.to_ui_dict() if record is not None else {}


def mount_console_routes(
    app: FastAPI,
    runtime: GuardRuntime,
    *,
    render_ui_html: Callable[[], str],
    get_public_mcp_url: Callable[[], str] | None = None,
    on_kill_switch_toggle: Callable[[bool, str], None] | None = None,
    pick_directory: Callable[[], str | None] | None = None,
) -> None:
    hub = SseHub()
    _publish = hub.publish

    def _global_on_event(event: GuardEvent) -> None:
        session = str(event.extra.get("session") or "") or None
        data = {"event": _event_dict(event), "counts": _counts()}
        _publish("audit_event", data, session)
        _publish("log", data, session)
        if session is None:
            return
        if event.kind == "message":
            state = _state(session)
            _publish("message", data, session)
            _publish("task_state", {
                "change": "ai_replied",
                "control": state["control"],
                "active_task": state["active_task"],
                "tasks": state["tasks"],
                "pending_notes": state["pending_notes"],
                "gemini_system_prompt": state["prompts"]["gemini_system_prompt"],
                "is_custom_prompt": state["prompts"]["is_custom_prompt"],
            }, session)
        elif event.kind == "approval":
            _publish("approval", data, session)
        elif event.kind == "state":
            state = _state(session)
            _publish("state", {**data, "state": state}, session)
            _publish("guard_status", {"guard": _guard_snapshot(session)}, session)
        elif event.kind == "background_task":
            _publish("background_task", data, session)
        elif event.kind == "task":
            state = _state(session)
            _publish("task_state", {
                "change": "task_updated",
                "control": state["control"],
                "active_task": state["active_task"],
                "tasks": state["tasks"],
                "pending_notes": state["pending_notes"],
                "gemini_system_prompt": state["prompts"]["gemini_system_prompt"],
                "active_handoff_prompt": state["prompts"]["active_handoff_prompt"],
                "is_custom_prompt": state["prompts"]["is_custom_prompt"],
            }, session)
            _publish("task", {"task": state["active_task"], "tasks": state["tasks"]}, session)

    runtime.event_bus.subscribe(_global_on_event)

    def _check_origin(request: Request) -> None:
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            fetch_site = (request.headers.get("sec-fetch-site") or "").lower()
            if fetch_site in {"cross-site", "same-site"}:
                raise HTTPException(status_code=403, detail="cross-site request rejected")
            origin = request.headers.get("origin")
            if origin:
                parsed = urlsplit(origin)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.hostname not in _ALLOWED_HOSTS:
                    raise HTTPException(status_code=403, detail="cross-origin request rejected")

    def _require_local(request: Request) -> None:
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="local console only")
        _check_origin(request)
        if not runtime.console_token_valid() or not _valid_token(request, runtime.local_ui_token):
            raise HTTPException(status_code=401, detail="invalid or expired local console token")

    def _session_id(request: Request, *, for_write: bool = False) -> str:
        sid = (request.headers.get("x-guard-session") or request.cookies.get(_SESSION_COOKIE) or "").strip()
        if sid:
            if runtime.get_existing_session(sid) is not None:
                return sid
            if for_write:
                raise HTTPException(status_code=409, detail="会话已关闭，请刷新控制台后重试")
        latest = max(runtime.sessions(), key=lambda s: s.last_seen, default=None)
        return (latest or runtime.get_session(None)).session_id

    def _mcp_url() -> str:
        if get_public_mcp_url is not None:
            try:
                value = get_public_mcp_url()
                if value:
                    return value
            except Exception:
                pass
        if runtime.oauth is not None:
            value = runtime.oauth.public_base_url()
            if value:
                return value.rstrip("/") + "/mcp"
        return f"http://{runtime.config.server.listen_host}:{runtime.config.server.listen_port}/mcp"

    def _counts() -> dict[str, int]:
        counts = {"allow": 0, "approved": 0, "denied": 0, "redacted": 0, "task": 0}
        for event in runtime.event_bus.recent(500):
            if event.kind == "task":
                counts["task"] += 1
            elif event.outcome == "allow":
                counts["allow"] += 1
            elif event.outcome == "approved":
                counts["approved"] += 1
            elif event.outcome in {"denied", "deny", "timeout"}:
                counts["denied"] += 1
            elif event.outcome == "redacted":
                counts["redacted"] += 1
        return counts

    def _approval_dir_candidate(ticket: dict[str, Any]) -> str | None:
        if ticket.get("tool") not in {"write_file", "edit_file"}:
            return None
        try:
            preview = json.loads(str(ticket.get("preview") or "{}"))
        except ValueError:
            return None
        raw = preview.get("Path") if isinstance(preview, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = runtime.workspace / path
            candidate = path.resolve(strict=False).parent
            if runtime.policy.is_system_write_protected(path.parent, candidate):
                return None
            return str(candidate)
        except OSError:
            return None

    def _pending_approvals(session_id: str) -> list[dict[str, Any]]:
        result = []
        for ticket in runtime.approvals.pending(session_id):
            result.append({
                **ticket,
                "request_id": ticket["approval_id"],
                "tool_name": ticket["tool"],
                "remaining_s": max(0, int(ticket["expires_at"] - time.time())),
                "arguments_preview": ticket["preview"],
                "grant_dir_candidate": _approval_dir_candidate(ticket),
                "allow_session_option": False,
            })
        return result

    def _guard_snapshot(session_id: str) -> dict[str, Any]:
        return {
            "version": __version__,
            "server_mode": runtime.config.server.mode,
            "policy_mode": runtime.mode,
            "is_killed": runtime.is_killed,
            "kill_reason": runtime.kill_reason,
            "listen": f"http://{runtime.config.server.listen_host}:{runtime.config.server.listen_port}",
            "mcp_url": _mcp_url(),
            "oauth_enabled": bool(runtime.oauth is not None and runtime.config.oauth.enabled),
            "tool_count": runtime.tool_count,
            "default_workspace": str(runtime.workspace),
            "pending_approvals": _pending_approvals(session_id),
            "counts": _counts(),
            "inline_spillover_chars": runtime.config.redactor.inline_spillover_chars,
            "writable_roots": [str(p) for p in runtime.configured_roots],
            "session_writable_roots": [str(p) for p in runtime.session_roots(session_id)],
            "can_pick_directory": pick_directory is not None,
            "gates_enabled": runtime.config.agent.task_tools_enabled,
        }

    def _control(session_id: str) -> dict[str, Any]:
        session = runtime.get_session(session_id)
        return {
            "ai_paused": session.paused,
            "pause_reason": session.pause_reason,
            "execution_streak": session.execution_streak,
            "unreplied_count": sum(1 for m in session.messages if m.kind == "reply" and not m.replied),
            "pending_replies": sum(1 for m in session.messages if m.kind == "reply" and not m.replied),
            "unreported_streak": session.execution_streak,
        }

    def _state(session_id: str) -> dict[str, Any]:
        session = runtime.get_session(session_id)
        active = runtime.tasks.active(session_id)
        tasks = runtime.tasks.list(session_id, 30, include_detached=True)
        active_dict = _task_for_ui(active.to_dict()) if active else None
        if active_dict is not None:
            active_dict["entries"] = [
                {
                    "kind": "user_note" if message.role == "user" else "ai_reply",
                    "message": message.text,
                    "timestamp": message.created_at,
                    "phase": "你" if message.role == "user" else "Gemini",
                    "delivered": message.delivered,
                    "delivered_via_tool": "console_say" if message.replied else ("等待回复" if message.delivered else ""),
                }
                for message in session.messages[-80:]
            ]
        instructions = runtime.tasks.custom_instructions()
        return {
            "guard": _guard_snapshot(session_id),
            "control": _control(session_id),
            "active_task": active_dict,
            "tasks": [_task_for_ui(task) for task in tasks],
            "pending_notes": [
                {"message_id": m.message_id, "message": m.text, "mode": m.kind, "delivered": m.delivered}
                for m in session.messages
                if m.kind in {"whisper", "steering", "reply"} and not m.replied
            ],
            "recent_notes": [
                {"message_id": m.message_id, "message": m.text, "role": m.role, "mode": m.kind, "created_at": m.created_at}
                for m in session.messages[-25:]
            ],
            "events": [_event_dict(event) for event in runtime.event_bus.recent(160)],
            "prompts": {
                "gemini_system_prompt": instructions,
                "is_custom_prompt": bool(instructions),
                "active_handoff_prompt": runtime.tasks.handoff(active) if active else "",
            },
            "session_id": session_id,
            "sessions": [
                {"session_id": item.session_id, "last_seen": item.last_seen, "paused": item.paused}
                for item in sorted(runtime.sessions(), key=lambda value: value.last_seen, reverse=True)
            ],
        }

    @app.get("/favicon.ico")
    async def favicon():
        return Response(content=get_brand_ico_bytes(), media_type="image/x-icon", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/ui/icon.png")
    async def icon(request: Request):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="local only")
        return Response(content=get_brand_png_bytes(), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/ui/manifest.json")
    async def manifest(request: Request):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="local only")
        return JSONResponse(
            {
                "name": "WinMCP Guard",
                "short_name": "WinMCP Guard",
                "start_url": "/ui",
                "display": "standalone",
                "background_color": "#0e0f12",
                "theme_color": "#0e0f12",
                "icons": [{"src": "/ui/icon.png", "sizes": "256x256", "type": "image/png", "purpose": "any"}],
            }
        )

    @app.get("/ui", response_class=HTMLResponse)
    async def ui(request: Request):
        if not _is_loopback(request):
            return HTMLResponse("<h1>403 Forbidden</h1>", status_code=403)
        return HTMLResponse(
            render_ui_html(),
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": _CSP,
            },
        )

    @app.post("/api/local/session")
    async def local_session(request: Request):
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="local only")
        _check_origin(request)
        body = await request.json() if (await request.body()) else {}
        token = str(body.get("token") or request.headers.get("x-guard-local-token") or "")
        if not runtime.console_token_valid() or not token or not secrets.compare_digest(token, runtime.local_ui_token):
            raise HTTPException(status_code=401, detail="invalid or expired local token")
        response = JSONResponse({"ok": True})
        response.set_cookie(
            _LOCAL_COOKIE,
            runtime.local_ui_token,
            httponly=True,
            samesite="strict",
            path="/",
            secure=request.url.scheme == "https",
        )
        selected = str(body.get("session_id") or "").strip()
        if selected:
            response.set_cookie(_SESSION_COOKIE, runtime.get_session(selected).session_id, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/api/local/state")
    async def state(request: Request):
        _require_local(request)
        return JSONResponse(_state(_session_id(request)), headers={"Cache-Control": "no-store"})

    @app.get("/api/local/jobs")
    async def jobs(request: Request):
        _require_local(request)
        rows = await asyncio.to_thread(runtime.jobs.list, None)
        return JSONResponse({"jobs": runtime.redactor.scrub_json(rows)[0]}, headers={"Cache-Control": "no-store"})

    @app.post("/api/local/jobs/{task_id}/stop")
    async def stop_job(task_id: str, request: Request):
        _require_local(request)
        try:
            job = await asyncio.to_thread(runtime.jobs.kill, None, task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="command not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        runtime.event_bus.emit(kind="background_task", tool="console", outcome="info", summary=f"Stop command {task_id}: {job['status']}")
        return {"status": job["status"]}

    @app.get("/api/local/sessions")
    async def sessions(request: Request):
        _require_local(request)
        return {
            "ok": True,
            "sessions": [
                {"session_id": session.session_id, "last_seen": session.last_seen, "paused": session.paused}
                for session in sorted(runtime.sessions(), key=lambda item: item.last_seen, reverse=True)
            ],
            "selected": _session_id(request),
        }

    @app.post("/api/local/sessions")
    async def select_session(request: Request):
        _require_local(request)
        body = await request.json()
        sid = str(body.get("session_id") or "").strip()
        if not sid:
            raise HTTPException(status_code=400, detail="session_id is required")
        if runtime.get_existing_session(sid) is None:
            raise HTTPException(status_code=404, detail="session not found")
        response = JSONResponse({"ok": True, "session_id": sid})
        response.set_cookie(_SESSION_COOKIE, sid, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/api/local/events")
    async def events(request: Request):
        _require_local(request)
        loop = asyncio.get_running_loop()
        selected = _session_id(request)
        queue: asyncio.Queue[tuple[str, dict[str, Any], int]] = asyncio.Queue(maxsize=300)
        closed = threading.Event()
        client_id = hub.register(selected, queue, loop, closed)

        async def stream():
            nonlocal selected, client_id
            last_id = request.headers.get("last-event-id")
            last = int(last_id) if last_id and last_id.isdigit() else 0
            try:
                yield f"event: hello\ndata: {json.dumps({'guard': _guard_snapshot(selected)}, ensure_ascii=False)}\n\n"
                yield f"event: state\ndata: {json.dumps(_state(selected), ensure_ascii=False)}\n\n"
                for event_name, payload, event_id in hub.replay(selected, last):
                    yield f"id: {event_id}\nevent: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    candidate = _session_id(request)
                    if candidate != selected:
                        hub.unregister(client_id)
                        selected = candidate
                        while not queue.empty():
                            try:
                                queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                        client_id = hub.register(selected, queue, loop, closed)
                        yield f"event: state\ndata: {json.dumps(_state(selected), ensure_ascii=False)}\n\n"
                    try:
                        event_name, payload, event_id = await asyncio.wait_for(queue.get(), timeout=5.0)
                        yield f"id: {event_id}\nevent: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                closed.set()
                hub.unregister(client_id)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/local/pause")
    async def pause(request: Request):
        _require_local(request)
        if not runtime.config.agent.task_tools_enabled:
            raise HTTPException(status_code=409, detail="task tools are disabled")
        body = await request.json() if (await request.body()) else {}
        sid = _session_id(request, for_write=True)
        if bool(body.get("paused", True)):
            runtime.pause(sid, str(body.get("reason") or "Paused from local console"))
        else:
            runtime.resume(sid)
        return {"ok": True, "control": _control(sid), "active_task": _task_for_ui(runtime.tasks.active(sid).to_dict()) if runtime.tasks.active(sid) else None}

    @app.post("/api/local/steering")
    async def steering(request: Request):
        _require_local(request)
        if not runtime.config.agent.task_tools_enabled:
            raise HTTPException(status_code=409, detail="task tools are disabled")
        body = await request.json()
        text = str(body.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="message text is empty")
        sid = _session_id(request, for_write=True)
        if body.get("task_id"):
            runtime.tasks.select(sid, str(body["task_id"]))
        elif body.get("create_task_if_empty") and runtime.tasks.active(sid) is None:
            runtime.tasks.begin(sid, title=text[:80], goal=text, workspace=str(runtime.workspace))
        mode = str(body.get("mode") or "whisper").lower()
        if mode == "auto":
            mode = "pause" if any(word in text.lower() for word in ("停下", "暂停", "别做了", "stop")) else "reply"
        if mode == "pause":
            runtime.add_user_message(sid, text, kind="reply")
            runtime.pause(sid, text)
        elif mode == "reply":
            runtime.add_user_message(sid, text, kind="reply")
        else:
            runtime.add_user_message(sid, text, kind="whisper")
        return {"ok": True, "note": {"mode": mode, "text": text}, "control": _control(sid), "active_task": _task_for_ui(runtime.tasks.active(sid).to_dict()) if runtime.tasks.active(sid) else None}

    @app.post("/api/local/instructions")
    async def instructions(request: Request):
        _require_local(request)
        body = await request.json() if (await request.body()) else {}
        text = runtime.tasks.set_custom_instructions(None if body.get("reset") else str(body.get("text") or ""))
        return {"ok": True, "gemini_system_prompt": text, "is_custom_prompt": bool(text)}

    @app.post("/api/local/kill-switch")
    async def kill_switch(request: Request):
        _require_local(request)
        body = await request.json() if (await request.body()) else {}
        engage = bool(body.get("engage", not runtime.is_killed))
        reason = str(body.get("reason") or "console kill switch")
        if on_kill_switch_toggle is not None:
            await asyncio.to_thread(on_kill_switch_toggle, engage, reason)
        elif engage:
            await asyncio.to_thread(runtime.engage_kill_switch, reason)
        else:
            runtime.reset_kill_switch()
        return {"ok": True, "guard": _guard_snapshot(_session_id(request))}

    @app.get("/api/local/approvals")
    async def approvals(request: Request):
        _require_local(request)
        return {"ok": True, "pending": _pending_approvals(_session_id(request))}

    @app.post("/api/local/approvals/{approval_id}")
    async def resolve_approval(approval_id: str, request: Request):
        _require_local(request)
        body = await request.json() if (await request.body()) else {}
        outcome = str(body.get("outcome") or "deny").lower()
        approve = outcome in {"allow_once", "allow_session", "allow_dir_session", "approve", "allow"}
        grant_error = ""
        try:
            ticket = runtime.approvals.resolve(
                approval_id,
                approve=approve,
                confirm=str(body.get("confirm") or ""),
                decided_by="web_console",
                comment=str(body.get("comment") or ""),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="approval not found") from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=410, detail="approval expired") from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if approve and outcome == "allow_dir_session":
            candidate = str(body.get("path") or "") or _approval_dir_candidate({"tool": ticket.tool, "preview": ticket.preview})
            if candidate:
                try:
                    runtime.grant_session_root(ticket.session_id, candidate)
                except ValueError as exc:
                    grant_error = str(exc)
        runtime.event_bus.emit(
            kind="approval",
            tool=ticket.tool,
            outcome=ticket.decision,
            risk=ticket.risk,
            summary=ticket.reason,
            detail=approval_id,
            session=ticket.session_id,
        )
        return {"ok": True, "approval_id": approval_id, "outcome": ticket.decision, "grant_error": grant_error or None}

    def _history_path(raw: str, session_id: str | None = None):
        if not raw:
            raise HTTPException(status_code=400, detail="path is required")
        decision = runtime.policy.check_path(raw, action="read", session_roots=runtime.session_roots(session_id))
        if decision.effect != "allow":
            raise HTTPException(status_code=403, detail=decision.reason)
        return Path(decision.resource)

    @app.get("/api/local/history")
    async def history(request: Request):
        _require_local(request)
        raw = request.query_params.get("path") or ""
        try:
            return {"ok": True, "snapshots": runtime.history.list(_history_path(raw, _session_id(request)))}
        except HistoryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/local/history/{snapshot_id}/restore")
    async def restore_history(snapshot_id: str, request: Request):
        _require_local(request)
        body = await request.json() if (await request.body()) else {}
        try:
            return runtime.history.restore(_history_path(str(body.get("path") or ""), _session_id(request, for_write=True)), snapshot_id)
        except HistoryError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/local/tasks")
    async def create_task(request: Request):
        _require_local(request)
        if not runtime.config.agent.task_tools_enabled:
            raise HTTPException(status_code=409, detail="task tools are disabled")
        body = await request.json()
        title = str(body.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="task title is required")
        sid = _session_id(request, for_write=True)
        task = runtime.tasks.begin(sid, title=title, goal=str(body.get("goal") or ""), steps=body.get("steps"), workspace=str(runtime.workspace), focus=str(body.get("focus") or ""))
        return {"ok": True, "task": _task_for_ui(task.to_dict())}

    @app.get("/api/local/tasks/{task_id}")
    async def get_task(task_id: str, request: Request):
        _require_local(request)
        task = runtime.tasks.get(_session_id(request), task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        return {"ok": True, "task": _task_for_ui(task.to_dict())}

    @app.post("/api/local/tasks/{task_id}/select")
    async def select_task(task_id: str, request: Request):
        _require_local(request)
        task = runtime.tasks.select(_session_id(request, for_write=True), task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="task not found")
        return {"ok": True, "active_task": _task_for_ui(task.to_dict()), "handoff_prompt": runtime.tasks.handoff(task)}

    @app.post("/api/local/tasks/{task_id}/complete")
    async def complete_task(task_id: str, request: Request):
        _require_local(request)
        if not runtime.config.agent.task_tools_enabled:
            raise HTTPException(status_code=409, detail="task tools are disabled")
        try:
            result = runtime.tasks.context(_session_id(request, for_write=True), "complete", task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="task not found") from exc
        return {"ok": True, **result}

    @app.delete("/api/local/tasks/{task_id}")
    async def delete_task(task_id: str, request: Request):
        _require_local(request)
        sid = _session_id(request, for_write=True)
        if not runtime.tasks.delete(sid, task_id):
            raise HTTPException(status_code=404, detail="task not found")
        active = runtime.tasks.active(sid)
        return {"ok": True, "active_task": _task_for_ui(active.to_dict()) if active else None, "tasks": [_task_for_ui(t) for t in runtime.tasks.list(sid, 30, include_detached=True)]}

    @app.delete("/api/local/tasks")
    async def clear_tasks(request: Request):
        _require_local(request)
        sid = _session_id(request, for_write=True)
        removed = runtime.tasks.clear_completed(sid)
        active = runtime.tasks.active(sid)
        return {"ok": True, "removed": removed, "active_task": _task_for_ui(active.to_dict()) if active else None, "tasks": [_task_for_ui(t) for t in runtime.tasks.list(sid, 30, include_detached=True)]}

    @app.post("/api/local/mode")
    async def set_mode(request: Request):
        _require_local(request)
        body = await request.json() if (await request.body()) else {}
        mode = str(body.get("mode") or "").strip()
        try:
            await runtime.set_mode(mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        session_id = _session_id(request)
        return {"ok": True, "guard": _guard_snapshot(session_id), "state": _state(session_id)}

    @app.get("/api/local/directories")
    async def list_directories(request: Request):
        _require_local(request)
        session_id = _session_id(request)
        return {
            "ok": True,
            "writable_roots": [str(p) for p in runtime.configured_roots],
            "session_writable_roots": [str(p) for p in runtime.session_roots(session_id)],
            "can_pick_directory": pick_directory is not None,
        }

    @app.post("/api/local/directories")
    async def add_directory(request: Request):
        _require_local(request)
        body = await request.json() if (await request.body()) else {}
        session_id = _session_id(request, for_write=True)
        raw = str(body.get("path") or "").strip()
        if (not raw or body.get("pick")) and pick_directory is not None:
            raw = str(await asyncio.to_thread(pick_directory) or "").strip()
            if runtime.get_existing_session(session_id) is None:
                raise HTTPException(status_code=409, detail="会话已关闭，请刷新控制台后重试")
        if not raw:
            raise HTTPException(status_code=400, detail="path is required")
        try:
            target = runtime.grant_session_root(session_id, raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "path": str(target), "added": str(target), "guard": _guard_snapshot(session_id)}

    @app.delete("/api/local/directories")
    async def remove_directory(request: Request):
        _require_local(request)
        body = await request.json() if (await request.body()) else {}
        session_id = _session_id(request, for_write=True)
        raw = str(body.get("path") or request.query_params.get("path") or "").strip()
        if raw:
            changed = runtime.revoke_session_root(session_id, raw)
        else:
            runtime.clear_session_roots(session_id)
            changed = True
        return {"ok": changed, "guard": _guard_snapshot(session_id)}

    @app.post("/api/local/secrets/pin")
    async def pin(request: Request):
        _require_local(request)
        if runtime.oauth is None:
            raise HTTPException(status_code=404, detail="OAuth is disabled")
        return JSONResponse({"ok": True, "pin": runtime.oauth.admin_pin}, headers={"Cache-Control": "no-store"})
