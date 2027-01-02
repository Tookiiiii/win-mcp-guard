from __future__ import annotations

import asyncio
import json
import shutil
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from win_mcp_guard.config import GuardConfig, PolicyConfig, RedactorConfig
from win_mcp_guard.event_bus import EventBus
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.oauth import OAuthServer
from win_mcp_guard.office_readers import _read_xlsx_text
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.redactor import SecretRedactor
from win_mcp_guard.supervisor import ProcessSupervisor
from win_mcp_guard.tool_controls import ToolControls
from win_mcp_guard.tools_builtin import BuiltinToolset


def _make_engine(tmp_path: Path, mode: str = "strict_readonly", guard_port: int | None = 8765) -> PolicyEngine:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    pc = PolicyConfig(
        mode=mode,
        default_workspace=str(ws),
        writable_roots=[str(ws)],
    )
    return PolicyEngine(pc, state_dir=tmp_path / "state", guard_port=guard_port)


def test_sort_scriptblock_blocked_in_strict_readonly_and_guarded(tmp_path: Path) -> None:
    eng_ro = _make_engine(tmp_path, mode="strict_readonly")
    dec_ro = eng_ro.evaluate("run_shell", {"command": "sort { Write-Host SIDE_EFFECT_RAN } -i 1"})
    assert dec_ro.action != "allow", f"strict_readonly wrongly allowed sort ScriptBlock: {dec_ro}"
    ok_ro = eng_ro.evaluate("run_shell", {"command": "sort notes.txt"})
    assert ok_ro.action == "allow", f"strict_readonly wrongly blocked plain sort: {ok_ro}"

    eng_gw = _make_engine(tmp_path, mode="guarded_workspace")
    outside = tmp_path / "outside_dir"
    outside.mkdir(parents=True, exist_ok=True)
    dec_gw = eng_gw.evaluate(
        "run_shell",
        {"command": "sort { Write-Host SIDE_EFFECT_RAN } -i 1", "cwd": str(outside)},
    )
    assert dec_gw.action != "allow", f"guarded_workspace wrongly allowed sort ScriptBlock outside workspace: {dec_gw}"
    ok_gw = eng_gw.evaluate("run_shell", {"command": "sort notes.txt", "cwd": str(outside)})
    assert ok_gw.action == "allow", f"guarded_workspace wrongly blocked plain sort outside workspace: {ok_gw}"


def test_push_location_and_pop_location_cannot_escape_workspace(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path, mode="guarded_workspace")
    outside = tmp_path / "outside_dir"
    outside.mkdir(parents=True, exist_ok=True)
    dec = eng.evaluate(
        "run_shell",
        {"commands": [f"Push-Location {outside}", "Set-Content pwn.txt hi"]},
    )
    assert dec.action != "allow", f"Push-Location escaped writable_roots: {dec}"

    dec_pop = eng.evaluate(
        "run_shell",
        {"commands": ["Pop-Location", "Set-Content pwn.txt hi"]},
    )
    assert dec_pop.action != "allow", f"Pop-Location bypassed cwd tracking: {dec_pop}"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.2:8765/",
        "http://localhost.:8765/",
        "http://foo.localhost:8765/",
        "http://[::ffff:127.0.0.1]:8765/",
        "http://2130706433:8765/",
        "http://0x7f000001:8765/",
        "http://0177.0.0.1:8765/",
        "http://127.1:8765/",
        "http://0:8765/",
    ],
)
def test_browser_ssrf_blocks_loopback_variants(tmp_path: Path, url: str) -> None:
    eng = _make_engine(tmp_path, mode="guarded_workspace", guard_port=8765)
    dec = eng.evaluate("browser_open", {"url": url})
    assert dec.action == "deny" and dec.rule_id == "forbidden_browser_guard_self", f"Failed for {url}: {dec}"


def test_browser_ssrf_blocks_default_port_80(tmp_path: Path) -> None:
    eng = _make_engine(tmp_path, mode="guarded_workspace", guard_port=80)
    dec = eng.evaluate("browser_open", {"url": "http://127.0.0.1/"})
    assert dec.action == "deny" and dec.rule_id == "forbidden_browser_guard_self"


