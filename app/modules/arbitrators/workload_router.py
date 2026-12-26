import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import NotFoundError
from app.core.rbac import require_permission
from app.modules.admin_iam.models import User
from app.modules.arbitrators.models import (
    ArbitratorAssignment,
    ArbitratorAssignmentStatus,
    NeutralityDeclaration,
)
from app.modules.platform_users.models import ArbitratorProfile
from app.modules.arbitrators.workload_schemas import (
    ArbitratorCaseAssignmentSummary,
    ArbitratorWorkloadItem,
    ArbitratorWorkloadResponse,
    ArbitratorWorkloadSummary,
)
from app.modules.cases.models import Case

admin_arbitrators_router = APIRouter(
    prefix="/admin/arbitrators",
    tags=["Arbitrators (Admin Workload)"],
)

_ACTIVE_LOAD_STATUSES = (
    ArbitratorAssignmentStatus.INVITED.value,
    ArbitratorAssignmentStatus.ACCEPTED.value,
)


def _max_dt(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if a >= b else b


@admin_arbitrators_router.get(
    "/workload",
    response_model=ArbitratorWorkloadResponse,
    dependencies=[Depends(require_permission("users:arbitrators:manage"))],
)
async def get_arbitrators_workload(
    search: str | None = Query(default=None, max_length=120),
    expertise_tag: str | None = Query(default=None, max_length=100),
    empanelment_status: str | None = Query(default=None, max_length=24),
    overloaded_only: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> ArbitratorWorkloadResponse:
    stmt = (
        select(User, ArbitratorProfile)
        .join(ArbitratorProfile, ArbitratorProfile.user_id == User.id)
    )

    if empanelment_status and empanelment_status.strip():
        stmt = stmt.where(
            ArbitratorProfile.empanelment_status == empanelment_status.strip().upper()
        )
    if expertise_tag and expertise_tag.strip():
        stmt = stmt.where(
            ArbitratorProfile.expertise_tags.contains([expertise_tag.strip()])
        )
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                User.full_name.ilike(pattern),
                User.email.ilike(pattern),
                User.staff_code.ilike(pattern),
                ArbitratorProfile.bar_council_no.ilike(pattern),
                ArbitratorProfile.city.ilike(pattern),
            )
        )

    rows = (await db.execute(stmt.order_by(User.full_name.asc()))).all()
    user_ids = [u.id for u, _ in rows]

    counts_by_user: dict[uuid.UUID, dict[str, int]] = {
        uid: {
            "INVITED": 0,
            "ACCEPTED": 0,
            "DECLINED": 0,
            "RECUSED": 0,
            "REMOVED": 0,
            "pending_decl": 0,
        }
        for uid in user_ids
    }
    last_activity_by_user: dict[uuid.UUID, datetime | None] = {
        uid: None for uid in user_ids
    }

    if user_ids:
        assign_rows = (
            await db.execute(
                select(
                    ArbitratorAssignment.arbitrator_user_id,
                    ArbitratorAssignment.status,
                    ArbitratorAssignment.vault_unlocked,
                    ArbitratorAssignment.responded_at,
                    ArbitratorAssignment.created_at,
                    func.count(ArbitratorAssignment.id),
                    func.max(ArbitratorAssignment.responded_at),
                    func.max(ArbitratorAssignment.created_at),
                )
                .where(ArbitratorAssignment.arbitrator_user_id.in_(user_ids))
                .group_by(
                    ArbitratorAssignment.arbitrator_user_id,
                    ArbitratorAssignment.status,
                    ArbitratorAssignment.vault_unlocked,
                    ArbitratorAssignment.responded_at,
                    ArbitratorAssignment.created_at,
                )
            )
        ).all()

        for (
            arb_id,
            st_val,
            vault_unlocked,
            _resp_at,
            _created_at,
            cnt,
            max_resp,
            max_created,
        ) in assign_rows:
            bucket = counts_by_user.setdefault(
                arb_id,
                {
                    "INVITED": 0,
                    "ACCEPTED": 0,
                    "DECLINED": 0,
                    "RECUSED": 0,
                    "REMOVED": 0,
                    "pending_decl": 0,
                },
            )
            key = st_val.value if hasattr(st_val, "value") else str(st_val)
            if key in bucket:
                bucket[key] += int(cnt or 0)
            if key in _ACTIVE_LOAD_STATUSES and not bool(vault_unlocked):
                bucket["pending_decl"] += int(cnt or 0)

            latest = _max_dt(max_resp, max_created)
            last_activity_by_user[arb_id] = _max_dt(
                last_activity_by_user.get(arb_id), latest
            )

    all_items: list[ArbitratorWorkloadItem] = []
    for user, profile in rows:
        bucket = counts_by_user.get(user.id, {})
        invited = bucket.get("INVITED", 0)
        accepted = bucket.get("ACCEPTED", 0)
        declined = bucket.get("DECLINED", 0)
        recused = bucket.get("RECUSED", 0)
        removed = bucket.get("REMOVED", 0)
        pending_decl = bucket.get("pending_decl", 0)

        active_load = invited + accepted
        max_cases = max(1, int(profile.max_active_cases or 1))
        utilization_pct = round(min(100.0, (active_load / max_cases) * 100.0), 1)

        if overloaded_only and utilization_pct < 80.0:
            continue

        all_items.append(
            ArbitratorWorkloadItem(
                user_id=user.id,
                profile_id=profile.id,
                email=user.email,
                full_name=user.full_name,
                phone=user.phone,
                staff_code=user.staff_code,
                user_status=user.status,
                expertise_tags=list(profile.expertise_tags or []),
                qualification=profile.qualification,
                bar_council_no=profile.bar_council_no,
                years_experience=profile.years_experience,
                city=profile.city,
                state=profile.state,
                empanelment_status=profile.empanelment_status,
                is_active=bool(profile.is_active),
                max_active_cases=int(profile.max_active_cases or 0),
                active_load=active_load,
                utilization_pct=utilization_pct,
                invited_count=invited,
                accepted_count=accepted,
                declined_count=declined,
                recused_count=recused,
                removed_count=removed,
                pending_declarations_count=pending_decl,
                last_activity_at=_max_dt(
                    last_activity_by_user.get(user.id), user.last_login_at
                ),
            )
        )

    total = len(all_items)
    active_on_panel = sum(
        1 for i in all_items if i.is_active and i.empanelment_status == "ACTIVE"
    )
    pending_declarations = sum(i.pending_declarations_count for i in all_items)
    avg_utilization_pct = (
        round(sum(i.utilization_pct for i in all_items) / total, 1) if total else 0.0
    )

    page_items = all_items[offset : offset + limit]
    return ArbitratorWorkloadResponse(
        items=page_items,
        total=total,
        limit=limit,
        offset=offset,
        summary=ArbitratorWorkloadSummary(
            total_empanelled=total,
            active_on_panel=active_on_panel,
            pending_declarations=pending_declarations,
            avg_utilization_pct=avg_utilization_pct,
        ),
    )


