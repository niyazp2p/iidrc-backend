from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.database import get_db
from app.core.exceptions import ConflictError, ValidationDomainError
from app.core.rbac import (
    AuthenticatedPrincipal,
    RoleCode,
    UserStatus,
    require_any_permission,
    require_permission,
)
from app.core.time_utils import format_ist, sanitize_csv_cell, utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.auth.dependencies import RequestMeta, get_request_meta
from app.modules.cases.models import (
    AssignmentRole,
    Case,
    CaseManagerAssignment,
    CaseParty,
    CaseStatus,
    CaseStatusHistory,
    PartyRole,
)
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

router = APIRouter(prefix="/cases", tags=["Bulk Case Actions"])

CSV_16_HEADERS: list[str] = [
    "case_no",
    "client_serial_no",
    "loan_id",
    "title",
    "dispute_category",
    "claim_amount_inr",
    "currency",
    "status",
    "current_stage",
    "is_sla_paused",
    "claimant_parties",
    "respondent_parties",
    "primary_manager_staff_code",
    "submitted_at_ist",
    "registered_at_ist",
    "created_at_ist",
]


class BulkAssignManagerRequest(BaseModel):
    case_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    case_manager_id: uuid.UUID
    assignment_role: AssignmentRole = AssignmentRole.PRIMARY
    reason: str = Field(..., min_length=3, max_length=1000)


class BulkStageAdvanceRequest(BaseModel):
    case_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    reason: str = Field(..., min_length=3, max_length=1000)


class BulkNoticesRequest(BaseModel):
    case_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    template_code: str = Field(..., min_length=2, max_length=64)
    channels: list[Literal["EMAIL", "SMS", "WHATSAPP"]] = Field(
        default_factory=lambda: ["EMAIL"]
    )


class BulkActionResultResponse(BaseModel):
    requested_count: int
    succeeded_count: int
    skipped_count: int
    errors: list[dict[str, str]] = Field(default_factory=list)
    celery_task_id: str | None = None
    message: str


@router.get("/export/csv", summary="Export Cases (16-Field Formula-Safe CSV)")
async def export_cases_csv(
    case_ids: list[uuid.UUID] | None = Query(default=None),
    case_status: CaseStatus | None = Query(default=None, alias="status"),
    claimant_org_id: uuid.UUID | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("cases:export:csv", "cases:read:all")
    ),
) -> StreamingResponse:
    filters = [Case.is_deleted.is_(False)]
    if case_ids:
        filters.append(Case.id.in_(case_ids))
    if case_status is not None:
        filters.append(Case.status == case_status.value)
    if claimant_org_id is not None:
        filters.append(Case.claimant_org_id == claimant_org_id)

    if not (principal.is_super_admin or principal.has_permission("cases:read:all")):
        if principal.has_any_role(RoleCode.CASE_MANAGER):
            subq = select(CaseManagerAssignment.case_id).where(
                CaseManagerAssignment.case_manager_id == principal.user_id,
                CaseManagerAssignment.is_active.is_(True),
            )
            filters.append(Case.id.in_(subq))
        elif principal.has_any_role(RoleCode.CLAIMANT):
            if principal.claimant_org_id:
                filters.append(Case.claimant_org_id == principal.claimant_org_id)
            else:
                filters.append(Case.created_by_id == principal.user_id)

    cases = (
        (await db.execute(select(Case).where(*filters).order_by(Case.created_at.desc())))
        .scalars()
        .all()
    )
    cids = [c.id for c in cases]

    parties_by_case: dict[tuple[uuid.UUID, str], list[str]] = {}
    if cids:
        p_rows = (
            await db.execute(
                select(CaseParty.case_id, CaseParty.party_role, CaseParty.full_name).where(
                    CaseParty.case_id.in_(cids)
                )
            )
        ).all()
        for cid, role, name in p_rows:
            parties_by_case.setdefault((cid, role), []).append(name)

    mgr_by_case: dict[uuid.UUID, str] = {}
    if cids:
        m_rows = (
            await db.execute(
                select(
                    CaseManagerAssignment.case_id,
                    CaseManagerAssignment.manager_staff_code_snapshot,
                ).where(
                    CaseManagerAssignment.case_id.in_(cids),
                    CaseManagerAssignment.assignment_role == AssignmentRole.PRIMARY.value,
                    CaseManagerAssignment.is_active.is_(True),
                )
            )
        ).all()
        for cid, code in m_rows:
            mgr_by_case[cid] = code or ""

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_16_HEADERS)

    for c in cases:
        claimants = "; ".join(parties_by_case.get((c.id, PartyRole.CLAIMANT.value), []))
        respondents = "; ".join(parties_by_case.get((c.id, PartyRole.RESPONDENT.value), []))
        writer.writerow(
            [
                sanitize_csv_cell(c.case_no or ""),
                sanitize_csv_cell(c.client_serial_no or ""),
                sanitize_csv_cell(c.loan_id or ""),
                sanitize_csv_cell(c.title),
                sanitize_csv_cell(c.dispute_category),
                sanitize_csv_cell(c.claim_amount if c.claim_amount is not None else ""),
                sanitize_csv_cell(c.currency),
                sanitize_csv_cell(c.status),
                sanitize_csv_cell(c.current_stage),
                sanitize_csv_cell(c.is_sla_paused),
                sanitize_csv_cell(claimants),
                sanitize_csv_cell(respondents),
                sanitize_csv_cell(mgr_by_case.get(c.id, "")),
                sanitize_csv_cell(format_ist(c.submitted_at) if c.submitted_at else ""),
                sanitize_csv_cell(format_ist(c.registered_at) if c.registered_at else ""),
                sanitize_csv_cell(format_ist(c.created_at)),
            ]
        )

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        io.BytesIO(csv_bytes),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="iidrc_cases_{stamp}.csv"'},
    )


