"""FastAPI application for the isolated Python Worker service."""

import asyncio
import base64
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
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
    callback_url: str | None = Field(default=None, max_length=512)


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
    external_execution_id: str | None = None
    normalized_sources: list[WorkerNormalizedSourceOutput] = Field(default_factory=list)
    error_code: str | None = None
    safe_error_message: str | None = None


class WorkerNormalizeResponse(BaseModel):
    """Standardized response envelope with signed callback headers and delivery status."""

    success: Literal[True] = True
    data: WorkerNormalizeCallbackPayload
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
    callback_url: str | None = Field(default=None, max_length=512)


class WorkerRenderCallbackPayload(BaseModel):
    """Callback payload shape prepared for POST /api/v1/internal/workers/callback."""

    job_id: UUID
    job_type: Literal["docx_render"] = "docx_render"
    event_type: Literal["completed", "failed"]
    external_execution_id: str | None = None
    output_object_key: str | None = None
    error_code: str | None = None
    safe_error_message: str | None = None


class WorkerRenderDocxResponse(BaseModel):
    """Standardized render response envelope with output digest and callback status."""

    success: Literal[True] = True
    data: WorkerRenderCallbackPayload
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


async def _run_bounded_cpu_job[TResult](
    *,
    semaphore: asyncio.Semaphore,
    queue_wait_seconds: float,
    execution_timeout_seconds: float,
    fn: Callable[[], TResult],
) -> TResult:
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=queue_wait_seconds)
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="Worker capacity limit reached.") from exc

    try:
        return await asyncio.wait_for(asyncio.to_thread(fn), timeout=execution_timeout_seconds)
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="Worker processing timed out.") from exc
    finally:
        semaphore.release()


