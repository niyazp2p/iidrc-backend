import re
from contextlib import contextmanager
from typing import Any, Generator

import httpx
from celery import Task
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.database import get_sync_db
from app.core.logging import get_logger
from app.modules.jobs.models import JobStatus
from app.modules.jobs.service import (
    mark_job_completed_sync,
    mark_job_failed_sync,
    mark_job_running_sync,
    update_job_progress_sync,
)

logger = get_logger("app.workers.task")

# Exceptions classified as transient and eligible for automatic backoff retries
TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    ConnectionError,
    TimeoutError,
    httpx.TimeoutException,
    httpx.NetworkError,
    OperationalError,
)

_SECRET_PATTERN = re.compile(
    r"(?i)(api[_-]?key|token|secret|password|authorization|otp)\s*[:=]\s*['\"]?[^\s,'\"&}]+",
)


def redact_sensitive_text(text: str) -> str:
    return _SECRET_PATTERN.sub(r"\1=[REDACTED]", text)


def mask_email(email: str) -> str:
    parts = email.strip().split("@", 1)
    if len(parts) != 2 or not parts[0]:
        return "***"
    local, domain = parts
    visible = local[:1] if len(local) <= 2 else local[:2]
    return f"{visible}***@{domain}"


class BaseIIDRCTask(Task):
    """Shared lifecycle wrapper for IIDRC Celery tasks (stateless per execution)."""

    abstract = True
    track_job: bool = True
    job_type: str = "GENERIC_TASK"
    queue_name: str = "emails"

    @contextmanager
    def db_session(self) -> Generator[Session, None, None]:
        with get_sync_db() as session:
            yield session

    def update_progress(
        self,
        *,
        task_id: str | None = None,
        processed_count: int | None = None,
        total_count: int | None = None,
        success_count: int | None = None,
        failed_count: int | None = None,
        progress_pct: int | None = None,
        status: JobStatus | None = None,
    ) -> None:
        if not self.track_job:
            return
        tid = task_id or self.request.id
        if not tid:
            return
        try:
            with self.db_session() as session:
                update_job_progress_sync(
                    session,
                    celery_task_id=tid,
                    processed_count=processed_count,
                    total_count=total_count,
                    success_count=success_count,
                    failed_count=failed_count,
                    progress_pct=progress_pct,
                    status=status,
                )
        except Exception as exc:
            logger.warning(f"Progress update skipped for task {tid}: {exc}")

    def before_start(self, task_id: str, args: tuple, kwargs: dict) -> None:
        if not self.track_job:
            return
        try:
            with self.db_session() as session:
                mark_job_running_sync(
                    session,
                    celery_task_id=task_id,
                    job_type=kwargs.get("job_type") or self.job_type,
                    queue_name=self.queue_name,
                    entity_type=kwargs.get("entity_type"),
                    entity_id=str(kwargs["entity_id"]) if kwargs.get("entity_id") else None,
                    idempotency_key=kwargs.get("idempotency_key"),
                    max_attempts=(self.max_retries or 0) + 1,
                )
        except Exception as exc:
            logger.warning(f"Could not mark task {task_id} RUNNING in background_jobs: {exc}")

    def on_success(self, retval: Any, task_id: str, args: tuple, kwargs: dict) -> None:
        if not self.track_job:
            return
        summary = retval if isinstance(retval, dict) else {"value": str(retval)[:300]}
        partial = bool(summary.get("partial", False))
        try:
            with self.db_session() as session:
                mark_job_completed_sync(
                    session,
                    celery_task_id=task_id,
                    result_summary=summary,
                    partial=partial,
                )
        except Exception as exc:
            logger.warning(f"Could not mark task {task_id} COMPLETED: {exc}")

    def on_retry(self, exc: BaseException, task_id: str, args: tuple, kwargs: dict, einfo: Any) -> None:
        clean_err = redact_sensitive_text(f"{type(exc).__name__}: {exc}")
        logger.warning(f"Task {self.name} [{task_id}] retrying due to: {clean_err}")
        if not self.track_job:
            return
        try:
            with self.db_session() as session:
                mark_job_failed_sync(
                    session,
                    celery_task_id=task_id,
                    error_message=clean_err,
                    terminal=False,
                )
        except Exception as db_exc:
            logger.warning(f"Could not record retry state for {task_id}: {db_exc}")

    def on_failure(self, exc: BaseException, task_id: str, args: tuple, kwargs: dict, einfo: Any) -> None:
        clean_err = redact_sensitive_text(f"{type(exc).__name__}: {exc}")
        logger.error(f"Task {self.name} [{task_id}] failed terminally: {clean_err}")
        if not self.track_job:
            return
        try:
            with self.db_session() as session:
                mark_job_failed_sync(
                    session,
                    celery_task_id=task_id,
                    error_message=clean_err,
                    error_summary={"exception_type": type(exc).__name__},
                    terminal=True,
                )
        except Exception as db_exc:
            logger.warning(f"Could not mark task {task_id} FAILED: {db_exc}")