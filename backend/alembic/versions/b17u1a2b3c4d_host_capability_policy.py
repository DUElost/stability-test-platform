"""B17-U1: host_capability_policy table and usb_net backfill (ADR-0071).

Revision ID: b17u1a2b3c4d
Revises: d20261207c3e4
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "b17u1a2b3c4d"
down_revision = "d20261207c3e4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "host_capability_policy",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("host_id", sa.String(length=64), nullable=False),
        sa.Column("capability_id", sa.String(length=64), nullable=False),
        sa.Column(
            "target_state",
            sa.String(length=32),
            nullable=False,
            server_default="unconfigured",
        ),
        sa.Column(
            "allowed_usb_ports",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "allowed_egresses",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("usbnet_max_devices", sa.Integer(), nullable=True),
        sa.Column(
            "egress_profiles",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "policy_version",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("updated_by", sa.String(length=128), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "convergence_stage",
            sa.String(length=40),
            nullable=False,
            server_default="unconfigured",
        ),
        sa.Column("target_digest", sa.String(length=128), nullable=True),
        sa.Column("current_digest", sa.String(length=128), nullable=True),
        sa.Column("target_version", sa.String(length=64), nullable=True),
        sa.Column("current_version", sa.String(length=64), nullable=True),
        sa.Column(
            "missing_items",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "rollback_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("rollback_snapshot_digest", sa.String(length=128), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_converged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_instance_id", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["host_id"],
            ["host.id"],
            onupdate="CASCADE",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "host_id",
            "capability_id",
            name="uq_host_capability_policy_host_cap",
        ),
    )
    op.create_index(
        "idx_host_capability_policy_cap_state",
        "host_capability_policy",
        ["capability_id", "target_state"],
    )

    # #4392 §1 存量回填：唯一依据 Host.agent_capabilities 含 "usb_net"，
    # 不读停用后不清空的 Host.usbnet_max_devices。保持现网已启用试点机零中断，
    # 物理口白名单待管理员界面核对确认（禁止迁移自动推断 allowed_usb_ports）。
    op.execute(
        sa.text(
            """
            INSERT INTO host_capability_policy (
                host_id,
                capability_id,
                target_state,
                allowed_egresses,
                usbnet_max_devices,
                updated_by,
                convergence_stage,
                missing_items,
                confirmed_at,
                confirmed_instance_id
            )
            SELECT
                h.id,
                'usb_net',
                'enabled',
                '["direct"]'::jsonb,
                h.usbnet_max_devices,
                'migration:b17u1a2b3c4d',
                'ready',
                '[]'::jsonb,
                h.agent_capabilities_reported_at,
                h.agent_capabilities_instance_id
            FROM host AS h
            WHERE h.agent_capabilities IS NOT NULL
              AND h.agent_capabilities @> '["usb_net"]'::jsonb
            ON CONFLICT (host_id, capability_id) DO NOTHING
            """
        )
    )


def downgrade() -> None:
    op.drop_index(
        "idx_host_capability_policy_cap_state",
        table_name="host_capability_policy",
    )
    op.drop_table("host_capability_policy")
