"""Bugreport export — aligned with export_bugreport_for_timestamp (#4521)."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

from .paths import resolve_bugreport_subdir
from .timestamp import format_timestamp_for_filename, parse_timestamp, to_utc

logger = logging.getLogger(__name__)

DEFAULT_BUGREPORT_MAX_EVENT_AGE_SECONDS = 900
DEFAULT_BUGREPORT_DEVICE_DEBOUNCE_SECONDS = 30

_cooldown_lock = threading.Lock()
_last_export_ts: Dict[Tuple[str, ...], float] = {}


def _parse_non_negative_int(raw_value: Optional[str], env_name: str, default: int) -> int:
    raw = (raw_value or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "bugreport_env_invalid name=%s value=%r falling back to %d",
            env_name, raw, default,
        )
        return default
    return max(0, value)


def resolve_bugreport_max_event_age_seconds() -> int:
    """Resolve max event age (seconds) allowed for live bugreport capture.

    ``0`` (or negative env value) disables the freshness gate.
    """
    return _parse_non_negative_int(
        os.getenv("STP_BUGREPORT_MAX_EVENT_AGE_SECONDS"),
        "STP_BUGREPORT_MAX_EVENT_AGE_SECONDS",
        DEFAULT_BUGREPORT_MAX_EVENT_AGE_SECONDS,
    )


def resolve_bugreport_device_debounce_seconds() -> int:
    """Resolve short per-device physical debounce (seconds) between dumpstates.

    ``0`` (or negative env value) disables the per-device debounce while keeping
    per-``(serial, subtype, pkg)`` cooldown active.
    """
    return _parse_non_negative_int(
        os.getenv("STP_BUGREPORT_DEVICE_DEBOUNCE_SECONDS"),
        "STP_BUGREPORT_DEVICE_DEBOUNCE_SECONDS",
        DEFAULT_BUGREPORT_DEVICE_DEBOUNCE_SECONDS,
    )


def _compute_event_age_seconds(
    timestamp_str: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Compute ``now - event_ts`` in seconds when ``timestamp_str`` is parseable.

    Returns ``None`` if the timestamp cannot be parsed (e.g. pre-formatted
    filename stamps) so callers never falsely discard live events.
    """
    parsed = parse_timestamp(timestamp_str)
    if parsed is None:
        return None
    if parsed.tzinfo is not None:
        event_utc = to_utc(parsed)
        if event_utc is None:
            return None
        if now is None:
            ref_utc = datetime.now(timezone.utc)
        elif now.tzinfo is not None:
            ref_utc = now.astimezone(timezone.utc)
        else:
            ref_utc = now.replace(tzinfo=timezone.utc)
        return (ref_utc - event_utc).total_seconds()

    ref_local = now.replace(tzinfo=None) if now is not None else datetime.now()
    return (ref_local - parsed).total_seconds()


