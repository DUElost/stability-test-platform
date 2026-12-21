from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.api.schemas.base import ORMBaseModel, PaginatedResponse
from backend.core.ssh_security import (
    SshSecurityConfigError,
    normalize_known_hosts_path,
)


def _clean_known_hosts_path(value: Optional[str]) -> Optional[str]:
    """code-scanning #78：known_hosts 落点在入库前收敛，非法值直接 422。

    DB 中该值最终是控制面的 ``mkdir``/``touch``/重写目标（换钥）与 SSH 读取目标，
    等到换钥阶段才失败会把配置错误降级成静默告警。规则不复制——复用
    ``backend.core.ssh_security.normalize_known_hosts_path``。
    """
    try:
        return normalize_known_hosts_path(value or "") or None
    except SshSecurityConfigError as exc:
        raise ValueError(str(exc)) from None


class HostCreate(BaseModel):
    name: str
    ip: str
    ssh_port: int = 22
    ssh_user: Optional[str] = None
    ssh_auth_type: str = "password"
    ssh_key_path: Optional[str] = None
    ssh_password: Optional[str] = None
    ssh_known_hosts_path: Optional[str] = None
    # #908：known_hosts 已有不同主机密钥时，默认拒绝静默替换；
    # 管理员显式置 true 才换钥（审计记录新旧指纹）
    replace_host_key: bool = False

    @field_validator("ssh_known_hosts_path")
    @classmethod
    def _validate_known_hosts_path(cls, value: Optional[str]) -> Optional[str]:
        return _clean_known_hosts_path(value)


class HostUpdate(BaseModel):
    """#950: PUT 以提交字段为准——未提交字段（含密钥认证配置）保持不变。

    编辑表单只发用户改动过的字段（如仅改名称）；复用 HostCreate 会让
    缺省默认值（password/None）无条件覆盖既有密钥认证配置。
    """

    name: Optional[str] = None
    ip: Optional[str] = None
    ssh_port: Optional[int] = None
    ssh_user: Optional[str] = None
    ssh_auth_type: Optional[str] = None
    ssh_key_path: Optional[str] = None
    ssh_password: Optional[str] = None
    ssh_known_hosts_path: Optional[str] = None
    # #908：同 HostCreate.replace_host_key
    replace_host_key: bool = False

    @field_validator("ssh_known_hosts_path")
    @classmethod
    def _validate_known_hosts_path(cls, value: Optional[str]) -> Optional[str]:
        return _clean_known_hosts_path(value)


class HostWatcherAdminStatePatch(BaseModel):
    watcher_admin_active: bool


class HostInstallOptions(BaseModel):
    """Agent 首次安装的目标路径下传（可选，全部缺省时用 ansible group_vars 默认值）。

    站点安装（tools/site_config/agents.py）用这两个键把 site.yaml 声明的路径
    传给既有 ansible 执行链，避免安装出与站点配置不一致的目录布局。
    值由服务端校验（绝对路径、无空白/占位符）并随安装审计留痕。
    """

    # 安装目录 → ansible agent_install_dir（默认 /opt/stability-test-agent）
    agent_install_root: Optional[str] = None
    # 机器本地 AEE 第一落点 → ansible agent_local_aee_root（写入 STP_AEE_LOCAL_ROOT）
    agent_local_aee_root: Optional[str] = None
    # 中心存储挂载点 → ansible agent_nfs_root（写入 STP_AEE_NFS_ROOT）
    agent_nfs_root: Optional[str] = None


class HostInstallIn(BaseModel):
    """POST /hosts/{id}/install 请求体：无字段时与旧的无请求体调用等价。"""

    install_options: Optional[HostInstallOptions] = None


class HostActiveJob(BaseModel):
    """ADR-0021: per-host snapshot of an active Job for the hot-update gate."""
    id: int
    plan_run_id: Optional[int] = None
    plan_id: Optional[int] = None
    device_id: int
    status: str
    started_at: Optional[datetime] = None
    abort_pending: bool = False  # v3: PlanRun.run_context 含 abort_requested


class HostCapabilitySummaryOut(BaseModel):
    """Lightweight host capability matrix item (ADR-0071 §5.2)."""

    capability_id: str
    target_state: str = "unconfigured"
    convergence_stage: str = "unconfigured"
    reported: bool = False
    ready: bool = False
    missing_count: int = 0
    confirmed_at: Optional[datetime] = None


