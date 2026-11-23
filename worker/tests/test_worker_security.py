"""Adversarial M8-05 security tests for Python Worker HTTP endpoints and hardening."""

import base64
import json
import threading
import time
from uuid import uuid4

import httpx
import pytest
from docx_engine import BUILTIN_NOTULEN_DEFAULT_MAPPING, build_notulen_rapat_resmi_v1_docx
from httpx import ASGITransport, AsyncClient

from worker_app.core.config import WorkerSettings
from worker_app.core.internal_auth import sign_internal_request, verify_internal_request
from worker_app.main import create_worker_app


def _sample_meeting_content() -> dict[str, object]:
    return {
        "meeting_title": "Rapat Keamanan Infrastruktur",
        "meeting_date": "2026-11-23",
        "attendees": ["Sakti"],
        "agenda_items": ["Hardening Worker HTTP"],
        "action_items": [{"task": "Audit endpoint internal", "assignee": "Sakti"}],
    }


def _signed_headers(
    *,
    secret: str,
    path: str,
    raw_body: bytes,
    event_id: str | None = None,
    ts: int | None = None,
) -> dict[str, str]:
    resolved_ts = int(time.time()) if ts is None else ts
    resolved_eid = event_id or f"evt-{uuid4()}"
    sig = sign_internal_request(
        secret=secret,
        timestamp=resolved_ts,
        event_id=resolved_eid,
        method="POST",
        canonical_path=path,
        raw_body=raw_body,
    )
    return {
        "Content-Type": "application/json",
        "X-Internal-Timestamp": str(resolved_ts),
        "X-Internal-Event-Id": resolved_eid,
        "X-Internal-Signature": sig,
    }


def _valid_render_payload(
    *,
    job_id: str | None = None,
    output_object_key: str | None = None,
    upload_url: str | None = None,
    deliver_callback: bool = False,
    callback_url: str | None = None,
    template_base64: str | None = None,
) -> dict[str, object]:
    jid = job_id or str(uuid4())
    key = (
        output_object_key
        if output_object_key is not None
        else f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{jid}/notulen.docx"
    )
    tpl_b64 = (
        template_base64
        if template_base64 is not None
        else base64.b64encode(build_notulen_rapat_resmi_v1_docx()).decode("ascii")
    )
    return {
        "job_id": jid,
        "template_base64": tpl_b64,
        "mapping": BUILTIN_NOTULEN_DEFAULT_MAPPING,
        "structured_content": _sample_meeting_content(),
        "document_metadata": {"document_title": "Notulen Uji", "version_number": 1},
        "output_object_key": key,
        "upload_url": upload_url,
        "deliver_callback": deliver_callback,
        "callback_url": callback_url,
    }


def _valid_normalize_payload(
    *,
    job_id: str | None = None,
    deliver_callback: bool = False,
    callback_url: str | None = None,
) -> dict[str, object]:
    jid = job_id or str(uuid4())
    return {
        "job_id": jid,
        "sources": [
            {
                "source_id": str(uuid4()),
                "filename": "notes.txt",
                "content_type": "text/plain",
                "content_base64": base64.b64encode(b"Catatan rapat aman").decode("ascii"),
            }
        ],
        "deliver_callback": deliver_callback,
        "callback_url": callback_url,
    }


