"""M8-02 & M8-03 tests for canonical preview, custom action-item mapping, and nested tables."""

import io
import zipfile

import docx

from docx_engine import (
    BUILTIN_NOTULEN_DEFAULT_MAPPING,
    DocxTemplateError,
    build_meeting_minutes_preview,
    build_notulen_rapat_resmi_v1_docx,
    compute_table_row_key,
    render_meeting_minutes_docx,
    validate_and_normalize_docx_template,
    validate_mapping_against_schema,
)


def _docx_from_body_xml(inner_body_xml: str, *, header_text: str | None = None) -> bytes:
    from lxml import etree  # type: ignore[import-untyped]

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    d = docx.Document()
    if header_text is not None:
        d.sections[0].header.paragraphs[0].text = header_text
    buf = io.BytesIO()
    d.save(buf)
    raw = buf.getvalue()

    with zipfile.ZipFile(io.BytesIO(raw), mode="r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
    orig_doc = entries["word/document.xml"].decode("utf-8")
    sect_idx = orig_doc.find("<w:sectPr")
    sect_tail = orig_doc[sect_idx : orig_doc.rfind("</w:body>")] if sect_idx != -1 else ""
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{w_ns}" xmlns:r="{r_ns}">'
        f"<w:body>{inner_body_xml}{sect_tail}</w:body>"
        "</w:document>"
    ).encode()
    # Ensure every synthetic <w:tbl> carries a valid <w:tblGrid> for docxtpl.fix_tables().
    root = etree.fromstring(doc_xml)
    for tbl in root.iter(f"{{{w_ns}}}tbl"):
        if tbl.find(f"{{{w_ns}}}tblGrid") is None:
            max_cols = max(
                (len(tr.findall(f"{{{w_ns}}}tc")) for tr in tbl.findall(f"{{{w_ns}}}tr")),
                default=1,
            )
            grid = etree.Element(f"{{{w_ns}}}tblGrid")
            for _ in range(max_cols):
                etree.SubElement(grid, f"{{{w_ns}}}gridCol", {f"{{{w_ns}}}w": "2400"})
            tbl.insert(0, grid)
    entries["word/document.xml"] = etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", standalone="yes"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zout:
        for k, v in entries.items():
            zout.writestr(k, v)
    return out.getvalue()


def test_preview_resolves_scalars_and_tracks_missing_optional_without_invention() -> None:
    """Preview resolves mapped scalars cleanly while isolating missing & unmapped fields."""
    tpl = _docx_from_body_xml(
        "<w:p><w:r><w:t>{{judul}} - {{tanggal}} - {{waktu}} - {{opsional_bebas}}</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>{{daftar_absen}} | {{opini}} | {{lokasi}}</w:t></w:r></w:p>"
    )
    validated = validate_and_normalize_docx_template(tpl)
    preview = build_meeting_minutes_preview(
        placeholder_schema=validated.placeholder_schema,
        mapping={
            "judul": "meeting_title",
            "tanggal": "meeting_date",
            "waktu": "meeting_time",
            "opsional_bebas": None,
            "daftar_absen": "absentees",
            "opini": "opinions",
            "lokasi": "location",
        },
        structured_content={
            "meeting_title": "Rapat Evaluasi M8",
            "meeting_date": "2026-11-23",
            "meeting_time": None,
            "location": "",
            "absentees": [],
            "opinions": [],
        },
    )
    assert preview["resolved_placeholders"] == {
        "judul": "Rapat Evaluasi M8",
        "tanggal": "2026-11-23",
    }
    assert preview["unmapped_placeholders"] == ["opsional_bebas"]
    assert preview["missing_placeholders"] == ["waktu", "daftar_absen", "opini", "lokasi"]
    assert preview["missing_source_fields"] == [
        "absentees",
        "location",
        "meeting_time",
        "opinions",
    ]
    assert preview["has_action_item_repeating_row"] is False
    assert preview["action_item_rows_preview"] == []
    assert any("opsional_bebas" in str(w) for w in preview["warnings"])  # type: ignore[attr-defined]


