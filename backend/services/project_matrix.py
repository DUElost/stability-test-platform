"""B16 W1-U4：项目 ``Build × 专项`` 覆盖矩阵只读聚合服务。

按冻结 ``PlanRun.project_id`` 与根任务树（``effective_root_id``，ADR-0070）聚合：
- 自动纳入通用方案（``Plan.project_id IS NULL``）在派发时冻结到目标项目的 Run
  （ADR-0067 v1.1 ``device_derived`` / 众数）；
- 同一根树内按 ``(root_id, specialty_key)`` 切片归并节点（同专项 ``catchup`` /
  ``append`` / ``manual_attach`` 子节点去重合并；异专项挂载或链式子任务各自归属
  其自身专项与 Build，同时保留 ``latest_root_run_id`` 根树关联）；
- 覆盖设备数兼容无 ``plan_run_target_device`` 的早期真实 Job，同时严格排除
  ``run_context.dispatch_rejected_devices`` 标记的串号冲突拒绝态物化 Job；
- 混 Build（多版本并存）与未上报 Build 显式落入 ``__mixed__`` / ``__unknown__`` 桶，
  不静默丢弃也不伪造单一版本号；
- 全程 O(1) 批量查询（无逐行/逐树 N+1）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, Optional

from sqlalchemy import literal, or_, select
from sqlalchemy.orm import Session

from backend.agent.contracts.specialty_registry import (
    KNOWN_SPECIALTY_KEYS,
    SPECIALTY_REGISTRY,
)
from backend.api.schemas.project import (
    ProjectCoverageMatrixOut,
    ProjectMatrixBuildRowOut,
    ProjectMatrixCellOut,
    ProjectMatrixSpecialtyColumnOut,
)
from backend.models.enums import PlanRunStatus
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunTargetDevice
from backend.models.project import Specialty
from backend.services.plan_run_offline_policy import extract_frozen_specialty_key
from backend.services.plan_run_read_common import aware
from backend.services.plan_run_tree import effective_root_id
from backend.services.project_registry import get_project_or_404

MIXED_BUILD_KEY = "__mixed__"
MIXED_BUILD_LABEL = "混合 Build"
UNKNOWN_BUILD_KEY = "__unknown__"
UNKNOWN_BUILD_LABEL = "未上报 Build"
UNASSIGNED_SPECIALTY_KEY = "unassigned"
UNASSIGNED_SPECIALTY_LABEL = "未分类"

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ACTIVE_STATUS_PRIORITY: tuple[str, ...] = (
    PlanRunStatus.RUNNING.value,
    PlanRunStatus.PRECHECK.value,
    PlanRunStatus.QUEUED.value,
)


@dataclass(frozen=True)
class _AggregatedTreeSpecialtySlice:
    root_id: int
    primary_run_id: int
    plan_id: int
    plan_name: Optional[str]
    is_generic_plan: bool
    specialty_key: str
    build_key: str
    display_label: str
    bucket_kind: Literal["single", "mixed", "unknown"]
    build_versions: tuple[str, ...]
    status: str
    started_at: datetime
    ended_at: Optional[datetime]
    node_count: int
    device_count: int


def _canonical_columns(
    extra_specialties: dict[str, tuple[str, int]],
    *,
    include_unassigned: bool,
) -> list[ProjectMatrixSpecialtyColumnOut]:
    cols: list[ProjectMatrixSpecialtyColumnOut] = [
        ProjectMatrixSpecialtyColumnOut(
            key=spec.key,
            display_name=spec.display_name,
            sort_order=spec.sort_order,
        )
        for spec in sorted(
            SPECIALTY_REGISTRY.values(),
            key=lambda s: (s.sort_order, s.key),
        )
    ]
    known_keys = {col.key for col in cols}
    extras = [
        ProjectMatrixSpecialtyColumnOut(
            key=key,
            display_name=display_name,
            sort_order=sort_order,
        )
        for key, (display_name, sort_order) in extra_specialties.items()
        if key not in known_keys
    ]
    extras.sort(key=lambda c: (c.sort_order, c.key))
    cols.extend(extras)
    if include_unassigned and UNASSIGNED_SPECIALTY_KEY not in known_keys:
        cols.append(
            ProjectMatrixSpecialtyColumnOut(
                key=UNASSIGNED_SPECIALTY_KEY,
                display_name=UNASSIGNED_SPECIALTY_LABEL,
                sort_order=9999,
            )
        )
    return cols


def _extract_slice_builds(
    nodes: list[PlanRun],
) -> tuple[str, str, Literal["single", "mixed", "unknown"], tuple[str, ...]]:
    distinct_builds: set[str] = set()
    for run in nodes:
        ctx = run.run_context if isinstance(run.run_context, dict) else {}
        dev_builds = ctx.get("device_builds")
        if isinstance(dev_builds, dict):
            for raw_bv in dev_builds.values():
                if isinstance(raw_bv, str) and raw_bv.strip():
                    distinct_builds.add(raw_bv.strip())
        if isinstance(run.build_version, str) and run.build_version.strip():
            distinct_builds.add(run.build_version.strip())
    sorted_builds = tuple(sorted(distinct_builds))
    if len(sorted_builds) == 1:
        single = sorted_builds[0]
        return single, single, "single", sorted_builds
    if len(sorted_builds) > 1:
        return MIXED_BUILD_KEY, MIXED_BUILD_LABEL, "mixed", sorted_builds
    return UNKNOWN_BUILD_KEY, UNKNOWN_BUILD_LABEL, "unknown", ()


def _rejected_device_ids_for_run(run: PlanRun) -> set[int]:
    """提取 ``run_context.dispatch_rejected_devices`` 中被拒绝执行的设备 ID（#2649）。"""
    ctx = run.run_context if isinstance(run.run_context, dict) else {}
    rejected = ctx.get("dispatch_rejected_devices")
    if not isinstance(rejected, list):
        return set()
    out: set[int] = set()
    for entry in rejected:
        if isinstance(entry, dict) and entry.get("id") is not None:
            try:
                out.add(int(entry["id"]))
            except (TypeError, ValueError):
                continue
    return out


