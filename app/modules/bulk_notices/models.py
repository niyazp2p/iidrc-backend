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


class BulkNoticeSplitMode(str, Enum):
    FIXED_ANCHOR_VERIFIED = "FIXED_ANCHOR_VERIFIED"
    DYNAMIC_ANCHOR = "DYNAMIC_ANCHOR"


class BulkNoticeBatchStatus(str, Enum):
    UPLOADED = "UPLOADED"
    SPLITTING = "SPLITTING"
    READY_TO_DISPATCH = "READY_TO_DISPATCH"
    HAS_ISSUES = "HAS_ISSUES"
    DISPATCHING = "DISPATCHING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


class BulkNoticeMatchStatus(str, Enum):
    READY = "READY"
    CASE_NOT_CREATED = "CASE_NOT_CREATED"
    UNMATCHED_ORPHAN = "UNMATCHED_ORPHAN"
    NAME_MISMATCH = "NAME_MISMATCH"
    PAGE_BLEED = "PAGE_BLEED"
    DUPLICATE_IN_PDF = "DUPLICATE_IN_PDF"
    WRONG_STAGE = "WRONG_STAGE"
    CASE_PAUSED_OR_CLOSED = "CASE_PAUSED_OR_CLOSED"
    VAULT_LOCKED = "VAULT_LOCKED"
    ALREADY_SENT = "ALREADY_SENT"
    NO_CONTACTS = "NO_CONTACTS"
    NEEDS_MANUAL_REVIEW = "NEEDS_MANUAL_REVIEW"
    SKIPPED = "SKIPPED"


