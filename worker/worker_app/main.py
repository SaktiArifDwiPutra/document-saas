"""FastAPI application for the isolated Python Worker service."""

import asyncio
import base64
import hashlib
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from docx_engine import DocxTemplateError, render_meeting_minutes_docx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from worker_app.core.config import WorkerSettings, get_worker_settings, normalize_http_origin
from worker_app.core.internal_auth import (
    WorkerAuthError,
    WorkerReplayGuard,
    build_worker_callback_headers,
    verify_internal_request,
)
from worker_app.services.normalizer import NormalizationError, normalize_file_bytes
from worker_app.services.persistence import (
    WorkerPersistenceStore,
    classify_callback_http_status,
)

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_HEX_SIG_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_LEAF_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RESERVED_SUFFIXES: tuple[str, ...] = (".meta.json", ".tmp")
_BACKEND_PRESIGNED_UPLOAD_PATH = "/api/v1/storage/presigned-upload"

logger = logging.getLogger(__name__)


class WorkerHealthData(BaseModel):
    """Minimal operational health payload for Python Worker."""

    service: str
    status: str
    version: str
    environment: str


class WorkerHealthResponse(BaseModel):
    """Standardized worker health response envelope."""

    success: Literal[True] = True
    data: WorkerHealthData


class WorkerNormalizeSourceInput(BaseModel):
    """Uploaded source payload delivered to Worker for normalization."""

    model_config = ConfigDict(extra="forbid")

    source_id: UUID
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=128)
    content_base64: str = Field(min_length=1)


class WorkerNormalizeRequest(BaseModel):
    """Batch source-normalization request bound to an active application job."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    sources: list[WorkerNormalizeSourceInput] = Field(min_length=1, max_length=10)
    deliver_callback: bool = False
    async_execution: bool = False
    callback_url: str | None = Field(default=None, max_length=512)
    attempt_number: int = Field(default=1, ge=1, le=100)
    external_execution_id: str | None = Field(default=None, min_length=1, max_length=128)
    heartbeat_url: str | None = Field(default=None, max_length=512)
    enable_heartbeat: bool | None = None


class WorkerNormalizedSourceOutput(BaseModel):
    """Normalized text entry matching FastAPI WorkerCallbackRequest."""

    source_id: UUID
    normalized_text: str
    metadata: dict[str, object]


class WorkerNormalizeCallbackPayload(BaseModel):
    """Callback payload shape prepared for POST /api/v1/internal/workers/callback."""

    job_id: UUID
    job_type: Literal["normalize"] = "normalize"
    event_type: Literal["completed", "failed"]
    outcome_id: str | None = None
    attempt_number: int = 1
    external_execution_id: str | None = None
    normalized_sources: list[WorkerNormalizedSourceOutput] = Field(default_factory=list)
    error_code: str | None = None
    safe_error_message: str | None = None


class WorkerNormalizeResponse(BaseModel):
    """Standardized response envelope with signed callback headers and delivery status."""

    success: Literal[True] = True
    status: Literal["completed", "accepted"] = "completed"
    data: WorkerNormalizeCallbackPayload | None = None
    callback_headers: dict[str, str] = Field(default_factory=dict)
    callback_delivered: bool = False


class WorkerRenderDocxRequest(BaseModel):
    """Signed DOCX render request for an approved document version and validated template."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    template_base64: str = Field(min_length=1)
    mapping: dict[str, str | None] = Field(default_factory=dict)
    structured_content: dict[str, object]
    document_metadata: dict[str, object] = Field(default_factory=dict)
    output_object_key: str = Field(min_length=1, max_length=512)
    upload_url: str | None = Field(default=None, max_length=1024)
    deliver_callback: bool = False
    async_execution: bool = False
    callback_url: str | None = Field(default=None, max_length=512)
    attempt_number: int = Field(default=1, ge=1, le=100)
    external_execution_id: str | None = Field(default=None, min_length=1, max_length=128)
    heartbeat_url: str | None = Field(default=None, max_length=512)
    enable_heartbeat: bool | None = None


class WorkerRenderCallbackPayload(BaseModel):
    """Callback payload shape prepared for POST /api/v1/internal/workers/callback."""

    job_id: UUID
    job_type: Literal["docx_render"] = "docx_render"
    event_type: Literal["completed", "failed"]
    outcome_id: str | None = None
    attempt_number: int = 1
    external_execution_id: str | None = None
    output_object_key: str | None = None
    error_code: str | None = None
    safe_error_message: str | None = None


class WorkerRenderDocxResponse(BaseModel):
    """Standardized render response envelope with output digest and callback status."""

    success: Literal[True] = True
    status: Literal["completed", "accepted"] = "completed"
    data: WorkerRenderCallbackPayload | None = None
    rendered_docx_base64: str | None = None
    content_hash: str | None = None
    size_bytes: int = 0
    callback_headers: dict[str, str] = Field(default_factory=dict)
    callback_delivered: bool = False


def _parse_internal_headers_precheck(
    *,
    x_internal_timestamp: str | None,
    x_internal_event_id: str | None,
    x_internal_signature: str | None,
) -> tuple[int, str, str]:
    if not x_internal_timestamp or not x_internal_event_id or not x_internal_signature:
        raise HTTPException(status_code=401, detail="Missing internal authentication headers.")

    cleaned_ts = x_internal_timestamp.strip()
    if len(cleaned_ts) > 20 or not cleaned_ts.isdigit():
        raise HTTPException(status_code=401, detail="Malformed internal authentication headers.")

    cleaned_event_id = x_internal_event_id.strip()
    if not _EVENT_ID_RE.fullmatch(cleaned_event_id):
        raise HTTPException(status_code=401, detail="Malformed internal authentication headers.")

    cleaned_sig = x_internal_signature.strip()
    if not _HEX_SIG_RE.fullmatch(cleaned_sig):
        raise HTTPException(status_code=401, detail="Malformed internal authentication headers.")

    return int(cleaned_ts), cleaned_event_id, cleaned_sig


def _assert_json_content_type(request: Request) -> None:
    raw_ct = request.headers.get("content-type", "")
    media_type = raw_ct.split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(status_code=415, detail="Content-Type must be application/json.")


async def _read_bounded_body(request: Request, *, max_bytes: int) -> bytes:
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        cleaned_len = raw_len.strip()
        if not cleaned_len.isdigit():
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.")
        if int(cleaned_len) > max_bytes:
            raise HTTPException(status_code=413, detail="Request payload exceeds maximum limit.")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="Request payload exceeds maximum limit.")
        chunks.append(chunk)
    return b"".join(chunks)


