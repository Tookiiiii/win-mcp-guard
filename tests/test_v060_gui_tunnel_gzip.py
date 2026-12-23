from __future__ import annotations

import gzip
import json
import socket
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from win_mcp_guard import task_store
from win_mcp_guard.config import (
    GuardConfig,
    NativeToolsConfig,
    OAuthConfig,
    PolicyConfig,
    RedactorConfig,
    ServerConfig,
    ShellPoolConfig,
    TaskContinuityConfig,
    TunnelConfig,
)
from win_mcp_guard.mcp_server import create_guard_app
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.supervisor import ProcessSupervisor
from win_mcp_guard.tools_builtin import BuiltinToolset


def _make_cfg(
    tmp_path: Path,
    *,
    mode: str = "turbo",
    gzip_responses: bool = True,
    tunnel_mode: str = "none",
    auto_reconnect_quick: bool = False,
    nudge_enabled: bool = True,
    nudge_interval: int = 8,
) -> tuple[GuardConfig, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        base_dir=tmp_path,
        server=ServerConfig(
            mode="standalone",
            console_enabled=True,
            gzip_responses=gzip_responses,
            gzip_min_bytes=512,
        ),
        oauth=OAuthConfig(enabled=True, allow_localhost_no_auth=True, state_dir="state"),
        tunnel=TunnelConfig(
            mode=tunnel_mode,  # type: ignore[arg-type]
            auto_reconnect=True,
            auto_reconnect_quick=auto_reconnect_quick,
            watchdog_interval_s=0.05,
        ),
        policy=PolicyConfig(
            mode=mode,  # type: ignore[arg-type]
            default_workspace=str(ws),
            writable_roots=[str(ws)],
        ),
        redactor=RedactorConfig(enabled=True),
        tasks=TaskContinuityConfig(
            nudge_enabled=nudge_enabled,
            nudge_interval=nudge_interval,
            nudge_cooldown_s=0.0,
        ),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=False,
            enable_browser_tools=False,
            shell_pool=ShellPoolConfig(enabled=False),
        ),
    )
    return cfg, ws


class _FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top


class _FakeControl:
    def __init__(
        self,
        name: str,
        ctype: str,
        *,
        hwnd: int = 0,
        aid: str = "",
        rect: tuple[int, int, int, int] = (0, 0, 100, 40),
        children: list[_FakeControl] | None = None,
    ):
        self.Name = name
        self.ControlTypeName = ctype
        self.NativeWindowHandle = hwnd
        self.AutomationId = aid
        self.BoundingRectangle = _FakeRect(*rect)
        self._children = children or []
        self.focused = False
        self.clicked = False

    def GetChildren(self) -> list[_FakeControl]:
        return list(self._children)

    def SetFocus(self) -> None:
        self.focused = True

    def Click(self) -> None:
        self.clicked = True

    def GetPattern(self, _pid: Any) -> Any:
        return None


def _build_deep_electron_tree() -> _FakeControl:
    """Build a 15-level Electron-like UIA tree (10 unnamed PaneControl wrappers + deep interactive controls)."""
    send_btn = _FakeControl("发送", "ButtonControl", aid="send-btn", rect=(500, 600, 560, 640))
    prompt_box = _FakeControl("输入框", "EditControl", aid="prompt-input", rect=(100, 600, 480, 640))
    status_lbl = _FakeControl("已连接本地守护", "TextControl", rect=(100, 560, 300, 580))
    inner_group = _FakeControl("", "GroupControl", children=[send_btn, prompt_box, status_lbl])
    doc = _FakeControl("Google Gemini", "DocumentControl", rect=(0, 40, 1200, 800), children=[inner_group])

    cur: _FakeControl = doc
    for _ in range(10):
        cur = _FakeControl("", "PaneControl", rect=(0, 0, 1200, 800), children=[cur])

    min_btn = _FakeControl("最小化", "ButtonControl", rect=(1100, 0, 1130, 30))
    win = _FakeControl("Gemini", "WindowControl", hwnd=424242, rect=(0, 0, 1200, 800), children=[min_btn, cur])
    return win


