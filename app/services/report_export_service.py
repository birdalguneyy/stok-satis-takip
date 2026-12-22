"""Gallus Mama & Yumurta — Kurumsal Rapor Dışa Aktarma Servisi (Excel .xlsx, CSV, A4 PDF HTML).

Sıfır ek paket bağımlılığı ile (Render bulut ve Windows masaüstü EXE ortamlarında %100 uyumlu):
- Gerçek OpenXML (.xlsx) Excel çalışma kitabı üretimi (başlık stilleri, sayısal hücreler, otomatik sütun genişliği)
- Türkçe Excel uyumlu UTF-8 BOM (.csv) üretimi
- A4 yazdırma ve PDF kaydetmeye uygun, Gallus Mama & Yumurta logolu kurumsal antetli HTML/PDF görünümü
"""

from __future__ import annotations

import csv
import html
import io
import zipfile
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as xml_escape

from app.config import get_turkey_now_str


def _col_letter(col_idx_zero: int) -> str:
    """0-tabanlı sütun indeksini Excel harfine çevirir (0 -> A, 25 -> Z, 26 -> AA)."""
    n = col_idx_zero + 1
    chars: List[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(65 + rem))
    return "".join(reversed(chars))


def _is_numeric_cell(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, (int, float)):
        return val == val and val not in (float("inf"), float("-inf"))
    return False