async def _authenticate_and_parse_request[TModel: BaseModel](
    *,
    request: Request,
    active_settings: WorkerSettings,
    replay_guard: WorkerReplayGuard,
    x_internal_timestamp: str | None,
    x_internal_event_id: str | None,
    x_internal_signature: str | None,
    max_body_bytes: int,
    model_cls: type[TModel],
) -> TModel:
    ts, event_id, sig = _parse_internal_headers_precheck(
        x_internal_timestamp=x_internal_timestamp,
        x_internal_event_id=x_internal_event_id,
        x_internal_signature=x_internal_signature,
    )
    _assert_json_content_type(request)
    raw_body = await _read_bounded_body(request, max_bytes=max_body_bytes)

    try:
        verify_internal_request(
            secret=active_settings.internal_hmac_secret,
            provided_signature=sig,
            timestamp=ts,
            event_id=event_id,
            method=request.method,
            canonical_path=request.url.path,
            raw_body=raw_body,
            tolerance_seconds=active_settings.internal_hmac_timestamp_tolerance_seconds,
            replay_guard=replay_guard,
        )
    except (ValueError, WorkerAuthError) as exc:
        raise HTTPException(status_code=401, detail="Internal authentication failed.") from exc

    try:
        return model_cls.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid request payload structure.") from exc


def _validate_base64_encoded_size(encoded: str, *, max_decoded_bytes: int) -> None:
    if any(ch.isspace() for ch in encoded):
        raise HTTPException(status_code=422, detail="Invalid base64 payload encoding.")
    max_b64_chars = ((max_decoded_bytes + 2) // 3) * 4
    if len(encoded) > max_b64_chars:
        raise HTTPException(status_code=413, detail="Encoded payload exceeds maximum byte limit.")


def _validate_artifact_output_key(output_object_key: str, *, job_id: UUID) -> None:
    if "\\" in output_object_key or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in output_object_key
    ):
        raise HTTPException(status_code=422, detail="Invalid output_object_key.")
    parts = output_object_key.split("/")
    if (
        len(parts) != 7
        or parts[0] != "workspaces"
        or parts[2] != "documents"
        or parts[4] != "artifacts"
        or parts[5] != str(job_id)
    ):
        raise HTTPException(status_code=422, detail="Invalid output_object_key scope binding.")
    try:
        UUID(parts[1])
        UUID(parts[3])
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid output_object_key UUID scope."
        ) from exc

    leaf = parts[6]
    if (
        not leaf
        or leaf in (".", "..")
        or leaf.startswith(".")
        or len(leaf) > 180
        or not _SAFE_LEAF_RE.fullmatch(leaf)
        or leaf.lower().endswith(_RESERVED_SUFFIXES)
    ):
        raise HTTPException(status_code=422, detail="Invalid output_object_key filename.")


def _validate_callback_url(callback_url: str, *, settings: WorkerSettings) -> str:
    try:
        origin = normalize_http_origin(callback_url, require_base_url=False)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid callback_url.") from exc

    parsed = urlsplit(callback_url.strip())
    if (
        origin not in settings.get_allowed_callback_origins()
        or parsed.path != settings.worker_callback_path
        or parsed.query
    ):
        raise HTTPException(status_code=422, detail="Invalid callback_url.")
    return callback_url.strip()


def _validate_upload_url(upload_url: str, *, settings: WorkerSettings) -> str:
    try:
        origin = normalize_http_origin(upload_url, require_base_url=False)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid upload_url.") from exc

    parsed = urlsplit(upload_url.strip())
    if origin not in settings.get_allowed_upload_origins():
        raise HTTPException(status_code=422, detail="Invalid upload_url.")
    backend_origin = normalize_http_origin(
        settings.backend_internal_base_url, require_base_url=True
    )
    if origin == backend_origin and parsed.path != _BACKEND_PRESIGNED_UPLOAD_PATH:
        raise HTTPException(status_code=422, detail="Invalid upload_url.")
    return upload_url.strip()


def _validate_heartbeat_url(heartbeat_url: str, *, job_id: UUID, settings: WorkerSettings) -> str:
    try:
        origin = normalize_http_origin(heartbeat_url, require_base_url=False)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid heartbeat_url.") from exc

    parsed = urlsplit(heartbeat_url.strip())
    expected_path = settings.worker_heartbeat_path.format(job_id=job_id)
    if (
        origin not in settings.get_allowed_callback_origins()
        or parsed.path != expected_path
        or parsed.query
    ):
        raise HTTPException(status_code=422, detail="Invalid heartbeat_url.")
    return heartbeat_url.strip()


def _build_worker_outcome_id(
    *,
    job_id: UUID,
    attempt_number: int,
    external_execution_id: str,
    event_type: Literal["completed", "failed"],
) -> str:
    candidate = f"out:worker:{job_id}:a{attempt_number}:{external_execution_id}:{event_type}"
    if len(candidate) <= 128:
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:24]
    return f"out:worker:{job_id}:a{attempt_number}:{digest}:{event_type}"[:128]


class LeaseCancellationError(Exception):
    """Raised cleanly inside worker execution when lease loss or shutdown aborts work."""

    def __init__(self, reason: str = "lease_lost") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class LeaseCancellationContext:
    """Thread/async cancellation coordinator bound to a single job execution attempt."""

    job_id: UUID
    attempt_number: int
    external_execution_id: str
    execution_key: str
    cancel_thread_event: threading.Event = field(default_factory=threading.Event)
    cancel_async_event: asyncio.Event = field(default_factory=asyncio.Event)
    stop_heartbeat_event: asyncio.Event = field(default_factory=asyncio.Event)
    abort_reason: str | None = None

    def is_aborted(self) -> bool:
        return self.cancel_thread_event.is_set() or self.cancel_async_event.is_set()

    def check_not_aborted(self) -> None:
        if self.cancel_thread_event.is_set():
            raise LeaseCancellationError(self.abort_reason or "lease_lost")

    def abort(self, reason: str = "lease_lost") -> None:
        if self.abort_reason is None:
            self.abort_reason = reason
        self.cancel_thread_event.set()
        self.cancel_async_event.set()
        self.stop_heartbeat_event.set()

    def stop_heartbeat(self) -> None:
        self.stop_heartbeat_event.set()


_BACKGROUND_THREAD_TASKS: set[asyncio.Task[Any]] = set()


class _PermitReleaser:
    """Guarantees an acquired capacity semaphore permit is released exactly once."""

    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self._semaphore = semaphore
        self._released = False
        self.attached_to_thread_done = False

    def release_once(self) -> None:
        if not self._released:
            self._released = True
            self._semaphore.release()


def _consume_late_task_result(fut: asyncio.Future[Any]) -> None:
    if isinstance(fut, asyncio.Task):
        _BACKGROUND_THREAD_TASKS.discard(fut)
    if fut.cancelled():
        return
    with suppress(BaseException):
        fut.exception()


