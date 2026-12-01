"""M9 comprehensive reliability tests: retries, leases, callbacks, sweeper, and PG16 races."""

import asyncio
import base64
import importlib
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import docx
import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.api.v1.deps import (
    get_db_session,
    get_email_service,
    get_gemini_provider,
    get_internal_replay_guard,
    get_object_storage,
    get_rate_limiter,
)
from app.core.config import Settings
from app.core.internal_auth import InMemoryReplayGuard, compute_internal_hmac
from app.core.job_errors import (
    build_deterministic_outcome_id,
    classify_job_error,
    compute_canonical_callback_hash,
    compute_retry_backoff_seconds,
    is_retryable_job_error,
)
from app.core.rate_limit import SlidingWindowRateLimiter
from app.db.base import Base
from app.db.session import create_engine, create_session_factory
from app.main import create_app
from app.models.credit import CreditReservation, CreditWallet
from app.models.document import (
    Document,
    DocumentVersion,
    InternalRequestNonce,
    Job,
    JobAttempt,
    WorkflowCallbackEvent,
)
from app.orchestration.dispatcher import PostgresDurableJobDispatcher
from app.schemas.ai import SourceBundleResponse
from app.services.builtin_templates import ensure_builtin_templates_seeded
from app.services.email import StubEmailService
from app.services.gemini import (
    DeterministicMeetingMinutesProvider,
    GeminiGenerationOutput,
    GeminiProviderError,
)
from app.services.storage import InMemoryObjectStorage

INTERNAL_SECRET = "m9-internal-hmac-test-secret-minimum-32-chars"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKER_ROOT = _REPO_ROOT / "worker"


def _sign_internal_headers(
    *,
    method: str,
    canonical_path: str,
    raw_body: bytes = b"",
    event_id: str | None = None,
    secret: str = INTERNAL_SECRET,
) -> dict[str, str]:
    ts = int(time.time())
    nonce = event_id or f"m9-nonce-{uuid4()}"
    sig = compute_internal_hmac(
        secret=secret,
        timestamp=ts,
        event_id=nonce,
        method=method,
        canonical_path=canonical_path,
        raw_body=raw_body,
    )
    headers = {
        "X-Internal-Timestamp": str(ts),
        "X-Internal-Event-Id": nonce,
        "X-Internal-Signature": sig,
    }
    if raw_body:
        headers["Content-Type"] = "application/json"
    return headers


async def _register_verified_user(
    c: AsyncClient,
    *,
    email: str,
    name: str,
) -> tuple[str, str]:
    reg = await c.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "StrongPassword123!", "display_name": name},
    )
    assert reg.status_code == 201
    token = reg.json()["data"]["access_token"]
    ws_res = await c.get(
        "/api/v1/workspaces",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert ws_res.status_code == 200
    return token, str(ws_res.json()["data"]["items"][0]["id"])


class _FlakyGeminiProvider:
    """Fails a configured number of calls transiently before delegating to deterministic output."""

    def __init__(self, *, failures: list[GeminiProviderError]) -> None:
        self._failures = list(failures)
        self._calls = 0
        self._delegate = DeterministicMeetingMinutesProvider()

    @property
    def call_count(self) -> int:
        return self._calls

    async def generate_meeting_minutes(
        self, bundle: SourceBundleResponse
    ) -> GeminiGenerationOutput:
        self._calls += 1
        if self._failures:
            raise self._failures.pop(0)
        return await self._delegate.generate_meeting_minutes(bundle)


def _build_m9_app(
    tmp_path: Path,
    *,
    db_name: str,
    database_url: str | None = None,
    beta_complimentary_credits: int | None = 10,
    ai_generation_credit_cost: int | None = 2,
    workflow_orchestrator_provider: Literal["none", "python", "n8n"] = "python",
    worker_provider_mode: Literal["local", "http"] = "local",
    job_max_attempts: int = 3,
    job_retry_base_delay_seconds: int = 5,
    job_retry_max_delay_seconds: int = 20,
    job_lease_ttl_seconds: int = 120,
    job_heartbeat_extend_seconds: int = 60,
    job_sweeper_enabled: bool | None = None,
    job_sweeper_interval_seconds: float = 0.05,
    gemini_provider: object | None = None,
) -> tuple[
    AsyncEngine,
    async_sessionmaker[AsyncSession],
    FastAPI,
    Settings,
    InMemoryObjectStorage,
    InMemoryReplayGuard,
]:
    resolved_url = database_url or f"sqlite+aiosqlite:///{tmp_path / db_name}"
    settings = Settings(
        environment="test",
        database_url=resolved_url,
        internal_hmac_secret=INTERNAL_SECRET,
        jwt_secret_key="m9-jwt-secret-for-unit-tests-only-minimum-32-chars",
        beta_complimentary_credits=beta_complimentary_credits,
        ai_generation_credit_cost=ai_generation_credit_cost,
        workflow_orchestrator_provider=workflow_orchestrator_provider,
        worker_provider_mode=worker_provider_mode,
        gemini_provider_mode="deterministic",
        object_storage_mode="memory",
        job_max_attempts=job_max_attempts,
        job_retry_base_delay_seconds=job_retry_base_delay_seconds,
        job_retry_max_delay_seconds=job_retry_max_delay_seconds,
        job_lease_ttl_seconds=job_lease_ttl_seconds,
        job_heartbeat_extend_seconds=job_heartbeat_extend_seconds,
        job_sweeper_enabled=job_sweeper_enabled,
        job_sweeper_interval_seconds=job_sweeper_interval_seconds,
        rate_limit_register_ip_max=100,
    )
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    email_svc = StubEmailService()
    storage = InMemoryObjectStorage()
    replay_guard = InMemoryReplayGuard(tolerance_seconds=300)
    limiter = SlidingWindowRateLimiter(
        max_keys=1000,
        scope_max_keys=settings.get_rate_limit_scope_max_keys(),
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            yield s

    app = create_app(settings)
    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[get_email_service] = lambda: email_svc
    app.dependency_overrides[get_object_storage] = lambda: storage
    app.dependency_overrides[get_internal_replay_guard] = lambda: replay_guard
    app.dependency_overrides[get_rate_limiter] = lambda: limiter
    if gemini_provider is not None:
        app.state.gemini_provider = gemini_provider
        app.dependency_overrides[get_gemini_provider] = lambda: gemini_provider

    return engine, session_factory, app, settings, storage, replay_guard


# ---------------------------------------------------------------------------
# 1. Unit & Config Tests
# ---------------------------------------------------------------------------


def test_job_error_classification_backoff_outcome_id_and_canonical_hash() -> None:
    """Verify M9 error classes, bounded exponential backoff, deterministic outcome_id & hashing."""
    assert classify_job_error("AI_PROVIDER_TIMEOUT") == "transient"
    assert classify_job_error("AI_PROVIDER_RATE_LIMIT") == "transient"
    assert classify_job_error("WORKER_UNAVAILABLE") == "transient"
    assert classify_job_error("JOB_LEASE_EXPIRED") == "transient"
    assert classify_job_error("OUTPUT_SCHEMA_INVALID") == "permanent"
    assert classify_job_error("TEMPLATE_INVALID") == "permanent"
    assert classify_job_error("UPLOAD_REJECTED") == "permanent"
    assert is_retryable_job_error("UNKNOWN_CODE") is False

    assert (
        compute_retry_backoff_seconds(attempt_number=1, base_delay_seconds=5, max_delay_seconds=20)
        == 5
    )
    assert (
        compute_retry_backoff_seconds(attempt_number=2, base_delay_seconds=5, max_delay_seconds=20)
        == 10
    )
    assert (
        compute_retry_backoff_seconds(attempt_number=3, base_delay_seconds=5, max_delay_seconds=20)
        == 20
    )
    assert (
        compute_retry_backoff_seconds(attempt_number=4, base_delay_seconds=5, max_delay_seconds=20)
        == 20
    )

    jid = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    out1 = build_deterministic_outcome_id(
        source_service="worker",
        job_id=jid,
        attempt_number=2,
        external_execution_id="exec-123",
        event_type="completed",
    )
    out2 = build_deterministic_outcome_id(
        source_service="worker",
        job_id=jid,
        attempt_number=2,
        external_execution_id="exec-123",
        event_type="completed",
    )
    assert out1 == out2 == f"out:worker:{jid}:a2:exec-123:completed"

    long_out = build_deterministic_outcome_id(
        source_service="workflow",
        job_id=jid,
        attempt_number=3,
        external_execution_id="x" * 200,
        event_type="failed",
    )
    assert len(long_out) <= 128

    h1 = compute_canonical_callback_hash({"b": 2, "a": {"z": 1, "y": "ok"}})
    h2 = compute_canonical_callback_hash({"a": {"y": "ok", "z": 1}, "b": 2})
    h3 = compute_canonical_callback_hash({"a": {"y": "changed", "z": 1}, "b": 2})
    assert h1 == h2
    assert h1 != h3


def test_sweeper_config_environment_validation() -> None:
    """In-process sweeper defaults on in local, off in test, and fails closed in staging/prod."""
    local_cfg = Settings(
        environment="local",
        internal_hmac_secret=INTERNAL_SECRET,
        jwt_secret_key="jwt-secret-distinct-min-32-characters-local",
    )
    assert local_cfg.job_sweeper_enabled is True

    test_cfg = Settings(
        environment="test",
        internal_hmac_secret=INTERNAL_SECRET,
        jwt_secret_key="jwt-secret-distinct-min-32-characters-test",
    )
    assert test_cfg.job_sweeper_enabled is False

    for prod_env in ("staging", "production"):
        with pytest.raises(ValidationError):
            Settings(
                environment=prod_env,  # type: ignore[arg-type]
                object_storage_mode="r2",
                database_url="postgresql+asyncpg://u:realpass@db.internal:5432/prod_db",
                internal_hmac_secret="prod-hmac-secret-minimum-32-characters-real",
                jwt_secret_key="prod-jwt-secret-distinct-min-32-chars-real",
                job_sweeper_enabled=True,
            )


# ---------------------------------------------------------------------------
# 2. SQLite Functional & Reliability Tests
# ---------------------------------------------------------------------------


async def test_transient_failure_retries_hold_credits_and_succeeds(tmp_path: Path) -> None:
    """Transient AI errors retry with backoff, keep document/credits alive, then commit."""
    flaky = _FlakyGeminiProvider(
        failures=[
            GeminiProviderError(
                code="AI_PROVIDER_TIMEOUT",
                safe_message="AI provider timeout sementara.",
                retryable=True,
            ),
            GeminiProviderError(
                code="AI_PROVIDER_RATE_LIMIT",
                safe_message="Batas kecepatan provider AI tercapai.",
                retryable=True,
            ),
        ]
    )
    engine, session_factory, app, _, _, _ = _build_m9_app(
        tmp_path,
        db_name="m9_retry_success.sqlite",
        job_max_attempts=3,
        job_retry_base_delay_seconds=5,
        job_retry_max_delay_seconds=30,
        gemini_provider=flaky,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="retry-ok@example.com", name="Retry OK"
            )
            h = {"Authorization": f"Bearer {tok}"}

            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Rapat Retry M9"},
                    headers=h,
                )
            ).json()["data"]["id"]
            assert (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": (
                            "Judul Rapat: Sprint Planning Retry\n"
                            "Peserta: Sakti, Rina\n"
                            "Agenda: Stabilitas antrean\n"
                            "Keputusan: Aktifkan retry eksponensial"
                        ),
                    },
                    headers=h,
                )
            ).status_code == 201

            # POST /process enqueues (A1); dispatcher executes attempt 1 -> queued for attempt 2
            p_res = await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)
            assert p_res.status_code == 202
            p_data = p_res.json()["data"]
            assert p_data["document"]["status"] == "processing"
            assert p_data["jobs"][0]["status"] == "queued"
            assert p_data["jobs"][0]["attempt_count"] == 0

            disp_path = "/api/v1/internal/jobs/dispatch"
            d1 = await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            assert d1.status_code == 200
            assert d1.json()["data"]["claimed_count"] == 1

            ai_job = (await c.get(f"/api/v1/jobs/{p_data['jobs'][0]['id']}", headers=h)).json()[
                "data"
            ]
            assert ai_job["status"] == "queued"
            assert ai_job["attempt_count"] == 1
            assert ai_job["max_attempts"] == 3
            assert ai_job["next_retry_at"] is not None
            assert ai_job["error_code"] == "AI_PROVIDER_TIMEOUT"
            assert len(ai_job["attempts"]) == 1
            assert ai_job["attempts"][0]["status"] == "failed"

            # Credits remain reserved (8 available, 2 reserved)
            wallet_1 = (await c.get(f"/api/v1/workspaces/{ws_id}/credits", headers=h)).json()[
                "data"
            ]
            assert wallet_1["available_balance"] == 8
            assert wallet_1["reserved_balance"] == 2

            # Calling dispatcher BEFORE next_retry_at must NOT run attempt 2 prematurely
            d0 = await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            assert d0.status_code == 200
            assert d0.json()["data"]["claimed_count"] == 0

            # Make attempt 2 due now
            async with session_factory() as s:
                j_row = await s.get(Job, UUID(ai_job["id"]))
                assert j_row is not None
                j_row.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
                await s.commit()

            # Attempt 2 runs and hits transient AI_PROVIDER_RATE_LIMIT
            d2 = await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            assert d2.status_code == 200
            assert d2.json()["data"]["claimed_count"] == 1

            job_after_2 = (await c.get(f"/api/v1/jobs/{ai_job['id']}", headers=h)).json()["data"]
            assert job_after_2["status"] == "queued"
            assert job_after_2["attempt_count"] == 2
            assert len(job_after_2["attempts"]) == 2
            assert job_after_2["error_code"] == "AI_PROVIDER_RATE_LIMIT"

            # Make attempt 3 due now -> succeeds & commits credits!
            async with session_factory() as s:
                j_row = await s.get(Job, UUID(ai_job["id"]))
                assert j_row is not None
                j_row.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
                await s.commit()

            d3 = await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            assert d3.status_code == 200
            assert d3.json()["data"]["claimed_count"] == 1

            doc_final = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert doc_final["status"] == "review_required"
            final_job = doc_final["jobs"][0]
            assert final_job["status"] == "completed"
            assert final_job["attempt_count"] == 3
            assert [a["status"] for a in final_job["attempts"]] == [
                "failed",
                "failed",
                "completed",
            ]
            assert final_job["error_code"] is None
            assert final_job["safe_error_message"] is None

            wallet_final = (await c.get(f"/api/v1/workspaces/{ws_id}/credits", headers=h)).json()[
                "data"
            ]
            assert wallet_final["available_balance"] == 8
            assert wallet_final["reserved_balance"] == 0
    finally:
        await engine.dispose()


