"""Performance benchmark for WinMCP Guard.

Usage (from repo root with venv active):
    python scripts/bench_perf.py
"""
from __future__ import annotations

import asyncio
import gzip
import json
import random
import secrets
import shutil
import string
import sys
import tempfile
import time
from pathlib import Path

import httpx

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
from win_mcp_guard.event_bus import EventBus
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.redactor import SecretRedactor
from win_mcp_guard.task_store import TaskContinuityStore, TaskProgressEntry, TaskRecord, TaskStep
from win_mcp_guard.tools_builtin import BuiltinToolset, ToolOutput


def _ms(t0: float) -> str:
    return f"{(time.perf_counter() - t0) * 1000:.1f}ms"


def _make_cfg(tmp_dir: Path) -> tuple[GuardConfig, Path]:
    ws = tmp_dir / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        server=ServerConfig(mode="standalone", listen_host="127.0.0.1", listen_port=18770, console_enabled=True),
        oauth=OAuthConfig(
            enabled=True,
            secrets_file=str(tmp_dir / "secrets.local.json"),
            state_dir=str(tmp_dir / "state"),
            allow_localhost_no_auth=True,
        ),
        policy=PolicyConfig(
            mode="turbo",
            default_workspace=str(ws),
            writable_roots=[str(ws)],
        ),
        redactor=RedactorConfig(enabled=True, max_response_chars=120_000, inline_spillover_chars=16_000),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=True,
            enable_browser_tools=True,
            everything=EverythingToolConfig(enabled=True, auto_start_everything=False, fallback_scan_roots=[str(ws)]),
        ),
        audit=AuditConfig(log_path=str(tmp_dir / "logs/audit.jsonl")),
    )
    cfg.base_dir = tmp_dir
    return cfg, ws


