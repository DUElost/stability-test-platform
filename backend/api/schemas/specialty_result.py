"""专项结果结构化投影 Schema（ADR-0079 / #4467）。

作为前端专项视图插槽（Specialty Slots）与受控产物下载的唯一后端 Pydantic v2 契约源，
经 ``tools/dev/export_openapi.py`` 自动生成前端 TypeScript 类型（ADR-0078 D1）。
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


AgingDdrResultSource = Literal["step_trace", "none"]
AgingDdrArtifactKind = Literal["csv", "json"]


class AgingDdrDeviceResultOut(BaseModel):
    """单台设备在一次 PlanRun 中的 Aging DDR 结构化结果摘要。"""

    model_config = ConfigDict(from_attributes=True)

    job_id: int
    device_id: int
    device_serial: Optional[str] = None
    host_id: Optional[str] = None
    job_status: str
    final_status: Optional[str] = None
    report_result: Optional[str] = None
    pipeline_status: Optional[str] = None
    stage_status: Optional[str] = None
    current_module_pass: Optional[int] = None
    module_pass_count: Optional[int] = None
    current_reboot_count: Optional[int] = None
    ddr_test_flag: Optional[str] = None
    last_error: Optional[str] = None
    csv_filename: Optional[str] = None
    csv_bytes: Optional[int] = None
    has_detail_json: bool = False
    has_csv: bool = False
    detail_artifact_id: Optional[int] = None
    csv_artifact_id: Optional[int] = None
    source: AgingDdrResultSource = "none"


class AgingDdrRunSummaryOut(BaseModel):
    """PlanRun 级 Aging DDR 汇总投影（喂给前端轮次/进度型原语与设备表扩展列）。"""

    model_config = ConfigDict(from_attributes=True)

    plan_run_id: int
    specialty_key: str = "aging-ddr"
    total_devices: int = 0
    pass_count: int = 0
    fail_count: int = 0
    incomplete_count: int = 0
    no_result_count: int = 0
    target_rounds: Optional[int] = None
    full_rounds_completed_count: int = 0
    csv_available_count: int = 0
    json_available_count: int = 0
    round_distribution: dict[str, int] = Field(default_factory=dict)
    devices: list[AgingDdrDeviceResultOut] = Field(default_factory=list)
