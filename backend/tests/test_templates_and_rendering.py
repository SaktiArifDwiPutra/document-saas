"""M8 DOCX template management, split-run validation, render lifecycle, and download tests."""

import asyncio
import hashlib
import importlib
import io
import json
import subprocess
import sys
import time
import zipfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import docx
import pytest
from alembic import command
from alembic.config import Config
from dotenv import dotenv_values
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.api.v1.deps import (
    get_email_service,
    get_internal_replay_guard,
    get_object_storage,
    get_rate_limiter,
)
from app.core.config import Settings
from app.core.internal_auth import InMemoryReplayGuard, compute_internal_hmac
from app.core.rate_limit import SlidingWindowRateLimiter
from app.db.base import Base
from app.db.session import create_engine, create_session_factory, get_db_session
from app.main import create_app
from app.models.credit import CreditReservation, CreditTransaction, CreditWallet
from app.models.document import (
    Document,
    DocumentArtifact,
    Job,
    TemplateVersion,
)
from app.models.workspace import WorkspaceMember
from app.services.builtin_templates import (
    BUILTIN_NOTULEN_TEMPLATE_ID,
    BUILTIN_NOTULEN_VERSION_ID,
    DOCX_CONTENT_TYPE,
    ensure_builtin_templates_seeded,
)
from app.services.email import StubEmailService
from app.services.storage import (
    InMemoryObjectStorage,
    LocalDiskObjectStorage,
    ObjectStorageService,
)

