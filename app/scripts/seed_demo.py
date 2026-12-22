import hashlib
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.core.audit import AuditEvent, write_audit_log_sync
from app.core.config import settings
from app.core.database import get_sync_db
from app.core.id_generator import format_staff_code, next_sequence_value_sync
from app.core.rbac import RoleCode, RoleScope, UserStatus
from app.core.security import get_password_hash
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.arbitrators.models import (
    ArbitratorAssignment,
    ArbitratorAssignmentStatus,
    NeutralityDeclaration,
)
from app.modules.cases.models import Case, CaseParty, CaseStatus, PartyRole
from app.modules.platform_users.models import ClientOrg
from app.modules.hearings.models import Hearing, HearingStatus
from app.modules.invoicing.models import Invoice, InvoiceStatus, InvoiceType
from app.modules.notices.models import Notice, NoticeChannel, NoticeDelivery, NoticeDeliveryStatus
from app.modules.vault.models import (
    CaseDocument,
    DocumentVisibility,
    VaultLock,
    VaultLockReason,
)
from app.modules.workflow.models import (
    CaseStageState,
    CaseStageTransition,
    StageAction,
    StageStatus,
)

DEMO_TAG = "DEMO2027"
DEMO_PASS = os.getenv("SEED_DEMO_PASSWORD", "DemoPass@2027!")

STAGE_CATALOG: dict[int, tuple[str, int]] = {
    1: ("ALLOCATION_UPLOAD", 3),
    2: ("SEC_21_NOTICE", 7),
    3: ("COMMENCEMENT", 3),
    4: ("ARBITRATOR_SEC_12", 7),
    5: ("TRIBUNAL_PO1", 7),
    6: ("STATEMENT_OF_CLAIM", 14),
    7: ("DEFENCE_FOLLOWUP", 14),
    8: ("INTERIM_RELIEF_SEC_17", 10),
    9: ("HEARING_COORDINATION", 14),
    10: ("INTERIM_ORDERS", 7),
    11: ("FINAL_AWARD_SEC_31", 15),
}


def _get_or_create_role_id(session, code: RoleCode) -> uuid.UUID:
    role = session.execute(select(Role).where(Role.code == code.value)).scalar_one()
    return role.id


