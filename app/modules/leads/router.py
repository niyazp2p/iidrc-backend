import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import AuthenticatedPrincipal, require_any_permission, require_permission
from app.modules.auth.dependencies import RequestMeta, enforce_rate_limit, get_request_meta
from app.modules.cases.emails import enqueue_lead_acknowledgement_email
from app.modules.leads import service
from app.modules.leads.models import LeadStatus
from app.modules.leads.schemas import (
    LeadConvertRequest,
    LeadConvertResponse,
    LeadCreateRequest,
    LeadCreateResponse,
    LeadListResponse,
    LeadResponse,
    LeadUpdateRequest,
)

router = APIRouter(prefix="/leads", tags=["Leads"])


@router.post(
    "",
    response_model=LeadCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit Website Inquiry (Public)",
)
async def create_lead(
    payload: LeadCreateRequest,
    db: AsyncSession = Depends(get_db),
    meta: RequestMeta = Depends(get_request_meta),
) -> LeadCreateResponse:
    await enforce_rate_limit("leads_create_ip", meta.ip_address, 5, 900)
    resp, dispatch = await service.create_lead(db, payload=payload, meta=meta)
    enqueue_lead_acknowledgement_email(**dispatch.kwargs)
    return resp


@router.get(
    "",
    response_model=LeadListResponse,
    summary="List Leads",
)
async def list_leads(
    search: str | None = Query(default=None, max_length=160),
    lead_status: LeadStatus | None = Query(default=None, alias="status"),
    dispute_category: str | None = Query(default=None, max_length=80),
    assigned_to_id: uuid.UUID | None = Query(default=None),
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("leads:read")),
) -> LeadListResponse:
    return await service.list_leads(
        db,
        search=search,
        status=lead_status,
        dispute_category=dispute_category,
        assigned_to_id=assigned_to_id,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{lead_id}",
    response_model=LeadResponse,
    summary="Get Lead Detail",
)
async def get_lead(
    lead_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("leads:read")),
) -> LeadResponse:
    return await service.get_lead_detail(db, lead_id=lead_id)


@router.patch(
    "/{lead_id}",
    response_model=LeadResponse,
    summary="Update Lead",
)
async def update_lead(
    lead_id: uuid.UUID,
    payload: LeadUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("leads:read", "leads:convert")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> LeadResponse:
    return await service.update_lead(
        db, principal=principal, lead_id=lead_id, payload=payload, meta=meta
    )


@router.post(
    "/{lead_id}/convert",
    response_model=LeadConvertResponse,
    summary="Convert Lead to Case",
)
async def convert_lead(
    lead_id: uuid.UUID,
    payload: LeadConvertRequest | None = None,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("leads:convert")),
    meta: RequestMeta = Depends(get_request_meta),
) -> LeadConvertResponse:
    return await service.convert_lead_to_case(
        db,
        principal=principal,
        lead_id=lead_id,
        payload=payload or LeadConvertRequest(),
        meta=meta,
    )