from __future__ import annotations

import ast
import base64
import codecs
import contextlib
import difflib
import functools
import json
import mimetypes
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .office_readers import _read_docx_text, _read_pdf_text, _read_pptx_text, _read_xlsx_text
from .shell_pool import _kill_pid_tree
from .tool_types import ToolOutput, _encode_image_for_llm, _hidden_subprocess_kwargs

_SKIP_TREE_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache"})
_BINARY_SAMPLE_BYTES = 8192

_DECL_LINE_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:default\s+)?(?:pub(?:\([^)]*\))?\s+)?(?:public|private|protected|internal|static|async|final|abstract|override|virtual|inline|extern|\s)*"
    r"(?P<kind>class|interface|struct|enum|trait|impl|type|function|func|fn|def|namespace)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_:<>.]*)"
)
_JS_ARROW_EXPORT_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>"
)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".wmg.tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            with contextlib.suppress(OSError):
                os.fsync(handle.fileno())
        last_err: OSError | None = None
        for attempt in range(4):
            try:
                tmp.replace(path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.05 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


@functools.lru_cache(maxsize=1)
def _rg_path() -> str | None:
    return shutil.which("rg")


def _is_junction(entry: os.DirEntry[str]) -> bool:
    fn = getattr(entry, "is_junction", None)
    if callable(fn):
        try:
            return bool(fn())
        except OSError:
            return False
    if sys.platform == "win32":
        try:
            attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
            return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))
        except OSError:
            return False
    return False


def _looks_binary(sample: bytes, continuation: bytes = b"") -> bool:
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    try:
        sample.decode("utf-8")
        is_utf8 = True
    except UnicodeDecodeError as exc:
        if exc.reason == "unexpected end of data" and exc.end == len(sample) and continuation:
            lead = sample[exc.start]
            width = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
            missing = width - (len(sample) - exc.start)
            try:
                (sample[exc.start :] + continuation[:missing]).decode("utf-8")
                is_utf8 = True
            except UnicodeDecodeError:
                is_utf8 = False
        else:
            is_utf8 = False
    if is_utf8:
        ctrl = sum(1 for b in sample if b < 9 or (13 < b < 32) or b == 127)
        return (ctrl / len(sample)) > 0.25
    try:
        sample.decode("gb18030")
        ctrl = sum(1 for b in sample if b < 9 or (13 < b < 32) or b == 127)
        return (ctrl / len(sample)) > 0.25
    except UnicodeDecodeError:
        return True


def _decode_text_bytes(raw: bytes) -> tuple[str, str]:
    if raw.startswith(codecs.BOM_UTF8):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def _encode_text_preserving(text: str, detected_enc: str) -> tuple[bytes, str]:
    target_enc = "utf-8" if detected_enc == "utf-8-replace" else detected_enc
    try:
        return text.encode(target_enc), target_enc
    except (UnicodeEncodeError, LookupError):
        return text.encode("utf-8"), "utf-8"


