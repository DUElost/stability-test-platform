"""V2-S4 U1 高频实时监控与系统健康 API Pydantic v2 Schema（#4576 / #4572）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator

from backend.api.schemas.telemetry_v2 import DevicePresenceView, HostPresenceOut


class MonitoringComponentStateOut(BaseModel):
    enabled: bool = False
    running: bool = False
    detail: dict[str, Any] = Field(default_factory=dict)


class DeliveryExportMonitorCountsOut(BaseModel):
    in_flight: int = 0
    pending: int = 0
    running: int = 0
    stale: int = 0


class V2SystemHealthOut(BaseModel):
    """``GET /api/v2/system/health`` 响应（非 admin 已由服务端脱敏）。"""

    v2_enabled: bool = True
    generated_at: Optional[str] = None
    sanitized: bool = False
    infrastructure: dict[str, Any] = Field(default_factory=dict)
    components: dict[str, MonitoringComponentStateOut] = Field(default_factory=dict)
    delivery_exports: DeliveryExportMonitorCountsOut = Field(
        default_factory=DeliveryExportMonitorCountsOut,
    )


class FleetLiveTelemetryOut(BaseModel):
    """``GET /api/v2/fleet/live-telemetry`` 有界 KV 实时遥测响应（降级恒 HTTP 200）。"""

    v2_enabled: bool = True
    kv_available: bool = False
    degraded: bool = False
    degraded_code: Optional[str] = None
    generated_at: Optional[str] = None
    hosts: list[HostPresenceOut] = Field(default_factory=list)
    devices: list[DevicePresenceView] = Field(default_factory=list)
    missing_host_ids: list[str] = Field(default_factory=list)
    missing_serials: list[str] = Field(default_factory=list)


class StageProgressOut(BaseModel):
    stage: str
    status: str = "PENDING"
    proto_stage: str = ""
    track: str = ""
    step_id: str = ""
    outcome: str = ""
    message: str = ""
    emitted_at_unix_ms: int = 0
    execution_epoch: int = 0
    lease_fencing_token: int = 0
    observed: bool = False


class LaunchReceiptOut(BaseModel):
    present: bool = False
    verified: bool = False
    specialty_key: Optional[str] = None
    active_pid: Optional[int] = None
    segment_id: Optional[str] = None
    probe_evidence: Optional[str] = None
    launched_at: Optional[str] = None


class CollectorHealthOut(BaseModel):
    status: str = "UNSPECIFIED"
    alert_active: bool = False
    blind: bool = False
    detail: Optional[str] = None
    baseline_frozen_at: Optional[str] = None
    last_poll_ok_at: Optional[str] = None


class Custom4CEventOut(BaseModel):
    ts_unix_ms: int = 0
    step_id: str = ""
    event: str = ""
    detail: str = ""


class Custom4CStepSummaryOut(BaseModel):
    step_key: str = ""
    action_name: str = ""
    action_version: str = ""
    ticks: int = 0
    errors: int = 0
    last_outcome: str = ""
    last_message: str = ""
    last_tick_unix_ms: int = 0
    last_metrics: dict[str, Any] = Field(default_factory=dict)

    @field_validator("last_metrics", mode="before")
    @classmethod
    def _coerce_none_last_metrics(cls, value: Any) -> Any:
        return {} if value is None else value


class Custom4CJobSummaryOut(BaseModel):
    job_id: int
    execution_epoch: int = 0
    updated_at_unix_ms: int = 0
    ticks: int = 0
    errors: int = 0
    upload_ok: int = 0
    upload_errors: int = 0
    steps: dict[str, Custom4CStepSummaryOut] = Field(default_factory=dict)
    events: list[Custom4CEventOut] = Field(default_factory=list)

    @field_validator("steps", mode="before")
    @classmethod
    def _coerce_none_steps(cls, value: Any) -> Any:
        return {} if value is None else value

    @field_validator("events", mode="before")
    @classmethod
    def _coerce_none_events(cls, value: Any) -> Any:
        return [] if value is None else value


class CustomArtifactItemOut(BaseModel):
    object_key: str
    filename: str
    job_id: Optional[int] = None
    step_key: Optional[str] = None
    rel_path: str = ""
    size_bytes: int = 0
    last_modified: Optional[datetime] = None
    etag: Optional[str] = None


class CustomArtifactListOut(BaseModel):
    v2_enabled: bool = True
    plan_run_id: int
    items: list[CustomArtifactItemOut] = Field(default_factory=list)
    truncated: bool = False
    next_cursor: Optional[str] = None
    degraded: bool = False
    degraded_code: Optional[str] = None


class CustomArtifactDownloadUrlOut(BaseModel):
    download_url: str
    object_key: str
    filename: str
    size_bytes: int
    expires_at: datetime
    ttl_seconds: int


class JobLiveStateOut(BaseModel):
    job_id: int
    host_id: str = ""
    device_serial: str = ""
    status: str = ""
    execution_epoch: int = 0
    lease_fencing_token: int = 0
    six_stage_progress: list[StageProgressOut] = Field(default_factory=list)
    current_stage: Optional[StageProgressOut] = None
    launch_receipt: LaunchReceiptOut = Field(default_factory=LaunchReceiptOut)
    effective_timing_start: Optional[str] = None
    collector_health: CollectorHealthOut = Field(default_factory=CollectorHealthOut)
    stream_state: dict[str, Any] = Field(default_factory=dict)
    custom_4c: Optional[Custom4CJobSummaryOut] = None


class PlanRunLiveStateOut(BaseModel):
    """``GET /api/v2/plan-runs/{plan_run_id}/live-state`` 响应。"""

    v2_enabled: bool = True
    plan_run_id: int = 0
    root_plan_run_id: Optional[int] = None
    status: Optional[str] = None
    execution_engine: str = "v1"
    generated_at: Optional[str] = None
    kv_available: bool = False
    jobs: list[JobLiveStateOut] = Field(default_factory=list)
    stages: dict[str, str] = Field(default_factory=dict)
    blind_job_count: int = 0
    launch_receipt_count: int = 0
    effective_timing_start: Optional[str] = None
    collector_health_blind: bool = False


class LogMonitorHostAlertOut(BaseModel):
    host_id: str
    state: str = "NO_STATE"
    blind: bool = False
    alert_active: bool = False
    collector_health_status: str = ""
    collector_health_detail: Optional[str] = None
    job_ids: list[int] = Field(default_factory=list)
    jobs_total: int = 0
    jobs_with_state: int = 0
    reasons: list[str] = Field(default_factory=list)


class LogMonitorStreamOut(BaseModel):
    job_id: int
    host_id: str = ""
    device_serial: str = ""
    collector_health_status: str = "UNSPECIFIED"
    alert_active: bool = False
    blind: bool = False
    max_received_seq: int = 0
    received_occurrence_count: int = 0
    log_stream_final_seq: Optional[int] = None
    log_occurrence_count: Optional[int] = None
    log_stream_complete: Optional[bool] = None
    terminal_status: Optional[str] = None
    ack_status: Optional[str] = None


class LogMonitorIssueGroupOut(BaseModel):
    platform: str
    build_version: str = ""
    build_version_missing: bool = False
    issue_signature_id: int
    issue_signature: str = ""
    event_subtype: str = ""
    process_name: str = ""
    risk_level: str = "UNKNOWN"
    count: int = 0
    device_count: int = 0
    device_ids: list[str] = Field(default_factory=list)
    host_ids: list[str] = Field(default_factory=list)
    occurred_first_at: Optional[str] = None
    occurred_last_at: Optional[str] = None
    representative: dict[str, Any] = Field(default_factory=dict)


class PlanRunLogMonitorOut(BaseModel):
    """``GET /api/v2/plan-runs/{plan_run_id}/log-monitor`` 响应。"""

    v2_enabled: bool = True
    plan_run_id: int = 0
    root_plan_run_id: Optional[int] = None
    execution_engine: str = "v1"
    generated_at: Optional[str] = None
    host_alerts: list[LogMonitorHostAlertOut] = Field(default_factory=list)
    blind_host_count: int = 0
    streams: list[LogMonitorStreamOut] = Field(default_factory=list)
    issue_groups: list[LogMonitorIssueGroupOut] = Field(default_factory=list)
    occurrence_count: int = 0
    device_count: int = 0
    risk_counts: dict[str, int] = Field(default_factory=dict)
    representative_upload_counts: dict[str, int] = Field(default_factory=dict)
