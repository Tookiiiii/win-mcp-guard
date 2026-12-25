from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from PIL import Image

from win_mcp_guard.approval import ApprovalManager, ApprovalRequest, ApprovalResult, format_arguments_preview
from win_mcp_guard.config import GuardConfig, PolicyConfig, RedactorConfig
from win_mcp_guard.everything import EverythingClient
from win_mcp_guard.file_tools import _apply_unified_diff_single
from win_mcp_guard.gui_tools import GuiToolsMixin
from win_mcp_guard.mcp_server import _format_tool_output, create_standalone_app
from win_mcp_guard.oauth import _verify_pkce_s256
from win_mcp_guard.office_readers import _read_docx_text, _read_xlsx_text
from win_mcp_guard.policy import PolicyEngine, is_valid_python_binary_path
from win_mcp_guard.proxy import GuardRuntime, _filter_forward_request_headers, create_app as create_proxy_app
from win_mcp_guard.redactor import SecretRedactor
from win_mcp_guard.tool_types import CURRENT_SESSION_ID, ToolOutput
from win_mcp_guard.tools_builtin import BuiltinToolset
from win_mcp_guard.updater import UpdateManager


def _make_cfg(tmp_path: Path, *, mode: str = "guarded_workspace") -> tuple[GuardConfig, Path, Path]:
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir(exist_ok=True)
    outside.mkdir(exist_ok=True)
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.server.listen_port = 18765
    cfg.oauth.enabled = False
    cfg.oauth.state_dir = str(tmp_path / "state")
    cfg.oauth.secrets_file = str(tmp_path / "secrets.local.json")
    cfg.policy.mode = mode  # type: ignore[assignment]
    cfg.policy.default_workspace = str(ws)
    cfg.policy.writable_roots = [str(ws)]
    cfg.audit.log_path = str(tmp_path / "logs" / "audit.jsonl")
    cfg.native_tools.shell_pool.enabled = False
    cfg.native_tools.py_kernel.enabled = False
    cfg.native_tools.everything.auto_start_everything = False
    cfg.native_tools.everything.fallback_scan_roots = [str(ws)]
    return cfg, ws, outside


# ---------------------------------------------------------------------------
# 1. PolicyEngine hardening: strict_readonly, file_patch cwd=None, cd tracking,
#    ADS / UNC loopback, self-forbidden zones, browser SSRF selective block
# ---------------------------------------------------------------------------


