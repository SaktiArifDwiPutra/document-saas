"""DOCX template management, upload validation, mapping, and preview service (Milestone M8)."""

from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from docx_engine import (
    ACTION_ITEM_ROW_TARGET_DEFS,
    SCALAR_AND_BLOCK_TARGET_DEFS,
    DocxTemplateError,
    build_meeting_minutes_preview,
    validate_and_normalize_docx_template,
    validate_mapping_against_schema,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.core.file_validation import normalize_content_type, sanitize_filename
from app.core.permissions import WorkspaceRole, WorkspaceType, require_workspace_action
from app.core.security import ensure_utc
from app.models.auth import User
from app.models.document import Template, TemplateVersion
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.template import (
    DeleteTemplateResponse,
    MappingTargetOption,
    TemplateCreateRequest,
    TemplateDetailResponse,
    TemplateListResponse,
    TemplateMappingUpdateRequest,
    TemplatePlaceholdersResponse,
    TemplatePreviewRequest,
    TemplatePreviewResponse,
    TemplateStatus,
    TemplateSummaryResponse,
    TemplateUpdateRequest,
    TemplateUploadIntentRequest,
    TemplateUploadIntentResponse,
    TemplateValidateRequest,
    TemplateValidateResponse,
    TemplateValidationStatus,
    TemplateVersionCreateRequest,
    TemplateVersionListResponse,
    TemplateVersionResponse,
)
from app.services.builtin_templates import (
    BUILTIN_NOTULEN_TEMPLATE_ID,
    DOCX_CONTENT_TYPE,
    ensure_builtin_template_storage,
    ensure_builtin_templates_seeded,
)
from app.services.storage import ObjectStorageService
from app.services.workspace_access import (
    record_workspace_audit,
    require_active_workspace_membership,
)

_DEFAULT_PREVIEW_SAMPLE_CONTENT: dict[str, object] = {
    "meeting_title": "Rapat Koordinasi Persiapan Kegiatan Tahunan",
    "meeting_date": "2026-11-19",
    "meeting_time": "09.00 - 11.00 WIB",
    "location": "Ruang Rapat Utama Lantai 2",
    "organizer": "Panitia Pelaksana",
    "chairperson": "Ketua Panitia",
    "attendees": ["Ketua Panitia", "Sekretaris", "Bendahara"],
    "absentees": ["Koordinator Perlengkapan"],
    "agenda_items": ["Pembahasan jadwal acara", "Penetapan anggaran & penanggung jawab"],
    "discussion_summary": (
        "Peserta rapat meninjau kesiapan teknis acara dan menyepakati linimasa kerja per divisi."
    ),
    "opinions": [
        {
            "statement": "Undangan sebaiknya dikirim paling lambat H-7.",
            "speaker": "Sekretaris",
        }
    ],
    "proposals": [
        {
            "proposal": "Mengadakan gladi bersih dua hari sebelum acara",
            "proposer": "Ketua Panitia",
            "status": "proposed",
        }
    ],
    "decisions": [{"decision": "Pelaksanaan acara ditetapkan sesuai jadwal pada ruang utama."}],
    "action_items": [
        {
            "task": "Finalisasi surat undangan resmi",
            "assignee": "Sekretaris",
            "due_date": "2026-11-22",
        },
        {
            "task": "Konfirmasi daftar kebutuhan konsumsi",
            "assignee": "Bendahara",
            "due_date": "2026-11-24",
        },
    ],
}


def _to_supported_targets() -> list[MappingTargetOption]:
    targets = list(SCALAR_AND_BLOCK_TARGET_DEFS) + list(ACTION_ITEM_ROW_TARGET_DEFS)
    return [
        MappingTargetOption(
            key=item.key,
            label=item.label,
            scope=item.scope,
            description=item.description,
        )
        for item in targets
    ]


def _coerce_mapping(raw_mapping: dict[str, object]) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for key, value in raw_mapping.items():
        if isinstance(key, str):
            result[key] = str(value) if isinstance(value, str) else None
    return result


def _to_version_response(version: TemplateVersion) -> TemplateVersionResponse:
    return TemplateVersionResponse(
        id=version.id,
        template_id=version.template_id,
        version_number=version.version_number,
        storage_object_key=version.storage_object_key,
        content_hash=version.content_hash,
        placeholder_schema=dict(version.placeholder_schema),
        mapping=_coerce_mapping(version.mapping),
        validation_status=cast(TemplateValidationStatus, version.validation_status),
        created_at=ensure_utc(version.created_at),
        published_at=ensure_utc(version.published_at) if version.published_at else None,
        archived_at=ensure_utc(version.archived_at) if version.archived_at else None,
    )


def _to_template_summary(
    template: Template,
    versions: list[TemplateVersion],
) -> TemplateSummaryResponse:
    ordered = sorted(versions, key=lambda item: item.version_number, reverse=True)
    latest = _to_version_response(ordered[0]) if ordered else None
    published_ver = next(
        (
            item
            for item in ordered
            if item.published_at is not None
            and item.archived_at is None
            and item.validation_status == "valid"
        ),
        None,
    )
    return TemplateSummaryResponse(
        id=template.id,
        workspace_id=template.workspace_id,
        name=template.name,
        document_type=template.document_type,
        description=template.description,
        is_builtin=template.is_builtin,
        status=cast(TemplateStatus, template.status),
        created_by_user_id=template.created_by_user_id,
        created_at=ensure_utc(template.created_at),
        updated_at=ensure_utc(template.updated_at),
        latest_version=latest,
        published_version=_to_version_response(published_ver) if published_ver else None,
    )


class TemplateService:
    """Owns M8 DOCX template listing, creation, upload validation, mapping, and preview."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        settings: Settings,
        storage: ObjectStorageService,
    ) -> None:
        self._session = session
        self._settings = settings
        self._storage = storage

    async def _require_template_access(
        self,
        actor: User,
        *,
        template_id: UUID,
        require_manage: bool = False,
        lock_template: bool = False,
        workspace_id_hint: UUID | None = None,
    ) -> tuple[Template, Workspace | None, WorkspaceMember | None]:
        if template_id == BUILTIN_NOTULEN_TEMPLATE_ID:
            await ensure_builtin_templates_seeded(self._session, self._storage, commit=True)

        stmt = select(Template).where(Template.id == template_id)
        if lock_template:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        template = await self._session.scalar(stmt)
        if template is None:
            raise AppError(code="NOT_FOUND", message="Templat tidak ditemukan.", status_code=404)

        if template.is_builtin:
            if workspace_id_hint is not None:
                await require_active_workspace_membership(
                    self._session,
                    workspace_id=workspace_id_hint,
                    user_id=actor.id,
                )
            if require_manage:
                raise AppError(
                    code="FORBIDDEN",
                    message="Templat bawaan aplikasi bersifat permanen dan tidak dapat diubah.",
                    status_code=403,
                )
            return template, None, None

        if template.workspace_id is None:
            raise AppError(code="NOT_FOUND", message="Templat tidak ditemukan.", status_code=404)

        workspace = await self._session.scalar(
            select(Workspace).where(
                Workspace.id == template.workspace_id,
                Workspace.status == "active",
                Workspace.deleted_at.is_(None),
            )
        )
        member = await self._session.scalar(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == template.workspace_id,
                WorkspaceMember.user_id == actor.id,
                WorkspaceMember.status == "active",
            )
        )
        if workspace is None or member is None:
            # Cross-tenant template IDs must return 404 to prevent existence probing.
            raise AppError(code="NOT_FOUND", message="Templat tidak ditemukan.", status_code=404)

        require_workspace_action(
            role=cast(WorkspaceRole, member.role),
            workspace_type=cast(WorkspaceType, workspace.type),
            action="manage_templates" if require_manage else "view",
        )
        return template, workspace, member

    async def _load_versions(self, template_ids: list[UUID]) -> dict[UUID, list[TemplateVersion]]:
        if not template_ids:
            return {}
        rows = (
            await self._session.scalars(
                select(TemplateVersion)
                .where(TemplateVersion.template_id.in_(template_ids))
                .order_by(TemplateVersion.version_number.desc())
            )
        ).all()
        grouped: dict[UUID, list[TemplateVersion]] = {tid: [] for tid in template_ids}
        for ver in rows:
            grouped.setdefault(ver.template_id, []).append(ver)
        return grouped

    async def _pick_target_version(
        self,
        template: Template,
        *,
        template_version_id: UUID | None,
        prefer_published: bool = True,
        lock_version: bool = False,
    ) -> TemplateVersion:
        if template.is_builtin:
            ensure_builtin_template_storage(self._storage)

        stmt = select(TemplateVersion).where(TemplateVersion.template_id == template.id)
        if template_version_id is not None:
            stmt = stmt.where(TemplateVersion.id == template_version_id)
        else:
            stmt = stmt.order_by(TemplateVersion.version_number.desc())
        if lock_version:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)

        rows = (await self._session.scalars(stmt)).all()
        if not rows:
            raise AppError(
                code="NOT_FOUND",
                message="Versi templat tidak ditemukan.",
                status_code=404,
            )

        if template_version_id is not None or not prefer_published:
            return rows[0]

        published = next(
            (
                item
                for item in rows
                if item.published_at is not None
                and item.archived_at is None
                and item.validation_status == "valid"
            ),
            None,
        )
        return published or rows[0]

    def _validate_docx_bytes(
        self,
        data: bytes,
        *,
        validate_suggested_mapping: bool = True,
    ) -> tuple[
        bytes,
        str,
        dict[str, object],
        dict[str, str | None],
        int,
        list[str],
    ]:
        try:
            res = validate_and_normalize_docx_template(
                data,
                validate_suggested_mapping=validate_suggested_mapping,
                max_file_size_bytes=self._settings.max_upload_file_size_bytes,
                max_archive_expansion_ratio=self._settings.max_archive_expansion_ratio,
                max_zip_entries=self._settings.max_zip_entries,
            )
        except DocxTemplateError as exc:
            raise AppError(
                code=exc.code,
                message=exc.message,
                status_code=422,
                details=exc.details,
            ) from exc
        return (
            res.normalized_docx_bytes,
            res.content_hash_normalized,
            res.placeholder_schema,
            res.suggested_mapping,
            res.normalized_split_runs,
            res.warnings,
        )

    def _validate_mapping(
        self,
        *,
        placeholder_schema: dict[str, object],
        mapping: dict[str, str | None],
    ) -> None:
        try:
            validate_mapping_against_schema(placeholder_schema, mapping)
        except DocxTemplateError as exc:
            raise AppError(
                code=exc.code,
                message=exc.message,
                status_code=422,
                details=exc.details,
            ) from exc

    async def list_templates(
        self,
        actor: User,
        *,
        workspace_id: UUID,
        include_archived: bool = False,
    ) -> TemplateListResponse:
        """List built-in templates and (for organizations) workspace templates."""
        workspace, member = await require_active_workspace_membership(
            self._session,
            workspace_id=workspace_id,
            user_id=actor.id,
        )
        require_workspace_action(
            role=cast(WorkspaceRole, member.role),
            workspace_type=cast(WorkspaceType, workspace.type),
            action="view",
        )
        await ensure_builtin_templates_seeded(self._session, self._storage, commit=True)

        builtin_rows = (
            await self._session.scalars(
                select(Template)
                .where(Template.is_builtin.is_(True), Template.status == "active")
                .order_by(Template.created_at.asc())
            )
        ).all()

        org_rows: list[Template] = []
        if workspace.type == "organization":
            org_stmt = select(Template).where(
                Template.workspace_id == workspace.id,
                Template.is_builtin.is_(False),
            )
            if not include_archived:
                org_stmt = org_stmt.where(Template.status != "archived")
            org_stmt = org_stmt.order_by(Template.created_at.desc())
            org_rows = list((await self._session.scalars(org_stmt)).all())

        all_templates = list(builtin_rows) + org_rows
        versions_map = await self._load_versions([tpl.id for tpl in all_templates])
        return TemplateListResponse(
            items=[
                _to_template_summary(tpl, versions_map.get(tpl.id, []))
                for tpl in all_templates
            ]
        )

    async def create_template(
        self,
        actor: User,
        *,
        workspace_id: UUID,
        payload: TemplateCreateRequest,
    ) -> TemplateSummaryResponse:
        """Create a mutable custom DOCX template container in an organization workspace."""
        workspace, member = await require_active_workspace_membership(
            self._session,
            workspace_id=workspace_id,
            user_id=actor.id,
        )
        require_workspace_action(
            role=cast(WorkspaceRole, member.role),
            workspace_type=cast(WorkspaceType, workspace.type),
            action="manage_templates",
        )

        now = datetime.now(UTC)
        template = Template(
            workspace_id=workspace.id,
            name=payload.name,
            document_type=payload.document_type,
            description=payload.description,
            is_builtin=False,
            status="draft",
            created_by_user_id=actor.id,
            created_at=now,
            updated_at=now,
        )
        self._session.add(template)
        await self._session.flush()
        record_workspace_audit(
            self._session,
            workspace_id=workspace.id,
            actor_user_id=actor.id,
            action="template_created",
            resource_type="template",
            resource_id=str(template.id),
            metadata={"document_type": template.document_type},
        )
        await self._session.commit()
        await self._session.refresh(template)
        return _to_template_summary(template, [])

    async def get_template(self, actor: User, *, template_id: UUID) -> TemplateDetailResponse:
        """Return template metadata and all immutable revisions."""
        template, _, _ = await self._require_template_access(actor, template_id=template_id)
        versions_map = await self._load_versions([template.id])
        versions = versions_map.get(template.id, [])
        summary = _to_template_summary(template, versions)
        return TemplateDetailResponse(
            **summary.model_dump(),
            versions=[_to_version_response(ver) for ver in versions],
        )

    async def update_template(
        self,
        actor: User,
        *,
        template_id: UUID,
        payload: TemplateUpdateRequest,
    ) -> TemplateSummaryResponse:
        """Update permitted metadata or status on a mutable organization template."""
        template, workspace, _ = await self._require_template_access(
            actor,
            template_id=template_id,
            require_manage=True,
            lock_template=True,
        )
        assert workspace is not None

        if template.status == "archived" and payload.status != "archived":
            raise AppError(
                code="CONFLICT",
                message="Templat yang sudah diarsipkan tidak dapat diubah.",
                status_code=409,
            )

        versions_map = await self._load_versions([template.id])
        versions = versions_map.get(template.id, [])

        if payload.name is not None:
            template.name = payload.name
        if "description" in payload.model_fields_set:
            template.description = payload.description
        if payload.status is not None:
            if payload.status == "active":
                has_published = any(
                    v.published_at is not None
                    and v.archived_at is None
                    and v.validation_status == "valid"
                    for v in versions
                )
                if not has_published:
                    raise AppError(
                        code="CONFLICT",
                        message=(
                            "Minimal satu versi templat tervalidasi dan dipublikasikan "
                            "diperlukan sebelum mengaktifkan templat."
                        ),
                        status_code=409,
                    )
            if payload.status == "archived":
                now = datetime.now(UTC)
                for ver in versions:
                    ver.archived_at = ver.archived_at or now
            template.status = payload.status

        template.updated_at = datetime.now(UTC)
        record_workspace_audit(
            self._session,
            workspace_id=workspace.id,
            actor_user_id=actor.id,
            action="template_updated",
            resource_type="template",
            resource_id=str(template.id),
            metadata={"status": template.status},
        )
        await self._session.commit()
        await self._session.refresh(template)
        return _to_template_summary(template, versions)

    async def delete_template(self, actor: User, *, template_id: UUID) -> DeleteTemplateResponse:
        """Soft-archive a custom template while preserving historical document artifacts."""
        template, workspace, _ = await self._require_template_access(
            actor,
            template_id=template_id,
            require_manage=True,
            lock_template=True,
        )
        assert workspace is not None

        now = datetime.now(UTC)
        versions_map = await self._load_versions([template.id])
        if template.status != "archived":
            template.status = "archived"
            template.updated_at = now
            for ver in versions_map.get(template.id, []):
                if ver.archived_at is None:
                    ver.archived_at = now
            record_workspace_audit(
                self._session,
                workspace_id=workspace.id,
                actor_user_id=actor.id,
                action="template_archived",
                resource_type="template",
                resource_id=str(template.id),
            )
            await self._session.commit()

        return DeleteTemplateResponse(template_id=template.id, status="archived")

    async def create_upload_intent(
        self,
        actor: User,
        *,
        payload: TemplateUploadIntentRequest,
    ) -> TemplateUploadIntentResponse:
        """Issue short-lived signed upload URL scoped to an organization workspace."""
        workspace, member = await require_active_workspace_membership(
            self._session,
            workspace_id=payload.workspace_id,
            user_id=actor.id,
        )
        require_workspace_action(
            role=cast(WorkspaceRole, member.role),
            workspace_type=cast(WorkspaceType, workspace.type),
            action="manage_templates",
        )

        safe_name = sanitize_filename(payload.filename)
        normalized_mime = normalize_content_type(payload.content_type)
        if not safe_name.lower().endswith(".docx") or normalized_mime != DOCX_CONTENT_TYPE:
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Templat harus berupa file DOCX (.docx) yang valid.",
                status_code=422,
            )
        if (
            payload.size_bytes <= 0
            or payload.size_bytes > self._settings.max_upload_file_size_bytes
        ):
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Ukuran file templat melebihi batas maksimum yang diizinkan.",
                status_code=422,
                details={"max_bytes": self._settings.max_upload_file_size_bytes},
            )

        object_key = self._storage.build_template_key(
            workspace_id=workspace.id,
            filename=safe_name,
        )
        intent = self._storage.create_upload_intent(
            object_key=object_key,
            content_type=DOCX_CONTENT_TYPE,
            size_bytes=payload.size_bytes,
            signing_secret=self._settings.internal_hmac_secret,
            endpoint_base_url=self._settings.get_storage_endpoint_base_url(),
            ttl_seconds=300,
        )
        return TemplateUploadIntentResponse(
            object_key=intent.object_key,
            upload_url=intent.upload_url,
            method=intent.method,
            required_headers=intent.required_headers,
            expires_at=intent.expires_at,
        )

    async def create_version(
        self,
        actor: User,
        *,
        template_id: UUID,
        payload: TemplateVersionCreateRequest,
    ) -> TemplateVersionResponse:
        """Validate uploaded DOCX bytes, normalize split runs, and append immutable revision."""
        template, workspace, _ = await self._require_template_access(
            actor,
            template_id=template_id,
            require_manage=True,
            lock_template=True,
        )
        assert workspace is not None

        if template.status == "archived":
            raise AppError(
                code="CONFLICT",
                message="Templat yang sudah diarsipkan tidak dapat menerima versi baru.",
                status_code=409,
            )

        self._storage.verify_template_key(
            object_key=payload.storage_object_key,
            workspace_id=workspace.id,
        )
        existing_key_ver_id = await self._session.scalar(
            select(TemplateVersion.id).where(
                TemplateVersion.storage_object_key == payload.storage_object_key
            )
        )
        if existing_key_ver_id is not None:
            raise AppError(
                code="CONFLICT",
                message="Object key templat sudah digunakan oleh versi templat lain.",
                status_code=409,
            )
        stored = self._storage.get_object(object_key=payload.storage_object_key)
        if stored is None:
            raise AppError(
                code="UPLOAD_REJECTED",
                message="File templat belum ditemukan di penyimpanan privat.",
                status_code=422,
            )
        if normalize_content_type(stored.content_type) != DOCX_CONTENT_TYPE:
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Tipe konten objek templat bukan DOCX yang valid.",
                status_code=422,
            )

        (
            normalized_bytes,
            normalized_hash,
            placeholder_schema,
            suggested_mapping,
            normalized_split_runs,
            _warnings,
        ) = self._validate_docx_bytes(
            stored.content,
            validate_suggested_mapping=(payload.mapping is None),
        )

        effective_mapping = dict(suggested_mapping)
        if payload.mapping is not None:
            effective_mapping.update(payload.mapping)

        self._validate_mapping(
            placeholder_schema=placeholder_schema,
            mapping=effective_mapping,
        )

        # Store normalized DOCX bytes so runtime rendering sees pre-normalized run XML.
        self._storage.put_object(
            object_key=payload.storage_object_key,
            content=normalized_bytes,
            content_type=DOCX_CONTENT_TYPE,
        )

        max_ver = await self._session.scalar(
            select(func.max(TemplateVersion.version_number)).where(
                TemplateVersion.template_id == template.id
            )
        )
        next_number = int(max_ver or 0) + 1
        now = datetime.now(UTC)

        version = TemplateVersion(
            template_id=template.id,
            version_number=next_number,
            storage_object_key=payload.storage_object_key,
            content_hash=normalized_hash,
            placeholder_schema=placeholder_schema,
            mapping=dict(effective_mapping),
            validation_status="valid",
            created_at=now,
            published_at=now if payload.publish else None,
            archived_at=None,
        )
        self._session.add(version)
        if payload.publish:
            template.status = "active"
        template.updated_at = now
        await self._session.flush()

        record_workspace_audit(
            self._session,
            workspace_id=workspace.id,
            actor_user_id=actor.id,
            action="template_version_created",
            resource_type="template_version",
            resource_id=str(version.id),
            metadata={
                "template_id": str(template.id),
                "version_number": next_number,
                "published": payload.publish,
                "normalized_split_runs": normalized_split_runs,
            },
        )
        await self._session.commit()
        await self._session.refresh(version)
        return _to_version_response(version)

    async def list_versions(
        self,
        actor: User,
        *,
        template_id: UUID,
    ) -> TemplateVersionListResponse:
        """List all immutable revisions for an authorized template."""
        template, _, _ = await self._require_template_access(actor, template_id=template_id)
        versions_map = await self._load_versions([template.id])
        return TemplateVersionListResponse(
            items=[_to_version_response(ver) for ver in versions_map.get(template.id, [])]
        )

    async def validate_template(
        self,
        actor: User,
        *,
        template_id: UUID,
        payload: TemplateValidateRequest,
    ) -> TemplateValidateResponse:
        """Validate either a staged uploaded object key or an existing template version."""
        if payload.storage_object_key is not None:
            template, workspace, _ = await self._require_template_access(
                actor,
                template_id=template_id,
                require_manage=True,
            )
            assert workspace is not None
            self._storage.verify_template_key(
                object_key=payload.storage_object_key,
                workspace_id=workspace.id,
            )
            stored = self._storage.get_object(object_key=payload.storage_object_key)
            if stored is None:
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Objek templat belum ditemukan di penyimpanan privat.",
                    status_code=422,
                )
            (
                _norm_bytes,
                content_hash,
                schema,
                suggested_mapping,
                split_runs,
                warnings,
            ) = self._validate_docx_bytes(stored.content)
            return TemplateValidateResponse(
                valid=True,
                content_hash=content_hash,
                placeholder_schema=schema,
                suggested_mapping=suggested_mapping,
                normalized_split_runs=split_runs,
                warnings=warnings,
                template_version_id=None,
            )

        template, _, _ = await self._require_template_access(actor, template_id=template_id)
        version = await self._pick_target_version(
            template,
            template_version_id=payload.template_version_id,
            prefer_published=False,
        )
        stored = self._storage.get_object(object_key=version.storage_object_key)
        if stored is None:
            raise AppError(
                code="NOT_FOUND",
                message="File DOCX untuk versi templat ini tidak ditemukan di penyimpanan.",
                status_code=404,
            )
        (
            _norm_bytes,
            content_hash,
            schema,
            suggested_mapping,
            split_runs,
            warnings,
        ) = self._validate_docx_bytes(stored.content, validate_suggested_mapping=False)
        self._validate_mapping(
            placeholder_schema=schema,
            mapping=_coerce_mapping(version.mapping),
        )
        return TemplateValidateResponse(
            valid=True,
            content_hash=content_hash,
            placeholder_schema=schema,
            suggested_mapping=suggested_mapping,
            normalized_split_runs=split_runs,
            warnings=warnings,
            template_version_id=version.id,
        )

    async def get_placeholders(
        self,
        actor: User,
        *,
        template_id: UUID,
        template_version_id: UUID | None = None,
    ) -> TemplatePlaceholdersResponse:
        """Return extracted placeholder schema, active mapping, and allowed target catalog."""
        template, _, _ = await self._require_template_access(actor, template_id=template_id)
        version = await self._pick_target_version(
            template,
            template_version_id=template_version_id,
            prefer_published=True,
        )
        return TemplatePlaceholdersResponse(
            template_id=template.id,
            template_version_id=version.id,
            version_number=version.version_number,
            validation_status=cast(TemplateValidationStatus, version.validation_status),
            published_at=ensure_utc(version.published_at) if version.published_at else None,
            placeholder_schema=dict(version.placeholder_schema),
            mapping=_coerce_mapping(version.mapping),
            supported_targets=_to_supported_targets(),
        )

    async def update_mapping(
        self,
        actor: User,
        *,
        template_id: UUID,
        payload: TemplateMappingUpdateRequest,
    ) -> TemplateVersionResponse:
        """Update placeholder mapping on an unpublished revision (with optional publish)."""
        template, workspace, _ = await self._require_template_access(
            actor,
            template_id=template_id,
            require_manage=True,
            lock_template=True,
        )
        assert workspace is not None

        if template.status == "archived":
            raise AppError(
                code="CONFLICT",
                message="Templat yang sudah diarsipkan tidak dapat diubah.",
                status_code=409,
            )

        version = await self._pick_target_version(
            template,
            template_version_id=payload.template_version_id,
            prefer_published=False,
            lock_version=True,
        )
        if version.archived_at is not None:
            raise AppError(
                code="CONFLICT",
                message="Versi templat yang diarsipkan tidak dapat diubah.",
                status_code=409,
            )
        if version.published_at is not None:
            raise AppError(
                code="CONFLICT",
                message=(
                    "Versi templat yang sudah dipublikasikan bersifat permanen (immutable). "
                    "Unggah atau buat versi baru untuk mengubah pemetaan."
                ),
                status_code=409,
            )

        stored = self._storage.get_object(object_key=version.storage_object_key)
        if stored is None:
            raise AppError(
                code="TEMPLATE_INVALID",
                message="File DOCX untuk versi templat ini tidak ditemukan di penyimpanan.",
                status_code=422,
            )
        _norm, _hash, verified_schema, _suggested, _splits, _warnings = self._validate_docx_bytes(
            stored.content,
            validate_suggested_mapping=False,
        )
        self._validate_mapping(
            placeholder_schema=verified_schema,
            mapping=payload.mapping,
        )

        now = datetime.now(UTC)
        version.placeholder_schema = verified_schema
        version.mapping = dict(payload.mapping)
        version.validation_status = "valid"
        if payload.publish:
            version.published_at = now
            template.status = "active"
        template.updated_at = now

        record_workspace_audit(
            self._session,
            workspace_id=workspace.id,
            actor_user_id=actor.id,
            action="template_mapping_updated",
            resource_type="template_version",
            resource_id=str(version.id),
            metadata={"template_id": str(template.id), "published": payload.publish},
        )
        await self._session.commit()
        await self._session.refresh(version)
        return _to_version_response(version)

    async def preview_template(
        self,
        actor: User,
        *,
        template_id: UUID,
        payload: TemplatePreviewRequest,
    ) -> TemplatePreviewResponse:
        """Validate template XML and resolve sample placeholders without consuming AI credits."""
        template, workspace, _ = await self._require_template_access(
            actor,
            template_id=template_id,
        )
        version = await self._pick_target_version(
            template,
            template_version_id=payload.template_version_id,
            prefer_published=True,
        )
        stored = self._storage.get_object(object_key=version.storage_object_key)
        if stored is None:
            raise AppError(
                code="NOT_FOUND",
                message="File DOCX templat tidak ditemukan di penyimpanan privat.",
                status_code=404,
            )
        (
            _norm_bytes,
            _hash,
            schema,
            _suggested,
            _splits,
            doc_warnings,
        ) = self._validate_docx_bytes(stored.content, validate_suggested_mapping=False)

        effective_mapping = _coerce_mapping(version.mapping)
        if payload.mapping_override is not None:
            effective_mapping.update(payload.mapping_override)
        self._validate_mapping(placeholder_schema=schema, mapping=effective_mapping)

        if payload.sample_content is not None:
            sample = dict(payload.sample_content)
            doc_metadata: dict[str, object] = {
                "document_title": sample.get("document_title"),
                "version_number": sample.get("version_number"),
                "approved_at": sample.get("approved_at"),
            }
        else:
            sample = dict(_DEFAULT_PREVIEW_SAMPLE_CONTENT)
            doc_metadata = {
                "document_title": str(sample.get("meeting_title") or "Pratinjau Notulen"),
                "workspace_name": workspace.name if workspace is not None else "Workspace",
                "version_number": version.version_number,
                "approved_at": datetime.now(UTC).strftime("%Y-%m-%d"),
            }

        try:
            preview = build_meeting_minutes_preview(
                placeholder_schema=schema,
                mapping=effective_mapping,
                structured_content=sample,
                document_metadata=doc_metadata,
            )
        except DocxTemplateError as exc:
            raise AppError(
                code=exc.code,
                message=exc.message,
                status_code=422,
                details=exc.details,
            ) from exc

        resolved_raw = preview.get("resolved_placeholders")
        resolved_placeholders = (
            {str(k): str(v) for k, v in resolved_raw.items()}
            if isinstance(resolved_raw, dict)
            else {}
        )
        unmapped_raw = preview.get("unmapped_placeholders")
        unmapped_placeholders = (
            [str(item) for item in unmapped_raw] if isinstance(unmapped_raw, list) else []
        )
        missing_ph_raw = preview.get("missing_placeholders")
        missing_placeholders = (
            [str(item) for item in missing_ph_raw] if isinstance(missing_ph_raw, list) else []
        )
        missing_src_raw = preview.get("missing_source_fields")
        missing_source_fields = (
            [str(item) for item in missing_src_raw] if isinstance(missing_src_raw, list) else []
        )
        rows_raw = preview.get("action_item_rows_preview")
        rows_preview: list[dict[str, str]] = []
        if isinstance(rows_raw, list):
            for row in rows_raw:
                if isinstance(row, dict):
                    rows_preview.append({str(k): str(v) for k, v in row.items()})

        preview_warnings_raw = preview.get("warnings")
        combined_warnings: list[str] = []
        for warn in list(doc_warnings) + (
            [str(w) for w in preview_warnings_raw]
            if isinstance(preview_warnings_raw, list)
            else []
        ):
            if warn and warn not in combined_warnings:
                combined_warnings.append(warn)

        return TemplatePreviewResponse(
            template_id=template.id,
            template_version_id=version.id,
            version_number=version.version_number,
            valid=True,
            resolved_placeholders=resolved_placeholders,
            unmapped_placeholders=unmapped_placeholders,
            missing_placeholders=missing_placeholders,
            missing_source_fields=missing_source_fields,
            has_action_item_repeating_row=bool(preview.get("has_action_item_repeating_row")),
            action_item_rows_preview=rows_preview,
            warnings=combined_warnings,
        )
