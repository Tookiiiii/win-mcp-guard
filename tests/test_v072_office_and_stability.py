from __future__ import annotations

import builtins
import io
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import docx
import pytest
from docx.oxml import parse_xml
from pypdf import PdfWriter

from win_mcp_guard.config import GuardConfig, PolicyConfig
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.supervisor import ProcessSupervisor
from win_mcp_guard.tools_builtin import (
    BuiltinToolset,
    _classify_xlsx_numfmt,
    _format_xlsx_serial_date,
    _read_docx_text,
    _read_pdf_text,
    _read_pptx_text,
    _read_xlsx_text,
)
from win_mcp_guard.updater import _MANAGED_ARCHIVE_ROOTS


def _make_toolset(tmp_path: Path) -> BuiltinToolset:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = GuardConfig(
        policy=PolicyConfig(
            mode="turbo",
            writable_roots=[str(ws)],
        )
    )
    policy = PolicyEngine(cfg.policy)
    return BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))


# ==================== Word (.docx) ====================


def test_docx_reads_paragraphs_tables_merged_cells_headers_footers_in_order(tmp_path: Path) -> None:
    doc = docx.Document()
    doc.sections[0].header.paragraphs[0].text = "CONFIDENTIAL REPORT 2026"
    doc.sections[0].footer.paragraphs[0].text = "Page Footer Note"

    doc.add_paragraph("Intro paragraph before table")

    tbl = doc.add_table(rows=3, cols=3)
    tbl.cell(0, 0).text = "HeaderMerged"
    tbl.cell(0, 0).merge(tbl.cell(0, 1))
    tbl.cell(0, 2).text = "Amount"
    tbl.cell(1, 0).text = "Item A"
    tbl.cell(1, 1).text = "Qty 2"
    tbl.cell(1, 2).text = "100"
    tbl.cell(2, 0).text = "Item B"
    tbl.cell(2, 1).text = "Qty 5"
    # Vertical merge on col 2 (row 1 -> row 2)
    tbl.cell(1, 2).merge(tbl.cell(2, 2))

    doc.add_paragraph("Conclusion paragraph after table")

    path = tmp_path / "report.docx"
    doc.save(str(path))

    res = _read_docx_text(path)
    assert res["ok"] is True
    assert res["format"] == "docx"
    assert res["tables"] == 1
    assert res["paragraphs"] >= 2
    assert res["truncated"] is False

    content = res["content"]
    assert "[Header]\nCONFIDENTIAL REPORT 2026" in content
    assert "[Footer]\nPage Footer Note" in content

    # Exact body order: intro -> table -> conclusion
    idx_intro = content.index("Intro paragraph before table")
    idx_table = content.index("| HeaderMerged |  | Amount |")
    idx_row1 = content.index("| Item A | Qty 2 | 100 |")
    idx_row2 = content.index("| Item B | Qty 5 |  |")
    idx_outro = content.index("Conclusion paragraph after table")
    assert idx_intro < idx_table < idx_row1 < idx_row2 < idx_outro
    # Merged header must NOT repeat "HeaderMerged" twice
    assert content.count("HeaderMerged") == 1
    assert content.count("100") == 1


def test_docx_textbox_extracts_choice_without_fallback_duplication(tmp_path: Path) -> None:
    doc = docx.Document()
    p = doc.add_paragraph("Main body text")
    alt_xml = parse_xml(
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<mc:Choice Requires=\"wps\">"
        "<w:txbxContent><w:p><w:r><w:t>Textbox Secret Note</w:t></w:r></w:p></w:txbxContent>"
        "</mc:Choice>"
        "<mc:Fallback>"
        "<w:txbxContent><w:p><w:r><w:t>Textbox Secret Note</w:t></w:r></w:p></w:txbxContent>"
        "</mc:Fallback>"
        "</mc:AlternateContent>"
    )
    p._p.append(alt_xml)
    path = tmp_path / "textbox.docx"
    doc.save(str(path))

    res = _read_docx_text(path)
    assert res["ok"] is True
    assert "Main body text" in res["content"]
    assert res["content"].count("Textbox Secret Note") == 1