def test_gui_state_deep_uia_skips_containers_and_defaults_no_screenshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        # Schema default screenshot is False and exposes max_depth=16
        gui_schema = next(s for s in tools.all_tool_schemas() if s["name"] == "gui_state")
        assert gui_schema["inputSchema"]["properties"]["screenshot"]["default"] is False
        assert gui_schema["inputSchema"]["properties"]["max_depth"]["default"] == 16

        electron_win = _build_deep_electron_tree()
        fake_auto = types.ModuleType("uiautomation")

        class _Ctx:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Root:
            def GetChildren(self):
                return [electron_win]

        fake_auto.UIAutomationInitializerInThread = _Ctx
        fake_auto.GetRootControl = lambda: _Root()
        fake_auto.ControlFromHandle = lambda h: electron_win if int(h) == 424242 else None
        monkeypatch.setitem(sys.modules, "uiautomation", fake_auto)

        out = tools._gui_state({"title_contains": "Gemini"})
        assert out.is_error is False
        assert len(out.images) == 0
        assert out.data["screenshot"] == {"attached": False, "reason": "disabled_by_default"}
        assert out.data["max_depth"] == 16

        names = [e["name"] for e in out.data["elements"]]
        types_out = [e["type"] for e in out.data["elements"]]
        assert "最小化" in names
        assert "Google Gemini" in names
        assert "发送" in names
        assert "输入框" in names
        assert "已连接本地守护" in names
        # Unnamed PaneControl / GroupControl wrappers must NOT pollute elements
        assert "PaneControl" not in types_out
        assert "GroupControl" not in types_out
        assert "WindowControl" not in types_out

        # Shallow max_depth=4 stops before reaching depth-13 interactive controls
        out_shallow = tools._gui_state({"hwnd": 424242, "max_depth": 4})
        shallow_names = [e["name"] for e in out_shallow.data["elements"]]
        assert "最小化" in shallow_names
        assert "发送" not in shallow_names
    finally:
        tools.close()
        runtime.tasks.close()


def test_gui_action_batch_macro_return_state_and_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        electron_win = _build_deep_electron_tree()
        recorded_ops: list[tuple[Any, ...]] = []

        fake_auto = types.ModuleType("uiautomation")

        class _Ctx:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Root:
            def GetChildren(self):
                return [electron_win]

        fake_auto.UIAutomationInitializerInThread = _Ctx
        fake_auto.GetRootControl = lambda: _Root()
        fake_auto.GetForegroundControl = lambda: electron_win
        fake_auto.ControlFromHandle = lambda h: electron_win if int(h) == 424242 else None
        fake_auto.Click = lambda x, y: recorded_ops.append(("click", x, y))
        fake_auto.SendKeys = lambda keys, waitTime=0.05: recorded_ops.append(("keys", keys))
        monkeypatch.setitem(sys.modules, "uiautomation", fake_auto)

        # 1. 4-step macro targeting deep depth-13 button + wait + hotkey + return_state=True
        out = tools._gui_action({
            "hwnd": 424242,
            "return_state": True,
            "settle_ms": 5,
            "steps": [
                {"action": "focus"},
                {"action": "click_control", "control_name": "发送"},
                {"action": "wait", "ms": 15},
                {"action": "hotkey", "keys": "{Enter}"},
            ],
        })
        assert out.is_error is False
        assert out.data["batch"] is True
        assert out.data["executed_count"] == 4
        assert out.data["not_executed"] == []
        assert ("click", 530, 620) in recorded_ops
        assert ("keys", "{Enter}") in recorded_ops
        assert "post_state" in out.data
        assert out.data["post_state"]["window_title"] == "Gemini"
        assert any(e["name"] == "发送" for e in out.data["post_state"]["elements"])
        assert len(out.images) == 0

        # 2. stop_on_error stops cleanly on missing control and lists remaining steps
        out_err = tools._gui_action({
            "hwnd": 424242,
            "stop_on_error": True,
            "steps": [
                {"action": "wait", "ms": 5},
                {"action": "click_control", "control_name": "不存在的按钮"},
                {"action": "hotkey", "keys": "{Enter}"},
            ],
        })
        assert out_err.is_error is True
        assert out_err.data["stopped_early"] is True
        assert out_err.data["executed_count"] == 2
        assert [s["index"] for s in out_err.data["not_executed"]] == [3]

        # 3. PolicyEngine evaluates macro steps properly across all policy modes
        macro_args = {"steps": [{"action": "click_control", "control_name": "发送"}, {"action": "wait", "ms": 50}]}
        p_guard = PolicyEngine(PolicyConfig(mode="guarded_workspace"))
        dec_guard = p_guard.evaluate("gui_action", macro_args)
        assert dec_guard.action == "approve"
        assert "steps=2" in dec_guard.summary and "click_control" in dec_guard.summary

        p_ro = PolicyEngine(PolicyConfig(mode="strict_readonly"))
        assert p_ro.evaluate("gui_action", macro_args).action == "deny"

        p_turbo = PolicyEngine(PolicyConfig(mode="turbo"))
        assert p_turbo.evaluate("gui_action", macro_args).action == "allow"
    finally:
        tools.close()
        runtime.tasks.close()


