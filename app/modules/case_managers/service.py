import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import case as sa_case
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from app.core.id_generator import next_staff_code
from app.core.rbac import AuthenticatedPrincipal, RoleCode, RoleScope, UserStatus
from app.core.security import generate_temporary_password, get_password_hash
from app.core.time_utils import utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.auth.dependencies import (
    RequestMeta,
    is_debug_delivery_enabled,
    revoke_all_user_refresh_tokens,
    validate_new_password_or_raise,
)
from app.modules.case_managers.models import CaseManagerProfile
from app.modules.case_managers.schemas import (
    CaseManagerAdminCreate,
    CaseManagerAdminUpdate,
    CaseManagerAssignmentBrief,
    CaseManagerCasesResponse,
    CaseManagerCreateResponse,
    CaseManagerDetailResponse,
    CaseManagerListItem,
    CaseManagerListResponse,
    CaseManagerMeDashboardResponse,
    CaseManagerUpdateResponse,
    CaseManagerWorkloadResponse,
    TeamMonitoringResponse,
)
from app.modules.cases.models import AssignmentRole, Case, CaseManagerAssignment, CaseStatus


@dataclass(slots=True)
class CMEmailDispatch:
    kwargs: dict[str, Any]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_opt(value: str | None) -> str | None:
    if value is None:
        return None
    s = value.strip()
    return s if s else None


def _calc_utilization(total_active: int, max_active: int) -> float:
    if max_active <= 0:
        return 0.0
    return round((total_active / max_active) * 100.0, 1)


async def _load_workload_map(
    db: AsyncSession, manager_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int, int]]:
    """Returns {user_id: (primary_count, co_manager_count, paused_count)} for active non-archived cases."""
    if not manager_ids:
        return {}

    primary_expr = func.sum(
        sa_case(
            (CaseManagerAssignment.assignment_role == AssignmentRole.PRIMARY.value, 1),
            else_=0,
        )
    )
    co_expr = func.sum(
        sa_case(
            (CaseManagerAssignment.assignment_role == AssignmentRole.CO_MANAGER.value, 1),
            else_=0,
        )
    )
    paused_expr = func.sum(
        sa_case((Case.status == CaseStatus.PAUSED.value, 1), else_=0)
    )

    rows = await db.execute(
        select(
            CaseManagerAssignment.case_manager_id,
            primary_expr,
            co_expr,
            paused_expr,
        )
        .join(Case, Case.id == CaseManagerAssignment.case_id)
        .where(
            CaseManagerAssignment.case_manager_id.in_(manager_ids),
            CaseManagerAssignment.is_active.is_(True),
            Case.is_deleted.is_(False),
            Case.is_archived.is_(False),
        )
        .group_by(CaseManagerAssignment.case_manager_id)
    )
    return {
        mid: (int(p or 0), int(c or 0), int(pa or 0))
        for mid, p, c, pa in rows.all()
    }


def _build_cm_item(
    user: User,
    profile: CaseManagerProfile | None,
    counts: tuple[int, int, int],
) -> CaseManagerListItem:
    primary_cnt, co_cnt, paused_cnt = counts
    total_active = primary_cnt + co_cnt
    max_active = profile.max_active_cases if profile else 50
    return CaseManagerListItem(
        user_id=user.id,
        profile_id=profile.id if profile else None,
        staff_code=user.staff_code,
        full_name=user.full_name,
        email=user.email,
        phone=user.phone,
        status=UserStatus(user.status),
        department=profile.department if profile else None,
        designation=profile.designation if profile else None,
        specializations=list(profile.specializations or []) if profile else [],
        is_available_for_assignment=(
            profile.is_available_for_assignment if profile else True
        ),
        primary_count=primary_cnt,
        co_manager_count=co_cnt,
        paused_count=paused_cnt,
        total_active=total_active,
        max_active_cases=max_active,
        utilization_pct=_calc_utilization(total_active, max_active),
        last_login_at=user.last_login_at,
        created_at=user.created_at,
    )


def _cm_role_subquery():
    return (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.code == RoleCode.CASE_MANAGER.value)
    )


