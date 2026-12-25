from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .browser_tools import BrowserToolsMixin, _PROFILE_NAME_RE
from .config import GuardConfig
from .file_tools import (
    FileToolsMixin,
    _BINARY_SAMPLE_BYTES,
    _SKIP_TREE_DIRS,
    _apply_unified_diff_single,
    _atomic_write_bytes,
    _decode_text_bytes,
    _encode_text_preserving,
    _extract_file_outline,
    _is_junction,
    _looks_binary,
    _rg_path,
)
from .gui_tools import (
    GuiToolsMixin,
    _UIA_CONTAINER_TYPES,
    _UIA_INTERACTIVE_TYPES,
    _ensure_dpi_aware,
    _paste_text_preserving_clipboard as _gui_paste_text_preserving_clipboard,
    _win32_get_clipboard_text,
    _win32_set_clipboard_text,
)
from .native_tools import NativeToolsRegistry
from .office_readers import (
    _classify_xlsx_numfmt,
    _format_xlsx_serial_date,
    _normalize_ooxml_target,
    _read_docx_text,
    _read_pdf_text,
    _read_pptx_text,
    _read_xlsx_text,
    _xlsx_col_index,
)
from .policy import PolicyEngine, is_valid_python_binary_path
from .py_kernel import PyKernelManager
from .shell_pool import ShellPool, _kill_pid_tree
from .tool_schemas import build_builtin_tool_schemas
from .tool_types import (
    CURRENT_SESSION_ID,
    ToolOutput,
    _BLOCKED_ENV_EXACT,
    _BLOCKED_ENV_PREFIXES,
    _clean_subprocess_env,
    _encode_image_for_llm,
    _hidden_subprocess_kwargs,
    invalidate_subprocess_env_cache,
)

__all__ = [
    "BuiltinToolset",
    "ToolOutput",
    "TrackedJob",
    "invalidate_subprocess_env_cache",
]

_MAX_STREAM_CAPTURE_BYTES = 2 * 1024 * 1024  # 2 MB cap per stream prevents OOM
_MAX_JOB_LINE_CHARS = 4096
_JOB_LOG_RETENTION_S = 7 * 86400


def _paste_text_preserving_clipboard(auto_mod: Any, text: str) -> bool:
    """Compatibility wrapper honoring module-level patches on tools_builtin._win32_*_clipboard_text."""
    return _gui_paste_text_preserving_clipboard(
        auto_mod,
        text,
        get_clip=_win32_get_clipboard_text,
        set_clip=_win32_set_clipboard_text,
    )


@dataclass
class TrackedJob:
    job_id: str
    name: str
    command: str
    cwd: str
    started_at: float
    process: subprocess.Popen[bytes]
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=200))
    lock: threading.Lock = field(default_factory=threading.Lock)
    log_path: Path | None = None
    log_fh: Any = None
    total_lines: int = 0
    exit_code: int | None = None
    finished_at: float | None = None


class _CappedTailBuffer:
    """Keep up to `max_bytes` of recent stream output without unbounded memory growth."""

    def __init__(self, max_bytes: int = _MAX_STREAM_CAPTURE_BYTES):
        self._max = max(4096, max_bytes)
        self._buf = bytearray()
        self.total_bytes = 0

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total_bytes += len(chunk)
        self._buf.extend(chunk)
        overflow = len(self._buf) - self._max
        if overflow > 0:
            del self._buf[:overflow]

    @property
    def truncated(self) -> bool:
        return self.total_bytes > len(self._buf)

    def getvalue(self) -> bytes:
        return bytes(self._buf)


def _resolve_host_python(configured: str | None = None) -> str:
    """Prefer the host's primary Python installation over WinMCP Guard's own isolated .venv."""
    if configured and Path(configured).exists():
        return configured

    venv_prefix = os.path.normcase(os.path.normpath(sys.prefix))
    for directory in os.get_exec_path():
        if not directory:
            continue
        dir_norm = os.path.normcase(os.path.normpath(directory))
        if dir_norm.startswith(venv_prefix):
            continue
        if "windowsapps" in dir_norm:
            continue
        candidate = Path(directory) / ("python.exe" if sys.platform == "win32" else "python3")
        if candidate.is_file():
            return str(candidate)

    # Fallback: base_prefix Python if running inside venv
    if sys.base_prefix and os.path.normcase(sys.base_prefix) != venv_prefix:
        base_py = Path(sys.base_prefix) / ("python.exe" if sys.platform == "win32" else "bin/python3")
        if base_py.is_file():
            return str(base_py)
    return sys.executable


def _run_captured_process(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_s: int,
) -> tuple[int | None, bytes, bytes, bool, bool]:
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=_clean_subprocess_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_hidden_subprocess_kwargs(),
    )

    out_tail = _CappedTailBuffer()
    err_tail = _CappedTailBuffer()

    def _drain(pipe: Any, target: _CappedTailBuffer) -> None:
        try:
            while True:
                chunk = pipe.read(8192)
                if not chunk:
                    break
                target.append(chunk)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                pipe.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_tail), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_tail), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_pid_tree(proc.pid, proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=3)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    truncated = out_tail.truncated or err_tail.truncated
    return proc.returncode, out_tail.getvalue(), err_tail.getvalue(), timed_out, truncated


