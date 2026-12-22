import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_permission,
)
from app.modules.hearings.schemas import (
    HearingAttendanceResponse,
    HearingCreateRequest,
    HearingJoinRequest,
    HearingJoinResponse,
    HearingRecordingAttachRequest,
    HearingResponse,
)
from app.modules.hearings.service import (
    attach_recording_to_hearing,
    join_hearing,
    leave_hearing,
    list_case_hearings,
    schedule_hearing,
)

case_hearings_router = APIRouter(prefix="/cases/{case_id}/hearings", tags=["Hearings"])
hearings_router = APIRouter(prefix="/hearings", tags=["Hearings"])


@case_hearings_router.post(
    "",
    response_model=HearingResponse,
    dependencies=[Depends(require_permission("hearings:manage"))],
)
async def schedule_hearing_endpoint(
    case_id: uuid.UUID,
    payload: HearingCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> HearingResponse:
    return await schedule_hearing(
        db,
        case_id=case_id,
        title=payload.title,
        scheduled_at=payload.scheduled_at,
        duration_mins=payload.duration_mins,
        host_arbitrator_id=payload.host_arbitrator_id,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@case_hearings_router.get("", response_model=list[HearingResponse])
async def list_hearings_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: AuthenticatedPrincipal = Depends(get_current_principal),
) -> list[HearingResponse]:
    return await list_case_hearings(db, case_id)


@hearings_router.post(
    "/{hearing_id}/join",
    response_model=HearingJoinResponse,
    dependencies=[Depends(require_permission("hearings:join"))],
)
async def join_hearing_endpoint(
    hearing_id: uuid.UUID,
    payload: HearingJoinRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> HearingJoinResponse:
    return await join_hearing(
        db,
        hearing_id=hearing_id,
        consent_recorded=payload.consent_recorded,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@hearings_router.post(
    "/{hearing_id}/leave",
    response_model=HearingAttendanceResponse,
    dependencies=[Depends(require_permission("hearings:join"))],
)
async def leave_hearing_endpoint(
    hearing_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> HearingAttendanceResponse:
    return await leave_hearing(db, hearing_id=hearing_id, actor=principal)


@hearings_router.post(
    "/{hearing_id}/recording",
    response_model=HearingResponse,
    dependencies=[Depends(require_permission("hearings:host"))],
)
async def attach_recording_endpoint(
    hearing_id: uuid.UUID,
    payload: HearingRecordingAttachRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> HearingResponse:
    return await attach_recording_to_hearing(
        db,
        hearing_id=hearing_id,
        recording_doc_id=payload.recording_doc_id,
        actor=principal,
        ip_address=extract_client_ip(request),
    )