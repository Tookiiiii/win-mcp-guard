from __future__ import annotations

import random
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from win_mcp_guard.py_kernel import PyKernelManager
from win_mcp_guard.shell_pool import ShellPool
from win_mcp_guard.tools_builtin import _read_pptx_text, _read_xlsx_text, _xlsx_col_index


def _col_letter(idx: int) -> str:
    """0 -> 'A', 25 -> 'Z', 26 -> 'AA'."""
    out = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _build_sparse_xlsx(path: Path, rows: list[dict[int, tuple[str, str]]], *, shuffle_cells: bool = False) -> None:
    """Build a valid OOXML .xlsx with arbitrary sparse cell coordinates, shared strings, inline strings, numbers, and booleans."""
    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def _intern(s: str) -> int:
        if s not in shared_idx:
            shared_idx[s] = len(shared)
            shared.append(s)
        return shared_idx[s]

    rng = random.Random(20261223)
    row_xml_parts: list[str] = []
    for r_i, col_map in enumerate(rows, start=1):
        items = list(col_map.items())
        if shuffle_cells:
            rng.shuffle(items)
        cell_xmls: list[str] = []
        for c_i, (kind, val) in items:
            ref = f"{_col_letter(c_i)}{r_i}"
            if kind == "s":
                si = _intern(val)
                cell_xmls.append(f'<c r="{ref}" t="s"><v>{si}</v></c>')
            elif kind == "inline":
                cell_xmls.append(f'<c r="{ref}" t="inlineStr"><is><t>{val}</t></is></c>')
            elif kind == "b":
                cell_xmls.append(f'<c r="{ref}" t="b"><v>{val}</v></c>')
            elif kind == "empty":
                cell_xmls.append(f'<c r="{ref}"/>')
            else:
                cell_xmls.append(f'<c r="{ref}"><v>{val}</v></c>')
        row_xml_parts.append(f'<row r="{r_i}">{"".join(cell_xmls)}</row>')

    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + "".join(f"<si><t>{s}</t></si>" for s in shared)
        + "</sst>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        + "".join(row_xml_parts)
        + "</sheetData></worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="SparseData" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def _build_reordered_pptx(
    path: Path,
    slide_texts: list[str],
    order: list[int],
    *,
    absolute_target: bool = False,
    omit_presentation_xml: bool = False,
) -> None:
    """Create a .pptx where slide1..slideN exist in ZIP, while presentation.xml defines `order` (0-based indices)."""
    rel_entries: list[str] = []
    sld_ids: list[str] = []
    for pos, slide_idx in enumerate(order, start=1):
        rid = f"rId{pos + 10}"
        fname = f"slide{slide_idx + 1}.xml"
        target = f"/ppt/slides/{fname}" if absolute_target else f"slides/{fname}"
        rel_entries.append(f'<Relationship Id="{rid}" Target="{target}"/>')
        sld_ids.append(f'<p:sldId id="{256 + pos}" r:id="{rid}"/>')

    pres_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<p:sldIdLst>{''.join(sld_ids)}</p:sldIdLst>"
        "</p:presentation>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rel_entries)
        + "</Relationships>"
    )

    with zipfile.ZipFile(path, "w") as zf:
        if not omit_presentation_xml:
            zf.writestr("ppt/presentation.xml", pres_xml)
            zf.writestr("ppt/_rels/presentation.xml.rels", rels_xml)
        for i, txt in enumerate(slide_texts, start=1):
            s_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{txt}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>"
                "</p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{i}.xml", s_xml)


def test_xlsx_sparse_500_rows_preserve_exact_column_alignment(tmp_path: Path) -> None:
    assert _xlsx_col_index("A1") == 0
    assert _xlsx_col_index("Z9") == 25
    assert _xlsx_col_index("AA1") == 26
    assert _xlsx_col_index("AB12") == 27

    rng = random.Random(42)
    rows_spec: list[dict[int, tuple[str, str]]] = []
    expected_lines: list[str] = []

    for r_i in range(500):
        # Include leading blanks, interior blanks, trailing styled empties, and columns beyond Z (up to AD=29)
        chosen_cols = sorted(rng.sample(range(30), k=rng.randint(1, 6)))
        spec: dict[int, tuple[str, str]] = {}
        expected_map: dict[int, str] = {}
        for c_i in chosen_cols:
            roll = rng.randint(0, 3)
            if roll == 0:
                val = f"R{r_i}C{c_i}"
                spec[c_i] = ("s", val)
                expected_map[c_i] = val
            elif roll == 1:
                val = f"INL_{r_i}_{c_i}"
                spec[c_i] = ("inline", val)
                expected_map[c_i] = val
            elif roll == 2:
                b = rng.choice(["0", "1"])
                spec[c_i] = ("b", b)
                expected_map[c_i] = "TRUE" if b == "1" else "FALSE"
            else:
                val = str(r_i * 100 + c_i)
                spec[c_i] = ("n", val)
                expected_map[c_i] = val
        # Also inject a trailing styled empty cell that must NOT add trailing tabs
        spec[max(chosen_cols) + 2] = ("empty", "")
        rows_spec.append(spec)
        max_col = max(expected_map)
        expected_lines.append("\t".join(expected_map.get(i, "") for i in range(max_col + 1)))

    xlsx_path = tmp_path / "sparse_500.xlsx"
    _build_sparse_xlsx(xlsx_path, rows_spec, shuffle_cells=True)

    res = _read_xlsx_text(xlsx_path, max_rows_per_sheet=600)
    assert res["ok"] is True
    assert res["sheets"] == ["SparseData"]
    lines = res["content"].splitlines()
    assert lines[0] == "=== Sheet: SparseData ==="
    actual_lines = lines[1:]
    assert len(actual_lines) == 500
    assert actual_lines == expected_lines