async def create_case_manager(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: CaseManagerAdminCreate,
    meta: RequestMeta,
) -> tuple[CaseManagerCreateResponse, CMEmailDispatch]:
    email = str(payload.email).strip().lower()
    dup = (
        await db.execute(select(User.id).where(func.lower(User.email) == email).limit(1))
    ).scalar_one_or_none()
    if dup is not None:
        raise ConflictError("An account with this email already exists.", code="EMAIL_EXISTS")

    cm_role = (
        await db.execute(select(Role).where(Role.code == RoleCode.CASE_MANAGER.value))
    ).scalar_one_or_none()
    if cm_role is None:
        raise ValidationDomainError(
            "System role CASE_MANAGER is not seeded yet.", code="ROLE_NOT_SEEDED"
        )

    if payload.password is not None:
        validate_new_password_or_raise(payload.password)
        temp_password = payload.password
    else:
        temp_password = generate_temporary_password(14)

    staff_code = await next_staff_code(db, RoleCode.CASE_MANAGER.value)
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

    db.add(UserRole(user_id=user.id, role_id=cm_role.id, assigned_by_id=principal.user_id))

    profile = CaseManagerProfile(
        user_id=user.id,
        department=_clean_opt(payload.department),
        designation=_clean_opt(payload.designation),
        specializations=payload.specializations,
        max_active_cases=payload.max_active_cases,
        is_available_for_assignment=payload.is_available_for_assignment,
        notes=_clean_opt(payload.notes),
    )
    db.add(profile)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE_MANAGER",
            entity_id=str(user.id),
            action="CASE_MANAGER_CREATED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "email": email,
                "staff_code": staff_code,
                "department": profile.department,
                "max_active_cases": profile.max_active_cases,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(user)
    await db.refresh(profile)

    item = _build_cm_item(user, profile, (0, 0, 0))
    dispatch = CMEmailDispatch(
        kwargs={
            "to_email": email,
            "full_name": user.full_name,
            "staff_code": staff_code,
            "role_name": cm_role.name,
            "temp_password": temp_password,
            "reference_id": str(user.id),
        }
    )
    return (
        CaseManagerCreateResponse(
            **item.model_dump(),
            notes=profile.notes,
            must_change_password=True,
            debug_temporary_password=temp_password if is_debug_delivery_enabled() else None,
            message=f"Case Manager {staff_code} provisioned successfully.",
        ),
        dispatch,
    )


