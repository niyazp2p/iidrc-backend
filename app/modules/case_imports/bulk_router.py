import csv
import io
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    RoleCode,
    extract_client_ip,
    get_current_principal,
    require_any_permission,
    require_permission,
)
from app.core.time_utils import format_ist, now_ist
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.arbitrators.models import (
    ArbitratorAssignment,
    ArbitratorAssignmentStatus,
)
from app.modules.case_imports import emails as import_emails
from app.modules.cases.models import (
    AssignmentRole,
    Case,
    CaseManagerAssignment,
    CaseStatus,
    CaseStatusHistory,
)
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.modules.platform_users.models import ArbitratorProfile, EmpanelmentStatus
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

router = APIRouter(prefix="/cases", tags=["Cases Bulk Actions"])

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_ACTIVE_ARB_STATUSES = (
    ArbitratorAssignmentStatus.INVITED,
    ArbitratorAssignmentStatus.ACCEPTED,
)


def _csv_safe(value: object) -> str:
    if value is None:
        return ""
    s = str(value)
    if s.startswith(_FORMULA_PREFIXES):
        return "'" + s
    return s


class BulkAssignManagerRequest(BaseModel):
    case_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    manager_id: uuid.UUID
    assignment_role: AssignmentRole = AssignmentRole.PRIMARY
    reason: str = Field(..., min_length=3, max_length=500)


class BulkAssignArbitratorRequest(BaseModel):
    case_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    arbitrator_user_id: uuid.UUID
    expertise_matched: str | None = Field(default=None, max_length=100)
    reason: str = Field(..., min_length=3, max_length=500)


class BulkStageAdvanceRequest(BaseModel):
    case_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    reason: str = Field(..., min_length=3, max_length=500)


class BulkNoticesRequest(BaseModel):
    case_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    notice_type: str = Field(..., min_length=2, max_length=64)
    template_code: str | None = Field(default=None, max_length=64)
    reason: str = Field(..., min_length=3, max_length=500)


@router.get("/export/csv")
async def export_cases_csv(
    status_filter: str | None = Query(default=None, alias="status"),
    bulk_folder_id: uuid.UUID | None = Query(default=None),
    import_batch_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=2000, ge=1, le=10000),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("cases:export:csv", "cases:read:all")
    ),
) -> Response:
    stmt = select(Case).where(Case.is_deleted.is_(False))
    if status_filter:
        stmt = stmt.where(Case.status == status_filter)
    if bulk_folder_id is not None:
        stmt = stmt.where(Case.bulk_folder_id == bulk_folder_id)
    if import_batch_id is not None:
        stmt = stmt.where(Case.import_batch_id == import_batch_id)
    if principal.has_any_role(RoleCode.CLAIMANT) and not principal.is_super_admin:
        if principal.claimant_org_id is None:
            stmt = stmt.where(Case.id.is_(None))
        else:
            stmt = stmt.where(Case.claimant_org_id == principal.claimant_org_id)
    stmt = stmt.order_by(Case.created_at.desc()).limit(limit)
    cases = (await db.execute(stmt)).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "case_id",
            "case_no",
            "client_serial_no",
            "loan_id",
            "title",
            "dispute_category",
            "status",
            "current_stage",
            "claim_amount",
            "currency",
            "seat_of_arbitration",
            "language",
            "claimant_org_id",
            "bulk_folder_id",
            "import_batch_id",
            "created_at",
        ]
    )
    for c in cases:
        writer.writerow(
            [
                _csv_safe(c.id),
                _csv_safe(c.case_no),
                _csv_safe(c.client_serial_no),
                _csv_safe(c.loan_id),
                _csv_safe(c.title),
                _csv_safe(c.dispute_category),
                _csv_safe(c.status),
                _csv_safe(c.current_stage),
                _csv_safe(c.claim_amount),
                _csv_safe(c.currency),
                _csv_safe(c.seat_of_arbitration),
                _csv_safe(c.language),
                _csv_safe(c.claimant_org_id),
                _csv_safe(c.bulk_folder_id),
                _csv_safe(c.import_batch_id),
                _csv_safe(c.created_at.isoformat() if c.created_at else ""),
            ]
        )

    filename = f"iidrc_cases_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/bulk/assign-manager")