async def test_worker_auth_matrix_scope_replay_and_cache_poisoning_resistance() -> None:
    """Enforce fail-closed HMAC auth, endpoint scoping, replay protection & no cache poisoning."""
    secret = "worker-sec-hmac-secret-minimum-32-characters-long"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://internal-backend",
    )
    app = create_worker_app(settings)

    render_path = "/api/v1/internal/render-docx"
    norm_path = "/api/v1/internal/normalize"
    render_body = json.dumps(_valid_render_payload()).encode("utf-8")
    norm_body = json.dumps(_valid_normalize_payload()).encode("utf-8")
    now_ts = int(time.time())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker-sec") as ac:
        for path, body in ((render_path, render_body), (norm_path, norm_body)):
            # 1. Missing or partial headers -> 401
            assert (await ac.post(path, content=body)).status_code == 401
            assert (
                await ac.post(
                    path,
                    content=body,
                    headers={
                        "Content-Type": "application/json",
                        "X-Internal-Timestamp": str(now_ts),
                    },
                )
            ).status_code == 401

            # 2. Malformed headers -> 401
            for bad_headers in [
                {
                    "Content-Type": "application/json",
                    "X-Internal-Timestamp": "not-an-int",
                    "X-Internal-Event-Id": "evt-1",
                    "X-Internal-Signature": "a" * 64,
                },
                {
                    "Content-Type": "application/json",
                    "X-Internal-Timestamp": str(now_ts),
                    "X-Internal-Event-Id": "bad/event/id",
                    "X-Internal-Signature": "a" * 64,
                },
                {
                    "Content-Type": "application/json",
                    "X-Internal-Timestamp": str(now_ts),
                    "X-Internal-Event-Id": "evt-1",
                    "X-Internal-Signature": "not-hex",
                },
            ]:
                assert (await ac.post(path, content=body, headers=bad_headers)).status_code == 401

            # 3. Expired & future timestamps outside tolerance -> 401
            for stale_ts in (now_ts - 301, now_ts + 301):
                stale_h = _signed_headers(
                    secret=secret, path=path, raw_body=body, ts=stale_ts
                )
                assert (await ac.post(path, content=body, headers=stale_h)).status_code == 401

            # 4. Wrong secret & 1-byte tampered body -> 401
            wrong_h = _signed_headers(
                secret="wrong-secret-minimum-32-characters-long!",
                path=path,
                raw_body=body,
            )
            assert (await ac.post(path, content=body, headers=wrong_h)).status_code == 401

            valid_h = _signed_headers(secret=secret, path=path, raw_body=body)
            assert (
                await ac.post(path, content=body + b" ", headers=valid_h)
            ).status_code == 401

        # 5. Cross-endpoint scope swap (normalize/callback sig sent to render-docx) -> 401
        wrong_scope_norm = _signed_headers(secret=secret, path=norm_path, raw_body=render_body)
        assert (
            await ac.post(render_path, content=render_body, headers=wrong_scope_norm)
        ).status_code == 401
        wrong_scope_cb = _signed_headers(
            secret=secret,
            path="/api/v1/internal/workers/callback",
            raw_body=render_body,
        )
        assert (
            await ac.post(render_path, content=render_body, headers=wrong_scope_cb)
        ).status_code == 401

        # 6. Cache poisoning resistance: invalid sig with target event_id must NOT burn it
        poisoned_eid = f"legit-evt-{uuid4()}"
        assert (
            await ac.post(
                render_path,
                content=render_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Internal-Timestamp": str(now_ts),
                    "X-Internal-Event-Id": poisoned_eid,
                    "X-Internal-Signature": "f" * 64,
                },
            )
        ).status_code == 401

        legit_h = _signed_headers(
            secret=secret,
            path=render_path,
            raw_body=render_body,
            event_id=poisoned_eid,
            ts=now_ts,
        )
        ok_res = await ac.post(render_path, content=render_body, headers=legit_h)
        assert ok_res.status_code == 200

        # 7. Exact replay with same signed event_id rejected -> 401
        replay_res = await ac.post(render_path, content=render_body, headers=legit_h)
        assert replay_res.status_code == 401

    # 8. Bounded replay cache capacity exhaustion fails closed -> 401
    bounded_app = create_worker_app(
        WorkerSettings(
            environment="test",
            internal_hmac_secret=secret,
            worker_replay_guard_max_entries=10,
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=bounded_app), base_url="http://worker-cap"
    ) as bc:
        for i in range(10):
            h_i = _signed_headers(
                secret=secret, path=norm_path, raw_body=norm_body, event_id=f"cap-{i}", ts=now_ts
            )
            assert (await bc.post(norm_path, content=norm_body, headers=h_i)).status_code == 200
        overflow_h = _signed_headers(
            secret=secret, path=norm_path, raw_body=norm_body, event_id="cap-10", ts=now_ts
        )
        assert (await bc.post(norm_path, content=norm_body, headers=overflow_h)).status_code == 401


