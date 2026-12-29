"""precheck_reaper — Reconcile stale precheck PlanRun rows.

Runs as an APScheduler periodic job.  Scans for ``status='RUNNING'`` PlanRun
rows that have **no** child ``JobInstance`` rows (meaning the dispatch gate
never materialised jobs), inspects their ``run_context.dispatch_state`` and
the associated SAQ job status, and either:

- **re-enqueues** the precheck task when the SAQ job is missing entirely
  and the re-enqueue cap has not been reached, or
- **fails** the PlanRun when the SAQ job was aborted/swept, or the worker
  that owns it is no longer alive while the job appears stale.

The reaper is a pure sync function (APScheduler thread-pool job) and uses
the sync SAQ helpers exposed by ``backend.core.task_queue`` to peek at
queue state without deadlocking the main event loop.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from backend.services.audit_writer import record_audit
from backend.core.database import SessionLocal
from backend.core.job_timeout_config import (
    PRECHECK_ACTIVE_STALE_SECONDS,
    PRECHECK_QUEUE_STALE_SECONDS,
)
from backend.models.enums import PlanRunStatus
from backend.models.job import JobInstance
from backend.models.plan_run import PlanRun
from backend.services.state_machine import PlanRunStateMachine

# Import sync SAQ helpers at module level so tests can patch them.
# The underlying functions safely return None when the queue is not initialised.
from backend.core.task_queue import (
    EnqueueSyncError,
    get_saq_job_state_sync,
    is_worker_alive_sync,
    enqueue_sync,
)

from backend.core.settings.scheduler import get_scheduler_settings

logger = logging.getLogger(__name__)



def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_stale_iso(iso_ts: str | None, stale_seconds: int) -> bool:
    """Return True if *iso_ts* is more than *stale_seconds* in the past."""
    if not iso_ts:
        return False
    try:
        if iso_ts.endswith("Z"):
            ts = datetime.strptime(iso_ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                tzinfo=timezone.utc
            )
        elif "+" in iso_ts or iso_ts.count("-") > 2:
            ts = datetime.fromisoformat(iso_ts)
        else:
            ts = datetime.strptime(iso_ts, "%Y-%m-%dT%H:%M:%S.%f").replace(
                tzinfo=timezone.utc
            )
        return (_utc_now() - ts).total_seconds() > stale_seconds
    except (ValueError, TypeError):
        logger.debug("_is_stale_iso parse failure iso=%r", iso_ts)
        return False


def _is_stale_epoch_ms(epoch_ms: int | float | None, stale_seconds: int) -> bool:
    """Return True if *epoch_ms* is more than *stale_seconds* ago."""
    if epoch_ms is None:
        return False
    try:
        return (time.time() - float(epoch_ms) / 1000.0) > stale_seconds
    except (TypeError, ValueError):
        return False


def _fail_plan_run(pr: PlanRun, db: Session, reason: str) -> None:
    """Transition a RUNNING PlanRun to FAILED with a clear reason."""
    PlanRunStateMachine.transition(pr, PlanRunStatus.FAILED, reason=reason)
    pr.ended_at = _utc_now()
    run_ctx = dict(pr.run_context or {})
    dispatch_state = dict(run_ctx.get("dispatch_state") or {})
    dispatch_state["status"] = "failed"
    dispatch_state["last_error"] = reason
    dispatch_state["completed_at"] = _utc_iso()
    run_ctx["dispatch_state"] = dispatch_state

    summary = dict(pr.result_summary or {})
    summary["precheck_failed"] = True
    summary["reason"] = reason
    pr.result_summary = summary
    pr.run_context = run_ctx
    flag_modified(pr, "run_context")
    record_audit(
        db,
        action="plan_dispatch_gate_failed",
        resource_type="plan_run",
        resource_id=pr.id,
        details={"reason": reason, "source": "precheck_reaper"},
        username="system",
    )
    db.commit()
    logger.warning("precheck_reaper_failed plan_run=%d reason=%s", pr.id, reason)
    from backend.services.plan_run_finalization import notify_plan_run_terminal
    notify_plan_run_terminal(
        pr,
        new_status=PlanRunStatus.FAILED,
        error_message=f"precheck_reaper: {reason}",
    )


def _patch_dispatch_state(pr: PlanRun, db: Session, **patch: Any) -> None:
    """Update dispatch_state fields without touching other run_context keys."""
    run_ctx = dict(pr.run_context or {})
    dispatch_state = dict(run_ctx.get("dispatch_state") or {})
    dispatch_state.update(patch)
    run_ctx["dispatch_state"] = dispatch_state
    pr.run_context = run_ctx
    flag_modified(pr, "run_context")
    db.commit()


def reconcile_stale_precheck_runs(db: Session | None = None) -> dict[str, int]:
    """Scan for orphan precheck PlanRun rows and take corrective action.

    Can be called from tests with an explicit ``db=`` session, or from the
    scheduler with no arguments (opens its own session).
    """
    own_session = db is None
    if own_session:
        db = SessionLocal()

    try:
        summary: dict[str, int] = {
            "checked": 0,
            "reenqueued": 0,
            "failed": 0,
            "skipped": 0,
        }

        runs = (
            db.query(PlanRun)
            .filter(PlanRun.status == "RUNNING")
            .all()
        )

        for pr in runs:
            # Only inspect runs that have no materialised jobs yet.
            has_jobs = db.query(JobInstance.id).filter(
                JobInstance.plan_run_id == pr.id
            ).first()
            if has_jobs:
                continue

            state = dict((pr.run_context or {}).get("dispatch_state") or {})
            if not state or not state.get("enqueue_key"):
                continue

            # Avoid touching runs that already reached a terminal dispatch_state.
            if state.get("status") in ("completed", "failed"):
                summary["skipped"] += 1
                continue

            job = get_saq_job_state_sync(state["enqueue_key"])
            summary["checked"] += 1

            # ── Case 1: SAQ job was aborted / swept ──────────────────────
            if job and job.get("status") == "aborted":
                _fail_plan_run(
                    pr, db,
                    f"precheck_job_aborted:{job.get('error') or 'unknown'}",
                )
                summary["failed"] += 1
                continue

            # ── Case 2: SAQ job is active but the owning worker is gone ──
            if (
                job
                and job.get("status") == "active"
                and _is_stale_epoch_ms(
                    job.get("started"), PRECHECK_ACTIVE_STALE_SECONDS
                )
                and not is_worker_alive_sync(job.get("worker_id"))
            ):
                _fail_plan_run(pr, db, "precheck_worker_lost")
                summary["failed"] += 1
                continue

            # ── Case 3: SAQ job missing entirely — re-enqueue once ───────
            if (
                not job
                and state.get("started_at") is None
                and int(state.get("requeue_attempts") or 0)
                < get_scheduler_settings().max_precheck_reenqueue_attempts
                and _is_stale_iso(
                    state.get("enqueued_at"), PRECHECK_QUEUE_STALE_SECONDS
                )
            ):
                try:
                    enqueue_sync(
                        "precheck_and_dispatch_task",
                        key=state["enqueue_key"],
                        timeout=600,
                        retries=1,
                        required=True,
                        plan_run_id=pr.id,
                    )
                except EnqueueSyncError as exc:
                    logger.warning(
                        "precheck_reaper_reenqueue_failed plan_run=%d err=%s",
                        pr.id,
                        exc,
                    )
                    _patch_dispatch_state(
                        pr,
                        db,
                        last_error=f"precheck_reenqueue_failed:{exc}",
                    )
                    summary["skipped"] += 1
                    continue
                _patch_dispatch_state(
                    pr,
                    db,
                    requeue_attempts=int(state.get("requeue_attempts") or 0) + 1,
                    status="queued",
                    last_error="precheck_job_missing_reenqueued",
                )
                summary["reenqueued"] += 1
                continue

            if (
                not job
                and state.get("started_at") is None
                and int(state.get("requeue_attempts") or 0)
                >= get_scheduler_settings().max_precheck_reenqueue_attempts
                and _is_stale_iso(
                    state.get("enqueued_at"), PRECHECK_QUEUE_STALE_SECONDS,
                )
            ):
                _fail_plan_run(pr, db, "precheck_requeue_exhausted")
                summary["failed"] += 1
                continue

            summary["skipped"] += 1

        if summary["checked"]:
            logger.info(
                "precheck_reaper_done checked=%d reenqueued=%d failed=%d skipped=%d",
                summary["checked"],
                summary["reenqueued"],
                summary["failed"],
                summary["skipped"],
            )

    finally:
        if own_session:
            db.close()

    return summary


def precheck_reaper_job() -> None:
    """APScheduler-compatible callback (sync, runs in thread pool)."""
    reconcile_stale_precheck_runs()
    reconcile_stale_precheck_v2()


# ── ADR-0026 V2: stale PRECHECK recovery (admission queue) ────────────────────



def _recover_stale_precheck_run(
    db: Session,
    run_id: int,
    stale_deadline: datetime,
    now: datetime,
) -> str:
    """Lock-reread + conditional recovery of one stale PRECHECK PlanRun.

    R06-F02 (#987): the candidate scan is lock-free, and between that
    snapshot and this write the admission transaction may have committed
    RUNNING (with materialised jobs) or the user may have aborted the run to
    FAILED.  Writing on the stale snapshot would overwrite either outcome —
    QUEUED with live jobs, or a committed FAILED whose ``run_context`` lost
    the abort intent — so the row is re-read FOR UPDATE and the full stale
    predicate re-checked before any transition.  Attempt ownership is implied
    by the predicate: a rotated attempt is always accompanied by a state
    leaving PRECHECK or by a refreshed ``precheck_started_at`` (claim retries
    rewrite both), so ``status == PRECHECK`` with a started_at still beyond
    the deadline proves the attempt this reaper observed is still the one in
    charge.  Losing the lock race to admission/abort/another reaper yields
    "skipped".

    Returns ``"requeued"``, ``"failed"`` or ``"skipped"``.
    """
    from datetime import timedelta

    pr = db.execute(
        select(PlanRun)
        .where(PlanRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if pr is None:
        db.rollback()
        return "skipped"
    if (
        pr.status != PlanRunStatus.PRECHECK.value
        or pr.precheck_started_at is None
        or pr.precheck_started_at >= stale_deadline
    ):
        # admission 已提交 RUNNING / abort 已提交 FAILED / 其他 reaper 已回收。
        db.rollback()
        logger.info(
            "admission_reaper_skip_recovered plan_run=%d status=%s",
            run_id, pr.status,
        )
        return "skipped"

    run_ctx = dict(pr.run_context or {})
    attempts = int(run_ctx.get("admission_requeue_attempts") or 0)

    # #797: 健康慢准入保护——大 fleet（60+ host）Phase A 逐 host RPC/SSH 推
    # 脚本常态超过 PRECHECK_ACTIVE_STALE_SECONDS；此时 SAQ admission job 可能
    # 仍在 queued/active 且 worker 存活。盲重排会 3 轮耗尽 attempts 把本可
    # 成功的准入判 FAILED（重排后旧 job 醒来终会因非 owner 退出，无并发双
    # 准入，但是可重复假失败）。仿 V1：job 仍排队或 worker 存活 → 跳过本轮
    # （不消耗重排次数）；job 缺失或 worker 已死才走既有重排/失败路径。
    saq_key = f"admission:{run_id}:{pr.admission_attempt_id}"
    saq_job = get_saq_job_state_sync(saq_key)
    if saq_job is not None:
        saq_status = saq_job.get("status")
        if saq_status == "queued":
            db.rollback()
            logger.info(
                "admission_reaper_skip_saq_pending plan_run=%d attempt=%s",
                run_id, pr.admission_attempt_id,
            )
            return "skipped"
        if saq_status == "active" and is_worker_alive_sync(saq_job.get("worker_id")):
            db.rollback()
            logger.info(
                "admission_reaper_skip_worker_alive plan_run=%d attempt=%s worker=%s",
                run_id, pr.admission_attempt_id, saq_job.get("worker_id"),
            )
            return "skipped"

    if attempts >= get_scheduler_settings().max_admission_requeue_attempts:
        PlanRunStateMachine.transition(
            pr, PlanRunStatus.FAILED, reason="admission_requeue_exhausted",
        )
        pr.ended_at = now
        pr.result_summary = {
            "precheck_failed": True,
            "reason": "admission_requeue_exhausted",
            "attempts": attempts,
        }
        pr.run_context = run_ctx
        flag_modified(pr, "run_context")
        record_audit(
            db,
            action="plan_admission_failed",
            resource_type="plan_run",
            resource_id=pr.id,
            details={"reason": "admission_requeue_exhausted", "attempts": attempts},
            username="system",
        )
        db.commit()
        logger.warning(
            "admission_reaper_failed plan_run=%d attempts=%d", pr.id, attempts,
        )
        from backend.services.plan_run_finalization import notify_plan_run_terminal
        notify_plan_run_terminal(
            pr,
            new_status=PlanRunStatus.FAILED,
            error_message="precheck_reaper: admission_requeue_exhausted",
        )
        return "failed"

    PlanRunStateMachine.transition(
        pr, PlanRunStatus.QUEUED, reason="precheck_stale_requeue",
    )
    pr.queue_reason = "PRECHECK_STALE"
    pr.next_admission_at = now + timedelta(
        seconds=get_scheduler_settings().admission_requeue_backoff_seconds * (attempts + 1)
    )
    pr.admission_attempt_id = None
    pr.precheck_started_at = None
    if pr.enqueued_at is None:
        pr.enqueued_at = now
    run_ctx["admission_requeue_attempts"] = attempts + 1
    pr.run_context = run_ctx
    flag_modified(pr, "run_context")
    record_audit(
        db,
        action="plan_admission_requeued",
        resource_type="plan_run",
        resource_id=pr.id,
        details={
            "reason": "precheck_stale",
            "attempt": attempts + 1,
            "next_admission_at": pr.next_admission_at.isoformat(),
        },
        username="system",
    )
    db.commit()
    logger.warning(
        "admission_reaper_requeued plan_run=%d attempt=%d", pr.id, attempts + 1,
    )
    return "requeued"


def reconcile_stale_precheck_v2(db: Session | None = None) -> dict[str, int]:
    """Recover PlanRuns stuck in PRECHECK (pump/SAQ/backend died mid-admission).

    Priority is QUEUED recovery (invariant ④ — admission competition and
    infrastructure loss are retryable scheduling outcomes); only after
    ``MAX_ADMISSION_REQUEUE_ATTEMPTS``（Settings `max_admission_requeue_attempts`）
    consecutive stale PRECHECKs does the run
    fail. With the feature flag off no PRECHECK rows exist, so this scan is a
    single indexed no-op query per tick.

    Notes:
    - ``enqueued_at`` is preserved on requeue — aging keeps its original basis.
    - ``next_admission_at`` gets a backoff so a crash-looping pump does not
      hot-spin one run.
    - The scan itself is lock-free; each candidate is recovered through
      :func:`_recover_stale_precheck_run`, which lock-rereads the row and
      re-checks the stale predicate before writing (#987).
    """
    from datetime import timedelta

    own_session = db is None
    if own_session:
        db = SessionLocal()

    try:
        summary: dict[str, int] = {"checked": 0, "requeued": 0, "failed": 0}
        now = _utc_now()
        stale_deadline = now - timedelta(seconds=PRECHECK_ACTIVE_STALE_SECONDS)

        runs = (
            db.query(PlanRun.id)
            .filter(
                PlanRun.status == PlanRunStatus.PRECHECK.value,
                # U1a C2 / #4685：V2 PRECHECK 由 V2AdmissionPump 独占回收；保留
                # run_context IS NULL 与 V1 Run（不误伤存量）。
                func.coalesce(
                    PlanRun.run_context["execution_engine"].astext, ""
                ) != "v2",
                PlanRun.precheck_started_at.isnot(None),
                PlanRun.precheck_started_at < stale_deadline,
            )
            .order_by(PlanRun.id.asc())
            .all()
        )

        errored = 0
        for (run_id,) in runs:
            summary["checked"] += 1
            try:
                outcome = _recover_stale_precheck_run(db, run_id, stale_deadline, now)
            except Exception:
                # #1559：单候选故障（典型是 SAQ 读异常——`get_saq_job_state_sync` /
                # `is_worker_alive_sync` 是裸 `future.result(timeout=3.0)`，Redis
                # 抖动会抛 TimeoutError/RedisError）不得中断整轮扫描，否则本 tick
                # 其余 stale PRECHECK 全部得不到恢复——而 reaper 是它们唯一的
                # 恢复通道。清掉失败事务再继续，避免污染后续候选。
                logger.exception(
                    "admission_reaper_candidate_failed plan_run=%d", run_id,
                )
                db.rollback()
                errored += 1
                continue
            if outcome == "requeued":
                summary["requeued"] += 1
            elif outcome == "failed":
                summary["failed"] += 1

        if summary["checked"]:
            logger.info(
                "admission_reaper_done checked=%d requeued=%d failed=%d errored=%d",
                summary["checked"], summary["requeued"], summary["failed"], errored,
            )

        return summary
    finally:
        if own_session:
            db.close()
