"""Worker configuration with strict isolation from core PostgreSQL credentials."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EnvironmentName = Literal["local", "test", "staging", "production"]

_PLACEHOLDER_PREFIXES = ("replace-with-", "changeme", "placeholder", "example")
_WORKER_DIR = Path(__file__).resolve().parents[2]
_WORKER_ENV_FILE = _WORKER_DIR / ".env"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_ROOT_ENV_FILE = _REPO_ROOT / ".env"

# Only allowlisted worker-relevant keys may be inherited from the root .env file.
# PostgreSQL, DATABASE_URL, and N8N_* keys are intentionally excluded.
_ALLOWLISTED_ROOT_ENV_KEYS: tuple[str, ...] = (
    "environment",
    "backend_internal_base_url",
    "worker_callback_path",
    "internal_hmac_secret",
    "internal_hmac_timestamp_tolerance_seconds",
    "object_storage_endpoint",
    "worker_allowed_upload_origins",
    "max_file_size_bytes",
    "max_archive_expansion_ratio",
    "max_zip_entries",
    "worker_max_render_request_bytes",
    "worker_max_normalize_request_bytes",
    "worker_max_concurrent_jobs",
    "worker_job_queue_wait_seconds",
    "worker_job_timeout_seconds",
    "worker_outbound_timeout_seconds",
    "worker_replay_guard_max_entries",
    "worker_heartbeat_path",
    "worker_heartbeat_interval_seconds",
    "worker_callback_max_attempts",
    "worker_callback_retry_base_seconds",
    "worker_shutdown_grace_seconds",
    "worker_outbox_db_path",
    "worker_outbox_poll_interval_seconds",
    "worker_outbox_max_delivery_attempts",
    "worker_outbox_retry_base_seconds",
    "worker_outbox_retry_max_seconds",
    "worker_outbox_retention_seconds",
)


def normalize_http_origin(url: str, *, require_base_url: bool = True) -> str:
    """Validate an HTTP(S) URL and return its canonical scheme://host[:port] origin."""
    cleaned = url.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError("URL contains empty or unsafe characters")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("URL must use http or https with a valid host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded userinfo credentials")
    if parsed.fragment:
        raise ValueError("URL must not contain a fragment")
    if require_base_url and (parsed.query or parsed.path not in ("", "/")):
        raise ValueError("Configured base origin must not include path or query string")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("URL contains an invalid port") from exc

    host = parsed.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _looks_like_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return any(lowered.startswith(prefix) or prefix in lowered for prefix in _PLACEHOLDER_PREFIXES)


def _read_allowlisted_root_env(root_env_path: Path) -> dict[str, str]:
    if not root_env_path.is_file():
        return {}
    raw_values = dotenv_values(root_env_path)
    normalized: dict[str, str] = {}
    for key, value in raw_values.items():
        if value is None:
            continue
        lower_key = key.strip().lower()
        if lower_key in _ALLOWLISTED_ROOT_ENV_KEYS:
            normalized[lower_key] = value
    return normalized


