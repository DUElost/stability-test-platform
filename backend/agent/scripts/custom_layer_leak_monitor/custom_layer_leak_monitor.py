# -*- coding: utf-8 -*-
"""Stage 4C SurfaceFlinger 图层泄漏监测脚本：趋势曲线与 11 文件原子快照。

每个 4C tick 独立进程执行一次，跨 tick 状态原子持久化在
``$STP_LOG_DIR/.custom_4c_state/custom_layer_leak_monitor_<step_key>.json``
（绝不写入 ``$STP_CUSTOM_ARTIFACT_DIR``）。

行为摘要：
1. 解析 ``dumpsys SurfaceFlinger --list``（兼容 ``RequestedLayerState{...}`` 行）
   得到图层数，解析 ``dumpsys window windows``（``^\\s+Window\\b``）得到窗口数；
2. 每拍向 ``$STP_CUSTOM_ARTIFACT_DIR/surfaceflinger_layers.txt`` 追加趋势行；
3. 当 ``layers >= layer_threshold``（默认 3500）、距上次抓拍超过
   ``cooldown_seconds``（默认 300）且较上次抓拍基线增量 ``>= layer_growth_delta``
   （默认 200；首次抓拍无基线）时，在点前缀临时目录写齐 11 个文件后原子改名
   ``layer_snap_<YYYYMMDD_HHMMSS>/``：
   ``sflist.txt``、``sf_full.txt``、``windows.txt``、``meminfo_proc.txt``
   （``cat /proc/meminfo``）、``df_data.txt``、``meminfo_system.txt``、
   ``meminfo_com.android.launcher3.txt``、``meminfo_com.android.systemui.txt``、
   ``meminfo_com.android.settings.txt``、``logcat_tail.txt``、``meta.txt``；
   目标进程不存在或命令失败时写入空注释占位，严格保证 11 文件齐全且无 ``.tmp`` 残留。

STP_STEP_PARAMS schema:
    layer_threshold      int 0..1000000，默认 3500
    cooldown_seconds     int 0..604800，默认 300
    layer_growth_delta   int 0..1000000，默认 200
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
_SCRIPT_NAME = "custom_layer_leak_monitor"
_SAFE_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_WINDOW_LINE_RE = re.compile(r"^\s+Window\b")
_LAYER_TREND_FILE = "surfaceflinger_layers.txt"
_LAYER_RECORD_MARKER = "RequestedLayerState{"

_DEFAULT_LAYER_THRESHOLD = 3500
_DEFAULT_COOLDOWN_SECONDS = 300
_DEFAULT_LAYER_GROWTH_DELTA = 200

_SNAPSHOT_MEMINFO_FILES = (
    ("meminfo_system.txt", "dumpsys meminfo system", "system"),
    (
        "meminfo_com.android.launcher3.txt",
        "dumpsys meminfo com.android.launcher3",
        "com.android.launcher3",
    ),
    (
        "meminfo_com.android.systemui.txt",
        "dumpsys meminfo com.android.systemui",
        "com.android.systemui",
    ),
    (
        "meminfo_com.android.settings.txt",
        "dumpsys meminfo com.android.settings",
        "com.android.settings",
    ),
)
_SNAPSHOT_COMMANDS = (
    ("meminfo_proc.txt", "cat /proc/meminfo"),
    ("df_data.txt", "df -k /data"),
    ("logcat_tail.txt", "logcat -d -b main,system,events,crash -v threadtime -t 500"),
)
_SNAPSHOT_FILE_NAMES = frozenset(
    {
        "sflist.txt",
        "sf_full.txt",
        "windows.txt",
        "meminfo_proc.txt",
        "df_data.txt",
        "meminfo_system.txt",
        "meminfo_com.android.launcher3.txt",
        "meminfo_com.android.systemui.txt",
        "meminfo_com.android.settings.txt",
        "logcat_tail.txt",
        "meta.txt",
    }
)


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


def _parse_params(raw: dict) -> dict:
    return {
        "layer_threshold": _as_int(
            raw.get("layer_threshold"),
            "layer_threshold",
            0,
            1000000,
            _DEFAULT_LAYER_THRESHOLD,
        ),
        "cooldown_seconds": _as_int(
            raw.get("cooldown_seconds"),
            "cooldown_seconds",
            0,
            604800,
            _DEFAULT_COOLDOWN_SECONDS,
        ),
        "layer_growth_delta": _as_int(
            raw.get("layer_growth_delta"),
            "layer_growth_delta",
            0,
            1000000,
            _DEFAULT_LAYER_GROWTH_DELTA,
        ),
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
        "last_snap_at": 0.0,
        "last_snap_layers": None,
        "snapshot_count": 0,
    }


def _load_state(path: Path) -> dict:
    defaults = _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return defaults
    if not isinstance(raw, dict):
        return defaults
    last_snap_at = raw.get("last_snap_at", 0.0)
    last_snap_layers = raw.get("last_snap_layers")
    snapshot_count = raw.get("snapshot_count", 0)
    if (
        not isinstance(last_snap_at, (int, float))
        or isinstance(last_snap_at, bool)
        or last_snap_at < 0
    ):
        return defaults
    if last_snap_layers is not None:
        if (
            not isinstance(last_snap_layers, int)
            or isinstance(last_snap_layers, bool)
            or last_snap_layers < 0
        ):
            return defaults
    if (
        not isinstance(snapshot_count, int)
        or isinstance(snapshot_count, bool)
        or snapshot_count < 0
    ):
        return defaults
    return {
        "version": 1,
        "last_snap_at": float(last_snap_at),
        "last_snap_layers": last_snap_layers,
        "snapshot_count": snapshot_count,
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


def _count_layers(text: str) -> int:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return 0
    if any(_LAYER_RECORD_MARKER in line for line in lines):
        records = sum(line.count(_LAYER_RECORD_MARKER) for line in lines)
        plain = sum(1 for line in lines if _LAYER_RECORD_MARKER not in line)
        return records + plain
    return len(lines)


def _count_windows(text: str) -> int:
    return sum(1 for line in text.splitlines() if _WINDOW_LINE_RE.match(line))


def _read_windows(adb: list[str]) -> tuple[int, str]:
    for command in ("dumpsys window windows", "dumpsys window"):
        rc, out, _, timed_out = _adb_shell(adb, command, timeout=30.0)
        if timed_out or rc != 0 or not out.strip():
            continue
        count = _count_windows(out)
        if count > 0:
            return count, out
    return 0, ""


def _capture_command(adb: list[str], command: str, timeout: float = 60.0) -> tuple[bool, str, int]:
    rc, out, _, timed_out = _adb_shell(adb, command, timeout=timeout)
    if timed_out:
        return False, "# command timed out\n", 124
    if rc != 0 or not out.strip():
        return False, f"# command failed or empty (rc={rc})\n", rc
    return True, out, rc


def _capture_meminfo(adb: list[str], command: str, pkg: str) -> str:
    ok, out, rc = _capture_command(adb, command, timeout=60.0)
    if not ok:
        return out
    if "no process found" in out.lower():
        return f"# process not running: {pkg}\n"
    return out


def _write_snapshot_file(path: Path, content: str) -> None:
    data = content.encode("utf-8", errors="replace")
    with open(path, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _create_snapshot(
    adb: list[str],
    art_dir: Path,
    paths: dict,
    params: dict,
    layers: int,
    windows: int,
    sflist_text: str,
) -> str:
    stamp = datetime.now()
    dir_name = f"layer_snap_{stamp.strftime('%Y%m%d_%H%M%S')}"
    tmp_dir = Path(
        tempfile.mkdtemp(prefix=".layer_snap_", suffix=".tmp", dir=str(art_dir))
    )
    try:
        _write_snapshot_file(tmp_dir / "sflist.txt", sflist_text)
        _, sf_text, _ = _capture_command(adb, "dumpsys SurfaceFlinger", timeout=60.0)
        _write_snapshot_file(tmp_dir / "sf_full.txt", sf_text)
        win_ok, win_text, win_rc = _capture_command(
            adb, "dumpsys window windows", timeout=60.0
        )
        if not win_ok:
            alt_ok, alt_text, _ = _capture_command(
                adb, "dumpsys window", timeout=60.0
            )
            if alt_ok:
                win_text = alt_text
            else:
                win_text = f"# command failed or empty (rc={win_rc})\n"
        _write_snapshot_file(tmp_dir / "windows.txt", win_text)
        for filename, command in _SNAPSHOT_COMMANDS:
            _, text, _ = _capture_command(adb, command, timeout=60.0)
            _write_snapshot_file(tmp_dir / filename, text)
        for filename, command, pkg in _SNAPSHOT_MEMINFO_FILES:
            _write_snapshot_file(tmp_dir / filename, _capture_meminfo(adb, command, pkg))
        meta_lines = [
            f"device={_env_str('STP_DEVICE_SERIAL', '')}",
            f"captured_at={stamp.strftime('%Y-%m-%d %H:%M:%S')}",
            f"layers={layers}",
            f"windows={windows}",
            f"threshold={params['layer_threshold']}",
            f"cooldown_seconds={params['cooldown_seconds']}",
            f"layer_growth_delta={params['layer_growth_delta']}",
        ]
        _write_snapshot_file(tmp_dir / "meta.txt", "\n".join(meta_lines) + "\n")
        present = {entry.name for entry in tmp_dir.iterdir()}
        if present != _SNAPSHOT_FILE_NAMES:
            raise OSError(
                f"snapshot file set mismatch: {sorted(present)}"
            )
        final_dir = art_dir / dir_name
        if final_dir.exists():
            shutil.rmtree(final_dir)
        os.rename(tmp_dir, final_dir)
        _fsync_dir(art_dir)
        return dir_name
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def _run_tick() -> tuple[bool, str, dict]:
    params = _parse_params(_read_params())
    paths = _resolve_paths()
    adb = _adb_base()
    art_dir = Path(paths["art_dir"])
    art_dir.mkdir(parents=True, exist_ok=True)
    state_path = Path(paths["state_path"])
    state = _load_state(state_path)
    now = time.time()

    rc, sflist_out, _, timed_out = _adb_shell(
        adb, "dumpsys SurfaceFlinger --list", timeout=30.0
    )
    if timed_out or rc != 0 or not sflist_out.strip():
        return (
            True,
            "SurfaceFlinger layer list unavailable",
            {
                "decision": "layer_unavailable",
                "layers": 0,
                "threshold": params["layer_threshold"],
            },
        )

    layers = _count_layers(sflist_out)
    windows, _ = _read_windows(adb)
    trend_ok = _try_append_line(
        art_dir / _LAYER_TREND_FILE,
        f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | "
        f"layers={layers} | windows={windows}",
    )

    base_metrics = {
        "layers": layers,
        "windows": windows,
        "threshold": params["layer_threshold"],
        "layer_growth_delta": params["layer_growth_delta"],
        "trend_written": trend_ok,
    }

    if layers < params["layer_threshold"]:
        metrics = dict(base_metrics)
        metrics["decision"] = "below_threshold"
        return True, f"layers={layers} below threshold", metrics

    last_snap_at = float(state["last_snap_at"])
    cooldown_seconds = params["cooldown_seconds"]
    if last_snap_at > 0 and (now - last_snap_at) < cooldown_seconds:
        metrics = dict(base_metrics)
        metrics["decision"] = "cooldown"
        metrics["cooldown_remaining_seconds"] = int(
            max(0.0, cooldown_seconds - (now - last_snap_at))
        )
        return True, "layer snapshot in cooldown", metrics

    last_snap_layers = state["last_snap_layers"]
    if (
        last_snap_layers is not None
        and (layers - int(last_snap_layers)) < params["layer_growth_delta"]
    ):
        metrics = dict(base_metrics)
        metrics["decision"] = "growth_below_delta"
        metrics["last_snap_layers"] = int(last_snap_layers)
        return True, "layer growth below delta", metrics

    try:
        dir_name = _create_snapshot(
            adb, art_dir, paths, params, layers, windows, sflist_out
        )
    except OSError as exc:
        metrics = dict(base_metrics)
        metrics["decision"] = "snapshot_failed"
        metrics["error"] = str(exc)[:160]
        return True, "layer snapshot failed", metrics

    state["last_snap_at"] = now
    state["last_snap_layers"] = layers
    state["snapshot_count"] = int(state["snapshot_count"]) + 1
    _save_state(state_path, state)

    metrics = dict(base_metrics)
    metrics["decision"] = "snapshot"
    metrics["snapshot_dir"] = dir_name
    metrics["snapshot_count"] = int(state["snapshot_count"])
    return True, f"layer snapshot {dir_name}", metrics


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
