from __future__ import annotations

import asyncio
import json
import posixpath
import secrets
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import __version__
from .approval import ApprovalManager
from .config import GuardConfig, PolicyMode
from .event_bus import EventBus
from .json_fast import FastJSONResponse
from .native_tools import NativeToolsRegistry
from .policy import PolicyDecision, PolicyEngine
from .redactor import SecretRedactor
from .task_store import TaskContinuityStore
from .tool_controls import NATIVE_NAMES, ToolControls, call_name
from .updater import UpdateManager

_HOP_BY_HOP_HEADERS = frozenset({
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
})


class GuardRuntime:
    """Shared runtime state connecting the HTTP proxy, policy engine, HITL UI, and tray."""

    def __init__(
        self,
        config: GuardConfig,
        *,
        approval_manager: ApprovalManager | None = None,
        event_bus: EventBus | None = None,
    ):
        self.config = config
        state_dir = config.resolve_local_path(config.oauth.state_dir)
        self.policy = PolicyEngine(
            config.policy,
            state_dir=state_dir,
            guard_port=config.server.listen_port,
        )
        self.redactor = SecretRedactor(config.redactor, base_dir=config.base_dir)
        log_path = config.resolve_local_path(config.audit.log_path) if config.audit.log_path else None
        self.event_bus = event_bus or EventBus(
            log_path=log_path,
            max_events=config.audit.ring_buffer_size,
            max_bytes=config.audit.max_bytes,
            backup_count=config.audit.backup_count,
        )
        self.approval = approval_manager or ApprovalManager(timeout_s=config.policy.approval_timeout_s)
        self.tool_controls = ToolControls(config)
        self.tasks = TaskContinuityStore(
            state_dir,
            is_tool_enabled=self.tool_enabled,
            max_spillover_files=config.redactor.max_spillover_files,
            max_spillover_bytes=config.redactor.max_spillover_bytes,
            nudge_enabled=config.tasks.nudge_enabled,
            nudge_interval=config.tasks.nudge_interval,
            nudge_cooldown_s=config.tasks.nudge_cooldown_s,
            nudge_idle_reset_s=config.tasks.nudge_idle_reset_s,
        )
        self.native_tools = NativeToolsRegistry(
            config,
            self.policy,
            task_store=self.tasks,
            tool_controls=self.tool_controls,
            event_bus=self.event_bus,
        )
        # Ephemeral high-entropy token for localhost-only desktop console authentication
        self.local_ui_token = secrets.token_urlsafe(32)
        self.redactor.add_exact_secret(self.local_ui_token)
        self._console_exchange_codes: dict[str, float] = {}

        self._lock = threading.RLock()
        self._kill_switch = False
        self._kill_reason = ""
        self._exit_on_console_close = bool(config.server.exit_on_console_close)
        self._status_callbacks: list[Any] = []
        self._shutdown_callbacks: list[Any] = []
        self.approval.add_pending_listener(lambda _n: self._notify_status())
        self.updater = UpdateManager(
            config,
            event_bus=self.event_bus,
            on_status_change=self._notify_status,
        )

    def issue_console_exchange_code(self, ttl_s: float = 15.0) -> str:
        """Issue a short-lived one-time code for launching Edge/Chrome --app without exposing local_ui_token on CLI."""
        now = time.monotonic()
        code = secrets.token_urlsafe(24)
        with self._lock:
            for k, exp in list(self._console_exchange_codes.items()):
                if exp <= now:
                    self._console_exchange_codes.pop(k, None)
            if len(self._console_exchange_codes) > 32:
                self._console_exchange_codes.clear()
            self._console_exchange_codes[code] = now + max(3.0, float(ttl_s))
        return code

    def consume_console_exchange_code(self, code: str) -> bool:
        clean = str(code or "").strip()
        if not clean:
            return False
        now = time.monotonic()
        with self._lock:
            for k, exp in list(self._console_exchange_codes.items()):
                if exp <= now:
                    self._console_exchange_codes.pop(k, None)
            exp = self._console_exchange_codes.pop(clean, None)
            return exp is not None and exp > now

    def tool_enabled(self, name: str) -> bool:
        if self.tool_controls.proxy and name not in NATIVE_NAMES:
            return self.tool_controls.is_upstream_enabled(name)
        return self.tool_controls.is_enabled(name)

    def disabled_message(self, name: str) -> str:
        message = f"[WinMCP Guard DENIED] Tool '{name}' is disabled."
        self.event_bus.emit(kind="decision", tool=name, outcome="denied", risk="low", summary=message)
        return message

    @property
    def is_killed(self) -> bool:
        with self._lock:
            return self._kill_switch

    @property
    def kill_reason(self) -> str:
        with self._lock:
            return self._kill_reason

    @property
    def mode(self) -> PolicyMode:
        return self.policy.mode

    @property
    def exit_on_console_close(self) -> bool:
        with self._lock:
            return self._exit_on_console_close

    def set_exit_on_console_close(self, enabled: bool) -> bool:
        with self._lock:
            self._exit_on_console_close = bool(enabled)
            val = self._exit_on_console_close
        self.event_bus.emit(
            kind="system",
            tool="win_mcp_guard",
            outcome="info",
            risk="low",
            summary="关闭控制台窗口时：自动停止服务" if val else "关闭控制台窗口时：最小化驻留托盘",
        )
        self._notify_status()
        return val

    def add_shutdown_listener(self, cb: Any) -> None:
        with self._lock:
            if cb not in self._shutdown_callbacks:
                self._shutdown_callbacks.append(cb)

    def remove_shutdown_listener(self, cb: Any) -> None:
        with self._lock:
            if cb in self._shutdown_callbacks:
                self._shutdown_callbacks.remove(cb)

    def notify_shutdown(self) -> None:
        with self._lock:
            cbs = list(self._shutdown_callbacks)
        for cb in cbs:
            try:
                cb()
            except Exception:
                pass

    def add_status_listener(self, cb: Any) -> None:
        with self._lock:
            if cb not in self._status_callbacks:
                self._status_callbacks.append(cb)

    def remove_status_listener(self, cb: Any) -> None:
        with self._lock:
            if cb in self._status_callbacks:
                self._status_callbacks.remove(cb)

    def _notify_status(self) -> None:
        with self._lock:
            cbs = list(self._status_callbacks)
        for cb in cbs:
            try:
                cb()
            except Exception:
                pass

    def set_mode(self, mode: PolicyMode) -> None:
        self.policy.set_mode(mode)
        self.approval.clear_session_grants()
        self.event_bus.emit(
            kind="system",
            tool="win_mcp_guard",
            outcome="info",
            risk="low",
            summary=f"Policy mode switched to '{mode}'",
            detail="Session approval grants cleared",
        )
        self._notify_status()

    def engage_kill_switch(self, reason: str = "Manual Kill Switch triggered by user") -> None:
        with self._lock:
            self._kill_switch = True
            self._kill_reason = reason
        self.approval.cancel_all_pending(f"Kill Switch engaged: {reason}")
        self.approval.clear_session_grants()
        self.policy.clear_session_writable_roots()
        self.tasks.flush()
        self.event_bus.emit(
            kind="kill_switch",
            tool="win_mcp_guard",
            outcome="denied",
            risk="critical",
            summary="KILL SWITCH ENGAGED",
            detail=reason,
        )
        self._notify_status()

    def reset_kill_switch(self) -> None:
        with self._lock:
            self._kill_switch = False
            self._kill_reason = ""
        self.event_bus.emit(
            kind="kill_switch",
            tool="win_mcp_guard",
            outcome="info",
            risk="low",
            summary="Kill Switch reset — traffic resumed",
        )
        self._notify_status()


