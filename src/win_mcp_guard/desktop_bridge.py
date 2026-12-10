from __future__ import annotations

import os
import subprocess
import sys
import threading
from typing import Any


class DesktopApprovalBridge(threading.Thread):
    """Watch pending approvals and open one native Tk window per ticket."""

    def __init__(self, runtime: Any, *, base_url: str, interval_s: float = 0.5):
        super().__init__(name="winmcp-desktop-approval", daemon=True)
        self.runtime = runtime
        self.base_url = base_url.rstrip("/")
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._shown: set[str] = set()
        self._processes: dict[str, subprocess.Popen[Any]] = {}

    def stop(self) -> None:
        self._stop.set()
        for process in list(self._processes.values()):
            if process.poll() is None:
                process.terminate()
        self._processes.clear()

    def _spawn(self, approval_id: str, session_id: str) -> None:
        env = os.environ.copy()
        env["WIN_MCP_GUARD_LOCAL_TOKEN"] = self.runtime.local_ui_token
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW: hide the console, not Tk
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "win_mcp_guard.desktop_approval",
                "--url",
                self.base_url,
                "--approval-id",
                approval_id,
                "--session",
                session_id,
            ],
            env=env,
            cwd=str(self.runtime.config.base_dir),
            creationflags=flags,
        )
        self._processes[approval_id] = process

    def run(self) -> None:
        while not self._stop.wait(self.interval_s):
            pending = self.runtime.approvals.pending()
            active = {str(item["approval_id"]) for item in pending}
            sessions = {str(item["approval_id"]): str(item.get("session_id") or "") for item in pending}
            for approval_id in active - self._shown:
                self._shown.add(approval_id)
                self._spawn(approval_id, sessions.get(approval_id, ""))
            for approval_id in list(self._shown - active):
                process = self._processes.pop(approval_id, None)
                if process is not None and process.poll() is None:
                    process.terminate()
                self._shown.discard(approval_id)
            for approval_id, process in list(self._processes.items()):
                if process.poll() is not None:
                    self._processes.pop(approval_id, None)
