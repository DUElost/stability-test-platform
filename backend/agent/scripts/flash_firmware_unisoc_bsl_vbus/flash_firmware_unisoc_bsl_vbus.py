#!/usr/bin/env python3
"""Flash one Unisoc (SPRD) device via BSL/FDL2 with VBUS power-cycle entry (no ADB).

This is the isolated VBUS branch of the Unisoc BSL script family.  The existing
``flash_firmware_unisoc_bsl`` family and ``spd_dump`` tool remain unchanged for
the ADB ``adb reboot autoloader`` path.  This family targets a powered-off device
whose slot is mapped in ``/etc/stp-agent/usb-power-slots.json``:

1. Resolve firmware explicitly (``firmware_dir`` or ``family`` + ``version`` /
   ``model``); the device is powered off, so no ADB identity/battery read is done.
2. Load the strict flash specification from source ``images/plan.json``.
3. Validate the slot mapping and host wrapper capability, then take the shared
   host flash lock and the ADR-0065 critical-section guard.
4. Power the slot off, wait ``vbus_off_settle_seconds``, launch the isolated
   ``spd_dump_vbus --vbus-entry`` tool, then power the slot on.  The tool performs
   the full-speed PC-tool handshake (10x 0x7e -> 0x00d4 -> step2 packet ->
   0x0081 SPRD4:AutoD), waits for high-speed re-enumeration, sends BSL CONNECT,
   and runs the existing Scheme 2 FDL1/FDL2 + write_part + reset sequence.
5. On any failure after power-on (including SIGTERM/SIGINT/SIGHUP while the
   critical flash phase is active), first terminate/reap ``spd_dump_vbus``,
   isolate the slot by powering it off again, and write a host isolation marker
   (``usb-power-isolated/<serial>.json``) exposed through heartbeat
   ``capacity.usb_power_isolated``.  Signals before power-on or after post-flash
   verification must not touch slot power.
6. After reset, wait for ADB ``sys.boot_completed=1`` and verify
   ``manifest.version_prop`` / build type / incremental / root; a successful
   verification clears the isolation marker.  OOBE skipping and the post-flash
   device check are pipeline steps (``oobe_skip`` / ``check_device``) in the
   product template.

STP agent script contract:
    env  STP_DEVICE_SERIAL          target serial (required)
         STP_ADB_PATH               default "adb" (post-flash verification)
         STP_SPD_DUMP_VBUS_DIR      registered tool package root (requires_tools spd_dump_vbus)
         STP_NFS_ROOT               default "/mnt/stp-aee"
         STP_FLASH_FIRMWARE_ROOT    optional override for {STP_NFS_ROOT}/firmware
         STP_FLASH_FIRMWARE_VERSION optional override for version
         STP_STEP_PARAMS            JSON params
    out  one JSON line on stdout: {success, skipped, metrics|error_message}
    log  "PROGRESS {json}" lines on stderr

STP_STEP_PARAMS schema:
    trigger_mode             : str  required, must be "vbus_cycle"
    firmware_dir             : str  explicit version dir (or its images dir)
    family                   : str  with version or model
    version                  : str  explicit version (overrides latest.json)
    model                    : str  optional latest.json versions key / manifest model check
    vbus_off_settle_seconds  : int  default 5, 1..60
    entry_wait_seconds       : int  default 60, 5..300 (passed to tool --wait)
    spd_dump_timeout_seconds : float default 3600 (covers entry handshake + flash + reset)
    verify_wait_seconds      : int  default 300; wait for adb boot_completed after reset
    verify_build_type        : str  default "userdebug"
    verify_incremental       : str  optional expected ro.build.version.incremental
    verify_root              : bool default true
    hold_lock_until_boot     : bool default true
    boot_stabilize_seconds   : float default 5.0
    lock_timeout_seconds     : int  default 7200
    flash_spl                : str  "auto"|"always"|"never" (offline cannot compare; auto acts as always)
    flash_deltanv            : bool default true
    storage_type             : str  "ufs"|"emmc" default "ufs"
    allow_nfs_direct_fallback: bool default false
    allow_permit_bypass      : bool default false
    dry_run                  : bool default false (validation only, no hardware actions)
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from typing import Dict, List, Optional, Tuple

_PROGRESS_PREFIX = "PROGRESS "
_HOST_LOCK_PATH = "/tmp/stp-flash-firmware.lock"
_DEFAULT_NFS_ROOT = "/mnt/stp-aee"
_SYSFS_USB_BASE = "/sys/bus/usb/devices"
_UNISOC_DOWNLOAD_VID = "1782"
_UNISOC_DOWNLOAD_PID = "4d00"
_DEFAULT_BATTERY_MIN_LEVEL = 5
_DEFAULT_SPD_DUMP_TIMEOUT_SECONDS = 3600
_DEFAULT_DOWNLOAD_PORT_CLEAR_WAIT_SECONDS = 5.0
_POST_FLASH_PORT_CLEAR_WAIT_SECONDS = 10.0
_DEFAULT_BOOT_STABILIZE_SECONDS = 5.0
_DOWNLOAD_PORT_POLL_INTERVAL = 0.25
# Keep in sync with capabilities.json min_critical_section_seconds.
_MIN_CRITICAL_SECTION_SECONDS = 300

# VBUS branch constants (shared semantics with ADR-0063 / flash_firmware).
_VBUS_SLOTS_PATH = "/etc/stp-agent/usb-power-slots.json"
_PRIV_WRAPPER = "/usr/local/sbin/stp-agent-priv"
_VBUS_PORT_MAX = 16
_PORT_PATH_RE = re.compile(r"^\d+-(?:\d+\.)*\d+$")
_VBUS_DEFAULT_OFF_SETTLE_SECONDS = 5
_VBUS_OFF_SETTLE_MIN = 1
_VBUS_OFF_SETTLE_MAX = 60
_VBUS_DEFAULT_ENTRY_WAIT_SECONDS = 60
_USB_POWER_OK_RE = re.compile(
    r"STP_USB_POWER_OK serial=(\S+) location=(\S+) port=(\d+) action=(\S+)")
_USB_POWER_SLOT_MISMATCH = "STP_USB_POWER_SLOT_MISMATCH"


class CriticalSectionDenied(RuntimeError):
    """Raised when a required critical-section enter fails closed."""

    def __init__(self, reason: str, *, request_id: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.request_id = request_id


def _cs_request_enter(
    *,
    min_critical_section_seconds: int,
    step_key: str = "",
    step_timeout_seconds: Optional[int] = None,
    request_id: Optional[str] = None,
    timeout_seconds: float = 45.0,
) -> Optional[str]:
    """Blocking UDS enter when REQUIRED=1; no-op otherwise (ADR-0065 D5.6).

    Enter reuses Agent ``script_client_request_enter`` (lazy import).
    No ``__file__`` / sibling module.
    """
    if os.environ.get("STP_CRITICAL_SECTION_REQUIRED") != "1":
        return None
    rid = (request_id or "").strip() or str(uuid.uuid4())
    sock_path = (os.environ.get("STP_CRITICAL_SECTION_SOCK") or "").strip()
    if not sock_path:
        raise CriticalSectionDenied("missing_sock", request_id=rid)
    try:
        from agent.critical_section import script_client_request_enter  # type: ignore
    except Exception:
        try:
            from backend.agent.critical_section import (  # type: ignore
                script_client_request_enter,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed
            raise CriticalSectionDenied(
                f"import_failed:{type(exc).__name__}", request_id=rid,
            ) from exc
    try:
        msg = script_client_request_enter(
            sock_path,
            request_id=rid,
            min_critical_section_seconds=int(min_critical_section_seconds),
            step_key=step_key or "",
            step_timeout_seconds=step_timeout_seconds,
            timeout_seconds=float(timeout_seconds),
        )
    except OSError as exc:
        raise CriticalSectionDenied(f"connect_failed:{exc}", request_id=rid) from exc
    except Exception as exc:  # noqa: BLE001
        raise CriticalSectionDenied(f"socket_error:{exc}", request_id=rid) from exc
    if not isinstance(msg, dict):
        raise CriticalSectionDenied("bad_json_type", request_id=rid)
    if msg.get("op") == "grant" and str(msg.get("request_id") or "") == rid:
        return rid
    raise CriticalSectionDenied(
        str(msg.get("reason") or msg.get("op") or "deny"), request_id=rid,
    )


def _cs_request_exit(
    request_id: Optional[str], *, timeout_seconds: float = 10.0,
) -> None:
    """Best-effort UDS ``op=exit``; never raises to invert a successful flash."""
    if not request_id or os.environ.get("STP_CRITICAL_SECTION_REQUIRED") != "1":
        return
    sock_path = (os.environ.get("STP_CRITICAL_SECTION_SOCK") or "").strip()
    if not sock_path:
        return
    conn: Optional[socket.socket] = None
    try:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(float(timeout_seconds))
        conn.connect(sock_path)
        conn.sendall(
            (
                json.dumps({"op": "exit", "request_id": request_id}, ensure_ascii=False)
                + "\n"
            ).encode("utf-8")
        )
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
    except OSError as exc:
        try:
            sys.stderr.write(
                f"WARNING: critical_section exit failed (request_id={request_id}): {exc}\n"
            )
            sys.stderr.flush()
        except OSError:
            pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

_ALLOWED_ERASE_PARTITIONS = frozenset({
    "metadata",
    "misc",
    "sysdumpdb",
    "uboot_log",
    "sd_klog",
})

PROTECTED_NV_PARTITIONS = frozenset({
    "prodnv",
    "calinv",
    "miscdata",
    "persist",
    "nr_factorynv",
    "nr_downloadnv",
    "nr_runtimenv1",
    "nr_runtimenv2",
    "l_fixnv1",
    "l_fixnv2",
    "l_runtimenv1",
    "l_runtimenv2",
})

_PROTECTED_NV_PREFIXES: Tuple[str, ...] = (
    "nr_downloadnv_",
    "nr_fixnv",
    "nr_runtimenv",
    "l_fixnv",
    "l_runtimenv",
)

_SPL_LOADER_IDS = frozenset({"SPLLoaderUFS", "SPLLoaderEMMC", "SPLLoader"})
_DELTANV_IDS = frozenset({"Modem_LTE_DELTANV", "Modem_NR_DELTANV"})
_DELTANV_PREFIXES: Tuple[str, ...] = ("l_deltanv", "nr_deltanv")

_TAIL_PARTITIONS = frozenset({"cache", "blackbox"})
_SKIP_PLAN_IDS = frozenset({"FDL", "FDL2"})
_SKIP_PLAN_TYPES = frozenset({"FDL", "NAND_FDL", "EraseFlash2"})

_LOAD_PART_RE = re.compile(r"load_partition:\s*([^,\s]+)")
_USB_PORT_RE = re.compile(r"^[1-9][0-9]*-[1-9][0-9]*(?:\.[1-9][0-9]*){0,6}\Z")
_SPD_OPENED_PORT_RE = re.compile(r"Opened\s+1782:4d00\s+on\s+usb-port\s+([^\s]+)")
_VBUS_READY_TIMEOUT_SECONDS = 10.0


class FlashRejectedError(RuntimeError):
    """Rejection before or during flashing carrying route decision metadata."""

    def __init__(self, message: str, route: Optional[dict] = None) -> None:
        super().__init__(message)
        self.route = route


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _params() -> dict:
    raw = _env("STP_STEP_PARAMS", "{}")
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _bool(value, default: bool) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off")


_AGENT_FW_CACHE_UNAVAILABLE = "agent_firmware_cache_unavailable"


def _load_firmware_cache_api():
    """① 零设备访问启动自检：导入 L1 并校验 API 版本（ADR-0064 D2/D4）。"""
    try:
        from agent.firmware_cache import (  # type: ignore
            FIRMWARE_CACHE_API_VERSION,
            FirmwareCacheError,
            ensure_firmware,
        )
    except Exception:
        try:
            from backend.agent.firmware_cache import (  # type: ignore
                FIRMWARE_CACHE_API_VERSION,
                FirmwareCacheError,
                ensure_firmware,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed structured error
            return None, None, (
                f"{_AGENT_FW_CACHE_UNAVAILABLE}: import failed ({type(exc).__name__})"
            )
    if FIRMWARE_CACHE_API_VERSION != 1:
        return None, None, (
            f"{_AGENT_FW_CACHE_UNAVAILABLE}: API version "
            f"{FIRMWARE_CACHE_API_VERSION!r} != 1"
        )
    return ensure_firmware, FirmwareCacheError, None


def _firmware_cache_metrics(fw_cache, elapsed_seconds: float) -> dict:
    return {
        "hit": bool(getattr(fw_cache, "hit", False)),
        "elapsed_seconds": round(float(elapsed_seconds), 3),
        "tier": getattr(fw_cache, "tier", None),
        "sealed": bool(getattr(fw_cache, "sealed", False)),
        "cache_key": getattr(fw_cache, "cache_key", None),
        "fallback_reason": getattr(fw_cache, "fallback_reason", None),
        "permit_degraded": bool(getattr(fw_cache, "permit_degraded", False)),
    }


_LAST_REBOOT_SENT_AT: Dict[str, Optional[float]] = {"value": None}


def _norm_ident(value: str) -> str:
    return value.strip().replace("-", "_")


def _strip_slot_suffix(part: str) -> str:
    if part.endswith("_a") or part.endswith("_b"):
        return part[:-2]
    return part


class Progress:
    def __init__(self) -> None:
        self.seq = 0

    def stamp(self, **fields) -> None:
        self.seq += 1
        payload = {"seq": self.seq, "step": "flash_unisoc_bsl_vbus", **fields}
        sys.stderr.write(_PROGRESS_PREFIX + json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()


def _output(success: bool, **kwargs) -> None:
    payload = {"success": success, "skipped": False, **kwargs}
    print(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


class _TerminationSignal(BaseException):
    """SIGTERM/SIGINT/SIGHUP 转为可展开异常；由 run()/finally 统一回收资源。"""

    def __init__(self, signum: int) -> None:
        self.signum = int(signum)
        try:
            self.signal_name = signal.Signals(self.signum).name
        except (ValueError, AttributeError):
            self.signal_name = str(self.signum)
        self.isolation_result = None
        super().__init__(f"terminated by signal {self.signal_name}")


def _install_termination_signal_handlers(state: dict):
    """安装终止信号处理器并返回恢复函数（仅主线程可注册）。

    首个信号记录 signum 并抛出 ``_TerminationSignal``，让现有 finally/except 按
    栈序先回收 ``spd_dump_vbus`` 子进程、再执行隔离断电与释放锁/临界区；后续信号
    不再重入清理（仍由引擎 SIGKILL 宽限兜底）。
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous: List[Tuple[int, object]] = []

    def _handle(signum, _frame):
        if not state.get("cleaning"):
            state["signum"] = int(signum)
            state["cleaning"] = True
            raise _TerminationSignal(signum)
        if not state.get("signum"):
            state["signum"] = int(signum)

    for sig_name in ("SIGTERM", "SIGINT", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            previous.append((sig, signal.getsignal(sig)))
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass

    def _restore() -> None:
        for sig, handler in previous:
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass

    return _restore


def _usb_power_isolation_api():
    try:
        from agent.contracts import usb_power_isolation as api  # type: ignore
    except Exception:
        try:
            from backend.agent.contracts import usb_power_isolation as api  # type: ignore
        except Exception:
            return None
    return api


def _write_isolation_marker(
    serial: str,
    slot: dict,
    reason: str,
    *,
    power_off_ok: Optional[bool] = None,
    power_off_tail: str = "",
    log: Optional[list] = None,
) -> Optional[dict]:
    """写 host 侧隔离标记（失败只告警，不阻断断电隔离）。"""
    api = _usb_power_isolation_api()
    if api is None:
        if log is not None:
            log.append("WARNING: usb power isolation contract unavailable; marker not written")
        return None
    try:
        marker = api.build_marker(
            serial=serial,
            slot=f"{slot['hub_location']}:{slot['port']}",
            job_id=_env("STP_JOB_ID", ""),
            reason=reason,
            power_off_ok=power_off_ok,
            power_off_tail=power_off_tail,
        )
        api.write_marker(marker)
        return marker
    except Exception as exc:
        if log is not None:
            log.append(f"WARNING: failed to write usb power isolation marker: {exc}")
        return None


def _clear_isolation_marker(serial: str, log: Optional[list] = None) -> bool:
    """成功刷机核验后清除该 serial 的隔离标记；清理失败只告警。"""
    api = _usb_power_isolation_api()
    if api is None:
        return False
    try:
        return bool(api.clear_marker(serial))
    except Exception as exc:
        if log is not None:
            log.append(f"WARNING: failed to clear usb power isolation marker: {exc}")
        return False


def is_protected_partition(part: str) -> bool:
    p = part.strip().lower()
    base = _strip_slot_suffix(p)
    for candidate in (p, base):
        if candidate in PROTECTED_NV_PARTITIONS or candidate.startswith(_PROTECTED_NV_PREFIXES):
            return True
    return False



def _parse_positive_finite_float(
    raw, name: str, default: float, route: Optional[dict] = None
) -> float:
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return default
    if isinstance(raw, bool):
        raise FlashRejectedError(
            f"{name}={raw!r} must be a finite positive number (expected > 0 and finite)",
            route=route,
        )
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise FlashRejectedError(
            f"{name}={raw!r} must be a finite positive number (expected > 0 and finite)",
            route=route,
        ) from exc
    if not math.isfinite(val) or val <= 0:
        raise FlashRejectedError(
            f"{name}={raw!r} must be a finite positive number (expected > 0 and finite)",
            route=route,
        )
    return val


def _load_json_dict(path: str, label: str, route: Optional[dict] = None) -> dict:
    if not os.path.isfile(path):
        raise FlashRejectedError(f"{label} missing at {path} (expected JSON object file)", route=route)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise FlashRejectedError(
            f"{label} unreadable/malformed at {path} (expected JSON object): {exc}",
            route=route,
        ) from exc
    if not isinstance(data, dict):
        raise FlashRejectedError(
            f"{label} invalid type at {path} (expected JSON object, got {type(data).__name__})",
            route=route,
        )
    return data


def _is_deltanv_entry(fid: str, part: str) -> bool:
    p = part.strip().lower()
    return fid in _DELTANV_IDS or p.startswith(_DELTANV_PREFIXES)


def _load_flash_spec(
    fw_dir: str,
    route: Optional[dict] = None,
    *,
    storage_type: str = "ufs",
    include_spl: bool = True,
    include_deltanv: bool = True,
) -> Dict[str, object]:
    """Load strict FDL, erase, and write-partition specification from images/plan.json without defaults."""
    plan_path = os.path.join(fw_dir, "plan.json")
    plan = _load_json_dict(plan_path, "plan.json", route=route)

    entries = plan.get("entries")
    if not isinstance(entries, list) or not entries:
        raise FlashRejectedError(
            f"plan.json key 'entries' must be a non-empty list in {plan_path} "
            f"(got {type(entries).__name__ if 'entries' in plan else 'missing'})",
            route=route,
        )

    fdl_cfg = plan.get("fdl")
    if not isinstance(fdl_cfg, dict):
        raise FlashRejectedError(
            f"plan.json key 'fdl' must be a JSON object in {plan_path} "
            f"(got {type(fdl_cfg).__name__ if 'fdl' in plan else 'missing'})",
            route=route,
        )
    fdl1_cfg = fdl_cfg.get("fdl1")
    fdl2_cfg = fdl_cfg.get("fdl2")
    if not isinstance(fdl1_cfg, dict) or not isinstance(fdl2_cfg, dict):
        raise FlashRejectedError(
            f"plan.json keys 'fdl.fdl1' and 'fdl.fdl2' must be JSON objects in {plan_path}",
            route=route,
        )

    fdl1_file = str(fdl1_cfg.get("file") or "").strip()
    fdl1_base = str(fdl1_cfg.get("base") or "").strip()
    fdl2_file = str(fdl2_cfg.get("file") or "").strip()
    fdl2_base = str(fdl2_cfg.get("base") or "").strip()
    if not (fdl1_file and fdl1_base and fdl2_file and fdl2_base):
        raise FlashRejectedError(
            f"plan.json keys 'fdl.fdl1.file', 'fdl.fdl1.base', 'fdl.fdl2.file', 'fdl.fdl2.base' "
            f"must be non-empty strings in {plan_path}",
            route=route,
        )

    if "erases" not in plan or not isinstance(plan.get("erases"), list):
        raise FlashRejectedError(
            f"plan.json key 'erases' must be a list in {plan_path} "
            f"(got {type(plan.get('erases')).__name__ if 'erases' in plan else 'missing'})",
            route=route,
        )

    erases: List[str] = []
    skipped_erases: List[str] = []
    seen_erases = set()
    for raw_part in plan["erases"]:
        part = str(raw_part or "").strip()
        if not part or part in seen_erases:
            continue
        seen_erases.add(part)
        if part in _ALLOWED_ERASE_PARTITIONS and not is_protected_partition(part):
            erases.append(part)
        else:
            skipped_erases.append(part)

    userdata_rel = ""
    userdata_count = 0
    super_rel = ""
    super_file = ""
    super_sparse = False
    head_parts: List[Tuple[str, str]] = []
    tail_parts: List[Tuple[str, str]] = []
    seen_parts = set()
    has_super = False

    for item in entries:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("id") or "").strip()
        ftype = str(item.get("flush_type") or "").strip()
        if fid in _SKIP_PLAN_IDS or ftype in _SKIP_PLAN_TYPES:
            continue
        parts = [str(p).strip() for p in (item.get("partitions") or []) if str(p).strip()]
        if "userdata" in parts and fid != "UserData":
            raise FlashRejectedError(
                f"plan.json 'entries' item id={fid!r} must not target 'userdata' "
                f"(expected only id='UserData' with 'userdata' in 'partitions') in {plan_path}",
                route=route,
            )
        fname = str(item.get("file") or "").strip()
        raw_rel = str(item.get("raw") or "").strip()
        is_sparse = bool(item.get("sparse"))
        if fid == "UserData" and "userdata" in parts:
            ud_rel = raw_rel if (is_sparse and raw_rel) else fname
            if not ud_rel:
                raise FlashRejectedError(
                    f"plan.json 'UserData' entry missing non-empty 'file' string in {plan_path}",
                    route=route,
                )
            userdata_count += 1
            if userdata_count > 1:
                raise FlashRejectedError(
                    f"plan.json must contain exactly one 'entries' item with id='UserData' "
                    f"and 'userdata' in 'partitions' in {plan_path}",
                    route=route,
                )
            userdata_rel = ud_rel
        if not fname and not (raw_rel and "super" in parts):
            continue
        rel_path = raw_rel if (is_sparse and raw_rel) else fname
        if not parts:
            continue
        preserve = bool(item.get("preserve"))
        want_spl_id = "SPLLoaderUFS" if storage_type == "ufs" else "SPLLoaderEMMC"

        for part in parts:
            if part == "userdata":
                continue
            if part == "splloader" or fid in _SPL_LOADER_IDS:
                if not include_spl or fid != want_spl_id:
                    continue
            elif _is_deltanv_entry(fid, part):
                if not include_deltanv or is_protected_partition(part):
                    continue
            elif preserve or is_protected_partition(part):
                continue
            if part == "super":
                has_super = True
                super_file = fname
                super_sparse = is_sparse
                super_rel = raw_rel or fname
                continue
            if part in seen_parts:
                continue
            seen_parts.add(part)
            if part in _TAIL_PARTITIONS:
                tail_parts.append((part, rel_path))
            else:
                head_parts.append((part, rel_path))

    if userdata_count != 1 or not userdata_rel:
        raise FlashRejectedError(
            f"plan.json missing required 'entries' item with id='UserData' and 'userdata' in 'partitions' "
            f"(expected exactly one) in {plan_path}",
            route=route,
        )
    rel_parts = head_parts + tail_parts
    if not rel_parts and not has_super:
        raise FlashRejectedError(
            f"plan.json key 'entries' contains no writable partitions (excluding 'userdata') in {plan_path}",
            route=route,
        )

    return {
        "has_plan": True,
        "fdl1": (fdl1_file, fdl1_base),
        "fdl2": (fdl2_file, fdl2_base),
        "erases": erases,
        "skipped_erases": skipped_erases,
        "userdata_rel": userdata_rel,
        "rel_parts": rel_parts,
        "has_super": has_super,
        "super_rel": super_rel,
        "super_file": super_file,
        "super_sparse": super_sparse,
    }