async def test_worker_payload_bounds_content_type_and_pre_decode_size_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce JSON Content-Type, request byte caps, strict schemas, and pre-decode b64 cap."""
    secret = "worker-bounds-hmac-secret-minimum-32-chars!"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://internal-backend",
        max_file_size_bytes=4096,
        worker_max_render_request_bytes=16384,
        worker_max_normalize_request_bytes=16384,
    )
    app = create_worker_app(settings)
    render_path = "/api/v1/internal/render-docx"
    norm_path = "/api/v1/internal/normalize"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker-bounds") as ac:
        # 1. Wrong Content-Type rejected (415)
        small_body = b'{"job_id":"' + str(uuid4()).encode() + b'"}'
        bad_ct_h = _signed_headers(secret=secret, path=render_path, raw_body=small_body)
        bad_ct_h["Content-Type"] = "text/plain"
        assert (await ac.post(render_path, content=small_body, headers=bad_ct_h)).status_code == 415

        # 2. Oversized request body rejected (413) both with Content-Length and streamed chunks
        too_big = json.dumps(
            {
                "job_id": str(uuid4()),
                "template_base64": "A" * 17000,
                "structured_content": {},
                "output_object_key": (
                    f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{uuid4()}/x.docx"
                ),
            }
        ).encode("utf-8")
        big_h = _signed_headers(secret=secret, path=render_path, raw_body=too_big)
        assert (await ac.post(render_path, content=too_big, headers=big_h)).status_code == 413

        async def _stream_chunks():
            for start in range(0, len(too_big), 4096):
                yield too_big[start : start + 4096]

        stream_h = _signed_headers(secret=secret, path=render_path, raw_body=too_big)
        assert (
            await ac.post(render_path, content=_stream_chunks(), headers=stream_h)
        ).status_code == 413

        # 3. Malformed JSON & unknown extra fields return 422 without leaking raw input
        bad_json = b"{not-json-SECRET_MARKER"
        bad_json_h = _signed_headers(secret=secret, path=render_path, raw_body=bad_json)
        res_422_json = await ac.post(render_path, content=bad_json, headers=bad_json_h)
        assert res_422_json.status_code == 422
        assert "SECRET_MARKER" not in res_422_json.text

        extra_payload = _valid_normalize_payload()
        extra_payload["extra_injected"] = "TOP_SECRET_LEAK"
        extra_body = json.dumps(extra_payload).encode("utf-8")
        extra_h = _signed_headers(secret=secret, path=norm_path, raw_body=extra_body)
        res_extra = await ac.post(norm_path, content=extra_body, headers=extra_h)
        assert res_extra.status_code == 422
        assert "TOP_SECRET_LEAK" not in res_extra.text

        # 4. Encoded base64 > max_file_size_bytes rejected 413 BEFORE base64.b64decode runs
        decode_calls = 0
        real_b64decode = base64.b64decode

        def _spy_b64decode(
            s: str | bytes, altchars: bytes | None = None, validate: bool = False
        ) -> bytes:
            nonlocal decode_calls
            decode_calls += 1
            return real_b64decode(s, altchars=altchars, validate=validate)

        monkeypatch.setattr(base64, "b64decode", _spy_b64decode)

        jid = str(uuid4())
        oversize_tpl_payload = json.dumps(
            {
                "job_id": jid,
                "template_base64": "QUFB" * 2000,
                "mapping": {},
                "structured_content": {},
                "document_metadata": {},
                "output_object_key": (
                    f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{jid}/a.docx"
                ),
            }
        ).encode("utf-8")
        over_h = _signed_headers(secret=secret, path=render_path, raw_body=oversize_tpl_payload)
        assert (
            await ac.post(render_path, content=oversize_tpl_payload, headers=over_h)
        ).status_code == 413

        oversize_norm_payload = json.dumps(
            {
                "job_id": jid,
                "sources": [
                    {
                        "source_id": str(uuid4()),
                        "filename": "big.txt",
                        "content_type": "text/plain",
                        "content_base64": "QUFB" * 2000,
                    }
                ],
            }
        ).encode("utf-8")
        over_norm_h = _signed_headers(secret=secret, path=norm_path, raw_body=oversize_norm_payload)
        assert (
            await ac.post(norm_path, content=oversize_norm_payload, headers=over_norm_h)
        ).status_code == 413
        assert decode_calls == 0

        # 5. Invalid output_object_key rejected (422) before decode/render
        for bad_key in (
            f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{uuid4()}/other.docx",
            f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{jid}/../evil.docx",
            f"workspaces/{uuid4()}/documents/{uuid4()}/artifacts/{jid}/out.tmp",
            "arbitrary/path/escape.docx",
        ):
            bad_key_body = json.dumps(
                _valid_render_payload(
                    job_id=jid,
                    output_object_key=bad_key,
                    template_base64="UEsDBAo=",
                )
            ).encode("utf-8")
            bad_key_h = _signed_headers(secret=secret, path=render_path, raw_body=bad_key_body)
            assert (
                await ac.post(render_path, content=bad_key_body, headers=bad_key_h)
            ).status_code == 422


async def test_worker_ssrf_and_origin_allowlist_enforcement() -> None:
    """Reject arbitrary upload_url & callback_url origins while preserving R2 & local backend."""
    secret = "worker-ssrf-hmac-secret-minimum-32-characters"
    test_settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        backend_internal_base_url="http://internal-backend",
    )
    test_app = create_worker_app(test_settings)
    render_path = "/api/v1/internal/render-docx"
    norm_path = "/api/v1/internal/normalize"

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://worker-ssrf"
    ) as ac:
        for bad_upload in (
            "http://169.254.169.254/latest/meta-data/iam",
            "https://attacker.example.com/upload",
            "http://user:pass@internal-backend/api/v1/storage/presigned-upload?key=a",
            "http://internal-backend/api/v1/internal/admin",
            "http://internal-backend/api/v1/storage/presigned-upload?key=a#frag",
        ):
            body = json.dumps(_valid_render_payload(upload_url=bad_upload)).encode("utf-8")
            h = _signed_headers(secret=secret, path=render_path, raw_body=body)
            assert (await ac.post(render_path, content=body, headers=h)).status_code == 422

        for bad_cb in (
            "http://169.254.169.254/api/v1/internal/workers/callback",
            "https://evil.example.com/api/v1/internal/workers/callback",
            "http://internal-backend/api/v1/internal/other",
            "http://internal-backend/api/v1/internal/workers/callback?smuggle=1",
        ):
            r_body = json.dumps(
                _valid_render_payload(deliver_callback=True, callback_url=bad_cb)
            ).encode("utf-8")
            r_h = _signed_headers(secret=secret, path=render_path, raw_body=r_body)
            assert (await ac.post(render_path, content=r_body, headers=r_h)).status_code == 422

            n_body = json.dumps(
                _valid_normalize_payload(deliver_callback=True, callback_url=bad_cb)
            ).encode("utf-8")
            n_h = _signed_headers(secret=secret, path=norm_path, raw_body=n_body)
            assert (await ac.post(norm_path, content=n_body, headers=n_h)).status_code == 422

    # Production allows configured R2 upload endpoint and does NOT allow backend for upload_url
    prod_settings = WorkerSettings(
        environment="production",
        internal_hmac_secret="prod-hmac-key-9d8f7e6c5b4a32109876543210fedcba",
        backend_internal_base_url="http://backend-api:8000",
        object_storage_endpoint="https://acct.r2.cloudflarestorage.com",
    )
    prod_app = create_worker_app(prod_settings)
    r2_uploaded: dict[str, bytes] = {}

    async def mock_r2_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and str(request.url).startswith(
            "https://acct.r2.cloudflarestorage.com/"
        ):
            r2_uploaded[str(request.url)] = request.content
            return httpx.Response(200)
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_r2_handler))
    prod_app.state.upload_http_client = mock_client

    try:
        async with AsyncClient(
            transport=ASGITransport(app=prod_app), base_url="http://worker-prod"
        ) as pac:
            # Backend upload URL rejected in production unless explicitly allowlisted
            disallowed_body = json.dumps(
                _valid_render_payload(
                    upload_url="http://backend-api:8000/api/v1/storage/presigned-upload?k=1"
                )
            ).encode("utf-8")
            assert (
                await pac.post(
                    render_path,
                    content=disallowed_body,
                    headers=_signed_headers(
                        secret=prod_settings.internal_hmac_secret,
                        path=render_path,
                        raw_body=disallowed_body,
                    ),
                )
            ).status_code == 422

            # R2 presigned URL succeeds in production
            r2_url = (
                "https://acct.r2.cloudflarestorage.com/bucket/artifacts/out.docx"
                "?X-Amz-Signature=abc"
            )
            allowed_body = json.dumps(_valid_render_payload(upload_url=r2_url)).encode("utf-8")
            ok_r2 = await pac.post(
                render_path,
                content=allowed_body,
                headers=_signed_headers(
                    secret=prod_settings.internal_hmac_secret,
                    path=render_path,
                    raw_body=allowed_body,
                ),
            )
            assert ok_r2.status_code == 200
            assert r2_url in r2_uploaded
    finally:
        await mock_client.aclose()


async def test_worker_concurrency_limit_timeout_error_sanitization_and_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce bounded concurrency (503), timeouts (504), no leaks, & minimal health."""
    import asyncio

    import worker_app.main as worker_main

    secret = "worker-bounds-limit-hmac-secret-minimum-32c"
    settings = WorkerSettings(
        environment="test",
        internal_hmac_secret=secret,
        worker_max_concurrent_jobs=1,
        worker_job_queue_wait_seconds=0.1,
        worker_job_timeout_seconds=0.2,
    )
    app = create_worker_app(settings)
    render_path = "/api/v1/internal/render-docx"

    entered = threading.Event()
    release = threading.Event()
    real_render = worker_main.render_meeting_minutes_docx

    def _blocking_render(**kwargs: object):
        entered.set()
        release.wait(timeout=5)
        return real_render(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker_main, "render_meeting_minutes_docx", _blocking_render)

    b1 = json.dumps(_valid_render_payload()).encode("utf-8")
    b2 = json.dumps(_valid_render_payload()).encode("utf-8")
    h1 = _signed_headers(secret=secret, path=render_path, raw_body=b1)
    h2 = _signed_headers(secret=secret, path=render_path, raw_body=b2)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker-limit") as ac:
        # 1. /docs, /redoc, /openapi.json disabled; security headers present; health minimal
        for doc_path in ("/docs", "/redoc", "/openapi.json"):
            assert (await ac.get(doc_path)).status_code == 404
        h_res = await ac.get("/health")
        assert h_res.status_code == 200
        assert h_res.headers.get("x-content-type-options") == "nosniff"
        assert h_res.headers.get("cache-control") == "no-store"
        assert set(h_res.json()["data"].keys()) == {"service", "status", "version", "environment"}

        # 2. Saturate semaphore (worker_max_concurrent_jobs=1): second concurrent call -> 503
        task1 = asyncio.create_task(ac.post(render_path, content=b1, headers=h1))
        assert await asyncio.to_thread(entered.wait, 2.0) is True
        sat_res = await ac.post(render_path, content=b2, headers=h2)
        assert sat_res.status_code == 503
        assert (await ac.get("/health")).status_code == 200  # Health stays responsive

        # Timeout test (task1 exceeds worker_job_timeout_seconds=0.2) -> 504
        res1 = await task1
        assert res1.status_code == 504
        release.set()

        # 3. After release, semaphore recovers and unexpected exceptions do NOT leak secrets
        def _exploding_render(**_: object):
            raise RuntimeError(f"CRASH_WITH_SECRET_{secret}_RAW_DOC_TEXT")

        monkeypatch.setattr(worker_main, "render_meeting_minutes_docx", _exploding_render)
        b3 = json.dumps(_valid_render_payload()).encode("utf-8")
        h3 = _signed_headers(secret=secret, path=render_path, raw_body=b3)
        from worker_app.main import WorkerRenderCallbackPayload

        res3 = await ac.post(render_path, content=b3, headers=h3)
        assert res3.status_code == 200
        assert res3.json()["data"]["event_type"] == "failed"
        assert secret not in res3.text
        assert "RAW_DOC_TEXT" not in res3.text
        verify_internal_request(
            secret=secret,
            provided_signature=res3.json()["callback_headers"]["X-Internal-Signature"],
            timestamp=int(res3.json()["callback_headers"]["X-Internal-Timestamp"]),
            event_id=res3.json()["callback_headers"]["X-Internal-Event-Id"],
            method="POST",
            canonical_path="/api/v1/internal/workers/callback",
            raw_body=WorkerRenderCallbackPayload(**res3.json()["data"]).model_dump_json(),
        )
