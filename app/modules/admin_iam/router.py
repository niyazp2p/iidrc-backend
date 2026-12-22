import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import AuthenticatedPrincipal, RoleScope, UserStatus, require_permission
from app.modules.admin_iam import service
from app.modules.admin_iam.schemas import (
    AdminDelegationGrantRequest,
    AdminDelegationListResponse,
    AdminUserDetailResponse,
    AdminUserListResponse,
    ForceLogoutRequest,
    ForceLogoutResponse,
    MessageResponse,
    PermissionResponse,
    RoleAssignmentRequest,
    RoleAssignmentResponse,
    RoleCreateRequest,
    RolePermissionUpdateRequest,
    RoleResponse,
    RoleRevokeResponse,
    StaffPromoteRequest,
    StaffPromoteResponse,
    StaffUserCreateRequest,
    StaffUserCreateResponse,
    UserStatusUpdateRequest,
    UserStatusUpdateResponse,
)
from app.modules.auth import emails
from app.modules.auth.dependencies import RequestMeta, get_request_meta

router = APIRouter()


def _dispatch_email(dispatch: service.AdminEmailDispatch | None) -> bool:
    if dispatch is None:
        return False
    if dispatch.kind == "staff_welcome":
        return emails.enqueue_staff_welcome_email(**dispatch.kwargs) is not None
    if dispatch.kind == "role_promoted":
        return emails.enqueue_role_promoted_email(**dispatch.kwargs) is not None
    return False


# ---------------------------------------------------------------------------
# Identity Management
# ---------------------------------------------------------------------------


@router.post(
    "/admin/users",
    response_model=StaffUserCreateResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    tags=["Identity Management"],
    summary="Create Staff User",
)
async def create_staff_user(
    payload: StaffUserCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("iam:users:create")),
    meta: RequestMeta = Depends(get_request_meta),
) -> StaffUserCreateResponse:
    resp, dispatch = await service.create_staff_user(
        db, principal=principal, payload=payload, meta=meta
    )
    resp.email_queued = _dispatch_email(dispatch)
    return resp


# ---------------------------------------------------------------------------
# Admin User Management
# ---------------------------------------------------------------------------


@router.get(
    "/admin/users",
    response_model=AdminUserListResponse,
    tags=["Admin User Management"],
    summary="List Users",
)
async def list_users(
    search: str | None = Query(default=None, max_length=160),
    role_code: str | None = Query(default=None, max_length=64),
    scope: RoleScope | None = Query(default=None),
    user_status: UserStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("iam:users:read")),
) -> AdminUserListResponse:
    return await service.list_users(
        db,
        search=search,
        role_code=role_code,
        scope=scope,
        status=user_status,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/admin/users/{user_id}",
    response_model=AdminUserDetailResponse,
    tags=["Admin User Management"],
    summary="Get User",
)
async def get_user(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("iam:users:read")),
) -> AdminUserDetailResponse:
    return await service.get_user_detail(db, user_id=user_id)


