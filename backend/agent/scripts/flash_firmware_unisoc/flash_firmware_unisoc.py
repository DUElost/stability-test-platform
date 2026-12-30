#!/usr/bin/env python3
"""Flash one Unisoc (SPRD) device to a firmware version prepared from a .pac.

v1.0.11（2026-12-30 / #4735）：fastboot 写入前新增 NV 结构守卫（仅检查 `_planned_partitions`
实际会写的 NV 条目；preserve=true 跳过的 NV 不拦）。在 `ensure_root` 后、`reboot bootloader` 前
用 `adb dd` + `pull`（走 `Cmd.exe`）回读设备 NV，严格校验 `0xFFFF` 结束标记与边界后逐项比对
item 集合与长度；任何读取/解析失败、item 增删或长度变化均 fail-closed，提示改用 BSL NV 合并。
设备已进入 fastboot 恢复模式且计划会写 NV 时无法经 adb 回读，同样 fail-closed 拒绝直写。

v1.0.10（2026-12-23 / #4597 / #4611 T1-2）：修复封包固件刷完 `super` 后报
`image missing: .../images/deltanv.bin` 半砖滞留 fastboot。① `flash_partitions` /
`spl_decision` 支持 `fallback_fw_dir=fw_dir`（与 BSL 1.0.12 同口径）：存量已封包
`staging_manifest.json` 的 `unisoc_fastboot` profile 不含 `deltanv.bin` 时回退源
固件目录取镜像；② 进入 fastboot 前增加镜像完整性预检
（`preflight_required_images`，在取主机锁与临界区握手之前执行，尊重
`flash_deltanv=false`，缺镜像刷前报错）。1.0.9 因缺陷退役，不可原地修改
（ADR-0051）。

v1.0.9（2026-12-17）：新增 `flash_deltanv`（默认 `true`），与 BSL `1.0.12` 对齐——
即使 `plan.json` 对 `Modem_*_DELTANV` / `*_deltanv*` 标了 `preserve`，仍写入
`l_deltanv_a` 等分区；显式 `flash_deltanv=false` 可恢复旧的跳过行为。ProdNV /
Persist / `*_fixnv*` / UserData 等其余 preserve 条目不变。

v1.0.8（2026-11-30 / #4206 B12 U6 / ADR-0065）：接入 UDS `critical_section_guard`
握手。`capabilities.json` 声明 `critical_section_guard` + `min_critical_section_seconds=300`
+ `default_max_critical_section_seconds=1800`，**不**把 `atomic_commit` 写入
`requires_agent_capabilities`（D5.6）。当 `STP_CRITICAL_SECTION_REQUIRED=1` 时，在
持主机锁之后、首次 SPL 写入 / `adb reboot bootloader` / fastboot 烧写之前阻塞
`enter`；被拒或通道异常零硬件写操作 fail-closed；烧写与必要校验完成后
best-effort 发 UDS `exit`。无 `REQUIRED=1` 时按旧兼容路径继续。

v1.0.7（2026-11-23 / #4086 U4 / ADR-0064 D4）：接入 Agent L1 `ensure_firmware`
（profile=`unisoc_fastboot`）。四段次序：① 零设备访问启动自检
`FIRMWARE_CACHE_API_VERSION == 1`；② 保留 `ensure_root` / `resolve_firmware` /
`skip_if_current`；③ 主机刷机锁外完成缓存准备并持 `LOCK_SH`；④ 再取
`/tmp/stp-flash-firmware.lock` 进入烧录。`flash_partitions` / `spl_decision`
指向本地缓存目录；等待/拷贝打 `firmware-stage-wait` / `firmware-stage-copy`；
`metrics.firmware_cache` 记录 hit/elapsed/tier/sealed/cache_key/fallback_reason/
permit_degraded。能力声明 `requires_agent_capabilities: ["firmware_cache_v1"]`。

v1.0.6（2026-10-21）：host 串行锁——与 MTK `flash_firmware` 共用
/tmp/stp-flash-firmware.lock（flock，O_NOFOLLOW）。展锐 fastboot 没有 flash_tool
那样的 USB 口绑定能力（SN→端口映射经 adb/lsusb 不可靠，Owner 已裁定同 host 并发
禁止），run 1043 实测两路 fastboot 并发即互抢枚举。加锁后单 host 内由锁天然串行、
多 host 并行安全，一次下发多设备 PlanRun 不再依赖外置编排。等待每 5s 打
stage=lock-wait 戳（stall 钟不误杀等待者，对齐 MTK #142 结论）；锁随进程退出由
内核释放，正常/异常路径都不需要显式解锁。

v1.0.5（2026-10-21）：`fastboot reboot` 按「幂等收尾」处理——写满 24 分区并
擦除后，reboot 命令在慢枚举 host 上要等设备从总线消失才返回，单调用超时
（1.0.0–1.0.4 的 20s）会把**已经写完**的刷写判成失败，批量重试就整盘重刷
（15.75 实测：12:37 super/wipe 全部落盘后 `timeout after 20s: ... reboot`）。
现在 reboot 超时先探一次设备是否还停在 fastboot：已离开总线＝reboot 已生效，
继续走 adb 回读核验；仍在 fastboot＝显式重试一次，再失败才致命。

v1.0.4（2026-10-21）：fastboot `getvar current-slot` 的探测改为**非致命**——
部分 host 上 fastboot 首次应答要 11–22s（172.21.15.75 实测，12+ 设备共用 USB
hub 枚举慢），1.0.0–1.0.3 的 10s 单调用超时会把「枚举慢」变成抛异常：
wait_fastboot/probe_device 的等待窗口形同虚设，run 1043/1044/1045 与 host 侧
CLI 恢复都因此在刷写开始前中断、设备停在 fastboot。现在单调用超时 30s，且
超时按「还没就绪」继续等，真实的预算由外层等待窗口决定（probe 的 fastboot
窗口同步放宽到 90s）。

v1.0.3（2026-10-19）：进度读取改为**字符流**。fastboot 的 "Sending sparse 'super'
k/77" 是用 \r 覆盖同一行的，按行读只在进程退出时才拿到——v1.0.2 在 15.75 实测
super 阶段 600s 内零打戳，仍会被 stall 误杀。改为 os.read 后按缓冲区最后一个
k/N 打戳。

v1.0.2（2026-10-19）：① fastboot 改为流式读取，按 "Sending sparse 'super' k/N"
逐片打 PROGRESS 戳——12.75 GiB 的 super 单分区要刷 7–10 分钟，只按分区打戳会被
步骤级 stall_seconds 误杀（run 1031 实测）。② 启动时若 adb 不可见但 fastboot 能看到
目标 serial，进入**恢复模式**：跳过 getprop/SPL 比对，用显式 family+version 或
firmware_dir 继续整包刷写，把上次中断在 fastboot 的设备救回来。

v1.0.1（2026-10-19）：刷机前先解析 fastboot 可执行文件（STP_FASTBOOT_PATH →
PATH → 常见安装路径），找不到就在**重启进 bootloader 之前**失败——否则设备会被
留在 fastboot 里、agent 又没有 fastboot 可救。v1.0.0 的刷写/擦除/核验语义不变。

v1.0.0（2026-10-18）：展锐（Unisoc ums9230 / ZTE P615F03）整包刷机首版。
形态对齐 MTK 的 flash_firmware：固件目录 = {NFS}/firmware/<family>/<version>，
manifest.json 描述版本，latest.json 按 ro.product.model 指针分流；脚本自身只做
「解析 -> 刷写 -> 擦除 -> 回读核验」，不写 DB、不发包。

Firmware layout（prepare_firmware.py 产出，一处版本一份，放 NFS 只读）::

    {firmware_root}/{family}/latest.json            {"version": "...",
                                                     "versions": {"<model>": "..."}}
    {firmware_root}/{family}/{version}/manifest.json
    {firmware_root}/{family}/{version}/images/plan.json
    {firmware_root}/{family}/{version}/images/raw/{super,cache,blackbox,prodnv}.img

plan.json 由 PAC 里的 scheme XML 生成：每条 PAC 文件 -> 目标分区列表；NV 类
（ProdNV / Persist / NV_LTE / DELTANV / UserData）标 preserve。默认整包跳过以
保护 IMEI/校准；自 1.0.9 起 `flash_deltanv=true`（默认）会覆盖 DELTANV 的
preserve，写入 `*_deltanv*`（对齐 BSL 1.0.12 / Modem Assert 对照结论）。

STP agent script contract:
    env  STP_DEVICE_SERIAL   target serial (required)
         STP_ADB_PATH        default "adb"
         STP_FASTBOOT_PATH   default "fastboot"
         STP_NFS_ROOT        firmware_root 缺省的 {STP_NFS_ROOT}/firmware
         STP_FLASH_FIRMWARE_ROOT / STP_FLASH_FIRMWARE_VERSION 可选覆盖
         STP_STEP_PARAMS     JSON params (see below)
    out  one JSON line on stdout: {success, skipped, metrics|error_message}
    log  "PROGRESS {json}" lines on stderr, one per stage/partition

Params:
    firmware_dir       explicit version dir（含 manifest.json + images/）
    family, version    alternative to firmware_dir：{root}/<family>/<version>
    flash_bootloader   default true   (uboot_a / sml_a / trustos_a / teecfg_a)
    flash_modem        default true   (modem / dsp / pm_sys / logo)
    flash_super        default true
    flash_spl          "auto" | "never" | "always"   default "auto"
                       auto = 读 eMMC boot0 前 N 字节与 PAC 镜像比对；不同才写，
                       写完回读 sha256 校验；写失败立即中止（不改 SPL 不会变砖）
    flash_deltanv      default true；true 时即使 plan.json 对 DELTANV 标 preserve
                       仍 flash `l_deltanv_*` / `nr_deltanv_*`；false 跳过
    allow_spl_write    default true；显式 false 时 SPL 不同即 fail-closed
    wipe               default true   (erase userdata + metadata + misc)
    skip_if_current    default true；force=true 时强制重刷
    allow_downgrade    default false  （本流水线只升级；降级需显式放开）
    verify_version     default true   （刷后回读 version_prop，必须等于目标）
    verify_wait_seconds default 300   （重启后等 adb + boot_completed 的预算）
    allow_nfs_direct_fallback  default false（L1 缓存两盘不足时才允许直读 NFS）
    allow_permit_bypass        default false（仅许可接口不可达超限时降级）

CLI（产线排障用，绕过 STP_STEP_PARAMS）::

    ./flash_firmware_unisoc.py --serial X --firmware-dir DIR [--dry-run] [--force]
"""


