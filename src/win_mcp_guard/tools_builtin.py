from __future__ import annotations

import ast
import asyncio
import base64
import codecs
import contextlib
import ctypes
import difflib
import functools
import io
import json
import mimetypes
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import GuardConfig
from .native_tools import NativeToolsRegistry
from .policy import PolicyEngine
from .py_kernel import PyKernelManager
from .shell_pool import ShellPool, _kill_pid_tree

_BLOCKED_ENV_EXACT = frozenset({"CLOUDFLARE_TUNNEL_TOKEN"})
_BLOCKED_ENV_PREFIXES = ("WIN_MCP_GUARD_", "LOCAL_SHELL_MCP_", "DOCKER_")
_SKIP_TREE_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache"})
_BINARY_SAMPLE_BYTES = 8192
_MAX_STREAM_CAPTURE_BYTES = 2 * 1024 * 1024  # 2 MB cap per stream prevents OOM
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_DPI_INITIALIZED = False
_UIA_INTERACTIVE_TYPES = frozenset({
    "ButtonControl",
    "EditControl",
    "DocumentControl",
    "TabItemControl",
    "MenuItemControl",
    "HyperlinkControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ComboBoxControl",
    "ListItemControl",
    "TreeItemControl",
    "SliderControl",
    "DataItemControl",
    "SplitButtonControl",
    "SpinnerControl",
})
_UIA_CONTAINER_TYPES = frozenset({
    "PaneControl",
    "GroupControl",
    "CustomControl",
    "WindowControl",
    "ToolBarControl",
    "MenuBarControl",
    "ScrollBarControl",
    "ThumbControl",
    "HeaderControl",
    "TableControl",
    "ListControl",
    "TreeControl",
    "TabControl",
})


@dataclass
class ToolOutput:
    data: dict[str, Any]
    images: list[tuple[bytes, str]] = field(default_factory=list)
    is_error: bool = False


_MAX_JOB_LINE_CHARS = 4096
_JOB_LOG_RETENTION_S = 7 * 86400


@dataclass
class TrackedJob:
    job_id: str
    name: str
    command: str
    cwd: str
    started_at: float
    process: subprocess.Popen[bytes]
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=200))
    lock: threading.Lock = field(default_factory=threading.Lock)
    log_path: Path | None = None
    total_lines: int = 0
    exit_code: int | None = None
    finished_at: float | None = None


class _CappedTailBuffer:
    """Keep up to `max_bytes` of recent stream output without unbounded memory growth."""

    def __init__(self, max_bytes: int = _MAX_STREAM_CAPTURE_BYTES):
        self._max = max(4096, max_bytes)
        self._buf = bytearray()
        self.total_bytes = 0

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total_bytes += len(chunk)
        self._buf.extend(chunk)
        overflow = len(self._buf) - self._max
        if overflow > 0:
            del self._buf[:overflow]

    @property
    def truncated(self) -> bool:
        return self.total_bytes > len(self._buf)

    def getvalue(self) -> bytes:
        return bytes(self._buf)


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    si_cls = getattr(subprocess, "STARTUPINFO", None)
    if si_cls is not None:
        si = si_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs


def _ensure_dpi_aware() -> None:
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-Monitor DPI Aware
        return
    except Exception:
        pass
    with contextlib.suppress(Exception):
        ctypes.windll.user32.SetProcessDPIAware()


def _resolve_host_python(configured: str | None = None) -> str:
    """Prefer the host's primary Python installation over WinMCP Guard's own isolated .venv."""
    if configured and Path(configured).exists():
        return configured

    venv_prefix = os.path.normcase(os.path.normpath(sys.prefix))
    for directory in os.get_exec_path():
        if not directory:
            continue
        dir_norm = os.path.normcase(os.path.normpath(directory))
        if dir_norm.startswith(venv_prefix):
            continue
        if "windowsapps" in dir_norm:
            continue
        candidate = Path(directory) / ("python.exe" if sys.platform == "win32" else "python3")
        if candidate.is_file():
            return str(candidate)

    # Fallback: base_prefix Python if running inside venv
    if sys.base_prefix and os.path.normcase(sys.base_prefix) != venv_prefix:
        base_py = Path(sys.base_prefix) / ("python.exe" if sys.platform == "win32" else "bin/python3")
        if base_py.is_file():
            return str(base_py)
    return sys.executable


# ---------- Win32 Unicode Clipboard Helpers (for IME-safe Chinese GUI typing) ----------

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def _win32_get_clipboard_text() -> str | None:
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return None
    try:
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _win32_set_clipboard_text(text: str) -> bool:
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.EmptyClipboard.argtypes = []
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]

    encoded = (text + "\x00").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return False

    hmem = None
    try:
        user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            kernel32.GlobalFree(hmem)
            return False
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(_CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        hmem = None  # Ownership transferred to OS
        return True
    finally:
        user32.CloseClipboard()


def _paste_text_preserving_clipboard(auto_mod: Any, text: str) -> bool:
    """Paste UTF-8/Chinese text via Ctrl+V while preserving and restoring the user's clipboard."""
    previous = _win32_get_clipboard_text()
    if not _win32_set_clipboard_text(text):
        return False
    try:
        time.sleep(0.04)
        auto_mod.SendKeys("{Ctrl}v", waitTime=0.04)
        time.sleep(0.14)
        return True
    finally:
        if previous is not None:
            _win32_set_clipboard_text(previous)


# ---------- Zero-Dependency Excel (.xlsx) & PowerPoint (.pptx) Readers ----------


_XLSX_COL_RE = re.compile(r"^([A-Za-z]+)")
_XLSX_MAX_COLS_PER_ROW = 256
_XLSX_DATE_FMT_IDS = frozenset({14, 15, 16, 17, 27, 28, 29, 30, 31, 36, 50, 51, 52, 53, 54, 55, 56, 57, 58})
_XLSX_TIME_FMT_IDS = frozenset({18, 19, 20, 21, 32, 33, 45, 46, 47})
_XLSX_DATETIME_FMT_IDS = frozenset({22})
_XLSX_QUOTED_RE = re.compile(r'"[^"]*"')
_XLSX_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_XLSX_ELAPSED_TIME_RE = re.compile(r"\[(?:h+|m+|s+)\]", re.IGNORECASE)
_XLSX_ESCAPE_PAD_RE = re.compile(r"\\.|\*.|_.")
_MC_FALLBACK_TAG = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _xlsx_col_index(cell_ref: str) -> int | None:
    """Convert OOXML cell coordinate (e.g. 'A1', 'D5', 'AA12') to a 0-based column index."""
    m = _XLSX_COL_RE.match(cell_ref.strip())
    if not m:
        return None
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - 64)
    return idx - 1


def _normalize_ooxml_target(base_dir: str, target: str) -> str:
    raw = str(target or "").replace("\\", "/").strip()
    if not raw:
        return ""
    if raw.startswith("/"):
        norm = posixpath.normpath(raw.lstrip("/"))
    else:
        norm = posixpath.normpath(f"{base_dir.rstrip('/')}/{raw}")
    return "" if norm.startswith("..") else norm


def _classify_xlsx_numfmt(fmt_id: int, custom_fmts: dict[int, str]) -> str | None:
    if fmt_id in _XLSX_DATETIME_FMT_IDS:
        return "datetime"
    if fmt_id in _XLSX_DATE_FMT_IDS:
        return "date"
    if fmt_id in _XLSX_TIME_FMT_IDS:
        return "time"
    code = custom_fmts.get(fmt_id)
    if not code:
        return None
    # Excel number formats can have up to 4 semicolon-separated sections; date/time is in the first.
    first_section = code.split(";", 1)[0]
    cleaned = _XLSX_QUOTED_RE.sub("", first_section)
    cleaned = _XLSX_ESCAPE_PAD_RE.sub("", cleaned)
    has_elapsed = bool(_XLSX_ELAPSED_TIME_RE.search(cleaned))
    cleaned = _XLSX_BRACKET_RE.sub("", cleaned).lower()
    has_date = bool(re.search(r"y+|d+", cleaned))
    has_time = has_elapsed or bool(re.search(r"(?:^|[^a-z])(?:h+|s+|am/pm|a/p)(?:$|[^a-z])", cleaned))
    if has_date and has_time:
        return "datetime"
    if has_date:
        return "date"
    if has_time:
        return "time"
    return None


def _format_xlsx_serial_date(raw_val: str, kind: str, *, date1904: bool = False) -> str:
    try:
        serial = float(raw_val)
    except ValueError:
        return raw_val
    if serial != serial or serial in (float("inf"), float("-inf")):
        return raw_val
    if kind == "time":
        if serial < 0:
            return raw_val
        frac = serial % 1.0 if serial >= 1000.0 else serial
        total_sec = int(round(frac * 86400.0))
        hours, rem = divmod(total_sec, 3600)
        mins, secs = divmod(rem, 60)
        if serial < 1.0 and hours == 24 and mins == 0 and secs == 0:
            hours = 0
        return f"{hours:02d}:{mins:02d}:{secs:02d}"

    # Valid Excel serial range roughly 1900-01-01 .. 9999-12-31
    if serial < 0.0 or serial >= 2958466.0:
        return raw_val
    if date1904:
        base = datetime(1904, 1, 1)
    elif serial >= 60.0:
        # Excel's 1900 epoch intentionally includes the phantom 1900-02-29 (serial 60)
        base = datetime(1899, 12, 30)
    else:
        base = datetime(1899, 12, 31)
    dt = base + timedelta(days=serial)
    if dt.microsecond >= 500_000:
        dt = dt.replace(microsecond=0) + timedelta(seconds=1)
    else:
        dt = dt.replace(microsecond=0)
    if kind == "date":
        return dt.strftime("%Y-%m-%d")
    if dt.hour == 0 and dt.minute == 0 and dt.second == 0:
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_xlsx_date_styles(zf: zipfile.ZipFile, archive_names: set[str], ns: str) -> list[str | None]:
    """Return a list indexed by cell `s` (xf index) mapping to 'date'|'datetime'|'time'|None."""
    if "xl/styles.xml" not in archive_names:
        return []
    try:
        styles_root = ET.fromstring(zf.read("xl/styles.xml"))
    except Exception:
        return []
    custom_fmts: dict[int, str] = {}
    num_fmts_el = styles_root.find(f"{ns}numFmts")
    if num_fmts_el is not None:
        for nf in num_fmts_el.findall(f"{ns}numFmt"):
            try:
                fid = int(nf.attrib.get("numFmtId", ""))
            except ValueError:
                continue
            code = nf.attrib.get("formatCode", "")
            if code:
                custom_fmts[fid] = code

    xf_kinds: list[str | None] = []
    cell_xfs = styles_root.find(f"{ns}cellXfs")
    if cell_xfs is not None:
        for xf in cell_xfs.findall(f"{ns}xf"):
            raw_id = xf.attrib.get("numFmtId", "")
            try:
                fid = int(raw_id) if raw_id != "" else 0
            except ValueError:
                fid = 0
            xf_kinds.append(_classify_xlsx_numfmt(fid, custom_fmts))
    return xf_kinds


