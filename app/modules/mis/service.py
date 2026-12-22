import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import format_ist, now_ist
from app.modules.hearings.models import Hearing
from app.modules.invoicing.models import Invoice, InvoiceStatus
from app.modules.mis.schemas import MisExportJobResponse, MisReportResponse
from app.modules.notices.models import Notice
from app.modules.vault.models import CaseDocument
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName


def sanitize_csv_cell(value: object) -> str:
    """Prevents CSV formula injection (=, +, -, @, tab, CR)."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


async def build_mis_report(
    db: AsyncSession,
    *,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    client_org_id: uuid.UUID | None = None,
) -> MisReportResponse:
    inv_stmt = select(
        func.count(Invoice.id),
        func.coalesce(func.sum(Invoice.total_amount), Decimal("0.00")),
    )
    paid_stmt = select(func.coalesce(func.sum(Invoice.total_amount), Decimal("0.00"))).where(
        Invoice.status == InvoiceStatus.PAID
    )
    lock_stmt = select(func.count(Invoice.id)).where(
        Invoice.blocks_stage.is_(True),
        Invoice.status.in_([InvoiceStatus.PENDING, InvoiceStatus.OVERDUE]),
    )

    if client_org_id is not None:
        inv_stmt = inv_stmt.where(Invoice.client_org_id == client_org_id)
        paid_stmt = paid_stmt.where(Invoice.client_org_id == client_org_id)
        lock_stmt = lock_stmt.where(Invoice.client_org_id == client_org_id)

    if from_date is not None:
        inv_stmt = inv_stmt.where(Invoice.created_at >= from_date)
    if to_date is not None:
        inv_stmt = inv_stmt.where(Invoice.created_at <= to_date)

    total_invoices, billed_amount = (await db.execute(inv_stmt)).one()
    paid_amount = (await db.execute(paid_stmt)).scalar_one()
    pending_locks = (await db.execute(lock_stmt)).scalar_one()

    total_docs = (await db.execute(select(func.count(CaseDocument.id)))).scalar_one()
    total_notices = (await db.execute(select(func.count(Notice.id)))).scalar_one()
    total_hearings = (await db.execute(select(func.count(Hearing.id)))).scalar_one()

    # Read cases count dynamically if cases table is present without coupling import cycles.
    from app.modules.cases.models import Case

    total_cases = (await db.execute(select(func.count(Case.id)))).scalar_one()

    return MisReportResponse(
        generated_at_ist=format_ist(now_ist()),
        from_date=from_date,
        to_date=to_date,
        client_org_id=client_org_id,
        total_cases=int(total_cases),
        total_vault_documents=int(total_docs),
        total_notices=int(total_notices),
        total_hearings=int(total_hearings),
        total_invoices=int(total_invoices),
        billed_amount_inr=Decimal(billed_amount),
        paid_amount_inr=Decimal(paid_amount),
        pending_locks=int(pending_locks),
    )


def queue_mis_export(
    *,
    export_format: str = "csv",
    filters: dict | None = None,
) -> MisExportJobResponse:
    async_res = celery_app.send_task(
        "pdf.generate_mis_export",
        kwargs={"export_format": export_format, "filters": filters or {}},
        queue=QueueName.REPORTS.value,
    )
    return MisExportJobResponse(
        export_format=export_format,
        celery_task_id=str(async_res.id),
        status="QUEUED",
    )


def queue_weekly_mis_now() -> MisExportJobResponse:
    async_res = celery_app.send_task(
        "scheduler.send_weekly_client_mis",
        kwargs={"manual_trigger": True},
        queue=QueueName.REPORTS.value,
    )
    return MisExportJobResponse(
        export_format="weekly_digest",
        celery_task_id=str(async_res.id),
        status="QUEUED",
    )