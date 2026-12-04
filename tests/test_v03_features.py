from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from win_mcp_guard.approval import ApprovalManager, ApprovalRequest, ApprovalResult
from win_mcp_guard.config import GuardConfig
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.tools_builtin import (
    BuiltinToolset,
    _paste_text_preserving_clipboard,
    _resolve_host_python,
)


def _make_minimal_xlsx(path: Path) -> None:
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="季度报表" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"'
        ' Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    shared_strings_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="2" uniqueCount="2">'
        "<si><t>项目名称</t></si>"
        "<si><t>WinMCP Guard</t></si>"
        "</sst>"
    )
    sheet1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1">'
        '<c r="A1" t="s"><v>0</v></c>'
        '<c r="B1" t="inlineStr"><is><t>完成度</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="s"><v>1</v></c>'
        '<c r="B2"><v>100</v></c>'
        "</row>"
        "</sheetData>"
        "</worksheet>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", shared_strings_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)


def _make_minimal_pptx(path: Path) -> None:
    slide1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
        ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody>"
        "<a:p><a:r><a:t>第一页：架构总览</a:t></a:r></a:p>"
        "<a:p><a:r><a:t>WinMCP Guard v0.3.0</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    slide2 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
        ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody>"
        "<a:p><a:r><a:t>第二页：测试通过</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ppt/slides/slide2.xml", slide2)
        zf.writestr("ppt/slides/slide1.xml", slide1)


def _make_cfg(tmp_path: Path) -> tuple[GuardConfig, Path, Path]:
    ws = tmp_path / "ws"
    extra = tmp_path / "extra"
    ws.mkdir()
    extra.mkdir()
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.server.mode = "standalone"
    cfg.oauth.enabled = False
    cfg.policy.mode = "guarded_workspace"
    cfg.policy.default_workspace = str(ws)
    cfg.policy.writable_roots = [str(ws)]
    cfg.audit.log_path = str(tmp_path / "logs" / "audit.jsonl")
    cfg.native_tools.everything.auto_start_everything = False
    cfg.native_tools.everything.fallback_scan_roots = [str(ws)]
    return cfg, ws, extra


def test_session_hot_grant_directory_and_kill_switch_clears(tmp_path: Path) -> None:
    cfg, ws, extra = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    policy = runtime.policy

    target_file = extra / "draft.txt"
    dec_before = policy.evaluate("file_write", {"path": str(target_file), "content": "hi"})
    assert dec_before.action == "approve"
    assert policy.suggested_grant_directory(dec_before) == str(extra.resolve())

    # Forbidden & Windows system roots must never be hot-granted
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    with pytest.raises(PermissionError):
        policy.add_session_writable_root(str(ssh_dir))
    if sys.platform == "win32":
        with pytest.raises(PermissionError):
            policy.add_session_writable_root(r"C:\Windows\System32")

    # Valid extra directory succeeds
    added = policy.add_session_writable_root(str(extra))
    assert added == extra.resolve()
    assert len(policy.session_writable_roots) == 1

    dec_after = policy.evaluate("file_write", {"path": str(target_file), "content": "hi"})
    assert dec_after.action == "allow"

    # Kill switch clears session hot-grants immediately
    runtime.engage_kill_switch("test kill")
    assert policy.session_writable_roots == []


@pytest.mark.asyncio
async def test_standalone_e2e_allow_dir_session_approval(tmp_path: Path) -> None:
    cfg, _ws, extra = _make_cfg(tmp_path)
    seen_reqs: list[ApprovalRequest] = []

    async def approve_dir_once(req: ApprovalRequest) -> ApprovalResult:
        seen_reqs.append(req)
        return ApprovalResult(outcome="allow_dir_session", comment="granted for session")

    runtime = GuardRuntime(cfg, approval_manager=ApprovalManager(handler=approve_dir_once))
    app = create_standalone_app(runtime)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
    ) as client:
        init = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
            },
        )
        sid = init.headers["mcp-session-id"]
        headers = {"mcp-session-id": sid}

        # 1st write outside workspace -> triggers approval with grant_dir_candidate, gets allow_dir_session
        f1 = extra / "one.txt"
        r1 = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": str(f1), "content": "first"}},
            },
        )
        assert r1.status_code == 200
        assert r1.json()["result"]["isError"] is False
        assert f1.read_text(encoding="utf-8") == "first"
        assert len(seen_reqs) == 1
        assert seen_reqs[0].grant_dir_candidate == str(extra.resolve())

        # 2nd write in same directory -> auto-allowed without popping a 2nd dialog!
        f2 = extra / "two.txt"
        r2 = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": str(f2), "content": "second"}},
            },
        )
        assert r2.status_code == 200
        assert r2.json()["result"]["isError"] is False
        assert f2.read_text(encoding="utf-8") == "second"
        assert len(seen_reqs) == 1

        # machine_profile reports session_writable_roots live
        r_prof = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "machine_profile", "arguments": {}}},
        )
        prof_data = json.loads(r_prof.json()["result"]["content"][0]["text"])
        assert str(extra.resolve()) in prof_data["data"]["guard"]["session_writable_roots"]


