"""Plan API — ADR-0020.

Plan CRUD + run/preview endpoints.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.api.response import ApiResponse, ok
from backend.api.schemas import PaginatedResponse
from backend.api.schemas.plan_parameter_projection import ParameterProjection
from backend.api.routes.auth import get_current_active_user, User
from backend.services.audit_writer import record_audit
from backend.core.settings.scheduler import get_scheduler_settings
from backend.agent.contracts.legacy_aee import LEGACY_AEE_SCRIPT_NAMES
from backend.core.device_serial import is_placeholder_serial
from backend.core.database import get_db
from backend.agent.contracts.pipeline_validator import validate_pipeline_def
from backend.agent.contracts import device_return as _device_return_contract
from backend.agent.contracts.specialty_registry import get_specialty_spec
from backend.models.device_lease import DeviceLease
from backend.models.enums import FallbackDeviceScope, LeaseStatus, LeaseType
from backend.models.host import Device
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun
from backend.models.project import Specialty, TestProject
from backend.models.suite import TestSuite
from backend.models.script import Script as ScriptModel
from backend.services.script_progress_capability import script_supports_progress
from backend.services.project_log_profile import resolve_project_log_profile_static
from backend.services.script_params import merge_effective_params
from backend.services.plan_dispatcher_core import (
    apply_atomic_step_fields,
    apply_step_timing_fields,
)
from backend.services.vbus_flash_admission import is_vbus_flash_plan_steps
from backend.services.plan_wifi import (
    require_network_pool_matches_plan,
    resolve_requested_network_pool_id,
    validate_plan_steps_network_compatibility,
)
from backend.services.plan_confirmation import (
    PlanConfirmationChanged,
    fingerprint_format_ok,
    is_legacy_fingerprint_format,
)
from backend.services.plan_dispatcher_sync import (
    PlanDispatchError,
    _fetch_script_metadata,
    assert_atomic_protection_gate,
    initial_dispatch_state,
    prepare_plan_run,
    preview_plan_dispatch_sync,
)
from backend.services.plan_parameter_projection import project_draft, project_saved_plan
from backend.services.plan_contract import (
    V2_TRIGGER_ANCHOR_CREATED_BY,
    evaluate_plan_contract_warnings,
    is_v2_trigger_anchor_plan,
    synthesize_standard_presteps_draft,
)
from backend.services.device_return import devices_with_open_debt_sync

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["plans"])

# `GET /plans` 的单次响应 limit 护栏，与 hosts/users/schedules 同档（200）。
# 加它的同时必须把消费方的请求降到 ≤ 本值：此前 `/plans` 无 `le=`，前端
# `PlanExecutePage` 请求 500 是合法的，加护栏后即成 HTTP 422（#3147）。
_PLAN_LIST_MAX_LIMIT = 200

FallbackDeviceScopeLiteral = Literal["all", "succeeded_only", "failed_only"]

def _require_plan_owner_or_admin(plan: Plan, user: User) -> None:
    """Plan 写操作鉴权:admin 或 plan 的 created_by 才放行。

    Why: 审计 #8 提出 plans.py:441 delete_plan 仅需登录,任意 user 可删他人 Plan。
    How to apply: 任何 update/delete plan 端点都先调用此 helper。
    """
    if user.role == "admin":
        return
    owner = (plan.created_by or "").strip()
    if owner and owner == user.username:
        return
    raise HTTPException(
        status_code=403,
        detail="only the plan owner or an admin can modify this plan",
    )


# ── Schemas ──────────────────────────────────────────────────────────────

class PlanStepIn(BaseModel):
    # #938: step_key 原样作为下发 step_id 落 step_trace.step_id VARCHAR(128)，
    # 129–256 字符会在回传写入时炸掉同批事务——在保存入口统一上限。
    step_key: str = Field(min_length=1, max_length=128)
    script_name: str
    script_version: str
    stage: str = Field(..., pattern="^(init|patrol|teardown)$")
    sort_order: int = 0
    timeout_seconds: Optional[int] = None
    # 停滞钟（#115 阶段 1）：多久无 PROGRESS 戳算卡死。None/0 = 关闭。
    stall_seconds: Optional[int] = Field(default=None, ge=0)
    # 步骤级 params（#508）：执行时覆盖脚本 default_params。None = 纯默认。
    params: Optional[dict] = Field(default=None)
    retry: int = Field(default=0, ge=0, le=5)
    enabled: bool = True
    # ADR-0065 / B12 U4b：原子交付组成员标记与 skip 交付口径（空串归一为 None）。
    atomic_group: Optional[str] = Field(default=None, min_length=1, max_length=64)
    skip_satisfies_delivery: bool = False

    @field_validator("atomic_group", mode="before")
    @classmethod
    def _normalize_atomic_group(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        if isinstance(value, str):
            return value.strip()
        return value


class PlanCreate(BaseModel):
    """ADR-0020 §2：Plan 仅持有 step 行 + 直列字段，不再接受 lifecycle JSON。"""
    model_config = ConfigDict(extra="forbid")

    name: str
    description: Optional[str] = None
    patrol_interval_seconds: Optional[int] = Field(default=None, ge=1)
    timeout_seconds: Optional[int] = Field(default=None, ge=1)
    # INIT→PATROL barrier 预算。None = 沿用 STP_BARRIER_TIMEOUT_SECONDS / 600s。
    # 含长耗时前置步骤的计划必须抬高：只有先到者在等，预算要覆盖同 host 的
    # init 落差 ≈ (ceil(设备数/permit_cap) − 1) × 单设备 init 耗时。
    barrier_timeout_seconds: Optional[int] = Field(default=None, ge=1)
    # #174: barrier 绝对硬顶（从首次等待起算）。正整数 = 显式硬顶；
    # None = 继承主机 STP_BARRIER_MAX_WAIT_SECONDS（未设/非法回落 1800s；
    # 环境变量非正值才表示无硬顶）。
    barrier_max_wait_seconds: Optional[int] = Field(default=None, ge=1)
    auto_archive_interval_seconds: Optional[int] = Field(default=None, ge=1)
    next_plan_id: Optional[int] = None
    # ADR-0070 / B15 U1：失败兜底链与失败 merge 策略（Schema 内联于本路由文件）。
    on_fail_plan_id: Optional[int] = None
    fallback_device_scope: FallbackDeviceScopeLiteral = (
        FallbackDeviceScope.FAILED_ONLY.value
    )
    auto_merge_on_fail: bool = False
    watcher_policy: Optional[dict] = None
    steps: List[PlanStepIn] = Field(default_factory=list)
    # ADR-0029 D2/D6 + v2.5 D11：归属项目可选（None = 显式「不限」，UI
    # 二选一单选强制选择）；专项必填（F2 口径传 key）
    project_key: Optional[str] = None
    specialty_key: str
    # ADR-0030 v1.4（#404 PR-B）：套件绑定，对外引用键 = 套件 name
    suite_name: Optional[str] = None


class PlanUpdate(BaseModel):
    """ADR-0020 §2：所有字段可选，但 lifecycle 已删除。"""
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = None
    description: Optional[str] = None
    patrol_interval_seconds: Optional[int] = Field(default=None, ge=1)
    timeout_seconds: Optional[int] = Field(default=None, ge=1)
    # INIT→PATROL barrier 预算。None = 沿用 STP_BARRIER_TIMEOUT_SECONDS / 600s。
    # 含长耗时前置步骤的计划必须抬高：只有先到者在等，预算要覆盖同 host 的
    # init 落差 ≈ (ceil(设备数/permit_cap) − 1) × 单设备 init 耗时。
    barrier_timeout_seconds: Optional[int] = Field(default=None, ge=1)
    # #174: 同 PlanCreate
    barrier_max_wait_seconds: Optional[int] = Field(default=None, ge=1)
    auto_archive_interval_seconds: Optional[int] = Field(default=None, ge=1)
    next_plan_id: Optional[int] = None
    on_fail_plan_id: Optional[int] = None
    fallback_device_scope: Optional[FallbackDeviceScopeLiteral] = None
    auto_merge_on_fail: Optional[bool] = None
    watcher_policy: Optional[dict] = None
    steps: Optional[List[PlanStepIn]] = None
    # ADR-0029 D2/D6 + v2.5 D11：归属可选（None = 显式「不限」）；语义随
    # fields_set
    project_key: Optional[str] = None
    # #882（R01-F02）：与 project_key 同为可选+fields_set 语义——前端「专项
    # 不变」时省略该字段（#405 审计纪律），必填声明会让普通编辑在进入更新
    # 函数前 422；显式 null = 解绑专项（处理函数按 fields_set 区分）。
    specialty_key: Optional[str] = None
    # ADR-0030 v1.4（#404 PR-B）：同 fields_set 语义——显式 null = 解绑套件；
    # 解绑即回到 P0 文件真源模式（PR-C 起托管门禁不再适用）
    suite_name: Optional[str] = None
    # 乐观锁令牌(#268 多Worker):客户端带上加载时的 updated_at,不一致则 409,
    # 防两个浏览器基于同一旧版本互相覆盖(last-write-wins)。
    expected_updated_at: Optional[datetime] = None


class PlanChainTailCreate(BaseModel):
    """链尾追加(#281 P1/CR Major):创建新 Plan 并把链尾 next_plan_id 指向
    它,在单个事务内完成——不再产生孤立 Plan。"""
    model_config = ConfigDict(extra="forbid")

    name: str
    description: Optional[str] = None
    steps: List[PlanStepIn] = Field(default_factory=list)
    # ADR-0029 + v2.5 D11：链尾 Plan 归属可选（None = 显式「不限」）。
    # #778（R01-F02 同源）：专项缺省时继承链尾 Plan 的专项（链条延续语义，
    # 由路由处理函数实现）；显式空字符串无效值仍走 _resolve 404。
    project_key: Optional[str] = None
    specialty_key: Optional[str] = None
    # 链尾版本令牌(乐观锁):客户端加载链尾时的 updated_at,与链尾当前值
    # 不一致则整体 409 回滚。客户端无法确定链尾(超出最近 200 条窗口)时
    # 可省略——服务端仍以行锁串行化并发追加,不会产生孤立 Plan。
    expected_updated_at: Optional[datetime] = None


class PlanStepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    step_key: str
    script_name: str
    script_version: str
    stage: str
    sort_order: int
    timeout_seconds: Optional[int] = None
    stall_seconds: Optional[int] = None
    retry: int
    enabled: bool
    params: Optional[dict] = None
    atomic_group: Optional[str] = None
    skip_satisfies_delivery: bool = False


class StandardPrestepOut(BaseModel):
    stage: str
    script_name: str
    recommended_min_version: str
    default_timeout_seconds: int
    default_retry: int
    default_params: dict = Field(default_factory=dict)


class SpecialtyContractOut(BaseModel):
    offline_expected: bool
    default_abnormal_offline_seconds: int
    requires_standard_presteps: bool
    default_template: Optional[str] = None
    standard_presteps: List[StandardPrestepOut] = Field(default_factory=list)


class SpecialtyOut(BaseModel):
    """ADR-0072 D4.1：保持既有 3 字段（key / display_name / sort_order，不含 id）并附加只读 contract。"""

    key: str
    display_name: str
    sort_order: int
    contract: Optional[SpecialtyContractOut] = None


class PlanContractWarningOut(BaseModel):
    code: str
    severity: Literal["warning"] = "warning"
    script_name: str
    stage: str
    current_version: Optional[str] = None
    recommended_min_version: Optional[str] = None
    message: str


class DraftPrestepChangeOut(BaseModel):
    action: Literal["added", "upgraded", "reordered", "enabled"]
    script_name: str
    step_key: str
    from_version: Optional[str] = None
    to_version: Optional[str] = None
    reason: str


class SyncStandardPrestepsDraftIn(BaseModel):
    """ADR-0072 D3.3：无状态草稿标准前置合成输入（零 DB 写入）。"""

    model_config = ConfigDict(extra="forbid")

    specialty_key: Optional[str] = None
    steps: List[PlanStepIn] = Field(default_factory=list)

    @field_validator("specialty_key")
    @classmethod
    def _normalize_specialty_key(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class SyncStandardPrestepsDraftOut(BaseModel):
    specialty_key: Optional[str] = None
    applied: bool
    changed: bool
    steps: List[PlanStepIn] = Field(default_factory=list)
    changes: List[DraftPrestepChangeOut] = Field(default_factory=list)
    contract_warnings: List[PlanContractWarningOut] = Field(default_factory=list)


class PlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: Optional[str] = None
    patrol_interval_seconds: Optional[int] = None
    timeout_seconds: Optional[int] = None
    barrier_timeout_seconds: Optional[int] = None
    barrier_max_wait_seconds: Optional[int] = None
    auto_archive_interval_seconds: Optional[int] = None
    next_plan_id: Optional[int] = None
    on_fail_plan_id: Optional[int] = None
    fallback_device_scope: FallbackDeviceScopeLiteral = (
        FallbackDeviceScope.FAILED_ONLY.value
    )
    auto_merge_on_fail: bool = False
    watcher_policy: Optional[dict] = None
    # ADR-0029：当前归属项目（F2 口径，不暴露数字 project_id）
    project_key: Optional[str] = None
    specialty_key: Optional[str] = None
    # ADR-0030 v1.4：绑定套件（对外引用键 = name）
    suite_name: Optional[str] = None
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    steps: List[PlanStepOut] = []
    # ADR-0063 D7 / #3918：首个启用的 init 步骤是 vbus 刷机（与 D4 同一判定函数）。派发页据此放开关机设备的勾选；
    # 准入仍以冻结快照为准。
    is_vbus_flash: bool = False
    # ADR-0072 D3.2：基于专项分类的非阻断软契约警告（永不阻断新建、更新或派发）。
    contract_warnings: List[PlanContractWarningOut] = Field(default_factory=list)


class DraftParameterProjectionIn(BaseModel):
    """未保存草稿的只读投影。不要求专项或项目，也不写入数据库。"""

    model_config = ConfigDict(extra="forbid")

    patrol_interval_seconds: Optional[int] = Field(default=None, ge=1)
    timeout_seconds: Optional[int] = Field(default=None, ge=1)
    barrier_timeout_seconds: Optional[int] = Field(default=None, ge=1)
    barrier_max_wait_seconds: Optional[int] = Field(default=None, ge=1)
    auto_archive_interval_seconds: Optional[int] = Field(default=None, ge=1)
    watcher_policy: Optional[dict] = None
    project_key: Optional[str] = None
    steps: List[PlanStepIn] = Field(default_factory=list)

    @field_validator("project_key")
    @classmethod
    def normalize_project_key(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class PlanRunTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_ids: List[int] = Field(min_length=1)
    # Optional operator note stored in PlanRun.run_context["note"] (no DB column).
    note: Optional[str] = Field(default=None, max_length=500)
    # Optional per-execution network supply pool choice (ADR-0066 D3.1).
    # ``wifi_pool_id`` is preserved as a backward-compatible alias; passing both
    # with different values returns 400.
    network_pool_id: Optional[int] = Field(default=None, gt=0)
    wifi_pool_id: Optional[int] = Field(default=None, gt=0)
    # #3653 §3.2 / ADR-0067 v1.1 D4：可选。缺省/NULL 不比较；格式错误为 422；
    # 升级窗口内旧 stp-l1-v1/v2 在 run_plan / assert_confirmation_matches 拒绝为 409。
    confirmation_fingerprint: Optional[str] = None

    @field_validator("confirmation_fingerprint")
    @classmethod
    def validate_confirmation_fingerprint(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not (fingerprint_format_ok(value) or is_legacy_fingerprint_format(value)):
            raise ValueError(
                "confirmation_fingerprint must be stp-l1-v3:<64 lowercase hex>"
            )
        return value

    @field_validator("device_ids")
    @classmethod
    def validate_unique_device_ids(cls, value: List[int]) -> List[int]:
        if any(device_id <= 0 for device_id in value):
            raise ValueError("device_ids must contain positive IDs")
        if len(value) != len(set(value)):
            raise ValueError("device_ids must be unique")
        return value

    @field_validator("note")
    @classmethod
    def normalize_note(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class PlanRunSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    plan_id: int
    status: str
    run_type: str
    triggered_by: Optional[str] = None
    started_at: datetime
    ended_at: Optional[datetime] = None
    result_summary: Optional[dict] = None
    # ADR-0021: dispatch gate progress lives under run_context.precheck.
    run_context: Optional[dict] = None
    plan_snapshot: Optional[dict] = None
    parent_plan_run_id: Optional[int] = None
    root_plan_run_id: Optional[int] = None
    chain_index: int = 0
    next_plan_triggered: bool = False
    chain_role: str = "root"
    target_device_scope: Optional[str] = None
    fallback_plan_triggered: bool = False


# ── Helpers ──────────────────────────────────────────────────────────────


# ── #3723 §3.3 U2 / ADR-0061 D3.6：ONBOARDED 墙钟下限校验 ─────────────────────
# 权威来源：_device_return_contract.ONBOARDED（U1 共享契约；U5 接入前为空）


def _load_onboarded_registry() -> dict:
    """读取共享 ONBOARDED（#3723 §3.1 / §3.3.1.6）。

    返回模块当前对象本身，不 copy/deepcopy，不加 ImportError→空表回退。
    """
    return _device_return_contract.ONBOARDED


def _min_wall_clock_for_step(
    script_name: str,
    params: dict | None,
    onboarded: dict | None = None,
) -> int | None:
    """Return ONBOARDED min_wall_clock_seconds for script, or None if unregistered.

    U5 将在 ONBOARDED[family]["min_wall_clock_seconds"][script] 登记 callable/int。
    ``params`` 必须按 schema.default → default_params → step.params 合并（与派发同源）。
    已登记预算计算失败必须抛出异常，不能与未登记的 None 混同。
    """
    registry = _load_onboarded_registry() if onboarded is None else onboarded
    if not script_name or not isinstance(registry, dict):
        return None
    for _family, spec in registry.items():
        if not isinstance(spec, dict):
            continue
        by_script = spec.get("min_wall_clock_seconds")
        if not isinstance(by_script, dict):
            continue
        if script_name not in by_script:
            continue
        entry = by_script[script_name]
        value = entry(params or {}) if callable(entry) else entry
        return int(value)
    return None


def _load_script_default_params(
    db: Session,
    steps: list[PlanStepIn],
) -> dict[tuple[str, str], dict]:
    """Load schema/default_params with dispatch's precedence for wall-clock checks."""

    keys = {(s.script_name, s.script_version) for s in steps}
    if not keys:
        return {}
    rows = db.execute(
        select(
            ScriptModel.name, ScriptModel.version, ScriptModel.param_schema, ScriptModel.default_params,
        ).where(
            ScriptModel.is_active.is_(True),
            ScriptModel.name.in_({k[0] for k in keys}),
        )
    ).all()
    out: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (r.name, r.version)
        if key not in keys:
            continue
        out[key] = merge_effective_params(r.param_schema, r.default_params)
    return out


def _effective_step_params(
    step: PlanStepIn,
    script_defaults: dict[tuple[str, str], dict],
) -> dict:
    """Apply step overrides to the schema + script defaults used by dispatch."""
    return merge_effective_params(
        None, script_defaults.get((step.script_name, step.script_version)), step.params,
    )


def _validate_onboarded_wall_clock(
    steps: list[PlanStepIn],
    db: Session | None = None,
    *,
    onboarded: dict | None = None,
    script_defaults: dict[tuple[str, str], dict] | None = None,
) -> None:
    """Require explicit positive timeout_seconds ≥ ONBOARDED budget (#3723 §3.3.1).

    Registered enabled steps must carry an explicit positive integer wall clock;
    omit / null / 0 / negative / below budget → 422. Control-plane
    ``STP_STEP_WALL_CLOCK_SECONDS`` is never consulted.
    """
    if not steps:
        return
    defaults = script_defaults
    if defaults is None:
        defaults = _load_script_default_params(db, steps) if db is not None else {}

    violations: list[dict] = []
    for step in steps:
        if step.enabled is False:
            continue
        effective = _effective_step_params(step, defaults)
        try:
            minimum = _min_wall_clock_for_step(
                step.script_name, effective, onboarded=onboarded,
            )
        except Exception:
            # F2: invalid effective defaults cannot turn a registered step into
            # an unregistered one. Reuse the existing parameter-error response.
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "INVALID_STEP_PARAMS",
                    "message": "步骤有效参数无法计算已登记的墙钟预算",
                    "problems": [{
                        "step_key": step.step_key,
                        "problem": "有效参数无法计算已登记的墙钟预算",
                    }],
                },
            ) from None
        if minimum is None:
            continue
        received = step.timeout_seconds
        # 省略/null → 记 null；0/负/正整数原样上报，不得冒充 env 推导值
        reported = None if received is None else int(received)
        ok = (
            received is not None
            and int(received) >= 1
            and int(received) >= int(minimum)
        )
        if not ok:
            violations.append({
                "step_key": step.step_key,
                "script_name": step.script_name,
                "timeout_seconds": reported,
                "min_wall_clock_seconds": int(minimum),
            })
    if violations:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "WALL_CLOCK_BELOW_ONBOARDED_BUDGET",
                "message": (
                    "已登记步骤必须显式配置正整数墙钟且不低于登记预算"
                    "（ADR-0061 D3.6 / #3723 §3.3.1）"
                ),
                "violations": violations,
            },
        )


