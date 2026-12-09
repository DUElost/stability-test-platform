"""B16 W1-U4：单台物理设备近期 PlanRun 历史只读查询服务。

设计约束：
- 仅提供近期历史任务列表（默认 5 条，上限 50 条），不重复实现既有
  ``GET /api/v1/jobs/active-by-device`` 的实时占用视图；
- 主查询以双索引 ``UNION ALL + GROUP BY`` 合并 ``plan_run_target_device``
  （``idx_prtd_device``）与 ``job_instance``（``idx_job_instance_device_plan_run``）：
  既保留 ADR-0026+ 含 ``QUEUED``/``PRECHECK`` 在内的目标快照路径，也无缝覆盖
  早期仅含 ``job_instance`` 的真实历史 Run，同时在 ``LIMIT`` 前排除
  ``run_context.dispatch_rejected_devices`` 标记的串号冲突未执行拒绝态 Job；
- 关联的 ``JobInstance`` / ``Plan`` / ``TestProject`` / ``Specialty`` 全部按命中
  ``<= limit`` 条批量预取，总查询数为 O(1)（零 N+1）。
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from sqlalchemy import func, literal, or_, select, text
from sqlalchemy.orm import Session

from backend.api.schemas.device import DeviceRecentRunOut, DeviceRecentRunsOut
from backend.models.enums import PlanRunChainRole
from backend.models.host import Device
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunTargetDevice
from backend.models.project import Specialty, TestProject
from backend.services.errors import NotFound
from backend.services.plan_run_offline_policy import extract_frozen_specialty_key
from backend.services.plan_run_tree import effective_root_id


def _enum_str(value: object) -> str:
    return value.value if isinstance(value, Enum) else str(value)


def _strip_or_none(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _resolve_device_build_for_run(run: PlanRun, device_id: int) -> Optional[str]:
    ctx = run.run_context if isinstance(run.run_context, dict) else {}
    dev_builds = ctx.get("device_builds")
    dev_key = str(device_id)
    if isinstance(dev_builds, dict) and dev_key in dev_builds:
        return _strip_or_none(dev_builds.get(dev_key))
    return _strip_or_none(run.build_version)


def _resolve_run_project_key(
    run: PlanRun, project_key_by_id: dict[int, str]
) -> Optional[str]:
    if run.project_id is None:
        return None
    resolved = project_key_by_id.get(int(run.project_id))
    if resolved is not None:
        return resolved
    snap = run.plan_snapshot if isinstance(run.plan_snapshot, dict) else {}
    plp = snap.get("project_log_profile")
    if isinstance(plp, dict) and plp.get("project_id") == run.project_id:
        return _strip_or_none(plp.get("project_key"))
    return None


def _device_recent_runs_stmt(device_id: int, *, limit: int):
    target_branch = select(
        PlanRunTargetDevice.plan_run_id.label("plan_run_id"),
        literal(True).label("from_target"),
    ).where(PlanRunTargetDevice.device_id == device_id)
    job_branch = select(
        JobInstance.plan_run_id.label("plan_run_id"),
        literal(False).label("from_target"),
    ).where(JobInstance.device_id == device_id)
    combined = target_branch.union_all(job_branch).subquery("device_run_members")
    members = (
        select(
            combined.c.plan_run_id.label("plan_run_id"),
            func.bool_or(combined.c.from_target).label("has_target"),
        )
        .group_by(combined.c.plan_run_id)
        .subquery("dedup_device_runs")
    )
    not_rejected_device_expr = text(
        "NOT ("
        "plan_run.run_context IS NOT NULL "
        "AND jsonb_typeof(plan_run.run_context->'dispatch_rejected_devices') = 'array' "
        "AND EXISTS ("
        "  SELECT 1 FROM jsonb_array_elements(plan_run.run_context->'dispatch_rejected_devices') AS elem "
        "  WHERE elem->>'id' = :rejected_device_id_str"
        ")"
        ")"
    ).bindparams(rejected_device_id_str=str(device_id))
    return (
        select(PlanRun)
        .join(members, members.c.plan_run_id == PlanRun.id)
        .where(or_(members.c.has_target.is_(True), not_rejected_device_expr))
        .order_by(PlanRun.started_at.desc(), PlanRun.id.desc())
        .limit(limit)
    )


def build_device_recent_runs(
    db: Session,
    device_id: int,
    *,
    limit: int = 5,
) -> DeviceRecentRunsOut:
    """查询单台设备的近期 ``PlanRun`` 列表（按 ``started_at DESC, id DESC``）。"""
    if not 0 < device_id <= 2_147_483_647:
        raise NotFound({"code": "DEVICE_NOT_FOUND", "message": "设备不存在"})
    device = db.get(Device, device_id)
    if device is None:
        raise NotFound({"code": "DEVICE_NOT_FOUND", "message": "设备不存在"})

    runs = db.execute(_device_recent_runs_stmt(device_id, limit=limit)).scalars().all()
    if not runs:
        return DeviceRecentRunsOut(
            device_id=device.id,
            serial=device.serial,
            runs=[],
        )

    run_ids = [run.id for run in runs]
    jobs = (
        db.execute(
            select(JobInstance).where(
                JobInstance.plan_run_id.in_(run_ids),
                JobInstance.device_id == device_id,
            )
        )
        .scalars()
        .all()
    )
    job_by_run_id = {int(job.plan_run_id): job for job in jobs}

    plan_ids = {int(run.plan_id) for run in runs}
    plan_rows = db.execute(
        select(Plan.id, Plan.name, Plan.project_id, Plan.specialty_id).where(
            Plan.id.in_(plan_ids)
        )
    ).all()
    plan_by_id: dict[int, tuple[str, Optional[int], Optional[int]]] = {
        int(pid): (name, proj_id, spec_id)
        for pid, name, proj_id, spec_id in plan_rows
    }

    project_ids = {int(run.project_id) for run in runs if run.project_id is not None}
    project_key_by_id: dict[int, str] = {}
    if project_ids:
        project_rows = db.execute(
            select(TestProject.id, TestProject.project_key).where(
                TestProject.id.in_(project_ids)
            )
        ).all()
        project_key_by_id = {
            int(pid): str(pkey) for pid, pkey in project_rows if pkey
        }

    frozen_specs: dict[int, tuple[bool, Optional[str]]] = {
        run.id: extract_frozen_specialty_key(run.plan_snapshot) for run in runs
    }
    fallback_spec_ids = {
        plan_by_id[int(run.plan_id)][2]
        for run in runs
        if not frozen_specs[run.id][0]
        and int(run.plan_id) in plan_by_id
        and plan_by_id[int(run.plan_id)][2] is not None
    }
    spec_key_by_id: dict[int, str] = {}
    if fallback_spec_ids:
        spec_rows = db.execute(
            select(Specialty.id, Specialty.key).where(
                Specialty.id.in_(fallback_spec_ids)
            )
        ).all()
        spec_key_by_id = {
            int(sid): str(skey).strip().lower() for sid, skey in spec_rows if skey
        }

    items: list[DeviceRecentRunOut] = []
    for run in runs:
        plan_info = plan_by_id.get(int(run.plan_id))
        plan_name = plan_info[0] if plan_info is not None else None
        is_generic_plan = (plan_info[1] is None) if plan_info is not None else False
        fallback_spec_id = plan_info[2] if plan_info is not None else None

        has_frozen_spec, frozen_spec = frozen_specs[run.id]
        if has_frozen_spec:
            specialty_key = frozen_spec
        else:
            specialty_key = (
                spec_key_by_id.get(fallback_spec_id)
                if fallback_spec_id is not None
                else None
            )

        job = job_by_run_id.get(run.id)
        items.append(
            DeviceRecentRunOut(
                plan_run_id=run.id,
                root_plan_run_id=effective_root_id(run),
                parent_plan_run_id=run.parent_plan_run_id,
                chain_role=_enum_str(run.chain_role)
                if run.chain_role is not None
                else PlanRunChainRole.ROOT.value,
                plan_id=run.plan_id,
                plan_name=plan_name,
                is_generic_plan=is_generic_plan,
                project_key=_resolve_run_project_key(run, project_key_by_id),
                specialty_key=specialty_key,
                build_version=_resolve_device_build_for_run(run, device.id),
                run_status=_enum_str(run.status),
                run_type=_enum_str(run.run_type),
                started_at=run.started_at,
                ended_at=run.ended_at,
                job_id=job.id if job is not None else None,
                job_status=_enum_str(job.status) if job is not None else None,
                job_started_at=job.started_at if job is not None else None,
                job_ended_at=job.ended_at if job is not None else None,
            )
        )

    return DeviceRecentRunsOut(
        device_id=device.id,
        serial=device.serial,
        runs=items,
    )