def resolve_adb() -> str:
    return _env("STP_ADB_PATH", "adb") or "adb"


def resolve_spd_dump(route: Optional[dict] = None) -> str:
    """Resolve the isolated spd_dump_vbus tool package (requires_tools spd_dump_vbus)."""
    tool_dir = _env("STP_SPD_DUMP_VBUS_DIR", "").strip()
    if not tool_dir:
        raise FlashRejectedError(
            "STP_SPD_DUMP_VBUS_DIR is not set: spd_dump_vbus must come from the registered "
            "tool package (requires_tools spd_dump_vbus)",
            route=route,
        )
    candidate = os.path.join(tool_dir, "spd_dump_vbus")
    if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
        raise FlashRejectedError(
            f"spd_dump_vbus not found or not executable under STP_SPD_DUMP_VBUS_DIR: "
            f"{candidate!r} (the tool package root must contain an executable spd_dump_vbus)",
            route=route,
        )
    return candidate


def run_adb(adb_bin: str, serial: str, args: List[str], timeout: float = 30) -> Tuple[int, str, str]:
    cmd = [adb_bin, "-s", serial] + args
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s"
    except FileNotFoundError as exc:
        return -1, "", f"{adb_bin} not found: {exc}"


def getprop(adb_bin: str, serial: str, prop: str) -> str:
    rc, out, _ = run_adb(adb_bin, serial, ["shell", "getprop", prop], timeout=15)
    return out.strip() if rc == 0 else ""


