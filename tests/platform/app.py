from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from win_mcp_guard.clock import Clock
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.runtime import GuardRuntime

from .fs import make_config


class FakeClock(Clock):
    def __init__(self, monotonic: float = 1000.0, wall: float = 1_700_000_000.0):
        self._monotonic = monotonic
        self._wall = wall

    def monotonic(self) -> float:
        return self._monotonic

    def time(self) -> float:
        return self._wall

    def advance(self, seconds: float) -> None:
        self._monotonic += seconds
        self._wall += seconds


class GuardHarness:
    def __init__(
        self,
        tmp_path: Path,
        *,
        oauth: bool = False,
        mode: str = "guarded_workspace",
        task_tools: bool = True,
        console: bool = True,
        config: Any = None,
        clock: Clock | None = None,
    ):
        self.tmp_path = tmp_path
        self.config = config or make_config(
            tmp_path,
            oauth=oauth,
            mode=mode,
            task_tools=task_tools,
            console=console,
        )
        self.workspace = self.config.workspace
        self.clock = clock
        self.runtime: GuardRuntime
        self.app: Any
        self.client: httpx.AsyncClient
        self.session_id = ""

    async def __aenter__(self) -> "GuardHarness":
        self.runtime = GuardRuntime(self.config, clock=self.clock) if self.clock is not None else GuardRuntime(self.config)
        self.app = create_standalone_app(self.runtime)
        self.toolset = self.app.state.toolset
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://testserver",
            headers={"host": "127.0.0.1:8765"},
        )
        response = await self.client.post(
            "/mcp",
            headers=self.headers(),
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        )
        response.raise_for_status()
        self.session_id = response.headers["mcp-session-id"]
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.client.aclose()
        self.runtime.jobs.shutdown()

    def headers(self, *, session: bool = False) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "application/json",
            "mcp-protocol-version": "2025-11-25",
        }
        if session and self.session_id:
            headers["mcp-session-id"] = self.session_id
        return headers

    async def rpc(self, method: str, params: dict[str, Any] | None = None, *, session: bool = True) -> dict[str, Any]:
        response = await self.client.post(
            "/mcp",
            headers=self.headers(session=session),
            json={"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}},
        )
        return {"status": response.status_code, "headers": response.headers, "body": response.json()}

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        rpc = await self.rpc("tools/call", {"name": name, "arguments": arguments or {}})
        result = rpc["body"].get("result") or {}
        content = result.get("content") or []
        text = content[0].get("text") if content else ""
        try:
            data = json.loads(text) if isinstance(text, str) else text
        except json.JSONDecodeError:
            data = text
        return {
            "status": rpc["status"],
            "result": result,
            "data": data,
            "is_error": bool(result.get("isError")),
            "images": content[1:],
        }

    def console_headers(self) -> dict[str, str]:
        return {"x-guard-local-token": self.runtime.local_ui_token}

    async def console_post(self, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        return await self.client.post(path, headers=self.console_headers(), json=body or {})

    async def console_get(self, path: str) -> httpx.Response:
        return await self.client.get(path, headers=self.console_headers())

    async def state(self) -> dict[str, Any]:
        response = await self.console_get("/api/local/state")
        response.raise_for_status()
        return response.json()

    async def write(self, relative: str, content: str | bytes) -> Path:
        path = self.workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            path.write_bytes(content)
        return path
