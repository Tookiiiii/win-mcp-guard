from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import IO, Any

from .config import GuardConfig
from .process_utils import kill_pid_tree

_QUICK_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


class TunnelManager:
    """Old-style Cloudflare tunnel supervisor: none, quick, or named."""

    def __init__(self, config: GuardConfig):
        self.config = config
        self.process: subprocess.Popen[bytes] | None = None
        self.public_url: str | None = config.server.public_base_url or config.tunnel.public_base_url
        self.last_error = ""
        self._log_handles: list[IO[bytes]] = []

    def _cloudflared(self) -> str | None:
        configured = self.config.tunnel.cloudflared_exe
        if configured:
            path = shutil.which(configured) or configured
            if Path(path).exists():
                return path
        return shutil.which("cloudflared") or shutil.which("cloudflared.exe")

    def _set_public(self, oauth: Any = None) -> None:
        if not self.public_url:
            return
        self.config.server.public_base_url = self.public_url
        if oauth is not None and hasattr(oauth, "set_public_base_url"):
            oauth.set_public_base_url(self.public_url)

    def _read_log(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def start(self, oauth: Any = None) -> str | None:
        mode = "named" if self.config.server.mode == "proxy" and self.config.tunnel.mode != "none" else self.config.tunnel.mode
        if mode == "none":
            self._set_public(oauth)
            return self.public_url
        if mode not in {"quick", "named"}:
            self.last_error = f"unsupported tunnel mode: {mode}"
            return None
        cloudflared = self._cloudflared()
        if not cloudflared:
            self.last_error = "cloudflared.exe not found; install it or set tunnel.cloudflared_exe"
            return None

        logs_dir = self.config.resolve_local_path("logs")
        logs_dir.mkdir(parents=True, exist_ok=True)
        out_path = logs_dir / "cloudflared.out.log"
        err_path = logs_dir / "cloudflared.err.log"
        local = f"http://{self.config.server.listen_host}:{self.config.server.listen_port}"
        protocol = self.config.tunnel.protocol or "http2"

        self.stop()
        if mode == "named":
            config_path = self.config.tunnel.cloudflared_config
            if not config_path:
                self.last_error = "tunnel.mode=named requires tunnel.cloudflared_config"
                return None
            config_path = str(self.config.resolve_local_path(config_path))
            if not Path(config_path).exists():
                self.last_error = f"named tunnel config not found: {config_path}"
                return None
            if not self.public_url:
                self.last_error = "tunnel.mode=named requires server.public_base_url or tunnel.public_base_url"
                return None
            cmd = [cloudflared, "tunnel", "--config", config_path]
            if protocol:
                cmd += ["--protocol", protocol]
            cmd += ["--no-autoupdate", "run"]
        else:
            cmd = [cloudflared, "tunnel", "--url", local]
            if protocol:
                cmd += ["--protocol", protocol]
            cmd += ["--no-autoupdate"]

        out_f = out_path.open("wb")
        err_f = err_path.open("wb")
        self._log_handles = [out_f, err_f]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self.process = subprocess.Popen(cmd, stdout=out_f, stderr=err_f, creationflags=flags)
        except OSError as exc:
            self.last_error = f"failed to start cloudflared: {exc}"
            self.stop()
            return None

        deadline = time.monotonic() + 25.0
        ready_url = ""
        while time.monotonic() < deadline:
            if self.process is None or self.process.poll() is not None:
                self.last_error = self._read_log(err_path)[-1000:] or "cloudflared exited before publishing a URL"
                self.stop()
                return None
            text = self._read_log(err_path)
            if mode == "quick":
                match = _QUICK_URL.search(text)
                if match:
                    ready_url = match.group(0).rstrip("/")
                    break
            elif "Registered tunnel connection" in text:
                ready_url = str(self.public_url or "").rstrip("/")
                break
            time.sleep(0.35)

        if not ready_url:
            self.last_error = "cloudflared did not publish a URL in time"
            self.stop()
            return None
        self.public_url = ready_url
        (logs_dir / "tunnel_url.txt").write_text(ready_url + "\n", encoding="utf-8")
        self._set_public(oauth)
        return self.public_url

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            kill_pid_tree(self.process.pid)
            try:
                self.process.wait(timeout=5)
            except Exception:
                pass
        self.process = None
        for handle in self._log_handles:
            try:
                handle.close()
            except Exception:
                pass
        self._log_handles = []