def read_device_identity(adb_bin: str, serial: str) -> Dict[str, str]:
    return {
        "model": getprop(adb_bin, serial, "ro.product.model"),
        "device": getprop(adb_bin, serial, "ro.product.device"),
        "product_name": getprop(adb_bin, serial, "ro.product.name"),
    }


def _resolve_explicit_firmware_dirs(explicit: str) -> Tuple[str, str]:
    path = explicit
    if not os.path.isabs(path) and not os.path.exists(path):
        nfs_root = _env("STP_NFS_ROOT", "")
        if nfs_root:
            path = os.path.normpath(os.path.join(nfs_root, path))
    norm = os.path.normpath(path)
    if os.path.basename(norm) == "images":
        return os.path.dirname(norm), norm
    images_sub = os.path.join(norm, "images")
    if os.path.isdir(images_sub) or os.path.isfile(os.path.join(norm, "manifest.json")):
        return norm, images_sub
    if os.path.isfile(os.path.join(norm, "plan.json")):
        return norm, norm
    return norm, images_sub


def _resolve_latest_version(latest: dict, latest_path: str, ident: Dict[str, str], route: dict) -> str:
    if "versions" in latest and latest["versions"] is not None:
        versions_map = latest["versions"]
        if not isinstance(versions_map, dict):
            raise FlashRejectedError(
                f"latest.json key 'versions' must be a JSON object in {latest_path} "
                f"(got {type(versions_map).__name__})",
                route=route,
            )
        norm_versions = {_norm_ident(str(k)): str(v or "").strip() for k, v in versions_map.items()}
        for candidate in (ident["model"], ident["device"], ident["product_name"]):
            c_norm = _norm_ident(candidate)
            if c_norm and norm_versions.get(c_norm):
                return norm_versions[c_norm]
        raise FlashRejectedError(
            f"no target version in {latest_path} versions map for device identity "
            f"(model={ident['model']!r}, device={ident['device']!r}, name={ident['product_name']!r}); "
            f"known models={sorted(versions_map.keys())}",
            route=route,
        )
    version = str(latest.get("version") or "").strip()
    if not version:
        raise FlashRejectedError(
            f"latest.json key 'version' must be a non-empty string in {latest_path}",
            route=route,
        )
    return version


def resolve_firmware_target(args: dict) -> Tuple[str, str, dict, dict]:
    """Resolve firmware without device ADB access (VBUS branch target is powered off)."""
    explicit = str(args.get("firmware_dir") or "").strip()
    family = str(args.get("family") or "").strip()
    explicit_version = _env("STP_FLASH_FIRMWARE_VERSION", "") or str(args.get("version") or "").strip()
    model = str(args.get("model") or "").strip()

    route = {
        "decided_by": "params",
        "model": model,
        "device": "",
        "product_name": "",
        "family": family,
        "version": explicit_version,
        "manifest": "",
    }

    version_dir = ""
    images_dir = ""
    if explicit:
        version_dir, images_dir = _resolve_explicit_firmware_dirs(explicit)
        route["family"] = os.path.basename(os.path.dirname(os.path.abspath(version_dir)))
        route["version"] = os.path.basename(os.path.abspath(version_dir))
        route["manifest"] = os.path.join(version_dir, "manifest.json")
    else:
        if not family:
            raise FlashRejectedError(
                "parameters must provide non-empty 'firmware_dir' or 'family' "
                "(VBUS branch cannot read device identity via adb)",
                route=route,
            )
        fw_root = str(args.get("firmware_root") or "").strip() or _env("STP_FLASH_FIRMWARE_ROOT", "") or os.path.join(
            _env("STP_NFS_ROOT", _DEFAULT_NFS_ROOT), "firmware"
        )
        version = explicit_version
        if not version:
            if not model:
                raise FlashRejectedError(
                    "VBUS branch requires 'version' or 'model' with 'family' "
                    "(the device is powered off and cannot provide identity)",
                    route=route,
                )
            latest_path = os.path.join(fw_root, family, "latest.json")
            latest = _load_json_dict(latest_path, "latest.json", route=route)
            ident = {"model": model, "device": "", "product_name": ""}
            version = _resolve_latest_version(latest, latest_path, ident, route)
        route["version"] = version
        version_dir = os.path.join(fw_root, family, version)
        images_dir = os.path.join(version_dir, "images")
        route["manifest"] = os.path.join(version_dir, "manifest.json")

    manifest_path = route["manifest"]
    manifest = _load_json_dict(manifest_path, "manifest.json", route=route)
    platform = str(manifest.get("platform") or "").strip()
    if platform != "unisoc":
        raise FlashRejectedError(
            f"manifest platform={platform!r} != expected 'unisoc' in {manifest_path}",
            route=route,
        )
    raw_models = manifest.get("models")
    models = [str(m).strip() for m in raw_models if str(m).strip()] if isinstance(raw_models, list) else []
    if not models:
        raise FlashRejectedError(
            f"manifest.json key 'models' must be a non-empty list in {manifest_path}",
            route=route,
        )
    if model:
        allowed_idents = {_norm_ident(m) for m in models}
        if _norm_ident(model) not in allowed_idents:
            raise FlashRejectedError(
                f"declared model={model!r} not in manifest models={models} in {manifest_path}",
                route=route,
            )
    target_version = str(manifest.get("version") or "").strip()
    version_prop = str(manifest.get("version_prop") or "").strip()
    if not target_version:
        raise FlashRejectedError(
            f"manifest.json key 'version' must be a non-empty string in {manifest_path}",
            route=route,
        )
    if not version_prop:
        raise FlashRejectedError(
            f"manifest.json key 'version_prop' must be a non-empty string in {manifest_path}",
            route=route,
        )
    return version_dir, images_dir, manifest, route