async def test_permanent_failure_skips_retries_releases_credits_and_supports_recovery(
    tmp_path: Path,
) -> None:
    """Permanent normalize failure cancels paired AI job, frees credits, allows retry."""
    engine, session_factory, app, _, storage, _ = _build_m9_app(
        tmp_path,
        db_name="m9_perm_fail.sqlite",
        job_max_attempts=3,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="perm-fail@example.com", name="Perm Fail"
            )
            h = {"Authorization": f"Bearer {tok}"}
            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Rapat Upload Rusak"},
                    headers=h,
                )
            ).json()["data"]["id"]

            intent = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources/upload-intents",
                    json={
                        "filename": "notes.txt",
                        "content_type": "text/plain",
                        "size_bytes": 40,
                    },
                    headers=h,
                )
            ).json()["data"]
            storage.put_object(
                object_key=intent["object_key"],
                content=b"Judul Rapat: Rapat Uji\nKeputusan: Lanjut",
                content_type="text/plain",
            )
            assert (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                    json={
                        "source_type": "upload",
                        "object_key": intent["object_key"],
                        "filename": "notes.txt",
                        "content_type": "text/plain",
                    },
                    headers=h,
                )
            ).status_code == 201

            # Delete object before process -> permanent UPLOAD_REJECTED on normalize via dispatch
            storage.delete_object(object_key=intent["object_key"])
            proc_res = await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)
            assert proc_res.status_code == 202
            p_data = proc_res.json()["data"]
            assert all(j["status"] == "queued" for j in p_data["jobs"])

            disp_path = "/api/v1/internal/jobs/dispatch"
            d_perm = await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            assert d_perm.status_code == 200

            d_after_perm = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert d_after_perm["status"] == "failed"
            by_type = {j["job_type"]: j for j in d_after_perm["jobs"]}
            assert by_type["normalize"]["status"] == "failed"
            assert by_type["normalize"]["attempt_count"] == 1  # No futile retry on permanent error!
            assert by_type["normalize"]["error_code"] == "UPLOAD_REJECTED"
            assert by_type["ai_generation"]["status"] == "cancelled"

            wallet = (await c.get(f"/api/v1/workspaces/{ws_id}/credits", headers=h)).json()["data"]
            assert wallet["available_balance"] == 10
            assert wallet["reserved_balance"] == 0

            # User adds valid text source and triggers recovery retry -> fresh bundle succeeds
            assert (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": (
                            "Judul Rapat: Pemulihan Rapat\n"
                            "Peserta: Sakti\n"
                            "Agenda: Recovery M9\n"
                            "Keputusan: Proses ulang berhasil"
                        ),
                    },
                    headers=h,
                )
            ).status_code == 201
            # Restore upload source bytes before triggering clean recovery run
            storage.put_object(
                object_key=intent["object_key"],
                content=b"Judul Rapat: Pemulihan Rapat\nKeputusan: Proses ulang berhasil",
                content_type="text/plain",
            )
            retry_res = await c.post(
                f"/api/v1/documents/{doc_id}/process",
                json={"idempotency_key": "recovery-run-1"},
                headers=h,
            )
            assert retry_res.status_code == 202
            assert retry_res.json()["data"]["source_bundle_id"] != p_data["source_bundle_id"]
            for _ in range(2):
                assert (
                    await c.post(
                        disp_path,
                        content=b"{}",
                        headers=_sign_internal_headers(
                            method="POST", canonical_path=disp_path, raw_body=b"{}"
                        ),
                    )
                ).status_code == 200
            recovered = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert recovered["status"] == "review_required"
    finally:
        await engine.dispose()


