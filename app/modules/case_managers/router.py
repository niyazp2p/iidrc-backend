import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    RoleCode,
    UserStatus,
    require_permission,
    require_roles,
)
from app.modules.auth import emails
from app.modules.auth.dependencies import RequestMeta, get_request_meta
from app.modules.case_managers import service
from app.modules.case_managers.schemas import (
    CaseManagerAdminCreate,
    CaseManagerAdminUpdate,
    CaseManagerCasesResponse,
    CaseManagerCreateResponse,
    CaseManagerDetailResponse,
    CaseManagerListResponse,
    CaseManagerMeDashboardResponse,
    CaseManagerUpdateResponse,
    TeamMonitoringResponse,
)

router = APIRouter(tags=["Case Managers"])


@router.post(
    "/admin/case-managers",
    response_model=CaseManagerCreateResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    summary="Create Case Manager",
)
async def create_case_manager(
    payload: CaseManagerAdminCreate,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("staff:cm:create")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseManagerCreateResponse:
    resp, dispatch = await service.create_case_manager(
        db, principal=principal, payload=payload, meta=meta
    )
    resp.email_queued = emails.enqueue_staff_welcome_email(**dispatch.kwargs) is not None
    return resp


@router.get(
    "/admin/case-managers",
    response_model=CaseManagerListResponse,
    summary="List Case Managers",
)
async def list_case_managers(
    search: str | None = Query(default=None, max_length=160),
    user_status: UserStatus | None = Query(default=None, alias="status"),
    is_available: bool | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("staff:cm:read")),
) -> CaseManagerListResponse:
    return await service.list_case_managers(
        db,
        search=search,
        status=user_status,
        is_available=is_available,
        limit=limit,
        offset=offset,
    )


# Declared before /{user_id} so 'team' is not parsed as a UUID
@router.get(
    "/admin/case-managers/team/monitoring",
    response_model=TeamMonitoringResponse,
    summary="Team Workload Monitoring",
)
async def team_monitoring(
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("staff:cm:monitor")),
) -> TeamMonitoringResponse:
    return await service.get_team_monitoring(db)


@router.get(
    "/admin/case-managers/{user_id}",
    response_model=CaseManagerDetailResponse,
    summary="Get Case Manager",
)
async def get_case_manager(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("staff:cm:read")),
) -> CaseManagerDetailResponse:
    return await service.get_case_manager_detail(db, user_id=user_id)


@router.patch(
    "/admin/case-managers/{user_id}",
    response_model=CaseManagerUpdateResponse,
    summary="Update Case Manager",
)
async def update_case_manager(
    user_id: uuid.UUID,
    payload: CaseManagerAdminUpdate,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("staff:cm:update")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseManagerUpdateResponse:
    return await service.update_case_manager(
        db, principal=principal, user_id=user_id, payload=payload, meta=meta
    )


@router.get(
    "/admin/case-managers/{user_id}/cases",
    response_model=CaseManagerCasesResponse,
    summary="List Case Manager Assigned Cases",
)
async def list_case_manager_cases(
    user_id: uuid.UUID,
    active_only: bool = Query(default=True),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("staff:cm:read")),
) -> CaseManagerCasesResponse:
    return await service.list_case_manager_cases(
        db, user_id=user_id, active_only=active_only, limit=limit, offset=offset
    )


@router.get(
    "/case-manager/me/dashboard",
    response_model=CaseManagerMeDashboardResponse,
    summary="Case Manager Portal Dashboard",
)
async def get_my_dashboard(
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_roles(RoleCode.CASE_MANAGER)),
) -> CaseManagerMeDashboardResponse:
    return await service.get_my_dashboard(db, principal=principal)