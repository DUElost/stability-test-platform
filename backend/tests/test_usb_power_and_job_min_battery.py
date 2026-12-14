"""#4468 / ADR-0079 D4：设备 USB 供电能力与 Job 运行期最低电量遥测测试。"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from backend.models.enums import JobStatus
from backend.services.job_battery_telemetry import (
    extract_valid_battery_level,
    normalize_usb_current_max_ma,
    normalize_usb_power_type,
    record_active_jobs_min_battery,
)
from backend.services.plan_run_devices import build_device_matrix_item


def test_normalize_usb_power_fields():
    assert normalize_usb_current_max_ma(500) == 500
    assert normalize_usb_current_max_ma(1500000) == 1500
    assert normalize_usb_current_max_ma("500000") == 500
    assert normalize_usb_current_max_ma(0) is None
    assert normalize_usb_current_max_ma(-1) is None
    assert normalize_usb_current_max_ma(True) is None
    assert normalize_usb_current_max_ma("bad") is None

    assert normalize_usb_power_type("USB") == "USB"
    assert normalize_usb_power_type("  USB_CDP  ") == "USB_CDP"
    assert normalize_usb_power_type("") is None
    assert normalize_usb_power_type(123) is None
    assert len(normalize_usb_power_type("A" * 64) or "") == 32


def test_extract_valid_battery_level_filters_parser_zero_sentinel():
    assert extract_valid_battery_level(70, 30) == 70
    assert extract_valid_battery_level(1, 34) == 1
    assert extract_valid_battery_level(1, None) == 1
    # dumpsys battery 解析失败产生 (battery=0, temp=0/None) 哨兵值必须过滤
    assert extract_valid_battery_level(0, 0) is None
    assert extract_valid_battery_level(0, None) is None
    # 真有温度时的 0% 电量允许记录
    assert extract_valid_battery_level(0, 31) == 0
    assert extract_valid_battery_level(-5, 30) is None
    assert extract_valid_battery_level(105, 30) is None
    assert extract_valid_battery_level(True, 30) is None


def test_record_active_jobs_min_battery_updates_monotonically():
    now = datetime(2026, 12, 11, 22, 28, 0, tzinfo=timezone.utc)
    t_old = datetime(2026, 12, 11, 18, 0, 0, tzinfo=timezone.utc)
    job_first = SimpleNamespace(
        id=101,
        status=JobStatus.RUNNING.value,
        min_battery_level=None,
        min_battery_at=None,
    )
    job_drop = SimpleNamespace(
        id=102,
        status=JobStatus.RUNNING.value,
        min_battery_level=14,
        min_battery_at=t_old,
    )
    job_higher = SimpleNamespace(
        id=103,
        status=JobStatus.RUNNING.value,
        min_battery_level=3,
        min_battery_at=t_old,
    )

    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = [
        job_first,
        job_drop,
        job_higher,
    ]

    updated = record_active_jobs_min_battery(
        db,
        [(101, 70), (102, 5), (102, 1), (103, 70)],
        now=now,
    )
    assert updated == 2
    assert job_first.min_battery_level == 70
    assert job_first.min_battery_at == now
    assert job_drop.min_battery_level == 1
    assert job_drop.min_battery_at == now
    # 恢复充电回 70% 不得覆盖曾经观测到的最低电量 3%
    assert job_higher.min_battery_level == 3
    assert job_higher.min_battery_at == t_old


def test_build_device_matrix_item_projects_usb_power_and_min_battery():
    now = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
    min_at = datetime(2026, 12, 11, 22, 28, 23, tzinfo=timezone.utc)
    job = SimpleNamespace(
        id=215189,
        plan_run_id=2188,
        device_id=2944,
        host_id="172-21-15-64",
        status=JobStatus.FAILED.value,
        status_reason="DDR:DONE_FAIL",
        current_patrol_step="aging_ddr_finish",
        patrol_cycle_count=2960,
        patrol_success_cycle_count=2959,
        patrol_failed_cycle_count=1,
        current_failure_streak=1,
        next_retry_at=None,
        manual_action=None,
        log_signal_count=1,
        last_patrol_heartbeat_at=min_at,
        last_execution_heartbeat_at=min_at,
        last_progress_at=min_at,
        execution_state=None,
        started_at=min_at,
        created_at=min_at,
        ended_at=min_at,
        disarm_results=None,
        disarm_guard=None,
        finishing_guard=None,
        min_battery_level=1,
        min_battery_at=min_at,
    )
    dev = SimpleNamespace(
        id=2944,
        serial="0008NX26C3000113",
        model="TRUNK",
        status="ONLINE",
        adb_state="device",
        adb_connected=True,
        usb_current_max_ma=500,
        usb_power_type="USB",
    )

    item = build_device_matrix_item(
        job,
        dev,
        "ONLINE",
        None,
        coord_heartbeat_by_host={},
        script_index={},
        db=None,
        now=now,
    )
    assert item.min_battery_level == 1
    assert item.min_battery_at == min_at.isoformat()
    assert item.usb_current_max_ma == 500
    assert item.usb_power_type == "USB"
