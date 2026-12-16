"""Agent Job 终态完成业务逻辑（#1520 垂直切片：agent_api complete 线）。

覆盖 ``/jobs/{job_id}/complete``：终态映射、fencing 回放幂等、UNKNOWN grace
late-complete、状态机迁移、watcher 摘要、lease 释放、聚合与 post_completion
入队。路由退化为 ``ok(await complete_agent_job(...))``。

共享的 ``get_valid_runtime_lease`` 亦下沉于此（heartbeat / extend_lock 经路由
re-export 继续使用）。``resume_expired_lease_for_recovery`` 复用
``agent_recovery``。
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.services.audit_writer import record_audit_async
from backend.core.metrics import (
    post_completion_enqueue_failed_total,
    record_disarm_result,
    record_reconciler_dirs_abandoned,
    record_reconciler_dirs_oversized_skipped,
    record_reconciler_skip_unchanged,
    record_watcher_capability,
    set_reconciler_unresolved_dirs,
    set_watcher_reconciler_present,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, LeaseType
from backend.models.host import Device
from backend.models.job import JobInstance, StepTrace
from backend.realtime.socketio_server import broadcast_run_job_update
from backend.services.aggregator import PlanAggregator
from backend.services.agent_recovery import resume_expired_lease_for_recovery
from backend.services.errors import BadRequest, Conflict, NotFound
from backend.agent.contracts.device_return import (
    DEBT_CLOSE_DISCHARGED,
    FAMILY_RETURN_RETURNED,
    RETURN_SOURCE_JOB,
)
from backend.services.device_return import (
    close_flash_integrity_debts_sync,
    handle_job_lease_release,
    try_apply_late_confirmed,
    verify_job_results,
)
from backend.services.disarm_derive import (
    _step_id_to_script,
    derive_disarm_results_from_traces,
)
from backend.services.state_machine import InvalidTransitionError, JobStateMachine

logger = logging.getLogger(__name__)


def _atomic_group_evidence_verified(evidence: Any) -> tuple[bool, str]:
    """Return (ok, reason). Empty / unverified evidence must not clear flash_integrity."""
    if not isinstance(evidence, dict) or not evidence:
        return False, "atomic_group_evidence_empty"
    members = evidence.get("members")
    if not isinstance(members, list) or not members:
        return False, "atomic_group_evidence_members_missing"
    for member in members:
        if not isinstance(member, dict):
            continue
        if member.get("success") is True and not member.get("skipped"):
            return True, ""
        if member.get("success") is True and member.get("skip_satisfies_delivery") is True:
            return True, ""
        delivery = member.get("delivery_evidence")
        if isinstance(delivery, dict) and (
            delivery.get("target_version") or delivery.get("observed_version")
        ):
            return True, ""
    return False, "atomic_group_evidence_unverified"


def _close_flash_on_atomic_delivery(
    sync_db,
    job: JobInstance,
    *,
    evidence: Any = None,
) -> str | None:
    """Close flash_integrity only when atomic_group evidence is verified (C15.2).

    Returns a machine-readable skip reason when the barrier is left open; None
    when the debt was closed.
    """
    ok, reason = _atomic_group_evidence_verified(evidence)
    if not ok:
        logger.warning(
            "flash_integrity_close_skipped job=%s device=%s reason=%s",
            job.id, job.device_id, reason,
        )
        return reason
    close_flash_integrity_debts_sync(
        sync_db,
        device_id=job.device_id,
        job_id=job.id,
        target_state=FAMILY_RETURN_RETURNED,
        source=RETURN_SOURCE_JOB,
        closed_reason=DEBT_CLOSE_DISCHARGED,
    )
    return None

_TERMINAL = {
    JobStatus.COMPLETED.value,
    JobStatus.FAILED.value,
    JobStatus.ABORTED.value,
}


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_RUN_TO_JOB: Dict[str, JobStatus] = {
    "RUNNING":   JobStatus.RUNNING,
    "FINISHED":  JobStatus.COMPLETED,
    "COMPLETED": JobStatus.COMPLETED,
    "FAILED":    JobStatus.FAILED,
    "CANCELED":  JobStatus.ABORTED,
    "CANCELLED": JobStatus.ABORTED,
    "ABORTED":   JobStatus.ABORTED,
}


# ── #3723 U2 / ADR-0061 D4：解除结果落库与兼容推导 ──────────────────────────
# 推导实现见 disarm_derive（与 device_return 共享，避免 C5 环依赖）。
# derive_disarm_results_from_traces 由此模块再导出，保持既有导入路径稳定。


def normalize_disarm_results(raw: Any) -> Optional[Dict[str, Dict[str, Any]]]:
    """Accept Agent-reported disarm_results; return None when absent/empty/invalid."""
    if not isinstance(raw, dict) or not raw:
        return None
    out: Dict[str, Dict[str, Any]] = {}
    for family, entry in raw.items():
        if not isinstance(family, str) or not family:
            continue
        if isinstance(entry, str):
            out[family] = {
                "result": entry,
                "step_id": "",
                "exit_code": None,
                "readback_summary": "",
            }
            continue
        if not isinstance(entry, dict):
            continue
        result = entry.get("result")
        if not isinstance(result, str) or not result:
            continue
        out[family] = {
            "result": result,
            "step_id": str(entry.get("step_id") or ""),
            "exit_code": entry.get("exit_code"),
            "readback_summary": str(entry.get("readback_summary") or ""),
            **({"reason": entry["reason"]} if entry.get("reason") else {}),
            **({"evidence": entry["evidence"]} if isinstance(entry.get("evidence"), dict) else {}),
        }
    return out or None


def apply_disarm_results(job: JobInstance, results: Dict[str, Dict[str, Any]]) -> None:
    """Persist disarm_results on the job and count metrics. Never touch status_reason."""
    job.disarm_results = results
    for family, entry in results.items():
        record_disarm_result(family, entry.get("result") or "unknown")


class _RunCompleteIn(BaseModel):
    update: Dict[str, Any]
    artifact: Optional[Dict[str, Any]] = None
    # Watcher 摘要回填（来自 Agent JobSession.summary.to_complete_payload）
    # 字段形态参考 backend/agent/contracts/watcher_contracts.py WatcherSummaryPayload
    # 可选：watcher_id / watcher_started_at / watcher_stopped_at / watcher_capability / log_signal_count / watcher_stats
    watcher_summary: Optional[Dict[str, Any]] = None
    # ADR-0061 D4 / #3723 §3.3 U2：按专项解除结果；缺失时控制面从 teardown trace 推导
    disarm_results: Optional[Dict[str, Any]] = None
    fencing_token: str  # ADR-0019 Phase 2b: 必填


async def get_valid_runtime_lease(
    db: AsyncSession,
    job: JobInstance,
    fencing_token: str,
    allowed_job_statuses: set[str] | None = None,
) -> Optional[DeviceLease]:
    """Validate runtime lease for token-gated operations (Phase 4b).

    Returns the valid ACTIVE lease, or None if any check fails.
    Checks (all must pass):
      1. ACTIVE lease exists for (device_id, job_id, JOB)
      2. fencing_token matches
      3. expires_at > now (B: expired lease rejects all runtime ops)
      4. job.status == RUNNING (C: whitelist, not blacklist)
    """
    now = datetime.now(timezone.utc)
    lease = (await db.execute(
        select(DeviceLease).where(
            DeviceLease.device_id == job.device_id,
            DeviceLease.job_id == job.id,
            DeviceLease.lease_type == LeaseType.JOB.value,
            DeviceLease.status == LeaseStatus.ACTIVE.value,
        )
    )).scalars().first()

    if lease is None:
        return None
    if lease.fencing_token != fencing_token:
        return None
    # B: expired lease rejects all runtime operations
    expires_at = _as_utc(lease.expires_at)
    if expires_at is None or expires_at <= now:
        return None
    # C: only RUNNING jobs may perform runtime operations
    allowed_statuses = allowed_job_statuses or {JobStatus.RUNNING.value}
    if job.status not in allowed_statuses:
        return None
    return lease

def apply_watcher_summary(job: JobInstance, summary: Dict[str, Any]) -> None:
    """把 Agent 回传的 watcher_summary 回填到 JobInstance 字段。

    字段来源契约：backend/agent/contracts/watcher_contracts.py WatcherSummaryPayload
    只在 summary 非空字段存在时覆写，保持旧字段。
    """
    started = summary.get("watcher_started_at")
    if started:
        try:
            job.watcher_started_at = datetime.fromisoformat(started.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            logger.warning("watcher_summary.watcher_started_at invalid: %r", started)

    stopped = summary.get("watcher_stopped_at")
    if stopped:
        try:
            job.watcher_stopped_at = datetime.fromisoformat(stopped.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            logger.warning("watcher_summary.watcher_stopped_at invalid: %r", stopped)

    capability = summary.get("watcher_capability")
    if capability:
        job.watcher_capability = str(capability)[:32]

    # log_signal_count 由 /log-signals 端点累加，这里不覆写
    # 但若 Agent 侧有权威计数（watcher_summary.log_signal_count），作为下限同步
    count = summary.get("log_signal_count")
    if isinstance(count, int) and count > (job.log_signal_count or 0):
        job.log_signal_count = count

def bridge_reconciler_metrics(host_id: Optional[str], summary: Dict[str, Any]) -> None:
    """M0/Task2: 把 Agent 进程内的 reconciler 计数桥接到中心 /metrics。

    Agent 没有独立的 Prometheus /metrics 暴露面,reconciler 的
    `reconciler_skip_unchanged_total` 只在 Agent 进程的本地 registry 自增、永不被抓取。
    为让 M4 监控盘可见,Agent 通过 complete 通道带出整个 Job 生命周期累计的
    `reconciler_stats.ticks_skipped_unchanged`,后端在 Job *首次*进入终态时一次性
    按该累计值自增中心计数器(每个 Job 仅贡献一次 → 计数器单调正确)。

    `reconciler_burst_mode_active` 是运行期实时 gauge(Job 结束时恒为 0),无法通过
    终态快照有意义地带出 → 仍仅 Agent 进程内,详见 §2.3 文档说明。
    """
    # #2394③：在位标记与 stats 字典无关（MTK/UNISOC 通用），先于门禁处理。
    presence = str(summary.get("platform_reconciler") or "").strip()
    if presence:
        set_watcher_reconciler_present(str(host_id or "unknown"), presence.split(":", 1)[0])

    stats = summary.get("reconciler_stats")
    if not isinstance(stats, dict):
        return
    skipped = stats.get("ticks_skipped_unchanged")
    if isinstance(skipped, int) and skipped > 0:
        record_reconciler_skip_unchanged(str(host_id or "unknown"), amount=skipped)

    # #2394①：UNISOC 专属可见面。三个字段 MTK 路恒 0（共享 ReconcilerStats），
    # 无门禁地桥接会把「MTK 完成」误刷成「UNISOC 全清」——以 presence 平台段把关。
    if not presence.upper().startswith("UNISOC"):
        return
    host = str(host_id or "unknown")
    abandoned = stats.get("dirs_abandoned")
    if isinstance(abandoned, int) and abandoned > 0:
        record_reconciler_dirs_abandoned(host, amount=abandoned)
    oversized = stats.get("dirs_oversized_skipped")
    if isinstance(oversized, int) and oversized > 0:
        record_reconciler_dirs_oversized_skipped(host, amount=oversized)
    unresolved = stats.get("unresolved_dirs")
    if isinstance(unresolved, int) and unresolved >= 0:
        set_reconciler_unresolved_dirs(host, unresolved)

async def complete_agent_job(
    db: AsyncSession,
    job_id: int,
    payload: _RunCompleteIn,
) -> dict:
    """Transition job to a terminal status."""
    job = (await db.execute(
        select(JobInstance)
        .where(JobInstance.id == job_id)
        .with_for_update()
    )).scalars().first()
    if job is None:
        raise NotFound("job not found")

    raw = str(payload.update.get("status", "FAILED")).strip().upper()
    # #779: 未知状态串不得经 .get(..., FAILED) 伪装成真实失败。
    if raw not in _RUN_TO_JOB:
        raise BadRequest({
            "code": "INVALID_TERMINAL_STATUS",
            "requested_status": raw,
        })
    target = _RUN_TO_JOB[raw]
    if target not in {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.ABORTED}:
        raise BadRequest({
            "code": "INVALID_TERMINAL_STATUS",
            "requested_status": raw,
        })

    completion_fact = {
        "update": payload.update,
        "artifact": payload.artifact,
        "watcher_summary": payload.watcher_summary,
        "disarm_results": payload.disarm_results,
    }
    payload_digest = hashlib.sha256(
        json.dumps(
            completion_fact,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    # Terminal replay is strictly read-only.  Validate against the historical
    # lease token so a stale/cross-host Agent cannot rewrite completion facts.
    already_terminal = job.status in _TERMINAL
    if already_terminal:
        historical_lease = (await db.execute(
            select(DeviceLease)
            .where(
                DeviceLease.device_id == job.device_id,
                DeviceLease.job_id == job.id,
                DeviceLease.lease_type == LeaseType.JOB.value,
            )
            .order_by(DeviceLease.id.desc())
        )).scalars().first()
        if historical_lease is None:
            # #3723 §3.6.7 第 1 条（v1.7.10）：JOB 租约被 U3 原地转换成欠账
            # 租约后，历史 JOB 租约行不再存在（job_id 已清空），原令牌无从核对。
            # 此时改以「已接受终态载荷的摘要」识别**只读重放**：摘要一致 → 返回
            # 200，不改任何事实、不记 stale_job_completion_rejected；摘要不一致 →
            # 沿用现行规则（先迟到 confirmed，不满足再 409）。摘要为空（历史 job
            # 未留摘要）时同样按现行规则处理，不放宽旧令牌约束。
            accepted_digest = job.terminal_payload_digest
            if accepted_digest and secrets.compare_digest(
                accepted_digest, payload_digest,
            ):
                current_status = job.status
                await db.rollback()
                return {
                    "job_id": job_id,
                    "status": current_status,
                    "idempotent": True,
                }
        if (
            historical_lease is None
            or historical_lease.fencing_token != payload.fencing_token
        ):
            # D5.6 / §3.4.1 #4: after JOB→debt conversion the historical JOB
            # lease row is gone (in-place type change). Allow late *confirmed*
            # only when open debt rows store the original fencing token.
            late = await try_apply_late_confirmed(
                db,
                device_id=job.device_id,
                job_id=job.id,
                fencing_token=payload.fencing_token,
                disarm_results=payload.disarm_results,
            )
            if late is not None and late.get("ok"):
                if late.get("idempotent"):
                    current_status = job.status
                    await db.rollback()
                    return {
                        "job_id": job_id,
                        "status": current_status,
                        "late_confirmed": late,
                        "idempotent": True,
                    }
                await record_audit_async(
                    db,
                    action="job_late_confirmed_debt_closed",
                    resource_type="job_instance",
                    resource_id=job.id,
                    details={
                        "plan_run_id": job.plan_run_id,
                        "current_status": job.status,
                        "closed_count": late.get("closed_count"),
                        "debt_lease_released": late.get("debt_lease_released"),
                        "open_debt_count": late.get("open_debt_count"),
                    },
                    username="agent",
                )
                await db.commit()
                return {
                    "job_id": job_id,
                    "status": job.status,
                    "late_confirmed": late,
                }
            current_status = job.status
            await record_audit_async(
                db,
                action="stale_job_completion_rejected",
                resource_type="job_instance",
                resource_id=job.id,
                details={
                    "plan_run_id": job.plan_run_id,
                    "current_status": current_status,
                    "reason": "historical_fencing_token_mismatch",
                },
                username="agent",
            )
            await db.commit()
            raise Conflict({
                "code": "STALE_COMPLETION_TOKEN",
                "current_status": current_status,
            })
        expected_digest = job.terminal_payload_digest
        if expected_digest is None:
            historical_trace = (await db.execute(
                select(StepTrace).where(
                    StepTrace.job_id == job_id,
                    StepTrace.step_id == "__job__",
                    StepTrace.event_type == "RUN_COMPLETE",
                )
            )).scalars().first()
            if historical_trace is not None and historical_trace.output:
                try:
                    historical_fact = json.loads(historical_trace.output)
                    current_legacy_fact = {
                        "update": payload.update,
                        "artifact": payload.artifact,
                    }
                    expected_digest = hashlib.sha256(
                        json.dumps(
                            historical_fact,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest()
                    replay_digest = hashlib.sha256(
                        json.dumps(
                            current_legacy_fact,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest()
                except (TypeError, ValueError, json.JSONDecodeError):
                    replay_digest = ""
            else:
                replay_digest = ""
        else:
            replay_digest = payload_digest
        if not expected_digest or not secrets.compare_digest(
            expected_digest, replay_digest,
        ):
            current_status = job.status
            await record_audit_async(
                db,
                action="terminal_payload_conflict",
                resource_type="job_instance",
                resource_id=job.id,
                details={
                    "plan_run_id": job.plan_run_id,
                    "current_status": current_status,
                    "expected_digest": expected_digest,
                    "received_digest": replay_digest or payload_digest,
                },
                username="agent",
            )
            await db.commit()
            raise Conflict({
                "code": "TERMINAL_PAYLOAD_CONFLICT",
                "current_status": current_status,
            })
        current_status = job.status
        await db.rollback()
        return {"job_id": job_id, "status": current_status, "idempotent": True}
    else:
        initial_status = job.status
        prior_status_reason = str(getattr(job, "status_reason", None) or "").strip() or None
        recovered_from_unknown = False
        valid_lease = None
        if job.status == JobStatus.UNKNOWN.value:
            # Explicit late-terminal reconciliation: a matching grace-held
            # token may atomically restore UNKNOWN→RUNNING before completion.
            # This preserves the terminal outbox fact without adding the
            # forbidden UNKNOWN→COMPLETED edge to the state machine.
            # I5 / #3723 §3.4.4：Job（函数入口已锁）→ Device → Lease
            await db.execute(
                select(Device)
                .where(Device.id == job.device_id)
                .with_for_update()
            )
            candidate = (await db.execute(
                select(DeviceLease)
                .where(
                    DeviceLease.device_id == job.device_id,
                    DeviceLease.job_id == job.id,
                    DeviceLease.lease_type == LeaseType.JOB.value,
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
                .with_for_update()
            )).scalars().first()
            if (
                candidate is not None
                and secrets.compare_digest(
                    candidate.fencing_token, payload.fencing_token,
                )
                and await resume_expired_lease_for_recovery(
                    db,
                    candidate,
                    job,
                    candidate.agent_instance_id,
                    datetime.now(timezone.utc),
                )
            ):
                JobStateMachine.transition(
                    job, JobStatus.RUNNING, "late_completion_recovery",
                )
                recovered_from_unknown = True
                valid_lease = candidate
        if valid_lease is None:
            valid_lease = await get_valid_runtime_lease(
                db, job, payload.fencing_token,
            )
        if valid_lease is None:
            raise Conflict({
                "code": "INVALID_OR_EXPIRED_FENCING_TOKEN",
                "current_status": job.status,
            })

    transition_from_status = job.status
    try:
        JobStateMachine.transition(job, target, payload.update.get("error_message") or "")
    except InvalidTransitionError as exc:
        raise Conflict({
            "code": "INVALID_JOB_TRANSITION",
            "message": str(exc),
            "current_status": job.status,
            "requested_status": target.value,
        }) from exc

    # 持久化一次性完成快照（log_summary + artifact），为新链路报告读取提供数据闭环。
    snapshot = {
        "update": payload.update,
        "artifact": payload.artifact,
    }
    snapshot_output = json.dumps(snapshot, ensure_ascii=False)
    now_ts = datetime.now(timezone.utc)
    # 与上面的 JobStateMachine.transition 合并到同一次 autoflush，避免两次 UPDATE job_instance。
    job.ended_at = now_ts
    job.terminal_payload_digest = payload_digest
    existing_snapshot = (
        await db.execute(
            select(StepTrace).where(
                StepTrace.job_id == job_id,
                StepTrace.step_id == "__job__",
                StepTrace.event_type == "RUN_COMPLETE",
            )
        )
    ).scalars().first()
    if existing_snapshot is None:
        db.add(
            StepTrace(
                job_id=job_id,
                step_id="__job__",
                stage="post_process",
                status=target.value,
                event_type="RUN_COMPLETE",
                output=snapshot_output,
                error_message=payload.update.get("error_message"),
                trace_event_id=f"terminal:{job_id}:{payload_digest}",
                original_ts=now_ts,
                created_at=now_ts,
            )
        )

    # Watcher 摘要回填（来自 Agent JobSession.summary.to_complete_payload）
    # 字段契约见 backend/agent/contracts/watcher_contracts.py WatcherSummaryPayload
    if payload.watcher_summary:
        apply_watcher_summary(job, payload.watcher_summary)

    # ADR-0061 D4 / #3723 §3.3 U2：解除结果落库（不得写入 status_reason）
    reported = normalize_disarm_results(payload.disarm_results)
    if reported is None or reported:
        if _step_id_to_script(job.pipeline_def):
            existing_traces = (
                await db.execute(
                    select(StepTrace)
                    .where(StepTrace.job_id == job_id)
                    .order_by(
                        StepTrace.original_ts.asc().nulls_last(),
                        StepTrace.id.asc(),
                    )
                )
            ).scalars().all()
            derived = derive_disarm_results_from_traces(job.pipeline_def, existing_traces)
        else:
            derived = {}
        if reported:
            reported = await db.run_sync(lambda sync_db: verify_job_results(
                sync_db, job, reported, derived, token_valid=True,
            ))
        else:
            reported = derived
    if reported:
        apply_disarm_results(job, reported)

    # ADR-0052 D5（#3244）：原「ABORTED 分支逐 Job 读改写
    # run_context.abort_requested.acknowledged_job_ids」已删除——ACK 语义由
    # Job 终态推导（全仓无消费方；abort 入口的初始空数组与保留合并仍在
    # plan_run_abort，历史 JSON 不动）。R523 对照：ABORTED 波里每条终态曾
    # 在此额外排队一次 plan_run 行锁 + 数组重写。

    if job.status in _TERMINAL:
        # M0/Task2: 仅在首次终态桥接 reconciler 计数,避免 outbox 重试重复计数。
        if payload.watcher_summary:
            bridge_reconciler_metrics(job.host_id, payload.watcher_summary)
            # M4/T4-2: 终态时按 watcher_capability 自增一次(覆盖率监控盘);
            # 与 reconciler 桥接同处 not-already_terminal 守卫内,每 Job 仅计一次。
            record_watcher_capability(job.watcher_capability or "unknown")
        # ADR-0061 D5 / #3723 U3：JOB 租约经统一欠账入口处理（可能转换为欠账租约）。
        update_fields = payload.update if isinstance(payload.update, dict) else {}
        flash_integrity_skip_reason: str | None = None
        if update_fields.get("atomic_group_completed") is True:
            evidence = update_fields.get("atomic_group_evidence")
            flash_integrity_skip_reason = await db.run_sync(
                lambda sync_db, ev=evidence: _close_flash_on_atomic_delivery(
                    sync_db, job, evidence=ev,
                ),
            )
        lease_outcome = await handle_job_lease_release(
            db, device_id=job.device_id, job_id=job_id, job=job,
        )
        if not lease_outcome.released and not lease_outcome.converted_to_debt:
            logger.warning(
                "device_return_lease_miss device=%s job=%s open=%s",
                job.device_id, job_id, lease_outcome.open_debt_count,
            )
        await db.flush()
        audit_details: Dict[str, Any] = {
            "plan_run_id": job.plan_run_id,
            "from_status": transition_from_status,
            "to_status": target.value,
            "payload_digest": payload_digest,
            "lease_released": bool(lease_outcome.released),
            "lease_converted_to_debt": bool(lease_outcome.converted_to_debt),
            "open_debt_count": lease_outcome.open_debt_count,
        }
        prior_reason_lower = prior_status_reason.lower() if prior_status_reason else ""
        if (
            recovered_from_unknown
            or initial_status == JobStatus.UNKNOWN.value
            or "unknown" in prior_reason_lower
            or prior_reason_lower == "late_completion_recovery"
        ):
            audit_details["recovered_from_unknown"] = True
        if prior_status_reason:
            audit_details["prior_status_reason"] = prior_status_reason
        if flash_integrity_skip_reason:
            # C15.2：空/未核验 evidence 不得清偿 flash_integrity；原因写入审计可见。
            audit_details["flash_integrity_close_skipped"] = flash_integrity_skip_reason
        await record_audit_async(
            db,
            action="job_terminalized",
            resource_type="job_instance",
            resource_id=job.id,
            details=audit_details,
            username="agent",
        )
        await PlanAggregator.on_job_terminal(job, db)

    await db.commit()

    if job.status in _TERMINAL:
        # ── SocketIO push: job completed/failed → notify PlanRun subscribers ──
        # 父 Run 的 `plan_run_status` 不在此处发：ADR-0052 D1 后终态由聚合者异步判定，
        # 提交后立即读父行恒非终态（dead code）；统一由 plan_run_finalization
        # 在父终态 commit 后补发（#3384）。
        await broadcast_run_job_update(job.plan_run_id, job_id, job.status)

        try:
            from backend.core.task_queue import get_queue
            from saq import Job as SaqJob

            await get_queue().enqueue(
                SaqJob(
                    function="post_completion_task",
                    kwargs={"job_id": job_id},
                    key=f"pc:{job_id}",
                    timeout=120,
                    retries=3,
                    retry_delay=5.0,
                    retry_backoff=True,
                )
            )
        except Exception as e:
            post_completion_enqueue_failed_total.inc()
            logger.error("post_completion enqueue failed for job %d: %s", job_id, e)

    return {"job_id": job_id, "status": job.status}

# 路由 / 既有测试用的私有名别名。
_get_valid_runtime_lease = get_valid_runtime_lease
_apply_watcher_summary = apply_watcher_summary
_bridge_reconciler_metrics = bridge_reconciler_metrics
