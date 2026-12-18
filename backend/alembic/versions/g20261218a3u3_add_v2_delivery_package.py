"""Add V2 root-tree delivery package table (v2_delivery_package).

Slice 3 Unit 3 (V2-S3-U3, ADR-0077 D1/D2):
- ``v2_delivery_package``: immutable metadata for root_plan_run_id A-stage
  frozen preview packages (PENDING_EXPORT) and B-stage export terminal state
  (EXPORTED), including 3D projection snapshot, explicit gap list and per-slice
  manifest summary.

Revision ID: g20261218a3u3
Revises: f20261218a3u2
Create Date: 2026-12-18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "g20261218a3u3"
down_revision = "f20261218a3u2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "v2_delivery_package",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("package_id", sa.String(length=64), nullable=False),
        sa.Column("root_plan_run_id", sa.Integer(), nullable=False),
        sa.Column(
            "plan_run_ids_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="PENDING_EXPORT",
        ),
        sa.Column("execution_state", sa.String(length=24), nullable=False),
        sa.Column("log_convergence_state", sa.String(length=32), nullable=False),
        sa.Column(
            "confirm_known_gaps",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "gaps_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("slice_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "issue_count_total",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "slices_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "package_id", name="uq_v2_delivery_package_package_id",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_EXPORT', 'EXPORTED')",
            name="ck_v2_delivery_package_status",
        ),
    )
    op.create_index(
        "idx_v2_delivery_package_root_created",
        "v2_delivery_package",
        ["root_plan_run_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_v2_delivery_package_root_created",
        table_name="v2_delivery_package",
    )
    op.drop_table("v2_delivery_package")