async def list_case_managers(
    db: AsyncSession,
    *,
    search: str | None = None,
    status: UserStatus | None = None,
    is_available: bool | None = None,
    limit: int = 25,
    offset: int = 0,
) -> CaseManagerListResponse:
    filters = [User.id.in_(_cm_role_subquery())]

    if search and search.strip():
        pat = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                User.full_name.ilike(pat, escape="\\"),
                User.email.ilike(pat, escape="\\"),
                User.staff_code.ilike(pat, escape="\\"),
                CaseManagerProfile.department.ilike(pat, escape="\\"),
            )
        )
    if status is not None:
        filters.append(User.status == status.value)
    if is_available is not None:
        if is_available:
            filters.append(
                or_(
                    CaseManagerProfile.is_available_for_assignment.is_(True),
                    CaseManagerProfile.id.is_(None),
                )
            )
        else:
            filters.append(CaseManagerProfile.is_available_for_assignment.is_(False))

    total = int(
        (
            await db.execute(
                select(func.count(User.id))
                .outerjoin(CaseManagerProfile, CaseManagerProfile.user_id == User.id)
                .where(*filters)
            )
        ).scalar_one()
    )
    rows = (
        await db.execute(
            select(User, CaseManagerProfile)
            .outerjoin(CaseManagerProfile, CaseManagerProfile.user_id == User.id)
            .where(*filters)
            .order_by(User.created_at.desc(), User.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    workload = await _load_workload_map(db, [u.id for u, _ in rows])
    items = [_build_cm_item(u, p, workload.get(u.id, (0, 0, 0))) for u, p in rows]
    return CaseManagerListResponse(items=items, total=total, limit=limit, offset=offset)


async def get_team_monitoring(db: AsyncSession) -> TeamMonitoringResponse:
    rows = (
        await db.execute(
            select(User, CaseManagerProfile)
            .outerjoin(CaseManagerProfile, CaseManagerProfile.user_id == User.id)
            .where(User.id.in_(_cm_role_subquery()), User.status == UserStatus.ACTIVE.value)
            .order_by(User.full_name.asc())
        )
    ).all()

    workload = await _load_workload_map(db, [u.id for u, _ in rows])
    managers: list[CaseManagerWorkloadResponse] = []
    available_count = 0
    for u, p in rows:
        item = _build_cm_item(u, p, workload.get(u.id, (0, 0, 0)))
        if item.is_available_for_assignment:
            available_count += 1
        managers.append(
            CaseManagerWorkloadResponse(
                user_id=item.user_id,
                staff_code=item.staff_code,
                full_name=item.full_name,
                email=item.email,
                status=item.status,
                department=item.department,
                designation=item.designation,
                is_available_for_assignment=item.is_available_for_assignment,
                primary_count=item.primary_count,
                co_manager_count=item.co_manager_count,
                paused_count=item.paused_count,
                total_active=item.total_active,
                max_active_cases=item.max_active_cases,
                utilization_pct=item.utilization_pct,
            )
        )

    managers.sort(key=lambda m: (-m.utilization_pct, -m.total_active, m.full_name))

    assigned_case_ids = select(CaseManagerAssignment.case_id).where(
        CaseManagerAssignment.is_active.is_(True)
    )
    unassigned_registered = int(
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

    return TeamMonitoringResponse(
        managers=managers,
        total_managers=len(managers),
        available_managers=available_count,
        unassigned_registered_cases=unassigned_registered,
    )


async def _fetch_cm_assignments(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    active_only: bool,
    limit: int,
    offset: int,
) -> tuple[list[CaseManagerAssignmentBrief], int]:
    filters = [
        CaseManagerAssignment.case_manager_id == user_id,
        Case.is_deleted.is_(False),
    ]
    if active_only:
        filters.append(CaseManagerAssignment.is_active.is_(True))

    total = int(
        (
            await db.execute(
                select(func.count(CaseManagerAssignment.id))
                .join(Case, Case.id == CaseManagerAssignment.case_id)
                .where(*filters)
            )
        ).scalar_one()
    )

    rows = (
        await db.execute(
            select(CaseManagerAssignment, Case)
            .join(Case, Case.id == CaseManagerAssignment.case_id)
            .where(*filters)
            .order_by(
                CaseManagerAssignment.assigned_at.desc(),
                CaseManagerAssignment.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()

    items = [
        CaseManagerAssignmentBrief(
            assignment_id=a.id,
            case_id=c.id,
            case_no=c.case_no,
            title=c.title,
            case_status=c.status,
            current_stage=c.current_stage,
            is_sla_paused=c.is_sla_paused,
            claim_amount=c.claim_amount,
            assignment_role=a.assignment_role,
            is_active=a.is_active,
            assigned_at=a.assigned_at,
            unassigned_at=a.unassigned_at,
        )
        for a, c in rows
    ]
    return items, total


async def get_case_manager_detail(
    db: AsyncSession, *, user_id: uuid.UUID
) -> CaseManagerDetailResponse:
    row = (
        await db.execute(
            select(User, CaseManagerProfile)
            .outerjoin(CaseManagerProfile, CaseManagerProfile.user_id == User.id)
            .where(User.id == user_id, User.id.in_(_cm_role_subquery()))
            .limit(1)
        )
    ).first()
    if row is None:
        raise NotFoundError("Case Manager not found.", code="CASE_MANAGER_NOT_FOUND")

    user, profile = row
    workload = await _load_workload_map(db, [user.id])
    item = _build_cm_item(user, profile, workload.get(user.id, (0, 0, 0)))
    recent, _ = await _fetch_cm_assignments(
        db, user_id=user.id, active_only=False, limit=15, offset=0
    )

    return CaseManagerDetailResponse(
        **item.model_dump(),
        notes=profile.notes if profile else None,
        must_change_password=user.must_change_password,
        recent_assignments=recent,
    )


async def update_case_manager(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    user_id: uuid.UUID,
    payload: CaseManagerAdminUpdate,
    meta: RequestMeta,
) -> CaseManagerUpdateResponse:
    user = (
        await db.execute(
            select(User)
            .where(User.id == user_id, User.id.in_(_cm_role_subquery()))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if user is None:
        raise NotFoundError("Case Manager not found.", code="CASE_MANAGER_NOT_FOUND")

    data = payload.model_dump(exclude_unset=True)
    reason = _clean_opt(data.pop("reason", None))

    if not data:
        detail = await get_case_manager_detail(db, user_id=user_id)
        return CaseManagerUpdateResponse(
            **detail.model_dump(),
            message="No changes provided.",
        )

    profile = (
        await db.execute(
            select(CaseManagerProfile)
            .where(CaseManagerProfile.user_id == user.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if profile is None:
        profile = CaseManagerProfile(user_id=user.id)
        db.add(profile)
        await db.flush()

    old_snapshot: dict[str, Any] = {}
    new_snapshot: dict[str, Any] = {}
    sessions_revoked = False
    active_requiring_reassignment = 0

    if "full_name" in data and data["full_name"] is not None:
        cleaned = data["full_name"].strip()
        if cleaned != user.full_name:
            old_snapshot["full_name"] = user.full_name
            new_snapshot["full_name"] = cleaned
            user.full_name = cleaned

    if "phone" in data and data["phone"] != user.phone:
        old_snapshot["phone"] = user.phone
        new_snapshot["phone"] = data["phone"]
        user.phone = data["phone"]

    if "status" in data and data["status"] is not None:
        new_status = data["status"].value
        if new_status != user.status:
            old_status = user.status
            old_snapshot["status"] = old_status
            new_snapshot["status"] = new_status
            user.status = new_status
            if new_status != UserStatus.ACTIVE.value:
                user.token_version += 1
                await revoke_all_user_refresh_tokens(db, user.id, utcnow())
                sessions_revoked = True
                workload = await _load_workload_map(db, [user.id])
                p_cnt, c_cnt, _ = workload.get(user.id, (0, 0, 0))
                active_requiring_reassignment = p_cnt + c_cnt
            else:
                user.failed_login_attempts = 0
                user.locked_until = None

    for fname in {
        "department",
        "designation",
        "specializations",
        "max_active_cases",
        "is_available_for_assignment",
        "notes",
    } & set(data.keys()):
        new_val = data[fname]
        if fname in {"department", "designation", "notes"}:
            new_val = _clean_opt(new_val)
        old_val = getattr(profile, fname)
        if old_val != new_val:
            old_snapshot[fname] = old_val
            new_snapshot[fname] = new_val
            setattr(profile, fname, new_val)

    if new_snapshot:
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="CASE_MANAGER",
                entity_id=str(user.id),
                action="CASE_MANAGER_UPDATED",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                actor_role_snapshot=principal.primary_role,
                reason=reason,
                old_value=old_snapshot,
                new_value=new_snapshot,
                ip_address=meta.ip_address,
                user_agent=meta.user_agent,
            ),
        )
        await db.commit()

    detail = await get_case_manager_detail(db, user_id=user_id)
    msg = "Case Manager updated successfully."
    if active_requiring_reassignment > 0:
        msg = (
            f"Case Manager status updated; {active_requiring_reassignment} active case(s) "
            "require reassignment."
        )
    return CaseManagerUpdateResponse(
        **detail.model_dump(),
        sessions_revoked=sessions_revoked,
        active_cases_requiring_reassignment=active_requiring_reassignment,
        message=msg,
    )


async def list_case_manager_cases(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    active_only: bool = True,
    limit: int = 25,
    offset: int = 0,
) -> CaseManagerCasesResponse:
    exists = (
        await db.execute(
            select(User.id)
            .where(User.id == user_id, User.id.in_(_cm_role_subquery()))
            .limit(1)
        )
    ).scalar_one_or_none()
    if exists is None:
        raise NotFoundError("Case Manager not found.", code="CASE_MANAGER_NOT_FOUND")

    items, total = await _fetch_cm_assignments(
        db, user_id=user_id, active_only=active_only, limit=limit, offset=offset
    )
    return CaseManagerCasesResponse(
        case_manager_id=user_id,
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


async def get_my_dashboard(
    db: AsyncSession, *, principal: AuthenticatedPrincipal
) -> CaseManagerMeDashboardResponse:
    profile = (
        await db.execute(
            select(CaseManagerProfile).where(CaseManagerProfile.user_id == principal.user_id)
        )
    ).scalar_one_or_none()

    workload = await _load_workload_map(db, [principal.user_id])
    primary_cnt, co_cnt, paused_cnt = workload.get(principal.user_id, (0, 0, 0))
    total_active = primary_cnt + co_cnt
    max_active = profile.max_active_cases if profile else 50

    cutoff = utcnow() - timedelta(days=7)
    newly_assigned = int(
        (
            await db.execute(
                select(func.count(CaseManagerAssignment.id))
                .join(Case, Case.id == CaseManagerAssignment.case_id)
                .where(
                    CaseManagerAssignment.case_manager_id == principal.user_id,
                    CaseManagerAssignment.is_active.is_(True),
                    CaseManagerAssignment.assigned_at >= cutoff,
                    Case.is_deleted.is_(False),
                )
            )
        ).scalar_one()
    )

    return CaseManagerMeDashboardResponse(
        user_id=principal.user_id,
        staff_code=principal.staff_code,
        full_name=principal.full_name,
        department=profile.department if profile else None,
        designation=profile.designation if profile else None,
        is_available_for_assignment=(
            profile.is_available_for_assignment if profile else True
        ),
        primary_count=primary_cnt,
        co_manager_count=co_cnt,
        paused_count=paused_cnt,
        total_active=total_active,
        max_active_cases=max_active,
        utilization_pct=_calc_utilization(total_active, max_active),
        newly_assigned_last_7_days=newly_assigned,
    )