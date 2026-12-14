from __future__ import annotations

import json
import re
import time
from pathlib import Path

import httpx
import pytest

from win_mcp_guard.config import (
    AuditConfig,
    EverythingToolConfig,
    GuardConfig,
    NativeToolsConfig,
    OAuthConfig,
    PolicyConfig,
    RedactorConfig,
    ServerConfig,
)
from win_mcp_guard.mcp_server import _format_tool_output, create_standalone_app
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.tokens import compress_log, estimate_tokens
from win_mcp_guard.tools_builtin import BuiltinToolset, ToolOutput


def _make_cfg(tmp_path: Path, *, tool_profile: str = "full", disabled_tools: list[str] | None = None) -> tuple[GuardConfig, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        server=ServerConfig(mode="standalone", listen_host="127.0.0.1", listen_port=18769, console_enabled=False),
        oauth=OAuthConfig(
            enabled=True,
            secrets_file=str(tmp_path / "secrets.local.json"),
            state_dir=str(tmp_path / "state"),
            allow_localhost_no_auth=True,
        ),
        policy=PolicyConfig(mode="turbo", default_workspace=str(ws), writable_roots=[str(ws)]),
        redactor=RedactorConfig(enabled=True, max_response_chars=120_000, inline_spillover_chars=16_000, inline_spillover_tokens=6_000),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=False,
            enable_browser_tools=False,
            tool_profile=tool_profile,  # type: ignore[arg-type]
            disabled_tools=disabled_tools or [],
            everything=EverythingToolConfig(enabled=True, auto_start_everything=False, fallback_scan_roots=[str(ws)]),
        ),
        audit=AuditConfig(log_path=str(tmp_path / "logs/audit.jsonl")),
    )
    cfg.base_dir = tmp_path
    return cfg, ws


def test_tokens_estimate_and_compress_log() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("你好世界") >= 4
    big = ("普通中文日志 line=12345 ok\n") * 20_000  # > 400KB
    t0 = time.perf_counter()
    est = estimate_tokens(big)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert est > 100_000
    assert elapsed_ms < 50.0

    noisy = (
        "\x1b[32mINFO start\x1b[0m\n"
        + ("same repeating line\n" * 50)
        + "".join(f"Downloading chunk {i}/100 ({i}%)\n" for i in range(1, 21))
        + "Traceback (most recent call last):\n"
        + "".join(f'  File "mod_{i}.py", line {i}, in fn_{i}\n    call()\n' for i in range(1, 8))
        + "RuntimeError: boom\n"
    )
    comp = compress_log(noisy)
    assert "\x1b[" not in comp
    assert "重复" in comp
    assert "相似行" in comp
    assert "中间栈帧" in comp
    assert "RuntimeError: boom" in comp


@pytest.mark.asyncio
async def test_smart_spillover_compresses_preview_and_reads_via_short_handle(tmp_path: Path) -> None:
    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    try:
        runtime.tasks.begin_task(title="Spill 测试", goal="验证短句柄与压缩预览")
        # 50,000 repeating lines -> > 1MB raw output
        raw_log = (
            "HEAD_START_MARKER\n"
            + ("noisy repeated warning line\n" * 40_000)
            + "MIDDLE_NEEDLE_MARKER_42\n"
            + ("noisy repeated tail line\n" * 10_000)
            + "TAIL_END_MARKER\n"
        )
        rpc = _format_tool_output(
            1,
            ToolOutput({"ok": True, "exit_code": 0, "stdout": raw_log, "stderr": ""}),
            runtime=runtime,
            tool_name="run_shell",
        )
        preview = rpc["result"]["content"][0]["text"]
        assert len(preview) < 5_000
        assert "重复" in preview
        assert "TAIL_END_MARKER" in preview
        m = re.search(r"Full output handle: (spill:[0-9a-f]{6})", preview)
        assert m is not None, f"Missing short handle in preview: {preview}"
        handle = m.group(1)

        # Resume brief records recent spill handles
        brief = runtime.tasks.get_resume_brief()
        assert any(s["handle"] == handle for s in brief.get("recent_spills", []))

        # Read spilled file via short handle `spill:xxxxxx` through MCP endpoint
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18769") as client:
            r = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "file_read",
                        "arguments": {"path": handle, "start_line": 1, "end_line": 10},
                    },
                },
            )
            data = json.loads(r.json()["result"]["content"][0]["text"])
            assert data["ok"] is True
            assert "HEAD_START_MARKER" in data["content"]

            # Grep directly on `spill:xxxxxx` handle finds middle needle!
            rg_res = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "file_grep",
                        "arguments": {"cwd": handle, "query": "MIDDLE_NEEDLE_MARKER_42"},
                    },
                },
            )
            g_data = json.loads(rg_res.json()["result"]["content"][0]["text"])
            assert g_data["ok"] is True
            assert g_data["count"] >= 1
    finally:
        runtime.tasks.close()
        runtime.event_bus.close()