async def bulk_assign_manager(
    payload: BulkAssignManagerRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:assign:manager")),
) -> dict:
    manager = await db.get(User, payload.manager_id)
    if manager is None:
        raise HTTPException(status_code=404, detail="Target case manager not found.")

    ip = extract_client_ip(request)
    now = datetime.now(timezone.utc)
    updated: list[str] = []
    skipped: list[dict] = []

    for cid in payload.case_ids:
        case = await db.get(Case, cid)
        if case is None or case.is_deleted:
            skipped.append({"case_id": str(cid), "reason": "Case not found"})
            continue
        if case.status not in (CaseStatus.REGISTERED.value, CaseStatus.PAUSED.value):
            skipped.append({"case_id": str(cid), "reason": f"Invalid status {case.status}"})
            continue

        existing = (
            (
                await db.execute(
                    select(CaseManagerAssignment).where(
                        CaseManagerAssignment.case_id == cid,
                        CaseManagerAssignment.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in existing:
            if (
                row.assignment_role == payload.assignment_role.value
                or row.case_manager_id == payload.manager_id
            ):
                row.is_active = False
                row.unassigned_at = now
                row.unassigned_by_id = principal.user_id
                row.unassign_reason = payload.reason

        db.add(
            CaseManagerAssignment(
                case_id=cid,
                case_manager_id=payload.manager_id,
                assignment_role=payload.assignment_role.value,
                is_active=True,
                manager_staff_code_snapshot=manager.staff_code,
                assigned_by_id=principal.user_id,
                assigned_at=now,
                reason=payload.reason,
            )
        )
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="case",
                entity_id=str(cid),
                action="CASE_MANAGER_ASSIGNED_BULK",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                new_value={
                    "manager_id": str(payload.manager_id),
                    "role": payload.assignment_role.value,
                },
                reason=payload.reason,
                ip_address=ip,
            ),
        )
        updated.append(str(cid))

    await db.commit()
    return {
        "updated_count": len(updated),
        "skipped_count": len(skipped),
        "updated_case_ids": updated,
        "skipped": skipped,
    }


@router.post("/bulk/assign-arbitrator")
async def bulk_assign_arbitrator(
    payload: BulkAssignArbitratorRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:assign:arbitrator")),
) -> dict:
    arb_user = await db.get(User, payload.arbitrator_user_id)
    if arb_user is None or arb_user.status != "ACTIVE":
        raise HTTPException(status_code=404, detail="Target arbitrator user not found or inactive.")

    roles = set(
        (
            await db.execute(
                select(Role.code)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(UserRole.user_id == arb_user.id)
            )
        )
        .scalars()
        .all()
    )
    if RoleCode.ARBITRATOR.value not in roles:
        raise HTTPException(status_code=422, detail="Target user does not hold ARBITRATOR role.")

    profile = (
        await db.execute(
            select(ArbitratorProfile).where(ArbitratorProfile.user_id == arb_user.id)
        )
    ).scalar_one_or_none()
    if profile is not None and (
        not profile.is_active
        or profile.empanelment_status != EmpanelmentStatus.ACTIVE.value
    ):
        raise HTTPException(
            status_code=422, detail="Target arbitrator is not actively empanelled."
        )

    ip = extract_client_ip(request)
    invited_ids: list[str] = []
    skipped: list[dict] = []

    for cid in payload.case_ids:
        case = (
            await db.execute(
                select(Case).where(Case.id == cid).with_for_update()
            )
        ).scalar_one_or_none()
        if case is None or case.is_deleted:
            skipped.append({"case_id": str(cid), "reason": "Case not found"})
            continue
        if case.status not in (CaseStatus.REGISTERED.value, CaseStatus.PAUSED.value):
            skipped.append({"case_id": str(cid), "reason": f"Invalid status {case.status}"})
            continue

        existing_arb = (
            await db.execute(
                select(ArbitratorAssignment.id).where(
                    ArbitratorAssignment.case_id == cid,
                    ArbitratorAssignment.status.in_(_ACTIVE_ARB_STATUSES),
                )
            )
        ).scalar_one_or_none()
        if existing_arb is not None:
            skipped.append(
                {"case_id": str(cid), "reason": "Active or pending arbitrator already assigned"}
            )
            continue

        assignment = ArbitratorAssignment(
            case_id=cid,
            arbitrator_user_id=arb_user.id,
            expertise_matched=payload.expertise_matched,
            status=ArbitratorAssignmentStatus.INVITED,
            vault_unlocked=False,
            invited_by_id=principal.user_id,
            reason=payload.reason,
        )
        db.add(assignment)
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="arbitrator_assignment",
                entity_id=str(cid),
                action="ARBITRATOR_INVITED_BULK",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                new_value={
                    "case_id": str(cid),
                    "arbitrator_user_id": str(arb_user.id),
                    "expertise_matched": payload.expertise_matched,
                    "vault_unlocked": False,
                },
                reason=payload.reason,
                ip_address=ip,
            ),
        )
        invited_ids.append(str(cid))

    await db.commit()

    if invited_ids and arb_user.email:
        import_emails.enqueue_bulk_folder_assigned_email(
            to_email=arb_user.email,
            recipient_name=arb_user.full_name,
            recipient_role="ARBITRATOR",
            folder_code="BULK-CASES",
            folder_name=f"{len(invited_ids)} Selected Case(s)",
            org_name="IIDRC ODR Registry",
            case_count=len(invited_ids),
            assigned_at_ist=format_ist(now_ist()),
            folder_id=invited_ids[0],
            reason=payload.reason,
            requires_sec12=True,
        )

    return {
        "invited_count": len(invited_ids),
        "skipped_count": len(skipped),
        "invited_case_ids": invited_ids,
        "skipped": skipped,
    }


