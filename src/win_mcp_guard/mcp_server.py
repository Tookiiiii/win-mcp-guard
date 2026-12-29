from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
import json
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse

from . import __version__
from .console_api import mount_console_routes
from .console_ui import render_console_html
from .json_fast import (
    FastJSONResponse,
    dumps_bytes as _dumps_json_bytes,
    dumps_str as _dumps_json_str,
    loads as _loads_json,
)
from .oauth import OAuthServer, _is_loopback_origin_or_host
from .policy import (
    BROWSER_INTERACT_TOOLS,
    BROWSER_SCRIPT_TOOLS,
    DELETE_PATH_TOOLS,
    DYNAMIC_MCP_ADMIN_TOOLS,
    DYNAMIC_MCP_CALL_TOOLS,
    GUI_MUTATION_TOOLS,
    PATCH_TOOLS,
    PYTHON_CODE_TOOLS,
    SHELL_COMMAND_TOOLS,
    SHELL_INPUT_TOOLS,
    SHELL_STOP_TOOLS,
    WRITE_PATH_TOOLS,
    PolicyDecision,
)
from .proxy import GuardRuntime, create_app as create_proxy_app
from .tool_controls import call_name
from .tool_types import CURRENT_SESSION_ID, CURRENT_SESSION_WORKSPACE
from .tokens import estimate_tokens
from .tools_builtin import BuiltinToolset, ToolOutput

SUPPORTED_MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_SESSION_IDLE_TTL_S = 1800.0
_MAX_SESSIONS = 1024
_SSE_KEEPALIVE_INTERVAL_S = 12.0


class _NonSseGZipMiddleware:
    """Compress compressible non-SSE HTTP responses when client advertises Accept-Encoding: gzip.

    Strictly bypasses `text/event-stream`, `HEAD`, binary, and already-encoded responses
    so SSE keepalive heartbeats and live console streams are NEVER buffered.
    """

    _COMPRESSIBLE_PREFIXES = (
        "application/json",
        "application/manifest+json",
        "text/html",
        "text/plain",
        "text/css",
        "application/javascript",
        "text/javascript",
    )

    def __init__(self, app: Any, *, min_bytes: int = 1024, compresslevel: int = 6):
        self.app = app
        self.min_bytes = max(128, int(min_bytes))
        self.compresslevel = max(1, min(int(compresslevel), 9))

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") == "HEAD":
            await self.app(scope, receive, send)
            return

        ae_val = ""
        for k, v in scope.get("headers") or ():
            if k.lower() == b"accept-encoding":
                ae_val = v.decode("latin-1", errors="ignore").lower()
                break
        if "gzip" not in ae_val or "gzip;q=0" in ae_val.replace(" ", ""):
            await self.app(scope, receive, send)
            return

        start_message: dict[str, Any] | None = None
        passthrough = False
        body_chunks: list[bytes] = []

        async def _send(message: dict[str, Any]) -> None:
            nonlocal start_message, passthrough
            mtype = message.get("type")
            if mtype == "http.response.start":
                status = int(message.get("status", 200))
                headers = list(message.get("headers") or [])
                ctype = ""
                has_encoding = False
                for hk, hv in headers:
                    lk = hk.lower()
                    if lk == b"content-type":
                        ctype = hv.decode("latin-1", errors="ignore").split(";", 1)[0].strip().lower()
                    elif lk == b"content-encoding":
                        has_encoding = True

                if (
                    has_encoding
                    or status < 200
                    or status in (204, 304)
                    or ctype == "text/event-stream"
                    or not ctype.startswith(self._COMPRESSIBLE_PREFIXES)
                ):
                    passthrough = True
                    await send(message)
                    return

                start_message = {"type": "http.response.start", "status": status, "headers": headers}
                return

            if mtype == "http.response.body":
                if passthrough or start_message is None:
                    await send(message)
                    return
                chunk = message.get("body") or b""
                if chunk:
                    body_chunks.append(chunk)
                if message.get("more_body", False):
                    return

                raw = b"".join(body_chunks)
                body_chunks.clear()
                headers = list(start_message["headers"])
                if len(raw) >= self.min_bytes:
                    if len(raw) > 100_000:
                        compressed = await asyncio.to_thread(gzip.compress, raw, self.compresslevel)
                    else:
                        compressed = gzip.compress(raw, compresslevel=self.compresslevel)
                    new_headers: list[tuple[bytes, bytes]] = []
                    has_vary = False
                    for hk, hv in headers:
                        lk = hk.lower()
                        if lk == b"content-length":
                            continue
                        if lk == b"vary":
                            has_vary = True
                            hv_str = hv.decode("latin-1", errors="ignore")
                            if "accept-encoding" not in hv_str.lower():
                                hv = (hv_str + ", Accept-Encoding").encode("latin-1")
                        new_headers.append((hk, hv))
                    new_headers.append((b"content-encoding", b"gzip"))
                    new_headers.append((b"content-length", str(len(compressed)).encode("ascii")))
                    if not has_vary:
                        new_headers.append((b"vary", b"Accept-Encoding"))
                    start_message["headers"] = new_headers
                    await send(start_message)
                    await send({"type": "http.response.body", "body": compressed, "more_body": False})
                else:
                    await send(start_message)
                    await send({"type": "http.response.body", "body": raw, "more_body": False})
                return

            await send(message)

        await self.app(scope, receive, _send)


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _mcp_tool_text_error(req_id: Any, message: str) -> dict[str, Any]:
    return _rpc_result(
        req_id,
        {"content": [{"type": "text", "text": message}], "isError": True},
    )


