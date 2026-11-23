"""Security tests for LocalDiskObjectStorage, InMemoryObjectStorage, signed URLs & config."""

import contextlib
import os
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api.v1.deps import get_object_storage
from app.core.config import Settings
from app.core.errors import AppError
from app.main import create_app
from app.services.storage import (
    InMemoryObjectStorage,
    LocalDiskObjectStorage,
)


def test_local_disk_storage_crud_metadata_and_idempotent_delete(tmp_path: Path) -> None:
    """LocalDiskObjectStorage supports put, exists, metadata, get, and idempotent delete."""
    storage_root = tmp_path / "objstore"
    storage = LocalDiskObjectStorage(storage_root)

    ws_id = uuid4()
    doc_id = uuid4()
    job_id = uuid4()
    key = storage.build_artifact_key(
        workspace_id=ws_id,
        document_id=doc_id,
        job_id=job_id,
        filename="Notulen Rapat.docx",
    )
    storage.verify_artifact_key(
        object_key=key,
        workspace_id=ws_id,
        document_id=doc_id,
        job_id=job_id,
    )

    assert storage.object_exists(object_key=key) is False
    assert storage.get_object_metadata(object_key=key) is None
    assert storage.get_object(object_key=key) is None

    payload = b"PK\x03\x04dummy-docx-content"
    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    stored = storage.put_object(object_key=key, content=payload, content_type=mime)
    assert stored.size_bytes == len(payload)

    assert storage.object_exists(object_key=key) is True
    meta = storage.get_object_metadata(object_key=key)
    assert meta is not None
    assert meta.content_type == mime
    assert meta.size_bytes == len(payload)
    assert meta.content_hash == stored.content_hash

    fetched = storage.get_object(object_key=key)
    assert fetched is not None
    assert fetched.content == payload

    assert storage.delete_object(object_key=key) is True
    assert storage.object_exists(object_key=key) is False
    assert storage.delete_object(object_key=key) is False