@router.post("/bulk/stage-advance")
async def bulk_stage_advance(
    payload: BulkStageAdvanceRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("workflow:stage:progress")),
) -> dict:
    ip = extract_client_ip(request)
    advanced: list[str] = []
    skipped: list[dict] = []

    for cid in payload.case_ids:
        case = await db.get(Case, cid)
        if case is None or case.is_deleted:
            skipped.append({"case_id": str(cid), "reason": "Case not found"})
            continue
        if case.status != CaseStatus.REGISTERED.value:
            skipped.append({"case_id": str(cid), "reason": f"Status {case.status}"})
            continue
        if case.current_stage >= 11:
            skipped.append({"case_id": str(cid), "reason": "Already at final stage 11"})
            continue

        old_stage = case.current_stage
        case.current_stage = old_stage + 1
        db.add(
            CaseStatusHistory(
                case_id=cid,
                from_status=case.status,
                to_status=case.status,
                changed_by_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                reason=f"Bulk stage {old_stage}->{case.current_stage}: {payload.reason}",
            )
        )
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="case",
                entity_id=str(cid),
                action="CASE_STAGE_ADVANCED_BULK",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                old_value={"current_stage": old_stage},
                new_value={"current_stage": case.current_stage},
                reason=payload.reason,
                ip_address=ip,
            ),
        )
        advanced.append(str(cid))

    await db.commit()
    return {
        "advanced_count": len(advanced),
        "skipped_count": len(skipped),
        "advanced_case_ids": advanced,
        "skipped": skipped,
    }


@router.post("/bulk/notices")
async def bulk_dispatch_notices(
    payload: BulkNoticesRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("notices:bulk:send")),
) -> dict:
    task_id = str(uuid.uuid4())
    job = BackgroundJob(
        celery_task_id=task_id,
        idempotency_key=f"BULK_NOTICES:{principal.user_id}:{task_id}",
        job_type="BULK_NOTICES",
        queue_name=QueueName.EMAILS.value,
        entity_type="cases_bulk",
        entity_id=str(len(payload.case_ids)),
        triggered_by_id=principal.user_id,
        status=JobStatus.QUEUED.value,
    )
    db.add(job)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="cases_bulk",
            entity_id=task_id,
            action="BULK_NOTICES_QUEUED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            new_value={
                "count": len(payload.case_ids),
                "notice_type": payload.notice_type,
                "template_code": payload.template_code,
            },
            reason=payload.reason,
            ip_address=extract_client_ip(request),
        ),
    )
    await db.commit()

    celery_app.send_task(
        "notices.bulk_dispatch",
        kwargs={
            "case_ids": [str(c) for c in payload.case_ids],
            "notice_type": payload.notice_type,
            "template_code": payload.template_code,
            "reason": payload.reason,
            "actor_id": str(principal.user_id),
            "job_id": str(job.id),
        },
        queue=QueueName.EMAILS.value,
        task_id=task_id,
    )
    return {
        "queued_count": len(payload.case_ids),
        "job_id": str(job.id),
        "celery_task_id": task_id,
        "status": "QUEUED",
    }