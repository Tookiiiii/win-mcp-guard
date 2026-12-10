from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


async def test_read_utf8_crlf_and_utf16(tmp_path):
    async with GuardHarness(tmp_path) as h:
        crlf = h.workspace / "crlf.txt"
        crlf.write_bytes(b"line\r\n" * 1200)
        result = await h.call("read_file", {"Path": str(crlf), "EndLine": 1200})
        assert not result["is_error"]
        assert result["data"]["content"] == "line\r\n" * 1200
        assert result["data"]["total_lines"] == 1200

        u16 = h.workspace / "u16.txt"
        u16.write_bytes("\ufeffhello\nworld\n".encode("utf-16"))
        result = await h.call("read_file", {"Path": str(u16)})
        assert not result["is_error"], result
        assert result["data"]["content"] == "hello\nworld\n"


async def test_byte_offset_and_batch(tmp_path):
    async with GuardHarness(tmp_path) as h:
        path = h.workspace / "multi.txt"
        path.write_text("".join(f"line-{i}\n" for i in range(900)), encoding="utf-8")
        first = await h.call("read_file", {"Path": str(path)})
        assert first["data"]["truncated"] is True
        offset = first["data"]["next_byte_offset"]
        second = await h.call("read_file", {"Path": str(path), "ByteOffset": offset})
        assert second["data"]["content"].startswith("line-800")

        a = h.workspace / "a.txt"
        b = h.workspace / "b.txt"
        a.write_text("A", encoding="utf-8")
        b.write_text("B", encoding="utf-8")
        result = await h.call("read_file", {"Paths": [str(b), str(a)]})
        assert [item["content"] for item in result["data"]["files"]] == ["B", "A"]


async def test_write_edit_and_encoding(tmp_path):
    async with GuardHarness(tmp_path) as h:
        created = await h.call("write_file", {"Path": "x.txt", "Content": "abc"})
        assert not created["is_error"]
        exists = await h.call("write_file", {"Path": "x.txt", "Content": "z"})
        assert exists["data"]["code"] == "FILE_EXISTS"
        appended = await h.call("write_file", {"Path": "x.txt", "Content": "d", "Append": True})
        assert appended["data"]["bytes"] == 1
        edited = await h.call("edit_file", {"Path": "x.txt", "Target": "abc", "Replacement": "Q"})
        assert edited["data"]["changed"] is True
        assert (h.workspace / "x.txt").read_text(encoding="utf-8") == "Qd"

        gbk = h.workspace / "gbk.txt"
        gbk.write_bytes("中文\n".encode("gb18030"))
        edited = await h.call("edit_file", {"Path": str(gbk), "Target": "中文", "Replacement": "北京"})
        assert not edited["is_error"]
        assert gbk.read_bytes().decode("gb18030") == "北京\n"


async def test_edit_is_atomic(tmp_path):
    async with GuardHarness(tmp_path) as h:
        path = h.workspace / "a.txt"
        path.write_text("abc", encoding="utf-8")
        result = await h.call(
            "edit_file",
            {"Path": "a.txt", "Edits": [{"Target": "a", "Replacement": "A"}, {"Target": "missing", "Replacement": "B"}]},
        )
        assert result["is_error"]
        assert path.read_text(encoding="utf-8") == "abc"


async def test_workspace_boundary_and_ads(tmp_path):
    async with GuardHarness(tmp_path) as h:
        outside = tmp_path / "outside.txt"
        outside.write_text("nope", encoding="utf-8")
        allowed = await h.call("read_file", {"Path": str(outside)})
        assert not allowed["is_error"], allowed

        ads = await h.call("read_file", {"Path": str(h.workspace / "a.txt") + ":hidden"})
        assert ads["is_error"]

        target = tmp_path / "outside-new.txt"
        write = await h.call("write_file", {"Path": str(target), "Content": "x"})
        approval = json.loads(write["result"]["content"][0]["text"])
        assert approval["code"] == "APPROVAL_REQUIRED"
        resolved = await h.console_post(f"/api/local/approvals/{approval['approval_id']}", {"outcome": "allow_once", "confirm": "CONFIRM"})
        assert resolved.status_code == 200
        retried = await h.call("write_file", {"Path": str(target), "Content": "x"})
        assert not retried["is_error"], retried
        assert target.read_text(encoding="utf-8") == "x"
