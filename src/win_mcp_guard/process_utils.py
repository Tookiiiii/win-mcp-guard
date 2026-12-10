from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import AgentConfig
from .path_utils import is_reparse_point, is_under

_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_LOGGER = logging.getLogger(__name__)


class PowerShellNotFound(RuntimeError):
    pass


class BackgroundLimit(RuntimeError):
    pass


def minimal_env() -> dict[str, str]:
    keep = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "OS",
        "LANG",
        "LC_ALL",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("NO_COLOR", "1")
    return env


def resolve_powershell(allow_windows_5_1: bool) -> tuple[str, str]:
    pwsh = shutil.which("pwsh") or shutil.which("pwsh.exe")
    if pwsh:
        return pwsh, "pwsh"
    if not allow_windows_5_1:
        raise PowerShellNotFound(
            "PowerShell 7 (pwsh) was not found. Install PowerShell 7, or set "
            "agent.allow_windows_powershell_5_1=true to explicitly allow the Windows PowerShell 5.1 fallback."
        )
    legacy = shutil.which("powershell.exe") or shutil.which("powershell")
    if legacy:
        return legacy, "windows_powershell_5_1"
    raise PowerShellNotFound("PowerShell 5.1 was not found either; install PowerShell 7.")


def powershell_args(executable: str, command: str) -> list[str]:
    return [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]


def _creation_flags() -> int:
    if os.name == "nt":
        return _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    return 0


def kill_pid_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                creationflags=_CREATE_NO_WINDOW,
                check=False,
            )
            return
        except Exception:
            pass
    try:
        os.kill(pid, 9)
    except OSError:
        pass


class LogBuffer:
    def __init__(self, max_bytes: int):
        self.max_bytes = max(1024, max_bytes)
        self._lock = threading.RLock()
        self._head = bytearray()
        self._tail = bytearray()
        self.total = 0
        self.head_limit = min(262_144, self.max_bytes // 8)

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self.total += len(chunk)
            if len(self._head) < self.head_limit:
                room = self.head_limit - len(self._head)
                self._head.extend(chunk[:room])
                chunk = chunk[room:]
            if chunk:
                self._tail.extend(chunk)
                if len(self._tail) > self.max_bytes - len(self._head):
                    drop = len(self._tail) - (self.max_bytes - len(self._head))
                    del self._tail[:drop]

    @property
    def dropped(self) -> bool:
        with self._lock:
            return self.total > self.max_bytes

    def snapshot(self) -> tuple[str, bool]:
        with self._lock:
            dropped = self.total > len(self._head) + len(self._tail)
            data = bytes(self._head)
            if dropped:
                data += b"\n... [output truncated in memory; full log is on disk] ...\n"
            data += bytes(self._tail)
        return data.decode("utf-8", errors="replace"), dropped


@dataclass
class ProcessRecord:
    task_id: str
    session_id: str
    command: str
    popen: subprocess.Popen[bytes] | None
    started_at: float
    shell: str
    stdout_path: Path
    stderr_path: Path
    status: str = "running"
    exit_code: int | None = None
    stdout: LogBuffer = field(default_factory=lambda: LogBuffer(5_000_000))
    stderr: LogBuffer = field(default_factory=lambda: LogBuffer(5_000_000))
    done: threading.Event = field(default_factory=threading.Event)
    readers_done: threading.Event = field(default_factory=threading.Event)
    readers_left: int = 2
    discard_logs: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)

    def mark_reader_done(self) -> bool:
        with self.lock:
            self.readers_left -= 1
            if self.readers_left:
                return False
            self.readers_done.set()
            return self.discard_logs

    def elapsed_s(self) -> float:
        return max(0.0, time.time() - self.started_at)

    def summary(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "command": self.command,
            "status": self.status,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "elapsed_s": round(self.elapsed_s(), 3),
            "stdout_path": str(self.stdout_path),
            "stderr_path": str(self.stderr_path),
            "shell": self.shell,
            "stderr_dropped": self.stderr.dropped,
        }


