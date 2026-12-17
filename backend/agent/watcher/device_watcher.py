"""DeviceLogWatcher — per-device 编排器。

把 InotifydSource (上游事件源) + EventBatcher (聚合) + SignalEmitter (持久化)
组装成一个完整的"单设备 watcher"。是 LogWatcherManager 在阶段 5 接入的真实
Worker（替换 manager.py 的 stub capability="stub"）。

职责（KISS）：
    - start()：启动 SignalEmitter（无 IO）→ EventBatcher 后台线程 → InotifydSource Popen
    - stop(drain, timeout)：先停 source（断上游）→ batcher.stop(drain) → 收尾 stats
    - stats：暴露 batcher.stats 与 capability，供 Manager.WatcherHandle 持续抓取

不在本类职责（明确边界）：
    - 文件 pull / artifact 上传（阶段 5 LogPuller 负责，本期 emit 时 artifact_uri=None）
    - 网络 outbox 上送（OutboxDrainer 进程级单例处理）
    - AEE db_history 初筛（AeeDbHistoryReconciler + aee/processor；见 job_session._maybe_start_aee_reconciler）
    - 重连：source 掉线由 DeviceLogWatcher 内部 watchdog 监控？—— 留待阶段 5 决策；
      当前阶段 source 死了即视为 watcher 不可用，由 Manager 阶段 5 决定如何处理

线程模型：
    - inotifyd 读线程（InotifydSource 内部）→ 调用 batcher.add_event
    - flusher 线程（EventBatcher 内部）→ 调用 _on_batch_emit / _on_immediate_emit
    - on_emit_* 内部 SignalEmitter.emit() 是线程安全的（持锁分配 seq_no）

容错：
    - SignalEmitter.emit() 抛 ContractViolation：记日志丢弃，不打断本批后续条目
    - 其它异常向上冒泡到 EventBatcher，由 batcher 的 try/except 兜底（已实现）
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .batcher  import DEFAULT_IMMEDIATE_CATEGORIES, BatcherStats, EventBatcher
from ..contracts.watcher_contracts import ContractViolation
from .emitter  import SignalEmitter
from .exceptions import WatcherStartError
from .policy   import WatcherPolicy
from .puller   import LogPuller, PullerStats
from .sources  import InotifydSource, ProbeResult, WatcherCapability, WatcherEvent
from ..aee.scan_scope import metadata_occurrence_key

logger = logging.getLogger(__name__)

# #1049：InotifydSource 退出（EOF/进程被杀）后必须由上层退避重连。
_SOURCE_RECONNECT_MAX_DELAY_SECONDS = 60.0


@dataclass
class WatcherStats:
    """per-DeviceLogWatcher 累计统计。

    覆盖 manager.WatcherHandle.stats 期望的 5 个字段，并补充 batcher / puller 内部细分。
    """

    events_total: int = 0
    events_dropped: int = 0          # 队列满 / contract 违规 / emit 异常
    pulls_ok: int = 0                # LogPuller 成功 pull 的次数
    pulls_failed: int = 0            # LogPuller 失败（含 oversized）的次数
    signals_emitted: int = 0
    immediate_emits: int = 0
    batch_emits: int = 0
    source_restarts: int = 0         # #1049：inotifyd 源退出后的成功重连次数
    # #2886：无消费方（未接线/自关闭停摆）时被消费的 UNIVIEW 唤醒事件数。
    # 随 summary.watcher_stats 回流平台——UNIVIEW 覆盖归零在此字段前是纯 debug 静默。
    unisoc_wake_no_consumer: int = 0

    @classmethod
    def from_batcher(
        cls,
        b: BatcherStats,
        *,
        dropped_extra: int = 0,
        puller: Optional[PullerStats] = None,
        source_restarts: int = 0,
        unisoc_wake_no_consumer: int = 0,
    ) -> "WatcherStats":
        pulls_ok = puller.pulls_ok if puller else 0
        pulls_failed = (
            (puller.pulls_failed + puller.pulls_oversized + puller.submits_dropped)
            if puller else 0
        )
        return cls(
            events_total=b.events_total,
            events_dropped=b.events_deduped + dropped_extra,
            pulls_ok=pulls_ok,
            pulls_failed=pulls_failed,
            signals_emitted=b.signals_total,
            immediate_emits=b.immediate_emits,
            batch_emits=b.batch_emits,
            source_restarts=source_restarts,
            unisoc_wake_no_consumer=unisoc_wake_no_consumer,
        )

    def to_dict(self) -> Dict[str, int]:
        return {
            "events_total":    self.events_total,
            "events_dropped":  self.events_dropped,
            "pulls_ok":        self.pulls_ok,
            "pulls_failed":    self.pulls_failed,
            "signals_emitted": self.signals_emitted,
            "immediate_emits": self.immediate_emits,
            "batch_emits":     self.batch_emits,
            "source_restarts": self.source_restarts,
            "unisoc_wake_no_consumer": self.unisoc_wake_no_consumer,
        }


class DeviceLogWatcher:
    """单设备 Watcher Worker。一个 Job 一个实例，由 LogWatcherManager 创建/销毁。"""

    def __init__(
        self,
        *,
        adb_path: str,
        local_db,
        host_id: str,
        serial: str,
        job_id: int,
        policy: WatcherPolicy,
        capability: WatcherCapability,
        probe_result: Optional[ProbeResult] = None,
        puller: Optional[LogPuller] = None,
        aee_reconciler_active: bool = False,
        fencing_token: str = "test:fencing",
        agent_instance_id: str = "test-agent",
        plan_run_id: Optional[int] = None,
        api_url: str = "",
        agent_secret: str = "",
    ) -> None:
        self._adb_path = str(adb_path)
        self._host_id = str(host_id)
        self._serial  = str(serial)
        self._job_id  = int(job_id)
        self._policy  = policy
        self._capability = capability
        self._probe_result = probe_result
        self._puller = puller   # 5B1: immediate 路径富化，None = 直接 emit
        # M0/PR #2: 当 AeeDbHistoryReconciler 由 JobSession 启动时,本 watcher 跳过
        # AEE/VENDOR_AEE 的 emit/pull/ArtifactUploader,仅在 db_history 更新时唤醒
        # reconciler(由 reconciler diff db_history 后定向拉取对应的 db.* 目录)。
        self._aee_reconciler_active = bool(aee_reconciler_active)
        self._aee_wake: Optional[Callable[[], None]] = None
        # #1998 P2 实时性：UNIVIEW inotifyd 事件 → reconciler.wake() 的回调，
        # 由 JobSession 在 UnisocUniviewReconciler 启动成功后注入（见
        # set_unisoc_wake）。None = 未接线，UNIVIEW 事件仍被消费（不 emit）。
        self._unisoc_wake: Optional[Callable[[], None]] = None
        self._fencing_token = str(fencing_token)
        self._agent_instance_id = str(agent_instance_id)
        self._plan_run_id = plan_run_id
        self._api_url = str(api_url or "")
        self._agent_secret = str(agent_secret or "")

        # SignalEmitter：持久化 → outbox（OutboxDrainer 异步上送）
        self._emitter = SignalEmitter(
            local_db=local_db,
            job_id=self._job_id,
            host_id=self._host_id,
            device_serial=self._serial,
            fencing_token=self._fencing_token,
            agent_instance_id=self._agent_instance_id,
        )

        # EventBatcher：聚合 + 路由
        self._batcher = EventBatcher(
            on_emit_immediate=self._on_immediate,
            on_emit_batch=self._on_batch,
            batch_interval_seconds=policy.batch_interval_seconds,
            batch_max_events=policy.batch_max_events,
            queue_maxsize=policy.event_queue_maxsize,
            immediate_categories=set(DEFAULT_IMMEDIATE_CATEGORIES),
        )

        # InotifydSource：上游订阅（capability=polling 时不启动）
        self._source: Optional[InotifydSource] = None
        if capability in (WatcherCapability.INOTIFYD_ROOT, WatcherCapability.INOTIFYD_SHELL):
            # 仅订阅 probe 出可访问的分类，避免 inotifyd 因不可读目录直接退出
            paths_subset = self._build_subscribed_paths()
            if paths_subset:
                self._source = InotifydSource(
                    adb_path=self._adb_path,
                    serial=self._serial,
                    paths_by_category=paths_subset,
                    on_event=self._batcher.add_event,
                )

        # 内部状态
        self._started = False
        self._stopped = False
        self._extra_dropped = 0     # SignalEmitter contract 违规等导致的额外丢弃
        # #2886：无消费方时被消费的 UNIVIEW 事件计数（进 stats → summary 回流平台）
        self._unisoc_wake_no_consumer = 0

        # #1049：源监督（观察 is_running()，退出后退避重连）
        self._supervisor_thread: Optional[threading.Thread] = None
        self._supervisor_stop = threading.Event()
        self._source_restarts = 0
        self._source_unavailable_since: Optional[datetime] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def job_id(self) -> int:
        return self._job_id

    @property
    def serial(self) -> str:
        return self._serial

    @property
    def capability(self) -> WatcherCapability:
        return self._capability

    @property
    def emitter(self) -> SignalEmitter:
        """暴露内部 SignalEmitter,供 AeeDbHistoryReconciler 共享同一 seq_no 序列(M0/PR #2)."""
        return self._emitter

    @property
    def aee_reconciler_active(self) -> bool:
        return self._aee_reconciler_active

    def set_aee_reconciler_active(self, active: bool) -> None:
        """M0/PR #2(C-3):公开切换 reconciler 接管标记。

        JobSession 在 reconciler.start() 失败回滚时调用 set_aee_reconciler_active(False),
        让本 watcher 恢复 inotifyd 直接 emit AEE/VENDOR_AEE — 否则 emit 被关闭且
        reconciler 又没跑,崩溃信号会静默丢失。bool 赋值在 CPython 下原子,无需加锁。
        """
        self._aee_reconciler_active = bool(active)

    def set_aee_wake(self, callback: Optional[Callable[[], None]]) -> None:
        """注入/清除 AEE/VENDOR_AEE db_history → AeeDbHistoryReconciler.wake() 回调。

        JobSession 在 AeeDbHistoryReconciler 启动成功后注入；回滚/自关闭/退出时传
        None 清除（与 set_unisoc_wake 对称）。回调抛异常不允许打断事件消费。
        """
        self._aee_wake = callback

    def set_unisoc_wake(self, callback: Optional[Callable[[], None]]) -> None:
        """#1998 P2 实时性：注入/清除 UNIVIEW → reconciler.wake() 回调。

        JobSession 在 UnisocUniviewReconciler 启动成功后注入；回滚/自关闭时传
        None 清除（与 set_aee_reconciler_active(False) 同位对称）。回调抛异常
        不允许打断事件消费（_route_unisoc_wake 内已兜底）。
        """
        self._unisoc_wake = callback

    def _route_unisoc_wake(self, event: WatcherEvent) -> bool:
        """UNIVIEW 事件只作 reconciler 唤醒，恒不 emit/pull（#1998）。

        展锐信号/DLE 的唯一写入方是 UnisocUniviewReconciler（状态机与幂等键都在
        其 tick 内）；inotifyd 提前知道「uniview 根有动静」的唯一正确动作是把
        reconciler 的下一拍提前。返回 True = 事件已被本路由消费。
        """
        if event.category != "UNIVIEW":
            return False
        wake = self._unisoc_wake
        if wake is not None:
            try:
                wake()
            except Exception:
                logger.exception(
                    "unisoc_wake_callback_failed serial=%s job=%d",
                    self._serial, self._job_id,
                )
        else:
            # #2886：无消费方（reconciler 未接线或已自关闭停摆）时，本 job 的
            # UNIVIEW 覆盖归零——此前只有 debug 一行，#806 的可见性兜底对这条
            # 路径结构性无效（它复位的是 AEE/VENDOR_AEE 的 emit 抑制位）。
            # 出口＝首见 WARNING（运维可 grep）+ 计数进 stats（随 summary 回流平台）。
            self._unisoc_wake_no_consumer += 1
            if self._unisoc_wake_no_consumer == 1:
                logger.warning(
                    "unisoc_wake_no_consumer serial=%s job=%d path=%s "
                    "no UNIVIEW producer for this job (reconciler unwired or "
                    "self-shutdown); subsequent events only counted",
                    self._serial, self._job_id, getattr(event, "path", None),
                )
            else:
                logger.debug(
                    "unisoc_wake_no_consumer serial=%s job=%d count=%d",
                    self._serial, self._job_id, self._unisoc_wake_no_consumer,
                )
        return True

    def _should_emit_inotifyd(self, event: WatcherEvent) -> bool:
        """M0/PR #2: AEE/VENDOR_AEE 在 reconciler 接管期间不由 inotifyd 路径 emit。"""
        if not self._aee_reconciler_active:
            return True
        return event.category not in ("AEE", "VENDOR_AEE")

    def attach_puller(self, puller: LogPuller) -> None:
        """由 LogWatcherManager 在 start() 之前注入 puller。

        不能在 start() 之后调用（启动顺序依赖：puller 必须先于 source 启动）。
        单独暴露此方法是为了解构循环依赖：LogPuller.on_pull_done 指向 watcher._on_pull_done，
        所以必须先构造 watcher，再构造 puller，最后把 puller 装回 watcher。
        """
        if self._started:
            raise RuntimeError(
                f"attach_puller after start() is not allowed (serial={self._serial})"
            )
        self._puller = puller

    @property
    def stats(self) -> WatcherStats:
        return WatcherStats.from_batcher(
            self._batcher.stats,
            dropped_extra=self._extra_dropped,
            puller=self._puller.stats if self._puller is not None else None,
            source_restarts=self._source_restarts,
            unisoc_wake_no_consumer=self._unisoc_wake_no_consumer,
        )

    @property
    def signals_count(self) -> int:
        """SignalEmitter 已分配的 seq_no 总数（≈ 已落 outbox 的 signal 总数）。

        与 stats.signals_emitted 的差别：
          - signals_emitted 来自 batcher；只统计 batcher 调到了 _on_immediate / _on_batch 的次数
          - signals_count 来自 emitter；ContractViolation 时 batcher 已计数但 emitter 未分配 seq_no
        """
        # SignalEmitter.next_seq_preview 是"下一个将分配"的 seq_no；当前已分配 = preview - 1
        return max(0, self._emitter.next_seq_preview - 1)

    def start(self) -> None:
        """启动 puller（若有）→ batcher → source。重复 start 为 no-op。

        失败语义（硬失败）：
            source.start() 抛异常时：
              1. 回滚 batcher（stop drain=False），避免留下孤儿后台线程
              2. 回滚 puller（stop drain=False），避免 worker 孤儿
              3. _started 保持 False（允许上层决策后再重试 / 切降级）
              4. 抛 WatcherStartError(code="source_start_failed") 让 LogWatcherManager
                 统一按 policy.on_unavailable 决策；**绝不出现"manager 认为活跃但 source
                 实际没起来"的假活跃状态**（见阶段 5 风险收口）
        """
        if self._started:
            return

        if self._puller is not None:
            self._puller.start()
        self._batcher.start()
        try:
            if self._source is not None:
                self._source.start()
        except Exception as exc:
            # 回滚已启动的 batcher + puller，避免孤儿线程
            try:
                self._batcher.stop(drain=False, timeout=1.0)
            except Exception:
                logger.exception(
                    "device_log_watcher_rollback_batcher_failed serial=%s job=%d",
                    self._serial, self._job_id,
                )
            if self._puller is not None:
                try:
                    self._puller.stop(drain=False, timeout=1.0)
                except Exception:
                    logger.exception(
                        "device_log_watcher_rollback_puller_failed serial=%s job=%d",
                        self._serial, self._job_id,
                    )
            logger.exception(
                "device_log_watcher_source_start_failed serial=%s job=%d",
                self._serial, self._job_id,
            )
            raise WatcherStartError(
                f"source_start_failed serial={self._serial} job={self._job_id}: {exc}",
                code="source_start_failed",
                context={"serial": self._serial, "job_id": self._job_id, "cause": str(exc)[:200]},
            ) from exc

        self._started = True
        logger.info(
            "device_log_watcher_started serial=%s job=%d capability=%s source=%s puller=%s",
            self._serial, self._job_id, self._capability.value,
            "inotifyd" if self._source is not None else "none",
            "on" if self._puller is not None else "off",
        )

        # #1049：源监督线程——inotifyd 长连接退出后自动退避重连
        if self._source is not None:
            self._supervisor_stop.clear()
            self._supervisor_thread = threading.Thread(
                target=self._supervise_source,
                name=f"watcher-source-supervisor-{self._serial}",
                daemon=True,
            )
            self._supervisor_thread.start()

    def stop(self, *, drain: bool = True, timeout: float = 5.0) -> WatcherStats:
        """先停 source（断上游 inotifyd Popen）→ 停 batcher（drain 残余）→ 停 puller（drain pull）。

        顺序重要：
            1. source 停掉 → 不再有新 WatcherEvent 进入 batcher
            2. batcher drain 把残余事件分发完：AEE/VENDOR_AEE → puller.submit，ANR → _safe_emit
            3. puller drain 把 pull 队列排空 → 每个 event 最终 emit 到 outbox
               未完成的 pull 在 puller.stop timeout 后降级为空 enrichment，保证信号不丢

        返回最终 stats（供 Manager.WatcherHandle 回填）。
        """
        if self._stopped:
            return self.stats
        self._stopped = True

        # Phase 0: 停源监督线程（避免与 source.stop 竞争重连）
        self._supervisor_stop.set()
        supervisor, self._supervisor_thread = self._supervisor_thread, None
        if supervisor is not None and supervisor.is_alive():
            supervisor.join(timeout=2.0)

        # Phase 1: 断上游
        if self._source is not None:
            try:
                self._source.stop(timeout=timeout)
            except Exception:
                logger.exception(
                    "device_log_watcher_source_stop_failed serial=%s job=%d",
                    self._serial, self._job_id,
                )

        # Phase 2: drain batcher（同步把残余 pending flush 出去）
        try:
            self._batcher.stop(drain=drain, timeout=timeout)
        except Exception:
            logger.exception(
                "device_log_watcher_batcher_stop_failed serial=%s job=%d",
                self._serial, self._job_id,
            )

        # Phase 3: drain puller（把 pull 队列排空 → emit）
        if self._puller is not None:
            try:
                self._puller.stop(drain=drain, timeout=timeout)
            except Exception:
                logger.exception(
                    "device_log_watcher_puller_stop_failed serial=%s job=%d",
                    self._serial, self._job_id,
                )

        final = self.stats
        logger.info(
            "device_log_watcher_stopped serial=%s job=%d stats=%s",
            self._serial, self._job_id, final.to_dict(),
        )
        return final

    # ------------------------------------------------------------------
    # 源监督（#1049）
    # ------------------------------------------------------------------

    def _next_reconnect_delay(self, attempt: int) -> float:
        """指数退避延迟（attempt 从 0 起），封顶
        ``_SOURCE_RECONNECT_MAX_DELAY_SECONDS``。"""
        base = max(0.05, float(self._policy.inotifyd_reconnect_delay))
        return min(base * (2 ** min(attempt, 8)), _SOURCE_RECONNECT_MAX_DELAY_SECONDS)

    def _supervise_source(self) -> None:
        """观察 ``source.is_running()``，退出后退避重启同一实例。

        InotifydSource.start() 在进程退出后可再次调用（内部检查
        ``poll() is None``）——本线程是它 docstring 约定的「上层观察者」。
        不可用/恢复都会写 warning/info 日志；成功重连计入
        ``stats.source_restarts``（随 watcher_summary 上送控制面）。
        """
        base = max(0.05, float(self._policy.inotifyd_reconnect_delay))
        poll = min(1.0, base)
        attempt = 0
        while not self._supervisor_stop.wait(poll):
            source = self._source
            if source is None:
                return
            if source.is_running():
                if self._source_unavailable_since is not None:
                    logger.info(
                        "inotifyd_source_recovered serial=%s job=%d restarts=%d",
                        self._serial, self._job_id, self._source_restarts,
                    )
                    self._source_unavailable_since = None
                attempt = 0
                continue

            if self._source_unavailable_since is None:
                self._source_unavailable_since = datetime.now(timezone.utc)
                logger.warning(
                    "inotifyd_source_exited serial=%s job=%d — 退避重连启动",
                    self._serial, self._job_id,
                )

            delay = self._next_reconnect_delay(attempt)
            attempt += 1
            if self._supervisor_stop.wait(delay):
                return
            try:
                source.start()
                self._source_restarts += 1
                logger.warning(
                    "inotifyd_source_restarted serial=%s job=%d restarts=%d delay=%.2fs",
                    self._serial, self._job_id, self._source_restarts, delay,
                )
            except Exception:
                logger.exception(
                    "inotifyd_source_restart_failed serial=%s job=%d attempt=%d",
                    self._serial, self._job_id, attempt,
                )

    # ------------------------------------------------------------------
    # 内部回调（由 EventBatcher 在 flusher 线程中调用）
    # ------------------------------------------------------------------

    @staticmethod
    def _is_aee_db_history_trigger(name: Optional[str]) -> bool:
        """判断 /data/[vendor/]aee_exp 下事件是否为 db_history 触发点更新。"""
        if not name:
            return False
        base = str(name).rsplit("/", 1)[-1].strip()
        return base == "db_history"

    @staticmethod
    def _is_aee_db_entry_name(name: Optional[str]) -> bool:
        """兜底路径正向判定：仅匹配 MTK AEE 的 db.* 崩溃目录/条目，无需维护黑名单。"""
        if not name:
            return False
        base = str(name).rsplit("/", 1)[-1].strip()
        if not base:
            return False
        # 剥离 LogPuller 添加的前导 `<timestamp>_` 前缀（兼容原文件名或本地拉取路径）
        parts = base.split("_")
        idx = 0
        while idx < len(parts) - 1 and parts[idx].isdigit():
            idx += 1
        normalized = "_".join(parts[idx:]).lower()
        return normalized.startswith("db.")

    def _route_aee_reconciler_wake(self, event: WatcherEvent) -> bool:
        """AeeDbHistoryReconciler 接管期间，AEE/VENDOR_AEE 仅以 db_history 更新唤醒 reconciler。

        不再对 /data/[vendor/]aee_exp 下其它文件执行黑名单过滤、LogPuller 拉取或
        ArtifactUploader 上送（避免双拉及 slog/aee.lck/file_tree.txt 等伴生文件刷屏）；
        真实崩溃目录由 reconciler diff db_history 后直接定位并拉取对应 db.* 文件夹。
        返回 True = 事件已被本路由消费。
        """
        if not self._aee_reconciler_active or event.category not in ("AEE", "VENDOR_AEE"):
            return False
        if self._is_aee_db_history_trigger(event.filename):
            wake = self._aee_wake
            if wake is not None:
                try:
                    wake()
                except Exception:
                    logger.exception(
                        "aee_wake_callback_failed serial=%s job=%d",
                        self._serial, self._job_id,
                    )
        return True

    def _on_immediate(self, event: WatcherEvent) -> None:
        """AEE / VENDOR_AEE / UNIVIEW 类直通路由。

        - UNIVIEW（#1998）：仅唤醒 UnisocUniviewReconciler，不走 pull/emit。
        - AEE / VENDOR_AEE（reconciler 接管）：仅以 db_history 更新唤醒
          AeeDbHistoryReconciler，由 reconciler 按 db_history 条目拉取对应 db.* 目录，
          不走 LogPuller 与 ArtifactUploader。
        - AEE / VENDOR_AEE（reconciler 未接管兜底）：仅放行 db.* 条目进入 puller/emit，
          避免伴生/锁/slog 等非崩溃文件被误拉取或上送。
        """
        if self._route_unisoc_wake(event):
            return
        if self._route_aee_reconciler_wake(event):
            return
        if event.category in ("AEE", "VENDOR_AEE") and not self._is_aee_db_entry_name(event.filename):
            logger.debug(
                "device_log_watcher_skip_non_db_aee_entry serial=%s job=%d cat=%s file=%s",
                self._serial, self._job_id, event.category, event.filename,
            )
            return
        if self._puller is not None:
            self._puller.submit(event)
        elif self._should_emit_inotifyd(event):
            self._safe_emit(event)

    def _on_batch(self, events: List[WatcherEvent]) -> None:
        """ANR / MOBILELOG 聚合后批量 emit。

        5B1 明确：batch 路径 **不走 puller**，只记元数据（KISS）。
        ANR 事件量大、文件短、bugreport 通常独立覆盖，没必要逐条拉。
        """
        for ev in events:
            if self._route_unisoc_wake(ev):
                continue
            self._safe_emit(ev)

    def _on_pull_done(self, event: WatcherEvent, enrichment: Dict[str, Any]) -> None:
        """LogPuller 回调：pull 完成（成功或失败）→ emit 带 enrichment 的信封。

        enrichment 来自 LogPuller._do_pull：
            成功   →  { artifact_uri, sha256, size_bytes, first_lines }
            失败   →  {} （emit 时不写入这些字段）
            超大   →  { size_bytes } （artifact_uri=None，本地文件已删）

        5B2：reconciler 未接管（兜底模式）且 pull 成功（artifact_uri 非空）且为
        AEE/VENDOR_AEE 的 db.* 条目 → 额外异步提交到 ArtifactUploader。
        reconciler 接管期间 AEE/VENDOR_AEE 由 reconciler 独占采集，本路径不再 emit 或
        提交 ArtifactUploader。ANR/MOBILELOG 不会走 puller 路径，不受影响。
        """
        if self._should_emit_inotifyd(event):
            seq_no = self._safe_emit(event, enrichment=enrichment)
            self._maybe_register_device_log_event(event, enrichment, seq_no=seq_no)
            self._maybe_submit_artifact(event, enrichment)

    def _maybe_submit_artifact(
        self, event: WatcherEvent, enrichment: Dict[str, Any],
    ) -> None:
        """仅兜底模式下 AEE / VENDOR_AEE 的 db.* 条目且 pull 成功时转发到 ArtifactUploader。

        严格边界（5B2）：
            - reconciler 接管期间不走（避免伴生文件污染及双拉）
            - ANR / MOBILELOG 不走（快路径只记元数据）
            - 超大文件（artifact_uri=None，仅 size_bytes）不走
            - 任何异常必须被吞：log_signal 已 emit 成功，artifact 入库失败不能回退
        """
        if self._aee_reconciler_active and event.category in ("AEE", "VENDOR_AEE"):
            return
        artifact_uri = enrichment.get("artifact_uri")
        if not artifact_uri:
            return
        cat_to_type = {
            "AEE": "aee_crash",
            "VENDOR_AEE": "vendor_aee_crash",
        }
        artifact_type = cat_to_type.get(event.category)
        if artifact_type is None:
            return
        candidate_name = event.filename or str(artifact_uri)
        if not self._is_aee_db_entry_name(candidate_name):
            logger.debug(
                "device_log_watcher_artifact_skip_non_db serial=%s job=%d file=%s uri=%s",
                self._serial, self._job_id, event.filename, artifact_uri,
            )
            return
        try:
            if Path(str(artifact_uri)).is_dir():
                logger.debug(
                    "device_log_watcher_artifact_skip_directory serial=%s job=%d uri=%s",
                    self._serial, self._job_id, artifact_uri,
                )
                return
        except OSError:
            logger.warning(
                "device_log_watcher_artifact_stat_failed serial=%s job=%d uri=%s",
                self._serial, self._job_id, artifact_uri,
            )
            return
        try:
            from ..artifact_uploader import ArtifactUploader
            ArtifactUploader.instance().submit(
                job_id=self._job_id,
                artifact_type=artifact_type,
                storage_uri=str(artifact_uri),
                size_bytes=enrichment.get("size_bytes"),
                checksum=enrichment.get("sha256"),
                source_category=event.category,
                source_path_on_device=event.full_path,
                fencing_token=self._fencing_token,
                device_serial=self._serial,
            )
        except Exception:
            logger.exception(
                "device_log_watcher_artifact_submit_failed serial=%s job=%d uri=%s",
                self._serial, self._job_id, artifact_uri,
            )

    def _safe_emit(
        self,
        event: WatcherEvent,
        *,
        enrichment: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """统一 emit 出口：吞 ContractViolation 与其它异常，返回 seq_no 或 None。
        """
        enrichment = enrichment or {}
        is_aee = event.category in ("AEE", "VENDOR_AEE")
        try:
            seq_no = self._emitter.emit(
                category=event.category,
                source="inotifyd",
                path_on_device=event.full_path,
                detected_at=event.detected_at,
                artifact_uri=enrichment.get("artifact_uri"),
                sha256=enrichment.get("sha256"),
                size_bytes=enrichment.get("size_bytes"),
                first_lines=enrichment.get("first_lines"),
            )
            if is_aee and not self._aee_reconciler_active:
                logger.info(
                    "device_log_watcher_emit_fallback serial=%s job=%d cat=%s file=%s",
                    self._serial, self._job_id, event.category, event.filename,
                )
            return seq_no
        except ContractViolation as exc:
            self._extra_dropped += 1
            logger.warning(
                "device_log_watcher_contract_violation serial=%s job=%d cat=%s file=%s err=%s",
                self._serial, self._job_id, event.category, event.filename, exc,
            )
            return None
        except Exception:
            self._extra_dropped += 1
            logger.exception(
                "device_log_watcher_emit_failed serial=%s job=%d cat=%s file=%s",
                self._serial, self._job_id, event.category, event.filename,
            )
            return None

    def _maybe_register_device_log_event(
        self,
        event: WatcherEvent,
        enrichment: Dict[str, Any],
        *,
        seq_no: Optional[int],
    ) -> None:
        """inotifyd 路径：reconciler 未接管时注册 DeviceLogEvent（ADR-0028）。"""
        if not self._should_emit_inotifyd(event):
            return
        if event.category not in ("AEE", "VENDOR_AEE"):
            return
        try:
            from ..aee.device_log_event_client import DeviceLogEventClient
            from ..aee.paths import PathOutsideRootError, resolve_path_under_aee_local
            from ..device_platform import detect_device_platform
        except ImportError:
            from agent.aee.device_log_event_client import DeviceLogEventClient
            from agent.aee.paths import PathOutsideRootError, resolve_path_under_aee_local
            from agent.device_platform import detect_device_platform

        client = DeviceLogEventClient.from_env(
            api_url=self._api_url,
            agent_secret=self._agent_secret,
            host_id=self._host_id,
        )
        if client is None:
            return

        artifact_uri = enrichment.get("artifact_uri")
        detected_at = event.detected_at
        platform = detect_device_platform(self._adb_path, self._serial)

        if not artifact_uri:
            if seq_no is None:
                return
            logger.info("occurrence_key_unprovable path_category=pull_failed serial=%s", self._serial)
            event_id = client.create_pull_failed_event(
                serial=self._serial,
                platform=platform,
                event_type=event.category,
                event_subtype=None,
                detected_at=detected_at,
                device_timestamp=None,
                plan_run_id=self._plan_run_id,
                job_id=self._job_id,
                link_signal_seq_no=seq_no,
            )
            if not event_id:
                logger.info(
                    "device_log_watcher_pull_failed_fallback_signal_only serial=%s job=%d",
                    self._serial, self._job_id,
                )
            return

        try:
            local_path = resolve_path_under_aee_local(str(artifact_uri))
        except PathOutsideRootError:
            return
        if not local_path.is_dir():
            return

        meta_event_type = event.category
        subtype = None
        from ..aee.collector import get_collector_for_platform
        from ..contracts.aee_metadata import resolve_device_log_event_type
        collector = get_collector_for_platform(platform)
        parsed_type = None
        occurrence_key = None
        if collector is not None:
            try:
                meta = collector.parse_metadata(local_path)
                parsed_type = meta.event_type
                subtype = meta.event_subtype
                occurrence_key = metadata_occurrence_key(meta, platform=platform, serial=self._serial)
            except Exception:
                logger.debug(
                    "device_log_watcher_collector_metadata_fallback serial=%s",
                    self._serial,
                    exc_info=True,
                )
        meta_event_type = resolve_device_log_event_type(
            parsed_type,
            subtype,
            event.category,
            paths=(str(local_path),),
        )

        if occurrence_key is None:
            logger.info("occurrence_key_unprovable path_category=local serial=%s", self._serial)
        event_args = dict(
            serial=self._serial,
            platform=platform,
            event_type=meta_event_type,
            event_subtype=subtype,
            detected_at=detected_at,
            device_timestamp=None,
            local_path=local_path,
            plan_run_id=self._plan_run_id,
            job_id=self._job_id,
            link_signal_seq_no=seq_no,
            size_bytes=client.dir_size_bytes(local_path),
        )
        if occurrence_key is None:
            event_id = client.create_local_event(**event_args)
        else:
            payload = client.build_local_event_payload(**event_args)
            payload["occurrence_key"] = occurrence_key
            event_id = client.post_event_payload(payload)
        if not event_id:
            logger.info(
                "device_log_watcher_device_log_event_fallback_signal_only serial=%s job=%d",
                self._serial, self._job_id,
            )
        # #287：过滤模型下 LOCAL 不直接入队——upload_task 按 scan xls 引用
        # 标记 UPLOAD_PENDING 后由 EventUploader 轮询上送。

    def _build_subscribed_paths(self) -> Dict[str, List[str]]:
        """根据 probe_result 过滤出可订阅的分类 → 路径列表。

        若 probe_result 为 None，回退为 policy.paths（不裁剪；可能 inotifyd 因部分目录
        不可读而退出，但保留行为简单：上层（Manager）应根据 capability 决定是否启用）。
        """
        if self._probe_result is None:
            return dict(self._policy.paths)
        accessible = set(self._probe_result.accessible_categories)
        return {
            cat: list(paths) for cat, paths in self._policy.paths.items()
            if cat in accessible
        }


__all__ = [
    "DeviceLogWatcher",
    "WatcherStats",
]