class HostCapabilityStatusOut(BaseModel):
    """Detailed per-capability policy & convergence status (ADR-0071 §5.1–5.2)."""

    capability_id: str
    display_name: str
    target_state: Literal["enabled", "disabled", "unconfigured"]
    convergence_stage: str
    reported: bool = False
    ready: bool = False
    policy_version: int = 0
    allowed_usb_ports: Optional[List[str]] = None
    allowed_egresses: Optional[List[str]] = None
    usbnet_max_devices: Optional[int] = None
    egress_profiles: Optional[Dict[str, Any]] = None
    target_digest: Optional[str] = None
    current_digest: Optional[str] = None
    target_version: Optional[str] = None
    current_version: Optional[str] = None
    missing_items: List[str] = Field(default_factory=list)
    rollback_available: bool = False
    rollback_snapshot_digest: Optional[str] = None
    verify_pubkey_configured: bool = False
    last_error: Optional[str] = None
    last_converged_at: Optional[datetime] = None
    confirmed_at: Optional[datetime] = None
    confirmed_instance_id: Optional[str] = None
    updated_by: Optional[str] = None
    updated_at: Optional[datetime] = None


class HostCapabilityPolicyPutIn(BaseModel):
    """PUT /api/v1/hosts/{id}/capabilities/{cap_id}/policy request payload."""

    model_config = ConfigDict(extra="forbid")

    target_state: Literal["enabled", "disabled", "unconfigured"]
    allowed_usb_ports: Optional[List[str]] = None
    allowed_egresses: Optional[List[str]] = None
    usbnet_max_devices: Optional[int] = Field(default=None, ge=1, le=32)
    egress_profiles: Optional[Dict[str, Any]] = None


class HostCapabilitiesConvergeIn(BaseModel):
    """POST /api/v1/hosts/{id}/capabilities/converge request payload."""

    capabilities: Optional[List[str]] = None
    dry_run: bool = False
    abort_running_jobs: bool = False


class HostCapabilityRollbackIn(BaseModel):
    """POST /api/v1/hosts/{id}/capabilities/{cap_id}/rollback request payload."""

    reason: Optional[str] = Field(default=None, max_length=512)
    target_wrapper_capabilities: Optional[List[str]] = None


class HostCapabilityOutcomeOut(BaseModel):
    """Per-capability convergence/evaluation outcome (ADR-0071 §2.1)."""

    capability_id: str
    target_state: str
    status: str
    error_code: Optional[str] = None
    missing_items: List[str] = Field(default_factory=list)
    message: Optional[str] = None


class HostCapabilitiesMatrixOut(BaseModel):
    """GET /api/v1/hosts/{id}/capabilities response payload."""

    host_id: str
    agent_capabilities: List[str] = Field(default_factory=list)
    capabilities: List[HostCapabilityStatusOut] = Field(default_factory=list)
    active_console_run_id: Optional[str] = None
    active_room: Optional[str] = None


