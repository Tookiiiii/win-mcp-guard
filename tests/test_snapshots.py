from __future__ import annotations

import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


async def test_snapshot_restore_and_new_file_delete(tmp_path):
    async with GuardHarness(tmp_path) as h:
        await h.call("write_file", {"Path": "a.txt", "Content": "abc"})
        await h.call("edit_file", {"Path": "a.txt", "Target": "abc", "Replacement": "xyz"})
        snapshots = await h.console_get("/api/local/history?path=a.txt")
        assert snapshots.status_code == 200
        items = snapshots.json()["snapshots"]
        assert items
        restored = await h.console_post(f"/api/local/history/{items[0]['snapshot_id']}/restore", {"path": "a.txt"})
        assert restored.status_code == 200, restored.text
        assert (h.workspace / "a.txt").read_text(encoding="utf-8") == "abc"

        await h.call("write_file", {"Path": "new.txt", "Content": "new"})
        snapshots = (await h.console_get("/api/local/history?path=new.txt")).json()["snapshots"]
        deleted = await h.console_post(f"/api/local/history/{snapshots[0]['snapshot_id']}/restore", {"path": "new.txt"})
        assert deleted.status_code == 200
        assert not (h.workspace / "new.txt").exists()


async def test_snapshot_hash_conflict(tmp_path):
    async with GuardHarness(tmp_path) as h:
        await h.call("write_file", {"Path": "a.txt", "Content": "abc"})
        await h.call("edit_file", {"Path": "a.txt", "Target": "abc", "Replacement": "xyz"})
        items = (await h.console_get("/api/local/history?path=a.txt")).json()["snapshots"]
        (h.workspace / "a.txt").write_text("changed-again", encoding="utf-8")
        restored = await h.console_post(f"/api/local/history/{items[0]['snapshot_id']}/restore", {"path": "a.txt"})
        assert restored.status_code == 409
