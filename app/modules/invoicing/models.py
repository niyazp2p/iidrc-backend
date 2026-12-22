import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class InvoiceType(str, enum.Enum):
    INSTITUTIONAL_FEE = "INSTITUTIONAL_FEE"
    ARBITRATOR_FEE = "ARBITRATOR_FEE"


class InvoiceStatus(str, enum.Enum):
    PENDING = "PENDING"
    PAID = "PAID"
    OVERDUE = "OVERDUE"
    WAIVED = "WAIVED"


class InvoiceOverrideType(str, enum.Enum):
    CREDIT_WAIVER = "CREDIT_WAIVER"
    UNLOCK_STAGE = "UNLOCK_STAGE"
    PAYMENT_WEBHOOK = "PAYMENT_WEBHOOK"


class Invoice(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Institutional ODR or Arbitrator fee invoice with GST and optional Payment Lock."""

    __tablename__ = "invoices"

    invoice_no: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="SET NULL"),
        nullable=True,
    )
    client_org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("client_orgs.id", ondelete="SET NULL"),
        nullable=True,
    )
    invoice_type: Mapped[InvoiceType] = mapped_column(
        Enum(InvoiceType, name="invoice_type"),
        nullable=False,
    )
    trigger_stage: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    base_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    gst_rate: Mapped[Decimal] = mapped_column(
        Numeric(5, 2),
        nullable=False,
        default=Decimal("18.00"),
        server_default="18.00",
    )
    gst_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    status: Mapped[InvoiceStatus] = mapped_column(
        Enum(InvoiceStatus, name="invoice_status"),
        nullable=False,
        default=InvoiceStatus.PENDING,
        server_default=InvoiceStatus.PENDING.value,
    )
    payment_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    blocks_stage: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    __table_args__ = (
        CheckConstraint("base_amount >= 0", name="ck_invoices_base_amount_non_negative"),
        CheckConstraint("gst_rate >= 0", name="ck_invoices_gst_rate_non_negative"),
        CheckConstraint("gst_amount >= 0", name="ck_invoices_gst_amount_non_negative"),
        CheckConstraint("total_amount >= 0", name="ck_invoices_total_amount_non_negative"),
        CheckConstraint(
            "trigger_stage IS NULL OR (trigger_stage BETWEEN 1 AND 11)",
            name="ck_invoices_trigger_stage_range",
        ),
        Index("ix_invoices_client_status_due", "client_org_id", "status", "due_at"),
        Index("ix_invoices_case_status", "case_id", "status"),
    )


class InvoiceOverride(Base, UUIDPrimaryKeyMixin):
    """Append-only Super Admin billing credit, unlock, or payment confirmation log."""

    __tablename__ = "invoice_overrides"

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
    )
    override_type: Mapped[InvoiceOverrideType] = mapped_column(
        Enum(InvoiceOverrideType, name="invoice_override_type"),
        nullable=False,
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        Index("ix_invoice_overrides_invoice_created", "invoice_id", text("created_at DESC")),
    )