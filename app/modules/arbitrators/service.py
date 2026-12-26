import hashlib
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.cloudinary_storage import (
    delete_asset_sync,
    generate_signed_url,
    upload_bytes_async,
)
from app.core.config import settings
from app.core.rbac import AuthenticatedPrincipal, RoleCode, UserStatus
from app.core.time_utils import format_ist
from app.modules.arbitrators.models import (
    ArbitratorAssignment,
    ArbitratorAssignmentStatus,
    NeutralityDeclaration,
)
from app.modules.arbitrators.schemas import (
    ArbitratorAssignmentResponse,
    NeutralityDeclarationResponse,
)

MAX_DECLARATION_BYTES = 15 * 1024 * 1024  # 15 MB


async def get_active_assignment(
    db: AsyncSession, case_id: uuid.UUID
) -> ArbitratorAssignment | None:
    stmt = (
        select(ArbitratorAssignment)
        .where(
            ArbitratorAssignment.case_id == case_id,
            ArbitratorAssignment.status.in_(
                [
                    ArbitratorAssignmentStatus.INVITED,
                    ArbitratorAssignmentStatus.ACCEPTED,
                ]
            ),
        )
        .order_by(ArbitratorAssignment.created_at.desc())
    )
    return (await db.execute(stmt)).scalars().first()


async def ensure_arbitrator_neutrality_unlocked(
    db: AsyncSession, case_id: uuid.UUID, principal: AuthenticatedPrincipal
) -> None:
    """Enforces Section 12(1) gate for ARBITRATOR callers before Vault/Stage-05+ access."""
    if "ARBITRATOR" not in principal.roles or "SUPER_ADMIN" in principal.roles:
        return

    assignment = await get_active_assignment(db, case_id)
    if (
        assignment is None
        or assignment.arbitrator_user_id != principal.user_id
        or assignment.status != ArbitratorAssignmentStatus.ACCEPTED
        or not assignment.vault_unlocked
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "SECTION_12_DECLARATION_REQUIRED",
                "message": "Upload and sign the Section 12(1) declaration to unlock the Case Vault.",
            },
        )


async def invite_arbitrator(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    arbitrator_user_id: uuid.UUID,
    expertise_matched: str | None,
    reason: str | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> ArbitratorAssignmentResponse:
    from app.modules.admin_iam.models import Role, User, UserRole
    from app.modules.cases.models import Case, CaseStatus

    case = (
        await db.execute(
            select(Case).where(Case.id == case_id, Case.is_deleted.is_(False))
        )
    ).scalar_one_or_none()
    if case is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found.")
    if case.is_archived or case.status not in {
        CaseStatus.REGISTERED.value,
        CaseStatus.PAUSED.value,
    }:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arbitrators can only be invited to active or paused registered cases.",
        )

    arb_user = (
        await db.execute(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(
                User.id == arbitrator_user_id,
                User.status == UserStatus.ACTIVE.value,
                Role.code == RoleCode.ARBITRATOR.value,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if arb_user is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Target user must be an active empanelled Arbitrator.",
        )

    existing = await get_active_assignment(db, case_id)
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active or pending arbitrator assignment already exists for this case.",
        )

    assignment = ArbitratorAssignment(
        case_id=case_id,
        arbitrator_user_id=arbitrator_user_id,
        expertise_matched=expertise_matched,
        status=ArbitratorAssignmentStatus.INVITED,
        vault_unlocked=False,
        invited_by_id=actor.user_id,
        reason=reason,
    )
    db.add(assignment)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active or pending arbitrator assignment already exists for this case.",
        ) from exc

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="arbitrator_assignment",
            entity_id=str(assignment.id),
            action="ARBITRATOR_INVITED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            new_value={
                "case_id": str(case_id),
                "arbitrator_user_id": str(arbitrator_user_id),
                "expertise_matched": expertise_matched,
            },
            reason=reason,
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(assignment)
    return _to_response(assignment, None)


async def respond_to_invitation(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    decision: ArbitratorAssignmentStatus,
    reason: str | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> ArbitratorAssignmentResponse:
    if decision not in (
        ArbitratorAssignmentStatus.ACCEPTED,
        ArbitratorAssignmentStatus.DECLINED,
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Decision must be ACCEPTED or DECLINED.",
        )

    assignment = await get_active_assignment(db, case_id)
    if assignment is None or assignment.arbitrator_user_id != actor.user_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No pending arbitrator invitation found for this case.",
        )
    if assignment.status != ArbitratorAssignmentStatus.INVITED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Invitation has already been {assignment.status.value.lower()}.",
        )

    old_status = assignment.status.value
    assignment.status = decision
    assignment.reason = reason or assignment.reason
    assignment.responded_at = datetime.now(timezone.utc)

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="arbitrator_assignment",
            entity_id=str(assignment.id),
            action=f"ARBITRATOR_{decision.value}",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            actor_role_snapshot=actor.primary_role,
            old_value={"status": old_status},
            new_value={"status": decision.value},
            reason=reason,
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(assignment)
    decl = await _get_declaration(db, assignment.id)
    return _to_response(assignment, decl)