def _read_xlsx_text(path: Path, max_sheets: int = 20, max_rows_per_sheet: int = 600) -> dict[str, Any]:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

    with zipfile.ZipFile(path, "r") as zf:
        archive_names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in archive_names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall(f"{ns}si"):
                pieces = [t.text or "" for t in si.iter(f"{ns}t")]
                shared_strings.append("".join(pieces))

        xf_date_kinds = _parse_xlsx_date_styles(zf, archive_names, ns)

        # Map relationship IDs -> worksheet paths
        rid_to_target: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in archive_names:
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rels_root:
                rid = rel.attrib.get("Id")
                target = _normalize_ooxml_target("xl", rel.attrib.get("Target", ""))
                if rid and target:
                    rid_to_target[rid] = target

        date1904 = False
        sheet_entries: list[tuple[str, str, str]] = []
        if "xl/workbook.xml" in archive_names:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            wb_pr = wb_root.find(f"{ns}workbookPr")
            if wb_pr is not None:
                date1904 = str(wb_pr.attrib.get("date1904", "")).strip().lower() in ("1", "true")
            for sheet in wb_root.iter(f"{ns}sheet"):
                name = sheet.attrib.get("name", "Sheet")
                rid = sheet.attrib.get(f"{rel_ns}id", "")
                state = sheet.attrib.get("state", "")
                target = rid_to_target.get(rid, "")
                if target and target in archive_names:
                    sheet_entries.append((name, target, state))

        if not sheet_entries:
            for item in sorted(archive_names):
                if item.startswith("xl/worksheets/sheet") and item.endswith(".xml"):
                    sheet_entries.append((Path(item).stem, item, ""))

        total_sheets = len(sheet_entries)
        truncated_sheets = total_sheets > max_sheets
        truncated_rows_sheets: list[str] = []
        truncated_cols_detected = False
        hidden_sheets: list[str] = []

        sections: list[str] = []
        sheet_names: list[str] = []
        for s_name, s_path, s_state in sheet_entries[:max_sheets]:
            sheet_names.append(s_name)
            is_hidden = s_state in ("hidden", "veryHidden")
            if is_hidden:
                hidden_sheets.append(s_name)
            s_root = ET.fromstring(zf.read(s_path))
            rows_out: list[str] = []
            for row_idx, row in enumerate(s_root.iter(f"{ns}row")):
                if row_idx >= max_rows_per_sheet:
                    truncated_rows_sheets.append(s_name)
                    rows_out.append(f"... (truncated after {max_rows_per_sheet} rows)")
                    break
                col_values: dict[int, str] = {}
                next_col = 0
                for c in row.findall(f"{ns}c"):
                    parsed_col = _xlsx_col_index(c.attrib.get("r", ""))
                    col_idx = parsed_col if parsed_col is not None else next_col
                    next_col = col_idx + 1
                    if col_idx < 0 or col_idx >= _XLSX_MAX_COLS_PER_ROW:
                        if col_idx >= _XLSX_MAX_COLS_PER_ROW:
                            truncated_cols_detected = True
                        continue

                    ctype = c.attrib.get("t", "")
                    val = ""
                    if ctype == "s":
                        v_el = c.find(f"{ns}v")
                        if v_el is not None and v_el.text and v_el.text.isdigit():
                            idx = int(v_el.text)
                            if 0 <= idx < len(shared_strings):
                                val = shared_strings[idx]
                    elif ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(f"{ns}t"))
                    elif ctype == "b":
                        v_el = c.find(f"{ns}v")
                        if v_el is not None and v_el.text is not None:
                            val = "TRUE" if v_el.text.strip() == "1" else "FALSE"
                    else:
                        v_el = c.find(f"{ns}v")
                        if v_el is not None and v_el.text is not None and v_el.text != "":
                            val = v_el.text
                            if ctype in ("", "n") and xf_date_kinds:
                                s_attr = c.attrib.get("s", "")
                                if s_attr.isdigit():
                                    s_idx = int(s_attr)
                                    if 0 <= s_idx < len(xf_date_kinds) and xf_date_kinds[s_idx]:
                                        val = _format_xlsx_serial_date(val, xf_date_kinds[s_idx], date1904=date1904)
                        else:
                            f_el = c.find(f"{ns}f")
                            if f_el is not None and (f_el.text or "").strip():
                                val = "=" + f_el.text.strip()

                    clean_val = val.replace("\t", " ").replace("\r", " ").replace("\n", " ")
                    if clean_val != "":
                        col_values[col_idx] = clean_val

                if col_values:
                    max_col = max(col_values)
                    rows_out.append("\t".join(col_values.get(i, "") for i in range(max_col + 1)))
            header = f"=== Sheet: {s_name} ({s_state}) ===" if is_hidden else f"=== Sheet: {s_name} ==="
            sections.append(header + "\n" + "\n".join(rows_out))

        if truncated_sheets:
            sections.append(f"... (truncated after {max_sheets} of {total_sheets} sheets)")

    truncated = bool(truncated_sheets or truncated_rows_sheets or truncated_cols_detected)
    result: dict[str, Any] = {
        "ok": True,
        "path": str(path),
        "format": "xlsx",
        "sheets": sheet_names,
        "sheet_count": total_sheets,
        "returned_sheets": len(sheet_names),
        "truncated": truncated,
        "content": "\n\n".join(sections),
    }
    if truncated_rows_sheets:
        result["truncated_rows_sheets"] = truncated_rows_sheets
    if truncated_cols_detected:
        result["truncated_cols_detected"] = True
    if hidden_sheets:
        result["hidden_sheets"] = hidden_sheets
    return result


def _extract_a_paragraph_text(p_el: ET.Element, a_ns: str) -> str:
    parts: list[str] = []
    t_tag = f"{a_ns}t"
    br_tag = f"{a_ns}br"
    tab_tag = f"{a_ns}tab"
    for node in p_el.iter():
        if node.tag == t_tag and node.text:
            parts.append(node.text)
        elif node.tag == br_tag:
            parts.append("\n")
        elif node.tag == tab_tag:
            parts.append("\t")
    raw = "".join(parts)
    if "\n" in raw:
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        return "\n".join(lines)
    return raw.strip()


def _extract_pptx_element_lines(elem: ET.Element, a_ns: str, p_ns: str, *, skip_placeholder_types: frozenset[str] = frozenset()) -> list[str]:
    tbl_tag = f"{a_ns}tbl"
    tr_tag = f"{a_ns}tr"
    tc_tag = f"{a_ns}tc"
    p_tag = f"{a_ns}p"
    sp_tag = f"{p_ns}sp"
    ph_tag = f"{p_ns}ph"

    lines: list[str] = []

    def walk(node: ET.Element) -> None:
        if skip_placeholder_types and node.tag == sp_tag:
            for ph in node.iter(ph_tag):
                if ph.attrib.get("type", "") in skip_placeholder_types:
                    return
        if node.tag == tbl_tag:
            for tr in node.findall(tr_tag):
                row_cells: list[str] = []
                for tc in tr.findall(tc_tag):
                    cell_parts: list[str] = []
                    for cp in tc.iter(p_tag):
                        txt = _extract_a_paragraph_text(cp, a_ns)
                        if txt:
                            cell_parts.append(txt.replace("\n", " / "))
                    cell_text = " / ".join(cell_parts).replace("\t", " ").strip()
                    row_cells.append(cell_text)
                if any(row_cells):
                    lines.append("| " + " | ".join(row_cells) + " |")
            return
        if node.tag == p_tag:
            txt = _extract_a_paragraph_text(node, a_ns)
            if txt:
                lines.append(txt)
            return
        for child in node:
            walk(child)

    walk(elem)
    return lines


def _read_pptx_text(path: Path, max_slides: int = 100) -> dict[str, Any]:
    p_ns = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
    rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    a_ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    slide_re = re.compile(r"^ppt/slides/slide(\d+)\.xml$")

    with zipfile.ZipFile(path, "r") as zf:
        archive_names = set(zf.namelist())
        ordered_slides: list[str] = []

        # Resolve true presentation playback order from ppt/presentation.xml + _rels/presentation.xml.rels
        rid_to_target: dict[str, str] = {}
        if "ppt/_rels/presentation.xml.rels" in archive_names:
            rels_root = ET.fromstring(zf.read("ppt/_rels/presentation.xml.rels"))
            for rel in rels_root:
                rid = rel.attrib.get("Id")
                target = _normalize_ooxml_target("ppt", rel.attrib.get("Target", ""))
                if rid and target:
                    rid_to_target[rid] = target

        if "ppt/presentation.xml" in archive_names and rid_to_target:
            pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
            seen: set[str] = set()
            for sld in pres_root.iter(f"{p_ns}sldId"):
                rid = sld.attrib.get(f"{rel_ns}id", "")
                target = rid_to_target.get(rid, "")
                if target and target in archive_names and target not in seen:
                    seen.add(target)
                    ordered_slides.append(target)

        # Graceful fallback to numeric filename sort if presentation.xml / rels are absent
        if not ordered_slides:
            fallback: list[tuple[int, str]] = []
            for name in archive_names:
                m = slide_re.match(name)
                if m:
                    fallback.append((int(m.group(1)), name))
            fallback.sort(key=lambda pair: pair[0])
            ordered_slides = [slide_path for _, slide_path in fallback]

        total_slides = len(ordered_slides)
        truncated = total_slides > max_slides
        notes_slides_count = 0
        sections: list[str] = []

        for num, slide_path in enumerate(ordered_slides[:max_slides], start=1):
            root = ET.fromstring(zf.read(slide_path))
            slide_lines = _extract_pptx_element_lines(root, a_ns, p_ns)

            # Extract speaker notes linked from slideN.xml.rels (ignoring slide-number placeholders)
            notes_lines: list[str] = []
            slide_dir = posixpath.dirname(slide_path)
            slide_rels = f"{slide_dir}/_rels/{posixpath.basename(slide_path)}.rels"
            if slide_rels in archive_names:
                try:
                    srels_root = ET.fromstring(zf.read(slide_rels))
                    for rel in srels_root:
                        rtype = rel.attrib.get("Type", "")
                        target_raw = rel.attrib.get("Target", "")
                        if rtype.lower().endswith("/notesslide") or "notesslides/" in target_raw.lower():
                            notes_target = _normalize_ooxml_target(slide_dir, target_raw)
                            if notes_target and notes_target in archive_names:
                                notes_root = ET.fromstring(zf.read(notes_target))
                                notes_lines = _extract_pptx_element_lines(
                                    notes_root,
                                    a_ns,
                                    p_ns,
                                    skip_placeholder_types=frozenset({"sldNum", "hdr", "ftr", "dt"}),
                                )
                            break
                except Exception:
                    notes_lines = []

            section = f"--- Slide {num} ---\n" + "\n".join(slide_lines)
            if notes_lines:
                notes_slides_count += 1
                section += "\n[Speaker Notes]\n" + "\n".join(notes_lines)
            sections.append(section)

        if truncated:
            sections.append(f"... (truncated after {max_slides} of {total_slides} slides)")

    return {
        "ok": True,
        "path": str(path),
        "format": "pptx",
        "slide_count": total_slides,
        "returned_slides": min(total_slides, max_slides),
        "truncated": truncated,
        "notes_slides": notes_slides_count,
        "content": "\n\n".join(sections),
    }


def _extract_docx_xml_para_text(p_el: ET.Element) -> str:
    t_tag = f"{_W_NS}t"
    br_tag = f"{_W_NS}br"
    tab_tag = f"{_W_NS}tab"
    txbx_tag = f"{_W_NS}txbxContent"
    parts: list[str] = []

    def walk(node: ET.Element) -> None:
        if node.tag in (_MC_FALLBACK_TAG, txbx_tag):
            return
        if node.tag == t_tag and node.text:
            parts.append(node.text)
        elif node.tag == br_tag:
            parts.append("\n")
        elif node.tag == tab_tag:
            parts.append("\t")
        for child in node:
            walk(child)

    walk(p_el)
    return "".join(parts).strip()


def _extract_docx_xml_table_lines(tbl_el: ET.Element) -> list[str]:
    tr_tag = f"{_W_NS}tr"
    tc_tag = f"{_W_NS}tc"
    p_tag = f"{_W_NS}p"
    tc_pr_tag = f"{_W_NS}tcPr"
    grid_span_tag = f"{_W_NS}gridSpan"
    v_merge_tag = f"{_W_NS}vMerge"
    val_attr = f"{_W_NS}val"
    rows: list[str] = []
    for tr in tbl_el.findall(tr_tag):
        cells: list[str] = []
        for tc in tr.findall(tc_tag):
            span = 1
            is_vmerge_cont = False
            tc_pr = tc.find(tc_pr_tag)
            if tc_pr is not None:
                gs = tc_pr.find(grid_span_tag)
                if gs is not None:
                    try:
                        span = max(1, int(gs.attrib.get(val_attr, "1")))
                    except ValueError:
                        span = 1
                vm = tc_pr.find(v_merge_tag)
                if vm is not None and vm.attrib.get(val_attr, "") != "restart":
                    is_vmerge_cont = True
            if is_vmerge_cont:
                cell_text = ""
            else:
                cell_parts = [t.replace("\n", " / ") for p in tc.findall(p_tag) if (t := _extract_docx_xml_para_text(p))]
                cell_text = " / ".join(cell_parts).replace("\t", " ").strip()
            cells.append(cell_text)
            for _ in range(span - 1):
                cells.append("")
        if any(cells):
            rows.append("| " + " | ".join(cells) + " |")
    return rows


def _extract_docx_textboxes_from_el(elem: ET.Element) -> list[str]:
    txbx_tag = f"{_W_NS}txbxContent"
    p_tag = f"{_W_NS}p"
    tbl_tag = f"{_W_NS}tbl"
    out: list[str] = []

    def walk(node: ET.Element) -> None:
        if node.tag == _MC_FALLBACK_TAG:
            return
        if node.tag == txbx_tag:
            for child in node:
                if child.tag == p_tag:
                    txt = _extract_docx_xml_para_text(child)
                    if txt:
                        out.append(txt)
                elif child.tag == tbl_tag:
                    out.extend(_extract_docx_xml_table_lines(child))
            return
        for child in node:
            walk(child)

    walk(elem)
    return out


