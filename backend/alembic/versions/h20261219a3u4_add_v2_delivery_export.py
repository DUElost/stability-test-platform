"""Add V2 Stage B controlled delivery export table and package storage_backend.

Slice 3 Unit 4 (V2-S3-U4, ADR-0076 D4 / ADR-0077 D3):
- ``v2_delivery_package.storage_backend``: explicit A-stage immutable artifact
  backend (``local`` vs zero-mount ``object_store`` under ``stp-evidence``);
- ``v2_delivery_export``: Stage B controlled export jobs and receipts executed
  by local ``stp-exporter`` on 15.4 / 8.31 storage host, with monotonic
  ``attempt`` fencing and one-active-export-per-package partial unique index.

Revision ID: h20261219a3u4
Revises: g20261218a3u3
Create Date: 2026-12-19
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "h20261219a3u4"
down_revision = "g20261218a3u3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "v2_delivery_package",
        sa.Column(
            "storage_backend",
            sa.String(length=24),
            nullable=False,
            server_default="local",
        ),
    )
    op.create_check_constraint(
        "ck_v2_delivery_package_storage_backend",
        "v2_delivery_package",
        "storage_backend IN ('local', 'object_store')",
    )

    op.create_table(
        "v2_delivery_export",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("export_id", sa.String(length=64), nullable=False),
        sa.Column("package_id", sa.String(length=64), nullable=False),
        sa.Column("root_plan_run_id", sa.Integer(), nullable=False),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column("target_folder_name", sa.String(length=128), nullable=False),
        sa.Column("merge_strategy", sa.String(length=24), nullable=False),
        sa.Column("vendor_path_prefix", sa.String(length=512), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="PENDING",
        ),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("exporter_host_id", sa.String(length=128), nullable=True),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("requested_by_id", sa.Integer(), nullable=True),
        sa.Column("requested_by", sa.String(length=128), nullable=True),
        sa.Column(
            "receipt_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_detail", sa.String(length=1024), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("export_id", name="uq_v2_delivery_export_export_id"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED')",
            name="ck_v2_delivery_export_status",
        ),
        sa.CheckConstraint(
            "merge_strategy IN ('create_new', 'merge_existing')",
            name="ck_v2_delivery_export_merge_strategy",
        ),
        sa.CheckConstraint(
            "attempt >= 0",
            name="ck_v2_delivery_export_attempt_nonneg",
        ),
    )
    op.create_index(
        "idx_v2_delivery_export_pkg_created",
        "v2_delivery_export",
        ["package_id", "created_at"],
    )
    op.create_index(
        "idx_v2_delivery_export_root_created",
        "v2_delivery_export",
        ["root_plan_run_id", "created_at"],
    )
    op.create_index(
        "uq_v2_delivery_export_one_active_per_pkg",
        "v2_delivery_export",
        ["package_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('PENDING', 'RUNNING')"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_v2_delivery_export_one_active_per_pkg",
        table_name="v2_delivery_export",
    )
    op.drop_index(
        "idx_v2_delivery_export_root_created",
        table_name="v2_delivery_export",
    )
    op.drop_index(
        "idx_v2_delivery_export_pkg_created",
        table_name="v2_delivery_export",
    )
    op.drop_table("v2_delivery_export")
    op.drop_constraint(
        "ck_v2_delivery_package_storage_backend",
        "v2_delivery_package",
        type_="check",
    )
    op.drop_column("v2_delivery_package", "storage_backend")