async def upload_section_12_declaration(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    file: UploadFile,
    disclosure_notes: str | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> tuple[ArbitratorAssignmentResponse, dict]:
    from app.modules.admin_iam.models import User
    from app.modules.cases.models import Case, CaseParty, PartyRole

    assignment = await get_active_assignment(db, case_id)
    if assignment is None or assignment.arbitrator_user_id != actor.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the assigned arbitrator may upload the Section 12(1) declaration.",
        )
    if assignment.status != ArbitratorAssignmentStatus.ACCEPTED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Accept the arbitrator invitation before uploading the Section 12(1) declaration.",
        )

    existing_decl = await _get_declaration(db, assignment.id)
    if existing_decl is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Section 12(1) declaration has already been signed and locked.",
        )

    filename = (file.filename or "").strip() or f"sec12_{assignment.id}.pdf"
    is_pdf = filename.lower().endswith(".pdf") or file.content_type == "application/pdf"
    if not is_pdf:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Section 12(1) declaration must be uploaded as a PDF file.",
        )

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty declaration file.")
    if len(raw_bytes) > MAX_DECLARATION_BYTES:
        raise HTTPException(status_code=413, detail="Declaration file exceeds 15 MB limit.")

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    root_folder = settings.CLOUDINARY_ROOT_FOLDER or "iidrc_odr"
    folder = f"{root_folder}/cases/{case_id}/stage_04/neutrality"

    upload_meta = await upload_bytes_async(
        data=raw_bytes,
        filename=filename,
        folder=folder,
        delivery_type="authenticated",
        force_raw=True,
        max_mb=15,
    )

    now_utc = datetime.now(timezone.utc)
    declaration = NeutralityDeclaration(
        assignment_id=assignment.id,
        case_id=case_id,
        cloudinary_public_id=upload_meta.public_id,
        sha256_hash=sha256_hex,
        disclosure_notes=disclosure_notes.strip() if disclosure_notes else None,
        disclosed_to_claimant_at=now_utc,
        disclosed_to_respondent_at=now_utc,
        signed_at=now_utc,
    )
    try:
        db.add(declaration)
        assignment.vault_unlocked = True
        await db.flush()

        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="neutrality_declaration",
                entity_id=str(declaration.id),
                action="SECTION_12_DECLARATION_DISCLOSED",
                actor_id=actor.user_id,
                actor_staff_code_snapshot=actor.staff_code,
                actor_role_snapshot=actor.primary_role,
                new_value={
                    "case_id": str(case_id),
                    "assignment_id": str(assignment.id),
                    "sha256_hash": sha256_hex,
                    "vault_unlocked": True,
                },
                reason="Section 12(1) neutrality gate satisfied and Vault unlocked.",
                ip_address=ip_address,
            ),
        )
        await db.commit()
    except Exception:
        await db.rollback()
        delete_asset_sync(
            public_id=upload_meta.public_id,
            resource_type="raw",
            delivery_type="authenticated",
        )
        raise

    await db.refresh(assignment)
    await db.refresh(declaration)

    case = await db.get(Case, case_id)
    case_no = case.case_no if case and case.case_no else str(case_id)[:8].upper()
    arb_user = await db.get(User, actor.user_id)
    arbitrator_name = arb_user.full_name if arb_user else (actor.staff_code or "Arbitrator")

    party_rows = (
        await db.execute(
            select(CaseParty.email).where(
                CaseParty.case_id == case_id,
                CaseParty.party_role.in_(
                    [PartyRole.CLAIMANT.value, PartyRole.RESPONDENT.value]
                ),
                CaseParty.email.is_not(None),
            )
        )
    ).all()
    to_emails = list(
        dict.fromkeys(em.strip().lower() for (em,) in party_rows if em and em.strip())
    )

    frontend_base = (settings.FRONTEND_URL or "https://iidrc.com").rstrip("/")
    email_dispatch = {
        "to_emails": to_emails,
        "case_no": case_no,
        "context": {
            "case_no": case_no,
            "recipient_name": "Party",
            "arbitrator_name": arbitrator_name,
            "signed_at_ist": format_ist(now_utc),
            "sha256_hash": sha256_hex,
            "disclosure_notes": disclosure_notes.strip() if disclosure_notes else "",
            "vault_url": f"{frontend_base}/portal/cases/{case_id}",
        },
    }
    return _to_response(assignment, declaration), email_dispatch


async def get_current_assignment(
    db: AsyncSession,
    case_id: uuid.UUID,
    *,
    actor: AuthenticatedPrincipal,
) -> ArbitratorAssignmentResponse:
    from app.modules.cases.models import Case
    from app.modules.cases.service import _check_case_access

    assignment = await get_active_assignment(db, case_id)
    if assignment is None:
        raise HTTPException(status_code=404, detail="No arbitrator assignment found.")

    if assignment.arbitrator_user_id != actor.user_id:
        case = (
            await db.execute(
                select(Case).where(Case.id == case_id, Case.is_deleted.is_(False))
            )
        ).scalar_one_or_none()
        if case is None:
            raise HTTPException(status_code=404, detail="Case not found.")
        await _check_case_access(db, actor, case)

    decl = await _get_declaration(db, assignment.id)
    return _to_response(assignment, decl)


