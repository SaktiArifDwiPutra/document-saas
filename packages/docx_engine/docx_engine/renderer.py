"""Safe plain-text DOCX renderer, preview builder, and XML escaping (Milestone M8)."""

import copy
import hashlib
import io
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import docxtpl  # type: ignore[import-untyped]
from defusedxml import ElementTree as DefusedET  # type: ignore[import-untyped]
from docx import Document as DocxDocument
from jinja2 import StrictUndefined
from lxml import etree  # type: ignore[import-untyped]

from docx_engine.catalog import ACTION_ITEM_ROW_TARGETS, SCALAR_AND_BLOCK_TARGETS
from docx_engine.errors import DocxTemplateError
from docx_engine.jinja_guard import (
    ENGINE_ROW_PLACEHOLDER_RE,
    StrictAllowlistedJinjaEnvironment,
    validate_docx_render_parts_jinja_ast,
)
from docx_engine.validator import (
    compute_table_row_key,
    validate_and_normalize_docx_template,
    validate_mapping_against_schema,
)

# XML 1.0 illegal control characters (preserve \t=0x09, \n=0x0a, \r=0x0d before normalization).
_XML_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W_TR = f"{{{_W_NS}}}tr"
_W_T = f"{{{_W_NS}}}t"
_TOKEN_RE = re.compile(r"\{\{([a-z][a-z0-9_]{0,63})\}\}")

_SAFE_RENDER_LXML_PARSER = etree.XMLParser(
    resolve_entities=False,
    no_network=True,
    dtd_validation=False,
    load_dtd=False,
    huge_tree=False,
)

_MULTILINE_TARGETS: frozenset[str] = frozenset(
    {
        "discussion_summary",
        "attendees",
        "absentees",
        "agenda_items",
        "opinions",
        "proposals",
        "decisions",
        "action_items",
    }
)


@dataclass(frozen=True, slots=True)
class CanonicalMappingResolution:
    """Canonical placeholder resolution shared cleanly between preview and DOCX rendering."""

    action_row_key: str | None
    resolved_placeholders: dict[str, str]
    missing_placeholders: list[str]
    missing_source_fields: list[str]
    unmapped_placeholders: list[str]
    scalar_render_values: dict[str, str]
    scalar_target_by_placeholder: dict[str, str]
    action_row_placeholders: dict[str, str]
    action_items: list[dict[str, str | None]]
    action_item_rows: list[dict[str, str]]
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class RenderedDocxResult:
    """Validated rendered DOCX payload and integrity metadata."""

    docx_bytes: bytes
    content_hash: str
    size_bytes: int
    action_item_rows_rendered: int


