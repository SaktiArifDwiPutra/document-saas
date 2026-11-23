"""Deterministic builder for the built-in Notulen Rapat Resmi v1 DOCX template."""

import io
from typing import Any

from docx import Document as DocxDocument
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from docx_engine.catalog import ALL_MEETING_MINUTES_TARGETS

_A4_WIDTH_CM = 21.0
_A4_HEIGHT_CM = 29.7
_MARGIN_CM = 2.5
_CONTENT_WIDTH_DXA = 9072  # 16.0 cm exact printable width inside 21.0 - 2*2.5 cm margins


def _set_cell_shading(cell: object, hex_color: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()  # type: ignore[attr-defined]
    existing = tc_pr.find(qn("w:shd"))
    if existing is not None:
        tc_pr.remove(existing)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color)
    tc_pr.append(shd)


def _set_cell_vertical_align(cell: object, align: str = "top") -> None:
    tc_pr = cell._tc.get_or_add_tcPr()  # type: ignore[attr-defined]
    existing = tc_pr.find(qn("w:vAlign"))
    if existing is not None:
        tc_pr.remove(existing)
    valign = OxmlElement("w:vAlign")
    valign.set(qn("w:val"), align)
    tc_pr.append(valign)


def _set_cell_width_dxa(cell: object, width_dxa: int) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()  # type: ignore[attr-defined]
    existing = tc_pr.find(qn("w:tcW"))
    if existing is not None:
        tc_pr.remove(existing)
    tc_w = OxmlElement("w:tcW")
    tc_w.set(qn("w:w"), str(width_dxa))
    tc_w.set(qn("w:type"), "dxa")
    tc_pr.insert(0, tc_w)


def _configure_fixed_table_geometry(
    table: object,
    col_widths_dxa: list[int],
    *,
    cell_margin_top_bottom_dxa: int = 100,
    cell_margin_left_right_dxa: int = 140,
    border_hex: str | None = "CBD5E1",
) -> None:
    """Enforce synchronized w:tblW, w:tblLayout=fixed, w:tblGrid, w:tcW, margins, and cantSplit."""
    tbl = table._tbl  # type: ignore[attr-defined]
    tbl_pr = tbl.tblPr
    total_dxa = sum(col_widths_dxa)

    # Remove potentially conflicting width/layout/margin/border children so order stays valid.
    for tag in ("w:tblW", "w:tblBorders", "w:tblLayout", "w:tblCellMar"):
        found = tbl_pr.find(qn(tag))
        if found is not None:
            tbl_pr.remove(found)

    # Ordered insertion into CT_TblPr after tblStyle / jc if present.
    def _insert_after(el: Any, after_tags: tuple[str, ...]) -> None:
        insert_idx = 0
        for idx, child in enumerate(list(tbl_pr)):
            local_tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
            if local_tag in after_tags:
                insert_idx = idx + 1
        tbl_pr.insert(insert_idx, el)

    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:w"), str(total_dxa))
    tbl_w.set(qn("w:type"), "dxa")
    _insert_after(
        tbl_w,
        (
            "tblStyle",
            "tblpPr",
            "tblOverlap",
            "bidiVisual",
            "tblStyleRowBandSize",
            "tblStyleColBandSize",
        ),
    )

    tbl_borders = OxmlElement("w:tblBorders")
    border_sides = ("top", "left", "bottom", "right", "insideH", "insideV")
    for side in border_sides:
        el = OxmlElement(f"w:{side}")
        if border_hex is None:
            el.set(qn("w:val"), "none")
        else:
            el.set(qn("w:val"), "single")
            el.set(qn("w:sz"), "4")
            el.set(qn("w:space"), "0")
            el.set(qn("w:color"), border_hex)
        tbl_borders.append(el)
    _insert_after(
        tbl_borders,
        ("tblStyle", "tblW", "jc", "tblCellSpacing", "tblInd"),
    )

    tbl_layout = OxmlElement("w:tblLayout")
    tbl_layout.set(qn("w:type"), "fixed")
    _insert_after(
        tbl_layout,
        ("tblStyle", "tblW", "jc", "tblCellSpacing", "tblInd", "tblBorders", "shd"),
    )

    tbl_cell_mar = OxmlElement("w:tblCellMar")
    for side, val in (
        ("top", cell_margin_top_bottom_dxa),
        ("left", cell_margin_left_right_dxa),
        ("bottom", cell_margin_top_bottom_dxa),
        ("right", cell_margin_left_right_dxa),
    ):
        m = OxmlElement(f"w:{side}")
        m.set(qn("w:w"), str(val))
        m.set(qn("w:type"), "dxa")
        tbl_cell_mar.append(m)
    _insert_after(
        tbl_cell_mar,
        ("tblStyle", "tblW", "jc", "tblCellSpacing", "tblInd", "tblBorders", "shd", "tblLayout"),
    )

    # Synchronize <w:tblGrid> with explicit column widths.
    old_grid = tbl.find(qn("w:tblGrid"))
    if old_grid is not None:
        tbl.remove(old_grid)
    new_grid = OxmlElement("w:tblGrid")
    for w_dxa in col_widths_dxa:
        gc = OxmlElement("w:gridCol")
        gc.set(qn("w:w"), str(w_dxa))
        new_grid.append(gc)
    tbl_pr_idx = list(tbl).index(tbl_pr)
    tbl.insert(tbl_pr_idx + 1, new_grid)

    # Apply matching <w:tcW>, <w:vAlign>, and <w:cantSplit/> to every row & cell.
    for row in table.rows:  # type: ignore[attr-defined]
        tr_pr = row._tr.get_or_add_trPr()
        if tr_pr.find(qn("w:cantSplit")) is None:
            tr_pr.append(OxmlElement("w:cantSplit"))
        for col_idx, cell in enumerate(row.cells):
            if col_idx < len(col_widths_dxa):
                _set_cell_width_dxa(cell, col_widths_dxa[col_idx])
            _set_cell_vertical_align(cell, "top")