def _sysfs_read(path: str, *, raise_on_io_error: bool = False) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError as exc:
        if (
            raise_on_io_error
            and not isinstance(exc, FileNotFoundError)
            and exc.errno not in (errno.ENOENT, errno.ENODEV)
        ):
            raise
        return ""


def find_unisoc_download_ports(base: Optional[str] = None) -> List[str]:
    usb_base = _SYSFS_USB_BASE if base is None else base
    names = sorted(os.listdir(usb_base))
    hits: List[str] = []
    for name in names:
        if ":" in name or "-" not in name:
            continue
        dev_dir = os.path.join(usb_base, name)
        vid = _sysfs_read(os.path.join(dev_dir, "idVendor"), raise_on_io_error=True).lower()
        pid = _sysfs_read(os.path.join(dev_dir, "idProduct"), raise_on_io_error=True).lower()
        if vid == _UNISOC_DOWNLOAD_VID and pid == _UNISOC_DOWNLOAD_PID:
            hits.append(name)
    return hits


def _parse_non_negative_finite_float(
    raw: object,
    name: str,
    default: float,
    route: Optional[dict] = None,
) -> float:
    if raw is None or str(raw).strip() == "":
        return default
    if isinstance(raw, bool):
        raise FlashRejectedError(f"{name} must be a finite non-negative number, got {raw!r}", route=route)
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise FlashRejectedError(
            f"{name} must be a finite non-negative number, got {raw!r}", route=route
        ) from exc
    if not math.isfinite(val) or val < 0:
        raise FlashRejectedError(f"{name} must be a finite non-negative number, got {raw!r}", route=route)
    return val


def check_no_unisoc_download_port(
    base: Optional[str] = None,
    route: Optional[dict] = None,
    *,
    wait_seconds: float = 0.0,
    poll_interval: Optional[float] = None,
    target_usb_port: Optional[str] = None,
    log: Optional[list] = None,
    progress: Optional[Progress] = None,
) -> List[str]:
    usb_base = _SYSFS_USB_BASE if base is None else base
    interval = _DOWNLOAD_PORT_POLL_INTERVAL if poll_interval is None else poll_interval
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        try:
            hits = find_unisoc_download_ports(usb_base)
        except OSError as exc:
            raise FlashRejectedError(
                f"USB bus directory or attribute unreadable at {usb_base}: {exc} "
                f"(expected readable sysfs directory with no {_UNISOC_DOWNLOAD_VID}:{_UNISOC_DOWNLOAD_PID})",
                route=route,
            ) from exc
        if target_usb_port is not None:
            blocking = [p for p in hits if p == target_usb_port]
            ignored = [p for p in hits if p != target_usb_port]
        else:
            blocking = hits
            ignored = []
        if not blocking:
            if ignored:
                warn_msg = (
                    f"WARNING: non-target Unisoc download port(s) {_UNISOC_DOWNLOAD_VID}:{_UNISOC_DOWNLOAD_PID} "
                    f"present on USB bus (ports={ignored}, target={target_usb_port!r}); "
                    "proceeding under --usb-port binding"
                )
                if log is not None:
                    log.append(warn_msg)
                if progress is not None:
                    progress.stamp(
                        stage="download-port-warning",
                        target_usb_port=target_usb_port,
                        ignored_ports=",".join(ignored),
                        warning=warn_msg,
                    )
            return ignored
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if target_usb_port is not None:
                raise FlashRejectedError(
                    f"target Unisoc download port {_UNISOC_DOWNLOAD_VID}:{_UNISOC_DOWNLOAD_PID} "
                    f"already present on USB bus (target={target_usb_port!r}, ports={hits})",
                    route=route,
                )
            raise FlashRejectedError(
                f"Unisoc download port {_UNISOC_DOWNLOAD_VID}:{_UNISOC_DOWNLOAD_PID} already present on USB bus "
                f"(ports={hits}, expected none)",
                route=route,
            )
        time.sleep(min(interval, remaining))


def _wait_boot_stabilize(stabilize_seconds: float, progress: Progress) -> float:
    """Keep host flash lock briefly after sys.boot_completed=1 so post-boot USB re-enumeration settles."""
    if stabilize_seconds <= 0:
        return 0.0
    t0 = time.monotonic()
    deadline = t0 + stabilize_seconds
    progress.stamp(stage="boot-stabilize", target_seconds=round(stabilize_seconds, 1), elapsed_s=0.0)
    last_stamp = t0
    while True:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            break
        if now - last_stamp >= 5.0:
            progress.stamp(stage="boot-stabilize", elapsed_s=round(now - t0, 1))
            last_stamp = now
        time.sleep(min(1.0, remaining))
        if time.monotonic() <= now:
            # Sleep mocked as no-op without advancing clock; avoid infinite spin in unit tests.
            break
    return round(time.monotonic() - t0, 1)


def _is_unisoc_download_port(usb_base: str, port: str) -> bool:
    dev_dir = os.path.join(usb_base, port)
    vid = _sysfs_read(os.path.join(dev_dir, "idVendor"), raise_on_io_error=True).lower()
    pid = _sysfs_read(os.path.join(dev_dir, "idProduct"), raise_on_io_error=True).lower()
    return vid == _UNISOC_DOWNLOAD_VID and pid == _UNISOC_DOWNLOAD_PID


def _wait_download_port_clear(
    usb_port: Optional[str],
    log: list,
    *,
    timeout_seconds: float = _POST_FLASH_PORT_CLEAR_WAIT_SECONDS,
    poll_interval: Optional[float] = None,
    base: Optional[str] = None,
) -> None:
    """Wait briefly inside host lock after `spd_dump reset` for own 1782:4d00 to leave sysfs."""
    usb_base = _SYSFS_USB_BASE if base is None else base
    interval = _DOWNLOAD_PORT_POLL_INTERVAL if poll_interval is None else poll_interval
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        try:
            hits = find_unisoc_download_ports(usb_base)
            still_present = (usb_port in hits) if usb_port is not None else bool(hits)
        except OSError:
            if usb_port is None:
                return
            try:
                still_present = _is_unisoc_download_port(usb_base, usb_port)
            except OSError:
                return
            hits = [usb_port] if still_present else []
        if not still_present:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log.append(
                f"post-flash 1782:4d00 still visible after {timeout_seconds:.1f}s "
                f"(target={usb_port!r}, hits={hits!r})"
            )
            return
        time.sleep(min(interval, remaining))


def find_usb_ports_for_serial(serial: str, base: Optional[str] = None) -> List[str]:
    """Find sysfs USB port names whose serial attribute matches ``serial``."""
    if not serial:
        return []
    usb_base = _SYSFS_USB_BASE if base is None else base
    names = sorted(os.listdir(usb_base))
    hits: List[str] = []
    for name in names:
        if ":" in name or "-" not in name:
            continue
        dev_serial = _sysfs_read(os.path.join(usb_base, name, "serial"))
        if dev_serial == serial:
            hits.append(name)
    return hits


def _load_vbus_slot(serial: str, path: str = _VBUS_SLOTS_PATH) -> Tuple[Optional[dict], Optional[str]]:
    """Read the host-local slot map (root-owned in production; wrapper re-reads it)."""
    if not serial:
        return None, "vbus_cycle requires STP_DEVICE_SERIAL"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            body = json.load(handle)
    except FileNotFoundError:
        return None, f"usb power slot map not found: {path}"
    except (OSError, ValueError) as exc:
        return None, f"usb power slot map unreadable: {path}: {exc}"
    if not isinstance(body, dict) or body.get("schema") != 1 \
            or not isinstance(body.get("slots"), list):
        return None, f"usb power slot map schema invalid: {path}"
    seen_serials: set = set()
    seen_slots: set = set()
    found: Optional[dict] = None
    for row in body["slots"]:
        if not isinstance(row, dict):
            return None, f"usb power slot map row invalid: {row!r}"
        row_serial = row.get("serial")
        location = row.get("hub_location")
        port = row.get("port")
        if not isinstance(row_serial, str) or not row_serial \
                or not isinstance(location, str) or not _PORT_PATH_RE.match(location) \
                or isinstance(port, bool) or not isinstance(port, int) \
                or not 1 <= port <= _VBUS_PORT_MAX:
            return None, f"usb power slot map row invalid: {row!r}"
        if row_serial in seen_serials or (location, port) in seen_slots:
            return None, f"usb power slot map has duplicate serial or slot: {row!r}"
        seen_serials.add(row_serial)
        seen_slots.add((location, port))
        if row_serial == serial:
            found = {"hub_location": location, "port": port,
                     "gate_port": f"{location}.{port}"}
    if found is None:
        return None, f"serial {serial} has no usb power slot in {path}"
    return found, None


def _slot_port_occupant(gate_port: str, base: Optional[str] = None) -> Optional[str]:
    """Return an unexpected occupant description on the slot port, or None.

    An unpowered/charging Unisoc device is normally absent from sysfs; a transient
    1782:4d00 gadget is allowed.  Any other USB device means the unit is powered on
    (e.g. Android ADB gadget 18d1:4ee8) and must not be VBUS-flashed.
    """
    usb_base = _SYSFS_USB_BASE if base is None else base
    vid = _sysfs_read(os.path.join(usb_base, gate_port, "idVendor"))
    if not vid:
        return None
    pid = _sysfs_read(os.path.join(usb_base, gate_port, "idProduct")) or "?"
    if vid.lower() == _UNISOC_DOWNLOAD_VID and pid.lower() == _UNISOC_DOWNLOAD_PID:
        return None
    return f"{vid}:{pid}"


