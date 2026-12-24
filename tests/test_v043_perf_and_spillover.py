from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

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
from win_mcp_guard.task_store import TaskContinuityStore
from win_mcp_guard.tools_builtin import BuiltinToolset, ToolOutput


def _make_cfg(tmp_path: Path, *, mode: str = "guarded_workspace") -> tuple[GuardConfig, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        server=ServerConfig(mode="standalone", listen_host="127.0.0.1", listen_port=18766, console_enabled=True),
        oauth=OAuthConfig(
            enabled=True,
            secrets_file=str(tmp_path / "secrets.local.json"),
            state_dir=str(tmp_path / "state"),
            allow_localhost_no_auth=True,
        ),
        policy=PolicyConfig(
            mode=mode,  # type: ignore[arg-type]
            default_workspace=str(ws),
            writable_roots=[str(ws)],
        ),
        redactor=RedactorConfig(enabled=True, max_response_chars=120_000, inline_spillover_chars=16_000),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=False,
            enable_browser_tools=False,
            everything=EverythingToolConfig(enabled=True, auto_start_everything=False, fallback_scan_roots=[str(ws)]),
        ),
        audit=AuditConfig(log_path=str(tmp_path / "logs/audit.jsonl")),
    )
    cfg.base_dir = tmp_path
    return cfg, ws


@pytest.mark.asyncio
async def test_spillover_preserves_full_200k_output_middle_marker_and_paginates(tmp_path: Path) -> None:
    """Regression test: >200k chars must spill intact (untruncated at 120k) while staying secret-scrubbed and readable."""
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)

    fake_token = "ghp_" + "9876543210abcdefghij9876543210ABCD"
    head_marker = "HEAD_UNIQUE_MARKER_001"
    middle_marker = "MIDDLE_UNIQUE_MARKER_500_中文校验"
    tail_marker = "TAIL_UNIQUE_MARKER_999"

    # Build a 210,000+ char multi-line log (exceeds both inline_spillover_chars=16k AND max_response_chars=120k)
    lines = [f"log-line-{i:04d}: " + ("A" * 195) for i in range(1, 1020)]
    lines[0] = f"{head_marker} first line payload"
    lines[500] = f"{middle_marker} secret={fake_token} payload"
    lines[-1] = f"{tail_marker} last line payload"
    full_payload = "\n".join(lines)
    assert len(full_payload) > 200_000

    # Format tool output directly via MCP formatter (simulating a >200k tool response with source_truncated=True)
    rpc = _format_tool_output(
        1,
        ToolOutput({"ok": True, "truncated": True, "content": full_payload}),
        runtime=runtime,
        tool_name="run_shell",
    )
    preview_text = rpc["result"]["content"][0]["text"]

    # 1. Inline preview is lean, exposes head & tail, notes source_truncated, and scrubs secret
    assert len(preview_text) < 5_000
    assert "WinMCP Guard Context Saver" in preview_text
    assert "source_truncated=true" in preview_text
    assert head_marker in preview_text
    assert tail_marker in preview_text
    assert fake_token not in preview_text

    # 2. Spilled disk file preserves FULL 200k+ output (NOT pre-truncated to 120k!) with real line breaks & scrubbed secret
    spill_files = list(runtime.tasks.spillover_dir.glob("*.txt"))
    assert len(spill_files) == 1
    spill_path = spill_files[0]
    spilled_disk = spill_path.read_text(encoding="utf-8")
    assert len(spilled_disk) > 200_000
    assert head_marker in spilled_disk
    assert middle_marker in spilled_disk
    assert tail_marker in spilled_disk
    assert fake_token not in spilled_disk
    assert "[REDACTED:GITHUB_TOKEN]" in spilled_disk
    assert spilled_disk.count("\n") > 1000

    # 3. Model can retrieve the middle marker by line range AND by char_offset pagination via file_read
    mid_idx = spilled_disk.index(middle_marker)
    mid_line = spilled_disk[:mid_idx].count("\n") + 1

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18766") as client:
        r_line = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "file_read",
                    "arguments": {"path": str(spill_path), "start_line": mid_line - 1, "end_line": mid_line + 1},
                },
            },
        )
        line_data = json.loads(r_line.json()["result"]["content"][0]["text"])
        assert line_data["ok"] is True
        assert middle_marker in line_data["content"]

        r_char = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "file_read",
                    "arguments": {"path": str(spill_path), "char_offset": max(0, mid_idx - 20), "max_chars": 200},
                },
            },
        )
        char_data = json.loads(r_char.json()["result"]["content"][0]["text"])
        assert char_data["ok"] is True
        assert char_data["unit"] == "chars"
        assert char_data["has_more"] is True
        assert char_data["next_char_offset"] == max(0, mid_idx - 20) + 200
        assert middle_marker in char_data["content"]

        # Also test char_offset on an ultra-long single-line UTF-8 file with Chinese characters
        one_line = ws / "single_line.txt"
        one_line.write_text(("甲" * 1000) + "核心标记XYZ" + ("乙" * 1000), encoding="utf-8")
        r_single = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "file_read",
                    "arguments": {"path": str(one_line), "char_offset": 995, "max_chars": 20},
                },
            },
        )
        single_data = json.loads(r_single.json()["result"]["content"][0]["text"])
        assert single_data["ok"] is True
        assert "核心标记XYZ" in single_data["content"]
        assert single_data["has_more"] is True