def test_file_outline_symbol_read_and_slim_edit_receipt(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    policy = PolicyEngine(cfg.policy, state_dir=cfg.resolve_local_path(cfg.oauth.state_dir))
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
    try:
        py_file = ws / "sample.py"
        py_file.write_text(
            'class Foo:\n'
            '    """Foo class doc."""\n\n'
            '    def bar(self, x: int) -> int:\n'
            '        """Double x."""\n'
            '        return x * 2\n\n'
            'def top_helper(a: str) -> str:\n'
            '    return a.strip()\n',
            encoding="utf-8",
        )
        out = tools._file_outline({"path": str(py_file)})
        assert out.is_error is False
        assert out.data["language"] == "python"
        sym_names = [s["name"] for s in out.data["symbols"]]
        assert sym_names == ["Foo", "Foo.bar", "top_helper"]

        sym_read = tools._file_read({"path": str(py_file), "symbol": "Foo.bar"})
        assert sym_read.is_error is False
        assert sym_read.data["symbol"] == "Foo.bar"
        assert sym_read.data["range"] == [4, 6]
        assert "return x * 2" in sym_read.data["content"]
        assert "top_helper" not in sym_read.data["content"]

        # Slim file_edit receipt vs full diff
        big_py = ws / "big.py"
        big_py.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 201)) + "\n", encoding="utf-8")
        old_block = "\n".join(f"line_{i} = {i}" for i in range(50, 90))
        new_block = "\n".join(f"line_{i} = {i * 10}" for i in range(50, 90))

        slim_res = tools._file_edit({"path": str(big_py), "edits": [{"old_text": old_block, "new_text": new_block}]})
        assert slim_res.is_error is False
        assert "diff" not in slim_res.data
        assert slim_res.data["replacements"] == 1
        assert len(slim_res.data["changes"]) == 1
        assert slim_res.data["changes"][0]["line_start"] == 50

        full_res = tools._file_edit({
            "path": str(big_py),
            "edits": [{"old_text": new_block, "new_text": old_block}],
            "return_diff": True,
        })
        assert full_res.is_error is False
        assert "diff" in full_res.data
        slim_len = len(json.dumps(slim_res.data, ensure_ascii=False, separators=(",", ":")))
        full_len = len(json.dumps(full_res.data, ensure_ascii=False, separators=(",", ":")))
        assert slim_len < full_len * 0.6
    finally:
        tools.close()


