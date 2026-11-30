"""ADR-0026 Step 5b — HostRunCoordinator (per-host singleton).

One Coordinator per Agent process manages every PlanRunHost on this host.
It shares the host-global OperationScheduler and periodically reports:
- coordinator_heartbeat_at + coordinator_epoch for each active PlanRunHost
- per-job execution_state and last_progress_at snapshots

Epoch fencing: coordinator_epoch monotonic per PlanRunHost, incremented on
Agent restart. The control plane rejects reports carrying a lower epoch
than the stored value — a previous process instance cannot overwrite state.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

import requests

from .jitter import jittered_interval
from .settings import get_heartbeat_settings
from .contracts.device_return import DISARM_COORDINATOR_MAX_SECONDS

logger = logging.getLogger(__name__)


class PlanRunHostView:
    """Mutable projection of one PlanRunHost row (synced to the control plane
    periodically). Thread-safe for the coordinator thread + worker threads."""

    def __init__(self, host_row_id: int, plan_run_id: int, host_id: str) -> None:
        self.id = host_row_id
        self.plan_run_id = plan_run_id
        self.host_id = host_id
        self._lock = threading.Lock()
        self.phase: str = "INIT"   # INIT → PATROL → TEARDOWN
        self._epoch: int = 1       # incremented on Agent restart
        # Barrier: how many jobs on this PlanRunHost and how many have
        # reached the current phase boundary. Armed per destination phase;
        # advance_phase does NOT reset — late waiters still see satisfied.
        self.barrier_total: int = 0
        self.barrier_arrived: int = 0
        self._barrier_event = threading.Event()
        self._armed_for_phase: Optional[str] = None

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    def bump_epoch(self) -> int:
        with self._lock:
            self._epoch += 1
            return self._epoch

    def rebase_epoch(self, stored_epoch: int) -> int:
        """Move above a control-plane epoch returned after a stale heartbeat."""
        with self._lock:
            self._epoch = max(self._epoch, int(stored_epoch)) + 1
            return self._epoch

    def to_payload(self) -> dict:
        with self._lock:
            return {
                "id": self.id,
                "plan_run_id": self.plan_run_id,
                "host_id": self.host_id,
                "phase": self.phase,
            }

    def set_barrier_total(
        self, total: int, *, for_phase: Optional[str] = None
    ) -> None:
        """Arm a fresh barrier for ``for_phase`` (destination phase name).

        Idempotent when already armed for the same ``for_phase`` so every job
        can call this before arrive without resetting mid-flight counts.
        Without ``for_phase`` (test/legacy), always re-arms.
        """
        with self._lock:
            if (
                for_phase is not None
                and self._armed_for_phase == for_phase
            ):
                return
            if for_phase is not None:
                self._armed_for_phase = for_phase
            self.barrier_total = total
            self.barrier_arrived = 0
            self._barrier_event = threading.Event()
            self.phase = "BARRIER_WAIT"

    def arrive_at_barrier(self) -> bool:
        """Atomically increment arrived count. Returns True if this is the
        LAST arrival (phase can advance), False otherwise."""
        with self._lock:
            self.barrier_arrived += 1
            if self.barrier_total > 0 and self.barrier_arrived >= self.barrier_total:
                self._barrier_event.set()
                return True
            return False

    def wait_barrier(self, timeout: float | None = None) -> bool:
        """Block until all jobs have arrived at the current phase barrier.

        Late callers (arrive→wait raced with last arriver's advance) still
        succeed: if the barrier is already satisfied we return True without
        waiting on a replaced event.
        """
        with self._lock:
            if (
                self.barrier_total > 0
                and self.barrier_arrived >= self.barrier_total
            ):
                return True
            ev = self._barrier_event
        return ev.wait(timeout=timeout)

    def advance_phase(self, next_phase: str) -> None:
        """Record the new host phase. Does not reset barrier state so waiters
        that have not yet entered ``wait_barrier`` still observe satisfaction.
        The next sync arms a fresh barrier via ``set_barrier_total(for_phase=...)``.
        """
        with self._lock:
            self.phase = next_phase


class JobExecutionView:
    """Thread-safe snapshot of one job's current execution state (read by
    the coordinator for heartbeat, written by worker threads as steps
    progress)."""

    def __init__(self, job_id: int) -> None:
        self.job_id = job_id
        self._lock = threading.Lock()
        self.execution_state: Optional[str] = None
        self.last_progress_at: Optional[str] = None  # ISO8601 UTC
        self.disarm_evidence: Optional[dict] = None
        self.disarm_guard: Optional[dict] = None

    def update(
        self, state: Optional[str] = None, progress_ts: Optional[str] = None
    ) -> None:
        with self._lock:
            if state is not None:
                self.execution_state = state
            if progress_ts is not None:
                self.last_progress_at = progress_ts

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "execution_state": self.execution_state,
                "last_progress_at": self.last_progress_at,
                **({"disarm_evidence": dict(self.disarm_evidence)} if self.disarm_evidence else {}),
            }


class HostRunCoordinator:
    """Per-host singleton — started once in the Agent main loop, shares
    the OperationScheduler. Periodically POSTs /coordinator-heartbeat."""

    def __init__(
        self,
        api_url: str,
        host_id: str,
        agent_instance_id: str,
        agent_secret: str = "",
        local_db: Any = None,
    ) -> None:
        self._api_url = api_url
        self._host_id = host_id
        self._agent_instance_id = agent_instance_id
        self._agent_secret = agent_secret
        self._local_db = local_db
        # ADR-0042 P2 #3：心跳/协调域旋钮由 Settings 承载（构造时取值，
        # 与迁移前 `__init__` 现读 env 的时机一致；reload 后重建实例生效）。
        _hb = get_heartbeat_settings()
        self._interval = _hb.coordinator_heartbeat_interval
        # #1014: 投影防御上限——正常由 deregister_job 回收；超限时兜底清理
        # 无活跃 job 的投影（窗口泄漏），避免心跳载荷/内存无界增长。
        self._MAX_PLAN_RUN_HOST_PROJECTIONS = _hb.coordinator_max_plan_run_hosts
        self._lock = threading.Lock()
        self._plan_run_hosts: Dict[int, PlanRunHostView] = {}  # keyed by host_row_id
        self._job_views: Dict[int, JobExecutionView] = {}  # keyed by job_id
        self._job_devices: Dict[int, int] = {}  # job_id → device_id for abort
        # job_id → plan_run_host_id（#117）。同一 PRH 的 job 是 barrier 的 peer；
        # 没有它，同 host 多 PlanRun 时等待方会把别的 PlanRun 的活跃 job 当同伴。
        self._job_prh: Dict[int, int] = {}
        self._scheduler: Any = None  # set via set_scheduler()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self.disarm_protocol: Optional[int] = None

    def reload_from_settings(self) -> None:
        """#2086：`reload_config` 的实例级 re-apply（协调域）。

        `_interval` 原先只在构造时取一次 → 热重载 `COORDINATOR_HEARTBEAT_INTERVAL`
        不生效（运行中的 `_loop` 仍按旧节奏 wait）。调用方须先
        `reset_agent_settings_caches()`（`.env` 重读后），再调本方法。
        `_MAX_PLAN_RUN_HOST_PROJECTIONS` 一并 re-apply，避免同域出现
        「部分旋钮 reload 生效、部分不生效」的隐性分层（超限裁剪本就是
        防御兜底语义，调小后在下一次 tick 生效）。

        #2279：读取失败**不抛**——本方法紧跟 heartbeat 的同名方法在同一个
        `reload_config` 处理器里调用（`main.py`），且该处理器**无外层兜底**：
        这里抛会让 `reload_config` 整体失败、后续步骤（ScanRunner/UploadManager
        重配、done 日志）全部不执行。失败时沿用既有值（= 上一份合法配置）。
        """
        try:
            _hb = get_heartbeat_settings()
        except Exception:  # noqa: BLE001 — 配置非法不得中断 reload（#2279）
            logger.exception(
                "coordinator_pacing_reload_skipped: Settings 不可用，沿用既有值 "
                "interval=%s max_plan_run_host_projections=%s（#2279）",
                self._interval, self._MAX_PLAN_RUN_HOST_PROJECTIONS,
            )
            return
        self._interval = _hb.coordinator_heartbeat_interval
        self._MAX_PLAN_RUN_HOST_PROJECTIONS = _hb.coordinator_max_plan_run_hosts
        logger.info(
            "coordinator_pacing_reloaded interval=%s max_plan_run_host_projections=%s",
            self._interval, self._MAX_PLAN_RUN_HOST_PROJECTIONS,
        )

    # ── lifecycle ──────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        # Restore persisted epochs and bump for this process instance.
        self._restore_epochs()
        with self._lock:
            for v in self._plan_run_hosts.values():
                v.bump_epoch()
        self._persist_epochs()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="coordinator")
        self._thread.start()
        logger.info("coordinator_started host=%s", self._host_id)

    def _epoch_key(self, prh_id: int) -> str:
        return f"coord_epoch:{self._host_id}:{prh_id}"

    def _restore_epochs(self) -> None:
        if self._local_db is None:
            return
        for prh_id, view in list(self._plan_run_hosts.items()):
            try:
                raw = self._local_db.get_state(self._epoch_key(prh_id), "1")
                epoch = int(raw)
            except (ValueError, TypeError):
                epoch = 1
            with view._lock:
                view._epoch = epoch

    def _persist_epochs(self) -> None:
        if self._local_db is None:
            return
        for prh_id, view in self._plan_run_hosts.items():
            try:
                self._local_db.set_state(
                    self._epoch_key(prh_id), str(view.epoch)
                )
            except Exception:
                logger.debug("coord_epoch_persist_failed prh=%d", prh_id)

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    # ── registration (called by the claim loop) ────────────────────────────

    def register_plan_run_host(self, host_row_id: int, plan_run_id: int) -> PlanRunHostView:
        reclaimed_keys: list = []
        with self._lock:
            if host_row_id not in self._plan_run_hosts:
                if len(self._plan_run_hosts) >= self._MAX_PLAN_RUN_HOST_PROJECTIONS:
                    reclaimed_keys = self._reclaim_stale_projections_locked()
                v = PlanRunHostView(host_row_id, plan_run_id, self._host_id)
                # Restore persisted epoch then bump — a new Agent process
                # instance must always report epoch+1 to fence the old one.
                self._restore_one_epoch(v)
                v.bump_epoch()
                self._persist_one_epoch(v)
                self._plan_run_hosts[host_row_id] = v
            view = self._plan_run_hosts[host_row_id]
        for key in reclaimed_keys:
            if self._local_db is not None:
                try:
                    self._local_db.delete_state(key)
                except Exception:
                    logger.debug("coord_epoch_cleanup_failed key=%s", key)
        return view

    def _restore_one_epoch(self, view: PlanRunHostView) -> None:
        if self._local_db is None:
            return
        try:
            raw = self._local_db.get_state(self._epoch_key(view.id), "1")
            epoch = int(raw)
        except (ValueError, TypeError):
            epoch = 1
        with view._lock:
            view._epoch = epoch

    def _persist_one_epoch(self, view: PlanRunHostView) -> None:
        if self._local_db is None:
            return
        try:
            self._local_db.set_state(
                self._epoch_key(view.id), str(view.epoch)
            )
        except Exception:
            logger.debug("coord_epoch_persist_failed prh=%d", view.id)

    def deregister_plan_run_host(self, host_row_id: int) -> None:
        with self._lock:
            self._plan_run_hosts.pop(host_row_id, None)

    def set_barrier_total(
        self,
        host_row_id: int,
        total: int,
        *,
        for_phase: Optional[str] = None,
    ) -> None:
        """Arm the PlanRunHost barrier (idempotent per ``for_phase``)."""
        with self._lock:
            v = self._plan_run_hosts.get(host_row_id)
        if v is not None:
            v.set_barrier_total(total, for_phase=for_phase)

    def arrive_at_barrier(self, host_row_id: int) -> bool:
        """One job has finished the current phase. Returns True if this is
        the LAST job (caller should advance phase)."""
        with self._lock:
            v = self._plan_run_hosts.get(host_row_id)
        if v is None:
            return False
        return v.arrive_at_barrier()

    def wait_barrier(self, host_row_id: int, timeout: float | None = None) -> bool:
        """Block until all jobs on this PlanRunHost have arrived at the
        barrier (phase can advance)."""
        with self._lock:
            v = self._plan_run_hosts.get(host_row_id)
        if v is None:
            return True  # no host to wait on — proceed
        return v.wait_barrier(timeout=timeout)

    def advance_phase(self, host_row_id: int, next_phase: str) -> None:
        with self._lock:
            v = self._plan_run_hosts.get(host_row_id)
        if v is None:
            return
        v.advance_phase(next_phase)

    def register_job(self, job_id: int, prh_id: Optional[int] = None) -> JobExecutionView:
        with self._lock:
            if job_id not in self._job_views:
                self._job_views[job_id] = JobExecutionView(job_id)
            if prh_id is not None:
                self._job_prh[job_id] = prh_id
            return self._job_views[job_id]

    def peers_of(self, job_id: int) -> List[JobExecutionView]:
        """同一 PlanRunHost 的其他 job 视图（#117 progress-aware barrier）。

        同 host 可能同时跑多个 PlanRun，barrier 等待方必须只把同 PRH 的 job
        当同伴——否则会把别的 PlanRun 的活跃 job 当成 peer 而无限续期。
        """
        with self._lock:
            prh_id = self._job_prh.get(job_id)
            if prh_id is None:
                return []
            return [
                view
                for other_id, view in self._job_views.items()
                if other_id != job_id and self._job_prh.get(other_id) == prh_id
            ]

    def register_job_device(self, job_id: int, device_id: int) -> None:
        """Map job→device for abort/cancel targeting."""
        with self._lock:
            self._job_devices[job_id] = device_id

    def deregister_job(self, job_id: int) -> None:
        """注销 job 视图；该 PlanRunHost 无其它活跃 job 时回收其投影（#1014）。

        投影随历史运行线性累计会放大内存、心跳载荷与控制面逐项写负担——
        正常 Job 结束是投影生命周期的终点。epoch 持久键随之清理（下一
        进程按默认 epoch 恢复，不影响 fencing 语义）。
        """
        stale_epoch_key: Optional[str] = None
        with self._lock:
            prh_id = self._job_prh.pop(job_id, None)
            self._job_views.pop(job_id, None)
            self._job_devices.pop(job_id, None)
            if prh_id is None:
                return
            still_active = any(pid == prh_id for pid in self._job_prh.values())
            if still_active:
                return
            if self._plan_run_hosts.pop(prh_id, None) is not None:
                stale_epoch_key = self._epoch_key(prh_id)
        if stale_epoch_key is not None and self._local_db is not None:
            try:
                self._local_db.delete_state(stale_epoch_key)
            except Exception:
                logger.debug("coord_epoch_cleanup_failed key=%s", stale_epoch_key)

    def _reclaim_stale_projections_locked(self) -> list:
        """防御上限（#1014）：清掉无活跃 job 关联的投影。

        正常路径由 deregister_job 回收；这里兜底「claim 登记后 job 始终
        未启动」一类的窗口泄漏。调用方须已持锁。
        """
        active = set(self._job_prh.values())
        reclaimable = [pid for pid in self._plan_run_hosts if pid not in active]
        for pid in reclaimable:
            self._plan_run_hosts.pop(pid, None)
        if reclaimable:
            logger.warning(
                "coordinator_projections_reclaimed count=%d cap=%d",
                len(reclaimable), self._MAX_PLAN_RUN_HOST_PROJECTIONS,
            )
        return [self._epoch_key(pid) for pid in reclaimable]

    def set_scheduler(self, scheduler: Any) -> None:
        self._scheduler = scheduler

    def cancel_waiting_job(self, job_id: int) -> None:
        """Abort/lease-lost: cancel a job WAITING for the scheduler permit.

        Only cancels jobs in WAITING_EXECUTION_SLOT — a job already
        holding a permit (EXECUTING_STEP / EXECUTING_DISARM) is aborted
        through the pipeline's signal path, not by releasing its permit
        (that would corrupt the concurrency cap). #3723 U1: disarm holds
        the permit until the step finishes; cancel_device must not touch it.
        """
        scheduler = getattr(self, "_scheduler", None)
        if scheduler is None:
            return
        with self._lock:
            jv = self._job_views.get(job_id)
            device_id = self._job_devices.get(job_id)
        if jv is None or device_id is None:
            return
        # Only cancel waiters — never touch a held permit.
        if jv.execution_state != "WAITING_EXECUTION_SLOT":
            return
        scheduler.cancel_device(device_id)
        logger.info("coordinator_cancelled_job job=%d device=%d", job_id, device_id)

    def _loop(self) -> None:
        next_tick = time.monotonic() + jittered_interval(self._interval)
        while not self._stop_event.is_set():
            with self._lock:
                disarming = any(j.disarm_evidence for j in self._job_views.values())
            interval = min(self._interval, DISARM_COORDINATOR_MAX_SECONDS) if disarming else self._interval
            wait = min(interval, max(0, next_tick - time.monotonic()))
            self._wake_event.wait(wait)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            started = time.monotonic()
            try:
                self._tick()
            except Exception:
                logger.debug("coordinator_tick_error", exc_info=True)
            with self._lock:
                disarming = any(j.disarm_evidence for j in self._job_views.values())
            interval = min(self._interval, DISARM_COORDINATOR_MAX_SECONDS) if disarming else self._interval
            cap = DISARM_COORDINATOR_MAX_SECONDS if disarming else None
            next_tick = started + jittered_interval(interval, max_seconds=cap)

    def publish_disarm_evidence(self, job_id: int, evidence: Optional[dict]) -> None:
        view = self.register_job(job_id)
        with view._lock:
            entered = view.disarm_evidence is None and evidence is not None
            view.disarm_evidence = dict(evidence) if evidence else None
        if entered:
            self._wake_event.set()

    def guard_for_job(self, job_id: int) -> Optional[dict]:
        view = self.register_job(job_id)
        with view._lock:
            return dict(view.disarm_guard) if view.disarm_guard else None

    def _tick(self) -> None:
        headers = {"X-Agent-Secret": self._agent_secret} if self._agent_secret else {}
        host_entries: list[dict]
        job_entries: list[dict]

        with self._lock:
            host_entries = [
                {**v.to_payload(), "coordinator_epoch": v.epoch}
                for v in self._plan_run_hosts.values()
            ]
            job_entries = [
                {
                    "job_id": jv.job_id,
                    **jv.snapshot(),
                }
                for jv in self._job_views.values()
            ]

        # Send one heartbeat per unique (plan_run_id, host_id, epoch).
        # Each PlanRunHost has its own monotonic epoch.
        if not host_entries:
            return

        try:
            resp = requests.post(
                f"{self._api_url}/api/v1/agent/coordinator-heartbeat",
                json={
                    "host_id": self._host_id,
                    "agent_instance_id": self._agent_instance_id,
                    "plan_run_hosts": host_entries,
                    "jobs": job_entries,
                },
                headers=headers,
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json().get("data", {})
            self.disarm_protocol = int(data.get("disarm_protocol") or 0)
            if not self.disarm_protocol:
                logger.warning("disarm_protocol_unavailable: control plane uses v1.0")
            for key, guard in (data.get("disarm_guards") or {}).items():
                view = self.register_job(int(key))
                with view._lock:
                    view.disarm_guard = {**guard, "local_received_at": time.monotonic()}
                if self._local_db is not None:
                    self._local_db.save_disarm_state(int(key), {"guard": guard})
            if data.get("agent_instance_stale"):
                self._fence_stale_agent_instance()
                return
            stale = data.get("stale_plan_run_host_ids") or []
            if stale:
                self._reconcile_stale_plan_run_hosts(
                    stale,
                    data.get("current_coordinator_epochs") or {},
                )
        except Exception as exc:
            logger.debug("coordinator_heartbeat_failed host=%s: %s", self._host_id, exc)

    def _fence_stale_agent_instance(self) -> None:
        """Stop stale coordination and wake all workers waiting for permits."""
        self._stop_event.set()
        scheduler = self._scheduler
        if scheduler is not None:
            scheduler.shutdown()
        logger.error(
            "coordinator_agent_instance_fenced host=%s instance=%s",
            self._host_id, self._agent_instance_id,
        )

    def _reconcile_stale_plan_run_hosts(
        self, stale_ids: list[int], current_epochs: dict,
    ) -> None:
        """Rebase local epochs or drop projections deleted by the control plane."""
        with self._lock:
            for raw_id in stale_ids:
                try:
                    prh_id = int(raw_id)
                except (TypeError, ValueError):
                    continue
                view = self._plan_run_hosts.get(prh_id)
                if view is None:
                    continue
                raw_epoch = current_epochs.get(raw_id, current_epochs.get(str(prh_id)))
                if raw_epoch is None:
                    self._plan_run_hosts.pop(prh_id, None)
                    logger.warning(
                        "coordinator_stale_projection_removed host=%s prh=%d",
                        self._host_id, prh_id,
                    )
                    continue
                try:
                    next_epoch = view.rebase_epoch(int(raw_epoch))
                except (TypeError, ValueError):
                    continue
                self._persist_one_epoch(view)
                logger.warning(
                    "coordinator_stale_epoch_rebased host=%s prh=%d epoch=%d",
                    self._host_id, prh_id, next_epoch,
                )
