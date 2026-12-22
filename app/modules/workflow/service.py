import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.rbac import AuthenticatedPrincipal
from app.modules.arbitrators.service import ensure_arbitrator_neutrality_unlocked
from app.modules.vault.models import CaseDocument, VaultLock, VaultLockReason
from app.modules.workflow.models import (
    CaseStageState,
    CaseStageTransition,
    StageAction,
    StageStatus,
)
from app.modules.workflow.schemas import (
    StageStateResponse,
    StageTransitionResponse,
    WorkflowOverviewResponse,
)

STAGE_CATALOG: dict[int, tuple[str, int, str | None]] = {
    1: ("ALLOCATION_UPLOAD", 3, "LOAN_AGREEMENT"),
    2: ("SEC_21_NOTICE", 7, "SEC_21_NOTICE"),
    3: ("COMMENCEMENT", 3, "COMMENCEMENT_MEMO"),
    4: ("ARBITRATOR_SEC_12", 7, "SEC_12_DECL"),
    5: ("TRIBUNAL_PO1", 7, "PO1"),
    6: ("STATEMENT_OF_CLAIM", 14, "SOC"),
    7: ("DEFENCE_FOLLOWUP", 14, None),
    8: ("INTERIM_RELIEF_SEC_17", 10, None),
    9: ("HEARING_COORDINATION", 14, None),
    10: ("INTERIM_ORDERS", 7, None),
    11: ("FINAL_AWARD_SEC_31", 15, "FINAL_AWARD"),
}


def compute_rollup_badge(current_stage: int, is_closed: bool) -> str:
    if is_closed or current_stage >= 11:
        return "Closed"
    if current_stage <= 1:
        return "Intake"
    if current_stage <= 3:
        return "Notice Issued"
    if current_stage == 4:
        return "Neutral Assigned"
    return "Hearing in Progress"


async def initialize_workflow(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> WorkflowOverviewResponse:
    existing = (
        await db.execute(
            select(func.count(CaseStageState.id)).where(CaseStageState.case_id == case_id)
        )
    ).scalar_one()
    if existing > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Workflow is already initialized for this case.",
        )

    now_utc = datetime.now(timezone.utc)
    for stage_no, (code, sla_days, _) in STAGE_CATALOG.items():
        is_first = stage_no == 1
        db.add(
            CaseStageState(
                case_id=case_id,
                stage_no=stage_no,
                milestone_code=code,
                status=StageStatus.IN_PROGRESS if is_first else StageStatus.PENDING,
                sla_due_at=now_utc + timedelta(days=sla_days),
                started_at=now_utc if is_first else None,
            )
        )

    db.add(
        CaseStageTransition(
            case_id=case_id,
            from_stage=None,
            to_stage=1,
            action=StageAction.START,
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            reason="Initialized 11-stage arbitration workflow at Stage 01.",
        )
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_workflow",
            entity_id=str(case_id),
            action="WORKFLOW_INITIALIZED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={"current_stage": 1},
            ip_address=ip_address,
        ),
    )
    await db.commit()
    return await get_workflow_overview(db, case_id)


async def get_workflow_overview(
    db: AsyncSession, case_id: uuid.UUID
) -> WorkflowOverviewResponse:
    stages = (
        await db.execute(
            select(CaseStageState)
            .where(CaseStageState.case_id == case_id)
            .order_by(CaseStageState.stage_no.asc())
        )
    ).scalars().all()
    transitions = (
        await db.execute(
            select(CaseStageTransition)
            .where(CaseStageTransition.case_id == case_id)
            .order_by(CaseStageTransition.created_at.desc())
            .limit(50)
        )
    ).scalars().all()

    if not stages:
        raise HTTPException(status_code=404, detail="Workflow not initialized for this case.")

    stage_11_done = any(
        s.stage_no == 11 and s.status == StageStatus.COMPLETED for s in stages
    )
    active_stages = [
        s.stage_no
        for s in stages
        if s.status in (StageStatus.IN_PROGRESS, StageStatus.COMPLETED, StageStatus.OVERRIDDEN)
    ]
    current_stage = max(active_stages) if active_stages else 1

    return WorkflowOverviewResponse(
        case_id=case_id,
        current_stage=current_stage,
        rollup_badge=compute_rollup_badge(current_stage, stage_11_done),
        stages=[
            StageStateResponse(
                stage_no=s.stage_no,
                milestone_code=s.milestone_code,
                status=s.status,
                sla_due_at=s.sla_due_at,
                started_at=s.started_at,
                completed_at=s.completed_at,
                skipped_reason=s.skipped_reason,
            )
            for s in stages
        ],
        transitions=[
            StageTransitionResponse(
                id=t.id,
                from_stage=t.from_stage,
                to_stage=t.to_stage,
                action=t.action,
                actor_staff_code_snapshot=t.actor_staff_code_snapshot,
                reason=t.reason,
                created_at=t.created_at,
            )
            for t in transitions
        ],
    )


