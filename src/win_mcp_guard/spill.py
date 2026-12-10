from __future__ import annotations

import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

from .path_utils import is_hardlink, is_reparse_point, is_under


class SpillStore:
    def __init__(self, workspace: Path, *, ttl_s: int = 604_800, max_files: int = 2000):
        self.workspace = workspace
        self.root = workspace / ".winmcp-spill"
        self.ttl_s = max(60, ttl_s)
        self.max_files = max(50, max_files)
        self._lock = threading.RLock()

    def is_spill_path(self, path: Path) -> bool:
        try:
            root = self.root.resolve(strict=False)
            resolved = path.resolve(strict=False)
        except (OSError, ValueError):
            return False
        return is_under(resolved, root) and resolved != root and not is_reparse_point(path) and not is_hardlink(path)

    def ensure_root(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        if is_reparse_point(self.root):
            raise PermissionError("spill root must not be a junction or symlink")
        if not is_under(self.root, self.workspace):
            raise PermissionError("spill root escapes workspace")
        return self.root

    def _clean_name(self, name: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("._") or "output"
        return cleaned[:80]

    def write_text(self, tool: str, text: str, suffix: str = ".txt") -> Path:
        root = self.ensure_root()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        name = f"{self._clean_name(tool)}-{stamp}-{secrets.token_hex(4)}{suffix}"
        target = root / name
        fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=str(root))
        with self._lock:
            try:
                with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as handle:
                    handle.write(text)
                os.replace(tmp_name, target)
                self.cleanup()
            finally:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return target

    def cleanup(self) -> int:
        root = self.root
        if not root.exists():
            return 0
        now = time.time()
        removed = 0
        entries: list[Path] = []
        for path in root.iterdir():
            try:
                if path.is_file():
                    entries.append(path)
                    if now - path.stat().st_mtime > self.ttl_s:
                        path.unlink(missing_ok=True)
                        removed += 1
            except OSError:
                continue
        if len(entries) > self.max_files:
            entries.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0)
            for path in entries[: len(entries) - self.max_files]:
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        return removed


