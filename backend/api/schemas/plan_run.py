"""PlanRun / Job / Watcher 相关的响应与请求 schema。

从 backend/api/routes/plan_runs.py 抽出 —— 该文件曾有 3151 行,其中 25 个
BaseModel 内联其中,而 backend/api/schemas/ 这个专门的包基本闲置。

类名与字段一律未改动,但 **OpenAPI component 名称变了**:`PlanRunOut` 在
`routes/plans.py` 里还有一个同名、字段不同的定义,FastAPI 只能靠模块路径
消歧,于是搬家后 key 从 `backend__api__routes__plan_runs__PlanRunOut` 变成
`backend__api__schemas__plan_run__PlanRunOut`。

#82 已解决:本模块的详情版改名 `PlanRunDetailOut`,`routes/plans.py` 的摘要版
改名 `PlanRunSummaryOut`,component key 不再依赖模块路径。

对本仓无影响 —— 前端类型是手写维护的 `frontend/src/utils/api/types.ts`
(见 CLAUDE.md「前端类型权威源」),不从 OpenAPI 生成。

若将来接入 OpenAPI 代码生成:唯一可靠的办法是**合并或重命名**这两个模型 ——
只要同名冲突还在,FastAPI 就会加模块路径前缀,component key 也就随文件位置
浮动。设 `model_config` 的 title 没用(实测只改 schema 内部的 title 字段,
key 仍是 `<module>__PlanRunOut`);曾在这里写过那个建议,以此更正。详见 #82。
"""
from __future__ import annotations

from typing import Literal, Optional

from backend.api.schemas.plan_parameter_projection import ParameterProjection

from pydantic import BaseModel, ConfigDict, Field

from backend.api.schemas.dedup import DedupSkippedHostOut

PlanRunChainRoleLiteral = Literal[
    "root",
    "sequence",
    "catchup",
    "fallback",
    "append",
    "manual_attach",
]
TargetDeviceScopeLiteral = Literal[
    "all",
    "succeeded_only",
    "failed_only",
    "manual_subset",
    "survivors",
]


class StepTraceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: int
    step_id: str
    stage: str
    event_type: str
    status: str
    output: Optional[str] = None
    error_message: Optional[str] = None
    exit_code: Optional[int] = None
    metadata: Optional[dict] = None
    original_ts: str
    created_at: str


class JobInstanceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    plan_run_id: Optional[int] = None
    plan_id: Optional[int] = None
    device_id: int
    device_serial: Optional[str] = None
    host_id: Optional[str] = None
    status: str
    status_reason: Optional[str] = None
    # ADR-0026 §3: sub-state for recycler clocks / permit+barrier observability.
    execution_state: Optional[str] = None
    last_execution_heartbeat_at: Optional[str] = None
    last_progress_at: Optional[str] = None
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    created_at: Optional[str] = None
    # ADR-0061 D4 / #3723 U2：按专项解除结果（六值 + 证据）
    disarm_results: Optional[dict] = None
    step_traces: list[StepTraceOut] = []


class PlanRunDetailOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    plan_id: int
    status: str
    run_type: str
    triggered_by: Optional[str] = None
    started_at: str
    ended_at: Optional[str] = None
    result_summary: Optional[dict] = None
    # ADR-0021: dispatch gate progress lives under run_context.precheck.
    run_context: Optional[dict] = None
    plan_snapshot: Optional[dict] = None
    parent_plan_run_id: Optional[int] = None
    root_plan_run_id: Optional[int] = None
    chain_index: int = 0
    next_plan_triggered: bool = False
    # ADR-0070 / B15 U1：子计划树契约字段（详情装配在 U2 接树读接口时透出真值）。
    chain_role: PlanRunChainRoleLiteral = "root"
    target_device_scope: Optional[TargetDeviceScopeLiteral] = None
    fallback_plan_triggered: bool = False
    plan_name: Optional[str] = None
    # ADR-0029：归属项目（plan_run 快照，F2 口径）。Plan 改归属不影响历史 Run。
    project_key: Optional[str] = None
    # ADR-0072 D2.2 / ADR-0079 D1：冻结快照优先的规范化专项键，驱动前端专项视图插槽。
    specialty_key: Optional[str] = None
    capabilities: Optional[dict] = None
    jobs: list[JobInstanceOut] = []
    # 列表/详情「设备」列：distinct JobInstance.device_id（#747）
    device_count: int = 0
    # ── ADR-0026: admission-queue observability (NULL for legacy runs) ──
    queue_reason: Optional[str] = None
    enqueued_at: Optional[str] = None
    next_admission_at: Optional[str] = None
    priority: int = 0
    # #3653 U1：详情带 L2 投影；列表保持 null，不在列表路径上计算。
    parameter_projection: Optional[ParameterProjection] = None
    # ADR-0065 / B12 U2：只读 finishing 投影（持久化 status 仍为 RUNNING）
    ui_status: Optional[str] = None
    finishing_kind_counts: Optional[dict] = None
    finishing_deadline_at: Optional[str] = None


class PlanRunListStatsOut(BaseModel):
    """项目/Plan 作用域内的 KPI 计数（不受 status/q 筛影响）。"""

    total: int
    running: int
    failed: int


# ── GET /plan-runs/{id}/summary · .../jobs/{id}/artifacts（#1520 正规化）──────


class PlanRunJobsSummaryOut(BaseModel):
    """``GET /plan-runs/{id}/summary`` 的 Job 状态聚合。

    命名与 ``routes/plans.py`` 的 ``PlanRunSummaryOut``（**Plan 视角的 run 摘要行**）
    刻意区分——#82 的教训：同名模型会把 OpenAPI component key 逼回模块路径消歧。
    形状由 ``services/plan_run_summary`` 产出；TS 对拍 = ``types.ts::PlanRunSummary``。
    """

    plan_run_id: int
    status: str
    # #2623：日志页需要它做标题（此前只能拉整份 detail 才拿到 → 510 job 时 98.9% 字节无人读）。
    # 口径与 detail 同源：`services/plan_run_read_common.resolve_plan_name`（现查 Plan.name）。
    plan_name: Optional[str] = None
    total_jobs: int
    status_counts: dict[str, int]
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    result_summary: Optional[dict] = None


# ── 写侧摘要（#1520 形状系列：abort / retry-dispatch / archive 的 dict→模型）────


class PlanRunAbortSummaryOut(BaseModel):
    """``abort_plan_run`` 的分支摘要（响应键集合**恒在**）。

    历史上 QUEUED/PRECHECK 终态分支不返回 ``abort_requested_jobs`` 键——
    正规化后统一为 presence + 真实值（该分支恒 ``[]``：无 job 可请求，与写入
    ``run_context.abort_requested.requested_job_ids=[]`` 同事实）。这是对
    #2089（``released_leases`` 恒 0 却被承诺）教训的**正向**应用：不是把幻影
    字段留缺口感知，而是让「空」由值表达。
    TS 对拍 = ``types.ts::PlanRunAbortResult``。
    """

    plan_run_id: int
    status: str
    phase: str
    aborted_jobs: list[int] = Field(default_factory=list)
    abort_requested_jobs: list[int] = Field(default_factory=list)
    # ADR-0065 / B12 U4
    already_terminal: bool = False
    force_requested_before_complete_settled: bool = False
    force_unsupported_hosts: list[str] = Field(default_factory=list)


class PlanRunDispatchRetrySummaryOut(BaseModel):
    """``retry_plan_run_dispatch`` 摘要。TS 对拍 = ``types.ts::PlanRunDispatchRetryResult``。"""

    plan_run_id: int
    status: str
    dispatch_state: dict


