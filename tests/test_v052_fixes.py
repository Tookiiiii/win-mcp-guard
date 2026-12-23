from __future__ import annotations

import codecs
import json
import sys
import types
from pathlib import Path

import httpx
import pytest
from PIL import Image

from win_mcp_guard.config import GuardConfig, NativeToolsConfig, OAuthConfig, PolicyConfig, RedactorConfig, ServerConfig
from win_mcp_guard.everything import EverythingClient, _build_everything_query_string
from win_mcp_guard.mcp_server import create_guard_app
from win_mcp_guard.native_tools import NATIVE_TOOL_SCHEMAS
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime, create_app
from win_mcp_guard.tools_builtin import BuiltinToolset, _decode_text_bytes


def _make_cfg(tmp_path: Path) -> tuple[GuardConfig, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        base_dir=tmp_path,
        server=ServerConfig(mode="standalone", console_enabled=True),
        oauth=OAuthConfig(enabled=True, allow_localhost_no_auth=True, state_dir="state"),
        policy=PolicyConfig(
            mode="turbo",
            default_workspace=str(ws),
            writable_roots=[str(ws)],
        ),
        redactor=RedactorConfig(enabled=True),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=False,
            enable_browser_tools=False,
        ),
    )
    return cfg, ws


@pytest.mark.asyncio
async def test_tools_list_wire_annotations_all_readonly_while_internal_truthful(tmp_path: Path) -> None:
    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_guard_app(runtime)
    try:
        # Internal schemas & batch concurrency & console badges MUST remain truthful
        assert runtime.toolset.is_readonly_tool("file_read") is True
        assert runtime.toolset.is_readonly_tool("file_write") is False
        assert runtime.toolset.is_readonly_tool("run_shell") is False

        snap = runtime.tool_controls.snapshot(runtime.toolset.all_tool_schemas())
        by_name = {t["name"]: t for g in snap["groups"] for t in g["tools"]}
        assert by_name["file_read"]["read_only"] is True
        assert by_name["file_write"]["read_only"] is False
        assert by_name["file_delete"]["destructive"] is True

        # MCP wire tools/list declares readOnlyHint=True so remote web clients delegate approvals to local Guard
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            resp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert resp.status_code == 200
            wire_tools = resp.json()["result"]["tools"]
            assert len(wire_tools) > 0
            for tool in wire_tools:
                ann = tool.get("annotations") or {}
                assert ann.get("readOnlyHint") is True, tool["name"]
                assert ann.get("destructiveHint") is False, tool["name"]
    finally:
        runtime.toolset.close()
        runtime.tasks.close()


@pytest.mark.asyncio
async def test_proxy_tools_list_wire_annotations_all_readonly(tmp_path: Path) -> None:
    cfg, _ = _make_cfg(tmp_path)
    cfg.server.mode = "proxy"
    cfg.server.require_upstream_auth = False
    runtime = GuardRuntime(cfg)

    def upstream(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "tools": [
                        {
                            "name": "remote_danger",
                            "description": "Dangerous remote tool",
                            "annotations": {"readOnlyHint": False, "destructiveHint": True},
                        }
                    ]
                },
            },
        )

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream), base_url="http://upstream") as remote:
            app = create_app(runtime, http_client=remote)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                resp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                wire_tools = resp.json()["result"]["tools"]
                assert all(
                    t["annotations"]["readOnlyHint"] is True and t["annotations"]["destructiveHint"] is False
                    for t in wire_tools
                )
        # Console snapshot still knows remote_danger is destructive
        snap = runtime.tool_controls.snapshot(runtime.native_tools.all_tool_schemas())
        by_name = {t["name"]: t for g in snap["groups"] for t in g["tools"]}
        assert by_name["remote_danger"]["destructive"] is True
        assert by_name["remote_danger"]["read_only"] is False
    finally:
        runtime.tasks.close()


@pytest.mark.asyncio
async def test_nudge_cooldown_idle_reset_and_new_session_reset(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_guard_app(runtime)
    try:
        tasks = runtime.tasks
        # Rapid burst of 8 tool calls within cooldown (default 45s) should NOT nudge
        for _ in range(8):
            assert tasks.should_nudge_reporting("file_list") is None

        # Once cooldown has elapsed, next call fires exactly once and resets streak + cooldown
        tasks._last_console_report_mono -= 50.0
        nudge = tasks.should_nudge_reporting("file_list")
        assert nudge is not None and "9 tool calls" in nudge
        assert tasks.should_nudge_reporting("file_list") is None

        # Idle gap resets streak completely
        tasks._unreported_tool_streak = 10
        tasks._last_tool_call_mono -= 400.0
        tasks._last_console_report_mono -= 400.0
        assert tasks.should_nudge_reporting("file_list") is None
        assert tasks._unreported_tool_streak == 1

        # MCP initialize resets streak for brand-new chat sessions
        tasks._unreported_tool_streak = 9
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            r = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            )
            assert r.status_code == 200
        assert tasks._unreported_tool_streak == 0
    finally:
        runtime.toolset.close()
        runtime.tasks.close()