class JobManager:
    """Background process registry with per-session foreground slots and bounded logs."""

    def __init__(
        self,
        agent: AgentConfig,
        *,
        spill_dir: Path,
        state_dir: Path,
        is_stopped: Callable[[], bool],
    ):
        self.agent = agent
        self._is_stopped = is_stopped
        self.jobs_dir = spill_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        if is_reparse_point(self.jobs_dir) or not is_under(self.jobs_dir, spill_dir):
            raise PermissionError("jobs directory must not be a junction or symlink")
        self.state_file = state_dir / "jobs.json"
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._save_lock = threading.RLock()
        self._jobs: dict[str, ProcessRecord] = {}
        self._active: dict[str, ProcessRecord] = {}
        self._foreground: dict[str, int] = {}
        self._load_lost()

    def _load_lost(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return
        for item in raw.get("jobs", []):
            if not isinstance(item, dict):
                continue
            task_id = str(item.get("task_id") or "")
            if not task_id:
                continue
            status = item.get("status")
            self._jobs[task_id] = ProcessRecord(
                task_id=task_id,
                session_id=str(item.get("session_id") or ""),
                command=str(item.get("command") or ""),
                popen=None,
                started_at=float(item.get("started_at") or time.time()),
                shell=str(item.get("shell") or ""),
                stdout_path=Path(str(item.get("stdout_path") or self.jobs_dir / f"{task_id}.stdout.log")),
                stderr_path=Path(str(item.get("stderr_path") or self.jobs_dir / f"{task_id}.stderr.log")),
                status=status if status in {"completed", "killed"} else "lost",
                exit_code=item.get("exit_code") if status in {"completed", "killed"} else None,
            )
            self._jobs[task_id].readers_left = 0
            self._jobs[task_id].readers_done.set()
        self._save()

    def _save(self) -> None:
        # Serialize snapshots in the same order as writes, without holding the registry lock during I/O.
        with self._save_lock:
            with self._lock:
                payload = {"jobs": [{**record.summary(), "session_id": record.session_id} for record in self._jobs.values()]}
            tmp = self.state_file.with_name(self.state_file.name + f".{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(self.state_file)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def begin_foreground(self, session_id: str) -> bool:
        with self._lock:
            count = self._foreground.get(session_id, 0)
            if count >= self.agent.max_foreground_commands:
                return False
            self._foreground[session_id] = count + 1
            return True

    def end_foreground(self, session_id: str) -> None:
        with self._lock:
            count = self._foreground.get(session_id, 0)
            if count <= 1:
                self._foreground.pop(session_id, None)
            else:
                self._foreground[session_id] = count - 1

    def _background_full_locked(self) -> bool:
        return sum(r.status == "running" for r in self._jobs.values()) >= self.agent.max_concurrent_jobs

    def start(
        self,
        *,
        session_id: str,
        session_closed: Callable[[], bool],
        command: str,
        cwd: Path,
        shell: str,
        executable: str,
        env: dict[str, str] | None = None,
        background: bool = False,
    ) -> ProcessRecord:
        with self._lock:
            if self._is_stopped():
                raise PermissionError("guard is stopped")
            if session_closed():
                raise PermissionError("MCP session was closed")
            if background and self._background_full_locked():
                raise BackgroundLimit("background task limit reached")
            popen = subprocess.Popen(
                powershell_args(executable, command),
                cwd=str(cwd),
                env=env or minimal_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                creationflags=_creation_flags(),
                bufsize=0,
            )
            task_id = "task-" + uuid.uuid4().hex[:16]
            record = ProcessRecord(
                task_id=task_id,
                session_id=session_id,
                command=command,
                popen=popen,
                started_at=time.time(),
                shell=shell,
                stdout_path=self.jobs_dir / f"{task_id}.stdout.log",
                stderr_path=self.jobs_dir / f"{task_id}.stderr.log",
                stdout=LogBuffer(self.agent.max_job_log_bytes),
                stderr=LogBuffer(self.agent.max_job_log_bytes),
            )
            self._active[task_id] = record
            if background:
                self._jobs[task_id] = record
        threading.Thread(target=self._read_pipe, args=(popen.stdout, record.stdout, record.stdout_path, record), daemon=True).start()
        threading.Thread(target=self._read_pipe, args=(popen.stderr, record.stderr, record.stderr_path, record), daemon=True).start()
        threading.Thread(target=self._wait, args=(record, popen), daemon=True).start()
        if background:
            self._save()
        return record

    def _read_pipe(self, pipe: Any, buffer: LogBuffer, path: Path, record: ProcessRecord) -> None:
        try:
            with path.open("ab", buffering=0) as sink:
                while True:
                    chunk = pipe.read(8192)
                    if not chunk:
                        break
                    buffer.append(chunk)
                    sink.write(chunk)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass
            if record.mark_reader_done():
                self._unlink_logs(record)

    def cleanup_foreground(self, record: ProcessRecord) -> None:
        with self._lock:
            if record.task_id in self._jobs:
                return
        self._discard_logs(record)

    def _discard_logs(self, record: ProcessRecord) -> None:
        with record.lock:
            record.discard_logs = True
            drained = record.readers_done.is_set()
        if drained:
            self._unlink_logs(record)

    @staticmethod
    def _unlink_logs(record: ProcessRecord) -> None:
        for path in (record.stdout_path, record.stderr_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _wait(self, record: ProcessRecord, popen: subprocess.Popen[bytes]) -> None:
        code = popen.wait()
        with record.lock:
            record.exit_code = code
            if record.status != "killed":
                record.status = "completed"
            record.done.set()
        with self._lock:
            self._active.pop(record.task_id, None)
            background = record.task_id in self._jobs
        if background:
            self._save()

    def promote(self, record: ProcessRecord) -> bool:
        with self._lock, record.lock:
            if record.status != "running" or self._background_full_locked():
                return False
            self._jobs[record.task_id] = record
        self._save()
        return True

    def list(self, session_id: str | None) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            expired = [
                task_id
                for task_id, record in self._jobs.items()
                if record.status in {"completed", "killed", "lost"} and now - record.started_at > 86_400
            ]
            removed = [self._jobs.pop(task_id) for task_id in expired]
            if session_id is None:
                records = [*self._jobs.values(), *(r for r in self._active.values() if r.task_id not in self._jobs)]
            else:
                records = [r for r in self._jobs.values() if r.session_id == session_id]
        for record in removed:
            self._discard_logs(record)
        if expired:
            self._save()
        return [r.summary() for r in sorted(records, key=lambda r: r.started_at, reverse=True)]

    def get(self, session_id: str | None, task_id: str) -> ProcessRecord | None:
        with self._lock:
            if session_id is None:
                return self._active.get(task_id) or self._jobs.get(task_id)
            record = self._jobs.get(task_id)
            return record if record is not None and record.session_id == session_id else None

    def read(self, session_id: str, task_id: str, *, cursor: int = 0, max_bytes: int = 65536) -> dict[str, Any]:
        record = self.get(session_id, task_id)
        if record is None:
            raise KeyError("task not found")
        cursor = max(0, int(cursor))
        max_bytes = max(1, min(int(max_bytes), 4_000_000))
        chunk = b""
        has_more = False
        try:
            with record.stdout_path.open("rb") as handle:
                handle.seek(cursor)
                chunk = handle.read(max_bytes)
                has_more = bool(handle.read(1))
        except OSError:
            pass
        stderr_text, dropped = record.stderr.snapshot()
        return {
            "task_id": record.task_id,
            "status": record.status,
            "exit_code": record.exit_code,
            "elapsed_s": round(record.elapsed_s(), 3),
            "output": chunk.decode("utf-8", errors="replace"),
            "next_cursor": cursor + len(chunk),
            "has_more": has_more,
            "stderr": stderr_text[-8000:],
            "stderr_dropped": dropped,
        }

    def kill(self, session_id: str | None, task_id: str) -> dict[str, Any]:
        record = self.get(session_id, task_id)
        if record is None:
            raise KeyError("task not found")
        self.terminate(record)
        return record.summary()

    def terminate(self, record: ProcessRecord) -> None:
        if not self._stop(record):
            raise RuntimeError("process did not stop")
        with self._lock:
            background = record.task_id in self._jobs
        if background:
            self._save()

    @staticmethod
    def _stop(record: ProcessRecord) -> bool:
        with record.lock:
            popen = record.popen
            if popen is None or record.status != "running":
                return True
            code = popen.poll()
            if code is None:
                kill_pid_tree(popen.pid)
                try:
                    code = popen.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    return False
                record.status = "killed"
            else:
                record.status = "completed"
            record.exit_code = code
            record.done.set()
            return True

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            records = [r for r in {**self._jobs, **self._active}.values() if r.session_id == session_id]
        removed = False
        for record in records:
            if not self._stop(record):
                _LOGGER.error("Could not stop command %s on session close", record.task_id)
                continue
            with self._lock:
                background = self._jobs.pop(record.task_id, None)
            if background is not None:
                self._discard_logs(record)
                removed = True
        if removed:
            self._save()

    def shutdown(self) -> None:
        with self._lock:
            records = list(self._active.values())
        for record in records:
            if not self._stop(record):
                _LOGGER.error("Could not stop command %s on shutdown", record.task_id)
        self._save()
