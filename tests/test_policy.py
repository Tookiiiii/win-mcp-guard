from __future__ import annotations

import pytest

from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.tool_specs import spec_for
from tests.platform.fs import make_config

pytestmark = pytest.mark.core


def test_policy_paths_and_commands(tmp_path):
    cfg = make_config(tmp_path)
    engine = PolicyEngine(cfg.policy_config(), cfg.workspace)
    inside = engine.check_path(cfg.workspace / "a.txt", action="read")
    assert inside.effect == "allow"
    outside = engine.check_path(tmp_path / "outside.txt", action="read")
    assert outside.effect == "allow"
    outside_write = engine.check_path(tmp_path / "outside.txt", action="edit", allow_outside=True)
    assert outside_write.effect == "ask"
    forbidden = engine.check_path(cfg.workspace / ".env", action="read")
    assert forbidden.effect == "deny"
    assert engine.evaluate("run_command", {"CommandLine": "Format-Volume"}, spec_for("run_command")).effect == "deny"
    assert engine.evaluate("run_command", {"CommandLine": "Remove-Item -Recurse .\\x"}, spec_for("run_command")).effect == "ask"
    assert engine.evaluate("task_begin", {"Title": "x", "Goal": "y"}, spec_for("task_begin")).effect == "allow"
    assert engine.evaluate("unknown_tool", {}, None).effect == "deny"


def test_policy_four_modes_and_grant_roots(tmp_path):
    cfg = make_config(tmp_path)
    engine = PolicyEngine(cfg.policy_config(), cfg.workspace, mode="turbo")
    outside = tmp_path / "outside.txt"
    assert engine.check_path(outside, action="read").effect == "allow"
    assert engine.check_path(outside, action="edit", allow_outside=True).effect == "allow"
    assert engine.evaluate("run_command", {"CommandLine": "Remove-Item -Recurse C:\\Windows"}, spec_for("run_command")).effect == "deny"
    assert engine.evaluate("gui_action", {"Action": "click"}, spec_for("gui_action")).effect == "allow"
    assert engine.evaluate("run_command", {"CommandLine": "cmd /c mklink /H alias .env"}, spec_for("run_command")).effect == "deny"

    engine.set_mode("approval_all")
    assert engine.check_path(cfg.workspace / "inside.txt", action="edit").effect == "ask"
    assert engine.evaluate("run_command", {"CommandLine": "Write-Output ok"}, spec_for("run_command")).effect == "ask"
    assert engine.evaluate("gui_action", {"Action": "click"}, spec_for("gui_action")).effect == "ask"

    engine.set_mode("strict_readonly")
    assert engine.check_path(cfg.workspace / "inside.txt", action="edit").effect == "deny"

    engine.set_mode("guarded_workspace")
    granted = tmp_path / "granted"
    granted.mkdir()
    assert engine.check_path(granted / "x.txt", action="edit", session_roots=[granted]).effect == "allow"


def test_windows_syntax_rejects_ads_and_device(tmp_path):
    cfg = make_config(tmp_path)
    engine = PolicyEngine(cfg.policy_config(), cfg.workspace)
    assert engine.check_path(cfg.workspace / "a.txt:secret", action="read").effect == "deny"
    assert engine.check_path("\\\\?\\C:\\x", action="read").effect == "deny"
