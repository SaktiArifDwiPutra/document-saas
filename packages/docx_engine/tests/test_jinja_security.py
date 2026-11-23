"""Security and AST-allowlist regression tests for M8-01 DOCX template validation."""

import io
import zipfile

import docx
import docxtpl  # type: ignore[import-untyped]
import pytest

from docx_engine import (
    BUILTIN_NOTULEN_DEFAULT_MAPPING,
    DocxTemplateError,
    build_notulen_rapat_resmi_v1_docx,
    render_meeting_minutes_docx,
    validate_and_normalize_docx_template,
)
from docx_engine.jinja_guard import (
    StrictAllowlistedJinjaEnvironment,
    assert_strict_jinja_source,
)


def _sample_content() -> dict[str, object]:
    return {
        "meeting_title": "Rapat Keamanan Template M8",
        "meeting_date": "2026-11-19",
        "meeting_time": "10.00 WIB",
        "location": "Ruang Rapat A",
        "organizer": "Divisi Teknik",
        "chairperson": "Budi Santoso",
        "attendees": ["Budi Santoso", "Citra Lestari"],
        "absentees": ["Doni Pratama"],
        "agenda_items": ["Audit Keamanan Template", "Pengesahan Standar"],
        "discussion_summary": "Pembahasan pengamanan engine DOCX.\nSemua template wajib lolos AST.",
        "opinions": [{"statement": "Perlu validasi ketat.", "speaker": "Citra Lestari"}],
        "proposals": [
            {
                "proposal": "Terapkan allowlist AST penuh",
                "proposer": "Budi Santoso",
                "status": "proposed",
            }
        ],
        "decisions": [{"decision": "Hanya placeholder {{nama}} yang diizinkan."}],
        "action_items": [
            {
                "task": "Finalisasi uji regresi\nVerifikasi laporan akhir",
                "assignee": "Citra Lestari",
                "due_date": "2026-11-25",
            },
            {
                "task": "Arsipkan dokumentasi teknis",
                "assignee": None,
                "due_date": None,
            },
        ],
    }