def test_supervisor_fake_ip_dead_link_detection_and_watchdog_heal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = _make_cfg(tmp_path, tunnel_mode="named")
    runtime = GuardRuntime(cfg)
    sup = ProcessSupervisor(runtime)
    try:
        logs_dir = cfg.resolve_local_path("logs")
        logs_dir.mkdir(parents=True, exist_ok=True)
        err_log = logs_dir / "cloudflared.err.log"

        # 1. Benign client disconnect `context canceled` must NOT mark tunnel dead
        err_log.write_text(
            "2026-12-19T05:00:00Z ERR Failed to proxy HTTP: context canceled\n"
            "2026-12-19T05:00:01Z ERR Failed to proxy HTTP: context canceled\n"
            "2026-12-19T05:00:02Z ERR Failed to proxy HTTP: context canceled\n",
            encoding="utf-8",
        )
        healthy, reason = sup.check_tunnel_health_once()
        assert healthy is True and reason == ""

        # 2. Single Fake-IP timeout (weight=2) is below threshold 3; second one crosses threshold!
        with err_log.open("a", encoding="utf-8") as fh:
            fh.write("2026-12-19T05:01:00Z ERR dial tcp 198.18.0.19:7844: i/o timeout\n")
        healthy1, _ = sup.check_tunnel_health_once()
        assert healthy1 is True

        with err_log.open("a", encoding="utf-8") as fh:
            fh.write("2026-12-19T05:01:05Z ERR dial tcp 198.18.0.20:7844: i/o timeout\n")
        healthy2, reason2 = sup.check_tunnel_health_once()
        assert healthy2 is False and "198.18.0.20" in reason2

        # 3. Subsequent `Registered tunnel connection` clears dead score back to healthy
        with err_log.open("a", encoding="utf-8") as fh:
            fh.write("2026-12-19T05:01:10Z INF Registered tunnel connection connIndex=0\n")
        healthy3, _ = sup.check_tunnel_health_once()
        assert healthy3 is True

        # 4. In named mode, watchdog triggers reconnect_tunnel automatically when dead-link persists
        reconnect_calls: list[str] = []

        def _fake_reconnect(*, reason: str = "", _from_watchdog: bool = False) -> dict[str, Any]:
            reconnect_calls.append(reason)
            sup._dead_score = 0
            return {"ok": True, "mode": "named", "public_url": "https://mcp.example.com"}

        monkeypatch.setattr(sup, "reconnect_tunnel", _fake_reconnect)
        sup._start_watchdog_if_enabled()
        with err_log.open("a", encoding="utf-8") as fh:
            fh.write("2026-12-19T05:02:00Z ERR there are no free edge addresses left to resolve to\n")

        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and not reconnect_calls:
            time.sleep(0.05)
        assert len(reconnect_calls) >= 1

        # 5. Kill Switch stops watchdog and blocks reconnect_tunnel
        sup.emergency_kill("test kill")
        assert sup._watchdog_thread is None
    finally:
        sup.stop_all()
        runtime.tasks.close()


def test_supervisor_quick_tunnel_watchdog_alerts_without_rotating_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, _ = _make_cfg(tmp_path, tunnel_mode="quick", auto_reconnect_quick=False)
    runtime = GuardRuntime(cfg)
    sup = ProcessSupervisor(runtime)
    try:
        logs_dir = cfg.resolve_local_path("logs")
        logs_dir.mkdir(parents=True, exist_ok=True)
        err_log = logs_dir / "cloudflared.err.log"

        reconnect_calls: list[str] = []

        def _should_not_reconnect(*, reason: str = "", _from_watchdog: bool = False) -> dict[str, Any]:
            reconnect_calls.append(reason)
            return {"ok": True, "mode": "quick"}

        monkeypatch.setattr(sup, "reconnect_tunnel", _should_not_reconnect)
        sup._start_watchdog_if_enabled()
        err_log.write_text(
            "2026-12-23T10:00:00Z ERR there are no free edge addresses left to resolve to\n",
            encoding="utf-8",
        )

        # Wait for watchdog to emit alert event
        deadline = time.monotonic() + 2.0
        alert_seen = False
        while time.monotonic() < deadline:
            events = runtime.event_bus.recent(20)
            if any(ev.tool == "tunnel" and "防止自动换域名" in ev.summary for ev in events):
                alert_seen = True
                break
            time.sleep(0.05)

        assert alert_seen is True
        assert reconnect_calls == []
    finally:
        sup.stop_all()
        runtime.tasks.close()