class PlanRunArchiveTriggerOut(BaseModel):
    """``POST /plan-runs/{id}/archive`` 触发摘要（admin/ops 面，前端暂无消费者）。

    跳过位复用 dedup 的 ``DedupSkippedHostOut``（与 scan-now 同族形态，单一来源）。
    """

    plan_run_id: int
    archived_now: bool
    triggered_hosts: list[str]
    skipped_offline: list[DedupSkippedHostOut] = Field(default_factory=list)
    skipped_retired: list[DedupSkippedHostOut] = Field(default_factory=list)


class PlanRunJobArtifactOut(BaseModel):
    """``GET /plan-runs/{run}/jobs/{job}/artifacts`` 单条产物登记。

    TS 对拍 = ``types.ts::JobArtifactEntry``（``filename`` 由 storage_uri 尾段派生）。
    """

    id: int
    job_id: int
    filename: Optional[str] = None
    artifact_type: str
    size_bytes: Optional[int] = None
    checksum: Optional[str] = None
    created_at: Optional[str] = None


class PlanRunListPageOut(BaseModel):
    """GET /plan-runs 分页壳；items 为当前页，total 为筛后总数。"""

    items: list[PlanRunDetailOut]
    total: int
    skip: int
    limit: int
    stats: PlanRunListStatsOut


class PlanRunAbortIn(BaseModel):
    reason: Optional[str] = None
    force: bool = False


class JobManualActionIn(BaseModel):
    reason: Optional[str] = None


class JobManualActionOut(BaseModel):
    job_id: int
    plan_run_id: int
    action: str          # 'manual_retry' | 'manual_exit'
    status: str          # job status after the action
    manual_action: Optional[str] = None
    next_retry_at: Optional[str] = None
    current_failure_streak: int = 0


class ChainNodeOut(BaseModel):
    plan_id: int
    plan_name: Optional[str] = None
    plan_run_id: Optional[int] = None
    status: str                        # PlanRun.status 或 'pending'(尚未触发)
    chain_index: int
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    duration_seconds: Optional[float] = None
    failed_jobs: Optional[int] = None  # ADR-0048：失败设备台数事实（取代 pass_rate）
    is_current: bool = False
    is_blocked: bool = False
    block_reason: Optional[str] = None


class PlanChainOut(BaseModel):
    plan_run_id: int
    root_plan_run_id: int
    nodes: list[ChainNodeOut]


class StageStepOut(BaseModel):
    step_key: str
    script_name: str
    # #3350（ADR-0023 D2）：快照里的脚本身份。旧快照缺该键 → None（前端显示 —）
    script_version: Optional[str] = None
    stage: str
    sort_order: int
    device_total: int                  # = PlanRun jobs 总数
    device_succeeded: int              # event_type=COMPLETED + status=COMPLETED
    device_failed: int                 # event_type=FAILED or status=FAILED
    device_skipped: int = 0            # v3: event_type=COMPLETED + status=SKIPPED
    device_running: int                # = max(0, total - succeeded - failed - skipped)


class StageOut(BaseModel):
    stage: str                         # init / patrol / teardown
    status: str                        # pending / running / completed / failed / skipped
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    duration_seconds: Optional[float] = None
    device_total: int
    device_succeeded: int = 0
    device_failed: int = 0
    device_skipped: int = 0            # v3: summed from steps
    # patrol 专属(从 JobInstance.patrol_*_cycle_count 聚合)
    patrol_cycle_index: Optional[int] = None
    patrol_active_devices: Optional[int] = None
    patrol_interval_seconds: Optional[int] = None
    steps: list[StageStepOut] = []


class PlanRunTimelineOut(BaseModel):
    plan_run_id: int
    current_stage: str                 # init / patrol / teardown / done / pending
    stages: list[StageOut]
    aborted_job_count: int = 0         # v3: ABORTED jobs 计数 (顶层 banner 用)
    triggered_at: str
    triggered_by: Optional[str] = None
    run_type: str
    plan_name: Optional[str] = None


