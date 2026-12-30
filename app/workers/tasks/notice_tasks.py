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
    rate_limit="6/s",
    max_retries=5,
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
    from app.modules.mail_merge.channel_adapters import TransientDispatchError

    try:
        with get_sync_db() as session:
            result = dispatch_notice_deliveries_sync(
                session, notice_id=uuid.UUID(notice_id)
            )
        logger.info(f"Notice {notice_id} dispatch result: {result}")
        return result
    except TransientDispatchError as exc:
        delay = exc.retry_after_seconds or min(300, 10 * (2 ** self.request.retries))
        logger.warning(f"Transient dispatch error for notice {notice_id}; retrying in {delay}s: {exc}")
        raise self.retry(exc=exc, countdown=delay)
    except TRANSIENT_EXCEPTIONS as exc:
        delay = min(300, 10 * (2 ** self.request.retries))
        raise self.retry(exc=exc, countdown=delay)


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="notices.submit_mail_merge_batch",
    job_type="MAIL_MERGE_SUBMIT",
    queue_name=QueueName.EMAILS.value,
    max_retries=2,
    soft_time_limit=1200,
    time_limit=1260,
)
def submit_mail_merge_batch(
    self: BaseIIDRCTask,
    *,
    batch_id: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
    lock_key = f"mm_submit:{batch_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=1260) as acquired:
        if not acquired:
            logger.info(f"Skipping duplicate mail-merge submit for {batch_id} (lock held).")
            return {"status": "skipped_locked", "batch_id": batch_id}
        try:
            from app.modules.mail_merge.service import submit_mail_merge_batch_sync

            result = submit_mail_merge_batch_sync(batch_id=batch_id, job_id=task_id)
            logger.info(f"Mail-merge batch {batch_id} submit result: {result}")
            return result
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))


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