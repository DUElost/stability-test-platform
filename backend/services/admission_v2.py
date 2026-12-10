"""V2 零同步 RPC 纯异步准入引擎（ADR-0074 D4）。

核心设计原则：
1. **彻底消除 PRECHECK 同步网络 RPC**：绝不调用 ``verify_scripts`` RPC 或同步 SFTP 推脚本
   （根治 ``#4397`` / ``#3422`` 单机失联拖垮整批准入）；
2. **仅从 NATS KV ``host_capabilities`` + 纯异步 PG 短事务核验主机与包就绪态**：
   失联/陈旧主机 0 阻塞即时判定为可重试 blocker；缺包/版本落后主机向 ``STP_COMMANDS``
   发布幂等异步拉包指令后将 ``PlanRun`` 写回 ``QUEUED``（保留 ``enqueued_at``，遵守
   ADR-0026 不变量 ④）；
3. **有界墙钟预算（默认 ≤15s）**：单次准入尝试超时即回队，绝不永久悬挂 ``PRECHECK``；
4. **死锁安全行锁序（ADR-0074 D4.3）**：Phase B 单短异步事务严格按
   ``PlanRun`` → ``PlanRunHost`` → ``Host`` → ``Device`` 稳定升序加锁，原子物化作业、
   递增代次租约与 ``execution_epoch=1`` 派发指令。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import time
from typing import Any, Callable, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from backend.api.schemas.telemetry_v2 import AdmissionEvaluateOut, HostReadinessItem
from backend.core.database import AsyncSessionLocal
from backend.core.nats_bus import (
    NatsBus,
    NatsBusError,
    get_nats_bus,
    is_nats_enabled,
    is_nats_ready,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import get_telemetry_admission_v2_settings
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.script import Script
from backend.services.errors import NotFound, ServiceUnavailable
from backend.services.plan_dispatcher_core import build_lifecycle_from_snapshot
from backend.services.state_machine import PlanRunStateMachine
from backend.services.telemetry_kv import encode_kv_segment, read_host_capabilities
from backend.services.vbus_flash_admission import is_vbus_flash_snapshot

logger = logging.getLogger(__name__)

DEFAULT_LEASE_TTL_SECONDS = 300
DEFAULT_ADMISSION_RETRY_BACKOFF_SECONDS = 30
_ACTIVE_JOB_STATUSES = (
    JobStatus.PENDING.value,
    JobStatus.RUNNING.value,
    JobStatus.UNKNOWN.value,
)


def is_admission_v2_enabled() -> bool:
    return bool(get_telemetry_admission_v2_settings().stp_v2_admission_enabled)


def _require_nats_bus(bus: Optional[NatsBus]) -> NatsBus:
    if bus is not None:
        return bus
    if not is_nats_enabled() or not is_nats_ready():
        raise ServiceUnavailable(
            {
                "code": "V2_NATS_UNAVAILABLE",
                "message": "V2 NATS JetStream bus is disabled or not connected",
            }
        )
    try:
        return get_nats_bus()
    except NatsBusError as exc:
        raise ServiceUnavailable(
            {"code": "V2_NATS_UNAVAILABLE", "message": str(exc)}
        ) from exc


def _extract_required_capabilities(snapshot: dict[str, Any]) -> set[str]:
    caps: set[str] = set()
    top = snapshot.get("required_capabilities")
    if isinstance(top, list):
        caps.update(str(c).strip() for c in top if str(c).strip())
    for step in snapshot.get("steps") or []:
        if not isinstance(step, dict):
            continue
        req = step.get("requires_agent_capabilities")
        if isinstance(req, list):
            caps.update(str(c).strip() for c in req if str(c).strip())
    return caps


async def _load_expected_scripts_async(
    session: AsyncSession,
    plan_run: PlanRun,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """纯异步解析 ``plan_snapshot ∩ active Script`` 期望清单，返回 ``(expected, unresolved)``。"""
    snapshot = plan_run.plan_snapshot or {}
    keys: set[tuple[str, str]] = set()
    for step in snapshot.get("steps") or []:
        if isinstance(step, dict) and step.get("script_name") and step.get("script_version"):
            keys.add((str(step["script_name"]), str(step["script_version"])))
    auto_td = snapshot.get("auto_teardown_network")
    if (
        isinstance(auto_td, dict)
        and auto_td.get("script_name")
        and auto_td.get("script_version")
    ):
        keys.add((str(auto_td["script_name"]), str(auto_td["script_version"])))
    if not keys:
        return [], []

    rows = (
        await session.execute(
            select(
                Script.name,
                Script.version,
                Script.content_sha256,
                Script.package_sha256,
            ).where(Script.is_active.is_(True))
        )
    ).all()

    found_keys: set[tuple[str, str]] = set()
    expected: list[dict[str, str]] = []
    for row in rows:
        pair = (str(row.name), str(row.version))
        if pair not in keys:
            continue
        found_keys.add(pair)
        expected.append(
            {
                "name": pair[0],
                "version": pair[1],
                "sha256": str(row.package_sha256 or row.content_sha256 or ""),
                "kind": "script",
            }
        )
    expected.sort(key=lambda item: (item["name"], item["version"]))
    unresolved = [
        {"name": name, "version": version, "reason": "script_inactive_or_missing"}
        for name, version in sorted(keys - found_keys)
    ]
    return expected, unresolved


async def _publish_package_sync_command(
    bus: NatsBus,
    *,
    plan_run_id: int,
    host_id: str,
    missing_packages: list[dict[str, str]],
) -> bool:
    """向 NATS ``STP_COMMANDS`` 发布异步拉包指令（去重幂等，零同步等待）。"""
    payload_dict = {
        "command": "sync_packages",
        "plan_run_id": plan_run_id,
        "host_id": host_id,
        "packages": missing_packages,
        "emitted_at_unix_ms": int(datetime.now(timezone.utc).timestamp() * 1000),
    }
    raw = json.dumps(payload_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(
        json.dumps(missing_packages, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    subject = f"stp.commands.host.{encode_kv_segment(host_id)}.sync_packages"
    await bus.publish_jetstream(
        subject,
        raw,
        msg_id=f"sync-pkg:{plan_run_id}:{host_id}:{digest}",
    )
    return True


async def evaluate_hosts_from_kv(
    *,
    plan_run_id: int,
    host_ids: list[str],
    retired_host_ids: set[str],
    expected_scripts: list[dict[str, str]],
    required_capabilities: set[str],
    bus: NatsBus,
    publish_sync_commands: bool = True,
    now: Optional[datetime] = None,
) -> AdmissionEvaluateOut:
    """零同步 RPC 评估一组主机就绪态：并发读 NATS KV ``host_capabilities``。"""
    t0 = time.perf_counter()
    ts = now or datetime.now(timezone.utc)
    ordered_hosts = sorted(set(host_ids))

    # 1) 退役主机属于确定性致命错误（ADR-0038 D5/D5bis）：不发同步指令、不重试排队
    if retired_host_ids:
        retired_sorted = sorted(retired_host_ids)
        host_results = [
            HostReadinessItem(
                host_id=hid,
                ready=False,
                status="host_retired",
                reason="host_retired",
            )
            for hid in retired_sorted
        ]
        blockers = [{"host_id": hid, "reason": "host_retired"} for hid in retired_sorted]
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="fatal",
            fatal_reason="HOST_RETIRED",
            host_results=host_results,
            blockers=blockers,
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 3),
        )

    # 2) 并发读取全部目标主机 KV 能力快照（失联主机 0 阻塞直接返回 None）
    snapshots = await asyncio.gather(
        *(read_host_capabilities(hid, bus=bus, now=ts) for hid in ordered_hosts)
    )

    host_results: list[HostReadinessItem] = []
    blockers: list[dict[str, Any]] = []
    sync_tasks: list[tuple[int, str, list[dict[str, str]]]] = []

    for idx, (hid, snap) in enumerate(zip(ordered_hosts, snapshots, strict=True)):
        if snap is None or snap.stale:
            age = snap.age_seconds if snap is not None else None
            item = HostReadinessItem(
                host_id=hid,
                ready=False,
                status="stale_or_missing",
                reason="host_capabilities_stale_or_missing",
                capability_age_seconds=age,
            )
            host_results.append(item)
            blockers.append(
                {
                    "host_id": hid,
                    "reason": "host_capabilities_stale_or_missing",
                    "capability_age_seconds": age,
                }
            )
            continue

        # 核验能力集（ADR-0064 D2）
        missing_caps = sorted(required_capabilities - set(snap.capabilities))
        if missing_caps:
            item = HostReadinessItem(
                host_id=hid,
                ready=False,
                status="capabilities_missing",
                reason="agent_capabilities_missing",
                missing_capabilities=missing_caps,
                capability_age_seconds=snap.age_seconds,
            )
            host_results.append(item)
            blockers.append(
                {
                    "host_id": hid,
                    "reason": "agent_capabilities_missing",
                    "missing_capabilities": missing_caps,
                }
            )
            continue

        # 核验脚本/工具包摘要
        installed_index = {
            (p.name, p.version): p.sha256 for p in snap.installed_packages
        }
        missing_pkgs: list[dict[str, str]] = []
        for exp in expected_scripts:
            actual_sha = installed_index.get((exp["name"], exp["version"]))
            expected_sha = exp["sha256"]
            if actual_sha is None or (expected_sha and actual_sha != expected_sha):
                missing_pkgs.append(
                    {
                        "name": exp["name"],
                        "version": exp["version"],
                        "expected_sha256": expected_sha,
                        "actual_sha256": actual_sha or "",
                    }
                )

        if missing_pkgs:
            item = HostReadinessItem(
                host_id=hid,
                ready=False,
                status="packages_outdated",
                reason="packages_sync_pending",
                missing_packages=missing_pkgs,
                capability_age_seconds=snap.age_seconds,
            )
            host_results.append(item)
            blockers.append(
                {
                    "host_id": hid,
                    "reason": "packages_sync_pending",
                    "missing_packages": missing_pkgs,
                }
            )
            if publish_sync_commands:
                sync_tasks.append((idx, hid, missing_pkgs))
            continue

        host_results.append(
            HostReadinessItem(
                host_id=hid,
                ready=True,
                status="ready",
                capability_age_seconds=snap.age_seconds,
            )
        )

    if sync_tasks:
        published = await asyncio.gather(
            *(
                _publish_package_sync_command(
                    bus,
                    plan_run_id=plan_run_id,
                    host_id=hid,
                    missing_packages=pkgs,
                )
                for _, hid, pkgs in sync_tasks
            )
        )
        for (idx, _, _), ok_pub in zip(sync_tasks, published, strict=True):
            host_results[idx].sync_command_published = bool(ok_pub)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 3)
    if blockers:
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="retryable",
            queue_reason="HOST_NOT_READY",
            host_results=host_results,
            blockers=blockers,
            elapsed_ms=elapsed_ms,
        )

    return AdmissionEvaluateOut(
        plan_run_id=plan_run_id,
        ready_to_admit=True,
        outcome="ready",
        host_results=host_results,
        blockers=[],
        elapsed_ms=elapsed_ms,
    )


async def evaluate_plan_run_readiness_v2(
    plan_run_id: int,
    *,
    bus: Optional[NatsBus] = None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    publish_sync_commands: bool = False,
) -> AdmissionEvaluateOut:
    """只读/演练入口：从 PG 异步读 PlanRun 快照并基于 NATS KV 评估全部主机就绪态。"""
    active_bus = _require_nats_bus(bus)
    async with session_factory() as session:
        pr = await session.get(PlanRun, plan_run_id)
        if pr is None:
            raise NotFound(
                {"code": "PLAN_RUN_NOT_FOUND", "message": f"PlanRun {plan_run_id} not found"}
            )
        host_ids = [
            str(r[0])
            for r in (
                await session.execute(
                    select(PlanRunHost.host_id)
                    .where(PlanRunHost.plan_run_id == plan_run_id)
                    .order_by(PlanRunHost.host_id)
                )
            ).all()
        ]
        retired_ids = {
            str(r[0])
            for r in (
                await session.execute(
                    select(Host.id)
                    .where(Host.id.in_(host_ids), Host.retired_at.is_not(None))
                )
            ).all()
        } if host_ids else set()
        expected_scripts, unresolved_scripts = await _load_expected_scripts_async(session, pr)
        required_caps = _extract_required_capabilities(pr.plan_snapshot or {})

    if not retired_ids and unresolved_scripts:
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="fatal",
            fatal_reason="script_version_inactive_or_missing",
            blockers=unresolved_scripts,
            elapsed_ms=0.0,
        )
    if not expected_scripts and not retired_ids:
        return AdmissionEvaluateOut(
            plan_run_id=plan_run_id,
            ready_to_admit=False,
            outcome="fatal",
            fatal_reason="no_expected_scripts",
            blockers=[{"reason": "no_expected_scripts"}],
            elapsed_ms=0.0,
        )

    return await evaluate_hosts_from_kv(
        plan_run_id=plan_run_id,
        host_ids=host_ids,
        retired_host_ids=retired_ids,
        expected_scripts=expected_scripts,
        required_capabilities=required_caps,
        bus=active_bus,
        publish_sync_commands=publish_sync_commands,
    )


async def _requeue_plan_run_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
    queue_reason: str,
    blockers: list[dict[str, Any]],
    backoff_seconds: int = DEFAULT_ADMISSION_RETRY_BACKOFF_SECONDS,
) -> bool:
    """ADR-0026 不变量 ④：竞争/未就绪写回 QUEUED，保留 enqueued_at，带 ownership CAS。"""
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun).where(PlanRun.id == plan_run_id).with_for_update()
            )
        ).scalar_one_or_none()
        if (
            pr is None
            or pr.status != PlanRunStatus.PRECHECK.value
            or pr.admission_attempt_id != attempt_id
        ):
            await session.rollback()
            return False

        PlanRunStateMachine.transition(pr, PlanRunStatus.QUEUED, reason=f"v2_requeue:{queue_reason}")
        pr.queue_reason = queue_reason
        pr.next_admission_at = now + timedelta(seconds=backoff_seconds)
        pr.admission_attempt_id = None
        pr.precheck_started_at = None
        run_ctx = dict(pr.run_context or {})
        run_ctx["queue_blockers"] = blockers
        pr.run_context = run_ctx
        flag_modified(pr, "run_context")
        await session.commit()
        return True


async def _fail_plan_run_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
    reason: str,
    detail: dict[str, Any],
) -> bool:
    """确定性致命失败：PRECHECK → FAILED（带 ownership CAS）。"""
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun).where(PlanRun.id == plan_run_id).with_for_update()
            )
        ).scalar_one_or_none()
        if (
            pr is None
            or pr.status != PlanRunStatus.PRECHECK.value
            or pr.admission_attempt_id != attempt_id
        ):
            await session.rollback()
            return False

        PlanRunStateMachine.transition(pr, PlanRunStatus.FAILED, reason=f"v2_fatal:{reason}")
        pr.ended_at = now
        pr.admission_attempt_id = None
        pr.precheck_started_at = None
        pr.result_summary = {"dispatch_failed": True, "reason": reason, **detail}
        run_ctx = dict(pr.run_context or {})
        dispatch_state = dict(run_ctx.get("dispatch_state") or {})
        dispatch_state["status"] = "failed"
        dispatch_state["last_error"] = reason
        dispatch_state["completed_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        run_ctx["dispatch_state"] = dispatch_state
        pr.run_context = run_ctx
        flag_modified(pr, "result_summary")
        flag_modified(pr, "run_context")
        await session.commit()
        return True


async def _commit_admission_tx_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Phase B 纯异步短事务（ADR-0074 D4.3）：稳定锁序复核设备、签发租约并物化作业。

    返回 ``(outcome, detail_or_summary, dispatch_payloads)``，其中 ``outcome`` 为
    ``"admitted" | "skipped_not_owner" | "retryable" | "fatal"``。
    """
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        # 1) PlanRun FOR UPDATE + ownership CAS
        pr = (
            await session.execute(
                select(PlanRun).where(PlanRun.id == plan_run_id).with_for_update()
            )
        ).scalar_one_or_none()
        if (
            pr is None
            or pr.status != PlanRunStatus.PRECHECK.value
            or pr.admission_attempt_id != attempt_id
        ):
            await session.rollback()
            return "skipped_not_owner", {}, []

        # 2) PlanRunHost FOR UPDATE ORDER BY host_id
        host_rows = (
            await session.execute(
                select(PlanRunHost)
                .where(PlanRunHost.plan_run_id == plan_run_id)
                .order_by(PlanRunHost.host_id)
                .with_for_update()
            )
        ).scalars().all()

        targets = (
            await session.execute(
                select(PlanRunTargetDevice)
                .where(PlanRunTargetDevice.plan_run_id == plan_run_id)
                .order_by(PlanRunTargetDevice.sort_order, PlanRunTargetDevice.device_id)
            )
        ).scalars().all()
        if not targets:
            await session.rollback()
            return "fatal", {"reason": "snapshot_missing_targets"}, []

        host_ids = sorted({h.host_id for h in host_rows})
        device_ids = sorted({t.device_id for t in targets})

        # 3) Host FOR UPDATE ORDER BY id -> 4) Device FOR UPDATE ORDER BY id
        hosts = (
            await session.execute(
                select(Host).where(Host.id.in_(host_ids)).order_by(Host.id).with_for_update()
            )
        ).scalars().all() if host_ids else []
        hosts_by_id = {h.id: h for h in hosts}

        devices = (
            await session.execute(
                select(Device).where(Device.id.in_(device_ids)).order_by(Device.id).with_for_update()
            )
        ).scalars().all() if device_ids else []
        devices_by_id = {d.id: d for d in devices}

        active_lease_ids = set(
            (
                await session.execute(
                    select(DeviceLease.device_id).where(
                        DeviceLease.device_id.in_(device_ids),
                        DeviceLease.status == LeaseStatus.ACTIVE.value,
                    )
                )
            ).scalars().all()
        )
        active_job_device_ids = set(
            (
                await session.execute(
                    select(JobInstance.device_id).where(
                        JobInstance.device_id.in_(device_ids),
                        JobInstance.status.in_(_ACTIVE_JOB_STATUSES),
                    )
                )
            ).scalars().all()
        )

        allow_offline = is_vbus_flash_snapshot(pr.plan_snapshot)
        fatal_issues: list[dict[str, Any]] = []
        retryable_issues: list[dict[str, Any]] = []
        drifted: list[dict[str, Any]] = []

        for t in targets:
            dev = devices_by_id.get(t.device_id)
            if dev is None:
                fatal_issues.append({"device_id": t.device_id, "reason": "device_not_found"})
                continue
            if dev.retired_at is not None:
                fatal_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "device_retired"})
                continue
            if not dev.host_id:
                fatal_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "no_host"})
                continue
            if dev.host_id != t.host_id_snapshot:
                drifted.append(
                    {
                        "device_id": dev.id,
                        "host_id_snapshot": t.host_id_snapshot,
                        "current_host_id": dev.host_id,
                        "reason": "host_drift",
                    }
                )
                continue
            host = hosts_by_id.get(dev.host_id)
            if host is None:
                fatal_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "no_host"})
                continue
            if host.retired_at is not None:
                fatal_issues.append({"device_id": dev.id, "host_id": host.id, "reason": "host_retired"})
                continue
            if dev.id in active_lease_ids or dev.id in active_job_device_ids:
                retryable_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "device_busy"})
                continue
            if not allow_offline and not dev.adb_connected:
                retryable_issues.append({"device_id": dev.id, "serial": dev.serial, "reason": "device_offline"})

        if fatal_issues:
            await session.rollback()
            reason = (
                "HOST_RETIRED"
                if any(item["reason"] == "host_retired" for item in fatal_issues)
                else "devices_unavailable_at_admission"
            )
            return "fatal", {"reason": reason, "unavailable_devices": fatal_issues}, []

        if drifted:
            await session.rollback()
            return "fatal", {"reason": "device_host_drift", "drifted_devices": drifted}, []

        if retryable_issues:
            await session.rollback()
            return "retryable", {"queue_reason": "DEVICE_BUSY", "blockers": retryable_issues}, []

        # 5) 原子物化 JobInstance + DeviceLease（单调代次 + execution_epoch=1）
        pipeline_def = build_lifecycle_from_snapshot(pr.plan_snapshot)
        dispatches: list[dict[str, Any]] = []
        per_host_counts: dict[str, int] = {h.host_id: 0 for h in host_rows}

        try:
            for t in targets:
                dev = devices_by_id[t.device_id]
                host = hosts_by_id[dev.host_id]
                job = JobInstance(
                    plan_run_id=pr.id,
                    plan_id=pr.plan_id,
                    device_id=dev.id,
                    host_id=dev.host_id,
                    status=JobStatus.PENDING.value,
                    pipeline_def=pipeline_def,
                )
                session.add(job)
                await session.flush()

                dev.lease_generation = int(dev.lease_generation or 0) + 1
                fencing_str = f"{dev.id}:{dev.lease_generation}:{uuid.uuid4().hex[:12]}"
                lease = DeviceLease(
                    device_id=dev.id,
                    job_id=job.id,
                    host_id=dev.host_id,
                    lease_type=LeaseType.JOB.value,
                    status=LeaseStatus.ACTIVE.value,
                    fencing_token=fencing_str,
                    lease_generation=dev.lease_generation,
                    agent_instance_id=host.last_agent_instance_id or "v2-pending",
                    acquired_at=now,
                    renewed_at=now,
                    expires_at=now + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS),
                )
                session.add(lease)
                dev.status = "BUSY"
                per_host_counts[dev.host_id] = per_host_counts.get(dev.host_id, 0) + 1
                dispatches.append(
                    {
                        "plan_run_id": pr.id,
                        "root_plan_run_id": pr.root_plan_run_id or pr.id,
                        "job_id": job.id,
                        "host_id": dev.host_id,
                        "device_serial": dev.serial,
                        "execution_epoch": 1,
                        "lease_fencing_token": dev.lease_generation,
                    }
                )

            pr.total_job_count = len(targets)
            for h_row in host_rows:
                h_row.status = "ADMITTED"
                h_row.admitted_at = now
                h_row.total_job_count = per_host_counts.get(h_row.host_id, 0)

            PlanRunStateMachine.transition(pr, PlanRunStatus.RUNNING, reason="v2_admitted")
            pr.started_at = now
            pr.queue_reason = None
            pr.next_admission_at = None
            pr.precheck_started_at = None
            run_ctx = dict(pr.run_context or {})
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            dispatch_state["status"] = "completed"
            dispatch_state["completed_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
            dispatch_state["last_error"] = None
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            err_text = str(exc.orig or exc)
            if (
                "uq_job_active_per_device" in err_text
                or "uq_device_leases_active_per_device" in err_text
            ):
                return (
                    "retryable",
                    {"queue_reason": "DEVICE_BUSY", "blockers": [{"reason": "device_claimed_concurrently"}]},
                    [],
                )
            raise

    return "admitted", {"jobs_created": len(dispatches)}, dispatches


async def _publish_dispatch_commands(bus: NatsBus, dispatches: list[dict[str, Any]]) -> int:
    """将已提交的作业派发指令封装为 Protobuf ``StageDispatchCommand`` 发往 NATS ``STP_COMMANDS``。"""
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    tasks = []
    for item in dispatches:
        cmd = agent_v2_pb2.StageDispatchCommand(
            command_id=f"dispatch-{item['job_id']}-e{item['execution_epoch']}",
            plan_run_id=item["plan_run_id"],
            root_plan_run_id=item["root_plan_run_id"],
            job_id=item["job_id"],
            host_id=item["host_id"],
            device_serial=item["device_serial"],
            execution_epoch=item["execution_epoch"],
            lease_fencing_token=item["lease_fencing_token"],
            dispatched_at_unix_ms=now_ms,
        )
        env = agent_v2_pb2.Envelope(
            schema_version=2,
            trace_id=f"admit:{item['plan_run_id']}:{item['job_id']}",
            emitted_at_unix_ms=now_ms,
            stage_dispatch=cmd,
        )
        subject = f"stp.commands.host.{encode_kv_segment(item['host_id'])}.dispatch"
        tasks.append(
            bus.publish_jetstream(
                subject,
                env.SerializeToString(),
                msg_id=cmd.command_id,
            )
        )
    if tasks:
        await asyncio.gather(*tasks)
    return len(tasks)


async def admit_plan_run_v2(
    plan_run_id: int,
    attempt_id: str,
    *,
    bus: Optional[NatsBus] = None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    wall_budget_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """V2 零同步 RPC 纯异步准入主入口（有界墙钟预算，默认 ≤15s，ADR-0074 D4）。"""
    active_bus = _require_nats_bus(bus)
    budget = (
        wall_budget_seconds
        if wall_budget_seconds is not None
        else get_telemetry_admission_v2_settings().stp_v2_admission_wall_budget_seconds
    )

    async def _attempt_body() -> dict[str, Any]:
        # Phase A：零锁读取 + NATS KV 并发核验（零同步 RPC）
        eval_out = await evaluate_plan_run_readiness_v2(
            plan_run_id,
            bus=active_bus,
            session_factory=session_factory,
            publish_sync_commands=True,
        )
        if eval_out.outcome == "fatal":
            await _fail_plan_run_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                reason=eval_out.fatal_reason or "admission_fatal",
                detail={"hosts": eval_out.blockers},
            )
            return {"outcome": "fatal", "reason": eval_out.fatal_reason, "blockers": eval_out.blockers}

        if eval_out.outcome == "retryable":
            await _requeue_plan_run_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                queue_reason=eval_out.queue_reason or "HOST_NOT_READY",
                blockers=eval_out.blockers,
            )
            return {
                "outcome": "requeued",
                "queue_reason": eval_out.queue_reason,
                "blockers": eval_out.blockers,
            }

        # Phase B：单短异步事务落单
        outcome, detail, dispatches = await _commit_admission_tx_async(
            session_factory,
            plan_run_id=plan_run_id,
            attempt_id=attempt_id,
        )
        if outcome == "fatal":
            reason = str(detail.pop("reason", "admission_fatal"))
            await _fail_plan_run_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                reason=reason,
                detail=detail,
            )
            return {"outcome": "fatal", "reason": reason, **detail}
        if outcome == "retryable":
            q_reason = str(detail.get("queue_reason", "DEVICE_BUSY"))
            blockers = list(detail.get("blockers") or [])
            await _requeue_plan_run_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                queue_reason=q_reason,
                blockers=blockers,
            )
            return {"outcome": "requeued", "queue_reason": q_reason, "blockers": blockers}
        if outcome == "admitted":
            dispatched = await _publish_dispatch_commands(active_bus, dispatches)
            return {"outcome": "admitted", "jobs_created": len(dispatches), "commands_published": dispatched}
        return {"outcome": outcome}

    try:
        return await asyncio.wait_for(_attempt_body(), timeout=budget)
    except asyncio.TimeoutError:
        logger.warning(
            "v2_admission_wall_budget_exceeded plan_run=%d budget=%.1fs",
            plan_run_id,
            budget,
        )
        await _requeue_plan_run_async(
            session_factory,
            plan_run_id=plan_run_id,
            attempt_id=attempt_id,
            queue_reason="PRECHECK_STALE",
            blockers=[{"reason": "admission_wall_budget_exceeded", "budget_seconds": budget}],
        )
        return {"outcome": "requeued", "queue_reason": "PRECHECK_STALE"}
