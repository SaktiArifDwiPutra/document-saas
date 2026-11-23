"""DOCX archive security, WordprocessingML split-run normalization, and mapping validation."""

import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree as StdET

from defusedxml import ElementTree as DefusedET  # type: ignore[import-untyped]
from docx import Document as DocxDocument
from lxml import etree  # type: ignore[import-untyped]

from docx_engine.catalog import (
    ACTION_ITEM_ROW_TARGETS,
    ALL_MEETING_MINUTES_TARGETS,
    SCALAR_AND_BLOCK_TARGETS,
)
from docx_engine.errors import DocxTemplateError
from docx_engine.jinja_guard import (
    contains_disallowed_jinja_marker,
    validate_docx_render_parts_jinja_ast,
)

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_XML_NS = "http://www.w3.org/XML/1998/namespace"
_XML_SPACE = f"{{{_XML_NS}}}space"

_W_P = f"{{{_W_NS}}}p"
_W_R = f"{{{_W_NS}}}r"
_W_T = f"{{{_W_NS}}}t"
_W_RPR = f"{{{_W_NS}}}rPr"
_W_PPR = f"{{{_W_NS}}}pPr"
_W_TBL = f"{{{_W_NS}}}tbl"
_W_TR = f"{{{_W_NS}}}tr"
_W_TC = f"{{{_W_NS}}}tc"
_W_BODY = f"{{{_W_NS}}}body"
_W_HYPERLINK = f"{{{_W_NS}}}hyperlink"
_W_INSTR_TEXT = f"{{{_W_NS}}}instrText"
_W_DEL_TEXT = f"{{{_W_NS}}}delText"

_PASSTHROUGH_P_METADATA_TAGS: frozenset[str] = frozenset(
    {
        _W_PPR,
        f"{{{_W_NS}}}proofErr",
        f"{{{_W_NS}}}bookmarkStart",
        f"{{{_W_NS}}}bookmarkEnd",
        f"{{{_W_NS}}}permStart",
        f"{{{_W_NS}}}permEnd",
    }
)

_DISALLOWED_DIR_PARTS: frozenset[str] = frozenset({"activex", "embeddings", "macros"})
_DISALLOWED_STEM_PREFIXES: tuple[str, ...] = ("vbaproject", "vbadata", "oleobject", "activex")
_DISALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".bin",
        ".ole",
        ".exe",
        ".dll",
        ".vbs",
        ".js",
        ".ps1",
        ".bat",
        ".cmd",
        ".scr",
        ".com",
        ".jar",
        ".hta",
        ".wsf",
        ".docm",
        ".dotm",
        ".xlsm",
    }
)
_PRINTER_SETTINGS_PATH_RE = re.compile(r"^word/printersettings/printersettings\d*\.bin$")
_PRINTER_SETTINGS_MAX_BYTES = 262_144
_DISALLOWED_PRINTER_MAGIC: tuple[bytes, ...] = (
    b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    b"MZ",
    b"PK\x03\x04",
    b"#!",
)
_DISALLOWED_CONTENT_TYPE_SUBSTRINGS: tuple[bytes, ...] = (
    b"macroenabled",
    b"oleobject",
    b"activex",
)
_HYPERLINK_REL_TYPE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
)
_XML_DOCTYPE_OR_ENTITY_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_SMALL_DOCX_UNCOMPRESSED_FLOOR_BYTES = 2 * 1024 * 1024

_HEADER_OR_FOOTER_PART_RE = re.compile(r"^word/(?:header|footer)\d*\.xml$", re.IGNORECASE)
PLACEHOLDER_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_TOKEN_SPAN_RE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
_MAX_UNIQUE_PLACEHOLDERS = 200

_SAFE_LXML_PARSER = etree.XMLParser(
    resolve_entities=False,
    no_network=True,
    dtd_validation=False,
    load_dtd=False,
    huge_tree=False,
)


@dataclass(slots=True)
class _RunSegment:
    run_elem: Any
    t_elem: Any
    text: str


@dataclass(frozen=True, slots=True)
class ValidatedTemplateResult:
    """Result of DOCX security inspection, split-run normalization, and placeholder extraction."""

    normalized_docx_bytes: bytes
    content_hash_original: str
    content_hash_normalized: str
    placeholder_schema: dict[str, object]
    suggested_mapping: dict[str, str | None]
    normalized_split_runs: int
    warnings: list[str]


def _parse_defused_xml(raw_xml: bytes, entry_name: str) -> StdET.Element:
    if _XML_DOCTYPE_OR_ENTITY_RE.search(raw_xml):
        raise DocxTemplateError(
            "UPLOAD_REJECTED",
            f"Konten DTD atau entitas eksternal ditolak pada {entry_name}.",
            {"entry": entry_name},
        )
    try:
        elem: StdET.Element = DefusedET.fromstring(raw_xml)
        return elem
    except Exception as exc:
        raise DocxTemplateError(
            "UPLOAD_REJECTED",
            f"Struktur XML templat DOCX tidak valid pada {entry_name}.",
            {"entry": entry_name},
        ) from exc


