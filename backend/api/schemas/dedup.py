"""去重（scan / merge / extract）状态响应 schema。

与 `routes/dedup.py` 的 scan 端点同域。`DedupStatusOut` 是
``GET /plan-runs/{id}/dedup/status`` 的**单一声明**——前端 `DedupStatusPayload` 与它双向
对拍（`tests/test_api_response_shape_contract.py` 轴线 C）。此前该端点返回手搓 dict
（``response_model=ApiResponse[dict]``），形状没有机器可读的权威声明，只能靠
"后端 `ok({...})` / 前端匿名内联类型"两处各写一遍。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict

from backend.api.schemas.base import ORMBaseModel


class DedupArtifactOut(BaseModel):
    """去重产物行（scan/merge 落 ``PlanRunArtifact``）。"""

    id: int
    host_id: Optional[str] = None
    storage_uri: str
    artifact_type: str
    size_bytes: Optional[int] = None
    created_at: Optional[str] = None


class DedupScanArchiveOut(BaseModel):
    """本轮 scan 完备性快照（``PlanRun.run_context['archive']``）。

    写入方：``services/dedup_scan.record_scan_archive_state``（#118）。它回答「几台 Agent
    交了东西」，与该服务 ``ScanCompleteness`` 的「(host, 平台) 对是否交齐」是两个口径。

    ``extra="allow"`` **不是**可有可无：该段是自由 JSONB，Pydantic 默认会**丢弃**未声明键，
    那会把"新增字段"变成静默丢失（比不建模更糟）。这里只固定已知键，未知键原样透传。
    """

    model_config = ConfigDict(extra="allow")

    hosts_triggered: int = 0
    scan_artifacts_registered: int = 0
    hosts_with_artifacts: int = 0
    hosts_not_acked: int = 0
    # #2271：(host, 平台) 对口径——前端阶段判定以它为准（host 级数字在「期望 2 平台
    # 只交 1」时会显示 ok）；``hosts_expected`` 是 hosts_triggered 的真子集口径。
    units_satisfied: int = 0
    units_expected: int = 0
    hosts_expected: int = 0


class DedupPartitionOut(BaseModel):
    """一个分区（实际 PlanRun × 平台）的状态（ADR-0062 D13 / D16，B8 G7）。

    delivery 只在「先去重」分区存在（D9 交付登记）；现行分区沿用 scan/merge/
    extract，delivery 为 None。observed_events 与 delivery.occurrences 是两种口径：
    前者是 DLE 观察数，后者是发生数（issue_occurrence 去重），见 #3886。
    """

    platform: str
    mode: str
    mode_recorded: bool = False
    delivery: Optional[dict] = None
    observed_events: Optional[int] = None
    machines: Optional[int] = None
    rounds: list[dict] = []
    capabilities: dict = {}


class DedupStatusOut(BaseModel):
    """``GET /plan-runs/{id}/dedup/status`` 响应（scan/merge 产物 + 完备性 + 失败位）。

    ``scan_failed`` 来源是 ``PlanRun.result_summary``，``archive`` 来源是 ``run_context``，
    两者与 ``artifacts`` 表各自独立——所以这里三个字段都可能单独缺失。

    ``partitions`` 是 B8 G7 新增的分区视图：模式、覆盖、交付与缺口按分区独立；
    旧字段保持原样，存量运行（无模式记录）表现为两个平台都为 CURRENT。
    """

    plan_run_id: int
    artifacts: list[DedupArtifactOut]
    archive: Optional[DedupScanArchiveOut] = None
    scan_failed: bool = False
    partitions: list[DedupPartitionOut] = []


class DedupSkippedHostOut(BaseModel):
    """本轮 scan 未纳入的主机（``classify_recycle_targets`` 的 skipped 条目）。

    退役未获准计入 ``skipped_retired``，其余非 ONLINE 计入 ``skipped_offline``——
    两侧都不虚报完整。
    """

    host_id: str
    status: str


class DedupScanTriggerOut(BaseModel):
    """``POST /plan-runs/{id}/dedup/scan`` 响应（触发结果 + 如实报告的跳过位）。"""

    plan_run_id: int
    enqueued: str
    is_final: bool
    triggered_hosts: list[str]
    skipped_offline: list[DedupSkippedHostOut]
    skipped_retired: list[DedupSkippedHostOut]


class DedupMergeTriggerOut(BaseModel):
    """``POST /plan-runs/{id}/dedup/merge`` 响应。

    ``scan_round_id`` / ``round_started_at`` 来自 ``resolve_manual_merge_round``
    （不给无约束的历史）；两者可同时为 None。
    """

    status: str
    plan_run_id: int
    scan_round_id: Optional[str] = None
    round_started_at: Optional[str] = None


class DedupExtractOut(BaseModel):
    """``POST /plan-runs/{id}/dedup/extract`` 响应（归档-3 提单目录）。"""

    plan_run_id: int
    jira_dir: str
    extracted_count: int


class DedupAgentConfigReloadOut(BaseModel):
    """``POST /plan-runs/hosts/{host_id}/reload-config`` 响应（下发即返回，不等 ack）。"""

    host_id: str
    command: str
    status: str


class JiraRunStartOut(BaseModel):
    """``POST /jira/runs`` 响应（控制台 run 句柄 + 本次实际输入）。

    ``jira_project_key`` 仅在 ``source=plan_run`` 且该 PlanRun 能解析出项目键时有值。
    """

    console_run_id: str
    room: str
    vendor: str
    stage: str
    source: str
    jira_project_key: Optional[str] = None


class CompatRerunOut(ORMBaseModel):
    """``GET /plan-runs/{id}/dedup/compat-reruns`` 单条兼容补跑登记。"""

    id: int
    plan_run_id: int
    platform: str
    request_key: str
    requested_by: str
    status: str
    attempts: int
    source_delivery_version_id: Optional[int] = None
    source_delivery_version_no: Optional[int] = None
    coverage_scope: dict[str, Any] = {}
    source_records: list[dict[str, Any]] = []
    missing_items: list[dict[str, Any]] = []
    is_partial: bool = False
    artifact_dir: Optional[str] = None
    merge_xls_path: Optional[str] = None
    manifest_path: Optional[str] = None
    error: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None


class CompatRerunTriggerOut(BaseModel):
    """``POST /plan-runs/{id}/dedup/compat-rerun`` 响应。"""

    replayed: bool
    rerun: CompatRerunOut


class CompatRerunSupplyItemOut(BaseModel):
    """单条 ``compat_rerun_supply`` 公开字段。"""

    supply_id: int
    compat_rerun_id: int
    plan_run_id: int
    platform: str
    request_key: str
    delivery_version_id: Optional[int] = None
    dle_id: str
    state: str
    attempts: int
    destination_rel_path: Optional[str] = None
    executor_host_id: str
    checksum: Optional[str] = None
    size_bytes: Optional[int] = None
    failure_reason: Optional[str] = None


class CompatRerunSupplyRequestOut(BaseModel):
    """``POST /plan-runs/{id}/dedup/compat-rerun-supply`` 响应。"""

    compat_rerun_id: int
    request_key: str
    delivery_version_id: int
    delivery_version_no: int
    status: str
    created_count: int
    supplies: list[CompatRerunSupplyItemOut]


class JiraRunCancelOut(BaseModel):
    """``POST /jira/runs/{console_run_id}/cancel`` 响应。

    ``canceled`` 表示是否**发起**了取消：跨实例转发失败时 fail-closed 为 False，
    不假装成功。
    """

    console_run_id: str
    canceled: bool


__all__ = [
    "CompatRerunOut",
    "CompatRerunSupplyItemOut",
    "CompatRerunSupplyRequestOut",
    "CompatRerunTriggerOut",
    "DedupAgentConfigReloadOut",
    "DedupArtifactOut",
    "DedupExtractOut",
    "DedupMergeTriggerOut",
    "DedupPartitionOut",
    "DedupScanArchiveOut",
    "DedupScanTriggerOut",
    "DedupSkippedHostOut",
    "DedupStatusOut",
    "JiraRunCancelOut",
    "JiraRunStartOut",
]
