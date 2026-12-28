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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import time
from typing import Any, Callable, Optional
import uuid

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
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
from backend.models.delivery_v2 import V2DeliveryPackage
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.script import Script
from backend.services.errors import NotFound, ServiceUnavailable
from backend.services.plan_dispatcher_core import build_lifecycle_from_snapshot
from backend.services.plan_run_context import abort_pending_job_ids, run_abort_pending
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


async def classify_plan_run_engine(
    session: AsyncSession,
    *,
    plan_run_id: Optional[int] = None,
    root_plan_run_id: Optional[int] = None,
) -> str:
    """统一只读引擎判据：返回 ``v1`` / ``v2`` / ``mixed``。

    - 根树模式（传 ``root_plan_run_id``）：聚合根任务树内全部 PlanRun，兼容仅含
      ``v2_delivery_package`` 的存量单测；
    - 单 Run 模式（仅传 ``plan_run_id``）：只查该 PlanRun 自身的
      ``run_context["execution_engine"]`` 与 ``v2_job_stream_state`` / ``v2_log_occurrence``，
      严禁查根树级 ``v2_delivery_package`` 污染纯 V1 子 Run；
    - 认 ``run_context["execution_engine"] == "v2"`` 或存在对应模式内的 V2 事实行，
      兼容无永久标记的存量单测与预演数据。
    """
    if (plan_run_id is None) == (root_plan_run_id is None):
        raise ValueError("exactly one of plan_run_id or root_plan_run_id is required")

    tree_mode = root_plan_run_id is not None
    if tree_mode:
        root_id = int(root_plan_run_id)
        runs = (
            await session.execute(
                select(PlanRun).where(
                    or_(PlanRun.id == root_id, PlanRun.root_plan_run_id == root_id)
                )
            )
        ).scalars().all()
        if not runs:
            anchor = await session.get(PlanRun, root_id)
            if anchor is None:
                return "v1"
            runs = [anchor]
            root_id = int(anchor.root_plan_run_id or anchor.id)
    else:
        anchor = await session.get(PlanRun, int(plan_run_id))
        if anchor is None:
            return "v1"
        runs = [anchor]
        root_id = int(anchor.root_plan_run_id or anchor.id)

    run_ids = [int(run.id) for run in runs]
    job_rows = (
        await session.execute(
            select(JobInstance.id, JobInstance.plan_run_id).where(
                JobInstance.plan_run_id.in_(run_ids)
            )
        )
    ).mappings().all()
    job_ids = [int(row["id"]) for row in job_rows]
    job_to_run = {int(row["id"]): int(row["plan_run_id"]) for row in job_rows}

    v2_run_ids: set[int] = set()
    state_conditions = [V2JobStreamState.plan_run_id.in_(run_ids)]
    if job_ids:
        state_conditions.append(V2JobStreamState.job_id.in_(job_ids))
    state_rows = (
        await session.execute(
            select(V2JobStreamState.plan_run_id, V2JobStreamState.job_id).where(
                or_(*state_conditions)
            )
        )
    ).mappings().all()
    for row in state_rows:
        rid = int(row["plan_run_id"] or 0)
        if rid in run_ids:
            v2_run_ids.add(rid)
        jid = int(row["job_id"] or 0)
        if jid in job_to_run:
            v2_run_ids.add(job_to_run[jid])

    occ_runs = (
        await session.execute(
            select(V2LogOccurrence.plan_run_id)
            .where(V2LogOccurrence.plan_run_id.in_(run_ids))
            .distinct()
        )
    ).scalars().all()
    v2_run_ids.update(int(x) for x in occ_runs if int(x) in run_ids)

    # 根树级冻结包仅在根树模式生效；单 Run 模式严禁被根树产物污染。
    tree_v2_artifact = False
    if tree_mode:
        pkg_exists = (
            await session.execute(
                select(V2DeliveryPackage.id)
                .where(V2DeliveryPackage.root_plan_run_id == root_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        tree_v2_artifact = pkg_exists is not None

    # 兼容存量无 execution_engine 键但已有 V2 事实行的数据：
    # 明确标记 v1 与 V2 证据并存才判 mixed；无任何标记的静默 Run 不稀释整棵 V2 树。
    has_v2 = tree_v2_artifact
    has_explicit_v1 = False
    mixed = False
    for run in runs:
        rid = int(run.id)
        ctx = run.run_context if isinstance(run.run_context, dict) else {}
        marker = str(ctx.get("execution_engine") or "").strip().lower()
        run_has_v2_artifact = rid in v2_run_ids
        if marker == "v1" and (run_has_v2_artifact or tree_v2_artifact):
            mixed = True
            continue
        if marker == "v2" or run_has_v2_artifact:
            has_v2 = True
        elif marker == "v1":
            has_explicit_v1 = True
        # marker 为空且无 V2 行的存量 Run 不计入显式 V1，避免 legacy 稀疏树误判 mixed
    if mixed or (has_v2 and has_explicit_v1):
        return "mixed"
    if has_v2:
        return "v2"
    return "v1"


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
            ),
            return_exceptions=True,
        )
        blocker_by_host = {
            b.get("host_id"): b for b in blockers if b.get("reason") == "packages_sync_pending"
        }
        for (idx, hid, _), pub_res in zip(sync_tasks, published, strict=True):
            if isinstance(pub_res, BaseException):
                logger.warning(
                    "v2_admission_sync_packages_publish_failed plan_run=%d host=%s err=%s",
                    plan_run_id,
                    hid,
                    pub_res,
                )
                host_results[idx].sync_command_published = False
                if hid in blocker_by_host:
                    blocker_by_host[hid]["sync_publish_error"] = str(pub_res)
            else:
                host_results[idx].sync_command_published = bool(pub_res)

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
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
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
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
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


_V2_STAGE_ENUM_BY_NAME: dict[str, int] = {
    "flash": agent_v2_pb2.WORKFLOW_STAGE_FLASH,
    "pre_test": agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST,
    "test_launch": agent_v2_pb2.WORKFLOW_STAGE_TEST_LAUNCH,
    "loop_4a_monitor": agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
    "loop_4b_log_funnel": agent_v2_pb2.WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL,
    "loop_4c_custom": agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM,
    "post_5a_disarm": agent_v2_pb2.WORKFLOW_STAGE_POST_5A_DISARM,
    "post_5b_collect": agent_v2_pb2.WORKFLOW_STAGE_POST_5B_COLLECT,
    "post_5c_cleanup": agent_v2_pb2.WORKFLOW_STAGE_POST_5C_CLEANUP,
}


def _parse_action_spec(action: str) -> tuple[int, str]:
    raw = str(action or "").strip()
    if raw.startswith("builtin:"):
        return agent_v2_pb2.ACTION_KIND_BUILTIN, raw[8:].strip()
    if raw.startswith("script:"):
        return agent_v2_pb2.ACTION_KIND_SCRIPT, raw[7:].strip()
    return agent_v2_pb2.ACTION_KIND_SCRIPT, raw


def _resolve_workflow_stage(
    lifecycle_stage: str,
    action_name: str,
    snapshot_step: Optional[dict[str, Any]] = None,
) -> int:
    if snapshot_step:
        explicit = str(
            snapshot_step.get("v2_stage") or snapshot_step.get("workflow_stage") or ""
        ).strip().lower()
        if explicit in _V2_STAGE_ENUM_BY_NAME:
            return _V2_STAGE_ENUM_BY_NAME[explicit]
    if lifecycle_stage == "init":
        if action_name.startswith("flash_"):
            return agent_v2_pb2.WORKFLOW_STAGE_FLASH
        return agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST
    if lifecycle_stage == "patrol":
        return agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR
    if lifecycle_stage == "teardown":
        return agent_v2_pb2.WORKFLOW_STAGE_POST_5A_DISARM
    return agent_v2_pb2.WORKFLOW_STAGE_UNSPECIFIED


def _build_wire_step_specs(
    pipeline_def: dict[str, Any],
    plan_snapshot: dict[str, Any],
    script_sha_index: dict[tuple[str, str], str],
) -> list[dict[str, Any]]:
    """从已合并参数的 ``pipeline_def`` 与 ``plan_snapshot`` 构造可序列化线载荷步骤清单（R5）。"""
    snapshot_steps_by_key: dict[str, dict[str, Any]] = {}
    for raw_step in plan_snapshot.get("steps") or []:
        if isinstance(raw_step, dict) and raw_step.get("step_key"):
            snapshot_steps_by_key[str(raw_step["step_key"])] = raw_step

    wire_steps: list[dict[str, Any]] = []

    def _append_step(step_def: dict[str, Any], lifecycle_stage: str, default_interval: int) -> None:
        action_kind, action_name = _parse_action_spec(str(step_def.get("action") or ""))
        action_version = str(step_def.get("version") or "")
        step_id = str(step_def.get("step_id") or f"{lifecycle_stage}-{len(wire_steps) + 1}")
        snap_step = snapshot_steps_by_key.get(step_id)
        stage_enum = _resolve_workflow_stage(lifecycle_stage, action_name, snap_step)
        params_obj = step_def.get("params") if isinstance(step_def.get("params"), dict) else {}
        params_json = json.dumps(params_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        timeout_val = max(0, int(step_def.get("timeout_seconds") or 0))
        interval_val = max(0, int(step_def.get("interval_seconds") or default_interval or 0))
        non_fatal = bool(
            step_def.get("non_fatal")
            if "non_fatal" in step_def
            else (snap_step.get("non_fatal") if snap_step else False)
        )
        req_pkgs: list[dict[str, str]] = []
        if action_kind == agent_v2_pb2.ACTION_KIND_SCRIPT and action_name and action_version:
            req_pkgs.append(
                {
                    "name": action_name,
                    "version": action_version,
                    "kind": "script",
                    "sha256": script_sha_index.get((action_name, action_version), ""),
                }
            )
        wire_steps.append(
            {
                "step_id": step_id,
                "stage": int(stage_enum),
                "action_kind": int(action_kind),
                "action_name": action_name,
                "action_version": action_version,
                "params_json": params_json,
                "timeout_seconds": timeout_val,
                "interval_seconds": interval_val,
                "non_fatal": non_fatal,
                "required_packages": req_pkgs,
            }
        )

    for step_def in pipeline_def.get("init") or []:
        if isinstance(step_def, dict):
            _append_step(step_def, "init", 0)

    patrol_cfg = pipeline_def.get("patrol")
    if isinstance(patrol_cfg, dict):
        patrol_interval = max(0, int(patrol_cfg.get("interval_seconds") or 0))
        for step_def in patrol_cfg.get("steps") or []:
            if isinstance(step_def, dict):
                _append_step(step_def, "patrol", patrol_interval)

    for step_def in pipeline_def.get("teardown") or []:
        if isinstance(step_def, dict):
            _append_step(step_def, "teardown", 0)

    return wire_steps


def _extract_dispatch_metadata(
    plan_snapshot: dict[str, Any],
    pipeline_def: dict[str, Any],
) -> tuple[str, int]:
    """提取 ``specialty_key`` 与 ``effective_duration_seconds``（R5）。"""
    plan_data = plan_snapshot.get("plan") if isinstance(plan_snapshot, dict) else {}
    if not isinstance(plan_data, dict):
        plan_data = {}
    specialty_key = str(plan_data.get("specialty_key") or "").strip()
    raw_duration = (
        plan_data.get("effective_duration_seconds")
        or plan_data.get("timeout_seconds")
        or pipeline_def.get("timeout_seconds")
        or 0
    )
    try:
        effective_duration = max(0, int(raw_duration))
    except (TypeError, ValueError):
        effective_duration = 0
    return specialty_key, effective_duration


def _build_stage_dispatch_envelope(
    item: dict[str, Any],
    *,
    now_ms: int,
) -> tuple[str, str, bytes]:
    """将单条 outbox 记录编码为 Protobuf ``Envelope(StageDispatchCommand)``（含完整步骤与参数）。"""
    step_protos = [
        agent_v2_pb2.StageStepSpec(
            step_id=str(s["step_id"]),
            stage=int(s["stage"]),
            action_kind=int(s["action_kind"]),
            action_name=str(s["action_name"]),
            action_version=str(s["action_version"]),
            params_json=str(s.get("params_json") or "{}"),
            timeout_seconds=int(s.get("timeout_seconds") or 0),
            interval_seconds=int(s.get("interval_seconds") or 0),
            non_fatal=bool(s.get("non_fatal", False)),
            required_packages=[
                agent_v2_pb2.PackageDigest(
                    name=str(p["name"]),
                    version=str(p["version"]),
                    kind=str(p.get("kind") or "script"),
                    sha256=str(p.get("sha256") or ""),
                )
                for p in (s.get("required_packages") or [])
            ],
        )
        for s in (item.get("steps") or [])
    ]
    command_id = str(item["command_id"])
    cmd = agent_v2_pb2.StageDispatchCommand(
        command_id=command_id,
        plan_run_id=int(item["plan_run_id"]),
        root_plan_run_id=int(item["root_plan_run_id"]),
        job_id=int(item["job_id"]),
        host_id=str(item["host_id"]),
        device_serial=str(item["device_serial"]),
        execution_epoch=int(item["execution_epoch"]),
        lease_fencing_token=int(item["lease_fencing_token"]),
        specialty_key=str(item.get("specialty_key") or ""),
        effective_duration_seconds=int(item.get("effective_duration_seconds") or 0),
        steps=step_protos,
        dispatched_at_unix_ms=now_ms,
    )
    env = agent_v2_pb2.Envelope(
        schema_version=2,
        trace_id=f"admit:{item['plan_run_id']}:{item['job_id']}",
        emitted_at_unix_ms=now_ms,
        stage_dispatch=cmd,
    )
    subject = f"stp.commands.host.{encode_kv_segment(str(item['host_id']))}.dispatch"
    return subject, command_id, env.SerializeToString()


async def _commit_admission_tx_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Phase B 纯异步短事务（ADR-0074 D4.3）：稳定锁序复核设备、签发租约并物化作业与 outbox。

    返回 ``(outcome, detail_or_summary, dispatch_payloads)``，其中 ``outcome`` 为
    ``"admitted" | "skipped_not_owner" | "retryable" | "fatal"``。
    """
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        # 1) PlanRun FOR NO KEY UPDATE + ownership CAS
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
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

        # 5) 构造执行载荷与 outbox（R5：禁止发布空步骤命令）
        pipeline_def = build_lifecycle_from_snapshot(pr.plan_snapshot)
        expected_scripts, _ = await _load_expected_scripts_async(session, pr)
        script_sha_index = {
            (item["name"], item["version"]): item["sha256"] for item in expected_scripts
        }
        wire_steps = _build_wire_step_specs(pipeline_def, pr.plan_snapshot or {}, script_sha_index)
        if not wire_steps:
            await session.rollback()
            return "fatal", {"reason": "no_executable_steps"}, []
        specialty_key, effective_duration = _extract_dispatch_metadata(
            pr.plan_snapshot or {}, pipeline_def
        )

        # 6) 原子物化 JobInstance + DeviceLease + 同事务持久化 v2_dispatch_outbox（R4）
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
                # I2：同事务幂等预种 V2 作业流状态行（execution_epoch=1, lease_fencing_token=lease_generation）
                await session.execute(
                    pg_insert(V2JobStreamState)
                    .values(
                        job_id=int(job.id),
                        plan_run_id=int(pr.id),
                        root_plan_run_id=int(pr.root_plan_run_id or pr.id),
                        host_id=str(dev.host_id or ""),
                        device_serial=str(dev.serial or ""),
                        platform=str(dev.platform or ""),
                        execution_epoch=1,
                        lease_fencing_token=int(dev.lease_generation),
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(constraint="uq_v2_job_stream_state_job_id")
                )
                per_host_counts[dev.host_id] = per_host_counts.get(dev.host_id, 0) + 1
                dispatches.append(
                    {
                        "command_id": f"dispatch-{job.id}-e1",
                        "plan_run_id": pr.id,
                        "root_plan_run_id": pr.root_plan_run_id or pr.id,
                        "job_id": job.id,
                        "host_id": dev.host_id,
                        "device_serial": dev.serial,
                        "execution_epoch": 1,
                        "lease_fencing_token": dev.lease_generation,
                        "specialty_key": specialty_key,
                        "effective_duration_seconds": effective_duration,
                        "steps": wire_steps,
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
            # 同事务写入待发布 outbox，直至 NATS 发布确认后才转 completed（R4）
            dispatch_state["status"] = "publishing"
            dispatch_state["last_error"] = None
            run_ctx["dispatch_state"] = dispatch_state
            run_ctx["execution_engine"] = "v2"
            run_ctx["v2_dispatch_outbox"] = dispatches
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


@dataclass(frozen=True)
class _OutboxFlushResult:
    published: int
    remaining: int
    cancelled: int
    error: Optional[str]
    state: str  # "completed" | "dispatch_pending" | "cancelled" | "empty" | "not_found"


async def _partition_eligible_outbox_items(
    session: AsyncSession,
    *,
    plan_run_id: int,
    run_ctx: dict[str, Any],
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按 PG 现时事实过滤可派发 outbox 条目：仅放行 PENDING、未被 abort 覆盖且持有匹配 ACTIVE 租约的作业。"""
    if not items:
        return [], []

    item_job_ids = sorted({int(it["job_id"]) for it in items if it.get("job_id") is not None})
    if not item_job_ids:
        return [], list(items)

    job_rows = (
        await session.execute(
            select(JobInstance).where(JobInstance.id.in_(item_job_ids))
        )
    ).scalars().all()
    jobs_by_id = {int(j.id): j for j in job_rows}

    lease_rows = (
        await session.execute(
            select(DeviceLease).where(
                DeviceLease.job_id.in_(item_job_ids),
                DeviceLease.status == LeaseStatus.ACTIVE.value,
            )
        )
    ).scalars().all()
    active_lease_by_job = {int(ls.job_id): ls for ls in lease_rows if ls.job_id is not None}

    aborted_job_ids = abort_pending_job_ids(
        run_ctx,
        [(int(it["job_id"]), str(it.get("host_id") or "")) for it in items if it.get("job_id") is not None],
    )

    eligible: list[dict[str, Any]] = []
    cancelled: list[dict[str, Any]] = []
    for it in items:
        raw_jid = it.get("job_id")
        if raw_jid is None:
            cancelled.append(it)
            continue
        jid = int(raw_jid)
        job = jobs_by_id.get(jid)
        lease = active_lease_by_job.get(jid)
        expected_gen = int(it.get("lease_fencing_token") or 0)
        if (
            job is None
            or int(job.plan_run_id) != plan_run_id
            or job.status != JobStatus.PENDING.value
            or jid in aborted_job_ids
            or lease is None
            or int(lease.lease_generation or 0) != expected_gen
        ):
            cancelled.append(it)
        else:
            eligible.append(it)
    return eligible, cancelled


async def _flush_dispatch_outbox_async(
    session_factory: Callable[[], Any],
    *,
    bus: NatsBus,
    plan_run_id: int,
) -> _OutboxFlushResult:
    """幂等冲刷 ``PlanRun.run_context['v2_dispatch_outbox']`` 至 NATS ``STP_COMMANDS``（R4）。

    发前与写回均在 ``PlanRun FOR NO KEY UPDATE`` 下复验 PG 生命周期事实：
    - PlanRun 非 ``RUNNING`` 或处于 run 级 ``abort_requested`` 在窗 → 零发布，清空 outbox 并标记
      ``dispatch_state.status="cancelled"``（绝不写成 ``completed``）；
    - 逐作业校验 ``JobInstance.status == PENDING``、未被 host/run abort 覆盖且 ``ACTIVE`` 租约
      代次匹配；已中止/已终态/失租条目立即剪除不发送。
    """
    # Step 1：发前在行锁下复验 PlanRun、Abort、Job 与 ACTIVE Lease 事实
    eligible: list[dict[str, Any]] = []
    pre_cancelled_count = 0
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if pr is None:
            await session.rollback()
            return _OutboxFlushResult(0, 0, 0, None, "not_found")

        run_ctx = dict(pr.run_context or {})
        pending = list(run_ctx.get("v2_dispatch_outbox") or [])
        if not pending:
            await session.rollback()
            return _OutboxFlushResult(0, 0, 0, None, "empty")

        run_abort = run_abort_pending(run_ctx)
        if pr.status != PlanRunStatus.RUNNING.value or run_abort:
            reason = f"cancelled_before_dispatch:status={pr.status}:abort={run_abort}"
            run_ctx.pop("v2_dispatch_outbox", None)
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            dispatch_state["status"] = "cancelled"
            dispatch_state["last_error"] = reason
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            logger.info(
                "v2_dispatch_outbox_cancelled_before_publish plan_run=%d cancelled=%d reason=%s",
                plan_run_id,
                len(pending),
                reason,
            )
            return _OutboxFlushResult(0, 0, len(pending), reason, "cancelled")

        eligible, cancelled_items = await _partition_eligible_outbox_items(
            session,
            plan_run_id=plan_run_id,
            run_ctx=run_ctx,
            items=pending,
        )
        pre_cancelled_count = len(cancelled_items)
        if not eligible:
            reason = "all_pending_jobs_cancelled_or_unleased"
            run_ctx.pop("v2_dispatch_outbox", None)
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            dispatch_state["status"] = "cancelled"
            dispatch_state["last_error"] = reason
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            logger.info(
                "v2_dispatch_outbox_all_jobs_cancelled plan_run=%d cancelled=%d",
                plan_run_id,
                pre_cancelled_count,
            )
            return _OutboxFlushResult(0, 0, pre_cancelled_count, reason, "cancelled")

        if cancelled_items:
            run_ctx["v2_dispatch_outbox"] = eligible
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
        else:
            await session.rollback()

    # Step 2：仅对已复验仍有效的作业发布 Protobuf StageDispatchCommand
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    encoded = [_build_stage_dispatch_envelope(item, now_ms=now_ms) for item in eligible]
    results = await asyncio.gather(
        *(
            bus.publish_jetstream(subject, payload, msg_id=cmd_id)
            for subject, cmd_id, payload in encoded
        ),
        return_exceptions=True,
    )

    succeeded_ids: set[str] = set()
    first_error: Optional[str] = None
    for (_, cmd_id, _), res in zip(encoded, results, strict=True):
        if isinstance(res, BaseException):
            if first_error is None:
                first_error = str(res)
            logger.warning(
                "v2_dispatch_command_publish_failed plan_run=%d command_id=%s err=%s",
                plan_run_id,
                cmd_id,
                res,
            )
        else:
            succeeded_ids.add(cmd_id)

    # Step 3：写回阶段在行锁下复读最新中止/终态事实，绝不把并发已中止任务写成 completed
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if pr is None:
            return _OutboxFlushResult(len(succeeded_ids), 0, pre_cancelled_count, first_error, "not_found")

        run_ctx = dict(pr.run_context or {})
        current_outbox = list(run_ctx.get("v2_dispatch_outbox") or [])
        unsent = [
            item for item in current_outbox if str(item.get("command_id")) not in succeeded_ids
        ]
        dispatch_state = dict(run_ctx.get("dispatch_state") or {})
        run_abort_now = run_abort_pending(run_ctx)
        if pr.status != PlanRunStatus.RUNNING.value or run_abort_now:
            reason = f"cancelled_during_dispatch:status={pr.status}:abort={run_abort_now}"
            run_ctx.pop("v2_dispatch_outbox", None)
            dispatch_state["status"] = "cancelled"
            dispatch_state["last_error"] = reason
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            return _OutboxFlushResult(
                len(succeeded_ids),
                0,
                pre_cancelled_count + len(unsent),
                reason,
                "cancelled",
            )

        remaining_eligible, post_cancelled = await _partition_eligible_outbox_items(
            session,
            plan_run_id=plan_run_id,
            run_ctx=run_ctx,
            items=unsent,
        )
        total_cancelled = pre_cancelled_count + len(post_cancelled)
        if not remaining_eligible:
            run_ctx.pop("v2_dispatch_outbox", None)
            if succeeded_ids:
                dispatch_state["status"] = "completed"
                dispatch_state["completed_at"] = now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
                dispatch_state["last_error"] = None
                final_state = "completed"
            else:
                dispatch_state["status"] = "cancelled"
                dispatch_state["last_error"] = "all_pending_jobs_cancelled_or_unleased"
                final_state = "cancelled"
        else:
            run_ctx["v2_dispatch_outbox"] = remaining_eligible
            dispatch_state["status"] = "dispatch_pending"
            dispatch_state["last_error"] = first_error
            final_state = "dispatch_pending"

        run_ctx["dispatch_state"] = dispatch_state
        pr.run_context = run_ctx
        flag_modified(pr, "run_context")
        await session.commit()
        return _OutboxFlushResult(
            len(succeeded_ids),
            len(remaining_eligible),
            total_cancelled,
            first_error,
            final_state,
        )


async def flush_pending_dispatches_v2(
    *,
    bus: Optional[NatsBus] = None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    plan_run_id: Optional[int] = None,
) -> dict[str, Any]:
    """扫描或定点补发 ``RUNNING`` 状态下尚未完成 NATS 发布确认的 ``v2_dispatch_outbox``（R4）。"""
    active_bus = _require_nats_bus(bus)
    target_ids: list[int] = []
    if plan_run_id is not None:
        target_ids = [plan_run_id]
    else:
        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(PlanRun.id, PlanRun.run_context)
                    .where(PlanRun.status == PlanRunStatus.RUNNING.value)
                    .order_by(PlanRun.id)
                )
            ).all()
            for row_id, run_ctx in rows:
                if (
                    isinstance(run_ctx, dict)
                    and run_ctx.get("v2_dispatch_outbox")
                    and not run_abort_pending(run_ctx)
                ):
                    target_ids.append(int(row_id))

    total_published = 0
    total_pending = 0
    total_cancelled = 0
    errors: dict[int, str] = {}
    for rid in sorted(target_ids):
        res = await _flush_dispatch_outbox_async(
            session_factory,
            bus=active_bus,
            plan_run_id=rid,
        )
        total_published += res.published
        total_pending += res.remaining
        total_cancelled += res.cancelled
        if res.error and res.state == "dispatch_pending":
            errors[rid] = res.error
    return {
        "runs_scanned": len(target_ids),
        "commands_published": total_published,
        "commands_pending": total_pending,
        "commands_cancelled": total_cancelled,
        "errors": errors,
    }