def _enum_str(value: object) -> str:
    return value.value if isinstance(value, Enum) else str(value)


def _aggregate_nodes_status(nodes: list[PlanRun]) -> str:
    statuses = {_enum_str(run.status) for run in nodes}
    for active in _ACTIVE_STATUS_PRIORITY:
        if active in statuses:
            return active
    if statuses == {PlanRunStatus.SUCCESS.value}:
        return PlanRunStatus.SUCCESS.value
    if statuses == {PlanRunStatus.FAILED.value}:
        return PlanRunStatus.FAILED.value
    return PlanRunStatus.PARTIAL_SUCCESS.value


def _slice_ended_at(nodes: list[PlanRun], status: str) -> Optional[datetime]:
    if status in _ACTIVE_STATUS_PRIORITY:
        return None
    ended_candidates = [aware(run.ended_at) for run in nodes if run.ended_at is not None]
    if not ended_candidates:
        return None
    return max(ended_candidates)


def _sort_dt(ts: Optional[datetime]) -> datetime:
    return aware(ts) or _EPOCH_UTC


def build_project_coverage_matrix(
    db: Session,
    project_key: str,
    *,
    limit_builds: int = 20,
) -> ProjectCoverageMatrixOut:
    """构建指定项目的 ``Build × 专项`` 覆盖矩阵（只读，按冻结归因与根树切片聚合）。"""
    project = get_project_or_404(db, project_key)
    # 严格按根 Run 冻结的 PlanRun.project_id 分区（ADR-0070：根满足 root_plan_run_id IS NULL 或指向自身）：
    # 自动纳入通用方案（Plan.project_id IS NULL）派发冻结到本项目的根树，
    # 同时杜绝他项目根树或混项目 project_id IS NULL 根树跨项目渗漏。
    root_runs = (
        db.execute(
            select(PlanRun).where(
                PlanRun.project_id == project.id,
                or_(
                    PlanRun.root_plan_run_id.is_(None),
                    PlanRun.root_plan_run_id == PlanRun.id,
                ),
            )
        )
        .scalars()
        .all()
    )
    if not root_runs:
        return ProjectCoverageMatrixOut(
            project_key=project.project_key,
            display_name=project.display_name,
            specialties=_canonical_columns({}, include_unassigned=False),
            rows=[],
            total_build_rows=0,
            total_root_trees=0,
            truncated=False,
        )

    runs_by_id: dict[int, PlanRun] = {run.id: run for run in root_runs}
    owned_root_ids = sorted(runs_by_id.keys())

    children = (
        db.execute(
            select(PlanRun).where(PlanRun.root_plan_run_id.in_(owned_root_ids))
        )
        .scalars()
        .all()
    )
    for child in children:
        # 子节点若明确冻结归属另一项目，不混入当前项目的覆盖切片
        if child.project_id is not None and child.project_id != project.id:
            continue
        runs_by_id[child.id] = child

    owned_root_set = set(owned_root_ids)
    tree_nodes: dict[int, dict[int, PlanRun]] = {
        rid: {rid: runs_by_id[rid]} for rid in owned_root_ids
    }
    for run in runs_by_id.values():
        rid = effective_root_id(run)
        if rid in owned_root_set:
            tree_nodes[rid][run.id] = run

    all_plan_ids = {
        node.plan_id for node_map in tree_nodes.values() for node in node_map.values()
    }
    plan_rows = db.execute(
        select(Plan.id, Plan.name, Plan.project_id, Plan.specialty_id).where(
            Plan.id.in_(all_plan_ids)
        )
    ).all()
    plan_by_id: dict[int, tuple[str, Optional[int], Optional[int]]] = {
        int(pid): (name, proj_id, spec_id)
        for pid, name, proj_id, spec_id in plan_rows
    }

    spec_rows = db.execute(
        select(Specialty.id, Specialty.key, Specialty.display_name, Specialty.sort_order)
    ).all()
    spec_key_by_id: dict[int, str] = {}
    extra_spec_meta: dict[str, tuple[str, int]] = {}
    for sid, skey, sdisplay, sorder in spec_rows:
        norm_key = str(skey).strip().lower()
        spec_key_by_id[int(sid)] = norm_key
        extra_spec_meta[norm_key] = (str(sdisplay), int(sorder))

    # B2：按 (root_id, node_specialty_key) 切片，避免跨专项挂载/派生将子节点并入根专项或串混 Build。
    slice_nodes_map: dict[tuple[int, str], list[PlanRun]] = {}
    run_to_slice: dict[int, tuple[int, str]] = {}
    rejected_by_run: dict[int, set[int]] = {}
    used_non_canonical_specs: dict[str, tuple[str, int]] = {}
    has_unassigned_specialty = False

    for rid in owned_root_ids:
        ordered_nodes = sorted(
            tree_nodes[rid].values(),
            key=lambda r: (r.chain_index or 0, r.id),
        )
        for node in ordered_nodes:
            plan_info = plan_by_id.get(node.plan_id)
            fallback_spec_id = plan_info[2] if plan_info is not None else None
            has_frozen, frozen_spec = extract_frozen_specialty_key(node.plan_snapshot)
            if has_frozen:
                resolved_spec = frozen_spec
            else:
                resolved_spec = (
                    spec_key_by_id.get(fallback_spec_id)
                    if fallback_spec_id is not None
                    else None
                )
            if not resolved_spec:
                specialty_key = UNASSIGNED_SPECIALTY_KEY
                has_unassigned_specialty = True
            else:
                specialty_key = resolved_spec
                if specialty_key not in KNOWN_SPECIALTY_KEYS:
                    used_non_canonical_specs[specialty_key] = extra_spec_meta.get(
                        specialty_key,
                        (specialty_key, 9000),
                    )
            slice_key = (rid, specialty_key)
            slice_nodes_map.setdefault(slice_key, []).append(node)
            run_to_slice[node.id] = slice_key
            rejected_ids = _rejected_device_ids_for_run(node)
            if rejected_ids:
                rejected_by_run[node.id] = rejected_ids

    all_tree_run_ids = list(run_to_slice.keys())
    # B3：保留无 plan_run_target_device 的早期真实 Job 兼容，同时严格剔除
    # materialize_serial_rejected_jobs 物化的串号冲突拒绝态 Job（from_target=False 且命中 rejected_by_run）。
    member_stmt = (
        select(
            PlanRunTargetDevice.plan_run_id,
            PlanRunTargetDevice.device_id,
            literal(True).label("from_target"),
        )
        .where(PlanRunTargetDevice.plan_run_id.in_(all_tree_run_ids))
        .union_all(
            select(
                JobInstance.plan_run_id,
                JobInstance.device_id,
                literal(False).label("from_target"),
            ).where(JobInstance.plan_run_id.in_(all_tree_run_ids))
        )
    )
    slice_devices: dict[tuple[int, str], set[int]] = {
        skey: set() for skey in slice_nodes_map
    }
    for run_id, device_id, from_target in db.execute(member_stmt).all():
        rid_int = int(run_id)
        did_int = int(device_id)
        if not from_target and did_int in rejected_by_run.get(rid_int, ()):
            continue
        skey = run_to_slice.get(rid_int)
        if skey is not None:
            slice_devices[skey].add(did_int)

    aggregated_slices: list[_AggregatedTreeSpecialtySlice] = []
    for (rid, specialty_key), nodes in slice_nodes_map.items():
        primary = nodes[0]
        plan_info = plan_by_id.get(primary.plan_id)
        plan_name = plan_info[0] if plan_info is not None else None
        is_generic_plan = (plan_info[1] is None) if plan_info is not None else False
        build_key, display_label, bucket_kind, build_versions = _extract_slice_builds(nodes)
        status = _aggregate_nodes_status(nodes)
        aggregated_slices.append(
            _AggregatedTreeSpecialtySlice(
                root_id=rid,
                primary_run_id=primary.id,
                plan_id=primary.plan_id,
                plan_name=plan_name,
                is_generic_plan=is_generic_plan,
                specialty_key=specialty_key,
                build_key=build_key,
                display_label=display_label,
                bucket_kind=bucket_kind,
                build_versions=build_versions,
                status=status,
                started_at=primary.started_at,
                ended_at=_slice_ended_at(nodes, status),
                node_count=len(nodes),
                device_count=len(slice_devices[(rid, specialty_key)]),
            )
        )

    columns = _canonical_columns(
        used_non_canonical_specs,
        include_unassigned=has_unassigned_specialty,
    )
    col_order = {col.key: idx for idx, col in enumerate(columns)}

    slices_by_build: dict[str, list[_AggregatedTreeSpecialtySlice]] = {}
    for item in aggregated_slices:
        slices_by_build.setdefault(item.build_key, []).append(item)

    all_rows: list[ProjectMatrixBuildRowOut] = []
    for build_key, bucket_slices in slices_by_build.items():
        sample = bucket_slices[0]
        row_builds: set[str] = set()
        for item in bucket_slices:
            row_builds.update(item.build_versions)
        latest_started = max(
            bucket_slices, key=lambda t: (_sort_dt(t.started_at), t.primary_run_id)
        ).started_at

        by_spec: dict[str, list[_AggregatedTreeSpecialtySlice]] = {}
        for item in bucket_slices:
            by_spec.setdefault(item.specialty_key, []).append(item)

        cells: list[ProjectMatrixCellOut] = []
        for skey, spec_slices in sorted(
            by_spec.items(), key=lambda pair: col_order.get(pair[0], 99999)
        ):
            latest_slice = max(
                spec_slices, key=lambda t: (_sort_dt(t.started_at), t.primary_run_id)
            )
            cells.append(
                ProjectMatrixCellOut(
                    specialty_key=skey,
                    status=latest_slice.status,
                    latest_root_run_id=latest_slice.root_id,
                    latest_plan_id=latest_slice.plan_id,
                    latest_plan_name=latest_slice.plan_name,
                    is_generic_plan=latest_slice.is_generic_plan,
                    latest_started_at=latest_slice.started_at,
                    latest_ended_at=latest_slice.ended_at,
                    run_tree_count=len({s.root_id for s in spec_slices}),
                    latest_tree_node_count=latest_slice.node_count,
                    latest_tree_device_count=latest_slice.device_count,
                    build_versions=list(latest_slice.build_versions),
                )
            )

        all_rows.append(
            ProjectMatrixBuildRowOut(
                build_key=build_key,
                display_label=sample.display_label,
                bucket_kind=sample.bucket_kind,
                build_versions=sorted(row_builds),
                latest_started_at=latest_started,
                run_tree_count=len({s.root_id for s in bucket_slices}),
                cells=cells,
            )
        )

    all_rows.sort(
        key=lambda row: (_sort_dt(row.latest_started_at), row.build_key),
        reverse=True,
    )
    total_build_rows = len(all_rows)
    truncated = total_build_rows > limit_builds

    return ProjectCoverageMatrixOut(
        project_key=project.project_key,
        display_name=project.display_name,
        specialties=columns,
        rows=all_rows[:limit_builds],
        total_build_rows=total_build_rows,
        total_root_trees=len(owned_root_ids),
        truncated=truncated,
    )
