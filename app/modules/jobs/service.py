import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.time_utils import utcnow
from app.modules.jobs.models import BackgroundJob, JobStatus


def _calc_progress(processed: int, total: int, explicit_pct: int | None = None) -> int:
    if explicit_pct is not None:
        return max(0, min(100, int(explicit_pct)))
    if total <= 0:
        return 0
    return max(0, min(100, int(round((processed / total) * 100))))


def create_job_record_sync(
    session: Session,
    *,
    celery_task_id: str,
    job_type: str,
    queue_name: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    triggered_by_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
    total_count: int = 0,
    max_attempts: int = 3,
) -> BackgroundJob:
    job = BackgroundJob(
        celery_task_id=celery_task_id,
        idempotency_key=idempotency_key,
        job_type=job_type,
        queue_name=queue_name,
        entity_type=entity_type,
        entity_id=entity_id,
        triggered_by_id=triggered_by_id,
        status=JobStatus.QUEUED.value,
        total_count=max(0, total_count),
        max_attempts=max_attempts,
    )
    session.add(job)
    session.flush()
    return job


async def create_job_record_async(
    session: AsyncSession,
    *,
    celery_task_id: str,
    job_type: str,
    queue_name: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    triggered_by_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
    total_count: int = 0,
    max_attempts: int = 3,
) -> BackgroundJob:
    job = BackgroundJob(
        celery_task_id=celery_task_id,
        idempotency_key=idempotency_key,
        job_type=job_type,
        queue_name=queue_name,
        entity_type=entity_type,
        entity_id=entity_id,
        triggered_by_id=triggered_by_id,
        status=JobStatus.QUEUED.value,
        total_count=max(0, total_count),
        max_attempts=max_attempts,
    )
    session.add(job)
    await session.flush()
    return job


def mark_job_running_sync(
    session: Session,
    *,
    celery_task_id: str,
    job_type: str,
    queue_name: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    idempotency_key: str | None = None,
    max_attempts: int = 3,
) -> BackgroundJob:
    stmt = select(BackgroundJob).where(BackgroundJob.celery_task_id == celery_task_id)
    job = session.execute(stmt).scalar_one_or_none()
    if job is None:
        job = BackgroundJob(
            celery_task_id=celery_task_id,
            idempotency_key=idempotency_key,
            job_type=job_type,
            queue_name=queue_name,
            entity_type=entity_type,
            entity_id=entity_id,
            max_attempts=max_attempts,
        )
        session.add(job)

    job.status = JobStatus.RUNNING.value
    job.attempts = (job.attempts or 0) + 1
    if job.started_at is None:
        job.started_at = utcnow()
    session.flush()
    return job


def update_job_progress_sync(
    session: Session,
    *,
    celery_task_id: str,
    processed_count: int | None = None,
    total_count: int | None = None,
    success_count: int | None = None,
    failed_count: int | None = None,
    progress_pct: int | None = None,
    status: JobStatus | None = None,
) -> None:
    stmt = select(BackgroundJob).where(BackgroundJob.celery_task_id == celery_task_id)
    job = session.execute(stmt).scalar_one_or_none()
    if job is None:
        return

    if total_count is not None:
        job.total_count = max(0, total_count)
    if processed_count is not None:
        job.processed_count = max(0, processed_count)
    if success_count is not None:
        job.success_count = max(0, success_count)
    if failed_count is not None:
        job.failed_count = max(0, failed_count)
    job.progress_pct = _calc_progress(job.processed_count, job.total_count, progress_pct)
    if status is not None:
        job.status = status.value
    session.flush()


def mark_job_completed_sync(
    session: Session,
    *,
    celery_task_id: str,
    result_summary: dict[str, Any] | None = None,
    partial: bool = False,
) -> None:
    stmt = select(BackgroundJob).where(BackgroundJob.celery_task_id == celery_task_id)
    job = session.execute(stmt).scalar_one_or_none()
    if job is None:
        return

    job.status = JobStatus.PARTIAL.value if partial else JobStatus.COMPLETED.value
    job.progress_pct = 100
    if result_summary is not None:
        job.result_summary = result_summary
    job.finished_at = utcnow()
    session.flush()


def mark_job_failed_sync(
    session: Session,
    *,
    celery_task_id: str,
    error_message: str,
    error_summary: dict[str, Any] | None = None,
    terminal: bool = True,
) -> None:
    stmt = select(BackgroundJob).where(BackgroundJob.celery_task_id == celery_task_id)
    job = session.execute(stmt).scalar_one_or_none()
    if job is None:
        return

    job.last_error = error_message[:2000]
    if error_summary is not None:
        job.error_summary = error_summary
    if terminal:
        job.status = JobStatus.FAILED.value
        job.finished_at = utcnow()
    session.flush()