from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Optional

_PROGRESS_PREFIX = "PROGRESS "
_MANIFEST = "manifest.json"
_SPL_PART = "splloader"
_DELTANV_IDS = frozenset({"Modem_LTE_DELTANV", "Modem_NR_DELTANV"})
_DELTANV_PREFIXES: tuple[str, ...] = ("l_deltanv", "nr_deltanv")


def _is_deltanv_entry(fid: str, part: str) -> bool:
    p = (part or "").strip().lower()
    return (fid or "") in _DELTANV_IDS or p.startswith(_DELTANV_PREFIXES)


def _skip_preserved_entry(entry: dict, part: str, args: dict) -> bool:
    """Return True when a preserve=true plan entry must not be flashed.

    ``flash_deltanv`` (default True) overrides preserve for Modem_*_DELTANV /
    ``*_deltanv*`` partitions so ADB fastboot matches BSL 1.0.12 defaults.
    """
    if not entry.get("preserve"):
        return False
    if _bool(args.get("flash_deltanv"), True) and _is_deltanv_entry(
        str(entry.get("id") or ""), part
    ):
        return False
    return True
_FASTBOOT_BIN = ""
_FASTBOOT_CANDIDATES = (
    "/usr/bin/fastboot",
    "/usr/local/bin/fastboot",
    "/opt/android-sdk/platform-tools/fastboot",
)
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


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default) or default


def _params() -> dict:
    raw = _env("STP_STEP_PARAMS", "{}")
    try:
        return json.loads(raw)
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
            return None, None, None, (
                f"{_AGENT_FW_CACHE_UNAVAILABLE}: import failed ({type(exc).__name__})"
            )
    if FIRMWARE_CACHE_API_VERSION != 1:
        return None, None, None, (
            f"{_AGENT_FW_CACHE_UNAVAILABLE}: API version "
            f"{FIRMWARE_CACHE_API_VERSION!r} != 1"
        )
    return ensure_firmware, FirmwareCacheError, FIRMWARE_CACHE_API_VERSION, None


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