def _validate_script_refs(db: Session, steps: list[PlanStepIn]) -> None:
    """Reject PlanStep entries that reference non-existent or inactive Scripts."""
    if not steps:
        return
    keys = {(s.script_name, s.script_version) for s in steps}
    from backend.models.script import Script as ScriptModel
    rows = db.execute(
        select(ScriptModel.name, ScriptModel.version).where(
            ScriptModel.is_active.is_(True),
            ScriptModel.name.in_({k[0] for k in keys}),
        )
    ).all()
    existing = {(r.name, r.version) for r in rows}
    missing = keys - existing
    if missing:
        formatted = [f"{n}:{v}" for n, v in sorted(missing)]
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_SCRIPT_REFS", "missing": formatted},
        )


def _validate_onboarded_teardown(
    steps: list[PlanStepIn],
    *,
    onboarded: dict | None = None,
) -> None:
    """Reject onboarded plans missing split teardown shape (#3723 §3.6.5).

    Must run after ``_validate_script_refs`` and before
    ``_validate_onboarded_wall_clock`` so co-violations return this code.
    """
    if not steps:
        return
    registry = (
        _device_return_contract.ONBOARDED if onboarded is None else onboarded
    )
    # PlanStepIn → mapping for the pure contract helper
    shaped = []
    for s in steps:
        shaped.append({
            "step_key": s.step_key,
            "script_name": s.script_name,
            "script_version": s.script_version,
            "stage": s.stage,
            "enabled": s.enabled,
        })
    violations = [
        v
        for v in _device_return_contract.validate_onboarded_teardown_shape(
            shaped, onboarded=registry,
        )
        if not (
            v.get("family") == "usb_net"
            and v.get("reason") == _device_return_contract.TEARDOWN_REASON_DISARM_MISSING
        )
    ]
    if not violations:
        return
    raise HTTPException(
        status_code=422,
        detail={
            "code": _device_return_contract.ONBOARDED_TEARDOWN_INVALID,
            "message": (
                "已接入专项计划必须符合拆分后的接入形态：含登记解除步骤且"
                "版本不低于最低版本；不得再用旧合并版 finish"
                "（ADR-0061 D2 / D8.3 / #3723 §3.6.5）"
            ),
            "violations": violations,
        },
    )


