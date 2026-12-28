from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.bulk_notices.models import (
    BulkNoticeBatchStatus,
    BulkNoticeDispatchStatus,
    BulkNoticeMatchStatus,
    BulkNoticeSplitMode,
)
from app.modules.notices.models import NoticeChannel
from app.modules.notices.schemas import BulkCourierDispatchConfig


class StageCatalogItem(BaseModel):
    stage_no: int
    doc_type: str
    default_template_code: str
    label: str


class BulkNoticeJobSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    job_type: str
    status: str
    progress_pct: int = 0
    total_count: int = 0
    processed_count: int = 0
    success_count: int = 0
    failed_count: int = 0
    error_summary: str | None = None


class BulkNoticeBatchResponse(BaseModel):
    id: UUID
    batch_code: str
    claimant_org_id: UUID | None = None
    folder_id: UUID | None = None
    stage_no: int
    stage_label: str
    doc_type: str
    master_file_name: str
    master_sha256: str
    total_pages: int = 0
    master_purged_at: datetime | None = None
    split_mode: BulkNoticeSplitMode
    pages_per_doc: int | None = None
    id_regex: str | None = None
    template_code: str | None = None
    subject_header: str | None = None
    body_preview: str | None = None
    channels: list[str] = Field(default_factory=list)
    courier_config: dict[str, Any] | None = None
    status: BulkNoticeBatchStatus
    total_slices: int = 0
    ready_count: int = 0
    issue_count: int = 0
    not_created_count: int = 0
    skipped_count: int = 0
    dispatched_count: int = 0
    failed_count: int = 0
    error_message: str | None = None
    job_id: UUID | None = None
    job: BulkNoticeJobSummary | None = None
    created_by_id: UUID | None = None
    confirmed_by_id: UUID | None = None
    confirmed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class BulkNoticeBatchListResponse(BaseModel):
    items: list[BulkNoticeBatchResponse] = Field(default_factory=list)
    total: int
    limit: int
    offset: int


class BulkNoticeItemResponse(BaseModel):
    id: UUID
    batch_id: UUID
    slice_index: int
    page_start: int
    page_end: int
    extracted_loan_id: str | None = None
    extracted_case_no: str | None = None
    extracted_text_snippet: str | None = None
    matched_case_id: UUID | None = None
    case_created: bool = False
    matched_case_no: str | None = None
    matched_case_loan_id: str | None = None
    matched_case_status: str | None = None
    matched_case_stage: int | None = None
    staged_import_row_id: UUID | None = None
    staged_import_batch_code: str | None = None
    staged_import_row_number: int | None = None
    borrower_name: str | None = None
    borrower_emails: list[str] = Field(default_factory=list)
    borrower_phones: list[str] = Field(default_factory=list)
    slice_sha256: str
    slice_bytes: int
    vault_document_id: UUID | None = None
    notice_id: UUID | None = None
    dispatch_status: BulkNoticeDispatchStatus
    match_status: BulkNoticeMatchStatus
    warnings: list[str] = Field(default_factory=list)
    error_message: str | None = None
    is_skipped: bool = False
    manual_override_reason: str | None = None
    overridden_by_id: UUID | None = None
    overridden_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class BulkNoticeItemListResponse(BaseModel):
    items: list[BulkNoticeItemResponse] = Field(default_factory=list)
    total: int
    limit: int
    offset: int


class BulkNoticePreviewResponse(BaseModel):
    item_id: UUID
    batch_id: UUID
    slice_index: int
    page_start: int
    page_end: int
    sha256_hash: str
    signed_url: str
    expires_in_seconds: int


class BulkNoticeItemPatchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    is_skipped: bool | None = None
    matched_case_id: UUID | None = None
    manual_override_reason: str | None = Field(default=None, max_length=1000)

    @field_validator("manual_override_reason", mode="before")
    @classmethod
    def _clean_reason(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @model_validator(mode="after")
    def _validate_patch(self) -> "BulkNoticeItemPatchRequest":
        if self.is_skipped is None and self.matched_case_id is None:
            raise ValueError("Provide at least one of is_skipped or matched_case_id.")
        if self.matched_case_id is not None and (
            not self.manual_override_reason or len(self.manual_override_reason.strip()) < 5
        ):
            raise ValueError(
                "manual_override_reason (>= 5 chars) is required when manually binding a slice."
            )
        return self


class BulkNoticeItemPatchResponse(BaseModel):
    item_id: UUID
    batch_id: UUID
    slice_index: int
    match_status: BulkNoticeMatchStatus
    matched_case_id: UUID | None = None
    is_skipped: bool
    dispatch_status: BulkNoticeDispatchStatus
    warnings: list[str] = Field(default_factory=list)
    batch_status: BulkNoticeBatchStatus
    ready_count: int
    issue_count: int
    skipped_count: int


class BulkNoticeConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    channels: list[NoticeChannel] = Field(
        default_factory=lambda: [
            NoticeChannel.EMAIL,
            NoticeChannel.SMS,
            NoticeChannel.WHATSAPP,
        ],
        min_length=1,
    )
    template_code: str | None = Field(default=None, min_length=2, max_length=64)
    subject_header: str = Field(..., min_length=3, max_length=255)
    body_preview: str = Field(..., min_length=5, max_length=4000)
    allow_partial: bool = False
    courier: BulkCourierDispatchConfig | None = None

    @field_validator("template_code", mode="before")
    @classmethod
    def _blank_template_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @model_validator(mode="after")
    def _validate_courier(self) -> "BulkNoticeConfirmRequest":
        has_courier = NoticeChannel.COURIER in self.channels
        if has_courier and self.courier is None:
            raise ValueError("courier configuration is required when COURIER is in channels.")
        if self.courier is not None and not has_courier:
            self.channels = [*self.channels, NoticeChannel.COURIER]
        return self


class BulkNoticeConfirmResponse(BaseModel):
    batch_id: UUID
    batch_code: str
    status: BulkNoticeBatchStatus
    queued_slices: int
    job_id: UUID
    celery_task_id: str