def test_docx_ooxml_fallback_when_python_docx_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    doc = docx.Document()
    doc.add_paragraph("Fallback Para")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "ColA"
    tbl.cell(0, 1).text = "ColB"
    tbl.cell(1, 0).text = "Val1"
    tbl.cell(1, 1).text = "Val2"
    path = tmp_path / "fallback.docx"
    doc.save(str(path))

    real_import = builtins.__import__

    def fake_import(name: str, *args, **kwargs):
        if name == "docx" or name.startswith("docx."):
            raise ImportError("simulated missing python-docx")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    res = _read_docx_text(path)
    assert res["ok"] is True
    assert res.get("parser") == "ooxml_fallback"
    assert res["tables"] == 1
    assert "Fallback Para" in res["content"]
    assert "| ColA | ColB |" in res["content"]
    assert "| Val1 | Val2 |" in res["content"]


# ==================== Excel (.xlsx) ====================


def _build_styled_xlsx(path: Path, *, date1904: bool = False, extra_sheets: int = 0) -> None:
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    styles_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<styleSheet xmlns="{ns}">'
        '<numFmts count="2">'
        '<numFmt numFmtId="164" formatCode="yyyy&quot;年&quot;m&quot;月&quot;d&quot;日&quot;"/>'
        '<numFmt numFmtId="165" formatCode="#,##0.00"/>'
        "</numFmts>"
        '<cellXfs count="6">'
        '<xf numFmtId="0"/>'    # s=0 general
        '<xf numFmtId="14"/>'   # s=1 built-in date
        '<xf numFmtId="22"/>'   # s=2 built-in datetime
        '<xf numFmtId="21"/>'   # s=3 built-in time
        '<xf numFmtId="164"/>'  # s=4 custom Chinese date
        '<xf numFmtId="165"/>'  # s=5 custom currency/number (NOT date!)
        "</cellXfs>"
        "</styleSheet>"
    )

    wb_pr = '<workbookPr date1904="1"/>' if date1904 else ""
    sheets_xml_parts = [
        f'<sheet name="Main" sheetId="1" r:id="rId1"/>',
        f'<sheet name="SecretCalc" sheetId="2" state="hidden" r:id="rId2"/>',
    ]
    rels_parts = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>',
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>',
    ]
    for i in range(extra_sheets):
        sid = i + 3
        sheets_xml_parts.append(f'<sheet name="Extra{sid}" sheetId="{sid}" r:id="rId{sid}"/>')
        rels_parts.append(
            f'<Relationship Id="rId{sid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{sid}.xml"/>'
        )

    workbook_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<workbook xmlns="{ns}" xmlns:r="{rel_ns}">'
        f"{wb_pr}<sheets>{''.join(sheets_xml_parts)}</sheets></workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{''.join(rels_parts)}</Relationships>"
    )

    # 1900 epoch: 46379 -> 2026-12-23, 46379.5 -> 2026-12-23 12:00:00
    # 1904 epoch: 0 -> 1904-01-01, 1 -> 1904-01-02
    serial_date = "1" if date1904 else "46379"
    serial_dt = "1.5" if date1904 else "46379.5"
    sheet1_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{ns}"><sheetData>'
        '<row r="1">'
        f'<c r="A1" s="1"><v>{serial_date}</v></c>'
        f'<c r="B1" s="2"><v>{serial_dt}</v></c>'
        '<c r="C1" s="3"><v>0.375</v></c>'
        f'<c r="D1" s="4"><v>{serial_date}</v></c>'
        '<c r="E1" s="5"><v>46379.25</v></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2"><f>SUM(E1:E1)</f></c>'
        '<c r="B2"><f>1+2</f><v>3</v></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    sheet2_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{ns}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>HiddenVal</t></is></c></row>'
        "</sheetData></worksheet>"
    )

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)
        for i in range(extra_sheets):
            sid = i + 3
            zf.writestr(f"xl/worksheets/sheet{sid}.xml", sheet2_xml)


