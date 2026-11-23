"""Comprehensive M8 DOCX template validation, split-run, fixture & worker render tests."""

import base64
import io
import json
import struct
import time
import zipfile
import zlib
from uuid import uuid4

import docx
import httpx
import pytest
from defusedxml import ElementTree as DefusedET  # type: ignore[import-untyped]
from docx.enum.section import WD_ORIENT
from docx.shared import Inches
from docx_engine import (
    BUILTIN_NOTULEN_DEFAULT_MAPPING,
    DocxTemplateError,
    build_meeting_minutes_preview,
    build_notulen_rapat_resmi_v1_docx,
    render_meeting_minutes_docx,
    validate_and_normalize_docx_template,
    validate_mapping_against_schema,
)
from httpx import ASGITransport, AsyncClient

from worker_app.core.config import WorkerSettings
from worker_app.core.internal_auth import sign_internal_request, verify_internal_request
from worker_app.main import create_worker_app

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _minimal_png_bytes() -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _sample_meeting_content() -> dict[str, object]:
    return {
        "meeting_title": "Rapat Evaluasi Program Kerja OSIS",
        "meeting_date": "2026-11-19",
        "meeting_time": "09.00 WIB",
        "location": "Aula Utama Sekolah",
        "organizer": "Pengurus OSIS SMA Nusantara",
        "chairperson": "Sakti Arif",
        "attendees": ["Sakti Arif", "Budi Santoso", "Citra Lestari"],
        "absentees": ["Doni Pratama"],
        "agenda_items": ["Evaluasi Program Triwulan", "Penetapan Jadwal Lomba"],
        "discussion_summary": (
            "Pembahasan fokus pada kesiapan panitia dan jadwal kegiatan.\n"
            "Seluruh divisi menyampaikan laporan progres."
        ),
        "opinions": [
            {"statement": "Budi menilai waktu persiapan perlu ditambah.", "speaker": "Budi"}
        ],
        "proposals": [
            {
                "proposal": "Majukan rapat teknis ke hari Selasa",
                "proposer": "Citra",
                "status": "proposed",
            }
        ],
        "decisions": [{"decision": "Pelaksanaan lomba ditetapkan tanggal 5 Desember 2026."}],
        "action_items": [
            {"task": "Kirim surat undangan resmi", "assignee": "Citra", "due_date": "2026-11-22"},
            {
                "task": "Siapkan ruang aula & sound system",
                "assignee": None,
                "due_date": "2026-11-24",
            },
            {"task": "Rekap daftar peserta", "assignee": "Budi", "due_date": None},
        ],
    }


def _patch_zip_part(base_docx: bytes, replacements: dict[str, bytes]) -> bytes:
    with zipfile.ZipFile(io.BytesIO(base_docx), mode="r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
    entries.update(replacements)
    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zout:
        for k, v in entries.items():
            zout.writestr(k, v)
    return out.getvalue()


def _base_docx_with_body_xml(inner_body_xml: str, *, with_header: bool = False) -> bytes:
    d = docx.Document()
    if with_header:
        d.sections[0].header.paragraphs[0].text = "HDR"
        d.sections[0].footer.paragraphs[0].text = "FTR"
    buf = io.BytesIO()
    d.save(buf)
    base = buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(base), mode="r") as zin:
        orig_doc = zin.read("word/document.xml").decode("utf-8")
    sect_idx = orig_doc.find("<w:sectPr")
    sect_tail = orig_doc[sect_idx : orig_doc.rfind("</w:body>")] if sect_idx != -1 else ""
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<w:body>{inner_body_xml}{sect_tail}</w:body>"
        "</w:document>"
    ).encode()
    return _patch_zip_part(base, {"word/document.xml": doc_xml})


