from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from backend.core.database import Base


class Host(Base):
    __tablename__ = "host"

    id                   = Column(String(64), primary_key=True)
    # hostname 唯一约束显式命名 host_hostname_key（对齐迁移链，schema-sync
    # 不因自动命名漂移报警）
    hostname             = Column(String(256), nullable=False)
    ip_address           = Column(String(64))
    script_catalog_version = Column(String(64))
    # ADR-0040 D2：远端 current artifact digest（部署流程写入、心跳上报）。
    # 显式列（禁 Host.extra 裸键，ADR-0038 D4 先例）；sha256:<hex> ≤ 71 字符。
    agent_artifact_digest = Column(String(80))
    # #3875：仅非空 digest 心跳更新；与 last_heartbeat 同事务、同一个 now。
    agent_artifact_digest_reported_at = Column(DateTime(timezone=True), nullable=True)
    # #4044：当前 Agent 实例在最近一次心跳显式声明的能力。每拍权威覆盖：
    # 缺字段写 []（旧 Agent 回退立即失效），不沿用上一实例的旧证明。
    agent_capabilities = Column(JSONB, nullable=True)
    agent_capabilities_reported_at = Column(DateTime(timezone=True), nullable=True)
    agent_capabilities_instance_id = Column(String(64), nullable=True)
    # ADR-0040 P2（#1963）：host-resources 身份（分层扩展的显式列）。
    # ADR-0040 D8 R4：已弃用、不再写入（资源层退役）；保留一个版本窗口后另起迁移删列。
    agent_resources_digest = Column(String(80))
    # #3222：脚本包模式的 fleet 级持续可核验（ADR-0051「fleet 全 strict」从人工背书变机器不变量）。
    # presence sweep 从 verify_scripts ack 的 package_active 推导写列：
    # package（带包身份的目标全部按包核验）/ tree（全部未按包）/ mixed（部分）/ NULL（unknown：无 ack 或目标全无包身份）。
    script_packages_mode = Column(String(8))
    last_heartbeat       = Column(DateTime(timezone=True))
    cpu_quota            = Column(Integer, nullable=False, default=2)
    status               = Column(String(32), nullable=False, default="OFFLINE")
    watcher_admin_active = Column(Boolean, nullable=False, default=True)
    created_at           = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    # 迁移补齐字段
    # #101: name 与 hostname 恒同值（hostname 已唯一），显式化；ip 唯一防止
    # 同一物理机登记两行导致心跳/容量/租约按 id 结算分叉。
    name          = Column(String(128), nullable=True, unique=True)
    ip            = Column(String(64), nullable=True, unique=True)
    ssh_port      = Column(Integer, default=22, nullable=True)
    ssh_user      = Column(String(64), nullable=True)
    ssh_auth_type = Column(String(32), default="password", nullable=True)
    ssh_key_path  = Column(String(256), nullable=True)
    ssh_password_enc = Column(String(1024), nullable=True)
    ssh_known_hosts_path = Column(String(512), nullable=True)
    extra         = Column(JSON, default=dict, nullable=True)
    mount_status  = Column(JSON, default=dict, nullable=True)
    updated_at    = Column(DateTime(timezone=True), onupdate=lambda: datetime.now(timezone.utc), nullable=True)
    boot_id       = Column(String(64), nullable=False, default="")           # ADR-0019 Phase 3a
    last_agent_instance_id = Column(String(64), nullable=False, default="")  # ADR-0019 Phase 3a

    # #960：主机维护窗口 —— 热更新期间（检查完活跃 Job → 上传/rsync/重启之间）
    # 禁止新派发与 claim。只存「截止时刻 + 持有者」：进程崩溃时窗口靠截止时刻
    # 自然过期，无需对账清扫；持有者用于并发热更新互相识别（非本机持有即拒绝）。
    maintenance_until  = Column(DateTime(timezone=True), nullable=True)
    maintenance_holder = Column(String(128), nullable=True, default="")

    # ADR-0038 D1/D4：主机退役 —— 生命周期真源，与 status（心跳所有）正交。
    # retired_at IS NOT NULL 即退役，NULL = 在用；退役不改写 status/job/device
    # 历史（不变量 2）。retire_alerted_at 承载「已退役但仍在心跳」的单次告警
    # 去重（D4：只响一次，除非状态震荡）。
    retired_at        = Column(DateTime(timezone=True), nullable=True)
    retired_by        = Column(String(128), nullable=True)
    retire_reason     = Column(Text, nullable=True)
    retire_alerted_at = Column(DateTime(timezone=True), nullable=True)


    # ADR-0038 v0.3 D9.1：设备面意图（空置 / 人工清空）——生命周期第三维度，
    # 与 status（心跳所有）、retired_at（人工终态）正交，可逆（清除即解除）。
    # 真源只在此三列，禁 Host.extra 裸键（D4：主心跳每拍重建 extra）。
    # 与 retired_at 互斥（D9.2）：置位/退役入口各自 409 拒绝对方。
    emptied_at     = Column(DateTime(timezone=True), nullable=True)
    emptied_by     = Column(String(128), nullable=True)
    emptied_reason = Column(Text, nullable=True)

    # ADR-0066 D2.7 / D6.3 / B13 U1：USB 反向供网单机绝对硬上限与冷却屏障（显式列，禁 Host.extra 裸键）。
    # usbnet_max_devices 由宿主 root 属主配置定义、Agent 心跳上报（NULL 按缺省 8 结算）；
    # usbnet_min_allowed_iat_by_egress 持久化宿主 usbnet-status 上报的 {egress: int} 冷却时间屏障。
    usbnet_max_devices = Column(Integer, nullable=True)
    usbnet_min_allowed_iat_by_egress = Column(JSONB, nullable=True)

    # ADR-0071 / B17-U1：逐 Agent host 能力策略与收敛态（被动级联删除以兼容 DELETE /hosts/{id}）。
    capability_policies = relationship(
        "HostCapabilityPolicy",
        back_populates="host",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (
        UniqueConstraint("hostname", name="host_hostname_key"),
        # 心跳超时巡检（reconciler / watchdog）按 last_heartbeat 排序扫描
        Index("idx_host_last_heartbeat", "last_heartbeat"),
    )


class HostCapabilityPolicy(Base):
    """控制面逐 Agent host 能力前置策略与收敛状态权威表（ADR-0071 / B17-U1）。"""

    __tablename__ = "host_capability_policy"

    id = Column(Integer, primary_key=True)
    host_id = Column(
        String(64),
        ForeignKey("host.id", ondelete="CASCADE", onupdate="CASCADE"),
        nullable=False,
    )
    capability_id = Column(String(64), nullable=False)
    # enabled | disabled | unconfigured
    target_state = Column(String(32), nullable=False, default="unconfigured")
    allowed_usb_ports = Column(JSONB, nullable=True)
    allowed_egresses = Column(JSONB, nullable=True)
    usbnet_max_devices = Column(Integer, nullable=True)
    egress_profiles = Column(JSONB, nullable=True)
    policy_version = Column(Integer, nullable=False, default=1)
    updated_by = Column(String(128), nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # ADR-0071 §5.1 / §6.1 收敛态与受控回退快照列（由 B17-U1 一次性建齐供 U2/U3 复用）
    convergence_stage = Column(String(40), nullable=False, default="unconfigured")
    target_digest = Column(String(128), nullable=True)
    current_digest = Column(String(128), nullable=True)
    target_version = Column(String(64), nullable=True)
    current_version = Column(String(64), nullable=True)
    missing_items = Column(JSONB, nullable=False, default=list)
    rollback_snapshot = Column(JSONB, nullable=True)
    rollback_snapshot_digest = Column(String(128), nullable=True)
    last_error = Column(Text, nullable=True)
    last_converged_at = Column(DateTime(timezone=True), nullable=True)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    confirmed_instance_id = Column(String(64), nullable=True)

    host = relationship("Host", back_populates="capability_policies")

    __table_args__ = (
        UniqueConstraint(
            "host_id",
            "capability_id",
            name="uq_host_capability_policy_host_cap",
        ),
        Index(
            "idx_host_capability_policy_cap_state",
            "capability_id",
            "target_state",
        ),
    )


class Device(Base):
    __tablename__ = "device"

    id         = Column(Integer, primary_key=True)
    serial     = Column(String(128), nullable=False, unique=True)
    host_id    = Column(String(64), ForeignKey("host.id", ondelete="CASCADE", onupdate="CASCADE"))
    model      = Column(String(128))
    product    = Column(String(128), nullable=True)
    platform   = Column(String(64))
    tags       = Column(JSONB, nullable=False, default=list)
    status     = Column(String(32), nullable=False, default="OFFLINE")
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    # 迁移补齐字段
    last_seen           = Column(DateTime(timezone=True), nullable=True)
    adb_state           = Column(String(32), nullable=True)
    adb_connected       = Column(Boolean, default=False, nullable=True)
    battery_level       = Column(Integer, nullable=True)
    battery_temp        = Column(Integer, nullable=True)
    temperature         = Column(Integer, nullable=True)
    # #4468 / ADR-0079 D4：USB 供电限流（mA，如 500 / 1500）与供电类型（USB / USB_CDP 等）
    usb_current_max_ma  = Column(Integer, nullable=True)
    usb_power_type      = Column(String(32), nullable=True)
    wifi_rssi           = Column(Integer, nullable=True)
    wifi_ssid           = Column(String(128), nullable=True)
    network_latency     = Column(Float, nullable=True)
    cpu_usage           = Column(Float, nullable=True)
    mem_total           = Column(BigInteger, nullable=True)
    mem_used            = Column(BigInteger, nullable=True)
    disk_total          = Column(BigInteger, nullable=True)
    disk_used           = Column(BigInteger, nullable=True)
    build_display_id    = Column(String(256), nullable=True)
    hardware_updated_at = Column(DateTime(timezone=True), nullable=True)
    lease_generation    = Column(Integer, nullable=False, default=0)   # ADR-0019 Phase 1
    extra               = Column(JSON, default=dict, nullable=True)

    # ADR-0057 D1（#2962 B）：设备退役（人确认的终态）与 status（心跳上报的存活）
    # 分家——心跳每轮改写 status，复用它会静默撤销退役决定。**非空即退役**，
    # 真相在 audit_logs；`retire_alerted_at` 是「已退役但仍在心跳」单次告警的
    # 去重载体（D3）。全部可空、无回填：存量设备默认在役。
    retired_at        = Column(DateTime(timezone=True), nullable=True)
    retired_by        = Column(String(128), nullable=True)
    retire_reason     = Column(Text, nullable=True)
    retire_alerted_at = Column(DateTime(timezone=True), nullable=True)

    # ADR-0061 D1.3 / #3723 U3：按专项归还状态（JSONB）。
    # 形如 {family: {state, source, updated_at, ...}}；可空=尚未初始化。
    return_state = Column(JSONB, nullable=True)

    host = relationship("backend.models.host.Host", foreign_keys=[host_id])

    __table_args__ = (
        Index("idx_device_host", "host_id"),
        # v2.5 D10：归属派生读路径（_summary_rows / _platforms_map /
        # inventory / 派发推断 / suite 门禁）的 join 键，随
        # f8a9b0c1d2e3 建（避免 model↔migration 漂移被 schema-sync 拦）。
        Index("idx_device_model", "model"),
    )
