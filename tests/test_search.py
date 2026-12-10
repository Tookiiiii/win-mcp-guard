from __future__ import annotations

import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


async def test_find_and_grep_skip_forbidden(tmp_path):
    async with GuardHarness(tmp_path) as h:
        (h.workspace / "src").mkdir()
        (h.workspace / "src" / "ok.py").write_text("needle = 1\n", encoding="utf-8")
        (h.workspace / ".env").write_text("needle=secret\n", encoding="utf-8")
        (h.workspace / "src" / "other.txt").write_text("not here\n", encoding="utf-8")

        found = await h.call("find_files", {"Pattern": "*.py"})
        assert found["data"]["files"][0]["relative_path"].replace("\\", "/") == "src/ok.py"
        assert all(".env" not in item["relative_path"] for item in found["data"]["files"])

        grep = await h.call("grep_search", {"Pattern": "needle"})
        assert grep["data"]["total"] == 1
        assert grep["data"]["matches"][0]["path"].endswith("ok.py")

        unsafe = await h.call("grep_search", {"Pattern": "needle", "Glob": ".env"})
        assert unsafe["data"]["total"] == 0


async def test_cursor_and_case(tmp_path):
    async with GuardHarness(tmp_path) as h:
        for i in range(5):
            (h.workspace / f"f{i}.txt").write_text(("Needle" if i % 2 == 0 else "needle") + "\n", encoding="utf-8")
        first = await h.call("grep_search", {"Pattern": "Needle", "CaseSensitive": True, "MaxResults": 2})
        assert first["data"]["total"] == 3
        assert len(first["data"]["matches"]) == 2
        second = await h.call("grep_search", {"Pattern": "Needle", "CaseSensitive": True, "MaxResults": 2, "Cursor": first["data"]["next_cursor"]})
        assert len(second["data"]["matches"]) == 1
