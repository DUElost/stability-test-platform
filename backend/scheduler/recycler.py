"""
Job Recycler — timeout recovery for JobInstance lifecycle.

Complements the session watchdog and Reconciler by handling:
- PENDING timeout: agent never claimed the job → FAILED + release lease
- RUNNING timeout: job lost contact → UNKNOWN (lease stays ACTIVE; Reconciler finalizes)
- Artifact file pruning: delete physical files referenced by old StepTrace records

Host heartbeat timeout is handled by session_watchdog.py.
Lease expiration is handled by device_lease_reconciler.py (ADR-0019 Phase 4b).

Entry point: ``recycle_once()`` is invoked by APScheduler IntervalTrigger
(see ``app_scheduler.py``).
"""

from backend.services.device_return import job_guard_deadline
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

from sqlalchemy import DateTime, Integer, and_, case, cast, exists, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB as PG_JSONB
from sqlalchemy.orm import aliased

from backend.services.audit_writer import record_audit
from backend.core.database import SessionLocal
from backend.core.db_overload_state import recent_liveness_disruption
from backend.realtime.socketio_server import schedule_emit
from backend.core.metrics import (
    recycler_runs,
    recycler_timeouts,
    recycler_duration,
    device_lease_released,
    task_run_state_changes,
    task_run_total,
    post_completion_cutoff_jobs,
)
from backend.models.enums import HostStatus, JobStatus, TERMINAL_JOB_STATUSES
from backend.models.host import Host
from backend.models.job import JobInstance, StepTrace
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.plan_run import PlanRun
from backend.services.device_return import handle_job_lease_release_sync
from backend.services.network_supply import release_unclaimed_network_sessions_sync
from backend.services.post_completion import get_post_completion_persist_failure_count
from backend.services.vbus_flash_admission import is_flash_lane_pipeline

from backend.core.settings.scheduler import get_scheduler_settings


def _sched():
    """调度域 Settings 惰性取值（ADR-0042 P1 试点；不读 .env 文件）。"""
    return get_scheduler_settings()


logger = logging.getLogger(__name__)

from backend.core.job_timeout_config import (
    DISPATCHED_TIMEOUT_SECONDS,
    EXECUTING_DISARM,
    HOST_HEARTBEAT_TIMEOUT_SECONDS,
    PATROL_STALL_MULTIPLIER,
    PATROL_RUNNING_HEARTBEAT_TIMEOUT_SECONDS,
    RUNNING_HEARTBEAT_TIMEOUT_SECONDS,
    STEP_TRACE_STALL_SECONDS,
    disarm_grace_protects,
    running_heartbeat_timeout_seconds,
)

# ADR-0022 D10: patrol-heartbeat stall detection

# ── ADR-0026 §3 (Step 5a): per-execution_state timeout clocks ────────────────
# WAITING_* / PATROL_SLEEP jobs are legally idle (invariant ②) — their
# liveness is judged by the per-host Coordinator heartbeat, not by the
# per-job execution heartbeat. Window is provisional (ADR 待定清单) until
# stress tests calibrate it; must stay comfortably above the Agent
# coordinator heartbeat cadence (lands in Step 5b).

_WAITING_EXECUTION_STATES = {
    "WAITING_EXECUTION_SLOT",
    "PATROL_SLEEP",
    "WAITING_BARRIER",
}
_KNOWN_EXECUTION_STATES = _WAITING_EXECUTION_STATES | {"EXECUTING_STEP", EXECUTING_DISARM}


def _coordinator_heartbeats(db, jobs) -> dict[tuple[int, str], "datetime | None"]:
    """Prefetch PlanRunHost.coordinator_heartbeat_at for a recycler batch.

    Keyed by (plan_run_id, host_id). Callers must treat a missing/None value
    as "no coordinator signal" — the job is judged not-reported (see
    ``_running_liveness_anchor``).
    """
    from backend.models.plan_run import PlanRunHost

    keys = {
        (job.plan_run_id, job.host_id)
        for job in jobs
        if job.plan_run_id is not None and job.host_id
    }
    if not keys:
        return {}
    rows = db.execute(
        select(
            PlanRunHost.plan_run_id,
            PlanRunHost.host_id,
            PlanRunHost.coordinator_heartbeat_at,
        ).where(
            tuple_(PlanRunHost.plan_run_id, PlanRunHost.host_id).in_(list(keys))
        )
    ).all()
    return {
        (row.plan_run_id, row.host_id): _aware_dt(row.coordinator_heartbeat_at)
        for row in rows
    }




def _plan_run_contexts(db, jobs) -> dict[int, dict]:
    """候选阶段预取 PlanRun.run_context（仅预筛，不作最终写入事实）。"""
    ids = {job.plan_run_id for job in jobs if getattr(job, "plan_run_id", None)}
    if not ids:
        return {}
    rows = db.execute(
        select(PlanRun.id, PlanRun.run_context).where(PlanRun.id.in_(list(ids)))
    ).all()
    out: dict[int, dict] = {}
    for row in rows:
        ctx = row.run_context if isinstance(row.run_context, dict) else {}
        out[row.id] = ctx
    return out


def _latest_committed_run_context(db, plan_run_id: int | None) -> dict:
    """最终写入口：列投影读取库中最新已提交 run_context。

    不用 Session.get / 全量 ORM 实体，避免 identity map 返回预取阶段的旧对象；
    也不在已有 job 行锁之后追加 PlanRun 行锁（保持现行锁序）。
    """
    if plan_run_id is None:
        return {}
    row = db.execute(
        select(PlanRun.run_context).where(PlanRun.id == plan_run_id)
    ).first()
    if row is None:
        return {}
    ctx = row[0]
    return ctx if isinstance(ctx, dict) else {}


def _disarm_grace_blocks_recycle(job, run_context: dict | None, now: datetime) -> bool:
    """§3.3.2 A：受保护解除中的 job 不得被通用回收写入 UNKNOWN（候选预筛可用）。"""
    return disarm_grace_protects(job, run_context or {}, now)


def _final_disarm_grace_blocks_write(db, job, now: datetime) -> bool:
    """running-timeout / step-trace-stall 最终写入口共用的保护复验。

    同时使用当前 job 行状态/进度与数据库最新已提交的 PlanRun.run_context；
    陈旧候选在预取后、写入前转为受保护解除时必须放弃写入（v1.5 §3.3.2 A/E）。
    """
    fresh = db.execute(select(JobInstance).where(
        JobInstance.id == job.id,
    ).with_for_update().execution_options(populate_existing=True)).scalars().first()
    if fresh is None or fresh.status != JobStatus.RUNNING.value:
        return True
    job = fresh
    # Collection time can precede a concurrently committed stage receipt.
    now = max(now, datetime.now(timezone.utc))
    # ADR-0065 / B12 U1：统一 FinishingGuard 入口（finishing_guard ∪ 遗留 disarm_guard）
    if (
        getattr(job, "finishing_guard", None) is not None
        or getattr(job, "disarm_guard", None) is not None
    ):
        return job_guard_deadline(db, job, now) is not None
    return _disarm_grace_blocks_recycle(
        job,
        _latest_committed_run_context(db, getattr(job, "plan_run_id", None)),
        now,
    )

def _running_liveness_anchor(job, coord_hb: dict) -> tuple["datetime | None", int]:
    """Select the liveness clock for a RUNNING job per ADR-0026 §3.

    Returns (anchor_datetime, timeout_seconds):
      - EXECUTING_STEP / EXECUTING_DISARM + execution heartbeat present →
        per-job executor clock (graded patrol/non-patrol window).
        Disarm grace protection is applied by callers before recycle.
      - WAITING_EXECUTION_SLOT / PATROL_SLEEP / WAITING_BARRIER + a
        coordinator heartbeat present → per-host coordinator clock (waiting
        is legal, invariant ②; only a dead coordinator counts).
      - Signal missing (NULL/unknown execution_state, or the state's own
        heartbeat absent) → "not reported": anchored at dispatch time
        (COALESCE(started_at, created_at) — never refreshed by LeaseRenewer)
        so the job still ages out into UNKNOWN after one full window.
        updated_at is deliberately NOT consulted: lease renewals must not be
        able to fake liveness (#288).
    """
    graded_timeout = running_heartbeat_timeout_seconds(
        job,
        patrol_stall_multiplier=PATROL_STALL_MULTIPLIER,
    )
    if job.execution_state in ("EXECUTING_STEP", EXECUTING_DISARM):
        exec_hb = _aware_dt(job.last_execution_heartbeat_at)
        if exec_hb is not None:
            return exec_hb, graded_timeout
        return _not_reported_anchor(job), graded_timeout

    if job.execution_state in _WAITING_EXECUTION_STATES:
        hb = coord_hb.get((job.plan_run_id, job.host_id))
        if hb is not None:
            return hb, _sched().coordinator_heartbeat_timeout_seconds
        return _not_reported_anchor(job), _sched().coordinator_heartbeat_timeout_seconds

    # NULL / unknown execution_state — nothing ever reported.
    return _not_reported_anchor(job), graded_timeout


