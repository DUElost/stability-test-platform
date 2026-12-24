"""Thread-pool job execution wrapper for the agent."""

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, MutableMapping, Optional

from .api_client import TerminalReportLostError, complete_job, update_job
from .config import get_run_log_dir
from .critical_section import TerminalCasRegistry
from .job_session import JobSession, JobStartupError
from .patrol_recovery import PatrolStop, PatrolWorker, Retry
from .pipeline_runner import execute_pipeline_run
from .usb_net_manager import UsbNetLedger, confirm_usbnet_session_settled
from .watcher.enable import job_wants_watcher

logger = logging.getLogger(__name__)


@dataclass
class JobRunnerState:
    active_jobs_lock: Any
    active_job_ids: set[int]
    active_device_ids: set[int]
    active_job_tokens: MutableMapping[int, str]
    running_worker_tokens: MutableMapping[int, str]
    watcher_globally_enabled: bool
    watcher_plan_default: bool
    lock_register: Callable[..., None]
    lock_deregister: Callable[..., None]
    device_id_register: Callable[[int], None]
    device_id_deregister: Callable[[int], None]
    # device_id → 占用它的 active job_id（main 与 _active_device_ids 同锁维护；
    # None = 未启用归属跟踪（fixture/旧形态），回退到既有启发式行为）。
    active_device_owner: Optional[MutableMapping[int, int]] = None
    on_job_not_running_recovery: Optional[Callable[[PatrolWorker, Retry], Optional[PatrolStop]]] = None
    active_runners: MutableMapping[int, tuple[str, Any]] = field(default_factory=dict)
    abort_requested_job_ids: set[int] = field(default_factory=set)
    #: ADR-0065 D2 / U5：force=true 与普通 abort 分轨；授予临界区后仅 force 立即杀组。
    force_abort_job_ids: set[int] = field(default_factory=set)
    terminal_cas: TerminalCasRegistry = field(default_factory=TerminalCasRegistry)

    def is_aborted(self, job_id: int, worker_token: str) -> bool:
        """Public abort predicate: ownership lost **or** ordinary abort requested.

        Callers that must distinguish lease/ownership loss from graceful abort
        (e.g. PipelineEngine ``_is_lock_lost`` / atomic_group drain) must use
        ``is_lease_lost`` instead — ordinary ``abort_requested_job_ids`` alone
        must not look like lease loss (B5).
        """
        with self.active_jobs_lock:
            return (
                job_id not in self.active_job_ids
                or self.active_job_tokens.get(job_id, "") != worker_token
                or job_id in self.abort_requested_job_ids
            )

    def is_lease_lost(self, job_id: int, worker_token: str) -> bool:
        """True when this worker lost ownership / lease — not ordinary abort."""
        with self.active_jobs_lock:
            return (
                job_id not in self.active_job_ids
                or self.active_job_tokens.get(job_id, "") != worker_token
            )

    def is_force_abort(self, job_id: int) -> bool:
        with self.active_jobs_lock:
            return job_id in self.force_abort_job_ids

    def patrol_stop(self, job_id: int, device_id: int, worker_token: str) -> Optional[PatrolStop]:
        """Check ownership and cancel flags together, without holding a lock over HTTP."""
        with self.active_jobs_lock:
            runner = self.active_runners.get(job_id)
            if (
                job_id not in self.active_job_ids
                or self.active_job_tokens.get(job_id) != worker_token
                or self.running_worker_tokens.get(job_id) != worker_token
                or not runner or runner[0] != worker_token
                or self.active_device_owner is None
                or self.active_device_owner.get(device_id) != job_id
                or device_id not in self.active_device_ids
                or self.terminal_cas.owner(job_id) is not None
            ):
                return PatrolStop.FENCED
            if job_id in self.force_abort_job_ids:
                return PatrolStop.FORCE_ABORT
            if job_id in self.abort_requested_job_ids:
                return PatrolStop.ABORT
            return None

    def is_current_worker(self, job_id: int, worker_token: str) -> bool:
        with self.active_jobs_lock:
            return (
                job_id in self.active_job_ids
                and self.active_job_tokens.get(job_id, "") == worker_token
            )

    def try_mark_worker_started(self, job_id: int, worker_token: str) -> bool:
        with self.active_jobs_lock:
            if self.running_worker_tokens.get(job_id) == worker_token:
                return False
            self.running_worker_tokens[job_id] = worker_token
            return True

    def attach_runner(self, job_id: int, worker_token: str, runner: Any) -> None:
        """Attach a cancellable runner if this worker still owns the job."""
        should_cancel = False
        force = False
        with self.active_jobs_lock:
            if (
                job_id not in self.active_job_ids
                or self.active_job_tokens.get(job_id, "") != worker_token
                or job_id in self.abort_requested_job_ids
            ):
                should_cancel = True
                force = job_id in self.force_abort_job_ids
            else:
                self.active_runners[job_id] = (worker_token, runner)
        if should_cancel:
            self._invoke_runner_cancel(runner, force=force)

    def detach_runner(self, job_id: int, worker_token: str, runner: Any) -> None:
        with self.active_jobs_lock:
            current = self.active_runners.get(job_id)
            if current == (worker_token, runner):
                self.active_runners.pop(job_id, None)

    @staticmethod
    def _invoke_runner_cancel(runner: Any, *, force: bool) -> None:
        cancel = getattr(runner, "cancel", None)
        if not callable(cancel):
            return
        try:
            cancel(force=force)
        except TypeError:
            # Older runners / test doubles without the force kwarg.
            cancel()

    def cancel_runner(self, job_id: int, *, force: bool = False) -> bool:
        """Signal the current runner without holding the shared state lock."""
        with self.active_jobs_lock:
            current = self.active_runners.get(job_id)
            if force:
                self.force_abort_job_ids.add(job_id)
        if current is None:
            return False
        _worker_token, runner = current
        try:
            self._invoke_runner_cancel(runner, force=force)
        except Exception:
            logger.exception("run_cancel_failed job_id=%d", job_id)
            return False
        return True

    def notify_lease_lost_for_disarm(self, job_id: int) -> bool:
        """Propagate confirmed lease loss to the attached runner (#3723 §3.2.1 R4).

        Distinct from ``request_abort`` / ``cancel_runner``: ordinary abort must
        not set the disarm lease-lost flag. Returns True when a runner was notified.
        """
        with self.active_jobs_lock:
            current = self.active_runners.get(job_id)
        if current is None:
            return False
        _worker_token, runner = current
        try:
            mark = getattr(runner, "mark_lease_lost_for_disarm", None)
            if callable(mark):
                mark()
                return True
            if hasattr(runner, "_lease_lost_for_disarm"):
                runner._lease_lost_for_disarm = True
                return True
        except Exception:
            logger.exception("notify_lease_lost_for_disarm_failed job_id=%d", job_id)
            return False
        return False

    def request_abort(self, job_id: int, *, force: bool = False, from_control: bool = False) -> bool:
        """Keep worker ownership until it uploads the post-termination ACK."""
        with self.active_jobs_lock:
            if job_id not in self.active_job_ids:
                return False
            self.abort_requested_job_ids.add(job_id)
            if force:
                self.force_abort_job_ids.add(job_id)
            # Recovery and shutdown also call request_abort. Only a control addressed
            # to this particular attached worker authorizes an abort readback.
            current = self.active_runners.get(job_id)
            if (from_control and job_id not in self.force_abort_job_ids and current
                    and current[0] == self.active_job_tokens.get(job_id)):
                mark = getattr(current[1], "mark_control_abort", None)
            else:
                mark = None
        if callable(mark):
            mark()
        self.cancel_runner(job_id, force=force)
        return True

    def release(
        self,
        job_id: int,
        fencing_token: str,
        device_id: Optional[int],
        local_worker_token: str = "",
    ) -> None:
        worker_token = local_worker_token or fencing_token
        self.lock_deregister(job_id, fencing_token, worker_token)
        with self.active_jobs_lock:
            is_current_worker = self.active_job_tokens.get(job_id) in (
                None, worker_token,
            )
            if self.running_worker_tokens.get(job_id) == worker_token:
                self.running_worker_tokens.pop(job_id, None)
            current = self.active_runners.get(job_id)
            if current is not None and current[0] == worker_token:
                self.active_runners.pop(job_id, None)
            self.terminal_cas.release(job_id, f"worker:{worker_token}")
            if is_current_worker:
                self.abort_requested_job_ids.discard(job_id)
                self.force_abort_job_ids.discard(job_id)
                # #1006: 恢复动作（ABORT_LOCAL/CLEANUP）可能在 worker 退出前
                # 先行 clear_fencing_token，使 lock_deregister 经 lease_renewer
                # 映射取不到 device_id → _active_device_ids 占位残留、同设备
                # 新 Job 被永久 skip_device_busy。release 自带的 device_id 是
                # worker 上下文快照，本 worker 仍为 current 时在锁内补偿清理
                # （幂等）。被新 token 取代的旧 worker（is_current_worker=False）
                # 不得清除新 worker 的设备占位。
                #
                # #1203: token 已消失（None 分支）可能是「本 job 残留占位待清」
                # （#1006 流程：deregister 取不到 device 未清占位）也可能是
                # 「权威清理已清占位、继任 job 已重占同设备」。启用
                # active_device_owner 归属跟踪后，仅当该设备当前归属本 job（或
                # 无归属）才 discard；归属已转给其他 job 时不得动，否则旧 worker
                # 迟到退出会清掉继任 job 的占位、打开同设备第三次并发派发窗口。
                if device_id is not None:
                    owner_map = self.active_device_owner
                    if (
                        owner_map is None
                        or owner_map.get(device_id) in (None, job_id)
                    ):
                        self.active_device_ids.discard(device_id)
                        if owner_map is not None:
                            owner_map.pop(device_id, None)


