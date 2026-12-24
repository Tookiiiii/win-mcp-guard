from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from win_mcp_guard import json_fast
from win_mcp_guard.config import GuardConfig
from win_mcp_guard.event_bus import EventBus
from win_mcp_guard.everything import EverythingClient
from win_mcp_guard.gui_tools import GuiToolsMixin
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.office_readers import _read_xlsx_text
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.py_kernel import PyKernelManager
from win_mcp_guard.shell_pool import ShellPool
from win_mcp_guard.tool_types import _clean_subprocess_env
from win_mcp_guard.tools_builtin import BuiltinToolset


def _make_cfg(tmp_path: Path, **extra_roots: Path) -> tuple[GuardConfig, Path]:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    roots = [str(ws), *(str(p) for p in extra_roots.values())]
    cfg = GuardConfig.model_validate(
        {
            "server": {"mode": "standalone", "console_enabled": True},
            "oauth": {"enabled": False, "state_dir": str(tmp_path / "state")},
            "policy": {
                "mode": "turbo",
                "default_workspace": str(ws),
                "writable_roots": roots,
                "enable_write_outside_approval": False,
            },
            "approval": {"enabled": False},
            "audit": {"file": str(tmp_path / "audit.jsonl")},
            "native_tools": {
                "enable_gui_tools": False,
                "enable_browser_tools": False,
                "nudge_interval": 3,
                "nudge_cooldown_s": 0.0,
            },
        }
    )
    return cfg, ws


# ---------------------------------------------------------------------------
# 1. Fast JSON & EventBus Async Serialization
# ---------------------------------------------------------------------------


def test_json_fast_and_event_bus_async_serialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sample = {"ok": True, "msg": "性能测试 🚀", "nested": {"nums": [1, 2, 3]}}
    raw_b = json_fast.dumps_bytes(sample)
    raw_s = json_fast.dumps_str(sample)
    assert isinstance(raw_b, bytes)
    assert raw_b.decode("utf-8") == raw_s
    assert json_fast.loads(raw_b) == sample
    assert json_fast.loads(raw_s) == sample

    resp = json_fast.FastJSONResponse(sample)
    assert resp.media_type == "application/json"
    assert json_fast.loads(resp.body) == sample

    # Stdlib fallback when _orjson is unavailable
    monkeypatch.setattr(json_fast, "_orjson", None)
    assert json_fast.loads(json_fast.dumps_bytes(sample)) == sample
    assert json_fast.loads(json_fast.dumps_str(sample)) == sample
    monkeypatch.undo()

    # EventBus offloads JSON serialization to background writer thread and flushes on close
    audit_path = tmp_path / "events.jsonl"
    bus = EventBus(log_path=audit_path)
    for i in range(25):
        bus.emit(kind="decision", tool="file_read", outcome="allow", risk="low", summary=f"event-{i}")
    bus.close(timeout=2.0)

    lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 25
    assert json.loads(lines[0])["summary"] == "event-0"
    assert json.loads(lines[-1])["summary"] == "event-24"


# ---------------------------------------------------------------------------
# 2. Policy Unified Path Cache & Session Base Evaluation
# ---------------------------------------------------------------------------


def test_policy_unified_path_cache_and_base_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    cfg = GuardConfig.model_validate(
        {
            "policy": {
                "mode": "guarded_workspace",
                "default_workspace": str(ws_a),
                "writable_roots": [str(ws_a)],
                "enable_write_outside_approval": True,
            }
        }
    )
    policy = PolicyEngine(cfg.policy)

    calls = 0
    orig_resolve = policy.resolve_tool_paths

    def _counting_resolve(raw: str, base: Path | None = None) -> tuple[Path, Path]:
        nonlocal calls
        calls += 1
        return orig_resolve(raw, base=base)

    monkeypatch.setattr(policy, "resolve_tool_paths", _counting_resolve)

    target = str(ws_a / "demo.py")
    assert policy.forbidden_reason(target) is None
    assert policy.is_writable_path(target) is True
    assert policy._is_system_protected(target) is False
    # Unified cache should resolve only ONCE across all three checks
    assert calls == 1

    # Invalidating cache forces fresh resolution
    policy.invalidate_path_cache()
    assert policy.is_writable_path(target) is True
    assert calls == 2

    # Base workspace evaluation: relative write under ws_a allowed, under ws_b requires approval
    dec_a = policy.evaluate("file_write", {"path": "hello.txt", "content": "ok"}, base=ws_a)
    dec_b = policy.evaluate("file_write", {"path": "hello.txt", "content": "ok"}, base=ws_b)
    assert dec_a.action == "allow"
    assert dec_b.action == "approve"