@pytest.mark.asyncio
async def test_xlsx_and_pptx_zero_dependency_file_read(tmp_path: Path) -> None:
    cfg, ws, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)

    xlsx_path = ws / "report.xlsx"
    pptx_path = ws / "slides.pptx"
    _make_minimal_xlsx(xlsx_path)
    _make_minimal_pptx(pptx_path)

    res_x = await tools.call("file_read", {"path": str(xlsx_path)})
    assert res_x.is_error is False
    assert res_x.data["format"] == "xlsx"
    assert res_x.data["sheets"] == ["季度报表"]
    assert "项目名称\t完成度" in res_x.data["content"]
    assert "WinMCP Guard\t100" in res_x.data["content"]

    res_p = await tools.call("file_read", {"path": str(pptx_path)})
    assert res_p.is_error is False
    assert res_p.data["format"] == "pptx"
    assert res_p.data["slide_count"] == 2
    idx1 = res_p.data["content"].index("第一页：架构总览")
    idx2 = res_p.data["content"].index("第二页：测试通过")
    assert idx1 < idx2


@pytest.mark.asyncio
async def test_host_python_resolution_and_run_python(tmp_path: Path) -> None:
    cfg, ws, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)

    host_py = _resolve_host_python()
    assert Path(host_py).is_file()
    assert "windowsapps" not in host_py.lower()
    if sys.base_prefix != sys.prefix:
        assert not os.path.normcase(host_py).startswith(os.path.normcase(sys.prefix))

    res = await tools.call(
        "run_python",
        {"cwd": str(ws), "code": "import sys; print('你好世界|' + sys.executable)"},
    )
    assert res.is_error is False
    assert res.data["python_executable"] == host_py
    assert "你好世界|" in res.data["stdout"]


@pytest.mark.asyncio
async def test_git_checkpoint_non_destructive(tmp_path: Path) -> None:
    if not shutil.which("git"):
        pytest.skip("git not installed")

    cfg, ws, _ = _make_cfg(tmp_path)
    repo = ws / "repo"
    repo.mkdir()

    def _git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test")
    tracked = repo / "app.py"
    tracked.write_text("v = 1\n", encoding="utf-8")
    _git("add", "app.py")
    _git("commit", "-m", "initial")

    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)

    # Clean tree checkpoint
    clean_res = await tools.call("git_checkpoint", {"cwd": str(repo), "label": "clean"})
    assert clean_res.is_error is False
    assert clean_res.data["has_tracked_changes"] is False
    assert clean_res.data["snapshot_sha"] == clean_res.data["head"]

    # Dirty tree checkpoint (must NOT touch working copy or untracked files!)
    tracked.write_text("v = 2\n", encoding="utf-8")
    untracked = repo / "notes.txt"
    untracked.write_text("keep me", encoding="utf-8")

    dirty_res = await tools.call("git_checkpoint", {"cwd": str(repo), "label": "before-refactor"})
    assert dirty_res.is_error is False
    assert dirty_res.data["has_tracked_changes"] is True
    snap_sha = dirty_res.data["snapshot_sha"]
    assert len(snap_sha) == 40
    assert snap_sha != dirty_res.data["head"]
    assert _git("cat-file", "-t", snap_sha) == "commit"
    assert tracked.read_text(encoding="utf-8") == "v = 2\n"
    assert untracked.read_text(encoding="utf-8") == "keep me"
    assert dirty_res.data["untracked_count"] == 1


