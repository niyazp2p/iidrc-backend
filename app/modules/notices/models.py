import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class NoticeChannel(str, enum.Enum):
    EMAIL = "EMAIL"
    SMS = "SMS"
    WHATSAPP = "WHATSAPP"
    COURIER = "COURIER"


class NoticeDeliveryStatus(str, enum.Enum):
    QUEUED = "QUEUED"
    DEMO_DELIVERED = "DEMO_DELIVERED"
    SENT = "SENT"
    DELIVERED = "DELIVERED"
    OPENED = "OPENED"
    FAILED = "FAILED"


class Notice(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Dispatched legal or operational notice tied to a case and workflow stage."""

    __tablename__ = "notices"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    stage_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    template_code: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_header: Mapped[str] = mapped_column(String(255), nullable=False)
    body_preview: Mapped[str] = mapped_column(Text, nullable=False)
    channels: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    vault_document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_documents.id", ondelete="SET NULL"),
        nullable=True,
    )
    external_post_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    sent_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    __table_args__ = (
        CheckConstraint("stage_no BETWEEN 1 AND 11", name="ck_notices_stage_range"),
        Index("ix_notices_case_stage_created", "case_id", "stage_no", text("created_at DESC")),
        Index("ix_notices_vault_document_id", "vault_document_id"),
    )


class NoticeDelivery(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Per-channel, per-recipient delivery proof and provider tracking log."""

    __tablename__ = "notice_deliveries"

    notice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notices.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel: Mapped[NoticeChannel] = mapped_column(
        Enum(NoticeChannel, name="notice_channel"),
        nullable=False,
    )
    recipient_address: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_ref: Mapped[str | None] = mapped_column(String(180), nullable=True)
    status: Mapped[NoticeDeliveryStatus] = mapped_column(
        Enum(NoticeDeliveryStatus, name="notice_delivery_status"),
        nullable=False,
        default=NoticeDeliveryStatus.QUEUED,
        server_default=NoticeDeliveryStatus.QUEUED.value,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "notice_id",
            "channel",
            "recipient_address",
            name="uq_notice_deliveries_notice_channel_recipient",
        ),
        Index("ix_notice_deliveries_status", "status"),
    )