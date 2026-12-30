from typing import Any

from app.core.logging import get_logger
from app.core.redis_client import sync_distributed_lock
from app.workers.base_task import TRANSIENT_EXCEPTIONS, BaseIIDRCTask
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
    trigger_zip_verify: bool = False,
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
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
                trigger_zip_verify=trigger_zip_verify,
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
    actor_id: str | None = None,
    folder_id: str | None = None,
    folder_name: str | None = None,
    case_manager_id: str | None = None,
    arbitrator_id: str | None = None,
    register_immediately: bool = True,
    allow_partial: bool = False,
    allow_missing_pdfs: bool = False,
    default_seat_of_arbitration: str = "New Delhi",
    default_language: str = "English",
    reason: str | None = None,
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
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
                actor_id=actor_id,
                folder_id=folder_id,
                folder_name=folder_name,
                case_manager_id=case_manager_id,
                arbitrator_id=arbitrator_id,
                register_immediately=register_immediately,
                allow_partial=allow_partial,
                allow_missing_pdfs=allow_missing_pdfs,
                default_seat_of_arbitration=default_seat_of_arbitration,
                default_language=default_language,
                reason=reason,
            )
        except ImportError:
            logger.warning(
                f"[SCAFFOLD] run_confirm_and_create_cases_sync not yet wired for batch {batch_id}."
            )
            return {"status": "scaffold", "batch_id": batch_id}
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=20 * (2 ** self.request.retries))

@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="imports.stage_mail_merge_draft",
    job_type="MAIL_MERGE_STAGE",
    queue_name=QueueName.IMPORTS.value,
    max_retries=2,
    soft_time_limit=600,
    time_limit=660,
)
def stage_mail_merge_draft(
    self: BaseIIDRCTask,
    *,
    batch_id: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
    lock_key = f"mm_stage:{batch_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=660) as acquired:
        if not acquired:
            logger.info(f"Skipping duplicate mail-merge draft stage for {batch_id} (lock held).")
            return {"status": "skipped_locked", "batch_id": batch_id}
        try:
            from app.modules.mail_merge.service import stage_mail_merge_draft_sync

            return stage_mail_merge_draft_sync(batch_id=batch_id, job_id=task_id)
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=20 * (2 ** self.request.retries))