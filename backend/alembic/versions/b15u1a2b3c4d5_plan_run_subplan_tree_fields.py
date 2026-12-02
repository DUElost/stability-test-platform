"""B15 U1: Plan/PlanRun 子计划树字段、索引收窄与存量 chain_role 回填（ADR-0070）。

Revision ID: b15u1a2b3c4d5
Revises: b14u1e2f3a4b
Create Date: 2026-12-02 15:30:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b15u1a2b3c4d5"
down_revision = "b14u1e2f3a4b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── plan_run：跨单元契约字段 ──────────────────────────────────────
    op.add_column(
        "plan_run",
        sa.Column(
            "chain_role",
            sa.String(length=32),
            nullable=False,
            server_default="root",
        ),
    )
    op.add_column(
        "plan_run",
        sa.Column("target_device_scope", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "plan_run",
        sa.Column(
            "fallback_plan_triggered",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_check_constraint(
        "ck_plan_run_chain_role",
        "plan_run",
        "chain_role IN ("
        "'append', 'catchup', 'fallback', 'manual_attach', 'root', 'sequence'"
        ")",
    )
    op.create_check_constraint(
        "ck_plan_run_target_device_scope",
        "plan_run",
        "target_device_scope IS NULL OR target_device_scope IN ("
        "'all', 'failed_only', 'manual_subset', 'succeeded_only', 'survivors'"
        ")",
    )

    # 存量回填：有父 → sequence；无父保持 server_default root（ADR-0070 §4.2）。
    op.execute(
        sa.text(
            "UPDATE plan_run SET chain_role = 'sequence' "
            "WHERE parent_plan_run_id IS NOT NULL"
        )
    )

    # 索引收窄：旧 (parent, plan_id) → 新 (parent, plan_id, chain_role)
    # 且仅 sequence/fallback 参与唯一约束。
    op.drop_index("uniq_plan_run_chain_child", table_name="plan_run")
    op.create_index(
        "uniq_plan_run_chain_child",
        "plan_run",
        ["parent_plan_run_id", "plan_id", "chain_role"],
        unique=True,
        postgresql_where=sa.text(
            "parent_plan_run_id IS NOT NULL "
            "AND chain_role IN ('sequence', 'fallback')"
        ),
    )

    # ── plan：on_fail 契约字段 ────────────────────────────────────────
    op.add_column(
        "plan",
        sa.Column("on_fail_plan_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "plan",
        sa.Column(
            "fallback_device_scope",
            sa.String(length=32),
            nullable=False,
            server_default="failed_only",
        ),
    )
    op.add_column(
        "plan",
        sa.Column(
            "auto_merge_on_fail",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_foreign_key(
        "fk_plan_on_fail_plan_id_plan",
        "plan",
        "plan",
        ["on_fail_plan_id"],
        ["id"],
    )
    op.create_check_constraint(
        "ck_plan_no_self_on_fail",
        "plan",
        "on_fail_plan_id IS NULL OR on_fail_plan_id <> id",
    )
    op.create_check_constraint(
        "ck_plan_fallback_device_scope",
        "plan",
        "fallback_device_scope IN ('all', 'failed_only', 'succeeded_only')",
    )
    op.create_index("idx_plan_on_fail_plan", "plan", ["on_fail_plan_id"])


def downgrade() -> None:
    op.drop_index("idx_plan_on_fail_plan", table_name="plan")
    op.drop_constraint("ck_plan_fallback_device_scope", "plan", type_="check")
    op.drop_constraint("ck_plan_no_self_on_fail", "plan", type_="check")
    op.drop_constraint("fk_plan_on_fail_plan_id_plan", "plan", type_="foreignkey")
    op.drop_column("plan", "auto_merge_on_fail")
    op.drop_column("plan", "fallback_device_scope")
    op.drop_column("plan", "on_fail_plan_id")

    op.drop_index("uniq_plan_run_chain_child", table_name="plan_run")
    op.create_index(
        "uniq_plan_run_chain_child",
        "plan_run",
        ["parent_plan_run_id", "plan_id"],
        unique=True,
        postgresql_where=sa.text("parent_plan_run_id IS NOT NULL"),
    )

    op.drop_constraint("ck_plan_run_target_device_scope", "plan_run", type_="check")
    op.drop_constraint("ck_plan_run_chain_role", "plan_run", type_="check")
    op.drop_column("plan_run", "fallback_plan_triggered")
    op.drop_column("plan_run", "target_device_scope")
    op.drop_column("plan_run", "chain_role")
