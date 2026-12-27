"""刷机作业判据（#3892 / ADR-0063 D4 & D5；#4222）。

- ``is_vbus_flash_init`` / ``is_vbus_flash_lifecycle``：控制面（派发准入、认领）与
  vbus 刷机共用判据，严格要求 ``lifecycle.init[0]`` 是 ``script:flash_firmware`` 或
  ``script:flash_firmware_unisoc_bsl_vbus`` 且 ``trigger_mode == "vbus_cycle"``
  （ADR-0063 D4 / ADR-0080，不可放宽至 ``adb_reboot``）。
- ``deferred_flash_init_prefix_len``：Agent 侧 init 残留检查推迟判据（#4222），
  覆盖 ``[script:flash_firmware, ...]``、``[script:flash_preflight, script:flash_firmware, ...]``
  与 ``[script:flash_firmware_unisoc_bsl_vbus, ...]``（``vbus_cycle`` 或 ``adb_reboot`` /
  缺省），以及紧随刷机步骤之后的可选 ``script:oobe_skip``（避免刷后滞留 OOBE 触发
  ``shutdown,provisioning_shutdown_req`` 自动关机，与 ADR-0063 D3 第 6 条 ``vbus_cycle``
  刷后先跳 OOBE 再核验对齐）。
"""

from __future__ import annotations

from typing import Any

VBUS_FLASH_ACTION = "script:flash_firmware"
UNISOC_FLASH_ACTION = "script:flash_firmware_unisoc"
UNISOC_BSL_FLASH_ACTION = "script:flash_firmware_unisoc_bsl"
UNISOC_BSL_VBUS_FLASH_ACTION = "script:flash_firmware_unisoc_bsl_vbus"
VBUS_TRIGGER_MODE = "vbus_cycle"
FLASH_PREFLIGHT_ACTION = "script:flash_preflight"
OOBE_SKIP_ACTION = "script:oobe_skip"
ENSURE_ROOT_ACTION = "script:ensure_root"
CHECK_DEVICE_ACTION = "script:check_device"
ADB_FLASH_TRIGGER_MODE = "adb_reboot"
_DEFERRED_FLASH_TRIGGER_MODES = frozenset((VBUS_TRIGGER_MODE, ADB_FLASH_TRIGGER_MODE))

# ADR-0069 D2.2：共用主机刷机锁 /tmp/stp-flash-firmware.lock 的全部刷机动作集合。
FLASH_LANE_ACTIONS: frozenset[str] = frozenset((
    VBUS_FLASH_ACTION,
    UNISOC_FLASH_ACTION,
    UNISOC_BSL_FLASH_ACTION,
    UNISOC_BSL_VBUS_FLASH_ACTION,
))

# ADR-0069 D3.2：刷机步骤后允许连续持有同一通用 OperationScheduler permit 的后继动作集合。
FLASH_LANE_POST_ACTIONS: frozenset[str] = frozenset((
    OOBE_SKIP_ACTION,
    ENSURE_ROOT_ACTION,
    CHECK_DEVICE_ACTION,
))


def is_vbus_flash_init(init: Any) -> bool:
    """``init[0]`` 是否为 ``trigger_mode=vbus_cycle`` 的 vbus 刷机步骤。

    覆盖 MTK ``script:flash_firmware`` 与展锐 BSL VBUS 分支
    ``script:flash_firmware_unisoc_bsl_vbus``（两者都以显式 ``trigger_mode`` 判定）。
    """
    if not isinstance(init, list) or not init:
        return False
    first = init[0]
    if not isinstance(first, dict) or first.get("action") not in (
        VBUS_FLASH_ACTION, UNISOC_BSL_VBUS_FLASH_ACTION,
    ):
        return False
    params = first.get("params")
    return isinstance(params, dict) and params.get("trigger_mode") == VBUS_TRIGGER_MODE


def is_vbus_flash_lifecycle(lifecycle: Any) -> bool:
    """``lifecycle.init[0]`` 是否为 ``trigger_mode=vbus_cycle`` 的 flash_firmware 步骤。"""
    if not isinstance(lifecycle, dict):
        return False
    return is_vbus_flash_init(lifecycle.get("init"))


def is_deferred_flash_step(step: Any) -> bool:
    """步骤是否为可位于推迟残留检查前缀内的刷机、宿主预检或 OOBE 跳过步骤（#4222）。"""
    if not isinstance(step, dict) or step.get("enabled") is False:
        return False
    action = step.get("action")
    if action in (FLASH_PREFLIGHT_ACTION, OOBE_SKIP_ACTION):
        return True
    if action == UNISOC_BSL_VBUS_FLASH_ACTION:
        params = step.get("params")
        return isinstance(params, dict) and params.get("trigger_mode") == VBUS_TRIGGER_MODE
    if action != VBUS_FLASH_ACTION:
        return False
    params = step.get("params")
    if params is None:
        return True
    if not isinstance(params, dict):
        return False
    trigger_mode = params.get("trigger_mode")
    if trigger_mode is None or str(trigger_mode).strip() == "":
        return True
    return str(trigger_mode).strip().lower() in _DEFERRED_FLASH_TRIGGER_MODES