def test_paste_text_preserving_clipboard_restores_previous() -> None:
    clipboard_state: list[str] = ["用户原本复制的文本"]
    fake_auto = MagicMock()

    def fake_get() -> str:
        return clipboard_state[0]

    def fake_set(val: str) -> bool:
        clipboard_state[0] = val
        return True

    with (
        patch("win_mcp_guard.tools_builtin._win32_get_clipboard_text", side_effect=fake_get),
        patch("win_mcp_guard.tools_builtin._win32_set_clipboard_text", side_effect=fake_set),
    ):
        ok = _paste_text_preserving_clipboard(fake_auto, "你好，世界！中文测试")
        assert ok is True
        fake_auto.SendKeys.assert_called_once_with("{Ctrl}v", waitTime=0.04)
        # Original user clipboard content must be restored after pasting
        assert clipboard_state[0] == "用户原本复制的文本"


@pytest.mark.asyncio
async def test_browser_persistent_profile_and_interactive_elements(tmp_path: Path) -> None:
    cfg, _ws, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    if not tools._browser_available:
        pytest.skip("playwright not installed")

    html = (
        "data:text/html;charset=utf-8,"
        "<html><head><title>WinMCP Test</title></head><body>"
        "<h1>Hello Guard</h1>"
        "<input id='search_box' placeholder='输入关键词' />"
        "<button id='go_btn'>提交查询</button>"
        "<a href='https://example.com'>示例链接</a>"
        "</body></html>"
    )
    try:
        r_open = await tools.call(
            "browser_open",
            {"url": html, "session_id": "prof1", "profile": "work_test", "headless": True},
        )
        assert r_open.is_error is False, r_open.data
        assert r_open.data["profile"] == "work_test"
        assert (tmp_path / "state" / "browser_profiles" / "work_test").is_dir()

        r_snap = await tools.call(
            "browser_snapshot",
            {"session_id": "prof1", "screenshot": False, "include_elements": True},
        )
        assert r_snap.is_error is False, r_snap.data
        elems = r_snap.data["interactive_elements"]
        selectors = {el["selector"] for el in elems}
        assert "#search_box" in selectors
        assert "#go_btn" in selectors

        # Reject invalid path-traversal profile names
        r_bad = await tools.call(
            "browser_open",
            {"url": html, "session_id": "bad", "profile": "../escape", "headless": True},
        )
        assert r_bad.is_error is True
    finally:
        await tools.call("browser_close", {"session_id": "*"})


def test_pyproject_packaging_metadata_valid(tmp_path: Path) -> None:
    import tomllib
    import warnings
    from win_mcp_guard import __version__

    repo_root = Path(__file__).resolve().parents[1]
    pyproject_path = repo_root / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    project = data["project"]
    assert project["version"] == __version__
    deps = project.get("dependencies")
    assert isinstance(deps, list) and len(deps) >= 8
    assert all(isinstance(item, str) for item in deps)
    urls = project.get("urls", {})
    assert isinstance(urls, dict) and all(isinstance(v, str) for v in urls.values())

    try:
        from setuptools import build_meta
    except ImportError:
        return

    stage = tmp_path / "pkg"
    (stage / "src" / "win_mcp_guard").mkdir(parents=True)
    shutil.copy2(pyproject_path, stage / "pyproject.toml")
    shutil.copy2(repo_root / "README.md", stage / "README.md")
    shutil.copy2(repo_root / "LICENSE", stage / "LICENSE")
    shutil.copy2(repo_root / "src" / "win_mcp_guard" / "__init__.py", stage / "src" / "win_mcp_guard" / "__init__.py")
    meta_out = tmp_path / "meta"
    meta_out.mkdir()

    prev_cwd = os.getcwd()
    try:
        os.chdir(stage)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            dist_info = build_meta.prepare_metadata_for_build_wheel(str(meta_out))
        assert dist_info == f"win_mcp_guard-{__version__}.dist-info"
        assert not [w for w in caught if "SetuptoolsDeprecationWarning" in w.category.__name__]
    finally:
        os.chdir(prev_cwd)