def _validate_step_param_values(steps: list[PlanStepIn], db: Session) -> None:
    """#977：有 ``param_schema`` 时，步骤参数的类型/枚举在保存期拒绝（422）。

    只校验已提供的键；未声明键属已接受的自由键模式，``required`` 不在此强制
    （wifi/suite 注入在派发期补键）。
    """
    from backend.models.script import Script as ScriptModel
    from backend.services.script_params import validate_params_against_schema

    if not steps:
        return
    keys = {(s.script_name, s.script_version) for s in steps}
    rows = db.execute(
        select(
            ScriptModel.name, ScriptModel.version, ScriptModel.param_schema,
        ).where(
            ScriptModel.is_active.is_(True),
            ScriptModel.name.in_({k[0] for k in keys}),
        )
    ).all()
    schemas = {
        (r.name, r.version): r.param_schema
        for r in rows
        if isinstance(r.param_schema, dict) and r.param_schema
    }
    if not schemas:
        return
    problems: list[dict] = []
    for step in steps:
        schema = schemas.get((step.script_name, step.script_version))
        if not schema:
            continue
        for problem in validate_params_against_schema(step.params or {}, schema):
            problems.append({"step_key": step.step_key, "problem": problem})
    if problems:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_STEP_PARAMS",
                "message": "步骤参数与脚本 param_schema 不匹配",
                "problems": problems[:20],
            },
        )


def _validate_stall_seconds_capability(
    steps: list[PlanStepIn],
    db: Session,
) -> None:
    """#136: ``stall_seconds > 0`` 要求脚本版本已接入 PROGRESS 打戳。

    停滞钟只认 stderr 的 PROGRESS 戳；引用旧版脚本（如 monkey_setup v2.2.0
    及更早）时打开停滞钟会在长静默段误杀。能力来自 script 表
    ``capabilities`` 列（#171，由版本目录 capabilities.json 登记）。
    """
    unsafe = sorted({
        f"{s.script_name}:{s.script_version}"
        for s in steps
        if s.stall_seconds is not None
        and s.stall_seconds > 0
        and not script_supports_progress(db, s.script_name, s.script_version)
    })
    if unsafe:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "STALL_REQUIRES_PROGRESS_SCRIPT",
                "steps": unsafe,
                "message": (
                    "stall_seconds>0 要求脚本版本已接入 PROGRESS 打戳；"
                    "请升级脚本版本或关闭停滞钟"
                ),
            },
        )


def _validate_no_legacy_aee_scripts(steps: list[PlanStepIn]) -> None:
    """Block new Plan definitions from introducing legacy AEE patrol scripts."""
    disabled = sorted({
        f"{step.script_name}:{step.script_version}"
        for step in steps
        if step.script_name in LEGACY_AEE_SCRIPT_NAMES
    })
    if disabled:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "LEGACY_AEE_SCRIPTS_DISABLED",
                "scripts": disabled,
            },
        )


def _plan_steps_include_legacy_aee_scripts(steps: list[PlanStep]) -> bool:
    return any(step.script_name in LEGACY_AEE_SCRIPT_NAMES for step in steps)


_SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE_CODE = "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"


def _raise_if_v2_trigger_anchor_plan(
    plan: Plan | None,
    *,
    status_code: int = 403,
    message: str = "system V2 trigger anchor plan is immutable and cannot be modified or executed via V1 API",
) -> None:
    if is_v2_trigger_anchor_plan(plan):
        raise HTTPException(
            status_code=status_code,
            detail={
                "code": _SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE_CODE,
                "message": message,
            },
        )


def _raise_if_hidden_legacy_aee_plan(plan: Plan | None, steps: list[PlanStep]) -> None:
    if plan is None:
        raise HTTPException(status_code=404, detail="plan not found")
    if _plan_steps_include_legacy_aee_scripts(steps):
        raise HTTPException(status_code=404, detail="plan not found")


def _raise_if_hidden_next_plan(db: Session, plan: Plan | None, plan_id: int) -> None:
    if plan is None:
        raise HTTPException(
            status_code=404,
            detail=f"next_plan_id {plan_id} not found",
        )
    steps = db.query(PlanStep).filter(PlanStep.plan_id == plan_id).all()
    if _plan_steps_include_legacy_aee_scripts(steps):
        raise HTTPException(
            status_code=404,
            detail=f"next_plan_id {plan_id} not found",
        )


def _raise_if_hidden_on_fail_plan(db: Session, plan: Plan | None, plan_id: int) -> None:
    if plan is None:
        raise HTTPException(
            status_code=404,
            detail=f"on_fail_plan_id {plan_id} not found",
        )
    steps = db.query(PlanStep).filter(PlanStep.plan_id == plan_id).all()
    if _plan_steps_include_legacy_aee_scripts(steps):
        raise HTTPException(
            status_code=404,
            detail=f"on_fail_plan_id {plan_id} not found",
        )