class Progress:
    def __init__(self) -> None:
        self.seq = 0

    def stamp(self, **fields) -> None:
        self.seq += 1
        payload = {"seq": self.seq, "step": "flash_unisoc", **fields}
        sys.stderr.write(_PROGRESS_PREFIX + json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()


def _output(success: bool, **kwargs) -> None:
    print(json.dumps({"success": success, "skipped": False, **kwargs}, ensure_ascii=False))
    sys.stdout.flush()


class Cmd:
    def __init__(self, exe: str, serial: str, progress: Progress, log: list) -> None:
        self.exe = exe
        self.serial = serial
        self.progress = progress
        self.log = log

    def run(self, argv: list, timeout: int = 60, check: bool = False) -> subprocess.CompletedProcess:
        cmd = [self.exe, "-s", self.serial] + argv
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"timeout after {timeout}s: {' '.join(cmd)}")
        except FileNotFoundError as exc:
            raise RuntimeError(f"{self.exe} not found: {exc}")
        self.log.append({"cmd": cmd, "rc": proc.returncode,
                         "out": (proc.stdout or "")[-400:], "err": (proc.stderr or "")[-400:]})
        if check and proc.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)} -> rc={proc.returncode}: "
                               f"{(proc.stderr or proc.stdout or '').strip()[:300]}")
        return proc


def adb(serial: str, progress: Progress, log: list) -> Cmd:
    return Cmd(_env("STP_ADB_PATH", "adb"), serial, progress, log)


def fastboot(serial: str, progress: Progress, log: list) -> Cmd:
    return Cmd(_FASTBOOT_BIN or _env("STP_FASTBOOT_PATH", "fastboot"), serial, progress, log)


# Per-call budget for the readiness probe. 10s (1.0.0–1.0.3) is below the
# observed first-answer latency on slow-enumeration hosts (11–22s on
# 172.21.15.75), which turned "slow" into an exception instead of a retry.
_GETVAR_TIMEOUT = 30


def fastboot_getvar_ok(fb: Cmd) -> bool:
    """One non-fatal ``getvar current-slot`` probe: True only if it answered 0."""
    try:
        return fb.run(["getvar", "current-slot"], timeout=_GETVAR_TIMEOUT).returncode == 0
    except RuntimeError:
        return False


def reboot_out_of_fastboot(fb: Cmd, progress: Progress, log: list) -> None:
    """Leave fastboot for boot, tolerating hosts whose USB teardown outlasts
    the command budget: a reboot that timed out may still have landed (the
    device dropped off the bus). Probe once; retry the reboot only when the
    device is verifiably still resident. A second failure stays fatal."""
    try:
        fb.run(["reboot"], timeout=60)
        return
    except RuntimeError as exc:
        progress.stamp(stage="reboot_slow", note=str(exc)[:160])
    if fastboot_getvar_ok(fb):
        # still resident -> the reboot did not land; retry once, now fatal on error
        fb.run(["reboot"], timeout=60)
    else:
        log.append({"note": "reboot timed out but device left fastboot; assuming rebooted"})


def resolve_fastboot() -> str:
    """Locate fastboot *before* rebooting: a missing tool must not strand the unit."""
    explicit = _env("STP_FASTBOOT_PATH", "")
    if explicit:
        if os.path.isfile(explicit) and os.access(explicit, os.X_OK):
            return explicit
        raise RuntimeError(f"STP_FASTBOOT_PATH is not executable: {explicit}")
    found = shutil.which("fastboot")
    if found:
        return found
    for candidate in _FASTBOOT_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError(
        "fastboot not found on this agent host (PATH + "
        + ", ".join(_FASTBOOT_CANDIDATES)
        + "); install android-sdk-platform-tools before flashing")


# 与 MTK flash_firmware 同一把 host 锁（互斥跨两族：同 host 上 MTK 与展锐也不会
# 同时写 USB）。锁文件由内核在进程退出时自动释放。
_HOST_LOCK_PATH = "/tmp/stp-flash-firmware.lock"


