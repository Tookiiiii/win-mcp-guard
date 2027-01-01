from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from win_mcp_guard.config import GuardConfig
from win_mcp_guard.console_ui import render_console_html
from win_mcp_guard.mcp_server import create_guard_app
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.supervisor import (
    ProcessSupervisor,
    _build_quick_api_routes,
    _build_tunnel_launch_attempts,
    _find_cloudflared,
    _provision_quick_tunnel_via_api,
    diagnose_cloudflared_log,
)


def _make_cfg(tmp_path: Path, *, tunnel_mode: str = "quick") -> GuardConfig:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.server.mode = "standalone"
    cfg.server.listen_host = "127.0.0.1"
    cfg.server.listen_port = 18765
    cfg.server.console_enabled = True
    cfg.tunnel.mode = tunnel_mode  # type: ignore[assignment]
    cfg.tunnel.auto_reconnect = True
    cfg.tunnel.auto_reconnect_quick = False
    cfg.tunnel.watchdog_interval_s = 0.05
    cfg.oauth.secrets_file = str(tmp_path / "secrets.local.json")
    cfg.oauth.state_dir = str(tmp_path / "state")
    cfg.audit.log_path = str(tmp_path / "logs" / "audit.jsonl")
    cfg.policy.default_workspace = str(ws)
    cfg.policy.writable_roots = [str(ws)]
    cfg.native_tools.everything.enabled = False
    cfg.native_tools.enable_gui_tools = False
    cfg.native_tools.enable_browser_tools = False
    cfg.updater.enabled = False
    cfg.updater.auto_check = False
    return cfg


def test_diagnose_cloudflared_log_classifies_429_1015_and_skips_boilerplate() -> None:
    sample_429 = (
        "2026-12-29T06:25:41Z INF Thank you for trying Cloudflare Tunnel. Doing so, without a Cloudflare account...\n"
        "2026-12-29T06:25:41Z INF Requesting new quick Tunnel on trycloudflare.com...\n"
        "2026-12-29T06:25:43Z ERR Error unmarshaling QuickTunnel response: error code: 1015\n"
        ' error="invalid character \'e\' looking for beginning of value" status_code="429 Too Many Requests"\n'
        "failed to unmarshal quick Tunnel: invalid character 'e' looking for beginning of value\n"
    )
    diag = diagnose_cloudflared_log(sample_429, mode="quick", returncode=1, tried_dual_route=True)
    assert diag["code"] == "rate_limited"
    assert "1015" in diag["headline"] and "429" in diag["headline"]
    assert "双路出口" in diag["hint"]
    assert "Thank you for trying" not in diag["detail"]
    assert "429" in diag["detail"] or "1015" in diag["detail"] or "failed to" in diag["detail"]

    diag_net = diagnose_cloudflared_log(
        "2026-12-29T06:30:00Z ERR dial tcp 198.41.192.107:7844: i/o timeout\n",
        mode="quick",
        returncode=1,
    )
    assert diag_net["code"] == "dns_or_network"

    diag_cfg = diagnose_cloudflared_log(
        "Failed to parse config file: invalid tunnel credentials\n",
        mode="named",
        returncode=1,
    )
    assert diag_cfg["code"] == "config_error"


def test_find_cloudflared_checks_winget_links_packages_and_scoop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("win_mcp_guard.supervisor.shutil.which", lambda _name: None)
    monkeypatch.setattr("win_mcp_guard.supervisor.Path.is_file", lambda self: str(self).startswith(str(tmp_path)) and os.path.isfile(self))

    # 1. WinGet Links shim
    local_app = tmp_path / "LocalAppData"
    wg_link = local_app / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe"
    wg_link.parent.mkdir(parents=True, exist_ok=True)
    wg_link.write_bytes(b"fake")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "Profile"))
    monkeypatch.setenv("ProgramData", str(tmp_path / "ProgramData"))
    assert _find_cloudflared(None) == str(wg_link)

    # 2. WinGet Packages fallback when Links shim does not exist
    wg_link.unlink()
    wg_pkg_exe = (
        local_app
        / "Microsoft"
        / "WinGet"
        / "Packages"
        / "Cloudflare.cloudflared_Microsoft.Winget.Source_8wekyb3d8bbwe"
        / "cloudflared.exe"
    )
    wg_pkg_exe.parent.mkdir(parents=True, exist_ok=True)
    wg_pkg_exe.write_bytes(b"fake")
    assert _find_cloudflared(None) == str(wg_pkg_exe)

    # 3. Scoop shim fallback
    wg_pkg_exe.unlink()
    scoop_exe = tmp_path / "Profile" / "scoop" / "shims" / "cloudflared.exe"
    scoop_exe.parent.mkdir(parents=True, exist_ok=True)
    scoop_exe.write_bytes(b"fake")
    assert _find_cloudflared(None) == str(scoop_exe)