async def test_retry_exhaustion_and_docx_render_zero_credit_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhausted AI attempts release credits; exhausted docx_render never touches credits."""
    flaky = _FlakyGeminiProvider(
        failures=[
            GeminiProviderError(
                code="AI_PROVIDER_TIMEOUT", safe_message="Timeout 1", retryable=True
            ),
            GeminiProviderError(
                code="AI_PROVIDER_TIMEOUT", safe_message="Timeout 2", retryable=True
            ),
            GeminiProviderError(
                code="AI_PROVIDER_TIMEOUT", safe_message="Timeout 3", retryable=True
            ),
        ]
    )
    engine, session_factory, app, _, _, _ = _build_m9_app(
        tmp_path,
        db_name="m9_exhaustion.sqlite",
        job_max_attempts=2,
        job_retry_base_delay_seconds=1,
        gemini_provider=flaky,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="exhaust@example.com", name="Exhaust"
            )
            h = {"Authorization": f"Bearer {tok}"}

            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Notulen Exhaustion"},
                    headers=h,
                )
            ).json()["data"]["id"]
            assert (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": (
                            "Judul Rapat: Exhaust Test\n"
                            "Tanggal: 2026-11-23\n"
                            "Peserta: Sakti\n"
                            "Agenda: Uji habis retry\n"
                            "Keputusan: Kredit kembali saat exhausted"
                        ),
                    },
                    headers=h,
                )
            ).status_code == 201

            p1 = (await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)).json()["data"]
            ai_job_id = p1["jobs"][0]["id"]
            assert p1["jobs"][0]["status"] == "queued"

            disp_path = "/api/v1/internal/jobs/dispatch"
            await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )

            async with session_factory() as s:
                j = await s.get(Job, UUID(ai_job_id))
                assert j is not None
                j.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
                await s.commit()

            await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            # Exhausted at max_attempts=2 -> terminal failed + credits returned
            d_after = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert d_after["status"] == "failed"
            assert d_after["jobs"][0]["status"] == "failed"
            assert d_after["jobs"][0]["attempt_count"] == 2
            w_after = (await c.get(f"/api/v1/workspaces/{ws_id}/credits", headers=h)).json()["data"]
            assert w_after["available_balance"] == 10
            assert w_after["reserved_balance"] == 0

            # Now succeed AI + approve version, then exhaust docx_render retries cleanly
            flaky._failures.clear()
            p2 = (await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)).json()["data"]
            assert p2["jobs"][0]["status"] == "queued"
            await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            doc_rev = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert doc_rev["status"] == "review_required"
            ver = doc_rev["current_version"]
            assert (
                await c.post(
                    f"/api/v1/documents/{doc_id}/approve",
                    json={"version_id": ver["id"], "content_hash": ver["content_hash"]},
                    headers=h,
                )
            ).status_code == 200

            import app.services.internal_workflow as iw_mod

            def _exploding_render(**_: object) -> object:
                raise ValueError("Simulated transient local render IO failure")

            monkeypatch.setattr(iw_mod, "render_meeting_minutes_docx", _exploding_render)
            g1 = (await c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)).json()["data"]
            assert g1["job"]["status"] == "queued"
            assert g1["job"]["attempt_count"] == 0
            rnd_job_id = g1["job"]["id"]
            await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            r_job_1 = (await c.get(f"/api/v1/jobs/{rnd_job_id}", headers=h)).json()["data"]
            assert r_job_1["status"] == "queued"
            assert r_job_1["attempt_count"] == 1

            async with session_factory() as s:
                rj = await s.get(Job, UUID(rnd_job_id))
                assert rj is not None
                rj.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
                await s.commit()

            await c.post(
                disp_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=disp_path, raw_body=b"{}"
                ),
            )
            doc_rnd_fail = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert doc_rnd_fail["status"] == "failed"
            assert doc_rnd_fail["approved_version_id"] == ver["id"]
            # Render retries & failures NEVER create/consume/release credits
            w_render = (await c.get(f"/api/v1/workspaces/{ws_id}/credits", headers=h)).json()[
                "data"
            ]
            assert w_render["available_balance"] == 8
            assert w_render["reserved_balance"] == 0
    finally:
        await engine.dispose()


async def test_separated_request_nonce_vs_outcome_id_and_attempt_scoped_callback_gate(
    tmp_path: Path,
) -> None:
    """Verify all 5 attempt-scoped callback rules and persistent rejected audit commits."""
    engine, session_factory, app, _, _, _ = _build_m9_app(
        tmp_path,
        db_name="m9_callback_gate.sqlite",
        workflow_orchestrator_provider="none",
        job_max_attempts=3,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    cb_path = "/api/v1/internal/workflows/callback"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="cb-gate@example.com", name="CB Gate"
            )
            h = {"Authorization": f"Bearer {tok}"}

            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Rapat Callback Gate"},
                    headers=h,
                )
            ).json()["data"]["id"]
            src_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": (
                            "Judul Rapat: Callback Gate\nKeputusan: Uji superseded attempts"
                        ),
                    },
                    headers=h,
                )
            ).json()["data"]["id"]
            proc = (await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)).json()["data"]
            ai_job_id = proc["jobs"][0]["id"]

            # Simulate attempt 2 running on exec-a2 while attempt 1 timed out
            async with session_factory() as s:
                j = await s.get(Job, UUID(ai_job_id))
                assert j is not None
                j.status = "running"
                j.attempt_count = 2
                j.external_execution_id = "exec-a2"
                j.lease_expires_at = datetime.now(UTC) + timedelta(seconds=120)
                s.add(
                    JobAttempt(
                        job_id=j.id,
                        attempt_number=1,
                        provider_execution_id="exec-a1",
                        status="failed",
                        error_code="JOB_LEASE_EXPIRED",
                    )
                )
                s.add(
                    JobAttempt(
                        job_id=j.id,
                        attempt_number=2,
                        provider_execution_id="exec-a2",
                        status="running",
                    )
                )
                await s.commit()

            # Case 3: Failed callback from superseded attempt 1 -> 200 ignored_duplicate
            superseded_fail_body = json.dumps(
                {
                    "job_id": ai_job_id,
                    "workflow_key": "meeting_minutes_v1",
                    "workflow_version": "v1",
                    "document_type": "meeting_minutes",
                    "event_type": "failed",
                    "attempt_number": 1,
                    "external_execution_id": "exec-a1",
                    "outcome_id": f"out:workflow:{ai_job_id}:a1:exec-a1:failed",
                    "error_code": "AI_PROVIDER_TIMEOUT",
                    "safe_error_message": "Timeout dari percobaan 1 yang usang",
                }
            ).encode("utf-8")
            sup_fail_res = await c.post(
                cb_path,
                content=superseded_fail_body,
                headers=_sign_internal_headers(
                    method="POST", canonical_path=cb_path, raw_body=superseded_fail_body
                ),
            )
            assert sup_fail_res.status_code == 200
            assert sup_fail_res.json()["data"]["result_status"] == "ignored_duplicate"
            assert sup_fail_res.json()["data"]["job_status"] == "running"

            # Verify attempt_count stayed 2 & credits stayed reserved
            async with session_factory() as s:
                j_mid = await s.get(Job, UUID(ai_job_id))
                assert j_mid is not None and j_mid.attempt_count == 2 and j_mid.status == "running"

            # Case 4: Completed callback from superseded attempt 1 -> 409 + rejected audit
            sup_ok_body = json.dumps(
                {
                    "job_id": ai_job_id,
                    "workflow_key": "meeting_minutes_v1",
                    "workflow_version": "v1",
                    "document_type": "meeting_minutes",
                    "event_type": "completed",
                    "attempt_number": 1,
                    "external_execution_id": "exec-a1",
                    "outcome_id": f"out:workflow:{ai_job_id}:a1:exec-a1:completed",
                    "result": {
                        "meeting_title": "Callback Gate",
                        "decisions": [
                            {
                                "decision": "Uji superseded attempts",
                                "source_id": src_id,
                                "excerpt": "Keputusan: Uji superseded attempts",
                            }
                        ],
                        "provenance": [
                            {
                                "field_path": "decisions",
                                "source_id": src_id,
                                "source_name": "Catatan Teks",
                                "source_type": "text",
                                "excerpt": "Keputusan: Uji superseded attempts",
                            }
                        ],
                    },
                }
            ).encode("utf-8")
            sup_ok_nonce = f"nonce-sup-ok-{uuid4()}"
            sup_ok_res = await c.post(
                cb_path,
                content=sup_ok_body,
                headers=_sign_internal_headers(
                    method="POST",
                    canonical_path=cb_path,
                    raw_body=sup_ok_body,
                    event_id=sup_ok_nonce,
                ),
            )
            assert sup_ok_res.status_code == 409
            assert sup_ok_res.json()["error"]["code"] == "INVALID_JOB_STATE"

            async with session_factory() as s:
                rej_row = await s.scalar(
                    select(WorkflowCallbackEvent).where(
                        WorkflowCallbackEvent.event_id == sup_ok_nonce
                    )
                )
                assert rej_row is not None and rej_row.result_status == "rejected"

            # Case 1: Active attempt 2 completed -> 200 processed!
            ok_outcome_id = f"out:workflow:{ai_job_id}:a2:exec-a2:completed"
            active_ok_body = json.dumps(
                {
                    "job_id": ai_job_id,
                    "workflow_key": "meeting_minutes_v1",
                    "workflow_version": "v1",
                    "document_type": "meeting_minutes",
                    "event_type": "completed",
                    "attempt_number": 2,
                    "external_execution_id": "exec-a2",
                    "outcome_id": ok_outcome_id,
                    "result": {
                        "meeting_title": "Callback Gate",
                        "decisions": [
                            {
                                "decision": "Uji superseded attempts",
                                "source_id": src_id,
                                "excerpt": "Keputusan: Uji superseded attempts",
                            }
                        ],
                        "provenance": [
                            {
                                "field_path": "decisions",
                                "source_id": src_id,
                                "source_name": "Catatan Teks",
                                "source_type": "text",
                                "excerpt": "Keputusan: Uji superseded attempts",
                            }
                        ],
                    },
                }
            ).encode("utf-8")
            nonce_a2_1 = f"nonce-a2-1-{uuid4()}"
            ok_res_1 = await c.post(
                cb_path,
                content=active_ok_body,
                headers=_sign_internal_headers(
                    method="POST",
                    canonical_path=cb_path,
                    raw_body=active_ok_body,
                    event_id=nonce_a2_1,
                ),
            )
            assert ok_res_1.status_code == 200
            assert ok_res_1.json()["data"]["result_status"] == "processed"

            # Replay exact request_nonce -> 409 CALLBACK_INVALID
            replay_res = await c.post(
                cb_path,
                content=active_ok_body,
                headers=_sign_internal_headers(
                    method="POST",
                    canonical_path=cb_path,
                    raw_body=active_ok_body,
                    event_id=nonce_a2_1,
                ),
            )
            assert replay_res.status_code == 409
            assert replay_res.json()["error"]["code"] == "CALLBACK_INVALID"

            # Case 2: Retransmission with fresh nonce & same outcome_id -> 200 ignored_duplicate
            dup_res = await c.post(
                cb_path,
                content=active_ok_body,
                headers=_sign_internal_headers(
                    method="POST",
                    canonical_path=cb_path,
                    raw_body=active_ok_body,
                    event_id=f"nonce-a2-2-{uuid4()}",
                ),
            )
            assert dup_res.status_code == 200
            assert dup_res.json()["data"]["result_status"] == "ignored_duplicate"

            # Conflicting payload with same outcome_id & fresh nonce -> 409 + rejected row
            conflict_body = json.dumps(
                {
                    "job_id": ai_job_id,
                    "workflow_key": "meeting_minutes_v1",
                    "workflow_version": "v1",
                    "document_type": "meeting_minutes",
                    "event_type": "completed",
                    "attempt_number": 2,
                    "external_execution_id": "exec-a2",
                    "outcome_id": ok_outcome_id,
                    "result": {
                        "meeting_title": "MUTATED TITLE FOR SAME OUTCOME",
                        "decisions": [
                            {
                                "decision": "Uji superseded attempts",
                                "source_id": src_id,
                                "excerpt": "Keputusan: Uji superseded attempts",
                            }
                        ],
                        "provenance": [
                            {
                                "field_path": "decisions",
                                "source_id": src_id,
                                "source_name": "Catatan Teks",
                                "source_type": "text",
                                "excerpt": "Keputusan: Uji superseded attempts",
                            }
                        ],
                    },
                }
            ).encode("utf-8")
            conflict_nonce = f"nonce-conflict-{uuid4()}"
            conflict_res = await c.post(
                cb_path,
                content=conflict_body,
                headers=_sign_internal_headers(
                    method="POST",
                    canonical_path=cb_path,
                    raw_body=conflict_body,
                    event_id=conflict_nonce,
                ),
            )
            assert conflict_res.status_code == 409
            assert conflict_res.json()["error"]["code"] == "CALLBACK_INVALID"

            async with session_factory() as s:
                confl_row = await s.scalar(
                    select(WorkflowCallbackEvent).where(
                        WorkflowCallbackEvent.event_id == conflict_nonce
                    )
                )
                assert confl_row is not None and confl_row.result_status == "rejected"
                ver_count = await s.scalar(
                    select(func.count(DocumentVersion.id)).where(
                        DocumentVersion.document_id == UUID(doc_id)
                    )
                )
                assert ver_count == 1
    finally:
        await engine.dispose()


async def test_heartbeat_renewal_and_reconciler_lease_expiry_and_liveness(tmp_path: Path) -> None:
    """Verify heartbeat renewal, stale-attempt 409, and reconciler lease/credit recovery."""
    engine, session_factory, app, _, _, _ = _build_m9_app(
        tmp_path,
        db_name="m9_hb_reconcile.sqlite",
        workflow_orchestrator_provider="none",
        job_max_attempts=2,
        job_lease_ttl_seconds=60,
        job_heartbeat_extend_seconds=45,
        job_retry_base_delay_seconds=1,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(c, email="hb-rec@example.com", name="HB Rec")
            h = {"Authorization": f"Bearer {tok}"}

            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Rapat Lease Heartbeat"},
                    headers=h,
                )
            ).json()["data"]["id"]
            assert (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": "Judul Rapat: Lease Test\nKeputusan: Uji heartbeat & reconcile",
                    },
                    headers=h,
                )
            ).status_code == 201
            proc = (await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)).json()["data"]
            ai_job_id = proc["jobs"][0]["id"]

            async with session_factory() as s:
                j = await s.get(Job, UUID(ai_job_id))
                assert j is not None
                j.status = "running"
                j.attempt_count = 1
                j.external_execution_id = "exec-hb-1"
                j.lease_expires_at = datetime.now(UTC) + timedelta(seconds=15)
                s.add(
                    JobAttempt(
                        job_id=j.id,
                        attempt_number=1,
                        provider_execution_id="exec-hb-1",
                        status="running",
                    )
                )
                res_row = await s.scalar(
                    select(CreditReservation).where(CreditReservation.job_id == j.id)
                )
                assert res_row is not None
                # Even if reservation expires early, DbJobLivenessChecker protects active jobs!
                res_row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
                await s.commit()

            hb_path = f"/api/v1/internal/jobs/{ai_job_id}/heartbeat"
            hb_ok_body = json.dumps(
                {"attempt_number": 1, "external_execution_id": "exec-hb-1"}
            ).encode("utf-8")
            hb_ok = await c.post(
                hb_path,
                content=hb_ok_body,
                headers=_sign_internal_headers(
                    method="POST", canonical_path=hb_path, raw_body=hb_ok_body
                ),
            )
            assert hb_ok.status_code == 200
            assert hb_ok.json()["data"]["attempt_number"] == 1

            # Wrong execution ID -> 409 INVALID_JOB_STATE
            hb_bad_body = json.dumps(
                {"attempt_number": 1, "external_execution_id": "exec-stale"}
            ).encode("utf-8")
            hb_bad = await c.post(
                hb_path,
                content=hb_bad_body,
                headers=_sign_internal_headers(
                    method="POST", canonical_path=hb_path, raw_body=hb_bad_body
                ),
            )
            assert hb_bad.status_code == 409
            assert hb_bad.json()["error"]["code"] == "INVALID_JOB_STATE"

            # Reconcile BEFORE lease expires -> job stays running & reservation stays reserved!
            rec_path = "/api/v1/internal/jobs/reconcile"
            rec_0 = await c.post(
                rec_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=rec_path, raw_body=b"{}"
                ),
            )
            assert rec_0.status_code == 200
            assert rec_0.json()["data"]["expired_leases_checked"] == 0
            assert rec_0.json()["data"]["released_reservations"] == 0

            # Force attempt 1 lease expired -> reconciler queues retry, holds credits!
            async with session_factory() as s:
                j = await s.get(Job, UUID(ai_job_id))
                assert j is not None
                j.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
                await s.commit()

            rec_1 = await c.post(
                rec_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=rec_path, raw_body=b"{}"
                ),
            )
            assert rec_1.status_code == 200
            assert rec_1.json()["data"]["requeued_jobs"] == 1
            assert rec_1.json()["data"]["released_reservations"] == 0

            # Heartbeat after lease expired / requeued -> 409!
            hb_late = await c.post(
                hb_path,
                content=hb_ok_body,
                headers=_sign_internal_headers(
                    method="POST", canonical_path=hb_path, raw_body=hb_ok_body
                ),
            )
            assert hb_late.status_code == 409

            # Expire final attempt (attempt 2, max_attempts=2) -> terminal failed + release!
            async with session_factory() as s:
                j = await s.get(Job, UUID(ai_job_id))
                assert j is not None
                j.status = "running"
                j.attempt_count = 2
                j.external_execution_id = "exec-hb-2"
                j.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
                s.add(
                    JobAttempt(
                        job_id=j.id,
                        attempt_number=2,
                        provider_execution_id="exec-hb-2",
                        status="running",
                    )
                )
                await s.commit()

            rec_2 = await c.post(
                rec_path,
                content=b"{}",
                headers=_sign_internal_headers(
                    method="POST", canonical_path=rec_path, raw_body=b"{}"
                ),
            )
            assert rec_2.status_code == 200
            assert rec_2.json()["data"]["failed_jobs"] == 1
            wallet_final = (await c.get(f"/api/v1/workspaces/{ws_id}/credits", headers=h)).json()[
                "data"
            ]
            assert wallet_final["available_balance"] == 10
            assert wallet_final["reserved_balance"] == 0
    finally:
        await engine.dispose()


async def test_direct_lifespan_sweeper_and_worker_http_lease_loss_integration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify direct lifespan sweeper (zero ASGITransport) + real Worker lease-loss 409."""
    engine, session_factory, app, settings, storage, replay_guard = _build_m9_app(
        tmp_path,
        db_name="m9_sweeper.sqlite",
        workflow_orchestrator_provider="none",
        job_max_attempts=3,
        job_sweeper_enabled=True,
        job_sweeper_interval_seconds=0.05,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    app.state.sweeper_session_factory = session_factory
    app.state.sweeper_storage = storage

    try:
        # 1. Queue job via /process while orchestrator="none", then enable python & sweeper
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="sweeper@example.com", name="Sweeper User"
            )
            h = {"Authorization": f"Bearer {tok}"}
            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Rapat Direct Sweeper"},
                    headers=h,
                )
            ).json()["data"]["id"]
            assert (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": (
                            "Judul Rapat: Direct Sweeper\n"
                            "Peserta: Sakti, Budi\n"
                            "Agenda: Verifikasi sweeper\n"
                            "Keputusan: Sweeper berjalan langsung tanpa ASGITransport"
                        ),
                    },
                    headers=h,
                )
            ).status_code == 201
            proc = (await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)).json()["data"]
            assert proc["jobs"][0]["status"] == "queued"

        # Switch to python orchestrator & start lifespan cleanly -> sweeper completes job!
        settings.workflow_orchestrator_provider = "python"
        async with app.router.lifespan_context(app):
            deadline = time.monotonic() + 3.0
            done_status = "processing"
            while time.monotonic() < deadline:
                async with session_factory() as s:
                    doc_row = await s.get(Document, UUID(doc_id))
                    if (
                        doc_row is not None
                        and doc_row.status == "review_required"
                        and getattr(app.state, "sweeper_ticks", 0) >= 1
                    ):
                        done_status = doc_row.status
                        break
                await asyncio.sleep(0.05)
            assert done_status == "review_required"
            assert getattr(app.state, "sweeper_ticks", 0) >= 1

        # 2. Wire real Python Worker HTTP + Backend heartbeat to verify 409 abort
        if str(_WORKER_ROOT) not in sys.path:
            sys.path.insert(0, str(_WORKER_ROOT))
        WorkerSettings = importlib.import_module("worker_app.core.config").WorkerSettings
        create_worker_app = importlib.import_module("worker_app.main").create_worker_app
        worker_main = importlib.import_module("worker_app.main")

        worker_app = create_worker_app(
            WorkerSettings(
                environment="test",
                internal_hmac_secret=INTERNAL_SECRET,
                backend_internal_base_url="http://internal-backend",
                worker_heartbeat_interval_seconds=0.05,
                worker_job_timeout_seconds=5.0,
            )
        )
        entered = threading.Event()
        release = threading.Event()
        real_render = worker_main.render_meeting_minutes_docx

        def _blocking_render(**kwargs: object):
            entered.set()
            release.wait(timeout=2.0)
            return real_render(**kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(worker_main, "render_meeting_minutes_docx", _blocking_render)

        async with (
            AsyncClient(
                transport=ASGITransport(app=app), base_url="http://internal-backend"
            ) as backend_c,
            AsyncClient(
                transport=ASGITransport(app=worker_app), base_url="http://worker-service"
            ) as worker_c,
        ):
            worker_app.state.upload_http_client = backend_c
            worker_app.state.callback_http_client = backend_c

            # Create running render job whose lease already expired in Backend DB
            async with session_factory() as s:
                doc_row = await s.get(Document, UUID(doc_id))
                assert doc_row is not None and doc_row.current_version_id is not None
                await ensure_builtin_templates_seeded(session=s, storage=storage)
                render_job_id = uuid4()
                out_key = storage.build_artifact_key(
                    workspace_id=doc_row.workspace_id,
                    document_id=doc_row.id,
                    job_id=render_job_id,
                    filename="lease-abort.docx",
                )
                tpl_ver = await s.scalar(select(Job).where(Job.document_id == doc_row.id).limit(1))
                assert tpl_ver is not None
                s.add(
                    Job(
                        id=render_job_id,
                        workspace_id=doc_row.workspace_id,
                        document_id=doc_row.id,
                        job_type="docx_render",
                        status="running",
                        workflow_key="docx_render_v1",
                        workflow_version="v1",
                        workflow_provider="python_worker",
                        external_execution_id="exec-lost-1",
                        idempotency_key=f"render:{render_job_id}",
                        attempt_count=1,
                        lease_expires_at=datetime.now(UTC) - timedelta(seconds=5),
                        expected_output_object_key=out_key,
                    )
                )
                await s.commit()

            doc_x = docx.Document()
            doc_x.add_paragraph("{{meeting_title}}")
            import io

            buf = io.BytesIO()
            doc_x.save(buf)
            tpl_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

            wrk_req = json.dumps(
                {
                    "job_id": str(render_job_id),
                    "template_base64": tpl_b64,
                    "mapping": {"meeting_title": "meeting_title"},
                    "structured_content": {"meeting_title": "Lease Abort"},
                    "document_metadata": {},
                    "output_object_key": out_key,
                    "upload_url": "http://internal-backend/api/v1/storage/presigned-upload?ok=1",
                    "deliver_callback": True,
                    "attempt_number": 1,
                    "external_execution_id": "exec-lost-1",
                    "enable_heartbeat": True,
                }
            ).encode("utf-8")
            wrk_headers = _sign_internal_headers(
                method="POST",
                canonical_path="/api/v1/internal/render-docx",
                raw_body=wrk_req,
            )
            wrk_res = await worker_c.post(
                "/api/v1/internal/render-docx", content=wrk_req, headers=wrk_headers
            )
            release.set()
            assert wrk_res.status_code == 409
            assert entered.is_set() is True
            assert storage.object_exists(object_key=out_key) is False
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 3. PostgreSQL 16 Concurrency Matrix
# ---------------------------------------------------------------------------


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _create_pg_db(admin_url: str, db_name: str) -> None:
    eng = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with eng.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    finally:
        await eng.dispose()


@pytest.fixture(name="pg_m9_db_url")
def fixture_pg_m9_db_url(tmp_path: Path) -> Iterator[str]:
    pg_bin = Path("/usr/lib/postgresql/16/bin")
    initdb_bin = pg_bin / "initdb"
    pg_ctl_bin = pg_bin / "pg_ctl"
    if not initdb_bin.exists() or not pg_ctl_bin.exists():
        pytest.skip("PostgreSQL 16 binaries not installed locally")

    pg_root = tmp_path / "pg_m9_root"
    pg_root.mkdir(parents=True, exist_ok=True)
    pg_data = pg_root / "pgdata"
    pg_log = pg_root / "pg.log"
    port = _find_free_port()

    subprocess.run(
        [str(initdb_bin), "-D", str(pg_data), "-U", "postgres", "--auth=trust"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            str(pg_ctl_bin),
            "-D",
            str(pg_data),
            "-l",
            str(pg_log),
            "-o",
            f"-k {pg_root} -p {port}",
            "start",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        admin_url = f"postgresql+asyncpg://postgres@127.0.0.1:{port}/postgres"
        db_url = f"postgresql+asyncpg://postgres@127.0.0.1:{port}/doc_saas_m9_test"
        asyncio.run(_create_pg_db(admin_url, "doc_saas_m9_test"))
        backend_dir = Path(__file__).resolve().parents[1]
        cfg = Config(str(backend_dir / "alembic.ini"))
        cfg.set_main_option("sqlalchemy.url", db_url)
        command.upgrade(cfg, "head")
        yield db_url
    finally:
        subprocess.run(
            [str(pg_ctl_bin), "-D", str(pg_data), "stop", "-m", "immediate"],
            check=False,
            capture_output=True,
            text=True,
        )


async def test_pg16_concurrent_dispatcher_reconcile_callback_and_duplicate_races(
    tmp_path: Path,
    pg_m9_db_url: str,
) -> None:
    """Verify PG16 race safety across double dispatch, callback/reconcile, & duplicate outcome."""
    engine, session_factory, app, settings, storage, replay_guard = _build_m9_app(
        tmp_path,
        db_name="unused.sqlite",
        database_url=pg_m9_db_url,
        workflow_orchestrator_provider="none",
        job_max_attempts=3,
    )

    cb_path = "/api/v1/internal/workflows/callback"
    rec_path = "/api/v1/internal/jobs/reconcile"

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="pg16-m9@example.com", name="PG16 M9"
            )
            h = {"Authorization": f"Bearer {tok}"}

            # Race 1: Concurrent dispatchers claiming the exact same queued due job
            doc1_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "PG16 Race 1 Dispatch"},
                    headers=h,
                )
            ).json()["data"]["id"]
            (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc1_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": (
                            "Judul Rapat: PG16 Race 1\n"
                            "Peserta: Sakti\n"
                            "Agenda: Claim tunggal\n"
                            "Keputusan: Hanya satu dispatcher mengklaim"
                        ),
                    },
                    headers=h,
                )
            )
            p1 = (await c.post(f"/api/v1/documents/{doc1_id}/process", headers=h)).json()["data"]
            job1_id = p1["jobs"][0]["id"]

            # Switch provider to python inside dispatcher and fire 2 concurrent dispatchers!
            settings_python = settings.model_copy(
                update={"workflow_orchestrator_provider": "python"}
            )
            disp_a = PostgresDurableJobDispatcher(
                session_factory=session_factory,
                settings=settings_python,
                storage=storage,
                replay_guard=replay_guard,
                gemini_provider=DeterministicMeetingMinutesProvider(),
            )
            disp_b = PostgresDurableJobDispatcher(
                session_factory=session_factory,
                settings=settings_python,
                storage=storage,
                replay_guard=replay_guard,
                gemini_provider=DeterministicMeetingMinutesProvider(),
            )
            res_a, res_b = await asyncio.gather(
                disp_a.dispatch_due_jobs(), disp_b.dispatch_due_jobs()
            )
            assert res_a.claimed_count + res_b.claimed_count == 1

            async with session_factory() as s:
                j1 = await s.get(Job, UUID(job1_id))
                assert j1 is not None
                assert j1.status == "completed"
                assert j1.attempt_count == 1
                attempts1 = (
                    await s.scalars(select(JobAttempt).where(JobAttempt.job_id == UUID(job1_id)))
                ).all()
                assert len(attempts1) == 1

            # Race 2: Concurrent callback delivery vs lease-expiry reconciler on running attempt
            doc2_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "PG16 Race 2 Callback vs Reconcile"},
                    headers=h,
                )
            ).json()["data"]["id"]
            src2_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc2_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": (
                            "Judul Rapat: PG16 Race 2\nKeputusan: Serialisasi lock kanonik"
                        ),
                    },
                    headers=h,
                )
            ).json()["data"]["id"]
            p2 = (await c.post(f"/api/v1/documents/{doc2_id}/process", headers=h)).json()["data"]
            job2_id = p2["jobs"][0]["id"]

            async with session_factory() as s:
                j2 = await s.get(Job, UUID(job2_id))
                assert j2 is not None
                j2.status = "running"
                j2.attempt_count = 1
                j2.external_execution_id = "pg-exec-race2"
                j2.lease_expires_at = datetime.now(UTC) - timedelta(seconds=2)
                s.add(
                    JobAttempt(
                        job_id=j2.id,
                        attempt_number=1,
                        provider_execution_id="pg-exec-race2",
                        status="running",
                    )
                )
                await s.commit()

            race2_cb = json.dumps(
                {
                    "job_id": job2_id,
                    "workflow_key": "meeting_minutes_v1",
                    "workflow_version": "v1",
                    "document_type": "meeting_minutes",
                    "event_type": "completed",
                    "attempt_number": 1,
                    "external_execution_id": "pg-exec-race2",
                    "outcome_id": f"out:workflow:{job2_id}:a1:pg-exec-race2:completed",
                    "result": {
                        "meeting_title": "PG16 Race 2",
                        "decisions": [
                            {
                                "decision": "Serialisasi lock kanonik",
                                "source_id": src2_id,
                                "excerpt": "Keputusan: Serialisasi lock kanonik",
                            }
                        ],
                        "provenance": [
                            {
                                "field_path": "decisions",
                                "source_id": src2_id,
                                "source_name": "Catatan Teks",
                                "source_type": "text",
                                "excerpt": "Keputusan: Serialisasi lock kanonik",
                            }
                        ],
                    },
                }
            ).encode("utf-8")

            cb_r, rec_r = await asyncio.gather(
                c.post(
                    cb_path,
                    content=race2_cb,
                    headers=_sign_internal_headers(
                        method="POST", canonical_path=cb_path, raw_body=race2_cb
                    ),
                ),
                c.post(
                    rec_path,
                    content=b"{}",
                    headers=_sign_internal_headers(
                        method="POST", canonical_path=rec_path, raw_body=b"{}"
                    ),
                ),
            )
            assert rec_r.status_code == 200
            # Either callback committed cleanly (200) or reconciler expired first -> 409 rejected!
            assert cb_r.status_code in (200, 409)

            # Check credit conservation & lock consistency
            async with session_factory() as s:
                wallet_pg = await s.scalar(
                    select(CreditWallet).where(CreditWallet.workspace_id == UUID(ws_id))
                )
                assert wallet_pg is not None
                assert wallet_pg.available_balance == 6
                if cb_r.status_code == 200:
                    assert wallet_pg.reserved_balance == 0
                else:
                    assert wallet_pg.reserved_balance == 2

            # Race 3: Concurrent identical outcome_id with DISTINCT request_nonce
            doc3_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "PG16 Race 3 Dup Outcome"},
                    headers=h,
                )
            ).json()["data"]["id"]
            src3_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc3_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": ("Judul Rapat: PG16 Race 3\nKeputusan: Idempotensi outcome_id"),
                    },
                    headers=h,
                )
            ).json()["data"]["id"]
            p3 = (await c.post(f"/api/v1/documents/{doc3_id}/process", headers=h)).json()["data"]
            job3_id = p3["jobs"][0]["id"]

            async with session_factory() as s:
                j3 = await s.get(Job, UUID(job3_id))
                assert j3 is not None
                j3.status = "running"
                j3.attempt_count = 1
                j3.external_execution_id = "pg-exec-race3"
                j3.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)
                s.add(
                    JobAttempt(
                        job_id=j3.id,
                        attempt_number=1,
                        provider_execution_id="pg-exec-race3",
                        status="running",
                    )
                )
                await s.commit()

            dup_cb_body = json.dumps(
                {
                    "job_id": job3_id,
                    "workflow_key": "meeting_minutes_v1",
                    "workflow_version": "v1",
                    "document_type": "meeting_minutes",
                    "event_type": "completed",
                    "attempt_number": 1,
                    "external_execution_id": "pg-exec-race3",
                    "outcome_id": f"out:workflow:{job3_id}:a1:pg-exec-race3:completed",
                    "result": {
                        "meeting_title": "PG16 Race 3",
                        "decisions": [
                            {
                                "decision": "Idempotensi outcome_id",
                                "source_id": src3_id,
                                "excerpt": "Keputusan: Idempotensi outcome_id",
                            }
                        ],
                        "provenance": [
                            {
                                "field_path": "decisions",
                                "source_id": src3_id,
                                "source_name": "Catatan Teks",
                                "source_type": "text",
                                "excerpt": "Keputusan: Idempotensi outcome_id",
                            }
                        ],
                    },
                }
            ).encode("utf-8")

            dup_r1, dup_r2 = await asyncio.gather(
                c.post(
                    cb_path,
                    content=dup_cb_body,
                    headers=_sign_internal_headers(
                        method="POST",
                        canonical_path=cb_path,
                        raw_body=dup_cb_body,
                        event_id=f"pg-dup-1-{uuid4()}",
                    ),
                ),
                c.post(
                    cb_path,
                    content=dup_cb_body,
                    headers=_sign_internal_headers(
                        method="POST",
                        canonical_path=cb_path,
                        raw_body=dup_cb_body,
                        event_id=f"pg-dup-2-{uuid4()}",
                    ),
                ),
            )
            assert dup_r1.status_code == 200
            assert dup_r2.status_code == 200
            assert sorted(
                [
                    dup_r1.json()["data"]["result_status"],
                    dup_r2.json()["data"]["result_status"],
                ]
            ) == ["ignored_duplicate", "processed"]

            async with session_factory() as s:
                proc_events = await s.scalar(
                    select(func.count(WorkflowCallbackEvent.id)).where(
                        WorkflowCallbackEvent.job_id == UUID(job3_id),
                        WorkflowCallbackEvent.result_status == "processed",
                    )
                )
                assert proc_events == 1
                vers3 = await s.scalar(
                    select(func.count(DocumentVersion.id)).where(
                        DocumentVersion.document_id == UUID(doc3_id)
                    )
                )
                assert vers3 == 1
    finally:
        await engine.dispose()


