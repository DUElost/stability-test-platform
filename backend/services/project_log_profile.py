"""ADR-0067 D3 — 项目日志预设应用判定与 #2649 有效设备集划分（单一事实源）。

本模块为叶服务（不依赖任何其他 ``backend.services.*``），供
``plan_dispatcher_core``、``plan_dispatcher_sync``、``plan_confirmation``、
``plan_parameter_projection`` 与 ``backend/api/routes/plans.py`` 共用。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.api.schemas.project_log_profile import normalize_log_profile
from backend.core.device_serial import is_placeholder_serial
from backend.models.host import Device, Host
from backend.models.project import TestProject
from backend.models.project_model import ProjectModel
from backend.services.project_attribution import attribution_join_on

TARGET_SCRIPT_NAME = "log_prepare"

STATUS_APPLIED = "applied"
STATUS_NOT_APPLICABLE = "not_applicable"
STATUS_SKIPPED_UNBOUND_PLAN = "skipped_unbound_plan"
STATUS_SKIPPED_PROJECT_INACTIVE = "skipped_project_inactive"
STATUS_SKIPPED_EMPTY_PROFILE = "skipped_empty_profile"
STATUS_SKIPPED_DEVICE_MISMATCH = "skipped_device_mismatch"
STATUS_PENDING_DEVICES = "pending_devices"

RESOLUTION_SOURCE_PLAN_BOUND = "plan_bound"
RESOLUTION_SOURCE_DEVICE_DERIVED = "device_derived"
VALID_RESOLUTION_SOURCES = frozenset({
    RESOLUTION_SOURCE_PLAN_BOUND,
    RESOLUTION_SOURCE_DEVICE_DERIVED,
})

# ADR-0067 v1.1 D3.3 / D4.1：仅允许 5 个派发/预览态进入 run/preview、prepare_plan_run 与确认指纹；
# ``pending_devices`` 与 ``skipped_unbound_plan`` 仅限无目标设备的静态投影入口。
DISPATCH_STATUSES = frozenset({
    STATUS_APPLIED,
    STATUS_NOT_APPLICABLE,
    STATUS_SKIPPED_PROJECT_INACTIVE,
    STATUS_SKIPPED_EMPTY_PROFILE,
    STATUS_SKIPPED_DEVICE_MISMATCH,
})

ALL_STATUSES = DISPATCH_STATUSES | {STATUS_PENDING_DEVICES, STATUS_SKIPPED_UNBOUND_PLAN}


@dataclass(frozen=True)
class DeviceAttributionSnapshot:
    """单次 ``READ COMMITTED`` 归属读快照（ADR-0067 v1.1 D4.3）。

    在单次 ``prepare_plan_run`` / ``preview_plan_dispatch_sync`` 内对
    ``evaluated_device_ids`` 仅执行一次 ``Device ⟕ ProjectModel(is_active=TRUE) ⟕ TestProject``
    查询，并在内存中同时服务：
    1. 日志预设归属判定（路径 A / 路径 B 严格 100% 一致性）；
    2. ``PlanRun.project_id`` 报表与项目矩阵归属冻结（Owner 2026-12-07 R1 选项 a）。
    """

    evaluated_device_ids: tuple[int, ...]
    mapped_by_device: Mapping[int, frozenset[tuple[int, Optional[str]]]]


def read_device_attribution_snapshot(
    db: Session,
    evaluated_device_ids: Iterable[int],
) -> DeviceAttributionSnapshot:
    """对有效设备集执行唯一一次 ``READ COMMITTED`` 归属读快照（ADR-0067 v1.1 D4.3）。"""
    eval_ids = tuple(sorted(set(int(d) for d in evaluated_device_ids)))
    if not eval_ids:
        return DeviceAttributionSnapshot(evaluated_device_ids=(), mapped_by_device={})

    rows = db.execute(
        select(
            Device.id,
            ProjectModel.project_id.label("mapped_project_id"),
            TestProject.project_key.label("mapped_project_key"),
        )
        .select_from(Device)
        .outerjoin(
            ProjectModel,
            attribution_join_on(Device.model, Device.product),
        )
        .outerjoin(TestProject, TestProject.id == ProjectModel.project_id)
        .where(Device.id.in_(eval_ids))
    ).all()

    buckets: dict[int, set[tuple[int, Optional[str]]]] = {}
    for row in rows:
        bucket = buckets.setdefault(int(row.id), set())
        if row.mapped_project_id is not None:
            bucket.add((int(row.mapped_project_id), row.mapped_project_key))

    frozen_map = {did: frozenset(items) for did, items in buckets.items()}
    return DeviceAttributionSnapshot(
        evaluated_device_ids=eval_ids,
        mapped_by_device=frozen_map,
    )


def infer_frozen_project_from_snapshot(
    plan_project_id: Optional[int],
    *,
    project_log_profile: Optional[Mapping[str, Any]],
    attribution_snapshot: Optional[DeviceAttributionSnapshot],
) -> tuple[Optional[int], bool, list[str]]:
    """基于单次归属读快照冻结 ``PlanRun.project_id``（ADR-0067 v1.1 D4.3，Owner R1 选项 a）。

    - ``plan.project_id IS NOT NULL`` → 直接冻结 ``plan.project_id``（``project_inferred=False``）；
    - ``plan.project_id IS NULL`` 且预设为 ``applied``（``device_derived``）→ 直取
      ``derived_project_id``（``project_inferred=True``，无 ``project_mixed``），与
      ``plan_snapshot["project_log_profile"]["project_id"]`` 无条件一致，不被已剔除的
      ``#2649`` 冲突设备众数覆盖；
    - ``plan.project_id IS NULL`` 且预设为 ``skipped_*`` / ``not_applicable`` → 按同一
      归属读快照内 ``evaluated_device_ids`` 的设备计数众数冻结（全部未映射返回 ``None``；
      存在多项目有效设备时写入 ``project_mixed``）。
    返回 ``(frozen_project_id, project_inferred, mixed_project_keys)``。
    """
    if plan_project_id is not None:
        return int(plan_project_id), False, []

    if (
        isinstance(project_log_profile, Mapping)
        and project_log_profile.get("status") == STATUS_APPLIED
        and project_log_profile.get("resolution_source") == RESOLUTION_SOURCE_DEVICE_DERIVED
        and project_log_profile.get("project_id") is not None
    ):
        return int(project_log_profile["project_id"]), True, []

    if attribution_snapshot is None or not attribution_snapshot.evaluated_device_ids:
        return None, False, []

    counts: dict[int, int] = {}
    keys_by_pid: dict[int, str] = {}
    for did in attribution_snapshot.evaluated_device_ids:
        mapped = attribution_snapshot.mapped_by_device.get(did)
        if not mapped:
            continue
        for pid, pkey in mapped:
            counts[pid] = counts.get(pid, 0) + 1
            if pkey:
                keys_by_pid[pid] = pkey

    if not counts:
        return None, False, []

    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    frozen = ranked[0][0]
    mixed_keys = (
        sorted(keys_by_pid.get(pid, f"project:{pid}") for pid in counts)
        if len(counts) > 1
        else []
    )
    return frozen, True, mixed_keys


def _load_project_for_dispatch(
    db: Session,
    project_id: int,
    *,
    lock_for_share: bool,
) -> Optional[TestProject]:
    """按无环锁序 ``Plan (FOR SHARE) -> TestProject (FOR SHARE)`` 刷新并加载项目行。"""
    stmt = select(TestProject).where(TestProject.id == project_id)
    if lock_for_share:
        bind = db.get_bind()
        is_sqlite = bind is not None and bind.dialect.name.startswith("sqlite")
        if not is_sqlite:
            stmt = stmt.with_for_update(read=True)
    return db.execute(
        stmt,
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()


@dataclass(frozen=True)
class DispatchDevicePartition:
    """#2649 有效判定设备集拆分（preview 与 prepare 共用同一口径，ADR-0067 D3.1）。"""

    requested_device_ids: list[int]
    evaluated_device_ids: list[int]
    excluded_serial_conflict_device_ids: list[int]
    serial_conflicts: list[dict[str, Any]]