def _validate_pipeline_def(pipeline_def: Optional[Dict[str, Any]]) -> Optional[str]:
    """Validate pipeline structure via the shared contract validator.

    This function is a thin adapter that converts the shared
    ``validate_lifecycle_semantics`` return type to the str-or-None form
    expected by the agent job runner.
    """
    from .contracts.pipeline_validator import validate_pipeline_def

    if not pipeline_def or not isinstance(pipeline_def, dict):
        return "pipeline_def is required"

    ok, errors = validate_pipeline_def(pipeline_def)
    if ok:
        return None
    return "; ".join(errors)


def _complete_job_if_current_worker(
    *,
    state: JobRunnerState,
    job_id: int,
    local_worker_token: str,
    api_url: str,
    payload: Dict[str, Any],
    fencing_token: str,
    local_db: Optional[Any],
    suppress_reason: str,
) -> bool:
    terminal_claimant = f"worker:{local_worker_token}"
    with state.active_jobs_lock:
        if (
            job_id not in state.active_job_ids
            or state.active_job_tokens.get(job_id) != local_worker_token
        ):
            logger.info(
                "run_complete_suppressed_superseded_worker job_id=%d status=%s reason=%s worker=%s",
                job_id,
                payload.get("status"),
                suppress_reason,
                local_worker_token,
            )
            return False
        if not state.terminal_cas.try_claim(job_id, terminal_claimant):
            logger.info(
                "run_complete_suppressed_terminal_cas job_id=%d status=%s "
                "reason=%s claimant=%s owner=%s",
                job_id,
                payload.get("status"),
                suppress_reason,
                terminal_claimant,
                state.terminal_cas.owner(job_id),
            )
            return False

    complete_job(
        api_url,
        job_id,
        payload,
        fencing_token=fencing_token,
        local_db=local_db,
    )
    return True


