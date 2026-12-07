"""B15 U2：子计划派生、事后归并与根树解析（ADR-0070 D3/D6，#4296）。

- 派生：``catchup`` / ``append`` 新建子 PlanRun（``run_type=MANUAL``），禁止向
  父/同树既有 Run 原地插入 JobInstance。
- 归并：``manual_attach`` / ``detach`` 只改父子指针与 ``chain_role``，保留原
  ``run_type``，零物理目录搬迁，写审计。
- 读接口：按 ``root_plan_run_id`` 聚合树节点、扫描/merge 摘要、设备最新态，
  以及拓扑序 ``plan_run_ids`` + 物理锚点提示（供 #4299 消费）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from backend.models.device_lease import DeviceLease
from backend.models.device_log_event import DeviceLogEvent
from backend.models.enums import (
    DeviceStatus,
    JobStatus,
    LeaseStatus,
    PlanRunChainRole,
    TargetDeviceScope,
)
from backend.models.host import Device
from backend.models.issue_fact import EvidencePublication
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunTargetDevice
from backend.services.audit_writer import record_audit
from backend.services.errors import BadRequest, Conflict, NotFound
from backend.services.plan_dispatcher_core import NetworkDispatchPolicy
from backend.services.plan_dispatcher_sync import (
    LegacyAeePlanNotFound,
    PlanDispatchError,
    classify_dispatch_devices_sync,
    prepare_plan_run,
    resolve_network_dispatch_policy_for_plan_sync,
    resolve_network_dispatch_policy_from_snapshot,
)
from backend.services.plan_run_read_common import TERMINAL_PR_STATUSES, require_plan_run

logger = logging.getLogger(__name__)

_DERIVE_ROLES = frozenset({
    PlanRunChainRole.CATCHUP.value,
    PlanRunChainRole.APPEND.value,
})
def effective_root_id(run: PlanRun) -> int:
    """``root_plan_run_id`` 为 NULL 时等效为自身 id（ADR-0070 D1.3）。"""
    return int(run.root_plan_run_id or run.id)


def resolve_root_plan_run(db: Session, run_id: int) -> PlanRun:
    """任意节点 → 树根 PlanRun。"""
    run = require_plan_run(db, run_id)
    root_id = effective_root_id(run)
    if root_id == run.id:
        return run
    root = db.get(PlanRun, root_id)
    if root is None:
        raise NotFound(f"PlanRun {run_id} root {root_id} not found")
    return root


def resolve_effective_timeout(
    db: Session,
    *,
    root: PlanRun,
    timeout_seconds: int | None,
    use_root_remaining_timeout: bool,
    now: datetime | None = None,
) -> int:
    """解析派生用有效 ``timeout_seconds``；``<= 0`` 必须拒绝（ADR-0070 D3.2）。"""
    if timeout_seconds is not None:
        try:
            value = int(timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise BadRequest("timeout_seconds must be a positive integer") from exc
        if value <= 0:
            raise BadRequest("timeout_seconds must be > 0")
        return value

    if not use_root_remaining_timeout:
        # 显式正整数或剩余窗二选一；都未指定时按根剩余窗换算（catchup 常见路径）。
        use_root_remaining_timeout = True

    snap = root.plan_snapshot if isinstance(root.plan_snapshot, dict) else {}
    plan_data = snap.get("plan") if isinstance(snap.get("plan"), dict) else {}
    raw = plan_data.get("timeout_seconds")
    if raw is None:
        plan = db.get(Plan, root.plan_id)
        raw = getattr(plan, "timeout_seconds", None) if plan is not None else None
    try:
        total = int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        total = 0

    now_ts = now or datetime.now(timezone.utc)
    started = root.started_at
    if started is not None and started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    if total <= 0 or started is None:
        remaining = 0
    else:
        elapsed = int((now_ts - started).total_seconds())
        remaining = max(0, total - max(0, elapsed))
    if remaining <= 0:
        raise BadRequest(
            "root remaining timeout_seconds <= 0; provide an explicit positive "
            "timeout_seconds"
        )
    return remaining


def _patch_child_timeout(child: PlanRun, timeout_seconds: int) -> None:
    snap = dict(child.plan_snapshot or {})
    plan_data = dict(snap.get("plan") or {})
    plan_data["timeout_seconds"] = int(timeout_seconds)
    snap["plan"] = plan_data
    lifecycle = dict(snap.get("lifecycle") or {})
    if lifecycle:
        lifecycle["timeout_seconds"] = int(timeout_seconds)
        snap["lifecycle"] = lifecycle
    child.plan_snapshot = snap


def _assert_no_inplace_job_mutation(db: Session, parent_id: int, before_count: int) -> None:
    after = db.execute(
        select(func.count()).select_from(JobInstance).where(
            JobInstance.plan_run_id == parent_id
        )
    ).scalar_one()
    if int(after) != int(before_count):
        raise Conflict(
            "refusing in-place JobInstance mutation on parent PlanRun "
            f"(before={before_count}, after={after})"
        )


def create_child_plan_run(
    db: Session,
    parent_id: int,
    *,
    chain_role: str,
    device_ids: list[int],
    plan_id: int | None = None,
    target_device_scope: str | None = None,
    timeout_seconds: int | None = None,
    use_root_remaining_timeout: bool = False,
    triggered_by: str = "manual",
    actor_id: int | None = None,
    actor_username: str | None = None,
) -> PlanRun:
    """从父 PlanRun 派生 ``catchup`` / ``append`` 子 Run（新 PlanRun，不原地插 Job）。"""
    if chain_role not in _DERIVE_ROLES:
        raise BadRequest(
            f"chain_role must be one of {sorted(_DERIVE_ROLES)}; got {chain_role!r}"
        )
    if target_device_scope is not None and target_device_scope not in {
        s.value for s in TargetDeviceScope
    }:
        raise BadRequest(f"invalid target_device_scope: {target_device_scope!r}")
    if not device_ids:
        raise BadRequest("device_ids must not be empty")

    parent = require_plan_run(db, parent_id)
    root = resolve_root_plan_run(db, parent_id)
    effective_timeout = resolve_effective_timeout(
        db,
        root=root,
        timeout_seconds=timeout_seconds,
        use_root_remaining_timeout=use_root_remaining_timeout,
    )

    parent_job_count = int(
        db.execute(
            select(func.count()).select_from(JobInstance).where(
                JobInstance.plan_run_id == parent.id
            )
        ).scalar_one()
    )

    child_plan_id = int(plan_id or parent.plan_id)
    try:
        child = prepare_plan_run(
            plan_id=child_plan_id,
            device_ids=list(device_ids),
            triggered_by=triggered_by,
            db=db,
            run_type="MANUAL",
            run_context={
                "triggered_from_plan_run_id": parent.id,
                "derived_chain_role": chain_role,
                "derived_timeout_seconds": effective_timeout,
            },
            parent_plan_run_id=parent.id,
            root_plan_run_id=effective_root_id(root),
            chain_index=(parent.chain_index or 0) + 1,
            commit=False,
        )
    except PlanDispatchError as exc:
        raise BadRequest(str(exc)) from exc

    child.chain_role = chain_role
    child.target_device_scope = target_device_scope
    child.run_type = "MANUAL"
    _patch_child_timeout(child, effective_timeout)
    db.flush()

    _assert_no_inplace_job_mutation(db, parent.id, parent_job_count)

    record_audit(
        db,
        action="update",
        resource_type="plan_run",
        resource_id=child.id,
        details={
            "op": "derive_child",
            "parent_plan_run_id": parent.id,
            "root_plan_run_id": effective_root_id(root),
            "chain_role": chain_role,
            "timeout_seconds": effective_timeout,
            "device_ids": list(device_ids),
            "target_device_scope": target_device_scope,
        },
        user_id=actor_id,
        username=actor_username,
    )
    db.commit()
    db.refresh(child)
    logger.info(
        "plan_run_child_derived parent=%d child=%d role=%s timeout=%d",
        parent.id, child.id, chain_role, effective_timeout,
    )
    return child


def _has_descendants(db: Session, plan_run_id: int) -> bool:
    child_id = db.execute(
        select(PlanRun.id)
        .where(PlanRun.parent_plan_run_id == plan_run_id)
        .limit(1)
    ).scalar_one_or_none()
    return child_id is not None


def _would_form_cycle(db: Session, *, parent: PlanRun, child: PlanRun) -> bool:
    """挂载后若 child 在 parent 的祖先链上则成环。"""
    cursor: PlanRun | None = parent
    seen: set[int] = set()
    while cursor is not None:
        if cursor.id == child.id:
            return True
        if cursor.id in seen:
            return True
        seen.add(cursor.id)
        if cursor.parent_plan_run_id is None:
            break
        cursor = db.get(PlanRun, cursor.parent_plan_run_id)
    return False


def attach_child_plan_run(
    db: Session,
    parent_id: int,
    *,
    child_plan_run_id: int,
    actor_id: int | None = None,
    actor_username: str | None = None,
) -> PlanRun:
    """将终态孤立 PlanRun 事后挂载为 ``manual_attach``（保留原 run_type）。"""
    parent = require_plan_run(db, parent_id)
    child = require_plan_run(db, child_plan_run_id)
    if child.id == parent.id:
        raise BadRequest("cannot attach a PlanRun to itself")

    if child.status not in TERMINAL_PR_STATUSES:
        raise Conflict(
            f"attach-child requires a terminal PlanRun; status={child.status}"
        )
    if child.parent_plan_run_id is not None:
        raise Conflict(
            f"PlanRun {child.id} already has parent_plan_run_id="
            f"{child.parent_plan_run_id}; cross-tree migrate refused"
        )
    # 孤立根：root 指向自身或 NULL
    child_root = effective_root_id(child)
    if child_root != child.id:
        raise Conflict(
            f"PlanRun {child.id} is not an orphan root "
            f"(root_plan_run_id={child.root_plan_run_id})"
        )
    if _has_descendants(db, child.id):
        raise Conflict(
            f"PlanRun {child.id} has descendants; non-leaf attach refused in phase-1"
        )
    if _would_form_cycle(db, parent=parent, child=child):
        raise Conflict("attach-child would form a parent/child cycle")

    original_run_type = child.run_type
    new_root = effective_root_id(parent)
    child.parent_plan_run_id = parent.id
    child.root_plan_run_id = new_root
    child.chain_role = PlanRunChainRole.MANUAL_ATTACH.value
    # ADR-0070 D1.5 / D3：保留原 run_type，不得覆写历史 SCHEDULE/MANUAL 来源
    child.run_type = original_run_type
    db.flush()

    if child.run_type != original_run_type:
        raise Conflict("run_type must remain unchanged across manual_attach")

    record_audit(
        db,
        action="update",
        resource_type="plan_run",
        resource_id=child.id,
        details={
            "op": "attach_child",
            "parent_plan_run_id": parent.id,
            "root_plan_run_id": new_root,
            "previous_root_plan_run_id": child_root,
            "chain_role": PlanRunChainRole.MANUAL_ATTACH.value,
            "run_type": original_run_type,
        },
        user_id=actor_id,
        username=actor_username,
    )
    db.commit()
    db.refresh(child)
    logger.info(
        "plan_run_attach_child parent=%d child=%d root=%d run_type=%s",
        parent.id, child.id, new_root, original_run_type,
    )
    return child


def detach_child_plan_run(
    db: Session,
    child_id: int,
    *,
    actor_id: int | None = None,
    actor_username: str | None = None,
) -> PlanRun:
    """将 ``manual_attach`` 子 Run 恢复为独立根（可逆，零物理搬迁）。"""
    child = require_plan_run(db, child_id)
    if child.chain_role != PlanRunChainRole.MANUAL_ATTACH.value:
        raise Conflict(
            f"detach only supports chain_role=manual_attach; got {child.chain_role!r}"
        )
    if child.parent_plan_run_id is None:
        raise Conflict(f"PlanRun {child.id} is already a root")
    if child.status not in TERMINAL_PR_STATUSES:
        raise Conflict(
            f"detach requires terminal PlanRun; status={child.status}"
        )
    if _has_descendants(db, child.id):
        raise Conflict(
            f"PlanRun {child.id} has descendants; detach refused"
        )

    previous_parent = child.parent_plan_run_id
    previous_root = child.root_plan_run_id
    original_run_type = child.run_type

    child.parent_plan_run_id = None
    child.root_plan_run_id = child.id
    child.chain_role = PlanRunChainRole.ROOT.value
    child.run_type = original_run_type
    db.flush()

    record_audit(
        db,
        action="update",
        resource_type="plan_run",
        resource_id=child.id,
        details={
            "op": "detach_child",
            "previous_parent_plan_run_id": previous_parent,
            "previous_root_plan_run_id": previous_root,
            "root_plan_run_id": child.id,
            "chain_role": PlanRunChainRole.ROOT.value,
            "run_type": original_run_type,
        },
        user_id=actor_id,
        username=actor_username,
    )
    db.commit()
    db.refresh(child)
    logger.info(
        "plan_run_detach_child child=%d previous_parent=%s",
        child.id, previous_parent,
    )
    return child


def list_tree_runs(db: Session, root_id: int) -> list[PlanRun]:
    """根下全部节点：root 自身 + ``root_plan_run_id == root_id``。"""
    root = require_plan_run(db, root_id)
    if effective_root_id(root) != root.id:
        raise BadRequest(f"PlanRun {root_id} is not a tree root")
    children = db.execute(
        select(PlanRun)
        .where(PlanRun.root_plan_run_id == root_id)
        .order_by(PlanRun.id.asc())
    ).scalars().all()
    # root 行可能 root_plan_run_id IS NULL，需显式并入
    by_id = {root.id: root}
    for row in children:
        by_id[row.id] = row
    return sorted(by_id.values(), key=lambda r: (r.chain_index or 0, r.id))


def physical_anchor_for_run(db: Session, run: PlanRun) -> int:
    """优先 EvidencePublication 冻结锚点，否则逻辑根。"""
    frozen = db.execute(
        select(EvidencePublication.root_plan_run_id)
        .where(EvidencePublication.plan_run_id == run.id)
        .limit(1)
    ).scalar_one_or_none()
    if frozen is not None:
        return int(frozen)
    return effective_root_id(run)


def _node_scan_merge_hint(run: PlanRun) -> dict[str, Any]:
    """从 run_context.archive / result_summary 提取扫描与 merge 提示（只读）。"""
    ctx = run.run_context if isinstance(run.run_context, dict) else {}
    archive = ctx.get("archive") if isinstance(ctx.get("archive"), dict) else {}
    summary = run.result_summary if isinstance(run.result_summary, dict) else {}
    return {
        "scan_status": archive.get("scan_status") or summary.get("scan_status"),
        "scan_triggered_at": archive.get("scan_triggered_at"),
        "merge_status": archive.get("merge_status") or summary.get("merge_status"),
        "errors": list(summary.get("errors") or archive.get("errors") or []),
    }


def _latest_tree_devices(db: Session, run_ids: list[int]) -> list[dict[str, Any]]:
    active_lease = select(DeviceLease.id).where(
        DeviceLease.device_id == Device.id, DeviceLease.status == LeaseStatus.ACTIVE,
    ).exists()
    # 普通终态按结束时间；新一轮尚未结束时用开始/创建时间参与比较。
    activity_at = func.coalesce(JobInstance.ended_at, JobInstance.started_at, JobInstance.created_at)
    rows = db.execute(
        select(
            JobInstance.device_id, JobInstance.plan_run_id, JobInstance.id.label("job_id"),
            JobInstance.status.label("job_status"), JobInstance.ended_at,
            Device.serial.label("device_serial"), Device.host_id, Device.status.label("device_status"),
            active_lease.label("has_active_lease"),
        )
        .join(Device, Device.id == JobInstance.device_id)
        .where(JobInstance.plan_run_id.in_(run_ids))
        .distinct(JobInstance.device_id)
        .order_by(JobInstance.device_id, activity_at.desc(), JobInstance.id.desc())
    ).mappings()
    return [dict(row, ended_at=row["ended_at"].isoformat() if row["ended_at"] else None) for row in rows]


def _add_recovery_readiness(
    db: Session,
    devices: list[dict[str, Any]],
    network_policy: NetworkDispatchPolicy | None,
    *,
    plan_blocker: str | None = None,
) -> None:
    if not devices:
        return
    if plan_blocker is not None:
        for device in devices:
            device.update(is_recoverable_online=False, recovery_blocker=plan_blocker)
        return

    unavailable, _ = classify_dispatch_devices_sync(
        db, [device["device_id"] for device in devices], network_policy=network_policy,
    )
    blockers = {entry["id"]: entry["reason"] for entry in unavailable}
    for device in devices:
        blocker = blockers.get(device["device_id"])
        if blocker is None and device["device_status"] != DeviceStatus.ONLINE:
            # BUSY can be visible before a lease or job appears in the classifier.
            blocker = f"device_{device['device_status'].lower()}"
        if blocker is None and device["has_active_lease"]:
            # The lease may have been released between the two reads.
            blocker = "active_lease"
        if blocker is None and device["job_status"] not in (JobStatus.FAILED, JobStatus.ABORTED):
            blocker = "job_not_recoverable"
        device["recovery_blocker"] = blocker
        device["is_recoverable_online"] = blocker is None


def _tree_log_summary(db: Session, run_ids: list[int]) -> dict[str, Any]:
    # 窗口计数覆盖每一行；每类只传回最近一条代表事件。
    event = DeviceLogEvent
    rows = db.execute(
        select(
            event.id, event.plan_run_id, event.serial, event.event_type, event.event_subtype,
            event.detected_at, func.count().over(partition_by=event.event_type).label("type_count"),
        )
        .where(event.plan_run_id.in_(run_ids))
        .distinct(event.event_type)
        .order_by(event.event_type, event.detected_at.desc(), event.id.desc())
    ).all()
    by_type = {row.event_type: row.type_count for row in rows}
    return {
        "total": sum(by_type.values()),
        "by_event_type": by_type,
        "representative_events": [
            {
                "id": str(row.id), "plan_run_id": row.plan_run_id, "device_serial": row.serial,
                "event_type": row.event_type, "event_subtype": row.event_subtype,
                "detected_at": row.detected_at.isoformat(),
            }
            for row in rows
        ],
    }


def build_plan_run_tree(
    db: Session, run_id: int, *, target_plan_id: int | None = None,
) -> dict[str, Any]:
    """根级聚合读：树节点 + 根级汇总报错 + 按 device 最新态。"""
    if target_plan_id is not None and not 0 < target_plan_id <= 2_147_483_647:
        raise NotFound(f"Plan {target_plan_id} not found")
    anchor = require_plan_run(db, run_id)
    effective_target_plan_id = target_plan_id if target_plan_id is not None else anchor.plan_id
    plan_blocker = None
    try:
        # 派生请求不继承历史 run_context 的资源池覆盖配置。
        network_policy = resolve_network_dispatch_policy_for_plan_sync(db, effective_target_plan_id)
    except LegacyAeePlanNotFound:
        if target_plan_id is not None:
            raise
        network_policy = None
        plan_blocker = "legacy_aee_scripts_disabled"
    else:
        if network_policy is None:
            if target_plan_id is not None:
                raise NotFound(f"Plan {target_plan_id} not found")
            network_policy = resolve_network_dispatch_policy_from_snapshot(
                db, anchor.plan_snapshot, anchor.run_context,
            )

    root = resolve_root_plan_run(db, run_id)
    runs = list_tree_runs(db, root.id)

    nodes: list[dict[str, Any]] = []
    root_errors: list[dict[str, Any]] = []
    for run in runs:
        hint = _node_scan_merge_hint(run)
        node = {
            "plan_run_id": run.id,
            "plan_id": run.plan_id,
            "parent_plan_run_id": run.parent_plan_run_id,
            "root_plan_run_id": effective_root_id(run),
            "chain_role": run.chain_role or PlanRunChainRole.ROOT.value,
            "chain_index": run.chain_index or 0,
            "status": run.status,
            "run_type": run.run_type,
            "target_device_scope": run.target_device_scope,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "ended_at": run.ended_at.isoformat() if run.ended_at else None,
            "scan_status": hint["scan_status"],
            "merge_status": hint["merge_status"],
            "physical_root_plan_run_id": physical_anchor_for_run(db, run),
            "is_request_anchor": run.id == anchor.id,
        }
        nodes.append(node)
        for err in hint["errors"]:
            root_errors.append({"plan_run_id": run.id, "error": err})

    run_ids = [run.id for run in runs]
    latest_devices = _latest_tree_devices(db, run_ids)
    _add_recovery_readiness(db, latest_devices, network_policy, plan_blocker=plan_blocker)
    planned_ids = set(db.scalars(
        select(PlanRunTargetDevice.device_id).where(PlanRunTargetDevice.plan_run_id.in_(run_ids))
    ))
    planned_ids.update(device["device_id"] for device in latest_devices)
    # 与详情页的补跑设备口径一致；在跑和待派发的 Job 仍属于规划覆盖。
    failed_devices = [
        device for device in latest_devices
        if device["job_status"] in (JobStatus.FAILED, JobStatus.ABORTED, JobStatus.UNKNOWN)
    ]
    return {
        "root_plan_run_id": root.id,
        "request_plan_run_id": anchor.id,
        "target_plan_id": effective_target_plan_id,
        "nodes": nodes,
        "root_errors": root_errors,
        "latest_devices": latest_devices,
        "planned_device_count": len(planned_ids),
        "passed_device_count": sum(device["job_status"] == JobStatus.COMPLETED for device in latest_devices),
        "failed_device_count": len(failed_devices),
        "recoverable_online_count": sum(device["is_recoverable_online"] for device in latest_devices),
        "device_log_summary": _tree_log_summary(db, run_ids),
    }


def topological_plan_run_ids(db: Session, run_id: int) -> dict[str, Any]:
    """拓扑序（父先于子）``plan_run_ids`` + 各节点物理锚点（#4299 消费面）。"""
    root = resolve_root_plan_run(db, run_id)
    runs = list_tree_runs(db, root.id)
    by_parent: dict[int | None, list[PlanRun]] = {}
    for run in runs:
        by_parent.setdefault(run.parent_plan_run_id, []).append(run)
    for kids in by_parent.values():
        kids.sort(key=lambda r: (r.chain_index or 0, r.id))

    ordered: list[PlanRun] = []
    stack = list(by_parent.get(None, []))
    # 根也可能 parent 非空但 root_plan_run_id 指向自己的异常行；保证 root 在列
    if not stack:
        stack = [root]
    seen: set[int] = set()
    while stack:
        node = stack.pop(0)
        if node.id in seen:
            continue
        seen.add(node.id)
        ordered.append(node)
        stack.extend(by_parent.get(node.id, []))

    # 兜底：漏网节点按 id 追加
    for run in runs:
        if run.id not in seen:
            ordered.append(run)

    items = [
        {
            "plan_run_id": run.id,
            "parent_plan_run_id": run.parent_plan_run_id,
            "chain_role": run.chain_role or PlanRunChainRole.ROOT.value,
            "physical_root_plan_run_id": physical_anchor_for_run(db, run),
        }
        for run in ordered
    ]
    return {
        "root_plan_run_id": root.id,
        "plan_run_ids": [item["plan_run_id"] for item in items],
        "items": items,
    }