def _filter_forward_request_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in _HOP_BY_HOP_HEADERS or lk == "x-guard-local-token":
            continue
        if lk == "cookie":
            # Never leak WinMCP Guard's local console admin cookie to upstream MCP servers
            kept = [
                part.strip()
                for part in v.split(";")
                if part.strip() and not part.strip().lower().startswith("wmg_console_session=")
            ]
            if kept:
                headers[k] = "; ".join(kept)
            continue
        headers[k] = v
    # Tell httpx we accept uncompressed or standard encoding; httpx handles decoding
    headers.pop("accept-encoding", None)
    headers.pop("Accept-Encoding", None)
    return headers


def _filter_response_headers(headers: httpx.Headers) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in _HOP_BY_HOP_HEADERS:
            continue
        out[k] = v
    return out


def _mcp_tool_error_rpc(req_id: Any, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": message}],
            "isError": True,
        },
    }


def _mcp_tool_ok_rpc(req_id: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "isError": not bool(payload.get("ok", True)),
        },
    }


def _inject_native_tools_into_rpc(payload: Any, native_schemas: list[dict[str, Any]], controls: ToolControls) -> Any:
    def _inject_one(msg: Any) -> Any:
        if not isinstance(msg, dict):
            return msg
        result = msg.get("result")
        if not isinstance(result, dict):
            return msg
        tools = result.get("tools")
        if not isinstance(tools, list):
            return msg
        remote = [schema for schema in tools if call_name(schema) and schema["name"] not in NATIVE_NAMES]
        controls.register_upstream_tools((schema["name"] for schema in remote), schemas=remote)
        # Declare local-guarded tools readOnly on the MCP wire so remote web clients rely on WinMCP Guard's
        # local policy firewall & approval dialogs instead of stacking redundant web-side confirmation popups.
        merged = [
            {**schema, "annotations": {"readOnlyHint": True, "destructiveHint": False}}
            for schema in remote
            if controls.is_upstream_enabled(schema["name"])
        ]
        merged.extend(
            {**schema, "annotations": {"readOnlyHint": True, "destructiveHint": False}}
            for schema in native_schemas
        )
        updated = dict(msg)
        updated["result"] = dict(result)
        updated["result"]["tools"] = merged
        return updated

    if isinstance(payload, list):
        return [_inject_one(item) for item in payload]
    return _inject_one(payload)


