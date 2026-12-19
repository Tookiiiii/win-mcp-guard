from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from win_mcp_guard.approval import ApprovalManager, ApprovalRequest, ApprovalResult
from win_mcp_guard.config import (
    AuditConfig,
    EverythingToolConfig,
    GuardConfig,
    NativeToolsConfig,
    OAuthConfig,
    PolicyConfig,
    RedactorConfig,
    ServerConfig,
)
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.proxy import GuardRuntime


def _make_cfg(tmp_path: Path, *, inline_spillover_chars: int = 16_000) -> tuple[GuardConfig, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        server=ServerConfig(mode="standalone", listen_host="127.0.0.1", listen_port=18765, console_enabled=True),
        oauth=OAuthConfig(
            enabled=True,
            secrets_file=str(tmp_path / "secrets.local.json"),
            state_dir=str(tmp_path / "state"),
            allow_localhost_no_auth=True,
        ),
        policy=PolicyConfig(
            mode="guarded_workspace",
            default_workspace=str(ws),
            writable_roots=[str(ws)],
        ),
        redactor=RedactorConfig(enabled=True, max_response_chars=120_000, inline_spillover_chars=inline_spillover_chars),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=False,
            enable_browser_tools=False,
            everything=EverythingToolConfig(enabled=True, auto_start_everything=False, fallback_scan_roots=[str(ws)]),
        ),
        audit=AuditConfig(log_path=str(tmp_path / "logs/audit.jsonl")),
    )
    cfg.base_dir = tmp_path
    return cfg, ws


@pytest.mark.asyncio
async def test_continuous_task_workflow_instructions_and_resume(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        # 1. MCP initialize returns continuous-work protocol instructions
        r_init = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        assert r_init.status_code == 200
        init_result = r_init.json()["result"]
        assert "task_report" in init_result.get("instructions", "")
        assert "_console_user_notes" in init_result.get("instructions", "")

        # 2. task_begin works without approval popup even in guarded_workspace
        r_begin = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "task_begin",
                    "arguments": {
                        "title": "重构 OAuth 刷新链路",
                        "goal": "实现刷新令牌轮换并补齐回归测试",
                        "steps": ["排查旧刷新逻辑", "实现原子轮换", "运行 pytest 验收"],
                        "workspace": str(ws),
                    },
                },
            },
        )
        assert r_begin.status_code == 200
        begin_data = json.loads(r_begin.json()["result"]["content"][0]["text"])
        assert begin_data["ok"] is True
        task_id = begin_data["task_id"]
        assert begin_data["progress"]["total"] == 3
        assert begin_data["steps"][0]["status"] == "in_progress"

        # 3. task_report updates step progress, facts, ruled_out, and next_action
        r_rep = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "task_report",
                    "arguments": {
                        "focus": "正在编写原子刷新令牌轮换",
                        "report": "已定位旧逻辑未校验并发重放，准备改用线程锁 + 一次性旧 token 作废。",
                        "step_index": 1,
                        "step_status": "done",
                        "facts": ["oauth_refresh.json 原子落盘正常"],
                        "ruled_out": ["排除了代理超时导致 token 丢失的猜测"],
                        "touched_files": ["src/win_mcp_guard/oauth.py"],
                        "next_action": "修改 refresh_token 校验并加并发单测",
                    },
                },
            },
        )
        assert r_rep.status_code == 200
        rep_data = json.loads(r_rep.json()["result"]["content"][0]["text"])
        assert rep_data["progress"]["done"] == 1

        # 4. machine_profile surfaces active_task continuity hint for fresh chats
        r_prof = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "machine_profile", "arguments": {}}},
        )
        prof_data = json.loads(r_prof.json()["result"]["content"][0]["text"])
        assert prof_data["data"]["guard"]["active_task"]["task_id"] == task_id
        assert "task_context" in prof_data["data"]["guard"]["continuity_hint"]

        # 5. Fresh chat calls task_context(action='resume') and restores lean handoff brief (no duplicate Markdown by default)
        r_res = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "task_context", "arguments": {"action": "resume"}},
            },
        )
        res_data = json.loads(r_res.json()["result"]["content"][0]["text"])
        assert res_data["has_active_task"] is True
        assert res_data["task_id"] == task_id
        assert res_data["title"] == "重构 OAuth 刷新链路"
        assert "oauth_refresh.json 原子落盘正常" in res_data["key_facts"]
        assert "排除了代理超时导致 token 丢失的猜测" in res_data["ruled_out"]
        assert "handoff_prompt" not in res_data

        # 5b. Opt-in include_handoff=True returns Markdown handoff_prompt on demand
        r_res_md = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 50,
                "method": "tools/call",
                "params": {"name": "task_context", "arguments": {"action": "resume", "include_handoff": True}},
            },
        )
        res_md_data = json.loads(r_res_md.json()["result"]["content"][0]["text"])
        assert "重构 OAuth 刷新链路" in res_md_data["handoff_prompt"]

        # 6. Checkpoint & complete
        r_chk = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "task_context", "arguments": {"action": "checkpoint", "summary": "准备收尾"}},
            },
        )
        chk_data = json.loads(r_chk.json()["result"]["content"][0]["text"])
        assert chk_data["ok"] is True
        assert Path(chk_data["handoff_file"]).is_file()

        r_done = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "task_context", "arguments": {"action": "complete", "summary": "全部验收通过"}},
            },
        )
        done_data = json.loads(r_done.json()["result"]["content"][0]["text"])
        assert done_data["ok"] is True
        assert done_data["task"]["status"] == "completed"


