"""V2-S4 U2 纯异步分级 force 中止 API Pydantic v2 Schema（#4576 / #4573）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, model_validator


class V2AbortRequest(BaseModel):
    """``POST /api/v2/plan-runs/{plan_run_id}/abort`` 请求体（强校验）。"""

    force: bool = False
    skip_disarm: bool = False
    disarm_timeout_seconds: int = Field(default=30, ge=5, le=30)
    reason: Optional[str] = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def _validate_skip_disarm_requires_force(self) -> "V2AbortRequest":
        if self.skip_disarm and not self.force:
            raise ValueError("skip_disarm=true is only allowed when force=true")
        return self


class V2AbortCommandResultOut(BaseModel):
    """单作业 AbortCommand 下发回执（失败时带明确错误，绝不静默伪称已发送）。"""

    job_id: int
    host_id: str = ""
    device_serial: str = ""
    execution_epoch: int = 0
    lease_fencing_token: int = 0
    command_id: str = ""
    subject: str = ""
    published: bool = False
    error: Optional[str] = None


class V2AbortSkippedJobOut(BaseModel):
    """未下发中止指令的作业及原因（已终态 / 无活跃租约 / 零围栏代次）。"""

    job_id: int
    host_id: Optional[str] = None
    reason: str


class V2AbortPlanRunOut(BaseModel):
    """``POST /api/v2/plan-runs/{plan_run_id}/abort`` 响应。"""

    plan_run_id: int
    status: str
    execution_engine: str = "v2"
    aborted_jobs: list[int] = Field(default_factory=list)
    abort_requested_jobs: list[int] = Field(default_factory=list)
    command_results: list[V2AbortCommandResultOut] = Field(default_factory=list)
    skipped_jobs: list[V2AbortSkippedJobOut] = Field(default_factory=list)
    commands_published: int = 0
    commands_failed: int = 0
    delivery_status: str = "not_required"
    delivery_error: Optional[str] = None
    force: bool = False
    skip_disarm: bool = False
    disarm_timeout_seconds: int = 30
    reason: Optional[str] = None
