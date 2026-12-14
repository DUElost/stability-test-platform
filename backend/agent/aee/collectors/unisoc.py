"""UNISOC PlatformCollector — uniview event metadata (ADR-0032 B5).

事件真源（**三重依据**：toolkit `modules/analyse/platform_sources.py:250` +
ADR-0032 §119「对齐 toolkit 检测逻辑」+ 真机 Z2581/Z2582 实测，2026-09-14）:

    /data/ylog/uniview_exception/{Type}.{event_id}/unievent_info   ← JSONL

> 修正前的实现指向 `/data/uniview` 且要求 `unievent_info.json`。两者都不对：
> `/data/uniview` 是**框架侧**目录（其 `logs/tmp` 与展锐异常无关），真机从未在
> 其中出现事件目录；真源在 `/data/ylog/uniview_exception`，元数据文件名为
> `unievent_info`（无 `.json`），内容为 **JSONL**。旧实现因此**恒采不到事件**。

`unievent_info` 的行分工（真机原文，`JE.103000004`）:

    {"sn":"…","software_version":"…","soc_model":"UMS9230E"}                       # A 设备头
    {"event_id":"103000004","event_type":"FAULT","event_level":"GENERAL",
     "event_name":"Java Crash"}                                                    # B 事件元数据
    {"kick_datetime":"2026-09-08_06:59:12.031","pid":"23847",
     "proc":"com.android.camera2","tag":"system_app_crash"}                        # C 事件发生

**只有 C 类行（发生键）算「事件发生」**：A/B 类行都不是可上报事件，B 类只用于补齐
`event_name` 等元数据（toolkit `_handle_uniview` 同口径：只取发生键行）。

`Reboot` 类型的发生行带 `reboot_reason`；**normalboot 必须丢弃**（uniview 每次开机
都记）。真机 `Reboot.103000002` 的形状是「A 设备头 + B 元数据行（`event_name:
"Boot Category"`）+ 全部 normalboot 的发生行」——目录里**有** B 类行，但没有任何
非 normalboot 的发生行，因此**不可上报**（#2083：把 B 类行误算成发生行，会让
normalboot 目录被 emit 成假异常并自动上送）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..collector import CollectorError, EventMetadata
from ...contracts.uniview_info import (
    UNIVIEW_INFO_FILENAME,
    UNIVIEW_INFO_LEGACY_FILENAME,
    extract_uniview_event_summary,
    fold_unievent_info,
    infer_uniview_package_fallback,
    normalize_uniview_subtype,
)
from ..timestamp import parse_timestamp, to_utc

logger = logging.getLogger(__name__)

#: 权威事件根（真机确认；toolkit `_handle_uniview` 的 `type_dir` 前缀）
UNIVIEW_ROOT = "/data/ylog/uniview_exception"

def event_type_prefix(event_dir: Path) -> Optional[str]:
    """目录名前缀即事件类型（`ANR.103000005` → `ANR`），与 toolkit 的 tag 语义一致。"""
    name = event_dir.name
    prefix = name.split(".", 1)[0].strip()
    return prefix or None


def _device_timestamp(folded: dict[str, Any]) -> tuple[Optional[datetime], Optional[str]]:
    """返回 (UTC 时间, 原文)。

    ``event_time`` 是 epoch **毫秒**（真机：``1788343422044``）→ 无歧义，优先；
    ``kick_datetime`` 是设备本地时区的裸字符串（``2026-09-08_06:59:12.031``，
    无 tz 信息）→ 只作为**原文**保留，不做时区假设（见 Revisit）。
    """
    raw = (
        folded.get("kick_datetime")
        or folded.get("event_time")
        or folded.get("timestamp")
    )
    raw_str = str(raw).strip() if raw not in (None, "") else None

    event_time = folded.get("event_time")
    if isinstance(event_time, (int, float)) and event_time > 0:
        seconds = float(event_time) / 1000.0 if event_time > 1e11 else float(event_time)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc), raw_str
        except (OverflowError, OSError, ValueError):
            logger.debug("unisoc_collector_event_time_out_of_range value=%s", event_time)

    if isinstance(raw, str) and raw:
        try:
            parsed = parse_timestamp(raw)
            return (to_utc(parsed) if parsed else None), raw_str
        except Exception:  # noqa: BLE001 - 解析失败不影响采集（只丢 UTC 换算）
            logger.debug("unisoc_collector_ts_parse_failed raw=%s", raw, exc_info=True)
    return None, raw_str


class UnisocPlatformCollector:
    platform = "UNISOC"

    def parse_metadata(self, event_dir: Path) -> EventMetadata:
        info_path = event_dir / UNIVIEW_INFO_FILENAME
        if not info_path.is_file():
            legacy = event_dir / UNIVIEW_INFO_LEGACY_FILENAME
            if legacy.is_file():
                info_path = legacy
            else:
                raise CollectorError(
                    f"missing {UNIVIEW_INFO_FILENAME} under {event_dir}"
                )
        try:
            text = info_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise CollectorError(f"unreadable {info_path.name}: {exc}") from exc

        folded = fold_unievent_info(text)
        if not folded:
            # normalboot-only / 空文件 / 截断：都不是可上报事件（不抛到上层告警）
            raise CollectorError(
                f"no reportable event under {event_dir} (normalboot-only or empty)"
            )

        device_ts, device_ts_raw = _device_timestamp(folded)
        event_name = str(folded.get("event_name") or "").strip()
        raw_subtype = event_name or (event_type_prefix(event_dir) or "")
        subtype = normalize_uniview_subtype(raw_subtype, path_hint=event_dir.name)
        package = folded.get("package_name") or folded.get("proc") or folded.get("package")
        if not package:
            package = infer_uniview_package_fallback(
                subtype,
                raw_subtype=raw_subtype,
                event_name=event_name,
                reboot_reason=str(folded.get("reboot_reason") or ""),
            )

        return EventMetadata(
            event_type="UNIVIEW",
            event_subtype=subtype or None,
            package_name=str(package).strip() if package else None,
            device_timestamp=device_ts,
            device_timestamp_raw=device_ts_raw,
            extra_summary=extract_uniview_event_summary(folded) or None,
        )
