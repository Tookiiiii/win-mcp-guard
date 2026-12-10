from __future__ import annotations

import difflib
import fnmatch
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .config import GuardConfig
from .document_readers import extract_document_text, is_document_path
from .path_utils import is_hardlink, is_reparse_point, is_under
from .policy import PolicyEngine
from .runtime import GuardRuntime
from .tool_types import ToolError, ToolOutput, as_int, as_list, err, ok

MAX_READ_BYTES = 100_000_000
MAX_DOCUMENT_BYTES = 10_000_000
READ_LINES = 800
READ_LINE_BYTES = 46_080
BATCH_BUDGET_CHARS = 100_000
MAX_SEARCH_FILE = 2_000_000
MAX_SPILL_INLINE = 32_000


def _safe_text(raw: bytes, encoding: str) -> str:
    try:
        return raw.decode(encoding, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _detect_encoding(sample: bytes) -> str:
    if sample.startswith(b"\xff\xfe\x00\x00") or sample.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32"
    if sample.startswith(b"\xff\xfe") or sample.startswith(b"\xfe\xff"):
        return "utf-16"
    try:
        sample.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError as exc:
        if exc.start < max(4, len(sample) - 4):
            try:
                sample.decode("gb18030")
                return "gb18030"
            except UnicodeDecodeError:
                pass
    return "utf-8"


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith("\ufeff") else text


def _python_grep_worker(paths: list[str], pattern: str, case: bool, out: Any) -> None:
    try:
        regex = re.compile(pattern, 0 if case else re.IGNORECASE)
    except re.error as exc:
        out.put(("error", str(exc)))
        return
    matches: list[dict[str, Any]] = []
    for raw_path in paths:
        path = Path(raw_path)
        try:
            if path.stat().st_size > MAX_SEARCH_FILE:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:4096]:
            continue
        for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            if regex.search(line):
                matches.append({"path": str(path), "line": number, "text": line})
    out.put(("matches", matches))


