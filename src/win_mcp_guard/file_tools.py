from __future__ import annotations

import ast
import base64
import codecs
import contextlib
import difflib
import functools
import hashlib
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
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .json_fast import loads as _loads_json
from .office_readers import _read_docx_text, _read_pdf_text, _read_pptx_text, _read_xlsx_text
from .policy import parse_patch_header_path, parse_unified_diff_files
from .shell_pool import _kill_pid_tree
from .tool_types import (
    CURRENT_SESSION_WORKSPACE,
    ToolOutput,
    _clean_subprocess_env,
    _encode_image_for_llm,
    _hidden_subprocess_kwargs,
)

_SKIP_TREE_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache"})
_BINARY_SAMPLE_BYTES = 8192
_PATH_LOCK_STRIPES = tuple(threading.Lock() for _ in range(256))


@contextlib.contextmanager
def _acquire_path_locks(paths: Iterable[Path]) -> Iterator[None]:
    """Acquire striped locks for target paths in deterministic sorted order (deadlock-free)."""
    stripes = sorted({
        hash(os.path.normcase(os.path.normpath(str(p)))) & 0xFF
        for p in paths
    })
    acquired: list[threading.Lock] = []
    try:
        for idx in stripes:
            lk = _PATH_LOCK_STRIPES[idx]
            lk.acquire()
            acquired.append(lk)
        yield
    finally:
        for lk in reversed(acquired):
            lk.release()


def _line_char_spans(text: str) -> list[tuple[int, int, str]]:
    """Return list of (start_offset, end_offset, raw_line_with_ending) for each line."""
    spans: list[tuple[int, int, str]] = []
    pos = 0
    for ln in text.splitlines(keepends=True):
        end = pos + len(ln)
        spans.append((pos, end, ln))
        pos = end
    return spans


def _leading_ws(line: str) -> str:
    idx = 0
    n = len(line)
    while idx < n and line[idx] in (" ", "\t"):
        idx += 1
    return line[:idx]


def _common_leading_ws(lines: list[str]) -> str | None:
    """Return shortest common leading whitespace prefix across non-empty lines, or None if none."""
    prefixes = [_leading_ws(ln) for ln in lines if ln.strip()]
    if not prefixes:
        return ""
    common = prefixes[0]
    for pref in prefixes[1:]:
        limit = min(len(common), len(pref))
        i = 0
        while i < limit and common[i] == pref[i]:
            i += 1
        common = common[:i]
        if not common:
            break
    return common


def _reindent_replacement(new_text: str, old_indent: str, cand_indent: str) -> str:
    """Adjust relative indentation of new_text from old_indent to cand_indent."""
    if old_indent == cand_indent:
        return new_text
    out: list[str] = []
    for raw_ln in new_text.splitlines(keepends=True):
        body = raw_ln.rstrip("\r\n")
        eol = raw_ln[len(body) :]
        if not body.strip():
            out.append(eol)
            continue
        if old_indent and body.startswith(old_indent):
            out.append(cand_indent + body[len(old_indent) :] + eol)
        elif not old_indent:
            out.append(cand_indent + body + eol)
        else:
            out.append(cand_indent + body.lstrip(" \t") + eol)
    return "".join(out)


