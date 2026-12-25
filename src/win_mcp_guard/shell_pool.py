from __future__ import annotations

import codecs
import contextlib
import json
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .json_fast import dumps_bytes as _dumps_json_bytes, loads as _loads_json

_MAX_CAPTURE_BYTES = 2 * 1024 * 1024  # 2 MB cap per stream
_SENTINEL_PREFIX = "__WMG_DONE__"
_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"start_new_session": True}
    kwargs: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    si_cls = getattr(subprocess, "STARTUPINFO", None)
    if si_cls is not None:
        si = si_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs


def _terminate_pid_fallback(pid: int) -> None:
    """Best-effort OS-level process kill when taskkill fails and no Popen handle is available."""
    if pid <= 0:
        return
    if sys.platform == "win32":
        try:
            import ctypes
            import ctypes.wintypes as wt

            PROCESS_TERMINATE = 0x0001
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            k32.OpenProcess.restype = wt.HANDLE
            k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
            k32.TerminateProcess.restype = wt.BOOL
            k32.CloseHandle.argtypes = [wt.HANDLE]
            k32.CloseHandle.restype = wt.BOOL
            handle = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
            if handle:
                try:
                    k32.TerminateProcess(handle, 1)
                finally:
                    k32.CloseHandle(handle)
        except Exception:
            pass
    else:
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def _kill_pid_tree(pid: int, proc: subprocess.Popen[Any] | None = None) -> None:
    if pid <= 0 and proc is None:
        return
    if sys.platform == "win32":
        taskkill_ok = False
        if pid > 0:
            try:
                res = subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                    **_hidden_subprocess_kwargs(),
                )
                taskkill_ok = res.returncode == 0
            except Exception:
                taskkill_ok = False
        if proc is not None:
            if not taskkill_ok or proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.kill()
        elif not taskkill_ok and pid > 0:
            _terminate_pid_fallback(pid)
    else:
        if pid > 0:
            # Kill entire POSIX process group (prevents orphaned grandchild processes)
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.kill()


def _read_tail_bytes(path: Path, max_bytes: int = _MAX_CAPTURE_BYTES) -> tuple[bytes, bool]:
    if not path.exists():
        return b"", False
    try:
        size = path.stat().st_size
        if size <= 0:
            return b"", False
        if size <= max_bytes:
            return path.read_bytes(), False
        with path.open("rb") as fh:
            fh.seek(size - max_bytes)
            return fh.read(max_bytes), True
    except OSError:
        return b"", False


def resolve_shell_executable(*, prefer_pwsh: bool = True) -> list[str]:
    if sys.platform == "win32":
        exe: str | None = None
        if prefer_pwsh:
            exe = shutil.which("pwsh") or shutil.which("pwsh.exe")
        if not exe:
            exe = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
        return [
            exe,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
        ]
    bash = shutil.which("bash") or "/bin/bash"
    return [bash]


