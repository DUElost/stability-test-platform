"""V2 根任务树三维投影与双平台统一 JIRA 交付引擎 API Schema（ADR-0077 D1/D2）。"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DeliveryV2FreezePackageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root_plan_run_id: Optional[int] = Field(
        default=None,
        ge=1,
        description="根任务树 root PlanRun ID（与 plan_run_id 二选一）",
    )
    plan_run_id: Optional[int] = Field(
        default=None,
        ge=1,
        description="单个 PlanRun ID（自动解析所属根任务树；与 root_plan_run_id 二选一）",
    )
    confirm_known_gaps: bool = Field(
        default=False,
        description="显式确认携带已知缺口继续冻结 A 段预览（执行未定型/日志未收敛/存在缺口时必须为 true）",
    )

    @model_validator(mode="after")
    def _validate_scope_xor(self) -> "DeliveryV2FreezePackageIn":
        has_root = self.root_plan_run_id is not None
        has_run = self.plan_run_id is not None
        if not has_root and not has_run:
            raise ValueError("either root_plan_run_id or plan_run_id is required")
        if has_root and has_run:
            raise ValueError("root_plan_run_id and plan_run_id are mutually exclusive")
        return self


class DeliveryV2GapOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str
    scope: str
    detail: str


class DeliveryV2RunSummaryOut(BaseModel):
    plan_run_id: int
    status: str
    chain_role: str
    parent_plan_run_id: Optional[int] = None
    terminal_effects_state: Optional[str] = None
    ended_at: Optional[str] = None


class DeliveryV2ExecutionOut(BaseModel):
    runs_total: int
    runs_terminal: int
    pending_effects_run_ids: list[int] = Field(default_factory=list)
    runs: list[DeliveryV2RunSummaryOut] = Field(default_factory=list)
    jobs_total: int
    jobs_terminal: int
    jobs_active: int
    active_job_ids: list[int] = Field(default_factory=list)


class DeliveryV2SliceSummaryOut(BaseModel):
    platform: str
    build_version: str
    build_version_missing: bool = False
    issue_count: int
    occurrence_count: int
    device_count: int


class DeliveryV2LogConvergenceOut(BaseModel):
    expected_hosts: list[str] = Field(default_factory=list)
    hosts_with_log_state: list[str] = Field(default_factory=list)
    missing_hosts: list[str] = Field(default_factory=list)
    jobs_total: int
    jobs_with_stream_state: int
    stream_converged_jobs: int
    issue_groups_total: int
    representative_groups_verified: int
    representative_groups_pending: int
    representative_groups_missing: int
    occurrence_count: int
    build_version_missing_occurrence_count: int
    slices: list[DeliveryV2SliceSummaryOut] = Field(default_factory=list)


class DeliveryV2PackageSummaryOut(BaseModel):
    package_id: str
    root_plan_run_id: int
    status: str
    execution_state: str
    log_convergence_state: str
    confirm_known_gaps: bool
    gap_count: int
    slice_count: int
    issue_count_total: int
    manifest_sha256: str
    created_at: Optional[str] = None
    created_by: Optional[str] = None
    exported_at: Optional[str] = None


class DeliveryV2PackageListItemOut(DeliveryV2PackageSummaryOut):
    plan_run_ids: list[int] = Field(default_factory=list)
    slices: list[dict[str, Any]] = Field(default_factory=list)


class DeliveryV2ProjectionOut(BaseModel):
    root_plan_run_id: int
    plan_run_ids: list[int]
    execution_engine: str = "v1"
    generated_at: Optional[str] = None
    execution_state: str
    log_convergence_state: str
    delivery_state: str
    requires_gap_confirmation: bool
    gaps: list[DeliveryV2GapOut] = Field(default_factory=list)
    execution: DeliveryV2ExecutionOut
    log_convergence: DeliveryV2LogConvergenceOut
    latest_package: Optional[DeliveryV2PackageSummaryOut] = None


class DeliveryV2ArtifactMetaOut(BaseModel):
    rel_path: str
    filename: str
    sha256: str
    size_bytes: int


class DeliveryV2ArtifactsOut(BaseModel):
    preview_xls: DeliveryV2ArtifactMetaOut
    review_workbook: DeliveryV2ArtifactMetaOut


class DeliveryV2RepresentativeOut(BaseModel):
    occurrence_key: str
    serial: str
    entry: str
    platform: str
    build_version: str
    upload_state: str
    is_representative: bool
    zstd_verified: bool
    object_key: str = ""
    sha256: str = ""
    size_bytes: int = 0
    evidence_tier: str = "none"
    evidence_location: str = ""


class DeliveryV2FormFieldsOut(BaseModel):
    ExpTime: str = ""
    ExpClass: str = ""
    ExpType: str = ""
    CurProcess: str = ""
    Package: str = ""
    Detail: str = ""
    CausedBy: str = ""
    extraTag: str = ""
    Activity: str = ""
    Rom_Ram: str = ""


class DeliveryV2IssueOut(BaseModel):
    issue_index: int
    issue_signature_id: int
    issue_signature: str
    event_subtype: str = ""
    process_name: str = ""
    risk_level: str
    baseline_class: str
    count: int
    device_count: int
    device_ids: list[str] = Field(default_factory=list)
    source_runs: list[int] = Field(default_factory=list)
    occurred_first_at: Optional[str] = None
    occurred_last_at: Optional[str] = None
    preview_path: str
    form_fields: DeliveryV2FormFieldsOut
    representative: DeliveryV2RepresentativeOut
    member_occurrence_keys: list[str] = Field(default_factory=list)


class DeliveryV2SliceOut(BaseModel):
    slice_key: str
    platform: str
    build_version: str
    build_version_missing: bool = False
    build_slug: str
    issue_count: int
    device_count: int
    occurrence_count: int
    risk_distribution: dict[str, int] = Field(default_factory=dict)
    baseline_distribution: dict[str, int] = Field(default_factory=dict)
    artifacts: DeliveryV2ArtifactsOut
    issues: list[DeliveryV2IssueOut] = Field(default_factory=list)


class DeliveryV2PackageOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_name: str = Field(alias="schema")
    schema_version: str
    package_id: str
    status: str
    delivery_state: str
    root_plan_run_id: int
    plan_run_ids: list[int] = Field(default_factory=list)
    created_at: Optional[str] = None
    created_by: Optional[str] = None
    execution_state: str
    log_convergence_state: str
    confirm_known_gaps: bool
    gaps: list[DeliveryV2GapOut] = Field(default_factory=list)
    slices: list[DeliveryV2SliceOut] = Field(default_factory=list)
    manifest_sha256: str
    exported_at: Optional[str] = None


# ── B 段 15.4/8.31 同机本盘受控导出 Schema（ADR-0076 D4 / ADR-0077 D3）──────────


class DeliveryV2ExportRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest_sha256: str = Field(
        ...,
        min_length=64,
        max_length=64,
        description="冻结包 manifest_sha256（三方强校验，防导出与人工复核版本错位）",
    )
    target_folder_name: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="15.4/8.31 目标共享根目录下的顶层目录名（严禁穿越/symlink/内网IP）",
    )
    merge_strategy: str = Field(
        default="create_new",
        description="目录合并策略：create_new 或 merge_existing",
    )
    vendor_path_prefix: Optional[str] = Field(
        default=None,
        max_length=512,
        description="终稿 .xls Path 列厂商前缀（默认取 STP_V2_DELIVERY_EXPORT_VENDOR_PREFIX）",
    )


class DeliveryV2ExportOut(BaseModel):
    export_id: str
    package_id: str
    root_plan_run_id: int
    manifest_sha256: str
    target_folder_name: str
    merge_strategy: str
    vendor_path_prefix: str
    status: str
    attempt: int
    exporter_host_id: Optional[str] = None
    claim_expires_at: Optional[str] = None
    requested_by: Optional[str] = None
    receipt: Optional[dict[str, Any]] = None
    error_code: Optional[str] = None
    error_detail: Optional[str] = None
    created_at: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None


class DeliveryV2ExportCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: bool = Field(
        default=False,
        description="仅 admin 可用：显式强撤尚未过期的 RUNNING 导出任务",
    )
    reason: Optional[str] = Field(default=None, max_length=512)


class DeliveryV2ExportClaimIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exporter_host_id: str = Field(..., min_length=1, max_length=128)


class DeliveryV2ExportClaimRepresentativeOut(BaseModel):
    issue_index: int
    occurrence_key: str
    serial: str
    entry: str
    object_key: str
    sha256: str
    size_bytes: int
    presigned_get_url: str
    expires_at: Optional[str] = None


class DeliveryV2ExportClaimSliceOut(BaseModel):
    slice_key: str
    platform: str
    build_version: str
    build_slug: str
    slice_dir_name: str
    issue_count: int
    representatives: list[DeliveryV2ExportClaimRepresentativeOut] = Field(default_factory=list)


class DeliveryV2ExportClaimOut(BaseModel):
    already_succeeded: bool = False
    export_id: str
    package_id: str
    root_plan_run_id: int
    manifest_sha256: str
    target_folder_name: str
    merge_strategy: str
    vendor_path_prefix: str
    attempt: int
    claim_expires_at: Optional[str] = None
    slices: list[DeliveryV2ExportClaimSliceOut] = Field(default_factory=list)


class DeliveryV2ResolvedPathIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    occurrence_key: str = Field(..., min_length=1, max_length=256)
    vendor_path: str = Field(..., min_length=1, max_length=1024)


class DeliveryV2RenderFinalXlsSliceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slice_key: str = Field(..., min_length=1, max_length=256)
    resolved_paths: list[DeliveryV2ResolvedPathIn] = Field(default_factory=list)


class DeliveryV2RenderFinalXlsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt: int = Field(..., ge=1)
    exporter_host_id: str = Field(..., min_length=1, max_length=128)
    slices: list[DeliveryV2RenderFinalXlsSliceIn] = Field(default_factory=list)


class DeliveryV2RenderedFinalXlsSliceOut(BaseModel):
    slice_key: str
    slice_dir_name: str
    filename: str
    sha256: str
    size_bytes: int
    content_b64: str


class DeliveryV2RenderFinalXlsOut(BaseModel):
    export_id: str
    package_id: str
    manifest_sha256: str
    attempt: int
    ts_compact: str
    slices: list[DeliveryV2RenderedFinalXlsSliceOut] = Field(default_factory=list)


class DeliveryV2ExportCompleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt: int = Field(..., ge=1)
    exporter_host_id: str = Field(..., min_length=1, max_length=128)
    status: str = Field(..., min_length=1, max_length=24)
    manifest_sha256: str = Field(..., min_length=64, max_length=64)
    receipt: Optional[dict[str, Any]] = None
    error_code: Optional[str] = Field(default=None, max_length=64)
    error_detail: Optional[str] = Field(default=None, max_length=1024)
