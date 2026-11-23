"""Shared zero-DB DOCX template validation, normalization, and safe rendering engine."""

from docx_engine.builtin import BUILTIN_NOTULEN_DEFAULT_MAPPING, build_notulen_rapat_resmi_v1_docx
from docx_engine.catalog import (
    ACTION_ITEM_ROW_TARGET_DEFS,
    ACTION_ITEM_ROW_TARGETS,
    ALL_MEETING_MINUTES_TARGETS,
    SCALAR_AND_BLOCK_TARGET_DEFS,
    SCALAR_AND_BLOCK_TARGETS,
    TARGET_SCOPE_BY_KEY,
    MappingTargetDefinition,
    TargetScope,
)
from docx_engine.errors import DocxTemplateError
from docx_engine.renderer import (
    CanonicalMappingResolution,
    RenderedDocxResult,
    build_meeting_minutes_preview,
    build_scalar_and_block_values,
    render_meeting_minutes_docx,
    resolve_meeting_minutes_mapping,
    sanitize_plain_text,
)
from docx_engine.validator import (
    PLACEHOLDER_NAME_RE,
    ValidatedTemplateResult,
    compute_table_row_key,
    validate_and_normalize_docx_template,
    validate_mapping_against_schema,
)

__all__ = [
    "ACTION_ITEM_ROW_TARGETS",
    "ACTION_ITEM_ROW_TARGET_DEFS",
    "ALL_MEETING_MINUTES_TARGETS",
    "BUILTIN_NOTULEN_DEFAULT_MAPPING",
    "CanonicalMappingResolution",
    "DocxTemplateError",
    "MappingTargetDefinition",
    "PLACEHOLDER_NAME_RE",
    "RenderedDocxResult",
    "SCALAR_AND_BLOCK_TARGETS",
    "SCALAR_AND_BLOCK_TARGET_DEFS",
    "TARGET_SCOPE_BY_KEY",
    "TargetScope",
    "ValidatedTemplateResult",
    "build_meeting_minutes_preview",
    "build_notulen_rapat_resmi_v1_docx",
    "build_scalar_and_block_values",
    "compute_table_row_key",
    "render_meeting_minutes_docx",
    "resolve_meeting_minutes_mapping",
    "sanitize_plain_text",
    "validate_and_normalize_docx_template",
    "validate_mapping_against_schema",
]
