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
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class StageStatus(str, enum.Enum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    OVERRIDDEN = "OVERRIDDEN"


class StageAction(str, enum.Enum):
    START = "START"
    COMPLETE = "COMPLETE"
    SKIP_STAGE_08 = "SKIP_STAGE_08"
    OVERRIDE = "OVERRIDE"


class CaseStageState(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Per-case state for Stages 01-11."""

    __tablename__ = "case_stage_states"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    stage_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    milestone_code: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[StageStatus] = mapped_column(
        Enum(StageStatus, name="case_stage_status"),
        nullable=False,
        default=StageStatus.PENDING,
        server_default=StageStatus.PENDING.value,
    )
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    skipped_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("case_id", "stage_no", name="uq_case_stage_states_case_stage"),
        CheckConstraint("stage_no BETWEEN 1 AND 11", name="ck_case_stage_states_stage_range"),
    )


class CaseStageTransition(Base, UUIDPrimaryKeyMixin):
    """Append-only workflow transition and Super Admin override log."""

    __tablename__ = "case_stage_transitions"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_stage: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    to_stage: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    action: Mapped[StageAction] = mapped_column(
        Enum(StageAction, name="case_stage_action"),
        nullable=False,
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    actor_staff_code_snapshot: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        CheckConstraint("to_stage BETWEEN 1 AND 11", name="ck_case_stage_transitions_to_stage"),
        Index("ix_case_stage_transitions_case_created", "case_id", text("created_at DESC")),
    )