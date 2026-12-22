import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import AuthenticatedPrincipal, require_any_permission, require_permission
from app.modules.auth.dependencies import RequestMeta, get_request_meta
from app.modules.cases import emails, service
from app.modules.cases.models import CaseStatus
from app.modules.cases.schemas import (
    CaseAssignManagerRequest,
    CaseAssignmentResponse,
    CaseDetailResponse,
    CaseDirectRegisterRequest,
    CaseDraftCreateRequest,
    CaseListResponse,
    CaseMessageResponse,
    CaseReassignManagerRequest,
    CaseReasonRequest,
    CaseReviewApproveRequest,
    CaseReviewRejectRequest,
    CaseReviewReturnRequest,
    CaseUpdateRequest,
)

router = APIRouter()


def _dispatch_email(dispatch: service.CaseEmailDispatch | None) -> None:
    if dispatch is None:
        return
    if dispatch.kind == "assigned_cm":
        emails.enqueue_case_assigned_cm_email(**dispatch.kwargs)
    elif dispatch.kind == "status_update":
        emails.enqueue_case_status_update_email(**dispatch.kwargs)


# ---------------------------------------------------------------------------
# Cases (Intake, List, Detail, Update, Submit)
# ---------------------------------------------------------------------------


@router.post(
    "/cases/drafts",
    response_model=CaseDetailResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Cases"],
    summary="Create Case Draft",
)
async def create_case_draft(
    payload: CaseDraftCreateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:create")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    return await service.create_case_draft(db, principal=principal, payload=payload, meta=meta)


@router.post(
    "/cases/register",
    response_model=CaseDetailResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Cases"],
    summary="Register Case Directly",
)
async def register_case_direct(
    payload: CaseDirectRegisterRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:review")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    resp, dispatch = await service.register_case_direct(
        db, principal=principal, payload=payload, meta=meta
    )
    _dispatch_email(dispatch)
    return resp


@router.get(
    "/cases",
    response_model=CaseListResponse,
    tags=["Cases"],
    summary="List Cases (Role-Scoped)",
)
async def list_cases(
    search: str | None = Query(default=None, max_length=160),
    case_status: CaseStatus | None = Query(default=None, alias="status"),
    dispute_category: str | None = Query(default=None, max_length=80),
    claimant_org_id: uuid.UUID | None = Query(default=None),
    assigned_manager_id: uuid.UUID | None = Query(default=None),
    stage: int | None = Query(default=None, ge=0, le=11),
    is_paused: bool | None = Query(default=None),
    is_archived: bool | None = Query(default=None),
    unassigned_only: bool = Query(default=False),
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("cases:read:all", "cases:read:assigned")
    ),
) -> CaseListResponse:
    return await service.list_cases(
        db,
        principal=principal,
        search=search,
        status=case_status,
        dispute_category=dispute_category,
        claimant_org_id=claimant_org_id,
        assigned_manager_id=assigned_manager_id,
        stage=stage,
        is_paused=is_paused,
        is_archived=is_archived,
        unassigned_only=unassigned_only,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )


# Declared before /{case_id} so 'review-queue' is not parsed as a UUID
@router.get(
    "/cases/review-queue",
    response_model=CaseListResponse,
    tags=["Cases"],
    summary="List Case Review Queue (FIFO)",
)
async def list_review_queue(
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:review")),
) -> CaseListResponse:
    return await service.list_cases(
        db,
        principal=principal,
        limit=limit,
        offset=offset,
        fifo_review_queue=True,
    )


@router.get(
    "/cases/{case_id}",
    response_model=CaseDetailResponse,
    tags=["Cases"],
    summary="Get Case Detail",
)
async def get_case(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("cases:read:all", "cases:read:assigned")
    ),
) -> CaseDetailResponse:
    return await service.get_case_detail(db, principal=principal, case_id=case_id)


