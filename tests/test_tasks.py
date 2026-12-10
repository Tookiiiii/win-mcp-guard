from __future__ import annotations

import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


async def test_task_board_lifecycle(tmp_path):
    async with GuardHarness(tmp_path) as h:
        begin = await h.call("task_begin", {"Title": "Build", "Goal": "finish", "Steps": ["one", "two"]})
        assert not begin["is_error"]
        task_id = begin["data"]["task"]["task_id"]
        report = await h.call(
            "task_report",
            {"TaskId": task_id, "StepIndex": 0, "Progress": "50%", "Facts": ["f"], "Next": "two"},
        )
        assert report["data"]["task"]["steps"][0]["status"] == "done"
        assert report["data"]["task"]["steps"][1]["status"] == "in_progress"
        resume = await h.call("task_context", {"Action": "resume", "TaskId": task_id})
        assert resume["data"]["task"]["progress"] == "50%"
        completed = await h.call("task_context", {"Action": "complete", "TaskId": task_id})
        assert completed["data"]["task"]["status"] == "completed"
        listed = await h.call("task_context", {"Action": "list"})
        assert listed["data"]["tasks"][0]["task_id"] == task_id


async def test_task_reloads_after_restart(tmp_path):
    async with GuardHarness(tmp_path) as h:
        task = (await h.call("task_begin", {"Title": "Persist", "Goal": "reload", "Steps": ["a"]}))["data"]["task"]
        await h.call("task_report", {"TaskId": task["task_id"], "StepIndex": 0, "Progress": "60%", "Facts": ["kept"]})
        task_id = task["task_id"]
    async with GuardHarness(tmp_path) as h2:
        resumed = await h2.call("task_context", {"Action": "resume", "TaskId": task_id})
        assert not resumed["is_error"], resumed
        assert resumed["data"]["task"]["progress"] == "60%"
        assert resumed["data"]["task"]["facts"] == ["kept"]


async def test_task_validation_and_persistence(tmp_path):
    async with GuardHarness(tmp_path) as h:
        task = (await h.call("task_begin", {"Title": "T", "Goal": "G", "Steps": ["a"]}))["data"]["task"]
        bad = await h.call("task_report", {"TaskId": task["task_id"], "StepIndex": "nope"})
        assert bad["is_error"]
        bad_limit = await h.call("task_context", {"Action": "list", "Limit": "nope"})
        assert bad_limit["is_error"]
        state = h.config.base_dir / "state" / "tasks" / "tasks_state.json"
        assert state.exists()

    # A corrupted state file must not prevent a new store from starting.
    state.write_text("{broken", encoding="utf-8")
    async with GuardHarness(tmp_path) as h2:
        assert (await h2.call("task_context", {"Action": "list"}))["data"]["ok"] is True
