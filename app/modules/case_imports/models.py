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
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class CaseImportFileFormat(str, Enum):
    XLSX = "XLSX"
    CSV = "CSV"


class CaseImportSourceType(str, Enum):
    ORG_REQUEST = "ORG_REQUEST"
    ADMIN_DIRECT = "ADMIN_DIRECT"

class CaseImportIntakeMode(str, Enum):
    FULL_CASE = "FULL_CASE"
    MAIL_MERGE = "MAIL_MERGE"

class CaseImportBatchStatus(str, Enum):
    SUBMITTED = "SUBMITTED"
    PARSING = "PARSING"
    VALIDATED = "VALIDATED"
    HAS_ERRORS = "HAS_ERRORS"
    UNDER_REVIEW = "UNDER_REVIEW"
    READY_FOR_REVIEW = "READY_FOR_REVIEW"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    REJECTED = "REJECTED"
    CONFIRMING = "CONFIRMING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    ARCHIVED = "ARCHIVED"


class BatchZipStatus(str, Enum):
    NONE = "NONE"
    QUEUED = "QUEUED"
    MATCHING = "MATCHING"
    MATCHED = "MATCHED"
    FAILED = "FAILED"


class CaseImportRowStatus(str, Enum):
    PENDING = "PENDING"
    VALID = "VALID"
    INVALID = "INVALID"
    IMPORTED = "IMPORTED"
    SKIPPED = "SKIPPED"


class RowPdfMatchStatus(str, Enum):
    PENDING = "PENDING"
    MATCHED = "MATCHED"
    MISSING_PDF = "MISSING_PDF"
    MULTIPLE_PDFS = "MULTIPLE_PDFS"
    CONTENT_MISMATCH = "CONTENT_MISMATCH"


class BulkZipArtifactStatus(str, Enum):
    MATCHED = "MATCHED"
    UNMATCHED = "UNMATCHED"
    REJECTED = "REJECTED"
    UPLOADED = "UPLOADED"
    FAILED = "FAILED"


class BulkZipDocType(str, Enum):
    LOAN_AGREEMENT = "LOAN_AGREEMENT"
    SOA = "SOA"
    KYC = "KYC"
    OTHER = "OTHER"


class BulkFolderStatus(str, Enum):
    OPEN = "OPEN"
    ACTIVE = "ACTIVE"
    CLOSED = "CLOSED"
    ARCHIVED = "ARCHIVED"


