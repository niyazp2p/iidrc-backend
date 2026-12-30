import re
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.modules.mail_merge.models import (
    MailMergeBatchStatus,
    MailMergeDispatchStatus,
    MailMergeItemStatus,
    TemplateFlowType,
)
from app.modules.notices.models import NoticeChannel
from app.modules.notices.schemas import BulkCourierDispatchConfig

_TEMPLATE_CODE_RE = re.compile(r"^[A-Z0-9_]{2,64}$")
_WA_TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9_]{2,512}$")
_PHONE_CLEAN_RE = re.compile(r"^\+?\d{10,15}$")


# ---------------------------------------------------------------------------
# Channel Config Contracts (Email, PDF, SMS 2026 DLT, WhatsApp Meta)
# ---------------------------------------------------------------------------


class SmsVarSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key: str = Field(..., min_length=1, max_length=64)
    tag_type: Literal[
        "numeric",
        "alphanumeric",
        "url",
        "urlott",
        "cbn",
        "email",
        "legacy_var",
    ] = "alphanumeric"
    max_length: int | None = Field(default=None, ge=1, le=200)
    required: bool = True
    label: str | None = Field(default=None, max_length=100)


class WhatsAppParamSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key: str = Field(..., min_length=1, max_length=64)
    position: int | None = Field(default=None, ge=1, le=50)
    name: str | None = Field(default=None, max_length=64)
    label: str | None = Field(default=None, max_length=100)
    required: bool = True


class EmailChannelConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    subject_template: str = Field(..., min_length=3, max_length=255)
    body_html_template: str = Field(..., min_length=5, max_length=20000)
    body_text_template: str | None = Field(default=None, max_length=12000)
    external_template_ref: str | None = Field(default=None, max_length=120)


class PdfChannelConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    header_title: str | None = Field(default=None, max_length=180)
    body_template: str | None = Field(default=None, max_length=30000)
    footer_text: str | None = Field(default=None, max_length=2000)
    requires_attachment: bool = False


class SmsChannelConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    dlt_template_id: str | None = Field(default=None, max_length=64)
    dlt_header: str | None = Field(default=None, max_length=16)
    body_template: str = Field(..., min_length=5, max_length=2000)
    var_specs: list[SmsVarSpec] = Field(default_factory=list)
    cta_whitelisted: bool = False


class WhatsAppChannelConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    wa_template_name: str = Field(..., min_length=2, max_length=512)
    category: Literal["utility", "marketing", "authentication"] = "utility"
    language_code: str = Field(default="en_US", min_length=2, max_length=16)
    header_type: Literal["NONE", "DOCUMENT"] = "NONE"
    body_template: str = Field(..., min_length=5, max_length=4096)
    param_mode: Literal["POSITIONAL", "NAMED"] = "POSITIONAL"
    param_specs: list[WhatsAppParamSpec] = Field(default_factory=list)

    @field_validator("wa_template_name")
    @classmethod
    def _validate_wa_name(cls, v: str) -> str:
        s = v.strip()
        if not _WA_TEMPLATE_NAME_RE.match(s):
            raise ValueError(
                "wa_template_name must be lowercase letters, digits, or underscores only (2-512 chars)."
            )
        return s


class TemplateChannelConfigs(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: EmailChannelConfig | None = None
    pdf: PdfChannelConfig | None = None
    sms: SmsChannelConfig | None = None
    whatsapp: WhatsAppChannelConfig | None = None

    @model_validator(mode="after")
    def _at_least_one_channel(self) -> "TemplateChannelConfigs":
        if not any((self.email, self.pdf, self.sms, self.whatsapp)):
            raise ValueError(
                "Configure at least one channel (email, pdf, sms, or whatsapp)."
            )
        return self


class TemplateSnapshotOverrides(BaseModel):
    """Only Email and PDF copy may be edited in DRAFT; SMS/WhatsApp static bodies remain locked."""

    model_config = ConfigDict(extra="ignore")

    email: EmailChannelConfig | None = None
    pdf: PdfChannelConfig | None = None


# ---------------------------------------------------------------------------
# NoticeTemplate CRUD & Preview Schemas
# ---------------------------------------------------------------------------


class NoticeTemplateCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    template_code: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=2, max_length=180)
    description: str | None = Field(default=None, max_length=2000)
    flow_type: TemplateFlowType = TemplateFlowType.GENERIC
    stage_no: int = Field(..., ge=1, le=11)
    doc_type: str = Field(..., min_length=2, max_length=48)
    claimant_org_id: UUID | None = None
    channel_configs: TemplateChannelConfigs
    required_variables: list[str] = Field(default_factory=list)
    variable_aliases: dict[str, list[str]] = Field(default_factory=dict)
    requires_pdf: bool = False
    is_active: bool = True

    @field_validator("template_code")
    @classmethod
    def _normalize_code(cls, v: str) -> str:
        code = v.strip().upper()
        if not _TEMPLATE_CODE_RE.match(code):
            raise ValueError(
                "template_code must contain uppercase letters, digits, or underscores (2-64 chars)."
            )
        return code

    @field_validator("doc_type")
    @classmethod
    def _normalize_doc_type(cls, v: str) -> str:
        return v.strip().upper()


class NoticeTemplateUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, min_length=2, max_length=180)
    description: str | None = Field(default=None, max_length=2000)
    flow_type: TemplateFlowType | None = None
    stage_no: int | None = Field(default=None, ge=1, le=11)
    doc_type: str | None = Field(default=None, min_length=2, max_length=48)
    channel_configs: TemplateChannelConfigs | None = None
    required_variables: list[str] | None = None
    variable_aliases: dict[str, list[str]] | None = None
    requires_pdf: bool | None = None
    is_active: bool | None = None

    @field_validator("doc_type")
    @classmethod
    def _normalize_doc_type(cls, v: str | None) -> str | None:
        return v.strip().upper() if v is not None else None


class NoticeTemplateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    template_code: str
    version: int
    name: str
    description: str | None = None
    flow_type: TemplateFlowType
    stage_no: int
    doc_type: str
    claimant_org_id: UUID | None = None
    channel_configs: dict[str, Any] = Field(default_factory=dict)
    required_variables: list[str] = Field(default_factory=list)
    variable_aliases: dict[str, Any] = Field(default_factory=dict)
    requires_pdf: bool = False
    is_active: bool = True
    created_by_id: UUID | None = None
    created_at: datetime
    updated_at: datetime


class NoticeTemplateListResponse(BaseModel):
    items: list[NoticeTemplateResponse] = Field(default_factory=list)
    total: int
    limit: int
    offset: int


class NoticeTemplatePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sample_vars: dict[str, Any] = Field(default_factory=dict)
    channel_overrides: TemplateSnapshotOverrides | None = None


class NoticeTemplatePreviewResponse(BaseModel):
    template_id: UUID
    template_code: str
    extracted_variables: list[str] = Field(default_factory=list)
    missing_variables: list[str] = Field(default_factory=list)
    rendered_email_subject: str | None = None
    rendered_email_html: str | None = None
    rendered_email_text: str | None = None
    rendered_pdf_body: str | None = None
    rendered_sms_body: str | None = None
    rendered_whatsapp_body: str | None = None
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# MailMergeBatch & Item Schemas
# ---------------------------------------------------------------------------


class MailMergeJobSummary(BaseModel):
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


class MailMergeBatchCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    import_batch_id: UUID
    template_id: UUID
    folder_id: UUID | None = None
    channels: list[NoticeChannel] = Field(
        default_factory=lambda: [NoticeChannel.EMAIL],
        min_length=1,
    )
    column_mapping: dict[str, str] = Field(
        default_factory=dict,
        description="Maps canonical template variable -> Excel column key or 'const:<value>'.",
    )
    template_overrides: TemplateSnapshotOverrides | None = None
    courier: BulkCourierDispatchConfig | None = None
    register_on_submit: bool = True
    require_test_before_submit: bool = True
    default_seat_of_arbitration: str = Field(default="New Delhi", min_length=2, max_length=100)
    default_language: str = Field(default="English", min_length=2, max_length=40)

    @model_validator(mode="after")
    def _validate_courier(self) -> "MailMergeBatchCreateRequest":
        has_courier = NoticeChannel.COURIER in self.channels
        if has_courier and self.courier is None:
            raise ValueError("courier configuration is required when COURIER is in channels.")
        if self.courier is not None and not has_courier:
            self.channels = [*self.channels, NoticeChannel.COURIER]
        return self


class MailMergeBatchPatchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    template_id: UUID | None = None
    channels: list[NoticeChannel] | None = Field(default=None, min_length=1)
    column_mapping: dict[str, str] | None = None
    template_overrides: TemplateSnapshotOverrides | None = None
    courier: BulkCourierDispatchConfig | None = None
    register_on_submit: bool | None = None
    require_test_before_submit: bool | None = None
    default_seat_of_arbitration: str | None = Field(default=None, min_length=2, max_length=100)
    default_language: str | None = Field(default=None, min_length=2, max_length=40)

    @model_validator(mode="after")
    def _validate_patch(self) -> "MailMergeBatchPatchRequest":
        if self.channels is not None and NoticeChannel.COURIER in self.channels:
            if self.courier is None:
                raise ValueError(
                    "courier configuration is required when setting COURIER in channels."
                )
        if self.channels is not None and self.courier is not None:
            if NoticeChannel.COURIER not in self.channels:
                self.channels = [*self.channels, NoticeChannel.COURIER]
        return self


