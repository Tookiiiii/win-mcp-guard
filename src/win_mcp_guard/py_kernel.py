from __future__ import annotations

import contextlib
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .json_fast import dumps_bytes as _dumps_json_bytes, loads as _loads_json
from .shell_pool import _MAX_CAPTURE_BYTES, _hidden_subprocess_kwargs, _kill_pid_tree, _read_tail_bytes

SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")

_WORKER_SCRIPT = r'''# WinMCP Guard Persistent Python Kernel Worker (FD-isolated JSON-line protocol)
import ast
import io
import json
import os
import sys
import traceback


def _main() -> None:
    # Detach private protocol channels from OS fd 0/1 BEFORE any user code runs.
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    proto_in = os.fdopen(proto_in_fd, "r", encoding="utf-8", errors="replace")
    proto_out = os.fdopen(proto_out_fd, "w", encoding="utf-8", buffering=1)

    devnull_r = os.open(os.devnull, os.O_RDONLY)
    devnull_w = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull_r, 0)
    os.dup2(devnull_w, 1)
    os.dup2(devnull_w, 2)
    null_in = open(os.devnull, "r", encoding="utf-8")
    null_out = open(os.devnull, "w", encoding="utf-8")
    sys.stdin = null_in
    sys.stdout = null_out
    sys.stderr = null_out

    ns: dict = {"__name__": "__wmg__", "__builtins__": __builtins__}

    for raw_line in proto_in:
        line = raw_line.strip()
        if not line:
            continue
        if line == "__WMG_EXIT__":
            break
        try:
            req = json.loads(line)
        except Exception:
            continue

        req_id = str(req.get("id") or "")
        cwd = str(req.get("cwd") or "")
        code = str(req.get("code") or "")
        out_path = str(req.get("out") or "")
        err_path = str(req.get("err") or "")

        ok = True
        exit_code = 0

        out_fh = open(out_path, "wb")
        err_fh = open(err_path, "wb")
        cell_out = None
        cell_err = None
        try:
            os.dup2(out_fh.fileno(), 1)
            os.dup2(err_fh.fileno(), 2)
            cell_out = io.TextIOWrapper(
                io.FileIO(1, "w", closefd=False),
                encoding="utf-8",
                errors="replace",
                line_buffering=False,
            )
            cell_err = io.TextIOWrapper(
                io.FileIO(2, "w", closefd=False),
                encoding="utf-8",
                errors="replace",
                line_buffering=False,
            )
            sys.stdout = cell_out
            sys.stderr = cell_err

            if cwd:
                os.chdir(cwd)

            tree = ast.parse(code, "<wmg-cell>", "exec")
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                last_expr = tree.body.pop()
                if tree.body:
                    exec(compile(tree, "<wmg-cell>", "exec"), ns)
                expr_code = compile(ast.Expression(last_expr.value), "<wmg-cell>", "eval")
                val = eval(expr_code, ns)
                if val is not None:
                    ns["_"] = val
                    print(repr(val))
            else:
                exec(compile(tree, "<wmg-cell>", "exec"), ns)
        except SystemExit as exc:
            c = exc.code
            if c in (0, None):
                ok = True
                exit_code = 0
            elif isinstance(c, int):
                ok = False
                exit_code = c
            else:
                ok = False
                exit_code = 1
                sys.stderr.write(f"{c}\n")
        except BaseException:
            ok = False
            exit_code = 1
            traceback.print_exc(file=sys.stderr)
        finally:
            try:
                if cell_out is not None:
                    cell_out.flush()
            except Exception:
                pass
            try:
                if cell_err is not None:
                    cell_err.flush()
            except Exception:
                pass
            sys.stdout = null_out
            sys.stderr = null_out
            try:
                os.dup2(devnull_w, 1)
                os.dup2(devnull_w, 2)
            except Exception:
                pass
            try:
                if cell_out is not None:
                    cell_out.close()
            except Exception:
                pass
            try:
                if cell_err is not None:
                    cell_err.close()
            except Exception:
                pass
            try:
                out_fh.close()
            except Exception:
                pass
            try:
                err_fh.close()
            except Exception:
                pass

        proto_out.write(
            json.dumps({"id": req_id, "ok": ok, "exit_code": exit_code}, separators=(",", ":")) + "\n"
        )
        proto_out.flush()

    try:
        proto_in.close()
        proto_out.close()
        null_in.close()
        null_out.close()
        os.close(devnull_r)
        os.close(devnull_w)
    except Exception:
        pass


if __name__ == "__main__":
    _main()
'''


