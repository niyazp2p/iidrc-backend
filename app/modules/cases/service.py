import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationDomainError,
)
from app.core.id_generator import next_case_number, next_sequence_value
from app.core.rbac import (
    AuthenticatedPrincipal,
    RoleCode,
    RoleScope,
    UserStatus,
    ensure_can_access_case,
)
from app.core.time_utils import UTC, format_ist, now_ist, utcnow
from app.modules.admin_iam.models import Role, User, UserRole
from app.modules.auth.dependencies import RequestMeta
from app.modules.cases.models import (
    AssignmentRole,
    Case,
    CaseClosureType,
    CaseManagerAssignment,
    CaseParty,
    CaseStatus,
    CaseStatusHistory,
    PartyRole,
)
from app.modules.cases.schemas import (
    CaseAssignmentResponse,
    CaseDetailResponse,
    CaseDraftCreateRequest,
    CaseListItem,
    CaseListResponse,
    CasePartyInput,
    CasePartyResponse,
    CaseStatusHistoryResponse,
    CaseUpdateRequest,
)
from app.modules.platform_users.models import ClientOrg


@dataclass(slots=True)
class CaseEmailDispatch:
    kind: str  # "assigned_cm" | "status_update"
    kwargs: dict[str, Any]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _normalize_loan_id(value: str | None) -> str | None:
    if value is None:
        return None
    s = value.strip().upper()
    return s if s else None


def _validate_parties_for_submission(parties: list[CaseParty] | list[CasePartyInput]) -> None:
    roles = {
        p.party_role.value if isinstance(p.party_role, PartyRole) else str(p.party_role)
        for p in parties
    }
    if PartyRole.CLAIMANT.value not in roles:
        raise ValidationDomainError(
            "At least one CLAIMANT party is required.", code="MISSING_CLAIMANT"
        )
    if PartyRole.RESPONDENT.value not in roles:
        raise ValidationDomainError(
            "At least one RESPONDENT party is required.", code="MISSING_RESPONDENT"
        )


async def _check_case_access(
    db: AsyncSession,
    principal: AuthenticatedPrincipal,
    case: Case,
) -> None:
    if (
        principal.has_any_role(RoleCode.CLAIMANT)
        and principal.claimant_org_id is None
        and case.created_by_id == principal.user_id
    ):
        return

    is_assigned_cm = False
    if principal.has_any_role(RoleCode.CASE_MANAGER):
        is_assigned_cm = (
            await db.execute(
                select(CaseManagerAssignment.id)
                .where(
                    CaseManagerAssignment.case_id == case.id,
                    CaseManagerAssignment.case_manager_id == principal.user_id,
                    CaseManagerAssignment.is_active.is_(True),
                )
                .limit(1)
            )
        ).scalar_one_or_none() is not None

    is_assigned_arbitrator = False
    arbitrator_vault_unlocked = False
    if principal.has_any_role(RoleCode.ARBITRATOR):
        from app.modules.arbitrators.models import (
            ArbitratorAssignment,
            ArbitratorAssignmentStatus,
        )

        arb_row = (
            await db.execute(
                select(ArbitratorAssignment.vault_unlocked)
                .where(
                    ArbitratorAssignment.case_id == case.id,
                    ArbitratorAssignment.arbitrator_user_id == principal.user_id,
                    ArbitratorAssignment.status.in_(
                        [
                            ArbitratorAssignmentStatus.INVITED,
                            ArbitratorAssignmentStatus.ACCEPTED,
                        ]
                    ),
                )
                .limit(1)
            )
        ).one_or_none()
        if arb_row is not None:
            is_assigned_arbitrator = True
            arbitrator_vault_unlocked = bool(arb_row[0])

    ensure_can_access_case(
        principal,
        is_assigned_manager=is_assigned_cm,
        is_assigned_arbitrator=is_assigned_arbitrator,
        arbitrator_vault_unlocked=arbitrator_vault_unlocked,
        claimant_org_id=case.claimant_org_id,
        case_loan_id=case.loan_id,
    )


async def _get_case_or_404(
    db: AsyncSession, case_id: uuid.UUID, *, for_update: bool = False
) -> Case:
    stmt = select(Case).where(Case.id == case_id, Case.is_deleted.is_(False))
    if for_update:
        stmt = stmt.with_for_update()
    case = (await db.execute(stmt)).scalar_one_or_none()
    if case is None:
        raise NotFoundError("Case not found.", code="CASE_NOT_FOUND")
    return case


def _add_status_history(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    from_status: str | None,
    to_status: str,
    principal: AuthenticatedPrincipal,
    reason: str | None = None,
) -> None:
    db.add(
        CaseStatusHistory(
            case_id=case_id,
            from_status=from_status,
            to_status=to_status,
            changed_by_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            reason=reason,
        )
    )


