from app.core.logging import get_logger
from app.workers.base_task import BaseIIDRCTask
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.workers.pdf")


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="pdf.generate_invoice_pdf",
    job_type="INVOICE_PDF_GEN",
    queue_name=QueueName.REPORTS.value,
    max_retries=3,
    soft_time_limit=180,
    time_limit=240,
)
def generate_invoice_pdf(self: BaseIIDRCTask, *, invoice_id: str, **meta) -> dict:
    logger.info(f"[SCAFFOLD] Invoice PDF for {invoice_id} (wired in Phase 7).")
    return {"status": "scaffold", "invoice_id": invoice_id}


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="pdf.generate_mis_export",
    job_type="MIS_EXPORT",
    queue_name=QueueName.REPORTS.value,
    max_retries=3,
    soft_time_limit=300,
    time_limit=360,
)
def generate_mis_export(
    self: BaseIIDRCTask,
    *,
    export_format: str = "csv",
    filters: dict | None = None,
    **meta,
) -> dict:
    logger.info(f"[SCAFFOLD] MIS export ({export_format}) queued (wired in Phase 7).")
    return {"status": "scaffold", "export_format": export_format}

@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="pdf.generate_invoice_pdf",
    job_type="INVOICE_PDF_GEN",
    queue_name=QueueName.REPORTS.value,
    max_retries=3,
    soft_time_limit=180,
    time_limit=240,
)
def generate_invoice_pdf(self: BaseIIDRCTask, *, invoice_id: str, **meta) -> dict:
    from sqlalchemy import select
    from app.core.database import get_sync_db
    from app.modules.invoicing.models import Invoice

    with get_sync_db() as session:
        inv = session.execute(
            select(Invoice).where(Invoice.id == uuid.UUID(invoice_id))
        ).scalar_one_or_none()
        if inv is None:
            return {"status": "not_found", "invoice_id": invoice_id}
        return {
            "status": "generated_metadata",
            "invoice_id": invoice_id,
            "invoice_no": inv.invoice_no,
            "total_amount": str(inv.total_amount),
        }