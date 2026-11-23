"""Idempotent built-in DOCX template generation and seeding helpers (Milestone M8)."""

from datetime import UTC, datetime
from functools import lru_cache
from uuid import UUID

from docx_engine import (
    BUILTIN_NOTULEN_DEFAULT_MAPPING,
    ValidatedTemplateResult,
    build_notulen_rapat_resmi_v1_docx,
    validate_and_normalize_docx_template,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.file_validation import ALLOWED_MIME_BY_KIND, sanitize_filename
from app.models.document import Template, TemplateVersion
from app.services.storage import ObjectStorageService

DOCX_CONTENT_TYPE: str = next(iter(ALLOWED_MIME_BY_KIND["docx"]))


def build_artifact_filename(title: str, version_number: int) -> str:
    """Derive a safe deterministic .docx download filename from document title and version."""
    clean_base = sanitize_filename(f"{title}.docx")
    if clean_base.lower().endswith(".docx"):
        clean_base = clean_base[:-5]
    stem = clean_base[:80].strip("-_.") or "notulen"
    return sanitize_filename(f"{stem}-v{version_number}.docx")

BUILTIN_NOTULEN_TEMPLATE_ID = UUID("11111111-1111-4111-8111-111111110001")
BUILTIN_NOTULEN_VERSION_ID = UUID("11111111-1111-4111-8111-111111110101")
BUILTIN_NOTULEN_OBJECT_KEY = "builtin/templates/notulen-rapat-resmi-v1/v1.docx"
BUILTIN_NOTULEN_NAME = "Notulen Rapat Resmi v1"
BUILTIN_NOTULEN_DESCRIPTION = (
    "Templat notulen rapat resmi bawaan aplikasi dengan kop penyelenggara, "
    "metadata rapat, daftar hadir & tidak hadir, agenda, ringkasan pembahasan, "
    "opini/usulan/keputusan terpisah, tabel tindak lanjut berulang, dan blok pengesahan."
)


@lru_cache(maxsize=1)
def get_validated_builtin_notulen() -> ValidatedTemplateResult:
    """Build and validate the canonical Notulen Rapat Resmi v1 DOCX template once per process."""
    raw_docx = build_notulen_rapat_resmi_v1_docx()
    return validate_and_normalize_docx_template(raw_docx)


def ensure_builtin_template_storage(storage: ObjectStorageService) -> ValidatedTemplateResult:
    """Ensure the built-in Notulen Rapat Resmi v1 DOCX exists and matches current bytes."""
    validated = get_validated_builtin_notulen()
    existing = storage.get_object(object_key=BUILTIN_NOTULEN_OBJECT_KEY)
    if existing is None or existing.content != validated.normalized_docx_bytes:
        storage.put_object(
            object_key=BUILTIN_NOTULEN_OBJECT_KEY,
            content=validated.normalized_docx_bytes,
            content_type=DOCX_CONTENT_TYPE,
        )
    return validated


async def ensure_builtin_templates_seeded(
    session: AsyncSession,
    storage: ObjectStorageService,
    *,
    commit: bool = True,
) -> TemplateVersion:
    """Idempotently seed/refresh the published Notulen Rapat Resmi v1 built-in template."""
    validated = ensure_builtin_template_storage(storage)

    tpl = await session.get(Template, BUILTIN_NOTULEN_TEMPLATE_ID)
    version = await session.get(TemplateVersion, BUILTIN_NOTULEN_VERSION_ID)
    if tpl is not None and version is not None:
        refreshed = False
        if version.content_hash != validated.content_hash_normalized:
            version.content_hash = validated.content_hash_normalized
            version.placeholder_schema = validated.placeholder_schema
            refreshed = True
        if commit and refreshed:
            await session.commit()
        return version

    now = datetime.now(UTC)
    created_any = False
    try:
        async with session.begin_nested():
            if tpl is None:
                tpl = Template(
                    id=BUILTIN_NOTULEN_TEMPLATE_ID,
                    workspace_id=None,
                    name=BUILTIN_NOTULEN_NAME,
                    document_type="meeting_minutes",
                    description=BUILTIN_NOTULEN_DESCRIPTION,
                    is_builtin=True,
                    status="active",
                    created_by_user_id=None,
                    created_at=now,
                    updated_at=now,
                )
                session.add(tpl)
                await session.flush()
                created_any = True

            if version is None:
                version = TemplateVersion(
                    id=BUILTIN_NOTULEN_VERSION_ID,
                    template_id=BUILTIN_NOTULEN_TEMPLATE_ID,
                    version_number=1,
                    storage_object_key=BUILTIN_NOTULEN_OBJECT_KEY,
                    content_hash=validated.content_hash_normalized,
                    placeholder_schema=validated.placeholder_schema,
                    mapping=dict(BUILTIN_NOTULEN_DEFAULT_MAPPING),
                    validation_status="valid",
                    created_at=now,
                    published_at=now,
                    archived_at=None,
                )
                session.add(version)
                await session.flush()
                created_any = True
    except IntegrityError:
        created_any = False

    if commit and created_any:
        await session.commit()

    seeded = await session.get(TemplateVersion, BUILTIN_NOTULEN_VERSION_ID)
    if seeded is None:
        raise RuntimeError("Built-in Notulen Rapat Resmi v1 template failed to seed cleanly")
    return seeded