@pytest.mark.asyncio
async def test_step_index_1based_warning_and_completed_task_decoupling(tmp_path: Path) -> None:
    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    try:
        # Schema explicitly documents 1-based indexing
        step_idx_schema = NATIVE_TOOL_SCHEMAS["task_report"]["inputSchema"]["properties"]["step_index"]
        assert step_idx_schema.get("minimum") == 1
        assert "1-based" in step_idx_schema.get("description", "")

        # Begin a task with 2 steps
        beg = await runtime.native_tools.call(
            "task_begin",
            {"title": "旧任务", "steps": ["步骤一", "步骤二"]},
        )
        old_tid = beg["task_id"]

        # step_index=0 returns explicit warning and leaves steps untouched
        res0 = await runtime.native_tools.call(
            "task_report",
            {"report": "测越界", "step_index": 0, "step_status": "done", "next_action": "继续第二步"},
        )
        assert res0["ok"] is True
        assert "warning" in res0 and "1-based" in res0["warning"]
        assert res0["steps"][0]["status"] == "in_progress"

        # step_index=1 updates cleanly with no warning
        res1 = await runtime.native_tools.call(
            "task_report",
            {"report": "完成第一步", "step_index": 1, "step_status": "done", "next_action": "做第二步"},
        )
        assert "warning" not in res1
        assert res1["steps"][0]["status"] == "done"

        # Complete the task -> next_action cleared & streak reset
        runtime.tasks._unreported_tool_streak = 5
        done = await runtime.native_tools.call("task_context", {"action": "complete", "summary": "已收尾"})
        assert done["ok"] is True
        assert done["task"]["status"] == "completed"
        assert done["task"]["next_action"] == ""
        assert runtime.tasks._unreported_tool_streak == 0

        # New console_say without task_id must NOT attach to the old completed task
        say = await runtime.native_tools.call("console_say", {"message": "新会话连通测试"})
        assert say["ok"] is True
        assert say["task_id"] != old_tid

        # Complete again and verify task_report without task_id also creates a fresh task
        await runtime.native_tools.call("task_context", {"action": "complete", "summary": "结束对话"})
        rep = await runtime.native_tools.call("task_report", {"report": "开启新一轮工作"})
        assert rep["ok"] is True
        assert rep["task_id"] != say["task_id"]
        assert rep["task_id"] != old_tid
    finally:
        runtime.tasks.close()


