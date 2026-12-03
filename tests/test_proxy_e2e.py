from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from win_mcp_guard.approval import ApprovalManager, ApprovalRequest, ApprovalResult
from win_mcp_guard.config import GuardConfig
from win_mcp_guard.proxy import GuardRuntime, create_app


def build_mock_upstream() -> tuple[FastAPI, list[dict[str, Any]]]:
    upstream = FastAPI()
    called_tools: list[dict[str, Any]] = []

    @upstream.get("/healthz")
    async def healthz():
        return {"ok": True}

    @upstream.post("/mcp")
    async def mcp_endpoint(request: Request):
        auth = request.headers.get("authorization", "")
        if auth != "Bearer valid-token":
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing or invalid bearer token"},
                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
        body = await request.json()
        method = body.get("method")
        req_id = body.get("id")

        if method == "__guard/auth_check":
            return JSONResponse(
                content={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}}
            )

        if method == "tools/list":
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {"name": "run_shell", "description": "Run shell", "inputSchema": {"type": "object"}},
                        {"name": "file_read", "description": "Read file", "inputSchema": {"type": "object"}},
                    ]
                },
            }
            if "sse" in request.headers.get("x-test-format", ""):
                sse = f"event: message\ndata: {json.dumps(payload)}\n\n"
                return Response(content=sse, media_type="text/event-stream")
            return JSONResponse(content=payload)

        if method == "tools/call":
            params = body.get("params") or {}
            called_tools.append(params)
            name = params.get("name")
            if name == "file_read":
                text = "ok secret=ghp_1234567890abcdefghij1234567890abcd"
            else:
                text = f"executed:{name}"
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
            if "sse" in request.headers.get("x-test-format", ""):
                sse = f"event: message\ndata: {json.dumps(payload)}\n\n"
                return Response(content=sse, media_type="text/event-stream")
            return JSONResponse(content=payload)

        return JSONResponse(content={"jsonrpc": "2.0", "id": req_id, "result": {}})

    return upstream, called_tools


@pytest.mark.asyncio
async def test_proxy_e2e_auth_injection_hitl_redaction_and_kill_switch(tmp_path: Path) -> None:
    upstream, called_tools = build_mock_upstream()
    approval_calls: list[ApprovalRequest] = []
    next_decision: list[ApprovalResult] = [ApprovalResult(outcome="deny", comment="nope")]

    async def fake_handler(req: ApprovalRequest) -> ApprovalResult:
        approval_calls.append(req)
        return next_decision[0]

    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.policy.default_workspace = str(tmp_path)
    cfg.policy.writable_roots = [str(tmp_path)]
    cfg.audit.log_path = str(tmp_path / "audit.jsonl")
    cfg.native_tools.everything.auto_start_everything = False
    cfg.native_tools.everything.fallback_scan_roots = [str(tmp_path)]

    runtime = GuardRuntime(cfg, approval_manager=ApprovalManager(handler=fake_handler))
    upstream_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream),
        base_url="http://upstream.test",
    )
    app = create_app(runtime, http_client=upstream_client)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://guard.test",
    ) as client:
        # 1. Unauthenticated delete MUST return 401 and MUST NOT pop up HITL dialog!
        r_unauth = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "file_delete", "arguments": {"path": "x.txt"}}},
        )
        assert r_unauth.status_code == 401
        assert len(approval_calls) == 0
        assert len(called_tools) == 0

        # 2. Unauthenticated native tool MUST also return 401!
        r_unauth_native = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "machine_profile", "arguments": {}}},
        )
        assert r_unauth_native.status_code == 401

        auth_hdr = {"Authorization": "Bearer valid-token", "Mcp-Session-Id": "sess-1"}

        # 3. tools/list injects native tools over BOTH JSON and SSE!
        r_list = await client.post(
            "/mcp",
            headers=auth_hdr,
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        )
        assert r_list.status_code == 200
        names = {t["name"] for t in r_list.json()["result"]["tools"]}
        assert {"run_shell", "file_read", "everything_search", "desktop_notify", "machine_profile"} <= names

        r_list_sse = await client.post(
            "/mcp",
            headers={**auth_hdr, "x-test-format": "sse"},
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
        )
        assert r_list_sse.status_code == 200
        assert "everything_search" in r_list_sse.text

        # 4. Forbidden path read is denied cleanly without touching upstream
        r_forbid = await client.post(
            "/mcp",
            headers=auth_hdr,
            json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "file_read", "arguments": {"path": r"C:\Users\demo\.ssh\id_rsa"}}},
        )
        assert r_forbid.status_code == 200
        assert r_forbid.json()["result"]["isError"] is True
        assert "DENIED" in r_forbid.json()["result"]["content"][0]["text"]
        assert len(called_tools) == 0

        # 5. Allowed read passes to upstream AND outbound redactor scrubs leaked GitHub token!
        r_read = await client.post(
            "/mcp",
            headers={**auth_hdr, "x-test-format": "sse"},
            json={"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "file_read", "arguments": {"path": str(tmp_path / "ok.txt")}}},
        )
        assert r_read.status_code == 200
        assert "ghp_1234567890" not in r_read.text
        assert "[REDACTED:GITHUB_TOKEN]" in r_read.text

        # 6. High-risk delete triggers approval -> denied stops upstream; approved forwards!
        r_del_deny = await client.post(
            "/mcp",
            headers=auth_hdr,
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "file_delete", "arguments": {"path": str(tmp_path / "a.txt")}}},
        )
        assert len(approval_calls) == 1
        assert r_del_deny.json()["result"]["isError"] is True
        assert "REJECTED" in r_del_deny.json()["result"]["content"][0]["text"]

        next_decision[0] = ApprovalResult(outcome="allow_once", comment="ok")
        r_del_ok = await client.post(
            "/mcp",
            headers=auth_hdr,
            json={"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "file_delete", "arguments": {"path": str(tmp_path / "a.txt")}}},
        )
        assert len(approval_calls) == 2
        assert r_del_ok.json()["result"]["isError"] is False
        assert "executed:file_delete" in r_del_ok.json()["result"]["content"][0]["text"]

        # 7. Native tool execution (machine_profile)
        r_prof = await client.post(
            "/mcp",
            headers=auth_hdr,
            json={"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "machine_profile", "arguments": {}}},
        )
        assert r_prof.status_code == 200
        prof_data = json.loads(r_prof.json()["result"]["content"][0]["text"])
        assert prof_data["ok"] is True
        assert prof_data["data"]["guard"]["policy_mode"] == "guarded_workspace"

        # 8. Kill Switch immediately blocks traffic with 503
        runtime.engage_kill_switch("emergency test")
        r_killed = await client.post(
            "/mcp",
            headers=auth_hdr,
            json={"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
        )
        assert r_killed.status_code == 503

    await upstream_client.aclose()