@pytest.mark.asyncio
async def test_context_spillover_scrubs_and_stays_readable(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path, inline_spillover_chars=1500)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    big_file = ws / "huge_log.txt"
    fake_secret = "ghp_" + "1234567890abcdefghijklmnopQRSTUV"
    lines = [f"line-{i:04d}: sample diagnostic payload " + ("x" * 60) for i in range(1, 140)]
    lines[70] = f"line-0071: token={fake_secret} middle-needle-marker"
    big_file.write_text("\n".join(lines), encoding="utf-8")

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        r_read = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "file_read", "arguments": {"path": str(big_file)}},
            },
        )
        assert r_read.status_code == 200
        body = r_read.json()["result"]["content"][0]["text"]
        assert "WinMCP Guard Context Saver" in body
        assert fake_secret not in body
        assert len(body) < 3000

        spill_files = list(runtime.tasks.spillover_dir.glob("*.txt"))
        assert len(spill_files) == 1
        spilled_text = spill_files[0].read_text(encoding="utf-8")
        assert fake_secret not in spilled_text
        assert "[REDACTED:GITHUB_TOKEN]" in spilled_text
        assert "middle-needle-marker" in spilled_text


@pytest.mark.asyncio
async def test_console_security_steering_and_synced_approval(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    target_file = ws / "delete_me.txt"
    target_file.write_text("temp", encoding="utf-8")

    # Slow desktop handler that blocks until cancelled so web console can win the race
    async def slow_handler(_req: ApprovalRequest) -> ApprovalResult:
        await asyncio.sleep(30)
        return ApprovalResult(outcome="timeout", comment="slow")

    approval_mgr = ApprovalManager(timeout_s=20, handler=slow_handler)
    runtime = GuardRuntime(cfg, approval_manager=approval_mgr)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        # 1. Localhost-only triple-lock security checks
        r_no_auth = await client.get("/api/local/state")
        assert r_no_auth.status_code == 401

        r_cf = await client.get(
            "/api/local/state",
            headers={"X-Guard-Local-Token": runtime.local_ui_token, "CF-Ray": "fake-tunnel-ray"},
        )
        assert r_cf.status_code == 403

        r_bad_host = await client.get(
            "/ui",
            params={"token": runtime.local_ui_token},
            headers={"Host": "lsm.example.com"},
        )
        assert r_bad_host.status_code == 403

        # 2. Valid ?token exchanges into HttpOnly cookie and serves console HTML
        r_login = await client.get("/ui", params={"token": runtime.local_ui_token}, follow_redirects=False)
        assert r_login.status_code == 302
        assert "wmg_console_session" in r_login.cookies
        r_page = await client.get("/ui")
        assert r_page.status_code == 200
        assert "WinMCP Guard" in r_page.text

        # 3. Local token is automatically registered in redactor so AI can never exfiltrate it
        scrubbed, rep = runtime.redactor.scrub_text(f"leak={runtime.local_ui_token}")
        assert runtime.local_ui_token not in scrubbed
        assert rep.redacted_count >= 1

        # 4. Steering note queued from console gets delivered on the very next MCP tool call
        r_steer = await client.post(
            "/api/local/steering",
            json={"text": "先别动配置文件，只检查日志！", "create_task_if_empty": True},
        )
        assert r_steer.status_code == 200
        assert r_steer.json()["note"]["delivered"] is False

        r_list = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "file_list", "arguments": {"path": str(ws)}}},
        )
        assert r_list.status_code == 200
        tool_payload = json.loads(r_list.json()["result"]["content"][0]["text"])
        assert "_console_user_notes" in tool_payload
        assert tool_payload["_console_user_notes"]["notes"][0]["message"] == "先别动配置文件，只检查日志！"

        # Subsequent call should NOT duplicate the delivered note
        r_list2 = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "file_list", "arguments": {"path": str(ws)}}},
        )
        tool_payload2 = json.loads(r_list2.json()["result"]["content"][0]["text"])
        assert "_console_user_notes" not in tool_payload2

        # 5. Synced web console approval resolves a pending file_delete MCP call
        delete_task = asyncio.create_task(
            client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {"name": "file_delete", "arguments": {"path": str(target_file)}},
                },
            )
        )

        req_id = None
        for _ in range(30):
            st = (await client.get("/api/local/state")).json()
            pending = st["guard"]["pending_approvals"]
            if pending:
                req_id = pending[0]["request_id"]
                break
            await asyncio.sleep(0.05)
        assert req_id is not None

        r_approve = await client.post(
            f"/api/local/approvals/{req_id}",
            json={"outcome": "allow_once", "comment": "Approved in test console"},
        )
        assert r_approve.status_code == 200

        del_resp = await delete_task
        assert del_resp.status_code == 200
        assert del_resp.json()["result"]["isError"] is False
        assert not target_file.exists()