def test_preview_separates_repeating_action_items_and_renders_neutral_defaults() -> None:
    """Action-item rows stay separate from scalar fields and render neutral defaults."""
    tpl = build_notulen_rapat_resmi_v1_docx()
    validated = validate_and_normalize_docx_template(tpl)

    rich_preview = build_meeting_minutes_preview(
        placeholder_schema=validated.placeholder_schema,
        mapping=BUILTIN_NOTULEN_DEFAULT_MAPPING,
        structured_content={
            "meeting_title": "Rapat Operasional",
            "meeting_date": "2026-11-23",
            "attendees": ["Ani", "Budi"],
            "agenda_items": ["Agenda 1"],
            "action_items": [
                {"task": "Tugas A", "assignee": "Ani", "due_date": "2026-11-30"},
                {"task": "Tugas B", "assignee": None, "due_date": None},
                {"task": "Tugas C", "assignee": "Budi", "due_date": ""},
            ],
        },
        document_metadata={"document_title": "Notulen Ops", "version_number": 2},
    )
    assert rich_preview["has_action_item_repeating_row"] is True
    assert rich_preview["resolved_placeholders"]["meeting_title"] == "Rapat Operasional"  # type: ignore[index]
    assert "action_item_task" not in rich_preview["resolved_placeholders"]  # type: ignore[operator]
    assert rich_preview["action_item_rows_preview"] == [
        {
            "action_item_no": "1",
            "action_item_task": "Tugas A",
            "action_item_assignee": "Ani",
            "action_item_due_date": "2026-11-30",
        },
        {
            "action_item_no": "2",
            "action_item_task": "Tugas B",
            "action_item_assignee": "-",
            "action_item_due_date": "-",
        },
        {
            "action_item_no": "3",
            "action_item_task": "Tugas C",
            "action_item_assignee": "Budi",
            "action_item_due_date": "-",
        },
    ]

    empty_preview = build_meeting_minutes_preview(
        placeholder_schema=validated.placeholder_schema,
        mapping=BUILTIN_NOTULEN_DEFAULT_MAPPING,
        structured_content={
            "meeting_title": "Rapat Tanpa Tindak Lanjut",
            "meeting_date": "2026-11-23",
            "attendees": ["Ani"],
            "agenda_items": ["Satu"],
            "action_items": [],
        },
    )
    assert empty_preview["action_item_rows_preview"] == [
        {
            "action_item_no": "-",
            "action_item_task": "-",
            "action_item_assignee": "-",
            "action_item_due_date": "-",
        }
    ]
    assert any("Belum ada tindak lanjut" in str(w) for w in empty_preview["warnings"])  # type: ignore[attr-defined]