async def get_declaration(
    db: AsyncSession,
    case_id: uuid.UUID,
    *,
    actor: AuthenticatedPrincipal,
) -> NeutralityDeclarationResponse:
    from app.modules.cases.models import Case
    from app.modules.cases.service import _check_case_access

    assignment = await get_active_assignment(db, case_id)
    is_own_assignment = (
        assignment is not None and assignment.arbitrator_user_id == actor.user_id
    )
    if not is_own_assignment:
        case = (
            await db.execute(
                select(Case).where(Case.id == case_id, Case.is_deleted.is_(False))
            )
        ).scalar_one_or_none()
        if case is None:
            raise HTTPException(status_code=404, detail="Case not found.")
        await _check_case_access(db, actor, case)

    if assignment is None:
        raise HTTPException(status_code=404, detail="No arbitrator assignment found.")
    decl = await _get_declaration(db, assignment.id)
    if decl is None:
        raise HTTPException(
            status_code=404, detail="Section 12(1) declaration not uploaded yet."
        )
    return _to_decl_response(decl)


async def get_declaration_download_url(
    db: AsyncSession,
    case_id: uuid.UUID,
    *,
    actor: AuthenticatedPrincipal,
) -> dict:
    decl = await get_declaration(db, case_id, actor=actor)
    ttl = getattr(settings, "CLOUDINARY_SIGNED_URL_TTL_SECONDS", 300)
    signed_url = generate_signed_url(
        public_id=decl.cloudinary_public_id,
        resource_type="raw",
        delivery_type="authenticated",
        ttl_seconds=ttl,
        as_attachment=False,
    )
    return {
        "case_id": str(case_id),
        "sha256_hash": decl.sha256_hash,
        "signed_url": signed_url,
        "expires_in_seconds": ttl,
    }


async def list_my_arbitrator_assignments(
    db: AsyncSession,
    *,
    actor: AuthenticatedPrincipal,
) -> list[dict]:
    from app.modules.cases.models import Case

    rows = (
        await db.execute(
            select(ArbitratorAssignment, Case, NeutralityDeclaration.signed_at)
            .join(Case, Case.id == ArbitratorAssignment.case_id)
            .outerjoin(
                NeutralityDeclaration,
                NeutralityDeclaration.assignment_id == ArbitratorAssignment.id,
            )
            .where(
                ArbitratorAssignment.arbitrator_user_id == actor.user_id,
                Case.is_deleted.is_(False),
            )
            .order_by(ArbitratorAssignment.created_at.desc())
        )
    ).all()

    return [
        {
            "assignment_id": str(assign.id),
            "case_id": str(case.id),
            "case_no": case.case_no,
            "title": case.title,
            "status": assign.status.value,
            "expertise_matched": assign.expertise_matched,
            "vault_unlocked": bool(assign.vault_unlocked),
            "reason": assign.reason,
            "responded_at": assign.responded_at.isoformat() if assign.responded_at else None,
            "declaration_signed_at": signed_at.isoformat() if signed_at else None,
        }
        for assign, case, signed_at in rows
    ]


async def _get_declaration(
    db: AsyncSession, assignment_id: uuid.UUID
) -> NeutralityDeclaration | None:
    stmt = select(NeutralityDeclaration).where(
        NeutralityDeclaration.assignment_id == assignment_id
    )
    return (await db.execute(stmt)).scalars().first()


def _to_decl_response(decl: NeutralityDeclaration) -> NeutralityDeclarationResponse:
    return NeutralityDeclarationResponse(
        id=decl.id,
        assignment_id=decl.assignment_id,
        case_id=decl.case_id,
        declaration_doc_id=decl.declaration_doc_id,
        cloudinary_public_id=decl.cloudinary_public_id,
        sha256_hash=decl.sha256_hash,
        disclosure_notes=decl.disclosure_notes,
        disclosed_to_claimant_at=decl.disclosed_to_claimant_at,
        disclosed_to_respondent_at=decl.disclosed_to_respondent_at,
        signed_at=decl.signed_at,
    )


def _to_response(
    assignment: ArbitratorAssignment, decl: NeutralityDeclaration | None
) -> ArbitratorAssignmentResponse:
    return ArbitratorAssignmentResponse(
        id=assignment.id,
        case_id=assignment.case_id,
        arbitrator_user_id=assignment.arbitrator_user_id,
        expertise_matched=assignment.expertise_matched,
        status=assignment.status,
        vault_unlocked=assignment.vault_unlocked,
        reason=assignment.reason,
        responded_at=assignment.responded_at,
        declaration=_to_decl_response(decl) if decl else None,
    )