from __future__ import annotations

import sys
import time
from pathlib import Path

from win_mcp_guard.config import (
    GuardConfig,
    NativeToolsConfig,
    OAuthConfig,
    PolicyConfig,
    ShellPoolConfig,
)
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.tools_builtin import BuiltinToolset, _run_captured_process


def _make_tools(tmp_path: Path, *, pool_enabled: bool = True, isolate_env: bool = True) -> tuple[BuiltinToolset, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        base_dir=tmp_path,
        oauth=OAuthConfig(enabled=True, allow_localhost_no_auth=True, state_dir="state"),
        policy=PolicyConfig(mode="turbo", default_workspace=str(ws), writable_roots=[str(ws)]),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=False,
            enable_browser_tools=False,
            shell_pool=ShellPoolConfig(
                enabled=pool_enabled,
                size=2,
                prefer_pwsh=True,
                max_commands_per_shell=200,
                isolate_env=isolate_env,
            ),
        ),
    )
    policy = PolicyEngine(cfg.policy, state_dir=cfg.resolve_local_path(cfg.oauth.state_dir))
    native = NativeToolsRegistry(cfg, policy)
    tools = BuiltinToolset(cfg, policy, native)
    return tools, ws


def test_shell_pool_speedup_and_utf8_chinese(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path, pool_enabled=True)
    try:
        echo_cmd = "Write-Output '你好会话池-warmup'" if sys.platform == "win32" else "printf '你好会话池-warmup\\n'"
        warm = tools._run_shell({"command": echo_cmd, "cwd": str(ws)})
        assert warm.is_error is False
        assert warm.data["pooled"] is True
        assert "你好会话池-warmup" in warm.data["stdout"]

        # 20 pooled commands
        t0 = time.perf_counter()
        for i in range(20):
            cmd = f"Write-Output 'item-{i}-中文'" if sys.platform == "win32" else f"printf 'item-{i}-中文\\n'"
            out = tools._run_shell({"command": cmd, "cwd": str(ws)})
            assert out.is_error is False
            assert f"item-{i}-中文" in out.data["stdout"]
        pooled_20_s = time.perf_counter() - t0

        if sys.platform == "win32":
            # Measure 4 cold powershell.exe calls and compare average per command
            t1 = time.perf_counter()
            for i in range(4):
                ec, _, _, _, _ = _run_captured_process(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"Write-Output 'cold-{i}'"],
                    cwd=ws,
                    timeout_s=15,
                )
                assert ec == 0
            cold_per_cmd = (time.perf_counter() - t1) / 4.0
            pooled_per_cmd = pooled_20_s / 20.0
            assert pooled_per_cmd < cold_per_cmd * 0.45, f"pooled={pooled_per_cmd:.3f}s vs cold={cold_per_cmd:.3f}s"
    finally:
        tools.close()


def test_shell_pool_cwd_env_and_var_isolation(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path, pool_enabled=True, isolate_env=True)
    sub = ws / "subdir_a"
    sub.mkdir()
    try:
        if sys.platform == "win32":
            c1 = f"Set-Location '{sub}'; $env:WMG_ISOLATION_TEST = 'secret_val'; $tmpVar = 777; Write-Output $env:WMG_ISOLATION_TEST"
            c2 = "Write-Output ((Get-Location).Path + '|' + $env:WMG_ISOLATION_TEST + '|' + $tmpVar)"
        else:
            c1 = f"cd '{sub}'; export WMG_ISOLATION_TEST=secret_val; tmpVar=777; printf '%s\\n' \"$WMG_ISOLATION_TEST\""
            c2 = 'printf "%s|%s|%s\\n" "$(pwd)" "${WMG_ISOLATION_TEST:-}" "${tmpVar:-}"'

        r1 = tools._run_shell({"command": c1, "cwd": str(ws)})
        assert r1.is_error is False and "secret_val" in r1.data["stdout"]

        r2 = tools._run_shell({"command": c2, "cwd": str(ws)})
        assert r2.is_error is False
        out2 = r2.data["stdout"].strip()
        assert str(ws.resolve()).casefold() in out2.casefold()
        assert "secret_val" not in out2
        assert "777" not in out2
    finally:
        tools.close()