def test_local_disk_storage_rejects_traversal_reserved_suffixes_and_symlinks(
    tmp_path: Path,
) -> None:
    """Reject path traversal, reserved internal suffixes, and symlinks across all components."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret_file = outside_dir / "secret.txt"
    secret_file.write_bytes(b"TOP_SECRET")

    # 1. Symlink root directory rejected
    symlink_root = tmp_path / "sym_root"
    symlink_root.symlink_to(outside_dir)
    with pytest.raises(AppError):
        LocalDiskObjectStorage(symlink_root)

    real_root = tmp_path / "real_root"
    storage = LocalDiskObjectStorage(real_root)

    # 2. Traversal & malformed key strings rejected on all operations
    bad_keys = [
        "../secret.txt",
        "/etc/passwd",
        "workspaces/a/../../secret.txt",
        "workspaces\\evil\\a.docx",
        "workspaces/a//b.docx",
        "workspaces/a/file.docx.meta.json",
        "workspaces/a/file.tmp",
        "workspaces/a/bad\x00.docx",
    ]
    for bad_key in bad_keys:
        with pytest.raises(AppError):
            storage.put_object(object_key=bad_key, content=b"x", content_type="text/plain")
        with pytest.raises(AppError):
            storage.get_object(object_key=bad_key)
        with pytest.raises(AppError):
            storage.get_object_metadata(object_key=bad_key)
        with pytest.raises(AppError):
            storage.object_exists(object_key=bad_key)
        with pytest.raises(AppError):
            storage.delete_object(object_key=bad_key)

    # 3. Symlink as intermediate directory rejected
    sym_parent = real_root / "workspaces"
    sym_parent.mkdir(parents=True)
    (sym_parent / "evil_ws").symlink_to(outside_dir)
    via_dir_sym = "workspaces/evil_ws/secret.txt"
    with pytest.raises(AppError):
        storage.get_object(object_key=via_dir_sym)
    with pytest.raises(AppError):
        storage.put_object(object_key=via_dir_sym, content=b"overwrite", content_type="text/plain")
    with pytest.raises(AppError):
        storage.object_exists(object_key=via_dir_sym)
    with pytest.raises(AppError):
        storage.delete_object(object_key=via_dir_sym)
    assert secret_file.read_bytes() == b"TOP_SECRET"

    # 4. Symlink as leaf file rejected without reading, overwriting, or unlinking target
    leaf_dir = real_root / "workspaces" / "ws1"
    leaf_dir.mkdir(parents=True)
    (leaf_dir / "leak.txt").symlink_to(secret_file)
    via_leaf_sym = "workspaces/ws1/leak.txt"
    with pytest.raises(AppError):
        storage.get_object(object_key=via_leaf_sym)
    with pytest.raises(AppError):
        storage.put_object(object_key=via_leaf_sym, content=b"overwrite", content_type="text/plain")
    with pytest.raises(AppError):
        storage.object_exists(object_key=via_leaf_sym)
    with pytest.raises(AppError):
        storage.delete_object(object_key=via_leaf_sym)
    assert secret_file.read_bytes() == b"TOP_SECRET"


def test_storage_fails_closed_when_posix_dir_fd_primitives_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """LocalDiskObjectStorage refuses to initialize if O_NOFOLLOW or dir_fd is unavailable."""
    monkeypatch.delattr("os.O_NOFOLLOW", raising=False)
    with pytest.raises(RuntimeError):
        LocalDiskObjectStorage(tmp_path / "fail_closed")


async def test_local_signed_upload_download_endpoints_and_prod_isolation(
    tmp_path: Path,
) -> None:
    """Local signed endpoints enforce HMAC/expiry/MIME/size and are 404 in production."""
    local_dir = tmp_path / "local_store"
    settings = Settings(
        environment="local",
        object_storage_mode="local",
        object_storage_local_dir=str(local_dir),
        internal_hmac_secret="local-storage-hmac-secret-minimum-32-chars",
        jwt_secret_key="local-storage-jwt-secret-minimum-32-chars!",
    )
    app = create_app(settings)
    storage = LocalDiskObjectStorage(local_dir)
    ws_id = uuid4()
    key = storage.build_template_key(workspace_id=ws_id, filename="notulen.docx")
    content = b"PK\x03\x04valid-docx-template"
    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    intent = storage.create_upload_intent(
        object_key=key,
        content_type=mime,
        size_bytes=len(content),
        signing_secret=settings.internal_hmac_secret,
        endpoint_base_url=settings.get_storage_endpoint_base_url(),
        ttl_seconds=120,
    )
    dl = storage.create_download_url(
        object_key=key,
        filename="Notulen Uji.docx",
        content_type=mime,
        signing_secret=settings.internal_hmac_secret,
        endpoint_base_url=settings.get_storage_endpoint_base_url(),
        ttl_seconds=120,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost:8000",
    ) as ac:
        up_path = f"{urlparse(intent.upload_url).path}?{urlparse(intent.upload_url).query}"
        # Wrong MIME rejected (403 signature mismatch)
        bad_mime = await ac.put(up_path, content=content, headers={"Content-Type": "text/plain"})
        assert bad_mime.status_code == 403

        # Tampered sig rejected (403)
        tampered_q = parse_qs(urlparse(intent.upload_url).query)
        bad_sig_path = (
            f"{urlparse(intent.upload_url).path}?key={key}&expires={tampered_q['expires'][0]}"
            f"&sig={'0' * 64}"
        )
        bad_sig = await ac.put(bad_sig_path, content=content, headers={"Content-Type": mime})
        assert bad_sig.status_code == 403

        # Valid upload succeeds
        ok_up = await ac.put(up_path, content=content, headers={"Content-Type": mime})
        assert ok_up.status_code == 200
        assert storage.object_exists(object_key=key) is True

        # Expired download rejected
        expired_dl = storage.create_download_url(
            object_key=key,
            filename="Notulen Uji.docx",
            content_type=mime,
            signing_secret=settings.internal_hmac_secret,
            endpoint_base_url=settings.get_storage_endpoint_base_url(),
            ttl_seconds=-10,
        )
        exp_path = (
            f"{urlparse(expired_dl.download_url).path}?{urlparse(expired_dl.download_url).query}"
        )
        assert (await ac.get(exp_path)).status_code == 403

        # Valid signed download succeeds with attachment disposition & nosniff
        dl_path = f"{urlparse(dl.download_url).path}?{urlparse(dl.download_url).query}"
        ok_dl = await ac.get(dl_path)
        assert ok_dl.status_code == 200
        assert ok_dl.content == content
        assert "attachment;" in ok_dl.headers.get("content-disposition", "")
        assert ok_dl.headers.get("x-content-type-options") == "nosniff"

    # Production isolation checks
    for bad_mode in ("local", "memory"):
        with pytest.raises(ValidationError):
            Settings(
                environment="production",
                database_url="postgresql+asyncpg://u:p@db.internal:5432/prod_db",
                internal_hmac_secret="prod-hmac-key-9d8f7e6c5b4a32109876543210fedcba",
                jwt_secret_key="prod-jwt-key-9d8f7e6c5b4a32109876543210fedcba",
                object_storage_mode=bad_mode,
            )

    prod_settings = Settings(
        environment="production",
        database_url="postgresql+asyncpg://u:p@db.internal:5432/prod_db",
        internal_hmac_secret="prod-hmac-key-9d8f7e6c5b4a32109876543210fedcba",
        jwt_secret_key="prod-jwt-key-9d8f7e6c5b4a32109876543210fedcba",
        object_storage_mode="r2",
    )
    prod_app = create_app(prod_settings)
    async with AsyncClient(
        transport=ASGITransport(app=prod_app), base_url="http://prod.internal"
    ) as pac:
        res_dl = await pac.get(dl_path)
        assert res_dl.status_code == 404
        res_up = await pac.put(up_path, content=content, headers={"Content-Type": mime})
        assert res_up.status_code == 404

    mem = InMemoryObjectStorage()
    tkey = mem.build_template_key(workspace_id=ws_id, filename="a.docx")
    assert mem.object_exists(object_key=tkey) is False
    mem.put_object(object_key=tkey, content=b"abc", content_type="application/octet-stream")
    assert mem.get_object_metadata(object_key=tkey) is not None
    assert mem.delete_object(object_key=tkey) is True


def test_local_disk_storage_blocks_ancestor_symlink_at_init_and_post_init_swap(
    tmp_path: Path,
) -> None:
    """Reject symlinked ancestor directories at init and stay descriptor-pinned after swaps."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_leaf = outside_dir / "workspaces" / "ws1" / "secret.txt"
    outside_leaf.parent.mkdir(parents=True)
    outside_leaf.write_bytes(b"OUTSIDE_SECRET")

    # 1. Symlinked ancestor directory above non-existent child root rejected at init & startup
    ancestor_sym = tmp_path / "ancestor_sym"
    ancestor_sym.symlink_to(outside_dir)
    with pytest.raises(AppError):
        LocalDiskObjectStorage(ancestor_sym / "nested_root" / "store")
    with pytest.raises(AppError):
        create_app(
            Settings(
                environment="local",
                object_storage_mode="local",
                object_storage_local_dir=str(ancestor_sym / "app_root"),
            )
        )

    # 2. Post-init ancestor symlink replacement cannot redirect descriptor-anchored ops
    parent_dir = tmp_path / "mutable_ancestor"
    parent_dir.mkdir()
    root_dir = parent_dir / "store"
    storage = LocalDiskObjectStorage(root_dir)
    key = "workspaces/ws1/secret.txt"
    storage.put_object(object_key=key, content=b"LEGIT_PRIVATE_DATA", content_type="text/plain")

    moved_ancestor = tmp_path / "moved_ancestor"
    parent_dir.rename(moved_ancestor)
    parent_dir.symlink_to(outside_dir)

    # Operations still hit the original anchored descriptor, never outside_dir
    assert storage.object_exists(object_key=key) is True
    fetched = storage.get_object(object_key=key)
    assert fetched is not None
    assert fetched.content == b"LEGIT_PRIVATE_DATA"
    meta = storage.get_object_metadata(object_key=key)
    assert meta is not None
    assert meta.size_bytes == len(b"LEGIT_PRIVATE_DATA")
    assert storage.delete_object(object_key=key) is True
    assert outside_leaf.read_bytes() == b"OUTSIDE_SECRET"

    storage.close()
    assert storage.is_closed is True
    with pytest.raises(RuntimeError):
        storage.object_exists(object_key=key)