def _find_tolerant_spans(working: str, old_text: str) -> tuple[str | None, list[tuple[int, int, str, str]]]:
    """Tiered line-level fallback when exact substring match fails.

    Returns (tier_name, [(start, end, old_indent, cand_indent), ...]):
      - Tier 2 ('trailing_whitespace'): matches ignoring trailing horizontal whitespace
      - Tier 3 ('relative_indent'): matches ignoring uniform block indentation shift
    """
    old_lines = old_text.splitlines()
    if not old_lines:
        return None, []
    file_spans = _line_char_spans(working)
    win_len = len(old_lines)
    if win_len > len(file_spans):
        return None, []

    ends_nl = old_text.endswith("\n") or old_text.endswith("\r")
    file_rstripped = [ln.rstrip(" \t\r\n") for _, _, ln in file_spans]
    old_rstripped = [ln.rstrip(" \t\r\n") for ln in old_lines]

    def _span_bounds(i: int) -> tuple[int, int]:
        start = file_spans[i][0]
        last_start, last_end, last_ln = file_spans[i + win_len - 1]
        if not ends_nl:
            body_len = len(last_ln.rstrip("\r\n"))
            end = last_start + body_len
        else:
            end = last_end
        return start, end

    # Tier 2: trailing-whitespace-insensitive full-line match
    t2_hits: list[tuple[int, int, str, str]] = []
    i = 0
    limit = len(file_spans) - win_len + 1
    while i < limit:
        if file_rstripped[i : i + win_len] == old_rstripped:
            s, e = _span_bounds(i)
            t2_hits.append((s, e, "", ""))
            i += win_len
        else:
            i += 1
    if t2_hits:
        return "trailing_whitespace", t2_hits

    # Tier 3: uniform relative-indentation match (preserves empty line positions)
    if not any(ln.strip() for ln in old_rstripped):
        return None, []
    old_indent = _common_leading_ws(old_rstripped) or ""
    old_dedented = [
        (ln[len(old_indent) :] if (ln.strip() and ln.startswith(old_indent)) else ln.strip())
        for ln in old_rstripped
    ]
    first_nonempty_idx = next((idx for idx, ln in enumerate(old_dedented) if ln), 0)
    anchor_stripped = old_dedented[first_nonempty_idx].lstrip(" \t")

    t3_hits: list[tuple[int, int, str, str]] = []
    i = 0
    while i < limit:
        # Fast anchor pre-filter before slicing window
        if file_rstripped[i + first_nonempty_idx].lstrip(" \t") != anchor_stripped:
            i += 1
            continue
        window = file_rstripped[i : i + win_len]
        cand_indent = _common_leading_ws(window) or ""
        cand_dedented = [
            (ln[len(cand_indent) :] if (ln.strip() and ln.startswith(cand_indent)) else ln.strip())
            for ln in window
        ]
        if cand_dedented == old_dedented:
            s, e = _span_bounds(i)
            t3_hits.append((s, e, old_indent, cand_indent))
            i += win_len
        else:
            i += 1
    if t3_hits:
        return "relative_indent", t3_hits

    return None, []


