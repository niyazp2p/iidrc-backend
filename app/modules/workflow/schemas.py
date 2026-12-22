from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.workflow.models import StageAction, StageStatus


class StageStateResponse(BaseModel):
    stage_no: int
    milestone_code: str
    status: StageStatus
    sla_due_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    skipped_reason: str | None = None


class StageTransitionResponse(BaseModel):
    id: UUID
    from_stage: int | None = None
    to_stage: int
    action: StageAction
    actor_staff_code_snapshot: str | None = None
    reason: str
    created_at: datetime


class WorkflowOverviewResponse(BaseModel):
    case_id: UUID
    current_stage: int
    rollup_badge: str
    stages: list[StageStateResponse]
    transitions: list[StageTransitionResponse]


class StageActionReasonRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str = Field(..., min_length=5, max_length=1000)


class WorkflowOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    target_stage: int = Field(..., ge=1, le=11)
    reason: str = Field(..., min_length=10, max_length=1500)