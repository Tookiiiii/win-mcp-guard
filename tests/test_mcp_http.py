from __future__ import annotations

import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


async def test_mcp_methods_and_protocol(tmp_path):
    async with GuardHarness(tmp_path) as h:
        assert (await h.client.get("/mcp")).status_code == 405
        assert (await h.client.put("/mcp")).status_code == 405
        deleted = await h.client.delete("/mcp", headers=h.headers(session=True))
        assert deleted.status_code == 200
        legacy = await h.client.post(
            "/mcp",
            headers={**h.headers(), "mcp-protocol-version": "2024-11-05"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        )
        assert legacy.status_code == 200
        assert legacy.json()["result"]["protocolVersion"] == "2024-11-05"
        current = await h.client.post(
            "/mcp",
            headers={**h.headers(), "mcp-protocol-version": "2025-06-18"},
            json={"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        )
        assert current.status_code == 200
        assert current.json()["result"]["protocolVersion"] == "2025-06-18"
        unknown = await h.client.post(
            "/mcp",
            headers={**h.headers(session=True)},
            json={"jsonrpc": "2.0", "id": 2, "method": "unknown/method", "params": {}},
        )
        assert unknown.status_code == 400
        assert unknown.json()["error"]["code"] == -32601


async def test_tools_list_and_call_shape(tmp_path):
    async with GuardHarness(tmp_path) as h:
        listed = await h.rpc("tools/list")
        assert listed["status"] == 200
        tools = listed["body"]["result"]["tools"]
        assert len(tools) == 12
        assert all("inputSchema" in tool for tool in tools)
        called = await h.call("context", {})
        assert called["result"]["content"][0]["type"] == "text"
        assert "outputSchema" not in called["result"]
        assert "structuredContent" not in called["result"]


async def test_internal_error_becomes_jsonrpc_error(tmp_path):
    async with GuardHarness(tmp_path) as h:
        async def boom(*_args, **_kwargs):
            raise RuntimeError("serialization failed")
        h.toolset.call = boom  # type: ignore[method-assign]
        response = await h.rpc("tools/call", {"name": "context", "arguments": {}})
        assert response["status"] == 500
        assert response["body"]["error"]["code"] == -32603


async def test_rate_limit_bucket(tmp_path):
    from tests.platform.fs import make_config

    cfg = make_config(tmp_path)
    cfg.server.rate_limit.per_minute = 1
    cfg.server.rate_limit.per_hour = 100
    cfg.server.rate_limit.per_day = 1000
    async with GuardHarness(tmp_path, config=cfg) as h:
        first = await h.rpc("tools/list")
        assert first["status"] == 200
        second = await h.rpc("tools/list")
        assert second["status"] == 429
        assert second["headers"].get("retry-after")
