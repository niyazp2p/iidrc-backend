from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.modules.notices.models import NoticeChannel, NoticeDeliveryStatus
from app.modules.vendors.models import CourierProviderType, CourierServiceMode


class CourierDispatchConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider_type: CourierProviderType = CourierProviderType.MANUAL_VENDOR
    vendor_id: UUID | None = None
    service_mode: CourierServiceMode = CourierServiceMode.PRIVATE
    notice_doc_id: UUID | None = None
    recipient_name: str | None = Field(default=None, max_length=160)
    recipient_phone: str | None = Field(default=None, max_length=32)
    recipient_address: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_provider(self) -> "CourierDispatchConfig":
        if self.provider_type == CourierProviderType.SHIPROCKET:
            raise ValueError(
                "Shiprocket integration is coming soon. Please select an active onboarded courier vendor."
            )
        if self.provider_type == CourierProviderType.MANUAL_VENDOR and self.vendor_id is None:
            raise ValueError("vendor_id is required when dispatching via MANUAL_VENDOR.")
        return self


class BulkCourierDispatchConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider_type: CourierProviderType = CourierProviderType.MANUAL_VENDOR
    vendor_id: UUID | None = None
    service_mode: CourierServiceMode = CourierServiceMode.PRIVATE

    @model_validator(mode="after")
    def _validate_provider(self) -> "BulkCourierDispatchConfig":
        if self.provider_type == CourierProviderType.SHIPROCKET:
            raise ValueError(
                "Shiprocket integration is coming soon. Please select an active onboarded courier vendor."
            )
        if self.provider_type == CourierProviderType.MANUAL_VENDOR and self.vendor_id is None:
            raise ValueError("vendor_id is required when dispatching via MANUAL_VENDOR.")
        return self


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
        default_factory=list,
        description="Recipient emails and/or 10-15 digit phone numbers; routed strictly by channel.",
    )
    vault_document_id: UUID | None = Field(
        default=None,
        description="Optional Case Vault PDF document UUID to attach to Email and link in SMS/WhatsApp.",
    )
    external_post_ref: str | None = Field(default=None, max_length=120)
    courier: CourierDispatchConfig | None = None

    @model_validator(mode="after")
    def _validate_channels_and_courier(self) -> "NoticeCreateRequest":
        has_courier_channel = NoticeChannel.COURIER in self.channels
        if has_courier_channel and self.courier is None:
            raise ValueError("courier configuration is required when COURIER is in channels.")
        if self.courier is not None and not has_courier_channel:
            self.channels = [*self.channels, NoticeChannel.COURIER]

        digital_channels = [c for c in self.channels if c != NoticeChannel.COURIER]
        if digital_channels and not [r for r in self.recipients if r and r.strip()]:
            raise ValueError(
                "At least one non-empty digital recipient is required for Email/SMS/WhatsApp."
            )
        return self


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
    courier: BulkCourierDispatchConfig | None = None

    @model_validator(mode="after")
    def _validate_bulk_courier(self) -> "BulkNoticeDispatchRequest":
        if NoticeChannel.COURIER in self.channels and self.courier is None:
            raise ValueError("courier configuration is required when COURIER is in channels.")
        if self.courier is not None and NoticeChannel.COURIER not in self.channels:
            self.channels = [*self.channels, NoticeChannel.COURIER]
        return self


class NoticeDeliveryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    channel: NoticeChannel
    recipient_address: str
    provider_ref: str | None = None
    status: NoticeDeliveryStatus
    error_message: str | None = None
    delivered_at: datetime | None = None


class CourierDispatchSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    vendor_id: UUID | None = None
    vendor_code: str | None = None
    vendor_name: str | None = None
    provider_type: str
    service_mode: str
    reference_number: str
    awb_number: str | None = None
    status: str
    attempt_count: int = 0
    ndr_reason_code: str | None = None
    pod_vault_doc_id: UUID | None = None
    dispatched_at: datetime | None = None
    delivered_at: datetime | None = None


class NoticeResponse(BaseModel):
    id: UUID
    case_id: UUID
    stage_no: int
    template_code: str
    subject_header: str
    body_preview: str
    channels: list[str]
    vault_document_id: UUID | None = None
    external_post_ref: str | None = None
    created_at: datetime
    deliveries: list[NoticeDeliveryResponse] = Field(default_factory=list)
    courier_dispatch: CourierDispatchSummary | None = None


class BulkNoticeDispatchResponse(BaseModel):
    queued_cases: int
    celery_task_id: str
    status: str