"""M9 reliability tests for Python Worker lease cancellation, heartbeats, and callback retries."""

import asyncio
import base64
import json
import threading
import time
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