def _read_job_log_tail(
    log_path: Path,
    *,
    max_lines: int,
    grep_re: re.Pattern[str] | None = None,
    since_line: int | None = None,
) -> tuple[list[str], int]:
    """Read tail/filtered lines from a job log file with bounded memory."""
    if not log_path.exists():
        return [], 0

    if grep_re is not None or since_line is not None:
        start_at = max(1, since_line or 1)
        window: deque[str] = deque(maxlen=max_lines)
        total = 0
        with log_path.open("rb") as fh:
            for raw in fh:
                total += 1
                if total < start_at:
                    continue
                txt, _ = _decode_text_bytes(raw)
                line = txt.rstrip("\r\n")[:_MAX_JOB_LINE_CHARS]
                if grep_re is not None and not grep_re.search(line):
                    continue
                window.append(line)
        return list(window), total

    # Fast backward seek for plain tail without loading entire multi-MB log
    file_size = log_path.stat().st_size
    if file_size == 0:
        return [], 0
    chunk_size = 65_536
    collected = bytearray()
    newlines = 0
    pos = file_size
    with log_path.open("rb") as fh:
        while pos > 0 and newlines <= max_lines:
            read_len = min(chunk_size, pos)
            pos -= read_len
            fh.seek(pos)
            chunk = fh.read(read_len)
            newlines += chunk.count(b"\n")
            collected[0:0] = chunk
    txt, _ = _decode_text_bytes(bytes(collected))
    lines = [ln[:_MAX_JOB_LINE_CHARS] for ln in txt.splitlines()]
    return lines[-max_lines:], len(lines) if pos == 0 else -1