class HostOut(ORMBaseModel):
    # ADR-0038 D6-(a)：交付面字段名 `agent_instance_id`，ORM 属性名为
    # `last_agent_instance_id`——用 validation_alias 桥接（populate_by_name
    # 让两种写法都能构造，先例见 schemas/schedule.py）。
    model_config = ConfigDict(populate_by_name=True)

    id: str
    name: Optional[str] = None
    ip: Optional[str] = None
    ssh_port: Optional[int] = 22
    ssh_user: Optional[str] = None
    ssh_auth_type: Optional[str] = None
    status: str
    watcher_admin_active: bool = True
    last_heartbeat: Optional[datetime] = None
    extra: Dict[str, Any] = {}
    mount_status: Dict[str, Any] = {}
    # #496 / #4117 Q4：列表投影（projection=list）裁剪完整挂载明细后仍保留轻量挂载摘要标量
    mount_anomaly: bool = False
    mount_count: int = 0
    mount_failed_count: int = 0
    # ADR-0019 Phase 3c: 结构化 capacity/health
    capacity: Optional[Dict[str, Any]] = None
    health: Optional[Dict[str, Any]] = None
    # #2983 / S1：控制面 SSH 拓扑对账探针摘要（verdict / topology / strike_open / signals）
    health_probe: Optional[Dict[str, Any]] = None
    # #2972 / S4：Agent 侧 USB/ADB 自愈与持久化熔断状态（state / fuse_open / fuse_reason）
    self_heal: Optional[Dict[str, Any]] = None
    # ADR-0021: hot-update guard — populated only on GET /hosts/{id}.
    active_job_count: int = 0
    active_jobs: List[HostActiveJob] = Field(default_factory=list)
    # ssh-keyscan result on create/update ("ok" | "failed: <reason>" | None).
    host_key_trust: Optional[str] = None
    # 安装态信号（非 HostStatus）：曾成功安装 / 有过心跳 / 有 agent_version。
    # 用于区分「从未安装」与「已装但 OFFLINE」，避免 UI 误显示「首次安装」。
    agent_installed: bool = False
    agent_installed_at: Optional[str] = None
    # Agent version display (protocol semver + git revision traceability)
    agent_protocol_version: Optional[str] = None
    agent_code_revision: Optional[str] = None
    # ADR-0040 D2：Agent 上报的部署身份（内容一致性比对源；站点验收读它）
    agent_artifact_digest: Optional[str] = None
    # ADR-0040 D8 R4：已弃用——host-resources 层退役，Agent 不再上报、控制面不再写；
    # 只回显停写前的存量值，保留一个版本窗口后随删列迁移移除。
    agent_resources_digest: Optional[str] = Field(
        default=None,
        description="Deprecated (ADR-0040 D8 R4): host-resources layer retired; frozen legacy value, no longer written.",
        json_schema_extra={"deprecated": True},
    )
    expected_code_revision: Optional[str] = None
    agent_code_deployed: Optional[str] = None
    agent_code_deployed_at: Optional[str] = None
    agent_code_sync_status: Literal["unknown", "matched", "drift", "pending"] = "unknown"
    # ADR-0038 D6-(a)：身份当前值交付面（换机 = 同 IP 同 id → unretire，
    # boot_id / agent_instance_id 变化在详情与审计可见）。
    boot_id: Optional[str] = None
    agent_instance_id: Optional[str] = Field(
        default=None, validation_alias="last_agent_instance_id",
    )
    # ADR-0038 D1/D4：退役生命周期（retired_at 非空即退役，与 status 正交）
    # 与「已退役但仍在心跳」单次告警的去重时间戳。
    retired_at: Optional[datetime] = None
    retired_by: Optional[str] = None
    retire_reason: Optional[str] = None
    retire_alerted_at: Optional[datetime] = None
    # ADR-0038 v0.3 D9：设备面意图（空置 / 人工清空）——置位后设备面告警
    # 豁免（规则侧 unless），清除即解除；详情页据此渲染徽标。
    emptied_at: Optional[datetime] = None
    emptied_by: Optional[str] = None
    emptied_reason: Optional[str] = None
    # 台账在册（未退役）设备数及最近活跃时间：用于区分「长期空置主机」与
    # 「近期（72h 内）失联的疑似失明主机」（对齐 StabilityHostUsbBlind 口径）。
    ledger_device_count: Optional[int] = None
    ledger_latest_seen_at: Optional[datetime] = None
    # ADR-0071 / B17-U2：Agent 心跳声明的动态能力与主机能力矩阵摘要。
    agent_capabilities: List[str] = Field(default_factory=list)
    capabilities: Dict[str, HostCapabilitySummaryOut] = Field(default_factory=dict)

    @field_validator('extra', 'mount_status', mode='before')
    @classmethod
    def _coerce_none_to_dict(cls, v):
        return v or {}

    @field_validator('agent_capabilities', mode='before')
    @classmethod
    def _coerce_none_to_list(cls, v):
        return list(v) if isinstance(v, (list, tuple)) else []


class HostRetireIn(BaseModel):
    """ADR-0038 D2：退役请求体——原因必填（审计 who/when/reason 的 reason）。"""

    retire_reason: str = Field(min_length=1)


class HostUnretireIn(BaseModel):
    """ADR-0038 D2：解除退役请求体——原因同样必填（与 retire 审计对称）。"""

    retire_reason: str = Field(min_length=1)


class HostDeviceIntentIn(BaseModel):
    """ADR-0038 v0.3 D9.4/D9.5：设备面意图置位请求体——reason 必填。

    意图是设备面告警（UsbBlind / OfflineConcentration）的豁免依据，由人维护、
    可审计、可逆；不带 reason 的置位会让豁免失去「人为有意操作」的复盘锚点
    （#3065 三例的教训）。
    """

    reason: str = Field(min_length=1)


class HostLiteOut(ORMBaseModel):
    id: str
    name: Optional[str] = None
    ip: Optional[str] = None
    status: str


class HostPaginatedResponse(PaginatedResponse):
    """#496 / #4117 Q4：主机分页包络，附带只读动态排序快照令牌以防止跨页重复/漏项。"""

    snapshot_id: Optional[str] = None


class HostFacetsOut(BaseModel):
    """#496 / #4117 B2-2：``GET /api/v1/hosts/facets`` 10 项全局计数模型。"""

    all: int = 0
    online: int = 0
    degraded: int = 0
    offline: int = 0
    usb_anomaly: int = 0
    upgrade_pending: int = 0
    health_anomaly: int = 0
    mount_anomaly: int = 0
    aligned_agent_count: int = 0
    trackable_agent_count: int = 0


