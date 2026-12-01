"""Internal signed source-bundle retrieval, worker/workflow callbacks, and usage service (M6)."""

import asyncio
import base64
import hashlib
import json
import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal, NoReturn, cast
from uuid import UUID, uuid4

import httpx
from docx_engine import DocxTemplateError, render_meeting_minutes_docx
from pydantic import ValidationError
from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.errors import AppError
from app.core.file_validation import normalize_content_type, validate_uploaded_content
from app.core.internal_auth import (
    InMemoryReplayGuard,
    InternalAuthError,
    compute_internal_hmac,
    verify_internal_hmac,
)
from app.core.job_errors import (
    build_deterministic_outcome_id,
    compute_canonical_callback_hash,
    compute_retry_backoff_seconds,
    is_retryable_job_error,
)
from app.core.permissions import WorkspaceRole, WorkspaceType, require_workspace_action
from app.core.security import ensure_utc
from app.models.auth import User
from app.models.credit import CreditReservation
from app.models.document import (
    Document,
    DocumentArtifact,
    DocumentSource,
    DocumentVersion,
    InternalRequestNonce,
    Job,
    JobAttempt,
    TemplateVersion,
    UsageEvent,
    WorkflowCallbackEvent,
)
from app.models.workspace import Workspace
from app.orchestration.base import (
    WorkflowDispatchRequest,
    WorkflowInputReference,
    WorkflowOrchestrator,
)
from app.orchestration.lease_heartbeat import LeaseAbortSignal, run_with_attempt_heartbeat
from app.orchestration.n8n_adapter import N8NWorkflowAdapter
from app.orchestration.python_adapter import DirectWorkflowBridge, PythonWorkflowAdapter
from app.schemas.ai import (
    InternalCallbackAckResponse,
    InternalJobDispatchRequest,
    InternalJobDispatchResponse,
    InternalJobHeartbeatRequest,
    InternalJobHeartbeatResponse,
    InternalJobReconcileRequest,
    InternalJobReconcileResponse,
    MeetingMinutesDraftContent,
    NormalizedSourceItem,
    ProviderUsageMetadata,
    SourceBundleItem,
    SourceBundleResponse,
    UsageEventResponse,
    UsageListResponse,
    UsageSummaryResponse,
    WorkerCallbackRequest,
    WorkflowCallbackRequest,
)
from app.schemas.document import DocumentStatus, DocumentType, JobStatus, SourceType
from app.services.builtin_templates import (
    BUILTIN_NOTULEN_VERSION_ID,
    DOCX_CONTENT_TYPE,
    build_artifact_filename,
    ensure_builtin_template_storage,
)
from app.services.credit import CreditService
from app.services.document import ACTIVE_JOB_STATUSES
from app.services.gemini import GeminiProvider
from app.services.storage import ObjectStorageService, build_signed_ranged_upload_url
from app.services.workspace_access import (
    record_workspace_audit,
    require_active_workspace_membership,
)

_SUPPORTED_AI_WORKFLOW_KEYS = frozenset({"document_generation_v1", "meeting_minutes_v1"})
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")
_PROVENANCE_STOPWORDS = frozenset(
    {
        "dan",
        "atau",
        "yang",
        "dari",
        "untuk",
        "pada",
        "oleh",
        "dengan",
        "bahwa",
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "are",
        "was",
    }
)


def _hash_canonical_json(payload: dict[str, object]) -> str:
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _normalize_grounding_text(value: str) -> str:
    return " ".join(value.lower().split())


def _build_source_corpus(source: DocumentSource) -> str:
    parts: list[str] = []
    if source.extracted_text_reference:
        parts.append(source.extracted_text_reference)
    form_data = source.metadata_json.get("form_data")
    if isinstance(form_data, dict):
        for key, val in form_data.items():
            if isinstance(val, str) and val.strip():
                parts.append(f"{key}: {val.strip()}")
            elif isinstance(val, list):
                cleaned = [item.strip() for item in val if isinstance(item, str) and item.strip()]
                if cleaned:
                    parts.append(f"{key}: {', '.join(cleaned)}")
                    parts.append(f"{key}: {'; '.join(cleaned)}")
    return _normalize_grounding_text(" \n ".join(parts))


def _is_excerpt_grounded(excerpt: str, source_corpus: str) -> bool:
    norm_excerpt = _normalize_grounding_text(excerpt)
    if len(norm_excerpt) < 2 or not source_corpus:
        return False
    return norm_excerpt in source_corpus


