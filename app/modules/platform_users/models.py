import uuid
from enum import Enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ClientOrgType(str, Enum):
    NBFC = "NBFC"
    BANK = "BANK"
    MSME = "MSME"
    FINTECH = "FINTECH"
    CORPORATE = "CORPORATE"
    OTHER = "OTHER"


class EmpanelmentStatus(str, Enum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    SUSPENDED = "SUSPENDED"
    PENDING = "PENDING"


class ClientOrg(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Institutional claimant organization (NBFC, Bank, MSME, Fintech, Corporate)."""

    __tablename__ = "client_orgs"

    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    org_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=ClientOrgType.NBFC.value,
        server_default=ClientOrgType.NBFC.value,
    )

    gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    pan: Mapped[str | None] = mapped_column(String(10), nullable=True)
    cin: Mapped[str | None] = mapped_column(String(21), nullable=True)

    registered_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    pincode: Mapped[str | None] = mapped_column(String(10), nullable=True)

    primary_contact_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    primary_contact_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    primary_contact_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)

    serial_prefix: Mapped[str | None] = mapped_column(String(24), nullable=True)
    mis_recipient_emails: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        index=True,
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )

    __table_args__ = (
        CheckConstraint(
            "org_type IN ('NBFC','BANK','MSME','FINTECH','CORPORATE','OTHER')",
            name="valid_org_type",
        ),
        Index("uq_client_orgs_code_upper", text("upper(code)"), unique=True),
        Index(
            "uq_client_orgs_gstin_upper",
            text("upper(gstin)"),
            unique=True,
            postgresql_where=text("gstin IS NOT NULL"),
        ),
    )


class ArbitratorProfile(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Empanelled neutral profile attached 1:1 to an ARBITRATOR user."""

    __tablename__ = "arbitrator_profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    expertise_tags: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    qualification: Mapped[str | None] = mapped_column(String(160), nullable=True)
    bar_council_no: Mapped[str | None] = mapped_column(String(80), nullable=True)
    years_experience: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)

    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    languages: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: ["English"],
        server_default=text("""'["English"]'::jsonb"""),
    )
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)

    empanelment_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=EmpanelmentStatus.ACTIVE.value,
        server_default=EmpanelmentStatus.ACTIVE.value,
    )
    max_active_cases: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=30,
        server_default="30",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    __table_args__ = (
        CheckConstraint(
            "empanelment_status IN ('ACTIVE','INACTIVE','SUSPENDED','PENDING')",
            name="valid_empanelment_status",
        ),
        CheckConstraint("max_active_cases >= 1", name="positive_max_active_cases"),
        CheckConstraint(
            "years_experience IS NULL OR years_experience >= 0",
            name="non_negative_years_experience",
        ),
        Index(
            "ix_arbitrator_profiles_expertise_tags",
            "expertise_tags",
            postgresql_using="gin",
        ),
        Index(
            "ix_arbitrator_profiles_status_active",
            "empanelment_status",
            "is_active",
        ),
    )