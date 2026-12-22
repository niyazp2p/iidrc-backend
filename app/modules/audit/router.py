import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import AuthenticatedPrincipal, require_permission
from app.modules.audit import service
from app.modules.audit.schemas import AuditLogListResponse, AuditVerifyResponse

router = APIRouter()


@router.get(
    "/admin/audit-logs",
    response_model=AuditLogListResponse,
    tags=["Audit Logs"],
    summary="List Audit Logs",
)
async def list_audit_logs(
    entity_type: str | None = Query(default=None, max_length=64),
    entity_id: str | None = Query(default=None, max_length=128),
    actor_id: uuid.UUID | None = Query(default=None),
    action: str | None = Query(default=None, max_length=80),
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("audit:logs:read")),
) -> AuditLogListResponse:
    return await service.list_audit_logs(
        db,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=actor_id,
        action=action,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/admin/audit-logs/verify",
    response_model=AuditVerifyResponse,
    tags=["Audit Logs"],
    summary="Verify Audit Log Hash Chain",
)
async def verify_audit_logs(
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("audit:logs:read")),
) -> AuditVerifyResponse:
    return await service.verify_audit_chain(db)