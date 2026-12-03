"""Plan chain trigger — ADR-0020.

When a PlanRun reaches a terminal state (SUCCESS, PARTIAL_SUCCESS),
automatically dispatch the next Plan in the chain.

Idempotency: atomically persists ``next_plan_triggered=true`` before dispatch.
The ``uniq_plan_run_chain_child`` partial unique index provides a second
layer of protection.

On dispatch failure the trigger flag is rolled back so a later aggregator
pass can retry, and ``result_summary.chain_dispatch_failed`` records the error.

Callers that share a session with uncommitted parent terminalization must
commit those parent facts before invoking this module (#986 /
``job_terminalization`` post-aggregation commit). A prepare failure still
issues ``session.rollback()``; that must not undo Job/PlanRun terminal writes.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from backend.core.job_timeout_config import HOST_HEARTBEAT_TIMEOUT_SECONDS
from backend.core.metrics import (
    plan_chain_settle_outcome_total,
    plan_chain_visibility_gap_total,
)
from backend.core.settings.scheduler import get_scheduler_settings
from backend.models.device_lease import DeviceLease
from backend.models.enums import (
    FallbackDeviceScope,
    JobStatus,
    PlanRunChainRole,
)
from backend.models.host import Device
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.plan_dispatcher_sync import (
    initial_dispatch_state,
    prepare_plan_run,
)

logger = logging.getLogger(__name__)

#: ADR-0048：聚合器不再产出 PARTIAL_SUCCESS（新链恒由 SUCCESS 续跑）；
#: 保留该值仅为存量兼容——历史 PARTIAL 终态 run 的续链判定（reconciler 同口径）。
TRIGGERABLE_TERMINAL_STATUSES = {"SUCCESS", "PARTIAL_SUCCESS"}

#: #3066 A半：缺失段遍历深度帽。与读路径 ``plan_run_chain.MAX_CHAIN_DEPTH``
#: 同源同值（双向防环）；不从读路径/routes 反向 import，镜像约定见其头注。
_GAP_TRAVERSAL_MAX_DEPTH = 20

_CHAIN_ROLE_SEQUENCE = PlanRunChainRole.SEQUENCE.value
_CHAIN_ROLE_FALLBACK = PlanRunChainRole.FALLBACK.value


def _is_manual_abort(plan_run: PlanRun) -> bool:
    """ADR-0070 D4.2：人工中止不得续 sequence / fallback。

    判据对齐 ADR-0048：``abort_requested`` 在 ``run_context``，或
    ``aborted_job_count > 0``（聚合后落 ``FAILED``）。
    """
    if int(getattr(plan_run, "aborted_job_count", 0) or 0) > 0:
        return True
    ctx = getattr(plan_run, "run_context", None)
    return isinstance(ctx, dict) and "abort_requested" in ctx


def _chain_missing_segments(db: Session, plan_run: PlanRun) -> int:
    """Count downstream plan-chain segments not yet materialized as PlanRuns.

    #3066 A半：期望段数（从当前 run 的 plan 沿 ``next_plan_id`` 数剩余环，
    快照优先、live Plan 兜底，与触发路径同源）减去本链已落库的后续 run 数
    （同 root、chain_index 更大、``chain_role=sequence``）。子段已建但更深层
    缺口仍在时同样计数。只读。ADR-0070 D2：catchup/fallback/manual_attach
    不得计入线性链已落库段。
    """
    expected_after = 0
    cursor_id = _resolve_next_plan_id_sync(plan_run, db)
    seen: set[int] = set()
    while cursor_id is not None and expected_after < _GAP_TRAVERSAL_MAX_DEPTH:
        if cursor_id in seen:
            break
        seen.add(cursor_id)
        expected_after += 1
        cursor = db.get(Plan, cursor_id)
        cursor_id = cursor.next_plan_id if cursor is not None else None
    if expected_after == 0:
        return 0
    created_after = db.execute(
        select(func.count(PlanRun.id)).where(
            PlanRun.root_plan_run_id == (plan_run.root_plan_run_id or plan_run.id),
            PlanRun.chain_index > (plan_run.chain_index or 0),
            PlanRun.chain_role == _CHAIN_ROLE_SEQUENCE,
        )
    ).scalar() or 0
    return max(0, expected_after - int(created_after))


def _mark_chain_gap_signaled(plan_run: PlanRun, *, missing: int, reason: str) -> bool:
    """Set the once-per-parent dedup marker; True when this is the first fire.

    标记随调用方既有提交落库（announce 随终态事务、rollback helper 随自愈
    commit、no-devices 路径由触发函数显式 commit），不自行开事务。
    """
    ctx = dict(plan_run.run_context or {})
    if ctx.get("chain_visibility_gap_signaled"):
        return False
    ctx["chain_visibility_gap_signaled"] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "missing_segments": int(missing),
    }
    plan_run.run_context = ctx
    if hasattr(plan_run, "_sa_instance_state"):
        flag_modified(plan_run, "run_context")
    return True


def _fire_chain_gap_signal(plan_run: PlanRun, *, missing: int, reason: str) -> None:
    """Emit the chain visibility signal (#3066 A半)：counter+日志+链级事件。

    只观测、不改续链语义（ADR-0048 v1.1 中止即断链）；Prometheus 侧
    increase(stability_plan_chain_visibility_gap_total)>0 即告警锚。
    """
    plan_chain_visibility_gap_total.labels(reason=reason).inc()
    root_id = plan_run.root_plan_run_id or plan_run.id
    logger.warning(
        "plan_chain_visibility_gap parent=%d root=%s chain_index=%s reason=%s "
        "missing_segments=%d — 链停在当前段且下游段未创建（续链语义不变，仅补可见性）",
        plan_run.id, root_id, plan_run.chain_index, reason, missing,
    )
    try:
        from backend.services.notification_service import dispatch_notification_async

        dispatch_notification_async("CHAIN_INCOMPLETE", {
            "run_id": int(plan_run.id),
            "plan_id": int(getattr(plan_run, "plan_id", 0) or 0),
            "task_name": f"plan-run-{plan_run.id}",
            "task_type": "plan",
            "root_plan_run_id": int(root_id),
            "chain_index": int(plan_run.chain_index or 0),
            "reason": reason,
            "missing_segments": int(missing),
            "error_message": (
                f"PlanRun {plan_run.id} 链停在 chain_index={plan_run.chain_index or 0}，"
                f"下游缺 {missing} 段（reason={reason}）"
            ),
        })
    except Exception:
        logger.exception(
            "plan_chain_gap_notification_failed plan_run=%s", plan_run.id,
        )


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)



def _settle_wait_left(parent: PlanRun, now: datetime) -> float:
    """#2755：链触发的最小稳定窗剩余秒数（<=0 表示可触发）。

    父 run `ended_at` 缺失按 0（无法度量等待，不阻断——历史行为）。窗锚定在
    ``parent.ended_at`` 上，因此**与调用路径无关**：即时路径与补偿路径（reconciler /
    post-completion / recycler）都过同一道窗——补偿路径若不吃窗，60s tick 会把窗内
    的 parent 立刻发出，窗就只剩一个 tick 的宽度（#2755 评审发现）。过了窗的
    老 parent 窗口已自然耗尽，补偿语义零损失。
    """
    settle = get_scheduler_settings().chain_trigger_settle_seconds
    if settle <= 0 or parent.ended_at is None:
        return 0.0
    return settle - (now - _aware_utc(parent.ended_at)).total_seconds()


def _settle_ready_gate_enabled() -> bool:
    """#3082：就绪提前放行门控开关。getattr 缺省 True 同时兜住测试里
    monkeypatch 成 SimpleNamespace 的场景——字段缺失按开启处理，
    不让就绪判据因 settings 桩件陈旧而被静默关掉。"""
    return bool(getattr(
        get_scheduler_settings(), "chain_trigger_settle_ready_gate_enabled", True,
    ))


def _settle_ready_decision(
    rows: Sequence[tuple[Any, Any, Any, Any]],
    *,
    now: datetime,
    active_lease_ids: set[int],
) -> bool:
    """#3082：settle 窗内「设备就绪」提前放行判据（纯函数，sync/async 共用）。

    口径（偏保守，任一不满足即继续等窗）：
    - 子段候选集非空且**无排除设备**——BUSY/ERROR/过期 OFFLINE 的排除态
      本身就是 teardown 冲击未落回的信号；
    - 候选设备当前 ``device.status`` **全部** ONLINE——job COMPLETED 但仍 BUSY
      （#2648 的收尾过渡态）或心跳窗内瞬时 OFFLINE 都不算就绪；
    - 候选设备上无 ACTIVE 租约——被其它 run/维护占用同样不算空闲。

    无候选行（父段无 job）→ False：不借就绪路径提前进入 no_devices 语义，
    窗过后再按现行行为处理。
    """
    if not rows:
        return False
    device_ids, excluded = _select_chain_devices(rows, now=now)
    if not device_ids or excluded:
        return False
    status_by_id = {
        int(d): str(st or "") for d, _job_status, st, _last_seen, _retired_at in rows
    }
    if any(status_by_id[d] != "ONLINE" for d in device_ids):
        return False
    return not (active_lease_ids & set(device_ids))


def _chain_settle_ready_sync(db: Session, parent_id: int, now: datetime) -> bool:
    """窗内就绪探测：父段 job×设备状态 + ACTIVE 租约，两次索引查询。"""
    rows = db.execute(
        select(
            JobInstance.device_id,
            JobInstance.status,
            Device.status,
            Device.last_seen,
            # ADR-0057 D4 第 3 面（#2962 B）：退役事实参与链选排除
            Device.retired_at,
        )
        .join(Device, Device.id == JobInstance.device_id)
        .where(JobInstance.plan_run_id == parent_id)
    ).all()
    if not rows:
        return False
    lease_ids = db.execute(
        select(DeviceLease.device_id)
        .where(
            DeviceLease.device_id.in_({int(r[0]) for r in rows}),
            DeviceLease.status == "ACTIVE",
        )
    ).scalars().all()
    return _settle_ready_decision(
        rows, now=now, active_lease_ids={int(x) for x in lease_ids},
    )


async def _chain_settle_ready_async(
    db: AsyncSession, parent_id: int, now: datetime
) -> bool:
    """#3082：async 路径同判据（即时触发路径与 sync 补偿路径对称）。"""
    rows = (await db.execute(
        select(
            JobInstance.device_id,
            JobInstance.status,
            Device.status,
            Device.last_seen,
            # ADR-0057 D4 第 3 面（#2962 B）：退役事实参与链选排除
            Device.retired_at,
        )
        .join(Device, Device.id == JobInstance.device_id)
        .where(JobInstance.plan_run_id == parent_id)
    )).all()
    if not rows:
        return False
    lease_ids = (await db.execute(
        select(DeviceLease.device_id)
        .where(
            DeviceLease.device_id.in_({int(r[0]) for r in rows}),
            DeviceLease.status == "ACTIVE",
        )
    )).scalars().all()
    return _settle_ready_decision(
        rows, now=now, active_lease_ids={int(x) for x in lease_ids},
    )


def _select_chain_devices(
    rows: Sequence[tuple[Any, Any, Any, Any]],
    *,
    now: datetime | None = None,
    grace_seconds: int | None = None,
) -> tuple[list[int], list[dict[str, Any]]]:
    """#2648 / #1822 / #1686：链下一段设备筛选。

    判定主依据是**父段 JobInstance 终态**，而非触发瞬间的 device.status：

    - 设备**已退役**（ADR-0057 D4 第 3 面，#2962 B）→ 一律排除并记
      `device_retired`——退役是人工确认的终态，与父段 job 是否 COMPLETED 无关
      （`retired_at` 优先于其余判定，避免已退役设备借 COMPLETED 无条件路径混回链）；
    - 父段 job ``COMPLETED`` → **无条件入列**。#2648 根因：链触发在父 run
      终态化后数秒即执行，teardown 后 device BUSY→ONLINE 的状态回写滞后于
      job 终态，按瞬时 status 排除 BUSY 会把健康设备永久踢出链且不可回补。
      设备可用性由准入层终检负责（DEVICE_BUSY 重试/收缩），不在这里预判。
    - 父段 job 非 ``COMPLETED``（FAILED/ABORTED 等）→ 沿用 #1822 状态规则：
      ``ONLINE`` / 心跳窗口内瞬时 ``OFFLINE`` 入列；``BUSY`` / ``ERROR`` /
      过期 ``OFFLINE`` 排除并记入 ``chain_excluded_devices``。

    ``#1686`` 根因是准入泵对真离线设备长时间阻塞；宽限只覆盖心跳窗口内的
    瞬时 OFFLINE。#2648 后 BUSY 不再是排除理由（job 已 COMPLETED 的设备
    BUSY 只是 teardown 收尾的过渡态），仅 FAILED job 且 BUSY 的设备仍排除。
    """
    grace = (
        HOST_HEARTBEAT_TIMEOUT_SECONDS
        if grace_seconds is None
        else max(0, int(grace_seconds))
    )
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=grace)
    device_ids: list[int] = []
    excluded: list[dict[str, Any]] = []
    for device_id, job_status, status, last_seen, retired_at in rows:
        st = str(status or "")
        if retired_at is not None:
            entry: dict[str, Any] = {
                "device_id": int(device_id),
                "status": st,
                "job_status": str(job_status or ""),
                "reason": "device_retired",
            }
            if isinstance(last_seen, datetime):
                entry["last_seen"] = _aware_utc(last_seen).isoformat()
            excluded.append(entry)
            continue
        if str(job_status or "") == "COMPLETED":
            device_ids.append(int(device_id))
            continue
        if st == "ONLINE":
            device_ids.append(int(device_id))
            continue
        seen = _aware_utc(last_seen if isinstance(last_seen, datetime) else None)
        if st == "OFFLINE" and seen is not None and seen >= cutoff:
            device_ids.append(int(device_id))
            continue
        entry: dict[str, Any] = {
            "device_id": int(device_id),
            "status": st,
            "job_status": str(job_status or ""),
        }
        if seen is not None:
            entry["last_seen"] = seen.isoformat()
        if st == "OFFLINE":
            entry["reason"] = "offline_stale" if seen is not None else "offline_no_last_seen"
        excluded.append(entry)
    return device_ids, excluded