def test_builtin_notulen_template_validates_and_renders_all_sections() -> None:
    """Built-in Notulen Rapat Resmi v1 validates cleanly and renders approved content."""
    tpl_bytes = build_notulen_rapat_resmi_v1_docx()
    validated = validate_and_normalize_docx_template(tpl_bytes)
    assert validated.normalized_split_runs == 0
    names = {str(p["name"]) for p in validated.placeholder_schema["placeholders"]}  # type: ignore[attr-defined]
    assert {
        "organizer",
        "meeting_title",
        "meeting_date",
        "meeting_time",
        "location",
        "chairperson",
        "attendees",
        "absentees",
        "agenda_items",
        "discussion_summary",
        "opinions",
        "proposals",
        "decisions",
        "action_item_no",
        "action_item_task",
        "action_item_assignee",
        "action_item_due_date",
        "document_title",
        "version_number",
        "approved_at",
    }.issubset(names)

    rendered = render_meeting_minutes_docx(
        template_bytes=tpl_bytes,
        mapping=BUILTIN_NOTULEN_DEFAULT_MAPPING,
        structured_content=_sample_meeting_content(),
        document_metadata={
            "document_title": "Notulen OSIS Nov",
            "version_number": 3,
            "approved_at": "2026-11-19T08:00:00Z",
        },
    )
    assert rendered.action_item_rows_rendered == 3
    out_doc = docx.Document(io.BytesIO(rendered.docx_bytes))
    body_text = "\n".join(p.text for p in out_doc.paragraphs)
    assert "NOTULEN RAPAT RESMI" in body_text
    assert "Pengurus OSIS SMA Nusantara" in body_text
    assert "1. Sakti Arif" in body_text
    assert "Opini" in "\n".join(p.text for p in out_doc.paragraphs)
    assert "Pelaksanaan lomba ditetapkan tanggal 5 Desember 2026." in body_text
    # Action items table has header + 3 expanded rows
    act_table = out_doc.tables[1]
    assert len(act_table.rows) == 4
    assert [c.text for c in act_table.rows[1].cells] == [
        "1",
        "Kirim surat undangan resmi",
        "Citra",
        "2026-11-22",
    ]
    assert [c.text for c in act_table.rows[2].cells] == [
        "2",
        "Siapkan ruang aula & sound system",
        "-",
        "2026-11-24",
    ]
    assert [c.text for c in act_table.rows[3].cells] == [
        "3",
        "Rekap daftar peserta",
        "Budi",
        "-",
    ]
    # Verify header & footer rendered cleanly
    assert "Pengurus OSIS SMA Nusantara" in out_doc.sections[0].header.paragraphs[0].text
    assert "Notulen OSIS Nov · Versi 3" in out_doc.sections[0].footer.paragraphs[0].text


def test_representative_docx_fixture_suite() -> None:
    """Verify letter, multi-section orientation, tables, headers/footers, images & breaks."""
    d = docx.Document()
    # Section 1: portrait header/footer + simple letter & list & page break + image + table
    sec1 = d.sections[0]
    sec1.orientation = WD_ORIENT.PORTRAIT
    sec1.header.paragraphs[0].text = "Kop: {{org}}"
    sec1.footer.paragraphs[0].text = "Versi: {{ver}}"

    d.add_paragraph("Kepada Yth. {{ketua}} di {{tempat}}")
    d.add_paragraph("Daftar Agenda:", style="List Number")
    d.add_paragraph("{{agenda}}", style="List Number")

    pic_p = d.add_paragraph("Logo tersemat: ")
    pic_p.add_run().add_picture(io.BytesIO(_minimal_png_bytes()), width=Inches(0.5))

    d.add_page_break()  # type: ignore[no-untyped-call]

    tbl = d.add_table(rows=2, cols=3)
    tbl.rows[0].cells[0].text = "No"
    tbl.rows[0].cells[1].text = "Tugas"
    tbl.rows[0].cells[2].text = "PIC"
    tbl.rows[1].cells[0].text = "{{no}}"
    tbl.rows[1].cells[1].text = "{{tugas}}"
    tbl.rows[1].cells[2].text = "{{pic}}"

    # Section 2: landscape multi-section report block with distinct {{action_items}} summary
    sec2 = d.add_section()
    sec2.orientation = WD_ORIENT.LANDSCAPE
    sec2.page_width, sec2.page_height = sec2.page_height, sec2.page_width
    d.add_paragraph("Ringkasan Lintas Seksi: {{ringkasan}}")
    d.add_paragraph("Rekap Teks Tindak Lanjut:\n{{rekap_tindak_lanjut}}")

    buf = io.BytesIO()
    d.save(buf)
    mapping: dict[str, str | None] = {
        "org": "organizer",
        "ver": "version_number",
        "ketua": "chairperson",
        "tempat": "location",
        "agenda": "agenda_items",
        "no": "action_item_no",
        "tugas": "action_item_task",
        "pic": "action_item_assignee",
        "ringkasan": "discussion_summary",
        "rekap_tindak_lanjut": "action_items",
    }

    res = render_meeting_minutes_docx(
        template_bytes=buf.getvalue(),
        mapping=mapping,
        structured_content=_sample_meeting_content(),
        document_metadata={"version_number": 7},
    )
    out = docx.Document(io.BytesIO(res.docx_bytes))
    assert len(out.sections) == 2
    assert out.sections[0].orientation == WD_ORIENT.PORTRAIT
    assert out.sections[1].orientation == WD_ORIENT.LANDSCAPE
    assert "Kop: Pengurus OSIS SMA Nusantara" in out.sections[0].header.paragraphs[0].text
    assert "Versi: 7" in out.sections[0].footer.paragraphs[0].text
    assert len(out.inline_shapes) == 1
    # Verify page break XML element survived
    doc_xml = out.element.xml
    assert 'w:type="page"' in doc_xml
    assert len(out.tables[0].rows) == 4
    assert "Ringkasan Lintas Seksi:" in "\n".join(p.text for p in out.paragraphs)
    assert "1. Kirim surat undangan resmi — PIC: Citra" in "\n".join(p.text for p in out.paragraphs)