class BulkNoticeDispatchStatus(str, Enum):
    PENDING = "PENDING"
    DISPATCHED = "DISPATCHED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class BulkNoticeBatch(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Master mail-merge PDF batch for stage-agnostic split, verify, and multi-channel dispatch."""

    __tablename__ = "bulk_notice_batches"

    batch_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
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

    stage_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    doc_type: Mapped[str] = mapped_column(String(48), nullable=False)

    master_file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    master_storage_public_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    master_staging_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    master_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    total_pages: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    master_purged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    split_mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=BulkNoticeSplitMode.FIXED_ANCHOR_VERIFIED.value,
        server_default=BulkNoticeSplitMode.FIXED_ANCHOR_VERIFIED.value,
    )
    pages_per_doc: Mapped[int | None] = mapped_column(Integer, nullable=True)
    id_regex: Mapped[str | None] = mapped_column(String(255), nullable=True)

    template_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subject_header: Mapped[str | None] = mapped_column(String(255), nullable=True)
    body_preview: Mapped[str | None] = mapped_column(Text, nullable=True)
    channels: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    courier_config: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=BulkNoticeBatchStatus.UPLOADED.value,
        server_default=BulkNoticeBatchStatus.UPLOADED.value,
    )
    total_slices: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    ready_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    issue_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    not_created_count: Mapped[int] = mapped_column(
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
    confirmed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    items: Mapped[list["BulkNoticeItem"]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        order_by="BulkNoticeItem.slice_index.asc()",
    )

    __table_args__ = (
        CheckConstraint("stage_no BETWEEN 2 AND 11", name="ck_bulk_notice_batches_stage_range"),
        CheckConstraint(
            "char_length(master_sha256) = 64",
            name="ck_bulk_notice_batches_master_sha256_len",
        ),
        CheckConstraint(
            "split_mode IN ('FIXED_ANCHOR_VERIFIED','DYNAMIC_ANCHOR')",
            name="ck_bulk_notice_batches_valid_split_mode",
        ),
        CheckConstraint(
            "pages_per_doc IS NULL OR pages_per_doc >= 1",
            name="ck_bulk_notice_batches_valid_pages_per_doc",
        ),
        CheckConstraint(
            "status IN ('UPLOADED','SPLITTING','READY_TO_DISPATCH','HAS_ISSUES',"
            "'DISPATCHING','COMPLETED','PARTIAL','FAILED')",
            name="ck_bulk_notice_batches_valid_status",
        ),
        CheckConstraint(
            "total_pages >= 0 AND total_slices >= 0 AND ready_count >= 0 "
            "AND issue_count >= 0 AND not_created_count >= 0 AND skipped_count >= 0 "
            "AND dispatched_count >= 0 AND failed_count >= 0",
            name="ck_bulk_notice_batches_non_negative_counts",
        ),
        Index(
            "ix_bulk_notice_batches_status_created",
            "status",
            text("created_at DESC"),
        ),
        Index("ix_bulk_notice_batches_org_stage", "claimant_org_id", "stage_no"),
        Index("ix_bulk_notice_batches_folder_id", "folder_id"),
        Index("ix_bulk_notice_batches_job_id", "job_id"),
    )


class BulkNoticeItem(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One verified PDF slice extracted from a bulk_notice_batches master PDF."""

    __tablename__ = "bulk_notice_items"

    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bulk_notice_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    slice_index: Mapped[int] = mapped_column(Integer, nullable=False)
    page_start: Mapped[int] = mapped_column(Integer, nullable=False)
    page_end: Mapped[int] = mapped_column(Integer, nullable=False)

    extracted_loan_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    extracted_case_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extracted_text_snippet: Mapped[str | None] = mapped_column(String(300), nullable=True)

    matched_case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="SET NULL"),
        nullable=True,
    )
    staged_import_row_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_rows.id", ondelete="SET NULL"),
        nullable=True,
    )

    slice_storage_public_id: Mapped[str] = mapped_column(String(255), nullable=False)
    slice_secure_url: Mapped[str] = mapped_column(Text, nullable=False)
    slice_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    slice_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)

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
    dispatch_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=BulkNoticeDispatchStatus.PENDING.value,
        server_default=BulkNoticeDispatchStatus.PENDING.value,
    )

    match_status: Mapped[str] = mapped_column(String(28), nullable=False)
    warnings: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    is_skipped: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    manual_override_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    overridden_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    overridden_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    batch: Mapped["BulkNoticeBatch"] = relationship(back_populates="items")

    __table_args__ = (
        UniqueConstraint("batch_id", "slice_index", name="uq_bulk_notice_items_batch_slice"),
        CheckConstraint("slice_index >= 1", name="ck_bulk_notice_items_positive_slice_index"),
        CheckConstraint(
            "page_start >= 1 AND page_end >= page_start",
            name="ck_bulk_notice_items_valid_page_range",
        ),
        CheckConstraint(
            "char_length(slice_sha256) = 64",
            name="ck_bulk_notice_items_slice_sha256_len",
        ),
        CheckConstraint(
            "slice_bytes >= 0",
            name="ck_bulk_notice_items_non_negative_bytes",
        ),
        CheckConstraint(
            "dispatch_status IN ('PENDING','DISPATCHED','FAILED','SKIPPED')",
            name="ck_bulk_notice_items_valid_dispatch_status",
        ),
        CheckConstraint(
            "match_status IN ('READY','CASE_NOT_CREATED','UNMATCHED_ORPHAN',"
            "'NAME_MISMATCH','PAGE_BLEED','DUPLICATE_IN_PDF','WRONG_STAGE',"
            "'CASE_PAUSED_OR_CLOSED','VAULT_LOCKED','ALREADY_SENT','NO_CONTACTS',"
            "'NEEDS_MANUAL_REVIEW','SKIPPED')",
            name="ck_bulk_notice_items_valid_match_status",
        ),
        Index("ix_bulk_notice_items_batch_status", "batch_id", "match_status"),
        Index("ix_bulk_notice_items_batch_dispatch", "batch_id", "dispatch_status"),
        Index("ix_bulk_notice_items_extracted_loan", "extracted_loan_id"),
        Index("ix_bulk_notice_items_matched_case_id", "matched_case_id"),
        Index("ix_bulk_notice_items_staged_row_id", "staged_import_row_id"),
    )