from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.notices.models import NoticeChannel, NoticeDeliveryStatus


class NoticeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    stage_no: int = Field(..., ge=1, le=11)
    template_code: str = Field(..., min_length=2, max_length=64)
    subject_header: str = Field(..., min_length=3, max_length=255)
    body_preview: str = Field(..., min_length=5, max_length=4000)
    channels: list[NoticeChannel] = Field(
        default_factory=lambda: [NoticeChannel.EMAIL, NoticeChannel.SMS, NoticeChannel.WHATSAPP],
        min_length=1,
    )
    recipients: list[str] = Field(
        ...,
        min_length=1,
        description="Recipient emails, phones, or handles to fan out across selected channels.",
    )
    external_post_ref: str | None = Field(default=None, max_length=120)


class BulkNoticeDispatchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case_ids: list[UUID] = Field(..., min_length=1, max_length=250)
    stage_no: int = Field(..., ge=1, le=11)
    template_code: str = Field(..., min_length=2, max_length=64)
    subject_header: str = Field(..., min_length=3, max_length=255)
    body_preview: str = Field(..., min_length=5, max_length=4000)
    channels: list[NoticeChannel] = Field(
        default_factory=lambda: [NoticeChannel.EMAIL, NoticeChannel.WHATSAPP],
        min_length=1,
    )
    recipients_by_case: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Optional map of case_id -> recipient list; falls back to institutional queue.",
    )


class NoticeDeliveryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    channel: NoticeChannel
    recipient_address: str
    provider_ref: str | None = None
    status: NoticeDeliveryStatus
    error_message: str | None = None
    delivered_at: datetime | None = None


class NoticeResponse(BaseModel):
    id: UUID
    case_id: UUID
    stage_no: int
    template_code: str
    subject_header: str
    body_preview: str
    channels: list[str]
    external_post_ref: str | None = None
    created_at: datetime
    deliveries: list[NoticeDeliveryResponse] = Field(default_factory=list)


class BulkNoticeDispatchResponse(BaseModel):
    queued_cases: int
    celery_task_id: str
    status: str