def test_local_disk_storage_deterministic_toctou_hooks(tmp_path: Path) -> None:
    """Use deterministic race hooks to prove TOCTOU swaps at init/mkdir/write/read/delete fail."""
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret_file = outside_dir / "secret.txt"
    secret_file.write_bytes(b"DO_NOT_TOUCH")

    # 1. Root component swapped right after mkdir during init
    race_root = tmp_path / "race_root"

    def _swap_root_after_mkdir(stage: str) -> None:
        if stage == "root_after_mkdir:race_root":
            race_root.rmdir()
            race_root.symlink_to(outside_dir)

    with pytest.raises(AppError):
        LocalDiskObjectStorage(race_root, _race_hook=_swap_root_after_mkdir)

    # 2. Parent subdir swapped right after mkdir during put_object
    base_root = tmp_path / "race_ops"
    base_root.mkdir()
    ws_dir = base_root / "workspaces"

    def _swap_parent_after_mkdir(stage: str) -> None:
        if stage == "parent_after_mkdir:workspaces" and ws_dir.exists() and not ws_dir.is_symlink():
            ws_dir.rmdir()
            ws_dir.symlink_to(outside_dir)

    storage_parent_race = LocalDiskObjectStorage(base_root, _race_hook=_swap_parent_after_mkdir)
    with pytest.raises(AppError):
        storage_parent_race.put_object(
            object_key="workspaces/secret.txt", content=b"HIJACK", content_type="text/plain"
        )
    assert secret_file.read_bytes() == b"DO_NOT_TOUCH"
    storage_parent_race.close()

    # 3. Leaf swapped to symlink right before atomic os.replace; no temp file left behind
    ops_root = tmp_path / "leaf_race_store"
    key = "workspaces/ws1/item.txt"
    leaf_path = ops_root / "workspaces" / "ws1" / "item.txt"

    def _swap_leaf_before_replace(stage: str) -> None:
        if stage == "write_before_replace":
            leaf_path.unlink()
            leaf_path.symlink_to(secret_file)

    storage_write_race = LocalDiskObjectStorage(ops_root, _race_hook=_swap_leaf_before_replace)
    # Seed initial file safely before triggering hook
    storage_nohook = LocalDiskObjectStorage(ops_root)
    storage_nohook.put_object(object_key=key, content=b"INITIAL", content_type="text/plain")
    with pytest.raises(AppError):
        storage_write_race.put_object(
            object_key=key, content=b"OVERWRITE", content_type="text/plain"
        )
    assert secret_file.read_bytes() == b"DO_NOT_TOUCH"
    assert not list((ops_root / "workspaces" / "ws1").glob("*.tmp"))
    storage_write_race.close()

    # 4. Leaf swapped to FIFO / symlink right before read
    leaf_path.unlink()
    storage_nohook.put_object(object_key=key, content=b"INITIAL", content_type="text/plain")

    def _swap_leaf_before_read(stage: str) -> None:
        if stage == "read_before_open_leaf":
            leaf_path.unlink()
            os.mkfifo(leaf_path)

    storage_read_race = LocalDiskObjectStorage(ops_root, _race_hook=_swap_leaf_before_read)
    with pytest.raises(AppError):
        storage_read_race.get_object(object_key=key)
    storage_read_race.close()

    # 5. Leaf swapped right before unlink (different inode or symlink) refuses unlink
    leaf_path.unlink()
    storage_nohook.put_object(object_key=key, content=b"ORIGINAL", content_type="text/plain")

    def _swap_leaf_before_unlink(stage: str) -> None:
        if stage == "delete_before_unlink":
            leaf_path.unlink()
            leaf_path.write_bytes(b"NEW_CONCURRENT_FILE")

    storage_del_race = LocalDiskObjectStorage(ops_root, _race_hook=_swap_leaf_before_unlink)
    with pytest.raises(AppError):
        storage_del_race.delete_object(object_key=key)
    assert leaf_path.read_bytes() == b"NEW_CONCURRENT_FILE"
    storage_del_race.close()
    storage_nohook.close()


