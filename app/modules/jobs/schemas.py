import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, computed_field

from app.core.time_utils import format_ist


class JobStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    celery_task_id: str
    idempotency_key: str | None = None
    job_type: str
    queue_name: str
    entity_type: str | None = None
    entity_id: str | None = None
    triggered_by_id: uuid.UUID | None = None
    status: str
    progress_pct: int
    total_count: int
    processed_count: int
    success_count: int
    failed_count: int
    attempts: int
    max_attempts: int
    result_summary: dict[str, Any] | None = None
    error_summary: dict[str, Any] | None = None
    last_error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def started_at_ist(self) -> str:
        return format_ist(self.started_at)

    @computed_field
    @property
    def finished_at_ist(self) -> str:
        return format_ist(self.finished_at)

    @computed_field
    @property
    def created_at_ist(self) -> str:
        return format_ist(self.created_at)


class JobListResponse(BaseModel):
    items: list[JobStatusResponse]
    total: int
    limit: int
    offset: int