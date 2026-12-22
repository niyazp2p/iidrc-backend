import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import NotFoundError
from app.core.rbac import AuthenticatedPrincipal, require_any_permission
from app.modules.jobs.models import BackgroundJob, JobStatus
from app.modules.jobs.schemas import JobListResponse, JobStatusResponse

router = APIRouter(prefix="/admin/jobs", tags=["Background Jobs"])

_JOB_VIEW_PERMS = ("audit:logs:read", "imports:batch:read", "cases:read:all")


@router.get("", response_model=JobListResponse)
async def list_background_jobs(
    status: JobStatus | None = Query(default=None),
    job_type: str | None = Query(default=None, max_length=64),
    entity_id: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AuthenticatedPrincipal = Depends(require_any_permission(*_JOB_VIEW_PERMS)),
) -> JobListResponse:
    filters = []
    if status is not None:
        filters.append(BackgroundJob.status == status.value)
    if job_type:
        filters.append(BackgroundJob.job_type == job_type)
    if entity_id:
        filters.append(BackgroundJob.entity_id == entity_id)

    count_stmt = select(func.count()).select_from(BackgroundJob).where(*filters)
    total = int((await db.execute(count_stmt)).scalar_one())

    stmt = (
        select(BackgroundJob)
        .where(*filters)
        .order_by(BackgroundJob.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return JobListResponse(
        items=[JobStatusResponse.model_validate(r) for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/by-task/{task_id}", response_model=JobStatusResponse)
async def get_job_by_task_id(
    task_id: str,
    db: AsyncSession = Depends(get_db),
    _: AuthenticatedPrincipal = Depends(require_any_permission(*_JOB_VIEW_PERMS)),
) -> JobStatusResponse:
    stmt = select(BackgroundJob).where(BackgroundJob.celery_task_id == task_id)
    job = (await db.execute(stmt)).scalar_one_or_none()
    if job is None:
        raise NotFoundError(f"No job found for task_id '{task_id}'.")
    return JobStatusResponse.model_validate(job)


@router.get("/{job_id}", response_model=JobStatusResponse)
async def get_job_by_id(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: AuthenticatedPrincipal = Depends(require_any_permission(*_JOB_VIEW_PERMS)),
) -> JobStatusResponse:
    job = await db.get(BackgroundJob, job_id)
    if job is None:
        raise NotFoundError(f"Job '{job_id}' not found.")
    return JobStatusResponse.model_validate(job)