def _step_attr(step: Any, name: str) -> Any:
    if isinstance(step, Mapping):
        return step.get(name)
    return getattr(step, name, None)


def has_enabled_log_prepare_step(steps: Iterable[Any]) -> bool:
    """Plan 是否至少包含一个启用中的 ``script:log_prepare`` 步骤。"""
    for step in steps:
        if _step_attr(step, "enabled") is False:
            continue
        if _step_attr(step, "script_name") == TARGET_SCRIPT_NAME:
            return True
    return False


def extract_applied_log_profile(
    project_log_profile: Optional[Mapping[str, Any]],
) -> Optional[dict[str, Any]]:
    """仅当 ``status == 'applied'`` 且存在非空规范化键值时返回第 3 层预设。"""
    if not isinstance(project_log_profile, Mapping):
        return None
    if project_log_profile.get("status") != STATUS_APPLIED:
        return None
    raw = project_log_profile.get("effective_profile")
    if not isinstance(raw, Mapping):
        return None
    cleaned = {k: deepcopy(v) for k, v in raw.items() if v is not None}
    return cleaned or None


def extract_preview_log_profile(
    project_log_profile: Optional[Mapping[str, Any]],
) -> Optional[dict[str, Any]]:
    """L1 静态投影（含 ``pending_devices`` 预估）与 preview 共用的第 3 层预设提取器。"""
    if not isinstance(project_log_profile, Mapping):
        return None
    if project_log_profile.get("status") not in {STATUS_APPLIED, STATUS_PENDING_DEVICES}:
        return None
    raw = project_log_profile.get("effective_profile")
    if not isinstance(raw, Mapping):
        return None
    cleaned = {k: deepcopy(v) for k, v in raw.items() if v is not None}
    return cleaned or None