@router.post(
    "/bulk/assign-manager",
    response_model=BulkActionResultResponse,
    summary="Bulk Assign Case Manager",
)
async def bulk_assign_manager(
    payload: BulkAssignManagerRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:assign:manager")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BulkActionResultResponse:
    cm = (
        await db.execute(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(
                User.id == payload.case_manager_id,
                User.status == UserStatus.ACTIVE.value,
                Role.code == RoleCode.CASE_MANAGER.value,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if cm is None:
        raise ValidationDomainError("Target user must be an active Case Manager.")

    now = utcnow()
    reason = payload.reason.strip()
    succeeded = 0
    errors: list[dict[str, str]] = []

    for cid in dict.fromkeys(payload.case_ids):
        case = (
            await db.execute(
                select(Case).where(Case.id == cid, Case.is_deleted.is_(False)).with_for_update()
            )
        ).scalar_one_or_none()
        if case is None or case.is_archived or case.status not in {
            CaseStatus.REGISTERED.value,
            CaseStatus.PAUSED.value,
        }:
            errors.append({"case_id": str(cid), "reason": "Case ineligible or archived."})
            continue

        dup = (
            await db.execute(
                select(CaseManagerAssignment.id).where(
                    CaseManagerAssignment.case_id == cid,
                    CaseManagerAssignment.is_active.is_(True),
                    CaseManagerAssignment.assignment_role == payload.assignment_role.value,
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            errors.append(
                {
                    "case_id": str(cid),
                    "reason": f"Active {payload.assignment_role.value} assignment already exists.",
                }
            )
            continue

        db.add(
            CaseManagerAssignment(
                case_id=cid,
                case_manager_id=cm.id,
                assignment_role=payload.assignment_role.value,
                is_active=True,
                manager_staff_code_snapshot=cm.staff_code,
                assigned_by_id=principal.user_id,
                assigned_at=now,
                reason=reason,
            )
        )
        succeeded += 1

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id="BULK",
            action="CASE_BULK_MANAGER_ASSIGNED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=reason,
            new_value={
                "manager_staff_code": cm.staff_code,
                "role": payload.assignment_role.value,
                "succeeded": succeeded,
                "failed": len(errors),
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return BulkActionResultResponse(
        requested_count=len(payload.case_ids),
        succeeded_count=succeeded,
        skipped_count=len(errors),
        errors=errors,
        message=f"Assigned {succeeded} case(s) to {cm.staff_code or cm.full_name}.",
    )


@router.post(
    "/bulk/stage-advance",
    response_model=BulkActionResultResponse,
    summary="Bulk Advance Eligible Case Stages",
)
async def bulk_stage_advance(
    payload: BulkStageAdvanceRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("workflow:stage:progress")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BulkActionResultResponse:
    reason = payload.reason.strip()
    succeeded = 0
    errors: list[dict[str, str]] = []

    for cid in dict.fromkeys(payload.case_ids):
        case = (
            await db.execute(
                select(Case).where(Case.id == cid, Case.is_deleted.is_(False)).with_for_update()
            )
        ).scalar_one_or_none()
        if case is None:
            errors.append({"case_id": str(cid), "reason": "Case not found."})
            continue
        if case.is_archived or case.is_sla_paused or case.status != CaseStatus.REGISTERED.value:
            errors.append({"case_id": str(cid), "reason": "Case not active/eligible."})
            continue
        if case.current_stage >= 11:
            errors.append({"case_id": str(cid), "reason": "Already at final stage 11."})
            continue

        prev_stage = case.current_stage
        case.current_stage = prev_stage + 1
        db.add(
            CaseStatusHistory(
                case_id=case.id,
                from_status=case.status,
                to_status=case.status,
                changed_by_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                reason=f"Bulk stage advance {prev_stage}->{case.current_stage}: {reason}",
            )
        )
        succeeded += 1

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id="BULK",
            action="CASE_BULK_STAGE_ADVANCED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=reason,
            new_value={"succeeded": succeeded, "failed": len(errors)},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return BulkActionResultResponse(
        requested_count=len(payload.case_ids),
        succeeded_count=succeeded,
        skipped_count=len(errors),
        errors=errors,
        message=f"Advanced stage on {succeeded} case(s).",
    )


@router.post(
    "/bulk/notices",
    response_model=BulkActionResultResponse,
    summary="Bulk Dispatch Notices",
)
async def bulk_dispatch_notices(
    payload: BulkNoticesRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("notices:bulk:send")),
    meta: RequestMeta = Depends(get_request_meta),
) -> BulkActionResultResponse:
    unique_ids = [str(i) for i in dict.fromkeys(payload.case_ids)]
    if not unique_ids:
        raise ConflictError("No case IDs supplied.")

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id="BULK",
            action="CASE_BULK_NOTICES_QUEUED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "case_count": len(unique_ids),
                "template_code": payload.template_code,
                "channels": payload.channels,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    async_res = celery_app.send_task(
        "notices.bulk_dispatch",
        kwargs={
            "case_ids": unique_ids,
            "template_code": payload.template_code,
            "channels": payload.channels,
        },
        queue=QueueName.EMAILS.value,
    )
    return BulkActionResultResponse(
        requested_count=len(unique_ids),
        succeeded_count=len(unique_ids),
        skipped_count=0,
        celery_task_id=str(async_res.id),
        message=f"Bulk notice '{payload.template_code}' queued for {len(unique_ids)} case(s).",
    )