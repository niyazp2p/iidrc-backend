import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.vendors.models import CourierDispatchStatus


class TrackingEventItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    location: str | None = None
    remarks: str | None = None
    ndr_reason_code: str | None = None
    gps_coords: dict[str, Any] | None = None
    recorded_by_id: uuid.UUID | None = None
    occurred_at: datetime
    created_at: datetime


class CourierDispatchItem(BaseModel):
    id: uuid.UUID
    notice_id: uuid.UUID
    case_id: uuid.UUID
    stage_no: int
    vendor_id: uuid.UUID | None = None
    vendor_code: str | None = None
    vendor_name: str | None = None
    provider_type: str
    service_mode: str
    reference_number: str
    loan_id_snapshot: str | None = None
    awb_number: str | None = None
    notice_doc_id: uuid.UUID | None = None
    has_notice_pdf: bool = False
    recipient_name_snapshot: str
    recipient_phone_snapshot: str | None = None
    recipient_address_snapshot: dict[str, Any] = Field(default_factory=dict)
    is_data_purged: bool = False
    status: str
    attempt_count: int = 0
    ndr_reason_code: str | None = None
    pod_vault_doc_id: uuid.UUID | None = None
    pod_metadata: dict[str, Any] | None = None
    dispatched_at: datetime | None = None
    delivered_at: datetime | None = None
    purge_due_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class CourierDispatchDetailResponse(CourierDispatchItem):
    tracking_events: list[TrackingEventItem] = Field(default_factory=list)


class CourierDispatchListResponse(BaseModel):
    items: list[CourierDispatchItem]
    total: int
    limit: int
    offset: int


class TrackingUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: CourierDispatchStatus
    awb_number: str | None = Field(default=None, max_length=100)
    location: str | None = Field(default=None, max_length=200)
    remarks: str | None = Field(default=None, max_length=1000)
    ndr_reason_code: str | None = Field(default=None, max_length=32)
    attempt_count: int | None = Field(default=None, ge=0, le=10)
    gps_lat: float | None = Field(default=None, ge=-90, le=90)
    gps_lng: float | None = Field(default=None, ge=-180, le=180)
    occurred_at: datetime | None = None

    @field_validator("awb_number", "location", "remarks")
    @classmethod
    def _strip_optional(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned if cleaned else None

    @field_validator("ndr_reason_code")
    @classmethod
    def _upper_ndr(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().upper().replace(" ", "_")
        return cleaned if cleaned else None


class NoticePdfDownloadResponse(BaseModel):
    dispatch_id: uuid.UUID
    reference_number: str
    original_filename: str
    sha256_hash: str
    signed_url: str
    expires_in_seconds: int


class PodUploadResponse(BaseModel):
    dispatch_id: uuid.UUID
    reference_number: str
    status: str
    pod_vault_doc_id: uuid.UUID
    doc_type: str
    stage_no: int
    sha256_hash: str
    purge_due_at: datetime | None = None
    message: str


class BulkTrackingRowError(BaseModel):
    row_number: int
    reference_number: str | None = None
    error: str


class BulkTrackingUploadResponse(BaseModel):
    total_rows: int
    updated_count: int
    failed_count: int
    errors: list[BulkTrackingRowError] = Field(default_factory=list)