import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.rbac import AuthenticatedPrincipal
from app.modules.arbitrators.service import ensure_arbitrator_neutrality_unlocked
from app.modules.hearings.models import Hearing, HearingAttendance, HearingStatus
from app.modules.hearings.schemas import (
    HearingAttendanceResponse,
    HearingJoinResponse,
    HearingResponse,
)
from app.modules.vault.models import CaseDocument


def _build_jitsi_room_url(case_id: uuid.UUID, hearing_id: uuid.UUID) -> str:
    short_case = str(case_id).replace("-", "")[:8]
    short_hr = str(hearing_id).replace("-", "")[:8]
    return f"https://meet.jit.si/IIDRC-ODR-{short_case}-{short_hr}"


async def schedule_hearing(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    title: str,
    scheduled_at: datetime,
    duration_mins: int,
    host_arbitrator_id: uuid.UUID | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> HearingResponse:
    hearing_id = uuid.uuid4()
    hearing = Hearing(
        id=hearing_id,
        case_id=case_id,
        title=title.strip(),
        scheduled_at=scheduled_at,
        duration_mins=duration_mins,
        room_url=_build_jitsi_room_url(case_id, hearing_id),
        host_arbitrator_id=host_arbitrator_id,
        status=HearingStatus.SCHEDULED,
    )
    db.add(hearing)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="hearing",
            entity_id=str(hearing.id),
            action="HEARING_SCHEDULED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={
                "case_id": str(case_id),
                "title": hearing.title,
                "scheduled_at": scheduled_at.isoformat(),
                "room_url": hearing.room_url,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(hearing)
    return HearingResponse.model_validate(hearing)


async def list_case_hearings(
    db: AsyncSession, case_id: uuid.UUID
) -> list[HearingResponse]:
    rows = (
        (
            await db.execute(
                select(Hearing)
                .where(Hearing.case_id == case_id)
                .order_by(Hearing.scheduled_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [HearingResponse.model_validate(r) for r in rows]


async def join_hearing(
    db: AsyncSession,
    *,
    hearing_id: uuid.UUID,
    consent_recorded: bool,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> HearingJoinResponse:
    hearing = await db.get(Hearing, hearing_id)
    if hearing is None:
        raise HTTPException(status_code=404, detail="Hearing not found.")
    if hearing.status == HearingStatus.CANCELLED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot join a cancelled hearing.",
        )

    await ensure_arbitrator_neutrality_unlocked(db, hearing.case_id, actor)

    now_utc = datetime.now(timezone.utc)
    if hearing.status == HearingStatus.SCHEDULED:
        hearing.status = HearingStatus.LIVE

    attendance = HearingAttendance(
        hearing_id=hearing.id,
        user_id=actor.user_id,
        role_snapshot=actor.primary_role or (actor.roles[0] if actor.roles else "USER"),
        joined_at=now_utc,
        ip_address=ip_address,
        consent_recorded=consent_recorded,
    )
    db.add(attendance)
    await db.commit()
    await db.refresh(attendance)

    return HearingJoinResponse(
        attendance_id=attendance.id,
        hearing_id=hearing.id,
        room_url=hearing.room_url,
        status=hearing.status,
        joined_at=attendance.joined_at,
    )


async def leave_hearing(
    db: AsyncSession,
    *,
    hearing_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
) -> HearingAttendanceResponse:
    stmt = (
        select(HearingAttendance)
        .where(
            HearingAttendance.hearing_id == hearing_id,
            HearingAttendance.user_id == actor.user_id,
            HearingAttendance.left_at.is_(None),
        )
        .order_by(HearingAttendance.joined_at.desc())
        .limit(1)
    )
    attendance = (await db.execute(stmt)).scalar_one_or_none()
    if attendance is None:
        raise HTTPException(status_code=404, detail="Active attendance record not found.")

    attendance.left_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(attendance)
    return HearingAttendanceResponse.model_validate(attendance)


async def attach_recording_to_hearing(
    db: AsyncSession,
    *,
    hearing_id: uuid.UUID,
    recording_doc_id: uuid.UUID,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> HearingResponse:
    hearing = await db.get(Hearing, hearing_id)
    if hearing is None:
        raise HTTPException(status_code=404, detail="Hearing not found.")

    doc = await db.get(CaseDocument, recording_doc_id)
    if doc is None or doc.case_id != hearing.case_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Recording document not found in this case Vault.",
        )

    hearing.recording_doc_id = doc.id
    hearing.status = HearingStatus.COMPLETED

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="hearing",
            entity_id=str(hearing.id),
            action="HEARING_RECORDING_ATTACHED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={"recording_doc_id": str(doc.id), "sha256_hash": doc.sha256_hash},
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(hearing)
    return HearingResponse.model_validate(hearing)