class WorkerSettings(BaseSettings):
    """Validated runtime settings for Python Worker.

    Extra fields (such as database_url) are explicitly forbidden so the Worker
    never holds direct core database configuration.
    """

    model_config = SettingsConfigDict(
        env_file=str(_WORKER_ENV_FILE),
        env_file_encoding="utf-8",
        extra="forbid",
        case_sensitive=False,
    )

    app_name: str = "Document SaaS Worker"
    app_version: str = "0.1.0"
    environment: EnvironmentName = "local"

    backend_internal_base_url: str = "http://localhost:8000"
    worker_callback_path: str = "/api/v1/internal/workers/callback"
    worker_heartbeat_path: str = "/api/v1/internal/jobs/{job_id}/heartbeat"
    internal_hmac_secret: str = "replace-with-local-dev-hmac-secret-minimum-32-chars"
    internal_hmac_timestamp_tolerance_seconds: int = Field(default=300, ge=30, le=300)

    # Allowlisted origins for signed artifact PUT uploads and callbacks (SSRF defense).
    object_storage_endpoint: str | None = None
    worker_allowed_upload_origins: list[str] = Field(default_factory=list)

    # Upload, archive, request-body, concurrency, and timeout bounds.
    max_file_size_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    max_archive_expansion_ratio: int = Field(default=10, ge=1, le=100)
    max_zip_entries: int = Field(default=1000, ge=1, le=10000)
    worker_max_render_request_bytes: int = Field(
        default=16 * 1024 * 1024, ge=4096, le=32 * 1024 * 1024
    )
    worker_max_normalize_request_bytes: int = Field(
        default=70 * 1024 * 1024, ge=4096, le=100 * 1024 * 1024
    )
    worker_max_concurrent_jobs: int = Field(default=4, ge=1, le=64)
    worker_job_queue_wait_seconds: float = Field(default=2.0, ge=0.05, le=30.0)
    worker_job_timeout_seconds: float = Field(default=25.0, ge=0.1, le=120.0)
    worker_outbound_timeout_seconds: float = Field(default=10.0, ge=0.5, le=60.0)
    worker_replay_guard_max_entries: int = Field(default=10_000, ge=10, le=1_000_000)
    worker_heartbeat_interval_seconds: float = Field(default=10.0, ge=0.05, le=120.0)
    worker_callback_max_attempts: int = Field(default=3, ge=1, le=10)
    worker_callback_retry_base_seconds: float = Field(default=0.25, ge=0.01, le=30.0)
    worker_shutdown_grace_seconds: float = Field(default=5.0, ge=0.05, le=60.0)
    worker_outbox_db_path: str | None = None
    worker_outbox_poll_interval_seconds: float = Field(default=1.0, ge=0.02, le=60.0)
    worker_outbox_max_delivery_attempts: int = Field(default=12, ge=1, le=100)
    worker_outbox_retry_base_seconds: float = Field(default=0.5, ge=0.01, le=60.0)
    worker_outbox_retry_max_seconds: float = Field(default=60.0, ge=0.05, le=3600.0)
    worker_outbox_retention_seconds: int = Field(default=86_400, ge=1, le=604_800)

    @model_validator(mode="before")
    @classmethod
    def apply_allowlisted_root_env_fallback(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        root_values = _read_allowlisted_root_env(_ROOT_ENV_FILE)
        if not root_values:
            return data

        merged = dict(data)
        existing_lower = {str(k).lower() for k in merged}
        env_lower = {k.lower() for k in os.environ}

        for key, value in root_values.items():
            if key not in existing_lower and key not in env_lower:
                merged[key] = value
        return merged

    @field_validator("backend_internal_base_url")
    @classmethod
    def validate_backend_internal_base_url(cls, value: str) -> str:
        return normalize_http_origin(value, require_base_url=True)

    @field_validator("object_storage_endpoint")
    @classmethod
    def validate_object_storage_endpoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        return normalize_http_origin(cleaned, require_base_url=True)

    @field_validator("worker_allowed_upload_origins", mode="before")
    @classmethod
    def normalize_allowed_upload_origins(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            raw_items = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, list):
            raw_items = [str(item).strip() for item in value if str(item).strip()]
        else:
            raise ValueError("worker_allowed_upload_origins must be a list of HTTP(S) origins")
        return [normalize_http_origin(item, require_base_url=True) for item in raw_items]

    @field_validator("worker_callback_path")
    @classmethod
    def validate_callback_path(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith("/"):
            raise ValueError("worker_callback_path must start with '/'")
        return normalized

    @field_validator("internal_hmac_secret")
    @classmethod
    def validate_hmac_secret_length(cls, value: str) -> str:
        if len(value.strip()) < 32:
            raise ValueError("internal_hmac_secret must be at least 32 characters")
        return value

    @model_validator(mode="after")
    def validate_non_local_security(self) -> "WorkerSettings":
        if self.environment in ("staging", "production") and _looks_like_placeholder(
            self.internal_hmac_secret
        ):
            raise ValueError(
                "internal_hmac_secret cannot use a placeholder value in staging/production"
            )
        return self

    def get_allowed_callback_origins(self) -> set[str]:
        """Return normalized origins permitted for signed Worker callbacks."""
        return {normalize_http_origin(self.backend_internal_base_url, require_base_url=True)}

    def get_allowed_upload_origins(self) -> set[str]:
        """Return normalized origins permitted for signed artifact PUT uploads."""
        origins: set[str] = set(self.worker_allowed_upload_origins)
        if self.object_storage_endpoint is not None:
            origins.add(normalize_http_origin(self.object_storage_endpoint, require_base_url=True))
        if self.environment in ("local", "test"):
            origins.add(
                normalize_http_origin(self.backend_internal_base_url, require_base_url=True)
            )
        return origins

    def resolve_outbox_db_path(self) -> Path | None:
        """Return configured SQLite outbox/replay DB path (None signals isolated test temp DB)."""
        if self.worker_outbox_db_path is not None:
            cleaned = self.worker_outbox_db_path.strip()
            if not cleaned:
                raise ValueError("worker_outbox_db_path must not be blank")
            return Path(cleaned)
        if self.environment == "test":
            return None
        return _REPO_ROOT / ".local-data" / "worker" / "callback_outbox.sqlite3"


@lru_cache(maxsize=1)
def get_worker_settings() -> WorkerSettings:
    """Return cached validated Worker settings."""
    return WorkerSettings()
