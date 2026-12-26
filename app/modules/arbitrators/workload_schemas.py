import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class ArbitratorWorkloadItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: uuid.UUID
    profile_id: uuid.UUID | None = None
    email: str | None = None
    full_name: str
    phone: str | None = None
    staff_code: str | None = None
    user_status: str
    expertise_tags: list[str]
    qualification: str | None = None
    bar_council_no: str | None = None
    years_experience: int | None = None
    city: str | None = None
    state: str | None = None
    empanelment_status: str
    is_active: bool
    max_active_cases: int
    active_load: int
    utilization_pct: float
    invited_count: int
    accepted_count: int
    declined_count: int
    recused_count: int
    removed_count: int
    pending_declarations_count: int
    last_activity_at: datetime | None = None


class ArbitratorWorkloadSummary(BaseModel):
    total_empanelled: int
    active_on_panel: int
    pending_declarations: int
    avg_utilization_pct: float


class ArbitratorWorkloadResponse(BaseModel):
    items: list[ArbitratorWorkloadItem]
    total: int
    limit: int
    offset: int
    summary: ArbitratorWorkloadSummary


class ArbitratorCaseAssignmentSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    assignment_id: uuid.UUID
    case_id: uuid.UUID
    case_no: str | None = None
    title: str
    status: str
    expertise_matched: str | None = None
    vault_unlocked: bool
    responded_at: datetime | None = None
    declaration_signed_at: datetime | None = None