async def _ensure_respondent_user_for_case(
    db: AsyncSession,
    case: Case,
    parties: list[CaseParty],
) -> str | None:
    """
    Links or creates a RESPONDENT user bound to case.loan_id.
    If the borrower's email is already used by another account, leaves users.email NULL
    (keeping case_parties.email intact) and returns a warning instead of raising 500.
    """
    if not case.loan_id:
        return None
    loan_id_upper = case.loan_id.strip().upper()
    resp_parties = [p for p in parties if p.party_role == PartyRole.RESPONDENT.value]
    primary_resp = next(
        (p for p in resp_parties if p.is_primary),
        resp_parties[0] if resp_parties else None,
    )

    existing = (
        await db.execute(
            select(User).where(func.upper(User.loan_id) == loan_id_upper).limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if primary_resp is not None and primary_resp.user_id is None:
            primary_resp.user_id = existing.id
        return None

    resp_role = (
        await db.execute(select(Role).where(Role.code == RoleCode.RESPONDENT.value))
    ).scalar_one_or_none()
    if resp_role is None:
        return "System role RESPONDENT is not seeded; borrower account was not auto-created."

    party_email = (
        primary_resp.email.strip().lower()
        if primary_resp and primary_resp.email
        else None
    )
    warning: str | None = None
    user_email = party_email
    if party_email:
        email_taken = (
            await db.execute(
                select(User.id).where(func.lower(User.email) == party_email).limit(1)
            )
        ).scalar_one_or_none()
        if email_taken is not None:
            user_email = None
            warning = (
                f"Email '{party_email}' is already linked to another user; "
                f"borrower account for Loan ID '{loan_id_upper}' was created without email."
            )

    user = User(
        email=user_email,
        phone=primary_resp.phone if primary_resp else None,
        full_name=(primary_resp.full_name if primary_resp else f"Borrower {loan_id_upper}"),
        password_hash=None,
        loan_id=loan_id_upper,
        scope=RoleScope.CASE_PARTY.value,
        status=UserStatus.ACTIVE.value,
        token_version=1,
        must_change_password=False,
    )
    db.add(user)
    await db.flush()
    db.add(UserRole(user_id=user.id, role_id=resp_role.id, assigned_by_id=None))

    if primary_resp is not None:
        primary_resp.user_id = user.id
    return warning


async def _register_case_in_tx(
    db: AsyncSession,
    *,
    case: Case,
    parties: list[CaseParty],
    now: datetime,
) -> str | None:
    """Assigns IIDRC-YYYY-XXXX, client_serial_no, stage=1, and links RESPONDENT user."""
    year = now.year
    if not case.case_no:
        case.case_no = await next_case_number(db, year=year)

    if case.claimant_org_id and not case.client_serial_no:
        org = await db.get(ClientOrg, case.claimant_org_id)
        if org is not None:
            prefix = (org.serial_prefix or org.code).upper()
            seq = await next_sequence_value(db, f"CLIENT_SERIAL:{org.code.upper()}:{year}")
            case.client_serial_no = f"{prefix}-{year}-{seq:04d}"

    case.status = CaseStatus.REGISTERED.value
    case.current_stage = 1
    case.registered_at = now
    return await _ensure_respondent_user_for_case(db, case, parties)


async def _load_assignments(
    db: AsyncSession, case_id: uuid.UUID, *, active_only: bool
) -> list[CaseAssignmentResponse]:
    filters = [CaseManagerAssignment.case_id == case_id]
    if active_only:
        filters.append(CaseManagerAssignment.is_active.is_(True))
    rows = (
        await db.execute(
            select(CaseManagerAssignment, User.full_name)
            .outerjoin(User, User.id == CaseManagerAssignment.case_manager_id)
            .where(*filters)
            .order_by(
                CaseManagerAssignment.assigned_at.desc(),
                CaseManagerAssignment.id.desc(),
            )
        )
    ).all()
    return [
        CaseAssignmentResponse(
            id=a.id,
            case_id=a.case_id,
            case_manager_id=a.case_manager_id,
            manager_full_name=full_name,
            manager_staff_code=a.manager_staff_code_snapshot,
            assignment_role=AssignmentRole(a.assignment_role),
            is_active=a.is_active,
            assigned_by_id=a.assigned_by_id,
            assigned_at=a.assigned_at,
            reason=a.reason,
            unassigned_at=a.unassigned_at,
            unassign_reason=a.unassign_reason,
        )
        for a, full_name in rows
    ]


async def _build_case_detail(
    db: AsyncSession,
    case: Case,
    *,
    respondent_warning: str | None = None,
) -> CaseDetailResponse:
    parties = (
        (
            await db.execute(
                select(CaseParty)
                .where(CaseParty.case_id == case.id)
                .order_by(CaseParty.is_primary.desc(), CaseParty.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    assignments = await _load_assignments(db, case.id, active_only=True)
    history = (
        (
            await db.execute(
                select(CaseStatusHistory)
                .where(CaseStatusHistory.case_id == case.id)
                .order_by(CaseStatusHistory.created_at.desc(), CaseStatusHistory.id.desc())
            )
        )
        .scalars()
        .all()
    )

    return CaseDetailResponse(
        id=case.id,
        case_no=case.case_no,
        client_serial_no=case.client_serial_no,
        loan_id=case.loan_id,
        claimant_org_id=case.claimant_org_id,
        created_by_id=case.created_by_id,
        import_batch_id=case.import_batch_id,
        bulk_folder_id=case.bulk_folder_id,
        source_lead_id=case.source_lead_id,
        title=case.title,
        dispute_category=case.dispute_category,
        claim_amount=case.claim_amount,
        interest_rate=case.interest_rate,
        currency=case.currency,
        agreement_date=case.agreement_date,
        default_date=case.default_date,
        seat_of_arbitration=case.seat_of_arbitration,
        language=case.language,
        description=case.description,
        status=CaseStatus(case.status),
        current_stage=case.current_stage,
        is_archived=case.is_archived,
        is_sla_paused=case.is_sla_paused,
        paused_at=case.paused_at,
        pause_reason=case.pause_reason,
        closure_type=CaseClosureType(case.closure_type) if case.closure_type else None,
        closure_reason=case.closure_reason,
        closed_at=case.closed_at,
        submitted_at=case.submitted_at,
        registered_at=case.registered_at,
        reviewed_by_id=case.reviewed_by_id,
        reviewed_at=case.reviewed_at,
        review_notes=case.review_notes,
        parties=[CasePartyResponse.model_validate(p) for p in parties],
        active_assignments=assignments,
        status_history=[CaseStatusHistoryResponse.model_validate(h) for h in history],
        respondent_account_warning=respondent_warning,
        created_at=case.created_at,
        updated_at=case.updated_at,
    )


async def _status_update_dispatch(
    db: AsyncSession, case: Case, notes: str | None
) -> CaseEmailDispatch | None:
    emails_set: list[str] = []
    creator = await db.get(User, case.created_by_id)
    recipient_name = creator.full_name if creator else "Claimant"
    if creator and creator.email:
        emails_set.append(creator.email)

    party_rows = await db.execute(
        select(CaseParty.email).where(
            CaseParty.case_id == case.id,
            CaseParty.party_role == PartyRole.CLAIMANT.value,
            CaseParty.email.is_not(None),
        )
    )
    for (em,) in party_rows.all():
        if em:
            emails_set.append(em)

    if not emails_set:
        return None
    return CaseEmailDispatch(
        kind="status_update",
        kwargs={
            "to_emails": emails_set,
            "recipient_name": recipient_name,
            "case_ref": case.case_no or str(case.id)[:8].upper(),
            "case_title": case.title,
            "new_status": case.status,
            "notes": notes,
            "updated_at_ist": format_ist(now_ist()),
            "case_id": str(case.id),
        },
    )


def _insert_parties(
    db: AsyncSession, case_id: uuid.UUID, items: list[CasePartyInput]
) -> list[CaseParty]:
    created: list[CaseParty] = []
    for p in items:
        obj = CaseParty(
            case_id=case_id,
            party_role=p.party_role.value,
            full_name=p.full_name,
            email=str(p.email).strip().lower() if p.email else None,
            phone=p.phone,
            address=p.address.strip() if p.address else None,
            is_primary=p.is_primary,
        )
        db.add(obj)
        created.append(obj)
    return created


async def _create_case_in_tx(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: CaseDraftCreateRequest,
    register_immediately: bool,
    meta: RequestMeta,
    source_lead_id: uuid.UUID | None = None,
) -> tuple[Case, str | None]:
    org_id = payload.claimant_org_id
    if principal.has_any_role(RoleCode.CLAIMANT) and not principal.has_permission("cases:review"):
        org_id = principal.claimant_org_id

    if org_id is not None:
        org = await db.get(ClientOrg, org_id)
        if org is None:
            raise NotFoundError("Claimant organization not found.", code="ORG_NOT_FOUND")
        if not org.is_active:
            raise ValidationDomainError("Claimant organization is inactive.", code="ORG_INACTIVE")

    if register_immediately:
        if payload.claim_amount is None:
            raise ValidationDomainError("claim_amount is required for registration.")
        _validate_parties_for_submission(payload.parties)

    loan_id = _normalize_loan_id(payload.loan_id)
    now = utcnow()
    case = Case(
        loan_id=loan_id,
        claimant_org_id=org_id,
        created_by_id=principal.user_id,
        source_lead_id=source_lead_id,
        title=payload.title.strip(),
        dispute_category=payload.dispute_category.strip(),
        claim_amount=payload.claim_amount,
        interest_rate=payload.interest_rate,
        currency=payload.currency,
        agreement_date=payload.agreement_date,
        default_date=payload.default_date,
        seat_of_arbitration=payload.seat_of_arbitration.strip(),
        language=payload.language.strip(),
        description=payload.description.strip() if payload.description else None,
        status=CaseStatus.DRAFT.value,
        current_stage=0,
    )
    db.add(case)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "An active case with this Loan ID already exists.",
            code="LOAN_ID_EXISTS",
        ) from exc

    parties = _insert_parties(db, case.id, payload.parties)
    await db.flush()

    warning: str | None = None
    if register_immediately:
        warning = await _register_case_in_tx(db, case=case, parties=parties, now=now)
        _add_status_history(
            db,
            case_id=case.id,
            from_status=None,
            to_status=CaseStatus.REGISTERED.value,
            principal=principal,
            reason="Direct case registration",
        )
        action = "CASE_REGISTERED_DIRECT"
    else:
        _add_status_history(
            db,
            case_id=case.id,
            from_status=None,
            to_status=CaseStatus.DRAFT.value,
            principal=principal,
            reason="Draft created",
        )
        action = "CASE_DRAFT_CREATED"

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action=action,
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "case_no": case.case_no,
                "loan_id": case.loan_id,
                "status": case.status,
                "source_lead_id": str(source_lead_id) if source_lead_id else None,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    return case, warning


# ---------------------------------------------------------------------------
# 1. Core Case CRUD & Intake
# ---------------------------------------------------------------------------


async def create_case_draft(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: CaseDraftCreateRequest,
    meta: RequestMeta,
) -> CaseDetailResponse:
    case, _ = await _create_case_in_tx(
        db, principal=principal, payload=payload, register_immediately=False, meta=meta
    )
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case)


async def register_case_direct(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: CaseDraftCreateRequest,
    meta: RequestMeta,
) -> tuple[CaseDetailResponse, CaseEmailDispatch | None]:
    case, warning = await _create_case_in_tx(
        db, principal=principal, payload=payload, register_immediately=True, meta=meta
    )
    dispatch = await _status_update_dispatch(db, case, "Case registered directly.")
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case, respondent_warning=warning), dispatch


async def create_case_from_lead(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    payload: CaseDraftCreateRequest,
    register_immediately: bool,
    source_lead_id: uuid.UUID,
    meta: RequestMeta,
) -> tuple[Case, str | None]:
    """Called inside leads.service.convert_lead_to_case (caller commits)."""
    return await _create_case_in_tx(
        db,
        principal=principal,
        payload=payload,
        register_immediately=register_immediately,
        meta=meta,
        source_lead_id=source_lead_id,
    )


async def list_cases(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    search: str | None = None,
    status: CaseStatus | None = None,
    dispute_category: str | None = None,
    claimant_org_id: uuid.UUID | None = None,
    bulk_folder_id: uuid.UUID | None = None,
    import_batch_id: uuid.UUID | None = None,
    assigned_manager_id: uuid.UUID | None = None,
    stage: int | None = None,
    is_paused: bool | None = None,
    is_archived: bool | None = None,
    unassigned_only: bool = False,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    limit: int = 25,
    offset: int = 0,
    fifo_review_queue: bool = False,
) -> CaseListResponse:
    filters = [Case.is_deleted.is_(False)]

    if fifo_review_queue:
        filters.append(
            Case.status.in_([CaseStatus.SUBMITTED.value, CaseStatus.UNDER_REVIEW.value])
        )
    elif not (principal.is_super_admin or principal.has_permission("cases:read:all")):
        if principal.has_any_role(RoleCode.CASE_MANAGER):
            cm_subq = select(CaseManagerAssignment.case_id).where(
                CaseManagerAssignment.case_manager_id == principal.user_id,
                CaseManagerAssignment.is_active.is_(True),
            )
            filters.append(Case.id.in_(cm_subq))
        elif principal.has_any_role(RoleCode.CLAIMANT):
            if principal.claimant_org_id is not None:
                filters.append(Case.claimant_org_id == principal.claimant_org_id)
            else:
                filters.append(Case.created_by_id == principal.user_id)
        elif principal.has_any_role(RoleCode.RESPONDENT):
            if principal.loan_id:
                filters.append(func.upper(Case.loan_id) == principal.loan_id.strip().upper())
            else:
                return CaseListResponse(items=[], total=0, limit=limit, offset=offset)
        elif principal.has_any_role(RoleCode.ARBITRATOR):
            from app.modules.arbitrators.models import (
                ArbitratorAssignment,
                ArbitratorAssignmentStatus,
            )

            arb_subq = select(ArbitratorAssignment.case_id).where(
                ArbitratorAssignment.arbitrator_user_id == principal.user_id,
                ArbitratorAssignment.status.in_(
                    [
                        ArbitratorAssignmentStatus.INVITED,
                        ArbitratorAssignmentStatus.ACCEPTED,
                    ]
                ),
            )
            filters.append(Case.id.in_(arb_subq))
        else:
            return CaseListResponse(items=[], total=0, limit=limit, offset=offset)

    if search and search.strip():
        pat = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                Case.case_no.ilike(pat, escape="\\"),
                Case.client_serial_no.ilike(pat, escape="\\"),
                Case.loan_id.ilike(pat, escape="\\"),
                Case.title.ilike(pat, escape="\\"),
            )
        )
    if status is not None:
        filters.append(Case.status == status.value)
    if dispute_category and dispute_category.strip():
        filters.append(func.lower(Case.dispute_category) == dispute_category.strip().lower())
    if claimant_org_id is not None:
        filters.append(Case.claimant_org_id == claimant_org_id)
    if bulk_folder_id is not None:
        filters.append(Case.bulk_folder_id == bulk_folder_id)
    if import_batch_id is not None:
        filters.append(Case.import_batch_id == import_batch_id)
    if assigned_manager_id is not None:
        subq = select(CaseManagerAssignment.case_id).where(
            CaseManagerAssignment.case_manager_id == assigned_manager_id,
            CaseManagerAssignment.is_active.is_(True),
        )
        filters.append(Case.id.in_(subq))
    if stage is not None:
        filters.append(Case.current_stage == stage)
    if is_paused is not None:
        filters.append(Case.is_sla_paused.is_(is_paused))
    if is_archived is not None:
        filters.append(Case.is_archived.is_(is_archived))
    if unassigned_only:
        assigned_subq = select(CaseManagerAssignment.case_id).where(
            CaseManagerAssignment.is_active.is_(True)
        )
        filters.append(Case.id.not_in(assigned_subq))

    start_utc = _ensure_utc(from_date)
    end_utc = _ensure_utc(to_date)
    if start_utc is not None:
        filters.append(Case.created_at >= start_utc)
    if end_utc is not None:
        filters.append(Case.created_at <= end_utc)

    total = int((await db.execute(select(func.count(Case.id)).where(*filters))).scalar_one())
    order_cols = (
        [Case.submitted_at.asc().nulls_last(), Case.created_at.asc()]
        if fifo_review_queue
        else [Case.created_at.desc(), Case.id.desc()]
    )
    cases = (
        (
            await db.execute(
                select(Case).where(*filters).order_by(*order_cols).limit(limit).offset(offset)
            )
        )
        .scalars()
        .all()
    )

    cids = [c.id for c in cases]
    primary_map: dict[uuid.UUID, tuple[uuid.UUID, str | None]] = {}
    if cids:
        p_rows = await db.execute(
            select(
                CaseManagerAssignment.case_id,
                CaseManagerAssignment.case_manager_id,
                CaseManagerAssignment.manager_staff_code_snapshot,
            ).where(
                CaseManagerAssignment.case_id.in_(cids),
                CaseManagerAssignment.assignment_role == AssignmentRole.PRIMARY.value,
                CaseManagerAssignment.is_active.is_(True),
            )
        )
        primary_map = {cid: (mid, sc) for cid, mid, sc in p_rows.all()}

    items = [
        CaseListItem(
            id=c.id,
            case_no=c.case_no,
            client_serial_no=c.client_serial_no,
            loan_id=c.loan_id,
            claimant_org_id=c.claimant_org_id,
            bulk_folder_id=c.bulk_folder_id,
            import_batch_id=c.import_batch_id,
            title=c.title,
            dispute_category=c.dispute_category,
            claim_amount=c.claim_amount,
            currency=c.currency,
            status=CaseStatus(c.status),
            current_stage=c.current_stage,
            is_archived=c.is_archived,
            is_sla_paused=c.is_sla_paused,
            primary_manager_id=primary_map[c.id][0] if c.id in primary_map else None,
            primary_manager_staff_code=primary_map[c.id][1] if c.id in primary_map else None,
            submitted_at=c.submitted_at,
            registered_at=c.registered_at,
            created_at=c.created_at,
        )
        for c in cases
    ]
    return CaseListResponse(items=items, total=total, limit=limit, offset=offset)


async def get_case_detail(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
) -> CaseDetailResponse:
    case = await _get_case_or_404(db, case_id)
    await _check_case_access(db, principal, case)
    return await _build_case_detail(db, case)


async def update_case(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    payload: CaseUpdateRequest,
    meta: RequestMeta,
) -> CaseDetailResponse:
    case = await _get_case_or_404(db, case_id, for_update=True)
    await _check_case_access(db, principal, case)

    if case.is_archived:
        raise ConflictError("Archived cases are read-only.", code="CASE_ARCHIVED")

    is_draft_like = case.status in {CaseStatus.DRAFT.value, CaseStatus.RETURNED.value}
    is_admin_reviewer = principal.has_permission("cases:review")

    if not is_draft_like and not is_admin_reviewer:
        raise ConflictError(
            f"Cases in {case.status} status cannot be edited.", code="CASE_NOT_EDITABLE"
        )
    if case.status in {CaseStatus.REJECTED.value}:
        raise ConflictError("Rejected cases cannot be edited.", code="CASE_NOT_EDITABLE")

    data = payload.model_dump(exclude_unset=True)
    parties_input = data.pop("parties", None)

    if not is_draft_like:
        immutable = {"loan_id", "claimant_org_id"}
        attempted = immutable & set(data.keys())
        if attempted or parties_input is not None:
            raise ConflictError(
                "Only draft or returned cases allow changing loan_id, claimant_org_id, or parties.",
                code="CASE_IMMUTABLE_FIELDS",
            )

    old_snap: dict[str, Any] = {}
    new_snap: dict[str, Any] = {}
    for fname, val in data.items():
        if fname == "loan_id":
            val = _normalize_loan_id(val)
        elif fname in {"title", "dispute_category", "seat_of_arbitration", "language", "description"} and val is not None:
            val = val.strip()
        old_val = getattr(case, fname)
        if old_val != val:
            old_snap[fname] = old_val
            new_snap[fname] = val
            setattr(case, fname, val)

    if parties_input is not None:
        await db.execute(delete(CaseParty).where(CaseParty.case_id == case.id))
        parsed_parties = [CasePartyInput.model_validate(p) for p in parties_input]
        _insert_parties(db, case.id, parsed_parties)
        new_snap["parties_count"] = len(parsed_parties)

    if new_snap:
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="CASE",
                entity_id=str(case.id),
                action="CASE_UPDATED",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                actor_role_snapshot=principal.primary_role,
                old_value=old_snap,
                new_value=new_snap,
                ip_address=meta.ip_address,
                user_agent=meta.user_agent,
            ),
        )
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError(
                "An active case with this Loan ID already exists.", code="LOAN_ID_EXISTS"
            ) from exc
        await db.refresh(case)

    return await _build_case_detail(db, case)


