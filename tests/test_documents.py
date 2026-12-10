from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from win_mcp_guard.document_readers import extract_document_text
from tests.platform.app import GuardHarness

pytestmark = pytest.mark.core

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _zip(path: Path, members: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in members.items():
            archive.writestr(name, text)


def test_office_extractors_and_cache(tmp_path):
    cache = tmp_path / "cache"
    docx = tmp_path / "hello.docx"
    _zip(docx, {"word/document.xml": f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Hello DOCX</w:t></w:r></w:p></w:body></w:document>'})
    first = extract_document_text(docx, cache_dir=cache)
    assert first["ok"] and "Hello DOCX" in first["text"] and first["cached"] is False
    second = extract_document_text(docx, cache_dir=cache)
    assert second["ok"] and second["cached"] is True
    next(cache.glob("*.json")).write_text("{broken", encoding="utf-8")
    rebuilt = extract_document_text(docx, cache_dir=cache)
    assert rebuilt["ok"] and rebuilt["cached"] is False and "Hello DOCX" in rebuilt["text"]

    xlsx = tmp_path / "hello.xlsx"
    _zip(xlsx, {"xl/worksheets/sheet1.xml": f'<worksheet xmlns="{S[1:-1]}"><sheetData><row><c t="inlineStr"><is><t>Hello XLSX</t></is></c></row></sheetData></worksheet>'})
    x = extract_document_text(xlsx)
    assert x["ok"] and "Hello XLSX" in x["text"]

    pptx = tmp_path / "hello.pptx"
    _zip(pptx, {"ppt/slides/slide1.xml": f'<sld xmlns:a="{A[1:-1]}"><a:p><a:r><a:t>Hello PPTX</a:t></a:r></a:p></sld>'})
    p = extract_document_text(pptx)
    assert p["ok"] and "Hello PPTX" in p["text"]


def test_pdf_and_document_read_file(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    pdf = tmp_path / "blank.pdf"
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    with pdf.open("wb") as handle:
        writer.write(handle)
    result = extract_document_text(pdf)
    assert result["ok"]
    oversize = tmp_path / "big.pdf"
    oversize.write_bytes(b"x" * 10_000_001)
    too_large = extract_document_text(oversize)
    assert not too_large["ok"] and too_large["code"] == "DOCUMENT_TOO_LARGE"


async def test_read_file_uses_document_reader(tmp_path):
    async with GuardHarness(tmp_path) as h:
        docx = h.workspace / "hello.docx"
        _zip(docx, {"word/document.xml": f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Workspace DOCX</w:t></w:r></w:p></w:body></w:document>'})
        result = await h.call("read_file", {"Path": "hello.docx"})
        assert not result["is_error"], result
        assert "Workspace DOCX" in result["data"]["content"]
        assert result["data"]["encoding"] == "text"