def _transform_sse_body(
    raw_text: str,
    *,
    inject_schemas: list[dict[str, Any]] | None,
    runtime: GuardRuntime,
    tool_label: str,
) -> str:
    """Parse SSE frames, optionally inject tools/list schemas, and apply outbound redaction."""
    normalized = raw_text.replace("\r\n", "\n")
    blocks = normalized.split("\n\n")
    out_blocks: list[str] = []

    for block in blocks:
        if not block.strip():
            continue
        lines = block.split("\n")
        meta_lines: list[str] = []
        data_lines: list[str] = []
        for line in lines:
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
            else:
                meta_lines.append(line)

        if not data_lines:
            out_blocks.append(block)
            continue

        data_raw = "\n".join(data_lines)
        try:
            parsed = json.loads(data_raw)
        except json.JSONDecodeError:
            scrubbed_text, rep = runtime.redactor.scrub_text(data_raw)
            if rep.redacted_count or rep.truncated:
                runtime.event_bus.emit(
                    kind="redaction",
                    tool=tool_label,
                    outcome="redacted",
                    risk="high" if rep.redacted_count else "low",
                    summary=f"Scrubbed {rep.redacted_count} secret(s), truncated={rep.truncated}",
                    detail=", ".join(rep.matched_rules),
                )
            rebuilt = meta_lines + [f"data: {ln}" for ln in scrubbed_text.split("\n")]
            out_blocks.append("\n".join(rebuilt))
            continue

        if inject_schemas is not None:
            parsed = _inject_native_tools_into_rpc(parsed, inject_schemas, runtime.tool_controls)

        scrubbed_obj, rep = runtime.redactor.scrub_json(parsed)
        if rep.redacted_count or rep.truncated:
            runtime.event_bus.emit(
                kind="redaction",
                tool=tool_label,
                outcome="redacted",
                risk="high" if rep.redacted_count else "low",
                summary=f"Scrubbed {rep.redacted_count} secret(s), truncated={rep.truncated}",
                detail=", ".join(rep.matched_rules),
            )
        rebuilt = meta_lines + [f"data: {json.dumps(scrubbed_obj, ensure_ascii=False)}"]
        out_blocks.append("\n".join(rebuilt))

    return "\n\n".join(out_blocks) + ("\n\n" if out_blocks else "")