def _plan_field_from_snapshot(
    plan_run: PlanRun, field: str,
) -> Any | object:
    """Return a plan snapshot field, or ``_SNAPSHOT_MISS`` if absent."""
    snapshot = plan_run.plan_snapshot or {}
    if isinstance(snapshot, dict):
        plan_data = snapshot.get("plan") or {}
        if isinstance(plan_data, dict) and field in plan_data:
            return plan_data.get(field)
    return _SNAPSHOT_MISS


def _next_plan_id_from_snapshot(plan_run: PlanRun) -> int | None | object:
    """Return next_plan_id from snapshot, or _SNAPSHOT_MISS if absent."""
    return _plan_field_from_snapshot(plan_run, "next_plan_id")


_SNAPSHOT_MISS = object()


def _resolve_next_plan_id_sync(plan_run: PlanRun, db: Session) -> int | None:
    """Read next_plan_id from snapshot; fall back to live Plan for legacy runs."""
    from_snapshot = _next_plan_id_from_snapshot(plan_run)
    if from_snapshot is not _SNAPSHOT_MISS:
        return from_snapshot  # type: ignore[return-value]
    if plan_run.plan_id is not None:
        plan = db.get(Plan, plan_run.plan_id)
        if plan is not None:
            return plan.next_plan_id
    return None


