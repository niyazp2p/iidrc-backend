import uuid
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.hearings.models import HearingStatus


class HearingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., min_length=3, max_length=200)
    scheduled_at: datetime
    duration_mins: int = Field(default=60, ge=15, le=480)
    host_arbitrator_id: UUID | None = None


class HearingJoinRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    consent_recorded: bool = Field(default=False)


class HearingRecordingAttachRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    recording_doc_id: UUID


class HearingAttendanceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    hearing_id: UUID
    user_id: UUID | None = None
    role_snapshot: str
    joined_at: datetime
    left_at: datetime | None = None
    ip_address: str | None = None
    consent_recorded: bool


class HearingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    case_id: UUID
    title: str
    scheduled_at: datetime
    duration_mins: int
    room_url: str
    host_arbitrator_id: UUID | None = None
    status: HearingStatus
    recording_doc_id: UUID | None = None
    reminder_24h_sent_at: datetime | None = None
    reminder_1h_sent_at: datetime | None = None
    created_at: datetime


class HearingJoinResponse(BaseModel):
    attendance_id: uuid.UUID
    hearing_id: UUID
    room_url: str
    status: HearingStatus
    joined_at: datetime