def _assemble_lifecycle_for_validation(
    steps: list[PlanStepIn],
    patrol_interval_seconds: int | None,
    timeout_seconds: int | None,
    barrier_timeout_seconds: int | None = None,
    barrier_max_wait_seconds: int | None = None,
) -> dict:
    """ADR-0020 §2：从 PlanStep 行 + 直列字段组装 lifecycle，仅用于 ``validate_pipeline_def``。

    与 dispatcher 的最终生成逻辑保持一致；params 只透传步骤级值（default_params
    在校验阶段不重要，pipeline_validator 只验结构）。
    """
    lifecycle: dict = {"init": [], "teardown": []}
    patrol_steps: list[dict] = []
    for s in sorted(steps, key=lambda x: (x.stage, x.sort_order)):
        if s.enabled is False:
            continue
        step_def = {
            "step_id": s.step_key,
            "action": f"script:{s.script_name}",
            "version": s.script_version,
            "params": s.params or {},
            "retry": s.retry,
        }
        # 与 dispatcher 同一判据：未配置的时间字段不写键（#2382）
        apply_step_timing_fields(
            step_def,
            timeout_seconds=s.timeout_seconds,
            stall_seconds=s.stall_seconds,
        )
        # U4b：atomic_group / skip_satisfies_delivery 未配置时不写键
        apply_atomic_step_fields(
            step_def,
            atomic_group=s.atomic_group,
            skip_satisfies_delivery=s.skip_satisfies_delivery,
        )
        if s.stage in ("init", "teardown"):
            lifecycle[s.stage].append(step_def)
        else:
            patrol_steps.append(step_def)
    if patrol_steps:
        lifecycle["patrol"] = {
            "interval_seconds": patrol_interval_seconds or 60,
            "steps": patrol_steps,
        }
    if timeout_seconds is not None:
        lifecycle["timeout_seconds"] = timeout_seconds
    if barrier_timeout_seconds is not None:
        lifecycle["barrier_timeout_seconds"] = barrier_timeout_seconds
    if barrier_max_wait_seconds is not None:
        lifecycle["barrier_max_wait_seconds"] = barrier_max_wait_seconds
    return lifecycle


_STALL_GATE_ERROR_MARK = "'stall_seconds' is a required property"


def _actionable_lifecycle_errors(errors: list[str]) -> list[str]:
    """把 jsonschema 的结构性报错翻译成可行动的一句话（#2016/#2382 同族：文案不指向修法＝没说）。

    只翻译这一条：schema 里 `stall_seconds` 唯一会被判「required」的场合，就是步骤
    `timeout_seconds == 0`（不限墙钟）时触发的 `if/then` 门禁。原始文案只说
    "is a required property"，客户端猜不到「0 需要停滞钟」这条规则从哪来、该怎么填。
    翻译放在**入口呈现层**而不是 `pipeline_validator`：控制面与 Agent 各有一份字节相同的
    validator（#738 已登记的重复实现），在这里加分支会让两份立刻分叉。
    """
    out: list[str] = []
    for err in errors:
        if _STALL_GATE_ERROR_MARK in err:
            path = err.split(":", 1)[0] if ":" in err else "(root)"
            out.append(
                f"{path}: timeout_seconds=0 表示不限墙钟，必须同时配 stall_seconds >= 1；"
                "停滞钟要求该步骤脚本已接入 PROGRESS 打戳（#115 阶段 2），"
                "否则请改填明确的服务端墙钟（引擎默认 300s）"
            )
        else:
            out.append(err)
    return out


def _validate_assembled_lifecycle(
    steps: list[PlanStepIn],
    patrol_interval_seconds: int | None,
    timeout_seconds: int | None,
    barrier_timeout_seconds: int | None = None,
    barrier_max_wait_seconds: int | None = None,
) -> None:
    """先组装、再用统一的 pipeline_validator 校验。"""
    has_patrol_steps = any(
        step.enabled is not False and step.stage == "patrol"
        for step in steps
    )
    if has_patrol_steps != (patrol_interval_seconds is not None):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_PATROL_CONFIGURATION",
                "message": (
                    "enabled patrol steps and patrol_interval_seconds "
                    "must either both exist or both be absent"
                ),
            },
        )
    # #2948：跨参数不变式在**写入边界**成立——此前 `barrier >= coord_timeout`
    # 只在 Agent env 加载处校验（adr0026_params），Plan 填的 barrier 两个字段经
    # dispatcher 原样进 lifecycle 后同样支配运行期行为（#872/#174 误杀前科），
    # 但 PUT/POST 畅通（实测 barrier=5 被 200 接受）。比较基准取 `_sched()` 的
    # 协调器存活窗——与 recycler 判死、env 校验同一真值源，不造第二套默认。
    # barrier_max_wait 非空=绝对硬顶：硬顶短于存活窗
    # 与不设 barrier 同效（host 一有迟滞即放弃同步），故同判。
    coord_timeout = get_scheduler_settings().coordinator_heartbeat_timeout_seconds
    for field, value in (
        ("barrier_timeout_seconds", barrier_timeout_seconds),
        ("barrier_max_wait_seconds", barrier_max_wait_seconds),
    ):
        if value is not None and value < coord_timeout:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "INVALID_BARRIER_CONFIGURATION",
                    "message": (
                        f"{field}={value} 小于协调器存活窗 coordinator_heartbeat_timeout"
                        f"={coord_timeout}s：host 级 barrier 必须活得过协调器判死窗，"
                        "否则批次将在正常迟滞处放弃同步（#872/#174 型误杀）。"
                        "调大该值或删除本字段（barrier_timeout 留空=Agent 侧 env 默认；"
                        "barrier_max_wait 留空=继承主机安全策略"
                        "（STP_BARRIER_MAX_WAIT_SECONDS → 1800s；"
                        "环境变量非正值才表示无硬顶））。"
                    ),
                    "field": field,
                    "coordinator_heartbeat_timeout_seconds": coord_timeout,
                },
            )
    lifecycle = _assemble_lifecycle_for_validation(
        steps, patrol_interval_seconds, timeout_seconds, barrier_timeout_seconds,
        barrier_max_wait_seconds,
    )
    is_valid, errors = validate_pipeline_def({"lifecycle": lifecycle})
    if not is_valid:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_LIFECYCLE", "errors": _actionable_lifecycle_errors(errors)},
        )


def _resolve_project_id(db: Session, project_key: Optional[str]) -> Optional[int]:
    if project_key is None:
        return None
    proj = db.query(TestProject).filter(TestProject.project_key == project_key).first()
    if proj is None:
        raise HTTPException(status_code=404, detail=f"project not found: {project_key}")
    return proj.id


def _resolve_specialty_id(db: Session, specialty_key: Optional[str]) -> Optional[int]:
    if specialty_key is None:
        return None
    spec = db.query(Specialty).filter(Specialty.key == specialty_key).first()
    if spec is None:
        raise HTTPException(status_code=404, detail=f"specialty not found: {specialty_key}")
    return spec.id


def _resolve_suite_id(db: Session, suite_name: Optional[str]) -> Optional[int]:
    """ADR-0030 v1.4（#404 PR-B）：套件对外引用键是 name（同 suites.py 口径）。"""
    if suite_name is None:
        return None
    suite = db.query(TestSuite).filter(TestSuite.name == suite_name).first()
    if suite is None:
        raise HTTPException(status_code=404, detail=f"suite not found: {suite_name}")
    return suite.id