def test_shell_pool_exit_codes_hard_exit_and_timeout_recovery(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path, pool_enabled=True)
    try:
        # 1. Explicit exit 3
        cmd_exit = "Write-Output 'before_exit'; exit 3; Write-Output 'after_exit'" if sys.platform == "win32" else "echo before_exit; exit 3; echo after_exit"
        r_exit = tools._run_shell({"command": cmd_exit, "cwd": str(ws)})
        assert r_exit.is_error is True
        assert r_exit.data["exit_code"] == 3
        assert "before_exit" in r_exit.data["stdout"]
        assert "after_exit" not in r_exit.data["stdout"]

        # 2. Hard process exit (Windows [Environment]::Exit(4)) still recovers seamlessly
        if sys.platform == "win32":
            r_hard = tools._run_shell({"command": "[Environment]::Exit(4)", "cwd": str(ws)})
            assert r_hard.is_error is True
            assert r_hard.data["exit_code"] == 4
            r_after_hard = tools._run_shell({"command": "Write-Output 'alive_again'", "cwd": str(ws)})
            assert r_after_hard.is_error is False
            assert "alive_again" in r_after_hard.data["stdout"]

        # 3. Timeout terminates hung command and recovers on next call
        sleep_cmd = "Start-Sleep -Seconds 10" if sys.platform == "win32" else "sleep 10"
        t0 = time.perf_counter()
        r_to = tools._run_shell({"command": sleep_cmd, "cwd": str(ws), "timeout_s": 1})
        elapsed = time.perf_counter() - t0
        assert r_to.is_error is True
        assert r_to.data["timed_out"] is True
        assert elapsed < 5.0

        ok_cmd = "Write-Output 'recovered_ok'" if sys.platform == "win32" else "echo recovered_ok"
        r_ok = tools._run_shell({"command": ok_cmd, "cwd": str(ws)})
        assert r_ok.is_error is False
        assert "recovered_ok" in r_ok.data["stdout"]
    finally:
        tools.close()


def test_shell_pool_batch_stateful_stop_on_error_and_cross_call_clean(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path, pool_enabled=True)
    try:
        if sys.platform == "win32":
            cmds_ok = ["$batchVar = 40", "Write-Output ($batchVar + 2)", "Write-Output '批次完成'"]
            cmds_fail = ["Write-Output 's1'", "cmd /c \"echo fail2 & exit /b 5\"", "Write-Output 's3'"]
            check_leak = "Write-Output ('val=' + $batchVar)"
        else:
            cmds_ok = ["batchVar=40", "echo $((batchVar + 2))", "echo 批次完成"]
            cmds_fail = ["echo s1", "echo fail2; exit 5", "echo s3"]
            check_leak = 'echo "val=${batchVar:-}"'

        res_ok = tools._run_shell({"cwd": str(ws), "commands": cmds_ok})
        assert res_ok.is_error is False
        assert res_ok.data["batch"] is True
        assert res_ok.data["pooled"] is True
        assert res_ok.data["results"][1]["stdout"].strip() == "42"
        assert "批次完成" in res_ok.data["results"][2]["stdout"]

        # Batch variable must NOT leak to subsequent call
        res_clean = tools._run_shell({"cwd": str(ws), "command": check_leak})
        assert res_clean.is_error is False
        assert res_clean.data["stdout"].strip() == "val="

        # Failing step stops early and populates not_executed
        res_fail = tools._run_shell({"cwd": str(ws), "commands": cmds_fail, "stop_on_error": True})
        assert res_fail.is_error is True
        assert res_fail.data["stopped_early"] is True
        assert res_fail.data["executed_count"] == 2
        assert res_fail.data["results"][1]["exit_code"] == 5
        assert [x["index"] for x in res_fail.data["not_executed"]] == [3]
    finally:
        tools.close()


def test_shell_pool_disabled_and_reset_behavior(tmp_path: Path) -> None:
    tools_off, ws_off = _make_tools(tmp_path / "off", pool_enabled=False)
    try:
        cmd = "Write-Output 'oneshot'" if sys.platform == "win32" else "echo oneshot"
        out = tools_off._run_shell({"command": cmd, "cwd": str(ws_off)})
        assert out.is_error is False
        assert out.data["pooled"] is False
        assert "oneshot" in out.data["stdout"]
    finally:
        tools_off.close()

    tools_on, ws_on = _make_tools(tmp_path / "on", pool_enabled=True)
    try:
        cmd = "Write-Output 'first'" if sys.platform == "win32" else "echo first"
        assert tools_on._run_shell({"command": cmd, "cwd": str(ws_on)}).is_error is False
        # kill_all_jobs resets pool workers without permanently closing the pool
        tools_on.kill_all_jobs()
        out2 = tools_on._run_shell({"command": cmd, "cwd": str(ws_on)})
        assert out2.is_error is False and "first" in out2.data["stdout"]
    finally:
        tools_on.close()
