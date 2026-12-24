from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


from .json_fast import dumps_str as _dumps_json_str


@dataclass(frozen=True)
class GuardEvent:
    timestamp: float
    kind: str  # tool_call | decision | approval | redaction | kill_switch | system
    tool: str
    outcome: str  # allow | approved | denied | timeout | redacted | error | info
    risk: str = "low"
    summary: str = ""
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "kind": self.kind,
            "tool": self.tool,
            "outcome": self.outcome,
            "risk": self.risk,
            "summary": self.summary,
            "detail": self.detail,
            "extra": self.extra,
        }

    def format_line(self) -> str:
        t = time.strftime("%H:%M:%S", time.localtime(self.timestamp))
        badge = self.outcome.upper().ljust(8)
        msg = f"[{t}] [{badge}] {self.tool}: {self.summary}"
        if self.detail:
            msg += f" — {self.detail}"
        return msg


def _count_bucket(ev: GuardEvent) -> str | None:
    if ev.kind == "task":
        return "task"
    if ev.outcome == "allow":
        return "allow"
    if ev.outcome == "approved":
        return "approved"
    if ev.outcome in {"denied", "deny", "timeout"}:
        return "denied"
    if ev.outcome == "redacted":
        return "redacted"
    return None


class EventBus:
    """Thread-safe ring buffer + async rotating JSONL audit logger + live UI subscriber hub."""

    def __init__(
        self,
        log_path: Path | None = None,
        max_events: int = 500,
        *,
        max_bytes: int = 20_000_000,
        backup_count: int = 3,
    ):
        self._lock = threading.RLock()
        self._events: deque[GuardEvent] = deque(maxlen=max(50, max_events))
        self._counts: dict[str, int] = {
            "allow": 0,
            "approved": 0,
            "denied": 0,
            "redacted": 0,
            "task": 0,
        }
        self._subscribers: list[Callable[[GuardEvent], None]] = []
        self._log_path = log_path
        self._max_bytes = max(0, int(max_bytes))
        self._backup_count = max(0, int(backup_count))
        self._closed = False

        self._log_q: queue.SimpleQueue[GuardEvent | threading.Event | None] | None = None
        self._log_thread: threading.Thread | None = None

        if self._log_path is not None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_q = queue.SimpleQueue()
            self._log_thread = threading.Thread(
                target=self._log_writer,
                name="wmg-audit-writer",
                daemon=True,
            )
            self._log_thread.start()

            self_ref = weakref.ref(self)

            def _close_at_exit() -> None:
                inst = self_ref()
                if inst is not None:
                    try:
                        inst.close()
                    except Exception:
                        pass

            atexit.register(_close_at_exit)

    def _rotate_log_files(self) -> None:
        if self._log_path is None or self._backup_count <= 0:
            return
        try:
            oldest = self._log_path.with_name(f"{self._log_path.name}.{self._backup_count}")
            if oldest.exists():
                oldest.unlink(missing_ok=True)
            for idx in range(self._backup_count - 1, 0, -1):
                src = self._log_path.with_name(f"{self._log_path.name}.{idx}")
                dst = self._log_path.with_name(f"{self._log_path.name}.{idx + 1}")
                if src.exists():
                    os.replace(src, dst)
            if self._log_path.exists():
                os.replace(self._log_path, self._log_path.with_name(f"{self._log_path.name}.1"))
        except OSError:
            pass

    def _log_writer(self) -> None:
        assert self._log_path is not None and self._log_q is not None
        fh = None
        last_flush = time.monotonic()

        def _ensure_open():
            nonlocal fh
            if fh is None:
                try:
                    self._log_path.parent.mkdir(parents=True, exist_ok=True)
                    fh = self._log_path.open("a", encoding="utf-8", buffering=1 << 16)
                except OSError:
                    fh = None
            return fh

        try:
            while True:
                item = self._log_q.get()
                if item is None:
                    break
                if isinstance(item, threading.Event):
                    if fh is not None:
                        try:
                            fh.flush()
                        except OSError:
                            pass
                    item.set()
                    continue

                handle = _ensure_open()
                if handle is None:
                    continue
                try:
                    line = _dumps_json_str(item.to_audit_dict()) + "\n"
                except Exception:
                    continue
                try:
                    handle.write(line)
                    now = time.monotonic()
                    if now - last_flush >= 1.0 or self._log_q.empty():
                        handle.flush()
                        last_flush = now
                    if self._max_bytes > 0 and handle.tell() >= self._max_bytes:
                        handle.close()
                        fh = None
                        self._rotate_log_files()
                except OSError:
                    try:
                        handle.close()
                    except OSError:
                        pass
                    fh = None
        finally:
            if fh is not None:
                try:
                    fh.flush()
                    fh.close()
                except OSError:
                    pass

    def flush(self, timeout: float = 2.0) -> None:
        if self._log_q is None or self._closed:
            return
        done = threading.Event()
        self._log_q.put(done)
        done.wait(timeout=timeout)

    def close(self, timeout: float = 2.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            q = self._log_q
            th = self._log_thread
        if q is not None:
            q.put(None)
        if th is not None and th.is_alive():
            th.join(timeout=timeout)

    def subscribe(self, callback: Callable[[GuardEvent], None]) -> None:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[GuardEvent], None]) -> None:
        with self._lock:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

    def emit(
        self,
        *,
        kind: str,
        tool: str,
        outcome: str,
        risk: str = "low",
        summary: str = "",
        detail: str = "",
        **extra: Any,
    ) -> GuardEvent:
        event = GuardEvent(
            timestamp=time.time(),
            kind=kind,
            tool=tool,
            outcome=outcome,
            risk=risk,
            summary=summary,
            detail=detail,
            extra=extra,
        )
        with self._lock:
            if self._events.maxlen and len(self._events) == self._events.maxlen:
                evicted = self._events[0]
                old_bucket = _count_bucket(evicted)
                if old_bucket is not None:
                    self._counts[old_bucket] = max(0, self._counts[old_bucket] - 1)
            self._events.append(event)
            new_bucket = _count_bucket(event)
            if new_bucket is not None:
                self._counts[new_bucket] += 1
            subscribers = list(self._subscribers)
            log_q = self._log_q if not self._closed else None

        if log_q is not None:
            log_q.put(event)

        for cb in subscribers:
            try:
                cb(event)
            except Exception:
                pass
        return event

    def counts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def recent(self, limit: int = 100) -> list[GuardEvent]:
        with self._lock:
            items = list(self._events)
        return items[-limit:] if limit > 0 else items