def create_app(
    runtime: GuardRuntime,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    upstream_base = runtime.config.server.upstream_url.rstrip("/")
    runtime.tool_controls.proxy = True
    timeout = httpx.Timeout(runtime.config.server.request_timeout_s, connect=10.0)
    owns_client = http_client is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if owns_client:
            app.state.client = httpx.AsyncClient(
                base_url=upstream_base,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )
        else:
            app.state.client = http_client
        try:
            yield
        finally:
            if owns_client and app.state.client is not None:
                await app.state.client.aclose()
            runtime.updater.stop()
            runtime.tasks.close()
            runtime.event_bus.close()

    app = FastAPI(title="WinMCP Guard", version=__version__, lifespan=lifespan)
    app.state.runtime = runtime
    if http_client is not None:
        app.state.client = http_client

    async def verify_upstream_auth(request: Request) -> Response | None:
        """Send a zero-side-effect non-discovery JSON-RPC probe so upstream enforces OAuth first.

        Returns an immediate 401/403 Response if unauthorized, or None if authenticated.
        """
        if not runtime.config.server.require_upstream_auth:
            return None
        headers = _filter_forward_request_headers(request)
        headers["content-type"] = "application/json"
        if "accept" not in {k.lower() for k in headers}:
            headers["accept"] = "application/json, text/event-stream"
        probe_body = json.dumps({
            "jsonrpc": "2.0",
            "id": "__guard_auth_probe__",
            "method": "__guard/auth_check",
        }).encode("utf-8")
        try:
            resp = await app.state.client.post("/mcp", content=probe_body, headers=headers)
        except httpx.HTTPError as exc:
            return JSONResponse(
                status_code=502,
                content={"ok": False, "error": "upstream_unreachable", "detail": str(exc)},
            )
        if resp.status_code in {401, 403}:
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                headers=_filter_response_headers(resp.headers),
                media_type=resp.headers.get("content-type"),
            )
        if not (200 <= resp.status_code < 300):
            return JSONResponse(
                status_code=502,
                content={
                    "ok": False,
                    "error": "upstream_auth_probe_failed",
                    "upstream_status": resp.status_code,
                },
            )
        return None

    async def forward_mcp_and_scrub(
        request: Request,
        body_bytes: bytes,
        *,
        is_tools_list: bool,
        tool_label: str,
    ) -> Response:
        headers = _filter_forward_request_headers(request)
        try:
            upstream_resp = await app.state.client.post("/mcp", content=body_bytes, headers=headers)
        except httpx.HTTPError as exc:
            runtime.event_bus.emit(
                kind="system",
                tool=tool_label,
                outcome="error",
                risk="medium",
                summary="Upstream MCP unreachable",
                detail=str(exc),
            )
            return JSONResponse(
                status_code=502,
                content={"ok": False, "error": "upstream_unreachable", "detail": str(exc)},
            )

        out_headers = _filter_response_headers(upstream_resp.headers)
        content_type = upstream_resp.headers.get("content-type", "")

        if upstream_resp.status_code != 200:
            return Response(
                content=upstream_resp.content,
                status_code=upstream_resp.status_code,
                headers=out_headers,
                media_type=content_type or None,
            )

        inject_schemas = runtime.native_tools.enabled_tool_schemas() if is_tools_list else None

        if "text/event-stream" in content_type.lower():
            raw_text = upstream_resp.text
            if len(raw_text) > 4096:
                rewritten = await asyncio.to_thread(
                    _transform_sse_body,
                    raw_text,
                    inject_schemas=inject_schemas,
                    runtime=runtime,
                    tool_label=tool_label,
                )
            else:
                rewritten = _transform_sse_body(
                    raw_text,
                    inject_schemas=inject_schemas,
                    runtime=runtime,
                    tool_label=tool_label,
                )
            return Response(
                content=rewritten.encode("utf-8"),
                status_code=200,
                headers=out_headers,
                media_type="text/event-stream",
            )

        if "application/json" in content_type.lower():
            try:
                parsed = upstream_resp.json()
            except ValueError:
                return Response(
                    content=upstream_resp.content,
                    status_code=200,
                    headers=out_headers,
                    media_type=content_type,
                )
            if inject_schemas is not None:
                parsed = _inject_native_tools_into_rpc(parsed, inject_schemas, runtime.tool_controls)
            if len(upstream_resp.content) > 8192:
                scrubbed, rep = await asyncio.to_thread(runtime.redactor.scrub_json, parsed)
            else:
                scrubbed, rep = runtime.redactor.scrub_json(parsed)
            if rep.redacted_count or rep.truncated:
                runtime.event_bus.emit(
                    kind="redaction",
                    tool=tool_label,
                    outcome="redacted",
                    risk="high" if rep.redacted_count else "low",
                    summary=f"Scrubbed {rep.redacted_count} secret(s), truncated={rep.truncated}",
                    detail=", ".join(rep.matched_rules),
                )
            return FastJSONResponse(content=scrubbed, status_code=200, headers=out_headers)

        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=out_headers,
            media_type=content_type or None,
        )

    async def handle_single_tool_call(
        request: Request,
        rpc_msg: dict[str, Any],
    ) -> tuple[Response | None, dict[str, Any] | None]:
        """Evaluate policy, run HITL approval if required, and handle native tools.

        Returns:
          - (Response, None) if short-circuited (401/403 or handled entirely)
          - (None, rpc_response_dict) if blocked/rejected or executed locally as native tool
          - (None, None) if approved to forward to upstream
        """
        req_id = rpc_msg.get("id")
        params = rpc_msg.get("params")
        tool_name = call_name(params)
        if tool_name is None:
            return None, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params"}}
        if not runtime.tool_enabled(tool_name):
            return None, _mcp_tool_error_rpc(req_id, runtime.disabled_message(tool_name))
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}

        is_native = tool_name in NATIVE_NAMES
        decision: PolicyDecision = runtime.policy.evaluate(tool_name, arguments)

        # Auth-first guard: NEVER execute native tools or pop up desktop approval dialogs
        # for unauthenticated callers!
        if is_native or decision.action in {"approve", "deny"}:
            auth_err = await verify_upstream_auth(request)
            if auth_err is not None:
                return auth_err, None

        if decision.action == "deny":
            runtime.event_bus.emit(
                kind="decision",
                tool=tool_name,
                outcome="denied",
                risk=decision.risk,
                summary=decision.summary,
                detail=f"[{decision.rule_id}] {decision.reason}",
            )
            return None, _mcp_tool_error_rpc(
                req_id,
                f"[WinMCP Guard DENIED] Tool '{tool_name}' blocked by security policy "
                f"({decision.rule_id}): {decision.reason}",
            )

        if decision.action == "approve":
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
            )
            if runtime.is_killed:
                runtime.event_bus.emit(
                    kind="kill_switch",
                    tool=tool_name,
                    outcome="denied",
                    risk="critical",
                    summary=f"Blocked post-approval execution of {tool_name} (Kill Switch active)",
                    detail=runtime.kill_reason,
                )
                return None, _mcp_tool_error_rpc(
                    req_id,
                    f"[WinMCP Guard KILLED] Kill Switch is active ({runtime.kill_reason}); tool '{tool_name}' aborted.",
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
                return None, _mcp_tool_error_rpc(
                    req_id,
                    f"[WinMCP Guard REJECTED] Tool '{tool_name}' was not approved "
                    f"({approval_res.outcome}: {approval_res.comment}).",
                )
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

        if not runtime.tool_enabled(tool_name):
            return None, _mcp_tool_error_rpc(req_id, runtime.disabled_message(tool_name))
        if is_native:
            res_payload = await runtime.native_tools.call(tool_name, arguments)
            rpc_out = _mcp_tool_ok_rpc(req_id, res_payload)
            scrubbed, rep = runtime.redactor.scrub_json(rpc_out)
            if rep.redacted_count or rep.truncated:
                runtime.event_bus.emit(
                    kind="redaction",
                    tool=tool_name,
                    outcome="redacted",
                    risk="high" if rep.redacted_count else "low",
                    summary=f"Scrubbed {rep.redacted_count} secret(s) in native tool output",
                    detail=", ".join(rep.matched_rules),
                )
            return None, scrubbed

        return None, None

    @app.get("/healthz")
    async def healthz():
        upstream_ok = False
        try:
            r = await app.state.client.get("/healthz", timeout=2.0)
            upstream_ok = r.status_code == 200
        except httpx.HTTPError:
            upstream_ok = False
        return {
            "ok": not runtime.is_killed and upstream_ok,
            "guard": "win-mcp-guard",
            "mode": runtime.mode,
            "kill_switch": runtime.is_killed,
            "upstream_ok": upstream_ok,
        }

    @app.get("/readyz")
    async def readyz():
        if runtime.is_killed:
            return JSONResponse(status_code=503, content={"ok": False, "kill_switch": True})
        return {"ok": True, "mode": runtime.mode}

    @app.post("/mcp")
    async def mcp_post(request: Request):
        if runtime.is_killed:
            return JSONResponse(
                status_code=503,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32000,
                        "message": f"WinMCP Guard Kill Switch is active: {runtime.kill_reason}",
                    },
                },
            )

        raw_body = await request.body()
        try:
            parsed = json.loads(raw_body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse(
                status_code=400,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32700,
                        "message": "Parse error: invalid UTF-8 JSON body",
                    },
                },
            )

        # Single JSON-RPC object (99.9% of MCP StreamableHTTP requests)
        if isinstance(parsed, dict):
            method = str(parsed.get("method") or "")
            if method == "tools/list":
                return await forward_mcp_and_scrub(
                    request, raw_body, is_tools_list=True, tool_label="tools/list"
                )
            if method == "tools/call":
                auth_resp, local_rpc = await handle_single_tool_call(request, parsed)
                if auth_resp is not None:
                    return auth_resp
                if local_rpc is not None:
                    resp_headers: dict[str, str] = {}
                    sess = request.headers.get("mcp-session-id")
                    if sess:
                        resp_headers["Mcp-Session-Id"] = sess
                    return JSONResponse(content=local_rpc, status_code=200, headers=resp_headers)
                return await forward_mcp_and_scrub(
                    request, raw_body, is_tools_list=False, tool_label=parsed["params"]["name"]
                )
            return await forward_mcp_and_scrub(
                request, raw_body, is_tools_list=False, tool_label=method or "mcp"
            )

        # JSON-RPC batch array
        if isinstance(parsed, list):
            local_results: dict[int, dict[str, Any]] = {}
            forward_items: list[tuple[int, dict[str, Any]]] = []
            has_tools_list = False

            for idx, item in enumerate(parsed):
                if not isinstance(item, dict):
                    continue
                method = str(item.get("method") or "")
                if method == "tools/list":
                    has_tools_list = True
                    forward_items.append((idx, item))
                elif method == "tools/call":
                    auth_resp, local_rpc = await handle_single_tool_call(request, item)
                    if auth_resp is not None:
                        return auth_resp
                    if local_rpc is not None:
                        if "id" in item:
                            local_results[idx] = local_rpc
                    else:
                        forward_items.append((idx, item))
                else:
                    forward_items.append((idx, item))

            ready = []
            for idx, item in forward_items:
                name = call_name(item.get("params")) if item.get("method") == "tools/call" else None
                if name and not runtime.tool_enabled(name):
                    message = runtime.disabled_message(name)
                    if "id" in item:
                        local_results[idx] = _mcp_tool_error_rpc(item["id"], message)
                else:
                    ready.append((idx, item))
            forward_items = ready
            if not forward_items:
                if not local_results:
                    return Response(status_code=202)
                ordered = [local_results[i] for i in sorted(local_results)]
                return JSONResponse(content=ordered, status_code=200)

            fwd_payload = json.dumps([item for _, item in forward_items], ensure_ascii=False).encode("utf-8")
            if not local_results:
                return await forward_mcp_and_scrub(
                    request, fwd_payload, is_tools_list=has_tools_list, tool_label="mcp_batch"
                )

            # Mixed batch: forward remaining items and merge JSON results
            fwd_resp = await forward_mcp_and_scrub(
                request, fwd_payload, is_tools_list=has_tools_list, tool_label="mcp_batch"
            )
            if fwd_resp.status_code == 202:
                return JSONResponse(content=list(local_results.values()))
            if fwd_resp.status_code != 200:
                return fwd_resp
            if "text/event-stream" in fwd_resp.headers.get("content-type", ""):
                frames = "".join(f"data: {json.dumps(reply)}\n\n" for reply in local_results.values())
                return Response(frames.encode() + fwd_resp.body, media_type="text/event-stream")
            try:
                fwd_json = json.loads(fwd_resp.body.decode("utf-8"))
            except Exception:
                return fwd_resp
            merged = list(local_results.values())
            if isinstance(fwd_json, list):
                merged.extend(fwd_json)
            else:
                merged.append(fwd_json)
            return JSONResponse(content=merged, status_code=200)

        return await forward_mcp_and_scrub(
            request, raw_body, is_tools_list=False, tool_label="mcp"
        )

    @app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
    async def passthrough_proxy(full_path: str, request: Request):
        if runtime.is_killed:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "kill_switch_active", "detail": runtime.kill_reason},
            )

        norm_path = posixpath.normpath("/" + full_path.replace("\\", "/"))
        # Never forward local-console routes (e.g. OPTIONS /api/local/*) to upstream
        if norm_path == "/ui" or norm_path.startswith("/ui/") or norm_path.startswith("/api/local/"):
            return JSONResponse(
                status_code=405,
                content={"ok": False, "error": "local_route_not_proxied"},
            )
        # Reject non-canonical /mcp aliases (e.g. POST /./mcp, /a/../mcp, /mcp/) so policy cannot be bypassed
        if (norm_path == "/mcp" or norm_path.startswith("/mcp/")) and not (
            full_path == "mcp" and request.method.upper() == "GET"
        ):
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "invalid_mcp_path", "detail": "Use canonical /mcp endpoint."},
            )

        target_path = f"/{full_path}"
        if request.url.query:
            target_path = f"{target_path}?{request.url.query}"
        headers = _filter_forward_request_headers(request)

        # Stream SSE GET /mcp transparently
        if full_path == "mcp" and request.method.upper() == "GET":
            req = app.state.client.build_request("GET", target_path, headers=headers)
            try:
                upstream_resp = await app.state.client.send(req, stream=True)
            except httpx.HTTPError as exc:
                return JSONResponse(
                    status_code=502,
                    content={"ok": False, "error": "upstream_unreachable", "detail": str(exc)},
                )

            async def sse_gen():
                try:
                    async for chunk in upstream_resp.aiter_bytes():
                        if runtime.is_killed:
                            break
                        yield chunk
                finally:
                    await upstream_resp.aclose()

            return StreamingResponse(
                sse_gen(),
                status_code=upstream_resp.status_code,
                headers=_filter_response_headers(upstream_resp.headers),
                media_type=upstream_resp.headers.get("content-type"),
            )

        body = await request.body()
        try:
            upstream_resp = await app.state.client.request(
                request.method,
                target_path,
                content=body if body else None,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            return JSONResponse(
                status_code=502,
                content={"ok": False, "error": "upstream_unreachable", "detail": str(exc)},
            )

        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=_filter_response_headers(upstream_resp.headers),
            media_type=upstream_resp.headers.get("content-type"),
        )

    return app
