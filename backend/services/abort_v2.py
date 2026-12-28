"""V2-S4 U2 纯异步分级 force 中止服务（ADR-0073 D5 / ADR-0074 D5 / #4576 I3）。

核心纪律：
1. 零同步 DB 依赖（仅 AsyncSession），不 import FastAPI/Starlette（C1/C2）；
2. 单异步事务严格按 ``PlanRun → JobInstance → V2JobStreamState → Device → DeviceLease`` 锁序；
3. 持有 DB 行锁期间绝不执行 NATS 网络 I/O（提交后再发布 AbortCommand）；
4. V2 ``PENDING`` 双子态分流：
   - 仍在 ``run_context["v2_dispatch_outbox"]`` 的未发布子集：原子 pop outbox、置
     ``ABORTED``、释放 ACTIVE ``DeviceLease(JOB)``、收敛预种 ``V2JobStreamState`` 并写
     ``PlanRunPendingAggregation``；
   - 已派发的 Stage 1/2 ``PENDING`` 与 Stage 3–5 ``RUNNING``：**绝不直接改终态或撕裂租约**
     （ADR-0073 D5.2），只写 ``run_context["abort_requested"]``，提交后仅对持有非零有效
     ``(execution_epoch, lease_fencing_token)`` 的作业发布 Protobuf ``AbortCommand``。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import time
import uuid
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from backend.api.schemas.abort_v2 import V2AbortPlanRunOut
from backend.core.job_timeout_config import ABORT_ACK_GRACE_SECONDS
from backend.core.nats_bus import (
    NatsBus,
    NatsBusError,
    get_nats_bus,
    is_nats_enabled,
    is_nats_ready,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.models.device_lease import DeviceLease
from backend.models.host import Device
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.network_session import (
    ACTIVE_NETWORK_SESSION_STATUSES,
    DeviceNetworkSession,
)
from backend.models.plan_run import PlanRun
from backend.services.admission_v2 import classify_plan_run_engine
from backend.services.audit_writer import record_audit_async
from backend.services.job_terminalization import on_job_terminal
from backend.services.network_return import settle_job_network_session_async
from backend.services.telemetry_kv import _derive_device_business_status, encode_kv_segment

logger = logging.getLogger(__name__)

_TERMINAL_PLAN_RUN_STATUSES = frozenset(
    {
        PlanRunStatus.SUCCESS.value,
        PlanRunStatus.PARTIAL_SUCCESS.value,
        PlanRunStatus.FAILED.value,
    }
)
_TERMINAL_JOB_STATUSES = frozenset(
    {
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.ABORTED.value,
    }
)
_ACTIVE_JOB_STATUSES = (
    JobStatus.PENDING.value,
    JobStatus.RUNNING.value,
    JobStatus.UNKNOWN.value,
)
_CANCEL_BEFORE_DISPATCH_DETAIL = "cancelled_before_dispatch"


class AbortV2Error(Exception):
    """V2 abort 被拒绝（路由层翻译为 HTTPException）。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        *,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.code = str(code)
        self.detail = str(detail)
        self.payload = payload


def abort_command_subject(host_id: str) -> str:
    """Agent AbortCommand 主题：``stp.commands.host.<encoded-host>.abort``。"""
    return f"stp.commands.host.{encode_kv_segment(str(host_id))}.abort"


def _build_abort_command(
    *,
    plan_run_id: int,
    job_id: int,
    device_serial: str,
    execution_epoch: int,
    lease_fencing_token: int,
    force: bool,
    skip_disarm: bool,
    disarm_timeout_seconds: int,
    operator: str,
    reason: str,
    now_ms: int,
) -> tuple[str, bytes]:
    """构造单个作业的 Envelope(AbortCommand) 返回 (command_id, payload)."""
    command_id = (
        f"abort-{int(plan_run_id)}-{int(job_id)}-e{int(execution_epoch)}-"
        f"t{int(lease_fencing_token)}-{uuid.uuid4().hex[:8]}"
    )
    cmd = agent_v2_pb2.AbortCommand(
        command_id=command_id,
        plan_run_id=int(plan_run_id),
        job_id=int(job_id),
        device_serial=str(device_serial or ""),
        execution_epoch=int(execution_epoch),
        lease_fencing_token=int(lease_fencing_token),
        force=bool(force),
        disarm_timeout_seconds=int(disarm_timeout_seconds),
        skip_disarm=bool(skip_disarm),
        operator=str(operator or ""),
        reason=str(reason or ""),
        issued_at_unix_ms=int(now_ms),
    )
    env = agent_v2_pb2.Envelope(
        schema_version=2,
        trace_id=command_id,
        emitted_at_unix_ms=int(now_ms),
        abort_command=cmd,
    )
    return command_id, env.SerializeToString()