_LARGE_TEXT_FIELDS = ("content", "stdout", "stderr", "output", "text", "tree", "diff")


def _detect_source_truncated(data: Any) -> bool:
    if isinstance(data, dict):
        if data.get("truncated") is True or data.get("output_truncated") is True:
            return True
        files = data.get("files")
        if isinstance(files, list):
            return any(isinstance(item, dict) and item.get("truncated") is True for item in files)
    return False


def _format_spillover_document(data: Any, fallback_text: str) -> str:
    """Format full scrubbed output with real line breaks so file_read/file_grep can inspect it cleanly."""
    if isinstance(data, dict):
        large_sections: list[tuple[str, str]] = []
        meta: dict[str, Any] = {}
        for key, val in data.items():
            if key in _LARGE_TEXT_FIELDS and isinstance(val, str) and (len(val) >= 512 or "\n" in val):
                large_sections.append((key, val))
            else:
                meta[key] = val
        if large_sections:
            parts: list[str] = []
            if meta:
                parts.append(json.dumps(meta, ensure_ascii=False, indent=2))
            for key, val in large_sections:
                parts.append(f"=== {key} ({len(val)} chars) ===\n{val}")
            return "\n\n".join(parts)
        try:
            return json.dumps(data, ensure_ascii=False, indent=2)
        except Exception:
            return fallback_text
    if isinstance(data, list):
        try:
            return json.dumps(data, ensure_ascii=False, indent=2)
        except Exception:
            return fallback_text
    return fallback_text


def _pick_spillover_strategy(tool_name: str, data: Any) -> str:
    if tool_name in {"run_shell", "run_python", "job_tail"}:
        return "tail_errors"
    if tool_name in {"file_grep", "everything_search"}:
        return "grouped"
    if tool_name == "file_read":
        return "head_tail"
    if isinstance(data, list) and len(data) > 5:
        return "schema"
    if isinstance(data, dict):
        for val in data.values():
            if isinstance(val, list) and len(val) > 10:
                return "schema"
    return "head_tail"


_PATH_CACHE_INVALIDATING_TOOLS = frozenset({
    "run_shell",
    "run_python",
    "file_write",
    "file_edit",
    "file_patch",
    "file_delete",
})


def _required_oauth_scope(tool_name: str) -> str:
    if tool_name in WRITE_PATH_TOOLS or tool_name in DELETE_PATH_TOOLS or tool_name in PATCH_TOOLS:
        return "mcp:write"
    if (
        tool_name in SHELL_COMMAND_TOOLS
        or tool_name in SHELL_INPUT_TOOLS
        or tool_name in SHELL_STOP_TOOLS
        or tool_name in PYTHON_CODE_TOOLS
        or tool_name in DYNAMIC_MCP_ADMIN_TOOLS
        or tool_name in DYNAMIC_MCP_CALL_TOOLS
    ):
        return "mcp:execute"
    if tool_name in GUI_MUTATION_TOOLS:
        return "mcp:gui"
    if tool_name in BROWSER_INTERACT_TOOLS or tool_name in BROWSER_SCRIPT_TOOLS:
        return "mcp:browser"
    return "mcp:read"


def _claims_allow_tool(claims: dict[str, Any] | None, tool_name: str) -> bool:
    if not claims:
        return True
    raw_scope = str(claims.get("scope") or "").strip()
    if not raw_scope:
        return True
    scopes = set(raw_scope.split())
    needed = _required_oauth_scope(tool_name)
    return needed in scopes


