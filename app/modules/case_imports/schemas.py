import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.modules.case_imports.models import (
    CaseImportBatchStatus,
    CaseImportFileFormat,
    CaseImportRowStatus,
)


class ImportErrorDetail(BaseModel):
    field: str
    message: str


class ImportBatchCreateResponse(BaseModel):
    id: uuid.UUID
    batch_code: str
    client_org_id: uuid.UUID | None = None
    file_name: str
    file_format: CaseImportFileFormat
    status: CaseImportBatchStatus
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None
    created_at: datetime
    message: str


class ImportBatchSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    batch_code: str
    client_org_id: uuid.UUID | None = None
    uploaded_by_id: uuid.UUID
    file_name: str
    file_format: CaseImportFileFormat
    status: CaseImportBatchStatus
    total_rows: int
    valid_rows: int
    invalid_rows: int
    created_cases_count: int
    error_summary: str | None = None
    archived_at: datetime | None = None
    archived_by_id: uuid.UUID | None = None
    restore_reason: str | None = None
    job_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime


class ImportBatchListResponse(BaseModel):
    items: list[ImportBatchSummary]
    total: int
    limit: int
    offset: int


class ImportRowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    batch_id: uuid.UUID
    row_number: int
    raw_data: dict[str, Any]
    normalized_data: dict[str, Any] | None = None
    validation_status: CaseImportRowStatus
    errors: list[ImportErrorDetail] = Field(default_factory=list)
    corrected_by_id: uuid.UUID | None = None
    corrected_at: datetime | None = None
    created_case_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime


class ImportRowListResponse(BaseModel):
    batch_id: uuid.UUID
    items: list[ImportRowResponse]
    total: int
    limit: int
    offset: int


class ImportRowPatchRequest(BaseModel):
    updates: dict[str, Any] = Field(..., min_length=1)
    mark_skipped: bool = False


class RevalidateResponse(BaseModel):
    batch_id: uuid.UUID
    status: CaseImportBatchStatus
    total_rows: int
    valid_rows: int
    invalid_rows: int
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None
    message: str


class ConfirmBatchRequest(BaseModel):
    register_immediately: bool = Field(
        default=True,
        description="When True, assigns IIDRC-YYYY-XXXX & client_serial_no and sets REGISTERED at Stage 01.",
    )
    allow_partial: bool = Field(
        default=False,
        description="When True, imports VALID rows even if some rows remain INVALID (skipped).",
    )
    default_seat_of_arbitration: str = Field(default="New Delhi", min_length=2, max_length=100)
    default_language: str = Field(default="English", min_length=2, max_length=40)


class ConfirmBatchResponse(BaseModel):
    batch_id: uuid.UUID
    batch_code: str
    status: CaseImportBatchStatus
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None
    message: str


class BatchArchiveRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=1000)


class BatchActionResponse(BaseModel):
    batch_id: uuid.UUID
    batch_code: str
    status: CaseImportBatchStatus
    message: str


class NormalizedImportRow(BaseModel):
    title: str
    dispute_category: str
    loan_id: str
    claim_amount: Decimal
    interest_rate: Decimal | None = None
    currency: str = "INR"
    claimant_name: str
    claimant_email: str | None = None
    claimant_phone: str | None = None
    respondent_name: str
    respondent_email: str | None = None
    respondent_phone: str | None = None
    respondent_address: str | None = None
    default_date: str | None = None
    description: str | None = None