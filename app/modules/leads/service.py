import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.exceptions import ConflictError, NotFoundError
from app.core.id_generator import next_lead_code
from app.core.rbac import AuthenticatedPrincipal
from app.core.time_utils import UTC, utcnow
from app.modules.auth.dependencies import RequestMeta
from app.modules.cases import service as cases_service
from app.modules.cases.models import Case, PartyRole
from app.modules.cases.schemas import CaseDraftCreateRequest, CasePartyInput
from app.modules.leads.models import Lead, LeadStatus
from app.modules.leads.schemas import (
    LeadConvertRequest,
    LeadConvertResponse,
    LeadCreateRequest,
    LeadCreateResponse,
    LeadListResponse,
    LeadResponse,
    LeadUpdateRequest,
)


@dataclass(slots=True)
class LeadAckDispatch:
    kwargs: dict[str, Any]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def create_lead(
    db: AsyncSession,
    *,
    payload: LeadCreateRequest,
    meta: RequestMeta,
) -> tuple[LeadCreateResponse, LeadAckDispatch]:
    lead_code = await next_lead_code(db)
    email = str(payload.email).strip().lower()
    lead = Lead(
        lead_code=lead_code,
        name=payload.name.strip(),
        email=email,
        phone=payload.phone,
        organization_name=(
            payload.organization_name.strip() if payload.organization_name else None
        ),
        dispute_category=payload.dispute_category.strip(),
        claim_amount_estimate=payload.claim_amount_estimate,
        summary=payload.summary.strip(),
        source=payload.source.strip().upper(),
        status=LeadStatus.NEW.value,
        ip_address=meta.ip_address,
    )
    db.add(lead)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="LEAD",
            entity_id=str(lead.id),
            action="LEAD_CREATED",
            actor_id=None,
            actor_staff_code_snapshot="PUBLIC",
            actor_role_snapshot="PUBLIC",
            new_value={"lead_code": lead_code, "dispute_category": lead.dispute_category},
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    dispatch = LeadAckDispatch(
        kwargs={
            "to_email": email,
            "name": lead.name,
            "lead_code": lead_code,
            "dispute_category": lead.dispute_category,
            "reference_id": str(lead.id),
        }
    )
    return (
        LeadCreateResponse(
            id=lead.id,
            lead_code=lead_code,
            status=LeadStatus.NEW,
            message=f"Thank you. Your inquiry has been logged under reference {lead_code}.",
        ),
        dispatch,
    )


