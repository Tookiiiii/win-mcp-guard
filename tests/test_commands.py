from __future__ import annotations

import asyncio
import shutil
import threading

import pytest

from tests.platform.app import FakeClock, GuardHarness
from tests.platform.fs import make_config

pytestmark = [pytest.mark.core, pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh is required")]


async def test_run_command_and_task_limit(tmp_path):
    cfg = make_config(tmp_path)
    cfg.agent.max_concurrent_jobs = 1
    cfg.agent.command_timeout_s = 1
    async with GuardHarness(tmp_path, config=cfg) as h:
        result = await h.call("run_command", {"CommandLine": "Write-Output hello"})
        assert not result["is_error"], result
        assert "hello" in result["data"]["stdout"]
        log_dir = h.workspace / ".winmcp-spill" / "jobs"
        assert not (log_dir / f"{result['data']['task_id']}.stdout.log").exists()
        assert not (log_dir / f"{result['data']['task_id']}.stderr.log").exists()

        background = await h.call("run_command", {"CommandLine": "Start-Sleep -Seconds 2; Write-Output done", "Background": True})
        assert not background["is_error"], background
        task_id = background["data"]["task_id"]
        second = await h.call("run_command", {"CommandLine": "Write-Output nope", "Background": True})
        assert second["data"]["code"] == "TASK_LIMIT"
        listed = await h.call("manage_task", {"Action": "list"})
        assert any(item["task_id"] == task_id for item in listed["data"]["tasks"])
        killed = await h.call("manage_task", {"Action": "kill", "TaskId": task_id})
        assert killed["data"]["task"]["status"] in {"killed", "completed"}


async def test_run_command_fails_closed_without_pwsh(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    cfg.agent.allow_windows_powershell_5_1 = False
    monkeypatch.setattr("win_mcp_guard.process_utils.shutil.which", lambda name: None)
    async with GuardHarness(tmp_path, config=cfg) as h:
        result = await h.call("run_command", {"CommandLine": "Write-Output nope"})
        assert result["is_error"]
        assert result["data"]["code"] == "NOT_FOUND"


async def test_foreground_promotes_after_soft_timeout(tmp_path):
    cfg = make_config(tmp_path)
    cfg.agent.command_timeout_s = 1
    async with GuardHarness(tmp_path, config=cfg) as h:
        result = await h.call(
            "run_command",
            {"CommandLine": "Start-Sleep -Seconds 2; Write-Output done", "WaitMsBeforeAsync": 500},
        )
        assert not result["is_error"], result
        assert result["data"].get("promoted") is True
        task_id = result["data"]["task_id"]
        status = await h.call("manage_task", {"Action": "status", "TaskId": task_id})
        assert status["data"]["status"] in {"running", "completed"}
        await h.call("manage_task", {"Action": "kill", "TaskId": task_id})


@pytest.mark.parametrize("background", [True, False])
async def test_concurrent_commands_respect_one_background_slot(tmp_path, background):
    config = make_config(tmp_path, max_concurrent_jobs=1)
    async with GuardHarness(tmp_path, config=config) as h:
        arguments = {"CommandLine": "Start-Sleep -Seconds 20", "Background": background, "WaitMsBeforeAsync": 500}
        results = await asyncio.gather(h.call("run_command", arguments), h.call("run_command", arguments))
        allowed = [result for result in results if not result["is_error"]]
        denied = [result for result in results if result["is_error"]]
        assert len(allowed) == len(denied) == 1, results
        assert denied[0]["data"]["code"] == "TASK_LIMIT"
        rows = (await h.console_get("/api/local/jobs")).json()["jobs"]
        assert [row["task_id"] for row in rows if row["status"] == "running"] == [allowed[0]["data"]["task_id"]]


async def test_approval_and_foreground_share_wait_budget(tmp_path):
    cfg = make_config(tmp_path, mode="approval_all", command_timeout_s=3, approval_wait_s=5)
    clock = FakeClock()
    async with GuardHarness(tmp_path, config=cfg, clock=clock) as h:
        request = asyncio.create_task(h.call("run_command", {"CommandLine": "Start-Sleep -Seconds 12"}))
        try:
            async with asyncio.timeout(2):
                while True:
                    approvals = (await h.console_get("/api/local/approvals")).json()["pending"]
                    if approvals:
                        break
                    await asyncio.sleep(0.02)
            clock.advance(2.9)
            approved = await h.console_post(
                f"/api/local/approvals/{approvals[0]['approval_id']}", {"outcome": "allow_once", "confirm": "CONFIRM"},
            )
            assert approved.status_code == 200
            result = await asyncio.wait_for(request, timeout=2)
            assert result["data"]["promoted"] is True
        finally:
            if not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)


async def test_unapproved_command_returns_ticket_at_budget(tmp_path):
    cfg = make_config(tmp_path, mode="approval_all", command_timeout_s=1, approval_wait_s=5)
    async with GuardHarness(tmp_path, config=cfg) as h:
        result = await asyncio.wait_for(h.call("run_command", {"CommandLine": "Set-Content waiting.txt executed"}), timeout=2.5)
        assert result["data"]["code"] == "APPROVAL_REQUIRED"
        assert not (h.workspace / "waiting.txt").exists()
        assert (await h.console_get("/api/local/jobs")).json()["jobs"] == []
        approval_id = result["data"]["approval_id"]
        approved = await h.console_post(f"/api/local/approvals/{approval_id}", {"outcome": "allow_once", "confirm": "CONFIRM"})
        assert approved.status_code == 200
        retried = await h.call("run_command", {"CommandLine": "Set-Content waiting.txt executed"})
        assert not retried["is_error"] and retried["data"]["exit_code"] == 0, retried
        assert (h.workspace / "waiting.txt").read_text(encoding="utf-8").strip() == "executed"


async def test_local_stop_of_one_job_works_while_paused_and_readonly(tmp_path):
    async with GuardHarness(tmp_path) as h:
        arguments = {"CommandLine": "Start-Sleep -Seconds 20", "Background": True}
        first = (await h.call("run_command", arguments))["data"]["task_id"]
        second = (await h.call("run_command", arguments))["data"]["task_id"]
        assert (await h.console_post("/api/local/pause", {"paused": True})).status_code == 200
        paused = await h.call("run_command", {"CommandLine": "Write-Output paused"})
        assert paused["data"]["code"] == "USER_PAUSED_TASK"
        assert (await h.console_post("/api/local/mode", {"mode": "strict_readonly"})).status_code == 200
        stop_path = f"/api/local/jobs/{first}/stop"
        assert (await h.client.post(stop_path)).status_code == 401
        cross_site = await h.client.post(stop_path, headers={**h.console_headers(), "sec-fetch-site": "cross-site"})
        assert cross_site.status_code == 403
        headers = {**h.console_headers(), "x-guard-session": "different-session"}
        stopped = await h.client.post(stop_path, headers=headers)
        assert stopped.json()["status"] == "killed"
        rows = (await h.console_get("/api/local/jobs")).json()["jobs"]
        assert {row["task_id"]: row["status"] for row in rows} == {first: "killed", second: "running"}


@pytest.mark.parametrize("expire", [False, True], ids=["delete", "expiry"])
async def test_closed_session_cannot_start_queued_command(tmp_path, monkeypatch, expire):
    from win_mcp_guard import command_tools

    clock = FakeClock()
    entered, release = threading.Event(), threading.Event()
    resolve = command_tools.resolve_powershell

    def resolve_after_close(allow_fallback):
        entered.set()
        assert release.wait(3)
        return resolve(allow_fallback)

    monkeypatch.setattr(command_tools, "resolve_powershell", resolve_after_close)
    async with GuardHarness(tmp_path, clock=clock) as h:
        arguments = {"CommandLine": "Set-Content queued.txt executed; Start-Sleep -Seconds 10", "Background": True}
        request = asyncio.create_task(h.call("run_command", arguments))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            if expire:
                clock.advance(h.config.agent.session_idle_timeout_s + 1)
                response = await h.client.post("/mcp", headers=h.headers(), json={
                    "jsonrpc": "2.0", "id": 100, "method": "initialize", "params": {"protocolVersion": "2025-11-25"},
                })
            else:
                response = await h.client.delete("/mcp", headers=h.headers(session=True))
            assert response.status_code == 200
        finally:
            release.set()
            result = await asyncio.wait_for(request, timeout=3)
        assert result["data"]["code"] == "DENIED", result
        assert not (h.workspace / "queued.txt").exists()
        assert (await h.console_get("/api/local/jobs")).json()["jobs"] == []


@pytest.mark.skipif(shutil.which("powershell.exe") is None, reason="Windows PowerShell is required")
@pytest.mark.parametrize("background", [True, False])
async def test_powershell_5_1_warns_when_command_keeps_running(tmp_path, monkeypatch, background):
    which = shutil.which
    monkeypatch.setattr("win_mcp_guard.process_utils.shutil.which", lambda name: None if name in {"pwsh", "pwsh.exe"} else which(name))
    async with GuardHarness(tmp_path) as h:
        result = await h.call("run_command", {"CommandLine": "Start-Sleep -Seconds 20", "Background": background, "WaitMsBeforeAsync": 500})
        assert not result["is_error"], result
        assert result["data"]["shell"] == "windows_powershell_5_1"
        assert result["data"]["status"] == "running"
        assert "fallback" in result["data"]["warning"]
        assert bool(result["data"].get("promoted")) is not background
        assert any(event.summary == "PowerShell 5.1 fallback" for event in h.runtime.event_bus.recent())