def deferred_flash_init_prefix_len(init: Any) -> int:
    """返回 ``lifecycle.init`` 中在 init 残留检查之前执行的刷机前缀长度（0=不推迟）。

    支持两种整机刷机前缀及紧随刷机后的可选 ``script:oobe_skip``（均不建立专项足迹，
    刷完新包并跳过 OOBE 后再执行残留回读，防止 OOBE 触发 ``provisioning_shutdown_req``）：
    - ``[script:flash_firmware, ...]`` → ``1``（若后接 ``script:oobe_skip`` → ``2``）；
    - ``[script:flash_preflight, script:flash_firmware, ...]`` → ``2``（若后接 ``script:oobe_skip`` → ``3``）。
    """
    if not isinstance(init, list) or not init:
        return 0
    first = init[0]
    if not isinstance(first, dict):
        return 0
    prefix = 0
    if first.get("action") in (VBUS_FLASH_ACTION, UNISOC_BSL_VBUS_FLASH_ACTION):
        prefix = 1 if is_deferred_flash_step(first) else 0
    elif (
        len(init) >= 2
        and first.get("action") == FLASH_PREFLIGHT_ACTION
        and isinstance(init[1], dict)
        and init[1].get("action") == VBUS_FLASH_ACTION
        and is_deferred_flash_step(init[1])
    ):
        prefix = 2
    if (
        prefix > 0
        and len(init) > prefix
        and isinstance(init[prefix], dict)
        and init[prefix].get("action") == OOBE_SKIP_ACTION
    ):
        prefix += 1
    return prefix


def is_flash_lane_step(step: Any) -> bool:
    """判断单个步骤是否为已启用的刷机通道核心步骤（ADR-0069 D2.2）。"""
    if not isinstance(step, dict) or step.get("enabled") is False:
        return False
    return step.get("action") in FLASH_LANE_ACTIONS


def is_flash_lane_init(init: Any) -> bool:
    """``lifecycle.init`` 是否包含至少一条已启用的刷机通道步骤（ADR-0069 D2.2）。

    扫描全部已启用步骤而非限定首前缀，以同时覆盖 MTK（``adb_reboot`` / ``vbus_cycle``）、
    展锐常规（``flash_preflight_unisoc -> check_device -> flash_firmware_unisoc``）与
    展锐 BSL（``check_device -> flash_firmware_unisoc_bsl``）模板。
    """
    if not isinstance(init, list) or not init:
        return False
    return any(is_flash_lane_step(step) for step in init)


def is_flash_lane_lifecycle(lifecycle: Any) -> bool:
    """``lifecycle`` 是否为刷机通道作业（ADR-0069 D2.2）。"""
    if not isinstance(lifecycle, dict):
        return False
    return is_flash_lane_init(lifecycle.get("init"))


def is_flash_lane_pipeline(pipeline_def: Any) -> bool:
    """作业 ``pipeline_def``（``{"lifecycle": ...}``）是否为刷机通道作业（ADR-0069 D2.2）。"""
    if not isinstance(pipeline_def, dict):
        return False
    return is_flash_lane_lifecycle(pipeline_def.get("lifecycle"))


def flash_lane_permit_hold_span(init: Any) -> tuple[int, int] | None:
    """返回 ``lifecycle.init`` 中应连续持有同一 ``OperationScheduler`` permit 的起止下标（含两端）。

    从首个已启用的刷机核心步骤（``FLASH_LANE_ACTIONS``）开始，连续向后覆盖已启用的
    刷后最小后继步骤（``FLASH_LANE_POST_ACTIONS``：``oobe_skip`` / ``ensure_root`` /
    ``check_device``），遇到首个非后继已启用步骤时截断；中间若穿插 ``enabled=False``
    的跳过步骤则继续向后检查，直到最后一个命中的已启用后继步骤（ADR-0069 D3.2）。
    非刷机通道作业返回 ``None``。
    """
    if not isinstance(init, list) or not init:
        return None
    start_idx: int | None = None
    for idx, step in enumerate(init):
        if is_flash_lane_step(step):
            start_idx = idx
            break
    if start_idx is None:
        return None

    end_idx = start_idx
    for idx in range(start_idx + 1, len(init)):
        step = init[idx]
        if not isinstance(step, dict):
            break
        if step.get("enabled") is False:
            continue
        if step.get("action") in FLASH_LANE_POST_ACTIONS:
            end_idx = idx
            continue
        break
    return (start_idx, end_idx)