def _is_safe_external_rel(elem: StdET.Element) -> bool:
    if elem.attrib.get("Type", "").strip() != _HYPERLINK_REL_TYPE:
        return False
    target = elem.attrib.get("Target", "").strip()
    if not target or len(target) > 2048 or any(ord(ch) <= 32 for ch in target):
        return False
    if target.startswith("//") or target.startswith("\\\\"):
        return False
    parsed = urlsplit(target)
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        return bool(parsed.netloc and parsed.hostname)
    if scheme == "mailto":
        local_part, _, domain_part = parsed.path.partition("@")
        return not parsed.netloc and bool(local_part and domain_part and "." in domain_part)
    return False


def _read_and_validate_archive(
    data: bytes,
    *,
    max_file_size_bytes: int,
    max_archive_expansion_ratio: int,
    max_zip_entries: int,
) -> dict[str, bytes]:
    if len(data) == 0 or len(data) > max_file_size_bytes:
        raise DocxTemplateError(
            "UPLOAD_REJECTED",
            "Ukuran file templat DOCX tidak valid atau melebihi batas maksimum.",
        )
    if not data.startswith(b"PK\x03\x04"):
        raise DocxTemplateError(
            "UPLOAD_REJECTED",
            "Magic bytes file templat DOCX tidak valid.",
        )

    max_uncompressed_bytes = max_file_size_bytes * max_archive_expansion_ratio
    small_floor = min(_SMALL_DOCX_UNCOMPRESSED_FLOOR_BYTES, max_file_size_bytes)
    max_ratio_bytes = max(len(data), 1) * max_archive_expansion_ratio
    effective_cap = min(max_uncompressed_bytes, max(max_ratio_bytes, small_floor))

    entries_data: dict[str, bytes] = {}
    printer_entries: list[str] = []
    seen_names: set[str] = set()
    total_uncompressed = 0

    try:
        with zipfile.ZipFile(io.BytesIO(data), mode="r") as zf:
            infos = zf.infolist()
            if len(infos) == 0 or len(infos) > max_zip_entries:
                raise DocxTemplateError(
                    "UPLOAD_REJECTED",
                    "Jumlah entri arsip DOCX melebihi batas aman.",
                )
            for info in infos:
                norm_entry = info.filename.replace("\\", "/")
                if (
                    norm_entry.startswith("/")
                    or ".." in PurePosixPath(norm_entry).parts
                    or ((info.external_attr >> 16) & 0o170000) == 0o120000
                ):
                    raise DocxTemplateError(
                        "UPLOAD_REJECTED",
                        "Entri path berbahaya terdeteksi di dalam templat DOCX.",
                    )
                if norm_entry in seen_names:
                    raise DocxTemplateError(
                        "UPLOAD_REJECTED",
                        "Entri duplikat terdeteksi di dalam arsip templat DOCX.",
                    )
                seen_names.add(norm_entry)

                lowered = norm_entry.lower()
                p = PurePosixPath(lowered)
                if (
                    any(part in _DISALLOWED_DIR_PARTS for part in p.parts[:-1])
                    or p.name.startswith(_DISALLOWED_STEM_PREFIXES)
                ):
                    raise DocxTemplateError(
                        "UPLOAD_REJECTED",
                        "Konten makro, ActiveX, atau objek tersemat tidak diizinkan.",
                    )
                if p.suffix in _DISALLOWED_EXTENSIONS:
                    if _PRINTER_SETTINGS_PATH_RE.match(lowered):
                        printer_entries.append(norm_entry)
                    else:
                        raise DocxTemplateError(
                            "UPLOAD_REJECTED",
                            "Konten makro atau biner berbahaya di dalam DOCX ditolak.",
                        )

                with zf.open(info, mode="r") as member:
                    remaining = effective_cap - total_uncompressed + 1
                    chunk = member.read(remaining)
                    total_uncompressed += len(chunk)
                    if total_uncompressed > effective_cap:
                        raise DocxTemplateError(
                            "UPLOAD_REJECTED",
                            "Rasio ekspansi arsip templat DOCX melebihi batas aman.",
                        )
                    entries_data[norm_entry] = chunk
    except DocxTemplateError:
        raise
    except (zipfile.BadZipFile, RuntimeError, ValueError, OSError) as exc:
        raise DocxTemplateError(
            "UPLOAD_REJECTED",
            "File templat DOCX rusak atau bukan arsip OOXML yang valid.",
        ) from exc

    if "[Content_Types].xml" not in entries_data or "word/document.xml" not in entries_data:
        raise DocxTemplateError(
            "UPLOAD_REJECTED",
            "File DOCX tidak memiliki struktur [Content_Types].xml atau word/document.xml.",
        )

    ct_lower = entries_data["[Content_Types].xml"].lower()
    if any(marker in ct_lower for marker in _DISALLOWED_CONTENT_TYPE_SUBSTRINGS):
        raise DocxTemplateError(
            "UPLOAD_REJECTED",
            "Templat dengan tipe konten makro atau ActiveX ditolak.",
        )

    ct_root = _parse_defused_xml(entries_data["[Content_Types].xml"], "[Content_Types].xml")
    has_printer_ct = any(
        elem.attrib.get("ContentType", "").strip().lower()
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.printersettings"
        for elem in ct_root.iter()
    )
    for ps_entry in printer_entries:
        chunk = entries_data[ps_entry]
        if (
            not _PRINTER_SETTINGS_PATH_RE.match(ps_entry.lower())
            or not has_printer_ct
            or len(chunk) == 0
            or len(chunk) > _PRINTER_SETTINGS_MAX_BYTES
            or any(chunk.startswith(sig) for sig in _DISALLOWED_PRINTER_MAGIC)
            or b"vbaproject" in chunk.lower()
            or b"<script" in chunk.lower()
        ):
            raise DocxTemplateError(
                "UPLOAD_REJECTED",
                "Pengaturan printer biner di dalam templat DOCX tidak valid atau berbahaya.",
                {"entry": ps_entry},
            )

    for entry_name, raw in entries_data.items():
        lowered = entry_name.lower()
        if entry_name == "[Content_Types].xml":
            continue
        if lowered.endswith(".xml") or lowered.endswith(".rels"):
            root = _parse_defused_xml(raw, entry_name)
            if lowered.endswith(".rels"):
                for elem in root.iter():
                    if (
                        elem.attrib.get("TargetMode", "").strip().lower() == "external"
                        and not _is_safe_external_rel(elem)
                    ):
                        raise DocxTemplateError(
                            "UPLOAD_REJECTED",
                            "Referensi eksternal tidak diizinkan dalam relasi DOCX.",
                            {"entry": entry_name},
                        )

    try:
        DocxDocument(io.BytesIO(data))
    except Exception as exc:
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Dokumen DOCX tidak dapat dibuka oleh mesin dokumen Word.",
        ) from exc

    return entries_data


