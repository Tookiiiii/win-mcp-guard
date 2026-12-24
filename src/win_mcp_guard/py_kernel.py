from __future__ import annotations

import contextlib
import json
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
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    if isinstance(msg, dict):
                        self._resp_q.put(msg)
                except json.JSONDecodeError:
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
        out_file = self._work_dir / f"out_{req_id}.txt"
        err_file = self._work_dir / f"err_{req_id}.txt"
        payload = {
            "id": req_id,
            "cwd": str(cwd),
            "code": code,
            "out": str(out_file),
            "err": str(err_file),
        }
        wire = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

        try:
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
        finally:
            for p in (out_file, err_file):
                with contextlib.suppress(OSError):
                    p.unlink(missing_ok=True)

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
        with self._lock:
            for name, k in list(self._kernels.items()):
                if (not k.in_use) and ((not k.alive) or (now - k.last_used >= self._idle_timeout_s)):
                    stale.append(self._kernels.pop(name))
            if stale:
                self._cond.notify_all()
        for k in stale:
            with contextlib.suppress(Exception):
                k.close()
        return len(stale)

    def _get_or_spawn(
        self,
        session_name: str,
        *,
        python_executable: str,
        reset: bool,
    ) -> tuple[PersistentPyKernel, bool]:
        to_close: list[PersistentPyKernel] = []
        restarted = False

        with self._cond:
            if self._closed:
                raise RuntimeError("PyKernelManager is closed")
            self._ensure_reaper_locked()

            while True:
                if self._closed:
                    raise RuntimeError("PyKernelManager is closed")

                existing = self._kernels.get(session_name)
                if existing is not None:
                    need_new = (
                        reset
                        or (not existing.alive)
                        or (os.path.normcase(existing.python_executable) != os.path.normcase(python_executable))
                    )
                    if not need_new:
                        if existing.in_use:
                            self._cond.wait()
                            continue
                        existing.in_use = True
                        return existing, False
                    if existing.in_use:
                        # Never tear down a kernel while another call is executing
                        # in it; wait for that call to release it first.
                        self._cond.wait()
                        continue
                    self._kernels.pop(session_name, None)
                    to_close.append(existing)
                    restarted = True

                # Enforce max_sessions before creating a process.  If every
                # existing kernel is executing, wait for the next completion.
                if len(self._kernels) >= self._max_sessions:
                    idle_candidates = [k for k in self._kernels.values() if not k.in_use]
                    if not idle_candidates:
                        self._cond.wait()
                        continue
                    oldest = min(idle_candidates, key=lambda k: k.last_used)
                    self._kernels.pop(oldest.session_name, None)
                    to_close.append(oldest)
                    continue

                break

            # Holding the manager lock through spawn makes capacity a hard cap:
            # no other caller can race past the length check above.
            for old in to_close:
                with contextlib.suppress(Exception):
                    old.close()
            self._root_dir.mkdir(parents=True, exist_ok=True)
            k_dir = self._root_dir / f"k_{session_name}_{secrets.token_hex(4)}"
            new_kernel = PersistentPyKernel(
                session_name,
                k_dir,
                python_executable=python_executable,
                env=self._env_factory(),
            )
            new_kernel.in_use = True
            self._kernels[session_name] = new_kernel
            return new_kernel, restarted

    def _release_kernel(self, kernel: PersistentPyKernel, session_name: str) -> bool:
        removed = False
        with self._cond:
            kernel.in_use = False
            if (not kernel.alive) and self._kernels.get(session_name) is kernel:
                self._kernels.pop(session_name, None)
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
    ) -> dict[str, Any]:
        if not SESSION_NAME_RE.fullmatch(session_name):
            raise ValueError("session must match ^[A-Za-z0-9._-]{1,32}$")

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
            )
            restarted = restarted or did_restart
            if not cand.alive:
                if self._release_kernel(cand, session_name):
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
                if self._release_kernel(cand, session_name):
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

    def list_sessions(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            return [
                {
                    "session": name,
                    "idle_s": round(max(0.0, now - k.last_used), 1),
                    "alive": k.alive,
                    "in_use": k.in_use,
                }
                for name, k in sorted(self._kernels.items())
                if k.alive
            ]

    def reset_all(self) -> int:
        with self._lock:
            items = list(self._kernels.values())
            self._kernels.clear()
            self._cond.notify_all()
        for k in items:
            with contextlib.suppress(Exception):
                k.close()
        return len(items)

    def close(self) -> None:
        self._reaper_stop.set()
        with self._lock:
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
