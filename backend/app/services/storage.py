"""Object storage abstraction, LocalDiskObjectStorage, and signed URL helpers (M5/M8)."""

import contextlib
import fcntl
import hashlib
import hmac
import inspect
import json
import os
import re
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import quote
from uuid import UUID, uuid4

from app.core.errors import AppError
from app.core.file_validation import sanitize_filename

_SEGMENT_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RESERVED_SUFFIXES: tuple[str, ...] = (".meta.json", ".tmp")
_MAX_SEGMENT_LENGTH = 180


@dataclass(frozen=True, slots=True)
class PresignedUploadIntent:
    """Short-lived direct upload instructions bound to a workspace-scoped object key."""

    object_key: str
    upload_url: str
    method: Literal["PUT"]
    required_headers: dict[str, str]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PresignedDownloadUrl:
    """Short-lived download URL instructions bound to an immutable artifact key."""

    object_key: str
    download_url: str
    filename: str
    content_type: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class StoredObjectMetadata:
    """Non-body metadata and SHA-256 integrity digest of a stored private object."""

    object_key: str
    content_type: str
    size_bytes: int
    content_hash: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class StoredObject:
    """Stored private object payload and declared content type."""

    object_key: str
    content: bytes
    content_type: str
    size_bytes: int
    created_at: datetime
    content_hash: str = ""

    def __post_init__(self) -> None:
        if not self.content_hash:
            object.__setattr__(
                self, "content_hash", hashlib.sha256(self.content).hexdigest()
            )


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_object_key_parts(object_key: str) -> list[str]:
    """Enforce strict POSIX-safe relative object key grammar before any filesystem call."""
    if (
        not isinstance(object_key, str)
        or not object_key
        or len(object_key) > 512
        or _has_control_chars(object_key)
        or "\\" in object_key
        or object_key.startswith("/")
        or object_key.endswith("/")
        or "//" in object_key
    ):
        raise AppError(
            code="UPLOAD_REJECTED",
            message="Object key penyimpanan tidak valid.",
            status_code=422,
        )
    parts = object_key.split("/")
    if not (1 <= len(parts) <= 10):
        raise AppError(
            code="UPLOAD_REJECTED",
            message="Struktur kedalaman object key penyimpanan tidak valid.",
            status_code=422,
        )
    for seg in parts:
        if (
            seg in ("", ".", "..")
            or seg.startswith(".")
            or len(seg) > _MAX_SEGMENT_LENGTH
            or not _SEGMENT_SAFE_RE.fullmatch(seg)
        ):
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Segmen object key penyimpanan mengandung karakter tidak diizinkan.",
                status_code=422,
            )
        if seg.lower().endswith(_RESERVED_SUFFIXES):
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Ekstensi object key internal tidak diizinkan.",
                status_code=422,
            )
    return parts