@router.get("/specialties", response_model=ApiResponse[List[SpecialtyOut]])
def list_specialties(
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """D6 专项字典（#405 接线 + ADR-0072 D4.1）：Plan 编辑器下拉与列表分组的数据源。

    保持既有 3 字段（key / display_name / sort_order，不含 id）并附加只读 contract。
    字典是静态种子数据，无写端点——变更走代码 PR 与 Alembic 迁移。
    """
    rows = db.query(Specialty).order_by(Specialty.sort_order, Specialty.id).all()
    items: list[SpecialtyOut] = []
    for r in rows:
        spec = get_specialty_spec(r.key)
        items.append(
            SpecialtyOut(
                key=r.key,
                display_name=r.display_name,
                sort_order=r.sort_order,
                contract=(
                    SpecialtyContractOut.model_validate(spec.to_contract_dict())
                    if spec is not None
                    else None
                ),
            )
        )
    return ok(items)


def _plan_out(plan: Plan, steps: list) -> PlanOut:
    specialty_key = plan.specialty.key if plan.specialty else None
    raw_warnings = evaluate_plan_contract_warnings(specialty_key, steps)
    return PlanOut(
        id=plan.id,
        name=plan.name,
        description=plan.description,
        patrol_interval_seconds=plan.patrol_interval_seconds,
        timeout_seconds=plan.timeout_seconds,
        barrier_timeout_seconds=plan.barrier_timeout_seconds,
        barrier_max_wait_seconds=plan.barrier_max_wait_seconds,
        auto_archive_interval_seconds=plan.auto_archive_interval_seconds,
        next_plan_id=plan.next_plan_id,
        on_fail_plan_id=plan.on_fail_plan_id,
        fallback_device_scope=(
            plan.fallback_device_scope or FallbackDeviceScope.FAILED_ONLY.value
        ),
        auto_merge_on_fail=bool(plan.auto_merge_on_fail),
        watcher_policy=plan.watcher_policy,
        project_key=plan.project.project_key if plan.project else None,
        specialty_key=specialty_key,
        suite_name=plan.suite.name if plan.suite else None,
        created_by=plan.created_by,
        created_at=plan.created_at,
        updated_at=plan.updated_at,
        steps=[PlanStepOut.model_validate(s) for s in steps],
        is_vbus_flash=is_vbus_flash_plan_steps(steps),
        contract_warnings=[
            PlanContractWarningOut.model_validate(w) for w in raw_warnings
        ],
    )


MAX_CHAIN_DEPTH = 20
_PLAN_DAG_ADVISORY_LOCK_KEY = 0x53545044
_SYNTHETIC_NEW_PLAN_ID = -1


def _validate_plan_dag(
    db: Session,
    plan_id: int | None,
    next_plan_id: int | None,
    on_fail_plan_id: int | None = None,
) -> None:
    """Prevent cycles in the merged next/on_fail directed graph (ADR-0070 D4.1).

    锁定语义：
    - 全局 advisory lock，串行化 next/on_fail 边的并发改写。
    - 自环：``plan_id`` 指向自身的 next/on_fail 直接 422。
    - 目标存在性：next/on_fail 目标不存在或为隐藏 legacy AEE Plan 时 404。
    - 环检测：以当前 Plan 的**生效** next/on_fail 覆盖库内边后，从该节点 DFS。
    """
    if not db.get_bind().dialect.name.startswith("sqlite"):
        db.execute(
            text("SELECT pg_advisory_xact_lock(:pid)"),
            {"pid": _PLAN_DAG_ADVISORY_LOCK_KEY},
        )

    if plan_id is not None:
        if next_plan_id is not None and next_plan_id == plan_id:
            raise HTTPException(
                status_code=422, detail="next_plan_id cannot reference self",
            )
        if on_fail_plan_id is not None and on_fail_plan_id == plan_id:
            raise HTTPException(
                status_code=422, detail="on_fail_plan_id cannot reference self",
            )

    if next_plan_id is not None:
        next_plan = db.get(Plan, next_plan_id)
        _raise_if_v2_trigger_anchor_plan(
            next_plan,
            status_code=409,
            message=f"next_plan_id {next_plan_id} cannot reference a system V2 trigger anchor plan",
        )
        _raise_if_hidden_next_plan(db, next_plan, next_plan_id)
    if on_fail_plan_id is not None:
        on_fail_plan = db.get(Plan, on_fail_plan_id)
        _raise_if_v2_trigger_anchor_plan(
            on_fail_plan,
            status_code=409,
            message=f"on_fail_plan_id {on_fail_plan_id} cannot reference a system V2 trigger anchor plan",
        )
        _raise_if_hidden_on_fail_plan(db, on_fail_plan, on_fail_plan_id)

    if next_plan_id is None and on_fail_plan_id is None:
        return

    edges: dict[int, list[int]] = {}
    for row in db.query(Plan.id, Plan.next_plan_id, Plan.on_fail_plan_id).all():
        pid, stored_next, stored_fail = row
        if plan_id is not None and pid == plan_id:
            outs: list[int] = []
            if next_plan_id is not None:
                outs.append(next_plan_id)
            if on_fail_plan_id is not None:
                outs.append(on_fail_plan_id)
            edges[pid] = outs
        else:
            outs = []
            if stored_next is not None:
                outs.append(stored_next)
            if stored_fail is not None:
                outs.append(stored_fail)
            edges[pid] = outs

    if plan_id is None:
        synthetic_outs: list[int] = []
        if next_plan_id is not None:
            synthetic_outs.append(next_plan_id)
        if on_fail_plan_id is not None:
            synthetic_outs.append(on_fail_plan_id)
        edges[_SYNTHETIC_NEW_PLAN_ID] = synthetic_outs
        start = _SYNTHETIC_NEW_PLAN_ID
    else:
        start = plan_id

    visiting: set[int] = set()
    visited: set[int] = set()

    def _dfs(node: int, depth: int) -> None:
        if node in visiting:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Cycle detected in next_plan_id/on_fail_plan_id graph "
                    f"at plan {node}"
                ),
            )
        if node in visited:
            return
        if depth > MAX_CHAIN_DEPTH:
            raise HTTPException(
                status_code=422,
                detail=f"Chain exceeds max depth of {MAX_CHAIN_DEPTH}",
            )
        visiting.add(node)
        for nxt in edges.get(node, []):
            _dfs(nxt, depth + 1)
        visiting.remove(node)
        visited.add(node)

    _dfs(start, 0)


# ── CRUD ─────────────────────────────────────────────────────────────────

