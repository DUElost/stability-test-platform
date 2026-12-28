"""vbus 刷机作业的准入判定（#3892 / ADR-0063 D4）。

关机设备一律是 ``OFFLINE``（心跳超时，``heartbeat.py``），派发准入与 Agent 认领都会
把它挡掉。ADR-0063 D4 只为一种作业放行 ``device_offline``：``lifecycle.init`` 的第一个
步骤是 ``script:flash_firmware`` 且参数 ``trigger_mode == "vbus_cycle"``——这类作业
本来就是要在设备没有 ADB 时用 USB 切电把它拉进 BROM。

派发侧（Plan 快照）与认领侧（作业 ``pipeline_def``）都经 :func:`is_vbus_flash_lifecycle`
判定，避免两处判据漂移。判据本体在 ``backend/agent/contracts/vbus_flash.py``，
Agent host 的 init 残留检查推迟（D5 第 3 条）也用它。
其它拒绝理由（退役、欠账、租约、主机离线等）不受影响。
"""

from __future__ import annotations

import json
from typing import Any

from backend.agent.contracts.vbus_flash import (
    is_flash_lane_lifecycle,
    is_flash_lane_pipeline,
    is_vbus_flash_init,
    is_vbus_flash_lifecycle,
)
from backend.core.settings.scheduler import get_scheduler_settings
from backend.services.plan_dispatcher_core import (
    PlanDispatchError,
    build_lifecycle_from_snapshot,
)

__all__ = [
    "flash_lane_concurrency",
    "is_flash_lane_lifecycle",
    "is_flash_lane_pipeline",
    "is_vbus_flash_lifecycle",
    "is_vbus_flash_pipeline",
    "is_vbus_flash_plan_steps",
    "is_vbus_flash_snapshot",
]

_V2_FLASH_STAGE_NAMES = frozenset({"FLASH", "WORKFLOW_STAGE_FLASH"})


def _is_v2_workflow(obj: dict[str, Any]) -> bool:
    version = obj.get("workflow_version")
    return not isinstance(version, bool) and version == 2


def _is_v2_flash_stage(step: dict[str, Any]) -> bool:
    raw = step.get("stage")
    if raw is None:
        raw = step.get("v2_stage")
    if raw is None:
        raw = step.get("workflow_stage")
    if isinstance(raw, bool):
        return False
    if isinstance(raw, int):
        return raw == 1  # WORKFLOW_STAGE_FLASH
    if isinstance(raw, str):
        return raw.strip().upper() in _V2_FLASH_STAGE_NAMES
    return False


def _normalize_v2_step_action(step: dict[str, Any]) -> str:
    raw_action = step.get("action")
    if isinstance(raw_action, str) and raw_action.strip():
        return raw_action.strip()
    script_name = step.get("script_name")
    if isinstance(script_name, str) and script_name.strip():
        return f"script:{script_name.strip()}"
    action_name = step.get("action_name")
    if isinstance(action_name, str) and action_name.strip():
        name = action_name.strip()
        if ":" in name:
            return name
        kind = step.get("action_kind")
        if (
            (not isinstance(kind, bool) and kind == 1)
            or (
                isinstance(kind, str)
                and kind.strip().upper() in ("BUILTIN", "ACTION_KIND_BUILTIN")
            )
        ):
            return f"builtin:{name}"
        return f"script:{name}"
    return ""


def _extract_v2_step_params(step: dict[str, Any]) -> Any:
    if "params" in step:
        return step.get("params")
    raw_json = step.get("params_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            return parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError):
            return None
    return None


def _v2_step_sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int]:
    idx, step = pair
    raw_order = step.get("sort_order")
    if isinstance(raw_order, bool) or raw_order is None:
        return (0, idx)
    try:
        return (int(raw_order), idx)
    except (TypeError, ValueError):
        return (0, idx)


def _is_v2_vbus_flash_steps(v2_steps: Any) -> bool:
    """兼容 ``workflow_version == 2`` 的 Stage 1（FLASH）vbus 刷机判定（#4683）。"""
    if not isinstance(v2_steps, list) or not v2_steps:
        return False
    stage1_indexed = [
        (idx, step)
        for idx, step in enumerate(v2_steps)
        if isinstance(step, dict)
        and step.get("enabled") is not False
        and _is_v2_flash_stage(step)
    ]
    if not stage1_indexed:
        return False
    stage1_indexed.sort(key=_v2_step_sort_key)
    init_like = [
        {
            "action": _normalize_v2_step_action(step),
            "params": _extract_v2_step_params(step),
        }
        for _, step in stage1_indexed
    ]
    return is_vbus_flash_init(init_like)


def flash_lane_concurrency() -> int:
    """同主机刷机流水线并发通道上限 K（ADR-0069 D1/D2.3；首期默认 1）。"""
    return max(1, int(get_scheduler_settings().stp_flash_lane_concurrency))


def is_vbus_flash_pipeline(pipeline_def: Any) -> bool:
    """作业 ``pipeline_def``（V1 ``{"lifecycle": ...}`` 或 V2 ``v2_steps``）是否为 vbus 刷机作业。"""
    if not isinstance(pipeline_def, dict):
        return False
    if _is_v2_workflow(pipeline_def):
        return _is_v2_vbus_flash_steps(pipeline_def.get("v2_steps"))
    return is_vbus_flash_lifecycle(pipeline_def.get("lifecycle"))


def is_vbus_flash_snapshot(plan_snapshot: Any) -> bool:
    """PlanRun 快照是否为 vbus 刷机计划；快照不可物化时按否处理（不放行）。"""
    if not isinstance(plan_snapshot, dict):
        return False
    if _is_v2_workflow(plan_snapshot):
        return _is_v2_vbus_flash_steps(plan_snapshot.get("v2_steps"))
    try:
        lifecycle = build_lifecycle_from_snapshot(plan_snapshot)
    except (PlanDispatchError, TypeError, ValueError, AttributeError):
        return False
    return is_vbus_flash_lifecycle(lifecycle)


def is_vbus_flash_plan_steps(steps: Any) -> bool:
    """当前 Plan 步骤是否构成 vbus 刷机作业（#3918 / ADR-0063 D7 第 5 条，派发页提示用）。

    按派发同口径取已启用的 init 步骤（``(stage, sort_order)`` 排序），再交给同一判定函数。
    只读步骤自身的 ``params``：``trigger_mode`` 由 Plan 显式选择（D6 第 2 条），不来自脚本缺省。
    派发准入仍以冻结快照为准，本函数不参与准入。
    """
    init = []
    for step in sorted(steps or [], key=lambda s: (getattr(s, "stage", ""), getattr(s, "sort_order", 0))):
        if getattr(step, "enabled", True) is False or getattr(step, "stage", None) != "init":
            continue
        init.append({"action": f"script:{getattr(step, 'script_name', '')}",
                     "params": getattr(step, "params", None)})
    return is_vbus_flash_lifecycle({"init": init})
