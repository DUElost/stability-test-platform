"""设备 USB 供电能力规范化与在途 Job 运行期最低电量记录服务（#4468 / ADR-0079 D4）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional, Sequence

from sqlalchemy.orm import Session

from backend.models.enums import JobStatus
from backend.models.job import JobInstance

LOW_USB_CURRENT_THRESHOLD_MA = 500
LOW_BATTERY_ALERT_THRESHOLD = 15


def normalize_usb_current_max_ma(raw: Any) -> Optional[int]:
    """校验并规范化 Agent 上报的 USB 供电限流（单位 mA，合理区间 1..20000）。"""
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    # 兼容直接传 µA 的旧/自定义调用方
    if val > 20000:
        val = val // 1000
    if val <= 0 or val > 20000:
        return None
    return val


def normalize_usb_power_type(raw: Any) -> Optional[str]:
    """校验并截断 USB 供电类型字符串（≤32 字符）。"""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    return cleaned[:32]


def extract_valid_battery_level(
    raw_battery: Any,
    raw_temperature: Any = None,
) -> Optional[int]:
    """提取真实有效的电量读数（0..100），过滤解析失败产生的 ``(battery=0, temp=0/None)`` 哨兵值。"""
    if isinstance(raw_battery, bool) or raw_battery is None:
        return None
    try:
        lvl = int(raw_battery)
    except (TypeError, ValueError):
        return None
    if lvl < 0 or lvl > 100:
        return None
    if lvl == 0:
        try:
            temp = int(raw_temperature) if raw_temperature is not None and not isinstance(raw_temperature, bool) else 0
        except (TypeError, ValueError):
            temp = 0
        # dumpsys battery 失败时 _parse_battery_level / _parse_battery_temp 同时落回 0
        if temp <= 0:
            return None
    return lvl


def record_active_jobs_min_battery(
    db: Session,
    job_battery_samples: Sequence[tuple[int, int]],
    *,
    now: datetime,
) -> int:
    """批量刷新 RUNNING 状态 JobInstance 的运行期最低电量（单次 IN 查询，零 N+1）。"""
    if not job_battery_samples:
        return 0

    # 若同一批次对同一 job 存在多条样本，先在内存取最小值
    min_by_job: dict[int, int] = {}
    for job_id, level in job_battery_samples:
        prev = min_by_job.get(job_id)
        if prev is None or level < prev:
            min_by_job[job_id] = level

    jobs = (
        db.query(JobInstance)
        .filter(
            JobInstance.id.in_(list(min_by_job.keys())),
            JobInstance.status == JobStatus.RUNNING.value,
        )
        .all()
    )

    updated = 0
    for job in jobs:
        sample = min_by_job.get(job.id)
        if sample is None:
            continue
        if job.min_battery_level is None or sample < job.min_battery_level:
            job.min_battery_level = sample
            job.min_battery_at = now
            updated += 1
    return updated