def test_policy_v094_strict_readonly_and_path_hardening(tmp_path: Path) -> None:
    cfg, ws, outside = _make_cfg(tmp_path, mode="strict_readonly")
    p = PolicyEngine(cfg.policy, state_dir=tmp_path / "state", guard_port=cfg.server.listen_port)

    # PowerShell (...) / @(...) / ${...} blocked
    assert p.evaluate("run_shell", {"command": r"echo (Set-Content C:\outside\pwn.txt hi)"}).action == "deny"
    assert p.evaluate("run_shell", {"command": r"echo @(whoami)"}).action == "deny"
    assert p.evaluate("run_shell", {"command": "echo ${env:PATH}"}).action == "deny"

    # Path-prefixed or UNC executables blocked
    assert p.evaluate("run_shell", {"command": r"\\attacker\share\echo.exe hi"}).action == "deny"
    assert p.evaluate("run_shell", {"command": r"C:\Temp\whoami.exe"}).action == "deny"
    assert p.evaluate("run_shell", {"command": "./ls -la"}).action == "deny"
    assert not is_valid_python_binary_path(r"\\attacker\share\python.exe")
    assert is_valid_python_binary_path(r"C:\Python313\python.exe")

    # uniq removed from strict_readonly; git branch/tag mutating args blocked while pure list allowed
    assert p.evaluate("run_shell", {"command": "uniq in.txt out.txt"}).action == "deny"
    assert p.evaluate("run_shell", {"command": "git branch pwned"}).action == "deny"
    assert p.evaluate("run_shell", {"command": "git branch -f main HEAD~1"}).action == "deny"
    assert p.evaluate("run_shell", {"command": "git tag -f v1"}).action == "deny"
    assert p.evaluate("run_shell", {"command": "git branch -a"}).action == "allow"
    assert p.evaluate("run_shell", {"command": "git tag -l"}).action == "allow"

    # Windows ADS, UNC loopback admin share, self-owned private files
    assert p.forbidden_reason(str(ws / ".env::$DATA")) is not None
    assert p.forbidden_reason(str(tmp_path / "state" / "console_profile" / "Cookies")) is not None
    assert p.forbidden_reason(str(tmp_path / "state" / "browser_profiles" / "work")) is not None
    assert p.forbidden_reason(str(tmp_path / "state" / "tools_state.json")) is not None
    assert p._is_system_protected(r"\\localhost\C$\Windows\System32\drivers\etc\hosts") is True
    assert p._text_mentions_forbidden("Get-Content .env.") is not None
    assert p._text_mentions_forbidden("Get-Content .env::$DATA") is not None
    assert p._text_mentions_forbidden("cat .env.example") is None

    # Switch to guarded_workspace: file_patch cwd=None, cd leading space/multiline/dash/single-chained
    p.set_mode("guarded_workspace")
    patch_txt = "--- a/../outside/pwn.txt\n+++ b/../outside/pwn.txt\n@@ -0,0 +1 @@\n+hi\n"
    assert p.evaluate("file_patch", {"cwd": None, "patch": patch_txt}).action == "approve"
    assert p.evaluate("run_shell", {"commands": [f" cd {outside} && echo ok", "echo x > a.txt"]}).action == "approve"
    assert p.evaluate("run_shell", {"commands": [f"echo ok\ncd {outside}", "echo x > a.txt"]}).action == "approve"
    assert p.evaluate("run_shell", {"commands": ["cd -", "echo x > a.txt"]}).action == "approve"
    assert p.evaluate("run_shell", {"command": f"cd {outside}; echo x > a.txt"}).action == "approve"

    # run_python danger patterns include check_call & os.startfile
    assert p.evaluate("run_python", {"code": "import subprocess; subprocess.check_call(['whoami'])"}).action == "approve"
    assert p.evaluate("run_python", {"code": "import os; os.startfile('calc.exe')"}).action == "approve"

    # Browser SSRF: block metadata & guard self port, allow normal local dev server port
    assert p.evaluate("browser_open", {"url": "http://169.254.169.254/latest/meta-data/"}).action == "deny"
    assert p.evaluate("browser_open", {"url": "http://127.0.0.1:18765/ui"}).action == "deny"
    assert p.evaluate("browser_open", {"url": "http://localhost:4321/"}).action == "allow"


# ---------------------------------------------------------------------------
# 2. SecretRedactor O(N) ReDoS fix + missed secret patterns
# ---------------------------------------------------------------------------


