from __future__ import annotations

import asyncio
import base64
import codecs
import json
import math
import re
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from . import __version__
from .agent_tools import AgentToolset, ToolOutput, create_tool_packs
from .approval_api import mount_approval_routes
from .approval_wait import command_wait_deadline, wait_for_decision
from .console_api import mount_console_routes
from .console_ui import render_console_html
from .desktop_bridge import DesktopApprovalBridge
from .event_bus import GuardEvent
from .mcp_server import MAX_BODY_BYTES, MCP_PROTOCOL_VERSION, SUPPORTED_MCP_VERSIONS, RateLimiter, _allowed_host, _auth_key, _loopback_host, _validate_origin
from .oauth import OAuthServer
from .policy import PolicyDecision
from .redactor import SecretRedactor
from .runtime import GuardRuntime, RuntimeSession
from .tunnel import TunnelManager

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
}
_BATCH_HEADERS = {"mcp-session-id", "mcp-protocol-version", "www-authenticate", "retry-after"}
_SSE_MEDIA_TYPE = "text/event-stream"
_SSE_LINE_END = re.compile(r"\r\n?|\n")
_NO_REQUEST_ID = object()


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _tool_text(text: str, *, is_error: bool = False, images: list[tuple[bytes, str]] | None = None) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for data, mime in images or []:
        content.append({"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": mime})
    return {"content": content, "isError": is_error}


def _approval_text(ticket: Any) -> str:
    return json.dumps(
        {
            "ok": False,
            "code": "APPROVAL_REQUIRED",
            "approval_id": ticket.approval_id,
            "risk": ticket.risk,
            "reason": ticket.reason,
            "expires_in_s": max(0, int(ticket.expires_at - time.monotonic())),
            "preview": ticket.preview,
            "instruction": "Ask the local user to approve in the WinMCP Guard console or desktop popup, then retry the same tool call.",
        },
        ensure_ascii=False,
    )


