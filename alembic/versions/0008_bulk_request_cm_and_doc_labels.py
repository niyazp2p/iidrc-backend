"""Add batch-level CM assignment, READY_FOR_REVIEW status, and artifact doc labels.

Revision ID: 0008_bulk_request_cm_and_doc_labels
Revises: 0007_bulk_folders_client_rbac
Create Date: 2026-12-26
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_bulk_request_cm_and_doc_labels"
down_revision: Union[str, None] = "0007_bulk_folders_client_rbac"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _drop_status_check_constraints() -> None:
    op.execute(
        "ALTER TABLE case_import_batches DROP CONSTRAINT IF EXISTS "
        "ck_case_import_batches_ck_case_import_batches_valid_status"
    )
    op.execute(
        "ALTER TABLE case_import_batches DROP CONSTRAINT IF EXISTS "
        "ck_case_import_batches_valid_status"
    )
    op.execute(
        "ALTER TABLE case_import_batches DROP CONSTRAINT IF EXISTS valid_status"
    )


def upgrade() -> None:
    # 1. case_import_batches: pre-confirm Case Manager assignment
    op.add_column(
        "case_import_batches",
        sa.Column("assigned_case_manager_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "case_import_batches",
        sa.Column("assigned_by_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "case_import_batches",
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_case_import_batches_assigned_cm_id",
        "case_import_batches",
        "users",
        ["assigned_case_manager_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_case_import_batches_assigned_by_id",
        "case_import_batches",
        "users",
        ["assigned_by_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_case_import_batches_assigned_case_manager_id",
        "case_import_batches",
        ["assigned_case_manager_id"],
    )

    # 2. case_import_batches: allow READY_FOR_REVIEW status
    # Pass bare "valid_status" so Base.metadata's naming convention prefixes it once.
    _drop_status_check_constraints()
    op.create_check_constraint(
        "valid_status",
        "case_import_batches",
        "status IN ('SUBMITTED','PARSING','VALIDATED','HAS_ERRORS','UNDER_REVIEW',"
        "'READY_FOR_REVIEW','CHANGES_REQUESTED','REJECTED','CONFIRMING','COMPLETED',"
        "'PARTIAL','FAILED','ARCHIVED')",
    )

    # 3. bulk_zip_artifacts: human-readable pleading label & normalized folder key
    op.add_column(
        "bulk_zip_artifacts",
        sa.Column("doc_type_label", sa.String(length=100), nullable=True),
    )
    op.add_column(
        "bulk_zip_artifacts",
        sa.Column("relative_folder", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bulk_zip_artifacts", "relative_folder")
    op.drop_column("bulk_zip_artifacts", "doc_type_label")

    op.execute(
        "UPDATE case_import_batches SET status = 'VALIDATED' WHERE status = 'READY_FOR_REVIEW'"
    )
    _drop_status_check_constraints()
    op.create_check_constraint(
        "valid_status",
        "case_import_batches",
        "status IN ('SUBMITTED','PARSING','VALIDATED','HAS_ERRORS','UNDER_REVIEW',"
        "'CHANGES_REQUESTED','REJECTED','CONFIRMING','COMPLETED','PARTIAL',"
        "'FAILED','ARCHIVED')",
    )

    op.drop_index(
        "ix_case_import_batches_assigned_case_manager_id",
        table_name="case_import_batches",
    )
    op.drop_constraint(
        "fk_case_import_batches_assigned_by_id",
        "case_import_batches",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_case_import_batches_assigned_cm_id",
        "case_import_batches",
        type_="foreignkey",
    )
    op.drop_column("case_import_batches", "assigned_at")
    op.drop_column("case_import_batches", "assigned_by_id")
    op.drop_column("case_import_batches", "assigned_case_manager_id")