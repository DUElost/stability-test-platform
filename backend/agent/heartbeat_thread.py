"""心跳守护线程 —— 设备发现 + HTTP 心跳 + 可选的 WS 推送。

提取自 backend.agent.main，供 main.py barrel re-export。
"""

import logging
import os
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

from . import device_discovery
from .config import BASE_DIR
from .contracts.capabilities import AGENT_CAPABILITIES
from .heartbeat import send_heartbeat
from .heartbeat_timing import HeartbeatTiming
from .jitter import jittered_interval
from .kernel_usb_faults import KernelUsbWatch
from .mount_health_probe import MountHealthProbe, normalize_mount_point
from .outbound_guard import OutboundDispatchGate, bind_heartbeat_stale_check
from .usb_net_manager import scan_usb_devpaths_by_serial
from .usb_power_slots import read_usb_power_isolation, read_usb_power_presence
from .settings import get_heartbeat_settings
from .startup_guards import single_instance_guard_degraded
from .startup_identity import resolve_monitored_mount_points
from .aee.paths import resolve_shared_storage_root

logger = logging.getLogger(__name__)

# #730：单设备 ADB 假死不得线性拖垮心跳主循环——按设备并发采集，
# 上限 8（与 issue 建议一致：min(设备数, 8)）。
_DEVICE_PROBE_MAX_WORKERS = 8


