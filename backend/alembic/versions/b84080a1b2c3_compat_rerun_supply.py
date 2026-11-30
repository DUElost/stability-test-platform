"""#4080 — Agent 本地原件异步供给台账 compat_rerun_supply。

新建单数表 compat_rerun_supply：按 (compat_rerun_id, dle_id) 唯一身份支持
SELECT … FOR UPDATE 领取、attempts 退避与 VERIFIED 哈希收口。目的相对路径对
非 FAILED 行唯一（部分唯一索引）。纯 additive；downgrade 完整撤销。

Revision ID: b84080a1b2c3
Revises:    a67u2b3c4d5e6
Create Date: 2026-11-30
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b84080a1b2c3"
down_revision = "a67u2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "compat_rerun_supply",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "compat_rerun_id",
            sa.Integer(),
            sa.ForeignKey("compat_rerun.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("plan_run_id", sa.Integer(), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=False),
        sa.Column("request_key", sa.String(length=128), nullable=False),
        sa.Column(
            "delivery_version_id",
            sa.Integer(),
            sa.ForeignKey("delivery_version.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("dle_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("root_plan_run_id", sa.Integer(), nullable=False),
        sa.Column("source_path", sa.String(length=1024), nullable=True),
        sa.Column("collection_folder", sa.String(length=255), nullable=True),
        sa.Column("destination_rel_path", sa.String(length=1024), nullable=True),
        sa.Column(
            "state", sa.String(length=16), nullable=False, server_default="PENDING",
        ),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checksum", sa.String(length=64), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("failure_reason", sa.String(length=64), nullable=True),
        sa.Column("executor_host_id", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "compat_rerun_id", "dle_id",
            name="uq_compat_rerun_supply_rerun_dle",
        ),
    )
    op.create_index(
        "uq_compat_rerun_supply_destination",
        "compat_rerun_supply",
        ["destination_rel_path"],
        unique=True,
        postgresql_where=sa.text("state <> 'FAILED'"),
    )
    op.create_index(
        "idx_compat_rerun_supply_host_state",
        "compat_rerun_supply",
        ["executor_host_id", "state"],
    )
    op.create_index(
        "idx_compat_rerun_supply_rerun_state",
        "compat_rerun_supply",
        ["compat_rerun_id", "state"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_compat_rerun_supply_rerun_state", table_name="compat_rerun_supply",
    )
    op.drop_index(
        "idx_compat_rerun_supply_host_state", table_name="compat_rerun_supply",
    )
    op.drop_index(
        "uq_compat_rerun_supply_destination", table_name="compat_rerun_supply",
    )
    op.drop_table("compat_rerun_supply")