def test_redactor_v094_linear_redos_and_missed_patterns() -> None:
    red = SecretRedactor(RedactorConfig())

    for payload in (
        "-----BEGIN PRIVATE KEY-----" * 4000,
        "sk-ant-" + ("-" * 4000) + "@",
        "password" + (" " * 4000) + "!!!",
    ):
        t0 = time.perf_counter()
        red.scrub_text(payload, truncate=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 250.0, f"Unexpectedly slow scrub ({elapsed_ms:.1f}ms) on len={len(payload)}"

    # Google API key ending with '-'
    gkey = "AIzaSyD4-12345678901234567890123456789-"
    scrubbed_g, rep_g = red.scrub_text(f"key={gkey} end", truncate=False)
    assert gkey not in scrubbed_g and "GOOGLE_API_KEY" in rep_g.matched_rules

    # JSON Authorization Bearer & CLOUDFLARE_TUNNEL_TOKEN with + /
    cf_tok = "eyJhIjoiMTIzNDU2Nzg5MDEyMzQ1Njc4OTAifQ+/"
    bearer_tok = "bearer_secret_token_9876543210abcdef"
    raw_json = json.dumps({"Authorization": f"Bearer {bearer_tok}", "CLOUDFLARE_TUNNEL_TOKEN": cf_tok})
    scrub_txt, _ = red.scrub_text(raw_json, truncate=False)
    assert bearer_tok not in scrub_txt and cf_tok not in scrub_txt

    scrub_obj, _ = red.scrub_json({"Authorization": f"Bearer {bearer_tok}", "CLOUDFLARE_TUNNEL_TOKEN": cf_tok}, truncate=False)
    assert bearer_tok not in scrub_obj["Authorization"]
    assert cf_tok not in scrub_obj["CLOUDFLARE_TUNNEL_TOKEN"]

    # wmg_rt_ refresh token
    rt_tok = "wmg_rt_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
    scrub_rt, rep_rt = red.scrub_text(f"refresh={rt_tok}", truncate=False)
    assert rt_tok not in scrub_rt and "WMG_REFRESH_TOKEN" in rep_rt.matched_rules


# ---------------------------------------------------------------------------
# 3. Proxy fail-closed: BOM/invalid JSON, non-canonical /mcp, Cookie strip, non-2xx auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proxy_v094_fail_closed_and_cookie_stripping(tmp_path: Path) -> None:
    cfg, _, _ = _make_cfg(tmp_path, mode="strict_readonly")
    cfg.server.mode = "proxy"
    cfg.server.require_upstream_auth = True
    upstream_hits: list[tuple[str, str, dict[str, str]]] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        upstream_hits.append((request.method, str(request.url.path), dict(request.headers)))
        if request.url.path == "/mcp":
            body = json.loads(request.content.decode("utf-8-sig"))
            if body.get("method") == "__guard/auth_check":
                if request.headers.get("x-force-500"):
                    return httpx.Response(500, text="boom")
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": "__guard_auth_probe__", "result": {}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})

    mock_client = httpx.AsyncClient(base_url="http://upstream.local", transport=httpx.MockTransport(_mock_handler))
    runtime = GuardRuntime(cfg)
    app = create_proxy_app(runtime, http_client=mock_client)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18765") as client:
            # 3a. UTF-8 BOM payload must NOT fail-open; strict_readonly must deny file_write
            bom_payload = b"\xef\xbb\xbf" + json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": "x.txt", "content": "hi"}},
            }).encode("utf-8")
            r_bom = await client.post("/mcp", content=bom_payload, headers={"Content-Type": "application/json"})
            assert r_bom.status_code == 200
            assert "DENIED" in r_bom.text

            # 3b. Malformed JSON returns 400 instead of forwarding
            before_hits = len(upstream_hits)
            r_bad = await client.post("/mcp", content=b"{not-json", headers={"Content-Type": "application/json"})
            assert r_bad.status_code == 400
            assert len(upstream_hits) == before_hits

            # 3c. Non-canonical /mcp/ and /./mcp and OPTIONS /api/local/state blocked
            r_slash = await client.post("/mcp/", content=b"{}")
            assert r_slash.status_code == 400
            r_opt = await client.options("/api/local/state")
            assert r_opt.status_code == 405

            # 3d. Cookie stripping: wmg_console_session & x-guard-local-token never reach upstream
            r_ok = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
                headers={
                    "Cookie": f"wmg_console_session={runtime.local_ui_token}; other=1",
                    "X-Guard-Local-Token": runtime.local_ui_token,
                },
            )
            assert r_ok.status_code == 200
            last_hdrs = {k.lower(): v for k, v in upstream_hits[-1][2].items()}
            assert "x-guard-local-token" not in last_hdrs
            assert "wmg_console_session" not in last_hdrs.get("cookie", "")
            assert "other=1" in last_hdrs.get("cookie", "")

            # 3e. Non-2xx auth probe (500) fails closed with 502 instead of executing native tool
            r_500 = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "machine_profile", "arguments": {}}},
                headers={"x-force-500": "1"},
            )
            assert r_500.status_code == 502
    finally:
        await mock_client.aclose()
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()


