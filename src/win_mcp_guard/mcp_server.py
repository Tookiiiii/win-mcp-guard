from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from . import __version__
from .oauth import OAuthServer
from .policy import PolicyDecision
from .proxy import GuardRuntime, create_app as create_proxy_app
from .tools_builtin import BuiltinToolset, ToolOutput

SUPPORTED_MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_SESSION_IDLE_TTL_S = 1800.0
_MAX_SESSIONS = 1024
_SSE_KEEPALIVE_INTERVAL_S = 12.0


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _mcp_tool_text_error(req_id: Any, message: str) -> dict[str, Any]:
    return _rpc_result(
        req_id,
        {"content": [{"type": "text", "text": message}], "isError": True},
    )


def _format_tool_output(
    req_id: Any,
    output: ToolOutput,
    *,
    runtime: GuardRuntime,
    tool_name: str,
) -> dict[str, Any]:
    scrubbed_data, rep = runtime.redactor.scrub_json(output.data)
    if rep.redacted_count or rep.truncated:
        runtime.event_bus.emit(
            kind="redaction",
            tool=tool_name,
            outcome="redacted",
            risk="high" if rep.redacted_count else "low",
            summary=f"Scrubbed {rep.redacted_count} secret(s), truncated={rep.truncated}",
            detail=", ".join(rep.matched_rules),
        )

    text_body = json.dumps(scrubbed_data, ensure_ascii=False, indent=2)
    text_body, rep2 = runtime.redactor.scrub_text(text_body)
    if rep2.redacted_count or rep2.truncated:
        runtime.event_bus.emit(
            kind="redaction",
            tool=tool_name,
            outcome="redacted",
            risk="high" if rep2.redacted_count else "low",
            summary=f"Post-JSON scrub: {rep2.redacted_count} secret(s), truncated={rep2.truncated}",
            detail=", ".join(rep2.matched_rules),
        )

    content: list[dict[str, Any]] = [{"type": "text", "text": text_body}]
    for img_bytes, mime in output.images:
        content.append({
            "type": "image",
            "data": base64.b64encode(img_bytes).decode("ascii"),
            "mimeType": mime,
        })

    return _rpc_result(req_id, {"content": content, "isError": output.is_error})


