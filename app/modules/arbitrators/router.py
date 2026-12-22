import uuid

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.rbac import (
    AuthenticatedPrincipal,
    extract_client_ip,
    get_current_principal,
    require_permission,
)
from app.modules.arbitrators.schemas import (
    ArbitratorAssignmentResponse,
    ArbitratorInviteRequest,
    ArbitratorRespondRequest,
    NeutralityDeclarationResponse,
)
from app.modules.arbitrators.service import (
    get_declaration,
    invite_arbitrator,
    respond_to_invitation,
    upload_section_12_declaration,
)
from app.workers.tasks.email_tasks import send_templated_email

router = APIRouter(prefix="/cases/{case_id}/arbitrator", tags=["Arbitrators & Neutrality"])


@router.post(
    "/invite",
    response_model=ArbitratorAssignmentResponse,
    dependencies=[Depends(require_permission("cases:assign:arbitrator"))],
)
async def invite_arbitrator_endpoint(
    case_id: uuid.UUID,
    payload: ArbitratorInviteRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ArbitratorAssignmentResponse:
    return await invite_arbitrator(
        db,
        case_id=case_id,
        arbitrator_user_id=payload.arbitrator_user_id,
        expertise_matched=payload.expertise_matched,
        reason=payload.reason,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.post("/respond", response_model=ArbitratorAssignmentResponse)
async def respond_invitation_endpoint(
    case_id: uuid.UUID,
    payload: ArbitratorRespondRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ArbitratorAssignmentResponse:
    return await respond_to_invitation(
        db,
        case_id=case_id,
        decision=payload.decision,
        reason=payload.reason,
        actor=principal,
        ip_address=extract_client_ip(request),
    )


@router.post("/declaration", response_model=ArbitratorAssignmentResponse)
async def upload_declaration_endpoint(
    case_id: uuid.UUID,
    request: Request,
    file: UploadFile = File(...),
    disclosure_notes: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ArbitratorAssignmentResponse:
    response, email_ctx = await upload_section_12_declaration(
        db,
        case_id=case_id,
        file=file,
        disclosure_notes=disclosure_notes,
        actor=principal,
        ip_address=extract_client_ip(request),
    )
    # Commit-before-dispatch: enqueue disclosure email only after DB commit succeeds.
    try:
        send_templated_email.delay(
            template_name="declaration_disclosed.html",
            subject=f"Section 12(1) Declaration Disclosed — Case {case_id}",
            context=email_ctx,
        )
    except Exception:
        pass
    return response


@router.get("/declaration", response_model=NeutralityDeclarationResponse)
async def get_declaration_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NeutralityDeclarationResponse:
    return await get_declaration(db, case_id)