# ---------------------------------------------------------------------------
# 4. Browser profile=".." rejection, tuple key isolation, Everything oracle block
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_browser_profile_traversal_and_session_key_isolation(tmp_path: Path) -> None:
    cfg, _, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        for bad_profile in ("..", ".", "a..b", ".hidden"):
            with pytest.raises(ValueError):
                await tools._ensure_persistent_profile_context(bad_profile)

        # Fake pages in _pw_pages: victim session vs unscoped session trying ":" injection & "*" close
        class _FakeCtx:
            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        class _FakePage:
            def __init__(self) -> None:
                self.closed = False
                self.context = _FakeCtx()

            def is_closed(self) -> bool:
                return self.closed

            async def close(self) -> None:
                self.closed = True

        victim_page = _FakePage()
        unscoped_page = _FakePage()
        tools._pw_pages["victim_sid::default"] = victim_page
        tools._pw_pages["mine"] = unscoped_page

        # Unscoped caller attempting to target "victim_sid::default" is rejected (no ':' allowed in session_id)
        tok = CURRENT_SESSION_ID.set(None)
        try:
            with pytest.raises(ValueError, match=":"):
                await tools._browser_snapshot({"session_id": "victim_sid::default"})
            # Unscoped browser_close("*") only closes unscoped tabs, leaving victim_page intact
            await tools._browser_close({"session_id": "*"})
            assert unscoped_page.context.closed is True
            assert "victim_sid::default" in tools._pw_pages
            assert victim_page.context.closed is False
        finally:
            CURRENT_SESSION_ID.reset(tok)
    finally:
        tools.close()
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()


def test_everything_blocks_content_modifier_and_hides_forbidden_oracle(tmp_path: Path) -> None:
    cfg, ws, _ = _make_cfg(tmp_path)
    p = PolicyEngine(cfg.policy, state_dir=tmp_path / "state")
    ev = EverythingClient(cfg.native_tools.everything, p)

    blocked = ev.search(query='secrets.local.json content:"oauth_admin_pin"')
    assert blocked["ok"] is False
    assert "content:" in blocked["error"]

    blocked2 = ev.search(query="utf8content:secret")
    assert blocked2["ok"] is False

    # Forbidden hits must not expose filtered_forbidden_count or raw total_available
    fake_items = [
        {"path": str(ws / ".env"), "is_dir": False, "size": 10, "modified": None},
        {"path": str(ws / "readme.txt"), "is_dir": False, "size": 10, "modified": None},
    ]
    with (
        patch.object(ev, "_ensure_everything_running", return_value=True),
        patch("win_mcp_guard.everything._query_everything_ipc_sync", return_value=(2, fake_items)),
    ):
        res = ev.search(query="env")
    assert res["ok"] is True
    assert "filtered_forbidden_count" not in res
    assert res["count"] == 1
    assert res["total_available"] == 1


# ---------------------------------------------------------------------------
# 5. Approval fine-grained session grants & priority argument preview
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_fine_grained_grant_and_priority_preview(tmp_path: Path) -> None:
    cfg, ws, _ = _make_cfg(tmp_path, mode="guarded_workspace")
    policy = PolicyEngine(cfg.policy, state_dir=tmp_path / "state")

    seen: list[str] = []

    async def _handler(req: ApprovalRequest) -> ApprovalResult:
        seen.append(req.summary)
        return ApprovalResult(outcome="allow_session", comment="allow git push")

    mgr = ApprovalManager(handler=_handler)
    dec_push = policy.evaluate("run_shell", {"command": "git push origin main", "cwd": str(ws)})
    assert dec_push.action == "approve"
    r1 = await mgr.request_approval(tool_name="run_shell", arguments={"command": "git push origin main"}, decision=dec_push)
    assert r1.approved and len(seen) == 1

    # Second git push reuses session grant
    r2 = await mgr.request_approval(tool_name="run_shell", arguments={"command": "git push origin dev"}, decision=dec_push)
    assert r2.decided_by == "session_grant" and len(seen) == 1

    # Different high-risk command (reg add / Remove-Item -Recurse) MUST still prompt!
    dec_reg = policy.evaluate("run_shell", {"command": "reg add HKCU\\Test /v A /d 1", "cwd": str(ws)})
    assert dec_reg.action == "approve"
    await mgr.request_approval(tool_name="run_shell", arguments={"command": "reg add HKCU\\Test /v A /d 1"}, decision=dec_reg)
    assert len(seen) == 2

    dec_rm = policy.evaluate("run_shell", {"command": "Remove-Item -Recurse -Force temp_dir", "cwd": str(ws)})
    assert dec_rm.action == "approve"
    await mgr.request_approval(tool_name="run_shell", arguments={"command": "Remove-Item -Recurse -Force temp_dir"}, decision=dec_rm)
    assert len(seen) == 3

    # Priority preview puts command BEFORE a huge harmless explanation key
    preview = format_arguments_preview({"explanation": "A" * 5000, "command": "DANGER_CMD_HERE"}, max_chars=400)
    assert "DANGER_CMD_HERE" in preview