def _assert_no_disallowed_jinja_or_unbalanced_braces(
    text: str,
    *,
    part_name: str,
    unbalanced_message: str,
    unbalanced_code: str,
) -> None:
    if (
        "{%" in text
        or "%}" in text
        or "{#" in text
        or "#}" in text
        or "{_{" in text
        or "}_}" in text
        or "{_%" in text
        or "%_}" in text
    ):
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Sintaks ekspresi atau blok logika template ({% %} / {# #}) tidak diizinkan.",
            {"part": part_name, "reason_code": "disallowed_jinja_syntax"},
        )

    i = 0
    n = len(text)
    in_brace = False
    while i < n:
        if text[i : i + 2] == "{{":
            if text[i : i + 3] == "{{{" or in_brace:
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    unbalanced_message,
                    {"part": part_name, "reason_code": unbalanced_code},
                )
            in_brace = True
            i += 2
            continue
        if text[i : i + 2] == "}}":
            if text[i : i + 3] == "}}}" or not in_brace:
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    unbalanced_message,
                    {"part": part_name, "reason_code": unbalanced_code},
                )
            in_brace = False
            i += 2
            continue
        ch = text[i]
        if ch in "{}" and not in_brace:
            # Permit isolated single curly braces in literal prose; reject unbalanced delimiters.
            pass
        if ch in "{}" and in_brace:
            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                unbalanced_message,
                {"part": part_name, "reason_code": unbalanced_code},
            )
        i += 1
    if in_brace:
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            unbalanced_message,
            {"part": part_name, "reason_code": unbalanced_code},
        )


def _assert_no_disallowed_xml_metadata_or_comments(
    root: Any,
    *,
    part_name: str,
    check_non_wt_text: bool,
) -> None:
    """Reject template/Jinja delimiters hidden inside XML comments, PIs, attributes, or nodes."""
    for node in root.iter():
        if node.tag is etree.Comment:
            if contains_disallowed_jinja_marker(str(node.text or "")):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    "Komentar XML tidak boleh mengandung sintaks placeholder atau Jinja.",
                    {"part": part_name, "reason_code": "disallowed_xml_comment_syntax"},
                )
            continue

        if node.tag is etree.ProcessingInstruction:
            pi_payload = f"{node.target or ''}{node.text or ''}"
            if contains_disallowed_jinja_marker(pi_payload):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    "Instruksi pemrosesan XML tidak boleh mengandung sintaks template.",
                    {"part": part_name, "reason_code": "disallowed_xml_pi_syntax"},
                )
            continue

        if not isinstance(node.tag, str):
            continue

        for attr_name, attr_val in node.attrib.items():
            if contains_disallowed_jinja_marker(str(attr_val)):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    "Atribut XML tidak boleh mengandung sintaks placeholder atau Jinja.",
                    {
                        "part": part_name,
                        "attribute": str(attr_name),
                        "reason_code": "disallowed_xml_attribute_syntax",
                    },
                )

        if check_non_wt_text:
            if contains_disallowed_jinja_marker(str(node.tail or "")):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    "Node teks XML di luar elemen <w:t> tidak boleh mengandung sintaks template.",
                    {"part": part_name, "reason_code": "disallowed_non_text_node_syntax"},
                )
            if node.tag != _W_T and contains_disallowed_jinja_marker(str(node.text or "")):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    "Elemen XML non-teks tidak boleh mengandung sintaks placeholder atau Jinja.",
                    {"part": part_name, "reason_code": "disallowed_non_text_node_syntax"},
                )

    if check_non_wt_text:
        concat_instr = "".join(str(n.text or "") for n in root.iter(_W_INSTR_TEXT))
        if contains_disallowed_jinja_marker(concat_instr):
            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                "Sintaks placeholder tidak diizinkan di dalam field code Word.",
                {"part": part_name, "reason_code": "disallowed_field_code_syntax"},
            )
        concat_del = "".join(str(n.text or "") for n in root.iter(_W_DEL_TEXT))
        if contains_disallowed_jinja_marker(concat_del):
            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                "Sintaks placeholder di dalam teks terlacak/dihapus Word tidak diizinkan.",
                {"part": part_name, "reason_code": "disallowed_deleted_text_syntax"},
            )