class FileToolset:
    def __init__(self, config: GuardConfig, runtime: GuardRuntime):
        self.config = config
        self.runtime = runtime
        self.policy: PolicyEngine = runtime.policy
        self.workspace = config.workspace
        self.jobs = runtime.jobs

    def call(self, name: str, args: dict[str, Any], session_id: str, approved: bool = False) -> ToolOutput:
        if name == "read_file":
            return self._read_file(args, session_id)
        if name == "write_file":
            return self._write_file(args, session_id, approved)
        if name == "edit_file":
            return self._edit_file(args, session_id, approved)
        if name == "find_files":
            return self._find_files(args, session_id)
        if name == "grep_search":
            return self._grep_search(args, session_id)
        if name == "context":
            return self._context(args, session_id)
        raise ToolError("UNKNOWN_TOOL", name)

    def _resolve(self, raw: str, *, action: str, allow_outside: bool = False, approved: bool = False, session_id: str | None = None) -> Path:
        if action == "read":
            candidate = Path(os.path.expanduser(os.path.expandvars(raw)))
            if not candidate.is_absolute():
                candidate = self.workspace / candidate
            candidate = candidate.resolve(strict=False)
            if self.runtime.spill.is_spill_path(candidate):
                return candidate
        decision = self.policy.check_path(raw, action=action, allow_outside=allow_outside, session_roots=self.runtime.allowed_roots(session_id))
        if decision.effect == "ask" and approved:
            resolved = Path(decision.resource)
            if self.runtime.is_forbidden_path(resolved):
                raise ToolError("DENIED", "guard state/log path is not readable or writable")
            return resolved
        if decision.effect != "allow":
            raise ToolError(decision.effect.upper() if decision.effect == "ask" else "DENIED", decision.reason, data={"policy": decision.to_dict()})
        resolved = Path(decision.resource)
        if self.runtime.is_forbidden_path(resolved):
            raise ToolError("DENIED", "guard state/log path is not readable or writable")
        return resolved

    def _safe_read_path(self, candidate: Path, session_id: str | None = None) -> Path | None:
        roots = [self.workspace, *self.runtime.allowed_roots(session_id)]
        if is_reparse_point(candidate) or is_hardlink(candidate):
            return None
        if self.policy.mode != "turbo" and not any(is_under(candidate, root) for root in roots):
            return None
        if self.runtime.is_forbidden_path(candidate):
            return None
        return candidate

    def _iter_files(self, root: Path, session_id: str | None = None) -> list[Path]:
        result: list[Path] = []
        skip_dirs = {".git", ".winmcp-spill", ".winmcp-cache", ".winmcp-history", "__pycache__", "node_modules", ".pytest_cache", ".venv"}
        for dirpath, dirnames, filenames in os.walk(root):
            current = Path(dirpath)
            kept: list[str] = []
            for name in dirnames:
                candidate = current / name
                if name in skip_dirs or is_reparse_point(candidate):
                    continue
                if self.runtime.is_forbidden_path(candidate):
                    continue
                kept.append(name)
            dirnames[:] = kept
            for name in filenames:
                candidate = self._safe_read_path(current / name, session_id)
                if candidate is not None:
                    result.append(candidate)
        return result

    def _read_one(self, raw_path: str, args: dict[str, Any], session_id: str) -> dict[str, Any]:
        path = self._resolve(raw_path, action="read", session_id=session_id)
        if not path.exists() or not path.is_file():
            raise ToolError("FILE_NOT_FOUND", f"file not found: {raw_path}")
        size = path.stat().st_size
        if size > MAX_READ_BYTES:
            raise ToolError("FILE_TOO_LARGE", f"file exceeds 100 MB: {size} bytes")
        if is_document_path(path):
            if size > MAX_DOCUMENT_BYTES:
                raise ToolError("DOCUMENT_TOO_LARGE", "Office/PDF file exceeds 10 MB")
            cache_dir = self.config.resolve_local_path(".winmcp-cache/documents")
            result = extract_document_text(
                path,
                max_bytes=MAX_DOCUMENT_BYTES,
                cache_dir=cache_dir,
                cache_ttl_s=self.config.agent.cache_ttl_s,
            )
            if not result.get("ok"):
                raise ToolError(str(result.get("code") or "DOCUMENT_ERROR"), str(result.get("error") or "cannot read document"))
            text = str(result.get("text") or "")
            return {
                "path": str(path),
                "content": text,
                "encoding": "text",
                "start_line": 1,
                "end_line": max(1, text.count("\n") + 1),
                "total_lines": max(1, text.count("\n") + 1),
                "next_start_line": None,
                "next_byte_offset": None,
                "total_bytes": size,
                "truncated": False,
            }
        with path.open("rb") as handle:
            sample = handle.read(65536)
        bom_text = sample.startswith((b"\xff\xfe", b"\xfe\xff", b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"))
        if b"\x00" in sample[:4096] and not bom_text:
            raise ToolError("BINARY_FILE", "binary file; use windows.image for images")
        encoding = _detect_encoding(sample)
        if encoding in {"utf-16", "utf-32"}:
            raw = path.read_bytes()
            text = _strip_bom(raw.decode(encoding, errors="replace"))
            lines = text.splitlines(keepends=True)
            start_line = as_int(args.get("StartLine"), 1, minimum=1)
            end_line_arg = args.get("EndLine")
            end_limit = as_int(end_line_arg, 0, minimum=1) if end_line_arg is not None else None
            max_lines = max(1, min(5000, (end_limit - start_line + 1) if end_limit else READ_LINES))
            if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
                bom_len = 4
            elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                bom_len = 2
            else:
                bom_len = 0
            if encoding == "utf-16":
                codec = "utf-16-le" if raw.startswith(b"\xff\xfe") else "utf-16-be"
            elif encoding == "utf-32":
                codec = "utf-32-le" if raw.startswith(b"\xff\xfe\x00\x00") else "utf-32-be"
            else:
                codec = encoding
            offsets = [0]
            cursor = bom_len
            for line in lines:
                cursor += len(line.encode(codec, errors="replace"))
                offsets.append(cursor)
            requested_offset = args.get("ByteOffset")
            if requested_offset is not None:
                offset = as_int(requested_offset, 0, minimum=0)
                start_index = 0
                for index, value in enumerate(offsets):
                    if value >= offset:
                        start_index = index
                        break
                start_line = start_index + 1
            else:
                start_index = start_line - 1
            selected = lines[start_index : start_index + max_lines]
            content = "".join(selected)
            next_line = start_line + len(selected) if start_index + len(selected) < len(lines) else None
            next_offset = offsets[start_index + len(selected)] if next_line is not None else None
            return {
                "path": str(path),
                "content": content,
                "encoding": encoding,
                "start_line": start_line,
                "end_line": start_line + max(0, len(selected) - 1),
                "total_lines": len(lines),
                "next_start_line": next_line,
                "next_byte_offset": next_offset,
                "total_bytes": size,
                "truncated": next_line is not None,
            }
        start_line = as_int(args.get("StartLine"), 1, minimum=1)
        byte_offset = args.get("ByteOffset")
        offset = as_int(byte_offset, 0, minimum=0) if byte_offset is not None else 0
        end_line_arg = args.get("EndLine")
        end_line_limit = as_int(end_line_arg, 0, minimum=1) if end_line_arg is not None else None
        max_lines = max(1, min(5000, end_line_limit or READ_LINES))
        chunk: list[str] = []
        chunk_bytes = 0
        total_lines = 0
        total_bytes = size
        next_offset = 0
        first_line = 0
        lines_before = 0
        if offset:
            with path.open("rb") as counter:
                for raw in counter:
                    line_start = counter.tell() - len(raw)
                    if line_start >= offset:
                        break
                    lines_before += 1
            total_lines = lines_before
        with path.open("rb") as handle:
            if offset:
                handle.seek(offset)
            for raw in handle:
                total_lines += 1
                line_no = total_lines
                line_start = handle.tell() - len(raw)
                if offset and line_start < offset:
                    continue
                decoded = _strip_bom(_safe_text(raw, encoding))
                if line_no < start_line:
                    continue
                if first_line == 0:
                    first_line = line_no
                if end_line_limit is not None and line_no > end_line_limit:
                    break
                if len(chunk) >= max_lines or (chunk and chunk_bytes + len(raw) > READ_LINE_BYTES):
                    next_offset = line_start
                    break
                chunk.append(decoded)
                chunk_bytes += len(raw)
                next_offset = line_start + len(raw)
        content = "".join(chunk)
        if not chunk:
            first_line = start_line
        truncated = next_offset < total_bytes and bool(chunk)
        return {
            "path": str(path),
            "content": content,
            "encoding": encoding,
            "start_line": first_line or start_line,
            "end_line": (first_line or start_line) + max(0, len(chunk) - 1),
            "total_lines": total_lines,
            "next_start_line": (first_line + len(chunk)) if truncated else None,
            "next_byte_offset": next_offset if truncated else None,
            "total_bytes": total_bytes,
            "truncated": truncated,
        }

    def _read_file(self, args: dict[str, Any], session_id: str) -> ToolOutput:
        raw_paths = as_list(args.get("Paths"))
        single = args.get("Path")
        if isinstance(single, str) and single.strip():
            raw_paths.insert(0, single)
        if not raw_paths:
            raise ToolError("INVALID_ARGUMENT", "Path or Paths is required")
        if len(raw_paths) > 20:
            raise ToolError("INVALID_ARGUMENT", "Paths supports at most 20 entries")
        files: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        next_paths: list[str] = []
        used = 0
        for index, raw in enumerate(raw_paths):
            try:
                item = self._read_one(raw, args, session_id)
            except ToolError as exc:
                errors.append({"path": raw, "code": exc.code, "error": exc.message})
                continue
            encoded = len(item["content"])
            remaining = BATCH_BUDGET_CHARS - used
            if encoded > remaining:
                if files:
                    next_paths = raw_paths[index:]
                    break
                item["content"] = item["content"][: max(0, remaining)]
                item["truncated"] = True
                item["ok"] = True
                files.append(item)
                next_paths = raw_paths[index:]
                used = BATCH_BUDGET_CHARS
                break
            item["ok"] = True
            files.append(item)
            used += encoded
            self.runtime.note_recent_file(session_id, item["path"])
        result: dict[str, Any] = {"ok": bool(files), "files": files, "errors": errors}
        if len(raw_paths) == 1:
            if errors and not files:
                return ToolOutput({"ok": False, **errors[0]}, is_error=True)
            if files:
                result.update({k: v for k, v in files[0].items() if k != "path"})
                result["path"] = files[0]["path"]
                result.pop("files", None)
        if next_paths:
            result["truncated"] = True
            result["next_paths"] = next_paths
            result["instruction"] = "Call read_file again with Paths=next_paths to continue."
        if not files and errors:
            return ToolOutput(result, is_error=True)
        return ToolOutput(result)

    def _snapshot(self, path: Path, existed: bool, after_hash: str = "") -> str | None:
        return self.runtime.history.snapshot(path, existed, after_hash)

    @staticmethod
    def _write_atomic(path: Path, data: bytes) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, path)
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    def _write_file(self, args: dict[str, Any], session_id: str, approved: bool = False) -> ToolOutput:
        raw = str(args.get("Path") or "").strip()
        if not raw:
            raise ToolError("INVALID_ARGUMENT", "Path is required")
        path = self._resolve(raw, action="edit", allow_outside=True, approved=approved, session_id=session_id)
        content = args.get("Content")
        if not isinstance(content, str):
            raise ToolError("INVALID_ARGUMENT", "Content must be a string")
        data = content.encode("utf-8")
        if len(data) > self.config.agent.max_write_bytes:
            raise ToolError("WRITE_TOO_LARGE", "Content exceeds max_write_bytes")
        overwrite = bool(args.get("Overwrite", False))
        append = bool(args.get("Append", False))
        if overwrite and append:
            raise ToolError("INVALID_ARGUMENT", "Overwrite and Append are mutually exclusive")
        exists = path.exists()
        if exists and not (overwrite or append):
            raise ToolError("FILE_EXISTS", "file exists; set Overwrite=true or Append=true")
        path.parent.mkdir(parents=True, exist_ok=True)
        snapshot = self._snapshot(path, exists)
        if append:
            with path.open("ab") as handle:
                handle.write(data)
        else:
            self._write_atomic(path, data)
        if snapshot:
            self.runtime.history.update_after_hash(snapshot, path)
        self.runtime.note_touched_file(session_id, str(path))
        result = {"ok": True, "path": str(path), "bytes": len(data), "created": not exists, "appended": append}
        if snapshot is None and exists:
            result["warning"] = "no snapshot: file is outside the workspace or larger than 10 MB"
        elif snapshot:
            result["snapshot"] = snapshot
        return ToolOutput(result)

    def _edit_file(self, args: dict[str, Any], session_id: str, approved: bool = False) -> ToolOutput:
        raw = str(args.get("Path") or "").strip()
        if not raw:
            raise ToolError("INVALID_ARGUMENT", "Path is required")
        path = self._resolve(raw, action="edit", allow_outside=True, approved=approved, session_id=session_id)
        if not path.exists() or not path.is_file():
            raise ToolError("FILE_NOT_FOUND", "file not found")
        original_bytes = path.read_bytes()
        if len(original_bytes) > self.config.agent.max_write_bytes:
            raise ToolError("WRITE_TOO_LARGE", "file exceeds max_write_bytes")
        encoding = _detect_encoding(original_bytes[:65536])
        try:
            original = original_bytes.decode(encoding)
        except UnicodeDecodeError:
            original = original_bytes.decode("utf-8", errors="replace")
        edits: list[dict[str, str]] = []
        target = args.get("Target")
        edits_raw = args.get("Edits")
        if target is not None:
            if not isinstance(target, str) or not target:
                raise ToolError("INVALID_ARGUMENT", "Target must not be empty")
            replacement = args.get("Replacement")
            if not isinstance(replacement, str):
                raise ToolError("INVALID_ARGUMENT", "Replacement must be a string")
            edits.append({"Target": target, "Replacement": replacement})
        if edits_raw is not None:
            if not isinstance(edits_raw, list) or not edits_raw:
                raise ToolError("INVALID_ARGUMENT", "Edits must be a non-empty array")
            for item in edits_raw:
                if not isinstance(item, dict) or not isinstance(item.get("Target"), str) or not isinstance(item.get("Replacement"), str):
                    raise ToolError("INVALID_ARGUMENT", "each edit needs Target and Replacement strings")
                if not item["Target"]:
                    raise ToolError("INVALID_ARGUMENT", "edit Target must not be empty")
                edits.append({"Target": item["Target"], "Replacement": item["Replacement"]})
        if not edits:
            raise ToolError("INVALID_ARGUMENT", "Target/Replacement or Edits is required")
        changed = original
        spans: list[tuple[int, int]] = []
        for edit in edits:
            needle = edit["Target"]
            positions: list[int] = []
            start = 0
            while True:
                found = changed.find(needle, start)
                if found < 0:
                    break
                positions.append(found)
                start = found + max(1, len(needle))
            if not positions:
                raise ToolError("TARGET_NOT_FOUND", "edit target was not found")
            for pos in positions:
                span = (pos, pos + len(needle))
                if any(not (span[1] <= a or span[0] >= b) for a, b in spans):
                    raise ToolError("EDIT_OVERLAP", "edit ranges overlap")
                spans.append(span)
        for edit in sorted(edits, key=lambda item: changed.find(item["Target"]), reverse=True):
            changed = changed.replace(edit["Target"], edit["Replacement"])
        new_bytes = changed.encode(encoding, errors="replace")
        if len(new_bytes) > self.config.agent.max_write_bytes:
            raise ToolError("WRITE_TOO_LARGE", "result exceeds max_write_bytes")
        if changed == original:
            return ok({"path": str(path), "changed": False})
        snapshot = self._snapshot(path, True)
        self._write_atomic(path, new_bytes)
        if snapshot:
            self.runtime.history.update_after_hash(snapshot, path)
        diff = "".join(difflib.unified_diff(original.splitlines(True), changed.splitlines(True), fromfile=str(path), tofile=str(path)))
        result: dict[str, Any] = {"ok": True, "path": str(path), "changed": True, "bytes": len(new_bytes), "encoding": encoding}
        if snapshot:
            result["snapshot"] = snapshot
        if len(diff) > MAX_SPILL_INLINE:
            spill = self.runtime.spill.write_text("edit-diff", diff, ".diff")
            result["diff_path"] = str(spill)
        else:
            result["diff"] = diff
        self.runtime.note_touched_file(session_id, str(path))
        return ToolOutput(result)

    def _find_files(self, args: dict[str, Any], session_id: str) -> ToolOutput:
        raw_root = str(args.get("Path") or self.workspace)
        root = self._resolve(raw_root, action="read", session_id=session_id)
        if not root.exists() or not root.is_dir():
            raise ToolError("DIRECTORY_NOT_FOUND", "directory not found")
        pattern = str(args.get("Pattern") or "*")
        max_results = as_int(args.get("MaxResults"), 100, minimum=1, maximum=500)
        cursor = as_int(args.get("Cursor"), 0, minimum=0)
        files = sorted(
            (
                p
                for p in self._iter_files(root, session_id)
                if fnmatch.fnmatch(p.name, pattern) or fnmatch.fnmatch(str(p.relative_to(root)).replace("\\", "/"), pattern)
            ),
            key=lambda p: str(p.relative_to(root)).lower(),
        )
        page = files[cursor : cursor + max_results]
        return ok({
            "files": [{"path": str(p), "relative_path": str(p.relative_to(root)), "name": p.name} for p in page],
            "next_cursor": cursor + len(page) if cursor + len(page) < len(files) else None,
            "total": len(files),
        })

    def _grep_search(self, args: dict[str, Any], session_id: str) -> ToolOutput:
        pattern = args.get("Pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ToolError("INVALID_ARGUMENT", "Pattern is required")
        raw_root = str(args.get("Path") or self.workspace)
        root = self._resolve(raw_root, action="read", session_id=session_id)
        if not root.exists() or not root.is_dir():
            raise ToolError("DIRECTORY_NOT_FOUND", "directory not found")
        glob = str(args.get("Glob") or "")
        case = bool(args.get("CaseSensitive", False))
        max_results = as_int(args.get("MaxResults"), 100, minimum=1, maximum=300)
        cursor = as_int(args.get("Cursor"), 0, minimum=0)
        files = [p for p in self._iter_files(root, session_id) if not glob or fnmatch.fnmatch(str(p.relative_to(root)).replace("\\", "/"), glob)]
        rg = shutil.which("rg")
        matches: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        if rg:
            command = [rg, "--json", "-n", "--no-messages", "--color", "never"]
            if not case:
                command.append("-i")
            command += ["-e", pattern, "--", str(root)]
            try:
                proc = subprocess.run(command, capture_output=True, timeout=2, creationflags=0x08000000)
                if proc.returncode not in (0, 1):
                    detail = proc.stderr.decode("utf-8", errors="replace").strip()
                    raise ToolError("INVALID_REGEX", detail or "search failed")
                skipped_paths: set[str] = set()
                for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if event.get("type") != "match":
                        continue
                    data = event.get("data") or {}
                    path_text = str((data.get("path") or {}).get("text") or "")
                    if not path_text:
                        continue
                    candidate = Path(path_text)
                    if not candidate.is_absolute():
                        candidate = root / candidate
                    candidate = self._safe_read_path(candidate, session_id)
                    if candidate is None:
                        continue
                    if glob and not fnmatch.fnmatch(str(candidate.relative_to(root)).replace("\\", "/"), glob):
                        continue
                    try:
                        if candidate.stat().st_size > MAX_SEARCH_FILE:
                            key = str(candidate)
                            if key not in skipped_paths:
                                skipped_paths.add(key)
                                skipped.append({"path": key, "reason": "file_too_large"})
                            continue
                    except OSError:
                        continue
                    matches.append({
                        "path": str(candidate),
                        "line": int(data.get("line_number") or 0),
                        "text": str((data.get("lines") or {}).get("text") or "").rstrip("\r\n"),
                    })
            except subprocess.TimeoutExpired:
                return err("SEARCH_TIMEOUT", "regex search exceeded 2 seconds")
        else:
            context = multiprocessing.get_context("spawn")
            queue = context.Queue()
            worker = context.Process(target=_python_grep_worker, args=([str(p) for p in files], pattern, case, queue), daemon=True)
            worker.start()
            worker.join(2.0)
            if worker.is_alive():
                worker.terminate()
                worker.join(1.0)
                return err("SEARCH_TIMEOUT", "regex search exceeded 2 seconds")
            try:
                kind, payload = queue.get_nowait()
            except Exception:
                kind, payload = "matches", []
            if kind == "error":
                raise ToolError("INVALID_REGEX", str(payload))
            matches.extend(payload)
        matches.sort(key=lambda item: (str(item["path"]).lower(), item["line"], item["text"]))
        page = matches[cursor : cursor + max_results]
        return ok({"matches": page, "next_cursor": cursor + len(page) if cursor + len(page) < len(matches) else None, "total": len(matches), "skipped": skipped})

    def _context(self, args: dict[str, Any], session_id: str) -> ToolOutput:
        agents_path = self.workspace / "AGENTS.md"
        if agents_path.exists():
            try:
                agents_path = self._resolve("AGENTS.md", action="read", session_id=session_id)
            except ToolError:
                agents_path = None
        else:
            agents_path = None
        agents = agents_path.read_text(encoding="utf-8", errors="replace") if agents_path and agents_path.exists() else ""
        session = self.runtime.get_session(session_id)
        task = self.runtime.tasks.active(session_id)
        return ok({
            "workspace": str(self.workspace),
            "mode": self.config.policy.mode,
            "agents_md": agents,
            "active_task": task.to_dict() if task else None,
            "recent_files": list(session.recent_files[-20:]),
        })
