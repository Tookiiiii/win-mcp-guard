from __future__ import annotations

import json
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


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

    def format_line(self) -> str:
        t = time.strftime("%H:%M:%S", time.localtime(self.timestamp))
        badge = self.outcome.upper().ljust(8)
        msg = f"[{t}] [{badge}] {self.tool}: {self.summary}"
        if self.detail:
            msg += f" — {self.detail}"
        return msg


class EventBus:
    """Thread-safe ring buffer + JSONL audit logger + live UI subscriber hub."""

    def __init__(self, log_path: Path | None = None, max_events: int = 500):
        self._lock = threading.RLock()
        self._events: deque[GuardEvent] = deque(maxlen=max(50, max_events))
        self._subscribers: list[Callable[[GuardEvent], None]] = []
        self._log_path = log_path
        if self._log_path is not None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)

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
            self._events.append(event)
            subscribers = list(self._subscribers)
            if self._log_path is not None:
                try:
                    with self._log_path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(asdict(event), ensure_ascii=False) + "\n")
                except OSError:
                    pass
        for cb in subscribers:
            try:
                cb(event)
            except Exception:
                pass
        return event

    def recent(self, limit: int = 100) -> list[GuardEvent]:
        with self._lock:
            items = list(self._events)
        return items[-limit:] if limit > 0 else items