def _collect_non_paragraph_container_text(node: Any, out: list[str]) -> None:
    if node.tag == f"{{{_W_NS}}}txbxContent":
        if node.tail:
            out.append(str(node.tail))
        return
    if node.text:
        out.append(str(node.text))
    for child in node:
        _collect_non_paragraph_container_text(child, out)
    if node.tail:
        out.append(str(node.tail))


def compute_table_row_key(elem: Any, part_name: str) -> str | None:
    """Compute a deterministic table row path key inside word/document.xml, or None."""
    if part_name != "word/document.xml":
        return None
    ancestors: list[Any] = []
    cur = elem
    while cur is not None:
        ancestors.append(cur)
        cur = cur.getparent()
    ancestors.reverse()

    tr_elems = [a for a in ancestors if a.tag == _W_TR]
    if not tr_elems:
        return None

    coords: list[str] = []
    for idx, tr in enumerate(tr_elems):
        tbl = tr.getparent()
        if tbl is None or tbl.tag != _W_TBL:
            return None
        tbl_container = tbl.getparent()
        if tbl_container is None:
            return None
        sibling_tbls = [c for c in tbl_container if c.tag == _W_TBL]
        tbl_idx = sibling_tbls.index(tbl)
        sibling_trs = [c for c in tbl if c.tag == _W_TR]
        tr_idx = sibling_trs.index(tr)

        if idx == 0:
            coords.append(f"tbl[{tbl_idx}]:tr[{tr_idx}]")
            continue

        prev_tr = tr_elems[idx - 1]
        walk = tbl
        while walk is not None and walk.getparent() is not prev_tr:
            walk = walk.getparent()
        if walk is not None and walk.tag == _W_TC:
            sibling_tcs = [c for c in prev_tr if c.tag == _W_TC]
            tc_idx = sibling_tcs.index(walk)
            coords.append(f"tc[{tc_idx}]:tbl[{tbl_idx}]:tr[{tr_idx}]")
        else:
            coords.append(f"tbl[{tbl_idx}]:tr[{tr_idx}]")
    return f"{part_name}:" + ":".join(coords)


