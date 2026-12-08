"""ProjectModel — 项目成员定义（ADR-0029 v2.7 D10 M1 收敛）。

成员定义：项目 = 机型/产品集合的唯一事实源（归属全函数，
部分唯一索引 uq_project_model_active 保证**同一类型内**同一值不能双归属）。
v2.7 起 `match_type` 支持 MODEL 与 PRODUCT：归属 = 先按 `device.product`
精确命中活跃 PRODUCT 行，miss 再按 `device.model` 命中活跃 MODEL 行。
本表是归属读路径的唯一来源。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import relationship

from backend.core.database import Base

# PRODUCT 维度用于同机型多运营商变体拆分（ADR-0029 v2.7，MLD-LX3 →
# Movi/Entel → V552SA 首例）；SERIAL 预留已放弃（v2.5 D10），不得回填。
MATCH_TYPES = ("MODEL", "PRODUCT")


class ProjectModel(Base):
    __tablename__ = "project_model"

    id          = Column(Integer, primary_key=True)
    project_id  = Column(Integer, ForeignKey("test_project.id", ondelete="CASCADE"),
                         nullable=False)
    match_value = Column(String(128), nullable=False)
    match_type  = Column(String(16), nullable=False, server_default="MODEL",
                         default="MODEL")
    is_active   = Column(Boolean, nullable=False, default=True)
    created_at  = Column(DateTime(timezone=True),
                         default=lambda: datetime.now(timezone.utc))
    created_by  = Column(Integer, nullable=True)

    project = relationship("backend.models.project.TestProject",
                           foreign_keys=[project_id])

    __table_args__ = (
        CheckConstraint(
            f"match_type IN ('{MATCH_TYPES[0]}', '{MATCH_TYPES[1]}')",
            name="ck_project_model_match_type",
        ),
        Index(
            "uq_project_model_active",
            "match_type",
            text("lower(match_value)"),
            unique=True,
            postgresql_where=text("is_active"),
        ),
    )