async def _resolve_next_plan_id_async(
    plan_run: PlanRun,
    db: AsyncSession,
) -> int | None:
    from_snapshot = _next_plan_id_from_snapshot(plan_run)
    if from_snapshot is not _SNAPSHOT_MISS:
        return from_snapshot  # type: ignore[return-value]
    if plan_run.plan_id is not None:
        plan = await db.get(Plan, plan_run.plan_id)
        if plan is not None:
            return plan.next_plan_id
    return None


def _resolve_on_fail_plan_id_sync(plan_run: PlanRun, db: Session) -> int | None:
    """Read on_fail_plan_id from snapshot; fall back to live Plan for legacy runs."""
    from_snapshot = _plan_field_from_snapshot(plan_run, "on_fail_plan_id")
    if from_snapshot is not _SNAPSHOT_MISS:
        return from_snapshot  # type: ignore[return-value]
    if plan_run.plan_id is not None:
        plan = db.get(Plan, plan_run.plan_id)
        if plan is not None:
            return plan.on_fail_plan_id
    return None


async def _resolve_on_fail_plan_id_async(
    plan_run: PlanRun,
    db: AsyncSession,
) -> int | None:
    from_snapshot = _plan_field_from_snapshot(plan_run, "on_fail_plan_id")
    if from_snapshot is not _SNAPSHOT_MISS:
        return from_snapshot  # type: ignore[return-value]
    if plan_run.plan_id is not None:
        plan = await db.get(Plan, plan_run.plan_id)
        if plan is not None:
            return plan.on_fail_plan_id
    return None


def _resolve_fallback_device_scope_sync(
    plan_run: PlanRun, db: Session,
) -> str:
    """Snapshot-first fallback_device_scope；缺省 ``failed_only``（ADR-0070）。"""
    from_snapshot = _plan_field_from_snapshot(plan_run, "fallback_device_scope")
    if from_snapshot is not _SNAPSHOT_MISS and from_snapshot:
        return str(from_snapshot)
    if plan_run.plan_id is not None:
        plan = db.get(Plan, plan_run.plan_id)
        if plan is not None and plan.fallback_device_scope:
            return str(plan.fallback_device_scope)
    return FallbackDeviceScope.FAILED_ONLY.value


async def _resolve_fallback_device_scope_async(
    plan_run: PlanRun, db: AsyncSession,
) -> str:
    from_snapshot = _plan_field_from_snapshot(plan_run, "fallback_device_scope")
    if from_snapshot is not _SNAPSHOT_MISS and from_snapshot:
        return str(from_snapshot)
    if plan_run.plan_id is not None:
        plan = await db.get(Plan, plan_run.plan_id)
        if plan is not None and plan.fallback_device_scope:
            return str(plan.fallback_device_scope)
    return FallbackDeviceScope.FAILED_ONLY.value