def build_signed_upload_url(
    *,
    object_key: str,
    content_type: str,
    size_bytes: int,
    signing_secret: str,
    endpoint_base_url: str,
    ttl_seconds: int = 300,
) -> PresignedUploadIntent:
    """Create a short-lived HMAC-signed PUT upload URL matching UploadIntentResponse."""
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    expires_ts = int(expires_at.timestamp())
    payload = f"PUT:{object_key}:{content_type}:{size_bytes}:{expires_ts}".encode()
    sig = hmac.new(signing_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    base = endpoint_base_url.rstrip("/")
    upload_url = (
        f"{base}/storage/presigned-upload"
        f"?key={quote(object_key, safe='')}"
        f"&expires={expires_ts}"
        f"&sig={sig}"
    )
    return PresignedUploadIntent(
        object_key=object_key,
        upload_url=upload_url,
        method="PUT",
        required_headers={"Content-Type": content_type},
        expires_at=expires_at,
    )


def verify_upload_signature(
    *,
    object_key: str,
    content_type: str,
    size_bytes: int,
    expires: int,
    signature: str,
    signing_secret: str,
) -> None:
    """Verify HMAC signature and expiry for local signed uploads in constant time."""
    if expires < int(datetime.now(UTC).timestamp()):
        raise AppError(
            code="FORBIDDEN",
            message="Tautan unggahan telah kedaluwarsa.",
            status_code=403,
        )
    payload = f"PUT:{object_key}:{content_type}:{size_bytes}:{expires}".encode()
    expected_sig = hmac.new(signing_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(expected_sig, signature.strip().lower()):
        raise AppError(
            code="FORBIDDEN",
            message="Tanda tangan tautan unggahan tidak valid.",
            status_code=403,
        )


def build_signed_ranged_upload_url(
    *,
    object_key: str,
    content_type: str,
    max_bytes: int,
    signing_secret: str,
    endpoint_base_url: str,
    ttl_seconds: int = 300,
) -> PresignedUploadIntent:
    """Create a short-lived HMAC-signed PUT URL bounded by max_bytes (for Worker renders)."""
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    expires_ts = int(expires_at.timestamp())
    payload = f"PUT_RANGE:{object_key}:{content_type}:{max_bytes}:{expires_ts}".encode()
    sig = hmac.new(signing_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    base = endpoint_base_url.rstrip("/")
    upload_url = (
        f"{base}/storage/presigned-upload"
        f"?key={quote(object_key, safe='')}"
        f"&max_bytes={max_bytes}"
        f"&expires={expires_ts}"
        f"&sig={sig}"
    )
    return PresignedUploadIntent(
        object_key=object_key,
        upload_url=upload_url,
        method="PUT",
        required_headers={"Content-Type": content_type},
        expires_at=expires_at,
    )


def verify_ranged_upload_signature(
    *,
    object_key: str,
    content_type: str,
    max_bytes: int,
    actual_size_bytes: int,
    expires: int,
    signature: str,
    signing_secret: str,
) -> None:
    """Verify ranged-size HMAC signature, expiry, and actual byte limit in constant time."""
    if expires < int(datetime.now(UTC).timestamp()):
        raise AppError(
            code="FORBIDDEN",
            message="Tautan unggahan telah kedaluwarsa.",
            status_code=403,
        )
    if actual_size_bytes <= 0 or actual_size_bytes > max_bytes:
        raise AppError(
            code="UPLOAD_REJECTED",
            message="Ukuran unggahan melebihi batas maksimum yang ditandatangani.",
            status_code=422,
        )
    payload = f"PUT_RANGE:{object_key}:{content_type}:{max_bytes}:{expires}".encode()
    expected_sig = hmac.new(signing_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(expected_sig, signature.strip().lower()):
        raise AppError(
            code="FORBIDDEN",
            message="Tanda tangan tautan unggahan tidak valid.",
            status_code=403,
        )


def build_signed_download_url(
    *,
    object_key: str,
    filename: str,
    content_type: str,
    signing_secret: str,
    endpoint_base_url: str,
    ttl_seconds: int = 300,
) -> PresignedDownloadUrl:
    """Create a short-lived HMAC-signed GET download URL bound to key, filename & expiry."""
    clean_filename = sanitize_filename(filename)
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)
    expires_ts = int(expires_at.timestamp())
    payload = f"GET:{object_key}:{clean_filename}:{expires_ts}".encode()
    sig = hmac.new(signing_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    base = endpoint_base_url.rstrip("/")
    download_url = (
        f"{base}/storage/presigned-download"
        f"?key={quote(object_key, safe='')}"
        f"&filename={quote(clean_filename, safe='')}"
        f"&expires={expires_ts}"
        f"&sig={sig}"
    )
    return PresignedDownloadUrl(
        object_key=object_key,
        download_url=download_url,
        filename=clean_filename,
        content_type=content_type,
        expires_at=expires_at,
    )


def verify_download_signature(
    *,
    object_key: str,
    filename: str,
    expires: int,
    signature: str,
    signing_secret: str,
) -> str:
    """Verify HMAC signature and expiry for local signed downloads in constant time."""
    if expires < int(datetime.now(UTC).timestamp()):
        raise AppError(
            code="FORBIDDEN",
            message="Tautan unduhan telah kedaluwarsa.",
            status_code=403,
        )
    clean_filename = sanitize_filename(filename)
    payload = f"GET:{object_key}:{clean_filename}:{expires}".encode()
    expected_sig = hmac.new(signing_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(expected_sig, signature.strip().lower()):
        raise AppError(
            code="FORBIDDEN",
            message="Tanda tangan tautan unduhan tidak valid.",
            status_code=403,
        )
    return clean_filename


class ObjectStorageService(Protocol):
    """Unified protocol supporting InMemory, LocalDisk, and future Cloudflare R2 adapters."""

    def build_document_source_key(
        self,
        *,
        workspace_id: UUID,
        document_id: UUID,
        filename: str,
    ) -> str:
        """Construct a random workspace- and document-bound source object key."""
        ...

    def verify_document_source_key(
        self,
        *,
        object_key: str,
        workspace_id: UUID,
        document_id: UUID,
    ) -> None:
        """Reject object keys not scoped to (workspace_id, document_id) source uploads."""
        ...

    def build_template_key(
        self,
        *,
        workspace_id: UUID,
        filename: str,
    ) -> str:
        """Construct a random workspace-bound template object key."""
        ...

    def verify_template_key(
        self,
        *,
        object_key: str,
        workspace_id: UUID,
    ) -> None:
        """Reject template object keys not scoped to workspace_id."""
        ...

    def build_artifact_key(
        self,
        *,
        workspace_id: UUID,
        document_id: UUID,
        job_id: UUID,
        filename: str,
        attempt_number: int | None = None,
        execution_tag: str | None = None,
    ) -> str:
        """Construct a deterministic job-bound (and optionally attempt-scoped) artifact key."""
        ...

    def verify_artifact_key(
        self,
        *,
        object_key: str,
        workspace_id: UUID,
        document_id: UUID,
        job_id: UUID,
    ) -> None:
        """Reject artifact keys not scoped to (workspace_id, document_id, job_id)."""
        ...

    def create_upload_intent(
        self,
        *,
        object_key: str,
        content_type: str,
        size_bytes: int,
        signing_secret: str,
        endpoint_base_url: str,
        ttl_seconds: int = 300,
    ) -> PresignedUploadIntent:
        """Issue short-lived upload instructions bound to object_key."""
        ...

    def create_download_url(
        self,
        *,
        object_key: str,
        filename: str,
        content_type: str,
        signing_secret: str,
        endpoint_base_url: str,
        ttl_seconds: int = 300,
    ) -> PresignedDownloadUrl:
        """Issue short-lived download instructions bound to object_key and filename."""
        ...

    def put_object(self, *, object_key: str, content: bytes, content_type: str) -> StoredObject:
        """Persist raw bytes and content type at object_key."""
        ...

    def get_object(self, *, object_key: str) -> StoredObject | None:
        """Fetch stored object bytes or return None when absent."""
        ...

    def get_object_metadata(self, *, object_key: str) -> StoredObjectMetadata | None:
        """Return object metadata without reading payload bytes when possible."""
        ...

    def object_exists(self, *, object_key: str) -> bool:
        """Return True iff object_key exists as a readable regular stored object."""
        ...

    def delete_object(self, *, object_key: str) -> bool:
        """Idempotently delete object_key if present; return True if removed."""
        ...


class _BaseKeyValidationMixin:
    """Shared strict key builders and tenant ownership verifiers across storage backends."""

    def build_document_source_key(
        self,
        *,
        workspace_id: UUID,
        document_id: UUID,
        filename: str,
    ) -> str:
        clean = sanitize_filename(filename)
        return f"workspaces/{workspace_id}/documents/{document_id}/sources/{uuid4()}/{clean}"

    def verify_document_source_key(
        self,
        *,
        object_key: str,
        workspace_id: UUID,
        document_id: UUID,
    ) -> None:
        _validate_object_key_parts(object_key)
        expected_prefix = f"workspaces/{workspace_id}/documents/{document_id}/sources/"
        if not object_key.startswith(expected_prefix) or len(object_key) <= len(expected_prefix):
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Object key sumber dokumen tidak valid untuk workspace atau dokumen ini.",
                status_code=422,
            )

    def build_template_key(
        self,
        *,
        workspace_id: UUID,
        filename: str,
    ) -> str:
        clean = sanitize_filename(filename)
        return f"workspaces/{workspace_id}/templates/{uuid4()}/{clean}"

    def verify_template_key(
        self,
        *,
        object_key: str,
        workspace_id: UUID,
    ) -> None:
        _validate_object_key_parts(object_key)
        expected_prefix = f"workspaces/{workspace_id}/templates/"
        if not object_key.startswith(expected_prefix) or len(object_key) <= len(expected_prefix):
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Object key templat tidak valid untuk workspace ini.",
                status_code=422,
            )

    def build_artifact_key(
        self,
        *,
        workspace_id: UUID,
        document_id: UUID,
        job_id: UUID,
        filename: str,
        attempt_number: int | None = None,
        execution_tag: str | None = None,
    ) -> str:
        clean = sanitize_filename(filename)
        if attempt_number is not None:
            safe_tag = re.sub(r"[^A-Za-z0-9_-]", "", (execution_tag or "")[-12:])
            prefix = f"a{attempt_number}_{safe_tag}_" if safe_tag else f"a{attempt_number}_"
            max_clean_len = max(16, _MAX_SEGMENT_LENGTH - len(prefix))
            if len(clean) > max_clean_len:
                stem, dot, ext = clean.rpartition(".")
                if dot and len(ext) <= 10:
                    clean = f"{stem[: max_clean_len - len(ext) - 1]}.{ext}"
                else:
                    clean = clean[:max_clean_len]
            clean = f"{prefix}{clean}"
        return f"workspaces/{workspace_id}/documents/{document_id}/artifacts/{job_id}/{clean}"

    def verify_artifact_key(
        self,
        *,
        object_key: str,
        workspace_id: UUID,
        document_id: UUID,
        job_id: UUID,
    ) -> None:
        _validate_object_key_parts(object_key)
        expected_prefix = f"workspaces/{workspace_id}/documents/{document_id}/artifacts/{job_id}/"
        if not object_key.startswith(expected_prefix) or len(object_key) <= len(expected_prefix):
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Object key hasil render tidak valid untuk dokumen atau job ini.",
                status_code=422,
            )


class InMemoryObjectStorage(_BaseKeyValidationMixin):
    """Isolated in-memory object store for automated test suites."""

    def __init__(self) -> None:
        self._objects: dict[str, StoredObject] = {}

    def clear(self) -> None:
        """Reset all stored objects between isolated unit tests."""
        self._objects.clear()

    def create_upload_intent(
        self,
        *,
        object_key: str,
        content_type: str,
        size_bytes: int,
        signing_secret: str,
        endpoint_base_url: str,
        ttl_seconds: int = 300,
    ) -> PresignedUploadIntent:
        _validate_object_key_parts(object_key)
        return build_signed_upload_url(
            object_key=object_key,
            content_type=content_type,
            size_bytes=size_bytes,
            signing_secret=signing_secret,
            endpoint_base_url=endpoint_base_url,
            ttl_seconds=ttl_seconds,
        )

    def create_download_url(
        self,
        *,
        object_key: str,
        filename: str,
        content_type: str,
        signing_secret: str,
        endpoint_base_url: str,
        ttl_seconds: int = 300,
    ) -> PresignedDownloadUrl:
        _validate_object_key_parts(object_key)
        return build_signed_download_url(
            object_key=object_key,
            filename=filename,
            content_type=content_type,
            signing_secret=signing_secret,
            endpoint_base_url=endpoint_base_url,
            ttl_seconds=ttl_seconds,
        )

    def put_object(self, *, object_key: str, content: bytes, content_type: str) -> StoredObject:
        _validate_object_key_parts(object_key)
        obj = StoredObject(
            object_key=object_key,
            content=content,
            content_type=content_type,
            size_bytes=len(content),
            created_at=datetime.now(UTC),
            content_hash=hashlib.sha256(content).hexdigest(),
        )
        self._objects[object_key] = obj
        return obj

    def get_object(self, *, object_key: str) -> StoredObject | None:
        _validate_object_key_parts(object_key)
        return self._objects.get(object_key)

    def get_object_metadata(self, *, object_key: str) -> StoredObjectMetadata | None:
        _validate_object_key_parts(object_key)
        obj = self._objects.get(object_key)
        if obj is None:
            return None
        return StoredObjectMetadata(
            object_key=obj.object_key,
            content_type=obj.content_type,
            size_bytes=obj.size_bytes,
            content_hash=obj.content_hash,
            created_at=obj.created_at,
        )

    def object_exists(self, *, object_key: str) -> bool:
        _validate_object_key_parts(object_key)
        return object_key in self._objects

    def delete_object(self, *, object_key: str) -> bool:
        _validate_object_key_parts(object_key)
        return self._objects.pop(object_key, None) is not None


class LocalDiskObjectStorage(_BaseKeyValidationMixin):
    """Descriptor-anchored local disk object storage for local/test development only.

    Anchors an opened root directory descriptor walked component-by-component from `/` using
    dir_fd + O_NOFOLLOW + O_DIRECTORY + O_CLOEXEC, preventing post-init ancestor symlink swaps,
    intermediate/leaf symlink traversal, and TOCTOU races. Fails closed off Linux or without
    required POSIX primitives.
    """

    def __init__(
        self,
        root_dir: str | Path,
        *,
        environment: str = "local",
        _race_hook: Callable[[str], None] | None = None,
    ) -> None:
        self._root_fd: int = -1
        self._root_dev_ino: tuple[int, int] = (-1, -1)
        self._race_hook = _race_hook
        if environment not in ("local", "test"):
            raise RuntimeError(
                "LocalDiskObjectStorage is permitted only in local or test environments."
            )
        self._assert_linux_and_posix_primitives()
        self._root_path = Path(root_dir)
        self._open_and_anchor_root(root_dir)

    def _invoke_race_hook(self, stage: str) -> None:
        if self._race_hook is not None:
            self._race_hook(stage)

    @property
    def is_closed(self) -> bool:
        """Return True after close() releases the anchored root directory descriptor."""
        return self._root_fd < 0

    def close(self) -> None:
        """Close the anchored root directory descriptor idempotently."""
        fd = self._root_fd
        self._root_fd = -1
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)

    def __enter__(self) -> "LocalDiskObjectStorage":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    @staticmethod
    def _assert_linux_and_posix_primitives() -> None:
        if not sys.platform.startswith("linux"):
            raise RuntimeError(
                f"LocalDiskObjectStorage requires Linux descriptor security; got {sys.platform}."
            )
        required_flags = ("O_NOFOLLOW", "O_DIRECTORY", "O_CLOEXEC", "O_EXCL", "O_NONBLOCK")
        for flag_name in required_flags:
            if getattr(os, flag_name, None) is None:
                raise RuntimeError(
                    f"Required POSIX security flag os.{flag_name} is unavailable; failing closed."
                )
        if getattr(fcntl, "F_DUPFD_CLOEXEC", None) is None:
            raise RuntimeError(
                "Required fcntl.F_DUPFD_CLOEXEC primitive is unavailable; failing closed."
            )
        for fn in (os.open, os.mkdir, os.stat, os.unlink, os.rename):
            if fn not in os.supports_dir_fd:
                raise RuntimeError(
                    f"Required dir_fd primitive for {fn.__name__} is unavailable; failing closed."
                )
        replace_params = inspect.signature(os.replace).parameters
        if "src_dir_fd" not in replace_params or "dst_dir_fd" not in replace_params:
            raise RuntimeError("Required src_dir_fd/dst_dir_fd on os.replace is unavailable.")
        if os.stat not in os.supports_follow_symlinks:
            raise RuntimeError(
                "Required follow_symlinks=False primitive for os.stat is unavailable."
            )

    @staticmethod
    def _parse_lexical_root_segments(root_dir: str | Path) -> list[str]:
        root_str = os.fspath(root_dir)
        if not root_str or _has_control_chars(root_str) or "\\" in root_str:
            raise RuntimeError("Invalid local object storage root path.")

        raw_segments = [s for s in root_str.split("/") if s not in ("", ".")]
        if ".." in raw_segments:
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Jalur root penyimpanan lokal tidak boleh mengandung traversal '..'.",
                status_code=422,
            )

        if root_str.startswith("/"):
            segments = raw_segments
        else:
            cwd = os.getcwd()
            if _has_control_chars(cwd) or not cwd.startswith("/"):
                raise RuntimeError("Invalid working directory for local storage root.")
            cwd_segments = [s for s in cwd.split("/") if s not in ("", ".")]
            if ".." in cwd_segments:
                raise RuntimeError("Working directory contains unsafe '..' segment.")
            segments = cwd_segments + raw_segments

        if not segments:
            raise RuntimeError("Local object storage root cannot be filesystem root '/'.")
        return segments

    def _open_and_anchor_root(self, root_dir: str | Path) -> None:
        segments = self._parse_lexical_root_segments(root_dir)
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        cur_fd = os.open("/", dir_flags)
        try:
            for seg in segments:
                self._invoke_race_hook(f"root_before_open:{seg}")
                self._invoke_race_hook("root_before_open")
                try:
                    next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
                except FileNotFoundError:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(seg, 0o700, dir_fd=cur_fd)
                    self._invoke_race_hook(f"root_after_mkdir:{seg}")
                    self._invoke_race_hook("root_after_mkdir")
                    next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)

                try:
                    if not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                        os.close(next_fd)
                        raise AppError(
                            code="UPLOAD_REJECTED",
                            message="Komponen direktori root penyimpanan lokal tidak valid.",
                            status_code=422,
                        )
                except Exception:
                    with contextlib.suppress(OSError):
                        os.close(next_fd)
                    raise
                os.close(cur_fd)
                cur_fd = next_fd

            root_st = os.fstat(cur_fd)
            if not stat.S_ISDIR(root_st.st_mode):
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Root penyimpanan lokal bukan direktori.",
                    status_code=422,
                )
            self._root_dev_ino = (root_st.st_dev, root_st.st_ino)
            self._root_fd = cur_fd
            cur_fd = -1
        except OSError as exc:
            raise AppError(
                code="UPLOAD_REJECTED",
                message=(
                    "Direktori root penyimpanan lokal atau direktori induknya "
                    "tidak valid atau berupa symlink."
                ),
                status_code=422,
            ) from exc
        finally:
            if cur_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(cur_fd)

    def _dup_root_fd(self) -> int:
        if self._root_fd < 0:
            raise RuntimeError("LocalDiskObjectStorage descriptor has been closed.")
        st = os.fstat(self._root_fd)
        if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != self._root_dev_ino:
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Descriptor root penyimpanan lokal tidak lagi valid.",
                status_code=422,
            )
        return int(fcntl.fcntl(self._root_fd, fcntl.F_DUPFD_CLOEXEC, 0))

    def _open_parent_dir_fd(self, parts: list[str], *, create_missing: bool) -> int | None:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        cur_fd = self._dup_root_fd()
        try:
            for seg in parts[:-1]:
                if create_missing:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(seg, 0o700, dir_fd=cur_fd)
                    self._invoke_race_hook(f"parent_after_mkdir:{seg}")
                    self._invoke_race_hook("parent_after_mkdir")
                try:
                    next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
                except FileNotFoundError:
                    return None
                except OSError as exc:
                    raise AppError(
                        code="UPLOAD_REJECTED",
                        message="Jalur penyimpanan lokal ditolak (symlink atau tidak valid).",
                        status_code=422,
                    ) from exc

                try:
                    if not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                        os.close(next_fd)
                        raise AppError(
                            code="UPLOAD_REJECTED",
                            message="Komponen direktori penyimpanan tidak valid.",
                            status_code=422,
                        )
                except Exception:
                    with contextlib.suppress(OSError):
                        os.close(next_fd)
                    raise
                os.close(cur_fd)
                cur_fd = next_fd
            ret_fd = cur_fd
            cur_fd = -1
            return ret_fd
        finally:
            if cur_fd >= 0:
                os.close(cur_fd)

    @staticmethod
    def _read_all_fd(fd: int) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _stat_leaf_nofollow(parent_fd: int, leaf_name: str) -> os.stat_result | None:
        try:
            return os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def _write_atomic_via_dir_fd(self, parent_fd: int, leaf_name: str, payload: bytes) -> None:
        existing_st = self._stat_leaf_nofollow(parent_fd, leaf_name)
        if existing_st is not None and not stat.S_ISREG(existing_st.st_mode):
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Target penyimpanan lokal bukan file reguler yang aman.",
                status_code=422,
            )

        tmp_name = f".{leaf_name[:64]}.{uuid4().hex}.tmp"
        write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        tmp_fd = os.open(tmp_name, write_flags, 0o600, dir_fd=parent_fd)
        replaced = False
        try:
            if not stat.S_ISREG(os.fstat(tmp_fd).st_mode):
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Berkas sementara penyimpanan lokal bukan file reguler.",
                    status_code=422,
                )
            view = memoryview(payload)
            offset = 0
            while offset < len(view):
                written = os.write(tmp_fd, view[offset:])
                if written <= 0:
                    raise OSError("Short write to local object storage temp file")
                offset += written
            os.fsync(tmp_fd)
            os.close(tmp_fd)
            tmp_fd = -1

            self._invoke_race_hook("write_before_replace")

            # Re-verify leaf before atomic replace.
            recheck_st = self._stat_leaf_nofollow(parent_fd, leaf_name)
            if recheck_st is not None and not stat.S_ISREG(recheck_st.st_mode):
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Target penyimpanan lokal berubah menjadi non-reguler.",
                    status_code=422,
                )

            try:
                os.replace(tmp_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except OSError as exc:
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Gagal menyimpan objek lokal secara atomik dan aman.",
                    status_code=422,
                ) from exc
            replaced = True
        finally:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            if not replaced:
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.unlink(tmp_name, dir_fd=parent_fd)

    @staticmethod
    def _open_regular_file_ro(parent_fd: int, leaf_name: str) -> int | None:
        # O_NONBLOCK avoids blocking forever if an attacker swapped the leaf with a FIFO.
        read_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        try:
            fd = os.open(leaf_name, read_flags, dir_fd=parent_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise AppError(
                code="UPLOAD_REJECTED",
                message="Akses file penyimpanan lokal ditolak (symlink atau tidak valid).",
                status_code=422,
            ) from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Objek penyimpanan lokal bukan file reguler.",
                    status_code=422,
                )
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        return fd

    def _unlink_regular_leaf_via_dir_fd(
        self,
        parent_fd: int,
        leaf_name: str,
        *,
        hook_name: str | None = None,
    ) -> bool:
        fd = self._open_regular_file_ro(parent_fd, leaf_name)
        if fd is None:
            return False
        try:
            orig_st = os.fstat(fd)
            if hook_name:
                self._invoke_race_hook(hook_name)
            cur_st = self._stat_leaf_nofollow(parent_fd, leaf_name)
            if cur_st is None:
                return False
            if not stat.S_ISREG(cur_st.st_mode):
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Target penghapusan lokal bukan file reguler.",
                    status_code=422,
                )
            if (cur_st.st_dev, cur_st.st_ino) != (orig_st.st_dev, orig_st.st_ino):
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Target penghapusan lokal berubah secara bersamaan.",
                    status_code=422,
                )
            try:
                os.unlink(leaf_name, dir_fd=parent_fd)
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise AppError(
                    code="UPLOAD_REJECTED",
                    message="Gagal menghapus objek penyimpanan lokal secara aman.",
                    status_code=422,
                ) from exc
            return True
        finally:
            os.close(fd)

    def create_upload_intent(
        self,
        *,
        object_key: str,
        content_type: str,
        size_bytes: int,
        signing_secret: str,
        endpoint_base_url: str,
        ttl_seconds: int = 300,
    ) -> PresignedUploadIntent:
        _validate_object_key_parts(object_key)
        return build_signed_upload_url(
            object_key=object_key,
            content_type=content_type,
            size_bytes=size_bytes,
            signing_secret=signing_secret,
            endpoint_base_url=endpoint_base_url,
            ttl_seconds=ttl_seconds,
        )

    def create_download_url(
        self,
        *,
        object_key: str,
        filename: str,
        content_type: str,
        signing_secret: str,
        endpoint_base_url: str,
        ttl_seconds: int = 300,
    ) -> PresignedDownloadUrl:
        _validate_object_key_parts(object_key)
        return build_signed_download_url(
            object_key=object_key,
            filename=filename,
            content_type=content_type,
            signing_secret=signing_secret,
            endpoint_base_url=endpoint_base_url,
            ttl_seconds=ttl_seconds,
        )

    def put_object(self, *, object_key: str, content: bytes, content_type: str) -> StoredObject:
        parts = _validate_object_key_parts(object_key)
        leaf = parts[-1]
        now = datetime.now(UTC)
        digest = hashlib.sha256(content).hexdigest()
        meta_payload = json.dumps(
            {
                "object_key": object_key,
                "content_type": content_type,
                "size_bytes": len(content),
                "content_hash": digest,
                "created_at": now.isoformat(),
            },
            separators=(",", ":"),
        ).encode("utf-8")

        parent_fd = self._open_parent_dir_fd(parts, create_missing=True)
        assert parent_fd is not None
        try:
            self._write_atomic_via_dir_fd(parent_fd, leaf, content)
            self._write_atomic_via_dir_fd(parent_fd, f"{leaf}.meta.json", meta_payload)
        finally:
            os.close(parent_fd)

        return StoredObject(
            object_key=object_key,
            content=content,
            content_type=content_type,
            size_bytes=len(content),
            created_at=now,
            content_hash=digest,
        )

    def get_object(self, *, object_key: str) -> StoredObject | None:
        parts = _validate_object_key_parts(object_key)
        leaf = parts[-1]
        parent_fd = self._open_parent_dir_fd(parts, create_missing=False)
        if parent_fd is None:
            return None
        try:
            self._invoke_race_hook("read_before_open_leaf")
            data_fd = self._open_regular_file_ro(parent_fd, leaf)
            if data_fd is None:
                return None
            try:
                content = self._read_all_fd(data_fd)
            finally:
                os.close(data_fd)

            meta_fd = self._open_regular_file_ro(parent_fd, f"{leaf}.meta.json")
            content_type = "application/octet-stream"
            created_at = datetime.now(UTC)
            if meta_fd is not None:
                try:
                    raw_meta = json.loads(self._read_all_fd(meta_fd).decode("utf-8"))
                    if isinstance(raw_meta, dict):
                        content_type = str(raw_meta.get("content_type") or content_type)
                        if isinstance(raw_meta.get("created_at"), str):
                            created_at = datetime.fromisoformat(raw_meta["created_at"])
                except (ValueError, UnicodeDecodeError):
                    pass
                finally:
                    os.close(meta_fd)
        finally:
            os.close(parent_fd)

        return StoredObject(
            object_key=object_key,
            content=content,
            content_type=content_type,
            size_bytes=len(content),
            created_at=created_at,
            content_hash=hashlib.sha256(content).hexdigest(),
        )

    def get_object_metadata(self, *, object_key: str) -> StoredObjectMetadata | None:
        parts = _validate_object_key_parts(object_key)
        leaf = parts[-1]
        parent_fd = self._open_parent_dir_fd(parts, create_missing=False)
        if parent_fd is None:
            return None
        try:
            self._invoke_race_hook("metadata_before_open_leaf")
            data_fd = self._open_regular_file_ro(parent_fd, leaf)
            if data_fd is None:
                return None
            try:
                data_st = os.fstat(data_fd)
                meta_fd = self._open_regular_file_ro(parent_fd, f"{leaf}.meta.json")
                if meta_fd is not None:
                    try:
                        raw_meta = json.loads(self._read_all_fd(meta_fd).decode("utf-8"))
                        if isinstance(raw_meta, dict):
                            ct_val = str(raw_meta.get("content_type") or "application/octet-stream")
                            return StoredObjectMetadata(
                                object_key=object_key,
                                content_type=ct_val,
                                size_bytes=int(raw_meta.get("size_bytes", data_st.st_size)),
                                content_hash=str(raw_meta.get("content_hash") or ""),
                                created_at=(
                                    datetime.fromisoformat(raw_meta["created_at"])
                                    if isinstance(raw_meta.get("created_at"), str)
                                    else datetime.fromtimestamp(data_st.st_mtime, tz=UTC)
                                ),
                            )
                    except (ValueError, UnicodeDecodeError):
                        pass
                    finally:
                        os.close(meta_fd)

                raw_bytes = self._read_all_fd(data_fd)
                return StoredObjectMetadata(
                    object_key=object_key,
                    content_type="application/octet-stream",
                    size_bytes=len(raw_bytes),
                    content_hash=hashlib.sha256(raw_bytes).hexdigest(),
                    created_at=datetime.fromtimestamp(data_st.st_mtime, tz=UTC),
                )
            finally:
                os.close(data_fd)
        finally:
            os.close(parent_fd)

    def object_exists(self, *, object_key: str) -> bool:
        parts = _validate_object_key_parts(object_key)
        leaf = parts[-1]
        parent_fd = self._open_parent_dir_fd(parts, create_missing=False)
        if parent_fd is None:
            return False
        try:
            self._invoke_race_hook("exists_before_open_leaf")
            data_fd = self._open_regular_file_ro(parent_fd, leaf)
            if data_fd is None:
                return False
            os.close(data_fd)
            return True
        finally:
            os.close(parent_fd)

    def delete_object(self, *, object_key: str) -> bool:
        parts = _validate_object_key_parts(object_key)
        leaf = parts[-1]
        parent_fd = self._open_parent_dir_fd(parts, create_missing=False)
        if parent_fd is None:
            return False
        try:
            removed = self._unlink_regular_leaf_via_dir_fd(
                parent_fd, leaf, hook_name="delete_before_unlink"
            )
            self._unlink_regular_leaf_via_dir_fd(
                parent_fd, f"{leaf}.meta.json", hook_name="delete_meta_before_unlink"
            )
            return removed
        finally:
            os.close(parent_fd)
