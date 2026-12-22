import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import (
    BigInteger,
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


class CaseImportBatchStatus(str, Enum):
    PARSING = "PARSING"
    VALIDATED = "VALIDATED"
    HAS_ERRORS = "HAS_ERRORS"
    CONFIRMING = "CONFIRMING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    ARCHIVED = "ARCHIVED"


class CaseImportRowStatus(str, Enum):
    PENDING = "PENDING"
    VALID = "VALID"
    INVALID = "INVALID"
    IMPORTED = "IMPORTED"
    SKIPPED = "SKIPPED"


class BulkZipArtifactStatus(str, Enum):
    MATCHED = "MATCHED"
    UNMATCHED = "UNMATCHED"
    REJECTED = "REJECTED"
    UPLOADED = "UPLOADED"
    FAILED = "FAILED"


class CaseImportBatch(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Tracks an uploaded Excel/CSV bulk import batch and its async worker progress."""

    __tablename__ = "case_import_batches"

    batch_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    client_org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("client_orgs.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    uploaded_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_format: Mapped[str] = mapped_column(String(16), nullable=False)
    storage_public_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    storage_url: Mapped[str | None] = mapped_column(Text, nullable=True)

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

    rows: Mapped[list["CaseImportRow"]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
    )
    zip_artifacts: Mapped[list["BulkZipArtifact"]] = relationship(
        back_populates="batch",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("file_format IN ('XLSX','CSV')", name="valid_file_format"),
        CheckConstraint(
            "status IN ('PARSING','VALIDATED','HAS_ERRORS','CONFIRMING',"
            "'COMPLETED','PARTIAL','FAILED','ARCHIVED')",
            name="valid_status",
        ),
        CheckConstraint(
            "total_rows >= 0 AND valid_rows >= 0 AND invalid_rows >= 0 AND created_cases_count >= 0",
            name="non_negative_batch_counts",
        ),
        Index("ix_case_import_batches_status_created", "status", text("created_at DESC")),
    )


class CaseImportRow(Base, UUIDPrimaryKeyMixin):
    """Staging row for inline error inspection, correction, revalidation, and chunked import."""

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
        CheckConstraint("row_number >= 1", name="positive_row_number"),
        UniqueConstraint("batch_id", "row_number", name="uq_import_rows_batch_row"),
        Index("ix_import_rows_batch_status", "batch_id", "validation_status"),
    )


class BulkZipArtifact(Base, UUIDPrimaryKeyMixin):
    """Records Loan_ID matching, SHA-256 checksum, and Cloudinary sync per ZIP entry."""

    __tablename__ = "bulk_zip_artifacts"

    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    entry_name: Mapped[str] = mapped_column(String(512), nullable=False)
    matched_loan_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    matched_case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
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
        CheckConstraint("bytes_size >= 0", name="non_negative_bytes_size"),
        Index("ix_zip_artifacts_batch_status", "batch_id", "status"),
    )