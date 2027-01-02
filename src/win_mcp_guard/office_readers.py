from __future__ import annotations

import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_XLSX_COL_RE = re.compile(r"^([A-Za-z]+)")
_XLSX_MAX_COLS_PER_ROW = 256
_OOXML_MAX_MEMBER_BYTES = 32 * 1024 * 1024  # 32 MB per XML member (prevents ZIP bomb OOM)
_OOXML_MAX_TOTAL_BYTES = 128 * 1024 * 1024  # 128 MB cumulative uncompressed budget per archive
_DOCX_MAX_GRID_SPAN = 64
_XLSX_DATE_FMT_IDS = frozenset({14, 15, 16, 17, 27, 28, 29, 30, 31, 36, 50, 51, 52, 53, 54, 55, 56, 57, 58})
_XLSX_TIME_FMT_IDS = frozenset({18, 19, 20, 21, 32, 33, 45, 46, 47})
_XLSX_DATETIME_FMT_IDS = frozenset({22})
_XLSX_QUOTED_RE = re.compile(r'"[^"]*"')
_XLSX_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_XLSX_ELAPSED_TIME_RE = re.compile(r"\[(?:h+|m+|s+)\]", re.IGNORECASE)
_XLSX_ESCAPE_PAD_RE = re.compile(r"\\.|\*.|_.")
_MC_FALLBACK_TAG = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _validate_zip_limits(zf: zipfile.ZipFile) -> None:
    """Reject maliciously crafted ZIP bombs before reading XML entries into memory."""
    total_uncompressed = 0
    for info in zf.infolist():
        if info.file_size > _OOXML_MAX_MEMBER_BYTES and info.filename.lower().endswith((".xml", ".rels")):
            raise ValueError(
                f"OOXML member '{info.filename}' exceeds safe size limit ({info.file_size} bytes)"
            )
        total_uncompressed += max(0, int(info.file_size))
        if total_uncompressed > _OOXML_MAX_TOTAL_BYTES:
            raise ValueError(
                f"Office archive uncompressed size exceeds safe limit ({_OOXML_MAX_TOTAL_BYTES} bytes)"
            )


def _safe_zip_read(zf: zipfile.ZipFile, name: str, *, max_bytes: int = _OOXML_MAX_MEMBER_BYTES) -> bytes:
    """Read a ZIP member with a hard streaming byte cap (guards even against spoofed ZIP headers)."""
    with zf.open(name) as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"OOXML member '{name}' exceeded {max_bytes} uncompressed bytes")
    return data


class _BoundedZipStream:
    """Streaming wrapper enforcing per-member and cumulative uncompressed byte caps during iterparse."""

    def __init__(self, stream: Any, member_name: str, member_limit: int, total_remaining: int):
        self._stream = stream
        self._member_name = member_name
        self._member_limit = member_limit
        self._total_remaining = total_remaining
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(size)
        if data:
            n = len(data)
            self.bytes_read += n
            if self.bytes_read > self._member_limit:
                raise ValueError(
                    f"OOXML member '{self._member_name}' exceeded {self._member_limit} uncompressed bytes"
                )
            if self.bytes_read > self._total_remaining:
                raise ValueError(
                    f"Office archive uncompressed size exceeds safe limit ({_OOXML_MAX_TOTAL_BYTES} bytes)"
                )
        return data