def _upstream_base(url: str) -> tuple[str, str]:
    parsed = urlsplit(url.rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("server.upstream_url must be an http(s) URL")
    base = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path or "/mcp"
    return base, path


def _request_headers(request: Request) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in request.headers.items():
        if key.lower() not in _HOP_BY_HOP and key.lower() not in {"host", "origin", "referer", "accept-encoding"}:
            result[key] = value
    return result


def _response_headers(response: httpx.Response) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in response.headers.items():
        if key.lower() not in _HOP_BY_HOP and key.lower() != "content-type":
            result[key] = value
    return result


def _media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").partition(";")[0].strip().lower()


class _SseFrames:
    """Split only on SSE line endings and yield blank-line-terminated frames."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
        self._skip_lf = False
        self._line: list[str] = []
        self._frame: list[str] = []

    def feed(self, chunk: bytes) -> Iterator[list[str]]:
        text = self._decoder.decode(chunk)
        if not text:
            return
        # The preceding CR already ended a line, even if its LF is in this chunk.
        start = int(self._skip_lf and text.startswith("\n"))
        self._skip_lf = text.endswith("\r")
        for end in _SSE_LINE_END.finditer(text, start):
            line = text[start:end.start()]
            start = end.end()
            if self._line:
                self._line.append(line)
                line = "".join(self._line)
                self._line.clear()
            if line:
                self._frame.append(line)
            elif self._frame:
                frame, self._frame = self._frame, []
                yield frame
        if start < len(text):
            self._line.append(text[start:])


def _sse_data(frame: list[str]) -> str | None:
    lines = []
    for line in frame:
        field, _, value = line.partition(":")
        if field == "data":
            lines.append(value.removeprefix(" "))
    return "\n".join(lines) if lines else None


def _valid_id(value: Any) -> bool:
    return value is None or type(value) in (str, int) or (type(value) is float and math.isfinite(value))


def _rpc_reply(payload: Any, req_id: Any) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("jsonrpc") == "2.0"
        and "method" not in payload
        and "id" in payload
        and _valid_id(payload["id"])
        and payload["id"] == req_id
        and ("result" in payload) != ("error" in payload)
    )


def _redact_json(payload: Any, redactor: SecretRedactor, req_id: Any = _NO_REQUEST_ID) -> Any:
    scrubbed, _report = redactor.scrub_json(payload)
    if req_id is not _NO_REQUEST_ID and _rpc_reply(payload, req_id):
        scrubbed["id"] = req_id
    return scrubbed


def _redact_sse_frame(frame: list[str], redactor: SecretRedactor, req_id: Any = _NO_REQUEST_ID) -> str:
    data = _sse_data(frame)
    if data is None:
        return "\n".join(frame) + "\n\n"
    try:
        payload = json.loads(data)
    except ValueError:
        data, _report = redactor.scrub_text(data)
    else:
        data = json.dumps(_redact_json(payload, redactor, req_id), separators=(",", ":"))
    lines = [line for line in frame if line != "data" and not line.startswith("data:")]
    lines.extend("data: " + line for line in data.split("\n"))
    return "\n".join(lines) + "\n\n"


def _json_payload(response: httpx.Response, req_id: Any) -> dict[str, Any]:
    if _media_type(response) == _SSE_MEDIA_TYPE:
        for frame in _SseFrames().feed(response.content):
            data = _sse_data(frame)
            if data is None:
                continue
            try:
                payload = json.loads(data)
            except ValueError:
                continue
            if _rpc_reply(payload, req_id):
                return payload
    else:
        payload = response.json()
        if _rpc_reply(payload, req_id):
            return payload
    raise ValueError("upstream did not return a matching JSON-RPC response")


def _call_arguments(params: dict[str, Any]) -> dict[str, Any]:
    arguments = params.get("arguments")
    return params if arguments is None else arguments


def create_proxy_app(
    runtime: GuardRuntime,
    *,
    oauth_server: OAuthServer | None = None,
    toolset: AgentToolset | None = None,
    get_public_mcp_url: Any = None,
    on_kill_switch_toggle: Any = None,
    pick_directory: Any = None,
) -> FastAPI:
    config = runtime.config
    if config.server.mode != "proxy":
        raise RuntimeError("create_proxy_app requires server.mode=proxy")
    effective_tunnel = "named" if config.server.mode == "proxy" and config.tunnel.mode != "none" else config.tunnel.mode
    if effective_tunnel != "none" and not config.oauth.enabled:
        raise RuntimeError("OAuth must be enabled when a tunnel is configured")
    if not _loopback_host(config.server.listen_host) and not config.oauth.enabled:
        raise RuntimeError("non-loopback listen host requires OAuth")

    oauth = oauth_server or OAuthServer(config, event_bus=runtime.event_bus, redactor=runtime.redactor)
    if toolset is None:
        windows_pack, browser_pack = create_tool_packs(config, runtime)
        tools = AgentToolset(config, runtime, windows_toolset=windows_pack, browser_toolset=browser_pack)
    else:
        tools = toolset
    runtime.oauth = oauth
    runtime.toolset = tools
    runtime.tool_count = len(tools.tool_schemas())
    runtime.instructions_provider = tools.instructions
    base_url, upstream_path = _upstream_base(config.server.upstream_url)
    tunnel = TunnelManager(config)
    runtime.tunnel = tunnel
    limiter = RateLimiter(
        config.server.rate_limit.per_minute,
        config.server.rate_limit.per_hour,
        config.server.rate_limit.per_day,
        clock=runtime.clock,
    )

    def _preflight(request: Request) -> Response | None:
        if not _allowed_host(config, request):
            return JSONResponse(status_code=403, content={"detail": "host is not allowed"})
        if not _validate_origin(config, request):
            return JSONResponse(status_code=403, content={"detail": "origin is not allowed"})
        return None

    async def _read_json(request: Request) -> Any:
        content_type = (request.headers.get("content-type") or "").lower()
        if "application/json" not in content_type:
            raise HTTPException(status_code=415, detail="Content-Type must be application/json")
        accept = (request.headers.get("accept") or "").lower()
        if "application/json" not in accept and "*/*" not in accept:
            raise HTTPException(status_code=406, detail="Accept must include application/json")
        length = request.headers.get("content-length")
        if length and str(length).isdigit() and int(length) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="request body too large")
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="request body too large")
            chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail={"code": -32700, "message": "Parse error"}) from exc

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        tunnel.start(oauth)
        bridge = None
        if config.server.desktop_approval:
            bridge = DesktopApprovalBridge(runtime, base_url=f"http://127.0.0.1:{config.server.listen_port}")
            bridge.start()
        app.state.client = httpx.AsyncClient(base_url=base_url, timeout=config.server.upstream_timeout_s)
        try:
            yield
        finally:
            if bridge is not None:
                bridge.stop()
            await app.state.client.aclose()
            tunnel.stop()
            runtime.jobs.shutdown()
            if tools.browser is not None:
                await tools.browser.close()

    app = FastAPI(title="WinMCP Guard Gateway", version=__version__, lifespan=lifespan)
    app.state.runtime = runtime
    app.state.oauth = oauth
    app.state.toolset = tools
    oauth.mount_routes(app)
    if config.server.console_enabled:
        mount_console_routes(
            app,
            runtime,
            render_ui_html=render_console_html,
            get_public_mcp_url=get_public_mcp_url,
            on_kill_switch_toggle=on_kill_switch_toggle,
            pick_directory=pick_directory,
        )
    else:
        mount_approval_routes(app, runtime)

    async def _upstream(request: Request) -> httpx.Response:
        client: httpx.AsyncClient = app.state.client
        return await client.request(
            request.method,
            upstream_path,
            content=await request.body(),
            headers=_request_headers(request),
            params=request.query_params,
        )

    def _forward_response(response: httpx.Response, headers: dict[str, str]) -> Response:
        return Response(
            content=response.content, media_type=response.headers.get("content-type", "application/octet-stream"),
            headers=headers, status_code=response.status_code,
        )

    def _forward_redacted(response: httpx.Response, headers: dict[str, str], req_id: Any) -> Response:
        media = _media_type(response)
        if media == "application/json":
            try:
                payload = response.json()
            except ValueError:
                return _forward_response(response, headers)
            return JSONResponse(_redact_json(payload, runtime.redactor, req_id), status_code=response.status_code, headers=headers)
        if media == _SSE_MEDIA_TYPE:
            content = "".join(_redact_sse_frame(frame, runtime.redactor, req_id) for frame in _SseFrames().feed(response.content))
            return Response(content, media_type=media, headers=headers, status_code=response.status_code)
        return _forward_response(response, headers)

    async def _upstream_json(request: Request, payload: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
        client: httpx.AsyncClient = app.state.client
        try:
            return await client.post(upstream_path, content=json.dumps(payload).encode("utf-8"), headers=headers, params=request.query_params)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="upstream unreachable") from exc

    async def _local_call(message: dict[str, Any], name: str, session: RuntimeSession) -> dict[str, Any]:
        session_id = session.session_id
        req_id = message.get("id")
        arguments = _call_arguments(message["params"])
        spec = tools.spec_for(name)
        if spec is None:
            return _rpc_error(req_id, -32601, f"tool not registered: {name}")
        gate = runtime.check_execution_gate(session_id, name, arguments)
        if gate is not None:
            runtime.event_bus.emit(kind="task", tool=name, outcome="pending", risk="low", summary=gate["code"], detail=str(gate.get("user_message") or "")[:200], session=session_id)
            return _rpc_result(req_id, _tool_text(json.dumps(gate, ensure_ascii=False), is_error=True))
        decision: PolicyDecision = runtime.policy.evaluate(
            name, arguments, spec, session_roots=runtime.allowed_roots(session_id)
        )
        if decision.effect == "deny":
            runtime.event_bus.emit(kind="decision", tool=name, outcome="denied", risk=decision.risk, summary=decision.reason, detail=decision.rule_id, session=session_id)
            return _rpc_result(req_id, _tool_text(json.dumps({"ok": False, "code": "DENIED", "error": decision.reason, "rule": decision.rule_id}, ensure_ascii=False), is_error=True))
        approved = False
        deadline = None
        if decision.effect == "ask":
            approved = runtime.approvals.consume_match(
                session_id=session_id,
                workspace=str(runtime.workspace),
                tool=name,
                arguments=arguments,
            )
            if not approved:
                ticket = runtime.approvals.request(
                    session_id=session_id,
                    workspace=str(runtime.workspace),
                    tool=name,
                    arguments=arguments,
                    risk=decision.risk,
                    reason=decision.reason,
                    preview=arguments,
                )
                runtime.event_bus.emit(kind="approval", tool=name, outcome="pending", risk=decision.risk, summary=decision.reason, detail=ticket.approval_id, session=session_id)
                deadline = command_wait_deadline(runtime, name)
                outcome = await wait_for_decision(
                    runtime, ticket.approval_id, config.agent.approval_wait_s,
                    **({"command_deadline": deadline} if deadline is not None else {}),
                )
                if outcome == "approved":
                    approved = True
                elif outcome in {"denied", "expired", "missing"}:
                    runtime.event_bus.emit(kind="approval", tool=name, outcome=outcome, risk=decision.risk, summary=decision.reason, detail=ticket.approval_id, session=session_id)
                    return _rpc_result(req_id, _tool_text(json.dumps({"ok": False, "code": "APPROVAL_DENIED", "approval_id": ticket.approval_id, "outcome": outcome}, ensure_ascii=False), is_error=True))
                else:
                    return _rpc_result(req_id, _tool_text(_approval_text(ticket), is_error=True))
        if runtime.is_killed:
            raise HTTPException(status_code=503, detail="guard is stopped")
        try:
            output: ToolOutput = await tools.call(
                session, name, arguments, approved=approved,
                **({"command_deadline": deadline} if deadline is not None else {}),
            )
            scrubbed, _report = runtime.redactor.scrub_json(output.data)
            compact = json.dumps(scrubbed, ensure_ascii=False, separators=(",", ":"))
            text = json.dumps(scrubbed, ensure_ascii=False, indent=2) if len(compact) <= 2400 else compact
            notes = [] if name == "console_say" else runtime.take_whispers(session)
            if notes and isinstance(scrubbed, dict):
                scrubbed = {**scrubbed, "_console_user_notes": notes}
                text = json.dumps(scrubbed, ensure_ascii=False, separators=(",", ":"))
            nudge = runtime.record_tool_activity(session, name)
            if nudge and isinstance(scrubbed, dict):
                scrubbed = {**scrubbed, "_live_console_nudge": nudge}
                text = json.dumps(scrubbed, ensure_ascii=False, separators=(",", ":"))
            limit = config.redactor.inline_spillover_chars
            spec = tools.spec_for(name)
            if len(text) > limit and spec is not None and not spec.spill_exempt:
                head = limit * 3 // 4
                tail = limit - head
                preview = text[:head] + "\n...<truncated>...\n" + text[-tail:]
                path = runtime.spill.write_text(name, text, ".json")
                scrubbed = {"ok": True, "truncated": True, "preview": preview, "_spillover": {"path": str(path)}}
                text = json.dumps(scrubbed, ensure_ascii=False)
            return _rpc_result(req_id, _tool_text(text, is_error=output.is_error, images=output.images))
        except Exception as exc:
            return _rpc_result(req_id, _tool_text(json.dumps({"ok": False, "code": "TOOL_ERROR", "error": f"{type(exc).__name__}: {exc}"}), is_error=True))

    async def _verify_upstream_auth(request: Request, headers: dict[str, str]) -> None:
        if not config.server.require_upstream_auth:
            return
        probe = {"jsonrpc": "2.0", "id": "__guard_auth_probe__", "method": "__guard/auth_check"}
        response = await _upstream_json(request, probe, headers)
        if response.status_code in {401, 403}:
            challenge = response.headers.get("www-authenticate")
            raise HTTPException(
                status_code=response.status_code, detail="upstream authentication required",
                headers={"www-authenticate": challenge} if challenge else None,
            )

    async def _authorize_upstream(message: dict[str, Any], name: str, session_id: str) -> dict[str, Any] | None:
        req_id = message.get("id")
        is_tool = message["method"] == "tools/call"
        params = message.get("params", {})
        arguments = _call_arguments(params) if is_tool else params
        readonly = is_tool and name in config.server.upstream_readonly_tools
        if readonly:
            roots = runtime.allowed_roots(session_id)
            for key in ("Path", "Paths"):
                raw = arguments.get(key)
                values = raw if isinstance(raw, list) else (raw,)
                for value in values:
                    if not isinstance(value, str) or not value.strip():
                        continue
                    decision = runtime.policy.check_path(value, action="read", session_roots=roots)
                    if decision.effect == "deny":
                        return _rpc_result(req_id, _tool_text(json.dumps({"ok": False, "code": "DENIED", "error": decision.reason}, ensure_ascii=False), is_error=True))
            return None
        if runtime.mode == "strict_readonly":
            return _rpc_result(req_id, _tool_text(json.dumps({"ok": False, "code": "DENIED", "error": "read-only mode blocks upstream tools"}, ensure_ascii=False), is_error=True))
        if runtime.mode == "turbo":
            return None
        # Resource and prompt approvals bind the target as well as any arguments.
        approval_args = {"arguments": arguments} if is_tool else {"params": params}
        if runtime.approvals.consume_match(
            session_id=session_id,
            workspace=str(runtime.workspace),
            tool=name,
            arguments=approval_args,
        ):
            return None
        ticket = runtime.approvals.request(
            session_id=session_id,
            workspace=str(runtime.workspace),
            tool=name,
            arguments=approval_args,
            risk="high",
            reason="upstream MCP request requires local approval",
            preview=arguments,
        )
        runtime.event_bus.emit(kind="approval", tool=name, outcome="pending", risk="high", summary=ticket.reason, detail=ticket.approval_id, session=session_id)
        outcome = await wait_for_decision(runtime, ticket.approval_id, config.agent.approval_wait_s)
        if outcome == "approved":
            return None
        if outcome in {"denied", "expired", "missing"}:
            runtime.event_bus.emit(kind="approval", tool=name, outcome=outcome, risk="high", summary=ticket.reason, detail=ticket.approval_id, session=session_id)
            return _rpc_result(req_id, _tool_text(json.dumps({"ok": False, "code": "APPROVAL_DENIED", "approval_id": ticket.approval_id, "outcome": outcome}, ensure_ascii=False), is_error=True))
        return _rpc_result(req_id, _tool_text(_approval_text(ticket), is_error=True))

    async def _dispatch(
        request: Request, message: dict[str, Any], method: str | None, headers: dict[str, str],
    ) -> dict[str, Any] | httpx.Response:
        if runtime.is_killed:
            raise HTTPException(status_code=503, detail="guard is stopped")
        if method in {"tools/call", "resources/read", "prompts/get"}:
            await _verify_upstream_auth(request, headers)
            name = message["params"]["name"] if method == "tools/call" else method
            session = runtime.get_session((headers.get("mcp-session-id") or "").strip() or None)
            if method == "tools/call" and tools.has_tool(name):
                return await _local_call(message, name, session)
            if session.paused:
                return _rpc_result(message.get("id"), _tool_text(json.dumps({"ok": False, "code": "USER_PAUSED_TASK", "error": "AI is paused"}, ensure_ascii=False), is_error=True))
            blocked = await _authorize_upstream(message, name, session.session_id)
            if blocked is not None:
                return blocked
            if runtime.is_killed:
                raise HTTPException(status_code=503, detail="guard is stopped")
            if session.closed:
                return _rpc_result(message.get("id"), _tool_text(json.dumps({"ok": False, "code": "DENIED", "error": "MCP session was closed"}), is_error=True))
        return await _upstream_json(request, message, headers)

    def _rpc_upstream_response(message: dict[str, Any], upstream: httpx.Response) -> dict[str, Any]:
        method, req_id = message["method"], message["id"]
        payload = None
        if upstream.status_code == 200:
            try:
                payload = _json_payload(upstream, req_id)
            except ValueError:
                pass
        elif upstream.status_code in {401, 403}:
            return _rpc_error(req_id, -32603, f"upstream returned HTTP {upstream.status_code}")

        if method == "tools/list":
            local = tools.tool_schemas()
            result = payload.get("result") if payload is not None else None
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                return _rpc_result(req_id, {"tools": local})
            local_names = {item["name"] for item in local}
            result["tools"] = local + [
                item for item in result["tools"]
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"] not in local_names
            ]
        elif method == "initialize":
            if payload is None:
                params = message.get("params")
                requested = params.get("protocolVersion") if isinstance(params, dict) else None
                negotiated = requested if isinstance(requested, str) and requested in SUPPORTED_MCP_VERSIONS else MCP_PROTOCOL_VERSION
                return _rpc_result(req_id, {"protocolVersion": negotiated, "serverInfo": {"name": "win-mcp-guard-gateway", "version": __version__}, "capabilities": {"tools": {}}})
            result = payload.get("result")
            if isinstance(result, dict) and "instructions" in result:
                result["instructions"] = runtime.instructions()

        if payload is not None:
            return payload
        if upstream.status_code != 200:
            return _rpc_error(req_id, -32603, f"upstream returned HTTP {upstream.status_code}")
        return _rpc_error(req_id, -32603, "upstream did not return a matching JSON-RPC response")

    async def _handle_message(
        request: Request, message: Any, upstream_headers: dict[str, str], out_headers: dict[str, str], *, batch: bool,
    ) -> dict[str, Any] | Response | None:
        req_id = message.get("id") if isinstance(message, dict) else None

        def invalid(code: int, reason: str) -> dict[str, Any] | Response:
            error = _rpc_error(req_id if _valid_id(req_id) else None, code, reason)
            return error if batch else JSONResponse(error, status_code=400)

        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not _valid_id(req_id):
            return invalid(-32600, "invalid request")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            if not _rpc_reply(message, req_id):
                return invalid(-32600, "invalid request")
            method = None
        expects_reply = method is not None and "id" in message
        if method is not None:
            params = message.get("params", {})
            if not isinstance(params, (dict, list)):
                return invalid(-32602, "params must be an object or array") if expects_reply else None
            if method == "tools/call":
                if not isinstance(params, dict) or not isinstance(params.get("name"), str) or not params["name"]:
                    return invalid(-32602, "tool name must be a non-empty string") if expects_reply else None
                if params.get("arguments") is not None and not isinstance(params["arguments"], dict):
                    return invalid(-32602, "tool arguments must be an object") if expects_reply else None
            elif method in {"resources/read", "prompts/get"} and not isinstance(params, dict):
                return invalid(-32602, "params must be an object") if expects_reply else None

        try:
            result = await _dispatch(request, message, method, upstream_headers)
        except HTTPException as exc:
            if not expects_reply:
                return Response(status_code=exc.status_code, headers=exc.headers)
            if not batch:
                raise
            out_headers.update((key, value) for key, value in (exc.headers or {}).items() if key in _BATCH_HEADERS)
            return _rpc_error(req_id, -32603, f"{exc.detail} (HTTP {exc.status_code})")
        if not isinstance(result, httpx.Response):
            return result if expects_reply else None

        headers = _response_headers(result)
        if batch:
            out_headers.update((key, value) for key, value in headers.items() if key in _BATCH_HEADERS)
            if method == "initialize" and result.is_success and (session_id := headers.get("mcp-session-id")):
                upstream_headers["mcp-session-id"] = session_id
        else:
            out_headers.update(headers)
        if not expects_reply:
            return None if result.is_success else Response(status_code=result.status_code, headers=headers)
        if not batch:
            preserve_sse = method not in {"initialize", "tools/list"} and _media_type(result) == _SSE_MEDIA_TYPE
            passthrough_error = method not in {"initialize", "tools/list", "tools/call"} and not result.is_success
            if result.status_code in {401, 403} or preserve_sse or passthrough_error:
                return _forward_redacted(result, headers, req_id)
        return _rpc_upstream_response(message, result)

    @app.post("/mcp")
    async def mcp_post(request: Request):
        preflight = _preflight(request)
        if preflight is not None:
            return preflight
        if runtime.is_killed:
            return JSONResponse(status_code=503, content={"detail": "guard is stopped"})
        if config.oauth.enabled:
            oauth.verify_request(request)
        retry = limiter.check(_auth_key(request))
        if retry:
            return JSONResponse(status_code=429, content={"detail": "rate limit exceeded"}, headers={"Retry-After": str(retry)})
        try:
            payload = await _read_json(request)
        except HTTPException as exc:
            if isinstance(exc.detail, dict):
                return JSONResponse(_rpc_error(None, exc.detail["code"], exc.detail["message"]), status_code=exc.status_code)
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        if payload == []:
            return JSONResponse(_rpc_error(None, -32600, "invalid request"), status_code=400)

        upstream_headers = _request_headers(request)
        upstream_headers["content-type"] = "application/json"
        out_headers: dict[str, str] = {}
        if isinstance(payload, list):
            responses = []
            notification_status = 202
            for message in payload:
                result = await _handle_message(request, message, upstream_headers, out_headers, batch=True)
                if isinstance(result, Response):
                    if notification_status == 202:
                        notification_status = result.status_code
                    out_headers.update((key, value) for key, value in result.headers.items() if key in _BATCH_HEADERS)
                elif result is not None:
                    responses.append(_redact_json(result, runtime.redactor, result["id"]))
            if not responses:
                return Response(status_code=notification_status, headers=out_headers)
            return JSONResponse(responses, headers=out_headers)
        result = await _handle_message(request, payload, upstream_headers, out_headers, batch=False)
        if isinstance(result, Response):
            return result
        if result is None:
            return Response(status_code=202, headers=out_headers)
        return JSONResponse(_redact_json(result, runtime.redactor, result["id"]), headers=out_headers)

    @app.get("/mcp")
    async def mcp_get(request: Request):
        preflight = _preflight(request)
        if preflight is not None:
            return preflight
        if runtime.is_killed:
            return JSONResponse(status_code=503, content={"detail": "guard is stopped"})
        if config.oauth.enabled:
            oauth.verify_request(request)
        client: httpx.AsyncClient = app.state.client
        request_handle = client.build_request(
            "GET",
            upstream_path,
            headers=_request_headers(request),
            params=request.query_params,
        )
        try:
            upstream = await client.send(request_handle, stream=True)
        except httpx.HTTPError as exc:
            return JSONResponse(status_code=502, content={"detail": f"upstream unreachable: {exc}"})
        headers = _response_headers(upstream)

        if _media_type(upstream) != _SSE_MEDIA_TYPE:
            try:
                content = await upstream.aread()
            finally:
                await upstream.aclose()
            return Response(content, status_code=upstream.status_code, headers=headers, media_type=upstream.headers.get("content-type"))

        async def body():
            loop = asyncio.get_running_loop()
            stopped = False
            reading: asyncio.Timeout | None = None

            def stop() -> None:
                nonlocal stopped
                if stopped:
                    return
                stopped = True
                if reading is not None:
                    reading.reschedule(loop.time())

            def on_event(event: GuardEvent) -> None:
                if event.kind == "kill_switch" and event.outcome == "denied":
                    loop.call_soon_threadsafe(stop)

            frames = _SseFrames()
            chunks = upstream.aiter_bytes()
            runtime.event_bus.subscribe(on_event)
            try:
                while not stopped and not runtime.is_killed:
                    try:
                        async with asyncio.timeout(None) as reading:
                            chunk = await anext(chunks, None)
                    except TimeoutError:
                        if stopped:
                            break
                        raise
                    finally:
                        reading = None
                    if chunk is None:
                        break
                    for frame in frames.feed(chunk):
                        output = _redact_sse_frame(frame, runtime.redactor)
                        if stopped or runtime.is_killed:
                            return
                        yield output
            finally:
                runtime.event_bus.unsubscribe(on_event)
                await upstream.aclose()

        return StreamingResponse(body(), status_code=upstream.status_code, headers=headers, media_type=_SSE_MEDIA_TYPE)

    @app.delete("/mcp")
    async def mcp_delete(request: Request):
        preflight = _preflight(request)
        if preflight is not None:
            return preflight
        if runtime.is_killed:
            return JSONResponse(status_code=503, content={"detail": "guard is stopped"})
        if config.oauth.enabled:
            oauth.verify_request(request)
        upstream = await _upstream(request)
        session_id = (request.headers.get("mcp-session-id") or "").strip()
        if upstream.is_success and session_id:
            runtime.delete_session(session_id)
        return _forward_response(upstream, _response_headers(upstream))

    @app.get("/healthz")
    async def healthz():
        return {
            "ok": not runtime.is_killed,
            "guard": "win-mcp-guard",
            "version": __version__,
            "server_mode": "proxy",
            "upstream": config.server.upstream_url,
            "policy_mode": runtime.mode,
            "kill_switch": runtime.is_killed,
            "tool_count": len(tools.tool_schemas()),
        }

    @app.get("/readyz")
    async def readyz():
        if runtime.is_killed:
            return JSONResponse(status_code=503, content={"ok": False, "kill_switch": True})
        return {"ok": True, "mode": runtime.mode, "upstream": config.server.upstream_url}

    @app.get("/", response_class=HTMLResponse)
    async def landing():
        return HTMLResponse(
            f"<!doctype html><html><head><meta charset='utf-8'><title>WinMCP Guard Gateway</title></head>"
            f"<body style='font-family:Segoe UI,sans-serif;padding:24px'><h1>WinMCP Guard Gateway v{__version__}</h1>"
            f"<p>Upstream: <code>{config.server.upstream_url}</code></p><p>MCP endpoint: <code>/mcp</code></p>"
            f"<p>Console: <a href='/ui'>/ui</a></p></body></html>"
        )

    return app
