import uuid
from datetime import datetime
from decimal import Decimal
from enum import Enum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class LeadStatus(str, Enum):
    NEW = "NEW"
    CONTACTED = "CONTACTED"
    CONVERTED = "CONVERTED"
    REJECTED = "REJECTED"


class Lead(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Public website inquiry (LD-2026-XXXX) eligible for conversion into a Case."""

    __tablename__ = "leads"

    lead_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    organization_name: Mapped[str | None] = mapped_column(String(200), nullable=True)

    dispute_category: Mapped[str] = mapped_column(String(80), nullable=False)
    claim_amount_estimate: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="WEBSITE",
        server_default="WEBSITE",
    )

    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=LeadStatus.NEW.value,
        server_default=LeadStatus.NEW.value,
    )
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    internal_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    assigned_to_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    converted_case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    converted_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    converted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('NEW','CONTACTED','CONVERTED','REJECTED')",
            name="valid_status",
        ),
        CheckConstraint(
            "claim_amount_estimate IS NULL OR claim_amount_estimate >= 0",
            name="non_negative_claim_amount_estimate",
        ),
        Index("ix_leads_status_created", "status", text("created_at DESC")),
    )