def test_local_disk_storage_rejects_unexpected_file_types_and_key_edge_cases(
    tmp_path: Path,
) -> None:
    """Fail closed on FIFOs, directories, symlinked sidecars, dotfiles & control chars."""
    root = tmp_path / "types_store"
    storage = LocalDiskObjectStorage(root)
    outside_meta = tmp_path / "outside_meta.json"
    outside_meta.write_text('{"secret":"leak"}', encoding="utf-8")

    # Bad keys beyond basics (control chars, leading dot, depth > 10, >180 char segment)
    bad_keys = [
        "workspaces/a/file\n.docx",
        "workspaces/a/file\x7f.docx",
        "workspaces/.hidden/file.docx",
        "workspaces/ws1/.secret.docx",
        "workspaces/dir.tmp/file.docx",
        "workspaces/dir.meta.json/file.docx",
        "workspaces/" + ("a" * 181),
        "/".join(f"s{i}" for i in range(11)),
        "a" * 513,
    ]
    for k in bad_keys:
        with pytest.raises(AppError):
            storage.put_object(object_key=k, content=b"x", content_type="text/plain")
        with pytest.raises(AppError):
            storage.get_object(object_key=k)

    # Unexpected FIFO and directory at leaf path must fail closed immediately (no FIFO hang)
    base_dir = root / "workspaces" / "ws1"
    base_dir.mkdir(parents=True)
    os.mkfifo(base_dir / "pipe.docx")
    (base_dir / "dir_leaf.docx").mkdir()
    for bad_target in ("workspaces/ws1/pipe.docx", "workspaces/ws1/dir_leaf.docx"):
        with pytest.raises(AppError):
            storage.object_exists(object_key=bad_target)
        with pytest.raises(AppError):
            storage.get_object_metadata(object_key=bad_target)
        with pytest.raises(AppError):
            storage.get_object(object_key=bad_target)
        with pytest.raises(AppError):
            storage.put_object(object_key=bad_target, content=b"x", content_type="text/plain")
        with pytest.raises(AppError):
            storage.delete_object(object_key=bad_target)

    # Symlinked .meta.json sidecar fails closed and does not leak outside file
    storage.put_object(
        object_key="workspaces/ws1/doc.docx", content=b"DOCBYTES", content_type="text/plain"
    )
    meta_sidecar = base_dir / "doc.docx.meta.json"
    meta_sidecar.unlink()
    meta_sidecar.symlink_to(outside_meta)
    for op in (
        lambda: storage.get_object(object_key="workspaces/ws1/doc.docx"),
        lambda: storage.get_object_metadata(object_key="workspaces/ws1/doc.docx"),
        lambda: storage.put_object(
            object_key="workspaces/ws1/doc.docx", content=b"NEW", content_type="text/plain"
        ),
        lambda: storage.delete_object(object_key="workspaces/ws1/doc.docx"),
    ):
        with pytest.raises(AppError):
            op()
    assert outside_meta.read_text(encoding="utf-8") == '{"secret":"leak"}'
    storage.close()


