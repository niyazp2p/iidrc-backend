from typing import Any

from app.core.logging import get_logger
from app.core.redis_client import sync_distributed_lock
from app.workers.base_task import BaseIIDRCTask, TRANSIENT_EXCEPTIONS
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.workers.imports")


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="imports.parse_and_validate_batch",
    job_type="IMPORT_PARSE",
    queue_name=QueueName.IMPORTS.value,
    max_retries=2,
    soft_time_limit=600,
    time_limit=660,
)
def parse_and_validate_batch(
    self: BaseIIDRCTask,
    *,
    batch_id: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = getattr(self.request, "id", None)
    lock_key = f"import_parse:{batch_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=660) as acquired:
        if not acquired:
            logger.info(f"Skipping duplicate parse for batch {batch_id} (lock held).")
            return {"status": "skipped_locked", "batch_id": batch_id}

        try:
            from app.modules.case_imports.service import run_parse_and_validate_sync

            return run_parse_and_validate_sync(
                batch_id=batch_id,
                job_id=task_id,
            )
        except ImportError:
            logger.warning(
                f"[SCAFFOLD] run_parse_and_validate_sync not yet wired for batch {batch_id}."
            )
            return {"status": "scaffold", "batch_id": batch_id}
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=20 * (2 ** self.request.retries))


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="imports.confirm_and_create_cases",
    job_type="IMPORT_CONFIRM",
    queue_name=QueueName.IMPORTS.value,
    max_retries=2,
    soft_time_limit=600,
    time_limit=660,
)
def confirm_and_create_cases(
    self: BaseIIDRCTask,
    *,
    batch_id: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = getattr(self.request, "id", None)
    lock_key = f"import_confirm:{batch_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=660) as acquired:
        if not acquired:
            logger.info(f"Skipping duplicate confirm for batch {batch_id} (lock held).")
            return {"status": "skipped_locked", "batch_id": batch_id}

        try:
            from app.modules.case_imports.service import run_confirm_and_create_cases_sync

            return run_confirm_and_create_cases_sync(
                batch_id=batch_id,
                job_id=task_id,
            )
        except ImportError:
            logger.warning(
                f"[SCAFFOLD] run_confirm_and_create_cases_sync not yet wired for batch {batch_id}."
            )
            return {"status": "scaffold", "batch_id": batch_id}
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=20 * (2 ** self.request.retries))