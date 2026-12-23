"""Add bulk case folders, import messages, Excel-vs-ZIP fields, and client_org_role.

Revision ID: 0007_bulk_folders_client_rbac
Revises: 0006_phase7_billing_mis
Create Date: 2026-12-23
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_bulk_folders_client_rbac"
down_revision: Union[str, None] = "0006_phase7_billing_mis"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. users.client_org_role
    op.add_column("users", sa.Column("client_org_role", sa.String(length=24), nullable=True))
    op.create_check_constraint(
        "ck_users_valid_client_org_role",
        "users",
        "client_org_role IS NULL OR client_org_role IN "
        "('CLIENT_ADMIN','CLIENT_OPERATOR','CLIENT_VIEWER')",
    )

    # 2. bulk_case_folders
    op.create_table(
        "bulk_case_folders",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("folder_code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("client_org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_by_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("assigned_case_manager_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("assigned_arbitrator_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="OPEN", nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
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
            "status IN ('OPEN','ACTIVE','CLOSED','ARCHIVED')",
            name="ck_bulk_case_folders_valid_folder_status",
        ),
        sa.ForeignKeyConstraint(
            ["client_org_id"], ["client_orgs.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["assigned_case_manager_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["assigned_arbitrator_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("folder_code"),
    )
    op.create_index(
        "ix_bulk_case_folders_client_org_id", "bulk_case_folders", ["client_org_id"]
    )
    op.create_index(
        "ix_bulk_case_folders_assigned_cm", "bulk_case_folders", ["assigned_case_manager_id"]
    )
    op.create_index(
        "ix_bulk_case_folders_assigned_arb", "bulk_case_folders", ["assigned_arbitrator_id"]
    )
    op.create_index(
        "ix_bulk_case_folders_org_status", "bulk_case_folders", ["client_org_id", "status"]
    )

    # 3. case_import_batches
    op.add_column(
        "case_import_batches",
        sa.Column("folder_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "case_import_batches",
        sa.Column(
            "source_type",
            sa.String(length=20),
            server_default="ADMIN_DIRECT",
            nullable=False,
        ),
    )
    op.add_column(
        "case_import_batches", sa.Column("zip_file_name", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "case_import_batches",
        sa.Column("zip_storage_public_id", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "case_import_batches", sa.Column("zip_storage_url", sa.Text(), nullable=True)
    )
    op.add_column(
        "case_import_batches",
        sa.Column("zip_status", sa.String(length=16), server_default="NONE", nullable=False),
    )
    op.add_column(
        "case_import_batches",
        sa.Column("missing_pdf_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "case_import_batches",
        sa.Column("orphan_pdf_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "case_import_batches",
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "case_import_batches",
        sa.Column("reviewed_by_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "case_import_batches",
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "case_import_batches", sa.Column("rejection_reason", sa.Text(), nullable=True)
    )
    op.create_foreign_key(
        "fk_case_import_batches_folder_id",
        "case_import_batches",
        "bulk_case_folders",
        ["folder_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_case_import_batches_reviewed_by_id",
        "case_import_batches",
        "users",
        ["reviewed_by_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_case_import_batches_folder_id", "case_import_batches", ["folder_id"])
    op.create_index(
        "ix_case_import_batches_source_status",
        "case_import_batches",
        ["source_type", "status"],
    )

    op.execute(
        "ALTER TABLE case_import_batches DROP CONSTRAINT IF EXISTS ck_case_import_batches_valid_status"
    )
    op.execute(
        "ALTER TABLE case_import_batches DROP CONSTRAINT IF EXISTS valid_status"
    )
    op.execute(
        "ALTER TABLE case_import_batches DROP CONSTRAINT IF EXISTS ck_case_import_batches_non_negative_batch_counts"
    )
    op.execute(
        "ALTER TABLE case_import_batches DROP CONSTRAINT IF EXISTS non_negative_batch_counts"
    )
    op.create_check_constraint(
        "ck_case_import_batches_valid_source_type",
        "case_import_batches",
        "source_type IN ('ORG_REQUEST','ADMIN_DIRECT')",
    )
    op.create_check_constraint(
        "ck_case_import_batches_valid_zip_status",
        "case_import_batches",
        "zip_status IN ('NONE','QUEUED','MATCHING','MATCHED','FAILED')",
    )
    op.create_check_constraint(
        "ck_case_import_batches_valid_status",
        "case_import_batches",
        "status IN ('SUBMITTED','PARSING','VALIDATED','HAS_ERRORS','UNDER_REVIEW',"
        "'CHANGES_REQUESTED','REJECTED','CONFIRMING','COMPLETED','PARTIAL',"
        "'FAILED','ARCHIVED')",
    )
    op.create_check_constraint(
        "ck_case_import_batches_non_negative_batch_counts",
        "case_import_batches",
        "total_rows >= 0 AND valid_rows >= 0 AND invalid_rows >= 0 "
        "AND created_cases_count >= 0 AND missing_pdf_count >= 0 AND orphan_pdf_count >= 0",
    )

    # 4. case_import_rows
    op.add_column(
        "case_import_rows",
        sa.Column(
            "pdf_match_status",
            sa.String(length=24),
            server_default="PENDING",
            nullable=False,
        ),
    )
    op.add_column(
        "case_import_rows",
        sa.Column("matched_artifact_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "case_import_rows",
        sa.Column(
            "verification_warnings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_case_import_rows_valid_pdf_match_status",
        "case_import_rows",
        "pdf_match_status IN ('PENDING','MATCHED','MISSING_PDF','MULTIPLE_PDFS','CONTENT_MISMATCH')",
    )
    op.create_check_constraint(
        "ck_case_import_rows_non_negative_matched_artifacts",
        "case_import_rows",
        "matched_artifact_count >= 0",
    )
    op.create_index(
        "ix_import_rows_batch_pdf_status",
        "case_import_rows",
        ["batch_id", "pdf_match_status"],
    )

    # 5. bulk_zip_artifacts
    op.add_column(
        "bulk_zip_artifacts",
        sa.Column("matched_row_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "bulk_zip_artifacts",
        sa.Column("vault_document_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "bulk_zip_artifacts",
        sa.Column(
            "detected_doc_type",
            sa.String(length=24),
            server_default="OTHER",
            nullable=False,
        ),
    )
    op.add_column(
        "bulk_zip_artifacts",
        sa.Column(
            "pdf_text_verified",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.create_foreign_key(
        "fk_bulk_zip_artifacts_matched_row_id",
        "bulk_zip_artifacts",
        "case_import_rows",
        ["matched_row_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_bulk_zip_artifacts_vault_document_id",
        "bulk_zip_artifacts",
        "case_documents",
        ["vault_document_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        "ck_bulk_zip_artifacts_valid_detected_doc_type",
        "bulk_zip_artifacts",
        "detected_doc_type IN ('LOAN_AGREEMENT','SOA','KYC','OTHER')",
    )
    op.create_index(
        "ix_bulk_zip_artifacts_matched_row_id", "bulk_zip_artifacts", ["matched_row_id"]
    )
    op.create_index(
        "ix_bulk_zip_artifacts_vault_document_id", "bulk_zip_artifacts", ["vault_document_id"]
    )

    # 6. case_import_messages
    op.create_table(
        "case_import_messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sender_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sender_role_snapshot", sa.String(length=32), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "is_internal", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("attachment_url", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["case_import_batches.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["sender_id"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_case_import_messages_batch_created",
        "case_import_messages",
        ["batch_id", "created_at"],
    )

    # 7. cases.bulk_folder_id + FK on existing import_batch_id
    op.add_column(
        "cases",
        sa.Column("bulk_folder_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_cases_bulk_folder_id",
        "cases",
        "bulk_case_folders",
        ["bulk_folder_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_cases_bulk_folder_id", "cases", ["bulk_folder_id"])
    op.create_foreign_key(
        "fk_cases_import_batch_id",
        "cases",
        "case_import_batches",
        ["import_batch_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_cases_import_batch_id", "cases", type_="foreignkey")
    op.drop_index("ix_cases_bulk_folder_id", table_name="cases")
    op.drop_constraint("fk_cases_bulk_folder_id", "cases", type_="foreignkey")
    op.drop_column("cases", "bulk_folder_id")

    op.drop_index("ix_case_import_messages_batch_created", table_name="case_import_messages")
    op.drop_table("case_import_messages")

    op.drop_index("ix_bulk_zip_artifacts_vault_document_id", table_name="bulk_zip_artifacts")
    op.drop_index("ix_bulk_zip_artifacts_matched_row_id", table_name="bulk_zip_artifacts")
    op.drop_constraint(
        "ck_bulk_zip_artifacts_valid_detected_doc_type", "bulk_zip_artifacts", type_="check"
    )
    op.drop_constraint(
        "fk_bulk_zip_artifacts_vault_document_id", "bulk_zip_artifacts", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_bulk_zip_artifacts_matched_row_id", "bulk_zip_artifacts", type_="foreignkey"
    )
    op.drop_column("bulk_zip_artifacts", "pdf_text_verified")
    op.drop_column("bulk_zip_artifacts", "detected_doc_type")
    op.drop_column("bulk_zip_artifacts", "vault_document_id")
    op.drop_column("bulk_zip_artifacts", "matched_row_id")

    op.drop_index("ix_import_rows_batch_pdf_status", table_name="case_import_rows")
    op.drop_constraint(
        "ck_case_import_rows_non_negative_matched_artifacts",
        "case_import_rows",
        type_="check",
    )
    op.drop_constraint(
        "ck_case_import_rows_valid_pdf_match_status", "case_import_rows", type_="check"
    )
    op.drop_column("case_import_rows", "verification_warnings")
    op.drop_column("case_import_rows", "matched_artifact_count")
    op.drop_column("case_import_rows", "pdf_match_status")

    op.drop_constraint(
        "ck_case_import_batches_non_negative_batch_counts",
        "case_import_batches",
        type_="check",
    )
    op.drop_constraint(
        "ck_case_import_batches_valid_status", "case_import_batches", type_="check"
    )
    op.drop_constraint(
        "ck_case_import_batches_valid_zip_status", "case_import_batches", type_="check"
    )
    op.drop_constraint(
        "ck_case_import_batches_valid_source_type", "case_import_batches", type_="check"
    )
    op.create_check_constraint(
        "ck_case_import_batches_valid_status",
        "case_import_batches",
        "status IN ('PARSING','VALIDATED','HAS_ERRORS','CONFIRMING',"
        "'COMPLETED','PARTIAL','FAILED','ARCHIVED')",
    )
    op.create_check_constraint(
        "ck_case_import_batches_non_negative_batch_counts",
        "case_import_batches",
        "total_rows >= 0 AND valid_rows >= 0 AND invalid_rows >= 0 AND created_cases_count >= 0",
    )
    op.drop_index("ix_case_import_batches_source_status", table_name="case_import_batches")
    op.drop_index("ix_case_import_batches_folder_id", table_name="case_import_batches")
    op.drop_constraint(
        "fk_case_import_batches_reviewed_by_id", "case_import_batches", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_case_import_batches_folder_id", "case_import_batches", type_="foreignkey"
    )
    for col in (
        "rejection_reason",
        "reviewed_at",
        "reviewed_by_id",
        "submitted_at",
        "orphan_pdf_count",
        "missing_pdf_count",
        "zip_status",
        "zip_storage_url",
        "zip_storage_public_id",
        "zip_file_name",
        "source_type",
        "folder_id",
    ):
        op.drop_column("case_import_batches", col)

    op.drop_index("ix_bulk_case_folders_org_status", table_name="bulk_case_folders")
    op.drop_index("ix_bulk_case_folders_assigned_arb", table_name="bulk_case_folders")
    op.drop_index("ix_bulk_case_folders_assigned_cm", table_name="bulk_case_folders")
    op.drop_index("ix_bulk_case_folders_client_org_id", table_name="bulk_case_folders")
    op.drop_table("bulk_case_folders")

    op.drop_constraint("ck_users_valid_client_org_role", "users", type_="check")
    op.drop_column("users", "client_org_role")