@router.patch(
    "/admin/users/{user_id}/status",
    response_model=UserStatusUpdateResponse,
    tags=["Admin User Management"],
    summary="Update User Status",
)
async def update_user_status(
    user_id: uuid.UUID,
    payload: UserStatusUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_permission("iam:users:status:update")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> UserStatusUpdateResponse:
    return await service.update_user_status(
        db, principal=principal, user_id=user_id, payload=payload, meta=meta
    )


@router.delete(
    "/admin/users/{user_id}/roles/{role_id}",
    response_model=RoleRevokeResponse,
    tags=["Admin User Management"],
    summary="Revoke User Role",
)
async def revoke_user_role(
    user_id: uuid.UUID,
    role_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("iam:roles:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> RoleRevokeResponse:
    return await service.revoke_user_role(
        db, principal=principal, user_id=user_id, role_id=role_id, meta=meta
    )


@router.post(
    "/admin/users/{user_id}/promote",
    response_model=StaffPromoteResponse,
    response_model_exclude_none=True,
    tags=["Admin User Management"],
    summary="Promote Staff User (Role-Bound ID Rotation)",
)
async def promote_staff_user(
    user_id: uuid.UUID,
    payload: StaffPromoteRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("iam:users:promote")),
    meta: RequestMeta = Depends(get_request_meta),
) -> StaffPromoteResponse:
    resp, dispatch = await service.promote_staff_user(
        db, principal=principal, user_id=user_id, payload=payload, meta=meta
    )
    resp.email_queued = _dispatch_email(dispatch)
    return resp


@router.post(
    "/admin/users/{user_id}/force-logout",
    response_model=ForceLogoutResponse,
    tags=["Admin User Management"],
    summary="Force Logout User",
)
async def force_logout_user(
    user_id: uuid.UUID,
    payload: ForceLogoutRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_permission("iam:users:force_logout")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> ForceLogoutResponse:
    return await service.force_logout_user(
        db, principal=principal, user_id=user_id, reason=payload.reason, meta=meta
    )


# ---------------------------------------------------------------------------
# Role Management
# ---------------------------------------------------------------------------


@router.get(
    "/admin/roles",
    response_model=list[RoleResponse],
    tags=["Role Management"],
    summary="List Roles",
)
async def list_roles(
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("iam:roles:manage")),
) -> list[RoleResponse]:
    return await service.list_roles(db)


@router.post(
    "/admin/roles",
    response_model=RoleResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Role Management"],
    summary="Create Role",
)
async def create_role(
    payload: RoleCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("iam:roles:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> RoleResponse:
    return await service.create_role(db, principal=principal, payload=payload, meta=meta)


@router.get(
    "/admin/permissions",
    response_model=list[PermissionResponse],
    tags=["Role Management"],
    summary="List Permissions",
)
async def list_permissions(
    namespace: str | None = Query(default=None, max_length=48),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(require_permission("iam:roles:manage")),
) -> list[PermissionResponse]:
    return await service.list_permissions(db, namespace=namespace)


@router.put(
    "/admin/roles/{role_id}/permissions",
    response_model=RoleResponse,
    tags=["Role Management"],
    summary="Set Role Permissions",
)
async def set_role_permissions(
    role_id: uuid.UUID,
    payload: RolePermissionUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("iam:roles:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> RoleResponse:
    return await service.set_role_permissions(
        db,
        principal=principal,
        role_id=role_id,
        permission_codes=payload.permission_codes,
        meta=meta,
    )


# ---------------------------------------------------------------------------
# Role Assignment
# ---------------------------------------------------------------------------


@router.post(
    "/admin/users/{target_user_id}/roles",
    response_model=RoleAssignmentResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Role Assignment"],
    summary="Assign User Role",
)
async def assign_user_role(
    target_user_id: uuid.UUID,
    payload: RoleAssignmentRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("iam:roles:manage")),
    meta: RequestMeta = Depends(get_request_meta),
) -> RoleAssignmentResponse:
    return await service.assign_user_role(
        db,
        principal=principal,
        target_user_id=target_user_id,
        payload=payload,
        meta=meta,
    )


# ---------------------------------------------------------------------------
# Admin Delegations
# ---------------------------------------------------------------------------


@router.post(
    "/admin/users/{target_user_id}/delegations",
    response_model=AdminDelegationListResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Admin Delegations"],
    summary="Grant Admin Delegations",
)
async def grant_admin_delegations(
    target_user_id: uuid.UUID,
    payload: AdminDelegationGrantRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_permission("iam:delegations:manage")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> AdminDelegationListResponse:
    return await service.grant_admin_delegations(
        db,
        principal=principal,
        target_user_id=target_user_id,
        payload=payload,
        meta=meta,
    )


@router.get(
    "/admin/users/{target_user_id}/delegations",
    response_model=AdminDelegationListResponse,
    tags=["Admin Delegations"],
    summary="Get Admin Delegations",
)
async def get_admin_delegations(
    target_user_id: uuid.UUID,
    include_revoked: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(
        require_permission("iam:delegations:manage")
    ),
) -> AdminDelegationListResponse:
    return await service.get_admin_delegations(
        db,
        target_user_id=target_user_id,
        include_revoked=include_revoked,
    )


@router.delete(
    "/admin/users/{target_user_id}/delegations/{permission_code}",
    response_model=MessageResponse,
    tags=["Admin Delegations"],
    summary="Revoke Admin Delegation",
)
async def revoke_admin_delegation(
    target_user_id: uuid.UUID,
    permission_code: str,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_permission("iam:delegations:manage")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> MessageResponse:
    return await service.revoke_admin_delegation(
        db,
        principal=principal,
        target_user_id=target_user_id,
        permission_code=permission_code,
        meta=meta,
    )