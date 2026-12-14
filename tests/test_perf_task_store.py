from __future__ import annotations

import json
import secrets
import threading
import time
from pathlib import Path

from win_mcp_guard.task_store import TaskContinuityStore, TaskProgressEntry, TaskRecord, TaskStep


def test_task_store_report_progress_fast_under_full_load(tmp_path: Path) -> None:
    store = TaskContinuityStore(tmp_path / "state")
    try:
        now = time.time()
        for k in range(40):
            rec = TaskRecord(
                task_id=f"t{k}",
                title=f"task {k}",
                goal="g" * 200,
                steps=[TaskStep(f"step {i}") for i in range(10)],
                key_facts=[f"fact {i} " * 5 for i in range(24)],
                updated_at=now - k,
            )
            rec.entries = [
                TaskProgressEntry(secrets.token_hex(4), now, "progress", "p", "进度汇报 " * 20)
                for _ in range(120)
            ]
            store._tasks[rec.task_id] = rec
        store._active_task_id = "t0"
        with store._lock:
            store._mark_dirty_locked(urgent=True, handoff=True)
        store.flush()

        t0 = time.perf_counter()
        for i in range(20):
            store.report_progress(report=f"fast update #{i} " + ("x" * 80))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 200.0, f"report_progress x20 took {elapsed_ms:.1f}ms"

        # Immediate flush persists latest entry cleanly
        store.flush()
        reloaded = TaskContinuityStore(tmp_path / "state")
        try:
            task = reloaded.get_task("t0")
            assert task is not None
            assert "fast update #19" in task["entries"][-1]["message"]
        finally:
            reloaded.close()
    finally:
        store.close()


def test_task_store_concurrent_reports_and_clean_close(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    store = TaskContinuityStore(state_dir)
    store.begin_task(title="并发压测任务", goal="验证多线程安全写入")

    errors: list[Exception] = []

    def _worker(tid: int) -> None:
        try:
            for j in range(50):
                store.report_progress(report=f"worker-{tid}-step-{j}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    store.flush()
    store.close(timeout=2.0)
    assert not store._writer.is_alive()

    raw = json.loads((state_dir / "tasks" / "tasks_state.json").read_text(encoding="utf-8"))
    assert len(raw["tasks"]) == 1
    assert len(raw["tasks"][0]["entries"]) == 120  # Bounded by _MAX_ENTRIES_PER_TASK
