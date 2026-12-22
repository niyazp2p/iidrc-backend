import os
import sys

from sqlalchemy import func, select

from app.core.audit import AuditEvent, write_audit_log_sync
from app.core.config import settings
from app.core.database import get_sync_db
from app.core.id_generator import format_staff_code, next_sequence_value_sync
from app.core.rbac import RoleCode, RoleScope, UserStatus
from app.core.security import get_password_hash

# Register ORM models so SQLAlchemy metadata/mappers resolve all FKs (e.g., client_orgs.id)
from app.modules.admin_iam import models as admin_iam_models  # noqa: F401
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.arbitrators import models as arbitrators_models  # noqa: F401
from app.modules.audit import models as audit_models  # noqa: F401
from app.modules.auth import models as auth_models  # noqa: F401
from app.modules.case_imports import models as case_imports_models  # noqa: F401
from app.modules.case_managers import models as case_managers_models  # noqa: F401
from app.modules.cases import models as cases_models  # noqa: F401
from app.modules.hearings import models as hearings_models  # noqa: F401
from app.modules.invoicing import models as invoicing_models  # noqa: F401
from app.modules.jobs import models as jobs_models  # noqa: F401
from app.modules.leads import models as leads_models  # noqa: F401
from app.modules.notices import models as notices_models  # noqa: F401
from app.modules.platform_users import models as platform_users_models  # noqa: F401
from app.modules.vault import models as vault_models  # noqa: F401
from app.modules.workflow import models as workflow_models  # noqa: F401


def _parse_bool(value: object, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _resolve_must_change_password() -> bool:
    env_val = os.getenv("SEED_SUPERADMIN_MUST_CHANGE_PASSWORD")
    if env_val is not None and env_val.strip() != "":
        return _parse_bool(env_val, default=True)
    return _parse_bool(
        getattr(settings, "SEED_SUPERADMIN_MUST_CHANGE_PASSWORD", True),
        default=True,
    )


def seed_superadmin() -> None:
    env_email = os.getenv("SEED_SUPERADMIN_EMAIL")
    raw_email = (
        env_email.strip()
        if env_email and env_email.strip()
        else getattr(settings, "SEED_SUPERADMIN_EMAIL", "superadmin@iidrc.com")
    )
    email = raw_email.strip().lower()

    env_password = os.getenv("SEED_SUPERADMIN_PASSWORD")
    password = (
        env_password
        if env_password is not None and env_password != ""
        else getattr(settings, "SEED_SUPERADMIN_PASSWORD", "")
    )

    env_name = os.getenv("SEED_SUPERADMIN_NAME")
    full_name = (
        env_name.strip()
        if env_name and env_name.strip()
        else getattr(settings, "SEED_SUPERADMIN_NAME", "IIDRC Super Admin")
    ).strip()

    must_change = _resolve_must_change_password()

    with get_sync_db() as session:
        existing_sa = session.execute(
            select(User.staff_code, User.email)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(Role.code == RoleCode.SUPER_ADMIN.value)
            .limit(1)
        ).first()

        if existing_sa is not None:
            print(
                f"[seed_superadmin] Super Admin already exists "
                f"({existing_sa.staff_code} / {existing_sa.email}); skipping."
            )
            return

        if not password or len(password) < 10:
            print(
                "[seed_superadmin] ERROR: Set SEED_SUPERADMIN_PASSWORD (min 10 chars) "
                "in .env or environment variables before bootstrapping.",
                file=sys.stderr,
            )
            sys.exit(1)

        email_taken = session.execute(
            select(User.id).where(func.lower(User.email) == email).limit(1)
        ).scalar_one_or_none()
        if email_taken is not None:
            print(
                f"[seed_superadmin] ERROR: Email '{email}' already belongs to a non-Super-Admin user.",
                file=sys.stderr,
            )
            sys.exit(1)

        sa_role = session.execute(
            select(Role).where(Role.code == RoleCode.SUPER_ADMIN.value)
        ).scalar_one_or_none()
        if sa_role is None:
            print(
                "[seed_superadmin] ERROR: SUPER_ADMIN role missing. Run "
                "'python -m app.scripts.seed_rbac' first.",
                file=sys.stderr,
            )
            sys.exit(1)

        seq = next_sequence_value_sync(session, "STAFF:SA")
        staff_code = format_staff_code(RoleCode.SUPER_ADMIN.value, seq)

        user = User(
            email=email,
            full_name=full_name,
            password_hash=get_password_hash(password),
            staff_code=staff_code,
            scope=RoleScope.PLATFORM.value,
            status=UserStatus.ACTIVE.value,
            token_version=1,
            must_change_password=must_change,
        )
        session.add(user)
        session.flush()

        session.add(
            UserRole(
                user_id=user.id,
                role_id=sa_role.id,
                assigned_by_id=None,
            )
        )

        write_audit_log_sync(
            session,
            AuditEvent(
                entity_type="USER",
                entity_id=str(user.id),
                action="SYSTEM_SEED_SUPERADMIN",
                actor_id=None,
                actor_staff_code_snapshot="SYSTEM",
                actor_role_snapshot="SYSTEM",
                reason="Initial Super Admin bootstrap via seed_superadmin.py",
                new_value={
                    "staff_code": staff_code,
                    "email": email,
                    "role": RoleCode.SUPER_ADMIN.value,
                    "must_change_password": must_change,
                },
            ),
        )

    print(
        f"[seed_superadmin] Created {staff_code} ({email}) "
        f"[must_change_password={must_change}]."
    )


if __name__ == "__main__":
    seed_superadmin()