import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditEvent, write_audit_log_async
from app.core.rbac import AuthenticatedPrincipal
from app.modules.invoicing.models import (
    Invoice,
    InvoiceOverride,
    InvoiceOverrideType,
    InvoiceStatus,
    InvoiceType,
)
from app.modules.invoicing.schemas import InvoiceResponse
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName


def _quantize_money(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def assert_no_active_payment_lock(
    db: AsyncSession,
    *,
    case_id: uuid.UUID,
    stage_no: int | None = None,
) -> None:
    """Reusable gatekeeper hook for workflow/vault transitions when blocks_stage is active."""
    stmt = select(Invoice).where(
        Invoice.case_id == case_id,
        Invoice.blocks_stage.is_(True),
        Invoice.status.in_([InvoiceStatus.PENDING, InvoiceStatus.OVERDUE]),
    )
    if stage_no is not None:
        stmt = stmt.where(
            (Invoice.trigger_stage.is_(None)) | (Invoice.trigger_stage <= stage_no)
        )
    blocking = (await db.execute(stmt)).scalars().first()
    if blocking is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "PAYMENT_LOCK_ACTIVE",
                "message": f"Invoice {blocking.invoice_no} ({blocking.total_amount}) must be paid or overridden first.",
            },
        )


async def generate_invoice(
    db: AsyncSession,
    *,
    case_id: uuid.UUID | None,
    client_org_id: uuid.UUID | None,
    invoice_type: InvoiceType,
    trigger_stage: int | None,
    base_amount: Decimal,
    gst_rate: Decimal,
    blocks_stage: bool,
    due_at: datetime | None,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> InvoiceResponse:
    base_q = _quantize_money(base_amount)
    gst_q = _quantize_money(base_q * (gst_rate / Decimal("100")))
    total_q = _quantize_money(base_q + gst_q)

    seq = (await db.execute(select(func.count(Invoice.id)))).scalar_one() + 1
    year = datetime.now(timezone.utc).year
    invoice_no = f"INV-{year}-{seq:04d}"
    invoice_id = uuid.uuid4()

    inv = Invoice(
        id=invoice_id,
        invoice_no=invoice_no,
        case_id=case_id,
        client_org_id=client_org_id,
        invoice_type=invoice_type,
        trigger_stage=trigger_stage,
        base_amount=base_q,
        gst_rate=_quantize_money(gst_rate),
        gst_amount=gst_q,
        total_amount=total_q,
        status=InvoiceStatus.PENDING,
        payment_link=f"https://pay.iidrc.demo/invoices/{invoice_no}",
        blocks_stage=blocks_stage,
        due_at=due_at or (datetime.now(timezone.utc) + timedelta(days=15)),
        created_by_id=actor.user_id,
    )
    db.add(inv)
    await db.flush()

    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="invoice",
            entity_id=str(inv.id),
            action="INVOICE_GENERATED",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            new_value={
                "invoice_no": invoice_no,
                "invoice_type": invoice_type.value,
                "total_amount": str(total_q),
                "blocks_stage": blocks_stage,
            },
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(inv)

    try:
        celery_app.send_task(
            "pdf.generate_invoice_pdf",
            kwargs={"invoice_id": str(inv.id)},
            queue=QueueName.REPORTS.value,
        )
    except Exception:
        pass

    return InvoiceResponse.model_validate(inv)


async def list_invoices(
    db: AsyncSession,
    *,
    status_filter: InvoiceStatus | None = None,
    client_org_id: uuid.UUID | None = None,
) -> list[InvoiceResponse]:
    stmt = select(Invoice).order_by(Invoice.created_at.desc())
    if status_filter is not None:
        stmt = stmt.where(Invoice.status == status_filter)
    if client_org_id is not None:
        stmt = stmt.where(Invoice.client_org_id == client_org_id)
    rows = (await db.execute(stmt)).scalars().all()
    return [InvoiceResponse.model_validate(r) for r in rows]


async def override_invoice(
    db: AsyncSession,
    *,
    invoice_id: uuid.UUID,
    override_type: InvoiceOverrideType,
    reason: str,
    actor: AuthenticatedPrincipal,
    ip_address: str | None,
) -> InvoiceResponse:
    inv = await db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")

    old_status = inv.status.value
    if override_type == InvoiceOverrideType.CREDIT_WAIVER:
        inv.status = InvoiceStatus.WAIVED
        inv.blocks_stage = False
    elif override_type == InvoiceOverrideType.UNLOCK_STAGE:
        inv.blocks_stage = False
    elif override_type == InvoiceOverrideType.PAYMENT_WEBHOOK:
        inv.status = InvoiceStatus.PAID
        inv.paid_at = inv.paid_at or datetime.now(timezone.utc)
        inv.blocks_stage = False

    db.add(
        InvoiceOverride(
            invoice_id=inv.id,
            override_type=override_type,
            actor_id=actor.user_id,
            reason=reason.strip(),
        )
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="invoice",
            entity_id=str(inv.id),
            action=f"INVOICE_{override_type.value}",
            actor_id=actor.user_id,
            actor_staff_code_snapshot=actor.staff_code,
            old_value={"status": old_status},
            new_value={"status": inv.status.value, "blocks_stage": inv.blocks_stage},
            reason=reason.strip(),
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(inv)
    return InvoiceResponse.model_validate(inv)


async def apply_mock_payment_webhook(
    db: AsyncSession,
    *,
    invoice_no: str,
    provider_ref: str,
    ip_address: str | None,
) -> InvoiceResponse:
    stmt = select(Invoice).where(Invoice.invoice_no == invoice_no.strip())
    inv = (await db.execute(stmt)).scalar_one_or_none()
    if inv is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")

    now_utc = datetime.now(timezone.utc)
    inv.status = InvoiceStatus.PAID
    inv.paid_at = inv.paid_at or now_utc
    inv.blocks_stage = False

    db.add(
        InvoiceOverride(
            invoice_id=inv.id,
            override_type=InvoiceOverrideType.PAYMENT_WEBHOOK,
            actor_id=None,
            reason=f"Mock payment webhook confirmed ({provider_ref}).",
        )
    )
    await write_audit_log_async(
        db,
        AuditEvent(
            entity_type="invoice",
            entity_id=str(inv.id),
            action="INVOICE_PAYMENT_CONFIRMED",
            actor_id=None,
            actor_staff_code_snapshot="WEBHOOK_MOCK",
            new_value={"invoice_no": inv.invoice_no, "provider_ref": provider_ref, "status": "PAID"},
            ip_address=ip_address,
        ),
    )
    await db.commit()
    await db.refresh(inv)
    return InvoiceResponse.model_validate(inv)


def mark_overdue_invoices_sync(session) -> dict:
    """Beat bridge: transitions past-due PENDING invoices to OVERDUE."""
    now_utc = datetime.now(timezone.utc)
    rows = (
        session.execute(
            select(Invoice).where(
                Invoice.status == InvoiceStatus.PENDING,
                Invoice.due_at.is_not(None),
                Invoice.due_at < now_utc,
            )
        )
        .scalars()
        .all()
    )
    for inv in rows:
        inv.status = InvoiceStatus.OVERDUE
    session.commit()
    return {"status": "ok", "marked_overdue": len(rows)}