def _not_reported_anchor(job) -> "datetime | None":
    """Dispatch-time anchor for jobs whose liveness signal never arrived."""
    return _aware_dt(getattr(job, "started_at", None)) or _aware_dt(
        getattr(job, "created_at", None)
    )



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_json_loads(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _aware_dt(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _patrol_stall_anchor(job: JobInstance, base_anchor: datetime | None) -> datetime | None:
    next_retry_at = _aware_dt(getattr(job, "next_retry_at", None))
    if next_retry_at is not None and (
        base_anchor is None or next_retry_at > base_anchor
    ):
        return next_retry_at
    return base_anchor


def _pg_json_path(base, *keys: str):
    expr = base
    for key in keys:
        expr = expr.op("->")(key)
    return expr


def _pg_json_text(base, *keys: str):
    expr = base
    for key in keys[:-1]:
        expr = expr.op("->")(key)
    return expr.op("->>")(keys[-1])


def _completed_init_steps_by_job(db, job_ids: list[int]) -> dict[int, tuple[int, datetime]]:
    if not job_ids:
        return {}

    rows = (
        db.query(
            StepTrace.job_id,
            func.count(func.distinct(StepTrace.step_id)),
            func.max(StepTrace.original_ts),
        )
        .filter(
            StepTrace.job_id.in_(job_ids),
            StepTrace.stage == "init",
            StepTrace.event_type == "COMPLETED",
        )
        .group_by(StepTrace.job_id)
        .all()
    )
    return {
        int(job_id): (int(completed_steps or 0), _aware_dt(init_completed_at))
        for job_id, completed_steps, init_completed_at in rows
        if init_completed_at is not None
    }


def _not_v2_job_clause():
    """排除拥有 V2JobStreamState 行的 V2 作业（V1 作业无该行，行为零变化）。"""
    return ~exists(select(1).where(V2JobStreamState.job_id == JobInstance.id))


def _collect_patrol_stall_candidates_py(db, now: datetime) -> list[tuple[JobInstance, int, float]]:
    candidates = (
        db.query(JobInstance)
        .filter(
            JobInstance.status == JobStatus.RUNNING.value,
            _not_v2_job_clause(),
        )
        .all()
    )
    init_completion = _completed_init_steps_by_job(db, [job.id for job in candidates])

    stall_list: list[tuple[float, JobInstance, int, float]] = []
    for job in candidates:
        # ADR-0026 §3 (Step 5a.1): WAITING_EXECUTION_SLOT / WAITING_BARRIER are
        # legally idle and must never be killed by patrol stall (invariant ②).
        # Only PATROL_SLEEP and not-yet-reported (NULL) execution_state are
        # candidates; EXECUTING_STEP is owned by the executor clock.
        if (
            job.execution_state is not None
            and job.execution_state not in ("PATROL_SLEEP",)
        ):
            continue
        pipeline_def = job.pipeline_def if isinstance(job.pipeline_def, dict) else _safe_json_loads(job.pipeline_def)
        patrol = (pipeline_def.get("lifecycle") or {}).get("patrol")
        if not isinstance(patrol, dict):
            continue
        interval = patrol.get("interval_seconds")
        if not isinstance(interval, int) or interval < 1:
            continue

        anchor = _aware_dt(job.last_patrol_heartbeat_at)
        if anchor is None:
            init_steps = (pipeline_def.get("lifecycle") or {}).get("init")
            init_steps = init_steps if isinstance(init_steps, list) else []
            if not init_steps:
                anchor = _aware_dt(job.started_at)
            else:
                completed = init_completion.get(job.id)
                if completed is None:
                    continue
                completed_steps, init_completed_at = completed
                if completed_steps < len(init_steps):
                    continue
                anchor = init_completed_at

        if anchor is None:
            continue

        anchor = _patrol_stall_anchor(job, anchor)
        if anchor is None:
            continue

        threshold = interval * PATROL_STALL_MULTIPLIER
        age = (now - anchor).total_seconds()
        overdue = age - threshold
        if overdue > 0:
            stall_list.append((overdue, job, interval, age))

    stall_list.sort(key=lambda item: item[0], reverse=True)
    return [(job, interval, age) for _overdue, job, interval, age in stall_list[:_sched().patrol_stall_batch_limit]]


def _build_patrol_stall_candidates_stmt(now: datetime):
    init_done = (
        select(
            StepTrace.job_id.label("job_id"),
            func.count(func.distinct(StepTrace.step_id)).label("completed_steps"),
            func.max(StepTrace.original_ts).label("init_completed_at"),
        )
        .where(
            StepTrace.stage == "init",
            StepTrace.event_type == "COMPLETED",
        )
        .group_by(StepTrace.job_id)
        .subquery()
    )

    interval_expr = cast(
        _pg_json_text(JobInstance.pipeline_def, "lifecycle", "patrol", "interval_seconds"),
        Integer,
    )
    init_steps_json = _pg_json_path(JobInstance.pipeline_def, "lifecycle", "init")
    init_step_count = func.jsonb_array_length(
        cast(func.coalesce(init_steps_json, cast(literal("[]"), PG_JSONB)), PG_JSONB)
    )
    anchor_expr = case(
        (JobInstance.last_patrol_heartbeat_at.isnot(None), JobInstance.last_patrol_heartbeat_at),
        (init_step_count == 0, JobInstance.started_at),
        (init_done.c.completed_steps >= init_step_count, init_done.c.init_completed_at),
        else_=None,
    )
    effective_anchor_expr = case(
        (
            and_(
                JobInstance.next_retry_at.isnot(None),
                or_(anchor_expr.is_(None), JobInstance.next_retry_at > anchor_expr),
            ),
            JobInstance.next_retry_at,
        ),
        else_=anchor_expr,
    )
    age_expr = func.extract(
        "epoch",
        cast(literal(now.isoformat()), DateTime(timezone=True)) - effective_anchor_expr,
    )
    overdue_expr = age_expr - (interval_expr * PATROL_STALL_MULTIPLIER)

    return (
        select(
            JobInstance,
            interval_expr.label("interval_seconds"),
            age_expr.label("age_seconds"),
            overdue_expr.label("overdue_seconds"),
        )
        .outerjoin(init_done, init_done.c.job_id == JobInstance.id)
        .where(
            JobInstance.status == JobStatus.RUNNING.value,
            interval_expr.isnot(None),
            interval_expr > 0,
            effective_anchor_expr.isnot(None),
            overdue_expr > 0,
            # ADR-0026 §3 (Step 5a.1): patrol stall only applies to PATROL_SLEEP
            # and not-yet-reported (NULL execution_state) jobs; WAITING_* and
            # WAITING_BARRIER are legally idle (invariant ②, operation not yet
            # started or waiting at a barrier) and must never be killed by
            # patrol stall — they are guarded by the per-state running clock.
            or_(
                JobInstance.execution_state.is_(None),        # not reported yet
                JobInstance.execution_state == "PATROL_SLEEP",
            ),
            _not_v2_job_clause(),
        )
        .order_by(overdue_expr.desc(), JobInstance.id.asc())
        .limit(_sched().patrol_stall_batch_limit)
    )


def _collect_patrol_stall_candidates(db, now: datetime) -> list[tuple[JobInstance, int, float]]:
    bind = db.get_bind() if hasattr(db, "get_bind") else None
    dialect = bind.dialect.name if bind is not None else ""
    if dialect == "postgresql":
        rows = db.execute(_build_patrol_stall_candidates_stmt(now)).all()
        return [
            (job, int(interval_seconds), float(age_seconds))
            for job, interval_seconds, age_seconds, _overdue_seconds in rows
        ]
    return _collect_patrol_stall_candidates_py(db, now)


def _mark_pending_timeout(
    db, job: JobInstance, now: datetime, reason: str,
    defer_aggregation: bool = False,
) -> bool:
    """PENDING timeout → FAILED + release lease (defensive, normally no-op).

    Only for jobs the Agent never claimed while the host had no RUNNING work.
    Jobs waiting behind an intentional parallel cap must remain PENDING
    (see recycle_once PENDING filter).

    ADR-0019 Phase 4c: release_lease_sync is kept as a safety net (normal
    PENDING path has no lease).

    ``defer_aggregation`` (#1172): on_job_terminal_sync 自管理提交（#986 契
    约）——不得在调用方的 begin_nested 内执行；置位时本函数只完成终态
    落库/租约/审计，聚合由调用方在 savepoint 提交后执行。
    """
    _terminal = {
        JobStatus.COMPLETED.value, JobStatus.FAILED.value,
        JobStatus.ABORTED.value, JobStatus.UNKNOWN.value,
    }
    if job.status in _terminal:
        return False
    if job.status != JobStatus.PENDING.value:
        return False  # Phase 4c: only PENDING; RUNNING handled by _mark_running_timeout

    old_status = job.status
    updated = db.execute(
        update(JobInstance)
        .execution_options(synchronize_session=False)
        .where(
            JobInstance.id == job.id,
            JobInstance.status == JobStatus.PENDING.value,
        )
        .values(
            status=JobStatus.FAILED.value,
            status_reason=reason,
            ended_at=now,
            updated_at=now,
            # #116: 本路径不经 JobStateMachine.transition，直接 SQL 写终态。
            # PENDING 阶段 execution_state 理论恒为 NULL，这里防御性保持一致
            # 的终态不变量：终态作业不留运行子状态。
            execution_state=None,
        )
        .returning(JobInstance.id)
    ).first()
    if updated is None:
        return False
    db.expire(job)
    job = db.get(JobInstance, job.id)
    if job is None:
        return False
    # ADR-0066 D2.4 Point 3: cancel RESERVED network session for unclaimed PENDING job.
    release_unclaimed_network_sessions_sync(db, [job.id], now=now)
    # ADR-0061 D5 / #3723 U3：PENDING 超时亦经统一欠账入口（通常无足迹 → 直接释放）。
    handle_job_lease_release_sync(db, device_id=job.device_id, job_id=job.id, job=job)

    if not defer_aggregation:
        try:
            from backend.services.aggregator_sync import plan_aggregator_sync
            plan_aggregator_sync(job, db)
        except Exception as e:
            from backend.core.metrics import record_plan_run_aggregation_failed
            record_plan_run_aggregation_failed()
            logger.warning("recycler_aggregation_failed job=%d: %s", job.id, e)
            raise

    record_audit(
        db,
        action="job_terminalized",
        resource_type="job_instance",
        resource_id=job.id,
        details={
            "plan_run_id": job.plan_run_id,
            "from_status": old_status,
            "to_status": JobStatus.FAILED.value,
            "reason": reason,
            "source": "recycler_pending_timeout",
        },
        username="system",
    )

    task_run_state_changes.labels(from_state=old_status, to_state="FAILED").inc()
    task_run_total.labels(status="failed", task_type="plan").inc()
    device_lease_released.labels(reason="timeout").inc()
    recycler_timeouts.labels(timeout_type="dispatched").inc()

    logger.warning(
        "job_timeout",
        extra={
            "job_id": job.id,
            "plan_run_id": job.plan_run_id,
            "old_status": old_status,
            "reason": reason,
        },
    )

    room = f"plan_run:{job.plan_run_id}"
    schedule_emit("job_status", {
        "type": "JOB_STATUS",
        "payload": {
            "job_id": job.id,
            "plan_run_id": job.plan_run_id,
            "status": "FAILED",
            "reason": reason,
        },
    }, namespace="/dashboard", room=room)
    return True


def _mark_running_timeout(
    db,
    job: JobInstance,
    now: datetime,
    reason: str,
    *,
    coordinator_heartbeat_deadline: datetime | None = None,
    execution_heartbeat_deadline: datetime | None = None,
    require_unreported: bool = False,
) -> bool:
    """RUNNING timeout → UNKNOWN (ADR-0019 Phase 4c).

    Lease stays ACTIVE — the device remains blocked. Reconciler will
    finalize (UNKNOWN→FAILED + release lease) after the grace period.

    #2905（**已裁决：写审计**）：RUNNING→UNKNOWN 是真实故障里最高频的一类（Agent 掉线 /
    租约宽限 / abort 未 ACK），此前本函数不写审计——一个 job 变 UNKNOWN 在审计面无痕，只剩
    `status_reason` 与瞬时指标 `task_run_state_changes`（重启即失忆、答不了「具体哪些 job」）。
    裁决与同族（`_mark_pending_timeout` / `_mark_patrol_stall`）对齐：写 `job_running_timeout`，
    resource_type=job_instance。保留分层：新 action **不进** SESSION/SECURITY 显式集 ⇒ 按
    ADR-0049 D2 落 **business 默认桶（90d）**（`audit_log_cleanup` 用 `NOT IN(...)` 兜底，
    对新 action 封闭）。

    决定性依据（@codex 的 #2905 实测包 + 本地复核）：`JobStateMachine.transition`
    无条件写 `status_reason`（`backend/services/state_machine.py:41`），而 UNKNOWN 的 grace
    到期走 `device_lease_reconciler.py:229/369` 落 FAILED、reason=`unknown_grace_timeout`
    ——**原降判 reason（哪条 deadline 断的）被覆盖**。即「只查 status_reason」这条豁免理由
    在时间线走完后不成立；本审计是「当初为什么 UNKNOWN」唯一的持久痕迹。
    量级参考（同包实测）：生产近 30 天该路径 0 次、现存 UNKNOWN 0 行 ⇒ 新增行数上界
    = grace 链出现频次，一旦出现本就是需要逐条有痕的事故症状。

    CAS re-checks the same liveness signal used for the timeout verdict
    (#991 / R06-F06) — never ``updated_at``. Batch lease renewals pin
    ``updated_at`` while only refreshing ``last_execution_heartbeat_at``;
    binding CAS to ``updated_at`` would still flip healthy EXECUTING jobs.

    ADR-0026 Step 5b.6: coordinator-dependent timeouts re-assert the
    coordinator clock; EXECUTING_STEP timeouts re-assert the execution
    heartbeat; unreported jobs require execution_state still unknown.
    """
    if job.status != JobStatus.RUNNING.value:
        return False

    # 最终写入口复验：预取 context 不得作为写入事实（§3.3.2 A/E）
    if _final_disarm_grace_blocks_write(db, job, now):
        return False

    old_status = job.status

    conditions = [
        JobInstance.id == job.id,
        JobInstance.status == JobStatus.RUNNING.value,
    ]

    if coordinator_heartbeat_deadline is not None:
        from backend.models.plan_run import PlanRunHost as _PRH
        # Still missing a coordinator signal, OR the signal remains stale.
        has_coord_row = exists(
            select(1).where(
                _PRH.plan_run_id == JobInstance.plan_run_id,
                _PRH.host_id == JobInstance.host_id,
                _PRH.coordinator_heartbeat_at.isnot(None),
            )
        )
        stale_coord = exists(
            select(1).where(
                _PRH.plan_run_id == JobInstance.plan_run_id,
                _PRH.host_id == JobInstance.host_id,
                _PRH.coordinator_heartbeat_at.isnot(None),
                _PRH.coordinator_heartbeat_at <= coordinator_heartbeat_deadline,
            )
        )
        conditions.append(or_(~has_coord_row, stale_coord))
        conditions.append(
            JobInstance.execution_state.in_(list(_WAITING_EXECUTION_STATES)),
        )

    if execution_heartbeat_deadline is not None:
        conditions.append(
            JobInstance.execution_state.in_(["EXECUTING_STEP", EXECUTING_DISARM])
        )
        conditions.append(
            or_(
                JobInstance.last_execution_heartbeat_at.is_(None),
                JobInstance.last_execution_heartbeat_at
                <= execution_heartbeat_deadline,
            )
        )

    if require_unreported:
        conditions.append(
            or_(
                JobInstance.execution_state.is_(None),
                JobInstance.execution_state.notin_(list(_KNOWN_EXECUTION_STATES)),
            )
        )

    updated = db.execute(
        update(JobInstance)
        .execution_options(synchronize_session=False)
        .where(*conditions)
        .values(
            status=JobStatus.UNKNOWN.value,
            status_reason=reason,
            ended_at=now,
            updated_at=now,
            # #146: UNKNOWN 是 grace/恢复期状态，非终态但也不该残留运行子状态
            # （EXECUTING_STEP/PATROL_SLEEP 等）——否则不按 status 过滤的
            # 并发统计会误判（与 #116 同族，发生在非终态）。
            execution_state=None,
        )
        .returning(JobInstance.id)
    ).first()
    if updated is None:
        return False

    task_run_state_changes.labels(from_state=old_status, to_state="UNKNOWN").inc()
    recycler_timeouts.labels(timeout_type="running").inc()

    # #2905：与同族两条路径对齐的持久证据（业务事件 ⇒ ADR-0049 的 business 默认桶 90d）。
    # 三个触发面可同时成立，如实记下当次判定用到的那些（None = 本次未用该面）。
    record_audit(
        db,
        action="job_running_timeout",
        resource_type="job_instance",
        resource_id=job.id,
        details={
            "plan_run_id": job.plan_run_id,
            "device_id": job.device_id,
            "old_status": old_status,
            "reason": reason,
            "coordinator_deadline": (
                coordinator_heartbeat_deadline.isoformat()
                if coordinator_heartbeat_deadline is not None else None
            ),
            "execution_deadline": (
                execution_heartbeat_deadline.isoformat()
                if execution_heartbeat_deadline is not None else None
            ),
            "require_unreported": require_unreported,
        },
        username="system",
    )

    logger.warning(
        "job_timeout_to_unknown",
        extra={
            "job_id": job.id,
            "plan_run_id": job.plan_run_id,
            "old_status": old_status,
            "reason": reason,
        },
    )

    schedule_emit("job_status", {
        "type": "JOB_STATUS",
        "payload": {
            "job_id": job.id,
            "plan_run_id": job.plan_run_id,
            "status": "UNKNOWN",
            "reason": reason,
        },
    }, namespace="/dashboard", room=f"plan_run:{job.plan_run_id}")
    return True


def _mark_patrol_stall(
    db,
    job: JobInstance,
    now: datetime,
    *,
    interval_seconds: int,
    age_seconds: float,
    reason: str,
    require_missing_heartbeat: bool = False,
) -> bool:
    """ADR-0022 D10: RUNNING→UNKNOWN via atomic CAS. Returns True iff the row was flipped.

    WHERE 三联确保:
      - status='RUNNING' 防御「另一路径已改 status」
      - last_patrol_heartbeat_at < cutoff 防御「heartbeat 端点 (已加 status guard)
        在我们决策与提交之间又把 timestamp 推到 fresh」
      - 首个 patrol 周期走 pre-heartbeat 检测时,要求 last_patrol_heartbeat_at 仍为 NULL,
        防御「候选采集后 heartbeat 正好到达」的竞态。

    返回 False 时调用方跳过 audit/socketio/metric — 没有真正的状态变化。

    显式 CAS 而非 ``JobStateMachine.transition``: 状态机已认可 RUNNING→UNKNOWN 合法;
    CAS 把「读 stale heartbeat → 决策 → 写 UPDATE」三步压成单条 SQL,在 DB 行级别消除竞态。
    """
    if _final_disarm_grace_blocks_write(db, job, now):
        return False
    cutoff = now - timedelta(seconds=interval_seconds * PATROL_STALL_MULTIPLIER)
    heartbeat_guard = (
        JobInstance.last_patrol_heartbeat_at.is_(None)
        if require_missing_heartbeat
        else JobInstance.last_patrol_heartbeat_at < cutoff
    )
    retry_guard = or_(
        JobInstance.next_retry_at.is_(None),
        JobInstance.next_retry_at < cutoff,
    )
    updated = db.execute(
        update(JobInstance)
        .execution_options(synchronize_session=False)
        .where(
            JobInstance.id == job.id,
            JobInstance.status == JobStatus.RUNNING.value,
            or_(
                JobInstance.execution_state.is_(None),
                JobInstance.execution_state == "PATROL_SLEEP",
            ),
            heartbeat_guard,
            retry_guard,
            _not_v2_job_clause(),
        )
        .values(
            status=JobStatus.UNKNOWN.value,
            status_reason=reason,
            ended_at=now,
            updated_at=now,
            # #146: 同 _mark_running_timeout —— UNKNOWN 行不留运行子状态。
            execution_state=None,
        )
        .returning(JobInstance.id)
    ).first()
    if updated is None:
        return False

    record_audit(
        db,
        action="patrol_stall_detected",
        resource_type="job_instance",
        resource_id=job.id,
        details={
            "plan_run_id": job.plan_run_id,
            "device_id": job.device_id,
            "interval_seconds": interval_seconds,
            "age_seconds": int(age_seconds),
            "multiplier": PATROL_STALL_MULTIPLIER,
            "pre_heartbeat": require_missing_heartbeat,
        },
        username="system",
    )
    recycler_timeouts.labels(timeout_type="patrol_stall").inc()
    task_run_state_changes.labels(from_state="RUNNING", to_state="UNKNOWN").inc()
    logger.warning(
        "patrol_stall_detected",
        extra={
            "job_id": job.id,
            "plan_run_id": job.plan_run_id,
            "interval_seconds": interval_seconds,
            "age_seconds": int(age_seconds),
        },
    )
    schedule_emit(
        "job_status",
        {
            "type": "JOB_STATUS",
            "payload": {
                "job_id": job.id,
                "plan_run_id": job.plan_run_id,
                "status": "UNKNOWN",
                "reason": reason,
            },
        },
        namespace="/dashboard",
        room=f"plan_run:{job.plan_run_id}",
    )
    return True


# ── #3061: step_trace 静默回收（Pass #2c）────────────────────────────────────
# 心跳/coordinator 仍 fresh 但 step 长期无进展（如无 timeout 的 watcher 计划卡死）。


def _step_trace_stall_cutoff(now: datetime) -> datetime | None:
    if STEP_TRACE_STALL_SECONDS <= 0:
        return None
    return now - timedelta(seconds=STEP_TRACE_STALL_SECONDS)


def _patrol_liveness_since_cutoff(cutoff: datetime):
    """#3146：patrol 心跳新鲜 ⇒ 巡航循环仍在跑 ⇒ 豁免僵尸判定。

    ADR-0022 让 patrol 成功步 **按设计不写 step_trace**（``suppress_success_trace=True``），
    所以 monkey 类计划巡航期的「trace 静默」是设计形态——只用 trace 判据会把
    健康巡航 job 当僵尸（2026-09-22 r510 实测：738 条误标 → 释放 lease → 中止波）。
    #3061 的真僵尸（12.5h 无 patrol 活动、无 trace）patrol 心跳同样静默，仍会被抓。

    注意：**不**用 ``last_execution_heartbeat_at``/``last_progress_at`` 豁免——
    #3061 的初衷正是「执行器/心跳可能仍在，而流水线已死」，把心跳当豁免会回退该能力。
    """
    return and_(
        JobInstance.last_patrol_heartbeat_at.isnot(None),
        JobInstance.last_patrol_heartbeat_at >= cutoff,
    )


def _step_trace_still_stalled(job_id: int, cutoff: datetime):
    """EXISTS：该 job 最新 step_trace 为终态且 original_ts 早于 cutoff。"""
    max_ts = (
        select(func.max(StepTrace.original_ts))
        .where(StepTrace.job_id == job_id)
        .scalar_subquery()
    )
    return exists(
        select(1).where(
            StepTrace.job_id == job_id,
            StepTrace.original_ts == max_ts,
            StepTrace.event_type != "STARTED",
            StepTrace.original_ts < cutoff,
        )
    )


def _collect_step_trace_stall_candidates(
    db, now: datetime,
) -> list[tuple[JobInstance, datetime, str]]:
    cutoff = _step_trace_stall_cutoff(now)
    batch_limit = _sched().step_trace_stall_batch_limit
    if cutoff is None or batch_limit <= 0:
        return []

    max_ts = (
        select(
            StepTrace.job_id.label("job_id"),
            func.max(StepTrace.original_ts).label("last_ts"),
        )
        .group_by(StepTrace.job_id)
        .subquery("step_trace_max_ts")
    )
    rows = (
        db.query(JobInstance, max_ts.c.last_ts, StepTrace.event_type)
        .join(max_ts, max_ts.c.job_id == JobInstance.id)
        .join(
            StepTrace,
            and_(
                StepTrace.job_id == JobInstance.id,
                StepTrace.original_ts == max_ts.c.last_ts,
            ),
        )
        .filter(
            JobInstance.status == JobStatus.RUNNING.value,
            max_ts.c.last_ts < cutoff,
            StepTrace.event_type != "STARTED",
            # #3146：patrol 心跳新鲜 ⇒ 巡航在推进（ADR-0022 巡航期无 trace 属设计形态）
            ~_patrol_liveness_since_cutoff(cutoff),
        )
        .order_by(max_ts.c.last_ts.asc())
        .limit(batch_limit)
        .all()
    )
    return [(job, last_ts, event_type) for job, last_ts, event_type in rows]


def _mark_step_trace_stall(
    db,
    job: JobInstance,
    now: datetime,
    *,
    last_ts: datetime,
    event_type: str,
    reason: str,
    run_context: dict | None = None,
) -> bool:
    # run_context 保留为候选预筛入参兼容；最终写入必须以库内最新 context 复验。
    del run_context
    cutoff = _step_trace_stall_cutoff(now)
    if cutoff is None:
        return False
    locked = (
        db.query(JobInstance)
        .filter(JobInstance.id == job.id)
        .with_for_update()
        .execution_options(populate_existing=True)
        .one_or_none()
    )
    if locked is None or locked.status != JobStatus.RUNNING.value:
        return False
    if _final_disarm_grace_blocks_write(db, locked, now):
        return False
    updated = db.execute(
        update(JobInstance)
        .execution_options(synchronize_session=False)
        .where(
            JobInstance.id == job.id,
            JobInstance.status == JobStatus.RUNNING.value,
            _step_trace_still_stalled(job.id, cutoff),
            # #3146：与 collector 同判据——patrol 心跳在 collect→mark 之间转新则放弃标记
            ~_patrol_liveness_since_cutoff(cutoff),
        )
        .values(
            status=JobStatus.UNKNOWN.value,
            status_reason=reason,
            ended_at=now,
            updated_at=now,
            execution_state=None,
        )
        .returning(JobInstance.id)
    ).first()
    if updated is None:
        return False

    age_seconds = int((now - last_ts).total_seconds())
    record_audit(
        db,
        action="step_trace_stall_detected",
        resource_type="job_instance",
        resource_id=job.id,
        details={
            "plan_run_id": job.plan_run_id,
            "device_id": job.device_id,
            "last_trace_at": last_ts.isoformat(),
            "last_event_type": event_type,
            "age_seconds": age_seconds,
            "threshold_seconds": STEP_TRACE_STALL_SECONDS,
        },
        username="system",
    )
    recycler_timeouts.labels(timeout_type="step_trace_stall").inc()
    task_run_state_changes.labels(from_state="RUNNING", to_state="UNKNOWN").inc()
    logger.warning(
        "step_trace_stall_detected",
        extra={
            "job_id": job.id,
            "plan_run_id": job.plan_run_id,
            "age_seconds": age_seconds,
            "last_event_type": event_type,
        },
    )
    schedule_emit(
        "job_status",
        {
            "type": "JOB_STATUS",
            "payload": {
                "job_id": job.id,
                "plan_run_id": job.plan_run_id,
                "status": "UNKNOWN",
                "reason": reason,
            },
        },
        namespace="/dashboard",
        room=f"plan_run:{job.plan_run_id}",
    )
    return True


# ---------------------------------------------------------------------------
# Main recycler pass
# ---------------------------------------------------------------------------


# #1175: detail 文件长期不到（缺失/损坏）的终态 job 若无限重入队，报告每次被
# 回滚且每轮重算。超过该窗口（grace 之后）即停止重试并告警留痕；进程重启会
# 重置内存去重集，重新各告警一次（可接受）。
# #3341: 截止行不再占查询名额（SQL 层排除），且截止前经 case_result_ingest_pending
# 复核——detail 已可读的照常重入队（主路径漏发），确实不可读才真正截止。
# #3700 v1.1: 可读截止行上限按「post_completion 实际执行且未落库」累计 3 次；
# 计数在执行侧（run_post_completion_async）记录，本处只读取；达上限后停止重入队
# 并 ERROR 一次，SQL 排除已耗尽 id，不再占 LIMIT 10（过渡：进程重启后再给 3 次；
# 终态出口见 #3700 规划方案 §2 持久化处理状态）。
_defer_cutoff_alerted: set[int] = set()
_defer_cutoff_readable_exhausted: set[int] = set()
_READABLE_CUTOFF_PERSIST_FAILURE_CAP = 3


def _fill_deferred_post_completions(db, now: datetime) -> int:
    """Enqueue post-completion via SAQ for terminal jobs the primary path missed.

    Waits POST_COMPLETION_GRACE_SECONDS after ended_at before triggering,
    giving the agent's outbox drain a window to be the first writer.

    #3341：截止界（grace + max_defer）前移到查询之前——超窗行在 SQL 层排除
    （原实现先 LIMIT 10 再 Python 层过滤，截止行占满名额会饿死补偿通道），
    辅以 ORDER BY ended_at 取最老优先。截止行先经 case_result_ingest_pending
    复核：detail 已可读说明只是主路径漏发，照常重入队不截止；确实不可读才
    截止（行数导 gauge + ERROR 留痕，日志只写已核实的原因）。
    #3700 v1.1：可读截止行按执行侧未落库次数设上限；耗尽后 SQL 排除，gauge 仍计入。
    """
    from backend.core.task_queue import enqueue_sync
    from backend.services.case_result_ingest import case_result_ingest_pending

    grace_deadline = now - timedelta(seconds=_sched().post_completion_grace_seconds)
    defer_cutoff = now - timedelta(
        seconds=_sched().post_completion_grace_seconds
        + _sched().post_completion_max_defer_seconds,
    )
    terminal_statuses = [
        JobStatus.COMPLETED.value, JobStatus.FAILED.value,
        JobStatus.ABORTED.value,
    ]
    unresolved = [
        JobInstance.status.in_(terminal_statuses),
        JobInstance.post_processed_at.is_(None),
        JobInstance.ended_at.isnot(None),
    ]
    orphan_jobs = (
        db.query(JobInstance)
        .filter(
            *unresolved,
            JobInstance.ended_at >= defer_cutoff,
            JobInstance.ended_at < grace_deadline,
        )
        .order_by(JobInstance.ended_at.asc())
        .limit(10)
        .all()
    )

    cutoff_q = (
        db.query(JobInstance)
        .filter(*unresolved, JobInstance.ended_at < defer_cutoff)
    )
    if _defer_cutoff_readable_exhausted:
        cutoff_q = cutoff_q.filter(
            ~JobInstance.id.in_(list(_defer_cutoff_readable_exhausted)),
        )
    cutoff_jobs = (
        cutoff_q
        .order_by(JobInstance.ended_at.asc())
        .limit(10)
        .all()
    )
    cutoff_count = (
        db.query(func.count(JobInstance.id))
        .filter(*unresolved, JobInstance.ended_at < defer_cutoff)
        .scalar()
        or 0
    )
    post_completion_cutoff_jobs.set(cutoff_count)

    for job in cutoff_jobs:
        if not case_result_ingest_pending(db, job.id):
            # detail 已可读 = 主路径漏发；#3700 v1.1 只读执行侧未落库次数。
            failures = get_post_completion_persist_failure_count(job.id)
            if failures >= _READABLE_CUTOFF_PERSIST_FAILURE_CAP:
                if job.id not in _defer_cutoff_readable_exhausted:
                    logger.error(
                        "post_completion_cutoff_readable_exhausted job=%d "
                        "plan_run=%s failure_count=%d "
                        "— 明细可读但 post_completion 持续失败，停止重入队"
                        "（报告未持久化，需人工核查）",
                        job.id, job.plan_run_id, failures,
                    )
                    _defer_cutoff_readable_exhausted.add(job.id)
                continue
            orphan_jobs.append(job)
            continue
        if job.id not in _defer_cutoff_alerted:
            logger.error(
                "post_completion_defer_cutoff job=%d plan_run=%s ended=%s "
                "— detail 不可读（缺失/损坏），停止重入队（报告未持久化，需人工核查）",
                job.id, job.plan_run_id, job.ended_at,
            )
            _defer_cutoff_alerted.add(job.id)

    filled = 0
    for job in orphan_jobs:
        try:
            enqueue_sync(
                "post_completion_task",
                key=f"pc:{job.id}",
                timeout=120,
                retries=3,
                job_id=job.id,
            )
            filled += 1
            logger.info("deferred_post_completion_enqueued job=%d", job.id)

            event_type = "RUN_FAILED" if job.status == JobStatus.FAILED.value else "RUN_COMPLETED"
            enqueue_sync(
                "send_notification_task",
                key=f"notif:{job.id}:{event_type}",
                event_type=event_type,
                context={
                    "run_id": job.id,
                    "task_id": job.plan_run_id,
                    "task_name": f"job-{job.id}",
                    "task_type": "plan",
                    "error_message": job.status_reason or "",
                    "device_serial": str(job.device_id),
                },
            )
        except Exception:
            logger.exception("deferred_post_completion_enqueue_failed job=%d", job.id)

    return filled


_DISRUPTION_GRACE_MIN_SECONDS = 120
_DISRUPTION_RUNNING_GRACE_CAP_SECONDS = 180
_DISRUPTION_PATROL_GRACE_CAP_SECONDS = 300
_RECOVERY_RESUME_SETTLE_SECONDS = 60


def _recovery_resurrected_settling(job: JobInstance, now: datetime) -> bool:
    """Give a newly resurrected UNKNOWN→RUNNING job one heartbeat window before re-killing (#4270)."""
    if getattr(job, "status_reason", None) != "recovery_resume_unknown":
        return False
    resumed_at = _aware_dt(getattr(job, "updated_at", None))
    if resumed_at is None:
        return False
    return (now - resumed_at).total_seconds() < _RECOVERY_RESUME_SETTLE_SECONDS


def _disruption_defers(
    disruption: tuple[float, str] | None,
    grace_seconds: float,
) -> bool:
    """Return True when a recent DB overload or startup window suppresses stall/timeout flips."""
    if disruption is None:
        return False
    return disruption[0] < max(0.0, float(grace_seconds))


_FLASH_LANE_TERMINAL_STATUSES = tuple(TERMINAL_JOB_STATUSES) + (JobStatus.UNKNOWN.value,)


def _latest_flash_lane_terminal_anchor(db, host_id: str) -> tuple[bool, datetime | None]:
    """返回 ``(has_terminal_flash_job, anchor_dt)``（ADR-0069 D4.3 / #4276）。

    ``anchor_dt`` 取同主机最近一次已终态 ``is_flash_lane_pipeline`` 作业的
    ``ended_at``（若为空则取 ``last_progress_at``）。
    """
    order_col = func.coalesce(
        JobInstance.ended_at,
        JobInstance.last_progress_at,
        JobInstance.updated_at,
        JobInstance.created_at,
    )
    stmt = (
        select(
            JobInstance.pipeline_def,
            JobInstance.ended_at,
            JobInstance.last_progress_at,
        )
        .where(
            JobInstance.host_id == host_id,
            JobInstance.status.in_(_FLASH_LANE_TERMINAL_STATUSES),
        )
        .order_by(order_col.desc(), JobInstance.id.desc())
    )
    rows = db.execute(stmt.execution_options(yield_per=100))
    try:
        for row in rows:
            if not is_flash_lane_pipeline(row[0]):
                continue
            return True, _aware_dt(row[1]) or _aware_dt(row[2])
    finally:
        rows.close()
    return False, None


def _earliest_flash_lane_pending_created_at(db, host_id: str) -> datetime | None:
    """同主机尚无已终态刷机作业时，取最早入队的 PENDING 刷机作业 ``created_at``（#4276 §2.1）。"""
    rows = db.execute(
        select(JobInstance.pipeline_def, JobInstance.created_at)
        .where(
            JobInstance.host_id == host_id,
            JobInstance.status == JobStatus.PENDING.value,
        )
        .order_by(JobInstance.created_at.asc(), JobInstance.id.asc())
    ).all()
    for row in rows:
        if is_flash_lane_pipeline(row[0]):
            return _aware_dt(row[1])
    return None


def _should_defer_flash_lane_pending_timeout(
    db,
    *,
    host_id: str,
    now: datetime,
    cache: dict[str, bool],
) -> bool:
    """覆盖 #3976 的刷机通道加合推迟判据（ADR-0069 D4.3）。

    在 SQL ``~host_has_running_job`` 已成立的前提下，仅当同时满足：
    1) ``flash_lane_handoff_grace_seconds > 0``；
    2) 目标主机未退役且 ``status == ONLINE``、``last_heartbeat`` 未超过 ``HOST_HEARTBEAT_TIMEOUT_SECONDS``；
    3) 宽限起点（最近已终态刷机作业 ``ended_at or last_progress_at``，或尚无终态刷机作业时
       同主机最早 ``PENDING`` 刷机作业 ``created_at``）距 ``now`` 未超过宽限期
    时返回 True（推迟 ``pending_timeout``）；其余情况一律放行收口。
    """
    cached = cache.get(host_id)
    if cached is not None:
        return cached

    grace_seconds = max(0, int(_sched().flash_lane_handoff_grace_seconds))
    if grace_seconds <= 0:
        cache[host_id] = False
        return False

    host_row = db.execute(
        select(Host.status, Host.retired_at, Host.last_heartbeat).where(Host.id == host_id)
    ).first()
    if host_row is None or host_row.retired_at is not None:
        cache[host_id] = False
        return False
    if host_row.status != HostStatus.ONLINE.value:
        cache[host_id] = False
        return False

    host_hb = _aware_dt(host_row.last_heartbeat)
    hb_deadline = now - timedelta(seconds=HOST_HEARTBEAT_TIMEOUT_SECONDS)
    if host_hb is None or host_hb < hb_deadline:
        cache[host_id] = False
        return False

    has_terminal, anchor = _latest_flash_lane_terminal_anchor(db, host_id)
    if not has_terminal:
        anchor = _earliest_flash_lane_pending_created_at(db, host_id)
    if anchor is None:
        cache[host_id] = False
        return False

    within_grace = (now - anchor).total_seconds() <= grace_seconds
    if within_grace:
        logger.debug(
            "recycler_flash_lane_handoff_deferred host=%s anchor=%s grace_s=%d",
            host_id,
            anchor.isoformat(),
            grace_seconds,
        )
    cache[host_id] = within_grace
    return within_grace


def recycle_once() -> None:
    start_time = time.time()
    now = datetime.now(timezone.utc)
    pending_deadline = now - timedelta(seconds=DISPATCHED_TIMEOUT_SECONDS)
    disruption = recent_liveness_disruption()

    # 1) PENDING timeout — only jobs whose host has *no* RUNNING work.
    #    Excess PENDING behind Agent parallel capacity must stay queued
    #    (FIFO claim when slots free), not fail as pending_timeout.
    # #791: per-tick skip set — mark/aggregate failures that leave the row
    # PENDING (savepoint rollback) must not be re-selected forever in this
    # while True; otherwise recycle_once never returns and stalls the fleet.
    pending_skip_ids: set[int] = set()
    flash_handoff_cache: dict[str, bool] = {}
    if _disruption_defers(disruption, DISPATCHED_TIMEOUT_SECONDS):
        assert disruption is not None
        logger.info(
            "recycler_pending_timeout_deferred source=%s age_s=%.1f grace_s=%d",
            disruption[1],
            disruption[0],
            DISPATCHED_TIMEOUT_SECONDS,
        )
    while not _disruption_defers(disruption, DISPATCHED_TIMEOUT_SECONDS):
        with SessionLocal() as db:
            running_job = aliased(JobInstance)
            host_has_running_job = exists(
                select(1).where(
                    running_job.host_id == JobInstance.host_id,
                    running_job.status == JobStatus.RUNNING.value,
                )
            )
            pending_q = (
                db.query(JobInstance)
                .filter(
                    JobInstance.status == JobStatus.PENDING.value,
                    JobInstance.created_at < pending_deadline,
                    or_(
                        JobInstance.host_id.is_(None),
                        ~host_has_running_job,
                    ),
                    _not_v2_job_clause(),
                )
            )
            if pending_skip_ids:
                pending_q = pending_q.filter(
                    ~JobInstance.id.in_(pending_skip_ids),
                )
            batch = (
                pending_q
                .order_by(JobInstance.id)
                .limit(_sched().recycler_batch_size)
                .all()
            )
            if not batch:
                break
            for job in batch:
                if (
                    job.host_id is not None
                    and is_flash_lane_pipeline(job.pipeline_def)
                    and _should_defer_flash_lane_pending_timeout(
                        db,
                        host_id=job.host_id,
                        now=now,
                        cache=flash_handoff_cache,
                    )
                ):
                    pending_skip_ids.add(job.id)
                    continue
                deferred_aggregate = False
                try:
                    with db.begin_nested():
                        changed = _mark_pending_timeout(
                            db, job, now, "pending_timeout: agent never claimed job",
                            defer_aggregation=True,
                        )
                    deferred_aggregate = changed
                except Exception as exc:
                    pending_skip_ids.add(job.id)
                    record_audit(
                        db,
                        action="job_terminalization_failed",
                        resource_type="job_instance",
                        resource_id=job.id,
                        details={
                            "plan_run_id": job.plan_run_id,
                            "source": "recycler_pending_timeout",
                            "error": str(exc)[:500],
                        },
                        username="system",
                    )
                    logger.exception(
                        "recycler_pending_failed job=%d device=%d",
                        job.id, job.device_id,
                    )
                if deferred_aggregate:
                    # #1172: on_job_terminal_sync 自管理提交（#986 契约）——
                    # 聚合在 savepoint 提交后执行；其后事务终结，本 tick
                    # 停止处理余批（下轮 recycle_once 继续）。
                    try:
                        from backend.services.aggregator_sync import plan_aggregator_sync
                        plan_aggregator_sync(job, db)
                    except Exception as exc:
                        pending_skip_ids.add(job.id)
                        record_audit(
                            db,
                            action="job_terminalization_failed",
                            resource_type="job_instance",
                            resource_id=job.id,
                            details={
                                "plan_run_id": job.plan_run_id,
                                "source": "recycler_pending_timeout_aggregation",
                                "error": str(exc)[:500],
                            },
                            username="system",
                        )
                        logger.exception(
                            "recycler_pending_aggregation_failed job=%d device=%d",
                            job.id, job.device_id,
                        )
                    break
            db.commit()

    # 2) RUNNING timeout → UNKNOWN (Phase 4c). Same batched approach.
    #    Uses graded per-job timeout when pipeline has an active patrol phase.
    #    ADR-0026 §3 (Step 5a): per-sub-state clock selection — the execution
    #    signals are the ONLY liveness evidence (#288). A missing signal means
    #    "not reported": the clock falls back to dispatch time
    #    (COALESCE(started_at, created_at)), never to updated_at — LeaseRenewer
    #    must not be able to fake liveness.
    min_running_timeout = min(
        RUNNING_HEARTBEAT_TIMEOUT_SECONDS,
        PATROL_RUNNING_HEARTBEAT_TIMEOUT_SECONDS,
    )
    running_prefetch_deadline = now - timedelta(seconds=min_running_timeout)
    coordinator_prefetch_deadline = now - timedelta(
        seconds=_sched().coordinator_heartbeat_timeout_seconds
    )
    # ── Step 5a.1: candidate SELECTION uses the same per-state clock as the
    # verdict. Clock per branch (Python-side _running_liveness_anchor re-derives
    # the precise anchor for the final verdict):
    #   NULL / unknown execution_state → COALESCE(started_at, created_at)
    #   EXECUTING_STEP                → last_execution_heartbeat_at
    #                                   (fallback dispatch time when unset)
    #   WAITING_* / PATROL_SLEEP     → PlanRunHost.coordinator_heartbeat_at
    #                                   (fallback dispatch time when missing)
    from backend.models.plan_run import PlanRunHost

    _dispatch_anchor = func.coalesce(
        JobInstance.started_at, JobInstance.created_at
    )
    _known_states = _WAITING_EXECUTION_STATES | {"EXECUTING_STEP", EXECUTING_DISARM}
    stale_clock_filter = or_(
        # Phase evidence has its own fixed freshness and frozen deadlines.
        # Overselect guards here; the locked final policy rejects fresh ones.
        JobInstance.disarm_guard.is_not(None),
        JobInstance.finishing_guard.is_not(None),
        # nothing ever reported → one full executor window from dispatch
        and_(
            or_(
                JobInstance.execution_state.is_(None),
                JobInstance.execution_state.notin_(list(_known_states)),
            ),
            _dispatch_anchor < running_prefetch_deadline,
        ),
        # executor clock (EXECUTING_STEP / EXECUTING_DISARM)
        and_(
            JobInstance.execution_state.in_(["EXECUTING_STEP", EXECUTING_DISARM]),
            func.coalesce(
                JobInstance.last_execution_heartbeat_at, _dispatch_anchor
            ) < running_prefetch_deadline,
        ),
        # coordinator clock (per-host); no coordinator signal → dispatch time
        and_(
            JobInstance.execution_state.in_(list(_WAITING_EXECUTION_STATES)),
            func.coalesce(
                PlanRunHost.coordinator_heartbeat_at, _dispatch_anchor
            ) < coordinator_prefetch_deadline,
        ),
    )
    # Keyset pagination (id > last_id), NOT re-querying the same window: jobs
    # legally skipped by their sub-state clock (e.g. WAITING with a fresh
    # coordinator heartbeat) would otherwise reappear in
    # every batch and spin this loop forever. Each candidate is visited at
    # most once per recycle pass.
    last_running_id = 0
    running_deferred = 0
    if _disruption_defers(disruption, _DISRUPTION_GRACE_MIN_SECONDS):
        assert disruption is not None
        logger.info(
            "recycler_running_timeout_deferred source=%s age_s=%.1f grace_s=%d",
            disruption[1],
            disruption[0],
            _DISRUPTION_GRACE_MIN_SECONDS,
        )
    while not _disruption_defers(disruption, _DISRUPTION_GRACE_MIN_SECONDS):
        with SessionLocal() as db:
            batch = (
                db.query(JobInstance)
                .outerjoin(
                    PlanRunHost,
                    and_(
                        PlanRunHost.plan_run_id == JobInstance.plan_run_id,
                        PlanRunHost.host_id == JobInstance.host_id,
                    ),
                )
                .filter(
                    JobInstance.status == JobStatus.RUNNING.value,
                    stale_clock_filter,
                    JobInstance.id > last_running_id,
                    _not_v2_job_clause(),
                )
                .order_by(JobInstance.id)
                .limit(_sched().recycler_batch_size)
                .all()
            )
            if not batch:
                break
            last_running_id = batch[-1].id
            coord_hb = _coordinator_heartbeats(db, batch)
            # B3：候选预筛即评估统一护盾；最终写入仍以行锁复读复核同一事实
            run_ctxs = _plan_run_contexts(db, batch)
            for job in batch:
                if (
                    getattr(job, "finishing_guard", None) is not None
                    or getattr(job, "disarm_guard", None) is not None
                ):
                    if job_guard_deadline(db, job, now, read_only=True) is not None:
                        continue
                elif _disarm_grace_blocks_recycle(
                    job, run_ctxs.get(job.plan_run_id), now,
                ):
                    continue
                # §3.3.2 A：行锁复读后以最新已提交 context 复核，避免陈旧候选写入 UNKNOWN
                locked = (
                    db.query(JobInstance)
                    .filter(
                        JobInstance.id == job.id,
                        _not_v2_job_clause(),
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                    .one_or_none()
                )
                if locked is None or locked.status != JobStatus.RUNNING.value:
                    continue
                job = locked
                if _final_disarm_grace_blocks_write(db, job, now):
                    continue
                if _recovery_resurrected_settling(job, now):
                    continue
                anchor, timeout_seconds = _running_liveness_anchor(job, coord_hb)
                job_deadline = now - timedelta(seconds=timeout_seconds)
                if anchor is None or anchor >= job_deadline:
                    continue
                running_grace = min(
                    max(_DISRUPTION_GRACE_MIN_SECONDS, timeout_seconds),
                    _DISRUPTION_RUNNING_GRACE_CAP_SECONDS,
                )
                if _disruption_defers(disruption, running_grace):
                    running_deferred += 1
                    continue
                # ADR-0026 Step 5b.6 + #991: CAS re-checks the same liveness
                # signal that produced the timeout verdict — never updated_at.
                coord_deadline: datetime | None = None
                exec_deadline: datetime | None = None
                require_unreported = False
                if job.execution_state in ("EXECUTING_STEP", EXECUTING_DISARM):
                    exec_deadline = job_deadline
                elif job.execution_state in _WAITING_EXECUTION_STATES:
                    coord_deadline = job_deadline
                else:
                    require_unreported = True
                try:
                    with db.begin_nested():
                        _mark_running_timeout(
                            db, job, now,
                            "running_timeout: no completion within window",
                            coordinator_heartbeat_deadline=coord_deadline,
                            execution_heartbeat_deadline=exec_deadline,
                            require_unreported=require_unreported,
                        )
                except Exception:
                    logger.exception(
                        "recycler_running_failed job=%d device=%d",
                        job.id, job.device_id,
                    )
            db.commit()
    if running_deferred and disruption is not None:
        logger.info(
            "recycler_running_timeout_deferred count=%d source=%s age_s=%.1f",
            running_deferred,
            disruption[1],
            disruption[0],
        )

    # 2b) PATROL stall — patrol-heartbeat 长时间未更新视为 patrol 循环卡死。
    #     已有 heartbeat 的 RUNNING patrol job 在 PostgreSQL 上直接由 SQL 侧计算
    #     overdue 并 LIMIT，避免每个 tick 把所有健康 job 和 pipeline_def 全量拉回 Python。
    #     首个 patrol 周期尚未产出 heartbeat 时，若 init 已完成，则改用
    #     started_at / init 完成时间作为首周期锚点，避免只能退回 15 分钟 RUNNING timeout。
    if _disruption_defers(disruption, _DISRUPTION_GRACE_MIN_SECONDS):
        assert disruption is not None
        logger.info(
            "recycler_patrol_stall_deferred source=%s age_s=%.1f grace_s=%d",
            disruption[1],
            disruption[0],
            _DISRUPTION_GRACE_MIN_SECONDS,
        )
    else:
        with SessionLocal() as db:
            stall_transitions = 0
            patrol_deferred = 0
            # 锁序（#2974）：循环体逐行 `_mark_patrol_stall` 取 job 行锁（`update(JobInstance)`）
            # 且**同事务持有到末尾 commit** ⇒ 取锁顺序 = 迭代顺序。批次**选择**按 overdue DESC
            # （先杀最该杀的，见 `_build_patrol_stall_candidates_stmt`），但**取锁**必须按
            # job id 升序：对侧 `agent_lease_extend` / `agent_coordinator_heartbeat` 都按 id
            # 升序取，而 patrol-stall 与 lease renew 设计上会同时命中同一 job（ADR-0026
            # 不变式③）——两侧序不同源即成环（#2871/#2901 家族）。
            for job, interval, age in sorted(
                _collect_patrol_stall_candidates(db, now), key=lambda item: item[0].id
            ):
                patrol_grace = min(
                    max(_DISRUPTION_GRACE_MIN_SECONDS, interval * PATROL_STALL_MULTIPLIER),
                    _DISRUPTION_PATROL_GRACE_CAP_SECONDS,
                )
                if _disruption_defers(disruption, patrol_grace):
                    patrol_deferred += 1
                    continue
                if _disarm_grace_blocks_recycle(
                    job,
                    _plan_run_contexts(db, [job]).get(job.plan_run_id),
                    now,
                ):
                    continue
                if _recovery_resurrected_settling(job, now):
                    continue
                reason = (
                    f"patrol_stall: age={int(age)}s > "
                    f"{interval}*{PATROL_STALL_MULTIPLIER}={interval * PATROL_STALL_MULTIPLIER}s"
                )
                try:
                    with db.begin_nested():
                        if _mark_patrol_stall(
                            db, job, now,
                            interval_seconds=interval,
                            age_seconds=age,
                            reason=reason,
                            require_missing_heartbeat=job.last_patrol_heartbeat_at is None,
                        ):
                            stall_transitions += 1
                except Exception:
                    logger.exception("recycler_patrol_stall_failed job=%d", job.id)
            if patrol_deferred and disruption is not None:
                logger.info(
                    "recycler_patrol_stall_deferred count=%d source=%s age_s=%.1f",
                    patrol_deferred,
                    disruption[1],
                    disruption[0],
                )
            if stall_transitions:
                db.commit()

    # 2c) step_trace 静默 — 最新 trace 为终态且超过 STEP_TRACE_STALL_SECONDS 无新活动。
    #     补 patrol/execution/coordinator 心跳仍 fresh 但 pipeline 卡死的缝（#3061）。
    if _disruption_defers(disruption, _DISRUPTION_RUNNING_GRACE_CAP_SECONDS):
        assert disruption is not None
        logger.info(
            "recycler_step_trace_stall_deferred source=%s age_s=%.1f grace_s=%d",
            disruption[1],
            disruption[0],
            _DISRUPTION_RUNNING_GRACE_CAP_SECONDS,
        )
    else:
        with SessionLocal() as db:
            trace_stall_transitions = 0
            for job, last_ts, event_type in sorted(
                _collect_step_trace_stall_candidates(db, now),
                key=lambda item: item[0].id,
            ):
                run_ctx = _plan_run_contexts(db, [job]).get(job.plan_run_id)
                if _disarm_grace_blocks_recycle(job, run_ctx, now):
                    continue
                if _recovery_resurrected_settling(job, now):
                    continue
                age = (now - last_ts).total_seconds()
                reason = (
                    f"step_trace_stall: last={event_type} age={int(age)}s > "
                    f"{STEP_TRACE_STALL_SECONDS}s"
                )
                try:
                    with db.begin_nested():
                        if _mark_step_trace_stall(
                            db,
                            job,
                            now,
                            last_ts=last_ts,
                            event_type=event_type,
                            reason=reason,
                            run_context=run_ctx,
                        ):
                            trace_stall_transitions += 1
                except Exception:
                    logger.exception("recycler_step_trace_stall_failed job=%d", job.id)
            if trace_stall_transitions:
                db.commit()

    # 3) Deferred post-completion for orphan terminal jobs
    with SessionLocal() as db:
        filled = _fill_deferred_post_completions(db, now)
        if filled:
            logger.info("deferred_post_completions_filled count=%d", filled)

    # 4) Prune old artifact files
    with SessionLocal() as db:
        _prune_steptrace_artifacts(db, now)

    duration = time.time() - start_time
    recycler_duration.observe(duration)
    recycler_runs.inc()


# ---------------------------------------------------------------------------
# Artifact pruning
# ---------------------------------------------------------------------------

def _prune_steptrace_artifacts(db, now: datetime) -> None:
    """Delete physical artifact files referenced by old StepTrace completion records.

    Only deletes file:// URIs. StepTrace rows are preserved (audit records).
    """
    cutoff = now - timedelta(days=_sched().artifact_retention_days)

    old_traces = (
        db.query(StepTrace)
        .filter(
            StepTrace.step_id == "__job__",
            StepTrace.event_type == "RUN_COMPLETE",
            StepTrace.created_at < cutoff,
        )
        .all()
    )

    if not old_traces:
        return

    file_deleted_count = 0
    for trace in old_traces:
        snapshot = _safe_json_loads(trace.output)
        artifact = snapshot.get("artifact") if isinstance(snapshot, dict) else None
        if not artifact or not isinstance(artifact, dict):
            continue
        storage_uri = artifact.get("storage_uri")
        if not storage_uri:
            continue
        try:
            parsed = urlparse(storage_uri)
            if parsed.scheme.lower() == "file":
                if parsed.netloc and parsed.path:
                    local_path = Path(f"//{parsed.netloc}{unquote(parsed.path)}")
                elif parsed.netloc and not parsed.path:
                    local_path = Path(unquote(parsed.netloc))
                else:
                    local_path = Path(unquote(parsed.path))
                if local_path.exists() and local_path.is_file():
                    os.remove(local_path)
                    file_deleted_count += 1
        except Exception as e:
            logger.warning(f"Failed to delete artifact file {storage_uri}: {e}")

    if file_deleted_count:
        logger.info(
            "steptrace_artifacts_pruned",
            extra={"traces_scanned": len(old_traces), "files_deleted": file_deleted_count},
        )