def _get_or_create_user(
    session,
    *,
    email: str,
    full_name: str,
    role_code: RoleCode,
    scope: RoleScope,
    seq_key: str,
    claimant_org_id: uuid.UUID | None = None,
    loan_id: str | None = None,
) -> User:
    existing = session.execute(
        select(User).where(User.email == email.lower())
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    seq = next_sequence_value_sync(session, seq_key)
    staff_code = format_staff_code(role_code.value, seq) if scope == RoleScope.PLATFORM else None

    user = User(
        email=email.lower(),
        full_name=full_name,
        password_hash=get_password_hash(DEMO_PASS),
        staff_code=staff_code,
        loan_id=loan_id,
        claimant_org_id=claimant_org_id,
        scope=scope.value,
        status=UserStatus.ACTIVE.value,
        token_version=1,
        must_change_password=False,
    )
    session.add(user)
    session.flush()

    role_id = _get_or_create_role_id(session, role_code)
    session.add(UserRole(user_id=user.id, role_id=role_id, assigned_by_id=None))
    return user


def _seed_workflow_states(
    session,
    *,
    case_id: uuid.UUID,
    target_stage: int,
    actor_id: uuid.UUID,
    close_stage_11: bool,
) -> None:
    existing_count = len(
        session.execute(
            select(CaseStageState.id).where(CaseStageState.case_id == case_id)
        ).all()
    )
    if existing_count > 0:
        return

    now_utc = datetime.now(timezone.utc)
    for stage_no, (code, sla_days) in STAGE_CATALOG.items():
        if close_stage_11 and stage_no <= 11:
            st = StageStatus.COMPLETED
            started_at = now_utc - timedelta(days=60 - stage_no * 3)
            completed_at = started_at + timedelta(days=2)
        elif stage_no < target_stage:
            st = StageStatus.COMPLETED
            started_at = now_utc - timedelta(days=30 - stage_no * 2)
            completed_at = started_at + timedelta(days=1)
        elif stage_no == target_stage:
            st = StageStatus.IN_PROGRESS
            started_at = now_utc - timedelta(days=2)
            completed_at = None
        else:
            st = StageStatus.PENDING
            started_at = None
            completed_at = None

        session.add(
            CaseStageState(
                case_id=case_id,
                stage_no=stage_no,
                milestone_code=code,
                status=st,
                sla_due_at=now_utc + timedelta(days=sla_days),
                started_at=started_at,
                completed_at=completed_at,
            )
        )

    session.add(
        CaseStageTransition(
            case_id=case_id,
            from_stage=None,
            to_stage=11 if close_stage_11 else target_stage,
            action=StageAction.COMPLETE if close_stage_11 else StageAction.START,
            actor_id=actor_id,
            actor_staff_code_snapshot="DEMO_SEED",
            reason="Seeded 11-stage workflow state.",
        )
    )


def seed_demo() -> None:
    year = datetime.now(timezone.utc).year
    now_utc = datetime.now(timezone.utc)

    with get_sync_db() as session:
        sa_user = session.execute(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(Role.code == RoleCode.SUPER_ADMIN.value)
            .limit(1)
        ).scalar_one_or_none()
        actor_id = sa_user.id if sa_user else None

        # 1. NBFC Claimant Org
        org = session.execute(
            select(ClientOrg).where(ClientOrg.code == "NBFC_DEMO")
        ).scalar_one_or_none()
        if org is None:
            org = ClientOrg(
                code="NBFC_DEMO",
                name="Apex Retail Finance Demo Ltd.",
                org_type="NBFC",
                serial_prefix="APX",
                is_active=True,
            )
            session.add(org)
            session.flush()

        # 2. Staff & Claimant Users
        claimant = _get_or_create_user(
            session,
            email="claimant.demo@iidrc.com",
            full_name="Apex ODR Desk",
            role_code=RoleCode.CLAIMANT,
            scope=RoleScope.CASE_PARTY,
            seq_key="STAFF:CL",
            claimant_org_id=org.id,
        )
        cm1 = _get_or_create_user(
            session,
            email="cm1.demo@iidrc.com",
            full_name="Ananya Rao",
            role_code=RoleCode.CASE_MANAGER,
            scope=RoleScope.PLATFORM,
            seq_key="STAFF:CM",
        )
        cm2 = _get_or_create_user(
            session,
            email="cm2.demo@iidrc.com",
            full_name="Vikram Kulkarni",
            role_code=RoleCode.CASE_MANAGER,
            scope=RoleScope.PLATFORM,
            seq_key="STAFF:CM",
        )
        arb1 = _get_or_create_user(
            session,
            email="arb1.demo@iidrc.com",
            full_name="Justice (Retd.) R. Mehta",
            role_code=RoleCode.ARBITRATOR,
            scope=RoleScope.PLATFORM,
            seq_key="STAFF:ARB",
        )
        arb2 = _get_or_create_user(
            session,
            email="arb2.demo@iidrc.com",
            full_name="Adv. S. Deshmukh",
            role_code=RoleCode.ARBITRATOR,
            scope=RoleScope.PLATFORM,
            seq_key="STAFF:ARB",
        )

        # 3. 10 Cases across stages (including Stage 11 locked award)
        stage_plan = [1, 2, 3, 4, 5, 6, 7, 9, 10, 11]
        created_cases: list[Case] = []

        for idx, stage_no in enumerate(stage_plan, start=1):
            case_no = f"IIDRC-{year}-D{idx:03d}"
            loan_id = f"LN-DEMO-{idx:04d}"
            is_final = stage_no == 11

            existing = session.execute(
                select(Case).where(Case.case_no == case_no)
            ).scalar_one_or_none()

            if existing is None:
                c = Case(
                    case_no=case_no,
                    client_serial_no=f"APX-{year}-D{idx:03d}",
                    title=f"Apex Finance vs Borrower #{idx} ({DEMO_TAG})",
                    dispute_category="NBFC Loan Recovery",
                    claim_amount=Decimal(str(150000 + idx * 45000)),
                    loan_id=loan_id,
                    claimant_org_id=org.id,
                    created_by_id=claimant.id,
                    status=CaseStatus.CLOSED if is_final else CaseStatus.REGISTERED,
                    current_stage=stage_no,
                    is_archived=is_final,
                )
                session.add(c)
                session.flush()

                session.add(
                    CaseParty(
                        case_id=c.id,
                        party_role=PartyRole.CLAIMANT,
                        full_name=org.name,
                        email=claimant.email,
                        is_primary=True,
                    )
                )
                session.add(
                    CaseParty(
                        case_id=c.id,
                        party_role=PartyRole.RESPONDENT,
                        full_name=f"Borrower Demo {idx}",
                        email=f"borrower{idx}.demo@iidrc.com",
                        is_primary=True,
                    )
                )
                existing = c

            created_cases.append(existing)

            if actor_id:
                _seed_workflow_states(
                    session,
                    case_id=existing.id,
                    target_stage=stage_no,
                    actor_id=actor_id,
                    close_stage_11=is_final,
                )

            # Seed a SHA-256 Vault document on Case #10 (Stage 11 Final Award) + VaultLock
            if is_final:
                award_bytes = f"FINAL ARBITRAL AWARD — {case_no} — SEC 31".encode("utf-8")
                award_hash = hashlib.sha256(award_bytes).hexdigest()
                existing_doc = session.execute(
                    select(CaseDocument).where(
                        CaseDocument.case_id == existing.id,
                        CaseDocument.doc_type == "FINAL_AWARD",
                    )
                ).scalar_one_or_none()
                if existing_doc is None:
                    session.add(
                        CaseDocument(
                            case_id=existing.id,
                            stage_no=11,
                            doc_type="FINAL_AWARD",
                            visibility=DocumentVisibility.SHARED_WITH_PARTIES,
                            version_no=1,
                            original_filename=f"{case_no}_final_award.pdf",
                            mime_type="application/pdf",
                            file_size_bytes=len(award_bytes),
                            cloudinary_public_id=f"iidrc_odr/cases/{existing.id}/stage_11/final_award",
                            secure_url=f"https://res.cloudinary.demo/iidrc_odr/cases/{existing.id}/stage_11/final_award.pdf",
                            sha256_hash=award_hash,
                            uploaded_by_id=arb1.id,
                            is_locked=True,
                        )
                    )
                existing_lock = session.execute(
                    select(VaultLock).where(VaultLock.case_id == existing.id)
                ).scalar_one_or_none()
                if existing_lock is None:
                    session.add(
                        VaultLock(
                            case_id=existing.id,
                            lock_reason=VaultLockReason.STAGE_11_FINAL_AWARD,
                            locked_by_id=actor_id,
                        )
                    )

        # 4. Arbitrator assignments (Case #4 unlocked via Sec 12(1), Case #5 pending)
        case_4 = created_cases[3]
        assign_4 = session.execute(
            select(ArbitratorAssignment).where(ArbitratorAssignment.case_id == case_4.id)
        ).scalar_one_or_none()
        if assign_4 is None:
            assign_4 = ArbitratorAssignment(
                case_id=case_4.id,
                arbitrator_user_id=arb1.id,
                expertise_matched="NBFC",
                status=ArbitratorAssignmentStatus.ACCEPTED,
                vault_unlocked=True,
                invited_by_id=actor_id or cm1.id,
                responded_at=now_utc - timedelta(days=3),
            )
            session.add(assign_4)
            session.flush()
            session.add(
                NeutralityDeclaration(
                    assignment_id=assign_4.id,
                    case_id=case_4.id,
                    cloudinary_public_id=f"iidrc_odr/cases/{case_4.id}/stage_04/neutrality/sec12",
                    sha256_hash=hashlib.sha256(b"SEC_12_1_DEMO_DECLARATION").hexdigest(),
                    disclosure_notes="No conflict of interest under Fifth/Seventh Schedule.",
                    disclosed_to_claimant_at=now_utc - timedelta(days=2),
                    disclosed_to_respondent_at=now_utc - timedelta(days=2),
                    signed_at=now_utc - timedelta(days=2),
                )
            )

        case_5 = created_cases[4]
        assign_5 = session.execute(
            select(ArbitratorAssignment).where(ArbitratorAssignment.case_id == case_5.id)
        ).scalar_one_or_none()
        if assign_5 is None:
            session.add(
                ArbitratorAssignment(
                    case_id=case_5.id,
                    arbitrator_user_id=arb2.id,
                    expertise_matched="Commercial",
                    status=ArbitratorAssignmentStatus.ACCEPTED,
                    vault_unlocked=False,
                    invited_by_id=actor_id or cm2.id,
                    responded_at=now_utc - timedelta(days=1),
                )
            )

        # 5. Sample Notice, Hearing & Invoice
        case_2 = created_cases[1]
        notice_exists = session.execute(
            select(Notice).where(Notice.case_id == case_2.id, Notice.template_code == "SEC_21_NOTICE")
        ).scalar_one_or_none()
        if notice_exists is None:
            n = Notice(
                case_id=case_2.id,
                stage_no=2,
                template_code="SEC_21_NOTICE",
                subject_header=f"Notice of Arbitration u/s 21 — {case_2.case_no}",
                body_preview="Formal commencement notice issued under Section 21 of the Arbitration & Conciliation Act.",
                channels=["EMAIL", "SMS", "WHATSAPP"],
                sent_by_id=actor_id or cm1.id,
            )
            session.add(n)
            session.flush()
            session.add(
                NoticeDelivery(
                    notice_id=n.id,
                    channel=NoticeChannel.EMAIL,
                    recipient_address="borrower2.demo@iidrc.com",
                    provider_ref="demo_seed_email_001",
                    status=NoticeDeliveryStatus.DEMO_DELIVERED,
                    delivered_at=now_utc,
                )
            )

        case_8 = created_cases[7]
        hearing_exists = session.execute(
            select(Hearing).where(Hearing.case_id == case_8.id)
        ).scalar_one_or_none()
        if hearing_exists is None:
            session.add(
                Hearing(
                    case_id=case_8.id,
                    title="Preliminary Case Management Hearing (PO-1)",
                    scheduled_at=now_utc + timedelta(days=2),
                    duration_mins=60,
                    room_url=f"https://meet.jit.si/IIDRC-ODR-{str(case_8.id)[:8]}-DEMO01",
                    host_arbitrator_id=arb1.id,
                    status=HearingStatus.SCHEDULED,
                )
            )

        inv_no = f"INV-{year}-DEMO1"
        inv_exists = session.execute(
            select(Invoice).where(Invoice.invoice_no == inv_no)
        ).scalar_one_or_none()
        if inv_exists is None:
            base = Decimal("25000.00")
            gst = Decimal("4500.00")
            session.add(
                Invoice(
                    invoice_no=inv_no,
                    case_id=created_cases[0].id,
                    client_org_id=org.id,
                    invoice_type=InvoiceType.INSTITUTIONAL_FEE,
                    trigger_stage=1,
                    base_amount=base,
                    gst_rate=Decimal("18.00"),
                    gst_amount=gst,
                    total_amount=base + gst,
                    status=InvoiceStatus.PAID,
                    payment_link=f"https://pay.iidrc.demo/invoices/{inv_no}",
                    blocks_stage=False,
                    due_at=now_utc + timedelta(days=15),
                    paid_at=now_utc - timedelta(days=1),
                    created_by_id=actor_id,
                )
            )

        if actor_id:
            write_audit_log_sync(
                session,
                AuditEvent(
                    entity_type="demo_seed",
                    entity_id=DEMO_TAG,
                    action="DEMO_SEED_COMPLETED",
                    actor_id=actor_id,
                    actor_staff_code_snapshot=sa_user.staff_code if sa_user else "SYSTEM",
                    new_value={
                        "org": org.code,
                        "cases_seeded": len(created_cases),
                        "locked_stage_11_case": created_cases[-1].case_no,
                    },
                    reason="Phase 8 demo seed verification.",
                ),
            )

    print(
        f"[seed_demo] Seeded org={org.code}, 2 CMs, 2 Arbitrators, "
        f"{len(created_cases)} cases (locked Stage 11: {created_cases[-1].case_no})."
    )


if __name__ == "__main__":
    try:
        seed_demo()
    except Exception as exc:
        print(f"[seed_demo] ERROR: {exc}", file=sys.stderr)
        sys.exit(1)