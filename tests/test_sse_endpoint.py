from __future__ import annotations

import asyncio
import contextlib

import pytest

from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core


async def test_console_sse_endpoint_streams_hello_and_state(tmp_path):
    async with GuardHarness(tmp_path) as h:
        sent: list[dict] = []
        first = asyncio.Event()
        never = asyncio.Event()
        request_sent = False

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await never.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            first.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/local/events",
            "raw_path": b"/api/local/events",
            "query_string": b"",
            "headers": [
                (b"host", b"127.0.0.1:8765"),
                (b"x-guard-local-token", h.runtime.local_ui_token.encode()),
                (b"accept", b"text/event-stream"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8765),
            "root_path": "",
        }
        task = asyncio.create_task(h.app(scope, receive, send))
        try:
            await asyncio.wait_for(first.wait(), 8)
            await asyncio.sleep(0.2)
            body = b"".join(item.get("body", b"") for item in sent if item["type"] == "http.response.body")
            text = body.decode("utf-8", errors="replace")
            assert "event: hello" in text
            assert "event: state" in text
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