# Pure ASCII runner script (written with UTF-8 BOM on Windows for PS 5.1 + PS 7 compatibility)
_PS_RUNNER_SCRIPT = r"""[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Continue'
$__utf8 = [System.Text.UTF8Encoding]::new($false)
$__origDir = (Get-Location).Path
$__maxCaptureBytes = 2097152

while ($true) {
    $__rawLine = [Console]::In.ReadLine()
    if ($null -eq $__rawLine) {
        break
    }
    $__trimmed = $__rawLine.Trim()
    if ($__trimmed.Length -eq 0) {
        continue
    }
    if ($__trimmed -eq '__WMG_EXIT__') {
        break
    }

    $__req = $null
    try {
        $__req = $__trimmed | ConvertFrom-Json
    } catch {
        continue
    }

    $__reqId = [string]$__req.id
    $__cwd = [string]$__req.cwd
    $__isolateEnv = [bool]$__req.isolate_env
    $__persistState = [bool]$__req.persist_state
    $__stopOnErr = [bool]$__req.stop_on_error
    $__metaPath = [string]$__req.meta
    $__steps = @($__req.steps)

    if ($__metaPath) {
        [System.IO.File]::WriteAllText($__metaPath, "", $__utf8)
    }

    $__envSnap = $null
    if ($__isolateEnv -and (-not $__persistState)) {
        $__envSnap = @{}
        foreach ($__e in [System.Environment]::GetEnvironmentVariables().GetEnumerator()) {
            $__envSnap[[string]$__e.Key] = [string]$__e.Value
        }
    }

    $__overallCode = 0
    try {
        if ($__cwd) {
            Set-Location -LiteralPath $__cwd
        }

        $__isSingle = ($__steps.Count -eq 1)
        $global:LASTEXITCODE = 0

        if ($__persistState) {
            # Named persistent shell session: dot-source steps directly in the session scope so
            # variables, env vars, virtualenvs, and `Set-Location` survive across tool calls.
            $__lastCode = 0
            foreach ($__step in $__steps) {
                $__sw = [Diagnostics.Stopwatch]::StartNew()
                $global:LASTEXITCODE = 0
                $Error.Clear()
                $__outLines = New-Object System.Collections.Generic.List[string]
                $__errLines = New-Object System.Collections.Generic.List[string]
                $__outBytes = 0
                $__errBytes = 0
                $__outTrunc = $false
                $__errTrunc = $false
                $__cmdOk = $true
                $__threw = $false
                $__hasPsErr = $false
                try {
                    $__items = . ([string]$__step.file) *>&1
                    $__cmdOk = $?
                    if ($null -ne $__items) {
                        foreach ($__it in @($__items)) {
                            if ($__it -is [System.Management.Automation.ErrorRecord]) {
                                $__s = $__it.ToString()
                                if ($__errBytes -lt $__maxCaptureBytes) {
                                    $__errLines.Add($__s)
                                    $__errBytes += $__s.Length + 1
                                } else {
                                    $__errTrunc = $true
                                }
                                if ($__it.FullyQualifiedErrorId -notlike 'NativeCommandError*') {
                                    $__hasPsErr = $true
                                }
                            } elseif ($__it -is [System.Management.Automation.WarningRecord]) {
                                $__s = "WARNING: " + $__it.Message
                                if ($__errBytes -lt $__maxCaptureBytes) {
                                    $__errLines.Add($__s)
                                    $__errBytes += $__s.Length + 1
                                } else {
                                    $__errTrunc = $true
                                }
                            } elseif ($__it -is [System.Management.Automation.InformationRecord]) {
                                if ($null -ne $__it.MessageData) {
                                    $__s = $__it.MessageData.ToString()
                                    if ($__outBytes -lt $__maxCaptureBytes) {
                                        $__outLines.Add($__s)
                                        $__outBytes += $__s.Length + 1
                                    } else {
                                        $__outTrunc = $true
                                    }
                                }
                            } elseif ($__it -is [string]) {
                                if ($__outBytes -lt $__maxCaptureBytes) {
                                    $__outLines.Add($__it)
                                    $__outBytes += $__it.Length + 1
                                } else {
                                    $__outTrunc = $true
                                }
                            } elseif ($null -ne $__it) {
                                $__s = (($__it | Out-String).TrimEnd("`r", "`n"))
                                if ($__outBytes -lt $__maxCaptureBytes) {
                                    $__outLines.Add($__s)
                                    $__outBytes += $__s.Length + 1
                                } else {
                                    $__outTrunc = $true
                                }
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
                } elseif ($__threw -or (-not $__cmdOk) -or $__hasPsErr) {
                    $__code = 1
                }
                $__ok = ($__code -eq 0)
                $__lastCode = $__code
                $__outPath = [string]$__step.out
                $__errPath = [string]$__step.err
                if ($__outLines.Count -gt 0) {
                    [System.IO.File]::WriteAllText($__outPath, ($__outLines -join "`n") + "`n", $__utf8)
                } else {
                    [System.IO.File]::WriteAllText($__outPath, "", $__utf8)
                }
                if ($__errLines.Count -gt 0) {
                    [System.IO.File]::WriteAllText($__errPath, ($__errLines -join "`n") + "`n", $__utf8)
                } else {
                    [System.IO.File]::WriteAllText($__errPath, "", $__utf8)
                }
                if ($__metaPath) {
                    $__entry = [ordered]@{
                        index = [int]$__step.index
                        ok = $__ok
                        exit_code = $__code
                        elapsed_ms = [Math]::Round($__sw.Elapsed.TotalMilliseconds, 2)
                        truncated = ($__outTrunc -or $__errTrunc)
                        cwd = (Get-Location).Path
                    }
                    $__jsonLine = ($__entry | ConvertTo-Json -Compress -Depth 3) + "`n"
                    [System.IO.File]::AppendAllText($__metaPath, $__jsonLine, $__utf8)
                }
                if ((-not $__ok) -and $__stopOnErr) {
                    break
                }
            }
            $__overallCode = $__lastCode
        } else {
            # Isolated pool request: run inside one child scriptblock so local vars are discarded afterward.
            $__overallCode = & {
                param($__innerSteps, $__innerStopOnErr, $__innerMetaPath, $__innerUtf8, $__innerIsSingle, $__capBytes)
                $__lastCode = 0
                foreach ($__step in $__innerSteps) {
                    $__sw = [Diagnostics.Stopwatch]::StartNew()
                    $global:LASTEXITCODE = 0
                    $Error.Clear()
                    $__outLines = New-Object System.Collections.Generic.List[string]
                    $__errLines = New-Object System.Collections.Generic.List[string]
                    $__outBytes = 0
                    $__errBytes = 0
                    $__outTrunc = $false
                    $__errTrunc = $false
                    $__cmdOk = $true
                    $__threw = $false
                    $__hasPsErr = $false
                    try {
                        if ($__innerIsSingle) {
                            $__items = & ([string]$__step.file) *>&1
                        } else {
                            $__items = . ([string]$__step.file) *>&1
                        }
                        $__cmdOk = $?
                        if ($null -ne $__items) {
                            foreach ($__it in @($__items)) {
                                if ($__it -is [System.Management.Automation.ErrorRecord]) {
                                    $__s = $__it.ToString()
                                    if ($__errBytes -lt $__capBytes) {
                                        $__errLines.Add($__s)
                                        $__errBytes += $__s.Length + 1
                                    } else {
                                        $__errTrunc = $true
                                    }
                                    if ($__it.FullyQualifiedErrorId -notlike 'NativeCommandError*') {
                                        $__hasPsErr = $true
                                    }
                                } elseif ($__it -is [System.Management.Automation.WarningRecord]) {
                                    $__s = "WARNING: " + $__it.Message
                                    if ($__errBytes -lt $__capBytes) {
                                        $__errLines.Add($__s)
                                        $__errBytes += $__s.Length + 1
                                    } else {
                                        $__errTrunc = $true
                                    }
                                } elseif ($__it -is [System.Management.Automation.InformationRecord]) {
                                    if ($null -ne $__it.MessageData) {
                                        $__s = $__it.MessageData.ToString()
                                        if ($__outBytes -lt $__capBytes) {
                                            $__outLines.Add($__s)
                                            $__outBytes += $__s.Length + 1
                                        } else {
                                            $__outTrunc = $true
                                        }
                                    }
                                } elseif ($__it -is [string]) {
                                    if ($__outBytes -lt $__capBytes) {
                                        $__outLines.Add($__it)
                                        $__outBytes += $__it.Length + 1
                                    } else {
                                        $__outTrunc = $true
                                    }
                                } elseif ($null -ne $__it) {
                                    $__s = (($__it | Out-String).TrimEnd("`r", "`n"))
                                    if ($__outBytes -lt $__capBytes) {
                                        $__outLines.Add($__s)
                                        $__outBytes += $__s.Length + 1
                                    } else {
                                        $__outTrunc = $true
                                    }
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
                    } elseif ($__threw -or (-not $__cmdOk) -or $__hasPsErr) {
                        $__code = 1
                    }
                    $__ok = ($__code -eq 0)
                    $__lastCode = $__code

                    $__outPath = [string]$__step.out
                    $__errPath = [string]$__step.err
                    if ($__outLines.Count -gt 0) {
                        [System.IO.File]::WriteAllText($__outPath, ($__outLines -join "`n") + "`n", $__innerUtf8)
                    } else {
                        [System.IO.File]::WriteAllText($__outPath, "", $__innerUtf8)
                    }
                    if ($__errLines.Count -gt 0) {
                        [System.IO.File]::WriteAllText($__errPath, ($__errLines -join "`n") + "`n", $__innerUtf8)
                    } else {
                        [System.IO.File]::WriteAllText($__errPath, "", $__innerUtf8)
                    }

                    if ($__innerMetaPath) {
                        $__entry = [ordered]@{
                            index = [int]$__step.index
                            ok = $__ok
                            exit_code = $__code
                            elapsed_ms = [Math]::Round($__sw.Elapsed.TotalMilliseconds, 2)
                            truncated = ($__outTrunc -or $__errTrunc)
                        }
                        $__jsonLine = ($__entry | ConvertTo-Json -Compress -Depth 3) + "`n"
                        [System.IO.File]::AppendAllText($__innerMetaPath, $__jsonLine, $__innerUtf8)
                    }

                    if ((-not $__ok) -and $__innerStopOnErr) {
                        break
                    }
                }
                return $__lastCode
            } $__steps $__stopOnErr $__metaPath $__utf8 $__isSingle $__maxCaptureBytes
        }
        if ($global:LASTEXITCODE -and [int]$global:LASTEXITCODE -ne 0 -and ($null -eq $__overallCode -or [int]$__overallCode -eq 0)) {
            $__overallCode = [int]$global:LASTEXITCODE
        }
    } catch {
        $__overallCode = 1
        if ($__steps.Count -gt 0) {
            try {
                [System.IO.File]::AppendAllText([string]$__steps[0].err, $_.ToString() + "`n", $__utf8)
            } catch {}
        }
    } finally {
        if (-not $__persistState) {
            try {
                Set-Location -LiteralPath $__origDir
            } catch {}
            if ($null -ne $__envSnap) {
                $__curEnv = [System.Environment]::GetEnvironmentVariables()
                foreach ($__k in @($__curEnv.Keys)) {
                    $__ks = [string]$__k
                    if (-not $__envSnap.ContainsKey($__ks)) {
                        [System.Environment]::SetEnvironmentVariable($__ks, $null)
                    }
                }
                foreach ($__kv in $__envSnap.GetEnumerator()) {
                    if ([System.Environment]::GetEnvironmentVariable($__kv.Key) -ne $__kv.Value) {
                        [System.Environment]::SetEnvironmentVariable($__kv.Key, $__kv.Value)
                    }
                }
            }
        }
    }

    if ($__overallCode -is [array]) {
        $__overallCode = $__overallCode[-1]
    }
    if ($null -eq $__overallCode) {
        $__overallCode = 0
    }
    [Console]::Out.WriteLine("")
    [Console]::Out.WriteLine("__WMG_DONE__ $__reqId $([int]$__overallCode)")
    [Console]::Out.Flush()
}
"""