def test_build_tunnel_launch_attempts_dual_route_and_loopback_no_proxy() -> None:
    # Direct env + detected system proxy -> [direct, system_proxy] with NO_PROXY loopback protection
    attempts = _build_tunnel_launch_attempts(
        "quick",
        base_env={"PATH": "/usr/bin"},
        system_proxy="http://127.0.0.1:7897",
    )
    assert [label for label, _ in attempts] == ["direct", "system_proxy"]
    assert attempts[1][1]["HTTPS_PROXY"] == "http://127.0.0.1:7897"
    assert "127.0.0.1" in attempts[1][1]["NO_PROXY"]
    assert "localhost" in attempts[1][1]["NO_PROXY"]

    # Env already has proxy -> [env_proxy, direct_no_proxy]
    attempts2 = _build_tunnel_launch_attempts(
        "quick",
        base_env={"HTTPS_PROXY": "http://127.0.0.1:7897"},
        system_proxy="",
    )
    assert [label for label, _ in attempts2] == ["env_proxy", "direct_no_proxy"]
    assert "HTTPS_PROXY" not in attempts2[1][1]
    assert "127.0.0.1" in attempts2[0][1]["NO_PROXY"]

    # Named tunnel does not spin alternate quick-tunnel proxy routes
    attempts_named = _build_tunnel_launch_attempts(
        "named",
        base_env={"PATH": "/usr/bin"},
        system_proxy="http://127.0.0.1:7897",
    )
    assert [label for label, _ in attempts_named] == ["direct"]


class _FakeProc:
    def __init__(self, pid: int, returncode: int | None) -> None:
        self.pid = pid
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = 0

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -9


def test_quick_tunnel_api_provision_prefers_system_proxy_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _build_quick_api_routes(system_proxy="http://127.0.0.1:7897") == [
        ("system_proxy", "http://127.0.0.1:7897"),
        ("direct", None),
    ]
    assert _build_quick_api_routes(system_proxy="") == [("direct", None)]

    seen_proxies: list[str | None] = []

    class _FakeResp:
        def __init__(self, status_code: int, text: str, data: dict[str, Any] | None = None) -> None:
            self.status_code = status_code
            self.text = text
            self._data = data

        def json(self) -> dict[str, Any]:
            assert self._data is not None
            return self._data

    # Case 1: system_proxy returns 429 -> falls back to direct and succeeds
    class _FakeClientFallback:
        def __init__(self, **kwargs: Any) -> None:
            self.proxy = kwargs.get("proxy")
            seen_proxies.append(self.proxy)

        def __enter__(self) -> "_FakeClientFallback":
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def post(self, url: str, headers: dict[str, str], content: bytes) -> _FakeResp:
            if self.proxy:
                return _FakeResp(429, "error code: 1015")
            return _FakeResp(
                200,
                "{}",
                {
                    "success": True,
                    "result": {
                        "id": "tid-1234",
                        "account_tag": "acct-5678",
                        "secret": "super-secret-quick-tunnel-token-xyz",
                        "hostname": "demo-via-direct.trycloudflare.com",
                    },
                },
            )

    monkeypatch.setattr("win_mcp_guard.supervisor.httpx.Client", _FakeClientFallback)
    res = _provision_quick_tunnel_via_api(system_proxy="http://127.0.0.1:7897")
    assert res["ok"] is True
    assert res["route"] == "direct"
    assert res["hostname"] == "demo-via-direct.trycloudflare.com"
    assert seen_proxies == ["http://127.0.0.1:7897", None]


