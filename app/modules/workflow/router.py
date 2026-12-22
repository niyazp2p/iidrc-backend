import uuid

from fastapi import APIRouter, Depends, Path, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_permission,
    require_roles,
)
from app.modules.workflow.schemas import (
    StageActionReasonRequest,
    WorkflowOverrideRequest,
    WorkflowOverviewResponse,
)
from app.modules.workflow.service import (
    complete_stage,
    get_workflow_overview,
    initialize_workflow,
    override_workflow_stage,
    skip_stage_08,
    start_stage,
)

router = APIRouter(prefix="/cases/{case_id}/workflow", tags=["11-Stage Workflow"])


@router.post(
    "/initialize",
    response_model=WorkflowOverviewResponse,
    dependencies=[Depends(require_permission("workflow:stage:progress"))],
)
async def initialize_workflow_endpoint(
    case_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> WorkflowOverviewResponse:
    return await initialize_workflow(
        db,
        case_id=case_id,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.get("", response_model=WorkflowOverviewResponse)
async def get_workflow_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: AuthenticatedPrincipal = Depends(get_current_principal),
) -> WorkflowOverviewResponse:
    return await get_workflow_overview(db, case_id)


@router.post(
    "/stages/{stage_no}/start",
    response_model=WorkflowOverviewResponse,
    dependencies=[Depends(require_permission("workflow:stage:progress"))],
)
async def start_stage_endpoint(
    case_id: uuid.UUID,
    stage_no: int = Path(..., ge=1, le=11),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> WorkflowOverviewResponse:
    return await start_stage(
        db,
        case_id=case_id,
        stage_no=stage_no,
        actor=principal,
        ip_address=extract_client_ip(request) if request else None,
    )


@router.post(
    "/stages/{stage_no}/complete",
    response_model=WorkflowOverviewResponse,
    dependencies=[Depends(require_permission("workflow:stage:progress"))],
)
async def complete_stage_endpoint(
    case_id: uuid.UUID,
    stage_no: int = Path(..., ge=1, le=11),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> WorkflowOverviewResponse:
    return await complete_stage(
        db,
        case_id=case_id,
        stage_no=stage_no,
        actor=principal,
        ip_address=extract_client_ip(request) if request else None,
    )


@router.post(
    "/stage-08/skip",
    response_model=WorkflowOverviewResponse,
    dependencies=[Depends(require_permission("workflow:stage08:skip"))],
)
async def skip_stage_08_endpoint(
    case_id: uuid.UUID,
    payload: StageActionReasonRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> WorkflowOverviewResponse:
    return await skip_stage_08(
        db,
        case_id=case_id,
        reason=payload.reason,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.post(
    "/override",
    response_model=WorkflowOverviewResponse,
    dependencies=[Depends(require_roles("SUPER_ADMIN"))],
)
async def override_workflow_endpoint(
    case_id: uuid.UUID,
    payload: WorkflowOverrideRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> WorkflowOverviewResponse:
    return await override_workflow_stage(
        db,
        case_id=case_id,
        target_stage=payload.target_stage,
        reason=payload.reason,
        actor=principal,
        ip_address=extract_client_ip(request),
    )