import uuid

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.logging import get_logger
from app.core.rbac import (
    AuthenticatedPrincipal,
    RoleCode,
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
    get_current_assignment,
    get_declaration,
    get_declaration_download_url,
    invite_arbitrator,
    list_my_arbitrator_assignments,
    respond_to_invitation,
    upload_section_12_declaration,
)
from app.workers.tasks.email_tasks import send_templated_email

logger = get_logger("app.modules.arbitrators.router")

router = APIRouter(prefix="/cases/{case_id}/arbitrator", tags=["Arbitrators & Neutrality"])
arbitrator_me_router = APIRouter(prefix="/arbitrator/me", tags=["Arbitrator Portal"])


@arbitrator_me_router.get("/assignments")
async def list_my_assignments_endpoint(
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> list[dict]:
    if not principal.has_any_role(RoleCode.ARBITRATOR) and not principal.is_super_admin:
        raise ForbiddenError("Only arbitrators can access /arbitrator/me/assignments.")
    return await list_my_arbitrator_assignments(db, actor=principal)


@router.get("", response_model=ArbitratorAssignmentResponse)
async def get_current_assignment_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ArbitratorAssignmentResponse:
    return await get_current_assignment(db, case_id, actor=principal)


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
    response, email_dispatch = await upload_section_12_declaration(
        db,
        case_id=case_id,
        file=file,
        disclosure_notes=disclosure_notes,
        actor=principal,
        ip_address=extract_client_ip(request),
    )

    to_emails = email_dispatch.get("to_emails") or []
    case_no = email_dispatch.get("case_no") or str(case_id)[:8].upper()
    if to_emails:
        try:
            brand = settings.BRAND_SHORT_NAME or "IIDRC"
            send_templated_email.delay(
                to_emails=to_emails,
                subject=f"{brand} — Section 12(1) Declaration Disclosed ({case_no})",
                template_name="declaration_disclosed.html",
                context=email_dispatch["context"],
                reply_to=settings.BRAND_SUPPORT_EMAIL or "support@iidrc.com",
                reference_id=str(case_id),
            )
        except Exception as exc:
            logger.warning(
                f"Failed to enqueue Section 12(1) disclosure email case_id={case_id}: {exc}"
            )

    return response


@router.get("/declaration", response_model=NeutralityDeclarationResponse)
async def get_declaration_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> NeutralityDeclarationResponse:
    return await get_declaration(db, case_id, actor=principal)


@router.get("/declaration/download")
async def get_declaration_download_endpoint(
    case_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> dict:
    return await get_declaration_download_url(db, case_id, actor=principal)