class MailMergeBatchResponse(BaseModel):
    id: UUID
    batch_code: str
    import_batch_id: UUID
    claimant_org_id: UUID | None = None
    folder_id: UUID | None = None
    template_id: UUID
    stage_no: int
    doc_type: str
    channels: list[str] = Field(default_factory=list)
    courier_config: dict[str, Any] | None = None
    column_mapping: dict[str, Any] = Field(default_factory=dict)
    template_snapshot: dict[str, Any] = Field(default_factory=dict)
    register_on_submit: bool = True
    require_test_before_submit: bool = True
    default_seat_of_arbitration: str
    default_language: str
    draft_revision: int = 1
    last_tested_revision: int | None = None
    is_test_fresh: bool = False
    last_tested_at: datetime | None = None
    last_test_summary: dict[str, Any] | None = None
    status: MailMergeBatchStatus
    total_items: int = 0
    staged_cases_count: int = 0
    valid_items_count: int = 0
    error_items_count: int = 0
    skipped_count: int = 0
    dispatched_count: int = 0
    failed_count: int = 0
    error_message: str | None = None
    job_id: UUID | None = None
    job: MailMergeJobSummary | None = None
    created_by_id: UUID | None = None
    submitted_by_id: UUID | None = None
    submitted_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancel_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class MailMergeBatchListResponse(BaseModel):
    items: list[MailMergeBatchResponse] = Field(default_factory=list)
    total: int
    limit: int
    offset: int


class MailMergeItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    batch_id: UUID
    import_row_id: UUID
    row_number: int
    case_id: UUID | None = None
    vault_document_id: UUID | None = None
    notice_id: UUID | None = None
    loan_id: str | None = None
    borrower_name: str | None = None
    recipient_email: str | None = None
    recipient_phone: str | None = None
    row_overrides: dict[str, Any] = Field(default_factory=dict)
    resolved_vars: dict[str, Any] = Field(default_factory=dict)
    rendered_subject: str | None = None
    rendered_email_body: str | None = None
    rendered_sms_body: str | None = None
    rendered_whatsapp_params: dict[str, Any] | None = None
    pdf_sha256: str | None = None
    pdf_bytes: int | None = None
    pdf_rendered_revision: int | None = None
    item_status: MailMergeItemStatus
    dispatch_status: MailMergeDispatchStatus
    validation_errors: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    is_skipped: bool = False
    test_count: int = 0
    last_tested_at: datetime | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class MailMergeItemListResponse(BaseModel):
    items: list[MailMergeItemResponse] = Field(default_factory=list)
    total: int
    limit: int
    offset: int


class MailMergeItemPatchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    is_skipped: bool | None = None
    recipient_email: EmailStr | None = None
    recipient_phone: str | None = Field(default=None, max_length=32)
    row_overrides: dict[str, Any] | None = None

    @field_validator("recipient_phone")
    @classmethod
    def _clean_phone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = re.sub(r"[\s\-()]+", "", v.strip())
        if not cleaned:
            return None
        if not _PHONE_CLEAN_RE.match(cleaned):
            raise ValueError("Invalid phone number (expected 10-15 digits, optional '+').")
        return cleaned


class MailMergePdfPreviewResponse(BaseModel):
    item_id: UUID
    batch_id: UUID
    loan_id: str | None = None
    sha256_hash: str
    signed_url: str
    expires_in_seconds: int


# ---------------------------------------------------------------------------
# TEST, SUBMIT, CANCEL & RETRY Actions
# ---------------------------------------------------------------------------


class MailMergeTestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    test_emails: list[EmailStr] = Field(default_factory=list, max_length=5)
    test_phones: list[str] = Field(default_factory=list, max_length=5)
    sample_item_ids: list[UUID] = Field(default_factory=list, max_length=3)
    sample_count: int = Field(default=1, ge=1, le=3)
    channels: list[NoticeChannel] | None = None

    @field_validator("test_phones")
    @classmethod
    def _clean_test_phones(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in values:
            p = re.sub(r"[\s\-()]+", "", raw.strip())
            if not _PHONE_CLEAN_RE.match(p):
                raise ValueError(f"Invalid QA phone number '{raw}'.")
            cleaned.append(p)
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def _require_qa_target(self) -> "MailMergeTestRequest":
        if not self.test_emails and not self.test_phones:
            raise ValueError("Provide at least one QA test_emails or test_phones target.")
        return self


class MailMergeTestResponse(BaseModel):
    batch_id: UUID
    batch_code: str
    draft_revision: int
    tested_item_ids: list[UUID] = Field(default_factory=list)
    channels_tested: list[str] = Field(default_factory=list)
    results: list[dict[str, Any]] = Field(default_factory=list)
    status: MailMergeBatchStatus


class MailMergeSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    allow_partial: bool = False
    bypass_test_gate: bool = False
    reason: str | None = Field(default=None, max_length=1000)


class MailMergeSubmitResponse(BaseModel):
    batch_id: UUID
    batch_code: str
    status: MailMergeBatchStatus
    queued_items: int
    job_id: UUID
    celery_task_id: str


class MailMergeCancelRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str = Field(..., min_length=3, max_length=1000)


class MailMergeCancelResponse(BaseModel):
    batch_id: UUID
    batch_code: str
    status: MailMergeBatchStatus
    soft_deleted_draft_cases: int = 0
    message: str