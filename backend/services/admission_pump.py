"""ADR-0026 P1 Step 4 — Admission queue pump + admission transaction.

Ownership chain (single owner at every stage, reviewer boundary):

    QUEUED ──pump tick (FOR UPDATE SKIP LOCKED, atomic claim)──▶ PRECHECK
    PRECHECK ──SAQ plan_admission_task──▶
        Phase A (NO locks): slow ops — script sha256 verify via Agent RPC,
                            hot-update sync on mismatch, host reachability
        Phase B (ONE short tx): lock PlanRun + all PlanRunHost rows in stable
                            order → re-verify ALL target devices → WiFi
                            allocation → bulk Job insert → counters →
                            PRECHECK→RUNNING → commit
    Any retryable competition (device busy/offline, pool full, unique-index
    race) → full rollback → fresh tx writes back QUEUED + queue_reason +
    next_admission_at (enqueued_at preserved) — never FAILED (invariant ④).
    Only non-retryable errors (device deleted / no host / script contract
    failure after sync retry) settle FAILED.

Drain semantics: the pump admits existing QUEUED runs regardless of the env
flag — turning the flag off blocks NEW runs at prepare while the pump keeps
draining until the queue is empty. Forced stop = explicit per-run abort
(QUEUED abort → FAILED with audit, step 2), never silent.

Multi-host semantics: one PlanRun admits as a unit — all hosts' devices are
re-verified and all jobs materialize in the same transaction; there is no
partial per-host admission (no implicit rolling).
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from backend.services.audit_writer import record_audit
from backend.core.database import SessionLocal
from backend.core.metrics import (
    record_admission_queue_latency,
    set_admission_queue_depth,
)
from backend.models.enums import PlanRunStatus
from backend.models.host import Device, Host
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.services.plan_dispatcher_core import (
    build_lifecycle_from_snapshot as _build_lifecycle_from_snapshot,
)
from backend.services.plan_dispatcher_sync import (
    AllocationError,
    _FATAL_DISPATCH_REASONS,
    _classify_dispatch_devices_sync,
    materialize_jobs_and_allocations,
    materialize_serial_rejected_jobs,
    resolve_network_dispatch_policy_from_snapshot,
)
from backend.services.state_machine import PlanRunStateMachine
from backend.services.vbus_flash_admission import is_vbus_flash_snapshot

logger = logging.getLogger(__name__)

ADMISSION_PUMP_BATCH = int(os.getenv("STP_ADMISSION_PUMP_BATCH", "5"))
ADMISSION_RETRY_BACKOFF_SECONDS = int(os.getenv("STP_ADMISSION_RETRY_BACKOFF_SECONDS", "30"))
# Anti-starvation aging: every AGING_STEP seconds of queue wait adds one
# effective priority point, capped at AGING_MAX_BOOST (0 disables).
ADMISSION_AGING_STEP_SECONDS = int(os.getenv("STP_ADMISSION_AGING_STEP_SECONDS", "1800"))
ADMISSION_AGING_MAX_BOOST = int(os.getenv("STP_ADMISSION_AGING_MAX_BOOST", "5"))
# #2651：收缩准入适用的 run 类型。SCHEDULE（定时任务触发）与 CHAIN（链后继）
# 是周期性批量执行，设备瞬时离线/忙碌是常态而非配置发散——准入终检把可重试
# 不可用设备显式剔除并审计后带余集继续；MANUAL（人工精确圈机）保持
# all-or-nothing 语义不变（ADR-0038 D5/D5bis 的防静默缩集合语境）。
_ADMISSION_SHRINK_RUN_TYPES = ("SCHEDULE", "CHAIN")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _lock_admission_resources(
    db: Session, host_ids: list[str], device_ids: list[int],
) -> dict[str, dict]:
    """Lock the mutable dispatch resources before the final re-verification.

    Heartbeat updates Host before its Device rows, so the lock order here is
    Host (stable id order) then Device (stable id order), avoiding a
    Host↔Device deadlock while preventing a host migration/status update from
    landing between verification and Job materialization.
    """
    if host_ids:
        db.execute(
            select(Host)
            .where(Host.id.in_(sorted(set(host_ids))))
            .order_by(Host.id)
            .with_for_update()
        ).scalars().all()
    if device_ids:
        db.execute(
            select(Device)
            .where(Device.id.in_(sorted(set(device_ids))))
            .order_by(Device.id)
            .with_for_update()
        ).scalars().all()

    rows = db.execute(
        select(Host.id, Host.extra)
        .where(Host.id.in_(sorted(set(host_ids))))
    ).all() if host_ids else []
    return {row.id: (row.extra if isinstance(row.extra, dict) else {}) for row in rows}


def _operation_cap_from_host_extra(extra: dict) -> int | None:
    """Extract a heartbeat-reported OperationScheduler cap for audit only."""
    operations = extra.get("operations")
    if not isinstance(operations, dict):
        return None
    try:
        value = int(operations.get("max", 0) or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# ── Pump tick: claim QUEUED → PRECHECK ────────────────────────────────────────


def _is_v1_admission_run():
    """排除 V2 引擎 Run，同时保留 ``run_context IS NULL`` 或缺键的存量 V1 Run（#4683）。"""
    return func.coalesce(PlanRun.run_context["execution_engine"].astext, "") != "v2"