@pytest.mark.asyncio
async def test_auto_stop_intent_locks_execution_and_forces_console_reply(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        hdr = {"X-Guard-Local-Token": runtime.local_ui_token}

        # 1. User types stop-intent message from desktop console ("停下来任务给我讲个笑话")
        r_stop = await client.post(
            "/api/local/steering",
            headers=hdr,
            json={"text": "停下来任务给我讲个笑话", "mode": "auto", "create_task_if_empty": True},
        )
        assert r_stop.status_code == 200
        stop_json = r_stop.json()
        assert stop_json["note"]["mode"] == "pause"
        assert stop_json["control"]["ai_paused"] is True

        # 2. If web AI tries to keep running file_write, WinMCP Guard HARD-BLOCKS it before execution!
        sneaky_file = ws / "should_not_exist.txt"
        r_blocked = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": str(sneaky_file), "content": "ignored"}},
            },
        )
        assert r_blocked.status_code == 200
        assert r_blocked.json()["result"]["isError"] is True
        block_text = r_blocked.json()["result"]["content"][0]["text"]
        assert "USER PAUSED TASK" in block_text
        assert "停下来任务给我讲个笑话" in block_text
        assert not sneaky_file.exists()

        # 3. AI responds directly in the desktop console via console_say (always allowed even while paused)
        r_say = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "console_say",
                    "arguments": {"message": "好嘞先停手！程序员去买西瓜：看到西红柿买俩，于是带回两个西瓜。"},
                },
            },
        )
        assert r_say.status_code == 200
        assert r_say.json()["result"]["isError"] is False
        say_data = json.loads(r_say.json()["result"]["content"][0]["text"])
        assert say_data["ok"] is True
        assert say_data["ai_paused"] is True
        assert say_data["answered_user_messages"] >= 1

        # Verify the chat bubble is persisted in console state
        st = (await client.get("/api/local/state", headers=hdr)).json()
        entries = st["active_task"]["entries"]
        assert any(e["kind"] == "ai_reply" and "两个西瓜" in e["message"] for e in entries)

        # 4. Execution tools stay LOCKED even after console_say until user explicitly clicks Resume
        r_still_locked = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": str(sneaky_file), "content": "still blocked"}},
            },
        )
        assert r_still_locked.json()["result"]["isError"] is True
        assert not sneaky_file.exists()

        # 5. User clicks Resume -> execution unlocks cleanly
        r_resume = await client.post("/api/local/pause", headers=hdr, json={"paused": False})
        assert r_resume.status_code == 200
        assert r_resume.json()["control"]["ai_paused"] is False

        r_ok = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": str(sneaky_file), "content": "now allowed"}},
            },
        )
        assert r_ok.json()["result"]["isError"] is False
        assert sneaky_file.read_text(encoding="utf-8") == "now allowed"


