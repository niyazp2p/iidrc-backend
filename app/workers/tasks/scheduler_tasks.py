from app.core.logging import get_logger
from app.core.redis_client import sync_distributed_lock
from app.workers.base_task import BaseIIDRCTask
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.workers.scheduler")


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="scheduler.check_sod_followups",
    job_type="SCHED_SOD_FOLLOWUPS",
    queue_name=QueueName.EMAILS.value,
    max_retries=2,
)
def check_sod_followups(self: BaseIIDRCTask, **meta) -> dict:
    with sync_distributed_lock("beat:check_sod_followups", ttl_seconds=600) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}
        logger.info("[SCAFFOLD] Daily Stage 07 SoD Reminder 1 / Ex-Parte sweep (wired in Phase 6/7).")
        return {"status": "scaffold", "checked": 0}


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="scheduler.send_hearing_reminders",
    job_type="SCHED_HEARING_REMINDERS",
    queue_name=QueueName.EMAILS.value,
    max_retries=2,
)
def send_hearing_reminders(self: BaseIIDRCTask, **meta) -> dict:
    with sync_distributed_lock("beat:send_hearing_reminders", ttl_seconds=300) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}
        logger.info("[SCAFFOLD] Hearing 24h / 1h reminder sweep (wired in Phase 7).")
        return {"status": "scaffold", "reminded": 0}


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="scheduler.check_overdue_invoices",
    job_type="SCHED_OVERDUE_INVOICES",
    queue_name=QueueName.REPORTS.value,
    max_retries=2,
)
def check_overdue_invoices(self: BaseIIDRCTask, **meta) -> dict:
    with sync_distributed_lock("beat:check_overdue_invoices", ttl_seconds=600) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}
        logger.info("[SCAFFOLD] Overdue invoice sweep (wired in Phase 7).")
        return {"status": "scaffold", "marked_overdue": 0}


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="scheduler.send_weekly_client_mis",
    job_type="SCHED_WEEKLY_MIS",
    queue_name=QueueName.REPORTS.value,
    max_retries=2,
)
def send_weekly_client_mis(self: BaseIIDRCTask, **meta) -> dict:
    with sync_distributed_lock("beat:send_weekly_client_mis", ttl_seconds=1200) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}
        logger.info("[SCAFFOLD] Weekly NBFC Client MIS sweep (wired in Phase 7).")
        return {"status": "scaffold", "clients_sent": 0}

@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="scheduler.check_overdue_invoices",
    job_type="SCHED_OVERDUE_INVOICES",
    queue_name=QueueName.REPORTS.value,
    max_retries=2,
)
def check_overdue_invoices(self: BaseIIDRCTask, **meta) -> dict:
    from app.core.database import get_sync_db
    from app.modules.invoicing.service import mark_overdue_invoices_sync

    with sync_distributed_lock("beat:check_overdue_invoices", ttl_seconds=600) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}
        with get_sync_db() as session:
            return mark_overdue_invoices_sync(session)