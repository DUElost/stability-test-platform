"""Plan dispatcher (sync) — ADR-0020.

Sync counterpart of ``plan_dispatcher.py`` for use with sync FastAPI endpoints.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from backend.core.device_serial import is_placeholder_serial
from backend.agent.contracts.legacy_aee import LEGACY_AEE_SCRIPT_NAMES
from backend.agent.contracts.pipeline_validator import validate_pipeline_def
from backend.services.vbus_flash_admission import (
    is_vbus_flash_lifecycle,
    is_vbus_flash_plan_steps,
    is_vbus_flash_snapshot,
)
from backend.services.vbus_usb_presence import usb_power_isolation_for
from backend.models.device_lease import DeviceLease
from backend.models.enums import DeviceStatus, HostStatus, JobStatus, LeaseStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.network_session import (
    ACTIVE_NETWORK_SESSION_STATUSES,
    DeviceNetworkSession,
)
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun
from backend.services.plan_run_context import run_abort_pending
from backend.models.resource_pool import ResourceAllocation, ResourcePool
from backend.models.script import Script
from backend.services.errors import NotFound
from backend.services.host_maintenance import in_maintenance_window
from backend.services.network_supply import host_supports_usbnet
from backend.services.plan_dispatcher_core import (
    NetworkDispatchPolicy,
    PlanDispatchError,
    analyze_lifecycle_network_requirements as _analyze_lifecycle_network_requirements,
    analyze_plan_steps_network_requirements as _analyze_plan_steps_network_requirements,
    append_auto_usbnet_teardown as _append_auto_usbnet_teardown,
    build_lifecycle_from_steps as _build_lifecycle_from_steps,
    build_lifecycle_from_snapshot as _build_lifecycle_from_snapshot,
    build_plan_snapshot as _build_plan_snapshot,
    build_preview as _build_preview,
    check_atomic_protection_gate,
    check_legacy_aee_script_refs as _check_legacy_aee_script_refs,
    check_script_keys_complete as _check_script_keys_complete,
    check_suite_binding_required as _check_suite_binding_required,
    compute_network_dispatch_policy as _compute_network_dispatch_policy,
    inject_network_params as _inject_network_params,
    inject_suite_params as _inject_suite_params,
    iter_lifecycle_steps as _iter_lifecycle_steps,
    lifecycle_has_flash_step as _lifecycle_has_flash_step,
    lifecycle_has_teardown_network as _lifecycle_has_teardown_network,
    script_defaults as _script_defaults,
    snapshot_dispatch_host_watcher_admin_states,
    steps_have_flash_step as _steps_have_flash_step,
)
from backend.services.resource_pool import (
    DEFAULT_EGRESS,
    VALID_RESOURCE_TYPES,
    current_host_usbnet_device_sets_sync,
    current_pool_device_sets_sync,
    effective_host_usbnet_hard_cap,
    effective_pool_host_cap,
    pool_egress,
)
from backend.services.plan_confirmation import (
    assert_confirmation_matches,
    confirmation_fingerprint as fingerprint_for,
    load_plan_graph_for_confirmation,
)
from backend.services.plan_parameter_projection import project_saved_plan
from backend.services.project_log_profile import (
    DeviceAttributionSnapshot,
    infer_frozen_project_from_snapshot,
    partition_serial_conflict_devices,
    read_device_attribution_snapshot,
    resolve_project_log_profile_for_dispatch,
)
from backend.services.suite_binding import (
    SuiteMaterializationConflict,
    freeze_dispatch_suite,
    step_params_for_dispatch,
)
from backend.services.state_machine import PlanRunStateMachine
from backend.services.device_return import devices_with_open_debt_sync

logger = logging.getLogger(__name__)

ACTIVE_JOB_STATUSES = (
    JobStatus.PENDING.value,
    JobStatus.RUNNING.value,
    JobStatus.UNKNOWN.value,
)



# 不可重试的设备级拒因(ADR-0026 Step 3 语义拆分):设备不存在 / 无 host 属于
# 配置错误,prepare 直接 400。其余(offline/error/host_offline/active_lease/
# active_job)是**可重试的调度状态**——V2 准入队列下不拒绝,只作为 queue_reason
# 让 PlanRun 以 QUEUED 等待(不变量④);legacy 路径仍全量拒绝。
# ADR-0038 D-1（fatal）：主机退役是**永久**判据——新目标中任一退役 host
# 即结构化拒绝（prepare 400），既不重试也不排队；已准入的在飞 Run 由
# D-2/D5bis 的收敛路径处理（另单）。
#
# ADR-0057 D4 第 1 面（#2962 B）：设备退役同为**永久**判据，与主机退役并列。
_FATAL_DISPATCH_REASONS = ("not_found", "no_host", "host_retired", "device_retired")


def _manual_usbnet_allowed_for_dispatch(
    *,
    sess_status: str,
    sess_source: str,
    sess_type: str,
    sess_egress: str,
    policy: NetworkDispatchPolicy | None,
) -> bool:
    if policy is None or sess_source != "manual" or sess_type != "usb_net":
        return False
    if policy.allow_active_manual_usbnet and sess_status == "ACTIVE":
        types_ok = (
            policy.allowed_network_types is None
            or "usb_net" in policy.allowed_network_types
        )
        egress_ok = (
            policy.allowed_network_egresses is None
            or sess_egress in policy.allowed_network_egresses
        )
        return types_ok and egress_ok
    if (
        policy.allow_flash_pre_clear_manual_usbnet
        and sess_status in ("PROVISIONING", "ACTIVE", "RELEASING")
    ):
        return True
    return False


def _resolve_active_teardown_network_spec(db: Session) -> dict[str, Any] | None:
    row = (
        db.execute(
            select(
                Script.name,
                Script.version,
                Script.default_params,
                Script.param_schema,
            )
            .where(
                Script.name == "teardown_network",
                Script.is_active.is_(True),
            )
            .order_by(Script.created_at.desc(), Script.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return {
        "script_name": row.name,
        "script_version": row.version,
        "default_params": dict(row.default_params or {}),
        "param_schema": dict(row.param_schema or {}),
    }


def _requested_pool_id_from_context(run_context: dict | None) -> int | None:
    ctx = run_context or {}
    net_pool_id = ctx.get("network_pool_id")
    wifi_pool_id = ctx.get("wifi_pool_id")
    if net_pool_id is not None and wifi_pool_id is not None and net_pool_id != wifi_pool_id:
        return int(net_pool_id)
    val = net_pool_id if net_pool_id is not None else wifi_pool_id
    return int(val) if val is not None else None


def resolve_network_dispatch_policy_sync(
    db: Session,
    *,
    reqs,
    run_context: dict | None = None,
    has_flash_steps: bool = False,
) -> NetworkDispatchPolicy:
    """Resolve manual ``usb_net`` reuse / pre-flash policy from Plan reqs + run_context."""
    requested_pool_id = _requested_pool_id_from_context(run_context)
    pool_type: str | None = None
    pool_eg: str | None = None
    if requested_pool_id is not None:
        pool = db.get(ResourcePool, requested_pool_id)
        if pool is not None:
            pool_type = pool.resource_type
            pool_eg = pool_egress(pool.config)
    return _compute_network_dispatch_policy(
        reqs,
        requested_pool_type=pool_type,
        requested_pool_egress=pool_eg,
        has_flash_steps=has_flash_steps,
    )


def _resolve_network_dispatch_policy_for_steps_sync(
    db: Session,
    steps: list[PlanStep],
    run_context: dict | None = None,
) -> NetworkDispatchPolicy:
    return resolve_network_dispatch_policy_sync(
        db,
        reqs=_analyze_plan_steps_network_requirements(steps),
        run_context=run_context,
        has_flash_steps=_steps_have_flash_step(steps),
    )


class LegacyAeePlanNotFound(NotFound):
    """The dispatcher policy is unavailable for a hidden Legacy AEE Plan."""


def resolve_network_dispatch_policy_for_plan_sync(
    db: Session,
    plan_id: int,
    run_context: dict | None = None,
) -> NetworkDispatchPolicy | None:
    """Read the current policy without confirmation locks. Return None for a missing Plan."""
    rows = db.execute(
        select(Plan.id, PlanStep)
        .outerjoin(PlanStep, PlanStep.plan_id == Plan.id)
        .where(Plan.id == plan_id)
        .execution_options(populate_existing=True)
    ).all()
    if not rows:
        return None
    steps = [step for _, step in rows if step is not None]
    # Plan visibility also hides legacy references in disabled steps.
    if _check_legacy_aee_script_refs(steps) or any(
        step.enabled is False and step.script_name in LEGACY_AEE_SCRIPT_NAMES for step in steps
    ):
        raise LegacyAeePlanNotFound(f"Plan {plan_id} not found")
    return _resolve_network_dispatch_policy_for_steps_sync(db, steps, run_context)


def resolve_network_dispatch_policy_from_snapshot(
    db: Session,
    plan_snapshot: dict | None,
    run_context: dict | None = None,
) -> NetworkDispatchPolicy:
    """Compute the same ``NetworkDispatchPolicy`` inside admission from frozen snapshot."""
    lifecycle = _build_lifecycle_from_snapshot(plan_snapshot or {})
    reqs = _analyze_lifecycle_network_requirements(lifecycle)
    return resolve_network_dispatch_policy_sync(
        db,
        reqs=reqs,
        run_context=run_context,
        has_flash_steps=_lifecycle_has_flash_step(lifecycle),
    )


def _classify_dispatch_devices_sync(
    db: Session,
    device_ids: list[int],
    *,
    allow_device_offline: bool = False,
    network_policy: NetworkDispatchPolicy | None = None,
) -> tuple[list[dict], dict[int, str]]:
    """Shared device-availability scan for both dispatch modes.

    Returns ``(unavailable, device_host_map)``:
      - ``unavailable`` keeps the legacy ladder order and entry shape
        (one entry per blocked device, first matching reason wins):
        not_found / no_host / host_retired / device_retired / serial_conflict /
        device_offline / device_error / host_offline / host_maintenance /
        active_lease / active_job
      - ``device_host_map``: ``{device_id: host_id}`` for every device that
        exists (used by the V2 snapshot builder).

    Callers decide policy: legacy ``_validate_dispatch_devices_sync`` rejects
    on ANY entry; the V2 admission-queue path rejects only
    ``_FATAL_DISPATCH_REASONS`` and queues the rest.
    
    ``allow_device_offline``（#3892 / ADR-0063 D4）：仅 vbus 刷机作业传 True——
    跳过 ``device_offline`` 这一级，继续判定其后的各级（device_error /
    host_offline / host_maintenance / debt / lease / job），其它理由不受影响。
    """
    rows = db.execute(
        select(
            Device.id,
            Device.host_id,
            Device.status.label("device_status"),
            Host.status.label("host_status"),
            # #960：热更新维护窗口（NULL = 无窗口）
            Host.maintenance_until.label("host_maintenance_until"),
            # ADR-0038 D1：退役事实（NULL = 在用）
            Host.retired_at.label("host_retired_at"),
            # ADR-0057 D1：设备退役事实（NULL = 在役）——永久判据，与主机退役并列
            Device.retired_at.label("device_retired_at"),
            # #2649：serial 占位值判定（跨 host 可重复 → 归属漂移）
            Device.serial,
        )
        .select_from(Device)
        .outerjoin(Host, Device.host_id == Host.id)
        .where(Device.id.in_(device_ids))
    ).all()
    device_snapshot = {row.id: row for row in rows}
    device_host_map = {
        row.id: row.host_id for row in rows if row.host_id is not None
    }

    lease_rows = db.execute(
        select(DeviceLease.device_id, DeviceLease.job_id)
        .where(
            DeviceLease.device_id.in_(device_ids),
            DeviceLease.status == LeaseStatus.ACTIVE.value,
        )
    ).all()
    active_lease_by_device = {row.device_id: row.job_id for row in lease_rows}
    debt_device_ids = devices_with_open_debt_sync(db, device_ids)

    # B4: the partial unique index ``uq_job_active_per_device`` (job.py) forbids a
    # second job on a device while one is PENDING/RUNNING/UNKNOWN. The ACTIVE-lease
    # check above only catches RUNNING (leases exist post-claim); a PENDING job
    # from another PlanRun holds no lease yet still occupies the index, so without
    # this check dispatch validation passes and materialization later dies on an
    # IntegrityError, leaving the PlanRun hung. Query the exact index predicate so
    # validation and materialization share one source of truth.
    active_job_rows = db.execute(
        select(JobInstance.device_id, JobInstance.id, JobInstance.status)
        .where(
            JobInstance.device_id.in_(device_ids),
            JobInstance.status.in_(ACTIVE_JOB_STATUSES),
        )
        .order_by(JobInstance.id)
    ).all()
    active_job_by_device: dict[int, tuple[int, str]] = {}
    for row in active_job_rows:
        active_job_by_device.setdefault(row.device_id, (row.id, row.status))

    # ADR-0066 D2.5: unreleased device_network_session also blocks dispatch
    # (catches RESERVED / RELEASING / RELEASE_FAILED sessions alongside active leases).
    active_net_rows = db.execute(
        select(
            DeviceNetworkSession.device_id,
            DeviceNetworkSession.id,
            DeviceNetworkSession.status,
            DeviceNetworkSession.source,
            DeviceNetworkSession.resource_type,
            DeviceNetworkSession.egress,
        ).where(
            DeviceNetworkSession.device_id.in_(device_ids),
            DeviceNetworkSession.status.in_(ACTIVE_NETWORK_SESSION_STATUSES),
        )
    ).all()
    active_net_by_device = {
        row.device_id: (
            row.id,
            row.status,
            row.source,
            row.resource_type,
            row.egress,
        )
        for row in active_net_rows
    }

    unavailable: list[dict] = []
    for did in device_ids:
        snap = device_snapshot.get(did)
        if snap is None:
            unavailable.append({"id": did, "reason": "not_found"})
            continue
        if snap.host_id is None:
            unavailable.append({"id": did, "reason": "no_host"})
            continue
        # ADR-0038 D-1：退役判据**先于**设备级暂态（offline/error）判定——
        # 否则「设备离线 + 主机已退役」会短路成可重试的 device_offline 并进
        # QUEUED 等待，永久退役事实被暂态遮住（评审 182d4e-R01）。
        if snap.host_retired_at is not None:
            unavailable.append({
                "id": did, "reason": "host_retired",
                "host_id": snap.host_id, "host_status": snap.host_status,
            })
            continue
        # ADR-0057 D4 第 1 面：设备退役是**永久**判据，与主机退役并列且同样先于
        # 设备级暂态（offline/error）判定——否则「设备离线 + 已退役」会短路成可
        # 重试的 device_offline 并进 QUEUED 等待，永久事实被暂态遮住。
        if snap.device_retired_at is not None:
            unavailable.append({
                "id": did, "reason": "device_retired",
                "device_status": snap.device_status,
                "serial": snap.serial,
                "host_id": snap.host_id,
            })
            continue
        # #2649：占位/重复 serial——多台 host 的 agent 会按同一 serial upsert 同一
        # device 行（生产实证 device 280：`0123456789ABCDEF` 在两台 host 间翻转，
        # run 423 整窗 device_host_drift fatal）。这类设备**按设备拒绝**（标 Fail
        # 标注原因），不升级为整 run 拒绝/排队——由 prepare 侧剔除并在准入时
        # 物化 FAILED job。判定置于 host_retired（永久事实）之后、暂态之前。
        if is_placeholder_serial(snap.serial):
            unavailable.append({
                "id": did, "reason": "serial_conflict",
                "serial": snap.serial,
                "host_id": snap.host_id,
            })
            continue
        if snap.device_status == DeviceStatus.OFFLINE.value and not allow_device_offline:
            unavailable.append({
                "id": did, "reason": "device_offline",
                "device_status": snap.device_status,
            })
            continue
        if snap.device_status == DeviceStatus.ERROR.value:
            unavailable.append({
                "id": did, "reason": "device_error",
                "device_status": snap.device_status,
            })
            continue
        if snap.host_status == HostStatus.OFFLINE.value:
            unavailable.append({
                "id": did, "reason": "host_offline",
                "host_id": snap.host_id, "host_status": snap.host_status,
            })
            continue
        # #960：主机在维护窗口内（热更新上传/重启中）不派发 —— 可重试调度状态，
        # V2 准入队列下进 QUEUED 等待（与 host_offline 同类）。
        if in_maintenance_window(snap.host_maintenance_until):
            unavailable.append({
                "id": did, "reason": "host_maintenance",
                "host_id": snap.host_id,
            })
            continue
        # ADR-0061 D5.1 / #3723 U3：欠账优先于 active_lease 原因展示。
        if did in debt_device_ids:
            unavailable.append({
                "id": did, "reason": "device_return_debt",
            })
            continue
        if did in active_lease_by_device:
            unavailable.append({
                "id": did, "reason": "active_lease",
                "lease_job_id": active_lease_by_device[did],
            })
            continue
        if did in active_job_by_device:
            # PENDING/UNKNOWN active job with no lease yet (RUNNING is already
            # caught by active_lease above). Same index conflict, distinct reason
            # so the caller/UI can tell "queued elsewhere" from "running elsewhere".
            conflict_job_id, conflict_status = active_job_by_device[did]
            unavailable.append({
                "id": did, "reason": "active_job",
                "job_id": conflict_job_id,
                "job_status": conflict_status,
            })
            continue
        if did in active_net_by_device:
            sess_id, sess_status, sess_source, sess_type, sess_egress = active_net_by_device[did]
            if _manual_usbnet_allowed_for_dispatch(
                sess_status=sess_status,
                sess_source=sess_source,
                sess_type=sess_type,
                sess_egress=sess_egress,
                policy=network_policy,
            ):
                continue
            unavailable.append({
                "id": did, "reason": "active_network_session",
                "session_id": sess_id,
                "session_status": sess_status,
                "session_source": sess_source,
            })
            continue

    return unavailable, device_host_map


def classify_dispatch_devices_sync(
    db: Session,
    device_ids: list[int],
    *,
    network_policy: NetworkDispatchPolicy | None = None,
) -> tuple[list[dict], dict[int, str]]:
    """Read current admission blockers in dispatcher priority order."""
    return _classify_dispatch_devices_sync(db, device_ids, network_policy=network_policy)


def _validate_dispatch_devices_sync(
    db: Session, device_ids: list[int], *, allow_device_offline: bool = False,
) -> None:
    """Strict device availability check for LEGACY dispatch (flag=0).

    Why: 此前 dispatcher 对不存在/OFFLINE/已被 ACTIVE lease 占用的设备只 WARNING 后
         继续创建 host_id=None 或永远 PENDING 的 job,用户体感"派发成功但永不跑"。
         严格全拒 + 结构化 detail,前端拿到每台设备的具体原因。

    V2(准入队列)不用本函数——改用 `_classify_dispatch_devices_sync` 并只拒绝
    `_FATAL_DISPATCH_REASONS`,其余作为 queue_reason 排队(ADR-0026 Step 3)。

    Raises:
        PlanDispatchError(unavailable_devices=[{id, reason, ...}])
    """
    if not device_ids:
        raise PlanDispatchError("device_ids must not be empty")

    unavailable, _ = _classify_dispatch_devices_sync(
        db, device_ids, allow_device_offline=allow_device_offline,
    )
    if unavailable:
        raise PlanDispatchError(
            f"Dispatch rejected: {len(unavailable)} device(s) unavailable",
            unavailable_devices=unavailable,
        )


def _fetch_script_metadata(
    db: Session, steps: list[PlanStep]
) -> dict[tuple[str, str], dict[str, dict]]:
    keys = {(s.script_name, s.script_version) for s in steps}
    if not keys:
        return {}
    names = {k[0] for k in keys}
    rows = db.execute(
        select(
            Script.name,
            Script.version,
            Script.default_params,
            Script.param_schema,
            Script.nfs_path,
        ).where(
            Script.name.in_(names), Script.is_active.is_(True)
        )
    ).all()
    return {
        (r.name, r.version): {
            "default_params": r.default_params or {},
            "param_schema": r.param_schema or {},
            "nfs_path": r.nfs_path or "",
        }
        for r in rows
    }
# ── Sync resource pool helpers ────────────────────────────────────────────

def _host_match_keys(host: Host) -> frozenset[str]:
    """Identifiers operators may store in ``ResourcePool.host_group``."""
    keys: set[str] = {host.id}
    if host.name:
        keys.add(host.name)
    if host.hostname:
        keys.add(host.hostname)
    return frozenset(keys)


def _pool_host_group_matches(
    pool: ResourcePool,
    host_keys: frozenset[str] | None,
) -> bool:
    """Return whether ``pool`` may serve a device on the given host.

    Empty ``host_group`` means global (any host). A non-empty value must match
    the device's host id, name, or hostname.
    """
    group = (pool.host_group or "").strip()
    if not group:
        return True
    if host_keys is None:
        return False
    return group in host_keys


def _load_hosts_by_id(
    db: Session, host_ids: set[str],
) -> dict[str, Host]:
    if not host_ids:
        return {}
    rows = db.execute(
        select(Host).where(Host.id.in_(sorted(host_ids)))
    ).scalars().all()
    return {h.id: h for h in rows}


def _build_allocated_params(pool: ResourcePool) -> dict[str, Any]:
    config = pool.config or {}
    egress = pool_egress(config)
    params: dict[str, Any] = {
        "pool_name": pool.name,
        "pool_id": pool.id,
        "resource_type": pool.resource_type,
        "egress": egress,
    }
    if pool.resource_type == "wifi":
        params["ssid"] = config.get("ssid", "")
        params["password"] = config.get("password", "")
    elif pool.resource_type == "usb_net":
        for key in ("bridge_name", "subnet_cidr", "max_devices_per_host"):
            if config.get(key) is not None:
                params[key] = config[key]
    return params


def _sync_allocate_devices(
    db: Session,
    device_ids: list[int],
    resource_type: str | None = "wifi",
    pool_id: int | None = None,
    device_host_map: dict[int, str] | None = None,
    *,
    allowed_types: frozenset[str] | None = None,
    allowed_egresses: frozenset[str] | None = None,
    egress: str | None = None,
) -> dict[int, tuple[ResourcePool, dict[str, Any]]]:
    """Assign each device a network-supply resource pool under ADR-0066 D2.7 & D3.3.

    - Locks candidate ``ResourcePool`` rows ``FOR UPDATE`` in ascending ``id`` order.
    - Uses union-deduplicated global occupancy across active ``device_network_session``
      and active legacy ``resource_allocation`` rows (no double counting; counts
      post-terminal ``RELEASING``/``RELEASE_FAILED`` slots).
    - For ``usb_net``, enforces host ``"usb_net"`` capability, cross-pool per-host
      hard cap (``Host.usbnet_max_devices``, default 8), and pool per-host soft cap.
    - Enforces Phase 1 gate (rejects ``usb_net + vpn``).
    """
    type_filter = (
        set(allowed_types)
        if allowed_types is not None
        else ({resource_type} if resource_type else set(VALID_RESOURCE_TYPES))
    )
    egress_filter: set[str] | None = None
    if allowed_egresses is not None:
        egress_filter = set(allowed_egresses)
    if egress is not None:
        egress_filter = (
            (egress_filter & {egress}) if egress_filter is not None else {egress}
        )

    query = select(ResourcePool).where(ResourcePool.is_active.is_(True))
    if pool_id is not None:
        query = query.where(ResourcePool.id == pool_id)
    if type_filter:
        query = query.where(ResourcePool.resource_type.in_(sorted(type_filter)))
    else:
        raise AllocationError("No allowed network resource types for allocation")

    pools = db.execute(
        query.order_by(ResourcePool.id).with_for_update()
    ).scalars().all()

    # Phase 1 gate + egress filter
    eligible_pools: list[ResourcePool] = []
    for p in pools:
        p_egress = pool_egress(p.config)
        if p.resource_type == "usb_net" and p_egress == "vpn":
            if pool_id is not None:
                raise AllocationError(
                    f"resource pool {pool_id} uses usb_net + vpn which is disabled in Phase 1"
                )
            continue
        if egress_filter is not None and p_egress not in egress_filter:
            if pool_id is not None:
                raise AllocationError(
                    f"resource pool {pool_id} has egress={p_egress!r}, "
                    f"expected one of {sorted(egress_filter)}"
                )
            continue
        eligible_pools.append(p)

    if not eligible_pools:
        if pool_id is not None:
            raise AllocationError(
                f"network resource pool {pool_id} is missing, inactive, or incompatible"
            )
        raise AllocationError(
            f"No active {resource_type or 'network'} resource pools matching requirements"
        )

    pool_ids = [p.id for p in eligible_pools]
    pool_device_sets = current_pool_device_sets_sync(db, pool_ids)

    host_ids_set = {
        hid for hid in (device_host_map or {}).values() if hid
    }
    hosts_by_id = _load_hosts_by_id(db, host_ids_set)
    host_match_keys_by_id = {
        hid: _host_match_keys(h) for hid, h in hosts_by_id.items()
    }
    host_usbnet_sets, host_pool_usbnet_sets = current_host_usbnet_device_sets_sync(
        db, sorted(host_ids_set),
    )

    allocations: dict[int, tuple[ResourcePool, dict[str, Any]]] = {}

    for device_id in device_ids:
        host_id = device_host_map.get(device_id) if device_host_map else None
        host = hosts_by_id.get(host_id) if host_id else None
        host_keys = host_match_keys_by_id.get(host_id) if host_id else None
        eligible = [
            p for p in eligible_pools if _pool_host_group_matches(p, host_keys)
        ]
        if not eligible:
            if pool_id is not None:
                raise AllocationError(
                    f"network resource pool {pool_id} is not allowed "
                    f"for device {device_id} host {host_id!r}"
                )
            raise AllocationError(
                f"No network resource pool for device {device_id} host {host_id!r}"
            )

        ordered = sorted(
            eligible,
            key=lambda p: (len(pool_device_sets.get(p.id, set())), p.id),
        )

        chosen = None
        last_reason = "all eligible pools full"
        for pool in ordered:
            cur_global = pool_device_sets.setdefault(pool.id, set())
            if len(cur_global | {device_id}) > pool.max_concurrent_devices:
                last_reason = (
                    f"pool {pool.id} global capacity exceeded "
                    f"({len(cur_global)}/{pool.max_concurrent_devices})"
                )
                continue
            if pool.resource_type == "usb_net":
                if host is not None and not host_supports_usbnet(host, db=db):
                    last_reason = (
                        f"host {host_id!r} does not have enabled 'usb_net' capability"
                    )
                    continue
                if host_id:
                    host_cap = effective_host_usbnet_hard_cap(host)
                    cur_host_usb = host_usbnet_sets.setdefault(host_id, set())
                    if len(cur_host_usb | {device_id}) > host_cap:
                        last_reason = (
                            f"host {host_id!r} usb_net hard cap exceeded "
                            f"({len(cur_host_usb)}/{host_cap})"
                        )
                        continue
                    pool_host_cap = effective_pool_host_cap(host, pool)
                    cur_hp = host_pool_usbnet_sets.setdefault((host_id, pool.id), set())
                    if len(cur_hp | {device_id}) > pool_host_cap:
                        last_reason = (
                            f"pool {pool.id} per-host cap exceeded on {host_id!r} "
                            f"({len(cur_hp)}/{pool_host_cap})"
                        )
                        continue
            chosen = pool
            break

        if chosen is None:
            raise AllocationError(
                f"No capacity for device {device_id}: {last_reason}"
            )

        pool_device_sets.setdefault(chosen.id, set()).add(device_id)
        if chosen.resource_type == "usb_net" and host_id:
            host_usbnet_sets.setdefault(host_id, set()).add(device_id)
            host_pool_usbnet_sets.setdefault((host_id, chosen.id), set()).add(device_id)

        allocations[device_id] = (chosen, _build_allocated_params(chosen))

    return allocations


def _sync_create_allocations(
    db: Session,
    assignments: dict[int, tuple[ResourcePool, dict[str, Any]]],
    job_device_map: dict[int, int],
) -> list[ResourceAllocation]:
    records = []
    for job_id, device_id in job_device_map.items():
        if device_id not in assignments:
            continue
        _pool, params = assignments[device_id]
        records.append(
            ResourceAllocation(
                job_instance_id=job_id,
                resource_pool_id=_pool.id,
                device_id=device_id,
                allocated_params=params,
            )
        )
    if records:
        db.add_all(records)
        db.flush()
    return records


# ── Public API ─────────────────────────────────────────────────────────────

def assert_atomic_protection_gate(
    db: Session, plan_id: int, device_ids: list[int]
) -> None:
    """B12-U9/U11 / #4206 C13+C16：派发与预检共用同一把原子保护硬闸。

    刷机步骤缺 ``atomic_group`` 且目标主机已上报原子保护能力时 fail-closed
    （``atomic_protection_lost``）；无能力主机按滚动降级放行，不得误拒。
    保存链路不因缺组拒绝——能力在派发时才可知，闸只挂在预检/派发入口。

    单一实现：HTTP ``plans.py`` preview/run 与本模块 ``prepare_plan_run`` /
    ``dispatch_plan_sync``（SCHEDULE/CHAIN/AI）必须 import 本函数，禁止复制
    判定逻辑。
    """
    steps = (
        db.query(PlanStep)
        .filter(PlanStep.plan_id == plan_id)
        .order_by(PlanStep.stage, PlanStep.sort_order)
        .all()
    )
    if not steps:
        return
    guard_capable_keys: set[tuple[str, str]] = set()
    script_names = {s.script_name for s in steps if s.script_name}
    if script_names:
        for script in db.query(Script).filter(Script.name.in_(script_names)).all():
            caps = script.capabilities or []
            if isinstance(caps, (list, tuple, set)) and "critical_section_guard" in caps:
                guard_capable_keys.add((script.name, script.version))
    device_rows = (
        db.query(Device.id, Device.host_id).filter(Device.id.in_(device_ids)).all()
        if device_ids
        else []
    )
    device_host_map = {int(row.id): row.host_id for row in device_rows}
    host_ids = {h for h in device_host_map.values() if h}
    host_capabilities: dict[str, object] = {}
    if host_ids:
        for host in db.query(Host).filter(Host.id.in_(host_ids)).all():
            host_capabilities[str(host.id)] = host.agent_capabilities
    check_atomic_protection_gate(
        steps,
        device_host_map=device_host_map,
        host_capabilities_by_host=host_capabilities,
        guard_capable_script_keys=guard_capable_keys,
    )


def assert_usb_power_isolation_gate(
    db: Session,
    plan_id: int,
    device_ids: list[int],
    steps: list[PlanStep] | None = None,
) -> None:
    """展锐 VBUS 断电隔离标记硬闸：非 VBUS 计划不得派发到被隔离槽位。

    VBUS 刷机步骤本身会执行 off → on 并自然覆盖隔离态，放行；其它计划（稳定性、
    ADB 刷机、OOBE 等）若命中隔离设备则明确阻断，操作者必须先确认设备状态并按运行
    手册显式恢复供电或安排 VBUS 重刷（不允许默默失败/上电）。
    """
    if not device_ids:
        return
    if steps is None:
        steps = (
            db.query(PlanStep)
            .filter(PlanStep.plan_id == plan_id)
            .order_by(PlanStep.stage, PlanStep.sort_order)
            .all()
        )
    if is_vbus_flash_plan_steps(steps):
        return
    rows = (
        db.query(Device.id, Device.serial, Device.host_id)
        .filter(Device.id.in_(device_ids))
        .all()
    )
    host_ids = {str(row.host_id) for row in rows if row.host_id is not None}
    hosts = {}
    if host_ids:
        for host in db.query(Host).filter(Host.id.in_(host_ids)).all():
            hosts[str(host.id)] = host
    isolated: list[dict] = []
    for row in rows:
        host = hosts.get(str(row.host_id)) if row.host_id is not None else None
        marker = usb_power_isolation_for(host, row.serial) if host is not None else None
        if marker is None:
            continue
        isolated.append({
            "device_id": row.id,
            "serial": row.serial,
            "host_id": row.host_id,
            "slot": marker.get("slot"),
            "job_id": marker.get("job_id"),
            "time": marker.get("time"),
            "reason": marker.get("reason"),
            "power_off_ok": marker.get("power_off_ok"),
        })
    if isolated:
        raise PlanDispatchError(
            f"Plan {plan_id}: {len(isolated)} device(s) are isolated by VBUS flash "
            "power-off; non-VBUS dispatch is blocked until explicit recovery or VBUS reflash",
            usb_power_isolated=isolated,
        )


def preview_plan_dispatch_sync(
    plan_id: int,
    device_ids: list[int],
    db: Session,
) -> dict[str, Any]:
    plan, steps = load_plan_graph_for_confirmation(db, plan_id)
    if plan is None:
        raise PlanDispatchError(f"Plan {plan_id} not found")

    if not device_ids:
        raise PlanDispatchError("device_ids must not be empty")

    if not steps:
        raise PlanDispatchError(f"Plan {plan_id} has no steps")

    # ADR-0067 D3.1：与 prepare_plan_run 共用同一 #2649 有效判定设备集拆分。
    partition = partition_serial_conflict_devices(db, device_ids)
    if not partition.evaluated_device_ids:
        raise PlanDispatchError(
            "Dispatch rejected: all target devices have serial conflicts",
            unavailable_devices=partition.serial_conflicts,
        )

    disabled = _check_legacy_aee_script_refs(steps)
    if disabled:
        raise PlanDispatchError(
            f"Plan {plan_id}: legacy AEE scripts disabled at preview: {', '.join(disabled)}",
            disabled_legacy_scripts=disabled,
        )
    assert_usb_power_isolation_gate(db, plan_id, list(device_ids), steps=steps)

    unbound_mtbf = _check_suite_binding_required(plan, steps)
    if unbound_mtbf:
        raise PlanDispatchError(
            f"Plan {plan_id}: mtbf scripts require a bound suite at preview: "
            f"{', '.join(unbound_mtbf)}",
            suite_binding_required=unbound_mtbf,
        )

    metadata = _fetch_script_metadata(db, steps)
    missing = _check_script_keys_complete(steps, metadata)
    if missing:
        raise PlanDispatchError(
            f"Plan {plan_id}: scripts unavailable at preview: {', '.join(missing)}",
            missing_scripts=missing,
        )
    # ADR-0067 v1.1 D4.3：单次 D3 解析复用至 lifecycle、parameter_projection 与 confirmation_fingerprint
    project_log_profile = resolve_project_log_profile_for_dispatch(
        db,
        plan,
        steps,
        evaluated_device_ids=partition.evaluated_device_ids,
        excluded_serial_conflict_device_ids=partition.excluded_serial_conflict_device_ids,
        lock_derived_project=True,
    )
    defaults = _script_defaults(metadata)
    lifecycle = _build_lifecycle_from_steps(
        plan, steps, defaults, project_log_profile=project_log_profile,
    )
    # #782：预览必须与真实派发共用同一校验，否则会把「派发时必被拒」的生命周期
    # 展示成可执行（例：仅 patrol 无 init）。派发路径在下方同款校验（见
    # ``validate_pipeline_def({"lifecycle": lifecycle})``）。
    is_valid, errors = validate_pipeline_def({"lifecycle": lifecycle})
    if not is_valid:
        raise PlanDispatchError(
            f"Plan {plan_id} generated invalid lifecycle: {'; '.join(errors)}"
        )
    preview = _build_preview(plan, lifecycle, device_ids)
    preview["project_log_profile"] = project_log_profile
    preview["parameter_projection"] = project_saved_plan(
        plan,
        list(steps),
        metadata,
        authority="与 preview 同一次读取的 Plan、步骤与脚本元数据",
        project_log_profile=project_log_profile,
    ).model_dump(mode="json")
    preview["confirmation_fingerprint"] = fingerprint_for(
        plan, list(steps), metadata, project_log_profile=project_log_profile,
    )
    return preview


def initial_dispatch_state() -> dict:
    """Seed ``run_context.dispatch_state`` for gate-backed dispatch paths."""
    return {
        "enqueue_key": None,
        "requeue_attempts": 0,
        "status": "queued",
        "enqueued_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z",
        "started_at": None,
        "completed_at": None,
        "last_error": None,
    }


def prepare_plan_run(
    plan_id: int,
    device_ids: list[int],
    triggered_by: str,
    db: Session,
    *,
    run_type: str = "MANUAL",
    run_context: dict | None = None,
    parent_plan_run_id: int | None = None,
    root_plan_run_id: int | None = None,
    chain_index: int | None = None,
    commit: bool = True,
    confirmation_fingerprint: str | None = None,
) -> PlanRun:
    """ADR-0026 — Stage 1 of dispatch: create QUEUED PlanRun + snapshot rows.

    The admission queue pump owns script verify/sync and job materialization.
    ``device_ids`` are captured into ``plan_run_target_device`` and
    ``run_context.dispatch_device_ids``.
    """
    from backend.core.admission_queue import (
        admission_queue_flag_enabled,
        is_queue_pump_ready,
    )

    if not admission_queue_flag_enabled():
        raise PlanDispatchError(
            "Admission queue is disabled (STP_PLAN_ADMISSION_QUEUE_ENABLED=0); "
            "legacy inline precheck dispatch has been removed",
        )
    if not is_queue_pump_ready():
        raise PlanDispatchError(
            "Admission queue pump is not ready; restart the backend and verify "
            "/health reports admission_queue_pump_ready=true",
        )

    plan, steps = load_plan_graph_for_confirmation(db, plan_id)
    if plan is None:
        raise PlanDispatchError(f"Plan {plan_id} not found")

    if not device_ids:
        raise PlanDispatchError("device_ids must not be empty")

    network_policy = _resolve_network_dispatch_policy_for_steps_sync(db, steps, run_context)
    unavailable, device_host_map = _classify_dispatch_devices_sync(
        db, device_ids, network_policy=network_policy,
    )
    fatal = [e for e in unavailable if e["reason"] in _FATAL_DISPATCH_REASONS]
    if fatal:
        raise PlanDispatchError(
            f"Dispatch rejected: {len(fatal)} device(s) unavailable",
            unavailable_devices=fatal,
        )
    # #2649 & ADR-0067 D3.1：与 preview 共用同一 serial_conflict 拆分函数——
    # 从有效判定与执行集剔除并记录拒因，准入时物化为 FAILED job，其余设备照常执行。
    partition = partition_serial_conflict_devices(
        db, device_ids, preclassified_unavailable=unavailable,
    )
    if partition.serial_conflicts:
        if not partition.evaluated_device_ids:
            raise PlanDispatchError(
                "Dispatch rejected: all target devices have serial conflicts",
                unavailable_devices=partition.serial_conflicts,
            )
        conflict_ids = set(partition.excluded_serial_conflict_device_ids)
        device_ids = [d for d in device_ids if d not in conflict_ids]
        logger.warning(
            "dispatch_serial_conflict_rejected count=%d devices=%s",
            len(partition.serial_conflicts),
            [(e["id"], e["serial"]) for e in partition.serial_conflicts][:10],
        )
        run_context = dict(run_context or {})
        run_context["dispatch_rejected_devices"] = partition.serial_conflicts
    queue_blockers = [
        e for e in unavailable
        if e["reason"] not in _FATAL_DISPATCH_REASONS
        and e["reason"] != "serial_conflict"
    ]

    if not steps:
        raise PlanDispatchError(f"Plan {plan_id} has no steps")

    # B12-U11 / #4206 C16：非 HTTP 派发入口（SCHEDULE/CHAIN/AI → prepare /
    # dispatch_plan_sync）与 HTTP preview/run 共用同一闸；capable 主机 + 无组
    # 刷机 fail-closed，无能力主机滚动降级。
    assert_atomic_protection_gate(db, plan_id, list(device_ids))
    assert_usb_power_isolation_gate(db, plan_id, list(device_ids), steps=steps)

    disabled = _check_legacy_aee_script_refs(steps)
    if disabled:
        raise PlanDispatchError(
            f"Plan {plan_id}: legacy AEE scripts disabled at prepare: {', '.join(disabled)}",
            disabled_legacy_scripts=disabled,
        )

    metadata = _fetch_script_metadata(db, steps)
    missing = _check_script_keys_complete(steps, metadata)
    if missing:
        # ADR-0023 C1 阶段 1:prepare 阶段同步拒绝,不创建 PlanRun 行。
        # 端点层捕获 → HTTP 400 + {"code":"INVALID_SCRIPT_REFS","missing":[...]}
        raise PlanDispatchError(
            f"Plan {plan_id}: scripts unavailable at prepare: {', '.join(missing)}",
            missing_scripts=missing,
        )
    # ADR-0067 v1.1 D4.3：剔除 #2649 冲突设备后对 evaluated_device_ids 执行唯一一次
    # READ COMMITTED 归属读快照，在内存中同时服务预设判定（路径 B 并在持 Plan FOR SHARE 下
    # 追加唯一派生 TestProject FOR SHARE）与 PlanRun.project_id 报表归因冻结（Owner R1 选项 a），
    # 不得在同一事务内对 project_model 执行二次查询。
    attribution_snapshot = (
        read_device_attribution_snapshot(db, partition.evaluated_device_ids)
        if plan.project_id is None
        else None
    )
    project_log_profile = resolve_project_log_profile_for_dispatch(
        db,
        plan,
        steps,
        evaluated_device_ids=partition.evaluated_device_ids,
        excluded_serial_conflict_device_ids=partition.excluded_serial_conflict_device_ids,
        attribution_snapshot=attribution_snapshot,
        lock_derived_project=True,
    )
    defaults = _script_defaults(metadata)
    lifecycle = _build_lifecycle_from_steps(
        plan, steps, defaults, project_log_profile=project_log_profile,
    )

    # ADR-0030 v1.8（#404 翻转）：mtbf 系脚本必须绑定套件。观测期（WARNING
    # suite_unbound，2026-08-24~25）结论为零存量未绑定流量、唯一 mtbf Plan 已
    # 绑定，按 issue 口径翻转硬拒——P0 文件真源模式对 mtbf 脚本关闭，套件是
    # 唯一配置通道；非 mtbf 计划不受影响。
    unbound_mtbf = _check_suite_binding_required(plan, steps)
    if unbound_mtbf:
        raise PlanDispatchError(
            f"Plan {plan_id}: mtbf scripts require a bound suite at prepare: "
            f"{', '.join(unbound_mtbf)}",
            suite_binding_required=unbound_mtbf,
        )

    is_valid, errors = validate_pipeline_def({"lifecycle": lifecycle})
    if not is_valid:
        raise PlanDispatchError(
            f"Plan {plan_id} generated invalid lifecycle: {'; '.join(errors)}"
        )

    assert_confirmation_matches(
        plan,
        list(steps),
        metadata,
        confirmation_fingerprint,
        project_log_profile=project_log_profile,
    )
    plan_snapshot = _build_plan_snapshot(
        plan, steps, metadata, project_log_profile=project_log_profile,
    )
    reqs = _analyze_lifecycle_network_requirements(lifecycle)
    requested_pool_id = _requested_pool_id_from_context(run_context)
    pool_is_usbnet = False
    if requested_pool_id is not None:
        pool_row = db.get(ResourcePool, requested_pool_id)
        pool_is_usbnet = pool_row is not None and pool_row.resource_type == "usb_net"
    may_use_usbnet = pool_is_usbnet or (
        requested_pool_id is None
        and reqs.allows_poolless_usbnet
        and (reqs.setup_network_required or reqs.allowed_types == frozenset({"usb_net"}))
    )
    if may_use_usbnet and not _lifecycle_has_teardown_network(lifecycle):
        auto_td = _resolve_active_teardown_network_spec(db)
        if auto_td is None:
            raise PlanDispatchError(
                f"Plan {plan_id}: scripts unavailable at prepare: teardown_network",
                missing_scripts=["teardown_network"],
            )
        plan_snapshot["auto_teardown_network"] = auto_td
    # #3892 / ADR-0063 D4：vbus 刷机计划的目标设备本来就是关机态，device_offline
    # 不构成排队理由。与准入泵同样按冻结的 Plan 快照判定（D4 第 1 条；复核 #3901）。
    if is_vbus_flash_snapshot(plan_snapshot):
        queue_blockers = [e for e in queue_blockers if e["reason"] != "device_offline"]

    return _prepare_queued_plan_run(
        db=db,
        plan=plan,
        device_ids=device_ids,
        device_host_map=device_host_map,
        queue_blockers=queue_blockers,
        plan_snapshot=plan_snapshot,
        triggered_by=triggered_by,
        run_type=run_type,
        run_context=run_context,
        parent_plan_run_id=parent_plan_run_id,
        root_plan_run_id=root_plan_run_id,
        chain_index=chain_index,
        commit=commit,
        attribution_snapshot=attribution_snapshot,
    )


def _infer_frozen_project_id(
    db: Session,
    plan: Plan,
    target_ids: list[int],
    *,
    project_log_profile: dict | None = None,
    attribution_snapshot: DeviceAttributionSnapshot | None = None,
) -> tuple[int | None, bool, list[str]]:
    """ADR-0029 v2.5 D10 M2 / ADR-0067 v1.1 D4.3（Owner R1 选项 a）：PlanRun 归属冻结值解析。

    - 优先 ``plan.project_id``（显式归属，不推断）；
    - ``plan.project_id IS NULL`` 时消费 ``prepare_plan_run`` 已执行的唯一一次
      ``READ COMMITTED`` 归属读快照：``applied(device_derived)`` 直取
      ``derived_project_id``（与 ``plan_snapshot["project_log_profile"]["project_id"]``
      无条件一致），仅 ``skipped_*`` / ``not_applicable`` 态按同一读快照内
      ``evaluated_device_ids`` 众数推断；全部未映射返回 ``None``。
    返回 ``(frozen, inferred, mixed_project_keys)``。
    """
    if plan.project_id is not None:
        return plan.project_id, False, []
    snapshot = (
        attribution_snapshot
        if attribution_snapshot is not None
        else read_device_attribution_snapshot(db, target_ids)
    )
    return infer_frozen_project_from_snapshot(
        plan.project_id,
        project_log_profile=project_log_profile,
        attribution_snapshot=snapshot,
    )


def materialize_serial_rejected_jobs(db: Session, pr: PlanRun) -> int:
    """#2649：prepare 剔除的 serial 冲突设备在准入时物化为 FAILED job。

    剔除设备不进目标集合（不做 host 投影、不参与漂移终检），但按 owner
    2026-09-18 裁决必须「显示为 Fail、标注原因」——在 run 的设备结果列表里
    以 FAILED JobInstance 呈现。计数按 job_terminalization 的增量语义同步
    bump（total/terminal/failed），run 终态化与汇总自然包含它们。
    返回物化数量。
    """
    rejected = (pr.run_context or {}).get("dispatch_rejected_devices") or []
    if not rejected:
        return 0
    now = datetime.now(timezone.utc)
    reason = "序列号冲突：serial 为占位/重复值（跨 host 争抢同一序列号），设备被拒绝执行"
    # pipeline_def NOT NULL——与正常 job 同源于 run 快照（该 job 永不被 claim，
    # 仅作为结果列表里的 Fail 呈现载体）。
    lifecycle = _build_lifecycle_from_snapshot(pr.plan_snapshot)
    pipeline_def = {"lifecycle": lifecycle}
    for e in rejected:
        db.add(JobInstance(
            plan_run_id=pr.id,
            plan_id=pr.plan_id,
            device_id=int(e["id"]),
            host_id=e.get("host_id"),
            status=JobStatus.FAILED.value,
            status_reason=reason,
            pipeline_def=pipeline_def,
            created_at=now,
            updated_at=now,
            started_at=now,
            ended_at=now,
        ))
    pr.total_job_count = int(pr.total_job_count or 0) + len(rejected)
    pr.terminal_job_count = int(pr.terminal_job_count or 0) + len(rejected)
    pr.failed_job_count = int(pr.failed_job_count or 0) + len(rejected)
    return len(rejected)


def _prepare_queued_plan_run(
    *,
    db: Session,
    plan: Plan,
    device_ids: list[int],
    device_host_map: dict[int, str],
    queue_blockers: list[dict],
    plan_snapshot: dict,
    triggered_by: str,
    run_type: str,
    run_context: dict | None,
    parent_plan_run_id: int | None,
    root_plan_run_id: int | None,
    chain_index: int | None,
    commit: bool,
    attribution_snapshot: DeviceAttributionSnapshot | None = None,
) -> PlanRun:
    """ADR-0026 Step 3 — V2 prepare: QUEUED PlanRun + immutable snapshot rows.

    One transaction creates: PlanRun(status=QUEUED, enqueued_at, queue_reason)
    + one PlanRunHost per host + one PlanRunTargetDevice per device (+ the
    ``run_context.dispatch_device_ids`` compat list). Any insert failure rolls
    the whole PlanRun back (reviewer boundary #3).

    Deterministic snapshot ordering (reviewer boundary #4): device_ids are
    deduplicated and sorted ascending; ``sort_order`` = index in that order;
    host groups are created in sorted-host_id order. ``enqueued_at`` marks the
    aging basis. ``started_at`` keeps a NOT-NULL compat value here — the
    admission transaction (Step 4) resets it to the real execution start, and
    queue wait time must always be computed from ``enqueued_at``.

    Does NOT drive the legacy SAQ/inline gate (reviewer boundary #2) — the
    queue pump (Step 4) is the only component that moves QUEUED forward.
    """
    from backend.models.plan_run import PlanRunHost, PlanRunTargetDevice

    # Dedupe + stable order — duplicate ids in the request would violate
    # uq_plan_run_target_device; last-write semantics are meaningless for a
    # target list, so collapse them deterministically.
    target_ids = sorted(set(device_ids))

    merged_run_ctx = dict(run_context or {})
    # Contract (reviewer, pre-Step-4): V2 FORCE-writes the canonicalized
    # (deduped, sorted) list — never trust a caller-prefilled value, or the
    # compat field could disagree with the relational snapshot.
    merged_run_ctx["dispatch_device_ids"] = target_ids
    merged_run_ctx["dispatch_host_watcher_admin_states"] = (
        snapshot_dispatch_host_watcher_admin_states(db, target_ids)
    )
    if queue_blockers:
        # Per-device detail for UI/debug; the coarse column is queue_reason.
        merged_run_ctx["queue_blockers"] = queue_blockers

    # ADR-0029（D5 挂起保留段）：project 归属与 build 版本是登记/报表维度，
    # prepare 时从活表冻结——Plan 改归属 / 设备后续升级不影响历史 Run 归因。
    # build_version 仅在全部设备同版本时写列；分歧/缺失走 run_context 明细。
    build_rows = db.execute(
        select(Device.id, Device.build_display_id).where(Device.id.in_(target_ids))
    ).all()
    # 键用 str(device_id)：run_context 是 JSONB，int 键经往返会变字符串，
    # 写入端先规范化以保证内存态与落库态一致。
    merged_run_ctx["device_builds"] = {
        str(dev_id): build for dev_id, build in build_rows
    }
    distinct_builds = {b for b in merged_run_ctx["device_builds"].values() if b}
    frozen_build_version = (
        next(iter(distinct_builds)) if len(distinct_builds) == 1 else None
    )

    # ADR-0030 v1.4（#404 PR-C）：托管套件绑定的准入基线。仅 plan.suite_id
    # 非空时冻结（NULL = P0 文件真源模式，零字段零门禁）；precheck 五步门禁
    # 以活表+磁盘判定放行，本块承担 D5 归因（同快照两次 run 结果不同可归因清单被改）。
    frozen_suite = freeze_dispatch_suite(db, plan)
    if frozen_suite is not None:
        merged_run_ctx["dispatch_suite"] = frozen_suite

    now = datetime.now(timezone.utc)
    # ADR-0029 P0 / ADR-0067 v1.1 D4.3（Owner R1 选项 a）：Plan 显式归属优先；
    # NULL 时复用同一归属读快照——applied(device_derived) 直取 derived_project_id，
    # 其余态按 evaluated_device_ids 众数推断，绝不二次查询 project_model。
    frozen_project_id, project_inferred, project_mixed_keys = _infer_frozen_project_id(
        db,
        plan,
        target_ids,
        project_log_profile=plan_snapshot.get("project_log_profile"),
        attribution_snapshot=attribution_snapshot,
    )
    if project_inferred:
        merged_run_ctx["project_inferred"] = True
    if project_mixed_keys:
        merged_run_ctx["project_mixed"] = project_mixed_keys
        logger.warning(
            "plan_dispatch_project_mixed plan=%s mixed_projects=%s",
            plan.id, ",".join(project_mixed_keys),
        )
    pr = PlanRun(
        plan_id=plan.id,
        project_id=frozen_project_id,
        build_version=frozen_build_version,
        status=PlanRunStatus.QUEUED.value,
        plan_snapshot=plan_snapshot,
        run_type=run_type,
        run_context=merged_run_ctx,
        triggered_by=triggered_by,
        parent_plan_run_id=parent_plan_run_id,
        root_plan_run_id=root_plan_run_id,
        chain_index=chain_index or 0,
        # NOT NULL compat value while queued; admission (Step 4) resets it to
        # the real start — queue latency is measured from enqueued_at only.
        started_at=now,
        enqueued_at=now,
        queue_reason="DEVICE_BUSY" if queue_blockers else None,
    )
    db.add(pr)
    db.flush()

    host_ids = sorted({device_host_map[did] for did in target_ids})
    host_rows: dict[str, PlanRunHost] = {}
    for hid in host_ids:
        row = PlanRunHost(
            plan_run_id=pr.id,
            host_id=hid,
            device_count=sum(1 for d in target_ids if device_host_map[d] == hid),
        )
        db.add(row)
        host_rows[hid] = row
    db.flush()

    for idx, did in enumerate(target_ids):
        hid = device_host_map[did]
        db.add(PlanRunTargetDevice(
            plan_run_id=pr.id,
            plan_run_host_id=host_rows[hid].id,
            device_id=did,
            host_id_snapshot=hid,
            sort_order=idx,
        ))

    if commit:
        db.commit()
        db.refresh(pr)
    else:
        db.flush()
    logger.info(
        "plan_run_queued plan=%d plan_run=%d devices=%d hosts=%d type=%s blockers=%d",
        plan.id, pr.id, len(target_ids), len(host_ids), run_type, len(queue_blockers),
    )
    return pr


def complete_plan_run_dispatch(
    plan_run_id: int,
    db: Session,
) -> None:
    """ADR-0021 C3 — Stage 2 of dispatch: materialise JobInstances + allocations.

    Reads ``plan_snapshot`` and ``run_context['dispatch_device_ids']`` from
    the PlanRun row.  Idempotent: if JobInstances already exist for this
    plan_run, returns immediately.

    Note: this is the same logic that used to live inline in
    ``dispatch_plan_sync`` after the PlanRun INSERT — relocated here so the
    dispatch gate (SAQ task) can call it independently after precheck.
    """
    pr = db.execute(
        select(PlanRun)
        .where(PlanRun.id == plan_run_id)
        .with_for_update(key_share=True)
    ).scalar_one_or_none()
    if pr is None:
        raise PlanDispatchError(f"PlanRun {plan_run_id} not found")
    run_ctx = dict(pr.run_context or {})
    # #2270：只看 **run 主体**的时钟——host 级 abort 不写 run 级时钟，按「键存在」判定
    # 会让一台主机的 abort 停掉整个 run 的派发收尾。
    run_abort = run_abort_pending(run_ctx)
    if pr.status != PlanRunStatus.RUNNING.value or run_abort:
        logger.info(
            "complete_plan_run_dispatch_skip plan_run=%d status=%s abort=%s",
            plan_run_id,
            pr.status,
            run_abort,
        )
        return

    existing_jobs = db.execute(
        select(JobInstance.id).where(JobInstance.plan_run_id == plan_run_id).limit(1)
    ).first()
    if existing_jobs is not None:
        logger.info(
            "complete_plan_run_dispatch_skip plan_run=%d (jobs already created)",
            plan_run_id,
        )
        return

    # Stage 2 is isolated from later Plan/PlanStep edits.  Script availability
    # and content integrity were verified against this same snapshot by the
    # dispatch gate; materialization must not silently switch to live rows.
    lifecycle = _build_lifecycle_from_snapshot(pr.plan_snapshot)
    if not any(True for _ in _iter_lifecycle_steps({"lifecycle": lifecycle})):
        raise PlanDispatchError(f"PlanRun {plan_run_id} snapshot has no enabled steps")

    device_ids = list(run_ctx.get("dispatch_device_ids") or [])
    if not device_ids:
        raise PlanDispatchError(
            f"PlanRun {plan_run_id}: run_context.dispatch_device_ids is empty"
        )

    # #8 TOCTOU 兜底:prepare→complete 之间设备可能下线/被占用。此时 PlanRun 行已存在
    # 且前端正在观测,不能 raise;转 FAILED 终态 + 审计,与 ADR-0023 C1 同处理路径。
    try:
        _validate_dispatch_devices_sync(
            db, device_ids, allow_device_offline=is_vbus_flash_lifecycle(lifecycle),
        )
    except PlanDispatchError as exc:
        from backend.services.audit_writer import record_audit
        unavailable = exc.unavailable_devices or []
        PlanRunStateMachine.transition(pr, PlanRunStatus.FAILED, reason="devices_unavailable_at_dispatch")
        pr.ended_at = datetime.now(timezone.utc)
        pr.result_summary = {
            "dispatch_failed": True,
            "unavailable_devices": unavailable,
        }
        flag_modified(pr, "result_summary")
        record_audit(
            db,
            action="plan_dispatch_failed",
            resource_type="plan_run",
            resource_id=pr.id,
            details={
                "unavailable_devices": unavailable,
                "reason": "devices_unavailable_at_dispatch",
            },
        )
        db.commit()
        logger.warning(
            "plan_dispatch_failed_devices_unavailable plan_run=%d devices=%s",
            plan_run_id, unavailable,
        )
        return

    device_rows = db.execute(
        select(Device.id, Device.host_id).where(Device.id.in_(device_ids))
    ).all()
    device_host_map = {row.id: row.host_id for row in device_rows}

    orphan_devices = [did for did in device_ids if not device_host_map.get(did)]
    if orphan_devices:
        # Why: prepare 阶段 _validate_dispatch_devices_sync 已覆盖 no_host;
        # 若仍走到这里说明 complete 前并发 race(host_id 被改为 NULL) — 必须 FAILED 而非静默 WARN。
        from backend.services.audit_writer import record_audit
        PlanRunStateMachine.transition(pr, PlanRunStatus.FAILED, reason="devices_without_host")
        pr.ended_at = datetime.now(timezone.utc)
        pr.result_summary = {
            "dispatch_failed": True,
            "reason": "devices_without_host",
            "orphan_device_ids": orphan_devices,
        }
        flag_modified(pr, "result_summary")
        record_audit(
            db,
            action="plan_dispatch_failed",
            resource_type="plan_run",
            resource_id=pr.id,
            details={
                "reason": "devices_without_host",
                "orphan_device_ids": orphan_devices,
            },
        )
        db.commit()
        logger.warning(
            "plan_dispatch_failed_devices_without_host plan_run=%d device_ids=%s",
            plan_run_id, orphan_devices,
        )
        return

    # B4 final-window guard: two dispatches can BOTH pass the revalidation above
    # (each in its own uncommitted transaction), then race the INSERTs — the
    # loser hits uq_job_active_per_device only at flush/commit. Without this
    # handler the IntegrityError escapes, the SAQ task retries into the same
    # conflict, and the PlanRun hangs in RUNNING. Roll back the ENTIRE
    # materialization (jobs + wifi allocation rows share this transaction).
    # Legacy policy: settle as structured FAILED. The V2 admission transaction
    # reuses the same materializer with requeue policy instead (invariant ④).
    try:
        materialize_jobs_and_allocations(
            db, pr, lifecycle, device_ids, device_host_map,
        )
        db.commit()
    except AllocationError as exc:
        from backend.services.audit_writer import record_audit
        PlanRunStateMachine.transition(pr, PlanRunStatus.FAILED, reason="wifi_allocation_failed")
        pr.ended_at = datetime.now(timezone.utc)
        pr.result_summary = {
            "dispatch_failed": True,
            "reason": "wifi_allocation_failed",
            "error": str(exc),
        }
        flag_modified(pr, "result_summary")
        record_audit(
            db,
            action="plan_dispatch_failed",
            resource_type="plan_run",
            resource_id=pr.id,
            details={"reason": "wifi_allocation_failed", "error": str(exc)},
        )
        db.commit()
        logger.warning(
            "plan_dispatch_wifi_allocation_failed plan_run=%d error=%s",
            plan_run_id, exc,
        )
        return
    except IntegrityError as exc:
        if "uq_job_active_per_device" not in str(exc.orig or exc):
            raise  # unrelated constraint — surface it, don't mask
        db.rollback()  # discards every job + allocation row of this attempt
        _fail_plan_run_on_device_conflict(plan_run_id, db, error=str(exc.orig or exc))
        return
    except SuiteMaterializationConflict as exc:
        # R05-F13 (#976): 门禁后套件内容被改动，物化注入会与已校验内容不一致——
        # 显式失败（可检测），不放行不一致的 expected_testpoint_count。
        from backend.services.audit_writer import record_audit

        db.rollback()
        PlanRunStateMachine.transition(
            pr, PlanRunStatus.FAILED, reason="suite_content_changed"
        )
        pr.ended_at = datetime.now(timezone.utc)
        pr.result_summary = {
            "dispatch_failed": True,
            "reason": "suite_content_changed",
            "error": str(exc),
        }
        flag_modified(pr, "result_summary")
        record_audit(
            db,
            action="plan_dispatch_failed",
            resource_type="plan_run",
            resource_id=pr.id,
            details={"reason": "suite_content_changed", "error": str(exc)},
        )
        db.commit()
        logger.warning(
            "plan_dispatch_suite_content_changed plan_run=%d error=%s",
            plan_run_id, exc,
        )
        return
    db.refresh(pr)
    logger.info(
        "plan_run_dispatch_completed plan=%d plan_run=%d jobs=%d",
        pr.plan_id, pr.id, len(device_ids),
    )


def _sync_allocate_poolless_usbnet(
    db: Session,
    device_ids: list[int],
    *,
    device_host_map: dict[int, str],
) -> dict[int, dict[str, Any]]:
    """Allocate poolless ``usb_net(direct)`` quotas against per-host capabilities and caps."""
    if not device_ids:
        return {}
    host_ids_set = {device_host_map[d] for d in device_ids if device_host_map.get(d)}
    hosts_by_id = _load_hosts_by_id(db, host_ids_set)
    host_usbnet_sets, _ = current_host_usbnet_device_sets_sync(db, sorted(host_ids_set))

    assignments: dict[int, dict[str, Any]] = {}
    for device_id in device_ids:
        host_id = device_host_map.get(device_id)
        host = hosts_by_id.get(host_id) if host_id else None
        if host is None or not host_supports_usbnet(host, db=db):
            raise AllocationError(
                f"host {host_id!r} does not have enabled 'usb_net' capability"
            )
        host_cap = effective_host_usbnet_hard_cap(host)
        cur_host_usb = host_usbnet_sets.setdefault(host_id, set())
        if len(cur_host_usb | {device_id}) > host_cap:
            raise AllocationError(
                f"host {host_id!r} usb_net hard cap exceeded ({len(cur_host_usb)}/{host_cap})"
            )
        cur_host_usb.add(device_id)
        assignments[device_id] = {
            "resource_type": "usb_net",
            "egress": DEFAULT_EGRESS,
            "max_devices_per_host": host_cap,
        }
    return assignments


def materialize_jobs_and_allocations(
    db: Session,
    pr: PlanRun,
    lifecycle: dict,
    device_ids: list[int],
    device_host_map: dict,
) -> dict[int, int]:
    """Shared materializer: unified network supply allocation + PENDING JobInstances
    + ``resource_allocation`` + ``device_network_session(status='RESERVED')`` (Point 1).

    Network supply is allocated when:
      1. the lifecycle contains a legacy ``connect_wifi`` step (auto-picks
         active ``wifi(direct)`` pool when no explicit pool was passed), OR
      2. the operator passed ``network_pool_id`` / ``wifi_pool_id`` and the
         lifecycle has an enabled network consumer step (``setup_network``,
         ``connect_wifi``, or ``monkey_setup``), OR
      3. ``setup_network`` uses poolless ``usb_net(direct)`` without requiring
         ``network_pool_id`` (preserving & reusing already-active ``manual`` ``usb_net``).
    """
    run_ctx = pr.run_context or {}
    net_pool_id = run_ctx.get("network_pool_id")
    wifi_pool_id = run_ctx.get("wifi_pool_id")
    if (
        net_pool_id is not None
        and wifi_pool_id is not None
        and net_pool_id != wifi_pool_id
    ):
        raise AllocationError(
            f"network_pool_id ({net_pool_id}) conflicts with wifi_pool_id ({wifi_pool_id})"
        )
    requested_pool_id = net_pool_id if net_pool_id is not None else wifi_pool_id

    reqs = _analyze_lifecycle_network_requirements(lifecycle)
    if reqs.is_contradictory:
        raise AllocationError(reqs.conflict_reason or "conflicting network step requirements")

    if requested_pool_id is not None and not reqs.has_network_steps:
        logger.warning(
            "network_pool_id ignored — lifecycle has no network consumer steps plan_run=%d",
            pr.id,
        )
        requested_pool_id = None

    needs_pooled_network = reqs.has_connect_wifi or (
        requested_pool_id is not None and reqs.has_network_steps
    )
    needs_poolless_usbnet = (
        not needs_pooled_network
        and requested_pool_id is None
        and reqs.allows_poolless_usbnet
        and (reqs.setup_network_required or reqs.allowed_types == frozenset({"usb_net"}))
    )
    if not needs_pooled_network and not needs_poolless_usbnet and reqs.setup_network_required:
        raise AllocationError("network_pool_id is required when setup_network.required=true")

    requested_pool = db.get(ResourcePool, requested_pool_id) if requested_pool_id is not None else None
    allow_reuse_manual_usbnet = (
        (needs_poolless_usbnet or (
            needs_pooled_network
            and (requested_pool is None or requested_pool.resource_type == "usb_net")
        ))
        and "usb_net" in reqs.allowed_types
    )
    reused_manual_devices: dict[int, DeviceNetworkSession] = {}
    if allow_reuse_manual_usbnet and device_ids:
        manual_rows = db.execute(
            select(DeviceNetworkSession).where(
                DeviceNetworkSession.device_id.in_(device_ids),
                DeviceNetworkSession.source == "manual",
                DeviceNetworkSession.resource_type == "usb_net",
                DeviceNetworkSession.status == "ACTIVE",
            )
        ).scalars().all()
        reused_host_ids = {
            device_host_map.get(ms.device_id)
            for ms in manual_rows
            if device_host_map.get(ms.device_id)
        }
        reused_hosts_by_id = _load_hosts_by_id(db, reused_host_ids)
        host_usbnet_ok_cache: dict[str, bool] = {}
        for ms in manual_rows:
            if ms.egress not in reqs.allowed_egresses:
                continue
            hid = device_host_map.get(ms.device_id)
            if not hid:
                continue
            if hid not in host_usbnet_ok_cache:
                host_usbnet_ok_cache[hid] = host_supports_usbnet(
                    reused_hosts_by_id.get(hid), db=db,
                )
            if host_usbnet_ok_cache[hid]:
                reused_manual_devices[ms.device_id] = ms

    alloc_device_ids = [did for did in device_ids if did not in reused_manual_devices]

    network_assignments: dict[int, tuple[ResourcePool, dict[str, Any]]] = {}
    poolless_usbnet_assignments: dict[int, dict[str, Any]] = {}
    if needs_pooled_network and alloc_device_ids:
        # ADR-0066 D3.3: connect_wifi auto-select MUST strictly pick wifi(direct).
        auto_egress = (
            DEFAULT_EGRESS
            if requested_pool_id is None and reqs.has_connect_wifi and not reqs.has_setup_network
            else None
        )
        network_assignments = _sync_allocate_devices(
            db,
            alloc_device_ids,
            resource_type=None,
            pool_id=requested_pool_id,
            device_host_map=device_host_map,
            allowed_types=reqs.allowed_types,
            allowed_egresses=reqs.allowed_egresses,
            egress=auto_egress,
        )
        logger.info(
            "plan_dispatch_network_allocated: devices=%d pool=%s legacy=%s reused_manual=%d",
            len(alloc_device_ids),
            requested_pool_id if requested_pool_id is not None else "auto",
            reqs.is_legacy_only,
            len(reused_manual_devices),
        )
    elif needs_poolless_usbnet and alloc_device_ids:
        poolless_usbnet_assignments = _sync_allocate_poolless_usbnet(
            db,
            alloc_device_ids,
            device_host_map=device_host_map,
        )
        logger.info(
            "plan_dispatch_poolless_usbnet_allocated: devices=%d reused_manual=%d",
            len(alloc_device_ids),
            len(reused_manual_devices),
        )

    snapshot = pr.plan_snapshot if isinstance(pr.plan_snapshot, dict) else {}
    auto_td = snapshot.get("auto_teardown_network")
    if (
        auto_td is None
        and not _lifecycle_has_teardown_network(lifecycle)
        and (
            bool(poolless_usbnet_assignments)
            or any(pool.resource_type == "usb_net" for pool, _ in network_assignments.values())
        )
    ):
        auto_td = _resolve_active_teardown_network_spec(db)

    now = datetime.now(timezone.utc)
    # Bulk materialization (reviewer, Step 4.1): build every JobInstance, then
    # ONE add_all + single flush — a 1000-device plan no longer does 1000
    # round-trips while holding the PlanRun/PlanRunHost admission locks.
    jobs: list[JobInstance] = []
    # ADR-0030 §3.4：托管套件的 mtbf_* 步骤参数注入。以 prepare 冻结的
    # dispatch_suite 为源（快照语义——绑定事后解除不改变在途 Run 的行为）；
    # 无冻结块的 Run（P0 存量）完全不注入，脚本侧 env 回落保持原样。
    suite_ctx = run_ctx.get("dispatch_suite") or {}
    suite_params = step_params_for_dispatch(db, suite_ctx) if suite_ctx else {}
    for device_id in device_ids:
        assigned = network_assignments.get(device_id)
        poolless_params = poolless_usbnet_assignments.get(device_id)
        reused_manual = reused_manual_devices.get(device_id)
        resolved_pipeline = {"lifecycle": deepcopy(lifecycle)}
        if reused_manual is not None:
            resolved_pipeline = _inject_network_params(
                resolved_pipeline,
                {"resource_type": "usb_net", "egress": reused_manual.egress},
            )
        elif assigned is not None:
            _pool, alloc_params = assigned
            resolved_pipeline = _inject_network_params(resolved_pipeline, alloc_params)
            if _pool.resource_type == "usb_net":
                resolved_pipeline = _append_auto_usbnet_teardown(resolved_pipeline, auto_td)
        elif poolless_params is not None:
            resolved_pipeline = _inject_network_params(resolved_pipeline, poolless_params)
            resolved_pipeline = _append_auto_usbnet_teardown(resolved_pipeline, auto_td)
        if suite_params:
            resolved_pipeline = _inject_suite_params(resolved_pipeline, suite_params)

        jobs.append(JobInstance(
            plan_run_id=pr.id,
            plan_id=pr.plan_id,
            device_id=device_id,
            host_id=device_host_map.get(device_id),
            status=JobStatus.PENDING.value,
            pipeline_def=resolved_pipeline,
            created_at=now,
            updated_at=now,
        ))
    db.add_all(jobs)
    db.flush()  # single flush assigns every job.id (and trips the unique index)
    job_device_pairs = {job.id: job.device_id for job in jobs}

    # ADR-0026 §6: O(1) aggregation needs total_job_count at materialization.
    # Admission pump also writes this (same value); legacy dispatch relied on
    # the fallback full-job scan until P2 — set it here for both paths.
    pr.total_job_count = len(jobs)

    if network_assignments or poolless_usbnet_assignments:
        if network_assignments:
            _sync_create_allocations(db, network_assignments, job_device_pairs)
        # ADR-0066 D2.4 Point 1: reserve device_network_session in the same tx.
        reserved_sessions: list[DeviceNetworkSession] = []
        for job in jobs:
            assigned = network_assignments.get(job.device_id)
            poolless_params = poolless_usbnet_assignments.get(job.device_id)
            if assigned is None and poolless_params is None:
                continue
            host_id = job.host_id or device_host_map.get(job.device_id)
            if not host_id:
                raise AllocationError(
                    f"device {job.device_id} missing host_id for network session reservation"
                )
            if assigned is not None:
                pool, _params = assigned
                sess_pool_id = pool.id
                sess_type = pool.resource_type
                sess_egress = pool_egress(pool.config)
            else:
                assert poolless_params is not None
                sess_pool_id = None
                sess_type = "usb_net"
                sess_egress = str(poolless_params["egress"])
            reserved_sessions.append(
                DeviceNetworkSession(
                    device_id=job.device_id,
                    host_id=host_id,
                    resource_pool_id=sess_pool_id,
                    resource_type=sess_type,
                    egress=sess_egress,
                    source="job",
                    plan_run_id=pr.id,
                    job_instance_id=job.id,
                    lease_id=None,
                    generation=None,
                    legacy_path=reqs.is_legacy_only,
                    status="RESERVED",
                    release_reason=None,
                    created_by=pr.triggered_by,
                    expires_at=None,
                    created_at=now,
                    updated_at=now,
                )
            )
        if reserved_sessions:
            db.add_all(reserved_sessions)
            db.flush()

    return job_device_pairs


def _fail_plan_run_on_device_conflict(
    plan_run_id: int, db: Session, *, error: str
) -> None:
    """Settle a materialization race loser as structured FAILED (fresh tx).

    Runs after a rollback, so the PlanRun must be re-fetched and re-locked. A
    concurrent abort/aggregation may already have moved it off RUNNING — the
    terminal guard skips the transition in that case (never overwrite).
    """
    from backend.services.audit_writer import record_audit

    pr = db.execute(
        select(PlanRun)
        .where(PlanRun.id == plan_run_id)
        .with_for_update(key_share=True)
    ).scalar_one_or_none()
    if pr is None:
        db.rollback()
        logger.warning(
            "plan_dispatch_device_conflict_plan_run_gone plan_run=%d", plan_run_id,
        )
        return
    if pr.status != PlanRunStatus.RUNNING.value:
        db.rollback()
        logger.info(
            "plan_dispatch_device_conflict_skip_terminal plan_run=%d status=%s",
            plan_run_id, pr.status,
        )
        return

    PlanRunStateMachine.transition(
        pr, PlanRunStatus.FAILED, reason="device_conflict_at_materialization",
    )
    pr.ended_at = datetime.now(timezone.utc)
    pr.result_summary = {
        "dispatch_failed": True,
        "reason": "device_conflict_at_materialization",
        "error": error[:500],
    }
    flag_modified(pr, "result_summary")
    record_audit(
        db,
        action="plan_dispatch_failed",
        resource_type="plan_run",
        resource_id=pr.id,
        details={
            "reason": "device_conflict_at_materialization",
            "error": error[:500],
        },
    )
    db.commit()
    logger.warning(
        "plan_dispatch_failed_device_conflict plan_run=%d", plan_run_id,
    )


def dispatch_plan_sync(
    plan_id: int,
    device_ids: list[int],
    triggered_by: str,
    db: Session,
    run_type: str = "MANUAL",
    run_context: dict | None = None,
    parent_plan_run_id: int | None = None,
    root_plan_run_id: int | None = None,
    chain_index: int | None = None,
) -> PlanRun:
    """ADR-0026 — Sync prepare for SCHEDULE / CHAIN / AI trigger paths.

    Creates a ``QUEUED`` PlanRun; the admission pump materialises jobs
    asynchronously.  Callers receive the queued row immediately.

    Atomic-protection gate is enforced inside ``prepare_plan_run`` (B12-U11 /
    #4206 C16); this wrapper must not bypass that path.
    """
    merged_run_ctx = dict(run_context or {})
    if not merged_run_ctx.get("dispatch_state"):
        merged_run_ctx["dispatch_state"] = initial_dispatch_state()

    pr = prepare_plan_run(
        plan_id=plan_id,
        device_ids=device_ids,
        triggered_by=triggered_by,
        db=db,
        run_type=run_type,
        run_context=merged_run_ctx,
        parent_plan_run_id=parent_plan_run_id,
        root_plan_run_id=root_plan_run_id,
        chain_index=chain_index,
    )

    if pr.status != PlanRunStatus.QUEUED.value:
        raise PlanDispatchError(
            f"Unexpected plan_run status after prepare: {pr.status} "
            f"(expected QUEUED)",
        )
    return pr


class AllocationError(Exception):
    pass