class PersistentPyKernel:
    """One persistent Python worker process keeping variables/imports warm across calls."""

    def __init__(
        self,
        session_name: str,
        work_dir: Path,
        *,
        python_executable: str,
        env: dict[str, str],
    ):
        self.session_name = session_name
        self.python_executable = python_executable
        self._work_dir = work_dir
        self._work_dir.mkdir(parents=True, exist_ok=True)
        self._worker_path = self._work_dir / "worker.py"
        self._worker_path.write_text(_WORKER_SCRIPT, encoding="utf-8")
        self._out_slot = self._work_dir / "slot_out.txt"
        self._err_slot = self._work_dir / "slot_err.txt"

        self.lock = threading.Lock()
        self.in_use = False
        self.created_at = time.monotonic()
        self.last_used = self.created_at
        self._closed = False
        self._healthy = True
        self._resp_q: queue.Queue[dict[str, Any] | None] = queue.Queue()

        self._proc = subprocess.Popen(
            [python_executable, "-X", "utf8", "-u", str(self._worker_path)],
            cwd=str(self._work_dir),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **_hidden_subprocess_kwargs(),
        )
        self._t_reader = threading.Thread(target=self._read_loop, name=f"wmg-pyk-{session_name}", daemon=True)
        self._t_reader.start()

    @property
    def pid(self) -> int:
        return int(self._proc.pid)

    @property
    def alive(self) -> bool:
        return self._healthy and (not self._closed) and (self._proc.poll() is None)

    def _read_loop(self) -> None:
        pipe = self._proc.stdout
        if pipe is None:
            self._resp_q.put(None)
            return
        try:
            for raw in iter(pipe.readline, b""):
                raw_s = raw.strip()
                if not raw_s:
                    continue
                try:
                    msg = _loads_json(raw_s)
                    if isinstance(msg, dict):
                        self._resp_q.put(msg)
                except ValueError:
                    continue
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                pipe.close()
            self._resp_q.put(None)

    def execute(
        self,
        code: str,
        *,
        cwd: Path,
        timeout_s: int,
    ) -> tuple[int | None, bytes, bytes, bool, bool]:
        """Run one cell and return (exit_code, stdout_bytes, stderr_bytes, timed_out, truncated)."""
        if not self.alive or self._proc.stdin is None:
            raise RuntimeError("Python kernel is not alive")

        # Drain any stale messages
        while True:
            try:
                stale = self._resp_q.get_nowait()
                if stale is None:
                    self._resp_q.put(None)
                    self._healthy = False
                    raise RuntimeError("Python kernel exited unexpectedly")
            except queue.Empty:
                break

        req_id = secrets.token_hex(8)
        out_file = self._out_slot
        err_file = self._err_slot
        # Truncate reusable slot files before execution so crashes never leak prior output
        out_file.write_bytes(b"")
        err_file.write_bytes(b"")
        payload = {
            "id": req_id,
            "cwd": str(cwd),
            "code": code,
            "out": str(out_file),
            "err": str(err_file),
        }
        wire = _dumps_json_bytes(payload) + b"\n"

        try:
            self._proc.stdin.write(wire)
            self._proc.stdin.flush()
        except OSError as exc:
            self._healthy = False
            raise RuntimeError(f"Failed to send code to Python kernel: {exc}") from exc

        deadline = time.monotonic() + max(0.2, float(timeout_s))
        resp: dict[str, Any] | None = None
        timed_out = False

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                self._healthy = False
                _kill_pid_tree(self._proc.pid, self._proc)
                with contextlib.suppress(Exception):
                    self._proc.wait(timeout=2)
                break
            try:
                msg = self._resp_q.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if msg is None:
                self._healthy = False
                with contextlib.suppress(Exception):
                    self._proc.wait(timeout=2)
                break
            if msg.get("id") == req_id:
                resp = msg
                break

        out_b, t_out = _read_tail_bytes(out_file, _MAX_CAPTURE_BYTES)
        err_b, t_err = _read_tail_bytes(err_file, _MAX_CAPTURE_BYTES)
        truncated = t_out or t_err
        self.last_used = time.monotonic()

        if timed_out:
            return None, out_b, err_b, True, truncated
        if resp is None:
            rc = self._proc.returncode
            return (rc if rc is not None else 1), out_b, err_b, False, truncated
        return int(resp.get("exit_code", 0)), out_b, err_b, False, truncated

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


class PyKernelManager:
    """Manages named persistent Python kernel sessions with idle timeout reaping."""

    def __init__(
        self,
        state_dir: Path,
        *,
        env_factory: Any,
        max_sessions: int = 6,
        idle_timeout_s: int = 900,
        reap_interval_s: float = 30.0,
    ):
        self._root_dir = state_dir / "py_kernel"
        self._env_factory = env_factory
        self._max_sessions = max(1, min(int(max_sessions), 32))
        self._idle_timeout_s = max(0.0, float(idle_timeout_s))
        self._reap_interval_s = max(0.1, float(reap_interval_s))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._kernels: dict[str, PersistentPyKernel] = {}
        self._spawning = 0
        self._spawning_keys: set[str] = set()
        self._closed = False
        self._reaper_stop = threading.Event()
        self._reaper: threading.Thread | None = None

    def _ensure_reaper_locked(self) -> None:
        if self._reaper is not None or self._idle_timeout_s <= 0 or self._closed:
            return
        self._reaper = threading.Thread(target=self._reaper_loop, name="wmg-pyk-reaper", daemon=True)
        self._reaper.start()

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(timeout=self._reap_interval_s):
            self.reap_idle()

    def reap_idle(self) -> int:
        if self._idle_timeout_s <= 0:
            return 0
        now = time.monotonic()
        stale: list[PersistentPyKernel] = []
        with self._cond:
            for name, k in list(self._kernels.items()):
                if (not k.in_use) and ((not k.alive) or (now - k.last_used >= self._idle_timeout_s)):
                    stale.append(self._kernels.pop(name))
            if stale:
                self._cond.notify_all()
        for k in stale:
            with contextlib.suppress(Exception):
                k.close()
        return len(stale)

    @staticmethod
    def _scope_key(owner_id: str | None, session_name: str) -> str:
        oid = (owner_id or "").strip()
        return f"{oid}::{session_name}" if oid else session_name

    def clear_owner_sessions(self, owner_id: str) -> int:
        """Close and remove all Python kernels owned by an MCP session."""
        oid = (owner_id or "").strip()
        if not oid:
            return 0
        prefix = f"{oid}::"
        to_close: list[PersistentPyKernel] = []
        with self._cond:
            for key in [k for k in self._kernels if k.startswith(prefix)]:
                kern = self._kernels.pop(key, None)
                if kern is not None:
                    to_close.append(kern)
            if to_close:
                self._cond.notify_all()
        for kern in to_close:
            with contextlib.suppress(Exception):
                kern.close()
        return len(to_close)

    def _get_or_spawn(
        self,
        session_name: str,
        *,
        python_executable: str,
        reset: bool,
        owner_id: str | None = None,
        wait_timeout_s: float = 30.0,
    ) -> tuple[PersistentPyKernel, bool]:
        skey = self._scope_key(owner_id, session_name)
        to_close: list[PersistentPyKernel] = []
        restarted = False
        deadline = time.monotonic() + max(5.0, float(wait_timeout_s))

        with self._cond:
            if self._closed:
                raise RuntimeError("PyKernelManager is closed")
            self._ensure_reaper_locked()

            while True:
                if self._closed:
                    raise RuntimeError("PyKernelManager is closed")

                if skey in self._spawning_keys:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError(f"Timed out waiting for Python kernel session '{session_name}' to start")
                    self._cond.wait(timeout=min(remaining, 0.5))
                    continue

                existing = self._kernels.get(skey)
                if existing is not None:
                    need_new = (
                        reset
                        or (not existing.alive)
                        or (os.path.normcase(existing.python_executable) != os.path.normcase(python_executable))
                    )
                    if existing.in_use:
                        # Serialize concurrent reuse and busy reset so active code is never interrupted
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise RuntimeError(f"Python kernel session '{session_name}' is busy; timed out waiting")
                        self._cond.wait(timeout=min(remaining, 0.5))
                        continue
                    if not need_new:
                        existing.in_use = True
                        return existing, False
                    self._kernels.pop(skey, None)
                    to_close.append(existing)
                    restarted = True

                # Enforce max_sessions as a hard cap (including concurrent in-flight spawns)
                if len(self._kernels) + self._spawning >= self._max_sessions:
                    idle_candidates = [(k_key, k) for k_key, k in self._kernels.items() if not k.in_use]
                    if not idle_candidates:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise RuntimeError(
                                f"All {self._max_sessions} Python kernel sessions are busy; retry shortly."
                            )
                        self._cond.wait(timeout=min(remaining, 0.5))
                        continue
                    oldest_key, oldest = min(idle_candidates, key=lambda kv: kv[1].last_used)
                    self._kernels.pop(oldest_key, None)
                    to_close.append(oldest)
                    continue

                self._spawning += 1
                self._spawning_keys.add(skey)
                break

        for old in to_close:
            with contextlib.suppress(Exception):
                old.close()

        try:
            self._root_dir.mkdir(parents=True, exist_ok=True)
            k_dir = self._root_dir / f"k_{session_name}_{secrets.token_hex(4)}"
            new_kernel = PersistentPyKernel(
                session_name,
                k_dir,
                python_executable=python_executable,
                env=self._env_factory(),
            )
        except Exception:
            with self._cond:
                self._spawning_keys.discard(skey)
                self._spawning = max(0, self._spawning - 1)
                self._cond.notify_all()
            raise

        should_close_new = False
        with self._cond:
            self._spawning_keys.discard(skey)
            self._spawning = max(0, self._spawning - 1)
            if self._closed:
                should_close_new = True
                self._cond.notify_all()
            else:
                new_kernel.in_use = True
                self._kernels[skey] = new_kernel
                self._cond.notify_all()
        if should_close_new:
            new_kernel.close()
            raise RuntimeError("PyKernelManager is closed")
        return new_kernel, restarted

    def _release_kernel(self, kernel: PersistentPyKernel, skey: str) -> bool:
        removed = False
        with self._cond:
            kernel.in_use = False
            if (not kernel.alive) and self._kernels.get(skey) is kernel:
                self._kernels.pop(skey, None)
                removed = True
            self._cond.notify_all()
        if removed:
            with contextlib.suppress(Exception):
                kernel.close()
        return removed

    def run(
        self,
        session_name: str,
        code: str,
        *,
        cwd: Path,
        python_executable: str,
        timeout_s: int,
        reset: bool = False,
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        if not SESSION_NAME_RE.fullmatch(session_name):
            raise ValueError("session must match ^[A-Za-z0-9._-]{1,32}$")
        skey = self._scope_key(owner_id, session_name)

        restarted = False
        kernel: PersistentPyKernel | None = None
        exit_code: int | None = None
        out_b = b""
        err_b = b""
        timed_out = False
        truncated = False

        for attempt in range(2):
            cand, did_restart = self._get_or_spawn(
                session_name,
                python_executable=python_executable,
                reset=(reset if attempt == 0 else True),
                owner_id=owner_id,
                wait_timeout_s=max(30.0, float(timeout_s)),
            )
            restarted = restarted or did_restart
            if not cand.alive:
                if self._release_kernel(cand, skey):
                    restarted = True
                continue
            kernel = cand
            try:
                with cand.lock:
                    exit_code, out_b, err_b, timed_out, truncated = cand.execute(
                        code,
                        cwd=cwd,
                        timeout_s=timeout_s,
                    )
            finally:
                if self._release_kernel(cand, skey):
                    restarted = True
            break

        if kernel is None:
            raise RuntimeError(f"Failed to acquire live Python kernel for session '{session_name}'")

        return {
            "exit_code": exit_code,
            "stdout_bytes": out_b,
            "stderr_bytes": err_b,
            "timed_out": timed_out,
            "truncated": truncated,
            "kernel_restarted": restarted,
            "session": session_name,
        }

    def list_sessions(self, *, owner_id: str | None = None) -> list[dict[str, Any]]:
        now = time.monotonic()
        oid = (owner_id or "").strip()
        prefix = f"{oid}::" if oid else ""
        with self._lock:
            out: list[dict[str, Any]] = []
            for key, k in sorted(self._kernels.items()):
                if not k.alive:
                    continue
                if prefix:
                    if not key.startswith(prefix):
                        continue
                    visible = key[len(prefix) :]
                else:
                    if "::" in key:
                        continue
                    visible = key
                out.append({
                    "session": visible,
                    "idle_s": round(max(0.0, now - k.last_used), 1),
                    "alive": k.alive,
                    "in_use": k.in_use,
                })
            return out

    def reset_all(self) -> int:
        with self._cond:
            items = list(self._kernels.values())
            self._kernels.clear()
            self._cond.notify_all()
        for k in items:
            with contextlib.suppress(Exception):
                k.close()
        return len(items)

    def close(self) -> None:
        self._reaper_stop.set()
        with self._cond:
            self._closed = True
            items = list(self._kernels.values())
            self._kernels.clear()
            self._cond.notify_all()
        for k in items:
            with contextlib.suppress(Exception):
                k.close()
        with contextlib.suppress(OSError):
            if self._root_dir.exists() and not any(self._root_dir.iterdir()):
                self._root_dir.rmdir()