def test_quick_tunnel_python_provisioned_registers_protects_secret_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, tunnel_mode="quick")
    runtime = GuardRuntime(cfg)
    sup = ProcessSupervisor(runtime)
    seen_cmds: list[list[str]] = []
    seen_envs: list[dict[str, str]] = []

    monkeypatch.setattr("win_mcp_guard.supervisor._find_cloudflared", lambda _hint: "fake-cloudflared")
    monkeypatch.setattr("win_mcp_guard.supervisor._kill_process_tree", lambda _pid, proc=None: None)
    monkeypatch.setattr(
        "win_mcp_guard.supervisor._provision_quick_tunnel_via_api",
        lambda: {
            "ok": True,
            "route": "system_proxy",
            "tried_routes": ["system_proxy"],
            "id": "11111111-2222-3333-4444-555555555555",
            "account_tag": "acct-demo",
            "secret": "qt_secret_value_should_never_leak_999",
            "hostname": "clean-proxy-quick.trycloudflare.com",
        },
    )

    def _fake_popen(cmd, env=None, stdout=None, stderr=None, **kwargs):
        seen_cmds.append(list(cmd))
        seen_envs.append(dict(env or {}))
        stderr.write(
            b"2027-01-01T05:41:42Z INF Registered tunnel connection connIndex=0 ip=198.41.192.77 protocol=http2\n"
        )
        stderr.flush()
        return _FakeProc(pid=3001, returncode=None)

    monkeypatch.setattr("win_mcp_guard.supervisor.subprocess.Popen", _fake_popen)
    try:
        ok = sup.start_tunnel(_start_watchdog=False)
        assert ok is True
        assert len(seen_cmds) == 1
        # Must run via --config <quick_tunnel_config.yml> ... run (NOT --url, bypassing cloudflared's proxy-ignoring client!)
        assert "--config" in seen_cmds[0]
        assert "run" in seen_cmds[0]
        assert "--url" not in seen_cmds[0]
        assert "HTTPS_PROXY" not in seen_envs[0]

        cred_path, cfg_path = sup._quick_tunnel_paths()
        assert cred_path.is_file()
        assert cfg_path.is_file()
        assert "http://127.0.0.1:18765" in cfg_path.read_text(encoding="utf-8")

        # Security: quick tunnel secret must be scrubbed by redactor AND blocked by policy forbidden zone!
        scrubbed, report = runtime.redactor.scrub_text("leaked=qt_secret_value_should_never_leak_999")
        assert report.redacted_count >= 1 and "qt_secret_value_should_never_leak_999" not in scrubbed
        assert runtime.policy.is_forbidden_path(cred_path) is True

        snap = sup.status_snapshot()
        assert snap["state"] == "online"
        assert snap["ready"] is True
        assert snap["route"] == "system_proxy"
        assert snap["public_url"] == "https://clean-proxy-quick.trycloudflare.com"
        assert snap["mcp_url"] == "https://clean-proxy-quick.trycloudflare.com/mcp"

        # Stopping cloudflared must remove ephemeral credential & config files
        sup.stop_cloudflared()
        assert not cred_path.exists()
        assert not cfg_path.exists()
    finally:
        sup.stop_all()
        runtime.tasks.close()


def test_quick_tunnel_api_429_short_circuits_without_spawning_cloudflared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, tunnel_mode="quick")
    runtime = GuardRuntime(cfg)
    sup = ProcessSupervisor(runtime)
    popen_called = False

    monkeypatch.setattr("win_mcp_guard.supervisor._find_cloudflared", lambda _hint: "fake-cloudflared")
    monkeypatch.setattr(
        "win_mcp_guard.supervisor._provision_quick_tunnel_via_api",
        lambda: {
            "ok": False,
            "tried_routes": ["system_proxy", "direct"],
            "last_route": "direct",
            "rate_limited": True,
            "error_text": '[system_proxy] ERR QuickTunnel API rate-limited: error code: 1015 status_code="429 Too Many Requests"',
        },
    )

    def _should_not_spawn(*a, **kw):
        nonlocal popen_called
        popen_called = True
        return _FakeProc(pid=9999, returncode=1)

    monkeypatch.setattr("win_mcp_guard.supervisor.subprocess.Popen", _should_not_spawn)
    try:
        res = sup.reconnect_tunnel(reason="test 429")
        assert res["ok"] is False
        assert popen_called is False
        assert sup._cf_proc is None
        snap = sup.status_snapshot()
        assert snap["state"] == "error"
        assert snap["error_code"] == "rate_limited"
        assert "双路出口" in snap["hint"]
    finally:
        sup.stop_all()
        runtime.tasks.close()


