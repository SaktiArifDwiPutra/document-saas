"""FastAPI application factory."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.deps import get_internal_replay_guard, get_object_storage
from app.api.v1.router import api_v1_router
from app.api.v1.storage import storage_router
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.db.session import create_engine, create_session_factory
from app.orchestration.dispatcher import PostgresDurableJobDispatcher
from app.services.builtin_templates import ensure_builtin_templates_seeded
from app.services.gemini import (
    DeterministicMeetingMinutesProvider,
    HttpGeminiProvider,
)

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    resolved_settings = settings or get_settings()

    if settings is not None and resolved_settings.object_storage_mode == "local":
        # Fail closed at startup when local storage is configured on an invalid root or platform.
        get_object_storage(resolved_settings)

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        if resolved_settings.object_storage_mode == "local":
            get_object_storage(resolved_settings)

        sweeper_engine = None
        stop_event = asyncio.Event()
        sweeper_task: asyncio.Task[None] | None = None
        sweep_lock = asyncio.Lock()

        needs_seed = resolved_settings.environment == "local" and (
            resolved_settings.object_storage_mode in ("local", "memory")
        )
        needs_sweeper = bool(resolved_settings.job_sweeper_enabled)

        session_factory = getattr(app.state, "sweeper_session_factory", None)
        if (needs_seed or needs_sweeper) and session_factory is None:
            sweeper_engine = create_engine(resolved_settings.database_url)
            session_factory = create_session_factory(sweeper_engine)
        if session_factory is not None:
            app.state.db_session_factory = session_factory

        wake_event = asyncio.Event()
        app.state.sweeper_wake_event = wake_event

        if needs_seed and session_factory is not None:
            seed_storage = getattr(app.state, "sweeper_storage", None) or get_object_storage(
                resolved_settings
            )
            async with session_factory() as session:
                await ensure_builtin_templates_seeded(session=session, storage=seed_storage)

        if needs_sweeper and session_factory is not None:
            async def _run_sweeper() -> None:
                while not stop_event.is_set():
                    wake_wait = asyncio.create_task(wake_event.wait())
                    stop_wait = asyncio.create_task(stop_event.wait())
                    try:
                        _, pending = await asyncio.wait(
                            {wake_wait, stop_wait},
                            timeout=resolved_settings.job_sweeper_interval_seconds,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for pending_task in pending:
                            pending_task.cancel()
                            with suppress(asyncio.CancelledError):
                                await pending_task
                    finally:
                        wake_event.clear()

                    if stop_event.is_set():
                        return

                    async with sweep_lock:
                        try:
                            sweep_storage = getattr(
                                app.state, "sweeper_storage", None
                            ) or get_object_storage(resolved_settings)
                            gemini = getattr(app.state, "gemini_provider", None)
                            if gemini is None:
                                gemini = (
                                    HttpGeminiProvider(settings=resolved_settings)
                                    if resolved_settings.gemini_provider_mode == "http"
                                    else DeterministicMeetingMinutesProvider(
                                        model_name=resolved_settings.gemini_model
                                    )
                                )
                            dispatcher = PostgresDurableJobDispatcher(
                                session_factory=session_factory,
                                settings=resolved_settings,
                                storage=sweep_storage,
                                replay_guard=get_internal_replay_guard(resolved_settings),
                                gemini_provider=gemini,
                                loopback_client=getattr(app.state, "loopback_client", None),
                                worker_http_client=getattr(app.state, "worker_http_client", None),
                                n8n_http_client=getattr(app.state, "n8n_http_client", None),
                            )
                            await dispatcher.reconcile_jobs(
                                limit=resolved_settings.job_sweeper_batch_size
                            )
                            await dispatcher.dispatch_due_jobs(
                                limit=resolved_settings.job_sweeper_batch_size
                            )
                            app.state.sweeper_ticks = (
                                int(getattr(app.state, "sweeper_ticks", 0)) + 1
                            )
                        except Exception as exc:
                            logger.warning(
                                "Background job sweeper tick failed exc_type=%s",
                                type(exc).__name__,
                            )

            sweeper_task = asyncio.create_task(_run_sweeper())

        try:
            yield
        finally:
            stop_event.set()
            if sweeper_task is not None:
                with suppress(asyncio.CancelledError):
                    await sweeper_task
            if sweeper_engine is not None:
                await sweeper_engine.dispose()

    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        openapi_url=f"{resolved_settings.api_v1_prefix}/openapi.json",
        docs_url=f"{resolved_settings.api_v1_prefix}/docs",
        redoc_url=f"{resolved_settings.api_v1_prefix}/redoc",
        lifespan=_lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-CSRF-Token"],
    )

    register_exception_handlers(application, resolved_settings)
    if settings is not None:
        application.dependency_overrides[get_settings] = lambda: resolved_settings
    application.include_router(api_v1_router, prefix=resolved_settings.api_v1_prefix)
    if resolved_settings.environment in ("local", "test") and (
        resolved_settings.object_storage_mode in ("local", "memory")
    ):
        application.include_router(storage_router, prefix=resolved_settings.api_v1_prefix)
    return application


app = create_app()