def _read_docx_text(path: Path, max_tables: int = 200) -> dict[str, Any]:
    """Read .docx preserving true body order of paragraphs, tables (merged-cell deduplicated), textboxes, and headers/footers."""
    blocks: list[tuple[str, str]] = []  # (kind: 'p'|'tbl'|'meta', text)
    para_count = 0
    table_count = 0
    truncated = False

    def _format_blocks(items: list[tuple[str, str]]) -> str:
        out: list[str] = []
        prev_kind: str | None = None
        for kind, text in items:
            if not out:
                out.append(text)
            elif kind == "p" and prev_kind == "p":
                out.append("\n" + text)
            else:
                out.append("\n\n" + text)
            prev_kind = kind
        return "".join(out)

    try:
        import docx
        from docx.table import Table as DocxTable
        from docx.text.paragraph import Paragraph as DocxParagraph

        doc = docx.Document(str(path))

        def _extract_hf_lines(container: Any) -> list[str]:
            lines: list[str] = []
            for p in container.paragraphs:
                txt = (p.text or "").strip()
                if txt:
                    lines.append(txt)
            for tbl in container.tables:
                lines.extend(_format_docx_table(tbl))
            return lines

        def _format_docx_table(tbl: DocxTable) -> list[str]:
            seen_tcs: set[Any] = set()
            rows_out: list[str] = []
            for row in tbl.rows:
                row_cells: list[str] = []
                for cell in row.cells:
                    tc = cell._tc
                    if tc in seen_tcs:
                        row_cells.append("")
                        continue
                    seen_tcs.add(tc)
                    c_parts = [
                        (cp.text or "").strip().replace("\r", " ").replace("\n", " / ")
                        for cp in cell.paragraphs
                        if (cp.text or "").strip()
                    ]
                    row_cells.append(" / ".join(c_parts).replace("\t", " ").strip())
                if any(row_cells):
                    rows_out.append("| " + " | ".join(row_cells) + " |")
            return rows_out

        # Collect unique non-empty headers & footers
        header_lines: list[str] = []
        footer_lines: list[str] = []
        seen_hdr: set[str] = set()
        seen_ftr: set[str] = set()
        for sec in doc.sections:
            for ln in _extract_hf_lines(sec.header):
                if ln not in seen_hdr:
                    seen_hdr.add(ln)
                    header_lines.append(ln)
            for ln in _extract_hf_lines(sec.footer):
                if ln not in seen_ftr:
                    seen_ftr.add(ln)
                    footer_lines.append(ln)

        if header_lines:
            blocks.append(("meta", "[Header]\n" + "\n".join(header_lines)))

        # Walk body elements in true document order
        if hasattr(doc, "iter_inner_content"):
            body_items = list(doc.iter_inner_content())
        else:
            body_items = []
            for child in doc.element.body:
                if child.tag == f"{_W_NS}p":
                    body_items.append(DocxParagraph(child, doc))
                elif child.tag == f"{_W_NS}tbl":
                    body_items.append(DocxTable(child, doc))

        for item in body_items:
            if isinstance(item, DocxParagraph):
                txt = (item.text or "").strip()
                if txt:
                    para_count += 1
                    blocks.append(("p", txt))
                tb_lines = _extract_docx_textboxes_from_el(item._p)
                for tb in tb_lines:
                    para_count += 1
                    blocks.append(("p", tb))
            elif isinstance(item, DocxTable):
                table_count += 1
                if table_count > max_tables:
                    if not truncated:
                        truncated = True
                        blocks.append(("meta", f"... (truncated after {max_tables} tables)"))
                    continue
                t_lines = _format_docx_table(item)
                if t_lines:
                    blocks.append(("tbl", "\n".join(t_lines)))

        if footer_lines:
            blocks.append(("meta", "[Footer]\n" + "\n".join(footer_lines)))

        return {
            "ok": True,
            "path": str(path),
            "format": "docx",
            "paragraphs": para_count,
            "tables": table_count,
            "truncated": truncated,
            "content": _format_blocks(blocks),
        }
    except ImportError:
        # Zero-dependency OOXML fallback when python-docx is not installed
        with zipfile.ZipFile(path, "r") as zf:
            if "word/document.xml" not in zf.namelist():
                raise ValueError("Missing word/document.xml in .docx archive")
            root = ET.fromstring(zf.read("word/document.xml"))
            body = root.find(f"{_W_NS}body")
            if body is None:
                raise ValueError("Missing w:body in word/document.xml")
            p_tag = f"{_W_NS}p"
            tbl_tag = f"{_W_NS}tbl"
            for child in body:
                if child.tag == p_tag:
                    txt = _extract_docx_xml_para_text(child)
                    if txt:
                        para_count += 1
                        blocks.append(("p", txt))
                    for tb in _extract_docx_textboxes_from_el(child):
                        para_count += 1
                        blocks.append(("p", tb))
                elif child.tag == tbl_tag:
                    table_count += 1
                    if table_count > max_tables:
                        if not truncated:
                            truncated = True
                            blocks.append(("meta", f"... (truncated after {max_tables} tables)"))
                        continue
                    t_lines = _extract_docx_xml_table_lines(child)
                    if t_lines:
                        blocks.append(("tbl", "\n".join(t_lines)))
        return {
            "ok": True,
            "path": str(path),
            "format": "docx",
            "paragraphs": para_count,
            "tables": table_count,
            "truncated": truncated,
            "parser": "ooxml_fallback",
            "content": _format_blocks(blocks),
        }


def _read_pdf_text(path: Path, max_pages: int = 60) -> dict[str, Any]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if getattr(reader, "is_encrypted", False):
        try:
            decrypted = reader.decrypt("")
        except Exception:
            decrypted = 0
        if not decrypted:
            return {
                "ok": False,
                "path": str(path),
                "format": "pdf",
                "encrypted": True,
                "error": "PDF is password-protected and cannot be read without a password.",
            }

    total_pages = len(reader.pages)
    returned_pages = min(total_pages, max_pages)
    truncated = total_pages > max_pages
    pages_text: list[str] = []
    non_ws_chars = 0
    page_errors: list[int] = []

    for idx, page in enumerate(reader.pages[:max_pages], 1):
        try:
            extracted = page.extract_text() or ""
        except Exception as exc:
            extracted = f"[Page {idx} extraction error: {exc}]"
            page_errors.append(idx)
        else:
            non_ws_chars += sum(1 for ch in extracted if not ch.isspace())
        pages_text.append(f"--- Page {idx} ---\n{extracted}")

    if truncated:
        pages_text.append(f"... (truncated after {max_pages} of {total_pages} pages)")

    result: dict[str, Any] = {
        "ok": True,
        "path": str(path),
        "format": "pdf",
        "pages": total_pages,
        "returned_pages": returned_pages,
        "truncated": truncated,
        "content": "\n\n".join(pages_text),
    }
    if page_errors:
        result["page_errors"] = page_errors
    if returned_pages > 0 and non_ws_chars == 0 and not page_errors:
        result["likely_scanned"] = True
        result["warning"] = (
            "No extractable text found in this PDF (likely a scanned/image-only PDF). "
            "Use run_python with OCR or inspect visually."
        )
    return result


# ---------- Process & File Helpers ----------


def _run_captured_process(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_s: int,
) -> tuple[int | None, bytes, bytes, bool, bool]:
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=_clean_subprocess_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_hidden_subprocess_kwargs(),
    )

    out_tail = _CappedTailBuffer()
    err_tail = _CappedTailBuffer()

    def _drain(pipe: Any, target: _CappedTailBuffer) -> None:
        try:
            while True:
                chunk = pipe.read(8192)
                if not chunk:
                    break
                target.append(chunk)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                pipe.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_tail), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_tail), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_pid_tree(proc.pid, proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=3)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    truncated = out_tail.truncated or err_tail.truncated
    return proc.returncode, out_tail.getvalue(), err_tail.getvalue(), timed_out, truncated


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


_CLEAN_ENV_CACHE: dict[str, str] | None = None


def invalidate_subprocess_env_cache() -> None:
    global _CLEAN_ENV_CACHE
    _CLEAN_ENV_CACHE = None


@functools.lru_cache(maxsize=1)
def _rg_path() -> str | None:
    return shutil.which("rg")


def _clean_subprocess_env() -> dict[str, str]:
    global _CLEAN_ENV_CACHE
    if _CLEAN_ENV_CACHE is None:
        env: dict[str, str] = {}
        for k, v in os.environ.items():
            uk = k.upper()
            if uk in _BLOCKED_ENV_EXACT or any(uk.startswith(p) for p in _BLOCKED_ENV_PREFIXES):
                continue
            env[k] = v
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        _CLEAN_ENV_CACHE = env
    return dict(_CLEAN_ENV_CACHE)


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


def _encode_image_for_llm(
    raw_or_img: Any,
    *,
    max_side: int = 1280,
    fmt: str = "jpeg",
    quality: int = 75,
) -> tuple[bytes, str]:
    from PIL import Image

    img = raw_or_img if isinstance(raw_or_img, Image.Image) else Image.open(io.BytesIO(raw_or_img))
    img.load()
    if max_side > 0 and max(img.size) > max_side:
        img = img.copy()
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    norm_fmt = (fmt or "jpeg").lower()
    if norm_fmt == "webp":
        img.convert("RGB").save(buf, format="WEBP", quality=quality, method=4)
        return buf.getvalue(), "image/webp"
    if norm_fmt == "jpeg":
        img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
        return buf.getvalue(), "image/jpeg"
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), "image/png"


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


_DECL_LINE_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:default\s+)?(?:pub(?:\([^)]*\))?\s+)?(?:public|private|protected|internal|static|async|final|abstract|override|virtual|inline|extern|\s)*"
    r"(?P<kind>class|interface|struct|enum|trait|impl|type|function|func|fn|def|namespace)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_:<>.]*)"
)
_JS_ARROW_EXPORT_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>"
)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")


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

    if suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".cs", ".c", ".cc", ".cpp", ".h", ".hpp"}:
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


def _read_job_log_tail(
    log_path: Path,
    *,
    max_lines: int,
    grep_re: re.Pattern[str] | None = None,
    since_line: int | None = None,
) -> tuple[list[str], int]:
    """Read tail/filtered lines from a job log file with bounded memory."""
    if not log_path.exists():
        return [], 0

    if grep_re is not None or since_line is not None:
        start_at = max(1, since_line or 1)
        window: deque[str] = deque(maxlen=max_lines)
        total = 0
        with log_path.open("rb") as fh:
            for raw in fh:
                total += 1
                if total < start_at:
                    continue
                txt, _ = _decode_text_bytes(raw)
                line = txt.rstrip("\r\n")[:_MAX_JOB_LINE_CHARS]
                if grep_re is not None and not grep_re.search(line):
                    continue
                window.append(line)
        return list(window), total

    # Fast backward seek for plain tail without loading entire multi-MB log
    file_size = log_path.stat().st_size
    if file_size == 0:
        return [], 0
    chunk_size = 65_536
    collected = bytearray()
    newlines = 0
    pos = file_size
    with log_path.open("rb") as fh:
        while pos > 0 and newlines <= max_lines:
            read_len = min(chunk_size, pos)
            pos -= read_len
            fh.seek(pos)
            chunk = fh.read(read_len)
            newlines += chunk.count(b"\n")
            collected[0:0] = chunk
    txt, _ = _decode_text_bytes(bytes(collected))
    lines = [ln[:_MAX_JOB_LINE_CHARS] for ln in txt.splitlines()]
    return lines[-max_lines:], len(lines) if pos == 0 else -1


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