def _patch_zip_entries(base_docx: bytes, updates: dict[str, bytes]) -> bytes:
    with zipfile.ZipFile(io.BytesIO(base_docx), mode="r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
    entries.update(updates)
    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, raw in entries.items():
            zout.writestr(name, raw)
    return out.getvalue()


def _base_template_with_header_footer(
    body_xml_override: str | None = None,
    *,
    header_xml_override: bytes | None = None,
    footer_xml_override: bytes | None = None,
    extra_parts: dict[str, bytes] | None = None,
) -> bytes:
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "Kop: {{organizer}}"
    d.sections[0].footer.paragraphs[0].text = "Doc: {{document_title}}"
    d.add_paragraph("Judul: {{meeting_title}}")
    buf = io.BytesIO()
    d.save(buf)
    raw = buf.getvalue()

    updates: dict[str, bytes] = {}
    if body_xml_override is not None:
        with zipfile.ZipFile(io.BytesIO(raw), mode="r") as zin:
            orig_doc = zin.read("word/document.xml").decode("utf-8")
        sect_idx = orig_doc.find("<w:sectPr")
        sect_tail = orig_doc[sect_idx : orig_doc.rfind("</w:body>")] if sect_idx != -1 else ""
        updates["word/document.xml"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
            f"<w:body>{body_xml_override}{sect_tail}</w:body>"
            "</w:document>"
        ).encode()
    if header_xml_override is not None:
        updates["word/header1.xml"] = header_xml_override
    if footer_xml_override is not None:
        updates["word/footer1.xml"] = footer_xml_override
    if extra_parts:
        updates.update(extra_parts)
    return _patch_zip_entries(raw, updates) if updates else raw


@pytest.mark.parametrize(
    ("vector_name", "malicious_docx_builder"),
    [
        (
            "jinja_expr_in_xml_bookmark_attribute",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>'
                '<w:bookmarkStart w:id="0" w:name="{{ 7*7 }}"/>'
                '<w:bookmarkEnd w:id="0"/>'
            ),
        ),
        (
            "jinja_expr_in_drawing_docpr_attribute",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t>'
                '<wp:docPr id="1" name="pic" descr="{{ 7*7 }}"/></w:r></w:p>'
            ),
        ),
        (
            "jinja_statement_in_xml_attribute",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>'
                '<w:bookmarkStart w:id="0" w:name="{% set x = 6*7 %}{{ x }}"/>'
                '<w:bookmarkEnd w:id="0"/>'
            ),
        ),
        (
            "jinja_loop_and_method_call_in_xml_attribute",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>'
                '<w:bookmarkStart w:id="0" '
                'w:name="{% for i in range(4) %}{{ \'a\'.upper() }}{% endfor %}"/>'
                '<w:bookmarkEnd w:id="0"/>'
            ),
        ),
        (
            "jinja_expr_in_header_attribute",
            lambda: _base_template_with_header_footer(
                header_xml_override=(
                    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    b'<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    b'<w:bookmarkStart w:id="1" w:name="{{ 7*7 }}"/>'
                    b"<w:p><w:r><w:t>{{organizer}}</w:t></w:r></w:p>"
                    b'<w:bookmarkEnd w:id="1"/>'
                    b"</w:hdr>"
                )
            ),
        ),
        (
            "jinja_expr_in_body_xml_comment",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p><!-- {{ 7*7 }} -->'
            ),
        ),
        (
            "jinja_statement_in_body_xml_comment",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>'
                '<!-- {% set x = 6*7 %}{{ x }} -->'
            ),
        ),
        (
            "jinja_method_call_in_header_xml_comment",
            lambda: _base_template_with_header_footer(
                header_xml_override=(
                    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    b'<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    b"<!-- {{ 'hdr'.upper() }} -->"
                    b"<w:p><w:r><w:t>{{organizer}}</w:t></w:r></w:p>"
                    b"</w:hdr>"
                )
            ),
        ),
        (
            "jinja_expr_in_footer_xml_comment",
            lambda: _base_template_with_header_footer(
                footer_xml_override=(
                    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    b'<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    b"<!-- {% if true %}X{% endif %} -->"
                    b"<w:p><w:r><w:t>{{document_title}}</w:t></w:r></w:p>"
                    b"</w:ftr>"
                )
            ),
        ),
        (
            "jinja_expr_in_xml_processing_instruction",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p><?custom {{ 7*7 }} ?>'
            ),
        ),
        (
            "split_jinja_across_w_instrText",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r>'
                "<w:r><w:instrText>{</w:instrText></w:r>"
                "<w:r><w:instrText>{ 7*7 }</w:instrText></w:r>"
                "<w:r><w:instrText>}</w:instrText></w:r></w:p>"
            ),
        ),
        (
            "split_jinja_across_w_delText",
            lambda: _base_template_with_header_footer(
                '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r>'
                '<w:del w:id="1" w:author="attacker">'
                "<w:r><w:delText>{</w:delText></w:r>"
                "<w:r><w:delText>{ 7*7 }</w:delText></w:r>"
                "<w:r><w:delText>}</w:delText></w:r>"
                "</w:del></w:p>"
            ),
        ),
        (
            "smuggled_tail_after_w_t",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{{meeting_title}}</w:t>{{ 7*7 }}</w:r></w:p>"
            ),
        ),
        (
            "cross_paragraph_patch_xml_split_braces",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>{meeting_title}}</w:t></w:r></w:p>"
            ),
        ),
        (
            "cross_paragraph_patch_xml_split_statement",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>{</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>% set x = 6*7 %</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>}</w:t></w:r></w:p>"
            ),
        ),
        (
            "jinja_in_docprops_core_attribute",
            lambda: _base_template_with_header_footer(
                extra_parts={
                    "docProps/core.xml": (
                        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        b'<cp:coreProperties '
                        b'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/'
                        b'core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">'
                        b'<dc:title xml:lang="{{ 7*7 }}">Dokumen</dc:title>'
                        b"</cp:coreProperties>"
                    )
                }
            ),
        ),
        (
            "method_call_expression",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{{meeting_title.upper()}}</w:t></w:r></w:p>"
            ),
        ),
        (
            "attribute_access_dunder",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{{().__class__}}</w:t></w:r></w:p>"
            ),
        ),
        (
            "filter_expression",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{{meeting_title|upper}}</w:t></w:r></w:p>"
            ),
        ),
        (
            "user_authored_for_loop",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{% for item in attendees %}{{item}}{% endfor %}</w:t></w:r></w:p>"
            ),
        ),
        (
            "user_authored_if_conditional",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{% if meeting_title %}ok{% endif %}</w:t></w:r></w:p>"
            ),
        ),
        (
            "jinja_assignment_macro_include_import_comment",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{% set a = 1 %}{% macro m() %}x{% endmacro %}"
                "{% include 'x' %}{% import 'x' as y %}{# secret #}</w:t></w:r></w:p>"
            ),
        ),
        (
            "docxtpl_escape_sequence",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{_{ 7*7 }_}</w:t></w:r></w:p>"
            ),
        ),
        (
            "spoofed_internal_engine_row_prefix",
            lambda: _base_template_with_header_footer(
                "<w:p><w:r><w:t>{{__row_0_task}}</w:t></w:r></w:p>"
            ),
        ),
    ],
)
def test_malicious_jinja_vectors_fail_closed_in_validator_and_renderer(
    vector_name: str,
    malicious_docx_builder: object,
) -> None:
    """Every audit bypass vector & unsupported Jinja construct must fail before Jinja2 runs."""
    assert callable(malicious_docx_builder)
    raw_docx = malicious_docx_builder()

    with pytest.raises(DocxTemplateError) as val_exc:
        validate_and_normalize_docx_template(raw_docx)
    assert val_exc.value.code == "TEMPLATE_INVALID", f"{vector_name}: {val_exc.value}"

    # Direct renderer invocation on an unvalidated malicious template must also fail closed.
    with pytest.raises(DocxTemplateError) as rnd_exc:
        render_meeting_minutes_docx(
            template_bytes=raw_docx,
            mapping={
                "meeting_title": "meeting_title",
                "organizer": "organizer",
                "document_title": "document_title",
            },
            structured_content=_sample_content(),
            document_metadata={"document_title": "Notulen Uji"},
        )
    assert rnd_exc.value.code == "TEMPLATE_INVALID", f"{vector_name}: {rnd_exc.value}"