async def test_pg16_barrier_concurrency_matrix_and_nonce_races(
    tmp_path: Path,
    pg_m9_db_url: str,
) -> None:
    """Barrier-synchronized PG16 concurrency matrix (Scenarios 1-6 + C1 durable nonces)."""
    engine, session_factory, app, settings, storage, replay_guard = _build_m9_app(
        tmp_path,
        db_name="unused.sqlite",
        database_url=pg_m9_db_url,
        workflow_orchestrator_provider="none",
        job_max_attempts=3,
    )
    cb_path = "/api/v1/internal/workflows/callback"
    disp_path = "/api/v1/internal/jobs/dispatch"
    rec_path = "/api/v1/internal/jobs/reconcile"

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="pg16-barrier@example.com", name="PG16 Barrier"
            )
            h = {"Authorization": f"Bearer {tok}"}

            # Scenario 1 (Barrier=2): Concurrent PostgresDurableJobDispatcher claims
            d1_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Barrier Race 1"},
                    headers=h,
                )
            ).json()["data"]["id"]
            (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{d1_id}/sources",
                    json={"source_type": "text", "raw_text": "Keputusan: Uji barrier claim"},
                    headers=h,
                )
            )
            await c.post(f"/api/v1/documents/{d1_id}/process", headers=h)

            settings_py = settings.model_copy(update={"workflow_orchestrator_provider": "python"})
            disp_a = PostgresDurableJobDispatcher(
                session_factory=session_factory,
                settings=settings_py,
                storage=storage,
                replay_guard=InMemoryReplayGuard(),
                gemini_provider=DeterministicMeetingMinutesProvider(),
            )
            disp_b = PostgresDurableJobDispatcher(
                session_factory=session_factory,
                settings=settings_py,
                storage=storage,
                replay_guard=InMemoryReplayGuard(),
                gemini_provider=DeterministicMeetingMinutesProvider(),
            )
            b1 = asyncio.Barrier(2)

            async def _claim(d: PostgresDurableJobDispatcher) -> int:
                await b1.wait()
                res = await d.dispatch_due_jobs()
                return res.claimed_count

            c_a, c_b = await asyncio.gather(_claim(disp_a), _claim(disp_b))
            assert c_a + c_b == 1

            # Scenario 2 + Scenario 4 (Barrier=2): Stale attempt 1 vs reconciled/active attempt 2
            d2_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Barrier Stale vs Active Attempt"},
                    headers=h,
                )
            ).json()["data"]["id"]
            src2_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{d2_id}/sources",
                    json={"source_type": "text", "raw_text": "Keputusan: Attempt 2 menang"},
                    headers=h,
                )
            ).json()["data"]["id"]
            p2 = (await c.post(f"/api/v1/documents/{d2_id}/process", headers=h)).json()["data"]
            j2_id = UUID(p2["jobs"][0]["id"])

            async with session_factory() as s:
                j2 = await s.get(Job, j2_id)
                assert j2 is not None
                j2.status = "running"
                j2.attempt_count = 1
                j2.external_execution_id = "pg-exec-a1"
                j2.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
                s.add(
                    JobAttempt(
                        job_id=j2.id,
                        attempt_number=1,
                        provider_execution_id="pg-exec-a1",
                        status="running",
                    )
                )
                await s.commit()

            # Reconcile expires attempt 1 -> queued; bump retry due -> set attempt 2 running
            assert (await disp_a.reconcile_jobs()).requeued_jobs >= 1
            async with session_factory() as s:
                j2 = await s.get(Job, j2_id)
                assert j2 is not None
                assert j2.status == "queued"
                j2.status = "running"
                j2.attempt_count = 2
                j2.external_execution_id = "pg-exec-a2"
                j2.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)
                s.add(
                    JobAttempt(
                        job_id=j2.id,
                        attempt_number=2,
                        provider_execution_id="pg-exec-a2",
                        status="running",
                    )
                )
                await s.commit()

            def _make_cb(job_uuid: UUID, attempt_num: int, exec_id: str, title: str) -> bytes:
                return json.dumps(
                    {
                        "job_id": str(job_uuid),
                        "workflow_key": "meeting_minutes_v1",
                        "workflow_version": "v1",
                        "document_type": "meeting_minutes",
                        "event_type": "completed",
                        "attempt_number": attempt_num,
                        "external_execution_id": exec_id,
                        "outcome_id": f"out:workflow:{job_uuid}:a{attempt_num}:{exec_id}:ok",
                        "result": {
                            "meeting_title": title,
                            "meeting_date": "2026-11-25",
                            "attendees": ["Sakti"],
                            "agenda_items": ["Agenda Barrier"],
                            "decisions": [
                                {
                                    "decision": title,
                                    "source_id": src2_id,
                                    "excerpt": "Keputusan: Attempt 2 menang",
                                }
                            ],
                            "provenance": [
                                {
                                    "field_path": "decisions",
                                    "source_id": src2_id,
                                    "source_name": "Catatan Teks",
                                    "source_type": "text",
                                    "excerpt": "Keputusan: Attempt 2 menang",
                                }
                            ],
                        },
                    }
                ).encode("utf-8")

            stale_body = _make_cb(j2_id, 1, "pg-exec-a1", "Stale Attempt 1")
            active_body = _make_cb(j2_id, 2, "pg-exec-a2", "Active Attempt 2")
            b4 = asyncio.Barrier(2)

            async def _post_signed(path: str, body: bytes) -> httpx.Response:
                await b4.wait()
                return await c.post(
                    path,
                    content=body,
                    headers=_sign_internal_headers(
                        method="POST", canonical_path=path, raw_body=body
                    ),
                )

            stale_res, active_res = await asyncio.gather(
                _post_signed(cb_path, stale_body),
                _post_signed(cb_path, active_body),
            )
            assert stale_res.status_code == 409
            assert stale_res.json()["error"]["code"] in (
                "STALE_ATTEMPT_REJECTED",
                "INVALID_JOB_STATE",
            )
            assert active_res.status_code == 200
            d2_after = (await c.get(f"/api/v1/documents/{d2_id}", headers=h)).json()["data"]
            assert d2_after["current_version"]["structured_content"]["meeting_title"] == (
                "Active Attempt 2"
            )

            # Scenario 3 (Barrier=2): Same outcome_id, distinct request_nonce on FRESH active job
            from app.services.internal_workflow import InternalWorkflowService

            d_dup_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Barrier Fresh Dup Outcome"},
                    headers=h,
                )
            ).json()["data"]["id"]
            src_dup_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{d_dup_id}/sources",
                    json={"source_type": "text", "raw_text": "Keputusan: First commit race"},
                    headers=h,
                )
            ).json()["data"]["id"]
            p_dup = (await c.post(f"/api/v1/documents/{d_dup_id}/process", headers=h)).json()[
                "data"
            ]
            j_dup_id = UUID(p_dup["jobs"][0]["id"])
            async with session_factory() as s:
                j_dup = await s.get(Job, j_dup_id)
                assert j_dup is not None
                j_dup.status = "running"
                j_dup.attempt_count = 1
                j_dup.external_execution_id = "pg-exec-dup-fresh"
                j_dup.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)
                s.add(
                    JobAttempt(
                        job_id=j_dup.id,
                        attempt_number=1,
                        provider_execution_id="pg-exec-dup-fresh",
                        status="running",
                    )
                )
                await s.commit()

            dup_body = json.dumps(
                {
                    "job_id": str(j_dup_id),
                    "workflow_key": "meeting_minutes_v1",
                    "workflow_version": "v1",
                    "document_type": "meeting_minutes",
                    "event_type": "completed",
                    "attempt_number": 1,
                    "external_execution_id": "pg-exec-dup-fresh",
                    "outcome_id": f"out:workflow:{j_dup_id}:a1:pg-exec-dup-fresh:ok",
                    "result": {
                        "meeting_title": "First Commit Duplicate Race",
                        "decisions": [
                            {
                                "decision": "First commit race",
                                "source_id": src_dup_id,
                                "excerpt": "Keputusan: First commit race",
                            }
                        ],
                        "provenance": [
                            {
                                "field_path": "decisions",
                                "source_id": src_dup_id,
                                "source_name": "Catatan Teks",
                                "source_type": "text",
                                "excerpt": "Keputusan: First commit race",
                            }
                        ],
                    },
                }
            ).encode("utf-8")

            b3 = asyncio.Barrier(2)

            async def _handle_dup_cb(idx: int) -> str:
                hdrs = _sign_internal_headers(
                    method="POST",
                    canonical_path=cb_path,
                    raw_body=dup_body,
                    event_id=f"pg-b3-{idx}-{uuid4()}",
                )
                async with session_factory() as dup_session:
                    _wrap_scalar_for_update_barrier(dup_session, b3, entity_table="documents")
                    svc = InternalWorkflowService(
                        session=dup_session,
                        settings=settings,
                        replay_guard=InMemoryReplayGuard(),
                        session_factory=session_factory,
                    )
                    ack = await svc.handle_workflow_callback(
                        raw_body=dup_body,
                        canonical_path=cb_path,
                        timestamp_header=hdrs["X-Internal-Timestamp"],
                        event_id_header=hdrs["X-Internal-Event-Id"],
                        signature_header=hdrs["X-Internal-Signature"],
                    )
                    return ack.result_status

            dup_stat1, dup_stat2 = await asyncio.gather(_handle_dup_cb(1), _handle_dup_cb(2))
            assert sorted([dup_stat1, dup_stat2]) == ["ignored_duplicate", "processed"]
            async with session_factory() as s:
                proc_cnt = await s.scalar(
                    select(func.count(WorkflowCallbackEvent.id)).where(
                        WorkflowCallbackEvent.job_id == j_dup_id,
                        WorkflowCallbackEvent.result_status == "processed",
                    )
                )
                dup_cnt = await s.scalar(
                    select(func.count(WorkflowCallbackEvent.id)).where(
                        WorkflowCallbackEvent.job_id == j_dup_id,
                        WorkflowCallbackEvent.result_status == "ignored_duplicate",
                    )
                )
                ver_cnt = await s.scalar(
                    select(func.count(DocumentVersion.id)).where(
                        DocumentVersion.document_id == UUID(d_dup_id)
                    )
                )
                assert proc_cnt == 1
                assert dup_cnt == 1
                assert ver_cnt == 1

            # Scenario 5 (Barrier=2): Concurrent POST /generate w/ identical key + distinct keys
            assert (
                await c.post(
                    f"/api/v1/documents/{d2_id}/approve",
                    json={
                        "version_id": d2_after["current_version"]["id"],
                        "content_hash": d2_after["current_version"]["content_hash"],
                    },
                    headers=h,
                )
            ).status_code == 200

            b5 = asyncio.Barrier(2)

            async def _post_gen(idem_key: str) -> httpx.Response:
                await b5.wait()
                return await c.post(
                    f"/api/v1/documents/{d2_id}/generate",
                    headers={**h, "Idempotency-Key": idem_key},
                )

            # Concurrent generate requests with distinct keys coalesce onto single active render job
            g_a, g_b = await asyncio.gather(_post_gen("k-a"), _post_gen("k-b"))
            assert g_a.status_code == 202
            assert g_b.status_code == 202
            assert g_a.json()["data"]["job"]["id"] == g_b.json()["data"]["job"]["id"]
            async with session_factory() as s:
                render_count = await s.scalar(
                    select(func.count(Job.id)).where(
                        Job.document_id == UUID(d2_id),
                        Job.job_type == "docx_render",
                    )
                )
                assert render_count == 1

            # Scenario 6 (Barrier=2): Concurrent heartbeat vs reconcile on expired render attempt
            rj_id = UUID(g_a.json()["data"]["job"]["id"])
            async with session_factory() as s:
                rj = await s.get(Job, rj_id)
                assert rj is not None
                rj.status = "running"
                rj.attempt_count = 1
                rj.external_execution_id = "pg-hb-race"
                rj.lease_expires_at = datetime.now(UTC) - timedelta(seconds=3)
                s.add(
                    JobAttempt(
                        job_id=rj.id,
                        attempt_number=1,
                        provider_execution_id="pg-hb-race",
                        status="running",
                    )
                )
                await s.commit()

            hb_path = f"/api/v1/internal/jobs/{rj_id}/heartbeat"
            hb_body = json.dumps(
                {"attempt_number": 1, "external_execution_id": "pg-hb-race"}
            ).encode("utf-8")
            b6 = asyncio.Barrier(2)

            async def _hb_call() -> httpx.Response:
                await b6.wait()
                return await c.post(
                    hb_path,
                    content=hb_body,
                    headers=_sign_internal_headers(
                        method="POST", canonical_path=hb_path, raw_body=hb_body
                    ),
                )

            async def _rec_call() -> httpx.Response:
                await b6.wait()
                return await c.post(
                    rec_path,
                    content=b"{}",
                    headers=_sign_internal_headers(
                        method="POST", canonical_path=rec_path, raw_body=b"{}"
                    ),
                )

            hb_res, rec_race_res = await asyncio.gather(_hb_call(), _rec_call())
            assert rec_race_res.status_code == 200
            assert hb_res.status_code in (200, 409)

            # C1 Backend: Signed dispatch nonce survives complete app restart (empty InMemoryGuard)
            persist_nonce = f"pg-persist-nonce-{uuid4()}"
            signed_disp_headers = _sign_internal_headers(
                method="POST",
                canonical_path=disp_path,
                raw_body=b"{}",
                event_id=persist_nonce,
            )
            first_disp = await c.post(disp_path, content=b"{}", headers=signed_disp_headers)
            assert first_disp.status_code == 200

        # Restart simulation: brand new create_app pointed at SAME pg_m9_db_url!
        engine_restarted, _, app_restarted, _, _, _ = _build_m9_app(
            tmp_path,
            db_name="unused2.sqlite",
            database_url=pg_m9_db_url,
            workflow_orchestrator_provider="none",
        )
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app_restarted), base_url="http://testserver"
            ) as c2:
                replay_after_restart = await c2.post(
                    disp_path, content=b"{}", headers=signed_disp_headers
                )
                assert replay_after_restart.status_code == 401
                assert replay_after_restart.json()["error"]["code"] == "CALLBACK_INVALID"
        finally:
            await engine_restarted.dispose()

        # Verify expired InternalRequestNonce rows are pruned cleanly by reconciler
        await disp_a.reconcile_jobs(now=datetime.now(UTC) + timedelta(hours=2))
        async with session_factory() as s:
            remaining_nonce = await s.get(InternalRequestNonce, persist_nonce)
            assert remaining_nonce is None
    finally:
        await engine.dispose()