def _register_thread_task(application: FastAPI, work_task: asyncio.Task[Any]) -> None:
    thread_tasks: set[asyncio.Task[Any]] | None = getattr(application.state, "thread_tasks", None)
    if thread_tasks is not None:
        thread_tasks.add(work_task)

        def _cleanup(fut: asyncio.Future[Any]) -> None:
            if isinstance(fut, asyncio.Task):
                thread_tasks.discard(fut)
            _consume_late_task_result(fut)

        work_task.add_done_callback(_cleanup)
    else:
        _BACKGROUND_THREAD_TASKS.add(work_task)
        work_task.add_done_callback(_consume_late_task_result)


async def _acquire_capacity_permit(
    *,
    semaphore: asyncio.Semaphore,
    queue_wait_seconds: float,
    application: FastAPI,
) -> _PermitReleaser:
    """Atomically reserve one capacity permit after shutdown check and before 202/work."""
    if getattr(application.state, "shutting_down", False):
        raise HTTPException(status_code=503, detail="Worker is shutting down.")
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=queue_wait_seconds)
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="Worker capacity limit reached.") from exc
    releaser = _PermitReleaser(semaphore)
    if getattr(application.state, "shutting_down", False):
        releaser.release_once()
        raise HTTPException(status_code=503, detail="Worker is shutting down.")
    return releaser


async def _run_worker_heartbeat_loop(
    *,
    ctx: LeaseCancellationContext,
    heartbeat_url: str,
    heartbeat_path: str,
    settings: WorkerSettings,
    application: FastAPI,
) -> None:
    interval = settings.worker_heartbeat_interval_seconds
    auth_error_streak = 0
    while not ctx.stop_heartbeat_event.is_set() and not ctx.is_aborted():
        try:
            await asyncio.wait_for(ctx.stop_heartbeat_event.wait(), timeout=interval)
            return
        except TimeoutError:
            pass

        if ctx.stop_heartbeat_event.is_set() or ctx.is_aborted():
            return

        hb_body = (
            f'{{"attempt_number":{ctx.attempt_number},'
            f'"external_execution_id":"{ctx.external_execution_id}"}}'
        ).encode()
        hb_nonce = f"wrk-hb-{uuid4()}"
        hb_headers = build_worker_callback_headers(
            secret=settings.internal_hmac_secret,
            event_id=hb_nonce,
            canonical_path=heartbeat_path,
            raw_body=hb_body,
        )
        hb_client = getattr(
            application.state,
            "heartbeat_http_client",
            getattr(application.state, "callback_http_client", None),
        )
        try:
            if isinstance(hb_client, httpx.AsyncClient):
                res = await hb_client.post(heartbeat_url, content=hb_body, headers=hb_headers)
            else:
                async with httpx.AsyncClient(
                    timeout=settings.worker_outbound_timeout_seconds,
                    follow_redirects=False,
                ) as client:
                    res = await client.post(heartbeat_url, content=hb_body, headers=hb_headers)
        except httpx.HTTPError as exc:
            logger.warning(
                "Worker heartbeat transport error job_id=%s exc_type=%s",
                ctx.job_id,
                type(exc).__name__,
            )
            continue

        if res.status_code in (404, 409):
            ctx.abort("lease_lost")
            return
        if 200 <= res.status_code < 300:
            auth_error_streak = 0
            continue
        if res.status_code in (401, 403, 422):
            auth_error_streak += 1
            logger.warning(
                "Worker heartbeat rejected job_id=%s status=%s streak=%s",
                ctx.job_id,
                res.status_code,
                auth_error_streak,
            )
            if auth_error_streak >= 2:
                ctx.abort("heartbeat_auth_failed")
                return
            continue
        logger.warning(
            "Worker heartbeat transient failure job_id=%s status=%s",
            ctx.job_id,
            res.status_code,
        )


async def _post_signed_callback(
    *,
    target_url: str,
    canonical_path: str,
    callback_raw_body: bytes,
    settings: WorkerSettings,
    application: FastAPI,
) -> tuple[Literal["delivered", "retryable", "terminal"], int | None, str | None, dict[str, str]]:
    """Send one signed callback HTTP POST with a fresh request_nonce and classify status."""
    injected_client = getattr(application.state, "callback_http_client", None)
    request_nonce = f"wrk-cb-{uuid4()}"
    headers = build_worker_callback_headers(
        secret=settings.internal_hmac_secret,
        event_id=request_nonce,
        canonical_path=canonical_path,
        raw_body=callback_raw_body,
    )
    try:
        if isinstance(injected_client, httpx.AsyncClient):
            cb_res = await injected_client.post(
                target_url,
                content=callback_raw_body,
                headers=headers,
            )
        else:
            async with httpx.AsyncClient(
                timeout=settings.worker_outbound_timeout_seconds,
                follow_redirects=False,
            ) as cb_client:
                cb_res = await cb_client.post(
                    target_url,
                    content=callback_raw_body,
                    headers=headers,
                )
    except httpx.HTTPError as exc:
        return "retryable", None, f"{type(exc).__name__}", headers

    classification = classify_callback_http_status(cb_res.status_code)
    err = None if classification == "delivered" else f"HTTP {cb_res.status_code}"
    return classification, cb_res.status_code, err, headers


async def _deliver_callback_with_retry(
    *,
    ctx: LeaseCancellationContext,
    target_url: str,
    callback_raw_body: bytes,
    settings: WorkerSettings,
    application: FastAPI,
) -> dict[str, str]:
    """Send signed callback with outbox recording and explicit terminal/retryable routing."""
    persistence: WorkerPersistenceStore | None = getattr(
        application.state, "persistence_store", None
    )
    max_attempts = settings.worker_callback_max_attempts
    base_delay = settings.worker_callback_retry_base_seconds
    last_headers: dict[str, str] = {}

    for attempt_idx in range(1, max_attempts + 1):
        if ctx.is_aborted():
            # Keep pending outbox durable across shutdown/cancel so restarted Worker can recover.
            if persistence is not None and ctx.abort_reason in (
                "lease_lost",
                "heartbeat_auth_failed",
            ):
                persistence.record_delivery_attempt(
                    execution_key=ctx.execution_key,
                    outcome="terminal",
                    status_code=409,
                    error=ctx.abort_reason,
                    max_attempts=settings.worker_outbox_max_delivery_attempts,
                    retry_base_seconds=settings.worker_outbox_retry_base_seconds,
                    retry_max_seconds=settings.worker_outbox_retry_max_seconds,
                )
            raise HTTPException(
                status_code=409,
                detail="Worker execution aborted after losing job lease.",
            )

        outcome, status_code, err, last_headers = await _post_signed_callback(
            target_url=target_url,
            canonical_path=settings.worker_callback_path,
            callback_raw_body=callback_raw_body,
            settings=settings,
            application=application,
        )
        if persistence is not None:
            persistence.record_delivery_attempt(
                execution_key=ctx.execution_key,
                outcome=outcome,
                status_code=status_code,
                error=err,
                max_attempts=settings.worker_outbox_max_delivery_attempts,
                retry_base_seconds=settings.worker_outbox_retry_base_seconds,
                retry_max_seconds=settings.worker_outbox_retry_max_seconds,
            )

        if outcome == "delivered":
            return last_headers
        if outcome == "terminal":
            logger.warning(
                "Worker callback terminally rejected job_id=%s attempt=%s status=%s",
                ctx.job_id,
                ctx.attempt_number,
                status_code,
            )
            raise HTTPException(
                status_code=502,
                detail=f"Backend callback rejected with status {status_code}.",
            )
        if attempt_idx >= max_attempts:
            detail_msg = (
                f"Backend callback rejected with status {status_code}."
                if status_code is not None
                else "Failed to deliver signed callback to backend."
            )
            raise HTTPException(status_code=502, detail=detail_msg)

        delay = base_delay * (2 ** (attempt_idx - 1))
        with suppress(TimeoutError):
            await asyncio.wait_for(ctx.cancel_async_event.wait(), timeout=delay)

    raise HTTPException(status_code=502, detail="Failed to deliver signed callback to backend.")


