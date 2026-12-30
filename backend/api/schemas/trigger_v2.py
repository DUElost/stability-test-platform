"""V2-S5 无前端触发 API（catalog / devices / preview / dispatch）Pydantic v2 Schema（#4683 v1.3 / #4686 / #4687）。

全部响应经 ``ApiResponse[具体模型]`` 包装；请求模型使用 ``extra="forbid"`` 拒绝未声明字段
（含任何凭据/密码字段）。所有对外返回的字段均属于独立收窄的安全白名单，不含
``router_ip``、明文 ``password``、内网 IP/网段或 ``nats://`` URL。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


# ── 请求模型 ────────────────────────────────────────────────────────────────


class TriggerV2StepIn(BaseModel):
    """原生六阶段声明中的单个步骤（宽松输入形态，服务层统一规范化）。"""

    model_config = ConfigDict(extra="forbid")

    step_id: Optional[str] = Field(default=None, max_length=128)
    stage: Optional[str] = Field(
        default=None,
        max_length=64,
        description="阶段名（规范 Proto 枚举名或短别称，如 WORKFLOW_STAGE_PRE_TEST）",
    )
    sort_order: Optional[int] = None
    enabled: Optional[bool] = None
    action_kind: Optional[str] = Field(
        default=None,
        max_length=64,
        description="ACTION_KIND_BUILTIN / ACTION_KIND_SCRIPT（可省略，按 action 前缀推断）",
    )
    action_name: Optional[str] = Field(default=None, max_length=128)
    action_version: Optional[str] = Field(default=None, max_length=64)
    action: Optional[str] = Field(
        default=None,
        max_length=192,
        description="<kind>:<name>（输入可带 @version，编译输出恒为裸 action）",
    )
    params: Optional[dict[str, Any]] = None
    timeout_seconds: Optional[int] = Field(default=None, ge=0, le=7_776_000)
    interval_seconds: Optional[int] = Field(default=None, ge=0, le=7_776_000)
    non_fatal: Optional[bool] = None
    requires_agent_capabilities: Optional[list[str]] = None


class TriggerV2PreviewIn(BaseModel):
    """``POST /api/v2/triggers/preview`` 请求体（零副作用干跑预检）。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["declarative", "plan_id"] = "declarative"
    plan_id: Optional[int] = Field(default=None, ge=1)
    specialty_key: Optional[str] = Field(default=None, max_length=64)
    project_id: Optional[int] = Field(default=None, ge=1)
    device_ids: list[int] = Field(default_factory=list)
    serials: list[str] = Field(default_factory=list)
    steps: list[TriggerV2StepIn] = Field(default_factory=list)
    network_pool_id: Optional[int] = Field(default=None, ge=1)
    suite_id: Optional[int] = Field(default=None, ge=1)
    firmware_object_key: Optional[str] = Field(default=None, max_length=1024)
    firmware_manifest_sha256: Optional[str] = Field(default=None, max_length=128)
    vbus_slot: Optional[str] = Field(default=None, max_length=128)
    timeout_seconds: Optional[int] = Field(default=None, ge=1, le=2_592_000)
    skip_disarm: Optional[bool] = Field(
        default=None,
        description="禁止字段：V2 触发恒保留 Stage 5A 解除义务，任何非空取值返回 422",
    )


class TriggerDispatchIn(TriggerV2PreviewIn):
    """``POST /api/v2/triggers/dispatch`` 请求体（preview 同构参数 + 确认指纹 + 可选幂等键）。"""

    confirmation_fingerprint: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="来自 /preview 的不可变确认指纹（stp-v2-trigger-v1:<64hex>）",
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        max_length=128,
        description="按用户作用域隔离的幂等键（24h 有界判重窗）",
    )


# ── catalog ─────────────────────────────────────────────────────────────────


class TriggerCatalogProjectOut(BaseModel):
    id: int
    project_key: str
    display_name: str
    jira_project_key: Optional[str] = None
    customer: Optional[str] = None
    source: str = "USER"
    status: str = "ACTIVE"
    log_profile_version: int = 0


class TriggerCatalogStandardPrestepOut(BaseModel):
    stage: str
    script_name: str
    recommended_min_version: str
    default_timeout_seconds: int = 120
    default_retry: int = 1
    default_params: dict[str, Any] = Field(default_factory=dict)