def test_action_items_empty_list_does_not_fabricate_fake_tasks() -> None:
    """Empty action_items renders a single neutral '-' row without inventing fake tasks."""
    tpl_bytes = build_notulen_rapat_resmi_v1_docx()
    content = _sample_meeting_content()
    content["action_items"] = []
    content["meeting_time"] = None
    content["location"] = None
    content["chairperson"] = None

    rendered = render_meeting_minutes_docx(
        template_bytes=tpl_bytes,
        mapping=BUILTIN_NOTULEN_DEFAULT_MAPPING,
        structured_content=content,
        document_metadata={"document_title": "Rapat Kosong", "version_number": 1},
    )
    assert rendered.action_item_rows_rendered == 0
    out = docx.Document(io.BytesIO(rendered.docx_bytes))
    act_table = out.tables[1]
    assert len(act_table.rows) == 2
    assert [c.text for c in act_table.rows[1].cells] == ["-", "-", "-", "-"]


def test_split_run_normalization_supported_and_rejected_cases() -> None:
    """Verify safe WordprocessingML split-run normalization and strict syntax rejections."""
    # 1. Supported: split across 3 <w:r> (preserving bold on first run), <w:proofErr>,
    # multiple <w:t> within one <w:r>, two placeholders in one paragraph, cell, header/footer & link
    body_ok = (
        "<w:p>"
        '  <w:r><w:rPr><w:b/></w:rPr><w:t>{{mee</w:t></w:r>'
        '  <w:proofErr w:type="spellStart"/>'
        "  <w:r><w:t>ting_</w:t><w:t>title}}</w:t></w:r>"
        '  <w:proofErr w:type="spellEnd"/>'
        '  <w:r><w:t xml:space="preserve"> — {{loc</w:t></w:r>'
        "  <w:r><w:t>ation}}</w:t></w:r>"
        "</w:p>"
        '<w:p><w:hyperlink r:id="rId1">'
        "  <w:r><w:t>{{org</w:t></w:r><w:r><w:t>anizer}}</w:t></w:r>"
        "</w:hyperlink></w:p>"
        "<w:tbl><w:tblGrid><w:gridCol w:w=\"5000\"/></w:tblGrid>"
        "<w:tr><w:tc><w:p>"
        "<w:r><w:t>{{meeting_</w:t></w:r><w:r><w:t>date}}</w:t></w:r>"
        "</w:p></w:tc></w:tr></w:tbl>"
    )
    docx_ok = _base_docx_with_body_xml(body_ok, with_header=True)
    # Split header & footer placeholders too
    hdr_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b"<w:p><w:r><w:t>{{chai</w:t></w:r><w:r><w:t>rperson}}</w:t></w:r></w:p>"
        b"</w:hdr>"
    )
    ftr_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b"<w:p><w:r><w:t>{{ver</w:t></w:r><w:r><w:t>sion_number}}</w:t></w:r></w:p>"
        b"</w:ftr>"
    )
    docx_ok = _patch_zip_part(
        docx_ok, {"word/header1.xml": hdr_xml, "word/footer1.xml": ftr_xml}
    )

    validated = validate_and_normalize_docx_template(docx_ok)
    assert validated.normalized_split_runs >= 5
    names = {str(p["name"]) for p in validated.placeholder_schema["placeholders"]}  # type: ignore[attr-defined]
    assert names == {
        "meeting_title",
        "location",
        "organizer",
        "meeting_date",
        "chairperson",
        "version_number",
    }

    rendered = render_meeting_minutes_docx(
        template_bytes=docx_ok,
        mapping={n: n for n in names},
        structured_content=_sample_meeting_content(),
        document_metadata={"version_number": 9},
    )
    out = docx.Document(io.BytesIO(rendered.docx_bytes))
    assert "Rapat Evaluasi Program Kerja OSIS — Aula Utama Sekolah" in out.paragraphs[0].text
    assert out.paragraphs[0].runs[0].bold is True
    assert "Sakti Arif" in out.sections[0].header.paragraphs[0].text
    assert "9" in out.sections[0].footer.paragraphs[0].text

    # 2. Supported: run containing <w:tab/> still preserves tab when preceding text has token
    tab_after_ok = _base_docx_with_body_xml(
        "<w:p><w:r><w:t>{{meeting_title}}</w:t><w:tab/><w:t>{{location}}</w:t></w:r></w:p>"
    )
    res_tab = render_meeting_minutes_docx(
        template_bytes=tab_after_ok,
        mapping={"meeting_title": "meeting_title", "location": "location"},
        structured_content=_sample_meeting_content(),
    )
    out_tab = docx.Document(io.BytesIO(res_tab.docx_bytes))
    assert "<w:tab/>" in out_tab.paragraphs[0]._element.xml

    # 3. Rejected cases
    bad_bodies = [
        # Crosses paragraph boundary
        "<w:p><w:r><w:t>{{meeting_</w:t></w:r></w:p><w:p><w:r><w:t>title}}</w:t></w:r></w:p>",
        # Crosses <w:tab/> inside a run
        "<w:p><w:r><w:t>{{meeting_</w:t><w:tab/><w:t>title}}</w:t></w:r></w:p>",
        # Crosses <w:br/> inside a run
        "<w:p><w:r><w:t>{{meeting_</w:t><w:br/><w:t>title}}</w:t></w:r></w:p>",
        # Crosses <w:drawing/>
        "<w:p><w:r><w:t>{{meeting_</w:t><w:drawing/><w:t>title}}</w:t></w:r></w:p>",
        # Crosses hyperlink boundary
        '<w:p><w:r><w:t>{{meeting_</w:t></w:r>'
        '<w:hyperlink r:id="r1"><w:r><w:t>title}}</w:t></w:r></w:hyperlink></w:p>',
        # Tracked change insertion <w:ins>
        '<w:p><w:ins w:id="1" w:author="x"><w:r><w:t>{{meeting_title}}</w:t></w:r></w:ins></w:p>',
        # Field code <w:instrText>
        "<w:p><w:r><w:instrText>{{meeting_title}}</w:instrText></w:r></w:p>",
        # Unclosed, stray, nested, empty braces
        "<w:p><w:r><w:t>{{meeting_title</w:t></w:r></w:p>",
        "<w:p><w:r><w:t>meeting_title}}</w:t></w:r></w:p>",
        "<w:p><w:r><w:t>{{{meeting_title}}}</w:t></w:r></w:p>",
        "<w:p><w:r><w:t>{{   }}</w:t></w:r></w:p>",
        # Jinja2 SSTI split across runs
        "<w:p><w:r><w:t>{% for x</w:t></w:r><w:r><w:t> in y %}</w:t></w:r></w:p>",
        "<w:p><w:r><w:t>{# secret </w:t></w:r><w:r><w:t>comment #}</w:t></w:r></w:p>",
        "<w:p><w:r><w:t>{{ ''.__cla</w:t></w:r><w:r><w:t>ss__ }}</w:t></w:r></w:p>",
        "<w:p><w:r><w:t>{{meeting_title.upper()}}</w:t></w:r></w:p>",
        "<w:p><w:r><w:t>{{meeting_title|upper}}</w:t></w:r></w:p>",
    ]
    for bad_xml in bad_bodies:
        bad_docx = _base_docx_with_body_xml(bad_xml)
        with pytest.raises(DocxTemplateError) as exc_info:
            validate_and_normalize_docx_template(bad_docx)
        assert exc_info.value.code == "TEMPLATE_INVALID"

    # Reject SSTI in docProps/core.xml and word/footnotes.xml
    clean = build_notulen_rapat_resmi_v1_docx()
    core_bad = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<cp:coreProperties '
        b'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        b'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        b"<dc:title>{{ ''.__class__ }}</dc:title>"
        b"</cp:coreProperties>"
    )
    with pytest.raises(DocxTemplateError) as prop_exc:
        patched_core = _patch_zip_part(clean, {"docProps/core.xml": core_bad})
        validate_and_normalize_docx_template(patched_core)
    assert prop_exc.value.code == "TEMPLATE_INVALID"