async def start_stage(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    stage_no: int,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> WorkflowOverviewResponse:
    await _assert_vault_not_locked(db, case_id)
    if stage_no >= 5:
        await ensure_arbitrator_neutrality_unlocked(db, case_id, actor)

    stage = await _lock_stage_row(db, case_id, stage_no)
    now_utc = datetime.now(timezone.utc)
    stage.status = StageStatus.IN_PROGRESS
    stage.started_at = stage.started_at or now_utc

    db.add(
        CaseStageTransition(
            case_id=case_id,
            from_stage=max(1, stage_no - 1),
            to_stage=stage_no,
            action=StageAction.START,
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            reason=f"Started Stage {stage_no:02d}.",
        )
    )
    await db.commit()
    return await get_workflow_overview(db, case_id)


async def complete_stage(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    stage_no: int,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> WorkflowOverviewResponse:
    await _assert_vault_not_locked(db, case_id)
    if stage_no >= 4:
        await ensure_arbitrator_neutrality_unlocked(db, case_id, actor)

    stage = await _lock_stage_row(db, case_id, stage_no)
    _, _, required_doc_type = STAGE_CATALOG[stage_no]
    if required_doc_type is not None:
        doc_count = (
            await db.execute(
                select(func.count(CaseDocument.id)).where(
                    CaseDocument.case_id == case_id,
                    CaseDocument.doc_type == required_doc_type,
                )
            )
        ).scalar_one()
        if doc_count == 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "GATEKEEPER_DOC_MISSING",
                    "message": f"Required document '{required_doc_type}' must be uploaded before completing Stage {stage_no:02d}.",
                },
            )

    now_utc = datetime.now(timezone.utc)
    stage.status = StageStatus.COMPLETED
    stage.completed_at = now_utc

    if stage_no < 11:
        next_stage = await _lock_stage_row(db, case_id, stage_no + 1)
        if next_stage.status == StageStatus.PENDING:
            next_stage.status = StageStatus.IN_PROGRESS
            next_stage.started_at = now_utc
    else:
        lock_exists = (
            await db.execute(select(VaultLock.id).where(VaultLock.case_id == case_id))
        ).scalar_one_or_none()
        if lock_exists is None:
            db.add(
                VaultLock(
                    case_id=case_id,
                    lock_reason=VaultLockReason.STAGE_11_FINAL_AWARD,
                    locked_by_id=actor.user_id,
                )
            )

    db.add(
        CaseStageTransition(
            case_id=case_id,
            from_stage=stage_no,
            to_stage=min(11, stage_no + 1),
            action=StageAction.COMPLETE,
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            reason=f"Completed Stage {stage_no:02d}.",
        )
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_workflow",
            entity_id=str(case_id),
            action="STAGE_COMPLETED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={"completed_stage": stage_no, "vault_locked": stage_no == 11},
            ip_address=ip_address,
        ),
    )
    await db.commit()
    return await get_workflow_overview(db, case_id)


async def skip_stage_08(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    reason: str,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> WorkflowOverviewResponse:
    await _assert_vault_not_locked(db, case_id)
    stage_08 = await _lock_stage_row(db, case_id, 8)
    now_utc = datetime.now(timezone.utc)
    stage_08.status = StageStatus.SKIPPED
    stage_08.skipped_reason = reason
    stage_08.completed_at = now_utc

    stage_09 = await _lock_stage_row(db, case_id, 9)
    if stage_09.status == StageStatus.PENDING:
        stage_09.status = StageStatus.IN_PROGRESS
        stage_09.started_at = now_utc

    db.add(
        CaseStageTransition(
            case_id=case_id,
            from_stage=8,
            to_stage=9,
            action=StageAction.SKIP_STAGE_08,
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            reason=reason,
        )
    )
    await db.commit()
    return await get_workflow_overview(db, case_id)


async def override_workflow_stage(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    target_stage: int,
    reason: str,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> WorkflowOverviewResponse:
    target = await _lock_stage_row(db, case_id, target_stage)
    now_utc = datetime.now(timezone.utc)
    target.status = StageStatus.OVERRIDDEN
    target.started_at = target.started_at or now_utc

    db.add(
        CaseStageTransition(
            case_id=case_id,
            from_stage=None,
            to_stage=target_stage,
            action=StageAction.OVERRIDE,
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            reason=reason,
        )
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="case_workflow",
            entity_id=str(case_id),
            action="WORKFLOW_STAGE_OVERRIDE",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={"target_stage": target_stage},
            reason=reason,
            ip_address=ip_address,
        ),
    )
    await db.commit()
    return await get_workflow_overview(db, case_id)


async def _lock_stage_row(
    db: AsyncSession, case_id: uuid.UUID, stage_no: int
) -> CaseStageState:
    stmt = (
        select(CaseStageState)
        .where(CaseStageState.case_id == case_id, CaseStageState.stage_no == stage_no)
        .with_for_update()
    )
    stage = (await db.execute(stmt)).scalar_one_or_none()
    if stage is None:
        raise HTTPException(status_code=404, detail=f"Stage {stage_no:02d} not found.")
    return stage


async def _assert_vault_not_locked(db: AsyncSession, case_id: uuid.UUID) -> None:
    lock = (
        await db.execute(select(VaultLock).where(VaultLock.case_id == case_id))
    ).scalar_one_or_none()
    if lock is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "VAULT_LOCKED",
                "message": f"Case workflow and Vault are locked ({lock.lock_reason.value}).",
            },
        )