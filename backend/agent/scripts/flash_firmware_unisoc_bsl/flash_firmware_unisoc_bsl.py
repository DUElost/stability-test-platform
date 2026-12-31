#!/usr/bin/env python3
"""Flash one Unisoc (SPRD) device via BSL/FDL2 (spd_dump) using Scheme 2 silent direct boot.

Implements Scheme 2 flashing inside the STP agent script contract:
1. Resolve firmware target (explicit firmware_dir, family+version, or family+latest.json)
   and bind device identity (ro.product.model / device / name) against manifest.json.
2. Load strict flash specification from source images/plan.json (FDL1/FDL2 files & load
   bases, whitelist-filtered EraseFlash2 list, UserData, writable partitions).
3. Enforce pre-flash battery gate (battery_min_level=5, skip_battery=false) and
   target USB port resolution; `dry_run=true` also runs the USB bus 1782:4d00 gate.
4. Ensure Agent L1 firmware cache (profile=unisoc_bsl) outside the host flash lock,
   holding LOCK_SH for the flash lifetime; unsealed targets fail-closed with
   firmware_unsealed_not_supported before any host lock or device state change.
   Local images live at <cache>/images; trimmed super at images/bsl/super_trimmed.img.
5. Acquire host-wide serialization lock (/tmp/stp-flash-firmware.lock, shared with
   flash_firmware and flash_firmware_unisoc), emitting stage=lock-wait PROGRESS stamps
   every 5s so queued devices are not killed by step stall detection.
6. Inside the host lock, verify no residual Unisoc download port (1782:4d00) exists on
   the USB bus, switch device to BSL mode via `adb reboot autodloader`, and execute
   `spd_dump` under a bounded total duration timeout, terminating and reaping the child
   on any failure.
7. Verify positive reboot evidence and read back manifest.version_prop == manifest.version
   after cold boot, plus optional build_type / incremental / root checks.

v1.0.15（2026-12-31）：修复 `v1.0.13`（`0x00a2`/`0x0084`）与 `v1.0.14`（`0x008a`）写入 `l_fixnv1_a` 失败：
1. 反汇编 `lk-fdl2-sign.bin` 证实：`dl_download_start` 要求 NV 上传长度 `<= FIXNV_SIZE`（`0x100000`），
   且 `dl_write_nv_img` 会自行构建 `0x200` 字节 `VN\x00\x00` 分区头（`version=0x65`）并同时写入
   主备分区（`l_fixnv1_a` / `l_fixnv2_a`）；`v1.0.14` 预置头并填充至 `0x100200` 导致 `START_DATA` 报
   `0x008a`（`BSL_REP_DOWN_SIZE_ERROR`）。
2. `verify_nv_checksum` 在末块 `MIDST_DATA` 收齐时校验 `uint32(byte_sum(buf, len)) == START_DATA.checksum`；
   `spd_dump@20261119` 的 `write_part` 仅发 76 字节头（无 4 字节 checksum，FDL2 按 `0` 校验），导致
   `v1.0.13` 末块报 `0x00a2`、后续 `END_DATA` 报 `0x0084`。
3. 移除 `merge_unisoc_fixnv` 的 `0x200` 头重建与 `0x100000` 零填充，输出裸合并 NV payload（同时在
   `merge_stats` 记录 `nv_bytes` 与 `nv_checksum`）；将 `requires_tools.spd_dump` 升至 `20261231`，
   合并 NV 分区改走 `spd_dump write_nv`（发送 80 字节 `BSL_CMD_START_DATA` 携带 32-bit 字节和校验）。

v1.0.14（2026-12-31）：（已由 `v1.0.15` 取代）曾尝试在 `merge_unisoc_fixnv` 预置 `0x200` `VN\x00\x00` 头并填充至 `0x100200`，真机金丝雀在 `START_DATA` 报 `0x008a`。

v1.0.13（2026-12-30 / #4735）：DLoader 口径 NV 校准保留合并（`flash_nv_merge`，默认 true）。
1. 计划含单个 NV 目标（`NV_LTE`/`NV_NR` 或 `NV_COMM*`，保护分区由 `is_protected_partition` 继续拦未合并直写）时，
   在 ADR-0065 临界区 `enter` 许可之后备份设备 NV（先 `adb root` 等 adbd 恢复 + `dd`/`pull`，失败回退
   `spd_dump read_part`，长度取 PAC XML `<Partition size>` 分区字节数而非固定 2 MiB），按 XML `<NVBackup>`
   把设备校准项合入目标 PAC nvitem，再随 `write_part` 写入合并产物。空 `NVBackup`、`copied=0`、
   校准长度/版本不一致、XML 多义或存量封包 cache 缺 XML/nvitem 回退源镜像目录失败均 fail-closed。
2. 多 NV 目标 plan 在 `_load_flash_spec` 显式拒绝（暂不支持一次刷写合并多个 NV 分区）。

v1.0.12（2026-12-07）：对齐 Windows ResearchDownload 默认刷写策略，支持刷写 `splloader`
（`spl_a`）与 `*_deltanv*`（`Modem_LTE_DELTANV` / `Modem_NR_DELTANV`）：
1. 基于 P525AAN（`rfhw.id=41008`）72 小时同机对照实验：仅补刷 `spl_a` 或 `spl_a` +
   `l_deltanv_a` 均零触发 `layer1_adx_dsp.c:675` Modem Assert，未更新 `spl_a` 的对照组
   2/2 在约 10 小时内稳定复现。
2. 新增 `flash_spl`（`"auto"|"always"|"never"`，默认 `"auto"`）：从 `/proc/cmdline`
   `sprdboot.flash` / `ro.boot.boot_devices` 识别 `ufs`/`emmc` 以只选 `SPLLoaderUFS` 或
   `SPLLoaderEMMC`；`"auto"` 下回读 `spl_a` 头部 sha256，与目标镜像一致则跳过、不一致或
   无权限回读时写入 `splloader`（不提前 `erase_part splloader`，直接覆盖写入）。
3. 新增 `flash_deltanv`（默认 `True`）：即使 `plan.json` 仍标 `preserve=true`，仍写入
   `Modem_LTE_DELTANV` / `Modem_NR_DELTANV`；同时支持对旧版已封包缓存从 NFS `fw_dir`
   回退读取这几个小镜像。`prodnv`、`calinv`、`miscdata`、`persist`、`*_fixnv*`、
   `*_runtimenv*`、`nr_factorynv`、`nr_downloadnv*` 仍保持严格保护。

v1.0.11（2026-11-30 / #4206 B12 U6 / ADR-0065）：接入 UDS `critical_section_guard`
握手。`capabilities.json` 声明 `critical_section_guard` + `min_critical_section_seconds=300`
+ `default_max_critical_section_seconds=3600`，**不**把 `atomic_commit` 写入
`requires_agent_capabilities`（D5.6 旧 Agent 滚动兼容）。当
`STP_CRITICAL_SECTION_REQUIRED=1` 时，在持主机锁且完成下载口门禁之后、首次
`adb reboot autodloader` / `spd_dump` 写入之前阻塞 `enter`；被拒或通道异常零硬件
写操作 fail-closed；烧写与必要校验完成后 best-effort 发 UDS `exit`（exit 失败不得
倒打已成功烧写）。无 `REQUIRED=1` 时按旧兼容路径继续。

v1.0.10（2026-11-26 / #3995）：基于 2026-11-25 P525AAN 批量刷机复盘（PlanRun 1679）两项加固——
1. 锁内覆盖刷后冷启动稳定窗：新增 `hold_lock_until_boot`（默认 `True`）与
   `boot_stabilize_seconds`（默认 `5.0`，0 关闭），在释放 `/tmp/stp-flash-firmware.lock`
   前等待 `sys.boot_completed=1` 并静置稳定，避免前一台冷启动二次 USB 重枚举撞上后一台
   `spd_dump` 写分区触发 `timeout reached` 死锁；
2. 口级绑定模式下收窄锁内 `1782:4d00` 门禁：当 `require_port_binding=True` 且已解析唯一
   `usb_port`（传 `--usb-port` 且退出后核验 `Opened 1782:4d00 on usb-port <port>`）时，
   `check_no_unisoc_download_port` 仅拦截目标物理口本身，非目标口残留孤儿 `1782:4d00`
   记录告警并写入 `metrics.non_target_download_ports_ignored` 而不连坐整机；未绑口模式
   （`require_port_binding=False`）仍维持全总线 fail-closed。

v1.0.9（2026-11-24 / #3995）：主机锁交接双保险防 `1782:4d00` sysfs 尾影竞态——
`run_spd_dump` 正常返回后释放 `/tmp/stp-flash-firmware.lock` 前等待自身下载口从
sysfs 摘除（上限 10s）；锁内 `check_no_unisoc_download_port` 增加短宽限轮询
（默认 5s，`download_port_clear_wait_seconds` 可配），持续存在仍 fail-closed。

v1.0.8（2026-11-24 / #4066）：移除正常刷机路径锁外 `check_no_unisoc_download_port`
（仅在持主机锁后与 `dry_run` 预检执行），避免同主机 `N > effective_slots` 或跨
PlanRun 重叠排队设备误判同伴正在使用的 `1782:4d00`；`run_spd_dump` 提前启动
stdout/stderr 读取线程，确保 `spd_dump` 早退输出完整进入 `metrics.log_tail`。

v1.0.7（2026-11-23 / #4086 U4 / ADR-0064 D4）：退役 /var/tmp/stp_flash 私有缓存与
主机侧裁剪/锁内拷贝；统一接入 agent.firmware_cache；启动前 fail-closed 校验
FIRMWARE_CACHE_API_VERSION==1。

STP agent script contract:
    env  STP_DEVICE_SERIAL          target serial (required)
         STP_ADB_PATH               default "adb"
         STP_SPD_DUMP_DIR           registered tool package root (requires_tools spd_dump);
                                    must contain an executable spd_dump; no fallback since 1.0.4
         STP_NFS_ROOT               default "/mnt/stp-aee"
         STP_FLASH_FIRMWARE_ROOT    optional override for {STP_NFS_ROOT}/firmware
         STP_FLASH_FIRMWARE_VERSION optional override for version
         STP_STEP_PARAMS            JSON params
    out  one JSON line on stdout: {success, skipped, metrics|error_message}
    log  "PROGRESS {json}" lines on stderr
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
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
_NV_MERGE_IDS = frozenset({"NV_LTE", "NV_NR"})
_NV_MERGE_FLUSH_TYPES = frozenset({"NV_COMM_SLOT", "NV_COMM"})
_NV_FLASH_HEADER_MAGIC = b"VN\x00\x00"
_NV_FLASH_HEADER_SIZE = 0x200

_TAIL_PARTITIONS = frozenset({"cache", "blackbox"})
_SKIP_PLAN_IDS = frozenset({"FDL", "FDL2"})
_SKIP_PLAN_TYPES = frozenset({"FDL", "NAND_FDL", "EraseFlash2"})

_LOAD_PART_RE = re.compile(r"load_partition:\s*([^,\s]+)")
_USB_PORT_RE = re.compile(r"^[1-9][0-9]*-[1-9][0-9]*(?:\.[1-9][0-9]*){0,6}\Z")
_SPD_OPENED_PORT_RE = re.compile(r"Opened\s+1782:4d00\s+on\s+usb-port\s+([^\s]+)")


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
        payload = {"seq": self.seq, "step": "flash_unisoc_bsl", **fields}
        sys.stderr.write(_PROGRESS_PREFIX + json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()


def _output(success: bool, **kwargs) -> None:
    payload = {"success": success, "skipped": False, **kwargs}
    print(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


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
    nv_merge_target: Optional[Tuple[str, str]] = None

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
            if (fid in _NV_MERGE_IDS or ftype in _NV_MERGE_FLUSH_TYPES) and rel_path:
                if nv_merge_target is not None and nv_merge_target[0] != part:
                    raise FlashRejectedError(
                        f"plan.json has multiple NV merge targets "
                        f"({nv_merge_target[0]!r} and {part!r}); only a single NV merge target "
                        f"is supported in {plan_path}",
                        route=route,
                    )
                if nv_merge_target is None:
                    nv_merge_target = (part, rel_path)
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
        "nv_merge_target": nv_merge_target,
    }


def parse_xml_nv_backup_ids(xml_path: str) -> List[Tuple[int, str]]:
    """Parse <NVBackup> items from PAC XML matching DLoader NVBackup rules."""
    tree = ET.parse(xml_path)
    root = tree.getroot()
    ids: List[Tuple[int, str]] = []
    seen: set = set()
    for nvb in root.iter("NVBackup"):
        if nvb.attrib.get("backup", "1") != "1":
            continue
        for item in nvb.findall("NVItem"):
            if item.attrib.get("backup", "1") != "1":
                continue
            bf = item.find("BackupFlag")
            if bf is not None and bf.attrib.get("use", "0") != "1":
                continue
            name = str(item.attrib.get("name") or "").strip()
            raw_id = (item.findtext("ID") or "").strip()
            if not raw_id:
                continue
            val = int(raw_id, 16) if raw_id.lower().startswith("0x") else int(raw_id)
            if val == 0xFFFFFFFF:
                if name == "Calibration":
                    nid = 0x2
                elif name == "TD_Calibration":
                    nid = 0x516
                else:
                    continue
            else:
                nid = val
            if nid not in seen:
                seen.add(nid)
                ids.append((nid, name))
    return ids


def index_unisoc_nv_payload(buf: bytes) -> Tuple[bytes, Dict[int, Tuple[int, int]]]:
    """Validate Unisoc NV binary (stripping 0x200 flash header if present) and index item offsets."""
    nv = buf[_NV_FLASH_HEADER_SIZE:] if buf[:4] == _NV_FLASH_HEADER_MAGIC else buf
    if len(nv) <= 4:
        raise ValueError(f"NV payload too short: {len(nv)} bytes")
    items: Dict[int, Tuple[int, int]] = {}
    pos = 4
    found_end = False
    while pos + 4 <= len(nv):
        nid, nlen = struct.unpack_from("<HH", nv, pos)
        if nid == 0xFFFF:
            found_end = True
            break
        if nid == 0 and nlen == 0:
            raise ValueError(f"invalid zero NV entry at offset {hex(pos)}")
        if pos + 4 + nlen > len(nv):
            raise ValueError(f"truncated NV item {hex(nid)} at offset {hex(pos)} (len={nlen})")
        items[nid] = (pos + 4, nlen)
        pos += 4 + ((nlen + 3) & ~3)
    if not found_end:
        raise ValueError("NV payload missing 0xFFFF end marker")
    return nv, items


def merge_unisoc_fixnv(
    dev_raw: bytes,
    pac_nv: bytes,
    backup_ids: List[Tuple[int, str]],
) -> Tuple[bytes, Dict[str, int]]:
    """Merge device calibration/backup NV items into target PAC nvitem.bin per DLoader rules.

    Outputs the raw NV payload (no 0x200 ``VN\\x00\\x00`` flash header, no padding to FIXNV_SIZE):
    FDL2 ``dl_download_start`` enforces ``size <= FIXNV_SIZE`` (0x100000), verifies the 32-bit
    byte-sum passed in the 80-byte ``BSL_CMD_START_DATA`` packet (via ``spd_dump write_nv``), and
    ``dl_write_nv_img`` itself constructs and writes the 0x200 header to primary and backup slots.
    """
    dev_nv, dev_idx = index_unisoc_nv_payload(dev_raw)
    pac_clean, pac_idx = index_unisoc_nv_payload(pac_nv)
    merged = bytearray(pac_clean)
    struct.pack_into("<I", merged, 0, int(time.monotonic_ns()) & 0xFFFFFFFF)

    if not backup_ids:
        raise ValueError("NVBackup item list is empty; refusing to write unmerged NV")

    copied = 0
    for nid, name in backup_ids:
        if nid not in dev_idx or nid not in pac_idx:
            continue
        doff, dlen = dev_idx[nid]
        poff, plen = pac_idx[nid]
        if dlen != plen:
            raise ValueError(
                f"NV backup item length mismatch for {name} ({hex(nid)}): "
                f"device={dlen}, pac={plen}"
            )
        if nid in (0x2, 0x516) and dlen >= 2:
            if dev_nv[doff:doff + 2] != pac_clean[poff:poff + 2]:
                raise ValueError(
                    f"NV calibration version mismatch for {name} ({hex(nid)}): "
                    f"device={dev_nv[doff:doff + 2].hex()}, pac={pac_clean[poff:poff + 2].hex()}"
                )
        merged[poff:poff + plen] = dev_nv[doff:doff + dlen]
        copied += 1

    if copied == 0:
        raise ValueError(
            f"no NVBackup items matched between device and PAC "
            f"(total_backup_ids={len(backup_ids)}); refusing to write unmerged NV"
        )

    out_bytes = bytes(merged)
    return out_bytes, {
        "copied": copied,
        "total_backup_ids": len(backup_ids),
        "dev_items": len(dev_idx),
        "pac_items": len(pac_idx),
        "nv_bytes": len(out_bytes),
        "nv_checksum": sum(out_bytes) & 0xFFFFFFFF,
    }


def _xml_has_nv_backup(xml_path: str) -> bool:
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError):
        return False
    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag.split("}")[-1] == "NVBackup":
            return True
    return False


def _find_nv_xml_path(*search_dirs: Optional[str]) -> Optional[str]:
    """Return the unique XML containing <NVBackup> in the first matching dir, else None."""
    for d in search_dirs:
        if not d or not os.path.isdir(d):
            continue
        xmls = sorted(
            os.path.join(d, f)
            for f in os.listdir(d)
            if f.lower().endswith(".xml")
            and os.path.isfile(os.path.join(d, f))
        )
        nvb_xmls = [p for p in xmls if _xml_has_nv_backup(p)]
        if len(nvb_xmls) == 1:
            return nvb_xmls[0]
        if len(nvb_xmls) > 1:
            return None
    return None


def parse_xml_partition_size_bytes(xml_path: str, partition: str) -> Optional[int]:
    """Read <Partition id="..." size="<MiB>"> size in bytes (None if absent/dynamic)."""
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError):
        return None
    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if tag.split("}")[-1] != "Partition":
            continue
        pid = str(el.attrib.get("id") or el.attrib.get("name") or "").strip()
        if pid != partition:
            continue
        raw_size = str(el.attrib.get("size") or "").strip()
        try:
            val = int(raw_size, 16) if raw_size.lower().startswith("0x") else int(raw_size)
        except ValueError:
            return None
        if val <= 0 or val >= 0xFFFFFFFF or val > 512:
            return None
        return val * 1024 * 1024
    return None


def _backup_device_nv_partition(
    adb_bin: str,
    serial: str,
    spd_dump_bin: str,
    nv_part: str,
    fdl1: str,
    fdl1_base: str,
    fdl2: str,
    fdl2_base: str,
    out_path: str,
    *,
    usb_port: Optional[str],
    progress: Progress,
    log: list,
    read_size_bytes: Optional[int] = None,
) -> Tuple[bytes, str]:
    """Read existing fixnv partition via adb root (fast) or spd_dump read_part fallback."""
    remote_tmp = f"/data/local/tmp/_stp_nv_bk_{os.getpid()}.bin"
    run_adb(adb_bin, serial, ["root"], timeout=15)
    time.sleep(2.0)
    for attempt in range(10):
        gs_rc, gs_out, _ = run_adb(adb_bin, serial, ["get-state"], timeout=10)
        if gs_rc == 0 and gs_out.strip() == "device":
            break
        if attempt < 9:
            time.sleep(1.0)

    rc_cp = -1
    for attempt in range(3):
        rc_cp, _, _ = run_adb(
            adb_bin,
            serial,
            ["shell", f"dd if=/dev/block/by-name/{nv_part} of={remote_tmp} bs=1048576"],
            timeout=60,
        )
        if rc_cp == 0:
            break
        if attempt < 2:
            time.sleep(1.0)
    if rc_cp == 0:
        rc_pull, _, _ = run_adb(adb_bin, serial, ["pull", remote_tmp, out_path], timeout=30)
        run_adb(adb_bin, serial, ["shell", f"rm -f {remote_tmp}"], timeout=10)
        if rc_pull == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            with open(out_path, "rb") as fh:
                return fh.read(), "adb_pull"

    run_adb(adb_bin, serial, ["shell", f"rm -f {remote_tmp}"], timeout=10)
    cmd: List[str] = [spd_dump_bin]
    if usb_port is not None:
        cmd.extend(["--usb-port", usb_port])
    cmd.extend([
        "--verbose", "1",
        "--wait", "60",
        "keep_charge", "1",
        "fdl", fdl1, fdl1_base,
        "fdl", fdl2, fdl2_base,
        "disable_transcode",
        "timeout", "15000",
        "read_part", nv_part, "0",
        hex(int(read_size_bytes)) if read_size_bytes and read_size_bytes > 0 else "0x200000",
        out_path,
        "reset",
    ])
    progress.stamp(stage="nv-backup-bsl", partition=nv_part)
    run_spd_dump(
        cmd,
        adb_bin,
        serial,
        progress,
        log,
        timeout_seconds=180.0,
        expected_usb_port=usb_port,
    )
    _wait_download_port_clear(usb_port, log)
    wait_boot_completed(adb_bin, serial, progress, 180)
    with open(out_path, "rb") as fh:
        return fh.read(), "spd_dump_read_part"


def resolve_adb() -> str:
    return _env("STP_ADB_PATH", "adb") or "adb"


def resolve_spd_dump(route: Optional[dict] = None) -> str:
    """L2 (#4006 v1.3): spd_dump 只来自 STP_SPD_DUMP_DIR（注册工具包根）。

    1.0.4 删除 STP_SPD_DUMP_PATH / PATH / 固定路径三种回退；拒绝带路由。
    """
    tool_dir = _env("STP_SPD_DUMP_DIR", "").strip()
    if not tool_dir:
        raise FlashRejectedError(
            "STP_SPD_DUMP_DIR is not set: spd_dump must come from the registered tool "
            "package (requires_tools spd_dump); STP_SPD_DUMP_PATH / PATH / fixed-path "
            "fallbacks were removed in 1.0.4",
            route=route,
        )
    candidate = os.path.join(tool_dir, "spd_dump")
    if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
        raise FlashRejectedError(
            f"spd_dump not found or not executable under STP_SPD_DUMP_DIR: {candidate!r} "
            "(the tool package root must contain an executable spd_dump)",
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


def resolve_firmware_target(args: dict, adb_bin: str, serial: str) -> Tuple[str, str, dict, dict]:
    """Resolve firmware version dir, images dir, validated manifest, and route decision across all 3 routes."""
    explicit = str(args.get("firmware_dir") or "").strip()
    family = str(args.get("family") or "").strip()
    explicit_version = _env("STP_FLASH_FIRMWARE_VERSION", "") or str(args.get("version") or "").strip()

    route = {
        "decided_by": "params" if (explicit or explicit_version) else "fingerprint",
        "model": "",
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

    ident: Dict[str, str] = {"model": "", "device": "", "product_name": ""}
    try:
        for key, prop in (
            ("model", "ro.product.model"),
            ("device", "ro.product.device"),
            ("product_name", "ro.product.name"),
        ):
            val = getprop(adb_bin, serial, prop)
            ident[key] = val
            route[key] = val
    except Exception as exc:
        raise FlashRejectedError(
            f"failed to read device identity via adb ({type(exc).__name__}: {exc})",
            route=route,
        ) from exc

    if not explicit:
        if not family:
            raise FlashRejectedError(
                "parameters must provide non-empty 'firmware_dir' or 'family' (expected non-empty string)",
                route=route,
            )
        fw_root = _env("STP_FLASH_FIRMWARE_ROOT", "") or os.path.join(
            _env("STP_NFS_ROOT", _DEFAULT_NFS_ROOT), "firmware"
        )
        version = explicit_version
        if not version:
            latest_path = os.path.join(fw_root, family, "latest.json")
            latest = _load_json_dict(latest_path, "latest.json", route=route)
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
            f"manifest.json key 'models' must be a non-empty list in {manifest_path} "
            f"(got {type(raw_models).__name__ if 'models' in manifest else 'missing'})",
            route=route,
        )

    device_idents = {_norm_ident(v) for v in ident.values() if v.strip()}
    allowed_idents = {_norm_ident(m) for m in models}
    if not device_idents or not (device_idents & allowed_idents):
        raise FlashRejectedError(
            f"device identity (model={ident['model']!r}, device={ident['device']!r}, "
            f"name={ident['product_name']!r}) does not match manifest models={models} in {manifest_path}",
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


def resolve_firmware_images_dir(args: dict, adb_bin: str, serial: str) -> str:
    """Resolve and validate the firmware images/ directory via manifest.json + device identity."""
    _, images_dir, _, _ = resolve_firmware_target(args, adb_bin, serial)
    return images_dir


def check_battery(adb_bin: str, serial: str, min_level: int, route: Optional[dict] = None) -> int:
    rc, out, err = run_adb(adb_bin, serial, ["shell", "dumpsys", "battery"], timeout=15)
    m = re.search(r"level:\s*(\d+)", out or "")
    if rc != 0 or not m:
        raise FlashRejectedError(
            f"battery level unreadable (rc={rc}, expected >= {min_level}%, detail={err or out!r})",
            route=route,
        )
    level = int(m.group(1))
    if level < min_level:
        raise FlashRejectedError(
            f"battery {level}% < min {min_level}% — charge before flashing",
            route=route,
        )
    return level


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


def resolve_device_usb_port(
    serial: str,
    *,
    require_port_binding: bool = True,
    base: Optional[str] = None,
    route: Optional[dict] = None,
) -> Optional[str]:
    """Resolve and validate the target physical USB port path for ``serial``."""
    usb_base = _SYSFS_USB_BASE if base is None else base
    if require_port_binding and not sys.platform.startswith("linux"):
        raise FlashRejectedError(
            f"require_port_binding=true requires Linux sysfs USB topology (got {sys.platform!r})",
            route=route,
        )
    try:
        hits = find_usb_ports_for_serial(serial, base=usb_base)
    except OSError as exc:
        if not require_port_binding:
            return None
        raise FlashRejectedError(
            f"USB bus directory unreadable at {usb_base}: {exc} "
            f"(cannot resolve target USB port for serial={serial!r})",
            route=route,
        ) from exc

    if len(hits) > 1:
        raise FlashRejectedError(
            f"ambiguous sysfs USB ports {hits} matched serial={serial!r}",
            route=route,
        )
    if not hits:
        if require_port_binding:
            raise FlashRejectedError(
                f"cannot resolve target USB port from sysfs for serial={serial!r}; "
                "refusing unbound spd_dump",
                route=route,
            )
        return None
    port = hits[0]
    if not _USB_PORT_RE.match(port):
        raise FlashRejectedError(
            f"invalid sysfs USB port {port!r} matched serial={serial!r}",
            route=route,
        )
    return port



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
    merged_nv: Optional[Tuple[str, str]] = None,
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

    nv_write_part: Optional[str] = None
    if merged_nv is not None:
        nv_part, nv_merged_path = merged_nv
        nv_write_part = nv_part
        parts_to_flash.insert(0, (nv_part, nv_merged_path))

    cmd: List[str] = [spd_dump_bin]
    if usb_port is not None:
        clean_port = str(usb_port).strip()
        if not _USB_PORT_RE.match(clean_port):
            raise ValueError(f"invalid usb_port {usb_port!r}")
        cmd.extend(["--usb-port", clean_port])
    cmd.extend([
        "--verbose", "1",
        "--wait", "60",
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
        op = "write_nv" if (nv_write_part is not None and part == nv_write_part) else "write_part"
        cmd.extend([op, part, img_path])
    cmd.append("reset")
    return cmd


def _terminate_and_reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass


def run_spd_dump(
    cmd: List[str],
    adb_bin: str,
    serial: str,
    progress: Progress,
    log: list,
    timeout_seconds: float = _DEFAULT_SPD_DUMP_TIMEOUT_SECONDS,
    expected_usb_port: Optional[str] = None,
) -> float:
    """Launch spd_dump, reboot device to autodloader, stream PROGRESS stamps, and enforce total timeout."""
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError(f"spd_dump_timeout_seconds must be a finite positive number, got {timeout_seconds!r}")
    # J8 (#4006 v1.2): stage duration must use the host monotonic clock so a wall-clock
    # rollback inside the stage cannot extend the deadline.
    t0 = time.monotonic()
    deadline = t0 + float(timeout_seconds)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    tail: List[str] = []
    opened_ports: List[str] = []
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
                pm = _SPD_OPENED_PORT_RE.search(line)
                if pm:
                    opened_ports.append(pm.group(1))
                    progress.stamp(stage="bsl-flash", detail=line[:120], elapsed_s=round(time.monotonic() - t0, 1))
                    continue
                m = _LOAD_PART_RE.search(line)
                if m:
                    progress.stamp(stage="bsl-flash", partition=m.group(1), elapsed_s=round(time.monotonic() - t0, 1))
                elif any(tag in line for tag in ("BSL_REP_VER", "FDL2", "erase_partition", "RESET")):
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

    try:
        # #4066: start stdout/stderr reader before startup wait so an early-exiting
        # spd_dump (e.g. missing shared library) is captured into metrics.log_tail.
        reader = threading.Thread(target=_read_stdout, daemon=True)
        reader.start()

        sleep_s = min(1.5, max(0.0, deadline - time.monotonic()))
        if sleep_s > 0:
            try:
                early_rc = proc.wait(timeout=sleep_s)
                detail = _flush_early_tail()
                raise RuntimeError(
                    f"spd_dump exited prematurely (rc={early_rc}) before adb reboot autodloader{detail}"
                )
            except subprocess.TimeoutExpired:
                pass
        early_rc = proc.poll()
        if early_rc is not None:
            detail = _flush_early_tail()
            raise RuntimeError(
                f"spd_dump exited prematurely (rc={early_rc}) before adb reboot autodloader{detail}"
            )
        remaining_before_adb = deadline - time.monotonic()
        if remaining_before_adb <= 0:
            raise RuntimeError(f"spd_dump timed out after {timeout_seconds}s before adb reboot autodloader")

        progress.stamp(stage="autodloader")
        # J8 (#4006 v1.2): the poll below is the last step before sending the reboot —
        # no I/O (including PROGRESS output) or waiting may happen between this check and
        # the run_adb call, so a spd_dump that exits during the stamp cannot receive a
        # reboot into download mode without a flasher waiting.
        final_rc = proc.poll()
        if final_rc is not None:
            detail = _flush_early_tail()
            raise RuntimeError(
                f"spd_dump exited before adb reboot autodloader was sent (rc={final_rc}){detail}"
            )
        _LAST_REBOOT_SENT_AT["value"] = time.monotonic()
        rc_adb, out_adb, err_adb = run_adb(
            adb_bin, serial, ["reboot", "autodloader"], timeout=min(15.0, remaining_before_adb)
        )
        log.append(f"adb reboot autodloader -> rc={rc_adb} {out_adb} {err_adb}".strip())
        if rc_adb != 0:
            raise RuntimeError(f"adb reboot autodloader failed (rc={rc_adb}): {err_adb or out_adb}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"spd_dump timed out after {timeout_seconds}s")

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"spd_dump timed out after {timeout_seconds}s")
            rc = proc.poll()
            if rc is not None:
                break
            try:
                rc = proc.wait(timeout=min(remaining, 0.2))
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"spd_dump timed out after {timeout_seconds}s")
                break
            except subprocess.TimeoutExpired:
                continue

        reader.join(timeout=2)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"spd_dump timed out after {timeout_seconds}s")
        elapsed = round(time.monotonic() - t0, 1)
        log.extend(tail[-15:])
        if rc != 0:
            raise RuntimeError(f"spd_dump exited with rc={rc} after {elapsed}s: {' | '.join(tail[-5:])}")
        if expected_usb_port is not None:
            if not opened_ports:
                raise RuntimeError(
                    f"spd_dump exited 0 without USB port binding echo (expected usb-port {expected_usb_port!r})"
                )
            if any(p != expected_usb_port for p in opened_ports):
                raise RuntimeError(
                    f"spd_dump bound unexpected USB port {opened_ports!r} != expected {expected_usb_port!r}"
                )
        return elapsed
    finally:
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
    t0 = time.time()
    # ① 零设备访问启动自检（任何 getprop / 主机锁之前）
    ensure_firmware, FirmwareCacheError, api_err = _load_firmware_cache_api()
    if api_err is not None:
        raise FlashRejectedError(_AGENT_FW_CACHE_UNAVAILABLE)

    adb_bin = resolve_adb()

    route: Optional[dict] = None
    try:
        version_dir, fw_dir, manifest, route = resolve_firmware_target(args, adb_bin, serial)
        # L2 (#4006 v1.3): 工具路径解析放在路由建立之后——找不到工具的拒绝结果必须带路由。
        spd_dump_bin = resolve_spd_dump(route)
        progress.stamp(stage="preflight", serial=serial, spd_dump=spd_dump_bin)
        flash_spl_mode = _parse_flash_spl_mode(args.get("flash_spl"), route=route)
        flash_deltanv = _bool(args.get("flash_deltanv"), True)
        flash_nv_merge = _bool(args.get("flash_nv_merge"), True)
        storage_type = _detect_storage_type(adb_bin, serial)
        spec = _load_flash_spec(
            fw_dir,
            route=route,
            storage_type=storage_type,
            include_spl=(flash_spl_mode != "never"),
            include_deltanv=flash_deltanv,
        )
        spl_action = "never" if flash_spl_mode == "never" else "none_in_plan"
        spl_rel = dict(spec["rel_parts"]).get("splloader")  # type: ignore[arg-type]
        if spl_rel and flash_spl_mode != "never":
            write_spl, spl_action = _should_flash_spl(
                adb_bin, serial, os.path.join(fw_dir, spl_rel), flash_spl_mode
            )
            if not write_spl:
                spec = _load_flash_spec(
                    fw_dir,
                    route=route,
                    storage_type=storage_type,
                    include_spl=False,
                    include_deltanv=flash_deltanv,
                )

        skip_battery = _bool(args.get("skip_battery"), False)
        min_battery_raw = args.get("battery_min_level")
        battery_min_level = (
            _DEFAULT_BATTERY_MIN_LEVEL
            if min_battery_raw is None or str(min_battery_raw).strip() == ""
            else int(min_battery_raw)
        )
        battery_level: Optional[int] = None
        if not skip_battery:
            battery_level = check_battery(adb_bin, serial, battery_min_level, route=route)

        is_dry_run = _bool(args.get("dry_run"), False)
        hold_lock_until_boot = _bool(args.get("hold_lock_until_boot"), True)
        boot_stabilize_seconds = _parse_non_negative_finite_float(
            args.get("boot_stabilize_seconds"),
            "boot_stabilize_seconds",
            float(_DEFAULT_BOOT_STABILIZE_SECONDS),
            route=route,
        )

        raw_require_port = args.get("require_port_binding")
        if raw_require_port is None or str(raw_require_port).strip() == "":
            raw_require_port = _env("STP_FLASH_REQUIRE_PORT_BINDING", "")
        require_port_binding = _bool(raw_require_port, True)

        dry_ignored_ports: List[str] = []
        if is_dry_run:
            # #4066 / #3995: keep dry_run gate and returned usb_port on one validated
            # binding; if target serial cannot be resolved under require_port_binding,
            # still surface any bus-wide 1782:4d00 before reporting missing serial.
            if require_port_binding:
                try:
                    usb_port = resolve_device_usb_port(
                        serial,
                        require_port_binding=True,
                        route=route,
                    )
                except FlashRejectedError:
                    check_no_unisoc_download_port(
                        route=route,
                        target_usb_port=None,
                        log=log,
                        progress=progress,
                    )
                    raise
                dry_ignored_ports = check_no_unisoc_download_port(
                    route=route,
                    target_usb_port=usb_port,
                    log=log,
                    progress=progress,
                )
                rechecked_port = resolve_device_usb_port(
                    serial,
                    require_port_binding=True,
                    route=route,
                )
                if rechecked_port != usb_port:
                    raise FlashRejectedError(
                        f"target USB port changed during dry-run validation: "
                        f"{usb_port!r} -> {rechecked_port!r}",
                        route=route,
                    )
            else:
                dry_ignored_ports = check_no_unisoc_download_port(
                    route=route,
                    target_usb_port=None,
                    log=log,
                    progress=progress,
                )
                usb_port = resolve_device_usb_port(
                    serial,
                    require_port_binding=False,
                    route=route,
                )
        else:
            usb_port = resolve_device_usb_port(
                serial,
                require_port_binding=require_port_binding,
                route=route,
            )

        spd_dump_timeout = _parse_positive_finite_float(
            args.get("spd_dump_timeout_seconds"),
            "spd_dump_timeout_seconds",
            float(_DEFAULT_SPD_DUMP_TIMEOUT_SECONDS),
            route=route,
        )

        pre_build_type = getprop(adb_bin, serial, "ro.build.type")
        pre_incremental = getprop(adb_bin, serial, "ro.build.version.incremental")
        target_build_type = str(
            args.get("verify_build_type") if args.get("verify_build_type") is not None else "userdebug"
        ).strip()
        target_incremental = str(args.get("verify_incremental") or "").strip()

        version_prop = str(manifest["version_prop"]).strip()
        expected_version = str(manifest["version"]).strip()

        fdl1_file, fdl1_base = spec["fdl1"]  # type: ignore[misc]
        fdl2_file, fdl2_base = spec["fdl2"]  # type: ignore[misc]
        partitions = [
            {"partition": "userdata", "image": str(spec["userdata_rel"])},
            *[
                {"partition": part, "image": rel}
                for part, rel in spec["rel_parts"]  # type: ignore[attr-defined]
            ],
        ]
        if spec["has_super"]:
            partitions.append({"partition": "super", "image": "bsl/super_trimmed.img"})

        if is_dry_run:
            dry_super = (
                os.path.join(fw_dir, "bsl", "super_trimmed.img")
                if spec["has_super"]
                else ""
            )
            cmd = build_spd_dump_args(spd_dump_bin, fw_dir, dry_super, spec=spec, usb_port=usb_port)
            return {
                "metrics": {
                    "dry_run": True,
                    "firmware_dir": fw_dir,
                    "fdl": {
                        "fdl1": {"file": fdl1_file, "base": fdl1_base},
                        "fdl2": {"file": fdl2_file, "base": fdl2_base},
                    },
                    "erases": list(spec["erases"]),  # type: ignore[arg-type]
                    "skipped_erases": list(spec["skipped_erases"]),  # type: ignore[arg-type]
                    "partitions": partitions,
                    "route": route,
                    "usb_port": usb_port,
                    "require_port_binding": require_port_binding,
                    "version_prop": version_prop,
                    "expected_version": expected_version,
                    "battery_level": battery_level,
                    "pre_build_type": pre_build_type,
                    "pre_incremental": pre_incremental,
                    "spd_dump_cmd_len": len(cmd),
                    "hold_lock_until_boot": hold_lock_until_boot,
                    "boot_stabilize_seconds": boot_stabilize_seconds,
                    "storage_type": storage_type,
                    "flash_spl": flash_spl_mode,
                    "spl_action": spl_action,
                    "flash_deltanv": flash_deltanv,
                    "flash_nv_merge": flash_nv_merge,
                    "nv_merge_target": spec.get("nv_merge_target"),
                    "non_target_download_ports_ignored": dry_ignored_ports,
                    "warnings": [entry for entry in log if entry.startswith("WARNING:")],
                }
            }

        if (
            not _bool(args.get("force"), False)
            and _bool(args.get("skip_if_current"), False)
            and target_incremental
            and pre_incremental == target_incremental
            and (not target_build_type or pre_build_type == target_build_type)
        ):
            return {
                "skipped": True,
                "metrics": {
                    "current_build_type": pre_build_type,
                    "current_incremental": pre_incremental,
                    "firmware_dir": fw_dir,
                    "route": route,
                },
            }

        allow_nfs = _bool(args.get("allow_nfs_direct_fallback"), False)
        allow_bypass = _bool(args.get("allow_permit_bypass"), False)
        lock_timeout = int(args.get("lock_timeout_seconds", 7200))
        cache_t0 = time.time()
        cs_rid: Optional[str] = None
        try:
            # ③ 锁外缓存准备与封包校验；未封包 BSL 在此 fail-closed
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

                # ④ 持 LOCK_SH 后再取主机刷机排他锁
                lock_fd = acquire_host_lock(progress, timeout_seconds=lock_timeout)
                ignored_download_ports: List[str] = []
                boot_seconds: Optional[float] = None
                stabilize_actual = 0.0
                nv_tmp_dir_obj: Optional[tempfile.TemporaryDirectory] = None
                try:
                    def _assert_live_usb_port(stage_label: str) -> None:
                        live_port = resolve_device_usb_port(
                            serial,
                            require_port_binding=require_port_binding,
                            route=route,
                        )
                        if live_port != usb_port:
                            raise FlashRejectedError(
                                f"target USB port changed {stage_label}: "
                                f"{usb_port!r} -> {live_port!r}",
                                route=route,
                            )

                    _assert_live_usb_port("while waiting for host lock")
                    pre_reboot = _capture_pre_reboot_evidence(adb_bin, serial)
                    _assert_live_usb_port("before download-port gate")
                    raw_clear_wait = args.get("download_port_clear_wait_seconds")
                    if raw_clear_wait is None or str(raw_clear_wait).strip() == "":
                        clear_wait = _DEFAULT_DOWNLOAD_PORT_CLEAR_WAIT_SECONDS
                    else:
                        clear_wait = max(0.0, float(raw_clear_wait))
                    gate_target_port = usb_port if (require_port_binding and usb_port is not None) else None
                    ignored_download_ports = check_no_unisoc_download_port(
                        route=route,
                        wait_seconds=clear_wait,
                        target_usb_port=gate_target_port,
                        log=log,
                        progress=progress,
                    )
                    _assert_live_usb_port("before launching spd_dump")
                    merged_nv_arg: Optional[Tuple[str, str]] = None
                    nv_merge_metrics: Optional[Dict[str, object]] = None
                    nv_target = spec.get("nv_merge_target")

                    # Pure read-only preflight BEFORE critical-section enter: missing
                    # XML/PAC NV or empty <NVBackup> rejects without a pointless enter/exit.
                    # Device-side backup + merge stay AFTER enter (ADR-0065 D14).
                    nv_preflight: Optional[Tuple[str, str, bytes, List[Tuple[int, str]], int]] = None
                    if flash_nv_merge and isinstance(nv_target, tuple) and len(nv_target) == 2:
                        nv_part, nv_rel = nv_target
                        # fw_dir is the source <version>/images dir: old sealed caches lack
                        # XML/nvitem in local_images and fall back to fw_dir below.
                        xml_path = _find_nv_xml_path(local_images, fw_dir)
                        pac_nv_path = os.path.join(local_images, nv_rel)
                        if not os.path.isfile(pac_nv_path):
                            pac_nv_path = os.path.join(fw_dir, nv_rel)
                        if not xml_path or not os.path.isfile(pac_nv_path):
                            raise FlashRejectedError(
                                f"nv_merge enabled but unique <NVBackup> XML ({xml_path!r}) "
                                f"or PAC NV ({pac_nv_path!r}) missing",
                                route=route,
                            )
                        try:
                            with open(pac_nv_path, "rb") as fh:
                                pac_nv_bytes = fh.read()
                            backup_ids = parse_xml_nv_backup_ids(xml_path)
                        except Exception as exc:
                            raise FlashRejectedError(
                                f"nv_merge preflight failed for {nv_part}: {exc}", route=route
                            ) from exc
                        if not backup_ids:
                            raise FlashRejectedError(
                                f"nv_merge enabled but XML {xml_path!r} has empty <NVBackup> list",
                                route=route,
                            )
                        part_size = parse_xml_partition_size_bytes(xml_path, nv_part)
                        if part_size is None:
                            part_size = max(
                                32 * 1024 * 1024,
                                (((len(pac_nv_bytes) * 5 // 4) + 1024 * 1024 - 1)
                                 // (1024 * 1024)) * 1024 * 1024,
                            )
                        nv_preflight = (nv_part, xml_path, pac_nv_bytes, backup_ids, part_size)

                    # ADR-0065 D14: enter AFTER lock + download-port gate, BEFORE any
                    # irreversible side effect — including NV backup's adb root / spd_dump
                    # reboot, read_part and reset.
                    try:
                        cs_rid = _cs_request_enter(
                            min_critical_section_seconds=_MIN_CRITICAL_SECTION_SECONDS,
                            step_key="flash_firmware_unisoc_bsl",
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

                    if nv_preflight is not None:
                        nv_part, xml_path, pac_nv_bytes, backup_ids, part_size = nv_preflight
                        nv_tmp_dir_obj = tempfile.TemporaryDirectory(prefix="stp_nv_merge_")
                        bk_path = os.path.join(nv_tmp_dir_obj.name, f"{nv_part}_backup.bin")
                        merged_path = os.path.join(nv_tmp_dir_obj.name, f"{nv_part}_merged.bin")
                        try:
                            dev_raw, bk_method = _backup_device_nv_partition(
                                adb_bin,
                                serial,
                                spd_dump_bin,
                                nv_part,
                                os.path.join(local_images, fdl1_file),
                                fdl1_base,
                                os.path.join(local_images, fdl2_file),
                                fdl2_base,
                                bk_path,
                                usb_port=usb_port,
                                progress=progress,
                                log=log,
                                read_size_bytes=part_size,
                            )
                            merged_bytes, merge_stats = merge_unisoc_fixnv(
                                dev_raw, pac_nv_bytes, backup_ids
                            )
                            with open(merged_path, "wb") as fh:
                                fh.write(merged_bytes)
                            merged_nv_arg = (nv_part, merged_path)
                            nv_merge_metrics = {
                                "enabled": True,
                                "partition": nv_part,
                                "backup_method": bk_method,
                                "xml": os.path.basename(xml_path),
                                **merge_stats,
                            }
                            progress.stamp(stage="nv-merge", partition=nv_part, **merge_stats)
                        except Exception as exc:
                            nv_tmp_dir_obj.cleanup()
                            nv_tmp_dir_obj = None
                            raise FlashRejectedError(
                                f"nv_merge failed for {nv_part}: {exc}", route=route
                            ) from exc

                    cmd = build_spd_dump_args(
                        spd_dump_bin,
                        local_images,
                        cached_super,
                        spec=spec,
                        usb_port=usb_port,
                        fallback_fw_dir=fw_dir,
                        merged_nv=merged_nv_arg,
                    )
                    reboot_anchor = time.monotonic()
                    _LAST_REBOOT_SENT_AT["value"] = None
                    flash_seconds = (
                        run_spd_dump(
                            cmd,
                            adb_bin,
                            serial,
                            progress,
                            log,
                            timeout_seconds=spd_dump_timeout,
                            expected_usb_port=usb_port,
                        )
                        if usb_port is not None
                        else run_spd_dump(
                            cmd,
                            adb_bin,
                            serial,
                            progress,
                            log,
                            timeout_seconds=spd_dump_timeout,
                        )
                    )
                    last_reboot_ts = _LAST_REBOOT_SENT_AT["value"]
                    reboot_sent_at = (
                        last_reboot_ts if last_reboot_ts is not None else reboot_anchor
                    )
                    _wait_download_port_clear(usb_port, log)
                    if hold_lock_until_boot:
                        boot_seconds = wait_boot_completed(
                            adb_bin, serial, progress, int(args.get("verify_wait_seconds", 300))
                        )
                        stabilize_actual = _wait_boot_stabilize(boot_stabilize_seconds, progress)
                finally:
                    if nv_tmp_dir_obj is not None:
                        nv_tmp_dir_obj.cleanup()
                    _release_host_lock(lock_fd, locked=True)

                if boot_seconds is None:
                    boot_seconds = wait_boot_completed(
                        adb_bin, serial, progress, int(args.get("verify_wait_seconds", 300))
                    )

                progress.stamp(stage="verify")
                reboot_evidence = _verify_post_reboot_evidence(
                    adb_bin, serial, pre_reboot, reboot_sent_at=reboot_sent_at
                )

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

                root_uid = ""
                if _bool(args.get("verify_root"), True):
                    run_adb(adb_bin, serial, ["root"], timeout=15)
                    time.sleep(2.0)
                    _, root_uid, _ = run_adb(adb_bin, serial, ["shell", "id"], timeout=15)
                    if "uid=0(root)" not in root_uid:
                        raise FlashRejectedError(
                            f"post-flash adb root failed: {root_uid!r}", route=route
                        )

                # Hardware flash + necessary post-burn verify done → best-effort exit.
                if cs_rid is not None:
                    _cs_request_exit(cs_rid)
                    progress.stamp(stage="critical-section-exit", request_id=cs_rid)

                return {
                    "metrics": {
                        "firmware_dir": local_images,
                        "source_firmware_dir": fw_dir,
                        "fdl": {
                            "fdl1": {"file": fdl1_file, "base": fdl1_base},
                            "fdl2": {"file": fdl2_file, "base": fdl2_base},
                        },
                        "erases": list(spec["erases"]),  # type: ignore[arg-type]
                        "skipped_erases": list(spec["skipped_erases"]),  # type: ignore[arg-type]
                        "partitions": partitions,
                        "route": route,
                        "usb_port": usb_port,
                        "require_port_binding": require_port_binding,
                        "battery_level": battery_level,
                        "pre_build_type": pre_build_type,
                        "pre_incremental": pre_incremental,
                        "post_build_type": post_build_type,
                        "post_incremental": post_incremental,
                        "version_prop": version_prop,
                        "expected_version": expected_version,
                        "post_version": post_version,
                        "reboot_evidence": reboot_evidence,
                        "root_uid": root_uid,
                        "flash_duration_seconds": flash_seconds,
                        "boot_duration_seconds": boot_seconds,
                        "lock_held_until_boot": hold_lock_until_boot,
                        "boot_stabilize_seconds": stabilize_actual,
                        "storage_type": storage_type,
                        "flash_spl": flash_spl_mode,
                        "spl_action": spl_action,
                        "flash_deltanv": flash_deltanv,
                        "flash_nv_merge": flash_nv_merge,
                        "nv_merge": nv_merge_metrics,
                        "non_target_download_ports_ignored": ignored_download_ports,
                        "warnings": [entry for entry in log if entry.startswith("WARNING:")],
                        "duration_seconds": round(time.time() - t0, 1),
                        "firmware_cache": fc_metrics,
                        "critical_section_request_id": cs_rid,
                    }
                }
        except FirmwareCacheError as exc:
            if cs_rid is not None:
                _cs_request_exit(cs_rid)
            code = getattr(exc, "code", None) or str(exc)
            raise FlashRejectedError(code, route=route) from exc
        except Exception:
            if cs_rid is not None:
                _cs_request_exit(cs_rid)
            raise
    except Exception as exc:
        if route is not None and not hasattr(exc, "route"):
            try:
                setattr(exc, "route", route)
            except Exception:
                pass
        raise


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