async def test_python_workflow_adapter_heartbeat_renew_and_409_abort(
    tmp_path: Path,
) -> None:
    """Slow Gemini in PythonWorkflowAdapter renews leases and cancels cleanly on 409 lease loss."""
    from app.orchestration.base import WorkflowDispatchRequest, WorkflowInputReference
    from app.orchestration.python_adapter import PythonWorkflowAdapter
    from app.services.internal_workflow import _SessionDirectWorkflowBridge

    engine, session_factory, app, settings, _, replay_guard = _build_m9_app(
        tmp_path,
        db_name="m9_py_hb_abort.sqlite",
        workflow_orchestrator_provider="python",
        job_lease_ttl_seconds=1,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    class _SlowGemini(DeterministicMeetingMinutesProvider):
        def __init__(self, *, steal_lease_cb: object = None) -> None:
            super().__init__()
            self._steal_cb = steal_lease_cb
            self.calls = 0

        async def generate_meeting_minutes(  # type: ignore[override]
            self, bundle: SourceBundleResponse
        ) -> GeminiGenerationOutput:
            self.calls += 1
            if callable(self._steal_cb):
                await self._steal_cb()
            # Exceed hb_interval (~0.33s) so heartbeat detects lease loss and cancels cleanly
            await asyncio.sleep(1.5)
            return await super().generate_meeting_minutes(bundle)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="py-hb@example.com", name="Py HB"
            )
            h = {"Authorization": f"Bearer {tok}"}
            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Doc Py HB"},
                    headers=h,
                )
            ).json()["data"]["id"]
            await c.post(
                f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                json={"source_type": "text", "raw_text": "Keputusan: Uji heartbeat adapter"},
                headers=h,
            )
            p_res = await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)
            job_id = UUID(p_res.json()["data"]["jobs"][0]["id"])
            bundle_id = UUID(p_res.json()["data"]["source_bundle_id"])

        async with session_factory() as s:
            job = await s.get(Job, job_id)
            assert job is not None
            job.status = "running"
            job.attempt_count = 1
            job.external_execution_id = "py-exec-1"
            job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=2)
            s.add(
                JobAttempt(
                    job_id=job.id,
                    attempt_number=1,
                    provider_execution_id="py-exec-1",
                    status="running",
                )
            )
            await s.commit()

        # Simulate another attempt superseding execution while Gemini is in flight
        async def _supersede_attempt() -> None:
            await asyncio.sleep(0.06)
            async with session_factory() as s2:
                j2 = await s2.get(Job, job_id)
                assert j2 is not None
                j2.attempt_count = 2
                j2.external_execution_id = "py-exec-2"
                await s2.commit()

        bridge = _SessionDirectWorkflowBridge(
            session_factory=session_factory, settings=settings, replay_guard=replay_guard
        )
        slow_gem = _SlowGemini(steal_lease_cb=_supersede_attempt)
        adapter = PythonWorkflowAdapter(
            settings=settings, gemini_provider=slow_gem, direct_bridge=bridge
        )
        req = WorkflowDispatchRequest(
            job_id=job_id,
            workspace_id=UUID(ws_id),
            document_id=UUID(doc_id),
            source_bundle_id=bundle_id,
            workflow_key="meeting_minutes_v1",
            workflow_version="v1",
            document_type="meeting_minutes",
            attempt_number=1,
            external_execution_id="py-exec-1",
            input_reference=WorkflowInputReference(
                source_bundle_id=bundle_id,
                retrieval_endpoint=f"/api/v1/internal/source-bundles/{bundle_id}",
            ),
            callback_endpoint="/api/v1/internal/workflows/callback",
            heartbeat_endpoint=f"/api/v1/internal/jobs/{job_id}/heartbeat",
            idempotency_key=f"py-hb-req-{job_id}",
            issued_at=datetime.now(UTC),
        )
        res = await adapter.dispatch(req)
        # Aborted execution reports not accepted/cancelled and NEVER overwrites document state
        assert res.accepted is True
        assert "aborted" in (res.message or "")
        async with session_factory() as s:
            d_row = await s.get(Document, UUID(doc_id))
            assert d_row is not None
            assert d_row.status == "processing"
    finally:
        await engine.dispose()