def _is_claim_grounded(claim: str, source_corpus: str, excerpt: str) -> bool:
    norm_claim = _normalize_grounding_text(claim)
    norm_excerpt = _normalize_grounding_text(excerpt)
    if not norm_claim or not source_corpus:
        return False
    if norm_claim in source_corpus or norm_claim in norm_excerpt:
        return True
    claim_tokens = [
        tok for tok in _WORD_TOKEN_RE.findall(norm_claim) if tok not in _PROVENANCE_STOPWORDS
    ]
    if not claim_tokens:
        return norm_claim in source_corpus
    corpus_tokens = set(_WORD_TOKEN_RE.findall(source_corpus))
    matched = sum(1 for tok in claim_tokens if tok in corpus_tokens)
    return matched >= max(1, (len(claim_tokens) + 1) // 2)


def _reject_provenance(message: str) -> NoReturn:
    raise AppError(
        code="OUTPUT_SCHEMA_INVALID",
        message=message,
        status_code=422,
    )


def _validate_draft_provenance(
    draft: MeetingMinutesDraftContent,
    valid_sources: Sequence[DocumentSource],
) -> None:
    """Verify source IDs, excerpt grounding, and required provenance entries against bundle."""
    source_corpus_by_id: dict[UUID, str] = {
        src.id: _build_source_corpus(src) for src in valid_sources
    }

    for entry in draft.provenance:
        corpus = source_corpus_by_id.get(entry.source_id)
        if corpus is None:
            _reject_provenance(
                "Referensi provenance AI menunjuk sumber yang tidak valid untuk dokumen ini."
            )
        if not _is_excerpt_grounded(entry.excerpt, corpus):
            _reject_provenance(
                "Kutipan provenance AI tidak ditemukan pada teks sumber yang direferensikan."
            )

    entity_checks: list[tuple[str, UUID, str, str, str]] = [
        *[
            (
                item.statement,
                item.source_id,
                item.excerpt,
                "Referensi sumber opini AI tidak valid untuk dokumen ini.",
                "Opini AI tidak memiliki kutipan yang terverifikasi pada sumber.",
            )
            for item in draft.opinions
        ],
        *[
            (
                item.proposal,
                item.source_id,
                item.excerpt,
                "Referensi sumber usulan AI tidak valid untuk dokumen ini.",
                "Usulan AI tidak memiliki kutipan yang terverifikasi pada sumber.",
            )
            for item in draft.proposals
        ],
        *[
            (
                item.decision,
                item.source_id,
                item.excerpt,
                "Referensi sumber keputusan AI tidak valid untuk dokumen ini.",
                "Keputusan AI tidak memiliki kutipan yang terverifikasi pada sumber.",
            )
            for item in draft.decisions
        ],
        *[
            (
                item.task,
                item.source_id,
                item.excerpt,
                "Referensi sumber tindak lanjut AI tidak valid untuk dokumen ini.",
                "Tindak lanjut AI tidak memiliki kutipan yang terverifikasi pada sumber.",
            )
            for item in draft.action_items
        ],
    ]
    for claim_text, source_id, excerpt, invalid_ref_msg, ungrounded_msg in entity_checks:
        corpus = source_corpus_by_id.get(source_id)
        if corpus is None:
            _reject_provenance(invalid_ref_msg)
        if not _is_excerpt_grounded(excerpt, corpus) or not _is_claim_grounded(
            claim_text, corpus, excerpt
        ):
            _reject_provenance(ungrounded_msg)

    for conflict in draft.conflicts:
        if any(sid not in source_corpus_by_id for sid in conflict.source_ids):
            _reject_provenance("Referensi sumber konflik AI tidak valid untuk dokumen ini.")

    has_critical_items = any(
        (
            bool(draft.decisions),
            bool(draft.action_items),
            bool(draft.opinions),
            bool(draft.proposals),
            bool(draft.attendees),
            bool(draft.agenda_items),
            draft.meeting_title is not None,
            draft.meeting_date is not None,
        )
    )
    if has_critical_items and not draft.provenance:
        _reject_provenance(
            "Hasil ekstraksi AI wajib menyertakan daftar provenance yang terverifikasi."
        )

    prov_fields = {entry.field_path for entry in draft.provenance}
    if draft.decisions and not any(
        fp == "decisions" or fp.startswith("decisions") for fp in prov_fields
    ):
        _reject_provenance("Keputusan hasil AI wajib memiliki entri provenance untuk 'decisions'.")
    if draft.action_items and not any(
        fp == "action_items" or fp.startswith("action_items") for fp in prov_fields
    ):
        _reject_provenance(
            "Tindak lanjut hasil AI wajib memiliki entri provenance untuk 'action_items'."
        )
    if draft.opinions and not any(
        fp == "opinions" or fp.startswith("opinions") for fp in prov_fields
    ):
        _reject_provenance("Opini hasil AI wajib memiliki entri provenance untuk 'opinions'.")
    if draft.proposals and not any(
        fp == "proposals" or fp.startswith("proposals") for fp in prov_fields
    ):
        _reject_provenance("Usulan hasil AI wajib memiliki entri provenance untuk 'proposals'.")


def _to_usage_response(event: UsageEvent) -> UsageEventResponse:
    return UsageEventResponse(
        id=event.id,
        workspace_id=event.workspace_id,
        user_id=event.user_id,
        document_id=event.document_id,
        job_id=event.job_id,
        provider=event.provider,
        model=event.model,
        workflow_key=event.workflow_key,
        input_tokens=event.input_tokens,
        output_tokens=event.output_tokens,
        estimated_cost_minor_units=event.estimated_cost_minor_units,
        duration_ms=event.duration_ms,
        status=cast(Literal["completed", "failed"], event.status),
        created_at=ensure_utc(event.created_at),
    )


class DbJobLivenessChecker:
    """Authoritative PostgreSQL liveness check used during credit reservation reconciliation."""

    async def is_job_active(self, session: AsyncSession, job_id: UUID) -> bool:
        """Return True iff the job (and paired pipeline stage) can still complete."""
        job = await session.scalar(
            select(Job).where(Job.id == job_id).execution_options(populate_existing=True)
        )
        if job is None or job.status not in ACTIVE_JOB_STATUSES:
            return False
        if job.job_type == "ai_generation" and job.source_bundle_id is not None:
            norm_job = await session.scalar(
                select(Job)
                .where(
                    Job.document_id == job.document_id,
                    Job.source_bundle_id == job.source_bundle_id,
                    Job.job_type == "normalize",
                )
                .execution_options(populate_existing=True)
            )
            if norm_job is not None and norm_job.status in ("failed", "cancelled"):
                return False
        return True


class _SessionDirectWorkflowBridge:
    """In-process DirectWorkflowBridge avoiding loopback ASGITransport inside sweepers."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        replay_guard: InMemoryReplayGuard,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._replay_guard = replay_guard

    async def fetch_source_bundle(
        self,
        *,
        source_bundle_id: UUID,
        job_id: UUID,
    ) -> SourceBundleResponse:
        async with self._session_factory() as session:
            svc = InternalWorkflowService(
                session=session,
                settings=self._settings,
                replay_guard=self._replay_guard,
                session_factory=self._session_factory,
            )
            return await svc.get_source_bundle_direct(
                source_bundle_id=source_bundle_id,
                job_id=job_id,
            )

    async def deliver_workflow_callback(
        self,
        *,
        payload: WorkflowCallbackRequest,
        request_nonce: str,
    ) -> None:
        async with self._session_factory() as session:
            svc = InternalWorkflowService(
                session=session,
                settings=self._settings,
                replay_guard=self._replay_guard,
                session_factory=self._session_factory,
            )
            await svc.apply_workflow_callback_payload(
                payload=payload,
                event_id=request_nonce,
            )

    async def renew_lease(
        self,
        *,
        job_id: UUID,
        attempt_number: int,
        external_execution_id: str,
    ) -> bool:
        async with self._session_factory() as session:
            svc = InternalWorkflowService(
                session=session,
                settings=self._settings,
                replay_guard=self._replay_guard,
                session_factory=self._session_factory,
            )
            try:
                await svc.renew_job_lease_direct(
                    job_id=job_id,
                    attempt_number=attempt_number,
                    external_execution_id=external_execution_id,
                )
                return True
            except AppError as exc:
                if exc.code in ("INVALID_JOB_STATE", "NOT_FOUND"):
                    return False
                raise


class InternalWorkflowService:
    """FastAPI authoritative handler for signed internal endpoints and telemetry."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        settings: Settings,
        replay_guard: InMemoryReplayGuard,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._replay_guard = replay_guard
        self._session_factory = session_factory

    def _verify_signed_headers(
        self,
        *,
        method: str,
        canonical_path: str,
        raw_body: bytes,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
        use_replay_guard: bool,
    ) -> tuple[int, str]:
        if len(raw_body) > self._settings.max_callback_payload_bytes:
            raise AppError(
                code="VALIDATION_ERROR",
                message="Ukuran payload internal melebihi batas maksimum.",
                status_code=413,
            )
        if not timestamp_header or not event_id_header or not signature_header:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Header autentikasi internal tidak lengkap.",
                status_code=401,
            )
        try:
            ts = int(timestamp_header.strip())
        except ValueError as exc:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Timestamp internal tidak valid.",
                status_code=401,
            ) from exc

        cleaned_event_id = event_id_header.strip()
        try:
            verify_internal_hmac(
                secret=self._settings.internal_hmac_secret,
                provided_signature=signature_header,
                timestamp=ts,
                event_id=cleaned_event_id,
                method=method,
                canonical_path=canonical_path,
                raw_body=raw_body,
                tolerance_seconds=self._settings.internal_hmac_timestamp_tolerance_seconds,
                replay_guard=self._replay_guard if use_replay_guard else None,
            )
        except InternalAuthError as exc:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Autentikasi HMAC internal gagal atau kedaluwarsa.",
                status_code=401,
            ) from exc

        return ts, cleaned_event_id

    async def _verify_signed_headers_async(
        self,
        *,
        method: str,
        canonical_path: str,
        raw_body: bytes,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
    ) -> tuple[int, str]:
        """Verify HMAC signature/timestamp and atomically record request nonce in DB (C1)."""
        ts, cleaned_event_id = self._verify_signed_headers(
            method=method,
            canonical_path=canonical_path,
            raw_body=raw_body,
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
            use_replay_guard=False,
        )
        now = datetime.now(UTC)
        expires_at = now + timedelta(
            seconds=self._settings.internal_hmac_timestamp_tolerance_seconds + 60
        )

        async def _claim_nonce(target_session: AsyncSession) -> str | None:
            dialect_name = target_session.get_bind().dialect.name
            values = {
                "nonce": cleaned_event_id,
                "canonical_path": canonical_path,
                "expires_at": expires_at,
                "created_at": now,
            }
            if dialect_name == "postgresql":
                stmt = (
                    pg_insert(InternalRequestNonce)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=[InternalRequestNonce.nonce])
                    .returning(InternalRequestNonce.nonce)
                )
            elif dialect_name == "sqlite":
                stmt = (
                    sqlite_insert(InternalRequestNonce)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=[InternalRequestNonce.nonce])
                    .returning(InternalRequestNonce.nonce)
                )
            else:
                stmt = (
                    sqlite_insert(InternalRequestNonce)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=[InternalRequestNonce.nonce])
                    .returning(InternalRequestNonce.nonce)
                )
            inserted = await target_session.scalar(stmt)
            await target_session.commit()
            return inserted

        if self._session_factory is not None:
            async with self._session_factory() as nonce_session:
                inserted_nonce = await _claim_nonce(nonce_session)
        else:
            inserted_nonce = await _claim_nonce(self._session)

        if inserted_nonce is None:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Autentikasi HMAC internal gagal atau kedaluwarsa.",
                status_code=401,
            )
        return ts, cleaned_event_id

    async def get_source_bundle(
        self,
        *,
        source_bundle_id: UUID,
        canonical_path: str,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
        job_id_header: str | None = None,
    ) -> SourceBundleResponse:
        """Serve workspace-bound normalized sources to orchestrators after signed verification."""
        await self._verify_signed_headers_async(
            method="GET",
            canonical_path=canonical_path,
            raw_body=b"",
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
        )

        expected_job_id: UUID | None = None
        if job_id_header is not None:
            try:
                expected_job_id = UUID(job_id_header.strip())
            except ValueError as exc:
                raise AppError(
                    code="CALLBACK_INVALID",
                    message="Identitas job internal tidak valid.",
                    status_code=403,
                ) from exc

        return await self.get_source_bundle_direct(
            source_bundle_id=source_bundle_id,
            job_id=expected_job_id,
        )

    async def get_source_bundle_direct(
        self,
        *,
        source_bundle_id: UUID,
        job_id: UUID | None = None,
    ) -> SourceBundleResponse:
        """Load validated normalized source bundle without HTTP loopback overhead."""
        ai_job = await self._session.scalar(
            select(Job).where(
                Job.source_bundle_id == source_bundle_id,
                Job.job_type == "ai_generation",
            )
        )
        if ai_job is None:
            raise AppError(
                code="NOT_FOUND",
                message="Bundel sumber dokumen tidak ditemukan.",
                status_code=404,
            )

        if job_id is not None and job_id != ai_job.id:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Bundel sumber tidak sesuai dengan identitas job.",
                status_code=403,
            )

        if ai_job.status not in ACTIVE_JOB_STATUSES:
            raise AppError(
                code="INVALID_JOB_STATE",
                message="Job AI untuk bundel sumber ini tidak lagi aktif.",
                status_code=409,
            )

        expires_at = ensure_utc(ai_job.created_at) + timedelta(
            seconds=self._settings.source_bundle_ttl_seconds
        )
        if datetime.now(UTC) > expires_at:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Tautan pengambilan bundel sumber telah kedaluwarsa.",
                status_code=410,
            )

        norm_job = await self._session.scalar(
            select(Job).where(
                Job.source_bundle_id == source_bundle_id,
                Job.job_type == "normalize",
            )
        )
        if norm_job is not None and norm_job.status != "completed":
            raise AppError(
                code="INVALID_JOB_STATE",
                message="Normalisasi file sumber untuk bundel ini belum selesai.",
                status_code=409,
            )

        document = await self._session.scalar(
            select(Document).where(
                Document.id == ai_job.document_id,
                Document.workspace_id == ai_job.workspace_id,
                Document.deleted_at.is_(None),
            )
        )
        if document is None:
            raise AppError(
                code="NOT_FOUND",
                message="Dokumen terkait bundel sumber tidak ditemukan.",
                status_code=404,
            )

        sources = (
            await self._session.scalars(
                select(DocumentSource)
                .where(
                    DocumentSource.workspace_id == ai_job.workspace_id,
                    DocumentSource.document_id == ai_job.document_id,
                    DocumentSource.source_bundle_id == source_bundle_id,
                    DocumentSource.validation_status == "valid",
                )
                .order_by(DocumentSource.created_at.asc(), DocumentSource.id.asc())
            )
        ).all()
        if not sources:
            raise AppError(
                code="NOT_FOUND",
                message="Tidak ada sumber valid pada bundel dokumen ini.",
                status_code=404,
            )

        return SourceBundleResponse(
            source_bundle_id=source_bundle_id,
            workspace_id=ai_job.workspace_id,
            document_id=document.id,
            job_id=ai_job.id,
            document_type=cast(DocumentType, document.document_type),
            title=document.title,
            expires_at=expires_at,
            sources=[
                SourceBundleItem(
                    source_id=src.id,
                    source_type=cast(SourceType, src.source_type),
                    source_name=src.source_name,
                    content_hash=src.content_hash,
                    normalized_text=src.extracted_text_reference or "",
                    metadata=dict(src.metadata_json),
                )
                for src in sources
            ],
        )

    async def _next_attempt_number(self, job_id: UUID) -> int:
        max_num = await self._session.scalar(
            select(func.max(JobAttempt.attempt_number)).where(JobAttempt.job_id == job_id)
        )
        return int(max_num or 0) + 1

    async def is_normalize_job(self, *, job_id: UUID) -> bool:
        """Return True iff the given job_id is an M6 normalize job."""
        job_type = await self._session.scalar(
            select(Job.job_type).where(Job.id == job_id).execution_options(populate_existing=True)
        )
        return job_type == "normalize"

    @staticmethod
    def _worker_canonical_hash(payload: WorkerCallbackRequest) -> str:
        canonical_body: dict[str, object] = {
            "job_id": str(payload.job_id),
            "job_type": payload.job_type,
            "event_type": payload.event_type,
            "attempt_number": payload.attempt_number,
            "external_execution_id": payload.external_execution_id,
            "normalized_sources": [
                item.model_dump(mode="json") for item in payload.normalized_sources
            ],
            "output_object_key": payload.output_object_key,
            "error_code": payload.error_code,
            "safe_error_message": payload.safe_error_message,
        }
        return compute_canonical_callback_hash(canonical_body)

    @staticmethod
    def _workflow_canonical_hash(payload: WorkflowCallbackRequest) -> str:
        canonical_body: dict[str, object] = {
            "job_id": str(payload.job_id),
            "workflow_key": payload.workflow_key,
            "workflow_version": payload.workflow_version,
            "document_type": payload.document_type,
            "event_type": payload.event_type,
            "attempt_number": payload.attempt_number,
            "external_execution_id": payload.external_execution_id,
            "result": (
                payload.result.model_dump(mode="json") if payload.result is not None else None
            ),
            "error_code": payload.error_code,
            "safe_error_message": payload.safe_error_message,
        }
        return compute_canonical_callback_hash(canonical_body)

    async def _record_rejected_callback_and_raise(
        self,
        *,
        job_id: UUID,
        event_id: str,
        outcome_id: str | None,
        attempt_number: int | None,
        source_service: Literal["worker", "workflow"],
        event_type: Literal["completed", "failed"],
        payload_hash: str,
        now: datetime,
        error_code: str,
        message: str,
        status_code: int,
    ) -> NoReturn:
        await self._session.rollback()
        self._session.add(
            WorkflowCallbackEvent(
                job_id=job_id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=attempt_number,
                source_service=source_service,
                event_type=event_type,
                received_at=now,
                signature_valid=True,
                payload_hash=payload_hash,
                processed_at=now,
                result_status="rejected",
            )
        )
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise AppError(
                code="CALLBACK_INVALID",
                message="Replay event_id callback ditolak.",
                status_code=409,
            ) from exc
        raise AppError(
            code=error_code,
            message=message,
            status_code=status_code,
        )

    async def _upsert_attempt_record(
        self,
        *,
        job: Job,
        attempt_number: int,
        status: Literal["queued", "running", "completed", "failed"],
        provider_execution_id: str | None,
        now: datetime,
        error_code: str | None = None,
        safe_metadata: dict[str, object] | None = None,
    ) -> JobAttempt:
        existing = await self._session.scalar(
            select(JobAttempt)
            .where(
                JobAttempt.job_id == job.id,
                JobAttempt.attempt_number == attempt_number,
            )
            .execution_options(populate_existing=True)
        )
        if existing is not None:
            existing.status = status
            if provider_execution_id and not existing.provider_execution_id:
                existing.provider_execution_id = provider_execution_id
            if status in ("completed", "failed"):
                existing.completed_at = now
            if error_code is not None:
                existing.error_code = error_code[:64]
            if safe_metadata:
                existing.safe_metadata = {**existing.safe_metadata, **safe_metadata}
            return existing

        attempt = JobAttempt(
            job_id=job.id,
            attempt_number=attempt_number,
            provider_execution_id=provider_execution_id,
            status=status,
            started_at=now,
            completed_at=now if status in ("completed", "failed") else None,
            error_code=error_code[:64] if error_code else None,
            safe_metadata=safe_metadata or {},
        )
        self._session.add(attempt)
        return attempt

    async def _classify_callback_gate(
        self,
        *,
        job: Job,
        outcome_id: str,
        payload_hash: str,
        incoming_attempt: int | None,
        incoming_exec_id: str | None,
        event_type: Literal["completed", "failed"],
    ) -> Literal[
        "active",
        "duplicate_outcome",
        "superseded_failed",
        "reject_superseded_completed",
        "reject_invalid_state",
        "conflict_outcome",
    ]:
        prior_outcomes = (
            await self._session.scalars(
                select(WorkflowCallbackEvent).where(
                    WorkflowCallbackEvent.job_id == job.id,
                    WorkflowCallbackEvent.outcome_id == outcome_id,
                )
            )
        ).all()
        for prior in prior_outcomes:
            if prior.result_status in ("processed", "ignored_duplicate") and (
                prior.payload_hash != payload_hash
            ):
                return "conflict_outcome"
        if any(prior.result_status == "processed" for prior in prior_outcomes):
            return "duplicate_outcome"

        if job.status in ("completed", "failed", "cancelled"):
            if job.status == "completed" and event_type == "completed":
                if (
                    incoming_attempt is not None
                    and job.attempt_count > 0
                    and incoming_attempt != job.attempt_count
                ):
                    return "reject_superseded_completed"
                if (
                    incoming_exec_id
                    and job.external_execution_id
                    and incoming_exec_id != job.external_execution_id
                ):
                    return "reject_superseded_completed"
                return "duplicate_outcome"

            if (
                event_type == "failed"
                and incoming_attempt is not None
                and incoming_attempt < job.attempt_count
            ):
                return "superseded_failed"
            return "reject_invalid_state"

        if job.status == "queued":
            if job.attempt_count == 0:
                if incoming_attempt is not None and incoming_attempt != 1:
                    return "reject_invalid_state"
                return "active"
            if incoming_attempt is not None and incoming_attempt > job.attempt_count:
                return "reject_invalid_state"
            if event_type == "failed":
                return "superseded_failed"
            return "reject_superseded_completed"

        # job.status in ("running", "validating")
        if incoming_attempt is not None:
            if job.attempt_count == 0:
                if incoming_attempt != 1:
                    return "reject_invalid_state"
            elif incoming_attempt < job.attempt_count:
                return (
                    "superseded_failed"
                    if event_type == "failed"
                    else "reject_superseded_completed"
                )
            elif incoming_attempt > job.attempt_count:
                return "reject_invalid_state"

        if (
            incoming_exec_id
            and job.external_execution_id
            and incoming_exec_id != job.external_execution_id
        ):
            return "superseded_failed" if event_type == "failed" else "reject_superseded_completed"

        return "active"

    async def handle_worker_callback(
        self,
        *,
        raw_body: bytes,
        canonical_path: str,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
        storage: ObjectStorageService | None = None,
    ) -> InternalCallbackAckResponse:
        """Process signed Python Worker normalize or docx_render callbacks atomically."""
        if len(raw_body) > self._settings.max_callback_payload_bytes:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Ukuran payload callback melebihi batas aman.",
                status_code=413,
            )

        _, event_id = self._verify_signed_headers(
            method="POST",
            canonical_path=canonical_path,
            raw_body=raw_body,
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
            use_replay_guard=False,
        )
        try:
            payload = WorkerCallbackRequest.model_validate_json(raw_body)
        except (ValidationError, ValueError) as exc:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Payload callback worker tidak valid.",
                status_code=422,
            ) from exc

        return await self.apply_worker_callback_payload(
            payload=payload,
            event_id=event_id,
            storage=storage,
        )

    async def apply_worker_callback_payload(
        self,
        *,
        payload: WorkerCallbackRequest,
        event_id: str,
        storage: ObjectStorageService | None = None,
    ) -> InternalCallbackAckResponse:
        """Apply validated Worker callback under canonical row locks and attempt-scoped gates."""
        payload_hash = self._worker_canonical_hash(payload)
        existing_evt = await self._session.scalar(
            select(WorkflowCallbackEvent).where(WorkflowCallbackEvent.event_id == event_id)
        )
        if existing_evt is not None:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Replay event_id callback worker ditolak.",
                status_code=409,
            )

        pre_job_meta = (
            await self._session.execute(
                select(Job.document_id, Job.target_document_version_id).where(
                    Job.id == payload.job_id
                )
            )
        ).first()
        if pre_job_meta is None:
            raise AppError(code="NOT_FOUND", message="Job worker tidak ditemukan.", status_code=404)
        pre_doc_id, pre_target_version_id = pre_job_meta

        # Canonical lock #1: Document
        document = await self._session.scalar(
            select(Document)
            .where(Document.id == pre_doc_id, Document.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if document is None:
            raise AppError(code="NOT_FOUND", message="Dokumen tidak ditemukan.", status_code=404)

        # Canonical lock #2: DocumentVersion (when present)
        target_version_lookup_id = (
            pre_target_version_id or document.approved_version_id or document.current_version_id
        )
        locked_version: DocumentVersion | None = None
        if target_version_lookup_id is not None:
            locked_version = await self._session.scalar(
                select(DocumentVersion)
                .where(
                    DocumentVersion.id == target_version_lookup_id,
                    DocumentVersion.document_id == document.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )

        # Canonical lock #3: Job
        job = await self._session.scalar(
            select(Job)
            .where(Job.id == payload.job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None:
            raise AppError(code="NOT_FOUND", message="Job worker tidak ditemukan.", status_code=404)

        now = datetime.now(UTC)
        resolved_attempt = (
            payload.attempt_number
            if payload.attempt_number is not None
            else (job.attempt_count if job.attempt_count > 0 else 1)
        )
        exec_for_outcome = payload.external_execution_id or (
            job.external_execution_id if resolved_attempt == job.attempt_count else None
        )
        outcome_id = payload.outcome_id or build_deterministic_outcome_id(
            source_service="worker",
            job_id=job.id,
            attempt_number=resolved_attempt,
            external_execution_id=exec_for_outcome,
            event_type=payload.event_type,
        )

        if job.job_type != payload.job_type:
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="worker",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="INVALID_JOB_STATE",
                message="Tipe job callback worker tidak sesuai.",
                status_code=409,
            )

        gate = await self._classify_callback_gate(
            job=job,
            outcome_id=outcome_id,
            payload_hash=payload_hash,
            incoming_attempt=payload.attempt_number,
            incoming_exec_id=payload.external_execution_id,
            event_type=payload.event_type,
        )
        if gate == "conflict_outcome":
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="worker",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="CALLBACK_INVALID",
                message="Payload callback berbeda untuk outcome_id yang sama.",
                status_code=409,
            )

        if gate == "reject_superseded_completed":
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="worker",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="INVALID_JOB_STATE",
                message="Callback selesai dari percobaan job kedaluwarsa ditolak.",
                status_code=409,
            )

        if gate == "reject_invalid_state":
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="worker",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="INVALID_JOB_STATE",
                message="Job worker sudah berada pada status terminal berbeda.",
                status_code=409,
            )

        if (
            gate == "duplicate_outcome"
            and job.job_type == "docx_render"
            and (
                document.approved_version_id != job.target_document_version_id
                or document.selected_template_version_id != job.target_template_version_id
            )
        ):
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="worker",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="INVALID_JOB_STATE",
                message=(
                    "Callback render DOCX tidak lagi cocok dengan versi atau templat "
                    "dokumen saat ini."
                ),
                status_code=409,
            )

        if gate in ("duplicate_outcome", "superseded_failed"):
            self._session.add(
                WorkflowCallbackEvent(
                    job_id=job.id,
                    event_id=event_id,
                    outcome_id=outcome_id,
                    attempt_number=resolved_attempt,
                    source_service="worker",
                    event_type=payload.event_type,
                    received_at=now,
                    signature_valid=True,
                    payload_hash=payload_hash,
                    processed_at=now,
                    result_status="ignored_duplicate",
                )
            )
            try:
                await self._session.commit()
            except IntegrityError as exc:
                await self._session.rollback()
                raise AppError(
                    code="CALLBACK_INVALID",
                    message="Replay event_id callback worker ditolak.",
                    status_code=409,
                ) from exc
            return InternalCallbackAckResponse(
                event_id=event_id,
                outcome_id=outcome_id,
                job_id=job.id,
                job_status=cast(JobStatus, job.status),
                document_status=cast(DocumentStatus, document.status),
                result_status="ignored_duplicate",
            )

        # Active attempt processing
        if job.attempt_count == 0:
            job.attempt_count = 1
        attempt_num = max(1, resolved_attempt)

        if job.job_type == "docx_render":
            if (
                job.target_document_version_id is None
                or job.target_template_version_id is None
                or job.expected_output_object_key is None
                or document.status != "rendering"
                or document.approved_version_id is None
                or document.current_version_id is None
                or document.approved_version_id != document.current_version_id
                or document.approved_version_id != job.target_document_version_id
                or locked_version is None
                or locked_version.id != job.target_document_version_id
                or locked_version.approval_status != "approved"
                or document.selected_template_version_id != job.target_template_version_id
            ):
                await self._record_rejected_callback_and_raise(
                    job_id=job.id,
                    event_id=event_id,
                    outcome_id=outcome_id,
                    attempt_number=attempt_num,
                    source_service="worker",
                    event_type=payload.event_type,
                    payload_hash=payload_hash,
                    now=now,
                    error_code="INVALID_JOB_STATE",
                    message=(
                        "Callback render DOCX ditolak karena versi disetujui, status dokumen, "
                        "atau templat terpilih telah berubah."
                    ),
                    status_code=409,
                )

            if payload.event_type == "completed":
                if storage is None:
                    raise AppError(
                        code="INTERNAL_ERROR",
                        message="Adapter penyimpanan tidak tersedia untuk verifikasi artefak.",
                        status_code=500,
                    )
                if (
                    not payload.output_object_key
                    or payload.output_object_key != job.expected_output_object_key
                ):
                    await self._record_rejected_callback_and_raise(
                        job_id=job.id,
                        event_id=event_id,
                        outcome_id=outcome_id,
                        attempt_number=attempt_num,
                        source_service="worker",
                        event_type=payload.event_type,
                        payload_hash=payload_hash,
                        now=now,
                        error_code="CALLBACK_INVALID",
                        message="output_object_key pada callback render tidak cocok dengan job.",
                        status_code=422,
                    )
                storage.verify_artifact_key(
                    object_key=job.expected_output_object_key,
                    workspace_id=job.workspace_id,
                    document_id=document.id,
                    job_id=job.id,
                )
                stored_artifact = storage.get_object(object_key=job.expected_output_object_key)
                if (
                    stored_artifact is None
                    or len(stored_artifact.content) == 0
                    or not stored_artifact.content.startswith(b"PK\x03\x04")
                    or normalize_content_type(stored_artifact.content_type) != DOCX_CONTENT_TYPE
                ):
                    await self._record_rejected_callback_and_raise(
                        job_id=job.id,
                        event_id=event_id,
                        outcome_id=outcome_id,
                        attempt_number=attempt_num,
                        source_service="worker",
                        event_type=payload.event_type,
                        payload_hash=payload_hash,
                        now=now,
                        error_code="CALLBACK_INVALID",
                        message=(
                            "Berkas artefak DOCX tidak ditemukan atau tidak valid di penyimpanan."
                        ),
                        status_code=422,
                    )

                sha256_hash = hashlib.sha256(stored_artifact.content).hexdigest()
                size_bytes = len(stored_artifact.content)
                artifact_filename = build_artifact_filename(
                    document.title,
                    locked_version.version_number,
                )
                artifact = DocumentArtifact(
                    workspace_id=document.workspace_id,
                    document_id=document.id,
                    document_version_id=locked_version.id,
                    template_version_id=job.target_template_version_id,
                    job_id=job.id,
                    storage_object_key=job.expected_output_object_key,
                    filename=artifact_filename,
                    content_type=DOCX_CONTENT_TYPE,
                    content_hash=sha256_hash,
                    size_bytes=size_bytes,
                    created_by_user_id=(
                        locked_version.approved_by_user_id or document.created_by_user_id
                    ),
                    created_at=now,
                )
                self._session.add(artifact)
                await self._session.flush()

                document.status = "completed"
                document.updated_at = now
                job.status = "completed"
                job.started_at = job.started_at or now
                job.completed_at = now
                job.next_retry_at = None
                job.lease_expires_at = None
                job.error_code = None
                job.safe_error_message = None
                job.external_execution_id = (
                    payload.external_execution_id or job.external_execution_id
                )

                await self._upsert_attempt_record(
                    job=job,
                    attempt_number=attempt_num,
                    status="completed",
                    provider_execution_id=payload.external_execution_id,
                    now=now,
                    safe_metadata={"job_type": "docx_render", "size_bytes": size_bytes},
                )
                self._session.add(
                    WorkflowCallbackEvent(
                        job_id=job.id,
                        event_id=event_id,
                        outcome_id=outcome_id,
                        attempt_number=attempt_num,
                        source_service="worker",
                        event_type="completed",
                        received_at=now,
                        signature_valid=True,
                        payload_hash=payload_hash,
                        processed_at=now,
                        result_status="processed",
                    )
                )
                record_workspace_audit(
                    self._session,
                    workspace_id=document.workspace_id,
                    actor_user_id=None,
                    action="documents.rendered",
                    resource_type="document_artifact",
                    resource_id=str(artifact.id),
                    metadata={
                        "document_id": str(document.id),
                        "document_version_id": str(locked_version.id),
                        "template_version_id": str(job.target_template_version_id),
                        "size_bytes": size_bytes,
                    },
                )
                try:
                    await self._session.commit()
                except IntegrityError as exc:
                    await self._session.rollback()
                    raise AppError(
                        code="CALLBACK_INVALID",
                        message="Replay event_id atau duplikasi artefak render ditolak.",
                        status_code=409,
                    ) from exc
                return InternalCallbackAckResponse(
                    event_id=event_id,
                    outcome_id=outcome_id,
                    job_id=job.id,
                    job_status="completed",
                    document_status="completed",
                    result_status="processed",
                )

            cb_evt = WorkflowCallbackEvent(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=attempt_num,
                source_service="worker",
                event_type="failed",
                received_at=now,
                signature_valid=True,
                payload_hash=payload_hash,
                processed_at=now,
                result_status="processed",
            )
            self._session.add(cb_evt)
            err_code = payload.error_code or "RENDER_FAILED"
            safe_msg = (
                payload.safe_error_message or "Rendering DOCX gagal dijalankan oleh worker."
            )
            job.external_execution_id = payload.external_execution_id or job.external_execution_id
            final_job_status, final_doc_status, _, _ = await self._resolve_job_failure_locked(
                job=job,
                document=document,
                error_code=err_code,
                safe_message=safe_msg,
                attempt_number=attempt_num,
                provider_execution_id=payload.external_execution_id,
                now=now,
                stage="worker_callback",
            )
            return InternalCallbackAckResponse(
                event_id=event_id,
                outcome_id=outcome_id,
                job_id=job.id,
                job_status=final_job_status,
                document_status=final_doc_status,
                result_status="processed",
            )

        if payload.event_type == "completed":
            if job.job_type == "normalize":
                doc_sources = (
                    await self._session.scalars(
                        select(DocumentSource).where(
                            DocumentSource.workspace_id == job.workspace_id,
                            DocumentSource.document_id == document.id,
                            DocumentSource.validation_status == "valid",
                        )
                    )
                ).all()
                sources_by_id = {src.id: src for src in doc_sources}
                for item in payload.normalized_sources:
                    target_src = sources_by_id.get(item.source_id)
                    if target_src is None:
                        await self._record_rejected_callback_and_raise(
                            job_id=job.id,
                            event_id=event_id,
                            outcome_id=outcome_id,
                            attempt_number=attempt_num,
                            source_service="worker",
                            event_type=payload.event_type,
                            payload_hash=payload_hash,
                            now=now,
                            error_code="CALLBACK_INVALID",
                            message="source_id pada callback worker tidak cocok dengan dokumen.",
                            status_code=422,
                        )
                    target_src.extracted_text_reference = item.normalized_text[:200_000]
                    target_src.metadata_json = {**target_src.metadata_json, **item.metadata}
            else:
                document.status = "completed"
                document.updated_at = now

            job.status = "completed"
            job.started_at = job.started_at or now
            job.completed_at = now
            job.next_retry_at = None
            job.lease_expires_at = None
            job.error_code = None
            job.safe_error_message = None
            job.external_execution_id = payload.external_execution_id or job.external_execution_id

            await self._upsert_attempt_record(
                job=job,
                attempt_number=attempt_num,
                status="completed",
                provider_execution_id=payload.external_execution_id,
                now=now,
                safe_metadata={"job_type": job.job_type},
            )
            self._session.add(
                WorkflowCallbackEvent(
                    job_id=job.id,
                    event_id=event_id,
                    outcome_id=outcome_id,
                    attempt_number=attempt_num,
                    source_service="worker",
                    event_type="completed",
                    received_at=now,
                    signature_valid=True,
                    payload_hash=payload_hash,
                    processed_at=now,
                    result_status="processed",
                )
            )
            try:
                await self._session.commit()
            except IntegrityError as exc:
                await self._session.rollback()
                raise AppError(
                    code="CALLBACK_INVALID",
                    message="Replay event_id callback worker ditolak.",
                    status_code=409,
                ) from exc
            return InternalCallbackAckResponse(
                event_id=event_id,
                outcome_id=outcome_id,
                job_id=job.id,
                job_status="completed",
                document_status=cast(DocumentStatus, document.status),
                result_status="processed",
            )

        # Worker normalize failed path -> route through unified transient/permanent retry policy
        self._session.add(
            WorkflowCallbackEvent(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=attempt_num,
                source_service="worker",
                event_type="failed",
                received_at=now,
                signature_valid=True,
                payload_hash=payload_hash,
                processed_at=now,
                result_status="processed",
            )
        )
        err_code = payload.error_code or "WORKER_FAILED"
        safe_msg = payload.safe_error_message or "Pemrosesan worker gagal."
        job.external_execution_id = payload.external_execution_id or job.external_execution_id
        final_job_status, final_doc_status, _, _ = await self._resolve_job_failure_locked(
            job=job,
            document=document,
            error_code=err_code,
            safe_message=safe_msg,
            attempt_number=attempt_num,
            provider_execution_id=payload.external_execution_id,
            now=now,
            stage="worker_callback",
        )
        return InternalCallbackAckResponse(
            event_id=event_id,
            outcome_id=outcome_id,
            job_id=job.id,
            job_status=final_job_status,
            document_status=final_doc_status,
            result_status="processed",
        )

    async def handle_workflow_callback(
        self,
        *,
        raw_body: bytes,
        canonical_path: str,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
    ) -> InternalCallbackAckResponse:
        """Validate AI workflow callback, persist draft version, commit credits, record usage."""
        _, event_id = self._verify_signed_headers(
            method="POST",
            canonical_path=canonical_path,
            raw_body=raw_body,
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
            use_replay_guard=False,
        )
        try:
            payload = WorkflowCallbackRequest.model_validate_json(raw_body)
        except (ValidationError, ValueError) as exc:
            raise AppError(
                code="OUTPUT_SCHEMA_INVALID",
                message="Skema hasil atau payload callback workflow AI tidak valid.",
                status_code=422,
            ) from exc

        return await self.apply_workflow_callback_payload(
            payload=payload,
            event_id=event_id,
        )

    async def apply_workflow_callback_payload(
        self,
        *,
        payload: WorkflowCallbackRequest,
        event_id: str,
    ) -> InternalCallbackAckResponse:
        """Apply validated AI workflow callback under canonical locks and retry/credit rules."""
        payload_hash = self._workflow_canonical_hash(payload)
        existing_evt = await self._session.scalar(
            select(WorkflowCallbackEvent).where(WorkflowCallbackEvent.event_id == event_id)
        )
        if existing_evt is not None:
            raise AppError(
                code="CALLBACK_INVALID",
                message="Replay event_id callback workflow ditolak.",
                status_code=409,
            )

        pre_doc_id = await self._session.scalar(
            select(Job.document_id).where(Job.id == payload.job_id)
        )
        if pre_doc_id is None:
            raise AppError(
                code="NOT_FOUND",
                message="Job workflow AI tidak ditemukan.",
                status_code=404,
            )

        # Canonical lock #1: Document
        document = await self._session.scalar(
            select(Document)
            .where(Document.id == pre_doc_id, Document.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if document is None:
            raise AppError(code="NOT_FOUND", message="Dokumen tidak ditemukan.", status_code=404)

        # Canonical lock #3: Job
        job = await self._session.scalar(
            select(Job)
            .where(Job.id == payload.job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None:
            raise AppError(
                code="NOT_FOUND",
                message="Job workflow AI tidak ditemukan.",
                status_code=404,
            )

        now = datetime.now(UTC)
        resolved_attempt = (
            payload.attempt_number
            if payload.attempt_number is not None
            else (job.attempt_count if job.attempt_count > 0 else 1)
        )
        exec_for_outcome = payload.external_execution_id or (
            job.external_execution_id if resolved_attempt == job.attempt_count else None
        )
        outcome_id = payload.outcome_id or build_deterministic_outcome_id(
            source_service="workflow",
            job_id=job.id,
            attempt_number=resolved_attempt,
            external_execution_id=exec_for_outcome,
            event_type=payload.event_type,
        )

        if job.job_type != "ai_generation":
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="workflow",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="INVALID_JOB_STATE",
                message="Callback workflow hanya berlaku untuk job ai_generation.",
                status_code=409,
            )

        gate = await self._classify_callback_gate(
            job=job,
            outcome_id=outcome_id,
            payload_hash=payload_hash,
            incoming_attempt=payload.attempt_number,
            incoming_exec_id=payload.external_execution_id,
            event_type=payload.event_type,
        )
        if gate == "conflict_outcome":
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="workflow",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="CALLBACK_INVALID",
                message="Payload callback berbeda untuk outcome_id yang sama.",
                status_code=409,
            )

        if gate == "reject_superseded_completed":
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="workflow",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="INVALID_JOB_STATE",
                message="Callback selesai dari percobaan AI kedaluwarsa ditolak.",
                status_code=409,
            )

        if gate == "reject_invalid_state":
            await self._record_rejected_callback_and_raise(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=resolved_attempt,
                source_service="workflow",
                event_type=payload.event_type,
                payload_hash=payload_hash,
                now=now,
                error_code="INVALID_JOB_STATE",
                message="Job AI sudah berada pada status terminal.",
                status_code=409,
            )

        if gate in ("duplicate_outcome", "superseded_failed"):
            self._session.add(
                WorkflowCallbackEvent(
                    job_id=job.id,
                    event_id=event_id,
                    outcome_id=outcome_id,
                    attempt_number=resolved_attempt,
                    source_service="workflow",
                    event_type=payload.event_type,
                    received_at=now,
                    signature_valid=True,
                    payload_hash=payload_hash,
                    processed_at=now,
                    result_status="ignored_duplicate",
                )
            )
            try:
                await self._session.commit()
            except IntegrityError as exc:
                await self._session.rollback()
                raise AppError(
                    code="CALLBACK_INVALID",
                    message="Replay event_id callback workflow ditolak.",
                    status_code=409,
                ) from exc
            return InternalCallbackAckResponse(
                event_id=event_id,
                outcome_id=outcome_id,
                job_id=job.id,
                job_status=cast(JobStatus, job.status),
                document_status=cast(DocumentStatus, document.status),
                result_status="ignored_duplicate",
            )

        if job.attempt_count == 0:
            job.attempt_count = 1
        attempt_num = max(1, resolved_attempt)
        usage_meta = payload.provider_metadata or ProviderUsageMetadata(
            provider=job.workflow_provider,
            model=self._settings.gemini_model,
        )

        if payload.event_type == "completed":
            if (
                payload.document_type != "meeting_minutes"
                or payload.document_type != document.document_type
                or payload.workflow_key not in _SUPPORTED_AI_WORKFLOW_KEYS
                or payload.result is None
            ):
                await self._record_rejected_callback_and_raise(
                    job_id=job.id,
                    event_id=event_id,
                    outcome_id=outcome_id,
                    attempt_number=attempt_num,
                    source_service="workflow",
                    event_type=payload.event_type,
                    payload_hash=payload_hash,
                    now=now,
                    error_code="OUTPUT_SCHEMA_INVALID",
                    message="Tipe dokumen atau workflow callback AI belum didukung.",
                    status_code=422,
                )

            if job.source_bundle_id is not None:
                pending_norm = await self._session.scalar(
                    select(Job).where(
                        Job.source_bundle_id == job.source_bundle_id,
                        Job.job_type == "normalize",
                    )
                )
                if pending_norm is not None and pending_norm.status != "completed":
                    await self._record_rejected_callback_and_raise(
                        job_id=job.id,
                        event_id=event_id,
                        outcome_id=outcome_id,
                        attempt_number=attempt_num,
                        source_service="workflow",
                        event_type=payload.event_type,
                        payload_hash=payload_hash,
                        now=now,
                        error_code="INVALID_JOB_STATE",
                        message="Callback AI diterima sebelum normalisasi selesai.",
                        status_code=409,
                    )

            valid_sources = (
                await self._session.scalars(
                    select(DocumentSource).where(
                        DocumentSource.workspace_id == document.workspace_id,
                        DocumentSource.document_id == document.id,
                        DocumentSource.source_bundle_id == job.source_bundle_id,
                        DocumentSource.validation_status == "valid",
                    )
                )
            ).all()
            try:
                _validate_draft_provenance(payload.result, valid_sources)
            except AppError as exc:
                await self._record_rejected_callback_and_raise(
                    job_id=job.id,
                    event_id=event_id,
                    outcome_id=outcome_id,
                    attempt_number=attempt_num,
                    source_service="workflow",
                    event_type=payload.event_type,
                    payload_hash=payload_hash,
                    now=now,
                    error_code=exc.code,
                    message=exc.message,
                    status_code=exc.status_code,
                )

            max_ver = await self._session.scalar(
                select(func.max(DocumentVersion.version_number)).where(
                    DocumentVersion.document_id == document.id
                )
            )
            next_ver = int(max_ver or 0) + 1
            structured_dict = cast(dict[str, object], payload.result.model_dump(mode="json"))

            new_version = DocumentVersion(
                document_id=document.id,
                version_number=next_ver,
                structured_content=structured_dict,
                content_hash=_hash_canonical_json(structured_dict),
                created_by_user_id=None,
                created_at=now,
                approval_status="pending",
            )
            self._session.add(new_version)
            await self._session.flush()

            document.current_version_id = new_version.id
            document.approved_version_id = None
            document.status = "review_required"
            document.updated_at = now

            job.status = "completed"
            job.started_at = job.started_at or now
            job.completed_at = now
            job.next_retry_at = None
            job.lease_expires_at = None
            job.error_code = None
            job.safe_error_message = None
            job.external_execution_id = payload.external_execution_id or job.external_execution_id

            await self._upsert_attempt_record(
                job=job,
                attempt_number=attempt_num,
                status="completed",
                provider_execution_id=payload.external_execution_id,
                now=now,
                safe_metadata={
                    "workflow_key": payload.workflow_key,
                    "version_number": next_ver,
                },
            )
            self._session.add(
                WorkflowCallbackEvent(
                    job_id=job.id,
                    event_id=event_id,
                    outcome_id=outcome_id,
                    attempt_number=attempt_num,
                    source_service="workflow",
                    event_type="completed",
                    received_at=now,
                    signature_valid=True,
                    payload_hash=payload_hash,
                    processed_at=now,
                    result_status="processed",
                )
            )
            self._session.add(
                UsageEvent(
                    workspace_id=document.workspace_id,
                    user_id=document.created_by_user_id,
                    document_id=document.id,
                    job_id=job.id,
                    provider=usage_meta.provider,
                    model=usage_meta.model,
                    workflow_key=payload.workflow_key,
                    input_tokens=usage_meta.input_tokens,
                    output_tokens=usage_meta.output_tokens,
                    estimated_cost_minor_units=usage_meta.estimated_cost_minor_units,
                    duration_ms=usage_meta.duration_ms,
                    status="completed",
                    created_at=now,
                )
            )
            record_workspace_audit(
                self._session,
                workspace_id=document.workspace_id,
                actor_user_id=None,
                action="documents.ai_draft_ready",
                resource_type="document",
                resource_id=str(document.id),
                metadata={"job_id": str(job.id), "version_number": next_ver},
            )

            reservation = await self._session.scalar(
                select(CreditReservation).where(
                    CreditReservation.workspace_id == document.workspace_id,
                    CreditReservation.job_id == job.id,
                    CreditReservation.status == "reserved",
                )
            )
            job_id_val = job.id
            ws_id_val = document.workspace_id
            try:
                await self._session.flush()
                if reservation is not None:
                    credit_svc = CreditService(session=self._session, settings=self._settings)
                    await credit_svc.commit_reservation(
                        workspace_id=ws_id_val,
                        reservation_id=reservation.id,
                        document_status="review_required",
                        actor_user_id=None,
                        commit=False,
                    )
                await self._session.commit()
            except IntegrityError as exc:
                await self._session.rollback()
                raise AppError(
                    code="CALLBACK_INVALID",
                    message="Replay event_id callback workflow ditolak.",
                    status_code=409,
                ) from exc

            return InternalCallbackAckResponse(
                event_id=event_id,
                outcome_id=outcome_id,
                job_id=job_id_val,
                job_status="completed",
                document_status="review_required",
                result_status="processed",
            )

        # Failed AI workflow callback path -> unified transient/permanent retry resolution
        self._session.add(
            WorkflowCallbackEvent(
                job_id=job.id,
                event_id=event_id,
                outcome_id=outcome_id,
                attempt_number=attempt_num,
                source_service="workflow",
                event_type="failed",
                received_at=now,
                signature_valid=True,
                payload_hash=payload_hash,
                processed_at=now,
                result_status="processed",
            )
        )
        self._session.add(
            UsageEvent(
                workspace_id=document.workspace_id,
                user_id=document.created_by_user_id,
                document_id=document.id,
                job_id=job.id,
                provider=usage_meta.provider,
                model=usage_meta.model,
                workflow_key=payload.workflow_key,
                input_tokens=usage_meta.input_tokens,
                output_tokens=usage_meta.output_tokens,
                estimated_cost_minor_units=usage_meta.estimated_cost_minor_units,
                duration_ms=usage_meta.duration_ms,
                status="failed",
                created_at=now,
            )
        )
        err_code = payload.error_code or "AI_PROVIDER_ERROR"
        safe_msg = payload.safe_error_message or "Pemrosesan AI gagal."
        job.external_execution_id = payload.external_execution_id or job.external_execution_id
        final_job_status, final_doc_status, _, _ = await self._resolve_job_failure_locked(
            job=job,
            document=document,
            error_code=err_code,
            safe_message=safe_msg,
            attempt_number=attempt_num,
            provider_execution_id=payload.external_execution_id,
            now=now,
            stage="workflow_callback",
        )
        return InternalCallbackAckResponse(
            event_id=event_id,
            outcome_id=outcome_id,
            job_id=job.id,
            job_status=final_job_status,
            document_status=final_doc_status,
            result_status="processed",
        )

    async def list_workspace_usage(
        self,
        actor: User,
        *,
        workspace_id: UUID,
        page: int = 1,
        page_size: int = 20,
    ) -> UsageListResponse:
        """List non-sensitive AI usage events for an authorized workspace member."""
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

        total = int(
            await self._session.scalar(
                select(func.count(UsageEvent.id)).where(UsageEvent.workspace_id == workspace_id)
            )
            or 0
        )
        offset = (page - 1) * page_size
        rows = (
            await self._session.scalars(
                select(UsageEvent)
                .where(UsageEvent.workspace_id == workspace_id)
                .order_by(UsageEvent.created_at.desc(), UsageEvent.id.desc())
                .offset(offset)
                .limit(page_size)
            )
        ).all()
        return UsageListResponse(
            items=[_to_usage_response(row) for row in rows],
            total=total,
            page=page,
            page_size=page_size,
        )

    async def get_workspace_usage_summary(
        self,
        actor: User,
        *,
        workspace_id: UUID,
    ) -> UsageSummaryResponse:
        """Aggregate non-sensitive AI usage counters for a workspace."""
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

        rows = (
            await self._session.scalars(
                select(UsageEvent).where(UsageEvent.workspace_id == workspace_id)
            )
        ).all()
        completed_count = sum(1 for r in rows if r.status == "completed")
        failed_count = sum(1 for r in rows if r.status == "failed")
        return UsageSummaryResponse(
            workspace_id=workspace_id,
            total_events=len(rows),
            completed_events=completed_count,
            failed_events=failed_count,
            total_input_tokens=sum(r.input_tokens for r in rows),
            total_output_tokens=sum(r.output_tokens for r in rows),
            total_estimated_cost_minor_units=sum(r.estimated_cost_minor_units for r in rows),
            total_duration_ms=sum(r.duration_ms for r in rows),
        )

    def _signed_post_headers(
        self,
        *,
        canonical_path: str,
        raw_body: bytes,
        event_id: str,
    ) -> dict[str, str]:
        ts = int(time.time())
        sig = compute_internal_hmac(
            secret=self._settings.internal_hmac_secret,
            timestamp=ts,
            event_id=event_id,
            method="POST",
            canonical_path=canonical_path,
            raw_body=raw_body,
        )
        return {
            "Content-Type": "application/json",
            "X-Internal-Timestamp": str(ts),
            "X-Internal-Event-Id": event_id,
            "X-Internal-Signature": sig,
        }

    async def _resolve_job_failure_locked(
        self,
        *,
        job: Job,
        document: Document | None,
        error_code: str,
        safe_message: str,
        attempt_number: int,
        provider_execution_id: str | None,
        now: datetime,
        stage: str,
    ) -> tuple[JobStatus, DocumentStatus, bool, UUID | None]:
        """Resolve an active attempt failure as bounded retry or terminal release under locks."""
        normalized_code = error_code[:64]
        job.error_code = normalized_code
        job.safe_error_message = safe_message[:255]
        job.lease_expires_at = None
        job.started_at = job.started_at or now
        job.updated_at = now

        await self._upsert_attempt_record(
            job=job,
            attempt_number=attempt_number,
            status="failed",
            provider_execution_id=provider_execution_id or job.external_execution_id,
            now=now,
            error_code=normalized_code,
            safe_metadata={"job_type": job.job_type, "stage": stage},
        )

        paired_ai_cancelled_id: UUID | None = None
        reservation_job_id: UUID | None = job.id if job.job_type == "ai_generation" else None
        if job.job_type == "normalize" and job.source_bundle_id is not None:
            paired_ai_job = await self._session.scalar(
                select(Job)
                .where(
                    Job.document_id == job.document_id,
                    Job.source_bundle_id == job.source_bundle_id,
                    Job.job_type == "ai_generation",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if paired_ai_job is not None:
                reservation_job_id = paired_ai_job.id

        effective_max_attempts = max(1, min(job.max_attempts, self._settings.job_max_attempts))
        can_retry = (
            is_retryable_job_error(normalized_code)
            and job.attempt_count < effective_max_attempts
        )
        if can_retry:
            delay_s = compute_retry_backoff_seconds(
                attempt_number=job.attempt_count,
                base_delay_seconds=self._settings.job_retry_base_delay_seconds,
                max_delay_seconds=self._settings.job_retry_max_delay_seconds,
            )
            retry_at = now + timedelta(seconds=delay_s)
            job.status = "queued"
            job.next_retry_at = retry_at
            if document is not None and document.status not in ("completed", "failed", "archived"):
                document.status = "rendering" if job.job_type == "docx_render" else "processing"
                document.updated_at = now

            if reservation_job_id is not None:
                active_res = await self._session.scalar(
                    select(CreditReservation).where(
                        CreditReservation.workspace_id == job.workspace_id,
                        CreditReservation.job_id == reservation_job_id,
                        CreditReservation.status == "reserved",
                    )
                )
                if active_res is not None:
                    target_expiry = retry_at + timedelta(
                        seconds=self._settings.job_credit_reservation_extension_seconds
                    )
                    credit_svc = CreditService(session=self._session, settings=self._settings)
                    await credit_svc.extend_reservation_expiry(
                        workspace_id=job.workspace_id,
                        reservation_id=active_res.id,
                        new_expires_at=target_expiry,
                        commit=False,
                    )

            record_workspace_audit(
                self._session,
                workspace_id=job.workspace_id,
                actor_user_id=None,
                action="jobs.retry_scheduled",
                resource_type="job",
                resource_id=str(job.id),
                metadata={
                    "attempt_number": attempt_number,
                    "max_attempts": job.max_attempts,
                    "error_code": normalized_code,
                    "next_retry_at": retry_at.isoformat(),
                },
            )
            try:
                await self._session.commit()
            except IntegrityError as exc:
                await self._session.rollback()
                raise AppError(
                    code="CALLBACK_INVALID",
                    message="Replay event_id callback ditolak.",
                    status_code=409,
                ) from exc

            doc_status_val = cast(
                DocumentStatus,
                document.status
                if document is not None
                else ("rendering" if job.job_type == "docx_render" else "processing"),
            )
            return "queued", doc_status_val, False, None

        # Terminal failure (permanent error or retry budget exhausted)
        job.status = "failed"
        job.next_retry_at = None
        job.completed_at = now
        if document is not None and document.status != "completed":
            document.status = "failed"
            document.updated_at = now

        if (
            job.job_type == "normalize"
            and job.source_bundle_id is not None
            and reservation_job_id is not None
        ):
            paired_ai_job = await self._session.scalar(
                select(Job)
                .where(Job.id == reservation_job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if paired_ai_job is not None and paired_ai_job.status in ACTIVE_JOB_STATUSES:
                paired_ai_job.status = "cancelled"
                paired_ai_job.next_retry_at = None
                paired_ai_job.lease_expires_at = None
                paired_ai_job.completed_at = now
                paired_ai_job.error_code = "UPSTREAM_NORMALIZE_FAILED"
                paired_ai_job.safe_error_message = "Normalisasi sumber gagal secara permanen."
                paired_ai_job.updated_at = now
                paired_ai_cancelled_id = paired_ai_job.id

        released_res_id: UUID | None = None
        reservation_to_release: CreditReservation | None = None
        if reservation_job_id is not None:
            reservation_to_release = await self._session.scalar(
                select(CreditReservation).where(
                    CreditReservation.workspace_id == job.workspace_id,
                    CreditReservation.job_id == reservation_job_id,
                    CreditReservation.status == "reserved",
                )
            )

        audit_action = "documents.render_failed" if job.job_type == "docx_render" else "jobs.failed"
        record_workspace_audit(
            self._session,
            workspace_id=job.workspace_id,
            actor_user_id=None,
            action=audit_action,
            resource_type="document" if document is not None else "job",
            resource_id=str(document.id if document is not None else job.id),
            metadata={
                "job_id": str(job.id),
                "job_type": job.job_type,
                "attempt_number": attempt_number,
                "error_code": normalized_code,
            },
        )
        ws_id = job.workspace_id
        doc_status_val = cast(DocumentStatus, document.status if document is not None else "failed")
        try:
            await self._session.flush()
            if reservation_to_release is not None:
                released_res_id = reservation_to_release.id
                credit_svc = CreditService(session=self._session, settings=self._settings)
                await credit_svc.release_reservation(
                    workspace_id=ws_id,
                    reservation_id=reservation_to_release.id,
                    reason=f"Pelepasan reservasi akibat kegagalan ({normalized_code}).",
                    commit=False,
                )
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise AppError(
                code="CALLBACK_INVALID",
                message="Replay event_id callback ditolak.",
                status_code=409,
            ) from exc

        return "failed", doc_status_val, True, (released_res_id or paired_ai_cancelled_id)

    async def _fail_running_job_after_dispatch(
        self,
        *,
        job_id: UUID,
        expected_attempt: int,
        expected_execution_id: str,
        error_code: str,
        safe_message: str,
        record_ai_usage_on_terminal: bool = True,
    ) -> None:
        """Resolve a dispatch-time failure only if the claimed execution attempt is still active."""
        pre_meta = (
            await self._session.execute(
                select(Job.document_id, Job.target_document_version_id).where(Job.id == job_id)
            )
        ).first()
        if pre_meta is None:
            return
        pre_doc_id, pre_target_ver_id = pre_meta

        # Canonical lock #1: Document
        document = await self._session.scalar(
            select(Document)
            .where(Document.id == pre_doc_id, Document.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        # Canonical lock #2: DocumentVersion (when bound on docx_render)
        if document is not None and pre_target_ver_id is not None:
            await self._session.scalar(
                select(DocumentVersion)
                .where(
                    DocumentVersion.id == pre_target_ver_id,
                    DocumentVersion.document_id == document.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        # Canonical lock #3: Job
        job = await self._session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            job is None
            or job.status != "running"
            or job.attempt_count != expected_attempt
            or job.external_execution_id != expected_execution_id
        ):
            await self._session.commit()
            return

        now = datetime.now(UTC)
        if (
            record_ai_usage_on_terminal
            and job.job_type == "ai_generation"
            and document is not None
        ):
            self._session.add(
                UsageEvent(
                    workspace_id=document.workspace_id,
                    user_id=document.created_by_user_id,
                    document_id=document.id,
                    job_id=job.id,
                    provider=job.workflow_provider,
                    model=self._settings.gemini_model,
                    workflow_key=job.workflow_key,
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost_minor_units=0,
                    duration_ms=0,
                    status="failed",
                    created_at=now,
                )
            )

        await self._resolve_job_failure_locked(
            job=job,
            document=document,
            error_code=error_code,
            safe_message=safe_message,
            attempt_number=expected_attempt,
            provider_execution_id=expected_execution_id,
            now=now,
            stage="dispatch",
        )
        self._session.expunge_all()

    async def _submit_worker_callback(
        self,
        *,
        payload: WorkerCallbackRequest,
        event_id: str,
        loopback_client: httpx.AsyncClient | None,
        storage: ObjectStorageService | None,
    ) -> None:
        if loopback_client is not None:
            worker_callback_path = f"{self._settings.api_v1_prefix}/internal/workers/callback"
            raw_bytes = payload.model_dump_json().encode("utf-8")
            cb_res = await loopback_client.post(
                worker_callback_path,
                content=raw_bytes,
                headers=self._signed_post_headers(
                    canonical_path=worker_callback_path,
                    raw_body=raw_bytes,
                    event_id=event_id,
                ),
            )
            cb_res.raise_for_status()
            return

        if self._session_factory is not None:
            async with self._session_factory() as cb_session:
                cb_service = InternalWorkflowService(
                    session=cb_session,
                    settings=self._settings,
                    replay_guard=self._replay_guard,
                    session_factory=self._session_factory,
                )
                await cb_service.apply_worker_callback_payload(
                    payload=payload,
                    event_id=event_id,
                    storage=storage,
                )
            return

        await self.apply_worker_callback_payload(
            payload=payload,
            event_id=event_id,
            storage=storage,
        )

    async def renew_job_heartbeat(
        self,
        *,
        job_id: UUID,
        raw_body: bytes,
        canonical_path: str,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
    ) -> InternalJobHeartbeatResponse:
        """Renew the lease of a running job attempt after signed HMAC authentication."""
        await self._verify_signed_headers_async(
            method="POST",
            canonical_path=canonical_path,
            raw_body=raw_body,
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
        )
        try:
            payload = InternalJobHeartbeatRequest.model_validate_json(raw_body)
        except (ValidationError, ValueError) as exc:
            raise AppError(
                code="VALIDATION_ERROR",
                message="Payload heartbeat job internal tidak valid.",
                status_code=422,
            ) from exc

        return await self.renew_job_lease_direct(
            job_id=job_id,
            attempt_number=payload.attempt_number,
            external_execution_id=payload.external_execution_id,
            extend_seconds=payload.extend_seconds,
        )

    async def renew_job_lease_direct(
        self,
        *,
        job_id: UUID,
        attempt_number: int,
        external_execution_id: str,
        extend_seconds: int | None = None,
    ) -> InternalJobHeartbeatResponse:
        """Renew running job lease under canonical locks without HTTP overhead."""
        pre_doc_id = await self._session.scalar(select(Job.document_id).where(Job.id == job_id))
        if pre_doc_id is None:
            raise AppError(code="NOT_FOUND", message="Job tidak ditemukan.", status_code=404)

        # Canonical lock #1: Document
        await self._session.scalar(
            select(Document)
            .where(Document.id == pre_doc_id, Document.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        # Canonical lock #3: Job
        job = await self._session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None:
            raise AppError(code="NOT_FOUND", message="Job tidak ditemukan.", status_code=404)

        now = datetime.now(UTC)
        if (
            job.status != "running"
            or job.attempt_count != attempt_number
            or not job.external_execution_id
            or job.external_execution_id != external_execution_id
            or (job.lease_expires_at is not None and ensure_utc(job.lease_expires_at) <= now)
        ):
            await self._session.rollback()
            raise AppError(
                code="INVALID_JOB_STATE",
                message="Lease percobaan job sudah tidak aktif atau kedaluwarsa.",
                status_code=409,
            )

        resolved_extend = extend_seconds or self._settings.job_heartbeat_extend_seconds
        new_expiry = now + timedelta(seconds=resolved_extend)
        if job.lease_expires_at is not None:
            existing_expiry = ensure_utc(job.lease_expires_at)
            if existing_expiry > new_expiry:
                new_expiry = existing_expiry

        job.last_heartbeat_at = now
        job.lease_expires_at = new_expiry
        job.updated_at = now
        await self._session.commit()

        return InternalJobHeartbeatResponse(
            job_id=job.id,
            attempt_number=job.attempt_count,
            external_execution_id=job.external_execution_id,
            lease_expires_at=ensure_utc(new_expiry),
            last_heartbeat_at=ensure_utc(now),
        )

    async def _renew_local_attempt_lease(
        self,
        *,
        job_id: UUID,
        attempt_number: int,
        external_execution_id: str,
        loopback_client: httpx.AsyncClient | None,
    ) -> bool:
        if self._session_factory is not None:
            async with self._session_factory() as hb_session:
                hb_svc = InternalWorkflowService(
                    session=hb_session,
                    settings=self._settings,
                    replay_guard=self._replay_guard,
                    session_factory=self._session_factory,
                )
                try:
                    await hb_svc.renew_job_lease_direct(
                        job_id=job_id,
                        attempt_number=attempt_number,
                        external_execution_id=external_execution_id,
                    )
                    return True
                except AppError as exc:
                    if exc.code in ("INVALID_JOB_STATE", "NOT_FOUND"):
                        return False
                    raise
        if loopback_client is not None:
            hb_path = f"{self._settings.api_v1_prefix}/internal/jobs/{job_id}/heartbeat"
            hb_body = (
                f'{{"attempt_number":{attempt_number},'
                f'"external_execution_id":"{external_execution_id}"}}'
            ).encode()
            res = await loopback_client.post(
                hb_path,
                content=hb_body,
                headers=self._signed_post_headers(
                    canonical_path=hb_path,
                    raw_body=hb_body,
                    event_id=f"lochb-{uuid4()}",
                ),
            )
            return res.status_code not in (404, 409)
        return True

    async def dispatch_normalize_job(
        self,
        *,
        job_id: UUID,
        loopback_client: httpx.AsyncClient | None,
        storage: ObjectStorageService,
        worker_http_client: httpx.AsyncClient | None = None,
        ignore_retry_delay: bool = True,
    ) -> bool:
        """Atomically claim a queued normalize job, record running attempt, invoke Worker."""
        pre_doc_id = await self._session.scalar(select(Job.document_id).where(Job.id == job_id))
        if pre_doc_id is None:
            return False

        # Canonical lock #1: Document
        document = await self._session.scalar(
            select(Document)
            .where(Document.id == pre_doc_id, Document.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if document is None:
            await self._session.commit()
            return False

        # Canonical lock #3: Job
        norm_job = await self._session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        now = datetime.now(UTC)
        if norm_job is None or norm_job.job_type != "normalize" or norm_job.status != "queued":
            await self._session.commit()
            return False

        if (
            not ignore_retry_delay
            and norm_job.next_retry_at is not None
            and ensure_utc(norm_job.next_retry_at) > now
        ):
            await self._session.commit()
            return False

        bundle_id = norm_job.source_bundle_id
        if bundle_id is None:
            await self._session.commit()
            return False

        attempt_num = norm_job.attempt_count + 1
        exec_id = f"norm-{norm_job.id.hex[:8]}-a{attempt_num}-{uuid4().hex[:8]}"
        lease_ttl = timedelta(seconds=self._settings.job_lease_ttl_seconds)
        norm_job.status = "running"
        norm_job.attempt_count = attempt_num
        norm_job.external_execution_id = exec_id
        norm_job.started_at = norm_job.started_at or now
        norm_job.last_heartbeat_at = now
        norm_job.lease_expires_at = now + lease_ttl
        norm_job.next_retry_at = None
        norm_job.updated_at = now

        self._session.add(
            JobAttempt(
                job_id=norm_job.id,
                attempt_number=attempt_num,
                provider_execution_id=exec_id,
                status="running",
                started_at=now,
                safe_metadata={"job_type": "normalize", "provider": norm_job.workflow_provider},
            )
        )

        upload_sources = (
            await self._session.scalars(
                select(DocumentSource)
                .where(
                    DocumentSource.workspace_id == norm_job.workspace_id,
                    DocumentSource.document_id == norm_job.document_id,
                    DocumentSource.source_bundle_id == bundle_id,
                    DocumentSource.source_type == "upload",
                    DocumentSource.validation_status == "valid",
                )
                .order_by(DocumentSource.created_at.asc(), DocumentSource.id.asc())
            )
        ).all()
        source_records = [
            (
                src.id,
                src.source_name,
                src.storage_object_key,
                dict(src.metadata_json),
            )
            for src in upload_sources
        ]
        await self._session.commit()
        self._session.expunge_all()

        try:
            loaded_inputs: list[tuple[UUID, str, str, bytes]] = []
            for src_id, src_name, obj_key, meta in source_records:
                stored = storage.get_object(object_key=obj_key) if obj_key else None
                if stored is None:
                    fail_cb = WorkerCallbackRequest(
                        job_id=job_id,
                        job_type="normalize",
                        event_type="failed",
                        outcome_id=build_deterministic_outcome_id(
                            source_service="worker",
                            job_id=job_id,
                            attempt_number=attempt_num,
                            external_execution_id=exec_id,
                            event_type="failed",
                        ),
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        error_code="UPLOAD_REJECTED",
                        safe_error_message=(
                            "Objek sumber unggahan tidak ditemukan saat normalisasi."
                        ),
                    )
                    await self._submit_worker_callback(
                        payload=fail_cb,
                        event_id=f"wrkcb-miss-{uuid4()}",
                        loopback_client=loopback_client,
                        storage=storage,
                    )
                    return True
                filename = str(meta.get("filename") or src_name)
                mime = str(meta.get("content_type") or stored.content_type or "text/plain")
                loaded_inputs.append((src_id, filename, mime, stored.content))

            if worker_http_client is not None or self._settings.worker_provider_mode == "http":
                worker_path = f"{self._settings.api_v1_prefix}/internal/normalize"
                worker_callback_path = (
                    f"{self._settings.api_v1_prefix}/internal/workers/callback"
                )
                worker_hb_path = f"{self._settings.api_v1_prefix}/internal/jobs/{job_id}/heartbeat"
                cb_url = (
                    f"{str(loopback_client.base_url).rstrip('/')}{worker_callback_path}"
                    if (worker_http_client is not None and loopback_client is not None)
                    else None
                )
                hb_url = (
                    f"{str(loopback_client.base_url).rstrip('/')}{worker_hb_path}"
                    if (worker_http_client is not None and loopback_client is not None)
                    else None
                )
                worker_req = {
                    "job_id": str(job_id),
                    "attempt_number": attempt_num,
                    "external_execution_id": exec_id,
                    "sources": [
                        {
                            "source_id": str(src_id),
                            "filename": fname,
                            "content_type": mime,
                            "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
                        }
                        for src_id, fname, mime, raw_bytes in loaded_inputs
                    ],
                    "deliver_callback": True,
                    "async_execution": True,
                    "callback_url": cb_url,
                    "heartbeat_url": hb_url,
                }
                raw_req = json.dumps(worker_req, separators=(",", ":")).encode("utf-8")
                req_headers = self._signed_post_headers(
                    canonical_path=worker_path,
                    raw_body=raw_req,
                    event_id=f"wrkdisp-{uuid4()}",
                )
                if worker_http_client is not None:
                    wrk_res = await worker_http_client.post(
                        worker_path,
                        content=raw_req,
                        headers=req_headers,
                    )
                else:
                    async with httpx.AsyncClient(
                        base_url=self._settings.worker_base_url,
                        timeout=self._settings.worker_timeout_seconds,
                    ) as client:
                        wrk_res = await client.post(
                            worker_path,
                            content=raw_req,
                            headers=req_headers,
                        )
                if wrk_res.status_code == 409:
                    return True
                if wrk_res.status_code >= 400:
                    err_code = (
                        "WORKER_UNAVAILABLE"
                        if wrk_res.status_code in (429, 500, 502, 503, 504)
                        else "UPLOAD_REJECTED"
                    )
                    await self._fail_running_job_after_dispatch(
                        job_id=job_id,
                        expected_attempt=attempt_num,
                        expected_execution_id=exec_id,
                        error_code=err_code,
                        safe_message="Layanan normalisasi worker menolak permintaan.",
                    )
                return True

            abort_sig = LeaseAbortSignal()

            def _local_normalize_sync() -> list[NormalizedSourceItem]:
                items: list[NormalizedSourceItem] = []
                for src_id, fname, mime, raw_bytes in loaded_inputs:
                    abort_sig.check_not_aborted()
                    validated = validate_uploaded_content(
                        filename=fname,
                        content_type=mime,
                        data=raw_bytes,
                        max_file_size_bytes=self._settings.max_upload_file_size_bytes,
                        max_archive_expansion_ratio=self._settings.max_archive_expansion_ratio,
                        max_zip_entries=self._settings.max_zip_entries,
                    )
                    abort_sig.check_not_aborted()
                    items.append(
                        NormalizedSourceItem(
                            source_id=src_id,
                            normalized_text=validated.extracted_text[:200_000],
                            metadata={"normalized_by": "local_fallback", **validated.metadata},
                        )
                    )
                return items

            hb_interval = min(
                10.0,
                max(0.05, float(self._settings.job_lease_ttl_seconds) / 3.0),
            )
            normalized_items, lease_lost = await run_with_attempt_heartbeat(
                interval_seconds=hb_interval,
                renew_fn=lambda: self._renew_local_attempt_lease(
                    job_id=job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                    loopback_client=loopback_client,
                ),
                work_fn=lambda: asyncio.to_thread(_local_normalize_sync),
                abort_signal=abort_sig,
            )
            if lease_lost or normalized_items is None:
                return True

            cb_payload = WorkerCallbackRequest(
                job_id=job_id,
                job_type="normalize",
                event_type="completed",
                outcome_id=build_deterministic_outcome_id(
                    source_service="worker",
                    job_id=job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                    event_type="completed",
                ),
                attempt_number=attempt_num,
                external_execution_id=exec_id,
                normalized_sources=normalized_items,
            )
            await self._submit_worker_callback(
                payload=cb_payload,
                event_id=f"locwrk-{uuid4()}",
                loopback_client=loopback_client,
                storage=storage,
            )
        except AppError as exc:
            await self._fail_running_job_after_dispatch(
                job_id=job_id,
                expected_attempt=attempt_num,
                expected_execution_id=exec_id,
                error_code=exc.code,
                safe_message=exc.message,
            )
        except httpx.HTTPError:
            await self._fail_running_job_after_dispatch(
                job_id=job_id,
                expected_attempt=attempt_num,
                expected_execution_id=exec_id,
                error_code="WORKER_UNAVAILABLE",
                safe_message="Normalisasi file sumber gagal dijangkau pada worker.",
            )
        except ValueError:
            await self._fail_running_job_after_dispatch(
                job_id=job_id,
                expected_attempt=attempt_num,
                expected_execution_id=exec_id,
                error_code="AI_PROVIDER_ERROR",
                safe_message="Normalisasi file sumber gagal dijalankan.",
            )
        return True

    async def dispatch_ai_generation_job(
        self,
        *,
        job_id: UUID,
        loopback_client: httpx.AsyncClient | None,
        gemini_provider: GeminiProvider,
        n8n_http_client: httpx.AsyncClient | None = None,
        ignore_retry_delay: bool = True,
    ) -> JobStatus | None:
        """Atomically claim queued ai_generation job to running and dispatch orchestrator."""
        status_val, _ = await self._dispatch_ai_generation_job_with_claim(
            job_id=job_id,
            loopback_client=loopback_client,
            gemini_provider=gemini_provider,
            n8n_http_client=n8n_http_client,
            ignore_retry_delay=ignore_retry_delay,
        )
        return status_val

    async def _dispatch_ai_generation_job_with_claim(
        self,
        *,
        job_id: UUID,
        loopback_client: httpx.AsyncClient | None,
        gemini_provider: GeminiProvider,
        n8n_http_client: httpx.AsyncClient | None = None,
        ignore_retry_delay: bool = True,
    ) -> tuple[JobStatus | None, bool]:
        """Atomically claim queued ai_generation job; return (status, claimed_by_this_call)."""
        if self._settings.workflow_orchestrator_provider == "none":
            return None, False

        pre_doc_id = await self._session.scalar(select(Job.document_id).where(Job.id == job_id))
        if pre_doc_id is None:
            return None, False

        # Canonical lock #1: Document
        document = await self._session.scalar(
            select(Document)
            .where(Document.id == pre_doc_id, Document.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        # Canonical lock #3: Job
        ai_job = await self._session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if ai_job is None or ai_job.job_type != "ai_generation":
            await self._session.commit()
            return None, False
        if ai_job.status != "queued":
            current_status = cast(JobStatus, ai_job.status)
            await self._session.commit()
            return current_status, False

        now = datetime.now(UTC)
        if (
            not ignore_retry_delay
            and ai_job.next_retry_at is not None
            and ensure_utc(ai_job.next_retry_at) > now
        ):
            await self._session.commit()
            return "queued", False

        if ai_job.source_bundle_id is not None:
            norm_job = await self._session.scalar(
                select(Job).where(
                    Job.source_bundle_id == ai_job.source_bundle_id,
                    Job.job_type == "normalize",
                )
            )
            if norm_job is not None and norm_job.status != "completed":
                await self._session.commit()
                return "queued", False

        if document is None or ai_job.source_bundle_id is None:
            await self._session.commit()
            return cast(JobStatus, ai_job.status), False

        attempt_num = ai_job.attempt_count + 1
        exec_id = f"ai-{ai_job.id.hex[:8]}-a{attempt_num}-{uuid4().hex[:8]}"
        lease_ttl = timedelta(seconds=self._settings.job_lease_ttl_seconds)

        ai_job.status = "running"
        ai_job.attempt_count = attempt_num
        ai_job.external_execution_id = exec_id
        ai_job.started_at = ai_job.started_at or now
        ai_job.last_heartbeat_at = now
        ai_job.lease_expires_at = now + lease_ttl
        ai_job.next_retry_at = None
        ai_job.updated_at = now

        self._session.add(
            JobAttempt(
                job_id=ai_job.id,
                attempt_number=attempt_num,
                provider_execution_id=exec_id,
                status="running",
                started_at=now,
                safe_metadata={
                    "job_type": "ai_generation",
                    "provider": ai_job.workflow_provider,
                },
            )
        )

        api_prefix = self._settings.api_v1_prefix
        dispatch_req = WorkflowDispatchRequest(
            job_id=ai_job.id,
            idempotency_key=ai_job.idempotency_key,
            attempt_number=attempt_num,
            external_execution_id=exec_id,
            workflow_key=ai_job.workflow_key,
            workflow_version=ai_job.workflow_version,
            document_type=document.document_type,
            input_reference=WorkflowInputReference(
                source_bundle_id=ai_job.source_bundle_id,
                retrieval_endpoint=f"{api_prefix}/internal/source-bundles/{ai_job.source_bundle_id}",
            ),
            heartbeat_endpoint=f"{api_prefix}/internal/jobs/{ai_job.id}/heartbeat",
            callback_endpoint=f"{api_prefix}/internal/workflows/callback",
            issued_at=now,
        )
        await self._session.commit()
        self._session.expunge_all()

        orchestrator: WorkflowOrchestrator
        if self._settings.workflow_orchestrator_provider == "python":
            direct_bridge: DirectWorkflowBridge | None = None
            if loopback_client is None:
                if self._session_factory is None:
                    raise RuntimeError(
                        "Direct AI workflow execution requires loopback_client or session_factory."
                    )
                direct_bridge = _SessionDirectWorkflowBridge(
                    session_factory=self._session_factory,
                    settings=self._settings,
                    replay_guard=self._replay_guard,
                )
            orchestrator = PythonWorkflowAdapter(
                settings=self._settings,
                gemini_provider=gemini_provider,
                http_client=loopback_client,
                direct_bridge=direct_bridge,
            )
        else:
            orchestrator = N8NWorkflowAdapter(
                settings=self._settings,
                http_client=n8n_http_client,
            )

        try:
            dispatch_result = await orchestrator.dispatch(dispatch_req)
            if not dispatch_result.accepted:
                await self._fail_running_job_after_dispatch(
                    job_id=job_id,
                    expected_attempt=attempt_num,
                    expected_execution_id=exec_id,
                    error_code="AI_PROVIDER_ERROR",
                    safe_message=dispatch_result.message
                    or "Layanan orkestrasi AI menolak permintaan.",
                )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 409:
                return None, True
            err_code = "CALLBACK_DELIVERY_FAILED"
            safe_msg = "Pengiriman hasil orkestrasi AI ditolak oleh backend."
            try:
                err_body = exc.response.json()
                raw_code = err_body.get("error", {}).get("code")
                if isinstance(raw_code, str) and raw_code:
                    err_code = raw_code
            except ValueError:
                pass
            await self._fail_running_job_after_dispatch(
                job_id=job_id,
                expected_attempt=attempt_num,
                expected_execution_id=exec_id,
                error_code=err_code,
                safe_message=safe_msg,
            )
        except (httpx.HTTPError, AppError, ValueError):
            await self._fail_running_job_after_dispatch(
                job_id=job_id,
                expected_attempt=attempt_num,
                expected_execution_id=exec_id,
                error_code="AI_PROVIDER_ERROR",
                safe_message="Eksekusi orkestrasi workflow AI gagal.",
            )

        updated_status = await self._session.scalar(
            select(Job.status).where(Job.id == job_id).execution_options(populate_existing=True)
        )
        return (cast(JobStatus, updated_status) if updated_status is not None else None), True

    async def dispatch_paired_ai_after_normalize(
        self,
        *,
        normalize_job_id: UUID,
        loopback_client: httpx.AsyncClient | None,
        gemini_provider: GeminiProvider,
        n8n_http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """Dispatch the paired queued ai_generation job once normalize completes."""
        if self._settings.workflow_orchestrator_provider == "none":
            return

        norm_job = await self._session.scalar(
            select(Job)
            .where(Job.id == normalize_job_id)
            .execution_options(populate_existing=True)
        )
        if (
            norm_job is None
            or norm_job.job_type != "normalize"
            or norm_job.status != "completed"
            or norm_job.source_bundle_id is None
        ):
            return

        paired_ai_job = await self._session.scalar(
            select(Job)
            .where(
                Job.document_id == norm_job.document_id,
                Job.source_bundle_id == norm_job.source_bundle_id,
                Job.job_type == "ai_generation",
            )
            .execution_options(populate_existing=True)
        )
        if paired_ai_job is not None and paired_ai_job.status == "queued":
            await self.dispatch_ai_generation_job(
                job_id=paired_ai_job.id,
                loopback_client=loopback_client,
                gemini_provider=gemini_provider,
                n8n_http_client=n8n_http_client,
            )

    async def refresh_callback_ack(
        self,
        *,
        data: InternalCallbackAckResponse,
    ) -> InternalCallbackAckResponse:
        """Reload document_status after downstream paired AI orchestration runs."""
        job = await self._session.scalar(
            select(Job).where(Job.id == data.job_id).execution_options(populate_existing=True)
        )
        if job is None:
            return data
        doc_status = await self._session.scalar(
            select(Document.status)
            .where(Document.id == job.document_id)
            .execution_options(populate_existing=True)
        )
        if doc_status is None:
            return data
        return data.model_copy(update={"document_status": cast(DocumentStatus, doc_status)})

    async def dispatch_docx_render_job(
        self,
        *,
        job_id: UUID,
        loopback_client: httpx.AsyncClient | None,
        storage: ObjectStorageService,
        worker_http_client: httpx.AsyncClient | None = None,
        ignore_retry_delay: bool = True,
    ) -> bool:
        """Claim a queued docx_render job under canonical locks and invoke Worker or local."""
        pre_meta = (
            await self._session.execute(
                select(Job.document_id, Job.target_document_version_id).where(Job.id == job_id)
            )
        ).first()
        if pre_meta is None:
            return False
        doc_id, pre_ver_id = pre_meta

        # Canonical lock #1: Document
        document = await self._session.scalar(
            select(Document)
            .where(Document.id == doc_id, Document.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if document is None or document.status != "rendering":
            await self._session.commit()
            return False

        # Canonical lock #2: DocumentVersion
        target_ver: DocumentVersion | None = None
        lookup_ver_id = pre_ver_id or document.approved_version_id
        if lookup_ver_id is not None:
            target_ver = await self._session.scalar(
                select(DocumentVersion)
                .where(
                    DocumentVersion.id == lookup_ver_id,
                    DocumentVersion.document_id == document.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )

        # Canonical lock #3: Job
        render_job = await self._session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        now = datetime.now(UTC)
        if (
            render_job is None
            or render_job.job_type != "docx_render"
            or render_job.status != "queued"
            or target_ver is None
            or render_job.target_template_version_id is None
            or render_job.expected_output_object_key is None
        ):
            await self._session.commit()
            return False

        if (
            not ignore_retry_delay
            and render_job.next_retry_at is not None
            and ensure_utc(render_job.next_retry_at) > now
        ):
            await self._session.commit()
            return False

        attempt_num = render_job.attempt_count + 1
        exec_id = f"rnd-{render_job.id.hex[:8]}-a{attempt_num}-{uuid4().hex[:8]}"
        lease_ttl = timedelta(seconds=self._settings.job_lease_ttl_seconds)

        template_ver = await self._session.scalar(
            select(TemplateVersion).where(
                TemplateVersion.id == render_job.target_template_version_id
            )
        )
        workspace = await self._session.scalar(
            select(Workspace).where(Workspace.id == document.workspace_id)
        )

        artifact_filename = build_artifact_filename(
            document.title,
            target_ver.version_number,
        )
        attempt_output_key = storage.build_artifact_key(
            workspace_id=document.workspace_id,
            document_id=document.id,
            job_id=render_job.id,
            filename=artifact_filename,
            attempt_number=attempt_num,
            execution_tag=exec_id,
        )

        render_job.status = "running"
        render_job.attempt_count = attempt_num
        render_job.external_execution_id = exec_id
        render_job.expected_output_object_key = attempt_output_key
        render_job.started_at = render_job.started_at or now
        render_job.last_heartbeat_at = now
        render_job.lease_expires_at = now + lease_ttl
        render_job.next_retry_at = None
        render_job.updated_at = now

        self._session.add(
            JobAttempt(
                job_id=render_job.id,
                attempt_number=attempt_num,
                provider_execution_id=exec_id,
                status="running",
                started_at=now,
                safe_metadata={
                    "job_type": "docx_render",
                    "provider": render_job.workflow_provider,
                    "output_object_key": attempt_output_key,
                },
            )
        )

        if template_ver is None or workspace is None:
            await self._resolve_job_failure_locked(
                job=render_job,
                document=document,
                error_code="TEMPLATE_INVALID",
                safe_message="Templat atau workspace dokumen tidak ditemukan saat render.",
                attempt_number=attempt_num,
                provider_execution_id=exec_id,
                now=now,
                stage="dispatch",
            )
            return True

        expected_output_key = render_job.expected_output_object_key
        template_obj_key = template_ver.storage_object_key
        template_ver_id = template_ver.id
        mapping_dict: dict[str, str | None] = {
            str(k): (str(v) if isinstance(v, str) else None)
            for k, v in template_ver.mapping.items()
        }
        structured_content = dict(target_ver.structured_content)
        document_metadata: dict[str, object] = {
            "document_title": document.title,
            "workspace_name": workspace.name,
            "version_number": target_ver.version_number,
            "approved_at": (
                ensure_utc(target_ver.approved_at).strftime("%Y-%m-%d")
                if target_ver.approved_at is not None
                else ""
            ),
        }

        await self._session.commit()
        self._session.expunge_all()

        try:
            if template_ver_id == BUILTIN_NOTULEN_VERSION_ID:
                ensure_builtin_template_storage(storage)
            stored_tpl = storage.get_object(object_key=template_obj_key)
            if stored_tpl is None:
                await self._fail_running_job_after_dispatch(
                    job_id=job_id,
                    expected_attempt=attempt_num,
                    expected_execution_id=exec_id,
                    error_code="TEMPLATE_INVALID",
                    safe_message="Berkas DOCX templat tidak ditemukan di penyimpanan privat.",
                )
                return True

            if worker_http_client is not None or self._settings.worker_provider_mode == "http":
                worker_path = f"{self._settings.api_v1_prefix}/internal/render-docx"
                if worker_http_client is not None and loopback_client is not None:
                    base_origin = str(loopback_client.base_url).rstrip("/")
                    endpoint_api_base = f"{base_origin}{self._settings.api_v1_prefix}"
                    cb_url: str | None = f"{endpoint_api_base}/internal/workers/callback"
                    hb_url: str | None = f"{endpoint_api_base}/internal/jobs/{job_id}/heartbeat"
                else:
                    endpoint_api_base = self._settings.get_storage_endpoint_base_url().rstrip("/")
                    cb_url = None
                    hb_url = None

                ranged_intent = build_signed_ranged_upload_url(
                    object_key=expected_output_key,
                    content_type=DOCX_CONTENT_TYPE,
                    max_bytes=self._settings.max_upload_file_size_bytes,
                    signing_secret=self._settings.internal_hmac_secret,
                    endpoint_base_url=endpoint_api_base,
                    ttl_seconds=min(300, max(5, self._settings.job_lease_ttl_seconds)),
                )
                worker_req = {
                    "job_id": str(job_id),
                    "attempt_number": attempt_num,
                    "external_execution_id": exec_id,
                    "template_base64": base64.b64encode(stored_tpl.content).decode("ascii"),
                    "mapping": mapping_dict,
                    "structured_content": structured_content,
                    "document_metadata": document_metadata,
                    "output_object_key": expected_output_key,
                    "upload_url": ranged_intent.upload_url,
                    "deliver_callback": True,
                    "async_execution": True,
                    "callback_url": cb_url,
                    "heartbeat_url": hb_url,
                }
                raw_req = json.dumps(worker_req, separators=(",", ":")).encode("utf-8")
                req_headers = self._signed_post_headers(
                    canonical_path=worker_path,
                    raw_body=raw_req,
                    event_id=f"wrkdisp-render-{uuid4()}",
                )
                if worker_http_client is not None:
                    wrk_res = await worker_http_client.post(
                        worker_path,
                        content=raw_req,
                        headers=req_headers,
                    )
                else:
                    async with httpx.AsyncClient(
                        base_url=self._settings.worker_base_url,
                        timeout=self._settings.worker_timeout_seconds,
                    ) as client:
                        wrk_res = await client.post(
                            worker_path,
                            content=raw_req,
                            headers=req_headers,
                        )
                if wrk_res.status_code == 409:
                    return True
                if wrk_res.status_code >= 400:
                    err_code = (
                        "WORKER_UNAVAILABLE"
                        if wrk_res.status_code in (429, 500, 502, 503, 504)
                        else "RENDER_FAILED"
                    )
                    await self._fail_running_job_after_dispatch(
                        job_id=job_id,
                        expected_attempt=attempt_num,
                        expected_execution_id=exec_id,
                        error_code=err_code,
                        safe_message="Layanan render DOCX worker menolak permintaan.",
                    )
                return True

            render_abort = LeaseAbortSignal()

            def _local_render_sync() -> bytes:
                out = render_meeting_minutes_docx(
                    template_bytes=stored_tpl.content,
                    mapping=mapping_dict,
                    structured_content=structured_content,
                    document_metadata=document_metadata,
                    max_file_size_bytes=self._settings.max_upload_file_size_bytes,
                    max_archive_expansion_ratio=self._settings.max_archive_expansion_ratio,
                    max_zip_entries=self._settings.max_zip_entries,
                    cancel_check=render_abort.check_not_aborted,
                )
                render_abort.check_not_aborted()
                return out.docx_bytes

            hb_interval = min(
                10.0,
                max(0.05, float(self._settings.job_lease_ttl_seconds) / 3.0),
            )
            rendered_bytes, render_lease_lost = await run_with_attempt_heartbeat(
                interval_seconds=hb_interval,
                renew_fn=lambda: self._renew_local_attempt_lease(
                    job_id=job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                    loopback_client=loopback_client,
                ),
                work_fn=lambda: asyncio.to_thread(_local_render_sync),
                abort_signal=render_abort,
            )
            if render_lease_lost or rendered_bytes is None or render_abort.aborted:
                return True
            storage.put_object(
                object_key=expected_output_key,
                content=rendered_bytes,
                content_type=DOCX_CONTENT_TYPE,
            )
            cb_payload = WorkerCallbackRequest(
                job_id=job_id,
                job_type="docx_render",
                event_type="completed",
                outcome_id=build_deterministic_outcome_id(
                    source_service="worker",
                    job_id=job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                    event_type="completed",
                ),
                attempt_number=attempt_num,
                external_execution_id=exec_id,
                output_object_key=expected_output_key,
            )
            await self._submit_worker_callback(
                payload=cb_payload,
                event_id=f"locrnd-{uuid4()}",
                loopback_client=loopback_client,
                storage=storage,
            )
        except DocxTemplateError as exc:
            fail_cb = WorkerCallbackRequest(
                job_id=job_id,
                job_type="docx_render",
                event_type="failed",
                outcome_id=build_deterministic_outcome_id(
                    source_service="worker",
                    job_id=job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                    event_type="failed",
                ),
                attempt_number=attempt_num,
                external_execution_id=exec_id,
                error_code=exc.code,
                safe_error_message=exc.message[:255],
            )
            try:
                await self._submit_worker_callback(
                    payload=fail_cb,
                    event_id=f"locrnd-fail-{uuid4()}",
                    loopback_client=loopback_client,
                    storage=storage,
                )
            except (httpx.HTTPError, AppError):
                await self._fail_running_job_after_dispatch(
                    job_id=job_id,
                    expected_attempt=attempt_num,
                    expected_execution_id=exec_id,
                    error_code=exc.code,
                    safe_message=exc.message,
                )
        except httpx.HTTPError:
            await self._fail_running_job_after_dispatch(
                job_id=job_id,
                expected_attempt=attempt_num,
                expected_execution_id=exec_id,
                error_code="WORKER_UNAVAILABLE",
                safe_message="Eksekusi render dokumen DOCX gagal menghubungi worker.",
            )
        except (AppError, ValueError):
            await self._fail_running_job_after_dispatch(
                job_id=job_id,
                expected_attempt=attempt_num,
                expected_execution_id=exec_id,
                error_code="RENDER_FAILED",
                safe_message="Eksekusi render dokumen DOCX gagal dijalankan.",
            )
        return True

    async def dispatch_job_by_id(
        self,
        *,
        job_id: UUID,
        storage: ObjectStorageService,
        gemini_provider: GeminiProvider,
        loopback_client: httpx.AsyncClient | None = None,
        worker_http_client: httpx.AsyncClient | None = None,
        n8n_http_client: httpx.AsyncClient | None = None,
        ignore_retry_delay: bool = True,
    ) -> bool:
        """Route a queued job by type through the appropriate durable claim & dispatch flow."""
        job_type = await self._session.scalar(
            select(Job.job_type).where(Job.id == job_id).execution_options(populate_existing=True)
        )
        if job_type == "normalize":
            return await self.dispatch_normalize_job(
                job_id=job_id,
                loopback_client=loopback_client,
                storage=storage,
                worker_http_client=worker_http_client,
                ignore_retry_delay=ignore_retry_delay,
            )
        if job_type == "ai_generation":
            if self._settings.workflow_orchestrator_provider == "none":
                return False
            _, claimed = await self._dispatch_ai_generation_job_with_claim(
                job_id=job_id,
                loopback_client=loopback_client,
                gemini_provider=gemini_provider,
                n8n_http_client=n8n_http_client,
                ignore_retry_delay=ignore_retry_delay,
            )
            return claimed
        if job_type == "docx_render":
            return await self.dispatch_docx_render_job(
                job_id=job_id,
                loopback_client=loopback_client,
                storage=storage,
                worker_http_client=worker_http_client,
                ignore_retry_delay=ignore_retry_delay,
            )
        return False

    async def dispatch_due_jobs(
        self,
        *,
        limit: int = 20,
        now: datetime | None = None,
        storage: ObjectStorageService,
        gemini_provider: GeminiProvider,
        loopback_client: httpx.AsyncClient | None = None,
        worker_http_client: httpx.AsyncClient | None = None,
        n8n_http_client: httpx.AsyncClient | None = None,
    ) -> InternalJobDispatchResponse:
        """Claim and dispatch due queued jobs whose next_retry_at has arrived."""
        current_time = ensure_utc(now) if now is not None else datetime.now(UTC)
        stage_priority = case(
            (Job.job_type == "normalize", 0),
            (Job.job_type == "docx_render", 1),
            else_=2,
        )
        candidate_ids = (
            await self._session.scalars(
                select(Job.id)
                .join(Document, Document.id == Job.document_id)
                .where(
                    Job.status == "queued",
                    Document.deleted_at.is_(None),
                    (Job.next_retry_at.is_(None)) | (Job.next_retry_at <= current_time),
                )
                .order_by(stage_priority.asc(), Job.created_at.asc(), Job.id.asc())
                .limit(limit)
            )
        ).all()

        dispatched_ids: list[UUID] = []
        session_factory = self._session_factory
        for cid in candidate_ids:
            if session_factory is not None:
                async with session_factory() as item_session:
                    item_svc = InternalWorkflowService(
                        session=item_session,
                        settings=self._settings,
                        replay_guard=self._replay_guard,
                        session_factory=session_factory,
                    )
                    claimed = await item_svc.dispatch_job_by_id(
                        job_id=cid,
                        storage=storage,
                        gemini_provider=gemini_provider,
                        loopback_client=loopback_client,
                        worker_http_client=worker_http_client,
                        n8n_http_client=n8n_http_client,
                        ignore_retry_delay=False,
                    )
            else:
                claimed = await self.dispatch_job_by_id(
                    job_id=cid,
                    storage=storage,
                    gemini_provider=gemini_provider,
                    loopback_client=loopback_client,
                    worker_http_client=worker_http_client,
                    n8n_http_client=n8n_http_client,
                    ignore_retry_delay=False,
                )
            if claimed:
                dispatched_ids.append(cid)

        return InternalJobDispatchResponse(
            claimed_count=len(dispatched_ids),
            dispatched_job_ids=dispatched_ids,
        )

    async def parse_signed_dispatch_request(
        self,
        *,
        raw_body: bytes,
        canonical_path: str,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
    ) -> InternalJobDispatchRequest:
        """Verify signed scheduler auth + durable nonce and parse dispatch payload."""
        await self._verify_signed_headers_async(
            method="POST",
            canonical_path=canonical_path,
            raw_body=raw_body,
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
        )
        try:
            return (
                InternalJobDispatchRequest.model_validate_json(raw_body)
                if raw_body.strip()
                else InternalJobDispatchRequest()
            )
        except (ValidationError, ValueError) as exc:
            raise AppError(
                code="VALIDATION_ERROR",
                message="Payload permintaan dispatch internal tidak valid.",
                status_code=422,
            ) from exc

    async def handle_internal_dispatch_request(
        self,
        *,
        raw_body: bytes,
        canonical_path: str,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
        storage: ObjectStorageService,
        gemini_provider: GeminiProvider,
        loopback_client: httpx.AsyncClient | None = None,
        worker_http_client: httpx.AsyncClient | None = None,
        n8n_http_client: httpx.AsyncClient | None = None,
    ) -> InternalJobDispatchResponse:
        """Verify signed scheduler auth and dispatch queued due jobs."""
        payload = await self.parse_signed_dispatch_request(
            raw_body=raw_body,
            canonical_path=canonical_path,
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
        )

        return await self.dispatch_due_jobs(
            limit=payload.limit,
            storage=storage,
            gemini_provider=gemini_provider,
            loopback_client=loopback_client,
            worker_http_client=worker_http_client,
            n8n_http_client=n8n_http_client,
        )

    async def parse_signed_reconcile_request(
        self,
        *,
        raw_body: bytes,
        canonical_path: str,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
    ) -> InternalJobReconcileRequest:
        """Verify signed scheduler auth + durable nonce and parse reconcile payload."""
        await self._verify_signed_headers_async(
            method="POST",
            canonical_path=canonical_path,
            raw_body=raw_body,
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
        )
        try:
            return (
                InternalJobReconcileRequest.model_validate_json(raw_body)
                if raw_body.strip()
                else InternalJobReconcileRequest()
            )
        except (ValidationError, ValueError) as exc:
            raise AppError(
                code="VALIDATION_ERROR",
                message="Payload permintaan rekonsiliasi internal tidak valid.",
                status_code=422,
            ) from exc

    async def handle_internal_reconcile_request(
        self,
        *,
        raw_body: bytes,
        canonical_path: str,
        timestamp_header: str | None,
        event_id_header: str | None,
        signature_header: str | None,
    ) -> InternalJobReconcileResponse:
        """Verify signed scheduler auth and sweep expired job leases and reservations."""
        payload = await self.parse_signed_reconcile_request(
            raw_body=raw_body,
            canonical_path=canonical_path,
            timestamp_header=timestamp_header,
            event_id_header=event_id_header,
            signature_header=signature_header,
        )

        return await self.reconcile_jobs_and_reservations(limit=payload.limit)

    async def reconcile_jobs_and_reservations(
        self,
        *,
        limit: int = 50,
        now: datetime | None = None,
    ) -> InternalJobReconcileResponse:
        """Sweep expired running job leases and orphan/stale credit reservations safely."""
        current_time = ensure_utc(now) if now is not None else datetime.now(UTC)
        expired_candidates = (
            await self._session.scalars(
                select(Job.id)
                .where(
                    Job.status.in_(("running", "validating")),
                    Job.lease_expires_at.is_not(None),
                    Job.lease_expires_at <= current_time,
                )
                .order_by(Job.lease_expires_at.asc(), Job.id.asc())
                .limit(limit)
            )
        ).all()

        checked_count = len(expired_candidates)
        requeued_count = 0
        failed_count = 0
        released_count = 0
        cancelled_paired_count = 0

        for candidate_id in expired_candidates:
            pre_meta = (
                await self._session.execute(
                    select(Job.document_id, Job.target_document_version_id).where(
                        Job.id == candidate_id
                    )
                )
            ).first()
            if pre_meta is None:
                continue
            pre_doc_id, pre_ver_id = pre_meta

            # Canonical lock #1: Document
            document = await self._session.scalar(
                select(Document)
                .where(Document.id == pre_doc_id, Document.deleted_at.is_(None))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            # Canonical lock #2: DocumentVersion (if docx_render bound)
            if document is not None and pre_ver_id is not None:
                await self._session.scalar(
                    select(DocumentVersion)
                    .where(
                        DocumentVersion.id == pre_ver_id,
                        DocumentVersion.document_id == document.id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            # Canonical lock #3: Job
            job = await self._session.scalar(
                select(Job)
                .where(Job.id == candidate_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                job is None
                or job.status not in ("running", "validating")
                or job.lease_expires_at is None
                or ensure_utc(job.lease_expires_at) > current_time
            ):
                await self._session.commit()
                continue

            attempt_num = max(1, job.attempt_count)
            final_status, _, is_terminal, paired_or_res = await self._resolve_job_failure_locked(
                job=job,
                document=document,
                error_code="JOB_LEASE_EXPIRED",
                safe_message="Lease eksekusi job kedaluwarsa sebelum selesai.",
                attempt_number=attempt_num,
                provider_execution_id=job.external_execution_id,
                now=current_time,
                stage="reconcile",
            )
            if final_status == "queued":
                requeued_count += 1
            elif is_terminal and final_status == "failed":
                failed_count += 1
                if job.job_type == "normalize" and paired_or_res is not None:
                    cancelled_paired_count += 1

        credit_svc = CreditService(session=self._session, settings=self._settings)
        expired_reservations = await credit_svc.reconcile_stale_reservations(
            now=current_time,
            job_liveness_checker=DbJobLivenessChecker(),
        )
        released_count += len(expired_reservations)

        await self._session.execute(
            delete(InternalRequestNonce).where(InternalRequestNonce.expires_at < current_time)
        )
        await self._session.commit()

        return InternalJobReconcileResponse(
            expired_leases_checked=checked_count,
            requeued_jobs=requeued_count,
            failed_jobs=failed_count,
            released_reservations=released_count,
            cancelled_paired_jobs=cancelled_paired_count,
        )