def test_xml_escaping_and_untrusted_content_treated_strictly_as_plain_text() -> None:
    """XML tags, Jinja expressions, and illegal XML control chars never execute or corrupt XML."""
    tpl = build_notulen_rapat_resmi_v1_docx()
    evil_content = _sample_meeting_content()
    evil_content["meeting_title"] = 'R&D <Anggaran> "Q4" & \'Evaluasi\''
    evil_content["location"] = "</w:t><w:r><w:t>INJECTED_TAG</w:t></w:r><w:t>"
    evil_content["discussion_summary"] = (
        "<script>alert(1)</script> & {{7*7}} {% if true %}X{% endif %}"
        "\x00\x0b\x1f\nBaris Kedua & <End>"
    )
    evil_content["action_items"] = [
        {
            "task": "Cek <xml> & </w:t>{{7*7}}",
            "assignee": "Rudi & <Tim>",
            "due_date": "2026-12-01",
        }
    ]

    rendered = render_meeting_minutes_docx(
        template_bytes=tpl,
        mapping=BUILTIN_NOTULEN_DEFAULT_MAPPING,
        structured_content=evil_content,
        document_metadata={"document_title": "Doc <A&B>", "version_number": 2},
    )
    # Every XML part in rendered docx must parse cleanly via defusedxml
    with zipfile.ZipFile(io.BytesIO(rendered.docx_bytes), mode="r") as zf:
        for entry in zf.namelist():
            if entry.endswith(".xml") or entry.endswith(".rels"):
                DefusedET.fromstring(zf.read(entry))

    out = docx.Document(io.BytesIO(rendered.docx_bytes))
    meta_tbl = out.tables[0]
    assert meta_tbl.rows[0].cells[1].text == 'R&D <Anggaran> "Q4" & \'Evaluasi\''
    # INJECTED_TAG must stay literal plain text inside a single run (never injected XML run tags)
    loc_cell = meta_tbl.rows[3].cells[1]
    assert loc_cell.text == "</w:t><w:r><w:t>INJECTED_TAG</w:t></w:r><w:t>"
    assert len(loc_cell.paragraphs[0].runs) == 1

    all_text = "\n".join(p.text for p in out.paragraphs)
    assert "<script>alert(1)</script> & {{7*7}} {% if true %}X{% endif %}" in all_text
    assert "49" not in all_text  # {{7*7}} was NEVER evaluated
    assert "\x00" not in all_text and "\x0b" not in all_text

    act_tbl = out.tables[1]
    assert [c.text for c in act_tbl.rows[1].cells] == [
        "1",
        "Cek <xml> & </w:t>{{7*7}}",
        "Rudi & <Tim>",
        "2026-12-01",
    ]