def _filter_rows_by_device_scope(
    rows: Sequence[tuple[Any, Any, Any, Any, Any]],
    scope: str,
) -> Sequence[tuple[Any, Any, Any, Any, Any]]:
    """按 ``fallback_device_scope`` 过滤父段 job×设备行。"""
    if scope == FallbackDeviceScope.ALL.value:
        return rows
    if scope == FallbackDeviceScope.SUCCEEDED_ONLY.value:
        return tuple(
            r for r in rows if str(r[1] or "") == JobStatus.COMPLETED.value
        )
    # default / failed_only：设备失败（不含 ABORTED——人工中止路径不进 fallback）
    return tuple(r for r in rows if str(r[1] or "") == JobStatus.FAILED.value)


def _record_chain_dispatch_failure(
    plan_run: PlanRun,
    error: Exception | str,
    *,
    child_already_created: bool,
    flag_attr: str = "next_plan_triggered",
    summary_key: str = "chain_dispatch_failed",
) -> None:
    """Persist failure metadata; only reset flag when child PlanRun wasn't created.

    Why: ADR-0021 dispatch gate ``prepare_plan_run`` writes the child PlanRun
    row BEFORE gate verification. If the gate then fails, the child row stays
    (as FAILED, for audit). Resetting ``next_plan_triggered=False`` would let
    the aggregator retry, but the retry's INSERT would collide with
    ``uniq_plan_run_chain_child`` and loop forever. So when a child row exists
    we only write the audit summary — the chain has, in fact, been triggered.
    """
    summary: dict[str, Any] = dict(plan_run.result_summary or {})
    summary[summary_key] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "error": str(error)[:500],
        "child_already_created": child_already_created,
    }
    plan_run.result_summary = summary
    flag_modified(plan_run, "result_summary")
    if not child_already_created:
        setattr(plan_run, flag_attr, False)


async def _rollback_chain_trigger_async(
    db: AsyncSession,
    plan_run_id: int,
    error: Exception | str,
) -> None:
    """#4: rollback 自身 try/except — dispatch_plan 内部 commit 抛错时
    session 可能处于残废态,二次抛会让上层 aggregator 跟着挂。
    """
    try:
        pr = await db.get(PlanRun, plan_run_id)
        if pr is None:
            return
        next_plan_id = await _resolve_next_plan_id_async(pr, db)
        child_exists = False
        if next_plan_id is not None:
            existing = (await db.execute(
                select(PlanRun.id)
                .where(PlanRun.parent_plan_run_id == plan_run_id)
                .where(PlanRun.plan_id == next_plan_id)
                .where(PlanRun.chain_role == _CHAIN_ROLE_SEQUENCE)
                .limit(1)
            )).first()
            child_exists = existing is not None
        _record_chain_dispatch_failure(pr, error, child_already_created=child_exists)
        gap_missing = 0
        if not child_exists:
            # #3066 A半：子段未落行 = 链确实停在当前段，补可见性信号。
            gap_missing = await db.run_sync(
                lambda sync_db: _chain_missing_segments(sync_db, pr)
            )
            if gap_missing > 0:
                _mark_chain_gap_signaled(
                    pr, missing=gap_missing, reason="dispatch_failed"
                )
        await db.commit()
        if gap_missing > 0:
            _fire_chain_gap_signal(pr, missing=gap_missing, reason="dispatch_failed")
        logger.warning(
            "plan_chain_trigger_rolled_back plan_run=%d child_exists=%s error=%s",
            plan_run_id, child_exists, str(error)[:200],
        )
    except Exception:
        logger.exception(
            "plan_chain_trigger_rollback_failed plan_run=%d", plan_run_id,
        )


def _rollback_chain_trigger_sync(
    db: Session,
    plan_run_id: int,
    error: Exception | str,
) -> None:
    """#4: sync 同样防御 — 见 _rollback_chain_trigger_async 注释。"""
    try:
        pr = db.get(PlanRun, plan_run_id)
        if pr is None:
            return
        next_plan_id = _resolve_next_plan_id_sync(pr, db)
        child_exists = False
        if next_plan_id is not None:
            existing = db.execute(
                select(PlanRun.id)
                .where(PlanRun.parent_plan_run_id == plan_run_id)
                .where(PlanRun.plan_id == next_plan_id)
                .where(PlanRun.chain_role == _CHAIN_ROLE_SEQUENCE)
                .limit(1)
            ).first()
            child_exists = existing is not None
        _record_chain_dispatch_failure(pr, error, child_already_created=child_exists)
        gap_missing = 0
        if not child_exists:
            # #3066 A半：与 async 同判——子段未落行补可见性信号。
            gap_missing = _chain_missing_segments(db, pr)
            if gap_missing > 0:
                _mark_chain_gap_signaled(
                    pr, missing=gap_missing, reason="dispatch_failed"
                )
        db.commit()
        if gap_missing > 0:
            _fire_chain_gap_signal(pr, missing=gap_missing, reason="dispatch_failed")
        logger.warning(
            "plan_chain_trigger_sync_rolled_back plan_run=%d child_exists=%s error=%s",
            plan_run_id, child_exists, str(error)[:200],
        )
    except Exception:
        logger.exception(
            "plan_chain_trigger_sync_rollback_failed plan_run=%d", plan_run_id,
        )


def _rollback_fallback_trigger_sync(
    db: Session,
    plan_run_id: int,
    error: Exception | str,
    on_fail_plan_id: int | None,
) -> None:
    """fallback 派发失败回滚：仅重置 ``fallback_plan_triggered``。"""
    try:
        pr = db.get(PlanRun, plan_run_id)
        if pr is None:
            return
        child_exists = False
        if on_fail_plan_id is not None:
            existing = db.execute(
                select(PlanRun.id)
                .where(PlanRun.parent_plan_run_id == plan_run_id)
                .where(PlanRun.plan_id == on_fail_plan_id)
                .where(PlanRun.chain_role == _CHAIN_ROLE_FALLBACK)
                .limit(1)
            ).first()
            child_exists = existing is not None
        _record_chain_dispatch_failure(
            pr,
            error,
            child_already_created=child_exists,
            flag_attr="fallback_plan_triggered",
            summary_key="fallback_dispatch_failed",
        )
        db.commit()
        logger.warning(
            "plan_fallback_trigger_sync_rolled_back plan_run=%d child_exists=%s error=%s",
            plan_run_id, child_exists, str(error)[:200],
        )
    except Exception:
        logger.exception(
            "plan_fallback_trigger_sync_rollback_failed plan_run=%d", plan_run_id,
        )