def _existing_requested_ids(existing_abort: dict[str, Any]) -> list[int]:
    out: list[int] = []
    raw = existing_abort.get("requested_job_ids")
    if isinstance(raw, list):
        for item in raw:
            try:
                out.append(int(item))
            except (TypeError, ValueError):
                continue
    return out


def _positive_timeout_or(value: Any, fallback: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return int(fallback)
    return parsed if parsed > 0 else int(fallback)


def _stream_state_snapshot(state: Optional[V2JobStreamState]) -> tuple[int, int, Optional[str]]:
    if state is None:
        return 0, 0, None
    return (
        int(state.execution_epoch or 0),
        int(state.lease_fencing_token or 0),
        state.terminal_status,
    )


async def _reset_device_status_if_no_active_lease(
    db: AsyncSession,
    device: Optional[Device],
) -> None:
    """Set A 释租后：无残留 ACTIVE 租约时按心跳三态复位 BUSY 设备。"""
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


async def abort_plan_run_v2(
    db: AsyncSession,
    *,
    plan_run_id: int,
    force: bool = False,
    skip_disarm: bool = False,
    disarm_timeout_seconds: int = 30,
    reason: Optional[str] = None,
    operator: Optional[str] = None,
    user_id: Optional[int] = None,
    request: Optional[Any] = None,
    bus: Optional[NatsBus] = None,
    now: Optional[datetime] = None,
) -> V2AbortPlanRunOut:
    """执行 V2 分级 force 中止：单事务分流 DB 变更，提交后再发 NATS AbortCommand。"""
    started = time.perf_counter()
    if skip_disarm and not force:
        raise AbortV2Error(
            422,
            "INVALID_SKIP_DISARM",
            "skip_disarm=true is only allowed when force=true",
        )
    if int(disarm_timeout_seconds) < 5 or int(disarm_timeout_seconds) > 30:
        raise AbortV2Error(
            422,
            "INVALID_DISARM_TIMEOUT",
            "disarm_timeout_seconds must be between 5 and 30",
        )

    now_dt = now or datetime.now(timezone.utc)
    reason_text = (reason or "").strip() or "aborted_by_user"
    operator_text = str(operator or "")

    # 0) 单 Run 引擎判定（tree_mode=False 语义：仅传 plan_run_id，绝不受根树 mixed 影响）
    pr_peek = await db.get(PlanRun, int(plan_run_id))
    if pr_peek is None:
        raise AbortV2Error(404, "PLAN_RUN_NOT_FOUND", f"PlanRun {plan_run_id} not found")
    engine = await classify_plan_run_engine(db, plan_run_id=int(plan_run_id))
    if engine == "v1" or pr_peek.status in (
        PlanRunStatus.QUEUED.value,
        PlanRunStatus.PRECHECK.value,
    ):
        raise AbortV2Error(
            409,
            "V2_ABORT_USE_V1_ENDPOINT",
            "PlanRun is pure V1 or has not entered Phase B; use POST /api/v1/plan-runs/{id}/abort",
            payload={
                "plan_run_id": int(plan_run_id),
                "execution_engine": engine,
                "status": pr_peek.status,
            },
        )
    if pr_peek.status in _TERMINAL_PLAN_RUN_STATUSES:
        raise AbortV2Error(
            409,
            "PLAN_RUN_ALREADY_TERMINAL",
            f"PlanRun {plan_run_id} is already terminal: {pr_peek.status}",
            payload={"plan_run_id": int(plan_run_id), "status": pr_peek.status},
        )

    aborted_jobs: list[int] = []
    requested_active_ids: list[int] = []
    skipped_jobs: list[dict[str, Any]] = []
    command_jobs: list[dict[str, Any]] = []
    status_after = str(pr_peek.status)

    # 1) 单异步事务：PlanRun → JobInstance → V2JobStreamState → DeviceLease
    try:
        pr = (
            await db.execute(
                select(PlanRun)
                .where(PlanRun.id == int(plan_run_id))
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if pr is None:
            await db.rollback()
            raise AbortV2Error(404, "PLAN_RUN_NOT_FOUND", f"PlanRun {plan_run_id} not found")
        if pr.status in _TERMINAL_PLAN_RUN_STATUSES:
            await db.rollback()
            raise AbortV2Error(
                409,
                "PLAN_RUN_ALREADY_TERMINAL",
                f"PlanRun {plan_run_id} is already terminal: {pr.status}",
                payload={"plan_run_id": int(plan_run_id), "status": pr.status},
            )
        if pr.status in (PlanRunStatus.QUEUED.value, PlanRunStatus.PRECHECK.value):
            await db.rollback()
            raise AbortV2Error(
                409,
                "V2_ABORT_USE_V1_ENDPOINT",
                "PlanRun has not entered Phase B; use POST /api/v1/plan-runs/{id}/abort",
                payload={
                    "plan_run_id": int(plan_run_id),
                    "execution_engine": engine,
                    "status": pr.status,
                },
            )

        jobs = (
            await db.execute(
                select(JobInstance)
                .where(JobInstance.plan_run_id == int(plan_run_id))
                .order_by(JobInstance.id)
                .with_for_update()
            )
        ).scalars().all()
        job_ids = [int(job.id) for job in jobs]

        run_ctx = dict(pr.run_context or {})
        outbox_raw = run_ctx.get("v2_dispatch_outbox")
        outbox_items = list(outbox_raw) if isinstance(outbox_raw, list) else []
        outbox_ids: set[int] = set()
        for item in outbox_items:
            if isinstance(item, dict) and item.get("job_id") is not None:
                try:
                    outbox_ids.add(int(item["job_id"]))
                except (TypeError, ValueError):
                    continue

        # V2JobStreamState：整批无锁读用于判定；仅对未发布子集按锁序 FOR UPDATE 锁定
        states_by_job: dict[int, V2JobStreamState] = {}
        if job_ids:
            state_rows = (
                await db.execute(
                    select(V2JobStreamState).where(V2JobStreamState.job_id.in_(job_ids))
                )
            ).scalars().all()
            states_by_job = {int(row.job_id): row for row in state_rows}

        unpublished_jobs = [
            job
            for job in jobs
            if job.status == JobStatus.PENDING.value and int(job.id) in outbox_ids
        ]
        unpublished_ids = {int(job.id) for job in unpublished_jobs}
        if unpublished_ids:
            locked_states = (
                await db.execute(
                    select(V2JobStreamState)
                    .where(V2JobStreamState.job_id.in_(sorted(unpublished_ids)))
                    .order_by(V2JobStreamState.id)
                    .with_for_update()
                )
            ).scalars().all()
            for row in locked_states:
                states_by_job[int(row.job_id)] = row

        # I5 共偏序：在 DeviceLease 之前按 Device.id ASC 预锁本批目标设备。
        device_ids = sorted(
            {int(job.device_id) for job in jobs if job.device_id is not None}
        )
        devices_by_id: dict[int, Device] = {}
        if device_ids:
            device_rows = (
                await db.execute(
                    select(Device)
                    .where(Device.id.in_(device_ids))
                    .order_by(Device.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars().all()
            devices_by_id = {int(dev.id): dev for dev in device_rows}

        # H2 / I5：在 DeviceLease 之前按 id ASC 预锁未发布作业的活跃网络会话
        # （锁序 Device → DeviceNetworkSession → DeviceLease）。
        if unpublished_ids:
            (
                await db.execute(
                    select(DeviceNetworkSession)
                    .where(
                        DeviceNetworkSession.job_instance_id.in_(sorted(unpublished_ids)),
                        DeviceNetworkSession.source == "job",
                        DeviceNetworkSession.status.in_(ACTIVE_NETWORK_SESSION_STATUSES),
                    )
                    .order_by(DeviceNetworkSession.id)
                    .with_for_update()
                )
            ).scalars().all()

        leases_by_job: dict[int, DeviceLease] = {}
        if job_ids:
            lease_rows = (
                await db.execute(
                    select(DeviceLease)
                    .where(
                        DeviceLease.job_id.in_(job_ids),
                        DeviceLease.status == LeaseStatus.ACTIVE.value,
                    )
                    .order_by(DeviceLease.id)
                    .with_for_update()
                )
            ).scalars().all()
            for lease in lease_rows:
                if lease.job_id is not None:
                    leases_by_job[int(lease.job_id)] = lease

        # ── (a) 未发布子集：原子 pop outbox + 内联终态化 + 释放租约 + 收敛流状态 ──
        if outbox_items:
            run_ctx.pop("v2_dispatch_outbox", None)
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            dispatch_state["status"] = "cancelled"
            dispatch_state["last_error"] = f"cancelled_by_v2_abort:{reason_text}"
            run_ctx["dispatch_state"] = dispatch_state

        jobs_to_terminalize: list[JobInstance] = []
        released_device_ids: list[int] = []
        for job in unpublished_jobs:
            jid = int(job.id)
            job.status = JobStatus.ABORTED.value
            job.status_reason = reason_text
            job.execution_state = None
            job.ended_at = now_dt
            job.updated_at = now_dt

            lease = leases_by_job.get(jid)
            if (
                lease is not None
                and lease.lease_type == LeaseType.JOB.value
                and lease.status == LeaseStatus.ACTIVE.value
                and (lease.job_id is None or int(lease.job_id) == jid)
            ):
                lease.status = LeaseStatus.RELEASED.value
                lease.released_at = now_dt
                released_device_ids.append(int(job.device_id))

            # H2：释放未发布 WiFi 作业残留的 RESERVED DeviceNetworkSession
            # （同事务；按已预锁的 Device → DeviceNetworkSession → DeviceLease 锁序）。
            await settle_job_network_session_async(
                db,
                device_id=int(job.device_id),
                job_id=jid,
                results={},
                now=now_dt,
            )

            state = states_by_job.get(jid)
            if state is None:
                state = V2JobStreamState(
                    job_id=jid,
                    plan_run_id=int(pr.id),
                    root_plan_run_id=int(pr.root_plan_run_id or pr.id),
                    host_id=str(job.host_id or ""),
                    device_serial="",
                    platform="",
                    execution_epoch=1,
                    lease_fencing_token=int((lease.lease_generation if lease else 0) or 0),
                    created_at=now_dt,
                    updated_at=now_dt,
                )
                db.add(state)
                states_by_job[jid] = state
            state.terminal_status = JobStatus.ABORTED.value
            state.log_stream_final_seq = 0
            state.log_occurrence_count = 0
            state.log_stream_complete = True
            state.collector_health_status = "OK"
            state.collector_health_detail = _CANCEL_BEFORE_DISPATCH_DETAIL
            state.health_alert_active = False
            state.completed_at = now_dt
            state.lease_disposition = "released"
            state.updated_at = now_dt

            aborted_jobs.append(jid)
            jobs_to_terminalize.append(job)

        # ── (b) 已派发子集：仅写 abort_requested 标记并收集可发信作业 ──
        dispatched_active: list[JobInstance] = []
        for job in jobs:
            jid = int(job.id)
            if job.status in _TERMINAL_JOB_STATUSES:
                skipped_jobs.append(
                    {"job_id": jid, "host_id": job.host_id, "reason": "already_terminal"}
                )
                continue
            if jid in unpublished_ids:
                continue
            if job.status in _ACTIVE_JOB_STATUSES:
                dispatched_active.append(job)

        for job in dispatched_active:
            jid = int(job.id)
            requested_active_ids.append(jid)
            state = states_by_job.get(jid)
            epoch, token, terminal_status = _stream_state_snapshot(state)
            lease = leases_by_job.get(jid)
            skip_reason: Optional[str] = None
            if terminal_status in _TERMINAL_JOB_STATUSES:
                skip_reason = "already_terminal"
            elif state is None:
                skip_reason = "missing_stream_state"
            elif epoch <= 0 or token <= 0:
                skip_reason = "zero_fencing_token"
            elif lease is None or lease.lease_type != LeaseType.JOB.value:
                skip_reason = "no_active_lease"
            elif int(lease.lease_generation or 0) != token:
                skip_reason = "stale_lease_generation"
            if skip_reason is not None:
                skipped_jobs.append(
                    {"job_id": jid, "host_id": job.host_id, "reason": skip_reason}
                )
                continue
            command_jobs.append(
                {
                    "job_id": jid,
                    "host_id": str(
                        (state.host_id if state is not None and state.host_id else "")
                        or job.host_id
                        or ""
                    ),
                    "device_serial": str(
                        (state.device_serial if state is not None and state.device_serial else "")
                    ),
                    "execution_epoch": epoch,
                    "lease_fencing_token": token,
                }
            )

        existing_abort = (
            run_ctx.get("abort_requested")
            if isinstance(run_ctx.get("abort_requested"), dict)
            else {}
        )
        existing_requested = _existing_requested_ids(existing_abort)
        merged_requested = list(
            dict.fromkeys(existing_requested + [int(j.id) for j in dispatched_active])
        )

        if dispatched_active or unpublished_jobs:
            if existing_abort.get("at"):
                # 与 Go Agent lanes.go:applyAbort 的单调升级语义对齐：只升不降
                merged_force = bool(existing_abort.get("force")) or bool(force)
                merged_skip_disarm = bool(existing_abort.get("skip_disarm")) or bool(skip_disarm)
                existing_timeout = _positive_timeout_or(
                    existing_abort.get("disarm_timeout_seconds"),
                    int(disarm_timeout_seconds),
                )
                merged_timeout = min(existing_timeout, int(disarm_timeout_seconds))
                abort_payload = {
                    **existing_abort,
                    "reason": reason_text,
                    "force": merged_force,
                    "skip_disarm": merged_skip_disarm,
                    "disarm_timeout_seconds": merged_timeout,
                    "operator": operator_text,
                    "requested_job_ids": merged_requested,
                }
            else:
                abort_payload = {
                    "at": now_dt.isoformat(),
                    "deadline_at": (
                        now_dt + timedelta(seconds=ABORT_ACK_GRACE_SECONDS)
                    ).isoformat(),
                    "reason": reason_text,
                    "force": bool(force),
                    "skip_disarm": bool(skip_disarm),
                    "disarm_timeout_seconds": int(disarm_timeout_seconds),
                    "operator": operator_text,
                    "requested_job_ids": merged_requested,
                    "acknowledged_job_ids": list(
                        existing_abort.get("acknowledged_job_ids") or []
                    ),
                }
            run_ctx["abort_requested"] = abort_payload

        pr.run_context = run_ctx
        flag_modified(pr, "run_context")

        await db.flush()
        for dev_id in sorted(set(released_device_ids)):
            device = devices_by_id.get(dev_id)
            if device is None:
                device = await db.get(Device, dev_id)
            await _reset_device_status_if_no_active_lease(db, device)
        await record_audit_async(
            db,
            action="v2_abort_plan_run",
            resource_type="plan_run",
            resource_id=int(plan_run_id),
            details={
                "plan_run_id": int(plan_run_id),
                "reason": reason_text,
                "force": bool(force),
                "skip_disarm": bool(skip_disarm),
                "disarm_timeout_seconds": int(disarm_timeout_seconds),
                "operator": operator_text,
                "execution_engine": engine,
                "aborted_jobs": list(aborted_jobs),
                "abort_requested_jobs": list(requested_active_ids),
                "command_job_ids": [int(c["job_id"]) for c in command_jobs],
                "skipped_jobs": list(skipped_jobs),
            },
            user_id=user_id,
            username=operator_text or None,
            request=request,
        )

        if jobs_to_terminalize:
            # on_job_terminal 自管理提交：首调用提交本事务的全部终态事实 + pending 标记，
            # 后续调用逐作业补写 pending 标记并唤醒聚合者。
            for job in jobs_to_terminalize:
                await on_job_terminal(job, db)
        else:
            await db.commit()
        status_after = str(pr.status)
        try:
            await db.refresh(pr)
            status_after = str(pr.status)
        except Exception:  # pragma: no cover - defensive refresh best effort
            await db.rollback()
    except AbortV2Error:
        raise
    except Exception:
        await db.rollback()
        raise

    # 2) 提交后发布 AbortCommand（绝不在持锁期做 NATS I/O）
    command_results: list[dict[str, Any]] = []
    delivery_error: Optional[str] = None
    now_ms = int(now_dt.timestamp() * 1000)
    if command_jobs:
        encoded: list[tuple[dict[str, Any], str, str, bytes]] = []
        for item in command_jobs:
            subject = abort_command_subject(item["host_id"])
            cmd_id, payload = _build_abort_command(
                plan_run_id=int(plan_run_id),
                job_id=int(item["job_id"]),
                device_serial=str(item.get("device_serial") or ""),
                execution_epoch=int(item["execution_epoch"]),
                lease_fencing_token=int(item["lease_fencing_token"]),
                force=bool(force),
                skip_disarm=bool(skip_disarm),
                disarm_timeout_seconds=int(disarm_timeout_seconds),
                operator=operator_text,
                reason=reason_text,
                now_ms=now_ms,
            )
            encoded.append((item, subject, cmd_id, payload))

        active_bus = bus
        if active_bus is None:
            if not is_nats_enabled() or not is_nats_ready():
                delivery_error = (
                    "V2_NATS_UNAVAILABLE: NATS JetStream is disabled or not connected"
                )
            else:
                try:
                    active_bus = get_nats_bus()
                except NatsBusError as exc:
                    delivery_error = f"V2_NATS_UNAVAILABLE: {exc}"

        if active_bus is None:
            for item, subject, cmd_id, _payload in encoded:
                command_results.append(
                    {
                        "job_id": int(item["job_id"]),
                        "host_id": str(item.get("host_id") or ""),
                        "device_serial": str(item.get("device_serial") or ""),
                        "execution_epoch": int(item["execution_epoch"]),
                        "lease_fencing_token": int(item["lease_fencing_token"]),
                        "command_id": cmd_id,
                        "subject": subject,
                        "published": False,
                        "error": delivery_error,
                    }
                )
        else:
            results = await asyncio.gather(
                *(
                    active_bus.publish_jetstream(
                        subject, payload, msg_id=msg_id
                    )
                    for _item, subject, msg_id, payload in encoded
                ),
                return_exceptions=True,
            )
            first_error: Optional[str] = None
            for (item, subject, cmd_id, _payload), res in zip(encoded, results, strict=True):
                if isinstance(res, BaseException):
                    err_text = f"{type(res).__name__}: {str(res)[:200]}"
                    if first_error is None:
                        first_error = err_text
                    logger.warning(
                        "v2_abort_command_publish_failed plan_run=%d job=%s host=%s err=%s",
                        plan_run_id,
                        item["job_id"],
                        item.get("host_id"),
                        err_text,
                    )
                    command_results.append(
                        {
                            "job_id": int(item["job_id"]),
                            "host_id": str(item.get("host_id") or ""),
                            "device_serial": str(item.get("device_serial") or ""),
                            "execution_epoch": int(item["execution_epoch"]),
                            "lease_fencing_token": int(item["lease_fencing_token"]),
                            "command_id": cmd_id,
                            "subject": subject,
                            "published": False,
                            "error": err_text,
                        }
                    )
                else:
                    command_results.append(
                        {
                            "job_id": int(item["job_id"]),
                            "host_id": str(item.get("host_id") or ""),
                            "device_serial": str(item.get("device_serial") or ""),
                            "execution_epoch": int(item["execution_epoch"]),
                            "lease_fencing_token": int(item["lease_fencing_token"]),
                            "command_id": cmd_id,
                            "subject": subject,
                            "published": True,
                            "error": None,
                        }
                    )
            failed_count = sum(1 for r in command_results if not r["published"])
            if failed_count:
                delivery_error = (
                    f"{failed_count} of {len(command_results)} abort command publish failed"
                    + (f": {first_error}" if first_error else "")
                )

    published_count = sum(1 for r in command_results if r["published"])
    failed_count = sum(1 for r in command_results if not r["published"])
    if not command_jobs:
        delivery_status = "not_required"
    elif failed_count == 0:
        delivery_status = "ok"
    elif published_count == 0:
        delivery_status = "failed"
    else:
        delivery_status = "partial"

    logger.info(
        "v2_abort_plan_run plan_run=%d engine=%s aborted=%d requested=%d commands=%d "
        "published=%d failed=%d elapsed_ms=%.1f",
        plan_run_id,
        engine,
        len(aborted_jobs),
        len(requested_active_ids),
        len(command_jobs),
        published_count,
        failed_count,
        (time.perf_counter() - started) * 1000.0,
    )

    return V2AbortPlanRunOut(
        plan_run_id=int(plan_run_id),
        status=status_after,
        execution_engine=engine,
        aborted_jobs=list(aborted_jobs),
        abort_requested_jobs=list(requested_active_ids),
        command_results=command_results,
        skipped_jobs=skipped_jobs,
        commands_published=published_count,
        commands_failed=failed_count,
        delivery_status=delivery_status,
        delivery_error=delivery_error,
        force=bool(force),
        skip_disarm=bool(skip_disarm),
        disarm_timeout_seconds=int(disarm_timeout_seconds),
        reason=reason_text,
    )
