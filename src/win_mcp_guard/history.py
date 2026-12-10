from __future__ import annotations

import hashlib
import json
import os
import tempfile
import re
import threading
import time
from pathlib import Path
from typing import Any

from .path_utils import is_under

MAX_SNAPSHOT_BYTES = 10_000_000
_SNAPSHOT_ID_RE = re.compile(r"[0-9]+")


class HistoryError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class HistoryStore:
    """Content-addressed file snapshots kept outside the model-visible workspace."""

    def __init__(self, state_dir: Path, workspace: Path, *, max_snapshots: int = 20):
        self.root = state_dir / "history"
        self.workspace = workspace
        self.max_snapshots = max(1, int(max_snapshots))
        self._lock = threading.RLock()

    def _bucket(self, path: Path) -> Path:
        key = hashlib.sha1(str(path).encode("utf-8", errors="replace")).hexdigest()[:20]
        return self.root / key

    def snapshot(self, path: Path, existed: bool, after_hash: str = "") -> str | None:
        if not is_under(path, self.workspace):
            return None
        if existed:
            try:
                if path.stat().st_size > MAX_SNAPSHOT_BYTES:
                    return None
            except OSError:
                return None
        bucket = self._bucket(path)
        bucket.mkdir(parents=True, exist_ok=True)
        stamp = str(time.time_ns())
        target = bucket / f"{stamp}.bin"
        meta = bucket / f"{stamp}.json"
        try:
            if existed:
                target.write_bytes(path.read_bytes())
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
            else:
                digest = ""
            meta.write_text(
                json.dumps(
                    {
                        "path": str(path),
                        "existed": existed,
                        "hash": digest,
                        "after_hash": after_hash,
                        "created_at": time.time(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            target.unlink(missing_ok=True)
            meta.unlink(missing_ok=True)
            return None
        with self._lock:
            snapshots = sorted(bucket.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True)
            for old in snapshots[self.max_snapshots :]:
                old.unlink(missing_ok=True)
                old.with_suffix(".bin").unlink(missing_ok=True)
        return str(meta)

    def update_after_hash(self, meta_path: str, path: Path) -> None:
        with self._lock:
            try:
                meta_file = Path(meta_path)
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                meta["after_hash"] = hashlib.sha256(path.read_bytes()).hexdigest()
                meta_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            except (OSError, json.JSONDecodeError):
                return

    def list(self, path: Path) -> list[dict[str, Any]]:
        if not is_under(path, self.workspace):
            raise HistoryError("SNAPSHOT_DENIED", "snapshots are limited to workspace files")
        bucket = self._bucket(path)
        if not bucket.exists():
            return []
        result: list[dict[str, Any]] = []
        for meta_path in sorted(bucket.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
            try:
                item = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if item.get("path") != str(path):
                continue
            item["snapshot_id"] = meta_path.stem
            result.append(item)
        return result

    def restore(self, path: Path, snapshot_id: str) -> dict[str, Any]:
        if not is_under(path, self.workspace):
            raise HistoryError("SNAPSHOT_DENIED", "restores are limited to workspace files")
        if not _SNAPSHOT_ID_RE.fullmatch(str(snapshot_id)):
            raise HistoryError("SNAPSHOT_NOT_FOUND", "invalid snapshot id")
        meta_path = self._bucket(path) / f"{snapshot_id}.json"
        if not meta_path.exists():
            raise HistoryError("SNAPSHOT_NOT_FOUND", "snapshot not found")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HistoryError("SNAPSHOT_INVALID", "snapshot metadata is unreadable") from exc
        if meta.get("path") != str(path):
            raise HistoryError("SNAPSHOT_MISMATCH", "snapshot path mismatch")
        existed = bool(meta.get("existed"))
        expected = str(meta.get("after_hash") or "")
        if existed:
            if not expected:
                raise HistoryError("SNAPSHOT_CONFLICT", "snapshot has no post-write hash")
            current = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""
            if current != expected:
                raise HistoryError("SNAPSHOT_CONFLICT", "current file changed since snapshot")
            old = meta_path.with_suffix(".bin").read_bytes()
            fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(old)
                os.replace(tmp_name, path)
            finally:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        else:
            path.unlink(missing_ok=True)
        return {"ok": True, "path": str(path), "restored": True}
