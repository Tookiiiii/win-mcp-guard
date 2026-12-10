from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn

from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.runtime import GuardRuntime
from tests.platform.fs import make_config

pytestmark = pytest.mark.e2e


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_real_http_server_and_console(tmp_path):
    port = _free_port()
    cfg = make_config(tmp_path)
    cfg.server.listen_port = port
    cfg.server.listen_host = "127.0.0.1"
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not server.started:
            time.sleep(0.05)
        assert server.started
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers={"host": f"127.0.0.1:{port}"}) as client:
            health = await client.get("/healthz")
            assert health.status_code == 200
            ui = await client.get("/ui")
            assert ui.status_code == 200
            token = runtime.local_ui_token
            exchanged = await client.post("/api/local/session", json={"token": token})
            assert exchanged.status_code == 200
            state = await client.get("/api/local/state")
            assert state.status_code == 200
            initialized = await client.post(
                "/mcp",
                headers={"content-type": "application/json", "accept": "application/json", "mcp-protocol-version": "2025-11-25"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            )
            assert initialized.status_code == 200
            assert initialized.headers["mcp-session-id"]
    finally:
        server.should_exit = True
        thread.join(timeout=10)
