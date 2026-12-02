"""ADR-0066 v2.0 U1: device_desired_network + device_network_session extensions.

Revision ID: b16u1c2d3e4f5
Revises: b14u1e2f3a4b
Create Date: 2026-12-02 16:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b16u1c2d3e4f5"
down_revision = "b14u1e2f3a4b"
branch_labels = None
depends_on = None

_NEW_LEASE_BINDING_EXPR = (
    "(lease_id IS NOT NULL AND generation IS NOT NULL) OR ("
    "lease_id IS NULL AND ("
    "(generation IS NULL AND source = 'job' AND ("
    "status = 'RESERVED' OR "
    "(status = 'RELEASED' AND release_reason = 'unclaimed_canceled')"
    ")) OR "
    "(generation IS NOT NULL AND source = 'device' AND ("
    "resource_type = 'wifi' OR status != 'RELEASE_FAILED'"
    "))"
    "))"
)

_OLD_LEASE_BINDING_EXPR = (
    "(lease_id IS NOT NULL AND generation IS NOT NULL) OR ("
    "lease_id IS NULL AND generation IS NULL AND source = 'job' AND ("
    "status = 'RESERVED' OR "
    "(status = 'RELEASED' AND release_reason = 'unclaimed_canceled')"
    "))"
)

_NEW_SOURCE_FIELDS_EXPR = (
    "(source = 'job' AND job_instance_id IS NOT NULL) OR "
    "(source = 'manual' AND job_instance_id IS NULL AND expires_at IS NOT NULL) OR "
    "(source = 'device' AND job_instance_id IS NULL AND plan_run_id IS NULL AND expires_at IS NULL)"
)

_OLD_SOURCE_FIELDS_EXPR = (
    "(source = 'job' AND job_instance_id IS NOT NULL) OR "
    "(source = 'manual' AND job_instance_id IS NULL AND expires_at IS NOT NULL)"
)

_NEW_STATUS_EXPR = (
    "status IN ('RESERVED', 'PROVISIONING', 'ACTIVE', 'PROVISION_FAILED', "
    "'RELEASING', 'RELEASE_FAILED', 'RELEASED')"
)

_OLD_STATUS_EXPR = (
    "status IN ('RESERVED', 'PROVISIONING', 'ACTIVE', 'RELEASING', 'RELEASE_FAILED', 'RELEASED')"
)


def upgrade() -> None:
    op.create_table(
        "device_desired_network",
        sa.Column(
            "device_id",
            sa.Integer(),
            sa.ForeignKey("device.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("resource_type", sa.String(length=32), nullable=False),
        sa.Column(
            "egress",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'direct'"),
        ),
        sa.Column(
            "resource_pool_id",
            sa.Integer(),
            sa.ForeignKey("resource_pool.id"),
            nullable=True,
        ),
        sa.Column(
            "desired_generation",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("enabled_by", sa.String(length=128), nullable=True),
        sa.Column(
            "enabled_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("last_error", sa.String(length=512), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("device_id"),
        sa.CheckConstraint(
            "resource_type IN ('wifi', 'usb_net')",
            name="ck_device_desired_network_resource_type",
        ),
        sa.CheckConstraint(
            "egress IN ('direct', 'vpn')",
            name="ck_device_desired_network_egress",
        ),
        sa.CheckConstraint(
            "(resource_type = 'wifi' AND resource_pool_id IS NOT NULL) OR "
            "(resource_type = 'usb_net' AND resource_pool_id IS NULL)",
            name="ck_device_desired_network_pool_binding",
        ),
    )
    op.create_index(
        "ix_device_desired_network_pool",
        "device_desired_network",
        ["resource_pool_id"],
    )

    op.alter_column(
        "device_network_session",
        "resource_pool_id",
        existing_type=sa.Integer(),
        nullable=True,
    )
    op.add_column(
        "device_network_session",
        sa.Column(
            "saved_desired_pool_id",
            sa.Integer(),
            sa.ForeignKey("resource_pool.id"),
            nullable=True,
        ),
    )
    op.add_column(
        "device_network_session",
        sa.Column("saved_desired_type", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "device_network_session",
        sa.Column("saved_desired_egress", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "device_network_session",
        sa.Column("saved_desired_generation", sa.Integer(), nullable=True),
    )

    op.drop_constraint(
        "ck_device_network_session_lease_binding",
        "device_network_session",
        type_="check",
    )
    op.create_check_constraint(
        "ck_device_network_session_lease_binding",
        "device_network_session",
        _NEW_LEASE_BINDING_EXPR,
    )

    op.drop_constraint(
        "ck_device_network_session_source_fields",
        "device_network_session",
        type_="check",
    )
    op.create_check_constraint(
        "ck_device_network_session_source_fields",
        "device_network_session",
        _NEW_SOURCE_FIELDS_EXPR,
    )

    op.drop_constraint(
        "ck_device_network_session_status",
        "device_network_session",
        type_="check",
    )
    op.create_check_constraint(
        "ck_device_network_session_status",
        "device_network_session",
        _NEW_STATUS_EXPR,
    )

    op.create_check_constraint(
        "ck_device_network_session_wifi_pool_required",
        "device_network_session",
        "resource_type != 'wifi' OR resource_pool_id IS NOT NULL",
    )

    op.drop_index(
        "uq_device_network_session_active_per_device",
        table_name="device_network_session",
    )
    op.create_index(
        "uq_device_network_session_reserved_per_device",
        "device_network_session",
        ["device_id"],
        unique=True,
        postgresql_where=sa.text("status = 'RESERVED'"),
    )
    op.create_index(
        "uq_device_network_session_runtime_per_device",
        "device_network_session",
        ["device_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('PROVISIONING', 'ACTIVE', 'PROVISION_FAILED', 'RELEASING', 'RELEASE_FAILED')"
        ),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_device_network_session_runtime_per_device",
        table_name="device_network_session",
    )
    op.drop_index(
        "uq_device_network_session_reserved_per_device",
        table_name="device_network_session",
    )
    op.create_index(
        "uq_device_network_session_active_per_device",
        "device_network_session",
        ["device_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('RESERVED', 'PROVISIONING', 'ACTIVE', 'RELEASING', 'RELEASE_FAILED')"
        ),
    )

    op.drop_constraint(
        "ck_device_network_session_wifi_pool_required",
        "device_network_session",
        type_="check",
    )
    op.drop_constraint(
        "ck_device_network_session_status",
        "device_network_session",
        type_="check",
    )
    op.create_check_constraint(
        "ck_device_network_session_status",
        "device_network_session",
        _OLD_STATUS_EXPR,
    )

    op.drop_constraint(
        "ck_device_network_session_source_fields",
        "device_network_session",
        type_="check",
    )
    op.create_check_constraint(
        "ck_device_network_session_source_fields",
        "device_network_session",
        _OLD_SOURCE_FIELDS_EXPR,
    )

    op.drop_constraint(
        "ck_device_network_session_lease_binding",
        "device_network_session",
        type_="check",
    )
    op.create_check_constraint(
        "ck_device_network_session_lease_binding",
        "device_network_session",
        _OLD_LEASE_BINDING_EXPR,
    )

    op.drop_column("device_network_session", "saved_desired_generation")
    op.drop_column("device_network_session", "saved_desired_egress")
    op.drop_column("device_network_session", "saved_desired_type")
    op.drop_column("device_network_session", "saved_desired_pool_id")
    op.alter_column(
        "device_network_session",
        "resource_pool_id",
        existing_type=sa.Integer(),
        nullable=False,
    )

    op.drop_index(
        "ix_device_desired_network_pool",
        table_name="device_desired_network",
    )
    op.drop_table("device_desired_network")
