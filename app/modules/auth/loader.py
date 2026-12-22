import uuid

from fastapi import Request
from sqlalchemy import or_, select

from app.core.database import AsyncSessionLocal
from app.core.rbac import AuthenticatedPrincipal, RoleScope, UserStatus
from app.core.time_utils import utcnow
from app.modules.admin_iam.models import (
    AdminDelegation,
    Permission,
    Role,
    RolePermission,
    User,
    UserRole,
)


async def load_principal(
    payload: dict, request: Request
) -> AuthenticatedPrincipal | None:
    """
    Loads fresh user state, assigned roles, role permissions, and active
    delegations from PostgreSQL on each authenticated request.
    """
    sub = payload.get("sub")
    if not sub:
        return None
    try:
        user_id = uuid.UUID(str(sub))
    except (ValueError, TypeError):
        return None

    async with AsyncSessionLocal() as session:
        user = await session.get(User, user_id)
        if user is None:
            return None

        role_rows = await session.execute(
            select(Role.code)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user.id)
        )
        roles = {row[0] for row in role_rows.all()}

        perm_rows = await session.execute(
            select(Permission.code)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .join(UserRole, UserRole.role_id == RolePermission.role_id)
            .where(UserRole.user_id == user.id)
        )
        permissions = {row[0] for row in perm_rows.all()}

        now = utcnow()
        delegation_rows = await session.execute(
            select(AdminDelegation.permission_code).where(
                AdminDelegation.target_user_id == user.id,
                AdminDelegation.revoked_at.is_(None),
                or_(
                    AdminDelegation.expires_at.is_(None),
                    AdminDelegation.expires_at > now,
                ),
            )
        )
        delegated_permissions = {row[0] for row in delegation_rows.all()}

    return AuthenticatedPrincipal(
        user_id=user.id,
        email=user.email,
        full_name=user.full_name,
        staff_code=user.staff_code,
        scope=RoleScope(user.scope),
        status=UserStatus(user.status),
        roles=roles,
        permissions=permissions,
        delegated_permissions=delegated_permissions,
        token_version=user.token_version,
        must_change_password=user.must_change_password,
        claimant_org_id=user.claimant_org_id,
        loan_id=user.loan_id,
    )