@pytest.mark.asyncio
async def test_reply_required_gate_unlocks_after_console_say_and_periodic_nudge(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        hdr = {"X-Guard-Local-Token": runtime.local_ui_token}

        # Normal conversational question -> mode='reply' (not full pause)
        r_msg = await client.post(
            "/api/local/steering",
            headers=hdr,
            json={"text": "现在排查到哪个文件了？", "mode": "auto", "create_task_if_empty": True},
        )
        assert r_msg.status_code == 200
        assert r_msg.json()["note"]["mode"] == "reply"
        assert r_msg.json()["control"]["ai_paused"] is False

        # Next execution tool is paused once to force AI to answer in console
        r_gate = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "file_list", "arguments": {"path": str(ws)}}},
        )
        assert r_gate.json()["result"]["isError"] is True
        assert "LIVE USER MESSAGE" in r_gate.json()["result"]["content"][0]["text"]
        assert "现在排查到哪个文件了？" in r_gate.json()["result"]["content"][0]["text"]

        # AI answers via console_say -> reply-gate automatically unlocks!
        r_reply = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "console_say", "arguments": {"message": "刚查完目录，准备看配置。"}}},
        )
        assert r_reply.json()["result"]["isError"] is False
        assert json.loads(r_reply.json()["result"]["content"][0]["text"])["ai_paused"] is False

        # Now run N consecutive silent file_list calls (cooldown disabled to assert exact count threshold)
        runtime.tasks._nudge_cooldown_s = 0.0
        nudge_interval = runtime.tasks._nudge_interval
        for idx in range(1, nudge_interval + 1):
            r_call = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 10 + idx, "method": "tools/call", "params": {"name": "file_list", "arguments": {"path": str(ws)}}},
            )
            assert r_call.json()["result"]["isError"] is False
            payload = json.loads(r_call.json()["result"]["content"][0]["text"])
            if idx < nudge_interval:
                assert "_live_console_nudge" not in payload
            else:
                assert "_live_console_nudge" in payload
                assert "console_say" in payload["_live_console_nudge"]

        # Calling console_say resets the silent streak back to 0
        await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "console_say", "arguments": {"message": "汇报一下进展！"}}},
        )
        r_after = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "file_list", "arguments": {"path": str(ws)}}},
        )
        assert "_live_console_nudge" not in json.loads(r_after.json()["result"]["content"][0]["text"])


