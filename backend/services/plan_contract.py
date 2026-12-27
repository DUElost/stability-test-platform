"""Specialty soft-contract warnings & stateless draft prestep synthesis (ADR-0072 D3).

Strictly non-blocking and read-only:
- ``evaluate_plan_contract_warnings`` emits read-only ``contract_warnings``
  for Plans whose specialty declares ``requires_standard_presteps=True``; it
  NEVER blocks create/update/append-chain-tail/dispatch.
- ``synthesize_standard_presteps_draft`` performs zero DB writes: it fills
  missing standard init presteps, upgrades outdated ones to the highest active
  version in ``script`` (falling back to ``recommended_min_version``), preserves
  user custom params & core steps, places ``log_prepare`` after any log-cleanup
  init steps (``clean_env`` / ``monkey_setup`` / ``gpu_setup``), skips
  ``flash`` / ``ops`` / unknown specialties verbatim, and is idempotent.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.agent.contracts.specialty_registry import (
    LOG_CLEANUP_INIT_SCRIPTS,
    StandardPrestepSpec,
    get_specialty_spec,
    parse_semver_tuple,
)
from backend.models.script import Script as ScriptModel

# V2 无前端触发系统锚点 Plan 标识（#4683 H3）：置于纯叶子模块，供 plans / schedules /
# ai_assistant / trigger_v2 共享，不引入任何服务间环依赖（保 .importlinter C1–C5）。
V2_TRIGGER_ANCHOR_CREATED_BY = "system:v2_trigger_anchor"


def is_v2_trigger_anchor_plan(plan: Any) -> bool:
    """判断给定 Plan 对象或映射是否为系统 V2 触发锚点 Plan（#4683 H3）。"""
    if plan is None:
        return False
    if isinstance(plan, Mapping):
        created_by = plan.get("created_by")
    else:
        created_by = getattr(plan, "created_by", None)
    return created_by == V2_TRIGGER_ANCHOR_CREATED_BY


def _step_attr(step: Any, name: str, default: Any = None) -> Any:
    if isinstance(step, Mapping):
        return step.get(name, default)
    return getattr(step, name, default)


def _step_to_dict(step: Any) -> dict[str, Any]:
    if isinstance(step, Mapping):
        data = dict(step)
    elif hasattr(step, "model_dump"):
        data = step.model_dump()
    else:
        data = {
            "step_key": getattr(step, "step_key", ""),
            "script_name": getattr(step, "script_name", ""),
            "script_version": getattr(step, "script_version", ""),
            "stage": getattr(step, "stage", "init"),
            "sort_order": getattr(step, "sort_order", 0),
            "timeout_seconds": getattr(step, "timeout_seconds", None),
            "stall_seconds": getattr(step, "stall_seconds", None),
            "params": getattr(step, "params", None),
            "retry": getattr(step, "retry", 0),
            "enabled": getattr(step, "enabled", True),
            "atomic_group": getattr(step, "atomic_group", None),
            "skip_satisfies_delivery": bool(
                getattr(step, "skip_satisfies_delivery", False)
            ),
        }
    if isinstance(data.get("params"), dict):
        data["params"] = deepcopy(data["params"])
    return data


def _version_lt(current: Optional[str], target: str) -> bool:
    cur_t = parse_semver_tuple(current)
    tgt_t = parse_semver_tuple(target)
    if cur_t is None or tgt_t is None:
        return False
    return cur_t < tgt_t


def _pick_higher_version(a: str, b: str) -> str:
    ta = parse_semver_tuple(a)
    tb = parse_semver_tuple(b)
    if ta is None and tb is None:
        return a
    if ta is None:
        return b
    if tb is None:
        return a
    return b if tb > ta else a


def resolve_active_prestep_versions(
    db: Session,
    presteps: Sequence[StandardPrestepSpec],
) -> dict[str, str]:
    """Read-only lookup of the highest active version for each standard prestep."""
    names = [p.script_name for p in presteps]
    recommended = {p.script_name: p.recommended_min_version for p in presteps}
    if not names:
        return {}

    rows = db.execute(
        select(ScriptModel.name, ScriptModel.version).where(
            ScriptModel.name.in_(names),
            ScriptModel.is_active.is_(True),
        )
    ).all()

    best: dict[str, str] = {}
    for name, version in rows:
        if not version:
            continue
        if name not in best:
            best[name] = version
        else:
            best[name] = _pick_higher_version(best[name], version)

    resolved: dict[str, str] = {}
    for name, min_ver in recommended.items():
        if name in best:
            resolved[name] = _pick_higher_version(min_ver, best[name])
        else:
            resolved[name] = min_ver
    return resolved