def test_cli_init_populates_real_workspace_and_preserves_existing(tmp_path: Path) -> None:
    import argparse
    import shutil
    from win_mcp_guard.cli import _cmd_init
    from win_mcp_guard.config import load_config

    repo_root = Path(__file__).resolve().parents[1]
    shutil.copy2(repo_root / "config.example.yaml", tmp_path / "config.example.yaml")
    shutil.copy2(repo_root / "profile.example.yaml", tmp_path / "profile.example.yaml")

    custom_ws = tmp_path / "my_desktop_ws"
    rc = _cmd_init(argparse.Namespace(dir=str(tmp_path), workspace=str(custom_ws), rotate_secrets=False))
    assert rc == 0
    assert custom_ws.is_dir()

    cfg_text = (tmp_path / "config.local.yaml").read_text(encoding="utf-8")
    prof_text = (tmp_path / "profile.local.yaml").read_text(encoding="utf-8")
    assert "YOUR_USER" not in cfg_text
    assert "YOUR_USER" not in prof_text

    loaded = load_config(tmp_path / "config.local.yaml")
    assert Path(loaded.policy.default_workspace).resolve() == custom_ws.resolve()
    assert [Path(p).resolve() for p in loaded.policy.writable_roots] == [custom_ws.resolve()]
    assert loaded.tunnel.auto_reconnect_quick is False

    # Re-running init must not overwrite existing customized config.local.yaml
    (tmp_path / "config.local.yaml").write_text(cfg_text + "\n# keep-me\n", encoding="utf-8")
    rc2 = _cmd_init(argparse.Namespace(dir=str(tmp_path), workspace=str(tmp_path / "other_ws"), rotate_secrets=False))
    assert rc2 == 0
    assert "# keep-me" in (tmp_path / "config.local.yaml").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_console_reconnect_tunnel_endpoint_security_and_action(tmp_path: Path) -> None:
    cfg, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    calls = 0

    def _on_reconnect() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            "ok": True,
            "mode": "quick",
            "public_url": "https://fresh-demo.trycloudflare.com",
            "mcp_url": "https://fresh-demo.trycloudflare.com/mcp",
        }

    app = create_guard_app(runtime, on_reconnect_tunnel=_on_reconnect)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            # 1. Proxied/Cloudflare request -> 403
            r_cf = await client.post(
                "/api/local/tunnel/reconnect",
                headers={"cf-ray": "abc", "x-guard-local-token": runtime.local_ui_token},
            )
            assert r_cf.status_code == 403

            # 2. Missing local token -> 401
            r_unauth = await client.post("/api/local/tunnel/reconnect")
            assert r_unauth.status_code == 401

            # 3. Valid local token -> 200 and executes callback
            r_ok = await client.post(
                "/api/local/tunnel/reconnect",
                headers={"x-guard-local-token": runtime.local_ui_token},
            )
            assert r_ok.status_code == 200
            body = r_ok.json()
            assert body["ok"] is True
            assert body["mcp_url"] == "https://fresh-demo.trycloudflare.com/mcp"
            assert body["guard"]["can_reconnect_tunnel"] is True
            assert calls == 1
    finally:
        runtime.toolset.close()
        runtime.tasks.close()