def _find_closest_lines_hint(working: str, old_text: str, *, max_lines: int = 6) -> list[str]:
    """Return a compact numbered snippet near the closest line in `working` when old_text fails to match."""
    target_lines = [ln.strip() for ln in old_text.splitlines() if ln.strip()]
    if not target_lines:
        return []
    anchor = target_lines[0]
    anchor_low = anchor.casefold()
    file_lines = working.splitlines()
    if not file_lines:
        return []

    best_idx = -1
    best_score = 0.35  # Require reasonable similarity so we don't emit noise
    scan_limit = min(len(file_lines), 4000)
    for idx in range(scan_limit):
        cand = file_lines[idx].strip()
        if not cand:
            continue
        cand_low = cand.casefold()
        if anchor_low == cand_low:
            best_idx = idx
            best_score = 1.0
            break
        if anchor_low in cand_low or cand_low in anchor_low:
            score = min(len(anchor_low), len(cand_low)) / max(len(anchor_low), len(cand_low), 1)
            score = max(score, 0.72)
        else:
            score = difflib.SequenceMatcher(None, anchor_low[:120], cand_low[:120]).quick_ratio()
        if score > best_score:
            best_score = score
            best_idx = idx

    if best_idx < 0:
        return []
    half = max(1, max_lines // 2)
    start = max(0, best_idx - half + 1)
    end = min(len(file_lines), start + max_lines)
    return [f"{n + 1}: {file_lines[n][:200]}" for n in range(start, end)]


def _build_fast_changes(
    orig_lines: list[str],
    new_lines: list[str],
    *,
    max_hunks: int = 12,
) -> list[dict[str, Any]]:
    """Compute compact edit hunks in O(N) prefix/suffix trim + local SequenceMatcher."""
    n_orig = len(orig_lines)
    n_new = len(new_lines)
    min_len = min(n_orig, n_new)

    prefix = 0
    while prefix < min_len and orig_lines[prefix] == new_lines[prefix]:
        prefix += 1

    suffix = 0
    rem = min_len - prefix
    while suffix < rem and orig_lines[n_orig - 1 - suffix] == new_lines[n_new - 1 - suffix]:
        suffix += 1

    a_mid = orig_lines[prefix : n_orig - suffix]
    b_mid = new_lines[prefix : n_new - suffix]
    if not a_mid and not b_mid:
        return []

    use_autojunk = max(len(a_mid), len(b_mid)) > 800
    matcher = difflib.SequenceMatcher(a=a_mid, b=b_mid, autojunk=use_autojunk)
    changes: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        aj1 = j1 + prefix
        aj2 = j2 + prefix
        ctx_start = max(0, aj1 - 2)
        ctx_end = min(n_new, aj2 + 2)
        snippet_lines = [f"{ln_no}: {new_lines[ln_no - 1]}" for ln_no in range(ctx_start + 1, ctx_end + 1)]
        changes.append({
            "line_start": aj1 + 1,
            "line_end": max(aj1 + 1, aj2),
            "added": j2 - j1,
            "removed": i2 - i1,
            "snippet": "\n".join(snippet_lines)[:600],
        })
        if len(changes) >= max_hunks:
            break
    return changes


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


def _detect_text_encoding(sample: bytes) -> str:
    """Detect a text stream's encoding from leading bytes (tolerates truncated final multibyte char)."""
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    for enc in ("utf-8", "gb18030"):
        try:
            codecs.getincrementaldecoder(enc)(errors="strict").decode(sample, final=False)
            return enc
        except (UnicodeDecodeError, LookupError):
            continue
    return "utf-8"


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


def _line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    if line.endswith("\r"):
        return "\r"
    return ""


def _dominant_line_ending(lines: list[str]) -> str:
    crlf = sum(1 for line in lines if line.endswith("\r\n"))
    lf = sum(1 for line in lines if line.endswith("\n") and not line.endswith("\r\n"))
    cr = sum(1 for line in lines if line.endswith("\r") and not line.endswith("\r\n"))
    if crlf > lf and crlf >= cr:
        return "\r\n"
    if lf > crlf and lf >= cr:
        return "\n"
    if cr > 0:
        return "\r"
    return "\r\n" if crlf else "\n"


def _restore_mixed_line_endings(original_text: str, normalized_text: str) -> str:
    """Restore per-line endings after CRLF->LF normalization for mixed-EOL files."""
    orig_lines = original_text.splitlines(keepends=True)
    new_lines = normalized_text.splitlines(keepends=True)
    if not new_lines:
        return ""
    fallback = _dominant_line_ending(orig_lines)
    orig_contents = [line.rstrip("\r\n") for line in orig_lines]
    new_contents = [line.rstrip("\n") for line in new_lines]
    new_has_eol = [line.endswith("\n") for line in new_lines]
    out_lines: list[str] = []

    matcher = difflib.SequenceMatcher(a=orig_contents, b=new_contents, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "delete":
            continue
        if tag == "equal":
            for offset in range(j2 - j1):
                content = new_contents[j1 + offset]
                if new_has_eol[j1 + offset]:
                    eol = _line_ending(orig_lines[i1 + offset]) or fallback
                    out_lines.append(content + eol)
                else:
                    out_lines.append(content)
            continue

        replacement_eols = (
            [_line_ending(line) for line in orig_lines[i1:i2]]
            if tag == "replace"
            else []
        )
        previous_eol = _line_ending(out_lines[-1]) if out_lines else ""
        next_eol = _line_ending(orig_lines[i1]) if i1 < len(orig_lines) else ""
        for offset in range(j2 - j1):
            content = new_contents[j1 + offset]
            if not new_has_eol[j1 + offset]:
                out_lines.append(content)
                previous_eol = ""
                continue
            if replacement_eols:
                if len(replacement_eols) == 1:
                    eol = replacement_eols[0]
                else:
                    eol = replacement_eols.pop(0)
            else:
                eol = previous_eol or next_eol
            eol = eol or fallback
            out_lines.append(content + eol)
            previous_eol = eol
    return "".join(out_lines)


def _parse_hunk_entries(hunk: list[str]) -> list[tuple[str, str, bool]]:
    entries: list[tuple[str, str, bool]] = []
    for line in hunk[1:]:
        if line.startswith("\\"):
            if entries:
                tag, content, _ = entries[-1]
                entries[-1] = (tag, content, True)
            continue
        if line.startswith((" ", "+", "-")):
            entries.append((line[0], line[1:].rstrip("\r\n"), False))
    return entries


def _apply_unified_diff_single(original_lines: list[str], hunks: list[list[str]]) -> list[str]:
    result = list(original_lines)
    offset = 0
    fallback = _dominant_line_ending(original_lines)
    for hunk in hunks:
        if not hunk:
            continue
        m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", hunk[0])
        if not m:
            raise ValueError(f"Invalid hunk header: {hunk[0]}")
        old_start = int(m.group(1))
        entries = _parse_hunk_entries(hunk)
        expected_old = [content for tag, content, _ in entries if tag in {" ", "-"}]
        # Pure-insertion hunk (e.g. `@@ -2,0 +3,1 @@`) inserts AFTER line `old_start` (0 -> beginning).
        idx = max(0, (old_start if not expected_old else old_start - 1) + offset)

        match_pos = None
        if expected_old:
            for delta in [0, *range(1, 12), *range(-1, -12, -1)]:
                cand = idx + delta
                if cand < 0 or cand + len(expected_old) > len(result):
                    continue
                if [x.rstrip("\r\n") for x in result[cand : cand + len(expected_old)]] == expected_old:
                    match_pos = cand
                    break
            if match_pos is None:
                raise ValueError(f"Patch hunk context mismatch near line {old_start}")
        else:
            match_pos = min(idx, len(result))

        old_slice = result[match_pos : match_pos + len(expected_old)]
        new_slice: list[str] = []
        old_idx = 0
        removed_eols: list[str] = []
        last_eol = ""
        for tag, content, no_newline in entries:
            if tag == " ":
                old_line = old_slice[old_idx]
                old_idx += 1
                new_slice.append(old_line)
                last_eol = _line_ending(old_line)
                removed_eols = []
            elif tag == "-":
                old_line = old_slice[old_idx]
                old_idx += 1
                removed_eols.append(_line_ending(old_line))
            else:
                eol = ""
                if removed_eols:
                    if len(removed_eols) == 1:
                        eol = removed_eols[0]
                    else:
                        eol = removed_eols.pop(0)
                if not eol:
                    if last_eol:
                        eol = last_eol
                    elif old_idx < len(old_slice):
                        eol = _line_ending(old_slice[old_idx])
                if no_newline:
                    new_slice.append(content)
                    last_eol = ""
                else:
                    new_slice.append(content + (eol or fallback))
                    last_eol = eol or fallback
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
        base = CURRENT_SESSION_WORKSPACE.get()
        _, resolved = self._policy.resolve_tool_paths(raw_path, base=base)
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

        text_encoding = _detect_text_encoding(sample)

        if char_offset is not None or max_chars is not None:
            offset = max(0, char_offset or 0)
            limit_chars = max(1, min(max_chars or 4000, 60_000))
            skipped = 0
            chunk_parts: list[str] = []
            remaining = limit_chars
            has_more = False
            with path.open("r", encoding=text_encoding, errors="replace") as tf:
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
                "encoding": text_encoding,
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
            with path.open("r", encoding=text_encoding, errors="replace") as tf:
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
                "encoding": text_encoding,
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
        if not truncated:
            result_dict["sha256"] = hashlib.sha256(raw).hexdigest()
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
                ctx_ws = CURRENT_SESSION_WORKSPACE.get()

                def _read_in_session(p: str) -> dict[str, Any]:
                    tok = CURRENT_SESSION_WORKSPACE.set(ctx_ws)
                    try:
                        return self._read_single_file(p, start_line, end_line, char_offset, max_chars, symbol)
                    finally:
                        CURRENT_SESSION_WORKSPACE.reset(tok)

                items = list(self._read_fanout_pool.map(_read_in_session, batch))
            else:
                items = [self._read_single_file(batch[0], start_line, end_line, char_offset, max_chars, symbol)]
            any_ok = any(item.get("ok") for item in items)
            return ToolOutput({"ok": any_ok, "count": len(items), "files": items}, is_error=not any_ok)

        res = self._read_single_file(str(raw_path or ""), start_line, end_line, char_offset, max_chars, symbol)
        return ToolOutput(res, is_error=not bool(res.get("ok")))

    def _file_write(self, args: dict[str, Any]) -> ToolOutput:
        path = self._resolve(str(args.get("path") or ""))
        overwrite = bool(args.get("overwrite", True))
        content = str(args.get("content") or "")
        encoding = str(args.get("encoding") or "utf-8")
        if encoding == "base64":
            data = base64.b64decode(content, validate=True)
        else:
            data = content.encode("utf-8")

        if len(data) > self._tcfg.max_file_write_bytes:
            return ToolOutput({"ok": False, "error": f"Write payload too large ({len(data)} bytes)"}, is_error=True)

        with _acquire_path_locks([path]):
            if path.exists() and not overwrite:
                return ToolOutput({"ok": False, "error": f"File already exists and overwrite=False: {path}"}, is_error=True)
            _atomic_write_bytes(path, data)
        return ToolOutput({
            "ok": True,
            "path": str(path),
            "bytes_written": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })

    def _file_edit(self, args: dict[str, Any]) -> ToolOutput:
        path = self._resolve(str(args.get("path") or ""))
        edits = args.get("edits") or []
        if not isinstance(edits, list) or not edits:
            return ToolOutput({"ok": False, "error": "edits list is required"}, is_error=True)

        expected_sha = str(args.get("expected_sha256") or "").strip().lower()

        with _acquire_path_locks([path]):
            if not path.exists() or not path.is_file():
                return ToolOutput({"ok": False, "error": f"File not found: {path}"}, is_error=True)

            raw = path.read_bytes()
            if expected_sha:
                actual_sha = hashlib.sha256(raw).hexdigest()
                matched_sha = (
                    actual_sha == expected_sha
                    or (len(expected_sha) >= 12 and actual_sha.startswith(expected_sha))
                )
                if not matched_sha:
                    return ToolOutput(
                        {
                            "ok": False,
                            "stale_file": True,
                            "path": str(path),
                            "expected_sha256": expected_sha,
                            "actual_sha256": actual_sha,
                            "error": (
                                f"stale_file: {path} changed since last read "
                                f"(expected {expected_sha[:12]}, actual {actual_sha[:12]}). Re-read before editing."
                            ),
                        },
                        is_error=True,
                    )

            original, detected_enc = _decode_text_bytes(raw)
            has_crlf = "\r\n" in original
            pure_crlf = has_crlf and ("\n" not in original.replace("\r\n", ""))

            working = original
            used_lf_normalization = False
            applied = 0
            tolerant_modes: list[str] = []

            for item in edits:
                raw_old = item["old_text"] if "old_text" in item else item.get("old")
                raw_new = item["new_text"] if "new_text" in item else item.get("new")
                old_text = "" if raw_old is None else str(raw_old)
                new_text = "" if raw_new is None else str(raw_new)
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

                if occurrences > 0:
                    if occurrences > 1 and not replace_all:
                        return ToolOutput(
                            {"ok": False, "error": f"old_text matched {occurrences} times; set replace_all=true or add more context."},
                            is_error=True,
                        )
                    working = working.replace(old_text, new_text) if replace_all else working.replace(old_text, new_text, 1)
                    applied += occurrences if replace_all else 1
                    continue

                # Tier 2 / Tier 3 tolerant fallback (trailing whitespace -> uniform relative indentation)
                if has_crlf and not used_lf_normalization:
                    working = working.replace("\r\n", "\n")
                    old_text = old_text.replace("\r\n", "\n")
                    new_text = new_text.replace("\r\n", "\n")
                    used_lf_normalization = True

                tier, spans = _find_tolerant_spans(working, old_text)
                if not spans or tier is None:
                    err_payload: dict[str, Any] = {
                        "ok": False,
                        "error": f"old_text not found in {path}: {old_text[:80]!r}",
                    }
                    closest = _find_closest_lines_hint(working, old_text)
                    if closest:
                        err_payload["closest_lines"] = closest
                    return ToolOutput(err_payload, is_error=True)
                if len(spans) > 1 and not replace_all:
                    return ToolOutput(
                        {
                            "ok": False,
                            "error": f"old_text matched {len(spans)} times ({tier}); set replace_all=true or add more context.",
                        },
                        is_error=True,
                    )
                target_spans = spans if replace_all else spans[:1]
                for s_off, e_off, old_ind, cand_ind in reversed(target_spans):
                    rep_str = _reindent_replacement(new_text, old_ind, cand_ind) if tier == "relative_indent" else new_text
                    working = working[:s_off] + rep_str + working[e_off:]
                applied += len(target_spans)
                if tier not in tolerant_modes:
                    tolerant_modes.append(tier)

            if pure_crlf:
                final_text = working.replace("\r\n", "\n").replace("\n", "\r\n")
            elif has_crlf and used_lf_normalization:
                final_text = _restore_mixed_line_endings(original, working)
            else:
                final_text = working
            encoded_bytes, written_enc = _encode_text_preserving(final_text, detected_enc)
            _atomic_write_bytes(path, encoded_bytes)

        orig_lines = original.splitlines()
        new_lines = final_text.splitlines()
        changes = _build_fast_changes(orig_lines, new_lines, max_hunks=12)

        payload: dict[str, Any] = {
            "ok": True,
            "path": str(path),
            "encoding": written_enc,
            "replacements": applied,
            "sha256": hashlib.sha256(encoded_bytes).hexdigest(),
            "changes": changes,
        }
        if tolerant_modes:
            payload["match_mode"] = tolerant_modes[0] if len(tolerant_modes) == 1 else tolerant_modes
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

        parsed_files = parse_unified_diff_files(patch_text)
        files_hunks: list[tuple[str, list[list[str]]]] = [
            (new_target, hunks)
            for _old_target, new_target, hunks in parsed_files
            if new_target is not None
        ]

        if not files_hunks:
            return ToolOutput({"ok": False, "error": "No valid unified diff file headers found"}, is_error=True)

        resolved_entries: list[tuple[Path, list[list[str]]]] = []
        for rel_target, hunks in files_hunks:
            if rel_target in {"/dev/null", "dev/null"}:
                continue
            _, target_path = self._policy.resolve_tool_paths(rel_target, base=cwd)
            resolved_entries.append((target_path, hunks))

        want_diff = bool(args.get("return_diff", False))

        with _acquire_path_locks([p for p, _ in resolved_entries]):
            # Phase 1: pre-validate & apply every target file in memory before touching disk
            staged_lines: dict[Path, list[str]] = {}
            orig_snapshot: dict[Path, list[str]] = {}
            orig_encodings: dict[Path, str] = {}
            hunk_counts: dict[Path, list[int]] = {}  # [added, removed]
            staged_order: list[Path] = []
            for target_path, hunks in resolved_entries:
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
                    hunk_counts[target_path] = [0, 0]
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
                hc = hunk_counts[target_path]
                for h in hunks:
                    for hln in h[1:]:
                        if hln.startswith("+"):
                            hc[0] += 1
                        elif hln.startswith("-"):
                            hc[1] += 1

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
            for target_path, raw_bytes in staged_payloads:
                _atomic_write_bytes(target_path, raw_bytes)
                touched.append(str(target_path))
                added, removed = hunk_counts.get(target_path, [0, 0])
                stats.append({"path": str(target_path), "added": added, "removed": removed})
                if want_diff:
                    before = orig_snapshot.get(target_path, [])
                    after = staged_lines[target_path]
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
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return ToolOutput(
                {"ok": False, "error": "file_delete requires an explicit non-empty path."},
                is_error=True,
            )
        base = CURRENT_SESSION_WORKSPACE.get()
        lexical, _ = self._policy.resolve_tool_paths(raw_path, base=base)
        recursive = bool(args.get("recursive", False))
        with _acquire_path_locks([lexical]):
            if not os.path.lexists(lexical):
                return ToolOutput({"ok": False, "error": f"Path not found: {lexical}"}, is_error=True)
            is_junc = False
            junc_fn = getattr(lexical, "is_junction", None)
            if callable(junc_fn):
                with contextlib.suppress(OSError):
                    is_junc = bool(junc_fn())
            elif sys.platform == "win32":
                with contextlib.suppress(OSError):
                    st_l = os.lstat(lexical)
                    attrs = getattr(st_l, "st_file_attributes", 0)
                    is_junc = bool(
                        (attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))
                        and stat.S_ISDIR(st_l.st_mode)
                    )

            if lexical.is_symlink():
                lexical.unlink()
                kind = "symlink"
            elif is_junc:
                # Safely remove the NTFS junction reparse point itself without traversing or deleting target contents
                os.rmdir(lexical)
                kind = "junction"
            elif lexical.is_dir():
                if recursive:
                    shutil.rmtree(lexical)
                else:
                    lexical.rmdir()
                kind = "directory"
            else:
                lexical.unlink()
                kind = "file"
        if hasattr(self._policy, "invalidate_path_cache"):
            self._policy.invalidate_path_cache()
        return ToolOutput({"ok": True, "deleted": str(lexical), "kind": kind})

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
                stderr=subprocess.PIPE,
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
                            with contextlib.suppress(OSError):
                                proc.kill()
                            break
                        continue

                    try:
                        ev = _loads_json(raw_line)
                    except ValueError:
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
                            with contextlib.suppress(OSError):
                                proc.kill()
                            break
                    elif context_lines > 0:
                        if group_by_file:
                            grouped_hits.setdefault(fpath, []).append([lno, text, "ctx"])
                        else:
                            flat_matches.append({"path": fpath, "line": lno, "text": text, "context": True})
            finally:
                watchdog.cancel()
                stderr_bytes = b""
                if proc.stdout is not None:
                    with contextlib.suppress(Exception):
                        proc.stdout.close()
                if proc.stderr is not None:
                    with contextlib.suppress(Exception):
                        stderr_bytes = proc.stderr.read(4096)
                    with contextlib.suppress(Exception):
                        proc.stderr.close()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=3)

            if timed_out_flag.is_set():
                truncated = True

            if proc.returncode == 2 and not timed_out_flag.is_set() and not truncated:
                err_msg = stderr_bytes.decode("utf-8", errors="replace").strip() or f"ripgrep failed (exit 2) for query: {query}"
                return ToolOutput({"ok": False, "engine": "ripgrep", "error": err_msg})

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
        max_image_bytes = 25 * 1024 * 1024  # 25 MB hard cap prevents OOM on non-image or huge files
        if file_size > max_image_bytes:
            return ToolOutput(
                {"ok": False, "error": f"Image file too large ({file_size} bytes > {max_image_bytes} limit)"},
                is_error=True,
            )

        # Always verify the file is a genuine decodable image via PIL so non-image text/secret
        # files can NEVER bypass SecretRedactor as raw base64 image blocks!
        try:
            from PIL import Image

            with Image.open(path) as img:
                img.load()
                fmt_upper = (img.format or "").upper()
                mime_map = {
                    "PNG": "image/png",
                    "JPEG": "image/jpeg",
                    "JPG": "image/jpeg",
                    "WEBP": "image/webp",
                    "GIF": "image/gif",
                    "BMP": "image/bmp",
                    "TIFF": "image/tiff",
                    "ICO": "image/x-icon",
                }
                if want_original:
                    if file_size <= 15_000_000 and fmt_upper in {"PNG", "JPEG", "JPG", "WEBP", "GIF"}:
                        raw = path.read_bytes()
                        mime = mime_map[fmt_upper]
                    else:
                        raw, mime = _encode_image_for_llm(img, max_side=1920, fmt="png", quality=icfg.quality)
                    return ToolOutput(
                        data={"ok": True, "path": str(path), "mime_type": mime, "bytes": len(raw), "original": True},
                        images=[(raw, mime)],
                    )

                if (
                    file_size <= icfg.passthrough_max_bytes
                    and max(img.size) <= icfg.max_side
                    and fmt_upper in {"PNG", "JPEG", "JPG", "WEBP"}
                ):
                    raw = path.read_bytes()
                    mime = mime_map[fmt_upper]
                else:
                    raw, mime = _encode_image_for_llm(
                        img,
                        max_side=icfg.max_side,
                        fmt=icfg.format,
                        quality=icfg.quality,
                    )
        except Exception:
            return ToolOutput(
                {
                    "ok": False,
                    "error": (
                        f"File is not a valid image ({path.name}); "
                        "image_view only accepts decodable image files (use file_read for text/code)."
                    ),
                },
                is_error=True,
            )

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
                env=_clean_subprocess_env(),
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

        if getattr(self._policy, "mode", None) == "strict_readonly":
            return ToolOutput({
                "ok": True,
                "cwd": str(cwd),
                "branch": branch,
                "head": head_sha,
                "has_tracked_changes": bool([ln for ln in status_short.splitlines() if not ln.startswith("?? ")]),
                "snapshot_sha": head_sha,
                "untracked_count": len(untracked),
                "readonly_mode": True,
                "note": "strict_readonly mode skipped writing a git stash object to .git/objects; recorded HEAD SHA only.",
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