# ---------------------------------------------------------------------------
# 6. OAuth PKCE strict ASCII, client eviction, refresh client_id, scope & localhost CSRF,
#    one-time console exchange code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_v094_pkce_eviction_refresh_scope_and_console_code(tmp_path: Path) -> None:
    empty_chal = base64.urlsafe_b64encode(hashlib.sha256(b"").digest()).decode("ascii").rstrip("=")
    assert _verify_pkce_s256(empty_chal, "你" * 43) is False
    valid_verifier = "a" * 43
    valid_chal = base64.urlsafe_b64encode(hashlib.sha256(valid_verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    assert _verify_pkce_s256(valid_chal, valid_verifier) is True

    cfg, ws, _ = _make_cfg(tmp_path, mode="guarded_workspace")
    cfg.oauth.enabled = True
    cfg.oauth.allow_localhost_no_auth = True
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    oauth = app.state.oauth

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18765") as client:
            # 6a. One-time console exchange code works once, fails on replay (without prior session cookie)
            code = runtime.issue_console_exchange_code(ttl_s=10.0)
            r_ok = await client.get(f"/ui?code={code}", follow_redirects=False)
            assert r_ok.status_code == 302
            assert "wmg_console_session" in r_ok.headers.get("set-cookie", "")
            client.cookies.clear()
            r_replay = await client.get(f"/ui?code={code}", follow_redirects=False)
            assert r_replay.status_code == 401

            # 6b. allow_localhost_no_auth: OPTIONS does NOT return wildcard *, text/plain POST rejected (415)
            r_opt = await client.options("/mcp", headers={"Origin": "https://evil.example"})
            assert r_opt.headers.get("access-control-allow-origin") is None
            r_csrf = await client.post(
                "/mcp",
                content='{"jsonrpc":"2.0","id":1,"method":"ping"}',
                headers={"Content-Type": "text/plain"},
            )
            assert r_csrf.status_code == 415

            # 6c. Scope enforcement: read-only JWT cannot call file_write
            cfg.oauth.allow_localhost_no_auth = False
            ro_token = oauth.issue_access_token(
                client_id="c1",
                scope="mcp:read",
                resource="http://127.0.0.1:18765",
                issuer="http://127.0.0.1:18765",
            )
            r_write = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "file_write", "arguments": {"path": str(ws / "a.txt"), "content": "x"}},
                },
                headers={"Authorization": f"Bearer {ro_token}"},
            )
            assert r_write.status_code == 200
            assert "lacks required scope" in r_write.text

            # 6d. Refresh token without client_id rejected; with matching client_id succeeds
            r_reg = await client.post(
                "/oauth/register",
                json={"client_name": "TestClient", "redirect_uris": ["https://example.com/cb"]},
            )
            assert r_reg.status_code == 201
            cid = r_reg.json()["client_id"]
            r_auth = await client.post(
                "/oauth/authorize",
                data={
                    "response_type": "code",
                    "client_id": cid,
                    "redirect_uri": "https://example.com/cb",
                    "code_challenge": valid_chal,
                    "code_challenge_method": "S256",
                    "scope": "mcp:read",
                    "pin": oauth.admin_pin,
                },
                follow_redirects=False,
            )
            assert r_auth.status_code == 302
            from urllib.parse import parse_qs, urlsplit
            auth_code = parse_qs(urlsplit(r_auth.headers["location"]).query)["code"][0]
            r_tok = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "client_id": cid,
                    "redirect_uri": "https://example.com/cb",
                    "code_verifier": valid_verifier,
                },
            )
            assert r_tok.status_code == 200
            assert r_tok.json()["scope"] == "mcp:read"
            rt = r_tok.json()["refresh_token"]

            # Missing client_id must be rejected
            r_ref_bad = await client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt})
            assert r_ref_bad.status_code == 400

            r_ref_ok = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid},
            )
            assert r_ref_ok.status_code == 200

            # 6e. Unapproved clients are evicted when registry is full (no permanent 503 DoS)
            from win_mcp_guard.oauth import OAuthClient, _MAX_CLIENTS
            with oauth._lock:
                for i in range(_MAX_CLIENTS):
                    oauth._clients[f"spam-{i}"] = OAuthClient(
                        client_id=f"spam-{i}",
                        redirect_uris=[f"https://spam{i}.example/cb"],
                        client_name=f"Spam {i}",
                        created_at=1000 + i,
                        approved=False,
                    )
            r_after_spam = await client.post(
                "/oauth/register",
                json={"client_name": "LegitAfterSpam", "redirect_uris": ["https://legit.example/cb"]},
            )
            assert r_after_spam.status_code == 201
            assert cid in oauth._clients  # Approved client preserved
    finally:
        oauth.close()
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()