# ---------------------------------------------------------------------------
# 3. EverythingClient IPC-First Priority & Zero Double-Check on Scandir
# ---------------------------------------------------------------------------


def test_everything_ipc_priority_and_no_double_scandir_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target_file = ws / "alpha_target.txt"
    target_file.write_text("hi", encoding="utf-8")
    cfg = GuardConfig.model_validate({"policy": {"default_workspace": str(ws), "writable_roots": [str(ws)]}})
    policy = PolicyEngine(cfg.policy)
    client = EverythingClient(cfg.native_tools.everything, policy)

    # 1. IPC runs BEFORE es.exe CLI when Everything is available on win32
    order: list[str] = []
    monkeypatch.setattr("win_mcp_guard.everything.sys.platform", "win32")
    monkeypatch.setattr(client, "_ensure_everything_running", lambda: True)
    monkeypatch.setattr(
        "win_mcp_guard.everything._query_everything_ipc_sync",
        lambda *_a, **_kw: (order.append("ipc") or (1, [{"path": str(target_file), "is_dir": False, "size": 2}])),
    )
    monkeypatch.setattr(
        client,
        "_query_es_cli",
        lambda *_a, **_kw: (order.append("es_cli") or [{"path": str(target_file), "is_dir": False, "size": 2}]),
    )
    res_ipc = client.search(query="alpha_target")
    assert res_ipc["ok"] is True
    assert res_ipc["engine"] == "everything_ipc"
    assert order == ["ipc"]

    # 2. scandir_fallback does not double-check forbidden_path on results
    monkeypatch.setattr(client, "_ensure_everything_running", lambda: False)
    monkeypatch.setattr(client, "_query_es_cli", lambda *_a, **_kw: None)

    forbid_calls: list[str] = []
    orig_is_forbid = policy.is_forbidden_path

    def _spy_forbid(raw: str, base: Path | None = None) -> bool:
        forbid_calls.append(raw)
        return orig_is_forbid(raw, base=base)

    monkeypatch.setattr(policy, "is_forbidden_path", _spy_forbid)
    res_scan = client.search(query="alpha_target", path_prefix=str(ws))
    assert res_scan["ok"] is True
    assert res_scan["engine"] == "scandir_fallback"
    assert len(res_scan["results"]) == 1
    # Path should not be checked again in the outer loop after scandir already filtered it
    target_checks = [p for p in forbid_calls if p.endswith("alpha_target.txt")]
    assert len(target_checks) <= 1


# ---------------------------------------------------------------------------
# 4. ShellPool Named Persistent Sessions, Isolation, Max Total & Process Group Kill
# ---------------------------------------------------------------------------


def test_shell_pool_named_persistent_sessions_and_isolation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    sub = ws / "subproj"
    sub.mkdir(parents=True)
    pool = ShellPool(tmp_path / "state", env_factory=_clean_subprocess_env, size=1)
    try:
        if sys.platform == "win32":
            set_cmd = "$env:WMG_PERSIST_VAR = 'hello123'; Set-Location 'subproj'"
            get_cmd = "Write-Output \"VAR=$($env:WMG_PERSIST_VAR)|DIR=$((Get-Location).Path)\""
        else:
            set_cmd = "export WMG_PERSIST_VAR=hello123; cd subproj"
            get_cmd = 'echo "VAR=$WMG_PERSIST_VAR|DIR=$(pwd)"'

        # Session "dev": set env var + cd subproj
        r1 = pool.run_session_steps("dev", [set_cmd], cwd=None, initial_cwd=ws, timeout_s=15)
        assert r1["steps"][0]["ok"] is True
        assert r1["session_restarted"] is True

        # Session "dev" follow-up with cwd=None: preserves both env var and subdir!
        r2 = pool.run_session_steps("dev", [get_cmd], cwd=None, initial_cwd=ws, timeout_s=15)
        assert r2["session_restarted"] is False
        out2 = r2["steps"][0]["stdout_bytes"].decode("utf-8", errors="replace")
        assert "VAR=hello123" in out2
        assert "subproj" in out2

        # Session "ops": completely isolated from "dev"
        r_ops = pool.run_session_steps("ops", [get_cmd], cwd=None, initial_cwd=ws, timeout_s=15)
        out_ops = r_ops["steps"][0]["stdout_bytes"].decode("utf-8", errors="replace")
        assert "VAR=hello123" not in out_ops
        assert "subproj" not in out_ops

        # Reset "dev": clears env var and returns to initial_cwd
        r_reset = pool.run_session_steps("dev", [get_cmd], cwd=None, initial_cwd=ws, timeout_s=15, reset=True)
        assert r_reset["session_restarted"] is True
        out_reset = r_reset["steps"][0]["stdout_bytes"].decode("utf-8", errors="replace")
        assert "VAR=hello123" not in out_reset
        assert "subproj" not in out_reset
    finally:
        pool.close()