async def _rollback_fallback_trigger_async(
    db: AsyncSession,
    plan_run_id: int,
    error: Exception | str,
    on_fail_plan_id: int | None,
) -> None:
    try:
        pr = await db.get(PlanRun, plan_run_id)
        if pr is None:
            return
        child_exists = False
        if on_fail_plan_id is not None:
            existing = (await db.execute(
                select(PlanRun.id)
                .where(PlanRun.parent_plan_run_id == plan_run_id)
                .where(PlanRun.plan_id == on_fail_plan_id)
                .where(PlanRun.chain_role == _CHAIN_ROLE_FALLBACK)
                .limit(1)
            )).first()
            child_exists = existing is not None
        _record_chain_dispatch_failure(
            pr,
            error,
            child_already_created=child_exists,
            flag_attr="fallback_plan_triggered",
            summary_key="fallback_dispatch_failed",
        )
        await db.commit()
        logger.warning(
            "plan_fallback_trigger_rolled_back plan_run=%d child_exists=%s error=%s",
            plan_run_id, child_exists, str(error)[:200],
        )
    except Exception:
        logger.exception(
            "plan_fallback_trigger_rollback_failed plan_run=%d", plan_run_id,
        )


async def trigger_next_plan(
    plan_run: PlanRun,
    db: AsyncSession,
    *,
    respect_settle: bool = False,
    now: datetime | None = None,
) -> PlanRun | None:
    """Create child Run + parent flag atomically; enqueue its gate post-commit.

    #2755：`respect_settle=True` 由即时路径（job 终态副作用）与补偿路径
    （`reconcile_chain_trigger_sync`）传入——窗锚定 `parent.ended_at`，两条路径
    过同一道窗；窗内跳过后由 reconciler 下一 tick 重试，窗过即自然放行。
    """
    parent = (await db.execute(
        select(PlanRun)
        .where(PlanRun.id == plan_run.id)
        .with_for_update(key_share=True)
    )).scalar_one_or_none()
    if parent is None or parent.status not in TRIGGERABLE_TERMINAL_STATUSES:
        return None
    if _is_manual_abort(parent):
        logger.info(
            "plan_chain_trigger_skip_manual_abort parent=%d status=%s",
            parent.id, parent.status,
        )
        return None

    next_plan_id = await _resolve_next_plan_id_async(parent, db)
    if next_plan_id is None:
        return None
    existing = (await db.execute(
        select(PlanRun)
        .where(
            PlanRun.parent_plan_run_id == parent.id,
            PlanRun.plan_id == next_plan_id,
            PlanRun.chain_role == _CHAIN_ROLE_SEQUENCE,
        )
        .limit(1)
    )).scalar_one_or_none()
    if existing is not None:
        if not parent.next_plan_triggered:
            parent.next_plan_triggered = True
            await db.commit()
        return existing
    if parent.next_plan_triggered:
        return None

    if respect_settle:
        now_ts = now or datetime.now(timezone.utc)
        left = _settle_wait_left(parent, now_ts)
        if left > 0:
            # #3082：窗内若就绪条件已满足则提前放行，固定窗退化为上限兜底；
            # 未就绪维持 #2755 语义（睡满窗，由下一 tick 重试）。
            if _settle_ready_gate_enabled() and await _chain_settle_ready_async(
                db, parent.id, now_ts
            ):
                plan_chain_settle_outcome_total.labels(outcome="early_release").inc()
                logger.info(
                    "plan_chain_trigger_settle_early_release parent=%d saved_seconds=%d "
                    "(all chain devices ONLINE and idle; settle acts as upper bound)",
                    parent.id, int(left),
                )
            else:
                plan_chain_settle_outcome_total.labels(outcome="settling_skipped").inc()
                logger.info(
                    "plan_chain_trigger_settling parent=%d left_seconds=%d "
                    "(chain reconciler will fire next tick)",
                    parent.id, int(left),
                )
                return None

    # #2648：以父段 job 终态为主判据（COMPLETED 无条件入列），瞬时 device.status
    # 仅对非 COMPLETED job 兜底——teardown 后 BUSY→ONLINE 回写滞后不再踢出健康设备。
    rows = (await db.execute(
        select(
            JobInstance.device_id,
            JobInstance.status,
            Device.status,
            Device.last_seen,
            # ADR-0057 D4 第 3 面（#2962 B）：退役事实参与链选排除
            Device.retired_at,
        )
        .join(Device, Device.id == JobInstance.device_id)
        .where(JobInstance.plan_run_id == parent.id)
    )).all()
    device_ids, excluded = _select_chain_devices(rows)
    if excluded:
        logger.warning(
            "plan_chain_trigger_excluded_offline plan_run=%d excluded=%d %s",
            parent.id, len(excluded), excluded[:10],
        )
    if not device_ids:
        logger.warning("plan_chain_trigger_no_devices plan_run=%d", parent.id)
        # #3066 A半：健康门筛空 = 链停在本段且下游未创建，补链级可见性信号。
        missing = await db.run_sync(
            lambda sync_db: _chain_missing_segments(sync_db, parent)
        )
        if missing > 0 and _mark_chain_gap_signaled(
            parent, missing=missing, reason="no_healthy_devices"
        ):
            await db.commit()
            _fire_chain_gap_signal(parent, missing=missing, reason="no_healthy_devices")
        return None

    chain_index = (parent.chain_index or 0) + 1
    try:
        child = await db.run_sync(
            lambda sync_db: prepare_plan_run(
                plan_id=next_plan_id,
                device_ids=device_ids,
                triggered_by=parent.triggered_by or "chain",
                db=sync_db,
                run_type="CHAIN",
                run_context={
                    "triggered_from_plan_run_id": parent.id,
                    "dispatch_state": initial_dispatch_state(),
                # #1686：链衔接排除清单（离线/ERROR 设备不进入下一段）
                "chain_excluded_devices": excluded,
                },
                parent_plan_run_id=parent.id,
                root_plan_run_id=parent.root_plan_run_id or parent.id,
                chain_index=chain_index,
                commit=False,
            )
        )
        # ADR-0070 D1.5 / U1 复核 C：链式子 Run 必须显式写入 chain_role。
        child.chain_role = _CHAIN_ROLE_SEQUENCE
        child_id = child.id
        parent.next_plan_triggered = True
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.exception("plan_chain_child_create_failed parent=%d", parent.id)
        await _rollback_chain_trigger_async(db, parent.id, exc)
        return None

    # ADR-0026: child is QUEUED — the admission pump owns admission.
    logger.info(
        "plan_chain_triggered_queued parent=%d child=%d chain_index=%d chain_role=%s",
        parent.id, child_id, chain_index, _CHAIN_ROLE_SEQUENCE,
    )
    return await db.get(PlanRun, child_id)