def _extract_xlsx_text_excluding_rph(elem: ET.Element, ns: str) -> str:
    """Extract cell text from <si> or <is>, skipping <rPh> phonetic furigana/pinyin runs."""
    rph_tag = f"{ns}rPh"
    t_tag = f"{ns}t"
    parts: list[str] = []

    def walk(node: ET.Element) -> None:
        if node.tag == rph_tag:
            return
        if node.tag == t_tag and node.text:
            parts.append(node.text)
        for child in node:
            walk(child)

    walk(elem)
    return "".join(parts)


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
        styles_root = ET.fromstring(_safe_zip_read(zf, "xl/styles.xml"))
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
        _validate_zip_limits(zf)
        archive_names = set(zf.namelist())
        total_bytes_used = 0
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in archive_names:
            si_tag = f"{ns}si"
            sst_tag = f"{ns}sst"
            sst_root: ET.Element | None = None
            with zf.open("xl/sharedStrings.xml") as ss_fh:
                bounded_ss = _BoundedZipStream(
                    ss_fh,
                    "xl/sharedStrings.xml",
                    _OOXML_MAX_MEMBER_BYTES,
                    _OOXML_MAX_TOTAL_BYTES - total_bytes_used,
                )
                for ev, elem in ET.iterparse(bounded_ss, events=("start", "end")):
                    if ev == "start":
                        if sst_root is None and elem.tag == sst_tag:
                            sst_root = elem
                    elif elem.tag == si_tag:
                        shared_strings.append(_extract_xlsx_text_excluding_rph(elem, ns))
                        elem.clear()
                        if sst_root is not None:
                            sst_root.clear()
                total_bytes_used += bounded_ss.bytes_read

        xf_date_kinds = _parse_xlsx_date_styles(zf, archive_names, ns)

        # Map relationship IDs -> worksheet paths
        rid_to_target: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in archive_names:
            rels_root = ET.fromstring(_safe_zip_read(zf, "xl/_rels/workbook.xml.rels"))
            for rel in rels_root:
                rid = rel.attrib.get("Id")
                target = _normalize_ooxml_target("xl", rel.attrib.get("Target", ""))
                if rid and target:
                    rid_to_target[rid] = target

        date1904 = False
        sheet_entries: list[tuple[str, str, str]] = []
        if "xl/workbook.xml" in archive_names:
            wb_root = ET.fromstring(_safe_zip_read(zf, "xl/workbook.xml"))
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
        sheet_data_tag = f"{ns}sheetData"
        row_tag = f"{ns}row"
        c_tag = f"{ns}c"
        v_tag = f"{ns}v"
        f_tag = f"{ns}f"
        t_tag = f"{ns}t"

        for s_name, s_path, s_state in sheet_entries[:max_sheets]:
            sheet_names.append(s_name)
            is_hidden = s_state in ("hidden", "veryHidden")
            if is_hidden:
                hidden_sheets.append(s_name)
            rows_out: list[str] = []
            row_idx = 0
            sheet_data_el: ET.Element | None = None
            with zf.open(s_path) as sheet_fh:
                bounded_sheet = _BoundedZipStream(
                    sheet_fh,
                    s_path,
                    _OOXML_MAX_MEMBER_BYTES,
                    _OOXML_MAX_TOTAL_BYTES - total_bytes_used,
                )
                for ev, elem in ET.iterparse(bounded_sheet, events=("start", "end")):
                    if ev == "start":
                        if sheet_data_el is None and elem.tag == sheet_data_tag:
                            sheet_data_el = elem
                        continue
                    if elem.tag != row_tag:
                        continue
                    if row_idx >= max_rows_per_sheet:
                        truncated_rows_sheets.append(s_name)
                        rows_out.append(f"... (truncated after {max_rows_per_sheet} rows)")
                        elem.clear()
                        break
                    row_idx += 1
                    col_values: dict[int, str] = {}
                    next_col = 0
                    for c in elem.findall(c_tag):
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
                            v_el = c.find(v_tag)
                            if v_el is not None and v_el.text and v_el.text.isdigit():
                                idx = int(v_el.text)
                                if 0 <= idx < len(shared_strings):
                                    val = shared_strings[idx]
                        elif ctype == "inlineStr":
                            val = _extract_xlsx_text_excluding_rph(c, ns)
                        elif ctype == "b":
                            v_el = c.find(v_tag)
                            if v_el is not None and v_el.text is not None:
                                val = "TRUE" if v_el.text.strip() == "1" else "FALSE"
                        else:
                            v_el = c.find(v_tag)
                            if v_el is not None and v_el.text is not None and v_el.text != "":
                                val = v_el.text
                                if ctype in ("", "n") and xf_date_kinds:
                                    s_attr = c.attrib.get("s", "")
                                    if s_attr.isdigit():
                                        s_idx = int(s_attr)
                                        if 0 <= s_idx < len(xf_date_kinds) and xf_date_kinds[s_idx]:
                                            val = _format_xlsx_serial_date(val, xf_date_kinds[s_idx], date1904=date1904)
                            else:
                                f_el = c.find(f_tag)
                                if f_el is not None and (f_el.text or "").strip():
                                    val = "=" + f_el.text.strip()

                        clean_val = val.replace("\t", " ").replace("\r", " ").replace("\n", " ")
                        if clean_val != "":
                            col_values[col_idx] = clean_val

                    if col_values:
                        max_col = max(col_values)
                        rows_out.append("\t".join(col_values.get(i, "") for i in range(max_col + 1)))
                    elem.clear()
                    if sheet_data_el is not None:
                        sheet_data_el.clear()
                total_bytes_used += bounded_sheet.bytes_read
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