def test_shell_pool_max_total_and_posix_pgroup_kill(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    pool = ShellPool(tmp_path / "state", env_factory=_clean_subprocess_env, size=1)
    try:
        # size=1 -> _max_total=2: acquiring 2 workers succeeds; 3rd times out instead of spawning unboundedly
        w1 = pool.acquire(timeout_s=5.0)
        w2 = pool.acquire(timeout_s=5.0)
        try:
            with pytest.raises(RuntimeError, match="exhausted"):
                pool.acquire(timeout_s=1.0)
        finally:
            pool.release(w1)
            pool.release(w2)

        if sys.platform != "win32":
            pid_file = ws / "child.pid"
            # Spawn a background child process inside the shell command and wait on it, then hit timeout
            cmd = f"sleep 30 & echo $! > '{pid_file}'; wait"
            ec, _, _, timed_out, _ = pool.run(cmd, cwd=ws, timeout_s=1)
            assert timed_out is True
            assert ec is None
            assert pid_file.exists()
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Give kernel a brief moment to reap the SIGKILLed process group
            time.sleep(0.15)
            alive = True
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
            except PermissionError:
                alive = True
            if alive:
                # Re-check in case it's a zombie not yet reaped
                stat_path = Path(f"/proc/{child_pid}/stat")
                if stat_path.exists() and " Z " in stat_path.read_text(encoding="utf-8", errors="ignore"):
                    alive = False
            assert alive is False, f"Grandchild process {child_pid} leaked after timeout!"
    finally:
        pool.close()


# ---------------------------------------------------------------------------
# 5. PyKernel Slot Reuse
# ---------------------------------------------------------------------------


def test_py_kernel_slot_reuse_and_persistence(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    mgr = PyKernelManager(tmp_path / "state", env_factory=_clean_subprocess_env)
    try:
        r1 = mgr.run("calc", "x = 40 + 2\nprint(x)", cwd=ws, python_executable=sys.executable, timeout_s=10)
        assert r1["exit_code"] == 0
        assert "42" in r1["stdout_bytes"].decode("utf-8")

        for i in range(5):
            r = mgr.run("calc", f"x += 1\nprint(x, {i})", cwd=ws, python_executable=sys.executable, timeout_s=10)
            assert r["exit_code"] == 0
            assert f"{43 + i} {i}" in r["stdout_bytes"].decode("utf-8")

        # Verify no per-request out_*.txt files accumulated; only fixed slot_out.txt/slot_err.txt
        kernel_dirs = list((tmp_path / "state" / "py_kernel").iterdir())
        assert len(kernel_dirs) == 1
        files = {p.name for p in kernel_dirs[0].iterdir()}
        assert "slot_out.txt" in files
        assert "slot_err.txt" in files
        assert not any(name.startswith("out_") for name in files)
    finally:
        mgr.close()


# ---------------------------------------------------------------------------
# 6. Multi-Session MCP Content / Workspace / Task / Steering Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_multi_session_workspace_task_and_steering_isolation(tmp_path: Path) -> None:
    ws_a = tmp_path / "proj_a"
    ws_b = tmp_path / "proj_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "marker.txt").write_text("ALPHA_WORKSPACE", encoding="utf-8")
    (ws_a / "extra.txt").write_text("ALPHA_EXTRA", encoding="utf-8")
    (ws_b / "marker.txt").write_text("BETA_WORKSPACE", encoding="utf-8")
    (ws_b / "extra.txt").write_text("BETA_EXTRA", encoding="utf-8")

    cfg, _ = _make_cfg(tmp_path, a=ws_a, b=ws_b)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async def _rpc(client: httpx.AsyncClient, method: str, params: dict[str, Any], sid: str | None = None, req_id: int = 1):
        headers = {"Mcp-Session-Id": sid} if sid else {}
        resp = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
        )
        assert resp.status_code == 200
        return resp, resp.json()

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
            # Initialize two distinct MCP sessions
            r_init_a, _ = await _rpc(client, "initialize", {"protocolVersion": "2025-03-26"}, req_id=1)
            r_init_b, _ = await _rpc(client, "initialize", {"protocolVersion": "2025-03-26"}, req_id=2)
            sid_a = r_init_a.headers["Mcp-Session-Id"]
            sid_b = r_init_b.headers["Mcp-Session-Id"]
            assert sid_a != sid_b

            # Session A binds ws_a via task_context(bind_workspace) + begins Task A
            _, res_bind = await _rpc(
                client,
                "tools/call",
                {"name": "task_context", "arguments": {"action": "bind_workspace", "workspace": str(ws_a)}},
                sid=sid_a,
            )
            assert json.loads(res_bind["result"]["content"][0]["text"])["ok"] is True

            _, res_ta = await _rpc(
                client,
                "tools/call",
                {"name": "task_begin", "arguments": {"title": "Task A", "workspace": str(ws_a)}},
                sid=sid_a,
            )
            tid_a = json.loads(res_ta["result"]["content"][0]["text"])["task_id"]

            # Session B begins Task B bound to ws_b (must NOT pause Task A!)
            _, res_tb = await _rpc(
                client,
                "tools/call",
                {"name": "task_begin", "arguments": {"title": "Task B", "workspace": str(ws_b)}},
                sid=sid_b,
            )
            tid_b = json.loads(res_tb["result"]["content"][0]["text"])["task_id"]
            assert tid_a != tid_b
            assert runtime.tasks.get_task(tid_a)["status"] == "active"
            assert runtime.tasks.get_task(tid_b)["status"] == "active"

            # Relative file_read and batch file_read resolve strictly inside each session's workspace!
            _, rd_a = await _rpc(
                client,
                "tools/call",
                {"name": "file_read", "arguments": {"paths": ["marker.txt", "extra.txt"]}},
                sid=sid_a,
            )
            _, rd_b = await _rpc(
                client,
                "tools/call",
                {"name": "file_read", "arguments": {"paths": ["marker.txt", "extra.txt"]}},
                sid=sid_b,
            )
            data_a = json.loads(rd_a["result"]["content"][0]["text"])
            data_b = json.loads(rd_b["result"]["content"][0]["text"])
            assert "ALPHA_WORKSPACE" in data_a["files"][0]["content"]
            assert "ALPHA_EXTRA" in data_a["files"][1]["content"]
            assert "BETA_WORKSPACE" in data_b["files"][0]["content"]
            assert "BETA_EXTRA" in data_b["files"][1]["content"]

            # Relative file_write creates file inside respective session workspace
            await _rpc(
                client,
                "tools/call",
                {"name": "file_write", "arguments": {"path": "out.txt", "content": "from-A"}},
                sid=sid_a,
            )
            await _rpc(
                client,
                "tools/call",
                {"name": "file_write", "arguments": {"path": "out.txt", "content": "from-B"}},
                sid=sid_b,
            )
            assert (ws_a / "out.txt").read_text(encoding="utf-8") == "from-A"
            assert (ws_b / "out.txt").read_text(encoding="utf-8") == "from-B"

            # Nudge streak isolation: nudge_interval=3 -> 2 calls per session (4 total) should NOT nudge!
            assert "_live_console_nudge" not in data_a
            assert "_live_console_nudge" not in data_b

            # task_report without task_id targets each session's own task
            _, rep_a = await _rpc(
                client,
                "tools/call",
                {"name": "task_report", "arguments": {"report": "progress on A"}},
                sid=sid_a,
            )
            _, rep_b = await _rpc(
                client,
                "tools/call",
                {"name": "task_report", "arguments": {"report": "progress on B"}},
                sid=sid_b,
            )
            assert json.loads(rep_a["result"]["content"][0]["text"])["task_id"] == tid_a
            assert json.loads(rep_b["result"]["content"][0]["text"])["task_id"] == tid_b

            # Session-scoped steering note: targeted at sid_a MUST NOT be stolen by sid_b
            runtime.tasks.add_user_note("secret steer for A", session_id=sid_a, mode="whisper")
            _, rd_b2 = await _rpc(
                client,
                "tools/call",
                {"name": "file_read", "arguments": {"path": "marker.txt"}},
                sid=sid_b,
            )
            assert "_console_user_notes" not in json.loads(rd_b2["result"]["content"][0]["text"])

            _, rd_a2 = await _rpc(
                client,
                "tools/call",
                {"name": "file_read", "arguments": {"path": "marker.txt"}},
                sid=sid_a,
            )
            a2_payload = json.loads(rd_a2["result"]["content"][0]["text"])
            assert "_console_user_notes" in a2_payload
            assert a2_payload["_console_user_notes"]["notes"][0]["message"] == "secret steer for A"

            # tools/list cache invalidates immediately on tool_controls.update
            _, tl1 = await _rpc(client, "tools/list", {}, sid=sid_a)
            names1 = {t["name"] for t in tl1["result"]["tools"]}
            assert "file_delete" in names1
            runtime.tool_controls.update({"file_delete": False})
            _, tl2 = await _rpc(client, "tools/list", {}, sid=sid_a)
            names2 = {t["name"] for t in tl2["result"]["tools"]}
            assert "file_delete" not in names2

            # DELETE /mcp clears transient session context without removing tasks
            r_del = await client.delete("/mcp", headers={"Mcp-Session-Id": sid_a})
            assert r_del.status_code == 200
            assert runtime.tasks.get_session_workspace(sid_a) is None
            assert runtime.tasks.get_task(tid_a) is not None
    finally:
        runtime.toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()


# ---------------------------------------------------------------------------
# 7. file_edit: Tolerant Matching, Optional sha256, Closest-Lines Hint & Locking
# ---------------------------------------------------------------------------


def test_file_edit_tolerant_matching_sha256_hint_and_concurrent_locks(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    policy = PolicyEngine(cfg.policy)
    native = NativeToolsRegistry(cfg, policy)
    tools = BuiltinToolset(cfg, policy, native)
    try:
        # 1. sha256 optimistic concurrency (optional when omitted, strict when supplied)
        f = ws / "app.py"
        f.write_text("class App:\n    def run(self):   \n        value = 1\n        return value\n", encoding="utf-8")

        rd = tools._file_read({"path": str(f)})
        assert rd.is_error is False
        sha1 = rd.data["sha256"]
        assert len(sha1) == 64

        # Stale sha256 is rejected without mutating file
        stale = tools._file_edit({
            "path": str(f),
            "expected_sha256": "0" * 64,
            "edits": [{"old_text": "value = 1", "new_text": "value = 2"}],
        })
        assert stale.is_error is True
        assert stale.data["stale_file"] is True
        assert stale.data["actual_sha256"] == sha1
        assert "value = 1" in f.read_text(encoding="utf-8")

        # Valid 12-char prefix succeeds and returns updated sha256
        # Tier 2 trailing_whitespace match (file has trailing spaces on `def run(self):   `)
        ed_t2 = tools._file_edit({
            "path": str(f),
            "expected_sha256": sha1[:12],
            "edits": [{"old_text": "    def run(self):\n        value = 1", "new_text": "    def run(self):\n        value = 2"}],
        })
        assert ed_t2.is_error is False
        assert ed_t2.data["match_mode"] == "trailing_whitespace"
        assert ed_t2.data["sha256"] != sha1
        assert "value = 2" in f.read_text(encoding="utf-8")

        # Tier 3 relative_indent match + auto-reindent of new_text (zero-friction without expected_sha256)
        ed_t3 = tools._file_edit({
            "path": str(f),
            "edits": [{
                "old_text": "def run(self):\n    value = 2\n    return value",
                "new_text": "def run(self):\n    value = 99\n    return value * 2",
            }],
        })
        assert ed_t3.is_error is False
        assert ed_t3.data["match_mode"] == "relative_indent"
        updated_txt = f.read_text(encoding="utf-8")
        assert "    def run(self):\n        value = 99\n        return value * 2" in updated_txt

        # Failed edit returns closest_lines hint
        miss = tools._file_edit({
            "path": str(f),
            "edits": [{"old_text": "return value * 9999", "new_text": "return 0"}],
        })
        assert miss.is_error is True
        assert "closest_lines" in miss.data
        assert any("return value * 2" in ln for ln in miss.data["closest_lines"])

        # Concurrent edits to same file serialize cleanly via striped path locks
        cf = ws / "concurrent.txt"
        cf.write_text("\n".join(f"ITEM_{i}=0" for i in range(20)) + "\n", encoding="utf-8")
        errors: list[str] = []

        def _worker(idx: int) -> None:
            res = tools._file_edit({
                "path": str(cf),
                "edits": [{"old_text": f"ITEM_{idx}=0", "new_text": f"ITEM_{idx}=1"}],
            })
            if res.is_error:
                errors.append(str(res.data))

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        final_cf = cf.read_text(encoding="utf-8")
        for i in range(20):
            assert f"ITEM_{i}=1" in final_cf

        # Large file fast change receipt (3,000 lines)
        big = ws / "big.txt"
        big.write_text("\n".join(f"line_{i:04d} = {i}" for i in range(3000)) + "\n", encoding="utf-8")
        t0 = time.perf_counter()
        ed_big = tools._file_edit({
            "path": str(big),
            "edits": [{"old_text": "line_1500 = 1500", "new_text": "line_1500 = 9999"}],
        })
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert ed_big.is_error is False
        assert ed_big.data["changes"][0]["line_start"] == 1501
        assert elapsed_ms < 500.0
    finally:
        tools.close()


# ---------------------------------------------------------------------------
# 8. Streaming XLSX Reader
# ---------------------------------------------------------------------------


def test_xlsx_streaming_reader_truncation_and_sparse_columns(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "large.xlsx"
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    rows_xml = [
        f'<row r="1"><c r="A1" t="s"><v>0</v></c><c r="D1" t="inlineStr"><is><t>ColD</t></is></c></row>'
    ]
    for i in range(2, 1202):
        rows_xml.append(
            f'<row r="{i}"><c r="A{i}" t="s"><v>1</v></c><c r="D{i}"><v>{i}</v></c></row>'
        )

    sheet_xml = f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{ns}"><sheetData>{"".join(rows_xml)}</sheetData></worksheet>'
    shared_xml = f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{ns}" count="2" uniqueCount="2"><si><t>HeaderA</t></si><si><t>RowVal</t></si></sst>'
    wb_xml = f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{ns}" xmlns:r="{r_ns}"><sheets><sheet name="BigSheet" sheetId="1" r:id="rId1"/></sheets></workbook>'
    rels_xml = '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'

    with zipfile.ZipFile(xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", shared_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    res = _read_xlsx_text(xlsx_path, max_rows_per_sheet=100)
    assert res["ok"] is True
    assert res["truncated"] is True
    assert res["truncated_rows_sheets"] == ["BigSheet"]
    lines = res["content"].splitlines()
    assert lines[0] == "=== Sheet: BigSheet ==="
    # Sparse columns A & D separated by 3 tabs (A, empty B, empty C, D)
    assert lines[1] == "HeaderA\t\t\tColD"
    assert lines[2] == "RowVal\t\t\t2"
    assert "(truncated after 100 rows)" in lines[-1]


# ---------------------------------------------------------------------------
# 9. GUI O(1) HWND Lookup & Browser Context Cleanup + JPEG Passthrough
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gui_o1_hwnd_and_browser_context_cleanup_and_jpeg_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. GuiToolsMixin._find_uia_window tries ControlFromHandle(hwnd) FIRST
    fake_win = SimpleNamespace(Name="Target", NativeWindowHandle=12345)
    auto_mod = MagicMock()
    auto_mod.ControlFromHandle.return_value = fake_win
    gui = GuiToolsMixin()
    found = gui._find_uia_window(auto_mod, hwnd=12345)
    assert found is fake_win
    auto_mod.ControlFromHandle.assert_called_once_with(12345)
    auto_mod.GetRootControl.assert_not_called()

    # 2. BrowserToolsMixin closes displaced ephemeral context and passes small JPEG through
    cfg, _ = _make_cfg(tmp_path)
    policy = PolicyEngine(cfg.policy)
    native = NativeToolsRegistry(cfg, policy)
    tools = BuiltinToolset(cfg, policy, native)
    try:
        old_ctx = SimpleNamespace(browser=SimpleNamespace(is_connected=lambda: True), close=AsyncMock())
        old_page = SimpleNamespace(context=old_ctx, is_closed=lambda: False)
        tools._pw_pages["s1"] = old_page

        new_ctx = SimpleNamespace(pages=[], new_page=AsyncMock(), close=AsyncMock())
        new_page = SimpleNamespace(
            context=new_ctx,
            is_closed=lambda: False,
            goto=AsyncMock(),
            url="https://example.com",
            title=AsyncMock(return_value="Example"),
            inner_text=AsyncMock(return_value="hello page"),
            evaluate=AsyncMock(return_value=[]),
        )
        new_ctx.new_page.return_value = new_page
        monkeypatch.setattr(tools, "_ensure_persistent_profile_context", AsyncMock(return_value=new_ctx))

        res_open = await tools._browser_open({"url": "https://example.com", "session_id": "s1", "profile": "work"})
        assert res_open.is_error is False
        old_ctx.close.assert_awaited_once()

        # Generate tiny valid JPEG (< max_side & < passthrough_max_bytes) and verify zero re-encoding
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (320, 240), (10, 20, 30)).save(buf, format="JPEG", quality=75)
        raw_jpeg = buf.getvalue()
        new_page.screenshot = AsyncMock(return_value=raw_jpeg)

        enc_spy = MagicMock(side_effect=AssertionError("Should NOT re-encode small viewport JPEG!"))
        monkeypatch.setattr("win_mcp_guard.browser_tools._encode_image_for_llm", enc_spy)

        snap = await tools._browser_snapshot({"session_id": "s1", "screenshot": True})
        assert snap.is_error is False
        assert len(snap.images) == 1
        assert snap.images[0] == (raw_jpeg, "image/jpeg")
        enc_spy.assert_not_called()
    finally:
        tools.close()


# ---------------------------------------------------------------------------
# 10. PR #10 Hardening Regressions (Scoped Shell/Py Sessions, cwd='.', Grants, OAuth, Bind)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_session_scoped_shell_python_cwd_dot_and_cleanup(tmp_path: Path) -> None:
    ws_a = tmp_path / "ws_a"
    sub_a = ws_a / "nested_a"
    sub_a.mkdir(parents=True)
    ws_b = tmp_path / "ws_b"
    sub_b = ws_b / "nested_b"
    sub_b.mkdir(parents=True)

    cfg, _ = _make_cfg(tmp_path, a=ws_a, b=ws_b)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)

    async def _rpc(client: httpx.AsyncClient, method: str, params: dict[str, Any], sid: str | None = None, req_id: int = 1):
        headers = {"Mcp-Session-Id": sid} if sid else {}
        resp = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
        )
        assert resp.status_code == 200
        return resp, resp.json()

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
            # 1. bind_workspace without Mcp-Session-Id must fail honestly instead of faking ok=True
            _, r_nosid = await _rpc(
                client,
                "tools/call",
                {"name": "task_context", "arguments": {"action": "bind_workspace", "workspace": str(ws_a)}},
                sid=None,
            )
            p_nosid = json.loads(r_nosid["result"]["content"][0]["text"])
            assert p_nosid["ok"] is False

            # Initialize two distinct MCP sessions and bind distinct workspaces
            r_init_a, _ = await _rpc(client, "initialize", {"protocolVersion": "2025-03-26"}, req_id=1)
            r_init_b, _ = await _rpc(client, "initialize", {"protocolVersion": "2025-03-26"}, req_id=2)
            sid_a = r_init_a.headers["Mcp-Session-Id"]
            sid_b = r_init_b.headers["Mcp-Session-Id"]

            await _rpc(client, "tools/call", {"name": "task_context", "arguments": {"action": "bind_workspace", "workspace": str(ws_a)}}, sid=sid_a)
            await _rpc(client, "tools/call", {"name": "task_context", "arguments": {"action": "bind_workspace", "workspace": str(ws_b)}}, sid=sid_b)

            # 2. Both sessions use the SAME shell session name "dev": must be completely isolated
            if sys.platform == "win32":
                cd_a = "Set-Location 'nested_a'; $env:WHO = 'A'; Write-Output (Get-Location).Path"
                cd_b = "Set-Location 'nested_b'; $env:WHO = 'B'; Write-Output (Get-Location).Path"
                chk = 'Write-Output "WHO=$($env:WHO)|DIR=$((Get-Location).Path)"'
            else:
                cd_a = "cd nested_a; export WHO=A; pwd"
                cd_b = "cd nested_b; export WHO=B; pwd"
                chk = 'echo "WHO=$WHO|DIR=$(pwd)"'

            await _rpc(client, "tools/call", {"name": "run_shell", "arguments": {"command": cd_a, "session": "dev"}}, sid=sid_a)
            await _rpc(client, "tools/call", {"name": "run_shell", "arguments": {"command": cd_b, "session": "dev"}}, sid=sid_b)

            # Passing cwd="." (common LLM default) MUST preserve the session's current directory!
            _, chk_a = await _rpc(client, "tools/call", {"name": "run_shell", "arguments": {"command": chk, "cwd": ".", "session": "dev"}}, sid=sid_a)
            _, chk_b = await _rpc(client, "tools/call", {"name": "run_shell", "arguments": {"command": chk, "cwd": ".", "session": "dev"}}, sid=sid_b)
            pa = json.loads(chk_a["result"]["content"][0]["text"])
            pb = json.loads(chk_b["result"]["content"][0]["text"])
            assert "WHO=A" in pa["stdout"] and "nested_a" in pa["stdout"]
            assert "WHO=B" in pb["stdout"] and "nested_b" in pb["stdout"]
            assert pa["shell_sessions"] == ["dev"]
            assert pb["shell_sessions"] == ["dev"]

            # 3. Both sessions use the SAME python session name "main": must be completely isolated
            await _rpc(client, "tools/call", {"name": "run_python", "arguments": {"code": "val = 'from_A'", "session": "main"}}, sid=sid_a)
            await _rpc(client, "tools/call", {"name": "run_python", "arguments": {"code": "val = 'from_B'", "session": "main"}}, sid=sid_b)
            _, py_a = await _rpc(client, "tools/call", {"name": "run_python", "arguments": {"code": "print(val)", "session": "main"}}, sid=sid_a)
            _, py_b = await _rpc(client, "tools/call", {"name": "run_python", "arguments": {"code": "print(val)", "session": "main"}}, sid=sid_b)
            assert "from_A" in json.loads(py_a["result"]["content"][0]["text"])["stdout"]
            assert "from_B" in json.loads(py_b["result"]["content"][0]["text"])["stdout"]

            # 4. machine_profile reflects current session's workspace & active task; complete_task unbinds session task
            _, ta = await _rpc(client, "tools/call", {"name": "task_begin", "arguments": {"title": "Alpha Only"}}, sid=sid_a)
            tid_a = json.loads(ta["result"]["content"][0]["text"])["task_id"]
            _, prof_a = await _rpc(client, "tools/call", {"name": "machine_profile", "arguments": {"section": "guard"}}, sid=sid_a)
            guard_a = json.loads(prof_a["result"]["content"][0]["text"])["data"]
            assert guard_a["session_workspace"] == str(ws_a.resolve())
            assert guard_a["active_task"]["task_id"] == tid_a

            await _rpc(client, "tools/call", {"name": "task_context", "arguments": {"action": "complete", "summary": "done"}}, sid=sid_a)
            sess_a_info = next(s for s in runtime.tasks.list_sessions() if s["session_id"] == sid_a)
            assert sess_a_info["active_task_id"] is None

            # 5. DELETE /mcp tears down sid_a's shell & python workers without affecting sid_b
            r_del = await client.delete("/mcp", headers={"Mcp-Session-Id": sid_a})
            assert r_del.status_code == 200
            assert runtime.toolset._shell_pool.list_sessions(owner_id=sid_a) == []
            assert runtime.toolset._shell_pool.list_sessions(owner_id=sid_b) == ["dev"]
            assert runtime.toolset._py_kernels.list_sessions(owner_id=sid_a) == []
            assert len(runtime.toolset._py_kernels.list_sessions(owner_id=sid_b)) == 1
    finally:
        runtime.oauth.close()
        runtime.toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()


def test_suggested_grant_directory_uses_session_base_and_oauth_ordered_flush(tmp_path: Path) -> None:
    from win_mcp_guard.oauth import OAuthClient, OAuthServer

    # 1. suggested_grant_directory resolves relative write target against session workspace, not default_workspace
    ws_default = tmp_path / "default_ws"
    ws_session = tmp_path / "session_ws"
    ws_default.mkdir()
    ws_session.mkdir()
    cfg = GuardConfig.model_validate(
        {
            "oauth": {"enabled": True, "state_dir": str(tmp_path / "state")},
            "policy": {
                "mode": "guarded_workspace",
                "default_workspace": str(ws_default),
                "writable_roots": [str(ws_default)],
                "enable_write_outside_approval": True,
            },
        }
    )
    policy = PolicyEngine(cfg.policy)
    dec = policy.evaluate("file_write", {"path": "sub/report.txt", "content": "hi"}, base=ws_session)
    assert dec.action == "approve"
    grant_dir = policy.suggested_grant_directory(dec, base=ws_session)
    assert grant_dir == str((ws_session / "sub").resolve())

    # 2. OAuth ordered persistence + flush guarantees latest generation wins without race overwrite
    bus = EventBus()
    from win_mcp_guard.redactor import SecretRedactor

    redactor = SecretRedactor(cfg.redactor)
    oauth = OAuthServer(cfg, event_bus=bus, redactor=redactor)
    try:
        for i in range(15):
            with oauth._lock:
                oauth._clients[f"cid_{i}"] = OAuthClient(
                    client_id=f"cid_{i}",
                    redirect_uris=["http://127.0.0.1/cb"],
                    client_name=f"client-{i}",
                    created_at=1000 + i,
                    approved=True,
                )
                oauth._save_clients_locked()
        oauth.flush()
    finally:
        oauth.close()

    reloaded = OAuthServer(cfg, event_bus=bus, redactor=redactor)
    try:
        assert len(reloaded._clients) == 15
        assert "cid_14" in reloaded._clients
    finally:
        reloaded.close()
        bus.close()