async def test_attempt_scoped_artifact_keys_and_bounded_upload_ttl(
    tmp_path: Path,
) -> None:
    """Attempt 1 vs Attempt 2 render dispatches produce disjoint a1_/a2_ artifact object keys."""
    from app.services.builtin_templates import DOCX_CONTENT_TYPE
    from app.services.storage import verify_ranged_upload_signature

    engine, session_factory, app, settings, storage, replay_guard = _build_m9_app(
        tmp_path,
        db_name="m9_art_keys.sqlite",
        workflow_orchestrator_provider="python",
        worker_provider_mode="http",
        job_lease_ttl_seconds=600,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as s:
        await ensure_builtin_templates_seeded(session=s, storage=storage)

    captured_reqs: list[dict[str, object]] = []

    async def _worker_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/render-docx"):
            captured_reqs.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(202, json={"status": "accepted"})
        return httpx.Response(404)

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_worker_handler), base_url="http://worker"
        ) as wrk_c:
            app.state.worker_http_client = wrk_c
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as c:
                tok, ws_id = await _register_verified_user(
                    c, email="artkeys@example.com", name="Art Keys"
                )
                h = {"Authorization": f"Bearer {tok}"}
                doc_id = (
                    await c.post(
                        f"/api/v1/workspaces/{ws_id}/documents",
                        json={"title": "Doc Art Scope"},
                        headers=h,
                    )
                ).json()["data"]["id"]
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                    json={
                        "source_type": "text",
                        "raw_text": (
                            "Judul Rapat: Art Scope\n"
                            "Tanggal: 2026-11-25\n"
                            "Peserta: Sakti\n"
                            "Agenda: Uji Artifact\n"
                            "Keputusan: Key scoped attempt"
                        ),
                    },
                    headers=h,
                )
                await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)

                disp = PostgresDurableJobDispatcher(
                    session_factory=session_factory,
                    settings=settings,
                    storage=storage,
                    replay_guard=replay_guard,
                    gemini_provider=DeterministicMeetingMinutesProvider(),
                )
                await disp.dispatch_due_jobs()

                doc_rev = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
                ver = doc_rev["current_version"]
                await c.post(
                    f"/api/v1/documents/{doc_id}/approve",
                    json={"version_id": ver["id"], "content_hash": ver["content_hash"]},
                    headers=h,
                )
                gen = (await c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)).json()[
                    "data"
                ]
                rnd_job_id = UUID(gen["job"]["id"])

            disp_http = PostgresDurableJobDispatcher(
                session_factory=session_factory,
                settings=settings,
                storage=storage,
                replay_guard=replay_guard,
                gemini_provider=DeterministicMeetingMinutesProvider(),
                worker_http_client=wrk_c,
            )
            await disp_http.dispatch_due_jobs()
            assert len(captured_reqs) == 1
            req1 = captured_reqs[0]
            key1 = str(req1["output_object_key"])
            assert "/a1_" in key1
            assert req1["async_execution"] is True

            # Verify upload URL TTL is bounded <= 300 seconds even when lease_ttl=600
            up_url = str(req1["upload_url"])
            parsed_url = httpx.URL(up_url)
            verify_ranged_upload_signature(
                object_key=key1,
                content_type=DOCX_CONTENT_TYPE,
                max_bytes=int(parsed_url.params["max_bytes"]),
                actual_size_bytes=1024,
                expires=int(parsed_url.params["expires"]),
                signature=str(parsed_url.params["sig"]),
                signing_secret=settings.internal_hmac_secret,
            )
            assert int(parsed_url.params["expires"]) - int(time.time()) <= 302

            # Expire attempt 1 -> reconcile -> attempt 2 -> disjoint a2_ output key!
            await disp_http.reconcile_jobs(now=datetime.now(UTC) + timedelta(seconds=700))
            async with session_factory() as s:
                j_row = await s.get(Job, rnd_job_id)
                assert j_row is not None
                j_row.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
                await s.commit()
            await disp_http.dispatch_due_jobs()
            assert len(captured_reqs) == 2
            key2 = str(captured_reqs[1]["output_object_key"])
            assert "/a2_" in key2
            assert key1 != key2
    finally:
        await engine.dispose()


