"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.deps import get_object_storage
from app.api.v1.router import api_v1_router
from app.api.v1.storage import storage_router
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.db.session import create_engine, create_session_factory
from app.services.builtin_templates import ensure_builtin_templates_seeded


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    resolved_settings = settings or get_settings()

    if settings is not None and resolved_settings.object_storage_mode == "local":
        # Fail closed at startup when local storage is configured on an invalid root or platform.
        get_object_storage(resolved_settings)

    @asynccontextmanager
    async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
        if resolved_settings.object_storage_mode == "local":
            get_object_storage(resolved_settings)
        if resolved_settings.environment == "local" and (
            resolved_settings.object_storage_mode in ("local", "memory")
        ):
            engine = create_engine(resolved_settings.database_url)
            try:
                session_factory = create_session_factory(engine)
                storage = get_object_storage(resolved_settings)
                async with session_factory() as session:
                    await ensure_builtin_templates_seeded(session=session, storage=storage)
            finally:
                await engine.dispose()
        yield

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
