from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from win_mcp_guard.approval import ApprovalManager, ApprovalRequest, ApprovalResult
from win_mcp_guard.config import GuardConfig
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.proxy import GuardRuntime


def _pkce_pair() -> tuple[str, str]:
    verifier = "a" * 64
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


@pytest.mark.asyncio
async def test_standalone_full_oauth_pkce_mcp_and_tools_e2e(tmp_path: Path) -> None:
    writable = tmp_path / "ws"
    outside = tmp_path / "outside"
    writable.mkdir()
    outside.mkdir()

    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.server.mode = "standalone"
    cfg.server.public_base_url = "https://agent.example.test"
    cfg.oauth.enabled = True
    cfg.oauth.secrets_file = str(tmp_path / "secrets.local.json")
    cfg.oauth.state_dir = str(tmp_path / "state")
    cfg.policy.mode = "guarded_workspace"
    cfg.policy.default_workspace = str(writable)
    cfg.policy.writable_roots = [str(writable)]
    cfg.audit.log_path = str(tmp_path / "logs" / "audit.jsonl")
    cfg.native_tools.everything.auto_start_everything = False
    cfg.native_tools.everything.fallback_scan_roots = [str(writable)]

    approval_log: list[ApprovalRequest] = []
    approval_reply: list[ApprovalResult] = [ApprovalResult(outcome="deny", comment="nope")]

    async def fake_approval(req: ApprovalRequest) -> ApprovalResult:
        approval_log.append(req)
        return approval_reply[0]

    runtime = GuardRuntime(cfg, approval_manager=ApprovalManager(handler=fake_approval))
    app = create_standalone_app(runtime)
    oauth = app.state.oauth

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://agent.example.test",
        follow_redirects=False,
    ) as client:
        # 1. RFC 9728 & RFC 8414 discovery
        r_res = await client.get("/.well-known/oauth-protected-resource")
        assert r_res.status_code == 200
        assert r_res.json()["authorization_servers"] == ["https://agent.example.test"]

        r_res_mcp = await client.get("/.well-known/oauth-protected-resource/mcp")
        assert r_res_mcp.status_code == 200
        assert r_res_mcp.json()["resource"] == "https://agent.example.test/mcp"

        r_as = await client.get("/.well-known/oauth-authorization-server")
        assert r_as.status_code == 200
        assert r_as.json()["registration_endpoint"] == "https://agent.example.test/oauth/register"

        # 2. Unauthenticated HEAD /mcp (Gemini OAuth discovery!) & POST /mcp -> 401 BEFORE any approval popup!
        r_head_401 = await client.head("/mcp")
        assert r_head_401.status_code == 401
        assert "resource_metadata=" in r_head_401.headers.get("www-authenticate", "")

        r_opt = await client.options("/mcp")
        assert r_opt.status_code == 204

        r_401 = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "file_delete", "arguments": {"path": "x.txt"}}},
        )
        assert r_401.status_code == 401
        assert "resource_metadata=" in r_401.headers.get("www-authenticate", "")
        assert len(approval_log) == 0

        # 3. Dynamic Client Registration (idempotent)
        reg_body = {"client_name": "Gemini Web Test", "redirect_uris": ["https://gemini.google.com/callback"]}
        r_reg1 = await client.post("/oauth/register", json=reg_body)
        assert r_reg1.status_code == 201
        client_id = r_reg1.json()["client_id"]

        r_reg2 = await client.post("/oauth/register", json=reg_body)
        assert r_reg2.status_code == 200
        assert r_reg2.json()["client_id"] == client_id

        # 4. OAuth Authorize GET + wrong PIN + right PIN with PKCE S256
        verifier, challenge = _pkce_pair()
        auth_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://gemini.google.com/callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st-123",
            "resource": "https://agent.example.test/mcp",
        }
        r_form = await client.get("/oauth/authorize", params=auth_params)
        assert r_form.status_code == 200
        assert "WinMCP Guard OAuth 2.1" in r_form.text

        r_bad_pin = await client.post("/oauth/authorize", data={**auth_params, "pin": "wrong-pin"})
        assert r_bad_pin.status_code == 200
        assert "不正确" in r_bad_pin.text

        r_ok_pin = await client.post("/oauth/authorize", data={**auth_params, "pin": oauth.admin_pin})
        assert r_ok_pin.status_code == 302
        redir = urlsplit(r_ok_pin.headers["location"])
        qs = parse_qs(redir.query)
        assert qs["state"] == ["st-123"]
        assert qs["iss"] == ["https://agent.example.test"]
        code = qs["code"][0]

        # 5. Token exchange: wrong PKCE verifier fails, right verifier succeeds + refresh works!
        r_bad_pkce = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": "https://gemini.google.com/callback",
                "code_verifier": "b" * 64,
            },
        )
        assert r_bad_pkce.status_code == 400

        r_tok = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": "https://gemini.google.com/callback",
                "code_verifier": verifier,
            },
        )
        assert r_tok.status_code == 200
        tok_json = r_tok.json()
        access_token = tok_json["access_token"]
        refresh_token = tok_json["refresh_token"]
        assert tok_json["token_type"] == "Bearer"

        # Refresh token rotation
        r_ref = await client.post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
        )
        assert r_ref.status_code == 200
        access_token = r_ref.json()["access_token"]

        auth_hdr = {"Authorization": f"Bearer {access_token}"}

        # 6. MCP StreamableHTTP initialize + notifications/initialized + tools/list
        r_init = await client.post(
            "/mcp",
            headers=auth_hdr,
            json={"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        assert r_init.status_code == 200
        sid = r_init.headers.get("mcp-session-id")
        assert sid
        assert r_init.json()["result"]["serverInfo"]["name"] == "win-mcp-guard"
        sess_hdr = {**auth_hdr, "Mcp-Session-Id": sid}

        r_notif = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert r_notif.status_code == 202

        r_list = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
        )
        tool_names = {t["name"] for t in r_list.json()["result"]["tools"]}
        assert {
            "file_read", "file_write", "file_edit", "file_patch", "file_delete",
            "file_list", "file_tree", "file_grep", "image_view",
            "run_shell", "run_python", "job_start", "job_list", "job_tail", "job_stop", "job_cleanup",
            "everything_search", "desktop_notify", "machine_profile",
        } <= tool_names

        # 7. Built-in file_write + file_edit + file_read (with outbound secret redaction!)
        secret_sample = f"hello\nmy_pin={oauth.admin_pin}\ngh=ghp_1234567890abcdefghij1234567890abcd\n"
        r_w = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={
                "jsonrpc": "2.0", "id": 12, "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": "demo.txt", "content": secret_sample}},
            },
        )
        assert r_w.json()["result"]["isError"] is False

        r_e = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={
                "jsonrpc": "2.0", "id": 13, "method": "tools/call",
                "params": {
                    "name": "file_edit",
                    "arguments": {"path": "demo.txt", "edits": [{"old_text": "hello", "new_text": "hello_world"}]},
                },
            },
        )
        assert r_e.json()["result"]["isError"] is False

        r_r = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "file_read", "arguments": {"path": "demo.txt"}}},
        )
        read_txt = r_r.json()["result"]["content"][0]["text"]
        assert "hello_world" in read_txt
        # Both the live OAuth PIN AND the GitHub token MUST be scrubbed before leaving!
        assert oauth.admin_pin not in read_txt
        assert "ghp_1234567890" not in read_txt
        assert "[REDACTED:LOCAL_SECRET]" in read_txt
        assert "[REDACTED:GITHUB_TOKEN]" in read_txt

        # 8. Write outside writable_roots -> triggers HITL approval
        r_out_deny = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={
                "jsonrpc": "2.0", "id": 15, "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": str(outside / "x.txt"), "content": "1"}},
            },
        )
        assert len(approval_log) == 1
        assert r_out_deny.json()["result"]["isError"] is True
        assert not (outside / "x.txt").exists()

        approval_reply[0] = ApprovalResult(outcome="allow_once", comment="approved")
        r_out_ok = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={
                "jsonrpc": "2.0", "id": 16, "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": str(outside / "x.txt"), "content": "ok!"}},
            },
        )
        assert r_out_ok.json()["result"]["isError"] is False
        assert (outside / "x.txt").read_text(encoding="utf-8") == "ok!"

        # 9. run_python & run_shell UTF-8
        r_py = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {"name": "run_python", "arguments": {"code": "print('你好', 6*7)"}}},
        )
        py_data = json.loads(r_py.json()["result"]["content"][0]["text"])
        assert py_data["ok"] is True
        assert "你好 42" in py_data["stdout"]

        r_sh = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={"jsonrpc": "2.0", "id": 18, "method": "tools/call", "params": {"name": "run_shell", "arguments": {"command": "python --version"}}},
        )
        sh_data = json.loads(r_sh.json()["result"]["content"][0]["text"])
        assert sh_data["ok"] is True
        assert "Python 3." in (sh_data["stdout"] + sh_data["stderr"])

        # 10. Forbidden zone read & browser file:// scheme both HARD DENIED!
        r_ssh = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={"jsonrpc": "2.0", "id": 19, "method": "tools/call", "params": {"name": "file_read", "arguments": {"path": r"C:\Users\demo\.ssh\id_rsa"}}},
        )
        assert r_ssh.json()["result"]["isError"] is True
        assert "DENIED" in r_ssh.json()["result"]["content"][0]["text"]

        r_file_url = await client.post(
            "/mcp",
            headers=sess_hdr,
            json={"jsonrpc": "2.0", "id": 191, "method": "tools/call", "params": {"name": "browser_open", "arguments": {"url": "file:///C:/Users/demo/.ssh/id_rsa"}}},
        )
        assert r_file_url.json()["result"]["isError"] is True
        assert "DENIED" in r_file_url.json()["result"]["content"][0]["text"]

        # 10b. CRLF Windows file_edit tolerance + SSE streaming tools/call (Gemini Accept header)
        (writable / "crlf.txt").write_bytes(b"line1\r\nline2\r\nline3\r\n")
        r_crlf = await client.post(
            "/mcp",
            headers={**sess_hdr, "Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0", "id": 192, "method": "tools/call",
                "params": {"name": "file_edit", "arguments": {"path": "crlf.txt", "edits": [{"old_text": "line1\nline2", "new_text": "LINE1\nLINE2"}]}},
            },
        )
        assert r_crlf.status_code == 200
        assert "text/event-stream" in r_crlf.headers.get("content-type", "")
        assert "event: message" in r_crlf.text
        assert (writable / "crlf.txt").read_bytes() == b"LINE1\r\nLINE2\r\nline3\r\n"

        # Authenticated HEAD /mcp -> 200 OK
        r_head_200 = await client.head("/mcp", headers=auth_hdr)
        assert r_head_200.status_code == 200

        # 11. Kill switch blocks immediately
        runtime.engage_kill_switch("test kill")
        r_kill = await client.post("/mcp", headers=sess_hdr, json={"jsonrpc": "2.0", "id": 20, "method": "ping"})
        assert r_kill.status_code == 503
