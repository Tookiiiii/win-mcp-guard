from __future__ import annotations

import asyncio
import json

import pytest

from tests.platform.app import GuardHarness
from tests.platform.fs import make_config
from win_mcp_guard.config import PolicyRule
from win_mcp_guard.tool_specs import spec_for

pytestmark = pytest.mark.core


async def test_console_token_and_state(tmp_path):
    async with GuardHarness(tmp_path) as h:
        no_token = await h.client.get("/api/local/state")
        assert no_token.status_code == 401
        exchanged = await h.client.post("/api/local/session", json={"token": h.runtime.local_ui_token})
        assert exchanged.status_code == 200
        state = await h.client.get("/api/local/state")
        assert state.status_code == 200
        guard = state.json()["guard"]
        assert guard["gates_enabled"] is True
        assert guard["writable_roots"] == []
        assert guard["session_writable_roots"] == []
        ui = await h.client.get("/ui")
        assert ui.status_code == 200
        assert "极速 Turbo" in ui.text
        assert "confirm: outcome" in ui.text
        switched = await h.console_post("/api/local/mode", {"mode": "turbo"})
        assert switched.status_code == 200
        assert switched.json()["guard"]["policy_mode"] == "turbo"
        assert (await h.state())["guard"]["policy_mode"] == "turbo"


async def test_four_modes_and_approval_mode(tmp_path):
    async with GuardHarness(tmp_path) as h:
        assert (await h.console_post("/api/local/mode", {"mode": "strict_readonly"})).status_code == 200
        listed = await h.rpc("tools/list")
        names = {tool["name"] for tool in listed["body"]["result"]["tools"]}
        assert len(names) == 8
        assert "write_file" not in names
        denied = await h.call("write_file", {"Path": "x.txt", "Content": "x"})
        assert denied["data"]["code"] == "UNKNOWN_TOOL"

        assert (await h.console_post("/api/local/mode", {"mode": "approval_all"})).status_code == 200
        pending = await h.call("write_file", {"Path": "approved.txt", "Content": "x"})
        assert pending["data"]["code"] == "APPROVAL_REQUIRED"
        approval_id = pending["data"]["approval_id"]
        resolved = await h.console_post(f"/api/local/approvals/{approval_id}", {"outcome": "allow_once", "confirm": "CONFIRM"})
        assert resolved.status_code == 200
        accepted = await h.call("write_file", {"Path": "approved.txt", "Content": "x"})
        assert not accepted["is_error"]
        assert (h.workspace / "approved.txt").read_text(encoding="utf-8") == "x"

        assert (await h.console_post("/api/local/mode", {"mode": "turbo"})).status_code == 200
        turbo = await h.call("run_command", {"CommandLine": "Write-Output turbo"})
        assert not turbo["is_error"]


async def test_kill_switch_stops_tunnel(tmp_path):
    class FakeTunnel:
        stopped = False

        def stop(self) -> None:
            self.stopped = True

    async with GuardHarness(tmp_path) as h:
        fake = FakeTunnel()
        h.runtime.tunnel = fake
        h.runtime.engage_kill_switch("test")
        assert fake.stopped is True


async def test_read_only_closes_browser_pack(tmp_path):
    class FakeBrowser:
        closed = False

        async def close(self) -> None:
            self.closed = True

    async with GuardHarness(tmp_path, mode="guarded_workspace") as h:
        fake = FakeBrowser()
        h.toolset.browser = fake
        assert (await h.console_post("/api/local/mode", {"mode": "strict_readonly"})).status_code == 200
        assert fake.closed is True
        assert h.toolset.browser is None


async def test_approval_confirm_matrix(tmp_path):
    async with GuardHarness(tmp_path, mode="approval_all") as h:
        headers = {**h.console_headers(), "x-guard-session": h.session_id}
        pending = await h.call("write_file", {"Path": "confirm.txt", "Content": "x"})
        approval_id = pending["data"]["approval_id"]
        path = f"/api/local/approvals/{approval_id}"
        missing = await h.client.post(path, headers=headers, json={"outcome": "allow_once"})
        assert missing.status_code == 409
        still_pending = await h.client.get("/api/local/approvals", headers=headers)
        assert any(item["approval_id"] == approval_id for item in still_pending.json()["pending"])
        accepted = await h.client.post(path, headers=headers, json={"outcome": "allow_once", "confirm": "confirm"})
        assert accepted.status_code == 200
        denied_ticket = await h.call("write_file", {"Path": "deny.txt", "Content": "x"})
        denied = await h.client.post(
            f"/api/local/approvals/{denied_ticket['data']['approval_id']}",
            headers=headers,
            json={"outcome": "deny"},
        )
        assert denied.status_code == 200