def trigger_next_plan_sync(
    plan_run: PlanRun,
    db: Session,
    *,
    respect_settle: bool = False,
    now: datetime | None = None,
) -> PlanRun | None:
    """Synchronous atomic child creation + post-commit gate enqueue.

    #2755：`respect_settle=True` 由即时路径（job 终态副作用）与补偿路径
    （`reconcile_chain_trigger_sync`）传入——父 run 终态不足 settle 窗时**跳过
    本轮**（不设 flag、不建 child），reconciler 下一 tick 重试；窗锚定
    `parent.ended_at`，过窗后两条路径都自然放行。
    """
    parent = db.execute(
        select(PlanRun)
        .where(PlanRun.id == plan_run.id)
        .with_for_update(key_share=True)
    ).scalar_one_or_none()
    if parent is None or parent.status not in TRIGGERABLE_TERMINAL_STATUSES:
        return None
    if _is_manual_abort(parent):
        logger.info(
            "plan_chain_trigger_sync_skip_manual_abort parent=%d status=%s",
            parent.id, parent.status,
        )
        return None

    next_plan_id = _resolve_next_plan_id_sync(parent, db)
    if next_plan_id is None:
        return None
    existing = db.execute(
        select(PlanRun)
        .where(
            PlanRun.parent_plan_run_id == parent.id,
            PlanRun.plan_id == next_plan_id,
            PlanRun.chain_role == _CHAIN_ROLE_SEQUENCE,
        )
        .limit(1)
    ).scalar_one_or_none()
    if existing is not None:
        if not parent.next_plan_triggered:
            parent.next_plan_triggered = True
            db.commit()
        return existing
    if parent.next_plan_triggered:
        return None

    if respect_settle:
        now_ts = now or datetime.now(timezone.utc)
        left = _settle_wait_left(parent, now_ts)
        if left > 0:
            # #3082：与 async 路径同判据——窗内就绪即提前放行，未就绪维持 #2755。
            if _settle_ready_gate_enabled() and _chain_settle_ready_sync(
                db, parent.id, now_ts
            ):
                plan_chain_settle_outcome_total.labels(outcome="early_release").inc()
                logger.info(
                    "plan_chain_trigger_settle_early_release parent=%d saved_seconds=%d "
                    "(all chain devices ONLINE and idle; settle acts as upper bound)",
                    parent.id, int(left),
                )
            else:
                plan_chain_settle_outcome_total.labels(outcome="settling_skipped").inc()
                logger.info(
                    "plan_chain_trigger_settling parent=%d left_seconds=%d "
                    "(chain reconciler will fire next tick)",
                    parent.id, int(left),
                )
                return None

    # #2648：同 async 路径——父段 job 终态为主判据
    rows = db.execute(
        select(
            JobInstance.device_id,
            JobInstance.status,
            Device.status,
            Device.last_seen,
            # ADR-0057 D4 第 3 面（#2962 B）：退役事实参与链选排除
            Device.retired_at,
        )
        .join(Device, Device.id == JobInstance.device_id)
        .where(JobInstance.plan_run_id == parent.id)
    ).all()
    device_ids, excluded_sync = _select_chain_devices(rows)
    if excluded_sync:
        logger.warning(
            "plan_chain_trigger_excluded_offline plan_run=%d excluded=%d %s",
            parent.id, len(excluded_sync), excluded_sync[:10],
        )
    if not device_ids:
        logger.warning(
            "plan_chain_trigger_sync_no_devices plan_run=%d", parent.id,
        )
        # #3066 A半：与 async 同判——健康门筛空补链级可见性信号。
        missing = _chain_missing_segments(db, parent)
        if missing > 0 and _mark_chain_gap_signaled(
            parent, missing=missing, reason="no_healthy_devices"
        ):
            db.commit()
            _fire_chain_gap_signal(parent, missing=missing, reason="no_healthy_devices")
        return None

    chain_index = (parent.chain_index or 0) + 1
    try:
        child = prepare_plan_run(
            plan_id=next_plan_id,
            device_ids=device_ids,
            triggered_by=parent.triggered_by or "chain",
            db=db,
            run_type="CHAIN",
            run_context={
                "triggered_from_plan_run_id": parent.id,
                "dispatch_state": initial_dispatch_state(),
            # #1686：链衔接排除清单
            "chain_excluded_devices": excluded_sync,
            },
            parent_plan_run_id=parent.id,
            root_plan_run_id=parent.root_plan_run_id or parent.id,
            chain_index=chain_index,
            commit=False,
        )
        # ADR-0070 D1.5 / U1 复核 C：链式子 Run 必须显式写入 chain_role。
        child.chain_role = _CHAIN_ROLE_SEQUENCE
        child_id = child.id
        parent.next_plan_triggered = True
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception(
            "plan_chain_child_create_sync_failed parent=%d", parent.id,
        )
        _rollback_chain_trigger_sync(db, parent.id, exc)
        return None

    # ADR-0026: child is QUEUED — the admission pump owns admission.
    logger.info(
        "plan_chain_triggered_sync_queued parent=%d child=%d chain_index=%d chain_role=%s",
        parent.id, child_id, chain_index, _CHAIN_ROLE_SEQUENCE,
    )
    return db.get(PlanRun, child_id)