class EventOut(BaseModel):
    ts: str
    stage: str                         # init/patrol/teardown/system/trigger
    severity: str                      # ok/info/warn/err
    category: str                      # step / log_signal / audit / system / trigger
    title: str
    description: str = ""
    job_id: Optional[int] = None
    device_id: Optional[int] = None
    device_serial: Optional[str] = None
    ref: Optional[dict] = None         # {type, id} — 用于跳转 step_trace / log_signal
    # #3350（ADR-0023 D2）：仅 category=step 的事件带脚本身份（从 plan_snapshot
    # 查表派生）；trigger/system/log_signal/audit 类恒 None
    script_name: Optional[str] = None
    script_version: Optional[str] = None


class PlanRunEventsOut(BaseModel):
    plan_run_id: int
    events: list[EventOut]
    total: int                         # 当前过滤条件下的总数(facets 后)
    facets: dict                       # {by_stage: {...}, by_severity: {...}}


class DeviceMatrixItem(BaseModel):
    device_id: int
    device_serial: Optional[str] = None
    device_model: Optional[str] = None
    host_id: Optional[str] = None
    job_id: int
    job_status: str
    # completed/running/failed/aborted/risk/backoff/pending/unknown/finishing
    ui_status: str
    current_stage: str
    current_step: Optional[str] = None
    patrol_cycle_count: int = 0
    patrol_success_cycle_count: int = 0
    patrol_failed_cycle_count: int = 0
    current_failure_streak: int = 0
    next_retry_at: Optional[str] = None
    manual_action: Optional[str] = None
    log_signal_count: int = 0
    last_heartbeat_at: Optional[str] = None
    started_at: Optional[str] = None
    created_at: Optional[str] = None
    ended_at: Optional[str] = None
    status_reason: Optional[str] = None   # ADR-0021: pending_timeout / agent never claimed / etc.
    grace_remaining_seconds: Optional[int] = None
    pending_claim_remaining_seconds: Optional[int] = None
    pending_claim_deadline_at: Optional[str] = None
    # ADR-0069 D4.1 / #4276 U4：PENDING 排队子原因投影（刷机通道排队为 "flash_lane"）。
    pending_reason: Optional[str] = None
    heartbeat_deadline_at: Optional[str] = None
    is_stuck: bool = False
    busy_reason: Optional[str] = None
    busy_lease_job_id: Optional[int] = None
    device_link_status: str = "unknown"   # online | offline | adb_error | host_offline | unknown
    # running | backoff | pending | completed | failed | aborted | unknown | finishing
    job_exec_status: str = "unknown"
    adb_state: Optional[str] = None
    adb_connected: Optional[bool] = None
    capabilities: Optional[dict] = None
    # #3350（ADR-0023 D2）：current_step 在 plan_snapshot.steps 里查到的脚本身份
    # （current_step 来自巡检心跳，按 patrol 段查表）；查不到 → None
    current_script_name: Optional[str] = None
    current_script_version: Optional[str] = None
    # ADR-0061 D4.4 / #3723 U6：按专项解除结果（六值 + 证据），运行详情抽屉展示。
    disarm_results: Optional[dict] = None
    # ADR-0065 / B12 U2：分页表与 Job 详情子类型明细（Minimap 严禁携带）
    finishing_kind: Optional[str] = None
    finishing_trigger: Optional[str] = None
    finishing_deadline_at: Optional[str] = None
    # #4468 / ADR-0079 D4：平台底座环境遥测（运行期最低电量与 USB 供电档位；Minimap 严禁携带）
    min_battery_level: Optional[int] = None
    min_battery_at: Optional[str] = None
    usb_current_max_ma: Optional[int] = None
    usb_power_type: Optional[str] = None


class PlanRunDevicesOut(BaseModel):
    plan_run_id: int
    total: int
    # #83 / #4117 B2-3：当前筛选条件下的精确匹配数（严禁覆盖 total 的 PlanRun 全集口径）
    filtered_total: int = 0
    # Job 执行投影(与设备连接正交):含 finishing
    by_status: dict
    # 设备 ADB / Host 可达性:{all/online/offline/adb_error/host_offline/unknown: int}
    by_link_status: dict = {}
    by_host: dict                      # {host_id: int}
    devices: list[DeviceMatrixItem]


