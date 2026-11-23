"""Replaceable job dispatcher abstraction backed by PostgreSQL authoritative queue (M9)."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.internal_auth import InMemoryReplayGuard
from app.schemas.ai import InternalJobDispatchResponse, InternalJobReconcileResponse
from app.services.gemini import GeminiProvider
from app.services.storage import ObjectStorageService


class JobDispatcher(Protocol):
    """Replaceable queue dispatcher contract keeping PostgreSQL as the authoritative state store."""

    async def dispatch_due_jobs(
        self,
        *,
        limit: int = 20,
        now: datetime | None = None,
    ) -> InternalJobDispatchResponse:
        """Claim and dispatch due queued jobs whose retry schedule is ready."""
        ...

    async def reconcile_jobs(
        self,
        *,
        limit: int = 50,
        now: datetime | None = None,
    ) -> InternalJobReconcileResponse:
        """Sweep expired running job leases, paired jobs, and stale credit reservations."""
        ...


class PostgresDurableJobDispatcher:
    """Default M9 dispatcher claiming queued jobs via PostgreSQL locks before external I/O."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        storage: ObjectStorageService,
        replay_guard: InMemoryReplayGuard,
        gemini_provider: GeminiProvider,
        loopback_client: httpx.AsyncClient | None = None,
        worker_http_client: httpx.AsyncClient | None = None,
        n8n_http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._storage = storage
        self._replay_guard = replay_guard
        self._gemini_provider = gemini_provider
        self._loopback_client = loopback_client
        self._worker_http_client = worker_http_client
        self._n8n_http_client = n8n_http_client

    async def dispatch_due_jobs(
        self,
        *,
        limit: int = 20,
        now: datetime | None = None,
    ) -> InternalJobDispatchResponse:
        """Inspect and dispatch queued due jobs cleanly using per-job DB transactions."""
        from app.services.internal_workflow import InternalWorkflowService

        async with self._session_factory() as session:
            service = InternalWorkflowService(
                session=session,
                settings=self._settings,
                replay_guard=self._replay_guard,
                session_factory=self._session_factory,
            )
            return await service.dispatch_due_jobs(
                limit=limit,
                now=now,
                storage=self._storage,
                gemini_provider=self._gemini_provider,
                loopback_client=self._loopback_client,
                worker_http_client=self._worker_http_client,
                n8n_http_client=self._n8n_http_client,
            )

    async def reconcile_jobs(
        self,
        *,
        limit: int = 50,
        now: datetime | None = None,
    ) -> InternalJobReconcileResponse:
        """Sweep expired job leases and stale reservations using direct persistence logic."""
        from app.services.internal_workflow import InternalWorkflowService

        async with self._session_factory() as session:
            service = InternalWorkflowService(
                session=session,
                settings=self._settings,
                replay_guard=self._replay_guard,
                session_factory=self._session_factory,
            )
            return await service.reconcile_jobs_and_reservations(limit=limit, now=now)

    async def dispatch_single_job(
        self,
        *,
        job_id: UUID,
        ignore_retry_delay: bool = True,
    ) -> bool:
        """Claim and dispatch a specific queued job by ID."""
        from app.services.internal_workflow import InternalWorkflowService

        async with self._session_factory() as session:
            service = InternalWorkflowService(
                session=session,
                settings=self._settings,
                replay_guard=self._replay_guard,
                session_factory=self._session_factory,
            )
            return await service.dispatch_job_by_id(
                job_id=job_id,
                storage=self._storage,
                gemini_provider=self._gemini_provider,
                loopback_client=self._loopback_client,
                worker_http_client=self._worker_http_client,
                n8n_http_client=self._n8n_http_client,
                ignore_retry_delay=ignore_retry_delay,
            )

