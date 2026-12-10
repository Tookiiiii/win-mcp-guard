from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from tests.platform.fs import make_config
from win_mcp_guard.proxy_gateway import create_proxy_app
from win_mcp_guard.runtime import GuardRuntime

pytestmark = pytest.mark.core


_SESSION = "proxy-session"
_SECRET = "fixture-redaction-value"
_CHALLENGE = 'Bearer realm="fixture-upstream"'


@asynccontextmanager
async def _proxy(tmp_path, handle, *, mode="guarded_workspace", require_upstream_auth=False, **config):
    cfg = make_config(
        tmp_path, console=False, mode=mode, upstream_url="http://upstream/mcp",
        require_upstream_auth=require_upstream_auth, **config,
    )
    cfg.server.mode = "proxy"
    runtime = GuardRuntime(cfg)
    gateway = create_proxy_app(runtime)
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://upstream") as upstream,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gateway), base_url="http://127.0.0.1:8765",
                headers={"mcp-session-id": _SESSION},
            ) as client,
        ):
            gateway.state.client = upstream
            yield runtime, client
    finally:
        runtime.jobs.shutdown()


def _rpc(req_id, method, **params):
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}


def _tool(req_id, name, **arguments):
    return _rpc(req_id, "tools/call", name=name, arguments=arguments)


def _result(req_id, result, **response_kwargs):
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": result}, **response_kwargs)


def _tool_data(reply):
    return json.loads(reply["result"]["content"][0]["text"])


async def _approve(client, runtime, pending):
    assert pending["code"] == "APPROVAL_REQUIRED"
    resolved = await client.post(
        f"/api/local/approvals/{pending['approval_id']}",
        headers={"x-guard-local-token": runtime.local_ui_token},
        json={"outcome": "allow_once", "confirm": "CONFIRM"},
    )
    assert resolved.status_code == 200


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __aiter__(self):
        return self.chunks

    async def aclose(self):
        await self.chunks.aclose()