class BuiltinToolset:
    """100% original, self-contained Windows Agent tool executor for standalone WinMCP Guard v0.3."""

    def __init__(self, config: GuardConfig, policy: PolicyEngine, native_tools: NativeToolsRegistry):
        self._config = config
        self._policy = policy
        self._native = native_tools
        self._tcfg = config.native_tools
        self._host_python = _resolve_host_python(self._tcfg.python_executable)

        self._jobs_lock = threading.RLock()
        self._jobs: dict[str, TrackedJob] = {}
        state_dir = config.resolve_local_path(config.oauth.state_dir)
        self._state_dir = state_dir
        self._jobs_dir = state_dir / "jobs"
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_old_job_logs()

        self._shell_pool: ShellPool | None = (
            ShellPool(
                state_dir,
                env_factory=_clean_subprocess_env,
                size=self._tcfg.shell_pool.size,
                prefer_pwsh=self._tcfg.shell_pool.prefer_pwsh,
                max_commands_per_shell=self._tcfg.shell_pool.max_commands_per_shell,
                isolate_env=self._tcfg.shell_pool.isolate_env,
            )
            if self._tcfg.shell_pool.enabled
            else None
        )
        self._py_kernels: PyKernelManager | None = (
            PyKernelManager(
                state_dir,
                env_factory=_clean_subprocess_env,
                max_sessions=self._tcfg.py_kernel.max_sessions,
                idle_timeout_s=self._tcfg.py_kernel.idle_timeout_s,
            )
            if self._tcfg.py_kernel.enabled
            else None
        )

        # Separate executors so long shell/python commands never starve fast file/grep reads
        self._io_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="wmg-io")
        self._long_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wmg-long")
        self._read_fanout_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wmg-read")

        # Lazy Playwright browser state (separate ephemeral handles + isolated persistent profiles)
        self._pw_lock = asyncio.Lock()
        self._pw_manager: Any = None
        self._pw_browsers: dict[bool, Any] = {}
        self._pw_persistent_contexts: dict[str, Any] = {}
        self._pw_pages: dict[str, Any] = {}
        self._pw_last_used: float = 0.0

        self.tool_controls = native_tools.tool_controls
        self._gui_available = self.tool_controls.available("gui_list")
        self._browser_available = self.tool_controls.available("browser_open")
        self._schemas_cache_key: tuple[Any, ...] | None = None
        self._schemas_cache: list[dict[str, Any]] | None = None
        self._readonly_tools_cache: frozenset[str] = frozenset()

    def tool_schemas(self) -> list[dict[str, Any]]:
        return self.tool_controls.filter_schemas(self.all_tool_schemas())

    def all_tool_schemas(self) -> list[dict[str, Any]]:
        cache_key = (
            self._tcfg.browser_snapshot_default_screenshot,
            self._tcfg.browser_text_max_chars,
            self._tcfg.gui_state_default_screenshot,
            self._tcfg.gui_state_max_depth,
        )
        if self._schemas_cache is not None and self._schemas_cache_key == cache_key:
            return list(self._schemas_cache)

        schemas: list[dict[str, Any]] = [
            {
                "name": "file_read",
                "description": "Read 1 file (`path`) or up to 20 (`paths`). Supports `symbol`, `start_line`/`end_line`, `char_offset`/`max_chars`, `spill:`/`job:` handles.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "paths": {"type": "array", "items": {"type": "string"}, "description": "Batch file paths (up to 20)."},
                        "symbol": {"type": "string", "description": "Read exact symbol range from file_outline (e.g. 'Class.method')."},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                        "char_offset": {"type": "integer"},
                        "max_chars": {"type": "integer"},
                    },
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "file_outline",
                "description": "List classes, functions, headings & line ranges of a file before reading.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "file_write",
                "description": "Atomically write a file. Prefer `run_python` for >200-line doc transforms.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "overwrite": {"type": "boolean", "default": True},
                        "encoding": {"type": "string", "enum": ["utf-8", "base64"], "default": "utf-8"},
                        "explanation": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            },
            {
                "name": "file_edit",
                "description": "Exact CRLF-safe search-and-replace edits (compact receipt; set return_diff=true for full diff).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "edits": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "old_text": {"type": "string"},
                                    "new_text": {"type": "string"},
                                    "replace_all": {"type": "boolean", "default": False},
                                },
                                "required": ["old_text", "new_text"],
                            },
                        },
                        "return_diff": {"type": "boolean", "default": False},
                        "explanation": {"type": "string"},
                    },
                    "required": ["path", "edits"],
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            },
            {
                "name": "file_patch",
                "description": "Atomically apply unified diff patch relative to cwd.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "patch": {"type": "string"},
                        "cwd": {"type": "string", "default": "."},
                        "return_diff": {"type": "boolean", "default": False},
                        "explanation": {"type": "string"},
                    },
                    "required": ["patch"],
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            },
            {
                "name": "file_delete",
                "description": "Delete a file or directory.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "recursive": {"type": "boolean", "default": False},
                        "explanation": {"type": "string"},
                    },
                    "required": ["path"],
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": True},
            },
            {
                "name": "file_list",
                "description": "List directory entries (forbidden zones excluded).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "default": "."},
                        "recursive": {"type": "boolean", "default": False},
                        "max_entries": {"type": "integer", "default": 200},
                    },
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "file_tree",
                "description": "Render directory tree.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "cwd": {"type": "string", "default": "."},
                        "depth": {"type": "integer", "default": 3},
                        "max_entries": {"type": "integer", "default": 300},
                    },
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "file_grep",
                "description": "Search text/regex via streaming ripgrep (supports files_only, context, spill:/job: handles).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "cwd": {"type": "string", "default": "."},
                        "glob": {"type": "string"},
                        "regex": {"type": "boolean", "default": True},
                        "case_sensitive": {"type": "boolean", "default": False},
                        "max_results": {"type": "integer", "default": 100},
                        "context": {"type": "integer", "default": 0},
                        "files_only": {"type": "boolean", "default": False},
                        "flat": {"type": "boolean", "default": False},
                    },
                    "required": ["query"],
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "image_view",
                "description": "View a local image (auto-compressed unless original=true).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "original": {"type": "boolean", "default": False},
                    },
                    "required": ["path"],
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "git_checkpoint",
                "description": "Create non-destructive Git snapshot (`git stash create`).",
                "inputSchema": {
                    "type": "object",
                    "properties": {"cwd": {"type": "string", "default": "."}, "label": {"type": "string"}},
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "run_shell",
                "description": "Run a PowerShell command (`command`) or ordered batch (`commands`, max 20) in one UTF-8 session.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "commands": {"type": "array", "items": {"type": "string"}},
                        "stop_on_error": {"type": "boolean", "default": True},
                        "cwd": {"type": "string", "default": "."},
                        "timeout_s": {"type": "integer", "default": 30},
                        "explanation": {"type": "string"},
                    },
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            },
            {
                "name": "run_python",
                "description": "Run UTF-8 Python via host Python. Pass `session` to keep imports/vars warm across calls.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string"},
                        "cwd": {"type": "string", "default": "."},
                        "timeout_s": {"type": "integer", "default": 60},
                        "python_bin": {"type": "string"},
                        "session": {"type": "string"},
                        "reset": {"type": "boolean", "default": False},
                        "explanation": {"type": "string"},
                    },
                    "required": ["code"],
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            },
            {
                "name": "job_start",
                "description": "Start background PowerShell job (streams logs to disk; returns job_id & handle).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "cwd": {"type": "string", "default": "."},
                        "name": {"type": "string"},
                        "explanation": {"type": "string"},
                    },
                    "required": ["command"],
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            },
            {
                "name": "job_list",
                "description": "List running and recent completed background jobs.",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "job_tail",
                "description": "Tail or filter (`grep`/`since_line`) background job logs.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "job_id": {"type": "string"},
                        "lines": {"type": "integer", "default": 120},
                        "grep": {"type": "string"},
                        "since_line": {"type": "integer"},
                    },
                    "required": ["job_id"],
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "job_stop",
                "description": "Stop a running background job.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"job_id": {"type": "string"}},
                    "required": ["job_id"],
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": True},
            },
            {
                "name": "job_cleanup",
                "description": "Remove completed job(s) and delete their log files.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"job_id": {"type": "string"}},
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": True},
            },
        ]

        schemas.extend(self._native.all_tool_schemas())

        schemas.extend([
                {
                    "name": "gui_list",
                    "description": "List visible desktop windows.",
                    "inputSchema": {"type": "object", "properties": {}},
                    "annotations": {"readOnlyHint": True, "destructiveHint": False},
                },
                {
                    "name": "gui_state",
                    "description": "Inspect deep UIA controls (no screenshot by default; pass screenshot=true if needed).",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "hwnd": {"type": "integer"},
                            "title_contains": {"type": "string"},
                            "screenshot": {"type": "boolean", "default": self._tcfg.gui_state_default_screenshot},
                            "image_format": {"type": "string", "enum": ["jpeg", "png", "webp"]},
                            "max_elements": {"type": "integer", "default": 120},
                            "max_depth": {"type": "integer", "default": self._tcfg.gui_state_max_depth},
                            "include_containers": {"type": "boolean", "default": False},
                        },
                    },
                    "annotations": {"readOnlyHint": True, "destructiveHint": False},
                },
                {
                    "name": "gui_action",
                    "description": "Run 1 desktop action or ordered macro (`steps`, max 20, incl. `wait`), with IME-safe paste and `return_state`.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": [
                                    "click", "double_click", "right_click",
                                    "click_control", "type_text", "paste_text",
                                    "set_value", "hotkey", "scroll", "focus", "wait",
                                ],
                            },
                            "steps": {"type": "array", "items": {"type": "object"}},
                            "stop_on_error": {"type": "boolean", "default": True},
                            "return_state": {"type": "boolean", "default": False},
                            "settle_ms": {"type": "integer", "default": 250},
                            "x": {"type": "integer"},
                            "y": {"type": "integer"},
                            "text": {"type": "string"},
                            "paste": {"type": "boolean"},
                            "keys": {"type": "string"},
                            "delta": {"type": "integer", "default": -3},
                            "ms": {"type": "integer", "default": 250},
                            "hwnd": {"type": "integer"},
                            "title_contains": {"type": "string"},
                            "control_name": {"type": "string"},
                            "control_type": {"type": "string"},
                        },
                    },
                    "annotations": {"readOnlyHint": False, "destructiveHint": False},
                },
                {
                    "name": "browser_open",
                    "description": "Open http/https URL in Playwright Chromium (optional isolated persistent profile).",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "session_id": {"type": "string", "default": "default"},
                            "profile": {"type": "string"},
                            "headless": {"type": "boolean", "default": True},
                            "wait_until": {"type": "string", "default": "domcontentloaded"},
                        },
                        "required": ["url"],
                    },
                    "annotations": {"readOnlyHint": False, "destructiveHint": False},
                },
                {
                    "name": "browser_snapshot",
                    "description": "Capture paginated page text, interactive selectors, and optional screenshot.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "session_id": {"type": "string", "default": "default"},
                            "include_text": {"type": "boolean", "default": True},
                            "text_offset": {"type": "integer", "default": 0},
                            "max_text_chars": {"type": "integer", "default": self._tcfg.browser_text_max_chars},
                            "include_elements": {"type": "boolean", "default": True},
                            "screenshot": {
                                "type": "boolean",
                                "default": self._tcfg.browser_snapshot_default_screenshot,
                            },
                            "full_page": {"type": "boolean", "default": False},
                        },
                    },
                    "annotations": {"readOnlyHint": True, "destructiveHint": False},
                },
                {
                    "name": "browser_act",
                    "description": "Interact with open browser session (click, fill, press, goto, wait, scroll).",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "session_id": {"type": "string", "default": "default"},
                            "action": {
                                "type": "string",
                                "enum": ["click", "fill", "press", "goto", "wait", "scroll"],
                            },
                            "selector": {"type": "string"},
                            "text": {"type": "string"},
                            "key": {"type": "string"},
                            "url": {"type": "string"},
                            "ms": {"type": "integer", "default": 1000},
                            "delta_y": {"type": "integer", "default": 500},
                        },
                        "required": ["action"],
                    },
                    "annotations": {"readOnlyHint": False, "destructiveHint": False},
                },
                {
                    "name": "browser_close",
                    "description": "Close a browser session (or '*' for all).",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"session_id": {"type": "string", "default": "default"}},
                    },
                    "annotations": {"readOnlyHint": False, "destructiveHint": False},
                },
        ])

        self._schemas_cache_key = cache_key
        self._schemas_cache = schemas
        self._readonly_tools_cache = frozenset(
            s["name"] for s in schemas if (s.get("annotations") or {}).get("readOnlyHint") is True
        )
        return list(schemas)

    def is_tool_enabled(self, tool_name: str) -> bool:
        return self.tool_controls.is_enabled(tool_name)

    def _cleanup_old_job_logs(self) -> None:
        cutoff = time.time() - _JOB_LOG_RETENTION_S
        try:
            for p in self._jobs_dir.glob("*.log"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink(missing_ok=True)
                except OSError:
                    continue
        except OSError:
            pass

    def _resolve(self, raw_path: str) -> Path:
        _, resolved = self._policy.resolve_tool_paths(raw_path)
        return resolved

    # ---------- Filesystem implementations ----------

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

    # ---------- Shell, Python & Jobs ----------

    def _run_shell_batch(
        self,
        commands: list[str],
        *,
        cwd: Path,
        timeout_s: int,
        stop_on_error: bool,
    ) -> ToolOutput:
        t0 = time.perf_counter()
        if self._shell_pool is not None:
            pool_res = self._shell_pool.run_steps(
                commands,
                cwd=cwd,
                timeout_s=timeout_s,
                stop_on_error=stop_on_error,
            )
            timed_out = bool(pool_res["timed_out"])
            stream_trunc = bool(pool_res["truncated"])
            results: list[dict[str, Any]] = []
            for st in pool_res["steps"]:
                so, _ = _decode_text_bytes(st["stdout_bytes"])
                se, _ = _decode_text_bytes(st["stderr_bytes"])
                results.append({
                    "index": int(st["index"]),
                    "command": str(st["command"]),
                    "ok": bool(st["ok"]),
                    "exit_code": st["exit_code"],
                    "elapsed_ms": float(st["elapsed_ms"]),
                    "stdout": so,
                    "stderr": se,
                })
            executed_indices = {int(r["index"]) for r in results}
            not_executed = [
                {"index": idx, "command": cmd}
                for idx, cmd in enumerate(commands, 1)
                if idx not in executed_indices
            ]
            stopped_early = bool(not_executed) and (not timed_out)
            all_ok = (len(results) == len(commands)) and all(bool(r["ok"]) for r in results) and not timed_out
            return ToolOutput(
                {
                    "ok": all_ok,
                    "batch": True,
                    "pooled": True,
                    "cwd": str(cwd),
                    "total_commands": len(commands),
                    "executed_count": len(results),
                    "stopped_early": stopped_early,
                    "timed_out": timed_out,
                    "output_truncated": stream_trunc,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "results": results,
                    "not_executed": not_executed,
                },
                is_error=not all_ok,
            )

        if sys.platform != "win32":
            results: list[dict[str, Any]] = []
            stopped_early = False
            timed_out_any = False
            for idx, cmd in enumerate(commands, 1):
                st0 = time.perf_counter()
                ec, out_b, err_b, timed_out, _ = _run_captured_process(
                    ["/bin/bash", "-lc", cmd], cwd=cwd, timeout_s=timeout_s
                )
                so, _ = _decode_text_bytes(out_b)
                se, _ = _decode_text_bytes(err_b)
                ok_step = ec == 0 and not timed_out
                results.append({
                    "index": idx,
                    "command": cmd,
                    "ok": ok_step,
                    "exit_code": ec,
                    "elapsed_ms": round((time.perf_counter() - st0) * 1000.0, 2),
                    "stdout": so,
                    "stderr": se,
                })
                if timed_out:
                    timed_out_any = True
                if not ok_step and stop_on_error:
                    stopped_early = idx < len(commands)
                    break
            not_exec = [{"index": i, "command": commands[i - 1]} for i in range(len(results) + 1, len(commands) + 1)]
            all_ok = all(r["ok"] for r in results) and not not_exec and not timed_out_any
            return ToolOutput(
                {
                    "ok": all_ok,
                    "batch": True,
                    "cwd": str(cwd),
                    "total_commands": len(commands),
                    "executed_count": len(results),
                    "stopped_early": stopped_early,
                    "timed_out": timed_out_any,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "results": results,
                    "not_executed": not_exec,
                },
                is_error=not all_ok,
            )

        with tempfile.TemporaryDirectory(prefix="wmg_psbatch_") as tmp_dir:
            td = Path(tmp_dir)
            step_files: list[str] = []
            for idx, cmd in enumerate(commands, 1):
                sf = td / f"step_{idx:02d}.ps1"
                # UTF-8 with BOM so Windows PowerShell 5.1 parses Chinese & non-ASCII reliably
                sf.write_bytes(b"\xef\xbb\xbf" + cmd.encode("utf-8"))
                step_files.append(str(sf))

            manifest_path = td / "manifest.json"
            result_path = td / "results.jsonl"
            manifest_path.write_text(
                json.dumps(
                    {
                        "steps": [
                            {"index": idx, "command": cmd, "file": sf}
                            for idx, (cmd, sf) in enumerate(zip(commands, step_files), 1)
                        ],
                        "stop_on_error": bool(stop_on_error),
                        "result_path": str(result_path),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            runner_ps1 = td / "runner.ps1"
            runner_code = r"""param([string]$ManifestPath)
[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Continue'
$__utf8 = [System.Text.UTF8Encoding]::new($false)
$__manifest = [System.IO.File]::ReadAllText($ManifestPath, $__utf8) | ConvertFrom-Json
$__resPath = [string]$__manifest.result_path
$__stopOnErr = [bool]$__manifest.stop_on_error

foreach ($__step in $__manifest.steps) {
    $__sw = [Diagnostics.Stopwatch]::StartNew()
    $global:LASTEXITCODE = 0
    $__outLines = New-Object System.Collections.Generic.List[string]
    $__errLines = New-Object System.Collections.Generic.List[string]
    $__cmdOk = $true
    $__threw = $false
    try {
        $__items = . ([string]$__step.file) 2>&1
        $__cmdOk = $?
        if ($null -ne $__items) {
            foreach ($__it in @($__items)) {
                if ($__it -is [System.Management.Automation.ErrorRecord]) {
                    $__errLines.Add($__it.ToString())
                } elseif ($__it -is [string]) {
                    $__outLines.Add($__it)
                } elseif ($null -ne $__it) {
                    $__outLines.Add((($__it | Out-String).TrimEnd("`r", "`n")))
                }
            }
        }
    } catch {
        $__threw = $true
        $__cmdOk = $false
        $__errLines.Add($_.ToString())
    }
    $__sw.Stop()

    $__code = 0
    if ($global:LASTEXITCODE -and [int]$global:LASTEXITCODE -ne 0) {
        $__code = [int]$global:LASTEXITCODE
    } elseif ($__threw -or (-not $__cmdOk)) {
        $__code = 1
    }
    $__ok = ($__code -eq 0)

    $__entry = [ordered]@{
        index = [int]$__step.index
        command = [string]$__step.command
        ok = $__ok
        exit_code = $__code
        elapsed_ms = [Math]::Round($__sw.Elapsed.TotalMilliseconds, 2)
        stdout = ($__outLines -join "`n")
        stderr = ($__errLines -join "`n")
    }
    $__line = ($__entry | ConvertTo-Json -Compress -Depth 4) + "`n"
    [System.IO.File]::AppendAllText($__resPath, $__line, $__utf8)

    if ((-not $__ok) -and $__stopOnErr) {
        break
    }
}
"""
            runner_ps1.write_bytes(b"\xef\xbb\xbf" + runner_code.encode("utf-8"))

            full_cmd = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(runner_ps1),
                str(manifest_path),
            ]
            exit_code, out_b, err_b, timed_out, stream_trunc = _run_captured_process(
                full_cmd, cwd=cwd, timeout_s=timeout_s
            )

            results: list[dict[str, Any]] = []
            if result_path.exists():
                for raw_line in result_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        results.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue

            # If a step called `exit N` directly or runner crashed mid-step, record the interrupted step
            if len(results) < len(commands) and (timed_out or (exit_code != 0 and not results) or (exit_code != 0 and results and results[-1].get("ok"))):
                next_idx = len(results) + 1
                so, _ = _decode_text_bytes(out_b)
                se, _ = _decode_text_bytes(err_b)
                results.append({
                    "index": next_idx,
                    "command": commands[next_idx - 1],
                    "ok": False,
                    "exit_code": exit_code if exit_code != 0 else (-1 if timed_out else 1),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "stdout": so,
                    "stderr": se or ("Timed out" if timed_out else "Shell session terminated early"),
                })

            executed_indices = {int(r.get("index", 0)) for r in results}
            not_executed = [
                {"index": idx, "command": cmd}
                for idx, cmd in enumerate(commands, 1)
                if idx not in executed_indices
            ]
            stopped_early = bool(not_executed) and (not timed_out)
            all_ok = (len(results) == len(commands)) and all(bool(r.get("ok")) for r in results) and not timed_out
            return ToolOutput(
                {
                    "ok": all_ok,
                    "batch": True,
                    "cwd": str(cwd),
                    "total_commands": len(commands),
                    "executed_count": len(results),
                    "stopped_early": stopped_early,
                    "timed_out": timed_out,
                    "output_truncated": stream_trunc,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "results": results,
                    "not_executed": not_executed,
                },
                is_error=not all_ok,
            )

    def _run_shell(self, args: dict[str, Any]) -> ToolOutput:
        cwd = self._resolve(str(args.get("cwd") or "."))
        if not cwd.exists():
            return ToolOutput({"ok": False, "error": f"Working directory not found: {cwd}"}, is_error=True)
        timeout_s = max(
            1,
            min(int(args.get("timeout_s") or self._tcfg.shell_default_timeout_s), self._tcfg.shell_max_timeout_s),
        )

        raw_commands = args.get("commands")
        if isinstance(raw_commands, list) and raw_commands:
            batch = [str(c) for c in raw_commands[:20] if str(c).strip()]
            single_extra = str(args.get("command") or "").strip()
            if single_extra:
                batch = [single_extra, *batch][:20]
            if not batch:
                return ToolOutput({"ok": False, "error": "commands list cannot be empty"}, is_error=True)
            stop_on_error = bool(args.get("stop_on_error", True))
            return self._run_shell_batch(batch, cwd=cwd, timeout_s=timeout_s, stop_on_error=stop_on_error)

        command = str(args.get("command") or "")
        if not command.strip():
            return ToolOutput({"ok": False, "error": "Either 'command' or 'commands' is required"}, is_error=True)

        t0 = time.perf_counter()
        pooled = False
        if self._shell_pool is not None:
            exit_code, out_b, err_b, timed_out, stream_trunc = self._shell_pool.run(
                command,
                cwd=cwd,
                timeout_s=timeout_s,
            )
            pooled = True
        else:
            utf8_prefix = (
                "[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            )
            full_cmd = (
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", utf8_prefix + command]
                if sys.platform == "win32"
                else ["/bin/bash", "-lc", command]
            )
            exit_code, out_b, err_b, timed_out, stream_trunc = _run_captured_process(
                full_cmd, cwd=cwd, timeout_s=timeout_s
            )
        stdout, _ = _decode_text_bytes(out_b)
        stderr, _ = _decode_text_bytes(err_b)
        return ToolOutput(
            {
                "ok": (exit_code == 0 and not timed_out),
                "exit_code": exit_code,
                "timed_out": timed_out,
                "output_truncated": stream_trunc,
                "pooled": pooled,
                "cwd": str(cwd),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "stdout": stdout,
                "stderr": stderr,
            },
            is_error=(exit_code != 0 or timed_out),
        )

    def _run_python(self, args: dict[str, Any]) -> ToolOutput:
        code = str(args.get("code") or "")
        cwd = self._resolve(str(args.get("cwd") or "."))
        if not cwd.exists():
            return ToolOutput({"ok": False, "error": f"Working directory not found: {cwd}"}, is_error=True)
        timeout_s = max(1, min(int(args.get("timeout_s") or 60), self._tcfg.shell_max_timeout_s))

        custom_py = str(args.get("python_bin") or "").strip()
        py_exe = custom_py if (custom_py and Path(custom_py).is_file()) else self._host_python
        session_name = str(args.get("session") or "").strip()
        reset_session = bool(args.get("reset", False))

        t0 = time.perf_counter()
        if session_name:
            if self._py_kernels is None:
                return ToolOutput(
                    {"ok": False, "error": "Persistent Python kernel is disabled by configuration."},
                    is_error=True,
                )
            try:
                kres = self._py_kernels.run(
                    session_name,
                    code,
                    cwd=cwd,
                    python_executable=py_exe,
                    timeout_s=timeout_s,
                    reset=reset_session,
                )
            except ValueError as exc:
                return ToolOutput({"ok": False, "error": str(exc)}, is_error=True)

            exit_code = kres["exit_code"]
            timed_out = bool(kres["timed_out"])
            stream_trunc = bool(kres["truncated"])
            stdout, _ = _decode_text_bytes(kres["stdout_bytes"])
            stderr, _ = _decode_text_bytes(kres["stderr_bytes"])
            payload: dict[str, Any] = {
                "ok": (exit_code == 0 and not timed_out),
                "session": session_name,
                "kernel_restarted": bool(kres["kernel_restarted"]),
                "python_sessions": self._py_kernels.list_sessions(),
                "python_executable": py_exe,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "output_truncated": stream_trunc,
                "cwd": str(cwd),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "stdout": stdout,
                "stderr": stderr,
            }
            if timed_out:
                payload["hint"] = f"Session '{session_name}' timed out and was terminated; prior variables were cleared."
            return ToolOutput(payload, is_error=(exit_code != 0 or timed_out))

        with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
            tf.write(code)
            script_path = Path(tf.name)
        try:
            exit_code, out_b, err_b, timed_out, stream_trunc = _run_captured_process(
                [py_exe, "-X", "utf8", str(script_path)],
                cwd=cwd,
                timeout_s=timeout_s,
            )
        finally:
            script_path.unlink(missing_ok=True)

        stdout, _ = _decode_text_bytes(out_b)
        stderr, _ = _decode_text_bytes(err_b)
        return ToolOutput(
            {
                "ok": (exit_code == 0 and not timed_out),
                "python_executable": py_exe,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "output_truncated": stream_trunc,
                "cwd": str(cwd),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "stdout": stdout,
                "stderr": stderr,
            },
            is_error=(exit_code != 0 or timed_out),
        )

    def _job_start(self, args: dict[str, Any]) -> ToolOutput:
        command = str(args.get("command") or "")
        cwd = self._resolve(str(args.get("cwd") or "."))
        if not cwd.exists():
            return ToolOutput({"ok": False, "error": f"Working directory not found: {cwd}"}, is_error=True)
        job_id = "job_" + uuid.uuid4().hex[:8]
        name = str(args.get("name") or command.strip().splitlines()[0][:40])

        utf8_prefix = (
            "[Console]::InputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        )
        full_cmd = (
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", utf8_prefix + command]
            if sys.platform == "win32"
            else ["/bin/bash", "-lc", command]
        )
        proc = subprocess.Popen(
            full_cmd,
            cwd=str(cwd),
            env=_clean_subprocess_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **_hidden_subprocess_kwargs(),
        )
        log_path = self._jobs_dir / f"{job_id}.log"
        job = TrackedJob(
            job_id=job_id,
            name=name,
            command=command,
            cwd=str(cwd),
            started_at=time.time(),
            process=proc,
            log_path=log_path,
        )

        def _drain() -> None:
            assert proc.stdout is not None
            log_fh = None
            try:
                self._jobs_dir.mkdir(parents=True, exist_ok=True)
                log_fh = log_path.open("ab", buffering=65_536)
            except OSError:
                log_fh = None
            last_flush = time.monotonic()
            try:
                for raw_line in iter(proc.stdout.readline, b""):
                    if log_fh is not None:
                        try:
                            log_fh.write(raw_line)
                            now = time.monotonic()
                            if now - last_flush >= 0.5:
                                log_fh.flush()
                                last_flush = now
                        except OSError:
                            pass
                    txt, _ = _decode_text_bytes(raw_line)
                    clean_ln = txt.rstrip("\r\n")[:_MAX_JOB_LINE_CHARS]
                    with job.lock:
                        job.lines.append(clean_ln)
                        job.total_lines += 1
            finally:
                if log_fh is not None:
                    with contextlib.suppress(OSError):
                        log_fh.flush()
                        log_fh.close()
                with contextlib.suppress(Exception):
                    proc.stdout.close()
                code = proc.wait()
                evicted_logs: list[Path] = []
                with self._jobs_lock:
                    with job.lock:
                        job.exit_code = code
                        job.finished_at = time.time()
                    completed = sorted(
                        (j for j in self._jobs.values() if j.finished_at is not None),
                        key=lambda j: j.finished_at,
                    )
                    for old_job in completed[:-100]:
                        del self._jobs[old_job.job_id]
                        if old_job.log_path is not None:
                            evicted_logs.append(old_job.log_path)
                for lp in evicted_logs:
                    with contextlib.suppress(OSError):
                        lp.unlink(missing_ok=True)

        with self._jobs_lock:
            self._jobs[job_id] = job
        threading.Thread(target=_drain, name=f"wmg-{job_id}", daemon=True).start()
        return ToolOutput({
            "ok": True,
            "job_id": job_id,
            "handle": f"job:{job_id}",
            "log_path": str(log_path),
            "name": name,
            "pid": proc.pid,
            "cwd": str(cwd),
        })

    def _job_list(self) -> ToolOutput:
        with self._jobs_lock:
            items = []
            for j in self._jobs.values():
                running = j.process.poll() is None
                with j.lock:
                    total_lines = j.total_lines
                    mem_lines = len(j.lines)
                items.append({
                    "job_id": j.job_id,
                    "handle": f"job:{j.job_id}",
                    "name": j.name,
                    "pid": j.process.pid,
                    "cwd": j.cwd,
                    "status": "running" if running else "exited",
                    "exit_code": j.exit_code if not running else None,
                    "lines_captured": total_lines,
                    "lines_in_memory": mem_lines,
                    "log_path": str(j.log_path) if j.log_path else None,
                })
        return ToolOutput({"ok": True, "jobs": items})

    def _job_tail(self, args: dict[str, Any]) -> ToolOutput:
        job_id = str(args.get("job_id") or "")
        n = max(1, min(int(args.get("lines") or 120), 1000))
        grep_raw = str(args.get("grep") or "").strip() or None
        since_line = int(args["since_line"]) if args.get("since_line") is not None else None

        grep_re: re.Pattern[str] | None = None
        if grep_raw:
            try:
                grep_re = re.compile(grep_raw, re.IGNORECASE)
            except re.error as exc:
                return ToolOutput({"ok": False, "error": f"Invalid grep regex: {exc}"}, is_error=True)

        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if not job:
            return ToolOutput({"ok": False, "error": f"Unknown job_id: {job_id}"}, is_error=True)

        with job.lock:
            total_lines = job.total_lines
            mem_lines = list(job.lines)
            log_path = job.log_path

        use_disk = (
            log_path is not None
            and log_path.exists()
            and (grep_re is not None or since_line is not None or n > len(mem_lines))
        )
        if use_disk and log_path is not None:
            tail, disk_total = _read_job_log_tail(
                log_path,
                max_lines=n,
                grep_re=grep_re,
                since_line=since_line,
            )
            if disk_total >= 0:
                total_lines = max(total_lines, disk_total)
        else:
            tail = mem_lines[-n:]

        running = job.process.poll() is None
        return ToolOutput({
            "ok": True,
            "job_id": job_id,
            "handle": f"job:{job_id}",
            "log_path": str(log_path) if log_path else None,
            "status": "running" if running else "exited",
            "exit_code": job.exit_code if not running else None,
            "total_lines": total_lines,
            "next_since_line": total_lines + 1,
            "output": "\n".join(tail),
        })

    def _job_stop(self, args: dict[str, Any]) -> ToolOutput:
        job_id = str(args.get("job_id") or "")
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if not job:
            return ToolOutput({"ok": False, "error": f"Unknown job_id: {job_id}"}, is_error=True)
        _kill_pid_tree(job.process.pid, job.process)
        return ToolOutput({"ok": True, "job_id": job_id, "stopped": True})

    def _job_cleanup(self, args: dict[str, Any]) -> ToolOutput:
        raw_job_id = args.get("job_id")
        if isinstance(raw_job_id, str):
            job_id: Any = raw_job_id.strip() or None
        else:
            job_id = raw_job_id
        logs_to_remove: list[Path] = []
        with self._jobs_lock:
            if job_id is not None:
                job = self._jobs.get(job_id)
                if job is None:
                    return ToolOutput({"ok": False, "error": f"Unknown job_id: {job_id}"}, is_error=True)
                if job.finished_at is None:
                    return ToolOutput({"ok": False, "error": f"Job has not finished: {job_id}"}, is_error=True)
                if job.log_path is not None:
                    logs_to_remove.append(job.log_path)
                del self._jobs[job_id]
                removed = 1
            else:
                completed_jobs = [j for j in self._jobs.values() if j.finished_at is not None]
                for cj in completed_jobs:
                    if cj.log_path is not None:
                        logs_to_remove.append(cj.log_path)
                    del self._jobs[cj.job_id]
                removed = len(completed_jobs)
        for lp in logs_to_remove:
            with contextlib.suppress(OSError):
                lp.unlink(missing_ok=True)
        return ToolOutput({"ok": True, "removed_count": removed})

    # ---------- Windows Desktop GUI (IME-safe Chinese paste + Control-name targeting) ----------

    def _find_uia_window(
        self,
        auto_mod: Any,
        *,
        hwnd: int | None = None,
        title_contains: str | None = None,
    ) -> Any | None:
        title_filter = (title_contains or "").casefold().strip()
        if hwnd is None and not title_filter:
            return None
        root = auto_mod.GetRootControl()
        for ctrl in root.GetChildren():
            try:
                if hwnd is not None and int(ctrl.NativeWindowHandle) == int(hwnd):
                    return ctrl
                if title_filter and title_filter in (ctrl.Name or "").casefold():
                    return ctrl
            except Exception:
                continue
        if hwnd is not None:
            with contextlib.suppress(Exception):
                return auto_mod.ControlFromHandle(int(hwnd))
        return None

    def _collect_uia_elements(
        self,
        target: Any,
        *,
        max_depth: int,
        max_elements: int,
        include_containers: bool = False,
        max_visited: int = 2500,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Deep BFS UIA collector that traverses layout containers without wasting quota on empty wrappers."""
        elements: list[dict[str, Any]] = []
        queue: deque[tuple[Any, int]] = deque([(target, 0)])
        visited = 0
        truncated = False

        while queue and len(elements) < max_elements and visited < max_visited:
            node, depth = queue.popleft()
            visited += 1
            try:
                name = (node.Name or "").strip()
                ctype = str(node.ControlTypeName or "")
                aid = (getattr(node, "AutomationId", "") or "").strip()
                nr = node.BoundingRectangle
                has_rect = nr is not None and nr.width() > 0 and nr.height() > 0

                should_emit = False
                if ctype in _UIA_INTERACTIVE_TYPES:
                    should_emit = bool(name or aid or has_rect)
                elif include_containers:
                    should_emit = bool(name or aid)
                elif ctype not in _UIA_CONTAINER_TYPES:
                    should_emit = bool(name)

                if should_emit:
                    item: dict[str, Any] = {
                        "type": ctype,
                        "name": name[:120],
                        "automation_id": aid[:80],
                        "rect": [nr.left, nr.top, nr.right, nr.bottom] if has_rect else None,
                        "center": [(nr.left + nr.right) // 2, (nr.top + nr.bottom) // 2] if has_rect else None,
                    }
                    elements.append(item)

                if depth < max_depth:
                    for ch in node.GetChildren():
                        queue.append((ch, depth + 1))
            except Exception:
                continue

        if queue and (len(elements) >= max_elements or visited >= max_visited):
            truncated = True
        return elements, visited, truncated

    def _find_uia_control(
        self,
        auto_mod: Any,
        *,
        hwnd: int | None,
        control_name: str | None,
        control_type: str | None,
        max_depth: int | None = None,
        max_visited: int = 2500,
    ) -> Any | None:
        root = auto_mod.ControlFromHandle(int(hwnd)) if hwnd is not None else auto_mod.GetRootControl()
        if root is None:
            return None
        name_q = (control_name or "").casefold().strip()
        type_q = (control_type or "").casefold().strip()
        depth_limit = max(8, min(int(max_depth or self._tcfg.gui_state_max_depth), 24))

        queue: deque[tuple[Any, int]] = deque([(root, 0)])
        best_partial = None
        visited = 0
        while queue and visited < max_visited:
            node, depth = queue.popleft()
            visited += 1
            if depth > depth_limit:
                continue
            try:
                n_name = (node.Name or "").strip()
                n_type = (node.ControlTypeName or "")
                type_ok = (not type_q) or (n_type.casefold() == type_q)
                if type_ok and name_q:
                    if n_name.casefold() == name_q:
                        return node
                    if best_partial is None and name_q in n_name.casefold():
                        best_partial = node
                elif type_ok and not name_q and depth > 0:
                    return node
                if depth < depth_limit:
                    for ch in node.GetChildren():
                        queue.append((ch, depth + 1))
            except Exception:
                continue
        return best_partial

    def _gui_list(self) -> ToolOutput:
        import uiautomation as auto

        _ensure_dpi_aware()
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            windows = []
            for ctrl in root.GetChildren():
                try:
                    title = (ctrl.Name or "").strip()
                    rect = ctrl.BoundingRectangle
                    if not title or rect.width() <= 0 or rect.height() <= 0:
                        continue
                    hwnd = int(ctrl.NativeWindowHandle)
                    minimized = bool(ctypes.windll.user32.IsIconic(hwnd)) if hwnd else False
                    windows.append({
                        "hwnd": hwnd,
                        "title": title[:160],
                        "class_name": ctrl.ClassName,
                        "pid": ctrl.ProcessId,
                        "minimized": minimized,
                        "rect": [rect.left, rect.top, rect.right, rect.bottom],
                    })
                except Exception:
                    continue
        return ToolOutput({"ok": True, "count": len(windows), "windows": windows[:60]})

    def _gui_state(self, args: dict[str, Any]) -> ToolOutput:
        import uiautomation as auto
        from PIL import ImageGrab

        _ensure_dpi_aware()
        hwnd = args.get("hwnd")
        title_filter = str(args.get("title_contains") or "").strip()
        shot_explicit = ("screenshot" in args and args["screenshot"] is not None)
        want_shot = bool(args["screenshot"]) if shot_explicit else bool(self._tcfg.gui_state_default_screenshot)
        max_elements = max(10, min(int(args.get("max_elements") or 120), 300))
        max_depth = max(1, min(int(args.get("max_depth") or self._tcfg.gui_state_max_depth), 24))
        include_containers = bool(args.get("include_containers", False))

        elements: list[dict[str, Any]] = []
        visited_nodes = 0
        tree_truncated = False
        bbox: tuple[int, int, int, int] | None = None
        target_title = "Desktop"
        target_hwnd: int | None = None
        minimized = False

        with auto.UIAutomationInitializerInThread():
            target = self._find_uia_window(
                auto,
                hwnd=int(hwnd) if hwnd is not None else None,
                title_contains=title_filter,
            )

            if target is not None:
                target_title = target.Name or ""
                target_hwnd = int(getattr(target, "NativeWindowHandle", 0) or 0) or None
                minimized = bool(ctypes.windll.user32.IsIconic(target_hwnd)) if (target_hwnd and sys.platform == "win32") else False
                if not minimized:
                    r = target.BoundingRectangle
                    if r is not None and r.width() > 0 and r.height() > 0 and r.left > -10000 and r.top > -10000:
                        bbox = (max(0, r.left), max(0, r.top), r.right, r.bottom)

                elements, visited_nodes, tree_truncated = self._collect_uia_elements(
                    target,
                    max_depth=max_depth,
                    max_elements=max_elements,
                    include_containers=include_containers,
                )

        images: list[tuple[bytes, str]] = []
        screenshot_meta: dict[str, Any] = {"attached": False}
        if want_shot and not minimized:
            icfg = self._tcfg.image
            req_fmt = str(args.get("image_format") or icfg.format).strip().lower()
            if req_fmt not in {"jpeg", "png", "webp"}:
                req_fmt = icfg.format
            img = ImageGrab.grab(bbox=bbox, all_screens=(bbox is not None))
            encoded, mime = _encode_image_for_llm(
                img,
                max_side=icfg.max_side,
                fmt=req_fmt,
                quality=icfg.quality,
            )
            images.append((encoded, mime))
            screenshot_meta = {
                "attached": True,
                "mime_type": mime,
                "bytes": len(encoded),
                "width": img.size[0],
                "height": img.size[1],
            }
        elif not want_shot:
            screenshot_meta["reason"] = "disabled_by_request" if shot_explicit else "disabled_by_default"
        elif minimized:
            screenshot_meta["reason"] = "window_minimized"

        return ToolOutput(
            data={
                "ok": True,
                "window_title": target_title,
                "hwnd": target_hwnd,
                "minimized": minimized,
                "bbox": list(bbox) if bbox else None,
                "screenshot": screenshot_meta,
                "max_depth": max_depth,
                "visited_nodes": visited_nodes,
                "truncated": tree_truncated,
                "element_count": len(elements),
                "elements": elements,
                **({"hint": "Target window is minimized; focus/restore it before capturing screenshot."} if minimized else {}),
            },
            images=images,
        )

    def _execute_single_gui_step(
        self,
        auto_mod: Any,
        step_args: dict[str, Any],
        *,
        default_hwnd: int | None = None,
        default_title: str | None = None,
    ) -> dict[str, Any]:
        action = str(step_args.get("action") or "").strip()
        if not action:
            return {"ok": False, "error": "Missing 'action' in gui_action step"}

        if action == "wait":
            ms = max(0, min(int(step_args.get("ms") if step_args.get("ms") is not None else 250), 5000))
            time.sleep(ms / 1000.0)
            return {"ok": True, "action": "wait", "ms": ms}

        x = step_args.get("x")
        y = step_args.get("y")
        hwnd = step_args.get("hwnd")
        if hwnd is None:
            hwnd = default_hwnd
        title_contains = str(step_args.get("title_contains") or default_title or "").strip()
        control_name = step_args.get("control_name")
        control_type = step_args.get("control_type")
        text = str(step_args.get("text") or "")

        if hwnd is None and title_contains:
            win_found = self._find_uia_window(auto_mod, title_contains=title_contains)
            if win_found is not None:
                hwnd = int(getattr(win_found, "NativeWindowHandle", 0) or 0) or None

        if hwnd is not None:
            win_ctrl = auto_mod.ControlFromHandle(int(hwnd))
            if win_ctrl:
                win_ctrl.SetFocus()

        matched_ctrl = None
        if control_name or control_type:
            matched_ctrl = self._find_uia_control(
                auto_mod,
                hwnd=int(hwnd) if hwnd is not None else None,
                control_name=str(control_name) if control_name else None,
                control_type=str(control_type) if control_type else None,
            )
            if matched_ctrl is None and action in {"click_control", "set_value"}:
                return {
                    "ok": False,
                    "action": action,
                    "error": f"UI control not found (name={control_name!r}, type={control_type!r})",
                }
            if matched_ctrl is not None and (x is None or y is None):
                r = matched_ctrl.BoundingRectangle
                if r is not None and r.width() > 0 and r.height() > 0:
                    x = (r.left + r.right) // 2
                    y = (r.top + r.bottom) // 2

        if action == "focus":
            if matched_ctrl is not None:
                matched_ctrl.SetFocus()
            return {"ok": True, "action": "focus", "hwnd": hwnd}

        if action in {"click", "click_control"}:
            if matched_ctrl is not None and x is None:
                matched_ctrl.Click()
            else:
                if x is None or y is None:
                    return {"ok": False, "action": action, "error": "x and y (or a resolvable control_name) are required"}
                auto_mod.Click(int(x), int(y))
        elif action == "double_click":
            if x is None or y is None:
                return {"ok": False, "action": action, "error": "x and y are required for double_click"}
            auto_mod.DoubleClick(int(x), int(y))
        elif action == "right_click":
            if x is None or y is None:
                return {"ok": False, "action": action, "error": "x and y are required for right_click"}
            auto_mod.RightClick(int(x), int(y))
        elif action == "set_value":
            if matched_ctrl is not None:
                vp = matched_ctrl.GetPattern(auto_mod.PatternId.ValuePattern)
                if vp is not None:
                    vp.SetValue(text)
                    return {"ok": True, "action": "set_value", "method": "ValuePattern", "control": matched_ctrl.Name}
                matched_ctrl.SetFocus()
            ok = _paste_text_preserving_clipboard(auto_mod, text)
            return {"ok": ok, "action": "set_value", "method": "clipboard_paste"}
        elif action in {"type_text", "paste_text"}:
            if matched_ctrl is not None:
                matched_ctrl.SetFocus()
            elif x is not None and y is not None:
                auto_mod.Click(int(x), int(y))
            has_non_ascii = any(ord(ch) > 127 for ch in text)
            use_paste = (action == "paste_text") or bool(step_args.get("paste")) or has_non_ascii
            if use_paste:
                ok = _paste_text_preserving_clipboard(auto_mod, text)
                return {"ok": ok, "action": action, "method": "clipboard_paste_restored", "chars": len(text)}
            auto_mod.SendKeys(text, waitTime=0.02)
            return {"ok": True, "action": action, "method": "send_keys", "chars": len(text)}
        elif action == "hotkey":
            auto_mod.SendKeys(str(step_args.get("keys") or ""), waitTime=0.05)
        elif action == "scroll":
            delta = int(step_args.get("delta") or -3)
            if delta < 0:
                auto_mod.WheelDown(wheelTimes=abs(delta))
            else:
                auto_mod.WheelUp(wheelTimes=abs(delta))
        else:
            return {"ok": False, "action": action, "error": f"Unsupported gui_action: {action}"}

        return {"ok": True, "action": action, "x": x, "y": y, "control": getattr(matched_ctrl, "Name", None)}

    def _capture_post_action_state(
        self,
        auto_mod: Any,
        *,
        hwnd: int | None,
        title_contains: str | None,
        settle_ms: int,
    ) -> dict[str, Any]:
        if settle_ms > 0:
            time.sleep(settle_ms / 1000.0)
        target = self._find_uia_window(auto_mod, hwnd=hwnd, title_contains=title_contains)
        if target is None and hasattr(auto_mod, "GetForegroundControl"):
            with contextlib.suppress(Exception):
                target = auto_mod.GetForegroundControl()
        if target is None:
            return {"window_title": None, "hwnd": hwnd, "element_count": 0, "elements": []}
        elems, visited, truncated = self._collect_uia_elements(
            target,
            max_depth=self._tcfg.gui_state_max_depth,
            max_elements=40,
            include_containers=False,
        )
        return {
            "window_title": (getattr(target, "Name", None) or "")[:160],
            "hwnd": int(getattr(target, "NativeWindowHandle", 0) or 0) or hwnd,
            "element_count": len(elems),
            "visited_nodes": visited,
            "truncated": truncated,
            "elements": elems,
        }

    def _gui_action(self, args: dict[str, Any]) -> ToolOutput:
        import uiautomation as auto

        _ensure_dpi_aware()
        raw_steps = args.get("steps")
        default_hwnd = int(args["hwnd"]) if args.get("hwnd") is not None else None
        default_title = str(args.get("title_contains") or "").strip() or None
        return_state = bool(args.get("return_state", False))
        settle_ms = max(0, min(int(args.get("settle_ms") if args.get("settle_ms") is not None else 250), 3000))

        with auto.UIAutomationInitializerInThread():
            if isinstance(raw_steps, list) and raw_steps:
                t0 = time.perf_counter()
                steps = [s for s in raw_steps[:20] if isinstance(s, dict)]
                if not steps:
                    return ToolOutput({"ok": False, "error": "steps list cannot be empty"}, is_error=True)
                stop_on_error = bool(args.get("stop_on_error", True))
                results: list[dict[str, Any]] = []
                stopped_early = False
                last_hwnd = default_hwnd
                for idx, step in enumerate(steps, 1):
                    st0 = time.perf_counter()
                    if step.get("hwnd") is not None:
                        last_hwnd = int(step["hwnd"])
                    try:
                        res = self._execute_single_gui_step(
                            auto,
                            step,
                            default_hwnd=last_hwnd,
                            default_title=default_title,
                        )
                    except Exception as exc:
                        res = {"ok": False, "action": str(step.get("action") or ""), "error": f"{type(exc).__name__}: {exc}"}
                    res_entry = {
                        "index": idx,
                        "elapsed_ms": round((time.perf_counter() - st0) * 1000.0, 2),
                        **res,
                    }
                    results.append(res_entry)
                    if not res_entry.get("ok") and stop_on_error:
                        stopped_early = idx < len(steps)
                        break

                not_executed = [
                    {"index": i, "action": str(steps[i - 1].get("action") or "")}
                    for i in range(len(results) + 1, len(steps) + 1)
                ]
                all_ok = all(bool(r.get("ok")) for r in results) and not not_executed
                payload: dict[str, Any] = {
                    "ok": all_ok,
                    "batch": True,
                    "total_steps": len(steps),
                    "executed_count": len(results),
                    "stopped_early": stopped_early,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "results": results,
                    "not_executed": not_executed,
                }
                if return_state:
                    payload["post_state"] = self._capture_post_action_state(
                        auto,
                        hwnd=last_hwnd,
                        title_contains=default_title,
                        settle_ms=settle_ms,
                    )
                return ToolOutput(payload, is_error=not all_ok)

            res = self._execute_single_gui_step(
                auto,
                args,
                default_hwnd=default_hwnd,
                default_title=default_title,
            )
            if return_state:
                res["post_state"] = self._capture_post_action_state(
                    auto,
                    hwnd=default_hwnd,
                    title_contains=default_title,
                    settle_ms=settle_ms,
                )
            return ToolOutput(res, is_error=not bool(res.get("ok")))

    # ---------- Playwright Local Browser (Isolated Persistent Profiles + Interactive DOM) ----------

    async def _ensure_pw_manager(self) -> Any:
        from playwright.async_api import async_playwright

        if self._pw_manager is None:
            self._pw_manager = await async_playwright().start()
        return self._pw_manager

    async def _ensure_browser(self, *, headless: bool = True) -> Any:
        async with self._pw_lock:
            mgr = await self._ensure_pw_manager()
            existing = self._pw_browsers.get(headless)
            if existing is not None:
                try:
                    if existing.is_connected():
                        return existing
                except Exception:
                    pass
                self._pw_browsers.pop(headless, None)
            browser = await mgr.chromium.launch(headless=headless)
            self._pw_browsers[headless] = browser
            return browser

    async def _ensure_persistent_profile_context(self, profile_name: str, *, headless: bool = True) -> Any:
        if not _PROFILE_NAME_RE.fullmatch(profile_name):
            raise ValueError("profile must match ^[A-Za-z0-9._-]{1,48}$")
        key = f"{profile_name}:{headless}"
        async with self._pw_lock:
            # Close any conflicting context using the same profile directory with a different headless flag
            for other_key, other_ctx in list(self._pw_persistent_contexts.items()):
                if other_key.startswith(f"{profile_name}:") and other_key != key:
                    self._pw_persistent_contexts.pop(other_key, None)
                    for sid, pg in list(self._pw_pages.items()):
                        if pg.context is other_ctx:
                            self._pw_pages.pop(sid, None)
                    with contextlib.suppress(Exception):
                        await other_ctx.close()

            existing = self._pw_persistent_contexts.get(key)
            if existing is not None:
                try:
                    _ = existing.pages  # Verify context still alive
                    return existing
                except Exception:
                    self._pw_persistent_contexts.pop(key, None)
            mgr = await self._ensure_pw_manager()
            prof_root = self._config.resolve_local_path(self._tcfg.browser_profiles_dir) / profile_name
            prof_root.mkdir(parents=True, exist_ok=True)
            ctx = await mgr.chromium.launch_persistent_context(
                user_data_dir=str(prof_root),
                headless=headless,
                viewport={"width": 1440, "height": 960},
            )
            self._pw_persistent_contexts[key] = ctx
            return ctx

    async def _browser_open(self, args: dict[str, Any]) -> ToolOutput:
        url = str(args.get("url") or "").strip()
        if not url:
            return ToolOutput({"ok": False, "error": "url is required"}, is_error=True)
        sid = str(args.get("session_id") or "default")
        headless = bool(args.get("headless", True))
        wait_until = str(args.get("wait_until") or "domcontentloaded")
        profile = str(args.get("profile") or "").strip() or None

        page = self._pw_pages.get(sid)
        if page is not None:
            try:
                if page.is_closed():
                    page = None
                elif page.context.browser is not None and not page.context.browser.is_connected():
                    page = None
            except Exception:
                page = None

        if page is None or profile is not None:
            if profile is not None:
                ctx = await self._ensure_persistent_profile_context(profile, headless=headless)
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            else:
                browser = await self._ensure_browser(headless=headless)
                ctx = await browser.new_context(viewport={"width": 1440, "height": 960})
                page = await ctx.new_page()
            self._pw_pages[sid] = page

        await page.goto(url, wait_until=wait_until, timeout=30_000)
        return ToolOutput({
            "ok": True,
            "session_id": sid,
            "profile": profile,
            "headless": headless,
            "url": page.url,
            "title": await page.title(),
        })

    async def _browser_snapshot(self, args: dict[str, Any]) -> ToolOutput:
        self._pw_last_used = time.monotonic()
        sid = str(args.get("session_id") or "default")
        page = self._pw_pages.get(sid)
        if page is None or page.is_closed():
            return ToolOutput({"ok": False, "error": f"No active browser session '{sid}' (call browser_open first)"}, is_error=True)

        text = ""
        text_offset = max(0, int(args.get("text_offset") or 0))
        max_text_chars = max(200, min(int(args.get("max_text_chars") or self._tcfg.browser_text_max_chars), 50_000))
        total_text_chars = 0
        has_more_text = False
        next_text_offset: int | None = None
        if bool(args.get("include_text", True)):
            full_text = await page.inner_text("body")
            total_text_chars = len(full_text)
            text = full_text[text_offset : text_offset + max_text_chars]
            has_more_text = (text_offset + len(text)) < total_text_chars
            next_text_offset = (text_offset + len(text)) if has_more_text else None

        elements: list[dict[str, Any]] = []
        if bool(args.get("include_elements", True)):
            with contextlib.suppress(Exception):
                elements = await page.evaluate(
                    """() => {
                        const nodes = Array.from(document.querySelectorAll(
                            'a[href], button, input, textarea, select, [role="button"], [role="link"]'
                        ));
                        const out = [];
                        for (const el of nodes) {
                            if (out.length >= 60) break;
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) continue;
                            const tag = el.tagName.toLowerCase();
                            const label = (el.innerText || el.value || el.placeholder || el.getAttribute('aria-label') || '').trim().slice(0, 80);
                            let sel = tag;
                            if (el.id) sel = '#' + CSS.escape(el.id);
                            else if (el.getAttribute('name')) sel = `${tag}[name="${el.getAttribute('name')}"]`;
                            else if (el.getAttribute('aria-label')) sel = `${tag}[aria-label="${el.getAttribute('aria-label')}"]`;
                            else if (label && (tag === 'button' || tag === 'a')) sel = `${tag}:has-text("${label.slice(0, 32).replace(/"/g, '\\"')}")`;
                            out.push({ tag, type: el.type || null, text: label, selector: sel });
                        }
                        return out;
                    }"""
                )

        images: list[tuple[bytes, str]] = []
        want_shot = bool(args.get("screenshot", self._tcfg.browser_snapshot_default_screenshot))
        if want_shot:
            icfg = self._tcfg.image
            full_page = bool(args.get("full_page", False))
            if icfg.format == "jpeg":
                raw_shot = await page.screenshot(full_page=full_page, type="jpeg", quality=icfg.quality)
            else:
                raw_shot = await page.screenshot(full_page=full_page, type="png")
            encoded, mime = await asyncio.to_thread(
                _encode_image_for_llm,
                raw_shot,
                max_side=icfg.max_side,
                fmt=icfg.format,
                quality=icfg.quality,
            )
            images.append((encoded, mime))

        return ToolOutput(
            data={
                "ok": True,
                "session_id": sid,
                "url": page.url,
                "title": await page.title(),
                "text": text,
                "text_offset": text_offset,
                "total_text_chars": total_text_chars,
                "has_more_text": has_more_text,
                "next_text_offset": next_text_offset,
                "interactive_elements": elements,
            },
            images=images,
        )

    async def _browser_act(self, args: dict[str, Any]) -> ToolOutput:
        sid = str(args.get("session_id") or "default")
        page = self._pw_pages.get(sid)
        if page is None or page.is_closed():
            return ToolOutput({"ok": False, "error": f"No active browser session '{sid}'"}, is_error=True)

        action = str(args.get("action") or "")
        selector = str(args.get("selector") or "")
        if action == "click":
            await page.click(selector, timeout=15_000)
        elif action == "fill":
            await page.fill(selector, str(args.get("text") or ""), timeout=15_000)
        elif action == "press":
            if selector:
                await page.press(selector, str(args.get("key") or "Enter"), timeout=15_000)
            else:
                await page.keyboard.press(str(args.get("key") or "Enter"))
        elif action == "goto":
            await page.goto(str(args.get("url") or ""), wait_until="domcontentloaded", timeout=30_000)
        elif action == "wait":
            await page.wait_for_timeout(max(50, min(int(args.get("ms") or 1000), 15_000)))
        elif action == "scroll":
            await page.mouse.wheel(0, int(args.get("delta_y") or 500))
        else:
            return ToolOutput({"ok": False, "error": f"Unsupported browser action: {action}"}, is_error=True)

        return ToolOutput({"ok": True, "session_id": sid, "action": action, "url": page.url, "title": await page.title()})

    async def _browser_close(self, args: dict[str, Any]) -> ToolOutput:
        sid = str(args.get("session_id") or "default")
        if sid == "*":
            await self.close_browsers()
            return ToolOutput({"ok": True, "closed": "all"})
        page = self._pw_pages.pop(sid, None)
        if page is not None and not page.is_closed():
            ctx = page.context
            is_persistent = ctx in self._pw_persistent_contexts.values()
            with contextlib.suppress(Exception):
                if is_persistent:
                    for k, v in list(self._pw_persistent_contexts.items()):
                        if v is ctx:
                            self._pw_persistent_contexts.pop(k, None)
                await ctx.close()
        return ToolOutput({"ok": True, "closed": sid})

    # ---------- Dispatch & Shutdown ----------

    async def call(self, tool_name: str, arguments: dict[str, Any] | None) -> ToolOutput:
        if not self.is_tool_enabled(tool_name):
            return ToolOutput({"ok": False, "error": f"Tool '{tool_name}' is disabled"}, is_error=True)
        args = arguments or {}

        if self._native.handles(tool_name):
            res = await self._native.call(tool_name, args)
            return ToolOutput(res, is_error=not bool(res.get("ok", True)))

        sync_handlers = {
            "file_read": lambda: self._file_read(args),
            "file_outline": lambda: self._file_outline(args),
            "file_write": lambda: self._file_write(args),
            "file_edit": lambda: self._file_edit(args),
            "file_patch": lambda: self._file_patch(args),
            "file_delete": lambda: self._file_delete(args),
            "file_list": lambda: self._file_list(args),
            "file_tree": lambda: self._file_tree(args),
            "file_grep": lambda: self._file_grep(args),
            "image_view": lambda: self._image_view(args),
            "git_checkpoint": lambda: self._git_checkpoint(args),
            "run_shell": lambda: self._run_shell(args),
            "run_python": lambda: self._run_python(args),
            "job_start": lambda: self._job_start(args),
            "job_list": lambda: self._job_list(),
            "job_tail": lambda: self._job_tail(args),
            "job_stop": lambda: self._job_stop(args),
            "job_cleanup": lambda: self._job_cleanup(args),
        }
        if self._gui_available:
            sync_handlers.update({
                "gui_list": lambda: self._gui_list(),
                "gui_state": lambda: self._gui_state(args),
                "gui_action": lambda: self._gui_action(args),
            })

        if tool_name in sync_handlers:
            long_tools = {
                "run_shell",
                "run_python",
                "git_checkpoint",
                "job_start",
                "job_list",
                "job_tail",
                "job_stop",
                "job_cleanup",
                "gui_state",
                "gui_action",
            }
            pool = self._long_pool if tool_name in long_tools else self._io_pool
            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(pool, sync_handlers[tool_name])
            except Exception as exc:
                return ToolOutput({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, is_error=True)

        if self._browser_available:
            async_handlers = {
                "browser_open": self._browser_open,
                "browser_snapshot": self._browser_snapshot,
                "browser_act": self._browser_act,
                "browser_close": self._browser_close,
            }
            if tool_name in async_handlers:
                self._pw_last_used = time.monotonic()
                try:
                    return await async_handlers[tool_name](args)
                except Exception as exc:
                    return ToolOutput({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, is_error=True)

        return ToolOutput({"ok": False, "error": f"Unknown tool: {tool_name}"}, is_error=True)

    def is_readonly_tool(self, tool_name: str) -> bool:
        if not self._readonly_tools_cache:
            self.tool_schemas()
        return tool_name in self._readonly_tools_cache and self.is_tool_enabled(tool_name)

    def close(self) -> None:
        self.kill_all_jobs()
        if self._shell_pool is not None:
            with contextlib.suppress(Exception):
                self._shell_pool.close()
        if self._py_kernels is not None:
            with contextlib.suppress(Exception):
                self._py_kernels.close()
        for pool in (self._io_pool, self._long_pool, self._read_fanout_pool):
            with contextlib.suppress(Exception):
                pool.shutdown(wait=False, cancel_futures=True)

    def kill_all_jobs(self) -> int:
        killed = 0
        with self._jobs_lock:
            for job in self._jobs.values():
                if job.process.poll() is None:
                    _kill_pid_tree(job.process.pid, job.process)
                    killed += 1
        if self._shell_pool is not None:
            with contextlib.suppress(Exception):
                self._shell_pool.reset()
        if self._py_kernels is not None:
            with contextlib.suppress(Exception):
                self._py_kernels.reset_all()
        return killed

    def is_browser_idle(self, idle_seconds: float) -> bool:
        if idle_seconds <= 0:
            return False
        has_active = bool(self._pw_pages or self._pw_browsers or self._pw_persistent_contexts or self._pw_manager)
        if not has_active or self._pw_last_used <= 0:
            return False
        return (time.monotonic() - self._pw_last_used) >= idle_seconds

    async def close_browsers(self) -> None:
        async with self._pw_lock:
            for page in list(self._pw_pages.values()):
                with contextlib.suppress(Exception):
                    if not page.is_closed():
                        await page.context.close()
            self._pw_pages.clear()
            for ctx in list(self._pw_persistent_contexts.values()):
                with contextlib.suppress(Exception):
                    await ctx.close()
            self._pw_persistent_contexts.clear()
            for br in list(self._pw_browsers.values()):
                with contextlib.suppress(Exception):
                    await br.close()
            self._pw_browsers.clear()
            if self._pw_manager is not None:
                with contextlib.suppress(Exception):
                    await self._pw_manager.stop()
                self._pw_manager = None
