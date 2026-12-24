from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

from win_mcp_guard.config import (
    GuardConfig,
    NativeToolsConfig,
    OAuthConfig,
    PolicyConfig,
    PyKernelConfig,
    ShellPoolConfig,
)
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.py_kernel import PyKernelManager
from win_mcp_guard.tools_builtin import BuiltinToolset, _clean_subprocess_env


def _make_tools(
    tmp_path: Path,
    *,
    kernel_enabled: bool = True,
    max_sessions: int = 4,
    idle_timeout_s: int = 900,
) -> tuple[BuiltinToolset, Path]:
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
            python_executable=sys.executable,
            shell_pool=ShellPoolConfig(enabled=False),
            py_kernel=PyKernelConfig(
                enabled=kernel_enabled,
                max_sessions=max_sessions,
                idle_timeout_s=idle_timeout_s,
            ),
        ),
    )
    policy = PolicyEngine(cfg.policy, state_dir=cfg.resolve_local_path(cfg.oauth.state_dir))
    native = NativeToolsRegistry(cfg, policy)
    tools = BuiltinToolset(cfg, policy, native)
    return tools, ws


def test_py_kernel_persistent_state_ast_echo_and_utf8(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path)
    try:
        r1 = tools._run_python({"code": "x = 41\nprint('中文内核正常')", "cwd": str(ws), "session": "main"})
        assert r1.is_error is False
        assert r1.data["session"] == "main"
        assert r1.data["kernel_restarted"] is False
        assert "中文内核正常" in r1.data["stdout"]

        # Second call reuses variable x and auto-echoes last AST expression
        r2 = tools._run_python({"code": "x + 1", "cwd": str(ws), "session": "main"})
        assert r2.is_error is False
        assert r2.data["stdout"].strip() == "42"
        assert any(s["session"] == "main" for s in r2.data["python_sessions"])

        # `_` holds previous last-expression value
        r3 = tools._run_python({"code": "_ * 2", "cwd": str(ws), "session": "main"})
        assert r3.is_error is False
        assert r3.data["stdout"].strip() == "84"
    finally:
        tools.close()


def test_py_kernel_raw_fd_writes_do_not_corrupt_protocol(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path)
    try:
        code = (
            "import os\n"
            "os.write(1, b'raw_c_stdout_line\\n')\n"
            "os.write(2, b'raw_c_stderr_line\\n')\n"
            "print('python_stdout_line')\n"
        )
        r1 = tools._run_python({"code": code, "cwd": str(ws), "session": "fdtest"})
        assert r1.is_error is False
        assert "raw_c_stdout_line" in r1.data["stdout"]
        assert "python_stdout_line" in r1.data["stdout"]
        assert "raw_c_stderr_line" in r1.data["stderr"]

        # Subsequent call on same kernel must still speak clean JSON-line protocol
        r2 = tools._run_python({"code": "10 + 20", "cwd": str(ws), "session": "fdtest"})
        assert r2.is_error is False
        assert r2.data["stdout"].strip() == "30"
    finally:
        tools.close()


def test_py_kernel_exception_and_system_exit_keep_session_alive(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path)
    try:
        tools._run_python({"code": "keep_me = 'alive'", "cwd": str(ws), "session": "surv"})

        r_err = tools._run_python({"code": "1 / 0", "cwd": str(ws), "session": "surv"})
        assert r_err.is_error is True
        assert r_err.data["exit_code"] == 1
        assert "ZeroDivisionError" in r_err.data["stderr"]

        r_exit = tools._run_python({"code": "import sys; sys.exit(2)", "cwd": str(ws), "session": "surv"})
        assert r_exit.is_error is True
        assert r_exit.data["exit_code"] == 2

        r_ok = tools._run_python({"code": "keep_me", "cwd": str(ws), "session": "surv"})
        assert r_ok.is_error is False
        assert r_ok.data["stdout"].strip() == "'alive'"
    finally:
        tools.close()


def test_py_kernel_timeout_reset_validation_and_isolation(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path, max_sessions=2)
    try:
        # Invalid session name rejected cleanly
        r_bad = tools._run_python({"code": "1+1", "cwd": str(ws), "session": "../evil"})
        assert r_bad.is_error is True

        # Separate sessions stay isolated
        tools._run_python({"code": "val = 'from_a'", "cwd": str(ws), "session": "s_a"})
        tools._run_python({"code": "val = 'from_b'", "cwd": str(ws), "session": "s_b"})
        assert tools._run_python({"code": "val", "cwd": str(ws), "session": "s_a"}).data["stdout"].strip() == "'from_a'"
        assert tools._run_python({"code": "val", "cwd": str(ws), "session": "s_b"}).data["stdout"].strip() == "'from_b'"

        # reset=True clears namespace
        r_reset = tools._run_python({"code": "'val' in globals()", "cwd": str(ws), "session": "s_a", "reset": True})
        assert r_reset.is_error is False
        assert r_reset.data["kernel_restarted"] is True
        assert r_reset.data["stdout"].strip() == "False"

        # Timeout kills process and sets kernel_restarted=True
        t0 = time.perf_counter()
        r_to = tools._run_python({"code": "import time; time.sleep(10)", "cwd": str(ws), "session": "s_a", "timeout_s": 1})
        assert r_to.is_error is True
        assert r_to.data["timed_out"] is True
        assert r_to.data["kernel_restarted"] is True
        assert (time.perf_counter() - t0) < 5.0

        # Fresh call after timeout works smoothly
        r_after = tools._run_python({"code": "6 * 7", "cwd": str(ws), "session": "s_a"})
        assert r_after.is_error is False
        assert r_after.data["stdout"].strip() == "42"

        # One-shot mode (no session) still works and does not persist state
        r_one1 = tools._run_python({"code": "only_once = 1; print(only_once)", "cwd": str(ws)})
        assert r_one1.is_error is False and "session" not in r_one1.data
        r_one2 = tools._run_python({"code": "print('only_once' in globals())", "cwd": str(ws)})
        assert r_one2.data["stdout"].strip() == "False"
    finally:
        tools.close()


