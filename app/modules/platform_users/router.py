import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    UserStatus,
    require_any_permission,
    require_client_permission,
    require_permission,
)
from app.modules.auth import emails
from app.modules.auth.dependencies import RequestMeta, get_request_meta
from app.modules.platform_users import service
from app.modules.platform_users.models import ClientOrgType, EmpanelmentStatus
from app.modules.platform_users.schemas import (
    ArbitratorCreateRequest,
    ArbitratorCreateResponse,
    ArbitratorDetailResponse,
    ArbitratorListResponse,
    ArbitratorUpdateRequest,
    ClaimantOrgUserAttachRequest,
    ClaimantOrgUserAttachResponse,
    ClaimantOrgUserUpdateRequest,
    ClaimantOrgUserUpdateResponse,
    ClientOrgCreateRequest,
    ClientOrgDetailResponse,
    ClientOrgListResponse,
    ClientOrgUpdateRequest,
    ClientSelfOrgResponse,
    ClientTeamListResponse,
    RespondentListResponse,
)

router = APIRouter(prefix="/admin/platform-users", tags=["Platform Users"])
client_router = APIRouter(prefix="/client/me", tags=["Client Portal"])


@router.post(
    "/claimant-orgs",
    response_model=ClientOrgDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Claimant Organization",
)
async def create_claimant_org(
    payload: ClientOrgCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("users:claimants:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ClientOrgDetailResponse:
    return await service.create_claimant_org(
        db, principal=principal, payload=payload, meta=meta
    )


@router.get(
    "/claimant-orgs",
    response_model=ClientOrgListResponse,
    summary="List Claimant Organizations",
)
async def list_claimant_orgs(
    search: str | None = Query(default=None, max_length=160),
    org_type: ClientOrgType | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("users:claimants:manage")),
) -> ClientOrgListResponse:
    return await service.list_claimant_orgs(
        db, search=search, org_type=org_type, is_active=is_active, limit=limit, offset=offset
    )


@router.get(
    "/claimant-orgs/{org_id}",
    response_model=ClientOrgDetailResponse,
    summary="Get Claimant Organization",
)
async def get_claimant_org(
    org_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("users:claimants:manage")),
) -> ClientOrgDetailResponse:
    return await service.get_claimant_org_detail(db, org_id=org_id)


@router.patch(
    "/claimant-orgs/{org_id}",
    response_model=ClientOrgDetailResponse,
    summary="Update Claimant Organization",
)
async def update_claimant_org(
    org_id: uuid.UUID,
    payload: ClientOrgUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("users:claimants:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ClientOrgDetailResponse:
    return await service.update_claimant_org(
        db, principal=principal, org_id=org_id, payload=payload, meta=meta
    )


@router.post(
    "/claimant-orgs/{org_id}/users",
    response_model=ClaimantOrgUserAttachResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    summary="Link or Provision Claimant Org User",
)
async def attach_or_provision_claimant_user(
    org_id: uuid.UUID,
    payload: ClaimantOrgUserAttachRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("users:claimants:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ClaimantOrgUserAttachResponse:
    resp, dispatch = await service.attach_or_provision_claimant_user(
        db, principal=principal, org_id=org_id, payload=payload, meta=meta
    )
    if dispatch is not None:
        resp.email_queued = emails.enqueue_client_welcome_email(**dispatch.kwargs) is not None
    return resp


@router.patch(
    "/claimant-orgs/{org_id}/users/{user_id}",
    response_model=ClaimantOrgUserUpdateResponse,
    summary="Update Role, Status, or Unlink Claimant Org User",
)
async def update_claimant_org_user(
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    payload: ClaimantOrgUserUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("users:claimants:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ClaimantOrgUserUpdateResponse:
    return await service.update_claimant_org_user(
        db,
        principal=principal,
        org_id=org_id,
        user_id=user_id,
        payload=payload,
        meta=meta,
    )


@router.post(
    "/arbitrators",
    response_model=ArbitratorCreateResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    summary="Empanel Arbitrator",
)
async def create_arbitrator(
    payload: ArbitratorCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("users:arbitrators:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ArbitratorCreateResponse:
    resp, dispatch = await service.create_arbitrator(
        db, principal=principal, payload=payload, meta=meta
    )
    resp.email_queued = emails.enqueue_staff_welcome_email(**dispatch.kwargs) is not None
    return resp


@router.get(
    "/arbitrators",
    response_model=ArbitratorListResponse,
    summary="List Arbitrators",
)
async def list_arbitrators(
    search: str | None = Query(default=None, max_length=160),
    expertise_tag: str | None = Query(default=None, max_length=80),
    empanelment_status: EmpanelmentStatus | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("users:arbitrators:manage")),
) -> ArbitratorListResponse:
    return await service.list_arbitrators(
        db,
        search=search,
        expertise_tag=expertise_tag,
        empanelment_status=empanelment_status,
        is_active=is_active,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/arbitrators/{user_id}",
    response_model=ArbitratorDetailResponse,
    summary="Get Arbitrator",
)
async def get_arbitrator(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("users:arbitrators:manage")),
) -> ArbitratorDetailResponse:
    return await service.get_arbitrator_detail(db, user_id=user_id)


@router.patch(
    "/arbitrators/{user_id}",
    response_model=ArbitratorDetailResponse,
    summary="Update Arbitrator",
)
async def update_arbitrator(
    user_id: uuid.UUID,
    payload: ArbitratorUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("users:arbitrators:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> ArbitratorDetailResponse:
    return await service.update_arbitrator(
        db, principal=principal, user_id=user_id, payload=payload, meta=meta
    )


@router.get(
    "/respondents",
    response_model=RespondentListResponse,
    summary="List Respondents",
)
async def list_respondents(
    search: str | None = Query(default=None, max_length=160),
    user_status: UserStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(
        require_any_permission("users:claimants:manage", "cases:read:all")
    ),
) -> RespondentListResponse:
    return await service.list_respondents(
        db, search=search, status=user_status, limit=limit, offset=offset
    )


@client_router.get(
    "/org",
    response_model=ClientSelfOrgResponse,
    summary="Get Own Organization Profile & Assigned Case Managers",
)
async def get_client_self_org(
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_client_permission("client:org:read")),
) -> ClientSelfOrgResponse:
    return await service.get_client_self_org(db, principal=principal)


@client_router.get(
    "/team",
    response_model=ClientTeamListResponse,
    summary="List Own Organization Team (CLIENT_ADMIN)",
)
async def list_client_self_team(
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_client_permission("client:team:read")),
) -> ClientTeamListResponse:
    return await service.list_client_self_team(db, principal=principal)