"""Device Lease Reconciler — ADR-0019 Phase 4a/4b.

The **sole handler** of lease expiration.  Replaces watchdog's
``_check_device_lock_expiration`` which is now disabled.

Two-phase lease expiry:
  Phase 1: RUNNING + expired-ACTIVE-lease → UNKNOWN (lease stays ACTIVE, device blocked)
  Phase 2: UNKNOWN + grace expired → release_lease + FAILED

Phase 2 (and the stale-UNKNOWN check) drains up to ``RECONCILER_DRAIN_BATCH``
candidates per tick, one transaction each (#2531 — the shape was one candidate
per tick, i.e. a hard 1 device / ``reconciler_interval_seconds`` ceiling).
While expiry backlog remains, ``device_lease_reconcile_once`` re-runs the whole
check set inside the same lock hold, bounded by
``RECONCILER_DRAIN_MAX_SECONDS`` (#2554) — the batch cap guards the transaction
boundary, it is not the throughput knob.

Also handles:
  - Stale UNKNOWN jobs whose lease is already gone
  - Terminal jobs with lingering ACTIVE leases (D5)

Entry point: ``device_lease_reconcile_once()`` invoked by APScheduler
IntervalTrigger (see ``app_scheduler.py``).
"""

from __future__ import annotations

from backend.services.device_return import job_guard_deadline

import asyncio
from dataclasses import dataclass
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import sqlalchemy.exc
from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.dialects.postgresql import TIMESTAMP

from backend.core.database import AsyncSessionLocal
from backend.core.db_overload_state import should_defer_liveness_check
from backend.core.metrics import (
    reconciler_runs,
    reconciler_actions,
    reconciler_unknown_backlog,
)
from backend.core.settings.scheduler import get_scheduler_settings
from backend.core.adr0026_params import DEFAULTS as _ADR0026_DEFAULTS
from backend.core.nats_bus import (
    NatsBus,
    NatsBusError,
    get_nats_bus,
    is_nats_enabled,
    is_nats_ready,
)
from backend.models.device_lease import DeviceLease
from backend.models.host import Device
from backend.models.enums import (
    TERMINAL_JOB_STATUSES,
    JobStatus,
    LeaseStatus,
    LeaseType,
)
from backend.models.job import JobInstance, StepTrace
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.plan_run import PlanRun
from backend.services.aggregator import PlanAggregator
from backend.services.device_return import handle_job_lease_release
# 兼容 #3723 U3 SourceGuard 的精确锚点计数（固定 6 处），新分支用别名调用同一入口。
from backend.services.device_return import handle_job_lease_release as _release_job_lease_entry
from backend.services.state_machine import InvalidTransitionError, JobStateMachine
from backend.services.telemetry_kv import _derive_device_business_status
from backend.services.v2_lease_renewer import check_v2_job_progress_fresh

logger = logging.getLogger(__name__)

from backend.core.job_timeout_config import (
    ABORT_ACK_GRACE_SECONDS as _ABORT_REAPER_GRACE_SECONDS,
    DISARM_SCRIPT_NAMES as _DISARM_SCRIPT_NAMES,  # noqa: F401  # 测试兼容再导出
    EXECUTING_DISARM as _EXECUTING_DISARM,  # noqa: F401  # 测试兼容再导出
    UNCONFIRMED_CLAIM_TIMEOUT_SECONDS as _UNCONFIRMED_CLAIM_TIMEOUT_SECONDS,
    UNKNOWN_GRACE_SECONDS as _UNKNOWN_GRACE_SECONDS,
    abort_reap_clock as _abort_reap_clock_pure,
    abort_request_covers_job as _abort_request_covers_job_pure,
    coordinator_progress_freshness_seconds as _coordinator_progress_freshness_seconds_pure,
    disarm_grace_defers_reap as _disarm_grace_defers_reap_pure,
    disarm_step_timeout_seconds as _disarm_step_timeout_seconds_pure,
    host_abort_clock_at as _host_abort_clock_at_pure,
    parse_abort_at as _parse_abort_at,
)

# ── Phase 4b: terminal statuses for D5 cleanup.  Does NOT include UNKNOWN —
#    UNKNOWN must go through the grace-period branch.
#    Single source is ``TERMINAL_JOB_STATUSES`` (#3646 emergency release uses it too).
_FINAL_STATUSES = TERMINAL_JOB_STATUSES

# #4749：控制面启动 / DB 过载后的存活判定冷静期（对齐 recycler #4253 机制）。
_LIVENESS_DISRUPTION_GRACE_SECONDS = 120.0

# #4749 契约 v1.2（R3-B）：单轮 V2 NATS KV 预检总墙钟预算（远小于 15s tick 与 30s PG 超时）。
_V2_PRECHECK_BUDGET_SECONDS = 5.0


async def _reset_busy_device_if_no_active_lease(db, device) -> None:
    """非欠账释租后，在没有残留 ACTIVE 租约时按心跳三态复位 BUSY 设备。

    仅改 ``BUSY``：``MAINTENANCE`` 欠账或其它既有状态不得被覆盖。
    """
    if device is None or device.status != "BUSY":
        return
    residual_active = (
        await db.execute(
            select(DeviceLease.id)
            .where(
                DeviceLease.device_id == device.id,
                DeviceLease.status == LeaseStatus.ACTIVE.value,
            )
            .limit(1)
        )
    ).first()
    if residual_active is not None:
        return
    device.status = _derive_device_business_status(
        adb_state=device.adb_state or "",
        adb_connected=bool(device.adb_connected),
        has_active_lease=False,
    )


@dataclass(frozen=True)
class _ExpiredLeaseCandidate:
    """过期 ACTIVE 租约的不可变纯值快照（rollback 后不依赖 ORM 状态）。"""

    id: int
    device_id: int
    job_id: Optional[int]
    lease_generation: int