def test_oauth_cf_ip_ignored_in_none_mode_and_global_reg_limit(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = GuardConfig()
        cfg.base_dir = tmp_path
        cfg.tunnel.mode = "none"
        cfg.oauth.state_dir = str(tmp_path / "state")
        cfg.oauth.secrets_file = str(tmp_path / "secrets.json")
        bus = EventBus()
        redactor = SecretRedactor(RedactorConfig(enabled=True, secret_files=[]), base_dir=tmp_path)
        oauth = OAuthServer(cfg, event_bus=bus, redactor=redactor)
        try:
            app = FastAPI()
            oauth.mount_routes(app)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                # Rotating CF-Connecting-IP must NOT bypass per-IP rate limit in tunnel.mode="none"
                statuses = []
                for i in range(25):
                    r = await client.post(
                        "/oauth/register",
                        headers={"CF-Connecting-IP": f"203.0.113.{i}"},
                        json={"redirect_uris": ["http://127.0.0.1:9999/cb"], "client_name": f"c{i}"},
                    )
                    statuses.append(r.status_code)
                assert 429 in statuses, f"CF-Connecting-IP bypassed /oauth/register limit: {statuses}"

                # In tunnel.mode="quick", rotating CF-Connecting-IP still hits the global 60/window cap
                cfg.tunnel.mode = "quick"
                oauth._reg_attempts.clear()
                oauth._reg_global_attempts.clear()
                q_statuses = []
                for i in range(65):
                    r = await client.post(
                        "/oauth/register",
                        headers={"CF-Connecting-IP": f"198.51.100.{i}"},
                        json={"redirect_uris": ["http://127.0.0.1:9999/cb"], "client_name": f"q{i}"},
                    )
                    q_statuses.append(r.status_code)
                assert 429 in q_statuses, f"Global /oauth/register limit did not trigger: {q_statuses[-10:]}"
        finally:
            oauth.close()

    asyncio.run(_run())


def test_oauth_forwarded_host_validation_subpath_form_and_cf_headers(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = GuardConfig()
        cfg.base_dir = tmp_path
        cfg.server.public_base_url = None
        cfg.oauth.enabled = True
        cfg.oauth.allow_localhost_no_auth = True
        cfg.oauth.state_dir = str(tmp_path / "state")
        cfg.oauth.secrets_file = str(tmp_path / "secrets.json")
        bus = EventBus()
        redactor = SecretRedactor(RedactorConfig(enabled=True, secret_files=[]), base_dir=tmp_path)
        oauth = OAuthServer(cfg, event_bus=bus, redactor=redactor)
        try:
            app = FastAPI()
            oauth.mount_routes(app)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                # Malicious X-Forwarded-Host quote injection must be rejected
                r_meta = await client.get(
                    "/.well-known/oauth-authorization-server",
                    headers={"X-Forwarded-Proto": "javascript", "X-Forwarded-Host": 'evil.com" injected'},
                )
                assert r_meta.status_code == 200
                issuer = r_meta.json()["issuer"]
                assert "evil.com" not in issuer and '"' not in issuer and issuer.startswith("http://")

                # Consent form uses relative action="authorize" (works at root & behind /sub)
                r_form = await client.get("/oauth/authorize", params={"response_type": "code"})
                assert 'action="authorize"' in r_form.text
                assert 'action="/oauth/authorize"' not in r_form.text

            # Cloudflare headers block allow_localhost_no_auth
            for hdr in ("cf-connecting-ip", "cf-ray", "true-client-ip"):
                req = SimpleNamespace(
                    client=SimpleNamespace(host="127.0.0.1"),
                    headers={"host": "127.0.0.1:8765", hdr: "present"},
                    url=SimpleNamespace(scheme="http", netloc="127.0.0.1:8765"),
                )
                with pytest.raises(Exception):
                    oauth.verify_request(req)  # type: ignore[arg-type]
        finally:
            oauth.close()

    asyncio.run(_run())


def test_localhost_mcp_requires_json_content_type(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = GuardConfig()
        cfg.base_dir = tmp_path
        cfg.policy.default_workspace = str(tmp_path)
        cfg.policy.writable_roots = [str(tmp_path)]
        cfg.oauth.enabled = True
        cfg.oauth.allow_localhost_no_auth = True
        cfg.oauth.state_dir = str(tmp_path / "state")
        cfg.oauth.secrets_file = str(tmp_path / "secrets.json")
        runtime = GuardRuntime(cfg)
        oauth = OAuthServer(cfg, event_bus=runtime.event_bus, redactor=runtime.redactor)
        app = create_standalone_app(runtime, oauth_server=oauth)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50000)),
                base_url="http://127.0.0.1:8765",
            ) as client:
                r_missing = await client.post("/mcp", content=b'{"jsonrpc":"2.0","id":1,"method":"ping"}')
                assert r_missing.status_code == 415
                r_ok = await client.post(
                    "/mcp",
                    content=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                    headers={"Content-Type": "application/json"},
                )
                assert r_ok.status_code == 200
                # Bodyless DELETE /mcp must still work without Content-Type
                r_del = await client.delete("/mcp")
                assert r_del.status_code == 200
        finally:
            oauth.close()

    asyncio.run(_run())