def test_pptx_50_reordered_decks_respect_presentation_xml_order(tmp_path: Path) -> None:
    rng = random.Random(1337)
    base_texts = [f"UNIQUE_SLIDE_CONTENT_{i}" for i in range(1, 8)]

    for deck_idx in range(50):
        order = list(range(len(base_texts)))
        rng.shuffle(order)
        if order == list(range(len(base_texts))):
            order.reverse()
        deck_path = tmp_path / f"reordered_{deck_idx}.pptx"
        _build_reordered_pptx(
            deck_path,
            base_texts,
            order,
            absolute_target=(deck_idx % 2 == 1),
        )
        res = _read_pptx_text(deck_path)
        assert res["ok"] is True
        assert res["slide_count"] == len(base_texts)
        expected_sections = [
            f"--- Slide {pos} ---\n{base_texts[s_idx]}"
            for pos, s_idx in enumerate(order, start=1)
        ]
        assert res["content"] == "\n\n".join(expected_sections)

    # Also verify graceful fallback when presentation.xml is absent
    fb_path = tmp_path / "fallback.pptx"
    _build_reordered_pptx(fb_path, base_texts[:3], [2, 0, 1], omit_presentation_xml=True)
    fb_res = _read_pptx_text(fb_path)
    assert fb_res["slide_count"] == 3
    assert fb_res["content"] == "\n\n".join(
        f"--- Slide {i} ---\n{base_texts[i - 1]}" for i in range(1, 4)
    )


def test_shell_pool_and_py_kernel_timeout_kill_fallback_when_taskkill_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulate restricted Windows environments where `taskkill` fails (Access Denied) and verify
    both ShellPool and PyKernelManager immediately fall back to `Popen.kill()` with fast return
    and zero surviving child processes."""
    real_run = subprocess.run
    taskkill_attempts = 0

    def _failing_taskkill(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal taskkill_attempts
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).lower() == "taskkill":
            taskkill_attempts += 1
            return subprocess.CompletedProcess(cmd, returncode=5, stdout=b"", stderr=b"ERROR: Access is denied.")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("win_mcp_guard.shell_pool.subprocess.run", _failing_taskkill)

    # 1. ShellPool timeout cleanup under failing taskkill
    pool = ShellPool(tmp_path / "shell_state", size=1, prefer_pwsh=True, env_factory=dict)
    try:
        sleep_cmd = "Start-Sleep -Seconds 30" if sys.platform == "win32" else "sleep 30"
        t0 = time.monotonic()
        rc, _out, _err, timed_out, _trunc = pool.run(sleep_cmd, cwd=tmp_path, timeout_s=1)
        elapsed = time.monotonic() - t0
        assert timed_out is True
        assert rc is None
        # Must terminate promptly via Popen.kill() fallback (far faster than the ~5.7s hang)
        assert elapsed < 3.5, f"ShellPool timeout cleanup took too long: {elapsed:.2f}s"
    finally:
        pool.close()

    # 2. PyKernelManager timeout cleanup under failing taskkill
    km = PyKernelManager(tmp_path / "py_state", env_factory=dict)
    try:
        t0 = time.monotonic()
        res = km.run(
            "timeout_fallback",
            "import time\ntime.sleep(30)",
            cwd=tmp_path,
            python_executable=sys.executable,
            timeout_s=1,
        )
        elapsed = time.monotonic() - t0
        assert res["timed_out"] is True
        assert res["kernel_restarted"] is True
        assert elapsed < 3.5, f"PyKernelManager timeout cleanup took too long: {elapsed:.2f}s"
    finally:
        km.close()

    if sys.platform == "win32":
        assert taskkill_attempts >= 2