def _adb_device_state(serial: str, adb_path: str) -> str:
    if not serial or not adb_path:
        return "no-device"
    try:
        proc = subprocess.run(
            [adb_path, "-s", serial, "get-state"],
            capture_output=True, text=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return "unknown"
    if proc.returncode != 0:
        return "no-device"
    return (proc.stdout or "").strip() or "unknown"


def _priv_has_usb_power() -> bool:
    try:
        proc = subprocess.run(
            ["sudo", "-n", _PRIV_WRAPPER, "capabilities"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    tokens = set((proc.stdout or "").split())
    return {"usb-power", "usb-power/expect-slot"} <= tokens


def _usb_power_echo(tail: str) -> Optional[dict]:
    m = _USB_POWER_OK_RE.search(tail or "")
    if not m:
        return None
    return {"serial": m.group(1), "hub_location": m.group(2),
            "port": int(m.group(3)), "action": m.group(4)}


def _usb_power_echo_matches(result: dict, slot: dict) -> bool:
    echo = result.get("echo") or {}
    return (echo.get("hub_location"), echo.get("port")) == (
        slot["hub_location"], slot["port"])


def _usb_power(serial: str, action: str, slot: dict) -> dict:
    """Power one mapped slot through the narrow privileged wrapper."""
    started = time.monotonic()
    expect = f"{slot['hub_location']}:{slot['port']}"
    try:
        proc = subprocess.run(
            ["sudo", "-n", _PRIV_WRAPPER, "usb-power",
             "--serial", serial, "--expect-slot", expect, "--action", action],
            capture_output=True, text=True, timeout=75,
        )
        ok = proc.returncode == 0
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-200:]
        rc: Optional[int] = proc.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        ok, rc, tail = False, None, str(exc)[:200]
    return {"action": action, "ok": ok, "rc": rc, "tail": tail,
            "echo": _usb_power_echo(tail) if ok else None,
            "slot_refused": (not ok) and _USB_POWER_SLOT_MISMATCH in tail,
            "seconds": round(time.monotonic() - started, 2)}


def _vbus_params(args: dict, route: Optional[dict] = None) -> dict:
    trigger_mode = str(args.get("trigger_mode") or "").strip().lower()
    if trigger_mode != "vbus_cycle":
        raise FlashRejectedError(
            "trigger_mode must be 'vbus_cycle' for flash_firmware_unisoc_bsl_vbus",
            route=route,
        )
    def _int(name: str, default: int, lo: int, hi: int) -> int:
        raw = args.get(name)
        if raw is None or (isinstance(raw, str) and raw.strip() == ""):
            return default
        if isinstance(raw, bool):
            raise FlashRejectedError(f"{name} must be an integer in [{lo}, {hi}]", route=route)
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise FlashRejectedError(f"{name} must be an integer in [{lo}, {hi}]", route=route) from exc
        if val < lo or val > hi:
            raise FlashRejectedError(f"{name} must be an integer in [{lo}, {hi}]", route=route)
        return val
    return {
        "off_settle_seconds": _int("vbus_off_settle_seconds",
                                   _VBUS_DEFAULT_OFF_SETTLE_SECONDS,
                                   _VBUS_OFF_SETTLE_MIN, _VBUS_OFF_SETTLE_MAX),
        "entry_wait_seconds": _int("entry_wait_seconds",
                                   _VBUS_DEFAULT_ENTRY_WAIT_SECONDS, 5, 300),
    }


def _sleep_with_progress(seconds: float, progress: Progress, stage: str) -> None:
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        progress.stamp(stage=stage, remaining_s=round(remaining, 1))
        time.sleep(min(1.0, remaining))
        if time.monotonic() <= deadline - remaining + 0.0:
            # Sleep mocked as no-op without advancing clock; do not spin forever in tests.
            break


def _release_host_lock(lock_fd: int, *, locked: bool = True) -> None:
    """Release flock (if acquired) and always close lock_fd even if LOCK_UN fails."""
    try:
        if locked:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def acquire_host_lock(progress: Progress, timeout_seconds: int = 7200, lock_path: str = _HOST_LOCK_PATH) -> int:
    """Blocking flock(LOCK_EX) with 5s lock-wait PROGRESS stamps."""
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o666)
    except PermissionError:
        # protected_regular=2 blocks O_CREAT in sticky /tmp when owned by another user (e.g. android vs root).
        fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
    locked = False
    waited = 0
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if waited >= timeout_seconds:
                    raise RuntimeError(
                        f"timed out waiting for host flash lock {lock_path} after {waited}s"
                    ) from None
                progress.stamp(stage="lock-wait", waited_seconds=waited)
                time.sleep(5)
                waited += 5
                continue
            locked = True
            progress.stamp(stage="lock-held", waited_seconds=waited)
            return fd
    except BaseException:
        _release_host_lock(fd, locked=locked)
        raise


def build_spd_dump_args(
    spd_dump_bin: str,
    fw_dir: str,
    super_path: str,
    spec: Optional[Dict[str, object]] = None,
    *,
    usb_port: Optional[str] = None,
    fallback_fw_dir: Optional[str] = None,
    entry_wait_seconds: int = _VBUS_DEFAULT_ENTRY_WAIT_SECONDS,
) -> List[str]:
    """Build Scheme 2 spd_dump command line from plan.json, asserting no protected NV partitions are touched."""
    if spec is None:
        spec = _load_flash_spec(fw_dir)
    fdl1_rel, fdl1_base = spec["fdl1"]  # type: ignore[misc]
    fdl2_rel, fdl2_base = spec["fdl2"]  # type: ignore[misc]
    erases: List[str] = list(spec["erases"])  # type: ignore[arg-type]
    fdl1 = os.path.join(fw_dir, fdl1_rel)
    fdl2 = os.path.join(fw_dir, fdl2_rel)
    userdata = os.path.join(fw_dir, str(spec["userdata_rel"]))

    def _resolve_part_path(rel: str) -> str:
        primary = os.path.join(fw_dir, rel)
        if fallback_fw_dir and not os.path.isfile(primary):
            fb = os.path.join(fallback_fw_dir, rel)
            if os.path.isfile(fb):
                return fb
        return primary

    parts_to_flash: List[Tuple[str, str]] = [
        (part, _resolve_part_path(rel))
        for part, rel in spec["rel_parts"]  # type: ignore[attr-defined]
    ]
    if spec["has_super"]:
        parts_to_flash.append(("super", super_path))

    for part in erases:
        if is_protected_partition(part):
            raise RuntimeError(f"refusing to erase protected NV partition: {part}")
    for part, _ in parts_to_flash:
        if is_protected_partition(part):
            raise RuntimeError(f"refusing to write protected NV partition: {part}")

    cmd: List[str] = [spd_dump_bin]
    if usb_port is not None:
        clean_port = str(usb_port).strip()
        if not _USB_PORT_RE.match(clean_port):
            raise ValueError(f"invalid usb_port {usb_port!r}")
        cmd.extend(["--vbus-entry", "--usb-port", clean_port])
    else:
        raise ValueError("vbus branch requires a slot usb_port")
    cmd.extend([
        "--verbose", "1",
        "--wait", str(int(entry_wait_seconds)),
        "keep_charge", "1",
        "fdl", fdl1, fdl1_base,
        "fdl", fdl2, fdl2_base,
        "disable_transcode",
        "timeout", "15000",
        "blk_size", "0x8000",
        "keep_charge", "1",
    ])
    for part in erases:
        cmd.extend(["erase_part", part])
    cmd.extend(["write_part", "userdata", userdata])
    for part, img_path in parts_to_flash:
        cmd.extend(["write_part", part, img_path])
    cmd.append("reset")
    return cmd


def _terminate_and_reap(proc: subprocess.Popen) -> None:
    """SIGTERM→1s 宽限→SIGKILL→2s；总上界 3s，给引擎 8s 宽限内的隔离断电留余量。"""
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass


def run_spd_dump_vbus(
    cmd: List[str],
    serial: str,
    slot: dict,
    progress: Progress,
    log: list,
    timeout_seconds: float = _DEFAULT_SPD_DUMP_TIMEOUT_SECONDS,
    expected_usb_port: Optional[str] = None,
    vbus_report: Optional[dict] = None,
    flash_state: Optional[dict] = None,
) -> float:
    """Launch spd_dump_vbus (--vbus-entry), power the slot on after startup, and enforce total timeout."""
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError(f"spd_dump_timeout_seconds must be a finite positive number, got {timeout_seconds!r}")
    t0 = time.monotonic()
    deadline = t0 + float(timeout_seconds)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
    )
    tail: List[str] = []
    opened_ports: List[str] = []
    ready_event = threading.Event()
    reader: Optional[threading.Thread] = None

    def _read_stdout() -> None:
        if proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.rstrip()
                if not line:
                    continue
                tail.append(line)
                if len(tail) > 40:
                    tail.pop(0)
                if "vbus entry: ready" in line:
                    progress.stamp(stage="vbus-entry-ready", detail=line[:120])
                    ready_event.set()
                    continue
                pm = _SPD_OPENED_PORT_RE.search(line)
                if pm:
                    opened_ports.append(pm.group(1))
                    progress.stamp(stage="bsl-flash", detail=line[:120], elapsed_s=round(time.monotonic() - t0, 1))
                    continue
                m = _LOAD_PART_RE.search(line)
                if m:
                    progress.stamp(stage="bsl-flash", partition=m.group(1), elapsed_s=round(time.monotonic() - t0, 1))
                elif any(tag in line for tag in ("vbus entry", "BSL_REP_VER", "FDL2", "erase_partition", "RESET")):
                    progress.stamp(stage="bsl-flash", detail=line[:120], elapsed_s=round(time.monotonic() - t0, 1))
        except (OSError, ValueError):
            pass

    def _flush_early_tail() -> str:
        if reader is not None:
            reader.join(timeout=2)
        if tail:
            log.extend(tail[-15:])
            return f": {' | '.join(tail[-5:])}"
        return ""

    def _stop_and_flush_tail() -> str:
        # Timeout paths must stop/reap a live child before draining its pipe;
        # joining the reader while the child still holds stdout otherwise blocks
        # the full reader timeout and leaves a concurrent tail writer.
        _terminate_and_reap(proc)
        return _flush_early_tail()

    completed = False
    pending_reason = "isolation_pending"
    try:
        reader = threading.Thread(target=_read_stdout, daemon=True)
        reader.start()

        # Wait for the tool's readiness handshake before applying VBUS: its hotplug
        # listener is registered only when it prints "vbus entry: ready".
        ready_deadline = min(deadline, time.monotonic() + _VBUS_READY_TIMEOUT_SECONDS)
        while not ready_event.is_set():
            early_rc = proc.poll()
            if early_rc is not None:
                detail = _flush_early_tail()
                raise RuntimeError(
                    f"spd_dump_vbus exited prematurely (rc={early_rc}) before vbus power-on{detail}"
                )
            now = time.monotonic()
            if now >= deadline:
                detail = _stop_and_flush_tail()
                raise RuntimeError(
                    f"spd_dump_vbus timed out after {timeout_seconds}s before power-on{detail}")
            if now >= ready_deadline:
                detail = _stop_and_flush_tail()
                raise RuntimeError(
                    "spd_dump_vbus did not report vbus entry ready before power-on "
                    f"(timeout after {_VBUS_READY_TIMEOUT_SECONDS:.1f}s){detail}")
            ready_event.wait(timeout=min(0.05, max(0.0, ready_deadline - now)))
        if proc.poll() is not None:
            detail = _flush_early_tail()
            raise RuntimeError(
                f"spd_dump_vbus exited prematurely (rc={proc.poll()}) before vbus power-on{detail}"
            )
        if time.monotonic() >= deadline:
            detail = _stop_and_flush_tail()
            raise RuntimeError(
                f"spd_dump_vbus timed out after {timeout_seconds}s before power-on{detail}")

        if flash_state is not None:
            flash_state["power_on_issued"] = True
        progress.stamp(stage="vbus-power-on")
        on = _usb_power(serial, "on", slot)
        if vbus_report is not None:
            vbus_report.setdefault("power_actions", []).append(dict(on, phase="on"))
        if not on.get("ok"):
            raise RuntimeError(f"vbus usb-power on failed: {on.get('tail')!r}")
        if not _usb_power_echo_matches(on, slot):
            raise RuntimeError(
                f"vbus usb-power on echo slot mismatch: expected {slot['gate_port']!r}, "
                f"got {on.get('echo')!r}")
        if flash_state is not None:
            flash_state["power_on_ok"] = True

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"spd_dump_vbus timed out after {timeout_seconds}s")
            rc = proc.poll()
            if rc is not None:
                break
            try:
                rc = proc.wait(timeout=min(remaining, 0.2))
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"spd_dump_vbus timed out after {timeout_seconds}s")
                break
            except subprocess.TimeoutExpired:
                continue

        reader.join(timeout=2)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"spd_dump_vbus timed out after {timeout_seconds}s")
        elapsed = round(time.monotonic() - t0, 1)
        log.extend(tail[-15:])
        if rc != 0:
            raise RuntimeError(
                f"spd_dump_vbus exited with rc={rc} after {elapsed}s: {' | '.join(tail[-5:])}")
        if expected_usb_port is not None:
            if not opened_ports:
                raise RuntimeError(
                    f"spd_dump_vbus exited 0 without USB port binding echo "
                    f"(expected usb-port {expected_usb_port!r})")
            if any(p != expected_usb_port for p in opened_ports):
                raise RuntimeError(
                    f"spd_dump_vbus bound unexpected USB port {opened_ports!r} != expected {expected_usb_port!r}")
        completed = True
        return elapsed
    except BaseException as exc:
        if isinstance(exc, _TerminationSignal):
            pending_reason = f"signal:{exc.signal_name}"
        else:
            pending_reason = f"failure:{type(exc).__name__}"
        raise
    finally:
        if (
            not completed
            and flash_state is not None
            and flash_state.get("power_on_issued")
            and flash_state.get("critical_active")
        ):
            flash_state["pending_reason"] = pending_reason
            _write_isolation_marker(
                serial, slot, pending_reason, power_off_ok=None, log=log)
        _terminate_and_reap(proc)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if reader is not None:
            reader.join(timeout=1)


