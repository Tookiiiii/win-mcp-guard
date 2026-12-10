from __future__ import annotations

import os
import subprocess

import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


def _junction(link, target) -> bool:
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    return result.returncode == 0


async def test_junction_does_not_leak_find_or_context(tmp_path):
    async with GuardHarness(tmp_path) as h:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("OUTSIDE_SECRET\n", encoding="utf-8")
        jump = h.workspace / "jump"
        if not _junction(jump, outside):
            pytest.skip("junction creation is not permitted")
        found = await h.call("find_files", {})
        assert found["data"]["total"] == 0
        grep = await h.call("grep_search", {"Pattern": "OUTSIDE_SECRET"})
        assert "OUTSIDE_SECRET" not in str(grep["data"])
        denied = await h.call("read_file", {"Path": str(jump / "secret.txt")})
        assert denied["is_error"]

        agents = h.workspace / "AGENTS.md"
        try:
            agents.symlink_to(outside / "secret.txt")
        except OSError:
            pytest.skip("file symlink creation is not permitted")
        context = await h.call("context", {})
        assert "OUTSIDE_SECRET" not in str(context["data"])


async def test_hardlink_alias_cannot_read_or_append_forbidden_files(tmp_path):
    async with GuardHarness(tmp_path) as h:
        env = h.workspace / ".env"
        env.write_text("SECRET=leak-me\n", encoding="utf-8")
        alias = h.workspace / "alias.txt"
        try:
            os.link(env, alias)
        except OSError:
            pytest.skip("hardlink creation is not permitted")
        read = await h.call("read_file", {"Path": "alias.txt"})
        assert read["is_error"]
        assert read["data"]["code"] == "DENIED"
        assert "leak-me" not in str(read["data"])
        write = await h.call("write_file", {"Path": "alias.txt", "Content": "x", "Append": True})
        assert write["is_error"]
        assert env.read_text(encoding="utf-8") == "SECRET=leak-me\n"
        found = await h.call("find_files", {"Pattern": "alias.txt"})
        assert found["data"]["total"] == 0


async def test_outside_write_never_snapshots(tmp_path):
    async with GuardHarness(tmp_path) as h:
        target = tmp_path / "outside.txt"
        target.write_text("original", encoding="utf-8")
        first = await h.call("write_file", {"Path": str(target), "Content": "\n", "Append": True})
        assert first["is_error"]
        resolved = await h.console_post(f"/api/local/approvals/{first['data']['approval_id']}", {"outcome": "allow_once", "confirm": "CONFIRM"})
        assert resolved.status_code == 200
        retried = await h.call("write_file", {"Path": str(target), "Content": "\n", "Append": True})
        assert not retried["is_error"], retried
        assert "snapshot" not in retried["data"]
