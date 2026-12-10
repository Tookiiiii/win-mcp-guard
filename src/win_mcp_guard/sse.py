from __future__ import annotations

import asyncio
import threading
from collections import deque
from typing import Any


class SseHub:
    """Single-writer event history and per-client queues for the local console."""

    def __init__(self, max_events: int = 100):
        self.history: deque[tuple[str, dict[str, Any], int, str | None]] = deque(maxlen=max_events)
        self._lock = threading.RLock()
        self._seq = 0
        self._client_seq = 0
        self._clients: dict[int, tuple[str, asyncio.Queue, asyncio.AbstractEventLoop, threading.Event]] = {}

    def register(self, selected: str, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop, closed: threading.Event) -> int:
        with self._lock:
            self._client_seq += 1
            client_id = self._client_seq
            self._clients[client_id] = (selected, queue, loop, closed)
            return client_id

    def unregister(self, client_id: int) -> None:
        with self._lock:
            self._clients.pop(client_id, None)

    def _record(self, name: str, payload: dict[str, Any], session: str | None) -> int:
        with self._lock:
            self._seq += 1
            event_id = self._seq
            self.history.append((name, payload, event_id, session))
            return event_id

    @staticmethod
    def _enqueue(client: tuple[str, asyncio.Queue, asyncio.AbstractEventLoop, threading.Event], name: str, payload: dict[str, Any], event_id: int) -> None:
        _selected, queue, loop, closed = client
        if closed.is_set():
            return

        def put() -> None:
            if closed.is_set():
                return
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait((name, payload, event_id))
            except asyncio.QueueFull:
                pass

        try:
            loop.call_soon_threadsafe(put)
        except RuntimeError:
            pass

    def publish(self, name: str, payload: dict[str, Any], session: str | None = None) -> int:
        event_id = self._record(name, payload, session)
        with self._lock:
            clients = list(self._clients.values())
        for client in clients:
            if session and client[0] != session:
                continue
            self._enqueue(client, name, payload, event_id)
        return event_id

    def replay(self, selected: str, last_id: int = 0) -> list[tuple[str, dict[str, Any], int]]:
        with self._lock:
            entries = list(self.history)
        result = []
        for name, payload, event_id, event_session in entries:
            if event_session and event_session != selected:
                continue
            if event_id > last_id:
                result.append((name, payload, event_id))
        return result