def _build_cooldown_keys(
    serial: str,
    *,
    normalized_type: str,
    event_subtype: Optional[str] = None,
    pkg_name: Optional[str] = None,
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    norm_subtype = (event_subtype or "").strip().upper() or normalized_type
    norm_pkg = (pkg_name or "").strip()
    event_key = ("event", serial, norm_subtype, norm_pkg)
    device_key = ("device", serial)
    return event_key, device_key


def _is_bugreport_in_cooldown(
    serial: str,
    *,
    normalized_type: str,
    cooldown_seconds: int,
    event_subtype: Optional[str] = None,
    pkg_name: Optional[str] = None,
    device_debounce_seconds: Optional[int] = None,
) -> bool:
    if cooldown_seconds <= 0 or not normalized_type:
        return False

    event_key, device_key = _build_cooldown_keys(
        serial,
        normalized_type=normalized_type,
        event_subtype=event_subtype,
        pkg_name=pkg_name,
    )
    raw_debounce = (
        resolve_bugreport_device_debounce_seconds()
        if device_debounce_seconds is None
        else max(0, int(device_debounce_seconds))
    )
    eff_debounce = min(raw_debounce, cooldown_seconds) if raw_debounce > 0 else 0

    now = time.time()
    with _cooldown_lock:
        last_event_ts = _last_export_ts.get(event_key)
        if last_event_ts and (now - last_event_ts) < cooldown_seconds:
            logger.info(
                "bugreport_cooldown serial=%s event=%s subtype=%s pkg=%s remaining=%ds",
                serial,
                normalized_type,
                event_key[2],
                event_key[3],
                int(cooldown_seconds - (now - last_event_ts)),
            )
            return True
        if eff_debounce > 0:
            last_device_ts = _last_export_ts.get(device_key)
            if last_device_ts and (now - last_device_ts) < eff_debounce:
                logger.info(
                    "bugreport_device_debounce serial=%s event=%s subtype=%s pkg=%s remaining=%ds",
                    serial,
                    normalized_type,
                    event_key[2],
                    event_key[3],
                    int(eff_debounce - (now - last_device_ts)),
                )
                return True
    return False


def _mark_bugreport_exported(
    serial: str,
    *,
    normalized_type: str = "",
    event_subtype: Optional[str] = None,
    pkg_name: Optional[str] = None,
) -> None:
    event_key, device_key = _build_cooldown_keys(
        serial,
        normalized_type=normalized_type,
        event_subtype=event_subtype,
        pkg_name=pkg_name,
    )
    now = time.time()
    with _cooldown_lock:
        _last_export_ts[event_key] = now
        _last_export_ts[device_key] = now


def _terminate_process(proc) -> None:
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=0.2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.2)
        except Exception:
            pass
    try:
        proc.communicate(timeout=0.2)
    except Exception:
        pass


