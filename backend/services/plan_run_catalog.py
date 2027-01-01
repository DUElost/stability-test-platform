"""PlanRun catalog slice (#1520 God-module): 列表 / 详情 / jobs 的只读装配层.

Covers ``GET /plan-runs``、``GET /plan-runs/{id}``、``GET /plan-runs/{id}/jobs``
三条只读端点的装配逻辑：DTO 装配（``plan_run_out`` 族）、list/count/stats 共享
过滤器与分页聚合。routes 只留 Query 声明与 ``ok(build_*)`` 薄壳；
``plan_run_out`` 等私有名仍从路由模块 re-export（既有测试从路由导入）。

时间格式化统一走 ``plan_run_read_common``（``iso``/``aware``），不再留局部副本。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from backend.services.errors import NotFound
from backend.services.plan_parameter_projection import project_snapshot
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session, defer, joinedload

from backend.api.schemas.plan_run import (
    JobInstanceOut,
    PlanRunDetailOut,
    PlanRunListPageOut,
    PlanRunListStatsOut,
    StepTraceOut,
)
from backend.core.job_timeout_config import (
    PRECHECK_ACTIVE_STALE_SECONDS,
    PRECHECK_QUEUE_STALE_SECONDS,
)
from backend.models.enums import TERMINAL_JOB_STATUSES, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance, StepTrace
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.project import TestProject
from backend.services.partition_scope import run_capabilities
from backend.services.plan_run_devices import (
    aggregate_plan_run_finishing,
    attach_finishing_trace_hints,
)
from backend.services.plan_run_read_common import (
    aware as _aware,
    iso as _iso,
    resolve_plan_name,
)
from backend.services.specialty_result_projection import resolve_plan_run_specialty_key

PLAN_RUN_UI_STATUS_FINISHING = "finishing"


class PlanRunListQueryError(Exception):
    """列表查询参数校验错误（路由薄壳转为 HTTPException，遵守 C2）。"""

    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def _validate_status_filters(statuses: Optional[list]) -> None:
    """B3：非法 status（如 PENDING）必须 422；允许投影哨兵 finishing。"""
    if not statuses:
        return
    invalid: list[str] = []
    for item in statuses:
        raw = str(getattr(item, "value", item) or "").strip()
        if not raw:
            continue
        if raw.lower() == PLAN_RUN_UI_STATUS_FINISHING:
            continue
        try:
            PlanRunStatus(raw)
        except ValueError:
            invalid.append(raw)
    if invalid:
        raise PlanRunListQueryError(
            422,
            {
                "code": "INVALID_STATUS_FILTER",
                "message": f"Unsupported status filter value(s): {invalid}",
                "invalid": invalid,
            },
        )


def _project_run_context(pr: PlanRun) -> Optional[dict]:
    if not isinstance(pr.run_context, dict):
        return pr.run_context
    # #4745：浅拷贝顶层与 dispatch_state 即可隔离本函数的全部写入（pop outbox / 写派生字段），
    # 避免 deepcopy 复制大体积 run_context（含随后即被丢弃的 v2_dispatch_outbox）。
    context = dict(pr.run_context)
    # H1 纵深防御（#4683）：永不向外部读面透出 V2 内部派发缓冲。
    context.pop("v2_dispatch_outbox", None)
    state = context.get("dispatch_state")
    if not isinstance(state, dict):
        return context
    state = dict(state)
    context["dispatch_state"] = state

    status = str(state.get("status") or "")
    anchor_raw = (
        state.get("started_at")
        if status == "running"
        else state.get("enqueued_at")
    )
    timeout_seconds = (
        PRECHECK_ACTIVE_STALE_SECONDS
        if status == "running"
        else PRECHECK_QUEUE_STALE_SECONDS
    )
    if status in {"queued", "running"} and anchor_raw:
        try:
            anchor = datetime.fromisoformat(
                str(anchor_raw).replace("Z", "+00:00")
            )
            deadline = _aware(anchor) + timedelta(seconds=timeout_seconds)
            state["deadline_at"] = deadline.isoformat()
            state["stale"] = datetime.now(timezone.utc) >= deadline
        except (TypeError, ValueError):
            state["deadline_at"] = None
            state["stale"] = False
    else:
        state["stale"] = False
    summary = pr.result_summary if isinstance(pr.result_summary, dict) else {}
    state["retryable"] = (
        pr.status == PlanRunStatus.FAILED.value
        and bool(summary.get("precheck_failed") or summary.get("dispatch_failed"))
    )
    return context


def _plan_run_capabilities(pr: PlanRun) -> dict:
    summary = pr.result_summary if isinstance(pr.result_summary, dict) else {}
    terminal = pr.status in {
        PlanRunStatus.SUCCESS.value,
        PlanRunStatus.PARTIAL_SUCCESS.value,
        PlanRunStatus.FAILED.value,
    }
    return {
        "abort": pr.status in (
            PlanRunStatus.RUNNING.value,
            # ADR-0026: QUEUED/PRECHECK abort → straight FAILED (no jobs)
            PlanRunStatus.QUEUED.value,
            PlanRunStatus.PRECHECK.value,
        ),
        "retry_dispatch": (
            pr.status == PlanRunStatus.FAILED.value
            and bool(
                summary.get("precheck_failed")
                or summary.get("dispatch_failed")
            )
        ),
        "final_archive": terminal,
    }


def _plan_run_out(
    pr: PlanRun,
    jobs: list[JobInstanceOut] | None = None,
    plan_name: str | None = None,
    device_count: int | None = None,
    parameter_projection: Any | None = None,
    *,
    specialty_key: str | None = None,
    ui_status: str | None = None,
    finishing_kind_counts: dict | None = None,
    finishing_deadline_at: str | None = None,
    include_plan_snapshot: bool = True,
) -> PlanRunDetailOut:
    return PlanRunDetailOut(
        id=pr.id,
        plan_id=pr.plan_id,
        status=pr.status,
        run_type=pr.run_type,
        triggered_by=pr.triggered_by,
        started_at=_iso(pr.started_at) or "",
        ended_at=_iso(pr.ended_at),
        result_summary=pr.result_summary,
        run_context=_project_run_context(pr),
        plan_snapshot=pr.plan_snapshot if include_plan_snapshot else None,
        parent_plan_run_id=pr.parent_plan_run_id,
        root_plan_run_id=pr.root_plan_run_id,
        chain_index=pr.chain_index or 0,
        next_plan_triggered=bool(pr.next_plan_triggered),
        plan_name=plan_name,
        project_key=pr.project.project_key if pr.project else None,
        specialty_key=specialty_key,
        capabilities=_plan_run_capabilities(pr),
        jobs=jobs or [],
        # Distinct devices, not JobInstance row count (#747). List and detail
        # share this fallback so multi-job-per-device runs do not inflate.
        device_count=(
            device_count
            if device_count is not None
            else len({j.device_id for j in (jobs or [])})
        ),
        queue_reason=pr.queue_reason,
        enqueued_at=_iso(pr.enqueued_at),
        next_admission_at=_iso(pr.next_admission_at),
        priority=pr.priority or 0,
        parameter_projection=parameter_projection,
        ui_status=ui_status,
        finishing_kind_counts=finishing_kind_counts,
        finishing_deadline_at=finishing_deadline_at,
    )


def _split_status_filters(
    statuses: Optional[list],
) -> tuple[list[PlanRunStatus], bool]:
    """拆分持久化 PlanRunStatus 与投影哨兵 ``finishing``（ADR-0065 D1.15）。"""
    persisted: list[PlanRunStatus] = []
    want_finishing = False
    for item in statuses or []:
        if isinstance(item, PlanRunStatus):
            persisted.append(item)
            continue
        raw = str(getattr(item, "value", item) or "").strip()
        if not raw:
            continue
        if raw.lower() == PLAN_RUN_UI_STATUS_FINISHING:
            want_finishing = True
            continue
        try:
            persisted.append(PlanRunStatus(raw))
        except ValueError:
            # 未知值交给上层 422；此处忽略以保持 list 装配纯函数。
            continue
    return persisted, want_finishing


def _plan_run_is_finishing_projection(
    db: Session,
    pr: PlanRun,
    *,
    now: datetime,
    jobs: list[JobInstance] | None = None,
) -> tuple[bool, dict[str, Any]]:
    job_rows = jobs
    if job_rows is None:
        job_rows = list(
            db.execute(
                select(JobInstance).where(JobInstance.plan_run_id == pr.id)
            ).scalars().all()
        )
    agg = aggregate_plan_run_finishing(
        job_rows, now=now, db=db, run_context=pr.run_context,
    )
    return agg.get("ui_status") == PLAN_RUN_UI_STATUS_FINISHING, agg


def _batch_finishing_aggregates(
    db: Session,
    runs: list[PlanRun],
    *,
    now: datetime,
) -> dict[int, dict[str, Any]]:
    """批量预取非终态 Job / Host / StepTrace 后逐 Run 聚合 finishing（#4745）。

    一次性查出全部候选 Run 的非终态 JobInstance，统一预取 Host 与
    attach_finishing_trace_hints，消除逐 Run 查 Host / step_trace 的 N+1。
    """
    if not runs:
        return {}
    run_ids = [r.id for r in runs]
    job_rows = list(
        db.execute(
            select(JobInstance).where(
                JobInstance.plan_run_id.in_(run_ids),
                JobInstance.status.notin_(TERMINAL_JOB_STATUSES),
            )
        ).scalars().all()
    )
    jobs_by_run: dict[int, list[JobInstance]] = {r.id: [] for r in runs}
    for job in job_rows:
        if job.plan_run_id is not None:
            jobs_by_run.setdefault(int(job.plan_run_id), []).append(job)
    hosts_by_id: dict[str, Host] = {}
    host_ids = {j.host_id for j in job_rows if j.host_id}
    if host_ids:
        for host in db.execute(
            select(Host).where(Host.id.in_(host_ids))
        ).scalars().all():
            hosts_by_id[host.id] = host
    attach_finishing_trace_hints(db, job_rows)
    return {
        r.id: aggregate_plan_run_finishing(
            jobs_by_run.get(r.id, []),
            now=now,
            db=db,
            run_context=r.run_context,
            hosts_by_id=hosts_by_id,
        )
        for r in runs
    }


def _step_out(t: StepTrace) -> StepTraceOut:
    return StepTraceOut(
        id=t.id, job_id=t.job_id, step_id=t.step_id, stage=t.stage,
        event_type=t.event_type, status=t.status, output=t.output,
        error_message=t.error_message, exit_code=t.exit_code,
        metadata=t.step_metadata,
        original_ts=_iso(t.original_ts) or "",
        created_at=_iso(t.created_at) or "",
    )


def _job_out(job: JobInstance, traces: list, device_serial: str | None = None) -> JobInstanceOut:
    return JobInstanceOut(
        id=job.id, plan_run_id=job.plan_run_id, plan_id=job.plan_id,
        device_id=job.device_id, device_serial=device_serial,
        host_id=job.host_id, status=job.status,
        status_reason=job.status_reason,
        execution_state=job.execution_state,
        last_execution_heartbeat_at=_iso(job.last_execution_heartbeat_at),
        last_progress_at=_iso(job.last_progress_at),
        started_at=_iso(job.started_at),
        ended_at=_iso(job.ended_at),
        created_at=_iso(job.created_at),
        disarm_results=getattr(job, "disarm_results", None),
        step_traces=[_step_out(t) for t in traces],
    )


def _apply_plan_run_list_filters(
    stmt,
    *,
    plan_id: Optional[int],
    statuses: Optional[list[PlanRunStatus]],
    project_key: Optional[str],
    q: Optional[str],
    run_type: Optional[str] = None,
    started_after: Optional[datetime] = None,
    db: Session,
    join_plan_for_search: bool = False,
):
    """共享 list / count / stats 的过滤条件。project_key 未知 → 404。"""
    if plan_id is not None:
        stmt = stmt.where(PlanRun.plan_id == plan_id)
    if statuses:
        values = [s.value for s in statuses]
        if len(values) == 1:
            stmt = stmt.where(PlanRun.status == values[0])
        else:
            stmt = stmt.where(PlanRun.status.in_(values))
    if run_type:
        stmt = stmt.where(PlanRun.run_type == run_type)
    if started_after is not None:
        stmt = stmt.where(PlanRun.started_at >= started_after)
    if project_key is not None:
        if db.query(TestProject).filter(TestProject.project_key == project_key).first() is None:
            raise NotFound("project not found")
        stmt = stmt.join(TestProject, PlanRun.project_id == TestProject.id).where(
            TestProject.project_key == project_key
        )
    needle = (q or "").strip()
    if needle:
        pattern = f"%{needle}%"
        clauses = [
            PlanRun.triggered_by.ilike(pattern),
            cast(PlanRun.id, String).ilike(pattern),
        ]
        if join_plan_for_search:
            stmt = stmt.join(Plan, PlanRun.plan_id == Plan.id)
        clauses.append(Plan.name.ilike(pattern))
        stmt = stmt.where(or_(*clauses))
    return stmt


def build_plan_run_list_page(
    db: Session,
    *,
    skip: int,
    limit: int,
    plan_id: Optional[int],
    statuses: Optional[list],
    project_key: Optional[str],
    q: Optional[str],
    run_type: Optional[str] = None,
    started_after: Optional[datetime] = None,
) -> PlanRunListPageOut:
    _validate_status_filters(statuses)
    needle = (q or "").strip()
    need_plan_join = bool(needle)
    persisted_statuses, want_finishing = _split_status_filters(statuses)
    # finishing 投影只落在持久化 RUNNING 上（D1.16 stats 仍按 RUNNING 计）。
    filter_statuses = persisted_statuses
    if want_finishing and not persisted_statuses:
        filter_statuses = [PlanRunStatus.RUNNING]
    elif want_finishing and PlanRunStatus.RUNNING not in persisted_statuses:
        filter_statuses = list(persisted_statuses) + [PlanRunStatus.RUNNING]

    base = select(PlanRun).options(joinedload(PlanRun.project), defer(PlanRun.plan_snapshot))
    base = _apply_plan_run_list_filters(
        base,
        plan_id=plan_id,
        statuses=filter_statuses or None,
        project_key=project_key,
        q=q,
        run_type=run_type,
        started_after=started_after,
        db=db,
        join_plan_for_search=need_plan_join,
    )
    base = base.order_by(PlanRun.started_at.desc())

    stats_stmt = select(PlanRun.status, func.count()).group_by(PlanRun.status)
    stats_stmt = _apply_plan_run_list_filters(
        stats_stmt,
        plan_id=plan_id,
        statuses=None,
        project_key=project_key,
        q=None,
        db=db,
        join_plan_for_search=False,
    )
    by_status = {row[0]: int(row[1]) for row in db.execute(stats_stmt).all()}
    stats = PlanRunListStatsOut(
        total=sum(by_status.values()),
        running=by_status.get(PlanRunStatus.RUNNING.value, 0),
        failed=by_status.get(PlanRunStatus.FAILED.value, 0),
    )

    now = datetime.now(timezone.utc)
    if want_finishing:
        # 投影筛选需按 Job 级谓词精确求值，保证 total 与 items 同口径（D1.15）。
        # B3：与持久化 status 多选时按并集保留（不得丢普通 RUNNING / FAILED）。
        candidates = db.execute(base).scalars().unique().all()
        # 仅对持久化 RUNNING 候选做 finishing 查库与投影（#4745 R1）；
        # 非 RUNNING 候选直接取空投影 {}（is_finishing=False、ui_status=None），
        # 仅由下方持久化状态多选并集保留逻辑决定是否入选。
        running_candidates = [
            pr for pr in candidates if pr.status == PlanRunStatus.RUNNING.value
        ]
        agg_by_id = _batch_finishing_aggregates(db, running_candidates, now=now)
        matched: list[tuple[PlanRun, dict[str, Any]]] = []
        persisted_values = {s.value for s in persisted_statuses}
        for pr in candidates:
            agg = agg_by_id.get(pr.id) or {}
            is_finishing = agg.get("ui_status") == PLAN_RUN_UI_STATUS_FINISHING
            keep = bool(want_finishing and is_finishing)
            if persisted_values and pr.status in persisted_values:
                keep = True
            if not keep:
                continue
            matched.append((pr, agg))
        total = len(matched)
        page = matched[skip: skip + limit]
        runs = [pr for pr, _agg in page]
        finishing_by_id = {pr.id: agg for pr, agg in page}
    else:
        count_stmt = select(func.count()).select_from(PlanRun)
        count_stmt = _apply_plan_run_list_filters(
            count_stmt,
            plan_id=plan_id,
            statuses=filter_statuses or None,
            project_key=project_key,
            q=q,
            run_type=run_type,
            started_after=started_after,
            db=db,
            join_plan_for_search=need_plan_join,
        )
        total = int(db.execute(count_stmt).scalar_one())
        runs = db.execute(base.offset(skip).limit(limit)).scalars().unique().all()
        # 仅非终态（持久化 RUNNING）Run 加载非终态 Job 并投影 finishing（#4745）；
        # 终态历史 Run 不查 JobInstance 详情、Host 与 step_trace。
        finishing_by_id: dict[int, dict[str, Any]] = {}
        running_runs = [r for r in runs if r.status == PlanRunStatus.RUNNING.value]
        if running_runs:
            finishing_by_id = _batch_finishing_aggregates(db, running_runs, now=now)

    plan_ids = {r.plan_id for r in runs}
    plan_names: dict[int, str] = {}
    if plan_ids:
        plan_rows = db.execute(
            select(Plan.id, Plan.name).where(Plan.id.in_(plan_ids))
        ).all()
        plan_names = {row.id: row.name for row in plan_rows}
    run_ids = [r.id for r in runs]
    device_counts: dict[int, int] = {}
    if run_ids:
        # Align with watcher-summary / UI「设备」列: distinct device_id (#747).
        count_rows = db.execute(
            select(
                JobInstance.plan_run_id,
                func.count(func.distinct(JobInstance.device_id)),
            )
            .where(JobInstance.plan_run_id.in_(run_ids))
            .group_by(JobInstance.plan_run_id)
        ).all()
        device_counts = {int(rid): int(cnt) for rid, cnt in count_rows}
    items = []
    for r in runs:
        agg = finishing_by_id.get(r.id) or {}
        items.append(
            _plan_run_out(
                r,
                plan_name=plan_names.get(r.plan_id),
                device_count=device_counts.get(r.id, 0),
                include_plan_snapshot=False,
                ui_status=agg.get("ui_status"),
                finishing_kind_counts=agg.get("finishing_kind_counts"),
                finishing_deadline_at=agg.get("finishing_deadline_at"),
            )
        )
    return (
        PlanRunListPageOut(
            items=items,
            total=total,
            skip=skip,
            limit=limit,
            stats=stats,
        )
    )




def build_plan_run_detail(
    db: Session, run_id: int, *, include_jobs: bool = True
) -> PlanRunDetailOut:
    """PlanRun 详情。

    #2623（opt-out 先行）：`include_jobs=False` 时**不查也不序列化**内嵌 jobs——
    实测 510 job 的 run 里 jobs 占响应 98.9%（193,866 B / 196,041 B），而仓内前端
    与工具侧**零消费方**（`PlanRun` 类型未声明该字段；`tools/site_config/agents.py`
    已写明「Job 明细必须走专用端点」）。默认仍填充：仓外未知调用方不受影响——
    「默认不填充」属对外契约变更，另由 ADR 裁决。
    """
    pr = db.get(PlanRun, run_id)
    if pr is None:
        raise NotFound("plan run not found")
    jobs = []
    device_count = None
    if include_jobs:
        jobs = db.execute(
            select(JobInstance).where(JobInstance.plan_run_id == run_id)
        ).scalars().all()
    else:
        # #2623：jobs 不取，但 `device_count` 是 detail 的既有字段、原本由 jobs 派生
        # （`_plan_run_out` 的 distinct devices 语义，见其注释）——这里用一条**聚合**
        # 查询保住它，否则 opt-out 会让该字段静默变 0（测试里「其余字段逐一不变」
        # 的断言正是抓这个）。取 distinct device_id 而不是 count(distinct)：后者不
        # 计 NULL，而集合语义把 NULL 也算一个值。
        device_count = len(db.execute(
            select(JobInstance.device_id)
            .where(JobInstance.plan_run_id == run_id)
            .distinct()
        ).all())
    # #2623：plan_name 的解析提进 `resolve_plan_name`，与 summary 共用同一口径
    projection = project_snapshot(
        pr.plan_snapshot,
        pr.run_context,
        plan_id=pr.plan_id,
        plan_run_id=pr.id,
        read_at=pr.started_at,
    )
    if include_jobs:
        job_rows_for_finishing = jobs
    else:
        job_rows_for_finishing = list(
            db.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            ).scalars().all()
        )
    _is_f, finishing_agg = _plan_run_is_finishing_projection(
        db, pr, now=datetime.now(timezone.utc), jobs=job_rows_for_finishing,
    )
    detail = _plan_run_out(
        pr,
        jobs=[_job_out(j, []) for j in jobs],
        plan_name=resolve_plan_name(db, pr),
        device_count=device_count,
        parameter_projection=projection,
        specialty_key=resolve_plan_run_specialty_key(db, pr),
        ui_status=finishing_agg.get("ui_status"),
        finishing_kind_counts=finishing_agg.get("finishing_kind_counts"),
        finishing_deadline_at=finishing_agg.get("finishing_deadline_at"),
    )
    # B8 G7 / D16：能力目录按分区模式给出可用操作（extract 只在有「现行」分区时
    # 可用）。只加在详情，列表不做逐行分区查询。
    capabilities = dict(detail.capabilities or {})
    capabilities.update(run_capabilities(db, pr.id))
    detail.capabilities = capabilities
    return detail




def build_plan_run_jobs(db: Session, run_id: int) -> list[JobInstanceOut]:
    jobs = db.execute(
        select(JobInstance).where(JobInstance.plan_run_id == run_id)
    ).scalars().all()
    if not jobs:
        return ([])

    device_ids = list({j.device_id for j in jobs})
    devices: dict[int, str] = {}
    if device_ids:
        rows = db.execute(
            select(Device.id, Device.serial).where(Device.id.in_(device_ids))
        ).all()
        devices = {r.id: r.serial for r in rows}

    job_ids = [j.id for j in jobs]
    all_traces = db.execute(
        select(StepTrace)
        .where(StepTrace.job_id.in_(job_ids))
        .order_by(StepTrace.original_ts)
    ).scalars().all()
    traces_by_job: dict[int, list] = {}
    for t in all_traces:
        traces_by_job.setdefault(t.job_id, []).append(t)

    return ([
        _job_out(j, traces_by_job.get(j.id, []), devices.get(j.device_id))
        for j in jobs
    ])