def test_job_disk_logging_bounded_memory_grep_and_cleanup(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    state_dir = cfg.resolve_local_path(cfg.oauth.state_dir)
    policy = PolicyEngine(cfg.policy, state_dir=state_dir)
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
    try:
        script = ws / "emit_lines.py"
        script.write_text(
            "print('EARLY_ERROR_LINE_001')\n"
            "for i in range(2, 1501):\n"
            "    print(f'normal_line_{i:04d}')\n"
            "print('FINAL_DONE_LINE_1501')\n",
            encoding="utf-8",
        )
        start_out = tools._job_start({"cwd": str(ws), "command": f"python {script.name}"})
        assert start_out.is_error is False
        job_id = start_out.data["job_id"]
        handle = start_out.data["handle"]
        log_path = Path(start_out.data["log_path"])

        # Wait for job to exit
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            job = tools._jobs[job_id]
            if job.finished_at is not None:
                break
            time.sleep(0.05)
        assert tools._jobs[job_id].finished_at is not None

        # Memory deque strictly bounded to <= 200 lines despite 1,501 lines emitted!
        assert len(tools._jobs[job_id].lines) <= 200
        assert log_path.is_file()

        # Plain tail gets final lines
        t_tail = tools._job_tail({"job_id": job_id, "lines": 20})
        assert "FINAL_DONE_LINE_1501" in t_tail.data["output"]
        assert t_tail.data["total_lines"] >= 1500

        # grep searches disk log and recovers line #1 even though it was evicted from 200-line RAM deque!
        t_grep = tools._job_tail({"job_id": job_id, "grep": "EARLY_ERROR_LINE_001"})
        assert "EARLY_ERROR_LINE_001" in t_grep.data["output"]

        # since_line incremental cursor works
        t_since = tools._job_tail({"job_id": job_id, "since_line": 1495, "lines": 20})
        assert "normal_line_1495" in t_since.data["output"]
        assert "EARLY_ERROR_LINE_001" not in t_since.data["output"]

        # file_read works directly on `job:<id>` short handle!
        r_handle = tools._file_read({"path": handle, "start_line": 1, "end_line": 3})
        assert r_handle.is_error is False
        assert "EARLY_ERROR_LINE_001" in r_handle.data["content"]

        # Cleanup deletes disk log file
        c_out = tools._job_cleanup({"job_id": job_id})
        assert c_out.data["removed_count"] == 1
        assert not log_path.exists()
    finally:
        tools.close()


@pytest.mark.asyncio
async def test_tool_schema_slimming_and_profiles(tmp_path: Path) -> None:
    # 1. Full schema descriptions are concise (<=160 chars, no title bloat) and well below v0.4.4 (~18.5k chars)
    cfg_full, _ = _make_cfg(tmp_path / "full", tool_profile="full")
    cfg_full.native_tools.enable_gui_tools = True
    cfg_full.native_tools.enable_browser_tools = True
    rt_full = GuardRuntime(cfg_full)
    tools_full = BuiltinToolset(cfg_full, rt_full.policy, rt_full.native_tools)
    try:
        full_schemas = tools_full.tool_schemas()
        for sc in full_schemas:
            assert len(sc.get("description", "")) <= 160, f"{sc['name']} description too long"
            assert "title" not in (sc.get("annotations") or {}), f"{sc['name']} still has annotations.title"
        full_chars = len(json.dumps(full_schemas, ensure_ascii=False, separators=(",", ":")))
        assert full_chars < 14_500, f"Expected full tools/list < 14,500 chars, got {full_chars}"
    finally:
        tools_full.close()
        rt_full.tasks.close()
        rt_full.event_bus.close()

    # 2. Dev profile trims GUI/Browser overhead sharply
    cfg_dev, _ = _make_cfg(tmp_path / "dev", tool_profile="dev")
    rt_dev = GuardRuntime(cfg_dev)
    tools_dev = BuiltinToolset(cfg_dev, rt_dev.policy, rt_dev.native_tools)
    try:
        dev_schemas = tools_dev.tool_schemas()
        dev_chars = len(json.dumps(dev_schemas, ensure_ascii=False, separators=(",", ":")))
        assert dev_chars < 10_500, f"Expected dev tools/list < 10,500 chars, got {dev_chars}"
    finally:
        tools_dev.close()
        rt_dev.tasks.close()
        rt_dev.event_bus.close()

    # 3. Minimal profile hides extra tools and rejects calls to disabled tools
    cfg_min, _ = _make_cfg(tmp_path / "min", tool_profile="minimal", disabled_tools=["run_python"])
    rt_min = GuardRuntime(cfg_min)
    app_min = create_standalone_app(rt_min)
    try:
        transport = httpx.ASGITransport(app=app_min)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18769") as client:
            r_list = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            min_tools = r_list.json()["result"]["tools"]
            min_chars = len(json.dumps(min_tools, ensure_ascii=False, separators=(",", ":")))
            assert min_chars < 6_500, f"Expected minimal tools/list < 6,500 chars, got {min_chars}"
            names = {t["name"] for t in min_tools}
            assert {"file_read", "file_outline", "file_edit", "run_shell"} <= names
            assert "file_tree" not in names
            assert "run_python" not in names

            r_call = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "run_python", "arguments": {"code": "print(1)"}},
                },
            )
            assert r_call.json()["result"]["isError"] is True
            assert "disabled" in r_call.json()["result"]["content"][0]["text"]
    finally:
        rt_min.tasks.close()
        rt_min.event_bus.close()