def _set_repeat_table_header(row: object) -> None:
    tr_pr = row._tr.get_or_add_trPr()  # type: ignore[attr-defined]
    if tr_pr.find(qn("w:tblHeader")) is None:
        tr_pr.append(OxmlElement("w:tblHeader"))


def _set_paragraph_bottom_border(
    paragraph: object, hex_color: str = "CBD5E1", sz: str = "6"
) -> None:
    p_pr = paragraph._p.get_or_add_pPr()  # type: ignore[attr-defined]
    p_bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), sz)
    bottom.set(qn("w:space"), "3")
    bottom.set(qn("w:color"), hex_color)
    p_bdr.append(bottom)
    p_pr.append(p_bdr)


def _set_paragraph_top_border(paragraph: object, hex_color: str = "E2E8F0", sz: str = "4") -> None:
    p_pr = paragraph._p.get_or_add_pPr()  # type: ignore[attr-defined]
    p_bdr = OxmlElement("w:pBdr")
    top = OxmlElement("w:top")
    top.set(qn("w:val"), "single")
    top.set(qn("w:sz"), sz)
    top.set(qn("w:space"), "4")
    top.set(qn("w:color"), hex_color)
    p_bdr.append(top)
    p_pr.append(p_bdr)


def _add_section_heading(doc: object, title: str) -> None:
    p = doc.add_paragraph()  # type: ignore[attr-defined]
    p.paragraph_format.space_before = Pt(12)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.keep_with_next = True
    _set_paragraph_bottom_border(p, hex_color="CBD5E1", sz="6")
    run = p.add_run(title)
    run.bold = True
    run.font.size = Pt(11)
    run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x8A)


def _add_body_block(doc: object, placeholder_token: str) -> None:
    p = doc.add_paragraph()  # type: ignore[attr-defined]
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after = Pt(6)
    p.paragraph_format.line_spacing = 1.15
    run = p.add_run(placeholder_token)
    run.font.size = Pt(10.5)
    run.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)


