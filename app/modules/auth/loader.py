import uuid
from datetime import datetime, timezone

from fastapi import Request
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.core.rbac import (
    AuthenticatedPrincipal,
    RoleScope,
    UserStatus,
)
from app.modules.admin_iam.models import (
    AdminDelegation,
    Permission,
    Role,
    RolePermission,
    User,
    UserRole,
)
from app.modules.platform_users.models import ClientOrg
from app.modules.vendors.models import CourierVendor, VendorStatus


async def load_principal(
    payload: dict,
    request: Request,
) -> AuthenticatedPrincipal | None:
    """
    Loads fresh user identity, roles, permissions, active delegations,
    ClientOrg status/metadata, and CourierVendor status/metadata from
    PostgreSQL on every authenticated request.
    Registered in app/main.py via register_principal_loader(load_principal).
    """
    raw_sub = payload.get("sub")
    if not raw_sub:
        return None
    try:
        user_id = uuid.UUID(str(raw_sub))
    except (ValueError, TypeError):
        return None

    now = datetime.now(timezone.utc)

    async with AsyncSessionLocal() as db:
        user = (
            await db.execute(select(User).where(User.id == user_id).limit(1))
        ).scalar_one_or_none()
        if user is None:
            return None

        # 1. Roles
        role_rows = (
            await db.execute(
                select(Role.code)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(UserRole.user_id == user.id)
            )
        ).scalars().all()
        roles = set(role_rows)

        # 2. Permissions granted via assigned roles
        perm_rows = (
            await db.execute(
                select(Permission.code)
                .join(RolePermission, RolePermission.permission_id == Permission.id)
                .join(UserRole, UserRole.role_id == RolePermission.role_id)
                .where(UserRole.user_id == user.id)
            )
        ).scalars().all()
        permissions = set(perm_rows)

        # 3. Active, non-revoked, non-expired temporary admin delegations
        delegated_rows = (
            await db.execute(
                select(AdminDelegation.permission_code).where(
                    AdminDelegation.target_user_id == user.id,
                    AdminDelegation.revoked_at.is_(None),
                    AdminDelegation.expires_at > now,
                )
            )
        ).scalars().all()
        delegated_permissions = set(delegated_rows)

        # 4. ClientOrg kill switch & metadata (fails closed if org row is missing)
        client_org_is_active = True
        client_org_name: str | None = None
        client_org_code: str | None = None
        if user.claimant_org_id is not None:
            org_row = (
                await db.execute(
                    select(
                        ClientOrg.is_active,
                        ClientOrg.name,
                        ClientOrg.code,
                    ).where(ClientOrg.id == user.claimant_org_id)
                )
            ).one_or_none()
            if org_row is None:
                client_org_is_active = False
            else:
                client_org_is_active = bool(org_row[0])
                client_org_name = org_row[1]
                client_org_code = org_row[2]

        # 5. CourierVendor kill switch & metadata (fails closed if missing or non-ACTIVE)
        vendor_id = getattr(user, "vendor_id", None)
        vendor_is_active = True
        vendor_code: str | None = None
        vendor_name: str | None = None
        if vendor_id is not None:
            vendor_row = (
                await db.execute(
                    select(
                        CourierVendor.status,
                        CourierVendor.vendor_code,
                        CourierVendor.brand_name,
                        CourierVendor.legal_entity_name,
                    ).where(CourierVendor.id == vendor_id)
                )
            ).one_or_none()
            if vendor_row is None:
                vendor_is_active = False
            else:
                vendor_is_active = vendor_row[0] == VendorStatus.ACTIVE.value
                vendor_code = vendor_row[1]
                vendor_name = vendor_row[2] or vendor_row[3]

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
            token_version=int(user.token_version or 1),
            must_change_password=bool(user.must_change_password),
            claimant_org_id=user.claimant_org_id,
            client_org_role=getattr(user, "client_org_role", None),
            client_org_is_active=client_org_is_active,
            client_org_name=client_org_name,
            client_org_code=client_org_code,
            vendor_id=vendor_id,
            vendor_is_active=vendor_is_active,
            vendor_code=vendor_code,
            vendor_name=vendor_name,
            loan_id=user.loan_id,
        )