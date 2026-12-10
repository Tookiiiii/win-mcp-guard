from __future__ import annotations

import json

import httpx
import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


async def test_two_sessions_do_not_leak_tasks(tmp_path):
    async with GuardHarness(tmp_path) as h:
        second = httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://testserver", headers={"host": "127.0.0.1:8765"})
        try:
            init = await second.post("/mcp", headers=h.headers(), json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
            sid = init.headers["mcp-session-id"]
            second_headers = {**h.headers(), "mcp-session-id": sid}
            created = await second.post("/mcp", headers=second_headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "task_begin", "arguments": {"Title": "B", "Goal": "B"}}})
            assert created.status_code == 200
            mine = await h.call("task_context", {"Action": "list"})
            theirs = await second.post("/mcp", headers=second_headers, json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "task_context", "arguments": {"Action": "list"}}})
            assert mine["data"]["tasks"] == []
            theirs_data = json.loads(theirs.json()["result"]["content"][0]["text"])
            assert [item["title"] for item in theirs_data["tasks"]] == ["B"]
        finally:
            await second.aclose()
