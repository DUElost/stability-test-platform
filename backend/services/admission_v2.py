"""V2 零同步 RPC 纯异步准入引擎（ADR-0074 D4）。

核心设计原则：
1. **彻底消除 PRECHECK 同步网络 RPC**：绝不调用 ``verify_scripts`` RPC 或同步 SFTP 推脚本
   （根治 ``#4397`` / ``#3422`` 单机失联拖垮整批准入）；
2. **仅从 NATS KV ``host_capabilities`` + 纯异步 PG 短事务核验主机与包就绪态**：
   失联/陈旧主机 0 阻塞即时判定为可重试 blocker；缺包/版本落后主机向 ``STP_COMMANDS``
   发布幂等异步拉包指令后将 ``PlanRun`` 写回 ``QUEUED``（保留 ``enqueued_at``，遵守
   ADR-0026 不变量 ④）；
3. **有界墙钟预算（默认 ≤15s）**：单次准入尝试超时即回队，绝不永久悬挂 ``PRECHECK``；
4. **死锁安全行锁序（ADR-0074 D4.3）**：Phase B 单短异步事务严格按
   ``PlanRun`` → ``PlanRunHost`` → ``Host`` → ``Device`` 稳定升序加锁，原子物化作业、
   递增代次租约与 ``execution_epoch=1`` 派发指令。
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import time
from typing import Any, Callable, Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from backend.api.schemas.telemetry_v2 import AdmissionEvaluateOut, HostReadinessItem
from backend.core.database import AsyncSessionLocal
from backend.core.job_timeout_config import PRECHECK_ACTIVE_STALE_SECONDS
from backend.core.nats_bus import (
    NatsBus,
    NatsBusError,
    get_nats_bus,
    is_nats_enabled,
    is_nats_ready,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.scheduler import get_scheduler_settings
from backend.core.settings.v2_infra import get_telemetry_admission_v2_settings
from backend.models.delivery_v2 import V2DeliveryPackage
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.network_session import (
    ACTIVE_NETWORK_SESSION_STATUSES,
    DeviceNetworkSession,
)
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.resource_pool import ResourceAllocation, ResourcePool
from backend.models.script import Script
from backend.services.audit_writer import record_audit_async
from backend.services.errors import NotFound, ServiceUnavailable
from backend.services.plan_dispatcher_core import build_lifecycle_from_snapshot
from backend.services.plan_run_context import abort_pending_job_ids, run_abort_pending
from backend.services.plan_run_finalization import notify_plan_run_terminal
from backend.services.resource_pool import pool_egress
from backend.services.state_machine import PlanRunStateMachine
from backend.services.telemetry_kv import encode_kv_segment, read_host_capabilities
from backend.services.vbus_flash_admission import is_vbus_flash_snapshot

logger = logging.getLogger(__name__)

DEFAULT_LEASE_TTL_SECONDS = 300
DEFAULT_ADMISSION_RETRY_BACKOFF_SECONDS = 30
_ACTIVE_JOB_STATUSES = (
    JobStatus.PENDING.value,
    JobStatus.RUNNING.value,
    JobStatus.UNKNOWN.value,
)


def is_admission_v2_enabled() -> bool:
    return bool(get_telemetry_admission_v2_settings().stp_v2_admission_enabled)


# ── 原生 V2 六阶段快照编译（#4683 v1.1 / #4682 v1.1 §2.3 唯一规范 v2_steps 契约） ─


class V2CompileError(Exception):
    """原生 V2 快照编译失败（确定性配置错误，准入收敛为 FAILED）。"""

    def __init__(self, code: str, detail: Optional[dict[str, Any]] = None) -> None:
        super().__init__(code)
        self.code = str(code)
        self.detail = dict(detail or {})


_V2_STAGE_CANONICAL_BY_ENUM: dict[int, str] = {
    1: "WORKFLOW_STAGE_FLASH",
    2: "WORKFLOW_STAGE_PRE_TEST",
    3: "WORKFLOW_STAGE_TEST_LAUNCH",
    4: "WORKFLOW_STAGE_LOOP_4A_MONITOR",
    5: "WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL",
    6: "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
    7: "WORKFLOW_STAGE_POST_5A_DISARM",
    8: "WORKFLOW_STAGE_POST_5B_COLLECT",
    9: "WORKFLOW_STAGE_POST_5C_CLEANUP",
}
_V2_STAGE_ENUM_BY_CANONICAL: dict[str, int] = {
    name: enum for enum, name in _V2_STAGE_CANONICAL_BY_ENUM.items()
}
_V2_VALID_OBLIGATION_FAMILIES = frozenset(
    {
        "mtbf",
        "power-cycle",
        "gpu",
        "monkey",
        "sleep",
        "aging-ddr",
        "usb_net",
        "flash_integrity",
    }
)
_V2_SPECIALTY_OBLIGATION_FAMILY = {
    "mtbf": "mtbf",
    "power-cycle": "power-cycle",
    "powercycle": "power-cycle",
    "power_cycle": "power-cycle",
    "gpu": "gpu",
    "monkey": "monkey",
    "sleep": "sleep",
    "aging-ddr": "aging-ddr",
    "aging_ddr": "aging-ddr",
    "ddr": "aging-ddr",
    "usb_net": "usb_net",
    "usb-net": "usb_net",
    "usbnet": "usb_net",
    "flash": "flash_integrity",
    "flash_integrity": "flash_integrity",
    "flash-integrity": "flash_integrity",
}
_V2_BUILTIN_STOP_PROCESS = "stop_process"
_V2_NETWORK_CONSUMER_ACTIONS = frozenset({"setup_network", "connect_wifi", "monkey_setup"})


def _is_native_v2_snapshot(plan_snapshot: Any) -> bool:
    if not isinstance(plan_snapshot, dict):
        return False
    version = plan_snapshot.get("workflow_version")
    return not isinstance(version, bool) and version == 2


def _snapshot_specialty_key(plan_snapshot: dict[str, Any]) -> str:
    plan_meta = plan_snapshot.get("plan")
    if isinstance(plan_meta, dict) and plan_meta.get("specialty_key"):
        return str(plan_meta.get("specialty_key") or "").strip()
    if plan_snapshot.get("specialty_key"):
        return str(plan_snapshot.get("specialty_key") or "").strip()
    return ""


def _normalize_v2_stage(raw: Any, *, step_id: str) -> tuple[str, int]:
    if not isinstance(raw, bool) and isinstance(raw, int):
        canonical = _V2_STAGE_CANONICAL_BY_ENUM.get(raw)
        if canonical is not None:
            return canonical, raw
        raise V2CompileError("invalid_v2_stage", {"step_id": step_id, "stage": raw})
    if isinstance(raw, str) and raw.strip():
        token = raw.strip().upper()
        if token in _V2_STAGE_ENUM_BY_CANONICAL:
            return token, _V2_STAGE_ENUM_BY_CANONICAL[token]
        candidate = token if token.startswith("WORKFLOW_STAGE_") else f"WORKFLOW_STAGE_{token}"
        if candidate in _V2_STAGE_ENUM_BY_CANONICAL:
            return candidate, _V2_STAGE_ENUM_BY_CANONICAL[candidate]
    raise V2CompileError("invalid_v2_stage", {"step_id": step_id, "stage": raw})


def _normalize_action_kind_token(raw: Any) -> str:
    if isinstance(raw, bool) or raw is None:
        return ""
    if isinstance(raw, int):
        if raw == int(agent_v2_pb2.ACTION_KIND_BUILTIN):
            return "builtin"
        if raw == int(agent_v2_pb2.ACTION_KIND_SCRIPT):
            return "script"
        return ""
    token = str(raw).strip().upper()
    if token in ("ACTION_KIND_BUILTIN", "BUILTIN", "1"):
        return "builtin"
    if token in ("ACTION_KIND_SCRIPT", "SCRIPT", "2"):
        return "script"
    return ""


def _split_action_spec(raw: Any) -> tuple[str, str, str]:
    """拆分 ``<kind>:<name>[@<version>]`` 为 ``(kind, bare_name, at_version)``。"""
    if not isinstance(raw, str):
        return "", "", ""
    text = raw.strip()
    if not text:
        return "", "", ""
    kind = ""
    prefix, sep, rest = text.partition(":")
    if sep and prefix.strip().lower() in ("builtin", "script"):
        kind = prefix.strip().lower()
        text = rest.strip()
    name = text
    version = ""
    if "@" in text:
        name, _, version = text.partition("@")
        name = name.strip()
        version = version.strip()
    return kind, name.strip(), version


def _parse_v2_step_action(step: dict[str, Any], *, step_id: str) -> tuple[str, str, str]:
    """归一化单个 v2_steps 动作，返回 ``(kind, bare_name, action_version)``。"""
    action_kind, action_name, action_at_version = _split_action_spec(step.get("action"))
    pair_kind = _normalize_action_kind_token(step.get("action_kind"))
    pair_name = ""
    pair_version = ""
    raw_name = step.get("action_name")
    if isinstance(raw_name, str) and raw_name.strip():
        parsed_kind, parsed_name, parsed_version = _split_action_spec(raw_name)
        pair_name = parsed_name
        if parsed_kind and not pair_kind:
            pair_kind = parsed_kind
        pair_version = parsed_version
    kind = pair_kind or action_kind
    name = pair_name or action_name
    if name and not kind:
        kind = "script"
    raw_version = step.get("action_version")
    version = (
        raw_version.strip()
        if isinstance(raw_version, str) and raw_version.strip()
        else (action_at_version or pair_version)
    )
    if kind == "builtin":
        version = ""
    if kind not in ("builtin", "script") or not name:
        raise V2CompileError(
            "invalid_v2_step_action",
            {"step_id": step_id, "action": step.get("action")},
        )
    if kind == "script" and not version:
        raise V2CompileError(
            "invalid_v2_step_action",
            {"step_id": step_id, "reason": "script_version_required", "action_name": name},
        )
    return kind, name, version


def _normalize_v2_step_params(step: dict[str, Any], *, step_id: str) -> dict[str, Any]:
    raw = step.get("params")
    if raw is None and isinstance(step.get("params_json"), str):
        try:
            raw = json.loads(str(step.get("params_json")))
        except (TypeError, ValueError) as exc:
            raise V2CompileError(
                "invalid_v2_step_params", {"step_id": step_id}
            ) from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise V2CompileError("invalid_v2_step_params", {"step_id": step_id})
    return deepcopy(raw)


def _normalize_v2_step_enabled(raw: Any, *, step_id: str) -> bool:
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    raise V2CompileError("invalid_v2_step", {"step_id": step_id, "reason": "enabled_not_bool"})


_CUSTOM_4C_STAGE_CANONICAL = "WORKFLOW_STAGE_LOOP_4C_CUSTOM"


def _normalize_custom_4c_int(
    raw: Any, *, minimum: int, maximum: int, default: int,
) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    value = int(raw)
    if value < minimum or value > maximum:
        return default
    return value


def _normalize_v2_step_sort_order(raw: Any, *, step_id: str, default: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise V2CompileError("invalid_v2_step", {"step_id": step_id, "reason": "sort_order_not_int"})
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise V2CompileError(
            "invalid_v2_step", {"step_id": step_id, "reason": "sort_order_not_int"}
        ) from exc


def compile_v2_steps(plan_snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """把原生 V2 快照的 ``v2_steps`` 归一化为唯一规范元素契约（含阶段校验）。

    输出元素字段：``step_id`` / ``stage``（规范 Proto 枚举名）/ ``sort_order`` /
    ``enabled`` / ``action_kind``（``ACTION_KIND_BUILTIN`` 或 ``ACTION_KIND_SCRIPT``）/
    ``action_name``（裸名）/ ``action_version``（builtin 恒为 ``""``）/ ``action``
    （恒为裸 ``<kind>:<name>``，严禁拼 ``@<version>``）/ ``params``（dict）。
    可选时序字段（``timeout_seconds`` 等）仅在输入提供时原样保留。
    """
    raw_steps = plan_snapshot.get("v2_steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise V2CompileError("v2_steps_empty")
    specialty_key = _snapshot_specialty_key(plan_snapshot)
    indexed: list[tuple[int, int, dict[str, Any]]] = []
    for idx, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            raise V2CompileError("invalid_v2_step", {"index": idx})
        raw_sid = raw_step.get("step_id")
        step_id = str(raw_sid).strip() if raw_sid is not None else ""
        if not step_id:
            step_id = f"v2-step-{idx + 1}"
        stage_name, _stage_enum = _normalize_v2_stage(raw_step.get("stage"), step_id=step_id)
        sort_order = _normalize_v2_step_sort_order(
            raw_step.get("sort_order"), step_id=step_id, default=idx
        )
        enabled = _normalize_v2_step_enabled(raw_step.get("enabled"), step_id=step_id)
        kind, action_name, action_version = _parse_v2_step_action(raw_step, step_id=step_id)
        params = _normalize_v2_step_params(raw_step, step_id=step_id)
        if kind == "builtin" and action_name.lower() == _V2_BUILTIN_STOP_PROCESS:
            raw_family = params.get("obligation_family")
            explicit = raw_family.strip() if isinstance(raw_family, str) else ""
            if explicit:
                if explicit not in _V2_VALID_OBLIGATION_FAMILIES:
                    raise V2CompileError(
                        "invalid_obligation_family",
                        {"step_id": step_id, "obligation_family": explicit},
                    )
            else:
                inferred = _V2_SPECIALTY_OBLIGATION_FAMILY.get(specialty_key.strip().lower(), "")
                if not inferred:
                    raise V2CompileError(
                        "stop_process_missing_obligation_family", {"step_id": step_id}
                    )
                params["obligation_family"] = inferred
        canonical: dict[str, Any] = {
            "step_id": step_id,
            "stage": stage_name,
            "sort_order": int(sort_order),
            "enabled": bool(enabled),
            "action_kind": (
                "ACTION_KIND_BUILTIN" if kind == "builtin" else "ACTION_KIND_SCRIPT"
            ),
            "action_name": action_name,
            "action_version": action_version,
            "action": f"{kind}:{action_name}",
            "params": params,
        }
        for optional_key in (
            "timeout_seconds",
            "interval_seconds",
            "non_fatal",
            "requires_agent_capabilities",
        ):
            if optional_key in raw_step:
                canonical[optional_key] = deepcopy(raw_step[optional_key])
        if stage_name == _CUSTOM_4C_STAGE_CANONICAL:
            canonical["non_fatal"] = True
            canonical["interval_seconds"] = _normalize_custom_4c_int(
                canonical.get("interval_seconds"),
                minimum=10,
                maximum=86400,
                default=60,
            )
            canonical["timeout_seconds"] = _normalize_custom_4c_int(
                canonical.get("timeout_seconds"),
                minimum=5,
                maximum=1800,
                default=120,
            )
        indexed.append((int(sort_order), idx, canonical))
    indexed.sort(key=lambda item: (item[0], item[1]))
    return [step for _sort, _idx, step in indexed]


def _strip_password_keys(value: Any) -> Any:
    """递归移除 dict 中的 ``password`` 键（WiFi 凭据零落盘 H1）。"""
    if isinstance(value, dict):
        stripped: dict[str, Any] = {}
        for key, val in value.items():
            key_text = str(key)
            if key_text.strip().lower() == "password":
                continue
            if key_text == "params_json" and isinstance(val, str) and val.strip():
                try:
                    parsed = json.loads(val)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    stripped[key] = json.dumps(
                        _strip_password_keys(parsed),
                        sort_keys=True,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    continue
            stripped[key] = _strip_password_keys(val)
        return stripped
    if isinstance(value, list):
        return [_strip_password_keys(item) for item in value]
    return deepcopy(value)


def _sanitize_v2_snapshot_passwords(snapshot: dict[str, Any]) -> dict[str, Any]:
    return _strip_password_keys(snapshot)


def _inject_v2_network_params(
    steps: list[dict[str, Any]],
    alloc_params: dict[str, Any],
) -> list[dict[str, Any]]:
    """向 V2 网络消费步骤写入非敏感标识（ssid/network_pool_id），密码留待发前水合。"""
    ssid = str(alloc_params.get("ssid") or "")
    pool_id = alloc_params.get("network_pool_id")
    pool_name = str(alloc_params.get("pool_name") or "")
    egress = str(alloc_params.get("egress") or "direct")
    injected: list[dict[str, Any]] = []
    for step in steps:
        new_step = deepcopy(step)
        if new_step.get("action_kind") == "ACTION_KIND_SCRIPT":
            name = str(new_step.get("action_name") or "")
            params = (
                dict(new_step.get("params"))
                if isinstance(new_step.get("params"), dict)
                else {}
            )
            if name == "setup_network":
                params["resource_type"] = "wifi"
                params["egress"] = egress
                if pool_id is not None:
                    params["network_pool_id"] = pool_id
                if pool_name:
                    params["pool_name"] = pool_name
                if ssid and not params.get("ssid"):
                    params["ssid"] = ssid
            elif name == "connect_wifi":
                if ssid and not params.get("ssid"):
                    params["ssid"] = ssid
            elif name == "monkey_setup":
                wifi = dict(params.get("wifi") or {}) if isinstance(params.get("wifi"), dict) else {}
                if ssid and not wifi.get("ssid"):
                    wifi["ssid"] = ssid
                params["wifi"] = wifi
            new_step["params"] = params
        injected.append(new_step)
    return injected


def _inject_legacy_network_params(
    pipeline_def: dict[str, Any],
    alloc_params: dict[str, Any],
) -> dict[str, Any]:
    """V1 兼容路径：网络池请求时仅注入非敏感标识，密码留待发前水合。"""
    out = deepcopy(pipeline_def)
    ssid = str(alloc_params.get("ssid") or "")
    pool_id = alloc_params.get("network_pool_id")
    pool_name = str(alloc_params.get("pool_name") or "")
    egress = str(alloc_params.get("egress") or "direct")

    def _iter_steps():
        for phase in ("init", "teardown"):
            for step in out.get(phase) or []:
                if isinstance(step, dict):
                    yield step
        patrol = out.get("patrol")
        if isinstance(patrol, dict):
            for step in patrol.get("steps") or []:
                if isinstance(step, dict):
                    yield step

    for step in _iter_steps():
        action = str(step.get("action") or "")
        leaf = action.split(":", 1)[1].strip() if ":" in action else action.strip()
        params = dict(step.get("params") or {}) if isinstance(step.get("params"), dict) else {}
        if leaf == "setup_network":
            params["resource_type"] = "wifi"
            params["egress"] = egress
            if pool_id is not None:
                params["network_pool_id"] = pool_id
            if pool_name:
                params["pool_name"] = pool_name
            if ssid and not params.get("ssid"):
                params["ssid"] = ssid
        elif leaf == "connect_wifi":
            if ssid and not params.get("ssid"):
                params["ssid"] = ssid
        elif leaf == "monkey_setup":
            wifi = dict(params.get("wifi") or {}) if isinstance(params.get("wifi"), dict) else {}
            if ssid and not wifi.get("ssid"):
                wifi["ssid"] = ssid
            params["wifi"] = wifi
        else:
            continue
        step["params"] = params
    return out


def _resolve_requested_network_pool_id(
    run_context: Any,
    plan_snapshot: Any,
) -> tuple[Optional[int], Optional[str]]:
    """从 run_context / 快照收集网络池请求并校验一致性。

    返回 ``(pool_id, error_code)``；多个来源出现冲突值返回 ``network_pool_conflict``。
    """
    raw_values: list[Any] = []

    def _collect(container: Any) -> None:
        if not isinstance(container, dict):
            return
        for key in ("network_pool_id", "wifi_pool_id"):
            if container.get(key) is not None:
                raw_values.append(container.get(key))

    _collect(run_context)
    if isinstance(plan_snapshot, dict):
        _collect(plan_snapshot)
        _collect(plan_snapshot.get("plan"))
        for key in ("v2_steps", "steps"):
            raw_steps = plan_snapshot.get(key)
            if not isinstance(raw_steps, list):
                continue
            for step in raw_steps:
                if isinstance(step, dict) and step.get("enabled") is not False:
                    _collect(step.get("params"))
    if not raw_values:
        return None, None
    ids: set[int] = set()
    for raw in raw_values:
        if isinstance(raw, bool):
            return None, "invalid_network_pool_id"
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None, "invalid_network_pool_id"
        if value <= 0:
            return None, "invalid_network_pool_id"
        ids.add(value)
    if len(ids) > 1:
        return None, "network_pool_conflict"
    return next(iter(ids)), None


async def classify_plan_run_engine(
    session: AsyncSession,
    *,
    plan_run_id: Optional[int] = None,
    root_plan_run_id: Optional[int] = None,
) -> str:
    """统一只读引擎判据：返回 ``v1`` / ``v2`` / ``mixed``。

    - 根树模式（传 ``root_plan_run_id``）：聚合根任务树内全部 PlanRun，兼容仅含
      ``v2_delivery_package`` 的存量单测；
    - 单 Run 模式（仅传 ``plan_run_id``）：只查该 PlanRun 自身的
      ``run_context["execution_engine"]`` 与 ``v2_job_stream_state`` / ``v2_log_occurrence``，
      严禁查根树级 ``v2_delivery_package`` 污染纯 V1 子 Run；
    - 认 ``run_context["execution_engine"] == "v2"`` 或存在对应模式内的 V2 事实行，
      兼容无永久标记的存量单测与预演数据。
    """
    if (plan_run_id is None) == (root_plan_run_id is None):
        raise ValueError("exactly one of plan_run_id or root_plan_run_id is required")

    tree_mode = root_plan_run_id is not None
    if tree_mode:
        root_id = int(root_plan_run_id)
        runs = (
            await session.execute(
                select(PlanRun).where(
                    or_(PlanRun.id == root_id, PlanRun.root_plan_run_id == root_id)
                )
            )
        ).scalars().all()
        if not runs:
            anchor = await session.get(PlanRun, root_id)
            if anchor is None:
                return "v1"
            runs = [anchor]
            root_id = int(anchor.root_plan_run_id or anchor.id)
    else:
        anchor = await session.get(PlanRun, int(plan_run_id))
        if anchor is None:
            return "v1"
        runs = [anchor]
        root_id = int(anchor.root_plan_run_id or anchor.id)

    run_ids = [int(run.id) for run in runs]
    job_rows = (
        await session.execute(
            select(JobInstance.id, JobInstance.plan_run_id).where(
                JobInstance.plan_run_id.in_(run_ids)
            )
        )
    ).mappings().all()
    job_ids = [int(row["id"]) for row in job_rows]
    job_to_run = {int(row["id"]): int(row["plan_run_id"]) for row in job_rows}

    v2_run_ids: set[int] = set()
    state_conditions = [V2JobStreamState.plan_run_id.in_(run_ids)]
    if job_ids:
        state_conditions.append(V2JobStreamState.job_id.in_(job_ids))
    state_rows = (
        await session.execute(
            select(V2JobStreamState.plan_run_id, V2JobStreamState.job_id).where(
                or_(*state_conditions)
            )
        )
    ).mappings().all()
    for row in state_rows:
        rid = int(row["plan_run_id"] or 0)
        if rid in run_ids:
            v2_run_ids.add(rid)
        jid = int(row["job_id"] or 0)
        if jid in job_to_run:
            v2_run_ids.add(job_to_run[jid])

    occ_runs = (
        await session.execute(
            select(V2LogOccurrence.plan_run_id)
            .where(V2LogOccurrence.plan_run_id.in_(run_ids))
            .distinct()
        )
    ).scalars().all()
    v2_run_ids.update(int(x) for x in occ_runs if int(x) in run_ids)

    # 根树级冻结包仅在根树模式生效；单 Run 模式严禁被根树产物污染。
    tree_v2_artifact = False
    if tree_mode:
        pkg_exists = (
            await session.execute(
                select(V2DeliveryPackage.id)
                .where(V2DeliveryPackage.root_plan_run_id == root_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        tree_v2_artifact = pkg_exists is not None

    # 兼容存量无 execution_engine 键但已有 V2 事实行的数据：
    # 明确标记 v1 与 V2 证据并存才判 mixed；无任何标记的静默 Run 不稀释整棵 V2 树。
    has_v2 = tree_v2_artifact
    has_explicit_v1 = False
    mixed = False
    for run in runs:
        rid = int(run.id)
        ctx = run.run_context if isinstance(run.run_context, dict) else {}
        marker = str(ctx.get("execution_engine") or "").strip().lower()
        run_has_v2_artifact = rid in v2_run_ids
        if marker == "v1" and (run_has_v2_artifact or tree_v2_artifact):
            mixed = True
            continue
        if marker == "v2" or run_has_v2_artifact:
            has_v2 = True
        elif marker == "v1":
            has_explicit_v1 = True
        # marker 为空且无 V2 行的存量 Run 不计入显式 V1，避免 legacy 稀疏树误判 mixed
    if mixed or (has_v2 and has_explicit_v1):
        return "mixed"
    if has_v2:
        return "v2"
    return "v1"


def _require_nats_bus(bus: Optional[NatsBus]) -> NatsBus:
    if bus is not None:
        return bus
    if not is_nats_enabled() or not is_nats_ready():
        raise ServiceUnavailable(
            {
                "code": "V2_NATS_UNAVAILABLE",
                "message": "V2 NATS JetStream bus is disabled or not connected",
            }
        )
    try:
        return get_nats_bus()
    except NatsBusError as exc:
        raise ServiceUnavailable(
            {"code": "V2_NATS_UNAVAILABLE", "message": str(exc)}
        ) from exc


def _extract_required_capabilities(snapshot: dict[str, Any]) -> set[str]:
    caps: set[str] = set()
    top = snapshot.get("required_capabilities")
    if isinstance(top, list):
        caps.update(str(c).strip() for c in top if str(c).strip())
    for key in ("steps", "v2_steps"):
        for step in snapshot.get(key) or []:
            if not isinstance(step, dict):
                continue
            req = step.get("requires_agent_capabilities")
            if isinstance(req, list):
                caps.update(str(c).strip() for c in req if str(c).strip())
    return caps


async def _load_expected_scripts_async(
    session: AsyncSession,
    plan_run: PlanRun,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """纯异步解析 ``plan_snapshot ∩ active Script`` 期望清单，返回 ``(expected, unresolved)``。"""
    snapshot = plan_run.plan_snapshot or {}
    keys: set[tuple[str, str]] = set()
    if _is_native_v2_snapshot(snapshot):
        try:
            v2_steps = compile_v2_steps(snapshot)
        except V2CompileError:
            v2_steps = []
        for step in v2_steps:
            if step.get("enabled") is False:
                continue
            if (
                step.get("action_kind") == "ACTION_KIND_SCRIPT"
                and step.get("action_name")
                and step.get("action_version")
            ):
                keys.add((str(step["action_name"]), str(step["action_version"])))
    else:
        for step in snapshot.get("steps") or []:
            if isinstance(step, dict) and step.get("script_name") and step.get("script_version"):
                keys.add((str(step["script_name"]), str(step["script_version"])))
        auto_td = snapshot.get("auto_teardown_network")
        if (
            isinstance(auto_td, dict)
            and auto_td.get("script_name")
            and auto_td.get("script_version")
        ):
            keys.add((str(auto_td["script_name"]), str(auto_td["script_version"])))
    if not keys:
        return [], []

    rows = (
        await session.execute(
            select(
                Script.name,
                Script.version,
                Script.content_sha256,
                Script.package_sha256,
            ).where(Script.is_active.is_(True))
        )
    ).all()

    found_keys: set[tuple[str, str]] = set()
    expected: list[dict[str, str]] = []
    for row in rows:
        pair = (str(row.name), str(row.version))
        if pair not in keys:
            continue
        found_keys.add(pair)
        expected.append(
            {
                "name": pair[0],
                "version": pair[1],
                "sha256": str(row.package_sha256 or row.content_sha256 or ""),
                "kind": "script",
            }
        )
    expected.sort(key=lambda item: (item["name"], item["version"]))
    unresolved = [
        {"name": name, "version": version, "reason": "script_inactive_or_missing"}
        for name, version in sorted(keys - found_keys)
    ]
    return expected, unresolved


async def _publish_package_sync_command(
    bus: NatsBus,
    *,
    plan_run_id: int,
    host_id: str,
    missing_packages: list[dict[str, str]],
) -> bool:
    """向 NATS ``STP_COMMANDS`` 发布异步拉包指令（去重幂等，零同步等待）。"""
    payload_dict = {
        "command": "sync_packages",
        "plan_run_id": plan_run_id,
        "host_id": host_id,
        "packages": missing_packages,
        "emitted_at_unix_ms": int(datetime.now(timezone.utc).timestamp() * 1000),
    }
    raw = json.dumps(payload_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(
        json.dumps(missing_packages, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    subject = f"stp.commands.host.{encode_kv_segment(host_id)}.sync_packages"
    await bus.publish_jetstream(
        subject,
        raw,
        msg_id=f"sync-pkg:{plan_run_id}:{host_id}:{digest}",
    )
    return True


async def evaluate_hosts_from_kv(
    *,
    plan_run_id: int,
    host_ids: list[str],
    retired_host_ids: set[str],
    expected_scripts: list[dict[str, str]],
    required_capabilities: set[str],
    bus: NatsBus,
    publish_sync_commands: bool = True,
    now: Optional[datetime] = None,
) -> AdmissionEvaluateOut:
    """零同步 RPC 评估一组主机就绪态：并发读 NATS KV ``host_capabilities``。"""
    t0 = time.perf_counter()
    ts = now or datetime.now(timezone.utc)
    ordered_hosts = sorted(set(host_ids))

    # 1) 退役主机属于确定性致命错误（ADR-0038 D5/D5bis）：不发同步指令、不重试排队
    if retired_host_ids:
        retired_sorted = sorted(retired_host_ids)
        host_results = [
            HostReadinessItem(
                host_id=hid,
                ready=False,
                status="host_retired",
                reason="host_retired",
            )
            for hid in retired_sorted
        ]
        blockers = [{"host_id": hid, "reason": "host_retired"} for hid in retired_sorted]
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="fatal",
            fatal_reason="HOST_RETIRED",
            host_results=host_results,
            blockers=blockers,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 3),
        )

    # 2) 并发读取全部目标主机 KV 能力快照（失联主机 0 阻塞直接返回 None）
    snapshots = await asyncio.gather(
        *(read_host_capabilities(hid, bus=bus, now=ts) for hid in ordered_hosts)
    )

    host_results: list[HostReadinessItem] = []
    blockers: list[dict[str, Any]] = []
    sync_tasks: list[tuple[int, str, list[dict[str, str]]]] = []

    for idx, (hid, snap) in enumerate(zip(ordered_hosts, snapshots, strict=True)):
        if snap is None or snap.stale:
            age = snap.age_seconds if snap is not None else None
            item = HostReadinessItem(
                host_id=hid,
                ready=False,
                status="stale_or_missing",
                reason="host_capabilities_stale_or_missing",
                capability_age_seconds=age,
            )
            host_results.append(item)
            blockers.append(
                {
                    "host_id": hid,
                    "reason": "host_capabilities_stale_or_missing",
                    "capability_age_seconds": age,
                }
            )
            continue

        # 核验能力集（ADR-0064 D2）
        missing_caps = sorted(required_capabilities - set(snap.capabilities))
        if missing_caps:
            item = HostReadinessItem(
                host_id=hid,
                ready=False,
                status="capabilities_missing",
                reason="agent_capabilities_missing",
                missing_capabilities=missing_caps,
                capability_age_seconds=snap.age_seconds,
            )
            host_results.append(item)
            blockers.append(
                {
                    "host_id": hid,
                    "reason": "agent_capabilities_missing",
                    "missing_capabilities": missing_caps,
                }
            )
            continue

        # 核验脚本/工具包摘要
        installed_index = {
            (p.name, p.version): p.sha256 for p in snap.installed_packages
        }
        missing_pkgs: list[dict[str, str]] = []
        for exp in expected_scripts:
            actual_sha = installed_index.get((exp["name"], exp["version"]))
            expected_sha = exp["sha256"]
            if actual_sha is None or (expected_sha and actual_sha != expected_sha):
                missing_pkgs.append(
                    {
                        "name": exp["name"],
                        "version": exp["version"],
                        "expected_sha256": expected_sha,
                        "actual_sha256": actual_sha or "",
                    }
                )

        if missing_pkgs:
            item = HostReadinessItem(
                host_id=hid,
                ready=False,
                status="packages_outdated",
                reason="packages_sync_pending",
                missing_packages=missing_pkgs,
                capability_age_seconds=snap.age_seconds,
            )
            host_results.append(item)
            blockers.append(
                {
                    "host_id": hid,
                    "reason": "packages_sync_pending",
                    "missing_packages": missing_pkgs,
                }
            )
            if publish_sync_commands:
                sync_tasks.append((idx, hid, missing_pkgs))
            continue

        host_results.append(
            HostReadinessItem(
                host_id=hid,
                ready=True,
                status="ready",
                capability_age_seconds=snap.age_seconds,
            )
        )

    if sync_tasks:
        published = await asyncio.gather(
            *(
                _publish_package_sync_command(
                    bus,
                    plan_run_id=plan_run_id,
                    host_id=hid,
                    missing_packages=pkgs,
                )
                for _, hid, pkgs in sync_tasks
            ),
            return_exceptions=True,
        )
        blocker_by_host = {
            b.get("host_id"): b for b in blockers if b.get("reason") == "packages_sync_pending"
        }
        for (idx, hid, _), pub_res in zip(sync_tasks, published, strict=True):
            if isinstance(pub_res, BaseException):
                logger.warning(
                    "v2_admission_sync_packages_publish_failed plan_run=%d host=%s err=%s",
                    plan_run_id,
                    hid,
                    pub_res,
                )
                host_results[idx].sync_command_published = False
                if hid in blocker_by_host:
                    blocker_by_host[hid]["sync_publish_error"] = str(pub_res)
            else:
                host_results[idx].sync_command_published = bool(pub_res)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
    if blockers:
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="retryable",
            queue_reason="HOST_NOT_READY",
            host_results=host_results,
            blockers=blockers,
            elapsed_ms=elapsed_ms,
        )

    return AdmissionEvaluateOut(
        plan_run_id=plan_run_id,
        ready_to_admit=True,
        outcome="ready",
        host_results=host_results,
        blockers=[],
        elapsed_ms=elapsed_ms,
    )


async def evaluate_plan_run_readiness_v2(
    plan_run_id: int,
    *,
    bus: Optional[NatsBus] = None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    publish_sync_commands: bool = False,
) -> AdmissionEvaluateOut:
    """只读/演练入口：从 PG 异步读 PlanRun 快照并基于 NATS KV 评估全部主机就绪态。"""
    active_bus = _require_nats_bus(bus)
    async with session_factory() as session:
        pr = await session.get(PlanRun, plan_run_id)
        if pr is None:
            raise NotFound(
                {"code": "PLAN_RUN_NOT_FOUND", "message": f"PlanRun {plan_run_id} not found"}
            )
        host_ids = [
            str(r[0])
            for r in (
                await session.execute(
                    select(PlanRunHost.host_id)
                    .where(PlanRunHost.plan_run_id == plan_run_id)
                    .order_by(PlanRunHost.host_id)
                )
            ).all()
        ]
        retired_ids = {
            str(r[0])
            for r in (
                await session.execute(
                    select(Host.id)
                    .where(Host.id.in_(host_ids), Host.retired_at.is_not(None))
                )
            ).all()
        } if host_ids else set()
        snapshot = pr.plan_snapshot or {}
        native_v2 = _is_native_v2_snapshot(snapshot)
        compiled_v2_steps: list[dict[str, Any]] = []
        v2_compile_error: Optional[V2CompileError] = None
        if native_v2:
            try:
                compiled_v2_steps = compile_v2_steps(snapshot)
            except V2CompileError as exc:
                v2_compile_error = exc
        expected_scripts, unresolved_scripts = await _load_expected_scripts_async(session, pr)
        required_caps = _extract_required_capabilities(snapshot)

    if not retired_ids and v2_compile_error is not None:
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="fatal",
            fatal_reason=v2_compile_error.code,
            blockers=[{"reason": v2_compile_error.code, **v2_compile_error.detail}],
            elapsed_ms=0.0,
        )
    if not retired_ids and native_v2 and not any(
        step.get("enabled") is not False for step in compiled_v2_steps
    ):
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="fatal",
            fatal_reason="no_executable_steps",
            blockers=[{"reason": "no_executable_steps"}],
            elapsed_ms=0.0,
        )
    if not retired_ids and unresolved_scripts:
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="fatal",
            fatal_reason="script_version_inactive_or_missing",
            blockers=unresolved_scripts,
            elapsed_ms=0.0,
        )
    if not expected_scripts and not retired_ids and not native_v2:
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="fatal",
            fatal_reason="no_expected_scripts",
            blockers=[{"reason": "no_expected_scripts"}],
            elapsed_ms=0.0,
        )

    return await evaluate_hosts_from_kv(
        plan_run_id=plan_run_id,
        host_ids=host_ids,
        retired_host_ids=retired_ids,
        expected_scripts=expected_scripts,
        required_capabilities=required_caps,
        bus=active_bus,
        publish_sync_commands=publish_sync_commands,
    )


async def _requeue_plan_run_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
    queue_reason: str,
    blockers: list[dict[str, Any]],
    backoff_seconds: int = DEFAULT_ADMISSION_RETRY_BACKOFF_SECONDS,
) -> bool:
    """ADR-0026 不变量 ④：竞争/未就绪写回 QUEUED，保留 enqueued_at，带 ownership CAS。"""
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if (
            pr is None
            or pr.status != PlanRunStatus.PRECHECK.value
            or pr.admission_attempt_id != attempt_id
        ):
            await session.rollback()
            return False

        PlanRunStateMachine.transition(pr, PlanRunStatus.QUEUED, reason=f"v2_requeue:{queue_reason}")
        pr.queue_reason = queue_reason
        pr.next_admission_at = now + timedelta(seconds=backoff_seconds)
        pr.admission_attempt_id = None
        pr.precheck_started_at = None
        run_ctx = dict(pr.run_context or {})
        run_ctx["queue_blockers"] = blockers
        pr.run_context = run_ctx
        flag_modified(pr, "run_context")
        await session.commit()
        return True


async def _fail_plan_run_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
    reason: str,
    detail: dict[str, Any],
) -> bool:
    """确定性致命失败：PRECHECK → FAILED（带 ownership CAS）。"""
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if (
            pr is None
            or pr.status != PlanRunStatus.PRECHECK.value
            or pr.admission_attempt_id != attempt_id
        ):
            await session.rollback()
            return False

        PlanRunStateMachine.transition(pr, PlanRunStatus.FAILED, reason=f"v2_fatal:{reason}")
        pr.ended_at = now
        pr.admission_attempt_id = None
        pr.precheck_started_at = None
        pr.result_summary = {"dispatch_failed": True, "reason": reason, **detail}
        run_ctx = dict(pr.run_context or {})
        dispatch_state = dict(run_ctx.get("dispatch_state") or {})
        dispatch_state["status"] = "failed"
        dispatch_state["last_error"] = reason
        dispatch_state["completed_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        run_ctx["dispatch_state"] = dispatch_state
        pr.run_context = run_ctx
        flag_modified(pr, "result_summary")
        flag_modified(pr, "run_context")
        await session.commit()
        return True


_V2_STAGE_ENUM_BY_NAME: dict[str, int] = {
    "flash": agent_v2_pb2.WORKFLOW_STAGE_FLASH,
    "pre_test": agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST,
    "test_launch": agent_v2_pb2.WORKFLOW_STAGE_TEST_LAUNCH,
    "loop_4a_monitor": agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
    "loop_4b_log_funnel": agent_v2_pb2.WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL,
    "loop_4c_custom": agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM,
    "post_5a_disarm": agent_v2_pb2.WORKFLOW_STAGE_POST_5A_DISARM,
    "post_5b_collect": agent_v2_pb2.WORKFLOW_STAGE_POST_5B_COLLECT,
    "post_5c_cleanup": agent_v2_pb2.WORKFLOW_STAGE_POST_5C_CLEANUP,
}


def _parse_action_spec(action: str) -> tuple[int, str]:
    raw = str(action or "").strip()
    if raw.startswith("builtin:"):
        return agent_v2_pb2.ACTION_KIND_BUILTIN, raw[8:].strip()
    if raw.startswith("script:"):
        return agent_v2_pb2.ACTION_KIND_SCRIPT, raw[7:].strip()
    return agent_v2_pb2.ACTION_KIND_SCRIPT, raw


def _resolve_workflow_stage(
    lifecycle_stage: str,
    action_name: str,
    snapshot_step: Optional[dict[str, Any]] = None,
) -> int:
    if snapshot_step:
        explicit = str(
            snapshot_step.get("v2_stage") or snapshot_step.get("workflow_stage") or ""
        ).strip().lower()
        if explicit in _V2_STAGE_ENUM_BY_NAME:
            return _V2_STAGE_ENUM_BY_NAME[explicit]
    if lifecycle_stage == "init":
        if action_name.startswith("flash_"):
            return agent_v2_pb2.WORKFLOW_STAGE_FLASH
        return agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST
    if lifecycle_stage == "patrol":
        return agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR
    if lifecycle_stage == "teardown":
        return agent_v2_pb2.WORKFLOW_STAGE_POST_5A_DISARM
    return agent_v2_pb2.WORKFLOW_STAGE_UNSPECIFIED


def _build_wire_step_specs(
    pipeline_def: dict[str, Any],
    plan_snapshot: dict[str, Any],
    script_sha_index: dict[tuple[str, str], str],
) -> list[dict[str, Any]]:
    """从已合并参数的 ``pipeline_def`` 与 ``plan_snapshot`` 构造可序列化线载荷步骤清单（R5）。"""
    snapshot_steps_by_key: dict[str, dict[str, Any]] = {}
    for raw_step in plan_snapshot.get("steps") or []:
        if isinstance(raw_step, dict) and raw_step.get("step_key"):
            snapshot_steps_by_key[str(raw_step["step_key"])] = raw_step

    wire_steps: list[dict[str, Any]] = []

    def _append_step(step_def: dict[str, Any], lifecycle_stage: str, default_interval: int) -> None:
        action_kind, action_name = _parse_action_spec(str(step_def.get("action") or ""))
        action_version = str(step_def.get("version") or "")
        step_id = str(step_def.get("step_id") or f"{lifecycle_stage}-{len(wire_steps) + 1}")
        snap_step = snapshot_steps_by_key.get(step_id)
        stage_enum = _resolve_workflow_stage(lifecycle_stage, action_name, snap_step)
        params_obj = step_def.get("params") if isinstance(step_def.get("params"), dict) else {}
        params_json = json.dumps(params_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        timeout_val = max(0, int(step_def.get("timeout_seconds") or 0))
        interval_val = max(0, int(step_def.get("interval_seconds") or default_interval or 0))
        non_fatal = bool(
            step_def.get("non_fatal")
            if "non_fatal" in step_def
            else (snap_step.get("non_fatal") if snap_step else False)
        )
        is_custom_4c = int(stage_enum) == int(agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM)
        if not is_custom_4c:
            stage_token = str(
                step_def.get("stage")
                or (snap_step or {}).get("stage")
                or (snap_step or {}).get("v2_stage")
                or (snap_step or {}).get("workflow_stage")
                or ""
            ).strip().upper()
            is_custom_4c = stage_token in (
                "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
                "LOOP_4C_CUSTOM",
            )
        if is_custom_4c:
            non_fatal = True
            timeout_val = _normalize_custom_4c_int(
                timeout_val, minimum=5, maximum=1800, default=120,
            )
            interval_val = _normalize_custom_4c_int(
                interval_val, minimum=10, maximum=86400, default=60,
            )
        req_pkgs: list[dict[str, str]] = []
        if action_kind == agent_v2_pb2.ACTION_KIND_SCRIPT and action_name and action_version:
            req_pkgs.append(
                {
                    "name": action_name,
                    "version": action_version,
                    "kind": "script",
                    "sha256": script_sha_index.get((action_name, action_version), ""),
                }
            )
        wire_steps.append(
            {
                "step_id": step_id,
                "stage": int(stage_enum),
                "action_kind": int(action_kind),
                "action_name": action_name,
                "action_version": action_version,
                "params_json": params_json,
                "timeout_seconds": timeout_val,
                "interval_seconds": interval_val,
                "non_fatal": non_fatal,
                "required_packages": req_pkgs,
            }
        )

    for step_def in pipeline_def.get("init") or []:
        if isinstance(step_def, dict):
            _append_step(step_def, "init", 0)

    patrol_cfg = pipeline_def.get("patrol")
    if isinstance(patrol_cfg, dict):
        patrol_interval = max(0, int(patrol_cfg.get("interval_seconds") or 0))
        for step_def in patrol_cfg.get("steps") or []:
            if isinstance(step_def, dict):
                _append_step(step_def, "patrol", patrol_interval)

    for step_def in pipeline_def.get("teardown") or []:
        if isinstance(step_def, dict):
            _append_step(step_def, "teardown", 0)

    return wire_steps


def _build_v2_wire_step_specs(
    canonical_steps: list[dict[str, Any]],
    script_sha_index: dict[tuple[str, str], str],
) -> list[dict[str, Any]]:
    """从规范 ``v2_steps`` 构造可序列化线载荷步骤清单（按 sort_order 升序，仅启用项）。"""
    wire_steps: list[dict[str, Any]] = []
    for step in canonical_steps:
        if step.get("enabled") is False:
            continue
        stage_name = str(step.get("stage") or "")
        stage_enum = _V2_STAGE_ENUM_BY_CANONICAL.get(stage_name)
        if stage_enum is None:
            raise V2CompileError(
                "invalid_v2_stage", {"step_id": step.get("step_id"), "stage": stage_name}
            )
        action_kind_name = str(step.get("action_kind") or "")
        if action_kind_name == "ACTION_KIND_BUILTIN":
            action_kind_int = int(agent_v2_pb2.ACTION_KIND_BUILTIN)
        elif action_kind_name == "ACTION_KIND_SCRIPT":
            action_kind_int = int(agent_v2_pb2.ACTION_KIND_SCRIPT)
        else:
            raise V2CompileError(
                "invalid_v2_step_action",
                {"step_id": step.get("step_id"), "action_kind": action_kind_name},
            )
        action_name = str(step.get("action_name") or "")
        action_version = str(step.get("action_version") or "")
        params_obj = (
            step.get("params") if isinstance(step.get("params"), dict) else {}
        )
        params_json = json.dumps(
            params_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        timeout_val = max(0, int(step.get("timeout_seconds") or 0))
        interval_val = max(0, int(step.get("interval_seconds") or 0))
        non_fatal = bool(step.get("non_fatal", False))
        if int(stage_enum) == int(agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM):
            non_fatal = True
            timeout_val = _normalize_custom_4c_int(
                timeout_val, minimum=5, maximum=1800, default=120,
            )
            interval_val = _normalize_custom_4c_int(
                interval_val, minimum=10, maximum=86400, default=60,
            )
        req_pkgs: list[dict[str, str]] = []
        if (
            action_kind_int == int(agent_v2_pb2.ACTION_KIND_SCRIPT)
            and action_name
            and action_version
        ):
            req_pkgs.append(
                {
                    "name": action_name,
                    "version": action_version,
                    "kind": "script",
                    "sha256": script_sha_index.get((action_name, action_version), ""),
                }
            )
        wire_steps.append(
            {
                "step_id": str(step.get("step_id") or ""),
                "stage": stage_enum,
                "action_kind": action_kind_int,
                "action_name": action_name,
                "action_version": action_version,
                "params_json": params_json,
                "timeout_seconds": timeout_val,
                "interval_seconds": interval_val,
                "non_fatal": non_fatal,
                "required_packages": req_pkgs,
            }
        )
    return wire_steps


def _extract_dispatch_metadata(
    plan_snapshot: dict[str, Any],
    pipeline_def: dict[str, Any],
) -> tuple[str, int]:
    """提取 ``specialty_key`` 与 ``effective_duration_seconds``（R5）。"""
    plan_data = plan_snapshot.get("plan") if isinstance(plan_snapshot, dict) else {}
    if not isinstance(plan_data, dict):
        plan_data = {}
    specialty_key = str(
        plan_data.get("specialty_key")
        or (plan_snapshot.get("specialty_key") if isinstance(plan_snapshot, dict) else "")
        or ""
    ).strip()
    raw_duration = (
        plan_data.get("effective_duration_seconds")
        or plan_data.get("timeout_seconds")
        or pipeline_def.get("timeout_seconds")
        or 0
    )
    try:
        effective_duration = max(0, int(raw_duration))
    except (TypeError, ValueError):
        effective_duration = 0
    return specialty_key, effective_duration


def _build_stage_dispatch_envelope(
    item: dict[str, Any],
    *,
    now_ms: int,
) -> tuple[str, str, bytes]:
    """将单条 outbox 记录编码为 Protobuf ``Envelope(StageDispatchCommand)``（含完整步骤与参数）。"""
    step_protos = [
        agent_v2_pb2.StageStepSpec(
            step_id=str(s["step_id"]),
            stage=int(s["stage"]),
            action_kind=int(s["action_kind"]),
            action_name=str(s["action_name"]),
            action_version=str(s["action_version"]),
            params_json=str(s.get("params_json") or "{}"),
            timeout_seconds=int(s.get("timeout_seconds") or 0),
            interval_seconds=int(s.get("interval_seconds") or 0),
            non_fatal=bool(s.get("non_fatal", False)),
            required_packages=[
                agent_v2_pb2.PackageDigest(
                    name=str(p["name"]),
                    version=str(p["version"]),
                    kind=str(p.get("kind") or "script"),
                    sha256=str(p.get("sha256") or ""),
                )
                for p in (s.get("required_packages") or [])
            ],
        )
        for s in (item.get("steps") or [])
    ]
    command_id = str(item["command_id"])
    cmd = agent_v2_pb2.StageDispatchCommand(
        command_id=command_id,
        plan_run_id=int(item["plan_run_id"]),
        root_plan_run_id=int(item["root_plan_run_id"]),
        job_id=int(item["job_id"]),
        host_id=str(item["host_id"]),
        device_serial=str(item["device_serial"]),
        execution_epoch=int(item["execution_epoch"]),
        lease_fencing_token=int(item["lease_fencing_token"]),
        specialty_key=str(item.get("specialty_key") or ""),
        effective_duration_seconds=int(item.get("effective_duration_seconds") or 0),
        steps=step_protos,
        dispatched_at_unix_ms=now_ms,
    )
    env = agent_v2_pb2.Envelope(
        schema_version=2,
        trace_id=f"admit:{item['plan_run_id']}:{item['job_id']}",
        emitted_at_unix_ms=now_ms,
        stage_dispatch=cmd,
    )
    subject = f"stp.commands.host.{encode_kv_segment(str(item['host_id']))}.dispatch"
    return subject, command_id, env.SerializeToString()


async def _commit_admission_tx_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Phase B 纯异步短事务（ADR-0074 D4.3）：稳定锁序复核设备、签发租约并物化作业与 outbox。

    返回 ``(outcome, detail_or_summary, dispatch_payloads)``，其中 ``outcome`` 为
    ``"admitted" | "skipped_not_owner" | "retryable" | "fatal"``。
    """
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        # 1) PlanRun FOR NO KEY UPDATE + ownership CAS
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if (
            pr is None
            or pr.status != PlanRunStatus.PRECHECK.value
            or pr.admission_attempt_id != attempt_id
        ):
            await session.rollback()
            return "skipped_not_owner", {}, []

        # 2) PlanRunHost FOR UPDATE ORDER BY host_id
        host_rows = (
            await session.execute(
                select(PlanRunHost)
                .where(PlanRunHost.plan_run_id == plan_run_id)
                .order_by(PlanRunHost.host_id)
                .with_for_update()
            )
        ).scalars().all()

        targets = (
            await session.execute(
                select(PlanRunTargetDevice)
                .where(PlanRunTargetDevice.plan_run_id == plan_run_id)
                .order_by(PlanRunTargetDevice.sort_order, PlanRunTargetDevice.device_id)
            )
        ).scalars().all()
        if not targets:
            await session.rollback()
            return "fatal", {"reason": "snapshot_missing_targets"}, []

        host_ids = sorted({h.host_id for h in host_rows})
        device_ids = sorted({t.device_id for t in targets})

        # 3) Host FOR UPDATE ORDER BY id -> 4) Device FOR UPDATE ORDER BY id
        hosts = (
            await session.execute(
                select(Host).where(Host.id.in_(host_ids)).order_by(Host.id).with_for_update()
            )
        ).scalars().all() if host_ids else []
        hosts_by_id = {h.id: h for h in hosts}

        devices = (
            await session.execute(
                select(Device).where(Device.id.in_(device_ids)).order_by(Device.id).with_for_update()
            )
        ).scalars().all() if device_ids else []
        devices_by_id = {d.id: d for d in devices}

        active_lease_rows = (
            await session.execute(
                select(DeviceLease.device_id, DeviceLease.lease_type).where(
                    DeviceLease.device_id.in_(device_ids),
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).all()
        active_lease_ids = {int(row.device_id) for row in active_lease_rows}
        maintenance_lease_device_ids = {
            int(row.device_id)
            for row in active_lease_rows
            if row.lease_type == LeaseType.MAINTENANCE.value
        }
        open_debt_device_ids = set(
            (
                await session.execute(
                    select(DeviceReturnDebt.device_id)
                    .where(
                        DeviceReturnDebt.device_id.in_(device_ids),
                        DeviceReturnDebt.state == "open",
                    )
                    .distinct()
                )
            ).scalars().all()
        )
        active_job_device_ids = set(
            (
                await session.execute(
                    select(JobInstance.device_id).where(
                        JobInstance.device_id.in_(device_ids),
                        JobInstance.status.in_(_ACTIVE_JOB_STATUSES),
                    )
                )
            ).scalars().all()
        )

        allow_offline = is_vbus_flash_snapshot(pr.plan_snapshot)
        fatal_issues: list[dict[str, Any]] = []
        retryable_issues: list[dict[str, Any]] = []
        drifted: list[dict[str, Any]] = []

        for t in targets:
            dev = devices_by_id.get(t.device_id)
            if dev is None:
                fatal_issues.append({"device_id": t.device_id, "reason": "device_not_found"})
                continue
            if dev.retired_at is not None:
                fatal_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "device_retired"})
                continue
            # B3：MAINTENANCE 租约或任一 open DeviceReturnDebt（含 flash_integrity）确定性拒单，
            # 绝不把既有 MAINTENANCE 覆写为 JOB。
            if dev.id in open_debt_device_ids or dev.id in maintenance_lease_device_ids:
                fatal_issues.append(
                    {
                        "device_id": dev.id,
                        "serial": dev.serial,
                        "reason": "device_return_debt_open",
                        "has_maintenance_lease": dev.id in maintenance_lease_device_ids,
                        "has_open_debt": dev.id in open_debt_device_ids,
                    }
                )
                continue
            if not dev.host_id:
                fatal_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "no_host"})
                continue
            if dev.host_id != t.host_id_snapshot:
                drifted.append(
                    {
                        "device_id": dev.id,
                        "host_id_snapshot": t.host_id_snapshot,
                        "current_host_id": dev.host_id,
                        "reason": "host_drift",
                    }
                )
                continue
            host = hosts_by_id.get(dev.host_id)
            if host is None:
                fatal_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "no_host"})
                continue
            if host.retired_at is not None:
                fatal_issues.append({"device_id": dev.id, "host_id": host.id, "reason": "host_retired"})
                continue
            if dev.id in active_lease_ids or dev.id in active_job_device_ids:
                retryable_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "device_busy"})
                continue
            if not allow_offline and not dev.adb_connected:
                retryable_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "device_offline"})

        if fatal_issues:
            await session.rollback()
            if any(item["reason"] == "host_retired" for item in fatal_issues):
                reason = "HOST_RETIRED"
            elif any(item["reason"] == "device_return_debt_open" for item in fatal_issues):
                reason = "device_return_debt_open"
            else:
                reason = "devices_unavailable_at_admission"
            return "fatal", {"reason": reason, "unavailable_devices": fatal_issues}, []

        if drifted:
            await session.rollback()
            return "fatal", {"reason": "device_host_drift", "drifted_devices": drifted}, []

        if retryable_issues:
            await session.rollback()
            return "retryable", {"queue_reason": "DEVICE_BUSY", "blockers": retryable_issues}, []

        # 4.5) H2：wifi 池按 ResourcePool.id ASC FOR UPDATE 加锁（锁序在 Device 之后）、
        # 校验池类型/活跃/容量（DeviceNetworkSession ∪ ResourceAllocation 联合去重）。
        snapshot = pr.plan_snapshot or {}
        requested_pool_id, pool_req_error = _resolve_requested_network_pool_id(
            pr.run_context, snapshot
        )
        if pool_req_error is not None:
            await session.rollback()
            return "fatal", {"reason": pool_req_error}, []
        network_pool: Optional[ResourcePool] = None
        network_alloc_params: Optional[dict[str, Any]] = None
        if requested_pool_id is not None:
            network_pool = (
                await session.execute(
                    select(ResourcePool)
                    .where(ResourcePool.id == requested_pool_id)
                    .order_by(ResourcePool.id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if network_pool is None:
                await session.rollback()
                return "fatal", {
                    "reason": "network_pool_not_found",
                    "network_pool_id": requested_pool_id,
                }, []
            pool_id_value = int(network_pool.id)
            pool_type_value = str(network_pool.resource_type)
            if not network_pool.is_active:
                await session.rollback()
                return "fatal", {
                    "reason": "network_pool_inactive",
                    "network_pool_id": requested_pool_id,
                }, []
            if pool_type_value != "wifi":
                await session.rollback()
                return "fatal", {
                    "reason": "network_pool_type_unsupported",
                    "network_pool_id": requested_pool_id,
                    "resource_type": pool_type_value,
                }, []
            active_target_sessions = (
                await session.execute(
                    select(DeviceNetworkSession.device_id)
                    .where(
                        DeviceNetworkSession.device_id.in_(device_ids),
                        DeviceNetworkSession.status.in_(ACTIVE_NETWORK_SESSION_STATUSES),
                    )
                    .order_by(DeviceNetworkSession.device_id)
                )
            ).scalars().all()
            if active_target_sessions:
                await session.rollback()
                return "retryable", {
                    "queue_reason": "DEVICE_BUSY",
                    "blockers": [
                        {"device_id": int(did), "reason": "active_network_session"}
                        for did in sorted({int(x) for x in active_target_sessions})
                    ],
                }, []
            session_device_ids = set(
                (
                    await session.execute(
                        select(DeviceNetworkSession.device_id).where(
                            DeviceNetworkSession.resource_pool_id == pool_id_value,
                            DeviceNetworkSession.status.in_(ACTIVE_NETWORK_SESSION_STATUSES),
                        )
                    )
                ).scalars().all()
            )
            alloc_device_ids = set(
                (
                    await session.execute(
                        select(ResourceAllocation.device_id)
                        .join(JobInstance, JobInstance.id == ResourceAllocation.job_instance_id)
                        .where(
                            ResourceAllocation.resource_pool_id == pool_id_value,
                            JobInstance.status.in_(_ACTIVE_JOB_STATUSES),
                        )
                    )
                ).scalars().all()
            )
            occupied_device_ids = session_device_ids | alloc_device_ids
            max_concurrent = int(network_pool.max_concurrent_devices or 0)
            pool_cfg = network_pool.config if isinstance(network_pool.config, dict) else {}
            pool_name_value = str(network_pool.name or "")
            pool_egress_value = pool_egress(pool_cfg)
            pool_ssid_value = pool_cfg.get("ssid", "")
            if len(occupied_device_ids | set(device_ids)) > max_concurrent:
                await session.rollback()
                return "retryable", {
                    "queue_reason": "RESOURCE_BUSY",
                    "blockers": [
                        {
                            "reason": "wifi_pool_full",
                            "network_pool_id": pool_id_value,
                            "occupied": len(occupied_device_ids),
                            "max_concurrent_devices": max_concurrent,
                        }
                    ],
                }, []
            network_alloc_params = {
                "ssid": pool_ssid_value,
                "pool_name": pool_name_value,
                "network_pool_id": pool_id_value,
                "pool_id": pool_id_value,
                "resource_type": "wifi",
                "egress": pool_egress_value,
            }

        # 5) 构造执行载荷与 outbox（R5：禁止发布空步骤命令；原生 V2 走唯一规范 v2_steps 契约）
        native_v2 = _is_native_v2_snapshot(snapshot)
        if native_v2:
            try:
                canonical_steps = compile_v2_steps(snapshot)
            except V2CompileError as exc:
                await session.rollback()
                return "fatal", {"reason": exc.code, **exc.detail}, []
            sanitized_snapshot = _sanitize_v2_snapshot_passwords(snapshot)
            if sanitized_snapshot != snapshot:
                pr.plan_snapshot = sanitized_snapshot
                flag_modified(pr, "plan_snapshot")
            canonical_steps = _strip_password_keys(canonical_steps)
            if network_alloc_params is not None:
                canonical_steps = _inject_v2_network_params(
                    canonical_steps, network_alloc_params
                )
            pipeline_def = {"workflow_version": 2, "v2_steps": canonical_steps}
            expected_scripts, _ = await _load_expected_scripts_async(session, pr)
            script_sha_index = {
                (item["name"], item["version"]): item["sha256"] for item in expected_scripts
            }
            wire_steps = _build_v2_wire_step_specs(canonical_steps, script_sha_index)
        else:
            pipeline_def = build_lifecycle_from_snapshot(snapshot)
            if network_alloc_params is not None:
                sanitized_snapshot = _sanitize_v2_snapshot_passwords(snapshot)
                if sanitized_snapshot != snapshot:
                    pr.plan_snapshot = sanitized_snapshot
                    flag_modified(pr, "plan_snapshot")
                pipeline_def = _inject_legacy_network_params(
                    pipeline_def, network_alloc_params
                )
                pipeline_def = _strip_password_keys(pipeline_def)
            expected_scripts, _ = await _load_expected_scripts_async(session, pr)
            script_sha_index = {
                (item["name"], item["version"]): item["sha256"] for item in expected_scripts
            }
            wire_steps = _build_wire_step_specs(pipeline_def, snapshot, script_sha_index)
        if not wire_steps:
            await session.rollback()
            return "fatal", {"reason": "no_executable_steps"}, []
        specialty_key, effective_duration = _extract_dispatch_metadata(
            snapshot, pipeline_def
        )

        # 6) 原子物化 JobInstance + DeviceLease + 同事务持久化 v2_dispatch_outbox（R4）
        dispatches: list[dict[str, Any]] = []
        per_host_counts: dict[str, int] = {h.host_id: 0 for h in host_rows}

        try:
            for t in targets:
                dev = devices_by_id[t.device_id]
                host = hosts_by_id[dev.host_id]
                job = JobInstance(
                    plan_run_id=pr.id,
                    plan_id=pr.plan_id,
                    device_id=dev.id,
                    host_id=dev.host_id,
                    status=JobStatus.PENDING.value,
                    pipeline_def=pipeline_def,
                )
                session.add(job)
                await session.flush()

                if network_pool is not None and network_alloc_params is not None:
                    # H1：allocated_params 仅保存非敏感标识，密码发前实时水合。
                    session.add(
                        ResourceAllocation(
                            job_instance_id=int(job.id),
                            resource_pool_id=int(network_pool.id),
                            device_id=int(dev.id),
                            allocated_params=dict(network_alloc_params),
                        )
                    )
                    # H2：同事务预留 wifi DeviceNetworkSession（RESERVED，lease 绑定留待认领）。
                    session.add(
                        DeviceNetworkSession(
                            device_id=int(dev.id),
                            host_id=str(dev.host_id),
                            resource_pool_id=int(network_pool.id),
                            resource_type="wifi",
                            egress=str(network_alloc_params.get("egress") or "direct"),
                            source="job",
                            plan_run_id=int(pr.id),
                            job_instance_id=int(job.id),
                            lease_id=None,
                            generation=None,
                            legacy_path=False,
                            status="RESERVED",
                            release_reason=None,
                            created_by=pr.triggered_by,
                            expires_at=None,
                            created_at=now,
                            updated_at=now,
                        )
                    )

                dev.lease_generation = int(dev.lease_generation or 0) + 1
                fencing_str = f"{dev.id}:{dev.lease_generation}:{uuid.uuid4().hex[:12]}"
                lease = DeviceLease(
                    device_id=dev.id,
                    job_id=job.id,
                    host_id=dev.host_id,
                    lease_type=LeaseType.JOB.value,
                    status=LeaseStatus.ACTIVE.value,
                    fencing_token=fencing_str,
                    lease_generation=dev.lease_generation,
                    agent_instance_id=host.last_agent_instance_id or "v2-pending",
                    acquired_at=now,
                    renewed_at=now,
                    expires_at=now + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS),
                )
                session.add(lease)
                dev.status = "BUSY"
                # I2：同事务幂等预种 V2 作业流状态行（execution_epoch=1, lease_fencing_token=lease_generation）
                await session.execute(
                    pg_insert(V2JobStreamState)
                    .values(
                        job_id=int(job.id),
                        plan_run_id=int(pr.id),
                        root_plan_run_id=int(pr.root_plan_run_id or pr.id),
                        host_id=str(dev.host_id or ""),
                        device_serial=str(dev.serial or ""),
                        platform=str(dev.platform or ""),
                        execution_epoch=1,
                        lease_fencing_token=int(dev.lease_generation),
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(constraint="uq_v2_job_stream_state_job_id")
                )
                per_host_counts[dev.host_id] = per_host_counts.get(dev.host_id, 0) + 1
                dispatches.append(
                    {
                        "command_id": f"dispatch-{job.id}-e1",
                        "plan_run_id": pr.id,
                        "root_plan_run_id": pr.root_plan_run_id or pr.id,
                        "job_id": job.id,
                        "host_id": dev.host_id,
                        "device_serial": dev.serial,
                        "execution_epoch": 1,
                        "lease_fencing_token": dev.lease_generation,
                        "specialty_key": specialty_key,
                        "effective_duration_seconds": effective_duration,
                        "steps": wire_steps,
                    }
                )

            pr.total_job_count = len(targets)
            for h_row in host_rows:
                h_row.status = "ADMITTED"
                h_row.admitted_at = now
                h_row.total_job_count = per_host_counts.get(h_row.host_id, 0)

            PlanRunStateMachine.transition(pr, PlanRunStatus.RUNNING, reason="v2_admitted")
            pr.started_at = now
            pr.queue_reason = None
            pr.next_admission_at = None
            pr.precheck_started_at = None
            run_ctx = dict(pr.run_context or {})
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            # 同事务写入待发布 outbox，直至 NATS 发布确认后才转 completed（R4）
            dispatch_state["status"] = "publishing"
            dispatch_state["last_error"] = None
            run_ctx["dispatch_state"] = dispatch_state
            run_ctx["execution_engine"] = "v2"
            run_ctx["v2_dispatch_outbox"] = dispatches
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            err_text = str(exc.orig or exc)
            if (
                "uq_job_active_per_device" in err_text
                or "uq_device_leases_active_per_device" in err_text
                or "uq_device_network_session_active_per_device" in err_text
            ):
                return (
                    "retryable",
                    {"queue_reason": "DEVICE_BUSY", "blockers": [{"reason": "device_claimed_concurrently"}]},
                    [],
                )
            raise

    return "admitted", {"jobs_created": len(dispatches)}, dispatches


@dataclass(frozen=True)
class _OutboxFlushResult:
    published: int
    remaining: int
    cancelled: int
    error: Optional[str]
    state: str  # "completed" | "dispatch_pending" | "cancelled" | "empty" | "not_found"


async def _partition_eligible_outbox_items(
    session: AsyncSession,
    *,
    plan_run_id: int,
    run_ctx: dict[str, Any],
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按 PG 现时事实过滤可派发 outbox 条目：仅放行 PENDING、未被 abort 覆盖且持有匹配 ACTIVE 租约的作业。"""
    if not items:
        return [], []

    item_job_ids = sorted({int(it["job_id"]) for it in items if it.get("job_id") is not None})
    if not item_job_ids:
        return [], list(items)

    job_rows = (
        await session.execute(
            select(JobInstance).where(JobInstance.id.in_(item_job_ids))
        )
    ).scalars().all()
    jobs_by_id = {int(j.id): j for j in job_rows}

    lease_rows = (
        await session.execute(
            select(DeviceLease).where(
                DeviceLease.job_id.in_(item_job_ids),
                DeviceLease.status == LeaseStatus.ACTIVE.value,
            )
        )
    ).scalars().all()
    active_lease_by_job = {int(ls.job_id): ls for ls in lease_rows if ls.job_id is not None}

    aborted_job_ids = abort_pending_job_ids(
        run_ctx,
        [(int(it["job_id"]), str(it.get("host_id") or "")) for it in items if it.get("job_id") is not None],
    )

    eligible: list[dict[str, Any]] = []
    cancelled: list[dict[str, Any]] = []
    for it in items:
        raw_jid = it.get("job_id")
        if raw_jid is None:
            cancelled.append(it)
            continue
        jid = int(raw_jid)
        job = jobs_by_id.get(jid)
        lease = active_lease_by_job.get(jid)
        expected_gen = int(it.get("lease_fencing_token") or 0)
        if (
            job is None
            or int(job.plan_run_id) != plan_run_id
            or job.status != JobStatus.PENDING.value
            or jid in aborted_job_ids
            or lease is None
            or int(lease.lease_generation or 0) != expected_gen
        ):
            cancelled.append(it)
        else:
            eligible.append(it)
    return eligible, cancelled


def _hydrate_outbox_item_credentials(
    item: dict[str, Any],
    allocation: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """H1：发前仅在内存中把实时读取的 WiFi 凭据水合进步骤参数（绝不回写 PG）。"""
    if not allocation or allocation.get("resource_type") != "wifi":
        return item
    password = str(allocation.get("password") or "")
    ssid = str(allocation.get("ssid") or "")
    pool_id = allocation.get("network_pool_id")
    pool_name = str(allocation.get("pool_name") or "")
    egress = str(allocation.get("egress") or "direct")
    new_steps: list[dict[str, Any]] = []
    for step in item.get("steps") or []:
        new_step = dict(step)
        if int(step.get("action_kind") or 0) != int(agent_v2_pb2.ACTION_KIND_SCRIPT):
            new_steps.append(new_step)
            continue
        action_name = str(step.get("action_name") or "")
        if action_name not in _V2_NETWORK_CONSUMER_ACTIONS:
            new_steps.append(new_step)
            continue
        try:
            parsed_params = json.loads(str(step.get("params_json") or "{}"))
        except (TypeError, ValueError):
            parsed_params = {}
        params = dict(parsed_params) if isinstance(parsed_params, dict) else {}
        if action_name == "setup_network":
            if pool_id is not None:
                params["network_pool_id"] = pool_id
            if pool_name:
                params.setdefault("pool_name", pool_name)
            params.setdefault("resource_type", "wifi")
            params.setdefault("egress", egress)
            if ssid and not params.get("ssid"):
                params["ssid"] = ssid
            if password:
                params["password"] = password
        elif action_name == "connect_wifi":
            if ssid and not params.get("ssid"):
                params["ssid"] = ssid
            if password:
                params["password"] = password
        elif action_name == "monkey_setup":
            raw_wifi = params.get("wifi")
            wifi = dict(raw_wifi) if isinstance(raw_wifi, dict) else {}
            if ssid and not wifi.get("ssid"):
                wifi["ssid"] = ssid
            if password:
                wifi["password"] = password
            params["wifi"] = wifi
        new_step["params_json"] = json.dumps(
            params, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        new_steps.append(new_step)
    hydrated = dict(item)
    hydrated["steps"] = new_steps
    return hydrated


async def _flush_dispatch_outbox_async(
    session_factory: Callable[[], Any],
    *,
    bus: NatsBus,
    plan_run_id: int,
) -> _OutboxFlushResult:
    """幂等冲刷 ``PlanRun.run_context['v2_dispatch_outbox']`` 至 NATS ``STP_COMMANDS``（R4）。

    发前与写回均在 ``PlanRun FOR NO KEY UPDATE`` 下复验 PG 生命周期事实：
    - PlanRun 非 ``RUNNING`` 或处于 run 级 ``abort_requested`` 在窗 → 零发布，清空 outbox 并标记
      ``dispatch_state.status="cancelled"``（绝不写成 ``completed``）；
    - 逐作业校验 ``JobInstance.status == PENDING``、未被 host/run abort 覆盖且 ``ACTIVE`` 租约
      代次匹配；已中止/已终态/失租条目立即剪除不发送。
    """
    # Step 1：发前在行锁下复验 PlanRun、Abort、Job 与 ACTIVE Lease 事实
    eligible: list[dict[str, Any]] = []
    pre_cancelled_count = 0
    allocations_by_job: dict[int, dict[str, Any]] = {}
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if pr is None:
            await session.rollback()
            return _OutboxFlushResult(0, 0, 0, None, "not_found")

        run_ctx = dict(pr.run_context or {})
        pending = list(run_ctx.get("v2_dispatch_outbox") or [])
        if not pending:
            await session.rollback()
            return _OutboxFlushResult(0, 0, 0, None, "empty")

        run_abort = run_abort_pending(run_ctx)
        if pr.status != PlanRunStatus.RUNNING.value or run_abort:
            reason = f"cancelled_before_dispatch:status={pr.status}:abort={run_abort}"
            run_ctx.pop("v2_dispatch_outbox", None)
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            dispatch_state["status"] = "cancelled"
            dispatch_state["last_error"] = reason
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            logger.info(
                "v2_dispatch_outbox_cancelled_before_publish plan_run=%d cancelled=%d reason=%s",
                plan_run_id,
                len(pending),
                reason,
            )
            return _OutboxFlushResult(0, 0, len(pending), reason, "cancelled")

        eligible, cancelled_items = await _partition_eligible_outbox_items(
            session,
            plan_run_id=plan_run_id,
            run_ctx=run_ctx,
            items=pending,
        )
        pre_cancelled_count = len(cancelled_items)
        if not eligible:
            reason = "all_pending_jobs_cancelled_or_unleased"
            run_ctx.pop("v2_dispatch_outbox", None)
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            dispatch_state["status"] = "cancelled"
            dispatch_state["last_error"] = reason
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            logger.info(
                "v2_dispatch_outbox_all_jobs_cancelled plan_run=%d cancelled=%d",
                plan_run_id,
                pre_cancelled_count,
            )
            return _OutboxFlushResult(0, 0, pre_cancelled_count, reason, "cancelled")

        # H1：按 ResourceAllocation → ResourcePool 实时读取凭据到内存（不落回 PG）。
        eligible_job_ids = sorted(
            {int(it["job_id"]) for it in eligible if it.get("job_id") is not None}
        )
        if eligible_job_ids:
            alloc_rows = (
                await session.execute(
                    select(ResourceAllocation.job_instance_id, ResourcePool)
                    .join(ResourcePool, ResourcePool.id == ResourceAllocation.resource_pool_id)
                    .where(ResourceAllocation.job_instance_id.in_(eligible_job_ids))
                    .order_by(
                        ResourceAllocation.job_instance_id.asc(),
                        ResourceAllocation.id.asc(),
                    )
                )
            ).all()
            for job_id_value, pool_row in alloc_rows:
                pool_cfg = pool_row.config if isinstance(pool_row.config, dict) else {}
                allocations_by_job.setdefault(
                    int(job_id_value),
                    {
                        "resource_type": str(pool_row.resource_type or ""),
                        "network_pool_id": int(pool_row.id),
                        "ssid": str(pool_cfg.get("ssid") or ""),
                        "password": str(pool_cfg.get("password") or ""),
                        "pool_name": str(pool_row.name or ""),
                        "egress": pool_egress(pool_cfg),
                    },
                )

        if cancelled_items:
            run_ctx["v2_dispatch_outbox"] = eligible
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
        else:
            await session.rollback()

    # Step 2：仅对已复验仍有效的作业发布 Protobuf StageDispatchCommand（发前内存水合凭据）
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    hydrated_items = [
        _hydrate_outbox_item_credentials(
            item,
            allocations_by_job.get(int(item.get("job_id") or 0)),
        )
        for item in eligible
    ]
    encoded = [_build_stage_dispatch_envelope(item, now_ms=now_ms) for item in hydrated_items]
    results = await asyncio.gather(
        *(
            bus.publish_jetstream(subject, payload, msg_id=cmd_id)
            for subject, cmd_id, payload in encoded
        ),
        return_exceptions=True,
    )

    succeeded_ids: set[str] = set()
    first_error: Optional[str] = None
    for (_, cmd_id, _), res in zip(encoded, results, strict=True):
        if isinstance(res, BaseException):
            if first_error is None:
                first_error = str(res)
            logger.warning(
                "v2_dispatch_command_publish_failed plan_run=%d command_id=%s err=%s",
                plan_run_id,
                cmd_id,
                res,
            )
        else:
            succeeded_ids.add(cmd_id)

    # Step 3：写回阶段在行锁下复读最新中止/终态事实，绝不把并发已中止任务写成 completed
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if pr is None:
            return _OutboxFlushResult(len(succeeded_ids), 0, pre_cancelled_count, first_error, "not_found")

        run_ctx = dict(pr.run_context or {})
        current_outbox = list(run_ctx.get("v2_dispatch_outbox") or [])
        unsent = [
            item for item in current_outbox if str(item.get("command_id")) not in succeeded_ids
        ]
        dispatch_state = dict(run_ctx.get("dispatch_state") or {})
        run_abort_now = run_abort_pending(run_ctx)
        if pr.status != PlanRunStatus.RUNNING.value or run_abort_now:
            reason = f"cancelled_during_dispatch:status={pr.status}:abort={run_abort_now}"
            run_ctx.pop("v2_dispatch_outbox", None)
            dispatch_state["status"] = "cancelled"
            dispatch_state["last_error"] = reason
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            return _OutboxFlushResult(
                len(succeeded_ids),
                0,
                pre_cancelled_count + len(unsent),
                reason,
                "cancelled",
            )

        remaining_eligible, post_cancelled = await _partition_eligible_outbox_items(
            session,
            plan_run_id=plan_run_id,
            run_ctx=run_ctx,
            items=unsent,
        )
        total_cancelled = pre_cancelled_count + len(post_cancelled)
        if not remaining_eligible:
            run_ctx.pop("v2_dispatch_outbox", None)
            if succeeded_ids:
                dispatch_state["status"] = "completed"
                dispatch_state["completed_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
                dispatch_state["last_error"] = None
                final_state = "completed"
            else:
                dispatch_state["status"] = "cancelled"
                dispatch_state["last_error"] = "all_pending_jobs_cancelled_or_unleased"
                final_state = "cancelled"
        else:
            run_ctx["v2_dispatch_outbox"] = remaining_eligible
            dispatch_state["status"] = "dispatch_pending"
            dispatch_state["last_error"] = first_error
            final_state = "dispatch_pending"

        run_ctx["dispatch_state"] = dispatch_state
        pr.run_context = run_ctx
        flag_modified(pr, "run_context")
        await session.commit()
        return _OutboxFlushResult(
            len(succeeded_ids),
            len(remaining_eligible),
            total_cancelled,
            first_error,
            final_state,
        )


async def flush_pending_dispatches_v2(
    *,
    bus: Optional[NatsBus] = None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    plan_run_id: Optional[int] = None,
) -> dict[str, Any]:
    """扫描或定点补发 ``RUNNING`` 状态下尚未完成 NATS 发布确认的 ``v2_dispatch_outbox``（R4）。"""
    active_bus = _require_nats_bus(bus)
    target_ids: list[int] = []
    if plan_run_id is not None:
        target_ids = [plan_run_id]
    else:
        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(PlanRun.id, PlanRun.run_context)
                    .where(PlanRun.status == PlanRunStatus.RUNNING.value)
                    .order_by(PlanRun.id)
                )
            ).all()
            for row_id, run_ctx in rows:
                if (
                    isinstance(run_ctx, dict)
                    and run_ctx.get("v2_dispatch_outbox")
                    and not run_abort_pending(run_ctx)
                ):
                    target_ids.append(int(row_id))

    total_published = 0
    total_pending = 0
    total_cancelled = 0
    errors: dict[int, str] = {}
    for rid in sorted(target_ids):
        res = await _flush_dispatch_outbox_async(
            session_factory,
            bus=active_bus,
            plan_run_id=rid,
        )
        total_published += res.published
        total_pending += res.remaining
        total_cancelled += res.cancelled
        if res.error and res.state == "dispatch_pending":
            errors[rid] = res.error
    return {
        "runs_scanned": len(target_ids),
        "commands_published": total_published,
        "commands_pending": total_pending,
        "commands_cancelled": total_cancelled,
        "errors": errors,
    }


async def _reconcile_post_timeout_state_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
    budget: float,
) -> dict[str, Any]:
    """墙钟超时后以 PG 最终事实为准收敛状态，绝不把已提交 RUNNING 误报为 requeued。"""
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if pr is None or pr.admission_attempt_id != attempt_id:
            await session.rollback()
            return {"outcome": "skipped_not_owner"}

        if pr.status == PlanRunStatus.PRECHECK.value:
            PlanRunStateMachine.transition(
                pr, PlanRunStatus.QUEUED, reason="v2_requeue:PRECHECK_STALE"
            )
            pr.queue_reason = "PRECHECK_STALE"
            pr.next_admission_at = now + timedelta(seconds=DEFAULT_ADMISSION_RETRY_BACKOFF_SECONDS)
            pr.admission_attempt_id = None
            pr.precheck_started_at = None
            run_ctx = dict(pr.run_context or {})
            run_ctx["queue_blockers"] = [
                {"reason": "admission_wall_budget_exceeded", "budget_seconds": budget}
            ]
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            return {"outcome": "requeued", "queue_reason": "PRECHECK_STALE"}

        run_ctx = dict(pr.run_context or {})
        outbox = list(run_ctx.get("v2_dispatch_outbox") or [])
        if pr.status != PlanRunStatus.RUNNING.value or run_abort_pending(run_ctx):
            if outbox:
                run_ctx.pop("v2_dispatch_outbox", None)
                dispatch_state = dict(run_ctx.get("dispatch_state") or {})
                dispatch_state["status"] = "cancelled"
                dispatch_state["last_error"] = f"cancelled_after_timeout:status={pr.status}"
                run_ctx["dispatch_state"] = dispatch_state
                pr.run_context = run_ctx
                flag_modified(pr, "run_context")
                await session.commit()
                return {
                    "outcome": "cancelled",
                    "commands_pending": 0,
                    "commands_cancelled": len(outbox),
                }
            await session.rollback()
            return {"outcome": "skipped_not_owner"}

        if outbox:
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            dispatch_state["status"] = "dispatch_pending"
            dispatch_state["last_error"] = "admission_wall_budget_exceeded_after_commit"
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            return {
                "outcome": "dispatch_pending",
                "reason": "admission_wall_budget_exceeded_after_commit",
                "commands_pending": len(outbox),
            }
        await session.rollback()
        return {"outcome": "admitted", "commands_pending": 0}


async def admit_plan_run_v2(
    plan_run_id: int,
    attempt_id: str,
    *,
    bus: Optional[NatsBus] = None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    wall_budget_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """V2 零同步 RPC 纯异步准入主入口（有界墙钟预算，默认 ≤15s，ADR-0074 D4）。"""
    active_bus = _require_nats_bus(bus)
    budget = (
        wall_budget_seconds
        if wall_budget_seconds is not None
        else get_telemetry_admission_v2_settings().stp_v2_admission_wall_budget_seconds
    )

    async def _attempt_body() -> dict[str, Any]:
        # Step 0：同 attempt 幂等续传——若上次 Phase B 已离开 PRECHECK（RUNNING 或已中止终态）
        # 且仍持有 outbox，在独立短事务下复验生命周期后再补发或剪除（R4 / R4-R2）。
        should_resume_outbox = False
        already_settled = False
        async with session_factory() as session:
            pr_existing = await session.get(PlanRun, plan_run_id)
            if (
                pr_existing is not None
                and pr_existing.admission_attempt_id == attempt_id
                and pr_existing.status != PlanRunStatus.PRECHECK.value
            ):
                pending_outbox = list((pr_existing.run_context or {}).get("v2_dispatch_outbox") or [])
                if pending_outbox:
                    should_resume_outbox = True
                else:
                    already_settled = True

        if already_settled:
            return {"outcome": "skipped_not_owner"}
        if should_resume_outbox:
            flush_res = await _flush_dispatch_outbox_async(
                session_factory,
                bus=active_bus,
                plan_run_id=plan_run_id,
            )
            if flush_res.state == "cancelled":
                return {
                    "outcome": "cancelled",
                    "recovered_dispatch": True,
                    "commands_published": flush_res.published,
                    "commands_pending": 0,
                    "commands_cancelled": flush_res.cancelled,
                }
            if flush_res.remaining == 0:
                return {
                    "outcome": "admitted",
                    "recovered_dispatch": True,
                    "commands_published": flush_res.published,
                    "commands_pending": 0,
                    "commands_cancelled": flush_res.cancelled,
                }
            return {
                "outcome": "dispatch_pending",
                "recovered_dispatch": True,
                "commands_published": flush_res.published,
                "commands_pending": flush_res.remaining,
                "commands_cancelled": flush_res.cancelled,
                "error": flush_res.error,
            }

        # Phase A：零锁读取 + NATS KV 并发核验（零同步 RPC）
        eval_out = await evaluate_plan_run_readiness_v2(
            plan_run_id,
            bus=active_bus,
            session_factory=session_factory,
            publish_sync_commands=True,
        )
        if eval_out.outcome == "fatal":
            await _fail_plan_run_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                reason=eval_out.fatal_reason or "admission_fatal",
                detail={"hosts": eval_out.blockers},
            )
            return {"outcome": "fatal", "reason": eval_out.fatal_reason, "blockers": eval_out.blockers}

        if eval_out.outcome == "retryable":
            await _requeue_plan_run_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                queue_reason=eval_out.queue_reason or "HOST_NOT_READY",
                blockers=eval_out.blockers,
            )
            return {
                "outcome": "requeued",
                "queue_reason": eval_out.queue_reason,
                "blockers": eval_out.blockers,
            }

        # Phase B：单短异步事务落单 + 持久化 v2_dispatch_outbox
        outcome, detail, dispatches = await _commit_admission_tx_async(
            session_factory,
            plan_run_id=plan_run_id,
            attempt_id=attempt_id,
        )
        if outcome == "fatal":
            reason = str(detail.pop("reason", "admission_fatal"))
            await _fail_plan_run_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                reason=reason,
                detail=detail,
            )
            return {"outcome": "fatal", "reason": reason, **detail}
        if outcome == "retryable":
            q_reason = str(detail.get("queue_reason", "DEVICE_BUSY"))
            blockers = list(detail.get("blockers") or [])
            await _requeue_plan_run_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                queue_reason=q_reason,
                blockers=blockers,
            )
            return {"outcome": "requeued", "queue_reason": q_reason, "blockers": blockers}
        if outcome == "admitted":
            flush_res = await _flush_dispatch_outbox_async(
                session_factory,
                bus=active_bus,
                plan_run_id=plan_run_id,
            )
            if flush_res.state == "cancelled":
                return {
                    "outcome": "cancelled",
                    "jobs_created": len(dispatches),
                    "commands_published": flush_res.published,
                    "commands_pending": 0,
                    "commands_cancelled": flush_res.cancelled,
                }
            if flush_res.remaining == 0:
                return {
                    "outcome": "admitted",
                    "jobs_created": len(dispatches),
                    "commands_published": flush_res.published,
                    "commands_pending": 0,
                    "commands_cancelled": flush_res.cancelled,
                }
            return {
                "outcome": "dispatch_pending",
                "jobs_created": len(dispatches),
                "commands_published": flush_res.published,
                "commands_pending": flush_res.remaining,
                "commands_cancelled": flush_res.cancelled,
                "error": flush_res.error,
            }
        return {"outcome": outcome}

    try:
        return await asyncio.wait_for(_attempt_body(), timeout=budget)
    except asyncio.TimeoutError:
        logger.warning(
            "v2_admission_wall_budget_exceeded plan_run=%d budget=%.1fs",
            plan_run_id,
            budget,
        )
        cleanup_budget = min(5.0, max(1.0, budget))
        return await asyncio.wait_for(
            _reconcile_post_timeout_state_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                budget=budget,
            ),
            timeout=cleanup_budget,
        )


# ── H5 + U1a C2：纯异步 V2 准入泵（独占回收超时 V2 PRECHECK） ──────────────────


DEFAULT_V2_ADMISSION_PUMP_INTERVAL_SECONDS = 5.0
DEFAULT_V2_ADMISSION_PUMP_BATCH = 5


def _is_v2_engine_run():
    """SQL 过滤条件：仅认 ``run_context['execution_engine'] == 'v2'`` 的 PlanRun。"""
    return func.coalesce(PlanRun.run_context["execution_engine"].astext, "") == "v2"


def _run_context_is_v2(run_context: Any) -> bool:
    return (
        isinstance(run_context, dict)
        and str(run_context.get("execution_engine") or "").strip() == "v2"
    )


def _as_utc_optional(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return None


class V2AdmissionPump:
    """V2 准入后台泵（纯异步 AsyncSession，不依赖 FastAPI/Starlette）。

    每轮：
    1. 独占回收超时 V2 ``PRECHECK``（按 ``admission_requeue_attempts`` 有界重排或收敛 FAILED）；
    2. 原子认领 ``QUEUED`` 且 ``run_context['execution_engine'] == 'v2'`` 的 PlanRun 到 PRECHECK；
    3. 逐条调用 :func:`admit_plan_run_v2` 推进准入，单条异常严格隔离；
    4. 刷新结构化状态指标（``get_v2_admission_pump_status``）。
    """

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any] = AsyncSessionLocal,
        bus: Optional[NatsBus] = None,
        interval_seconds: float = DEFAULT_V2_ADMISSION_PUMP_INTERVAL_SECONDS,
        batch_size: int = DEFAULT_V2_ADMISSION_PUMP_BATCH,
        wall_budget_seconds: Optional[float] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._session_factory = session_factory
        self._bus = bus
        self.interval_seconds = max(float(interval_seconds), 0.01)
        self.batch_size = max(1, int(batch_size))
        self.wall_budget_seconds = wall_budget_seconds
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self._task: Optional[asyncio.Task[None]] = None
        self._running = False
        self.last_tick_at: Optional[str] = None
        self.queued_depth = 0
        self.consecutive_failures = 0
        self.last_error_code: Optional[str] = None
        self.last_stats: dict[str, int] = {}

    @property
    def is_running(self) -> bool:
        return bool(
            self._running and self._task is not None and not self._task.done()
        )

    @property
    def running(self) -> bool:
        return self.is_running

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            self._running = True
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        task = self._task
        self._task = None
        self._running = False
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run_loop(self) -> None:
        while True:
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # 单轮异常隔离：任何一轮失败都不得结束后台任务。
                logger.exception("v2_admission_pump_round_failed")
            await asyncio.sleep(self.interval_seconds)

    def _resolve_bus(self) -> Optional[NatsBus]:
        if self._bus is not None:
            return self._bus
        if not is_nats_ready():
            return None
        try:
            return get_nats_bus()
        except NatsBusError:
            return None

    async def _count_queued(self) -> int:
        async with self._session_factory() as session:
            depth = (
                await session.execute(
                    select(func.count())
                    .select_from(PlanRun)
                    .where(
                        PlanRun.status == PlanRunStatus.QUEUED.value,
                        _is_v2_engine_run(),
                    )
                )
            ).scalar_one()
            await session.rollback()
            return int(depth or 0)

    async def _claim_queued_runs(
        self,
        *,
        now: datetime,
        limit: int,
    ) -> list[tuple[int, str]]:
        async with self._session_factory() as session:
            candidates = (
                await session.execute(
                    select(PlanRun)
                    .where(
                        PlanRun.status == PlanRunStatus.QUEUED.value,
                        _is_v2_engine_run(),
                        or_(
                            PlanRun.next_admission_at.is_(None),
                            PlanRun.next_admission_at <= now,
                        ),
                    )
                    .order_by(
                        PlanRun.priority.desc(),
                        PlanRun.enqueued_at.asc(),
                        PlanRun.id.asc(),
                    )
                    .limit(limit)
                    .with_for_update(key_share=True, skip_locked=True)
                )
            ).scalars().all()
            claimed: list[tuple[int, str]] = []
            for pr in candidates:
                attempt_id = uuid.uuid4().hex
                PlanRunStateMachine.transition(
                    pr, PlanRunStatus.PRECHECK, reason="v2_pump_claim"
                )
                pr.precheck_started_at = now
                pr.admission_attempt_id = attempt_id
                if pr.admission_token is None:
                    pr.admission_token = uuid.uuid4().hex
                run_ctx = dict(pr.run_context or {})
                dispatch_state = dict(run_ctx.get("dispatch_state") or {})
                dispatch_state["status"] = "running"
                if not dispatch_state.get("started_at"):
                    dispatch_state["started_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
                run_ctx["dispatch_state"] = dispatch_state
                pr.run_context = run_ctx
                flag_modified(pr, "run_context")
                claimed.append((int(pr.id), attempt_id))
            if claimed:
                await session.commit()
            else:
                await session.rollback()
            return claimed

    async def _reclaim_one_stale_precheck(
        self,
        run_id: int,
        *,
        stale_deadline: datetime,
        now: datetime,
    ) -> str:
        settings = get_scheduler_settings()
        async with self._session_factory() as session:
            try:
                pr = (
                    await session.execute(
                        select(PlanRun)
                        .where(PlanRun.id == run_id)
                        .with_for_update(key_share=True)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
                if pr is None:
                    await session.rollback()
                    return "skipped"
                started_at = _as_utc_optional(pr.precheck_started_at)
                if (
                    pr.status != PlanRunStatus.PRECHECK.value
                    or not _run_context_is_v2(pr.run_context)
                    or started_at is None
                    or started_at >= stale_deadline
                ):
                    await session.rollback()
                    logger.info(
                        "v2_admission_pump_reclaim_skip run=%d status=%s",
                        run_id,
                        getattr(pr, "status", None),
                    )
                    return "skipped"
                run_ctx = dict(pr.run_context or {})
                attempts = int(run_ctx.get("admission_requeue_attempts") or 0)
                max_attempts = int(settings.max_admission_requeue_attempts)
                if attempts >= max_attempts:
                    PlanRunStateMachine.transition(
                        pr, PlanRunStatus.FAILED, reason="admission_requeue_exhausted"
                    )
                    pr.ended_at = now
                    pr.admission_attempt_id = None
                    pr.precheck_started_at = None
                    pr.result_summary = {
                        "precheck_failed": True,
                        "reason": "admission_requeue_exhausted",
                        "attempts": attempts,
                    }
                    dispatch_state = dict(run_ctx.get("dispatch_state") or {})
                    dispatch_state["status"] = "failed"
                    dispatch_state["last_error"] = "admission_requeue_exhausted"
                    dispatch_state["completed_at"] = (
                        now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
                    )
                    run_ctx["dispatch_state"] = dispatch_state
                    pr.run_context = run_ctx
                    flag_modified(pr, "result_summary")
                    flag_modified(pr, "run_context")
                    await record_audit_async(
                        session,
                        action="plan_admission_failed",
                        resource_type="plan_run",
                        resource_id=int(pr.id),
                        details={
                            "reason": "admission_requeue_exhausted",
                            "attempts": attempts,
                            "source": "v2_admission_pump",
                        },
                        username="system",
                    )
                    await session.commit()
                    logger.warning(
                        "v2_admission_pump_precheck_failed run=%d attempts=%d",
                        pr.id,
                        attempts,
                    )
                    try:
                        notify_plan_run_terminal(
                            pr,
                            new_status=PlanRunStatus.FAILED,
                            error_message="v2_admission_pump: admission_requeue_exhausted",
                        )
                    except Exception:
                        logger.exception(
                            "v2_admission_pump_notify_failed plan_run=%d", pr.id
                        )
                    return "failed"

                PlanRunStateMachine.transition(
                    pr,
                    PlanRunStatus.QUEUED,
                    reason="v2_precheck_stale_requeue",
                )
                pr.queue_reason = "PRECHECK_STALE"
                pr.next_admission_at = now + timedelta(
                    seconds=int(settings.admission_requeue_backoff_seconds) * (attempts + 1)
                )
                pr.admission_attempt_id = None
                pr.precheck_started_at = None
                if pr.enqueued_at is None:
                    pr.enqueued_at = now
                run_ctx["admission_requeue_attempts"] = attempts + 1
                run_ctx["queue_blockers"] = [
                    {"reason": "precheck_stale", "source": "v2_admission_pump"}
                ]
                pr.run_context = run_ctx
                flag_modified(pr, "run_context")
                await record_audit_async(
                    session,
                    action="plan_admission_requeued",
                    resource_type="plan_run",
                    resource_id=int(pr.id),
                    details={
                        "reason": "precheck_stale",
                        "attempt": attempts + 1,
                        "next_admission_at": pr.next_admission_at.isoformat(),
                        "source": "v2_admission_pump",
                    },
                    username="system",
                )
                await session.commit()
                logger.warning(
                    "v2_admission_pump_precheck_requeued run=%d attempt=%d",
                    pr.id,
                    attempts + 1,
                )
                return "requeued"
            except asyncio.CancelledError:
                raise
            except Exception:
                await session.rollback()
                raise

    async def _reclaim_stale_prechecks(self, now: datetime) -> dict[str, int]:
        stale_deadline = now - timedelta(seconds=PRECHECK_ACTIVE_STALE_SECONDS)
        async with self._session_factory() as session:
            run_ids = (
                await session.execute(
                    select(PlanRun.id)
                    .where(
                        PlanRun.status == PlanRunStatus.PRECHECK.value,
                        _is_v2_engine_run(),
                        PlanRun.precheck_started_at.is_not(None),
                        PlanRun.precheck_started_at < stale_deadline,
                    )
                    .order_by(PlanRun.id.asc())
                )
            ).scalars().all()
            await session.rollback()
        stats = {"precheck_requeued": 0, "precheck_failed": 0, "errors": 0}
        for run_id in run_ids:
            try:
                outcome = await self._reclaim_one_stale_precheck(
                    int(run_id), stale_deadline=stale_deadline, now=now
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "v2_admission_pump_reclaim_candidate_failed plan_run=%d", run_id
                )
                stats["errors"] += 1
                continue
            if outcome == "requeued":
                stats["precheck_requeued"] += 1
            elif outcome == "failed":
                stats["precheck_failed"] += 1
        return stats

    async def tick_once(self, *, now: Optional[datetime] = None) -> dict[str, int]:
        """执行一轮 V2 准入推进；单轮/单条异常严格隔离，返回本轮统计。"""
        now_dt = _as_utc_optional(now) if now is not None else _as_utc_optional(
            self._now_provider()
        )
        assert now_dt is not None
        stats: dict[str, int] = {
            "precheck_requeued": 0,
            "precheck_failed": 0,
            "claimed": 0,
            "admitted": 0,
            "requeued": 0,
            "fatal": 0,
            "skipped": 0,
            "errors": 0,
        }
        errors = 0
        error_code: Optional[str] = None
        try:
            try:
                reclaim_stats = await self._reclaim_stale_prechecks(now_dt)
                stats["precheck_requeued"] += int(reclaim_stats.get("precheck_requeued") or 0)
                stats["precheck_failed"] += int(reclaim_stats.get("precheck_failed") or 0)
                reclaim_errors = int(reclaim_stats.get("errors") or 0)
                if reclaim_errors:
                    errors += reclaim_errors
                    error_code = "precheck_reclaim_error"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors += 1
                error_code = f"precheck_reclaim_failed:{type(exc).__name__}"
                logger.exception("v2_admission_pump_reclaim_failed")

            bus = self._resolve_bus()
            if bus is None:
                logger.debug("v2_admission_pump_skip_no_nats_bus")
                try:
                    self.queued_depth = await self._count_queued()
                except Exception:
                    logger.debug("v2_admission_pump_depth_failed", exc_info=True)
                return stats

            claimed: list[tuple[int, str]] = []
            try:
                claimed = await self._claim_queued_runs(now=now_dt, limit=self.batch_size)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors += 1
                error_code = f"claim_failed:{type(exc).__name__}"
                logger.exception("v2_admission_pump_claim_failed")
            stats["claimed"] = len(claimed)

            for run_id, attempt_id in sorted(claimed):
                try:
                    result = await admit_plan_run_v2(
                        run_id,
                        attempt_id,
                        bus=bus,
                        session_factory=self._session_factory,
                        wall_budget_seconds=self.wall_budget_seconds,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    errors += 1
                    error_code = f"admission_error:{type(exc).__name__}"
                    logger.exception(
                        "v2_admission_pump_admission_failed plan_run=%d", run_id
                    )
                    continue
                outcome = str((result or {}).get("outcome") or "unknown")
                if outcome == "admitted":
                    stats["admitted"] += 1
                elif outcome == "requeued":
                    stats["requeued"] += 1
                elif outcome == "fatal":
                    stats["fatal"] += 1
                    reason = str((result or {}).get("reason") or "admission_fatal")
                    if error_code is None:
                        error_code = reason
                else:
                    stats["skipped"] += 1

            stats["errors"] = errors
            try:
                self.queued_depth = await self._count_queued()
            except Exception:
                logger.debug("v2_admission_pump_depth_failed", exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            errors += 1
            error_code = f"tick_failed:{type(exc).__name__}"
            logger.exception("v2_admission_pump_tick_failed")
            stats["errors"] = errors
        finally:
            self.last_tick_at = datetime.now(timezone.utc).isoformat()
            if errors > 0:
                self.consecutive_failures += 1
                self.last_error_code = error_code or "tick_error"
            else:
                self.consecutive_failures = 0
                self.last_error_code = error_code
            self.last_stats = dict(stats)
        return stats


_v2_admission_pump: Optional[V2AdmissionPump] = None


def get_v2_admission_pump() -> Optional[V2AdmissionPump]:
    return _v2_admission_pump


def get_v2_admission_pump_status() -> dict[str, Any]:
    pump = _v2_admission_pump
    return {
        "running": bool(pump is not None and pump.is_running),
        "last_tick_at": pump.last_tick_at if pump is not None else None,
        "queued_depth": int(pump.queued_depth) if pump is not None else 0,
        "consecutive_failures": int(pump.consecutive_failures) if pump is not None else 0,
        "last_error_code": pump.last_error_code if pump is not None else None,
    }


async def start_v2_admission_pump(
    *,
    session_factory: Optional[Callable[[], Any]] = None,
    bus: Optional[NatsBus] = None,
    interval_seconds: Optional[float] = None,
    batch_size: Optional[int] = None,
) -> V2AdmissionPump:
    global _v2_admission_pump
    pump = _v2_admission_pump
    if pump is None:
        kwargs: dict[str, Any] = {}
        if session_factory is not None:
            kwargs["session_factory"] = session_factory
        if bus is not None:
            kwargs["bus"] = bus
        if interval_seconds is not None:
            kwargs["interval_seconds"] = interval_seconds
        if batch_size is not None:
            kwargs["batch_size"] = batch_size
        pump = V2AdmissionPump(**kwargs)
        _v2_admission_pump = pump
    await pump.start()
    logger.info(
        "v2_admission_pump_started interval_seconds=%s batch_size=%s",
        pump.interval_seconds,
        pump.batch_size,
    )
    return pump


async def stop_v2_admission_pump() -> None:
    global _v2_admission_pump
    pump = _v2_admission_pump
    _v2_admission_pump = None
    if pump is None:
        return
    await pump.stop()
    logger.info("v2_admission_pump_stopped")


def reset_v2_admission_pump_for_tests() -> None:
    global _v2_admission_pump
    _v2_admission_pump = None