def _normalize_run_sequence_chunks(
    run_elems: list[Any],
    *,
    part_name: str,
) -> tuple[list[tuple[str, str | None]], int]:
    """Build barrier-free chunks across contiguous <w:r> elements and merge split placeholders."""
    chunks: list[list[_RunSegment]] = []
    current_chunk: list[_RunSegment] = []

    for run in run_elems:
        for child in list(run):
            if child.tag == _W_RPR:
                continue
            if child.tag == _W_T:
                current_chunk.append(
                    _RunSegment(run_elem=run, t_elem=child, text=child.text or "")
                )
            else:
                if current_chunk:
                    chunks.append(current_chunk)
                    current_chunk = []
    if current_chunk:
        chunks.append(current_chunk)

    found_tokens: list[tuple[str, str | None]] = []
    split_count = 0

    for chunk in chunks:
        if not chunk:
            continue
        ranges: list[tuple[int, int, _RunSegment]] = []
        cursor = 0
        for seg in chunk:
            seg_len = len(seg.text)
            ranges.append((cursor, cursor + seg_len, seg))
            cursor += seg_len

        full_text = "".join(seg.text for seg in chunk)
        _assert_no_disallowed_jinja_or_unbalanced_braces(
            full_text,
            part_name=part_name,
            unbalanced_message=(
                "Placeholder terpotong oleh elemen non-teks (tab/break/gambar/hyperlink) "
                "atau memiliki tanda kurung kurawal yang tidak lengkap."
            ),
            unbalanced_code="placeholder_crosses_non_text_boundary",
        )

        matches = list(_TOKEN_SPAN_RE.finditer(full_text))
        if not matches:
            continue

        # Track whether any run element in this chunk becomes empty so we can prune safely.
        modified_segments: set[int] = set()
        chunk_tokens: list[tuple[str, str | None]] = []
        for match in reversed(matches):
            raw_token = match.group(0)
            inner = match.group(1).strip()
            if not PLACEHOLDER_NAME_RE.fullmatch(inner):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    f"Sintaks placeholder '{raw_token}' tidak valid. "
                    "Hanya nama placeholder huruf kecil/angka/underscore "
                    "({{nama_bidang}}) yang diizinkan.",
                    {
                        "part": part_name,
                        "placeholder": raw_token,
                        "reason_code": "invalid_placeholder_syntax",
                    },
                )

            m_start, m_end = match.span()
            intersecting = [
                (idx, r_start, r_end, seg)
                for idx, (r_start, r_end, seg) in enumerate(ranges)
                if r_end > m_start and r_start < m_end
            ]
            if not intersecting:
                continue

            canonical_token = f"{{{{{inner}}}}}"
            unique_runs = {item[3].run_elem for item in intersecting}
            is_split_or_unnormalized = len(intersecting) > 1 or raw_token != canonical_token
            if len(unique_runs) > 1 or len(intersecting) > 1:
                split_count += 1

            if is_split_or_unnormalized:
                first_idx, first_start, _, first_seg = intersecting[0]
                last_idx, last_start, _, last_seg = intersecting[-1]

                prefix = first_seg.text[: m_start - first_start]
                suffix = last_seg.text[m_end - last_start :]

                if first_idx == last_idx:
                    new_first = prefix + canonical_token + suffix
                    first_seg.text = new_first
                    first_seg.t_elem.text = new_first
                    modified_segments.add(first_idx)
                else:
                    new_first = prefix + canonical_token
                    first_seg.text = new_first
                    first_seg.t_elem.text = new_first
                    modified_segments.add(first_idx)

                    for mid_idx in range(first_idx + 1, last_idx):
                        mid_seg = ranges[mid_idx][2]
                        mid_seg.text = ""
                        mid_seg.t_elem.text = ""
                        modified_segments.add(mid_idx)

                    last_seg.text = suffix
                    last_seg.t_elem.text = suffix
                    modified_segments.add(last_idx)

            row_key = compute_table_row_key(intersecting[0][3].run_elem, part_name)
            chunk_tokens.append((inner, row_key))

        found_tokens.extend(reversed(chunk_tokens))

        # Preserve xml:space="preserve" when needed and prune strictly empty consumed runs/t_elems.
        for seg_idx in modified_segments:
            seg = chunk[seg_idx]
            txt = seg.text
            t_elem = seg.t_elem
            run_elem = seg.run_elem
            if txt == "":
                parent_run = t_elem.getparent()
                if parent_run is not None:
                    parent_run.remove(t_elem)
                # Remove run ONLY if it now contains zero non-rPr children
                # (preserving drawings/tabs/etc.)
                non_rpr_children = [c for c in run_elem if c.tag != _W_RPR]
                if not non_rpr_children:
                    run_parent = run_elem.getparent()
                    if run_parent is not None:
                        run_parent.remove(run_elem)
            elif txt.startswith(" ") or txt.endswith(" "):
                t_elem.set(_XML_SPACE, "preserve")

    return found_tokens, split_count


def _process_paragraph(
    p_elem: Any,
    *,
    part_name: str,
) -> tuple[list[tuple[str, str | None]], int]:
    # Inspect <w:instrText> inside this paragraph (individually and concatenated) so split
    # Jinja syntax cannot hide across multiple field-code runs.
    instr_texts: list[str] = []
    for instr in p_elem.iter(_W_INSTR_TEXT):
        instr_txt = instr.text or ""
        if contains_disallowed_jinja_marker(instr_txt):
            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                "Sintaks placeholder tidak diizinkan di dalam field code Word.",
                {"part": part_name, "reason_code": "disallowed_field_code_syntax"},
            )
        instr_texts.append(instr_txt)
    if contains_disallowed_jinja_marker("".join(instr_texts)):
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Sintaks placeholder terpecah di dalam field code Word tidak diizinkan.",
            {"part": part_name, "reason_code": "disallowed_field_code_syntax"},
        )

    # Inspect <w:delText> inside this paragraph (individually and concatenated) so split
    # Jinja syntax cannot hide across tracked deletions.
    del_texts: list[str] = []
    for del_node in p_elem.iter(_W_DEL_TEXT):
        del_txt = del_node.text or ""
        if contains_disallowed_jinja_marker(del_txt):
            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                "Sintaks placeholder di dalam teks terhapus Word tidak diizinkan.",
                {"part": part_name, "reason_code": "disallowed_deleted_text_syntax"},
            )
        del_texts.append(del_txt)
    if contains_disallowed_jinja_marker("".join(del_texts)):
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Sintaks placeholder terpecah di dalam teks terhapus Word tidak diizinkan.",
            {"part": part_name, "reason_code": "disallowed_deleted_text_syntax"},
        )

    # Check whole-paragraph concatenated <w:t> text first so cross-hyperlink or tag smuggling fails.
    paragraph_full_text = "".join((t.text or "") for t in p_elem.iter(_W_T))
    _assert_no_disallowed_jinja_or_unbalanced_braces(
        paragraph_full_text,
        part_name=part_name,
        unbalanced_message=(
            "Placeholder tidak lengkap, bersarang, atau melintasi batas paragraf."
        ),
        unbalanced_code="unbalanced_or_cross_paragraph_placeholder",
    )

    tokens: list[tuple[str, str | None]] = []
    split_total = 0

    # Group contiguous direct <w:r> children of <w:p> (ignoring zero-width Word metadata) and
    # normalize <w:hyperlink> inner runs separately without merging across hyperlinks.
    contiguous_runs: list[Any] = []
    for child in list(p_elem):
        if child.tag == _W_R:
            contiguous_runs.append(child)
        elif child.tag in _PASSTHROUGH_P_METADATA_TAGS:
            continue
        else:
            if contiguous_runs:
                found, cnt = _normalize_run_sequence_chunks(contiguous_runs, part_name=part_name)
                tokens.extend(found)
                split_total += cnt
                contiguous_runs = []
            if child.tag == _W_HYPERLINK:
                hyperlink_runs = [hc for hc in list(child) if hc.tag == _W_R]
                if hyperlink_runs:
                    found, cnt = _normalize_run_sequence_chunks(
                        hyperlink_runs, part_name=part_name
                    )
                    tokens.extend(found)
                    split_total += cnt
            else:
                # Inspect unsupported structured containers (<w:ins>, <w:del>, <w:fldSimple>, etc.)
                # in exact document order while leaving nested textbox <w:p> paragraphs to _W_P.
                container_parts: list[str] = []
                _collect_non_paragraph_container_text(child, container_parts)
                if any(contains_disallowed_jinja_marker(part) for part in container_parts) or (
                    contains_disallowed_jinja_marker("".join(container_parts))
                ):
                    raise DocxTemplateError(
                        "TEMPLATE_INVALID",
                        "Placeholder di dalam elemen terlacak atau field terstruktur Word "
                        "tidak diizinkan.",
                        {
                            "part": part_name,
                            "reason_code": "disallowed_structured_container_placeholder",
                        },
                    )

    if contiguous_runs:
        found, cnt = _normalize_run_sequence_chunks(contiguous_runs, part_name=part_name)
        tokens.extend(found)
        split_total += cnt

    return tokens, split_total


