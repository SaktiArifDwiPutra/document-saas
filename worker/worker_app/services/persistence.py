"""Durable local SQLite WAL persistence for Worker callback outbox and replay nonces."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from worker_app.core.internal_auth import WorkerAuthError

OutboxStatus = Literal["pending", "delivered", "terminal_rejected", "terminal_expired"]


def classify_callback_http_status(
    status_code: int,
) -> Literal["delivered", "retryable", "terminal"]:
    """Classify Backend callback HTTP status into delivered, retryable, or terminal."""
    if 200 <= status_code < 300:
        return "delivered"
    if status_code in (408, 425, 429) or status_code >= 500:
        return "retryable"
    return "terminal"


@dataclass(frozen=True, slots=True)
class OutboxEntry:
    """Persisted callback outbox record bound to one logical job execution attempt."""

    execution_key: str
    job_id: str
    job_type: str
    attempt_number: int
    external_execution_id: str
    outcome_id: str
    target_url: str
    canonical_path: str
    payload_json: str
    status: OutboxStatus
    delivery_attempts: int
    next_retry_at: float
    last_status_code: int | None
    last_error: str | None
    created_at: float
    updated_at: float


def _validate_sqlite_path(raw_path: str | Path) -> Path:
    path_str = os.fspath(raw_path).strip()
    if not path_str or "\x00" in path_str or any(ord(ch) < 32 or ord(ch) == 127 for ch in path_str):
        raise ValueError("Invalid worker_outbox_db_path")
    parts = Path(path_str).parts
    if ".." in parts:
        raise ValueError("worker_outbox_db_path must not contain '..'")
    candidate = Path(path_str)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    parent = candidate.parent
    parent.mkdir(parents=True, exist_ok=True)
    if candidate.is_symlink() or parent.is_symlink():
        raise ValueError("worker_outbox_db_path must not reference a symlink")
    return candidate


class WorkerPersistenceStore:
    """Thread-safe local SQLite WAL store for durable callbacks and replay nonces.

    Never connects to core PostgreSQL; maintains strictly Worker-owned reliability state.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._ephemeral_dir: Path | None = None
        if db_path is None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="worker-state-"))
            self._ephemeral_dir = tmp_dir
            resolved_path = tmp_dir / "worker_state.sqlite3"
        else:
            resolved_path = _validate_sqlite_path(db_path)

        self._db_path = resolved_path
        self._lock = threading.Lock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    @property
    def db_path(self) -> Path:
        """Return resolved filesystem path of the SQLite WAL store."""
        return self._db_path

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=FULL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS worker_callback_outbox (
                    execution_key TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    job_type TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    external_execution_id TEXT NOT NULL,
                    outcome_id TEXT NOT NULL,
                    target_url TEXT NOT NULL,
                    canonical_path TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    delivery_attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL,
                    last_status_code INTEGER,
                    last_error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS ix_worker_outbox_status_retry
                ON worker_callback_outbox (status, next_retry_at);
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS worker_replay_nonces (
                    event_id TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS ix_worker_replay_nonces_expires
                ON worker_replay_nonces (expires_at);
                """
            )

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> OutboxEntry:
        return OutboxEntry(
            execution_key=str(row["execution_key"]),
            job_id=str(row["job_id"]),
            job_type=str(row["job_type"]),
            attempt_number=int(row["attempt_number"]),
            external_execution_id=str(row["external_execution_id"]),
            outcome_id=str(row["outcome_id"]),
            target_url=str(row["target_url"]),
            canonical_path=str(row["canonical_path"]),
            payload_json=str(row["payload_json"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            delivery_attempts=int(row["delivery_attempts"]),
            next_retry_at=float(row["next_retry_at"]),
            last_status_code=int(row["last_status_code"])
            if row["last_status_code"] is not None
            else None,
            last_error=str(row["last_error"]) if row["last_error"] is not None else None,
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def enqueue_pending_callback(
        self,
        *,
        execution_key: str,
        job_id: str,
        job_type: str,
        attempt_number: int,
        external_execution_id: str,
        outcome_id: str,
        target_url: str,
        canonical_path: str,
        payload_json: str,
        now_ts: float | None = None,
    ) -> OutboxEntry:
        """Persist a pending callback payload atomically before delivery attempts."""
        now = time.time() if now_ts is None else now_ts
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO worker_callback_outbox (
                        execution_key, job_id, job_type, attempt_number,
                        external_execution_id, outcome_id, target_url, canonical_path,
                        payload_json, status, delivery_attempts, next_retry_at,
                        last_status_code, last_error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, NULL, ?, ?);
                    """,
                    (
                        execution_key,
                        job_id,
                        job_type,
                        attempt_number,
                        external_execution_id,
                        outcome_id,
                        target_url,
                        canonical_path,
                        payload_json,
                        now,
                        now,
                        now,
                    ),
                )
                row = cur.execute(
                    "SELECT * FROM worker_callback_outbox WHERE execution_key = ?;",
                    (execution_key,),
                ).fetchone()
                cur.execute("COMMIT;")
            except Exception:
                cur.execute("ROLLBACK;")
                raise
            assert row is not None
            return self._row_to_entry(row)

    def get_outbox_entry(self, execution_key: str) -> OutboxEntry | None:
        """Fetch an outbox record by execution_key if present."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worker_callback_outbox WHERE execution_key = ?;",
                (execution_key,),
            ).fetchone()
            return self._row_to_entry(row) if row is not None else None

    def list_due_outbox_entries(
        self,
        *,
        now_ts: float | None = None,
        limit: int = 20,
    ) -> list[OutboxEntry]:
        """Return pending callback outbox entries eligible for immediate delivery/retry."""
        now = time.time() if now_ts is None else now_ts
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM worker_callback_outbox
                WHERE status = 'pending' AND next_retry_at <= ?
                ORDER BY next_retry_at ASC, created_at ASC
                LIMIT ?;
                """,
                (now, limit),
            ).fetchall()
            return [self._row_to_entry(r) for r in rows]

    def record_delivery_attempt(
        self,
        *,
        execution_key: str,
        outcome: Literal["delivered", "retryable", "terminal"],
        status_code: int | None,
        error: str | None,
        max_attempts: int,
        retry_base_seconds: float,
        retry_max_seconds: float,
        now_ts: float | None = None,
    ) -> OutboxEntry | None:
        """Update outbox delivery state cleanly after an HTTP attempt."""
        now = time.time() if now_ts is None else now_ts
        safe_err = error[:255] if error else None
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                row = cur.execute(
                    "SELECT * FROM worker_callback_outbox WHERE execution_key = ?;",
                    (execution_key,),
                ).fetchone()
                if row is None:
                    cur.execute("COMMIT;")
                    return None
                entry = self._row_to_entry(row)
                if entry.status != "pending":
                    cur.execute("COMMIT;")
                    return entry

                new_attempts = entry.delivery_attempts + 1
                if outcome == "delivered":
                    new_status: OutboxStatus = "delivered"
                    next_retry = now
                elif outcome == "terminal":
                    new_status = "terminal_rejected"
                    next_retry = now
                elif new_attempts >= max_attempts:
                    new_status = "terminal_expired"
                    next_retry = now
                else:
                    new_status = "pending"
                    delay = min(retry_max_seconds, retry_base_seconds * (2 ** (new_attempts - 1)))
                    next_retry = now + delay

                cur.execute(
                    """
                    UPDATE worker_callback_outbox
                    SET status = ?,
                        delivery_attempts = ?,
                        next_retry_at = ?,
                        last_status_code = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE execution_key = ?;
                    """,
                    (
                        new_status,
                        new_attempts,
                        next_retry,
                        status_code,
                        safe_err,
                        now,
                        execution_key,
                    ),
                )
                updated_row = cur.execute(
                    "SELECT * FROM worker_callback_outbox WHERE execution_key = ?;",
                    (execution_key,),
                ).fetchone()
                cur.execute("COMMIT;")
            except Exception:
                cur.execute("ROLLBACK;")
                raise
            return self._row_to_entry(updated_row) if updated_row is not None else None

    def prune_finished_outbox(self, *, retention_seconds: int, now_ts: float | None = None) -> int:
        """Delete completed/terminal outbox rows older than retention_seconds."""
        now = time.time() if now_ts is None else now_ts
        cutoff = now - max(0, retention_seconds)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    """
                    DELETE FROM worker_callback_outbox
                    WHERE status IN ('delivered', 'terminal_rejected', 'terminal_expired')
                      AND updated_at < ?;
                    """,
                    (cutoff,),
                )
                deleted = cur.rowcount
                cur.execute("COMMIT;")
            except Exception:
                cur.execute("ROLLBACK;")
                raise
            return int(deleted)

    def check_and_record_nonce(
        self,
        *,
        event_id: str,
        timestamp: int,
        tolerance_seconds: int,
        max_entries: int,
        now_timestamp: int,
    ) -> None:
        """Persistently enforce replay uniqueness across Worker restarts."""
        normalized_event_id = event_id.strip()
        # Keep nonces strictly across the full bidirectional timestamp tolerance window.
        expires_at = timestamp + tolerance_seconds
        prune_cutoff = now_timestamp - tolerance_seconds
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE;")
            try:
                cur.execute(
                    "DELETE FROM worker_replay_nonces WHERE expires_at < ?;",
                    (prune_cutoff,),
                )
                existing = cur.execute(
                    "SELECT 1 FROM worker_replay_nonces WHERE event_id = ?;",
                    (normalized_event_id,),
                ).fetchone()
                if existing is not None:
                    raise WorkerAuthError("Replayed internal event_id detected")

                active_count_row = cur.execute(
                    "SELECT COUNT(*) AS cnt FROM worker_replay_nonces;"
                ).fetchone()
                active_count = int(active_count_row["cnt"]) if active_count_row is not None else 0
                if active_count >= max_entries:
                    raise WorkerAuthError("Worker replay guard capacity exceeded")

                cur.execute(
                    """
                    INSERT INTO worker_replay_nonces (event_id, expires_at, created_at)
                    VALUES (?, ?, ?);
                    """,
                    (normalized_event_id, expires_at, now_timestamp),
                )
                cur.execute("COMMIT;")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    cur.execute("ROLLBACK;")
                raise

    def close(self) -> None:
        """Close SQLite connection and clean up ephemeral test directory if allocated."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()
        if self._ephemeral_dir is not None:
            shutil.rmtree(self._ephemeral_dir, ignore_errors=True)
            self._ephemeral_dir = None