def partition_serial_conflict_devices(
    db: Session,
    requested_device_ids: list[int],
    *,
    preclassified_unavailable: Optional[list[dict[str, Any]]] = None,
) -> DispatchDevicePartition:
    """将请求设备集按 #2649 ``serial_conflict`` 拆分为有效判定集与剔除集（ADR-0067 D3.1）。

    - ``prepare_plan_run`` 可传入 ``_classify_dispatch_devices_sync`` 已判定的
      ``unavailable``，避免二次扫表；
    - ``preview_plan_dispatch_sync`` 无预先分类时直接按完全一致的占位序列号规则
      （排除退役主机/退役设备短路，与 ``_classify_dispatch_devices_sync`` 同源）识别。
    """
    requested = list(requested_device_ids)
    unique_ids = sorted(set(requested))
    if not unique_ids:
        return DispatchDevicePartition(
            requested_device_ids=requested,
            evaluated_device_ids=[],
            excluded_serial_conflict_device_ids=[],
            serial_conflicts=[],
        )

    if preclassified_unavailable is not None:
        conflicts = [
            dict(entry)
            for entry in preclassified_unavailable
            if entry.get("reason") == "serial_conflict"
        ]
    else:
        rows = db.execute(
            select(
                Device.id,
                Device.host_id,
                Device.serial,
                Device.retired_at.label("device_retired_at"),
                Host.retired_at.label("host_retired_at"),
            )
            .select_from(Device)
            .outerjoin(Host, Device.host_id == Host.id)
            .where(Device.id.in_(unique_ids))
        ).all()
        by_id = {row.id: row for row in rows}
        conflicts = []
        for did in unique_ids:
            snap = by_id.get(did)
            if snap is None or snap.host_id is None:
                continue
            if snap.host_retired_at is not None or snap.device_retired_at is not None:
                continue
            if is_placeholder_serial(snap.serial):
                conflicts.append({
                    "id": did,
                    "reason": "serial_conflict",
                    "serial": snap.serial,
                    "host_id": snap.host_id,
                })

    excluded_set = {int(entry["id"]) for entry in conflicts}
    excluded_ids = sorted(excluded_set)
    evaluated_ids = [did for did in unique_ids if did not in excluded_set]
    return DispatchDevicePartition(
        requested_device_ids=requested,
        evaluated_device_ids=evaluated_ids,
        excluded_serial_conflict_device_ids=excluded_ids,
        serial_conflicts=conflicts,
    )


def _resolution_payload(
    *,
    status: str,
    resolution_source: Optional[str],
    project_id: Optional[int],
    project_key: Optional[str],
    log_profile_version: Optional[int],
    effective_profile: Optional[dict[str, Any]],
    evaluated_device_ids: list[int],
    excluded_serial_conflict_device_ids: list[int],
    mismatch_summary: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "resolution_source": resolution_source,
        "project_id": project_id,
        "project_key": project_key,
        "log_profile_version": log_profile_version,
        "effective_profile": deepcopy(effective_profile) if effective_profile else {},
        "evaluated_device_ids": list(evaluated_device_ids),
        "excluded_serial_conflict_device_ids": list(excluded_serial_conflict_device_ids),
        "mismatch_summary": deepcopy(mismatch_summary) if mismatch_summary is not None else None,
    }


def _safe_normalize_profile(raw: Any) -> Optional[dict[str, Any]]:
    if raw is None:
        return None
    try:
        return normalize_log_profile(raw)
    except Exception:  # noqa: BLE001 — 防御历史上可能绕过校验的脏列
        return None