class PlanRunMinimapDeviceOut(BaseModel):
    """#83 / #4117 B2-3 / ADR-0065 D1.5：Minimap 轻量精确 7 字段（不含子类型）。

    ``job_exec_status`` 词表含 ``finishing``；严禁新增 finishing_kind / trigger / deadline。
    """

    job_id: int
    device_id: int
    device_serial: Optional[str] = None
    host_id: Optional[str] = None
    job_exec_status: str
    device_link_status: str
    log_signal_count: int = 0


class PlanRunMinimapFacetsOut(BaseModel):
    """#83 / #4117 B2-3：Minimap 全集聚合计数。"""

    total: int = 0
    by_status: dict = Field(default_factory=dict)
    by_link_status: dict = Field(default_factory=dict)
    by_host: dict = Field(default_factory=dict)


class PlanRunDevicesMinimapOut(BaseModel):
    """``GET /api/v1/plan-runs/{run_id}/devices/minimap`` 响应模型。"""

    plan_run_id: int
    facets: PlanRunMinimapFacetsOut
    hosts: dict = Field(default_factory=dict)
    stuck_job_ids: list[int] = Field(default_factory=list)
    offline_failed_job_ids: list[int] = Field(default_factory=list)
    offline_expected: bool = False
    devices: list[PlanRunMinimapDeviceOut] = Field(default_factory=list)


class PlanRunJobDetailOut(DeviceMatrixItem):
    """``GET /api/v1/plan-runs/{run_id}/jobs/{job_id}`` 单机完整详情模型。"""

    plan_run_id: int
    host_name: Optional[str] = None
    watcher_capability: Optional[str] = None
    execution_state: Optional[str] = None
    last_execution_heartbeat_at: Optional[str] = None
    last_progress_at: Optional[str] = None
    step_trace_count: int = 0
    artifact_count: int = 0
    # ADR-0065 D5.1–D5.3 / #4206 U7：只读透出终态摘要布尔（来自 RUN_COMPLETE
    # StepTrace.output.update）；缺省/不可解析时为 null。严禁写入 Minimap 7 字段。
    completed_during_abort_drain: Optional[bool] = None
    atomic_group_completed: Optional[bool] = None


class PlanRunJobTraceItemOut(BaseModel):
    """单 Job 阶段时间线条目（有上限子查询，带截断版 output 预览）。"""

    id: int
    stage: str
    step_id: str
    event_type: str
    status: str
    exit_code: Optional[int] = None
    error_message: Optional[str] = None
    # #4467 / ADR-0079：按需展开查看的有界步骤输出预览（≤2048 字符，不含大段全量日志）。
    has_output: bool = False
    output_preview: Optional[str] = None
    script_name: Optional[str] = None
    script_version: Optional[str] = None
    original_ts: str
    created_at: str


class PlanRunJobTimelineOut(BaseModel):
    """``GET /api/v1/plan-runs/{run_id}/jobs/{job_id}/timeline`` 响应模型。"""

    plan_run_id: int
    job_id: int
    total: int
    skip: int
    limit: int
    items: list[PlanRunJobTraceItemOut] = Field(default_factory=list)


class PlanRunJobWatcherSignalItemOut(BaseModel):
    """单 Job Watcher 异常明细条目（有上限子查询，不含原始日志全文）。"""

    id: int
    seq_no: int
    category: str
    source: str
    detected_at: str
    received_at: str
    path_on_device: str
    artifact_uri: Optional[str] = None
    device_log_event_id: Optional[str] = None
    size_bytes: Optional[int] = None


class PlanRunJobWatcherSignalsOut(BaseModel):
    """``GET /api/v1/plan-runs/{run_id}/jobs/{job_id}/watcher-signals`` 响应模型。"""

    plan_run_id: int
    job_id: int
    total: int
    skip: int
    limit: int
    items: list[PlanRunJobWatcherSignalItemOut] = Field(default_factory=list)


class WatcherCategoryOut(BaseModel):
    category: str
    count: int
    affected_device_count: int
    trend_change: int                  # 当前窗口 - 上一窗口同长度
    latest_device_serial: Optional[str] = None
    latest_detected_at: Optional[str] = None


class WatcherPlatformBucketOut(BaseModel):
    platform: str
    categories: list[WatcherCategoryOut]
    total: int
    affected_device_count: int
    running_device_count: int = 0
    participating_device_count: int = 0
    # R4-b b1（2026-09-15 裁决）：该平台是否有采集实现。False → 前端显示
    # 「平台未支持」，区分「没有异常」与「平台未支持」。判定见
    # backend/core/dedup_platform.has_collection_impl。
    reconciler_supported: bool = True


class PackageStatOut(BaseModel):
    package_name: str                 # 空/缺失统一归 "unknown"
    crash_count: int                  # category=AEE 且 event_type=CRASH(按 nfs_path 去重)
    vendor_crash_count: int           # category=VENDOR_AEE 同条件
    anr_count: int                    # category=ANR OR extra.event_type='ANR'
    latest_detected_at: Optional[str] = None


class AeeBreakdownOut(BaseModel):
    crash_count: int                  # COUNT(DISTINCT extra->>'nfs_path') under AEE+CRASH
    vendor_crash_count: int           # 同上,VENDOR_AEE+CRASH(与 crash_count 互斥)
    anr_count: int                    # COUNT(DISTINCT extra->>'nfs_path') under ANR
    packages: list[str]               # distinct package_name(已合并 unknown 桶)
    by_package: list[PackageStatOut]  # 按 crash + vendor_crash + anr 总数降序


class PackageSubtypeCountOut(BaseModel):
    subtype: str
    # #1956：同一 subtype 可能同时来自不同平台分组（例如 AEE 的 ANR 与 UNIVIEW 的 ANR），
    # 因此带上 group，前端据此上色/合并，避免把展锐 ANR 混进 MTK 的 ANR 桶。
    group: str = "AEE"
    count: int


class SubtypeDistributionOut(BaseModel):
    subtype: str
    group: str
    count: int
    share: float


class PackageRankingOut(BaseModel):
    package_name: str
    total_count: int
    affected_device_count: int
    latest_detected_at: Optional[str] = None
    subtype_breakdown: list[PackageSubtypeCountOut] = []


class AeeDashboardSectionOut(BaseModel):
    total_events: int = 0
    affected_device_count: int = 0
    top_package_name: Optional[str] = None
    top_subtype: Optional[str] = None
    subtype_distribution: list[SubtypeDistributionOut] = []
    package_ranking: list[PackageRankingOut] = []


class WatcherAgentOpsMetrics(BaseModel):
    pruned_total: int = 0
    local_disk_usage_pct: Optional[float] = None
    spill_cycles: int = 0
    spilled_total: int = 0


class WatcherSignalLinkStatsOut(BaseModel):
    """Signal↔DLE link health for this PlanRun (#528).

    ``link_rate`` counts every AEE/VENDOR_AEE signal, so it also drops for
    events that were never archived — it is not a failure rate. Use
    ``fixable_link_rate`` for alerting: it only considers signals whose DLE
    exists but is not linked, which is the sole genuine failure bucket.
    """
    total_signals: int = 0
    linked_signals: int = 0
    unlinked_linkable: int = 0
    signal_only_signals: int = 0
    link_rate: float = 1.0
    not_yet_archived: int = 0
    unlinkable: int = 0
    unlinked_fixable: int = 0
    fixable_link_rate: float = 1.0


class WatcherArchiveOut(BaseModel):
    ops_metrics: WatcherAgentOpsMetrics = Field(default_factory=WatcherAgentOpsMetrics)
    scan_status: Optional[str] = None
    scan_triggered_at: Optional[str] = None
    signaled_jobs: int = 0
    pending_jobs: int = 0
    failed_jobs: int = 0
    link_stats: Optional[WatcherSignalLinkStatsOut] = None