class HostSelectionPreviewIn(BaseModel):
    """#496 / #4117 B2-2：``POST /api/v1/hosts/selection-preview`` 跨页选择预览请求体。"""

    include_retired: bool = False
    status: Optional[str] = Field(default=None, max_length=32)
    health_status: Optional[str] = Field(default=None, max_length=32)
    sync_status: Optional[str] = Field(default=None, max_length=32)
    usb_anomaly: Optional[bool] = None
    mount_anomaly: Optional[bool] = None
    q: Optional[str] = Field(default=None, max_length=256)


class HostSelectionPreviewOut(BaseModel):
    """#496 / #4117 B2-2：``POST /api/v1/hosts/selection-preview`` 跨页选择预览响应体。"""

    total_matched: int = 0
    host_ids: List[str] = Field(default_factory=list)
    online_count: int = 0
    offline_count: int = 0
    degraded_count: int = 0
    retired_count: int = 0
    first_install_count: int = 0
    reinstall_count: int = 0
    hot_update_count: int = 0
    flash_prereqs_count: int = 0


HostHotUpdateSkipReason = Literal[
    "retired",
    "offline",
    "not_installed",
    "active_jobs",
    "manual_network_session",
    "precheck_failed",
]


class HostHotUpdatePrecheckIn(BaseModel):
    """``POST /api/v1/hosts/hot-update-precheck`` 批量热更新预检请求体。"""

    host_ids: List[str] = Field(..., min_length=1, max_length=500)

    @field_validator("host_ids", mode="before")
    @classmethod
    def _coerce_host_ids(cls, v: Any) -> Any:
        if not isinstance(v, list):
            return v
        return [str(item).strip() for item in v if item is not None and str(item).strip()]


class HostHotUpdatePrecheckEligibleItem(BaseModel):
    """可进入安全批量热更新队列的主机条目。"""

    host_id: str
    label: str


class HostHotUpdatePrecheckSkippedItem(BaseModel):
    """被安全批量热更新预检跳过的主机条目。"""

    host_id: str
    label: str
    reason: HostHotUpdateSkipReason
    active_job_count: int = 0
    manual_session_count: int = 0


class HostHotUpdatePrecheckOut(BaseModel):
    """``POST /api/v1/hosts/hot-update-precheck`` 批量热更新预检响应体。"""

    eligible: List[HostHotUpdatePrecheckEligibleItem] = Field(default_factory=list)
    skipped: List[HostHotUpdatePrecheckSkippedItem] = Field(default_factory=list)


class HeartbeatIn(BaseModel):
    host_id: str
    status: Literal["ONLINE", "OFFLINE", "DEGRADED"]
    script_catalog_version: str = ""
    mount_status: Dict[str, Any] = Field(default_factory=dict)
    extra: Dict[str, Any] = Field(default_factory=dict)
    host: Optional[Dict[str, Any]] = None
    devices: List[Dict[str, Any]] = Field(default_factory=list)
    capacity: Optional[Dict[str, Any]] = None  # ADR-0019 Phase 1
    health: Optional[Dict[str, Any]] = None    # ADR-0019 Phase 3c
    agent_instance_id: str = ""   # ADR-0019 Phase 3a
    boot_id: str = ""             # ADR-0019 Phase 3a
    agent_version: Optional[str] = None  # ADR-0020 preflight data source
    agent_code_revision: Optional[str] = None  # git short SHA from agent VERSION file
    agent_artifact_digest: str = ""  # ADR-0040 D2: deployed artifact digest from agent ARTIFACT_DIGEST file
    # ADR-0040 D8 R4：旧 Agent 仍会带这个键——照收（不 422）但控制面忽略，新 Agent 不再发送。
    agent_resources_digest: str = ""
    # #4044：当前 Agent 构建显式声明的能力。缺键/空列表都是权威的「无能力」，
    # 控制面每拍覆盖旧值——旧 Agent 回退不能沿用上一实例的能力证明。
    capabilities: Optional[List[str]] = None
    # ADR-0066 D2.7 / D6.3 / B13 U1：宿主 USB 反向供网硬上限与冷却时间屏障
    usbnet_max_devices: Optional[int] = None
    usbnet_min_allowed_iat_by_egress: Optional[Dict[str, int]] = None

    @field_validator('host_id', mode='before')
    @classmethod
    def coerce_str(cls, v):
        return str(v)
