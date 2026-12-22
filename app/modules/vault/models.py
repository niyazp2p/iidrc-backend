import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class DocumentVisibility(str, enum.Enum):
    INTERNAL_ONLY = "INTERNAL_ONLY"
    SHARED_WITH_PARTIES = "SHARED_WITH_PARTIES"


class ViewerPartySide(str, enum.Enum):
    STAFF = "STAFF"
    ARBITRATOR = "ARBITRATOR"
    CLAIMANT = "CLAIMANT"
    RESPONDENT = "RESPONDENT"


class VaultLockReason(str, enum.Enum):
    STAGE_11_FINAL_AWARD = "STAGE_11_FINAL_AWARD"
    CASE_ARCHIVED = "CASE_ARCHIVED"
    ADMIN_HOLD = "ADMIN_HOLD"


class CaseDocument(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """SHA-256-indexed digital evidence record in the Case Vault."""

    __tablename__ = "case_documents"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    stage_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    doc_type: Mapped[str] = mapped_column(String(48), nullable=False)
    visibility: Mapped[DocumentVisibility] = mapped_column(
        Enum(DocumentVisibility, name="document_visibility"),
        nullable=False,
        default=DocumentVisibility.SHARED_WITH_PARTIES,
        server_default=DocumentVisibility.SHARED_WITH_PARTIES.value,
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    parent_doc_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cloudinary_public_id: Mapped[str] = mapped_column(String(255), nullable=False)
    secure_url: Mapped[str] = mapped_column(Text, nullable=False)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_locked: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    __table_args__ = (
        CheckConstraint("stage_no BETWEEN 1 AND 11", name="ck_case_documents_stage_range"),
        CheckConstraint("file_size_bytes >= 0", name="ck_case_documents_non_negative_size"),
        CheckConstraint("char_length(sha256_hash) = 64", name="ck_case_documents_sha256_len"),
        Index("ix_case_documents_case_stage_vis", "case_id", "stage_no", "visibility"),
        Index("ix_case_documents_sha256", "sha256_hash"),
    )


class DocumentView(Base, UUIDPrimaryKeyMixin):
    """Tracks document previews to enforce the no-delete-once-viewed rule."""

    __tablename__ = "document_views"

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    viewer_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    viewer_role_snapshot: Mapped[str] = mapped_column(String(32), nullable=False)
    viewer_party_side: Mapped[ViewerPartySide] = mapped_column(
        Enum(ViewerPartySide, name="viewer_party_side"),
        nullable=False,
    )
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    viewed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        Index("ix_document_views_doc_viewed", "document_id", text("viewed_at DESC")),
        Index("ix_document_views_case_side", "case_id", "viewer_party_side"),
    )


class VaultLock(Base, UUIDPrimaryKeyMixin):
    """Permanent or administrative read-only lock on a case's Vault."""

    __tablename__ = "vault_locks"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    lock_reason: Mapped[VaultLockReason] = mapped_column(
        Enum(VaultLockReason, name="vault_lock_reason"),
        nullable=False,
    )
    locked_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    locked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )