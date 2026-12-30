"""FastAPI router for reusable mail-merge NoticeTemplate management & preview."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_permission,
)
from app.modules.mail_merge import template_service
from app.modules.mail_merge.models import TemplateFlowType
from app.modules.mail_merge.schemas import (
    NoticeTemplateCreateRequest,
    NoticeTemplateListResponse,
    NoticeTemplatePreviewRequest,
    NoticeTemplatePreviewResponse,
    NoticeTemplateResponse,
    NoticeTemplateUpdateRequest,
)

router = APIRouter(prefix="/notice-templates", tags=["Notice Templates"])


@router.get(
    "",
    response_model=NoticeTemplateListResponse,
    dependencies=[Depends(require_permission("templates:read"))],
    summary="List Versioned Notice Templates",
)
async def list_notice_templates(
    stage_no: int | None = Query(default=None, ge=1, le=11),
    flow_type: TemplateFlowType | None = Query(default=None),
    channel: str | None = Query(default=None, pattern="^(email|pdf|sms|whatsapp)$"),
    is_active: bool | None = Query(default=True),
    claimant_org_id: uuid.UUID | None = Query(default=None),
    include_global: bool = Query(default=True),
    search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NoticeTemplateListResponse:
    return await template_service.list_templates(
        db,
        principal=principal,
        stage_no=stage_no,
        flow_type=flow_type.value if flow_type else None,
        channel=channel,
        is_active=is_active,
        claimant_org_id=claimant_org_id,
        include_global=include_global,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=NoticeTemplateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("templates:manage"))],
    summary="Create Master Notice Template",
)
async def create_notice_template(
    payload: NoticeTemplateCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NoticeTemplateResponse:
    return await template_service.create_template(
        db,
        payload=payload,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.get(
    "/{template_id}",
    response_model=NoticeTemplateResponse,
    dependencies=[Depends(require_permission("templates:read"))],
    summary="Get Notice Template Detail",
)
async def get_notice_template(
    template_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NoticeTemplateResponse:
    return await template_service.get_template_detail(
        db,
        template_id=template_id,
        principal=principal,
    )


@router.patch(
    "/{template_id}",
    response_model=NoticeTemplateResponse,
    dependencies=[Depends(require_permission("templates:manage"))],
    summary="Update Template (Auto-Versions If Referenced By Active Batch)",
)
async def update_notice_template(
    template_id: uuid.UUID,
    payload: NoticeTemplateUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NoticeTemplateResponse:
    return await template_service.update_template(
        db,
        template_id=template_id,
        payload=payload,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.post(
    "/{template_id}/new-version",
    response_model=NoticeTemplateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("templates:manage"))],
    summary="Clone Template Into Next Version",
)
async def clone_notice_template_version(
    template_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NoticeTemplateResponse:
    return await template_service.clone_new_template_version(
        db,
        template_id=template_id,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.post(
    "/{template_id}/preview",
    response_model=NoticeTemplatePreviewResponse,
    dependencies=[Depends(require_permission("templates:read"))],
    summary="Stateless Mail-Merge Preview & Compliance Check",
)
async def preview_notice_template(
    template_id: uuid.UUID,
    payload: NoticeTemplatePreviewRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NoticeTemplatePreviewResponse:
    return await template_service.preview_template(
        db,
        template_id=template_id,
        payload=payload,
        principal=principal,
    )