def claim_queued_plan_runs(db: Session, *, batch: int | None = None) -> list[tuple[int, str]]:
    """Atomically claim up to *batch* QUEUED runs for admission.

    Scan order = effective priority (priority + aging boost) DESC, then FIFO
    by enqueued_at. FOR UPDATE SKIP LOCKED keeps overlapping ticks from
    fighting over the same rows. Each claimed run flips to PRECHECK with a
    fresh admission_attempt_id in the SAME transaction — after commit the
    pump owns it and the stale-PRECHECK reaper (step 2) is the safety net.

    Returns [(plan_run_id, admission_attempt_id), ...].
    """
    now = _utc_now()
    limit = batch or ADMISSION_PUMP_BATCH

    if ADMISSION_AGING_STEP_SECONDS > 0 and ADMISSION_AGING_MAX_BOOST > 0:
        aging_boost = text(
            "LEAST(FLOOR(EXTRACT(EPOCH FROM (now() - enqueued_at)) / "
            f"{ADMISSION_AGING_STEP_SECONDS}), {ADMISSION_AGING_MAX_BOOST})"
        )
        order = [
            (PlanRun.priority + aging_boost).desc(),
            PlanRun.enqueued_at.asc(),
            PlanRun.id.asc(),
        ]
    else:
        order = [PlanRun.priority.desc(), PlanRun.enqueued_at.asc(), PlanRun.id.asc()]

    candidates = db.execute(
        select(PlanRun)
        .where(
            PlanRun.status == PlanRunStatus.QUEUED.value,
            _is_v1_admission_run(),
            or_(
                PlanRun.next_admission_at.is_(None),
                PlanRun.next_admission_at <= now,
            ),
        )
        .order_by(*order)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).scalars().all()

    claimed: list[tuple[int, str]] = []
    for pr in candidates:
        attempt_id = uuid.uuid4().hex
        PlanRunStateMachine.transition(pr, PlanRunStatus.PRECHECK, reason="pump_claim")
        pr.precheck_started_at = now
        pr.admission_attempt_id = attempt_id
        if pr.admission_token is None:
            pr.admission_token = uuid.uuid4().hex
        run_ctx = dict(pr.run_context or {})
        dispatch_state = dict(run_ctx.get("dispatch_state") or {})
        dispatch_state["status"] = "running"
        if not dispatch_state.get("started_at"):
            dispatch_state["started_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        run_ctx["dispatch_state"] = dispatch_state
        pr.run_context = run_ctx
        flag_modified(pr, "run_context")
        claimed.append((pr.id, attempt_id))
    if claimed:
        db.commit()
    else:
        db.rollback()
    return claimed


def pump_admission_tick() -> dict[str, int]:
    """APScheduler callback: claim a batch and hand each run to the SAQ
    admission task.

    required=True makes enqueue block until Redis CONFIRMS the job (pump runs
    in an APScheduler worker thread, so the sync bridge is safe) — best-effort
    mode would report success before the actual enqueue and strand the run in
    PRECHECK until the reaper (reviewer, Step 4.1). Confirmed failure requeues
    immediately.

    When SAQ is not ready (``is_saq_ready()`` false), the tick short-circuits
    WITHOUT claiming — claiming without an executor would churn QUEUED↔PRECHECK.
    With ``STP_ENABLE_INPROCESS_SAQ=0``, producer-only mode still counts as ready
    so an external worker can drain the same Redis queue.

    ADR-0027 P3-1: under multi-instance control planes only the elected leader
    runs this tick (Postgres advisory lock). Non-leaders return a zero summary.
    """
    from backend.core.leader_election import hold_scheduler_leadership
    from backend.core.task_queue import enqueue_sync, is_saq_ready

    summary = {
        "claimed": 0,
        "enqueued": 0,
        "requeued_on_enqueue_failure": 0,
        "skipped_not_leader": 0,
    }
    with hold_scheduler_leadership("admission_pump") as is_leader:
        if not is_leader:
            summary["skipped_not_leader"] = 1
            return summary
        return _pump_admission_tick_body(summary, enqueue_sync, is_saq_ready)


def _pump_admission_tick_body(summary, enqueue_sync, is_saq_ready) -> dict[str, int]:
    if not is_saq_ready():
        logger.debug("admission_pump_skip_saq_not_ready")
        return summary

    with SessionLocal() as db:
        try:
            queued = db.execute(
                select(func.count())
                .select_from(PlanRun)
                .where(
                    PlanRun.status == PlanRunStatus.QUEUED.value,
                    _is_v1_admission_run(),
                )
            ).scalar_one()
            set_admission_queue_depth(int(queued or 0))
        except Exception:
            logger.debug("admission_queue_depth_metric_failed", exc_info=True)

        claimed = claim_queued_plan_runs(db)
        summary["claimed"] = len(claimed)

        for run_id, attempt_id in claimed:
            ok = False
            try:
                ok = enqueue_sync(
                    "plan_admission_task",
                    key=f"admission:{run_id}:{attempt_id}",
                    timeout=600,
                    retries=1,
                    required=True,  # Redis-confirmed or raises — never fire-and-forget
                    plan_run_id=run_id,
                    attempt_id=attempt_id,
                )
            except Exception:
                logger.exception("admission_enqueue_failed plan_run=%d", run_id)
            if ok:
                summary["enqueued"] += 1
            else:
                requeue_plan_run(
                    db, run_id, attempt_id,
                    queue_reason="PRECHECK_STALE",
                    blockers=[{"reason": "admission_enqueue_failed"}],
                    backoff_seconds=ADMISSION_RETRY_BACKOFF_SECONDS,
                )
                summary["requeued_on_enqueue_failure"] += 1
    if summary["claimed"]:
        logger.info(
            "admission_pump_tick claimed=%d enqueued=%d requeue=%d",
            summary["claimed"], summary["enqueued"],
            summary["requeued_on_enqueue_failure"],
        )
    return summary


# ── Requeue / fail helpers (fresh short transactions) ─────────────────────────


def requeue_plan_run(
    db: Session,
    run_id: int,
    attempt_id: str,
    *,
    queue_reason: str,
    blockers: list[dict] | None = None,
    backoff_seconds: int | None = None,
) -> bool:
    """Competition write-back: PRECHECK → QUEUED (invariant ④).

    Ownership CAS: only the holder of *attempt_id* may requeue — a reaper
    that already recovered the run (rotating the attempt) wins. enqueued_at
    is intentionally preserved (aging basis). Clean competition requeues do
    NOT consume admission_requeue_attempts — that counter belongs to the
    stale-PRECHECK reaper (crash recovery), not to normal queue waiting.
    """
    now = _utc_now()
    pr = db.execute(
        select(PlanRun).where(PlanRun.id == run_id).with_for_update()
    ).scalar_one_or_none()
    if pr is None:
        db.rollback()
        return False
    if (
        pr.status != PlanRunStatus.PRECHECK.value
        or pr.admission_attempt_id != attempt_id
    ):
        db.rollback()
        logger.info(
            "admission_requeue_skip_not_owner plan_run=%d status=%s", run_id, pr.status,
        )
        return False

    PlanRunStateMachine.transition(pr, PlanRunStatus.QUEUED, reason=f"requeue:{queue_reason}")
    pr.queue_reason = queue_reason
    pr.next_admission_at = now + timedelta(
        seconds=backoff_seconds if backoff_seconds is not None else ADMISSION_RETRY_BACKOFF_SECONDS
    )
    pr.admission_attempt_id = None
    pr.precheck_started_at = None
    run_ctx = dict(pr.run_context or {})
    if blockers is not None:
        run_ctx["queue_blockers"] = blockers
        pr.run_context = run_ctx
        flag_modified(pr, "run_context")
    db.commit()
    logger.info(
        "admission_requeued plan_run=%d reason=%s next=%s",
        run_id, queue_reason, pr.next_admission_at.isoformat(),
    )
    return True


def fail_plan_run_admission(
    db: Session,
    run_id: int,
    attempt_id: str,
    *,
    reason: str,
    detail: dict | None = None,
) -> bool:
    """Non-retryable admission failure: PRECHECK → FAILED (config/contract
    errors only — never use for competition, see requeue_plan_run)."""
    now = _utc_now()
    pr = db.execute(
        select(PlanRun).where(PlanRun.id == run_id).with_for_update()
    ).scalar_one_or_none()
    if pr is None:
        db.rollback()
        return False
    if (
        pr.status != PlanRunStatus.PRECHECK.value
        or pr.admission_attempt_id != attempt_id
    ):
        db.rollback()
        return False

    PlanRunStateMachine.transition(pr, PlanRunStatus.FAILED, reason=reason)
    pr.ended_at = now
    pr.result_summary = {
        "dispatch_failed": True,
        "reason": reason,
        **(detail or {}),
    }
    run_ctx = dict(pr.run_context or {})
    dispatch_state = dict(run_ctx.get("dispatch_state") or {})
    dispatch_state["status"] = "failed"
    dispatch_state["last_error"] = reason
    dispatch_state["completed_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    run_ctx["dispatch_state"] = dispatch_state
    pr.run_context = run_ctx
    flag_modified(pr, "result_summary")
    flag_modified(pr, "run_context")
    record_audit(
        db,
        action="plan_admission_failed",
        resource_type="plan_run",
        resource_id=run_id,
        details={"reason": reason, **(detail or {})},
        username="system",
    )
    db.commit()
    logger.warning("admission_failed plan_run=%d reason=%s", run_id, reason)
    from backend.services.plan_run_finalization import notify_plan_run_terminal
    notify_plan_run_terminal(
        pr,
        new_status=PlanRunStatus.FAILED,
        error_message=f"admission_failed: {reason}",
    )
    return True


# ── Phase A: slow prechecks (no locks) ────────────────────────────────────────


class _RetryableAdmission(Exception):
    def __init__(self, queue_reason: str, blockers: list[dict]):
        self.queue_reason = queue_reason
        self.blockers = blockers
        super().__init__(queue_reason)


class _FatalAdmission(Exception):
    def __init__(self, reason: str, detail: dict | None = None):
        self.reason = reason
        self.detail = detail or {}
        super().__init__(reason)


# push_mismatched_scripts error codes that are DETERMINISTIC config faults
# (retrying can never help) rather than transient SSH/network errors. Matched
# against the returned error string. Two forms:
#   - Simple prefix match for bare error codes (host_not_found, …)
#   - Sub-string match inside partial_fail: pushed=…, failed=… wrappers
#     (e.g. "partial_fail: pushed=0, failed=check:v2: cannot map nfs_path")
# Everything else (ssh_exception, ssh_timeout, SFTP failures, …) is treated
# as transient → requeue.
_FATAL_PUSH_ERROR_SUBSTRINGS = (
    "host_not_found",
    "host_missing_ip",
    "no_ssh_credentials",
    "ssh_security_config_error",
    "cannot map nfs_path",
    "local file not found",
    # #1920：切片二的退役早退码——退役主机 agent 仍 ONLINE（ADR-0038 ⑤ 保活），
    # push 重试永远不可能成功；漏判会把 sync 拒绝归入 transient → 无界
    # requeue 循环，Phase B 的 HOST_RETIRED fatal 永远走不到。
    "host_retired",
)


#: 退役早退码（#1920）——单独识别以便给 fatal 归因到 HOST_RETIRED（#2059）。
_HOST_RETIRED_PUSH_MARKER = "host_retired"


def _fatal_admission_for_push_failures(
    push_fatal: list[dict],
) -> tuple[str, dict]:
    """push 阶段 fatal 的终态归因（#2059）。

    退役主机（``#1920`` 收入 fatal 子串的 ``host_retired``）必须走 ``HOST_RETIRED``，
    与 Phase B 终检同口径（ADR-0038 D-2/D5bis）；否则 ``result_summary.reason`` /
    ``dispatch_state.last_error`` / 审计都记成通用 ``script_sync_config_error``，
    运维看到的是「脚本配置错误」，而同 PR 新增的 ``HOST_RETIRED`` 分支永远走不到。

    副作用：把命中退役的条目 ``reason`` 就地改写为 ``host_retired``，使
    ``detail.hosts[].reason`` 与 fatal reason 一致（原先恒为 ``script_sync_config_error``）。
    """
    retired = [
        entry for entry in push_fatal
        if _is_host_retired_push_error(entry.get("error"))
    ]
    if retired:
        for entry in retired:
            entry["reason"] = "host_retired"
        return "HOST_RETIRED", {"hosts": push_fatal}
    return "script_sync_config_error", {"hosts": push_fatal}


def _is_host_retired_push_error(err: Optional[str]) -> bool:
    return bool(err) and _HOST_RETIRED_PUSH_MARKER in err


def _is_fatal_push_error(err: Optional[str]) -> bool:
    return bool(err) and any(
        substr in err for substr in _FATAL_PUSH_ERROR_SUBSTRINGS
    )


def _mismatched_entries_for_push(
    verify_results: list[dict],
    expected: list[dict],
) -> list[dict]:
    """Map Agent ``verify_scripts`` rows to expected manifest rows for SFTP push.

    Agent ack entries carry ``name``/``version``/sha fields only — ``nfs_path``
    lives on the control-plane manifest (``expected_scripts_for_run``).  Legacy
    precheck already joined on name before ``push_mismatched_scripts``; the
    admission pump must do the same.
    """
    by_name = {es["name"]: es for es in expected}
    entries: list[dict] = []
    seen: set[str] = set()
    for row in verify_results:
        if row.get("ok"):
            continue
        # ADR-0051 Phase 3：包模式下 verify 失败（package_active）不可能靠 SFTP 推树文件治愈——
        # 主机按 package_sha256 从站点包源拉包，树文件已随目录模型退役；直接留给 script_verify_failed 显式失败。
        if row.get("package_active"):
            continue
        name = row.get("name")
        if not isinstance(name, str) or not name or name in seen:
            continue
        manifest = by_name.get(name)
        if manifest is None:
            continue
        seen.add(name)
        entries.append(manifest)
    return entries


async def _annotate_unreachable(unreachable: list[dict], run_id: int) -> None:
    """#491 —— 给 host_unreachable blocker 补「心跳 vs SocketIO」双通道诊断。

    SocketIO room 键为 ``agent:{HOST_ID}``，与 HTTP 心跳是两条独立通道：
    HOST_ID 失配时 RPC 恒报 ``agent_offline``，而心跳依旧新鲜，此前会静默
    requeue 循环且零告警（PlanRun #247）。这里只补诊断字段 + 打 ERROR，
    **不改判定、不改 requeue 语义**。
    """
    if not unreachable:
        return

    import asyncio

    from backend.services.precheck import reachability

    host_ids = [str(entry["host_id"]) for entry in unreachable]

    def _diagnose() -> dict:
        with SessionLocal() as db:
            return reachability.diagnose_unreachable_hosts(db, host_ids)

    diagnostics = await asyncio.to_thread(_diagnose)
    reachability.log_unreachable_conflicts(diagnostics, plan_run_id=run_id)
    for entry in unreachable:
        diag = diagnostics.get(str(entry["host_id"]))
        if diag:
            entry["reachability"] = diag


async def _verify_scripts_phase(run_id: int, host_ids: list[str]) -> None:
    """Script sha256 verify (+ one hot-update sync retry on mismatch).

    Agent unreachable → retryable (host may reconnect). Content mismatch
    after a sync attempt → fatal (script contract, invariant ④).
    """
    import asyncio

    from backend.services.precheck.scripts import expected_scripts_for_run
    from backend.services.precheck.sync import push_mismatched_scripts
    from backend.services.precheck.verify import gather_verify

    def _load_expected() -> list[dict]:
        with SessionLocal() as db:
            pr = db.get(PlanRun, run_id)
            if pr is None:
                raise _FatalAdmission("plan_run_gone")
            return expected_scripts_for_run(pr, db)

    expected = await asyncio.to_thread(_load_expected)
    if not expected:
        raise _FatalAdmission("no_expected_scripts")

    results = await gather_verify(host_ids, expected)

    def _is_unreachable(err: Optional[str]) -> bool:
        return err == "agent_offline" or (err or "").startswith(
            ("rpc_failed", "verify_exception")
        )

    unreachable = [
        {"host_id": hid, "reason": "host_unreachable", "error": err}
        for hid, (ok, _res, err) in results.items()
        if not ok and _is_unreachable(err)
    ]
    await _annotate_unreachable(unreachable, run_id)

    mismatched_hosts: dict[str, list[dict]] = {}
    unmapped_hosts: list[str] = []
    for hid, (ok, res, err) in results.items():
        if ok or err != "sha_mismatch":
            continue
        entries = _mismatched_entries_for_push(res, expected)
        if entries:
            mismatched_hosts[hid] = entries
        elif any(not r.get("ok") for r in res):
            unmapped_hosts.append(hid)

    if unmapped_hosts:
        raise _FatalAdmission(
            "script_sync_config_error",
            {
                "hosts": [
                    {
                        "host_id": hid,
                        "reason": "no_mismatched_entries",
                        "error": "no_mismatched_entries",
                    }
                    for hid in unmapped_hosts
                ],
            },
        )

    if mismatched_hosts:
        # One sync-and-reverify round, mirroring the legacy gate's healing.
        def _push_all() -> dict[str, tuple[bool, Optional[str]]]:
            out: dict[str, tuple[bool, Optional[str]]] = {}
            with SessionLocal() as db:
                for hid, bad in mismatched_hosts.items():
                    out[hid] = push_mismatched_scripts(hid, bad, db)
            return out

        push_results = await asyncio.to_thread(_push_all)
        # Split push failures (Step 4.1 hardening review): deterministic
        # config faults are fatal — no SSH creds / missing local script /
        # host gone cannot heal by requeueing. Transient SSH/network faults
        # requeue as before.
        push_fatal = [
            {"host_id": hid, "reason": "script_sync_config_error", "error": err}
            for hid, (ok, err) in push_results.items()
            if not ok and _is_fatal_push_error(err)
        ]
        push_transient = [
            {"host_id": hid, "reason": "script_sync_failed", "error": err}
            for hid, (ok, err) in push_results.items()
            if not ok and not _is_fatal_push_error(err)
        ]
        retry_hosts = [hid for hid, (ok, _err) in push_results.items() if ok]
        still_mismatched: list[str] = []
        if retry_hosts:
            reverify = await gather_verify(retry_hosts, expected)
            for hid, (ok, _res, err) in reverify.items():
                if ok:
                    mismatched_hosts.pop(hid, None)
                elif _is_unreachable(err):
                    # Agent went offline between push and reverify — transient,
                    # NOT a contract failure. Requeue instead of FAILED.
                    entry = {"host_id": hid, "reason": "host_unreachable", "error": err}
                    unreachable.append(entry)
                    await _annotate_unreachable([entry], run_id)
                    mismatched_hosts.pop(hid, None)
                else:
                    still_mismatched.append(hid)

        # Deterministic config error fails fast — requeueing cannot fix it.
        if push_fatal:
            # #2059：归因（含退役主机 → HOST_RETIRED）抽成纯函数，见其 docstring。
            fatal_reason, fatal_detail = _fatal_admission_for_push_failures(push_fatal)
            raise _FatalAdmission(fatal_reason, fatal_detail)

        if push_transient:
            # Retryable infra faults take priority over a fatal mismatch
            # verdict — the sync never actually completed on these hosts.
            raise _RetryableAdmission("DEVICE_BUSY", unreachable + push_transient)

        # FATAL only when the sync SUCCEEDED and reverify still reports a real
        # sha mismatch (a genuine script contract failure).
        confirmed_mismatch = [h for h in still_mismatched if h in mismatched_hosts]
        if confirmed_mismatch:
            raise _FatalAdmission(
                "script_verify_failed",
                {"hosts": sorted(confirmed_mismatch)},
            )

    if unreachable:
        raise _RetryableAdmission("DEVICE_BUSY", unreachable)


# ── Phase B: short admission transaction ──────────────────────────────────────


def admission_transaction(db: Session, run_id: int, attempt_id: str) -> bool:
    """The single short transaction that admits a PlanRun (all hosts as one
    unit). Returns True when the run reached RUNNING.

    Lock order (deadlock-safe across heartbeat/admission updates):
      1. PlanRun row FOR UPDATE (ownership CAS on attempt_id)
      2. all PlanRunHost rows FOR UPDATE, ORDER BY host_id
      3. Host rows FOR UPDATE, ORDER BY host_id
      4. target Device rows FOR UPDATE, ORDER BY device_id
      5. target devices re-verified while those locks are held
    """
    pr = db.execute(
        select(PlanRun).where(PlanRun.id == run_id).with_for_update()
    ).scalar_one_or_none()
    if pr is None:
        db.rollback()
        return False
    if (
        pr.status != PlanRunStatus.PRECHECK.value
        or pr.admission_attempt_id != attempt_id
    ):
        # Reaper recovered it / abort landed — we are no longer the owner.
        db.rollback()
        logger.info(
            "admission_tx_skip_not_owner plan_run=%d status=%s", run_id, pr.status,
        )
        return False

    host_rows = db.execute(
        select(PlanRunHost)
        .where(PlanRunHost.plan_run_id == run_id)
        .order_by(PlanRunHost.host_id)
        .with_for_update()
    ).scalars().all()

    targets = db.execute(
        select(PlanRunTargetDevice)
        .where(PlanRunTargetDevice.plan_run_id == run_id)
        .order_by(PlanRunTargetDevice.sort_order, PlanRunTargetDevice.device_id)
    ).scalars().all()
    if not targets:
        db.rollback()
        raise _FatalAdmission("snapshot_missing_targets")

    device_ids = [t.device_id for t in targets]
    host_ids = [h.host_id for h in host_rows]
    host_extra_by_id = _lock_admission_resources(db, host_ids, device_ids)

    # Final re-verification of EVERY target device (all-or-nothing admission).
    # #3892 / ADR-0063 D4：vbus 刷机计划只放行 device_offline（判定同源）。
    network_policy = resolve_network_dispatch_policy_from_snapshot(
        db, pr.plan_snapshot, pr.run_context,
    )
    unavailable, device_host_map = _classify_dispatch_devices_sync(
        db,
        device_ids,
        allow_device_offline=is_vbus_flash_snapshot(pr.plan_snapshot),
        network_policy=network_policy,
    )
    fatal = [e for e in unavailable if e["reason"] in _FATAL_DISPATCH_REASONS]
    if fatal:
        db.rollback()
        # ADR-0038 D-2/D5bis：退役导致的终检失败以显式 HOST_RETIRED 收敛——
        # 快照与 PlanRunHost 不删、不静默缩目标集合，run 转 FAILED 并由
        # fail_plan_run_admission 写审计（原因串里带 reason=host_retired 明细）。
        # ADR-0057 D4 第 1 面：设备退役（reason=device_retired）同为永久判据，
        # 走通用 fatal 桶（detail 里带 reason 明细），语义与主机退役一致。
        if any(e["reason"] == "host_retired" for e in fatal):
            raise _FatalAdmission("HOST_RETIRED", {"unavailable_devices": fatal})
        raise _FatalAdmission(
            "devices_unavailable_at_admission", {"unavailable_devices": fatal},
        )
    shrink_excluded: list | None = None
    if unavailable:
        if pr.run_type in _ADMISSION_SHRINK_RUN_TYPES:
            # #2651：周期/链式 run 的收缩准入——可重试不可用设备（瞬时离线/
            # 忙碌/维护窗）显式剔除并审计，带余集继续执行，替代 all-or-nothing
            # 无限退避（全量静态快照下任一成员瞬时不可用即整链停摆/丢窗）。
            # 边界：fatal 拒因（not_found/no_host/host_retired）与 host 漂移仍按
            # 原语义显式失败；剔除后为空 = 整体暂态（如上一链未收尾），维持
            # 可重试排队而非 fatal——设备恢复后下轮准入照常收缩。
            excluded_ids = {int(e["id"]) for e in unavailable}
            kept_targets = [t for t in targets if t.device_id not in excluded_ids]
            if not kept_targets:
                db.rollback()
                raise _RetryableAdmission("DEVICE_BUSY", unavailable)
            for t in targets:
                if t.device_id in excluded_ids:
                    db.delete(t)
            targets = kept_targets
            device_ids = [t.device_id for t in targets]
            device_host_map = {
                did: hid for did, hid in device_host_map.items()
                if did not in excluded_ids
            }
            record_audit(
                db,
                action="admission_shrink",
                resource_type="plan_run",
                resource_id=run_id,
                details={
                    "run_type": pr.run_type,
                    "excluded_devices": unavailable,
                    "kept_device_count": len(device_ids),
                },
            )
            logger.info(
                "admission_shrunk plan_run=%d excluded=%d kept=%d reasons=%s",
                run_id, len(excluded_ids), len(device_ids),
                sorted({e["reason"] for e in unavailable}),
            )
            shrink_excluded = unavailable
        else:
            db.rollback()
            raise _RetryableAdmission("DEVICE_BUSY", unavailable)

    # Immutable-snapshot integrity (reviewer, Step 4.1): the run was verified
    # and grouped against host_id_snapshot at prepare; a device that migrated
    # hosts while queued would otherwise be materialized on a host with no
    # PlanRunHost projection and no script verification. Drift is explicit,
    # non-retryable configuration divergence — never silently admit on the
    # current host. (target.host_id_snapshot == PlanRunHost.host_id holds by
    # construction: targets are FK-bound to their host-group row.)
    drifted = [
        {
            "id": t.device_id,
            "reason": "host_drift",
            "host_id_snapshot": t.host_id_snapshot,
            "current_host_id": device_host_map.get(t.device_id),
        }
        for t in targets
        if device_host_map.get(t.device_id) != t.host_id_snapshot
    ]
    if drifted:
        db.rollback()
        raise _FatalAdmission("device_host_drift", {"drifted_devices": drifted})

    now = _utc_now()
    lifecycle = _build_lifecycle_from_snapshot(pr.plan_snapshot)
    try:
        materialize_jobs_and_allocations(db, pr, lifecycle, device_ids, device_host_map)
    except AllocationError as exc:
        db.rollback()
        raise _RetryableAdmission(
            "RESOURCE_BUSY", [{"reason": "wifi_pool_full", "error": str(exc)}],
        ) from exc
    except IntegrityError as exc:
        err_text = str(exc.orig or exc)
        if (
            "uq_job_active_per_device" not in err_text
            and "uq_device_network_session_active_per_device" not in err_text
        ):
            raise
        db.rollback()
        raise _RetryableAdmission(
            "DEVICE_BUSY", [{"reason": "device_claimed_concurrently"}],
        ) from exc

    # Counters (O(1) aggregation basis) + per-host admission bookkeeping.
    per_host = {h.host_id: 0 for h in host_rows}
    for did in device_ids:
        per_host[device_host_map[did]] = per_host.get(device_host_map[did], 0) + 1
    pr.total_job_count = len(device_ids)
    # #2649：prepare 剔除的 serial 冲突设备物化为 FAILED job（显示 Fail +
    # 原因；total/terminal/failed 计数随增）——须在 total_job_count 定值之后。
    materialize_serial_rejected_jobs(db, pr)
    for h in host_rows:
        h.status = "ADMITTED"
        h.admitted_at = now
        h.admission_batch_size_snapshot = _operation_cap_from_host_extra(
            host_extra_by_id.get(h.host_id, {})
        )
        h.total_job_count = per_host.get(h.host_id, 0)

    PlanRunStateMachine.transition(pr, PlanRunStatus.RUNNING, reason="admitted")
    # Real execution start — queue wait is measured from enqueued_at only.
    pr.started_at = now
    pr.queue_reason = None
    pr.next_admission_at = None
    pr.precheck_started_at = None
    run_ctx = dict(pr.run_context or {})
    dispatch_state = dict(run_ctx.get("dispatch_state") or {})
    dispatch_state["status"] = "completed"
    if not dispatch_state.get("started_at"):
        dispatch_state["started_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    dispatch_state["completed_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    dispatch_state["last_error"] = None
    run_ctx["dispatch_state"] = dispatch_state
    if shrink_excluded is not None:
        # #2651：收缩准入的 run 级可见性——被剔除设备与拒因随 run 存档，
        # 供结果页/审计回溯「这个窗口为什么少了设备」。
        run_ctx["admission_excluded_devices"] = shrink_excluded
    pr.run_context = run_ctx
    flag_modified(pr, "run_context")
    if pr.enqueued_at is not None:
        enqueued = pr.enqueued_at
        if enqueued.tzinfo is None:
            enqueued = enqueued.replace(tzinfo=timezone.utc)
        record_admission_queue_latency((now - enqueued).total_seconds())
    db.commit()
    logger.info(
        "plan_run_admitted plan_run=%d jobs=%d hosts=%d",
        run_id, len(device_ids), len(host_rows),
    )
    return True


# ── SAQ task: Phase A + Phase B + outcome routing ─────────────────────────────


async def plan_admission_task(ctx: dict, *, plan_run_id: int, attempt_id: str) -> None:
    """SAQ task owning one admission attempt end-to-end."""
    import asyncio

    def _host_ids() -> list[str]:
        with SessionLocal() as db:
            pr = db.get(PlanRun, plan_run_id)
            if (
                pr is None
                or pr.status != PlanRunStatus.PRECHECK.value
                or pr.admission_attempt_id != attempt_id
            ):
                return []
            return [
                row[0] for row in db.execute(
                    select(PlanRunHost.host_id)
                    .where(PlanRunHost.plan_run_id == plan_run_id)
                    .order_by(PlanRunHost.host_id)
                ).all()
            ]

    def _requeue(reason: str, blockers: list[dict]) -> None:
        with SessionLocal() as db:
            requeue_plan_run(db, plan_run_id, attempt_id, queue_reason=reason, blockers=blockers)

    def _fail(reason: str, detail: dict) -> None:
        with SessionLocal() as db:
            fail_plan_run_admission(db, plan_run_id, attempt_id, reason=reason, detail=detail)

    try:
        host_ids = await asyncio.to_thread(_host_ids)
        if not host_ids:
            logger.info("admission_task_skip_not_owner plan_run=%d", plan_run_id)
            return

        # Phase A0 — suite binding gate (ADR-0030 §3.3). DB + shared-storage
        # only, no locks and no RPC; runs before the (much slower) script
        # verify so a broken binding fails fast. Same fatality tier as
        # script_verify_failed: deterministic config fault, requeue cannot fix.
        def _suite_gate() -> None:
            from backend.services.suite_binding import collect_suite_gate_error

            with SessionLocal() as db:
                pr = db.get(PlanRun, plan_run_id)
                if (
                    pr is None
                    or pr.status != PlanRunStatus.PRECHECK.value
                    or pr.admission_attempt_id != attempt_id
                ):
                    return  # lost ownership between claim and here — skip
                error = collect_suite_gate_error(db, pr)
            if error:
                raise _FatalAdmission("suite_verify_failed", error)

        await asyncio.to_thread(_suite_gate)

        # Phase A0b — 退役预检（ADR-0038 D5/D5bis ④，#1805）。
        # 验收判据「prepare 与准入竞态」（182d4e-F7 场景表）：已 prepare 后才退役的
        # Run **不做 verify/SSH/物化**。退役事实一次只读 DB 查询即可判定——放在慢路径
        # （脚本 verify RPC + 漂移 push 回退）**之前**：命中即显式 HOST_RETIRED fatal
        # 收敛（快照/PlanRunHost 不删、不静默缩目标集合）。Phase B 分类器终检原样
        # 保留：A0b→B 窗口内才发生的退役（TOCTOU）仍由终检活读兜住——两点是同一
        # 判据的不同时刻，不是互替。sync.py 的守卫是「即便有旁路也不 SSH」的
        # 命名共享收口点（D5），与本预检分层存在。
        def _retire_gate() -> None:
            with SessionLocal() as db:
                pr = db.get(PlanRun, plan_run_id)
                if (
                    pr is None
                    or pr.status != PlanRunStatus.PRECHECK.value
                    or pr.admission_attempt_id != attempt_id
                ):
                    return  # lost ownership between claim and here — skip
                retired = [
                    row[0] for row in db.execute(
                        select(Host.id)
                        .join(PlanRunHost, PlanRunHost.host_id == Host.id)
                        .where(
                            PlanRunHost.plan_run_id == plan_run_id,
                            Host.retired_at.is_not(None),
                        )
                        .order_by(Host.id)
                    ).all()
                ]
            if retired:
                raise _FatalAdmission(
                    "HOST_RETIRED",
                    {
                        "hosts": [
                            {"host_id": hid, "reason": "host_retired"}
                            for hid in retired
                        ]
                    },
                )

        await asyncio.to_thread(_retire_gate)

        # Phase A — slow ops, zero DB locks held.
        await _verify_scripts_phase(plan_run_id, host_ids)

        # Phase B — the short admission transaction.
        def _admit() -> bool:
            with SessionLocal() as db:
                return admission_transaction(db, plan_run_id, attempt_id)

        await asyncio.to_thread(_admit)
    except _RetryableAdmission as exc:
        await asyncio.to_thread(_requeue, exc.queue_reason, exc.blockers)
    except _FatalAdmission as exc:
        await asyncio.to_thread(_fail, exc.reason, exc.detail)
    except Exception:
        # Unknown error: leave PRECHECK in place — the stale-PRECHECK reaper
        # (step 2) recovers it to QUEUED with attempt bookkeeping. Re-raise so
        # SAQ records the failure.
        logger.exception("admission_task_error plan_run=%d", plan_run_id)
        raise
