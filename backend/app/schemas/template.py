"""Pydantic request and response schemas for DOCX template management (Milestone M8)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.schemas.document import DocumentType

TemplateStatus = Literal["draft", "active", "archived"]
TemplateValidationStatus = Literal["pending", "valid", "invalid"]


def _strip_non_empty(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_label} tidak boleh kosong.")
    return cleaned


class TemplateVersionResponse(BaseModel):
    """Immutable template revision returned across template endpoints."""

    id: UUID
    template_id: UUID
    version_number: int
    storage_object_key: str
    content_hash: str
    placeholder_schema: dict[str, object]
    mapping: dict[str, str | None]
    validation_status: TemplateValidationStatus
    created_at: datetime
    published_at: datetime | None = None
    archived_at: datetime | None = None


class TemplateSummaryResponse(BaseModel):
    """Workspace-visible template summary including latest and active published versions."""

    id: UUID
    workspace_id: UUID | None = None
    name: str
    document_type: str
    description: str | None = None
    is_builtin: bool
    status: TemplateStatus
    created_by_user_id: UUID | None = None
    created_at: datetime
    updated_at: datetime
    latest_version: TemplateVersionResponse | None = None
    published_version: TemplateVersionResponse | None = None


class TemplateDetailResponse(TemplateSummaryResponse):
    """Detailed template response including full immutable revision history."""

    versions: list[TemplateVersionResponse]


class TemplateListResponse(BaseModel):
    """Collection of built-in and workspace templates visible to the caller."""

    items: list[TemplateSummaryResponse]


class TemplateCreateRequest(BaseModel):
    """Payload to register a new organization template container."""

    name: str = Field(min_length=1, max_length=200)
    document_type: DocumentType = "meeting_minutes"
    description: str | None = Field(default=None, max_length=2000)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """Trim template name and reject blank input."""
        return _strip_non_empty(value, "Nama templat")

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str | None) -> str | None:
        """Normalize empty optional description to None."""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class TemplateUpdateRequest(BaseModel):
    """Permitted metadata updates for a mutable organization template."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    status: TemplateStatus | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        """Trim updated template name when provided."""
        if value is None:
            return None
        return _strip_non_empty(value, "Nama templat")

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str | None) -> str | None:
        """Normalize empty optional description to None."""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class DeleteTemplateResponse(BaseModel):
    """Soft-archive acknowledgement preserving historical document artifact FK integrity."""

    template_id: UUID
    status: Literal["archived"]


class TemplateUploadIntentRequest(BaseModel):
    """Request a short-lived signed upload URL for an organization DOCX template."""

    workspace_id: UUID
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(ge=1)

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, value: str) -> str:
        """Trim filename and reject whitespace-only values."""
        return _strip_non_empty(value, "Nama file templat")


class TemplateUploadIntentResponse(BaseModel):
    """Short-lived signed upload instruction scoped to an organization workspace."""

    object_key: str
    upload_url: str
    method: Literal["PUT"]
    required_headers: dict[str, str]
    expires_at: datetime


class TemplateVersionCreateRequest(BaseModel):
    """Confirm an uploaded DOCX object into a validated immutable template revision."""

    storage_object_key: str = Field(min_length=1, max_length=512)
    mapping: dict[str, str | None] | None = None
    publish: bool = False

    @field_validator("storage_object_key")
    @classmethod
    def validate_object_key(cls, value: str) -> str:
        """Trim storage object key."""
        return _strip_non_empty(value, "Object key templat")


class TemplateVersionListResponse(BaseModel):
    """Ordered list of revisions belonging to a template."""

    items: list[TemplateVersionResponse]


class TemplateValidateRequest(BaseModel):
    """Validate either a staged upload object key or an existing template revision."""

    template_version_id: UUID | None = None
    storage_object_key: str | None = Field(default=None, min_length=1, max_length=512)


class TemplateValidateResponse(BaseModel):
    """Validation, split-run normalization, and extracted placeholder schema report."""

    valid: bool
    content_hash: str
    placeholder_schema: dict[str, object]
    suggested_mapping: dict[str, str | None]
    normalized_split_runs: int
    warnings: list[str]
    template_version_id: UUID | None = None


class MappingTargetOption(BaseModel):
    """Allowlisted meeting_minutes mapping target exposed for template mapping UI."""

    key: str
    label: str
    scope: Literal["scalar_or_block", "action_item_row"]
    description: str


class TemplatePlaceholdersResponse(BaseModel):
    """Extracted placeholder schema, active mapping, and allowlisted target catalog."""

    template_id: UUID
    template_version_id: UUID
    version_number: int
    validation_status: TemplateValidationStatus
    published_at: datetime | None = None
    placeholder_schema: dict[str, object]
    mapping: dict[str, str | None]
    supported_targets: list[MappingTargetOption]


class TemplateMappingUpdateRequest(BaseModel):
    """Update placeholder-to-field mapping on an unpublished template revision."""

    template_version_id: UUID | None = None
    mapping: dict[str, str | None]
    publish: bool = False


class TemplatePreviewRequest(BaseModel):
    """Validate and preview placeholder resolution without spending AI credits."""

    template_version_id: UUID | None = None
    mapping_override: dict[str, str | None] | None = None
    sample_content: dict[str, object] | None = None


class TemplatePreviewResponse(BaseModel):
    """Zero-credit structured preview report for a validated DOCX template."""

    template_id: UUID
    template_version_id: UUID
    version_number: int
    valid: bool
    resolved_placeholders: dict[str, str]
    unmapped_placeholders: list[str]
    missing_placeholders: list[str] = Field(default_factory=list)
    missing_source_fields: list[str] = Field(default_factory=list)
    has_action_item_repeating_row: bool
    action_item_rows_preview: list[dict[str, str]]
    warnings: list[str]