def test_resume_brief_omits_duplicate_handoff_by_default(tmp_path: Path) -> None:
    store = TaskContinuityStore(tmp_path / "state")
    store.begin_task(
        title="性能实测与精修",
        goal="减少上下文占用与磁盘重写",
        steps=["结果分页", "防抖写盘", "命令批跑"],
    )
    for i in range(6):
        store.report_progress(
            report=f"第 {i + 1} 轮验证完成，已定位关键瓶颈。",
            facts=[f"验证事实 #{i + 1}"],
            ruled_out=[f"已排除路径 #{i + 1}"],
            next_action="继续下一轮复测",
        )

    lean = store.get_resume_brief()
    full = store.get_resume_brief(include_handoff=True)
    assert "handoff_prompt" not in lean
    assert "handoff_prompt" in full
    lean_size = len(json.dumps(lean, ensure_ascii=False, separators=(",", ":")))
    full_size = len(json.dumps(full, ensure_ascii=False, separators=(",", ":")))
    assert lean_size < full_size * 0.80


def test_debounced_record_tool_activity_fast_and_flushes_cleanly(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    store = TaskContinuityStore(state_dir, flush_interval_s=30.0)
    try:
        # Seed non-trivial history (12 tasks x 30 entries)
        for t_idx in range(12):
            store.begin_task(title=f"历史任务 {t_idx}", goal="填充基准数据", steps=["步骤一", "步骤二"])
            for e_idx in range(30):
                store.report_progress(report=f"进度记录 {t_idx}-{e_idx} " + ("数据" * 20))

        # Drain background writer completely before starting the debounced burst so no
        # in-flight urgent write can race with the debounced activity calls.
        store.flush()
        assert store.flush() is False

        # 1. Burst 50 routine tool calls (debounced in memory)
        t0 = time.perf_counter()
        for _ in range(50):
            store.record_tool_activity(tool_name="file_read")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Debounced memory update should finish 50 calls in well under 100ms (previously >500ms of full JSON rewrites)
        assert elapsed_ms < 100.0
        assert store.get_task()["tool_calls_count"] == 50

        # 2. Explicit flush writes cleanly to disk so a fresh instance reloads exact count
        assert store.flush() is True
        assert store.flush() is False  # Already clean
        reloaded = TaskContinuityStore(state_dir)
        try:
            assert reloaded.get_task()["tool_calls_count"] == 50
        finally:
            reloaded.close()
    finally:
        store.close()


def test_file_patch_prevalidates_all_targets_atomically(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    policy = PolicyEngine(cfg.policy)
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))

    a_file = ws / "a.txt"
    b_file = ws / "b.txt"
    a_file.write_text("alpha\nbeta\n", encoding="utf-8")
    b_file.write_text("one\ntwo\n", encoding="utf-8")

    # Patch where a.txt matches cleanly, but b.txt fails context validation
    bad_patch = (
        "--- a/a.txt\n"
        "+++ b/a.txt\n"
        "@@ -1,2 +1,2 @@\n"
        "-alpha\n"
        "+ALPHA\n"
        " beta\n"
        "--- a/b.txt\n"
        "+++ b/b.txt\n"
        "@@ -1,2 +1,2 @@\n"
        "-DOES_NOT_EXIST\n"
        "+CHANGED\n"
        " two\n"
    )
    res_bad = tools._file_patch({"cwd": str(ws), "patch": bad_patch})
    assert res_bad.is_error is True
    assert "no files modified" in res_bad.data["error"]
    # Crucial: a.txt MUST remain untouched!
    assert a_file.read_text(encoding="utf-8") == "alpha\nbeta\n"
    assert b_file.read_text(encoding="utf-8") == "one\ntwo\n"

    # Now apply a valid multi-file patch
    good_patch = bad_patch.replace("-DOES_NOT_EXIST\n", "-one\n")
    res_ok = tools._file_patch({"cwd": str(ws), "patch": good_patch})
    assert res_ok.is_error is False
    assert len(res_ok.data["patched_files"]) == 2
    assert a_file.read_text(encoding="utf-8") == "ALPHA\nbeta\n"
    assert b_file.read_text(encoding="utf-8") == "CHANGED\ntwo\n"


