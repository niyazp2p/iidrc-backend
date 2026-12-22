import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.id_generator import next_staff_code
from app.core.rbac import AuthenticatedPrincipal, RoleCode, RoleScope, UserStatus
from app.core.security import generate_temporary_password, get_password_hash
from app.core.time_utils import UTC, format_ist, utcnow
from app.modules.admin_iam.models import (
    AdminDelegation,
    Permission,
    Role,
    RolePermission,
    StaffCodeHistory,
    User,
    UserRole,
)
from app.modules.admin_iam.schemas import (
    AdminDelegationGrantRequest,
    AdminDelegationItem,
    AdminDelegationListResponse,
    AdminUserDetailResponse,
    AdminUserListItem,
    AdminUserListResponse,
    ForceLogoutResponse,
    MessageResponse,
    PermissionResponse,
    RoleAssignmentRequest,
    RoleAssignmentResponse,
    RoleBrief,
    RoleCreateRequest,
    RoleResponse,
    RoleRevokeResponse,
    StaffCodeHistoryItem,
    StaffPromoteRequest,
    StaffPromoteResponse,
    StaffUserCreateRequest,
    StaffUserCreateResponse,
    UserStatusUpdateRequest,
    UserStatusUpdateResponse,
)
from app.modules.auth.dependencies import (
    RequestMeta,
    is_debug_delivery_enabled,
    load_user_role_codes,
    pick_primary_role,
    revoke_all_user_refresh_tokens,
    validate_new_password_or_raise,
)

_PRIVILEGED_ROLES = {RoleCode.SUPER_ADMIN.value, RoleCode.ADMIN.value}
_STAFF_TIER_ROLES = {
    RoleCode.SUPER_ADMIN.value,
    RoleCode.ADMIN.value,
    RoleCode.CASE_MANAGER.value,
}


@dataclass(slots=True)
class AdminEmailDispatch:
    kind: str
    kwargs: dict[str, Any]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _assert_can_manage_target_roles(
    principal: AuthenticatedPrincipal,
    target_role_codes: set[str] | list[str],
    action_label: str,
) -> None:
    if principal.is_super_admin:
        return
    if set(target_role_codes) & _PRIVILEGED_ROLES:
        raise ForbiddenError(
            f"Only a Super Admin can {action_label} for ADMIN or SUPER_ADMIN accounts.",
            code="INSUFFICIENT_PRIVILEGE",
        )


