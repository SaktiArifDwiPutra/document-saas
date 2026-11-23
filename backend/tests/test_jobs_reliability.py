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
from typing import Literal
from uuid import UUID, uuid4

import docx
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

            # Attempt 1 triggers during process -> transient timeout -> queued for attempt 2
            p_res = await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)
            assert p_res.status_code == 202
            p_data = p_res.json()["data"]
            assert p_data["document"]["status"] == "processing"
            ai_job = p_data["jobs"][0]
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
            disp_path = "/api/v1/internal/jobs/dispatch"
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

            # Delete object before processing -> permanent UPLOAD_REJECTED on normalize
            storage.delete_object(object_key=intent["object_key"])
            proc_res = await c.post(f"/api/v1/documents/{doc_id}/process", headers=h)
            assert proc_res.status_code == 202
            p_data = proc_res.json()["data"]
            assert p_data["document"]["status"] == "failed"
            by_type = {j["job_type"]: j for j in p_data["jobs"]}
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
            assert retry_res.json()["data"]["document"]["status"] == "review_required"
            assert retry_res.json()["data"]["source_bundle_id"] != p_data["source_bundle_id"]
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

            async with session_factory() as s:
                j = await s.get(Job, UUID(ai_job_id))
                assert j is not None
                j.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
                await s.commit()

            disp_path = "/api/v1/internal/jobs/dispatch"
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
            assert p2["document"]["status"] == "review_required"
            ver = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"][
                "current_version"
            ]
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
            assert g1["job"]["attempt_count"] == 1
            rnd_job_id = g1["job"]["id"]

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
