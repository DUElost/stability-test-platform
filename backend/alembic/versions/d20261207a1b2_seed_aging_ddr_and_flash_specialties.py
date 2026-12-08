"""seed aging-ddr and flash specialties — ADR-0072 D1.2 (#4388 W1-U2)

补齐 `specialty` 静态字典中的 `aging-ddr`（Aging DDR）与 `flash`（刷机）两行，
使空库与生产库的 `specialty` 键集合与 `backend/agent/contracts/specialty_registry.py`
保持完全等价。遵循 ADR-0072 D5.4：不静默改写任何存量 `plan.specialty_id`。

Revision ID: d20261207a1b2
Revises: d20261207c3e4
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa

revision = "d20261207a1b2"
down_revision = "d20261207c3e4"
branch_labels = None
depends_on = None

_SEEDS = (
    ("aging-ddr", "Aging DDR", 6),
    ("flash", "刷机", 7),
)


def upgrade() -> None:
    for key, display_name, sort_order in _SEEDS:
        op.execute(
            sa.text(
                "INSERT INTO specialty (key, display_name, sort_order) "
                "VALUES (:key, :display_name, :sort_order) "
                "ON CONFLICT (key) DO NOTHING"
            ).bindparams(key=key, display_name=display_name, sort_order=sort_order)
        )


def downgrade() -> None:
    # 种子数据不随降级删除（沿用 j1k2l3m4n5o6 / k2l3m4n5o6p7 先例）：
    # 既有 plan.specialty_id 外键引用在，删行会破坏历史 PlanRun 追溯。
    pass