async def test_worker_pre_persist_crash_lease_recovery_and_stale_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Safeguard 2: Worker crash before outbox persist recovers via lease without stale writes."""
    if str(_WORKER_ROOT) not in sys.path:
        sys.path.insert(0, str(_WORKER_ROOT))
    worker_config_mod = importlib.import_module("worker_app.core.config")
    worker_main_mod = importlib.import_module("worker_app.main")
    WorkerSettings = worker_config_mod.WorkerSettings
    create_worker_app = worker_main_mod.create_worker_app

    db_outbox = tmp_path / "sg2_outbox.sqlite3"
    engine, session_factory, app, settings, storage, replay_guard = _build_m9_app(
        tmp_path,
        db_name="m9_safeguard2.sqlite",
        workflow_orchestrator_provider="python",
        worker_provider_mode="http",
        job_max_attempts=3,
        job_retry_base_delay_seconds=1,
        job_lease_ttl_seconds=2,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    w_settings = WorkerSettings(
        environment="local",
        internal_hmac_secret=INTERNAL_SECRET,
        backend_internal_base_url="http://internal-backend",
        worker_outbox_db_path=str(db_outbox),
        worker_shutdown_grace_seconds=0.05,
        worker_heartbeat_interval_seconds=2.0,
        worker_job_timeout_seconds=5.0,
    )

    entered = threading.Event()
    release = threading.Event()
    real_norm = worker_main_mod.normalize_file_bytes

    def _blocked_norm(**kwargs: object):
        entered.set()
        release.wait(timeout=2.0)
        return real_norm(**kwargs)

    try:
        # Phase 1: Enqueue document with uploaded source, dispatch attempt 1 to Worker 1
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://internal-backend"
        ) as backend_c:
            tok, ws_id = await _register_verified_user(
                backend_c, email="sg2@example.com", name="Safeguard Two"
            )
            h = {"Authorization": f"Bearer {tok}"}
            doc_id = (
                await backend_c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Doc Safeguard 2"},
                    headers=h,
                )
            ).json()["data"]["id"]
            intent = (
                await backend_c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources/upload-intents",
                    json={
                        "filename": "notes.txt",
                        "content_type": "text/plain",
                        "size_bytes": 46,
                    },
                    headers=h,
                )
            ).json()["data"]
            storage.put_object(
                object_key=intent["object_key"],
                content=b"Judul Rapat: Pemulihan\nKeputusan: Attempt 2 Ok",
                content_type="text/plain",
            )
            await backend_c.post(
                f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                json={
                    "source_type": "upload",
                    "object_key": intent["object_key"],
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                },
                headers=h,
            )
            proc = (await backend_c.post(f"/api/v1/documents/{doc_id}/process", headers=h)).json()[
                "data"
            ]
            norm_job_id = UUID(
                next(j["id"] for j in proc["jobs"] if j["job_type"] == "normalize")
            )

            # Worker 1 starts attempt 1 asynchronously, then crashes before outbox persist
            monkeypatch.setattr(worker_main_mod, "normalize_file_bytes", _blocked_norm)
            w_app1 = create_worker_app(w_settings)
            async with (
                w_app1.router.lifespan_context(w_app1),
                AsyncClient(
                    transport=ASGITransport(app=w_app1), base_url="http://worker"
                ) as w_c1,
            ):
                disp1 = PostgresDurableJobDispatcher(
                    session_factory=session_factory,
                    settings=settings,
                    storage=storage,
                    replay_guard=replay_guard,
                    gemini_provider=DeterministicMeetingMinutesProvider(),
                    loopback_client=backend_c,
                    worker_http_client=w_c1,
                )
                await disp1.dispatch_due_jobs()
                assert await asyncio.to_thread(entered.wait, 2.0) is True
                # Exit w_app1 lifespan mid-execution -> aborted BEFORE outbox persistence!
            release.set()

            async with session_factory() as s:
                j_mid = await s.get(Job, norm_job_id)
                assert j_mid is not None
                assert j_mid.status == "running"
                assert j_mid.attempt_count == 1
                stale_exec_id = j_mid.external_execution_id

            # Phase 2: Backend reconciler expires attempt 1 lease & redispatches to healthy Worker 2
            monkeypatch.setattr(worker_main_mod, "normalize_file_bytes", real_norm)
            await disp1.reconcile_jobs(now=datetime.now(UTC) + timedelta(seconds=10))
            async with session_factory() as s:
                j_requeued = await s.get(Job, norm_job_id)
                assert j_requeued is not None
                assert j_requeued.status == "queued"
                assert j_requeued.error_code == "JOB_LEASE_EXPIRED"
                j_requeued.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
                await s.commit()

            w_app2 = create_worker_app(w_settings)
            w_app2.state.callback_http_client = backend_c
            w_app2.state.upload_http_client = backend_c
            async with (
                w_app2.router.lifespan_context(w_app2),
                AsyncClient(
                    transport=ASGITransport(app=w_app2), base_url="http://worker"
                ) as w_c2,
            ):
                disp2 = PostgresDurableJobDispatcher(
                    session_factory=session_factory,
                    settings=settings,
                    storage=storage,
                    replay_guard=replay_guard,
                    gemini_provider=DeterministicMeetingMinutesProvider(),
                    loopback_client=backend_c,
                    worker_http_client=w_c2,
                )
                # Tick 1 dispatches attempt 2 normalize -> Worker completes & callbacks Backend
                await disp2.dispatch_due_jobs()
                await asyncio.wait_for(w_app2.state.all_executions_done.wait(), timeout=2.0)
                # Tick 2 dispatches paired ai_generation
                await disp2.dispatch_due_jobs()

            doc_done = (await backend_c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()[
                "data"
            ]
            assert doc_done["status"] == "review_required"

            # Phase 3: Late stale attempt 1 callback arriving now MUST be rejected cleanly!
            stale_cb = json.dumps(
                {
                    "job_id": str(norm_job_id),
                    "job_type": "normalize",
                    "event_type": "completed",
                    "attempt_number": 1,
                    "external_execution_id": stale_exec_id,
                    "outcome_id": f"out:norm:{norm_job_id}:a1:stale",
                    "normalized_sources": [],
                }
            ).encode("utf-8")
            cb_path = "/api/v1/internal/workers/callback"
            stale_res = await backend_c.post(
                cb_path,
                content=stale_cb,
                headers=_sign_internal_headers(
                    method="POST", canonical_path=cb_path, raw_body=stale_cb
                ),
            )
            assert stale_res.status_code == 409
    finally:
        await engine.dispose()


def _wrap_scalar_for_update_barrier(
    session: AsyncSession,
    barrier: asyncio.Barrier,
    *,
    entity_table: str,
) -> None:
    """Pause at barrier right before an independent AsyncSession acquires a FOR UPDATE lock."""
    orig_scalar = session.scalar
    fired = False

    async def _barrier_scalar(statement: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal fired
        if (
            not fired
            and getattr(statement, "_for_update_arg", None) is not None
            and any(
                getattr(frm, "name", None) == entity_table
                for frm in getattr(statement, "get_final_froms", lambda: ())()
            )
        ):
            fired = True
            await asyncio.wait_for(barrier.wait(), timeout=10.0)
        return await orig_scalar(statement, *args, **kwargs)

    session.scalar = _barrier_scalar  # type: ignore[method-assign]


async def test_pg16_dispatcher_vs_reconciler_race(
    tmp_path: Path,
    pg_m9_db_url: str,
) -> None:
    """PG16 barrier race: dispatch_job_by_id() vs reconcile_jobs_and_reservations()."""
    from app.services.internal_workflow import InternalWorkflowService

    engine, session_factory, app, settings, storage, replay_guard = _build_m9_app(
        tmp_path,
        db_name="unused.sqlite",
        database_url=pg_m9_db_url,
        workflow_orchestrator_provider="python",
        job_max_attempts=3,
        job_retry_base_delay_seconds=30,
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="pg16-disp-rec@example.com", name="PG16 Disp Rec"
            )
            h = {"Authorization": f"Bearer {tok}"}

            # Case A: Requeueable expired attempt (max_attempts=3)
            doc_a = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Disp vs Rec Requeue"},
                    headers=h,
                )
            ).json()["data"]["id"]
            await c.post(
                f"/api/v1/workspaces/{ws_id}/documents/{doc_a}/sources",
                json={"source_type": "text", "raw_text": "Keputusan: Uji disp vs rec requeue"},
                headers=h,
            )
            pa = (await c.post(f"/api/v1/documents/{doc_a}/process", headers=h)).json()["data"]
            ja_id = UUID(pa["jobs"][0]["id"])

            # Case B: Terminal expired attempt (max_attempts=1)
            doc_b = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Disp vs Rec Terminal"},
                    headers=h,
                )
            ).json()["data"]["id"]
            await c.post(
                f"/api/v1/workspaces/{ws_id}/documents/{doc_b}/sources",
                json={"source_type": "text", "raw_text": "Keputusan: Uji disp vs rec terminal"},
                headers=h,
            )
            pb = (await c.post(f"/api/v1/documents/{doc_b}/process", headers=h)).json()["data"]
            jb_id = UUID(pb["jobs"][0]["id"])

        async with session_factory() as s:
            now = datetime.now(UTC)
            row_a = await s.get(Job, ja_id)
            assert row_a is not None
            row_a.status = "running"
            row_a.attempt_count = 1
            row_a.max_attempts = 3
            row_a.external_execution_id = "pg-dr-exec-1"
            row_a.lease_expires_at = now - timedelta(seconds=20)
            s.add(
                JobAttempt(
                    job_id=ja_id,
                    attempt_number=1,
                    provider_execution_id="pg-dr-exec-1",
                    status="running",
                )
            )
            await s.commit()

        # Case A barrier race (requeueable): dispatch_job_by_id vs reconcile_jobs_and_reservations
        barrier_a = asyncio.Barrier(2)

        async def _dispatch_case_a() -> bool:
            async with session_factory() as sa:
                _wrap_scalar_for_update_barrier(sa, barrier_a, entity_table="documents")
                return await InternalWorkflowService(
                    session=sa,
                    settings=settings,
                    replay_guard=replay_guard,
                    session_factory=session_factory,
                ).dispatch_job_by_id(
                    job_id=ja_id,
                    storage=storage,
                    gemini_provider=DeterministicMeetingMinutesProvider(),
                    ignore_retry_delay=False,
                )

        async def _reconcile_case_a() -> int:
            async with session_factory() as sb:
                _wrap_scalar_for_update_barrier(sb, barrier_a, entity_table="documents")
                # Isolate Case A first by scoping via direct candidate order; limit=1 picks ja_id!
                res = await InternalWorkflowService(
                    session=sb,
                    settings=settings,
                    replay_guard=replay_guard,
                    session_factory=session_factory,
                ).reconcile_jobs_and_reservations(limit=1)
                return res.requeued_jobs

        claimed_a, requeued_a = await asyncio.gather(_dispatch_case_a(), _reconcile_case_a())
        assert claimed_a is False
        assert requeued_a == 1

        async with session_factory() as s:
            ja = await s.get(Job, ja_id)
            assert ja is not None
            assert ja.status == "queued"
            assert ja.attempt_count == 1
            assert ja.error_code == "JOB_LEASE_EXPIRED"
            attempts_a = (
                await s.scalars(select(JobAttempt).where(JobAttempt.job_id == ja_id))
            ).all()
            assert len(attempts_a) == 1
            res_a = await s.scalar(
                select(CreditReservation).where(CreditReservation.job_id == ja_id)
            )
            assert res_a is not None
            assert res_a.status == "reserved"

        # Case B barrier race (terminal max_attempts=1): ignore_retry_delay=True vs reconcile
        async with session_factory() as s:
            row_b = await s.get(Job, jb_id)
            assert row_b is not None
            row_b.status = "running"
            row_b.attempt_count = 1
            row_b.max_attempts = 1
            row_b.external_execution_id = "pg-dr-exec-2"
            row_b.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
            s.add(
                JobAttempt(
                    job_id=jb_id,
                    attempt_number=1,
                    provider_execution_id="pg-dr-exec-2",
                    status="running",
                )
            )
            await s.commit()

        barrier_b = asyncio.Barrier(2)
        term_settings = settings.model_copy(update={"job_max_attempts": 1})

        async def _dispatch_case_b() -> bool:
            async with session_factory() as sa:
                _wrap_scalar_for_update_barrier(sa, barrier_b, entity_table="documents")
                return await InternalWorkflowService(
                    session=sa,
                    settings=term_settings,
                    replay_guard=replay_guard,
                    session_factory=session_factory,
                ).dispatch_job_by_id(
                    job_id=jb_id,
                    storage=storage,
                    gemini_provider=DeterministicMeetingMinutesProvider(),
                    ignore_retry_delay=True,
                )

        async def _reconcile_case_b() -> int:
            async with session_factory() as sb:
                _wrap_scalar_for_update_barrier(sb, barrier_b, entity_table="documents")
                res = await InternalWorkflowService(
                    session=sb,
                    settings=term_settings,
                    replay_guard=replay_guard,
                    session_factory=session_factory,
                ).reconcile_jobs_and_reservations(limit=10)
                return res.failed_jobs

        claimed_b, failed_b = await asyncio.gather(_dispatch_case_b(), _reconcile_case_b())
        assert claimed_b is False
        assert failed_b == 1

        async with session_factory() as s:
            jb = await s.get(Job, jb_id)
            assert jb is not None
            assert jb.status == "failed"
            assert jb.attempt_count == 1
            attempts_b = (
                await s.scalars(select(JobAttempt).where(JobAttempt.job_id == jb_id))
            ).all()
            assert len(attempts_b) == 1
            res_b = await s.scalar(
                select(CreditReservation).where(CreditReservation.job_id == jb_id)
            )
            assert res_b is not None
            assert res_b.status == "released"
    finally:
        await engine.dispose()


async def test_pg16_terminal_failure_vs_credit_reconciliation_race(
    tmp_path: Path,
    pg_m9_db_url: str,
) -> None:
    """PG16 barrier race: terminal job failure release vs reconcile_stale_reservations()."""
    from app.models.credit import CreditTransaction, CreditWallet
    from app.services.credit import CreditService
    from app.services.internal_workflow import DbJobLivenessChecker, InternalWorkflowService

    engine, session_factory, app, settings, _, _ = _build_m9_app(
        tmp_path,
        db_name="unused.sqlite",
        database_url=pg_m9_db_url,
        workflow_orchestrator_provider="none",
        job_max_attempts=3,
    )
    cb_path = "/api/v1/internal/workflows/callback"

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="pg16-term-cred@example.com", name="PG16 Term Cred"
            )
            h = {"Authorization": f"Bearer {tok}"}
            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Terminal Failure vs Credit Rec"},
                    headers=h,
                )
            ).json()["data"]["id"]
            await c.post(
                f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                json={"source_type": "text", "raw_text": "Keputusan: Uji credit release race"},
                headers=h,
            )
            proc = (await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)).json()["data"]
            job_id = UUID(proc["jobs"][0]["id"])

        async with session_factory() as s:
            now = datetime.now(UTC)
            job = await s.get(Job, job_id)
            assert job is not None
            job.status = "running"
            job.attempt_count = 1
            job.external_execution_id = "pg-tc-exec-1"
            job.lease_expires_at = now + timedelta(seconds=60)
            s.add(
                JobAttempt(
                    job_id=job_id,
                    attempt_number=1,
                    provider_execution_id="pg-tc-exec-1",
                    status="running",
                )
            )
            res = await s.scalar(
                select(CreditReservation).where(CreditReservation.job_id == job_id)
            )
            assert res is not None
            res.expires_at = now - timedelta(seconds=30)
            await s.commit()

        fail_body = json.dumps(
            {
                "job_id": str(job_id),
                "workflow_key": "meeting_minutes_v1",
                "workflow_version": "v1",
                "document_type": "meeting_minutes",
                "event_type": "failed",
                "attempt_number": 1,
                "external_execution_id": "pg-tc-exec-1",
                "outcome_id": f"out:workflow:{job_id}:a1:pg-tc-exec-1:perm_fail",
                "error_code": "UNSUPPORTED_DOCUMENT_TYPE",
                "safe_error_message": "Kegagalan permanen simulasi.",
            }
        ).encode("utf-8")
        fail_hdrs = _sign_internal_headers(
            method="POST", canonical_path=cb_path, raw_body=fail_body
        )

        # Synchronize right before CreditWallet FOR UPDATE in BOTH independent sessions.
        wallet_barrier = asyncio.Barrier(2)

        async def _run_terminal_failure() -> str:
            async with session_factory() as sa:
                _wrap_scalar_for_update_barrier(sa, wallet_barrier, entity_table="credit_wallets")
                ack = await InternalWorkflowService(
                    session=sa,
                    settings=settings,
                    replay_guard=InMemoryReplayGuard(),
                    session_factory=session_factory,
                ).handle_workflow_callback(
                    raw_body=fail_body,
                    canonical_path=cb_path,
                    timestamp_header=fail_hdrs["X-Internal-Timestamp"],
                    event_id_header=fail_hdrs["X-Internal-Event-Id"],
                    signature_header=fail_hdrs["X-Internal-Signature"],
                )
                return ack.job_status

        async def _run_credit_reconcile() -> list[UUID]:
            async with session_factory() as sb:
                _wrap_scalar_for_update_barrier(sb, wallet_barrier, entity_table="credit_wallets")
                return await CreditService(
                    session=sb, settings=settings
                ).reconcile_stale_reservations(
                    workspace_id=UUID(ws_id),
                    now=datetime.now(UTC),
                    job_liveness_checker=DbJobLivenessChecker(),
                )

        job_stat, rec_ids = await asyncio.gather(_run_terminal_failure(), _run_credit_reconcile())
        assert job_stat == "failed"
        assert rec_ids == []

        async with session_factory() as s:
            wallet = await s.scalar(
                select(CreditWallet).where(CreditWallet.workspace_id == UUID(ws_id))
            )
            assert wallet is not None
            assert wallet.available_balance == 10
            assert wallet.reserved_balance == 0
            final_res = await s.scalar(
                select(CreditReservation).where(CreditReservation.job_id == job_id)
            )
            assert final_res is not None
            assert final_res.status == "released"
            rel_txs = (
                await s.scalars(
                    select(CreditTransaction).where(
                        CreditTransaction.workspace_id == UUID(ws_id),
                        CreditTransaction.transaction_type == "release",
                    )
                )
            ).all()
            assert len(rel_txs) == 1
            assert rel_txs[0].amount == 0
            assert await CreditService(session=s, settings=settings).verify_wallet_reconciliation(
                workspace_id=UUID(ws_id)
            ) is True
    finally:
        await engine.dispose()


async def test_pg16_normalize_failure_vs_paired_ai_dispatch_race(
    tmp_path: Path,
    pg_m9_db_url: str,
) -> None:
    """PG16 barrier race: normalize terminal failure vs dispatch_job_by_id(paired AI job)."""
    from app.models.credit import CreditWallet
    from app.services.internal_workflow import InternalWorkflowService

    engine, session_factory, app, settings, storage, _ = _build_m9_app(
        tmp_path,
        db_name="unused.sqlite",
        database_url=pg_m9_db_url,
        workflow_orchestrator_provider="python",
        job_max_attempts=3,
    )
    wrk_cb_path = "/api/v1/internal/workers/callback"

    class _SpyGemini(DeterministicMeetingMinutesProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def generate_meeting_minutes(  # type: ignore[override]
            self, bundle: SourceBundleResponse
        ) -> GeminiGenerationOutput:
            self.calls += 1
            return await super().generate_meeting_minutes(bundle)

    spy_gemini = _SpyGemini()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            tok, ws_id = await _register_verified_user(
                c, email="pg16-norm-ai@example.com", name="PG16 Norm AI"
            )
            h = {"Authorization": f"Bearer {tok}"}
            doc_id = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Norm Fail vs Paired AI"},
                    headers=h,
                )
            ).json()["data"]["id"]
            intent = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources/upload-intents",
                    json={
                        "filename": "notes.txt",
                        "content_type": "text/plain",
                        "size_bytes": 24,
                    },
                    headers=h,
                )
            ).json()["data"]
            storage.put_object(
                object_key=intent["object_key"],
                content=b"Catatan upload uji norm",
                content_type="text/plain",
            )
            await c.post(
                f"/api/v1/workspaces/{ws_id}/documents/{doc_id}/sources",
                json={
                    "source_type": "upload",
                    "object_key": intent["object_key"],
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                },
                headers=h,
            )
            proc = (await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)).json()["data"]
            jobs_by_type = {j["job_type"]: UUID(j["id"]) for j in proc["jobs"]}
            norm_job_id = jobs_by_type["normalize"]
            ai_job_id = jobs_by_type["ai_generation"]

        async with session_factory() as s:
            now = datetime.now(UTC)
            nj = await s.get(Job, norm_job_id)
            assert nj is not None
            nj.status = "running"
            nj.attempt_count = 1
            nj.external_execution_id = "pg-nf-exec-1"
            nj.lease_expires_at = now + timedelta(seconds=60)
            s.add(
                JobAttempt(
                    job_id=norm_job_id,
                    attempt_number=1,
                    provider_execution_id="pg-nf-exec-1",
                    status="running",
                )
            )
            await s.commit()

        norm_fail_body = json.dumps(
            {
                "job_id": str(norm_job_id),
                "job_type": "normalize",
                "event_type": "failed",
                "attempt_number": 1,
                "external_execution_id": "pg-nf-exec-1",
                "outcome_id": f"out:worker:{norm_job_id}:a1:pg-nf-exec-1:perm_fail",
                "error_code": "UPLOAD_REJECTED",
                "safe_error_message": "Berkas rusak secara permanen.",
            }
        ).encode("utf-8")
        wrk_hdrs = _sign_internal_headers(
            method="POST", canonical_path=wrk_cb_path, raw_body=norm_fail_body
        )

        # Synchronize right before locking Document FOR UPDATE across independent sessions.
        doc_barrier = asyncio.Barrier(2)

        async def _run_norm_terminal_fail() -> str:
            async with session_factory() as sa:
                _wrap_scalar_for_update_barrier(sa, doc_barrier, entity_table="documents")
                ack = await InternalWorkflowService(
                    session=sa,
                    settings=settings,
                    replay_guard=InMemoryReplayGuard(),
                    session_factory=session_factory,
                ).handle_worker_callback(
                    raw_body=norm_fail_body,
                    canonical_path=wrk_cb_path,
                    timestamp_header=wrk_hdrs["X-Internal-Timestamp"],
                    event_id_header=wrk_hdrs["X-Internal-Event-Id"],
                    signature_header=wrk_hdrs["X-Internal-Signature"],
                    storage=storage,
                )
                return ack.job_status

        async def _run_paired_ai_dispatch() -> bool:
            async with session_factory() as sb:
                _wrap_scalar_for_update_barrier(sb, doc_barrier, entity_table="documents")
                return await InternalWorkflowService(
                    session=sb,
                    settings=settings,
                    replay_guard=InMemoryReplayGuard(),
                    session_factory=session_factory,
                ).dispatch_job_by_id(
                    job_id=ai_job_id,
                    storage=storage,
                    gemini_provider=spy_gemini,
                    ignore_retry_delay=True,
                )

        norm_stat, ai_claimed = await asyncio.gather(
            _run_norm_terminal_fail(), _run_paired_ai_dispatch()
        )
        assert norm_stat == "failed"
        assert ai_claimed is False
        assert spy_gemini.calls == 0

        async with session_factory() as s:
            nj_final = await s.get(Job, norm_job_id)
            aj_final = await s.get(Job, ai_job_id)
            doc_final = await s.get(Document, UUID(doc_id))
            wallet = await s.scalar(
                select(CreditWallet).where(CreditWallet.workspace_id == UUID(ws_id))
            )
            res_final = await s.scalar(
                select(CreditReservation).where(CreditReservation.job_id == ai_job_id)
            )
            ai_attempts = (
                await s.scalars(select(JobAttempt).where(JobAttempt.job_id == ai_job_id))
            ).all()
            assert nj_final is not None and nj_final.status == "failed"
            assert aj_final is not None and aj_final.status == "cancelled"
            assert aj_final.attempt_count == 0
            assert ai_attempts == []
            assert doc_final is not None and doc_final.status == "failed"
            assert wallet is not None
            assert wallet.available_balance == 10
            assert wallet.reserved_balance == 0
            assert res_final is not None and res_final.status == "released"
    finally:
        await engine.dispose()