@router.post("/plans", response_model=ApiResponse[PlanOut], status_code=201)
def create_plan(
    payload: PlanCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    _validate_no_legacy_aee_scripts(payload.steps)
    _validate_plan_dag(db, None, payload.next_plan_id, payload.on_fail_plan_id)
    _validate_script_refs(db, payload.steps)
    _validate_step_param_values(payload.steps, db)
    _validate_stall_seconds_capability(payload.steps, db)
    # §3.6.5：接入形态校验须在墙钟之前（同请违两者时返回本节码）
    _validate_onboarded_teardown(payload.steps)
    # §3.3.2 C：登记预算须在通用 lifecycle 对 0/负数抢先拦截之前执行
    _validate_onboarded_wall_clock(payload.steps, db)
    validate_plan_steps_network_compatibility(payload.steps, as_unprocessable=True)
    _validate_assembled_lifecycle(
        payload.steps, payload.patrol_interval_seconds, payload.timeout_seconds,
        payload.barrier_timeout_seconds, payload.barrier_max_wait_seconds,
    )

    now = datetime.now(timezone.utc)
    plan = Plan(
        name=payload.name,
        description=payload.description,
        patrol_interval_seconds=payload.patrol_interval_seconds,
        timeout_seconds=payload.timeout_seconds,
        barrier_timeout_seconds=payload.barrier_timeout_seconds,
        barrier_max_wait_seconds=payload.barrier_max_wait_seconds,
        auto_archive_interval_seconds=payload.auto_archive_interval_seconds,
        next_plan_id=payload.next_plan_id,
        on_fail_plan_id=payload.on_fail_plan_id,
        fallback_device_scope=payload.fallback_device_scope,
        auto_merge_on_fail=payload.auto_merge_on_fail,
        watcher_policy=payload.watcher_policy,
        # ADR-0029（#405）：归属在创建时写入——新 Plan 不再恒 NULL
        project_id=_resolve_project_id(db, payload.project_key),
        specialty_id=_resolve_specialty_id(db, payload.specialty_key),
        suite_id=_resolve_suite_id(db, payload.suite_name),
        created_by=current_user.username if current_user else None,
        created_at=now,
        updated_at=now,
    )
    db.add(plan)
    db.flush()

    for s in payload.steps:
        db.add(PlanStep(
            plan_id=plan.id,
            step_key=s.step_key,
            script_name=s.script_name,
            script_version=s.script_version,
            stage=s.stage,
            sort_order=s.sort_order,
            timeout_seconds=s.timeout_seconds,
            stall_seconds=s.stall_seconds,
            params=s.params,
            retry=s.retry,
            enabled=s.enabled,
            atomic_group=s.atomic_group,
            skip_satisfies_delivery=bool(s.skip_satisfies_delivery),
            created_at=now,
        ))

    record_audit(
        db,
        action="plan_created",
        resource_type="plan",
        resource_id=plan.id,
        username=current_user.username if current_user else None,
        user_id=current_user.id if current_user else None,
        details={
            "name": plan.name,
            "step_count": len(payload.steps),
            **({"project_key": payload.project_key} if payload.project_key else {}),
            **({"specialty_key": payload.specialty_key} if payload.specialty_key else {}),
            **({"suite_name": payload.suite_name} if payload.suite_name else {}),
        },
        request=request,
    )
    # 审计与主变更同事务提交(get_db 不自动 commit,#281 CR 意见)
    db.commit()
    db.refresh(plan)
    steps = db.query(PlanStep).filter(PlanStep.plan_id == plan.id)\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    from backend.realtime.socketio_server import emit_plan_changed
    emit_plan_changed(plan.id, "created")
    return ok(_plan_out(plan, steps))


def _find_chain_tail(db: Session, plan_id: int) -> Plan:
    """沿 next_plan_id 走到链尾(带环保护);目标不存在时抛 404。"""
    seen: set[int] = set()
    cursor = db.get(Plan, plan_id)
    if cursor is None:
        raise HTTPException(status_code=404, detail="Plan not found")
    while cursor.next_plan_id is not None and cursor.id not in seen:
        seen.add(cursor.id)
        nxt = db.get(Plan, cursor.next_plan_id)
        if nxt is None:
            # 断链(指向已删除/丢失的 Plan):停在当前节点,视为链尾
            break
        cursor = nxt
    return cursor


def _lock_chain_tail(db: Session, plan_id: int) -> Plan:
    """锁内逐节点走到真正链尾（PostgreSQL 语义）。

    #281 二轮审查 P1：不能信任加锁前读到的链尾——并发追加会让「刚读到的
    链尾」在拿到锁时已经不是链尾。每到一个节点先 ``FOR UPDATE`` 再
    ``db.refresh()``，锁内重新确认；``next_plan_id`` 非空则继续走到新尾并
    加锁，直到 ``next_plan_id`` 为空。SQLite 测试环境无 FOR UPDATE 语义，
    退化为无锁走读。
    """
    if db.get_bind().dialect.name.startswith("sqlite"):
        return _find_chain_tail(db, plan_id)
    seen: set[int] = set()
    cursor = db.get(Plan, plan_id)
    if cursor is None:
        raise HTTPException(status_code=404, detail="Plan not found")
    while True:
        db.execute(text("SELECT id FROM plan WHERE id = :pid FOR UPDATE"), {"pid": cursor.id})
        db.refresh(cursor)  # 锁内重读:不信加锁前的值
        if cursor.next_plan_id is None:
            return cursor
        if cursor.id in seen or cursor.next_plan_id == cursor.id:
            # 环保护:回到已访问节点视为断链,当前节点即链尾
            return cursor
        seen.add(cursor.id)
        nxt = db.get(Plan, cursor.next_plan_id)
        if nxt is None:
            return cursor  # 断链(指向已删除/丢失的 Plan)
        cursor = nxt


@router.post("/plans/{plan_id}/append-chain-tail", response_model=ApiResponse[PlanOut], status_code=201)
def append_chain_tail(
    plan_id: int,
    payload: PlanChainTailCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """原子链尾追加(#281 P1/CR Major)。

    在一个事务内「锁定链尾 → 校验版本 → 创建新 Plan → 更新 next_plan_id」,
    任一校验失败整体回滚,不再产生孤立 Plan。此前前端先 POST /plans 再 PUT
    链尾:并发客户端先改链尾时 PUT 收到 409,但新 Plan 已提交成为孤立记录;
    链首不在最近 200 条列表时还会静默跳过连接并显示成功。
    """
    # 锁内走到真正链尾(#281 二轮 P1):每个节点 FOR UPDATE + refresh,
    # 不信加锁前的值——并发追加后原"链尾"已非尾时继续走到新尾并加锁。
    _raise_if_v2_trigger_anchor_plan(db.get(Plan, plan_id))
    tail = _lock_chain_tail(db, plan_id)
    _raise_if_v2_trigger_anchor_plan(tail)
    tail_steps = db.query(PlanStep).filter(PlanStep.plan_id == tail.id)\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    _raise_if_hidden_legacy_aee_plan(tail, tail_steps)
    _require_plan_owner_or_admin(tail, current_user)

    # 乐观锁:令牌与「锁内确认的真正链尾」updated_at 不一致即 409,整体回滚
    # (新 Plan 不落库)。令牌省略时(链尾超出最近 200 条窗口)仍以行锁串行化。
    if payload.expected_updated_at is not None:
        expected = payload.expected_updated_at
        if expected.tzinfo is None:
            expected = expected.replace(tzinfo=timezone.utc)
        if tail.updated_at != expected.astimezone(timezone.utc):
            raise HTTPException(
                status_code=409,
                detail="plan chain tail was modified by another session; reload and retry",
            )

    _validate_no_legacy_aee_scripts(payload.steps)
    _validate_script_refs(db, payload.steps)
    _validate_step_param_values(payload.steps, db)
    _validate_stall_seconds_capability(payload.steps, db)
    _validate_onboarded_teardown(payload.steps)
    _validate_onboarded_wall_clock(payload.steps, db)
    validate_plan_steps_network_compatibility(payload.steps, as_unprocessable=True)
    _validate_assembled_lifecycle(
        payload.steps, None, None, None, None,
    )

    now = datetime.now(timezone.utc)
    # #778（R01-F02 同源）：链尾专项缺省 = 继承链尾 Plan 的专项（链条延续
    # 语义，前端链尾 payload 不携带归属字段）；显式提供则按值解析。
    inherited_specialty_key = payload.specialty_key
    if inherited_specialty_key is None and tail.specialty is not None:
        inherited_specialty_key = tail.specialty.key
    new_plan = Plan(
        name=payload.name,
        description=payload.description,
        patrol_interval_seconds=None,
        timeout_seconds=None,
        barrier_timeout_seconds=None,
        barrier_max_wait_seconds=None,
        auto_archive_interval_seconds=None,
        next_plan_id=None,
        watcher_policy=None,
        project_id=_resolve_project_id(db, payload.project_key),
        specialty_id=_resolve_specialty_id(db, inherited_specialty_key),
        created_by=current_user.username,
        created_at=now,
        updated_at=now,
    )
    db.add(new_plan)
    db.flush()

    for s in payload.steps:
        db.add(PlanStep(
            plan_id=new_plan.id,
            step_key=s.step_key,
            script_name=s.script_name,
            script_version=s.script_version,
            stage=s.stage,
            sort_order=s.sort_order,
            timeout_seconds=s.timeout_seconds,
            stall_seconds=s.stall_seconds,
            params=s.params,
            retry=s.retry,
            enabled=s.enabled,
            atomic_group=s.atomic_group,
            skip_satisfies_delivery=bool(s.skip_satisfies_delivery),
            created_at=now,
        ))

    tail.next_plan_id = new_plan.id
    tail.updated_at = now

    record_audit(
        db,
        action="plan_created",
        resource_type="plan",
        resource_id=new_plan.id,
        username=current_user.username,
        user_id=current_user.id,
        details={"name": new_plan.name, "step_count": len(payload.steps),
                 "via": "append_chain_tail", "chain_tail_of": tail.id},
        request=request,
    )
    record_audit(
        db,
        action="plan_updated",
        resource_type="plan",
        resource_id=tail.id,
        username=current_user.username,
        user_id=current_user.id,
        details={"changed": ["next_plan_id"], "via": "append_chain_tail"},
        request=request,
    )
    # 审计与主变更同事务提交:任一校验失败(409)整体回滚,新 Plan 不落库
    db.commit()
    db.refresh(new_plan)
    steps = db.query(PlanStep).filter(PlanStep.plan_id == new_plan.id)\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    from backend.realtime.socketio_server import emit_plan_changed
    emit_plan_changed(tail.id, "updated")
    emit_plan_changed(new_plan.id, "created")
    return ok(_plan_out(new_plan, steps))


@router.get("/plans", response_model=PaginatedResponse)
def list_plans(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=_PLAN_LIST_MAX_LIMIT),
    project_key: Optional[str] = Query(None, description="ADR-0029: filter by project key"),
    specialty_key: Optional[str] = Query(None, description="ADR-0029 D6: filter by specialty key"),
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """计划列表（#3147：收敛到仓内统一的 `{items, total, skip, limit}` 契约）。

    此前返回 `ApiResponse[List[PlanOut]]`（裸数组，无 `total`），是仓内唯一一个
    "列表但没有总数"的端点 ⇒ 计划侧的截断**无法被任何消费方检测**（对比
    `devices`/`hosts`/`plan_runs`）。语义与 `devices.list_devices` 对齐。

    **legacy AEE 过滤必须在分页之前**：此前是 `offset/limit` 之后再用 Python 谓词
    滤掉含 `scan_aee` / `export_mobilelogs` 步的计划，于是 ① 页边界按**未过滤**行数
    算，翻页会重复/漏；② 任何 `total` 都会多算被隐藏的。谓词只认两个 `script_name`
    （`backend/agent/contracts/legacy_aee.py`），故下推为 `NOT EXISTS` 子查询。
    """
    plans = db.query(Plan)
    if project_key:
        # 未知 key 一律 404（与 projects 路由同语义）
        if db.query(TestProject).filter(TestProject.project_key == project_key).first() is None:
            raise HTTPException(status_code=404, detail="project not found")
        plans = plans.join(TestProject, Plan.project_id == TestProject.id) \
                     .filter(TestProject.project_key == project_key)
    if specialty_key:
        spec = db.query(Specialty).filter(Specialty.key == specialty_key).first()
        if spec is None:
            raise HTTPException(status_code=404, detail="specialty not found")
        plans = plans.filter(Plan.specialty_id == spec.id)

    # H3 锚点隔离（#4683）：排除 V2 系统锚点 Plan，同时保留 created_by IS NULL 的存量 Plan。
    plans = plans.filter(
        or_(
            Plan.created_by.is_(None),
            Plan.created_by != V2_TRIGGER_ANCHOR_CREATED_BY,
        )
    )
    hidden_ids = select(PlanStep.plan_id).where(
        PlanStep.script_name.in_(sorted(LEGACY_AEE_SCRIPT_NAMES))
    )
    plans = plans.filter(~Plan.id.in_(hidden_ids))

    total = plans.count()
    # `created_at` 同批创建可并列 ⇒ 必须补唯一 tie-breaker，否则 offset 翻页在跨请求
    # 间不是全序（#3123 同型判据）
    plans = plans.order_by(Plan.created_at.desc(), Plan.id.desc())\
        .offset(skip).limit(limit).all()

    if not plans:
        return PaginatedResponse(items=[], total=total, skip=skip, limit=limit)

    plan_ids = [p.id for p in plans]
    all_steps = db.query(PlanStep).filter(PlanStep.plan_id.in_(plan_ids))\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    steps_by_plan: dict[int, list] = {}
    for s in all_steps:
        steps_by_plan.setdefault(s.plan_id, []).append(s)

    items = [
        _plan_out(p, steps_by_plan.get(p.id, []))
        for p in plans
    ]
    return PaginatedResponse(items=items, total=total, skip=skip, limit=limit)


@router.get("/plans/{plan_id}", response_model=ApiResponse[PlanOut])
def get_plan(
    plan_id: int,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    plan = db.get(Plan, plan_id)
    if is_v2_trigger_anchor_plan(plan):
        raise HTTPException(status_code=404, detail="plan not found")
    steps = db.query(PlanStep).filter(PlanStep.plan_id == plan_id)\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    _raise_if_hidden_legacy_aee_plan(plan, steps)
    return ok(_plan_out(plan, steps))


def _projection_plan_not_found() -> None:
    raise HTTPException(
        status_code=404,
        detail={"code": "PLAN_NOT_FOUND", "message": "plan not found"},
    )


@router.get(
    "/plans/{plan_id}/parameter-projection",
    response_model=ApiResponse[ParameterProjection],
)
def get_plan_parameter_projection(
    plan_id: int,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    plan = db.get(Plan, plan_id)
    if plan is None or is_v2_trigger_anchor_plan(plan):
        _projection_plan_not_found()
    steps = db.query(PlanStep).filter(PlanStep.plan_id == plan_id)\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    if _plan_steps_include_legacy_aee_scripts(steps):
        _projection_plan_not_found()
    metadata = _fetch_script_metadata(db, steps)
    project_log_profile = resolve_project_log_profile_static(
        db, steps, plan_project_id=plan.project_id,
    )
    return ok(project_saved_plan(
        plan, steps, metadata,
        authority="当前已保存 Plan 与步骤；未创建 PlanRun",
        project_log_profile=project_log_profile,
    ))


@router.post(
    "/plans/parameter-projection",
    response_model=ApiResponse[ParameterProjection],
)
def draft_parameter_projection(
    payload: DraftParameterProjectionIn,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    metadata = _fetch_script_metadata(db, payload.steps)
    project_log_profile = resolve_project_log_profile_static(
        db, payload.steps, project_key=payload.project_key,
    )
    return ok(project_draft(
        payload.model_dump(),
        payload.steps,
        metadata,
        project_log_profile=project_log_profile,
    ))


@router.post(
    "/plans/sync-standard-presteps-draft",
    response_model=ApiResponse[SyncStandardPrestepsDraftOut],
)
def sync_standard_presteps_draft(
    payload: SyncStandardPrestepsDraftIn,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """ADR-0072 D3.3：无状态草稿标准前置合成（仅登录可读、零数据库写入、幂等）。

    前端预览合成 diff 后，统一经既有 PUT/POST /api/v1/plans 落库，自动复用鉴权、
    行锁、expected_updated_at 乐观并发与同事务审计。
    """
    result = synthesize_standard_presteps_draft(
        db,
        specialty_key=payload.specialty_key,
        steps=payload.steps,
    )
    return ok(SyncStandardPrestepsDraftOut.model_validate(result))


@router.put("/plans/{plan_id}", response_model=ApiResponse[PlanOut])
def update_plan(
    plan_id: int,
    payload: PlanUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    # 行锁:两个浏览器并发 PUT 同一 Plan 时串行化,配合下面的乐观锁令牌,
    # step 全量 DELETE+INSERT 替换不再出现"后到者覆盖先到者"的静默丢失。
    # (SQLite 测试环境无 FOR UPDATE 语义,跳过。)
    if not db.get_bind().dialect.name.startswith("sqlite"):
        db.execute(text("SELECT id FROM plan WHERE id = :pid FOR UPDATE"), {"pid": plan_id})

    plan = db.get(Plan, plan_id)
    _raise_if_v2_trigger_anchor_plan(plan)
    steps = db.query(PlanStep).filter(PlanStep.plan_id == plan_id)\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    _raise_if_hidden_legacy_aee_plan(plan, steps)
    _require_plan_owner_or_admin(plan, current_user)

    # 乐观锁(#281 CR 意见):expected_updated_at 为必填——缺省即拒绝,
    # 杜绝"旧客户端不带令牌绕过并发防护"的路径。
    if payload.expected_updated_at is None:
        raise HTTPException(
            status_code=422,
            detail="expected_updated_at is required for plan updates",
        )
    expected = payload.expected_updated_at
    if expected.tzinfo is None:
        expected = expected.replace(tzinfo=timezone.utc)
    if plan.updated_at != expected.astimezone(timezone.utc):
        raise HTTPException(
            status_code=409,
            detail="plan was modified by another session; reload and retry",
        )

    if payload.name is not None:
        plan.name = payload.name
    if payload.description is not None:
        plan.description = payload.description
    fields_set = getattr(payload, "model_fields_set", set())
    if "patrol_interval_seconds" in fields_set:
        plan.patrol_interval_seconds = payload.patrol_interval_seconds
    if "timeout_seconds" in fields_set:
        plan.timeout_seconds = payload.timeout_seconds
    if "barrier_timeout_seconds" in fields_set:
        plan.barrier_timeout_seconds = payload.barrier_timeout_seconds
    if "barrier_max_wait_seconds" in fields_set:
        plan.barrier_max_wait_seconds = payload.barrier_max_wait_seconds
    if "auto_archive_interval_seconds" in fields_set:
        plan.auto_archive_interval_seconds = payload.auto_archive_interval_seconds
    if payload.watcher_policy is not None:
        plan.watcher_policy = payload.watcher_policy

    # ADR-0029（#405）+ P1-B2：归属按 fields_set 局部更新——前端「不变即省略」
    # （#405 审计纪律）；显式提供才落，None = 显式「不限」（GENERIC 同义）。
    # #882：specialty_key 改可选后与 project_key 语义完全一致，普通编辑不再 422。
    if "project_key" in fields_set:
        plan.project_id = _resolve_project_id(db, payload.project_key)
    if "specialty_key" in fields_set:
        plan.specialty_id = _resolve_specialty_id(db, payload.specialty_key)
    # ADR-0030 v1.4（#404 PR-B）：显式 null = 解绑，回到 P0 文件真源模式
    if "suite_name" in fields_set:
        plan.suite_id = _resolve_suite_id(db, payload.suite_name)

    # DAG validation for next_plan_id / on_fail_plan_id changes (merged graph).
    if "next_plan_id" in fields_set or "on_fail_plan_id" in fields_set:
        effective_next = (
            payload.next_plan_id if "next_plan_id" in fields_set else plan.next_plan_id
        )
        effective_on_fail = (
            payload.on_fail_plan_id
            if "on_fail_plan_id" in fields_set
            else plan.on_fail_plan_id
        )
        _validate_plan_dag(db, plan_id, effective_next, effective_on_fail)
        if "next_plan_id" in fields_set:
            plan.next_plan_id = payload.next_plan_id
        if "on_fail_plan_id" in fields_set:
            plan.on_fail_plan_id = payload.on_fail_plan_id
    if "fallback_device_scope" in fields_set and payload.fallback_device_scope is not None:
        plan.fallback_device_scope = payload.fallback_device_scope
    if "auto_merge_on_fail" in fields_set and payload.auto_merge_on_fail is not None:
        plan.auto_merge_on_fail = payload.auto_merge_on_fail

    plan.updated_at = datetime.now(timezone.utc)

    # Step replacement
    if payload.steps is not None:
        _validate_no_legacy_aee_scripts(payload.steps)
        _validate_script_refs(db, payload.steps)
        _validate_step_param_values(payload.steps, db)
        _validate_stall_seconds_capability(payload.steps, db)
        _validate_onboarded_teardown(payload.steps)
        _validate_onboarded_wall_clock(payload.steps, db)
        validate_plan_steps_network_compatibility(payload.steps, as_unprocessable=True)
        _validate_assembled_lifecycle(
            payload.steps,
            plan.patrol_interval_seconds,
            plan.timeout_seconds,
            plan.barrier_timeout_seconds,
            plan.barrier_max_wait_seconds,
        )
        db.execute(text("DELETE FROM plan_step WHERE plan_id = :pid"), {"pid": plan_id})
        now = datetime.now(timezone.utc)
        for s in payload.steps:
            db.add(PlanStep(
                plan_id=plan.id,
                step_key=s.step_key,
                script_name=s.script_name,
                script_version=s.script_version,
                stage=s.stage,
                sort_order=s.sort_order,
                timeout_seconds=s.timeout_seconds,
                stall_seconds=s.stall_seconds,
                params=s.params,
                retry=s.retry,
                enabled=s.enabled,
                atomic_group=s.atomic_group,
                skip_satisfies_delivery=bool(s.skip_satisfies_delivery),
                created_at=now,
            ))
    elif {"patrol_interval_seconds", "timeout_seconds",
          "barrier_timeout_seconds", "barrier_max_wait_seconds"} & fields_set:
        # #2948：条件集补 barrier_max_wait_seconds——原漏项让「只改硬顶」的
        # PUT 不进任何再校验；调用同时补第 5 参，否则 max_wait 恒不被比对。
        _validate_assembled_lifecycle(
            steps,
            plan.patrol_interval_seconds,
            plan.timeout_seconds,
            plan.barrier_timeout_seconds,
            plan.barrier_max_wait_seconds,
        )

    record_audit(
        db,
        action="plan_updated",
        resource_type="plan",
        resource_id=plan.id,
        username=current_user.username,
        user_id=current_user.id,
        # 只记字段名不记值:watcher_policy 等可能含敏感配置
        details={"changed": sorted(payload.model_fields_set - {"expected_updated_at"}), "step_count": len(payload.steps or steps)},
        request=request,
    )
    # 审计与主变更同事务提交(get_db 不自动 commit,#281 CR 意见)
    db.commit()
    db.refresh(plan)
    steps = db.query(PlanStep).filter(PlanStep.plan_id == plan_id)\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    from backend.realtime.socketio_server import emit_plan_changed
    emit_plan_changed(plan.id, "updated")
    return ok(_plan_out(plan, steps))


def _assert_plan_deletable(db: Session, plan_id: int) -> None:
    """Reject delete when FK dependents would block commit (avoid 500 IntegrityError)."""
    if db.query(PlanRun.id).filter(
        PlanRun.plan_id == plan_id, PlanRun.status == "RUNNING"
    ).first():
        raise HTTPException(
            status_code=409, detail="cannot delete plan with active runs"
        )

    run_count = db.query(func.count()).select_from(PlanRun).filter(
        PlanRun.plan_id == plan_id
    ).scalar()
    if run_count:
        raise HTTPException(
            status_code=409,
            # #2836：原话「remove or archive plan runs first」**两条出路都不存在**——
            # 没有删 plan_run 的端点，`POST /plan-runs/{id}/archive` 归档的是日志、
            # 且本守卫只看 PlanRun 行数 ⇒ 按提示操作一万次也删不掉。改成陈述真实事实：
            # 历史按设计保留、run 由 retention 按 PLAN_RUN_RETENTION_DAYS 老化、
            # 想立刻停用请 PUT 改名标注（plan 无 enabled/archived 列，别再发明一个）。
            detail=(
                f"plan has {run_count} execution record(s); they are kept as history, "
                "so the plan cannot be deleted (there is no plan-run delete endpoint — "
                "runs age out via run retention under PLAN_RUN_RETENTION_DAYS). "
                "To take it out of service, rename it via PUT /api/v1/plans/"
                f"{plan_id} (e.g. prefix '[deprecated] ')."
            ),
        )

    from backend.models.schedule import TaskSchedule

    sched_count = db.query(func.count()).select_from(TaskSchedule).filter(
        TaskSchedule.plan_id == plan_id
    ).scalar()
    if sched_count:
        raise HTTPException(
            status_code=409,
            detail="cannot delete plan referenced by task schedules",
        )

    chain_parent = db.query(Plan.id).filter(Plan.next_plan_id == plan_id).first()
    if chain_parent:
        raise HTTPException(
            status_code=409,
            detail=f"cannot delete plan referenced as next_plan by plan {chain_parent[0]}",
        )

    on_fail_parent = db.query(Plan.id).filter(Plan.on_fail_plan_id == plan_id).first()
    if on_fail_parent:
        raise HTTPException(
            status_code=409,
            detail=(
                "cannot delete plan referenced as on_fail_plan by "
                f"plan {on_fail_parent[0]}"
            ),
        )


@router.delete("/plans/{plan_id}", response_model=ApiResponse[dict])
def delete_plan(
    plan_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
    expected_updated_at: Optional[datetime] = Query(default=None),
):
    plan = db.get(Plan, plan_id)
    _raise_if_v2_trigger_anchor_plan(plan)
    steps = db.query(PlanStep).filter(PlanStep.plan_id == plan_id)\
        .order_by(PlanStep.stage, PlanStep.sort_order).all()
    _raise_if_hidden_legacy_aee_plan(plan, steps)
    _require_plan_owner_or_admin(plan, current_user)
    _assert_plan_deletable(db, plan_id)

    # 删除乐观锁(#281 P2):与 update 的 expected_updated_at 对称——旧页面
    # 不能删除已被其他客户端修改的 Plan。令牌可省略(兼容旧客户端),携带
    # 且不匹配时 409。
    if expected_updated_at is not None:
        expected = expected_updated_at
        if expected.tzinfo is None:
            expected = expected.replace(tzinfo=timezone.utc)
        if plan.updated_at != expected.astimezone(timezone.utc):
            raise HTTPException(
                status_code=409,
                detail="plan was modified by another session; reload and retry",
            )

    plan_name = plan.name

    record_audit(
        db,
        action="plan_deleted",
        resource_type="plan",
        resource_id=plan_id,
        username=current_user.username,
        user_id=current_user.id,
        details={"name": plan_name},
        request=request,
    )
    try:
        db.delete(plan)
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.exception("plan delete blocked by FK for plan_id=%s", plan_id)
        raise HTTPException(
            status_code=409,
            detail="cannot delete plan while related records still exist",
        ) from None
    from backend.realtime.socketio_server import emit_plan_changed
    emit_plan_changed(plan_id, "deleted")
    return ok({"deleted": plan_id})


# ── Dispatch ─────────────────────────────────────────────────────────────


def _dispatch_warnings(db: Session, device_ids: list[int]) -> list[dict]:
    """#1356 增强：派发前提示可疑设备（不阻断，由调用方决定）。

    覆盖两类"会拖垮整批派发"的设备：
    - placeholder_serial：serial 为占位值（多 host 可同时识别 → host 归属漂移
      → dispatch 阶段被 device_host_drift 拦截，整批派发失败）
    - device_not_online：非 ONLINE（准入 pump 会因 device_offline blocker 等待）
    """
    if not device_ids:
        return []
    rows = (
        db.query(Device.id, Device.serial, Device.host_id, Device.status)
        .filter(Device.id.in_(device_ids))
        .all()
    )
    warnings: list[dict] = []
    debt_ids = devices_with_open_debt_sync(db, device_ids)
    manual_net_holders = {
        row.device_id: row.holder
        for row in db.execute(
            select(DeviceLease.device_id, DeviceLease.holder).where(
                DeviceLease.device_id.in_(device_ids),
                DeviceLease.status == LeaseStatus.ACTIVE.value,
                DeviceLease.lease_type == LeaseType.MAINTENANCE.value,
                DeviceLease.reason == "manual_network_supply",
            )
        ).all()
    }
    for dev_id, serial, host_id, status in rows:
        if dev_id in manual_net_holders:
            holder = manual_net_holders[dev_id] or "unknown"
            warnings.append({
                "device_id": dev_id, "serial": serial, "host_id": host_id,
                "code": "manual_network_supply_occupied",
                "holder": holder,
                "message": (
                    f"设备正由管理员 {holder} 手动调试供网占用——"
                    "请先在「网络供给」页释放后再派发（ADR-0066 D2.5）"
                ),
            })
        if dev_id in debt_ids:
            warnings.append({
                "device_id": dev_id, "serial": serial, "host_id": host_id,
                "code": "device_return_debt",
                "message": "设备有未关闭的归还欠账——不可派发，直至清偿或人工放行（ADR-0061 D5）",
            })
        if is_placeholder_serial(serial):
            warnings.append({
                "device_id": dev_id, "serial": serial, "host_id": host_id,
                "code": "placeholder_serial",
                "message": (
                    "serial 为占位值——多台 host 的 adb 可同时识别，host 归属"
                    "可能漂移，派发会被 device_host_drift 拦截（#1356）"
                ),
            })
        if status != "ONLINE":
            warnings.append({
                "device_id": dev_id, "serial": serial, "host_id": host_id,
                "code": "device_not_online", "status": status,
                "message": "设备非 ONLINE——准入阶段会等待该设备（建议排除）",
            })
    return warnings


@router.post("/plans/{plan_id}/run/preview", response_model=ApiResponse[dict])
def preview_plan_run(
    plan_id: int,
    payload: PlanRunTrigger,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    _raise_if_v2_trigger_anchor_plan(db.get(Plan, plan_id))
    pool_id, alias_name = resolve_requested_network_pool_id(
        payload.network_pool_id, payload.wifi_pool_id,
    )
    require_network_pool_matches_plan(db, plan_id, pool_id, alias_name=alias_name)
    try:
        # B12-U11：HTTP 接线钉子——preview 不经 prepare，必须显式调用共享闸。
        assert_atomic_protection_gate(db, plan_id, list(payload.device_ids))
        preview = preview_plan_dispatch_sync(
            plan_id=plan_id,
            device_ids=payload.device_ids,
            db=db,
        )
    except PlanDispatchError as e:
        raise HTTPException(status_code=400, detail=e.detail()) from e
    # #1356 增强：可疑设备提示（不阻断）
    warnings = _dispatch_warnings(db, list(payload.device_ids))
    if warnings:
        preview["warnings"] = warnings
    return ok(preview)


@router.post("/plans/{plan_id}/run", response_model=ApiResponse[PlanRunSummaryOut])
def run_plan(
    plan_id: int,
    payload: PlanRunTrigger,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """ADR-0026 — MANUAL dispatch via admission queue.

    ``prepare_plan_run`` creates a ``QUEUED`` PlanRun; the admission pump
    verifies, syncs, and materialises jobs asynchronously.
    """
    _raise_if_v2_trigger_anchor_plan(db.get(Plan, plan_id))
    # ADR-0067 v1.1 D4.4：升级窗口内携带旧 stp-l1-v1 / stp-l1-v2 指纹一律返回
    # 409 PLAN_CONFIRMATION_CHANGED（先于易变资源池/准入校验，确保前端清空旧预览
    # 并触发重新预览获取 v3 指纹，零 DB 写入）。
    if (
        payload.confirmation_fingerprint is not None
        and is_legacy_fingerprint_format(payload.confirmation_fingerprint)
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PLAN_CONFIRMATION_CHANGED",
                "message": "计划配置已变化，请重新预览并确认",
            },
        )
    run_context: dict = {"dispatch_state": initial_dispatch_state()}
    if payload.note:
        run_context["note"] = payload.note
    # #1356 增强：可疑设备提示（不阻断；记录在 run_context 供前端/运维可见）
    dispatch_warnings = _dispatch_warnings(db, list(payload.device_ids))
    if dispatch_warnings:
        run_context["dispatch_warnings"] = dispatch_warnings
        logger.warning(
            "dispatch_warnings plan=%d devices=%d suspicious=%d first=%s",
            plan_id, len(payload.device_ids), len(dispatch_warnings),
            dispatch_warnings[0].get("code"),
        )
    pool_id, alias_name = resolve_requested_network_pool_id(
        payload.network_pool_id, payload.wifi_pool_id,
    )
    pool = require_network_pool_matches_plan(
        db, plan_id, pool_id, alias_name=alias_name,
    )
    if pool_id is not None:
        run_context["network_pool_id"] = pool_id
        if payload.wifi_pool_id is not None or (
            pool is not None and pool.resource_type == "wifi"
        ):
            run_context["wifi_pool_id"] = pool_id

    try:
        # B12-U11：HTTP 接线钉子——与 preview 对称显式调用；prepare 内亦挂同一闸。
        assert_atomic_protection_gate(db, plan_id, list(payload.device_ids))
        pr = prepare_plan_run(
            plan_id=plan_id,
            device_ids=payload.device_ids,
            triggered_by=current_user.username if current_user else "api",
            db=db,
            run_type="MANUAL",
            run_context=run_context,
            confirmation_fingerprint=payload.confirmation_fingerprint,
        )
    except PlanConfirmationChanged:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PLAN_CONFIRMATION_CHANGED",
                "message": "计划配置已变化，请重新预览并确认",
            },
        ) from None
    except PlanDispatchError as e:
        raise HTTPException(status_code=400, detail=e.detail()) from e

    logger.info(
        "manual_dispatch_queued plan=%d plan_run=%d devices=%d by=%s",
        plan_id, pr.id, len(payload.device_ids),
        current_user.username if current_user else "api",
    )
    return ok(PlanRunSummaryOut(
        id=pr.id, plan_id=pr.plan_id, status=pr.status,
        run_type=pr.run_type,
        triggered_by=pr.triggered_by, started_at=pr.started_at,
        ended_at=pr.ended_at, result_summary=pr.result_summary,
        run_context=pr.run_context, plan_snapshot=pr.plan_snapshot,
        parent_plan_run_id=pr.parent_plan_run_id,
        root_plan_run_id=pr.root_plan_run_id,
        chain_index=pr.chain_index or 0,
        next_plan_triggered=bool(pr.next_plan_triggered),
        chain_role=getattr(pr, "chain_role", None) or "root",
        target_device_scope=getattr(pr, "target_device_scope", None),
        fallback_plan_triggered=bool(
            getattr(pr, "fallback_plan_triggered", False)
        ),
    ))