def trigger_fallback_plan_sync(
    plan_run: PlanRun,
    db: Session,
    *,
    respect_settle: bool = False,
    now: datetime | None = None,
) -> PlanRun | None:
    """ADR-0070 D4：``on_fail_plan_id`` 并行兜底触发（与 sequence 独立幂等）。

    仅非人工中止且 ``failed_job_count > 0``（PARTIAL_SUCCESS）时评估；目标设备
    按快照 ``fallback_device_scope``（默认 ``failed_only``）过滤，空集跳过不建
    空 Run；子 Run 显式 ``chain_role=fallback`` / ``run_type=CHAIN``。
    """
    parent = db.execute(
        select(PlanRun)
        .where(PlanRun.id == plan_run.id)
        .with_for_update(key_share=True)
    ).scalar_one_or_none()
    if parent is None or parent.status not in TRIGGERABLE_TERMINAL_STATUSES:
        return None
    if _is_manual_abort(parent):
        logger.info(
            "plan_fallback_trigger_sync_skip_manual_abort parent=%d", parent.id,
        )
        return None
    if int(getattr(parent, "failed_job_count", 0) or 0) <= 0:
        return None

    on_fail_plan_id = _resolve_on_fail_plan_id_sync(parent, db)
    if on_fail_plan_id is None:
        return None

    existing = db.execute(
        select(PlanRun)
        .where(
            PlanRun.parent_plan_run_id == parent.id,
            PlanRun.plan_id == on_fail_plan_id,
            PlanRun.chain_role == _CHAIN_ROLE_FALLBACK,
        )
        .limit(1)
    ).scalar_one_or_none()
    if existing is not None:
        if not parent.fallback_plan_triggered:
            parent.fallback_plan_triggered = True
            db.commit()
        return existing
    if parent.fallback_plan_triggered:
        return None

    if respect_settle:
        now_ts = now or datetime.now(timezone.utc)
        left = _settle_wait_left(parent, now_ts)
        if left > 0:
            if _settle_ready_gate_enabled() and _chain_settle_ready_sync(
                db, parent.id, now_ts
            ):
                plan_chain_settle_outcome_total.labels(outcome="early_release").inc()
            else:
                plan_chain_settle_outcome_total.labels(outcome="settling_skipped").inc()
                logger.info(
                    "plan_fallback_trigger_settling parent=%d left_seconds=%d",
                    parent.id, int(left),
                )
                return None

    scope = _resolve_fallback_device_scope_sync(parent, db)
    rows = db.execute(
        select(
            JobInstance.device_id,
            JobInstance.status,
            Device.status,
            Device.last_seen,
            Device.retired_at,
        )
        .join(Device, Device.id == JobInstance.device_id)
        .where(JobInstance.plan_run_id == parent.id)
    ).all()
    scoped_rows = _filter_rows_by_device_scope(rows, scope)
    device_ids, excluded = _select_chain_devices(scoped_rows)
    if not device_ids:
        summary: dict[str, Any] = dict(parent.result_summary or {})
        summary["fallback_skipped"] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "reason": "empty_target_devices",
            "fallback_device_scope": scope,
            "excluded": excluded[:20],
        }
        parent.result_summary = summary
        flag_modified(parent, "result_summary")
        # 空目标不建 Run，但置位防重，避免 reconciler 反复空转。
        parent.fallback_plan_triggered = True
        db.commit()
        logger.info(
            "plan_fallback_trigger_sync_skip_empty_devices parent=%d scope=%s excluded=%d",
            parent.id, scope, len(excluded),
        )
        return None

    chain_index = (parent.chain_index or 0) + 1
    try:
        child = prepare_plan_run(
            plan_id=on_fail_plan_id,
            device_ids=device_ids,
            triggered_by=parent.triggered_by or "chain",
            db=db,
            run_type="CHAIN",
            run_context={
                "triggered_from_plan_run_id": parent.id,
                "dispatch_state": initial_dispatch_state(),
                "chain_excluded_devices": excluded,
                "fallback_device_scope": scope,
            },
            parent_plan_run_id=parent.id,
            root_plan_run_id=parent.root_plan_run_id or parent.id,
            chain_index=chain_index,
            commit=False,
        )
        child.chain_role = _CHAIN_ROLE_FALLBACK
        child.target_device_scope = scope
        child_id = child.id
        parent.fallback_plan_triggered = True
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception(
            "plan_fallback_child_create_sync_failed parent=%d", parent.id,
        )
        _rollback_fallback_trigger_sync(db, parent.id, exc, on_fail_plan_id)
        return None

    logger.info(
        "plan_fallback_triggered_sync_queued parent=%d child=%d chain_role=%s scope=%s",
        parent.id, child_id, _CHAIN_ROLE_FALLBACK, scope,
    )
    return db.get(PlanRun, child_id)