def evaluate_plan_contract_warnings(
    specialty_key: Optional[str],
    steps: Sequence[Any],
    *,
    target_versions: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """Compute non-blocking ADR-0072 D3.2 soft contract warnings for a Plan."""
    spec = get_specialty_spec(specialty_key)
    if spec is None or not spec.requires_standard_presteps:
        return []

    init_steps = sorted(
        (
            (idx, st)
            for idx, st in enumerate(steps)
            if str(_step_attr(st, "stage") or "").strip().lower() == "init"
            and _step_attr(st, "enabled", True) is not False
        ),
        key=lambda pair: (int(_step_attr(pair[1], "sort_order", 0) or 0), pair[0]),
    )
    enabled_init = [st for _, st in init_steps]

    warnings: list[dict[str, Any]] = []
    for prestep in spec.standard_presteps:
        min_ver = (
            target_versions.get(prestep.script_name, prestep.recommended_min_version)
            if target_versions
            else prestep.recommended_min_version
        )
        matches = [
            st
            for st in enabled_init
            if str(_step_attr(st, "script_name") or "").strip() == prestep.script_name
        ]
        if not matches:
            warnings.append({
                "code": "missing_standard_prestep",
                "severity": "warning",
                "script_name": prestep.script_name,
                "stage": prestep.stage,
                "current_version": None,
                "recommended_min_version": min_ver,
                "message": (
                    f"稳定性专项「{spec.display_name}」建议在 init 阶段配置标准前置步骤 "
                    f"{prestep.script_name}（推荐 >= {min_ver}）"
                ),
            })
            continue

        best_ver = str(_step_attr(matches[0], "script_version") or "").strip()
        for m in matches[1:]:
            cand = str(_step_attr(m, "script_version") or "").strip()
            best_ver = _pick_higher_version(best_ver, cand)
        if _version_lt(best_ver, min_ver):
            warnings.append({
                "code": "outdated_standard_prestep",
                "severity": "warning",
                "script_name": prestep.script_name,
                "stage": prestep.stage,
                "current_version": best_ver,
                "recommended_min_version": min_ver,
                "message": (
                    f"标准前置步骤 {prestep.script_name}@{best_ver} 低于推荐版本 "
                    f"{min_ver}"
                ),
            })

    # Ordering soft check: log_prepare should run after log-clearing init steps.
    cleanup_indices = [
        i
        for i, st in enumerate(enabled_init)
        if str(_step_attr(st, "script_name") or "").strip() in LOG_CLEANUP_INIT_SCRIPTS
    ]
    log_prepare_indices = [
        i
        for i, st in enumerate(enabled_init)
        if str(_step_attr(st, "script_name") or "").strip() == "log_prepare"
    ]
    if cleanup_indices and log_prepare_indices:
        last_cleanup_idx = max(cleanup_indices)
        first_log_idx = min(log_prepare_indices)
        if first_log_idx < last_cleanup_idx:
            warnings.append({
                "code": "standard_prestep_order",
                "severity": "warning",
                "script_name": "log_prepare",
                "stage": "init",
                "current_version": None,
                "recommended_min_version": None,
                "message": (
                    "建议将 log_prepare 排布在 clean_env / 日志清理步骤之后，"
                    "避免日志开启后被后续清理步骤清除"
                ),
            })

    return warnings


def _unique_step_key(base: str, used: set[str]) -> str:
    if base not in used:
        used.add(base)
        return base
    suffix = 1
    while f"{base}_{suffix}" in used:
        suffix += 1
    candidate = f"{base}_{suffix}"
    used.add(candidate)
    return candidate


def synthesize_standard_presteps_draft(
    db: Session,
    *,
    specialty_key: Optional[str],
    steps: Sequence[Any],
) -> dict[str, Any]:
    """Stateless draft prestep synthesis (ADR-0072 D3.3): zero DB writes."""
    raw_dicts = [_step_to_dict(s) for s in steps]
    spec = get_specialty_spec(specialty_key)
    if spec is None or not spec.requires_standard_presteps:
        return {
            "specialty_key": specialty_key,
            "applied": False,
            "changed": False,
            "steps": raw_dicts,
            "changes": [],
            "contract_warnings": [],
        }

    target_versions = resolve_active_prestep_versions(db, spec.standard_presteps)

    init_indexed = [
        (idx, deepcopy(st))
        for idx, st in enumerate(raw_dicts)
        if str(st.get("stage") or "").strip().lower() == "init"
    ]
    init_indexed.sort(key=lambda pair: (int(pair[1].get("sort_order") or 0), pair[0]))
    init_steps = [st for _, st in init_indexed]
    other_steps = [
        deepcopy(st)
        for st in raw_dicts
        if str(st.get("stage") or "").strip().lower() != "init"
    ]

    used_keys = {str(st.get("step_key") or "") for st in raw_dicts if st.get("step_key")}
    changes: list[dict[str, Any]] = []

    pre_cleanup_specs = [p for p in spec.standard_presteps if p.script_name != "log_prepare"]
    log_prepare_spec = next(
        (p for p in spec.standard_presteps if p.script_name == "log_prepare"),
        None,
    )

    # 1. Ensure pre-cleanup standard presteps (check_device, sync_device_time, unisoc_sysdump_config).
    anchor_idx = 0
    for prestep in pre_cleanup_specs:
        target_ver = target_versions[prestep.script_name]
        existing_idx = next(
            (
                i
                for i, st in enumerate(init_steps)
                if st.get("script_name") == prestep.script_name
                and st.get("enabled", True) is not False
            ),
            None,
        )
        if existing_idx is None:
            disabled_idx = next(
                (
                    i
                    for i, st in enumerate(init_steps)
                    if st.get("script_name") == prestep.script_name
                ),
                None,
            )
            if disabled_idx is not None:
                st = init_steps[disabled_idx]
                st["enabled"] = True
                prev_ver = str(st.get("script_version") or "").strip()
                changes.append({
                    "action": "enabled",
                    "script_name": prestep.script_name,
                    "step_key": st["step_key"],
                    "from_version": prev_ver or None,
                    "to_version": prev_ver or None,
                    "reason": f"启用已禁用的标准前置步骤 {prestep.script_name}",
                })
                if _version_lt(prev_ver, target_ver):
                    st["script_version"] = target_ver
                    changes.append({
                        "action": "upgraded",
                        "script_name": prestep.script_name,
                        "step_key": st["step_key"],
                        "from_version": prev_ver,
                        "to_version": target_ver,
                        "reason": f"升级标准前置步骤至控制面推荐版本 {target_ver}",
                    })
                anchor_idx = max(anchor_idx, disabled_idx + 1)
            else:
                new_key = _unique_step_key(prestep.script_name, used_keys)
                new_step: dict[str, Any] = {
                    "step_key": new_key,
                    "script_name": prestep.script_name,
                    "script_version": target_ver,
                    "stage": prestep.stage,
                    "sort_order": 0,
                    "timeout_seconds": prestep.default_timeout_seconds,
                    "stall_seconds": None,
                    "params": dict(prestep.default_params),
                    "retry": prestep.default_retry,
                    "enabled": True,
                    "atomic_group": None,
                    "skip_satisfies_delivery": False,
                }
                init_steps.insert(anchor_idx, new_step)
                anchor_idx += 1
                changes.append({
                    "action": "added",
                    "script_name": prestep.script_name,
                    "step_key": new_key,
                    "from_version": None,
                    "to_version": target_ver,
                    "reason": f"补齐缺失的标准前置步骤 {prestep.script_name}@{target_ver}",
                })
        else:
            st = init_steps[existing_idx]
            prev_ver = str(st.get("script_version") or "").strip()
            if _version_lt(prev_ver, target_ver):
                st["script_version"] = target_ver
                changes.append({
                    "action": "upgraded",
                    "script_name": prestep.script_name,
                    "step_key": st["step_key"],
                    "from_version": prev_ver,
                    "to_version": target_ver,
                    "reason": f"升级标准前置步骤至控制面推荐版本 {target_ver}",
                })
            anchor_idx = max(anchor_idx, existing_idx + 1)

    # 2. Ensure log_prepare and enforce ordering after clean_env / monkey_setup / gpu_setup.
    if log_prepare_spec is not None:
        target_ver = target_versions["log_prepare"]
        pre_cleanup_names = {p.script_name for p in pre_cleanup_specs}

        def _min_log_prepare_insert_pos(steps_list: list[dict[str, Any]]) -> int:
            after_idx = -1
            for i, st in enumerate(steps_list):
                if st.get("enabled", True) is False:
                    continue
                sname = str(st.get("script_name") or "").strip()
                if sname in pre_cleanup_names or sname in LOG_CLEANUP_INIT_SCRIPTS:
                    after_idx = max(after_idx, i)
            return after_idx + 1

        existing_idx = next(
            (
                i
                for i, st in enumerate(init_steps)
                if st.get("script_name") == "log_prepare"
                and st.get("enabled", True) is not False
            ),
            None,
        )
        if existing_idx is None:
            disabled_idx = next(
                (
                    i
                    for i, st in enumerate(init_steps)
                    if st.get("script_name") == "log_prepare"
                ),
                None,
            )
            if disabled_idx is not None:
                st = init_steps[disabled_idx]
                st["enabled"] = True
                prev_ver = str(st.get("script_version") or "").strip()
                changes.append({
                    "action": "enabled",
                    "script_name": "log_prepare",
                    "step_key": st["step_key"],
                    "from_version": prev_ver or None,
                    "to_version": prev_ver or None,
                    "reason": "启用已禁用的标准前置步骤 log_prepare",
                })
                existing_idx = disabled_idx
            else:
                insert_pos = _min_log_prepare_insert_pos(init_steps)
                new_key = _unique_step_key("log_prepare", used_keys)
                new_step = {
                    "step_key": new_key,
                    "script_name": "log_prepare",
                    "script_version": target_ver,
                    "stage": log_prepare_spec.stage,
                    "sort_order": 0,
                    "timeout_seconds": log_prepare_spec.default_timeout_seconds,
                    "stall_seconds": None,
                    "params": dict(log_prepare_spec.default_params),
                    "retry": log_prepare_spec.default_retry,
                    "enabled": True,
                    "atomic_group": None,
                    "skip_satisfies_delivery": False,
                }
                init_steps.insert(insert_pos, new_step)
                changes.append({
                    "action": "added",
                    "script_name": "log_prepare",
                    "step_key": new_key,
                    "from_version": None,
                    "to_version": target_ver,
                    "reason": f"补齐缺失的标准前置步骤 log_prepare@{target_ver}",
                })

        if existing_idx is not None:
            st = init_steps[existing_idx]
            prev_ver = str(st.get("script_version") or "").strip()
            if _version_lt(prev_ver, target_ver):
                st["script_version"] = target_ver
                changes.append({
                    "action": "upgraded",
                    "script_name": "log_prepare",
                    "step_key": st["step_key"],
                    "from_version": prev_ver,
                    "to_version": target_ver,
                    "reason": f"升级标准前置步骤至控制面推荐版本 {target_ver}",
                })
            # Check ordering: must follow all enabled clean_env / monkey_setup / gpu_setup
            # and pre-cleanup standard presteps.
            required_after = [
                i
                for i, item in enumerate(init_steps)
                if item.get("enabled", True) is not False
                and str(item.get("script_name") or "").strip()
                in (LOG_CLEANUP_INIT_SCRIPTS | pre_cleanup_names)
            ]
            if required_after and existing_idx < max(required_after):
                moved = init_steps.pop(existing_idx)
                insert_pos = _min_log_prepare_insert_pos(init_steps)
                init_steps.insert(insert_pos, moved)
                changes.append({
                    "action": "reordered",
                    "script_name": "log_prepare",
                    "step_key": moved["step_key"],
                    "from_version": moved.get("script_version"),
                    "to_version": moved.get("script_version"),
                    "reason": "调整 log_prepare 至 clean_env / 日志清理步骤之后",
                })

    changed = bool(changes)
    if changed:
        for order_idx, st in enumerate(init_steps):
            st["sort_order"] = order_idx
        result_steps = init_steps + other_steps
    else:
        result_steps = raw_dicts

    remaining_warnings = evaluate_plan_contract_warnings(
        spec.key,
        result_steps,
        target_versions=target_versions,
    )
    return {
        "specialty_key": spec.key,
        "applied": True,
        "changed": changed,
        "steps": result_steps,
        "changes": changes,
        "contract_warnings": remaining_warnings,
    }
