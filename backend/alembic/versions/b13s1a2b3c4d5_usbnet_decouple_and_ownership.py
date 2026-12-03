"""ADR-0066 B13-S1: decouple usb_net from ResourcePool and support leaseless manual usb_net.

Revision ID: b13s1a2b3c4d5
Revises: b15u1a2b3c4d5
Create Date: 2026-12-02 16:05:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b13s1a2b3c4d5"
down_revision = "b15u1a2b3c4d5"
branch_labels = None
depends_on = None

_OLD_LEASE_BINDING_CHECK = (
    "(lease_id IS NOT NULL AND generation IS NOT NULL) OR ("
    "lease_id IS NULL AND generation IS NULL AND source = 'job' AND ("
    "status = 'RESERVED' OR "
    "(status = 'RELEASED' AND release_reason = 'unclaimed_canceled')"
    "))"
)
_NEW_LEASE_BINDING_CHECK = (
    "(lease_id IS NOT NULL AND generation IS NOT NULL) OR ("
    "lease_id IS NULL AND generation IS NULL AND source = 'job' AND ("
    "status = 'RESERVED' OR "
    "(status = 'RELEASED' AND release_reason = 'unclaimed_canceled')"
    ")) OR ("
    "lease_id IS NULL AND generation IS NOT NULL AND generation >= 1 "
    "AND source = 'manual' AND resource_type = 'usb_net'"
    ")"
)

_OLD_SOURCE_FIELDS_CHECK = (
    "(source = 'job' AND job_instance_id IS NOT NULL) OR "
    "(source = 'manual' AND job_instance_id IS NULL AND expires_at IS NOT NULL)"
)
_NEW_SOURCE_FIELDS_CHECK = (
    "(source = 'job' AND job_instance_id IS NOT NULL) OR "
    "(source = 'manual' AND job_instance_id IS NULL AND "
    "(resource_type = 'usb_net' OR expires_at IS NOT NULL))"
)

_POOL_BY_TYPE_CHECK = (
    "(resource_type = 'wifi' AND resource_pool_id IS NOT NULL) OR "
    "(resource_type = 'usb_net')"
)


def upgrade() -> None:
    op.alter_column(
        "device_network_session",
        "resource_pool_id",
        existing_type=sa.Integer(),
        nullable=True,
    )
    op.drop_constraint(
        "ck_device_network_session_lease_binding",
        "device_network_session",
        type_="check",
    )
    op.drop_constraint(
        "ck_device_network_session_source_fields",
        "device_network_session",
        type_="check",
    )
    op.create_check_constraint(
        "ck_device_network_session_pool_by_type",
        "device_network_session",
        _POOL_BY_TYPE_CHECK,
    )
    op.create_check_constraint(
        "ck_device_network_session_lease_binding",
        "device_network_session",
        _NEW_LEASE_BINDING_CHECK,
    )
    op.create_check_constraint(
        "ck_device_network_session_source_fields",
        "device_network_session",
        _NEW_SOURCE_FIELDS_CHECK,
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_device_network_session_source_fields",
        "device_network_session",
        type_="check",
    )
    op.drop_constraint(
        "ck_device_network_session_lease_binding",
        "device_network_session",
        type_="check",
    )
    op.drop_constraint(
        "ck_device_network_session_pool_by_type",
        "device_network_session",
        type_="check",
    )
    op.create_check_constraint(
        "ck_device_network_session_lease_binding",
        "device_network_session",
        _OLD_LEASE_BINDING_CHECK,
    )
    op.create_check_constraint(
        "ck_device_network_session_source_fields",
        "device_network_session",
        _OLD_SOURCE_FIELDS_CHECK,
    )
    op.alter_column(
        "device_network_session",
        "resource_pool_id",
        existing_type=sa.Integer(),
        nullable=False,
    )