def _part_location(part_name: str, row_key: str | None) -> str:
    if part_name.startswith("word/header"):
        return "header"
    if part_name.startswith("word/footer"):
        return "footer"
    if row_key is not None:
        return "table"
    return "body"


def _default_suggested_mapping(
    placeholders: list[dict[str, object]],
) -> tuple[dict[str, str | None], bool]:
    mapping: dict[str, str | None] = {}
    names_by_row: dict[str, set[str]] = {}
    for entry in placeholders:
        name = str(entry["name"])
        mapping[name] = name if name in ALL_MEETING_MINUTES_TARGETS else None
        raw_occs = entry.get("occurrences")
        if isinstance(raw_occs, list):
            for occ in raw_occs:
                if (
                    isinstance(occ, dict)
                    and occ.get("part") == "word/document.xml"
                    and isinstance(occ.get("table_row_key"), str)
                    and occ["table_row_key"]
                ):
                    names_by_row.setdefault(str(occ["table_row_key"]), set()).add(name)

    incomplete_custom_action_row_detected = False
    for names_in_row in names_by_row.values():
        suggested_in_row = {mapping[n] for n in names_in_row if mapping[n] is not None}
        has_action_hint = any(t in ACTION_ITEM_ROW_TARGETS for t in suggested_in_row)
        has_task = "action_item_task" in suggested_in_row
        has_unmapped_custom = any(mapping[n] is None for n in names_in_row)
        # Do not auto-reject an otherwise valid custom action-item row during upload/validation
        # simply because its task placeholder uses a custom name not yet mapped to action_item_task.
        if has_action_hint and not has_task and has_unmapped_custom:
            incomplete_custom_action_row_detected = True
            for n in names_in_row:
                if mapping[n] in ACTION_ITEM_ROW_TARGETS:
                    mapping[n] = None

    return mapping, incomplete_custom_action_row_detected


def _rewrite_zip_bytes(
    original_entries: dict[str, bytes],
    updated_parts: dict[str, bytes],
) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, raw in original_entries.items():
            zf.writestr(name, updated_parts.get(name, raw))
    return out.getvalue()


def _iter_template_xml_parts(entries_data: dict[str, bytes]) -> list[str]:
    parts = [
        name
        for name in entries_data
        if name == "word/document.xml" or _HEADER_OR_FOOTER_PART_RE.match(name)
    ]
    parts.sort()
    return parts