INTERNAL_SECRET = "m8-internal-hmac-test-secret-minimum-32-chars"
_WORKER_ROOT = Path(__file__).resolve().parents[2] / "worker"
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _build_custom_docx_bytes(
    *,
    body_paragraphs: list[str] | None = None,
    split_run_xml: str | None = None,
    table_rows: list[list[str]] | None = None,
) -> bytes:
    """Create a valid DOCX binary via python-docx with optional split-run body XML."""
    doc = docx.Document()
    for p_text in body_paragraphs or ["Rapat {{meeting_title}} pada {{meeting_date}}"]:
        doc.add_paragraph(p_text)
    if table_rows:
        tbl = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row_vals in enumerate(table_rows):
            for c_idx, cell_val in enumerate(row_vals):
                tbl.rows[r_idx].cells[c_idx].text = cell_val
    buf = io.BytesIO()
    doc.save(buf)
    raw = buf.getvalue()
    if split_run_xml is None:
        return raw

    with zipfile.ZipFile(io.BytesIO(raw), mode="r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
    orig_doc = entries["word/document.xml"].decode("utf-8")
    sect_idx = orig_doc.find("<w:sectPr")
    sect_tail = orig_doc[sect_idx : orig_doc.rfind("</w:body>")] if sect_idx != -1 else ""
    entries["word/document.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{split_run_xml}{sect_tail}</w:body>"
        "</w:document>"
    ).encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zout:
        for k, v in entries.items():
            zout.writestr(k, v)
    return out.getvalue()


def _build_m8_app(
    tmp_path: Path,
    *,
    db_name: str,
    object_storage_mode: Literal["memory", "local"] = "memory",
    workflow_orchestrator_provider: Literal["none", "python", "n8n"] = "python",
    worker_provider_mode: Literal["local", "http"] = "local",
    beta_complimentary_credits: int | None = 10,
    ai_generation_credit_cost: int | None = 2,
    job_max_attempts: int = 1,
) -> tuple[AsyncEngine, FastAPI, Settings, ObjectStorageService]:
    db_file = tmp_path / db_name
    local_dir = tmp_path / "storage_root"
    settings = Settings(
        environment="test",
        database_url=f"sqlite+aiosqlite:///{db_file}",
        internal_hmac_secret=INTERNAL_SECRET,
        jwt_secret_key="m8-jwt-secret-for-unit-tests-only-minimum-32-chars",
        beta_complimentary_credits=beta_complimentary_credits,
        ai_generation_credit_cost=ai_generation_credit_cost,
        workflow_orchestrator_provider=workflow_orchestrator_provider,
        worker_provider_mode=worker_provider_mode,
        gemini_provider_mode="deterministic",
        object_storage_mode=object_storage_mode,
        object_storage_local_dir=str(local_dir),
        object_storage_public_base_url="http://testserver",
        job_max_attempts=job_max_attempts,
        cookie_secure=False,
        rate_limit_register_ip_max=100,
    )
    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    email_service = StubEmailService()
    storage: ObjectStorageService = (
        LocalDiskObjectStorage(local_dir)
        if object_storage_mode == "local"
        else InMemoryObjectStorage()
    )
    replay_guard = InMemoryReplayGuard(tolerance_seconds=300)
    rate_limiter = SlidingWindowRateLimiter(
        max_keys=1000,
        scope_max_keys=settings.get_rate_limit_scope_max_keys(),
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app = create_app(settings)
    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[get_email_service] = lambda: email_service
    app.dependency_overrides[get_object_storage] = lambda: storage
    app.dependency_overrides[get_internal_replay_guard] = lambda: replay_guard
    app.dependency_overrides[get_rate_limiter] = lambda: rate_limiter
    return engine, app, settings, storage


async def _register_user(
    client: AsyncClient,
    *,
    email: str,
    name: str,
) -> tuple[str, str]:
    reg = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "PasswordKuat123!", "display_name": name},
    )
    assert reg.status_code == 201
    token = str(reg.json()["data"]["access_token"])
    ws_res = await client.get(
        "/api/v1/workspaces",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert ws_res.status_code == 200
    ws_id = str(ws_res.json()["data"]["items"][0]["id"])
    return token, ws_id


async def _add_org_member(
    client: AsyncClient,
    *,
    app: FastAPI,
    owner_token: str,
    org_ws_id: str,
    email: str,
    name: str,
    role: Literal["admin", "editor", "member"],
) -> str:
    member_token, _ = await _register_user(client, email=email, name=name)
    inv = await client.post(
        f"/api/v1/workspaces/{org_ws_id}/invitations",
        json={"email": email, "role": role},
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert inv.status_code == 201
    email_svc: StubEmailService = app.dependency_overrides[get_email_service]()
    matching = [
        m
        for m in email_svc.sent_messages
        if m.template == "workspace_invitation" and m.to_email == email.lower()
    ]
    assert matching
    inv_token = matching[-1].token
    acc = await client.post(
        "/api/v1/invitations/accept",
        json={"token": inv_token},
        headers={"Authorization": f"Bearer {member_token}"},
    )
    assert acc.status_code == 200
    return member_token


async def _dispatch_due_jobs(client: AsyncClient) -> dict[str, Any]:
    path = "/api/v1/internal/jobs/dispatch"
    ts = int(time.time())
    event_id = f"m8-disp-{uuid4()}"
    sig = compute_internal_hmac(
        secret=INTERNAL_SECRET,
        timestamp=ts,
        event_id=event_id,
        method="POST",
        canonical_path=path,
        raw_body=b"{}",
    )
    res = await client.post(
        path,
        content=b"{}",
        headers={
            "X-Internal-Timestamp": str(ts),
            "X-Internal-Event-Id": event_id,
            "X-Internal-Signature": sig,
        },
    )
    assert res.status_code == 200
    return dict(res.json()["data"])


async def _create_approved_meeting_doc(
    client: AsyncClient,
    *,
    token: str,
    workspace_id: str,
    title: str = "Notulen Rapat Koordinasi M8",
    selected_template_version_id: str | None = None,
    meeting_title: str = "Rapat Koordinasi Persiapan M8",
    location: str = "Ruang Rapat Utama",
    organizer: str = "Divisi Operasional M8",
) -> tuple[str, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"}
    create_body: dict[str, object] = {
        "title": title,
        "document_type": "meeting_minutes",
    }
    if selected_template_version_id is not None:
        create_body["selected_template_version_id"] = selected_template_version_id
    doc_res = await client.post(
        f"/api/v1/workspaces/{workspace_id}/documents",
        json=create_body,
        headers=headers,
    )
    assert doc_res.status_code == 201
    doc_id = str(doc_res.json()["data"]["id"])

    src_res = await client.post(
        f"/api/v1/workspaces/{workspace_id}/documents/{doc_id}/sources",
        json={
            "source_type": "form",
            "source_name": "Form Awal M8",
            "form_data": {
                "meeting_title": meeting_title,
                "meeting_date": "2026-11-19",
                "location": location,
                "organizer": organizer,
                "chairperson": "Budi Santoso",
                "attendees": ["Budi Santoso", "Citra Lestari"],
                "agenda_items": ["Pembahasan Anggaran", "Penetapan Jadwal"],
                "raw_notes": "Disepakati jadwal rilis akhir bulan ini.",
            },
        },
        headers=headers,
    )
    assert src_res.status_code == 201

    proc_res = await client.post(
        f"/api/v1/documents/{doc_id}/process",
        headers=headers,
    )
    assert proc_res.status_code == 202
    assert proc_res.json()["data"]["document"]["status"] == "processing"
    await _dispatch_due_jobs(client)

    detail_res = await client.get(f"/api/v1/documents/{doc_id}", headers=headers)
    assert detail_res.status_code == 200
    detail = detail_res.json()["data"]
    assert detail["status"] == "review_required"
    cur_ver = detail["current_version"]

    # Ensure approved content also exercises explicit separated sections + action items
    structured = dict(cur_ver["structured_content"])
    structured["absentees"] = ["Doni Pratama"]
    structured["opinions"] = [
        {
            "statement": "Citra menyarankan pemeriksaan ganda sebelum rilis.",
            "speaker": "Citra Lestari",
            "origin": "user_provided",
        }
    ]
    structured["proposals"] = [
        {
            "proposal": "Rapat evaluasi dilakukan tiap Jumat pagi",
            "proposer": "Budi Santoso",
            "status": "proposed",
            "origin": "user_provided",
        }
    ]
    structured["decisions"] = [
        {"decision": "Jadwal rilis ditetapkan akhir bulan.", "origin": "user_provided"}
    ]
    structured["action_items"] = [
        {
            "task": "Finalisasi berita acara",
            "assignee": "Citra Lestari",
            "due_date": "2026-11-25",
            "origin": "user_provided",
        }
    ]

    patch_res = await client.patch(
        f"/api/v1/documents/{doc_id}",
        json={
            "structured_content": structured,
            "expected_version_id": cur_ver["id"],
            "expected_content_hash": cur_ver["content_hash"],
        },
        headers=headers,
    )
    assert patch_res.status_code == 200
    updated_detail = patch_res.json()["data"]
    v_after = updated_detail["current_version"]

    app_res = await client.post(
        f"/api/v1/documents/{doc_id}/approve",
        json={"version_id": v_after["id"], "content_hash": v_after["content_hash"]},
        headers=headers,
    )
    assert app_res.status_code == 200
    approved_detail: dict[str, Any] = app_res.json()["data"]
    return doc_id, approved_detail


def _sign_callback_headers(body: bytes, event_id: str) -> dict[str, str]:
    ts = int(time.time())
    sig = compute_internal_hmac(
        secret=INTERNAL_SECRET,
        timestamp=ts,
        event_id=event_id,
        method="POST",
        canonical_path="/api/v1/internal/workers/callback",
        raw_body=body,
    )
    return {
        "Content-Type": "application/json",
        "X-Internal-Timestamp": str(ts),
        "X-Internal-Event-Id": event_id,
        "X-Internal-Signature": sig,
    }


async def test_builtin_notulen_seeded_idempotently_and_immutable(tmp_path: Path) -> None:
    """Built-in Notulen Rapat Resmi v1 seeds idempotently and rejects any mutations."""
    engine, app, _, storage = _build_m8_app(tmp_path, db_name="m8_builtin.sqlite")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok, personal_ws = await _register_user(
                c, email="builtin@example.com", name="Builtin User"
            )
            auth = {"Authorization": f"Bearer {tok}"}

            org_res = await c.post(
                "/api/v1/workspaces", json={"name": "Org Builtin"}, headers=auth
            )
            org_ws = str(org_res.json()["data"]["id"])

            p_list = await c.get(f"/api/v1/workspaces/{personal_ws}/templates", headers=auth)
            o_list = await c.get(f"/api/v1/workspaces/{org_ws}/templates", headers=auth)
            assert p_list.status_code == 200 and o_list.status_code == 200
            p_items = p_list.json()["data"]["items"]
            assert len(p_items) == 1
            builtin = p_items[0]
            assert builtin["id"] == str(BUILTIN_NOTULEN_TEMPLATE_ID)
            assert builtin["name"] == "Notulen Rapat Resmi v1"
            assert builtin["is_builtin"] is True
            assert builtin["published_version"]["id"] == str(BUILTIN_NOTULEN_VERSION_ID)
            assert o_list.json()["data"]["items"][0]["id"] == builtin["id"]

            # Re-running seeding helper must remain strictly idempotent
            async with session_factory() as s:
                ver = await ensure_builtin_templates_seeded(s, storage)
                assert ver.id == BUILTIN_NOTULEN_VERSION_ID

            # Read/inspect/preview allowed (zero AI credits charged)
            get_tpl_res = await c.get(f"/api/v1/templates/{builtin['id']}", headers=auth)
            assert get_tpl_res.status_code == 200
            assert (
                await c.get(f"/api/v1/templates/{builtin['id']}/versions", headers=auth)
            ).status_code == 200
            ph_res = await c.get(
                f"/api/v1/templates/{builtin['id']}/placeholders", headers=auth
            )
            assert ph_res.status_code == 200
            assert any(
                t["key"] == "action_item_task" for t in ph_res.json()["data"]["supported_targets"]
            )
            val_res = await c.post(f"/api/v1/templates/{builtin['id']}/validate", headers=auth)
            assert val_res.status_code == 200
            assert val_res.json()["data"]["valid"] is True
            prv_res = await c.post(f"/api/v1/templates/{builtin['id']}/preview", headers=auth)
            assert prv_res.status_code == 200
            prv_data = prv_res.json()["data"]
            assert prv_data["has_action_item_repeating_row"] is True
            assert len(prv_data["resolved_placeholders"]) == 16
            assert prv_data["resolved_placeholders"]["meeting_title"]
            assert prv_data["resolved_placeholders"]["organizer"] == "Panitia Pelaksana"
            assert len(prv_data["action_item_rows_preview"]) == 2
            assert "action_item_task" not in prv_data["resolved_placeholders"]

            # Mutations against built-in template are forbidden (403)
            assert (
                await c.patch(
                    f"/api/v1/templates/{builtin['id']}",
                    json={"name": "Hijacked"},
                    headers=auth,
                )
            ).status_code == 403
            assert (
                await c.delete(f"/api/v1/templates/{builtin['id']}", headers=auth)
            ).status_code == 403
            assert (
                await c.post(
                    f"/api/v1/templates/{builtin['id']}/versions",
                    json={"storage_object_key": "builtin/x.docx"},
                    headers=auth,
                )
            ).status_code == 403
            assert (
                await c.patch(
                    f"/api/v1/templates/{builtin['id']}/mapping",
                    json={"mapping": {"meeting_title": "meeting_title"}},
                    headers=auth,
                )
            ).status_code == 403
    finally:
        await engine.dispose()


async def test_template_rbac_personal_org_and_cross_tenant_isolation(tmp_path: Path) -> None:
    """Enforce personal workspace rules, org Owner/Admin write policy & 404 isolation."""
    engine, app, _, _ = _build_m8_app(
        tmp_path, db_name="m8_rbac.sqlite", object_storage_mode="local"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            owner_tok, personal_ws = await _register_user(
                c, email="owner-tpl@example.com", name="Owner Tpl"
            )
            owner_h = {"Authorization": f"Bearer {owner_tok}"}
            org_ws = str(
                (
                    await c.post(
                        "/api/v1/workspaces", json={"name": "Org Template Alpha"}, headers=owner_h
                    )
                ).json()["data"]["id"]
            )
            admin_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_ws,
                email="admin-tpl@example.com",
                name="Admin Tpl",
                role="admin",
            )
            editor_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_ws,
                email="editor-tpl@example.com",
                name="Editor Tpl",
                role="editor",
            )
            member_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_ws,
                email="member-tpl@example.com",
                name="Member Tpl",
                role="member",
            )
            outsider_tok, outsider_ws = await _register_user(
                c, email="outsider@example.com", name="Outsider"
            )
            outsider_org = str(
                (
                    await c.post(
                        "/api/v1/workspaces",
                        json={"name": "Org Beta"},
                        headers={"Authorization": f"Bearer {outsider_tok}"},
                    )
                ).json()["data"]["id"]
            )
            _ = outsider_ws

            # Personal workspace cannot create templates or upload intents (400 VALIDATION_ERROR)
            assert (
                await c.post(
                    f"/api/v1/workspaces/{personal_ws}/templates",
                    json={"name": "Forbidden Personal"},
                    headers=owner_h,
                )
            ).status_code == 400
            assert (
                await c.post(
                    "/api/v1/templates/upload-intents",
                    json={
                        "workspace_id": personal_ws,
                        "filename": "p.docx",
                        "content_type": DOCX_CONTENT_TYPE,
                        "size_bytes": 1000,
                    },
                    headers=owner_h,
                )
            ).status_code == 400

            # Member cannot create templates or upload intents (403 FORBIDDEN)
            mem_h = {"Authorization": f"Bearer {member_tok}"}
            assert (
                await c.post(
                    f"/api/v1/workspaces/{org_ws}/templates",
                    json={"name": "Blocked"},
                    headers=mem_h,
                )
            ).status_code == 403
            assert (
                await c.post(
                    "/api/v1/templates/upload-intents",
                    json={
                        "workspace_id": org_ws,
                        "filename": "x.docx",
                        "content_type": DOCX_CONTENT_TYPE,
                        "size_bytes": 1000,
                    },
                    headers=mem_h,
                )
            ).status_code == 403

            # Admin creates custom template container and Editor can upload/update
            tpl_res = await c.post(
                f"/api/v1/workspaces/{org_ws}/templates",
                json={"name": "Notulen Org Resmi", "description": "Kustom organisasi"},
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            assert tpl_res.status_code == 201
            tpl_id = str(tpl_res.json()["data"]["id"])

            docx_bytes = _build_custom_docx_bytes(
                body_paragraphs=["{{meeting_title}} - {{organizer}} - {{meeting_date}}"]
            )
            intent_res = await c.post(
                "/api/v1/templates/upload-intents",
                json={
                    "workspace_id": org_ws,
                    "filename": "org_resmi.docx",
                    "content_type": DOCX_CONTENT_TYPE,
                    "size_bytes": len(docx_bytes),
                },
                headers={"Authorization": f"Bearer {editor_tok}"},
            )
            assert intent_res.status_code == 200
            intent_data = intent_res.json()["data"]
            put_res = await c.put(
                intent_data["upload_url"],
                content=docx_bytes,
                headers=intent_data["required_headers"],
            )
            assert put_res.status_code == 200

            ver_res = await c.post(
                f"/api/v1/templates/{tpl_id}/versions",
                json={"storage_object_key": intent_data["object_key"], "publish": True},
                headers={"Authorization": f"Bearer {owner_tok}"},
            )
            assert ver_res.status_code == 201
            assert (
                await c.patch(
                    f"/api/v1/templates/{tpl_id}",
                    json={"name": "Notulen Org Resmi Diperbarui"},
                    headers={"Authorization": f"Bearer {editor_tok}"},
                )
            ).status_code == 200

            # Member can inspect & preview org template, NOT modify/archive
            assert (
                await c.get(f"/api/v1/workspaces/{org_ws}/templates", headers=mem_h)
            ).status_code == 200
            tpl_get = await c.get(f"/api/v1/templates/{tpl_id}", headers=mem_h)
            assert tpl_get.status_code == 200
            assert (
                await c.get(f"/api/v1/templates/{tpl_id}/placeholders", headers=mem_h)
            ).status_code == 200
            assert (
                await c.post(f"/api/v1/templates/{tpl_id}/preview", headers=mem_h)
            ).status_code == 200
            assert (
                await c.post(
                    f"/api/v1/templates/{tpl_id}/validate",
                    json={"storage_object_key": intent_data["object_key"]},
                    headers=mem_h,
                )
            ).status_code == 403
            assert (
                await c.patch(
                    f"/api/v1/templates/{tpl_id}",
                    json={"name": "Nope"},
                    headers=mem_h,
                )
            ).status_code == 403
            assert (
                await c.delete(f"/api/v1/templates/{tpl_id}", headers=mem_h)
            ).status_code == 403

            # Cross-tenant user receives 404 (never 403/200)
            out_h = {"Authorization": f"Bearer {outsider_tok}"}
            assert (await c.get(f"/api/v1/templates/{tpl_id}", headers=out_h)).status_code == 404
            assert (await c.delete(f"/api/v1/templates/{tpl_id}", headers=out_h)).status_code == 404

            # Cross-workspace object key injection rejected
            out_tpl = (
                await c.post(
                    f"/api/v1/workspaces/{outsider_org}/templates",
                    json={"name": "Outsider Template"},
                    headers=out_h,
                )
            ).json()["data"]["id"]
            hijack_ver = await c.post(
                f"/api/v1/templates/{out_tpl}/versions",
                json={"storage_object_key": intent_data["object_key"], "publish": True},
                headers=out_h,
            )
            assert hijack_ver.status_code == 422

            # Soft-archive works for Owner
            del_res = await c.delete(f"/api/v1/templates/{tpl_id}", headers=owner_h)
            assert del_res.status_code == 200
            assert del_res.json()["data"]["status"] == "archived"
    finally:
        await engine.dispose()


async def test_template_validation_split_runs_immutability_and_action_item_rules(
    tmp_path: Path,
) -> None:
    """Validate split-run extraction, reject Jinja/bad tables, and enforce version immutability."""
    engine, app, _, _ = _build_m8_app(
        tmp_path, db_name="m8_tpl_validation.sqlite", object_storage_mode="local"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok, _ = await _register_user(c, email="tplval@example.com", name="Tpl Validator")
            h = {"Authorization": f"Bearer {tok}"}
            org_ws = str(
                (
                    await c.post("/api/v1/workspaces", json={"name": "Org Val"}, headers=h)
                ).json()["data"]["id"]
            )
            tpl_id = str(
                (
                    await c.post(
                        f"/api/v1/workspaces/{org_ws}/templates",
                        json={"name": "Template Uji"},
                        headers=h,
                    )
                ).json()["data"]["id"]
            )

            async def _upload(raw: bytes, fname: str) -> str:
                intent = (
                    await c.post(
                        "/api/v1/templates/upload-intents",
                        json={
                            "workspace_id": org_ws,
                            "filename": fname,
                            "content_type": DOCX_CONTENT_TYPE,
                            "size_bytes": len(raw),
                        },
                        headers=h,
                    )
                ).json()["data"]
                put_r = await c.put(
                    intent["upload_url"],
                    content=raw,
                    headers=intent["required_headers"],
                )
                assert put_r.status_code == 200
                return str(intent["object_key"])

            # 1. Invalid Jinja expression & control tag -> 422 TEMPLATE_INVALID
            bad_jinja = _build_custom_docx_bytes(
                body_paragraphs=["{{ a.b }} {% if true %}x{% endif %}"]
            )
            bad_key = await _upload(bad_jinja, "bad_jinja.docx")
            assert (
                await c.post(
                    f"/api/v1/templates/{tpl_id}/versions",
                    json={"storage_object_key": bad_key},
                    headers=h,
                )
            ).status_code == 422

            # 2. Mixed scalar + action-item repeating row -> 422
            mixed_row = _build_custom_docx_bytes(
                body_paragraphs=["{{meeting_title}}"],
                table_rows=[["Tugas", "Judul"], ["{{task_col}}", "{{judul_col}}"]],
            )
            mixed_key = await _upload(mixed_row, "mixed_row.docx")
            mixed_res = await c.post(
                f"/api/v1/templates/{tpl_id}/versions",
                json={
                    "storage_object_key": mixed_key,
                    "mapping": {
                        "meeting_title": "meeting_title",
                        "task_col": "action_item_task",
                        "judul_col": "meeting_title",
                    },
                },
                headers=h,
            )
            assert mixed_res.status_code == 422

            # 3. Valid split-run template + draft -> published immutability
            split_xml = (
                "<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>{{jud</w:t></w:r>"
                "<w:proofErr w:type=\"spellStart\"/>"
                "<w:r><w:t>ul_rapat}}</w:t></w:r></w:p>"
                "<w:tbl><w:tblGrid><w:gridCol w:w=\"4000\"/><w:gridCol w:w=\"3000\"/></w:tblGrid>"
                "<w:tr><w:tc><w:p><w:r><w:t>{{tugas}}</w:t></w:r></w:p></w:tc>"
                "<w:tc><w:p><w:r><w:t>{{pic}}</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
            )
            good_split = _build_custom_docx_bytes(split_run_xml=split_xml)
            good_key = await _upload(good_split, "good_split.docx")

            pre_val = await c.post(
                f"/api/v1/templates/{tpl_id}/validate",
                json={"storage_object_key": good_key},
                headers=h,
            )
            assert pre_val.status_code == 200
            assert pre_val.json()["data"]["normalized_split_runs"] >= 1

            # Create unpublished v1
            draft_v1 = await c.post(
                f"/api/v1/templates/{tpl_id}/versions",
                json={"storage_object_key": good_key, "publish": False},
                headers=h,
            )
            assert draft_v1.status_code == 201
            v1_id = str(draft_v1.json()["data"]["id"])

            # Unpublished template version cannot be selected on a document (409)
            doc_unpub = await c.post(
                f"/api/v1/workspaces/{org_ws}/documents",
                json={"title": "Unpub Select", "selected_template_version_id": v1_id},
                headers=h,
            )
            assert doc_unpub.status_code == 409

            # Update mapping + publish=True on draft v1 -> succeeds (200)
            map_ok = await c.patch(
                f"/api/v1/templates/{tpl_id}/mapping",
                json={
                    "template_version_id": v1_id,
                    "mapping": {
                        "judul_rapat": "meeting_title",
                        "tugas": "action_item_task",
                        "pic": "action_item_assignee",
                    },
                    "publish": True,
                },
                headers=h,
            )
            assert map_ok.status_code == 200
            assert map_ok.json()["data"]["published_at"] is not None

            # Subsequent mapping edit on published v1 -> 409 CONFLICT (immutable)
            map_frozen = await c.patch(
                f"/api/v1/templates/{tpl_id}/mapping",
                json={
                    "template_version_id": v1_id,
                    "mapping": {
                        "judul_rapat": "meeting_date",
                        "tugas": "action_item_task",
                        "pic": "action_item_assignee",
                    },
                },
                headers=h,
            )
            assert map_frozen.status_code == 409
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("vector_name", "malicious_body_xml"),
    [
        (
            "attribute_expr",
            '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>'
            '<w:bookmarkStart w:id="0" w:name="{{ 7*7 }}"/>'
            '<w:bookmarkEnd w:id="0"/>',
        ),
        (
            "attribute_loop_method",
            '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p>'
            '<w:bookmarkStart w:id="0" '
            'w:name="{% for i in range(4) %}{{ \'a\'.upper() }}{% endfor %}"/>'
            '<w:bookmarkEnd w:id="0"/>',
        ),
        (
            "xml_comment_expr",
            '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r></w:p><!-- {{ 7*7 }} -->',
        ),
        (
            "split_instrText",
            '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r>'
            "<w:r><w:instrText>{</w:instrText></w:r>"
            "<w:r><w:instrText>{ 7*7 }</w:instrText></w:r>"
            "<w:r><w:instrText>}</w:instrText></w:r></w:p>",
        ),
        (
            "split_delText",
            '<w:p><w:r><w:t>{{meeting_title}}</w:t></w:r>'
            '<w:del w:id="1" w:author="a">'
            "<w:r><w:delText>{</w:delText></w:r>"
            "<w:r><w:delText>{ 7*7 }</w:delText></w:r>"
            "<w:r><w:delText>}</w:delText></w:r>"
            "</w:del></w:p>",
        ),
    ],
)
async def test_template_api_rejects_jinja_bypass_vectors_in_xml_attributes_comments_and_nodes(
    tmp_path: Path,
    vector_name: str,
    malicious_body_xml: str,
) -> None:
    """Validate and version upload APIs must reject M8-01 Jinja bypass vectors with 422."""
    engine, app, _, _ = _build_m8_app(
        tmp_path, db_name=f"m8_sec_{vector_name}.sqlite", object_storage_mode="local"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok, _ = await _register_user(
                c, email=f"sec-{vector_name}@example.com", name="Sec Audit"
            )
            h = {"Authorization": f"Bearer {tok}"}
            org_ws = str(
                (
                    await c.post("/api/v1/workspaces", json={"name": "Org Sec"}, headers=h)
                ).json()["data"]["id"]
            )
            tpl_id = str(
                (
                    await c.post(
                        f"/api/v1/workspaces/{org_ws}/templates",
                        json={"name": f"Sec {vector_name}"},
                        headers=h,
                    )
                ).json()["data"]["id"]
            )
            malicious_docx = _build_custom_docx_bytes(split_run_xml=malicious_body_xml)
            intent = (
                await c.post(
                    "/api/v1/templates/upload-intents",
                    json={
                        "workspace_id": org_ws,
                        "filename": f"{vector_name}.docx",
                        "content_type": DOCX_CONTENT_TYPE,
                        "size_bytes": len(malicious_docx),
                    },
                    headers=h,
                )
            ).json()["data"]
            put_r = await c.put(
                intent["upload_url"],
                content=malicious_docx,
                headers=intent["required_headers"],
            )
            assert put_r.status_code == 200

            val_res = await c.post(
                f"/api/v1/templates/{tpl_id}/validate",
                json={"storage_object_key": intent["object_key"]},
                headers=h,
            )
            assert val_res.status_code == 422
            assert val_res.json()["error"]["code"] == "TEMPLATE_INVALID"

            ver_res = await c.post(
                f"/api/v1/templates/{tpl_id}/versions",
                json={"storage_object_key": intent["object_key"], "publish": True},
                headers=h,
            )
            assert ver_res.status_code == 422
            assert ver_res.json()["error"]["code"] == "TEMPLATE_INVALID"
    finally:
        await engine.dispose()


async def test_template_preview_functional_contract_and_isolation(tmp_path: Path) -> None:
    """Verify M8-02 preview accuracy, empty-data honesty, read-only guarantee & isolation."""
    engine, app, _, _ = _build_m8_app(
        tmp_path, db_name="m8_preview_m802.sqlite", object_storage_mode="local"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok, personal_ws = await _register_user(c, email="prv-u1@example.com", name="Prv One")
            h = {"Authorization": f"Bearer {tok}"}
            org_ws = str(
                (await c.post("/api/v1/workspaces", json={"name": "Org Prv"}, headers=h)).json()[
                    "data"
                ]["id"]
            )
            doc_id, approved_detail = await _create_approved_meeting_doc(
                c, token=tok, workspace_id=org_ws
            )

            other_tok, _ = await _register_user(c, email="prv-u2@example.com", name="Prv Two")
            other_h = {"Authorization": f"Bearer {other_tok}"}
            other_org = str(
                (
                    await c.post(
                        "/api/v1/workspaces", json={"name": "Org Other Prv"}, headers=other_h
                    )
                ).json()["data"]["id"]
            )

            tpl_id = str(
                (
                    await c.post(
                        f"/api/v1/workspaces/{org_ws}/templates",
                        json={"name": "Template Pratinjau Lengkap"},
                        headers=h,
                    )
                ).json()["data"]["id"]
            )
            tpl_bytes = _build_custom_docx_bytes(
                body_paragraphs=["{{judul}} | {{tgl}} | {{lokasi_rapat}} | {{bebas_opsional}}"],
                table_rows=[
                    ["No", "Tugas", "PIC", "Tenggat"],
                    ["{{urut}}", "{{tugas_tl}}", "{{pic_tl}}", "{{tenggat_tl}}"],
                ],
            )
            intent = (
                await c.post(
                    "/api/v1/templates/upload-intents",
                    json={
                        "workspace_id": org_ws,
                        "filename": "prv.docx",
                        "content_type": DOCX_CONTENT_TYPE,
                        "size_bytes": len(tpl_bytes),
                    },
                    headers=h,
                )
            ).json()["data"]
            assert (
                await c.put(
                    intent["upload_url"], content=tpl_bytes, headers=intent["required_headers"]
                )
            ).status_code == 200
            ver_res = await c.post(
                f"/api/v1/templates/{tpl_id}/versions",
                json={
                    "storage_object_key": intent["object_key"],
                    "mapping": {
                        "judul": "meeting_title",
                        "tgl": "meeting_date",
                        "lokasi_rapat": "location",
                        "bebas_opsional": None,
                        "urut": "action_item_no",
                        "tugas_tl": "action_item_task",
                        "pic_tl": "action_item_assignee",
                        "tenggat_tl": "action_item_due_date",
                    },
                    "publish": True,
                },
                headers=h,
            )
            assert ver_res.status_code == 201
            ver_id = str(ver_res.json()["data"]["id"])

            async with session_factory() as s:
                wallet_before = await s.scalar(
                    select(CreditWallet).where(CreditWallet.workspace_id == UUID(org_ws))
                )
                assert wallet_before is not None
                bal_before = wallet_before.available_balance

            # 1. Partial sample_content: omitted fields must NOT be fabricated from defaults
            partial_prv = await c.post(
                f"/api/v1/templates/{tpl_id}/preview",
                json={
                    "template_version_id": ver_id,
                    "sample_content": {
                        "meeting_title": "Rapat Anggaran Aktual",
                        "meeting_date": "2026-11-23",
                        "location": None,
                        "action_items": [
                            {"task": "Kirim draf kontrak", "assignee": "Ani", "due_date": None},
                            {
                                "task": "Review legal internal",
                                "assignee": None,
                                "due_date": "2026-12-01",
                            },
                        ],
                    },
                },
                headers=h,
            )
            assert partial_prv.status_code == 200
            p1 = partial_prv.json()["data"]
            assert p1["resolved_placeholders"] == {
                "judul": "Rapat Anggaran Aktual",
                "tgl": "2026-11-23",
            }
            assert p1["unmapped_placeholders"] == ["bebas_opsional"]
            assert p1["missing_placeholders"] == ["lokasi_rapat"]
            assert p1["missing_source_fields"] == ["location"]
            assert p1["has_action_item_repeating_row"] is True
            assert p1["action_item_rows_preview"] == [
                {
                    "urut": "1",
                    "tugas_tl": "Kirim draf kontrak",
                    "pic_tl": "Ani",
                    "tenggat_tl": "-",
                },
                {
                    "urut": "2",
                    "tugas_tl": "Review legal internal",
                    "pic_tl": "-",
                    "tenggat_tl": "2026-12-01",
                },
            ]

            # 2. Empty action_items -> single neutral '-' row + explanatory warning
            empty_act_prv = await c.post(
                f"/api/v1/templates/{tpl_id}/preview",
                json={
                    "template_version_id": ver_id,
                    "sample_content": {
                        "meeting_title": "Rapat Tanpa TL",
                        "meeting_date": "2026-11-23",
                        "action_items": [],
                    },
                },
                headers=h,
            )
            assert empty_act_prv.status_code == 200
            p_empty = empty_act_prv.json()["data"]
            assert p_empty["action_item_rows_preview"] == [
                {"urut": "-", "tugas_tl": "-", "pic_tl": "-", "tenggat_tl": "-"}
            ]
            assert any("Belum ada tindak lanjut" in w for w in p_empty["warnings"])

            # 3. Missing required action_item_task in mapping_override -> 422 TEMPLATE_INVALID
            bad_override = await c.post(
                f"/api/v1/templates/{tpl_id}/preview",
                json={
                    "template_version_id": ver_id,
                    "mapping_override": {
                        "judul": "meeting_title",
                        "tugas_tl": None,
                        "pic_tl": "action_item_assignee",
                    },
                },
                headers=h,
            )
            assert bad_override.status_code == 422
            assert bad_override.json()["error"]["code"] == "TEMPLATE_INVALID"

            # 4. Preview is strictly read-only: doc version, approval, and credits unchanged
            _ = personal_ws
            doc_after = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert doc_after["approved_version_id"] == approved_detail["approved_version_id"]
            assert doc_after["current_version_id"] == approved_detail["current_version_id"]
            async with session_factory() as s:
                wallet_after = await s.scalar(
                    select(CreditWallet).where(CreditWallet.workspace_id == UUID(org_ws))
                )
                assert wallet_after is not None
                assert wallet_after.available_balance == bal_before

            # 5. Workspace & template_version_id cross-tenant/cross-template isolation -> 404
            other_tpl_id = str(
                (
                    await c.post(
                        f"/api/v1/workspaces/{other_org}/templates",
                        json={"name": "Template Org Sebelah"},
                        headers=other_h,
                    )
                ).json()["data"]["id"]
            )
            assert (
                await c.post(
                    f"/api/v1/templates/{tpl_id}/preview",
                    headers=other_h,
                )
            ).status_code == 404
            assert (
                await c.post(
                    f"/api/v1/templates/{other_tpl_id}/preview",
                    json={"template_version_id": ver_id},
                    headers=other_h,
                )
            ).status_code == 404
    finally:
        await engine.dispose()


async def test_custom_action_item_mapping_full_api_lifecycle_and_constraints(
    tmp_path: Path,
) -> None:
    """Custom action-item placeholder names work end-to-end across upload, mapping & render."""
    engine, app, _, _ = _build_m8_app(
        tmp_path,
        db_name="m8_custom_action_e2e.sqlite",
        object_storage_mode="local",
        workflow_orchestrator_provider="python",
        worker_provider_mode="local",
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok, _ = await _register_user(c, email="custom-act@example.com", name="Custom Act")
            h = {"Authorization": f"Bearer {tok}"}
            org_ws = str(
                (
                    await c.post(
                        "/api/v1/workspaces",
                        json={"name": "Org Custom Act"},
                        headers=h,
                    )
                ).json()["data"]["id"]
            )
            tpl_id = str(
                (
                    await c.post(
                        f"/api/v1/workspaces/{org_ws}/templates",
                        json={"name": "Template Tindak Lanjut Kustom"},
                        headers=h,
                    )
                ).json()["data"]["id"]
            )

            async def _upload_docx(raw: bytes, fname: str) -> str:
                intent = (
                    await c.post(
                        "/api/v1/templates/upload-intents",
                        json={
                            "workspace_id": org_ws,
                            "filename": fname,
                            "content_type": DOCX_CONTENT_TYPE,
                            "size_bytes": len(raw),
                        },
                        headers=h,
                    )
                ).json()["data"]
                put_r = await c.put(
                    intent["upload_url"], content=raw, headers=intent["required_headers"]
                )
                assert put_r.status_code == 200
                return str(intent["object_key"])

            # Mix custom placeholder {{follow_up_task}} with standard {{action_item_assignee}}
            custom_row_docx = _build_custom_docx_bytes(
                body_paragraphs=["{{meeting_title}} — {{organizer}}"],
                table_rows=[
                    ["No", "Tindak Lanjut", "PIC", "Batas Waktu"],
                    ["{{no_urut}}", "{{follow_up_task}}", "{{action_item_assignee}}", "{{batas}}"],
                ],
            )
            key_draft = await _upload_docx(custom_row_docx, "custom_draft.docx")

            # A. Stage validate must succeed without premature missing_action_item_task rejection
            val_r = await c.post(
                f"/api/v1/templates/{tpl_id}/validate",
                json={"storage_object_key": key_draft},
                headers=h,
            )
            assert val_r.status_code == 200
            assert val_r.json()["data"]["valid"] is True

            # B. Upload draft (mapping=None) -> map via PATCH /mapping -> publish=True
            v1_draft = await c.post(
                f"/api/v1/templates/{tpl_id}/versions",
                json={"storage_object_key": key_draft, "publish": False},
                headers=h,
            )
            assert v1_draft.status_code == 201
            v1_id = str(v1_draft.json()["data"]["id"])

            bad_target_r = await c.patch(
                f"/api/v1/templates/{tpl_id}/mapping",
                json={
                    "template_version_id": v1_id,
                    "mapping": {"follow_up_task": "tidak_ada"},
                },
                headers=h,
            )
            assert bad_target_r.status_code == 422

            missing_task_r = await c.patch(
                f"/api/v1/templates/{tpl_id}/mapping",
                json={
                    "template_version_id": v1_id,
                    "mapping": {"action_item_assignee": "action_item_assignee"},
                },
                headers=h,
            )
            assert missing_task_r.status_code == 422
            assert missing_task_r.json()["error"]["code"] == "TEMPLATE_INVALID"

            custom_map = {
                "meeting_title": "meeting_title",
                "organizer": "organizer",
                "no_urut": "action_item_no",
                "follow_up_task": "action_item_task",
                "action_item_assignee": "action_item_assignee",
                "batas": "action_item_due_date",
            }
            pub_v1 = await c.patch(
                f"/api/v1/templates/{tpl_id}/mapping",
                json={"template_version_id": v1_id, "mapping": custom_map, "publish": True},
                headers=h,
            )
            assert pub_v1.status_code == 200

            # C. Direct explicit mapping on POST /versions with publish=True also succeeds
            key_v2 = await _upload_docx(custom_row_docx, "custom_v2.docx")
            ver_v2 = await c.post(
                f"/api/v1/templates/{tpl_id}/versions",
                json={"storage_object_key": key_v2, "mapping": custom_map, "publish": True},
                headers=h,
            )
            assert ver_v2.status_code == 201
            v2_id = str(ver_v2.json()["data"]["id"])

            # D. Preview + End-to-End Render + Download verification
            prv_r = await c.post(
                f"/api/v1/templates/{tpl_id}/preview",
                json={"template_version_id": v2_id},
                headers=h,
            )
            assert prv_r.status_code == 200
            assert len(prv_r.json()["data"]["action_item_rows_preview"]) == 2
            assert "follow_up_task" in prv_r.json()["data"]["action_item_rows_preview"][0]

            doc_id, _ = await _create_approved_meeting_doc(
                c,
                token=tok,
                workspace_id=org_ws,
                selected_template_version_id=v2_id,
            )
            gen_r = await c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)
            assert gen_r.status_code == 202
            assert gen_r.json()["data"]["job"]["status"] == "queued"
            await _dispatch_due_jobs(c)
            doc_done = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert doc_done["status"] == "completed"

            dl_url = (
                await c.get(f"/api/v1/documents/{doc_id}/download", headers=h)
            ).json()["data"]["download_url"]
            bin_res = await c.get(dl_url)
            assert bin_res.status_code == 200
            rendered = docx.Document(io.BytesIO(bin_res.content))
            assert [cell.text for cell in rendered.tables[0].rows[1].cells] == [
                "1",
                "Finalisasi berita acara",
                "Citra Lestari",
                "2026-11-25",
            ]

            # E. Header action-item placement rejected on POST /versions with 422 TEMPLATE_INVALID
            hdr_doc = docx.Document()
            hdr_doc.sections[0].header.paragraphs[0].text = "{{tugas_hdr}}"
            hdr_doc.add_paragraph("Judul: {{meeting_title}}")
            hdr_buf = io.BytesIO()
            hdr_doc.save(hdr_buf)
            hdr_key = await _upload_docx(hdr_buf.getvalue(), "hdr_action.docx")
            hdr_fail = await c.post(
                f"/api/v1/templates/{tpl_id}/versions",
                json={
                    "storage_object_key": hdr_key,
                    "mapping": {
                        "tugas_hdr": "action_item_task",
                        "meeting_title": "meeting_title",
                    },
                    "publish": True,
                },
                headers=h,
            )
            assert hdr_fail.status_code == 422
            assert hdr_fail.json()["error"]["code"] == "TEMPLATE_INVALID"
    finally:
        await engine.dispose()


async def test_docx_render_approval_gate_e2e_local_and_download(tmp_path: Path) -> None:
    """Verify 409 APPROVAL_REQUIRED, 0 credit charge, idempotency, and signed DOCX download."""
    engine, app, _, _ = _build_m8_app(
        tmp_path,
        db_name="m8_e2e_local.sqlite",
        object_storage_mode="local",
        workflow_orchestrator_provider="python",
        worker_provider_mode="local",
        beta_complimentary_credits=10,
        ai_generation_credit_cost=2,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok, ws_id = await _register_user(c, email="render-local@example.com", name="Render")
            h = {"Authorization": f"Bearer {tok}"}

            # Unapproved draft -> 409 APPROVAL_REQUIRED
            draft_doc = (
                await c.post(
                    f"/api/v1/workspaces/{ws_id}/documents",
                    json={"title": "Belum Disetujui"},
                    headers=h,
                )
            ).json()["data"]["id"]
            unapp_gen = await c.post(f"/api/v1/documents/{draft_doc}/generate", headers=h)
            assert unapp_gen.status_code == 409
            assert unapp_gen.json()["error"]["code"] == "APPROVAL_REQUIRED"

            doc_id, _ = await _create_approved_meeting_doc(c, token=tok, workspace_id=ws_id)

            async with session_factory() as s:
                wallet_before = await s.scalar(
                    select(CreditWallet).where(CreditWallet.workspace_id == UUID(ws_id))
                )
                assert wallet_before is not None
                avail_before = wallet_before.available_balance
                resv_before = wallet_before.reserved_balance

            # Generate DOCX with Idempotency-Key (A1 enqueues; dispatcher renders cleanly)
            gen1 = await c.post(
                f"/api/v1/documents/{doc_id}/generate",
                headers={**h, "Idempotency-Key": "render-key-1"},
            )
            assert gen1.status_code == 202
            g1_queued = gen1.json()["data"]
            assert g1_queued["job"]["status"] == "queued"
            assert g1_queued["job"]["job_type"] == "docx_render"
            await _dispatch_due_jobs(c)
            doc_rendered = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert doc_rendered["status"] == "completed"
            artifact = doc_rendered["latest_artifact"]
            assert artifact is not None
            assert artifact["filename"].endswith(".docx")

            # Verify ZERO credits debited or reserved by rendering
            async with session_factory() as s:
                wallet_after = await s.scalar(
                    select(CreditWallet).where(CreditWallet.workspace_id == UUID(ws_id))
                )
                assert wallet_after is not None
                assert wallet_after.available_balance == avail_before
                assert wallet_after.reserved_balance == resv_before
                render_resvs = (
                    await s.scalars(
                        select(CreditReservation).where(
                            CreditReservation.job_id == UUID(g1_queued["job"]["id"])
                        )
                    )
                ).all()
                assert render_resvs == []

            # Retry with same Idempotency-Key returns same job/artifact
            gen_idem = await c.post(
                f"/api/v1/documents/{doc_id}/generate",
                headers={**h, "Idempotency-Key": "render-key-1"},
            )
            assert gen_idem.status_code == 202
            assert gen_idem.json()["data"]["job"]["id"] == g1_queued["job"]["id"]

            # Download URL & actual signed DOCX binary check
            dl_res = await c.get(f"/api/v1/documents/{doc_id}/download", headers=h)
            assert dl_res.status_code == 200
            dl_data = dl_res.json()["data"]
            bin_res = await c.get(dl_data["download_url"])
            assert bin_res.status_code == 200
            assert hashlib.sha256(bin_res.content).hexdigest() == artifact["content_hash"]
            assert len(bin_res.content) == artifact["size_bytes"]

            rendered_docx = docx.Document(io.BytesIO(bin_res.content))
            full_text = "\n".join(p.text for p in rendered_docx.paragraphs)
            for tbl in rendered_docx.tables:
                for row in tbl.rows:
                    for cell in row.cells:
                        full_text += "\n" + cell.text
            assert "Divisi Operasional M8" in full_text
            assert "Rapat Koordinasi Persiapan M8" in full_text
            assert "Citra menyarankan pemeriksaan ganda" in full_text
            assert "Jadwal rilis ditetapkan akhir bulan." in full_text
            assert "Finalisasi berita acara" in full_text
    finally:
        await engine.dispose()


async def test_live_worker_http_integration_and_xml_escaping_with_local_disk_storage(
    tmp_path: Path,
) -> None:
    """Exercise full Backend -> ASGI Worker -> PUT upload -> signed callback -> disk download."""
    if str(_WORKER_ROOT) not in sys.path:
        sys.path.insert(0, str(_WORKER_ROOT))
    WorkerSettings = importlib.import_module("worker_app.core.config").WorkerSettings
    create_worker_app = importlib.import_module("worker_app.main").create_worker_app

    engine, app, _, _ = _build_m8_app(
        tmp_path,
        db_name="m8_worker_http.sqlite",
        object_storage_mode="local",
        workflow_orchestrator_provider="python",
        worker_provider_mode="http",
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    worker_app = create_worker_app(
        WorkerSettings(
            environment="test",
            internal_hmac_secret=INTERNAL_SECRET,
            backend_internal_base_url="http://internal-backend",
        )
    )

    try:
        async with (
            worker_app.router.lifespan_context(worker_app),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="http://internal-backend"
            ) as backend_c,
            AsyncClient(
                transport=ASGITransport(app=worker_app), base_url="http://worker-service"
            ) as worker_c,
        ):
            app.state.worker_http_client = worker_c
            app.state.loopback_client = backend_c
            worker_app.state.upload_http_client = backend_c
            worker_app.state.callback_http_client = backend_c

            tok, ws_id = await _register_user(
                backend_c, email="httpwrk@example.com", name="HTTP"
            )
            h = {"Authorization": f"Bearer {tok}"}

            # Include XML injection / Jinja escape attempts inside approved content
            xml_payload = (
                "</w:t><w:r><w:t>INJECTED_TAG</w:t></w:r><w:t>"
                " & <script>alert(1)</script> {{7*7}} {% if x %}"
            )
            doc_id, _ = await _create_approved_meeting_doc(
                backend_c,
                token=tok,
                workspace_id=ws_id,
                location=xml_payload,
                organizer="Panitia <Aman> & Uji",
            )

            gen_res = await backend_c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)
            assert gen_res.status_code == 202
            assert gen_res.json()["data"]["job"]["status"] == "queued"

            await _dispatch_due_jobs(backend_c)
            if worker_app.state.background_execution_tasks:
                await asyncio.gather(*list(worker_app.state.background_execution_tasks))

            g_detail = (await backend_c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()[
                "data"
            ]
            assert g_detail["status"] == "completed"
            assert g_detail["latest_artifact"] is not None

            dl_meta_res = await backend_c.get(f"/api/v1/documents/{doc_id}/download", headers=h)
            dl_meta = dl_meta_res.json()["data"]
            dl_bin = await backend_c.get(dl_meta["download_url"])
            assert dl_bin.status_code == 200

            with zipfile.ZipFile(io.BytesIO(dl_bin.content), mode="r") as zf:
                raw_doc_xml = zf.read("word/document.xml").decode("utf-8")
            assert "<w:t>INJECTED_TAG</w:t>" not in raw_doc_xml
            assert "&lt;/w:t&gt;" in raw_doc_xml

            parsed_doc = docx.Document(io.BytesIO(dl_bin.content))
            cell_texts = [c.text for tbl in parsed_doc.tables for r in tbl.rows for c in r.cells]
            joined = "\n".join(cell_texts)
            assert xml_payload in joined
            assert "Panitia <Aman> & Uji" in joined
    finally:
        await engine.dispose()


async def test_template_switching_edit_invalidation_and_stale_callbacks(
    tmp_path: Path,
) -> None:
    """Verify template-switch invalidation, edit invalidation, failure retry, & stale 409."""
    engine, app, _, storage = _build_m8_app(
        tmp_path,
        db_name="m8_invalidation.sqlite",
        object_storage_mode="memory",
        workflow_orchestrator_provider="python",
        worker_provider_mode="local",
        beta_complimentary_credits=10,
        ai_generation_credit_cost=2,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok, _ = await _register_user(c, email="switch@example.com", name="Switch")
            h = {"Authorization": f"Bearer {tok}"}
            org_ws = str(
                (
                    await c.post("/api/v1/workspaces", json={"name": "Org Switch"}, headers=h)
                ).json()["data"]["id"]
            )

            # Create and publish second template (Org Custom v1)
            tpl_id = str(
                (
                    await c.post(
                        f"/api/v1/workspaces/{org_ws}/templates",
                        json={"name": "Org Custom Switch"},
                        headers=h,
                    )
                ).json()["data"]["id"]
            )
            custom_bytes = _build_custom_docx_bytes(
                body_paragraphs=["[ORG CUSTOM] {{meeting_title}} - {{organizer}}"]
            )
            intent = (
                await c.post(
                    "/api/v1/templates/upload-intents",
                    json={
                        "workspace_id": org_ws,
                        "filename": "custom.docx",
                        "content_type": DOCX_CONTENT_TYPE,
                        "size_bytes": len(custom_bytes),
                    },
                    headers=h,
                )
            ).json()["data"]
            assert (
                await c.put(
                    intent["upload_url"],
                    content=custom_bytes,
                    headers=intent["required_headers"],
                )
            ).status_code == 200
            org_ver_id = str(
                (
                    await c.post(
                        f"/api/v1/templates/{tpl_id}/versions",
                        json={"storage_object_key": intent["object_key"], "publish": True},
                        headers=h,
                    )
                ).json()["data"]["id"]
            )

            # 1. Approve and render with built-in v1
            doc_id, doc_detail = await _create_approved_meeting_doc(
                c,
                token=tok,
                workspace_id=org_ws,
                selected_template_version_id=str(BUILTIN_NOTULEN_VERSION_ID),
            )
            orig_approved_ver_id = doc_detail["approved_version_id"]

            g1 = await c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)
            assert g1.status_code == 202
            await _dispatch_due_jobs(c)
            d_art1 = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            art1_id = d_art1["latest_artifact"]["id"]

            # 2. Switch ONLY template -> approved status & approval retained; download off
            sw_res = await c.patch(
                f"/api/v1/documents/{doc_id}",
                json={"selected_template_version_id": org_ver_id},
                headers=h,
            )
            assert sw_res.status_code == 200
            sw_data = sw_res.json()["data"]
            assert sw_data["status"] == "approved"
            assert sw_data["approved_version_id"] == orig_approved_ver_id
            assert sw_data["selected_template_version_id"] == org_ver_id
            assert sw_data["latest_artifact"] is None

            dl_sw = await c.get(f"/api/v1/documents/{doc_id}/download", headers=h)
            assert dl_sw.status_code == 409

            # Re-use old Idempotency-Key with different template -> 409 IDEMPOTENCY_CONFLICT
            # First test fresh re-render WITHOUT re-approval and WITHOUT spending credits
            g2 = await c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)
            assert g2.status_code == 202
            assert g2.json()["data"]["job"]["status"] == "queued"
            await _dispatch_due_jobs(c)
            d_art2 = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert d_art2["status"] == "completed"
            art2 = d_art2["latest_artifact"]
            assert art2 is not None
            assert art2["id"] != art1_id
            assert art2["template_version_id"] == org_ver_id

            # Historical artifact 1 still exists in DB (never deleted)
            async with session_factory() as s:
                all_arts = (
                    await s.scalars(
                        select(DocumentArtifact).where(DocumentArtifact.document_id == UUID(doc_id))
                    )
                ).all()
                assert len(all_arts) == 2

            dl2 = (await c.get(f"/api/v1/documents/{doc_id}/download", headers=h)).json()["data"]
            assert dl2["artifact"]["id"] == art2["id"]

            # 3. Edit completed doc -> review_required, download blocked, 409 APPROVAL_REQUIRED
            latest_ver = sw_data["current_version"]
            edited_content = dict(latest_ver["structured_content"])
            edited_content["location"] = "Ruang B (Revisi)"
            edit_res = await c.patch(
                f"/api/v1/documents/{doc_id}",
                json={
                    "structured_content": edited_content,
                    "expected_version_id": latest_ver["id"],
                    "expected_content_hash": latest_ver["content_hash"],
                },
                headers=h,
            )
            assert edit_res.status_code == 200
            ed_data = edit_res.json()["data"]
            assert ed_data["status"] == "review_required"
            assert ed_data["approved_version_id"] is None
            assert ed_data["latest_artifact"] is None
            dl_edit = await c.get(f"/api/v1/documents/{doc_id}/download", headers=h)
            assert dl_edit.status_code == 409
            gen_after_edit = await c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)
            assert gen_after_edit.status_code == 409
            assert gen_after_edit.json()["error"]["code"] == "APPROVAL_REQUIRED"

            # Re-approve v2
            v2 = ed_data["current_version"]
            assert (
                await c.post(
                    f"/api/v1/documents/{doc_id}/approve",
                    json={"version_id": v2["id"], "content_hash": v2["content_hash"]},
                    headers=h,
                )
            ).status_code == 200

            # 4. Failed docx_render callback keeps approved_version_id intact for retry
            async with session_factory() as s:
                doc_row = await s.get(Document, UUID(doc_id))
                assert doc_row is not None
                fail_job_id = uuid4()
                fail_key = storage.build_artifact_key(
                    workspace_id=doc_row.workspace_id,
                    document_id=doc_row.id,
                    job_id=fail_job_id,
                    filename="fail.docx",
                )
                s.add(
                    Job(
                        id=fail_job_id,
                        workspace_id=doc_row.workspace_id,
                        document_id=doc_row.id,
                        job_type="docx_render",
                        status="running",
                        workflow_key="docx_render_v1",
                        workflow_version="v1",
                        workflow_provider="python_worker",
                        idempotency_key=f"render:{fail_job_id}",
                        target_document_version_id=UUID(v2["id"]),
                        target_template_version_id=UUID(org_ver_id),
                        expected_output_object_key=fail_key,
                    )
                )
                doc_row.status = "rendering"
                await s.commit()

            fail_cb = json.dumps(
                {
                    "job_id": str(fail_job_id),
                    "job_type": "docx_render",
                    "event_type": "failed",
                    "error_code": "RENDER_FAILED",
                    "safe_error_message": "Simulasi gagal render.",
                }
            ).encode("utf-8")
            cb_fail_res = await c.post(
                "/api/v1/internal/workers/callback",
                content=fail_cb,
                headers=_sign_callback_headers(fail_cb, f"evt-fail-{uuid4()}"),
            )
            assert cb_fail_res.status_code == 200
            assert cb_fail_res.json()["data"]["document_status"] == "failed"

            after_fail_doc = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert after_fail_doc["approved_version_id"] == v2["id"]
            dl_fail = await c.get(f"/api/v1/documents/{doc_id}/download", headers=h)
            assert dl_fail.status_code == 409

            # Retry immediately without re-approval
            g_retry = await c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)
            assert g_retry.status_code == 202
            assert g_retry.json()["data"]["job"]["status"] == "queued"
            await _dispatch_due_jobs(c)
            d_retry = (await c.get(f"/api/v1/documents/{doc_id}", headers=h)).json()["data"]
            assert d_retry["status"] == "completed"

            # 5. Stale/mismatched docx_render completed & failed callbacks rejected with 409
            async with session_factory() as s:
                doc_row2 = await s.get(Document, UUID(doc_id))
                assert doc_row2 is not None
                stale_job_id = uuid4()
                stale_key = storage.build_artifact_key(
                    workspace_id=doc_row2.workspace_id,
                    document_id=doc_row2.id,
                    job_id=stale_job_id,
                    filename="stale.docx",
                )
                storage.put_object(
                    object_key=stale_key, content=custom_bytes, content_type=DOCX_CONTENT_TYPE
                )
                # Bind stale job to wrong template version while doc uses org_ver_id & completed
                s.add(
                    Job(
                        id=stale_job_id,
                        workspace_id=doc_row2.workspace_id,
                        document_id=doc_row2.id,
                        job_type="docx_render",
                        status="running",
                        workflow_key="docx_render_v1",
                        workflow_version="v1",
                        workflow_provider="python_worker",
                        idempotency_key=f"render:{stale_job_id}",
                        target_document_version_id=UUID(v2["id"]),
                        target_template_version_id=BUILTIN_NOTULEN_VERSION_ID,
                        expected_output_object_key=stale_key,
                    )
                )
                await s.commit()

            for stale_event in ("completed", "failed"):
                stale_body = json.dumps(
                    {
                        "job_id": str(stale_job_id),
                        "job_type": "docx_render",
                        "event_type": stale_event,
                        "output_object_key": stale_key if stale_event == "completed" else None,
                    }
                ).encode("utf-8")
                stale_res = await c.post(
                    "/api/v1/internal/workers/callback",
                    content=stale_body,
                    headers=_sign_callback_headers(stale_body, f"evt-stale-{uuid4()}"),
                )
                assert stale_res.status_code == 409
    finally:
        await engine.dispose()


async def test_download_and_generate_rbac_across_org_roles(tmp_path: Path) -> None:
    """Enforce Org Doc Policy: Editor downloads read-only (no generate); Member denied others."""
    engine, app, _, _ = _build_m8_app(
        tmp_path,
        db_name="m8_doc_rbac.sqlite",
        workflow_orchestrator_provider="python",
        worker_provider_mode="local",
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            owner_tok, _ = await _register_user(c, email="own-dl@example.com", name="Owner DL")
            owner_h = {"Authorization": f"Bearer {owner_tok}"}
            org_ws_resp = await c.post(
                "/api/v1/workspaces", json={"name": "Org DL Policy"}, headers=owner_h
            )
            org_ws = str(org_ws_resp.json()["data"]["id"])
            admin_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_ws,
                email="adm-dl@example.com",
                name="Admin DL",
                role="admin",
            )
            editor_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_ws,
                email="ed-dl@example.com",
                name="Editor DL",
                role="editor",
            )
            member_a_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_ws,
                email="ma-dl@example.com",
                name="Member A",
                role="member",
            )
            member_b_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_ws,
                email="mb-dl@example.com",
                name="Member B",
                role="member",
            )

            doc_id, _ = await _create_approved_meeting_doc(
                c, token=member_a_tok, workspace_id=org_ws
            )
            assert (
                await c.post(
                    f"/api/v1/documents/{doc_id}/generate",
                    headers={"Authorization": f"Bearer {member_a_tok}"},
                )
            ).status_code == 202
            await _dispatch_due_jobs(c)

            # Member B cannot download or generate Member A's doc
            mb_h = {"Authorization": f"Bearer {member_b_tok}"}
            mb_dl = await c.get(f"/api/v1/documents/{doc_id}/download", headers=mb_h)
            mb_gen = await c.post(f"/api/v1/documents/{doc_id}/generate", headers=mb_h)
            assert mb_dl.status_code == 403
            assert mb_gen.status_code == 403

            # Editor can download read-only (200), but cannot trigger generate (403)
            ed_h = {"Authorization": f"Bearer {editor_tok}"}
            ed_dl = await c.get(f"/api/v1/documents/{doc_id}/download", headers=ed_h)
            ed_gen = await c.post(f"/api/v1/documents/{doc_id}/generate", headers=ed_h)
            assert ed_dl.status_code == 200
            assert ed_gen.status_code == 403

            # Owner and Admin can both download and generate
            for high_tok in (owner_tok, admin_tok):
                high_h = {"Authorization": f"Bearer {high_tok}"}
                assert (
                    await c.get(f"/api/v1/documents/{doc_id}/download", headers=high_h)
                ).status_code == 200
                assert (
                    await c.post(f"/api/v1/documents/{doc_id}/generate", headers=high_h)
                ).status_code == 202
                await _dispatch_due_jobs(c)
    finally:
        await engine.dispose()