_BASH_RUNNER_SCRIPT = r"""#!/usr/bin/env bash
set +e
while IFS= read -r line; do
    if [ -z "$line" ]; then
        continue
    fi
    if [ "$line" = "__WMG_EXIT__" ]; then
        break
    fi
    # Protocol: "<mode> <req_id> <req_file>" where mode is "I" (isolated subshell) or "P" (persistent session)
    read -r mode req_id req_file <<< "$line"
    if [ ! -f "$req_file" ]; then
        continue
    fi
    if [ "$mode" = "P" ]; then
        source "$req_file"
        overall_rc=$?
    else
        (
            source "$req_file"
        )
        overall_rc=$?
    fi
    printf "\n__WMG_DONE__ %s %d\n" "$req_id" "$overall_rc"
done
"""


class PersistentShell:
    """One long-lived PowerShell (Windows) or bash (POSIX) worker speaking a sentinel-delimited protocol."""

    def __init__(
        self,
        work_dir: Path,
        *,
        env: dict[str, str],
        prefer_pwsh: bool = True,
        max_commands: int = 200,
        persistent_state: bool = False,
    ):
        self._work_dir = work_dir
        self._work_dir.mkdir(parents=True, exist_ok=True)
        self._max_commands = max(1, int(max_commands))
        self._persistent_state = bool(persistent_state)
        self._commands_run = 0
        self._healthy = True
        self._closed = False
        self._lock = threading.Lock()
        self._line_q: queue.Queue[str | None] = queue.Queue()
        self._stray_stderr: list[bytes] = []
        self.created_at = time.monotonic()
        self.last_used = self.created_at
        self.in_use = False
        self.current_cwd: str = ""

        self._is_win = sys.platform == "win32"
        cmd_prefix = resolve_shell_executable(prefer_pwsh=prefer_pwsh)
        if self._is_win:
            self._runner_path = self._work_dir / "runner.ps1"
            self._runner_path.write_bytes(codecs.BOM_UTF8 + _PS_RUNNER_SCRIPT.encode("utf-8"))
            full_cmd = [*cmd_prefix, str(self._runner_path)]
        else:
            self._runner_path = self._work_dir / "runner.sh"
            self._runner_path.write_bytes(_BASH_RUNNER_SCRIPT.encode("utf-8"))
            full_cmd = [*cmd_prefix, str(self._runner_path)]

        # Reusable slot scratch paths (avoids per-command file creation/unlink + Defender new-.ps1 scans)
        self._meta_slot = self._work_dir / "slot_meta.jsonl"
        self._req_slot = self._work_dir / "slot_req.sh"

        self._proc = subprocess.Popen(
            full_cmd,
            cwd=str(self._work_dir),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_hidden_subprocess_kwargs(),
        )

        self._t_out = threading.Thread(target=self._drain_stdout, name="wmg-sh-out", daemon=True)
        self._t_err = threading.Thread(target=self._drain_stderr, name="wmg-sh-err", daemon=True)
        self._t_out.start()
        self._t_err.start()

    @property
    def healthy(self) -> bool:
        if not self._healthy or self._closed:
            return False
        if not self._persistent_state and self._commands_run >= self._max_commands:
            return False
        return self._proc.poll() is None

    @property
    def pid(self) -> int:
        return int(self._proc.pid)

    def _drain_stdout(self) -> None:
        pipe = self._proc.stdout
        if pipe is None:
            self._line_q.put(None)
            return
        try:
            for raw in iter(pipe.readline, b""):
                self._line_q.put(raw.decode("utf-8", errors="replace"))
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                pipe.close()
            self._line_q.put(None)

    def _drain_stderr(self) -> None:
        pipe = self._proc.stderr
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                if len(self._stray_stderr) < 16:
                    self._stray_stderr.append(chunk)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                pipe.close()

    def _flush_stale_lines(self) -> None:
        while True:
            try:
                item = self._line_q.get_nowait()
                if item is None:
                    self._line_q.put(None)
                    self._healthy = False
                    break
            except queue.Empty:
                break

    def _wait_for_sentinel(self, req_id: str, timeout_s: float) -> tuple[int | None, bool, list[str]]:
        """Wait for `__WMG_DONE__ <req_id> <code>`. Returns (exit_code, timed_out, stray_stdout_lines)."""
        prefix = f"{_SENTINEL_PREFIX} {req_id} "
        deadline = time.monotonic() + max(0.2, float(timeout_s))
        stray: list[str] = []

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._healthy = False
                _kill_pid_tree(self._proc.pid, self._proc)
                with contextlib.suppress(Exception):
                    self._proc.wait(timeout=2)
                return None, True, stray

            try:
                line = self._line_q.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if self._proc.poll() is not None:
                    # Drain any last sentinel already queued before EOF
                    continue
                continue

            if line is None:
                # Shell process exited prematurely (e.g. [Environment]::Exit(3) or killed)
                self._healthy = False
                with contextlib.suppress(Exception):
                    self._proc.wait(timeout=2)
                rc = self._proc.returncode
                return (rc if rc is not None else 1), False, stray

            stripped = line.strip()
            if stripped.startswith(prefix):
                tail = stripped[len(prefix) :].strip()
                try:
                    code = int(tail.split()[0])
                except (ValueError, IndexError):
                    code = 0
                return code, False, stray
            if stripped:
                stray.append(line)

    def _write_bash_request_script(
        self,
        *,
        cwd: Path | None,
        steps: list[dict[str, Any]],
        meta_path: Path,
        stop_on_error: bool,
        persist_state: bool,
    ) -> Path:
        def _shq(val: str) -> str:
            return "'" + val.replace("'", "'\"'\"'") + "'"

        lines = [
            f": > {_shq(str(meta_path))}",
            "__wmg_last_rc=0",
        ]
        if cwd is not None:
            if persist_state:
                lines.append(f"cd {_shq(str(cwd))} || return 1")
            else:
                lines.append(f"cd {_shq(str(cwd))} || exit 1")
        for st in steps:
            idx = int(st["index"])
            sf = _shq(str(st["file"]))
            of = _shq(str(st["out"]))
            ef = _shq(str(st["err"]))
            mf = _shq(str(meta_path))
            lines.extend([
                "__wmg_t0=$(date +%s%3N 2>/dev/null || echo 0)",
                f"source {sf} >{of} 2>{ef}",
                "__wmg_rc=$?",
                "__wmg_t1=$(date +%s%3N 2>/dev/null || echo 0)",
                "__wmg_ms=0",
                'if [ "$__wmg_t1" -ge "$__wmg_t0" ] 2>/dev/null; then __wmg_ms=$((__wmg_t1 - __wmg_t0)); fi',
                '__wmg_ok=false; if [ "$__wmg_rc" -eq 0 ]; then __wmg_ok=true; fi',
                f'printf \'{{"index":%d,"ok":%s,"exit_code":%d,"elapsed_ms":%d}}\\n\' {idx} "$__wmg_ok" "$__wmg_rc" "$__wmg_ms" >> {mf}',
                "__wmg_last_rc=$__wmg_rc",
            ])
            if stop_on_error:
                if persist_state:
                    lines.append(
                        f'if [ "$__wmg_rc" -ne 0 ]; then pwd > {_shq(str(self._work_dir / "slot_cwd.txt"))}; return "$__wmg_rc"; fi'
                    )
                else:
                    lines.append('if [ "$__wmg_rc" -ne 0 ]; then exit "$__wmg_rc"; fi')
        if persist_state:
            lines.append(f'pwd > {_shq(str(self._work_dir / "slot_cwd.txt"))}')
            lines.append('return "$__wmg_last_rc"')
        else:
            lines.append('exit "$__wmg_last_rc"')
        self._req_slot.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
        return self._req_slot

    def run_steps(
        self,
        commands: list[str],
        *,
        cwd: Path | None,
        timeout_s: int,
        stop_on_error: bool = True,
        isolate_env: bool = True,
        persist_state: bool | None = None,
    ) -> dict[str, Any]:
        """Execute 1 or more commands in one request inside this persistent shell."""
        use_persist = self._persistent_state if persist_state is None else bool(persist_state)
        with self._lock:
            if not self.healthy or self._proc.stdin is None:
                raise RuntimeError("PersistentShell is not healthy")

            self._flush_stale_lines()
            self._stray_stderr.clear()
            req_id = secrets.token_hex(8)
            meta_path = self._meta_slot
            # Truncate reusable meta file before execution
            meta_path.write_bytes(b"")
            steps_spec: list[dict[str, Any]] = []

            for idx, cmd in enumerate(commands, 1):
                ext = ".ps1" if self._is_win else ".sh"
                cmd_file = self._work_dir / f"slot_{idx:02d}{ext}"
                out_file = self._work_dir / f"slot_{idx:02d}.out"
                err_file = self._work_dir / f"slot_{idx:02d}.err"
                if self._is_win:
                    cmd_file.write_bytes(codecs.BOM_UTF8 + cmd.encode("utf-8"))
                else:
                    cmd_file.write_bytes((cmd + "\n").encode("utf-8"))
                # Clear prior step output so aborted runs never read stale output
                out_file.write_bytes(b"")
                err_file.write_bytes(b"")
                steps_spec.append({
                    "index": idx,
                    "command": cmd,
                    "file": str(cmd_file),
                    "out": str(out_file),
                    "err": str(err_file),
                })

            if self._is_win:
                payload = {
                    "id": req_id,
                    "cwd": str(cwd) if cwd is not None else "",
                    "isolate_env": bool(isolate_env) and (not use_persist),
                    "persist_state": use_persist,
                    "stop_on_error": bool(stop_on_error),
                    "meta": str(meta_path),
                    "steps": [
                        {"index": s["index"], "file": s["file"], "out": s["out"], "err": s["err"]}
                        for s in steps_spec
                    ],
                }
                wire = _dumps_json_bytes(payload) + b"\n"
            else:
                req_script = self._write_bash_request_script(
                    cwd=cwd,
                    steps=steps_spec,
                    meta_path=meta_path,
                    stop_on_error=stop_on_error,
                    persist_state=use_persist,
                )
                mode_flag = "P" if use_persist else "I"
                wire = f"{mode_flag} {req_id} {req_script}\n".encode("utf-8")

            try:
                self._proc.stdin.write(wire)
                self._proc.stdin.flush()
            except OSError as exc:
                self._healthy = False
                raise RuntimeError(f"Failed to write to persistent shell stdin: {exc}") from exc

            overall_code, timed_out, stray_out = self._wait_for_sentinel(req_id, timeout_s=timeout_s)
            self.last_used = time.monotonic()
            if not timed_out and self._healthy:
                self._commands_run += len(commands)
                if not use_persist and self._commands_run >= self._max_commands:
                    self._healthy = False

            # Parse per-step metadata written by runner
            meta_by_idx: dict[int, dict[str, Any]] = {}
            if meta_path.exists():
                for ln in meta_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        item = _loads_json(ln)
                        meta_by_idx[int(item["index"])] = item
                        if item.get("cwd"):
                            self.current_cwd = str(item["cwd"])
                    except Exception:
                        continue

            if use_persist and not self._is_win:
                cwd_file = self._work_dir / "slot_cwd.txt"
                if cwd_file.exists():
                    with contextlib.suppress(OSError):
                        val = cwd_file.read_text(encoding="utf-8", errors="replace").strip()
                        if val:
                            self.current_cwd = val

            step_results: list[dict[str, Any]] = []
            any_truncated = False
            for st in steps_spec:
                idx = int(st["index"])
                if idx not in meta_by_idx:
                    continue
                m = meta_by_idx[idx]
                out_b, t_out = _read_tail_bytes(Path(st["out"]))
                err_b, t_err = _read_tail_bytes(Path(st["err"]))
                step_trunc = bool(m.get("truncated")) or t_out or t_err
                if step_trunc:
                    any_truncated = True
                step_results.append({
                    "index": idx,
                    "command": st["command"],
                    "ok": bool(m.get("ok")),
                    "exit_code": int(m.get("exit_code", 0)),
                    "elapsed_ms": float(m.get("elapsed_ms", 0.0)),
                    "stdout_bytes": out_b,
                    "stderr_bytes": err_b,
                    "truncated": step_trunc,
                })

            # Handle interrupted/timed-out/hard-exited step that didn't flush its meta line
            if len(step_results) < len(steps_spec) and (
                timed_out
                or (overall_code not in (0, None) and (not step_results or step_results[-1]["ok"]))
            ):
                next_idx = len(step_results) + 1
                st = steps_spec[next_idx - 1]
                out_b, t_out = _read_tail_bytes(Path(st["out"]))
                err_b, t_err = _read_tail_bytes(Path(st["err"]))
                if not out_b and stray_out:
                    out_b = "".join(stray_out).encode("utf-8", errors="replace")
                if not err_b and self._stray_stderr:
                    err_b = b"".join(self._stray_stderr)
                if t_out or t_err:
                    any_truncated = True
                ec = overall_code if overall_code not in (0, None) else (None if timed_out else 1)
                step_results.append({
                    "index": next_idx,
                    "command": st["command"],
                    "ok": False,
                    "exit_code": ec,
                    "elapsed_ms": 0.0,
                    "stdout_bytes": out_b,
                    "stderr_bytes": err_b,
                    "truncated": t_out or t_err,
                })
            elif len(step_results) == 1 and not step_results[0]["stdout_bytes"] and stray_out:
                # Fallback if a command wrote directly to raw console stdout bypassing PowerShell stream
                step_results[0]["stdout_bytes"] = "".join(stray_out).encode("utf-8", errors="replace")

            return {
                "overall_exit_code": overall_code,
                "timed_out": timed_out,
                "truncated": any_truncated,
                "cwd": self.current_cwd or (str(cwd) if cwd is not None else ""),
                "steps": step_results,
            }

    def run(
        self,
        script: str,
        *,
        cwd: Path | None,
        timeout_s: int,
        isolate_env: bool = True,
        persist_state: bool | None = None,
    ) -> tuple[int | None, bytes, bytes, bool, bool]:
        """Same 5-tuple signature as tools_builtin._run_captured_process."""
        res = self.run_steps(
            [script],
            cwd=cwd,
            timeout_s=timeout_s,
            stop_on_error=True,
            isolate_env=isolate_env,
            persist_state=persist_state,
        )
        steps = res["steps"]
        if steps:
            st = steps[0]
            return (
                st["exit_code"],
                st["stdout_bytes"],
                st["stderr_bytes"],
                bool(res["timed_out"]),
                bool(res["truncated"]),
            )
        return res["overall_exit_code"], b"", b"", bool(res["timed_out"]), bool(res["truncated"])

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._healthy = False
        try:
            if self._proc.poll() is None and self._proc.stdin is not None:
                with contextlib.suppress(OSError):
                    self._proc.stdin.write(b"__WMG_EXIT__\n")
                    self._proc.stdin.flush()
                    self._proc.stdin.close()
                try:
                    self._proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    _kill_pid_tree(self._proc.pid, self._proc)
                    with contextlib.suppress(Exception):
                        self._proc.wait(timeout=1.5)
        except Exception:
            _kill_pid_tree(self._proc.pid, self._proc)
        finally:
            shutil.rmtree(self._work_dir, ignore_errors=True)