# ---------------------------------------------------------------------------
# 7. Steering notes survive spillover + cross-session isolation + masked list_sessions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_steering_notes_survive_spillover_and_session_isolation(tmp_path: Path) -> None:
    cfg, _, _ = _make_cfg(tmp_path)
    cfg.redactor.inline_spillover_chars = 500
    cfg.redactor.inline_spillover_tokens = 200
    runtime = GuardRuntime(cfg)
    try:
        # 7a. Oversized grouped output MUST still include delivered steering notes!
        runtime.tasks.add_user_note("URGENT_STEERING_V094", mode="whisper")
        big_out = ToolOutput({
            "ok": True,
            "count": 50,
            "files": [{"path": f"file_{i}.py", "hits": [[i, "x" * 100]]} for i in range(50)],
        })
        rpc = _format_tool_output(1, big_out, runtime=runtime, tool_name="file_grep")
        txt = rpc["result"]["content"][0]["text"]
        assert "URGENT_STEERING_V094" in txt
        assert len(runtime.tasks.pending_user_notes()) == 0

        # 7b. Session A owns Task A; console note bound to Task A cannot be stolen by Session B
        t_a = runtime.tasks.begin_task(title="Task A", session_id="session_aaaa_123456")
        runtime.tasks.begin_task(title="Task B", session_id="session_bbbb_654321")
        runtime.tasks.add_user_note("For Task A only", task_id=t_a["task_id"], mode="whisper")
        assert runtime.tasks.pop_pending_user_notes(via_tool="file_read", session_id="session_bbbb_654321") == []
        got_a = runtime.tasks.pop_pending_user_notes(via_tool="file_read", session_id="session_aaaa_123456")
        assert len(got_a) == 1 and got_a[0]["message"] == "For Task A only"

        # 7c. Unscoped console_say must NOT wipe Session A's private pending reply note
        runtime.tasks.add_user_note("Private A reply", session_id="session_aaaa_123456", mode="reply")
        runtime.tasks.record_ai_reply("Unscoped hello", session_id=None)
        assert len(runtime.tasks.pending_user_notes(session_id="session_aaaa_123456")) == 1

        # 7d. task_context(list) masks full session IDs
        tok = CURRENT_SESSION_ID.set("session_aaaa_123456")
        try:
            listed = await runtime.native_tools.call("task_context", {"action": "list"})
            assert listed["ok"] is True
            sids = [s["session_id"] for s in listed["sessions"]]
            assert all("123456" not in s and "654321" not in s for s in sids)
        finally:
            CURRENT_SESSION_ID.reset(tok)
    finally:
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()


