"""Add courier vendors, onboarding documents, physical dispatches, tracking, and COURIER channel.

Revision ID: 0009_vendors_and_courier_dispatch
Revises: 0008_bulk_request_cm_and_doc_labels
Create Date: 2026-12-26
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009_vendors_and_courier_dispatch"
down_revision: Union[str, None] = "0008_bulk_request_cm_and_doc_labels"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Expand PostgreSQL native enum notice_channel with COURIER
    op.execute("ALTER TYPE notice_channel ADD VALUE IF NOT EXISTS 'COURIER'")

    # 2. courier_vendors
    op.create_table(
        "courier_vendors",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("vendor_code", sa.String(length=32), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="PENDING_REVIEW",
            nullable=False,
        ),
        sa.Column("compliance_approver_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("next_audit_date", sa.Date(), nullable=True),
        sa.Column("legal_entity_name", sa.String(length=200), nullable=False),
        sa.Column("brand_name", sa.String(length=160), nullable=True),
        sa.Column("constitution", sa.String(length=24), nullable=False),
        sa.Column(
            "registered_address",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "dispatch_hub_address",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "account_manager",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "escalation_contact",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("dpo_contact", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "pin_coverage",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "tat_config",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "max_delivery_attempts", sa.SmallInteger(), server_default="3", nullable=False
        ),
        sa.Column(
            "supported_ndr_codes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "pod_capabilities",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "ingestion_mode",
            sa.String(length=24),
            server_default="VENDOR_PORTAL",
            nullable=False,
        ),
        sa.Column(
            "supports_case_id_binding",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "webhook_events",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "auto_pod_push_24h",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("pan_number", sa.String(length=16), nullable=True),
        sa.Column("gstin", sa.String(length=20), nullable=True),
        sa.Column("udyam_number", sa.String(length=32), nullable=True),
        sa.Column(
            "dpdp_encrypted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "data_retention_days", sa.SmallInteger(), server_default="30", nullable=False
        ),
        sa.Column(
            "iso_soc_certified",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "rate_card",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "billing_cycle",
            sa.String(length=48),
            server_default="MONTHLY_CONSOLIDATED",
            nullable=False,
        ),
        sa.Column(
            "bank_details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "verified_evidentiary_validity",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "verified_case_id_binding",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "verified_nda_data_purge",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "declaration_accepted",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("signatory_name", sa.String(length=160), nullable=True),
        sa.Column("signatory_designation", sa.String(length=120), nullable=True),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "category IN ('PRIVATE_COURIER','INDIA_POST_AGGREGATOR',"
            "'HYPERLOCAL_RUNNER','HYBRID_PRINT_POST')",
            name="valid_category",
        ),
        sa.CheckConstraint(
            "constitution IN ('PVT_LTD','LLP','PARTNERSHIP','PROPRIETORSHIP')",
            name="valid_constitution",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_REVIEW','ACTIVE','SUSPENDED','REJECTED')",
            name="valid_status",
        ),
        sa.CheckConstraint(
            "ingestion_mode IN ('REST_API','SFTP','VENDOR_PORTAL')",
            name="valid_ingestion_mode",
        ),
        sa.CheckConstraint("max_delivery_attempts IN (2, 3)", name="valid_max_attempts"),
        sa.CheckConstraint(
            "data_retention_days BETWEEN 7 AND 365", name="valid_retention_days"
        ),
        sa.ForeignKeyConstraint(
            ["compliance_approver_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("vendor_code"),
    )
    op.create_index(
        "ix_courier_vendors_status_category", "courier_vendors", ["status", "category"]
    )
    op.create_index(
        "uq_courier_vendors_pan_active",
        "courier_vendors",
        [sa.text("upper(pan_number)")],
        unique=True,
        postgresql_where=sa.text("pan_number IS NOT NULL AND status != 'REJECTED'"),
    )
    op.create_index(
        "uq_courier_vendors_gstin_active",
        "courier_vendors",
        [sa.text("upper(gstin)")],
        unique=True,
        postgresql_where=sa.text("gstin IS NOT NULL AND status != 'REJECTED'"),
    )

    # 3. Link users.vendor_id -> courier_vendors.id
    op.add_column(
        "users",
        sa.Column("vendor_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_users_vendor_id",
        "users",
        "courier_vendors",
        ["vendor_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_users_vendor_id", "users", ["vendor_id"])

    # 4. vendor_documents
    op.create_table(
        "vendor_documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("vendor_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("doc_type", sa.String(length=32), nullable=False),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("mime_type", sa.String(length=120), nullable=False),
        sa.Column(
            "file_size_bytes", sa.BigInteger(), server_default="0", nullable=False
        ),
        sa.Column("cloudinary_public_id", sa.String(length=255), nullable=False),
        sa.Column("secure_url", sa.Text(), nullable=False),
        sa.Column("sha256_hash", sa.String(length=64), nullable=False),
        sa.Column("uploaded_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("verified_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "doc_type IN ('PAN_CARD','GST_CERT','CANCELLED_CHEQUE','COI_DEED',"
            "'NDA_DPA','SAMPLE_POD','RATE_CARD_SLA','ISO_SOC_CERT')",
            name="valid_doc_type",
        ),
        sa.CheckConstraint("file_size_bytes >= 0", name="non_negative_size"),
        sa.CheckConstraint("char_length(sha256_hash) = 64", name="sha256_len"),
        sa.ForeignKeyConstraint(
            ["vendor_id"], ["courier_vendors.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["uploaded_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["verified_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_vendor_documents_vendor_type", "vendor_documents", ["vendor_id", "doc_type"]
    )

    # 5. courier_dispatches
    op.create_table(
        "courier_dispatches",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("notice_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("case_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("stage_no", sa.SmallInteger(), server_default="2", nullable=False),
        sa.Column("vendor_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "provider_type",
            sa.String(length=24),
            server_default="MANUAL_VENDOR",
            nullable=False,
        ),
        sa.Column(
            "service_mode",
            sa.String(length=24),
            server_default="PRIVATE",
            nullable=False,
        ),
        sa.Column("reference_number", sa.String(length=64), nullable=False),
        sa.Column("loan_id_snapshot", sa.String(length=100), nullable=True),
        sa.Column("awb_number", sa.String(length=100), nullable=True),
        sa.Column("notice_doc_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("recipient_name_snapshot", sa.String(length=160), nullable=False),
        sa.Column("recipient_phone_snapshot", sa.String(length=32), nullable=True),
        sa.Column(
            "recipient_address_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "status", sa.String(length=24), server_default="ASSIGNED", nullable=False
        ),
        sa.Column("attempt_count", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("ndr_reason_code", sa.String(length=32), nullable=True),
        sa.Column("pod_vault_doc_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("pod_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("assigned_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purge_due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("stage_no BETWEEN 1 AND 11", name="stage_range"),
        sa.CheckConstraint(
            "provider_type IN ('MANUAL_VENDOR','SHIPROCKET')",
            name="valid_provider_type",
        ),
        sa.CheckConstraint(
            "service_mode IN ('PRIVATE','SPEED_POST','RPAD')",
            name="valid_service_mode",
        ),
        sa.CheckConstraint(
            "status IN ('ASSIGNED','MANIFESTED','IN_TRANSIT','OUT_FOR_DELIVERY',"
            "'DELIVERED','REFUSED','DOOR_LOCKED','RTO_INITIATED','RTO_DELIVERED')",
            name="valid_status",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="non_negative_attempts"),
        sa.ForeignKeyConstraint(["notice_id"], ["notices.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["case_id"], ["cases.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["vendor_id"], ["courier_vendors.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["notice_doc_id"], ["case_documents.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["pod_vault_doc_id"], ["case_documents.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["assigned_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("notice_id", "reference_number", name="notice_reference"),
    )
    op.create_index(
        "ix_courier_dispatches_case_stage", "courier_dispatches", ["case_id", "stage_no"]
    )
    op.create_index(
        "ix_courier_dispatches_vendor_status",
        "courier_dispatches",
        ["vendor_id", "status"],
    )
    op.create_index("ix_courier_dispatches_awb", "courier_dispatches", ["awb_number"])
    op.create_index(
        "ix_courier_dispatches_reference", "courier_dispatches", ["reference_number"]
    )

    # 6. courier_tracking_events
    op.create_table(
        "courier_tracking_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("dispatch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("location", sa.String(length=200), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("ndr_reason_code", sa.String(length=32), nullable=True),
        sa.Column("gps_coords", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("recorded_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('ASSIGNED','MANIFESTED','IN_TRANSIT','OUT_FOR_DELIVERY',"
            "'DELIVERED','REFUSED','DOOR_LOCKED','RTO_INITIATED','RTO_DELIVERED')",
            name="valid_status",
        ),
        sa.ForeignKeyConstraint(
            ["dispatch_id"], ["courier_dispatches.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["recorded_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_courier_tracking_events_dispatch_occurred",
        "courier_tracking_events",
        ["dispatch_id", "occurred_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_courier_tracking_events_dispatch_occurred",
        table_name="courier_tracking_events",
    )
    op.drop_table("courier_tracking_events")

    op.drop_index("ix_courier_dispatches_reference", table_name="courier_dispatches")
    op.drop_index("ix_courier_dispatches_awb", table_name="courier_dispatches")
    op.drop_index("ix_courier_dispatches_vendor_status", table_name="courier_dispatches")
    op.drop_index("ix_courier_dispatches_case_stage", table_name="courier_dispatches")
    op.drop_table("courier_dispatches")

    op.drop_index("ix_vendor_documents_vendor_type", table_name="vendor_documents")
    op.drop_table("vendor_documents")

    op.drop_index("ix_users_vendor_id", table_name="users")
    op.drop_constraint("fk_users_vendor_id", "users", type_="foreignkey")
    op.drop_column("users", "vendor_id")

    op.drop_index("uq_courier_vendors_gstin_active", table_name="courier_vendors")
    op.drop_index("uq_courier_vendors_pan_active", table_name="courier_vendors")
    op.drop_index("ix_courier_vendors_status_category", table_name="courier_vendors")
    op.drop_table("courier_vendors")

    # Note: PostgreSQL does not support removing a single value from an existing enum
    # without recreating notice_channel; 'COURIER' is intentionally left in place.