def build_csv_bytes(
    headers: List[str],
    rows: List[List[Any]],
    *,
    meta_lines: Optional[List[str]] = None,
    delimiter: str = ";",
) -> bytes:
    """UTF-8 BOM ile Excel ve tüm tablo yazılımlarında Türkçe karakterleri bozulmayan CSV üretir."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=delimiter, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    if meta_lines:
        for line in meta_lines:
            writer.writerow([line])
        writer.writerow([])
    writer.writerow(headers)
    for row in rows:
        cleaned = []
        for cell in row:
            if cell is None:
                cleaned.append("")
            elif isinstance(cell, float):
                cleaned.append(f"{cell:.2f}".replace(".", ","))
            else:
                value = str(cell)
                if isinstance(cell, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
                cleaned.append(value)
        writer.writerow(cleaned)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def build_xlsx_bytes(
    sheet_title: str,
    headers: List[str],
    rows: List[List[Any]],
    *,
    report_title: str = "Gallus Mama & Yumurta Raporu",
    report_no: str = "",
    period_label: str = "",
    summary_pairs: Optional[List[tuple[str, Any]]] = None,
) -> bytes:
    """Standart OpenXML (.xlsx) Excel dosyasını sıfır harici kütüphane ile üretir."""
    safe_sheet = "".join(ch for ch in (sheet_title or "Rapor") if ch not in "[]:*?/\\")[:31] or "Rapor"
    created_now = get_turkey_now_str("%Y-%m-%d %H:%M:%S")

    all_grid_rows: List[tuple[int, List[Any]]] = []
    # Style indices:
    # 0 = default, 1 = Brand Title (bold red/dark), 2 = Subtitle muted,
    # 3 = Table Header (dark bg, white bold), 4 = Data Text, 5 = Data Number (2 decimals), 6 = Summary Key Bold
    all_grid_rows.append((1, [f"GALLUS MAMA & YUMURTA — {report_title}"]))
    meta_str = f"Rapor No: {report_no or '-'}   |   Dönem: {period_label or 'Tümü'}   |   Oluşturulma: {created_now} (Europe/Istanbul)"
    all_grid_rows.append((2, [meta_str]))
    all_grid_rows.append((0, []))

    if summary_pairs:
        for i in range(0, len(summary_pairs), 3):
            chunk = summary_pairs[i : i + 3]
            s_row: List[Any] = []
            for k, v in chunk:
                s_row.extend([k, v, ""])
            all_grid_rows.append((6, s_row))
        all_grid_rows.append((0, []))

    all_grid_rows.append((3, list(headers)))
    for r in rows:
        all_grid_rows.append((4, list(r)))

    # Calculate column widths
    col_count = max([len(headers)] + [len(r[1]) for r in all_grid_rows] + [1])
    col_widths = [14] * col_count
    for style_id, r_vals in all_grid_rows[3:]:
        for c_idx, val in enumerate(r_vals):
            if c_idx < col_count:
                txt_len = len(f"{val:.2f}" if isinstance(val, float) else str(val or ""))
                if txt_len + 4 > col_widths[c_idx]:
                    col_widths[c_idx] = min(46, txt_len + 4)

    cols_xml_parts = []
    for idx, w in enumerate(col_widths, start=1):
        cols_xml_parts.append(f'<col min="{idx}" max="{idx}" width="{w}" customWidth="1"/>')
    cols_xml = f"<cols>{''.join(cols_xml_parts)}</cols>"

    sheet_rows_xml: List[str] = []
    for r_idx, (row_style, r_vals) in enumerate(all_grid_rows, start=1):
        if not r_vals:
            sheet_rows_xml.append(f'<row r="{r_idx}"/>')
            continue
        cells_xml: List[str] = []
        for c_idx, val in enumerate(r_vals):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if val is None or val == "":
                if row_style == 3:
                    cells_xml.append(f'<c r="{ref}" s="3" t="inlineStr"><is><t></t></is></c>')
                continue
            if _is_numeric_cell(val) and row_style not in (1, 2, 3):
                num_style = 5 if isinstance(val, float) else 4
                cells_xml.append(f'<c r="{ref}" s="{num_style}"><v>{val}</v></c>')
            else:
                s_id = row_style
                safe_txt = xml_escape(str(val))
                cells_xml.append(
                    f'<c r="{ref}" s="{s_id}" t="inlineStr"><is><t xml:space="preserve">{safe_txt}</t></is></c>'
                )
        ht = ' ht="24" customHeight="1"' if row_style in (1, 3) else ""
        sheet_rows_xml.append(f'<row r="{r_idx}"{ht}>{"".join(cells_xml)}</row>')

    worksheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{cols_xml}"
        f"<sheetData>{''.join(sheet_rows_xml)}</sheetData>"
        '<pageSetup paperSize="9" orientation="landscape"/>'
        "</worksheet>"
    )

    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="1">
    <numFmt numFmtId="164" formatCode="#,##0.00"/>
  </numFmts>
  <fonts count="5">
    <font><sz val="10"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
    <font><b/><sz val="13"/><color rgb="FFB91C1C"/><name val="Calibri"/></font>
    <font><sz val="9.5"/><color rgb="FF475569"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF0F172A"/><name val="Calibri"/></font>
  </fonts>
  <fills count="4">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF111827"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFE2E8F0"/></left>
      <right style="thin"><color rgb="FFE2E8F0"/></right>
      <top style="thin"><color rgb="FFE2E8F0"/></top>
      <bottom style="thin"><color rgb="FFE2E8F0"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="7">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
    <xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
    <xf numFmtId="0" fontId="3" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"/>
    <xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1">
      <alignment horizontal="right"/>
    </xf>
    <xf numFmtId="0" fontId="4" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
  </cellXfs>
</styleSheet>"""

    workbook_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
          xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="{xml_escape(safe_sheet)}" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>"""

    wb_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

    root_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

    content_types_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", worksheet_xml)
    return out.getvalue()


def _fmt_tr(val: Any) -> str:
    if val is None:
        return "—"
    if isinstance(val, float):
        return f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return str(val)


def build_a4_pdf_html(
    *,
    report_title: str,
    report_no: str,
    period_label: str,
    headers: List[str],
    rows: List[List[Any]],
    summary_cards: Optional[List[tuple[str, str]]] = None,
    extra_sections_html: str = "",
    auto_print: bool = True,
) -> str:
    """Gallus Mama & Yumurta logolu, A4 yazdırma ve PDF kaydetmeye uygun kurumsal rapor sayfası üretir."""
    created_at = get_turkey_now_str("%d.%m.%Y %H:%M:%S")
    cards_html = ""
    if summary_cards:
        items = "".join(
            f'<div class="kpi"><div class="kpi-lbl">{html.escape(str(k))}</div><div class="kpi-val">{html.escape(str(v))}</div></div>'
            for k, v in summary_cards
        )
        cards_html = f'<div class="kpi-grid">{items}</div>'

    thead_cells = "".join(f"<th>{html.escape(str(h))}</th>" for h in headers)
    tbody_rows: List[str] = []
    if rows:
        for r in rows:
            tds = []
            for cell in r:
                is_num = _is_numeric_cell(cell)
                cls = ' class="num"' if is_num else ""
                tds.append(f"<td{cls}>{html.escape(_fmt_tr(cell))}</td>")
            tbody_rows.append(f"<tr>{''.join(tds)}</tr>")
    else:
        tbody_rows.append(
            f'<tr><td colspan="{max(1, len(headers))}" style="text-align:center; padding:18px; color:#64748b;">Seçilen kriterlere uygun kayıt bulunamadı.</td></tr>'
        )

    auto_script = (
        "<script>window.addEventListener('load', () => { setTimeout(() => { try { window.print(); } catch(e){} }, 350); });</script>"
        if auto_print
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8">
  <title>{html.escape(report_title)} — {html.escape(report_no)}</title>
  <style>
    @page {{ size: A4 portrait; margin: 12mm 10mm; }}
    * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, Arial, sans-serif; }}
    body {{ margin: 0; padding: 18px; background: #f8fafc; color: #0f172a; font-size: 11px; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    .sheet {{ max-width: 210mm; margin: 0 auto; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px 22px; }}
    .toolbar {{ max-width: 210mm; margin: 0 auto 12px; display: flex; justify-content: flex-end; gap: 8px; }}
    .btn {{ padding: 7px 14px; border-radius: 7px; border: 1px solid #cbd5e1; background: #fff; color: #0f172a; font-weight: 700; font-size: 12px; cursor: pointer; }}
    .btn-red {{ background: #dc2626; border-color: #dc2626; color: #fff; }}
    .hdr {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 2px solid #dc2626; padding-bottom: 12px; margin-bottom: 14px; gap: 16px; }}
    .brand {{ display: flex; align-items: center; gap: 12px; }}
    .brand img {{ width: 46px; height: 46px; border-radius: 9px; object-fit: cover; border: 1.5px solid #dc2626; }}
    .brand-name {{ font-size: 16px; font-weight: 900; letter-spacing: 0.02em; color: #0f172a; }}
    .brand-name span {{ color: #dc2626; }}
    .brand-sub {{ font-size: 11px; color: #475569; font-weight: 600; margin-top: 2px; }}
    .meta {{ text-align: right; font-size: 10.5px; color: #334155; line-height: 1.55; font-variant-numeric: tabular-nums; }}
    .meta b {{ color: #0f172a; }}
    .rep-title {{ font-size: 14px; font-weight: 800; color: #0f172a; margin: 0 0 12px; display: flex; align-items: center; justify-content: space-between; }}
    .kpi-grid {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin-bottom: 14px; }}
    .kpi {{ border: 1px solid #e2e8f0; background: #f8fafc; border-left: 3px solid #dc2626; border-radius: 7px; padding: 7px 9px; }}
    .kpi-lbl {{ font-size: 9.5px; color: #64748b; font-weight: 700; text-transform: uppercase; letter-spacing: 0.03em; }}
    .kpi-val {{ font-size: 12.5px; font-weight: 800; color: #0f172a; margin-top: 2px; font-variant-numeric: tabular-nums; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 10px; font-variant-numeric: tabular-nums; }}
    thead th {{ background: #0f172a; color: #ffffff; text-align: left; padding: 6px 7px; font-weight: 700; font-size: 9.5px; border: 1px solid #0f172a; }}
    tbody td {{ padding: 5px 7px; border-bottom: 1px solid #e2e8f0; color: #1e293b; vertical-align: top; }}
    tbody tr:nth-child(even) td {{ background: #f8fafc; }}
    td.num {{ text-align: right; font-weight: 600; white-space: nowrap; }}
    .ftr {{ margin-top: 16px; padding-top: 8px; border-top: 1px solid #e2e8f0; display: flex; justify-content: space-between; color: #64748b; font-size: 9.5px; }}
    @media print {{
      body {{ background: #fff; padding: 0; }}
      .sheet {{ border: none; border-radius: 0; padding: 0; max-width: none; }}
      .toolbar {{ display: none !important; }}
      tr {{ page-break-inside: avoid; }}
    }}
  </style>
</head>
<body>
  <div class="toolbar">
    <button type="button" class="btn btn-red" onclick="window.print()">PDF Kaydet / Yazdır (A4)</button>
    <button type="button" class="btn" onclick="window.close()">Kapat</button>
  </div>
  <div class="sheet">
    <div class="hdr">
      <div class="brand">
        <img src="/static/logo.png" alt="Gallus Mama & Yumurta" onerror="this.style.display='none'">
        <div>
          <div class="brand-name">GALLUS <span>MAMA &amp; YUMURTA</span></div>
          <div class="brand-sub">Finans Kontrol &amp; Satış Raporlama Merkezi</div>
        </div>
      </div>
      <div class="meta">
        <div><b>Rapor No:</b> {html.escape(report_no)}</div>
        <div><b>Tarih Aralığı:</b> {html.escape(period_label)}</div>
        <div><b>Oluşturulma:</b> {html.escape(created_at)} (Europe/Istanbul)</div>
      </div>
    </div>
    <h1 class="rep-title">{html.escape(report_title)}</h1>
    {cards_html}
    {extra_sections_html}
    <table>
      <thead><tr>{thead_cells}</tr></thead>
      <tbody>{''.join(tbody_rows)}</tbody>
    </table>
    <div class="ftr">
      <span>Gallus Mama &amp; Yumurta Resmi İşletme Raporu</span>
      <span>Toplam Kayıt: {len(rows)} satır</span>
    </div>
  </div>
  {auto_script}
</body>
</html>"""