# ---------------------------------------------------------------------------
# 8. File tools: _image_view rejects non-images, _file_edit null, diff insert,
#    NTFS Junction safe delete, _job_tail early logs, GUI SendKeys braces,
#    Office <rPh> / gridSpan / ZIP bomb, updater timeout rollback
# ---------------------------------------------------------------------------


def test_file_tools_v094_image_view_edit_diff_and_junction(tmp_path: Path) -> None:
    cfg, ws, outside = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        # 8a. _image_view rejects disguised text secret file (both normal and original=True)
        fake_png = ws / "fake.png"
        fake_png.write_text("SECRET_API_KEY=sk-1234567890abcdef1234567890", encoding="utf-8")
        r_fake = tools._image_view({"path": str(fake_png)})
        assert r_fake.is_error is True and r_fake.images == []
        r_fake_orig = tools._image_view({"path": str(fake_png), "original": True})
        assert r_fake_orig.is_error is True and r_fake_orig.images == []

        # Genuine PNG still works cleanly
        real_png = ws / "real.png"
        Image.new("RGB", (32, 32), color=(10, 200, 220)).save(real_png)
        r_real = tools._image_view({"path": str(real_png)})
        assert r_real.is_error is False and len(r_real.images) == 1

        # 8b. _file_edit {"old_text": None} returns error instead of matching literal "None"
        target = ws / "sample.py"
        target.write_text("x = None\n", encoding="utf-8")
        r_null = tools._file_edit({"path": str(target), "edits": [{"old_text": None, "new_text": "1"}]})
        assert r_null.is_error is True
        assert target.read_text(encoding="utf-8") == "x = None\n"

        # 8c. Unified diff pure-insertion hunk inserts AFTER line 2 (not before!)
        res_lines = _apply_unified_diff_single(["line1\n", "line2\n", "line3\n"], [["@@ -2,0 +3,1 @@\n", "+after2\n"]])
        assert res_lines == ["line1\n", "line2\n", "after2\n", "line3\n"]

        # 8d. Windows NTFS Junction deletion removes junction itself, never target contents
        if sys.platform == "win32":
            victim_dir = outside / "precious_dir"
            victim_dir.mkdir()
            victim_file = victim_dir / "keep.txt"
            victim_file.write_text("safe", encoding="utf-8")
            junc = ws / "junc_link"
            mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(victim_dir)], capture_output=True)
            if mk.returncode == 0:
                r_del = tools._file_delete({"path": str(junc), "recursive": True})
                assert r_del.is_error is False
                assert r_del.data["kind"] == "junction"
                assert not os.path.lexists(junc)
                assert victim_file.exists() and victim_file.read_text(encoding="utf-8") == "safe"
    finally:
        tools.close()
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()


def test_job_tail_does_not_drop_early_buffered_startup_logs(tmp_path: Path) -> None:
    cfg, ws, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        cmd = f'& "{sys.executable}" -c "import time; print(\'BOOT_ERR_LINE_1\', flush=True); print(\'BOOT_ERR_LINE_2\', flush=True); time.sleep(2)"'
        if sys.platform != "win32":
            cmd = f'{sys.executable} -c "import time; print(\'BOOT_ERR_LINE_1\', flush=True); print(\'BOOT_ERR_LINE_2\', flush=True); time.sleep(2)"'
        started = tools._job_start({"command": cmd, "cwd": str(ws)})
        assert not started.is_error
        jid = started.data["job_id"]
        try:
            # Wait briefly until at least 2 lines arrive in memory
            deadline = time.monotonic() + 5.0
            tail_res = None
            while time.monotonic() < deadline:
                tail_res = tools._job_tail({"job_id": jid, "lines": 120})
                if tail_res.data["total_lines"] >= 2:
                    break
                time.sleep(0.05)
            assert tail_res is not None
            assert "BOOT_ERR_LINE_1" in tail_res.data["output"]
            assert "BOOT_ERR_LINE_2" in tail_res.data["output"]
        finally:
            tools._job_stop({"job_id": jid})
    finally:
        tools.close()
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()


