"""PlanRun 专项离线容忍策略与 Minimap 异常离线判定。

区分两类稳定性专项：
- **离线是测试过程一部分（``offline_expected=True``）**：
  - 开关机专项（``power-cycle`` / ``powercycle_*``）：设备反复重启；
  - Aging DDR 专项（``aging_ddr_*``）：展锐 DST 阶段处于无 USB 枚举的底层测试态；
  - 刷机专项（``flash_*`` / ``vbus_flash*``）：下载口/重启期间无 ADB。
  此类专项中，设备 ADB 离线属于正常测试过程，Minimap 不应将其标红为 fail。
- **长时间 ADB 离线即异常（``offline_expected=False``）**：
  - 休眠唤醒（``sleep``）、Monkey（``monkey``）、MTBF（``mtbf``）、GPU（``gpu``）等。
  此类专项若设备在 Host 在线时持续 ADB 离线达到阈值（默认 1800s / 30 分钟，
  优先读取快照 patrol 步骤中的 ``max_offline_seconds``），Minimap 应立即标红提示
  异常离线（fail），覆盖已在跑的存量 PlanRun（如锁定旧版巡检脚本的 7 天长稳任务）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional, Tuple

from backend.agent.contracts.specialty_registry import (
    DEFAULT_ABNORMAL_OFFLINE_SECONDS,
    OFFLINE_EXPECTED_SPECIALTY_KEYS,
    get_specialty_spec,
)
from backend.models.enums import JobStatus
from backend.services.plan_run_read_common import aware

# ADR-0072 D2.1：专项默认离线预期从共享注册表派生（覆盖 power-cycle / aging-ddr / flash），
# 同时保留任意专项标签下的脚本级离线回退与快照 patrol.max_offline_seconds 覆写优先级。
_OFFLINE_EXPECTED_SPECIALTIES = OFFLINE_EXPECTED_SPECIALTY_KEYS
_OFFLINE_EXPECTED_SCRIPTS = frozenset({
    "powercycle_setup",
    "powercycle_check",
    "powercycle_adb_patrol",
    "aging_ddr_setup",
    "aging_ddr_check",
})
_OFFLINE_EXPECTED_SCRIPT_PREFIXES = ("flash_", "vbus_flash")
_ADB_OFFLINE_LINK_STATUSES = frozenset({"offline", "adb_error"})


def _extract_step_script_name(step: Any) -> str:
    if not isinstance(step, dict):
        return ""
    name = step.get("script_name")
    if isinstance(name, str) and name.strip():
        return name.strip().lower()
    action = step.get("action")
    if isinstance(action, str) and action.startswith("script:"):
        return action.split(":", 1)[1].strip().lower()
    return ""


def _iter_snapshot_steps(plan_snapshot: Any) -> list[dict[str, Any]]:
    if not isinstance(plan_snapshot, dict):
        return []
    steps: list[dict[str, Any]] = []
    raw_steps = plan_snapshot.get("steps")
    if isinstance(raw_steps, list):
        steps.extend(s for s in raw_steps if isinstance(s, dict))
    # 兼容直接含 lifecycle.init / patrol.steps 的快照形态
    lifecycle = plan_snapshot.get("lifecycle")
    if isinstance(lifecycle, dict):
        for phase_key in ("init", "teardown"):
            phase_steps = lifecycle.get(phase_key)
            if isinstance(phase_steps, list):
                steps.extend(s for s in phase_steps if isinstance(s, dict))
        patrol = lifecycle.get("patrol")
        if isinstance(patrol, dict) and isinstance(patrol.get("steps"), list):
            steps.extend(s for s in patrol["steps"] if isinstance(s, dict))
    return steps


def extract_frozen_specialty_key(plan_snapshot: Any) -> Tuple[bool, Optional[str]]:
    """从 ``plan_snapshot`` 提取派发期冻结的 ``specialty_key``（ADR-0072 D2.2）。

    返回 ``(has_frozen_key, normalized_key_or_none)``：
    - ``has_frozen_key=True`` 且值为 ``None`` 表示该 Run 显式冻结为「未设专项」，
      调用方不得回退查询活表 ``Plan.specialty_id``；
    - 仅当 ``has_frozen_key=False``（历史快照缺失该键）时，才允许回退活表。
    """
    if isinstance(plan_snapshot, dict):
        plan_meta = plan_snapshot.get("plan")
        if isinstance(plan_meta, dict) and "specialty_key" in plan_meta:
            raw = plan_meta.get("specialty_key")
            val = "" if raw is None else str(raw).strip().lower()
            return True, (val or None)
        if "specialty_key" in plan_snapshot:
            raw = plan_snapshot.get("specialty_key")
            val = "" if raw is None else str(raw).strip().lower()
            return True, (val or None)
    return False, None


def resolve_run_offline_policy(
    plan_snapshot: Any,
    specialty_key: Optional[str] = None,
) -> Tuple[bool, int]:
    """根据 PlanRun 快照与专项键解析 ``(offline_expected, threshold_seconds)``。

    ADR-0072 D2.2：优先读取快照内冻结的 ``plan_snapshot["plan"]["specialty_key"]``
    （含显式冻结为 ``None`` 的情形，不得回退活表入参）；仅当历史快照缺失该键时
    才回退至调用方传入的活表 ``specialty_key``。
    """
    has_frozen_spec, frozen_spec = extract_frozen_specialty_key(plan_snapshot)
    if has_frozen_spec:
        spec = frozen_spec or ""
    else:
        spec = (specialty_key or "").strip().lower()

    if spec in _OFFLINE_EXPECTED_SPECIALTIES:
        return True, 0

    steps = _iter_snapshot_steps(plan_snapshot)
    explicit_threshold: Optional[int] = None
    for st in steps:
        sname = _extract_step_script_name(st)
        if not sname:
            continue
        if sname in _OFFLINE_EXPECTED_SCRIPTS or sname.startswith(_OFFLINE_EXPECTED_SCRIPT_PREFIXES):
            return True, 0
        stage = str(st.get("stage") or "").strip().lower()
        params = st.get("params")
        if isinstance(params, dict) and "max_offline_seconds" in params:
            if stage in ("", "patrol"):
                try:
                    explicit_threshold = max(0, int(str(params["max_offline_seconds"]).strip()))
                except (TypeError, ValueError):
                    pass

    spec_obj = get_specialty_spec(spec)
    default_threshold = (
        spec_obj.default_abnormal_offline_seconds
        if spec_obj is not None and not spec_obj.offline_expected
        else DEFAULT_ABNORMAL_OFFLINE_SECONDS
    )
    threshold = default_threshold if explicit_threshold is None else explicit_threshold
    return False, threshold


def is_prolonged_abnormal_offline(
    *,
    job_status: str,
    link_status: str,
    device_last_seen: Optional[datetime],
    now: datetime,
    offline_expected: bool,
    threshold_seconds: int = DEFAULT_ABNORMAL_OFFLINE_SECONDS,
) -> bool:
    """判断单个在跑 Job 是否命中「非预期长时间 ADB 离线异常」。

    仅当：
    1. 当前专项不以离线为正常过程（``not offline_expected``）且阈值 > 0；
    2. Job 仍处于 ``RUNNING``；
    3. 设备链路为 ``offline`` 或 ``adb_error``（Host 离线归宿主故障，不混为设备 fail）；
    4. ``device_last_seen`` 非空且距 ``now`` 已达到 ``threshold_seconds``。
    """
    if offline_expected or threshold_seconds <= 0:
        return False
    if job_status != JobStatus.RUNNING.value:
        return False
    if link_status not in _ADB_OFFLINE_LINK_STATUSES:
        return False
    last_seen = aware(device_last_seen)
    if last_seen is None:
        return False
    elapsed = (aware(now) - last_seen).total_seconds()
    return elapsed >= threshold_seconds
