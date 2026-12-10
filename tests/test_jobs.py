from __future__ import annotations

import io
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from win_mcp_guard.config import GuardConfig
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.tools_builtin import BuiltinToolset, TrackedJob


@pytest.fixture
def tools(tmp_path: Path) -> BuiltinToolset:
    cfg = GuardConfig(base_dir=tmp_path)
    cfg.policy.default_workspace = str(tmp_path)
    cfg.policy.writable_roots = [str(tmp_path)]
    cfg.native_tools.enable_browser_tools = False
    cfg.native_tools.enable_gui_tools = False
    policy = PolicyEngine(cfg.policy)
    return BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))


def make_job(job_id: str, finished_at: float | None) -> TrackedJob:
    process = MagicMock()
    process.poll.return_value = None if finished_at is None else 0
    job = TrackedJob(
        job_id=job_id, name=job_id, command="echo hello", cwd=".",
        started_at=0.0, process=process, finished_at=finished_at,
        exit_code=None if finished_at is None else 0,
    )
    job.lines.append("hello")
    return job


def test_completion_retains_latest_100_and_registers_before_drain(tools: BuiltinToolset) -> None:
    # Reverse insertion order so eviction must use completion time.
    tools._jobs.update({str(i): make_job(str(i), float(i)) for i in reversed(range(100))})
    running = make_job("running", None)
    tools._jobs[running.job_id] = running
    process = MagicMock()
    process.stdout = io.BytesIO(b"new output\n")
    process.wait.return_value = 0
    process.poll.return_value = 0

    def finish_immediately(*, target, name, daemon):
        def start():
            assert any(j.process is process for j in tools._jobs.values())
            target()
        return MagicMock(start=start)

    with (
        patch("win_mcp_guard.tools_builtin.subprocess.Popen", return_value=process),
        patch("win_mcp_guard.tools_builtin.threading.Thread", side_effect=finish_immediately),
        patch("win_mcp_guard.tools_builtin.time.time", return_value=100.0),
    ):
        result = tools._job_start({"command": "echo new output"})

    new_id = result.data["job_id"]
    assert set(tools._jobs) == {str(i) for i in range(1, 100)} | {"running", new_id}
    assert tools._jobs["running"] is running
    assert tools._job_tail({"job_id": new_id}).data["output"] == "new output"
    assert tools._job_tail({"job_id": "0"}).is_error
    assert process.stdout.closed


@pytest.mark.asyncio
async def test_cleanup_single_and_all_completed_jobs(tools: BuiltinToolset) -> None:
    tools._jobs.update({
        "first": make_job("first", 1.0),
        "second": make_job("second", 2.0),
        "running": make_job("running", None),
    })
    result = await tools.call("job_cleanup", {"job_id": "first"})
    assert not result.is_error
    assert result.data == {"ok": True, "removed_count": 1}
    assert (await tools.call("job_tail", {"job_id": "first"})).is_error
    assert (await tools.call("job_tail", {"job_id": "second"})).data["output"] == "hello"

    result = await tools.call("job_cleanup", {})
    assert result.data == {"ok": True, "removed_count": 1}
    assert list(tools._jobs) == ["running"]
    assert (await tools.call("job_cleanup", {})).data["removed_count"] == 0

    tools._jobs["third"] = make_job("third", 3.0)
    result = await tools.call("job_cleanup", {"job_id": "   "})
    assert not result.is_error
    assert result.data == {"ok": True, "removed_count": 1}
    assert list(tools._jobs) == ["running"]


@pytest.mark.asyncio
async def test_cleanup_rejects_running_and_not_yet_drained_jobs(tools: BuiltinToolset) -> None:
    running = make_job("running", None)
    draining = make_job("draining", None)
    draining.process.poll.return_value = 0
    tools._jobs.update({"running": running, "draining": draining})

    for job_id in ("running", "draining", "unknown"):
        result = await tools.call("job_cleanup", {"job_id": job_id})
        assert result.is_error
    assert (await tools.call("job_cleanup", {})).data["removed_count"] == 0
    assert set(tools._jobs) == {"running", "draining"}


def test_real_job_completion_and_cleanup(tools: BuiltinToolset) -> None:
    thread_type = threading.Thread
    threads = []

    def capture_thread(**kwargs):
        thread = thread_type(**kwargs)
        threads.append(thread)
        return thread

    with patch("win_mcp_guard.tools_builtin.threading.Thread", side_effect=capture_thread):
        result = tools._job_start({"command": "echo job-history-test"})
    threads[0].join(timeout=10)
    assert not threads[0].is_alive()
    job_id = result.data["job_id"]
    assert tools._jobs[job_id].finished_at is not None
    tail = tools._job_tail({"job_id": job_id})
    assert tail.data["exit_code"] == 0
    assert "job-history-test" in tail.data["output"]
    assert tools._job_cleanup({"job_id": job_id}).data["removed_count"] == 1


@pytest.mark.parametrize("mode", ["turbo", "guarded_workspace", "strict_readonly", "approval_all"])
def test_cleanup_is_classified_as_job_lifecycle(tools: BuiltinToolset, mode: str) -> None:
    tools._policy.set_mode(mode)
    decision = tools._policy.evaluate("job_cleanup", {})
    assert decision.action == "allow"
    assert decision.rule_id == "shell_lifecycle"
