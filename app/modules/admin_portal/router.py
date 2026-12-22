from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import AuthenticatedPrincipal, RoleCode, UserStatus, require_any_permission
from app.core.time_utils import format_ist, now_ist, utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.admin_portal.schemas import AdminDashboardResponse
from app.modules.auth.models import PasswordResetRequest, PasswordResetStatus, PasswordResetType
from app.modules.cases.models import Case, CaseManagerAssignment, CaseStatus
from app.modules.jobs.models import BackgroundJob
from app.modules.leads.models import Lead, LeadStatus
from app.modules.platform_users.models import ArbitratorProfile, ClientOrg, EmpanelmentStatus

router = APIRouter(prefix="/admin", tags=["Admin Portal"])


@router.get(
    "/dashboard",
    response_model=AdminDashboardResponse,
    summary="Get Admin Portal KPI Dashboard",
)
async def get_admin_dashboard(
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("cases:read:all", "staff:cm:monitor")
    ),
) -> AdminDashboardResponse:
    now_utc = utcnow()

    case_rows = (
        await db.execute(
            select(Case.status, func.count(Case.id))
            .where(Case.is_deleted.is_(False))
            .group_by(Case.status)
        )
    ).all()
    cases_by_status = {st: int(cnt) for st, cnt in case_rows}

    pending_review_count = cases_by_status.get(CaseStatus.SUBMITTED.value, 0) + cases_by_status.get(
        CaseStatus.UNDER_REVIEW.value, 0
    )
    paused_count = cases_by_status.get(CaseStatus.PAUSED.value, 0)
    archived_count = int(
        (
            await db.execute(
                select(func.count(Case.id)).where(Case.is_deleted.is_(False), Case.is_archived.is_(True))
            )
        ).scalar_one()
    )

    assigned_case_ids = select(CaseManagerAssignment.case_id).where(
        CaseManagerAssignment.is_active.is_(True)
    )
    unassigned_registered_count = int(
        (
            await db.execute(
                select(func.count(Case.id)).where(
                    Case.status == CaseStatus.REGISTERED.value,
                    Case.is_deleted.is_(False),
                    Case.is_archived.is_(False),
                    Case.id.not_in(assigned_case_ids),
                )
            )
        ).scalar_one()
    )

    new_leads_count = int(
        (
            await db.execute(select(func.count(Lead.id)).where(Lead.status == LeadStatus.NEW.value))
        ).scalar_one()
    )

    active_case_managers_count = int(
        (
            await db.execute(
                select(func.count(func.distinct(User.id)))
                .join(UserRole, UserRole.user_id == User.id)
                .join(Role, Role.id == UserRole.role_id)
                .where(Role.code == RoleCode.CASE_MANAGER.value, User.status == UserStatus.ACTIVE.value)
            )
        ).scalar_one()
    )

    active_arbitrators_count = int(
        (
            await db.execute(
                select(func.count(func.distinct(User.id)))
                .join(UserRole, UserRole.user_id == User.id)
                .join(Role, Role.id == UserRole.role_id)
                .outerjoin(ArbitratorProfile, ArbitratorProfile.user_id == User.id)
                .where(
                    Role.code == RoleCode.ARBITRATOR.value,
                    User.status == UserStatus.ACTIVE.value,
                    ArbitratorProfile.is_active.is_(True),
                    ArbitratorProfile.empanelment_status == EmpanelmentStatus.ACTIVE.value,
                )
            )
        ).scalar_one()
    )

    active_claimant_orgs_count = int(
        (
            await db.execute(select(func.count(ClientOrg.id)).where(ClientOrg.is_active.is_(True)))
        ).scalar_one()
    )

    job_rows = (
        await db.execute(select(BackgroundJob.status, func.count(BackgroundJob.id)).group_by(BackgroundJob.status))
    ).all()
    jobs_by_status = {st: int(cnt) for st, cnt in job_rows}

    pending_resets: int | None = None
    if principal.has_permission("iam:password_resets:approve"):
        pending_resets = int(
            (
                await db.execute(
                    select(func.count(PasswordResetRequest.id)).where(
                        PasswordResetRequest.request_type == PasswordResetType.ADMIN_APPROVAL.value,
                        PasswordResetRequest.status == PasswordResetStatus.PENDING.value,
                    )
                )
            ).scalar_one()
        )

    return AdminDashboardResponse(
        generated_at_ist=format_ist(now_ist()),
        cases_by_status=cases_by_status,
        pending_review_count=pending_review_count,
        unassigned_registered_count=unassigned_registered_count,
        paused_count=paused_count,
        archived_count=archived_count,
        new_leads_count=new_leads_count,
        active_case_managers_count=active_case_managers_count,
        active_arbitrators_count=active_arbitrators_count,
        active_claimant_orgs_count=active_claimant_orgs_count,
        jobs_by_status=jobs_by_status,
        pending_password_resets_count=pending_resets,
        requesting_actor_id=principal.user_id,
        snapshot_timestamp=now_utc,
    )