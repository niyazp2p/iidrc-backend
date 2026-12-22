import uuid
from app.core.config import settings
from app.core.logging import get_logger
from app.workers.base_task import BaseIIDRCTask
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName
from app.core.database import get_sync_db
from app.modules.notices.service import dispatch_notice_deliveries_sync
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
    **meta,
) -> dict:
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
    **meta,
) -> dict:
    logger.info(f"[SCAFFOLD] Bulk notice '{template_code}' for {len(case_ids)} cases (wired in Phase 7).")
    return {
        "status": "scaffold",
        "template_code": template_code,
        "case_count": len(case_ids),
    }