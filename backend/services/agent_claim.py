"""Agent Job 认领（#1520 垂直切片：agent_api claim）。

``POST /jobs/claim``：版本门禁 → 主机锁/退役/维护 → 空闲设备 PENDING 认领 →
lease 获取 → JobOut 装配（serial / watcher_policy / PlanRunHost）。
路由退化为 ``ok(await claim_agent_jobs(...))``。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent.contracts.segment_evidence import (
    extract_frozen_segments_from_pipeline_def,
)
from backend.core.metrics import claim_lease_failed_total
from backend.models.device_lease import DeviceLease
from backend.models.enums import DeviceStatus, HostStatus, JobStatus, LeaseStatus, LeaseType
from backend.models.host import Device, Host
from backend.models.job import JobInstance, StepTrace
from backend.models.network_session import (
    ACTIVE_NETWORK_SESSION_STATUSES,
    DeviceNetworkSession,
)
from backend.models.plan_run import PlanRun, PlanRunHost
from backend.models.resource_pool import ResourceAllocation
from backend.services.device_return import handle_job_lease_release
from backend.services.errors import UpgradeRequired
from backend.services.host_maintenance import in_maintenance_window
from backend.services.lease_manager import _DEFAULT_LEASE_SECONDS, acquire_lease
from backend.services.network_grant import (
    UsbnetEgressCooldownError,
    UsbnetGrantError,
    sign_usbnet_grant,
)
from backend.services.network_supply import (
    host_supports_usbnet_async,
    resolve_device_usb_devpath,
)
from backend.services.plan_dispatcher_core import (
    analyze_lifecycle_network_requirements,
    apply_dispatch_host_watcher_admin_state_to_policy,
    extract_dispatch_host_watcher_admin_states,
    iter_lifecycle_steps,
    lifecycle_has_setup_network,
    pipeline_has_flash_step,
)
from backend.services.state_machine import InvalidTransitionError, JobStateMachine
from backend.services.vbus_flash_admission import (
    flash_lane_concurrency,
    is_flash_lane_pipeline,
    is_vbus_flash_pipeline,
)
from backend.services.finishing_guard import (
    negotiate_job_capabilities,
    pipeline_def_for_agent,
)

logger = logging.getLogger(__name__)


class LockAcquireFailed(Exception):
    """Raised inside a savepoint when device lock acquire fails."""


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return _as_utc(dt).isoformat()


class ClaimRequest(BaseModel):
    host_id: str
    capacity: int = 10
    agent_instance_id: str = ""   # ADR-0019 Phase 3a
    agent_version: str = ""
    # #3892 / ADR-0063 D4 第 5–6 条：vbus 刷机站额外申请的名额；旧 Agent 不带 = 0。
    vbus_slots: int = Field(default=0, ge=0, le=1)
    # #3931：Agent 当前活跃 job_id 快照；None 表示旧版调用方，不做未确认认领重投。
    active_job_ids: Optional[List[int]] = None


# #3931：同一 agent_instance_id 下次 claim 时，至少等待该秒数才把未上报任何执行信号的
# RUNNING 认领视为响丢孤儿，避免瞬时交错误判。
_UNCONFIRMED_CLAIM_REDELIVER_GRACE_SECONDS = 5


class JobOut(BaseModel):
    id: int
    plan_run_id: Optional[int] = None
    plan_id: Optional[int] = None
    device_id: int
    device_serial: Optional[str] = None
    host_id: Optional[str]
    status: str
    pipeline_def: dict
    # Watcher 策略覆盖（来自 Plan.watcher_policy）
    # Agent 解析见 backend/agent/watcher/policy.py WatcherPolicy.from_job
    watcher_policy: Optional[Dict[str, Any]] = None
    fencing_token: str  # ADR-0019 Phase 2b: 必填，来自 DeviceLease.fencing_token
    # ADR-0026 Step 5b: the PlanRunHost row id the Agent's Coordinator needs
    # to identify which PlanRunHost projection this job belongs to.
    plan_run_host_id: Optional[int] = None
    # ADR-0026 barrier: expected peer count on this PlanRunHost (INIT→PATROL).
    # Prefer total_job_count; fall back to device_count at claim time.
    plan_run_host_total_job_count: Optional[int] = None
    # claim 时写入的 job.started_at；Agent 用于派生 AEE run_date_stamp。
    started_at: Optional[str] = None
    # ADR-0066 D2.4 / B13 U1：若本任务绑定了受管网络供给会话，随 JobOut 下发
    # session_id/generation 与（对 usb_net）控制面签名短期 usbnet_grant。
    network_session: Optional[Dict[str, Any]] = None
    # ADR-0068 D1 / B14 U1：冻结段绑定列表（job_id, slot_key, segment_id 等）。
    segment_bindings: Optional[List[Dict[str, Any]]] = None


async def enrich_job_metadata(
    db: AsyncSession, jobs: List[JobInstance],
) -> tuple[Dict[int, str], Dict[int, Optional[Dict[str, Any]]]]:
    """批量获取 JobOut 需要的 device_serial + watcher_policy。

    返回：
        serial_map:         device_id -> serial
        watcher_policy_map: job_id    -> watcher_policy (来自 PlanRun.plan_snapshot)
    空 jobs 返回 ({}, {})，避免空集合上的 IN ()（PostgreSQL 会报语法错误）。
    """
    if not jobs:
        return {}, {}

    device_ids = [j.device_id for j in jobs]
    serial_rows = await db.execute(
        select(Device.id, Device.serial).where(Device.id.in_(device_ids))
    )
    serial_map = {row.id: row.serial for row in serial_rows.all()}

    plan_run_ids = {j.plan_run_id for j in jobs if j.plan_run_id is not None}
    watcher_admin_snapshot_by_run: Dict[int, Dict[str, bool]] = {}
    watcher_policy_by_run: Dict[int, Optional[dict]] = {}
    if plan_run_ids:
        snapshot_rows = await db.execute(
            select(
                PlanRun.id,
                PlanRun.run_context,
                PlanRun.plan_snapshot,
            ).where(PlanRun.id.in_(plan_run_ids))
        )
        for row in snapshot_rows.all():
            watcher_admin_snapshot_by_run[row.id] = (
                extract_dispatch_host_watcher_admin_states(row.run_context)
            )
            snapshot_plan = (
                (row.plan_snapshot or {}).get("plan", {})
                if isinstance(row.plan_snapshot, dict)
                else {}
            )
            watcher_policy_by_run[row.id] = snapshot_plan.get("watcher_policy")

    watcher_policy_map = {
        j.id: apply_dispatch_host_watcher_admin_state_to_policy(
            watcher_policy_by_run.get(j.plan_run_id)
            if j.plan_run_id is not None
            else None,
            host_id=j.host_id,
            dispatch_host_watcher_admin_states=(
                watcher_admin_snapshot_by_run.get(j.plan_run_id)
                if j.plan_run_id is not None
                else None
            ),
        )
        for j in jobs
    }

    return serial_map, watcher_policy_map


def _device_healthy_for_normal_claim(device: Device | None) -> bool:
    if device is None or device.retired_at is not None:
        return False
    if device.status == "OFFLINE":
        return False
    if device.adb_connected is False:
        return False
    if (device.adb_state or "device") in ("offline", "unknown"):
        return False
    return True


def _device_healthy_for_vbus_claim(device: Device | None) -> bool:
    if device is None or device.retired_at is not None:
        return False
    if device.status == DeviceStatus.ERROR.value:
        return False
    if (device.adb_state or "") == "unauthorized":
        return False
    return True


async def _sign_usbnet_session_payload(
    db: AsyncSession,
    *,
    net_session: DeviceNetworkSession,
    grant_generation: int,
    host_row: Host,
    device_id: int,
    job_id: int,
    reused_manual: bool = False,
) -> tuple[Dict[str, Any], Optional[str]]:
    """Build ``network_session`` claim payload and sign ``usbnet_grant`` when needed."""
    grant_token: Optional[str] = None
    grant_exp: Optional[int] = None
    usb_devpath: Optional[str] = net_session.usb_devpath

    if net_session.resource_type == "usb_net":
        if not await host_supports_usbnet_async(db, host_row):
            logger.warning(
                "claim_blocked_usbnet_policy_disabled host=%s job=%s session=%s source=%s reused_manual=%s",
                host_row.id, job_id, net_session.id, net_session.source, reused_manual,
            )
            raise LockAcquireFailed()
        device = await db.get(Device, device_id)
        if device is None:
            raise LockAcquireFailed()
        usb_devpath = resolve_device_usb_devpath(device, host_row) or net_session.usb_devpath
        if not usb_devpath:
            logger.warning(
                "claim_deferred_missing_usb_devpath host=%s job=%s device=%s serial=%s",
                host_row.id, job_id, device_id, device.serial,
            )
            raise LockAcquireFailed()
        try:
            signed = sign_usbnet_grant(
                session_id=net_session.id,
                generation=int(grant_generation),
                host_id=host_row.id,
                device_serial=device.serial,
                usb_devpath=usb_devpath,
                egress=net_session.egress,
                min_allowed_iat_by_egress=host_row.usbnet_min_allowed_iat_by_egress,
            )
            grant_token = signed.token
            grant_exp = signed.exp
        except UsbnetEgressCooldownError as exc:
            logger.info(
                "claim_deferred_usbnet_egress_cooldown host=%s job=%s session=%s egress=%s retry_after=%ss",
                host_row.id, job_id, net_session.id, net_session.egress, exc.retry_after_seconds,
            )
            raise LockAcquireFailed() from exc
        except UsbnetGrantError as exc:
            logger.warning(
                "claim_rollback_usbnet_grant_failed host=%s job=%s session=%s err=%s",
                host_row.id, job_id, net_session.id, exc,
            )
            raise LockAcquireFailed() from exc

    payload: Dict[str, Any] = {
        "session_id": net_session.id,
        "generation": int(grant_generation),
        "source": net_session.source,
        "resource_pool_id": net_session.resource_pool_id,
        "resource_type": net_session.resource_type,
        "egress": net_session.egress,
        "usb_devpath": usb_devpath,
    }
    if reused_manual:
        payload["reused_manual"] = True
    if grant_token is not None:
        payload["usbnet_grant"] = grant_token
        payload["usbnet_grant_exp"] = grant_exp
    return payload, usb_devpath


def _job_requires_usbnet_without_session(job: JobInstance, has_alloc: Any) -> bool:
    """True when a ``setup_network`` job without pool allocation relies on ``usb_net``.

    Covers both poolless ``usb_net`` and reused manual ``usb_net`` jobs whose manual
    session has already moved to ``RELEASING``/``RELEASED`` (so neither a job-bound
    ``DeviceNetworkSession`` nor an ``ACTIVE`` manual row exists at claim/redeliver time).
    """
    if has_alloc is not None:
        return False
    lifecycle = (job.pipeline_def or {}).get("lifecycle") or {}
    reqs = analyze_lifecycle_network_requirements(lifecycle)
    if (
        not reqs.has_setup_network
        or reqs.is_contradictory
        or "usb_net" not in reqs.allowed_types
    ):
        return False
    if reqs.allowed_types == frozenset({"usb_net"}) or reqs.setup_network_required:
        return True
    for _phase, step in iter_lifecycle_steps({"lifecycle": lifecycle}):
        params = step.get("params")
        if isinstance(params, dict) and params.get("resource_type") == "usb_net":
            return True
    return False


async def _find_reusable_manual_usbnet_session(
    db: AsyncSession,
    *,
    device_id: int,
    lifecycle: Dict[str, Any],
) -> Optional[DeviceNetworkSession]:
    """Return an active manual ``usb_net`` session compatible with ``lifecycle``."""
    reqs = analyze_lifecycle_network_requirements(lifecycle)
    if reqs.is_contradictory or "usb_net" not in reqs.allowed_types:
        return None
    sess = (await db.execute(
        select(DeviceNetworkSession)
        .where(
            DeviceNetworkSession.device_id == device_id,
            DeviceNetworkSession.source == "manual",
            DeviceNetworkSession.resource_type == "usb_net",
            DeviceNetworkSession.status == "ACTIVE",
        )
        .with_for_update()
    )).scalars().first()
    if sess is None or sess.generation is None:
        return None
    if sess.egress not in reqs.allowed_egresses:
        return None
    return sess


async def _bind_network_session_on_claim(
    db: AsyncSession,
    *,
    job: JobInstance,
    lease: DeviceLease,
    host_row: Host,
    now: datetime,
) -> Optional[Dict[str, Any]]:
    """ADR-0066 D2.4 Point 2: bind RESERVED session to JOB lease & sign initial usbnet_grant.

    Raises :class:`LockAcquireFailed` to roll back the claim savepoint when:
    - an expected reserved session is missing or already released/non-RESERVED;
    - a ``usb_net`` host egress is in ``usbnet-teardown`` cooldown (defers claim);
    - a ``usb_net`` device lacks a heartbeat ``usb_devpath`` or signing fails.
    """
    net_session = (await db.execute(
        select(DeviceNetworkSession)
        .where(DeviceNetworkSession.job_instance_id == job.id)
        .with_for_update()
    )).scalars().first()

    if net_session is None:
        lifecycle = (job.pipeline_def or {}).get("lifecycle") or {}
        if lifecycle_has_setup_network(lifecycle):
            has_alloc = (await db.execute(
                select(ResourceAllocation.id)
                .where(ResourceAllocation.job_instance_id == job.id)
                .limit(1)
            )).first()
            if has_alloc is not None:
                logger.warning(
                    "claim_rollback_missing_network_session host=%s job=%s device=%s",
                    host_row.id, job.id, job.device_id,
                )
                raise LockAcquireFailed()
            manual_sess = await _find_reusable_manual_usbnet_session(
                db, device_id=job.device_id, lifecycle=lifecycle,
            )
            if manual_sess is not None:
                payload, _ = await _sign_usbnet_session_payload(
                    db,
                    net_session=manual_sess,
                    grant_generation=int(manual_sess.generation),
                    host_row=host_row,
                    device_id=job.device_id,
                    job_id=job.id,
                    reused_manual=True,
                )
                return payload
            if _job_requires_usbnet_without_session(
                job, has_alloc,
            ) and not await host_supports_usbnet_async(db, host_row):
                logger.warning(
                    "claim_blocked_usbnet_job_policy_disabled host=%s job=%s device=%s",
                    host_row.id, job.id, job.device_id,
                )
                raise LockAcquireFailed()
        return None

    if net_session.source != "job" or net_session.status != "RESERVED":
        logger.warning(
            "claim_rollback_invalid_network_session host=%s job=%s session=%s status=%s",
            host_row.id, job.id, net_session.id, net_session.status,
        )
        raise LockAcquireFailed()

    payload, usb_devpath = await _sign_usbnet_session_payload(
        db,
        net_session=net_session,
        grant_generation=int(lease.lease_generation),
        host_row=host_row,
        device_id=job.device_id,
        job_id=job.id,
    )

    net_session.lease_id = lease.id
    net_session.generation = lease.lease_generation
    net_session.status = "PROVISIONING"
    if usb_devpath is not None:
        net_session.usb_devpath = usb_devpath
    net_session.updated_at = now
    await db.flush()
    return payload


async def _apply_pre_flash_usbnet_guard(
    db: AsyncSession,
    pending_jobs: List[JobInstance],
    *,
    now: datetime,
) -> tuple[List[JobInstance], bool]:
    """Defer flash jobs while ``device_network_session`` is unreleased; clear manual ``usb_net``.

    Transitions ``PROVISIONING`` / ``ACTIVE`` manual ``usb_net`` sessions to
    ``RELEASING`` (marked ``_requested_release_reason='pre_flash_cleared'``)
    outside per-job savepoints so host heartbeat drives immediate teardown to
    pure ADB before the next claim poll releases the flash job.
    """
    flash_device_ids = sorted({
        j.device_id for j in pending_jobs if pipeline_has_flash_step(j.pipeline_def)
    })
    if not flash_device_ids:
        return pending_jobs, False

    sessions = list(
        (
            await db.execute(
                select(DeviceNetworkSession)
                .where(
                    DeviceNetworkSession.device_id.in_(flash_device_ids),
                    DeviceNetworkSession.status.in_(ACTIVE_NETWORK_SESSION_STATUSES),
                )
                .with_for_update()
            )
        ).scalars().all()
    )
    if not sessions:
        return pending_jobs, False

    blocked_devices: set[int] = set()
    mutated = False
    for sess in sessions:
        blocked_devices.add(sess.device_id)
        if (
            sess.source == "manual"
            and sess.resource_type == "usb_net"
            and sess.status in ("PROVISIONING", "ACTIVE")
        ):
            snap = dict(sess.prior_network_snapshot or {})
            snap["_requested_release_reason"] = "pre_flash_cleared"
            sess.prior_network_snapshot = snap
            sess.status = "RELEASING"
            sess.updated_at = now
            mutated = True
    if mutated:
        await db.flush()
    kept = [
        j for j in pending_jobs
        if not (j.device_id in blocked_devices and pipeline_has_flash_step(j.pipeline_def))
    ]
    return kept, mutated


async def _recover_unconfirmed_claims(
    db: AsyncSession,
    *,
    host_id: str,
    agent_instance_id: str,
    active_job_ids: List[int],
    normal_slots: int,
    vbus_slots: int,
    now: datetime,
    host_row: Optional[Host] = None,
    network_session_out: Optional[Dict[int, Dict[str, Any]]] = None,
    flash_lane_limit: Optional[int] = None,
) -> tuple[list[JobInstance], Dict[int, str], set[int], int, int, bool]:
    """Re-deliver or release unconfirmed orphan RUNNING claims from the same agent instance (#3931).

    Caller MUST hold ``Host FOR UPDATE``. Locks ``Job -> Device -> DeviceLease`` in
    ascending ``job_id`` order (I5).
    """
    redelivered: list[JobInstance] = []
    fencing_token_map: Dict[int, str] = {}
    claimed_device_ids: set[int] = set()
    db_mutated = False

    if not agent_instance_id:
        return redelivered, fencing_token_map, claimed_device_ids, normal_slots, vbus_slots, db_mutated

    cutoff = now - timedelta(seconds=_UNCONFIRMED_CLAIM_REDELIVER_GRACE_SECONDS)
    active_set = set(active_job_ids)
    candidate_stmt = (
        select(JobInstance.id)
        .join(
            DeviceLease,
            (DeviceLease.job_id == JobInstance.id)
            & (DeviceLease.device_id == JobInstance.device_id),
        )
        .where(
            JobInstance.host_id == host_id,
            JobInstance.status == JobStatus.RUNNING.value,
            JobInstance.execution_state.is_(None),
            JobInstance.last_execution_heartbeat_at.is_(None),
            JobInstance.last_patrol_heartbeat_at.is_(None),
            JobInstance.last_progress_at.is_(None),
            JobInstance.disarm_guard.is_(None),
            JobInstance.started_at.isnot(None),
            JobInstance.started_at <= cutoff,
            DeviceLease.lease_type == LeaseType.JOB.value,
            DeviceLease.status == LeaseStatus.ACTIVE.value,
            DeviceLease.expires_at > now,
            DeviceLease.renewed_at <= DeviceLease.acquired_at,
            DeviceLease.agent_instance_id == agent_instance_id,
            ~exists(select(1).where(StepTrace.job_id == JobInstance.id)),
        )
        .order_by(JobInstance.id)
    )
    if active_set:
        candidate_stmt = candidate_stmt.where(JobInstance.id.notin_(active_set))
    candidate_ids = sorted(row[0] for row in (await db.execute(candidate_stmt)).all())
    if not candidate_ids:
        return redelivered, fencing_token_map, claimed_device_ids, normal_slots, vbus_slots, db_mutated

    resolved_lane_limit = (
        flash_lane_concurrency() if flash_lane_limit is None else max(1, int(flash_lane_limit))
    )
    active_lane_ids = await _active_flash_lane_job_ids(db, host_id)
    unprocessed_candidate_ids = set(candidate_ids)

    for job_id in candidate_ids:
        unprocessed_candidate_ids.discard(job_id)
        try:
            async with db.begin_nested():
                # Lock order I5: Job -> Device -> DeviceLease
                job = (await db.execute(
                    select(JobInstance)
                    .where(JobInstance.id == job_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalars().first()
                if (
                    job is None
                    or job.host_id != host_id
                    or job.status != JobStatus.RUNNING.value
                    or job.execution_state is not None
                    or job.last_execution_heartbeat_at is not None
                    or job.last_patrol_heartbeat_at is not None
                    or job.last_progress_at is not None
                    or job.disarm_guard is not None
                    or job.started_at is None
                    or _as_utc(job.started_at) > cutoff
                ):
                    continue
                has_trace = (await db.execute(
                    select(StepTrace.id).where(StepTrace.job_id == job.id).limit(1)
                )).first()
                if has_trace is not None:
                    continue

                device = (await db.execute(
                    select(Device)
                    .where(Device.id == job.device_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalars().first()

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
                if lease is None or lease.agent_instance_id != agent_instance_id:
                    continue
                # Re-read current time under Job -> Device -> DeviceLease FOR UPDATE so a
                # lease expiring after candidate scan / pre-lock `now` cannot be refreshed.
                lock_now = datetime.now(timezone.utc)
                lease_expires = _as_utc(lease.expires_at)
                lease_acquired = _as_utc(lease.acquired_at)
                lease_renewed = _as_utc(lease.renewed_at)
                if lease_expires is None or lease_expires <= lock_now:
                    continue
                if (
                    lease_acquired is not None
                    and lease_renewed is not None
                    and lease_renewed > lease_acquired
                ):
                    continue

                plan_run = await db.get(PlanRun, job.plan_run_id) if job.plan_run_id else None
                run_active = plan_run is not None and plan_run.status == "RUNNING"
                is_vbus = is_vbus_flash_pipeline(job.pipeline_def)
                is_flash_lane = is_flash_lane_pipeline(job.pipeline_def)
                device_ok = (
                    _device_healthy_for_vbus_claim(device)
                    if is_vbus
                    else _device_healthy_for_normal_claim(device)
                )

                net_sess: Optional[DeviceNetworkSession] = None
                manual_sess: Optional[DeviceNetworkSession] = None
                release_reason: Optional[str] = None
                if not run_active or not device_ok:
                    release_reason = "run_or_device_inactive"
                else:
                    net_sess = (await db.execute(
                        select(DeviceNetworkSession)
                        .where(
                            DeviceNetworkSession.job_instance_id == job.id,
                            DeviceNetworkSession.status == "PROVISIONING",
                        )
                        .with_for_update()
                    )).scalars().first()
                    lifecycle = (job.pipeline_def or {}).get("lifecycle") or {}
                    has_setup = lifecycle_has_setup_network(lifecycle)
                    has_alloc = (
                        (await db.execute(
                            select(ResourceAllocation.id)
                            .where(ResourceAllocation.job_instance_id == job.id)
                            .limit(1)
                        )).first()
                        if net_sess is None and has_setup
                        else None
                    )
                    manual_sess = (
                        await _find_reusable_manual_usbnet_session(
                            db, device_id=device.id, lifecycle=lifecycle,
                        )
                        if net_sess is None and has_setup and has_alloc is None
                        else None
                    )
                    needs_usbnet_policy = (
                        (net_sess is not None and net_sess.resource_type == "usb_net")
                        or (manual_sess is not None and manual_sess.resource_type == "usb_net")
                        or (net_sess is None and _job_requires_usbnet_without_session(job, has_alloc))
                    )
                    if needs_usbnet_policy and not await host_supports_usbnet_async(db, host_row):
                        release_reason = "usbnet_policy_disabled"

                if release_reason is not None:
                    # Run ended/aborted, device vanished/retired, or usb_net policy disabled:
                    # release lease cleanly via single return entry and move job to
                    # UNKNOWN(claim_unconfirmed) instead of redelivering.
                    await handle_job_lease_release(
                        db, device_id=job.device_id, job_id=job.id, job=job,
                    )
                    JobStateMachine.transition(job, JobStatus.UNKNOWN, "claim_unconfirmed")
                    job.ended_at = lock_now
                    active_lane_ids.discard(job.id)
                    db_mutated = True
                    logger.warning(
                        "claim_unconfirmed_released host=%s job=%s device=%s reason=%s run_active=%s device_ok=%s",
                        host_id, job.id, job.device_id, release_reason, run_active, device_ok,
                    )
                    continue

                if job.device_id in claimed_device_ids:
                    continue
                if is_flash_lane:
                    # ADR-0069 D2.3：刷机通道作业重投递受同一 K 配额约束，
                    # 不再让非 vbus_cycle 刷机走 normal_slots 扣减绕过 K。
                    occupied_others = (active_lane_ids - unprocessed_candidate_ids) - {job.id}
                    if len(occupied_others) >= resolved_lane_limit:
                        continue
                    if is_vbus:
                        if vbus_slots <= 0:
                            continue
                        vbus_slots -= 1
                    else:
                        if normal_slots <= 0:
                            continue
                        normal_slots -= 1
                    active_lane_ids.add(job.id)
                else:
                    if normal_slots <= 0:
                        continue
                    normal_slots -= 1

                # Rotate fencing_token and refresh delivery TTL before re-delivering to
                # Agent. Keep lease.renewed_at untouched so Check 2b still knows no Agent
                # lease extension has occurred if the re-delivered response is also lost.
                device.lease_generation = int(device.lease_generation or 0) + 1
                lease.lease_generation = device.lease_generation
                lease.fencing_token = f"{device.id}:{device.lease_generation}"
                lease.expires_at = lock_now + timedelta(seconds=_DEFAULT_LEASE_SECONDS)
                job.started_at = lock_now

                if net_sess is not None:
                    redeliver_net, net_devpath = await _sign_usbnet_session_payload(
                        db,
                        net_session=net_sess,
                        grant_generation=int(lease.lease_generation),
                        host_row=host_row,
                        device_id=device.id,
                        job_id=job.id,
                    )
                    if net_devpath is not None:
                        net_sess.usb_devpath = net_devpath
                    net_sess.generation = lease.lease_generation
                    net_sess.updated_at = lock_now
                    if network_session_out is not None:
                        network_session_out[job.id] = redeliver_net
                elif manual_sess is not None:
                    redeliver_net, _ = await _sign_usbnet_session_payload(
                        db,
                        net_session=manual_sess,
                        grant_generation=int(manual_sess.generation),
                        host_row=host_row,
                        device_id=device.id,
                        job_id=job.id,
                        reused_manual=True,
                    )
                    if network_session_out is not None:
                        network_session_out[job.id] = redeliver_net

                fencing_token_map[job.id] = lease.fencing_token
                redelivered.append(job)
                claimed_device_ids.add(job.device_id)
                db_mutated = True
                logger.warning(
                    "claim_unconfirmed_redelivered host=%s job=%s device=%s generation=%s",
                    host_id, job.id, job.device_id, lease.lease_generation,
                )
        except (InvalidTransitionError, LockAcquireFailed):
            continue

    return redelivered, fencing_token_map, claimed_device_ids, normal_slots, vbus_slots, db_mutated


async def claim_jobs_for_host(
    db: AsyncSession,
    host_id: str,
    capacity: int = 10,
    agent_instance_id: str = "",
    vbus_slots: int = 0,
    active_job_ids: Optional[List[int]] = None,
    *,
    network_session_out: Optional[Dict[int, Dict[str, Any]]] = None,
) -> tuple[List[JobInstance], Dict[int, str]]:
    """Shared claim logic for ``claim_jobs`` (POST).

    Phase 2d hardening:
    - Host row FOR UPDATE serializes concurrent claims for the same host
    - Capacity comes from the Agent's reported value; real cap is the free healthy device count (93b9935 removed the host slot limit)
    - Non-expired ACTIVE leases (JOB/Script/MAINTENANCE) pre-filter busy devices
    - row_number() per device picks the earliest PENDING job
    - FOR UPDATE OF JobInstance SKIP LOCKED prevents thundering herd
    - Unified exit: commit on success, rollback on empty to release host lock

    Returns (claimed_jobs, fencing_token_map).
    """
    now = datetime.now(timezone.utc)

    # 1. Lock host row — serializes concurrent claims for the same host
    host_row = (await db.execute(
        select(Host).where(Host.id == host_id).with_for_update()
    )).scalars().first()
    if not host_row:
        return [], {}  # host not found, no lock acquired — safe early return
    if host_row.status != HostStatus.ONLINE.value:
        await db.rollback()
        return [], {}
    # #1805 ④（claim 切片）：退役主机（`retired_at IS NOT NULL`）不认领——与派发侧
    # `_FATAL_DISPATCH_REASONS` 的 `host_retired` 同一判据（ADR-0038 D2/D5bis）。
    #
    # 为什么**显式**判 `retired_at` 而不依赖上面的 status 检查：退役**不改写 status**
    # （D1，status 归心跳所有），故退役主机仍可能是 ONLINE——只靠 status 会漏判。
    # 而若退役主机恰好离线，status 分支又会先短路，使「因退役而跳过」这一可区分信号
    # 落不下来（对照 `claim_skipped_host_maintenance` 的先例）。
    #
    # 活读 `retired_at`（不缓存）：退役可发生在准入与认领之间，认领侧必须看到最新值，
    # 否则「检查完 → 退役 → 认领」窗口内仍会派作业给退役机。
    if host_row.retired_at is not None:
        logger.info("claim_skipped_host_retired host=%s", host_id)
        await db.rollback()
        return [], {}
    # #960：主机在维护窗口内（热更新上传/重启中）不认领 —— 与派发侧同一判据，
    # 否则「检查完活跃 Job → 重启」之间仍会认领到新作业并被重启打断。
    if in_maintenance_window(host_row.maintenance_until, now=now):
        logger.info("claim_skipped_host_maintenance host=%s", host_id)
        await db.rollback()
        return [], {}

    # 2. Effective capacity & #3931 self-healing for unconfirmed claims from the same agent instance
    effective_capacity = capacity
    flash_lane_limit = flash_lane_concurrency()
    redelivered: list[JobInstance] = []
    fencing_token_map: Dict[int, str] = {}
    claimed_device_ids: set[int] = set()
    recovered_db_mutated = False
    if active_job_ids is not None and agent_instance_id:
        (
            redelivered,
            fencing_token_map,
            claimed_device_ids,
            effective_capacity,
            vbus_slots,
            recovered_db_mutated,
        ) = await _recover_unconfirmed_claims(
            db,
            host_id=host_id,
            agent_instance_id=agent_instance_id,
            active_job_ids=active_job_ids,
            normal_slots=effective_capacity,
            vbus_slots=vbus_slots,
            now=now,
            host_row=host_row,
            network_session_out=network_session_out,
            flash_lane_limit=flash_lane_limit,
        )

    # 4. Get all device IDs for this host (Phase 3c: filter known-unhealthy devices)
    #    - INCLUDE: known-healthy OR never-reported (NULL adb fields → coalesce to safe default)
    #    - EXCLUDE: known-offline (adb_connected=False, bad adb_state, status=OFFLINE)
    #    - EXCLUDE: 已退役设备（ADR-0057 D4 第 2 面；#2962 B）——退役是人工确认的
    #      终态，与主机退役同判据（`retired_at IS NULL`），活读不缓存（退役可发生在
    #      准入与认领之间）。
    #
    #      该过滤只是准入快照，不是不变量的执行点：本读（无锁）到落租约之间
    #      的退役由 acquire_lease 的 generation CAS（`retired_at IS NULL`，
    #      #3481）拦截——0 行即回滚 savepoint、跳过该设备，继续 claim 其余
    #      设备。两道判据合起来才覆盖 E2 的事后态。
    device_ids_result = await db.execute(
        select(Device.id).where(
            Device.host_id == host_id,
            Device.retired_at.is_(None),
            func.coalesce(Device.adb_connected, True) == True,
            func.coalesce(Device.adb_state, "device").notin_(["offline", "unknown"]),
            Device.status != "OFFLINE",
        )
    )
    all_device_ids = [row[0] for row in device_ids_result.all()]


    # 5. Pre-filter: exclude devices with ANY ACTIVE lease (Phase 4b blocking lease).
    #    Expired (grace-held) ACTIVE leases also block the device —
    #    only Reconciler can release them.
    free_device_ids: list[int] = []
    if all_device_ids:
        busy_rows = await db.execute(
            select(DeviceLease.device_id).where(
                DeviceLease.device_id.in_(all_device_ids),
                DeviceLease.status == LeaseStatus.ACTIVE.value,
            )
        )
        busy_device_ids = {row[0] for row in busy_rows.all()}
        free_device_ids = [did for did in all_device_ids if did not in busy_device_ids]

    effective_capacity = min(effective_capacity, len(free_device_ids))

    # 6. Per-device first PENDING job + FOR UPDATE SKIP LOCKED
    head_jobs: list[JobInstance] = []
    pending_jobs: list[JobInstance] = []
    claimed: list[JobInstance] = list(redelivered)
    queried_online_device_ids: set[int] = set()

    if effective_capacity > 0 and free_device_ids:
        queried_online_device_ids = set(free_device_ids)
        rn = func.row_number().over(
            partition_by=JobInstance.device_id,
            order_by=(JobInstance.created_at, JobInstance.id),
        ).label("rn")

        ranked = (
            select(JobInstance.id, rn)
            .join(PlanRun, PlanRun.id == JobInstance.plan_run_id)
            .where(
                JobInstance.device_id.in_(free_device_ids),
                JobInstance.status == JobStatus.PENDING.value,
                PlanRun.status == "RUNNING",
            )
        ).subquery("ranked")

        head_jobs = (await db.execute(
            select(JobInstance)
            .join(ranked, JobInstance.id == ranked.c.id)
            .where(ranked.c.rn == 1)
            .order_by(JobInstance.created_at, JobInstance.id)
            .with_for_update(of=JobInstance.__table__, skip_locked=True)
        )).scalars().all()
        # ADR-0069 D2.3 / #4276：6a 普通名额段必须过滤掉全部 is_flash_lane_pipeline 作业
        # （含 MTK adb_reboot、展锐与 vbus_cycle），统一归口 6b 通道配额发放。
        pending_jobs = [
            job for job in head_jobs if not is_flash_lane_pipeline(job.pipeline_def)
        ][:effective_capacity]

    remaining_normal_capacity = max(0, effective_capacity - len(pending_jobs))

    # 6b. ADR-0069 D2.3：统一刷机通道配额 K（默认 K=1），含 redelivered 在跑计入 active_lanes，
    #     按 FIFO (created_at, id) 择优发放：在线健康设备非 vbus_cycle 刷机（受 normal capacity 约束）
    #     及 vbus_slots > 0 时满足 ADR-0063 D4 离线豁免的 vbus_cycle 刷机。
    lane_jobs = await _claimable_flash_lane_jobs(
        db,
        host_id=host_id,
        flash_lane_limit=flash_lane_limit,
        remaining_normal_capacity=remaining_normal_capacity,
        vbus_slots=vbus_slots,
        online_head_jobs=head_jobs,
        queried_online_device_ids=queried_online_device_ids,
    )
    if lane_jobs:
        pending_jobs = list(pending_jobs) + lane_jobs

    pending_jobs, preflash_mutated = await _apply_pre_flash_usbnet_guard(
        db, pending_jobs, now=now,
    )
    if preflash_mutated:
        recovered_db_mutated = True

    # 7-8. Claim loop (已按 FIFO 截断入选集合；按 (device_id, id) 确定性全序加锁防死锁)
    for job in sorted(pending_jobs, key=lambda j: (j.device_id, j.id)):
        if job.device_id in claimed_device_ids:
            continue

        try:
            async with db.begin_nested():
                JobStateMachine.transition(job, JobStatus.RUNNING, "claimed_by_agent")
                job.host_id = host_id
                job.started_at = now
                job.negotiated_capabilities = negotiate_job_capabilities(
                    host_row.agent_capabilities if host_row is not None else (),
                )

                lease = await acquire_lease(
                    db,
                    device_id=job.device_id,
                    host_id=host_id,
                    lease_type=LeaseType.JOB,
                    agent_instance_id=agent_instance_id,
                    job_id=job.id,
                )
                if lease is None:
                    claim_lease_failed_total.inc()
                    raise LockAcquireFailed()
                net_info = await _bind_network_session_on_claim(
                    db,
                    job=job,
                    lease=lease,
                    host_row=host_row,
                    now=now,
                )
                fencing_token_map[job.id] = lease.fencing_token
                if net_info is not None and network_session_out is not None:
                    network_session_out[job.id] = net_info

            claimed.append(job)
            claimed_device_ids.add(job.device_id)
        except LockAcquireFailed:
            continue
        except InvalidTransitionError:
            continue

    # 9. Unified exit: commit to release host FOR UPDATE lock
    if claimed or recovered_db_mutated:
        await db.commit()
    else:
        await db.rollback()

    return claimed, fencing_token_map


# 不占用主机刷机的运行子状态：作业仍是 RUNNING，但已离开刷机步骤（#3892 / ADR-0069 D3.3）。
_FLASH_LANE_IDLE_EXECUTION_STATES = ("WAITING_BARRIER", "PATROL_SLEEP")
_VBUS_IDLE_EXECUTION_STATES = _FLASH_LANE_IDLE_EXECUTION_STATES
_UTC_MIN = datetime.min.replace(tzinfo=timezone.utc)


async def _active_flash_lane_job_ids(db: AsyncSession, host_id: str) -> set[int]:
    """返回同主机当前仍占用刷机通道的 RUNNING 作业 ID 集合（ADR-0069 D2.3/D3.3）。"""
    rows = await db.execute(
        select(JobInstance.id, JobInstance.pipeline_def).where(
            JobInstance.host_id == host_id,
            JobInstance.status == JobStatus.RUNNING.value,
            func.coalesce(JobInstance.execution_state, "").notin_(
                _FLASH_LANE_IDLE_EXECUTION_STATES
            ),
        )
    )
    return {
        row[0] for row in rows.all() if is_flash_lane_pipeline(row[1])
    }


async def _claimable_flash_lane_jobs(
    db: AsyncSession,
    *,
    host_id: str,
    flash_lane_limit: int,
    remaining_normal_capacity: int,
    vbus_slots: int,
    online_head_jobs: List[JobInstance],
    queried_online_device_ids: set[int],
) -> List[JobInstance]:
    """在统一 ``K`` 配额内按 FIFO ``(created_at, id)`` 发放刷机通道作业（ADR-0069 D2.3）。

    包含两类候选：
    1) ``remaining_normal_capacity > 0`` 时，在线健康设备上的非 ``vbus_cycle`` 刷机作业；
    2) ``vbus_slots > 0`` 时，满足 ADR-0063 D4 豁免（未退役、非 ERROR、非 unauthorized、无 ACTIVE 租约）
       设备上的 ``vbus_cycle`` 作业。
    """
    active_lanes = len(await _active_flash_lane_job_ids(db, host_id))
    available_lanes = max(0, flash_lane_limit - active_lanes)
    if available_lanes <= 0:
        return []
    if remaining_normal_capacity <= 0 and vbus_slots <= 0:
        return []

    candidates_by_id: Dict[int, JobInstance] = {}
    if remaining_normal_capacity > 0:
        for job in online_head_jobs:
            if is_flash_lane_pipeline(job.pipeline_def) and not is_vbus_flash_pipeline(job.pipeline_def):
                candidates_by_id[job.id] = job

    if vbus_slots > 0:
        device_rows = await db.execute(
            select(Device.id).where(
                Device.host_id == host_id,
                Device.retired_at.is_(None),
                # ADR-0063 D4 第 2 条 / §8 第 4 条：只豁免离线，不豁免 device_error / unauthorized。
                Device.status != DeviceStatus.ERROR.value,
                func.coalesce(Device.adb_state, "") != "unauthorized",
            )
        )
        vbus_device_ids = [row[0] for row in device_rows.all()]
        if vbus_device_ids:
            busy_rows = await db.execute(
                select(DeviceLease.device_id).where(
                    DeviceLease.device_id.in_(vbus_device_ids),
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
            busy = {row[0] for row in busy_rows.all()}
            vbus_free_ids = [did for did in vbus_device_ids if did not in busy]
            vbus_free_set = set(vbus_free_ids)
            for job in online_head_jobs:
                if job.device_id in vbus_free_set and is_vbus_flash_pipeline(job.pipeline_def):
                    candidates_by_id[job.id] = job

            remaining_vbus_device_ids = [
                did for did in vbus_free_ids if did not in queried_online_device_ids
            ]
            if remaining_vbus_device_ids:
                rn = func.row_number().over(
                    partition_by=JobInstance.device_id,
                    order_by=(JobInstance.created_at, JobInstance.id),
                ).label("rn")
                ranked = (
                    select(JobInstance.id, rn)
                    .join(PlanRun, PlanRun.id == JobInstance.plan_run_id)
                    .where(
                        JobInstance.device_id.in_(remaining_vbus_device_ids),
                        JobInstance.status == JobStatus.PENDING.value,
                        PlanRun.status == "RUNNING",
                    )
                ).subquery("vbus_ranked")
                vbus_heads = (await db.execute(
                    select(JobInstance)
                    .join(ranked, JobInstance.id == ranked.c.id)
                    .where(ranked.c.rn == 1)
                    .order_by(JobInstance.created_at, JobInstance.id)
                    .with_for_update(of=JobInstance.__table__, skip_locked=True)
                )).scalars().all()
                for job in vbus_heads:
                    if is_vbus_flash_pipeline(job.pipeline_def):
                        candidates_by_id[job.id] = job

    selected: List[JobInstance] = []
    rem_norm = remaining_normal_capacity
    rem_vbus = vbus_slots
    for job in sorted(
        candidates_by_id.values(),
        key=lambda j: (_as_utc(j.created_at) or _UTC_MIN, j.id),
    ):
        if len(selected) >= available_lanes:
            break
        if is_vbus_flash_pipeline(job.pipeline_def):
            if rem_vbus <= 0:
                continue
            rem_vbus -= 1
        else:
            if rem_norm <= 0:
                continue
            rem_norm -= 1
        selected.append(job)
    return selected


async def claim_agent_jobs(
    db: AsyncSession,
    payload: ClaimRequest,
) -> List[JobOut]:
    """Find PENDING jobs for devices on this host, claim up to `capacity`.

    Per-device deduplication: only one job per device is claimed per call.
    Uses device_leases as the sole conflict source (Phase 2c).
    Response includes device_serial + watcher_policy for Agent JobSession boot.
    """
    from backend.services.agent_version_gate import (
        agent_version_is_supported,
        resolve_agent_min_version,
    )

    minimum_version = resolve_agent_min_version()
    if minimum_version and not agent_version_is_supported(
        payload.agent_version, minimum_version,
    ):
        raise UpgradeRequired({
            "code": "AGENT_UPGRADE_REQUIRED",
            "agent_version": payload.agent_version,
            "minimum_version": minimum_version,
        })

    network_session_map: Dict[int, Dict[str, Any]] = {}
    claimed, fencing_token_map = await claim_jobs_for_host(
        db, payload.host_id, payload.capacity, payload.agent_instance_id,
        vbus_slots=payload.vbus_slots,
        active_job_ids=payload.active_job_ids,
        network_session_out=network_session_map,
    )

    if not claimed:
        return []

    # Enrich response: device_serial + watcher_policy(from Plan)
    serial_map, watcher_policy_map = await enrich_job_metadata(db, claimed)

    # ADR-0026 Step 5b: resolve PlanRunHost rows so the Agent's Coordinator
    # knows which host-group projection to update.
    prh_by_key: Dict[tuple[int, str], tuple[int, int]] = {}
    plan_run_ids = {j.plan_run_id for j in claimed if j.plan_run_id}
    if plan_run_ids:
        prh_rows = (await db.execute(
            select(
                PlanRunHost.plan_run_id,
                PlanRunHost.host_id,
                PlanRunHost.id,
                PlanRunHost.total_job_count,
                PlanRunHost.device_count,
            )
            .where(
                PlanRunHost.plan_run_id.in_(plan_run_ids),
                PlanRunHost.host_id == payload.host_id,
            )
        )).all()
        prh_by_key = {
            (r.plan_run_id, r.host_id): (
                r.id,
                int(r.total_job_count or r.device_count or 0),
            )
            for r in prh_rows
        }

    out: list = []
    for j in claimed:
        prh_info = prh_by_key.get((j.plan_run_id, j.host_id))
        out.append(
            JobOut(
                id=j.id, plan_run_id=j.plan_run_id,
                plan_id=j.plan_id, device_id=j.device_id,
                device_serial=serial_map.get(j.device_id),
                host_id=j.host_id, status=j.status,
                # U4b / D5.6：响应副本按冻结能力剥离 atomic_*；库内 pipeline_def 不变。
                pipeline_def=pipeline_def_for_agent(
                    j.pipeline_def, j.negotiated_capabilities,
                ),
                watcher_policy=watcher_policy_map.get(j.id),
                fencing_token=fencing_token_map[j.id],
                plan_run_host_id=prh_info[0] if prh_info else None,
                plan_run_host_total_job_count=prh_info[1] if prh_info else None,
                started_at=_iso_or_none(j.started_at),
                network_session=network_session_map.get(j.id),
                segment_bindings=extract_frozen_segments_from_pipeline_def(
                    j.id, j.pipeline_def
                ),
            )
        )
    return out

# 路由 / 既有测试用的私有名别名。
_enrich_job_metadata = enrich_job_metadata
_claim_jobs_for_host = claim_jobs_for_host
_LockAcquireFailed = LockAcquireFailed