class WatcherSummaryOut(BaseModel):
    plan_run_id: int
    window_minutes: Optional[int] = None
    time_scope: str = "all"
    window_start_at: str
    window_end_at: str
    categories: list[WatcherCategoryOut]
    total: int
    affected_device_count: int
    total_devices: int
    abnormal_rate: float               # affected_device_count / total_devices
    supports_origin_split: bool = False
    current_run: AeeDashboardSectionOut = AeeDashboardSectionOut()
    preexisting: AeeDashboardSectionOut = AeeDashboardSectionOut()
    # M0/PR #2: AEE 细分(reconciler signal 才会填充);无关联 Job 时 None
    aee_breakdown: Optional[AeeBreakdownOut] = None
    # M0/C-6 (§2.4 #5): 该 PlanRun 下 Job 的 watcher 能力快照(取最"降级"的一档)。
    #   来源:JobInstance.watcher_capability 列(由 Agent 在 complete/heartbeat 回填的
    #   JobSession.summary.watcher_capability)。无可靠来源时为 None;
    #   前端在 'unavailable' 时显示「Watcher 不可用」徽章(watcher 未正常启动,
    #   AEE reconciler 可能未运行,勿当作有 reconciler 兜底)。
    watcher_capability: Optional[str] = None
    # ADR-0025 Sprint 3: 运行日志归档状态（控制面按需拉取聚合）；无关联 Job 时 None
    archive: Optional[WatcherArchiveOut] = None
    platform_buckets: list[WatcherPlatformBucketOut] = Field(default_factory=list)


class PlanRunLogEventOut(BaseModel):
    """Single device log event row — archive authority (#529)."""
    id: str
    serial: str
    platform: str
    event_type: str
    event_subtype: Optional[str] = None
    state: str
    local_path: str
    remote_path: Optional[str] = None
    detected_at: str
    device_timestamp: Optional[str] = None
    job_id: Optional[int] = None
    host_id: str
    signal_seq_no: Optional[int] = None
    # B8 G7：先去重分区的代表证据已校验发布——即使 DLE 仍是 PRUNED / 没有
    # remote_path，也可以从证据区下载（D9 第 6–7 条）。
    delivery_evidence: bool = False
    # #4469：UNIVIEW 事件关键摘要（如 pwroff_reason / reboot_reason / 中文语义提示）
    event_summary: Optional[str] = None
    pwroff_reason: Optional[str] = None
    reboot_reason: Optional[str] = None
    kick_datetime: Optional[str] = None
    hint_category: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class PlanRunLogEventsOut(BaseModel):
    plan_run_id: int
    data_authority: str = "device_log_event"
    total: int
    items: list[PlanRunLogEventOut]
    # #2288：该 run 出现过的平台**全集**（不受 `platform`/`limit` 影响）——筛选选项的
    # 事实源必须是全量集合，而不是「本次已加载窗口」里恰好看到的几个平台。
    platforms: list[str] = []


# ── B15 U2 / ADR-0070：子计划派生、事后归并与根树解析 ─────────────────────────


class PlanRunDeriveChildIn(BaseModel):
    """``POST /plan-runs/{id}/children`` 请求体。"""

    chain_role: Literal["catchup", "append"]
    device_ids: list[int] = Field(min_length=1)
    plan_id: Optional[int] = None
    target_device_scope: Optional[TargetDeviceScopeLiteral] = None
    # 显式正整数；与 use_root_remaining_timeout 二选一。未给且未要求剩余窗时
    # 服务层默认按根剩余窗换算，``<= 0`` 拒绝。
    timeout_seconds: Optional[int] = None
    use_root_remaining_timeout: bool = False


class PlanRunAttachChildIn(BaseModel):
    """``POST /plan-runs/{id}/attach-child`` 请求体。"""

    child_plan_run_id: int