def test_redactor_concurrent_add_exact_secret_never_leaks() -> None:
    redactor = SecretRedactor(RedactorConfig(enabled=True, secret_files=[]))
    base_secret = "SUPER_SECRET_TOKEN_XYZ_999999"
    redactor.add_exact_secret(base_secret)
    stop = threading.Event()
    leaks: list[str] = []

    def writer() -> None:
        for i in range(400):
            redactor.add_exact_secret(f"EXTRA_RUNTIME_SECRET_{i:04d}_ABCDEF")
        stop.set()

    def reader() -> None:
        while not stop.is_set():
            out, _ = redactor.scrub_text(f"prefix {base_secret} suffix")
            if base_secret in out:
                leaks.append(out)
                return

    t_w = threading.Thread(target=writer)
    t_r = threading.Thread(target=reader)
    t_w.start()
    t_r.start()
    t_w.join()
    t_r.join()
    assert not leaks, "Concurrent add_exact_secret leaked secret during scrub_text"


def test_supervisor_resolves_relative_cf_config_and_returns_false_on_timeout(tmp_path: Path) -> None:
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.server.mode = "standalone"
    cfg.tunnel.mode = "named"
    cfg.tunnel.cloudflared_config = "cf/config.yml"
    cfg_file = tmp_path / "cf" / "config.yml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text("tunnel: test\n", encoding="utf-8")

    runtime = GuardRuntime(cfg)
    sup = ProcessSupervisor(runtime)

    class _FakeProc:
        pid = 12345
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            return None

        def wait(self, timeout=None):
            return 0

    with (
        patch("win_mcp_guard.supervisor._find_cloudflared", return_value="cloudflared.exe"),
        patch("win_mcp_guard.supervisor.subprocess.Popen", return_value=_FakeProc()) as popen_mock,
        patch("win_mcp_guard.supervisor.time.sleep", return_value=None),
        patch("win_mcp_guard.supervisor.time.monotonic", side_effect=[0.0, 0.0, 30.0, 30.0, 30.0]),
    ):
        ok = sup.start_tunnel(_start_watchdog=False)

    assert ok is False, "start_tunnel must return False on startup timeout even when process is still alive"
    called_cmd = popen_mock.call_args.args[0]
    assert str(cfg_file.resolve()) in called_cmd


def test_tool_controls_retries_permission_error_on_replace(tmp_path: Path) -> None:
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.oauth.state_dir = str(tmp_path / "state")
    store = ToolControls(cfg)
    attempts = 0
    real_replace = __import__("os").replace

    def flaky_replace(src, dst):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("simulated Defender lock")
        return real_replace(src, dst)

    with patch("win_mcp_guard.tool_controls.os.replace", side_effect=flaky_replace):
        store.set_profile("minimal")
    assert attempts == 3
    assert store.active_profile == "minimal"


def test_office_readers_caps_spoofed_xlsx_streaming_bytes(tmp_path: Path) -> None:
    xlsx = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/sharedStrings.xml", b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>' + (b"A" * 2048) + b"</t></si></sst>")
    with (
        patch("win_mcp_guard.office_readers._validate_zip_limits", return_value=None),
        patch("win_mcp_guard.office_readers._OOXML_MAX_MEMBER_BYTES", 512),
    ):
        with pytest.raises(ValueError, match="exceeded"):
            _read_xlsx_text(xlsx)


@pytest.mark.skipif(shutil.which("rg") is None, reason="rg not installed")
def test_file_grep_rg_invalid_regex_returns_error(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello world\n", encoding="utf-8")
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.policy.mode = "guarded_workspace"
    cfg.policy.default_workspace = str(tmp_path)
    cfg.policy.writable_roots = [str(tmp_path)]
    cfg.oauth.state_dir = str(tmp_path / "state")
    cfg.native_tools.shell_pool.enabled = False
    cfg.native_tools.py_kernel.enabled = False
    eng = PolicyEngine(cfg.policy, state_dir=tmp_path / "state")
    tools = BuiltinToolset(cfg, eng, SimpleNamespace(tool_controls=ToolControls(cfg)))  # type: ignore[arg-type]
    out = tools._file_grep({"path": str(tmp_path), "query": "[unclosed", "regex": True})
    data = out.data if hasattr(out, "data") else json.loads(str(out))
    assert data["ok"] is False
    assert "error" in data