async def test_read_only_hides_optional_packs_after_switch(tmp_path):
    config = make_config(tmp_path, mode="guarded_workspace")
    config.windows.python = True
    async with GuardHarness(tmp_path, config=config) as h:
        listed = await h.rpc("tools/list")
        assert "run_python" in {tool["name"] for tool in listed["body"]["result"]["tools"]}
        assert (await h.console_post("/api/local/mode", {"mode": "strict_readonly"})).status_code == 200
        listed = await h.rpc("tools/list")
        names = {tool["name"] for tool in listed["body"]["result"]["tools"]}
        assert len(names) == 8
        assert "run_python" not in names
        denied = await h.call("run_python", {"Code": "print('BYPASS')"})
        assert denied["data"]["code"] == "UNKNOWN_TOOL"
        assert h.runtime.policy.evaluate("run_python", {"Code": "print(1)"}, spec_for("run_python")).effect == "deny"
        assert (await h.console_post("/api/local/mode", {"mode": "guarded_workspace"})).status_code == 200
        listed = await h.rpc("tools/list")
        assert "run_python" in {tool["name"] for tool in listed["body"]["result"]["tools"]}


async def test_blocking_approval_executes_without_retry(tmp_path):
    config = make_config(tmp_path, mode="approval_all")
    config.agent.approval_wait_s = 5
    async with GuardHarness(tmp_path, config=config) as h:
        pending_call = asyncio.create_task(h.call("write_file", {"Path": "blocking.txt", "Content": "ok"}))
        await asyncio.sleep(0.3)
        approvals = (await h.console_get("/api/local/approvals")).json()["pending"]
        assert len(approvals) == 1
        resolved = await h.console_post(
            f"/api/local/approvals/{approvals[0]['approval_id']}",
            {"outcome": "allow_once", "confirm": "CONFIRM"},
        )
        assert resolved.status_code == 200
        result = await pending_call
        assert not result["is_error"]
        assert (h.workspace / "blocking.txt").read_text(encoding="utf-8") == "ok"