def create_worker_app(settings: WorkerSettings | None = None) -> FastAPI:
    """Create and configure the isolated Python Worker HTTP service."""
    resolved_settings = settings or get_worker_settings()

    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    application.state.replay_guard = WorkerReplayGuard(
        tolerance_seconds=resolved_settings.internal_hmac_timestamp_tolerance_seconds,
        max_entries=resolved_settings.worker_replay_guard_max_entries,
    )
    application.state.job_semaphore = asyncio.Semaphore(
        resolved_settings.worker_max_concurrent_jobs
    )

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
    ) -> WorkerNormalizeResponse:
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

        validated_cb_url: str | None = None
        if payload.callback_url is not None:
            validated_cb_url = _validate_callback_url(
                payload.callback_url, settings=active_settings
            )

        for item in payload.sources:
            _validate_base64_encoded_size(
                item.content_base64, max_decoded_bytes=active_settings.max_file_size_bytes
            )

        exec_id = f"wrk-exec-{uuid4()}"

        def _normalize_batch_sync() -> WorkerNormalizeCallbackPayload:
            normalized_items: list[WorkerNormalizedSourceOutput] = []
            for item in payload.sources:
                try:
                    raw_file = base64.b64decode(item.content_base64, validate=True)
                    result = normalize_file_bytes(
                        filename=item.filename,
                        content_type=item.content_type,
                        data=raw_file,
                        settings=active_settings,
                    )
                except NormalizationError as exc:
                    return WorkerNormalizeCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
                        external_execution_id=exec_id,
                        error_code=exc.code,
                        safe_error_message=exc.message[:255],
                    )
                except ValueError:
                    return WorkerNormalizeCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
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
                        external_execution_id=exec_id,
                        error_code="UPLOAD_REJECTED",
                        safe_error_message="Normalisasi sumber gagal diproses di worker.",
                    )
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
                external_execution_id=exec_id,
                normalized_sources=normalized_items,
            )

        semaphore: asyncio.Semaphore = application.state.job_semaphore
        callback = await _run_bounded_cpu_job(
            semaphore=semaphore,
            queue_wait_seconds=active_settings.worker_job_queue_wait_seconds,
            execution_timeout_seconds=active_settings.worker_job_timeout_seconds,
            fn=_normalize_batch_sync,
        )
        assert isinstance(callback, WorkerNormalizeCallbackPayload)

        callback_raw_body = callback.model_dump_json().encode("utf-8")
        callback_event_id = f"wrk-cb-{uuid4()}"
        callback_headers = build_worker_callback_headers(
            secret=active_settings.internal_hmac_secret,
            event_id=callback_event_id,
            canonical_path=active_settings.worker_callback_path,
            raw_body=callback_raw_body,
        )

        delivered = False
        if payload.deliver_callback:
            target_url = validated_cb_url or (
                f"{active_settings.backend_internal_base_url.rstrip('/')}"
                f"{active_settings.worker_callback_path}"
            )
            injected_client = getattr(application.state, "callback_http_client", None)
            try:
                if isinstance(injected_client, httpx.AsyncClient):
                    cb_res = await injected_client.post(
                        target_url,
                        content=callback_raw_body,
                        headers=callback_headers,
                    )
                else:
                    async with httpx.AsyncClient(
                        timeout=active_settings.worker_outbound_timeout_seconds,
                        follow_redirects=False,
                    ) as cb_client:
                        cb_res = await cb_client.post(
                            target_url,
                            content=callback_raw_body,
                            headers=callback_headers,
                        )
            except httpx.HTTPError as exc:
                raise HTTPException(
                    status_code=502,
                    detail="Failed to deliver signed callback to backend.",
                ) from exc
            if cb_res.status_code >= 400:
                raise HTTPException(
                    status_code=502,
                    detail=f"Backend callback rejected with status {cb_res.status_code}.",
                )
            delivered = True

        return WorkerNormalizeResponse(
            data=callback,
            callback_headers=callback_headers,
            callback_delivered=delivered,
        )

    @application.post("/api/v1/internal/render-docx", response_model=WorkerRenderDocxResponse)
    async def render_docx(
        request: Request,
        active_settings: Annotated[WorkerSettings, Depends(get_worker_settings)],
        x_internal_timestamp: Annotated[str | None, Header()] = None,
        x_internal_event_id: Annotated[str | None, Header()] = None,
        x_internal_signature: Annotated[str | None, Header()] = None,
    ) -> WorkerRenderDocxResponse:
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
        _validate_base64_encoded_size(
            payload.template_base64, max_decoded_bytes=active_settings.max_file_size_bytes
        )

        exec_id = f"wrk-rnd-{uuid4()}"

        def _render_sync() -> tuple[
            bytes | None, str | None, int, WorkerRenderCallbackPayload | None
        ]:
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
                )
                return rendered.docx_bytes, rendered.content_hash, rendered.size_bytes, None
            except DocxTemplateError as exc:
                return (
                    None,
                    None,
                    0,
                    WorkerRenderCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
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
                        external_execution_id=exec_id,
                        error_code="RENDER_FAILED",
                        safe_error_message="Pemrosesan render DOCX gagal di worker.",
                    ),
                )

        semaphore: asyncio.Semaphore = application.state.job_semaphore
        render_out = await _run_bounded_cpu_job(
            semaphore=semaphore,
            queue_wait_seconds=active_settings.worker_job_queue_wait_seconds,
            execution_timeout_seconds=active_settings.worker_job_timeout_seconds,
            fn=_render_sync,
        )
        rendered_bytes, content_hash, size_bytes, callback = render_out

        rendered_b64: str | None = None
        if callback is None:
            assert isinstance(rendered_bytes, bytes)
            if validated_upload_url is not None:
                upload_client = getattr(
                    application.state,
                    "upload_http_client",
                    getattr(application.state, "callback_http_client", None),
                )
                try:
                    if isinstance(upload_client, httpx.AsyncClient):
                        up_res = await upload_client.put(
                            validated_upload_url,
                            content=rendered_bytes,
                            headers={"Content-Type": _DOCX_MIME},
                        )
                    else:
                        async with httpx.AsyncClient(
                            timeout=active_settings.worker_outbound_timeout_seconds,
                            follow_redirects=False,
                        ) as up_client:
                            up_res = await up_client.put(
                                validated_upload_url,
                                content=rendered_bytes,
                                headers={"Content-Type": _DOCX_MIME},
                            )
                except httpx.HTTPError:
                    callback = WorkerRenderCallbackPayload(
                        job_id=payload.job_id,
                        event_type="failed",
                        external_execution_id=exec_id,
                        error_code="RENDER_FAILED",
                        safe_error_message=(
                            "Gagal mengunggah hasil render DOCX ke penyimpanan privat."
                        ),
                    )
                else:
                    if up_res.status_code >= 400:
                        callback = WorkerRenderCallbackPayload(
                            job_id=payload.job_id,
                            event_type="failed",
                            external_execution_id=exec_id,
                            error_code="RENDER_FAILED",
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
                external_execution_id=exec_id,
                output_object_key=payload.output_object_key,
            )

        callback_raw_body = callback.model_dump_json().encode("utf-8")
        callback_event_id = f"wrk-cb-{uuid4()}"
        callback_headers = build_worker_callback_headers(
            secret=active_settings.internal_hmac_secret,
            event_id=callback_event_id,
            canonical_path=active_settings.worker_callback_path,
            raw_body=callback_raw_body,
        )

        delivered = False
        if payload.deliver_callback:
            target_cb_url = validated_cb_url or (
                f"{active_settings.backend_internal_base_url.rstrip('/')}"
                f"{active_settings.worker_callback_path}"
            )
            injected_client = getattr(application.state, "callback_http_client", None)
            try:
                if isinstance(injected_client, httpx.AsyncClient):
                    cb_res = await injected_client.post(
                        target_cb_url,
                        content=callback_raw_body,
                        headers=callback_headers,
                    )
                else:
                    async with httpx.AsyncClient(
                        timeout=active_settings.worker_outbound_timeout_seconds,
                        follow_redirects=False,
                    ) as cb_client:
                        cb_res = await cb_client.post(
                            target_cb_url,
                            content=callback_raw_body,
                            headers=callback_headers,
                        )
            except httpx.HTTPError as exc:
                raise HTTPException(
                    status_code=502,
                    detail="Failed to deliver signed render callback to backend.",
                ) from exc
            if cb_res.status_code >= 400:
                raise HTTPException(
                    status_code=502,
                    detail=f"Backend callback rejected with status {cb_res.status_code}.",
                )
            delivered = True

        return WorkerRenderDocxResponse(
            data=callback,
            rendered_docx_base64=rendered_b64,
            content_hash=content_hash,
            size_bytes=size_bytes,
            callback_headers=callback_headers,
            callback_delivered=delivered,
        )

    return application


app = create_worker_app()
