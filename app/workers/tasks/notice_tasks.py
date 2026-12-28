import uuid
from typing import Any

from app.core.database import get_sync_db
from app.core.logging import get_logger
from app.core.redis_client import sync_distributed_lock
from app.modules.notices.service import dispatch_notice_deliveries_sync
from app.workers.base_task import TRANSIENT_EXCEPTIONS, BaseIIDRCTask
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.workers.notices")


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="notices.dispatch_multi_channel",
    job_type="NOTICE_DISPATCH",
    queue_name=QueueName.EMAILS.value,
    max_retries=3,
    soft_time_limit=60,
    time_limit=90,
)
def dispatch_multi_channel_notice(
    self: BaseIIDRCTask,
    *,
    notice_id: str,
    channels: list[str] | None = None,
    **meta: Any,
) -> dict[str, Any]:
    with get_sync_db() as session:
        result = dispatch_notice_deliveries_sync(session, notice_id=uuid.UUID(notice_id))
    logger.info(f"Notice {notice_id} dispatch result: {result}")
    return result


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="notices.bulk_dispatch",
    job_type="BULK_NOTICE_DISPATCH",
    queue_name=QueueName.EMAILS.value,
    max_retries=2,
    soft_time_limit=180,
    time_limit=240,
)
def bulk_dispatch_notices(
    self: BaseIIDRCTask,
    *,
    case_ids: list[str],
    template_code: str,
    **meta: Any,
) -> dict[str, Any]:
    logger.info(
        f"[SCAFFOLD] Bulk notice '{template_code}' for {len(case_ids)} cases (legacy stub)."
    )
    return {
        "status": "scaffold",
        "template_code": template_code,
        "case_count": len(case_ids),
    }


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="notices.dispatch_bulk_pdf_batch",
    job_type="BULK_NOTICE_PDF_DISPATCH",
    queue_name=QueueName.EMAILS.value,
    max_retries=2,
    soft_time_limit=1200,
    time_limit=1260,
)
def dispatch_bulk_pdf_batch(
    self: BaseIIDRCTask,
    *,
    batch_id: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
    lock_key = f"bulk_notice_dispatch:{batch_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=1260) as acquired:
        if not acquired:
            logger.info(
                f"Skipping duplicate bulk notice dispatch for batch {batch_id} (lock held)."
            )
            return {"status": "skipped_locked", "batch_id": batch_id}

        try:
            from app.modules.bulk_notices.service import (
                dispatch_bulk_notice_batch_sync,
            )

            result = dispatch_bulk_notice_batch_sync(
                batch_id=batch_id,
                job_id=task_id,
            )
            logger.info(f"Bulk notice batch {batch_id} dispatch result: {result}")
            return result
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))   