def test_action_item_repeating_row_uniqueness_and_mapping_validation() -> None:
    """Enforce <= 1 repeating action-item row, mandatory action_item_task, and no scalar mixing."""
    # 1. Two repeating rows in same table -> reject on validate/mapping
    two_rows_same_table = _base_docx_with_body_xml(
        "<w:tbl>"
        "<w:tr><w:tc><w:p><w:r><w:t>{{no1}}</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>{{tugas1}}</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>{{no2}}</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>{{tugas2}}</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
    )
    res_two = validate_and_normalize_docx_template(two_rows_same_table)
    with pytest.raises(DocxTemplateError) as e_two:
        validate_mapping_against_schema(
            res_two.placeholder_schema,
            {
                "no1": "action_item_no",
                "tugas1": "action_item_task",
                "no2": "action_item_no",
                "tugas2": "action_item_task",
            },
        )
    assert e_two.value.code == "TEMPLATE_INVALID"

    # 2. Same standard {{action_item_task}} across 2 rows -> auto-rejected during upload validation
    dup_std_rows = _base_docx_with_body_xml(
        "<w:tbl>"
        "<w:tr><w:tc><w:p><w:r><w:t>{{action_item_task}}</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>{{action_item_task}}</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
    )
    with pytest.raises(DocxTemplateError) as e_dup:
        validate_and_normalize_docx_template(dup_std_rows)
    assert e_dup.value.code == "TEMPLATE_INVALID"

    # 3. Missing action_item_task in repeating row
    only_no_row = _base_docx_with_body_xml(
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>{{no}}</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    res_no = validate_and_normalize_docx_template(only_no_row)
    with pytest.raises(DocxTemplateError) as e_no_task:
        validate_mapping_against_schema(res_no.placeholder_schema, {"no": "action_item_no"})
    assert e_no_task.value.code == "TEMPLATE_INVALID"

    # 4. Mixing scalar field into repeating action-item row
    mixed_row = _base_docx_with_body_xml(
        "<w:tbl><w:tr>"
        "<w:tc><w:p><w:r><w:t>{{judul}}</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>{{tugas}}</w:t></w:r></w:p></w:tc>"
        "</w:tr></w:tbl>"
    )
    res_mix = validate_and_normalize_docx_template(mixed_row)
    with pytest.raises(DocxTemplateError) as e_mix:
        validate_mapping_against_schema(
            res_mix.placeholder_schema,
            {"judul": "meeting_title", "tugas": "action_item_task"},
        )
    assert e_mix.value.code == "TEMPLATE_INVALID"

    # 5. Unknown target or unknown placeholder -> VALIDATION_ERROR
    with pytest.raises(DocxTemplateError) as e_unk:
        validate_mapping_against_schema(
            res_mix.placeholder_schema,
            {"judul": "nonexistent_target", "tugas": "action_item_task"},
        )
    assert e_unk.value.code == "VALIDATION_ERROR"

    # 6. Preview separates scalar/block resolved fields & action_item rows cleanly
    tpl = build_notulen_rapat_resmi_v1_docx()
    v_builtin = validate_and_normalize_docx_template(tpl)
    preview = build_meeting_minutes_preview(
        placeholder_schema=v_builtin.placeholder_schema,
        mapping=BUILTIN_NOTULEN_DEFAULT_MAPPING,
        structured_content=_sample_meeting_content(),
        document_metadata={"document_title": "Preview Rapat", "version_number": 2},
    )
    assert preview["has_action_item_repeating_row"] is True
    assert preview["resolved_placeholders"]["meeting_title"] == "Rapat Evaluasi Program Kerja OSIS"  # type: ignore[index]
    assert len(preview["action_item_rows_preview"]) == 3  # type: ignore[arg-type]


async def test_worker_render_docx_endpoint_auth_and_signed_callback() -> None:
    """POST /api/v1/internal/render-docx enforces HMAC auth, renders & delivers signed callback."""
    secret = "worker-render-test-hmac-secret-minimum-32-chars"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://internal-backend",
    )
    app = create_worker_app(settings)

    uploaded: dict[str, bytes] = {}
    delivered_callbacks: list[dict[str, object]] = []

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/v1/storage/presigned-upload":
            uploaded[request.url.params["key"]] = request.content
            return httpx.Response(200)
        if request.method == "POST" and request.url.path == "/api/v1/internal/workers/callback":
            verify_internal_request(
                secret=secret,
                provided_signature=request.headers.get("X-Internal-Signature", ""),
                timestamp=int(request.headers.get("X-Internal-Timestamp", "0")),
                event_id=request.headers.get("X-Internal-Event-Id", ""),
                method="POST",
                canonical_path=request.url.path,
                raw_body=request.content,
            )
            delivered_callbacks.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "data": {}})
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    app.state.callback_http_client = mock_client

    job_id = str(uuid4())
    output_key = f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{job_id}/notulen.docx"
    tpl_b64 = base64.b64encode(build_notulen_rapat_resmi_v1_docx()).decode("ascii")

    req_payload = {
        "job_id": job_id,
        "template_base64": tpl_b64,
        "mapping": BUILTIN_NOTULEN_DEFAULT_MAPPING,
        "structured_content": _sample_meeting_content(),
        "document_metadata": {"document_title": "Notulen Uji", "version_number": 1},
        "output_object_key": output_key,
        "upload_url": f"http://internal-backend/api/v1/storage/presigned-upload?key={output_key}",
        "deliver_callback": True,
        "callback_url": "http://internal-backend/api/v1/internal/workers/callback",
    }
    raw_body = json.dumps(req_payload).encode("utf-8")
    ts = int(time.time())
    evt_id = f"render-{uuid4()}"
    sig = sign_internal_request(
        secret=secret,
        timestamp=ts,
        event_id=evt_id,
        method="POST",
        canonical_path="/api/v1/internal/render-docx",
        raw_body=raw_body,
    )

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://worker-test"
        ) as ac:
            # Missing headers -> 401
            unauth_resp = await ac.post("/api/v1/internal/render-docx", content=raw_body)
            assert unauth_resp.status_code == 401

            # Authorized render -> 200, uploads bytes & sends signed callback
            res = await ac.post(
                "/api/v1/internal/render-docx",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Internal-Timestamp": str(ts),
                    "X-Internal-Event-Id": evt_id,
                    "X-Internal-Signature": sig,
                },
            )
            assert res.status_code == 200
            body = res.json()
            assert body["data"]["event_type"] == "completed"
            assert body["data"]["output_object_key"] == output_key
            assert body["callback_delivered"] is True
            assert output_key in uploaded
            rendered_doc = docx.Document(io.BytesIO(uploaded[output_key]))
            first_cell_text = rendered_doc.tables[0].rows[0].cells[1].text
            assert "Rapat Evaluasi Program Kerja OSIS" in first_cell_text
            assert len(delivered_callbacks) == 1
            assert delivered_callbacks[0]["event_type"] == "completed"
    finally:
        await mock_client.aclose()