@admin_arbitrators_router.get(
    "/{user_id}/assignments",
    response_model=list[ArbitratorCaseAssignmentSummary],
    dependencies=[Depends(require_permission("users:arbitrators:manage"))],
)
async def list_arbitrator_assignments(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> list[ArbitratorCaseAssignmentSummary]:
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("Arbitrator not found.", code="ARBITRATOR_NOT_FOUND")

    rows = (
        await db.execute(
            select(ArbitratorAssignment, Case, NeutralityDeclaration.signed_at)
            .join(Case, Case.id == ArbitratorAssignment.case_id)
            .outerjoin(
                NeutralityDeclaration,
                NeutralityDeclaration.assignment_id == ArbitratorAssignment.id,
            )
            .where(ArbitratorAssignment.arbitrator_user_id == user_id)
            .order_by(ArbitratorAssignment.created_at.desc())
        )
    ).all()

    return [
        ArbitratorCaseAssignmentSummary(
            assignment_id=assign.id,
            case_id=case.id,
            case_no=case.case_no,
            title=case.title,
            status=assign.status.value
            if hasattr(assign.status, "value")
            else str(assign.status),
            expertise_matched=assign.expertise_matched,
            vault_unlocked=bool(assign.vault_unlocked),
            responded_at=assign.responded_at,
            declaration_signed_at=signed_at,
        )
        for assign, case, signed_at in rows
    ]