def resolve_project_log_profile_static(
    db: Session,
    steps: Iterable[Any],
    *,
    plan_project_id: Optional[int] = None,
    project_key: Optional[str] = None,
) -> dict[str, Any]:
    """无目标设备的静态 L1 投影判定（``GET /plans/{id}/parameter-projection`` 与草稿投影）。

    - 满足条件 1–4 → ``status = 'pending_devices'``，并携带规范化 ``effective_profile``
      供 L1 展示计划基线预估；
    - 草稿传入不存在 / ``SEED`` / ``ARCHIVED`` 的 ``project_key`` → 返回
      ``skipped_project_inactive``，绝不抛出 404/409 中断编辑（ADR-0067 D3.5）。
    """
    normalized_key = project_key.strip() if isinstance(project_key, str) else None
    if normalized_key == "":
        normalized_key = None

    project: Optional[TestProject] = None
    if plan_project_id is not None:
        project = db.get(TestProject, plan_project_id)
    elif normalized_key is not None:
        project = db.execute(
            select(TestProject).where(TestProject.project_key == normalized_key)
        ).scalar_one_or_none()

    resolved_project_id = project.id if project is not None else plan_project_id
    resolved_project_key = project.project_key if project is not None else normalized_key
    resolved_version = int(project.log_profile_version) if project is not None else None

    if not has_enabled_log_prepare_step(steps):
        return _resolution_payload(
            status=STATUS_NOT_APPLICABLE,
            resolution_source=None,
            project_id=resolved_project_id,
            project_key=resolved_project_key,
            log_profile_version=resolved_version,
            effective_profile=None,
            evaluated_device_ids=[],
            excluded_serial_conflict_device_ids=[],
        )

    if plan_project_id is None and normalized_key is None:
        return _resolution_payload(
            status=STATUS_SKIPPED_UNBOUND_PLAN,
            resolution_source=None,
            project_id=None,
            project_key=None,
            log_profile_version=None,
            effective_profile=None,
            evaluated_device_ids=[],
            excluded_serial_conflict_device_ids=[],
        )

    if (
        project is None
        or project.source != "USER"
        or project.status != "ACTIVE"
    ):
        return _resolution_payload(
            status=STATUS_SKIPPED_PROJECT_INACTIVE,
            resolution_source=RESOLUTION_SOURCE_PLAN_BOUND,
            project_id=resolved_project_id,
            project_key=resolved_project_key,
            log_profile_version=resolved_version,
            effective_profile=None,
            evaluated_device_ids=[],
            excluded_serial_conflict_device_ids=[],
        )

    cleaned = _safe_normalize_profile(project.log_profile)
    if not cleaned:
        return _resolution_payload(
            status=STATUS_SKIPPED_EMPTY_PROFILE,
            resolution_source=RESOLUTION_SOURCE_PLAN_BOUND,
            project_id=project.id,
            project_key=project.project_key,
            log_profile_version=int(project.log_profile_version),
            effective_profile=None,
            evaluated_device_ids=[],
            excluded_serial_conflict_device_ids=[],
        )

    return _resolution_payload(
        status=STATUS_PENDING_DEVICES,
        resolution_source=RESOLUTION_SOURCE_PLAN_BOUND,
        project_id=project.id,
        project_key=project.project_key,
        log_profile_version=int(project.log_profile_version),
        effective_profile=cleaned,
        evaluated_device_ids=[],
        excluded_serial_conflict_device_ids=[],
    )


