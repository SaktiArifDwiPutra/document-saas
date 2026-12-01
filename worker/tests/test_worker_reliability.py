"""M9 reliability tests for Python Worker lease cancellation, heartbeats, and callback retries."""

import asyncio
import base64
import json
import sqlite3
import threading
import time
from pathlib import Path
from uuid import uuid4

import docx
import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from worker_app.core.config import WorkerSettings
from worker_app.core.internal_auth import sign_internal_request
from worker_app.main import (
    LeaseCancellationContext,
    WorkerRenderDocxRequest,
    create_worker_app,
)


def _signed_headers(
    *, secret: str, path: str, raw_body: bytes, event_id: str | None = None
) -> dict[str, str]:
    ts = int(time.time())
    nonce = event_id or f"wrk-rel-{uuid4()}"
    sig = sign_internal_request(
        secret=secret,
        timestamp=ts,
        event_id=nonce,
        method="POST",
        canonical_path=path,
        raw_body=raw_body,
    )
    return {
        "Content-Type": "application/json",
        "X-Internal-Timestamp": str(ts),
        "X-Internal-Event-Id": nonce,
        "X-Internal-Signature": sig,
    }


def _simple_docx_b64() -> str:
    import io

    doc = docx.Document()
    doc.add_paragraph("Judul: {{meeting_title}}")
    buf = io.BytesIO()
    doc.save(buf)
    return base64.b64encode(buf.getvalue()).decode("ascii")