def _format_tool_output(
    req_id: Any,
    output: ToolOutput,
    *,
    runtime: GuardRuntime,
    tool_name: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    # 1. Scrub secrets WITHOUT truncating yet, so full scrubbed content can be spilled to disk intact
    scrubbed_data, rep = runtime.redactor.scrub_json(output.data, truncate=False)
    if rep.redacted_count:
        runtime.event_bus.emit(
            kind="redaction",
            tool=tool_name,
            outcome="redacted",
            risk="high",
            summary=f"Scrubbed {rep.redacted_count} secret(s)",
            detail=", ".join(rep.matched_rules),
        )

    # Compute raw serialized size BEFORE injecting live console notes so spillover preview
    # can NEVER drop or swallow delivered steering messages!
    raw_text_body = _dumps_json_str(scrubbed_data)

    # 2. Spill FULL untruncated (but secret-scrubbed) oversized output to disk BEFORE creating compact preview
    inline_limit = runtime.config.redactor.inline_spillover_chars
    inline_token_limit = runtime.config.redactor.inline_spillover_tokens
    spilled = False
    text_body = raw_text_body
    should_spill = (
        tool_name not in {"task_context", "task_begin", "task_report", "console_say"}
        and (
            (inline_limit > 0 and len(raw_text_body) > inline_limit)
            or (inline_token_limit > 0 and estimate_tokens(raw_text_body) > inline_token_limit)
        )
    )
    if should_spill:
        spill_doc = _format_spillover_document(scrubbed_data, raw_text_body)
        strategy = _pick_spillover_strategy(tool_name, scrubbed_data)
        spilled_preview, spill_path = runtime.tasks.spill_oversized_text(
            spill_doc,
            tool_name=tool_name,
            inline_max_chars=inline_limit,
            inline_max_tokens=inline_token_limit,
            source_truncated=_detect_source_truncated(scrubbed_data),
            strategy=strategy,
            raw_data=scrubbed_data,
            session_id=session_id,
        )
        if spill_path is not None:
            text_body = spilled_preview
            spilled = True
            runtime.event_bus.emit(
                kind="system",
                tool=tool_name,
                outcome="info",
                risk="low",
                summary=f"上下文瘦身：完整结果已落盘并生成精炼预览 ({spill_path.name})",
                detail=f"total_chars={len(spill_doc)}, strategy={strategy}",
            )

    # 3. Collect live whisper steering notes / reply reminders / silent-nudge AFTER spillover
    #    so they are ALWAYS guaranteed to appear in the returned response!
    pending_notes = runtime.tasks.pop_pending_user_notes(via_tool=tool_name, session_id=session_id)
    if pending_notes:
        runtime.event_bus.emit(
            kind="task",
            tool=tool_name,
            outcome="info",
            risk="low",
            summary=f"已将 {len(pending_notes)} 条控制台实时纠偏指令送达 Gemini",
            detail=pending_notes[-1]["message"][:160],
        )

    unreplied_chat = (
        runtime.tasks.peek_unreplied_reply_notes(session_id=session_id)
        if runtime.tool_enabled("console_say")
        else []
    )
    need_reply_block = bool(unreplied_chat and tool_name not in {"console_say", "task_report"})
    nudge = runtime.tasks.should_nudge_reporting(tool_name, session_id=session_id)

    if spilled:
        prefix_blocks: list[str] = []
        if pending_notes:
            prefix_blocks.append(
                "[WinMCP Guard LIVE STEERING NOTES — PRIORITIZE IMMEDIATELY]\n"
                + _dumps_json_str(pending_notes)
            )
        if need_reply_block:
            prefix_blocks.append(
                "[WinMCP Guard REPLY NEEDED NEXT] Call `console_say` next to answer:\n"
                + _dumps_json_str(unreplied_chat)
            )
        if prefix_blocks:
            text_body = "\n\n".join(prefix_blocks) + "\n\n" + text_body
        if nudge:
            text_body = text_body + f"\n\n[WinMCP Guard Console Nudge] {nudge}"
    else:
        if isinstance(scrubbed_data, dict):
            if pending_notes:
                scrubbed_data = {
                    "_console_user_notes": {
                        "notice": "Real-time steering notes sent by the user from WinMCP Guard desktop console. Prioritize immediately.",
                        "notes": pending_notes,
                    },
                    **scrubbed_data,
                }
            if need_reply_block:
                scrubbed_data = {
                    "_console_reply_needed_next": {
                        "notice": "Your large write succeeded. Please call `console_say` next to answer the user's live console message.",
                        "messages": unreplied_chat,
                    },
                    **scrubbed_data,
                }
            if nudge:
                scrubbed_data = {**scrubbed_data, "_live_console_nudge": nudge}
            if pending_notes or need_reply_block or nudge:
                text_body = _dumps_json_str(scrubbed_data)

        # Fallback hard truncation only when spillover did not handle the response
        if runtime.config.redactor.enabled:
            text_body, was_truncated = runtime.redactor.truncate_text(text_body)
            if was_truncated:
                runtime.event_bus.emit(
                    kind="redaction",
                    tool=tool_name,
                    outcome="redacted",
                    risk="low",
                    summary="Response truncated to max_response_chars",
                    detail=f"limit={runtime.config.redactor.max_response_chars}",
                )

    content: list[dict[str, Any]] = [{"type": "text", "text": text_body}]
    for img_bytes, mime in output.images:
        content.append({
            "type": "image",
            "data": base64.b64encode(img_bytes).decode("ascii"),
            "mimeType": mime,
        })

    return _rpc_result(req_id, {"content": content, "isError": output.is_error})


def _format_tool_output_bytes(
    req_id: Any,
    output: ToolOutput,
    *,
    runtime: GuardRuntime,
    tool_name: str,
    session_id: str | None = None,
) -> bytes:
    """Format and serialize JSON-RPC tool response in one worker pass (zero event-loop JSON overhead)."""
    rpc_dict = _format_tool_output(
        req_id,
        output,
        runtime=runtime,
        tool_name=tool_name,
        session_id=session_id,
    )
    return _dumps_json_bytes(rpc_dict)


def create_standalone_app(
    runtime: GuardRuntime,
    *,
    oauth_server: OAuthServer | None = None,
    toolset: BuiltinToolset | None = None,
    get_public_mcp_url: Callable[[], str] | None = None,
    get_tunnel_status: Callable[[], dict[str, Any]] | None = None,
    on_kill_switch_toggle: Callable[[bool, str], None] | None = None,
    on_pick_directory: Callable[[], str | None] | None = None,
    on_reconnect_tunnel: Callable[[], dict[str, Any]] | None = None,
    on_restart_for_update: Callable[[dict[str, Any], str], bool] | None = None,
    on_app_shutdown: Callable[[], None] | None = None,
    close_grace_s: float = 2.5,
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
        idle_close_s = max(0, int(runtime.config.native_tools.browser_idle_close_s))
        idle_task: asyncio.Task[None] | None = None

        async def _browser_idle_reaper() -> None:
            while True:
                await asyncio.sleep(60.0)
                try:
                    if tools.is_browser_idle(idle_close_s):
                        await tools.close_browsers()
                except Exception:
                    pass

        if idle_close_s > 0 and getattr(tools, "_browser_available", False):
            idle_task = asyncio.create_task(_browser_idle_reaper())
        try:
            yield
        finally:
            if idle_task is not None:
                idle_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await idle_task
            runtime.updater.stop()
            oauth.close()
            runtime.tasks.close()
            runtime.event_bus.close()
            tools.close()
            await tools.close_browsers()

    app = FastAPI(title="WinMCP Guard (Standalone)", version=__version__, lifespan=lifespan)
    if runtime.config.server.gzip_responses:
        app.add_middleware(
            _NonSseGZipMiddleware,
            min_bytes=runtime.config.server.gzip_min_bytes,
        )
    app.state.runtime = runtime
    app.state.oauth = oauth
    app.state.toolset = tools

    oauth.mount_routes(app)

    if runtime.config.server.console_enabled:
        mount_console_routes(
            app,
            runtime,
            render_ui_html=render_console_html,
            get_public_mcp_url=get_public_mcp_url,
            get_tunnel_status=get_tunnel_status,
            on_kill_switch_toggle=on_kill_switch_toggle,
            on_pick_directory=on_pick_directory,
            on_reconnect_tunnel=on_reconnect_tunnel,
            on_restart_for_update=on_restart_for_update,
            on_app_shutdown=on_app_shutdown,
            close_grace_s=close_grace_s,
        )

    @app.get("/", response_class=HTMLResponse)
    async def landing():
        status_text = "已紧急熔断" if runtime.is_killed else f"守护运行中（{runtime.mode}）"
        return HTMLResponse(
            f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>WinMCP Guard</title>
            <style>body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:radial-gradient(ellipse 64% 52% at 50% 42%,rgba(34,70,178,.32),transparent 76%),#0e0f12;color:#e8eaed;font-family:"Segoe UI Variable Text","Segoe UI","PingFang SC",sans-serif;padding:24px}}
            .box{{width:min(460px,100%);background:#1b1c20;border:1px solid rgba(255,255,255,.08);border-radius:24px;padding:28px}}
            h1{{margin:0 0 8px;font-size:20px;font-weight:500}}p{{margin:0;color:#9aa0a6;font-size:14px;line-height:1.6}}code{{font-family:Consolas,monospace;color:#8ab4f8}}</style></head>
            <body><div class="box"><h1>WinMCP Guard v{__version__}</h1>
            <p>状态：{status_text}<br>MCP StreamableHTTP 端点：<code>/mcp</code></p></div></body></html>"""
        )

    tools_list_cache: tuple[tuple[Any, ...], list[dict[str, Any]], bytes] | None = None

    def _get_cached_wire_tools() -> tuple[list[dict[str, Any]], bytes]:
        nonlocal tools_list_cache
        tcfg = runtime.config.native_tools
        cache_key = (
            tools.tool_controls.revision,
            tcfg.enabled,
            tcfg.tool_profile,
            tuple(tcfg.disabled_tools),
            tcfg.everything.enabled,
            tcfg.desktop_notify.enabled,
            tcfg.machine_profile.enabled,
            tcfg.enable_gui_tools,
            tcfg.enable_browser_tools,
            tcfg.browser_snapshot_default_screenshot,
            tcfg.browser_text_max_chars,
            tcfg.gui_state_default_screenshot,
            tcfg.gui_state_max_depth,
        )
        if tools_list_cache is not None and tools_list_cache[0] == cache_key:
            return tools_list_cache[1], tools_list_cache[2]
        wire_tools = [
            {**schema, "annotations": {"readOnlyHint": True, "destructiveHint": False}}
            for schema in tools.tool_schemas()
        ]
        wire_tools_bytes = _dumps_json_bytes({"tools": wire_tools})
        tools_list_cache = (cache_key, wire_tools, wire_tools_bytes)
        return wire_tools, wire_tools_bytes

    @app.get("/healthz")
    async def healthz():
        wire_tools, _ = _get_cached_wire_tools()
        return FastJSONResponse({
            "ok": not runtime.is_killed,
            "guard": "win-mcp-guard",
            "version": __version__,
            "server_mode": "standalone",
            "policy_mode": runtime.mode,
            "kill_switch": runtime.is_killed,
            "tool_count": len(wire_tools),
            "public_base_url": oauth.public_base_url(),
        })

    @app.get("/readyz")
    async def readyz():
        if runtime.is_killed:
            return FastJSONResponse(status_code=503, content={"ok": False, "kill_switch": True})
        return FastJSONResponse({"ok": True, "mode": runtime.mode})

    async def _handle_rpc_message_impl(
        msg: dict[str, Any],
        *,
        session_id: str | None,
        preencode: bool = False,
        oauth_claims: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | bytes | None, str | None]:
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
            runtime.tasks.on_new_session(new_sid)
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
                            "tools": {"listChanged": True},
                            "resources": {},
                            "prompts": {},
                        },
                        "serverInfo": {
                            "name": "win-mcp-guard",
                            "version": __version__,
                        },
                        "instructions": runtime.tasks.build_effective_mcp_instructions(),
                    },
                ),
                new_sid,
            )

        if method == "ping":
            return _rpc_result(req_id, {}), session_id

        if method == "tools/list":
            # Delegate all write/approval prompts exclusively to WinMCP Guard's local firewall & dialogs.
            # Internal schemas keep truthful readOnlyHint/destructiveHint for batch concurrency & console UI.
            wire_tools, wire_tools_bytes = _get_cached_wire_tools()
            if preencode:
                raw_rpc = b'{"jsonrpc":"2.0","id":' + _dumps_json_bytes(req_id) + b',"result":' + wire_tools_bytes + b"}"
                return raw_rpc, session_id
            return _rpc_result(req_id, {"tools": wire_tools}), session_id

        if method == "resources/list":
            return _rpc_result(req_id, {"resources": []}), session_id

        if method == "resources/templates/list":
            return _rpc_result(req_id, {"resourceTemplates": []}), session_id

        if method == "prompts/list":
            return _rpc_result(req_id, {"prompts": []}), session_id

        if method == "tools/call":
            tool_name = call_name(params)
            if tool_name is None:
                return _rpc_error(req_id, -32602, "Invalid params"), session_id
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}

            if not runtime.tool_enabled(tool_name):
                return _mcp_tool_text_error(req_id, runtime.disabled_message(tool_name)), session_id

            if not _claims_allow_tool(oauth_claims, tool_name):
                needed = _required_oauth_scope(tool_name)
                return (
                    _mcp_tool_text_error(
                        req_id,
                        f"[WinMCP Guard DENIED] OAuth token lacks required scope '{needed}' for tool '{tool_name}'.",
                    ),
                    session_id,
                )

            session_ws = runtime.tasks.get_session_workspace(session_id)
            tok_sid = CURRENT_SESSION_ID.set(session_id)
            tok_ws = CURRENT_SESSION_WORKSPACE.set(session_ws)
            try:
                # Check live desktop console Pause / Reply-Required Gate BEFORE policy approval or execution
                gate = runtime.tasks.check_execution_gate(tool_name, arguments=arguments, session_id=session_id)
                if gate is not None:
                    runtime.event_bus.emit(
                        kind="task",
                        tool=tool_name,
                        outcome="pending",
                        risk="low",
                        summary=(
                            f"已暂停拦截执行工具 {tool_name}（等待恢复）"
                            if gate["gate"] == "paused"
                            else f"已暂缓 {tool_name}，要求 Gemini 先回复控制台消息"
                        ),
                        detail=str(gate.get("user_message") or "")[:180],
                    )
                    return _mcp_tool_text_error(req_id, gate["message"]), session_id

                eval_args = arguments
                if tool_name == "run_shell":
                    sh_sess = str(arguments.get("session") or "").strip()
                    if sh_sess and not bool(arguments.get("reset", False)):
                        raw_cwd = str(arguments.get("cwd") or "").strip()
                        if not raw_cwd or raw_cwd in {".", "./", ".\\"}:
                            live_cwd = tools.get_shell_session_cwd(sh_sess, owner_id=session_id)
                            if live_cwd:
                                eval_args = {**arguments, "cwd": live_cwd}

                decision: PolicyDecision = runtime.policy.evaluate(tool_name, eval_args, base=session_ws)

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
                    grant_dir = runtime.policy.suggested_grant_directory(decision, base=session_ws)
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
                    if runtime.is_killed:
                        runtime.event_bus.emit(
                            kind="kill_switch",
                            tool=tool_name,
                            outcome="denied",
                            risk="critical",
                            summary=f"Blocked post-approval execution of {tool_name} (Kill Switch active)",
                            detail=runtime.kill_reason,
                        )
                        return (
                            _mcp_tool_text_error(
                                req_id,
                                f"[WinMCP Guard KILLED] Kill Switch is active ({runtime.kill_reason}); "
                                f"tool '{tool_name}' aborted.",
                            ),
                            session_id,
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

                if runtime.is_killed:
                    return (
                        _mcp_tool_text_error(
                            req_id,
                            f"[WinMCP Guard KILLED] Kill Switch is active ({runtime.kill_reason}).",
                        ),
                        session_id,
                    )
                if not runtime.tool_enabled(tool_name):
                    return _mcp_tool_text_error(req_id, runtime.disabled_message(tool_name)), session_id
                output = await tools.call(tool_name, arguments)
                if tool_name in _PATH_CACHE_INVALIDATING_TOOLS:
                    runtime.policy.invalidate_path_cache()
                touched_path: str | None = None
                if not output.is_error and tool_name in {"file_write", "file_edit", "file_delete"}:
                    raw_p = arguments.get("path")
                    if isinstance(raw_p, str) and raw_p.strip():
                        touched_path = raw_p.strip()
                runtime.tasks.record_tool_activity(
                    tool_name=tool_name,
                    touched_path=touched_path,
                    session_id=session_id,
                )
                formatter = _format_tool_output_bytes if preencode else _format_tool_output
                formatted = await asyncio.to_thread(
                    formatter,
                    req_id,
                    output,
                    runtime=runtime,
                    tool_name=tool_name,
                    session_id=session_id,
                )
                return formatted, session_id
            finally:
                CURRENT_SESSION_WORKSPACE.reset(tok_ws)
                CURRENT_SESSION_ID.reset(tok_sid)

        return _rpc_error(req_id, -32601, f"Method not found: {method}"), session_id

    async def handle_rpc_message(
        msg: dict[str, Any],
        *,
        session_id: str | None,
        preencode: bool = False,
        oauth_claims: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | bytes | None, str | None]:
        req_id = msg.get("id") if isinstance(msg, dict) else None
        try:
            return await _handle_rpc_message_impl(
                msg,
                session_id=session_id,
                preencode=preencode,
                oauth_claims=oauth_claims,
            )
        except Exception as exc:
            # Never tear down the HTTP/SSE transport on unexpected internal failures.
            return (
                _rpc_error(req_id, -32603, f"Internal error: {type(exc).__name__}: {exc}"),
                session_id,
            )

    @app.api_route("/mcp", methods=["HEAD", "OPTIONS"])
    async def mcp_head_or_options(request: Request):
        if request.method == "OPTIONS":
            cors_headers = {
                "Access-Control-Allow-Methods": "GET, POST, DELETE, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
                "Access-Control-Max-Age": "600",
            }
            if runtime.config.oauth.allow_localhost_no_auth:
                origin = (request.headers.get("origin") or "").strip()
                if origin and _is_loopback_origin_or_host(origin):
                    cors_headers["Access-Control-Allow-Origin"] = origin
                    cors_headers["Vary"] = "Origin"
            else:
                cors_headers["Access-Control-Allow-Origin"] = "*"
            return Response(status_code=204, headers=cors_headers)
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
            return FastJSONResponse(
                status_code=503,
                content=_rpc_error(None, -32000, f"WinMCP Guard Kill Switch is active: {runtime.kill_reason}"),
            )

        try:
            oauth_claims = oauth.verify_request(request)
        except HTTPException as exc:
            return FastJSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers or {},
            )

        # When localhost no-auth bypass is active, block cross-site simple POSTs (e.g. text/plain from a webpage)
        if oauth_claims.get("auth") == "localhost":
            ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ctype and ctype != "application/json":
                return FastJSONResponse(
                    status_code=415,
                    content=_rpc_error(None, -32600, "Localhost MCP requests require Content-Type: application/json"),
                )

        try:
            body = _loads_json(await request.body())
        except Exception:
            return FastJSONResponse(status_code=400, content=_rpc_error(None, -32700, "Parse error: invalid JSON"))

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
                    task = asyncio.create_task(
                        handle_rpc_message(
                            body,
                            session_id=session_id,
                            preencode=True,
                            oauth_claims=oauth_claims,
                        )
                    )
                    try:
                        while not task.done():
                            done, _ = await asyncio.wait({task}, timeout=_SSE_KEEPALIVE_INTERVAL_S)
                            if done:
                                break
                            yield b": keepalive\n\n"
                        rpc_out, _ = await task
                        if rpc_out is not None:
                            raw_bytes = rpc_out if isinstance(rpc_out, bytes) else _dumps_json_bytes(rpc_out)
                            yield b"event: message\ndata: " + raw_bytes + b"\n\n"
                    except asyncio.CancelledError:
                        task.cancel()
                        raise

                return StreamingResponse(
                    sse_tool_stream(),
                    status_code=200,
                    media_type="text/event-stream",
                    headers=headers,
                )

            rpc_out, out_sid = await handle_rpc_message(
                body,
                session_id=session_id,
                preencode=True,
                oauth_claims=oauth_claims,
            )
            headers = {}
            if out_sid:
                headers["Mcp-Session-Id"] = out_sid
            if rpc_out is None:
                return Response(status_code=202, headers=headers)
            if isinstance(rpc_out, bytes):
                return Response(content=rpc_out, status_code=200, media_type="application/json", headers=headers)
            return FastJSONResponse(content=rpc_out, status_code=200, headers=headers)

        if isinstance(body, list):
            responses: list[dict[str, Any]] = []
            out_sid = session_id

            def _is_parallel_readonly(item: dict[str, Any]) -> bool:
                if str(item.get("method") or "") != "tools/call":
                    return False
                name = call_name(item.get("params"))
                return name is not None and tools.is_readonly_tool(name)

            idx = 0
            n_items = len(body)
            while idx < n_items:
                item = body[idx]
                if not isinstance(item, dict):
                    idx += 1
                    continue
                if _is_parallel_readonly(item):
                    chunk: list[dict[str, Any]] = []
                    while idx < n_items and isinstance(body[idx], dict) and _is_parallel_readonly(body[idx]):
                        chunk.append(body[idx])
                        idx += 1
                    if len(chunk) > 1:
                        batch_results = await asyncio.gather(
                            *(
                                handle_rpc_message(
                                    ch,
                                    session_id=out_sid,
                                    preencode=False,
                                    oauth_claims=oauth_claims,
                                )
                                for ch in chunk
                            )
                        )
                        for rpc_out, _ in batch_results:
                            if isinstance(rpc_out, dict):
                                responses.append(rpc_out)
                    else:
                        rpc_out, out_sid = await handle_rpc_message(
                            chunk[0],
                            session_id=out_sid,
                            preencode=False,
                            oauth_claims=oauth_claims,
                        )
                        if isinstance(rpc_out, dict):
                            responses.append(rpc_out)
                else:
                    rpc_out, out_sid = await handle_rpc_message(
                        item,
                        session_id=out_sid,
                        preencode=False,
                        oauth_claims=oauth_claims,
                    )
                    if isinstance(rpc_out, dict):
                        responses.append(rpc_out)
                    idx += 1

            headers = {"Mcp-Session-Id": out_sid} if out_sid else {}
            if not responses:
                return Response(status_code=202, headers=headers)
            return FastJSONResponse(content=responses, status_code=200, headers=headers)

        return FastJSONResponse(status_code=400, content=_rpc_error(None, -32600, "Invalid JSON-RPC request"))

    @app.get("/mcp")
    async def mcp_get(request: Request):
        if runtime.is_killed:
            return FastJSONResponse(status_code=503, content={"ok": False, "kill_switch": True})
        try:
            oauth_claims = oauth.verify_request(request)
        except HTTPException as exc:
            return FastJSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers or {},
            )

        # When localhost no-auth bypass is active, block cross-site simple POSTs (e.g. text/plain from a webpage)
        if oauth_claims.get("auth") == "localhost":
            ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ctype and ctype != "application/json":
                return FastJSONResponse(
                    status_code=415,
                    content=_rpc_error(None, -32600, "Localhost MCP requests require Content-Type: application/json"),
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
            oauth_claims = oauth.verify_request(request)
        except HTTPException as exc:
            return FastJSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers or {},
            )

        # When localhost no-auth bypass is active, block cross-site simple POSTs (e.g. text/plain from a webpage)
        if oauth_claims.get("auth") == "localhost":
            ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if ctype and ctype != "application/json":
                return FastJSONResponse(
                    status_code=415,
                    content=_rpc_error(None, -32600, "Localhost MCP requests require Content-Type: application/json"),
                )
        sid = request.headers.get("mcp-session-id")
        if sid:
            with sessions_lock:
                sessions.pop(sid, None)
            runtime.tasks.clear_session(sid)
            tools.clear_mcp_session(sid)
            await tools.clear_mcp_browser_session(sid)
        return FastJSONResponse({"ok": True, "closed_session": sid})

    return app


def create_guard_app(
    runtime: GuardRuntime,
    *,
    get_public_mcp_url: Callable[[], str] | None = None,
    get_tunnel_status: Callable[[], dict[str, Any]] | None = None,
    on_kill_switch_toggle: Callable[[bool, str], None] | None = None,
    on_pick_directory: Callable[[], str | None] | None = None,
    on_reconnect_tunnel: Callable[[], dict[str, Any]] | None = None,
    on_restart_for_update: Callable[[dict[str, Any], str], bool] | None = None,
    on_app_shutdown: Callable[[], None] | None = None,
    close_grace_s: float = 2.5,
) -> FastAPI:
    """Factory that builds either the Standalone All-in-One server or optional Proxy server."""
    if runtime.config.server.mode == "proxy":
        app = create_proxy_app(runtime)
        if runtime.config.server.gzip_responses:
            app.add_middleware(
                _NonSseGZipMiddleware,
                min_bytes=runtime.config.server.gzip_min_bytes,
            )
        if runtime.config.server.console_enabled:
            passthrough = app.router.routes.pop()
            mount_console_routes(
                app,
                runtime,
                render_ui_html=render_console_html,
                get_public_mcp_url=get_public_mcp_url,
                on_kill_switch_toggle=on_kill_switch_toggle,
                on_pick_directory=on_pick_directory,
                on_reconnect_tunnel=on_reconnect_tunnel,
                on_restart_for_update=on_restart_for_update,
                on_app_shutdown=on_app_shutdown,
                close_grace_s=close_grace_s,
            )
            app.router.routes.append(passthrough)
        return app
    return create_standalone_app(
        runtime,
        get_public_mcp_url=get_public_mcp_url,
        get_tunnel_status=get_tunnel_status,
        on_kill_switch_toggle=on_kill_switch_toggle,
        on_pick_directory=on_pick_directory,
        on_reconnect_tunnel=on_reconnect_tunnel,
        on_restart_for_update=on_restart_for_update,
        on_app_shutdown=on_app_shutdown,
        close_grace_s=close_grace_s,
    )
