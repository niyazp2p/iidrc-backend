import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class AdminDashboardResponse(BaseModel):
    generated_at_ist: str
    cases_by_status: dict[str, int] = Field(default_factory=dict)
    pending_review_count: int = 0
    unassigned_registered_count: int = 0
    paused_count: int = 0
    archived_count: int = 0
    new_leads_count: int = 0
    active_case_managers_count: int = 0
    active_arbitrators_count: int = 0
    active_claimant_orgs_count: int = 0
    jobs_by_status: dict[str, int] = Field(default_factory=dict)
    pending_password_resets_count: int | None = None
    requesting_actor_id: uuid.UUID
    snapshot_timestamp: datetime