async def submit_case(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    meta: RequestMeta,
) -> CaseDetailResponse:
    case = await _get_case_or_404(db, case_id, for_update=True)
    await _check_case_access(db, principal, case)

    if case.status not in {CaseStatus.DRAFT.value, CaseStatus.RETURNED.value}:
        raise ConflictError(
            f"Only DRAFT or RETURNED cases can be submitted (current: {case.status}).",
            code="INVALID_STATUS_TRANSITION",
        )
    if case.claim_amount is None:
        raise ValidationDomainError("claim_amount is required before submitting.")

    parties = (
        (await db.execute(select(CaseParty).where(CaseParty.case_id == case.id))).scalars().all()
    )
    _validate_parties_for_submission(parties)

    prev = case.status
    now = utcnow()
    case.status = CaseStatus.SUBMITTED.value
    case.submitted_at = now

    _add_status_history(
        db,
        case_id=case.id,
        from_status=prev,
        to_status=CaseStatus.SUBMITTED.value,
        principal=principal,
        reason="Submitted for review",
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_SUBMITTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            old_value={"status": prev},
            new_value={"status": case.status},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case)


# ---------------------------------------------------------------------------
# 2. Case Review
# ---------------------------------------------------------------------------


async def start_case_review(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    meta: RequestMeta,
) -> CaseDetailResponse:
    case = await _get_case_or_404(db, case_id, for_update=True)
    if case.status != CaseStatus.SUBMITTED.value:
        raise ConflictError(
            f"Only SUBMITTED cases can enter review (current: {case.status}).",
            code="INVALID_STATUS_TRANSITION",
        )

    case.status = CaseStatus.UNDER_REVIEW.value
    case.reviewed_by_id = principal.user_id
    case.reviewed_at = utcnow()

    _add_status_history(
        db,
        case_id=case.id,
        from_status=CaseStatus.SUBMITTED.value,
        to_status=CaseStatus.UNDER_REVIEW.value,
        principal=principal,
        reason="Review started",
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_REVIEW_STARTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            old_value={"status": CaseStatus.SUBMITTED.value},
            new_value={"status": CaseStatus.UNDER_REVIEW.value},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case)


