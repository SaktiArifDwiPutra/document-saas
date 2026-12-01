"""Internal service endpoints (source-bundles, callbacks) and workspace usage endpoints (M6)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request

from app.api.v1.deps import (
    get_current_user,
    get_internal_workflow_service,
    get_job_dispatcher,
    get_object_storage,
)
from app.core.errors import ApiResponse
from app.models.auth import User
from app.orchestration.dispatcher import JobDispatcher
from app.schemas.ai import (
    InternalCallbackAckResponse,
    InternalJobDispatchResponse,
    InternalJobHeartbeatResponse,
    InternalJobReconcileResponse,
    SourceBundleResponse,
    UsageListResponse,
    UsageSummaryResponse,
)
from app.services.internal_workflow import InternalWorkflowService
from app.services.storage import ObjectStorageService

internal_router = APIRouter(prefix="/internal", tags=["internal"])
usage_router = APIRouter(tags=["usage"])


@internal_router.get(
    "/source-bundles/{source_bundle_id}",
    response_model=ApiResponse[SourceBundleResponse],
)
async def get_internal_source_bundle(
    source_bundle_id: UUID,
    request: Request,
    internal_service: Annotated[InternalWorkflowService, Depends(get_internal_workflow_service)],
    x_internal_timestamp: Annotated[str | None, Header()] = None,
    x_internal_event_id: Annotated[str | None, Header()] = None,
    x_internal_signature: Annotated[str | None, Header()] = None,
    x_internal_job_id: Annotated[str | None, Header()] = None,
) -> ApiResponse[SourceBundleResponse]:
    """Serve normalized sources for an active job using short-lived HMAC-SHA256 verification."""
    data = await internal_service.get_source_bundle(
        source_bundle_id=source_bundle_id,
        canonical_path=request.url.path,
        timestamp_header=x_internal_timestamp,
        event_id_header=x_internal_event_id,
        signature_header=x_internal_signature,
        job_id_header=x_internal_job_id,
    )
    return ApiResponse(data=data)


@internal_router.post(
    "/workers/callback",
    response_model=ApiResponse[InternalCallbackAckResponse],
)
async def receive_worker_callback(
    request: Request,
    internal_service: Annotated[InternalWorkflowService, Depends(get_internal_workflow_service)],
    storage: Annotated[ObjectStorageService, Depends(get_object_storage)],
    x_internal_timestamp: Annotated[str | None, Header()] = None,
    x_internal_event_id: Annotated[str | None, Header()] = None,
    x_internal_signature: Annotated[str | None, Header()] = None,
) -> ApiResponse[InternalCallbackAckResponse]:
    """Receive signed completion or failure callbacks from the isolated Python Worker."""
    raw_body = await request.body()
    data = await internal_service.handle_worker_callback(
        raw_body=raw_body,
        canonical_path=request.url.path,
        timestamp_header=x_internal_timestamp,
        event_id_header=x_internal_event_id,
        signature_header=x_internal_signature,
        storage=storage,
    )
    wake_event = getattr(request.app.state, "sweeper_wake_event", None)
    if wake_event is not None and data.job_status == "completed":
        wake_event.set()
    return ApiResponse(data=data)


@internal_router.post(
    "/workflows/callback",
    response_model=ApiResponse[InternalCallbackAckResponse],
)
async def receive_workflow_callback(
    request: Request,
    internal_service: Annotated[InternalWorkflowService, Depends(get_internal_workflow_service)],
    x_internal_timestamp: Annotated[str | None, Header()] = None,
    x_internal_event_id: Annotated[str | None, Header()] = None,
    x_internal_signature: Annotated[str | None, Header()] = None,
) -> ApiResponse[InternalCallbackAckResponse]:
    """Receive signed AI completion or failure callbacks from n8n or Python fallback."""
    raw_body = await request.body()
    data = await internal_service.handle_workflow_callback(
        raw_body=raw_body,
        canonical_path=request.url.path,
        timestamp_header=x_internal_timestamp,
        event_id_header=x_internal_event_id,
        signature_header=x_internal_signature,
    )
    return ApiResponse(data=data)


@internal_router.post(
    "/jobs/{job_id}/heartbeat",
    response_model=ApiResponse[InternalJobHeartbeatResponse],
)
async def renew_internal_job_heartbeat(
    job_id: UUID,
    request: Request,
    internal_service: Annotated[InternalWorkflowService, Depends(get_internal_workflow_service)],
    x_internal_timestamp: Annotated[str | None, Header()] = None,
    x_internal_event_id: Annotated[str | None, Header()] = None,
    x_internal_signature: Annotated[str | None, Header()] = None,
) -> ApiResponse[InternalJobHeartbeatResponse]:
    """Extend lease expiration for a currently running job execution attempt."""
    raw_body = await request.body()
    data = await internal_service.renew_job_heartbeat(
        job_id=job_id,
        raw_body=raw_body,
        canonical_path=request.url.path,
        timestamp_header=x_internal_timestamp,
        event_id_header=x_internal_event_id,
        signature_header=x_internal_signature,
    )
    return ApiResponse(data=data)


@internal_router.post(
    "/jobs/dispatch",
    response_model=ApiResponse[InternalJobDispatchResponse],
)
async def dispatch_internal_due_jobs(
    request: Request,
    internal_service: Annotated[InternalWorkflowService, Depends(get_internal_workflow_service)],
    dispatcher: Annotated[JobDispatcher, Depends(get_job_dispatcher)],
    x_internal_timestamp: Annotated[str | None, Header()] = None,
    x_internal_event_id: Annotated[str | None, Header()] = None,
    x_internal_signature: Annotated[str | None, Header()] = None,
) -> ApiResponse[InternalJobDispatchResponse]:
    """Claim and dispatch due queued jobs via durable dispatcher (cron/scheduler route)."""
    raw_body = await request.body()
    payload = await internal_service.parse_signed_dispatch_request(
        raw_body=raw_body,
        canonical_path=request.url.path,
        timestamp_header=x_internal_timestamp,
        event_id_header=x_internal_event_id,
        signature_header=x_internal_signature,
    )
    data = await dispatcher.dispatch_due_jobs(limit=payload.limit)
    return ApiResponse(data=data)


@internal_router.post(
    "/jobs/reconcile",
    response_model=ApiResponse[InternalJobReconcileResponse],
)
async def reconcile_internal_jobs(
    request: Request,
    internal_service: Annotated[InternalWorkflowService, Depends(get_internal_workflow_service)],
    dispatcher: Annotated[JobDispatcher, Depends(get_job_dispatcher)],
    x_internal_timestamp: Annotated[str | None, Header()] = None,
    x_internal_event_id: Annotated[str | None, Header()] = None,
    x_internal_signature: Annotated[str | None, Header()] = None,
) -> ApiResponse[InternalJobReconcileResponse]:
    """Sweep expired running job leases and stale credit reservations cleanly."""
    raw_body = await request.body()
    payload = await internal_service.parse_signed_reconcile_request(
        raw_body=raw_body,
        canonical_path=request.url.path,
        timestamp_header=x_internal_timestamp,
        event_id_header=x_internal_event_id,
        signature_header=x_internal_signature,
    )
    data = await dispatcher.reconcile_jobs(limit=payload.limit)
    return ApiResponse(data=data)


@usage_router.get(
    "/workspaces/{workspace_id}/usage",
    response_model=ApiResponse[UsageListResponse],
)
async def list_workspace_usage(
    workspace_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    internal_service: Annotated[InternalWorkflowService, Depends(get_internal_workflow_service)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ApiResponse[UsageListResponse]:
    """List paginated AI usage telemetry for an authorized workspace member."""
    data = await internal_service.list_workspace_usage(
        current_user,
        workspace_id=workspace_id,
        page=page,
        page_size=page_size,
    )
    return ApiResponse(data=data)


@usage_router.get(
    "/workspaces/{workspace_id}/usage/summary",
    response_model=ApiResponse[UsageSummaryResponse],
)
async def get_workspace_usage_summary(
    workspace_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    internal_service: Annotated[InternalWorkflowService, Depends(get_internal_workflow_service)],
) -> ApiResponse[UsageSummaryResponse]:
    """Return aggregated AI token, cost, and latency telemetry for a workspace."""
    data = await internal_service.get_workspace_usage_summary(
        current_user,
        workspace_id=workspace_id,
    )
    return ApiResponse(data=data)