async def _precheck_v2_fresh_fences(
    db,
    candidates: list[_ExpiredLeaseCandidate],
    *,
    nats_bus: Optional[NatsBus],
    precheck_budget_seconds: float = _V2_PRECHECK_BUDGET_SECONDS,
) -> dict[int, tuple[int, int]]:
    """判死前 NATS-First 预检（契约 v1.2）：零打开 PG 事务、仅 PENDING/RUNNING、总预算有界。

    只读 ``JOIN JobInstance`` 过滤（不加 ``FOR UPDATE``）并提取纯值 ``targets`` 后，在任何 NATS
    I/O 之前显式 ``await db.rollback()`` 关闭只读 PG 事务（与 ``V2LeaseRenewer._scan_candidates``
    同纪律），确保 NATS 等待期间 ``pg_stat_activity`` 绝不为 ``idle in transaction``（#4777 R3）。
    观测时间 ``now_dt=None`` 在每条候选各自 ``get_msg`` 返回后采样（R1）。
    总预算 ``precheck_budget_seconds`` 耗尽时取消未完成子任务并保留 ``done`` 中已通过结果；
    外层 ``CancelledError`` 取消并等待全部子任务清理后严格向上透传。
    """
    fresh: dict[int, tuple[int, int]] = {}
    job_ids = sorted({c.job_id for c in candidates if c.job_id is not None})
    if not job_ids:
        return fresh

    bus = nats_bus
    if bus is None:
        if not (is_nats_enabled() and is_nats_ready()):
            return fresh
        try:
            bus = get_nats_bus()
        except NatsBusError:
            return fresh

    generation_by_job: dict[int, set[int]] = {}
    for c in candidates:
        if c.job_id is not None:
            generation_by_job.setdefault(c.job_id, set()).add(c.lease_generation)

    states = (await db.execute(
        select(V2JobStreamState)
        .join(JobInstance, JobInstance.id == V2JobStreamState.job_id)
        .where(
            V2JobStreamState.job_id.in_(job_ids),
            V2JobStreamState.terminal_status.is_(None),
            JobInstance.status.in_((JobStatus.PENDING.value, JobStatus.RUNNING.value)),
        )
    )).scalars().all()

    # rollback 前提取纯值目标元组，杜绝 rollback 后访问 ORM 触发 MissingGreenlet。
    targets: list[tuple[int, int, int]] = []
    for state in states:
        job_id = int(state.job_id)
        epoch = int(state.execution_epoch or 0)
        token = int(state.lease_fencing_token or 0)
        if (
            epoch > 0
            and token > 0
            and token in generation_by_job.get(job_id, set())
        ):
            targets.append((job_id, epoch, token))
    targets.sort(key=lambda item: item[0])
    if not targets:
        # 纯 V1 或无合格目标场景：不发起 NATS 请求，也不改变调用方原事务路径。
        return fresh

    # 关键事务边界（v1.2 R3-A）：发起任何 NATS 网络 I/O 之前关闭只读 PG 事务。
    await db.rollback()

    semaphore = asyncio.Semaphore(16)

    async def _check_one(job_id: int, epoch: int, token: int) -> bool:
        async with semaphore:
            try:
                return await check_v2_job_progress_fresh(
                    bus,
                    job_id=job_id,
                    expected_epoch=epoch,
                    expected_lease_token=token,
                    now_dt=None,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug(
                    "reconciler_v2_progress_precheck_failed job=%s", job_id, exc_info=True,
                )
                return False

    task_meta: dict[asyncio.Task[bool], tuple[int, int, int]] = {}
    for job_id, epoch, token in targets:
        t = asyncio.create_task(_check_one(job_id, epoch, token))
        task_meta[t] = (job_id, epoch, token)

    try:
        done, pending = await asyncio.wait(
            set(task_meta.keys()),
            timeout=max(0.0, float(precheck_budget_seconds)),
        )
    except asyncio.CancelledError:
        for t in task_meta:
            t.cancel()
        await asyncio.gather(*task_meta.keys(), return_exceptions=True)
        raise

    # 区分两类取消：done 中已取消的任务发生在预算超时清理之前（KV 层内部抛
    # CancelledError 或外部单独取消子任务），必须清理其余子任务并向上传播，绝不
    # 静默吞成 fail-closed；只有下方预算超时后由本函数主动取消的 pending 才 fail-closed。
    if any(t.cancelled() for t in done):
        for t in task_meta:
            t.cancel()
        await asyncio.gather(*task_meta.keys(), return_exceptions=True)
        raise asyncio.CancelledError()

    # 先收割 done（保留已完成的新鲜结果），再取消并等待 pending 干净收尾。
    for t in done:
        job_id, epoch, token = task_meta[t]
        if t.exception() is not None:
            continue
        if t.result():
            fresh[job_id] = (epoch, token)

    if pending:
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        logger.warning(
            "reconciler_v2_nats_precheck_budget_exhausted "
            "total=%d checked=%d skipped=%d budget_s=%.2f",
            len(targets),
            len(done),
            len(pending),
            float(precheck_budget_seconds),
        )
    return fresh


async def _recheck_fresh_v2_fence_locked(
    db,
    *,
    job_id: int,
    lease: DeviceLease,
    fresh_v2_fences: dict[int, tuple[int, int]],
) -> bool:
    """锁内二次复核：租约代次与 V2 流状态仍匹配预检通过的 (epoch, token)（只读，无 FOR UPDATE）。"""
    verified = fresh_v2_fences.get(job_id)
    if verified is None:
        return False
    verified_epoch, verified_token = verified
    if int(lease.lease_generation or 0) != verified_token:
        return False
    state = (
        await db.execute(
            select(V2JobStreamState)
            .where(V2JobStreamState.job_id == job_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if (
        state is None
        or state.terminal_status is not None
        or int(state.execution_epoch or 0) != verified_epoch
        or int(state.lease_fencing_token or 0) != verified_token
    ):
        return False
    return True


# ═══════════════════════════════════════════════════════════════════════════════
# Check 1: expired ACTIVE leases → UNKNOWN / FAILED
# ═══════════════════════════════════════════════════════════════════════════════

async def _reconcile_expired_leases(
    db,
    *,
    nats_bus: Optional[NatsBus] = None,
    precheck_budget_seconds: float = _V2_PRECHECK_BUDGET_SECONDS,
) -> tuple[int, int, int]:
    """Process all expired ACTIVE JOB leases.

    Phase 2（UNKNOWN 过宽限 → 释放 + 终态化）单轮最多排空
    ``RECONCILER_DRAIN_BATCH`` 条候选（#2531），一候选一事务边界；上限外的
    余下候选留待下一 tick，并由 ``reconciler_drain_truncated`` 日志读数暴露。

    Returns (unknown_count, failed_count, terminal_released_count).
    """
    now = datetime.now(timezone.utc)
    defer_liveness, disruption_age, disruption_source = should_defer_liveness_check(
        _LIVENESS_DISRUPTION_GRACE_SECONDS
    )

    expired_rows = (await db.execute(
        select(DeviceLease).where(
            DeviceLease.status == LeaseStatus.ACTIVE.value,
            DeviceLease.lease_type == LeaseType.JOB.value,
            DeviceLease.expires_at < now,
        )
    )).scalars().all()
    # 立即提取不可变纯值快照：预检内部 rollback 关闭读事务后不触发 ORM 惰性重载。
    candidates = [
        _ExpiredLeaseCandidate(
            id=int(lease.id),
            device_id=int(lease.device_id),
            job_id=int(lease.job_id) if lease.job_id is not None else None,
            lease_generation=int(lease.lease_generation or 0),
        )
        for lease in expired_rows
    ]

    # #4749: 判死前 NATS-First 预检在任何 begin_nested()/FOR UPDATE 行锁之外，且零打开 PG 事务。
    fresh_v2_fences: dict[int, tuple[int, int]] = {}
    if not defer_liveness and any(c.job_id is not None for c in candidates):
        fresh_v2_fences = await _precheck_v2_fresh_fences(
            db,
            candidates,
            nats_bus=nats_bus,
            precheck_budget_seconds=precheck_budget_seconds,
        )

    # #1959 / #992: 全局一致锁序 —— 先 Job 再 Lease；#3723 §3.4.4 I5 再在其间插入 Device。
    # complete（``complete_job``）与 ``extend_leases_batch`` 都是 Job → Lease；
    # 本检查原先相反（先 ``FOR UPDATE`` DeviceLease，再 ``FOR UPDATE`` JobInstance），
    # 于是「批量续租 × 过期回收」在同一 (job, lease) 两行上形成环路等待，
    # PostgreSQL 反复检测到死锁（2026-09-13/14 观测 83 次，48 次卡在
    # ``job_instance`` 元组）。候选按 job_id 升序处理，与 ``extend_leases_batch``
    # 的 ``WHERE id IN (...) ORDER BY id FOR UPDATE``（``agent_api.py:1562`` 起）
    # 处于同一全序，避免跨候选再引入逆序；``job_id`` 为 NULL 的孤儿租约没有
    # Job 可取锁，排在最后。
    ordered = sorted(candidates, key=lambda c: (
        c.job_id is None, c.job_id or 0, c.id,
    ))

    unknown_count = 0
    failed_count = 0
    terminal_released_count = 0
    deferred_count = 0
    # #2531: 单轮排空上限。计数只算「走到 Phase 2 终态化」的候选——Phase 1
    # （RUNNING→UNKNOWN）与孤儿/D5 分支本来就不设预算，也不能被挤掉（今天
    # 它们一轮就吃掉 25 台）。上限到达后余下候选留待下轮，并打
    # ``reconciler_drain_truncated`` 读数。
    drain_batch = get_scheduler_settings().reconciler_drain_batch
    drained = 0
    left_after_cap = 0

    for index, candidate in enumerate(ordered):
        if drained >= drain_batch:
            left_after_cap = len(ordered) - index
            break
        # #1172/#986: on_job_terminal 自管理提交（聚合后先提交父终态再触发链式
        # 派发）——**不得**在 begin_nested 内调用。#1172 当时的做法是「savepoint
        # 释放后由函数尾部终态化一次，其余候选下轮 tick」，代价就是 #2531 的
        # 4 台/分钟。现在的做法是**一候选一事务边界**：savepoint 一释放就立刻
        # 为该候选终态化，于是每个候选的「Job 终态 + 计数 + 聚合」自成一个提交，
        # 既不跨候选混交父终态化，也不必把整轮押在最后一条上。
        terminalize: JobInstance | None = None
        try:
            async with db.begin_nested():
                # 锁序：Job → Device → Lease（#1959 I1 + #3723 §3.4.4 I5）。
                # candidate 来自预扫描，其 job_id 即该行的真实归属——``acquire_lease``
                # 只 INSERT 新行（``lease_manager.py:126`` 起），租约行的 job_id 不会换绑，
                # 因此可以据此在锁 Lease 之前先锁 Job，再锁 Device（与认领代次 CAS 同序）。
                job = None
                if candidate.job_id is not None:
                    try:
                        job = (await db.execute(
                            select(JobInstance)
                            .where(JobInstance.id == candidate.job_id)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )).scalars().first()
                    except Exception:
                        logger.warning(
                            "reconciler_job_load_failed job=%s", candidate.job_id,
                            exc_info=True,
                        )
                        continue

                # I5 / #3723 §3.4.4：在 Lease 之前锁 Device
                device = (
                    await db.execute(
                        select(Device)
                        .where(Device.id == candidate.device_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalars().first()

                lease = (await db.execute(
                    select(DeviceLease)
                    .where(DeviceLease.id == candidate.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalars().first()
                if (
                    lease is None
                    or lease.status != LeaseStatus.ACTIVE.value
                    or lease.expires_at >= now
                ):
                    continue
                job_id = lease.job_id
                device_id = lease.device_id

                if candidate.job_id != job_id:
                    # 理论上不可达：租约行只 INSERT、不换绑 job（acquire_lease）。
                    # 一旦出现，说明预扫描与锁内行已不同源——保守跳过，交下一轮，
                    # 以免在未持该 Job 锁时触碰 Lease 而破坏刚建立的锁序。
                    logger.warning(
                        "reconciler_lease_job_mismatch lease=%s scanned_job=%s locked_job=%s",
                        candidate.id, candidate.job_id, job_id,
                    )
                    continue

                if job_id is None:
                    # Orphan lease (no associated job) — release it directly
                    lease.status = LeaseStatus.RELEASED.value
                    lease.released_at = now
                    logger.warning(
                        "reconciler_orphan_lease_released device=%s job=None", device_id,
                    )
                    terminal_released_count += 1
                    continue

                if job is None:
                    # Orphan lease (job deleted, but FK should prevent this) — release it.
                    # 没有 Job 行可取锁，故不触及锁序不变量。
                    await handle_job_lease_release(
                        db, device_id=device_id, job_id=job_id, job=job,
                    )
                    logger.warning(
                        "reconciler_orphan_lease_released device=%s job=%s", device_id, job_id,
                    )
                    terminal_released_count += 1
                    continue

                if job.status in _FINAL_STATUSES:
                    # D5: terminal job with lingering ACTIVE lease
                    await handle_job_lease_release(
                        db, device_id=device_id, job_id=job_id, job=job,
                    )
                    await _reset_busy_device_if_no_active_lease(db, device)
                    logger.warning(
                        "reconciler_terminal_job_active_lease device=%s job=%s status=%s",
                        device_id, job_id, job.status,
                    )
                    terminal_released_count += 1
                    continue

                if defer_liveness:
                    # #4749: 入口已处冷静期时的快速跳过；孤儿与 D5 终态清理在上面照常执行。
                    # 入口未处冷静期但在轮次中途发生 overload 的情形由下方各转换前实时重读兜底。
                    deferred_count += 1
                    continue

                if job.status == JobStatus.RUNNING.value:
                    # #4749: NATS KV 进度仍新鲜且锁内复核围栏未变 → 跳过判死交续租器复活。
                    if job.id in fresh_v2_fences and await _recheck_fresh_v2_fence_locked(
                        db, job_id=job.id, lease=lease, fresh_v2_fences=fresh_v2_fences,
                    ):
                        logger.info(
                            "reconciler_v2_skipped_fresh_nats_progress "
                            "device=%s job=%s epoch=%s",
                            device_id, job_id, fresh_v2_fences[job.id][0],
                        )
                        continue
                    # #4777 R2: 每次存活状态转换前实时重读冷静期（覆盖轮次内新发生 overload）。
                    if should_defer_liveness_check(_LIVENESS_DISRUPTION_GRACE_SECONDS)[0]:
                        deferred_count += 1
                        continue
                    # Phase 1: RUNNING → UNKNOWN, keep lease ACTIVE (blocking)
                    try:
                        JobStateMachine.transition(job, JobStatus.UNKNOWN, "lease_expired")
                        job.ended_at = now  # REQUIRED: grace period & recovery depend on this
                        await db.flush()
                        logger.warning(
                            "reconciler_lease_expired_running_to_unknown device=%s job=%s",
                            device_id, job_id,
                        )
                        unknown_count += 1
                    except InvalidTransitionError:
                        logger.debug(
                            "reconciler_skip_invalid_transition device=%s job=%s status=%s",
                            device_id, job_id, job.status,
                        )
                    continue

                if job.status == JobStatus.UNKNOWN.value:
                    # Phase 2: UNKNOWN + grace expired → release + FAILED
                    grace_deadline = now - timedelta(seconds=_UNKNOWN_GRACE_SECONDS)
                    if job.ended_at and job.ended_at < grace_deadline:
                        # #4777 R2: 释放租约与 FAILED 转换前实时重读冷静期。
                        if should_defer_liveness_check(_LIVENESS_DISRUPTION_GRACE_SECONDS)[0]:
                            deferred_count += 1
                            continue
                        await handle_job_lease_release(
                            db, device_id=device_id, job_id=job_id, job=job,
                        )
                        await _reset_busy_device_if_no_active_lease(db, device)

                        try:
                            JobStateMachine.transition(
                                job, JobStatus.FAILED, "unknown_grace_timeout",
                            )
                            await db.flush()
                            terminalize = job  # 退出 savepoint 后立刻为该候选终态化
                        except InvalidTransitionError:
                            pass
                    # else: still within grace — do nothing
                    # #2531: 此处历史上是 ``break``——「已处理一条就收尾」才是
                    # 12s/台的唯一成因。UNKNOWN 候选之间没有共享状态，收尾一条
                    # 并没有换来任何不变量，只换来 O(N) 的收口时长。
                    # 不 ``continue``：要走到 try/except 之后的终态化。

                if job.status == JobStatus.PENDING.value:
                    # V2 作业在 Stage 1/2 保持 PENDING 且 recycler 已按 V2JobStreamState
                    # 豁免；租约过期时必须由本检查回收，否则崩溃的 PENDING 作业会永久
                    # 持过期 ACTIVE 租约锁死设备。只读判存在性，绝不对 V2JobStreamState
                    # 加 FOR UPDATE（避免与 log_funnel_v2 的 State→Job 锁序成环）。
                    is_v2 = bool(
                        (
                            await db.execute(
                                select(
                                    exists(
                                        select(1).where(
                                            V2JobStreamState.job_id == job.id
                                        )
                                    )
                                )
                            )
                        ).scalar()
                    )
                    if not is_v2:
                        # V1 PENDING 保持既有 skip（由 recycler 处理）。
                        continue

                    if job.id in fresh_v2_fences and await _recheck_fresh_v2_fence_locked(
                        db, job_id=job.id, lease=lease, fresh_v2_fences=fresh_v2_fences,
                    ):
                        logger.info(
                            "reconciler_v2_skipped_fresh_nats_progress "
                            "device=%s job=%s epoch=%s",
                            device_id, job_id, fresh_v2_fences[job.id][0],
                        )
                        continue

                    # #4777 R2: V2 PENDING→FAILED 与释租前实时重读冷静期。
                    if should_defer_liveness_check(_LIVENESS_DISRUPTION_GRACE_SECONDS)[0]:
                        deferred_count += 1
                        continue

                    await _release_job_lease_entry(
                        db, device_id=device_id, job_id=job_id, job=job,
                    )
                    await _reset_busy_device_if_no_active_lease(db, device)
                    try:
                        JobStateMachine.transition(
                            job, JobStatus.FAILED, "v2_pending_lease_expired",
                        )
                        job.ended_at = now
                        await db.flush()
                        terminalize = job
                    except InvalidTransitionError:
                        pass
        except Exception:
            logger.exception(
                "reconciler_expired_lease_failed lease=%s device=%s job=%s",
                candidate.id, candidate.device_id, candidate.job_id,
            )
            # 该候选的 savepoint 已回滚：不得拿 ``terminalize`` 去聚合一个
            # 并不存在的终态写入，直接处理下一个候选。
            continue

        if terminalize is None:
            continue
        try:
            await PlanAggregator.on_job_terminal(terminalize, db)
        except Exception:
            # 终态化失败（父聚合/链式派发那一段）把外层事务打成 aborted——
            # 继续往下只会让余下每个候选都撞一次 ``InFailedSqlTransaction``。
            # 回滚并收尾：已提交的候选保持不动，未提交的（含本条）下轮重来。
            logger.exception(
                "reconciler_drain_terminalize_failed check=expired_leases job=%s",
                terminalize.id,
            )
            await db.rollback()
            left_after_cap = max(left_after_cap, len(ordered) - index - 1)
            break
        # #2635：**一候选一事务边界**——在此显式提交，使 plan_run 行锁在进入下一候选
        # （取 job 锁）**之前**释放，锁序回到 I2 基准 `job → plan_run`。
        #
        # 修复前：提交只发生在 `on_job_terminal` → finalization 编排的
# `plan_run_finalization.finalize_parent_run_async`（原 `_post_aggregation_side_effects_async`，#3299 并入编排者）
        # 的 `applied=True` 分支（即 `terminal_job_count >= total_job_count`，仅**末位**
        # 候选成立）。故从第 2 条候选起，同一事务在**已持 plan_run 行锁**的情况下再去
        # 锁 job 行 ⇒ 实际锁序 `plan_run → job`，与 `complete_agent_job`（`job → plan_run`）
        # 相反 ⇒ 可成环（本仓 09-14 起对该族做过四轮修复）。
        #
        # 契约：`on_job_terminal` 在 `applied=True` 时**已自行 commit**，此处的空提交无害
        # （无变更的 commit 是 no-op）；但其返回后调用方**不得再依赖会话内未提交状态**
        # ——下面的计数/日志只用已在 Python 侧取出的值。
        await db.commit()
        drained += 1
        failed_count += 1
        logger.warning(
            "reconciler_unknown_grace_released device=%s job=%s ended_at=%s drained=%d/%d",
            terminalize.device_id, terminalize.id, terminalize.ended_at,
            drained, drain_batch,
        )

    if left_after_cap:
        logger.warning(
            "reconciler_drain_truncated check=expired_leases drained=%d "
            "remaining=%d drain_batch=%d",
            drained, left_after_cap, drain_batch,
        )

    if deferred_count:
        _, log_age, log_source = should_defer_liveness_check(
            _LIVENESS_DISRUPTION_GRACE_SECONDS
        )
        logger.info(
            "reconciler_defer_liveness_expired_leases "
            "deferred=%d disruption_age_s=%.1f source=%s",
            deferred_count,
            float(log_age if log_age is not None else (disruption_age or 0.0)),
            log_source or disruption_source or "unknown",
        )

    return unknown_count, failed_count, terminal_released_count


# ═══════════════════════════════════════════════════════════════════════════════
# Check 2: stale UNKNOWN jobs whose lease is already gone
# ═══════════════════════════════════════════════════════════════════════════════

async def _reconcile_stale_unknown_jobs(db) -> int:
    """Finalize UNKNOWN jobs past grace whose ACTIVE lease has already
    been released (e.g. by watchdog before it was disabled, or by a prior
    Reconciler pass that failed to transition the job).

    与 ``_reconcile_expired_leases`` 的 Phase 2 同形：单轮最多排空
    ``RECONCILER_DRAIN_BATCH`` 条（#2531），候选按 ``job_instance.id`` 升序取锁，
    并在每个已终态化的候选项后显式提交（#2787：一候选一事务边界，锁序回 I2 基准）。
    """
    now = datetime.now(timezone.utc)
    grace_deadline = now - timedelta(seconds=_UNKNOWN_GRACE_SECONDS)
    defer_liveness, disruption_age, disruption_source = should_defer_liveness_check(
        _LIVENESS_DISRUPTION_GRACE_SECONDS
    )

    # #2531: 批量后排锁序——候选按 id 升序，与 ``extend_leases_batch``
    # （``WHERE id IN (...) ORDER BY id FOR UPDATE``）同一全序；原先一候选一事务
    # 时顺序无关紧要，一轮多解后它就决定会不会互等。
    stale = (await db.execute(
        select(JobInstance).where(
            JobInstance.status == JobStatus.UNKNOWN.value,
            JobInstance.ended_at.is_not(None),
            or_(
                JobInstance.ended_at < grace_deadline,
                JobInstance.status_reason == "claim_unconfirmed",
            ),
        )
        .order_by(JobInstance.id)
    )).scalars().all()

    failed = 0
    deferred_count = 0
    drain_batch = get_scheduler_settings().reconciler_drain_batch
    drained = 0
    left_after_cap = 0
    for index, candidate in enumerate(stale):
        # #4749: 冷静期只暂缓 unknown_grace_timeout，claim_unconfirmed 不受阻。
        if defer_liveness and candidate.status_reason != "claim_unconfirmed":
            deferred_count += 1
            continue
        if drained >= drain_batch:
            left_after_cap = len(stale) - index
            break
        # #1172/#986: 不在 begin_nested 内调用 on_job_terminal。#2531 把「函数尾部
        # 终态化一次 + break」改成「savepoint 一释放就为该候选终态化」，其余候选不再
        # 押在同一轮收尾上；但事务边界当时并未随之下沉（#2787：自述与实现相反，
        # 提交只在末位候选的 `on_job_terminal` 内成立）——边界现由本循环尾部的显式
        # commit 保证，与 check 1 的 #2635 修复同形。
        terminalize: JobInstance | None = None
        try:
            async with db.begin_nested():
                job = (await db.execute(
                    select(JobInstance)
                    .where(JobInstance.id == candidate.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalars().first()
                if (
                    job is None
                    or job.status != JobStatus.UNKNOWN.value
                    or job.ended_at is None
                    or (
                        job.ended_at >= grace_deadline
                        and job.status_reason != "claim_unconfirmed"
                    )
                ):
                    continue
                # If there's still an ACTIVE lease, release it
                active_lease = (await db.execute(
                    select(DeviceLease).where(
                        DeviceLease.device_id == job.device_id,
                        DeviceLease.job_id == job.id,
                        DeviceLease.lease_type == LeaseType.JOB.value,
                        DeviceLease.status == LeaseStatus.ACTIVE.value,
                    )
                )).scalars().first()

                # #4777 R2: unknown_grace_timeout 转换前实时重读冷静期；claim_unconfirmed 不受阻。
                if (
                    job.status_reason != "claim_unconfirmed"
                    and should_defer_liveness_check(_LIVENESS_DISRUPTION_GRACE_SECONDS)[0]
                ):
                    deferred_count += 1
                    continue

                if active_lease is not None:
                    await handle_job_lease_release(
                        db, device_id=job.device_id, job_id=job.id, job=job,
                    )

                try:
                    final_reason = (
                        "claim_unconfirmed"
                        if job.status_reason == "claim_unconfirmed"
                        else "unknown_grace_timeout"
                    )
                    JobStateMachine.transition(
                        job, JobStatus.FAILED, final_reason,
                    )
                    await db.flush()
                    terminalize = job
                except InvalidTransitionError:
                    pass
                # #2531: 原为 ``break``（同上，一候选一 tick）。
        except Exception:
            logger.exception(
                "reconciler_stale_unknown_failed device=%s job=%s",
                candidate.device_id, candidate.id,
            )
            continue

        if terminalize is None:
            continue
        try:
            await PlanAggregator.on_job_terminal(terminalize, db)
        except Exception:
            logger.exception(
                "reconciler_drain_terminalize_failed check=stale_unknown job=%s",
                terminalize.id,
            )
            await db.rollback()
            left_after_cap = max(left_after_cap, len(stale) - index - 1)
            break
        # #2787：**一候选一事务边界**——在此显式提交，使 plan_run 行锁在进入下一候选
        # （取 job 锁）**之前**释放，锁序回到 I2 基准 `job → plan_run`，与 check 1 的
        # #2635 修复同形。
        #
        # 修复前该边界只在末位候选成立（`on_job_terminal` 仅在 `applied=True`，即
        # `terminal_job_count >= total_job_count` 时自行 commit）：从第 2 条候选起，
        # 同一事务在**已持 plan_run 行锁**的情况下再取 job 行锁 ⇒ 实际锁序
        # `plan_run → job`，与 `complete_agent_job` 的 `job → plan_run` 相反 ⇒ 可成环。
        #
        # 契约同 check 1：`on_job_terminal` 在 `applied=True` 时**已自行 commit**，此处
        # 的空提交无害；但其返回后调用方**不得再依赖会话内未提交状态**。
        await db.commit()
        drained += 1
        failed += 1
        try:
            reconciler_actions.labels(
                action="to_failed",
                reason=terminalize.status_reason or "unknown_grace_timeout",
            ).inc()
        except Exception:
            logger.debug("reconciler_metrics_failed", exc_info=True)
        logger.warning(
            "reconciler_stale_unknown_finalized device=%s job=%s ended_at=%s drained=%d/%d",
            terminalize.device_id, terminalize.id, terminalize.ended_at,
            drained, drain_batch,
        )

    if left_after_cap:
        logger.warning(
            "reconciler_drain_truncated check=stale_unknown drained=%d "
            "remaining=%d drain_batch=%d",
            drained, left_after_cap, drain_batch,
        )

    if deferred_count:
        _, log_age, log_source = should_defer_liveness_check(
            _LIVENESS_DISRUPTION_GRACE_SECONDS
        )
        logger.info(
            "reconciler_defer_liveness_stale_unknown "
            "deferred=%d disruption_age_s=%.1f source=%s",
            deferred_count,
            float(log_age if log_age is not None else (disruption_age or 0.0)),
            log_source or disruption_source or "unknown",
        )

    return failed


# ═══════════════════════════════════════════════════════════════════════════════
# Check 2b: unconfirmed RUNNING claims (#3931)
# ═══════════════════════════════════════════════════════════════════════════════

async def _reconcile_unconfirmed_claims(db) -> int:
    """Release & fail RUNNING claims that never produced any Agent confirmation (#3931).

    When a claim HTTP response is lost and the Agent never re-claims or crashes,
    waiting 600s lease expiry + 300s UNKNOWN grace (15m) stalls sibling barrier
    devices. If ``_UNCONFIRMED_CLAIM_TIMEOUT_SECONDS`` elapses with ZERO execution
    heartbeat, patrol heartbeat, progress, execution_state, disarm_guard,
    StepTrace, or lease renewal, the job never started running and is safe to
    release & fail immediately (per-candidate commit, I5 lock order).
    """
    timeout_seconds = _UNCONFIRMED_CLAIM_TIMEOUT_SECONDS
    if timeout_seconds <= 0:
        return 0
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=timeout_seconds)

    candidates = (await db.execute(
        select(JobInstance)
        .join(
            DeviceLease,
            (DeviceLease.job_id == JobInstance.id)
            & (DeviceLease.device_id == JobInstance.device_id),
        )
        .where(
            JobInstance.status == JobStatus.RUNNING.value,
            JobInstance.execution_state.is_(None),
            JobInstance.last_execution_heartbeat_at.is_(None),
            JobInstance.last_patrol_heartbeat_at.is_(None),
            JobInstance.last_progress_at.is_(None),
            JobInstance.disarm_guard.is_(None),
            JobInstance.finishing_guard.is_(None),
            JobInstance.started_at.is_not(None),
            JobInstance.started_at < cutoff,
            DeviceLease.lease_type == LeaseType.JOB.value,
            DeviceLease.status == LeaseStatus.ACTIVE.value,
            DeviceLease.renewed_at <= DeviceLease.acquired_at,
            ~exists(select(1).where(StepTrace.job_id == JobInstance.id)),
        )
        .order_by(JobInstance.id)
    )).scalars().all()

    failed = 0
    drain_batch = get_scheduler_settings().reconciler_drain_batch
    drained = 0
    left_after_cap = 0

    for index, candidate in enumerate(candidates):
        if drained >= drain_batch:
            left_after_cap = len(candidates) - index
            break
        terminalize: JobInstance | None = None
        try:
            async with db.begin_nested():
                # Lock order I5: Job -> Device -> DeviceLease
                job = (await db.execute(
                    select(JobInstance)
                    .where(JobInstance.id == candidate.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalars().first()
                if (
                    job is None
                    or job.status != JobStatus.RUNNING.value
                    or job.execution_state is not None
                    or job.last_execution_heartbeat_at is not None
                    or job.last_patrol_heartbeat_at is not None
                    or job.last_progress_at is not None
                    or job.disarm_guard is not None
                    or getattr(job, "finishing_guard", None) is not None
                    or job.started_at is None
                ):
                    continue
                started = (
                    job.started_at.replace(tzinfo=timezone.utc)
                    if job.started_at.tzinfo is None
                    else job.started_at.astimezone(timezone.utc)
                )
                if started >= cutoff:
                    continue

                await db.execute(
                    select(Device)
                    .where(Device.id == job.device_id)
                    .with_for_update()
                )
                lease = (await db.execute(
                    select(DeviceLease)
                    .where(
                        DeviceLease.job_id == job.id,
                        DeviceLease.device_id == job.device_id,
                        DeviceLease.lease_type == LeaseType.JOB.value,
                        DeviceLease.status == LeaseStatus.ACTIVE.value,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalars().first()
                if lease is None or lease.renewed_at > lease.acquired_at:
                    continue
                has_trace = (await db.execute(
                    select(StepTrace.id).where(StepTrace.job_id == job.id).limit(1)
                )).first()
                if has_trace is not None:
                    continue

                await handle_job_lease_release(
                    db, device_id=job.device_id, job_id=job.id, job=job,
                )
                try:
                    JobStateMachine.transition(job, JobStatus.UNKNOWN, "claim_unconfirmed")
                    job.ended_at = now
                    JobStateMachine.transition(job, JobStatus.FAILED, "claim_unconfirmed")
                    await db.flush()
                    terminalize = job
                except InvalidTransitionError:
                    pass
        except Exception:
            logger.exception(
                "reconciler_unconfirmed_claim_failed device=%s job=%s",
                candidate.device_id, candidate.id,
            )
            continue

        if terminalize is None:
            continue
        try:
            await PlanAggregator.on_job_terminal(terminalize, db)
        except Exception:
            logger.exception(
                "reconciler_drain_terminalize_failed check=unconfirmed_claims job=%s",
                terminalize.id,
            )
            await db.rollback()
            left_after_cap = max(left_after_cap, len(candidates) - index - 1)
            break
        await db.commit()
        drained += 1
        failed += 1
        try:
            reconciler_actions.labels(
                action="to_failed",
                reason=terminalize.status_reason or "unknown_grace_timeout",
            ).inc()
        except Exception:
            logger.debug("reconciler_metrics_failed", exc_info=True)
        logger.warning(
            "reconciler_unconfirmed_claim_released device=%s job=%s started_at=%s drained=%d/%d",
            terminalize.device_id, terminalize.id, terminalize.started_at,
            drained, drain_batch,
        )

    if left_after_cap:
        logger.warning(
            "reconciler_drain_truncated check=unconfirmed_claims drained=%d "
            "remaining=%d drain_batch=%d",
            drained, left_after_cap, drain_batch,
        )
    return failed


# ═══════════════════════════════════════════════════════════════════════════════
# Check 3: terminal jobs with lingering ACTIVE leases (D5)
# ═══════════════════════════════════════════════════════════════════════════════

async def _reconcile_terminal_job_active_leases(db) -> int:
    """Release ACTIVE JOB leases for jobs that are already in a terminal state.

    Uses an explicit JOIN to find (lease, job) pairs where the lease is still
    ACTIVE but the job has finished.  Does NOT change the job status.
    """
    rows = (await db.execute(
        select(DeviceLease, JobInstance.status)
        .join(JobInstance, JobInstance.id == DeviceLease.job_id)
        .where(
            DeviceLease.status == LeaseStatus.ACTIVE.value,
            DeviceLease.lease_type == LeaseType.JOB.value,
            JobInstance.status.in_(_FINAL_STATUSES),
        )
    )).all()

    released = 0
    for lease, _job_status in rows:
        try:
            async with db.begin_nested():
                await handle_job_lease_release(
                    db, device_id=lease.device_id, job_id=lease.job_id, job=None,
                )

                logger.warning(
                    "reconciler_terminal_job_active_lease_released device=%s job=%s status=%s",
                    lease.device_id, lease.job_id, _job_status,
                )
                released += 1
        except Exception:
            logger.exception(
                "reconciler_terminal_job_active_lease_failed lease=%s device=%s job=%s",
                lease.id, lease.device_id, lease.job_id,
            )

    return released


# ═══════════════════════════════════════════════════════════════════════════════
# Check 0: abort reaper — RUNNING + abort_requested + grace → UNKNOWN
# ═══════════════════════════════════════════════════════════════════════════════


# ── #3723 §3.0 第 5 条 / ADR-0061 D3.8：EXECUTING_DISARM 宽限续期 ─────────────
# 纯判断已收敛到 job_timeout_config（§3.3.2 A）；此处保留兼容导出薄壳。


def _coordinator_progress_freshness_seconds() -> int:
    """两个协调心跳周期（#3723 §3.0 第 5 条）。"""
    return _coordinator_progress_freshness_seconds_pure(
        int(_ADR0026_DEFAULTS.coordinator_heartbeat_interval_seconds)
    )


def _disarm_step_timeout_seconds(job: JobInstance) -> int | None:
    """解除步骤墙钟上限：pipeline_def.teardown 中解除脚本 timeout_seconds 的最大值。"""
    return _disarm_step_timeout_seconds_pure(getattr(job, "pipeline_def", None))


def _disarm_grace_defers_reap(
    job: JobInstance, abort_at: datetime, now: datetime,
) -> bool:
    """True → 本轮不回收（解除中且进度新鲜，且未超 abort_at+timeout 上限）。"""
    return _disarm_grace_defers_reap_pure(
        job,
        abort_at,
        now,
        progress_freshness_seconds=_coordinator_progress_freshness_seconds(),
    )


_ABORT_REAPER_BROADCASTS: dict[str, list[dict]] = {}


async def _abort_reaper_recheck_job(
    db, job_id: int, now: datetime, reason: str = "abort_ack_timeout",
    *,
    abort_at: datetime | None = None,
) -> tuple[bool, dict | None]:
    """Lock-reread one RUNNING+abort-requested candidate and recover it.

    R06-F04 (#989): the candidate scan above has already loaded the row into
    this session's identity map.  A plain ``SELECT ... FOR UPDATE`` on the
    same id returns that cached object *without refreshing its attributes*,
    so a terminal state committed by a concurrent ``/complete`` between the
    scan and the lock would be shadowed by the stale RUNNING view — the
    reaper would then write ABORTED/COMPLETED jobs back to UNKNOWN.
    ``populate_existing`` forces the locked re-read to refresh, and the
    re-check on fresh status is the conditional guard.

    Returns ``(changed, broadcast_item)`` — ``changed=False`` when the job is
    gone or no longer RUNNING (concurrent complete/abort won the race).
    """
    job = (await db.execute(
        select(JobInstance)
        .where(JobInstance.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().first()
    if job is None or job.status != JobStatus.RUNNING.value:
        return False, None
    # Candidate time/context may predate a committed phase or exit update.
    now = max(now, datetime.now(timezone.utc))
    context = (await db.execute(select(PlanRun.run_context).where(PlanRun.id == job.plan_run_id))).scalar_one_or_none()
    current_abort, _ = _abort_reap_clock_pure(context, job.id, job.host_id)
    if current_abort is None:
        return False, None
    finishing = getattr(job, "finishing_guard", None)
    legacy_disarm = job.disarm_guard
    active_guard = finishing if isinstance(finishing, dict) else legacy_disarm
    if isinstance(active_guard, dict) and active_guard.get("t0") is not None:
        # A repeated exit cannot move a negotiated tail's earliest anchor.
        current_abort = min(
            current_abort,
            datetime.fromtimestamp(active_guard["t0"], timezone.utc),
        )
    if (now - current_abort).total_seconds() <= _ABORT_REAPER_GRACE_SECONDS:
        return False, None
    abort_at = current_abort
    # ADR-0065 / B12 U1：统一 FinishingGuard 入口（含 teardown_disarm 与预留 atomic_commit）
    has_guard_column = finishing is not None or legacy_disarm is not None
    guarded = (
        await db.run_sync(lambda sync_db: job_guard_deadline(sync_db, job, now)) is not None
        if has_guard_column else
        abort_at is not None and _disarm_grace_defers_reap(job, abort_at, now)
    )
    if guarded:
        logger.info(
            "abort_reaper_defer_disarm job=%d execution_state=%s last_progress_at=%s",
            job.id, job.execution_state, job.last_progress_at,
        )
        return False, None
    try:
        JobStateMachine.transition(
            job, JobStatus.UNKNOWN, reason,
        )
    except InvalidTransitionError:
        logger.debug(
            "abort_reaper_skip_transition job=%d status=%s",
            job.id, job.status,
        )
        return False, None

    job.ended_at = now
    return True, {
        "type": "job_status",
        "job_id": job.id,
        "plan_run_id": job.plan_run_id,
        "status": "UNKNOWN",
        "plan_run_terminal": False,
    }



def _abort_at_expired(raw_abort_at: object, deadline: datetime) -> bool:
    """fallback 判据：abort 请求时刻早于 ``deadline``（Python 侧解析后比较）。"""
    parsed = _parse_abort_at(raw_abort_at)
    return parsed is not None and parsed < deadline


def _abort_request_covers_job(plan_run: PlanRun, job_id: int) -> bool:
    """该 job 是否在 ``abort_requested.requested_job_ids`` 之内（#2050）。"""
    ctx = plan_run.run_context if isinstance(plan_run.run_context, dict) else {}
    return _abort_request_covers_job_pure(ctx, job_id)



def _host_abort_clock_at(plan_run: PlanRun, host_id: str | None) -> object:
    """ADR-0043 D1：取 host 主体的 abort 时钟 ``abort_requested_hosts[host_id].at``。"""
    ctx = plan_run.run_context if isinstance(plan_run.run_context, dict) else {}
    return _host_abort_clock_at_pure(ctx, host_id)



def _abort_reap_clock(
    plan_run: PlanRun, job_id: int, host_id: str | None,
) -> tuple[datetime | None, str | None]:
    """ADR-0043 D1/D3：按被请求主体取该 job 的宽限时钟，并存时取更早者。"""
    ctx = plan_run.run_context if isinstance(plan_run.run_context, dict) else {}
    return _abort_reap_clock_pure(ctx, job_id, host_id)



async def _reconcile_aborted_running_jobs(db) -> tuple[int, list[dict]]:
    """P1: 扫描 RUNNING job 且 PlanRun.run_context 含 abort_requested 且
    grace 已到 → JobStateMachine.transition UNKNOWN，保留 ACTIVE lease 隔离
    设备。UNKNOWN grace 到期后再由标准 reconciler FAILED + release。

    候选面在时间判据之外还要求该 job **被请求过中止**
    （``abort_requested.requested_job_ids``，见 :func:`_abort_request_covers_job`）：
    host 级 abort 只请求该主机的 job，run 级 `at` 却对整轮成立（#2050）。
    集合缺失（历史数据）时退化为「只看 at」。

    ADR-0043（#2154）：时间判据改为**按请求主体取时钟**——host 级 abort 写
    ``abort_requested_hosts[host_id].at``（首次写入、后续不重置，D2），reaper 对每个
    job 取「所属主体的时钟」并在两者并存时取更早者（D1/D3，见
    :func:`_abort_reap_clock`）；``abort_requested_hosts`` 缺失的历史 run 仍只按 run
    级 ``at`` 判定（D4，绝不变成无人回收）。回收主体的差异落在
    ``status_reason``（``abort_ack_timeout`` / ``abort_ack_timeout_host``，D6）。

    返回 (aborted_count, broadcast_items) — 每项 dict:
        {type, job_id, plan_run_id, status, plan_run_terminal}
    """
    now = datetime.now(timezone.utc)
    grace_deadline = now - timedelta(seconds=_ABORT_REAPER_GRACE_SECONDS)

    # PG JSONB path extraction with timestamptz cast:
    #   run_context -> 'abort_requested' ->> 'at' → text
    #   ... ::timestamptz → native PG comparison against grace_deadline
    # ADR-0043 D1：候选面还要覆盖 host 主体的时钟（路径里按 job.host_id 取值）：
    #   run_context -> 'abort_requested_hosts' -> <job.host_id> ->> 'at'
    abort_at_text = PlanRun.run_context['abort_requested']['at'].astext
    host_abort_at_text = PlanRun.run_context[
        'abort_requested_hosts'
    ][JobInstance.host_id]['at'].astext
    try:
        rows = (await db.execute(
            select(JobInstance, PlanRun)
            .join(PlanRun, PlanRun.id == JobInstance.plan_run_id)
            .where(
                JobInstance.status == JobStatus.RUNNING.value,
                # OR = 必要不充分条件：任一主体的时钟已过 grace 才可能是候选，
                # 精确判据（按主体取时钟、并存取更早者）在下方 Python 侧统一做。
                or_(
                    and_(
                        abort_at_text.isnot(None),
                        abort_at_text.cast(TIMESTAMP(timezone=True))
                        < grace_deadline,
                    ),
                    and_(
                        host_abort_at_text.isnot(None),
                        host_abort_at_text.cast(TIMESTAMP(timezone=True))
                        < grace_deadline,
                    ),
                ),
            )
        )).all()
    except (sqlalchemy.exc.DataError, sqlalchemy.exc.DBAPIError):
        logger.warning(
            "abort_reaper_timestamptz_cast_failed, fallback to python datetime compare"
        )
        # Rollback the failed transaction so the fallback query can execute.
        # Without this, PostgreSQL raises InFailedSQLTransactionError for any
        # subsequent statement in the same transaction.
        await db.rollback()
        # #782：不在 SQL 里比时间。ISO **文本**比较在形态混用时给出错误顺序——
        # 非零偏移（`+08:00`）、`Z` 与 `+00:00` 混用、小数秒有无都会改变字典序，
        # 可能与真实时间相反（例：`…T19:59:59+08:00` 早于 `…T12:00:00+00:00`，
        # 文本比较却判为不早），既可能漏回收也可能误回收。改为取回候选后在
        # Python 侧解析比较；候选面被 RUNNING + abort_requested 双重限定，行数有界。
        candidates = (await db.execute(
            select(JobInstance, PlanRun, abort_at_text, host_abort_at_text)
            .join(PlanRun, PlanRun.id == JobInstance.plan_run_id)
            .where(
                JobInstance.status == JobStatus.RUNNING.value,
                or_(
                    abort_at_text.isnot(None),
                    host_abort_at_text.isnot(None),
                ),
            )
            # 锁序（#2974）：下面逐个候选项在 `_abort_reaper_recheck_job` 里取 job 行锁，
            # 而 `begin_nested()` 是 SAVEPOINT、不释放 PG 行锁 ⇒ 一个 tick 在提交前持有
            # **整批** job 行锁，取锁顺序 = 本结果集顺序。对侧 `agent_lease_extend` /
            # `agent_coordinator_heartbeat` 都按 job id 升序取，故这里钉 id 全序
            # （Python 侧过滤保序，消费点另有一次显式就地重排兜底）。
            .order_by(JobInstance.id)
        )).all()
        rows = [
            (job, plan_run)
            for job, plan_run, raw_run_at, raw_host_at in candidates
            if (
                _abort_at_expired(raw_run_at, grace_deadline)
                or _abort_at_expired(raw_host_at, grace_deadline)
            )
        ]

    # ADR-0043 D1/D3：按被回收 job 的**请求主体**取时钟（并存取更早者）后再判过期。
    # 覆盖语义并入 `_abort_reap_clock`：run 主体看 `requested_job_ids` 名单（#2050），
    # host 主体看该 host 的时钟（含 abort 之后才被 claim 的 job，D3）。无有效时钟
    # （历史 run_context / 异常形态）→ 不回收（宁漏勿杀，#782 同旨）。
    # B3 / #4206 v1.1：候选预筛即评估统一护盾（与最终行锁复读同一入口）。
    reap_rows: list[tuple[JobInstance, PlanRun, str, datetime]] = []
    for job, plan_run in rows:
        at, subject = _abort_reap_clock(plan_run, job.id, job.host_id)
        if at is None or at >= grace_deadline:
            continue
        has_guard = (
            getattr(job, "finishing_guard", None) is not None
            or job.disarm_guard is not None
        )
        if has_guard:
            still_guarded = await db.run_sync(
                lambda sync_db, j=job: job_guard_deadline(
                    sync_db, j, now, read_only=True,
                ) is not None
            )
            if still_guarded:
                continue
        elif at is not None and _disarm_grace_defers_reap(job, at, now):
            continue
        reap_rows.append((job, plan_run, subject or "run", at))

    # 锁序（#2974）：本列表逐个在 `_abort_reaper_recheck_job` 里取 job 行锁，而
    # `begin_nested()` 是 SAVEPOINT、不释放 PG 行锁 ⇒ 一个 tick 在提交前持有整批
    # job 行锁，取锁顺序 = 本列表顺序。上面查询已 `order_by(JobInstance.id)`、
    # Python 侧过滤保序；这里再显式就地重排一次：把「本列表是全序集合」写在消费点，
    # 免得日后有人换了来源（对侧 agent_lease_extend / agent_coordinator_heartbeat
    # 都按 job id 升序取）。
    reap_rows.sort(key=lambda item: item[0].id)

    unknown_count = 0
    broadcast_items: list[dict] = []

    for candidate, _pr, subject, abort_at in reap_rows:
        try:
            async with db.begin_nested():
                changed, item = await _abort_reaper_recheck_job(
                    db, candidate.id, now,
                    # ADR-0043 D6：状态原因需能区分回收主体，不得混为一类
                    reason=(
                        "abort_ack_timeout_host" if subject == "host"
                        else "abort_ack_timeout"
                    ),
                    abort_at=abort_at,
                )
                if not changed:
                    continue

                unknown_count += 1
                broadcast_items.append(item)

                logger.warning(
                    "abort_reaper job=%d plan_run=%d subject=%s -> UNKNOWN (lease retained)",
                    candidate.id, candidate.plan_run_id, subject,
                )
        except Exception:
            logger.exception(
                "abort_reaper_failed job=%d plan_run=%d",
                candidate.id, candidate.plan_run_id,
            )

    return unknown_count, broadcast_items


# ═══════════════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════════════

# Phase 6d: _fallback_release_lease removed — release_lease is now a single
# UPDATE without projection writes, so no fallback path is needed.


# ═══════════════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════════════

_reconcile_lock = asyncio.Lock()


# #2531：UNKNOWN 积压的分桶口径（gauge 标签基数恒定 = 3）。
_UNKNOWN_BACKLOG_STATES = ("grace_expired", "within_grace", "missing_ended_at")


async def _record_unknown_backlog() -> dict[str, int]:
    """写 UNKNOWN 积压读数（gauge + 日志），返回各桶计数。

    为什么单独一条只读查询、而不是复用四条检查的返回值：收口速率改成离散的
    「一轮最多 ``RECONCILER_DRAIN_BATCH`` 台」之后，「还剩多少台卡在 UNKNOWN」
    不再能从增量计数器（`reconciler_actions`）推出来。分三桶是因为三桶的运维
    含义不同：

    - ``grace_expired``：已过宽限、**等着被解锁**的台数——除以上限就是还要几轮；
    - ``within_grace``：还在宽限期内（正常待收口，不是积压）；
    - ``missing_ended_at``：``ended_at`` 为空的 UNKNOWN——两条回收路径的判据都要
      ``ended_at``（``_reconcile_expired_leases`` 的 grace 判据、
      ``_reconcile_stale_unknown_jobs`` 的扫描条件），所以这一桶**永远不会自己
      变好**。它必须与 ``grace_expired`` 一起出现：只报前者会把「写坏了时钟的
      死行」计成「还在宽限期」，读数直接失真。
    """
    counts = dict.fromkeys(_UNKNOWN_BACKLOG_STATES, 0)
    try:
        now = datetime.now(timezone.utc)
        grace_deadline = now - timedelta(seconds=_UNKNOWN_GRACE_SECONDS)
        bucket = case(
            (JobInstance.ended_at.is_(None), "missing_ended_at"),
            (JobInstance.ended_at < grace_deadline, "grace_expired"),
            else_="within_grace",
        ).label("bucket")
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(bucket, func.count())
                .where(JobInstance.status == JobStatus.UNKNOWN.value)
                .group_by(bucket)
            )).all()
        for name, value in rows:
            if name in counts:
                counts[str(name)] = int(value)
        for name in _UNKNOWN_BACKLOG_STATES:
            reconciler_unknown_backlog.labels(state=name).set(counts[name])

        interval = get_scheduler_settings().reconciler_interval_seconds
        drain_batch = get_scheduler_settings().reconciler_drain_batch
        expired = counts["grace_expired"]
        # 上界估算：只算「现在开始排空」需要的轮数 × 周期，不含宽限期本身，
        # 也不含链式派发/锁等待的抖动——运维口径是「至少还要这么久」，
        # 不是承诺值，日志里按 ``eta_min`` 明说。
        ticks = -(-expired // drain_batch) if expired else 0
        # #2554：自续开着时「还要等多少拍」不再是余量的主导项——余量会在**同一次
        # 持锁**里继续排空，只有撞到墙钟预算才回到「等下一拍」。所以这个数在
        # ``eta_basis=selfcontinue`` 下只是「纯等 tick」的悲观上界，真实进度看
        # ``reconciler_drain_selfcontinued remaining=/elapsed_ms=``；口径不标注就会
        # 把「已经快好了」读成「还要 12.5 分钟」。
        budget = get_scheduler_settings().reconciler_drain_max_seconds
        level = logger.warning if (expired or counts["missing_ended_at"]) else logger.info
        level(
            "reconciler_unknown_backlog grace_expired=%d within_grace=%d "
            "missing_ended_at=%d drain_batch=%d interval_seconds=%d "
            "eta_min_seconds=%d eta_basis=%s drain_max_seconds=%s",
            expired, counts["within_grace"], counts["missing_ended_at"],
            drain_batch, interval, ticks * interval,
            "selfcontinue" if budget > 0 else "tick_only", budget,
        )
    except Exception:
        # 读数是旁路：不得让一次统计查询的失败把对账 tick 变成 error。
        logger.debug("reconciler_unknown_backlog_failed", exc_info=True)
    return counts


async def _drain_remaining_rounds(first_remaining: int) -> int:
    """#2554：一次持锁内把工作做完——返回**自续**轮数（不含调用方刚跑的那轮）。

    为什么需要它：`RECONCILER_DRAIN_BATCH`（#2548）是**事务边界的保护**，不是速率
    目标；有了上限之后，「一轮最多解 20 台」仍然要**等下一个 IntervalTrigger** 才
    解下一批。实测每台排空 ≈8–9ms 且线性 ⇒ 1000 台 = 50 tick × 15s ≈ 12.5 分钟，
    而真正干活只有 ≈9 秒（占空比 <1%）。本函数把那 9 秒的活收进同一次持锁：
    只要还有「已过宽限、正等着被解锁」的积压（`grace_expired`，与运维读数是同一个
    事实），就立刻再来一轮。

    三个出口，缺一不可：

    1. **排空**（`grace_expired == 0`）；
    2. **墙钟预算** `RECONCILER_DRAIN_MAX_SECONDS`（默认 5s = 周期的 1/3；**0 关闭自续**）
       ——预算到即停，余量交回正常节奏的下一个 tick，不承诺一次清干净；
    3. **无进展**（本轮 `grace_expired` 没比上轮小）——毒行/锁竞争型停滞必须**立刻**
       退出，否则一条不可回收的行会把每 tick 的 5s 预算烧满（33% 占空比空转），
       把「看不见进展」变成「看不见但很努力地不进展」。

    与 `#1172`/`#2548` 的关系：自续只是在「一候选一事务边界」**之上**加循环，
    每轮仍是完整的 `_reconcile_checks()`（四条检查各一个事务），不得退回尾部统一
    终态化——`test_reconciler_phase2_commits_each_candidate_independently` 仍必须绿。
    """
    budget = get_scheduler_settings().reconciler_drain_max_seconds
    if first_remaining <= 0 or budget <= 0:
        return 0

    started = time.monotonic()
    rounds = 0
    prev = first_remaining
    while True:
        elapsed = time.monotonic() - started
        if elapsed >= budget:
            logger.warning(
                "reconciler_drain_budget_exhausted remaining=%d rounds=%d "
                "budget_seconds=%s elapsed_ms=%d",
                prev, rounds, budget, int(elapsed * 1000),
            )
            break
        await _reconcile_checks()
        rounds += 1
        # 每轮都刷新 gauge：运维看到的必须是「现在的剩余」，不是本轮开始时的快照。
        counts = await _record_unknown_backlog()
        remaining = counts["grace_expired"]
        logger.info(
            "reconciler_drain_selfcontinued rounds=%d remaining=%d elapsed_ms=%d",
            rounds, remaining, int((time.monotonic() - started) * 1000),
        )
        if remaining <= 0:
            break
        if remaining >= prev:
            logger.warning(
                "reconciler_drain_no_progress remaining=%d rounds=%d "
                "——余量交回下一个 tick，不自续空转",
                remaining, rounds,
            )
            break
        prev = remaining
    return rounds


async def device_lease_reconcile_once() -> None:
    """Run all reconciler checks in a fixed order.

    Each check runs in its own transaction: commit on success, rollback on
    failure.  One check failing does not block the next.

    Guarded by an asyncio.Lock to prevent concurrent execution when a prior
    cycle runs longer than the APScheduler interval.  Expiry backlog is drained
    in further rounds **inside the same lock hold**, bounded by
    ``RECONCILER_DRAIN_MAX_SECONDS`` (#2554).
    """
    if _reconcile_lock.locked():
        logger.warning("reconciler_skip_previous_still_running")
        _record_check("concurrent_skip", "skipped", None)
        return

    async with _reconcile_lock:
        await _reconcile_checks()
        # 四条检查各自的事务都已收尾，此时的积压才是「下一轮要面对什么」。
        backlog = await _record_unknown_backlog()
        # #2554: 自续发生在**同一次持锁之内**，不是再起一个 job——互斥语义与
        # 「上一轮没跑完就跳过」的背压原样保留。
        # #4749: 冷静期内暂缓判死，积压计数不会收敛，跳过无效自续重试。
        if should_defer_liveness_check(_LIVENESS_DISRUPTION_GRACE_SECONDS)[0]:
            logger.info("reconciler_drain_skipped_liveness_grace")
        else:
            await _drain_remaining_rounds(backlog["grace_expired"])


async def _reconcile_checks() -> None:
    from backend.realtime.socketio_server import (
        broadcast_plan_run_status,
        broadcast_run_job_update,
    )

    # has_broadcast=False 的三条路径终态化 PlanRun 时不广播 plan_run_status：
    # 有意取舍——权威（plan_run.status）不失真，页面靠前端 10s/30s 轮询兜底收敛
    # （成文见 docs/design/06-realtime-and-background.md §3「回收路径的页面收敛」）。
    # 补广播属行为变更，需单独评审，勿顺手改 True。
    checks: list[tuple[str, callable, bool]] = [
        ("aborted_running_jobs", _reconcile_aborted_running_jobs, True),  # P1: 优先级最高
        ("unconfirmed_claims", _reconcile_unconfirmed_claims, False),
        ("expired_leases", _reconcile_expired_leases, False),
        ("stale_unknown", _reconcile_stale_unknown_jobs, False),
        ("terminal_job_active_lease", _reconcile_terminal_job_active_leases, False),
    ]

    for label, check_fn, has_broadcast in checks:
        async with AsyncSessionLocal() as db:
            try:
                result = await check_fn(db)
                await db.commit()
                _record_check(label, "success", result)

                # P1 reaper: commit 后 broadcast
                if has_broadcast and result is not None:
                    _aborted_count, broadcast_items = result
                    for item in broadcast_items:
                        await broadcast_run_job_update(
                            item["plan_run_id"],
                            item["job_id"],
                            item["status"],
                        )
                        if item.get("plan_run_terminal"):
                            pr = await db.get(PlanRun, item["plan_run_id"])
                            if pr is not None:
                                await broadcast_plan_run_status(
                                    pr.id, pr.status,
                                )
            except Exception:
                await db.rollback()
                logger.exception("reconciler_check_failed check=%s", label)
                _record_check(label, "error", None)


def _record_check(label: str, outcome: str, result) -> None:
    """Record reconciler metrics for a single check."""
    try:
        reconciler_runs.labels(check=label, outcome=outcome).inc()

        if label == "aborted_running_jobs" and result is not None:
            unknown_count, _broadcast_items = result
            if unknown_count:
                reconciler_actions.labels(
                    action="to_unknown", reason="abort_ack_timeout",
                ).inc(unknown_count)
        elif label == "expired_leases" and result is not None:
            unknown, failed, terminal = result
            if unknown:
                reconciler_actions.labels(action="to_unknown", reason="lease_expired").inc(unknown)
            if failed:
                reconciler_actions.labels(action="to_failed", reason="unknown_grace_timeout").inc(failed)
            if terminal:
                reconciler_actions.labels(
                    action="release_lease", reason="terminal_job_active_lease"
                ).inc(terminal)
        elif label == "terminal_job_active_lease" and result:
            reconciler_actions.labels(
                action="release_lease", reason="terminal_job_active_lease"
            ).inc(result)
    except Exception:
        logger.debug("reconciler_metrics_failed", exc_info=True)