@router.patch(
    "/cases/{case_id}",
    response_model=CaseDetailResponse,
    tags=["Cases"],
    summary="Update Case",
)
async def update_case(
    case_id: uuid.UUID,
    payload: CaseUpdateRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_any_permission("cases:create", "cases:review")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    return await service.update_case(
        db, principal=principal, case_id=case_id, payload=payload, meta=meta
    )


@router.post(
    "/cases/{case_id}/submit",
    response_model=CaseDetailResponse,
    tags=["Cases"],
    summary="Submit Draft Case for Review",
)
async def submit_case(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:create")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    return await service.submit_case(db, principal=principal, case_id=case_id, meta=meta)


# ---------------------------------------------------------------------------
# Case Review
# ---------------------------------------------------------------------------


@router.post(
    "/cases/{case_id}/review/start",
    response_model=CaseDetailResponse,
    tags=["Case Review"],
    summary="Start Case Review",
)
async def start_case_review(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:review")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    return await service.start_case_review(db, principal=principal, case_id=case_id, meta=meta)


@router.post(
    "/cases/{case_id}/review/approve",
    response_model=CaseDetailResponse,
    tags=["Case Review"],
    summary="Approve & Register Case",
)
async def approve_case_review(
    case_id: uuid.UUID,
    payload: CaseReviewApproveRequest | None = None,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:review")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    resp, dispatch = await service.approve_case_review(
        db,
        principal=principal,
        case_id=case_id,
        review_notes=payload.review_notes if payload else None,
        meta=meta,
    )
    _dispatch_email(dispatch)
    return resp


@router.post(
    "/cases/{case_id}/review/return",
    response_model=CaseDetailResponse,
    tags=["Case Review"],
    summary="Return Case for Correction",
)
async def return_case_review(
    case_id: uuid.UUID,
    payload: CaseReviewReturnRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:review")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    resp, dispatch = await service.return_case_review(
        db,
        principal=principal,
        case_id=case_id,
        review_notes=payload.review_notes,
        meta=meta,
    )
    _dispatch_email(dispatch)
    return resp


@router.post(
    "/cases/{case_id}/review/reject",
    response_model=CaseDetailResponse,
    tags=["Case Review"],
    summary="Reject Case",
)
async def reject_case_review(
    case_id: uuid.UUID,
    payload: CaseReviewRejectRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:review")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    resp, dispatch = await service.reject_case_review(
        db,
        principal=principal,
        case_id=case_id,
        reason=payload.reason,
        meta=meta,
    )
    _dispatch_email(dispatch)
    return resp


# ---------------------------------------------------------------------------
# Case Allocation
# ---------------------------------------------------------------------------


@router.post(
    "/cases/{case_id}/assignments",
    response_model=CaseAssignmentResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Case Allocation"],
    summary="Assign Case Manager",
)
async def assign_case_manager(
    case_id: uuid.UUID,
    payload: CaseAssignManagerRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:assign:manager")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseAssignmentResponse:
    resp, dispatch = await service.assign_case_manager(
        db,
        principal=principal,
        case_id=case_id,
        case_manager_id=payload.case_manager_id,
        assignment_role=payload.assignment_role,
        reason=payload.reason,
        meta=meta,
    )
    _dispatch_email(dispatch)
    return resp


@router.post(
    "/cases/{case_id}/assignments/reassign",
    response_model=CaseAssignmentResponse,
    tags=["Case Allocation"],
    summary="Reassign Primary Case Manager",
)
async def reassign_primary_manager(
    case_id: uuid.UUID,
    payload: CaseReassignManagerRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:assign:manager")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseAssignmentResponse:
    resp, dispatch = await service.reassign_primary_manager(
        db,
        principal=principal,
        case_id=case_id,
        new_case_manager_id=payload.new_case_manager_id,
        reason=payload.reason,
        meta=meta,
    )
    _dispatch_email(dispatch)
    return resp


@router.delete(
    "/cases/{case_id}/assignments/{assignment_id}",
    response_model=CaseMessageResponse,
    tags=["Case Allocation"],
    summary="Unassign Case Manager",
)
async def unassign_case_manager(
    case_id: uuid.UUID,
    assignment_id: uuid.UUID,
    reason: str = Query(..., min_length=3, max_length=1000),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:assign:manager")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseMessageResponse:
    await service.unassign_case_manager(
        db,
        principal=principal,
        case_id=case_id,
        assignment_id=assignment_id,
        reason=reason,
        meta=meta,
    )
    return CaseMessageResponse(case_id=case_id, message="Case Manager unassigned successfully.")


@router.get(
    "/cases/{case_id}/assignments/history",
    response_model=list[CaseAssignmentResponse],
    tags=["Case Allocation"],
    summary="Get Case Assignment History",
)
async def get_assignment_history(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _principal: AuthenticatedPrincipal = Depends(
        require_any_permission("cases:assign:manager", "cases:read:all")
    ),
) -> list[CaseAssignmentResponse]:
    return await service.get_assignment_history(db, case_id=case_id)


# ---------------------------------------------------------------------------
# Case Lifecycle
# ---------------------------------------------------------------------------


@router.post(
    "/cases/{case_id}/pause",
    response_model=CaseDetailResponse,
    tags=["Case Lifecycle"],
    summary="Pause Case (Freeze SLA)",
)
async def pause_case(
    case_id: uuid.UUID,
    payload: CaseReasonRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:pause")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    return await service.pause_case(
        db, principal=principal, case_id=case_id, reason=payload.reason, meta=meta
    )


@router.post(
    "/cases/{case_id}/resume",
    response_model=CaseDetailResponse,
    tags=["Case Lifecycle"],
    summary="Resume Paused Case",
)
async def resume_case(
    case_id: uuid.UUID,
    payload: CaseReasonRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:pause")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    return await service.resume_case(
        db, principal=principal, case_id=case_id, reason=payload.reason, meta=meta
    )


@router.post(
    "/cases/{case_id}/withdraw",
    response_model=CaseDetailResponse,
    tags=["Case Lifecycle"],
    summary="Withdraw Case (Archive)",
)
async def withdraw_case(
    case_id: uuid.UUID,
    payload: CaseReasonRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:withdraw")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    resp, dispatch = await service.withdraw_case(
        db, principal=principal, case_id=case_id, reason=payload.reason, meta=meta
    )
    _dispatch_email(dispatch)
    return resp


@router.post(
    "/cases/{case_id}/settle",
    response_model=CaseDetailResponse,
    tags=["Case Lifecycle"],
    summary="Settle Case (Archive)",
)
async def settle_case(
    case_id: uuid.UUID,
    payload: CaseReasonRequest,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(require_permission("cases:settle")),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseDetailResponse:
    resp, dispatch = await service.settle_case(
        db, principal=principal, case_id=case_id, reason=payload.reason, meta=meta
    )
    _dispatch_email(dispatch)
    return resp


@router.delete(
    "/cases/{case_id}",
    response_model=CaseMessageResponse,
    tags=["Case Lifecycle"],
    summary="Soft-Delete Case (Pre-Stage 02 Only)",
)
async def soft_delete_case(
    case_id: uuid.UUID,
    reason: str = Query(..., min_length=3, max_length=2000),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(
        require_permission("cases:soft_delete:error_only")
    ),
    meta: RequestMeta = Depends(get_request_meta),
) -> CaseMessageResponse:
    await service.soft_delete_case(
        db, principal=principal, case_id=case_id, reason=reason, meta=meta
    )
    return CaseMessageResponse(case_id=case_id, message="Case soft-deleted successfully.")