async def _run_callback_outbox_sweeper(
    *,
    application: FastAPI,
    settings: WorkerSettings,
    stop_event: asyncio.Event,
) -> None:
    """Recover and deliver durable pending Worker callbacks across restarts."""
    persistence: WorkerPersistenceStore = application.state.persistence_store
    active_executions: dict[str, LeaseCancellationContext] = application.state.active_executions
    poll_interval = settings.worker_outbox_poll_interval_seconds
    last_prune = 0.0

    while not stop_event.is_set():
        due_entries = persistence.list_due_outbox_entries(now_ts=time.time(), limit=20)
        for entry in due_entries:
            if stop_event.is_set():
                return
            if entry.execution_key in active_executions:
                continue
            try:
                safe_url = _validate_callback_url(entry.target_url, settings=settings)
            except HTTPException:
                persistence.record_delivery_attempt(
                    execution_key=entry.execution_key,
                    outcome="terminal",
                    status_code=422,
                    error="Invalid callback_url in outbox",
                    max_attempts=settings.worker_outbox_max_delivery_attempts,
                    retry_base_seconds=settings.worker_outbox_retry_base_seconds,
                    retry_max_seconds=settings.worker_outbox_retry_max_seconds,
                )
                continue

            outcome, status_code, err, _ = await _post_signed_callback(
                target_url=safe_url,
                canonical_path=entry.canonical_path,
                callback_raw_body=entry.payload_json.encode("utf-8"),
                settings=settings,
                application=application,
            )
            persistence.record_delivery_attempt(
                execution_key=entry.execution_key,
                outcome=outcome,
                status_code=status_code,
                error=err,
                max_attempts=settings.worker_outbox_max_delivery_attempts,
                retry_base_seconds=settings.worker_outbox_retry_base_seconds,
                retry_max_seconds=settings.worker_outbox_retry_max_seconds,
            )

        now_mono = time.monotonic()
        if now_mono - last_prune >= 60.0:
            last_prune = now_mono
            persistence.prune_finished_outbox(retention_seconds=settings.worker_outbox_retention_seconds)

        with suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)


