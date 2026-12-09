"""L1 确认指纹（#3653 §3.2，ADR-0060 D5，ADR-0067 D4）。

preview 与 prepare 共用本模块的 canonical 文档与 HMAC。密钥是现有
``JWT_SECRET_KEY``（``backend.core.security.SECRET_KEY``），不新增 env，
不记录密钥、canonical 原文或摘要输入。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.security import SECRET_KEY
from backend.models.plan import Plan, PlanStep
from backend.models.project import TestProject
from backend.services.plan_dispatcher_core import PlanDispatchError
from backend.services.project_log_profile import (
    DISPATCH_STATUSES,
    STATUS_APPLIED,
    STATUS_NOT_APPLICABLE,
    VALID_RESOLUTION_SOURCES,
)

FINGERPRINT_PREFIX = "stp-l1-v3:"
DOMAIN_SEPARATOR = "stp-plan-confirmation-v3"
_FINGERPRINT_RE = re.compile(r"^stp-l1-v3:[0-9a-f]{64}$")
_LEGACY_FINGERPRINT_RE = re.compile(r"^stp-l1-v[12]:[0-9a-f]{64}$")

_PLAN_FIELDS = (
    "id",
    "name",
    "description",
    "patrol_interval_seconds",
    "timeout_seconds",
    "barrier_timeout_seconds",
    "barrier_max_wait_seconds",
    "auto_archive_interval_seconds",
    "watcher_policy",
    "next_plan_id",
    # ADR-0070 / B15 U1：失败兜底链与失败 merge 策略进入 L1 确认指纹。
    "on_fail_plan_id",
    "fallback_device_scope",
    "auto_merge_on_fail",
    "project_id",
    "specialty_id",
    "suite_id",
    "created_by",
    "updated_at",
)


class PlanConfirmationChanged(PlanDispatchError):
    """预览指纹与 prepare 实际读取的配置不一致。不得携带原配置或新 token。"""

    def __init__(self) -> None:
        super().__init__("计划配置已变化，请重新预览并确认")


def fingerprint_format_ok(value: str) -> bool:
    return bool(_FINGERPRINT_RE.fullmatch(value))


def is_legacy_fingerprint_format(value: str) -> bool:
    """ADR-0067 v1.1 D4.4：识别旧版 ``stp-l1-v1:`` / ``stp-l1-v2:`` 格式指纹。"""
    return bool(_LEGACY_FINGERPRINT_RE.fullmatch(value))


def _utc_text(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _json_ready(value: Any) -> Any:
    if isinstance(value, datetime):
        return _utc_text(value)
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    return value


def _schema_defaults(param_schema: Any) -> dict[str, Any]:
    """只保留决定合并值的 schema.default，丢掉 label/description。"""
    if not isinstance(param_schema, dict):
        return {}
    defaults: dict[str, Any] = {}
    for key, field in param_schema.items():
        if isinstance(field, dict) and "default" in field:
            defaults[str(key)] = deepcopy(field["default"])
    return defaults


def _step_sort_key(step: PlanStep) -> tuple:
    return (
        step.stage or "",
        0 if step.sort_order is None else step.sort_order,
        step.step_key or "",
        0 if step.id is None else step.id,
    )


def _canonical_project_log_profile(
    plan: Plan,
    project_log_profile: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """ADR-0067 v1.1 D4.1：纳入确认文档的受控 ``project_log_profile`` 块。

    - 仅允许 5 个派发/预览态（绝不允许 ``pending_devices`` 或 ``skipped_unbound_plan``
      进入确认指纹）；
    - 必含 ``status``、``resolution_source``（``plan_bound`` / ``device_derived`` / ``None``）、
      ``project_id``、``project_key``；
    - ``status == 'applied'`` 时包含 ``log_profile_version`` 与非 ``null`` 规范化
      ``effective_profile``，且 ``resolution_source`` 必须为 ``plan_bound`` 或
      ``device_derived``；
    - ``status != 'applied'`` 时 ``log_profile_version`` 置 ``None``、
      ``effective_profile`` 置 ``{}``，避免对未生效的 Plan 产生无关指纹失效。
    """
    if project_log_profile is None:
        return {
            "status": STATUS_NOT_APPLICABLE,
            "resolution_source": None,
            "project_id": getattr(plan, "project_id", None),
            "project_key": None,
            "log_profile_version": None,
            "effective_profile": {},
        }
    status = project_log_profile.get("status")
    if status not in DISPATCH_STATUSES:
        raise ValueError(
            f"invalid project_log_profile status for confirmation fingerprint: {status!r}"
        )
    resolution_source = project_log_profile.get("resolution_source")
    if resolution_source is not None and resolution_source not in VALID_RESOLUTION_SOURCES:
        raise ValueError(
            "invalid project_log_profile resolution_source for confirmation "
            f"fingerprint: {resolution_source!r}"
        )
    project_id = project_log_profile.get("project_id")
    project_key = project_log_profile.get("project_key")
    if status == STATUS_APPLIED:
        if resolution_source not in VALID_RESOLUTION_SOURCES:
            raise ValueError(
                "applied project_log_profile requires resolution_source in "
                f"{sorted(VALID_RESOLUTION_SOURCES)}; got {resolution_source!r}"
            )
        raw_profile = project_log_profile.get("effective_profile") or {}
        effective = {
            str(k): _json_ready(deepcopy(v))
            for k, v in raw_profile.items()
            if v is not None
        }
        return {
            "status": STATUS_APPLIED,
            "resolution_source": resolution_source,
            "project_id": project_id,
            "project_key": project_key,
            "log_profile_version": project_log_profile.get("log_profile_version"),
            "effective_profile": effective,
        }
    return {
        "status": status,
        "resolution_source": resolution_source,
        "project_id": project_id,
        "project_key": project_key,
        "log_profile_version": None,
        "effective_profile": {},
    }


def canonical_confirmation_document(
    plan: Plan,
    steps: list[PlanStep],
    script_metadata: dict[tuple[str, str], dict[str, Any]],
    project_log_profile: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """确认对象。说明、设备列表/WiFi 选择、套件内容与主机管控不进入此文档；
    项目日志预设经 D4.1 受控块纳入。"""
    plan_doc = {
        name: _json_ready(getattr(plan, name))
        for name in _PLAN_FIELDS
    }
    step_docs = []
    referenced: set[tuple[str, str]] = set()
    for step in sorted(steps, key=_step_sort_key):
        referenced.add((step.script_name, step.script_version))
        step_docs.append({
            "id": step.id,
            "plan_id": step.plan_id,
            "step_key": step.step_key,
            "script_name": step.script_name,
            "script_version": step.script_version,
            "stage": step.stage,
            "sort_order": step.sort_order,
            "timeout_seconds": step.timeout_seconds,
            "stall_seconds": step.stall_seconds,
            "params": _json_ready(deepcopy(step.params) if step.params is not None else None),
            "retry": step.retry,
            "enabled": bool(step.enabled),
            "created_at": _utc_text(step.created_at),
        })
    scripts = []
    for name, version in sorted(referenced):
        meta = script_metadata.get((name, version), {})
        scripts.append({
            "name": name,
            "version": version,
            "schema_defaults": _schema_defaults(meta.get("param_schema")),
            "default_params": _json_ready(deepcopy(meta.get("default_params") or {})),
        })
    return {
        "plan": plan_doc,
        "steps": step_docs,
        "scripts": scripts,
        "project_log_profile": _canonical_project_log_profile(plan, project_log_profile),
    }


def _canonical_bytes(document: dict[str, Any]) -> bytes:
    return json.dumps(
        document,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def confirmation_fingerprint(
    plan: Plan,
    steps: list[PlanStep],
    script_metadata: dict[tuple[str, str], dict[str, Any]],
    project_log_profile: Mapping[str, Any] | None = None,
) -> str:
    payload = _canonical_bytes(
        canonical_confirmation_document(
            plan, steps, script_metadata, project_log_profile=project_log_profile,
        ),
    )
    digest = hmac.new(
        SECRET_KEY.encode("utf-8"),
        DOMAIN_SEPARATOR.encode("utf-8") + b"\0" + payload,
        hashlib.sha256,
    ).hexdigest()
    return FINGERPRINT_PREFIX + digest


def assert_confirmation_matches(
    plan: Plan,
    steps: list[PlanStep],
    script_metadata: dict[tuple[str, str], dict[str, Any]],
    presented: str | None,
    project_log_profile: Mapping[str, Any] | None = None,
) -> None:
    """缺省或 NULL 不比较。已携带的指纹必须与本次实际读取对象一致（旧 v1/v2 一律拒）。"""
    if presented is None:
        return
    if not fingerprint_format_ok(presented):
        raise PlanConfirmationChanged()
    expected = confirmation_fingerprint(
        plan, steps, script_metadata, project_log_profile=project_log_profile,
    )
    if not hmac.compare_digest(expected, presented):
        raise PlanConfirmationChanged()


def _sqlite(db: Session) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name.startswith("sqlite")


def load_plan_graph_for_confirmation(
    db: Session, plan_id: int,
) -> tuple[Plan | None, list[PlanStep]]:
    """读取阶段按固定无环锁序 ``Plan (FOR SHARE) -> TestProject (FOR SHARE)`` 锁定并刷新身份映射。

    与 ``update_plan`` 的 ``Plan (FOR UPDATE)`` 及 ``update_project`` 的
    ``TestProject (FOR UPDATE)`` 配对：校验通过到 snapshot 落库仍在同一事务，
    写者不能插入更改。SQLite 没有行锁，调用方不得把该方言当成锁证据。
    """
    is_sqlite = _sqlite(db)
    plan_stmt = select(Plan).where(Plan.id == plan_id)
    if not is_sqlite:
        plan_stmt = plan_stmt.with_for_update(read=True)
    plan = db.execute(
        plan_stmt,
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()
    if plan is None:
        return None, []
    # ADR-0067 D4.3：固定无环锁序 Plan (FOR SHARE) -> TestProject (FOR SHARE)
    if plan.project_id is not None:
        project_stmt = select(TestProject).where(TestProject.id == plan.project_id)
        if not is_sqlite:
            project_stmt = project_stmt.with_for_update(read=True)
        db.execute(
            project_stmt,
            execution_options={"populate_existing": True},
        ).scalar_one_or_none()
    steps = list(
        db.execute(
            select(PlanStep)
            .where(PlanStep.plan_id == plan_id)
            .execution_options(populate_existing=True),
        ).scalars().all()
    )
    return plan, steps