def create_standalone_app(
    runtime: GuardRuntime,
    *,
    oauth_server: OAuthServer | None = None,
    toolset: BuiltinToolset | None = None,
) -> FastAPI:
    """Create the 100% standalone, zero-dependency WinMCP Guard MCP + OAuth 2.1 server."""
    oauth = oauth_server or OAuthServer(
        runtime.config,
        event_bus=runtime.event_bus,
        redactor=runtime.redactor,
    )
    tools = toolset or BuiltinToolset(runtime.config, runtime.policy, runtime.native_tools)

    runtime.oauth = oauth  # type: ignore[attr-defined]
    runtime.toolset = tools  # type: ignore[attr-defined]

    sessions_lock = threading.RLock()
    sessions: dict[str, float] = {}

    def touch_session(sid: str) -> None:
        now = time.monotonic()
        with sessions_lock:
            sessions[sid] = now
            if len(sessions) > _MAX_SESSIONS:
                cutoff = now - _SESSION_IDLE_TTL_S
                for k, ts in list(sessions.items()):
                    if ts < cutoff:
                        sessions.pop(k, None)
                while len(sessions) > _MAX_SESSIONS:
                    oldest = min(sessions, key=lambda k: sessions[k])
                    sessions.pop(oldest, None)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            tools.kill_all_jobs()
            await tools.close_browsers()

    app = FastAPI(title="WinMCP Guard (Standalone)", version=__version__, lifespan=lifespan)
    app.state.runtime = runtime
    app.state.oauth = oauth
    app.state.toolset = tools

    oauth.mount_routes(app)

    @app.get("/", response_class=HTMLResponse)
    async def landing():
        status_text = "KILL SWITCH ACTIVE" if runtime.is_killed else f"PROTECTING ({runtime.mode})"
        return HTMLResponse(
            f"""<!doctype html><html><head><meta charset="utf-8"><title>WinMCP Guard</title></head>
            <body style="background:#0b0f17;color:#e2e8f0;font-family:Segoe UI,sans-serif;padding:40px;">
            <h2>🛡️ WinMCP Guard v{__version__}</h2>
            <p>Status: <b>{status_text}</b> | Standalone MCP StreamableHTTP Endpoint: <code>/mcp</code></p>
            </body></html>"""
        )

    @app.get("/healthz")
    async def healthz():
        return {
            "ok": not runtime.is_killed,
            "guard": "win-mcp-guard",
            "version": __version__,
            "server_mode": "standalone",
            "policy_mode": runtime.mode,
            "kill_switch": runtime.is_killed,
            "tool_count": len(tools.tool_schemas()),
            "public_base_url": oauth.public_base_url(),
        }

    @app.get("/readyz")
    async def readyz():
        if runtime.is_killed:
            return JSONResponse(status_code=503, content={"ok": False, "kill_switch": True})
        return {"ok": True, "mode": runtime.mode}

    async def handle_rpc_message(
        msg: dict[str, Any],
        *,
        session_id: str | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}

        if method == "notifications/initialized" or (req_id is None and method.startswith("notifications/")):
            return None, session_id

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "2025-03-26")
            negotiated = client_proto if client_proto in SUPPORTED_MCP_VERSIONS else "2025-03-26"
            new_sid = session_id or uuid.uuid4().hex
            touch_session(new_sid)
            runtime.event_bus.emit(
                kind="system",
                tool="mcp",
                outcome="info",
                risk="low",
                summary=f"MCP session initialized ({negotiated})",
                detail=f"session={new_sid[:8]}",
            )
            return (
                _rpc_result(
                    req_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {},
                            "prompts": {},
                        },
                        "serverInfo": {
                            "name": "win-mcp-guard",
                            "version": __version__,
                        },
                    },
                ),
                new_sid,
            )

        if method == "ping":
            return _rpc_result(req_id, {}), session_id

        if method == "tools/list":
            return _rpc_result(req_id, {"tools": tools.tool_schemas()}), session_id

        if method == "resources/list":
            return _rpc_result(req_id, {"resources": []}), session_id

        if method == "resources/templates/list":
            return _rpc_result(req_id, {"resourceTemplates": []}), session_id

        if method == "prompts/list":
            return _rpc_result(req_id, {"prompts": []}), session_id

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}

            decision: PolicyDecision = runtime.policy.evaluate(tool_name, arguments)

            if decision.action == "deny":
                runtime.event_bus.emit(
                    kind="decision",
                    tool=tool_name,
                    outcome="denied",
                    risk=decision.risk,
                    summary=decision.summary,
                    detail=f"[{decision.rule_id}] {decision.reason}",
                )
                return (
                    _mcp_tool_text_error(
                        req_id,
                        f"[WinMCP Guard DENIED] Tool '{tool_name}' blocked by security policy "
                        f"({decision.rule_id}): {decision.reason}",
                    ),
                    session_id,
                )

            if decision.action == "approve":
                grant_dir = runtime.policy.suggested_grant_directory(decision)
                runtime.event_bus.emit(
                    kind="approval",
                    tool=tool_name,
                    outcome="pending",
                    risk=decision.risk,
                    summary=decision.summary,
                    detail=f"Waiting for desktop approval ({decision.rule_id})",
                )
                approval_res = await runtime.approval.request_approval(
                    tool_name=tool_name,
                    arguments=arguments,
                    decision=decision,
                    grant_dir_candidate=grant_dir,
                )
                if not approval_res.approved:
                    runtime.event_bus.emit(
                        kind="approval",
                        tool=tool_name,
                        outcome=approval_res.outcome,
                        risk=decision.risk,
                        summary=decision.summary,
                        detail=approval_res.comment,
                    )
                    return (
                        _mcp_tool_text_error(
                            req_id,
                            f"[WinMCP Guard REJECTED] Tool '{tool_name}' was not approved "
                            f"({approval_res.outcome}: {approval_res.comment}).",
                        ),
                        session_id,
                    )
                if approval_res.outcome == "allow_dir_session" and grant_dir:
                    try:
                        granted = runtime.policy.add_session_writable_root(grant_dir)
                        runtime.event_bus.emit(
                            kind="system",
                            tool="policy",
                            outcome="approved",
                            risk="low",
                            summary=f"Hot-granted session writable directory: {granted}",
                        )
                        runtime._notify_status()
                    except PermissionError:
                        pass
                runtime.event_bus.emit(
                    kind="approval",
                    tool=tool_name,
                    outcome="approved",
                    risk=decision.risk,
                    summary=decision.summary,
                    detail=f"{approval_res.outcome} ({approval_res.decided_by})",
                )
            else:
                runtime.event_bus.emit(
                    kind="decision",
                    tool=tool_name,
                    outcome="allow",
                    risk=decision.risk,
                    summary=decision.summary,
                    detail=decision.rule_id,
                )

            output = await tools.call(tool_name, arguments)
            return _format_tool_output(req_id, output, runtime=runtime, tool_name=tool_name), session_id

        return _rpc_error(req_id, -32601, f"Method not found: {method}"), session_id

    @app.api_route("/mcp", methods=["HEAD", "OPTIONS"])
    async def mcp_head_or_options(request: Request):
        if request.method == "OPTIONS":
            return Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, POST, DELETE, HEAD, OPTIONS",
                    "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
                    "Access-Control-Max-Age": "600",
                },
            )
        # Gemini Web Custom Apps probes `HEAD /mcp` first to discover OAuth via 401 + WWW-Authenticate!
        if runtime.is_killed:
            return Response(status_code=503)
        try:
            oauth.verify_request(request)
        except HTTPException as exc:
            return Response(status_code=exc.status_code, headers=exc.headers or {})
        return Response(status_code=200)

    @app.post("/mcp")
    async def mcp_post(request: Request):
        if runtime.is_killed:
            return JSONResponse(
                status_code=503,
                content=_rpc_error(None, -32000, f"WinMCP Guard Kill Switch is active: {runtime.kill_reason}"),
            )

        try:
            oauth.verify_request(request)
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers or {},
            )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content=_rpc_error(None, -32700, "Parse error: invalid JSON"))

        session_id = request.headers.get("mcp-session-id")
        if session_id:
            touch_session(session_id)

        accept_hdr = (request.headers.get("accept") or "").lower()
        client_accepts_sse = "text/event-stream" in accept_hdr

        if isinstance(body, dict):
            method = str(body.get("method") or "")
            # For tools/call when client accepts SSE (e.g. Gemini Web over Cloudflare Tunnel),
            # stream SSE keepalive comments every 12s while awaiting HITL approval or slow shell
            # commands so Cloudflare never drops the connection with 524 at 100s!
            if method == "tools/call" and client_accepts_sse:
                headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
                if session_id:
                    headers["Mcp-Session-Id"] = session_id

                async def sse_tool_stream():
                    task = asyncio.create_task(handle_rpc_message(body, session_id=session_id))
                    try:
                        while not task.done():
                            done, _ = await asyncio.wait({task}, timeout=_SSE_KEEPALIVE_INTERVAL_S)
                            if done:
                                break
                            yield ": keepalive\n\n"
                        rpc_out, _ = await task
                        if rpc_out is not None:
                            yield f"event: message\ndata: {json.dumps(rpc_out, ensure_ascii=False)}\n\n"
                    except asyncio.CancelledError:
                        task.cancel()
                        raise

                return StreamingResponse(
                    sse_tool_stream(),
                    status_code=200,
                    media_type="text/event-stream",
                    headers=headers,
                )

            rpc_out, out_sid = await handle_rpc_message(body, session_id=session_id)
            headers = {}
            if out_sid:
                headers["Mcp-Session-Id"] = out_sid
            if rpc_out is None:
                return Response(status_code=202, headers=headers)
            return JSONResponse(content=rpc_out, status_code=200, headers=headers)

        if isinstance(body, list):
            responses: list[dict[str, Any]] = []
            out_sid = session_id
            for item in body:
                if not isinstance(item, dict):
                    continue
                rpc_out, out_sid = await handle_rpc_message(item, session_id=out_sid)
                if rpc_out is not None:
                    responses.append(rpc_out)
            headers = {"Mcp-Session-Id": out_sid} if out_sid else {}
            if not responses:
                return Response(status_code=202, headers=headers)
            return JSONResponse(content=responses, status_code=200, headers=headers)

        return JSONResponse(status_code=400, content=_rpc_error(None, -32600, "Invalid JSON-RPC request"))

    @app.get("/mcp")
    async def mcp_get(request: Request):
        if runtime.is_killed:
            return JSONResponse(status_code=503, content={"ok": False, "kill_switch": True})
        try:
            oauth.verify_request(request)
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers or {},
            )

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        sid = request.headers.get("mcp-session-id")
        if sid:
            touch_session(sid)
            headers["Mcp-Session-Id"] = sid

        async def sse_keepalive():
            yield ": win-mcp-guard connected\n\n"
            while not runtime.is_killed:
                if await request.is_disconnected():
                    break
                await asyncio.sleep(15.0)
                if runtime.is_killed or await request.is_disconnected():
                    break
                yield ": keepalive\n\n"

        return StreamingResponse(
            sse_keepalive(),
            media_type="text/event-stream",
            headers=headers,
        )

    @app.delete("/mcp")
    async def mcp_delete(request: Request):
        try:
            oauth.verify_request(request)
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers or {},
            )
        sid = request.headers.get("mcp-session-id")
        if sid:
            with sessions_lock:
                sessions.pop(sid, None)
        return JSONResponse({"ok": True, "closed_session": sid})

    return app


def create_guard_app(runtime: GuardRuntime) -> FastAPI:
    """Factory that builds either the Standalone All-in-One server or optional Proxy server."""
    if runtime.config.server.mode == "proxy":
        return create_proxy_app(runtime)
    return create_standalone_app(runtime)
