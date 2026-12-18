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


def parse_unievent_occurrences(
    text: str,
    *,
    include_normal_reboot: bool = False,
) -> tuple[list[str], list[tuple[str, dict[str, Any]]]]:
    """把 ``unievent_info``（JSONL）拆解为 ``(header_lines, occurrences)``。

    - ``header_lines``: A 类设备头行与 B 类事件元数据行原文（无发生键）。
    - ``occurrences``: 每条发生行的 ``(raw_line, folded_with_meta)``，按原文顺序保留。
      默认过滤 normalboot / 正常重启；``include_normal_reboot=True`` 时保留全部发生行
      （用于基线行偏移冻结）。
    """
    meta: dict[str, Any] = {}
    header_lines: list[str] = []
    raw_occurrences: list[tuple[str, dict[str, Any]]] = []

    def _absorb(raw_line: str, obj: dict[str, Any]) -> None:
        for key in _EVENT_META_KEYS:
            if key in obj and obj[key] not in (None, ""):
                meta[key] = obj[key]
        if not any(k in obj for k in _OCCURRENCE_KEYS):
            header_lines.append(raw_line)
            return
        if not include_normal_reboot and _is_normal_reboot_event(obj):
            return
        raw_occurrences.append((raw_line, obj))

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = _parse_uniview_json(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            _absorb(stripped, obj)

    if not raw_occurrences:
        try:
            whole = _parse_uniview_json(text)
        except ValueError:
            whole = None
        if isinstance(whole, dict) and any(k in whole for k in _OCCURRENCE_KEYS):
            if include_normal_reboot or not _is_normal_reboot_event(whole):
                compact = json.dumps(whole, ensure_ascii=False, separators=(",", ":"))
                _absorb(compact, whole)

    folded_list: list[tuple[str, dict[str, Any]]] = []
    for raw_line, occ in raw_occurrences:
        folded: dict[str, Any] = dict(meta)
        folded.update({k: v for k, v in occ.items() if v not in (None, "")})
        folded_list.append((raw_line, folded))
    return header_lines, folded_list


def fold_unievent_info(text: str) -> dict[str, Any]:
    """把 ``unievent_info``（JSONL）折叠成**一条事件**。

    返回 ``{}`` 表示"没有可上报的事件"：没有发生键行（设备头行 / 仅元数据行 /
    空文件 / 截断），或发生行**全部**是 normalboot / 正常重启。
    """
    _, occurrences = parse_unievent_occurrences(text, include_normal_reboot=False)
    if not occurrences:
        return {}
    return occurrences[-1][1]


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


_ENV_POWER_KEYWORDS = (
    "uvlo",
    "smpl",
    "sudden momentary power loss",
    "low_battery",
    "low battery",
)
_THERMAL_OCP_KEYWORDS = ("thermal", "ocp")
_KERNEL_PANIC_KEYWORDS = (
    "watchdog",
    "panic",
    "kernel_crash",
    "sysdump",
    "minidump",
    "ramdump",
    "hardlockup",
    "softlockup",
    "hung",
    "tz_crash",
    "modem_crash",
    "wcn_crash",
)


def _clean_text(val: Any, max_len: int = 160) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    text = str(val).strip()
    if not text:
        return None
    return text[:max_len]


def extract_uniview_event_summary(folded: dict[str, Any]) -> dict[str, Any]:
    """从折叠后的 ``unievent_info`` 字典提取面向前端展示的精简摘要（#4469）。

    返回字典仅含非空可读字段：``event_summary``、``pwroff_reason``、``reboot_reason``、
    ``kick_datetime``、``hint_category``（``environment_power`` / ``kernel_panic``）。
    """
    if not isinstance(folded, dict) or not folded:
        return {}

    pwroff_reason = _clean_text(folded.get("pwroff_reason"), 120)
    reboot_reason = _clean_text(folded.get("reboot_reason"), 120)
    event_name = _clean_text(folded.get("event_name"), 80)
    kick_datetime = _clean_text(folded.get("kick_datetime"), 64)
    proc = _clean_text(
        folded.get("package_name") or folded.get("proc") or folded.get("package"),
        120,
    )
    tag = _clean_text(folded.get("tag"), 80)

    # 汇总不重复的断电/重启原因短语（保留顺序，优先 pwroff_reason 与主 reboot_reason）
    reason_parts: list[str] = []
    seen_low: set[str] = set()
    raw_reasons: list[Any] = [pwroff_reason, reboot_reason]
    if isinstance(folded.get("reboot_reasons"), list):
        raw_reasons.extend(folded["reboot_reasons"])
    for item in raw_reasons:
        cleaned = _clean_text(item, 120)
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in seen_low or low in _GENERIC_REBOOT_REASONS:
            continue
        seen_low.add(low)
        reason_parts.append(cleaned)

    joined_reasons = " / ".join(reason_parts)
    joined_low = joined_reasons.lower()
    hint_category: str | None = None
    summary_text: str | None = None

    if joined_reasons:
        if any(kw in joined_low for kw in _ENV_POWER_KEYWORDS):
            hint_category = "environment_power"
            summary_text = f"低电欠压断电（{joined_reasons}）— 多为 USB 供电不足或电量耗尽，建议优先排查供电"
        elif any(kw in joined_low for kw in _THERMAL_OCP_KEYWORDS):
            hint_category = "environment_power"
            summary_text = f"过温/过流保护重启（{joined_reasons}）"
        elif any(kw in joined_low for kw in _KERNEL_PANIC_KEYWORDS):
            hint_category = "kernel_panic"
            summary_text = f"系统异常重启（{joined_reasons}）"
        else:
            summary_text = f"重启原因：{joined_reasons}"
    else:
        pieces = [p for p in (event_name, proc, tag) if p]
        if pieces:
            summary_text = " · ".join(dict.fromkeys(pieces))

    out: dict[str, Any] = {}
    if summary_text:
        out["event_summary"] = summary_text[:240]
    if pwroff_reason:
        out["pwroff_reason"] = pwroff_reason
    if reboot_reason:
        out["reboot_reason"] = reboot_reason
    if kick_datetime:
        out["kick_datetime"] = kick_datetime
    if hint_category:
        out["hint_category"] = hint_category
    return out


def summarize_unievent_info_text(text: str) -> dict[str, Any]:
    """从原始 ``unievent_info`` 文本直接折叠并提取精简展示摘要（#4469）。"""
    folded = fold_unievent_info(text)
    if not folded:
        return {}
    return extract_uniview_event_summary(folded)