def validate_and_normalize_docx_template(
    data: bytes,
    *,
    mapping: dict[str, str | None] | None = None,
    validate_suggested_mapping: bool = True,
    max_file_size_bytes: int = 10 * 1024 * 1024,
    max_archive_expansion_ratio: int = 10,
    max_zip_entries: int = 1000,
) -> ValidatedTemplateResult:
    """Validate OOXML safety, normalize split-run placeholders, and extract placeholder schema."""
    import hashlib

    orig_hash = hashlib.sha256(data).hexdigest()
    entries_data = _read_and_validate_archive(
        data,
        max_file_size_bytes=max_file_size_bytes,
        max_archive_expansion_ratio=max_archive_expansion_ratio,
        max_zip_entries=max_zip_entries,
    )

    xml_parts = _iter_template_xml_parts(entries_data)
    xml_parts_set = set(xml_parts)
    for entry_name, raw_bytes in entries_data.items():
        if entry_name.lower().endswith(".xml") and entry_name not in xml_parts_set:
            other_root = etree.fromstring(raw_bytes, parser=_SAFE_LXML_PARSER)
            _assert_no_disallowed_xml_metadata_or_comments(
                other_root,
                part_name=entry_name,
                check_non_wt_text=False,
            )
            combined_other_text = "".join(other_root.itertext())
            if contains_disallowed_jinja_marker(combined_other_text):
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    f"Sintaks placeholder atau Jinja pada bagian '{entry_name}' tidak diizinkan.",
                    {"part": entry_name, "reason_code": "disallowed_template_part_syntax"},
                )

    updated_parts: dict[str, bytes] = {}
    placeholder_occurrences: dict[str, list[dict[str, object]]] = {}
    allowed_names_by_part: dict[str, set[str]] = {}
    total_split_runs = 0

    for part_name in xml_parts:
        raw_xml = entries_data[part_name]
        root = etree.fromstring(raw_xml, parser=_SAFE_LXML_PARSER)
        _assert_no_disallowed_xml_metadata_or_comments(
            root,
            part_name=part_name,
            check_non_wt_text=True,
        )
        part_tokens: list[tuple[str, str | None]] = []

        # Process every <w:p> in document/header/footer (top-level body, tables, nested tables,
        # textboxes, etc.)
        for p_elem in root.iter(_W_P):
            tokens, split_cnt = _process_paragraph(p_elem, part_name=part_name)
            part_tokens.extend(tokens)
            total_split_runs += split_cnt

        part_allowed_names = allowed_names_by_part.setdefault(part_name, set())
        for name, row_key in part_tokens:
            part_allowed_names.add(name)
            occ: dict[str, object] = {
                "part": part_name,
                "location": _part_location(part_name, row_key),
                "table_row_key": row_key,
            }
            placeholder_occurrences.setdefault(name, []).append(occ)
            if len(placeholder_occurrences) > _MAX_UNIQUE_PLACEHOLDERS:
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    "Jumlah placeholder unik melebihi batas maksimum "
                    f"({_MAX_UNIQUE_PLACEHOLDERS}).",
                    {"reason_code": "too_many_placeholders"},
                )

        updated_parts[part_name] = etree.tostring(
            root,
            xml_declaration=True,
            encoding="UTF-8",
            standalone="yes",
        )

    normalized_bytes = _rewrite_zip_bytes(entries_data, updated_parts)
    try:
        DocxDocument(io.BytesIO(normalized_bytes))
    except Exception as exc:
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Hasil normalisasi templat DOCX tidak dapat dibuka dengan python-docx.",
        ) from exc

    validate_docx_render_parts_jinja_ast(
        normalized_bytes,
        allowed_names_by_part={k: frozenset(v) for k, v in allowed_names_by_part.items()},
    )

    placeholders_meta: list[dict[str, object]] = []
    for name, occs in placeholder_occurrences.items():
        locations = sorted({str(o["location"]) for o in occs})
        row_keys = sorted({str(o["table_row_key"]) for o in occs if o["table_row_key"] is not None})
        suggested_target = name if name in ALL_MEETING_MINUTES_TARGETS else None
        in_table_row = all(o["table_row_key"] is not None for o in occs) and len(occs) > 0
        scope = (
            "action_item_row"
            if suggested_target in ACTION_ITEM_ROW_TARGETS
            else "scalar_or_block"
        )
        placeholders_meta.append(
            {
                "name": name,
                "locations": locations,
                "occurrences": occs,
                "table_row_keys": row_keys,
                "in_table_row": in_table_row,
                "suggested_target": suggested_target,
                "detected_scope": scope,
            }
        )

    schema: dict[str, object] = {
        "grammar": "placeholder_only_v1",
        "normalized_split_runs": total_split_runs,
        "placeholders": placeholders_meta,
    }
    suggested_mapping, incomplete_custom_row = _default_suggested_mapping(placeholders_meta)

    if mapping is not None:
        validate_mapping_against_schema(schema, mapping)
    elif validate_suggested_mapping:
        # Validate auto-suggested structural rules when caller has not supplied an explicit
        # mapping (catches obviously broken duplicate standard action_item_* rows on upload).
        validate_mapping_against_schema(schema, suggested_mapping)

    warnings: list[str] = []
    if not placeholders_meta:
        warnings.append("Templat tidak memiliki placeholder {{nama_bidang}}.")
    if total_split_runs > 0:
        warnings.append(
            f"{total_split_runs} placeholder terpecah antar run Word XML dinormalisasi otomatis."
        )
    if incomplete_custom_row:
        warnings.append(
            "Baris tabel berisi placeholder tindak lanjut parsial dan placeholder kustom; "
            "petakan placeholder tugas ke 'action_item_task' sebelum menggunakan baris berulang."
        )

    return ValidatedTemplateResult(
        normalized_docx_bytes=normalized_bytes,
        content_hash_original=orig_hash,
        content_hash_normalized=hashlib.sha256(normalized_bytes).hexdigest(),
        placeholder_schema=schema,
        suggested_mapping=suggested_mapping,
        normalized_split_runs=total_split_runs,
        warnings=warnings,
    )


