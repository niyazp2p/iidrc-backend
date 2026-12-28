"""Add notices.vault_document_id and bulk notice PDF split/verify tables.

Revision ID: 0010_bulk_notice_pdf_batches
Revises: 0009_vendors_and_courier_dispatch
Create Date: 2026-12-28
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010_bulk_notice_pdf_batches"
down_revision: Union[str, None] = "0009_vendors_and_courier_dispatch"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Link notices directly to a CaseDocument PDF in the Vault
    op.add_column(
        "notices",
        sa.Column("vault_document_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_notices_vault_document_id",
        "notices",
        "case_documents",
        ["vault_document_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_notices_vault_document_id",
        "notices",
        ["vault_document_id"],
    )

    # 2. bulk_notice_batches
    op.create_table(
        "bulk_notice_batches",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("batch_code", sa.String(length=32), nullable=False),
        sa.Column("claimant_org_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("folder_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("stage_no", sa.SmallInteger(), nullable=False),
        sa.Column("doc_type", sa.String(length=48), nullable=False),
        sa.Column("master_file_name", sa.String(length=255), nullable=False),
        sa.Column("master_storage_public_id", sa.String(length=255), nullable=True),
        sa.Column("master_staging_path", sa.Text(), nullable=True),
        sa.Column("master_sha256", sa.String(length=64), nullable=False),
        sa.Column("total_pages", sa.Integer(), server_default="0", nullable=False),
        sa.Column("master_purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "split_mode",
            sa.String(length=24),
            server_default="FIXED_ANCHOR_VERIFIED",
            nullable=False,
        ),
        sa.Column("pages_per_doc", sa.Integer(), nullable=True),
        sa.Column("id_regex", sa.String(length=255), nullable=True),
        sa.Column("template_code", sa.String(length=64), nullable=True),
        sa.Column("subject_header", sa.String(length=255), nullable=True),
        sa.Column("body_preview", sa.Text(), nullable=True),
        sa.Column(
            "channels",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "courier_config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="UPLOADED",
            nullable=False,
        ),
        sa.Column("total_slices", sa.Integer(), server_default="0", nullable=False),
        sa.Column("ready_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("issue_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("not_created_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("skipped_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("dispatched_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("confirmed_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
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
            "stage_no BETWEEN 2 AND 11",
            name="ck_bulk_notice_batches_stage_range",
        ),
        sa.CheckConstraint(
            "char_length(master_sha256) = 64",
            name="ck_bulk_notice_batches_master_sha256_len",
        ),
        sa.CheckConstraint(
            "split_mode IN ('FIXED_ANCHOR_VERIFIED','DYNAMIC_ANCHOR')",
            name="ck_bulk_notice_batches_valid_split_mode",
        ),
        sa.CheckConstraint(
            "pages_per_doc IS NULL OR pages_per_doc >= 1",
            name="ck_bulk_notice_batches_valid_pages_per_doc",
        ),
        sa.CheckConstraint(
            "status IN ('UPLOADED','SPLITTING','READY_TO_DISPATCH','HAS_ISSUES',"
            "'DISPATCHING','COMPLETED','PARTIAL','FAILED')",
            name="ck_bulk_notice_batches_valid_status",
        ),
        sa.CheckConstraint(
            "total_pages >= 0 AND total_slices >= 0 AND ready_count >= 0 "
            "AND issue_count >= 0 AND not_created_count >= 0 AND skipped_count >= 0 "
            "AND dispatched_count >= 0 AND failed_count >= 0",
            name="ck_bulk_notice_batches_non_negative_counts",
        ),
        sa.ForeignKeyConstraint(
            ["claimant_org_id"], ["client_orgs.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["folder_id"], ["bulk_case_folders.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["background_jobs.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["confirmed_by_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("batch_code"),
    )
    op.create_index(
        "ix_bulk_notice_batches_status_created",
        "bulk_notice_batches",
        ["status", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_bulk_notice_batches_org_stage",
        "bulk_notice_batches",
        ["claimant_org_id", "stage_no"],
    )
    op.create_index(
        "ix_bulk_notice_batches_folder_id",
        "bulk_notice_batches",
        ["folder_id"],
    )
    op.create_index(
        "ix_bulk_notice_batches_job_id",
        "bulk_notice_batches",
        ["job_id"],
    )

    # 3. bulk_notice_items
    op.create_table(
        "bulk_notice_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("slice_index", sa.Integer(), nullable=False),
        sa.Column("page_start", sa.Integer(), nullable=False),
        sa.Column("page_end", sa.Integer(), nullable=False),
        sa.Column("extracted_loan_id", sa.String(length=100), nullable=True),
        sa.Column("extracted_case_no", sa.String(length=64), nullable=True),
        sa.Column("extracted_text_snippet", sa.String(length=300), nullable=True),
        sa.Column("matched_case_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("staged_import_row_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("slice_storage_public_id", sa.String(length=255), nullable=False),
        sa.Column("slice_secure_url", sa.Text(), nullable=False),
        sa.Column("slice_sha256", sa.String(length=64), nullable=False),
        sa.Column("slice_bytes", sa.BigInteger(), nullable=False),
        sa.Column("vault_document_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("notice_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "dispatch_status",
            sa.String(length=16),
            server_default="PENDING",
            nullable=False,
        ),
        sa.Column("match_status", sa.String(length=28), nullable=False),
        sa.Column(
            "warnings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "is_skipped",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("manual_override_reason", sa.Text(), nullable=True),
        sa.Column("overridden_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("overridden_at", sa.DateTime(timezone=True), nullable=True),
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
            "slice_index >= 1",
            name="ck_bulk_notice_items_positive_slice_index",
        ),
        sa.CheckConstraint(
            "page_start >= 1 AND page_end >= page_start",
            name="ck_bulk_notice_items_valid_page_range",
        ),
        sa.CheckConstraint(
            "char_length(slice_sha256) = 64",
            name="ck_bulk_notice_items_slice_sha256_len",
        ),
        sa.CheckConstraint(
            "slice_bytes >= 0",
            name="ck_bulk_notice_items_non_negative_bytes",
        ),
        sa.CheckConstraint(
            "dispatch_status IN ('PENDING','DISPATCHED','FAILED','SKIPPED')",
            name="ck_bulk_notice_items_valid_dispatch_status",
        ),
        sa.CheckConstraint(
            "match_status IN ('READY','CASE_NOT_CREATED','UNMATCHED_ORPHAN',"
            "'NAME_MISMATCH','PAGE_BLEED','DUPLICATE_IN_PDF','WRONG_STAGE',"
            "'CASE_PAUSED_OR_CLOSED','VAULT_LOCKED','ALREADY_SENT','NO_CONTACTS',"
            "'NEEDS_MANUAL_REVIEW','SKIPPED')",
            name="ck_bulk_notice_items_valid_match_status",
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["bulk_notice_batches.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["matched_case_id"], ["cases.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["staged_import_row_id"], ["case_import_rows.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["vault_document_id"], ["case_documents.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["notice_id"], ["notices.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["overridden_by_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "batch_id", "slice_index", name="uq_bulk_notice_items_batch_slice"
        ),
    )
    op.create_index(
        "ix_bulk_notice_items_batch_status",
        "bulk_notice_items",
        ["batch_id", "match_status"],
    )
    op.create_index(
        "ix_bulk_notice_items_batch_dispatch",
        "bulk_notice_items",
        ["batch_id", "dispatch_status"],
    )
    op.create_index(
        "ix_bulk_notice_items_extracted_loan",
        "bulk_notice_items",
        ["extracted_loan_id"],
    )
    op.create_index(
        "ix_bulk_notice_items_matched_case_id",
        "bulk_notice_items",
        ["matched_case_id"],
    )
    op.create_index(
        "ix_bulk_notice_items_staged_row_id",
        "bulk_notice_items",
        ["staged_import_row_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_bulk_notice_items_staged_row_id", table_name="bulk_notice_items")
    op.drop_index("ix_bulk_notice_items_matched_case_id", table_name="bulk_notice_items")
    op.drop_index("ix_bulk_notice_items_extracted_loan", table_name="bulk_notice_items")
    op.drop_index("ix_bulk_notice_items_batch_dispatch", table_name="bulk_notice_items")
    op.drop_index("ix_bulk_notice_items_batch_status", table_name="bulk_notice_items")
    op.drop_table("bulk_notice_items")

    op.drop_index("ix_bulk_notice_batches_job_id", table_name="bulk_notice_batches")
    op.drop_index("ix_bulk_notice_batches_folder_id", table_name="bulk_notice_batches")
    op.drop_index("ix_bulk_notice_batches_org_stage", table_name="bulk_notice_batches")
    op.drop_index("ix_bulk_notice_batches_status_created", table_name="bulk_notice_batches")
    op.drop_table("bulk_notice_batches")

    op.drop_index("ix_notices_vault_document_id", table_name="notices")
    op.drop_constraint("fk_notices_vault_document_id", "notices", type_="foreignkey")
    op.drop_column("notices", "vault_document_id")