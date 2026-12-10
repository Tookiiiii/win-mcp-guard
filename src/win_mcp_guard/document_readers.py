"""Office / PDF text extraction for ``read_file`` (stdlib-only where possible).

Formats: ``.docx`` (zip + ElementTree), ``.xlsx`` / ``.pptx`` (zip + ElementTree),
``.pdf`` (optional ``pypdf`` from the ``documents`` extra).

All output is deterministic plain text; binary payloads are never returned.
Results may be cached only when the caller passes a ``cache_dir``; error
results are never cached.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

DOCUMENT_SUFFIXES = frozenset({".docx", ".xlsx", ".pptx", ".pdf"})
PDF_INSTALL_HINT = "pip install win-mcp-guard[documents]"

DEFAULT_MAX_BYTES = 10_000_000
DEFAULT_CACHE_TTL_S = 86_400
DEFAULT_MAX_SHEETS = 50
DEFAULT_MAX_ROWS_PER_SHEET = 2000
DEFAULT_MAX_SLIDES = 200
DEFAULT_MAX_PAGES = 200
# A single decompressed zip member larger than this is refused (decompression bomb guard).
_MAX_MEMBER_BYTES = 256 * 1024 * 1024

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_SLIDE_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_CACHE_FILE_RE = re.compile(r"^([0-9a-f]{64})\.json$")


# ---------- Public API ----------


def is_document_path(path: Path | str) -> bool:
    """True for ``.docx``/``.xlsx``/``.pptx``/``.pdf`` (case-insensitive)."""
    return Path(path).suffix.lower() in DOCUMENT_SUFFIXES


def extract_document_text(
    path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    cache_dir: Path | None = None,
    cache_ttl_s: int = DEFAULT_CACHE_TTL_S,
) -> dict[str, Any]:
    """Extract plain text from a supported document.

    Success: ``{ok, path, format, text, bytes, truncated, cached}``.
    Failure: ``{ok: False, path, code, error}``.
    """
    path_str = str(path)
    suffix = path.suffix.lower()
    if suffix not in DOCUMENT_SUFFIXES:
        return _failure(path_str, "UNSUPPORTED_FORMAT", f"Not a supported document format: {suffix or '<none>'}")

    try:
        st = path.stat()
    except OSError as exc:
        return _failure(path_str, "FILE_NOT_FOUND", f"Cannot stat file: {exc}")
    if not path.is_file():
        return _failure(path_str, "NOT_A_FILE", f"Path is not a regular file: {path}")
    size = st.st_size
    if size > max_bytes:
        return _failure(
            path_str,
            "DOCUMENT_TOO_LARGE",
            f"Document is {size} bytes, above the {max_bytes} byte limit",
        )

    cache_file: Path | None = None
    key: str | None = None
    if cache_dir is not None:
        key = _cache_key(path, st.st_mtime_ns, size, max_bytes)
        cache_file = cache_dir / f"{key}.json"
        cached = _cache_load(cache_file, cache_ttl_s)
        if cached is not None:
            cached["cached"] = True
            return cached

    started = time.monotonic()
    try:
        text, truncated = _EXTRACTORS[suffix](path, max_bytes)
    except _ExtractionError as exc:
        return _failure(path_str, exc.code, exc.error)
    except (zipfile.BadZipFile, ET.ParseError) as exc:
        return _failure(path_str, "MALFORMED_DOCUMENT", f"Malformed {suffix[1:]} file: {exc}")
    except OSError as exc:
        return _failure(path_str, "READ_ERROR", f"Cannot read file: {exc}")
    except Exception as exc:  # noqa: BLE001 - third-party/zip internals may raise anything
        return _failure(path_str, "EXTRACTION_FAILED", f"Failed to extract {suffix[1:]}: {exc}")

    result: dict[str, Any] = {
        "ok": True,
        "path": path_str,
        "format": suffix[1:],
        "text": text,
        "bytes": size,
        "truncated": truncated,
        "cached": False,
    }
    if cache_dir is not None and cache_file is not None and key is not None:
        _cache_store(cache_dir, cache_file, key, result, st.st_mtime_ns, size, max_bytes, started)
    return result


# ---------- Shared helpers ----------


class _ExtractionError(Exception):
    def __init__(self, code: str, error: str) -> None:
        super().__init__(error)
        self.code = code
        self.error = error


def _failure(path_str: str, code: str, error: str) -> dict[str, Any]:
    return {"ok": False, "path": path_str, "code": code, "error": error}


def _clean_line(text: str) -> str:
    return " ".join(text.replace("\t", " ").split())


def _open_zip(path: Path, fmt: str) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(path, "r")
    except zipfile.BadZipFile as exc:
        raise _ExtractionError("MALFORMED_DOCUMENT", f"Not a valid {fmt} (zip) file: {exc}") from exc


def _read_member(zf: zipfile.ZipFile, name: str) -> bytes:
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise _ExtractionError("MALFORMED_DOCUMENT", f"Missing required part: {name}") from exc
    if info.file_size > _MAX_MEMBER_BYTES:
        raise _ExtractionError(
            "MALFORMED_DOCUMENT",
            f"Part {name} is {info.file_size} bytes, above the {_MAX_MEMBER_BYTES} byte member limit",
        )
    try:
        return zf.read(name)
    except (zipfile.BadZipFile, RuntimeError, OSError, EOFError) as exc:
        raise _ExtractionError("MALFORMED_DOCUMENT", f"Cannot read part {name}: {exc}") from exc


def _parse_xml(data: bytes, name: str) -> ET.Element:
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise _ExtractionError("MALFORMED_DOCUMENT", f"Cannot parse XML part {name}: {exc}") from exc


def _relationships(zf: zipfile.ZipFile, rels_name: str, base_dir: str) -> dict[str, str]:
    """Map relationship Id -> package path (relative to base_dir for relative targets)."""
    if rels_name not in zf.namelist():
        return {}
    root = _parse_xml(_read_member(zf, rels_name), rels_name)
    mapping: dict[str, str] = {}
    for rel in root.iter(f"{_PKG_REL_NS}Relationship"):
        rid = rel.attrib.get("Id")
        target = rel.attrib.get("Target", "")
        if not rid or not target or rel.attrib.get("TargetMode") == "External":
            continue
        if target.startswith("/"):
            resolved = target.lstrip("/")
        else:
            resolved = f"{base_dir}/{target}" if base_dir else target
        mapping[rid] = _norm_package_path(resolved)
    return mapping


def _norm_package_path(target: str) -> str:
    parts: list[str] = []
    for part in target.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


# ---------- .docx ----------


def _extract_docx(path: Path, max_bytes: int) -> tuple[str, bool]:
    del max_bytes  # enforced before extraction by the caller
    with _open_zip(path, "docx") as zf:
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            raise _ExtractionError("MALFORMED_DOCUMENT", "DOCX has no word/document.xml")
        root = _parse_xml(_read_member(zf, "word/document.xml"), "word/document.xml")

    lines: list[str] = []
    _walk_docx_body(root, lines)
    return "\n".join(lines), False


def _walk_docx_body(node: ET.Element, lines: list[str]) -> None:
    tag = node.tag
    if tag == f"{_W_NS}tbl":
        _collect_docx_table(node, lines)
        return
    if tag == f"{_W_NS}p":
        parts: list[str] = []
        _collect_docx_runs(node, parts)
        for line in "".join(parts).split("\n"):
            if line.strip():
                lines.append(line)
        # Text boxes / shapes hold nested block content inside paragraph runs.
        for child in node:
            if child.tag != f"{_W_NS}pPr":
                _walk_docx_body(child, lines)
        return
    for child in node:
        _walk_docx_body(child, lines)


def _collect_docx_runs(node: ET.Element, parts: list[str]) -> None:
    for child in node:
        tag = child.tag
        if tag == f"{_W_NS}t":
            parts.append(child.text or "")
        elif tag == f"{_W_NS}tab":
            parts.append("\t")
        elif tag in (f"{_W_NS}br", f"{_W_NS}cr"):
            parts.append("\n")
        elif tag in (f"{_W_NS}p", f"{_W_NS}tbl"):
            continue
        else:
            _collect_docx_runs(child, parts)


def _nested_blocks(node: ET.Element) -> list[ET.Element]:
    found: list[ET.Element] = []
    for child in node:
        if child.tag in (f"{_W_NS}p", f"{_W_NS}tbl"):
            found.append(child)
        else:
            found.extend(_nested_blocks(child))
    return found


def _collect_docx_table(table: ET.Element, lines: list[str]) -> None:
    for row in table.iter(f"{_W_NS}tr"):
        # Only direct cell rows of this table are read; nested tables are flattened into the cell.
        cells: list[str] = []
        for cell in row.findall(f"{_W_NS}tc"):
            cell_lines: list[str] = []
            for para in cell.iter(f"{_W_NS}p"):
                parts: list[str] = []
                _collect_docx_runs(para, parts)
                text = "".join(parts).strip()
                if text:
                    cell_lines.append(" ".join(text.split()))
            cells.append(" / ".join(cell_lines))
        if any(cells):
            lines.append("\t".join(cells))


# ---------- .xlsx ----------


def _extract_xlsx(
    path: Path,
    max_bytes: int,
    *,
    max_sheets: int = DEFAULT_MAX_SHEETS,
    max_rows_per_sheet: int = DEFAULT_MAX_ROWS_PER_SHEET,
) -> tuple[str, bool]:
    del max_bytes
    truncated = False
    with _open_zip(path, "xlsx") as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            shared = _xlsx_shared_strings(_read_member(zf, "xl/sharedStrings.xml"))

        sheets = _xlsx_sheet_entries(zf, names)
        if not sheets:
            raise _ExtractionError("MALFORMED_DOCUMENT", "XLSX has no worksheets")
        if len(sheets) > max_sheets:
            truncated = True
            sheets = sheets[:max_sheets]

        sections: list[str] = []
        for sheet_name, part in sheets:
            rows: list[str] = []
            row_count = 0
            root = _parse_xml(_read_member(zf, part), part)
            for row in root.iter(f"{_S_NS}row"):
                if row_count >= max_rows_per_sheet:
                    truncated = True
                    rows.append(f"... (truncated after {max_rows_per_sheet} rows)")
                    break
                row_count += 1
                cells = [_clean_line(_xlsx_cell_text(c, shared)) for c in row.findall(f"{_S_NS}c")]
                while cells and not cells[-1]:
                    cells.pop()
                if any(cells):
                    rows.append("\t".join(cells))
            sections.append(f"=== Sheet: {sheet_name} ===\n" + "\n".join(rows))

    return "\n\n".join(sections), truncated


def _xlsx_shared_strings(data: bytes) -> list[str]:
    root = _parse_xml(data, "xl/sharedStrings.xml")
    strings: list[str] = []
    for si in root.iter(f"{_S_NS}si"):
        strings.append("".join(t.text or "" for t in si.iter(f"{_S_NS}t")))
    return strings


def _xlsx_sheet_entries(zf: zipfile.ZipFile, names: set[str]) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    if "xl/workbook.xml" in names:
        rels = _relationships(zf, "xl/_rels/workbook.xml.rels", "xl")
        root = _parse_xml(_read_member(zf, "xl/workbook.xml"), "xl/workbook.xml")
        for index, sheet in enumerate(root.iter(f"{_S_NS}sheet")):
            name = sheet.attrib.get("name") or f"Sheet{index + 1}"
            part = rels.get(sheet.attrib.get(f"{_REL_NS}id", ""))
            if not part:
                state = sheet.attrib.get("state", "")
                if state in ("hidden", "veryHidden"):
                    continue
                part = f"xl/worksheets/sheet{index + 1}.xml"
            if part in names:
                entries.append((name, part))
    if not entries:
        for name in sorted(names):
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
                entries.append((Path(name).stem, name))
    return entries


def _xlsx_cell_text(cell: ET.Element, shared: list[str]) -> str:
    cell_type = cell.attrib.get("t", "")
    if cell_type == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{_S_NS}t"))
    value = cell.find(f"{_S_NS}v")
    raw = value.text if value is not None and value.text is not None else ""
    if cell_type == "s":
        try:
            index = int(raw)
        except ValueError:
            return ""
        return shared[index] if 0 <= index < len(shared) else ""
    if cell_type == "b":
        return "TRUE" if raw == "1" else "FALSE" if raw == "0" else raw
    return raw


# ---------- .pptx ----------


def _extract_pptx(path: Path, max_bytes: int, *, max_slides: int = DEFAULT_MAX_SLIDES) -> tuple[str, bool]:
    del max_bytes
    truncated = False
    with _open_zip(path, "pptx") as zf:
        slides: list[tuple[int, str]] = []
        for name in zf.namelist():
            match = _SLIDE_RE.match(name)
            if match:
                slides.append((int(match.group(1)), name))
        if not slides:
            raise _ExtractionError("MALFORMED_DOCUMENT", "PPTX has no slides")
        slides.sort()
        if len(slides) > max_slides:
            truncated = True
            slides = slides[:max_slides]

        sections: list[str] = []
        for number, part in slides:
            root = _parse_xml(_read_member(zf, part), part)
            paragraphs: list[str] = []
            for para in root.iter(f"{_A_NS}p"):
                # Paragraphs never nest in DrawingML; direct runs only (avoids double counting).
                line = _clean_line("".join(t.text or "" for t in para.findall(f"{_A_NS}r/{_A_NS}t")))
                if line:
                    paragraphs.append(line)
            sections.append(f"--- Slide {number} ---\n" + "\n".join(paragraphs))

    return "\n\n".join(sections), truncated


# ---------- .pdf ----------


def _extract_pdf(path: Path, max_bytes: int, *, max_pages: int = DEFAULT_MAX_PAGES) -> tuple[str, bool]:
    del max_bytes
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise _ExtractionError(
            "MISSING_DEPENDENCY",
            f"PDF extraction requires pypdf ({exc}). Install with: {PDF_INSTALL_HINT}",
        ) from exc

    try:
        reader = PdfReader(str(path))
        page_count = len(reader.pages)
    except Exception as exc:  # noqa: BLE001 - pypdf raises its own error hierarchy
        raise _ExtractionError("MALFORMED_DOCUMENT", f"Malformed PDF: {exc}") from exc

    limit = min(page_count, max_pages)
    sections: list[str] = []
    for index in range(limit):
        try:
            page_text = reader.pages[index].extract_text() or ""
        except Exception as exc:  # noqa: BLE001 - a single broken page must not kill the read
            page_text = f"[page text unavailable: {exc}]"
        sections.append(f"--- Page {index + 1} ---\n" + page_text.strip())
    return "\n\n".join(sections), page_count > limit


_EXTRACTORS = {
    ".docx": _extract_docx,
    ".xlsx": _extract_xlsx,
    ".pptx": _extract_pptx,
    ".pdf": _extract_pdf,
}


# ---------- Cache ----------


def _cache_key(path: Path, mtime_ns: int, size: int, max_bytes: int) -> str:
    material = json.dumps([os.path.abspath(path), mtime_ns, size, max_bytes]).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _cache_load(cache_file: Path, ttl_s: int) -> dict[str, Any] | None:
    try:
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    created_at = payload.get("created_at")
    result = payload.get("result")
    if not isinstance(created_at, (int, float)) or not isinstance(result, dict):
        return None
    if not (0 <= time.time() - created_at <= max(0, ttl_s)):
        return None
    if result.get("ok") is not True or not isinstance(result.get("text"), str):
        return None
    required = {"ok", "path", "format", "text", "bytes", "truncated", "cached"}
    if not required.issubset(result):
        return None
    return result


def _cache_store(
    cache_dir: Path,
    cache_file: Path,
    key: str,
    result: dict[str, Any],
    mtime_ns: int,
    size: int,
    max_bytes: int,
    started: float,
) -> None:
    """Best-effort atomic cache write; never raises and never delays a fast extraction."""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        _prune_cache(cache_dir, current=key)
        # A concurrent reader may cache the same key while this read was running.
        if cache_file.exists() and cache_file.stat().st_mtime >= started:
            return
        payload = json.dumps({"created_at": time.time(), "mtime_ns": mtime_ns, "size": size,
                              "max_bytes": max_bytes, "result": result}, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{key}.", suffix=".tmp", dir=str(cache_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, cache_file)
        finally:
            if os.path.exists(tmp_name):
                with _suppress_oserror():
                    os.unlink(tmp_name)
    except OSError:
        return


def _prune_cache(cache_dir: Path, current: str) -> None:
    try:
        for entry in cache_dir.iterdir():
            if entry.name.startswith(".") and entry.name.endswith(".tmp"):
                if time.time() - entry.stat().st_mtime > 3600:
                    with _suppress_oserror():
                        entry.unlink()
            elif _CACHE_FILE_RE.match(entry.name) and entry.stem != current and entry.stat().st_size == 0:
                with _suppress_oserror():
                    entry.unlink()
    except OSError:
        return


class _suppress_oserror:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return exc_type is not None and issubclass(exc_type, OSError)
