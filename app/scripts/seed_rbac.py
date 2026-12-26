from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.database import get_sync_db
from app.core.rbac import (
    DEFAULT_ROLE_PERMISSIONS,
    PERMISSIONS_CATALOG,
    RoleCode,
    RoleScope,
)
from app.modules.admin_iam.models import Permission, Role, RolePermission

SYSTEM_ROLE_META: dict[RoleCode, tuple[str, RoleScope, str]] = {
    RoleCode.SUPER_ADMIN: (
        "Super Admin",
        RoleScope.PLATFORM,
        "Full institutional authority across IAM, overrides, audit logs, and billing.",
    ),
    RoleCode.ADMIN: (
        "Admin",
        RoleScope.PLATFORM,
        "Manages operations, Case Managers, arbitrators, cases, imports, and MIS.",
    ),
    RoleCode.CASE_MANAGER: (
        "Case Manager",
        RoleScope.PLATFORM,
        "Coordinates assigned arbitration dockets, notices, and hearing scheduling.",
    ),
    RoleCode.ARBITRATOR: (
        "Arbitrator",
        RoleScope.CASE_PARTY,
        "Neutral tribunal member gated by Section 12(1) impartiality declaration.",
    ),
    RoleCode.CLAIMANT: (
        "Claimant",
        RoleScope.CASE_PARTY,
        "NBFC or institutional claimant filing and tracking disputes.",
    ),
    RoleCode.RESPONDENT: (
        "Respondent",
        RoleScope.CASE_PARTY,
        "Borrower or opposite party accessing assigned case via Loan_ID and OTP.",
    ),
    RoleCode.COURIER_VENDOR: (
        "Courier Vendor",
        RoleScope.CASE_PARTY,
        "External legal-notice courier operator scoped strictly to assigned dispatches.",
    ),
}


def seed_rbac() -> None:
    with get_sync_db() as session:
        # 1. Upsert canonical permissions
        for code, description in PERMISSIONS_CATALOG.items():
            namespace = code.split(":", 1)[0]
            stmt = (
                pg_insert(Permission)
                .values(code=code, namespace=namespace, description=description)
                .on_conflict_do_update(
                    index_elements=["code"],
                    set_={"namespace": namespace, "description": description},
                )
            )
            session.execute(stmt)

        # 2. Upsert the 6 built-in system roles
        for role_code, (name, scope, description) in SYSTEM_ROLE_META.items():
            stmt = (
                pg_insert(Role)
                .values(
                    code=role_code.value,
                    name=name,
                    scope=scope.value,
                    description=description,
                    is_system_role=True,
                )
                .on_conflict_do_update(
                    index_elements=["code"],
                    set_={
                        "name": name,
                        "scope": scope.value,
                        "description": description,
                        "is_system_role": True,
                    },
                )
            )
            session.execute(stmt)

        session.flush()

        role_id_by_code = {
            row.code: row.id for row in session.execute(select(Role.code, Role.id)).all()
        }
        perm_id_by_code = {
            row.code: row.id
            for row in session.execute(select(Permission.code, Permission.id)).all()
        }

        # 3. Insert missing default role-permission links (preserves custom edits)
        inserted_links = 0
        for role_code, perm_codes in DEFAULT_ROLE_PERMISSIONS.items():
            role_id = role_id_by_code[role_code.value]
            for perm_code in perm_codes:
                perm_id = perm_id_by_code.get(perm_code)
                if perm_id is None:
                    raise RuntimeError(
                        f"Permission '{perm_code}' in DEFAULT_ROLE_PERMISSIONS is missing from PERMISSIONS_CATALOG."
                    )
                res = session.execute(
                    pg_insert(RolePermission)
                    .values(role_id=role_id, permission_id=perm_id)
                    .on_conflict_do_nothing(index_elements=["role_id", "permission_id"])
                )
                inserted_links += int(res.rowcount or 0)

    print(
        f"[seed_rbac] Synced {len(PERMISSIONS_CATALOG)} permissions, "
        f"{len(SYSTEM_ROLE_META)} system roles, and added {inserted_links} new links."
    )


if __name__ == "__main__":
    seed_rbac()