def _extract_pptx_element_lines(
    elem: ET.Element,
    a_ns: str,
    p_ns: str,
    *,
    skip_placeholder_types: frozenset[str] = frozenset(),
) -> list[str]:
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
        _validate_zip_limits(zf)
        archive_names = set(zf.namelist())
        ordered_slides: list[str] = []

        # Resolve true presentation playback order from ppt/presentation.xml + _rels/presentation.xml.rels
        rid_to_target: dict[str, str] = {}
        if "ppt/_rels/presentation.xml.rels" in archive_names:
            rels_root = ET.fromstring(_safe_zip_read(zf, "ppt/_rels/presentation.xml.rels"))
            for rel in rels_root:
                rid = rel.attrib.get("Id")
                target = _normalize_ooxml_target("ppt", rel.attrib.get("Target", ""))
                if rid and target:
                    rid_to_target[rid] = target

        if "ppt/presentation.xml" in archive_names and rid_to_target:
            pres_root = ET.fromstring(_safe_zip_read(zf, "ppt/presentation.xml"))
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
            root = ET.fromstring(_safe_zip_read(zf, slide_path))
            slide_lines = _extract_pptx_element_lines(root, a_ns, p_ns)

            # Extract speaker notes linked from slideN.xml.rels (ignoring slide-number placeholders)
            notes_lines: list[str] = []
            slide_dir = posixpath.dirname(slide_path)
            slide_rels = f"{slide_dir}/_rels/{posixpath.basename(slide_path)}.rels"
            if slide_rels in archive_names:
                try:
                    srels_root = ET.fromstring(_safe_zip_read(zf, slide_rels))
                    for rel in srels_root:
                        rtype = rel.attrib.get("Type", "")
                        target_raw = rel.attrib.get("Target", "")
                        if rtype.lower().endswith("/notesslide") or "notesslides/" in target_raw.lower():
                            notes_target = _normalize_ooxml_target(slide_dir, target_raw)
                            if notes_target and notes_target in archive_names:
                                notes_root = ET.fromstring(_safe_zip_read(zf, notes_target))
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
                        span = max(1, min(int(gs.attrib.get(val_attr, "1")), _DOCX_MAX_GRID_SPAN))
                    except ValueError:
                        span = 1
                vm = tc_pr.find(v_merge_tag)
                if vm is not None and vm.attrib.get(val_attr, "") != "restart":
                    is_vmerge_cont = True
            if is_vmerge_cont:
                cell_text = ""
            else:
                cell_parts = [
                    t.replace("\n", " / ")
                    for p in tc.findall(p_tag)
                    if (t := _extract_docx_xml_para_text(p))
                ]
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

    with zipfile.ZipFile(path, "r") as zf_chk:
        _validate_zip_limits(zf_chk)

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

        # Walk body elements in true document order, recursively expanding <w:sdt> content controls
        p_tag = f"{_W_NS}p"
        tbl_tag = f"{_W_NS}tbl"
        sdt_tag = f"{_W_NS}sdt"
        sdt_content_tag = f"{_W_NS}sdtContent"

        def _iter_body_xml_nodes(container: Any) -> Any:
            for child in container:
                tag = getattr(child, "tag", "")
                if tag == p_tag:
                    yield ("p", child)
                elif tag == tbl_tag:
                    yield ("tbl", child)
                elif tag == sdt_tag:
                    sdt_content = child.find(sdt_content_tag)
                    if sdt_content is not None:
                        yield from _iter_body_xml_nodes(sdt_content)
                elif tag == sdt_content_tag:
                    yield from _iter_body_xml_nodes(child)

        for kind, node in _iter_body_xml_nodes(doc.element.body):
            if kind == "p":
                item = DocxParagraph(node, doc)
                txt = (item.text or "").strip()
                if txt:
                    para_count += 1
                    blocks.append(("p", txt))
                tb_lines = _extract_docx_textboxes_from_el(node)
                for tb in tb_lines:
                    para_count += 1
                    blocks.append(("p", tb))
            elif kind == "tbl":
                table_count += 1
                if table_count > max_tables:
                    if not truncated:
                        truncated = True
                        blocks.append(("meta", f"... (truncated after {max_tables} tables)"))
                    continue
                t_lines = _format_docx_table(DocxTable(node, doc))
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
            _validate_zip_limits(zf)
            if "word/document.xml" not in zf.namelist():
                raise ValueError("Missing word/document.xml in .docx archive")
            root = ET.fromstring(_safe_zip_read(zf, "word/document.xml"))
            body = root.find(f"{_W_NS}body")
            if body is None:
                raise ValueError("Missing w:body in word/document.xml")
            p_tag = f"{_W_NS}p"
            tbl_tag = f"{_W_NS}tbl"
            sdt_tag = f"{_W_NS}sdt"
            sdt_content_tag = f"{_W_NS}sdtContent"

            def _iter_et_nodes(container: ET.Element) -> Any:
                for child in container:
                    if child.tag == p_tag:
                        yield ("p", child)
                    elif child.tag == tbl_tag:
                        yield ("tbl", child)
                    elif child.tag == sdt_tag:
                        sc = child.find(sdt_content_tag)
                        if sc is not None:
                            yield from _iter_et_nodes(sc)
                    elif child.tag == sdt_content_tag:
                        yield from _iter_et_nodes(child)

            for kind, child in _iter_et_nodes(body):
                if kind == "p":
                    txt = _extract_docx_xml_para_text(child)
                    if txt:
                        para_count += 1
                        blocks.append(("p", txt))
                    for tb in _extract_docx_textboxes_from_el(child):
                        para_count += 1
                        blocks.append(("p", tb))
                elif kind == "tbl":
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
