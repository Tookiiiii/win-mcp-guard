from __future__ import annotations

import asyncio
import json
import random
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
from win_mcp_guard.event_bus import EventBus
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.proxy import GuardRuntime


def _make_cfg(tmp_path: Path) -> tuple[GuardConfig, Path]:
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
        policy=PolicyConfig(mode="guarded_workspace", default_workspace=str(ws), writable_roots=[str(ws)]),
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


def _legacy_counts(events) -> dict[str, int]:
    counts = {"allow": 0, "approved": 0, "denied": 0, "redacted": 0, "task": 0}
    for ev in events:
        if ev.kind == "task":
            counts["task"] += 1
        elif ev.outcome == "allow":
            counts["allow"] += 1
        elif ev.outcome == "approved":
            counts["approved"] += 1
        elif ev.outcome in {"denied", "deny", "timeout"}:
            counts["denied"] += 1
        elif ev.outcome == "redacted":
            counts["redacted"] += 1
    return counts


def test_event_bus_emit_fast_and_incremental_counts_exact(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "audit.jsonl"
    bus = EventBus(log_path=log_path, max_events=80, max_bytes=32_000, backup_count=2)
    rng = random.Random(99)
    kinds = ["decision", "approval", "redaction", "task", "system"]
    outcomes = ["allow", "approved", "denied", "deny", "timeout", "redacted", "info", "pending"]

    try:
        t0 = time.perf_counter()
        for i in range(1000):
            bus.emit(
                kind=rng.choice(kinds),
                tool="file_read",
                outcome=rng.choice(outcomes),
                summary=f"event-{i}",
            )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 150.0, f"1000 emits took {elapsed_ms:.1f}ms"

        # Incremental counts must match full ring-buffer scan after heavy overflow
        assert bus.counts() == _legacy_counts(bus.recent(500))

        bus.flush()
        assert log_path.exists()
        # Rotation should have triggered given 1000 lines > 32KB
        rotated = log_path.with_name(f"{log_path.name}.1")
        assert rotated.exists()
    finally:
        bus.close()


@pytest.mark.asyncio
async def test_console_sse_coalesces_burst_task_updates(tmp_path: Path) -> None:
    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    base_url, server, th = _start_live_uvicorn(app)
    hdrs = {"X-Guard-Local-Token": runtime.local_ui_token}

    received_task_states: list[dict] = []
    ready = asyncio.Event()

    async def _reader(client: httpx.AsyncClient) -> None:
        cur_event = ""
        async with client.stream("GET", "/api/local/events", headers=hdrs) as stream:
            async for line in stream.aiter_lines():
                if line.startswith("event:"):
                    cur_event = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    data = json.loads(line.split(":", 1)[1].strip())
                    if cur_event == "hello":
                        ready.set()
                    elif cur_event == "task_state":
                        received_task_states.append(data)

    try:
        async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=10.0) as client:
            reader_task = asyncio.create_task(_reader(client))
            await asyncio.wait_for(ready.wait(), timeout=3.0)

            runtime.tasks.begin_task(title="SSE 合并测试", goal="高频汇报应合并为极少快照")
            for i in range(10):
                runtime.tasks.report_progress(report=f"burst report #{i}")
                await asyncio.sleep(0.002)

            await asyncio.sleep(0.28)
            reader_task.cancel()
            try:
                await reader_task
            except asyncio.CancelledError:
                pass
    finally:
        server.should_exit = True  # type: ignore[attr-defined]
        server.force_exit = True  # type: ignore[attr-defined]
        th.join(timeout=3.0)  # type: ignore[attr-defined]
        runtime.tasks.close()
        runtime.event_bus.close()

    assert 1 <= len(received_task_states) <= 2, f"Expected coalesced 1-2 task_state events, got {len(received_task_states)}"
    last_task = received_task_states[-1]["active_task"]
    assert last_task is not None
    assert "burst report #9" in last_task["entries"][-1]["message"]