def acquire_host_lock(progress: "Progress") -> int:
    """Blocking flock(LOCK_EX) with visible waiting (lock-wait stamps every 5s)."""
    import platform as _platform
    if _platform.system() != "Linux":
        return -1
    import fcntl
    fd = os.open(_HOST_LOCK_PATH, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    waited = 0
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            progress.stamp(stage="lock-held", waited_seconds=waited)
            return fd
        except OSError:
            waited += 5
            progress.stamp(stage="lock-wait", waited_seconds=waited)
            time.sleep(5)


# ── routing ────────────────────────────────────────────────────────────────

def _nfs(rel: str) -> str:
    if os.path.isabs(rel):
        return rel
    root = _env("STP_NFS_ROOT", "")
    return os.path.normpath(os.path.join(root, rel)) if root else rel


def _load_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# model -> firmware family (project name under {NFS}/firmware). Keep the same
# shape as the MTK script so both platforms publish under one tree.
_MODEL_FAMILY_ROUTES = {
    "Z2581": "A57",
    "P615F03": "A57",
}


def _read_latest_version(pointer: dict, model: str) -> str:
    """{"version": "..."} or {"versions": {"<model>": "..."}}.

    Accept both Z2581 and Z2581-GEN style keys, mirroring the MTK pointer reader.
    """
    if not isinstance(pointer, dict):
        return ""
    versions = pointer.get("versions")
    if isinstance(versions, dict):
        for key in (model, model.replace("-", "_"), model.replace("_", "-")):
            value = versions.get(key)
            if value:
                return str(value).strip()
        return ""
    return str(pointer.get("version") or "").strip()


def resolve_firmware(args: dict, serial: str, progress: Progress, log: list) -> tuple[str, dict]:
    explicit = str(args.get("firmware_dir") or "").strip()
    model = ""
    if explicit:
        fw_dir = _nfs(explicit)
    else:
        family = str(args.get("family") or "").strip()
        version = str(args.get("version") or _env("STP_FLASH_FIRMWARE_VERSION", "")).strip()
        model = device = ""
        if not family or not version:
            # 只有走指纹路由时才需要 adb；恢复模式（设备停在 fastboot）必须靠显式参数
            dev = adb(serial, progress, log)
            for _ in range(5):                      # adbd 刚起来时 getprop 可能空
                model = getprop(dev, "ro.product.model")
                device = getprop(dev, "ro.product.device")
                if model or device:
                    break
                time.sleep(3)
        if not family:
            family = _MODEL_FAMILY_ROUTES.get(model) or _MODEL_FAMILY_ROUTES.get(device) or ""
        if not family:
            raise RuntimeError(
                f"no firmware family route for model {model!r}/device {device!r}; "
                f"known models: {', '.join(sorted(_MODEL_FAMILY_ROUTES))}")
        root = _env("STP_FLASH_FIRMWARE_ROOT", "") or os.path.join(_env("STP_NFS_ROOT", ""), "firmware")
        if not version:
            pointer_path = os.path.join(root, family, "latest.json")
            pointer = _load_json(pointer_path) or {}
            version = _read_latest_version(pointer, model or device)
            if not version:
                raise RuntimeError(
                    f"no target version for model {model!r}: set params.version, or write "
                    f'{{"versions": {{"{model}": "..."}}}} to {pointer_path}')
        fw_dir = os.path.join(root, family, version)
    manifest = _load_json(os.path.join(fw_dir, _MANIFEST))
    if manifest is None:
        raise RuntimeError(f"manifest.json missing/malformed in {fw_dir}")

    dir_version = os.path.basename(os.path.normpath(fw_dir))
    if manifest.get("version") and manifest["version"] != dir_version:
        raise RuntimeError(f"manifest version {manifest['version']!r} != directory {dir_version!r}")
    allowed = manifest.get("models")
    if model and isinstance(allowed, list) and allowed and model not in [str(m) for m in allowed]:
        raise RuntimeError(f"model {model} not in manifest models {allowed} of {fw_dir}")
    return fw_dir, manifest


def load_plan(fw_dir: str, manifest: dict) -> list:
    rel = manifest.get("plan") or os.path.join("images", "plan.json")
    path = rel if os.path.isabs(rel) else os.path.join(fw_dir, rel)
    plan = _load_json(path)
    if not plan or "entries" not in plan:
        raise RuntimeError(f"plan missing: {path}")
    return plan["entries"]


# ── version helpers ────────────────────────────────────────────────────────

def version_key(text: str) -> tuple:
    """'GEN_NEEA_P615F03V1.0.0B19' -> (1,0,0,19); tolerant of other schemes."""
    if not text:
        return ()
    m = re.findall(r"\d+", text)
    return tuple(int(x) for x in m[-4:]) if m else ()


def getprop(cmd: Cmd, name: str) -> str:
    p = cmd.run(["shell", "getprop", name], timeout=15)
    return (p.stdout or "").strip()


# ── flashing primitives ────────────────────────────────────────────────────

def wait_adb(serial: str, progress: Progress, log: list, timeout: int) -> Cmd:
    """Wait until adb sees the device in 'device' state."""
    dev = adb(serial, progress, log)
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = dev.run(["get-state"], timeout=10)
        if (p.stdout or "").strip() == "device":
            return dev
        time.sleep(3)
    raise RuntimeError(f"adb device {serial} not available within {timeout}s")


def wait_fastboot(serial: str, progress: Progress, log: list, timeout: int) -> Cmd:
    fb = fastboot(serial, progress, log)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fastboot_getvar_ok(fb):
            return fb
        time.sleep(2)
    raise RuntimeError(f"fastboot device {serial} not available within {timeout}s")


def ensure_root(dev: Cmd, progress: Progress, log: list) -> str:
    """adb root + 等 adbd 回来；SPL 回读需要 root（boot0 是 root-only）。

    非 userdebug 机型 root 会失败，这里只记录 uid 不判死——后续 SPL 比对读不到
    时会走 fail-closed 分支，错误信息里能看到原因。
    """
    dev.run(["root"], timeout=20)
    time.sleep(2)
    for _ in range(10):
        q = dev.run(["get-state"], timeout=10)
        if (q.stdout or "").strip() == "device":
            break
        time.sleep(1)
    uid = (dev.run(["shell", "id", "-u"], timeout=10).stdout or "").strip()
    progress.stamp(stage="root", uid=uid or "?")
    return uid


def probe_device(serial: str, args: dict, progress: Progress, log: list):
    """Return ('adb', dev, None) or ('fastboot', None, fb).

    恢复模式：上一次刷写被中断后设备停在 fastboot，此时 adb 永远等不到。只要
    fastboot 能看到目标 serial，就继续整包刷写（路由需显式 family+version）。
    """
    dev = adb(serial, progress, log)
    deadline = time.time() + int(args.get("adb_probe_seconds", 60))
    while time.time() < deadline:
        if (dev.run(["get-state"], timeout=10).stdout or "").strip() == "device":
            return "adb", dev, None
        time.sleep(3)
    fb = fastboot(serial, progress, log)
    deadline = time.time() + 90
    while time.time() < deadline:
        if fastboot_getvar_ok(fb):
            return "fastboot", None, fb
        time.sleep(2)
    raise RuntimeError(f"device {serial} is neither adb-reachable nor visible to fastboot")


def boot_slot(serial: str, progress: Progress, log: list) -> str:
    fb = fastboot(serial, progress, log)
    p = fb.run(["getvar", "current-slot"], timeout=_GETVAR_TIMEOUT)
    text = (p.stdout or "") + (p.stderr or "")
    m = re.search(r"current-slot:\s*(\S+)", text)
    return m.group(1) if m else ""


def image_for(fw_dir: str, entry: dict, fallback_fw_dir: Optional[str] = None) -> str:
    rel = entry.get("raw") or entry["file"]
    if os.path.isabs(rel):
        return rel
    primary = os.path.join(fw_dir, "images", rel)
    if fallback_fw_dir and not os.path.isfile(primary):
        candidate = os.path.join(fallback_fw_dir, "images", rel)
        if os.path.isfile(candidate):
            return candidate
    return primary


_ORDER = [
    "uboot_a", "sml_a", "trustos_a", "teecfg_a",
    "l_modem_a", "l_ldsp_a", "l_gdsp_a", "l_agdsp_a", "pm_sys_a",
    "logo_a", "fbootlogo",
    "boot_a", "init_boot_a", "vendor_boot_a", "dtbo_a",
    "vbmeta_a", "vbmeta_system_a", "vbmeta_system_ext_a",
    "vbmeta_vendor_a", "vbmeta_product_a", "vbmeta_odm_a",
    "cache", "blackbox", "super",
]


def _rank(part: str) -> int:
    try:
        return _ORDER.index(part)
    except ValueError:
        return len(_ORDER)


def _flash_stream(part: str, path: str, serial: str, timeout: int,
                  progress: Progress, idx: int, total: int, log: list) -> None:
    """Run fastboot flash with line-streamed progress.

    super 是 12.75 GiB 的单个分区，fastboot 会打印
    "Sending sparse 'super' k/77 (…)"；按片打戳，步骤级 stall_seconds 才不会被
    7–10 分钟的无输出误杀。
    """
    exe = _FASTBOOT_BIN or _env("STP_FASTBOOT_PATH", "fastboot")
    cmd = [exe, "-s", serial, "flash", part, path]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    lines: list = []
    last = [0.0]

    def _reader() -> None:
        # fastboot 的进度是 "\rSending sparse 'super' k/77 ..."——没有换行，
        # 按行读要等进程结束才吐出来（v1.0.2 实测就是这样被 stall 误杀）。
        # 按字符流读，再从缓冲区里取最后一个 k/N。
        fd = proc.stdout.fileno()
        buf = ""
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf += chunk.decode("utf-8", "ignore")
            lines.append(buf[-200:])
            found = re.findall(r"(\d+)\s*/\s*(\d+)", buf)
            if found:
                cur, tot = found[-1]
                now = time.time()
                if now - last[0] >= 1.0:
                    last[0] = now
                    progress.stamp(stage="flash", partition=part, index=idx, total=total,
                                   chunk=f"{cur}/{tot}")
            if len(buf) > 16384:
                buf = buf[-4096:]

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError(f"fastboot flash {part} timed out after {timeout}s")
    reader.join(timeout=5)
    text = "".join(lines)
    log.append({"cmd": cmd, "rc": rc, "out": text[-400:], "err": ""})
    if rc != 0 or "FAILED" in text:
        raise RuntimeError(f"fastboot flash {part} failed: {text.strip()[:400]}")


def _planned_partitions(entries: list, args: dict) -> list:
    """Return ``[(part, entry), ...]`` in flash order for the active args switches.

    单一事实源：``preflight_required_images`` 与 ``flash_partitions`` 共用，
    预检放行/拒绝的集合必须与真正刷写的集合逐项一致（含 ``flash_deltanv`` /
    ``flash_bootloader`` / ``flash_modem`` / ``flash_super`` 开关）。
    """
    flash_bl = _bool(args.get("flash_bootloader"), True)
    flash_modem = _bool(args.get("flash_modem"), True)
    flash_super = _bool(args.get("flash_super"), True)

    todo = []
    for e in entries:
        if not e.get("partitions"):
            continue
        for part in e["partitions"]:
            if _skip_preserved_entry(e, part, args):
                continue
            if part == _SPL_PART:
                continue
            if not flash_bl and part in ("uboot_a", "sml_a", "trustos_a", "teecfg_a"):
                continue
            if not flash_modem and part in ("l_modem_a", "l_ldsp_a", "l_gdsp_a",
                                            "l_agdsp_a", "pm_sys_a", "logo_a", "fbootlogo"):
                continue
            if not flash_super and part == "super":
                continue
            todo.append((part, e))
    todo.sort(key=lambda x: _rank(x[0]))
    return todo


def preflight_required_images(fw_dir: str, entries: list, args: dict,
                              progress: Progress, log: list,
                              *, fallback_fw_dir: Optional[str] = None) -> dict:
    """Fail before entering fastboot when any planned image is missing.

    在首次硬件写（SPL / reboot bootloader）之前调用。缺失镜像时一次性列出全部
    缺失项；``fallback_fw_dir`` 让存量已封包 fastboot profile 缺失的 deltanv 等
    镜像回退源固件目录解析。``flash_deltanv=false`` 时被跳过的 preserve 条目不在
    ``_planned_partitions`` 中，因此不会因缺 ``deltanv.bin`` 被拦。
    """
    todo = _planned_partitions(entries, args)
    missing = []
    for part, entry in todo:
        path = image_for(fw_dir, entry, fallback_fw_dir)
        if not os.path.isfile(path):
            missing.append(f"{part}: {path}")
    progress.stamp(stage="image-preflight", required=len(todo),
                   missing=len(missing), fallback_fw_dir=bool(fallback_fw_dir))
    if missing:
        raise RuntimeError(
            "required firmware images missing before flash: " + "; ".join(missing)
        )
    return {"partitions": len(todo), "missing": 0}


def flash_partitions(fw_dir: str, entries: list, serial: str, args: dict,
                     progress: Progress, log: list,
                     *, fallback_fw_dir: Optional[str] = None) -> dict:
    todo = _planned_partitions(entries, args)

    total = len(todo)
    t0 = time.time()
    for idx, (part, entry) in enumerate(todo, 1):
        path = image_for(fw_dir, entry, fallback_fw_dir)
        if not os.path.isfile(path):
            raise RuntimeError(f"image missing: {path}")
        progress.stamp(stage="flash", partition=part, index=idx, total=total,
                       size=os.path.getsize(path))
        _flash_stream(part, path, serial, int(args.get("timeout_seconds", 2400)),
                      progress, idx, total, log)
    return {"partitions": total, "flash_seconds": round(time.time() - t0, 1)}


def wipe(serial: str, progress: Progress, log: list, args: dict) -> dict:
    fb = fastboot(serial, progress, log)
    done = []
    for part in ("userdata", "metadata", "misc"):
        progress.stamp(stage="wipe", partition=part)
        p = fb.run(["erase", part], timeout=180)
        text = (p.stdout or "") + (p.stderr or "")
        ok = p.returncode == 0 and "FAILED" not in text
        done.append({"partition": part, "ok": ok, "detail": text.strip()[:120]})
        if not ok:
            raise RuntimeError(f"erase {part} failed: {text.strip()[:300]}")
    return {"erases": done}


def spl_decision(fw_dir: str, entries: list, serial: str, args: dict,
                 progress: Progress, log: list,
                 *, fallback_fw_dir: Optional[str] = None) -> dict:
    mode = str(args.get("flash_spl") or "auto").lower()
    if mode == "never":
        return {"mode": mode, "action": "skip"}
    dev = adb(serial, progress, log)
    storage = "emmc"
    cmdline = dev.run(["shell", "cat /proc/cmdline"], timeout=15).stdout or ""
    m = re.search(r"sprdboot.flash=(\w+)", cmdline)
    if m:
        storage = m.group(1).lower()
    want = "SPLLoaderUFS" if storage == "ufs" else "SPLLoaderEMMC"
    entry = next((e for e in entries if e["id"] == want), None) \
        or next((e for e in entries if _SPL_PART in (e.get("partitions") or [])), None)
    if entry is None:
        return {"mode": mode, "action": "no-image", "storage": storage}
    image = image_for(fw_dir, entry, fallback_fw_dir)
    if mode == "always":
        return {"mode": mode, "action": "write", "image": image, "storage": storage}
    # auto: compare boot0 head with the image, never write silently
    size = os.path.getsize(image)
    p = dev.run(["shell", f"dd if=/dev/block/by-name/spl_a bs={size} count=1 2>/dev/null | sha256sum"],
                timeout=30)
    remote = (p.stdout or "").split()[0] if p.returncode == 0 and (p.stdout or "").strip() else ""
    import hashlib
    h = hashlib.sha256()
    with open(image, "rb") as f:
        left = os.path.getsize(image)
        while left:
            buf = f.read(min(left, 1 << 20))
            h.update(buf)
            left -= len(buf)
    local = h.hexdigest()
    if remote and remote == local:
        return {"mode": mode, "action": "skip", "reason": "spl unchanged",
                "sha256": local, "storage": storage}
    return {"mode": mode, "action": "differ", "sha256": local, "device_sha256": remote,
            "image": image, "storage": storage}


def write_spl(image: str, serial: str, progress: Progress, log: list, args: dict) -> dict:
    """Write eMMC boot0 through adb dd and verify the readback.

    The write itself is what the vendor tool does over BSL; the risk is a power
    loss mid-write, so keep the image local, fsync, and compare afterwards.
    """
    if not _bool(args.get("allow_spl_write"), True):
        raise RuntimeError(
            "SPL differs from the PAC image and allow_spl_write=false; "
            "flashing eMMC boot0 can brick the unit - enable it deliberately")
    import hashlib
    dev = adb(serial, progress, log)
    size = os.path.getsize(image)
    remote = "/data/local/tmp/stp_spl.bin"
    progress.stamp(stage="spl", action="push", size=size)
    dev.run(["push", image, remote], timeout=120, check=True)
    dev.run(["shell", "echo 0 > /sys/block/mmcblk0boot0/force_ro"], timeout=15)
    proc = dev.run(["shell", f"dd if={remote} of=/dev/block/mmcblk0boot0 bs=4096 conv=fsync"],
                   timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"spl write failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    dev.run(["shell", "sync"], timeout=60)
    dev.run(["shell", "echo 1 > /sys/block/mmcblk0boot0/force_ro"], timeout=15)
    back = dev.run(["shell", f"dd if=/dev/block/mmcblk0boot0 bs={size} count=1 2>/dev/null | sha256sum"],
                   timeout=60)
    remote_hash = (back.stdout or "").split()[0] if back.returncode == 0 else ""
    h = hashlib.sha256()
    with open(image, "rb") as f:
        h.update(f.read())
    if remote_hash != h.hexdigest():
        raise RuntimeError(f"spl readback mismatch: {remote_hash!r} != {h.hexdigest()!r}")
    dev.run(["shell", f"rm -f {remote}"], timeout=15)
    progress.stamp(stage="spl", action="written", sha256=h.hexdigest()[:16])
    return {"action": "written", "image": os.path.basename(image), "sha256": h.hexdigest()[:16]}


def wait_boot(serial: str, progress: Progress, log: list, timeout: int) -> dict:
    dev = wait_adb(serial, progress, log, timeout)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if getprop(dev, "sys.boot_completed") == "1":
            return {"boot_completed": True}
        time.sleep(3)
    return {"boot_completed": False}


# ── main flow ──────────────────────────────────────────────────────────────

def _index_nv_lengths(buf: bytes) -> dict:
    """Validate Unisoc NV payload and return {nid: length} (aligned with BSL parser)."""
    import struct
    nv = buf[0x200:] if buf[:4] == b"VN\x00\x00" else buf
    if len(nv) <= 4:
        raise ValueError(f"NV payload too short: {len(nv)} bytes")
    items = {}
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
        items[nid] = nlen
        pos += 4 + ((nlen + 3) & ~3)
    if not found_end:
        raise ValueError("NV payload missing 0xFFFF end marker")
    if not items:
        raise ValueError("NV payload contains no items")
    return items


def _check_nv_structure_compat(dev, local_fw: str, fallback_fw_dir: str, entries: list,
                               args: dict, progress: Progress, log: list,
                               *, mode: str = "adb") -> None:
    """Fail-closed before fastboot writes any NV partition whose layout cannot be verified.

    Only partitions that _planned_partitions() will actually write are checked (preserve=true
    NV entries are never flashed by fastboot and need no guard). adb pull uses dev.run()
    (Cmd.exe); any read/parse failure or item set/length mismatch raises RuntimeError.
    """
    planned_nv: list = []
    seen = set()
    for part, e in _planned_partitions(entries, args):
        fid = str(e.get("id") or "")
        ftype = str(e.get("flush_type") or "")
        if fid not in ("NV_LTE", "NV_NR") and ftype not in ("NV_COMM_SLOT", "NV_COMM"):
            continue
        if part in seen:
            continue
        seen.add(part)
        planned_nv.append((part, e))

    if not planned_nv:
        return
    if mode != "adb" or dev is None:
        raise RuntimeError(
            f"refusing to write NV partitions {sorted(seen)} in mode={mode!r}: "
            "cannot read device NV via adb to verify NV structure "
            "(flash from adb mode or use flash_firmware_unisoc_bsl NV merge)"
        )

    for nv_part, e in planned_nv:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", nv_part):
            raise RuntimeError(f"invalid NV partition name: {nv_part!r}")
        rel = str(e.get("raw") or e.get("file") or "").strip()
        if not rel:
            raise RuntimeError(f"NV entry for {nv_part} has no image file in plan")
        pac_path = image_for(local_fw, e, fallback_fw_dir=fallback_fw_dir)
        if not os.path.isfile(pac_path):
            raise RuntimeError(f"target NV image missing for {nv_part}: {pac_path}")

        remote_tmp = f"/data/local/tmp/_stp_nv_chk_{os.getpid()}_{nv_part}.bin"
        fd, local_tmp = tempfile.mkstemp(prefix=f"_stp_nv_chk_{nv_part}_", suffix=".bin")
        os.close(fd)
        try:
            r = dev.run(
                ["shell", f"dd if=/dev/block/by-name/{nv_part} of={remote_tmp} bs=1048576"],
                timeout=60,
            )
            if r.returncode != 0:
                raise RuntimeError(
                    f"failed to read device NV partition {nv_part} via dd "
                    f"(rc={r.returncode}): {(r.stderr or r.stdout or '').strip()[:200]}"
                )
            rp = dev.run(["pull", remote_tmp, local_tmp], timeout=60)
            if rp.returncode != 0 or not os.path.isfile(local_tmp) or os.path.getsize(local_tmp) == 0:
                raise RuntimeError(
                    f"failed to pull device NV partition {nv_part} (rc={rp.returncode}): "
                    f"{(rp.stderr or rp.stdout or '').strip()[:200]}"
                )
            try:
                with open(local_tmp, "rb") as fh:
                    dev_lens = _index_nv_lengths(fh.read())
                with open(pac_path, "rb") as fh:
                    pac_lens = _index_nv_lengths(fh.read())
            except ValueError as exc:
                raise RuntimeError(f"invalid NV binary structure on {nv_part}: {exc}") from exc

            problems = []
            for nid in sorted(set(dev_lens) ^ set(pac_lens)):
                side = "device-only" if nid in dev_lens else "target-only"
                problems.append(f"NV {hex(nid)} ({side})")
            for nid in sorted(set(dev_lens) & set(pac_lens)):
                if dev_lens[nid] != pac_lens[nid]:
                    problems.append(
                        f"NV {nid} ({hex(nid)}): device={dev_lens[nid]}, target={pac_lens[nid]}"
                    )
            if problems:
                raise RuntimeError(
                    f"NV structure mismatch on {nv_part} ({'; '.join(problems[:5])}); "
                    "fastboot cannot merge calibration NV — use flash_firmware_unisoc_bsl or Windows tool"
                )
            progress.stamp(stage="nv-compat-ok", partition=nv_part, items=len(pac_lens))
        finally:
            try:
                dev.run(["shell", f"rm -f {remote_tmp}"], timeout=10)
            except Exception:
                pass
            try:
                os.remove(local_tmp)
            except OSError:
                pass


def run(args: dict, serial: str, progress: Progress, log: list) -> dict:
    t0 = time.time()
    # ① 零设备访问启动自检（任何 getprop / ensure_root / 主机锁之前）
    ensure_firmware, FirmwareCacheError, _api_ver, api_err = _load_firmware_cache_api()
    if api_err is not None:
        raise RuntimeError(_AGENT_FW_CACHE_UNAVAILABLE)

    # 指纹路由要读 ro.product.model，所以先等设备回来再解析固件目录
    global _FASTBOOT_BIN
    _FASTBOOT_BIN = resolve_fastboot()
    progress.stamp(stage="preflight", fastboot=_FASTBOOT_BIN)
    mode, dev, fb0 = probe_device(serial, args, progress, log)
    progress.stamp(stage="mode", mode=mode)
    root_uid = "n/a"
    fw_dir, manifest = resolve_firmware(args, serial, progress, log)
    entries = load_plan(fw_dir, manifest)
    progress.stamp(stage="route", firmware_dir=fw_dir, version=manifest.get("version"),
                   family=manifest.get("family"))

    cur_version = (getprop(dev, manifest.get("version_prop") or "ro.build.sw_internal_version")
                   if mode == "adb" else "")
    cur_date = getprop(dev, "ro.build.date.utc") if mode == "adb" else ""
    target = manifest.get("version") or ""
    progress.stamp(stage="precheck", current=cur_version, target=target, current_date=cur_date)

    if (not _bool(args.get("force"), False) and _bool(args.get("skip_if_current"), True)
            and cur_version and cur_version == target):
        return {"skipped": True, "reason": "already on target version",
                "metrics": {"current": cur_version, "target": target}}

    if (not _bool(args.get("allow_downgrade"), False)
            and version_key(cur_version) and version_key(target)
            and version_key(target) < version_key(cur_version)):
        raise RuntimeError(f"downgrade not allowed: {cur_version} -> {target} "
                           f"(set allow_downgrade=true to override)")

    if _bool(args.get("dry_run"), False):
        if mode == "adb":
            spl = spl_decision(fw_dir, entries, serial, args, progress, log)
        else:
            spl = {"mode": "auto", "action": "skipped",
                   "reason": "recovery: device started in fastboot, boot0 not touched"}
        progress.stamp(stage="spl-check", **{k: v for k, v in spl.items() if k != "image"})
        order = []
        for e in entries:
            if not e.get("partitions"):
                continue
            for part in e["partitions"]:
                if _skip_preserved_entry(e, part, args):
                    continue
                if part != _SPL_PART:
                    order.append((_rank(part), part, e["file"]))
        order.sort()
        return {"metrics": {"dry_run": True, "firmware_dir": fw_dir, "target": target,
                            "current": cur_version, "spl": spl,
                            "partitions": [{"partition": p_, "image": f_} for _, p_, f_ in order]}}

    allow_nfs = _bool(args.get("allow_nfs_direct_fallback"), False)
    allow_bypass = _bool(args.get("allow_permit_bypass"), False)
    cache_t0 = time.time()
    cs_rid: Optional[str] = None
    try:
        with ensure_firmware(
            fw_dir,
            profile="unisoc_fastboot",
            progress_callback=progress.stamp,
            allow_nfs_direct_fallback=allow_nfs,
            allow_permit_bypass=allow_bypass,
            label=str(manifest.get("version") or "") or None,
        ) as fw_cache:
            fc_metrics = _firmware_cache_metrics(fw_cache, time.time() - cache_t0)
            local_fw = str(fw_cache.local_dir)
            # 镜像完整性预检：在取主机锁 / 临界区握手 / 首次硬件写之前；
            # 存量已封包 fastboot profile 缺 deltanv.bin 时回退源固件目录 fw_dir。
            image_preflight = preflight_required_images(
                local_fw, entries, args, progress, log, fallback_fw_dir=fw_dir,
            )
            # ④ 仅在持有条目 LOCK_SH 后再取主机刷机排他锁
            lock_fd = acquire_host_lock(progress)

            # ADR-0065: enter AFTER host lock, BEFORE first irreversible write/reboot.
            try:
                cs_rid = _cs_request_enter(
                    min_critical_section_seconds=_MIN_CRITICAL_SECTION_SECONDS,
                    step_key="flash_firmware_unisoc",
                )
            except CriticalSectionDenied as exc:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
                raise RuntimeError(f"critical_section_enter_denied:{exc.reason}") from exc
            progress.stamp(
                stage="critical-section-enter",
                granted=cs_rid is not None,
                request_id=cs_rid or "",
            )

            if mode == "adb":
                root_uid = ensure_root(dev, progress, log)
                _check_nv_structure_compat(
                    dev, local_fw, fw_dir, entries, args, progress, log, mode=mode
                )
                spl = spl_decision(local_fw, entries, serial, args, progress, log,
                                   fallback_fw_dir=fw_dir)
            else:
                _check_nv_structure_compat(
                    dev, local_fw, fw_dir, entries, args, progress, log, mode=mode
                )
                spl = {"mode": "auto", "action": "skipped",
                       "reason": "recovery: device started in fastboot, boot0 not touched"}
            progress.stamp(stage="spl-check", **{k: v for k, v in spl.items() if k != "image"})

            if spl["action"] in ("differ", "write"):
                spl = write_spl(spl["image"], serial, progress, log, args)

            if mode == "adb":
                progress.stamp(stage="reboot-bootloader")
                dev.run(["reboot", "bootloader"], timeout=15)
                time.sleep(3)
                fb = wait_fastboot(serial, progress, log, 90)
            else:
                fb = fb0
            slot = boot_slot(serial, progress, log)
            progress.stamp(stage="fastboot", slot=slot)

            metrics = {
                "firmware_dir": local_fw,
                "source_firmware_dir": fw_dir,
                "target": target,
                "previous": cur_version,
                "spl": spl,
                "root_uid": root_uid,
                "fastboot": _FASTBOOT_BIN,
                "host_lock_fd": lock_fd,
                "firmware_cache": fc_metrics,
                "image_preflight": image_preflight,
                "critical_section_request_id": cs_rid,
            }
            metrics.update(flash_partitions(local_fw, entries, serial, args, progress, log,
                                            fallback_fw_dir=fw_dir))
            if _bool(args.get("wipe"), True):
                metrics.update(wipe(serial, progress, log, args))

            progress.stamp(stage="reboot")
            reboot_out_of_fastboot(fb, progress, log)
            boot = wait_boot(serial, progress, log, int(args.get("verify_wait_seconds", 300)))
            metrics["boot"] = boot

            if _bool(args.get("verify_version"), True):
                dev = adb(serial, progress, log)
                now = getprop(dev, manifest.get("version_prop") or "ro.build.sw_internal_version")
                state = getprop(dev, "ro.boot.verifiedbootstate")
                setup = getprop(dev, "sys.boot_completed")
                user_setup = (dev.run(["shell", "settings", "get", "secure", "user_setup_complete"],
                                      timeout=15).stdout or "").strip()
                metrics["verify"] = {
                    "version": now,
                    "verifiedbootstate": state,
                    "boot_completed": setup,
                    "user_setup_complete": user_setup,
                }
                if now != target:
                    raise RuntimeError(f"post-flash version mismatch: {now!r} != {target!r}")
                if state and state != "green":
                    raise RuntimeError(f"verified boot state is {state!r}, expected green")
            metrics["duration_seconds"] = round(time.time() - t0, 1)
            if cs_rid is not None:
                _cs_request_exit(cs_rid)
                progress.stamp(stage="critical-section-exit", request_id=cs_rid)
            return {"metrics": metrics}
    except FirmwareCacheError as exc:
        if cs_rid is not None:
            _cs_request_exit(cs_rid)
        code = getattr(exc, "code", None) or str(exc)
        raise RuntimeError(code) from exc
    except Exception:
        if cs_rid is not None:
            _cs_request_exit(cs_rid)
        raise


def main() -> None:
    args = _params()
    serial = _env("STP_DEVICE_SERIAL", "")

    # CLI mode for bench debugging
    if len(sys.argv) > 1:
        i = 1
        while i < len(sys.argv):
            a = sys.argv[i]
            if a == "--serial":
                serial = sys.argv[i + 1]; i += 2
            elif a == "--firmware-dir":
                args["firmware_dir"] = sys.argv[i + 1]; i += 2
            elif a == "--no-wipe":
                args["wipe"] = False; i += 1
            elif a == "--dry-run":
                args["dry_run"] = True; i += 1
            elif a == "--force":
                args["force"] = True; i += 1
            else:
                print(f"unknown arg {a}", file=sys.stderr); sys.exit(2)

    if not serial:
        _output(False, error_message="STP_DEVICE_SERIAL is not set")
        return

    progress = Progress()
    log: list = []
    try:
        result = run(args, serial, progress, log)
        if result.get("skipped"):
            _output(True, skipped=True, metrics=result.get("metrics", {}),
                    error_message="")
        else:
            _output(True, metrics=result["metrics"])
    except Exception as exc:  # noqa: BLE001 - contract: always emit JSON
        msg = str(exc)
        if _AGENT_FW_CACHE_UNAVAILABLE in msg:
            msg = _AGENT_FW_CACHE_UNAVAILABLE
        _output(False, error_message=msg, metrics={"log_tail": log[-8:]})


if __name__ == "__main__":
    main()