class ShellPool:
    """Thread-safe pool of warm PersistentShell workers + named stateful shell sessions."""

    def __init__(
        self,
        state_dir: Path,
        *,
        env_factory: Any,
        size: int = 2,
        prefer_pwsh: bool = True,
        max_commands_per_shell: int = 200,
        isolate_env: bool = True,
        max_named_sessions: int = 6,
        session_idle_timeout_s: float = 900.0,
    ):
        self._root_dir = state_dir / "shell_pool"
        self._env_factory = env_factory
        self._size = max(1, min(int(size), 8))
        self._max_total = self._size * 2
        self._prefer_pwsh = bool(prefer_pwsh)
        self._max_commands = max(10, int(max_commands_per_shell))
        self._isolate_env = bool(isolate_env)
        self._max_named_sessions = max(1, min(int(max_named_sessions), 16))
        self._session_idle_timeout_s = max(30.0, float(session_idle_timeout_s))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._idle: deque[PersistentShell] = deque()
        self._active: set[PersistentShell] = set()
        self._spawning = 0
        self._closed = False
        self._replenishing = 0

        # Named stateful shell sessions (env/cwd/vars persist across calls like run_python sessions)
        self._sessions_lock = threading.Lock()
        self._named_sessions: dict[str, PersistentShell] = {}
        self._named_locks: dict[str, threading.Lock] = {}
        self._named_spawning = 0
        self._reaper_stop = threading.Event()
        self._reaper = threading.Thread(target=self._reap_loop, name="wmg-sh-reaper", daemon=True)
        self._reaper.start()

    def _spawn(self, *, persistent_state: bool = False, tag: str = "sh") -> PersistentShell:
        self._root_dir.mkdir(parents=True, exist_ok=True)
        sh_dir = self._root_dir / f"{tag}_{secrets.token_hex(4)}"
        return PersistentShell(
            sh_dir,
            env=self._env_factory(),
            prefer_pwsh=self._prefer_pwsh,
            max_commands=self._max_commands,
            persistent_state=persistent_state,
        )

    def _reap_loop(self) -> None:
        while not self._reaper_stop.wait(timeout=30.0):
            if self._closed:
                break
            now = time.monotonic()
            to_close: list[PersistentShell] = []
            with self._sessions_lock:
                for name, sh in list(self._named_sessions.items()):
                    if sh.in_use:
                        continue
                    if (not sh.healthy) or ((now - sh.last_used) >= self._session_idle_timeout_s):
                        self._named_sessions.pop(name, None)
                        to_close.append(sh)
            for sh in to_close:
                with contextlib.suppress(Exception):
                    sh.close()

    def _maybe_replenish_async(self) -> None:
        with self._lock:
            if self._closed:
                return
            current = len(self._idle) + len(self._active) + self._spawning + self._replenishing
            if len(self._idle) >= self._size or current >= self._size:
                return
            self._replenishing += 1

        def _worker() -> None:
            shell: PersistentShell | None = None
            try:
                shell = self._spawn()
                with self._cond:
                    if self._closed or len(self._idle) >= self._size:
                        to_close = shell
                        shell = None
                    else:
                        self._idle.append(shell)
                        self._cond.notify()
                        to_close = None
                        shell = None
                if to_close is not None:
                    to_close.close()
            except Exception:
                if shell is not None:
                    shell.close()
            finally:
                with self._cond:
                    self._replenishing = max(0, self._replenishing - 1)
                    self._cond.notify_all()

        threading.Thread(target=_worker, name="wmg-shell-replenish", daemon=True).start()

    def acquire(self, *, timeout_s: float = 30.0) -> PersistentShell:
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        with self._cond:
            while True:
                if self._closed:
                    raise RuntimeError("ShellPool is closed")
                while self._idle:
                    sh = self._idle.popleft()
                    if sh.healthy:
                        self._active.add(sh)
                        return sh
                    threading.Thread(target=sh.close, daemon=True).start()

                total_live = len(self._active) + self._spawning
                if total_live < self._max_total:
                    self._spawning += 1
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(f"ShellPool exhausted (max_total={self._max_total})")
                self._cond.wait(timeout=min(remaining, 0.5))

        try:
            sh = self._spawn()
        except Exception:
            with self._cond:
                self._spawning = max(0, self._spawning - 1)
                self._cond.notify()
            raise

        with self._cond:
            self._spawning = max(0, self._spawning - 1)
            if self._closed:
                sh.close()
                self._cond.notify_all()
                raise RuntimeError("ShellPool is closed")
            self._active.add(sh)
        return sh

    def release(self, sh: PersistentShell, *, healthy: bool | None = None) -> None:
        keep = False
        with self._cond:
            self._active.discard(sh)
            is_ok = (sh.healthy if healthy is None else (healthy and sh.healthy))
            if not self._closed and is_ok and len(self._idle) < self._size:
                self._idle.append(sh)
                keep = True
            self._cond.notify()
        if not keep:
            sh.close()
            self._maybe_replenish_async()

    def run(
        self,
        script: str,
        *,
        cwd: Path,
        timeout_s: int,
    ) -> tuple[int | None, bytes, bytes, bool, bool]:
        sh = self.acquire(timeout_s=timeout_s)
        ok = False
        try:
            res = sh.run(script, cwd=cwd, timeout_s=timeout_s, isolate_env=self._isolate_env)
            ok = sh.healthy and not res[3]
            return res
        finally:
            self.release(sh, healthy=ok)

    def run_steps(
        self,
        commands: list[str],
        *,
        cwd: Path,
        timeout_s: int,
        stop_on_error: bool = True,
    ) -> dict[str, Any]:
        sh = self.acquire(timeout_s=timeout_s)
        ok = False
        try:
            res = sh.run_steps(
                commands,
                cwd=cwd,
                timeout_s=timeout_s,
                stop_on_error=stop_on_error,
                isolate_env=self._isolate_env,
            )
            ok = sh.healthy and not res["timed_out"]
            return res
        finally:
            self.release(sh, healthy=ok)

    # ---------- Named Persistent Shell Sessions ----------

    @staticmethod
    def validate_session_name(name: str) -> str:
        clean = (name or "").strip()
        if not _SESSION_NAME_RE.fullmatch(clean):
            raise ValueError("session must match ^[A-Za-z0-9._-]{1,48}$")
        return clean

    @staticmethod
    def _scope_session_key(owner_id: str | None, session_name: str) -> str:
        oid = (owner_id or "").strip()
        return f"{oid}::{session_name}" if oid else session_name

    def get_session_cwd(self, session_name: str, *, owner_id: str | None = None) -> str | None:
        """Return the live tracked working directory of an active named persistent shell session."""
        try:
            sname = self.validate_session_name(session_name)
        except ValueError:
            return None
        skey = self._scope_session_key(owner_id, sname)
        with self._sessions_lock:
            sh = self._named_sessions.get(skey)
            if sh is None or not sh.healthy:
                return None
            return sh.current_cwd or None

    def list_sessions(self, *, owner_id: str | None = None) -> list[str]:
        oid = (owner_id or "").strip()
        prefix = f"{oid}::" if oid else ""
        with self._sessions_lock:
            out: list[str] = []
            for key, sh in self._named_sessions.items():
                if not sh.healthy:
                    continue
                if prefix:
                    if key.startswith(prefix):
                        out.append(key[len(prefix) :])
                elif "::" not in key:
                    out.append(key)
            return out

    def clear_owner_sessions(self, owner_id: str) -> int:
        """Close and remove all named persistent shells owned by an MCP session."""
        oid = (owner_id or "").strip()
        if not oid:
            return 0
        prefix = f"{oid}::"
        to_close: list[PersistentShell] = []
        with self._sessions_lock:
            for key in [k for k in self._named_sessions if k.startswith(prefix)]:
                sh = self._named_sessions.pop(key, None)
                if sh is not None:
                    to_close.append(sh)
            for key in [k for k in self._named_locks if k.startswith(prefix)]:
                lk = self._named_locks.get(key)
                if lk is not None and not lk.locked():
                    self._named_locks.pop(key, None)
        for sh in to_close:
            with contextlib.suppress(Exception):
                sh.close()
        return len(to_close)

    def run_session_steps(
        self,
        session_name: str,
        commands: list[str],
        *,
        cwd: Path | None,
        initial_cwd: Path | None = None,
        timeout_s: int,
        stop_on_error: bool = True,
        reset: bool = False,
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute command(s) inside a named persistent shell session (keeps cwd, env vars, and venvs)."""
        sname = self.validate_session_name(session_name)
        skey = self._scope_session_key(owner_id, sname)
        with self._sessions_lock:
            if self._closed:
                raise RuntimeError("ShellPool is closed")
            slock = self._named_locks.get(skey)
            if slock is None:
                slock = threading.Lock()
                self._named_locks[skey] = slock

        with slock:
            restarted = False
            evicted: PersistentShell | None = None
            old_sh: PersistentShell | None = None
            sh: PersistentShell | None = None
            reserved_spawn = False

            with self._sessions_lock:
                if self._closed:
                    raise RuntimeError("ShellPool is closed")
                existing = self._named_sessions.get(skey)
                if existing is not None and (reset or not existing.healthy):
                    old_sh = self._named_sessions.pop(skey, None)
                    existing = None
                    restarted = True

                if existing is not None:
                    # Mark in_use INSIDE _sessions_lock so reaper/LRU eviction can never close it mid-flight
                    existing.in_use = True
                    sh = existing
                else:
                    if len(self._named_sessions) + self._named_spawning >= self._max_named_sessions:
                        idle_candidates = [
                            (k, s) for k, s in self._named_sessions.items() if not s.in_use
                        ]
                        if not idle_candidates:
                            raise RuntimeError(
                                f"All {self._max_named_sessions} named shell sessions are busy; retry shortly."
                            )
                        victim_key, evicted = min(idle_candidates, key=lambda kv: kv[1].last_used)
                        self._named_sessions.pop(victim_key, None)
                    self._named_spawning += 1
                    reserved_spawn = True

            if old_sh is not None:
                with contextlib.suppress(Exception):
                    old_sh.close()
            if evicted is not None:
                with contextlib.suppress(Exception):
                    evicted.close()

            if sh is None:
                try:
                    new_sh = self._spawn(persistent_state=True, tag=f"sess_{sname[:12]}")
                except Exception:
                    if reserved_spawn:
                        with self._sessions_lock:
                            self._named_spawning = max(0, self._named_spawning - 1)
                    raise
                restarted = True
                effective_cwd = cwd or initial_cwd
                with self._sessions_lock:
                    if reserved_spawn:
                        self._named_spawning = max(0, self._named_spawning - 1)
                    if self._closed:
                        new_sh.close()
                        raise RuntimeError("ShellPool is closed")
                    new_sh.in_use = True
                    self._named_sessions[skey] = new_sh
                    sh = new_sh
            else:
                # Only force cd on existing persistent session if caller passed an explicit cwd!
                effective_cwd = cwd

            try:
                res = sh.run_steps(
                    commands,
                    cwd=effective_cwd,
                    timeout_s=timeout_s,
                    stop_on_error=stop_on_error,
                    isolate_env=False,
                    persist_state=True,
                )
            finally:
                should_close = False
                with self._sessions_lock:
                    sh.in_use = False
                    if not sh.healthy:
                        if self._named_sessions.get(skey) is sh:
                            self._named_sessions.pop(skey, None)
                        should_close = True
                if should_close:
                    with contextlib.suppress(Exception):
                        sh.close()

            res["session"] = sname
            res["session_restarted"] = restarted
            res["shell_sessions"] = self.list_sessions(owner_id=owner_id)
            return res

    def reset(self) -> int:
        """Kill all running/idle pooled workers and named sessions while keeping pool reusable."""
        with self._cond:
            shells = list(self._idle) + list(self._active)
            self._idle.clear()
            self._active.clear()
            self._cond.notify_all()
        with self._sessions_lock:
            named = list(self._named_sessions.values())
            self._named_sessions.clear()
        all_shells = [*shells, *named]
        for sh in all_shells:
            with contextlib.suppress(Exception):
                sh.close()
        return len(all_shells)

    def close(self) -> None:
        self._reaper_stop.set()
        with self._cond:
            self._closed = True
            shells = list(self._idle) + list(self._active)
            self._idle.clear()
            self._active.clear()
            self._cond.notify_all()
        with self._sessions_lock:
            named = list(self._named_sessions.values())
            self._named_sessions.clear()
        for sh in [*shells, *named]:
            with contextlib.suppress(Exception):
                sh.close()
        with contextlib.suppress(OSError):
            if self._root_dir.exists() and not any(self._root_dir.iterdir()):
                self._root_dir.rmdir()