def _find_free_pg_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _create_pg_db(admin_url: str, db_name: str) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with eng.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    finally:
        await eng.dispose()


@pytest.fixture(scope="module")
def pg_m8_db_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Boot an ephemeral PostgreSQL 16 instance migrated to M8 Alembic head."""
    pg_bin = Path("/usr/lib/postgresql/16/bin")
    initdb_bin = pg_bin / "initdb"
    pg_ctl_bin = pg_bin / "pg_ctl"
    if not initdb_bin.exists() or not pg_ctl_bin.exists():
        pytest.skip("PostgreSQL 16 binaries not installed locally")

    pg_root = tmp_path_factory.mktemp("pg16_m8")
    pg_data = pg_root / "pgdata"
    pg_log = pg_root / "pg.log"
    port = _find_free_pg_port()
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
        db_url = f"postgresql+asyncpg://postgres@127.0.0.1:{port}/doc_saas_m8_test"
        asyncio.run(_create_pg_db(admin_url, "doc_saas_m8_test"))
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


async def test_postgres_m8_concurrency_and_on_delete_restrict(pg_m8_db_url: str) -> None:
    """Verify PostgreSQL 16 concurrent render callbacks & ON DELETE RESTRICT artifact protection."""
    settings = Settings(
        environment="test",
        database_url=pg_m8_db_url,
        internal_hmac_secret=INTERNAL_SECRET,
        jwt_secret_key="pg16-m8-jwt-secret-for-unit-tests-only-minimum-32-chars",
        workflow_orchestrator_provider="none",
        worker_provider_mode="local",
        gemini_provider_mode="deterministic",
        object_storage_mode="memory",
        cookie_secure=False,
        rate_limit_register_ip_max=100,
    )
    engine = create_engine(pg_m8_db_url)
    session_factory = create_session_factory(engine)
    storage = InMemoryObjectStorage()
    email_svc = StubEmailService()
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

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok, ws_id = await _register_user(c, email="pg-m8@example.com", name="PG M8")
            h = {"Authorization": f"Bearer {tok}"}

            # Create, review, and approve doc directly (workflow_orchestrator_provider="none")
            created_pg = await c.post(
                f"/api/v1/workspaces/{ws_id}/documents",
                json={"title": "Notulen PG16 Concurrency"},
                headers=h,
            )
            assert created_pg.status_code == 201
            doc_id = str(created_pg.json()["data"]["id"])
            patch_pg = await c.patch(
                f"/api/v1/documents/{doc_id}",
                json={
                    "structured_content": {
                        "meeting_title": "Rapat PG16",
                        "meeting_date": "2026-11-19",
                        "attendees": ["Sakti Arif"],
                        "agenda_items": ["Agenda Utama"],
                        "discussion_summary": "Pembahasan concurrency PostgreSQL 16.",
                        "opinions": [],
                        "proposals": [],
                        "decisions": [{"decision": "Disetujui"}],
                        "action_items": [],
                        "conflicts": [],
                        "field_statuses": {
                            "meeting_title": "user_provided",
                            "meeting_date": "user_provided",
                            "attendees": "user_provided",
                            "agenda_items": "user_provided",
                            "discussion_summary": "user_provided",
                        },
                        "provenance": [],
                    }
                },
                headers=h,
            )
            assert patch_pg.status_code == 200
            v_pg = patch_pg.json()["data"]["current_version"]
            assert (
                await c.post(
                    f"/api/v1/documents/{doc_id}/approve",
                    json={"version_id": v_pg["id"], "content_hash": v_pg["content_hash"]},
                    headers=h,
                )
            ).status_code == 200

            # Queue docx_render job (workflow_orchestrator_provider="none")
            g_res = await c.post(f"/api/v1/documents/{doc_id}/generate", headers=h)
            assert g_res.status_code == 202
            job_data = g_res.json()["data"]["job"]
            job_id = job_data["id"]

            # Put valid rendered bytes at expected_output_object_key
            async with session_factory() as s:
                job_row = await s.get(Job, UUID(job_id))
                assert job_row is not None and job_row.expected_output_object_key is not None
                out_key = job_row.expected_output_object_key
            valid_docx = _build_custom_docx_bytes(body_paragraphs=["Rendered PG16"])
            storage.put_object(
                object_key=out_key, content=valid_docx, content_type=DOCX_CONTENT_TYPE
            )

            # Fire two concurrent callbacks with different event_ids
            cb_body = json.dumps(
                {
                    "job_id": job_id,
                    "job_type": "docx_render",
                    "event_type": "completed",
                    "output_object_key": out_key,
                }
            ).encode("utf-8")
            r1, r2 = await asyncio.gather(
                c.post(
                    "/api/v1/internal/workers/callback",
                    content=cb_body,
                    headers=_sign_callback_headers(cb_body, f"pg-c1-{uuid4()}"),
                ),
                c.post(
                    "/api/v1/internal/workers/callback",
                    content=cb_body,
                    headers=_sign_callback_headers(cb_body, f"pg-c2-{uuid4()}"),
                ),
            )
            assert {r1.status_code, r2.status_code} == {200}
            statuses = {r1.json()["data"]["result_status"], r2.json()["data"]["result_status"]}
            assert statuses == {"processed", "ignored_duplicate"}

            # Verify exactly one DocumentArtifact and ON DELETE RESTRICT across all parent tables
            async with session_factory() as s:
                arts = (
                    await s.scalars(
                        select(DocumentArtifact).where(DocumentArtifact.document_id == UUID(doc_id))
                    )
                ).all()
                assert len(arts) == 1
                art = arts[0]

                for sql_stmt, params in [
                    ("DELETE FROM jobs WHERE id = :id", {"id": art.job_id}),
                    (
                        "DELETE FROM template_versions WHERE id = :id",
                        {"id": art.template_version_id},
                    ),
                    (
                        "DELETE FROM document_versions WHERE id = :id",
                        {"id": art.document_version_id},
                    ),
                    ("DELETE FROM documents WHERE id = :id", {"id": art.document_id}),
                    ("DELETE FROM workspaces WHERE id = :id", {"id": art.workspace_id}),
                ]:
                    with pytest.raises(IntegrityError):
                        async with s.begin_nested():
                            await s.execute(text(sql_stmt), params)
    finally:
        await engine.dispose()


async def _upload_and_create_custom_template(
    client: AsyncClient,
    *,
    token: str,
    workspace_id: str,
    name: str,
    body_paragraphs: list[str] | None = None,
    publish: bool = True,
) -> tuple[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    tpl_res = await client.post(
        f"/api/v1/workspaces/{workspace_id}/templates",
        json={"name": name, "description": f"Custom {name}"},
        headers=headers,
    )
    assert tpl_res.status_code == 201
    tpl_id = str(tpl_res.json()["data"]["id"])

    raw_docx = _build_custom_docx_bytes(
        body_paragraphs=body_paragraphs or ["{{meeting_title}} - {{meeting_date}} - {{organizer}}"]
    )
    intent_res = await client.post(
        "/api/v1/templates/upload-intents",
        json={
            "workspace_id": workspace_id,
            "filename": "custom.docx",
            "content_type": DOCX_CONTENT_TYPE,
            "size_bytes": len(raw_docx),
        },
        headers=headers,
    )
    assert intent_res.status_code == 200
    intent_data = intent_res.json()["data"]
    assert intent_data["method"] == "PUT"

    put_res = await client.put(
        intent_data["upload_url"],
        content=raw_docx,
        headers=intent_data["required_headers"],
    )
    assert put_res.status_code == 200

    ver_res = await client.post(
        f"/api/v1/templates/{tpl_id}/versions",
        json={"storage_object_key": intent_data["object_key"], "publish": publish},
        headers=headers,
    )
    assert ver_res.status_code == 201
    ver_id = str(ver_res.json()["data"]["id"])
    return tpl_id, ver_id


async def test_m8_08_contract_personal_org_template_403_vs_404_duplicate_key_and_env_alignment(
    tmp_path: Path,
) -> None:
    """Verify M8-08 contracts: personal vs org 403/404, dup key 409, and .env alignment."""
    if str(_WORKER_ROOT) not in sys.path:
        sys.path.insert(0, str(_WORKER_ROOT))
    WorkerSettings = importlib.import_module("worker_app.core.config").WorkerSettings

    # 1. Verify .env.example alignment with Settings and WorkerSettings
    backend_env_keys = {
        k.lower()
        for k in dotenv_values(_REPO_ROOT / "backend" / ".env.example")
        if k is not None
    }
    worker_env_keys = {
        k.lower()
        for k in dotenv_values(_REPO_ROOT / "worker" / ".env.example")
        if k is not None
    }
    assert backend_env_keys.issubset(set(Settings.model_fields.keys()))
    assert worker_env_keys.issubset(set(WorkerSettings.model_fields.keys()))
    assert not any("postgres" in k or "database" in k or "n8n" in k for k in worker_env_keys)

    engine, app, _, _ = _build_m8_app(tmp_path, db_name="m8_08_contract.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            tok_a, personal_a_id = await _register_user(
                c, email="m808-a@example.com", name="User A"
            )
            h_a = {"Authorization": f"Bearer {tok_a}"}
            org_a_res = await c.post(
                "/api/v1/workspaces",
                json={"name": "Org A Templates", "type": "organization"},
                headers=h_a,
            )
            assert org_a_res.status_code == 201
            org_a_id = str(org_a_res.json()["data"]["id"])

            tok_b, personal_b_id = await _register_user(
                c, email="m808-b@example.com", name="User B"
            )
            h_b = {"Authorization": f"Bearer {tok_b}"}
            org_b_res = await c.post(
                "/api/v1/workspaces",
                json={"name": "Org B Outsider", "type": "organization"},
                headers=h_b,
            )
            assert org_b_res.status_code == 201
            org_b_id = str(org_b_res.json()["data"]["id"])

            # Create published custom template in Org A and Org B
            tpl_a_id, tpl_a_ver_id = await _upload_and_create_custom_template(
                c, token=tok_a, workspace_id=org_a_id, name="Org A Resmi", publish=True
            )
            _, tpl_b_ver_id = await _upload_and_create_custom_template(
                c, token=tok_b, workspace_id=org_b_id, name="Org B Privat", publish=True
            )

            # Member of Org A using Org A template in Personal A workspace -> 403 FORBIDDEN
            res_own_org_in_personal = await c.post(
                f"/api/v1/workspaces/{personal_a_id}/documents",
                json={
                    "title": "Notulen Pribadi",
                    "selected_template_version_id": tpl_a_ver_id,
                },
                headers=h_a,
            )
            assert res_own_org_in_personal.status_code == 403
            assert res_own_org_in_personal.json()["error"]["code"] == "FORBIDDEN"

            # User A selecting outsider Org B template in Personal A -> 404 NOT_FOUND
            res_outsider_org = await c.post(
                f"/api/v1/workspaces/{personal_a_id}/documents",
                json={
                    "title": "Notulen Lintas Tenant",
                    "selected_template_version_id": tpl_b_ver_id,
                },
                headers=h_a,
            )
            assert res_outsider_org.status_code == 404
            assert res_outsider_org.json()["error"]["code"] == "NOT_FOUND"

            # Upload-intent doc check: method == PUT
            doc_intent = await c.post(
                f"/api/v1/workspaces/{personal_b_id}/documents",
                json={"title": "Check Upload Method"},
                headers=h_b,
            )
            assert doc_intent.status_code == 201
            doc_b_id = str(doc_intent.json()["data"]["id"])
            up_res = await c.post(
                f"/api/v1/workspaces/{personal_b_id}/documents/{doc_b_id}/sources/upload-intents",
                json={
                    "filename": "notes.txt",
                    "content_type": "text/plain",
                    "size_bytes": 128,
                },
                headers=h_b,
            )
            assert up_res.status_code == 201
            assert up_res.json()["data"]["method"] == "PUT"

            # Duplicate storage_object_key on create_version -> 409 CONFLICT
            draft_tpl_res = await c.post(
                f"/api/v1/workspaces/{org_a_id}/templates",
                json={"name": "Template Duplicate Key Check"},
                headers=h_a,
            )
            assert draft_tpl_res.status_code == 201
            draft_tpl_id = str(draft_tpl_res.json()["data"]["id"])
            # Premature activation before any published version -> 409 CONFLICT
            act_fail = await c.patch(
                f"/api/v1/templates/{draft_tpl_id}",
                json={"status": "active"},
                headers=h_a,
            )
            assert act_fail.status_code == 409

            async with create_session_factory(engine)() as check_s:
                ver_a = await check_s.get(TemplateVersion, UUID(tpl_a_ver_id))
                assert ver_a is not None
                existing_key = ver_a.storage_object_key
            dup_key_res = await c.post(
                f"/api/v1/templates/{draft_tpl_id}/versions",
                json={"storage_object_key": existing_key, "publish": True},
                headers=h_a,
            )
            assert dup_key_res.status_code == 409
            assert dup_key_res.json()["error"]["code"] == "CONFLICT"
            _ = tpl_a_id
    finally:
        await engine.dispose()


async def test_m8_07_postgresql16_comprehensive_concurrency_matrix(pg_m8_db_url: str) -> None:
    """Exercise real PG16 concurrency & locking across templates, generate, callbacks & roles."""
    settings = Settings(
        environment="test",
        database_url=pg_m8_db_url,
        internal_hmac_secret=INTERNAL_SECRET,
        jwt_secret_key="pg16-m807-jwt-secret-for-unit-tests-only-min-32-chars",
        workflow_orchestrator_provider="none",
        worker_provider_mode="local",
        gemini_provider_mode="deterministic",
        object_storage_mode="memory",
        cookie_secure=False,
        rate_limit_register_ip_max=100,
    )
    engine = create_engine(pg_m8_db_url)
    session_factory = create_session_factory(engine)
    storage = InMemoryObjectStorage()
    email_svc = StubEmailService()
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

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            owner_tok, _ = await _register_user(c, email="pg07-owner@example.com", name="Owner 07")
            h_owner = {"Authorization": f"Bearer {owner_tok}"}
            org_res = await c.post(
                "/api/v1/workspaces",
                json={"name": "Org PG16 Concurrency", "type": "organization"},
                headers=h_owner,
            )
            assert org_res.status_code == 201
            org_id = str(org_res.json()["data"]["id"])

            editor_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_id,
                email="pg07-editor@example.com",
                name="Editor 07",
                role="editor",
            )
            h_editor = {"Authorization": f"Bearer {editor_tok}"}

            # A. Concurrent Template Version Creation (distinct, duplicate key & publish races)
            tpl_res = await c.post(
                f"/api/v1/workspaces/{org_id}/templates",
                json={"name": "Template Race PG16"},
                headers=h_owner,
            )
            assert tpl_res.status_code == 201
            tpl_id = str(tpl_res.json()["data"]["id"])

            docx_bytes = _build_custom_docx_bytes(
                body_paragraphs=["{{meeting_title}} :: {{meeting_date}} :: {{chairperson}}"]
            )
            intents = []
            for _ in range(3):
                ir = await c.post(
                    "/api/v1/templates/upload-intents",
                    json={
                        "workspace_id": org_id,
                        "filename": "race.docx",
                        "content_type": DOCX_CONTENT_TYPE,
                        "size_bytes": len(docx_bytes),
                    },
                    headers=h_owner,
                )
                assert ir.status_code == 200
                id_data = ir.json()["data"]
                pr = await c.put(
                    id_data["upload_url"],
                    content=docx_bytes,
                    headers=id_data["required_headers"],
                )
                assert pr.status_code == 200
                intents.append(id_data["object_key"])

            # A1: Concurrent distinct versions -> serialize cleanly onto version 1 and 2
            vr1, vr2 = await asyncio.gather(
                c.post(
                    f"/api/v1/templates/{tpl_id}/versions",
                    json={"storage_object_key": intents[0], "publish": False},
                    headers=h_owner,
                ),
                c.post(
                    f"/api/v1/templates/{tpl_id}/versions",
                    json={"storage_object_key": intents[1], "publish": False},
                    headers=h_owner,
                ),
            )
            assert vr1.status_code == 201 and vr2.status_code == 201
            ver_nums = {
                vr1.json()["data"]["version_number"],
                vr2.json()["data"]["version_number"],
            }
            assert ver_nums == {1, 2}
            draft_ver_id = str(vr1.json()["data"]["id"])

            # A2: Concurrent duplicate object_key race -> one 201, one 409 CONFLICT
            dup_a, dup_b = await asyncio.gather(
                c.post(
                    f"/api/v1/templates/{tpl_id}/versions",
                    json={"storage_object_key": intents[2], "publish": False},
                    headers=h_owner,
                ),
                c.post(
                    f"/api/v1/templates/{tpl_id}/versions",
                    json={"storage_object_key": intents[2], "publish": False},
                    headers=h_owner,
                ),
            )
            assert {dup_a.status_code, dup_b.status_code} == {201, 409}

            # A3: Concurrent mapping + publish race on same draft version -> 200 & 409 immutable
            pub_a, pub_b = await asyncio.gather(
                c.patch(
                    f"/api/v1/templates/{tpl_id}/mapping",
                    json={
                        "template_version_id": draft_ver_id,
                        "mapping": {"meeting_title": "meeting_title", "chairperson": "chairperson"},
                        "publish": True,
                    },
                    headers=h_owner,
                ),
                c.patch(
                    f"/api/v1/templates/{tpl_id}/mapping",
                    json={
                        "template_version_id": draft_ver_id,
                        "mapping": {"meeting_title": "meeting_title", "chairperson": "organizer"},
                        "publish": True,
                    },
                    headers=h_owner,
                ),
            )
            assert {pub_a.status_code, pub_b.status_code} == {200, 409}

            # Create and approve a document in Org PG16 directly (orchestrator="none")
            doc_create = await c.post(
                f"/api/v1/workspaces/{org_id}/documents",
                json={
                    "title": "Notulen Concurrency PG16",
                    "selected_template_version_id": draft_ver_id,
                },
                headers=h_editor,
            )
            assert doc_create.status_code == 201
            doc_id = str(doc_create.json()["data"]["id"])
            doc_patch = await c.patch(
                f"/api/v1/documents/{doc_id}",
                json={
                    "structured_content": {
                        "meeting_title": "Rapat PG16 Matrix",
                        "meeting_date": "2026-11-23",
                        "organizer": "Divisi PG16",
                        "chairperson": "Editor PG16",
                        "attendees": ["Editor PG16", "Owner PG16"],
                        "agenda_items": ["Concurrency Test Matrix"],
                        "discussion_summary": "Pembahasan awal race condition PG16.",
                        "opinions": [],
                        "proposals": [],
                        "decisions": [{"decision": "Disetujui"}],
                        "action_items": [],
                        "conflicts": [],
                        "field_statuses": {
                            "meeting_title": "user_provided",
                            "meeting_date": "user_provided",
                            "attendees": "user_provided",
                            "agenda_items": "user_provided",
                            "discussion_summary": "user_provided",
                        },
                        "provenance": [],
                    }
                },
                headers=h_editor,
            )
            assert doc_patch.status_code == 200
            v_cur = doc_patch.json()["data"]["current_version"]
            doc_app = await c.post(
                f"/api/v1/documents/{doc_id}/approve",
                json={"version_id": v_cur["id"], "content_hash": v_cur["content_hash"]},
                headers=h_editor,
            )
            assert doc_app.status_code == 200

            # B. Concurrent POST /generate races (same idempotency key & distinct keys)
            same_key = f"pg16-same-{uuid4()}"
            g_same_1, g_same_2 = await asyncio.gather(
                c.post(
                    f"/api/v1/documents/{doc_id}/generate",
                    headers={**h_editor, "Idempotency-Key": same_key},
                ),
                c.post(
                    f"/api/v1/documents/{doc_id}/generate",
                    headers={**h_editor, "Idempotency-Key": same_key},
                ),
            )
            assert g_same_1.status_code == 202 and g_same_2.status_code == 202
            job_id_1 = g_same_1.json()["data"]["job"]["id"]
            assert g_same_2.json()["data"]["job"]["id"] == job_id_1

            # Distinct idempotency key while job is active coalesces onto same active job
            g_diff = await c.post(
                f"/api/v1/documents/{doc_id}/generate",
                headers={**h_editor, "Idempotency-Key": f"pg16-diff-{uuid4()}"},
            )
            assert g_diff.status_code == 202
            assert g_diff.json()["data"]["job"]["id"] == job_id_1
            async with session_factory() as s:
                active_render_jobs = (
                    await s.scalars(
                        select(Job).where(
                            Job.document_id == UUID(doc_id),
                            Job.job_type == "docx_render",
                        )
                    )
                ).all()
                assert len(active_render_jobs) == 1

            # C1. Concurrent Template Switch PATCH vs In-Flight Render Completed Callback
            async with session_factory() as s:
                j1 = await s.get(Job, UUID(job_id_1))
                assert j1 is not None and j1.expected_output_object_key is not None
                out_key_1 = j1.expected_output_object_key
            storage.put_object(
                object_key=out_key_1,
                content=_build_custom_docx_bytes(body_paragraphs=["Rendered v1 custom"]),
                content_type=DOCX_CONTENT_TYPE,
            )
            cb_body_1 = json.dumps(
                {
                    "job_id": job_id_1,
                    "job_type": "docx_render",
                    "event_type": "completed",
                    "output_object_key": out_key_1,
                }
            ).encode("utf-8")

            # Deterministic PG16 lock barrier: holder locks Document row while requests wait
            lock_acquired = asyncio.Event()
            release_lock = asyncio.Event()

            async def hold_doc_lock_briefly() -> None:
                async with session_factory() as lock_s:
                    locked_d = await lock_s.scalar(
                        select(Document)
                        .where(Document.id == UUID(doc_id))
                        .with_for_update()
                    )
                    assert locked_d is not None
                    lock_acquired.set()
                    await release_lock.wait()
                    await lock_s.rollback()

            holder_task = asyncio.create_task(hold_doc_lock_briefly())
            await lock_acquired.wait()

            patch_switch_task = asyncio.create_task(
                c.patch(
                    f"/api/v1/documents/{doc_id}",
                    json={"selected_template_version_id": str(BUILTIN_NOTULEN_VERSION_ID)},
                    headers=h_editor,
                )
            )
            cb_task = asyncio.create_task(
                c.post(
                    "/api/v1/internal/workers/callback",
                    content=cb_body_1,
                    headers=_sign_callback_headers(cb_body_1, f"pg07-cb1-{uuid4()}"),
                )
            )
            await asyncio.sleep(0.05)
            release_lock.set()
            await holder_task
            sw_res, cb_res_1 = await asyncio.gather(patch_switch_task, cb_task)

            assert cb_res_1.status_code == 200
            assert sw_res.status_code in (200, 409)
            if sw_res.status_code == 200:
                # Callback completed first -> PATCH switched template, invalidated download
                assert sw_res.json()["data"]["status"] == "approved"
                dl_after_sw = await c.get(f"/api/v1/documents/{doc_id}/download", headers=h_editor)
                assert dl_after_sw.status_code == 409
                assert dl_after_sw.json()["error"]["code"] == "ARTIFACT_NOT_ELIGIBLE"
            else:
                # PATCH ran while rendering -> 409; callback finished and completed artifact
                assert sw_res.json()["error"]["code"] == "CONFLICT"
                sw_after = await c.patch(
                    f"/api/v1/documents/{doc_id}",
                    json={"selected_template_version_id": str(BUILTIN_NOTULEN_VERSION_ID)},
                    headers=h_editor,
                )
                assert sw_after.status_code == 200
                assert sw_after.json()["data"]["status"] == "approved"

            # Reusing same_key after template switched to built-in -> 409 IDEMPOTENCY_CONFLICT
            g_conflict = await c.post(
                f"/api/v1/documents/{doc_id}/generate",
                headers={**h_editor, "Idempotency-Key": same_key},
            )
            assert g_conflict.status_code == 409
            assert g_conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

            # C2. Concurrent Content Edit PATCH vs In-Flight Render Completed Callback
            g2_res = await c.post(
                f"/api/v1/documents/{doc_id}/generate",
                headers={**h_editor, "Idempotency-Key": f"pg16-g2-{uuid4()}"},
            )
            assert g2_res.status_code == 202
            job_id_2 = g2_res.json()["data"]["job"]["id"]
            async with session_factory() as s:
                j2 = await s.get(Job, UUID(job_id_2))
                assert j2 is not None and j2.expected_output_object_key is not None
                out_key_2 = j2.expected_output_object_key
            storage.put_object(
                object_key=out_key_2,
                content=_build_custom_docx_bytes(body_paragraphs=["Rendered builtin v1"]),
                content_type=DOCX_CONTENT_TYPE,
            )
            cb_body_2 = json.dumps(
                {
                    "job_id": job_id_2,
                    "job_type": "docx_render",
                    "event_type": "completed",
                    "output_object_key": out_key_2,
                }
            ).encode("utf-8")

            doc_now = (await c.get(f"/api/v1/documents/{doc_id}", headers=h_editor)).json()["data"]
            edited_content = dict(doc_now["current_version"]["structured_content"])
            edited_content["discussion_summary"] = "Pembaruan isi rapat saat concurrency PG16."

            edit_res, cb_res_2 = await asyncio.gather(
                c.patch(
                    f"/api/v1/documents/{doc_id}",
                    json={
                        "structured_content": edited_content,
                        "expected_version_id": doc_now["current_version"]["id"],
                        "expected_content_hash": doc_now["current_version"]["content_hash"],
                    },
                    headers=h_editor,
                ),
                c.post(
                    "/api/v1/internal/workers/callback",
                    content=cb_body_2,
                    headers=_sign_callback_headers(cb_body_2, f"pg07-cb2-{uuid4()}"),
                ),
            )
            assert cb_res_2.status_code == 200
            assert edit_res.status_code in (200, 409)
            if edit_res.status_code == 200:
                assert edit_res.json()["data"]["status"] == "review_required"
                assert edit_res.json()["data"]["approved_version_id"] is None
                dl_after_edit = await c.get(
                    f"/api/v1/documents/{doc_id}/download", headers=h_editor
                )
                assert dl_after_edit.status_code == 409
                assert dl_after_edit.json()["error"]["code"] == "ARTIFACT_NOT_ELIGIBLE"

            # Verify zero credits deducted across all render retries / switches / races
            async with session_factory() as s:
                ledger_rows = (
                    await s.scalars(
                        select(CreditTransaction).where(
                            CreditTransaction.workspace_id == UUID(org_id),
                            CreditTransaction.transaction_type.in_(["commit", "release"]),
                        )
                    )
                ).all()
                assert len(ledger_rows) == 0
                reservations = (
                    await s.scalars(
                        select(CreditReservation).where(
                            CreditReservation.workspace_id == UUID(org_id)
                        )
                    )
                ).all()
                assert len(reservations) == 0

            # D. Concurrent Workspace Membership Role Downgrade & Revocation vs Document Operations
            admin_tok = await _add_org_member(
                c,
                app=app,
                owner_token=owner_tok,
                org_ws_id=org_id,
                email="pg07-admin@example.com",
                name="Admin 07",
                role="admin",
            )
            h_admin = {"Authorization": f"Bearer {admin_tok}"}

            # Hold PG16 row locks on Document + WorkspaceMember rows so concurrent API requests
            # deterministically block on Document FOR UPDATE before authorization resolves.
            role_locked = asyncio.Event()
            role_release = asyncio.Event()

            async def downgrade_and_revoke_with_locks() -> None:
                async with session_factory() as role_s:
                    locked_doc = await role_s.scalar(
                        select(Document).where(Document.id == UUID(doc_id)).with_for_update()
                    )
                    assert locked_doc is not None
                    members = (
                        await role_s.scalars(
                            select(WorkspaceMember)
                            .where(
                                WorkspaceMember.workspace_id == UUID(org_id),
                                WorkspaceMember.role.in_(["admin", "editor"]),
                            )
                            .with_for_update()
                        )
                    ).all()
                    assert len(members) == 2
                    for m in members:
                        if m.role == "admin":
                            # Downgrade admin -> member (no longer allowed to edit editor-owned doc)
                            m.role = "member"
                        elif m.role == "editor":
                            # Revoke editor membership while request is waiting
                            m.status = "removed"
                    role_locked.set()
                    await role_release.wait()
                    await role_s.commit()

            revoker = asyncio.create_task(downgrade_and_revoke_with_locks())
            await role_locked.wait()

            downgraded_edit_req = asyncio.create_task(
                c.patch(
                    f"/api/v1/documents/{doc_id}",
                    json={"title": "Blocked After Admin Downgrade"},
                    headers=h_admin,
                )
            )
            revoked_gen_req = asyncio.create_task(
                c.post(
                    f"/api/v1/documents/{doc_id}/generate",
                    headers=h_editor,
                )
            )
            await asyncio.sleep(0.05)
            role_release.set()
            await revoker
            downgraded_res, revoked_res = await asyncio.gather(
                downgraded_edit_req, revoked_gen_req
            )
            assert downgraded_res.status_code == 403
            assert downgraded_res.json()["error"]["code"] == "FORBIDDEN"
            assert revoked_res.status_code == 403
            assert revoked_res.json()["error"]["code"] == "FORBIDDEN"
    finally:
        await engine.dispose()