def list_attach_candidates(db: Session, run_id: int) -> list[dict[str, Any]]:
    anchor = require_plan_run(db, run_id)
    root_id = effective_root_id(anchor)
    tree_ids = select(PlanRun.id).where(or_(PlanRun.id == root_id, PlanRun.root_plan_run_id == root_id))
    child = aliased(PlanRun)
    # 时间以请求节点结束（未结束则开始）为中心；缺失的项目或版本不互相匹配。
    reference_time = anchor.ended_at or anchor.started_at
    window = timedelta(days=7)
    nearby = func.coalesce(PlanRun.ended_at, PlanRun.started_at).between(
        reference_time - window, reference_time + window,
    )
    matches = [nearby]
    if anchor.project_id is not None:
        matches.append(PlanRun.project_id == anchor.project_id)
    if anchor.build_version:
        matches.append(PlanRun.build_version == anchor.build_version)
    candidates = select(
        PlanRun.id, PlanRun.plan_id, PlanRun.status, PlanRun.ended_at,
    ).where(
        PlanRun.id != root_id,
        PlanRun.id != run_id,
        PlanRun.parent_plan_run_id.is_(None),
        or_(PlanRun.root_plan_run_id.is_(None), PlanRun.root_plan_run_id == PlanRun.id),
        PlanRun.status.in_(TERMINAL_PR_STATUSES),
        ~select(child.id).where(child.parent_plan_run_id == PlanRun.id).exists(),
        or_(*matches),
    ).cte("candidates")

    def memberships(run_ids):
        # 派发快照覆盖尚未建 Job 的目标，Job 则覆盖历史 Run。UNION 按 Run / 设备去重。
        return select(JobInstance.plan_run_id, JobInstance.device_id).where(
            JobInstance.plan_run_id.in_(run_ids)
        ).union(
            select(PlanRunTargetDevice.plan_run_id, PlanRunTargetDevice.device_id).where(
                PlanRunTargetDevice.plan_run_id.in_(run_ids)
            )
        ).subquery()

    tree_members = memberships(tree_ids)
    members = memberships(select(candidates.c.id))
    overlap = func.count(members.c.device_id).filter(
        members.c.device_id.in_(select(tree_members.c.device_id))
    ).label("overlap_device_count")
    rows = db.execute(
        select(
            candidates.c.id, Plan.name.label("plan_name"), candidates.c.status, candidates.c.ended_at,
            func.count(members.c.device_id).label("device_count"), overlap,
        )
        .join(Plan, Plan.id == candidates.c.plan_id)
        .outerjoin(members, members.c.plan_run_id == candidates.c.id)
        .group_by(candidates.c.id, Plan.name, candidates.c.status, candidates.c.ended_at)
        .order_by(overlap.desc(), candidates.c.ended_at.desc().nullslast(), candidates.c.id.desc())
    ).mappings()
    return [dict(row, ended_at=row["ended_at"].isoformat() if row["ended_at"] else None) for row in rows]
