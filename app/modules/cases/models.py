import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from sqlalchemy import (
    Boolean,
    CHAR,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class CaseStatus(str, Enum):
    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    UNDER_REVIEW = "UNDER_REVIEW"
    RETURNED = "RETURNED"
    REJECTED = "REJECTED"
    REGISTERED = "REGISTERED"
    PAUSED = "PAUSED"
    WITHDRAWN = "WITHDRAWN"
    SETTLED = "SETTLED"
    CLOSED = "CLOSED"


class CaseClosureType(str, Enum):
    WITHDRAWN = "WITHDRAWN"
    SETTLED = "SETTLED"
    FINAL_AWARD = "FINAL_AWARD"


class PartyRole(str, Enum):
    CLAIMANT = "CLAIMANT"
    RESPONDENT = "RESPONDENT"
    CO_BORROWER = "CO_BORROWER"
    GUARANTOR = "GUARANTOR"
    CLAIMANT_COUNSEL = "CLAIMANT_COUNSEL"
    RESPONDENT_COUNSEL = "RESPONDENT_COUNSEL"


class AssignmentRole(str, Enum):
    PRIMARY = "PRIMARY"
    CO_MANAGER = "CO_MANAGER"


class Case(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "cases"

    case_no: Mapped[str | None] = mapped_column(String(32), nullable=True)
    client_serial_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    loan_id: Mapped[str | None] = mapped_column(String(100), nullable=True)

    claimant_org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("client_orgs.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    created_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # FK to case_import_batches.id will be attached in Phase 5
    import_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_import_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    bulk_folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bulk_case_folders.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Intentionally plain UUID (no FK) to avoid circular FK with leads.converted_case_id
    source_lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        index=True,
    )

    title: Mapped[str] = mapped_column(String(240), nullable=False)
    dispute_category: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    claim_amount: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    interest_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    currency: Mapped[str] = mapped_column(
        CHAR(3),
        nullable=False,
        default="INR",
        server_default="INR",
    )
    agreement_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    default_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    seat_of_arbitration: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="New Delhi",
        server_default="New Delhi",
    )
    language: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="English",
        server_default="English",
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=CaseStatus.DRAFT.value,
        server_default=CaseStatus.DRAFT.value,
    )
    current_stage: Mapped[int] = mapped_column(
        SmallInteger,
        nullable=False,
        default=0,
        server_default="0",
    )
    is_archived: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        index=True,
    )

    is_sla_paused: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pause_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    closure_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    closure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    is_deleted: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        index=True,
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    deleted_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    parties: Mapped[list["CaseParty"]] = relationship(
        back_populates="case",
        cascade="all, delete-orphan",
    )
    manager_assignments: Mapped[list["CaseManagerAssignment"]] = relationship(
        back_populates="case",
        cascade="all, delete-orphan",
    )
    status_history: Mapped[list["CaseStatusHistory"]] = relationship(
        back_populates="case",
        cascade="all, delete-orphan",
        order_by="CaseStatusHistory.created_at.desc()",
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('DRAFT','SUBMITTED','UNDER_REVIEW','RETURNED','REJECTED',"
            "'REGISTERED','PAUSED','WITHDRAWN','SETTLED','CLOSED')",
            name="valid_status",
        ),
        CheckConstraint(
            "closure_type IS NULL OR closure_type IN ('WITHDRAWN','SETTLED','FINAL_AWARD')",
            name="valid_closure_type",
        ),
        CheckConstraint("current_stage >= 0 AND current_stage <= 11", name="valid_stage"),
        CheckConstraint(
            "claim_amount IS NULL OR claim_amount >= 0",
            name="non_negative_claim_amount",
        ),
        CheckConstraint(
            "interest_rate IS NULL OR (interest_rate >= 0 AND interest_rate <= 100)",
            name="valid_interest_rate",
        ),
        Index(
            "uq_cases_case_no",
            "case_no",
            unique=True,
            postgresql_where=text("case_no IS NOT NULL"),
        ),
        Index(
            "uq_cases_org_client_serial",
            "claimant_org_id",
            "client_serial_no",
            unique=True,
            postgresql_where=text("claimant_org_id IS NOT NULL AND client_serial_no IS NOT NULL"),
        ),
        Index(
            "uq_cases_loan_id_active",
            text("upper(loan_id)"),
            unique=True,
            postgresql_where=text(
                "loan_id IS NOT NULL AND is_deleted = false "
                "AND status NOT IN ('REJECTED','WITHDRAWN')"
            ),
        ),
        Index("ix_cases_status_created_at", "status", text("created_at DESC")),
    )


class CaseParty(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "case_parties"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    party_role: Mapped[str] = mapped_column(String(32), nullable=False)
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_primary: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    # FK to case_documents.id will be attached in Phase 6
    vakalatnama_doc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )

    case: Mapped["Case"] = relationship(back_populates="parties")

    __table_args__ = (
        CheckConstraint(
            "party_role IN ('CLAIMANT','RESPONDENT','CO_BORROWER','GUARANTOR',"
            "'CLAIMANT_COUNSEL','RESPONDENT_COUNSEL')",
            name="valid_party_role",
        ),
        Index("ix_case_parties_case_role", "case_id", "party_role"),
    )


class CaseManagerAssignment(Base, UUIDPrimaryKeyMixin):
    """Chronological PRIMARY and CO_MANAGER assignments per case."""

    __tablename__ = "case_manager_assignments"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    case_manager_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    assignment_role: Mapped[str] = mapped_column(String(20), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    manager_staff_code_snapshot: Mapped[str | None] = mapped_column(String(32), nullable=True)

    assigned_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)

    unassigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unassigned_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    unassign_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    case: Mapped["Case"] = relationship(back_populates="manager_assignments")

    __table_args__ = (
        CheckConstraint(
            "assignment_role IN ('PRIMARY','CO_MANAGER')",
            name="valid_assignment_role",
        ),
        Index(
            "uq_case_assignments_one_primary",
            "case_id",
            unique=True,
            postgresql_where=text("assignment_role = 'PRIMARY' AND is_active = true"),
        ),
        Index(
            "uq_case_assignments_active_pair",
            "case_id",
            "case_manager_id",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
        Index("ix_case_assignments_manager_active", "case_manager_id", "is_active"),
    )


class CaseStatusHistory(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "case_status_history"

    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_status: Mapped[str] = mapped_column(String(24), nullable=False)
    changed_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    actor_staff_code_snapshot: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    case: Mapped["Case"] = relationship(back_populates="status_history")

    __table_args__ = (
        Index("ix_case_status_history_case_created", "case_id", text("created_at DESC")),
    )