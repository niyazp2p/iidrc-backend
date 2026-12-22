import hashlib
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.cloudinary_storage import upload_bytes_sync
from app.core.rbac import AuthenticatedPrincipal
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
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="arbitrator_assignment",
            entity_id=str(assignment.id),
            action="ARBITRATOR_INVITED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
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

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty declaration file.")
    if len(raw_bytes) > MAX_DECLARATION_BYTES:
        raise HTTPException(status_code=413, detail="Declaration file exceeds 15 MB limit.")

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    folder = f"iidrc_odr/cases/{case_id}/stage_04/neutrality"
    upload_meta = upload_bytes_sync(
        raw_bytes,
        folder=folder,
        public_id_prefix=f"sec12_{assignment.id}",
        resource_type="raw",
    )

    now_utc = datetime.now(timezone.utc)
    declaration = NeutralityDeclaration(
        assignment_id=assignment.id,
        case_id=case_id,
        cloudinary_public_id=upload_meta["public_id"],
        sha256_hash=sha256_hex,
        disclosure_notes=disclosure_notes,
        disclosed_to_claimant_at=now_utc,
        disclosed_to_respondent_at=now_utc,
        signed_at=now_utc,
    )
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
    await db.refresh(assignment)
    await db.refresh(declaration)

    email_payload = {
        "case_id": str(case_id),
        "arbitrator_name": actor.staff_code or str(actor.user_id),
        "signed_at_ist": format_ist(now_utc),
        "sha256_hash": sha256_hex,
        "disclosure_notes": disclosure_notes or "",
    }
    return _to_response(assignment, declaration), email_payload


async def get_declaration(
    db: AsyncSession, case_id: uuid.UUID
) -> NeutralityDeclarationResponse:
    assignment = await get_active_assignment(db, case_id)
    if assignment is None:
        raise HTTPException(status_code=404, detail="No arbitrator assignment found.")
    decl = await _get_declaration(db, assignment.id)
    if decl is None:
        raise HTTPException(status_code=404, detail="Section 12(1) declaration not uploaded yet.")
    return _to_decl_response(decl)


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