async def test_worker_heartbeat_lease_loss_aborts_thread_and_discards_upload_and_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When heartbeat returns 409 INVALID_JOB_STATE, worker must abort and never PUT/POST."""
    import worker_app.main as worker_main

    secret = "worker-lease-loss-hmac-secret-minimum-32chars"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_heartbeat_interval_seconds=0.05,
        worker_job_timeout_seconds=5.0,
    )
    app = create_worker_app(settings)

    job_id = uuid4()
    ws_id = uuid4()
    doc_id = uuid4()
    output_key = f"workspaces/{ws_id}/documents/{doc_id}/artifacts/{job_id}/out.docx"

    entered = threading.Event()
    release = threading.Event()
    real_render = worker_main.render_meeting_minutes_docx

    def _slow_render(**kwargs: object):
        entered.set()
        release.wait(timeout=2.0)
        return real_render(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker_main, "render_meeting_minutes_docx", _slow_render)

    heartbeat_calls: list[dict[str, object]] = []
    upload_calls: list[str] = []
    callback_calls: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/v1/internal/jobs/{job_id}/heartbeat":
            heartbeat_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(409, json={"error": {"code": "INVALID_JOB_STATE"}})
        if request.method == "PUT":
            upload_calls.append(str(request.url))
            return httpx.Response(200)
        if request.url.path == settings.worker_callback_path:
            callback_calls.append(request.content.decode("utf-8"))
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    app.state.callback_http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    req_payload = WorkerRenderDocxRequest(
        job_id=job_id,
        template_base64=_simple_docx_b64(),
        mapping={"meeting_title": "meeting_title"},
        structured_content={"meeting_title": "Rapat Mingguan"},
        document_metadata={},
        output_object_key=output_key,
        upload_url="http://backend-internal/api/v1/storage/presigned-upload?sig=ok",
        deliver_callback=True,
        callback_url="http://backend-internal/api/v1/internal/workers/callback",
        attempt_number=2,
        external_execution_id="exec-attempt-2",
        enable_heartbeat=True,
    )
    raw_body = req_payload.model_dump_json().encode("utf-8")
    headers = _signed_headers(secret=secret, path="/api/v1/internal/render-docx", raw_body=raw_body)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker") as ac:
        res = await ac.post("/api/v1/internal/render-docx", content=raw_body, headers=headers)
        release.set()

    await app.state.callback_http_client.aclose()

    assert entered.is_set() is True
    assert res.status_code == 409
    assert len(heartbeat_calls) == 1
    assert heartbeat_calls[0] == {
        "attempt_number": 2,
        "external_execution_id": "exec-attempt-2",
    }
    assert upload_calls == []
    assert callback_calls == []


async def test_worker_callback_retries_transient_with_fresh_nonce_and_outcome_id() -> None:
    """Callback retries on 503 must send fresh X-Internal-Event-Id and identical outcome_id."""
    secret = "worker-cb-retry-hmac-secret-minimum-32-chars"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_callback_max_attempts=3,
        worker_callback_retry_base_seconds=0.01,
    )
    app = create_worker_app(settings)

    seen_nonces: list[str] = []
    seen_outcomes: list[str | None] = []
    seen_bodies: list[bytes] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == settings.worker_callback_path:
            seen_nonces.append(request.headers["X-Internal-Event-Id"])
            body_json = json.loads(request.content.decode("utf-8"))
            seen_outcomes.append(body_json.get("outcome_id"))
            seen_bodies.append(request.content)
            if len(seen_nonces) < 3:
                return httpx.Response(503, json={"detail": "backend temporarily unavailable"})
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    app.state.callback_http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    job_id = uuid4()
    src_id = uuid4()
    req_body = json.dumps(
        {
            "job_id": str(job_id),
            "sources": [
                {
                    "source_id": str(src_id),
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(b"Catatan rapat").decode("ascii"),
                }
            ],
            "deliver_callback": True,
            "attempt_number": 1,
            "external_execution_id": "norm-exec-1",
            "enable_heartbeat": False,
        }
    ).encode("utf-8")
    headers = _signed_headers(secret=secret, path="/api/v1/internal/normalize", raw_body=req_body)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker") as ac:
        res = await ac.post("/api/v1/internal/normalize", content=req_body, headers=headers)

    await app.state.callback_http_client.aclose()

    assert res.status_code == 200
    assert res.json()["callback_delivered"] is True
    assert len(seen_nonces) == 3
    assert len(set(seen_nonces)) == 3  # Fresh request_nonce on every HTTP transmission
    assert len(set(seen_outcomes)) == 1
    assert seen_outcomes[0] == f"out:worker:{job_id}:a1:norm-exec-1:completed"
    assert seen_bodies[0] == seen_bodies[1] == seen_bodies[2]


async def test_worker_callback_fast_fails_on_non_429_4xx() -> None:
    """Backend 409 callback rejection must fail immediately without retry loop."""
    secret = "worker-cb-fastfail-hmac-secret-min-32-chars"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_callback_max_attempts=3,
        worker_callback_retry_base_seconds=0.01,
    )
    app = create_worker_app(settings)

    cb_attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal cb_attempts
        if request.url.path == settings.worker_callback_path:
            cb_attempts += 1
            return httpx.Response(409, json={"error": {"code": "INVALID_JOB_STATE"}})
        return httpx.Response(404)

    app.state.callback_http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    req_body = json.dumps(
        {
            "job_id": str(uuid4()),
            "sources": [
                {
                    "source_id": str(uuid4()),
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(b"Catatan rapat").decode("ascii"),
                }
            ],
            "deliver_callback": True,
            "enable_heartbeat": False,
        }
    ).encode("utf-8")
    headers = _signed_headers(secret=secret, path="/api/v1/internal/normalize", raw_body=req_body)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker") as ac:
        res = await ac.post("/api/v1/internal/normalize", content=req_body, headers=headers)

    await app.state.callback_http_client.aclose()

    assert res.status_code == 502
    assert cb_attempts == 1


async def test_worker_lifespan_graceful_shutdown_aborts_remaining_active_contexts() -> None:
    """Lifespan exit sets shutting_down, stops heartbeats, waits grace, aborts remaining work."""
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret="worker-shutdown-grace-secret-min-32-chars",
        worker_shutdown_grace_seconds=0.05,
    )
    app = create_worker_app(settings)
    ctx = LeaseCancellationContext(
        job_id=uuid4(),
        attempt_number=1,
        external_execution_id="exec-grace-1",
        execution_key="normalize:grace:1",
    )

    async with app.router.lifespan_context(app):
        assert app.state.shutting_down is False
        app.state.active_executions[ctx.execution_key] = ctx
        assert ctx.is_aborted() is False

    assert app.state.shutting_down is True
    assert ctx.stop_heartbeat_event.is_set() is True
    assert ctx.is_aborted() is True
    assert ctx.abort_reason == "shutdown"


async def test_worker_heartbeat_renews_multiple_ticks_before_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active long-running job emits multiple heartbeats while 200 continues execution."""
    import worker_app.main as worker_main

    secret = "worker-hb-renew-hmac-secret-minimum-32-chars"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_heartbeat_interval_seconds=0.05,
        worker_job_timeout_seconds=5.0,
    )
    app = create_worker_app(settings)
    job_id = uuid4()

    real_normalize = worker_main.normalize_file_bytes
    hb_count = 0

    def _delayed_normalize(**kwargs: object):
        time.sleep(0.14)
        return real_normalize(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker_main, "normalize_file_bytes", _delayed_normalize)

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal hb_count
        if request.url.path == f"/api/v1/internal/jobs/{job_id}/heartbeat":
            hb_count += 1
            return httpx.Response(200, json={"success": True})
        if request.url.path == settings.worker_callback_path:
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    app.state.callback_http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    req_body = json.dumps(
        {
            "job_id": str(job_id),
            "sources": [
                {
                    "source_id": str(uuid4()),
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(b"Catatan rapat").decode("ascii"),
                }
            ],
            "deliver_callback": True,
            "attempt_number": 1,
            "external_execution_id": "exec-renew-1",
            "enable_heartbeat": True,
        }
    ).encode("utf-8")
    headers = _signed_headers(secret=secret, path="/api/v1/internal/normalize", raw_body=req_body)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker") as ac:
        res = await ac.post("/api/v1/internal/normalize", content=req_body, headers=headers)

    await app.state.callback_http_client.aclose()
    await asyncio.sleep(0)

    assert res.status_code == 200
    assert res.json()["callback_delivered"] is True
    assert hb_count >= 2


