"""PlanRun 专项离线容忍策略单元测试（区分 Aging DDR/开关机 vs 休眠/Monkey）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from backend.models.enums import JobStatus
from backend.services.plan_run_offline_policy import (
    DEFAULT_ABNORMAL_OFFLINE_SECONDS,
    is_prolonged_abnormal_offline,
    resolve_run_offline_policy,
)


def test_resolve_policy_distinguishes_offline_expected_vs_abnormal_specialties():
    # 休眠唤醒：非预期离线，默认 1800s
    sleep_snap = {
        "plan": {"specialty_key": "sleep"},
        "steps": [{"stage": "patrol", "script_name": "sleep_check", "params": {}}],
    }
    assert resolve_run_offline_policy(sleep_snap) == (False, DEFAULT_ABNORMAL_OFFLINE_SECONDS)

    # Monkey：非预期离线，支持快照覆盖 max_offline_seconds
    monkey_snap = {
        "plan": {"specialty_key": "monkey"},
        "steps": [{"stage": "patrol", "script_name": "monkey_check", "params": {"max_offline_seconds": 900}}],
    }
    assert resolve_run_offline_policy(monkey_snap) == (False, 900)

    # 显式 max_offline_seconds=0 关闭
    disabled_snap = {
        "plan": {"specialty_key": "sleep"},
        "steps": [{"stage": "patrol", "script_name": "sleep_check", "params": {"max_offline_seconds": 0}}],
    }
    assert resolve_run_offline_policy(disabled_snap) == (False, 0)

    # 开关机专项：离线属于正常测试过程
    pc_snap = {
        "plan": {"specialty_key": "power-cycle"},
        "steps": [{"stage": "patrol", "script_name": "powercycle_check", "params": {}}],
    }
    assert resolve_run_offline_policy(pc_snap) == (True, 0)

    # Aging DDR（specialty_key=ops 但含 aging_ddr_check）：离线属于正常测试过程
    aging_snap = {
        "plan": {"specialty_key": "ops"},
        "steps": [{"stage": "patrol", "script_name": "aging_ddr_check", "params": {"max_offline_seconds": 14400}}],
    }
    assert resolve_run_offline_policy(aging_snap) == (True, 0)

    # 刷机专项：离线属于正常过程
    flash_snap = {
        "plan": {"specialty_key": "ops"},
        "steps": [{"stage": "init", "script_name": "flash_firmware_unisoc_bsl", "params": {}}],
    }
    assert resolve_run_offline_policy(flash_snap) == (True, 0)


def test_adr0072_offline_policy_registry_fallbacks_and_snapshot_precedence():
    # ADR-0072 D2.1 / §5.4：aging-ddr 与 flash 默认 (True, 0)，即便不含特定脚本名
    assert resolve_run_offline_policy({"plan": {"specialty_key": "aging-ddr"}, "steps": []}) == (True, 0)
    assert resolve_run_offline_policy({"plan": {"specialty_key": "flash"}, "steps": []}) == (True, 0)
    assert resolve_run_offline_policy({"plan": {"specialty_key": "power-cycle"}, "steps": []}) == (True, 0)

    # 非预期离线专项默认 (False, 1800)
    for sp in ("monkey", "mtbf", "sleep", "gpu", "ops"):
        assert resolve_run_offline_policy({"plan": {"specialty_key": sp}, "steps": []}) == (
            False,
            DEFAULT_ABNORMAL_OFFLINE_SECONDS,
        )

    # 任意标签下脚本级离线回退：monkey 夹带 flash_firmware 仍返回 (True, 0)
    monkey_with_flash = {
        "plan": {"specialty_key": "monkey"},
        "steps": [
            {"stage": "init", "script_name": "flash_firmware", "params": {}},
            {"stage": "patrol", "script_name": "monkey_check", "params": {"max_offline_seconds": 1800}},
        ],
    }
    assert resolve_run_offline_policy(monkey_with_flash) == (True, 0)

    # 显式 max_offline_seconds=0 与自定义值均不被 1800 覆盖
    zero_override = {
        "plan": {"specialty_key": "monkey"},
        "steps": [{"stage": "patrol", "script_name": "monkey_check", "params": {"max_offline_seconds": 0}}],
    }
    assert resolve_run_offline_policy(zero_override) == (False, 0)

    custom_override = {
        "plan": {"specialty_key": "gpu"},
        "steps": [{"stage": "patrol", "script_name": "gpu_check", "params": {"max_offline_seconds": 600}}],
    }
    assert resolve_run_offline_policy(custom_override) == (False, 600)

    # ADR-0072 D2.2：快照冻结的 plan.specialty_key 优先于活表传入参数（防止改 Plan 专项后历史 Run 漂移）
    frozen_aging_snap = {
        "plan": {"specialty_key": "aging-ddr"},
        "steps": [{"stage": "patrol", "script_name": "custom_check", "params": {}}],
    }
    assert resolve_run_offline_policy(frozen_aging_snap, specialty_key="monkey") == (True, 0)

    # 显式冻结 plan.specialty_key=None 时不得回退至活表 specialty_key（W1-U2 第 1 轮复核反例）
    frozen_none_snap = {
        "plan": {"id": 1, "specialty_key": None},
        "steps": [{"stage": "patrol", "script_name": "custom_check", "params": {}}],
    }
    assert resolve_run_offline_policy(frozen_none_snap, specialty_key="aging-ddr") == (
        False,
        DEFAULT_ABNORMAL_OFFLINE_SECONDS,
    )
    # 顶层显式 specialty_key=None 同样不回退活表
    frozen_top_none_snap = {
        "specialty_key": None,
        "steps": [{"stage": "patrol", "script_name": "custom_check", "params": {}}],
    }
    assert resolve_run_offline_policy(frozen_top_none_snap, specialty_key="flash") == (
        False,
        DEFAULT_ABNORMAL_OFFLINE_SECONDS,
    )
    # 显式冻结 None 但步骤含 flash_firmware 时，脚本级兜底仍生效
    frozen_none_with_flash = {
        "plan": {"id": 2, "specialty_key": None},
        "steps": [{"stage": "init", "script_name": "flash_firmware", "params": {}}],
    }
    assert resolve_run_offline_policy(frozen_none_with_flash, specialty_key="monkey") == (
        True,
        0,
    )

    # 历史快照缺失 plan.specialty_key 时仍沿既有回退链使用入参 specialty_key
    legacy_snap = {
        "plan": {"id": 99, "name": "legacy"},
        "steps": [{"stage": "patrol", "script_name": "custom_check", "params": {}}],
    }
    assert resolve_run_offline_policy(legacy_snap, specialty_key="power-cycle") == (True, 0)
    assert resolve_run_offline_policy(legacy_snap, specialty_key="sleep") == (
        False,
        DEFAULT_ABNORMAL_OFFLINE_SECONDS,
    )


def test_is_prolonged_abnormal_offline_boundaries():
    now = datetime(2026, 11, 28, 10, 30, 0, tzinfo=timezone.utc)

    # 休眠/Monkey 离线 30 分钟 → 命中异常离线
    assert (
        is_prolonged_abnormal_offline(
            job_status=JobStatus.RUNNING.value,
            link_status="adb_error",
            device_last_seen=now - timedelta(seconds=1800),
            now=now,
            offline_expected=False,
            threshold_seconds=1800,
        )
        is True
    )
    assert (
        is_prolonged_abnormal_offline(
            job_status=JobStatus.RUNNING.value,
            link_status="offline",
            device_last_seen=now - timedelta(hours=10),
            now=now,
            offline_expected=False,
            threshold_seconds=1800,
        )
        is True
    )

    # 不足 30 分钟 → 不误报
    assert (
        is_prolonged_abnormal_offline(
            job_status=JobStatus.RUNNING.value,
            link_status="adb_error",
            device_last_seen=now - timedelta(seconds=1799),
            now=now,
            offline_expected=False,
            threshold_seconds=1800,
        )
        is False
    )

    # Aging DDR / 开关机（offline_expected=True）即使离线 40h 也不标 fail
    assert (
        is_prolonged_abnormal_offline(
            job_status=JobStatus.RUNNING.value,
            link_status="adb_error",
            device_last_seen=now - timedelta(hours=40),
            now=now,
            offline_expected=True,
            threshold_seconds=0,
        )
        is False
    )

    # Host 离线不误判为设备离线 fail
    assert (
        is_prolonged_abnormal_offline(
            job_status=JobStatus.RUNNING.value,
            link_status="host_offline",
            device_last_seen=now - timedelta(hours=10),
            now=now,
            offline_expected=False,
            threshold_seconds=1800,
        )
        is False
    )

    # 已终态 Job 不重复标异常离线
    assert (
        is_prolonged_abnormal_offline(
            job_status=JobStatus.FAILED.value,
            link_status="adb_error",
            device_last_seen=now - timedelta(hours=10),
            now=now,
            offline_expected=False,
            threshold_seconds=1800,
        )
        is False
    )