def wait_boot_completed(adb_bin: str, serial: str, progress: Progress, timeout_seconds: int) -> float:
    t0 = time.monotonic()
    deadline = t0 + max(0.0, float(timeout_seconds))
    last_stamp: Optional[float] = None
    while True:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            break
        rc, out, _ = run_adb(
            adb_bin,
            serial,
            ["shell", "getprop", "sys.boot_completed"],
            timeout=min(10.0, remaining),
        )
        now = time.monotonic()
        if now > deadline:
            break
        if rc == 0 and out.strip() == "1":
            elapsed = round(now - t0, 1)
            progress.stamp(stage="boot-ready", boot_seconds=elapsed)
            return elapsed
        if last_stamp is None or now - last_stamp >= 5.0:
            progress.stamp(stage="boot-wait", elapsed_s=round(now - t0, 1))
            last_stamp = now
            now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            break
        time.sleep(min(2.0, remaining))
        if time.monotonic() <= now:
            # Sleep mocked as no-op without advancing clock; avoid infinite spin in unit tests.
            break
    raise RuntimeError(f"device {serial} did not reach sys.boot_completed=1 within {timeout_seconds}s")


def _read_boot_id(adb_bin: str, serial: str) -> str:
    rc, out, _ = run_adb(adb_bin, serial, ["shell", "cat", "/proc/sys/kernel/random/boot_id"], timeout=10)
    if rc != 0:
        return ""
    val = out.strip()
    if not val or "permission denied" in val.lower() or "no such file" in val.lower():
        return ""
    return val


def _read_uptime_with_window(adb_bin: str, serial: str) -> Tuple[Optional[float], float, float]:
    """Read /proc/uptime once, returning (u, T0, T1) per J9 (#4006 v1.2).

    T0 is taken from the host monotonic clock immediately before the read command is
    issued and T1 immediately after it returns. The device samples u at some moment
    inside [T0, T1], so its boot moment lies within [T0 - u, T1 - u]. Read failure,
    timeout, empty or non-finite output yields u=None (no evidence).
    """
    t0 = time.monotonic()
    rc, out, _ = run_adb(adb_bin, serial, ["shell", "cat", "/proc/uptime"], timeout=10)
    t1 = time.monotonic()
    if rc != 0 or not out.strip():
        return None, t0, t1
    try:
        val = float(out.strip().split()[0])
    except (ValueError, IndexError):
        return None, t0, t1
    if not math.isfinite(val) or val < 0:
        return None, t0, t1
    return val, t0, t1


def _capture_pre_reboot_evidence(adb_bin: str, serial: str) -> dict:
    """Capture pre-flash reboot evidence (J9 #4006 v1.2).

    Only /proc/sys/kernel/random/boot_id is read here. Volatile properties are neither
    evidence nor veto, and uptime evidence only needs one successful post-flash read.
    """
    return {"pre_boot_id": _read_boot_id(adb_bin, serial)}


def _verify_post_reboot_evidence(
    adb_bin: str,
    serial: str,
    pre: dict,
    reboot_sent_at: Optional[float] = None,
) -> dict:
    """Verify reboot evidence per J9 (#4006 v1.2).

    R is the host monotonic moment taken before `adb reboot autodloader` was sent.
    /proc/uptime is read once after the flash: T0 before, T1 after (monotonic), u is
    the read value, so the device boot moment lies in [T0-u, T1-u].

    Positive evidence (only): boot_id read successfully before and after and different;
    or T0-u later than R. Veto: boot_id read successfully both times and identical;
    or T1-u not later than R. Any veto, or no positive evidence at all, is a failure.
    When T0-u is not later than R but T1-u is, uptime provides no evidence (adb return
    latency cannot make an unrebooted device pass).
    """
    pre_boot_id = pre.get("pre_boot_id") or ""
    post_boot_id = _read_boot_id(adb_bin, serial)
    post_uptime, uptime_t0, uptime_t1 = _read_uptime_with_window(adb_bin, serial)

    boot_id_both_read = bool(pre_boot_id) and bool(post_boot_id)
    boot_id_same = boot_id_both_read and pre_boot_id == post_boot_id
    boot_id_changed = boot_id_both_read and pre_boot_id != post_boot_id

    uptime_positive = False
    uptime_veto = False
    if post_uptime is not None and reboot_sent_at is not None:
        if uptime_t0 - post_uptime > reboot_sent_at:
            uptime_positive = True
        if uptime_t1 - post_uptime <= reboot_sent_at:
            uptime_veto = True

    if boot_id_same:
        raise RuntimeError(f"device did not reboot: boot_id unchanged ({pre_boot_id})")
    if uptime_veto:
        raise RuntimeError(
            "device did not reboot: uptime readback contradicts a reboot after the command "
            f"(boot moment no later than {uptime_t1 - post_uptime:.3f} on the monotonic clock, "
            f"reboot sent at {reboot_sent_at:.3f}, uptime={post_uptime})"
        )
    if not (boot_id_changed or uptime_positive):
        raise RuntimeError(
            "no positive evidence that device rebooted "
            f"(boot_id={pre_boot_id!r}->{post_boot_id!r}, uptime={post_uptime!r}, "
            f"uptime_window=[{uptime_t0:.3f}, {uptime_t1:.3f}], reboot_sent_at={reboot_sent_at})"
        )

    return {
        "boot_id_changed": boot_id_changed,
        "uptime_positive": uptime_positive,
        "pre_boot_id": pre_boot_id,
        "post_boot_id": post_boot_id,
        "post_uptime": post_uptime,
        "uptime_read_window": {"t0": uptime_t0, "t1": uptime_t1},
        "boot_moment_bounds": (
            [uptime_t0 - post_uptime, uptime_t1 - post_uptime]
            if post_uptime is not None
            else None
        ),
        "reboot_sent_at": reboot_sent_at,
    }