async def test_worker_atomic_capacity_reservation_and_thread_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Atomic pre-202 permit acquisition rejects excess load (503) and bounds CPU threads."""
    import worker_app.main as worker_main

    secret = "worker-capacity-hmac-secret-min-32-chars"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_max_concurrent_jobs=1,
        worker_job_queue_wait_seconds=0.05,
        worker_heartbeat_interval_seconds=2.0,
        worker_job_timeout_seconds=5.0,
    )
    app = create_worker_app(settings)

    entered = threading.Event()
    release = threading.Event()
    real_render = worker_main.render_meeting_minutes_docx

    def _blocking_render(**kwargs: object):
        entered.set()
        release.wait(timeout=2.0)
        return real_render(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker_main, "render_meeting_minutes_docx", _blocking_render)

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(200)
        if request.url.path == settings.worker_callback_path:
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"success": True})

    app.state.callback_http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    app.state.upload_http_client = app.state.callback_http_client

    def _build_render_body(exec_id: str) -> bytes:
        jid = uuid4()
        key = f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{jid}/a1_{exec_id}.docx"
        return json.dumps(
            {
                "job_id": str(jid),
                "attempt_number": 1,
                "external_execution_id": exec_id,
                "template_base64": _simple_docx_b64(),
                "mapping": {"meeting_title": "meeting_title"},
                "structured_content": {"meeting_title": "Uji Kapasitas"},
                "document_metadata": {},
                "output_object_key": key,
                "upload_url": f"http://backend-internal/api/v1/storage/presigned-upload?object_key={key}",
                "deliver_callback": True,
                "async_execution": True,
            }
        ).encode("utf-8")

    try:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://worker") as ac,
        ):
            b1 = _build_render_body("cap-1")
            b2 = _build_render_body("cap-2")
            res1 = await ac.post(
                "/api/v1/internal/render-docx",
                content=b1,
                headers=_signed_headers(
                    secret=secret, path="/api/v1/internal/render-docx", raw_body=b1
                ),
            )
            assert res1.status_code == 202
            assert res1.json()["status"] == "accepted"

            assert await asyncio.to_thread(entered.wait, 2.0) is True
            # Concurrent 2nd request while 1 slot occupied -> immediate 503 capacity rejection
            res2 = await ac.post(
                "/api/v1/internal/render-docx",
                content=b2,
                headers=_signed_headers(
                    secret=secret, path="/api/v1/internal/render-docx", raw_body=b2
                ),
            )
            assert res2.status_code == 503

            release.set()
            await asyncio.wait_for(app.state.all_executions_done.wait(), timeout=2.0)

            # Slot cleanly freed once background CPU work finishes
            b3 = _build_render_body("cap-3")
            res3 = await ac.post(
                "/api/v1/internal/render-docx",
                content=b3,
                headers=_signed_headers(
                    secret=secret, path="/api/v1/internal/render-docx", raw_body=b3
                ),
            )
            assert res3.status_code == 202
            await asyncio.wait_for(app.state.all_executions_done.wait(), timeout=2.0)
    finally:
        await app.state.callback_http_client.aclose()


async def test_worker_sqlite_outbox_survives_restart_with_same_outcome_and_fresh_nonce(
    tmp_path: Path,
) -> None:
    """Post-persist SQLite outbox delivers pending outcome after restart with fresh nonce."""
    db_file = tmp_path / "worker_restart_outbox.sqlite3"
    secret = "worker-outbox-restart-hmac-min-32-chars"
    settings = WorkerSettings(
        environment="local",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_outbox_db_path=str(db_file),
        worker_outbox_poll_interval_seconds=0.05,
        worker_callback_max_attempts=1,
        worker_callback_retry_base_seconds=0.01,
        worker_heartbeat_interval_seconds=2.0,
    )

    seen_attempts: list[tuple[str, str, str]] = []
    job_id = uuid4()

    # Instance 1: callback target returns 503 -> persisted pending in SQLite WAL
    async def _down_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == settings.worker_callback_path:
            payload = json.loads(request.content.decode("utf-8"))
            seen_attempts.append(
                (
                    request.headers["X-Internal-Event-Id"],
                    str(payload["outcome_id"]),
                    "503",
                )
            )
            return httpx.Response(503)
        return httpx.Response(200)

    app1 = create_worker_app(settings)
    app1.state.callback_http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_down_handler)
    )
    req_body = json.dumps(
        {
            "job_id": str(job_id),
            "attempt_number": 1,
            "external_execution_id": "exec-outbox-restart",
            "sources": [
                {
                    "source_id": str(uuid4()),
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(b"Hasil normalisasi").decode("ascii"),
                }
            ],
            "deliver_callback": True,
            "async_execution": True,
        }
    ).encode("utf-8")
    replay_headers = _signed_headers(
        secret=secret,
        path="/api/v1/internal/normalize",
        raw_body=req_body,
        event_id=f"c1-worker-nonce-{uuid4()}",
    )

    try:
        async with (
            app1.router.lifespan_context(app1),
            AsyncClient(transport=ASGITransport(app=app1), base_url="http://worker") as ac1,
        ):
            r1 = await ac1.post(
                "/api/v1/internal/normalize", content=req_body, headers=replay_headers
            )
            assert r1.status_code == 202
            await asyncio.wait_for(app1.state.all_executions_done.wait(), timeout=2.0)

        with sqlite3.connect(db_file) as conn:
            row = conn.execute(
                "SELECT status, outcome_id, delivery_attempts FROM worker_callback_outbox"
            ).fetchone()
            assert row is not None
            assert row[0] == "pending"
            persisted_outcome = row[1]
            assert row[2] >= 1
    finally:
        await app1.state.callback_http_client.aclose()

    # Instance 2: fresh app pointed at same SQLite file recovers and delivers pending row
    delivered_event = asyncio.Event()

    async def _up_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == settings.worker_callback_path:
            payload = json.loads(request.content.decode("utf-8"))
            seen_attempts.append(
                (
                    request.headers["X-Internal-Event-Id"],
                    str(payload["outcome_id"]),
                    "200",
                )
            )
            delivered_event.set()
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200)

    app2 = create_worker_app(settings)
    app2.state.callback_http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_up_handler)
    )
    try:
        async with app2.router.lifespan_context(app2):
            await asyncio.wait_for(delivered_event.wait(), timeout=2.0)
            # C1 Worker SQLite replay guard rejects replayed request nonce across restart!
            async with AsyncClient(
                transport=ASGITransport(app=app2), base_url="http://worker"
            ) as ac2:
                replay_res = await ac2.post(
                    "/api/v1/internal/normalize", content=req_body, headers=replay_headers
                )
                assert replay_res.status_code == 401

        with sqlite3.connect(db_file) as conn:
            row2 = conn.execute(
                "SELECT status, outcome_id FROM worker_callback_outbox"
            ).fetchone()
            assert row2 is not None
            assert row2[0] == "delivered"
            assert row2[1] == persisted_outcome

        nonces_503 = [e[0] for e in seen_attempts if e[2] == "503"]
        nonces_200 = [e[0] for e in seen_attempts if e[2] == "200"]
        assert nonces_503 and nonces_200
        assert nonces_503[0] != nonces_200[0]
        assert {e[1] for e in seen_attempts} == {persisted_outcome}
    finally:
        await app2.state.callback_http_client.aclose()


@pytest.mark.parametrize("terminal_status", [400, 401, 403, 404, 409, 422])
async def test_worker_callback_terminal_http_status_skips_retries(
    tmp_path: Path,
    terminal_status: int,
) -> None:
    """Explicit terminal 4xx HTTP callback status marks terminal_rejected with zero retries."""
    db_file = tmp_path / f"worker_term_{terminal_status}.sqlite3"
    secret = "worker-terminal-http-secret-min-32-chars"
    settings = WorkerSettings(
        environment="local",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_outbox_db_path=str(db_file),
        worker_outbox_poll_interval_seconds=0.05,
        worker_outbox_max_delivery_attempts=5,
        worker_callback_max_attempts=3,
        worker_callback_retry_base_seconds=0.01,
    )
    calls = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == settings.worker_callback_path:
            calls += 1
            return httpx.Response(terminal_status)
        return httpx.Response(200)

    app = create_worker_app(settings)
    app.state.callback_http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    req_body = json.dumps(
        {
            "job_id": str(uuid4()),
            "attempt_number": 1,
            "external_execution_id": f"exec-term-{terminal_status}",
            "sources": [
                {
                    "source_id": str(uuid4()),
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(b"Uji terminal").decode("ascii"),
                }
            ],
            "deliver_callback": True,
            "async_execution": True,
        }
    ).encode("utf-8")

    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://worker"
            ) as ac:
                res = await ac.post(
                    "/api/v1/internal/normalize",
                    content=req_body,
                    headers=_signed_headers(
                        secret=secret, path="/api/v1/internal/normalize", raw_body=req_body
                    ),
                )
                assert res.status_code == 202
                await asyncio.wait_for(app.state.all_executions_done.wait(), timeout=2.0)
            await asyncio.sleep(0.08)

        assert calls == 1
        with sqlite3.connect(db_file) as conn:
            row = conn.execute(
                "SELECT status, last_status_code, delivery_attempts FROM worker_callback_outbox"
            ).fetchone()
            assert row is not None
            assert row[0] == "terminal_rejected"
            assert row[1] == terminal_status
            assert row[2] == 1
    finally:
        await app.state.callback_http_client.aclose()


async def test_worker_callback_retryable_status_exhausts_after_max_delivery_attempts(
    tmp_path: Path,
) -> None:
    """Retryable 429/503 statuses rotate fresh nonces per attempt up to terminal_expired."""
    db_file = tmp_path / "worker_retry_exhaust.sqlite3"
    secret = "worker-retry-exhaust-secret-min-32-chars"
    settings = WorkerSettings(
        environment="local",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_outbox_db_path=str(db_file),
        worker_outbox_poll_interval_seconds=0.02,
        worker_outbox_retry_base_seconds=0.01,
        worker_outbox_retry_max_seconds=0.05,
        worker_outbox_max_delivery_attempts=3,
        worker_callback_max_attempts=1,
        worker_callback_retry_base_seconds=0.01,
    )
    seen_nonces: list[str] = []
    exhausted_event = asyncio.Event()

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == settings.worker_callback_path:
            seen_nonces.append(request.headers["X-Internal-Event-Id"])
            if len(seen_nonces) >= 3:
                exhausted_event.set()
            return httpx.Response(429)
        return httpx.Response(200)

    app = create_worker_app(settings)
    app.state.callback_http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    req_body = json.dumps(
        {
            "job_id": str(uuid4()),
            "attempt_number": 1,
            "external_execution_id": "exec-exhaust-1",
            "sources": [
                {
                    "source_id": str(uuid4()),
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(b"Uji retryable").decode("ascii"),
                }
            ],
            "deliver_callback": True,
            "async_execution": True,
        }
    ).encode("utf-8")

    try:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://worker"
            ) as ac:
                res = await ac.post(
                    "/api/v1/internal/normalize",
                    content=req_body,
                    headers=_signed_headers(
                        secret=secret, path="/api/v1/internal/normalize", raw_body=req_body
                    ),
                )
                assert res.status_code == 202
                await asyncio.wait_for(app.state.all_executions_done.wait(), timeout=2.0)

            await asyncio.wait_for(exhausted_event.wait(), timeout=2.0)
            await asyncio.sleep(0.05)

        assert len(seen_nonces) == 3
        assert len(set(seen_nonces)) == 3
        with sqlite3.connect(db_file) as conn:
            row = conn.execute(
                "SELECT status, delivery_attempts FROM worker_callback_outbox"
            ).fetchone()
            assert row is not None
            assert row[0] == "terminal_expired"
            assert row[1] == 3
    finally:
        await app.state.callback_http_client.aclose()


async def test_worker_shutdown_and_pre_persist_interruption_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown grace cancels pre-persist tasks cleanly without phantom callbacks or tasks."""
    import worker_app.main as worker_main

    db_file = tmp_path / "worker_pre_persist_crash.sqlite3"
    secret = "worker-pre-persist-hmac-secret-min-32chars"
    settings = WorkerSettings(
        environment="local",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://backend-internal",
        worker_outbox_db_path=str(db_file),
        worker_shutdown_grace_seconds=0.05,
        worker_heartbeat_interval_seconds=2.0,
        worker_job_timeout_seconds=5.0,
    )
    app = create_worker_app(settings)

    entered = threading.Event()
    release = threading.Event()
    real_norm = worker_main.normalize_file_bytes
    callback_calls = 0

    def _slow_norm(**kwargs: object):
        entered.set()
        release.wait(timeout=2.0)
        return real_norm(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker_main, "normalize_file_bytes", _slow_norm)

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal callback_calls
        if request.url.path == settings.worker_callback_path:
            callback_calls += 1
        return httpx.Response(200, json={"success": True})

    app.state.callback_http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    req_body = json.dumps(
        {
            "job_id": str(uuid4()),
            "attempt_number": 1,
            "external_execution_id": "exec-pre-persist",
            "sources": [
                {
                    "source_id": str(uuid4()),
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                    "content_base64": base64.b64encode(b"Interruption before persist").decode(
                        "ascii"
                    ),
                }
            ],
            "deliver_callback": True,
            "async_execution": True,
        }
    ).encode("utf-8")

    try:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://worker") as ac,
        ):
            r = await ac.post(
                "/api/v1/internal/normalize",
                content=req_body,
                headers=_signed_headers(
                    secret=secret, path="/api/v1/internal/normalize", raw_body=req_body
                ),
            )
            assert r.status_code == 202
            assert await asyncio.to_thread(entered.wait, 2.0) is True
            # Exiting lifespan before normalize finishes -> shuts down & aborts pre-persist!

        assert app.state.shutting_down is True
        assert app.state.background_execution_tasks == set()
        assert callback_calls == 0

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://worker"
        ) as ac_post:
            r_shut = await ac_post.post(
                "/api/v1/internal/normalize",
                content=req_body,
                headers=_signed_headers(
                    secret=secret, path="/api/v1/internal/normalize", raw_body=req_body
                ),
            )
            assert r_shut.status_code == 503

        with sqlite3.connect(db_file) as conn:
            count_rows = conn.execute("SELECT COUNT(*) FROM worker_callback_outbox").fetchone()[0]
            assert count_rows == 0
    finally:
        release.set()
        await app.state.callback_http_client.aclose()
