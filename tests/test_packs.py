from __future__ import annotations

import pytest

from tests.platform.app import GuardHarness
from tests.platform.fs import make_config

pytestmark = pytest.mark.core


async def test_pack_flags_default_off_and_python(tmp_path):
    async with GuardHarness(tmp_path) as h:
        names = [schema["name"] for schema in h.toolset.tool_schemas()]
        assert "run_python" not in names
        assert "browser_open" not in names

    cfg = make_config(tmp_path / "pack")
    cfg.windows.python = True
    async with GuardHarness(tmp_path / "pack", config=cfg) as h:
        names = [schema["name"] for schema in h.toolset.tool_schemas()]
        assert "run_python" in names
        denied = await h.call("run_python", {"Code": "print(6*7)"})
        assert denied["is_error"]
        import json
        approval_id = json.loads(denied["result"]["content"][0]["text"])["approval_id"]
        assert (await h.console_post(f"/api/local/approvals/{approval_id}", {"outcome": "allow_once", "confirm": "CONFIRM"})).status_code == 200
        result = await h.call("run_python", {"Code": "print(6*7)"})
        assert not result["is_error"], result
        assert "42" in result["data"]["stdout"]


async def test_ask_capability_is_not_auto_allowed(tmp_path):
    cfg = make_config(tmp_path)
    cfg.windows.python = True
    async with GuardHarness(tmp_path, config=cfg) as h:
        result = await h.call("run_python", {"Code": "print(1)"})
        assert result["is_error"]
        assert "APPROVAL_REQUIRED" in result["result"]["content"][0]["text"]