def _extract_file_outline(path: Path, text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract structural symbols (classes/functions/headings) with line ranges for compact navigation."""
    suffix = path.suffix.lower()
    lines = text.splitlines()
    total = len(lines)

    if suffix in {".py", ".pyw"}:
        try:
            tree = ast.parse(text)
            symbols: list[dict[str, Any]] = []

            def _visit_body(body: list[ast.stmt], prefix: str = "") -> None:
                for node in body:
                    if isinstance(node, ast.ClassDef):
                        qname = f"{prefix}{node.name}"
                        doc = (ast.get_docstring(node) or "").splitlines()[:1]
                        entry: dict[str, Any] = {
                            "kind": "class",
                            "name": qname,
                            "start_line": node.lineno,
                            "end_line": getattr(node, "end_lineno", node.lineno) or node.lineno,
                        }
                        if doc and doc[0].strip():
                            entry["doc"] = doc[0].strip()[:120]
                        symbols.append(entry)
                        _visit_body(node.body, prefix=f"{qname}.")
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qname = f"{prefix}{node.name}"
                        try:
                            sig = ast.unparse(node.args)[:120]
                        except Exception:
                            sig = ""
                        doc = (ast.get_docstring(node) or "").splitlines()[:1]
                        entry = {
                            "kind": "async_def" if isinstance(node, ast.AsyncFunctionDef) else "def",
                            "name": qname,
                            "start_line": node.lineno,
                            "end_line": getattr(node, "end_lineno", node.lineno) or node.lineno,
                            "signature": f"({sig})",
                        }
                        if doc and doc[0].strip():
                            entry["doc"] = doc[0].strip()[:120]
                        symbols.append(entry)

            _visit_body(tree.body)
            return "python", symbols
        except SyntaxError:
            pass

    if suffix in {".md", ".mdx", ".markdown"}:
        headings: list[dict[str, Any]] = []
        for idx, ln in enumerate(lines, 1):
            m = _MD_HEADING_RE.match(ln)
            if m:
                headings.append({
                    "kind": f"h{len(m.group(1))}",
                    "name": m.group(2).strip()[:120],
                    "start_line": idx,
                    "end_line": total,
                    "level": len(m.group(1)),
                })
        for i, h in enumerate(headings):
            for nxt in headings[i + 1 :]:
                if nxt["level"] <= h["level"]:
                    h["end_line"] = max(h["start_line"], nxt["start_line"] - 1)
                    break
            h.pop("level", None)
        return "markdown", headings

    if suffix in {
        ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
        ".go", ".rs", ".java", ".cs", ".c", ".cc", ".cpp", ".h", ".hpp",
    }:
        decls: list[dict[str, Any]] = []
        for idx, ln in enumerate(lines, 1):
            m = _DECL_LINE_RE.match(ln) or _JS_ARROW_EXPORT_RE.match(ln)
            if m:
                indent = len(m.group("indent").replace("\t", "    "))
                kind = m.groupdict().get("kind") or "function"
                decls.append({
                    "kind": kind,
                    "name": m.group("name"),
                    "start_line": idx,
                    "end_line": total,
                    "signature": ln.strip()[:160],
                    "_indent": indent,
                })
        for i, d in enumerate(decls):
            for nxt in decls[i + 1 :]:
                if nxt["_indent"] <= d["_indent"]:
                    d["end_line"] = max(d["start_line"], nxt["start_line"] - 1)
                    break
            d.pop("_indent", None)
        return suffix.lstrip("."), decls

    return "text", []


def _apply_unified_diff_single(original_lines: list[str], hunks: list[list[str]]) -> list[str]:
    result = list(original_lines)
    offset = 0
    for hunk in hunks:
        if not hunk:
            continue
        m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", hunk[0])
        if not m:
            raise ValueError(f"Invalid hunk header: {hunk[0]}")
        old_start = int(m.group(1))
        idx = max(0, old_start - 1 + offset)

        body = hunk[1:]
        expected_old = [ln[1:] for ln in body if ln.startswith((" ", "-"))]
        replacement = [ln[1:] for ln in body if ln.startswith((" ", "+"))]

        match_pos = None
        if expected_old:
            for delta in [0, *range(1, 12), *range(-1, -12, -1)]:
                cand = idx + delta
                if cand < 0 or cand + len(expected_old) > len(result):
                    continue
                if [x.rstrip("\r\n") for x in result[cand : cand + len(expected_old)]] == [
                    x.rstrip("\r\n") for x in expected_old
                ]:
                    match_pos = cand
                    break
            if match_pos is None:
                raise ValueError(f"Patch hunk context mismatch near line {old_start}")
        else:
            match_pos = min(idx, len(result))

        eol = "\r\n" if any(x.endswith("\r\n") for x in original_lines) else "\n"
        new_slice = [ln.rstrip("\r\n") + eol for ln in replacement]
        result[match_pos : match_pos + len(expected_old)] = new_slice
        offset += len(new_slice) - len(expected_old)
    return result


class FileToolsMixin:
    """Filesystem, Office/PDF reading, ripgrep search, image viewing, and Git checkpoint tools."""

    _policy: Any
    _tcfg: Any
    _read_fanout_pool: ThreadPoolExecutor

    def is_tool_enabled(self, tool_name: str) -> bool:  # pragma: no cover - provided by BuiltinToolset
        raise NotImplementedError

    def _resolve(self, raw_path: str) -> Path:
        _, resolved = self._policy.resolve_tool_paths(raw_path)
        return resolved

    def _read_single_file(
        self,
        raw_path: str,
        start_line: int | None,
        end_line: int | None,
        char_offset: int | None = None,
        max_chars: int | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any]:
        path = self._resolve(raw_path)
        if not path.exists():
            return {"ok": False, "path": str(path), "error": f"File not found: {path}"}
        if path.is_dir():
            return {"ok": False, "path": str(path), "error": f"Path is a directory (use file_list): {path}"}

        size = path.stat().st_size
        suffix = path.suffix.lower()

        if suffix == ".pdf":
            try:
                return _read_pdf_text(path)
            except Exception as exc:
                return {"ok": False, "path": str(path), "error": f"Failed to read PDF: {exc}"}

        if suffix == ".docx":
            try:
                return _read_docx_text(path)
            except Exception as exc:
                return {"ok": False, "path": str(path), "error": f"Failed to read DOCX: {exc}"}

        if suffix == ".xlsx":
            try:
                return _read_xlsx_text(path)
            except Exception as exc:
                return {"ok": False, "path": str(path), "error": f"Failed to read XLSX: {exc}"}

        if suffix == ".pptx":
            try:
                return _read_pptx_text(path)
            except Exception as exc:
                return {"ok": False, "path": str(path), "error": f"Failed to read PPTX: {exc}"}

        if suffix in {".doc", ".xls", ".ppt"}:
            return {
                "ok": False,
                "path": str(path),
                "binary": True,
                "format": suffix.lstrip("."),
                "size": size,
                "error": (
                    f"Legacy binary Office format ({suffix}) is not directly supported by file_read. "
                    "Convert it to .docx/.xlsx/.pptx or inspect it via run_python."
                ),
            }

        with path.open("rb") as fh:
            probe = fh.read(_BINARY_SAMPLE_BYTES + 3)
            sample = probe[:_BINARY_SAMPLE_BYTES]
            continuation = probe[_BINARY_SAMPLE_BYTES:]
            if _looks_binary(sample, continuation=continuation):
                return {
                    "ok": False,
                    "path": str(path),
                    "binary": True,
                    "size": size,
                    "error": "Binary file cannot be read as text (use image_view for images).",
                }

        if char_offset is not None or max_chars is not None:
            offset = max(0, char_offset or 0)
            limit_chars = max(1, min(max_chars or 4000, 60_000))
            skipped = 0
            chunk_parts: list[str] = []
            remaining = limit_chars
            has_more = False
            with path.open("r", encoding="utf-8", errors="replace") as tf:
                while skipped < offset:
                    step = min(65_536, offset - skipped)
                    buf = tf.read(step)
                    if not buf:
                        break
                    skipped += len(buf)
                while remaining > 0:
                    buf = tf.read(min(65_536, remaining))
                    if not buf:
                        break
                    chunk_parts.append(buf)
                    remaining -= len(buf)
                has_more = bool(tf.read(1))
            chunk = "".join(chunk_parts)
            return {
                "ok": True,
                "path": str(path),
                "size": size,
                "unit": "chars",
                "char_offset": offset,
                "returned_chars": len(chunk),
                "has_more": has_more,
                "next_char_offset": offset + len(chunk) if has_more else None,
                "content": chunk,
            }

        if size > self._tcfg.max_file_read_bytes and (start_line is not None or end_line is not None):
            start = max(1, start_line or 1)
            end = max(start, end_line or (start + 400))
            selected: list[str] = []
            bytes_acc = 0
            with path.open("r", encoding="utf-8", errors="replace") as tf:
                for idx, line in enumerate(tf, 1):
                    if idx < start:
                        continue
                    if idx > end:
                        break
                    chunk = f"{idx}: {line.rstrip()}"
                    bytes_acc += len(chunk.encode("utf-8"))
                    if bytes_acc > self._tcfg.max_file_read_bytes:
                        break
                    selected.append(chunk)
            return {
                "ok": True,
                "path": str(path),
                "size": size,
                "range": [start, start + len(selected) - 1] if selected else [start, start - 1],
                "streamed_large_file": True,
                "content": "\n".join(selected),
            }

        with path.open("rb") as fh:
            raw = fh.read(self._tcfg.max_file_read_bytes + 1)

        truncated = len(raw) > self._tcfg.max_file_read_bytes
        if truncated:
            raw = raw[: self._tcfg.max_file_read_bytes]
        truncated_bytes = max(0, size - len(raw))

        text, enc = _decode_text_bytes(raw)
        lines = text.splitlines()
        total_lines = len(lines)
        matched_symbol: str | None = None
        if symbol and start_line is None and end_line is None:
            sym_query = symbol.strip()
            _, outline = _extract_file_outline(path, text)
            hit = next((s for s in outline if s["name"] == sym_query), None)
            if hit is None:
                q_low = sym_query.casefold()
                hit = next(
                    (s for s in outline if s["name"].casefold() == q_low or s["name"].casefold().endswith(f".{q_low}")),
                    None,
                )
            if hit is None:
                return {
                    "ok": False,
                    "path": str(path),
                    "error": f"Symbol {sym_query!r} not found." + next(
                        (f" Try {name}." for name in ("file_outline", "file_grep", "file_read")
                         if self.is_tool_enabled(name)), ""
                    ),
                }
            start_line = int(hit["start_line"])
            end_line = int(hit["end_line"])
            matched_symbol = str(hit["name"])

        start = max(1, start_line or 1)
        end = min(total_lines, max(start, end_line or total_lines)) if total_lines > 0 else 0
        numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1)) if total_lines else ""

        result_dict: dict[str, Any] = {
            "ok": True,
            "path": str(path),
            "encoding": enc,
            "size": size,
            "total_lines": total_lines,
            "range": [start, end],
            "truncated": truncated,
            "truncated_bytes": truncated_bytes,
            "content": numbered,
        }
        if matched_symbol is not None:
            result_dict["symbol"] = matched_symbol
        return result_dict

    def _file_outline(self, args: dict[str, Any]) -> ToolOutput:
        path = self._resolve(str(args.get("path") or ""))
        if not path.exists():
            return ToolOutput({"ok": False, "path": str(path), "error": f"File not found: {path}"}, is_error=True)
        if path.is_dir():
            return ToolOutput({"ok": False, "path": str(path), "error": f"Path is a directory: {path}"}, is_error=True)
        with path.open("rb") as fh:
            raw = fh.read(self._tcfg.max_file_read_bytes)
        if _looks_binary(raw[:_BINARY_SAMPLE_BYTES], raw[_BINARY_SAMPLE_BYTES : _BINARY_SAMPLE_BYTES + 3]):
            return ToolOutput({"ok": False, "path": str(path), "error": "Binary file cannot be outlined"}, is_error=True)
        text, _ = _decode_text_bytes(raw)
        lines = text.splitlines()
        lang, symbols = _extract_file_outline(path, text)
        if symbols:
            return ToolOutput({
                "ok": True,
                "path": str(path),
                "language": lang,
                "total_lines": len(lines),
                "symbol_count": len(symbols),
                "symbols": symbols,
            })
        preview = "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines[:30], 1))
        return ToolOutput({
            "ok": True,
            "path": str(path),
            "language": lang,
            "total_lines": len(lines),
            "symbol_count": 0,
            "preview_head": preview,
        })

    def _file_read(self, args: dict[str, Any]) -> ToolOutput:
        raw_paths = args.get("paths")
        raw_path = args.get("path")
        symbol = str(args.get("symbol") or "").strip() or None
        start_line = int(args["start_line"]) if args.get("start_line") is not None else None
        end_line = int(args["end_line"]) if args.get("end_line") is not None else None
        char_offset = int(args["char_offset"]) if args.get("char_offset") is not None else None
        max_chars = int(args["max_chars"]) if args.get("max_chars") is not None else None

        batch: list[str] | None = None
        if isinstance(raw_paths, list) and raw_paths:
            batch = [str(p) for p in raw_paths[:20]]
        elif isinstance(raw_path, list) and raw_path:
            batch = [str(p) for p in raw_path[:20]]

        if batch is not None:
            if len(batch) > 1:
                items = list(
                    self._read_fanout_pool.map(
                        lambda p: self._read_single_file(p, start_line, end_line, char_offset, max_chars, symbol),
                        batch,
                    )
                )
            else:
                items = [self._read_single_file(batch[0], start_line, end_line, char_offset, max_chars, symbol)]
            any_ok = any(item.get("ok") for item in items)
            return ToolOutput({"ok": any_ok, "count": len(items), "files": items}, is_error=not any_ok)

        res = self._read_single_file(str(raw_path or ""), start_line, end_line, char_offset, max_chars, symbol)
        return ToolOutput(res, is_error=not bool(res.get("ok")))

    def _file_write(self, args: dict[str, Any]) -> ToolOutput:
        path = self._resolve(str(args.get("path") or ""))
        overwrite = bool(args.get("overwrite", True))
        if path.exists() and not overwrite:
            return ToolOutput({"ok": False, "error": f"File already exists and overwrite=False: {path}"}, is_error=True)

        content = str(args.get("content") or "")
        encoding = str(args.get("encoding") or "utf-8")
        if encoding == "base64":
            data = base64.b64decode(content, validate=True)
        else:
            data = content.encode("utf-8")

        if len(data) > self._tcfg.max_file_write_bytes:
            return ToolOutput({"ok": False, "error": f"Write payload too large ({len(data)} bytes)"}, is_error=True)

        _atomic_write_bytes(path, data)
        return ToolOutput({"ok": True, "path": str(path), "bytes_written": len(data)})

    def _file_edit(self, args: dict[str, Any]) -> ToolOutput:
        path = self._resolve(str(args.get("path") or ""))
        if not path.exists() or not path.is_file():
            return ToolOutput({"ok": False, "error": f"File not found: {path}"}, is_error=True)

        raw = path.read_bytes()
        original, detected_enc = _decode_text_bytes(raw)
        has_crlf = "\r\n" in original
        pure_crlf = has_crlf and ("\n" not in original.replace("\r\n", ""))
        edits = args.get("edits") or []
        if not isinstance(edits, list) or not edits:
            return ToolOutput({"ok": False, "error": "edits list is required"}, is_error=True)

        working = original
        used_lf_normalization = False
        applied = 0

        for item in edits:
            old_text = str(item.get("old_text") if "old_text" in item else item.get("old") or "")
            new_text = str(item.get("new_text") if "new_text" in item else item.get("new") or "")
            replace_all = bool(item.get("replace_all", False))
            if not old_text:
                return ToolOutput({"ok": False, "error": "old_text cannot be empty"}, is_error=True)

            occurrences = working.count(old_text)
            if occurrences == 0 and has_crlf and not used_lf_normalization:
                lf_working = working.replace("\r\n", "\n")
                lf_old = old_text.replace("\r\n", "\n")
                if lf_working.count(lf_old) > 0:
                    working = lf_working
                    old_text = lf_old
                    new_text = new_text.replace("\r\n", "\n")
                    used_lf_normalization = True
                    occurrences = working.count(old_text)
            elif used_lf_normalization:
                old_text = old_text.replace("\r\n", "\n")
                new_text = new_text.replace("\r\n", "\n")
                occurrences = working.count(old_text)

            if occurrences == 0:
                return ToolOutput({"ok": False, "error": f"old_text not found in {path}: {old_text[:80]!r}"}, is_error=True)
            if occurrences > 1 and not replace_all:
                return ToolOutput(
                    {"ok": False, "error": f"old_text matched {occurrences} times; set replace_all=true or add more context."},
                    is_error=True,
                )
            working = working.replace(old_text, new_text) if replace_all else working.replace(old_text, new_text, 1)
            applied += occurrences if replace_all else 1

        if pure_crlf:
            final_text = working.replace("\r\n", "\n").replace("\n", "\r\n")
        elif has_crlf and used_lf_normalization:
            final_text = working.replace("\n", "\r\n")
        else:
            final_text = working
        encoded_bytes, written_enc = _encode_text_preserving(final_text, detected_enc)
        _atomic_write_bytes(path, encoded_bytes)

        orig_lines = original.splitlines()
        new_lines = final_text.splitlines()
        matcher = difflib.SequenceMatcher(a=orig_lines, b=new_lines, autojunk=False)
        changes: list[dict[str, Any]] = []
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            ctx_start = max(0, j1 - 2)
            ctx_end = min(len(new_lines), j2 + 2)
            snippet_lines = [f"{ln_no}: {new_lines[ln_no - 1]}" for ln_no in range(ctx_start + 1, ctx_end + 1)]
            changes.append({
                "line_start": j1 + 1,
                "line_end": max(j1 + 1, j2),
                "added": j2 - j1,
                "removed": i2 - i1,
                "snippet": "\n".join(snippet_lines)[:600],
            })
            if len(changes) >= 12:
                break

        payload: dict[str, Any] = {
            "ok": True,
            "path": str(path),
            "encoding": written_enc,
            "replacements": applied,
            "changes": changes,
        }
        if bool(args.get("return_diff", False)):
            diff = "".join(
                difflib.unified_diff(
                    original.splitlines(keepends=True),
                    final_text.splitlines(keepends=True),
                    fromfile=f"a/{path.name}",
                    tofile=f"b/{path.name}",
                    n=2,
                )
            )
            payload["diff"] = diff[:8000]
        return ToolOutput(payload)

    def _file_patch(self, args: dict[str, Any]) -> ToolOutput:
        cwd = self._resolve(str(args.get("cwd") or "."))
        patch_text = str(args.get("patch") or "")
        if not patch_text.strip():
            return ToolOutput({"ok": False, "error": "patch text is empty"}, is_error=True)

        lines = patch_text.splitlines(keepends=True)
        files_hunks: list[tuple[str, list[list[str]]]] = []
        current_target: str | None = None
        current_hunks: list[list[str]] = []
        active_hunk: list[str] | None = None

        for line in lines:
            if line.startswith("--- "):
                if current_target is not None:
                    if active_hunk:
                        current_hunks.append(active_hunk)
                    files_hunks.append((current_target, current_hunks))
                current_target = None
                current_hunks = []
                active_hunk = None
            elif line.startswith("+++ "):
                raw_t = line[4:].strip().split("\t")[0].strip().strip('"')
                if raw_t.startswith(("b/", "a/")):
                    raw_t = raw_t[2:]
                current_target = raw_t
            elif line.startswith("@@ "):
                if active_hunk:
                    current_hunks.append(active_hunk)
                active_hunk = [line]
            elif active_hunk is not None and line.startswith((" ", "+", "-", "\\")):
                if not line.startswith("\\"):
                    active_hunk.append(line)

        if current_target is not None:
            if active_hunk:
                current_hunks.append(active_hunk)
            files_hunks.append((current_target, current_hunks))

        if not files_hunks:
            return ToolOutput({"ok": False, "error": "No valid unified diff file headers found"}, is_error=True)

        # Phase 1: pre-validate & apply every target file in memory before touching disk
        staged_lines: dict[Path, list[str]] = {}
        orig_snapshot: dict[Path, list[str]] = {}
        orig_encodings: dict[Path, str] = {}
        staged_order: list[Path] = []
        for rel_target, hunks in files_hunks:
            if rel_target in {"/dev/null", "dev/null"}:
                continue
            _, target_path = self._policy.resolve_tool_paths(rel_target, base=cwd)
            if target_path in staged_lines:
                orig_lines = staged_lines[target_path]
            else:
                if target_path.exists():
                    decoded_txt, detected_enc = _decode_text_bytes(target_path.read_bytes())
                    orig_lines = decoded_txt.splitlines(keepends=True)
                    orig_encodings[target_path] = detected_enc
                else:
                    orig_lines = []
                    orig_encodings[target_path] = "utf-8"
                orig_snapshot[target_path] = list(orig_lines)
                staged_order.append(target_path)
            try:
                new_lines = _apply_unified_diff_single(orig_lines, hunks)
            except Exception as exc:
                return ToolOutput(
                    {
                        "ok": False,
                        "error": f"Patch pre-validation failed for {target_path} (no files modified): {exc}",
                    },
                    is_error=True,
                )
            staged_lines[target_path] = new_lines

        staged_payloads: list[tuple[Path, bytes]] = []
        for target_path in staged_order:
            raw_bytes, _ = _encode_text_preserving(
                "".join(staged_lines[target_path]),
                orig_encodings.get(target_path, "utf-8"),
            )
            if len(raw_bytes) > self._tcfg.max_file_write_bytes:
                return ToolOutput(
                    {
                        "ok": False,
                        "error": f"Patched file exceeds max_file_write_bytes ({len(raw_bytes)} bytes): {target_path}",
                    },
                    is_error=True,
                )
            staged_payloads.append((target_path, raw_bytes))

        # Phase 2: commit all validated targets atomically
        touched: list[str] = []
        stats: list[dict[str, Any]] = []
        diff_chunks: list[str] = []
        want_diff = bool(args.get("return_diff", False))
        for target_path, raw_bytes in staged_payloads:
            _atomic_write_bytes(target_path, raw_bytes)
            touched.append(str(target_path))
            before = orig_snapshot.get(target_path, [])
            after = staged_lines[target_path]
            added = 0
            removed = 0
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
                if tag in {"replace", "insert"}:
                    added += j2 - j1
                if tag in {"replace", "delete"}:
                    removed += i2 - i1
            stats.append({"path": str(target_path), "added": added, "removed": removed})
            if want_diff:
                diff_chunks.append(
                    "".join(
                        difflib.unified_diff(
                            before,
                            after,
                            fromfile=f"a/{target_path.name}",
                            tofile=f"b/{target_path.name}",
                            n=2,
                        )
                    )
                )

        res_payload: dict[str, Any] = {"ok": True, "patched_files": touched, "stats": stats}
        if want_diff:
            res_payload["diff"] = "".join(diff_chunks)[:8000]
        return ToolOutput(res_payload)

    def _file_delete(self, args: dict[str, Any]) -> ToolOutput:
        lexical, _ = self._policy.resolve_tool_paths(str(args.get("path") or ""))
        recursive = bool(args.get("recursive", False))
        if not os.path.lexists(lexical):
            return ToolOutput({"ok": False, "error": f"Path not found: {lexical}"}, is_error=True)
        if lexical.is_symlink():
            lexical.unlink()
            return ToolOutput({"ok": True, "deleted": str(lexical), "kind": "symlink"})
        if lexical.is_dir():
            if recursive:
                shutil.rmtree(lexical)
            else:
                lexical.rmdir()
            return ToolOutput({"ok": True, "deleted": str(lexical), "kind": "directory"})
        lexical.unlink()
        return ToolOutput({"ok": True, "deleted": str(lexical), "kind": "file"})

    def _entry_forbidden(self, entry: os.DirEntry[str], parent_safe: bool) -> bool:
        if parent_safe and not entry.is_symlink() and not _is_junction(entry):
            return self._policy.forbidden_reason_lexical(entry.path) is not None
        return self._policy.is_forbidden_path(entry.path)

    def _file_list(self, args: dict[str, Any]) -> ToolOutput:
        root = self._resolve(str(args.get("path") or "."))
        recursive = bool(args.get("recursive", False))
        max_entries = max(1, min(int(args.get("max_entries") or 200), 1000))
        if not root.exists():
            return ToolOutput({"ok": False, "error": f"Directory not found: {root}"}, is_error=True)

        root_safe = not self._policy.is_forbidden_path(str(root))
        if not root_safe:
            return ToolOutput({"ok": False, "error": f"Forbidden path: {root}"}, is_error=True)

        entries: list[dict[str, Any]] = []
        truncated = False

        def scan(directory: Path, depth: int, parent_safe: bool) -> None:
            nonlocal truncated
            try:
                with os.scandir(directory) as it:
                    for entry in it:
                        if len(entries) >= max_entries:
                            truncated = True
                            return
                        if self._entry_forbidden(entry, parent_safe):
                            continue
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        entries.append({
                            "name": entry.name,
                            "path": entry.path,
                            "type": "dir" if is_dir else "file",
                            "size": None if is_dir else st.st_size,
                        })
                        if recursive and is_dir and depth < 5 and entry.name.casefold() not in _SKIP_TREE_DIRS:
                            child_safe = parent_safe and not entry.is_symlink() and not _is_junction(entry)
                            scan(Path(entry.path), depth + 1, child_safe)
            except OSError:
                return

        scan(root, 0, True)
        return ToolOutput({"ok": True, "path": str(root), "count": len(entries), "truncated": truncated, "entries": entries})

    def _file_tree(self, args: dict[str, Any]) -> ToolOutput:
        root = self._resolve(str(args.get("cwd") or "."))
        max_depth = max(1, min(int(args.get("depth") or 3), 8))
        max_entries = max(1, min(int(args.get("max_entries") or 300), 1000))
        if not root.exists():
            return ToolOutput({"ok": False, "error": f"Directory not found: {root}"}, is_error=True)
        if self._policy.is_forbidden_path(str(root)):
            return ToolOutput({"ok": False, "error": f"Forbidden path: {root}"}, is_error=True)

        out_lines = [str(root)]
        count = 0

        def walk(directory: Path, prefix: str, depth: int, parent_safe: bool) -> None:
            nonlocal count
            if depth > max_depth or count >= max_entries:
                return
            try:
                with os.scandir(directory) as it:
                    items = sorted(it, key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.casefold()))
            except OSError:
                return
            visible = [
                e for e in items
                if not self._entry_forbidden(e, parent_safe)
                and not (e.is_dir(follow_symlinks=False) and e.name.casefold() in _SKIP_TREE_DIRS)
            ]
            for idx, entry in enumerate(visible):
                if count >= max_entries:
                    out_lines.append(f"{prefix}... (truncated at {max_entries} entries)")
                    return
                count += 1
                is_last = idx == len(visible) - 1
                branch = "└── " if is_last else "├── "
                is_dir = entry.is_dir(follow_symlinks=False)
                out_lines.append(f"{prefix}{branch}{entry.name}{'/' if is_dir else ''}")
                if is_dir and depth < max_depth:
                    child_safe = parent_safe and not entry.is_symlink() and not _is_junction(entry)
                    walk(Path(entry.path), prefix + ("    " if is_last else "│   "), depth + 1, child_safe)

        walk(root, "", 1, True)
        return ToolOutput({"ok": True, "path": str(root), "tree": "\n".join(out_lines)})

    def _file_grep(self, args: dict[str, Any]) -> ToolOutput:
        query = str(args.get("query") or "")
        if not query:
            return ToolOutput({"ok": False, "error": "query is required"}, is_error=True)
        root = self._resolve(str(args.get("cwd") or "."))
        if not root.exists():
            return ToolOutput({"ok": False, "error": f"Path not found: {root}"}, is_error=True)
        if self._policy.is_forbidden_path(str(root)):
            return ToolOutput({"ok": False, "error": f"Forbidden path: {root}"}, is_error=True)
        max_results = max(1, min(int(args.get("max_results") or 100), 300))
        use_regex = bool(args.get("regex", True))
        case_sensitive = bool(args.get("case_sensitive", False))
        glob_pat = args.get("glob")
        context_lines = max(0, min(int(args.get("context") or 0), 3))
        files_only = bool(args.get("files_only", False))
        flat = bool(args.get("flat", False))
        group_by_file = self._tcfg.grep_group_by_file and not flat

        rg_bin = _rg_path()
        truncated = False

        if rg_bin:
            if files_only:
                cmd = [rg_bin, "--files-with-matches", "--color", "never", "--max-filesize", "5M"]
            else:
                cmd = [
                    rg_bin,
                    "--json",
                    "--max-count", "20",
                    "--max-columns", "400",
                    "--max-columns-preview",
                    "--max-filesize", "5M",
                ]
                if context_lines > 0:
                    cmd.extend(["-C", str(context_lines)])
            if not use_regex:
                cmd.append("--fixed-strings")
            if not case_sensitive:
                cmd.append("--ignore-case")
            if glob_pat:
                cmd.extend(["--glob", str(glob_pat)])
            cmd.extend(["--", query, str(root)])

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                **_hidden_subprocess_kwargs(),
            )
            deadline = time.monotonic() + 15.0
            timed_out_flag = threading.Event()

            def _kill_on_deadline() -> None:
                timed_out_flag.set()
                _kill_pid_tree(proc.pid, proc)

            watchdog = threading.Timer(15.0, _kill_on_deadline)
            watchdog.daemon = True
            watchdog.start()

            matched_files: list[str] = []
            flat_matches: list[dict[str, Any]] = []
            grouped_hits: dict[str, list[list[Any]]] = {}
            match_count = 0

            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if time.monotonic() > deadline:
                        truncated = True
                        _kill_pid_tree(proc.pid, proc)
                        break
                    if files_only:
                        fpath = raw_line.decode("utf-8", errors="replace").strip()
                        if not fpath:
                            continue
                        if self._policy.forbidden_reason_lexical(fpath) is not None:
                            continue
                        matched_files.append(fpath)
                        if len(matched_files) >= max_results:
                            truncated = True
                            _kill_pid_tree(proc.pid, proc)
                            break
                        continue

                    try:
                        ev = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    ev_type = ev.get("type")
                    if ev_type not in {"match", "context"}:
                        continue
                    data = ev.get("data") or {}
                    fpath = (data.get("path") or {}).get("text") or ""
                    if not fpath or self._policy.forbidden_reason_lexical(fpath) is not None:
                        continue
                    lno = int(data.get("line_number") or 0)
                    text = ((data.get("lines") or {}).get("text") or "").rstrip("\r\n")[:400]

                    if ev_type == "match":
                        match_count += 1
                        if group_by_file:
                            entry_hit: list[Any] = [lno, text] if context_lines == 0 else [lno, text, "match"]
                            grouped_hits.setdefault(fpath, []).append(entry_hit)
                        else:
                            flat_matches.append({"path": fpath, "line": lno, "text": text})
                        if match_count >= max_results:
                            truncated = True
                            _kill_pid_tree(proc.pid, proc)
                            break
                    elif context_lines > 0:
                        if group_by_file:
                            grouped_hits.setdefault(fpath, []).append([lno, text, "ctx"])
                        else:
                            flat_matches.append({"path": fpath, "line": lno, "text": text, "context": True})
            finally:
                watchdog.cancel()
                if proc.stdout is not None:
                    with contextlib.suppress(Exception):
                        proc.stdout.close()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=3)

            if timed_out_flag.is_set():
                truncated = True

            if files_only:
                return ToolOutput({
                    "ok": True,
                    "engine": "ripgrep",
                    "count": len(matched_files),
                    "truncated": truncated,
                    "files": matched_files,
                })
            if group_by_file:
                files_out = [{"path": p, "hits": hits} for p, hits in grouped_hits.items()]
                return ToolOutput({
                    "ok": True,
                    "engine": "ripgrep",
                    "count": match_count,
                    "file_count": len(files_out),
                    "truncated": truncated,
                    "files": files_out,
                })
            return ToolOutput({
                "ok": True,
                "engine": "ripgrep",
                "count": match_count,
                "truncated": truncated,
                "matches": flat_matches,
            })

        # Pure-Python fallback when ripgrep is not installed
        flags = 0 if case_sensitive else re.IGNORECASE
        pat = re.compile(query if use_regex else re.escape(query), flags)
        deadline = time.monotonic() + 8.0
        matched_files_py: list[str] = []
        flat_matches_py: list[dict[str, Any]] = []
        grouped_hits_py: dict[str, list[list[Any]]] = {}
        match_count_py = 0

        def _scan_file(fpath: Path) -> None:
            nonlocal match_count_py, truncated
            try:
                if fpath.stat().st_size > 1_500_000:
                    return
                raw = fpath.read_bytes()
                if _looks_binary(raw[:_BINARY_SAMPLE_BYTES], raw[_BINARY_SAMPLE_BYTES : _BINARY_SAMPLE_BYTES + 3]):
                    return
                txt, _ = _decode_text_bytes(raw)
            except OSError:
                return
            lines_list = txt.splitlines()
            path_str = str(fpath)
            for idx, ln in enumerate(lines_list, 1):
                if pat.search(ln):
                    if files_only:
                        matched_files_py.append(path_str)
                        if len(matched_files_py) >= max_results:
                            truncated = True
                        return
                    match_count_py += 1
                    if group_by_file:
                        grouped_hits_py.setdefault(path_str, []).append([idx, ln[:400]])
                    else:
                        flat_matches_py.append({"path": path_str, "line": idx, "text": ln[:400]})
                    if match_count_py >= max_results:
                        truncated = True
                        return

        def walk(directory: Path, depth: int, parent_safe: bool) -> None:
            nonlocal truncated
            limit_hit = (len(matched_files_py) if files_only else match_count_py) >= max_results
            if depth > 6 or limit_hit or time.monotonic() > deadline:
                if time.monotonic() > deadline:
                    truncated = True
                return
            try:
                with os.scandir(directory) as it:
                    for entry in it:
                        limit_hit = (len(matched_files_py) if files_only else match_count_py) >= max_results
                        if limit_hit or time.monotonic() > deadline:
                            truncated = True
                            return
                        if self._entry_forbidden(entry, parent_safe):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name.casefold() not in _SKIP_TREE_DIRS:
                                child_safe = parent_safe and not entry.is_symlink() and not _is_junction(entry)
                                walk(Path(entry.path), depth + 1, child_safe)
                            continue
                        if glob_pat and not Path(entry.name).match(str(glob_pat)):
                            continue
                        _scan_file(Path(entry.path))
            except OSError:
                return

        if root.is_file():
            _scan_file(root)
        else:
            walk(root, 0, True)

        if files_only:
            return ToolOutput({
                "ok": True,
                "engine": "python",
                "count": len(matched_files_py),
                "truncated": truncated,
                "files": matched_files_py,
            })
        if group_by_file:
            files_out = [{"path": p, "hits": hits} for p, hits in grouped_hits_py.items()]
            return ToolOutput({
                "ok": True,
                "engine": "python",
                "count": match_count_py,
                "file_count": len(files_out),
                "truncated": truncated,
                "files": files_out,
            })
        return ToolOutput({
            "ok": True,
            "engine": "python",
            "count": match_count_py,
            "truncated": truncated,
            "matches": flat_matches_py,
        })

    def _image_view(self, args: dict[str, Any]) -> ToolOutput:
        path = self._resolve(str(args.get("path") or ""))
        if not path.exists() or not path.is_file():
            return ToolOutput({"ok": False, "error": f"Image not found: {path}"}, is_error=True)

        icfg = self._tcfg.image
        want_original = bool(args.get("original", False))
        file_size = path.stat().st_size
        mime, _ = mimetypes.guess_type(str(path))
        if not mime or not mime.startswith("image/"):
            mime = "image/png"

        if want_original:
            raw = path.read_bytes()
            if len(raw) > 15_000_000:
                raw, mime = _encode_image_for_llm(raw, max_side=1920, fmt="png", quality=icfg.quality)
            return ToolOutput(
                data={"ok": True, "path": str(path), "mime_type": mime, "bytes": len(raw), "original": True},
                images=[(raw, mime)],
            )

        try:
            from PIL import Image

            with Image.open(path) as img:
                fmt_upper = (img.format or "").upper()
                if (
                    file_size <= icfg.passthrough_max_bytes
                    and max(img.size) <= icfg.max_side
                    and fmt_upper in {"PNG", "JPEG", "WEBP"}
                ):
                    raw = path.read_bytes()
                    mime_map = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
                    mime = mime_map[fmt_upper]
                else:
                    raw, mime = _encode_image_for_llm(
                        img,
                        max_side=icfg.max_side,
                        fmt=icfg.format,
                        quality=icfg.quality,
                    )
        except Exception:
            raw = path.read_bytes()

        return ToolOutput(
            data={"ok": True, "path": str(path), "mime_type": mime, "bytes": len(raw)},
            images=[(raw, mime)],
        )

    def _git_checkpoint(self, args: dict[str, Any]) -> ToolOutput:
        cwd = self._resolve(str(args.get("cwd") or "."))
        label = str(args.get("label") or "").strip()
        git_bin = shutil.which("git")
        if not git_bin:
            return ToolOutput({"ok": False, "error": "git is not installed in PATH"}, is_error=True)
        if not cwd.exists():
            return ToolOutput({"ok": False, "error": f"Directory not found: {cwd}"}, is_error=True)

        def _git(*git_args: str) -> tuple[int, str, str]:
            proc = subprocess.run(
                [git_bin, *git_args],
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
                **_hidden_subprocess_kwargs(),
            )
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

        rc, is_wt, err = _git("rev-parse", "--is-inside-work-tree")
        if rc != 0 or is_wt != "true":
            return ToolOutput({"ok": False, "error": f"Not a Git repository: {cwd} ({err})"}, is_error=True)

        _, branch, _ = _git("rev-parse", "--abbrev-ref", "HEAD")
        rc_head, head_sha, _ = _git("rev-parse", "HEAD")
        _, status_short, _ = _git("status", "--short")
        untracked = [ln[3:] for ln in status_short.splitlines() if ln.startswith("?? ")]

        if rc_head != 0:
            return ToolOutput({
                "ok": True,
                "cwd": str(cwd),
                "branch": branch,
                "head": None,
                "snapshot_sha": None,
                "untracked_files": untracked[:30],
                "note": "Repository has no commits yet; commit once to enable git stash checkpoints.",
            })

        msg = f"win-mcp-guard checkpoint{': ' + label if label else ''}"
        rc_st, snap_sha, st_err = _git("stash", "create", msg)
        if rc_st != 0:
            return ToolOutput({"ok": False, "error": f"git stash create failed: {st_err}"}, is_error=True)

        has_tracked_changes = bool(snap_sha)
        return ToolOutput({
            "ok": True,
            "cwd": str(cwd),
            "branch": branch,
            "head": head_sha,
            "has_tracked_changes": has_tracked_changes,
            "snapshot_sha": snap_sha or head_sha,
            "untracked_count": len(untracked),
            "restore_hint": (
                f"git checkout {snap_sha} -- ." if has_tracked_changes else f"git checkout {head_sha} -- ."
            ),
            "note": (
                "Non-destructive snapshot created without altering working tree or commit history."
                if has_tracked_changes
                else "Working tree matches HEAD cleanly; HEAD SHA recorded as checkpoint."
            ),
        })