async def test_proxy_gateway_merges_local_and_upstream(tmp_path):
    seen = []

    def upstream(request):
        message = json.loads(request.content)
        seen.append(message)
        if message["method"] == "tools/list":
            return _result(message["id"], {"tools": [
                {"name": "read_file", "description": "Upstream copy must not shadow local read_file"},
                {"name": "remote_read", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
            ]})
        return _result(message["id"], {"content": [{"type": "text", "text": '{"remote": true}'}]})

    async with _proxy(tmp_path, upstream) as (runtime, client):
        listed = await client.post("/mcp", json=_rpc(1, "tools/list"))
        tools = listed.json()["result"]["tools"]
        assert [tool["name"] for tool in tools].count("read_file") == 1
        assert next(tool for tool in tools if tool["name"] == "remote_read")["annotations"]["readOnlyHint"] is True

        (runtime.workspace / "note.txt").write_text("local fixture", encoding="utf-8")
        local = await client.post("/mcp", json=_tool(2, "read_file", Path="note.txt"))
        assert _tool_data(local.json())["content"] == "local fixture"

        call = _tool(3, "remote_read")
        remote = await client.post("/mcp", json=call)
        await _approve(client, runtime, _tool_data(remote.json()))
        remote = await client.post("/mcp", json=call)
        assert _tool_data(remote.json()) == {"remote": True}
        assert [message["method"] for message in seen] == ["tools/list", "tools/call"]

        await runtime.set_mode("strict_readonly")
        await client.post("/mcp", json=_rpc(4, "tools/list"))
        denied = await client.post("/mcp", json=call)
        assert _tool_data(denied.json())["code"] == "DENIED"
        assert seen == [_rpc(1, "tools/list"), call, _rpc(4, "tools/list")]

        runtime.config.redactor.inline_spillover_chars = 512
        for index in range(16):
            (runtime.workspace / f"file-{index:02d}.txt").write_text("fixture", encoding="utf-8")
        large = await client.post("/mcp", json=_tool(5, "find_files", Pattern="file-*.txt"))
        data = _tool_data(large.json())
        assert data["truncated"] is True
        assert data["_spillover"]["path"]


async def test_proxy_rejects_cross_site_and_kill_switch(tmp_path):
    def upstream(request):
        pytest.fail(f"blocked request reached upstream: {request.method}")

    async with _proxy(tmp_path, upstream) as (runtime, client):
        payload = _rpc(1, "initialize", protocolVersion="2025-11-25")
        bad_host = await client.post("/mcp", headers={"host": "other.example"}, json=payload)
        assert bad_host.status_code == 403
        bad_origin = await client.post("/mcp", headers={"origin": "https://other.example"}, json=payload)
        assert bad_origin.status_code == 403
        bad_type = await client.post("/mcp", headers={"content-type": "text/plain"}, content=b"{}")
        assert bad_type.status_code == 415

        runtime.engage_kill_switch("test")
        killed = await client.post("/mcp", json=payload)
        assert killed.status_code == 503


async def test_proxy_readonly_allowlist_is_exact_and_does_not_bypass_policy_or_auth(tmp_path):
    forwarded = []

    def upstream(request):
        message = json.loads(request.content)
        if request.headers.get("authorization") != "Bearer fixture":
            return httpx.Response(401, headers={"www-authenticate": _CHALLENGE})
        if message["method"] == "__guard/auth_check":
            return httpx.Response(400)
        forwarded.append(message)
        return _result(message["id"], {"remote": "configured reader"})

    async with _proxy(
        tmp_path, upstream, mode="strict_readonly", require_upstream_auth=True,
        upstream_readonly_tools=["remote_read", "remote_*", "resources/read", "prompts/get"],
    ) as (runtime, client):
        (runtime.workspace / "note.txt").write_text("fixture", encoding="utf-8")
        allowed = _tool(10, "remote_read", Path="note.txt")
        local = _tool(11, "read_file", Path="note.txt")
        unauthenticated = await client.post("/mcp", json=allowed)
        assert unauthenticated.status_code == 401
        assert unauthenticated.headers["www-authenticate"] == _CHALLENGE
        unauthenticated_batch = await client.post("/mcp", json=[allowed, local])
        assert unauthenticated_batch.headers["www-authenticate"] == _CHALLENGE
        assert {reply["id"]: reply["error"]["code"] for reply in unauthenticated_batch.json()} == {10: -32603, 11: -32603}

        batch = [
            allowed,
            _tool(12, "remote_read", Path=".env"),
            _tool(13, "remote_read", Paths=["note.txt", ".env"]),
            _tool(14, "remote_other"),
            _tool(15, "Remote_read"),
            _rpc(16, "resources/read", uri="fixture://note"),
            _rpc(17, "prompts/get", name="fixture"),
        ]
        response = await client.post("/mcp", headers={"authorization": "Bearer fixture"}, json=batch)
        replies = {reply["id"]: reply for reply in response.json()}
        assert replies[10]["result"] == {"remote": "configured reader"}
        assert {req_id: _tool_data(replies[req_id])["code"] for req_id in range(12, 18)} == dict.fromkeys(range(12, 18), "DENIED")
        assert forwarded == [allowed]


async def test_proxy_batch_forwards_residual_messages_and_consumes_approvals_once(tmp_path):
    seen = []

    def upstream(request):
        message = json.loads(request.content)
        method = message["method"]
        seen.append((method, message.get("id"), request.headers.get("mcp-session-id")))
        assert request.url.params["fixture"] == "batch"
        if method == "initialize":
            return _result(message["id"], {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}, headers={
                "mcp-session-id": _SESSION, "mcp-protocol-version": "2025-11-25",
            })
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "resources/read":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
                f'data: {{"jsonrpc":"2.0","id":{message["id"]},\r\n'
                f'data: "result":{{"contents":[{{"text":"{_SECRET}"}}]}}}}\r\n\r\n'
            ))
        if method == "prompts/get":
            return _result(message["id"], {"messages": [{"role": "user", "content": {"type": "text", "text": "fixture prompt"}}]})
        if method == "tools/call":
            return _result(message["id"], {"content": [{"type": "text", "text": '{"remote": true}'}]})
        if method == "fixture/wrong-id":
            return _result("unrelated", {})
        if method == "fixture/unreachable":
            raise httpx.ConnectError("fixture unreachable", request=request)
        return _result(message["id"], {})

    async with _proxy(tmp_path, upstream) as (runtime, client):
        runtime.redactor.add_exact_secret(_SECRET)
        client.headers.pop("mcp-session-id")
        endpoint = "/mcp?fixture=batch"
        call = _tool(3, "remote_echo", Label="fixture")
        resource = _rpc(4, "resources/read", uri="fixture://note")
        prompt = _rpc(5, "prompts/get", name="fixture", arguments={})
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}

        first = await client.post(endpoint, json=[_rpc(1, "initialize"), notification, _rpc(2, "ping"), call, resource, prompt])
        assert first.status_code == 200
        assert first.headers["mcp-session-id"] == _SESSION
        assert first.headers["mcp-protocol-version"] == "2025-11-25"
        replies = {reply["id"]: reply for reply in first.json()}
        assert replies[2]["result"] == {}
        assert seen == [("initialize", 1, None), ("notifications/initialized", None, _SESSION), ("ping", 2, _SESSION)]
        for req_id in (3, 4, 5):
            await _approve(client, runtime, _tool_data(replies[req_id]))

        changed_prompt = _rpc(6, "prompts/get", name="other fixture", arguments={})
        repeated_call = _tool(7, "remote_echo", Label="fixture")
        batch = [changed_prompt, call, repeated_call, resource, prompt, _rpc(8, "fixture/wrong-id"),
                 _rpc(9, "fixture/unreachable"), _rpc(_SECRET, "ping"), 42]
        approved = await client.post(endpoint, headers={"mcp-session-id": first.headers["mcp-session-id"]}, json=batch)
        assert approved.status_code == 200
        replies = {reply["id"]: reply for reply in approved.json()}
        assert _tool_data(replies[3]) == {"remote": True}
        assert replies[4]["result"]["contents"][0]["text"] == "[REDACTED:LOCAL_SECRET]"
        assert replies[5]["result"]["messages"][0]["content"]["text"] == "fixture prompt"
        assert _tool_data(replies[6])["code"] == "APPROVAL_REQUIRED"
        assert _tool_data(replies[7])["code"] == "APPROVAL_REQUIRED"
        assert replies[8]["error"]["code"] == -32603
        assert replies[9]["error"]["code"] == -32603
        assert replies[_SECRET]["result"] == {}
        assert replies[None]["error"]["code"] == -32600
        assert seen[3:] == [
            ("tools/call", 3, _SESSION), ("resources/read", 4, _SESSION), ("prompts/get", 5, _SESSION),
            ("fixture/wrong-id", 8, _SESSION), ("fixture/unreachable", 9, _SESSION), ("ping", _SECRET, _SESSION),
        ]