def test_xlsx_dates_formulas_hidden_sheets_and_truncation(tmp_path: Path) -> None:
    assert _classify_xlsx_numfmt(14, {}) == "date"
    assert _classify_xlsx_numfmt(22, {}) == "datetime"
    assert _classify_xlsx_numfmt(21, {}) == "time"
    assert _classify_xlsx_numfmt(164, {164: 'yyyy"年"m"月"d"日"'}) == "date"
    assert _classify_xlsx_numfmt(165, {165: "#,##0.00"}) is None
    assert _format_xlsx_serial_date("61", "date") == "1900-03-01"

    xlsx_1900 = tmp_path / "styled_1900.xlsx"
    _build_styled_xlsx(xlsx_1900, date1904=False)
    res = _read_xlsx_text(xlsx_1900)
    assert res["ok"] is True
    assert res["truncated"] is False
    assert res["hidden_sheets"] == ["SecretCalc"]
    assert "2026-12-23\t2026-12-23 12:00:00\t09:00:00\t2026-12-23\t46379.25" in res["content"]
    assert "=SUM(E1:E1)\t3" in res["content"]
    assert "=== Sheet: SecretCalc (hidden) ===" in res["content"]

    # 1904 Mac epoch
    xlsx_1904 = tmp_path / "styled_1904.xlsx"
    _build_styled_xlsx(xlsx_1904, date1904=True)
    res_04 = _read_xlsx_text(xlsx_1904)
    assert "1904-01-02\t1904-01-02 12:00:00\t09:00:00\t1904-01-02\t46379.25" in res_04["content"]

    # Sheet count truncation metadata
    xlsx_many = tmp_path / "many_sheets.xlsx"
    _build_styled_xlsx(xlsx_many, extra_sheets=4)
    res_trunc = _read_xlsx_text(xlsx_many, max_sheets=3)
    assert res_trunc["truncated"] is True
    assert res_trunc["sheet_count"] == 6
    assert res_trunc["returned_sheets"] == 3
    assert "truncated after 3 of 6 sheets" in res_trunc["content"]


# ==================== PowerPoint (.pptx) ====================


def test_pptx_tables_speaker_notes_and_truncation(tmp_path: Path) -> None:
    p_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
    a_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    pres_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<p:presentation xmlns:p="{p_ns}" xmlns:r="{r_ns}">'
        '<p:sldIdLst>'
        '<p:sldId id="256" r:id="rId1"/>'
        '<p:sldId id="257" r:id="rId2"/>'
        "</p:sldIdLst></p:presentation>"
    )
    pres_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
        "</Relationships>"
    )
    slide1_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<p:sld xmlns:p="{p_ns}" xmlns:a="{a_ns}"><p:cSld><p:spTree>'
        '<p:sp><p:txBody><a:p><a:r><a:t>Q4 Comparison</a:t></a:r></a:p></p:txBody></p:sp>'
        '<p:graphicFrame><a:graphic><a:graphicData><a:tbl>'
        '<a:tr>'
        '<a:tc><a:txBody><a:p><a:r><a:t>Metric</a:t></a:r></a:p></a:txBody></a:tc>'
        '<a:tc><a:txBody><a:p><a:r><a:t>Value</a:t></a:r></a:p></a:txBody></a:tc>'
        "</a:tr>"
        '<a:tr>'
        '<a:tc><a:txBody><a:p><a:r><a:t>Latency</a:t></a:r></a:p></a:txBody></a:tc>'
        '<a:tc><a:txBody><a:p><a:r><a:t>17ms</a:t></a:r></a:p></a:txBody></a:tc>'
        "</a:tr>"
        "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
        "</p:spTree></p:cSld></p:sld>"
    )
    slide1_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide1.xml"/>'
        "</Relationships>"
    )
    notes1_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<p:notes xmlns:p="{p_ns}" xmlns:a="{a_ns}"><p:cSld><p:spTree>'
        '<p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>'
        '<p:txBody><a:p><a:r><a:t>Remember to mention 20x speedup</a:t></a:r></a:p></p:txBody></p:sp>'
        '<p:sp><p:nvSpPr><p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr>'
        '<p:txBody><a:p><a:r><a:t>99</a:t></a:r></a:p></p:txBody></p:sp>'
        "</p:spTree></p:cSld></p:notes>"
    )
    slide2_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<p:sld xmlns:p="{p_ns}" xmlns:a="{a_ns}"><p:cSld><p:spTree>'
        '<p:sp><p:txBody><a:p><a:r><a:t>Slide Two Body</a:t></a:r></a:p></p:txBody></p:sp>'
        "</p:spTree></p:cSld></p:sld>"
    )

    path = tmp_path / "deck.pptx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ppt/presentation.xml", pres_xml)
        zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels)
        zf.writestr("ppt/slides/slide1.xml", slide1_xml)
        zf.writestr("ppt/slides/_rels/slide1.xml.rels", slide1_rels)
        zf.writestr("ppt/notesSlides/notesSlide1.xml", notes1_xml)
        zf.writestr("ppt/slides/slide2.xml", slide2_xml)

    res = _read_pptx_text(path)
    assert res["ok"] is True
    assert res["slide_count"] == 2
    assert res["returned_slides"] == 2
    assert res["truncated"] is False
    assert res["notes_slides"] == 1
    assert "| Metric | Value |" in res["content"]
    assert "| Latency | 17ms |" in res["content"]
    assert "[Speaker Notes]\nRemember to mention 20x speedup" in res["content"]
    # Slide-number placeholder "99" must not leak into speaker notes
    assert "99" not in res["content"]

    # Truncation test
    res_trunc = _read_pptx_text(path, max_slides=1)
    assert res_trunc["truncated"] is True
    assert res_trunc["returned_slides"] == 1
    assert "truncated after 1 of 2 slides" in res_trunc["content"]