async def trigger_fallback_plan(
    plan_run: PlanRun,
    db: AsyncSession,
    *,
    respect_settle: bool = False,
    now: datetime | None = None,
) -> PlanRun | None:
    """Async counterpart of ``trigger_fallback_plan_sync``."""
    parent = (await db.execute(
        select(PlanRun)
        .where(PlanRun.id == plan_run.id)
        .with_for_update(key_share=True)
    )).scalar_one_or_none()
    if parent is None or parent.status not in TRIGGERABLE_TERMINAL_STATUSES:
        return None
    if _is_manual_abort(parent):
        logger.info(
            "plan_fallback_trigger_skip_manual_abort parent=%d", parent.id,
        )
        return None
    if int(getattr(parent, "failed_job_count", 0) or 0) <= 0:
        return None

    on_fail_plan_id = await _resolve_on_fail_plan_id_async(parent, db)
    if on_fail_plan_id is None:
        return None

    existing = (await db.execute(
        select(PlanRun)
        .where(
            PlanRun.parent_plan_run_id == parent.id,
            PlanRun.plan_id == on_fail_plan_id,
            PlanRun.chain_role == _CHAIN_ROLE_FALLBACK,
        )
        .limit(1)
    )).scalar_one_or_none()
    if existing is not None:
        if not parent.fallback_plan_triggered:
            parent.fallback_plan_triggered = True
            await db.commit()
        return existing
    if parent.fallback_plan_triggered:
        return None

    if respect_settle:
        now_ts = now or datetime.now(timezone.utc)
        left = _settle_wait_left(parent, now_ts)
        if left > 0:
            if _settle_ready_gate_enabled() and await _chain_settle_ready_async(
                db, parent.id, now_ts
            ):
                plan_chain_settle_outcome_total.labels(outcome="early_release").inc()
            else:
                plan_chain_settle_outcome_total.labels(outcome="settling_skipped").inc()
                logger.info(
                    "plan_fallback_trigger_settling parent=%d left_seconds=%d",
                    parent.id, int(left),
                )
                return None

    scope = await _resolve_fallback_device_scope_async(parent, db)
    rows = (await db.execute(
        select(
            JobInstance.device_id,
            JobInstance.status,
            Device.status,
            Device.last_seen,
            Device.retired_at,
        )
        .join(Device, Device.id == JobInstance.device_id)
        .where(JobInstance.plan_run_id == parent.id)
    )).all()
    scoped_rows = _filter_rows_by_device_scope(rows, scope)
    device_ids, excluded = _select_chain_devices(scoped_rows)
    if not device_ids:
        summary: dict[str, Any] = dict(parent.result_summary or {})
        summary["fallback_skipped"] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "reason": "empty_target_devices",
            "fallback_device_scope": scope,
            "excluded": excluded[:20],
        }
        parent.result_summary = summary
        flag_modified(parent, "result_summary")
        parent.fallback_plan_triggered = True
        await db.commit()
        logger.info(
            "plan_fallback_trigger_skip_empty_devices parent=%d scope=%s excluded=%d",
            parent.id, scope, len(excluded),
        )
        return None

    chain_index = (parent.chain_index or 0) + 1
    try:
        child = await db.run_sync(
            lambda sync_db: prepare_plan_run(
                plan_id=on_fail_plan_id,
                device_ids=device_ids,
                triggered_by=parent.triggered_by or "chain",
                db=sync_db,
                run_type="CHAIN",
                run_context={
                    "triggered_from_plan_run_id": parent.id,
                    "dispatch_state": initial_dispatch_state(),
                    "chain_excluded_devices": excluded,
                    "fallback_device_scope": scope,
                },
                parent_plan_run_id=parent.id,
                root_plan_run_id=parent.root_plan_run_id or parent.id,
                chain_index=chain_index,
                commit=False,
            )
        )
        child.chain_role = _CHAIN_ROLE_FALLBACK
        child.target_device_scope = scope
        child_id = child.id
        parent.fallback_plan_triggered = True
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.exception("plan_fallback_child_create_failed parent=%d", parent.id)
        await _rollback_fallback_trigger_async(db, parent.id, exc, on_fail_plan_id)
        return None

    logger.info(
        "plan_fallback_triggered_queued parent=%d child=%d chain_role=%s scope=%s",
        parent.id, child_id, _CHAIN_ROLE_FALLBACK, scope,
    )
    return await db.get(PlanRun, child_id)


def reconcile_chain_trigger_sync(
    plan_run_id: int,
    db: Session,
) -> PlanRun | None:
    """Repair interrupted chain triggers from the durable parent/child rows.

    A crash after the CAS commit but before child creation leaves
    ``next_plan_triggered=true`` with no child.  Post-completion and recycler
    retries call this helper to reset that orphaned flag and dispatch again.

    #2755：补发同样吃 settle 窗（``respect_settle=True``）。窗锚定 ``ended_at``，
    过窗的老 parent 不受影响——但若不吃窗，60s tick 会在窗内把即时路径刚跳过的
    parent 立刻发出，settle 只剩一个 tick 的宽度。窗内的补发由下一 tick 自然重试。

    ADR-0070 D2：仅认 ``chain_role=sequence`` 且 ``plan_id == next_plan_id`` 的
    子 Run；catchup / manual_attach 不得吞掉 sequence 触发。并行评估 fallback。
    """
    parent = db.execute(
        select(PlanRun)
        .where(PlanRun.id == plan_run_id)
        .with_for_update(key_share=True)
    ).scalar_one_or_none()
    if parent is None or parent.status not in TRIGGERABLE_TERMINAL_STATUSES:
        return None
    if _is_manual_abort(parent):
        return None

    next_plan_id = _resolve_next_plan_id_sync(parent, db)
    sequence_child: PlanRun | None = None
    if next_plan_id is not None:
        sequence_child = db.execute(
            select(PlanRun)
            .where(
                PlanRun.parent_plan_run_id == parent.id,
                PlanRun.plan_id == next_plan_id,
                PlanRun.chain_role == _CHAIN_ROLE_SEQUENCE,
            )
            .order_by(PlanRun.id)
            .limit(1)
        ).scalar_one_or_none()
    if sequence_child is not None:
        if not parent.next_plan_triggered:
            parent.next_plan_triggered = True
            db.commit()
    elif parent.next_plan_triggered and next_plan_id is not None:
        parent.next_plan_triggered = False
        db.commit()
        db.refresh(parent)

    on_fail_plan_id = _resolve_on_fail_plan_id_sync(parent, db)
    if on_fail_plan_id is not None:
        fallback_child = db.execute(
            select(PlanRun)
            .where(
                PlanRun.parent_plan_run_id == parent.id,
                PlanRun.plan_id == on_fail_plan_id,
                PlanRun.chain_role == _CHAIN_ROLE_FALLBACK,
            )
            .order_by(PlanRun.id)
            .limit(1)
        ).scalar_one_or_none()
        if fallback_child is not None:
            if not parent.fallback_plan_triggered:
                parent.fallback_plan_triggered = True
                db.commit()
        elif parent.fallback_plan_triggered:
            # 空目标跳过也会置位；仅在尚未记录 skip 时清位重试派发失败中断。
            summary = parent.result_summary or {}
            skipped = (
                isinstance(summary, dict) and summary.get("fallback_skipped")
            )
            if not skipped:
                parent.fallback_plan_triggered = False
                db.commit()
                db.refresh(parent)

    sequence_result = None
    if next_plan_id is not None and sequence_child is None:
        sequence_result = trigger_next_plan_sync(parent, db, respect_settle=True)
    elif sequence_child is not None:
        sequence_result = sequence_child

    fallback_result = None
    if on_fail_plan_id is not None:
        fallback_result = trigger_fallback_plan_sync(
            parent, db, respect_settle=True,
        )

    return sequence_result if sequence_result is not None else fallback_result
