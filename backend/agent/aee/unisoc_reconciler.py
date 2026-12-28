"""UnisocUniviewReconciler — per-Job uniview watcher & immutable collector (ADR-0032 D8 / ADR-0062 D2.5)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..contracts.evidence import UNISOC_EVENT_META_FILENAME, validate_uniview_archive
from ..contracts.occurrence_key import compute_occurrence_key
from ..contracts.uniview_info import (
    UNIVIEW_INFO_FILENAME,
    extract_uniview_event_summary,
    infer_uniview_package_fallback,
    normalize_uniview_subtype,
    parse_unievent_occurrences,
)
from ..contracts.watcher_contracts import ContractViolation
from .collector import CollectorError
from .collectors.unisoc import UNIVIEW_ROOT, _device_timestamp, event_type_prefix
from .emit_intent import MAX_REPLAY_ATTEMPTS, load_intents, save_intents
from .extraction_slot import host_extraction_slot
from .folder_name import get_unisoc_log_folder_name
from .mobilelog import make_adb_pull_fn
from .paths import (
    allocate_immutable_uniview_occurrence_dir,
    get_aee_local_root,
    resolve_unisoc_event_root,
    shanghai_mmdd,
    unisoc_collection_health_path,
)
from .reconciler import (
    ReconcilerStats,
    _env_float,
    _env_int,
    _make_interruptible_adb_shell_fn,
    _parse_iso_dt,
    is_reconciler_enabled,
)
from .unisoc_sidecar import capture_throttled_sidecars

logger = logging.getLogger(__name__)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_UNISOC_STATE_PREFIX = "watcher:unisoc"
_PROCESSED_SUFFIX = "processed_event_dirs"
_DEVICE_UNIVIEW_ROOTS = (UNIVIEW_ROOT,)

_SIGNATURE_UNKNOWN = object()
_STP_RC_MARKER = "__STP_RC__:"

_EMIT_RESULT_EMITTED = "emitted"
_EMIT_RESULT_NOT_REPORTABLE = "not_reportable"
_EMIT_RESULT_FAILED = "failed"
_EMIT_RESULT_PENDING = "pending"

MAX_DIR_ATTEMPTS = MAX_REPLAY_ATTEMPTS
MAX_PULL_DIR_KIB = 256 * 1024
PAYLOAD_STATE_OVERSIZED_SKIPPED = "oversized_skipped"

#: #4707：真实 Job（基线冻结模式）默认有界 Settle 窗；存在 pending 项时按短间隔复检
DEFAULT_ARCHIVE_SETTLE_SECONDS = 20.0
SETTLE_POLL_INTERVAL_SECONDS = 3.0
_DIR_SIG_MARKER = "__STP_DIRSIG__"

#: 每次事件补拉 ylog ap 分段的单文件上限（40 MiB，与 Scan-Result-GT ylog_enrich.max_file_bytes 对齐）
MAX_YLOG_SEGMENT_BYTES = 40 * 1024 * 1024
MAX_YLOG_SEGMENTS_PER_PULL = 2

_ROM_SKU_GB = (32, 64, 128, 256, 512, 1024)
_RAM_SKU_GB = (2, 3, 4, 6, 8, 12, 16, 24, 32)
_EXPANDED_ARCHIVE_RE = re.compile(r"^\d+-")
_KICK_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2})[:-](\d{2})[:-](\d{2})")
_HEALTH_FILE_LOCK = threading.Lock()
_DEVICE_PROP_KEYS = (
    "ro.product.name",
    "ro.build.display.id",
    "ro.build.version.incremental",
    "ro.build.version.release",
    "ro.internal.build.version",
    "ro.boot.ddrsize",
)


def _unisoc_watcher_root(local_root: Path, run_date_stamp: Optional[str], serial: str) -> Path:
    stamp = run_date_stamp or "unknown"
    return local_root / "uniview_watcher" / stamp / serial


def _ceil_sku_gb(value_gb: float, sku_table: Tuple[int, ...]) -> int:
    for sku in sku_table:
        if value_gb <= sku:
            return sku
    return sku_table[-1]


def _parse_rom_ram_from_probe(
    props: Dict[str, str], df_output: str,
) -> Dict[str, Any]:
    """根据 getprop 与 df -k /data 输出构造 Scan-Result-GT 兼容 rom_ram.json 字典。"""
    rom_gb: Optional[int] = None
    for line in (df_output or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].startswith("/data"):
            try:
                data_kb = int(parts[1])
                if data_kb > 0:
                    rom_gb = _ceil_sku_gb(data_kb / 1024.0 / 1024.0, _ROM_SKU_GB)
                    break
            except ValueError:
                continue

    ram_gb: Optional[int] = None
    ddr_raw = (props.get("ro.boot.ddrsize") or "").strip()
    if ddr_raw:
        m = re.match(r"(\d+(?:\.\d+)?)\s*(G|GB|M|MB)?", ddr_raw, re.I)
        if m:
            val = float(m.group(1))
            unit = (m.group(2) or "G").upper()
            gb = val / 1024.0 if unit.startswith("M") else val
            if gb > 0:
                ram_gb = _ceil_sku_gb(gb, _RAM_SKU_GB)

    info: Dict[str, Any] = {}
    if rom_gb:
        info["rom"] = rom_gb
    if ram_gb:
        info["ram"] = ram_gb
    for key in _DEVICE_PROP_KEYS:
        val = (props.get(key) or "").strip()
        if val:
            info[key] = val
    return info


def _is_archive_entry_name(name: str) -> bool:
    return name.endswith(".tar.gz") or bool(_EXPANDED_ARCHIVE_RE.match(name))


def _ts_token_for_occurrence(
    folded: Dict[str, Any],
    matched_tar_name: Optional[str],
    fallback_dt: Optional[datetime] = None,
) -> str:
    """为不可变目录名提取 YYYY-MM-DD-HHMMSS（优先 kick_datetime，兼容 1970 时钟）。"""
    kick = str(folded.get("kick_datetime") or "").strip()
    m = _KICK_TS_RE.search(kick)
    if m:
        return f"{m.group(1)}-{m.group(2)}{m.group(3)}{m.group(4)}"
    if matched_tar_name:
        mt = _KICK_TS_RE.search(matched_tar_name)
        if mt:
            return f"{mt.group(1)}-{mt.group(2)}{mt.group(3)}{mt.group(4)}"
    ev_time = folded.get("event_time")
    if isinstance(ev_time, (int, float)) and ev_time > 0:
        seconds = float(ev_time) / 1000.0 if ev_time > 1e11 else float(ev_time)
        try:
            dt = datetime.fromtimestamp(seconds, tz=timezone.utc).astimezone(_SHANGHAI)
            return dt.strftime("%Y-%m-%d-%H%M%S")
        except (OverflowError, OSError, ValueError):
            pass
    dt = (fallback_dt or datetime.now(timezone.utc)).astimezone(_SHANGHAI)
    return dt.strftime("%Y-%m-%d-%H%M%S")


def _kick_timestamp_variants(kick: str) -> List[str]:
    base = kick.split(".")[0]
    variants = [
        base,
        base.replace(":", "-"),
        base.replace("-", "_"),
        base.replace(":", "-").replace("-", "_"),
    ]
    m = _KICK_TS_RE.search(kick)
    if m:
        variants.append(f"{m.group(1)}_{m.group(2)}-{m.group(3)}-{m.group(4)}")
        variants.append(f"{m.group(1)}-{m.group(2)}{m.group(3)}{m.group(4)}")
    return [v for v in variants if v]


def _dir_observation_fingerprint(directory: Path) -> str:
    """目录态归档连续两拍稳定性指纹：目录名 + 条目集合 + 总字节数。"""
    entries: List[Tuple[str, int]] = []
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            items = list(current.iterdir())
        except OSError:
            continue
        for item in items:
            try:
                if item.is_symlink():
                    continue
                if item.is_dir():
                    stack.append(item)
                elif item.is_file():
                    rel = item.relative_to(directory).as_posix()
                    entries.append((rel, item.stat().st_size))
            except OSError:
                continue
    entries.sort()
    total_bytes = sum(size for _, size in entries)
    digest = hashlib.sha256()
    digest.update(directory.name.encode("utf-8"))
    digest.update(f"\0{total_bytes}\0".encode("utf-8"))
    for rel, size in entries:
        digest.update(f"{rel}\0{size}\n".encode("utf-8"))
    return digest.hexdigest()


def _match_archive_in_dir(
    source_dir: Path,
    folded: Dict[str, Any],
    *,
    excluded_names: Set[str],
    used_names: Set[str],
) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    """为单条发生匹配时间戳吻合且通过校验的归档；损坏候选绝不占用名额。

    #4600-4：存在 ``kick_datetime`` 时只接受时间戳吻合的候选，删除历史上
    无匹配回退 ``candidates[-1]`` 的误配行为；损坏 regular ``.tar.gz`` 自动
    回退到同时间戳完整展开目录（或提交态目录）。
    """
    candidates: List[Path] = []
    try:
        for entry in sorted(source_dir.iterdir()):
            if entry.is_symlink():
                continue
            if entry.name in excluded_names or entry.name in used_names:
                continue
            if _is_archive_entry_name(entry.name):
                candidates.append(entry)
    except OSError:
        return None, None
    if not candidates:
        return None, None

    kick = str(folded.get("kick_datetime") or "").strip()
    if kick:
        variants = _kick_timestamp_variants(kick)
        candidates = [
            cand for cand in candidates
            if any(v in cand.name for v in variants)
        ]
        if not candidates:
            return None, None
    elif len(candidates) != 1:
        # 无时间戳依据且多候选时拒绝猜测，避免错配他次归档。
        return None, None

    validated: List[Tuple[Path, Dict[str, Any]]] = []
    for cand in candidates:
        validation = validate_uniview_archive(cand)
        if validation.get("ok") is True:
            validated.append((cand, validation))
    if not validated:
        return None, None

    def _rank(item: Tuple[Path, Dict[str, Any]]) -> Tuple[int, str]:
        cand, validation = item
        kind = validation.get("kind")
        if kind == "tar_gz":
            return (0, cand.name)
        if kind == "expanded_dir" and validation.get("committed"):
            return (1, cand.name)
        return (2, cand.name)

    validated.sort(key=_rank)
    return validated[0]


def _link_or_copy_entry(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def read_unisoc_collection_health(local_root: Path | str, plan_run_id: int) -> Dict[str, Dict[str, Any]]:
    """读取本机某 PlanRun 的 UNISOC 采集健康记录（按 serial 索引）。"""
    path = unisoc_collection_health_path(local_root, plan_run_id)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("serials"), dict):
            return dict(data["serials"])
    except (OSError, ValueError):
        return {}
    return {}


class UnisocUniviewReconciler:
    """Pull device uniview dirs → immutable occurrence dirs → emit UNIVIEW signals + DLE."""

    def __init__(
        self,
        *,
        signal_emitter,
        state_store: Any,
        serial: str,
        job_id: int,
        host_id: str,
        adb_path: str = "adb",
        local_root: Optional[Path] = None,
        run_date_stamp: Optional[str] = None,
        baseline_interval_seconds: Optional[float] = None,
        plan_run_id: Optional[int] = None,
        platform: str = "UNISOC",
        device_log_client: Any = None,
        platform_collector: Any = None,
        shell_fn: Optional[Callable[[str, int], Optional[str]]] = None,
        pull_fn: Optional[Callable[[str, str, int], bool]] = None,
        on_self_shutdown: Optional[Callable[[], None]] = None,
        baseline_freeze_on_start: bool = False,
        monotonic_fn: Optional[Callable[[], float]] = None,
        archive_settle_seconds: Optional[float] = None,
        **_: Any,
    ) -> None:
        self._emitter = signal_emitter
        self._on_self_shutdown = on_self_shutdown
        self._state_store = state_store
        self._serial = str(serial)
        self._job_id = int(job_id)
        self._host_id = str(host_id)
        self._adb_path = str(adb_path)
        self._local_root = Path(local_root) if local_root else get_aee_local_root()
        self._run_date_stamp = run_date_stamp
        self._plan_run_id = int(plan_run_id) if plan_run_id is not None else None
        self._platform = str(platform or "UNISOC")
        self._device_log_client = device_log_client
        self._platform_collector = platform_collector
        self._baseline = (
            baseline_interval_seconds
            if baseline_interval_seconds is not None
            else _env_float("STP_WATCHER_UNISOC_RECONCILE_INTERVAL_SECONDS", 180.0)
        )
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False
        self.stats = ReconcilerStats()
        self._shell_fn = shell_fn or _make_interruptible_adb_shell_fn(
            self._serial, self._adb_path, self._stop_evt,
        )
        self._pull_fn = pull_fn or make_adb_pull_fn(self._serial, self._adb_path)

        # ADR-0062 D2.5：按 Job 冻结设备存量基线（不依赖设备时钟，免疫 1970 坏时钟）。
        # 默认 False 保持历史直接单测 tick_once 行为；JobSession 为真实 UNISOC Job 传 True。
        self._baseline_freeze_enabled = bool(baseline_freeze_on_start)
        self._monotonic_fn: Callable[[], float] = monotonic_fn or time.monotonic
        if archive_settle_seconds is None:
            self._archive_settle_seconds = (
                DEFAULT_ARCHIVE_SETTLE_SECONDS if self._baseline_freeze_enabled else 0.0
            )
        else:
            self._archive_settle_seconds = max(0.0, float(archive_settle_seconds))
        # #4707：纯内存有界 Settle（key=orig_dir#sha256(raw_line) -> 首次发现/上次观测）
        self._pending_settle: Dict[str, Dict[str, Any]] = {}
        self._final_sweep_active = False
        self._settle_local_only_active = False
        self._baseline_frozen = False
        # {dir_name: {"dir_sig": str, "tar_names": list[str], "occ_count": int, "occ_lines": list[str]}}
        self._baseline_snapshot: Dict[str, Dict[str, Any]] = {}
        # 本 Job 已处理/已拉取过的 tar 文件名与发生行原文（用于同目录多次追加的增量定位）
        self._seen_tars: Dict[str, Set[str]] = {}
        self._emitted_occ_lines: Dict[str, List[str]] = {}
        self._device_meta_cache: Optional[Dict[str, Any]] = None
        self._device_meta_probed = False
        self._collection_folder: Optional[str] = None
        self._listing_failures = 0
        self._pull_failures = 0
        self._ticks_succeeded = 0
        self._last_health_error: Optional[str] = None

        self._processed: Dict[str, Optional[str]] = {}
        self._pending_signatures: Dict[str, str] = {}
        self._unconfirmed_local: Set[str] = set()
        self._payload_skipped: Dict[str, int] = {}
        self._dir_attempts: Dict[str, int] = {}
        self._abandoned_dirs: Set[str] = set()
        self._unresolved_ticks: Dict[str, int] = {}
        self._oversized_seen: Set[str] = set()
        self._unresolved_warned: Set[str] = set()
        self._unresolved_warn_after = max(
            1, _env_int("STP_WATCHER_UNISOC_UNRESOLVED_WARN_TICKS", 3),
        )
        self._absent_streak: Dict[str, int] = {}
        self._last_listed: Optional[Set[str]] = None
        self._prune_after_ticks = max(
            1, _env_int("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", 3),
        )
        self._max_processed_entries = _env_int(
            "STP_WATCHER_UNISOC_PROCESSED_MAX_ENTRIES", 20000,
        )
        self._state_lock = threading.Lock()
        self._max_consecutive_tick_errors = _env_int(
            "STP_WATCHER_UNISOC_RECONCILE_MAX_TICK_ERRORS", 5,
        )
        self._consecutive_tick_errors = 0
        self._wake_evt = threading.Event()
        self._wake_min_interval = _env_float(
            "STP_WATCHER_UNISOC_WAKE_MIN_INTERVAL_SECONDS", 2.0,
        )
        self._final_sweep_evt = threading.Event()
        self._final_sweep_done = threading.Event()
        self._last_tick_monotonic = self._monotonic_fn()

    def wake(self) -> None:
        self._wake_evt.set()

    def request_final_sweep(self, timeout: float = 4.0) -> bool:
        if not self._started or self._stop_evt.is_set():
            return False
        if self._thread is None or not self._thread.is_alive():
            return False
        self._final_sweep_done.clear()
        self._final_sweep_evt.set()
        self._wake_evt.set()
        return self._final_sweep_done.wait(timeout=max(0.1, float(timeout)))

    def _wait_until_next_tick(self) -> str:
        woke = False
        while not self._stop_evt.is_set():
            if self._final_sweep_evt.is_set():
                return "final_sweep"
            now = self._monotonic_fn()
            if self._wake_evt.is_set():
                woke = True
                self._wake_evt.clear()
            baseline_deadline = self._last_tick_monotonic + self._baseline
            floor = self._last_tick_monotonic + self._wake_min_interval
            target = baseline_deadline
            if woke:
                target = min(baseline_deadline, max(floor, now))
            if self._pending_settle:
                # #4707：pending 项存在时把 180s 基线休眠截断为短探测间隔
                target = min(target, self._last_tick_monotonic + SETTLE_POLL_INTERVAL_SECONDS)
            delay = target - now
            if delay <= 0:
                return "wake" if woke else "baseline"
            self._wake_evt.wait(delay)
        return "stop"

    def start(self) -> bool:
        if self._started:
            return True
        self._load_processed_state()
        self._load_job_baseline_state()
        self._stop_evt.clear()
        self._wake_evt.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"unisoc-reconciler-{self._serial}-{self._job_id}",
            daemon=True,
        )
        self._thread.start()
        self._started = True
        logger.info(
            "unisoc_reconciler_started serial=%s job=%d interval=%.1fs baseline_freeze=%s",
            self._serial, self._job_id, self._baseline, self._baseline_freeze_enabled,
        )
        return True

    def stop(self, timeout: float = 5.0) -> ReconcilerStats:
        if not self._started:
            return self.stats
        self._stop_evt.set()
        self._wake_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._started = False
        logger.info(
            "unisoc_reconciler_stopped serial=%s job=%d stats=%s",
            self._serial, self._job_id, self.stats.to_dict(),
        )
        return self.stats

    def _state_key(self) -> str:
        return f"{_UNISOC_STATE_PREFIX}:{self._serial}:{_PROCESSED_SUFFIX}"

    def _job_baseline_state_key(self) -> str:
        return f"{_UNISOC_STATE_PREFIX}:{self._serial}:job:{self._job_id}:baseline"

    def _collection_folder_name(self) -> str:
        if self._collection_folder:
            return self._collection_folder
        stamp = self._run_date_stamp or shanghai_mmdd()
        props = {
            k: str(v)
            for k, v in (self._device_meta_cache or {}).items()
            if k in _DEVICE_PROP_KEYS and isinstance(v, str)
        }
        self._collection_folder = get_unisoc_log_folder_name(
            props=props, run_date_stamp=stamp,
        )
        return self._collection_folder

    def _event_root(self) -> Path:
        return resolve_unisoc_event_root(
            self._local_root,
            self._plan_run_id,
            self._serial,
            job_id=self._job_id,
            collection_folder=self._collection_folder_name(),
        )

    def _load_processed_state(self) -> None:
        if self._state_store is None:
            return
        try:
            raw = self._state_store.get_state(self._state_key(), "")
            if raw:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    self._processed = {
                        str(name): (None if sig is None else str(sig))
                        for name, sig in loaded.items()
                    }
                else:
                    self._processed = {str(name): None for name in loaded}
        except Exception:
            logger.debug("unisoc_reconciler_state_load_failed", exc_info=True)

    def _save_processed_state(self) -> bool:
        if self._state_store is None:
            return True
        try:
            self._state_store.set_state(
                self._state_key(),
                json.dumps(self._processed, sort_keys=True),
            )
            return True
        except Exception:
            logger.debug("unisoc_reconciler_state_save_failed", exc_info=True)
            return False

    def _load_job_baseline_state(self) -> None:
        if self._state_store is None or not self._baseline_freeze_enabled:
            return
        try:
            raw = self._state_store.get_state(self._job_baseline_state_key(), "")
            if not raw:
                return
            data = json.loads(raw)
            if not isinstance(data, dict) or not data.get("frozen"):
                return
            snap = data.get("snapshot")
            if isinstance(snap, dict):
                self._baseline_snapshot = snap
                for name, entry in snap.items():
                    tars = entry.get("tar_names") if isinstance(entry, dict) else []
                    if isinstance(tars, list):
                        self._seen_tars.setdefault(name, set()).update(str(t) for t in tars)
            emitted = data.get("emitted_occ_lines")
            if isinstance(emitted, dict):
                self._emitted_occ_lines = {
                    str(k): [str(x) for x in v]
                    for k, v in emitted.items()
                    if isinstance(v, list)
                }
            seen_tars = data.get("seen_tars")
            if isinstance(seen_tars, dict):
                for k, v in seen_tars.items():
                    if isinstance(v, list):
                        self._seen_tars.setdefault(str(k), set()).update(str(x) for x in v)
            self._baseline_frozen = True
        except Exception:
            logger.debug("unisoc_reconciler_baseline_load_failed", exc_info=True)

    def _save_job_baseline_state(self) -> bool:
        if self._state_store is None or not self._baseline_freeze_enabled:
            return False
        try:
            payload = {
                "frozen": self._baseline_frozen,
                "snapshot": self._baseline_snapshot,
                "emitted_occ_lines": self._emitted_occ_lines,
                "seen_tars": {k: sorted(v) for k, v in self._seen_tars.items()},
            }
            self._state_store.set_state(
                self._job_baseline_state_key(),
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            )
            return True
        except Exception:
            logger.debug("unisoc_reconciler_baseline_save_failed", exc_info=True)
            return False

    def _probe_device_metadata_once(self) -> Dict[str, Any]:
        """每个 Job 最多查一次设备属性与 /data 容量，写 rom_ram.json 供离线 S4 与 D9.6 命名。"""
        if self._device_meta_probed:
            return dict(self._device_meta_cache or {})
        self._device_meta_probed = True
        prop_cmd = "; ".join(f'echo "{k}=$(getprop {k})"' for k in _DEVICE_PROP_KEYS)
        out = self._shell_fn(
            f'{prop_cmd}; echo "__STP_DF__"; df -k /data 2>/dev/null',
            15,
        )
        if not out:
            return {}
        props: Dict[str, str] = {}
        df_lines: List[str] = []
        in_df = False
        for raw in out.splitlines():
            line = raw.strip()
            if line == "__STP_DF__":
                in_df = True
                continue
            if in_df:
                df_lines.append(line)
            elif "=" in line:
                k, v = line.split("=", 1)
                if k in _DEVICE_PROP_KEYS and v.strip():
                    props[k] = v.strip()
        info = _parse_rom_ram_from_probe(props, "\n".join(df_lines))
        if not info:
            return {}
        self._device_meta_cache = info
        # 刷新固化目录名（使用采集期真实设备属性，符合 ADR-0062 D9.6）
        self._collection_folder = None
        try:
            event_root = self._event_root()
            event_root.mkdir(parents=True, exist_ok=True)
            target = event_root / "rom_ram.json"
            tmp = event_root / ".rom_ram.json.tmp"
            tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            logger.debug("unisoc_reconciler_rom_ram_write_failed serial=%s", self._serial, exc_info=True)
        return dict(info)

    def _list_remote_dir_entries(self, remote_dir: str) -> Optional[List[str]]:
        """列出远端单个 uniview 类型目录内的子项名；不支持或传输失败返回 None。"""
        out = self._shell_fn(
            f"ls -1 {remote_dir} 2>/dev/null; echo {_STP_RC_MARKER}$?",
            20,
        )
        if out is None:
            return None
        entries: List[str] = []
        rc: Optional[int] = None
        for raw in out.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith(_STP_RC_MARKER):
                try:
                    rc = int(line[len(_STP_RC_MARKER):])
                except ValueError:
                    rc = None
                continue
            if line in {".", ".."} or "/" in line:
                continue
            entries.append(line)
        if rc is None:
            return None
        return entries if rc == 0 else []

    def _remote_dir_change_signature(self, remote_dir: str, fallback_sig: str) -> str:
        """#4600-2：覆盖 unievent_info 字节/秒级 mtime 与子项列表；旧桩回退父目录签名。"""
        out = self._shell_fn(
            f"stat -c '%s %Y' {remote_dir}/{UNIVIEW_INFO_FILENAME} 2>/dev/null; "
            f"echo {_DIR_SIG_MARKER}; ls -l {remote_dir} 2>/dev/null",
            20,
        )
        if not out or _DIR_SIG_MARKER not in out:
            return fallback_sig
        head, _, tail = out.partition(_DIR_SIG_MARKER)
        tokens = head.split()
        if len(tokens) != 2 or not all(tok.isdigit() for tok in tokens):
            return fallback_sig
        listing = "\n".join(line.strip() for line in tail.splitlines() if line.strip())
        if not listing:
            return fallback_sig
        digest = hashlib.sha256(
            f"{tokens[0]} {tokens[1]}\n{listing}".encode("utf-8"),
        ).hexdigest()[:16]
        return f"{fallback_sig}|{digest}"

    def _ensure_baseline_frozen(self) -> bool:
        """ADR-0062 D2.5：首拍冻结设备存量目录与发生计数，免疫 1970 坏时钟。

        返回 True 表示基线已冻结（或未启用基线冻结）；返回 False 表示 ADB 列表失败，
        本拍不得拉取/发射，下一拍重试冻结。
        """
        if not self._baseline_freeze_enabled:
            return True
        if self._baseline_frozen:
            return True
        self._load_job_baseline_state()
        if self._baseline_frozen:
            return True

        root_entries = self._list_remote_uniview_root(UNIVIEW_ROOT)
        if root_entries is None:
            self._listing_failures += 1
            self._last_health_error = "baseline_list_failed"
            self._write_collection_health(last_tick_ok=False)
            logger.warning(
                "unisoc_reconciler_baseline_freeze_failed serial=%s job=%d",
                self._serial, self._job_id,
            )
            return False

        snapshot: Dict[str, Dict[str, Any]] = {}
        for name, sig in sorted(root_entries.items()):
            remote_dir = f"{UNIVIEW_ROOT}/{name}"
            dir_sig = self._remote_dir_change_signature(remote_dir, sig)
            entries = self._list_remote_dir_entries(remote_dir)
            tar_names = sorted(e for e in (entries or []) if _is_archive_entry_name(e))
            info_text = self._shell_fn(f"cat {remote_dir}/{UNIVIEW_INFO_FILENAME} 2>/dev/null", 15) or ""
            _, all_occs = parse_unievent_occurrences(info_text, include_normal_reboot=True)
            occ_lines = [raw for raw, _ in all_occs]
            snapshot[name] = {
                "dir_sig": dir_sig,
                "tar_names": tar_names,
                "occ_count": len(occ_lines),
                "occ_lines": occ_lines,
            }
            self._seen_tars[name] = set(tar_names)
            with self._state_lock:
                self._processed[name] = dir_sig

        self._baseline_snapshot = snapshot
        self._baseline_frozen = True
        self._last_listed = set(root_entries)
        self._ticks_succeeded += 1
        self._last_health_error = None
        self._save_job_baseline_state()
        self._save_processed_state()
        self._probe_device_metadata_once()
        self._write_collection_health(last_tick_ok=True)
        logger.info(
            "unisoc_reconciler_baseline_frozen serial=%s job=%d dirs=%d",
            self._serial, self._job_id, len(snapshot),
        )
        return True

    def _write_collection_health(self, *, last_tick_ok: bool) -> None:
        if self._plan_run_id is None:
            return
        healthy = (
            last_tick_ok
            and (not self._baseline_freeze_enabled or self._baseline_frozen)
            and self._ticks_succeeded >= 1
            and len(self._abandoned_dirs) == 0
            and len(self._unconfirmed_local) == 0
            and self.stats.unresolved_dirs == 0
        )
        entry = {
            "job_id": self._job_id,
            "baseline_freeze_enabled": self._baseline_freeze_enabled,
            "baseline_frozen": self._baseline_frozen,
            "healthy": healthy,
            "last_tick_ok": last_tick_ok,
            "ticks_succeeded": self._ticks_succeeded,
            "listing_failures": self._listing_failures,
            "pull_failures": self._pull_failures,
            "dirs_abandoned": len(self._abandoned_dirs),
            "unresolved_dirs": self.stats.unresolved_dirs,
            "oversized_skipped": len(self._oversized_seen),
            "last_error": self._last_health_error,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        path = unisoc_collection_health_path(self._local_root, self._plan_run_id)
        try:
            with _HEALTH_FILE_LOCK:
                path.parent.mkdir(parents=True, exist_ok=True)
                doc: Dict[str, Any] = {"schema_version": 1, "plan_run_id": self._plan_run_id, "serials": {}}
                if path.is_file():
                    try:
                        existing = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(existing, dict) and isinstance(existing.get("serials"), dict):
                            doc["serials"] = dict(existing["serials"])
                    except (OSError, ValueError):
                        pass
                doc["serials"][self._serial] = entry
                tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, path)
        except OSError:
            logger.debug("unisoc_collection_health_write_failed serial=%s", self._serial, exc_info=True)

    def _run(self) -> None:
        try:
            self._run_loop()
        finally:
            self._finalize_exit_pending_settle()

    def _finalize_exit_pending_settle(self) -> None:
        """v1.1 B-3：final_sweep 超时后 stop() 已置停机位时，退出前做零 ADB 本地收口。"""
        if not self._final_sweep_evt.is_set() or self._final_sweep_done.is_set():
            return
        try:
            if self._pending_settle:
                self._drain_pending_settle_local_only()
        except Exception:
            logger.exception(
                "unisoc_reconciler_exit_settle_failed serial=%s job=%d",
                self._serial, self._job_id,
            )
        finally:
            self._final_sweep_done.set()

    def _drain_pending_settle_local_only(self) -> None:
        """仅基于本地已落盘 event_dir 强制物化残留 pending 项；严禁任何 ADB 调用。"""
        pending_orig_dirs: List[str] = []
        for entry in list(self._pending_settle.values()):
            if not isinstance(entry, dict):
                continue
            orig_dir = str(entry.get("orig_dir") or "")
            if orig_dir and orig_dir not in pending_orig_dirs:
                pending_orig_dirs.append(orig_dir)
        if not pending_orig_dirs:
            self._pending_settle.clear()
            return
        root = _unisoc_watcher_root(
            self._local_root, self._run_date_stamp, self._serial,
        )
        prev_final = self._final_sweep_active
        prev_local_only = self._settle_local_only_active
        self._final_sweep_active = True
        self._settle_local_only_active = True
        emitted_intents_all: List[str] = []
        processed_emitted_intents: List[str] = []
        try:
            for orig_dir in pending_orig_dirs:
                event_dir = root / orig_dir
                if (
                    not event_dir.is_dir()
                    or not (event_dir / UNIVIEW_INFO_FILENAME).is_file()
                ):
                    logger.warning(
                        "unisoc_reconciler_exit_settle_dir_missing serial=%s job=%d dir=%s",
                        self._serial, self._job_id, orig_dir,
                    )
                    continue
                signature = self._pending_signatures.get(orig_dir)
                emitted_intents: List[str] = []
                try:
                    result, _count = self._emit_event_dir(
                        event_dir, signature,
                        payload_skipped_kib=self._payload_skipped.get(orig_dir),
                        emitted_intents=emitted_intents,
                    )
                except Exception:
                    logger.exception(
                        "unisoc_reconciler_exit_settle_emit_failed serial=%s job=%d dir=%s",
                        self._serial, self._job_id, orig_dir,
                    )
                    result = _EMIT_RESULT_FAILED
                emitted_intents_all.extend(emitted_intents)
                if result in (_EMIT_RESULT_EMITTED, _EMIT_RESULT_NOT_REPORTABLE):
                    with self._state_lock:
                        self._processed[orig_dir] = signature or ""
                    processed_emitted_intents.extend(emitted_intents)
            baseline_saved = self._save_job_baseline_state()
            processed_saved = self._save_processed_state()
            if baseline_saved:
                intents_to_drop = emitted_intents_all
            elif processed_saved:
                intents_to_drop = processed_emitted_intents
            else:
                intents_to_drop = []
            if intents_to_drop:
                self._drop_emit_intents(intents_to_drop)
        finally:
            self._pending_settle.clear()
            self._final_sweep_active = prev_final
            self._settle_local_only_active = prev_local_only

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            is_final_sweep = self._final_sweep_evt.is_set()
            if is_final_sweep:
                self._final_sweep_evt.clear()
            self._final_sweep_active = is_final_sweep
            try:
                self.tick_once()
                self._consecutive_tick_errors = 0
            except Exception:
                self.stats.tick_errors += 1
                self._consecutive_tick_errors += 1
                self._last_health_error = "tick_exception"
                self._write_collection_health(last_tick_ok=False)
                logger.exception(
                    "unisoc_reconciler_tick_error serial=%s job=%d",
                    self._serial, self._job_id,
                )
                if self._consecutive_tick_errors >= self._max_consecutive_tick_errors:
                    self._notify_self_shutdown()
                    if is_final_sweep:
                        self._final_sweep_done.set()
                    break
            finally:
                self._final_sweep_active = False
                if is_final_sweep:
                    if self._pending_settle:
                        try:
                            self._drain_pending_settle_local_only()
                        except Exception:
                            logger.exception(
                                "unisoc_reconciler_final_sweep_drain_failed serial=%s job=%d",
                                self._serial, self._job_id,
                            )
                    self._final_sweep_done.set()
            self._last_tick_monotonic = self._monotonic_fn()
            reason = self._wait_until_next_tick()
            if reason == "final_sweep":
                logger.debug(
                    "unisoc_reconciler_final_sweep_tick serial=%s job=%d",
                    self._serial, self._job_id,
                )
                continue
            if reason == "wake":
                self.stats.wake_ticks += 1
                logger.debug(
                    "unisoc_reconciler_wake_tick serial=%s job=%d baseline=%.1fs",
                    self._serial, self._job_id, self._baseline,
                )
            elif reason == "stop":
                break

    def _notify_self_shutdown(self) -> None:
        callback = getattr(self, "_on_self_shutdown", None)
        if callback is None:
            return
        try:
            callback()
        except Exception:
            logger.exception(
                "unisoc_reconciler_self_shutdown_notify_failed serial=%s job=%d",
                self._serial, self._job_id,
            )

    def tick_once(self) -> int:
        self.stats.ticks_total += 1
        root = _unisoc_watcher_root(self._local_root, self._run_date_stamp, self._serial)
        root.mkdir(parents=True, exist_ok=True)

        if self._baseline_freeze_enabled and not self._baseline_frozen:
            # 首拍仅冻结基线，不拉取历史存量事件
            self._ensure_baseline_frozen()
            return 0

        self._probe_device_metadata_once()
        self._sync_device_events_to_local(root)
        emitted = 0
        recorded = 0
        recorded_names: List[str] = []
        local_names: Set[str] = set()
        for event_dir in sorted(root.iterdir()):
            if not event_dir.is_dir():
                continue
            local_names.add(event_dir.name)
            if event_dir.name.startswith("."):
                continue
            key = event_dir.name
            with self._state_lock:
                prev = self._processed.get(key, _SIGNATURE_UNKNOWN)
                signature = self._pending_signatures.get(key)
                unconfirmed = key in self._unconfirmed_local
            if unconfirmed:
                continue
            if signature is None:
                if self._last_listed is not None and key in self._last_listed:
                    continue
            if prev is not _SIGNATURE_UNKNOWN and (
                signature is None or prev == signature
            ):
                continue
            if not (event_dir / UNIVIEW_INFO_FILENAME).is_file():
                continue
            emitted_intent_names: List[str] = []
            result, count = self._emit_event_dir(
                event_dir, signature,
                payload_skipped_kib=self._payload_skipped.get(key),
                emitted_intents=emitted_intent_names,
            )
            if result == _EMIT_RESULT_PENDING:
                emitted += count
                if count > 0:
                    # B-2：部分发射即刻持久化已发射检查点，且仅在检查点真实落盘后
                    # 清理已发射项 intent；保存 no-op/失败时保留 intent 供幂等重放。
                    if (
                        self._save_job_baseline_state()
                        and emitted_intent_names
                    ):
                        self._drop_emit_intents(emitted_intent_names)
                continue
            if result == _EMIT_RESULT_FAILED:
                continue
            with self._state_lock:
                self._processed[key] = signature or ""
            recorded += 1
            recorded_names.append(key)
            if result == _EMIT_RESULT_EMITTED:
                emitted += count
        if emitted:
            self.stats.ticks_with_new += 1
            self.stats.new_entries_total += emitted
        self._prune_pending_settle(local_names)
        self._update_unresolved_gauge()
        pruned = self._prune_processed(local_names)
        if recorded or pruned:
            if self._save_processed_state() and recorded_names:
                self._drop_emit_intents(recorded_names)
            self._save_job_baseline_state()
        listing_ok = self._last_listed is not None
        if listing_ok and not self._unconfirmed_local:
            self._ticks_succeeded += 1
            self._last_health_error = None
        else:
            if not listing_ok:
                self._listing_failures += 1
                self._last_health_error = "remote_list_failed"
            elif self._unconfirmed_local:
                self._last_health_error = "pull_unconfirmed"
        self._write_collection_health(last_tick_ok=listing_ok and not self._unconfirmed_local)
        return emitted

    def _clear_pending_settle_for_dir(self, orig_dir: str) -> None:
        for key, entry in list(self._pending_settle.items()):
            if not isinstance(entry, dict):
                continue
            if str(entry.get("orig_dir") or "") == orig_dir:
                self._pending_settle.pop(key, None)

    def _prune_pending_settle(self, local_names: Set[str]) -> None:
        for key, entry in list(self._pending_settle.items()):
            orig_dir = str(entry.get("orig_dir") or "") if isinstance(entry, dict) else ""
            if orig_dir not in local_names or orig_dir in self._abandoned_dirs:
                self._pending_settle.pop(key, None)

    def _update_unresolved_gauge(self) -> None:
        listed = self._last_listed
        if listed is None:
            return
        pending_settle_dirs = {
            str(entry.get("orig_dir") or "")
            for entry in self._pending_settle.values()
            if isinstance(entry, dict)
        }
        with self._state_lock:
            pending = {
                n for n in listed
                if not n.startswith(".")
                and n not in self._processed
                and n not in self._abandoned_dirs
                and n not in pending_settle_dirs
            }
        self.stats.unresolved_dirs = len(pending)
        for name in sorted(pending):
            ticks = self._unresolved_ticks.get(name, 0) + 1
            self._unresolved_ticks[name] = ticks
            if ticks >= self._unresolved_warn_after and name not in self._unresolved_warned:
                self._unresolved_warned.add(name)
                logger.warning(
                    "unisoc_reconciler_unresolved_dir serial=%s job=%d dir=%s ticks=%d",
                    self._serial, self._job_id, name, ticks,
                )
        for name in [k for k in self._unresolved_ticks if k not in pending]:
            self._unresolved_ticks.pop(name, None)
            self._unresolved_warned.discard(name)

    def _prune_processed(self, local_names: Set[str]) -> int:
        listed = self._last_listed
        pruned_intent_names: List[str] = []
        with self._state_lock:
            if listed is None:
                if self._absent_streak:
                    self._absent_streak.clear()
                return 0
            pruned = 0
            for name in sorted(self._processed):
                if name in listed or name in local_names:
                    self._absent_streak.pop(name, None)
                    continue
                streak = self._absent_streak.get(name, 0) + 1
                if streak >= self._prune_after_ticks:
                    self._processed.pop(name, None)
                    self._absent_streak.pop(name, None)
                    pruned_intent_names.append(name)
                    pruned += 1
                else:
                    self._absent_streak[name] = streak
            if (
                self._max_processed_entries > 0
                and len(self._processed) > self._max_processed_entries
            ):
                overflow = len(self._processed) - self._max_processed_entries
                absent_pool = [
                    name for name in self._processed
                    if name not in listed and name not in local_names
                ]
                victims = sorted(
                    absent_pool,
                    key=lambda n: self._absent_streak.get(n, 0),
                    reverse=True,
                )[:overflow]
                for name in victims:
                    self._processed.pop(name, None)
                    self._absent_streak.pop(name, None)
                    pruned_intent_names.append(name)
                pruned += len(victims)
                if len(victims) < overflow:
                    logger.warning(
                        "unisoc_reconciler_processed_cap_partial serial=%s job=%d "
                        "wanted=%d evicted=%d kept=%d present=%d",
                        self._serial, self._job_id, overflow, len(victims),
                        len(self._processed), len(absent_pool),
                    )
                else:
                    logger.warning(
                        "unisoc_reconciler_processed_cap_evicted serial=%s job=%d "
                        "evicted=%d kept=%d",
                        self._serial, self._job_id, len(victims), len(self._processed),
                    )
        if pruned:
            logger.info(
                "unisoc_reconciler_pruned serial=%s job=%d removed=%d kept=%d",
                self._serial, self._job_id, pruned, len(self._processed),
            )
        if pruned_intent_names:
            self._drop_emit_intents(pruned_intent_names)
        return pruned

    def _list_remote_uniview_root(self, remote_root: str) -> Optional[Dict[str, str]]:
        listing = self._shell_fn(
            f"ls -l {remote_root} 2>/dev/null; echo {_STP_RC_MARKER}$?",
            30,
        )
        if listing is None:
            return None
        entries: Dict[str, str] = {}
        rc: Optional[int] = None
        for raw in listing.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith(_STP_RC_MARKER):
                try:
                    rc = int(line[len(_STP_RC_MARKER):])
                except ValueError:
                    rc = None
                continue
            if line.startswith("total"):
                continue
            if line[0] not in "d-l":
                continue
            parts = line.split()
            if len(parts) < 6:
                continue
            name = parts[-1]
            if name in {".", ".."} or "/" in name:
                continue
            entries[name] = " ".join(parts[:-1])
        if rc is None:
            return None
        if rc != 0:
            return {}
        return entries

    def _sync_device_events_to_local(self, root: Path) -> int:
        pulled = 0
        listed: Set[str] = set()
        unconfirmed: Set[str] = set()
        payload_skipped: Dict[str, int] = {}
        listing_complete = True
        self._last_listed = None
        self._pending_signatures = {}
        for remote_root in _DEVICE_UNIVIEW_ROOTS:
            if self._stop_evt.is_set():
                listing_complete = False
                break
            root_entries = self._list_remote_uniview_root(remote_root)
            if root_entries is None:
                listing_complete = False
                continue
            listed.update(root_entries)
            for name, parent_signature in root_entries.items():
                local_dir = root / name
                local_ready = (local_dir / UNIVIEW_INFO_FILENAME).is_file()
                with self._state_lock:
                    prev = self._processed.get(name, _SIGNATURE_UNKNOWN)
                    abandoned = name in self._abandoned_dirs
                if abandoned:
                    continue
                remote_dir = f"{remote_root}/{name}"
                signature = self._remote_dir_change_signature(
                    remote_dir, parent_signature,
                )
                self._pending_signatures[name] = signature
                # 基线冻结且签名未变化 → 跳过历史目录，不拉取不发射
                if prev is not _SIGNATURE_UNKNOWN and prev == signature:
                    if local_ready or (self._baseline_frozen and name in self._baseline_snapshot):
                        continue
                info = self._shell_fn(
                    f"ls {remote_dir}/{UNIVIEW_INFO_FILENAME} 2>/dev/null", 10,
                )
                if not info:
                    self._pending_signatures.pop(name, None)
                    unconfirmed.add(name)
                    self._note_dir_failure(name)
                    continue

                # 优先对已有基线/历史 tars 的复用目录走增量拉取（仅拉 unievent_info + 新增 tar）
                prior_tars = self._seen_tars.get(name)
                if prior_tars is not None:
                    remote_entries = self._list_remote_dir_entries(remote_dir)
                    if remote_entries is not None:
                        new_tars = sorted(
                            e for e in remote_entries
                            if _is_archive_entry_name(e) and e not in prior_tars
                        )
                        ok, skipped_kib = self._pull_incremental_entries(
                            remote_dir, local_dir, new_tars,
                        )
                        if ok:
                            if skipped_kib is not None:
                                payload_skipped[name] = skipped_kib
                            pulled += 1
                            self._clear_dir_failure(name)
                            continue
                        self._pending_signatures.pop(name, None)
                        unconfirmed.add(name)
                        self._note_dir_failure(name)
                        continue

                kib = self._remote_dir_kib(remote_dir)
                if kib is not None and kib > MAX_PULL_DIR_KIB:
                    if self._pull_event_metadata_only(remote_dir, local_dir):
                        payload_skipped[name] = kib
                        pulled += 1
                        self._clear_dir_failure(name)
                        continue
                if self._pull_event_dir(remote_dir, local_dir):
                    pulled += 1
                    self._clear_dir_failure(name)
                    continue
                self._pending_signatures.pop(name, None)
                unconfirmed.add(name)
                self._note_dir_failure(name)
        self._unconfirmed_local = unconfirmed
        self._payload_skipped = payload_skipped
        self._oversized_seen.update(payload_skipped)
        self.stats.dirs_oversized_skipped = len(self._oversized_seen)
        if pulled:
            logger.info(
                "unisoc_reconciler_pulled serial=%s job=%d count=%d",
                self._serial, self._job_id, pulled,
            )
        if payload_skipped:
            logger.warning(
                "unisoc_reconciler_payload_skipped serial=%s job=%d dirs=%s",
                self._serial, self._job_id,
                ",".join(f"{n}:{kib}KiB" for n, kib in sorted(payload_skipped.items())),
            )
        self._last_listed = listed if listing_complete else None
        return pulled

    def _pull_incremental_entries(
        self,
        remote_dir: str,
        local_dir: Path,
        new_tars: List[str],
    ) -> Tuple[bool, Optional[int]]:
        """复用目录增量拉取：只取最新 unievent_info 与新增 tar/展开目录，避免重拉历史存量。"""
        with host_extraction_slot(purpose=f"unisoc-inc:{self._serial}"):
            staging = local_dir.parent / f".pulling_{local_dir.name}"
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=True)
            skipped_kib: Optional[int] = None
            try:
                remote_info = f"{remote_dir}/{UNIVIEW_INFO_FILENAME}"
                if not self._pull_fn(remote_info, str(staging), 120):
                    return False, None
                info_src = staging / UNIVIEW_INFO_FILENAME
                if not info_src.is_file():
                    hits = [p for p in staging.rglob(UNIVIEW_INFO_FILENAME) if p.is_file()]
                    if not hits:
                        return False, None
                    info_src = hits[0]

                pulled_items: List[Tuple[str, Path]] = []
                for tar_name in new_tars:
                    remote_item = f"{remote_dir}/{tar_name}"
                    item_kib = self._remote_dir_kib(remote_item)
                    if item_kib is not None and item_kib > MAX_PULL_DIR_KIB:
                        skipped_kib = (skipped_kib or 0) + item_kib
                        continue
                    item_stage = staging / f".item_{tar_name}"
                    item_stage.mkdir(parents=True, exist_ok=True)
                    if not self._pull_fn(remote_item, str(item_stage), 180):
                        return False, None
                    candidate = item_stage / tar_name
                    if candidate.exists():
                        pulled_items.append((tar_name, candidate))
                    else:
                        children = [p for p in item_stage.iterdir() if not p.name.startswith(".")]
                        if len(children) == 1:
                            pulled_items.append((tar_name, children[0]))

                if local_dir.exists():
                    shutil.rmtree(local_dir, ignore_errors=True)
                local_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(info_src, local_dir / UNIVIEW_INFO_FILENAME)
                for tar_name, src_path in pulled_items:
                    _link_or_copy_entry(src_path, local_dir / tar_name)
                return (local_dir / UNIVIEW_INFO_FILENAME).is_file(), skipped_kib
            except Exception:
                logger.debug(
                    "unisoc_reconciler_incremental_pull_failed remote=%s",
                    remote_dir, exc_info=True,
                )
                return False, None
            finally:
                shutil.rmtree(staging, ignore_errors=True)

    def _capture_bounded_ylog(
        self, occ_dir: Path,
    ) -> Tuple[bool, Optional[str], Optional[int]]:
        """尽力抓取最近 1–2 个有界 ylog ap 分段（单文件 <= 40 MiB），供离线 ylog_enrich 使用。"""
        out = self._shell_fn(
            f"ls -1t /data/ylog/ap/*.ylog 2>/dev/null | head -n {MAX_YLOG_SEGMENTS_PER_PULL}",
            15,
        )
        if not out:
            return False, None, None
        ylog_root = self._event_root() / "ylog"
        occ_ylog_ap = occ_dir / "ylog_ap"
        captured = False
        skipped_reason: Optional[str] = None
        skipped_size: Optional[int] = None

        def _note_oversize(size: int) -> None:
            nonlocal skipped_reason, skipped_size
            skipped_reason = "oversize"
            skipped_size = size if skipped_size is None else max(skipped_size, size)

        for raw in out.splitlines():
            remote_path = raw.strip()
            if not remote_path or not remote_path.endswith(".ylog") or not remote_path.startswith("/"):
                continue
            seg_name = Path(remote_path).name
            cached_seg = ylog_root / seg_name
            if not cached_seg.is_file():
                size_out = self._shell_fn(f"stat -c %s {remote_path} 2>/dev/null", 10)
                if size_out:
                    try:
                        seg_size = int(size_out.strip().splitlines()[0])
                    except (ValueError, IndexError):
                        seg_size = None
                    if seg_size is not None and seg_size > MAX_YLOG_SEGMENT_BYTES:
                        _note_oversize(seg_size)
                        continue
                ylog_root.mkdir(parents=True, exist_ok=True)
                stage = ylog_root / f".pull_{seg_name}"
                try:
                    if not self._pull_fn(remote_path, str(stage), 30):
                        continue
                    src = stage / seg_name if stage.is_dir() else stage
                    if not src.is_file():
                        continue
                    src_size = src.stat().st_size
                    if src_size > MAX_YLOG_SEGMENT_BYTES:
                        _note_oversize(src_size)
                        continue
                    os.replace(src, cached_seg)
                except OSError:
                    continue
                finally:
                    if stage.is_dir():
                        shutil.rmtree(stage, ignore_errors=True)
                    elif stage.exists():
                        try:
                            stage.unlink()
                        except OSError:
                            pass
            if cached_seg.is_file() and cached_seg.stat().st_size > 0:
                try:
                    occ_ylog_ap.mkdir(parents=True, exist_ok=True)
                    dst = occ_ylog_ap / seg_name
                    if not dst.exists():
                        _link_or_copy_entry(cached_seg, dst)
                    captured = True
                except OSError:
                    continue
        return captured, skipped_reason, skipped_size

    def _note_dir_failure(self, name: str) -> bool:
        self._pull_failures += 1
        with self._state_lock:
            attempts = self._dir_attempts.get(name, 0) + 1
            self._dir_attempts[name] = attempts
            if attempts < MAX_DIR_ATTEMPTS:
                return False
            self._dir_attempts.pop(name, None)
            self._abandoned_dirs.add(name)
            self.stats.dirs_abandoned = len(self._abandoned_dirs)
        self.stats.signals_dropped += 1
        logger.error(
            "unisoc_reconciler_dir_abandoned serial=%s job=%d dir=%s attempts=%d",
            self._serial, self._job_id, name, attempts,
        )
        return True

    def _clear_dir_failure(self, name: str) -> None:
        with self._state_lock:
            self._dir_attempts.pop(name, None)

    def _remote_dir_kib(self, remote_dir: str) -> Optional[int]:
        out = self._shell_fn(f"du -sk {remote_dir} 2>/dev/null", 15)
        if not out:
            return None
        for raw in out.splitlines():
            token = raw.strip().split()
            if not token:
                continue
            try:
                return int(token[0])
            except ValueError:
                continue
        return None

    def _pull_event_dir(self, remote_dir: str, local_dir: Path) -> bool:
        with host_extraction_slot(purpose=f"unisoc:{self._serial}"):
            return self._pull_event_dir_unlocked(remote_dir, local_dir)

    def _pull_event_metadata_only(self, remote_dir: str, local_dir: Path) -> bool:
        with host_extraction_slot(purpose=f"unisoc:{self._serial}"):
            return self._pull_event_metadata_only_unlocked(remote_dir, local_dir)

    def _pull_event_metadata_only_unlocked(
        self, remote_dir: str, local_dir: Path,
    ) -> bool:
        staging = local_dir.parent / f".pulling_{local_dir.name}"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            remote_info = f"{remote_dir}/{UNIVIEW_INFO_FILENAME}"
            if not self._pull_fn(remote_info, str(staging), 180):
                return False
            source = staging / UNIVIEW_INFO_FILENAME
            if not source.is_file():
                hits = [
                    p for p in staging.rglob(UNIVIEW_INFO_FILENAME) if p.is_file()
                ]
                if not hits:
                    return False
                source = hits[0]
            if local_dir.exists():
                shutil.rmtree(local_dir, ignore_errors=True)
            local_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, local_dir / UNIVIEW_INFO_FILENAME)
            return (local_dir / UNIVIEW_INFO_FILENAME).is_file()
        except Exception:
            logger.debug(
                "unisoc_reconciler_metadata_pull_failed remote=%s",
                remote_dir, exc_info=True,
            )
            return False
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _pull_event_dir_unlocked(self, remote_dir: str, local_dir: Path) -> bool:
        local_dir.mkdir(parents=True, exist_ok=True)
        staging = local_dir.parent / f".pulling_{local_dir.name}"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            if not self._pull_fn(remote_dir, str(staging), 180):
                return False
            nested = staging / local_dir.name
            source = nested if nested.is_dir() else staging
            if not (source / UNIVIEW_INFO_FILENAME).is_file():
                candidates = [
                    p for p in staging.rglob(UNIVIEW_INFO_FILENAME) if p.is_file()
                ]
                if not candidates:
                    return False
                source = candidates[0].parent
            if local_dir.exists():
                shutil.rmtree(local_dir, ignore_errors=True)
            shutil.copytree(source, local_dir)
            return (local_dir / UNIVIEW_INFO_FILENAME).is_file()
        except Exception:
            logger.debug(
                "unisoc_reconciler_pull_failed remote=%s", remote_dir, exc_info=True,
            )
            return False
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _materialize_immutable_occurrence_dir(
        self,
        *,
        orig_dir: str,
        source_dir: Path,
        header_lines: List[str],
        raw_occ_line: str,
        folded: Dict[str, Any],
        matched_archive: Optional[Path],
        occurrence_key: Optional[str],
        payload_skipped_kib: Optional[int],
        archive_validation: Optional[Dict[str, Any]] = None,
    ) -> Path:
        """物化单次发生的不可变目录与 `.stp_event_meta.json`（ADR-0062 D2.5 / D9.6）。"""
        event_root = self._event_root()
        ts_token = _ts_token_for_occurrence(
            folded, matched_archive.name if matched_archive else None,
        )
        occ_dir = allocate_immutable_uniview_occurrence_dir(event_root, orig_dir, ts_token)

        info_lines = [*header_lines, raw_occ_line]
        (occ_dir / UNIVIEW_INFO_FILENAME).write_text(
            "\n".join(info_lines) + "\n", encoding="utf-8",
        )

        validation = archive_validation
        if validation is None and matched_archive is not None:
            validation = validate_uniview_archive(matched_archive)
        archive_ok = isinstance(validation, dict) and validation.get("ok") is True
        if matched_archive is not None and archive_ok and matched_archive.exists():
            _link_or_copy_entry(matched_archive, occ_dir / matched_archive.name)

        # 复制单发生附带的小型诊断文本（不拷贝无关历史 tar）
        for entry in sorted(source_dir.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.name == UNIVIEW_INFO_FILENAME or _is_archive_entry_name(entry.name):
                continue
            if entry.name in {"detail.txt", "summary.txt", "anr_trace.txt"} or entry.name.startswith("tombstone"):
                _link_or_copy_entry(entry, occ_dir / entry.name)

        if self._settle_local_only_active:
            ylog_captured, ylog_skipped_reason, ylog_segment_size = False, None, None
        else:
            ylog_captured, ylog_skipped_reason, ylog_segment_size = (
                self._capture_bounded_ylog(occ_dir)
            )
        is_reboot_dir = orig_dir.lower().startswith("reboot")
        has_primary_tar = bool(
            matched_archive is not None
            and archive_ok
            and (occ_dir / matched_archive.name).exists()
        )
        sidecar_captured = {"dropbox": False, "crash_logcat": False}
        if not has_primary_tar and not self._settle_local_only_active:
            sidecar_captured = capture_throttled_sidecars(
                occ_dir=occ_dir,
                orig_dir=orig_dir,
                folded=folded,
                shell_fn=self._shell_fn,
                pull_fn=self._pull_fn,
            )
        tar_expected = not (is_reboot_dir and not has_primary_tar and payload_skipped_kib is None)

        meta_doc = {
            "schema": "stp.unisoc_event_meta",
            "schema_version": "1.0",
            "plan_run_id": self._plan_run_id,
            "job_id": self._job_id,
            "serial": self._serial,
            "orig_dir": orig_dir,
            "occurrence_dir": occ_dir.name,
            "occurrence_key": occurrence_key,
            "tar_name": (
                matched_archive.name
                if matched_archive is not None and archive_ok
                else None
            ),
            "kick_datetime": folded.get("kick_datetime"),
            "event_time": folded.get("event_time"),
            "reboot_reason": folded.get("reboot_reason"),
            "has_primary_tar": has_primary_tar,
            "tar_expected": tar_expected,
            "payload_oversized_skipped": payload_skipped_kib is not None,
            "payload_remote_kib": payload_skipped_kib,
            "ylog_captured": ylog_captured,
            "dropbox_sidecar_captured": sidecar_captured["dropbox"],
            "crash_logcat_captured": sidecar_captured["crash_logcat"],
            "device_props": {
                k: v for k, v in (self._device_meta_cache or {}).items()
                if k in _DEVICE_PROP_KEYS
            },
            "rom_ram": {
                k: v for k, v in (self._device_meta_cache or {}).items()
                if k in {"rom", "ram", "ro.internal.build.version"}
            },
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }
        if ylog_skipped_reason is not None:
            meta_doc["ylog_skipped_reason"] = ylog_skipped_reason
            meta_doc["ylog_segment_size"] = ylog_segment_size
        (occ_dir / UNISOC_EVENT_META_FILENAME).write_text(
            json.dumps(meta_doc, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        return occ_dir

    def _select_new_occurrences(
        self, orig_dir: str, text: str,
    ) -> Tuple[List[str], List[Tuple[str, Dict[str, Any]]]]:
        """从 unievent_info 中筛选出本 Job 尚未发射的新可上报发生。"""
        header_lines, all_occs = parse_unievent_occurrences(text, include_normal_reboot=True)
        _, reportable_occs = parse_unievent_occurrences(text, include_normal_reboot=False)
        if not reportable_occs:
            return header_lines, []

        baseline = self._baseline_snapshot.get(orig_dir)
        baseline_count = int(baseline.get("occ_count", 0)) if isinstance(baseline, dict) else 0
        baseline_lines = set(baseline.get("occ_lines") or []) if isinstance(baseline, dict) else set()
        emitted_lines = set(self._emitted_occ_lines.get(orig_dir) or [])

        if self._baseline_frozen:
            # 严格基于基线偏移 + 已发射集合过滤（完全不依赖设备时钟，免疫 1970 坏时钟）
            new_raw_slice = {raw for raw, _ in all_occs[baseline_count:]} if baseline_count > 0 else None
            fresh: List[Tuple[str, Dict[str, Any]]] = []
            for raw, folded in reportable_occs:
                if raw in emitted_lines:
                    continue
                if new_raw_slice is not None:
                    if raw not in new_raw_slice and raw in baseline_lines:
                        continue
                elif raw in baseline_lines:
                    continue
                fresh.append((raw, folded))
            return header_lines, fresh

        # 非基线冻结模式（兼容历史单测直接调 tick_once）
        unseen = [(raw, folded) for raw, folded in reportable_occs if raw not in emitted_lines]
        if unseen:
            # 历史单测期望单次同步发射当前新增行（多行时全部发射，兼容既有单行与追加场景）
            return header_lines, unseen
        # 同文但签名变化的历史合成桩：兜底发射最后一条
        return header_lines, [reportable_occs[-1]]

    def _build_occurrence_metadata(
        self, orig_dir: str, folded: Dict[str, Any],
    ) -> Tuple[Optional[str], Optional[str], Optional[datetime], Optional[str], Optional[Dict[str, Any]]]:
        device_ts, device_ts_raw = _device_timestamp(folded)
        event_name = str(folded.get("event_name") or "").strip()
        raw_subtype = event_name or (event_type_prefix(Path(orig_dir)) or "")
        subtype = normalize_uniview_subtype(raw_subtype, path_hint=orig_dir)
        package = folded.get("package_name") or folded.get("proc") or folded.get("package")
        if not package:
            package = infer_uniview_package_fallback(
                subtype,
                raw_subtype=raw_subtype,
                event_name=event_name,
                reboot_reason=str(folded.get("reboot_reason") or ""),
            )
        pkg_clean = str(package).strip() if package else None
        summary = extract_uniview_event_summary(folded) or None
        return (subtype or None), pkg_clean, device_ts, device_ts_raw, summary

    def _settle_ready_to_materialize(
        self,
        *,
        matched_archive: Optional[Path],
        validation: Optional[Dict[str, Any]],
        settle: Dict[str, Any],
        now: float,
        is_reboot_dir: bool,
        payload_skipped: bool,
    ) -> bool:
        """判定单条发生是否可立即物化（提交态优先 / 目录稳定 / 有界超时保计数）。

        v1.1 B-1：等待窗内只有 ``kind == "tar_gz"``（零等待）或
        ``kind == "expanded_dir"`` 且 ``committed=True``（``*.tar.gz/`` 两拍稳定）
        可提前物化；无后缀工作目录 ``committed=False`` 无论两拍是否静止都不得
        提前物化，必须等设备提交为 ``*.tar.gz`` 或等待窗到期/退出收口。
        """
        if payload_skipped:
            return True
        if (
            matched_archive is not None
            and isinstance(validation, dict)
            and validation.get("ok") is True
        ):
            kind = validation.get("kind")
            if kind == "tar_gz":
                return True
            if kind == "expanded_dir" and validation.get("committed") is True:
                observation = _dir_observation_fingerprint(matched_archive)
                if settle.get("observation") == observation:
                    return True
                settle["observation"] = observation
            else:
                # 无后缀工作目录：窗口内严禁提前物化（即使连续两拍指纹相同）
                settle["observation"] = None
        else:
            settle["observation"] = None
        if is_reboot_dir and matched_archive is None:
            return True
        if self._final_sweep_active:
            return True
        if self._archive_settle_seconds <= 0.0:
            return True
        first_seen = float(settle.get("first_seen", now))
        return now >= first_seen + self._archive_settle_seconds

    def _emit_event_dir(
        self, event_dir: Path, signature: Optional[str], *,
        payload_skipped_kib: Optional[int] = None,
        emitted_intents: Optional[List[str]] = None,
    ) -> Tuple[str, int]:
        """发射一个 uniview 目录内全部新增发生；返回 ``(_EMIT_RESULT_*, emitted_count)``。"""
        orig_dir = event_dir.name
        if self._platform_collector is None:
            return _EMIT_RESULT_FAILED, 0
        # 优先调平台 collector 校验（兼容测试注入自定义/故障 collector 桩）
        try:
            collector_meta = self._platform_collector.parse_metadata(event_dir)
        except CollectorError:
            logger.debug("unisoc_reconciler_not_reportable dir=%s", event_dir)
            self._clear_pending_settle_for_dir(orig_dir)
            return _EMIT_RESULT_NOT_REPORTABLE, 0
        except Exception:
            logger.debug("unisoc_reconciler_metadata_failed dir=%s", event_dir, exc_info=True)
            return _EMIT_RESULT_FAILED, 0

        info_path = event_dir / UNIVIEW_INFO_FILENAME
        try:
            text = info_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return _EMIT_RESULT_FAILED, 0

        header_lines, new_occs = self._select_new_occurrences(orig_dir, text)
        if not new_occs:
            self._clear_pending_settle_for_dir(orig_dir)
            return _EMIT_RESULT_NOT_REPORTABLE, 0

        baseline_tars = set((self._baseline_snapshot.get(orig_dir) or {}).get("tar_names") or [])
        excluded_tars = baseline_tars | set(self._seen_tars.get(orig_dir) or ())
        used_tars: Set[str] = set()
        emitted_count = 0
        pending_count = 0
        is_reboot_dir = orig_dir.lower().startswith("reboot")
        payload_skipped = payload_skipped_kib is not None
        now = self._monotonic_fn()

        for raw_line, folded in new_occs:
            digest = hashlib.sha256(raw_line.encode("utf-8")).hexdigest()
            intent_name = f"{orig_dir}#{digest}"
            matched_archive, validation = _match_archive_in_dir(
                event_dir, folded,
                excluded_names=excluded_tars,
                used_names=used_tars,
            )
            if matched_archive is not None:
                used_tars.add(matched_archive.name)

            # 已物化的崩溃重放意图无需再等待 Settle（Delay-Before-Materialize 只约束首次物化）
            existing_intent = self._lookup_emit_intent(intent_name, signature)
            replay_ready = bool(
                existing_intent is not None
                and existing_intent.get("local_path")
                and Path(str(existing_intent["local_path"])).is_dir()
            )
            settle = self._pending_settle.get(intent_name)
            if settle is None:
                settle = {
                    "orig_dir": orig_dir,
                    "first_seen": now,
                    "observation": None,
                }
                self._pending_settle[intent_name] = settle
            if not replay_ready and not self._settle_ready_to_materialize(
                matched_archive=matched_archive,
                validation=validation,
                settle=settle,
                now=now,
                is_reboot_dir=is_reboot_dir,
                payload_skipped=payload_skipped,
            ):
                pending_count += 1
                continue
            self._pending_settle.pop(intent_name, None)

            # 单条时尊重自定义 collector_meta 返回值；多条时逐条解析 folded
            if len(new_occs) == 1:
                subtype = collector_meta.event_subtype
                pkg_name = collector_meta.package_name
                device_ts = collector_meta.device_timestamp
                device_ts_raw = collector_meta.device_timestamp_raw
                extra_summary = collector_meta.extra_summary
            else:
                subtype, pkg_name, device_ts, device_ts_raw, extra_summary = (
                    self._build_occurrence_metadata(orig_dir, folded)
                )

            raw_ts_for_key = (
                device_ts_raw
                or str(folded.get("kick_datetime") or folded.get("event_time") or "").strip()
            )
            db_path = (
                f"{UNIVIEW_ROOT}/{orig_dir}/{matched_archive.name}"
                if matched_archive is not None
                else f"{UNIVIEW_ROOT}/{orig_dir}"
            )
            occurrence_key = compute_occurrence_key(
                platform=self._platform,
                serial=self._serial,
                db_path=db_path,
                aee_ts=raw_ts_for_key,
                raw_event_type=orig_dir,
            )

            # 先查是否崩溃重放：已存在有效意图时直接复用原不可变目录与幂等键
            if existing_intent is not None and existing_intent.get("local_path"):
                occ_dir = Path(str(existing_intent["local_path"]))
                if not occ_dir.is_dir():
                    occ_dir = self._materialize_immutable_occurrence_dir(
                        orig_dir=orig_dir,
                        source_dir=event_dir,
                        header_lines=header_lines,
                        raw_occ_line=raw_line,
                        folded=folded,
                        matched_archive=matched_archive,
                        occurrence_key=occurrence_key,
                        payload_skipped_kib=payload_skipped_kib,
                        archive_validation=validation,
                    )
                try:
                    self._deliver_emit_intent(
                        occ_dir, existing_intent, intent_name=intent_name,
                    )
                    emitted_count += 1
                    if emitted_intents is not None:
                        emitted_intents.append(intent_name)
                    self._emitted_occ_lines.setdefault(orig_dir, []).append(raw_line)
                    if matched_archive is not None:
                        self._seen_tars.setdefault(orig_dir, set()).add(matched_archive.name)
                    continue
                except Exception:
                    self.stats.signals_dropped += 1
                    logger.exception("unisoc_reconciler_replay_emit_failed serial=%s job=%d", self._serial, self._job_id)
                    return _EMIT_RESULT_FAILED, emitted_count

            occ_dir = self._materialize_immutable_occurrence_dir(
                orig_dir=orig_dir,
                source_dir=event_dir,
                header_lines=header_lines,
                raw_occ_line=raw_line,
                folded=folded,
                matched_archive=matched_archive,
                occurrence_key=occurrence_key,
                payload_skipped_kib=payload_skipped_kib,
                archive_validation=validation,
            )

            extra: Dict[str, Any] = {
                "schema_version": 2,
                "event_type": "UNIVIEW",
                "event_subtype": subtype,
                "package_name": pkg_name,
                "aee_ts": device_ts_raw or (
                    device_ts.isoformat() if device_ts else None
                ),
                "aee_ts_utc": device_ts.isoformat() if device_ts else None,
                "nfs_path": str(occ_dir),
                "pull_source": "reconciler",
                "entry_origin": "runtime",
            }
            if occurrence_key:
                extra["occurrence_key"] = occurrence_key
            if isinstance(extra_summary, dict):
                for key in ("event_summary", "pwroff_reason", "reboot_reason", "kick_datetime", "hint_category"):
                    val = extra_summary.get(key)
                    if isinstance(val, str) and val.strip():
                        extra[key] = val.strip()
            if payload_skipped_kib is not None:
                extra["payload_state"] = PAYLOAD_STATE_OVERSIZED_SKIPPED
                extra["payload_remote_kib"] = payload_skipped_kib

            dle_params: Dict[str, Any] = {
                "serial": self._serial,
                "platform": self._platform,
                "event_type": "UNIVIEW",
                "event_subtype": subtype,
                "device_timestamp": device_ts.isoformat() if device_ts else None,
                "plan_run_id": self._plan_run_id,
                "job_id": self._job_id,
                "occurrence_key": occurrence_key,
            }
            try:
                record = self._acquire_emit_intent(
                    intent_name=intent_name,
                    path_on_device=orig_dir,
                    occ_dir=occ_dir,
                    signature=signature,
                    extra=extra,
                    dle_params=dle_params,
                )
                self._deliver_emit_intent(occ_dir, record, intent_name=intent_name)
                emitted_count += 1
                if emitted_intents is not None:
                    emitted_intents.append(intent_name)
                self._emitted_occ_lines.setdefault(orig_dir, []).append(raw_line)
                if matched_archive is not None:
                    self._seen_tars.setdefault(orig_dir, set()).add(matched_archive.name)
            except ContractViolation as exc:
                self.stats.signals_dropped += 1
                logger.warning(
                    "unisoc_reconciler_contract_violation serial=%s job=%d err=%s",
                    self._serial, self._job_id, exc,
                )
                return _EMIT_RESULT_FAILED, emitted_count
            except Exception:
                self.stats.signals_dropped += 1
                logger.exception("unisoc_reconciler_emit_failed serial=%s job=%d", self._serial, self._job_id)
                return _EMIT_RESULT_FAILED, emitted_count

        if pending_count:
            return _EMIT_RESULT_PENDING, emitted_count
        return _EMIT_RESULT_EMITTED, emitted_count

    def _emit_event(
        self, event_dir: Path, signature: Optional[str], *,
        payload_skipped_kib: Optional[int] = None,
    ) -> str:
        """兼容单条发射签名。"""
        res, _ = self._emit_event_dir(
            event_dir, signature, payload_skipped_kib=payload_skipped_kib,
        )
        return res

    def _intent_reusable(
        self, existing: Any, *, intent_name: str, signature: Optional[str],
    ) -> bool:
        """哈希型意图按 (intent_name, job_id) 复用，不因易变目录 signature 失效。"""
        if not (isinstance(existing, dict) and existing.get("seq_no") is not None):
            return False
        if "#" in intent_name:
            params = existing.get("dle_params")
            if not isinstance(params, dict):
                return False
            job_id = params.get("job_id")
            try:
                return int(job_id) == self._job_id
            except (TypeError, ValueError):
                return False
        return existing.get("signature") == (signature or "")

    def _lookup_emit_intent(self, intent_name: str, signature: Optional[str]) -> Optional[dict]:
        if self._state_store is None:
            return None
        intents = load_intents(self._state_store, self._state_key())
        existing = intents.get(intent_name)
        if self._intent_reusable(existing, intent_name=intent_name, signature=signature):
            logger.debug(
                "unisoc_reconciler_emit_intent_replay serial=%s job=%d dir=%s seq=%s",
                self._serial, self._job_id, intent_name, existing.get("seq_no"),
            )
            return existing
        return None

    def _acquire_emit_intent(
        self,
        *,
        intent_name: str,
        path_on_device: str,
        occ_dir: Path,
        signature: Optional[str],
        extra: Dict[str, Any],
        dle_params: Dict[str, Any],
    ) -> dict:
        sig_key = signature or ""
        intents: Optional[Dict[str, dict]] = None
        if self._state_store is not None:
            intents = load_intents(self._state_store, self._state_key())
            existing = intents.get(intent_name)
            if self._intent_reusable(existing, intent_name=intent_name, signature=signature):
                return existing
        record = self._new_emit_intent(path_on_device, occ_dir, sig_key, extra, dle_params)
        if intents is None:
            return record
        intents[intent_name] = record
        save_intents(self._state_store, self._state_key(), intents)
        return record

    def _save_emit_intent_record(self, intent_name: str, record: dict) -> None:
        if self._state_store is None or not intent_name:
            return
        try:
            intents = load_intents(self._state_store, self._state_key())
            intents[intent_name] = dict(record)
            save_intents(self._state_store, self._state_key(), intents)
        except Exception:
            logger.debug(
                "unisoc_reconciler_emit_intent_update_failed serial=%s job=%d",
                self._serial, self._job_id, exc_info=True,
            )

    def _new_emit_intent(
        self,
        path_on_device: str,
        occ_dir: Path,
        signature: str,
        extra: Dict[str, Any],
        dle_params: Dict[str, Any],
    ) -> dict:
        detected_at = datetime.now(timezone.utc)
        seq_no, envelope = self._emitter.prepare(
            category="UNIVIEW",
            source="reconciler",
            path_on_device=path_on_device,
            detected_at=detected_at,
            artifact_uri=str(occ_dir),
            extra=extra,
        )
        return {
            "signature": signature,
            "seq_no": int(seq_no),
            "envelope": envelope,
            "detected_at": detected_at.isoformat(),
            "dle_event_id": str(uuid4()),
            "local_path": str(occ_dir),
            "dle_params": dict(dle_params),
        }

    def _deliver_emit_intent(
        self, occ_dir: Path, record: dict, *, intent_name: Optional[str] = None,
    ) -> None:
        seq_no = int(record["seq_no"])
        if record.get("signal_enqueued") is not True:
            self._emitter.enqueue(seq_no, dict(record["envelope"]))
            self.stats.signals_emitted += 1
            record["signal_enqueued"] = True
            if intent_name is not None:
                self._save_emit_intent_record(intent_name, record)
        if self._device_log_client is None:
            return
        params = dict(record.get("dle_params") or {})
        device_ts = params.get("device_timestamp")
        kwargs: Dict[str, Any] = {
            "serial": str(params.get("serial") or self._serial),
            "platform": str(params.get("platform") or self._platform),
            "event_type": str(params.get("event_type") or "UNIVIEW"),
            "event_subtype": params.get("event_subtype"),
            "detected_at": _parse_iso_dt(record.get("detected_at")) or datetime.now(timezone.utc),
            "device_timestamp": _parse_iso_dt(device_ts),
            "local_path": occ_dir,
            "plan_run_id": params.get("plan_run_id"),
            "job_id": params.get("job_id"),
            "link_signal_seq_no": seq_no,
            "size_bytes": self._device_log_client.dir_size_bytes(occ_dir),
            "event_id": record.get("dle_event_id"),
        }
        if params.get("occurrence_key"):
            kwargs["occurrence_key"] = params["occurrence_key"]
        self._device_log_client.create_local_event(**kwargs)

    def _drop_emit_intents(self, names: List[str]) -> None:
        if self._state_store is None or not names:
            return
        try:
            intents = load_intents(self._state_store, self._state_key())
            changed = False
            for name in names:
                if intents.pop(name, None) is not None:
                    changed = True
                prefix = f"{name}#"
                for k in [k for k in intents if k.startswith(prefix)]:
                    intents.pop(k, None)
                    changed = True
            if changed:
                save_intents(self._state_store, self._state_key(), intents)
        except Exception:
            logger.debug("unisoc_reconciler_intent_drop_failed", exc_info=True)


def resolve_unisoc_reconciler_enabled(host_id: Optional[str]) -> bool:
    return is_reconciler_enabled(host_id)
