import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.case_imports.models import (
    BatchZipStatus,
    BulkFolderStatus,
    BulkZipArtifactStatus,
    BulkZipDocType,
    CaseImportBatchStatus,
    CaseImportFileFormat,
    CaseImportIntakeMode,
    CaseImportRowStatus,
    CaseImportSourceType,
    RowPdfMatchStatus,
)


# ---------------------------------------------------------------------------
# Errors & Warnings
# ---------------------------------------------------------------------------


class ImportErrorDetail(BaseModel):
    field: str
    message: str


# ---------------------------------------------------------------------------
# Batch Upload / Org Request / Resubmit / Summary
# ---------------------------------------------------------------------------


class ImportBatchCreateResponse(BaseModel):
    id: uuid.UUID
    batch_code: str
    client_org_id: uuid.UUID | None = None
    folder_id: uuid.UUID | None = None
    source_type: CaseImportSourceType = CaseImportSourceType.ADMIN_DIRECT
    intake_mode: CaseImportIntakeMode = CaseImportIntakeMode.FULL_CASE
    file_name: str
    file_format: CaseImportFileFormat
    zip_file_name: str | None = None
    zip_status: BatchZipStatus = BatchZipStatus.NONE
    status: CaseImportBatchStatus
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None
    created_at: datetime
    message: str
    


class OrgBulkRequestResubmitResponse(BaseModel):
    batch_id: uuid.UUID
    batch_code: str
    status: CaseImportBatchStatus
    zip_status: BatchZipStatus
    replaced_excel: bool = False
    replaced_zip: bool = False
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None
    message: str


class BatchAssignManagerRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case_manager_id: uuid.UUID
    reason: str = Field(..., min_length=3, max_length=1000)


class ImportBatchSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    batch_code: str
    client_org_id: uuid.UUID | None = None
    client_org_name: str | None = None
    client_org_code: str | None = None
    folder_id: uuid.UUID | None = None
    folder_code: str | None = None
    folder_name: str | None = None
    uploaded_by_id: uuid.UUID
    uploaded_by_name: str | None = None
    assigned_case_manager_id: uuid.UUID | None = None
    assigned_case_manager_name: str | None = None
    assigned_by_id: uuid.UUID | None = None
    assigned_at: datetime | None = None
    source_type: CaseImportSourceType = CaseImportSourceType.ADMIN_DIRECT
    intake_mode: CaseImportIntakeMode = CaseImportIntakeMode.FULL_CASE
    file_name: str
    file_format: CaseImportFileFormat
    zip_file_name: str | None = None
    zip_status: BatchZipStatus = BatchZipStatus.NONE
    missing_pdf_count: int = 0
    orphan_pdf_count: int = 0
    status: CaseImportBatchStatus
    total_rows: int
    valid_rows: int
    invalid_rows: int
    created_cases_count: int
    error_summary: str | None = None
    submitted_at: datetime | None = None
    reviewed_by_id: uuid.UUID | None = None
    reviewed_at: datetime | None = None
    rejection_reason: str | None = None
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


# ---------------------------------------------------------------------------
# Staging Rows & Inline Editing
# ---------------------------------------------------------------------------


class ImportRowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    batch_id: uuid.UUID
    row_number: int
    raw_data: dict[str, Any]
    normalized_data: dict[str, Any] | None = None
    validation_status: CaseImportRowStatus
    errors: list[ImportErrorDetail] = Field(default_factory=list)
    pdf_match_status: RowPdfMatchStatus = RowPdfMatchStatus.PENDING
    matched_artifact_count: int = 0
    verification_warnings: list[ImportErrorDetail] = Field(default_factory=list)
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
    missing_pdf_count: int = 0
    orphan_pdf_count: int = 0
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None
    message: str


# ---------------------------------------------------------------------------
# Confirm, Review & Archive Actions
# ---------------------------------------------------------------------------


class ConfirmBatchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    folder_id: uuid.UUID | None = None
    folder_name: str | None = Field(default=None, min_length=2, max_length=200)
    case_manager_id: uuid.UUID | None = None
    arbitrator_id: uuid.UUID | None = None
    register_immediately: bool = Field(
        default=True,
        description="When True, assigns IIDRC-YYYY-XXXX & client_serial_no and sets REGISTERED at Stage 01.",
    )
    allow_partial: bool = Field(
        default=False,
        description="When True, imports VALID rows even if some rows remain INVALID (skipped).",
    )
    allow_missing_pdfs: bool = Field(
        default=False,
        description="When True, imports VALID rows even if pdf_match_status is MISSING_PDF.",
    )
    default_seat_of_arbitration: str = Field(default="New Delhi", min_length=2, max_length=100)
    default_language: str = Field(default="English", min_length=2, max_length=40)
    reason: str | None = Field(default=None, max_length=1000)


