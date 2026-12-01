"""M9 error classification, exponential retry backoff, and deterministic outcome identities."""

import hashlib
import json
from typing import Literal
from uuid import UUID

JobErrorClass = Literal["transient", "permanent"]

PERMANENT_JOB_ERROR_CODES: frozenset[str] = frozenset(
    {
        "INVALID_INPUT",
        "UNSUPPORTED_DOCUMENT_TYPE",
        "OUTPUT_SCHEMA_INVALID",
        "WORKFLOW_CONFIGURATION_ERROR",
        "TEMPLATE_INVALID",
        "APPROVAL_REQUIRED",
        "UPLOAD_REJECTED",
        "VALIDATION_ERROR",
        "CALLBACK_INVALID",
        "INVALID_JOB_STATE",
        "JOB_CANCELLED",
        "NOT_FOUND",
    }
)

TRANSIENT_JOB_ERROR_CODES: frozenset[str] = frozenset(
    {
        "AI_PROVIDER_TIMEOUT",
        "AI_PROVIDER_RATE_LIMIT",
        "AI_PROVIDER_ERROR",
        "CALLBACK_DELIVERY_FAILED",
        "WORKER_UNAVAILABLE",
        "WORKER_TIMEOUT",
        "WORKER_FAILED",
        "RENDER_FAILED",
        "STORAGE_TRANSIENT_ERROR",
        "JOB_LEASE_EXPIRED",
        "TRANSIENT_INFRA_ERROR",
    }
)


def classify_job_error(error_code: str | None) -> JobErrorClass:
    """Classify an error code as retryable (transient) or terminal (permanent)."""
    if not error_code:
        return "transient"
    normalized = error_code.strip().upper()
    if normalized in PERMANENT_JOB_ERROR_CODES:
        return "permanent"
    if normalized in TRANSIENT_JOB_ERROR_CODES:
        return "transient"
    return "permanent"


def is_retryable_job_error(error_code: str | None) -> bool:
    """Return True only when the error classification supports bounded retry."""
    return classify_job_error(error_code) == "transient"


def compute_retry_backoff_seconds(
    *,
    attempt_number: int,
    base_delay_seconds: int,
    max_delay_seconds: int,
) -> int:
    """Compute bounded exponential backoff delay in seconds: base * 2^(attempt - 1)."""
    exponent = max(0, attempt_number - 1)
    delay = int(base_delay_seconds * (2**exponent))
    return int(min(max_delay_seconds, max(1, delay)))


def build_deterministic_outcome_id(
    *,
    source_service: Literal["workflow", "worker"],
    job_id: UUID,
    attempt_number: int,
    external_execution_id: str | None,
    event_type: Literal["completed", "failed"],
) -> str:
    """Construct a retry-stable business outcome identifier constrained to 128 chars."""
    exec_token = (external_execution_id or "none").strip() or "none"
    candidate = f"out:{source_service}:{job_id}:a{attempt_number}:{exec_token}:{event_type}"
    if len(candidate) <= 128:
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:24]
    return f"out:{source_service}:{job_id}:a{attempt_number}:{digest}:{event_type}"[:128]


def compute_canonical_callback_hash(payload: dict[str, object]) -> str:
    """Compute SHA-256 over canonical sorted JSON so equivalent retries match identically."""
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()

