import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin


class VendorCategory(str, enum.Enum):
    PRIVATE_COURIER = "PRIVATE_COURIER"
    INDIA_POST_AGGREGATOR = "INDIA_POST_AGGREGATOR"
    HYPERLOCAL_RUNNER = "HYPERLOCAL_RUNNER"
    HYBRID_PRINT_POST = "HYBRID_PRINT_POST"


class VendorConstitution(str, enum.Enum):
    PVT_LTD = "PVT_LTD"
    LLP = "LLP"
    PARTNERSHIP = "PARTNERSHIP"
    PROPRIETORSHIP = "PROPRIETORSHIP"


class VendorIngestionMode(str, enum.Enum):
    REST_API = "REST_API"
    SFTP = "SFTP"
    VENDOR_PORTAL = "VENDOR_PORTAL"


class VendorStatus(str, enum.Enum):
    PENDING_REVIEW = "PENDING_REVIEW"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    REJECTED = "REJECTED"


class VendorDocumentType(str, enum.Enum):
    PAN_CARD = "PAN_CARD"
    GST_CERT = "GST_CERT"
    CANCELLED_CHEQUE = "CANCELLED_CHEQUE"
    COI_DEED = "COI_DEED"
    NDA_DPA = "NDA_DPA"
    SAMPLE_POD = "SAMPLE_POD"
    RATE_CARD_SLA = "RATE_CARD_SLA"
    ISO_SOC_CERT = "ISO_SOC_CERT"


class CourierProviderType(str, enum.Enum):
    MANUAL_VENDOR = "MANUAL_VENDOR"
    SHIPROCKET = "SHIPROCKET"


class CourierServiceMode(str, enum.Enum):
    PRIVATE = "PRIVATE"
    SPEED_POST = "SPEED_POST"
    RPAD = "RPAD"


class CourierDispatchStatus(str, enum.Enum):
    ASSIGNED = "ASSIGNED"
    MANIFESTED = "MANIFESTED"
    IN_TRANSIT = "IN_TRANSIT"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    REFUSED = "REFUSED"
    DOOR_LOCKED = "DOOR_LOCKED"
    RTO_INITIATED = "RTO_INITIATED"
    RTO_DELIVERED = "RTO_DELIVERED"