async def _reconcile_post_timeout_state_async(
    session_factory: Callable[[], Any],
    *,
    plan_run_id: int,
    attempt_id: str,
    budget: float,
) -> dict[str, Any]:
    """墙钟超时后以 PG 最终事实为准收敛状态，绝不把已提交 RUNNING 误报为 requeued。"""
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        pr = (
            await session.execute(
                select(PlanRun)
                .where(PlanRun.id == plan_run_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if pr is None or pr.admission_attempt_id != attempt_id:
            await session.rollback()
            return {"outcome": "skipped_not_owner"}

        if pr.status == PlanRunStatus.PRECHECK.value:
            PlanRunStateMachine.transition(
                pr, PlanRunStatus.QUEUED, reason="v2_requeue:PRECHECK_STALE"
            )
            pr.queue_reason = "PRECHECK_STALE"
            pr.next_admission_at = now + timedelta(seconds=DEFAULT_ADMISSION_RETRY_BACKOFF_SECONDS)
            pr.admission_attempt_id = None
            pr.precheck_started_at = None
            run_ctx = dict(pr.run_context or {})
            run_ctx["queue_blockers"] = [
                {"reason": "admission_wall_budget_exceeded", "budget_seconds": budget}
            ]
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            return {"outcome": "requeued", "queue_reason": "PRECHECK_STALE"}

        run_ctx = dict(pr.run_context or {})
        outbox = list(run_ctx.get("v2_dispatch_outbox") or [])
        if pr.status != PlanRunStatus.RUNNING.value or run_abort_pending(run_ctx):
            if outbox:
                run_ctx.pop("v2_dispatch_outbox", None)
                dispatch_state = dict(run_ctx.get("dispatch_state") or {})
                dispatch_state["status"] = "cancelled"
                dispatch_state["last_error"] = f"cancelled_after_timeout:status={pr.status}"
                run_ctx["dispatch_state"] = dispatch_state
                pr.run_context = run_ctx
                flag_modified(pr, "run_context")
                await session.commit()
                return {
                    "outcome": "cancelled",
                    "commands_pending": 0,
                    "commands_cancelled": len(outbox),
                }
            await session.rollback()
            return {"outcome": "skipped_not_owner"}

        if outbox:
            dispatch_state = dict(run_ctx.get("dispatch_state") or {})
            dispatch_state["status"] = "dispatch_pending"
            dispatch_state["last_error"] = "admission_wall_budget_exceeded_after_commit"
            run_ctx["dispatch_state"] = dispatch_state
            pr.run_context = run_ctx
            flag_modified(pr, "run_context")
            await session.commit()
            return {
                "outcome": "dispatch_pending",
                "reason": "admission_wall_budget_exceeded_after_commit",
                "commands_pending": len(outbox),
            }
        await session.rollback()
        return {"outcome": "admitted", "commands_pending": 0}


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
        # Step 0：同 attempt 幂等续传——若上次 Phase B 已离开 PRECHECK（RUNNING 或已中止终态）
        # 且仍持有 outbox，在独立短事务下复验生命周期后再补发或剪除（R4 / R4-R2）。
        should_resume_outbox = False
        already_settled = False
        async with session_factory() as session:
            pr_existing = await session.get(PlanRun, plan_run_id)
            if (
                pr_existing is not None
                and pr_existing.admission_attempt_id == attempt_id
                and pr_existing.status != PlanRunStatus.PRECHECK.value
            ):
                pending_outbox = list((pr_existing.run_context or {}).get("v2_dispatch_outbox") or [])
                if pending_outbox:
                    should_resume_outbox = True
                else:
                    already_settled = True

        if already_settled:
            return {"outcome": "skipped_not_owner"}
        if should_resume_outbox:
            flush_res = await _flush_dispatch_outbox_async(
                session_factory,
                bus=active_bus,
                plan_run_id=plan_run_id,
            )
            if flush_res.state == "cancelled":
                return {
                    "outcome": "cancelled",
                    "recovered_dispatch": True,
                    "commands_published": flush_res.published,
                    "commands_pending": 0,
                    "commands_cancelled": flush_res.cancelled,
                }
            if flush_res.remaining == 0:
                return {
                    "outcome": "admitted",
                    "recovered_dispatch": True,
                    "commands_published": flush_res.published,
                    "commands_pending": 0,
                    "commands_cancelled": flush_res.cancelled,
                }
            return {
                "outcome": "dispatch_pending",
                "recovered_dispatch": True,
                "commands_published": flush_res.published,
                "commands_pending": flush_res.remaining,
                "commands_cancelled": flush_res.cancelled,
                "error": flush_res.error,
            }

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

        # Phase B：单短异步事务落单 + 持久化 v2_dispatch_outbox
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
            flush_res = await _flush_dispatch_outbox_async(
                session_factory,
                bus=active_bus,
                plan_run_id=plan_run_id,
            )
            if flush_res.state == "cancelled":
                return {
                    "outcome": "cancelled",
                    "jobs_created": len(dispatches),
                    "commands_published": flush_res.published,
                    "commands_pending": 0,
                    "commands_cancelled": flush_res.cancelled,
                }
            if flush_res.remaining == 0:
                return {
                    "outcome": "admitted",
                    "jobs_created": len(dispatches),
                    "commands_published": flush_res.published,
                    "commands_pending": 0,
                    "commands_cancelled": flush_res.cancelled,
                }
            return {
                "outcome": "dispatch_pending",
                "jobs_created": len(dispatches),
                "commands_published": flush_res.published,
                "commands_pending": flush_res.remaining,
                "commands_cancelled": flush_res.cancelled,
                "error": flush_res.error,
            }
        return {"outcome": outcome}

    try:
        return await asyncio.wait_for(_attempt_body(), timeout=budget)
    except asyncio.TimeoutError:
        logger.warning(
            "v2_admission_wall_budget_exceeded plan_run=%d budget=%.1fs",
            plan_run_id,
            budget,
        )
        cleanup_budget = min(5.0, max(1.0, budget))
        return await asyncio.wait_for(
            _reconcile_post_timeout_state_async(
                session_factory,
                plan_run_id=plan_run_id,
                attempt_id=attempt_id,
                budget=budget,
            ),
            timeout=cleanup_budget,
        )