def test_custom_action_item_placeholder_names_validate_preview_and_render() -> None:
    """Custom names (e.g. {{follow_up_task}}) + mixed standard names work end-to-end."""
    # Mix custom placeholder {{follow_up_task}} with standard {{action_item_assignee}} in same row.
    tpl = _docx_from_body_xml(
        "<w:p><w:r><w:t>{{judul_rapat}}</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Ringkas Tindak Lanjut: {{rekap_tl}}</w:t></w:r></w:p>"
        "<w:tbl>"
        "<w:tr><w:tc><w:p><w:r><w:t>No</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Tugas</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>PIC</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Tenggat</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr>"
        "<w:tc><w:p><w:r><w:t>{{urut}}</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>{{follow_up_task}}</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>{{action_item_assignee}}</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>{{tenggat_tl}}</w:t></w:r></w:p></w:tc>"
        "</w:tr>"
        "</w:tbl>"
    )
    # Default upload validation (before caller mapping is applied) must NOT reject this template!
    validated = validate_and_normalize_docx_template(tpl)
    assert validated.suggested_mapping["follow_up_task"] is None
    assert validated.suggested_mapping["action_item_assignee"] is None

    custom_mapping: dict[str, str | None] = {
        "judul_rapat": "meeting_title",
        "rekap_tl": "action_items",
        "urut": "action_item_no",
        "follow_up_task": "action_item_task",
        "action_item_assignee": "action_item_assignee",
        "tenggat_tl": "action_item_due_date",
    }
    content: dict[str, object] = {
        "meeting_title": "Rapat Kustom Tindak Lanjut",
        "meeting_date": "2026-11-23",
        "attendees": ["Sakti"],
        "agenda_items": ["Audit M8-03"],
        "action_items": [
            {"task": "Perbaiki pratinjau", "assignee": "Rina", "due_date": "2026-11-25"},
            {"task": "Uji pemetaan kustom", "assignee": None, "due_date": None},
        ],
    }

    preview = build_meeting_minutes_preview(
        placeholder_schema=validated.placeholder_schema,
        mapping=custom_mapping,
        structured_content=content,
    )
    assert preview["resolved_placeholders"]["judul_rapat"] == "Rapat Kustom Tindak Lanjut"  # type: ignore[index]
    assert "Perbaiki pratinjau — PIC: Rina" in preview["resolved_placeholders"]["rekap_tl"]  # type: ignore[index]
    assert preview["action_item_rows_preview"] == [
        {
            "urut": "1",
            "follow_up_task": "Perbaiki pratinjau",
            "action_item_assignee": "Rina",
            "tenggat_tl": "2026-11-25",
        },
        {
            "urut": "2",
            "follow_up_task": "Uji pemetaan kustom",
            "action_item_assignee": "-",
            "tenggat_tl": "-",
        },
    ]

    rendered = render_meeting_minutes_docx(
        template_bytes=tpl,
        mapping=custom_mapping,
        structured_content=content,
    )
    assert rendered.action_item_rows_rendered == 2
    out_doc = docx.Document(io.BytesIO(rendered.docx_bytes))
    assert out_doc.paragraphs[0].text == "Rapat Kustom Tindak Lanjut"
    assert [c.text for c in out_doc.tables[0].rows[1].cells] == [
        "1",
        "Perbaiki pratinjau",
        "Rina",
        "2026-11-25",
    ]
    assert [c.text for c in out_doc.tables[0].rows[2].cells] == [
        "2",
        "Uji pemetaan kustom",
        "-",
        "-",
    ]