class TriggerCatalogSpecialtyOut(BaseModel):
    id: Optional[int] = None
    key: str
    display_name: str
    sort_order: int = 0
    requires_standard_presteps: bool = False
    offline_expected: bool = False
    default_template: Optional[str] = None
    standard_presteps: list[TriggerCatalogStandardPrestepOut] = Field(default_factory=list)


class TriggerCatalogScriptVersionOut(BaseModel):
    version: str
    script_type: str = "python"
    content_sha256: str = ""
    package_sha256: Optional[str] = None
    capabilities: list[str] = Field(default_factory=list)
    is_active: bool = True


class TriggerCatalogScriptOut(BaseModel):
    name: str
    display_name: Optional[str] = None
    category: Optional[str] = None
    active_versions: list[TriggerCatalogScriptVersionOut] = Field(default_factory=list)


class TriggerCatalogNetworkPoolOut(BaseModel):
    id: int
    name: str
    resource_type: str = "wifi"
    egress: str = "direct"
    ssid: Optional[str] = None
    band: Optional[str] = None
    max_devices_per_host: Optional[int] = None
    max_concurrent_devices: int = 0
    active_devices: int = 0
    available_capacity: int = 0


class TriggerCatalogSuiteOut(BaseModel):
    id: int
    name: str
    display_name: Optional[str] = None
    project_id: Optional[int] = None
    is_active: bool = True
    case_count: int = 0


class TriggerCatalogOut(BaseModel):
    """``GET /api/v2/triggers/catalog`` 响应（``STP_V2_*=0`` 时 200 降级）。"""

    v2_enabled: bool = True
    degraded: bool = False
    degraded_code: Optional[str] = None
    generated_at: Optional[str] = None
    projects: list[TriggerCatalogProjectOut] = Field(default_factory=list)
    specialties: list[TriggerCatalogSpecialtyOut] = Field(default_factory=list)
    scripts: list[TriggerCatalogScriptOut] = Field(default_factory=list)
    network_pools: list[TriggerCatalogNetworkPoolOut] = Field(default_factory=list)
    mtbf_suites: list[TriggerCatalogSuiteOut] = Field(default_factory=list)
    builtin_actions: list[str] = Field(default_factory=list)


# ── devices ─────────────────────────────────────────────────────────────────


class TriggerDeviceLeaseOut(BaseModel):
    lease_id: int
    lease_type: str
    status: str
    job_id: Optional[int] = None
    lease_generation: int = 0


class TriggerDeviceOut(BaseModel):
    device_id: int
    serial: str
    model: Optional[str] = None
    platform: Optional[str] = None
    build_display_id: Optional[str] = None
    status: str = ""
    device_online: bool = False
    host_id: Optional[str] = None
    host_online: bool = False
    host_v2_capable: bool = False
    available: bool = False
    availability: str = "blocked"
    blocking_reasons: list[str] = Field(default_factory=list)
    device_return_debt_open: bool = False
    open_debt_families: list[str] = Field(default_factory=list)
    maintenance_lease: bool = False
    active_lease: Optional[TriggerDeviceLeaseOut] = None
    queued_plan_runs: list[int] = Field(default_factory=list)
    lease_generation: int = 0
    vbus_slot_count: Optional[int] = None
    adb_state: Optional[str] = None
    adb_connected: Optional[bool] = None
    last_seen: Optional[str] = None


class TriggerDevicesOut(BaseModel):
    """``GET /api/v2/triggers/devices`` 响应（``STP_V2_*=0`` 时 200 降级）。"""

    v2_enabled: bool = True
    kv_available: bool = False
    degraded: bool = False
    degraded_code: Optional[str] = None
    generated_at: Optional[str] = None
    total: int = 0
    devices: list[TriggerDeviceOut] = Field(default_factory=list)


# ── preview ─────────────────────────────────────────────────────────────────


