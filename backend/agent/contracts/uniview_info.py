"""展锐（UNISOC）uniview ``unievent_info`` 解析与正常/异常重启判别契约（#4346）。

控制面（``backend.services``）与 Agent（``backend.agent``）共用同一份 ``unievent_info``
折叠与正常重启过滤口径，遵循 ADR-0054 D1（共享定义归 ``backend/agent/contracts/``）。
"""

from __future__ import annotations

import json
from typing import Any

UNIVIEW_INFO_FILENAME = "unievent_info"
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
    "10s_reset",
    "7s reset",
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
_EVENT_META_KEYS = ("event_id", "event_name", "event_type", "event_level")
_OCCURRENCE_KEYS = ("kick_datetime", "event_time", "timestamp", "reboot_reason")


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
    """
    meta: dict[str, Any] = {}
    occurrences: list[dict[str, Any]] = []

    def _absorb(obj: dict[str, Any]) -> None:
        for key in _EVENT_META_KEYS:
            if key in obj and obj[key] not in (None, ""):
                meta[key] = obj[key]
        if not any(k in obj for k in _OCCURRENCE_KEYS):
            return
        if _is_normal_reboot_event(obj):
            return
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


def normalize_uniview_subtype(raw_subtype: str, *, path_hint: str = "") -> str:
    """将 uniview 事件子类型归一为类型名（Reboot / Assert / Jank 等）。"""
    raw = (raw_subtype or "").strip()
    low = raw.lower()
    path_low = (path_hint or "").lower()
    if low in {"boot category", "reboot"} or "reboot." in path_low:
        return "Reboot"
    if low in {"modem assert", "assert"} or "assert." in path_low:
        return "Assert"
    if low in {"dmabuf leak", "jank", "focus timeout"} or "jank." in path_low:
        return "Jank"
    return raw


def infer_uniview_package_fallback(
    subtype: str,
    *,
    raw_subtype: str = "",
    event_name: str = "",
    reboot_reason: str = "",
) -> str | None:
    """当 UNIVIEW 事件无用户态包名/进程名时，按类型回填可读标识。"""
    if subtype == "Reboot":
        return (reboot_reason or "").strip() or None
    if subtype == "Assert":
        return "Assert"
    if subtype == "Jank":
        return (event_name or raw_subtype or "").strip() or "Jank"
    return None
