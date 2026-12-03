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

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..collector import CollectorError, EventMetadata
from ..timestamp import parse_timestamp, to_utc

logger = logging.getLogger(__name__)

#: 权威事件根（真机确认；toolkit `_handle_uniview` 的 `type_dir` 前缀）
UNIVIEW_ROOT = "/data/ylog/uniview_exception"
#: 事件根下每个目录即一个事件：`{Type}.{event_id}`
UNIVIEW_INFO_FILENAME = "unievent_info"
#: 兼容读取的旧文件名（**真机从未观测到**，仅为不静默失败保留；见 Revisit）
UNIVIEW_INFO_LEGACY_FILENAME = "unievent_info.json"

_NORMALBOOT = "normalboot"
_GENERIC_REBOOT_REASONS = frozenset((
    "unknow_reboot",
    "unknown_reboot",
    "reboot due to sysdump finish",
))
_NORMAL_REBOOT_EXACT = frozenset((
    _NORMALBOOT,
    "normal",
    "userrequested",
    "reboot,userrequested",
    "shutdown",
    "poweroff",
    "bootloader",
    "recovery",
    "fastboot",
))
_ABNORMAL_REBOOT_KEYWORDS = (
    "ap_watchdog",
    "watchdog",
    "kernel_crash",
    "panic",
    "sysdump",
    "minidump",
    "ramdump",
    "hardlockup",
    "softlockup",
    "hung",
    "crash",
    "exception",
    "tz_crash",
    "modem_crash",
    "wcn_crash",
    "fatal",
    "abort",
    "thermal",
    "ocp",
    "uvlo",
    "smpl",
)
#: B 类行（事件元数据）的判别键
_EVENT_META_KEYS = ("event_id", "event_name", "event_type", "event_level")
#: C 类行（事件发生）的判别键；Reboot 类只有 reboot_reason + kick_datetime。
#: 只有含这些键的行才算「事件发生」：设备头行（sn/software_version/soc_model）
#: 与 B 类元数据行天然被排除（toolkit 过滤同口径，#2083）。
_OCCURRENCE_KEYS = ("kick_datetime", "event_time", "timestamp", "reboot_reason")


def event_type_prefix(event_dir: Path) -> Optional[str]:
    """目录名前缀即事件类型（`ANR.103000005` → `ANR`），与 toolkit 的 tag 语义一致。"""
    name = event_dir.name
    prefix = name.split(".", 1)[0].strip()
    return prefix or None


def _pick_primary_reboot_reason(reasons: list[str]) -> str:
    """从重复 reboot_reason 键中选取主因，避免被结尾通用提示覆盖。"""
    cleaned = [r.strip() for r in reasons if isinstance(r, str) and r.strip()]
    if not cleaned:
        return ""
    for r in cleaned:
        low = r.lower()
        if low not in _GENERIC_REBOOT_REASONS and not low.startswith("reboot into normal"):
            return r
    for r in cleaned:
        if r.lower().startswith("reboot into normal"):
            return r
    return cleaned[0]


def _parse_uniview_json(raw: str) -> Any:
    """解析单段 JSON，保留重复出现的 reboot_reason 键。"""
    reboot_reasons: list[str] = []

    def _hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k == "reboot_reason" and isinstance(v, str):
                s = v.strip()
                if s:
                    reboot_reasons.append(s)
            obj[k] = v
        return obj

    obj = json.loads(raw, object_pairs_hook=_hook)
    if isinstance(obj, dict) and reboot_reasons:
        obj["reboot_reason"] = _pick_primary_reboot_reason(reboot_reasons)
        if len(reboot_reasons) > 1:
            obj["reboot_reasons"] = reboot_reasons
    return obj


def _is_normal_reboot_event(obj: dict[str, Any]) -> bool:
    """区分正常重启与异常重启（存在异常信号时保留，明确正常重启时过滤）。"""
    reasons = list(obj.get("reboot_reasons") or [])
    if obj.get("reboot_reason"):
        reasons.append(obj["reboot_reason"])
    for r in reasons:
        low = str(r).strip().lower()
        if any(kw in low for kw in _ABNORMAL_REBOOT_KEYWORDS):
            return False
    file_paths = obj.get("file_path") or []
    if isinstance(file_paths, str):
        file_paths = [file_paths]
    for fp in file_paths:
        if any(kw in str(fp).lower() for kw in ("minidump", "sysdump", "ramdump")):
            return False
    for r in reasons:
        low = str(r).strip().lower()
        if low in _NORMAL_REBOOT_EXACT or low.startswith("reboot into normal"):
            return True
    return False


def fold_unievent_info(text: str) -> dict[str, Any]:
    """把 ``unievent_info``（JSONL）折叠成**一条事件**。

    返回 ``{}`` 表示"没有可上报的事件"：没有发生键行（设备头行 / 仅元数据行 /
    空文件 / 截断），或发生行**全部**是 normalboot / 正常重启。

    行分类见模块 docstring；非 JSON 行与非 dict 行静默跳过（设备文件可能被截断，
    半个 JSON 行不应让整条采集失败）。
    """
    meta: dict[str, Any] = {}
    occurrences: list[dict[str, Any]] = []

    def _absorb(obj: dict[str, Any]) -> None:
        for key in _EVENT_META_KEYS:
            if key in obj and obj[key] not in (None, ""):
                meta[key] = obj[key]
        if not any(k in obj for k in _OCCURRENCE_KEYS):
            return  # 设备头行 / 仅元数据行：都不是事件发生行（toolkit 同口径）
        if _is_normal_reboot_event(obj):
            return  # 正常重启：不是异常
        occurrences.append(obj)

    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = _parse_uniview_json(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            _absorb(obj)

    if not occurrences:
        # 单对象（非 JSONL）的兼容形态：整文解析一次
        try:
            whole = _parse_uniview_json(text)
        except ValueError:
            whole = None
        if isinstance(whole, dict):
            _absorb(whole)
            if not occurrences:
                whole = None

    if not occurrences:
        return {}

    last = occurrences[-1]
    folded: dict[str, Any] = dict(meta)
    folded.update({k: v for k, v in last.items() if v not in (None, "")})
    return folded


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
        event_name = folded.get("event_name")
        subtype = str(event_name).strip() if event_name else event_type_prefix(event_dir)
        package = folded.get("package_name") or folded.get("proc") or folded.get("package")

        return EventMetadata(
            event_type="UNIVIEW",
            event_subtype=subtype or None,
            package_name=str(package).strip() if package else None,
            device_timestamp=device_ts,
            device_timestamp_raw=device_ts_raw,
        )