def sanitize_plain_text(value: object) -> str:
    """Convert any text input to sanitized XML 1.0 plain text without fabricating facts."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _XML_ILLEGAL_CTRL_RE.sub("", text)
    return text.strip()


def _clean_str_list(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    items: list[str] = []
    for entry in raw:
        if isinstance(entry, str):
            cleaned = sanitize_plain_text(entry)
            if cleaned:
                items.append(cleaned)
    return items


def _extract_action_items(structured_content: dict[str, object]) -> list[dict[str, str | None]]:
    raw_items = structured_content.get("action_items")
    if not isinstance(raw_items, list):
        return []
    result: list[dict[str, str | None]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        task = sanitize_plain_text(item.get("task"))
        if not task:
            continue
        assignee_raw = sanitize_plain_text(item.get("assignee"))
        due_raw = sanitize_plain_text(item.get("due_date"))
        result.append(
            {
                "task": task,
                "assignee": assignee_raw or None,
                "due_date": due_raw or None,
            }
        )
    return result


def _build_scalar_values_and_presence(
    structured_content: dict[str, object],
    document_metadata: dict[str, object] | None = None,
) -> tuple[dict[str, str], frozenset[str], list[dict[str, str | None]]]:
    """Compute canonical plain-text target values alongside strictly non-empty source presence."""
    meta = document_metadata or {}

    meeting_title_raw = sanitize_plain_text(structured_content.get("meeting_title"))
    meeting_date_raw = sanitize_plain_text(structured_content.get("meeting_date"))
    meeting_time_raw = sanitize_plain_text(structured_content.get("meeting_time"))
    location_raw = sanitize_plain_text(structured_content.get("location"))
    organizer_raw = sanitize_plain_text(structured_content.get("organizer"))
    chairperson_raw = sanitize_plain_text(structured_content.get("chairperson"))
    discussion_summary_raw = sanitize_plain_text(structured_content.get("discussion_summary"))
    document_title_raw = sanitize_plain_text(meta.get("document_title"))
    version_number_raw = sanitize_plain_text(meta.get("version_number"))
    approved_at_raw = sanitize_plain_text(meta.get("approved_at"))

    meeting_title = meeting_title_raw or "-"
    meeting_date = meeting_date_raw or "-"
    meeting_time = meeting_time_raw or "-"
    location = location_raw or "-"
    organizer = organizer_raw or "-"
    chairperson = chairperson_raw or "-"
    discussion_summary = discussion_summary_raw or "-"
    document_title = document_title_raw or "-"
    version_number = version_number_raw or "-"
    approved_at = approved_at_raw or "-"

    attendees_list = _clean_str_list(structured_content.get("attendees"))
    absentees_list = _clean_str_list(structured_content.get("absentees"))
    agenda_list = _clean_str_list(structured_content.get("agenda_items"))

    opinions_lines: list[str] = []
    raw_opinions = structured_content.get("opinions")
    if isinstance(raw_opinions, list):
        for idx, item in enumerate(raw_opinions, start=1):
            if not isinstance(item, dict):
                continue
            stmt = sanitize_plain_text(item.get("statement"))
            if not stmt:
                continue
            spk = sanitize_plain_text(item.get("speaker"))
            opinions_lines.append(f"{idx}. {stmt}" + (f" ({spk})" if spk else ""))

    proposals_lines: list[str] = []
    raw_proposals = structured_content.get("proposals")
    if isinstance(raw_proposals, list):
        for idx, item in enumerate(raw_proposals, start=1):
            if not isinstance(item, dict):
                continue
            prop = sanitize_plain_text(item.get("proposal"))
            if not prop:
                continue
            proposer = sanitize_plain_text(item.get("proposer"))
            status_val = sanitize_plain_text(item.get("status"))
            status_label = "Ditunda" if status_val == "deferred" else "Diusulkan"
            suffix = f" [{status_label}]" + (f" — {proposer}" if proposer else "")
            proposals_lines.append(f"{idx}. {prop}{suffix}")

    decisions_lines: list[str] = []
    raw_decisions = structured_content.get("decisions")
    if isinstance(raw_decisions, list):
        for idx, item in enumerate(raw_decisions, start=1):
            if not isinstance(item, dict):
                continue
            dec = sanitize_plain_text(item.get("decision"))
            if dec:
                decisions_lines.append(f"{idx}. {dec}")

    action_items = _extract_action_items(structured_content)
    action_lines: list[str] = []
    for idx, act in enumerate(action_items, start=1):
        line = f"{idx}. {act['task']}"
        if act["assignee"]:
            line += f" — PIC: {act['assignee']}"
        if act["due_date"]:
            line += f" (Tenggat: {act['due_date']})"
        action_lines.append(line)

    scalars: dict[str, str] = {
        "meeting_title": meeting_title,
        "meeting_date": meeting_date,
        "meeting_time": meeting_time,
        "location": location,
        "organizer": organizer,
        "chairperson": chairperson,
        "discussion_summary": discussion_summary,
        "attendees": (
            "\n".join(f"{idx}. {name}" for idx, name in enumerate(attendees_list, start=1))
            if attendees_list
            else "-"
        ),
        "attendees_inline": ", ".join(attendees_list) if attendees_list else "-",
        "absentees": (
            "\n".join(f"- {name}" for name in absentees_list) if absentees_list else "-"
        ),
        "agenda_items": (
            "\n".join(f"{idx}. {item}" for idx, item in enumerate(agenda_list, start=1))
            if agenda_list
            else "-"
        ),
        "opinions": "\n".join(opinions_lines) if opinions_lines else "-",
        "proposals": "\n".join(proposals_lines) if proposals_lines else "-",
        "decisions": "\n".join(decisions_lines) if decisions_lines else "-",
        "action_items": "\n".join(action_lines) if action_lines else "-",
        "document_title": document_title,
        "version_number": version_number,
        "approved_at": approved_at,
    }

    present: set[str] = set()
    if meeting_title_raw:
        present.add("meeting_title")
    if meeting_date_raw:
        present.add("meeting_date")
    if meeting_time_raw:
        present.add("meeting_time")
    if location_raw:
        present.add("location")
    if organizer_raw:
        present.add("organizer")
    if chairperson_raw:
        present.add("chairperson")
    if discussion_summary_raw:
        present.add("discussion_summary")
    if attendees_list:
        present.add("attendees")
        present.add("attendees_inline")
    if absentees_list:
        present.add("absentees")
    if agenda_list:
        present.add("agenda_items")
    if opinions_lines:
        present.add("opinions")
    if proposals_lines:
        present.add("proposals")
    if decisions_lines:
        present.add("decisions")
    if action_lines:
        present.add("action_items")
    if document_title_raw:
        present.add("document_title")
    if version_number_raw:
        present.add("version_number")
    if approved_at_raw:
        present.add("approved_at")

    return scalars, frozenset(present), action_items


def build_scalar_and_block_values(
    structured_content: dict[str, object],
    document_metadata: dict[str, object] | None = None,
) -> tuple[dict[str, str], list[dict[str, str | None]]]:
    """Compute canonical plain-text target values from approved meeting_minutes content."""
    scalars, _, action_items = _build_scalar_values_and_presence(
        structured_content, document_metadata
    )
    return scalars, action_items


def _action_row_values(
    action_items: list[dict[str, str | None]],
) -> list[dict[str, str]]:
    """Build deterministic row dictionaries without ever inventing fake action items."""
    if not action_items:
        return [
            {
                "action_item_no": "-",
                "action_item_task": "-",
                "action_item_assignee": "-",
                "action_item_due_date": "-",
            }
        ]
    rows: list[dict[str, str]] = []
    for idx, act in enumerate(action_items, start=1):
        rows.append(
            {
                "action_item_no": str(idx),
                "action_item_task": act["task"] or "-",
                "action_item_assignee": act["assignee"] or "-",
                "action_item_due_date": act["due_date"] or "-",
            }
        )
    return rows


def resolve_meeting_minutes_mapping(
    *,
    placeholder_schema: dict[str, object],
    mapping: dict[str, str | None],
    structured_content: dict[str, object],
    document_metadata: dict[str, object] | None = None,
) -> CanonicalMappingResolution:
    """Validate mapping & canonically resolve scalars vs missing fields vs repeating rows."""
    raw_placeholders = placeholder_schema.get("placeholders")
    placeholders_list = raw_placeholders if isinstance(raw_placeholders, list) else []

    # Merge explicit mapping over validated schema (omitted placeholders stay unmapped).
    effective_mapping: dict[str, str | None] = {}
    for entry in placeholders_list:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            name = entry["name"]
            effective_mapping[name] = mapping.get(name)
    # Include extra mapping keys so validate_mapping_against_schema rejects invalid ones loudly.
    for key, target_val in mapping.items():
        if key not in effective_mapping:
            effective_mapping[key] = target_val

    action_row_key = validate_mapping_against_schema(placeholder_schema, effective_mapping)
    scalars, present_targets, action_items = _build_scalar_values_and_presence(
        structured_content, document_metadata
    )

    resolved_placeholders: dict[str, str] = {}
    missing_placeholders: list[str] = []
    missing_source_fields: list[str] = []
    unmapped_placeholders: list[str] = []
    scalar_render_values: dict[str, str] = {}
    scalar_target_by_placeholder: dict[str, str] = {}
    action_row_placeholders: dict[str, str] = {}

    for entry in placeholders_list:
        if not isinstance(entry, dict):
            continue
        ph_name = entry.get("name")
        if not isinstance(ph_name, str):
            continue
        target = effective_mapping.get(ph_name)
        if target is None:
            unmapped_placeholders.append(ph_name)
            scalar_render_values[ph_name] = ""
        elif target in ACTION_ITEM_ROW_TARGETS:
            action_row_placeholders[ph_name] = target
        elif target in SCALAR_AND_BLOCK_TARGETS:
            scalar_target_by_placeholder[ph_name] = target
            val = scalars.get(target, "")
            scalar_render_values[ph_name] = val
            if target in present_targets:
                resolved_placeholders[ph_name] = val
            else:
                missing_placeholders.append(ph_name)
                missing_source_fields.append(target)

    row_dicts = _action_row_values(action_items) if action_row_key else []
    action_item_rows: list[dict[str, str]] = []
    for row_vals in row_dicts:
        rendered_row: dict[str, str] = {}
        for ph_name, target in action_row_placeholders.items():
            rendered_row[ph_name] = row_vals.get(target, "-")
        action_item_rows.append(rendered_row)

    warnings: list[str] = []
    if unmapped_placeholders:
        warnings.append(
            "Beberapa placeholder belum dipetakan dan akan dirender kosong: "
            + ", ".join(unmapped_placeholders)
        )
    if missing_placeholders:
        warnings.append(
            "Beberapa bidang sumber pada pratinjau masih kosong atau belum tersedia: "
            + ", ".join(missing_placeholders)
        )
    if action_row_key and not action_items:
        warnings.append(
            "Belum ada tindak lanjut pada sumber; baris tabel hanya menampilkan tanda '-' "
            "tanpa menambah tugas fiktif."
        )

    return CanonicalMappingResolution(
        action_row_key=action_row_key,
        resolved_placeholders=resolved_placeholders,
        missing_placeholders=missing_placeholders,
        missing_source_fields=sorted(set(missing_source_fields)),
        unmapped_placeholders=unmapped_placeholders,
        scalar_render_values=scalar_render_values,
        scalar_target_by_placeholder=scalar_target_by_placeholder,
        action_row_placeholders=action_row_placeholders,
        action_items=action_items,
        action_item_rows=action_item_rows,
        warnings=warnings,
    )


def build_meeting_minutes_preview(
    *,
    placeholder_schema: dict[str, object],
    mapping: dict[str, str | None],
    structured_content: dict[str, object],
    document_metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    """Return structured JSON preview of placeholder resolution without PDF rendering."""
    resolution = resolve_meeting_minutes_mapping(
        placeholder_schema=placeholder_schema,
        mapping=mapping,
        structured_content=structured_content,
        document_metadata=document_metadata,
    )
    return {
        "has_action_item_repeating_row": resolution.action_row_key is not None,
        "action_item_row_key": resolution.action_row_key,
        "resolved_placeholders": resolution.resolved_placeholders,
        "unmapped_placeholders": resolution.unmapped_placeholders,
        "missing_placeholders": resolution.missing_placeholders,
        "missing_source_fields": resolution.missing_source_fields,
        "action_item_rows_preview": resolution.action_item_rows,
        "warnings": resolution.warnings,
    }


def _rewrite_action_row_tokens(
    row_elem: Any,
    *,
    row_index: int,
    row_placeholders: dict[str, str],
) -> None:
    """Rewrite validated repeating-row placeholders to per-row unique context keys."""
    for t_elem in row_elem.iter(_W_T):
        txt = t_elem.text
        if not txt or "{{" not in txt:
            continue

        def _replace(match: re.Match[str]) -> str:
            ph_name = match.group(1)
            if ph_name in row_placeholders:
                return f"{{{{__row_{row_index}_{ph_name}}}}}"
            return match.group(0)

        t_elem.text = _TOKEN_RE.sub(_replace, txt)


def _expand_repeating_action_row_xml(
    docx_bytes: bytes,
    *,
    action_row_key: str,
    row_placeholders: dict[str, str],
    row_dicts: list[dict[str, str]],
) -> tuple[bytes, dict[str, str]]:
    """Clone the unique repeating <w:tr> 1-to-1 with action items and bind safe row context."""
    import zipfile

    extra_context: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(docx_bytes), mode="r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}

    doc_root = etree.fromstring(entries["word/document.xml"], parser=_SAFE_RENDER_LXML_PARSER)
    target_tr: Any = None
    for tr_elem in doc_root.iter(_W_TR):
        if compute_table_row_key(tr_elem, "word/document.xml") == action_row_key:
            target_tr = tr_elem
            break

    if target_tr is None:
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Baris tabel tindak lanjut berulang tidak ditemukan di dalam word/document.xml.",
            {"table_row_key": action_row_key, "reason_code": "repeating_row_not_found"},
        )

    parent_tbl = target_tr.getparent()
    if parent_tbl is None:
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Struktur induk tabel baris berulang tidak valid.",
        )

    insert_pos = list(parent_tbl).index(target_tr)
    parent_tbl.remove(target_tr)

    for idx, row_data in enumerate(row_dicts):
        cloned = copy.deepcopy(target_tr)
        _rewrite_action_row_tokens(
            cloned,
            row_index=idx,
            row_placeholders=row_placeholders,
        )
        parent_tbl.insert(insert_pos + idx, cloned)
        for ph_name, target_key in row_placeholders.items():
            extra_context[f"__row_{idx}_{ph_name}"] = row_data.get(target_key, "-")

    entries["word/document.xml"] = etree.tostring(
        doc_root,
        xml_declaration=True,
        encoding="UTF-8",
        standalone="yes",
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, raw in entries.items():
            zout.writestr(name, raw)
    return out.getvalue(), extra_context


def _verify_rendered_docx_integrity(rendered_bytes: bytes) -> None:
    """Verify rendered DOCX opens with python-docx and all XML parts pass defusedxml parsing."""
    import zipfile

    try:
        DocxDocument(io.BytesIO(rendered_bytes))
    except Exception as exc:
        raise DocxTemplateError(
            "RENDER_FAILED",
            "Hasil render DOCX gagal diverifikasi oleh python-docx.",
        ) from exc

    with zipfile.ZipFile(io.BytesIO(rendered_bytes), mode="r") as zf:
        for name in zf.namelist():
            if name.lower().endswith(".xml") or name.lower().endswith(".rels"):
                try:
                    DefusedET.fromstring(zf.read(name))
                except Exception as exc:
                    raise DocxTemplateError(
                        "RENDER_FAILED",
                        f"XML hasil render DOCX tidak valid pada {name}.",
                        {"part": name},
                    ) from exc


def render_meeting_minutes_docx(
    *,
    template_bytes: bytes,
    mapping: dict[str, str | None],
    structured_content: dict[str, object],
    document_metadata: dict[str, object] | None = None,
    max_file_size_bytes: int = 10 * 1024 * 1024,
    max_archive_expansion_ratio: int = 10,
    max_zip_entries: int = 1000,
    cancel_check: Callable[[], None] | None = None,
) -> RenderedDocxResult:
    """Revalidate template & mapping, expand repeating action-item row, and render safely."""
    if cancel_check is not None:
        cancel_check()
    validated = validate_and_normalize_docx_template(
        template_bytes,
        validate_suggested_mapping=False,
        max_file_size_bytes=max_file_size_bytes,
        max_archive_expansion_ratio=max_archive_expansion_ratio,
        max_zip_entries=max_zip_entries,
    )
    if cancel_check is not None:
        cancel_check()
    schema = validated.placeholder_schema
    raw_placeholders = schema.get("placeholders")
    placeholders_list = raw_placeholders if isinstance(raw_placeholders, list) else []

    resolution = resolve_meeting_minutes_mapping(
        placeholder_schema=schema,
        mapping=mapping,
        structured_content=structured_content,
        document_metadata=document_metadata,
    )

    context: dict[str, object] = {}
    for ph_name, val in resolution.scalar_render_values.items():
        target = resolution.scalar_target_by_placeholder.get(ph_name)
        if target in _MULTILINE_TARGETS:
            context[ph_name] = docxtpl.Listing(val)
        else:
            context[ph_name] = val

    part_names_map: dict[str, set[str]] = {}
    for entry in placeholders_list:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        ph_name = entry["name"]
        raw_occs = entry.get("occurrences")
        if isinstance(raw_occs, list):
            for occ in raw_occs:
                if isinstance(occ, dict) and isinstance(occ.get("part"), str):
                    part_names_map.setdefault(occ["part"], set()).add(ph_name)

    working_bytes = validated.normalized_docx_bytes
    rows_rendered = 0
    extra_row_ctx: dict[str, str] = {}
    if resolution.action_row_key is not None:
        row_dicts = _action_row_values(resolution.action_items)
        rows_rendered = len(resolution.action_items)
        working_bytes, extra_row_ctx = _expand_repeating_action_row_xml(
            working_bytes,
            action_row_key=resolution.action_row_key,
            row_placeholders=resolution.action_row_placeholders,
            row_dicts=row_dicts,
        )
        for row_var_name in extra_row_ctx:
            if not ENGINE_ROW_PLACEHOLDER_RE.fullmatch(row_var_name):
                raise DocxTemplateError(
                    "RENDER_FAILED",
                    "Kunci baris tindak lanjut hasil ekspansi internal tidak valid.",
                )
        context.update(extra_row_ctx)

    body_user_names = part_names_map.get("word/document.xml", set()) - set(
        resolution.action_row_placeholders.keys()
    )
    render_allowed_by_part: dict[str, frozenset[str]] = {
        part_name: frozenset(names)
        for part_name, names in part_names_map.items()
        if part_name != "word/document.xml"
    }
    render_allowed_by_part["word/document.xml"] = frozenset(
        body_user_names | set(extra_row_ctx.keys())
    )

    # Re-enforce strict Jinja lexer + AST allowlist at the render boundary before evaluation.
    if cancel_check is not None:
        cancel_check()
    validate_docx_render_parts_jinja_ast(
        working_bytes,
        allowed_names_by_part=render_allowed_by_part,
    )

    if cancel_check is not None:
        cancel_check()
    all_render_allowed = (
        frozenset().union(*render_allowed_by_part.values())
        if render_allowed_by_part
        else frozenset()
    )
    jinja_env = StrictAllowlistedJinjaEnvironment(
        allowed_names=all_render_allowed,
        autoescape=True,
        undefined=StrictUndefined,
    )
    tpl = docxtpl.DocxTemplate(io.BytesIO(working_bytes))
    tpl.render(context, jinja_env=jinja_env, autoescape=True)

    if cancel_check is not None:
        cancel_check()
    out_buf = io.BytesIO()
    tpl.save(out_buf)
    rendered_bytes = out_buf.getvalue()
    _verify_rendered_docx_integrity(rendered_bytes)
    if cancel_check is not None:
        cancel_check()

    return RenderedDocxResult(
        docx_bytes=rendered_bytes,
        content_hash=hashlib.sha256(rendered_bytes).hexdigest(),
        size_bytes=len(rendered_bytes),
        action_item_rows_rendered=rows_rendered,
    )