def bench_redactor() -> None:
    rng = random.Random(42)
    r = SecretRedactor(RedactorConfig())
    for _ in range(8):
        r.add_exact_secret("".join(rng.choices(string.ascii_letters + string.digits, k=40)))
    line = "2026-12-14 INFO some log line C:\\Users\\x\\proj\\file.py value=12345 ok\n"
    data = {"ok": True, "stdout": line * (2_000_000 // len(line)), "stderr": ""}
    t0 = time.perf_counter()
    d, _ = r.scrub_json(data, truncate=False)
    print(f"scrub_json 2MB       : {_ms(t0)}")
    txt = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
    t0 = time.perf_counter()
    r.scrub_text(txt, truncate=False)
    print(f"scrub_text 2MB       : {_ms(t0)}")


def bench_task_store() -> None:
    td = Path(tempfile.mkdtemp(prefix="wmg_bench_task_"))
    try:
        s = TaskContinuityStore(td)
        now = time.time()
        for k in range(40):
            rec = TaskRecord(
                task_id=f"t{k}",
                title=f"task {k}",
                goal="g" * 200,
                steps=[TaskStep(f"step {i}") for i in range(10)],
                key_facts=[f"fact {i} " * 5 for i in range(24)],
                updated_at=now - k,
            )
            rec.entries = [
                TaskProgressEntry(secrets.token_hex(4), now, "progress", "p", "进度汇报 " * 20)
                for _ in range(120)
            ]
            s._tasks[rec.task_id] = rec
        s._active_task_id = "t0"
        s.flush()
        # Seed initial state file on disk for fair baseline
        with s._lock:
            if hasattr(s, "_save_locked"):
                s._save_locked()
            else:
                s._dirty = True
        s.flush()

        t0 = time.perf_counter()
        for _ in range(20):
            s.report_progress(report="x" * 100)
        print(f"report_progress x20  : {_ms(t0)}")

        t0 = time.perf_counter()
        for _ in range(20):
            s.add_user_note("hi", mode="whisper")
            s.pop_pending_user_notes(via_tool="x")
        print(f"whisper add+pop x20  : {_ms(t0)}")
        s.flush()
        if hasattr(s, "close"):
            s.close()
    finally:
        shutil.rmtree(td, ignore_errors=True)


def bench_event_bus() -> None:
    td = Path(tempfile.mkdtemp(prefix="wmg_bench_bus_"))
    try:
        bus = EventBus(log_path=td / "audit.jsonl", max_events=500)
        t0 = time.perf_counter()
        for i in range(1000):
            bus.emit(kind="decision", tool="file_read", outcome="allow", summary=f"ev-{i}")
        print(f"event_bus emit x1000 : {_ms(t0)}")
        if hasattr(bus, "close"):
            bus.close()
    finally:
        shutil.rmtree(td, ignore_errors=True)


def bench_file_tree_and_schema() -> None:
    td = Path(tempfile.mkdtemp(prefix="wmg_bench_tree_"))
    try:
        cfg, ws = _make_cfg(td)
        for d1 in range(12):
            p1 = ws / f"dir_{d1:02d}"
            p1.mkdir()
            for d2 in range(5):
                p2 = p1 / f"sub_{d2}"
                p2.mkdir()
                for f in range(15):
                    (p2 / f"file_{f:02d}.py").write_text("x = 1\n", encoding="utf-8")
        policy = PolicyEngine(cfg.policy)
        tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
        t0 = time.perf_counter()
        out = tools._file_tree({"cwd": str(ws), "max_depth": 4, "max_entries": 1500})
        print(f"file_tree ~960 items : {_ms(t0)} (ok={out.data.get('ok')})")

        schemas = tools.tool_schemas()
        schema_bytes = len(json.dumps(schemas, ensure_ascii=False, separators=(",", ":")))
        schema_gz = len(gzip.compress(json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), compresslevel=6))
        print(f"tools/list size      : {schema_bytes:,} chars ({len(schemas)} tools) | gzip: {schema_gz:,} bytes ({schema_gz/schema_bytes*100:.1f}%)")
        tools.close()
    finally:
        shutil.rmtree(td, ignore_errors=True)


def bench_shell_pool_and_py_kernel() -> None:
    td = Path(tempfile.mkdtemp(prefix="wmg_bench_exec_"))
    try:
        cfg, ws = _make_cfg(td)
        policy = PolicyEngine(cfg.policy)
        tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
        try:
            # Shell pool: warmup + 20 commands
            warm_cmd = "Write-Output 'warm'" if sys.platform == "win32" else "echo warm"
            tools._run_shell({"command": warm_cmd, "cwd": str(ws)})
            t0 = time.perf_counter()
            for i in range(20):
                cmd = f"Write-Output 'n-{i}'" if sys.platform == "win32" else f"echo n-{i}"
                out = tools._run_shell({"command": cmd, "cwd": str(ws)})
                assert not out.is_error
            sh_ms = (time.perf_counter() - t0) * 1000.0
            print(f"shell_pool x20       : {sh_ms:.1f}ms ({sh_ms/20:.1f}ms/cmd)")

            # Python kernel: warmup + 20 warm calls
            tools._run_python({"code": "import json, math", "cwd": str(ws), "session": "bench"})
            t1 = time.perf_counter()
            for i in range(20):
                out = tools._run_python({"code": f"int(math.sqrt({(i+1)*(i+1)}))", "cwd": str(ws), "session": "bench"})
                assert not out.is_error
            py_ms = (time.perf_counter() - t1) * 1000.0
            print(f"py_kernel x20 (warm) : {py_ms:.1f}ms ({py_ms/20:.1f}ms/call)")
        finally:
            tools.close()
    finally:
        shutil.rmtree(td, ignore_errors=True)


async def bench_event_loop_stall() -> None:
    td = Path(tempfile.mkdtemp(prefix="wmg_bench_stall_"))
    try:
        cfg, ws = _make_cfg(td)
        runtime = GuardRuntime(cfg)
        line = "2026-12-14 INFO big output line C:\\Users\\x\\proj\\file.py value=12345 ok\n"
        big_stdout = line * (2_000_000 // len(line))

        orig_call = BuiltinToolset.call

        async def _fake_call(self, tool_name, arguments):
            if tool_name == "file_list":
                return ToolOutput({"ok": True, "stdout": big_stdout, "stderr": ""})
            return await orig_call(self, tool_name, arguments)

        tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
        tools.call = _fake_call.__get__(tools, BuiltinToolset)  # type: ignore[method-assign]
        app = create_standalone_app(runtime, toolset=tools)

        gaps: list[float] = []
        stop = asyncio.Event()

        async def _ticker() -> None:
            last = time.perf_counter()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                gaps.append((now - last) * 1000.0)
                last = now

        tick_task = asyncio.create_task(_ticker())
        await asyncio.sleep(0.025)
        transport = httpx.ASGITransport(app=app)
        t0 = time.perf_counter()
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18770") as client:
            r = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "file_list", "arguments": {"path": str(ws)}},
                },
            )
            assert r.status_code == 200
        total_ms = (time.perf_counter() - t0) * 1000.0
        stop.set()
        await tick_task
        max_gap = max(gaps) if gaps else 0.0
        print(f"2MB E2E total        : {total_ms:.1f}ms")
        print(f"2MB event-loop stall : max_gap={max_gap:.1f}ms (target < 50ms)")
        runtime.tasks.flush()
        if hasattr(runtime.tasks, "close"):
            runtime.tasks.close()
        if hasattr(runtime.event_bus, "close"):
            runtime.event_bus.close()
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    print("=== WinMCP Guard Performance Benchmark ===")
    bench_redactor()
    bench_task_store()
    bench_event_bus()
    bench_file_tree_and_schema()
    bench_shell_pool_and_py_kernel()
    asyncio.run(bench_event_loop_stall())