@pytest.mark.asyncio
async def test_speed_optimizations_batch_file_read_and_large_write_bypass(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    (ws / "a.txt").write_text("alpha-content", encoding="utf-8")
    (ws / "b.txt").write_text("beta-content", encoding="utf-8")
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        hdr = {"X-Guard-Local-Token": runtime.local_ui_token}

        # 1. Batch file_read reads multiple files in 1 round-trip
        r_batch = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "file_read", "arguments": {"paths": [str(ws / "a.txt"), str(ws / "b.txt")]}},
            },
        )
        assert r_batch.status_code == 200
        batch_data = json.loads(r_batch.json()["result"]["content"][0]["text"])
        assert batch_data["ok"] is True
        assert batch_data["count"] == 2
        assert "alpha-content" in batch_data["files"][0]["content"]
        assert "beta-content" in batch_data["files"][1]["content"]

        # 2. Batch file_read MUST still block any forbidden path in the list
        r_forbid = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "file_read",
                    "arguments": {"paths": [str(ws / "a.txt"), r"C:\Users\demo\.ssh\id_rsa"]},
                },
            },
        )
        assert r_forbid.json()["result"]["isError"] is True
        assert "DENIED" in r_forbid.json()["result"]["content"][0]["text"]

        # 3. Non-pause reply question lets a large file_write (>=2000 chars) finish cleanly, then gates the next call
        await client.post(
            "/api/local/steering",
            headers=hdr,
            json={"text": "进度怎么样了？", "mode": "auto", "create_task_if_empty": True},
        )
        big_doc = ws / "big_draft.md"
        r_big = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": str(big_doc), "content": "X" * 2600}},
            },
        )
        assert r_big.json()["result"]["isError"] is False
        assert big_doc.is_file() and len(big_doc.read_text(encoding="utf-8")) == 2600
        big_payload = json.loads(r_big.json()["result"]["content"][0]["text"])
        assert "_console_reply_needed_next" in big_payload

        # The very next normal tool call is still gated until AI calls console_say
        r_next = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "file_list", "arguments": {"path": str(ws)}}},
        )
        assert r_next.json()["result"]["isError"] is True
        assert "LIVE USER MESSAGE" in r_next.json()["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_custom_instructions_task_cleanup_and_cyan_star_icon_assets(tmp_path: Path) -> None:
    cfg, _ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        hdr = {"X-Guard-Local-Token": runtime.local_ui_token}

        # 1. Editable global instructions persist and flow directly into MCP initialize.instructions
        custom_rule = "全局规则：回答简洁活泼，所有新脚本默认使用 Python 3.13 类型注解。"
        r_save = await client.post("/api/local/instructions", headers=hdr, json={"text": custom_rule})
        assert r_save.status_code == 200
        assert r_save.json()["is_custom_prompt"] is True

        r_init = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        assert custom_rule in r_init.json()["result"]["instructions"]

        r_reset = await client.post("/api/local/instructions", headers=hdr, json={"reset": True})
        assert r_reset.status_code == 200
        assert r_reset.json()["is_custom_prompt"] is False

        # 2. Clear completed tasks keeps active task intact
        t_done = runtime.tasks.begin_task(title="旧已完成任务")
        runtime.tasks.complete_task(task_id=t_done["task_id"])
        t_active = runtime.tasks.begin_task(title="当前进行中任务")

        r_clear = await client.delete("/api/local/tasks?status=completed", headers=hdr)
        assert r_clear.status_code == 200
        assert r_clear.json()["removed"] == 1
        remaining_ids = [t["task_id"] for t in r_clear.json()["tasks"]]
        assert t_active["task_id"] in remaining_ids
        assert t_done["task_id"] not in remaining_ids

        # 3. Cyan 4-point star ICO & PNG assets serve valid binaries and block tunnel proxy headers on /ui/icon.png
        r_ico = await client.get("/favicon.ico")
        assert r_ico.status_code == 200
        assert r_ico.content[:4] == b"\x00\x00\x01\x00"

        r_png = await client.get("/ui/icon.png")
        assert r_png.status_code == 200
        assert r_png.content[:8] == b"\x89PNG\r\n\x1a\n"

        r_png_cf = await client.get("/ui/icon.png", headers={"CF-Ray": "external-proxy"})
        assert r_png_cf.status_code == 403