@pytest.mark.parametrize("close_before_resume", [False, True])
async def test_task_can_resume_from_another_session(tmp_path, close_before_resume):
    async with GuardHarness(tmp_path) as h:
        begun = await h.call("task_begin", {"Title": "cross window", "Goal": "finish report", "Steps": ["Collect", "Publish"]})
        task_id = begun["data"]["task"]["task_id"]
        await h.call("task_report", {"TaskId": task_id, "StepIndex": 0, "Progress": "collected", "Facts": ["source checked"]})
        first_headers = h.headers(session=True)
        handoff_path = h.runtime.state_dir / "tasks" / "handoffs" / f"{task_id}.md"
        if close_before_resume:
            closed = await h.client.delete("/mcp", headers=first_headers)
            assert closed.status_code == 200
            assert "source checked" in handoff_path.read_text(encoding="utf-8")
        second = await h.client.post(
            "/mcp",
            headers=h.headers(),
            json={"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        )
        second_headers = {**h.headers(), "mcp-session-id": second.headers["mcp-session-id"]}

        async def call(headers, name, **arguments):
            response = await h.client.post(
                "/mcp", headers=headers,
                json={"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            )
            return json.loads(response.json()["result"]["content"][0]["text"])

        blocked = await call(second_headers, "task_report", TaskId=task_id, Progress="not yet resumed")
        assert blocked["code"] == "TASK_NOT_FOUND"
        if close_before_resume:
            local_headers = {**h.console_headers(), "x-guard-session": first_headers["mcp-session-id"]}
            state = await h.client.get("/api/local/state", headers=local_headers)
            assert task_id in [task["task_id"] for task in state.json()["tasks"]]
            assert state.json()["session_id"] == second.headers["mcp-session-id"]
            stale_pause = await h.client.post("/api/local/pause", headers=local_headers, json={"paused": True})
            assert stale_pause.status_code == 409
            assert not (await h.state())["control"]["ai_paused"]
        resumed = await call(second_headers, "task_context", TaskId=task_id, Action="resume")
        assert "source checked" in resumed["handoff"]
        assert resumed["task"]["steps"][0]["status"] == "done"
        rejected = await call(first_headers, "task_report", TaskId=task_id, Progress="stale update")
        assert rejected["code"] == "TASK_NOT_FOUND"
        assert (await h.client.delete("/mcp", headers=first_headers)).status_code == 200
        reported = await call(second_headers, "task_report", TaskId=task_id, StepIndex=1, Progress="published")
        assert reported["task"]["task_id"] == task_id
        assert reported["task"]["progress"] == "published"
        assert "published" in handoff_path.read_text(encoding="utf-8")
        checkpoint = await call(second_headers, "task_context", TaskId=task_id, Action="checkpoint")
        assert checkpoint["task"]["task_id"] == task_id
        assert checkpoint["handoff_path"] == str(handoff_path)
        completed = await call(second_headers, "task_context", TaskId=task_id, Action="complete")
        assert completed["task"]["status"] == "completed"


async def test_console_can_recover_task_after_restart(tmp_path):
    config = make_config(tmp_path)
    async with GuardHarness(tmp_path, config=config) as h:
        begun = await h.call("task_begin", {"Title": "Restart handoff", "Goal": "Preserve task"})
        task_id = begun["data"]["task"]["task_id"]

    async with GuardHarness(tmp_path, config=config) as h:
        assert not (await h.call("task_context", {"Action": "list"}))["data"]["tasks"]
        assert (await h.state())["tasks"][0]["task_id"] == task_id
        selected = await h.console_post(f"/api/local/tasks/{task_id}/select")
        assert 'Action="resume"' in selected.json()["handoff_prompt"]
        checkpoint = await h.call("task_context", {"Action": "checkpoint", "TaskId": task_id})
        assert checkpoint["data"]["task"]["task_id"] == task_id


async def test_guard_state_inside_workspace_is_not_readable(tmp_path):
    config = make_config(tmp_path)
    config.oauth.state_dir = "workspace/state"
    async with GuardHarness(tmp_path, config=config) as h:
        await h.call("task_begin", {"Title": "secret task", "Goal": "hidden"})
        leaked = await h.call("read_file", {"Path": "state/tasks/tasks_state.json"})
        assert leaked["is_error"]
        assert leaked["data"]["code"] == "DENIED"


async def test_permanent_writable_roots(tmp_path):
    granted = tmp_path / "permanent"
    granted.mkdir()
    config = make_config(tmp_path, writable_roots=[str(granted)])
    async with GuardHarness(tmp_path, config=config) as h:
        assert (await h.state())["guard"]["writable_roots"] == [str(granted)]
        written = await h.call("write_file", {"Path": str(granted / "permanent.txt"), "Content": "ok"})
        assert not written["is_error"]


@pytest.mark.parametrize("permanent_grant", [False, True])
async def test_turbo_keeps_system_directory_write_approval(tmp_path, permanent_grant):
    root = tmp_path / "system"
    root.mkdir()
    config = make_config(tmp_path, mode="turbo", system_write_protected_roots=["system"])
    if permanent_grant:
        config.policy.writable_roots = [str(root)]
    config.policy.rules = [PolicyRule(action="edit", resource="*", effect="allow")]

    async with GuardHarness(tmp_path, config=config) as h:
        grant = await h.console_post("/api/local/directories", {"path": str(root)})
        assert grant.status_code == 400
        assert (await h.state())["guard"]["session_writable_roots"] == []

        target = root / "protected.txt"
        args = {"Path": str(target), "Content": "approved"}
        pending = await h.call("write_file", args)
        assert pending["data"]["code"] == "APPROVAL_REQUIRED"
        assert pending["data"]["risk"] == "critical"
        assert not target.exists()
        approval_id = pending["data"]["approval_id"]
        approvals = (await h.console_get("/api/local/approvals")).json()["pending"]
        assert next(item for item in approvals if item["approval_id"] == approval_id)["grant_dir_candidate"] is None

        url = f"/api/local/approvals/{approval_id}"
        assert (await h.console_post(url, {"outcome": "allow_once"})).status_code == 409
        assert (await h.console_post(url, {"outcome": "allow_once", "confirm": "CONFIRM"})).status_code == 200
        assert not (await h.call("write_file", args))["is_error"]
        assert target.read_text(encoding="utf-8") == "approved"


async def test_approval_can_grant_directory(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    async with GuardHarness(tmp_path) as h:
        pending = await h.call("write_file", {"Path": str(outside / "a.txt"), "Content": "x"})
        assert pending["data"]["code"] == "APPROVAL_REQUIRED"
        approval_id = pending["data"]["approval_id"]
        state = await h.state()
        card = next(item for item in state["guard"]["pending_approvals"] if item["approval_id"] == approval_id)
        assert card["grant_dir_candidate"] == str(outside)
        resolved = await h.console_post(
            f"/api/local/approvals/{approval_id}",
            {"outcome": "allow_dir_session", "confirm": "CONFIRM"},
        )
        assert resolved.status_code == 200
        assert resolved.json()["grant_error"] is None
        written = await h.call("write_file", {"Path": str(outside / "b.txt"), "Content": "ok"})
        assert not written["is_error"]


async def test_session_directory_grant(tmp_path):
    async with GuardHarness(tmp_path) as h:
        granted = tmp_path / "granted"
        granted.mkdir()
        response = await h.console_post("/api/local/directories", {"path": str(granted)})
        assert response.status_code == 200
        assert str(granted) in response.json()["guard"]["session_writable_roots"]
        written = await h.call("write_file", {"Path": str(granted / "outside.txt"), "Content": "ok"})
        assert not written["is_error"]
        assert (granted / "outside.txt").read_text(encoding="utf-8") == "ok"
        removed = await h.client.delete("/api/local/directories", params={"path": str(granted)}, headers=h.console_headers())
        assert removed.status_code == 200
        assert removed.json()["guard"]["session_writable_roots"] == []


async def test_reply_and_pause_gates(tmp_path):
    async with GuardHarness(tmp_path) as h:
        assert (await h.console_post("/api/local/steering", {"text": "answer me", "mode": "reply"})).status_code == 200
        blocked = await h.call("write_file", {"Path": "x.txt", "Content": "x"})
        assert blocked["is_error"]
        assert "LIVE_CONSOLE_REPLY_REQUIRED" in blocked["result"]["content"][0]["text"]
        said = await h.call("console_say", {"Text": "ok"})
        assert not said["is_error"]
        after = await h.call("write_file", {"Path": "x.txt", "Content": "x"})
        assert not after["is_error"]

        assert (await h.console_post("/api/local/pause", {"paused": True})).status_code == 200
        paused = await h.call("write_file", {"Path": "y.txt", "Content": "x"})
        assert "USER_PAUSED_TASK" in paused["result"]["content"][0]["text"]
        still_paused = await h.call("console_say", {"Text": "still here"})
        assert not still_paused["is_error"]
        assert (await h.state())["control"]["ai_paused"] is True
        await h.console_post("/api/local/pause", {"paused": False})
        resumed = await h.call("write_file", {"Path": "y.txt", "Content": "x"})
        assert not resumed["is_error"]


async def test_approval_api_survives_console_disabled(tmp_path):
    async with GuardHarness(tmp_path, console=False) as h:
        response = await h.console_get("/api/local/approvals")
        assert response.status_code == 200
        assert response.json()["pending"] == []


async def test_disabled_task_tools_return_409(tmp_path):
    async with GuardHarness(tmp_path, task_tools=False) as h:
        assert (await h.state())["guard"]["gates_enabled"] is False
        assert (await h.console_post("/api/local/pause", {"paused": True})).status_code == 409
        assert (await h.console_post("/api/local/steering", {"text": "x", "mode": "reply"})).status_code == 409
        assert "console_say" not in [schema["name"] for schema in h.toolset.tool_schemas()]


async def test_console_origin_and_proxy_headers(tmp_path):
    async with GuardHarness(tmp_path) as h:
        bad_origin = await h.client.post(
            "/api/local/pause",
            headers={**h.console_headers(), "origin": "https://evil.example"},
            json={"paused": True},
        )
        assert bad_origin.status_code == 403
        cross_site = await h.client.post(
            "/api/local/pause",
            headers={**h.console_headers(), "sec-fetch-site": "cross-site"},
            json={"paused": True},
        )
        assert cross_site.status_code == 403
        proxied = await h.client.get("/api/local/state", headers={**h.console_headers(), "cf-connecting-ip": "1.2.3.4"})
        assert proxied.status_code == 403