class ConfirmBatchResponse(BaseModel):
    batch_id: uuid.UUID
    batch_code: str
    folder_id: uuid.UUID | None = None
    folder_code: str | None = None
    status: CaseImportBatchStatus
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None
    message: str


class BatchRequestChangesRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str = Field(..., min_length=3, max_length=2000)


class BatchRejectRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str = Field(..., min_length=3, max_length=2000)


class BatchArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str = Field(..., min_length=3, max_length=1000)


class BatchRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str = Field(..., min_length=3, max_length=1000)


class BatchActionResponse(BaseModel):
    batch_id: uuid.UUID
    batch_code: str
    status: CaseImportBatchStatus
    message: str


# ---------------------------------------------------------------------------
# ZIP Artifacts & Two-Way Verification Report
# ---------------------------------------------------------------------------


class BulkZipArtifactItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    batch_id: uuid.UUID
    entry_name: str
    relative_folder: str | None = None
    matched_loan_id: str | None = None
    matched_row_id: uuid.UUID | None = None
    matched_case_id: uuid.UUID | None = None
    vault_document_id: uuid.UUID | None = None
    detected_doc_type: BulkZipDocType = BulkZipDocType.OTHER
    doc_type_label: str | None = None
    pdf_text_verified: bool = False
    sha256_hash: str | None = None
    bytes_size: int = 0
    status: BulkZipArtifactStatus
    error_message: str | None = None
    created_at: datetime


class BulkZipReportResponse(BaseModel):
    batch_id: uuid.UUID
    batch_code: str
    zip_file_name: str | None = None
    zip_status: BatchZipStatus
    total_artifacts: int
    matched_count: int
    uploaded_count: int
    unmatched_count: int
    rejected_count: int
    failed_count: int
    missing_pdf_count: int
    orphan_pdf_count: int
    items: list[BulkZipArtifactItem] = Field(default_factory=list)


class ArtifactPreviewResponse(BaseModel):
    artifact_id: uuid.UUID
    batch_id: uuid.UUID | None = None
    entry_name: str | None = None
    original_filename: str | None = None
    doc_type_label: str | None = None
    matched_loan_id: str | None = None
    detected_doc_type: BulkZipDocType | None = None
    sha256_hash: str | None = None
    preview_url: str


class VerificationDiscrepancyRow(BaseModel):
    row_id: uuid.UUID
    row_number: int
    loan_id: str | None = None
    respondent_name: str | None = None
    validation_status: CaseImportRowStatus
    pdf_match_status: RowPdfMatchStatus
    errors: list[ImportErrorDetail] = Field(default_factory=list)
    warnings: list[ImportErrorDetail] = Field(default_factory=list)


class BatchVerificationReportResponse(BaseModel):
    batch_id: uuid.UUID
    batch_code: str
    status: CaseImportBatchStatus
    zip_status: BatchZipStatus
    requeued_zip_job: bool = False
    job_id: uuid.UUID | None = None
    celery_task_id: str | None = None
    total_rows: int
    valid_rows: int
    invalid_rows: int
    matched_pdf_rows: int
    missing_pdf_count: int
    multiple_pdf_rows: int
    content_mismatch_rows: int
    orphan_pdf_count: int
    missing_headers: list[str] = Field(default_factory=list)
    invalid_row_items: list[VerificationDiscrepancyRow] = Field(default_factory=list)
    missing_pdf_items: list[VerificationDiscrepancyRow] = Field(default_factory=list)
    content_mismatch_items: list[VerificationDiscrepancyRow] = Field(default_factory=list)
    orphan_pdfs: list[BulkZipArtifactItem] = Field(default_factory=list)
    message: str


# ---------------------------------------------------------------------------
# Threaded Communications (Org <-> Staff; internal notes hidden from Org)
# ---------------------------------------------------------------------------


class ImportMessageCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    body: str = Field(..., min_length=1, max_length=4000)
    is_internal: bool = False
    attachment_url: str | None = Field(default=None, max_length=1000)

    @field_validator("body")
    @classmethod
    def _clean_body(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("Message body cannot be empty.")
        return s

    @field_validator("attachment_url")
    @classmethod
    def _clean_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            return None
        if not (s.startswith("https://") or s.startswith("http://")):
            raise ValueError("attachment_url must start with https:// or http://.")
        return s


class ImportMessageResponse(BaseModel):
    id: uuid.UUID
    batch_id: uuid.UUID
    sender_id: uuid.UUID
    sender_name: str | None = None
    sender_staff_code: str | None = None
    sender_role_snapshot: str | None = None
    body: str
    is_internal: bool
    attachment_url: str | None = None
    created_at: datetime
    created_at_ist: str


class ImportMessageListResponse(BaseModel):
    batch_id: uuid.UUID
    items: list[ImportMessageResponse]
    total: int


# ---------------------------------------------------------------------------
# Bulk Case Folders
# ---------------------------------------------------------------------------


class FolderAssigneeBrief(BaseModel):
    user_id: uuid.UUID
    full_name: str
    staff_code: str | None = None
    email: str | None = None


class BulkCaseFolderCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    client_org_id: uuid.UUID
    name: str = Field(..., min_length=2, max_length=200)
    assigned_case_manager_id: uuid.UUID | None = None
    assigned_arbitrator_id: uuid.UUID | None = None
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        s = v.strip()
        if len(s) < 2:
            raise ValueError("Folder name must be at least 2 characters.")
        return s


class BulkCaseFolderSummary(BaseModel):
    id: uuid.UUID
    folder_code: str
    name: str
    client_org_id: uuid.UUID
    client_org_name: str | None = None
    client_org_code: str | None = None
    created_by_id: uuid.UUID
    assigned_case_manager: FolderAssigneeBrief | None = None
    assigned_arbitrator: FolderAssigneeBrief | None = None
    status: BulkFolderStatus
    notes: str | None = None
    batch_count: int = 0
    case_count: int = 0
    created_at: datetime
    updated_at: datetime


class BulkCaseFolderDetailResponse(BulkCaseFolderSummary):
    batches: list[ImportBatchSummary] = Field(default_factory=list)


class BulkCaseFolderListResponse(BaseModel):
    items: list[BulkCaseFolderSummary]
    total: int
    limit: int
    offset: int


class BulkCaseFolderAssignRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    assigned_case_manager_id: uuid.UUID | None = None
    assigned_arbitrator_id: uuid.UUID | None = None
    cascade_to_existing_cases: bool = False
    reason: str = Field(..., min_length=3, max_length=1000)

    @model_validator(mode="after")
    def _require_assignee(self) -> "BulkCaseFolderAssignRequest":
        if self.assigned_case_manager_id is None and self.assigned_arbitrator_id is None:
            raise ValueError(
                "Provide assigned_case_manager_id and/or assigned_arbitrator_id."
            )
        return self


class BulkCaseFolderAssignResponse(BaseModel):
    folder: BulkCaseFolderSummary
    cm_assigned_count: int = 0
    cm_skipped_count: int = 0
    arbitrator_invited_count: int = 0
    arbitrator_skipped_count: int = 0
    cascade_errors: list[str] = Field(default_factory=list)
    message: str


# ---------------------------------------------------------------------------
# Bulk Case Actions (used by bulk_router.py)
# ---------------------------------------------------------------------------


class BulkAssignArbitratorRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)
    arbitrator_user_id: uuid.UUID
    expertise_matched: str | None = Field(default=None, max_length=100)
    reason: str = Field(..., min_length=3, max_length=1000)


class BulkAssignSkippedItem(BaseModel):
    case_id: uuid.UUID
    case_no: str | None = None
    reason: str


class BulkAssignArbitratorResponse(BaseModel):
    arbitrator_user_id: uuid.UUID
    invited_count: int
    skipped_count: int
    invited_case_ids: list[uuid.UUID] = Field(default_factory=list)
    skipped: list[BulkAssignSkippedItem] = Field(default_factory=list)
    email_queued: bool = False
    message: str


# ---------------------------------------------------------------------------
# Normalized Staging Row (Claim Amount Optional for Org Intake)
# ---------------------------------------------------------------------------


class NormalizedImportRow(BaseModel):
    title: str
    dispute_category: str = "Arbitration"
    loan_id: str
    claim_amount: Decimal | None = None
    interest_rate: Decimal | None = None
    currency: str = "INR"
    claimant_name: str
    claimant_email: str | None = None
    claimant_phone: str | None = None
    respondent_name: str
    respondent_email: str | None = None
    respondent_phone: str | None = None
    respondent_address: str | None = None
    co_borrower_1_name: str | None = None
    co_borrower_1_email: str | None = None
    co_borrower_1_phone: str | None = None
    agreement_date: str | None = None
    default_date: str | None = None
    description: str | None = None