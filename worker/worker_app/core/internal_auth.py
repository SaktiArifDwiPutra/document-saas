"""Internal HMAC-SHA256 callback signing and replay protection for the Python Worker."""

import hashlib
import hmac
import re
import threading
import time
from typing import Protocol

_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_HEX_SIG_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class WorkerReplayNonceBackend(Protocol):
    """Persistence backend for single-instance Worker HMAC replay protection."""

    def check_and_record_nonce(
        self,
        *,
        event_id: str,
        timestamp: int,
        tolerance_seconds: int,
        max_entries: int,
        now_timestamp: int,
    ) -> None:
        """Record nonce atomically or raise WorkerAuthError if replayed/saturated."""
        ...


class WorkerAuthError(ValueError):
    """Raised when worker callback signing or internal request verification fails."""


class WorkerReplayGuard:
    """Thread-safe bounded replay guard backed by optional durable SQLite storage."""

    def __init__(
        self,
        *,
        tolerance_seconds: int = 300,
        max_entries: int = 10_000,
        persistence: WorkerReplayNonceBackend | None = None,
    ) -> None:
        self._tolerance_seconds = tolerance_seconds
        self._max_entries = max_entries
        self._persistence = persistence
        self._seen_events: dict[str, int] = {}
        self._lock = threading.Lock()

    def check_and_record(
        self,
        *,
        event_id: str,
        timestamp: int,
        now_timestamp: int,
    ) -> None:
        """Reject replayed event_ids within window and fail closed if cache reaches capacity."""
        normalized_event_id = event_id.strip()
        if self._persistence is not None:
            self._persistence.check_and_record_nonce(
                event_id=normalized_event_id,
                timestamp=timestamp,
                tolerance_seconds=self._tolerance_seconds,
                max_entries=self._max_entries,
                now_timestamp=now_timestamp,
            )
            return
        with self._lock:
            cutoff = now_timestamp - self._tolerance_seconds
            expired = [eid for eid, ts in self._seen_events.items() if ts < cutoff]
            for eid in expired:
                del self._seen_events[eid]

            if normalized_event_id in self._seen_events:
                raise WorkerAuthError("Replayed internal event_id detected")
            if len(self._seen_events) >= self._max_entries:
                raise WorkerAuthError("Worker replay guard capacity exceeded")
            self._seen_events[normalized_event_id] = timestamp


def build_canonical_message(
    *,
    timestamp: int,
    event_id: str,
    method: str,
    canonical_path: str,
    raw_body: bytes | str = b"",
) -> bytes:
    """Build canonical HMAC message matching FastAPI backend verification.

    Format: "{timestamp}.{event_id}.{METHOD}.{canonical_path}.{raw_body}"
    """
    normalized_event_id = event_id.strip()
    if not normalized_event_id:
        raise WorkerAuthError("event_id must not be empty")

    normalized_method = method.strip().upper()
    if not normalized_method:
        raise WorkerAuthError("HTTP method must not be empty")

    normalized_path = canonical_path.strip()
    if not normalized_path.startswith("/"):
        raise WorkerAuthError("canonical_path must start with '/'")

    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    prefix = f"{timestamp}.{normalized_event_id}.{normalized_method}.{normalized_path}.".encode()
    return prefix + body_bytes


def sign_internal_request(
    *,
    secret: str,
    timestamp: int,
    event_id: str,
    method: str,
    canonical_path: str,
    raw_body: bytes | str = b"",
) -> str:
    """Compute hex-encoded HMAC-SHA256 signature for a worker-to-backend request."""
    if not secret:
        raise WorkerAuthError("HMAC secret must not be empty")

    message = build_canonical_message(
        timestamp=timestamp,
        event_id=event_id,
        method=method,
        canonical_path=canonical_path,
        raw_body=raw_body,
    )
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def build_worker_callback_headers(
    *,
    secret: str,
    event_id: str,
    canonical_path: str,
    raw_body: bytes | str,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build authenticated headers for POST /api/v1/internal/workers/callback."""
    resolved_ts = int(time.time()) if timestamp is None else timestamp
    signature = sign_internal_request(
        secret=secret,
        timestamp=resolved_ts,
        event_id=event_id,
        method="POST",
        canonical_path=canonical_path,
        raw_body=raw_body,
    )
    return {
        "Content-Type": "application/json",
        "X-Internal-Timestamp": str(resolved_ts),
        "X-Internal-Event-Id": event_id.strip(),
        "X-Internal-Signature": signature,
    }


def verify_internal_request(
    *,
    secret: str,
    provided_signature: str,
    timestamp: int,
    event_id: str,
    method: str,
    canonical_path: str,
    raw_body: bytes | str = b"",
    tolerance_seconds: int = 300,
    now_timestamp: int | None = None,
    replay_guard: WorkerReplayGuard | None = None,
) -> None:
    """Verify incoming signed internal request using constant-time digest and replay protection."""
    cleaned_sig = provided_signature.strip()
    if not cleaned_sig:
        raise WorkerAuthError("Missing HMAC signature")
    if not _HEX_SIG_RE.fullmatch(cleaned_sig):
        raise WorkerAuthError("Malformed HMAC signature format")

    normalized_event_id = event_id.strip()
    if not _EVENT_ID_RE.fullmatch(normalized_event_id):
        raise WorkerAuthError("Malformed event_id header")

    current_ts = int(time.time()) if now_timestamp is None else now_timestamp
    if abs(current_ts - timestamp) > tolerance_seconds:
        raise WorkerAuthError("Request timestamp outside allowed tolerance window")

    expected = sign_internal_request(
        secret=secret,
        timestamp=timestamp,
        event_id=normalized_event_id,
        method=method,
        canonical_path=canonical_path,
        raw_body=raw_body,
    )
    if not hmac.compare_digest(expected, cleaned_sig.lower()):
        raise WorkerAuthError("Invalid internal HMAC signature")

    if replay_guard is not None:
        replay_guard.check_and_record(
            event_id=normalized_event_id,
            timestamp=timestamp,
            now_timestamp=current_ts,
        )
