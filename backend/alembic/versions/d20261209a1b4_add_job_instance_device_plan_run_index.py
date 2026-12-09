"""B16 W1-U4: add covering index on job_instance(device_id, plan_run_id).

Supports ``GET /api/v1/devices/{device_id}/runs`` indexed lookup for pre-ADR-0026
historical PlanRuns that have executed ``job_instance`` rows without
``plan_run_target_device`` snapshot rows, avoiding full table scans.

Revision ID: d20261209a1b4
Revises: d20261207a1b2
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op


revision = "d20261209a1b4"
down_revision = "d20261207a1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.create_index(
        "idx_job_instance_device_plan_run",
        "job_instance",
        ["device_id", "plan_run_id"],
        if_not_exists=True,
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.drop_index(
        "idx_job_instance_device_plan_run",
        table_name="job_instance",
        if_exists=True,
    )