def test_local_disk_storage_concurrent_mutation_never_escapes(tmp_path: Path) -> None:
    """Concurrent writes/reads/deletes alongside symlink mutations remain race-safe."""
    outside = tmp_path / "outside_conc"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_bytes(b"UNCHANGED")

    root = tmp_path / "conc_store"
    storage = LocalDiskObjectStorage(root)
    key = "workspaces/conc/doc.bin"
    storage.put_object(object_key=key, content=b"v0", content_type="application/octet-stream")

    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def _writer() -> None:
        try:
            barrier.wait(timeout=5)
            for idx in range(30):
                with contextlib.suppress(AppError):
                    storage.put_object(
                        object_key=key,
                        content=f"v{idx}".encode(),
                        content_type="application/octet-stream",
                    )
        except BaseException as exc:
            errors.append(exc)

    def _reader() -> None:
        try:
            barrier.wait(timeout=5)
            for _ in range(30):
                try:
                    res = storage.get_object(object_key=key)
                    if res is not None:
                        assert res.content.startswith(b"v")
                except AppError:
                    pass
        except BaseException as exc:
            errors.append(exc)

    def _deleter() -> None:
        try:
            barrier.wait(timeout=5)
            for _ in range(30):
                with contextlib.suppress(AppError):
                    storage.delete_object(object_key=key)
        except BaseException as exc:
            errors.append(exc)

    def _mutator() -> None:
        leaf = root / "workspaces" / "conc" / "doc.bin"
        try:
            barrier.wait(timeout=5)
            for _ in range(30):
                try:
                    if leaf.exists() or leaf.is_symlink():
                        leaf.unlink()
                    leaf.symlink_to(secret)
                except OSError:
                    pass
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_writer),
        threading.Thread(target=_reader),
        threading.Thread(target=_deleter),
        threading.Thread(target=_mutator),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert secret.read_bytes() == b"UNCHANGED"
    storage.close()


