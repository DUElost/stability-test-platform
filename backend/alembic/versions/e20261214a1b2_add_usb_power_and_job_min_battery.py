"""Add USB power telemetry on device and min_battery telemetry on job_instance (#4468).

Adds four nullable columns (O(1) metadata-only DDL on PostgreSQL, zero table rewrite):
- ``device.usb_current_max_ma`` (INTEGER NULL): USB power supply current limit in mA
- ``device.usb_power_type`` (VARCHAR(32) NULL): USB power supply type (e.g. USB / USB_CDP)
- ``job_instance.min_battery_level`` (INTEGER NULL): lowest observed battery level during job execution
- ``job_instance.min_battery_at`` (TIMESTAMPTZ NULL): timestamp when min_battery_level was recorded

Revision ID: e20261214a1b2
Revises: d20261209a1b4
Create Date: 2026-12-14
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op


revision = "e20261214a1b2"
down_revision = "d20261209a1b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("device", sa.Column("usb_current_max_ma", sa.Integer(), nullable=True))
    op.add_column("device", sa.Column("usb_power_type", sa.String(length=32), nullable=True))
    op.add_column("job_instance", sa.Column("min_battery_level", sa.Integer(), nullable=True))
    op.add_column(
        "job_instance",
        sa.Column("min_battery_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("job_instance", "min_battery_at")
    op.drop_column("job_instance", "min_battery_level")
    op.drop_column("device", "usb_power_type")
    op.drop_column("device", "usb_current_max_ma")