def _arrive_patrol_barrier_preengine(
    run: Dict[str, Any],
    coordinator: Any,
    job_id: int,
) -> None:
    """#801: pre-engine 终态路径补记 INIT→PATROL barrier 到达。

    校验失败 / JobStartupError / submit 失败都会让作业直接终态且从不进入
    引擎——若不计数，同 wave 的健康 peer 会等满 barrier_timeout（缺省
    600s）后集体 FAILED（1 台小故障放大为整波失败）。条件与
    ``PipelineEngine._barrier_enabled`` 对齐：coordinator + PRH + ≥2 peers
    + STP_PHASE_BARRIER_ENABLED。失败仅告警，不影响终态路径本身。
    """
    if coordinator is None:
        return
    prh_id = run.get("plan_run_host_id")
    total = run.get("plan_run_host_total_job_count")
    if prh_id is None or not total or int(total) < 2:
        return
    if os.getenv("STP_PHASE_BARRIER_ENABLED", "1") in (
        "0", "false", "False", "no", "NO",
    ):
        return
    try:
        coordinator.set_barrier_total(prh_id, int(total), for_phase="PATROL")
        if coordinator.arrive_at_barrier(prh_id):
            coordinator.advance_phase(prh_id, "PATROL")
            logger.info(
                "barrier_preengine_last_arriver job=%d prh=%s", job_id, prh_id,
            )
    except Exception:
        logger.exception("barrier_preengine_arrive_failed job=%d", job_id)