def test_local_disk_storage_platform_and_environment_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reject non-Linux platforms at startup and forbid local/memory storage in staging/prod."""
    # 1. Staging and production reject local/memory in both direct init, dep provider, & Settings
    for env in ("staging", "production"):
        with pytest.raises(RuntimeError):
            LocalDiskObjectStorage(tmp_path / f"bad_{env}", environment=env)
        for bad_mode in ("local", "memory"):
            forged = Settings.model_construct(
                environment=env,
                object_storage_mode=bad_mode,
                object_storage_local_dir=str(tmp_path / f"bypass_{env}_{bad_mode}"),
            )
            with pytest.raises(RuntimeError):
                get_object_storage(forged)
        r2_settings = Settings(
            environment=env,
            database_url="postgresql+asyncpg://u:p@db.internal:5432/prod_db",
            internal_hmac_secret="prod-hmac-key-9d8f7e6c5b4a32109876543210fedcba",
            jwt_secret_key="prod-jwt-key-9d8f7e6c5b4a32109876543210fedcba",
            object_storage_mode="r2",
        )
        with pytest.raises(RuntimeError, match="R2"):
            get_object_storage(r2_settings)

    # 2. Unsupported platforms (win32, darwin) fail closed at init and create_app startup
    for bad_plat in ("win32", "darwin"):
        monkeypatch.setattr(sys, "platform", bad_plat)
        with pytest.raises(RuntimeError, match="Linux"):
            LocalDiskObjectStorage(tmp_path / f"plat_{bad_plat}")
        with pytest.raises(RuntimeError, match="Linux"):
            create_app(
                Settings(
                    environment="local",
                    object_storage_mode="local",
                    object_storage_local_dir=str(tmp_path / f"app_{bad_plat}"),
                )
            )