def test_direct_ast_allowlist_and_strict_jinja_environment_fail_before_eval() -> None:
    """Direct Jinja AST inspection and StrictAllowlistedJinjaEnvironment block side effects."""
    allowed = frozenset({"meeting_title", "__row_0_task"})
    called = False

    def spy_callable() -> str:
        nonlocal called
        called = True
        return "EXECUTED"

    env = StrictAllowlistedJinjaEnvironment(allowed_names=allowed, autoescape=True)
    malicious_sources = [
        "{{ spy() }}",
        "{{ meeting_title.upper() }}",
        "{{ meeting_title|upper }}",
        "{{ 7 * 7 }}",
        "{{ true }}",
        "{{ unlisted_var }}",
        "{% for i in range(3) %}{{ meeting_title }}{% endfor %}",
        "{% if meeting_title %}{{ meeting_title }}{% endif %}",
        "{% set x = spy() %}{{ x }}",
        "{% macro m() %}{{ spy() }}{% endmacro %}",
        "{% include 'other.xml' %}",
        "{% import 'other.xml' as mod %}",
        "{# secret #}",
        "{{- meeting_title -}}",
        "{_{ meeting_title }_}",
    ]
    for src in malicious_sources:
        with pytest.raises(DocxTemplateError) as exc_info:
            assert_strict_jinja_source(src, allowed_names=allowed, part_name="word/document.xml")
        assert exc_info.value.code == "TEMPLATE_INVALID"

        with pytest.raises(DocxTemplateError) as env_exc:
            env.from_string(src, globals={"spy": spy_callable})
        assert env_exc.value.code == "TEMPLATE_INVALID"

    assert called is False

    # Approved simple placeholders and engine-generated row tokens render cleanly.
    ok_tpl = env.from_string("<w:t>{{meeting_title}} - {{__row_0_task}}</w:t>")
    assert ok_tpl.render({"meeting_title": "A&B", "__row_0_task": "Tugas"}) == (
        "<w:t>A&amp;B - Tugas</w:t>"
    )

    # Even if upload validation were skipped completely, docxtpl + StrictAllowlistedJinjaEnvironment
    # fails closed on unvalidated malicious XML attributes and XML comments.
    unvalidated_malicious = _base_template_with_header_footer(
        '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>'
        '<w:bookmarkStart w:id="0" w:name="{{ 7*7 }}"/>'
        '<w:bookmarkEnd w:id="0"/>'
        "<!-- {% set x = 6*7 %}{{ x }} -->"
    )
    direct_tpl = docxtpl.DocxTemplate(io.BytesIO(unvalidated_malicious))
    with pytest.raises(DocxTemplateError) as direct_exc:
        direct_tpl.render({"meeting_title": "Rapat"}, jinja_env=env, autoescape=True)
    assert direct_exc.value.code == "TEMPLATE_INVALID"