def validate_mapping_against_schema(
    placeholder_schema: dict[str, object],
    mapping: dict[str, str | None],
) -> str | None:
    """Validate mapping targets and enforce single repeating action-item table row uniqueness.

    Returns the unique `table_row_key` for action-item row expansion if present, else `None`.
    """
    raw_placeholders = placeholder_schema.get("placeholders")
    if not isinstance(raw_placeholders, list):
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Skema placeholder templat tidak valid.",
        )

    meta_by_name: dict[str, dict[str, object]] = {}
    for entry in raw_placeholders:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            meta_by_name[entry["name"]] = entry

    for key, target in mapping.items():
        if key not in meta_by_name:
            raise DocxTemplateError(
                "VALIDATION_ERROR",
                f"Placeholder '{key}' tidak ditemukan pada templat.",
                {"placeholder": key},
            )
        if target is not None and target not in ALL_MEETING_MINUTES_TARGETS:
            raise DocxTemplateError(
                "VALIDATION_ERROR",
                f"Target bidang '{target}' tidak termasuk skema meeting_minutes yang didukung.",
                {"placeholder": key, "target": target},
            )

    action_row_keys: set[str] = set()
    targets_by_row: dict[str, set[str]] = {}

    for placeholder_name, meta in meta_by_name.items():
        mapped_target = mapping.get(placeholder_name)
        if mapped_target is None:
            continue
        raw_occs = meta.get("occurrences")
        occs = raw_occs if isinstance(raw_occs, list) else []

        if mapped_target in ACTION_ITEM_ROW_TARGETS:
            if not occs:
                raise DocxTemplateError(
                    "TEMPLATE_INVALID",
                    f"Placeholder baris '{placeholder_name}' tidak memiliki "
                    "lokasi tabel yang valid.",
                    {"placeholder": placeholder_name, "reason_code": "invalid_row_location"},
                )
            for occ in occs:
                if not isinstance(occ, dict):
                    continue
                part = occ.get("part")
                row_key = occ.get("table_row_key")
                if part != "word/document.xml" or not isinstance(row_key, str) or not row_key:
                    raise DocxTemplateError(
                        "TEMPLATE_INVALID",
                        f"Target '{mapped_target}' pada '{{{{{placeholder_name}}}}}' hanya "
                        "diizinkan di dalam sel baris tabel isi dokumen Word.",
                        {
                            "placeholder": placeholder_name,
                            "target": mapped_target,
                            "part": part,
                            "reason_code": "action_item_row_outside_table",
                        },
                    )
                action_row_keys.add(row_key)
                targets_by_row.setdefault(row_key, set()).add(mapped_target)
        elif mapped_target in SCALAR_AND_BLOCK_TARGETS:
            for occ in occs:
                if isinstance(occ, dict):
                    row_key = occ.get("table_row_key")
                    if isinstance(row_key, str) and row_key:
                        targets_by_row.setdefault(row_key, set()).add(mapped_target)

    if len(action_row_keys) > 1:
        raise DocxTemplateError(
            "TEMPLATE_INVALID",
            "Templat hanya boleh memiliki maksimal satu baris tabel tindak lanjut berulang.",
            {
                "table_row_keys": sorted(action_row_keys),
                "reason_code": "multiple_action_item_rows",
            },
        )

    if len(action_row_keys) == 1:
        only_row_key = next(iter(action_row_keys))
        row_targets = targets_by_row.get(only_row_key, set())
        if "action_item_task" not in row_targets:
            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                "Baris tabel tindak lanjut berulang wajib memetakan minimal satu "
                "placeholder ke target 'action_item_task'.",
                {
                    "table_row_key": only_row_key,
                    "reason_code": "missing_action_item_task_in_repeating_row",
                },
            )
        # Reject scalar/block placeholders either directly on the repeating row or inside a table
        # nested within that repeating row (scalar values would repeat inconsistently per item).
        nested_prefix = f"{only_row_key}:"
        mixed_set: set[str] = {t for t in row_targets if t in SCALAR_AND_BLOCK_TARGETS}
        for rk, targets in targets_by_row.items():
            if rk.startswith(nested_prefix):
                mixed_set.update(t for t in targets if t in SCALAR_AND_BLOCK_TARGETS)
        mixed_scalars = sorted(mixed_set)
        if mixed_scalars:
            raise DocxTemplateError(
                "TEMPLATE_INVALID",
                "Baris tabel tindak lanjut berulang tidak boleh mencampur placeholder "
                f"skalar/blok umum ({', '.join(mixed_scalars)}).",
                {
                    "table_row_key": only_row_key,
                    "mixed_targets": mixed_scalars,
                    "reason_code": "mixed_scalar_in_repeating_row",
                },
            )
        return only_row_key

    return None
