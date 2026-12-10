from __future__ import annotations

import subprocess
import sys
import threading
import time
import webbrowser
from typing import Any

import uvicorn
from pystray import Icon, Menu, MenuItem

from .brand_icon import render_tray_star_icon
from .config import GuardConfig
from .mcp_server import create_guard_app
from .runtime import GuardRuntime


class GuardTrayApplication:
    def __init__(self, config: GuardConfig):
        self.config = config
        self.runtime = GuardRuntime(config)
        self.app = create_guard_app(self.runtime, pick_directory=self._pick_directory)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._icon: Icon | None = None
        self._stopping = False

    def _url(self) -> str:
        host = self.config.server.listen_host
        return f"http://{host}:{self.config.server.listen_port}/ui#token={self.runtime.local_ui_token}"

    def _pick_directory(self) -> str | None:
        flags = 0x08000000 if sys.platform == "win32" else 0
        try:
            result = subprocess.run(
                [sys.executable, "-m", "win_mcp_guard.directory_picker"],
                capture_output=True,
                text=True,
                timeout=120,
                creationflags=flags,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        path = result.stdout.strip()
        return path or None

    def _open_console(self, _icon: Any = None, _item: Any = None) -> None:
        if not self.config.server.console_enabled:
            return
        if not self.runtime.console_token_valid():
            self.runtime.rotate_console_token()
        webbrowser.open(self._url())

    def _toggle_pause(self, _icon: Any = None, _item: Any = None) -> None:
        sessions = sorted(self.runtime.sessions(), key=lambda session: session.last_seen, reverse=True)
        if not sessions:
            return
        session = sessions[0]
        if session.paused:
            self.runtime.resume(session.session_id)
        else:
            self.runtime.pause(session.session_id, "paused from tray")

    def _toggle_kill(self, _icon: Any = None, _item: Any = None) -> None:
        if self.runtime.is_killed:
            self.runtime.reset_kill_switch()
        else:
            self.runtime.engage_kill_switch("kill switch from tray")

    def _quit(self, _icon: Any = None, _item: Any = None) -> None:
        self._stopping = True
        if self._server is not None:
            self._server.should_exit = True
        if self._icon is not None:
            self._icon.stop()
        self.runtime.jobs.shutdown()

    def _start_server(self) -> None:
        config = uvicorn.Config(
            self.app,
            host=self.config.server.listen_host,
            port=self.config.server.listen_port,
            log_level="warning",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, name="winmcp-http", daemon=True)
        self._thread.start()
        deadline = time.time() + 10
        while time.time() < deadline and not getattr(self._server, "started", False):
            time.sleep(0.05)

    def run(self, show_monitor_on_start: bool = True) -> None:
        self._start_server()
        image = render_tray_star_icon("ok")
        menu = Menu(
            MenuItem("打开控制台", self._open_console, default=True),
            MenuItem("暂停 / 恢复 AI", self._toggle_pause),
            MenuItem("紧急熔断 / 恢复", self._toggle_kill),
            MenuItem("退出", self._quit),
        )
        self._icon = Icon("win-mcp-guard", image, "WinMCP Guard", menu)
        if show_monitor_on_start:
            self._open_console()
        self._icon.run()