def resolve_project_log_profile_for_dispatch(
    db: Session,
    plan: Any,
    steps: Iterable[Any],
    *,
    evaluated_device_ids: list[int],
    excluded_serial_conflict_device_ids: list[int],
    attribution_snapshot: Optional[DeviceAttributionSnapshot] = None,
    lock_derived_project: bool = True,
) -> dict[str, Any]:
    """preview 与 prepare_plan_run 共用的单次 D3.2 双路径判定器（ADR-0067 v1.1 D3 / D4.3）。

    前置条件：调用方已通过 ``load_plan_graph_for_confirmation`` 持有 ``Plan (FOR SHARE)``
    （路径 A 同时已锁定并刷新 ``TestProject(id=plan.project_id) (FOR SHARE)``）。
    - 路径 A（``plan.project_id IS NOT NULL``）：校验绑定项目为 ``USER+ACTIVE``、非空
      ``log_profile`` 且 100% 有效设备归属该项目，命中时 ``resolution_source="plan_bound"``；
    - 路径 B（通用 Plan，``plan.project_id IS NULL``）：基于单次 ``READ COMMITTED``
      归属读快照校验 100% 有效设备唯一映射至同一 ``derived_project_id``，在已持
      ``Plan (FOR SHARE)`` 下追加 ``TestProject(id=derived_project_id) (FOR SHARE)``
      并重验已锁定行满足 ``USER+ACTIVE`` 与非空 ``log_profile``，命中时
      ``resolution_source="device_derived"``；不得返回 ``skipped_unbound_plan``。
    """
    eval_ids = sorted(set(int(d) for d in evaluated_device_ids))
    excl_ids = sorted(set(int(d) for d in excluded_serial_conflict_device_ids))
    plan_project_id = getattr(plan, "project_id", None)

    project: Optional[TestProject] = (
        db.get(TestProject, plan_project_id)
        if plan_project_id is not None
        else None
    )
    resolved_project_key = project.project_key if project is not None else None
    resolved_version = int(project.log_profile_version) if project is not None else None

    if not has_enabled_log_prepare_step(steps):
        return _resolution_payload(
            status=STATUS_NOT_APPLICABLE,
            resolution_source=None,
            project_id=plan_project_id,
            project_key=resolved_project_key,
            log_profile_version=resolved_version,
            effective_profile=None,
            evaluated_device_ids=eval_ids,
            excluded_serial_conflict_device_ids=excl_ids,
        )

    # ── 路径 B：通用测试方案（plan.project_id IS NULL，ADR-0067 v1.1 D3.2） ──
    if plan_project_id is None:
        if not eval_ids:
            return _resolution_payload(
                status=STATUS_SKIPPED_DEVICE_MISMATCH,
                resolution_source=None,
                project_id=None,
                project_key=None,
                log_profile_version=None,
                effective_profile=None,
                evaluated_device_ids=eval_ids,
                excluded_serial_conflict_device_ids=excl_ids,
                mismatch_summary={
                    "unmapped_count": 0,
                    "other_project_keys": [],
                    "other_project_device_count": 0,
                },
            )

        snapshot = (
            attribution_snapshot
            if attribution_snapshot is not None
            else read_device_attribution_snapshot(db, eval_ids)
        )
        unmapped_count = 0
        mapped_device_count = 0
        distinct_project_ids: set[int] = set()
        distinct_project_keys: set[str] = set()
        multi_project_device = False

        for did in eval_ids:
            mapped = snapshot.mapped_by_device.get(did)
            if not mapped:
                unmapped_count += 1
                continue
            mapped_device_count += 1
            device_pids = {pid for pid, _ in mapped}
            if len(device_pids) > 1:
                multi_project_device = True
            for pid, pkey in mapped:
                distinct_project_ids.add(pid)
                distinct_project_keys.add(pkey or f"project:{pid}")

        if unmapped_count > 0 or multi_project_device or len(distinct_project_ids) != 1:
            return _resolution_payload(
                status=STATUS_SKIPPED_DEVICE_MISMATCH,
                resolution_source=None,
                project_id=None,
                project_key=None,
                log_profile_version=None,
                effective_profile=None,
                evaluated_device_ids=eval_ids,
                excluded_serial_conflict_device_ids=excl_ids,
                mismatch_summary={
                    "unmapped_count": unmapped_count,
                    "other_project_keys": sorted(distinct_project_keys),
                    "other_project_device_count": mapped_device_count,
                },
            )

        derived_project_id = next(iter(distinct_project_ids))
        # ADR-0067 v1.1 D3.2 / D4.3：在已持 Plan (FOR SHARE) 下追加
        # TestProject(id=derived_project_id) (FOR SHARE) 并基于锁定刷新行重验。
        derived_project = _load_project_for_dispatch(
            db, derived_project_id, lock_for_share=lock_derived_project,
        )
        derived_key = derived_project.project_key if derived_project is not None else None
        derived_ver = (
            int(derived_project.log_profile_version)
            if derived_project is not None
            else None
        )
        if (
            derived_project is None
            or derived_project.source != "USER"
            or derived_project.status != "ACTIVE"
        ):
            return _resolution_payload(
                status=STATUS_SKIPPED_PROJECT_INACTIVE,
                resolution_source=RESOLUTION_SOURCE_DEVICE_DERIVED,
                project_id=derived_project_id,
                project_key=derived_key,
                log_profile_version=derived_ver,
                effective_profile=None,
                evaluated_device_ids=eval_ids,
                excluded_serial_conflict_device_ids=excl_ids,
            )

        cleaned = _safe_normalize_profile(derived_project.log_profile)
        if not cleaned:
            return _resolution_payload(
                status=STATUS_SKIPPED_EMPTY_PROFILE,
                resolution_source=RESOLUTION_SOURCE_DEVICE_DERIVED,
                project_id=derived_project.id,
                project_key=derived_project.project_key,
                log_profile_version=int(derived_project.log_profile_version),
                effective_profile=None,
                evaluated_device_ids=eval_ids,
                excluded_serial_conflict_device_ids=excl_ids,
            )

        return _resolution_payload(
            status=STATUS_APPLIED,
            resolution_source=RESOLUTION_SOURCE_DEVICE_DERIVED,
            project_id=derived_project.id,
            project_key=derived_project.project_key,
            log_profile_version=int(derived_project.log_profile_version),
            effective_profile=cleaned,
            evaluated_device_ids=eval_ids,
            excluded_serial_conflict_device_ids=excl_ids,
            mismatch_summary=None,
        )

    # ── 路径 A：Plan 显式绑定项目（plan.project_id IS NOT NULL） ──────────────
    if (
        project is None
        or project.source != "USER"
        or project.status != "ACTIVE"
    ):
        return _resolution_payload(
            status=STATUS_SKIPPED_PROJECT_INACTIVE,
            resolution_source=RESOLUTION_SOURCE_PLAN_BOUND,
            project_id=plan_project_id,
            project_key=resolved_project_key,
            log_profile_version=resolved_version,
            effective_profile=None,
            evaluated_device_ids=eval_ids,
            excluded_serial_conflict_device_ids=excl_ids,
        )

    cleaned = _safe_normalize_profile(project.log_profile)
    if not cleaned:
        return _resolution_payload(
            status=STATUS_SKIPPED_EMPTY_PROFILE,
            resolution_source=RESOLUTION_SOURCE_PLAN_BOUND,
            project_id=project.id,
            project_key=project.project_key,
            log_profile_version=int(project.log_profile_version),
            effective_profile=None,
            evaluated_device_ids=eval_ids,
            excluded_serial_conflict_device_ids=excl_ids,
        )

    if not eval_ids:
        return _resolution_payload(
            status=STATUS_SKIPPED_DEVICE_MISMATCH,
            resolution_source=RESOLUTION_SOURCE_PLAN_BOUND,
            project_id=project.id,
            project_key=project.project_key,
            log_profile_version=int(project.log_profile_version),
            effective_profile=None,
            evaluated_device_ids=eval_ids,
            excluded_serial_conflict_device_ids=excl_ids,
            mismatch_summary={
                "unmapped_count": 0,
                "other_project_keys": [],
                "other_project_device_count": 0,
            },
        )

    snapshot = (
        attribution_snapshot
        if attribution_snapshot is not None
        else read_device_attribution_snapshot(db, eval_ids)
    )

    unmapped_count = 0
    other_project_device_count = 0
    other_project_keys: set[str] = set()
    all_match = True

    for did in eval_ids:
        mapped = snapshot.mapped_by_device.get(did)
        if not mapped:
            unmapped_count += 1
            all_match = False
            continue
        mapped_ids = {pid for pid, _ in mapped}
        if mapped_ids == {project.id}:
            continue
        all_match = False
        other_project_device_count += 1
        for pid, pkey in mapped:
            if pid != project.id:
                other_project_keys.add(pkey or f"project:{pid}")

    if all_match:
        return _resolution_payload(
            status=STATUS_APPLIED,
            resolution_source=RESOLUTION_SOURCE_PLAN_BOUND,
            project_id=project.id,
            project_key=project.project_key,
            log_profile_version=int(project.log_profile_version),
            effective_profile=cleaned,
            evaluated_device_ids=eval_ids,
            excluded_serial_conflict_device_ids=excl_ids,
            mismatch_summary=None,
        )

    return _resolution_payload(
        status=STATUS_SKIPPED_DEVICE_MISMATCH,
        resolution_source=RESOLUTION_SOURCE_PLAN_BOUND,
        project_id=project.id,
        project_key=project.project_key,
        log_profile_version=int(project.log_profile_version),
        effective_profile=None,
        evaluated_device_ids=eval_ids,
        excluded_serial_conflict_device_ids=excl_ids,
        mismatch_summary={
            "unmapped_count": unmapped_count,
            "other_project_keys": sorted(other_project_keys),
            "other_project_device_count": other_project_device_count,
        },
    )
