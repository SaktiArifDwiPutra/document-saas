"""DOCX template management, upload validation, mapping, and preview endpoints (Milestone M8)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.api.v1.deps import get_current_user, get_template_service
from app.core.errors import ApiResponse
from app.models.auth import User
from app.schemas.template import (
    DeleteTemplateResponse,
    TemplateCreateRequest,
    TemplateDetailResponse,
    TemplateListResponse,
    TemplateMappingUpdateRequest,
    TemplatePlaceholdersResponse,
    TemplatePreviewRequest,
    TemplatePreviewResponse,
    TemplateSummaryResponse,
    TemplateUpdateRequest,
    TemplateUploadIntentRequest,
    TemplateUploadIntentResponse,
    TemplateValidateRequest,
    TemplateValidateResponse,
    TemplateVersionCreateRequest,
    TemplateVersionListResponse,
    TemplateVersionResponse,
)
from app.services.template import TemplateService

templates_router = APIRouter(tags=["templates"])


@templates_router.get(
    "/workspaces/{workspace_id}/templates",
    response_model=ApiResponse[TemplateListResponse],
)
async def list_workspace_templates(
    workspace_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
    include_archived: Annotated[bool, Query()] = False,
) -> ApiResponse[TemplateListResponse]:
    """List built-in templates and (for organizations) custom workspace templates."""
    data = await template_service.list_templates(
        current_user,
        workspace_id=workspace_id,
        include_archived=include_archived,
    )
    return ApiResponse(data=data)


@templates_router.post(
    "/workspaces/{workspace_id}/templates",
    response_model=ApiResponse[TemplateSummaryResponse],
    status_code=201,
)
async def create_workspace_template(
    workspace_id: UUID,
    payload: TemplateCreateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
) -> ApiResponse[TemplateSummaryResponse]:
    """Create an org custom DOCX template (Owner/Admin/Editor; 400 on personal workspaces)."""
    data = await template_service.create_template(
        current_user,
        workspace_id=workspace_id,
        payload=payload,
    )
    return ApiResponse(data=data)


@templates_router.post(
    "/templates/upload-intents",
    response_model=ApiResponse[TemplateUploadIntentResponse],
)
async def create_template_upload_intent(
    payload: TemplateUploadIntentRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
) -> ApiResponse[TemplateUploadIntentResponse]:
    """Issue a short-lived signed upload URL for a custom organization DOCX template."""
    data = await template_service.create_upload_intent(current_user, payload=payload)
    return ApiResponse(data=data)


@templates_router.get(
    "/templates/{template_id}",
    response_model=ApiResponse[TemplateDetailResponse],
)
async def get_template_detail(
    template_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
) -> ApiResponse[TemplateDetailResponse]:
    """Return built-in or authorized organization template metadata and version history."""
    data = await template_service.get_template(current_user, template_id=template_id)
    return ApiResponse(data=data)


@templates_router.patch(
    "/templates/{template_id}",
    response_model=ApiResponse[TemplateSummaryResponse],
)
async def update_template_metadata(
    template_id: UUID,
    payload: TemplateUpdateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
) -> ApiResponse[TemplateSummaryResponse]:
    """Update metadata/status on a custom org template (Owner/Admin/Editor only)."""
    data = await template_service.update_template(
        current_user,
        template_id=template_id,
        payload=payload,
    )
    return ApiResponse(data=data)


@templates_router.delete(
    "/templates/{template_id}",
    response_model=ApiResponse[DeleteTemplateResponse],
)
async def archive_template(
    template_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
) -> ApiResponse[DeleteTemplateResponse]:
    """Soft-archive a custom organization template while retaining historical artifacts."""
    data = await template_service.delete_template(current_user, template_id=template_id)
    return ApiResponse(data=data)


@templates_router.post(
    "/templates/{template_id}/versions",
    response_model=ApiResponse[TemplateVersionResponse],
    status_code=201,
)
async def create_template_version(
    template_id: UUID,
    payload: TemplateVersionCreateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
) -> ApiResponse[TemplateVersionResponse]:
    """Validate uploaded DOCX object, normalize split runs, and append immutable version."""
    data = await template_service.create_version(
        current_user,
        template_id=template_id,
        payload=payload,
    )
    return ApiResponse(data=data)


@templates_router.get(
    "/templates/{template_id}/versions",
    response_model=ApiResponse[TemplateVersionListResponse],
)
async def list_template_versions(
    template_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
) -> ApiResponse[TemplateVersionListResponse]:
    """List immutable revisions for an authorized template."""
    data = await template_service.list_versions(current_user, template_id=template_id)
    return ApiResponse(data=data)


@templates_router.post(
    "/templates/{template_id}/validate",
    response_model=ApiResponse[TemplateValidateResponse],
)
async def validate_template(
    template_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
    payload: TemplateValidateRequest | None = None,
) -> ApiResponse[TemplateValidateResponse]:
    """Validate uploaded DOCX bytes or revalidate an existing template revision."""
    data = await template_service.validate_template(
        current_user,
        template_id=template_id,
        payload=payload or TemplateValidateRequest(),
    )
    return ApiResponse(data=data)


@templates_router.get(
    "/templates/{template_id}/placeholders",
    response_model=ApiResponse[TemplatePlaceholdersResponse],
)
async def get_template_placeholders(
    template_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
    template_version_id: Annotated[UUID | None, Query()] = None,
) -> ApiResponse[TemplatePlaceholdersResponse]:
    """List extracted template placeholders, current mapping, and allowlisted targets."""
    data = await template_service.get_placeholders(
        current_user,
        template_id=template_id,
        template_version_id=template_version_id,
    )
    return ApiResponse(data=data)


@templates_router.patch(
    "/templates/{template_id}/mapping",
    response_model=ApiResponse[TemplateVersionResponse],
)
async def update_template_mapping(
    template_id: UUID,
    payload: TemplateMappingUpdateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
) -> ApiResponse[TemplateVersionResponse]:
    """Update placeholder mapping on an unpublished revision (published revisions are immutable)."""
    data = await template_service.update_mapping(
        current_user,
        template_id=template_id,
        payload=payload,
    )
    return ApiResponse(data=data)


@templates_router.post(
    "/templates/{template_id}/preview",
    response_model=ApiResponse[TemplatePreviewResponse],
)
async def preview_template(
    template_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    template_service: Annotated[TemplateService, Depends(get_template_service)],
    payload: TemplatePreviewRequest | None = None,
) -> ApiResponse[TemplatePreviewResponse]:
    """Preview placeholder resolution for sample meeting minutes without consuming credits."""
    data = await template_service.preview_template(
        current_user,
        template_id=template_id,
        payload=payload or TemplatePreviewRequest(),
    )
    return ApiResponse(data=data)
