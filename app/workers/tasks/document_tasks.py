from typing import Any

from app.core.logging import get_logger
from app.core.redis_client import sync_distributed_lock
from app.workers.base_task import TRANSIENT_EXCEPTIONS, BaseIIDRCTask
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.workers.documents")


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="documents.process_bulk_zip",
    job_type="ZIP_INGEST",
    queue_name=QueueName.DOCUMENTS.value,
    max_retries=2,
    soft_time_limit=1200,
    time_limit=1260,
)
def process_bulk_zip(
    self: BaseIIDRCTask,
    *,
    batch_id: str,
    zip_path: str | None = None,
    mode: str = "pre_confirm",
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
    lock_key = f"zip_ingest:{batch_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=1260) as acquired:
        if not acquired:
            logger.info(f"Skipping duplicate ZIP ingest for batch {batch_id} (lock held).")
            return {"status": "skipped_locked", "batch_id": batch_id}

        try:
            from app.modules.case_imports.zip_service import process_bulk_zip_sync

            return process_bulk_zip_sync(
                batch_id=batch_id,
                zip_path=zip_path,
                mode=mode,
                job_id=task_id,
            )
        except ImportError:
            logger.warning(
                f"[SCAFFOLD] process_bulk_zip_sync not yet wired for batch {batch_id}."
            )
            return {"status": "scaffold", "batch_id": batch_id}
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="documents.verify_case_vault",
    job_type="VAULT_INTEGRITY_VERIFY",
    queue_name=QueueName.DOCUMENTS.value,
    max_retries=2,
    soft_time_limit=300,
    time_limit=360,
)
def verify_case_vault(
    self: BaseIIDRCTask,
    *,
    case_id: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
    lock_key = f"vault_verify:{case_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=360) as acquired:
        if not acquired:
            return {"status": "skipped_locked", "case_id": case_id}
        try:
            from app.modules.vault.service import verify_case_vault_sync

            return verify_case_vault_sync(case_id=case_id, job_id=task_id)
        except ImportError:
            logger.info(f"[SCAFFOLD] verify_case_vault_sync not yet wired for case {case_id}.")
            return {"status": "scaffold", "case_id": case_id}
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=20 * (2 ** self.request.retries))


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="documents.split_bulk_notice_pdf",
    job_type="BULK_NOTICE_SPLIT",
    queue_name=QueueName.DOCUMENTS.value,
    max_retries=2,
    soft_time_limit=1200,
    time_limit=1260,
)
def split_bulk_notice_pdf(
    self: BaseIIDRCTask,
    *,
    batch_id: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
    lock_key = f"bulk_notice_split:{batch_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=1260) as acquired:
        if not acquired:
            logger.info(
                f"Skipping duplicate bulk notice PDF split for batch {batch_id} (lock held)."
            )
            return {"status": "skipped_locked", "batch_id": batch_id}

        try:
            from app.modules.bulk_notices.split_service import (
                split_and_verify_bulk_notice_sync,
            )

            return split_and_verify_bulk_notice_sync(
                batch_id=batch_id,
                job_id=task_id,
            )
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))

@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="documents.generate_mail_merge_pdfs",
    job_type="MAIL_MERGE_PDF_GEN",
    queue_name=QueueName.DOCUMENTS.value,
    max_retries=2,
    soft_time_limit=1200,
    time_limit=1260,
)
def generate_mail_merge_pdfs(
    self: BaseIIDRCTask,
    *,
    batch_id: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = meta.get("job_id") or getattr(self.request, "id", None)
    lock_key = f"mm_pdf:{batch_id}"

    with sync_distributed_lock(lock_key, ttl_seconds=1260) as acquired:
        if not acquired:
            logger.info(f"Skipping duplicate mail-merge PDF gen for {batch_id} (lock held).")
            return {"status": "skipped_locked", "batch_id": batch_id}
        try:
            from app.modules.mail_merge.service import generate_mail_merge_pdfs_sync

            return generate_mail_merge_pdfs_sync(batch_id=batch_id, job_id=task_id)
        except TRANSIENT_EXCEPTIONS as exc:
            raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))