class HeartbeatThread:
    """Daemon thread: device discovery + heartbeat every poll_interval seconds.

    Channel design (Phase 0 state-closure):
      - HTTP POST /api/v1/heartbeat is the SOLE authority for persisting
        host and device state to the DB (last_heartbeat, device.last_seen,
        battery, temperature, etc.).
      - WS heartbeat is supplementary: pushes real-time device metrics to
        dashboard subscribers for instant UI refresh.  The server-side WS
        handler does NOT write to the DB.
    """

    def __init__(
        self,
        api_url: str,
        host_id: str,
        adb_path: str,
        mount_points: List[str],
        host_info: Dict[str, Any],
        poll_interval: float,
        sio_client=None,
        catalog_versions: Optional[Callable[[], Dict[str, str]]] = None,
        on_scripts_outdated: Optional[Callable[[], None]] = None,
        get_active_job_count: Optional[Callable[[], int]] = None,
        # ADR-0019 Phase 3c
        get_active_device_count: Optional[Callable[[], int]] = None,
        # ADR-0019 Phase 3a
        agent_instance_id: str = "",
        boot_id: str = "",
        # ADR-0020: agent version for preflight consistency check
        agent_version: str = "",
        agent_code_revision: str = "",
        # ADR-0040 D2: 部署 artifact digest（#1943：传 callable 则每次心跳
        # 重读 ARTIFACT_DIGEST 文件——write-digest 在重启探活后才落盘，启动
        # 单读永远落后一轮；str 保留为向后兼容形态）
        agent_artifact_digest: "str | Callable[[], str]" = "",
        get_outbox_counts: Optional[Callable[[], Dict[str, int]]] = None,
        # ADR-0025 Sprint 2: 运行日志归档可观测指标（→ extra['archive']）
        get_archive_metrics: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        on_devices_reconnected: Optional[Callable[[List[str]], None]] = None,
        on_log_rate_limit: Optional[Callable[[Optional[int]], None]] = None,
        on_return_state: Optional[Callable[[Optional[dict], List[dict]], None]] = None,
        self_heal_coordinator: Optional[Any] = None,
        get_usbnet_heartbeat_fields: Optional[Callable[[], Dict[str, Any]]] = None,
        on_usbnet_response: Optional[Callable[[Optional[dict], List[dict]], None]] = None,
    ):
        self._api_url = api_url
        self._host_id = host_id
        self._adb_path = adb_path
        self._mount_points = mount_points
        self._host_info = host_info
        self._poll_interval = poll_interval
        self._base_poll_interval = float(poll_interval)
        # ADR-0042 P2 #3：钳制区间与 ADB 修复冷却由 Settings 承载
        # （构造时取值，与迁移前 `__init__` 现读 env 的时机一致）。
        _hb = get_heartbeat_settings()
        self._min_poll_interval = _hb.stp_heartbeat_interval_min
        self._max_poll_interval = _hb.stp_heartbeat_interval_max
        self._sio_client = sio_client
        self._catalog_versions = catalog_versions
        self._on_scripts_outdated = on_scripts_outdated
        self._get_active_job_count = get_active_job_count
        self._get_active_device_count = get_active_device_count
        self._agent_instance_id = agent_instance_id
        self._boot_id = boot_id
        self._agent_version = agent_version
        self._agent_code_revision = agent_code_revision
        self._agent_artifact_digest = agent_artifact_digest
        self._get_outbox_counts = get_outbox_counts
        self._get_archive_metrics = get_archive_metrics
        self._on_devices_reconnected = on_devices_reconnected
        self._on_log_rate_limit = on_log_rate_limit
        self._on_return_state = on_return_state
        self._self_heal_coordinator = self_heal_coordinator
        self._get_usbnet_heartbeat_fields = get_usbnet_heartbeat_fields
        self._on_usbnet_response = on_usbnet_response
        # Late-bound by main after OperationScheduler is constructed.
        self._get_operation_stats: Optional[Callable[[], Optional[Dict[str, Any]]]] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._latest_devices: List[Dict[str, Any]] = []
        self._last_adb_connected_by_serial: Dict[str, bool] = {}
        # #2757：设备 /data 容量按 serial 缓存（最近一次采样值），每拍心跳都带
        self._disk_by_serial: Dict[str, Dict[str, Optional[int]]] = {}
        self._next_disk_sample_monotonic: float = 0.0
        # 慢指标（电量/温度/版本/网络延迟）按 serial 低频采样 + 缓存（同 #2757
        # 思路，门控更严——见 _slow_metrics_due）；每拍心跳仍带最近一次值。
        self._slow_sample_interval: float = _hb.stp_device_info_sample_interval_seconds
        self._slow_metrics_by_serial: Dict[str, Dict[str, Any]] = {}
        self._slow_metrics_next_due: Dict[str, float] = {}
        self._network_latency_probed_by_serial: Dict[str, bool] = {}
        self._pending_reconnected_serials: List[str] = []
        self._adb_repair_cooldown: float = _hb.stp_adb_repair_cooldown_seconds
        # 初始化为 -cooldown：fresh 进程的 time.monotonic() 可能小于冷却值
        # （新启动的 runner/host 前几分钟），否则首次自动修复会被错误抑制。
        self._last_adb_repair_at: float = -self._adb_repair_cooldown
        # #2754 自愈半边：批量 offline 的 reconnect offline 自动巡检状态
        self._reconnect_cooldown: float = _hb.stp_adb_reconnect_cooldown_seconds
        self._last_reconnect_offline_at: float = -self._reconnect_cooldown
        self._mass_offline_ticks = 0
        # #2900：内核 USB 子系统故障（xHCI 死亡 / 慢性链路劣化）——低频扫描、后台线程，
        # 每拍只读快照；设备数口径（online_healthy/usb_device_count）看不见这类失明。
        self._kernel_usb_watch = KernelUsbWatch()
        # ADR-0064 D5 / #4054：挂载可达性后台探测；主循环只读非阻塞快照。
        self._mount_health_probe = MountHealthProbe()
        self._mount_points_lock = threading.Lock()
        # #4077 R6：串行化「发布切根 + advance_and_drain」——同配置二次 reload
        # 不得在首次排空完成前抢先 ACK。
        self._reload_publish_lock = threading.Lock()
        self._mount_points_generation: int = 0
        self._shared_storage_root: str = normalize_mount_point(resolve_shared_storage_root())
        self._dispatch_gate = OutboundDispatchGate()
        self._devices_lock = threading.Lock()
        self._effective_slots: int = 0
        self._capacity_lock = threading.Lock()
        self._timing = HeartbeatTiming()
        self._tick_phases: Optional[Dict[str, float]] = None
        self._last_tick_started: Optional[float] = None
        self._slow_due_count = 0
        self._disk_due_count = 0
        self._last_slow_due_count = 0
        self._last_disk_due_count = 0

    def _reload_mount_points_from_env(self) -> None:
        """从 env 刷新监控挂载列表与权威中心根、隔离旧探针快照，并即时失效普通认领槽位（#4077）。"""
        if "MOUNT_POINTS" not in os.environ and "STP_AEE_NFS_ROOT" not in os.environ:
            return
        updated_mounts = resolve_monitored_mount_points()
        updated_shared_root = normalize_mount_point(resolve_shared_storage_root())
        # 发布与排空必须在同一把 `_reload_publish_lock` 下完成：若 R1 已发布切根并
        # 正在 `advance_and_drain`，同配置的 R2 不得因 `changed=False` 提前 ACK（#4077 R6）。
        with self._reload_publish_lock:
            with self._mount_points_lock:
                prev_shared_root = getattr(self, "_shared_storage_root", "")
                changed = (
                    list(self._mount_points) != updated_mounts
                    or prev_shared_root != updated_shared_root
                )
                if changed:
                    self._mount_points_generation += 1
                    self._mount_points = updated_mounts
                    self._shared_storage_root = updated_shared_root
                    self._mount_health_probe.reset()
                    # 切根后立即归零普通有效槽位（VBUS 名额由 vbus_claim_slots 独立控制），
                    # 防止 ACK 返回后、下一拍心跳完成前按旧配置继续发起普通认领。
                    with self._capacity_lock:
                        self._effective_slots = 0
            if changed:
                gate = getattr(self, "_dispatch_gate", None)
                if isinstance(gate, OutboundDispatchGate):
                    gate.advance_and_drain()

    def _is_mount_generation_stale(self, mount_gen: int) -> bool:
        with self._mount_points_lock:
            return mount_gen != self._mount_points_generation

    def _snapshot_current_mounts(self) -> tuple[int, List[str], Dict[str, Any]]:
        """在锁内同时绑定列表代际与探针代际，防止取表后进 snapshot() 前 reset() 串代。"""
        with self._mount_points_lock:
            mount_gen = self._mount_points_generation
            mount_points = list(self._mount_points)
            get_probe_gen = getattr(self._mount_health_probe, "current_generation", None)
            probe_gen = get_probe_gen() if callable(get_probe_gen) else None
        bind_gen = getattr(self._mount_health_probe, "bound_generation", None)
        if probe_gen is not None and callable(bind_gen):
            with bind_gen(probe_gen):
                mount_status = self._mount_health_probe.snapshot(mount_points)
        else:
            mount_status = self._mount_health_probe.snapshot(mount_points)
        return mount_gen, mount_points, mount_status

    def reload_from_settings(self) -> None:
        """#2086：`reload_config` 的实例级 re-apply（心跳域）。

        三个旋钮原先只在构造时取一次 → 热重载 `STP_HEARTBEAT_INTERVAL_MIN/MAX`、
        `STP_ADB_REPAIR_COOLDOWN_SECONDS` 打印 done 却不生效。调用方须先
        `reset_agent_settings_caches()`（`.env` 重读后），再调本方法。
        `_last_adb_repair_at` 刻意不回退：改冷却值不应作废已消耗的冷却窗口。

        #2279：读取失败**不抛**——否则 `reload_config` 会因某个坏旋钮整体失败
        （该方法在命令处理器里无外层兜底），连带 coordinator 等后续步骤不执行。
        失败时保持既有节奏属性值（= 沿用上一份合法配置），但挂载列表刷新（#4077）
        独立生效，不被坏节奏旋钮阻塞。
        """
        self._reload_mount_points_from_env()
        _hb = self._read_heartbeat_settings_safe()
        if _hb is None:
            logger.error(
                "heartbeat_pacing_reload_skipped: Settings 不可用，沿用既有节奏值 "
                "min=%s max=%s adb_repair_cooldown=%s（#2279）",
                self._min_poll_interval, self._max_poll_interval,
                self._adb_repair_cooldown,
            )
            return
        self._min_poll_interval = _hb.stp_heartbeat_interval_min
        self._max_poll_interval = _hb.stp_heartbeat_interval_max
        self._adb_repair_cooldown = _hb.stp_adb_repair_cooldown_seconds
        self._reconnect_cooldown = _hb.stp_adb_reconnect_cooldown_seconds
        logger.info(
            "heartbeat_pacing_reloaded min=%s max=%s adb_repair_cooldown=%s "
            "reconnect_cooldown=%s mount_points=%s",
            self._min_poll_interval, self._max_poll_interval,
            self._adb_repair_cooldown, self._reconnect_cooldown,
            self._mount_points,
        )

    @property
    def latest_devices(self) -> List[Dict[str, Any]]:
        """Return the most recent device list (thread-safe)."""
        with self._devices_lock:
            return list(self._latest_devices)

    @property
    def effective_slots(self) -> int:
        """Return the latest effective_slots from capacity computation (thread-safe)."""
        with self._capacity_lock:
            return self._effective_slots

    def _resolve_artifact_digest(self) -> str:
        """#1943：callable 提供方逐拍解析（读 ARTIFACT_DIGEST 文件，72B）；
        提供方异常按空值处理——心跳路径不得因 digest 读取失败判 Agent 死亡。"""
        provider = self._agent_artifact_digest
        if callable(provider):
            try:
                return provider()
            except Exception:
                return ""
        return provider

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="heartbeat"
        )
        self._thread.start()
        logger.info("heartbeat_thread_started")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)
        logger.info("heartbeat_thread_stopped")

    def _loop(self) -> None:
        # R13/四域 #805-1：单次 tick 异常不得杀死心跳守护线程——否则
        # effective_slots/在线状态永久冻结，主循环仍按冻结值 claim。
        self._safe_tick()

        while not self._stop_event.is_set():
            self._stop_event.wait(jittered_interval(self._poll_interval))
            if self._stop_event.is_set():
                break
            self._safe_tick()

    def _safe_tick(self) -> None:
        # Timing attrs are set in __init__; getattr keeps the swallow-exception
        # contract when tests construct via __new__ without full init (#3219).
        started = time.monotonic()
        timing = getattr(self, "_timing", None)
        last_started = getattr(self, "_last_tick_started", None)
        if last_started is not None and timing is not None:
            timing.observe("tick_interval", started - last_started)
        self._last_tick_started = started
        self._tick_phases = {}
        self._slow_due_count = 0
        self._disk_due_count = 0
        try:
            self._tick()
        except Exception:
            logger.exception("heartbeat_tick_failed")
        finally:
            if timing is not None:
                for phase, seconds in (self._tick_phases or {}).items():
                    timing.observe(phase, seconds)
                timing.observe("tick_total", time.monotonic() - started)
            self._last_slow_due_count = self._slow_due_count
            self._last_disk_due_count = self._disk_due_count
            self._tick_phases = None

    @contextmanager
    def _phase(self, name: str):
        started = time.monotonic()
        try:
            yield
        finally:
            if self._tick_phases is not None:
                self._tick_phases[name] = time.monotonic() - started

    # 慢指标键：短期变化小、每拍全采是 tick 拖慢在线状态上报的主因
    # （ping 单台最坏 15s×2）。与 payload/DB 键名一致。
    _SLOW_METRIC_KEYS = (
        "battery_level",
        "temperature",
        "usb_current_max_ma",
        "usb_power_type",
        "network_latency",
        "build_display_id",
    )
    # #4166：network_latency=None 代表设备当前实测 ping 不通（未联网），
    # 区别于电量/温度/版本的瞬态读取失败；实测轮次不得用旧缓存回填。
    _AUTHORITATIVE_NONE_SLOW_KEYS = frozenset({"network_latency"})

    def _slow_metrics_due(self, serial: str, raw_adb_state: str) -> bool:
        """本拍是否对该 serial 采慢指标（读**上一拍**的连接态，须在写回之前调用）。

        强制采样（不等窗口）的三种场景：
        - 新设备接入：无缓存（首见）→ 立即采，避免页面最长空一个窗口；
        - 断线后自动恢复 / 开关机专项里的每次重启回线：上一拍非连通 →
          断电/离线期间电量温度真实变了，旧缓存会误导，回线首拍必重采；
        - settings 不可用（#2279）/ 窗口<=0：不节流，行为回退改造前（每拍采）。
        """
        if self._slow_sample_interval <= 0:
            return True
        if serial not in self._slow_metrics_by_serial:
            return True
        if self._last_adb_connected_by_serial.get(serial) is not True:
            return True
        if raw_adb_state != "device":
            # 不可用设备慢探测必然失败（collect 侧也短路），不必重设窗口
            return False
        return time.monotonic() >= self._slow_metrics_next_due.get(serial, 0.0)

    def _absorb_slow_metrics(self, serial: str, info: Dict[str, Any], collected: bool) -> None:
        """慢指标缓存与回填。

        - ``collected=True``：电量/温度/版本探测失败的 None 键**不覆盖**上一轮
          好值（与 #2757 disk 保守语义同形），但 ``network_latency`` 为权威 None
          键（#4166：ping 不通代表当前确实无网，覆盖旧缓存并置
          ``network_latency_probed=True``），重设窗口到期点并写回 info；
        - ``collected=False``：把缓存回填进 info 并透传 ``network_latency_probed``
          ——未连通设备的 info 保持 None 缺省且不置 probed（控制面不误清旧值）。
        """
        if info.get("adb_connected") is not True:
            return
        if not collected:
            cached = self._slow_metrics_by_serial.get(serial)
            if not cached:
                return
            for key in self._SLOW_METRIC_KEYS:
                if info.get(key) is None and cached.get(key) is not None:
                    info[key] = cached[key]
            if self._network_latency_probed_by_serial.get(serial):
                info["network_latency_probed"] = True
            return
        if all(info.get(key) is None for key in self._SLOW_METRIC_KEYS):
            # 全失败（echo 通过但 dumpsys/getprop/ping 都没落值，如重启后服务
            # 未稳）：不写缓存、不设窗口、不置 probed——保持「首见强采」语义下一拍重试
            return
        cached = self._slow_metrics_by_serial.get(serial, {})
        merged = {
            key: (
                info.get(key)
                if (key in self._AUTHORITATIVE_NONE_SLOW_KEYS or info.get(key) is not None)
                else cached.get(key)
            )
            for key in self._SLOW_METRIC_KEYS
        }
        self._slow_metrics_by_serial[serial] = merged
        self._network_latency_probed_by_serial[serial] = True
        self._slow_metrics_next_due[serial] = (
            time.monotonic() + self._slow_sample_interval
        )
        for key, value in merged.items():
            info[key] = value
        info["network_latency_probed"] = True

    def _collect_device_infos(
        self, discovered: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """并发采集每台设备信息（#730），返回与 ``discovered`` 同序的结果列表。

        单设备 ADB 假死时，其探测超时不再逐台累加到心跳主循环；整轮采集耗时
        由「单个设备最坏探测时长」约束（配合 ``_DEVICE_PROBE_MAX_WORKERS``）。
        单设备采集异常（非 ADB 超时路径的意外异常）只影响该设备：记 error 并
        继续，不中断整轮心跳。

        慢指标（电量/温度/版本/延迟）按 serial due 门控降频：非 due 设备
        ``include_metrics=False`` 只做 echo 快探，值由 ``_absorb_slow_metrics``
        从缓存回填——tick 时长不再被 ping 超时拖长，在线状态上报更跟手。
        """
        if not discovered:
            return []
        due_by_serial = {
            dev["serial"]: self._slow_metrics_due(
                dev["serial"], dev.get("adb_state", "device"),
            )
            for dev in discovered
        }
        n_slow = sum(1 for v in due_by_serial.values() if v)
        self._slow_due_count = n_slow
        if n_slow:
            logger.info(
                "device_slow_metrics_sampled devices=%d/%d window=%ss",
                n_slow, len(discovered), self._slow_sample_interval,
            )
        probe_times: Dict[str, List[float]] = {"fast": [], "slow": []}
        probe_times_lock = threading.Lock()

        def note_probe(stage: str, seconds: float) -> None:
            with probe_times_lock:
                probe_times[stage].append(seconds)

        with ThreadPoolExecutor(
            max_workers=min(len(discovered), _DEVICE_PROBE_MAX_WORKERS),
            thread_name_prefix="hb-probe",
        ) as pool:
            futures = [
                pool.submit(
                    device_discovery.collect_device_info,
                    self._adb_path,
                    dev["serial"],
                    raw_adb_state=dev.get("adb_state", "device"),
                    include_metrics=due_by_serial[dev["serial"]],
                    timing_sink=note_probe,
                )
                for dev in discovered
            ]
            infos: List[Dict[str, Any]] = []
            # 不用 zip(strict=)：Agent 运行环境兼容旧 python3，按索引取保序
            for idx, dev in enumerate(discovered):
                serial = dev["serial"]
                try:
                    info = futures[idx].result()
                except Exception:
                    logger.exception("device_collect_failed serial=%s", serial)
                    info = {"adb_state": "error", "adb_connected": False}
                self._absorb_slow_metrics(serial, info, due_by_serial[serial])
                infos.append(info)
            if self._tick_phases is not None:
                if probe_times["fast"]:
                    self._tick_phases["probe_fast_max"] = max(probe_times["fast"])
                if probe_times["slow"]:
                    self._tick_phases["probe_slow_max"] = max(probe_times["slow"])
            return infos

    def _maybe_sample_disk(
        self, discovered: List[Dict[str, Any]], settings: Optional[Any],
    ) -> int:
        """#2757：设备 ``/data`` 容量低频采样（时间门控 + 按 serial 缓存）。

        采集频率与心跳频率解耦——``STP_DEVICE_DISK_SAMPLE_INTERVAL_SECONDS``
        （默认 300s，0/负=关闭）节流；缓存值每拍随 payload 上送（控制面
        ``_update_if_not_none`` 幂等更新）。589 台 fleet 规模下 per-device
        ``df`` 必须低频，且只探测 ``adb_state=device`` 的设备。settings 读取
        失败（#2279 降级为 None）＝ 本拍不采样，心跳照常。
        """
        if settings is None:
            return 0
        interval = getattr(
            settings, "stp_device_disk_sample_interval_seconds", 0,
        ) or 0
        if interval <= 0:
            return 0
        now = time.monotonic()
        if now < self._next_disk_sample_monotonic:
            return 0
        self._next_disk_sample_monotonic = now + interval
        probe_targets = [
            dev["serial"] for dev in discovered
            if dev.get("adb_state") == "device"
        ]
        if not probe_targets:
            return 0
        with ThreadPoolExecutor(
            max_workers=min(len(probe_targets), _DEVICE_PROBE_MAX_WORKERS),
            thread_name_prefix="hb-disk",
        ) as pool:
            futures = {
                serial: pool.submit(
                    device_discovery.collect_device_disk, self._adb_path, serial,
                )
                for serial in probe_targets
            }
            for serial, future in futures.items():
                try:
                    self._disk_by_serial[serial] = future.result()
                except Exception:
                    logger.debug(
                        "device_disk_sample_failed serial=%s", serial, exc_info=True,
                    )
        logger.info(
            "device_disk_sampled devices=%d interval=%ss", len(probe_targets), interval,
        )
        return len(probe_targets)

    def _maybe_auto_reconnect_offline(
        self, devices_list: List[Dict[str, Any]], settings: Optional[Any],
    ) -> None:
        """#2754 自愈半边：批量 offline（adbd 会话陈旧）时 ``adb reconnect offline``。

        门控全部从严，**默认关**（``STP_ADB_RECONNECT_AUTO=1`` 显式启用，同 #160
        的 ``STP_ADB_AUTO_REPAIR`` opt-in 形态）：

        - 触发条件 = offline ≥ 2 且 ≥ 已发现设备的一半（.81 实证形态 15/16）——
          单台 offline 留给逐单诊断；`reconnect offline` 本身只作用于 offline 设备；
        - **连续 2 拍**满足才触发（躲瞬时抖动），恢复健康即清零；
        - 冷却 ``STP_ADB_RECONNECT_COOLDOWN_SECONDS``（默认 600s，与 #160 同款
          节奏钳制——0/负值钳到下限 + WARNING）。

        与 #160 的关键差别：**不要求 active_count == 0**——offline 设备本就不在
        服务 job，reconnect 不重启 server、不打扰其它设备的在途会话；而链段交接
        的批量掉线恰恰发生在任务流动期，等空闲窗口会永远等不到。
        """
        if settings is None or not settings.adb_reconnect_auto_enabled:
            return
        offline_count = sum(
            1 for d in devices_list if d.get("adb_state") == "offline"
        )
        total = len(devices_list)
        mass_offline = total > 0 and offline_count >= 2 and offline_count * 2 >= total
        if not mass_offline:
            self._mass_offline_ticks = 0
            return
        self._mass_offline_ticks += 1
        if self._mass_offline_ticks < 2:
            logger.info(
                "adb_mass_offline_detected offline=%d total=%d "
                "(tick 1/2 — 等下一拍确认非瞬时抖动)",
                offline_count, total,
            )
            return
        now = time.monotonic()
        if now - self._last_reconnect_offline_at < self._reconnect_cooldown:
            logger.info(
                "adb_reconnect_offline_suppressed_cooldown offline=%d "
                "next_in=%.0fs",
                offline_count,
                self._reconnect_cooldown - (now - self._last_reconnect_offline_at),
            )
            return
        self._last_reconnect_offline_at = now
        self._mass_offline_ticks = 0
        # reconnect offline 对多设备可达数十秒——放后台线程，不拖慢心跳主循环；
        # 结果（恢复与否）由下一拍 device_discovery 自然反映，无需在此回读。
        threading.Thread(
            target=device_discovery.adb_reconnect_offline,
            args=(self._adb_path,),
            name="adb-reconnect-offline",
            daemon=True,
        ).start()
        logger.warning(
            "adb_reconnect_offline_triggered offline=%d total=%d "
            "(#2754 自愈半边；恢复情况看下一拍 adb_state)",
            offline_count, total,
        )

    def _read_heartbeat_settings_safe(self):
        """读 `HeartbeatSettings`；失败返回 `None` 并记 ERROR 栈（**不抛**）——#2279。

        心跳是 Agent 生命线：某个**可选**旋钮（ADB 自动修复冷却、节奏钳制区间）
        取值非法，不应导致**整个 tick 不发心跳**。
        与 #2014（`local_disk_monitor._next_wait_seconds`）同法：兜住配置异常、
        记 ERROR（含栈）而非 debug，退化为「该可选项不启用」后心跳照常上报；
        配置修好后下次 `reload_config` 自动恢复。
        """
        try:
            return get_heartbeat_settings()
        except Exception:  # noqa: BLE001 — 配置非法不得中断心跳（#2279）
            logger.exception(
                "heartbeat_settings_unavailable: 本拍跳过依赖 Settings 的可选项，"
                "心跳继续（#2279；修正对应 env 后 reload_config 即恢复）",
            )
            return None

    def _tick(self) -> None:
        """Single heartbeat cycle: discover → compute capacity/health → HTTP POST (authoritative) → WS push (display-only)."""
        devices_list = []
        reconnected_serials: List[str] = []
        discovered_serials: set[str] = set()
        # #2279：本拍**一次性**读取 Settings，且**读取失败不得中断心跳**。
        #
        # #2086 把「读配置」从构造时改为每 tick 读（`reset_agent_settings_caches()`
        # 后新值即时生效，这是刻意的）。但 `HeartbeatSettings` 对**非数值**输入保持
        # 严格（`_clamp_positive_seconds` 只钳「数值合法但语义非法」的 0/负值，
        # 非数值原样返回 → pydantic 抛 `ValidationError`）。于是重载后只要某个
        # **数值**旋钮（如 `STP_HEARTBEAT_INTERVAL_MIN`）是非数值，且主机存在 ADB
        # fork server 冲突，下面的条件表达式就会抛 → `_safe_tick` 吞掉 →
        # **该 tick 完全不发心跳**（`send_heartbeat` 在本函数更靠后），而进程仍活着
        # ——表现为静默掉线。
        #
        # 处置：把 Settings 读取收敛到**一处**并兜住异常，退化为 `None`；调用点按
        # 「读不到 = 不启用该可选项」处理。心跳是 Agent 的**生命线**，其可用性
        # 不得依赖某个**可选**修复旋钮的取值是否合法。
        heartbeat_settings = self._read_heartbeat_settings_safe()
        # 慢指标采样窗口逐拍从 Settings 取（#2086 热重载同路径）。#2279 语义在此
        # 取「不节流」方向退化：settings 读不到 → 每拍采集（改造前行为），
        # 慢指标是页面必采项，宁可不降频也不能丢新鲜度。
        self._slow_sample_interval = (
            heartbeat_settings.stp_device_info_sample_interval_seconds
            if heartbeat_settings is not None else 0
        )
        try:
            with self._phase("discover"):
                discovered = device_discovery.discover_devices(self._adb_path)
            with self._phase("probe_total"):
                infos = self._collect_device_infos(discovered)
            disk_started = time.monotonic()
            self._disk_due_count = self._maybe_sample_disk(discovered, heartbeat_settings)
            if self._disk_due_count and self._tick_phases is not None:
                self._tick_phases["disk_sample"] = time.monotonic() - disk_started
            usb_devpaths = scan_usb_devpaths_by_serial()
            for idx, dev in enumerate(discovered):
                info = infos[idx]
                discovered_serials.add(dev["serial"])
                disk = self._disk_by_serial.get(dev["serial"]) or {}
                usb_devpath = usb_devpaths.get(dev["serial"])
                device_data = {
                    "serial": dev["serial"],
                    "model": dev.get("model"),
                    "product": dev.get("product"),
                    "state": dev["adb_state"],
                    "adb_state": info.get("adb_state", dev.get("adb_state", "unknown")),
                    "adb_connected": info.get("adb_connected", False),
                    "battery_level": info.get("battery_level"),
                    "temperature": info.get("temperature"),
                    "usb_current_max_ma": info.get("usb_current_max_ma"),
                    "usb_power_type": info.get("usb_power_type"),
                    "network_latency": info.get("network_latency"),
                    "network_latency_probed": bool(info.get("network_latency_probed", False)),
                    "build_display_id": info.get("build_display_id"),
                    "platform": info.get("platform"),
                    # #2757：最近一次采样的 /data 容量（低频采样 + 缓存，每拍带上）
                    "disk_total": disk.get("disk_total"),
                    "disk_used": disk.get("disk_used"),
                }
                if usb_devpath:
                    device_data["usb_devpath"] = usb_devpath
                devices_list.append(device_data)
                previous_connected = self._last_adb_connected_by_serial.get(dev["serial"])
                current_connected = bool(info.get("adb_connected", False))
                if previous_connected is False and current_connected is True:
                    reconnected_serials.append(dev["serial"])
                self._last_adb_connected_by_serial[dev["serial"]] = current_connected
                logger.info(
                    f"device_collected: {dev['serial']}, "
                    f"adb_connected={info.get('adb_connected')}, "
                    f"network_latency={info.get('network_latency')}, "
                    f"battery={info.get('battery_level')}, temp={info.get('temperature')}"
                )

            missing_serials = [
                serial
                for serial, was_connected in self._last_adb_connected_by_serial.items()
                if was_connected is True and serial not in discovered_serials
            ]
            for serial in missing_serials:
                self._last_adb_connected_by_serial[serial] = False
                logger.info(
                    "device_missing_from_discovery serial=%s marking_adb_connected_false",
                    serial,
                )
            logger.debug(f"discovered_{len(devices_list)}_devices")
        except Exception as e:
            logger.warning(f"device_discovery_failed: {e}")

        for serial in reconnected_serials:
            if serial not in self._pending_reconnected_serials:
                self._pending_reconnected_serials.append(serial)

        with self._devices_lock:
            self._latest_devices = devices_list

        prepare_started = time.monotonic()
        versions = self._catalog_versions() if self._catalog_versions else {}

        # ADR-0019 Phase 3c: 结构化 capacity/health（一次采集，两处复用）
        from .capacity_reporter import compute_capacity
        from .system_monitor import collect_system_stats

        system_stats = collect_system_stats()
        system_stats["heartbeat_timing"] = self._timing.snapshot(
            slow_due=self._last_slow_due_count,
            disk_due=self._last_disk_due_count,
        )
        if self._get_outbox_counts:
            try:
                system_stats.update(self._get_outbox_counts())
            except Exception as exc:
                logger.debug("outbox_counts_failed: %s", exc)
        # ADR-0025 Sprint 2: 归档指标作为嵌套 archive 段（archive-status 端点读
        # host.extra['archive']）；未配置时回调返回 None → 不写该段。
        if self._get_archive_metrics:
            try:
                archive_metrics = self._get_archive_metrics()
                if archive_metrics:
                    system_stats["archive"] = archive_metrics
            except Exception as exc:
                logger.debug("archive_metrics_failed: %s", exc)
        # ADR-0026 P0: OperationScheduler concurrency → extra.operations
        if self._get_operation_stats:
            try:
                ops = self._get_operation_stats()
                if ops:
                    system_stats["operations"] = ops
            except Exception as exc:
                logger.debug("operation_stats_failed: %s", exc)
        # ADR-0064 D5：非阻塞快照；NFS 探针挂起时立即返回并标 probe_stale。
        mount_gen, mount_points, mount_status = self._snapshot_current_mounts()

        active_count = self._get_active_job_count() if self._get_active_job_count else 0
        active_device_count = self._get_active_device_count() if self._get_active_device_count else 0

        # #160: 多 ADB fork-server 并存会把 USB 设备拆分，Agent 只能看到默认端口
        # 那部分。这里只检测并告警（默认不自动杀 server，避免打断在跑 Job）；
        # STP_ADB_AUTO_REPAIR=1 且无活动 Job 时按冷却间隔自动收敛。
        adb_server_conflict = False
        conflicting_ports: List[Optional[int]] = []
        try:
            desired_port = device_discovery.get_adb_server_port()
            for server in device_discovery.list_adb_fork_servers():
                if server.get("port") != desired_port:
                    conflicting_ports.append(server.get("port"))
            adb_server_conflict = bool(conflicting_ports)
            if adb_server_conflict:
                logger.warning(
                    "adb_multiple_servers detected conflicting_ports=%s desired_port=%s",
                    conflicting_ports, desired_port,
                )
        except Exception as exc:
            logger.debug("adb_server_conflict_detect_failed: %s", exc)

        if (
            adb_server_conflict
            and heartbeat_settings is not None
            and heartbeat_settings.adb_auto_repair_enabled
            and active_count == 0
        ):
            now = time.monotonic()
            if now - self._last_adb_repair_at >= self._adb_repair_cooldown:
                try:
                    repair_result = device_discovery.ensure_single_adb_server(
                        self._adb_path
                    )
                    self._last_adb_repair_at = now
                    logger.info(
                        "adb_auto_repair_done killed_ports=%s started=%s",
                        [server.get("port") for server in repair_result.get("killed", [])],
                        repair_result.get("started"),
                    )
                except Exception as exc:
                    logger.warning("adb_auto_repair_failed: %s", exc)

        # #2754 / ADR-0037 D9.7：批量 offline 自愈。接入 self_heal_coordinator 时走
        # D9.7 同构空闲窗互斥门闸 + boot_id 持久化熔断；未接入时保留旧单测兼容路径。
        tick_snapshot_monotonic = time.monotonic()
        coordinator_sh = getattr(self, "_self_heal_coordinator", None)
        if coordinator_sh is not None:
            coordinator_sh.maybe_trigger_adb_reconnect_offline(
                enabled=bool(
                    heartbeat_settings is not None
                    and getattr(heartbeat_settings, "adb_reconnect_auto_enabled", False)
                ),
                devices_list=devices_list,
                cooldown_seconds=self._reconnect_cooldown,
                active_jobs=active_count,
                active_devices=active_device_count,
                snapshot_monotonic=tick_snapshot_monotonic,
                poll_interval=self._poll_interval,
            )
        else:
            self._maybe_auto_reconnect_offline(devices_list, heartbeat_settings)

        online_healthy = sum(
            1 for d in devices_list
            if d.get("adb_connected") is True
            and d.get("adb_state") not in ("offline", "unknown", "")
        )
        total_devices = len(devices_list)

        # lsusb 对照计数：物理 USB 侧枚举到的疑似 Android 设备数（+ root hub 数，
        # #2902 空树判据的基线）。与上面的 online_healthy（adb devices 口径）并排
        # 展示，差值暴露「设备在 USB 上但 ADB 看不到」。失败返回 None（显示未知而
        # 非 0），不影响心跳主流程。
        try:
            usb_device_count, usb_root_hub_count = (
                device_discovery.count_usb_devices_and_root_hubs()
            )
        except Exception as exc:
            logger.debug("usb_device_count_failed: %s", exc)
            usb_device_count, usb_root_hub_count = None, None
        if usb_device_count is not None and usb_device_count != online_healthy:
            logger.info(
                "usb_adb_device_mismatch usb=%s adb_online_healthy=%s total_adb=%s",
                usb_device_count, online_healthy, total_devices,
            )

        # #2902：L2/L4 分辨信号——sysfs 里暴露 ADB 接口（ff:42）的设备数。
        # 与 adb_state_counts.device 的差集 = L2（adb server 漏项）；接口数为 0
        # 而 USB n > 0 = L4（设备侧无 ADB 接口）。纯只读，不参与槽位计算。
        try:
            adb_interface_count = device_discovery.count_adb_interface_devices()
        except Exception as exc:
            logger.debug("adb_interface_count_failed: %s", exc)
            adb_interface_count = None

        # #2902：L3——`adb devices` 的 state 分桶（device/offline/unauthorized/other）。
        # 复用本拍已抓到的 devices_list（含 adb_state），不额外调 adb。
        adb_state_counts = device_discovery.bucket_adb_states(devices_list)

        # #2900：内核日志侧的 USB 子系统故障（xHCI 死亡 / 慢性链路劣化）。判据与设备数
        # 口径正交——三例失明场景里 adb/USB 计数全瞎（主机本来就没设备可数），只有内核
        # 日志留痕。poll() 非阻塞（扫描在后台线程），节流 60s，失败不影响心跳主流程。
        try:
            usb_fault_reasons = self._kernel_usb_watch.poll(
                usb_device_count=usb_device_count,
            )
        except Exception as exc:
            logger.debug("kernel_usb_fault_poll_failed: %s", exc)
            usb_fault_reasons = []
        # #2957：通道可用性单独上报。上面的 except 把「判据算不出来」咽成了空 reason
        # 列表，控制面无从分辨「没有故障」与「从没检查过」——这里补的正是第二个事实
        # （取值口径见 kernel_usb_faults.CHANNEL_*）。
        try:
            usb_kernel_log_channel = self._kernel_usb_watch.channel_state()
        except Exception as exc:
            logger.debug("kernel_usb_channel_state_failed: %s", exc)
            usb_kernel_log_channel = None

        # #3918 / ADR-0063 D7：vbus 槽位 USB 在位（纯观测；无映射文件时为 None，不上报）
        try:
            usb_power_slots = read_usb_power_presence()
        except Exception as exc:
            logger.debug("usb_power_presence_failed: %s", exc)
            usb_power_slots = None
        try:
            usb_power_isolated = read_usb_power_isolation(install_dir=str(BASE_DIR))
        except Exception as exc:
            logger.debug("usb_power_isolation_failed: %s", exc)
            usb_power_isolated = None

        # S1：零权限 sysfs 级联 Hub 拓扑、主控/端口硬件体检与 1h 内核 USB 错误数值计数（纯观测）
        try:
            usb_hub_topology = device_discovery.inspect_usb_hub_topology()
        except Exception as exc:
            logger.debug("usb_hub_topology_failed: %s", exc)
            usb_hub_topology = None
        try:
            usb_controller_health = device_discovery.inspect_usb_controller_health()
        except Exception as exc:
            logger.debug("usb_controller_health_failed: %s", exc)
            usb_controller_health = None
        try:
            usb_kernel_errors_1h = self._kernel_usb_watch.window_summary()
        except Exception as exc:
            logger.debug("usb_kernel_errors_1h_failed: %s", exc)
            usb_kernel_errors_1h = None

        # S4 / ADR-0037 D9：xHCI 主控自动恢复评估与心跳 self_heal 状态上报。
        if coordinator_sh is not None:
            xhci_usb_count = usb_device_count
            xhci_root_hubs = usb_root_hub_count
            other_usb_nodes: Optional[int] = 0
            if (
                usb_device_count == 0
                and usb_root_hub_count is not None
                and usb_root_hub_count > 0
                and total_devices == 0
            ):
                try:
                    xhci_usb_count, xhci_root_hubs, other_usb_nodes = (
                        device_discovery.count_usb_lsusb_summary()
                    )
                except Exception as exc:
                    logger.debug("usb_lsusb_summary_failed: %s", exc)
                    xhci_usb_count, xhci_root_hubs, other_usb_nodes = None, None, None
            try:
                coordinator_sh.maybe_trigger_xhci_rebind(
                    enabled=bool(
                        heartbeat_settings is not None
                        and getattr(heartbeat_settings, "xhci_auto_rebind_enabled", False)
                    ),
                    whitelist=(
                        getattr(heartbeat_settings, "xhci_auto_rebind_hosts", frozenset())
                        if heartbeat_settings is not None
                        else frozenset()
                    ),
                    usb_device_count=xhci_usb_count,
                    usb_root_hub_count=xhci_root_hubs,
                    other_usb_nodes=other_usb_nodes,
                    discovered_devices=total_devices,
                    active_jobs=active_count,
                    active_devices=active_device_count,
                    snapshot_monotonic=tick_snapshot_monotonic,
                    poll_interval=self._poll_interval,
                )
            except Exception as exc:
                logger.debug("xhci_self_heal_eval_failed: %s", exc)
            try:
                system_stats["self_heal"] = coordinator_sh.snapshot()
            except Exception as exc:
                logger.debug("self_heal_snapshot_failed: %s", exc)

        response = None
        for attempt in range(3):
            if attempt > 0:
                mount_gen, mount_points, mount_status = self._snapshot_current_mounts()
            artifact_digest = self._resolve_artifact_digest()
            cap_result = compute_capacity(
                active_job_count=active_count,
                active_device_count=active_device_count,
                online_healthy_devices=online_healthy,
                total_devices=total_devices,
                system_stats=system_stats,
                mount_status=mount_status,
                adb_server_conflict=adb_server_conflict,
                usb_device_count=usb_device_count,
                adb_interface_count=adb_interface_count,
                adb_state_counts=adb_state_counts,
                usb_root_hub_count=usb_root_hub_count,
                usb_fault_reasons=usb_fault_reasons,
                usb_kernel_log_channel=usb_kernel_log_channel,
                # #3092：启动期常量——守卫降级时让「第二个实例可能静默叠加」随心跳可见
                single_instance_degraded=single_instance_guard_degraded(),
                usb_power_slots=usb_power_slots,
                usb_power_isolated=usb_power_isolated,
                usb_hub_topology=usb_hub_topology,
                usb_kernel_errors_1h=usb_kernel_errors_1h,
                usb_controller_health=usb_controller_health,
            )
            with self._mount_points_lock:
                if mount_gen != self._mount_points_generation:
                    continue
                with self._capacity_lock:
                    self._effective_slots = cap_result.get("capacity", {}).get(
                        "effective_slots", 0
                    )
            if self._tick_phases is not None:
                self._tick_phases["prepare"] = time.monotonic() - prepare_started
            catalog_ver = versions.get("script_catalog_version", "")
            cap_payload = cap_result.get("capacity")
            health_payload = cap_result.get("health")
            with self._phase("http"):
                with bind_heartbeat_stale_check(
                    lambda gen=mount_gen: self._is_mount_generation_stale(gen),
                    dispatch_gate=getattr(self, "_dispatch_gate", None),
                ):
                    with self._mount_points_lock:
                        if mount_gen != self._mount_points_generation:
                            continue
                    usbnet_fields: Dict[str, Any] = {}
                    if self._get_usbnet_heartbeat_fields is not None:
                        try:
                            usbnet_fields = dict(self._get_usbnet_heartbeat_fields() or {})
                        except Exception as exc:
                            logger.debug("usbnet_heartbeat_probe_failed: %s", exc)
                    hb_caps = usbnet_fields.get("capabilities") or AGENT_CAPABILITIES
                    response = send_heartbeat(
                        self._api_url,
                        self._host_id,
                        mount_points,
                        host_info=self._host_info,
                        devices=devices_list,
                        script_catalog_version=catalog_ver,
                        capacity=cap_payload,
                        health=health_payload,
                        agent_instance_id=self._agent_instance_id,
                        boot_id=self._boot_id,
                        agent_version=self._agent_version,
                        agent_code_revision=self._agent_code_revision,
                        agent_artifact_digest=artifact_digest,
                        system_stats=system_stats,
                        mount_status=mount_status,
                        capabilities=hb_caps,
                        usbnet_max_devices=usbnet_fields.get("usbnet_max_devices"),
                        usbnet_min_allowed_iat_by_egress=usbnet_fields.get(
                            "usbnet_min_allowed_iat_by_egress"
                        ),
                    )
            with self._mount_points_lock:
                if mount_gen != self._mount_points_generation:
                    continue
            break
        else:
            logger.info("heartbeat_tick_superseded_by_mount_reload")
            return
        if response and response.get("script_catalog_outdated") and self._on_scripts_outdated:
            try:
                self._on_scripts_outdated()
            except Exception as exc:
                logger.warning("script_catalog_refresh_failed: %s", exc)

        # ADR-0026 P0: close the backpressure loop — honour server interval hint.
        if isinstance(response, dict):
            if coordinator_sh is not None:
                try:
                    coordinator_sh.update_control_plane_hints(
                        host_ledger_device_rows=response.get("host_ledger_device_rows"),
                        in_maintenance=response.get("in_maintenance"),
                    )
                except Exception as exc:
                    logger.debug("self_heal_hints_update_failed: %s", exc)
            hint = response.get("heartbeat_interval_seconds")
            bp = response.get("backpressure")
            if hint is None and isinstance(bp, dict):
                hint = bp.get("heartbeat_interval_seconds")
            if isinstance(hint, (int, float)) and not isinstance(hint, bool):
                suggested = float(hint)
                clamped = max(
                    self._min_poll_interval,
                    min(self._max_poll_interval, suggested),
                )
                if abs(clamped - self._poll_interval) >= 0.5:
                    logger.info(
                        "heartbeat_interval_adjusted from=%.1f to=%.1f",
                        self._poll_interval, clamped,
                    )
                    self._poll_interval = clamped
            # ADR-0026 P2-2: honour log_rate_limit from backpressure hint.
            if isinstance(bp, dict) and "log_rate_limit" in bp:
                raw_limit = bp.get("log_rate_limit")
                limit: Optional[int]
                if raw_limit is None or raw_limit == "":
                    limit = None
                else:
                    try:
                        limit = int(raw_limit)
                    except (TypeError, ValueError):
                        limit = None
                if self._on_log_rate_limit is not None:
                    try:
                        self._on_log_rate_limit(limit)
                    except Exception as exc:
                        logger.warning("log_rate_limit_callback_failed: %s", exc)
                elif self._sio_client is not None and hasattr(
                    self._sio_client, "set_log_rate_limit"
                ):
                    self._sio_client.set_log_rate_limit(limit)

        if self._on_return_state is not None:
            try:
                self._on_return_state(response, devices_list)
            except Exception:
                logger.exception("return_state_callback_failed")

        if self._on_usbnet_response is not None:
            try:
                self._on_usbnet_response(response, devices_list)
            except Exception:
                logger.exception("usbnet_response_callback_failed")

        if response and self._pending_reconnected_serials and self._on_devices_reconnected:
            serials = list(self._pending_reconnected_serials)
            try:
                with self._phase("reconnect"):
                    recovery_settled = self._on_devices_reconnected(serials)
            except Exception as exc:
                logger.warning("device_reconnect_callback_failed: %s", exc)
                recovery_settled = False
            if recovery_settled is False:
                # #1009: 恢复需要但本次失败——保留待恢复标记，下一个心跳 tick
                # 自动重试（无需再次拔插设备）。
                logger.warning(
                    "device_reconnect_recovery_incomplete serials=%d — "
                    "retrying on next heartbeat", len(serials),
                )
            else:
                self._pending_reconnected_serials.clear()

        # WS push 复用同一份 stats（不再重复 collect_system_stats / check_mounts）
        if self._sio_client and self._sio_client.connected:
            try:
                stats = dict(system_stats)
                stats["devices"] = devices_list
                stats["mount_status"] = mount_status
                with bind_heartbeat_stale_check(
                    lambda gen=mount_gen: self._is_mount_generation_stale(gen),
                    dispatch_gate=getattr(self, "_dispatch_gate", None),
                ):
                    with self._mount_points_lock:
                        ws_stale = mount_gen != self._mount_points_generation
                    if not ws_stale:
                        self._sio_client.send_heartbeat(stats)
                        logger.debug("heartbeat_ws_push_sent")
            except Exception as e:
                logger.debug("heartbeat_ws_push_failed: %s", e)