def run_task_wrapper(
    run: Dict[str, Any],
    adb: Any,
    api_url: str,
    host_id: str,
    state: JobRunnerState,
    mq_producer: Optional[Any] = None,
    script_registry: Optional[Any] = None,
    local_db: Optional[Any] = None,
    patrol_cycle_checkpoint_store: Optional[Any] = None,
    operation_scheduler: Any = None,
    coordinator: Any = None,
    step_trace_uploader: Optional[Any] = None,  # #483
) -> None:
    """Run a claimed job in a worker thread and report its terminal state."""
    job_id = run["id"]
    fencing_token = run["fencing_token"]  # ADR-0019 Phase 2b: 强协议，缺字段直接暴露协议错误
    local_worker_token = run.get("local_worker_token") or fencing_token
    if not state.try_mark_worker_started(job_id, local_worker_token):
        logger.info(
            "run_skip_duplicate_worker job_id=%d token=%s worker=%s",
            job_id,
            fencing_token[:8] if fencing_token else "",
            local_worker_token,
        )
        return

    task_id = run.get("task_id")
    device_id = run.get("device_id")
    device_serial = run.get("device_serial", "")
    pipeline_def = run.get("pipeline_def")

    # ADR-0019 Phase 3a: register fencing_token + persist active_job before any work begins
    state.lock_register(job_id, fencing_token, device_id, device_serial, local_worker_token)

    # ADR-0026 Step 5b: stash scheduler + coordinator on the run dict so
    # pipeline_engine can acquire/release permits and report execution_state.
    if operation_scheduler is not None:
        run["stp_operation_scheduler"] = operation_scheduler
    if coordinator is not None:
        run["stp_coordinator"] = coordinator

    logger.info(
        "run_start job_id=%d task_id=%s device_id=%s device_serial=%s",
        job_id, task_id, device_id, device_serial,
    )

    try:
        update_job(
            api_url,
            job_id,
            {"status": "RUNNING", "started_at": datetime.now(timezone.utc).isoformat(), "fencing_token": fencing_token},
        )
    except Exception as exc:
        logger.warning(
            "Heartbeat confirmation for job %s failed (non-fatal): %s",
            job_id,
            exc,
        )

    try:
        pipeline_error = _validate_pipeline_def(pipeline_def)
    except Exception as exc:
        logger.exception("pipeline_validation_crashed job_id=%d", job_id)
        pipeline_error = f"pipeline validation error: {exc}"

    if pipeline_error is not None:
        _complete_job_if_current_worker(
            state=state,
            job_id=job_id,
            local_worker_token=local_worker_token,
            api_url=api_url,
            payload={
                "status": "FAILED",
                "exit_code": 1,
                "error_code": "PIPELINE_REQUIRED",
                "error_message": pipeline_error,
            },
            fencing_token=fencing_token,
            local_db=local_db,
            suppress_reason="pipeline_invalid",
        )
        _arrive_patrol_barrier_preengine(run, coordinator, job_id)  # #801
        state.release(job_id, fencing_token, device_id, local_worker_token=local_worker_token)
        return

    session: Optional[JobSession] = None
    if job_wants_watcher(
        run,
        globally_enabled=state.watcher_globally_enabled,
        plan_default=state.watcher_plan_default,
    ):
        try:
            session = JobSession(
                job_payload=run,
                host_id=host_id,
                log_dir=str(get_run_log_dir(job_id)),
                lock_register=lambda _jid: None,
                lock_deregister=lambda _jid: None,
                device_id_register=None,
                device_id_deregister=None,
            )
            session.__enter__()
            # T3: make watcher catchup observable — distinguish a recovery-driven
            # re-attach (Agent restart → RESUME → JobSession) from a fresh claim.
            if run.get("recovery_resumed"):
                logger.info(
                    "watcher_catchup_reattach job_id=%d serial=%s watcher_id=%s cap=%s",
                    job_id, device_serial,
                    session.summary.watcher_id, session.summary.watcher_capability,
                )
        except JobStartupError as exc:
            logger.error(
                "job_session_start_failed job_id=%d reason=%s: %s",
                job_id, exc.reason_code, exc,
            )
            _complete_job_if_current_worker(
                state=state,
                job_id=job_id,
                local_worker_token=local_worker_token,
                api_url=api_url,
                payload={
                    "status": "FAILED",
                    "exit_code": 1,
                    "error_code": "WATCHER_START_FAIL",
                    "error_message": str(exc),
                },
                fencing_token=fencing_token,
                local_db=local_db,
                suppress_reason="watcher_start_failed",
            )
            _arrive_patrol_barrier_preengine(run, coordinator, job_id)  # #801
            state.release(job_id, fencing_token, device_id, local_worker_token=local_worker_token)
            return

    teardown_resume = None
    if run.get("teardown_resumed"):
        teardown_resume = {
            "phase": "teardown",
            "termination_reason": run.get("termination_reason") or "timeout",
            "footprint_families": run.get("footprint_families") or [],
            "disarm_results": run.get("disarm_results") or {},
        }

    def recover_patrol(jid: int, token: str, retry: Retry) -> Optional[PatrolStop]:
        handler = state.on_job_not_running_recovery
        if not handler or jid != job_id or token != fencing_token or device_id is None:
            return PatrolStop.FENCED
        worker = PatrolWorker(
            job_id, device_id, device_serial, fencing_token,
            lambda: state.patrol_stop(job_id, device_id, local_worker_token),
        )
        return handler(worker, retry)

    try:
        result = execute_pipeline_run(
            pipeline_def,
            job_id,
            device_serial,
            adb,
            api_url,
            host_id=host_id,
            mq_producer=mq_producer,
            script_registry=script_registry,
            local_db=local_db,
            is_aborted=lambda: state.is_lease_lost(job_id, local_worker_token),
            fencing_token=fencing_token,
            on_job_not_running_recovery=recover_patrol,
            watcher_capability=(
                session.summary.watcher_capability if session is not None else None
            ),
            patrol_cycle_checkpoint_store=patrol_cycle_checkpoint_store,
            on_engine_started=lambda engine: state.attach_runner(
                job_id, local_worker_token, engine,
            ),
            on_engine_stopped=lambda engine: state.detach_runner(
                job_id, local_worker_token, engine,
            ),
            operation_scheduler=operation_scheduler,
            coordinator=coordinator,
            device_id=device_id,
            plan_run_host_id=run.get("plan_run_host_id"),
            barrier_total=run.get("plan_run_host_total_job_count"),
            step_trace_uploader=step_trace_uploader,
            teardown_resume=teardown_resume,
            network_session=run.get("network_session"),
            segment_bindings=run.get("segment_bindings"),
            segment_watermarks=run.get("segment_watermarks"),
        )

        watcher_summary = None
        if session is not None:
            try:
                session.__exit__(None, None, None)
                watcher_summary = session.summary.to_complete_payload()
            except Exception:
                logger.exception("job_session_exit_failed job_id=%d", job_id)
            finally:
                session = None

        if result.get("patrol_fenced"):
            logger.warning("patrol_fenced_skip_complete job=%d", job_id)
            return

        complete_payload = {
            "status": result["status"],
            "exit_code": result["exit_code"],
            "error_code": result.get("error_code"),
            "error_message": result.get("error_message"),
            "log_summary": result.get("log_summary"),
            "artifact": result.get("artifact"),
        }
        if watcher_summary is not None:
            complete_payload["watcher_summary"] = watcher_summary
        if isinstance(result.get("disarm_results"), dict):
            complete_payload["disarm_results"] = result["disarm_results"]
        # B8: preserve atomic_commit terminal fields through worker rebuild.
        for key in (
            "atomic_group_completed",
            "completed_during_abort_drain",
            "finishing_kind",
            "abort_mode",
            "atomic_group_evidence",
        ):
            if key in result and result.get(key) is not None:
                complete_payload[key] = result[key]

        if _complete_job_if_current_worker(
            state=state,
            job_id=job_id,
            local_worker_token=local_worker_token,
            api_url=api_url,
            payload=complete_payload,
            fencing_token=fencing_token,
            local_db=local_db,
            suppress_reason="worker_superseded_after_run",
        ):
            net_sess = run.get("network_session")
            usbnet_disarm = (complete_payload.get("disarm_results") or {}).get("usb_net")
            if (
                isinstance(net_sess, dict)
                and net_sess.get("source") != "manual"
                and net_sess.get("session_id") is not None
                and isinstance(usbnet_disarm, dict)
                and usbnet_disarm.get("result") == "confirmed"
            ):
                try:
                    ledger = UsbNetLedger()
                    sid = int(net_sess["session_id"])
                    gen = net_sess.get("generation")
                    if gen is not None:
                        confirm_usbnet_session_settled(
                            ledger,
                            session_id=sid,
                            generation=int(gen),
                            serial=device_serial,
                            require_local_confirmed=False,
                        )
                    else:
                        ledger.remove_entry(sid)
                except Exception:
                    logger.debug("usbnet_ledger_cleanup_after_complete_failed", exc_info=True)
            logger.info("run_complete", extra={"job_id": job_id, "status": result["status"]})
    except TerminalReportLostError:
        # #1005: 终态双故障（HTTP + outbox 均失败）。complete_job 已记 error
        # 并 raise——不得再包装成 AGENT_ERROR 二次上报：会覆盖真实脚本结果，
        # 且二次上报在同样的故障下必然再次失败。恢复依据由
        # _cleanup_after_job_exit 的 has_terminal_fact 守卫保留。
        raise
    except Exception as exc:
        logger.exception("run_failed job=%d: %s", job_id, exc)
        watcher_summary = None
        if session is not None:
            try:
                session.__exit__(type(exc), exc, exc.__traceback__)
                watcher_summary = session.summary.to_complete_payload()
            except Exception:
                logger.exception("job_session_exit_failed_on_error job_id=%d", job_id)
            finally:
                session = None
        failure_payload = {
            "status": "FAILED",
            "exit_code": 1,
            "error_code": "AGENT_ERROR",
            "error_message": str(exc),
        }
        if watcher_summary is not None:
            failure_payload["watcher_summary"] = watcher_summary
        _complete_job_if_current_worker(
            state=state,
            job_id=job_id,
            local_worker_token=local_worker_token,
            api_url=api_url,
            payload=failure_payload,
            fencing_token=fencing_token,
            local_db=local_db,
            suppress_reason="worker_superseded_after_exception",
        )
    finally:
        if coordinator is not None:
            # The coordinator indexes by job alone. Serialize this removal
            # with active-worker registration so it cannot evict a successor.
            with state.active_jobs_lock:
                if state.active_job_tokens.get(job_id) in (None, local_worker_token):
                    coordinator.deregister_job(job_id)
        state.release(job_id, fencing_token, device_id, local_worker_token=local_worker_token)
