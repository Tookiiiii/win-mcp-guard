from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
import time

import pytest

from win_mcp_guard.approval import ApprovalStore
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.process_utils import PowerShellNotFound, resolve_powershell
from tests.platform.app import GuardHarness
from tests.platform.fs import make_config

pytestmark = pytest.mark.core


def test_approval_expiry_and_single_use():
    store = ApprovalStore(ttl_s=5)
    ticket = store.request(session_id="s", workspace="w", tool="write_file", arguments={"a": 1}, risk="high", reason="x")
    with pytest.raises(ValueError):
        store.resolve(ticket.approval_id, approve=True)
    assert store.consume_match(session_id="s", workspace="w", tool="write_file", arguments={"a": 1}) is False
    store.resolve(ticket.approval_id, approve=True, confirm="CONFIRM")
    assert store.consume_match(session_id="other", workspace="w", tool="write_file", arguments={"a": 1}) is False
    assert store.consume_match(session_id="s", workspace="other", tool="write_file", arguments={"a": 1}) is False
    assert store.consume_match(session_id="s", workspace="w", tool="edit_file", arguments={"a": 1}) is False
    assert store.consume_match(session_id="s", workspace="w", tool="write_file", arguments={"a": 2}) is False
    assert store.consume_match(session_id="s", workspace="w", tool="write_file", arguments={"a": 1}) is True
    assert store.consume_match(session_id="s", workspace="w", tool="write_file", arguments={"a": 1}) is False

    short = ApprovalStore(ttl_s=1)
    expired = short.request(session_id="s", workspace="w", tool="x", arguments={}, risk="safe", reason="x")
    expired.expires_at = time.monotonic() - 1
    with pytest.raises(TimeoutError):
        short.resolve(expired.approval_id, approve=True)


def test_powershell_fallback_rules(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(PowerShellNotFound):
        resolve_powershell(False)
    monkeypatch.setattr("shutil.which", lambda name: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" if "powershell" in name else None)
    path, name = resolve_powershell(True)
    assert name == "windows_powershell_5_1"
    assert path.endswith("powershell.exe")


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh is required")
async def test_command_output_spill(tmp_path):
    async with GuardHarness(tmp_path) as h:
        result = await h.call("run_command", {"CommandLine": "Write-Output ('x' * 40000)"})
        assert not result["is_error"], result
        assert result["data"]["stdout_path"]


def test_shell_protects_guard_paths_and_turbo_root_deletes(tmp_path):
    cfg = make_config(tmp_path, workspace=tmp_path)
    engine = PolicyEngine(cfg.policy_config(), cfg.workspace)
    roots = [
        cfg.resolve_local_path(cfg.oauth.state_dir),
        cfg.resolve_local_path(cfg.audit.log_path).parent,
        cfg.resolve_local_path(cfg.browser.profiles_dir),
    ]
    engine.set_protected_roots(roots)
    for command in (
        "cd state; Get-Content *",
        "Get-ChildItem -Force -File | Get-Content",
        "Get-Content ..\\state\\tasks\\tasks_state.json",
        "Get-Content logs\\guard_audit.jsonl",
    ):
        assert engine._shell_decision(command).effect == "deny", command
    engine.set_mode("turbo")
    for command in ("Remove-Item -Recurse -Force C:/Users/x", "rd /s /q C:/", "del /s /q C:/"):
        assert engine._shell_decision(command).effect == "deny", command


async def test_command_cannot_read_forbidden_file(tmp_path):
    async with GuardHarness(tmp_path) as h:
        await h.write(".env", "TOKEN=secret")
        result = await h.call("run_command", {"CommandLine": "Get-Content .env"})
        assert result["is_error"]
        assert result["data"]["code"] == "DENIED"


async def test_foreground_output_waits_for_pipe_readers(tmp_path):
    async with GuardHarness(tmp_path) as h:
        result = await h.call("run_command", {"CommandLine": "Write-Output (('a' * 70000) + 'TAIL_MARKER')"})
        assert not result["is_error"], result
        path = result["data"]["stdout_path"]
        assert path
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        assert "TAIL_MARKER" in text


async def test_spill_output_can_be_read_back(tmp_path):
    async with GuardHarness(tmp_path) as h:
        result = await h.call("run_command", {"CommandLine": "Write-Output ('x' * 40000)"})
        assert not result["is_error"]
        path = result["data"]["stdout_path"]
        assert path
        read = await h.call("read_file", {"Path": path})
        assert not read["is_error"], read
        assert "x" * 1000 in read["data"]["content"]


async def test_edit_diff_spill(tmp_path):
    async with GuardHarness(tmp_path) as h:
        content = "a" * 40000
        await h.call("write_file", {"Path": "big.txt", "Content": content})
        result = await h.call("edit_file", {"Path": "big.txt", "Target": content, "Replacement": "b" * 40000})
        assert not result["is_error"]
        assert result["data"]["diff_path"]