class PlanRunTreeNodeOut(BaseModel):
    plan_run_id: int
    plan_id: int
    parent_plan_run_id: Optional[int] = None
    root_plan_run_id: int
    chain_role: PlanRunChainRoleLiteral
    chain_index: int = 0
    status: str
    run_type: str
    target_device_scope: Optional[TargetDeviceScopeLiteral] = None
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    scan_status: Optional[str] = None
    merge_status: Optional[str] = None
    physical_root_plan_run_id: int
    is_request_anchor: bool = False


class PlanRunTreeDeviceOut(BaseModel):
    device_id: int
    device_serial: str
    host_id: str | None
    device_status: str
    has_active_lease: bool
    is_recoverable_online: bool
    recovery_blocker: str | None
    plan_run_id: int
    job_id: int
    job_status: str
    ended_at: Optional[str] = None


class PlanRunTreeErrorItemOut(BaseModel):
    plan_run_id: int
    error: object


class PlanRunTreeLogEventOut(BaseModel):
    id: str
    plan_run_id: int
    device_serial: str
    event_type: str
    event_subtype: str | None
    detected_at: str


class PlanRunTreeLogSummaryOut(BaseModel):
    total: int
    by_event_type: dict[str, int]
    representative_events: list[PlanRunTreeLogEventOut]


class PlanRunAttachCandidateOut(BaseModel):
    id: int
    plan_name: str
    status: str
    ended_at: str | None
    device_count: int
    overlap_device_count: int


class PlanRunTreeOut(BaseModel):
    """``GET /plan-runs/{id}/tree`` 根级聚合。"""

    root_plan_run_id: int
    request_plan_run_id: int
    target_plan_id: int | None = None
    planned_device_count: int
    passed_device_count: int
    failed_device_count: int
    recoverable_online_count: int
    device_log_summary: PlanRunTreeLogSummaryOut
    nodes: list[PlanRunTreeNodeOut]
    root_errors: list[PlanRunTreeErrorItemOut] = Field(default_factory=list)
    latest_devices: list[PlanRunTreeDeviceOut] = Field(default_factory=list)


class PlanRunTreeResolveItemOut(BaseModel):
    plan_run_id: int
    parent_plan_run_id: Optional[int] = None
    chain_role: PlanRunChainRoleLiteral
    physical_root_plan_run_id: int


class PlanRunTreeResolveOut(BaseModel):
    """``GET /plan-runs/{id}/tree/plan-run-ids`` 拓扑序解析（#4299）。"""

    root_plan_run_id: int
    plan_run_ids: list[int]
    items: list[PlanRunTreeResolveItemOut]


__all__ = [
    "StepTraceOut",
    "JobInstanceOut",
    "PlanRunDetailOut",
    "PlanRunAbortIn",
    "JobManualActionIn",
    "JobManualActionOut",
    "ChainNodeOut",
    "PlanChainOut",
    "StageStepOut",
    "StageOut",
    "PlanRunTimelineOut",
    "EventOut",
    "PlanRunEventsOut",
    "DeviceMatrixItem",
    "PlanRunDevicesOut",
    "WatcherCategoryOut",
    "WatcherPlatformBucketOut",
    "PackageStatOut",
    "AeeBreakdownOut",
    "PackageSubtypeCountOut",
    "SubtypeDistributionOut",
    "PackageRankingOut",
    "AeeDashboardSectionOut",
    "WatcherAgentOpsMetrics",
    "WatcherArchiveOut",
    "WatcherSignalLinkStatsOut",
    "WatcherSummaryOut",
    "PlanRunLogEventOut",
    "PlanRunLogEventsOut",
    "PlanRunDeriveChildIn",
    "PlanRunAttachChildIn",
    "PlanRunTreeNodeOut",
    "PlanRunTreeDeviceOut",
    "PlanRunTreeErrorItemOut",
    "PlanRunTreeOut",
    "PlanRunTreeLogEventOut",
    "PlanRunTreeLogSummaryOut",
    "PlanRunAttachCandidateOut",
    "PlanRunTreeResolveItemOut",
    "PlanRunTreeResolveOut",
]
