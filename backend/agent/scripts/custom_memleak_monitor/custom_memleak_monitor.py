# -*- coding: utf-8 -*-
"""Stage 4C 内存泄漏监测脚本：v13 四路触发、hprof 抓取闭环与 4 条曲线。

每个 4C tick 独立进程执行一次，跨 tick 状态原子持久化在
``$STP_LOG_DIR/.custom_4c_state/custom_memleak_monitor_<step_key>.json``
（绝不写入 ``$STP_CUSTOM_ARTIFACT_DIR``）。行为对齐 automation-toolkit v13
``memleak_monitor_2d.py``（Owner 8251615848 裁定：无日抓取上限）：

1. L1/L2 Java Heap 上穿（``tier1_pct=85`` / ``tier2_pct=95``，``reset_pct=35`` 回落复位）：
   ``ignore_cooldown=True, gate_repeat=False``，命中后抬升该进程峰值水位；
2. Logcat 早信号（``Waiting for a blocking GC`` / ``Clamp target GC heap`` /
   ``Throwing OutOfMemoryError`` / ``am_low_memory`` / ``LOW MEMORY``）：
   ``system_server`` 冷却 600s；Apps 需 Heap >= 60% 且过 ``app_cooldown_seconds=1800``；
   两者 ``gate_repeat=True``（较上次峰值净增 >= 5.0pp）且命中抬峰；
3. RSS 兜底：RSS >= 1,000,000 KB（``system_server`` 冷却 7200s，Apps 冷却
   ``app_cooldown_seconds``），``gate_repeat=False``，不抬 Java 峰值。

抓取闭环：``system_server`` 映射为 ``system`` 并使用
``am dumpheap <pid> /data/local/tmp/stp_leak_<job>_<epoch>_<ts>_<pid>.hprof``；1s 间隔
``stat`` 连续 3 次字节大小稳定 -> ``adb pull`` 到
``$STP_CUSTOM_ARTIFACT_DIR/.leak_<proc>_<ts>.hprof.tmp`` -> 校验字节数与
``JAVA PROFILE`` 文件头 -> 原子 ``os.replace`` 为 ``leak_<proc>_<ts>.hprof`` ->
``finally`` 删除设备端临时文件；历史遗留仅清理 ``mtime > 2h`` 且二次采样大小不变的
``stp_leak_*``；抓取前双盘守卫：设备 ``/data`` 可用 >= 1024MB 且主机目标盘 >= 2048MB。

追加曲线（产物目录，原子安全写入）：``meminfo_heap.txt``、``meminfo_heap_launcher.txt``、
``meminfo_heap_apps.txt``（每行含 ``proc=<name>``）与 ``meminfo_rss_top.txt``；消费
``$STP_LOG_DIR/custom_4c_events.jsonl`` 与跨拍 ``systemui`` PID 变化，在曲线行双标注
``systemui_restarted_by_4c`` 与 ``systemui_pid_changed``。

STP_STEP_PARAMS schema（均可省略，下列为默认值）:
    tier1_pct=85, tier2_pct=95, reset_pct=35, early_signal_min_pct=60
    app_cooldown_seconds=1800, ss_early_cooldown_seconds=600, ss_rss_cooldown_seconds=7200
    rss_threshold_kb=1000000, repeat_gain_pp=5.0
    device_min_free_mb=1024, host_min_free_mb=2048
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

_RESULT_PREFIX = "__STP_RESULT__:"
_SCRIPT_NAME = "custom_memleak_monitor"
_SYSTEM_SERVER = "system_server"
_SYSTEM_MEMINFO_NAME = "system"
_LAUNCHER_PACKAGE = "com.android.launcher3"
_APP_PACKAGES = (  # 顺序即逐进程 dumpsys meminfo 顺序
    "com.android.launcher3",
    "com.android.systemui",
    "com.android.settings",
)
_MONITORED = (_SYSTEM_SERVER,) + _APP_PACKAGES
_HEAP_SERIES_FILES = {
    _SYSTEM_SERVER: "meminfo_heap.txt",
    "com.android.launcher3": "meminfo_heap_launcher.txt",
    "com.android.systemui": "meminfo_heap_apps.txt",
    "com.android.settings": "meminfo_heap_apps.txt",
}
_RSS_SERIES_FILE = "meminfo_rss_top.txt"
_IPC_FILE_NAME = "custom_4c_events.jsonl"
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._]+$")
_SAFE_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_LOGCAT_EARLY_RE = re.compile(
    r"Waiting for a blocking GC|Clamp target GC heap|Throwing OutOfMemoryError"
    r"|am_low_memory|LOW MEMORY"
)
_RSS_LINE_RE = re.compile(r"^\s*([\d,]+)K:\s*([\w.-]+)")
_DALVIK_ROW_RE = re.compile(r"^\s*Dalvik Heap\s+(.*)$")
_PID_HEADER_RE = re.compile(r"\*\* MEMINFO in pid (\d+)")
_NUMBER_RE = re.compile(r"\d[\d,]*")
_DASH_LINE_RE = re.compile(r"^\s*-+(?:\s+-+)*\s*$")
_DASH_RUN_RE = re.compile(r"-+")

_DEFAULT_TIER1_PCT = 85.0
_DEFAULT_TIER2_PCT = 95.0
_DEFAULT_RESET_PCT = 35.0
_DEFAULT_EARLY_SIGNAL_MIN_PCT = 60.0
_DEFAULT_APP_COOLDOWN_SECONDS = 1800
_DEFAULT_SS_EARLY_COOLDOWN_SECONDS = 600
_DEFAULT_SS_RSS_COOLDOWN_SECONDS = 7200
_DEFAULT_RSS_THRESHOLD_KB = 1000000
_DEFAULT_REPEAT_GAIN_PP = 5.0
_DEFAULT_DEVICE_MIN_FREE_MB = 1024
_DEFAULT_HOST_MIN_FREE_MB = 2048
_FALLBACK_HEAP_TARGET_KB = 512 * 1024
_STALE_LEAK_AGE_SECONDS = 2 * 3600
_STABLE_SIZE_POLLS = 3
_STABLE_SIZE_INTERVAL_S = 1.0
_STABLE_SIZE_MAX_WAIT_S = 120.0
_DUMP_TIMEOUT_S = 180.0
_PULL_TIMEOUT_S = 300.0


class ParamError(ValueError):
    """参数或运行环境配置非法。"""


def _emit_result(success: bool, message: str, metrics: dict) -> None:
    payload = {
        "success": bool(success),
        "message": str(message)[:480],
        "metrics": metrics,
    }
    sys.stdout.write(
        _RESULT_PREFIX
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    )
    sys.stdout.flush()


def _env_str(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _read_params() -> dict:
    raw = None
    params_file = _env_str("STP_PARAMS_FILE")
    if params_file:
        try:
            with open(params_file, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError:
            raw = None
    if raw is None:
        raw = os.environ.get("STP_STEP_PARAMS", "")
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _as_number(value, name: str, lo: float, hi: float, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ParamError(f"{name} must be a number")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str) and re.fullmatch(r"\s*-?\d+(?:\.\d+)?\s*", value):
        number = float(value)
    else:
        raise ParamError(f"{name} must be a number")
    if number != number or number in (float("inf"), float("-inf")):
        raise ParamError(f"{name} must be finite")
    if not (lo <= number <= hi):
        raise ParamError(f"{name} out of range [{lo}, {hi}]: {number}")
    return number


def _as_int(value, name: str, lo: int, hi: int, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ParamError(f"{name} must be an integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        number = int(value)
    else:
        raise ParamError(f"{name} must be an integer")
    if not (lo <= number <= hi):
        raise ParamError(f"{name} out of range [{lo}, {hi}]: {number}")
    return number


def _parse_params(raw: dict) -> dict:
    tier1 = _as_number(
        raw.get("tier1_pct"), "tier1_pct", 0.001, 100.0, _DEFAULT_TIER1_PCT
    )
    tier2 = _as_number(
        raw.get("tier2_pct"), "tier2_pct", 0.001, 100.0, _DEFAULT_TIER2_PCT
    )
    if tier2 <= tier1:
        raise ParamError("tier2_pct must be greater than tier1_pct")
    reset = _as_number(
        raw.get("reset_pct"), "reset_pct", 0.0, tier1, _DEFAULT_RESET_PCT
    )
    early_min = _as_number(
        raw.get("early_signal_min_pct"),
        "early_signal_min_pct",
        0.0,
        100.0,
        _DEFAULT_EARLY_SIGNAL_MIN_PCT,
    )
    app_cooldown = _as_int(
        raw.get("app_cooldown_seconds"),
        "app_cooldown_seconds",
        0,
        604800,
        _DEFAULT_APP_COOLDOWN_SECONDS,
    )
    ss_early_cooldown = _as_int(
        raw.get("ss_early_cooldown_seconds"),
        "ss_early_cooldown_seconds",
        0,
        604800,
        _DEFAULT_SS_EARLY_COOLDOWN_SECONDS,
    )
    ss_rss_cooldown = _as_int(
        raw.get("ss_rss_cooldown_seconds"),
        "ss_rss_cooldown_seconds",
        0,
        604800,
        _DEFAULT_SS_RSS_COOLDOWN_SECONDS,
    )
    rss_threshold_kb = _as_int(
        raw.get("rss_threshold_kb"),
        "rss_threshold_kb",
        1,
        1 << 40,
        _DEFAULT_RSS_THRESHOLD_KB,
    )
    repeat_gain_pp = _as_number(
        raw.get("repeat_gain_pp"),
        "repeat_gain_pp",
        0.0,
        100.0,
        _DEFAULT_REPEAT_GAIN_PP,
    )
    device_min_free_mb = _as_int(
        raw.get("device_min_free_mb"),
        "device_min_free_mb",
        0,
        1 << 30,
        _DEFAULT_DEVICE_MIN_FREE_MB,
    )
    host_min_free_mb = _as_int(
        raw.get("host_min_free_mb"),
        "host_min_free_mb",
        0,
        1 << 30,
        _DEFAULT_HOST_MIN_FREE_MB,
    )
    return {
        "tier1_pct": tier1,
        "tier2_pct": tier2,
        "reset_pct": reset,
        "early_signal_min_pct": early_min,
        "app_cooldown_seconds": app_cooldown,
        "ss_early_cooldown_seconds": ss_early_cooldown,
        "ss_rss_cooldown_seconds": ss_rss_cooldown,
        "rss_threshold_kb": rss_threshold_kb,
        "repeat_gain_pp": repeat_gain_pp,
        "device_min_free_mb": device_min_free_mb,
        "host_min_free_mb": host_min_free_mb,
    }


def _safe_step_key(step_id: str) -> str:
    """与 Go ``engine.SafeCustom4CStepKey`` 逐字节同算法。"""
    raw = (step_id or "").encode("utf-8")
    suffix = hashlib.sha256(raw).hexdigest()[:8]
    prefix_bytes = bytearray()
    for byte in raw:
        if len(prefix_bytes) >= 32:
            break
        ch = chr(byte)
        if (
            ("A" <= ch <= "Z")
            or ("a" <= ch <= "z")
            or ("0" <= ch <= "9")
            or ch in "_-"
        ):
            prefix_bytes.append(byte)
        else:
            prefix_bytes.append(ord("_"))
    prefix = bytes(prefix_bytes).decode("ascii").strip("_-")
    if not prefix:
        prefix = "step"
    return f"{prefix}_{suffix}"


def _safe_segment(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", raw or "")
    return cleaned or "0"


def _safe_proc_name(proc: str) -> str:
    return re.sub(r"[^\w.-]", "_", proc)


def _resolve_paths() -> dict:
    job_id = _safe_segment(_env_str("STP_JOB_ID", "0"))
    epoch = _safe_segment(_env_str("STP_EXECUTION_EPOCH", "0"))
    step_id = os.environ.get("STP_STEP_ID", "")
    step_key = _safe_step_key(step_id)
    log_dir = _env_str("STP_LOG_DIR")
    if not log_dir:
        root = os.path.join(tempfile.gettempdir(), "stp-agent-job-logs")
        log_dir = os.path.join(root, f"job-{job_id}-epoch-{epoch}")
    art_dir = _env_str("STP_CUSTOM_ARTIFACT_DIR")
    if not art_dir:
        art_dir = os.path.join(log_dir, "custom_artifacts", step_key)
    return {
        "job_id": job_id,
        "epoch": epoch,
        "step_id": step_id,
        "step_key": step_key,
        "log_dir": log_dir,
        "art_dir": art_dir,
        "state_path": str(
            Path(log_dir) / ".custom_4c_state" / f"{_SCRIPT_NAME}_{step_key}.json"
        ),
    }


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        _fsync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _try_append_line(path: Path, line: str) -> bool:
    try:
        try:
            existing = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            existing = ""
        _atomic_write_bytes(path, (existing + line + "\n").encode("utf-8"))
        return True
    except (OSError, UnicodeError):
        return False


def _default_state() -> dict:
    return {
        "version": 1,
        "levels": {proc: 0 for proc in _MONITORED},
        "last_dump_at": {proc: 0.0 for proc in _MONITORED},
        "peak_pct": {},
        "systemui_pid": "",
        "ipc_last_ts_ms": 0,
        "dump_count": 0,
    }


def _load_state(path: Path) -> dict:
    defaults = _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return defaults
    if not isinstance(raw, dict):
        return defaults
    levels_raw = raw.get("levels")
    last_raw = raw.get("last_dump_at")
    peak_raw = raw.get("peak_pct")
    if not isinstance(levels_raw, dict) or not isinstance(last_raw, dict) or not isinstance(peak_raw, dict):
        return defaults
    levels = {}
    for proc in _MONITORED:
        value = levels_raw.get(proc, 0)
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 2:
            return defaults
        levels[proc] = value
    last_dump_at = {}
    for proc in _MONITORED:
        value = last_raw.get(proc, 0.0)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            return defaults
        last_dump_at[proc] = float(value)
    peak_pct = {}
    for key, value in peak_raw.items():
        if key not in _MONITORED:
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            return defaults
        peak_pct[key] = float(value)
    systemui_pid = raw.get("systemui_pid", "")
    if not isinstance(systemui_pid, str):
        return defaults
    ipc_last_ts_ms = raw.get("ipc_last_ts_ms", 0)
    if not isinstance(ipc_last_ts_ms, int) or isinstance(ipc_last_ts_ms, bool) or ipc_last_ts_ms < 0:
        return defaults
    dump_count = raw.get("dump_count", 0)
    if not isinstance(dump_count, int) or isinstance(dump_count, bool) or dump_count < 0:
        return defaults
    return {
        "version": 1,
        "levels": levels,
        "last_dump_at": last_dump_at,
        "peak_pct": peak_pct,
        "systemui_pid": systemui_pid,
        "ipc_last_ts_ms": ipc_last_ts_ms,
        "dump_count": dump_count,
    }


def _save_state(path: Path, state: dict) -> None:
    _atomic_write_bytes(
        path,
        json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
    )


def _parse_adb_addr(raw: str) -> list[str]:
    raw = (raw or "").strip()
    if not raw:
        return []
    match = re.fullmatch(r"(\d{1,5})", raw)
    if match:
        port = int(match.group(1))
        if not 1 <= port <= 65535:
            raise ParamError(f"invalid STP_ADB_ADDR port: {raw!r}")
        return ["-P", str(port)]
    match = re.fullmatch(r":(\d{1,5})", raw)
    if match:
        port = int(match.group(1))
        if not 1 <= port <= 65535:
            raise ParamError(f"invalid STP_ADB_ADDR port: {raw!r}")
        return ["-P", str(port)]
    match = re.fullmatch(r"([A-Za-z0-9._-]+):(\d{1,5})", raw)
    if match:
        host = match.group(1)
        port = int(match.group(2))
        if not 1 <= port <= 65535:
            raise ParamError(f"invalid STP_ADB_ADDR port: {raw!r}")
        return ["-H", host, "-P", str(port)]
    raise ParamError(f"invalid STP_ADB_ADDR: {raw!r}")


def _adb_base() -> list[str]:
    adb_path = _env_str("STP_ADB_PATH", "adb")
    base = [adb_path] + _parse_adb_addr(_env_str("STP_ADB_ADDR", ""))
    serial = _env_str("STP_DEVICE_SERIAL", "")
    if serial:
        if not _SAFE_SERIAL_RE.fullmatch(serial) or len(serial) > 128:
            raise ParamError(f"invalid STP_DEVICE_SERIAL: {serial!r}")
        base += ["-s", serial]
    return base


def _run(argv: list[str], timeout: float) -> tuple[int, str, str, bool]:
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", False
    except subprocess.TimeoutExpired:
        return 124, "", "timeout", True
    except OSError as exc:
        return 127, "", str(exc), False


def _adb_shell(adb: list[str], command: str, timeout: float = 30.0) -> tuple[int, str, str, bool]:
    return _run(adb + ["shell", command], timeout=timeout)


def _read_prop_kb(adb: list[str], prop: str) -> int | None:
    rc, out, _, timed_out = _adb_shell(adb, f"getprop {prop}", timeout=15.0)
    if timed_out or rc != 0:
        return None
    match = re.search(r"(\d+)\s*([kmg])b?", out.strip(), re.IGNORECASE)
    if not match:
        return None
    value = int(match.group(1))
    unit = match.group(2).lower()
    if unit == "k":
        return value
    if unit == "m":
        return value * 1024
    return value * 1024 * 1024


def _parse_dalvik_heap_kb(text: str) -> int | None:
    lines = text.splitlines()
    pss_idx = None
    rss_idx = None
    for i, line in enumerate(lines):
        fields = line.split()
        if not fields:
            continue
        upper = [item.upper() for item in fields]
        if "PSS" not in upper or "RSS" not in upper:
            continue
        columns = None
        if i + 1 < len(lines):
            next_fields = lines[i + 1].split()
            if len(next_fields) == len(fields) and any(
                item.upper() == "TOTAL" for item in next_fields
            ):
                columns = [
                    f"{top} {bottom}" for top, bottom in zip(fields, next_fields, strict=False)
                ]
        if columns is None:
            columns = [c.strip() for c in re.split(r"\s{2,}", line.strip()) if c.strip()]
            if len(columns) < len(fields):
                columns = fields
        normalized = [" ".join(col.split()).upper() for col in columns]
        if "PSS TOTAL" in normalized:
            pss_idx = normalized.index("PSS TOTAL")
        if "RSS TOTAL" in normalized:
            rss_idx = normalized.index("RSS TOTAL")
        break
    if pss_idx is None and rss_idx is None:
        for i, line in enumerate(lines):
            if not _DASH_LINE_RE.match(line):
                continue
            spans = [(m.start(), m.end()) for m in _DASH_RUN_RE.finditer(line)]
            if len(spans) < 2:
                continue
            headers = []
            for start, end in spans:
                words = []
                for source in lines[max(0, i - 2):i]:
                    piece = source[start:end].strip()
                    if piece:
                        words.append(piece)
                headers.append(" ".join(words).upper())
            if "PSS TOTAL" in headers:
                pss_idx = headers.index("PSS TOTAL")
            if "RSS TOTAL" in headers:
                rss_idx = headers.index("RSS TOTAL")
            break
    row = None
    for line in lines:
        match = _DALVIK_ROW_RE.match(line)
        if match:
            row = match.group(1)
            break
    if row is None:
        return None
    numbers = [int(item.replace(",", "")) for item in _NUMBER_RE.findall(row)]
    if not numbers:
        return None
    pss = None
    rss = None
    if pss_idx is not None and pss_idx < len(numbers):
        pss = numbers[pss_idx]
    if rss_idx is not None and rss_idx < len(numbers):
        rss = numbers[rss_idx]
    if pss is None and rss is None:
        pss = numbers[0]
    if rss is None:
        return pss
    if pss is None:
        return rss
    return max(pss, rss)


def _parse_pid_from_meminfo(text: str) -> str | None:
    match = _PID_HEADER_RE.search(text)
    return match.group(1) if match else None


def _parse_rss_by_process(text: str) -> dict[str, int]:
    result: dict[str, int] = {}
    index = text.find("Total RSS by process:")
    if index < 0:
        return result
    for line in text[index:].splitlines()[1:]:
        if not line.strip() or line.startswith("Total "):
            break
        match = _RSS_LINE_RE.match(line)
        if not match:
            continue
        try:
            result[match.group(2)] = int(match.group(1).replace(",", ""))
        except ValueError:
            continue
    return result


def _parse_df_available_kb(text: str) -> int | None:
    lines = [line for line in text.splitlines() if line.strip()]
    avail_idx = None
    start = None
    for i, line in enumerate(lines):
        fields = line.split()
        if "Available" in fields:
            avail_idx = fields.index("Available")
            start = i + 1
            break
    if avail_idx is None or start is None:
        return None
    for line in lines[start:]:
        fields = line.split()
        if len(fields) <= avail_idx:
            continue
        item = fields[avail_idx]
        if item.isdigit():
            return int(item)
    return None


def _device_data_free_mb(adb: list[str]) -> float | None:
    rc, out, _, timed_out = _adb_shell(adb, "df -k /data", timeout=15.0)
    if timed_out or rc != 0:
        return None
    available_kb = _parse_df_available_kb(out)
    if available_kb is None:
        return None
    return available_kb / 1024.0


def _disk_guard(adb: list[str], art_dir: str, params: dict) -> bool:
    device_free_mb = _device_data_free_mb(adb)
    if device_free_mb is None or device_free_mb < params["device_min_free_mb"]:
        return False
    try:
        host_free_mb = shutil.disk_usage(art_dir).free / (1024.0 * 1024.0)
    except OSError:
        return False
    return host_free_mb >= params["host_min_free_mb"]


def _pidof(adb: list[str], name: str) -> str:
    rc, out, _, timed_out = _adb_shell(adb, f"pidof {name}", timeout=15.0)
    if rc == 0 and not timed_out:
        for item in out.split():
            if item.isdigit():
                return item
    return ""


def _resolve_pid(adb: list[str], proc: str, pid_hints: dict[str, str]) -> str:
    name = _SYSTEM_SERVER if proc == _SYSTEM_SERVER else proc
    pid = _pidof(adb, name)
    if pid:
        return pid
    return pid_hints.get(proc, "")


def _stat_size(adb: list[str], remote: str) -> int | None:
    rc, out, _, timed_out = _adb_shell(adb, f"stat -c %s {remote}", timeout=15.0)
    if timed_out or rc != 0:
        return None
    text = out.strip()
    return int(text) if text.isdigit() else None


def _wait_stable_size(adb: list[str], remote: str) -> int | None:
    deadline = time.monotonic() + _STABLE_SIZE_MAX_WAIT_S
    last = None
    same = 0
    while time.monotonic() < deadline:
        size = _stat_size(adb, remote)
        if size is not None and size > 0:
            if last is not None and size == last:
                same += 1
                if same >= _STABLE_SIZE_POLLS:
                    return size
            else:
                last = size
                same = 1
        else:
            last = None
            same = 0
        time.sleep(_STABLE_SIZE_INTERVAL_S)
    return None


def _dump_hprof(
    adb: list[str],
    proc: str,
    pid: str,
    art_dir: str,
    paths: dict,
) -> tuple[bool, str]:
    job = _safe_segment(paths["job_id"])
    epoch = _safe_segment(paths["epoch"])
    ts_compact = datetime.now().strftime("%Y%m%d_%H%M%S")
    ts_file = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    safe_proc = _safe_proc_name(proc)
    remote = f"/data/local/tmp/stp_leak_{job}_{epoch}_{ts_compact}_{pid}.hprof"
    tmp_local = Path(art_dir) / f".leak_{safe_proc}_{ts_file}.hprof.tmp"
    final_local = Path(art_dir) / f"leak_{safe_proc}_{ts_file}.hprof"
    target = pid if proc == _SYSTEM_SERVER else proc
    try:
        rc, _, _, timed_out = _adb_shell(
            adb, f"am dumpheap {target} {remote}", timeout=_DUMP_TIMEOUT_S
        )
        if timed_out or rc != 0:
            return False, "dump_failed"
        size = _wait_stable_size(adb, remote)
        if size is None:
            return False, "dump_size_unstable"
        try:
            if tmp_local.exists():
                tmp_local.unlink()
        except OSError:
            pass
        rc, _, _, timed_out = _run(
            adb + ["pull", remote, str(tmp_local)], timeout=_PULL_TIMEOUT_S
        )
        if timed_out or rc != 0 or not tmp_local.is_file():
            return False, "pull_failed"
        if tmp_local.stat().st_size != size:
            return False, "pull_size_mismatch"
        try:
            with open(tmp_local, "rb+") as fh:
                head = fh.read(64)
                os.fsync(fh.fileno())
        except OSError:
            return False, "verify_failed"
        if b"JAVA PROFILE" not in head:
            return False, "header_invalid"
        os.replace(tmp_local, final_local)
        _fsync_dir(final_local.parent)
        return True, final_local.name
    finally:
        _adb_shell(adb, f"rm -f {remote}", timeout=15.0)
        try:
            if tmp_local.exists():
                tmp_local.unlink()
        except OSError:
            pass


def _scan_logcat_early(adb: list[str]) -> str | None:
    rc, out, _, timed_out = _adb_shell(
        adb, "logcat -d -b main,system -v brief -t 400", timeout=30.0
    )
    if timed_out or rc != 0:
        return None
    match = _LOGCAT_EARLY_RE.search(out)
    return match.group(0) if match else None


def _scan_ipc_systemui_restart(log_dir: str, state: dict) -> bool:
    path = Path(log_dir) / _IPC_FILE_NAME
    last_ts = int(state.get("ipc_last_ts_ms") or 0)
    max_ts = last_ts
    found = False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        ts = obj.get("ts_unix_ms")
        if not isinstance(ts, int) or isinstance(ts, bool):
            continue
        if ts > max_ts:
            max_ts = ts
        event = obj.get("event")
        if isinstance(event, str) and event == "systemui_restarted" and ts > last_ts:
            found = True
    if max_ts > last_ts:
        state["ipc_last_ts_ms"] = max_ts
    return found


def _append_heap_series(
    art_dir: Path,
    proc: str,
    heap_kb: int,
    target_kb: int,
    level: int,
    early: str | None,
    restarted: int,
    pid_changed: int,
) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pct = 100.0 * heap_kb / float(target_kb) if target_kb > 0 else 0.0
    if proc == _SYSTEM_SERVER or proc == _LAUNCHER_PACKAGE:
        line = (
            f"{stamp} | heap={heap_kb // 1024}MB | pct={pct:.1f}% | "
            f"target={target_kb // 1024}MB | level=L{level}"
        )
    else:
        line = (
            f"{stamp} | proc={proc} heap={heap_kb // 1024}MB | pct={pct:.1f}% | "
            f"target={target_kb // 1024}MB | level=L{level}"
        )
    if early:
        line += f" | early={early}"
    line += (
        f" | systemui_restarted_by_4c={restarted}"
        f" | systemui_pid_changed={pid_changed}"
    )
    _try_append_line(art_dir / _HEAP_SERIES_FILES[proc], line)


def _cleanup_stale_leaks(adb: list[str]) -> int:
    rc, out, _, timed_out = _adb_shell(adb, "ls -1 /data/local/tmp", timeout=15.0)
    if timed_out or rc != 0:
        return 0
    names = [
        line.strip()
        for line in out.splitlines()
        if line.strip().startswith("stp_leak_") and line.strip().endswith(".hprof")
    ]
    if not names:
        return 0
    rc, out, _, timed_out = _adb_shell(adb, "date +%s", timeout=10.0)
    if not timed_out and rc == 0 and out.strip().isdigit():
        device_now = int(out.strip())
    else:
        device_now = int(time.time())
    stale: list[tuple[str, str]] = []
    for name in names:
        remote = f"/data/local/tmp/{name}"
        rc, out, _, timed_out = _adb_shell(
            adb, f"stat -c '%Y %s' {remote}", timeout=15.0
        )
        if timed_out or rc != 0:
            continue
        parts = out.strip().split()
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        mtime = int(parts[0])
        if device_now - mtime > _STALE_LEAK_AGE_SECONDS:
            stale.append((remote, parts[1]))
    if not stale:
        return 0
    time.sleep(_STABLE_SIZE_INTERVAL_S)
    removed = 0
    for remote, first_size in stale:
        rc, out, _, timed_out = _adb_shell(adb, f"stat -c %s {remote}", timeout=15.0)
        if timed_out or rc != 0 or out.strip() != first_size:
            continue
        rc, _, _, timed_out = _adb_shell(adb, f"rm -f {remote}", timeout=15.0)
        if rc == 0 and not timed_out:
            removed += 1
    return removed


def _trigger_dump(
    adb: list[str],
    proc: str,
    reason: str,
    params: dict,
    state: dict,
    paths: dict,
    art_dir: str,
    heap_pct: float | None,
    ignore_cooldown: bool,
    gate_repeat: bool,
    now: float,
    pid_hints: dict[str, str],
) -> dict:
    outcome = {"proc": proc, "route": reason, "result": ""}
    cooldown = (
        params["ss_rss_cooldown_seconds"]
        if proc == _SYSTEM_SERVER
        else params["app_cooldown_seconds"]
    )
    last = float(state["last_dump_at"].get(proc, 0.0) or 0.0)
    if not ignore_cooldown and (now - last) < cooldown:
        outcome["result"] = "cooldown"
        return outcome
    if gate_repeat and params["repeat_gain_pp"] > 0 and heap_pct is not None:
        prev_peak = state["peak_pct"].get(proc)
        if prev_peak is not None and (heap_pct - float(prev_peak)) < params["repeat_gain_pp"]:
            outcome["result"] = "repeat_gate"
            return outcome
    if not _disk_guard(adb, art_dir, params):
        outcome["result"] = "disk_guard"
        return outcome
    pid = _resolve_pid(adb, proc, pid_hints)
    if not pid:
        outcome["result"] = "pid_not_found"
        return outcome
    ok, detail = _dump_hprof(adb, proc, pid, art_dir, paths)
    if not ok:
        outcome["result"] = detail
        return outcome
    state["last_dump_at"][proc] = now
    if heap_pct is not None:
        prev_peak = state["peak_pct"].get(proc)
        state["peak_pct"][proc] = (
            max(float(prev_peak), heap_pct) if prev_peak is not None else heap_pct
        )
    state["dump_count"] = int(state["dump_count"]) + 1
    outcome["result"] = "dumped"
    outcome["file"] = detail
    outcome["pid"] = pid
    return outcome


def _run_tick() -> tuple[bool, str, dict]:
    params = _parse_params(_read_params())
    paths = _resolve_paths()
    adb = _adb_base()
    art_dir = Path(paths["art_dir"])
    art_dir.mkdir(parents=True, exist_ok=True)
    state_path = Path(paths["state_path"])
    state = _load_state(state_path)
    now = time.time()

    restarted = _scan_ipc_systemui_restart(paths["log_dir"], state)
    systemui_pid = _pidof(adb, "com.android.systemui")
    previous_systemui_pid = state.get("systemui_pid") or ""
    pid_changed = bool(
        previous_systemui_pid
        and systemui_pid
        and previous_systemui_pid != systemui_pid
    )
    if systemui_pid and systemui_pid != previous_systemui_pid:
        state["systemui_pid"] = systemui_pid
    restarted_flag = 1 if restarted else 0
    changed_flag = 1 if pid_changed else 0

    ss_target_kb = _read_prop_kb(adb, "dalvik.vm.heapsize") or _FALLBACK_HEAP_TARGET_KB
    app_target_kb = (
        _read_prop_kb(adb, "dalvik.vm.heapgrowthlimit") or _FALLBACK_HEAP_TARGET_KB
    )

    rc, meminfo_out, _, timed_out = _adb_shell(adb, "dumpsys meminfo", timeout=60.0)
    meminfo_ok = (not timed_out) and rc == 0 and bool(meminfo_out.strip())
    rss_map = _parse_rss_by_process(meminfo_out) if meminfo_ok else {}

    heap_kb: dict[str, int] = {}
    pid_hints: dict[str, str] = {}
    for proc in _MONITORED:
        name = _SYSTEM_MEMINFO_NAME if proc == _SYSTEM_SERVER else proc
        rc, out, _, timed_out = _adb_shell(
            adb, f"dumpsys meminfo {name}", timeout=45.0
        )
        if timed_out or rc != 0 or not out.strip():
            continue
        kb = _parse_dalvik_heap_kb(out)
        if kb is not None:
            heap_kb[proc] = kb
        pid = _parse_pid_from_meminfo(out)
        if pid:
            pid_hints[proc] = pid
            if proc == _SYSTEM_SERVER:
                pid_hints[_SYSTEM_SERVER] = pid

    pct_map: dict[str, float] = {}
    level_map: dict[str, int] = {}
    for proc, kb in heap_kb.items():
        target_kb = ss_target_kb if proc == _SYSTEM_SERVER else app_target_kb
        pct = 100.0 * kb / float(target_kb) if target_kb > 0 else 0.0
        pct_map[proc] = pct
        if pct >= params["tier2_pct"]:
            level_map[proc] = 2
        elif pct >= params["tier1_pct"]:
            level_map[proc] = 1
        else:
            level_map[proc] = 0

    early_signal = _scan_logcat_early(adb) if pct_map else None
    effective_reset = min(params["reset_pct"], params["tier1_pct"])

    if rss_map:
        rss_parts: list[str] = []
        ss_rss = rss_map.get("system")
        launcher_rss = rss_map.get(_LAUNCHER_PACKAGE)
        if ss_rss is not None:
            rss_parts.append(f"system={ss_rss / 1024.0:.1f}MB")
        if launcher_rss is not None:
            rss_parts.append(f"launcher={launcher_rss / 1024.0:.1f}MB")
        for pkg in sorted(_APP_PACKAGES):
            if pkg == _LAUNCHER_PACKAGE:
                continue
            rss_kb = rss_map.get(pkg)
            if rss_kb is not None:
                rss_parts.append(f"{pkg.split('.')[-1]}={rss_kb / 1024.0:.1f}MB")
        if rss_parts:
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _try_append_line(
                art_dir / _RSS_SERIES_FILE,
                f"{stamp} | " + "; ".join(rss_parts)
                + f" | systemui_restarted_by_4c={restarted_flag}"
                + f" | systemui_pid_changed={changed_flag}",
            )

    outcomes: list[dict] = []
    dumped: list[str] = []
    for proc in _MONITORED:
        if proc not in pct_map:
            continue
        pct = pct_map[proc]
        kb = heap_kb[proc]
        target_kb = ss_target_kb if proc == _SYSTEM_SERVER else app_target_kb
        prev_level = int(state["levels"].get(proc, 0))
        level = level_map[proc]
        if pct < effective_reset:
            if prev_level != 0:
                state["levels"][proc] = 0
                prev_level = 0

        _append_heap_series(
            art_dir, proc, kb, target_kb, level, early_signal,
            restarted_flag, changed_flag,
        )

        if level > prev_level:
            outcome = _trigger_dump(
                adb, proc, "heap_level", params, state, paths, str(art_dir),
                pct, True, False, now, pid_hints,
            )
            outcomes.append(outcome)
            if outcome["result"] == "dumped":
                state["levels"][proc] = level
                dumped.append(proc)
            continue

        if not early_signal or pct < effective_reset:
            continue
        if proc == _SYSTEM_SERVER:
            last = float(state["last_dump_at"].get(proc, 0.0) or 0.0)
            if (now - last) >= params["ss_early_cooldown_seconds"]:
                outcome = _trigger_dump(
                    adb, proc, "logcat_early", params, state, paths, str(art_dir),
                    pct, True, True, now, pid_hints,
                )
                outcomes.append(outcome)
                if outcome["result"] == "dumped":
                    dumped.append(proc)
        elif pct >= params["early_signal_min_pct"]:
            outcome = _trigger_dump(
                adb, proc, "logcat_early", params, state, paths, str(art_dir),
                pct, False, True, now, pid_hints,
            )
            outcomes.append(outcome)
            if outcome["result"] == "dumped":
                dumped.append(proc)

    for proc in _MONITORED:
        name = _SYSTEM_MEMINFO_NAME if proc == _SYSTEM_SERVER else proc
        rss_kb = rss_map.get(name)
        if rss_kb is None or rss_kb < params["rss_threshold_kb"]:
            continue
        outcome = _trigger_dump(
            adb, proc, "rss", params, state, paths, str(art_dir),
            None, False, False, now, pid_hints,
        )
        outcomes.append(outcome)
        if outcome["result"] == "dumped":
            dumped.append(proc)

    stale_removed = _cleanup_stale_leaks(adb)
    _save_state(state_path, state)

    results = [outcome["result"] for outcome in outcomes]
    if dumped:
        decision = "dumped"
    elif any(result not in ("cooldown", "repeat_gate") for result in results):
        decision = next(
            result for result in results if result not in ("cooldown", "repeat_gate")
        )
    elif "cooldown" in results:
        decision = "cooldown"
    elif "repeat_gate" in results:
        decision = "repeat_gate"
    elif not meminfo_ok and not heap_kb:
        decision = "meminfo_unavailable"
    elif not heap_kb and not rss_map:
        decision = "no_data"
    else:
        decision = "no_trigger"

    metrics = {
        "decision": decision,
        "dumped": dumped,
        "dumps_total": int(state["dump_count"]),
        "systemui_restarted_by_4c": bool(restarted),
        "systemui_pid_changed": bool(pid_changed),
        "levels": {
            proc: int(level_map[proc]) for proc in _MONITORED if proc in level_map
        },
        "heap_pct": {
            proc: round(pct_map[proc], 1) for proc in _MONITORED if proc in pct_map
        },
        "stale_removed": stale_removed,
    }
    if dumped:
        message = "dumped " + ", ".join(dumped)
    else:
        message = f"no hprof dump ({decision})"
    return True, message, metrics


def main() -> int:
    try:
        success, message, metrics = _run_tick()
    except ParamError as exc:
        _emit_result(False, f"invalid parameter: {exc}", {"decision": "invalid_param"})
        return 1
    except Exception as exc:  # noqa: BLE001 - 顶层统一输出结构化错误
        _emit_result(False, f"error: {exc}", {"decision": "error"})
        return 1
    _emit_result(success, message, metrics)
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