class BuiltinToolset(FileToolsMixin, GuiToolsMixin, BrowserToolsMixin):
    """Unified Windows Agent tool executor facade composing File, GUI, Browser, Shell, Python & Job modules."""

    def __init__(self, config: GuardConfig, policy: PolicyEngine, native_tools: NativeToolsRegistry):
        self._config = config
        self._policy = policy
        self._native = native_tools
        self._tcfg = config.native_tools
        self._host_python = _resolve_host_python(self._tcfg.python_executable)

        self._jobs_lock = threading.RLock()
        self._jobs: dict[str, TrackedJob] = {}
        state_dir = config.resolve_local_path(config.oauth.state_dir)
        self._state_dir = state_dir
        self._jobs_dir = state_dir / "jobs"
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_old_job_logs()

        self._shell_pool: ShellPool | None = (
            ShellPool(
                state_dir,
                env_factory=_clean_subprocess_env,
                size=self._tcfg.shell_pool.size,
                prefer_pwsh=self._tcfg.shell_pool.prefer_pwsh,
                max_commands_per_shell=self._tcfg.shell_pool.max_commands_per_shell,
                isolate_env=self._tcfg.shell_pool.isolate_env,
            )
            if self._tcfg.shell_pool.enabled
            else None
        )
        self._py_kernels: PyKernelManager | None = (
            PyKernelManager(
                state_dir,
                env_factory=_clean_subprocess_env,
                max_sessions=self._tcfg.py_kernel.max_sessions,
                idle_timeout_s=self._tcfg.py_kernel.idle_timeout_s,
            )
            if self._tcfg.py_kernel.enabled
            else None
        )

        # Separate executors so long shell/python commands never starve fast file/grep reads
        self._io_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="wmg-io")
        self._long_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wmg-long")
        self._read_fanout_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wmg-read")

        # Lazy Playwright browser state (separate ephemeral handles + isolated persistent profiles)
        self._pw_lock = asyncio.Lock()
        self._pw_manager: Any = None
        self._pw_browsers: dict[bool, Any] = {}
        self._pw_persistent_contexts: dict[str, Any] = {}
        self._pw_pages: dict[str, Any] = {}
        self._pw_last_used: float = 0.0

        self.tool_controls = native_tools.tool_controls
        self._gui_available = self.tool_controls.available("gui_list")
        self._browser_available = self.tool_controls.available("browser_open")
        self._schemas_cache_key: tuple[Any, ...] | None = None
        self._schemas_cache: list[dict[str, Any]] | None = None
        self._readonly_tools_cache: frozenset[str] = frozenset()

    def tool_schemas(self) -> list[dict[str, Any]]:
        return self.tool_controls.filter_schemas(self.all_tool_schemas())

    def all_tool_schemas(self) -> list[dict[str, Any]]:
        cache_key = (
            self._tcfg.browser_snapshot_default_screenshot,
            self._tcfg.browser_text_max_chars,
            self._tcfg.gui_state_default_screenshot,
            self._tcfg.gui_state_max_depth,
        )
        if self._schemas_cache is not None and self._schemas_cache_key == cache_key:
            return list(self._schemas_cache)

        schemas = build_builtin_tool_schemas(self._tcfg, self._native.all_tool_schemas())
        self._schemas_cache_key = cache_key
        self._schemas_cache = schemas
        self._readonly_tools_cache = frozenset(
            s["name"] for s in schemas if (s.get("annotations") or {}).get("readOnlyHint") is True
        )
        return list(schemas)

    def is_tool_enabled(self, tool_name: str) -> bool:
        return self.tool_controls.is_enabled(tool_name)

    def _cleanup_old_job_logs(self) -> None:
        cutoff = time.time() - _JOB_LOG_RETENTION_S
        try:
            for p in self._jobs_dir.glob("*.log"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink(missing_ok=True)
                except OSError:
                    continue
        except OSError:
            pass

    # ---------- Shell, Python & Jobs ----------

    def _run_shell_batch(
        self,
        commands: list[str],
        *,
        cwd: Path | None,
        initial_cwd: Path | None = None,
        timeout_s: int,
        stop_on_error: bool,
        session_name: str = "",
        reset_session: bool = False,
        owner_id: str | None = None,
    ) -> ToolOutput:
        t0 = time.perf_counter()
        if session_name:
            if self._shell_pool is None:
                return ToolOutput(
                    {"ok": False, "error": "Persistent shell session requires shell_pool.enabled=true."},
                    is_error=True,
                )
            try:
                pool_res = self._shell_pool.run_session_steps(
                    session_name,
                    commands,
                    cwd=cwd,
                    initial_cwd=initial_cwd,
                    timeout_s=timeout_s,
                    stop_on_error=stop_on_error,
                    reset=reset_session,
                    owner_id=owner_id,
                )
            except ValueError as exc:
                return ToolOutput({"ok": False, "error": str(exc)}, is_error=True)
            return self._format_pooled_batch_output(
                commands,
                pool_res,
                cwd_fallback=cwd or initial_cwd,
                t0=t0,
            )

        effective_cwd = cwd or initial_cwd or self._resolve(".")
        if self._shell_pool is not None:
            pool_res = self._shell_pool.run_steps(
                commands,
                cwd=effective_cwd,
                timeout_s=timeout_s,
                stop_on_error=stop_on_error,
            )
            return self._format_pooled_batch_output(
                commands,
                pool_res,
                cwd_fallback=effective_cwd,
                t0=t0,
            )

        cwd = effective_cwd
        if sys.platform != "win32":
            results = []
            stopped_early = False
            timed_out_any = False
            for idx, cmd in enumerate(commands, 1):
                st0 = time.perf_counter()
                ec, out_b, err_b, timed_out, _ = _run_captured_process(
                    ["/bin/bash", "-lc", cmd], cwd=cwd, timeout_s=timeout_s
                )
                so, _ = _decode_text_bytes(out_b)
                se, _ = _decode_text_bytes(err_b)
                ok_step = ec == 0 and not timed_out
                results.append({
                    "index": idx,
                    "command": cmd,
                    "ok": ok_step,
                    "exit_code": ec,
                    "elapsed_ms": round((time.perf_counter() - st0) * 1000.0, 2),
                    "stdout": so,
                    "stderr": se,
                })
                if timed_out:
                    timed_out_any = True
                if not ok_step and stop_on_error:
                    stopped_early = idx < len(commands)
                    break
            not_exec = [{"index": i, "command": commands[i - 1]} for i in range(len(results) + 1, len(commands) + 1)]
            all_ok = all(r["ok"] for r in results) and not not_exec and not timed_out_any
            return ToolOutput(
                {
                    "ok": all_ok,
                    "batch": True,
                    "cwd": str(cwd),
                    "total_commands": len(commands),
                    "executed_count": len(results),
                    "stopped_early": stopped_early,
                    "timed_out": timed_out_any,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "results": results,
                    "not_executed": not_exec,
                },
                is_error=not all_ok,
            )

        with tempfile.TemporaryDirectory(prefix="wmg_psbatch_") as tmp_dir:
            td = Path(tmp_dir)
            step_files: list[str] = []
            for idx, cmd in enumerate(commands, 1):
                sf = td / f"step_{idx:02d}.ps1"
                # UTF-8 with BOM so Windows PowerShell 5.1 parses Chinese & non-ASCII reliably
                sf.write_bytes(b"\xef\xbb\xbf" + cmd.encode("utf-8"))
                step_files.append(str(sf))

            manifest_path = td / "manifest.json"
            result_path = td / "results.jsonl"
            manifest_path.write_text(
                json.dumps(
                    {
                        "steps": [
                            {"index": idx, "command": cmd, "file": sf}
                            for idx, (cmd, sf) in enumerate(zip(commands, step_files), 1)
                        ],
                        "stop_on_error": bool(stop_on_error),
                        "result_path": str(result_path),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            runner_ps1 = td / "runner.ps1"
            runner_code = r"""param([string]$ManifestPath)
[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Continue'
$__utf8 = [System.Text.UTF8Encoding]::new($false)
$__manifest = [System.IO.File]::ReadAllText($ManifestPath, $__utf8) | ConvertFrom-Json
$__resPath = [string]$__manifest.result_path
$__stopOnErr = [bool]$__manifest.stop_on_error

foreach ($__step in $__manifest.steps) {
    $__sw = [Diagnostics.Stopwatch]::StartNew()
    $global:LASTEXITCODE = 0
    $__outLines = New-Object System.Collections.Generic.List[string]
    $__errLines = New-Object System.Collections.Generic.List[string]
    $__cmdOk = $true
    $__threw = $false
    try {
        $__items = . ([string]$__step.file) 2>&1
        $__cmdOk = $?
        if ($null -ne $__items) {
            foreach ($__it in @($__items)) {
                if ($__it -is [System.Management.Automation.ErrorRecord]) {
                    $__errLines.Add($__it.ToString())
                } elseif ($__it -is [string]) {
                    $__outLines.Add($__it)
                } elseif ($null -ne $__it) {
                    $__outLines.Add((($__it | Out-String).TrimEnd("`r", "`n")))
                }
            }
        }
    } catch {
        $__threw = $true
        $__cmdOk = $false
        $__errLines.Add($_.ToString())
    }
    $__sw.Stop()

    $__code = 0
    if ($global:LASTEXITCODE -and [int]$global:LASTEXITCODE -ne 0) {
        $__code = [int]$global:LASTEXITCODE
    } elseif ($__threw -or (-not $__cmdOk)) {
        $__code = 1
    }
    $__ok = ($__code -eq 0)

    $__entry = [ordered]@{
        index = [int]$__step.index
        command = [string]$__step.command
        ok = $__ok
        exit_code = $__code
        elapsed_ms = [Math]::Round($__sw.Elapsed.TotalMilliseconds, 2)
        stdout = ($__outLines -join "`n")
        stderr = ($__errLines -join "`n")
    }
    $__line = ($__entry | ConvertTo-Json -Compress -Depth 4) + "`n"
    [System.IO.File]::AppendAllText($__resPath, $__line, $__utf8)

    if ((-not $__ok) -and $__stopOnErr) {
        break
    }
}
"""
            runner_ps1.write_bytes(b"\xef\xbb\xbf" + runner_code.encode("utf-8"))

            full_cmd = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(runner_ps1),
                str(manifest_path),
            ]
            exit_code, out_b, err_b, timed_out, stream_trunc = _run_captured_process(
                full_cmd, cwd=cwd, timeout_s=timeout_s
            )

            results = []
            if result_path.exists():
                for raw_line in result_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        results.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue

            # If a step called `exit N` directly or runner crashed mid-step, record the interrupted step
            if len(results) < len(commands) and (
                timed_out
                or (exit_code != 0 and not results)
                or (exit_code != 0 and results and results[-1].get("ok"))
            ):
                next_idx = len(results) + 1
                so, _ = _decode_text_bytes(out_b)
                se, _ = _decode_text_bytes(err_b)
                results.append({
                    "index": next_idx,
                    "command": commands[next_idx - 1],
                    "ok": False,
                    "exit_code": exit_code if exit_code != 0 else (-1 if timed_out else 1),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "stdout": so,
                    "stderr": se or ("Timed out" if timed_out else "Shell session terminated early"),
                })

            executed_indices = {int(r.get("index", 0)) for r in results}
            not_executed = [
                {"index": idx, "command": cmd}
                for idx, cmd in enumerate(commands, 1)
                if idx not in executed_indices
            ]
            stopped_early = bool(not_executed) and (not timed_out)
            all_ok = (len(results) == len(commands)) and all(bool(r.get("ok")) for r in results) and not timed_out
            return ToolOutput(
                {
                    "ok": all_ok,
                    "batch": True,
                    "cwd": str(cwd),
                    "total_commands": len(commands),
                    "executed_count": len(results),
                    "stopped_early": stopped_early,
                    "timed_out": timed_out,
                    "output_truncated": stream_trunc,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "results": results,
                    "not_executed": not_executed,
                },
                is_error=not all_ok,
            )

    @staticmethod
    def _format_pooled_batch_output(
        commands: list[str],
        pool_res: dict[str, Any],
        *,
        cwd_fallback: Path | None,
        t0: float,
    ) -> ToolOutput:
        timed_out = bool(pool_res["timed_out"])
        stream_trunc = bool(pool_res["truncated"])
        results: list[dict[str, Any]] = []
        for st in pool_res["steps"]:
            so, _ = _decode_text_bytes(st["stdout_bytes"])
            se, _ = _decode_text_bytes(st["stderr_bytes"])
            results.append({
                "index": int(st["index"]),
                "command": str(st["command"]),
                "ok": bool(st["ok"]),
                "exit_code": st["exit_code"],
                "elapsed_ms": float(st["elapsed_ms"]),
                "stdout": so,
                "stderr": se,
            })
        executed_indices = {int(r["index"]) for r in results}
        not_executed = [
            {"index": idx, "command": cmd}
            for idx, cmd in enumerate(commands, 1)
            if idx not in executed_indices
        ]
        stopped_early = bool(not_executed) and (not timed_out)
        all_ok = (len(results) == len(commands)) and all(bool(r["ok"]) for r in results) and not timed_out
        payload: dict[str, Any] = {
            "ok": all_ok,
            "batch": True,
            "pooled": True,
            "cwd": str(pool_res.get("cwd") or cwd_fallback or ""),
            "total_commands": len(commands),
            "executed_count": len(results),
            "stopped_early": stopped_early,
            "timed_out": timed_out,
            "output_truncated": stream_trunc,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "results": results,
            "not_executed": not_executed,
        }
        if pool_res.get("session"):
            payload["session"] = pool_res["session"]
            payload["session_restarted"] = bool(pool_res.get("session_restarted", False))
            payload["shell_sessions"] = pool_res.get("shell_sessions") or []
        return ToolOutput(payload, is_error=not all_ok)

    def _run_shell(self, args: dict[str, Any]) -> ToolOutput:
        explicit_cwd_raw = str(args.get("cwd") or "").strip()
        default_cwd = self._resolve(".")
        session_name = str(args.get("session") or "").strip()
        reset_session = bool(args.get("reset", False))
        mcp_sid = CURRENT_SESSION_ID.get()

        # When continuing a persistent shell session, omit/bare "." / "./" / ".\" means keep session cwd
        if explicit_cwd_raw and not (session_name and explicit_cwd_raw in {".", "./", ".\\"}):
            cwd = self._resolve(explicit_cwd_raw)
            if not cwd.exists():
                return ToolOutput({"ok": False, "error": f"Working directory not found: {cwd}"}, is_error=True)
            explicit_cwd: Path | None = cwd
        else:
            cwd = default_cwd
            if not cwd.exists():
                return ToolOutput({"ok": False, "error": f"Working directory not found: {cwd}"}, is_error=True)
            explicit_cwd = None

        timeout_s = max(
            1,
            min(int(args.get("timeout_s") or self._tcfg.shell_default_timeout_s), self._tcfg.shell_max_timeout_s),
        )

        raw_commands = args.get("commands")
        if isinstance(raw_commands, list) and raw_commands:
            batch = [str(c) for c in raw_commands[:20] if str(c).strip()]
            single_extra = str(args.get("command") or "").strip()
            if single_extra:
                batch = [single_extra, *batch][:20]
            if not batch:
                return ToolOutput({"ok": False, "error": "commands list cannot be empty"}, is_error=True)
            stop_on_error = bool(args.get("stop_on_error", True))
            return self._run_shell_batch(
                batch,
                cwd=(explicit_cwd if session_name else cwd),
                initial_cwd=default_cwd,
                timeout_s=timeout_s,
                stop_on_error=stop_on_error,
                session_name=session_name,
                reset_session=reset_session,
                owner_id=mcp_sid,
            )

        command = str(args.get("command") or "")
        if not command.strip():
            return ToolOutput({"ok": False, "error": "Either 'command' or 'commands' is required"}, is_error=True)

        t0 = time.perf_counter()
        if session_name:
            if self._shell_pool is None:
                return ToolOutput(
                    {"ok": False, "error": "Persistent shell session requires shell_pool.enabled=true."},
                    is_error=True,
                )
            try:
                sres = self._shell_pool.run_session_steps(
                    session_name,
                    [command],
                    cwd=explicit_cwd,
                    initial_cwd=default_cwd,
                    timeout_s=timeout_s,
                    stop_on_error=True,
                    reset=reset_session,
                    owner_id=mcp_sid,
                )
            except ValueError as exc:
                return ToolOutput({"ok": False, "error": str(exc)}, is_error=True)

            steps = sres["steps"]
            if steps:
                st = steps[0]
                exit_code = st["exit_code"]
                out_b = st["stdout_bytes"]
                err_b = st["stderr_bytes"]
            else:
                exit_code = sres["overall_exit_code"]
                out_b = b""
                err_b = b""
            timed_out = bool(sres["timed_out"])
            stream_trunc = bool(sres["truncated"])
            stdout, _ = _decode_text_bytes(out_b)
            stderr, _ = _decode_text_bytes(err_b)
            return ToolOutput(
                {
                    "ok": (exit_code == 0 and not timed_out),
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "output_truncated": stream_trunc,
                    "pooled": True,
                    "session": session_name,
                    "session_restarted": bool(sres.get("session_restarted", False)),
                    "shell_sessions": sres.get("shell_sessions") or [],
                    "cwd": str(sres.get("cwd") or cwd),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "stdout": stdout,
                    "stderr": stderr,
                },
                is_error=(exit_code != 0 or timed_out),
            )

        pooled = False
        if self._shell_pool is not None:
            exit_code, out_b, err_b, timed_out, stream_trunc = self._shell_pool.run(
                command,
                cwd=cwd,
                timeout_s=timeout_s,
            )
            pooled = True
        else:
            utf8_prefix = (
                "[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            )
            full_cmd = (
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", utf8_prefix + command]
                if sys.platform == "win32"
                else ["/bin/bash", "-lc", command]
            )
            exit_code, out_b, err_b, timed_out, stream_trunc = _run_captured_process(
                full_cmd, cwd=cwd, timeout_s=timeout_s
            )
        stdout, _ = _decode_text_bytes(out_b)
        stderr, _ = _decode_text_bytes(err_b)
        return ToolOutput(
            {
                "ok": (exit_code == 0 and not timed_out),
                "exit_code": exit_code,
                "timed_out": timed_out,
                "output_truncated": stream_trunc,
                "pooled": pooled,
                "cwd": str(cwd),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "stdout": stdout,
                "stderr": stderr,
            },
            is_error=(exit_code != 0 or timed_out),
        )

    def _run_python(self, args: dict[str, Any]) -> ToolOutput:
        code = str(args.get("code") or "")
        cwd = self._resolve(str(args.get("cwd") or "."))
        if not cwd.exists():
            return ToolOutput({"ok": False, "error": f"Working directory not found: {cwd}"}, is_error=True)
        timeout_s = max(1, min(int(args.get("timeout_s") or 60), self._tcfg.shell_max_timeout_s))

        custom_py = str(args.get("python_bin") or "").strip()
        if custom_py and not is_valid_python_binary_path(custom_py):
            return ToolOutput(
                {"ok": False, "error": f"Invalid python_bin (must be a Python interpreter executable): {custom_py}"},
                is_error=True,
            )
        py_exe = custom_py if (custom_py and Path(custom_py).is_file()) else self._host_python
        session_name = str(args.get("session") or "").strip()
        reset_session = bool(args.get("reset", False))

        t0 = time.perf_counter()
        if session_name:
            if self._py_kernels is None:
                return ToolOutput(
                    {"ok": False, "error": "Persistent Python kernel is disabled by configuration."},
                    is_error=True,
                )
            mcp_sid = CURRENT_SESSION_ID.get()
            try:
                kres = self._py_kernels.run(
                    session_name,
                    code,
                    cwd=cwd,
                    python_executable=py_exe,
                    timeout_s=timeout_s,
                    reset=reset_session,
                    owner_id=mcp_sid,
                )
            except ValueError as exc:
                return ToolOutput({"ok": False, "error": str(exc)}, is_error=True)

            exit_code = kres["exit_code"]
            timed_out = bool(kres["timed_out"])
            stream_trunc = bool(kres["truncated"])
            stdout, _ = _decode_text_bytes(kres["stdout_bytes"])
            stderr, _ = _decode_text_bytes(kres["stderr_bytes"])
            payload: dict[str, Any] = {
                "ok": (exit_code == 0 and not timed_out),
                "session": session_name,
                "kernel_restarted": bool(kres["kernel_restarted"]),
                "python_sessions": self._py_kernels.list_sessions(owner_id=mcp_sid),
                "python_executable": py_exe,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "output_truncated": stream_trunc,
                "cwd": str(cwd),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "stdout": stdout,
                "stderr": stderr,
            }
            if timed_out:
                payload["hint"] = f"Session '{session_name}' timed out and was terminated; prior variables were cleared."
            return ToolOutput(payload, is_error=(exit_code != 0 or timed_out))

        with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
            tf.write(code)
            script_path = Path(tf.name)
        try:
            exit_code, out_b, err_b, timed_out, stream_trunc = _run_captured_process(
                [py_exe, "-X", "utf8", str(script_path)],
                cwd=cwd,
                timeout_s=timeout_s,
            )
        finally:
            script_path.unlink(missing_ok=True)

        stdout, _ = _decode_text_bytes(out_b)
        stderr, _ = _decode_text_bytes(err_b)
        return ToolOutput(
            {
                "ok": (exit_code == 0 and not timed_out),
                "python_executable": py_exe,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "output_truncated": stream_trunc,
                "cwd": str(cwd),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "stdout": stdout,
                "stderr": stderr,
            },
            is_error=(exit_code != 0 or timed_out),
        )

    def _job_start(self, args: dict[str, Any]) -> ToolOutput:
        command = str(args.get("command") or "")
        cwd = self._resolve(str(args.get("cwd") or "."))
        if not cwd.exists():
            return ToolOutput({"ok": False, "error": f"Working directory not found: {cwd}"}, is_error=True)
        job_id = "job_" + uuid.uuid4().hex[:8]
        name = str(args.get("name") or command.strip().splitlines()[0][:40])

        utf8_prefix = (
            "[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        )
        full_cmd = (
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", utf8_prefix + command]
            if sys.platform == "win32"
            else ["/bin/bash", "-lc", command]
        )
        proc = subprocess.Popen(
            full_cmd,
            cwd=str(cwd),
            env=_clean_subprocess_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **_hidden_subprocess_kwargs(),
        )
        log_path = self._jobs_dir / f"{job_id}.log"
        job = TrackedJob(
            job_id=job_id,
            name=name,
            command=command,
            cwd=str(cwd),
            started_at=time.time(),
            process=proc,
            log_path=log_path,
        )

        def _drain() -> None:
            assert proc.stdout is not None
            log_fh = None
            try:
                self._jobs_dir.mkdir(parents=True, exist_ok=True)
                log_fh = log_path.open("ab", buffering=65_536)
                with job.lock:
                    job.log_fh = log_fh
            except OSError:
                log_fh = None
            last_flush = time.monotonic()
            lines_seen = 0
            try:
                for raw_line in iter(proc.stdout.readline, b""):
                    lines_seen += 1
                    if log_fh is not None:
                        try:
                            with job.lock:
                                log_fh.write(raw_line)
                                now = time.monotonic()
                                # Flush early startup lines immediately so fast _job_tail calls never read 0 bytes
                                if lines_seen <= 20 or (now - last_flush >= 0.5):
                                    log_fh.flush()
                                    last_flush = now
                        except OSError:
                            pass
                    txt, _ = _decode_text_bytes(raw_line)
                    clean_ln = txt.rstrip("\r\n")[:_MAX_JOB_LINE_CHARS]
                    with job.lock:
                        job.lines.append(clean_ln)
                        job.total_lines += 1
            finally:
                if log_fh is not None:
                    with job.lock:
                        job.log_fh = None
                        with contextlib.suppress(OSError):
                            log_fh.flush()
                            log_fh.close()
                with contextlib.suppress(Exception):
                    proc.stdout.close()
                code = proc.wait()
                evicted_logs: list[Path] = []
                with self._jobs_lock:
                    with job.lock:
                        job.exit_code = code
                        job.finished_at = time.time()
                    completed = sorted(
                        (j for j in self._jobs.values() if j.finished_at is not None),
                        key=lambda j: j.finished_at,
                    )
                    for old_job in completed[:-100]:
                        del self._jobs[old_job.job_id]
                        if old_job.log_path is not None:
                            evicted_logs.append(old_job.log_path)
                for lp in evicted_logs:
                    with contextlib.suppress(OSError):
                        lp.unlink(missing_ok=True)

        with self._jobs_lock:
            self._jobs[job_id] = job
        threading.Thread(target=_drain, name=f"wmg-{job_id}", daemon=True).start()
        return ToolOutput({
            "ok": True,
            "job_id": job_id,
            "handle": f"job:{job_id}",
            "log_path": str(log_path),
            "name": name,
            "pid": proc.pid,
            "cwd": str(cwd),
        })

    def _job_list(self) -> ToolOutput:
        with self._jobs_lock:
            items = []
            for j in self._jobs.values():
                running = j.process.poll() is None
                with j.lock:
                    total_lines = j.total_lines
                    mem_lines = len(j.lines)
                items.append({
                    "job_id": j.job_id,
                    "handle": f"job:{j.job_id}",
                    "name": j.name,
                    "pid": j.process.pid,
                    "cwd": j.cwd,
                    "status": "running" if running else "exited",
                    "exit_code": j.exit_code if not running else None,
                    "lines_captured": total_lines,
                    "lines_in_memory": mem_lines,
                    "log_path": str(j.log_path) if j.log_path else None,
                })
        return ToolOutput({"ok": True, "jobs": items})

    def _job_tail(self, args: dict[str, Any]) -> ToolOutput:
        job_id = str(args.get("job_id") or "")
        n = max(1, min(int(args.get("lines") or 120), 1000))
        grep_raw = str(args.get("grep") or "").strip() or None
        since_line = int(args["since_line"]) if args.get("since_line") is not None else None

        grep_re: re.Pattern[str] | None = None
        if grep_raw:
            try:
                grep_re = re.compile(grep_raw, re.IGNORECASE)
            except re.error as exc:
                return ToolOutput({"ok": False, "error": f"Invalid grep regex: {exc}"}, is_error=True)

        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if not job:
            return ToolOutput({"ok": False, "error": f"Unknown job_id: {job_id}"}, is_error=True)

        with job.lock:
            if job.log_fh is not None:
                with contextlib.suppress(OSError):
                    job.log_fh.flush()
            total_lines = job.total_lines
            mem_lines = list(job.lines)
            log_path = job.log_path

        mem_start_line = total_lines - len(mem_lines) + 1
        # Only hit disk if caller asks for lines older than our in-memory ring buffer or uses grep/since_line
        need_older_than_mem = (
            (since_line is not None and since_line < mem_start_line)
            or (grep_re is not None and total_lines > len(mem_lines))
            or (n > len(mem_lines) and total_lines > len(mem_lines))
        )
        use_disk = log_path is not None and log_path.exists() and need_older_than_mem

        if use_disk and log_path is not None:
            tail, disk_total = _read_job_log_tail(
                log_path,
                max_lines=n,
                grep_re=grep_re,
                since_line=since_line,
            )
            effective_total = disk_total if disk_total >= 0 else total_lines
            next_since = effective_total + 1
            total_lines = max(total_lines, effective_total)
        else:
            if since_line is not None:
                offset = max(0, since_line - mem_start_line)
                sliced = mem_lines[offset:]
            else:
                sliced = mem_lines
            if grep_re is not None:
                sliced = [ln for ln in sliced if grep_re.search(ln)]
            tail = sliced[-n:]
            next_since = total_lines + 1

        running = job.process.poll() is None
        return ToolOutput({
            "ok": True,
            "job_id": job_id,
            "handle": f"job:{job_id}",
            "log_path": str(log_path) if log_path else None,
            "status": "running" if running else "exited",
            "exit_code": job.exit_code if not running else None,
            "total_lines": total_lines,
            "next_since_line": next_since,
            "output": "\n".join(tail),
        })

    def _job_stop(self, args: dict[str, Any]) -> ToolOutput:
        job_id = str(args.get("job_id") or "")
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if not job:
            return ToolOutput({"ok": False, "error": f"Unknown job_id: {job_id}"}, is_error=True)
        _kill_pid_tree(job.process.pid, job.process)
        return ToolOutput({"ok": True, "job_id": job_id, "stopped": True})

    def _job_cleanup(self, args: dict[str, Any]) -> ToolOutput:
        raw_job_id = args.get("job_id")
        if isinstance(raw_job_id, str):
            job_id: Any = raw_job_id.strip() or None
        else:
            job_id = raw_job_id
        logs_to_remove: list[Path] = []
        with self._jobs_lock:
            if job_id is not None:
                job = self._jobs.get(job_id)
                if job is None:
                    return ToolOutput({"ok": False, "error": f"Unknown job_id: {job_id}"}, is_error=True)
                if job.finished_at is None:
                    return ToolOutput({"ok": False, "error": f"Job has not finished: {job_id}"}, is_error=True)
                if job.log_path is not None:
                    logs_to_remove.append(job.log_path)
                del self._jobs[job_id]
                removed = 1
            else:
                completed_jobs = [j for j in self._jobs.values() if j.finished_at is not None]
                for cj in completed_jobs:
                    if cj.log_path is not None:
                        logs_to_remove.append(cj.log_path)
                    del self._jobs[cj.job_id]
                removed = len(completed_jobs)
        for lp in logs_to_remove:
            with contextlib.suppress(OSError):
                lp.unlink(missing_ok=True)
        return ToolOutput({"ok": True, "removed_count": removed})

    # ---------- Dispatch & Shutdown ----------

    async def call(self, tool_name: str, arguments: dict[str, Any] | None) -> ToolOutput:
        if not self.is_tool_enabled(tool_name):
            return ToolOutput({"ok": False, "error": f"Tool '{tool_name}' is disabled"}, is_error=True)
        args = arguments or {}

        if self._native.handles(tool_name):
            res = await self._native.call(tool_name, args)
            return ToolOutput(res, is_error=not bool(res.get("ok", True)))

        sync_handlers = {
            "file_read": lambda: self._file_read(args),
            "file_outline": lambda: self._file_outline(args),
            "file_write": lambda: self._file_write(args),
            "file_edit": lambda: self._file_edit(args),
            "file_patch": lambda: self._file_patch(args),
            "file_delete": lambda: self._file_delete(args),
            "file_list": lambda: self._file_list(args),
            "file_tree": lambda: self._file_tree(args),
            "file_grep": lambda: self._file_grep(args),
            "image_view": lambda: self._image_view(args),
            "git_checkpoint": lambda: self._git_checkpoint(args),
            "run_shell": lambda: self._run_shell(args),
            "run_python": lambda: self._run_python(args),
            "job_start": lambda: self._job_start(args),
            "job_list": lambda: self._job_list(),
            "job_tail": lambda: self._job_tail(args),
            "job_stop": lambda: self._job_stop(args),
            "job_cleanup": lambda: self._job_cleanup(args),
        }
        if self._gui_available:
            sync_handlers.update({
                "gui_list": lambda: self._gui_list(),
                "gui_state": lambda: self._gui_state(args),
                "gui_action": lambda: self._gui_action(args),
            })

        if tool_name in sync_handlers:
            long_tools = {
                "run_shell",
                "run_python",
                "git_checkpoint",
                "job_start",
                "job_list",
                "job_tail",
                "job_stop",
                "job_cleanup",
                "gui_state",
                "gui_action",
            }
            pool = self._long_pool if tool_name in long_tools else self._io_pool
            loop = asyncio.get_running_loop()
            ctx = contextvars.copy_context()
            try:
                return await loop.run_in_executor(pool, ctx.run, sync_handlers[tool_name])
            except Exception as exc:
                return ToolOutput({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, is_error=True)

        if self._browser_available:
            async_handlers = {
                "browser_open": self._browser_open,
                "browser_snapshot": self._browser_snapshot,
                "browser_act": self._browser_act,
                "browser_close": self._browser_close,
            }
            if tool_name in async_handlers:
                self._pw_last_used = time.monotonic()
                try:
                    return await async_handlers[tool_name](args)
                except Exception as exc:
                    return ToolOutput({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, is_error=True)

        return ToolOutput({"ok": False, "error": f"Unknown tool: {tool_name}"}, is_error=True)

    def is_readonly_tool(self, tool_name: str) -> bool:
        if not self._readonly_tools_cache:
            self.tool_schemas()
        return tool_name in self._readonly_tools_cache and self.is_tool_enabled(tool_name)

    def get_shell_session_cwd(self, session_name: str, *, owner_id: str | None = None) -> str | None:
        """Return live tracked CWD of an existing named persistent shell session for accurate policy checks."""
        if self._shell_pool is None:
            return None
        return self._shell_pool.get_session_cwd(session_name, owner_id=owner_id)

    def clear_mcp_session(self, session_id: str | None) -> None:
        """Tear down persistent shell/python workers owned by a closed MCP session."""
        sid = (session_id or "").strip()
        if not sid:
            return
        if self._shell_pool is not None:
            with contextlib.suppress(Exception):
                self._shell_pool.clear_owner_sessions(sid)
        if self._py_kernels is not None:
            with contextlib.suppress(Exception):
                self._py_kernels.clear_owner_sessions(sid)

    def close(self) -> None:
        self.kill_all_jobs()
        if self._shell_pool is not None:
            with contextlib.suppress(Exception):
                self._shell_pool.close()
        if self._py_kernels is not None:
            with contextlib.suppress(Exception):
                self._py_kernels.close()
        for pool in (self._io_pool, self._long_pool, self._read_fanout_pool):
            with contextlib.suppress(Exception):
                pool.shutdown(wait=False, cancel_futures=True)

    def kill_all_jobs(self) -> int:
        killed = 0
        with self._jobs_lock:
            for job in self._jobs.values():
                if job.process.poll() is None:
                    _kill_pid_tree(job.process.pid, job.process)
                    killed += 1
        if self._shell_pool is not None:
            with contextlib.suppress(Exception):
                self._shell_pool.reset()
        if self._py_kernels is not None:
            with contextlib.suppress(Exception):
                self._py_kernels.reset_all()
        return killed
