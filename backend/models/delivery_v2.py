"""V2 根任务树三维结束投影与双平台统一 JIRA 交付包 ORM（ADR-0077 D1/D2）。

新业务表严格使用单数表名（AGENTS.md 硬不变量）：
- ``v2_delivery_package``：根任务树 A 段冻结预览包（PENDING_EXPORT）与
  B 段导出终态的不可变元数据记录；冻结产物本体（manifest.json / 15 列预览表 /
  多页签复核工作簿）仍按受控目录落盘，数据库只保存摘要与交付切片清单。

遵循 ADR-0056 事实持久化原则：对运行时表（``plan_run``）只保存整数
引用而不建级联删除外键，运行行清理后交付包元数据仍完整保留。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from backend.core.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class V2DeliveryPackage(Base):
    """根任务树 V2 交付包（A 段冻结预览 / B 段导出终态）元数据表。"""

    __tablename__ = "v2_delivery_package"

    id = Column(BigInteger, primary_key=True)
    package_id = Column(String(64), nullable=False)
    root_plan_run_id = Column(Integer, nullable=False)
    plan_run_ids_json = Column(JSONB, nullable=False, default=list)
    manifest_sha256 = Column(String(64), nullable=False)
    status = Column(
        String(24), nullable=False, default="PENDING_EXPORT", server_default="PENDING_EXPORT",
    )
    execution_state = Column(String(24), nullable=False)
    log_convergence_state = Column(String(32), nullable=False)
    confirm_known_gaps = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
    )
    gaps_json = Column(JSONB, nullable=False, default=list)
    slice_count = Column(Integer, nullable=False, default=0, server_default="0")
    issue_count_total = Column(Integer, nullable=False, default=0, server_default="0")
    slices_json = Column(JSONB, nullable=False, default=list)

    created_by_id = Column(Integer, nullable=True)
    created_by = Column(String(128), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    exported_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow,
    )

    __table_args__ = (
        UniqueConstraint("package_id", name="uq_v2_delivery_package_package_id"),
        CheckConstraint(
            "status IN ('PENDING_EXPORT', 'EXPORTED')",
            name="ck_v2_delivery_package_status",
        ),
        Index(
            "idx_v2_delivery_package_root_created",
            "root_plan_run_id",
            "created_at",
        ),
    )