class BulkCaseFolder(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Groups one organization's bulk batch(es) and created cases under one CM + Arbitrator."""

    __tablename__ = "bulk_case_folders"

    folder_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    client_org_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("client_orgs.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    created_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    assigned_case_manager_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    assigned_arbitrator_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=BulkFolderStatus.OPEN.value,
        server_default=BulkFolderStatus.OPEN.value,
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    batches: Mapped[list["CaseImportBatch"]] = relationship(back_populates="folder")

    __table_args__ = (
        CheckConstraint(
            "status IN ('OPEN','ACTIVE','CLOSED','ARCHIVED')",
            name="valid_folder_status",
        ),
        Index("ix_bulk_case_folders_org_status", "client_org_id", "status"),
    )


class CaseImportBatch(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Tracks an uploaded Excel/CSV + optional ZIP bulk intake batch and async progress."""

    __tablename__ = "case_import_batches"

    batch_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    client_org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("client_orgs.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bulk_case_folders.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    uploaded_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    assigned_case_manager_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    assigned_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    source_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=CaseImportSourceType.ADMIN_DIRECT.value,
        server_default=CaseImportSourceType.ADMIN_DIRECT.value,
    )
    intake_mode: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=CaseImportIntakeMode.FULL_CASE.value,
        server_default=CaseImportIntakeMode.FULL_CASE.value,
    )

    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_format: Mapped[str] = mapped_column(String(16), nullable=False)
    storage_public_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    storage_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    zip_file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    zip_storage_public_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    zip_storage_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    zip_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=BatchZipStatus.NONE.value,
        server_default=BatchZipStatus.NONE.value,
    )
    missing_pdf_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    orphan_pdf_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=CaseImportBatchStatus.PARSING.value,
        server_default=CaseImportBatchStatus.PARSING.value,
    )

    total_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    valid_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    invalid_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_cases_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    restore_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("background_jobs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    folder: Mapped["BulkCaseFolder | None"] = relationship(back_populates="batches")
    rows: Mapped[list["CaseImportRow"]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
    )
    zip_artifacts: Mapped[list["BulkZipArtifact"]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
    )
    messages: Mapped[list["CaseImportMessage"]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
        order_by="CaseImportMessage.created_at.asc()",
    )

    __table_args__ = (
        CheckConstraint("file_format IN ('XLSX','CSV')", name="valid_file_format"),
        CheckConstraint("source_type IN ('ORG_REQUEST','ADMIN_DIRECT')", name="valid_source_type"),
        CheckConstraint(
            "zip_status IN ('NONE','QUEUED','MATCHING','MATCHED','FAILED')",
            name="valid_zip_status",
        ),
        CheckConstraint(
            "status IN ('SUBMITTED','PARSING','VALIDATED','HAS_ERRORS','UNDER_REVIEW',"
            "'READY_FOR_REVIEW','CHANGES_REQUESTED','REJECTED','CONFIRMING','COMPLETED',"
            "'PARTIAL','FAILED','ARCHIVED')",
            name="valid_status",
        ),
        CheckConstraint(
            "total_rows >= 0 AND valid_rows >= 0 AND invalid_rows >= 0 "
            "AND created_cases_count >= 0 AND missing_pdf_count >= 0 AND orphan_pdf_count >= 0",
            name="non_negative_batch_counts",
        ),
        CheckConstraint(
            "intake_mode IN ('FULL_CASE','MAIL_MERGE')",
            name="valid_intake_mode",
        ),
        Index("ix_case_import_batches_status_created", "status", text("created_at DESC")),
        Index("ix_case_import_batches_source_status", "source_type", "status"),
    )


class CaseImportRow(Base, UUIDPrimaryKeyMixin):
    """Staging row for inline error inspection, PDF cross-checking, and chunked import."""

    __tablename__ = "case_import_rows"

    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)

    raw_data: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    normalized_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    validation_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=CaseImportRowStatus.PENDING.value,
        server_default=CaseImportRowStatus.PENDING.value,
    )
    errors: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )

    pdf_match_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=RowPdfMatchStatus.PENDING.value,
        server_default=RowPdfMatchStatus.PENDING.value,
    )
    matched_artifact_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    verification_warnings: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )

    corrected_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    corrected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    batch: Mapped["CaseImportBatch"] = relationship(back_populates="rows")

    __table_args__ = (
        CheckConstraint(
            "validation_status IN ('PENDING','VALID','INVALID','IMPORTED','SKIPPED')",
            name="valid_validation_status",
        ),
        CheckConstraint(
            "pdf_match_status IN ('PENDING','MATCHED','MISSING_PDF','MULTIPLE_PDFS','CONTENT_MISMATCH')",
            name="valid_pdf_match_status",
        ),
        CheckConstraint("row_number >= 1", name="positive_row_number"),
        CheckConstraint("matched_artifact_count >= 0", name="non_negative_matched_artifacts"),
        UniqueConstraint("batch_id", "row_number", name="uq_import_rows_batch_row"),
        Index("ix_import_rows_batch_status", "batch_id", "validation_status"),
        Index("ix_import_rows_batch_pdf_status", "batch_id", "pdf_match_status"),
    )


class BulkZipArtifact(Base, UUIDPrimaryKeyMixin):
    """Records Loan_ID matching (pre-confirm row & post-confirm case), SHA-256, and Vault link."""

    __tablename__ = "bulk_zip_artifacts"

    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    entry_name: Mapped[str] = mapped_column(String(512), nullable=False)
    relative_folder: Mapped[str | None] = mapped_column(String(255), nullable=True)
    matched_loan_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    matched_row_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_rows.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    matched_case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    vault_document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    detected_doc_type: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=BulkZipDocType.OTHER.value,
        server_default=BulkZipDocType.OTHER.value,
    )
    doc_type_label: Mapped[str | None] = mapped_column(String(100), nullable=True)
    pdf_text_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    sha256_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bytes_size: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    cloudinary_public_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cloudinary_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=BulkZipArtifactStatus.UNMATCHED.value,
        server_default=BulkZipArtifactStatus.UNMATCHED.value,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    batch: Mapped["CaseImportBatch"] = relationship(back_populates="zip_artifacts")

    __table_args__ = (
        CheckConstraint(
            "status IN ('MATCHED','UNMATCHED','REJECTED','UPLOADED','FAILED')",
            name="valid_artifact_status",
        ),
        CheckConstraint(
            "detected_doc_type IN ('LOAN_AGREEMENT','SOA','KYC','OTHER')",
            name="valid_detected_doc_type",
        ),
        CheckConstraint("bytes_size >= 0", name="non_negative_bytes_size"),
        Index("ix_zip_artifacts_batch_status", "batch_id", "status"),
    )


class CaseImportMessage(Base, UUIDPrimaryKeyMixin):
    """Threaded communication between an onboarded Org and IIDRC Staff on a bulk batch."""

    __tablename__ = "case_import_messages"

    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    sender_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    sender_role_snapshot: Mapped[str | None] = mapped_column(String(32), nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_internal: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    attachment_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    batch: Mapped["CaseImportBatch"] = relationship(back_populates="messages")

    __table_args__ = (
        Index("ix_case_import_messages_batch_created", "batch_id", "created_at"),
    )