# ==================== PDF & Legacy Binary Office ====================


def test_pdf_scanned_encrypted_and_truncated(tmp_path: Path) -> None:
    # 1. Blank/scanned 3-page PDF
    blank_pdf = tmp_path / "scanned.pdf"
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)
    with blank_pdf.open("wb") as fh:
        writer.write(fh)

    res = _read_pdf_text(blank_pdf, max_pages=2)
    assert res["ok"] is True
    assert res["pages"] == 3
    assert res["returned_pages"] == 2
    assert res["truncated"] is True
    assert res["likely_scanned"] is True
    assert "scanned" in res["warning"].lower()
    assert "truncated after 2 of 3 pages" in res["content"]

    # 2. Password-protected PDF
    enc_pdf = tmp_path / "locked.pdf"
    w_enc = PdfWriter()
    w_enc.add_blank_page(width=200, height=200)
    w_enc.encrypt("topsecret123")
    with enc_pdf.open("wb") as fh:
        w_enc.write(fh)

    res_enc = _read_pdf_text(enc_pdf)
    assert res_enc["ok"] is False
    assert res_enc["encrypted"] is True
    assert "password-protected" in res_enc["error"].lower()


@pytest.mark.asyncio
async def test_legacy_binary_office_gives_helpful_error(tmp_path: Path) -> None:
    tools = _make_toolset(tmp_path)
    try:
        ws = tmp_path / "ws"
        for ext in (".doc", ".xls", ".ppt"):
            p = ws / f"old{ext}"
            p.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
            out = await tools.call("file_read", {"path": str(p)})
            assert out.data["ok"] is False
            assert "legacy binary office format" in out.data["error"].lower()
            assert "image_view" not in out.data["error"].lower()
    finally:
        tools.close()


# ==================== Supervisor & Installer Integrity ====================


def test_supervisor_stop_delegates_proc_to_unified_killer() -> None:
    runtime = MagicMock()
    runtime.config = GuardConfig()
    sup = ProcessSupervisor(runtime)
    fake_cf = MagicMock(pid=43210)
    fake_lsm = MagicMock(pid=54321)
    sup._cf_proc = fake_cf
    sup._lsm_proc = fake_lsm

    with patch("win_mcp_guard.supervisor._kill_pid_tree") as mock_kill:
        sup.stop_cloudflared()
        sup.stop_upstream()

    mock_kill.assert_any_call(43210, proc=fake_cf)
    mock_kill.assert_any_call(54321, proc=fake_lsm)
    assert sup._cf_proc is None
    assert sup._lsm_proc is None


def test_one_click_installer_files_encoding_and_updater_manifest() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cmd_path = repo_root / "安装WinMCPGuard.cmd"
    ps1_path = repo_root / "scripts" / "Install-WinMCPGuard.ps1"

    assert cmd_path.is_file()
    assert ps1_path.is_file()
    assert "安装WinMCPGuard.cmd" in _MANAGED_ARCHIVE_ROOTS

    cmd_raw = cmd_path.read_bytes()
    # Strictly pure ASCII and CRLF for Windows cmd.exe safety
    cmd_raw.decode("ascii")
    assert b"\r\n" in cmd_raw
    assert b"\n" not in cmd_raw.replace(b"\r\n", b"")

    ps1_raw = ps1_path.read_bytes()
    # Install-WinMCPGuard.ps1 is fetched via `irm ... | iex` in Windows PowerShell 5.1 & pwsh 7:
    # `irm` preserves UTF-8 BOM (U+FEFF) which breaks `param(...)` in `iex`, while non-ASCII without BOM
    # breaks PS 5.1 `-File` on GBK systems. Therefore it MUST be no-BOM pure ASCII + CRLF!
    assert not ps1_raw.startswith(b"\xef\xbb\xbf")
    ps1_raw.decode("ascii")
    assert b"\r\n" in ps1_raw
    assert b"\n" not in ps1_raw.replace(b"\r\n", b"")