def test_quick_tunnel_dual_route_auto_fallback_recovers_from_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, tunnel_mode="quick")
    runtime = GuardRuntime(cfg)
    sup = ProcessSupervisor(runtime)
    seen_envs: list[dict[str, str]] = []

    monkeypatch.setattr("win_mcp_guard.supervisor._find_cloudflared", lambda _hint: "fake-cloudflared")
    # Simulate non-429 Python API failure so native cloudflared fallback path is exercised
    monkeypatch.setattr(
        "win_mcp_guard.supervisor._provision_quick_tunnel_via_api",
        lambda: {
            "ok": False,
            "tried_routes": ["system_proxy"],
            "last_route": "system_proxy",
            "rate_limited": False,
            "error_text": "[system_proxy] ImportError: socksio not installed",
        },
    )
    monkeypatch.setattr(
        "win_mcp_guard.supervisor.detect_system_proxy_url",
        lambda: "http://127.0.0.1:7897",
    )
    monkeypatch.setattr("win_mcp_guard.supervisor._kill_process_tree", lambda _pid, proc=None: None)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(k, raising=False)

    def _fake_popen(cmd, env=None, stdout=None, stderr=None, **kwargs):
        seen_envs.append(dict(env or {}))
        if len(seen_envs) == 1:
            # Attempt 1 (direct): immediate 429 / Error 1015 exit
            stderr.write(
                b'2026-12-29T15:00:00Z ERR Error unmarshaling QuickTunnel response: error code: 1015\n'
                b' status_code="429 Too Many Requests"\n'
            )
            stderr.flush()
            return _FakeProc(pid=1001, returncode=1)
        # Attempt 2 (system_proxy): succeeds with trycloudflare URL!
        stderr.write(b"2026-12-29T15:00:01Z INF | https://alt-route-win.trycloudflare.com |\n")
        stderr.flush()
        return _FakeProc(pid=1002, returncode=None)

    monkeypatch.setattr("win_mcp_guard.supervisor.subprocess.Popen", _fake_popen)
    try:
        ok = sup.start_tunnel(_start_watchdog=False)
        assert ok is True
        assert len(seen_envs) == 2
        assert "HTTPS_PROXY" not in seen_envs[0]
        assert seen_envs[1].get("HTTPS_PROXY") == "http://127.0.0.1:7897"
        assert "127.0.0.1" in seen_envs[1].get("NO_PROXY", "")

        snap = sup.status_snapshot()
        assert snap["state"] == "online"
        assert snap["ready"] is True
        assert snap["route"] == "system_proxy"
        assert snap["public_url"] == "https://alt-route-win.trycloudflare.com"
        assert snap["mcp_url"] == "https://alt-route-win.trycloudflare.com/mcp"
    finally:
        sup.stop_all()
        runtime.tasks.close()


def test_quick_tunnel_failure_surfaces_429_and_clears_dead_proc_to_stop_watchdog_spam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, tunnel_mode="quick")
    runtime = GuardRuntime(cfg)
    sup = ProcessSupervisor(runtime)

    monkeypatch.setattr("win_mcp_guard.supervisor._find_cloudflared", lambda _hint: "fake-cloudflared")
    monkeypatch.setattr(
        "win_mcp_guard.supervisor._provision_quick_tunnel_via_api",
        lambda: {
            "ok": False,
            "tried_routes": ["direct"],
            "last_route": "direct",
            "rate_limited": False,
            "error_text": "[direct] ConnectError: simulated fallback",
        },
    )
    monkeypatch.setattr("win_mcp_guard.supervisor.detect_system_proxy_url", lambda: None)
    monkeypatch.setattr("win_mcp_guard.supervisor._kill_process_tree", lambda _pid, proc=None: None)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(k, raising=False)

    def _always_429(cmd, env=None, stdout=None, stderr=None, **kwargs):
        stderr.write(
            b'2026-12-29T15:05:00Z ERR Error unmarshaling QuickTunnel response: error code: 1015\n'
            b' status_code="429 Too Many Requests"\n'
        )
        stderr.flush()
        return _FakeProc(pid=2001, returncode=1)

    monkeypatch.setattr("win_mcp_guard.supervisor.subprocess.Popen", _always_429)
    try:
        res = sup.reconnect_tunnel(reason="test click")
        assert res["ok"] is False
        assert "1015" in res["detail"] or "429" in res["detail"]
        # Dead handle cleared so watchdog won't report exited unexpectedly every 60s
        assert sup._cf_proc is None
        healthy, reason = sup.check_tunnel_health_once()
        assert healthy is True and reason == ""

        snap = sup.status_snapshot()
        assert snap["state"] == "error"
        assert snap["ready"] is False
        assert snap["error_code"] == "rate_limited"
        assert "1015" in snap["headline"]
        assert snap["public_url"] is None

        events = runtime.event_bus.recent(10)
        assert any("1015" in ev.summary and ev.outcome == "error" for ev in events)
    finally:
        sup.stop_all()
        runtime.tasks.close()


