import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class TemplateFlowType(str, Enum):
    ARBITRATION = "ARBITRATION"
    CONCILIATION = "CONCILIATION"
    MEDIATION = "MEDIATION"
    GENERIC = "GENERIC"


class MailMergeBatchStatus(str, Enum):
    DRAFT = "DRAFT"
    STAGING_CASES = "STAGING_CASES"
    READY_TO_TEST = "READY_TO_TEST"
    HAS_ISSUES = "HAS_ISSUES"
    READY_TO_SUBMIT = "READY_TO_SUBMIT"
    SUBMITTING = "SUBMITTING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class MailMergeItemStatus(str, Enum):
    PENDING = "PENDING"
    STAGED = "STAGED"
    ERROR = "ERROR"
    SKIPPED = "SKIPPED"


class MailMergeDispatchStatus(str, Enum):
    PENDING = "PENDING"
    DISPATCHED = "DISPATCHED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class NoticeTemplate(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Versioned master communication & PDF template for mail-merge dispatch."""

    __tablename__ = "notice_templates"

    template_code: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    name: Mapped[str] = mapped_column(String(180), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    flow_type: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=TemplateFlowType.GENERIC.value,
        server_default=TemplateFlowType.GENERIC.value,
    )
    stage_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    doc_type: Mapped[str] = mapped_column(String(48), nullable=False)

    # NULL = global IIDRC template; set = bank/NBFC-specific custom template
    claimant_org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("client_orgs.id", ondelete="RESTRICT"),
        nullable=True,
    )

    # Per-channel template specs: {"email": {...}, "pdf": {...}, "sms": {...}, "whatsapp": {...}}
    channel_configs: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    required_variables: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    # Maps canonical variable keys -> accepted Excel/legacy aliases
    variable_aliases: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )

    requires_pdf: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    __table_args__ = (
        UniqueConstraint(
            "template_code",
            "version",
            name="uq_notice_templates_code_version",
        ),
        CheckConstraint("version >= 1", name="ck_notice_templates_positive_version"),
        CheckConstraint("stage_no BETWEEN 1 AND 11", name="ck_notice_templates_stage_range"),
        CheckConstraint(
            "flow_type IN ('ARBITRATION','CONCILIATION','MEDIATION','GENERIC')",
            name="ck_notice_templates_valid_flow_type",
        ),
        Index("ix_notice_templates_stage_active", "stage_no", "is_active"),
        Index("ix_notice_templates_org_flow", "claimant_org_id", "flow_type"),
        Index("ix_notice_templates_code_active", "template_code", "is_active"),
    )