def _run_bugreport_interruptibly(
    argv: list[str],
    *,
    timeout_seconds: int,
    stop_event: Optional[threading.Event],
):
    if stop_event is None:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    if stop_event.is_set():
        raise subprocess.TimeoutExpired(argv, timeout_seconds)

    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + max(float(timeout_seconds), 0.0)
    while True:
        if stop_event.is_set():
            _terminate_process(proc)
            raise subprocess.TimeoutExpired(argv, timeout_seconds)
        rc = proc.poll()
        if rc is not None:
            stdout, stderr = proc.communicate(timeout=0.2)
            return subprocess.CompletedProcess(
                args=argv, returncode=rc, stdout=stdout, stderr=stderr,
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_process(proc)
            raise subprocess.TimeoutExpired(argv, timeout_seconds)
        stop_event.wait(min(0.1, remaining))


def export_bugreport_for_timestamp(
    *,
    serial: str,
    timestamp_str: str,
    output_dir: Path,
    adb_path: str = "adb",
    event_type: Optional[str] = None,
    event_subtype: Optional[str] = None,
    pkg_name: Optional[str] = None,
    enabled: bool = True,
    cooldown_seconds: int = 300,
    device_debounce_seconds: Optional[int] = None,
    cooldown_event_types: Optional[set[str]] = None,
    max_event_age_seconds: Optional[int] = None,
    timeout_seconds: int = 600,
    temp_suffix: str = ".partial",
    stop_event: Optional[threading.Event] = None,
) -> bool:
    """Export adb bugreport zip named `{formatted_ts}_bugreport.zip`.

    ADR-0018 2026-06-18: output_dir 由调用方传入事件目录(local_target_dir),
    bugreport 落在 output_dir/bugreport/(或 correlated_bugreports/,由 env 控制)。

    #4521:
    - 支持 ``max_event_age_seconds`` 新鲜度门禁，超龄事件直接跳过，避免浪费 60-120s
      抓取已滚出上下文的过期 dumpstate；
    - 冷却键细化为 ``(serial, event_subtype, pkg_name)`` 并保留短整机物理防抖，
      防止单一高频必现崩溃饿死其他包名；
    - 临时文件落盘于 ``output_dir``，确认产出有效 ZIP 后才创建 ``bugreport/``
      并原子 ``os.replace``，消除失败/超时/跳过路径遗留的空目录。
    """
    if not enabled:
        return False

    cooldown_types = cooldown_event_types or {"ANR", "CRASH"}
    normalized_type = (event_type or "").strip().upper()
    event_age_s = _compute_event_age_seconds(timestamp_str)

    if (
        max_event_age_seconds is not None
        and max_event_age_seconds > 0
        and event_age_s is not None
        and event_age_s > max_event_age_seconds
    ):
        logger.info(
            "bugreport_stale_skipped serial=%s event=%s subtype=%s pkg=%s age_s=%.1f max_age_s=%d",
            serial,
            normalized_type,
            (event_subtype or "").strip().upper(),
            (pkg_name or "").strip(),
            event_age_s,
            max_event_age_seconds,
        )
        return False

    if (
        normalized_type in cooldown_types
        and _is_bugreport_in_cooldown(
            serial,
            normalized_type=normalized_type,
            cooldown_seconds=cooldown_seconds,
            event_subtype=event_subtype,
            pkg_name=pkg_name,
            device_debounce_seconds=device_debounce_seconds,
        )
    ):
        return False

    bugreport_dir = output_dir / resolve_bugreport_subdir()
    formatted_ts = format_timestamp_for_filename(timestamp_str)
    final_path = bugreport_dir / f"{formatted_ts}_bugreport.zip"
    if final_path.is_file() and final_path.stat().st_size > 0:
        logger.info("bugreport_exists path=%s", final_path.name)
        if normalized_type in cooldown_types:
            _mark_bugreport_exported(
                serial,
                normalized_type=normalized_type,
                event_subtype=event_subtype,
                pkg_name=pkg_name,
            )
        return True

    output_dir.mkdir(parents=True, exist_ok=True)
    temp_path = output_dir / f".{formatted_ts}_bugreport{temp_suffix}"
    for stale in output_dir.glob(f".{formatted_ts}_bugreport*{temp_suffix}*"):
        _safe_unlink(stale)
    if bugreport_dir.is_dir():
        for stale in bugreport_dir.glob(f"{formatted_ts}_bugreport*{temp_suffix}*"):
            _safe_unlink(stale)

    try:
        result = _run_bugreport_interruptibly(
            [adb_path, "-s", serial, "bugreport", str(temp_path)],
            timeout_seconds=timeout_seconds,
            stop_event=stop_event,
        )
    except subprocess.TimeoutExpired:
        logger.error("bugreport_timeout serial=%s", serial)
        _safe_unlink(temp_path)
        _safe_unlink(Path(f"{temp_path}.zip"))
        return False

    actual_temp = _locate_bugreport_temp_output(temp_path)
    if result.returncode != 0 or actual_temp is None:
        logger.error(
            "bugreport_failed serial=%s rc=%s stderr=%s",
            serial,
            result.returncode,
            (result.stderr or "")[:200],
        )
        _safe_unlink(temp_path)
        _safe_unlink(Path(f"{temp_path}.zip"))
        return False

    try:
        bugreport_dir.mkdir(parents=True, exist_ok=True)
        os.replace(actual_temp, final_path)
    except OSError as exc:
        logger.error("bugreport_rename_failed: %s", exc)
        _safe_unlink(actual_temp)
        _remove_dir_if_empty(bugreport_dir)
        return False

    # Clean up the alternate candidate if adb created both temp_path and temp_path.zip
    for leftover in (temp_path, Path(f"{temp_path}.zip")):
        if leftover != actual_temp:
            _safe_unlink(leftover)

    if normalized_type in cooldown_types:
        _mark_bugreport_exported(
            serial,
            normalized_type=normalized_type,
            event_subtype=event_subtype,
            pkg_name=pkg_name,
        )
    logger.info(
        "bugreport_exported serial=%s path=%s event_age_s=%s",
        serial,
        final_path.name,
        f"{event_age_s:.1f}" if event_age_s is not None else "unknown",
    )
    return True


def _has_zip_magic(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            magic = fh.read(4)
        return magic.startswith(b"PK\x03\x04") or magic.startswith(b"PK\x05\x06")
    except OSError:
        return False


def _locate_bugreport_temp_output(temp_path: Path) -> Optional[Path]:
    """Resolve adb bugreport output (device may append .zip to the given path)."""
    for candidate in (temp_path, Path(f"{temp_path}.zip")):
        if (
            candidate.is_file()
            and candidate.stat().st_size > 0
            and _has_zip_magic(candidate)
        ):
            return candidate
    return None


def _safe_unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _remove_dir_if_empty(path: Path) -> None:
    try:
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass
