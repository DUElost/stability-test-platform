"""B16 W1-U4：项目 ``Build × 专项`` 覆盖矩阵只读聚合服务。

按冻结 ``PlanRun.project_id`` 与根任务树（``effective_root_id``，ADR-0070）聚合：
- 自动纳入通用方案（``Plan.project_id IS NULL``）在派发时冻结到目标项目的 Run
  （ADR-0067 v1.1 ``device_derived`` / 众数）；
- 同一根树下的 ``catchup`` / ``append`` / ``manual_attach`` / ``sequence`` / ``fallback``
  子节点归并为一棵根任务树，避免把单次专项补跑重复计作多次独立覆盖；
- 混 Build（多版本并存）与未上报 Build 显式落入 ``__mixed__`` / ``__unknown__`` 桶，
  不静默丢弃也不伪造单一版本号；
- 全程 O(1) 批量查询（无逐行/逐树 N+1）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, Optional

from sqlalchemy import or_, select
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
class _AggregatedRootTree:
    root_id: int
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


def _extract_tree_builds(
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


def _enum_str(value: object) -> str:
    return value.value if isinstance(value, Enum) else str(value)


def _aggregate_tree_status(nodes: list[PlanRun]) -> str:
    statuses = {_enum_str(run.status) for run in nodes}
    for active in _ACTIVE_STATUS_PRIORITY:
        if active in statuses:
            return active
    if statuses == {PlanRunStatus.SUCCESS.value}:
        return PlanRunStatus.SUCCESS.value
    if statuses == {PlanRunStatus.FAILED.value}:
        return PlanRunStatus.FAILED.value
    return PlanRunStatus.PARTIAL_SUCCESS.value


def _tree_ended_at(nodes: list[PlanRun], status: str) -> Optional[datetime]:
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
    """构建指定项目的 ``Build × 专项`` 覆盖矩阵（只读，按冻结归因与根树聚合）。"""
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
        runs_by_id[child.id] = child

    owned_root_set = set(owned_root_ids)
    tree_nodes: dict[int, dict[int, PlanRun]] = {
        rid: {rid: runs_by_id[rid]} for rid in owned_root_ids
    }
    for run in runs_by_id.values():
        rid = effective_root_id(run)
        if rid in owned_root_set:
            tree_nodes[rid][run.id] = run

    root_plan_ids = {runs_by_id[rid].plan_id for rid in owned_root_ids}
    plan_rows = db.execute(
        select(Plan.id, Plan.name, Plan.project_id, Plan.specialty_id).where(
            Plan.id.in_(root_plan_ids)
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

    all_tree_run_ids = [
        run_id for node_map in tree_nodes.values() for run_id in node_map
    ]
    run_to_root: dict[int, int] = {
        run_id: rid
        for rid, node_map in tree_nodes.items()
        for run_id in node_map
    }
    member_stmt = (
        select(PlanRunTargetDevice.plan_run_id, PlanRunTargetDevice.device_id)
        .where(PlanRunTargetDevice.plan_run_id.in_(all_tree_run_ids))
        .union(
            select(JobInstance.plan_run_id, JobInstance.device_id).where(
                JobInstance.plan_run_id.in_(all_tree_run_ids)
            )
        )
    )
    tree_devices: dict[int, set[int]] = {rid: set() for rid in owned_root_ids}
    for run_id, device_id in db.execute(member_stmt).all():
        rid = run_to_root.get(int(run_id))
        if rid is not None:
            tree_devices[rid].add(int(device_id))

    aggregated_trees: list[_AggregatedRootTree] = []
    used_non_canonical_specs: dict[str, tuple[str, int]] = {}
    canonical_key_set = KNOWN_SPECIALTY_KEYS
    has_unassigned_specialty = False

    for rid in owned_root_ids:
        root_run = runs_by_id[rid]
        nodes = sorted(
            tree_nodes[rid].values(),
            key=lambda r: (r.chain_index or 0, r.id),
        )
        plan_info = plan_by_id.get(root_run.plan_id)
        plan_name = plan_info[0] if plan_info is not None else None
        is_generic_plan = (plan_info[1] is None) if plan_info is not None else False
        fallback_spec_id = plan_info[2] if plan_info is not None else None

        has_frozen, frozen_spec = extract_frozen_specialty_key(root_run.plan_snapshot)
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
            if specialty_key not in canonical_key_set:
                used_non_canonical_specs[specialty_key] = extra_spec_meta.get(
                    specialty_key,
                    (specialty_key, 9000),
                )

        build_key, display_label, bucket_kind, build_versions = _extract_tree_builds(nodes)
        status = _aggregate_tree_status(nodes)
        aggregated_trees.append(
            _AggregatedRootTree(
                root_id=root_run.id,
                plan_id=root_run.plan_id,
                plan_name=plan_name,
                is_generic_plan=is_generic_plan,
                specialty_key=specialty_key,
                build_key=build_key,
                display_label=display_label,
                bucket_kind=bucket_kind,
                build_versions=build_versions,
                status=status,
                started_at=root_run.started_at,
                ended_at=_tree_ended_at(nodes, status),
                node_count=len(nodes),
                device_count=len(tree_devices[rid]),
            )
        )

    columns = _canonical_columns(
        used_non_canonical_specs,
        include_unassigned=has_unassigned_specialty,
    )
    col_order = {col.key: idx for idx, col in enumerate(columns)}

    trees_by_build: dict[str, list[_AggregatedRootTree]] = {}
    for tree in aggregated_trees:
        trees_by_build.setdefault(tree.build_key, []).append(tree)

    all_rows: list[ProjectMatrixBuildRowOut] = []
    for build_key, bucket_trees in trees_by_build.items():
        sample = bucket_trees[0]
        row_builds: set[str] = set()
        for tree in bucket_trees:
            row_builds.update(tree.build_versions)
        latest_started = max(bucket_trees, key=lambda t: (_sort_dt(t.started_at), t.root_id)).started_at

        by_spec: dict[str, list[_AggregatedRootTree]] = {}
        for tree in bucket_trees:
            by_spec.setdefault(tree.specialty_key, []).append(tree)

        cells: list[ProjectMatrixCellOut] = []
        for skey, spec_trees in sorted(
            by_spec.items(), key=lambda pair: col_order.get(pair[0], 99999)
        ):
            latest_tree = max(
                spec_trees, key=lambda t: (_sort_dt(t.started_at), t.root_id)
            )
            cells.append(
                ProjectMatrixCellOut(
                    specialty_key=skey,
                    status=latest_tree.status,
                    latest_root_run_id=latest_tree.root_id,
                    latest_plan_id=latest_tree.plan_id,
                    latest_plan_name=latest_tree.plan_name,
                    is_generic_plan=latest_tree.is_generic_plan,
                    latest_started_at=latest_tree.started_at,
                    latest_ended_at=latest_tree.ended_at,
                    run_tree_count=len(spec_trees),
                    latest_tree_node_count=latest_tree.node_count,
                    latest_tree_device_count=latest_tree.device_count,
                    build_versions=list(latest_tree.build_versions),
                )
            )

        all_rows.append(
            ProjectMatrixBuildRowOut(
                build_key=build_key,
                display_label=sample.display_label,
                bucket_kind=sample.bucket_kind,
                build_versions=sorted(row_builds),
                latest_started_at=latest_started,
                run_tree_count=len(bucket_trees),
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
        total_root_trees=len(aggregated_trees),
        truncated=truncated,
    )