@pytest.mark.asyncio
async def test_console_api_and_ui_expose_tunnel_error_without_misleading_127_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, tunnel_mode="quick")
    runtime = GuardRuntime(cfg)
    sup = ProcessSupervisor(runtime)
    monkeypatch.setattr("win_mcp_guard.supervisor._find_cloudflared", lambda _hint: None)

    app = create_guard_app(
        runtime,
        on_reconnect_tunnel=lambda: sup.reconnect_tunnel(reason="ui click"),
    )
    try:
        ok = sup.start_tunnel(_start_watchdog=False)
        assert ok is False

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            r = await client.get(
                "/api/local/state",
                headers={"x-guard-local-token": runtime.local_ui_token},
            )
            assert r.status_code == 200
            guard = r.json()["guard"]
            assert guard["has_public_url"] is False
            assert guard["public_mcp_url"] == ""
            assert guard["tunnel"]["managed"] is True
            assert guard["tunnel"]["ready"] is False
            assert guard["tunnel"]["state"] == "error"
            assert guard["tunnel"]["error_code"] == "missing_binary"
            assert "cloudflared" in guard["tunnel"]["headline"]

            # Simulate tunnel coming online
            sup._set_tunnel_status(
                state="online",
                headline="公网隧道已在线",
                detail="https://fresh-ok.trycloudflare.com/mcp",
                route="direct",
                notify=False,
            )
            sup._sync_public_url("https://fresh-ok.trycloudflare.com")
            r2 = await client.get(
                "/api/local/state",
                headers={"x-guard-local-token": runtime.local_ui_token},
            )
            guard2 = r2.json()["guard"]
            assert guard2["has_public_url"] is True
            assert guard2["public_mcp_url"] == "https://fresh-ok.trycloudflare.com/mcp"
            assert guard2["tunnel"]["ready"] is True
            assert guard2["tunnel"]["state"] == "online"

        html = render_console_html()
        assert 'id="tunnelBanner"' in html
        assert 'id="connectTunnelAlert"' in html
        assert "切勿把 127.0.0.1 填入 Gemini" in html
    finally:
        sup.stop_all()
        runtime.toolset.close()
        runtime.tasks.close()


def test_installer_ps1_parses_cleanly_under_irm_iex_simulation() -> None:
    import shutil
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    ps1_path = repo_root / "scripts" / "Install-WinMCPGuard.ps1"
    raw = ps1_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("ascii")
    assert text.startswith("param(")

    if sys.platform != "win32":
        return

    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell")
    assert ps_exe is not None
    # Simulate exact `irm ... | iex` parsing via Parser::ParseInput (does NOT strip BOM)
    check_cmd = (
        f"$raw = [System.IO.File]::ReadAllText('{str(ps1_path)}', [System.Text.Encoding]::UTF8);"
        "$tok=$null; $err=$null;"
        "[void][System.Management.Automation.Language.Parser]::ParseInput($raw, [ref]$tok, [ref]$err);"
        "Write-Output ('PARSE_ERRORS=' + $err.Count);"
        "if ($err.Count -gt 0) { $err | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    proc = subprocess.run([ps_exe, "-NoProfile", "-Command", check_cmd], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, f"PS5.1 ParseInput failed: {proc.stdout}\n{proc.stderr}"
    assert "PARSE_ERRORS=0" in proc.stdout