def test_custom_mapping_structural_rejections() -> None:
    """Enforce all approved repeating-row, target, and location constraints."""
    import pytest

    # 1. Action-item placeholder in header or body paragraph -> rejected
    hdr_tpl = _docx_from_body_xml(
        "<w:p><w:r><w:t>{{body_task}}</w:t></w:r></w:p>",
        header_text="{{hdr_task}}",
    )
    hdr_val = validate_and_normalize_docx_template(hdr_tpl)
    for bad_key in ("hdr_task", "body_task"):
        with pytest.raises(DocxTemplateError) as exc:
            validate_mapping_against_schema(
                hdr_val.placeholder_schema,
                {bad_key: "action_item_task"},
            )
        assert exc.value.code == "TEMPLATE_INVALID"
        assert exc.value.details.get("reason_code") == "action_item_row_outside_table"

    # 2. Two repeating rows across two distinct tables -> multiple_action_item_rows
    two_tbls = _docx_from_body_xml(
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>{{t1}}</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>{{t2}}</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    two_val = validate_and_normalize_docx_template(two_tbls)
    with pytest.raises(DocxTemplateError) as two_exc:
        validate_mapping_against_schema(
            two_val.placeholder_schema,
            {"t1": "action_item_task", "t2": "action_item_task"},
        )
    assert two_exc.value.code == "TEMPLATE_INVALID"
    assert two_exc.value.details.get("reason_code") == "multiple_action_item_rows"

    # 3. Missing action_item_task when mapping action_item_due_date
    no_task_tbl = _docx_from_body_xml(
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>{{tenggat}}</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    no_task_val = validate_and_normalize_docx_template(no_task_tbl)
    with pytest.raises(DocxTemplateError) as nt_exc:
        validate_mapping_against_schema(
            no_task_val.placeholder_schema,
            {"tenggat": "action_item_due_date"},
        )
    assert nt_exc.value.code == "TEMPLATE_INVALID"
    assert nt_exc.value.details.get("reason_code") == "missing_action_item_task_in_repeating_row"


def test_nested_table_coordinates_and_validation_rules() -> None:
    """Nested tables distinguish enclosing tc indices, support valid nesting & block invalid."""
    import pytest

    # A. Valid: outer layout row has scalar {{judul}} in tc[0], and nested action-item table tc[1].
    valid_nested = _docx_from_body_xml(
        "<w:tbl>"
        "<w:tr>"
        "  <w:tc><w:p><w:r><w:t>{{judul}}</w:t></w:r></w:p></w:tc>"
        "  <w:tc>"
        "    <w:p><w:r><w:t>Daftar Tugas</w:t></w:r></w:p>"
        "    <w:tbl>"
        "      <w:tr><w:tc><w:p><w:r><w:t>No</w:t></w:r></w:p></w:tc>"
        "            <w:tc><w:p><w:r><w:t>Tugas</w:t></w:r></w:p></w:tc></w:tr>"
        "      <w:tr><w:tc><w:p><w:r><w:t>{{no}}</w:t></w:r></w:p></w:tc>"
        "            <w:tc><w:p><w:r><w:t>{{follow_up_task}}</w:t></w:r></w:p></w:tc></w:tr>"
        "    </w:tbl>"
        "  </w:tc>"
        "</w:tr>"
        "</w:tbl>"
    )
    val = validate_and_normalize_docx_template(valid_nested)
    mapping: dict[str, str | None] = {
        "judul": "meeting_title",
        "no": "action_item_no",
        "follow_up_task": "action_item_task",
    }
    preview = build_meeting_minutes_preview(
        placeholder_schema=val.placeholder_schema,
        mapping=mapping,
        structured_content={
            "meeting_title": "Rapat Tabel Bersarang",
            "action_items": [
                {"task": "Tugas Bersarang 1"},
                {"task": "Tugas Bersarang 2"},
            ],
        },
    )
    assert preview["action_item_row_key"] == "word/document.xml:tbl[0]:tr[0]:tc[1]:tbl[0]:tr[1]"
    assert len(preview["action_item_rows_preview"]) == 2  # type: ignore[arg-type]

    rendered = render_meeting_minutes_docx(
        template_bytes=valid_nested,
        mapping=mapping,
        structured_content={
            "meeting_title": "Rapat Tabel Bersarang",
            "action_items": [
                {"task": "Tugas Bersarang 1"},
                {"task": "Tugas Bersarang 2"},
            ],
        },
    )
    assert rendered.action_item_rows_rendered == 2
    out_doc = docx.Document(io.BytesIO(rendered.docx_bytes))
    nested_tbl = out_doc.tables[0].rows[0].cells[1].tables[0]
    assert len(nested_tbl.rows) == 3
    assert [c.text for c in nested_tbl.rows[1].cells] == ["1", "Tugas Bersarang 1"]
    assert [c.text for c in nested_tbl.rows[2].cells] == ["2", "Tugas Bersarang 2"]

    # B. Invalid: two nested repeating tables inside tc[0] and tc[1] of same outer row
    # must produce DISTINCT keys (tc[0] vs tc[1]) and trigger multiple_action_item_rows!
    two_nested = _docx_from_body_xml(
        "<w:tbl><w:tr>"
        "  <w:tc><w:p/><w:tbl><w:tr><w:tc><w:p><w:r><w:t>{{t_a}}</w:t></w:r></w:p></w:tc>"
        "  </w:tr></w:tbl></w:tc>"
        "  <w:tc><w:p/><w:tbl><w:tr><w:tc><w:p><w:r><w:t>{{t_b}}</w:t></w:r></w:p></w:tc>"
        "  </w:tr></w:tbl></w:tc>"
        "</w:tr></w:tbl>"
    )
    two_val = validate_and_normalize_docx_template(two_nested)
    with pytest.raises(DocxTemplateError) as exc_dup_nested:
        validate_mapping_against_schema(
            two_val.placeholder_schema,
            {"t_a": "action_item_task", "t_b": "action_item_task"},
        )
    assert exc_dup_nested.value.code == "TEMPLATE_INVALID"
    assert exc_dup_nested.value.details.get("reason_code") == "multiple_action_item_rows"

    # C. Invalid: scalar inside nested table WITHIN an outer repeating row -> mixed scalar!
    scalar_in_nested_repeating = _docx_from_body_xml(
        "<w:tbl><w:tr>"
        "  <w:tc><w:p><w:r><w:t>{{follow_up_task}}</w:t></w:r></w:p></w:tc>"
        "  <w:tc><w:p/><w:tbl><w:tr><w:tc><w:p><w:r><w:t>{{nested_judul}}</w:t></w:r></w:p>"
        "  </w:tc></w:tr></w:tbl></w:tc>"
        "</w:tr></w:tbl>"
    )
    s_val = validate_and_normalize_docx_template(scalar_in_nested_repeating)
    with pytest.raises(DocxTemplateError) as exc_mix:
        validate_mapping_against_schema(
            s_val.placeholder_schema,
            {"follow_up_task": "action_item_task", "nested_judul": "meeting_title"},
        )
    assert exc_mix.value.code == "TEMPLATE_INVALID"
    assert exc_mix.value.details.get("reason_code") == "mixed_scalar_in_repeating_row"

    # Verify compute_table_row_key on empty elem without tr returns None
    from lxml import etree

    root = etree.fromstring(b'<w:p xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>')
    assert compute_table_row_key(root, "word/document.xml") is None


def test_builtin_notulen_structural_and_layout_across_ten_indonesian_scenarios() -> None:
    """Verify A4 page setup, fixed table geometry, header/footer separation & 10 scenarios."""
    from docx.oxml.ns import qn

    tpl_bytes = build_notulen_rapat_resmi_v1_docx()
    validated = validate_and_normalize_docx_template(tpl_bytes)
    assert validated.normalized_split_runs == 0

    scenarios: list[tuple[str, dict[str, object], dict[str, object] | None, int]] = [
        (
            "1_minimal_valid",
            {
                "meeting_title": "Rapat Koordinasi Mingguan",
                "meeting_date": "2026-11-23",
                "organizer": "Divisi Operasional",
                "chairperson": "Budi Santoso",
                "attendees": ["Budi Santoso", "Rina Kusuma"],
                "agenda_items": ["Evaluasi progres proyek"],
                "decisions": [{"decision": "Menyetujui jadwal rilis tahap 1."}],
                "action_items": [
                    {
                        "task": "Finalisasi jadwal",
                        "assignee": "Rina Kusuma",
                        "due_date": "2026-11-27",
                    }
                ],
            },
            {
                "document_title": "Notulen Minimal",
                "version_number": 1,
                "approved_at": "2026-11-23",
            },
            1,
        ),
        (
            "2_many_attendees",
            {
                "meeting_title": "Rapat Pleno Tahunan Lintas Divisi",
                "meeting_date": "2026-11-24",
                "organizer": "Sekretariat Perusahaan",
                "chairperson": "Ir. Hendra Wijaya",
                "attendees": [
                    f"Peserta Ke-{i:02d} (Unit Kerja Bidang {chr(65 + (i % 5))})"
                    for i in range(1, 28)
                ],
                "absentees": ["Siti Aminah (Cuti Tahunan)", "Dedi Kurniawan (Dinas Luar)"],
                "agenda_items": ["Pembukaan", "Laporan Keuangan", "Penutup"],
                "action_items": [],
            },
            {"document_title": "Notulen Pleno", "version_number": 2, "approved_at": "2026-11-24"},
            0,
        ),
        (
            "3_long_agenda_descriptions",
            {
                "meeting_title": "Rapat Pembahasan Rencana Strategis",
                "meeting_date": "2026-11-25",
                "organizer": "Direktorat Perencanaan",
                "chairperson": "Dr.Ratna Pertiwi",
                "attendees": ["Dr. Ratna Pertiwi", "Ahmad Fauzi"],
                "agenda_items": [
                    (
                        "Evaluasi menyeluruh terhadap implementasi kebijakan tata kelola arsip "
                        "digital pada seluruh unit operasional pusat dan cabang periode kuartal "
                        "IV tahun anggaran berjalan beserta mitigasi risiko kepatuhan regulasi."
                    )
                    for _ in range(5)
                ],
                "action_items": [],
            },
            {
                "document_title": "Notulen Agenda Panjang",
                "version_number": 1,
                "approved_at": "2026-11-25",
            },
            0,
        ),
        (
            "4_long_discussion_summary",
            {
                "meeting_title": "Rapat Tinjauan Arsitektur Sistem",
                "meeting_date": "2026-11-26",
                "organizer": "Tim Teknik Informasi",
                "chairperson": "Sakti Arif",
                "attendees": ["Sakti Arif", "Dewi Lestari", "Rizky Pratama"],
                "agenda_items": ["Audit performa rendering"],
                "discussion_summary": "\n".join(
                    [
                        "Paragraf pembahasan mendalam mengenai strategi partisi penyimpanan objek, "
                        "isolasi worker tanpa akses basis data inti, validasi integritas XML, dan "
                        "pengukuran waktu proses per dokumen agar tetap di bawah ambang batas SLA."
                        for _ in range(10)
                    ]
                ),
                "action_items": [],
            },
            {"document_title": "Notulen Teknis", "version_number": 4, "approved_at": "2026-11-26"},
            0,
        ),
        (
            "5_many_decisions",
            {
                "meeting_title": "Rapat Komite Anggaran & Kebijakan",
                "meeting_date": "2026-11-27",
                "organizer": "Komite Tata Kelola",
                "chairperson": "Drs. Bambang Sutrisno",
                "attendees": ["Drs. Bambang Sutrisno", "Lina Marlina"],
                "agenda_items": ["Penetapan keputusan komite"],
                "decisions": [
                    {
                        "decision": (
                            f"Menetapkan butir kebijakan resmi nomor {i} "
                            "untuk tahun fiskal 2027."
                        )
                    }
                    for i in range(1, 16)
                ],
                "action_items": [],
            },
            {
                "document_title": "Notulen Keputusan",
                "version_number": 1,
                "approved_at": "2026-11-27",
            },
            0,
        ),
        (
            "6_multiple_action_items",
            {
                "meeting_title": "Rapat Persiapan Audit Eksternal",
                "meeting_date": "2026-11-28",
                "organizer": "Divisi Kepatuhan",
                "chairperson": "Maya Sari",
                "attendees": ["Maya Sari", "Andi Wijaya", "Beni Saputra"],
                "agenda_items": ["Pembagian tugas dokumen audit"],
                "action_items": [
                    {
                        "task": f"Menyiapkan berkas bukti pemeriksaan paket #{i}",
                        "assignee": f"PIC Unit {i}",
                        "due_date": f"2026-12-{(i % 20) + 1:02d}",
                    }
                    for i in range(1, 13)
                ],
            },
            {"document_title": "Notulen Audit", "version_number": 2, "approved_at": "2026-11-28"},
            12,
        ),
        (
            "7_long_task_descriptions",
            {
                "meeting_title": "Rapat Koordinasi Pengadaan Infrastruktur",
                "meeting_date": "2026-11-29",
                "organizer": "Unit Pengadaan",
                "chairperson": "Eko Prasetyo",
                "attendees": ["Eko Prasetyo", "Nadia Putri"],
                "agenda_items": ["Spesifikasi teknis pengadaan"],
                "action_items": [
                    {
                        "task": (
                            "Menyusun dokumen Kerangka Acuan Kerja (KAK) pengadaan perangkat "
                            "server redundan lengkap dengan matriks kepatuhan tingkat komponen "
                            "dalam negeri (TKDN) dan lampiran spesifikasi SLA tiga tahun."
                        ),
                        "assignee": "Nadia Putri (Kepala Subbagian Pengadaan)",
                        "due_date": "2026-12-15",
                    }
                ],
            },
            {
                "document_title": "Notulen Pengadaan",
                "version_number": 1,
                "approved_at": "2026-11-29",
            },
            1,
        ),
        (
            "8_missing_optional_fields",
            {
                "meeting_title": "Rapat Singkat Tanpa Field Opsional",
                "meeting_date": "2026-11-30",
                "meeting_time": None,
                "location": "",
                "organizer": None,
                "chairperson": None,
                "attendees": [],
                "absentees": [],
                "agenda_items": [],
                "discussion_summary": "",
                "opinions": [],
                "proposals": [],
                "decisions": [],
                "action_items": [],
            },
            None,
            0,
        ),
        (
            "9_large_multipage_content",
            {
                "meeting_title": "Rapat Kerja Tahunan Nasional 2026/2027",
                "meeting_date": "2026-12-01",
                "meeting_time": "08:30 - 17:00 WIB",
                "location": "Auditorium Utama Lantai 8, Gedung Merdeka Jakarta",
                "organizer": "Direktorat Utama & Sekretariat Bersama",
                "chairperson": "Prof. Dr. Slamet Riyadi",
                "attendees": [f"Delegasi Wilayah {i}" for i in range(1, 31)],
                "agenda_items": [f"Agenda Sesi {i}: Review Target & Anggaran" for i in range(1, 9)],
                "discussion_summary": "\n".join(
                    (
                        f"Catatan pembahasan sesi {i}: Evaluasi capaian indikator kinerja "
                        "utama dan tantangan lapangan."
                    )
                    for i in range(1, 18)
                ),
                "opinions": [
                    {
                        "speaker": f"Pembicara {i}",
                        "statement": f"Pandangan strategis ke-{i} terkait efisiensi.",
                    }
                    for i in range(1, 9)
                ],
                "proposals": [
                    {
                        "proposer": f"Divisi {i}",
                        "proposal": f"Usulan program prioritas #{i}",
                        "status": "proposed",
                    }
                    for i in range(1, 7)
                ],
                "decisions": [
                    {
                        "decision": (
                            f"Keputusan Musyawarah Nasional Butir #{i} disetujui secara aklamasi."
                        )
                    }
                    for i in range(1, 11)
                ],
                "action_items": [
                    {
                        "task": (
                            f"Pelaksanaan rencana kerja strategis gelombang {i} "
                            "pada seluruh kantor wilayah."
                        ),
                        "assignee": f"Koordinator Wilayah {i}",
                        "due_date": "2027-01-15",
                    }
                    for i in range(1, 23)
                ],
            },
            {
                "document_title": "Notulen Rakernas 2026",
                "version_number": 5,
                "approved_at": "2026-12-01",
            },
            22,
        ),
        (
            "10_indonesian_punctuation_numbers_and_long_words",
            {
                "meeting_title": "Evaluasi Pagu Rp 1.250.000.000,00 (TA 2026/2027) — Sesi #1 & #2",
                "meeting_date": "2026-12-02",
                "meeting_time": "13.30–15.45 WIB",
                "location": "Ruang Rapat Bhinneka Lt. 3 (Gedung A/B)",
                "organizer": "PT Nusantara Telekomunikasi & Informatika Tbk.",
                "chairperson": "R.A. Kartini Kusumawardhani, S.H., M.H.",
                "attendees": [
                    "R.A. Kartini Kusumawardhani, S.H., M.H.",
                    "Ir. Soedjatmoko <keuangan@contoh.id>",
                ],
                "agenda_items": [
                    (
                        "Verifikasi kontrak #KTR/2026/XI/089-REV2 senilai "
                        "Rp 1.250.000.000,00 (12,5% PPN)"
                    ),
                    (
                        "Pengujian tautan panjang https://arsip-internal.nusantara-contoh.example/"
                        "dokumen/tahun-2026/notulen-rapat-resmi-verifikasi-keuangan-semester-dua"
                    ),
                ],
                "decisions": [
                    {
                        "decision": (
                            "Realisasi termin ke-1 sebesar 30% (Rp 375.000.000,00) "
                            "disetujui & siap dicairkan."
                        )
                    }
                ],
                "action_items": [
                    {
                        "task": (
                            "Unggah berita acara serah terima & faktur pajak ke "
                            "https://portal.nusantara-contoh.example/pajak/2026/12/02"
                        ),
                        "assignee": "Bagian Akuntansi & Perpajakan",
                        "due_date": "2026-12-10",
                    }
                ],
            },
            {
                "document_title": "Notulen Keuangan #089/REV-2",
                "version_number": 1,
                "approved_at": "2026-12-02",
            },
            1,
        ),
    ]

    for scenario_name, content, metadata, expected_rows in scenarios:
        rendered = render_meeting_minutes_docx(
            template_bytes=tpl_bytes,
            mapping=BUILTIN_NOTULEN_DEFAULT_MAPPING,
            structured_content=content,
            document_metadata=metadata,
        )
        assert rendered.action_item_rows_rendered == expected_rows, scenario_name

        # 1. Valid OOXML package with zero unrendered template braces anywhere
        with zipfile.ZipFile(io.BytesIO(rendered.docx_bytes), mode="r") as zin:
            for name in zin.namelist():
                if name.startswith("word/") and name.endswith(".xml"):
                    raw_xml = zin.read(name).decode("utf-8", errors="ignore")
                    assert "{{" not in raw_xml and "}}" not in raw_xml, (scenario_name, name)

        # 2. A4 portrait page geometry & header/footer separation
        out_doc = docx.Document(io.BytesIO(rendered.docx_bytes))
        sec = out_doc.sections[0]
        assert sec.page_width is not None and sec.page_height is not None
        assert abs(sec.page_width.cm - 21.0) < 0.05, scenario_name
        assert abs(sec.page_height.cm - 29.7) < 0.05, scenario_name
        assert sec.different_first_page_header_footer is True, scenario_name
        assert sec.first_page_header.paragraphs[0].text.strip() == "", scenario_name
        assert "NOTULEN RAPAT RESMI" in sec.header.paragraphs[0].text, scenario_name
        assert "Versi" in sec.first_page_footer.paragraphs[0].text, scenario_name
        assert "Versi" in sec.footer.paragraphs[0].text, scenario_name

        # 3. Fixed table geometry, synchronized tblGrid == tcW (9072 dxa), and cantSplit on all rows
        assert len(out_doc.tables) == 3, scenario_name
        for tbl_idx, tbl in enumerate(out_doc.tables):
            tbl_xml = tbl._tbl
            tbl_pr = tbl_xml.tblPr
            tbl_w = tbl_pr.find(qn("w:tblW"))
            tbl_layout = tbl_pr.find(qn("w:tblLayout"))
            assert tbl_w is not None and int(tbl_w.get(qn("w:w"))) == 9072, (
                scenario_name,
                tbl_idx,
            )
            assert tbl_layout is not None and tbl_layout.get(qn("w:type")) == "fixed", (
                scenario_name,
                tbl_idx,
            )

            grid = tbl_xml.find(qn("w:tblGrid"))
            assert grid is not None, (scenario_name, tbl_idx)
            grid_widths = [int(gc.get(qn("w:w"))) for gc in grid.findall(qn("w:gridCol"))]
            assert sum(grid_widths) == 9072, (scenario_name, tbl_idx)

            for r_idx, tr in enumerate(tbl_xml.findall(qn("w:tr"))):
                tr_pr = tr.find(qn("w:trPr"))
                assert tr_pr is not None and tr_pr.find(qn("w:cantSplit")) is not None, (
                    scenario_name,
                    tbl_idx,
                    r_idx,
                )
                row_tc_widths = [
                    int(tc.find(qn("w:tcPr")).find(qn("w:tcW")).get(qn("w:w")))
                    for tc in tr.findall(qn("w:tc"))
                ]
                assert row_tc_widths == grid_widths, (scenario_name, tbl_idx, r_idx)

        # Action items table header repeats across page breaks
        act_header_tr_pr = out_doc.tables[1].rows[0]._tr.find(qn("w:trPr"))
        assert (
            act_header_tr_pr is not None and act_header_tr_pr.find(qn("w:tblHeader")) is not None
        ), scenario_name

        # Scenario 8 must render neutral '-' values instead of blank table cells or empty sections
        if scenario_name == "8_missing_optional_fields":
            meta_values = [row.cells[1].text for row in out_doc.tables[0].rows]
            assert meta_values[2:] == ["-", "-", "-", "-"]
            assert [c.text for c in out_doc.tables[1].rows[1].cells] == ["-", "-", "-", "-"]
            body_lines = [p.text for p in out_doc.paragraphs]
            assert "-" in body_lines