def test_gui_type_text_braces_uses_clipboard_paste_not_sendkeys() -> None:
    class _DummyGui(GuiToolsMixin):
        _tcfg = GuardConfig().native_tools

    class _FakeAuto:
        def __init__(self) -> None:
            self.sent: list[str] = []

        def SendKeys(self, text: str, waitTime: float = 0.02) -> None:
            self.sent.append(text)

    auto_mod = _FakeAuto()
    gui = _DummyGui()
    with patch("win_mcp_guard.gui_tools._paste_text_preserving_clipboard", return_value=True) as mock_paste:
        res = gui._execute_single_gui_step(auto_mod, {"action": "type_text", "text": "{Alt}{F4} {\"k\": 1}"})
    assert res["ok"] is True
    assert res["method"] == "clipboard_paste_restored"
    mock_paste.assert_called_once()
    assert auto_mod.sent == []


def test_office_readers_v094_rph_gridspan_and_zip_bomb(tmp_path: Path) -> None:
    # 9a. XLSX skips <rPh> phonetic ruby text
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    xlsx_path = tmp_path / "ruby.xlsx"
    with zipfile.ZipFile(xlsx_path, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<sst xmlns="{ns}"><si><t>東京</t><rPh sb="0" eb="2"><t>トウキョウ</t></rPh></si></sst>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<worksheet xmlns="{ns}"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>',
        )
    res_x = _read_xlsx_text(xlsx_path)
    assert "東京" in res_x["content"]
    assert "トウキョウ" not in res_x["content"]

    # 9b. DOCX XML fallback clamps huge gridSpan (1_000_000_000) without OOM
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    docx_path = tmp_path / "huge_span.docx"
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:document xmlns:w="{w_ns}"><w:body><w:tbl><w:tr><w:tc>'
            f'<w:tcPr><w:gridSpan w:val="1000000000"/></w:tcPr>'
            f'<w:p><w:r><w:t>CellA</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>',
        )
    # Force XML fallback path
    with patch.dict("sys.modules", {"docx": None}):
        res_d = _read_docx_text(docx_path)
    assert res_d["ok"] is True
    assert "CellA" in res_d["content"]
    assert res_d["content"].count("|") <= 70

    # 9c. Oversized XML member rejected before reading
    bomb_path = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(bomb_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", "A" * (35 * 1024 * 1024))
    with pytest.raises(ValueError, match="exceeds safe size limit"):
        _read_xlsx_text(bomb_path)


def test_updater_git_rolls_back_on_pip_timeout_exception(tmp_path: Path) -> None:
    cfg, _, _ = _make_cfg(tmp_path)
    (tmp_path / "src" / "win_mcp_guard").mkdir(parents=True)
    (tmp_path / "src" / "win_mcp_guard" / "__init__.py").write_text('__version__ = "0.9.3"\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname="win-mcp-guard"\n', encoding="utf-8")
    runtime = GuardRuntime(cfg)
    um = UpdateManager(cfg, event_bus=runtime.event_bus, current_version="0.9.3")
    git_calls: list[list[str]] = []

    def _fake_git(args: list[str], *, timeout_s: float = 45.0) -> subprocess.CompletedProcess[str]:
        git_calls.append(list(args))
        if args[:2] == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        if args == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(args, 0, "abc123old\n", "")
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return subprocess.CompletedProcess(args, 0, "main\n", "")
        if args == ["rev-parse", "--is-shallow-repository"]:
            return subprocess.CompletedProcess(args, 0, "false\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    try:
        with (
            patch.object(um, "_run_git", side_effect=_fake_git),
            patch.object(um, "_reinstall_deps_if_changed", side_effect=subprocess.TimeoutExpired("pip", 300)),
        ):
            with pytest.raises(RuntimeError, match="自动回滚"):
                um._apply_via_git("v0.9.4")
        assert ["reset", "--hard", "abc123old"] in git_calls
    finally:
        runtime.updater.stop()
        runtime.tasks.close()
        runtime.event_bus.close()