def test_footnotes_part_with_jinja_payload_is_rejected() -> None:
    """Word footnotes XML processed by docxtpl must reject embedded Jinja payloads."""
    base = build_notulen_rapat_resmi_v1_docx()
    footnotes_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b'<w:footnote w:id="1"><w:p><w:r><w:t>{{ 7*7 }}</w:t></w:r></w:p></w:footnote>'
        b"</w:footnotes>"
    )
    patched = _patch_zip_entries(base, {"word/footnotes.xml": footnotes_xml})
    with pytest.raises(DocxTemplateError) as exc:
        validate_and_normalize_docx_template(patched)
    assert exc.value.code == "TEMPLATE_INVALID"


def test_positive_legitimate_templates_and_single_curly_guids_unaffected() -> None:
    """Legitimate scalar/split-run placeholders, repeating rows, escaping & GUIDs work cleanly."""
    tpl_xml = (
        '<w:bookmarkStart w:id="0" w:name="{6B29FC40-CA47-1067-B31D-00DD010662DA}"/>'
        "<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>{{mee</w:t></w:r>"
        '<w:proofErr w:type="spellStart"/>'
        "<w:r><w:t>ting_title}}</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>{{ringkasan}}</w:t></w:r></w:p>"
        '<w:tbl><w:tblGrid><w:gridCol w:w="1000"/><w:gridCol w:w="5000"/></w:tblGrid>'
        "<w:tr><w:tc><w:p><w:r><w:t>No</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Tugas</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>{{no}}</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>{{tugas}}</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
        '<w:bookmarkEnd w:id="0"/>'
    )
    custom_docx = _base_template_with_header_footer(tpl_xml)
    validated = validate_and_normalize_docx_template(custom_docx)
    assert validated.normalized_split_runs >= 1

    content = _sample_content()
    content["meeting_title"] = 'Rapat <R&D> & "Uji" </w:t><w:r><w:t>INJ</w:t></w:r><w:t> {{7*7}}'
    rendered = render_meeting_minutes_docx(
        template_bytes=custom_docx,
        mapping={
            "organizer": "organizer",
            "document_title": "document_title",
            "meeting_title": "meeting_title",
            "ringkasan": "discussion_summary",
            "no": "action_item_no",
            "tugas": "action_item_task",
        },
        structured_content=content,
        document_metadata={"document_title": "Dokumen Aman & Resmi"},
    )
    assert rendered.action_item_rows_rendered == 2
    out = docx.Document(io.BytesIO(rendered.docx_bytes))
    assert out.paragraphs[0].text == content["meeting_title"]
    assert out.paragraphs[0].runs[0].bold is True
    assert "Divisi Teknik" in out.sections[0].header.paragraphs[0].text
    assert "Dokumen Aman & Resmi" in out.sections[0].footer.paragraphs[0].text
    assert out.tables[0].rows[1].cells[1].text == "Finalisasi uji regresi\nVerifikasi laporan akhir"
    assert out.tables[0].rows[2].cells[1].text == "Arsipkan dokumentasi teknis"

    # Built-in template continues rendering identically under strict guard
    builtin_rendered = render_meeting_minutes_docx(
        template_bytes=build_notulen_rapat_resmi_v1_docx(),
        mapping=BUILTIN_NOTULEN_DEFAULT_MAPPING,
        structured_content=_sample_content(),
        document_metadata={"document_title": "Notulen Uji", "version_number": 1},
    )
    assert builtin_rendered.action_item_rows_rendered == 2

