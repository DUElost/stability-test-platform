"""Plan ORM — ADR-0020.

Plan is the top-level orchestration unit.  Multi-stage execution is modeled
as an explicit Plan chain via next_plan_id.

ADR-0020 §2 唯一事实源：lifecycle 完全由 ``PlanStep`` 行 + ``patrol_interval_seconds``
+ ``timeout_seconds`` 重新组装；Plan 表上不再保留 ``lifecycle`` JSONB 列。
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
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from backend.core.database import Base
from backend.models.enums import (
    FALLBACK_DEVICE_SCOPES,
    FallbackDeviceScope,
)


class Plan(Base):
    __tablename__ = "plan"

    id                = Column(Integer, primary_key=True)
    name              = Column(String(256), nullable=False)
    description       = Column(Text)
    patrol_interval_seconds = Column(Integer, nullable=True)
    timeout_seconds   = Column(Integer, nullable=True)
    # INIT→PATROL barrier 预算。NULL = 沿用 STP_BARRIER_TIMEOUT_SECONDS / 600s。
    # 这不是独立旋钮：只有先到者在等，所以它要覆盖同 host 的 init **落差**，
    # 而 init 受 permit cap 串行化 ⇒ 约 (ceil(N/C)−1)×T。含长耗时前置步骤
    # （自动刷机等）的 Plan 必须显式抬高，否则先做完的设备会被慢同伴连坐。
    barrier_timeout_seconds = Column(Integer, nullable=True)
    # #174 / #872 / #3652: progress-aware barrier 绝对硬顶（从首次等待起算）。
    # 正整数 = Plan 显式硬顶；NULL = 继承主机 STP_BARRIER_MAX_WAIT_SECONDS → 1800s
    # （非法 env 回落 1800s；非正值 env = 无硬顶）。NULL 不是「确定无硬顶」。
    # 滑动窗 barrier_timeout_seconds 管「全体停滞」，本字段管「总等待时长」。
    barrier_max_wait_seconds = Column(Integer, nullable=True)
    auto_archive_interval_seconds = Column(Integer, nullable=True)
    next_plan_id      = Column(Integer, ForeignKey("plan.id"), nullable=True)
    # ADR-0070 D4：失败兜底链（与 next_plan_id 合并有向图无环；触发在 U3）。
    on_fail_plan_id   = Column(Integer, ForeignKey("plan.id"), nullable=True)
    fallback_device_scope = Column(
        String(32),
        nullable=False,
        default=FallbackDeviceScope.FAILED_ONLY.value,
        server_default=FallbackDeviceScope.FAILED_ONLY.value,
    )
    auto_merge_on_fail = Column(
        Boolean, nullable=False, default=False, server_default="false",
    )
    watcher_policy    = Column(JSONB, nullable=True)
    # ADR-0029 v2.5 D11：归属可空——NULL = 显式「不限」（UI 二选一，存储层
    # 用 NULL 表达）；GENERIC/LEGACY 哨兵已删（migration b1c2d3e4f5a6）。
    # 派发时 NULL → 按目标设备型号成员推断（_infer_frozen_project_id）。
    project_id        = Column(Integer, ForeignKey("test_project.id"), nullable=True)
    # D6：专项字典表（MTBF / 开关机 / MONKEY / 运维），Plan 列表按 项目×专项 二维分组。
    specialty_id      = Column(Integer, ForeignKey("specialty.id"), nullable=True)
    # ADR-0030 v1.4（#404 PR-B）：套件绑定。NULL = P0 文件真源模式（不加门禁）；
    # 非空 = 托管模式（precheck 五步门禁 + prepare 冻结 dispatch_suite，随 PR-C 落地）。
    suite_id          = Column(Integer, ForeignKey("test_suite.id"), nullable=True)
    created_by        = Column(String(128))
    created_at        = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at        = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    next_plan = relationship("Plan", remote_side=[id], foreign_keys=[next_plan_id])
    on_fail_plan = relationship(
        "Plan", remote_side=[id], foreign_keys=[on_fail_plan_id],
    )
    steps     = relationship("PlanStep", back_populates="plan", lazy="dynamic",
                             cascade="all, delete-orphan")
    runs      = relationship("PlanRun", back_populates="plan", lazy="dynamic",
                             primaryjoin="Plan.id == foreign(PlanRun.plan_id)")
    project   = relationship("TestProject", foreign_keys=[project_id])
    specialty = relationship("Specialty", foreign_keys=[specialty_id])
    suite     = relationship("TestSuite", foreign_keys=[suite_id])

    __table_args__ = (
        CheckConstraint(
            "next_plan_id IS NULL OR next_plan_id <> id",
            name="ck_plan_no_self_chain",
        ),
        CheckConstraint(
            "on_fail_plan_id IS NULL OR on_fail_plan_id <> id",
            name="ck_plan_no_self_on_fail",
        ),
        CheckConstraint(
            "fallback_device_scope IN ("
            + ", ".join(f"'{scope}'" for scope in sorted(FALLBACK_DEVICE_SCOPES))
            + ")",
            name="ck_plan_fallback_device_scope",
        ),
        Index("idx_plan_next_plan", "next_plan_id"),
        Index("idx_plan_on_fail_plan", "on_fail_plan_id"),
        Index("idx_plan_project", "project_id"),
        Index("idx_plan_suite", "suite_id"),
    )


class PlanStep(Base):
    __tablename__ = "plan_step"

    id              = Column(Integer, primary_key=True)
    plan_id         = Column(Integer, ForeignKey("plan.id", ondelete="CASCADE"), nullable=False)
    step_key        = Column(String(256), nullable=False)
    script_name     = Column(String(128), nullable=False)
    script_version  = Column(String(32), nullable=False)
    stage           = Column(String(32), nullable=False)
    sort_order      = Column(Integer, nullable=False, default=0)
    timeout_seconds = Column(Integer, nullable=True)
    # 停滞钟（#115 阶段 1）：多久无 PROGRESS 戳算卡死。NULL/0 = 关闭（缺省）。
    # 与 timeout_seconds 不同，0 是合法且有意义的（= 不启用）。启用的前提是
    # 该步骤脚本已接入 PROGRESS 打戳（#115 阶段 2）。
    stall_seconds   = Column(Integer, nullable=True)
    # 步骤级 params（#508）：执行时覆盖脚本版本 default_params。NULL/{} = 纯
    # default_params。可变不违反「版本即参数」——版本不可变仅约束 default_params。
    params          = Column(JSONB, nullable=True)
    retry           = Column(Integer, nullable=False, default=0)
    enabled         = Column(Boolean, nullable=False, default=True, server_default="true")
    # ADR-0065 / B12 U1：显式 atomic_group 成员标记（同组共享非空组 id）
    atomic_group    = Column(String(64), nullable=True)
    # 原子交付步骤允许 skipped=true 仍计交付成功（需附版本核验证据；默认 false）
    skip_satisfies_delivery = Column(
        Boolean, nullable=False, default=False, server_default="false",
    )
    created_at      = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    plan = relationship("Plan", foreign_keys=[plan_id], back_populates="steps")

    __table_args__ = (
        CheckConstraint(
            "stage IN ('init', 'patrol', 'teardown')",
            name="ck_plan_step_stage",
        ),
        UniqueConstraint("plan_id", "step_key", name="uq_plan_step_key"),
        Index("idx_plan_step_plan_stage_order", "plan_id", "stage", "sort_order"),
    )