def test_run_shell_batch_policy_strictest_wins(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path, mode="guarded_workspace")
    policy = PolicyEngine(cfg.policy)

    # Catastrophic command hidden at index 2 must be DENIED even if earlier commands are safe
    d_deny = policy.evaluate(
        "run_shell",
        {"cwd": str(ws), "commands": ["echo safe", "git status", "format C:"]},
    )
    assert d_deny.action == "deny"

    # High-risk command hidden in batch must require APPROVAL
    d_approve = policy.evaluate(
        "run_shell",
        {"cwd": str(ws), "commands": ["echo safe", "reg delete HKCU\\Software\\FakeTest"]},
    )
    assert d_approve.action == "approve"

    # Read-only batch allowed even in strict_readonly mode
    policy.set_mode("strict_readonly")
    d_ro = policy.evaluate(
        "run_shell",
        {"cwd": str(ws), "commands": ["echo one", "whoami", "git status"]},
    )
    assert d_ro.action == "allow"


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell batch runner test is Windows-specific")
def test_run_shell_batch_ordered_stateful_and_stop_on_error(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path, mode="turbo")
    policy = PolicyEngine(cfg.policy)
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))

    # 1. Clean stateful batch with Chinese text in a single PowerShell startup
    res_ok = tools._run_shell(
        {
            "cwd": str(ws),
            "commands": [
                "$x = 40",
                "Write-Output ($x + 2)",
                "Write-Output '中文输出正常'",
            ],
        }
    )
    assert res_ok.is_error is False
    assert res_ok.data["batch"] is True
    assert res_ok.data["executed_count"] == 3
    assert res_ok.data["not_executed"] == []
    assert res_ok.data["results"][1]["stdout"].strip() == "42"
    assert res_ok.data["results"][2]["stdout"].strip() == "中文输出正常"

    # 2. 10-command batch with intentional failure on #6 stops early and lists #7..#10 as not_executed
    cmds = [f"Write-Output 'step-{i}'" for i in range(1, 11)]
    cmds[5] = "cmd /c \"echo failing-step-6 & exit /b 7\""
    res_stop = tools._run_shell({"cwd": str(ws), "commands": cmds, "stop_on_error": True})
    assert res_stop.is_error is True
    assert res_stop.data["stopped_early"] is True
    assert res_stop.data["executed_count"] == 6
    assert res_stop.data["results"][5]["index"] == 6
    assert res_stop.data["results"][5]["ok"] is False
    assert res_stop.data["results"][5]["exit_code"] == 7
    assert [item["index"] for item in res_stop.data["not_executed"]] == [7, 8, 9, 10]