async def test_proxy_notification_only_and_malformed_requests(tmp_path):
    received = []

    def upstream(request):
        message = json.loads(request.content)
        received.append(message)
        return httpx.Response(202)

    async with _proxy(tmp_path, upstream) as (_, client):
        notifications = [
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
            {"jsonrpc": "2.0", "id": "server-ping", "result": {}},
        ]
        response = await client.post("/mcp", json=notifications)
        assert response.status_code == 202
        assert response.content == b""
        assert received == notifications

        cases = [([], -32600), ({"jsonrpc": "1.0", "id": 1, "method": "ping"}, -32600),
                 (_rpc(2, "tools/call", name=["remote"]), -32602)]
        for body, code in cases:
            response = await client.post("/mcp", json=body)
            assert response.status_code == 400
            assert response.json()["error"]["code"] == code
        invalid_json = await client.post("/mcp", headers={"content-type": "application/json"}, content=b"{")
        assert invalid_json.status_code == 400
        assert invalid_json.json()["error"]["code"] == -32700
        assert received == notifications


@pytest.mark.parametrize("route", ["get", "post-ping", "post-tool"])
async def test_proxy_redacts_complete_sse_frames(tmp_path, route):
    async def chunks():
        stream = (
            ": keepalive\r\n\r\nid: 17\r\nevent: message\r\n"
            'data: {"jsonrpc":"2.0","id":1,\r\n'
            f'data: "result":{{"text":"café {_SECRET}"}}}}\r\n\r\n'
            "event: notice\r\ndata:  before fixture-left\r\ndata: fixture-right after\r\n"
            "data: other\u2028text\r\n\r\ndata: unfinished"
        ).encode("utf-8")
        for byte in stream:
            yield bytes((byte,))

    def upstream(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(chunks()))

    async with _proxy(tmp_path, upstream, upstream_readonly_tools=["fixture_read"]) as (runtime, client):
        runtime.redactor.add_exact_secret(_SECRET)
        runtime.redactor.add_exact_secret("fixture-left\nfixture-right")
        if route == "get":
            response = await client.get("/mcp")
        else:
            request = _rpc(1, "ping") if route == "post-ping" else _tool(1, "fixture_read")
            response = await client.post("/mcp", json=request)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        comment, message, notice, tail = response.text.split("\n\n")
        assert comment == ": keepalive"
        assert message.startswith("id: 17\nevent: message\ndata: ")
        assert json.loads(message.split("data: ", 1)[1]) == {
            "jsonrpc": "2.0", "id": 1, "result": {"text": "café [REDACTED:LOCAL_SECRET]"},
        }
        assert notice == "event: notice\ndata:  before [REDACTED:LOCAL_SECRET] after\ndata: other\u2028text"
        assert tail == ""


