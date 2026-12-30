"""add mail_merge module tables and case_import_batches.intake_mode

Revision ID: 20261230_mail_merge_v1
Revises: <REPLACE_WITH_CURRENT_HEAD_REVISION>
Create Date: 2026-12-30 12:15:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261230_mail_merge_v1"
down_revision: Union[str, None] = "0010_bulk_notice_pdf_batches"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Extend case_import_batches with intake_mode (default keeps existing uploads strict)
    op.add_column(
        "case_import_batches",
        sa.Column(
            "intake_mode",
            sa.String(length=20),
            nullable=False,
            server_default="FULL_CASE",
        ),
    )
    op.create_check_constraint(
        "ck_case_import_batches_valid_intake_mode",
        "case_import_batches",
        "intake_mode IN ('FULL_CASE','MAIL_MERGE')",
    )

    # 2. notice_templates
    op.create_table(
        "notice_templates",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("template_code", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("name", sa.String(length=180), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("flow_type", sa.String(length=24), nullable=False, server_default="GENERIC"),
        sa.Column("stage_no", sa.SmallInteger(), nullable=False),
        sa.Column("doc_type", sa.String(length=48), nullable=False),
        sa.Column(
            "claimant_org_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("client_orgs.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "channel_configs",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "required_variables",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "variable_aliases",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "requires_pdf",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "template_code", "version", name="uq_notice_templates_code_version"
        ),
        sa.CheckConstraint("version >= 1", name="ck_notice_templates_positive_version"),
        sa.CheckConstraint("stage_no BETWEEN 1 AND 11", name="ck_notice_templates_stage_range"),
        sa.CheckConstraint(
            "flow_type IN ('ARBITRATION','CONCILIATION','MEDIATION','GENERIC')",
            name="ck_notice_templates_valid_flow_type",
        ),
    )
    op.create_index(
        "ix_notice_templates_stage_active",
        "notice_templates",
        ["stage_no", "is_active"],
    )
    op.create_index(
        "ix_notice_templates_org_flow",
        "notice_templates",
        ["claimant_org_id", "flow_type"],
    )
    op.create_index(
        "ix_notice_templates_code_active",
        "notice_templates",
        ["template_code", "is_active"],
    )

    # 3. mail_merge_batches
    op.create_table(
        "mail_merge_batches",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("batch_code", sa.String(length=32), nullable=False, unique=True),
        sa.Column(
            "import_batch_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("case_import_batches.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "claimant_org_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("client_orgs.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "folder_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bulk_case_folders.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "template_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("notice_templates.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("stage_no", sa.SmallInteger(), nullable=False),
        sa.Column("doc_type", sa.String(length=48), nullable=False),
        sa.Column(
            "channels",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "courier_config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "column_mapping",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "template_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "register_on_submit",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "require_test_before_submit",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "default_seat_of_arbitration",
            sa.String(length=100),
            nullable=False,
            server_default="New Delhi",
        ),
        sa.Column(
            "default_language",
            sa.String(length=40),
            nullable=False,
            server_default="English",
        ),
        sa.Column("draft_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_tested_revision", sa.Integer(), nullable=True),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_test_summary",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="DRAFT"),
        sa.Column("total_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("staged_cases_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("valid_items_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_items_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("dispatched_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("background_jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "submitted_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "cancelled_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("cancel_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("stage_no BETWEEN 1 AND 11", name="ck_mail_merge_batches_stage_range"),
        sa.CheckConstraint("draft_revision >= 1", name="ck_mail_merge_batches_draft_rev_pos"),
        sa.CheckConstraint(
            "last_tested_revision IS NULL OR last_tested_revision >= 1",
            name="ck_mail_merge_batches_tested_rev_pos",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT','STAGING_CASES','READY_TO_TEST','HAS_ISSUES',"
            "'READY_TO_SUBMIT','SUBMITTING','COMPLETED','PARTIAL','FAILED','CANCELLED')",
            name="ck_mail_merge_batches_valid_status",
        ),
        sa.CheckConstraint(
            "total_items >= 0 AND staged_cases_count >= 0 AND valid_items_count >= 0 "
            "AND error_items_count >= 0 AND skipped_count >= 0 "
            "AND dispatched_count >= 0 AND failed_count >= 0",
            name="ck_mail_merge_batches_non_negative_counts",
        ),
    )
    op.create_index(
        "ix_mail_merge_batches_status_created",
        "mail_merge_batches",
        ["status", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_mail_merge_batches_import_batch_id",
        "mail_merge_batches",
        ["import_batch_id"],
    )
    op.create_index(
        "ix_mail_merge_batches_org_stage",
        "mail_merge_batches",
        ["claimant_org_id", "stage_no"],
    )
    op.create_index(
        "ix_mail_merge_batches_folder_id",
        "mail_merge_batches",
        ["folder_id"],
    )
    op.create_index(
        "ix_mail_merge_batches_template_id",
        "mail_merge_batches",
        ["template_id"],
    )
    op.create_index(
        "ix_mail_merge_batches_job_id",
        "mail_merge_batches",
        ["job_id"],
    )

    # 4. mail_merge_items
    op.create_table(
        "mail_merge_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "batch_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mail_merge_batches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "import_row_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("case_import_rows.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column(
            "case_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("cases.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "vault_document_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("case_documents.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "notice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("notices.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("loan_id", sa.String(length=100), nullable=True),
        sa.Column("borrower_name", sa.String(length=160), nullable=True),
        sa.Column("recipient_email", sa.String(length=255), nullable=True),
        sa.Column("recipient_phone", sa.String(length=32), nullable=True),
        sa.Column(
            "row_overrides",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "resolved_vars",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("rendered_subject", sa.String(length=255), nullable=True),
        sa.Column("rendered_email_body", sa.Text(), nullable=True),
        sa.Column("rendered_sms_body", sa.Text(), nullable=True),
        sa.Column(
            "rendered_whatsapp_params",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("pdf_storage_public_id", sa.String(length=255), nullable=True),
        sa.Column("pdf_secure_url", sa.Text(), nullable=True),
        sa.Column("pdf_sha256", sa.String(length=64), nullable=True),
        sa.Column("pdf_bytes", sa.BigInteger(), nullable=True),
        sa.Column("pdf_rendered_revision", sa.Integer(), nullable=True),
        sa.Column("item_status", sa.String(length=20), nullable=False, server_default="PENDING"),
        sa.Column("dispatch_status", sa.String(length=20), nullable=False, server_default="PENDING"),
        sa.Column(
            "validation_errors",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "warnings",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "is_skipped",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("test_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "batch_id", "import_row_id", name="uq_mail_merge_items_batch_row"
        ),
        sa.CheckConstraint("row_number >= 1", name="ck_mail_merge_items_positive_row_number"),
        sa.CheckConstraint(
            "pdf_sha256 IS NULL OR char_length(pdf_sha256) = 64",
            name="ck_mail_merge_items_pdf_sha256_len",
        ),
        sa.CheckConstraint(
            "pdf_bytes IS NULL OR pdf_bytes >= 0",
            name="ck_mail_merge_items_non_negative_pdf_bytes",
        ),
        sa.CheckConstraint("test_count >= 0", name="ck_mail_merge_items_non_negative_tests"),
        sa.CheckConstraint(
            "item_status IN ('PENDING','STAGED','ERROR','SKIPPED')",
            name="ck_mail_merge_items_valid_item_status",
        ),
        sa.CheckConstraint(
            "dispatch_status IN ('PENDING','DISPATCHED','FAILED','SKIPPED')",
            name="ck_mail_merge_items_valid_dispatch_status",
        ),
    )
    op.create_index(
        "ix_mail_merge_items_batch_item_status",
        "mail_merge_items",
        ["batch_id", "item_status"],
    )
    op.create_index(
        "ix_mail_merge_items_batch_dispatch_status",
        "mail_merge_items",
        ["batch_id", "dispatch_status"],
    )
    op.create_index("ix_mail_merge_items_loan_id", "mail_merge_items", ["loan_id"])
    op.create_index("ix_mail_merge_items_case_id", "mail_merge_items", ["case_id"])
    op.create_index("ix_mail_merge_items_import_row_id", "mail_merge_items", ["import_row_id"])


def downgrade() -> None:
    op.drop_table("mail_merge_items")
    op.drop_table("mail_merge_batches")
    op.drop_table("notice_templates")
    op.drop_constraint(
        "ck_case_import_batches_valid_intake_mode",
        "case_import_batches",
        type_="check",
    )
    op.drop_column("case_import_batches", "intake_mode")