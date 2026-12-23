from __future__ import annotations

import codecs
import contextlib
import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

_MAX_CAPTURE_BYTES = 2 * 1024 * 1024  # 2 MB cap per stream
_SENTINEL_PREFIX = "__WMG_DONE__"


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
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

            PROCESS_TERMINATE = 0x0001
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
            if handle:
                try:
                    ctypes.windll.kernel32.TerminateProcess(handle, 1)
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass
    else:
        with contextlib.suppress(OSError):
            os.kill(pid, 9)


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
            with contextlib.suppress(OSError):
                os.kill(pid, 9)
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
    $__stopOnErr = [bool]$__req.stop_on_error
    $__metaPath = [string]$__req.meta
    $__steps = @($__req.steps)

    $__envSnap = $null
    if ($__isolateEnv) {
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

        # Run entire request (single command or multi-step batch) inside one isolated child scriptblock:
        # - Single command uses `& $file` so `exit N` exits only the script file and still writes out/err/meta;
        # - Multi-step batch uses `. $file` inside one child scriptblock so batch steps share variables & cwd,
        #   while all local variables are automatically discarded when the batch completes.
        $__isSingle = ($__steps.Count -eq 1)
        $global:LASTEXITCODE = 0
        $__overallCode = & {
            param($__innerSteps, $__innerStopOnErr, $__innerMetaPath, $__innerUtf8, $__innerIsSingle)
            $__lastCode = 0
            foreach ($__step in $__innerSteps) {
                $__sw = [Diagnostics.Stopwatch]::StartNew()
                $global:LASTEXITCODE = 0
                $Error.Clear()
                $__outLines = New-Object System.Collections.Generic.List[string]
                $__errLines = New-Object System.Collections.Generic.List[string]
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
                                $__errLines.Add($__it.ToString())
                                if ($__it.FullyQualifiedErrorId -notlike 'NativeCommandError*') {
                                    $__hasPsErr = $true
                                }
                            } elseif ($__it -is [System.Management.Automation.WarningRecord]) {
                                $__errLines.Add("WARNING: " + $__it.Message)
                            } elseif ($__it -is [System.Management.Automation.InformationRecord]) {
                                if ($null -ne $__it.MessageData) {
                                    $__outLines.Add($__it.MessageData.ToString())
                                }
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
                    }
                    $__jsonLine = ($__entry | ConvertTo-Json -Compress -Depth 3) + "`n"
                    [System.IO.File]::AppendAllText($__innerMetaPath, $__jsonLine, $__innerUtf8)
                }

                if ((-not $__ok) -and $__innerStopOnErr) {
                    break
                }
            }
            return $__lastCode
        } $__steps $__stopOnErr $__metaPath $__utf8 $__isSingle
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
while IFS= read -r req_file; do
    if [ -z "$req_file" ]; then
        continue
    fi
    if [ "$req_file" = "__WMG_EXIT__" ]; then
        break
    fi
    if [ ! -f "$req_file" ]; then
        continue
    fi
    # Execute request script inside a subshell so variables/cwd/env/exit are isolated across requests
    # while staying shared across steps within the same batch request.
    (
        source "$req_file"
    )
    overall_rc=$?
    req_id=$(head -n 1 "$req_file" | sed 's/^# WMG_ID=//')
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
    ):
        self._work_dir = work_dir
        self._work_dir.mkdir(parents=True, exist_ok=True)
        self._max_commands = max(1, int(max_commands))
        self._commands_run = 0
        self._healthy = True
        self._closed = False
        self._lock = threading.Lock()
        self._line_q: queue.Queue[str | None] = queue.Queue()
        self._stray_stderr: list[bytes] = []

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
        if self._commands_run >= self._max_commands:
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
        req_id: str,
        cwd: Path,
        steps: list[dict[str, Any]],
        meta_path: Path,
        stop_on_error: bool,
    ) -> Path:
        req_script = self._work_dir / f"req_{req_id}.sh"

        def _shq(val: str) -> str:
            return "'" + val.replace("'", "'\"'\"'") + "'"

        lines = [
            f"# WMG_ID={req_id}",
            f"cd {_shq(str(cwd))} || exit 1",
            "__wmg_last_rc=0",
        ]
        for st in steps:
            idx = int(st["index"])
            sf = _shq(str(st["file"]))
            of = _shq(str(st["out"]))
            ef = _shq(str(st["err"]))
            mf = _shq(str(meta_path))
            lines.extend([
                f"__wmg_t0=$(date +%s%3N 2>/dev/null || echo 0)",
                f"source {sf} >{of} 2>{ef}",
                "__wmg_rc=$?",
                f"__wmg_t1=$(date +%s%3N 2>/dev/null || echo 0)",
                "__wmg_ms=0",
                'if [ "$__wmg_t1" -ge "$__wmg_t0" ] 2>/dev/null; then __wmg_ms=$((__wmg_t1 - __wmg_t0)); fi',
                '__wmg_ok=false; if [ "$__wmg_rc" -eq 0 ]; then __wmg_ok=true; fi',
                f'printf \'{{"index":%d,"ok":%s,"exit_code":%d,"elapsed_ms":%d}}\\n\' {idx} "$__wmg_ok" "$__wmg_rc" "$__wmg_ms" >> {mf}',
                "__wmg_last_rc=$__wmg_rc",
            ])
            if stop_on_error:
                lines.append('if [ "$__wmg_rc" -ne 0 ]; then exit "$__wmg_rc"; fi')
        lines.append('exit "$__wmg_last_rc"')
        req_script.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
        return req_script

    def run_steps(
        self,
        commands: list[str],
        *,
        cwd: Path,
        timeout_s: int,
        stop_on_error: bool = True,
        isolate_env: bool = True,
    ) -> dict[str, Any]:
        """Execute 1 or more commands in one request inside this persistent shell."""
        with self._lock:
            if not self.healthy or self._proc.stdin is None:
                raise RuntimeError("PersistentShell is not healthy")

            self._flush_stale_lines()
            self._stray_stderr.clear()
            req_id = secrets.token_hex(8)
            meta_path = self._work_dir / f"meta_{req_id}.jsonl"
            temp_files: list[Path] = [meta_path]
            steps_spec: list[dict[str, Any]] = []

            for idx, cmd in enumerate(commands, 1):
                ext = ".ps1" if self._is_win else ".sh"
                cmd_file = self._work_dir / f"cmd_{req_id}_{idx:02d}{ext}"
                out_file = self._work_dir / f"out_{req_id}_{idx:02d}.txt"
                err_file = self._work_dir / f"err_{req_id}_{idx:02d}.txt"
                if self._is_win:
                    cmd_file.write_bytes(codecs.BOM_UTF8 + cmd.encode("utf-8"))
                else:
                    cmd_file.write_bytes((cmd + "\n").encode("utf-8"))
                temp_files.extend([cmd_file, out_file, err_file])
                steps_spec.append({
                    "index": idx,
                    "command": cmd,
                    "file": str(cmd_file),
                    "out": str(out_file),
                    "err": str(err_file),
                })

            try:
                if self._is_win:
                    payload = {
                        "id": req_id,
                        "cwd": str(cwd),
                        "isolate_env": bool(isolate_env),
                        "stop_on_error": bool(stop_on_error),
                        "meta": str(meta_path),
                        "steps": [
                            {"index": s["index"], "file": s["file"], "out": s["out"], "err": s["err"]}
                            for s in steps_spec
                        ],
                    }
                    wire = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                else:
                    req_script = self._write_bash_request_script(
                        req_id=req_id,
                        cwd=cwd,
                        steps=steps_spec,
                        meta_path=meta_path,
                        stop_on_error=stop_on_error,
                    )
                    temp_files.append(req_script)
                    wire = (str(req_script) + "\n").encode("utf-8")

                try:
                    self._proc.stdin.write(wire)
                    self._proc.stdin.flush()
                except OSError as exc:
                    self._healthy = False
                    raise RuntimeError(f"Failed to write to persistent shell stdin: {exc}") from exc

                overall_code, timed_out, stray_out = self._wait_for_sentinel(req_id, timeout_s=timeout_s)
                if not timed_out and self._healthy:
                    self._commands_run += len(commands)
                    if self._commands_run >= self._max_commands:
                        self._healthy = False

                # Parse per-step metadata written by runner
                meta_by_idx: dict[int, dict[str, Any]] = {}
                if meta_path.exists():
                    for ln in meta_path.read_text(encoding="utf-8", errors="replace").splitlines():
                        ln = ln.strip()
                        if not ln:
                            continue
                        try:
                            item = json.loads(ln)
                            meta_by_idx[int(item["index"])] = item
                        except Exception:
                            continue

                step_results: list[dict[str, Any]] = []
                any_truncated = False
                for st in steps_spec:
                    idx = int(st["index"])
                    if idx not in meta_by_idx:
                        continue
                    m = meta_by_idx[idx]
                    out_b, t_out = _read_tail_bytes(Path(st["out"]))
                    err_b, t_err = _read_tail_bytes(Path(st["err"]))
                    if t_out or t_err:
                        any_truncated = True
                    step_results.append({
                        "index": idx,
                        "command": st["command"],
                        "ok": bool(m.get("ok")),
                        "exit_code": int(m.get("exit_code", 0)),
                        "elapsed_ms": float(m.get("elapsed_ms", 0.0)),
                        "stdout_bytes": out_b,
                        "stderr_bytes": err_b,
                        "truncated": t_out or t_err,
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
                    "steps": step_results,
                }
            finally:
                for p in temp_files:
                    with contextlib.suppress(OSError):
                        p.unlink(missing_ok=True)

    def run(
        self,
        script: str,
        *,
        cwd: Path,
        timeout_s: int,
        isolate_env: bool = True,
    ) -> tuple[int | None, bytes, bytes, bool, bool]:
        """Same 5-tuple signature as tools_builtin._run_captured_process."""
        res = self.run_steps(
            [script],
            cwd=cwd,
            timeout_s=timeout_s,
            stop_on_error=True,
            isolate_env=isolate_env,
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
    """Thread-safe pool of warm PersistentShell workers with lazy startup and auto-replenishment."""

    def __init__(
        self,
        state_dir: Path,
        *,
        env_factory: Any,
        size: int = 2,
        prefer_pwsh: bool = True,
        max_commands_per_shell: int = 200,
        isolate_env: bool = True,
    ):
        self._root_dir = state_dir / "shell_pool"
        self._env_factory = env_factory
        self._size = max(1, min(int(size), 8))
        self._max_total = self._size * 2
        self._prefer_pwsh = bool(prefer_pwsh)
        self._max_commands = max(10, int(max_commands_per_shell))
        self._isolate_env = bool(isolate_env)

        self._lock = threading.Lock()
        self._idle: deque[PersistentShell] = deque()
        self._active: set[PersistentShell] = set()
        self._closed = False
        self._replenishing = 0

    def _spawn(self) -> PersistentShell:
        self._root_dir.mkdir(parents=True, exist_ok=True)
        sh_dir = self._root_dir / f"sh_{secrets.token_hex(4)}"
        return PersistentShell(
            sh_dir,
            env=self._env_factory(),
            prefer_pwsh=self._prefer_pwsh,
            max_commands=self._max_commands,
        )

    def _maybe_replenish_async(self) -> None:
        with self._lock:
            if self._closed:
                return
            current = len(self._idle) + len(self._active) + self._replenishing
            if len(self._idle) >= self._size or current >= self._size:
                return
            self._replenishing += 1

        def _worker() -> None:
            shell: PersistentShell | None = None
            try:
                shell = self._spawn()
                with self._lock:
                    if self._closed or len(self._idle) >= self._size:
                        to_close = shell
                        shell = None
                    else:
                        self._idle.append(shell)
                        to_close = None
                        shell = None
                if to_close is not None:
                    to_close.close()
            except Exception:
                if shell is not None:
                    shell.close()
            finally:
                with self._lock:
                    self._replenishing = max(0, self._replenishing - 1)

        threading.Thread(target=_worker, name="wmg-shell-replenish", daemon=True).start()

    def acquire(self) -> PersistentShell:
        with self._lock:
            if self._closed:
                raise RuntimeError("ShellPool is closed")
            while self._idle:
                sh = self._idle.popleft()
                if sh.healthy:
                    self._active.add(sh)
                    return sh
                # Discard dead/expired idle shell outside lock
                threading.Thread(target=sh.close, daemon=True).start()

        sh = self._spawn()
        with self._lock:
            if self._closed:
                sh.close()
                raise RuntimeError("ShellPool is closed")
            self._active.add(sh)
        return sh

    def release(self, sh: PersistentShell, *, healthy: bool | None = None) -> None:
        keep = False
        with self._lock:
            self._active.discard(sh)
            is_ok = (sh.healthy if healthy is None else (healthy and sh.healthy))
            if not self._closed and is_ok and len(self._idle) < self._size:
                self._idle.append(sh)
                keep = True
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
        sh = self.acquire()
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
        sh = self.acquire()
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

    def reset(self) -> int:
        """Kill all running and idle shell workers (e.g. Kill Switch) while keeping pool reusable."""
        with self._lock:
            shells = list(self._idle) + list(self._active)
            self._idle.clear()
            self._active.clear()
        for sh in shells:
            with contextlib.suppress(Exception):
                sh.close()
        return len(shells)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            shells = list(self._idle) + list(self._active)
            self._idle.clear()
            self._active.clear()
        for sh in shells:
            with contextlib.suppress(Exception):
                sh.close()
        with contextlib.suppress(OSError):
            if self._root_dir.exists() and not any(self._root_dir.iterdir()):
                self._root_dir.rmdir()
