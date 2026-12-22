import uuid
from pathlib import PurePosixPath
import re
from typing import Any

from app.core.logging import get_logger
from app.core.redis_client import sync_distributed_lock
from app.workers.base_task import BaseIIDRCTask, TRANSIENT_EXCEPTIONS
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.workers.documents")

MAX_ZIP_ENTRIES = 1500
MAX_ZIP_EXPANDED_BYTES = 600 * 1024 * 1024  # 600 MB expansion cap for 200 MB uploads
MAX_ZIP_COMPRESSION_RATIO = 25.0
_LOAN_ID_PATTERN = re.compile(r"^([A-Za-z0-9-]+?)(?:_(?:SOA|AGREEMENT|DOC|EVIDENCE|STAGE\d+|S\d+)(?:_.*)?)?$", re.IGNORECASE)


def is_safe_zip_member(member_name: str) -> bool:
    """Blocks absolute paths, ../ path-traversal entries, and macOS metadata inside bulk ZIPs."""
    norm = member_name.replace("\\", "/")
    path = PurePosixPath(norm)
    return not (
        path.is_absolute()
        or ".." in path.parts
        or norm.startswith("__MACOSX/")
        or norm == "__MACOSX"
    )


def extract_loan_id_from_filename(filename: str) -> str | None:
    stem = PurePosixPath(filename.replace("\\", "/")).stem.strip()
    match = _LOAN_ID_PATTERN.match(stem)
    return match.group(1).upper() if match else None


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
    zip_path: str,
    **meta: Any,
) -> dict[str, Any]:
    task_id = getattr(self.request, "id", None)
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
    logger.info(f"[SCAFFOLD] SHA-256 Vault verify for case {case_id} (wired in Phase 6).")
    return {"status": "scaffold", "case_id": case_id}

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
def verify_case_vault(self: BaseIIDRCTask, *, case_id: str, **meta) -> dict:
    from sqlalchemy import select
    from app.core.cloudinary_storage import verify_asset_integrity_sync
    from app.core.database import get_sync_db
    from app.modules.vault.models import CaseDocument

    cid = uuid.UUID(case_id)
    verified = 0
    mismatched: list[str] = []

    with get_sync_db() as session:
        docs = session.execute(
            select(CaseDocument).where(CaseDocument.case_id == cid)
        ).scalars().all()
        for doc in docs:
            valid, _, _ = verify_asset_integrity_sync(
                public_id=doc.cloudinary_public_id,
                expected_sha256=doc.sha256_hash,
                resource_type="raw",
                delivery_type="authenticated",
            )
            verified += 1
            if not valid:
                mismatched.append(str(doc.id))

    return {
        "status": "partial" if mismatched else "completed",
        "partial": bool(mismatched),
        "case_id": case_id,
        "verified_count": verified,
        "mismatched_doc_ids": mismatched,
    }