@pytest.mark.parametrize(
    "malicious_body_xml",
    [
        '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>'
        '<w:bookmarkStart w:id="0" '
        'w:name="{% for i in range(4) %}{{ \'a\'.upper() }}{% endfor %}"/>'
        '<w:bookmarkEnd w:id="0"/>',
        '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p><!-- {{ 7*7 }} -->',
        '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r>'
        "<w:r><w:instrText>{</w:instrText></w:r>"
        "<w:r><w:instrText>{ 7*7 }</w:instrText></w:r>"
        "<w:r><w:instrText>}</w:instrText></w:r></w:p>",
        '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r>'
        '<w:del w:id="1" w:author="a">'
        "<w:r><w:delText>{</w:delText></w:r>"
        "<w:r><w:delText>{ 7*7 }</w:delText></w:r>"
        "<w:r><w:delText>}</w:delText></w:r>"
        "</w:del></w:p>",
    ],
)
async def test_worker_render_docx_fails_closed_on_jinja_bypass_vectors(
    malicious_body_xml: str,
) -> None:
    """Worker render endpoint must reject attribute/comment/split-node Jinja before evaluation."""
    secret = "worker-render-sec-hmac-secret-minimum-32-chars"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://internal-backend",
    )
    app = create_worker_app(settings)

    uploaded: dict[str, bytes] = {}
    delivered_callbacks: list[dict[str, object]] = []

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/v1/storage/presigned-upload":
            uploaded[request.url.params["key"]] = request.content
            return httpx.Response(200)
        if request.method == "POST" and request.url.path == "/api/v1/internal/workers/callback":
            verify_internal_request(
                secret=secret,
                provided_signature=request.headers.get("X-Internal-Signature", ""),
                timestamp=int(request.headers.get("X-Internal-Timestamp", "0")),
                event_id=request.headers.get("X-Internal-Event-Id", ""),
                method="POST",
                canonical_path=request.url.path,
                raw_body=request.content,
            )
            delivered_callbacks.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "data": {}})
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    app.state.callback_http_client = mock_client

    malicious_docx = _base_docx_with_body_xml(malicious_body_xml)
    job_id = str(uuid4())
    output_key = f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{job_id}/notulen.docx"
    req_payload = {
        "job_id": job_id,
        "template_base64": base64.b64encode(malicious_docx).decode("ascii"),
        "mapping": {"meeting_title": "meeting_title"},
        "structured_content": _sample_meeting_content(),
        "document_metadata": {"document_title": "Notulen Uji", "version_number": 1},
        "output_object_key": output_key,
        "upload_url": f"http://internal-backend/api/v1/storage/presigned-upload?key={output_key}",
        "deliver_callback": True,
        "callback_url": "http://internal-backend/api/v1/internal/workers/callback",
    }
    raw_body = json.dumps(req_payload).encode("utf-8")
    ts = int(time.time())
    evt_id = f"render-sec-{uuid4()}"
    sig = sign_internal_request(
        secret=secret,
        timestamp=ts,
        event_id=evt_id,
        method="POST",
        canonical_path="/api/v1/internal/render-docx",
        raw_body=raw_body,
    )

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://worker-test"
        ) as ac:
            res = await ac.post(
                "/api/v1/internal/render-docx",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Internal-Timestamp": str(ts),
                    "X-Internal-Event-Id": evt_id,
                    "X-Internal-Signature": sig,
                },
            )
            assert res.status_code == 200
            body = res.json()
            assert body["data"]["event_type"] == "failed"
            assert body["data"]["error_code"] == "TEMPLATE_INVALID"
            assert body["rendered_docx_base64"] is None
            assert body["callback_delivered"] is True
            assert uploaded == {}
            assert len(delivered_callbacks) == 1
            assert delivered_callbacks[0]["event_type"] == "failed"
            assert delivered_callbacks[0]["error_code"] == "TEMPLATE_INVALID"
    finally:
        await mock_client.aclose()