@pytest.mark.asyncio
async def test_non_sse_gzip_compresses_json_and_strictly_bypasses_sse_and_head(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path, gzip_responses=True)
    runtime = GuardRuntime(cfg)
    app = create_guard_app(runtime)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            # 1. Large JSON (tools/list ~12KB) with Accept-Encoding: gzip -> compressed!
            r_raw = await client.post(
                "/mcp",
                headers={"Accept-Encoding": "identity"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_raw.status_code == 200
            assert "content-encoding" not in r_raw.headers

            r_gz = await client.post(
                "/mcp",
                headers={"Accept-Encoding": "gzip"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            assert r_gz.status_code == 200
            assert r_gz.headers.get("content-encoding") == "gzip"
            assert "accept-encoding" in (r_gz.headers.get("vary") or "").lower()
            assert len(r_gz.json()["result"]["tools"]) == len(r_raw.json()["result"]["tools"])
            # Compressed payload is significantly smaller than uncompressed JSON
            wire_gz_len = int(r_gz.headers.get("content-length") or 0)
            assert 0 < wire_gz_len < len(r_raw.content) * 0.55

            # 2. Small JSON (ping) below gzip_min_bytes stays uncompressed
            r_small = await client.post(
                "/mcp",
                headers={"Accept-Encoding": "gzip"},
                json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
            )
            assert r_small.status_code == 200
            assert "content-encoding" not in r_small.headers

            # 3. HEAD /mcp stays untouched
            r_head = await client.head("/mcp", headers={"Accept-Encoding": "gzip"})
            assert r_head.status_code == 200
            assert "content-encoding" not in r_head.headers

            # 4. POST /mcp SSE stream with Accept-Encoding: gzip MUST NOT be gzipped
            r_sse = await client.post(
                "/mcp",
                headers={"Accept": "text/event-stream", "Accept-Encoding": "gzip"},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "file_list", "arguments": {"path": str(ws)}},
                },
            )
            assert r_sse.status_code == 200
            assert "text/event-stream" in (r_sse.headers.get("content-type") or "")
            assert "content-encoding" not in r_sse.headers
            assert "event: message" in r_sse.text

            # 5. Live console SSE /api/local/events over real HTTP socket with Accept-Encoding: gzip
            # MUST stream `event: hello` immediately without gzip or buffering
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", log_config=None, access_log=False)
            server = uvicorn.Server(uv_cfg)
            th = threading.Thread(target=server.run, daemon=True)
            th.start()
            try:
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.05)
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5.0) as live_client:
                    async with live_client.stream(
                        "GET",
                        "/api/local/events",
                        headers={"Accept-Encoding": "gzip", "x-guard-local-token": runtime.local_ui_token},
                    ) as s:
                        assert s.status_code == 200
                        assert "text/event-stream" in (s.headers.get("content-type") or "")
                        assert "content-encoding" not in s.headers
                        first_chunk = ""
                        async for line in s.aiter_lines():
                            first_chunk += line + "\n"
                            if line.startswith("data:"):
                                break
                        assert "event: hello" in first_chunk
            finally:
                server.should_exit = True
                th.join(timeout=3.0)
    finally:
        runtime.toolset.close()
        runtime.tasks.close()


def test_softened_nudge_config_and_orjson_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. nudge_enabled=False disables nudges completely
    cfg_off, _ = _make_cfg(tmp_path / "off", nudge_enabled=False, nudge_interval=2)
    rt_off = GuardRuntime(cfg_off)
    try:
        for _ in range(15):
            assert rt_off.tasks.should_nudge_reporting("file_list") is None
    finally:
        rt_off.tasks.close()

    # 2. Custom nudge_interval=3 fires exactly at 3
    cfg_3, _ = _make_cfg(tmp_path / "three", nudge_enabled=True, nudge_interval=3)
    rt_3 = GuardRuntime(cfg_3)
    try:
        assert rt_3.tasks.should_nudge_reporting("file_list") is None
        assert rt_3.tasks.should_nudge_reporting("file_list") is None
        nudge = rt_3.tasks.should_nudge_reporting("file_list")
        assert nudge is not None and "3 tool calls" in nudge
    finally:
        rt_3.tasks.close()

    # 3. _dumps_compact_json produces identical parsed JSON with and without orjson
    sample = {"ok": True, "msg": "中文测试", "nums": [1, 2, 3], "nested": {"a": "b"}}
    with_orjson = task_store._dumps_compact_json(sample)
    monkeypatch.setattr(task_store, "_orjson", None)
    without_orjson = task_store._dumps_compact_json(sample)
    assert json.loads(with_orjson) == json.loads(without_orjson) == sample
    # Also verify gzip decompresses round-trip cleanly
    assert json.loads(gzip.decompress(gzip.compress(with_orjson.encode("utf-8"))).decode("utf-8")) == sample