@pytest.mark.parametrize("idle", [True, False], ids=["idle", "late-chunk"])
async def test_proxy_kill_switch_stops_existing_sse(tmp_path, idle):
    reading = asyncio.Event()
    closed = asyncio.Event()

    async def chunks():
        try:
            yield b"data: first event\n\n"
            if idle:
                reading.set()
                await asyncio.Future()
            else:
                runtime.engage_kill_switch("test")
                yield b"data: late event\n\n"
        finally:
            closed.set()

    def upstream(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream(chunks()))

    async with _proxy(tmp_path, upstream) as (runtime, client):
        if idle:
            async with asyncio.timeout(2), asyncio.TaskGroup() as group:
                stream = group.create_task(client.get("/mcp"))
                await reading.wait()
                runtime.engage_kill_switch("test")
                response = await stream
        else:
            response = await client.get("/mcp")
        assert closed.is_set()
        assert response.text == "data: first event\n\n"


async def test_proxy_delete_clears_local_approval_only_when_upstream_accepts(tmp_path):
    accepted = False

    def upstream(request):
        if request.method == "DELETE":
            assert request.headers["mcp-session-id"] == _SESSION
            return httpx.Response(204 if accepted else 403, headers={"x-fixture": "upstream-delete"})
        pytest.fail("an unapproved request reached upstream")

    async with _proxy(tmp_path, upstream) as (runtime, client):
        pending = await client.post("/mcp", json=_tool(1, "remote_echo"))
        ticket_id = _tool_data(pending.json())["approval_id"]

        rejected = await client.delete("/mcp")
        assert rejected.status_code == 403
        assert (await client.get("/api/local/approvals", headers={"x-guard-local-token": runtime.local_ui_token})).json()["pending"][0]["approval_id"] == ticket_id

        accepted = True
        deleted = await client.delete("/mcp")
        assert deleted.status_code == 204
        assert deleted.headers["x-fixture"] == "upstream-delete"
        approvals = await client.get("/api/local/approvals", headers={"x-guard-local-token": runtime.local_ui_token})
        assert approvals.json()["pending"] == []
