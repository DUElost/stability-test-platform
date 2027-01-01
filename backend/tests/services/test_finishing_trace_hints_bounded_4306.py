"""#4306: 限制 attach_finishing_trace_hints 预取巡检历史行数（隔离 PostgreSQL 验证）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from backend.agent.contracts.device_return import (
    ONBOARDED,
    freeze_disarm_guard,
    receive_disarm_evidence,
)
from backend.agent.contracts.finishing_guard import (
    FINISHING_KIND_TEARDOWN_DISARM,
    FINISHING_TRIGGER_NATURAL_END,
    wrap_disarm_as_finishing_guard,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import DeviceStatus, HostStatus, JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance, StepTrace
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.plan_run_devices import (
    aggregate_plan_run_finishing,
    attach_finishing_trace_hints,
    build_plan_run_devices,
    build_plan_run_devices_minimap,
)
from backend.services.plan_run_job_detail import build_plan_run_job_detail

_PC_DISARM_VER = str(ONBOARDED["power-cycle"]["disarm_min_version"])
_PC_FINISH_VER = str(ONBOARDED["power-cycle"]["finish_min_version"])
_MINIMAP_EXPECTED_FIELDS = {
    "job_id",
    "device_id",
    "device_serial",
    "host_id",
    "job_exec_status",
    "device_link_status",
    "log_signal_count",
}


def _powercycle_pipeline() -> dict:
    return {
        "lifecycle": {
            "init": [
                {
                    "step_id": "pc_setup",
                    "action": "script:powercycle_setup",
                    "version": "1.0.8",
                    "enabled": True,
                }
            ],
            "patrol": [
                {
                    "step_id": "pc_check",
                    "action": "script:powercycle_check",
                    "version": "1.0.8",
                    "enabled": True,
                }
            ],
            "teardown": [
                {
                    "step_id": "pc_disarm",
                    "action": "script:powercycle_disarm",
                    "version": _PC_DISARM_VER,
                    "enabled": True,
                    "timeout_seconds": 600,
                },
                {
                    "step_id": "pc_finish",
                    "action": "script:powercycle_finish",
                    "version": _PC_FINISH_VER,
                    "enabled": True,
                    "timeout_seconds": 420,
                },
            ],
        }
    }


def _fresh_guard(at: datetime, *, fence: str, agent_inst: str, boot_id: str) -> tuple[dict, dict]:
    t0 = at.timestamp()
    step = {
        "step_id": "pc_disarm",
        "action": "script:powercycle_disarm",
        "version": _PC_DISARM_VER,
        "timeout_seconds": 600,
        "package_sha256": "d" * 64,
    }
    wire = freeze_disarm_guard(
        [step],
        now=t0,
        abort_at=t0,
        fencing_token=fence,
        agent_instance_id=agent_inst,
    )
    wire["boot_id"] = boot_id
    wire = receive_disarm_evidence(
        wire,
        {
            "step_id": "pc_disarm",
            "seq": 1,
            "phase": "execute",
            "progress_seq": 1,
            "script_name": "powercycle_disarm",
            "script_version": _PC_DISARM_VER,
            "package_sha256": "d" * 64,
        },
        now=t0,
        via_coordinator=True,
    )
    return wire, wrap_disarm_as_finishing_guard(wire, trigger=FINISHING_TRIGGER_NATURAL_END)


def _spy_returned_rows(db_session, fn):
    orig_execute = db_session.execute
    returned_row_counts: list[int] = []

    def spy_execute(stmt, *args, **kwargs):
        res = orig_execute(stmt, *args, **kwargs)
        orig_all = res.all

        def spy_all():
            rows = orig_all()
            returned_row_counts.append(len(rows))
            return rows

        res.all = spy_all
        return res

    db_session.execute = spy_execute
    try:
        fn()
    finally:
        db_session.execute = orig_execute
    return returned_row_counts


def _seed_host_plan_run(db_session, base_now: datetime, suffix: str):
    boot_id = f"boot-{suffix}"
    agent_inst = f"agent-{suffix}"
    host = Host(
        id=f"h4306-{suffix}",
        hostname=f"h4306-{suffix}",
        name=f"H4306-{suffix}",
        ip="10.43.0.6",
        ip_address="10.43.0.6",
        status=HostStatus.ONLINE.value,
        boot_id=boot_id,
        last_agent_instance_id=agent_inst,
        last_heartbeat=base_now,
    )
    plan = Plan(name=f"Plan-4306-{suffix}")
    db_session.add_all([host, plan])
    db_session.flush()
    run = PlanRun(
        plan_id=plan.id,
        status=PlanRunStatus.RUNNING.value,
        run_type="MANUAL",
        triggered_by="pytest-4306",
        plan_snapshot={"steps": []},
        run_context={},
    )
    db_session.add(run)
    db_session.flush()
    return host, plan, run, boot_id, agent_inst


def test_4306_patrol_sleep_2000_traces_bounded_to_single_row(db_session):
    """1 个 PATROL_SLEEP Job + 2,000 条 patrol STARTED：返回应用层行数从 2,000 降至 1。"""
    base_now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    suffix = uuid4().hex[:6]
    host, plan, run, _boot, _inst = _seed_host_plan_run(db_session, base_now, suffix)

    dev = Device(
        serial=f"SER4306-{suffix}",
        model="m4306",
        status=DeviceStatus.BUSY.value,
        host_id=host.id,
        adb_state="device",
        adb_connected=True,
    )
    db_session.add(dev)
    db_session.flush()

    job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=dev.id,
        host_id=host.id,
        status=JobStatus.RUNNING.value,
        execution_state="PATROL_SLEEP",
        pipeline_def=_powercycle_pipeline(),
    )
    db_session.add(job)
    db_session.flush()

    db_session.bulk_save_objects([
        StepTrace(
            job_id=job.id,
            step_id="pc_check",
            stage="patrol",
            status="RUNNING",
            event_type="STARTED",
            trace_event_id=f"4306-single-{suffix}-{i}",
            original_ts=base_now + timedelta(seconds=i),
        )
        for i in range(2000)
    ])
    db_session.commit()

    counts = _spy_returned_rows(
        db_session, lambda: attach_finishing_trace_hints(db_session, [job])
    )
    assert counts == [1]
    assert job._finishing_teardown_started is False
    assert job._finishing_footprint_families == set()


def test_4306_fixed_jobs_and_steps_increasing_patrol_history_stays_bounded(db_session):
    """固定 Job 与步骤集合，仅增加重复巡检历史（50 -> 500 -> 2,000），返回行数有界且维持批量查询。"""
    base_now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    suffix = uuid4().hex[:6]
    host, plan, run, _boot, _inst = _seed_host_plan_run(db_session, base_now, suffix)

    jobs: list[JobInstance] = []
    for j_idx in range(3):
        dev = Device(
            serial=f"SER4306-B-{suffix}-{j_idx}",
            model="m4306",
            status=DeviceStatus.BUSY.value,
            host_id=host.id,
            adb_state="device",
            adb_connected=True,
        )
        db_session.add(dev)
        db_session.flush()
        job = JobInstance(
            plan_run_id=run.id,
            plan_id=plan.id,
            device_id=dev.id,
            host_id=host.id,
            status=JobStatus.RUNNING.value,
            execution_state="PATROL_SLEEP",
            pipeline_def=_powercycle_pipeline(),
        )
        db_session.add(job)
        db_session.flush()
        jobs.append(job)
        # 每个 Job 固定 1 条 init STARTED（重复 2 次）与 1 条历史 teardown STARTED
        db_session.add_all([
            StepTrace(
                job_id=job.id,
                step_id="pc_setup",
                stage="init",
                status="RUNNING",
                event_type="STARTED",
                trace_event_id=f"4306-init1-{suffix}-{j_idx}",
                original_ts=base_now - timedelta(hours=3),
            ),
            StepTrace(
                job_id=job.id,
                step_id="pc_setup",
                stage="init",
                status="RUNNING",
                event_type="STARTED",
                trace_event_id=f"4306-init2-{suffix}-{j_idx}",
                original_ts=base_now - timedelta(hours=2),
            ),
            StepTrace(
                job_id=job.id,
                step_id="pc_disarm",
                stage="teardown",
                status="RUNNING",
                event_type="STARTED",
                trace_event_id=f"4306-td-{suffix}-{j_idx}",
                original_ts=base_now - timedelta(hours=1),
            ),
        ])
    db_session.commit()

    observed_rows_by_patrol_count: list[int] = []
    inserted = 0
    for target_total in (50, 500, 2000):
        delta = target_total - inserted
        batch = []
        for j_idx, job in enumerate(jobs):
            for k in range(delta):
                seq = inserted + k
                batch.append(
                    StepTrace(
                        job_id=job.id,
                        step_id="pc_check",
                        stage="patrol",
                        status="RUNNING",
                        event_type="STARTED",
                        trace_event_id=f"4306-patrol-{suffix}-{j_idx}-{seq}",
                        original_ts=base_now + timedelta(seconds=seq),
                    )
                )
        db_session.bulk_save_objects(batch)
        db_session.commit()
        inserted = target_total

        for job in jobs:
            job.__dict__.pop("_finishing_trace_hints_ready", None)
        counts = _spy_returned_rows(
            db_session, lambda: attach_finishing_trace_hints(db_session, jobs)
        )
        assert len(counts) == 1  # 维持单次批量查询
        observed_rows_by_patrol_count.append(counts[0])
        for job in jobs:
            assert job._finishing_teardown_started is False
            assert job._finishing_footprint_families == {"power-cycle"}

    # 3 个 Job * (init/teardown/patrol 各 1 条 + 1 条去重 init_step) = 12 行，与巡检历史量无关
    assert observed_rows_by_patrol_count == [12, 12, 12]


def test_4306_same_timestamp_tie_break_by_trace_id(db_session):
    """同时间戳按 trace ID 判序：teardown 与 patrol 同秒时以更大 id 为当前阶段。"""
    base_now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    suffix = uuid4().hex[:6]
    host, plan, run, _boot, _inst = _seed_host_plan_run(db_session, base_now, suffix)

    jobs: list[JobInstance] = []
    for idx in range(2):
        dev = Device(
            serial=f"SER4306-TIE-{suffix}-{idx}",
            model="m4306",
            status=DeviceStatus.BUSY.value,
            host_id=host.id,
            adb_state="device",
            adb_connected=True,
        )
        db_session.add(dev)
        db_session.flush()
        job = JobInstance(
            plan_run_id=run.id,
            plan_id=plan.id,
            device_id=dev.id,
            host_id=host.id,
            status=JobStatus.RUNNING.value,
            execution_state="EXECUTING_STEP",
            pipeline_def=_powercycle_pipeline(),
        )
        db_session.add(job)
        db_session.flush()
        jobs.append(job)

    # Job 0: teardown 先插（id 较小），patrol 同时间戳后插（id 较大）-> teardown_started=False
    db_session.add(
        StepTrace(
            job_id=jobs[0].id,
            step_id="pc_disarm",
            stage="teardown",
            status="RUNNING",
            event_type="STARTED",
            trace_event_id=f"4306-tie-0-td-{suffix}",
            original_ts=base_now,
        )
    )
    db_session.flush()
    db_session.add(
        StepTrace(
            job_id=jobs[0].id,
            step_id="pc_check",
            stage="patrol",
            status="RUNNING",
            event_type="STARTED",
            trace_event_id=f"4306-tie-0-patrol-{suffix}",
            original_ts=base_now,
        )
    )

    # Job 1: patrol 先插（id 较小），teardown 同时间戳后插（id 较大）-> teardown_started=True
    db_session.add(
        StepTrace(
            job_id=jobs[1].id,
            step_id="pc_check",
            stage="patrol",
            status="RUNNING",
            event_type="STARTED",
            trace_event_id=f"4306-tie-1-patrol-{suffix}",
            original_ts=base_now,
        )
    )
    db_session.flush()
    db_session.add(
        StepTrace(
            job_id=jobs[1].id,
            step_id="pc_disarm",
            stage="teardown",
            status="RUNNING",
            event_type="STARTED",
            trace_event_id=f"4306-tie-1-td-{suffix}",
            original_ts=base_now,
        )
    )
    db_session.commit()

    attach_finishing_trace_hints(db_session, jobs)
    assert jobs[0]._finishing_teardown_started is False
    assert jobs[1]._finishing_teardown_started is True


def test_4306_pg_historical_teardown_vs_real_teardown_list_pagination_and_minimap(db_session):
    """隔离 PG 验证：历史 teardown 后恢复 patrol vs patrol 后进入真实 teardown，核对分页列表与 Minimap。"""
    base_now = datetime.now(timezone.utc)
    suffix = uuid4().hex[:6]
    host, plan, run, boot_id, agent_inst = _seed_host_plan_run(db_session, base_now, suffix)

    # 构造 3 台设备：
    # - job_patrol_sleep: 历史 teardown 后恢复 patrol（PATROL_SLEEP + 2,000 条 patrol）
    # - job_patrol_exec: 历史 teardown 后恢复 patrol（EXECUTING_STEP + 200 条 patrol）
    # - job_real_teardown: 200 条 patrol 后进入真实 teardown（EXECUTING_STEP + teardown STARTED）
    specs = [
        ("PATROL_SLEEP", False),
        ("EXECUTING_STEP", False),
        ("EXECUTING_STEP", True),
    ]
    jobs: list[JobInstance] = []
    traces: list[StepTrace] = []
    for idx, (exec_state, enter_real_teardown) in enumerate(specs):
        dev = Device(
            serial=f"SER4306-E2E-{suffix}-{idx:02d}",
            model="m4306",
            status=DeviceStatus.BUSY.value,
            host_id=host.id,
            adb_state="device",
            adb_connected=True,
        )
        db_session.add(dev)
        db_session.flush()
        fence = f"{dev.id}:1"
        wire, fin_guard = _fresh_guard(base_now, fence=fence, agent_inst=agent_inst, boot_id=boot_id)
        job = JobInstance(
            plan_run_id=run.id,
            plan_id=plan.id,
            device_id=dev.id,
            host_id=host.id,
            status=JobStatus.RUNNING.value,
            execution_state=exec_state,
            last_patrol_heartbeat_at=base_now - timedelta(seconds=10),
            last_execution_heartbeat_at=base_now - timedelta(seconds=5),
            started_at=base_now - timedelta(days=2),
            disarm_guard=wire,
            finishing_guard=fin_guard,
            pipeline_def=_powercycle_pipeline(),
        )
        db_session.add(job)
        db_session.flush()
        db_session.add(
            DeviceLease(
                device_id=dev.id,
                host_id=host.id,
                job_id=job.id,
                status=LeaseStatus.ACTIVE.value,
                lease_type=LeaseType.JOB.value,
                lease_generation=1,
                fencing_token=fence,
                agent_instance_id=agent_inst,
                acquired_at=base_now - timedelta(days=2),
                renewed_at=base_now - timedelta(seconds=5),
                expires_at=base_now + timedelta(minutes=15),
            )
        )
        jobs.append(job)

        traces.append(
            StepTrace(
                job_id=job.id,
                step_id="pc_setup",
                stage="init",
                status="RUNNING",
                event_type="STARTED",
                trace_event_id=f"4306-e2e-init-{suffix}-{idx}",
                original_ts=base_now - timedelta(days=2),
            )
        )
        traces.append(
            StepTrace(
                job_id=job.id,
                step_id="pc_disarm",
                stage="teardown",
                status="RUNNING",
                event_type="STARTED",
                trace_event_id=f"4306-e2e-oldtd-{suffix}-{idx}",
                original_ts=base_now - timedelta(days=1),
            )
        )
        patrol_n = 2000 if idx == 0 else 200
        for p in range(patrol_n):
            traces.append(
                StepTrace(
                    job_id=job.id,
                    step_id="pc_check",
                    stage="patrol",
                    status="RUNNING",
                    event_type="STARTED",
                    trace_event_id=f"4306-e2e-p-{suffix}-{idx}-{p}",
                    original_ts=base_now - timedelta(hours=2) + timedelta(seconds=p),
                )
            )
        if enter_real_teardown:
            traces.append(
                StepTrace(
                    job_id=job.id,
                    step_id="pc_finish",
                    stage="teardown",
                    status="RUNNING",
                    event_type="STARTED",
                    trace_event_id=f"4306-e2e-newtd-{suffix}-{idx}",
                    original_ts=base_now - timedelta(seconds=1),
                )
            )
    db_session.bulk_save_objects(traces)
    db_session.commit()

    # 1) 聚合投影（1 台 finishing + 2 台 running -> ui_status="running", finishing_job_count=1）
    agg = aggregate_plan_run_finishing(jobs, now=base_now, db=db_session, run_context=run.run_context)
    assert agg["finishing_job_count"] == 1
    assert agg["ui_status"] == "running"
    assert agg["finishing_deadline_at"] is not None

    # 2) Minimap（7 字段不变 + 状态分布一致）
    minimap = build_plan_run_devices_minimap(db_session, run.id, now=base_now)
    assert minimap.facets.by_status.get("finishing", 0) == 1
    assert minimap.facets.by_status.get("running", 0) == 2
    by_job_mini = {d.job_id: d for d in minimap.devices}
    for d in minimap.devices:
        assert set(d.model_dump().keys()) == _MINIMAP_EXPECTED_FIELDS
    assert by_job_mini[jobs[0].id].job_exec_status == "running"
    assert by_job_mini[jobs[1].id].job_exec_status == "running"
    assert by_job_mini[jobs[2].id].job_exec_status == "finishing"

    # 3) 设备列表分页（skip/limit 翻页核对全集等价）
    page1 = build_plan_run_devices(db_session, run.id, skip=0, limit=2)
    page2 = build_plan_run_devices(db_session, run.id, skip=2, limit=2)
    assert page1.total == 3
    assert page1.by_status.get("finishing", 0) == 1
    assert page1.by_status.get("running", 0) == 2
    assert len(page1.devices) == 2
    assert len(page2.devices) == 1

    all_items = {item.job_id: item for item in (*page1.devices, *page2.devices)}
    assert set(all_items.keys()) == {j.id for j in jobs}
    assert all_items[jobs[0].id].ui_status == "running"
    assert all_items[jobs[0].id].finishing_kind is None
    assert all_items[jobs[1].id].ui_status == "running"
    assert all_items[jobs[1].id].finishing_kind is None
    assert all_items[jobs[2].id].ui_status == "finishing"
    assert all_items[jobs[2].id].finishing_kind == FINISHING_KIND_TEARDOWN_DISARM
    assert all_items[jobs[2].id].finishing_deadline_at is not None

    # 4) 单 Job 详情与列表一致
    detail_patrol = build_plan_run_job_detail(db_session, run.id, jobs[0].id, now=base_now)
    detail_teardown = build_plan_run_job_detail(db_session, run.id, jobs[2].id, now=base_now)
    assert detail_patrol.ui_status == "running"
    assert detail_patrol.finishing_kind is None
    assert detail_teardown.ui_status == "finishing"
    assert detail_teardown.finishing_kind == FINISHING_KIND_TEARDOWN_DISARM


_EXPECTED_EMPTY_AGG = {
    "ui_status": None,
    "finishing_kind_counts": None,
    "finishing_deadline_at": None,
    "finishing_job_count": 0,
    "other_active_count": 0,
}


def _capture_sql(engine):
    from sqlalchemy import event

    statements: list[str] = []
    params: list = []

    def _on_exec(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        params.append(parameters)

    class _Ctx:
        def __enter__(self):
            event.listen(engine, "before_cursor_execute", _on_exec)
            return statements, params

        def __exit__(self, *exc):
            event.remove(engine, "before_cursor_execute", _on_exec)
            return False

    return _Ctx()


def _flatten_params(value) -> list:
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(_flatten_params(item))
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out.extend(_flatten_params(item))
        return out
    return [value]


def test_4745_aggregate_all_terminal_jobs_zero_db_queries(engine, db_session):
    """全终态 Job 列表（或空列表）传入 aggregate_plan_run_finishing 时 0 次 DB 查询。"""
    from sqlalchemy import select

    base_now = datetime.now(timezone.utc)
    suffix = uuid4().hex[:6]
    host, plan, run, _boot, _inst = _seed_host_plan_run(db_session, base_now, suffix)
    run.status = PlanRunStatus.SUCCESS.value

    jobs = []
    traces = []
    for idx, st in enumerate(
        (JobStatus.COMPLETED.value, JobStatus.FAILED.value, JobStatus.ABORTED.value)
    ):
        dev = Device(
            serial=f"SER4745-T-{suffix}-{idx}",
            model="m4745",
            status=DeviceStatus.OFFLINE.value,
            host_id=host.id,
        )
        db_session.add(dev)
        db_session.flush()
        job = JobInstance(
            plan_run_id=run.id,
            plan_id=plan.id,
            device_id=dev.id,
            host_id=host.id,
            status=st,
            execution_state="EXECUTING_STEP",
            pipeline_def=_powercycle_pipeline(),
        )
        db_session.add(job)
        db_session.flush()
        jobs.append(job)
        traces.append(StepTrace(
            job_id=job.id,
            step_id="pc_disarm",
            stage="teardown",
            status="COMPLETED",
            event_type="STARTED",
            trace_event_id=f"4745-td-{suffix}-{idx}",
            original_ts=base_now - timedelta(seconds=10),
        ))
    db_session.add_all(traces)
    db_session.commit()
    db_session.expunge_all()

    fresh_jobs = list(
        db_session.execute(
            select(JobInstance).where(JobInstance.id.in_([j.id for j in jobs]))
        ).scalars().all()
    )
    assert all("_finishing_trace_hints_ready" not in j.__dict__ for j in fresh_jobs)

    run_context = {
        "abort_requested": {
            "at": base_now.isoformat(),
            "requested_job_ids": [j.id for j in fresh_jobs],
        }
    }
    with _capture_sql(engine) as (statements, _params):
        agg = aggregate_plan_run_finishing(
            fresh_jobs, now=base_now, db=db_session, run_context=run_context,
        )
        agg_empty = aggregate_plan_run_finishing(
            [], now=base_now, db=db_session, run_context=run_context,
        )

    assert statements == [], f"全终态聚合不应产生任何 SQL，实际执行: {statements}"
    assert agg == _EXPECTED_EMPTY_AGG
    assert agg_empty == _EXPECTED_EMPTY_AGG
    assert set(agg.keys()) == set(_EXPECTED_EMPTY_AGG.keys())
    assert all("_finishing_trace_hints_ready" not in j.__dict__ for j in fresh_jobs)


def test_4745_aggregate_mixed_jobs_queries_only_active_hosts_and_jobs(engine, db_session):
    """混合 Job 列表只按 active_jobs 查 Host 与 StepTrace，终态 Job 的 host/trace 不被查询。"""
    from sqlalchemy import select

    base_now = datetime.now(timezone.utc)
    suffix = uuid4().hex[:6]
    host_t, plan, run, _boot, _inst = _seed_host_plan_run(db_session, base_now, suffix)
    host_a = Host(
        id=f"h4745-act-{suffix}",
        hostname=f"h4745-act-{suffix}",
        name=f"H4745-ACT-{suffix}",
        ip="10.74.0.2",
        ip_address="10.74.0.2",
        status=HostStatus.ONLINE.value,
        last_heartbeat=base_now,
    )
    dev_t = Device(
        serial=f"SER4745-CT-{suffix}", model="m4745", status=DeviceStatus.ONLINE.value, host_id=host_t.id,
    )
    dev_a = Device(
        serial=f"SER4745-CA-{suffix}", model="m4745", status=DeviceStatus.BUSY.value, host_id=host_a.id,
    )
    db_session.add_all([host_a, dev_t, dev_a])
    db_session.flush()
    term_job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=dev_t.id,
        host_id=host_t.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def=_powercycle_pipeline(),
    )
    active_job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=dev_a.id,
        host_id=host_a.id,
        status=JobStatus.RUNNING.value,
        execution_state="PATROL_SLEEP",
        pipeline_def=_powercycle_pipeline(),
    )
    db_session.add_all([term_job, active_job])
    db_session.flush()
    db_session.add_all([
        StepTrace(
            job_id=term_job.id, step_id="pc_disarm", stage="teardown", status="COMPLETED",
            event_type="STARTED", trace_event_id=f"4745-mt-t-{suffix}",
            original_ts=base_now - timedelta(seconds=5),
        ),
        StepTrace(
            job_id=active_job.id, step_id="pc_setup", stage="init", status="RUNNING",
            event_type="STARTED", trace_event_id=f"4745-mt-a-{suffix}",
            original_ts=base_now - timedelta(seconds=30),
        ),
    ])
    db_session.commit()
    db_session.expunge_all()

    fresh_jobs = list(
        db_session.execute(
            select(JobInstance).where(JobInstance.id.in_([term_job.id, active_job.id]))
        ).scalars().all()
    )
    with _capture_sql(engine) as (statements, params):
        agg = aggregate_plan_run_finishing(
            fresh_jobs, now=base_now, db=db_session, run_context=run.run_context,
        )

    host_sqls = [
        i for i, s in enumerate(statements)
        if " from host" in " ".join(s.lower().split())
    ]
    trace_sqls = [s for s in statements if "step_trace" in s.lower()]
    assert len(host_sqls) == 1, statements
    assert len(trace_sqls) == 1, statements
    flat_host_params = _flatten_params(params[host_sqls[0]])
    assert host_a.id in flat_host_params
    assert host_t.id not in flat_host_params
    assert agg["other_active_count"] == 1
    assert agg["finishing_job_count"] == 0
    assert agg["ui_status"] == "running"