def _detect_storage_type(adb_bin: str, serial: str) -> str:
    rc, out, _ = run_adb(adb_bin, serial, ["shell", "cat /proc/cmdline"], timeout=15)
    if rc == 0 and out:
        m = re.search(r"sprdboot\.flash=(\w+)", out)
        if m:
            val = m.group(1).strip().lower()
            if val in ("ufs", "emmc"):
                return val
    boot_devs = getprop(adb_bin, serial, "ro.boot.boot_devices").lower()
    if "emmc" in boot_devs or "sdhci" in boot_devs:
        return "emmc"
    return "ufs"


def _parse_flash_spl_mode(raw, route: Optional[dict] = None) -> str:
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return "auto"
    if isinstance(raw, bool):
        return "always" if raw else "never"
    mode = str(raw).strip().lower()
    if mode not in ("auto", "always", "never"):
        raise FlashRejectedError(
            f"flash_spl={raw!r} must be one of 'auto', 'always', 'never'",
            route=route,
        )
    return mode


def _should_flash_spl(
    adb_bin: str,
    serial: str,
    spl_path: str,
    mode: str,
) -> Tuple[bool, str]:
    if mode == "never":
        return False, "never"
    if mode == "always":
        return True, "always"
    if not os.path.isfile(spl_path):
        return True, "auto_missing_local"
    size = os.path.getsize(spl_path)
    if size <= 0:
        return True, "auto_empty_local"
    h = hashlib.sha256()
    with open(spl_path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    expected_sha = h.hexdigest()
    rc, out, _ = run_adb(
        adb_bin,
        serial,
        ["shell", f"head -c {size} /dev/block/by-name/spl_a | sha256sum"],
        timeout=30,
    )
    remote_sha = out.strip().split()[0].lower() if rc == 0 and out.strip() else ""
    if len(remote_sha) == 64 and remote_sha == expected_sha:
        return False, "auto_match"
    return True, ("auto_mismatch" if len(remote_sha) == 64 else "auto_unreadable")


def run(args: dict, serial: str, progress: Progress, log: list) -> dict:
    signal_state = {"signum": 0, "cleaning": False}
    restore_signals = _install_termination_signal_handlers(signal_state)
    try:
        return _run_impl(args, serial, progress, log, signal_state)
    except _TerminationSignal as exc:
        if getattr(exc, "isolation_result", None) is None:
            exc.isolation_result = {"isolated": False, "skipped": True}
        raise
    finally:
        restore_signals()


def _run_impl(
    args: dict,
    serial: str,
    progress: Progress,
    log: list,
    signal_state: dict,
) -> dict:
    t0 = time.time()
    # ① 零设备访问启动自检（任何固件缓存/主机锁之前）
    ensure_firmware, FirmwareCacheError, api_err = _load_firmware_cache_api()
    if api_err is not None:
        raise FlashRejectedError(_AGENT_FW_CACHE_UNAVAILABLE)

    adb_bin = resolve_adb()
    route: Optional[dict] = None
    cs_rid: Optional[str] = None
    cs_exited = False
    vbus_report: dict = {"slot": None, "power_actions": [], "stages": {}, "isolated": False}
    try:
        version_dir, fw_dir, manifest, route = resolve_firmware_target(args)
        spd_dump_bin = resolve_spd_dump(route)
        vbus_cfg = _vbus_params(args, route=route)
        progress.stamp(stage="preflight", serial=serial, spd_dump=spd_dump_bin,
                       trigger_mode="vbus_cycle")

        flash_spl_mode = _parse_flash_spl_mode(args.get("flash_spl"), route=route)
        flash_deltanv = _bool(args.get("flash_deltanv"), True)
        storage_type = str(args.get("storage_type") or "ufs").strip().lower()
        if storage_type not in ("ufs", "emmc"):
            raise FlashRejectedError(
                f"storage_type={storage_type!r} must be 'ufs' or 'emmc'", route=route)
        spec = _load_flash_spec(
            fw_dir,
            route=route,
            storage_type=storage_type,
            include_spl=(flash_spl_mode != "never"),
            include_deltanv=flash_deltanv,
        )
        spl_rel = dict(spec["rel_parts"]).get("splloader")  # type: ignore[arg-type]
        spl_action = "none_in_plan"
        if spl_rel:
            if flash_spl_mode == "never":
                spec = _load_flash_spec(
                    fw_dir, route=route, storage_type=storage_type,
                    include_spl=False, include_deltanv=flash_deltanv)
                spl_action = "never"
            else:
                # Offline branch cannot read spl_a via adb: auto behaves as always.
                spl_action = "always_offline"

        version_prop = str(manifest["version_prop"]).strip()
        expected_version = str(manifest["version"]).strip()
        target_build_type = str(
            args.get("verify_build_type") if args.get("verify_build_type") is not None else "userdebug"
        ).strip()
        target_incremental = str(args.get("verify_incremental") or "").strip()

        partitions = [
            {"partition": "userdata", "image": str(spec["userdata_rel"])},
            *[
                {"partition": part, "image": rel}
                for part, rel in spec["rel_parts"]  # type: ignore[attr-defined]
            ],
        ]
        if spec["has_super"]:
            partitions.append({"partition": "super", "image": "bsl/super_trimmed.img"})

        # Slot map and host wrapper gates (read-only before host lock).
        slot, slot_error = _load_vbus_slot(serial)
        if slot_error is not None:
            raise FlashRejectedError(slot_error, route=route)
        vbus_report["slot"] = slot
        if not _priv_has_usb_power():
            raise FlashRejectedError(
                "stp-agent-priv lacks the usb-power capability or its "
                "usb-power/expect-slot marker (wrapper not updated on this host?)",
                route=route,
            )
        adb_state = _adb_device_state(serial, adb_bin)
        if adb_state in ("device", "unauthorized"):
            raise FlashRejectedError(
                f"device {serial} is visible to adb (state={adb_state}); this VBUS branch "
                "requires a powered-off device — use flash_firmware_unisoc_bsl (adb reboot autoloader)",
                route=route,
            )
        occupant = _slot_port_occupant(slot["gate_port"], _SYSFS_USB_BASE)
        if occupant:
            raise FlashRejectedError(
                f"slot port {slot['gate_port']} already has a USB device ({occupant}): "
                "the device looks powered on; VBUS flash requires a powered-off device",
                route=route,
            )

        is_dry_run = _bool(args.get("dry_run"), False)
        if is_dry_run:
            return {
                "metrics": {
                    "dry_run": True,
                    "trigger_mode": "vbus_cycle",
                    "firmware_dir": fw_dir,
                    "fdl": {
                        "fdl1": {"file": spec["fdl1"][0], "base": spec["fdl1"][1]},
                        "fdl2": {"file": spec["fdl2"][0], "base": spec["fdl2"][1]},
                    },
                    "erases": list(spec["erases"]),
                    "skipped_erases": list(spec["skipped_erases"]),
                    "partitions": partitions,
                    "route": route,
                    "vbus": {"slot": slot, "power_actions": [], "stages": {}, "isolated": False},
                    "version_prop": version_prop,
                    "expected_version": expected_version,
                    "storage_type": storage_type,
                    "flash_spl": flash_spl_mode,
                    "spl_action": spl_action,
                    "flash_deltanv": flash_deltanv,
                }
            }

        spd_dump_timeout = _parse_positive_finite_float(
            args.get("spd_dump_timeout_seconds"),
            "spd_dump_timeout_seconds",
            float(_DEFAULT_SPD_DUMP_TIMEOUT_SECONDS),
            route=route,
        )
        verify_wait = int(args.get("verify_wait_seconds", 300))
        if verify_wait < 1:
            raise FlashRejectedError(
                f"verify_wait_seconds must be >= 1, got {verify_wait}", route=route)
        boot_stabilize_seconds = _parse_non_negative_finite_float(
            args.get("boot_stabilize_seconds"),
            "boot_stabilize_seconds",
            float(_DEFAULT_BOOT_STABILIZE_SECONDS),
            route=route,
        )
        hold_lock_until_boot = _bool(args.get("hold_lock_until_boot"), True)
        lock_timeout = int(args.get("lock_timeout_seconds", 7200))
        allow_nfs = _bool(args.get("allow_nfs_direct_fallback"), False)
        allow_bypass = _bool(args.get("allow_permit_bypass"), False)

        cache_t0 = time.time()
        flash_state = {
            "power_on_issued": False,
            "power_on_ok": False,
            "critical_active": False,
        }
        success = False
        boot_seconds: Optional[float] = None
        stabilize_actual = 0.0
        fc_metrics: Optional[dict] = None
        flash_seconds = 0.0
        post_version = ""
        post_build_type = ""
        post_incremental = ""
        root_uid = ""
        ignored_download_ports: List[str] = []

        try:
            with ensure_firmware(
                version_dir,
                profile="unisoc_bsl",
                progress_callback=progress.stamp,
                allow_nfs_direct_fallback=allow_nfs,
                allow_permit_bypass=allow_bypass,
                label=str(route.get("version") or "") or None,
            ) as fw_cache:
                fc_metrics = _firmware_cache_metrics(fw_cache, time.time() - cache_t0)
                local_images = os.path.join(str(fw_cache.local_dir), "images")
                cached_super = ""
                if spec["has_super"]:
                    cached_super = os.path.join(local_images, "bsl", "super_trimmed.img")
                    if not os.path.isfile(cached_super):
                        raise FlashRejectedError(
                            f"sealed BSL cache missing trimmed super: {cached_super}",
                            route=route,
                        )

                lock_fd = acquire_host_lock(progress, timeout_seconds=lock_timeout)
                try:
                    # Re-read the slot map inside the lock; a mapping drift must not
                    # power-cycle a different slot than the one validated above.
                    slot_now, slot_now_err = _load_vbus_slot(serial)
                    if slot_now_err is not None or slot_now != slot:
                        raise FlashRejectedError(
                            f"usb power slot changed while waiting for host lock: {slot_now_err or slot_now!r}",
                            route=route,
                        )
                    occupant_now = _slot_port_occupant(slot["gate_port"], _SYSFS_USB_BASE)
                    if occupant_now:
                        raise FlashRejectedError(
                            f"slot port {slot['gate_port']} acquired an unexpected USB device "
                            f"while waiting for host lock: {occupant_now}",
                            route=route,
                        )
                    ignored_download_ports = check_no_unisoc_download_port(
                        route=route,
                        wait_seconds=0.0,
                        target_usb_port=slot["gate_port"],
                        log=log,
                        progress=progress,
                    )
                    try:
                        cs_rid = _cs_request_enter(
                            min_critical_section_seconds=_MIN_CRITICAL_SECTION_SECONDS,
                            step_key="flash_firmware_unisoc_bsl_vbus",
                        )
                    except CriticalSectionDenied as exc:
                        raise FlashRejectedError(
                            f"critical_section_enter_denied:{exc.reason}",
                            route=route,
                        ) from exc
                    progress.stamp(
                        stage="critical-section-enter",
                        granted=cs_rid is not None,
                        request_id=cs_rid or "",
                    )

                    try:
                        off = _usb_power(serial, "off", slot)
                        vbus_report["power_actions"].append(dict(off, phase="off"))
                        if not off.get("ok"):
                            raise RuntimeError(
                                f"vbus usb-power off failed: {off.get('tail')!r}")
                        if not _usb_power_echo_matches(off, slot):
                            raise RuntimeError(
                                f"vbus usb-power off echo slot mismatch: expected "
                                f"{slot['gate_port']!r}, got {off.get('echo')!r}")
                        progress.stamp(stage="vbus-power-off", ok=True)
                        _sleep_with_progress(
                            vbus_cfg["off_settle_seconds"], progress, "vbus-settle")

                        cmd = build_spd_dump_args(
                            spd_dump_bin,
                            local_images,
                            cached_super,
                            spec=spec,
                            usb_port=slot["gate_port"],
                            fallback_fw_dir=fw_dir,
                            entry_wait_seconds=vbus_cfg["entry_wait_seconds"],
                        )
                        flash_state["critical_active"] = True
                        try:
                            flash_seconds = run_spd_dump_vbus(
                                cmd,
                                serial,
                                slot,
                                progress,
                                log,
                                timeout_seconds=spd_dump_timeout,
                                expected_usb_port=slot["gate_port"],
                                vbus_report=vbus_report,
                                flash_state=flash_state,
                            )
                            _wait_download_port_clear(slot["gate_port"], log)
                            if hold_lock_until_boot:
                                boot_seconds = wait_boot_completed(
                                    adb_bin, serial, progress, verify_wait)
                                stabilize_actual = _wait_boot_stabilize(
                                    boot_stabilize_seconds, progress)
                        except BaseException as exc:
                            if (
                                flash_state.get("power_on_issued")
                                and flash_state.get("critical_active")
                            ):
                                signal_state["cleaning"] = True
                                if isinstance(exc, _TerminationSignal):
                                    reason = f"signal:{exc.signal_name}"
                                    progress.stamp(
                                        stage="signal-cleanup", signal=exc.signal_name)
                                else:
                                    reason = f"failure:{type(exc).__name__}"
                                marker = _write_isolation_marker(
                                    serial, slot, reason, power_off_ok=None, log=log)
                                iso_ok = False
                                iso_tail = ""
                                try:
                                    iso = _usb_power(serial, "off", slot)
                                    vbus_report["power_actions"].append(
                                        dict(iso, phase="isolate"))
                                    iso_ok = bool(
                                        iso.get("ok")
                                        and _usb_power_echo_matches(iso, slot)
                                    )
                                    iso_tail = str(iso.get("tail") or "")
                                    vbus_report["isolated"] = iso_ok
                                except Exception as iso_exc:
                                    iso_tail = str(iso_exc)
                                if marker is not None:
                                    updated = _write_isolation_marker(
                                        serial,
                                        slot,
                                        reason,
                                        power_off_ok=iso_ok,
                                        power_off_tail=iso_tail,
                                        log=log,
                                    )
                                    if updated is not None:
                                        marker = updated
                                    vbus_report["isolation_marker"] = marker
                                progress.stamp(
                                    stage="vbus-isolate",
                                    reason=reason,
                                    isolated=iso_ok,
                                )
                                if isinstance(exc, _TerminationSignal):
                                    exc.isolation_result = {
                                        "isolated": iso_ok,
                                        "power_off_ok": iso_ok,
                                        "marker": marker,
                                    }
                            raise
                        finally:
                            flash_state["critical_active"] = False
                    except BaseException:
                        raise
                finally:
                    _release_host_lock(lock_fd, locked=True)

                if boot_seconds is None:
                    boot_seconds = wait_boot_completed(adb_bin, serial, progress, verify_wait)
                progress.stamp(stage="verify")
                post_version = getprop(adb_bin, serial, version_prop)
                if post_version != expected_version:
                    raise FlashRejectedError(
                        f"post-flash {version_prop}={post_version!r} != "
                        f"manifest.version={expected_version!r}",
                        route=route,
                    )
                post_build_type = getprop(adb_bin, serial, "ro.build.type")
                post_incremental = getprop(adb_bin, serial, "ro.build.version.incremental")
                if target_build_type and post_build_type != target_build_type:
                    raise FlashRejectedError(
                        f"post-flash ro.build.type={post_build_type!r} != {target_build_type!r}",
                        route=route,
                    )
                if target_incremental and post_incremental != target_incremental:
                    raise FlashRejectedError(
                        f"post-flash incremental={post_incremental!r} != {target_incremental!r}",
                        route=route,
                    )
                if _bool(args.get("verify_root"), True):
                    run_adb(adb_bin, serial, ["root"], timeout=15)
                    time.sleep(2.0)
                    _, root_uid, _ = run_adb(adb_bin, serial, ["shell", "id"], timeout=15)
                    if "uid=0(root)" not in root_uid:
                        raise FlashRejectedError(
                            f"post-flash adb root failed: {root_uid!r}", route=route)
                success = True
                _clear_isolation_marker(serial, log)
        except FirmwareCacheError as exc:
            code = getattr(exc, "code", None) or str(exc)
            raise FlashRejectedError(code, route=route) from exc

        if cs_rid is not None:
            cs_exited = True
            _cs_request_exit(
                cs_rid,
                timeout_seconds=3.0 if signal_state.get("signum") else 10.0,
            )
            progress.stamp(stage="critical-section-exit", request_id=cs_rid)

        return {
            "metrics": {
                "trigger_mode": "vbus_cycle",
                "firmware_dir": local_images,
                "source_firmware_dir": fw_dir,
                "fdl": {
                    "fdl1": {"file": spec["fdl1"][0], "base": spec["fdl1"][1]},
                    "fdl2": {"file": spec["fdl2"][0], "base": spec["fdl2"][1]},
                },
                "erases": list(spec["erases"]),
                "skipped_erases": list(spec["skipped_erases"]),
                "partitions": partitions,
                "route": route,
                "usb_port": slot["gate_port"],
                "vbus": vbus_report,
                "version_prop": version_prop,
                "expected_version": expected_version,
                "post_version": post_version,
                "post_build_type": post_build_type,
                "post_incremental": post_incremental,
                "root_uid": root_uid,
                "flash_duration_seconds": flash_seconds,
                "boot_duration_seconds": boot_seconds,
                "lock_held_until_boot": hold_lock_until_boot,
                "boot_stabilize_seconds": stabilize_actual,
                "storage_type": storage_type,
                "flash_spl": flash_spl_mode,
                "spl_action": spl_action,
                "flash_deltanv": flash_deltanv,
                "non_target_download_ports_ignored": ignored_download_ports,
                "warnings": [entry for entry in log if entry.startswith("WARNING:")],
                "duration_seconds": round(time.time() - t0, 1),
                "firmware_cache": fc_metrics,
                "critical_section_request_id": cs_rid,
            }
        }
    except Exception as exc:
        if route is not None and not hasattr(exc, "route"):
            try:
                setattr(exc, "route", route)
            except Exception:
                pass
        raise
    finally:
        signal_state["cleaning"] = True
        if cs_rid is not None and not cs_exited:
            cs_exited = True
            _cs_request_exit(
                cs_rid,
                timeout_seconds=3.0 if signal_state.get("signum") else 10.0,
            )


def main() -> None:
    args = _params()
    serial = _env("STP_DEVICE_SERIAL", "")

    if len(sys.argv) > 1:
        i = 1
        while i < len(sys.argv):
            a = sys.argv[i]
            if a == "--serial":
                serial = sys.argv[i + 1]; i += 2
            elif a == "--firmware-dir":
                args["firmware_dir"] = sys.argv[i + 1]; i += 2
            elif a == "--cache-dir":
                # v1.0.7：私有 /var/tmp/stp_flash 已退役；保留 CLI 兼容但忽略。
                i += 2
            elif a == "--dry-run":
                args["dry_run"] = True; i += 1
            elif a == "--force":
                args["force"] = True; i += 1
            else:
                print(f"unknown arg {a}", file=sys.stderr)
                sys.exit(2)

    if not serial:
        _output(False, error_message="STP_DEVICE_SERIAL is not set")
        return

    progress = Progress()
    log: list = []
    try:
        result = run(args, serial, progress, log)
        if result.get("skipped"):
            _output(True, skipped=True, metrics=result.get("metrics", {}), error_message="")
        else:
            _output(True, metrics=result["metrics"])
    except _TerminationSignal as exc:
        iso = getattr(exc, "isolation_result", None) or {}
        if not iso or iso.get("skipped"):
            detail = "no slot power change"
        elif iso.get("isolated"):
            detail = "slot isolated by usb-power off"
        else:
            detail = "slot isolation FAILED (usb-power off not confirmed)"
        metrics: dict = {
            "signal": exc.signal_name,
            "isolated": bool(iso.get("isolated")),
            "log_tail": log[-10:],
        }
        if iso.get("marker") is not None:
            metrics["isolation_marker"] = iso["marker"]
        _output(
            False,
            error_message=f"terminated by {exc.signal_name} during VBUS flash; {detail}",
            metrics=metrics,
        )
    except Exception as exc:  # noqa: BLE001 - contract: always emit JSON
        err_metrics: dict = {"log_tail": log[-10:]}
        route = getattr(exc, "route", None)
        if route is not None:
            err_metrics["route"] = route
        msg = str(exc)
        if _AGENT_FW_CACHE_UNAVAILABLE in msg:
            msg = _AGENT_FW_CACHE_UNAVAILABLE
        _output(False, error_message=msg, metrics=err_metrics)


if __name__ == "__main__":
    main()