class CourierVendor(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Onboarded physical legal-notice courier vendor (Sections 1–8 of onboarding form)."""

    __tablename__ = "courier_vendors"

    # Section 1: Internal Classification
    vendor_code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=VendorStatus.PENDING_REVIEW.value,
        server_default=VendorStatus.PENDING_REVIEW.value,
    )
    compliance_approver_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    next_audit_date: Mapped[datetime | None] = mapped_column(Date, nullable=True)

    # Section 2: Entity & Contact Details
    legal_entity_name: Mapped[str] = mapped_column(String(200), nullable=False)
    brand_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    constitution: Mapped[str] = mapped_column(String(24), nullable=False)
    registered_address: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    dispatch_hub_address: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    account_manager: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    escalation_contact: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    dpo_contact: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Section 3: Dispatch, Tracking & Evidentiary Capabilities
    pin_coverage: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    tat_config: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    max_delivery_attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=3, server_default="3"
    )
    supported_ndr_codes: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    pod_capabilities: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )

    # Section 4: API & ODR System Integration Readiness
    ingestion_mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=VendorIngestionMode.VENDOR_PORTAL.value,
        server_default=VendorIngestionMode.VENDOR_PORTAL.value,
    )
    supports_case_id_binding: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    webhook_events: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    auto_pod_push_24h: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Section 5: Data Security, Confidentiality & KYC (India)
    pan_number: Mapped[str | None] = mapped_column(String(16), nullable=True)
    gstin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    udyam_number: Mapped[str | None] = mapped_column(String(32), nullable=True)
    dpdp_encrypted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    data_retention_days: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=30, server_default="30"
    )
    iso_soc_certified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Section 6: Commercials & Banking Details
    rate_card: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    billing_cycle: Mapped[str] = mapped_column(
        String(48),
        nullable=False,
        default="MONTHLY_CONSOLIDATED",
        server_default="MONTHLY_CONSOLIDATED",
    )
    bank_details: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )

    # Section 8 & 3 Critical Pre-Go-Live Verification Gates
    verified_evidentiary_validity: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    verified_case_id_binding: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    verified_nda_data_purge: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    declaration_accepted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    signatory_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    signatory_designation: Mapped[str | None] = mapped_column(String(120), nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    documents: Mapped[list["VendorDocument"]] = relationship(
        back_populates="vendor",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            "category IN ('PRIVATE_COURIER','INDIA_POST_AGGREGATOR',"
            "'HYPERLOCAL_RUNNER','HYBRID_PRINT_POST')",
            name="valid_category",
        ),
        CheckConstraint(
            "constitution IN ('PVT_LTD','LLP','PARTNERSHIP','PROPRIETORSHIP')",
            name="valid_constitution",
        ),
        CheckConstraint(
            "status IN ('PENDING_REVIEW','ACTIVE','SUSPENDED','REJECTED')",
            name="valid_status",
        ),
        CheckConstraint(
            "ingestion_mode IN ('REST_API','SFTP','VENDOR_PORTAL')",
            name="valid_ingestion_mode",
        ),
        CheckConstraint("max_delivery_attempts IN (2, 3)", name="valid_max_attempts"),
        CheckConstraint("data_retention_days BETWEEN 7 AND 365", name="valid_retention_days"),
        Index("ix_courier_vendors_status_category", "status", "category"),
        Index(
            "uq_courier_vendors_pan_active",
            text("upper(pan_number)"),
            unique=True,
            postgresql_where=text("pan_number IS NOT NULL AND status != 'REJECTED'"),
        ),
        Index(
            "uq_courier_vendors_gstin_active",
            text("upper(gstin)"),
            unique=True,
            postgresql_where=text("gstin IS NOT NULL AND status != 'REJECTED'"),
        ),
    )


class VendorDocument(Base, UUIDPrimaryKeyMixin):
    """Mandatory KYC, NDA/DPA, Sample POD, and SLA documents uploaded for onboarding."""

    __tablename__ = "vendor_documents"

    vendor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("courier_vendors.id", ondelete="CASCADE"),
        nullable=False,
    )
    doc_type: Mapped[str] = mapped_column(String(32), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cloudinary_public_id: Mapped[str] = mapped_column(String(255), nullable=False)
    secure_url: Mapped[str] = mapped_column(Text, nullable=False)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    verified_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    vendor: Mapped["CourierVendor"] = relationship(back_populates="documents")

    __table_args__ = (
        CheckConstraint(
            "doc_type IN ('PAN_CARD','GST_CERT','CANCELLED_CHEQUE','COI_DEED',"
            "'NDA_DPA','SAMPLE_POD','RATE_CARD_SLA','ISO_SOC_CERT')",
            name="valid_doc_type",
        ),
        CheckConstraint("file_size_bytes >= 0", name="non_negative_size"),
        CheckConstraint("char_length(sha256_hash) = 64", name="sha256_len"),
        Index("ix_vendor_documents_vendor_type", "vendor_id", "doc_type"),
    )


class CourierDispatch(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Physical courier dispatch record bound to a Notice, Case ID, and optional Vendor."""

    __tablename__ = "courier_dispatches"

    notice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notices.id", ondelete="CASCADE"),
        nullable=False,
    )
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cases.id", ondelete="CASCADE"),
        nullable=False,
    )
    stage_no: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2, server_default="2")
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("courier_vendors.id", ondelete="RESTRICT"),
        nullable=True,
    )
    provider_type: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=CourierProviderType.MANUAL_VENDOR.value,
        server_default=CourierProviderType.MANUAL_VENDOR.value,
    )
    service_mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=CourierServiceMode.PRIVATE.value,
        server_default=CourierServiceMode.PRIVATE.value,
    )

    # Case ID <-> AWB Binding
    reference_number: Mapped[str] = mapped_column(String(64), nullable=False)
    loan_id_snapshot: Mapped[str | None] = mapped_column(String(100), nullable=True)
    awb_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    notice_doc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_documents.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Minimal recipient snapshot (masked in vendor portal once purge_due_at passes)
    recipient_name_snapshot: Mapped[str] = mapped_column(String(160), nullable=False)
    recipient_phone_snapshot: Mapped[str | None] = mapped_column(String(32), nullable=True)
    recipient_address_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )

    # Tracking & POD
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=CourierDispatchStatus.ASSIGNED.value,
        server_default=CourierDispatchStatus.ASSIGNED.value,
    )
    attempt_count: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    ndr_reason_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pod_vault_doc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("case_documents.id", ondelete="SET NULL"),
        nullable=True,
    )
    pod_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    assigned_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purge_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    tracking_events: Mapped[list["CourierTrackingEvent"]] = relationship(
        back_populates="dispatch",
        cascade="all, delete-orphan",
        order_by="CourierTrackingEvent.occurred_at.asc()",
    )

    __table_args__ = (
        CheckConstraint("stage_no BETWEEN 1 AND 11", name="stage_range"),
        CheckConstraint(
            "provider_type IN ('MANUAL_VENDOR','SHIPROCKET')",
            name="valid_provider_type",
        ),
        CheckConstraint(
            "service_mode IN ('PRIVATE','SPEED_POST','RPAD')",
            name="valid_service_mode",
        ),
        CheckConstraint(
            "status IN ('ASSIGNED','MANIFESTED','IN_TRANSIT','OUT_FOR_DELIVERY',"
            "'DELIVERED','REFUSED','DOOR_LOCKED','RTO_INITIATED','RTO_DELIVERED')",
            name="valid_status",
        ),
        CheckConstraint("attempt_count >= 0", name="non_negative_attempts"),
        UniqueConstraint("notice_id", "reference_number", name="notice_reference"),
        Index("ix_courier_dispatches_case_stage", "case_id", "stage_no"),
        Index("ix_courier_dispatches_vendor_status", "vendor_id", "status"),
        Index("ix_courier_dispatches_awb", "awb_number"),
        Index("ix_courier_dispatches_reference", "reference_number"),
    )


class CourierTrackingEvent(Base, UUIDPrimaryKeyMixin):
    """Append-only courier milestone log for court-admissible CSV/PDF tracking exports."""

    __tablename__ = "courier_tracking_events"

    dispatch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("courier_dispatches.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    location: Mapped[str | None] = mapped_column(String(200), nullable=True)
    remarks: Mapped[str | None] = mapped_column(Text, nullable=True)
    ndr_reason_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gps_coords: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    recorded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    dispatch: Mapped["CourierDispatch"] = relationship(back_populates="tracking_events")

    __table_args__ = (
        CheckConstraint(
            "status IN ('ASSIGNED','MANIFESTED','IN_TRANSIT','OUT_FOR_DELIVERY',"
            "'DELIVERED','REFUSED','DOOR_LOCKED','RTO_INITIATED','RTO_DELIVERED')",
            name="valid_status",
        ),
        Index(
            "ix_courier_tracking_events_dispatch_occurred",
            "dispatch_id",
            "occurred_at",
        ),
    )