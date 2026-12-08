"""project_model 回补 match_type（MODEL/PRODUCT），唯一索引改按类型分键

ADR-0029 v2.7：归属规则增加 PRODUCT 维度（同机型多运营商变体拆分，首例
MLD-LX3 的 MLD-LX3-Movi / MLD-LX3-Entel → V552SA）。

1. 加 ``match_type VARCHAR(16) NOT NULL DEFAULT 'MODEL'`` + CHECK IN
   ('MODEL','PRODUCT')——存量行全部归为 MODEL，语义与现行为一致。
   历史上 c4d5e6f7g8h9 建过同名列、a9b8c7d6e5f4 删列时 PostgreSQL 静默
   连带删除了引用它的部分唯一索引（见 f8a9b0c1d2e3 修复记录）；本次重建
   索引必须与加列同迁移完成，不得再留「模型声明与库内索引脱节」窗口。
2. ``uq_project_model_active`` 从 ``(lower(match_value))`` 改为
   ``(match_type, lower(match_value))``（均 WHERE is_active）：同类型内
   同值不得双归属；MODEL 与 PRODUCT 的同名字值允许并存。建索引前照抄
   f8a9b0c1d2e3 的活跃重复前置检查（按新形态分组），有重复即 fail 人工裁决。

Revision ID: d20261207c3e4
Revises: c20261204a1b2
Create Date: 2026-12-07
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "d20261207c3e4"
down_revision = "c20261204a1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE project_model ADD COLUMN match_type VARCHAR(16) "
        "NOT NULL DEFAULT 'MODEL'"
    )
    op.execute(
        "ALTER TABLE project_model ADD CONSTRAINT ck_project_model_match_type "
        "CHECK (match_type IN ('MODEL', 'PRODUCT'))"
    )
    # 新唯一形态的活跃重复前置检查（同类型同值不得双归属）
    dups = op.get_bind().execute(
        text(
            "SELECT match_type, lower(match_value) FROM project_model "
            "WHERE is_active GROUP BY 1, 2 HAVING count(*) > 1"
        )
    ).fetchall()
    if dups:
        raise RuntimeError(
            "project_model 存在活跃重复成员行，须先人工裁决："
            + ", ".join(f"{r[0]}:{r[1]}" for r in dups)
        )
    op.execute("DROP INDEX IF EXISTS uq_project_model_active")
    op.execute(
        "CREATE UNIQUE INDEX uq_project_model_active "
        "ON project_model (match_type, lower(match_value)) WHERE is_active"
    )


def downgrade() -> None:
    # 回退前必须确认 PRODUCT 行可无损废弃（本迁移之前不存在 PRODUCT 语义）；
    # 有则 fail，要求先人工删除，避免静默丢规则。
    prods = op.get_bind().execute(
        text("SELECT count(*) FROM project_model WHERE match_type = 'PRODUCT'")
    ).scalar()
    if prods:
        raise RuntimeError(
            "project_model 仍存在 PRODUCT 成员行，须先人工删除再降级"
        )
    op.execute("DROP INDEX IF EXISTS uq_project_model_active")
    op.execute(
        "CREATE UNIQUE INDEX uq_project_model_active "
        "ON project_model (lower(match_value)) WHERE is_active"
    )
    op.execute("ALTER TABLE project_model DROP CONSTRAINT ck_project_model_match_type")
    op.execute("ALTER TABLE project_model DROP COLUMN match_type")