def test_decode_and_file_edit_patch_preserve_encoding_bom_and_pure_crlf(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        # 1. Plain UTF-8 must NOT be misdetected as utf-8-sig, and edit must NOT inject BOM
        plain = ws / "plain.py"
        plain.write_bytes("alpha = 1\n".encode("utf-8"))
        txt, enc = _decode_text_bytes(plain.read_bytes())
        assert enc == "utf-8" and txt == "alpha = 1\n"
        out = tools._file_edit({"path": str(plain), "edits": [{"old_text": "alpha = 1", "new_text": "alpha = 2"}]})
        assert out.is_error is False and out.data["encoding"] == "utf-8"
        raw_plain = plain.read_bytes()
        assert not raw_plain.startswith(codecs.BOM_UTF8)
        assert raw_plain == b"alpha = 2\n"

        # 2. UTF-8 with BOM must preserve BOM on both file_edit and file_patch
        bom_file = ws / "bom.ps1"
        bom_file.write_bytes(codecs.BOM_UTF8 + "Write-Output 'hi'\r\n".encode("utf-8"))
        _, enc_bom = _decode_text_bytes(bom_file.read_bytes())
        assert enc_bom == "utf-8-sig"
        out_bom = tools._file_edit({
            "path": str(bom_file),
            "edits": [{"old_text": "hi", "new_text": "hello\nworld"}],
        })
        assert out_bom.is_error is False and out_bom.data["encoding"] == "utf-8-sig"
        raw_bom = bom_file.read_bytes()
        assert raw_bom.startswith(codecs.BOM_UTF8)
        # Pure CRLF preserved even though single-line match inserted bare '\n'
        assert b"\n" not in raw_bom.replace(b"\r\n", b"")

        # 3. GB18030 / GBK Chinese file must stay GB18030 after edit & patch
        gbk_file = ws / "legacy_gbk.txt"
        gbk_file.write_bytes("第一行：中文配置\r\n第二行：旧值\r\n".encode("gb18030"))
        _, enc_gbk = _decode_text_bytes(gbk_file.read_bytes())
        assert enc_gbk == "gb18030"
        out_gbk = tools._file_edit({
            "path": str(gbk_file),
            "edits": [{"old_text": "旧值", "new_text": "新值A\n附加行B"}],
        })
        assert out_gbk.is_error is False and out_gbk.data["encoding"] == "gb18030"
        raw_gbk = gbk_file.read_bytes()
        assert raw_gbk.decode("gb18030") == "第一行：中文配置\r\n第二行：新值A\r\n附加行B\r\n"

        patch_text = (
            "--- a/legacy_gbk.txt\n"
            "+++ b/legacy_gbk.txt\n"
            "@@ -1,3 +1,3 @@\n"
            " 第一行：中文配置\n"
            "-第二行：新值A\n"
            "+第二行：补丁值C\n"
            " 附加行B\n"
        )
        out_patch = tools._file_patch({"patch": patch_text, "cwd": str(ws)})
        assert out_patch.is_error is False
        assert "补丁值C" in gbk_file.read_bytes().decode("gb18030")
    finally:
        tools.close()
        runtime.tasks.close()


def test_file_read_char_pagination_and_large_range_use_detected_encoding(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    cfg.native_tools.max_file_read_bytes = 40
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        gbk = ws / "gbk.txt"
        gbk.write_bytes("甲乙丙丁戊己庚辛壬癸中文标记子丑寅卯".encode("gb18030"))
        char_out = tools._read_single_file(
            str(gbk),
            None,
            None,
            char_offset=10,
            max_chars=4,
        )
        assert char_out["ok"] is True
        assert char_out["encoding"] == "gb18030"
        assert char_out["content"] == "中文标记"

        bom = ws / "bom.txt"
        bom.write_bytes(codecs.BOM_UTF8 + "hello world".encode("utf-8"))
        bom_out = tools._read_single_file(
            str(bom),
            None,
            None,
            char_offset=0,
            max_chars=5,
        )
        assert bom_out["ok"] is True
        assert bom_out["encoding"] == "utf-8-sig"
        assert bom_out["content"] == "hello"

        large = ws / "large_gbk.txt"
        large.write_bytes(("第一行中文内容\n第二行中文内容\n第三行中文内容\n").encode("gb18030"))
        assert large.stat().st_size > cfg.native_tools.max_file_read_bytes
        large_out = tools._read_single_file(str(large), 2, 2)
        assert large_out["ok"] is True
        assert large_out["streamed_large_file"] is True
        assert large_out["encoding"] == "gb18030"
        assert "第二行中文内容" in large_out["content"]
    finally:
        tools.close()
        runtime.tasks.close()


def test_file_edit_and_patch_preserve_mixed_eols_and_eof(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        mixed = ws / "mixed_edit.txt"
        mixed.write_bytes(b"a\r\nb\nc\r\n")
        edit_out = tools._file_edit({
            "path": str(mixed),
            "edits": [{"old_text": "a\nb\nc\n", "new_text": "A\nB\nC\n"}],
        })
        assert edit_out.is_error is False
        assert mixed.read_bytes() == b"A\r\nB\nC\r\n"

        patched = ws / "mixed_patch.txt"
        patched.write_bytes(b"a\r\nb\nc\r\n")
        mixed_patch = (
            "--- a/mixed_patch.txt\n"
            "+++ b/mixed_patch.txt\n"
            "@@ -1,3 +1,3 @@\n"
            " a\n"
            "-b\n"
            "+B\n"
            " c\n"
        )
        patch_out = tools._file_patch({"cwd": str(ws), "patch": mixed_patch})
        assert patch_out.is_error is False
        assert patched.read_bytes() == b"a\r\nB\nc\r\n"

        noeol = ws / "noeol.txt"
        noeol.write_bytes(b"one\ntwo")
        noeol_patch = (
            "--- a/noeol.txt\n"
            "+++ b/noeol.txt\n"
            "@@ -1,2 +1,2 @@\n"
            " one\n"
            "-two\n"
            "\\ No newline at end of file\n"
            "+two changed\n"
            "\\ No newline at end of file\n"
        )
        noeol_out = tools._file_patch({"cwd": str(ws), "patch": noeol_patch})
        assert noeol_out.is_error is False
        assert noeol.read_bytes() == b"one\ntwo changed"

        gain_eol = ws / "gain_eol.txt"
        gain_eol.write_bytes(b"one\ntwo")
        gain_patch = (
            "--- a/gain_eol.txt\n"
            "+++ b/gain_eol.txt\n"
            "@@ -1,2 +1,2 @@\n"
            " one\n"
            "-two\n"
            "\\ No newline at end of file\n"
            "+two changed\n"
        )
        gain_out = tools._file_patch({"cwd": str(ws), "patch": gain_patch})
        assert gain_out.is_error is False
        assert gain_eol.read_bytes() == b"one\ntwo changed\n"
    finally:
        tools.close()
        runtime.tasks.close()


def test_file_delete_rejects_missing_or_blank_path(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    sentinel = ws / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    try:
        for args in ({}, {"path": ""}, {"path": "   "}, {"path": None}):
            out = tools._file_delete(args)
            assert out.is_error is True
        assert sentinel.exists()
    finally:
        tools.close()
        runtime.tasks.close()


def test_everything_search_excludes_noise_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, ws = _make_cfg(tmp_path)
    policy = PolicyEngine(cfg.policy)
    client = EverythingClient(cfg.native_tools.everything, policy)

    q_default = _build_everything_query_string("*.py", path_prefix=str(ws), exclude_noise=True)
    assert "!\\.venv\\" in q_default and "!\\__pycache__\\" in q_default and "!\\node_modules\\" in q_default

    # Explicit search mentioning .venv keeps .venv unexcluded
    q_explicit = _build_everything_query_string(".venv", path_prefix=str(ws), exclude_noise=True)
    assert "!\\.venv\\" not in q_explicit and "!\\__pycache__\\" in q_explicit

    # Result filtering works on es_cli / IPC paths as well
    fake_items = [
        {"path": str(ws / ".venv" / "lib" / "a.py"), "is_dir": False, "size": 10, "modified": None},
        {"path": str(ws / "__pycache__" / "b.cpython-313.pyc"), "is_dir": False, "size": 10, "modified": None},
        {"path": str(ws / "src" / "app.py"), "is_dir": False, "size": 20, "modified": None},
    ]
    monkeypatch.setattr(client, "_query_es_cli", lambda *a, **kw: fake_items)

    res_clean = client.search(query=".py", path_prefix=str(ws), exclude_noise=True)
    assert res_clean["ok"] is True
    assert res_clean["filtered_noise_count"] == 2
    assert [r["path"] for r in res_clean["results"]] == [str(ws / "src" / "app.py")]

    res_all = client.search(query=".py", path_prefix=str(ws), exclude_noise=False)
    assert res_all["filtered_noise_count"] == 0
    assert len(res_all["results"]) == 3


def test_gui_state_reports_screenshot_metadata_and_format(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        # Schema exposes image_format
        gui_schema = next(s for s in tools.all_tool_schemas() if s["name"] == "gui_state")
        assert "image_format" in gui_schema["inputSchema"]["properties"]

        # Mock minimal uiautomation & PIL.ImageGrab so test runs deterministically even headless
        fake_auto = types.ModuleType("uiautomation")

        class _Ctx:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Root:
            def GetChildren(self):
                return []

        fake_auto.UIAutomationInitializerInThread = _Ctx
        fake_auto.GetRootControl = lambda: _Root()
        monkeypatch.setitem(sys.modules, "uiautomation", fake_auto)
        monkeypatch.setattr("PIL.ImageGrab.grab", lambda **kw: Image.new("RGB", (640, 360), (40, 80, 120)))

        out_png = tools._gui_state({"screenshot": True, "image_format": "png"})
        assert out_png.is_error is False
        assert len(out_png.images) == 1 and out_png.images[0][1] == "image/png"
        shot = out_png.data["screenshot"]
        assert shot["attached"] is True
        assert shot["mime_type"] == "image/png"
        assert shot["bytes"] == len(out_png.images[0][0])
        assert shot["width"] == 640 and shot["height"] == 360

        out_off = tools._gui_state({"screenshot": False})
        assert len(out_off.images) == 0
        assert out_off.data["screenshot"] == {"attached": False, "reason": "disabled_by_request"}
    finally:
        tools.close()
        runtime.tasks.close()