class TriggerV2StepOut(BaseModel):
    """唯一规范 ``v2_steps`` 元素（与 ``admission_v2.compile_v2_steps`` 完全同构）。"""

    step_id: str
    stage: str
    sort_order: int = 0
    enabled: bool = True
    action_kind: str
    action_name: str
    action_version: str = ""
    action: str
    params: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: Optional[int] = None
    interval_seconds: Optional[int] = None
    non_fatal: Optional[bool] = None
    requires_agent_capabilities: Optional[list[str]] = None


class TriggerResolvedDeviceOut(BaseModel):
    device_id: int
    serial: str
    host_id: Optional[str] = None
    host_online: bool = False
    host_v2_capable: bool = False
    device_online: bool = False
    lease_generation: int = 0
    available: bool = False
    availability: str = "blocked"
    blocking_reasons: list[str] = Field(default_factory=list)
    device_return_debt_open: bool = False
    open_debt_families: list[str] = Field(default_factory=list)
    maintenance_lease: bool = False
    active_lease: Optional[TriggerDeviceLeaseOut] = None
    queued_plan_runs: list[int] = Field(default_factory=list)


class TriggerExcludedDeviceOut(BaseModel):
    device_id: Optional[int] = None
    serial: Optional[str] = None
    reason: str
    detail: Optional[str] = None


class TriggerHostReadinessOut(BaseModel):
    host_id: str
    host_online: bool = False
    host_v2_capable: bool = False
    device_count: int = 0
    blocking_reasons: list[str] = Field(default_factory=list)


class TriggerBlockerOut(BaseModel):
    code: str
    message: str
    device_id: Optional[int] = None
    serial: Optional[str] = None
    host_id: Optional[str] = None


class TriggerConfirmationItemOut(BaseModel):
    code: str
    title: str
    detail: str
    severity: str = "info"


class TriggerV2PreviewOut(BaseModel):
    """``POST /api/v2/triggers/preview`` 响应（零 DB 写入、零 NATS 发布）。"""

    v2_enabled: bool = True
    mode: str = "declarative"
    workflow_version: int = 2
    generated_at: Optional[str] = None
    specialty_key: Optional[str] = None
    specialty_display_name: Optional[str] = None
    project_id: Optional[int] = None
    project_key: Optional[str] = None
    project_log_profile_version: Optional[int] = None
    plan_id: Optional[int] = None
    network_pool_id: Optional[int] = None
    network_pool_name: Optional[str] = None
    suite_id: Optional[int] = None
    suite_name: Optional[str] = None
    firmware_object_key: Optional[str] = None
    firmware_manifest_sha256: Optional[str] = None
    vbus_slot: Optional[str] = None
    timeout_seconds: int = 0
    v2_steps: list[TriggerV2StepOut] = Field(default_factory=list)
    plan_snapshot: dict[str, Any] = Field(default_factory=dict)
    run_context: dict[str, Any] = Field(default_factory=dict)
    resolved_devices: list[TriggerResolvedDeviceOut] = Field(default_factory=list)
    excluded_devices: list[TriggerExcludedDeviceOut] = Field(default_factory=list)
    host_readiness: list[TriggerHostReadinessOut] = Field(default_factory=list)
    fatal_blockers: list[TriggerBlockerOut] = Field(default_factory=list)
    queueable_blockers: list[TriggerBlockerOut] = Field(default_factory=list)
    warnings: list[TriggerBlockerOut] = Field(default_factory=list)
    confirmation_items: list[TriggerConfirmationItemOut] = Field(default_factory=list)
    confirmation_fingerprint: Optional[str] = None
    monitor_url_template: str = "/execution/plan-runs/{plan_run_id}?section=monitoring"
    delivery_url_template: str = "/execution/plan-runs/{plan_run_id}?section=delivery"


# ── dispatch ────────────────────────────────────────────────────────────────


class TriggerDispatchOut(BaseModel):
    """``POST /api/v2/triggers/dispatch`` 响应（脱敏；严禁回吐凭据或 409 新指纹）。"""

    v2_enabled: bool = True
    workflow_version: int = 2
    specialty_key: Optional[str] = None
    plan_id: Optional[int] = None
    plan_run_id: int
    root_plan_run_id: int
    status: str
    idempotent_replay: bool = False
    confirmation_fingerprint: Optional[str] = None
    idempotency_key: Optional[str] = None
    enqueued_at: Optional[str] = None
    monitor_url: str
    delivery_url: str