class MailMergeBatch(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Links an Excel CaseImportBatch to a template with DRAFT -> TEST -> SUBMIT gates."""

    __tablename__ = "mail_merge_batches"

    batch_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    import_batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_batches.id", ondelete="RESTRICT"),
        nullable=False,
    )
    claimant_org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("client_orgs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bulk_case_folders.id", ondelete="SET NULL"),
        nullable=True,
    )
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notice_templates.id", ondelete="RESTRICT"),
        nullable=False,
    )

    stage_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    doc_type: Mapped[str] = mapped_column(String(48), nullable=False)

    channels: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    courier_config: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Maps canonical template variable -> Excel column key or "const:<literal>"
    column_mapping: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    # Editable copy of template (Email/PDF editable in DRAFT; frozen on SUBMIT)
    template_snapshot: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )

    register_on_submit: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    require_test_before_submit: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    default_seat_of_arbitration: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="New Delhi",
        server_default="New Delhi",
    )
    default_language: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="English",
        server_default="English",
    )

    # Revision & QA test gate tracking
    draft_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    last_tested_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_tested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_test_summary: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=MailMergeBatchStatus.DRAFT.value,
        server_default=MailMergeBatchStatus.DRAFT.value,
    )
    total_items: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    staged_cases_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    valid_items_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    error_items_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    skipped_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    dispatched_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    failed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("background_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    submitted_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancelled_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    items: Mapped[list["MailMergeItem"]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        order_by="MailMergeItem.row_number.asc()",
    )

    __table_args__ = (
        CheckConstraint("stage_no BETWEEN 1 AND 11", name="ck_mail_merge_batches_stage_range"),
        CheckConstraint("draft_revision >= 1", name="ck_mail_merge_batches_draft_rev_pos"),
        CheckConstraint(
            "last_tested_revision IS NULL OR last_tested_revision >= 1",
            name="ck_mail_merge_batches_tested_rev_pos",
        ),
        CheckConstraint(
            "status IN ('DRAFT','STAGING_CASES','READY_TO_TEST','HAS_ISSUES',"
            "'READY_TO_SUBMIT','SUBMITTING','COMPLETED','PARTIAL','FAILED','CANCELLED')",
            name="ck_mail_merge_batches_valid_status",
        ),
        CheckConstraint(
            "total_items >= 0 AND staged_cases_count >= 0 AND valid_items_count >= 0 "
            "AND error_items_count >= 0 AND skipped_count >= 0 "
            "AND dispatched_count >= 0 AND failed_count >= 0",
            name="ck_mail_merge_batches_non_negative_counts",
        ),
        Index(
            "ix_mail_merge_batches_status_created",
            "status",
            text("created_at DESC"),
        ),
        Index("ix_mail_merge_batches_import_batch_id", "import_batch_id"),
        Index("ix_mail_merge_batches_org_stage", "claimant_org_id", "stage_no"),
        Index("ix_mail_merge_batches_folder_id", "folder_id"),
        Index("ix_mail_merge_batches_template_id", "template_id"),
        Index("ix_mail_merge_batches_job_id", "job_id"),
    )


class MailMergeItem(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One personalized row per Excel borrower inside a MailMergeBatch."""

    __tablename__ = "mail_merge_items"

    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mail_merge_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    import_row_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_rows.id", ondelete="CASCADE"),
        nullable=False,
    )
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)

    # Updated in place on Draft revisions to respect uq_cases_loan_id_active
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="SET NULL"),
        nullable=True,
    )
    vault_document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_documents.id", ondelete="SET NULL"),
        nullable=True,
    )
    notice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notices.id", ondelete="SET NULL"),
        nullable=True,
    )

    loan_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    borrower_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    recipient_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recipient_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Per-row manual edits (contacts/variable overrides) applied before SUBMIT
    row_overrides: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    resolved_vars: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )

    rendered_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    rendered_email_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    rendered_sms_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    rendered_whatsapp_params: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Generated ReportLab PDF metadata (promoted to Case Vault on SUBMIT)
    pdf_storage_public_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    pdf_secure_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    pdf_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pdf_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pdf_rendered_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)

    item_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=MailMergeItemStatus.PENDING.value,
        server_default=MailMergeItemStatus.PENDING.value,
    )
    dispatch_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=MailMergeDispatchStatus.PENDING.value,
        server_default=MailMergeDispatchStatus.PENDING.value,
    )
    validation_errors: Mapped[list[dict]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    warnings: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )

    is_skipped: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    test_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_tested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    batch: Mapped["MailMergeBatch"] = relationship(back_populates="items")

    __table_args__ = (
        UniqueConstraint(
            "batch_id",
            "import_row_id",
            name="uq_mail_merge_items_batch_row",
        ),
        CheckConstraint("row_number >= 1", name="ck_mail_merge_items_positive_row_number"),
        CheckConstraint(
            "pdf_sha256 IS NULL OR char_length(pdf_sha256) = 64",
            name="ck_mail_merge_items_pdf_sha256_len",
        ),
        CheckConstraint(
            "pdf_bytes IS NULL OR pdf_bytes >= 0",
            name="ck_mail_merge_items_non_negative_pdf_bytes",
        ),
        CheckConstraint("test_count >= 0", name="ck_mail_merge_items_non_negative_tests"),
        CheckConstraint(
            "item_status IN ('PENDING','STAGED','ERROR','SKIPPED')",
            name="ck_mail_merge_items_valid_item_status",
        ),
        CheckConstraint(
            "dispatch_status IN ('PENDING','DISPATCHED','FAILED','SKIPPED')",
            name="ck_mail_merge_items_valid_dispatch_status",
        ),
        Index("ix_mail_merge_items_batch_item_status", "batch_id", "item_status"),
        Index("ix_mail_merge_items_batch_dispatch_status", "batch_id", "dispatch_status"),
        Index("ix_mail_merge_items_loan_id", "loan_id"),
        Index("ix_mail_merge_items_case_id", "case_id"),
        Index("ix_mail_merge_items_import_row_id", "import_row_id"),
    )