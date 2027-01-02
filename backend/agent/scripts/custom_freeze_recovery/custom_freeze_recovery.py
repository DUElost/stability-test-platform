# -*- coding: utf-8 -*-
"""Stage 4C 卡态自愈脚本：QS 下拉卡死检测、精确 ``kill -TERM`` 重启与零崩溃核验。

每个 4C tick 独立进程执行一次，跨 tick 状态原子持久化在
``$STP_LOG_DIR/.custom_4c_state/custom_freeze_recovery_<step_key>.json``
（绝不写入 ``$STP_CUSTOM_ARTIFACT_DIR``）。

行为摘要：
1. 前置校验 ``getprop sys.boot_completed == "1"``，未就绪跳过（``boot_not_completed``）；
2. 卡态双判据：``dumpsys window`` 含 ``NotificationShade`` 且
   ``dumpsys activity service com.android.systemui`` 含 ``mQsExpanded=true``；
   任一命令失败/输出缺失一律 ``stuck=false``（宁可不杀也不误杀）；
3. 连续 ``confirm_count``（默认 3，范围 1..20）个卡态 tick 且距上次自愈超过
   ``cooldown_seconds``（默认 300）后：确认 root（非 root 仅在
   ``allow_root_fallback=true`` 时尝试 ``adb root``，否则 ``root_unavailable``），
   按精确 PID 执行 ``kill -TERM <pid>``，等待新 PID 重起；
4. 重启后核验零崩溃/AEE：MTK 的 ``/data/aee_exp/db_history`` 与
   ``/data/vendor/aee_exp/db_history`` 按普通文本文件直接 ``cat`` 读取（不前置
   ``[ -e ]`` 判断），比较行序列/行数/长度/SHA-256 增量；``/data/aee_exp`` 按目录
   成员比较；UNISOC 看 ``/data/ylog/uniview_exception`` 与 ``/data/ylog/uniview_event``
   目录成员；DropBox 仅统计 crash/ANR/tombstone 类标签（``system_app_strictmode``
   等非崩溃标签忽略）；文件/目录 Permission denied 或其他非零错误时置
   ``aee_verify_status="unverified"``（db_history 的 ``No such file or directory``
   视为空内容）；
5. 自愈成功/尝试后写 IPC 事件 ``$STP_LOG_DIR/custom_4c_events.jsonl``（O_APPEND、
   超 2MiB 轮转）与归档产物 ``$STP_CUSTOM_ARTIFACT_DIR/freeze_recovery_events.jsonl``；
   仅当两份事件均落盘成功才推进冷却与 ``recovery_count``。

Environment:
    STP_PARAMS_FILE / STP_STEP_PARAMS   参数 JSON（文件优先，缺失回退 env）
    STP_DEVICE_SERIAL / STP_ADB_PATH / STP_ADB_ADDR
    STP_JOB_ID / STP_EXECUTION_EPOCH / STP_STEP_ID / STP_LOG_DIR / STP_CUSTOM_ARTIFACT_DIR

STP_STEP_PARAMS schema:
    confirm_count        int  1..20，默认 3
    cooldown_seconds     int  0..604800，默认 300
    allow_root_fallback  bool 默认 false
    target_package       str  ^[A-Za-z0-9._]+$，默认 "com.android.systemui"
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_RESULT_PREFIX = "__STP_RESULT__:"
_SCRIPT_NAME = "custom_freeze_recovery"
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._]+$")
_SAFE_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_QS_EXPANDED_RE = re.compile(r"\bmQsExpanded\s*=\s*true\b")
_DROPBOX_TAG_RE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+(\S+)")
_MTK_HISTORY_FILES = (
    "/data/aee_exp/db_history",
    "/data/vendor/aee_exp/db_history",
)
_MTK_CRASH_DIRS = ("/data/aee_exp",)
_UNISOC_CRASH_DIRS = (
    "/data/ylog/uniview_exception",
    "/data/ylog/uniview_event",
)
_IPC_FILE_NAME = "custom_4c_events.jsonl"
_IPC_ROTATE_BYTES = 2 * 1024 * 1024
_ARTIFACT_EVENTS_NAME = "freeze_recovery_events.jsonl"
_RESTART_TIMEOUT_S = 8.0
_RESTART_POLL_S = 0.2
_ROOT_WAIT_S = 2.0
_DEFAULT_CONFIRM_COUNT = 3
_DEFAULT_COOLDOWN_SECONDS = 300
_DEFAULT_ALLOW_ROOT_FALLBACK = False
_DEFAULT_TARGET_PACKAGE = "com.android.systemui"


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


def _as_bool(value, name: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
    raise ParamError(f"{name} must be a boolean")


def _parse_params(raw: dict) -> dict:
    confirm_count = _as_int(
        raw.get("confirm_count"), "confirm_count", 1, 20, _DEFAULT_CONFIRM_COUNT
    )
    cooldown_seconds = _as_int(
        raw.get("cooldown_seconds"),
        "cooldown_seconds",
        0,
        604800,
        _DEFAULT_COOLDOWN_SECONDS,
    )
    allow_root_fallback = _as_bool(
        raw.get("allow_root_fallback"),
        "allow_root_fallback",
        _DEFAULT_ALLOW_ROOT_FALLBACK,
    )
    target_package = raw.get("target_package", _DEFAULT_TARGET_PACKAGE)
    if not isinstance(target_package, str):
        raise ParamError("target_package must be a string")
    target_package = target_package.strip()
    if (
        not target_package
        or len(target_package) > 128
        or target_package in (".", "..")
        or not _SAFE_NAME_RE.fullmatch(target_package)
    ):
        raise ParamError(f"invalid target_package: {target_package!r}")
    return {
        "confirm_count": confirm_count,
        "cooldown_seconds": cooldown_seconds,
        "allow_root_fallback": allow_root_fallback,
        "target_package": target_package,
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


def _append_jsonl_atomic(path: Path, record: dict) -> None:
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        existing = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""
    _atomic_write_bytes(path, (existing + line).encode("utf-8"))


def _append_ipc_event(log_dir: str, record: dict) -> None:
    path = Path(log_dir) / _IPC_FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size > _IPC_ROTATE_BYTES:
            rotated = path.with_name(path.name + ".1")
            os.replace(path, rotated)
            _fsync_dir(path.parent)
    except OSError:
        pass
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _default_state() -> dict:
    return {
        "version": 1,
        "stuck_streak": 0,
        "recovery_count": 0,
        "last_recovery_at": 0.0,
    }


def _load_state(path: Path) -> dict:
    defaults = _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return defaults
    if not isinstance(raw, dict):
        return defaults
    streak = raw.get("stuck_streak")
    count = raw.get("recovery_count")
    last = raw.get("last_recovery_at")
    if (
        not isinstance(streak, int)
        or isinstance(streak, bool)
        or streak < 0
        or not isinstance(count, int)
        or isinstance(count, bool)
        or count < 0
        or not isinstance(last, (int, float))
        or isinstance(last, bool)
        or last < 0
    ):
        return defaults
    return {
        "version": 1,
        "stuck_streak": streak,
        "recovery_count": count,
        "last_recovery_at": float(last),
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


def _is_root(adb: list[str]) -> bool:
    rc, out, _, timed_out = _adb_shell(adb, "id -u", timeout=15.0)
    return (not timed_out) and rc == 0 and out.strip() == "0"


def _ensure_root(adb: list[str], allow_root_fallback: bool) -> bool:
    if _is_root(adb):
        return True
    if not allow_root_fallback:
        return False
    _run(adb + ["root"], timeout=20.0)
    deadline = time.monotonic() + _ROOT_WAIT_S
    while True:
        if _is_root(adb):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_RESTART_POLL_S)


def _resolve_pids(adb: list[str], package: str) -> list[str]:
    pids: list[str] = []
    rc, out, _, timed_out = _adb_shell(adb, f"pidof {package}", timeout=15.0)
    if rc == 0 and not timed_out:
        for item in out.split():
            if item.isdigit() and item not in pids:
                pids.append(item)
    if pids:
        return pids
    rc, out, _, timed_out = _adb_shell(adb, "ps -A", timeout=20.0)
    if rc == 0 and not timed_out:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 9 and parts[1].isdigit() and parts[-1] == package:
                if parts[1] not in pids:
                    pids.append(parts[1])
    return pids


def _detect_platform(adb: list[str]) -> str:
    values: list[str] = []
    props = (
        "ro.board.platform",
        "ro.hardware",
        "ro.product.board",
        "ro.product.hardware",
        "ro.boot.hardware",
    )
    for prop in props:
        rc, out, _, timed_out = _adb_shell(adb, f"getprop {prop}", timeout=10.0)
        if rc == 0 and not timed_out and out.strip():
            values.append(out.strip().lower())
    joined = " ".join(values)
    if (
        any(marker in joined for marker in ("sprd", "unisoc", "spreadtrum"))
        or re.search(r"\bums\d", joined)
        or re.search(r"\b(?:sc\d{4}|t\d{3})\b", joined)
    ):
        return "unisoc"
    if re.search(r"\bmt\d{3,}", joined) or "mediatek" in joined:
        return "mtk"
    return "unknown"


def _list_dir(adb: list[str], directory: str) -> tuple[str, set[str]]:
    rc, out, err, timed_out = _adb_shell(adb, f"ls -1A {directory}", timeout=15.0)
    if not timed_out and rc == 0:
        return "present", {line.strip() for line in out.splitlines() if line.strip()}
    text = f"{out} {err}".lower()
    if any(
        marker in text
        for marker in ("no such file", "not found", "does not exist")
    ):
        return "absent", set()
    return "unreadable", set()


def _dropbox_crash_count(adb: list[str]) -> int | None:
    rc, out, _, timed_out = _adb_shell(adb, "dumpsys dropbox", timeout=30.0)
    if timed_out or rc != 0:
        return None
    count = 0
    for line in out.splitlines():
        match = _DROPBOX_TAG_RE.match(line)
        if not match:
            continue
        tag = match.group(1).lower()
        if "crash" in tag or "anr" in tag or "tombstone" in tag:
            count += 1
    return count


def _unreadable_history_snapshot() -> dict:
    return {
        "status": "unreadable",
        "lines": [],
        "line_count": 0,
        "length": 0,
        "sha256": "",
    }


def _read_history_file(adb: list[str], path: str) -> dict:
    """直接 ``cat`` 普通文本文件；不前置 ``[ -e ]`` 判断（父目录拒绝不得误判为缺失）。"""
    rc, out, err, timed_out = _adb_shell(adb, f"cat {path}", timeout=15.0)
    if timed_out:
        return _unreadable_history_snapshot()
    if rc == 0:
        text = out
        status = "present"
    else:
        message = f"{out} {err}".lower()
        if any(
            marker in message
            for marker in ("no such file", "not found", "does not exist")
        ):
            text = ""
            status = "absent"
        else:
            return _unreadable_history_snapshot()
    lines = text.splitlines()
    return {
        "status": status,
        "lines": lines,
        "line_count": len(lines),
        "length": len(text),
        "sha256": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
    }


def _history_delta(before: dict, after: dict) -> int:
    if (
        before.get("sha256") == after.get("sha256")
        and before.get("length") == after.get("length")
        and before.get("line_count") == after.get("line_count")
    ):
        return 0
    before_lines = before.get("lines") or []
    after_lines = after.get("lines") or []
    common = 0
    limit = min(len(before_lines), len(after_lines))
    while common < limit and before_lines[common] == after_lines[common]:
        common += 1
    added = [line for line in after_lines[common:] if line.strip()]
    if added:
        return len(added)
    return 1


def _take_crash_snapshot(adb: list[str]) -> dict:
    platform = _detect_platform(adb)
    if platform == "mtk":
        history_paths = _MTK_HISTORY_FILES
        dirs = _MTK_CRASH_DIRS
    elif platform == "unisoc":
        history_paths = ()
        dirs = _UNISOC_CRASH_DIRS
    else:
        history_paths = _MTK_HISTORY_FILES
        dirs = _MTK_CRASH_DIRS + _UNISOC_CRASH_DIRS
    history: dict[str, dict] = {}
    any_unreadable = False
    for path in history_paths:
        snapshot = _read_history_file(adb, path)
        if snapshot["status"] == "unreadable":
            any_unreadable = True
        history[path] = snapshot
    entries: dict[str, set[str]] = {}
    for directory in dirs:
        status, names = _list_dir(adb, directory)
        if status == "present":
            entries[directory] = names
        elif status == "unreadable":
            any_unreadable = True
    dropbox_count = _dropbox_crash_count(adb)
    if dropbox_count is None:
        any_unreadable = True
    return {
        "platform": platform,
        "readable": not any_unreadable,
        "history": history,
        "entries": entries,
        "dropbox_crash_count": dropbox_count if dropbox_count is not None else 0,
    }


def _compare_crash_snapshots(before: dict, after: dict) -> tuple[str, int | None]:
    if not before["readable"] or not after["readable"]:
        return "unverified", None
    delta = 0
    for path in sorted(set(before["history"]) | set(after["history"])):
        before_snapshot = before["history"].get(path)
        after_snapshot = after["history"].get(path)
        if before_snapshot is None or after_snapshot is None:
            continue
        delta += _history_delta(before_snapshot, after_snapshot)
    for directory, names_after in after["entries"].items():
        names_before = before["entries"].get(directory, set())
        delta += len(names_after - names_before)
    if after["dropbox_crash_count"] > before["dropbox_crash_count"]:
        delta += after["dropbox_crash_count"] - before["dropbox_crash_count"]
    if delta > 0:
        return "crash_detected", delta
    return "verified", 0


def _check_stuck(adb: list[str], package: str) -> tuple[bool, bool, bool]:
    rc1, out1, _, timed1 = _adb_shell(adb, "dumpsys window", timeout=30.0)
    has_shade = (not timed1) and rc1 == 0 and "NotificationShade" in out1
    rc2, out2, _, timed2 = _adb_shell(
        adb, f"dumpsys activity service {package}", timeout=30.0
    )
    qs_expanded = (
        (not timed2) and rc2 == 0 and bool(_QS_EXPANDED_RE.search(out2))
    )
    return (has_shade and qs_expanded), has_shade, qs_expanded


def _wait_new_pid(adb: list[str], package: str, old_pids: list[str]) -> str | None:
    old_set = set(old_pids)
    deadline = time.monotonic() + _RESTART_TIMEOUT_S
    while True:
        fresh = [pid for pid in _resolve_pids(adb, package) if pid not in old_set]
        if fresh:
            return fresh[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(_RESTART_POLL_S)


def _run_tick() -> tuple[bool, str, dict]:
    params = _parse_params(_read_params())
    paths = _resolve_paths()
    adb = _adb_base()
    state_path = Path(paths["state_path"])
    state = _load_state(state_path)
    dirty = False
    confirm_count = params["confirm_count"]
    target_package = params["target_package"]

    rc, boot_out, _, timed_out = _adb_shell(adb, "getprop sys.boot_completed", timeout=15.0)
    if timed_out or rc != 0 or boot_out.strip() != "1":
        if state["stuck_streak"] != 0:
            state["stuck_streak"] = 0
            dirty = True
        if dirty:
            _save_state(state_path, state)
        return (
            True,
            "device boot not completed; skip freeze recovery",
            {
                "decision": "boot_not_completed",
                "stuck": False,
                "stuck_streak": 0,
                "confirm_count": confirm_count,
            },
        )

    stuck, has_shade, qs_expanded = _check_stuck(adb, target_package)
    if not stuck:
        previous = state["stuck_streak"]
        if previous != 0:
            state["stuck_streak"] = 0
            dirty = True
        if dirty:
            _save_state(state_path, state)
        return (
            True,
            "no stuck state detected",
            {
                "decision": "not_stuck",
                "stuck": False,
                "stuck_streak": 0,
                "confirm_count": confirm_count,
                "notification_shade": has_shade,
                "qs_expanded": qs_expanded,
            },
        )

    streak = int(state["stuck_streak"]) + 1
    state["stuck_streak"] = streak
    dirty = True
    if streak < confirm_count:
        _save_state(state_path, state)
        return (
            True,
            f"stuck confirmed {streak}/{confirm_count}",
            {
                "decision": "confirming",
                "stuck": True,
                "stuck_streak": streak,
                "confirm_count": confirm_count,
            },
        )

    now = time.time()
    cooldown_seconds = params["cooldown_seconds"]
    last_recovery_at = float(state["last_recovery_at"])
    if last_recovery_at > 0 and (now - last_recovery_at) < cooldown_seconds:
        _save_state(state_path, state)
        return (
            True,
            "freeze recovery in cooldown",
            {
                "decision": "cooldown",
                "stuck": True,
                "stuck_streak": streak,
                "confirm_count": confirm_count,
                "cooldown_remaining_seconds": int(
                    max(0.0, cooldown_seconds - (now - last_recovery_at))
                ),
                "recovery_count": int(state["recovery_count"]),
            },
        )

    if not _ensure_root(adb, params["allow_root_fallback"]):
        _save_state(state_path, state)
        return (
            True,
            "device is not root; freeze recovery refused",
            {
                "decision": "root_unavailable",
                "stuck": True,
                "stuck_streak": streak,
                "confirm_count": confirm_count,
                "allow_root_fallback": params["allow_root_fallback"],
            },
        )

    old_pids = _resolve_pids(adb, target_package)
    if not old_pids:
        _save_state(state_path, state)
        return (
            True,
            f"process not found: {target_package}",
            {
                "decision": "pid_not_found",
                "stuck": True,
                "stuck_streak": streak,
                "confirm_count": confirm_count,
                "target_package": target_package,
            },
        )

    before_snapshot = _take_crash_snapshot(adb)
    kill_ok = False
    for pid in old_pids:
        rc, _, _, timed_out = _adb_shell(adb, f"kill -TERM {pid}", timeout=15.0)
        if rc == 0 and not timed_out:
            kill_ok = True
    if not kill_ok:
        _save_state(state_path, state)
        return (
            True,
            f"kill -TERM failed for {target_package}",
            {
                "decision": "kill_failed",
                "stuck": True,
                "stuck_streak": streak,
                "confirm_count": confirm_count,
                "old_pid": int(old_pids[0]) if old_pids[0].isdigit() else old_pids[0],
            },
        )

    old_primary = old_pids[0]
    new_pid = _wait_new_pid(adb, target_package, old_pids)
    after_snapshot = _take_crash_snapshot(adb)
    aee_status, crash_delta = _compare_crash_snapshots(before_snapshot, after_snapshot)

    if new_pid:
        event_name = "systemui_restarted"
        event_detail = f"{old_primary}->{new_pid}"
        decision = "recovered"
    else:
        event_name = "systemui_restart_timeout"
        event_detail = f"{old_primary}->none"
        decision = "restart_timeout"

    record = {
        "ts_unix_ms": int(now * 1000),
        "step_id": paths["step_id"],
        "event": event_name,
        "detail": event_detail,
    }
    artifact_ok = True
    try:
        _append_jsonl_atomic(
            Path(paths["art_dir"]) / _ARTIFACT_EVENTS_NAME, record
        )
    except OSError:
        artifact_ok = False
    ipc_ok = True
    try:
        _append_ipc_event(paths["log_dir"], record)
    except OSError:
        ipc_ok = False

    metrics = {
        "decision": decision,
        "stuck": True,
        "stuck_streak": 0 if (artifact_ok and ipc_ok) else streak,
        "confirm_count": confirm_count,
        "old_pid": int(old_primary) if old_primary.isdigit() else old_primary,
        "new_pid": (int(new_pid) if (new_pid and new_pid.isdigit()) else (new_pid or "")),
        "kill_signal": "TERM",
        "aee_verify_status": aee_status,
        "crash_delta": crash_delta,
    }

    if not artifact_ok:
        _save_state(state_path, state)
        metrics["decision"] = "artifact_write_failed"
        return True, "freeze recovery artifact write failed", metrics
    if not ipc_ok:
        _save_state(state_path, state)
        metrics["decision"] = "ipc_write_failed"
        return True, "freeze recovery IPC event write failed", metrics

    state["last_recovery_at"] = now
    state["recovery_count"] = int(state["recovery_count"]) + 1
    state["stuck_streak"] = 0
    _save_state(state_path, state)
    metrics["recovery_count"] = int(state["recovery_count"])

    if new_pid:
        message = f"systemui restarted {old_primary}->{new_pid}"
    else:
        message = f"systemui did not restart after kill of {old_primary}"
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
