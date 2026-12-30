import shutil
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import update

from app.core.logging import get_logger
from app.core.redis_client import sync_distributed_lock
from app.core.time_utils import format_ist, now_ist, utcnow
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.workers.base_task import BaseIIDRCTask
from app.workers.celery_app import celery_app
from app.workers.queues import QueueName

logger = get_logger("app.workers.system")


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="system.ping",
    job_type="SYSTEM_PING",
    queue_name=QueueName.CRITICAL.value,
    max_retries=2,
    soft_time_limit=20,
    time_limit=30,
)
def ping_worker(self: BaseIIDRCTask, message: str = "pong", **meta) -> dict:
    logger.info(f"system.ping received: {message}")
    return {
        "status": "ok",
        "echo": message,
        "worker_time_ist": format_ist(now_ist()),
    }


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="system.reap_stale_jobs",
    job_type="REAP_STALE_JOBS",
    queue_name=QueueName.REPORTS.value,
    max_retries=1,
    soft_time_limit=60,
    time_limit=90,
)
def reap_stale_jobs(self: BaseIIDRCTask, stale_after_hours: int = 3, **meta) -> dict:
    with sync_distributed_lock("beat:reap_stale_jobs", ttl_seconds=180) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}

        cutoff = utcnow() - timedelta(hours=stale_after_hours)
        with self.db_session() as session:
            stmt = (
                update(BackgroundJob)
                .where(
                    BackgroundJob.status == JobStatus.RUNNING.value,
                    BackgroundJob.started_at < cutoff,
                )
                .values(
                    status=JobStatus.FAILED.value,
                    last_error=f"Marked FAILED by stale-job reaper (running > {stale_after_hours}h).",
                    finished_at=utcnow(),
                )
            )
            res = session.execute(stmt)
            reaped = int(res.rowcount or 0)
        logger.info(f"Stale-job reaper marked {reaped} jobs FAILED.")
        return {"status": "ok", "reaped_count": reaped}


@celery_app.task(
    bind=True,
    base=BaseIIDRCTask,
    name="system.cleanup_temp_files",
    job_type="TEMP_CLEANUP",
    queue_name=QueueName.DOCUMENTS.value,
    max_retries=1,
    soft_time_limit=120,
    time_limit=180,
)
def cleanup_temp_files(self: BaseIIDRCTask, max_age_hours: int = 12, **meta) -> dict:
    with sync_distributed_lock("beat:cleanup_temp_files", ttl_seconds=240) as acquired:
        if not acquired:
            return {"status": "skipped_locked"}

        tmp_root = Path("/tmp")
        cutoff_ts = time.time() - (max_age_hours * 3600)
        removed = 0
        if tmp_root.exists():
            # 1. Remove aged scratch entries matching temp prefixes
            for pattern in ("iidrc_import_*", "iidrc_zip_*"):
                for entry in tmp_root.glob(pattern):
                    try:
                        if entry.stat().st_mtime < cutoff_ts:
                            if entry.is_dir():
                                shutil.rmtree(entry, ignore_errors=True)
                            else:
                                entry.unlink(missing_ok=True)
                            removed += 1
                    except Exception as exc:
                        logger.warning(f"Failed removing temp entry {entry}: {exc}")

            # 2. Remove aged files inside persistent spool dirs (keep parent dirs intact)
            for spool_name in ("iidrc_imports", "iidrc_zip_spool"):
                spool_dir = tmp_root / spool_name
                if not spool_dir.is_dir():
                    continue
                for entry in spool_dir.iterdir():
                    try:
                        if entry.stat().st_mtime < cutoff_ts:
                            if entry.is_dir():
                                shutil.rmtree(entry, ignore_errors=True)
                            else:
                                entry.unlink(missing_ok=True)
                            removed += 1
                    except Exception as exc:
                        logger.warning(f"Failed removing spool entry {entry}: {exc}")

        return {"status": "ok", "removed_entries": removed}