import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ArbitratorAssignmentStatus(str, enum.Enum):
    INVITED = "INVITED"
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    RECUSED = "RECUSED"
    REMOVED = "REMOVED"


class ArbitratorAssignment(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Tracks arbitrator invitation, acceptance, recusal, and Vault unlock state."""

    __tablename__ = "arbitrator_assignments"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    arbitrator_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    expertise_matched: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[ArbitratorAssignmentStatus] = mapped_column(
        Enum(ArbitratorAssignmentStatus, name="arbitrator_assignment_status"),
        nullable=False,
        default=ArbitratorAssignmentStatus.INVITED,
        server_default=ArbitratorAssignmentStatus.INVITED.value,
    )
    vault_unlocked: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    invited_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_arbitrator_assignments_active_case",
            "case_id",
            unique=True,
            postgresql_where=text("status IN ('INVITED','ACCEPTED')"),
        ),
        Index("ix_arbitrator_assignments_user_status", "arbitrator_user_id", "status"),
    )


class NeutralityDeclaration(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Immutable Section 12(1) independence & impartiality disclosure record."""

    __tablename__ = "neutrality_declarations"

    assignment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("arbitrator_assignments.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    declaration_doc_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    cloudinary_public_id: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    disclosure_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    disclosed_to_claimant_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    disclosed_to_respondent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    signed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        CheckConstraint("char_length(sha256_hash) = 64", name="ck_neutrality_sha256_len"),
    )