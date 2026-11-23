"""Local-only signed object storage upload/download endpoints (disabled in staging/production)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from app.api.v1.deps import get_object_storage
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.file_validation import normalize_content_type
from app.services.storage import (
    ObjectStorageService,
    verify_download_signature,
    verify_ranged_upload_signature,
    verify_upload_signature,
)

storage_router = APIRouter(prefix="/storage", tags=["storage-local"])


@storage_router.put("/presigned-upload", status_code=200)
async def upload_presigned_local_object(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[ObjectStorageService, Depends(get_object_storage)],
    key: Annotated[str, Query(min_length=1, max_length=512)],
    expires: Annotated[int, Query()],
    sig: Annotated[str, Query(min_length=64, max_length=64)],
    max_bytes: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    """Accept direct PUT upload for local/test development after strict HMAC & size checks."""
    if settings.environment not in ("local", "test") or settings.object_storage_mode == "r2":
        raise AppError(code="NOT_FOUND", message="Endpoint tidak ditemukan.", status_code=404)

    raw_content_type = request.headers.get("content-type", "")
    normalized_mime = normalize_content_type(raw_content_type)
    if not normalized_mime:
        raise AppError(
            code="UPLOAD_REJECTED",
            message="Header Content-Type wajib disertakan.",
            status_code=422,
        )

    raw_body = await request.body()
    if len(raw_body) == 0 or len(raw_body) > settings.max_upload_file_size_bytes:
        raise AppError(
            code="UPLOAD_REJECTED",
            message="Ukuran file unggahan tidak valid atau melebihi batas maksimum.",
            status_code=422,
        )

    if max_bytes is not None:
        verify_ranged_upload_signature(
            object_key=key,
            content_type=normalized_mime,
            max_bytes=max_bytes,
            actual_size_bytes=len(raw_body),
            expires=expires,
            signature=sig,
            signing_secret=settings.internal_hmac_secret,
        )
    else:
        verify_upload_signature(
            object_key=key,
            content_type=normalized_mime,
            size_bytes=len(raw_body),
            expires=expires,
            signature=sig,
            signing_secret=settings.internal_hmac_secret,
        )
    storage.put_object(object_key=key, content=raw_body, content_type=normalized_mime)
    return Response(status_code=200)


@storage_router.get("/presigned-download", status_code=200)
async def download_presigned_local_object(
    settings: Annotated[Settings, Depends(get_settings)],
    storage: Annotated[ObjectStorageService, Depends(get_object_storage)],
    key: Annotated[str, Query(min_length=1, max_length=512)],
    filename: Annotated[str, Query(min_length=1, max_length=255)],
    expires: Annotated[int, Query()],
    sig: Annotated[str, Query(min_length=64, max_length=64)],
) -> Response:
    """Serve private stored file via short-lived signed URL for local/test development only."""
    if settings.environment not in ("local", "test") or settings.object_storage_mode == "r2":
        raise AppError(code="NOT_FOUND", message="Endpoint tidak ditemukan.", status_code=404)

    clean_name = verify_download_signature(
        object_key=key,
        filename=filename,
        expires=expires,
        signature=sig,
        signing_secret=settings.internal_hmac_secret,
    )
    stored = storage.get_object(object_key=key)
    if stored is None:
        raise AppError(
            code="NOT_FOUND",
            message="Berkas unduhan tidak ditemukan di penyimpanan.",
            status_code=404,
        )
    return Response(
        content=stored.content,
        media_type=stored.content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{clean_name}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )

