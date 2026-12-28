"""SocketIO control command handler extracted from ``main`` (#736).

``main`` still creates late-bound runtime objects (coordinator / heartbeat /
scheduler / job_runner_state) and fills ``ControlHandlerDeps`` before
registering the handler. Reload / abort / scan_now logic lives here so it can
be unit-tested without importing the process entrypoint.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

from .config import BASE_DIR
from .event_uploader import EventUploader
from .evidence_uploader import EvidenceUploader
from .compat_supply_uploader import CompatSupplyUploader
from .log_archiver import LogArchiver
from .scan_runner import ScanRunner
from .script_packages import PackageUnavailable, inject_required_tools, resolve_script_path
from .settings import reset_agent_settings_caches
from .unisoc_scan_runner import UnisocScanRunner
from .upload_manager import UploadManager
from .usb_net_manager import (
    UsbNetLedger,
    confirm_usbnet_session_settled,
    teardown_usbnet_session,
)

logger = logging.getLogger(__name__)

# 设备页批量「滑动留痕」：硬编码两条 settings，不接受任意 shell。
# 两条都在 Settings.System：框架读点是 InputSettingsObserver（android15-release
# services/core/java/com/android/server/input/InputSettingsObserver.java:75/77 注册
# Settings.System.getUriFor(...)，:182/:187 经 getBoolean(Settings.System.*) 取值）。
# SettingsProvider 对任意 namespace 的任意 key 都接受写入，写错表不会报错只会静默不生效，
# 所以这里必须与框架读点一致，不能凭 Settings.Secure 的直觉分表（#3578 回归 #3179）。
_SWIPE_TRAIL_SETTINGS = (("system", "show_touches"), ("system", "pointer_location"))
_SWIPE_TRAIL_ADB_TIMEOUT_S = 10

# 设备页批量「快捷设备关机」：严格白名单仅允许执行 setprop sys.powerctl shutdown。
_SHUTDOWN_ADB_TIMEOUT_S = 15
_SHUTDOWN_MAX_WORKERS = 8

# 设备页批量「快捷跳过 OOBE」/「设备静音」/「批量开关 USB 供网」：严格白名单仅允许执行脚本库中的对应包。
_SKIP_OOBE_SCRIPT_NAME = "oobe_skip"
_SKIP_OOBE_SCRIPT_TIMEOUT_S = 90
_SKIP_OOBE_MAX_WORKERS = 8

_DEVICE_SILENCE_SCRIPT_NAME = "device_silence"
_DEVICE_SILENCE_SCRIPT_TIMEOUT_S = 90
_DEVICE_SILENCE_MAX_WORKERS = 8

_USBNET_BULK_SCRIPTS = {
    "enable": "setup_network",
    "disable": "teardown_network",
}
_USBNET_BULK_TIMEOUT_S = 90
_USBNET_BULK_MAX_WORKERS = 2


@dataclass
class ControlHandlerDeps:
    """Late-bound runtime objects filled by ``main`` after construction order."""

    job_runner_state: Any = None
    coordinator: Any = None
    operation_scheduler: Any = None
    heartbeat_thread: Any = None


def parse_abort_job_ids(payload: Dict[str, Any]) -> List[int]:
    """Parse abort command payload into job ids (#805-2).

    A malformed id must not abort the whole control handler — otherwise other
    jobs in the same batch never get their abort signal. Skip invalid entries
    and keep the valid ones.
    """
    raw_job_ids = payload.get("job_ids")
    candidates: List[Any] = []
    if isinstance(raw_job_ids, list):
        candidates = list(raw_job_ids)
    elif payload.get("job_id") is not None:
        candidates = [payload["job_id"]]
    job_ids: List[int] = []
    for raw in candidates:
        try:
            job_ids.append(int(raw))
        except (TypeError, ValueError):
            logger.warning("control_abort_invalid_job_id raw=%r", raw)
    return job_ids


# Back-compat alias for tests that imported the private name from ``main``.
_parse_abort_job_ids = parse_abort_job_ids


def reload_runtime_env(env_file: Path | None = None) -> bool:
    """Reload the Agent EnvironmentFile for runtime-reconfigurable settings."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        logger.warning("control_reload_config_dotenv_unavailable")
        return False

    path = env_file or (BASE_DIR / ".env")
    if not path.is_file():
        logger.warning("control_reload_config_env_missing path=%s", path)
        return False
    loaded = bool(load_dotenv(path, override=True))
    logger.info("control_reload_config_env_loaded path=%s loaded=%s", path, loaded)
    return loaded


# Back-compat alias.
_reload_runtime_env = reload_runtime_env


def _set_device_swipe_trail(
    *,
    adb_path: str,
    serials: Any,
    enabled: Any,
) -> Dict[str, Any]:
    """Toggle show_touches + pointer_location on listed serials (whitelist)."""
    if not isinstance(serials, list) or not serials:
        return {"ok": False, "error": "serials must be a non-empty list"}
    if not isinstance(enabled, bool):
        return {"ok": False, "error": "enabled must be a bool"}

    value = "1" if enabled else "0"
    results: List[Dict[str, Any]] = []
    for raw in serials:
        if not isinstance(raw, str) or not raw.strip():
            results.append({"serial": raw, "ok": False, "error": "invalid serial"})
            continue
        serial = raw.strip()
        try:
            for namespace, key in _SWIPE_TRAIL_SETTINGS:
                completed = subprocess.run(
                    [
                        adb_path,
                        "-s",
                        serial,
                        "shell",
                        "settings",
                        "put",
                        namespace,
                        key,
                        value,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=_SWIPE_TRAIL_ADB_TIMEOUT_S,
                    check=False,
                )
                if completed.returncode != 0:
                    err = (completed.stderr or completed.stdout or "").strip()
                    raise RuntimeError(err or f"adb exit {completed.returncode}")
            results.append({"serial": serial, "ok": True})
        except subprocess.TimeoutExpired:
            results.append({"serial": serial, "ok": False, "error": "timeout"})
        except Exception as exc:  # noqa: BLE001 — per-serial failure must not abort batch
            results.append({"serial": serial, "ok": False, "error": str(exc)[:200]})

    logger.info(
        "control_set_device_swipe_trail enabled=%s total=%d ok=%d",
        enabled,
        len(results),
        sum(1 for r in results if r.get("ok")),
    )
    return {"ok": True, "results": results}


def _shutdown_devices(
    *,
    adb_path: str,
    serials: Any,
) -> Dict[str, Any]:
    """Run whitelisted ``adb shell setprop sys.powerctl shutdown`` on listed serials."""
    if not isinstance(serials, list) or not serials:
        return {"ok": False, "error": "serials must be a non-empty list"}

    def _run_one(serial: str) -> Dict[str, Any]:
        try:
            completed = subprocess.run(
                [adb_path, "-s", serial, "shell", "setprop", "sys.powerctl", "shutdown"],
                capture_output=True,
                text=True,
                timeout=_SHUTDOWN_ADB_TIMEOUT_S,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            if completed.returncode != 0:
                err = (completed.stderr or completed.stdout or "").strip()
                raise RuntimeError(err or f"adb exit {completed.returncode}")
            return {"serial": serial, "ok": True}
        except subprocess.TimeoutExpired:
            return {"serial": serial, "ok": False, "error": "timeout"}
        except Exception as exc:  # noqa: BLE001 — per-serial failure must not abort batch
            return {"serial": serial, "ok": False, "error": str(exc)[:200]}

    results: List[Optional[Dict[str, Any]]] = [None] * len(serials)
    valid_items: List[tuple[int, str]] = []
    for idx, raw in enumerate(serials):
        if not isinstance(raw, str) or not raw.strip():
            results[idx] = {"serial": raw, "ok": False, "error": "invalid serial"}
        else:
            valid_items.append((idx, raw.strip()))

    if len(valid_items) == 1:
        idx, serial = valid_items[0]
        results[idx] = _run_one(serial)
    elif valid_items:
        workers = min(_SHUTDOWN_MAX_WORKERS, len(valid_items))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="device-shutdown") as pool:
            futures = [(idx, pool.submit(_run_one, serial)) for idx, serial in valid_items]
            for idx, future in futures:
                results[idx] = future.result()

    final_results: List[Dict[str, Any]] = [r for r in results if r is not None]
    logger.info(
        "control_shutdown_devices total=%d ok=%d",
        len(final_results),
        sum(1 for r in final_results if r.get("ok")),
    )
    return {"ok": True, "results": final_results}


def _parse_packaged_script_json(
    stdout: str, stderr: str, *, default_error: str
) -> tuple[Optional[Dict[str, Any]], bool, Optional[str]]:
    """Parse stdout tail JSON from a packaged Agent script."""
    for line in reversed((stdout or "").splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "success" in parsed:
            ok = parsed.get("success") is True
            err = None if ok else str(parsed.get("error_message") or default_error)[:200]
            return parsed, ok, err
    err = (stderr or stdout or default_error).strip()[:200]
    return None, False, err


def _parse_oobe_skip_output(stdout: str, stderr: str) -> tuple[bool, Optional[str]]:
    """解析 oobe_skip.py stdout 尾行 JSON；协议约定退出码为 0 时仍以 success 字段判成败。"""
    _parsed, ok, err = _parse_packaged_script_json(
        stdout, stderr, default_error="invalid oobe_skip output"
    )
    return ok, err


def _resolve_whitelisted_package(
    script: Any,
    *,
    expected_name: str,
    adb_path: str,
) -> tuple[Optional[SimpleNamespace], Optional[Any], Optional[Dict[str, str]], Optional[str]]:
    """Validate script descriptor, resolve cached package, and prepare shared subprocess env."""
    if not isinstance(script, dict):
        return None, None, None, f"invalid {expected_name} script descriptor"

    name = script.get("name")
    version = script.get("version")
    nfs_path = script.get("nfs_path")
    package_sha256 = script.get("package_sha256")
    script_type = script.get("script_type") or "python"
    if (
        name != expected_name
        or not isinstance(version, str)
        or not version.strip()
        or not isinstance(nfs_path, str)
        or not nfs_path.strip()
        or not isinstance(package_sha256, str)
        or not package_sha256.strip()
        or script_type != "python"
    ):
        return None, None, None, f"invalid {expected_name} script descriptor"

    entry = SimpleNamespace(
        name=expected_name,
        version=version.strip(),
        nfs_path=nfs_path.strip(),
        package_sha256=package_sha256.strip(),
    )
    try:
        resolved = resolve_script_path(entry)
    except PackageUnavailable as exc:
        return None, None, None, f"script package unavailable: {exc}"

    base_env = os.environ.copy()
    base_env.update(
        {
            "STP_ADB_PATH": adb_path,
            "STP_SCRIPT_SOURCE": resolved.source,
        }
    )
    agent_dir = Path(__file__).resolve().parent
    dual_prefix = f"{str(agent_dir)}{os.pathsep}{str(agent_dir.parent)}"
    existing_py = base_env.get("PYTHONPATH", "")
    base_env["PYTHONPATH"] = (
        dual_prefix if not existing_py else f"{dual_prefix}{os.pathsep}{existing_py}"
    )
    tool_error = inject_required_tools(Path(resolved.cwd), base_env)
    if tool_error:
        return None, None, None, tool_error
    return entry, resolved, base_env, None


def _set_device_silence(
    *,
    adb_path: str,
    serials: Any,
    script: Any,
    params: Any,
) -> Dict[str, Any]:
    """Run packaged script-library ``device_silence`` on listed serials (strict whitelist)."""
    if not isinstance(serials, list) or not serials:
        return {"ok": False, "error": "serials must be a non-empty list"}
    if params is None:
        step_params: Dict[str, Any] = {}
    elif isinstance(params, dict):
        step_params = params
    else:
        return {"ok": False, "error": "params must be a dict"}
    if "enabled" not in step_params or not isinstance(step_params.get("enabled"), bool):
        return {"ok": False, "error": "params.enabled must be a bool"}

    entry, resolved, base_env, resolve_err = _resolve_whitelisted_package(
        script, expected_name=_DEVICE_SILENCE_SCRIPT_NAME, adb_path=adb_path
    )
    if resolve_err or entry is None or resolved is None or base_env is None:
        return {"ok": False, "error": resolve_err or "script unavailable"}

    base_env["STP_STEP_PARAMS"] = json.dumps(step_params, ensure_ascii=False)

    def _run_one(serial: str) -> Dict[str, Any]:
        env = dict(base_env)
        env["STP_DEVICE_SERIAL"] = serial
        try:
            completed = subprocess.run(
                [sys.executable, resolved.path],
                env=env,
                cwd=resolved.cwd or None,
                capture_output=True,
                text=True,
                timeout=_DEVICE_SILENCE_SCRIPT_TIMEOUT_S,
                check=False,
            )
            _parsed, ok, err = _parse_packaged_script_json(
                completed.stdout or "",
                completed.stderr or "",
                default_error="invalid device_silence output",
            )
            if completed.returncode != 0:
                if ok:
                    err = (
                        completed.stderr or completed.stdout or f"exit {completed.returncode}"
                    ).strip()[:200]
                return {
                    "serial": serial,
                    "ok": False,
                    "error": err or f"exit {completed.returncode}",
                }
            if ok:
                return {"serial": serial, "ok": True}
            return {
                "serial": serial,
                "ok": False,
                "error": err or "device_silence failed",
            }
        except subprocess.TimeoutExpired:
            return {"serial": serial, "ok": False, "error": "timeout"}
        except Exception as exc:  # noqa: BLE001 — per-serial failure must not abort batch
            return {"serial": serial, "ok": False, "error": str(exc)[:200]}

    results: List[Optional[Dict[str, Any]]] = [None] * len(serials)
    valid_items: List[tuple[int, str]] = []
    for idx, raw in enumerate(serials):
        if not isinstance(raw, str) or not raw.strip():
            results[idx] = {"serial": raw, "ok": False, "error": "invalid serial"}
        else:
            valid_items.append((idx, raw.strip()))

    if len(valid_items) == 1:
        idx, serial = valid_items[0]
        results[idx] = _run_one(serial)
    elif valid_items:
        workers = min(_DEVICE_SILENCE_MAX_WORKERS, len(valid_items))
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="device-silence"
        ) as pool:
            futures = [(idx, pool.submit(_run_one, serial)) for idx, serial in valid_items]
            for idx, future in futures:
                results[idx] = future.result()

    final_results: List[Dict[str, Any]] = [r for r in results if r is not None]
    logger.info(
        "control_set_device_silence version=%s enabled=%s total=%d ok=%d",
        entry.version,
        step_params.get("enabled"),
        len(final_results),
        sum(1 for r in final_results if r.get("ok")),
    )
    return {
        "ok": True,
        "script_version": entry.version,
        "results": final_results,
    }


def _skip_device_oobe(
    *,
    adb_path: str,
    serials: Any,
    script: Any,
    params: Any,
) -> Dict[str, Any]:
    """Run packaged script-library ``oobe_skip`` on listed serials (strict whitelist)."""
    if not isinstance(serials, list) or not serials:
        return {"ok": False, "error": "serials must be a non-empty list"}
    if params is None:
        step_params: Dict[str, Any] = {}
    elif isinstance(params, dict):
        step_params = params
    else:
        return {"ok": False, "error": "params must be a dict"}

    entry, resolved, base_env, resolve_err = _resolve_whitelisted_package(
        script, expected_name=_SKIP_OOBE_SCRIPT_NAME, adb_path=adb_path
    )
    if resolve_err or entry is None or resolved is None or base_env is None:
        return {"ok": False, "error": resolve_err or "script unavailable"}

    base_env["STP_STEP_PARAMS"] = json.dumps(step_params, ensure_ascii=False)

    def _run_one(serial: str) -> Dict[str, Any]:
        env = dict(base_env)
        env["STP_DEVICE_SERIAL"] = serial
        try:
            completed = subprocess.run(
                [sys.executable, resolved.path],
                env=env,
                cwd=resolved.cwd or None,
                capture_output=True,
                text=True,
                timeout=_SKIP_OOBE_SCRIPT_TIMEOUT_S,
                check=False,
            )
            ok, err = _parse_oobe_skip_output(
                completed.stdout or "",
                completed.stderr or "",
            )
            if completed.returncode != 0:
                if ok:
                    err = (completed.stderr or completed.stdout or f"exit {completed.returncode}").strip()[:200]
                return {"serial": serial, "ok": False, "error": err or f"exit {completed.returncode}"}
            if ok:
                return {"serial": serial, "ok": True}
            return {"serial": serial, "ok": False, "error": err or "oobe_skip failed"}
        except subprocess.TimeoutExpired:
            return {"serial": serial, "ok": False, "error": "timeout"}
        except Exception as exc:  # noqa: BLE001 — per-serial failure must not abort batch
            return {"serial": serial, "ok": False, "error": str(exc)[:200]}

    results: List[Optional[Dict[str, Any]]] = [None] * len(serials)
    valid_items: List[tuple[int, str]] = []
    for idx, raw in enumerate(serials):
        if not isinstance(raw, str) or not raw.strip():
            results[idx] = {"serial": raw, "ok": False, "error": "invalid serial"}
        else:
            valid_items.append((idx, raw.strip()))

    if len(valid_items) == 1:
        idx, serial = valid_items[0]
        results[idx] = _run_one(serial)
    elif valid_items:
        workers = min(_SKIP_OOBE_MAX_WORKERS, len(valid_items))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="oobe-skip") as pool:
            futures = [(idx, pool.submit(_run_one, serial)) for idx, serial in valid_items]
            for idx, future in futures:
                results[idx] = future.result()

    final_results: List[Dict[str, Any]] = [r for r in results if r is not None]
    logger.info(
        "control_skip_device_oobe version=%s total=%d ok=%d",
        entry.version,
        len(final_results),
        sum(1 for r in final_results if r.get("ok")),
    )
    return {"ok": True, "script_version": entry.version, "results": final_results}


def _bulk_usb_net(
    *,
    adb_path: str,
    host_id: str,
    api_url: str,
    action: Any,
    script: Any,
    items: Any,
) -> Dict[str, Any]:
    """Run packaged ``setup_network`` / ``teardown_network`` for manual ``usb_net`` batch."""
    expected_name = _USBNET_BULK_SCRIPTS.get(str(action or "").strip().lower())
    if not expected_name:
        return {"ok": False, "error": f"invalid bulk_usb_net action: {action!r}"}
    if not isinstance(items, list) or not items:
        return {"ok": False, "error": "items must be a non-empty list"}

    entry, resolved, base_env, resolve_err = _resolve_whitelisted_package(
        script, expected_name=expected_name, adb_path=adb_path
    )
    if resolve_err or entry is None or resolved is None or base_env is None:
        return {"ok": False, "error": resolve_err or "script unavailable"}

    if host_id:
        base_env["STP_HOST_ID"] = str(host_id)
    if api_url:
        base_env["STP_API_URL"] = str(api_url)

    def _run_item(item: Dict[str, Any]) -> Dict[str, Any]:
        serial = str(item.get("serial") or "").strip()
        if not serial:
            return {"serial": item.get("serial"), "ok": False, "error": "invalid serial"}
        env = dict(base_env)
        env["STP_DEVICE_SERIAL"] = serial
        if item.get("device_id") is not None:
            env["STP_DEVICE_ID"] = str(item["device_id"])
        step_params = item.get("params") if isinstance(item.get("params"), dict) else {}
        env["STP_STEP_PARAMS"] = json.dumps(step_params, ensure_ascii=False)
        net_sess = item.get("network_session")
        if isinstance(net_sess, dict):
            env["STP_NETWORK_SESSION"] = json.dumps(net_sess, ensure_ascii=False)

        def _recover_failed_enable() -> tuple[bool, Optional[Dict[str, Any]]]:
            if not serial:
                return False, None
            sess_meta = net_sess if isinstance(net_sess, dict) else {}
            raw_sid = item.get("session_id") if item.get("session_id") is not None else sess_meta.get("session_id")
            raw_gen = item.get("generation") if item.get("generation") is not None else sess_meta.get("generation")
            if raw_sid is None or raw_gen is None:
                return False, None
            try:
                td = teardown_usbnet_session(
                    adb_path=adb_path,
                    serial=serial,
                    session_id=int(raw_sid),
                    generation=int(raw_gen),
                    usb_devpath=str(sess_meta.get("usb_devpath") or "") or None,
                    prior_wifi_on=(
                        str(sess_meta.get("prior_wifi_on"))
                        if sess_meta.get("prior_wifi_on") is not None
                        else None
                    ),
                    prior_root_uid=(
                        str(sess_meta.get("prior_root_uid"))
                        if sess_meta.get("prior_root_uid") is not None
                        else None
                    ),
                    root_elevated_by_session=(
                        bool(sess_meta.get("root_elevated_by_session"))
                        if sess_meta.get("root_elevated_by_session") is not None
                        else None
                    ),
                )
            except Exception as rec_exc:  # noqa: BLE001 — unverified fallback stays RELEASING
                logger.warning("control_bulk_usb_net_rollback_failed serial=%s err=%s", serial, rec_exc)
                return False, None
            ev = td.get("evidence") if isinstance(td, dict) and isinstance(td.get("evidence"), dict) else None
            return bool(isinstance(td, dict) and td.get("success") is True), ev

        try:
            completed = subprocess.run(
                [sys.executable, resolved.path],
                env=env,
                cwd=resolved.cwd or None,
                capture_output=True,
                text=True,
                timeout=_USBNET_BULK_TIMEOUT_S,
                check=False,
            )
            parsed, ok, err = _parse_packaged_script_json(
                completed.stdout or "",
                completed.stderr or "",
                default_error=f"{expected_name} failed",
            )
            if completed.returncode != 0 and ok:
                ok = False
                err = (completed.stderr or completed.stdout or f"exit {completed.returncode}").strip()[:200]
            res: Dict[str, Any] = {
                "serial": serial,
                "device_id": item.get("device_id"),
                "session_id": item.get("session_id"),
                "generation": item.get("generation"),
                "ok": bool(ok),
            }
            if not ok:
                res["error"] = err or f"{expected_name} failed"
            if isinstance(parsed, dict):
                if isinstance(parsed.get("metrics"), dict):
                    res["metrics"] = parsed["metrics"]
                if isinstance(parsed.get("evidence"), dict):
                    res["evidence"] = parsed["evidence"]
                if parsed.get("disarm_result") is not None:
                    res["disarm_result"] = parsed["disarm_result"]
            if action == "enable" and not ok:
                parsed_metrics = res.get("metrics") if isinstance(res.get("metrics"), dict) else {}
                if parsed_metrics.get("rollback_clean") is True:
                    res["rollback_clean"] = True
                    if "evidence" not in res and isinstance(parsed_metrics.get("rollback_evidence"), dict):
                        res["evidence"] = parsed_metrics["rollback_evidence"]
                else:
                    rb_ok, rb_ev = _recover_failed_enable()
                    res["rollback_clean"] = rb_ok
                    if rb_ev is not None:
                        res["evidence"] = rb_ev
            return res
        except subprocess.TimeoutExpired:
            res = {
                "serial": serial,
                "device_id": item.get("device_id"),
                "session_id": item.get("session_id"),
                "generation": item.get("generation"),
                "ok": False,
                "error": "timeout",
            }
            if action == "enable":
                rb_ok, rb_ev = _recover_failed_enable()
                res["rollback_clean"] = rb_ok
                if rb_ev is not None:
                    res["evidence"] = rb_ev
            return res
        except Exception as exc:  # noqa: BLE001 — per-serial failure must not abort batch
            res = {
                "serial": serial,
                "device_id": item.get("device_id"),
                "session_id": item.get("session_id"),
                "generation": item.get("generation"),
                "ok": False,
                "error": str(exc)[:200],
            }
            if action == "enable":
                rb_ok, rb_ev = _recover_failed_enable()
                res["rollback_clean"] = rb_ok
                if rb_ev is not None:
                    res["evidence"] = rb_ev
            return res

    results: List[Optional[Dict[str, Any]]] = [None] * len(items)
    valid_indices: List[int] = []
    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            results[idx] = {"serial": None, "ok": False, "error": "invalid item"}
        else:
            valid_indices.append(idx)

    if len(valid_indices) == 1:
        idx = valid_indices[0]
        results[idx] = _run_item(items[idx])
    elif valid_indices:
        workers = min(_USBNET_BULK_MAX_WORKERS, len(valid_indices))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="usbnet-bulk") as pool:
            futures = [(idx, pool.submit(_run_item, items[idx])) for idx in valid_indices]
            for idx, future in futures:
                results[idx] = future.result()

    final_results = [r for r in results if r is not None]
    logger.info(
        "control_bulk_usb_net action=%s version=%s total=%d ok=%d",
        action,
        entry.version,
        len(final_results),
        sum(1 for r in final_results if r.get("ok")),
    )
    return {"ok": True, "script_version": entry.version, "results": final_results}


def build_control_handler(
    *,
    deps: ControlHandlerDeps,
    mq_producer: Any,
    host_id: str,
    api_url: str,
    agent_secret: str,
    adb_path: str,
    local_db: Any,
    active_jobs_lock: Any,
    active_job_ids: Any,
    ensure_adb_server: Callable[[str], bool],
) -> Callable[[dict], Optional[dict]]:
    """Return the SocketIO control handler closed over startup wiring."""

    def handle_control(data: dict) -> Optional[dict]:
        command = data.get("command", "")
        payload = data.get("payload", {})
        if command == "backpressure":
            limit_str = payload.get("log_rate_limit")
            limit = None
            if limit_str and str(limit_str) not in ("None", "null", ""):
                try:
                    limit = int(limit_str)
                except ValueError:
                    pass
            mq_producer.set_log_rate_limit(limit)
        elif command == "abort":
            # #805-2：坏 id 不得中断整个 handler（否则同批其它 job 的 abort 丢失）。
            job_ids = parse_abort_job_ids(payload)
            force = bool(payload.get("force"))
            for job_id in job_ids:
                # ADR-0026 Step 5b: signal abort FIRST so _is_aborted()
                # returns True, THEN cancel the permit waiter. If cancel
                # fires first, the waiter sees PermitDenied before the
                # abort flag is set, retries, and re-acquires the permit.
                # ADR-0065: force=true 立即杀临界区进程组；普通 abort 保 grant。
                job_runner_state = deps.job_runner_state
                if job_runner_state is not None:
                    requested = job_runner_state.request_abort(job_id, force=force, from_control=True)
                else:
                    requested = False
                deps.coordinator.cancel_waiting_job(job_id)
                logger.info(
                    "control_abort job_id=%s requested=%s force=%s",
                    job_id,
                    requested,
                    force,
                )
        elif command == "archive_now":
            arch = LogArchiver.instance()
            if arch.is_configured():
                threading.Thread(
                    target=lambda: arch.scan_once(grace_seconds=0.0),
                    name="archive-now",
                    daemon=True,
                ).start()
                logger.info(
                    "control_archive_now triggered by backend — scan_once(grace=0) "
                    "clamped to min grace floor",
                )
            else:
                logger.warning("control_archive_now_skipped: archiver not configured")
        elif command == "scan_now":
            if (
                "fact_round_id" in payload
                and (type(payload["fact_round_id"]) is not int or payload["fact_round_id"] <= 0)
            ) or (
                "spill_inputs" in payload
                and ("fact_round_id" not in payload or not isinstance(payload["spill_inputs"], list))
            ) or (
                "host_device_serials" in payload
                and (
                    "fact_round_id" not in payload
                    or not isinstance(payload["host_device_serials"], list)
                )
            ):
                logger.warning("control_scan_now_invalid_round_payload")
                return {"ok": False, "error": "invalid scan round payload"}
            plan_run_id = payload.get("plan_run_id")
            is_final = bool(payload.get("is_final", False))
            if not plan_run_id:
                logger.warning("control_scan_now_missing_plan_run_id")
                return {"ok": False, "error": "missing plan_run_id"}

            round_args = {
                key: payload[key]
                for key in ("fact_round_id", "spill_inputs", "platform", "host_device_serials")
                if key in payload
            }
            ScanRunner.enqueue_scan_now(
                int(plan_run_id),
                host_id,
                is_final=is_final,
                device_serials=payload.get("device_serials") or [],
                run_date_stamps=payload.get("run_date_stamps") or [],
                **round_args,
            )
            logger.info(
                "control_scan_now_triggered plan_run=%d final=%s serials=%s stamps=%s",
                plan_run_id,
                is_final,
                payload.get("device_serials") or [],
                payload.get("run_date_stamps") or [],
            )
        elif command == "reload_config":
            env_reloaded = reload_runtime_env()
            # ADR-0042 P1：`.env` 重读后必须清 Settings 缓存，否则新值被旧缓存吞掉。
            reset_agent_settings_caches()
            with active_jobs_lock:
                active_count = len(active_job_ids)
            if active_count == 0:
                adb_reconciled = ensure_adb_server(adb_path)
            else:
                # 对齐心跳自动修复语义（heartbeat_thread.py 要求 active_count==0）：
                # 收敛 ADB 会重启目标端口 server、全量重注册 USB，运行中 job 的
                # adb 会话会被打断。活跃期间跳过，留待无 job 窗口或 Agent 重启生效。
                adb_reconciled = False
                logger.warning(
                    "control_reload_config_skip_adb_reconcile active=%d "
                    "— 活跃作业期间跳过 ADB 收敛",
                    active_count,
                )
            ScanRunner.instance().configure(force=True)
            UnisocScanRunner.instance().configure(force=True)
            UploadManager.instance().configure(force=True)
            reloaded_api_url = (os.getenv("API_URL") or api_url).rstrip("/")
            reloaded_agent_secret = os.getenv("AGENT_SECRET") or agent_secret
            EventUploader.instance().configure(
                api_url=reloaded_api_url,
                agent_secret=reloaded_agent_secret,
                host_id=str(host_id),
                force=True,
            )
            EventUploader.instance().start()
            EvidenceUploader.instance().configure(
                api_url=reloaded_api_url,
                agent_secret=reloaded_agent_secret,
                host_id=str(host_id),
                force=True,
            )
            EvidenceUploader.instance().start()
            CompatSupplyUploader.instance().configure(
                api_url=reloaded_api_url,
                agent_secret=reloaded_agent_secret,
                host_id=str(host_id),
                force=True,
            )
            CompatSupplyUploader.instance().start()
            operation_cap = deps.operation_scheduler.reload_from_env()
            # #2086：心跳/协调域的节奏旋钮原先只在构造时取值——reload 打印 done
            # 但运行中的值不变。实例级 re-apply 补上（缓存已在上面清过）。
            deps.heartbeat_thread.reload_from_settings()
            deps.coordinator.reload_from_settings()
            runner_ok = ScanRunner.instance().is_configured()
            uploader_ok = UploadManager.instance().is_configured()
            logger.info(
                "control_reload_config_done env_reloaded=%s adb_reconciled=%s "
                "scan_runner=%s upload_manager=%s "
                "max_concurrent_operations=%d",
                env_reloaded,
                adb_reconciled,
                runner_ok,
                uploader_ok,
                operation_cap,
            )
        elif command == "list_log_signal_dead_letters":
            # #302: RPC 回传最近死信清单（经 SocketIO ack）。
            try:
                limit = int(payload.get("limit") or 100)
            except (TypeError, ValueError):
                limit = 100
            return {
                "dead_letters": local_db.get_log_signal_dead_letters(limit=limit),
            }
        elif command == "replay_log_signal_dead_letter":
            # #302: 重置死信行重新入队（next drain tick 拉取重发）。
            row_id = payload.get("row_id")
            if not isinstance(row_id, int) or row_id <= 0:
                return {"ok": False, "error": "invalid row_id"}
            replayed = local_db.replay_log_signal_dead_letter(row_id)
            logger.info(
                "control_replay_log_signal_dead_letter row_id=%d replayed=%s",
                row_id,
                replayed,
            )
            return {"ok": replayed, "row_id": row_id}
        elif command == "replay_dle_register_dead_letter":
            # #1204: DLE create 意图死信回放——重置 dead_letter/attempts，
            # 下一 drain tick 重新补建（中心升级/漂移窗口过后恢复）。
            event_id = payload.get("event_id")
            if not isinstance(event_id, str) or not event_id:
                return {"ok": False, "error": "invalid event_id"}
            replayed = local_db.replay_dle_register_dead_letter(event_id)
            logger.info(
                "control_replay_dle_register_dead_letter event_id=%s replayed=%s",
                event_id,
                replayed,
            )
            return {"ok": replayed, "event_id": event_id}
        elif command == "set_device_swipe_trail":
            return _set_device_swipe_trail(
                adb_path=adb_path,
                serials=payload.get("serials"),
                enabled=payload.get("enabled"),
            )
        elif command == "set_device_silence":
            return _set_device_silence(
                adb_path=adb_path,
                serials=payload.get("serials"),
                script=payload.get("script"),
                params=payload.get("params"),
            )
        elif command == "skip_device_oobe":
            return _skip_device_oobe(
                adb_path=adb_path,
                serials=payload.get("serials"),
                script=payload.get("script"),
                params=payload.get("params"),
            )
        elif command == "shutdown_devices":
            return _shutdown_devices(
                adb_path=adb_path,
                serials=payload.get("serials"),
            )
        elif command == "bulk_usb_net":
            return _bulk_usb_net(
                adb_path=adb_path,
                host_id=str(host_id),
                api_url=api_url,
                action=payload.get("action"),
                script=payload.get("script"),
                items=payload.get("items"),
            )
        elif command == "usbnet_settlement_confirm":
            sessions = payload.get("sessions")
            if not isinstance(sessions, list):
                return {"ok": False, "error": "sessions must be a list"}
            ledger = UsbNetLedger()
            settled = 0
            for row in sessions:
                if not isinstance(row, dict):
                    continue
                raw_sid = row.get("session_id")
                raw_gen = row.get("generation")
                if raw_sid is None or raw_gen is None:
                    continue
                try:
                    sid_i = int(raw_sid)
                    gen_i = int(raw_gen)
                except (TypeError, ValueError):
                    continue
                serial_s = str(row.get("serial") or "").strip() or None
                if confirm_usbnet_session_settled(
                    ledger,
                    session_id=sid_i,
                    generation=gen_i,
                    serial=serial_s,
                    require_local_confirmed=True,
                ):
                    settled += 1
            logger.info(
                "control_usbnet_settlement_confirm requested=%d settled=%d",
                len(sessions),
                settled,
            )
            return {"ok": True, "settled": settled}
        else:
            logger.warning("unknown_control_command: %s", command)
            return {"ok": False, "error": f"unknown command: {command}"}
        # P2-4 / #298: 单向 control（scan_now 等）须回 {"ok": true}，
        # call_agent_control 据此判定已送达；RPC 分支已在上方显式 return。
        return {"ok": True}

    return handle_control