async def approve_case_review(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    review_notes: str | None,
    meta: RequestMeta,
) -> tuple[CaseDetailResponse, CaseEmailDispatch | None]:
    case = await _get_case_or_404(db, case_id, for_update=True)
    if case.status != CaseStatus.UNDER_REVIEW.value:
        raise ConflictError(
            f"Only UNDER_REVIEW cases can be approved (current: {case.status}).",
            code="INVALID_STATUS_TRANSITION",
        )

    parties = (
        (await db.execute(select(CaseParty).where(CaseParty.case_id == case.id))).scalars().all()
    )
    _validate_parties_for_submission(parties)

    now = utcnow()
    clean_notes = review_notes.strip() if review_notes else None
    warning = await _register_case_in_tx(db, case=case, parties=parties, now=now)
    case.reviewed_by_id = principal.user_id
    case.reviewed_at = now
    case.review_notes = clean_notes

    _add_status_history(
        db,
        case_id=case.id,
        from_status=CaseStatus.UNDER_REVIEW.value,
        to_status=CaseStatus.REGISTERED.value,
        principal=principal,
        reason=clean_notes or "Approved and registered",
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_APPROVED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_notes,
            new_value={
                "case_no": case.case_no,
                "client_serial_no": case.client_serial_no,
                "status": case.status,
                "current_stage": case.current_stage,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    dispatch = await _status_update_dispatch(db, case, clean_notes)
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case, respondent_warning=warning), dispatch


async def return_case_review(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    review_notes: str,
    meta: RequestMeta,
) -> tuple[CaseDetailResponse, CaseEmailDispatch | None]:
    case = await _get_case_or_404(db, case_id, for_update=True)
    if case.status != CaseStatus.UNDER_REVIEW.value:
        raise ConflictError(
            f"Only UNDER_REVIEW cases can be returned (current: {case.status}).",
            code="INVALID_STATUS_TRANSITION",
        )

    clean_notes = review_notes.strip()
    case.status = CaseStatus.RETURNED.value
    case.reviewed_by_id = principal.user_id
    case.reviewed_at = utcnow()
    case.review_notes = clean_notes

    _add_status_history(
        db,
        case_id=case.id,
        from_status=CaseStatus.UNDER_REVIEW.value,
        to_status=CaseStatus.RETURNED.value,
        principal=principal,
        reason=clean_notes,
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_RETURNED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_notes,
            new_value={"status": case.status},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    dispatch = await _status_update_dispatch(db, case, clean_notes)
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case), dispatch


async def reject_case_review(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> tuple[CaseDetailResponse, CaseEmailDispatch | None]:
    case = await _get_case_or_404(db, case_id, for_update=True)
    if case.status != CaseStatus.UNDER_REVIEW.value:
        raise ConflictError(
            f"Only UNDER_REVIEW cases can be rejected (current: {case.status}).",
            code="INVALID_STATUS_TRANSITION",
        )

    clean_reason = reason.strip()
    case.status = CaseStatus.REJECTED.value
    case.reviewed_by_id = principal.user_id
    case.reviewed_at = utcnow()
    case.review_notes = clean_reason

    _add_status_history(
        db,
        case_id=case.id,
        from_status=CaseStatus.UNDER_REVIEW.value,
        to_status=CaseStatus.REJECTED.value,
        principal=principal,
        reason=clean_reason,
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_REJECTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            new_value={"status": case.status},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    dispatch = await _status_update_dispatch(db, case, clean_reason)
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case), dispatch


# ---------------------------------------------------------------------------
# 3. Case Allocation
# ---------------------------------------------------------------------------


async def _validate_active_case_manager(db: AsyncSession, user_id: uuid.UUID) -> User:
    cm = (
        await db.execute(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(
                User.id == user_id,
                User.status == UserStatus.ACTIVE.value,
                Role.code == RoleCode.CASE_MANAGER.value,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if cm is None:
        raise ValidationDomainError(
            "Target user must be an active Case Manager.",
            code="INVALID_CASE_MANAGER",
        )
    return cm


async def assign_case_manager(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    case_manager_id: uuid.UUID,
    assignment_role: AssignmentRole,
    reason: str,
    meta: RequestMeta,
) -> tuple[CaseAssignmentResponse, CaseEmailDispatch | None]:
    case = await _get_case_or_404(db, case_id, for_update=True)
    if case.is_archived:
        raise ConflictError("Cannot assign managers to an archived case.", code="CASE_ARCHIVED")
    if case.status not in {CaseStatus.REGISTERED.value, CaseStatus.PAUSED.value}:
        raise ConflictError(
            "Case Managers can only be assigned to REGISTERED or PAUSED cases.",
            code="INVALID_STATUS_TRANSITION",
        )

    cm = await _validate_active_case_manager(db, case_manager_id)
    now = utcnow()
    clean_reason = reason.strip()

    assignment = CaseManagerAssignment(
        case_id=case.id,
        case_manager_id=cm.id,
        assignment_role=assignment_role.value,
        is_active=True,
        manager_staff_code_snapshot=cm.staff_code,
        assigned_by_id=principal.user_id,
        assigned_at=now,
        reason=clean_reason,
    )
    db.add(assignment)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "This manager is already assigned or the case already has an active PRIMARY manager.",
            code="ASSIGNMENT_CONFLICT",
        ) from exc

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_MANAGER_ASSIGNED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            new_value={
                "case_no": case.case_no,
                "case_manager_id": str(cm.id),
                "manager_staff_code": cm.staff_code,
                "assignment_role": assignment_role.value,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    dispatch: CaseEmailDispatch | None = None
    if cm.email:
        dispatch = CaseEmailDispatch(
            kind="assigned_cm",
            kwargs={
                "to_email": cm.email,
                "manager_name": cm.full_name,
                "case_no": case.case_no or str(case.id)[:8].upper(),
                "case_title": case.title,
                "assignment_role": assignment_role.value,
                "reason": clean_reason,
                "case_id": str(case.id),
            },
        )

    return (
        CaseAssignmentResponse(
            id=assignment.id,
            case_id=case.id,
            case_manager_id=cm.id,
            manager_full_name=cm.full_name,
            manager_staff_code=cm.staff_code,
            assignment_role=assignment_role,
            is_active=True,
            assigned_by_id=principal.user_id,
            assigned_at=now,
            reason=clean_reason,
        ),
        dispatch,
    )


async def reassign_primary_manager(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    new_case_manager_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> tuple[CaseAssignmentResponse, CaseEmailDispatch | None]:
    case = await _get_case_or_404(db, case_id, for_update=True)
    if case.is_archived:
        raise ConflictError("Cannot reassign managers on an archived case.", code="CASE_ARCHIVED")
    if case.status not in {CaseStatus.REGISTERED.value, CaseStatus.PAUSED.value}:
        raise ConflictError(
            "Case Managers can only be reassigned on REGISTERED or PAUSED cases.",
            code="INVALID_STATUS_TRANSITION",
        )

    new_cm = await _validate_active_case_manager(db, new_case_manager_id)
    now = utcnow()
    clean_reason = reason.strip()

    old_primary = (
        await db.execute(
            select(CaseManagerAssignment)
            .where(
                CaseManagerAssignment.case_id == case.id,
                CaseManagerAssignment.assignment_role == AssignmentRole.PRIMARY.value,
                CaseManagerAssignment.is_active.is_(True),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    if old_primary is not None and old_primary.case_manager_id == new_cm.id:
        raise ConflictError(
            "Target Case Manager is already the active PRIMARY manager.",
            code="ASSIGNMENT_UNCHANGED",
        )

    old_staff_code = None
    if old_primary is not None:
        old_staff_code = old_primary.manager_staff_code_snapshot
        old_primary.is_active = False
        old_primary.unassigned_at = now
        old_primary.unassigned_by_id = principal.user_id
        old_primary.unassign_reason = f"Reassigned: {clean_reason}"

    existing_co = (
        await db.execute(
            select(CaseManagerAssignment)
            .where(
                CaseManagerAssignment.case_id == case.id,
                CaseManagerAssignment.case_manager_id == new_cm.id,
                CaseManagerAssignment.is_active.is_(True),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if existing_co is not None:
        existing_co.is_active = False
        existing_co.unassigned_at = now
        existing_co.unassigned_by_id = principal.user_id
        existing_co.unassign_reason = f"Promoted to PRIMARY: {clean_reason}"

    await db.flush()

    new_assignment = CaseManagerAssignment(
        case_id=case.id,
        case_manager_id=new_cm.id,
        assignment_role=AssignmentRole.PRIMARY.value,
        is_active=True,
        manager_staff_code_snapshot=new_cm.staff_code,
        assigned_by_id=principal.user_id,
        assigned_at=now,
        reason=clean_reason,
    )
    db.add(new_assignment)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_PRIMARY_MANAGER_REASSIGNED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value={"primary_staff_code": old_staff_code},
            new_value={"primary_staff_code": new_cm.staff_code, "case_no": case.case_no},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    dispatch: CaseEmailDispatch | None = None
    if new_cm.email:
        dispatch = CaseEmailDispatch(
            kind="assigned_cm",
            kwargs={
                "to_email": new_cm.email,
                "manager_name": new_cm.full_name,
                "case_no": case.case_no or str(case.id)[:8].upper(),
                "case_title": case.title,
                "assignment_role": AssignmentRole.PRIMARY.value,
                "reason": clean_reason,
                "case_id": str(case.id),
            },
        )

    return (
        CaseAssignmentResponse(
            id=new_assignment.id,
            case_id=case.id,
            case_manager_id=new_cm.id,
            manager_full_name=new_cm.full_name,
            manager_staff_code=new_cm.staff_code,
            assignment_role=AssignmentRole.PRIMARY,
            is_active=True,
            assigned_by_id=principal.user_id,
            assigned_at=now,
            reason=clean_reason,
        ),
        dispatch,
    )


async def unassign_case_manager(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    assignment_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> None:
    case = await _get_case_or_404(db, case_id, for_update=True)
    assignment = (
        await db.execute(
            select(CaseManagerAssignment)
            .where(
                CaseManagerAssignment.id == assignment_id,
                CaseManagerAssignment.case_id == case.id,
                CaseManagerAssignment.is_active.is_(True),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if assignment is None:
        raise NotFoundError("Active assignment not found.", code="ASSIGNMENT_NOT_FOUND")

    clean_reason = reason.strip()
    assignment.is_active = False
    assignment.unassigned_at = utcnow()
    assignment.unassigned_by_id = principal.user_id
    assignment.unassign_reason = clean_reason

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_MANAGER_UNASSIGNED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value={
                "assignment_id": str(assignment.id),
                "manager_staff_code": assignment.manager_staff_code_snapshot,
                "assignment_role": assignment.assignment_role,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()


async def get_assignment_history(
    db: AsyncSession, *, case_id: uuid.UUID
) -> list[CaseAssignmentResponse]:
    await _get_case_or_404(db, case_id)
    return await _load_assignments(db, case_id, active_only=False)


# ---------------------------------------------------------------------------
# 4. Case Lifecycle (Pause / Resume / Withdraw / Settle / Soft-Delete)
# ---------------------------------------------------------------------------


async def pause_case(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> CaseDetailResponse:
    case = await _get_case_or_404(db, case_id, for_update=True)
    await _check_case_access(db, principal, case)
    if case.status != CaseStatus.REGISTERED.value:
        raise ConflictError("Only REGISTERED cases can be paused.", code="INVALID_STATUS_TRANSITION")

    clean_reason = reason.strip()
    case.status = CaseStatus.PAUSED.value
    case.is_sla_paused = True
    case.paused_at = utcnow()
    case.pause_reason = clean_reason

    _add_status_history(
        db,
        case_id=case.id,
        from_status=CaseStatus.REGISTERED.value,
        to_status=CaseStatus.PAUSED.value,
        principal=principal,
        reason=clean_reason,
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_PAUSED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            new_value={"status": case.status, "is_sla_paused": True},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case)


async def resume_case(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> CaseDetailResponse:
    case = await _get_case_or_404(db, case_id, for_update=True)
    await _check_case_access(db, principal, case)
    if case.status != CaseStatus.PAUSED.value:
        raise ConflictError("Only PAUSED cases can be resumed.", code="INVALID_STATUS_TRANSITION")

    clean_reason = reason.strip()
    case.status = CaseStatus.REGISTERED.value
    case.is_sla_paused = False
    case.paused_at = None
    case.pause_reason = None

    _add_status_history(
        db,
        case_id=case.id,
        from_status=CaseStatus.PAUSED.value,
        to_status=CaseStatus.REGISTERED.value,
        principal=principal,
        reason=clean_reason,
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_RESUMED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            new_value={"status": case.status, "is_sla_paused": False},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case)


async def _archive_case_with_closure(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    target_status: CaseStatus,
    closure_type: CaseClosureType,
    audit_action: str,
    reason: str,
    meta: RequestMeta,
) -> tuple[CaseDetailResponse, CaseEmailDispatch | None]:
    case = await _get_case_or_404(db, case_id, for_update=True)
    if case.status not in {CaseStatus.REGISTERED.value, CaseStatus.PAUSED.value}:
        raise ConflictError(
            f"Only REGISTERED or PAUSED cases can transition to {target_status.value}.",
            code="INVALID_STATUS_TRANSITION",
        )

    prev = case.status
    now = utcnow()
    clean_reason = reason.strip()
    case.status = target_status.value
    case.is_sla_paused = False
    case.is_archived = True
    case.closure_type = closure_type.value
    case.closure_reason = clean_reason
    case.closed_at = now

    _add_status_history(
        db,
        case_id=case.id,
        from_status=prev,
        to_status=target_status.value,
        principal=principal,
        reason=clean_reason,
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action=audit_action,
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value={"status": prev},
            new_value={"status": case.status, "is_archived": True, "closure_type": closure_type.value},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    dispatch = await _status_update_dispatch(db, case, clean_reason)
    await db.commit()
    await db.refresh(case)
    return await _build_case_detail(db, case), dispatch


async def withdraw_case(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> tuple[CaseDetailResponse, CaseEmailDispatch | None]:
    return await _archive_case_with_closure(
        db,
        principal=principal,
        case_id=case_id,
        target_status=CaseStatus.WITHDRAWN,
        closure_type=CaseClosureType.WITHDRAWN,
        audit_action="CASE_WITHDRAWN",
        reason=reason,
        meta=meta,
    )


async def settle_case(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> tuple[CaseDetailResponse, CaseEmailDispatch | None]:
    return await _archive_case_with_closure(
        db,
        principal=principal,
        case_id=case_id,
        target_status=CaseStatus.SETTLED,
        closure_type=CaseClosureType.SETTLED,
        audit_action="CASE_SETTLED",
        reason=reason,
        meta=meta,
    )


async def soft_delete_case(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    case_id: uuid.UUID,
    reason: str,
    meta: RequestMeta,
) -> None:
    case = await _get_case_or_404(db, case_id, for_update=True)
    if case.is_archived or case.current_stage >= 2:
        raise ConflictError(
            "Cases that have reached Stage 02 or are archived cannot be soft-deleted.",
            code="CASE_DELETE_BLOCKED",
        )

    clean_reason = reason.strip()
    case.is_deleted = True
    case.deleted_at = utcnow()
    case.deleted_by_id = principal.user_id
    case.deleted_reason = clean_reason

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="CASE",
            entity_id=str(case.id),
            action="CASE_SOFT_DELETED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            reason=clean_reason,
            old_value={"case_no": case.case_no, "status": case.status, "stage": case.current_stage},
            new_value={"is_deleted": True},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()