def _configure_audit_footer(footer_paragraph: object) -> None:
    footer_paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT  # type: ignore[attr-defined]
    _set_paragraph_top_border(footer_paragraph, hex_color="E2E8F0", sz="4")
    ftr_run = footer_paragraph.add_run(  # type: ignore[attr-defined]
        "{{document_title}} · Versi {{version_number}} · Disetujui {{approved_at}}"
    )
    ftr_run.font.size = Pt(8.5)
    ftr_run.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)


def build_notulen_rapat_resmi_v1_docx() -> bytes:
    """Build the immutable built-in Notulen Rapat Resmi v1 DOCX template bytes."""
    doc = DocxDocument()

    for section in doc.sections:
        section.page_width = Cm(_A4_WIDTH_CM)
        section.page_height = Cm(_A4_HEIGHT_CM)
        section.top_margin = Cm(_MARGIN_CM)
        section.bottom_margin = Cm(_MARGIN_CM)
        section.left_margin = Cm(_MARGIN_CM)
        section.right_margin = Cm(_MARGIN_CM)
        section.header_distance = Cm(1.25)
        section.footer_distance = Cm(1.25)
        section.different_first_page_header_footer = True

        # Keep first-page header clean so Page 1 does not duplicate the main title letterhead.
        first_hdr = section.first_page_header.paragraphs[0]
        first_hdr.text = ""

        # Continuation header shown on pages 2+.
        cont_hdr = section.header.paragraphs[0]
        cont_hdr.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        _set_paragraph_bottom_border(cont_hdr, hex_color="E2E8F0", sz="4")
        hdr_org = cont_hdr.add_run("{{organizer}} — NOTULEN RAPAT RESMI")
        hdr_org.font.size = Pt(8.5)
        hdr_org.font.color.rgb = RGBColor(0x47, 0x55, 0x69)

        _configure_audit_footer(section.first_page_footer.paragraphs[0])
        _configure_audit_footer(section.footer.paragraphs[0])

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)
    normal_style.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)
    normal_style.paragraph_format.line_spacing = 1.15
    normal_style.paragraph_format.space_after = Pt(4)

    # 1. Letterhead / Organization Title Block (Page 1 only)
    title_p = doc.add_paragraph()
    title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_p.paragraph_format.space_before = Pt(0)
    title_p.paragraph_format.space_after = Pt(2)
    title_p.paragraph_format.keep_with_next = True
    org_run = title_p.add_run("{{organizer}}")
    org_run.bold = True
    org_run.font.size = Pt(14)
    org_run.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)

    sub_p = doc.add_paragraph()
    sub_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    sub_p.paragraph_format.space_before = Pt(0)
    sub_p.paragraph_format.space_after = Pt(12)
    _set_paragraph_bottom_border(sub_p, hex_color="1E3A8A", sz="12")
    doc_run = sub_p.add_run("NOTULEN RAPAT RESMI")
    doc_run.bold = True
    doc_run.font.size = Pt(12)
    doc_run.font.color.rgb = RGBColor(0x1E, 0x3A, 0x8A)

    # 2. Meeting Metadata Table (2 cols, exact 16.0 cm = 9072 dxa)
    meta_rows = [
        ("Judul Rapat", "{{meeting_title}}"),
        ("Tanggal Rapat", "{{meeting_date}}"),
        ("Waktu Rapat", "{{meeting_time}}"),
        ("Lokasi", "{{location}}"),
        ("Penyelenggara", "{{organizer}}"),
        ("Pimpinan Rapat", "{{chairperson}}"),
    ]
    meta_table = doc.add_table(rows=len(meta_rows), cols=2)
    meta_table.alignment = WD_TABLE_ALIGNMENT.CENTER
    meta_table.autofit = False
    meta_widths_dxa = [2551, 6521]  # 4.5 cm + 11.5 cm = 16.0 cm
    for idx, (label, token) in enumerate(meta_rows):
        row = meta_table.rows[idx]
        c0, c1 = row.cells[0], row.cells[1]
        _set_cell_shading(c0, "F8FAFC")
        p0 = c0.paragraphs[0]
        p0.paragraph_format.space_before = Pt(1)
        p0.paragraph_format.space_after = Pt(1)
        p0.paragraph_format.line_spacing = 1.15
        r0 = p0.add_run(label)
        r0.bold = True
        r0.font.size = Pt(10)
        r0.font.color.rgb = RGBColor(0x33, 0x41, 0x55)

        p1 = c1.paragraphs[0]
        p1.paragraph_format.space_before = Pt(1)
        p1.paragraph_format.space_after = Pt(1)
        p1.paragraph_format.line_spacing = 1.15
        r1 = p1.add_run(token)
        r1.font.size = Pt(10)
        r1.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)

    _configure_fixed_table_geometry(
        meta_table,
        meta_widths_dxa,
        cell_margin_top_bottom_dxa=90,
        cell_margin_left_right_dxa=140,
        border_hex="CBD5E1",
    )

    # 3. Attendees & Absentees
    _add_section_heading(doc, "A. Daftar Hadir & Ketidakhadiran")
    p_att_lbl = doc.add_paragraph()
    p_att_lbl.paragraph_format.space_before = Pt(2)
    p_att_lbl.paragraph_format.space_after = Pt(2)
    p_att_lbl.paragraph_format.keep_with_next = True
    r_att_lbl = p_att_lbl.add_run("Peserta Hadir:")
    r_att_lbl.bold = True
    r_att_lbl.font.size = Pt(10)
    r_att_lbl.font.color.rgb = RGBColor(0x33, 0x41, 0x55)
    _add_body_block(doc, "{{attendees}}")

    p_abs_lbl = doc.add_paragraph()
    p_abs_lbl.paragraph_format.space_before = Pt(4)
    p_abs_lbl.paragraph_format.space_after = Pt(2)
    p_abs_lbl.paragraph_format.keep_with_next = True
    r_abs_lbl = p_abs_lbl.add_run("Tidak Hadir:")
    r_abs_lbl.bold = True
    r_abs_lbl.font.size = Pt(10)
    r_abs_lbl.font.color.rgb = RGBColor(0x33, 0x41, 0x55)
    _add_body_block(doc, "{{absentees}}")

    # 4. Agenda
    _add_section_heading(doc, "B. Agenda Rapat")
    _add_body_block(doc, "{{agenda_items}}")

    # 5. Discussion Summary
    _add_section_heading(doc, "C. Ringkasan Pembahasan")
    _add_body_block(doc, "{{discussion_summary}}")

    # 6. Separated Opinions, Proposals, and Formal Decisions
    _add_section_heading(doc, "D. Opini dan Pandangan Peserta")
    _add_body_block(doc, "{{opinions}}")

    _add_section_heading(doc, "E. Usulan dan Opsi Pembahasan")
    _add_body_block(doc, "{{proposals}}")

    _add_section_heading(doc, "F. Keputusan Resmi Rapat")
    _add_body_block(doc, "{{decisions}}")

    # 7. Action Items Table (Single Repeating Row, exact 16.0 cm = 9072 dxa)
    _add_section_heading(doc, "G. Daftar Tindak Lanjut (Action Items)")
    act_table = doc.add_table(rows=2, cols=4)
    act_table.alignment = WD_TABLE_ALIGNMENT.CENTER
    act_table.autofit = False
    act_widths_dxa = [680, 4424, 2154, 1814]  # 1.2 + 7.8 + 3.8 + 3.2 cm = 16.0 cm
    headers = ["No", "Tugas / Tindak Lanjut", "PIC", "Tenggat"]
    _set_repeat_table_header(act_table.rows[0])
    for col_idx, title in enumerate(headers):
        cell = act_table.rows[0].cells[col_idx]
        _set_cell_shading(cell, "1E3A8A")
        p = cell.paragraphs[0]
        if col_idx == 0:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(2)
        p.paragraph_format.space_after = Pt(2)
        r = p.add_run(title)
        r.bold = True
        r.font.size = Pt(9.5)
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)

    row_tokens = [
        "{{action_item_no}}",
        "{{action_item_task}}",
        "{{action_item_assignee}}",
        "{{action_item_due_date}}",
    ]
    for col_idx, token in enumerate(row_tokens):
        cell = act_table.rows[1].cells[col_idx]
        p = cell.paragraphs[0]
        if col_idx == 0:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(2)
        p.paragraph_format.space_after = Pt(2)
        p.paragraph_format.line_spacing = 1.15
        r = p.add_run(token)
        r.font.size = Pt(10)
        r.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)

    _configure_fixed_table_geometry(
        act_table,
        act_widths_dxa,
        cell_margin_top_bottom_dxa=100,
        cell_margin_left_right_dxa=120,
        border_hex="CBD5E1",
    )

    # 8. Signature Area (Balanced symmetrical layout, borderless, cantSplit)
    _add_section_heading(doc, "H. Pengesahan")
    sig_table = doc.add_table(rows=1, cols=2)
    sig_table.alignment = WD_TABLE_ALIGNMENT.CENTER
    sig_table.autofit = False
    sig_widths_dxa = [4536, 4536]  # 8.0 cm + 8.0 cm = 16.0 cm

    left_cell, right_cell = sig_table.rows[0].cells[0], sig_table.rows[0].cells[1]

    p_l1 = left_cell.paragraphs[0]
    p_l1.paragraph_format.space_before = Pt(4)
    p_l1.paragraph_format.space_after = Pt(2)
    r_l1 = p_l1.add_run("Diselenggarakan oleh,")
    r_l1.font.size = Pt(10)

    p_l_role = left_cell.add_paragraph()
    p_l_role.paragraph_format.space_after = Pt(36)
    r_l_role = p_l_role.add_run("Notulis / Penyelenggara")
    r_l_role.bold = True
    r_l_role.font.size = Pt(10)
    r_l_role.font.color.rgb = RGBColor(0x33, 0x41, 0x55)

    p_l_name = left_cell.add_paragraph()
    p_l_name.paragraph_format.space_after = Pt(2)
    r_l_name = p_l_name.add_run("{{organizer}}")
    r_l_name.bold = True
    r_l_name.font.size = Pt(10)

    p_l_line = left_cell.add_paragraph()
    p_l_line.paragraph_format.space_after = Pt(0)
    r_l_line = p_l_line.add_run("(_______________________)")
    r_l_line.font.size = Pt(9.5)
    r_l_line.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    p_r1 = right_cell.paragraphs[0]
    p_r1.paragraph_format.space_before = Pt(4)
    p_r1.paragraph_format.space_after = Pt(2)
    r_r1 = p_r1.add_run("Disahkan tanggal {{meeting_date}},")
    r_r1.font.size = Pt(10)

    p_r_role = right_cell.add_paragraph()
    p_r_role.paragraph_format.space_after = Pt(36)
    r_r_role = p_r_role.add_run("Pimpinan Rapat")
    r_r_role.bold = True
    r_r_role.font.size = Pt(10)
    r_r_role.font.color.rgb = RGBColor(0x33, 0x41, 0x55)

    p_r_name = right_cell.add_paragraph()
    p_r_name.paragraph_format.space_after = Pt(2)
    r_r_name = p_r_name.add_run("{{chairperson}}")
    r_r_name.bold = True
    r_r_name.font.size = Pt(10)

    p_r_line = right_cell.add_paragraph()
    p_r_line.paragraph_format.space_after = Pt(0)
    r_r_line = p_r_line.add_run("(_______________________)")
    r_r_line.font.size = Pt(9.5)
    r_r_line.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    _configure_fixed_table_geometry(
        sig_table,
        sig_widths_dxa,
        cell_margin_top_bottom_dxa=80,
        cell_margin_left_right_dxa=120,
        border_hex=None,
    )

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_default_mapping() -> dict[str, str | None]:
    present = (
        ALL_MEETING_MINUTES_TARGETS - {"attendees_inline", "action_items"}
    )
    return {key: key for key in sorted(present)}


BUILTIN_NOTULEN_DEFAULT_MAPPING: dict[str, str | None] = _build_default_mapping()