def _start_live_uvicorn(app) -> tuple[str, object, object]:
    import socket
    import threading
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", log_config=None, access_log=False)
    server = uvicorn.Server(uv_cfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server, th


@pytest.mark.asyncio
async def test_console_close_auto_shutdown_and_reload_grace(tmp_path: Path) -> None:
    import asyncio
    import threading

    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    shutdown_called = threading.Event()
    call_count = 0

    def _on_shutdown() -> None:
        nonlocal call_count
        call_count += 1
        shutdown_called.set()

    app = create_standalone_app(runtime, on_app_shutdown=_on_shutdown, close_grace_s=0.35)
    base_url, server, th = _start_live_uvicorn(app)
    hdrs = {"X-Guard-Local-Token": runtime.local_ui_token}

    try:
        async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=5.0) as client:
            # 1. Verify UI HTML exposes new close-behavior toggle and quit button
            r_ui = await client.get("/ui", params={"token": runtime.local_ui_token}, follow_redirects=True)
            assert r_ui.status_code == 200
            assert "closeBehaviorBtn" in r_ui.text
            assert "shutdownAppBtn" in r_ui.text
            assert "/api/local/console-closed" in r_ui.text

            # 2. Simulate F5 reload: connect real SSE, close TCP + send beacon, immediately reconnect -> MUST NOT shut down
            async with client.stream("GET", "/api/local/events", headers=hdrs) as s1:
                async for line in s1.aiter_lines():
                    if line.startswith("data:"):
                        hello = json.loads(line[5:].strip())
                        assert hello["guard"]["exit_on_console_close"] is True
                        assert hello["guard"]["can_shutdown"] is True
                        break

            await client.post("/api/local/console-closed", headers=hdrs, json={})
            async with client.stream("GET", "/api/local/events", headers=hdrs) as s2:
                async for line in s2.aiter_lines():
                    if line.startswith("data:"):
                        # Stay connected across the grace window (simulates F5 reload keeping SSE open)
                        await asyncio.sleep(0.55)
                        assert not shutdown_called.is_set()
                        break

            # 3. Now s2 closed with no reconnect -> grace timer fires and shuts down exactly once
            await asyncio.sleep(0.6)
            assert shutdown_called.is_set()
            assert call_count == 1
    finally:
        server.should_exit = True  # type: ignore[attr-defined]
        server.force_exit = True  # type: ignore[attr-defined]
        th.join(timeout=3.0)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_console_close_preference_disable_keeps_running_in_tray(tmp_path: Path) -> None:
    import asyncio
    import threading

    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    shutdown_called = threading.Event()
    app = create_standalone_app(runtime, on_app_shutdown=shutdown_called.set, close_grace_s=0.2)
    base_url, server, th = _start_live_uvicorn(app)
    hdrs = {"X-Guard-Local-Token": runtime.local_ui_token}

    try:
        async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=5.0) as client:
            # Disable auto-exit via preferences API
            r_pref = await client.post(
                "/api/local/preferences",
                headers=hdrs,
                json={"exit_on_console_close": False},
            )
            assert r_pref.status_code == 200
            assert r_pref.json()["guard"]["exit_on_console_close"] is False

            async with client.stream("GET", "/api/local/events", headers=hdrs) as s1:
                async for line in s1.aiter_lines():
                    if line.startswith("data:"):
                        break

            await client.post("/api/local/console-closed", headers=hdrs, json={})
            await asyncio.sleep(0.4)
            assert not shutdown_called.is_set()
    finally:
        server.should_exit = True  # type: ignore[attr-defined]
        server.force_exit = True  # type: ignore[attr-defined]
        th.join(timeout=3.0)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_console_explicit_shutdown_endpoint_security_and_trigger(tmp_path: Path) -> None:
    import asyncio
    import threading

    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    shutdown_called = threading.Event()
    app = create_standalone_app(runtime, on_app_shutdown=shutdown_called.set, close_grace_s=0.2)
    transport = httpx.ASGITransport(app=app)
    hdrs = {"X-Guard-Local-Token": runtime.local_ui_token}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18766") as client:
        # Blocked without token and blocked via Cloudflare Tunnel header
        assert (await client.post("/api/local/shutdown", json={})).status_code == 401
        assert (
            await client.post("/api/local/shutdown", headers={**hdrs, "CF-Ray": "external-ray"}, json={})
        ).status_code == 403
        assert not shutdown_called.is_set()

        # Valid localhost token triggers shutdown cleanly
        r_ok = await client.post("/api/local/shutdown", headers=hdrs, json={})
        assert r_ok.status_code == 200
        assert r_ok.json()["shutting_down"] is True
        await asyncio.sleep(0.25)
        assert shutdown_called.is_set()


@pytest.mark.asyncio
async def test_native_tool_failures_keep_jsonrpc_and_sse_transport_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)

    # Direct native-layer call: invalid argument type must become a dict error,
    # never an uncaught exception.
    direct = await runtime.native_tools.call(
        "everything_search",
        {"query": "x", "max_results": "abc"},
    )
    assert direct["ok"] is False
    assert "Native tool 'everything_search' failed" in direct["error"]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18766") as client:
        body = {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "everything_search",
                "arguments": {"query": "x", "max_results": "abc"},
            },
        }
        json_resp = await client.post("/mcp", json=body)
        assert json_resp.status_code == 200
        json_payload = json_resp.json()
        assert json_payload["result"]["isError"] is True
        assert "Native tool 'everything_search' failed" in json_payload["result"]["content"][0]["text"]

        # SSE transport must finish with a complete event, not an incomplete
        # chunked response caused by a handler exception.
        sse_resp = await client.post(
            "/mcp",
            json={**body, "id": 12},
            headers={"Accept": "text/event-stream"},
        )
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers["content-type"]
        data_lines = [line[6:] for line in sse_resp.text.splitlines() if line.startswith("data: ")]
        assert data_lines
        sse_payload = json.loads(data_lines[-1])
        assert sse_payload["result"]["isError"] is True
        assert "Native tool 'everything_search' failed" in sse_payload["result"]["content"][0]["text"]

    # Even an unexpected exception escaping the toolset must not tear down
    # the JSON-RPC transport; it becomes a protocol-level -32603 error.
    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(runtime.toolset, "call", _boom)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18766") as client:
        boom_body = {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "file_read", "arguments": {"path": str(ws / "missing.txt")}},
        }
        boom_json = await client.post("/mcp", json=boom_body)
        assert boom_json.status_code == 200
        assert boom_json.json()["error"]["code"] == -32603

        boom_sse = await client.post(
            "/mcp",
            json={**boom_body, "id": 14},
            headers={"Accept": "text/event-stream"},
        )
        assert boom_sse.status_code == 200
        boom_lines = [line[6:] for line in boom_sse.text.splitlines() if line.startswith("data: ")]
        assert boom_lines
        boom_payload = json.loads(boom_lines[-1])
        assert boom_payload["error"]["code"] == -32603
