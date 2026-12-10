from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from win_mcp_guard.config import GuardConfig, WindowsConfig
from win_mcp_guard.windows_tools import WindowsToolset
from tests.platform.app import GuardHarness
from tests.platform.fs import make_config

pytestmark = pytest.mark.windows


def _config(tmp_path: Path, **windows: object) -> GuardConfig:
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.policy.default_workspace = "."
    cfg.windows = WindowsConfig(**windows)
    return cfg


def test_all_flags_false_exposes_nothing(tmp_path: Path) -> None:
    toolset = WindowsToolset(_config(tmp_path))
    assert toolset.tool_schemas() == []
    assert toolset.available() == {"everything": False, "gui": False, "python": False, "image": False}


def test_enabled_packs_expose_gemini_safe_schemas(tmp_path: Path) -> None:
    toolset = WindowsToolset(_config(tmp_path, python=True, image=True))
    schemas = {schema["name"]: schema for schema in toolset.tool_schemas()}
    assert set(schemas) == {"run_python", "image_view"}
    dumped = json.dumps(toolset.tool_schemas())
    for banned in ("additionalProperties", "$schema", "$defs", "definitions", "propertyNames", "const"):
        assert banned not in dumped
    assert set(schemas["run_python"]["inputSchema"]["properties"]) == {"Code", "TimeoutS"}
    assert set(schemas["image_view"]["inputSchema"]["properties"]) == {"Path", "MaxBytes"}


def test_missing_uiautomation_raises_runtime_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import win_mcp_guard.windows_tools as module

    monkeypatch.setattr(module, "_has_module", lambda name: False)
    with pytest.raises(RuntimeError, match="uiautomation"):
        WindowsToolset(_config(tmp_path, gui=True))


def test_run_python_reports_streams_and_exit_code(tmp_path: Path) -> None:
    toolset = WindowsToolset(_config(tmp_path, python=True))
    result = asyncio.run(toolset.call("run_python", {"Code": "print('hello'); import sys; print('bad', file=sys.stderr); sys.exit(3)"}))
    assert result.is_error
    assert result.data["exit_code"] == 3
    assert result.data["stdout"].strip() == "hello"
    assert "bad" in result.data["stderr"]
    assert result.data["timed_out"] is False


def test_run_python_timeout_kills_process(tmp_path: Path) -> None:
    toolset = WindowsToolset(_config(tmp_path, python=True))
    result = asyncio.run(toolset.call("run_python", {"Code": "import time; time.sleep(30)", "TimeoutS": 1}))
    assert result.is_error and result.data["timed_out"] is True


def test_image_view_returns_jpeg_and_dimensions(tmp_path: Path) -> None:
    (tmp_path / "shot.png").parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (64, 32), (255, 0, 0, 255)).save(tmp_path / "shot.png")
    toolset = WindowsToolset(_config(tmp_path, image=True))
    result = asyncio.run(toolset.call("image_view", {"Path": "shot.png"}))
    assert not result.is_error
    assert (result.data["width"], result.data["height"]) == (64, 32)
    assert result.data["bytes"] == (tmp_path / "shot.png").stat().st_size
    payload, mime = result.images[0]
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(payload)) as decoded:
        assert decoded.size == (64, 32)


async def test_image_view_uses_session_grant(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    cfg.windows.image = True
    outside = tmp_path / "outside"
    outside.mkdir()
    Image.new("RGB", (16, 8), (0, 255, 0)).save(outside / "shot.png")
    async with GuardHarness(tmp_path, config=cfg) as h:
        denied = await h.call("image_view", {"Path": str(outside / "shot.png")})
        assert denied["is_error"]
        h.runtime.grant_session_root(h.session_id, str(outside))
        allowed = await h.call("image_view", {"Path": str(outside / "shot.png")})
        assert not allowed["is_error"], allowed


async def test_everything_search_filters_outside_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_config(tmp_path)
    cfg.windows.everything = True
    outside = tmp_path / "outside"
    outside.mkdir()
    external = outside / "external.txt"
    external.write_text("x", encoding="utf-8")
    inside = cfg.workspace / "inside.txt"
    inside.write_text("x", encoding="utf-8")
    async with GuardHarness(tmp_path, config=cfg) as h:
        pack = h.toolset.windows
        monkeypatch.setattr(pack, "_es_exe", "es.exe")
        monkeypatch.setattr(pack, "_run_es", lambda query, limit: [str(external), str(inside)])
        result = await h.call("everything_search", {"Query": "*"})
        assert not result["is_error"], result
        assert result["data"]["matches"] == [str(inside)]


async def test_image_view_transports_base64_through_mcp(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    cfg.windows.image = True
    Image.new("RGB", (16, 8), (0, 255, 0)).save(tmp_path / "workspace" / "shot.png")
    async with GuardHarness(tmp_path, config=cfg) as h:
        result = await h.call("image_view", {"Path": "shot.png"})
        assert not result["is_error"], result
        assert len(result["images"]) == 1
        image = result["images"][0]
        assert image["type"] == "image"
        assert image["mimeType"] == "image/jpeg"
        assert len(base64.b64decode(image["data"])) > 0


def test_image_view_rejects_non_image_and_oversize(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    Image.new("RGB", (8, 8)).save(tmp_path / "big.png")
    toolset = WindowsToolset(_config(tmp_path, image=True))
    non_image = asyncio.run(toolset.call("image_view", {"Path": "notes.txt"}))
    assert non_image.is_error
    oversized = asyncio.run(toolset.call("image_view", {"Path": "big.png", "MaxBytes": 10}))
    assert oversized.is_error
    outside = asyncio.run(toolset.call("image_view", {"Path": "../escape.png"}))
    assert outside.is_error


def test_everything_search_falls_back_to_workspace_scan(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "quarterly-report.txt").write_text("x", encoding="utf-8")
    (tmp_path / "other.txt").write_text("x", encoding="utf-8")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "report-key").write_text("x", encoding="utf-8")
    toolset = WindowsToolset(_config(tmp_path, everything=True))
    toolset._es_exe = None
    result = asyncio.run(toolset.call("everything_search", {"Query": "*report*"}))
    assert not result.is_error
    assert result.data["engine"] == "scan"
    assert result.data["matches"] == [str(tmp_path / "docs" / "quarterly-report.txt")]
    assert result.data["timed_out"] is False