async def list_leads(
    db: AsyncSession,
    *,
    search: str | None = None,
    status: LeadStatus | None = None,
    dispute_category: str | None = None,
    assigned_to_id: uuid.UUID | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    limit: int = 25,
    offset: int = 0,
) -> LeadListResponse:
    filters = []
    if search and search.strip():
        pat = f"%{_escape_like(search.strip())}%"
        filters.append(
            or_(
                Lead.lead_code.ilike(pat, escape="\\"),
                Lead.name.ilike(pat, escape="\\"),
                Lead.email.ilike(pat, escape="\\"),
                Lead.organization_name.ilike(pat, escape="\\"),
            )
        )
    if status is not None:
        filters.append(Lead.status == status.value)
    if dispute_category and dispute_category.strip():
        filters.append(func.lower(Lead.dispute_category) == dispute_category.strip().lower())
    if assigned_to_id is not None:
        filters.append(Lead.assigned_to_id == assigned_to_id)

    start_utc = _ensure_utc(from_date)
    end_utc = _ensure_utc(to_date)
    if start_utc is not None:
        filters.append(Lead.created_at >= start_utc)
    if end_utc is not None:
        filters.append(Lead.created_at <= end_utc)

    total = int((await db.execute(select(func.count(Lead.id)).where(*filters))).scalar_one())
    rows = (
        await db.execute(
            select(Lead, Case.case_no)
            .outerjoin(Case, Case.id == Lead.converted_case_id)
            .where(*filters)
            .order_by(Lead.created_at.desc(), Lead.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    items = []
    for lead, case_no in rows:
        item = LeadResponse.model_validate(lead)
        item.converted_case_no = case_no
        items.append(item)
    return LeadListResponse(items=items, total=total, limit=limit, offset=offset)


async def get_lead_detail(db: AsyncSession, *, lead_id: uuid.UUID) -> LeadResponse:
    row = (
        await db.execute(
            select(Lead, Case.case_no)
            .outerjoin(Case, Case.id == Lead.converted_case_id)
            .where(Lead.id == lead_id)
            .limit(1)
        )
    ).first()
    if row is None:
        raise NotFoundError("Lead not found.", code="LEAD_NOT_FOUND")
    lead, case_no = row
    item = LeadResponse.model_validate(lead)
    item.converted_case_no = case_no
    return item


async def update_lead(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    lead_id: uuid.UUID,
    payload: LeadUpdateRequest,
    meta: RequestMeta,
) -> LeadResponse:
    lead = (
        await db.execute(select(Lead).where(Lead.id == lead_id).with_for_update())
    ).scalar_one_or_none()
    if lead is None:
        raise NotFoundError("Lead not found.", code="LEAD_NOT_FOUND")
    if lead.status == LeadStatus.CONVERTED.value:
        raise ConflictError("Converted leads cannot be modified.", code="LEAD_ALREADY_CONVERTED")

    data = payload.model_dump(exclude_unset=True)
    if not data:
        return await get_lead_detail(db, lead_id=lead_id)

    old_snap: dict[str, Any] = {}
    new_snap: dict[str, Any] = {}
    for fname, val in data.items():
        if fname == "status" and val is not None:
            val = val.value
        elif fname in {"rejection_reason", "internal_notes"} and val is not None:
            val = val.strip() or None
        old_val = getattr(lead, fname)
        if old_val != val:
            old_snap[fname] = old_val
            new_snap[fname] = val
            setattr(lead, fname, val)

    if new_snap:
        await write_audit_log_async(
            db,
            AuditEvent(
                entity_type="LEAD",
                entity_id=str(lead.id),
                action="LEAD_UPDATED",
                actor_id=principal.user_id,
                actor_staff_code_snapshot=principal.staff_code,
                actor_role_snapshot=principal.primary_role,
                old_value=old_snap,
                new_value=new_snap,
                ip_address=meta.ip_address,
                user_agent=meta.user_agent,
            ),
        )
        await db.commit()

    return await get_lead_detail(db, lead_id=lead_id)


async def convert_lead_to_case(
    db: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    lead_id: uuid.UUID,
    payload: LeadConvertRequest,
    meta: RequestMeta,
) -> LeadConvertResponse:
    lead = (
        await db.execute(select(Lead).where(Lead.id == lead_id).with_for_update())
    ).scalar_one_or_none()
    if lead is None:
        raise NotFoundError("Lead not found.", code="LEAD_NOT_FOUND")
    if lead.status == LeadStatus.CONVERTED.value:
        raise ConflictError("Lead has already been converted.", code="LEAD_ALREADY_CONVERTED")
    if lead.status == LeadStatus.REJECTED.value:
        raise ConflictError("Rejected leads cannot be converted.", code="LEAD_REJECTED")

    parties = list(payload.parties)
    if not parties:
        parties.append(
            CasePartyInput(
                party_role=PartyRole.CLAIMANT,
                full_name=lead.organization_name or lead.name,
                email=lead.email,
                phone=lead.phone,
                is_primary=True,
            )
        )

    case_payload = CaseDraftCreateRequest(
        title=payload.title or f"{lead.organization_name or lead.name} — {lead.dispute_category}",
        dispute_category=lead.dispute_category,
        claimant_org_id=payload.claimant_org_id,
        loan_id=payload.loan_id,
        claim_amount=(
            payload.claim_amount
            if payload.claim_amount is not None
            else lead.claim_amount_estimate
        ),
        description=lead.summary,
        parties=parties,
    )

    register_now = payload.target_status == "REGISTERED"
    case, warning = await cases_service.create_case_from_lead(
        db,
        principal=principal,
        payload=case_payload,
        register_immediately=register_now,
        source_lead_id=lead.id,
        meta=meta,
    )

    lead.status = LeadStatus.CONVERTED.value
    lead.converted_case_id = case.id
    lead.converted_by_id = principal.user_id
    lead.converted_at = utcnow()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="LEAD",
            entity_id=str(lead.id),
            action="LEAD_CONVERTED",
            actor_id=principal.user_id,
            actor_staff_code_snapshot=principal.staff_code,
            actor_role_snapshot=principal.primary_role,
            new_value={
                "lead_code": lead.lead_code,
                "case_id": str(case.id),
                "case_no": case.case_no,
                "case_status": case.status,
            },
            ip_address=meta.ip_address,
            user_agent=meta.user_agent,
        ),
    )
    await db.commit()

    return LeadConvertResponse(
        lead_id=lead.id,
        lead_code=lead.lead_code,
        case_id=case.id,
        case_no=case.case_no,
        case_status=case.status,
        respondent_account_warning=warning,
        message=f"Lead {lead.lead_code} converted into {case.status} case.",
    )