async def _run_bounded_cpu_job[TResult](
    *,
    permit_releaser: _PermitReleaser,
    execution_timeout_seconds: float,
    ctx: LeaseCancellationContext,
    fn: Callable[[], TResult],
    application: FastAPI,
) -> TResult:
    """Run CPU work on thread pool while keeping permit bound until thread truly exits."""
    work_task = asyncio.create_task(asyncio.to_thread(fn))
    _register_thread_task(application, work_task)
    abort_task = asyncio.create_task(ctx.cancel_async_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {work_task, abort_task},
            timeout=execution_timeout_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if ctx.is_aborted() or (abort_task in done and work_task not in done):
            ctx.cancel_thread_event.set()
            if not work_task.done():
                permit_releaser.attached_to_thread_done = True
                work_task.add_done_callback(lambda _t: permit_releaser.release_once())
            raise HTTPException(
                status_code=409,
                detail="Worker execution aborted after losing job lease.",
            )
        if work_task not in done:
            ctx.cancel_thread_event.set()
            if not work_task.done():
                permit_releaser.attached_to_thread_done = True
                work_task.add_done_callback(lambda _t: permit_releaser.release_once())
            raise HTTPException(status_code=504, detail="Worker processing timed out.")

        try:
            result = work_task.result()
        except LeaseCancellationError as exc:
            raise HTTPException(
                status_code=409,
                detail="Worker execution aborted after losing job lease.",
            ) from exc

        if ctx.is_aborted():
            raise HTTPException(
                status_code=409,
                detail="Worker execution aborted after losing job lease.",
            )
        return result
    except asyncio.CancelledError:
        ctx.abort("cancelled")
        if not work_task.done():
            permit_releaser.attached_to_thread_done = True
            work_task.add_done_callback(lambda _t: permit_releaser.release_once())
        raise
    finally:
        abort_task.cancel()
        with suppress(asyncio.CancelledError):
            await abort_task


async def _upload_rendered_docx_with_cancel(
    *,
    ctx: LeaseCancellationContext,
    upload_url: str,
    rendered_bytes: bytes,
    settings: WorkerSettings,
    application: FastAPI,
) -> httpx.Response:
    """Execute artifact PUT upload while cancelling promptly on lease loss."""
    upload_client = getattr(
        application.state,
        "upload_http_client",
        getattr(application.state, "callback_http_client", None),
    )

    async def _do_put() -> httpx.Response:
        if isinstance(upload_client, httpx.AsyncClient):
            return await upload_client.put(
                upload_url,
                content=rendered_bytes,
                headers={"Content-Type": _DOCX_MIME},
            )
        async with httpx.AsyncClient(
            timeout=settings.worker_outbound_timeout_seconds,
            follow_redirects=False,
        ) as up_client:
            return await up_client.put(
                upload_url,
                content=rendered_bytes,
                headers={"Content-Type": _DOCX_MIME},
            )

    if ctx.is_aborted():
        raise LeaseCancellationError(ctx.abort_reason or "lease_lost")

    put_task = asyncio.create_task(_do_put())
    abort_task = asyncio.create_task(ctx.cancel_async_event.wait())
    try:
        done, _ = await asyncio.wait(
            {put_task, abort_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if ctx.is_aborted() or (abort_task in done and put_task not in done):
            put_task.cancel()
            with suppress(asyncio.CancelledError, httpx.HTTPError):
                await put_task
            raise LeaseCancellationError(ctx.abort_reason or "lease_lost")
        res = await put_task
        if ctx.is_aborted():
            raise LeaseCancellationError(ctx.abort_reason or "lease_lost")
        return res
    except asyncio.CancelledError:
        put_task.cancel()
        with suppress(asyncio.CancelledError, httpx.HTTPError):
            await put_task
        raise
    finally:
        abort_task.cancel()
        with suppress(asyncio.CancelledError):
            await abort_task


def _launch_background_execution(
    *,
    application: FastAPI,
    ctx: LeaseCancellationContext,
    permit_releaser: _PermitReleaser,
    execute_coro_factory: Callable[[], Awaitable[Any]],
) -> None:
    """Spawn a tracked 202 background execution task with deterministic cleanup & permit safety."""
    active_executions: dict[str, LeaseCancellationContext] = application.state.active_executions
    bg_tasks: set[asyncio.Task[None]] = application.state.background_execution_tasks

    async def _runner() -> None:
        with suppress(HTTPException, LeaseCancellationError):
            await execute_coro_factory()

    try:
        bg_task = asyncio.create_task(_runner())
    except Exception:
        active_executions.pop(ctx.execution_key, None)
        if not active_executions:
            application.state.all_executions_done.set()
        permit_releaser.release_once()
        raise

    bg_tasks.add(bg_task)

    def _cleanup(fut: asyncio.Future[Any]) -> None:
        if isinstance(fut, asyncio.Task):
            bg_tasks.discard(fut)
        if not fut.cancelled():
            with suppress(BaseException):
                fut.exception()

    bg_task.add_done_callback(_cleanup)


def _resolve_heartbeat_target(
    *,
    job_id: UUID,
    validated_hb_url: str | None,
    validated_cb_url: str | None,
    settings: WorkerSettings,
) -> tuple[str, str]:
    """Resolve canonical heartbeat path and target URL aligned with callback origin overrides."""
    heartbeat_path = settings.worker_heartbeat_path.format(job_id=job_id)
    if validated_hb_url is not None:
        return heartbeat_path, validated_hb_url
    if validated_cb_url is not None:
        cb_origin = normalize_http_origin(validated_cb_url, require_base_url=False)
        return heartbeat_path, f"{cb_origin}{heartbeat_path}"
    return (
        heartbeat_path,
        f"{settings.backend_internal_base_url.rstrip('/')}{heartbeat_path}",
    )


def create_worker_app(settings: WorkerSettings | None = None) -> FastAPI:
    """Create and configure the isolated Python Worker HTTP service."""
    resolved_settings = settings or get_worker_settings()
    persistence_store = WorkerPersistenceStore(resolved_settings.resolve_outbox_db_path())

    @asynccontextmanager
    async def _worker_lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.shutting_down = False
        app.state.outbox_stop_event = asyncio.Event()
        if not app.state.active_executions:
            app.state.all_executions_done.set()
        sweeper_task = asyncio.create_task(
            _run_callback_outbox_sweeper(
                application=app,
                settings=resolved_settings,
                stop_event=app.state.outbox_stop_event,
            )
        )
        app.state.outbox_sweeper_task = sweeper_task
        try:
            yield
        finally:
            app.state.shutting_down = True
            app.state.outbox_stop_event.set()
            sweeper_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await sweeper_task

            active_map: dict[str, LeaseCancellationContext] = getattr(
                app.state, "active_executions", {}
            )
            bg_tasks: set[asyncio.Task[None]] = getattr(
                app.state, "background_execution_tasks", set()
            )
            if active_map or bg_tasks:
                if active_map:
                    app.state.all_executions_done.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        app.state.all_executions_done.wait(),
                        timeout=resolved_settings.worker_shutdown_grace_seconds,
                    )

            for remaining_ctx in list(active_map.values()):
                remaining_ctx.abort("shutdown")

            pending_bg = [task for task in list(bg_tasks) if not task.done()]
            for task in pending_bg:
                task.cancel()
            if pending_bg:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        asyncio.gather(*pending_bg, return_exceptions=True),
                        timeout=1.0,
                    )

            thread_tasks: set[asyncio.Task[Any]] = getattr(app.state, "thread_tasks", set())
            pending_threads = [task for task in list(thread_tasks) if not task.done()]
            if pending_threads:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        asyncio.gather(*pending_threads, return_exceptions=True),
                        timeout=0.5,
                    )

            persistence_store.close()

    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_worker_lifespan,
    )
    application.state.persistence_store = persistence_store
    application.state.replay_guard = WorkerReplayGuard(
        tolerance_seconds=resolved_settings.internal_hmac_timestamp_tolerance_seconds,
        max_entries=resolved_settings.worker_replay_guard_max_entries,
        persistence=persistence_store,
    )
    application.state.job_semaphore = asyncio.Semaphore(
        resolved_settings.worker_max_concurrent_jobs
    )
    application.state.active_executions = {}
    application.state.background_execution_tasks = set()
    application.state.thread_tasks = set()
    application.state.all_executions_done = asyncio.Event()
    application.state.all_executions_done.set()
    application.state.shutting_down = False
    application.state.outbox_stop_event = asyncio.Event()
    application.state.outbox_sweeper_task = None

    if settings is not None:
        application.dependency_overrides[get_worker_settings] = lambda: resolved_settings

    @application.middleware("http")
    async def add_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    @application.exception_handler(Exception)
    async def handle_unexpected_worker_error(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        # Log only safe routing context + exception type without headers/bodies/documents.
        logger.error(
            "Unhandled worker error path=%s exc_type=%s",
            request.url.path,
            type(exc).__name__,
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal worker processing error."},
        )

    @application.get("/health", response_model=WorkerHealthResponse)
    @application.get("/api/v1/health", response_model=WorkerHealthResponse)
    async def get_health(
        active_settings: Annotated[WorkerSettings, Depends(get_worker_settings)],
    ) -> WorkerHealthResponse:
        return WorkerHealthResponse(
            data=WorkerHealthData(
                service="worker",
                status="ok",
                version=active_settings.app_version,
                environment=active_settings.environment,
            )
        )

    @application.post("/api/v1/internal/normalize", response_model=WorkerNormalizeResponse)
    async def normalize_sources(
        request: Request,
        active_settings: Annotated[WorkerSettings, Depends(get_worker_settings)],
        x_internal_timestamp: Annotated[str | None, Header()] = None,
        x_internal_event_id: Annotated[str | None, Header()] = None,
        x_internal_signature: Annotated[str | None, Header()] = None,
    ) -> WorkerNormalizeResponse | JSONResponse:
        if getattr(application.state, "shutting_down", False):
            raise HTTPException(status_code=503, detail="Worker is shutting down.")

        replay_guard: WorkerReplayGuard = application.state.replay_guard
        payload = await _authenticate_and_parse_request(
            request=request,
            active_settings=active_settings,
            replay_guard=replay_guard,
            x_internal_timestamp=x_internal_timestamp,
            x_internal_event_id=x_internal_event_id,
            x_internal_signature=x_internal_signature,
            max_body_bytes=active_settings.worker_max_normalize_request_bytes,
            model_cls=WorkerNormalizeRequest,
        )

        if payload.enable_heartbeat is True and not payload.external_execution_id:
            raise HTTPException(
                status_code=422,
                detail="external_execution_id is required when enable_heartbeat is true.",
            )
        if payload.async_execution and (
            not payload.deliver_callback or not payload.external_execution_id
        ):
            raise HTTPException(
                status_code=422,
                detail="async_execution requires deliver_callback=true and external_execution_id.",
            )

        validated_cb_url: str | None = None
        if payload.callback_url is not None:
            validated_cb_url = _validate_callback_url(
                payload.callback_url, settings=active_settings
            )
        validated_hb_url: str | None = None
        if payload.heartbeat_url is not None:
            validated_hb_url = _validate_heartbeat_url(
                payload.heartbeat_url, job_id=payload.job_id, settings=active_settings
            )

        for item in payload.sources:
            _validate_base64_encoded_size(
                item.content_base64, max_decoded_bytes=active_settings.max_file_size_bytes
            )

        exec_id = payload.external_execution_id or f"wrk-exec-{uuid4()}"
        attempt_num = payload.attempt_number
        ctx = LeaseCancellationContext(
            job_id=payload.job_id,
            attempt_number=attempt_num,
            external_execution_id=exec_id,
            execution_key=f"normalize:{payload.job_id}:a{attempt_num}:{exec_id}",
        )
        should_heartbeat = (
            payload.enable_heartbeat
            if payload.enable_heartbeat is not None
            else (
                (payload.deliver_callback and payload.external_execution_id is not None)
                or validated_hb_url is not None
            )
        )
        heartbeat_path, hb_target_url = _resolve_heartbeat_target(
            job_id=payload.job_id,
            validated_hb_url=validated_hb_url,
            validated_cb_url=validated_cb_url,
            settings=active_settings,
        )

        def _normalize_batch_sync() -> WorkerNormalizeCallbackPayload:
            normalized_items: list[WorkerNormalizedSourceOutput] = []
            for item in payload.sources:
                ctx.check_not_aborted()
                try:
                    raw_file = base64.b64decode(item.content_base64, validate=True)
                    result = normalize_file_bytes(
                        filename=item.filename,
                        content_type=item.content_type,
                        data=raw_file,
                        settings=active_settings,
                        cancel_check=ctx.check_not_aborted,
                    )
                except LeaseCancellationError:
                    raise
                except NormalizationError as exc:
                    return WorkerNormalizeCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
                        outcome_id=_build_worker_outcome_id(
                            job_id=payload.job_id,
                            attempt_number=attempt_num,
                            external_execution_id=exec_id,
                            event_type="failed",
                        ),
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        error_code=exc.code,
                        safe_error_message=exc.message[:255],
                    )
                except ValueError:
                    return WorkerNormalizeCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
                        outcome_id=_build_worker_outcome_id(
                            job_id=payload.job_id,
                            attempt_number=attempt_num,
                            external_execution_id=exec_id,
                            event_type="failed",
                        ),
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        error_code="UPLOAD_REJECTED",
                        safe_error_message="Payload base64 sumber unggahan tidak valid.",
                    )
                except Exception as exc:
                    logger.error(
                        "Worker normalization failed job_id=%s exc_type=%s",
                        payload.job_id,
                        type(exc).__name__,
                    )
                    return WorkerNormalizeCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
                        outcome_id=_build_worker_outcome_id(
                            job_id=payload.job_id,
                            attempt_number=attempt_num,
                            external_execution_id=exec_id,
                            event_type="failed",
                        ),
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        error_code="UPLOAD_REJECTED",
                        safe_error_message="Normalisasi sumber gagal diproses di worker.",
                    )
                ctx.check_not_aborted()
                normalized_items.append(
                    WorkerNormalizedSourceOutput(
                        source_id=item.source_id,
                        normalized_text=result.normalized_text,
                        metadata=result.metadata,
                    )
                )

            return WorkerNormalizeCallbackPayload(
                job_id=payload.job_id,
                event_type="completed",
                outcome_id=_build_worker_outcome_id(
                    job_id=payload.job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                    event_type="completed",
                ),
                attempt_number=attempt_num,
                external_execution_id=exec_id,
                normalized_sources=normalized_items,
            )

        semaphore: asyncio.Semaphore = application.state.job_semaphore
        permit_releaser = await _acquire_capacity_permit(
            semaphore=semaphore,
            queue_wait_seconds=active_settings.worker_job_queue_wait_seconds,
            application=application,
        )
        active_executions: dict[str, LeaseCancellationContext] = application.state.active_executions
        active_executions[ctx.execution_key] = ctx
        application.state.all_executions_done.clear()

        async def _execute_normalize() -> WorkerNormalizeResponse:
            heartbeat_task: asyncio.Task[None] | None = None
            try:
                if should_heartbeat:
                    heartbeat_task = asyncio.create_task(
                        _run_worker_heartbeat_loop(
                            ctx=ctx,
                            heartbeat_url=hb_target_url,
                            heartbeat_path=heartbeat_path,
                            settings=active_settings,
                            application=application,
                        )
                    )
                callback = await _run_bounded_cpu_job(
                    permit_releaser=permit_releaser,
                    execution_timeout_seconds=active_settings.worker_job_timeout_seconds,
                    ctx=ctx,
                    fn=_normalize_batch_sync,
                    application=application,
                )
                assert isinstance(callback, WorkerNormalizeCallbackPayload)
                if ctx.is_aborted():
                    raise HTTPException(
                        status_code=409,
                        detail="Worker execution aborted after losing job lease.",
                    )

                callback_raw_body = callback.model_dump_json().encode("utf-8")
                delivered = False
                if payload.deliver_callback:
                    target_url = validated_cb_url or (
                        f"{active_settings.backend_internal_base_url.rstrip('/')}"
                        f"{active_settings.worker_callback_path}"
                    )
                    if ctx.is_aborted():
                        raise HTTPException(
                            status_code=409,
                            detail="Worker execution aborted after losing job lease.",
                        )
                    persistence_store.enqueue_pending_callback(
                        execution_key=ctx.execution_key,
                        job_id=str(payload.job_id),
                        job_type="normalize",
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        outcome_id=callback.outcome_id or "",
                        target_url=target_url,
                        canonical_path=active_settings.worker_callback_path,
                        payload_json=callback_raw_body.decode("utf-8"),
                    )
                    callback_headers = await _deliver_callback_with_retry(
                        ctx=ctx,
                        target_url=target_url,
                        callback_raw_body=callback_raw_body,
                        settings=active_settings,
                        application=application,
                    )
                    delivered = True
                else:
                    callback_headers = build_worker_callback_headers(
                        secret=active_settings.internal_hmac_secret,
                        event_id=f"wrk-cb-{uuid4()}",
                        canonical_path=active_settings.worker_callback_path,
                        raw_body=callback_raw_body,
                    )

                return WorkerNormalizeResponse(
                    status="completed",
                    data=callback,
                    callback_headers=callback_headers,
                    callback_delivered=delivered,
                )
            finally:
                ctx.stop_heartbeat()
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                if heartbeat_task is not None:
                    with suppress(asyncio.CancelledError, Exception):
                        await heartbeat_task
                active_executions.pop(ctx.execution_key, None)
                if not active_executions:
                    application.state.all_executions_done.set()
                if not permit_releaser.attached_to_thread_done:
                    permit_releaser.release_once()

        if payload.async_execution:
            _launch_background_execution(
                application=application,
                ctx=ctx,
                permit_releaser=permit_releaser,
                execute_coro_factory=_execute_normalize,
            )
            accepted_resp = WorkerNormalizeResponse(
                status="accepted",
                data=None,
                callback_headers={},
                callback_delivered=False,
            )
            return JSONResponse(status_code=202, content=accepted_resp.model_dump(mode="json"))

        return await _execute_normalize()

    @application.post("/api/v1/internal/render-docx", response_model=WorkerRenderDocxResponse)
    async def render_docx(
        request: Request,
        active_settings: Annotated[WorkerSettings, Depends(get_worker_settings)],
        x_internal_timestamp: Annotated[str | None, Header()] = None,
        x_internal_event_id: Annotated[str | None, Header()] = None,
        x_internal_signature: Annotated[str | None, Header()] = None,
    ) -> WorkerRenderDocxResponse | JSONResponse:
        if getattr(application.state, "shutting_down", False):
            raise HTTPException(status_code=503, detail="Worker is shutting down.")

        replay_guard: WorkerReplayGuard = application.state.replay_guard
        payload = await _authenticate_and_parse_request(
            request=request,
            active_settings=active_settings,
            replay_guard=replay_guard,
            x_internal_timestamp=x_internal_timestamp,
            x_internal_event_id=x_internal_event_id,
            x_internal_signature=x_internal_signature,
            max_body_bytes=active_settings.worker_max_render_request_bytes,
            model_cls=WorkerRenderDocxRequest,
        )

        if payload.enable_heartbeat is True and not payload.external_execution_id:
            raise HTTPException(
                status_code=422,
                detail="external_execution_id is required when enable_heartbeat is true.",
            )
        if payload.async_execution and (
            not payload.deliver_callback or not payload.external_execution_id
        ):
            raise HTTPException(
                status_code=422,
                detail="async_execution requires deliver_callback=true and external_execution_id.",
            )

        _validate_artifact_output_key(payload.output_object_key, job_id=payload.job_id)
        validated_cb_url: str | None = None
        if payload.callback_url is not None:
            validated_cb_url = _validate_callback_url(
                payload.callback_url, settings=active_settings
            )
        validated_upload_url: str | None = None
        if payload.upload_url is not None:
            validated_upload_url = _validate_upload_url(
                payload.upload_url, settings=active_settings
            )
        validated_hb_url: str | None = None
        if payload.heartbeat_url is not None:
            validated_hb_url = _validate_heartbeat_url(
                payload.heartbeat_url, job_id=payload.job_id, settings=active_settings
            )
        _validate_base64_encoded_size(
            payload.template_base64, max_decoded_bytes=active_settings.max_file_size_bytes
        )

        exec_id = payload.external_execution_id or f"wrk-rnd-{uuid4()}"
        attempt_num = payload.attempt_number
        ctx = LeaseCancellationContext(
            job_id=payload.job_id,
            attempt_number=attempt_num,
            external_execution_id=exec_id,
            execution_key=f"docx_render:{payload.job_id}:a{attempt_num}:{exec_id}",
        )
        should_heartbeat = (
            payload.enable_heartbeat
            if payload.enable_heartbeat is not None
            else (
                (payload.deliver_callback and payload.external_execution_id is not None)
                or validated_hb_url is not None
            )
        )
        heartbeat_path, hb_target_url = _resolve_heartbeat_target(
            job_id=payload.job_id,
            validated_hb_url=validated_hb_url,
            validated_cb_url=validated_cb_url,
            settings=active_settings,
        )

        def _render_sync() -> tuple[
            bytes | None, str | None, int, WorkerRenderCallbackPayload | None
        ]:
            ctx.check_not_aborted()
            try:
                template_bytes = base64.b64decode(payload.template_base64, validate=True)
                rendered = render_meeting_minutes_docx(
                    template_bytes=template_bytes,
                    mapping=payload.mapping,
                    structured_content=payload.structured_content,
                    document_metadata=payload.document_metadata,
                    max_file_size_bytes=active_settings.max_file_size_bytes,
                    max_archive_expansion_ratio=active_settings.max_archive_expansion_ratio,
                    max_zip_entries=active_settings.max_zip_entries,
                    cancel_check=ctx.check_not_aborted,
                )
                ctx.check_not_aborted()
                return rendered.docx_bytes, rendered.content_hash, rendered.size_bytes, None
            except LeaseCancellationError:
                raise
            except DocxTemplateError as exc:
                return (
                    None,
                    None,
                    0,
                    WorkerRenderCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
                        outcome_id=_build_worker_outcome_id(
                            job_id=payload.job_id,
                            attempt_number=attempt_num,
                            external_execution_id=exec_id,
                            event_type="failed",
                        ),
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        error_code=exc.code,
                        safe_error_message=exc.message[:255],
                    ),
                )
            except ValueError:
                return (
                    None,
                    None,
                    0,
                    WorkerRenderCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
                        outcome_id=_build_worker_outcome_id(
                            job_id=payload.job_id,
                            attempt_number=attempt_num,
                            external_execution_id=exec_id,
                            event_type="failed",
                        ),
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        error_code="TEMPLATE_INVALID",
                        safe_error_message="Payload base64 templat DOCX tidak valid.",
                    ),
                )
            except Exception as exc:
                logger.error(
                    "Worker DOCX render failed job_id=%s exc_type=%s",
                    payload.job_id,
                    type(exc).__name__,
                )
                return (
                    None,
                    None,
                    0,
                    WorkerRenderCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
                        outcome_id=_build_worker_outcome_id(
                            job_id=payload.job_id,
                            attempt_number=attempt_num,
                            external_execution_id=exec_id,
                            event_type="failed",
                        ),
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        error_code="RENDER_FAILED",
                        safe_error_message="Pemrosesan render DOCX gagal di worker.",
                    ),
                )

        semaphore: asyncio.Semaphore = application.state.job_semaphore
        permit_releaser = await _acquire_capacity_permit(
            semaphore=semaphore,
            queue_wait_seconds=active_settings.worker_job_queue_wait_seconds,
            application=application,
        )
        active_executions: dict[str, LeaseCancellationContext] = application.state.active_executions
        active_executions[ctx.execution_key] = ctx
        application.state.all_executions_done.clear()

        async def _execute_render() -> WorkerRenderDocxResponse:
            heartbeat_task: asyncio.Task[None] | None = None
            try:
                if should_heartbeat:
                    heartbeat_task = asyncio.create_task(
                        _run_worker_heartbeat_loop(
                            ctx=ctx,
                            heartbeat_url=hb_target_url,
                            heartbeat_path=heartbeat_path,
                            settings=active_settings,
                            application=application,
                        )
                    )
                render_out = await _run_bounded_cpu_job(
                    permit_releaser=permit_releaser,
                    execution_timeout_seconds=active_settings.worker_job_timeout_seconds,
                    ctx=ctx,
                    fn=_render_sync,
                    application=application,
                )
                rendered_bytes, content_hash, size_bytes, callback = render_out

                if ctx.is_aborted():
                    raise HTTPException(
                        status_code=409,
                        detail="Worker execution aborted after losing job lease.",
                    )

                rendered_b64: str | None = None
                if callback is None:
                    assert isinstance(rendered_bytes, bytes)
                    if validated_upload_url is not None:
                        try:
                            up_res = await _upload_rendered_docx_with_cancel(
                                ctx=ctx,
                                upload_url=validated_upload_url,
                                rendered_bytes=rendered_bytes,
                                settings=active_settings,
                                application=application,
                            )
                        except LeaseCancellationError as exc:
                            raise HTTPException(
                                status_code=409,
                                detail="Worker execution aborted after losing job lease.",
                            ) from exc
                        except httpx.HTTPError:
                            callback = WorkerRenderCallbackPayload(
                                job_id=payload.job_id,
                                event_type="failed",
                                outcome_id=_build_worker_outcome_id(
                                    job_id=payload.job_id,
                                    attempt_number=attempt_num,
                                    external_execution_id=exec_id,
                                    event_type="failed",
                                ),
                                attempt_number=attempt_num,
                                external_execution_id=exec_id,
                                error_code="STORAGE_TRANSIENT_ERROR",
                                safe_error_message=(
                                    "Gagal mengunggah hasil render DOCX ke penyimpanan privat."
                                ),
                            )
                        else:
                            if up_res.status_code >= 400:
                                callback = WorkerRenderCallbackPayload(
                                    job_id=payload.job_id,
                                    event_type="failed",
                                    outcome_id=_build_worker_outcome_id(
                                        job_id=payload.job_id,
                                        attempt_number=attempt_num,
                                        external_execution_id=exec_id,
                                        event_type="failed",
                                    ),
                                    attempt_number=attempt_num,
                                    external_execution_id=exec_id,
                                    error_code="STORAGE_TRANSIENT_ERROR",
                                    safe_error_message=(
                                        "Gagal mengunggah hasil render DOCX ke penyimpanan privat."
                                    ),
                                )
                    else:
                        rendered_b64 = base64.b64encode(rendered_bytes).decode("ascii")

                if callback is None:
                    callback = WorkerRenderCallbackPayload(
                        job_id=payload.job_id,
                        event_type="completed",
                        outcome_id=_build_worker_outcome_id(
                            job_id=payload.job_id,
                            attempt_number=attempt_num,
                            external_execution_id=exec_id,
                            event_type="completed",
                        ),
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        output_object_key=payload.output_object_key,
                    )

                if ctx.is_aborted():
                    raise HTTPException(
                        status_code=409,
                        detail="Worker execution aborted after losing job lease.",
                    )

                callback_raw_body = callback.model_dump_json().encode("utf-8")
                delivered = False
                if payload.deliver_callback:
                    target_cb_url = validated_cb_url or (
                        f"{active_settings.backend_internal_base_url.rstrip('/')}"
                        f"{active_settings.worker_callback_path}"
                    )
                    if ctx.is_aborted():
                        raise HTTPException(
                            status_code=409,
                            detail="Worker execution aborted after losing job lease.",
                        )
                    persistence_store.enqueue_pending_callback(
                        execution_key=ctx.execution_key,
                        job_id=str(payload.job_id),
                        job_type="docx_render",
                        attempt_number=attempt_num,
                        external_execution_id=exec_id,
                        outcome_id=callback.outcome_id or "",
                        target_url=target_cb_url,
                        canonical_path=active_settings.worker_callback_path,
                        payload_json=callback_raw_body.decode("utf-8"),
                    )
                    callback_headers = await _deliver_callback_with_retry(
                        ctx=ctx,
                        target_url=target_cb_url,
                        callback_raw_body=callback_raw_body,
                        settings=active_settings,
                        application=application,
                    )
                    delivered = True
                else:
                    callback_headers = build_worker_callback_headers(
                        secret=active_settings.internal_hmac_secret,
                        event_id=f"wrk-cb-{uuid4()}",
                        canonical_path=active_settings.worker_callback_path,
                        raw_body=callback_raw_body,
                    )

                return WorkerRenderDocxResponse(
                    status="completed",
                    data=callback,
                    rendered_docx_base64=rendered_b64,
                    content_hash=content_hash,
                    size_bytes=size_bytes,
                    callback_headers=callback_headers,
                    callback_delivered=delivered,
                )
            finally:
                ctx.stop_heartbeat()
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                if heartbeat_task is not None:
                    with suppress(asyncio.CancelledError, Exception):
                        await heartbeat_task
                active_executions.pop(ctx.execution_key, None)
                if not active_executions:
                    application.state.all_executions_done.set()
                if not permit_releaser.attached_to_thread_done:
                    permit_releaser.release_once()

        if payload.async_execution:
            _launch_background_execution(
                application=application,
                ctx=ctx,
                permit_releaser=permit_releaser,
                execute_coro_factory=_execute_render,
            )
            accepted_rnd_resp = WorkerRenderDocxResponse(
                status="accepted",
                data=None,
                rendered_docx_base64=None,
                content_hash=None,
                size_bytes=0,
                callback_headers={},
                callback_delivered=False,
            )
            return JSONResponse(status_code=202, content=accepted_rnd_resp.model_dump(mode="json"))

        return await _execute_render()

    return application


app = create_worker_app()