async def test_worker_render_docx_handles_custom_action_item_row_mapping() -> None:
    """Worker render endpoint renders mixed custom {{follow_up_task}} & {{action_item_assignee}}."""
    secret = "worker-render-custom-hmac-secret-minimum-32-chars"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://internal-backend",
    )
    app = create_worker_app(settings)

    uploaded: dict[str, bytes] = {}
    delivered_callbacks: list[dict[str, object]] = []

    async def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/v1/storage/presigned-upload":
            uploaded[request.url.params["key"]] = request.content
            return httpx.Response(200)
        if request.method == "POST" and request.url.path == "/api/v1/internal/workers/callback":
            verify_internal_request(
                secret=secret,
                provided_signature=request.headers.get("X-Internal-Signature", ""),
                timestamp=int(request.headers.get("X-Internal-Timestamp", "0")),
                event_id=request.headers.get("X-Internal-Event-Id", ""),
                method="POST",
                canonical_path=request.url.path,
                raw_body=request.content,
            )
            delivered_callbacks.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "data": {}})
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_handler))
    app.state.callback_http_client = mock_client

    custom_tpl = _base_docx_with_body_xml(
        "<w:p><w:r><w:t>{{judul}}</w:t></w:r></w:p>"
        "<w:tbl>"
        '<w:tblGrid><w:gridCol w:w="4000"/><w:gridCol w:w="3000"/></w:tblGrid>'
        "<w:tr><w:tc><w:p><w:r><w:t>Tugas</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>PIC</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>{{follow_up_task}}</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>{{action_item_assignee}}</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
    )
    job_id = str(uuid4())
    output_key = f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{job_id}/custom.docx"
    req_payload = {
        "job_id": job_id,
        "template_base64": base64.b64encode(custom_tpl).decode("ascii"),
        "mapping": {
            "judul": "meeting_title",
            "follow_up_task": "action_item_task",
            "action_item_assignee": "action_item_assignee",
        },
        "structured_content": _sample_meeting_content(),
        "document_metadata": {"document_title": "Notulen Custom"},
        "output_object_key": output_key,
        "upload_url": f"http://internal-backend/api/v1/storage/presigned-upload?key={output_key}",
        "deliver_callback": True,
        "callback_url": "http://internal-backend/api/v1/internal/workers/callback",
    }
    raw_body = json.dumps(req_payload).encode("utf-8")
    ts = int(time.time())
    evt_id = f"render-custom-{uuid4()}"
    sig = sign_internal_request(
        secret=secret,
        timestamp=ts,
        event_id=evt_id,
        method="POST",
        canonical_path="/api/v1/internal/render-docx",
        raw_body=raw_body,
    )

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://worker-test"
        ) as ac:
            res = await ac.post(
                "/api/v1/internal/render-docx",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Internal-Timestamp": str(ts),
                    "X-Internal-Event-Id": evt_id,
                    "X-Internal-Signature": sig,
                },
            )
            assert res.status_code == 200
            body = res.json()
            assert body["data"]["event_type"] == "completed"
            assert body["callback_delivered"] is True
            assert len(delivered_callbacks) == 1
            out = docx.Document(io.BytesIO(uploaded[output_key]))
            assert out.paragraphs[0].text == "Rapat Evaluasi Program Kerja OSIS"
            assert len(out.tables[0].rows) == 4
            assert [c.text for c in out.tables[0].rows[1].cells] == [
                "Kirim surat undangan resmi",
                "Citra",
            ]
            assert [c.text for c in out.tables[0].rows[2].cells] == [
                "Siapkan ruang aula & sound system",
                "-",
            ]
    finally:
        await mock_client.aclose()