async def _assert_not_last_active_super_admin(
    db: AsyncSession,
    target_user_id: uuid.UUID,
    action_label: str,
) -> None:
    rows = await db.execute(
        select(User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(
            Role.code == RoleCode.SUPER_ADMIN.value,
            User.status == UserStatus.ACTIVE.value,
        )
        .with_for_update(of=User)
    )
    active_sa_ids = [row[0] for row in rows.all()]
    if target_user_id in active_sa_ids and len(active_sa_ids) <= 1:
        raise ConflictError(
            f"Cannot {action_label}: target is the last active Super Admin.",
            code="LAST_SUPER_ADMIN",
        )


async def _load_role_permission_codes_map(
    db: AsyncSession,
    role_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[str]]:
    if not role_ids:
        return {}
    rows = await db.execute(
        select(RolePermission.role_id, Permission.code)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .where(RolePermission.role_id.in_(role_ids))
        .order_by(Permission.code.asc())
    )
    mapping: dict[uuid.UUID, list[str]] = defaultdict(list)
    for role_id, perm_code in rows.all():
        mapping[role_id].append(perm_code)
    return mapping


async def _build_role_response(db: AsyncSession, role: Role) -> RoleResponse:
    perm_map = await _load_role_permission_codes_map(db, [role.id])
    return RoleResponse(
        id=role.id,
        code=role.code,
        name=role.name,
        description=role.description,
        scope=RoleScope(role.scope),
        is_system_role=role.is_system_role,
        permissions=perm_map.get(role.id, []),
        created_at=role.created_at,
        updated_at=role.updated_at,
    )


async def _load_delegations(
    db: AsyncSession,
    target_user_id: uuid.UUID,
    *,
    include_revoked: bool = False,
) -> list[AdminDelegationItem]:
    grantor = aliased(User)
    now = utcnow()
    filters = [AdminDelegation.target_user_id == target_user_id]
    if not include_revoked:
        filters.append(AdminDelegation.revoked_at.is_(None))
        filters.append(
            or_(AdminDelegation.expires_at.is_(None), AdminDelegation.expires_at > now)
        )

    rows = (
        await db.execute(
            select(
                AdminDelegation,
                grantor.staff_code.label("granted_by_staff_code"),
            )
            .outerjoin(grantor, grantor.id == AdminDelegation.granted_by_id)
            .where(*filters)
            .order_by(AdminDelegation.created_at.desc(), AdminDelegation.id.desc())
        )
    ).all()

    items: list[AdminDelegationItem] = []
    for row in rows:
        d = row.AdminDelegation
        active = d.revoked_at is None and (d.expires_at is None or d.expires_at > now)
        items.append(
            AdminDelegationItem(
                id=d.id,
                target_user_id=d.target_user_id,
                permission_code=d.permission_code,
                granted_by_id=d.granted_by_id,
                granted_by_staff_code=row.granted_by_staff_code,
                reason=d.reason,
                expires_at=d.expires_at,
                revoked_at=d.revoked_at,
                revoked_by_id=d.revoked_by_id,
                is_active=active,
                created_at=d.created_at,
            )
        )
    return items


# ---------------------------------------------------------------------------
# 1. Identity Management & Admin User Management
# ---------------------------------------------------------------------------


async def create_staff_user(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: StaffUserCreateRequest,
    meta: RequestMeta,
) -> tuple[StaffUserCreateResponse, AdminEmailDispatch]:
    role_code = payload.role_code.value
    if role_code not in _STAFF_TIER_ROLES:
        raise ValidationDomainError(
            "Staff provisioning supports SUPER_ADMIN, ADMIN, or CASE_MANAGER roles only.",
            code="INVALID_STAFF_ROLE",
        )
    if role_code in _PRIVILEGED_ROLES and not principal.is_super_admin:
        raise ForbiddenError(
            f"Only a Super Admin can provision {role_code} accounts.",
            code="INSUFFICIENT_PRIVILEGE",
        )

    email = payload.email.strip().lower()
    existing = (
        await db.execute(select(User.id).where(func.lower(User.email) == email).limit(1))
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("An account with this email already exists.", code="EMAIL_EXISTS")

    role = (
        await db.execute(select(Role).where(Role.code == role_code))
    ).scalar_one_or_none()
    if role is None:
        raise ValidationDomainError(
            f"System role '{role_code}' is not seeded yet.",
            code="ROLE_NOT_SEEDED",
        )

    if payload.password is not None:
        validate_new_password_or_raise(payload.password)
        temp_password = payload.password
    else:
        temp_password = generate_temporary_password(14)

    staff_code = await next_staff_code(db, role_code)
    user = User(
        email=email,
        phone=payload.phone,
        full_name=payload.full_name,
        password_hash=get_password_hash(temp_password),
        staff_code=staff_code,
        scope=RoleScope.PLATFORM.value,
        status=UserStatus.ACTIVE.value,
        token_version=1,
        must_change_password=True,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "An account with this email or staff code already exists.",
            code="USER_CONFLICT",
        ) from exc

    db.add(
        UserRole(
            user_id=user.id,
            role_id=role.id,
            assigned_by_id=principal.user_id,
        )
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="STAFF_USER_CREATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "email": email,
                "full_name": user.full_name,
                "staff_code": staff_code,
                "role_code": role_code,
                "must_change_password": True,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(user)

    dispatch = AdminEmailDispatch(
        kind="staff_welcome",
        kwargs={
            "to_email": email,
            "full_name": user.full_name,
            "staff_code": staff_code,
            "role_name": role.name,
            "temp_password": temp_password,
            "reference_id": str(user.id),
        },
    )
    return (
        StaffUserCreateResponse(
            id=user.id,
            email=email,
            full_name=user.full_name,
            phone=user.phone,
            staff_code=staff_code,
            scope=RoleScope(user.scope),
            status=UserStatus(user.status),
            roles=[role_code],
            must_change_password=True,
            debug_temporary_password=(
                temp_password if is_debug_delivery_enabled() else None
            ),
            created_at=user.created_at,
            message=f"Staff account {staff_code} provisioned successfully.",
        ),
        dispatch,
    )


async def list_users(
    db: AsyncSession,
    *,
    search: str | None = None,
    role_code: str | None = None,
    scope: RoleScope | None = None,
    status: UserStatus | None = None,
    limit: int = 25,
    offset: int = 0,
) -> AdminUserListResponse:
    filters = []
    if search and search.strip():
        pattern = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                User.email.ilike(pattern, escape="\\"),
                User.full_name.ilike(pattern, escape="\\"),
                User.staff_code.ilike(pattern, escape="\\"),
            )
        )
    if scope is not None:
        filters.append(User.scope == scope.value)
    if status is not None:
        filters.append(User.status == status.value)
    if role_code and role_code.strip():
        role_subq = (
            select(UserRole.user_id)
            .join(Role, Role.id == UserRole.role_id)
            .where(func.upper(Role.code) == role_code.strip().upper())
        )
        filters.append(User.id.in_(role_subq))

    total = int(
        (await db.execute(select(func.count(User.id)).where(*filters))).scalar_one()
    )
    users = (
        (
            await db.execute(
                select(User)
                .where(*filters)
                .order_by(User.created_at.desc(), User.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    user_ids = [u.id for u in users]
    roles_by_user: dict[uuid.UUID, list[str]] = defaultdict(list)
    if user_ids:
        role_rows = await db.execute(
            select(UserRole.user_id, Role.code)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.user_id.in_(user_ids))
            .order_by(Role.code.asc())
        )
        for uid, rcode in role_rows.all():
            roles_by_user[uid].append(rcode)

    items = [
        AdminUserListItem(
            id=u.id,
            email=u.email,
            phone=u.phone,
            full_name=u.full_name,
            staff_code=u.staff_code,
            loan_id=u.loan_id,
            scope=RoleScope(u.scope),
            status=UserStatus(u.status),
            roles=roles_by_user.get(u.id, []),
            must_change_password=u.must_change_password,
            last_login_at=u.last_login_at,
            created_at=u.created_at,
        )
        for u in users
    ]
    return AdminUserListResponse(items=items, total=total, limit=limit, offset=offset)


async def get_user_detail(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
) -> AdminUserDetailResponse:
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("User not found.", code="USER_NOT_FOUND")

    role_rows = (
        await db.execute(
            select(Role)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user.id)
            .order_by(Role.code.asc())
        )
    ).scalars().all()
    roles = [
        RoleBrief(
            id=r.id,
            code=r.code,
            name=r.name,
            scope=RoleScope(r.scope),
            is_system_role=r.is_system_role,
        )
        for r in role_rows
    ]

    active_delegations = await _load_delegations(db, user.id, include_revoked=False)

    promoter = aliased(User)
    hist_rows = (
        await db.execute(
            select(
                StaffCodeHistory,
                promoter.staff_code.label("promoted_by_staff_code"),
            )
            .outerjoin(promoter, promoter.id == StaffCodeHistory.promoted_by_id)
            .where(StaffCodeHistory.user_id == user.id)
            .order_by(StaffCodeHistory.effective_at.desc(), StaffCodeHistory.id.desc())
        )
    ).all()
    history = [
        StaffCodeHistoryItem(
            id=row.StaffCodeHistory.id,
            old_staff_code=row.StaffCodeHistory.old_staff_code,
            new_staff_code=row.StaffCodeHistory.new_staff_code,
            old_role_code=row.StaffCodeHistory.old_role_code,
            new_role_code=row.StaffCodeHistory.new_role_code,
            promoted_by_id=row.StaffCodeHistory.promoted_by_id,
            promoted_by_staff_code=row.promoted_by_staff_code,
            reason=row.StaffCodeHistory.reason,
            effective_at=row.StaffCodeHistory.effective_at,
        )
        for row in hist_rows
    ]

    return AdminUserDetailResponse(
        id=user.id,
        email=user.email,
        phone=user.phone,
        full_name=user.full_name,
        staff_code=user.staff_code,
        loan_id=user.loan_id,
        claimant_org_id=user.claimant_org_id,
        scope=RoleScope(user.scope),
        status=UserStatus(user.status),
        token_version=user.token_version,
        must_change_password=user.must_change_password,
        failed_login_attempts=int(user.failed_login_attempts or 0),
        locked_until=user.locked_until,
        last_login_at=user.last_login_at,
        roles=roles,
        active_delegations=active_delegations,
        staff_code_history=history,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


async def update_user_status(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    user_id: uuid.UUID,
    payload: UserStatusUpdateRequest,
    meta: RequestMeta,
) -> UserStatusUpdateResponse:
    user = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("User not found.", code="USER_NOT_FOUND")

    target_roles = await load_user_role_codes(db, user.id)
    _assert_can_manage_target_roles(principal, target_roles, "update status")

    prev_status = user.status
    new_status = payload.status.value
    if prev_status == new_status:
        return UserStatusUpdateResponse(
            id=user.id,
            staff_code=user.staff_code,
            previous_status=UserStatus(prev_status),
            status=UserStatus(new_status),
            sessions_revoked=False,
            updated_at=user.updated_at,
            message=f"User status is already {new_status}.",
        )

    if (
        prev_status == UserStatus.ACTIVE.value
        and new_status != UserStatus.ACTIVE.value
        and RoleCode.SUPER_ADMIN.value in target_roles
    ):
        await _assert_not_last_active_super_admin(db, user.id, "deactivate or suspend")

    now = utcnow()
    sessions_revoked = False
    user.status = new_status
    if new_status != UserStatus.ACTIVE.value:
        user.token_version += 1
        await revoke_all_user_refresh_tokens(db, user.id, now)
        sessions_revoked = True
    else:
        user.failed_login_attempts = 0
        user.locked_until = None

    clean_reason = payload.reason.strip() if payload.reason else None
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_STATUS_UPDATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value={"status": prev_status, "staff_code": user.staff_code},
            new_value={
                "status": new_status,
                "staff_code": user.staff_code,
                "sessions_revoked": sessions_revoked,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(user)

    return UserStatusUpdateResponse(
        id=user.id,
        staff_code=user.staff_code,
        previous_status=UserStatus(prev_status),
        status=UserStatus(new_status),
        sessions_revoked=sessions_revoked,
        updated_at=user.updated_at,
        message=f"User status updated from {prev_status} to {new_status}.",
    )


async def promote_staff_user(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    user_id: uuid.UUID,
    payload: StaffPromoteRequest,
    meta: RequestMeta,
) -> tuple[StaffPromoteResponse, AdminEmailDispatch | None]:
    if user_id == principal.user_id:
        raise ForbiddenError(
            "You cannot promote or rotate your own staff account.",
            code="SELF_PROMOTION_FORBIDDEN",
        )

    target_role_code = payload.target_role_code.value
    if target_role_code not in _STAFF_TIER_ROLES:
        raise ValidationDomainError(
            "Target role must be a staff-tier role (CASE_MANAGER, ADMIN, or SUPER_ADMIN).",
            code="INVALID_PROMOTION_ROLE",
        )

    user = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("User not found.", code="USER_NOT_FOUND")
    if user.scope != RoleScope.PLATFORM.value:
        raise ValidationDomainError(
            "Only PLATFORM staff accounts are eligible for role-bound ID rotation.",
            code="NOT_PLATFORM_STAFF",
        )

    current_roles = await load_user_role_codes(db, user.id)
    _assert_can_manage_target_roles(principal, current_roles, "promote")
    if target_role_code in _PRIVILEGED_ROLES and not principal.is_super_admin:
        raise ForbiddenError(
            f"Only a Super Admin can promote staff to {target_role_code}.",
            code="INSUFFICIENT_PRIVILEGE",
        )

    old_role_code = pick_primary_role(current_roles)
    if old_role_code == target_role_code:
        raise ConflictError(
            f"User already holds the {target_role_code} staff role.",
            code="ROLE_UNCHANGED",
        )

    if (
        RoleCode.SUPER_ADMIN.value in current_roles
        and target_role_code != RoleCode.SUPER_ADMIN.value
    ):
        await _assert_not_last_active_super_admin(db, user.id, "change role of")

    target_role = (
        await db.execute(select(Role).where(Role.code == target_role_code))
    ).scalar_one_or_none()
    if target_role is None:
        raise ValidationDomainError(
            f"System role '{target_role_code}' is not seeded yet.",
            code="ROLE_NOT_SEEDED",
        )

    old_role_obj = (
        await db.execute(select(Role).where(Role.code == old_role_code))
    ).scalar_one_or_none()
    old_role_name = old_role_obj.name if old_role_obj else old_role_code

    now = utcnow()
    clean_reason = payload.reason.strip()
    old_staff_code = user.staff_code or "UNASSIGNED"
    new_staff_code = await next_staff_code(db, target_role_code)
    temp_password = generate_temporary_password(14)

    # Swap staff-tier role rows while preserving any secondary custom roles
    tier_role_ids = (
        (
            await db.execute(
                select(Role.id).where(Role.code.in_(list(_STAFF_TIER_ROLES)))
            )
        )
        .scalars()
        .all()
    )
    if tier_role_ids:
        await db.execute(
            delete(UserRole).where(
                UserRole.user_id == user.id,
                UserRole.role_id.in_(tier_role_ids),
            )
        )
    db.add(
        UserRole(
            user_id=user.id,
            role_id=target_role.id,
            assigned_by_id=principal.user_id,
            assigned_at=now,
        )
    )

    db.add(
        StaffCodeHistory(
            user_id=user.id,
            old_staff_code=old_staff_code,
            new_staff_code=new_staff_code,
            old_role_code=old_role_code,
            new_role_code=target_role_code,
            promoted_by_id=principal.user_id,
            reason=clean_reason,
            effective_at=now,
        )
    )

    user.staff_code = new_staff_code
    user.password_hash = get_password_hash(temp_password)
    user.must_change_password = True
    user.failed_login_attempts = 0
    user.locked_until = None
    user.token_version += 1

    revoked_count = await revoke_all_user_refresh_tokens(db, user.id, now)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_PROMOTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value={"staff_code": old_staff_code, "role_code": old_role_code},
            new_value={
                "staff_code": new_staff_code,
                "role_code": target_role_code,
                "revoked_refresh_tokens": revoked_count,
                "must_change_password": True,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    effective_at_ist = format_ist(now)
    dispatch: AdminEmailDispatch | None = None
    if user.email:
        dispatch = AdminEmailDispatch(
            kind="role_promoted",
            kwargs={
                "to_email": user.email,
                "full_name": user.full_name,
                "old_staff_code": old_staff_code,
                "new_staff_code": new_staff_code,
                "old_role_name": old_role_name,
                "new_role_name": target_role.name,
                "temp_password": temp_password,
                "effective_at_ist": effective_at_ist,
                "reason": clean_reason,
                "reference_id": str(user.id),
            },
        )

    return (
        StaffPromoteResponse(
            id=user.id,
            old_staff_code=old_staff_code,
            new_staff_code=new_staff_code,
            old_role_code=old_role_code,
            new_role_code=target_role_code,
            effective_at=now,
            effective_at_ist=effective_at_ist,
            must_change_password=True,
            debug_temporary_password=(
                temp_password if is_debug_delivery_enabled() else None
            ),
            message=(
                f"Staff ID rotated from {old_staff_code} to {new_staff_code}. "
                "All previous sessions have been revoked."
            ),
        ),
        dispatch,
    )


async def force_logout_user(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    user_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> ForceLogoutResponse:
    user = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("User not found.", code="USER_NOT_FOUND")

    target_roles = await load_user_role_codes(db, user.id)
    if user_id != principal.user_id:
        _assert_can_manage_target_roles(principal, target_roles, "force-logout")

    now = utcnow()
    clean_reason = reason.strip()
    user.token_version += 1
    revoked_count = await revoke_all_user_refresh_tokens(db, user.id, now)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_FORCE_LOGOUT",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            new_value={
                "target_staff_code": user.staff_code,
                "revoked_refresh_tokens": revoked_count,
                "token_version": user.token_version,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return ForceLogoutResponse(
        user_id=user.id,
        staff_code=user.staff_code,
        revoked_refresh_tokens=revoked_count,
        token_version=user.token_version,
        message="All active sessions for the user have been revoked.",
    )


# ---------------------------------------------------------------------------
# 2. Role Management & Assignment
# ---------------------------------------------------------------------------


async def list_roles(db: AsyncSession) -> list[RoleResponse]:
    roles = (
        (await db.execute(select(Role).order_by(Role.is_system_role.desc(), Role.code.asc())))
        .scalars()
        .all()
    )
    perm_map = await _load_role_permission_codes_map(db, [r.id for r in roles])
    return [
        RoleResponse(
            id=r.id,
            code=r.code,
            name=r.name,
            description=r.description,
            scope=RoleScope(r.scope),
            is_system_role=r.is_system_role,
            permissions=perm_map.get(r.id, []),
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in roles
    ]


async def create_role(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: RoleCreateRequest,
    meta: RequestMeta,
) -> RoleResponse:
    existing = (
        await db.execute(select(Role.id).where(Role.code == payload.code).limit(1))
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(f"Role '{payload.code}' already exists.", code="ROLE_EXISTS")

    requested_codes = list(
        dict.fromkeys(c.strip() for c in payload.permission_codes if c and c.strip())
    )
    perm_rows = []
    if requested_codes:
        perm_rows = (
            (await db.execute(select(Permission).where(Permission.code.in_(requested_codes))))
            .scalars()
            .all()
        )
        found_codes = {p.code for p in perm_rows}
        unknown = sorted(set(requested_codes) - found_codes)
        if unknown:
            raise ValidationDomainError(
                f"Unknown permission code(s): {', '.join(unknown)}",
                code="UNKNOWN_PERMISSIONS",
            )

    role = Role(
        code=payload.code,
        name=payload.name,
        description=payload.description.strip() if payload.description else None,
        scope=payload.scope.value,
        is_system_role=False,
    )
    db.add(role)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(f"Role '{payload.code}' already exists.", code="ROLE_EXISTS") from exc

    for perm in perm_rows:
        db.add(RolePermission(role_id=role.id, permission_id=perm.id))

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="ROLE",
            entity_id=str(role.id),
            action="ROLE_CREATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "code": role.code,
                "name": role.name,
                "scope": role.scope,
                "permissions": sorted(p.code for p in perm_rows),
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(role)
    return await _build_role_response(db, role)


async def list_permissions(
    db: AsyncSession,
    *,
    namespace: str | None = None,
) -> list[PermissionResponse]:
    stmt = select(Permission)
    if namespace and namespace.strip():
        stmt = stmt.where(Permission.namespace == namespace.strip().lower())
    rows = (
        await db.execute(stmt.order_by(Permission.namespace.asc(), Permission.code.asc()))
    ).scalars().all()
    return [PermissionResponse.model_validate(r) for r in rows]


async def set_role_permissions(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    role_id: uuid.UUID,
    permission_codes: list[str],
    meta: RequestMeta,
) -> RoleResponse:
    role = (
        await db.execute(select(Role).where(Role.id == role_id).with_for_update())
    ).scalar_one_or_none()
    if role is None:
        raise NotFoundError("Role not found.", code="ROLE_NOT_FOUND")

    if role.code in _PRIVILEGED_ROLES and not principal.is_super_admin:
        raise ForbiddenError(
            f"Only a Super Admin can modify permissions for {role.code}.",
            code="INSUFFICIENT_PRIVILEGE",
        )

    requested_codes = sorted(
        {c.strip() for c in permission_codes if c and c.strip()}
    )
    perm_rows = []
    if requested_codes:
        perm_rows = (
            (await db.execute(select(Permission).where(Permission.code.in_(requested_codes))))
            .scalars()
            .all()
        )
        unknown = sorted(set(requested_codes) - {p.code for p in perm_rows})
        if unknown:
            raise ValidationDomainError(
                f"Unknown permission code(s): {', '.join(unknown)}",
                code="UNKNOWN_PERMISSIONS",
            )

    current_map = await _load_role_permission_codes_map(db, [role.id])
    current_codes = current_map.get(role.id, [])

    if role.code == RoleCode.SUPER_ADMIN.value:
        stripped = sorted(set(current_codes) - set(requested_codes))
        if stripped:
            raise ForbiddenError(
                "Permissions cannot be stripped from the SUPER_ADMIN role.",
                code="SUPER_ADMIN_PERMISSION_LOCKED",
            )

    await db.execute(delete(RolePermission).where(RolePermission.role_id == role.id))
    for perm in perm_rows:
        db.add(RolePermission(role_id=role.id, permission_id=perm.id))

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="ROLE",
            entity_id=str(role.id),
            action="ROLE_PERMISSIONS_UPDATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            old_value={"code": role.code, "permissions": current_codes},
            new_value={"code": role.code, "permissions": requested_codes},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(role)
    return await _build_role_response(db, role)


async def assign_user_role(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    target_user_id: uuid.UUID,
    payload: RoleAssignmentRequest,
    meta: RequestMeta,
) -> RoleAssignmentResponse:
    user = (
        await db.execute(select(User).where(User.id == target_user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("Target user not found.", code="USER_NOT_FOUND")

    if payload.role_id is not None:
        role = await db.get(Role, payload.role_id)
    else:
        role = (
            await db.execute(
                select(Role).where(func.upper(Role.code) == payload.role_code.strip().upper())
            )
        ).scalar_one_or_none()
    if role is None:
        raise NotFoundError("Role not found.", code="ROLE_NOT_FOUND")

    target_roles = await load_user_role_codes(db, user.id)
    _assert_can_manage_target_roles(principal, target_roles, "assign roles")
    if role.code in _PRIVILEGED_ROLES and not principal.is_super_admin:
        raise ForbiddenError(
            f"Only a Super Admin can assign the {role.code} role.",
            code="INSUFFICIENT_PRIVILEGE",
        )

    existing = (
        await db.execute(
            select(UserRole).where(
                UserRole.user_id == user.id,
                UserRole.role_id == role.id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(
            f"User already has the {role.code} role.",
            code="ROLE_ALREADY_ASSIGNED",
        )

    now = utcnow()
    db.add(
        UserRole(
            user_id=user.id,
            role_id=role.id,
            assigned_by_id=principal.user_id,
            assigned_at=now,
        )
    )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_ROLE_ASSIGNED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "target_staff_code": user.staff_code,
                "role_id": str(role.id),
                "role_code": role.code,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return RoleAssignmentResponse(
        user_id=user.id,
        role_id=role.id,
        role_code=role.code,
        assigned_at=now,
        message=f"Role {role.code} assigned successfully.",
    )


async def revoke_user_role(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    user_id: uuid.UUID,
    role_id: uuid.UUID,
    meta: RequestMeta,
) -> RoleRevokeResponse:
    user = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("User not found.", code="USER_NOT_FOUND")

    role = await db.get(Role, role_id)
    if role is None:
        raise NotFoundError("Role not found.", code="ROLE_NOT_FOUND")

    target_roles = await load_user_role_codes(db, user.id)
    _assert_can_manage_target_roles(principal, target_roles, "revoke roles")
    if role.code in _PRIVILEGED_ROLES and not principal.is_super_admin:
        raise ForbiddenError(
            f"Only a Super Admin can revoke the {role.code} role.",
            code="INSUFFICIENT_PRIVILEGE",
        )

    if role.code == RoleCode.SUPER_ADMIN.value:
        await _assert_not_last_active_super_admin(db, user.id, "revoke SUPER_ADMIN from")

    link = (
        await db.execute(
            select(UserRole).where(
                UserRole.user_id == user.id,
                UserRole.role_id == role.id,
            )
        )
    ).scalar_one_or_none()
    if link is None:
        raise NotFoundError("User does not hold this role.", code="ROLE_NOT_ASSIGNED")

    await db.delete(link)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="USER",
            entity_id=str(user.id),
            action="USER_ROLE_REVOKED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            old_value={
                "target_staff_code": user.staff_code,
                "role_id": str(role.id),
                "role_code": role.code,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return RoleRevokeResponse(
        user_id=user.id,
        role_id=role.id,
        role_code=role.code,
        message=f"Role {role.code} revoked successfully.",
    )


# ---------------------------------------------------------------------------
# 3. Admin Delegations
# ---------------------------------------------------------------------------


async def grant_admin_delegations(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    target_user_id: uuid.UUID,
    payload: AdminDelegationGrantRequest,
    meta: RequestMeta,
) -> AdminDelegationListResponse:
    if target_user_id == principal.user_id and not principal.is_super_admin:
        raise ForbiddenError(
            "You cannot delegate permissions to yourself.",
            code="SELF_DELEGATION_FORBIDDEN",
        )

    user = (
        await db.execute(select(User).where(User.id == target_user_id).with_for_update())
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("Target user not found.", code="USER_NOT_FOUND")
    if user.scope != RoleScope.PLATFORM.value:
        raise ValidationDomainError(
            "Admin delegations can only be granted to PLATFORM staff.",
            code="NOT_PLATFORM_STAFF",
        )

    target_roles = await load_user_role_codes(db, user.id)
    if RoleCode.SUPER_ADMIN.value in target_roles:
        raise ConflictError(
            "Super Admins already possess all permissions.",
            code="DELEGATION_UNNECESSARY",
        )

    now = utcnow()
    expires_at = _ensure_utc(payload.expires_at)
    if expires_at is not None and expires_at <= now:
        raise ValidationDomainError(
            "Delegation expiry must be in the future.",
            code="INVALID_EXPIRY",
        )

    existing_perms = (
        (
            await db.execute(
                select(Permission.code).where(
                    Permission.code.in_(payload.permission_codes)
                )
            )
        )
        .scalars()
        .all()
    )
    unknown = sorted(set(payload.permission_codes) - set(existing_perms))
    if unknown:
        raise ValidationDomainError(
            f"Unknown permission code(s): {', '.join(unknown)}",
            code="UNKNOWN_PERMISSIONS",
        )

    if not principal.is_super_admin:
        unheld = [c for c in payload.permission_codes if not principal.has_permission(c)]
        if unheld:
            raise ForbiddenError(
                f"You cannot delegate permission(s) you do not hold: {', '.join(unheld)}",
                code="INSUFFICIENT_PRIVILEGE",
            )

    # Close expired-but-unrevoked rows so partial unique index (revoked_at IS NULL) stays clean
    unrevoked_rows = (
        (
            await db.execute(
                select(AdminDelegation).where(
                    AdminDelegation.target_user_id == user.id,
                    AdminDelegation.permission_code.in_(payload.permission_codes),
                    AdminDelegation.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    already_active: list[str] = []
    for row in unrevoked_rows:
        if row.expires_at is not None and row.expires_at <= now:
            row.revoked_at = now
            row.revoked_by_id = principal.user_id
        else:
            already_active.append(row.permission_code)

    if already_active:
        raise ConflictError(
            f"Permission(s) already actively delegated: {', '.join(sorted(already_active))}",
            code="DELEGATION_EXISTS",
        )
    await db.flush()

    clean_reason = payload.reason.strip()
    for code in payload.permission_codes:
        db.add(
            AdminDelegation(
                target_user_id=user.id,
                permission_code=code,
                granted_by_id=principal.user_id,
                reason=clean_reason,
                expires_at=expires_at,
                created_at=now,
            )
        )

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="ADMIN_DELEGATION",
            entity_id=str(user.id),
            action="ADMIN_DELEGATION_GRANTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            new_value={
                "target_staff_code": user.staff_code,
                "permission_codes": payload.permission_codes,
                "expires_at": expires_at.isoformat() if expires_at else None,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    items = await _load_delegations(db, user.id, include_revoked=False)
    return AdminDelegationListResponse(target_user_id=user.id, items=items)


async def get_admin_delegations(
    db: AsyncSession,
    *,
    target_user_id: uuid.UUID,
    include_revoked: bool = False,
) -> AdminDelegationListResponse:
    exists = (
        await db.execute(select(User.id).where(User.id == target_user_id).limit(1))
    ).scalar_one_or_none()
    if exists is None:
        raise NotFoundError("Target user not found.", code="USER_NOT_FOUND")
    items = await _load_delegations(db, target_user_id, include_revoked=include_revoked)
    return AdminDelegationListResponse(target_user_id=target_user_id, items=items)


async def revoke_admin_delegation(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    target_user_id: uuid.UUID,
    permission_code: str,
    meta: RequestMeta,
) -> MessageResponse:
    user = await db.get(User, target_user_id)
    if user is None:
        raise NotFoundError("Target user not found.", code="USER_NOT_FOUND")

    delegation = (
        await db.execute(
            select(AdminDelegation)
            .where(
                AdminDelegation.target_user_id == target_user_id,
                AdminDelegation.permission_code == permission_code.strip(),
                AdminDelegation.revoked_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if delegation is None:
        raise NotFoundError(
            f"No active delegation found for '{permission_code}'.",
            code="DELEGATION_NOT_FOUND",
        )

    now = utcnow()
    delegation.revoked_at = now
    delegation.revoked_by_id = principal.user_id

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="ADMIN_DELEGATION",
            entity_id=str(delegation.id),
            action="ADMIN_DELEGATION_REVOKED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            old_value={
                "target_user_id": str(user.id),
                "target_staff_code": user.staff_code,
                "permission_code": delegation.permission_code,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    return MessageResponse(message=f"Delegation '{permission_code}' revoked successfully.")