def test_py_kernel_warm_speedup_and_idle_reaper(tmp_path: Path) -> None:
    tools, ws = _make_tools(tmp_path)
    try:
        # Warm up session
        tools._run_python({"code": "import json, math, difflib", "cwd": str(ws), "session": "fast"})

        t_cold = time.perf_counter()
        for _ in range(4):
            r = tools._run_python({"code": "import json, math, difflib; print(int(math.sqrt(144)))", "cwd": str(ws)})
            assert r.is_error is False
        cold_avg = (time.perf_counter() - t_cold) / 4.0

        t_warm = time.perf_counter()
        for _ in range(10):
            r = tools._run_python({"code": "int(math.sqrt(144))", "cwd": str(ws), "session": "fast"})
            assert r.is_error is False and r.data["stdout"].strip() == "12"
        warm_avg = (time.perf_counter() - t_warm) / 10.0

        assert warm_avg < cold_avg * 0.45, f"warm={warm_avg:.4f}s vs cold={cold_avg:.4f}s"
    finally:
        tools.close()

    # Dedicated short-timeout reaper test
    mgr = PyKernelManager(
        tmp_path / "reap_state",
        env_factory=_clean_subprocess_env,
        max_sessions=3,
        idle_timeout_s=1,
        reap_interval_s=0.15,
    )
    try:
        mgr.run("ephemeral", "1 + 1", cwd=ws, python_executable=sys.executable, timeout_s=10)
        assert len(mgr.list_sessions()) == 1
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and mgr.list_sessions():
            time.sleep(0.1)
        assert mgr.list_sessions() == []
    finally:
        mgr.close()


def test_py_kernel_max_sessions_is_hard_cap_under_concurrent_spawns(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    mgr = PyKernelManager(
        tmp_path / "cap_state",
        env_factory=_clean_subprocess_env,
        max_sessions=2,
        idle_timeout_s=900,
    )
    results: dict[str, dict[str, object] | BaseException] = {}
    barrier = threading.Barrier(4)

    def worker(name: str) -> None:
        barrier.wait()
        try:
            results[name] = mgr.run(
                name,
                "import time; time.sleep(0.25); print('ok')",
                cwd=ws,
                python_executable=sys.executable,
                timeout_s=10,
            )
        except BaseException as exc:  # noqa: BLE001 - surface thread failures to the test
            results[name] = exc

    threads = [threading.Thread(target=worker, args=(f"cap_{i}",)) for i in range(4)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive(), "concurrent kernel call hung"
        assert len(results) == 4
        for name, result in results.items():
            assert not isinstance(result, BaseException), f"{name} failed: {result!r}"
            assert result["exit_code"] == 0
            assert b"ok" in result["stdout_bytes"]
        assert len(mgr.list_sessions()) <= 2
    finally:
        mgr.close()


def test_py_kernel_reset_waits_for_active_session(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    mgr = PyKernelManager(
        tmp_path / "reset_state",
        env_factory=_clean_subprocess_env,
        max_sessions=4,
        idle_timeout_s=900,
    )
    slow_result: dict[str, object] = {}

    def slow_call() -> None:
        try:
            slow_result.update(
                mgr.run(
                    "busy",
                    "import time; time.sleep(1.0); print('slow_done')",
                    cwd=ws,
                    python_executable=sys.executable,
                    timeout_s=10,
                )
            )
        except BaseException as exc:  # noqa: BLE001
            slow_result["error"] = exc

    thread = threading.Thread(target=slow_call)
    try:
        thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if any(s["session"] == "busy" and s["in_use"] for s in mgr.list_sessions()):
                break
            time.sleep(0.02)
        else:
            raise AssertionError("busy session never became active")

        reset_result = mgr.run(
            "busy",
            "print('reset_done')",
            cwd=ws,
            python_executable=sys.executable,
            timeout_s=10,
            reset=True,
        )
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert "error" not in slow_result, repr(slow_result)
        assert slow_result["exit_code"] == 0
        assert b"slow_done" in slow_result["stdout_bytes"]
        assert reset_result["exit_code"] == 0
        assert reset_result["kernel_restarted"] is True
        assert b"reset_done" in reset_result["stdout_bytes"]
    finally:
        mgr.close()
