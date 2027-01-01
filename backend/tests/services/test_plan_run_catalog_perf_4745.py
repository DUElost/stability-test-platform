"""#4745：plan_run_catalog 列表去 200×N+1 与大字段/深拷贝内存瘦身（隔离 PostgreSQL SQL 计数验证）。"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from backend.agent.contracts.device_return import (
    ONBOARDED,
    freeze_disarm_guard,
    receive_disarm_evidence,
)
from backend.agent.contracts.finishing_guard import (
    FINISHING_KIND_ATOMIC_COMMIT,
    FINISHING_KIND_TEARDOWN_DISARM,
    FINISHING_TRIGGER_NATURAL_END,
    wrap_disarm_as_finishing_guard,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import (
    DeviceStatus,
    HostStatus,
    JobStatus,
    LeaseStatus,
    LeaseType,
    PlanRunStatus,
)
from backend.models.host import Device, Host
from backend.models.job import JobInstance, StepTrace
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.plan_run_catalog import (
    _project_run_context,
    build_plan_run_detail,
    build_plan_run_list_page,
)
from backend.services.plan_run_devices import aggregate_plan_run_finishing

_PC_DISARM_VER = str(ONBOARDED["power-cycle"]["disarm_min_version"])
_PC_FINISH_VER = str(ONBOARDED["power-cycle"]["finish_min_version"])


class _SqlCounter:
    """经 sqlalchemy.event 在测试 engine 上监听 before_cursor_execute 统计真实 SQL。"""

    def __init__(self, engine):
        self.engine = engine
        self.statements: list[str] = []
        self.parameters: list = []

    def __enter__(self):
        def _on_exec(conn, cursor, statement, parameters, context, executemany):
            self.statements.append(statement)
            self.parameters.append(parameters)

        self._listener = _on_exec
        event.listen(self.engine, "before_cursor_execute", self._listener)
        return self

    def __exit__(self, *exc_info):
        event.remove(self.engine, "before_cursor_execute", self._listener)
        return False


def _norm(sql: str) -> str:
    return " ".join(sql.lower().split())


def _host_from_count(counter: _SqlCounter) -> int:
    """Host 实体加载查询数（主表 FROM host；不含 guard_owner_valid 的 device_lease JOIN host）。"""
    return sum(
        1 for s in counter.statements
        if re.search(r"\bfrom\s+host\b", _norm(s))
    )


def _step_trace_count(counter: _SqlCounter) -> int:
    return sum(1 for s in counter.statements if "step_trace" in _norm(s))


def _job_detail_sqls(counter: _SqlCounter) -> list[str]:
    """排除 COUNT(DISTINCT device_id) 聚合后的 JobInstance 行加载 SQL。"""
    out = []
    for s in counter.statements:
        n = _norm(s)
        if "from job_instance" in n and "count(" not in n:
            out.append(s)
    return out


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
    t0 = at.timestamp() - 30.0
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
        now=t0 + 20.0,
        via_coordinator=True,
    )
    return wire, wrap_disarm_as_finishing_guard(wire, trigger=FINISHING_TRIGGER_NATURAL_END)


def _large_snapshot(plan_id: int, tag: str) -> dict:
    return {
        "plan_id": plan_id,
        "marker": tag,
        "steps": [
            {
                "step_id": f"step-{tag}-{i}",
                "action": "script:dummy_step",
                "params": {"blob": "x" * 512, "idx": i},
            }
            for i in range(60)
        ],
    }


def _big_run_context(now: datetime, tag: str) -> dict:
    return {
        "execution_engine": "v2",
        "note": tag,
        "v2_dispatch_outbox": [
            {"command_id": f"cmd-{tag}-{i}", "blob": "y" * 1024} for i in range(20)
        ],
        "dispatch_state": {
            "status": "queued",
            "enqueued_at": now.isoformat(),
        },
    }


def _seed_host(db_session, suffix: str, idx: int, now: datetime, *, boot_id: str, agent_inst: str) -> Host:
    host = Host(
        id=f"h4745-{suffix}-{idx}",
        hostname=f"h4745-{suffix}-{idx}",
        name=f"H4745-{suffix}-{idx}",
        ip=f"10.175.{idx}.{int(suffix[:2], 16) % 250 + 1}",
        ip_address=f"10.175.{idx}.{int(suffix[:2], 16) % 250 + 1}",
        status=HostStatus.ONLINE.value,
        boot_id=boot_id,
        last_agent_instance_id=agent_inst,
        last_heartbeat=now,
    )
    db_session.add(host)
    db_session.flush()
    return host


def _seed_run(db_session, plan: Plan, status: str, started_at: datetime, *, snapshot: dict, run_context: dict | None) -> PlanRun:
    run = PlanRun(
        plan_id=plan.id,
        status=status,
        run_type="MANUAL",
        triggered_by="pytest-4745",
        plan_snapshot=snapshot,
        run_context=run_context,
        started_at=started_at,
    )
    db_session.add(run)
    db_session.flush()
    return run


def _seed_job(
    db_session,
    run: PlanRun,
    *,
    device: Device,
    host_id: str,
    status: str,
    execution_state: str | None = None,
    pipeline_def: dict | None = None,
    disarm_guard: dict | None = None,
    finishing_guard: dict | None = None,
    last_execution_heartbeat_at: datetime | None = None,
    last_patrol_heartbeat_at: datetime | None = None,
) -> JobInstance:
    job = JobInstance(
        plan_run_id=run.id,
        plan_id=run.plan_id,
        device_id=device.id,
        host_id=host_id,
        status=status,
        execution_state=execution_state,
        pipeline_def=pipeline_def if pipeline_def is not None else _powercycle_pipeline(),
        disarm_guard=disarm_guard,
        finishing_guard=finishing_guard,
        last_execution_heartbeat_at=last_execution_heartbeat_at,
        last_patrol_heartbeat_at=last_patrol_heartbeat_at,
    )
    db_session.add(job)
    db_session.flush()
    return job


def _seed_device(db_session, serial: str, host_id: str, status: str = DeviceStatus.BUSY.value) -> Device:
    dev = Device(serial=serial, model="m4745", host_id=host_id, status=status, tags=[])
    db_session.add(dev)
    db_session.flush()
    return dev


def _seed_trace(db_session, job_id: int, step_id: str, stage: str, ts: datetime, tag: str) -> StepTrace:
    tr = StepTrace(
        job_id=job_id,
        step_id=step_id,
        stage=stage,
        status="RUNNING",
        event_type="STARTED",
        trace_event_id=f"4745-{tag}-{uuid4().hex[:12]}",
        original_ts=ts,
    )
    db_session.add(tr)
    return tr


def test_terminal_list_page_zero_n1_and_deferred_plan_snapshot(
    engine, db_session, client, auth_headers,
):
    """25 个终态 Run（含大 plan_snapshot / StepTrace / run_context）列表页 0 N+1、不拉 plan_snapshot。"""
    base_now = datetime.now(timezone.utc)
    suffix = uuid4().hex[:6]
    boot_id, agent_inst = f"boot-{suffix}", f"agent-{suffix}"
    host = _seed_host(db_session, suffix, 0, base_now, boot_id=boot_id, agent_inst=agent_inst)
    plan = Plan(name=f"Plan-4745-term-{suffix}")
    db_session.add(plan)
    db_session.flush()

    statuses = [
        PlanRunStatus.SUCCESS.value,
        PlanRunStatus.FAILED.value,
        PlanRunStatus.PARTIAL_SUCCESS.value,
    ]
    expected_snapshots: dict[int, dict] = {}
    expected_device_counts: dict[int, int] = {}
    expected_job_counts: dict[int, int] = {}

    for i in range(25):
        run_status = statuses[i % len(statuses)]
        snapshot = _large_snapshot(plan.id, f"{suffix}-{i}")
        ctx = _big_run_context(base_now, f"{suffix}-{i}")
        run = _seed_run(
            db_session, plan, run_status, base_now - timedelta(minutes=i),
            snapshot=snapshot, run_context=ctx,
        )
        job_statuses = [
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.ABORTED.value,
        ]
        # 第 0 个 Run 额外放 1 台重复型号不同 device_id 的 COMPLETED，覆盖 device_count 口径
        n_jobs = 4 if i == 0 else 3
        devs = [
            _seed_device(db_session, f"SER4745-T-{suffix}-{i}-{k}", host.id, DeviceStatus.OFFLINE.value)
            for k in range(n_jobs)
        ]
        for k, st in enumerate(job_statuses * 2):
            if k >= n_jobs:
                break
            job = _seed_job(
                db_session, run, device=devs[k], host_id=host.id, status=st,
                execution_state="EXECUTING_STEP",
            )
            _seed_trace(db_session, job.id, "pc_disarm", "teardown", base_now - timedelta(seconds=60), f"{suffix}-t-{i}-{k}")
            _seed_trace(db_session, job.id, "pc_check", "patrol", base_now - timedelta(seconds=120), f"{suffix}-p-{i}-{k}")
        expected_snapshots[run.id] = snapshot
        expected_device_counts[run.id] = n_jobs
        expected_job_counts[run.id] = n_jobs

    db_session.commit()
    db_session.expunge_all()

    with _SqlCounter(engine) as counter:
        page = build_plan_run_list_page(
            db_session,
            skip=0,
            limit=200,
            plan_id=plan.id,
            statuses=None,
            project_key=None,
            q=None,
        )

    assert page.total == 25 and len(page.items) == 25
    assert page.stats.total == 25
    assert len(counter.statements) <= 10, counter.statements
    assert _job_detail_sqls(counter) == [], counter.statements
    assert _host_from_count(counter) == 0, counter.statements
    assert _step_trace_count(counter) == 0, counter.statements
    # 列表查询与整个装配过程都不应拉取 plan_snapshot（含 deferred 懒加载）
    assert all("plan_snapshot" not in _norm(s) for s in counter.statements), counter.statements
    plan_run_selects = [s for s in counter.statements if "from plan_run" in _norm(s) and "count(" not in _norm(s)]
    assert len(plan_run_selects) == 1

    by_id = {item.id: item for item in page.items}
    assert set(by_id.keys()) == set(expected_snapshots.keys())
    for item in page.items:
        assert item.plan_snapshot is None
        assert item.device_count == expected_device_counts[item.id]
        assert item.ui_status is None
        assert item.finishing_kind_counts is None
        assert item.finishing_deadline_at is None
        assert "v2_dispatch_outbox" not in (item.run_context or {})

    # 页大小不变性：limit=5 与 limit=200 执行的 SQL 条数完全一致（常数级）
    db_session.expunge_all()
    with _SqlCounter(engine) as counter_small:
        page_small = build_plan_run_list_page(
            db_session,
            skip=0,
            limit=5,
            plan_id=plan.id,
            statuses=None,
            project_key=None,
            q=None,
        )
    assert len(page_small.items) == 5
    assert len(counter_small.statements) == len(counter.statements)

    # 详情接口仍完整返回 plan_snapshot 与 jobs
    target_id = sorted(expected_snapshots.keys())[0]
    db_session.expunge_all()
    detail = build_plan_run_detail(db_session, target_id)
    assert detail.plan_snapshot == expected_snapshots[target_id]
    assert detail.device_count == expected_device_counts[target_id]
    assert len(detail.jobs) == expected_job_counts[target_id]

    # API 层契约核对：响应模型不破坏（键仍在），列表值为 null、详情完整
    resp = client.get("/api/v1/plan-runs", params={"plan_id": plan.id, "limit": 200}, headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    assert body["total"] == 25
    assert all("plan_snapshot" in it and it["plan_snapshot"] is None for it in body["items"])
    dresp = client.get(f"/api/v1/plan-runs/{target_id}", headers=auth_headers)
    assert dresp.status_code == 200, dresp.text
    assert dresp.json()["data"]["plan_snapshot"] == expected_snapshots[target_id]


def test_mixed_running_and_terminal_list_page_batch_prefetch_and_projection(engine, db_session):
    """5 RUNNING + 15 终态 Run：投影与逐 Run 旧口径完全一致，Host/StepTrace 查询 ≤ 1。"""
    base_now = datetime.now(timezone.utc)
    suffix = uuid4().hex[:6]
    boot_id, agent_inst = f"boot-{suffix}", f"agent-{suffix}"
    host0 = _seed_host(db_session, suffix, 0, base_now, boot_id=boot_id, agent_inst=agent_inst)
    host1 = _seed_host(db_session, suffix, 1, base_now, boot_id=f"{boot_id}-1", agent_inst=f"{agent_inst}-1")
    plan = Plan(name=f"Plan-4745-mix-{suffix}")
    db_session.add(plan)
    db_session.flush()

    running_runs: list[PlanRun] = []
    expected_device_counts: dict[int, int] = {}
    serial_seq = 0

    def _next_dev(hid: str) -> Device:
        nonlocal serial_seq
        serial_seq += 1
        return _seed_device(db_session, f"SER4745-M-{suffix}-{serial_seq}", hid)

    # run 0：2 台真实收尾中 Job（EXECUTING_STEP + 最新 teardown STARTED + 有效 lease/guard）+ 1 台 COMPLETED
    run0 = _seed_run(
        db_session, plan, PlanRunStatus.RUNNING.value, base_now,
        snapshot=_large_snapshot(plan.id, f"{suffix}-r0"), run_context=_big_run_context(base_now, "r0"),
    )
    running_runs.append(run0)
    run0_jobs = []
    for j in range(2):
        fence = f"{j + 1}:1"
        wire, fin_guard = _fresh_guard(
            base_now, fence=fence, agent_inst=agent_inst, boot_id=boot_id,
        )
        dev = _next_dev(host0.id)
        job = _seed_job(
            db_session, run0, device=dev, host_id=host0.id, status=JobStatus.RUNNING.value,
            execution_state="EXECUTING_STEP",
            last_patrol_heartbeat_at=base_now - timedelta(seconds=10),
            last_execution_heartbeat_at=base_now - timedelta(seconds=5),
            disarm_guard=wire, finishing_guard=fin_guard,
        )
        db_session.add(DeviceLease(
            device_id=dev.id,
            host_id=host0.id,
            job_id=job.id,
            status=LeaseStatus.ACTIVE.value,
            lease_type=LeaseType.JOB.value,
            lease_generation=1,
            fencing_token=fence,
            agent_instance_id=agent_inst,
            acquired_at=base_now - timedelta(days=1),
            renewed_at=base_now - timedelta(seconds=5),
            expires_at=base_now + timedelta(minutes=15),
        ))
        _seed_trace(db_session, job.id, "pc_setup", "init", base_now - timedelta(hours=3), f"i0-{j}")
        _seed_trace(db_session, job.id, "pc_check", "patrol", base_now - timedelta(hours=2), f"p0-{j}")
        _seed_trace(db_session, job.id, "pc_disarm", "teardown", base_now - timedelta(hours=1), f"td0-{j}")
        _seed_trace(db_session, job.id, "pc_finish", "teardown", base_now - timedelta(seconds=1), f"ntd0-{j}")
        run0_jobs.append(job)
    term_dev0 = _next_dev(host0.id)
    _seed_job(
        db_session, run0, device=term_dev0, host_id=host0.id, status=JobStatus.COMPLETED.value,
    )
    expected_device_counts[run0.id] = 3

    # runs 1..4：普通 RUNNING / PENDING Job（非 finishing）+ 终态 Job
    for i in range(1, 5):
        r = _seed_run(
            db_session, plan, PlanRunStatus.RUNNING.value, base_now - timedelta(minutes=i),
            snapshot=_large_snapshot(plan.id, f"{suffix}-r{i}"), run_context={},
        )
        running_runs.append(r)
        devs = [_next_dev(host1.id) for _ in range(4)]
        j1 = _seed_job(
            db_session, r, device=devs[0], host_id=host1.id, status=JobStatus.RUNNING.value,
            execution_state="PATROL_SLEEP", last_patrol_heartbeat_at=base_now,
        )
        j2 = _seed_job(
            db_session, r, device=devs[1], host_id=host1.id,
            status=JobStatus.PENDING.value if i % 2 == 0 else JobStatus.RUNNING.value,
            execution_state="PATROL_SLEEP", last_patrol_heartbeat_at=base_now,
        )
        _seed_job(db_session, r, device=devs[2], host_id=host1.id, status=JobStatus.COMPLETED.value)
        _seed_job(db_session, r, device=devs[3], host_id=host1.id, status=JobStatus.FAILED.value)
        _seed_trace(db_session, j1.id, "pc_check", "patrol", base_now - timedelta(seconds=30), f"mr{i}-1")
        _seed_trace(db_session, j2.id, "pc_setup", "init", base_now - timedelta(seconds=60), f"mr{i}-2")
        expected_device_counts[r.id] = 4

    # 15 个终态历史 Run（只含终态 Job + 大量历史 trace）
    term_statuses = [
        PlanRunStatus.SUCCESS.value,
        PlanRunStatus.PARTIAL_SUCCESS.value,
        PlanRunStatus.FAILED.value,
    ]
    terminal_ids: set[int] = set()
    for i in range(15):
        r = _seed_run(
            db_session, plan, term_statuses[i % 3], base_now - timedelta(minutes=10 + i),
            snapshot=_large_snapshot(plan.id, f"{suffix}-t{i}"),
            run_context=_big_run_context(base_now, f"t{i}"),
        )
        terminal_ids.add(r.id)
        for k, st in enumerate((
            JobStatus.COMPLETED.value, JobStatus.FAILED.value, JobStatus.ABORTED.value,
        )):
            dev = _next_dev(host0.id)
            job = _seed_job(
                db_session, r, device=dev, host_id=host0.id, status=st, execution_state="EXECUTING_STEP",
            )
            _seed_trace(db_session, job.id, "pc_disarm", "teardown", base_now - timedelta(hours=5), f"tt-{i}-{k}")
            _seed_trace(db_session, job.id, "pc_check", "patrol", base_now - timedelta(hours=6), f"tp-{i}-{k}")
        expected_device_counts[r.id] = 3

    db_session.commit()

    # 旧语义 Oracle：对每个 RUNNING Run 用全量 Job 单独调用 aggregate_plan_run_finishing
    # （终态 Job 在旧聚合里本来就不计入投影，因此 RUNNING Run 的新旧口径应逐字段相等）。
    expected_proj: dict[int, dict] = {}
    all_runs = list(db_session.execute(select(PlanRun).where(PlanRun.plan_id == plan.id)).scalars().all())
    for pr in all_runs:
        if pr.status != PlanRunStatus.RUNNING.value:
            expected_proj[pr.id] = {
                "ui_status": None,
                "finishing_kind_counts": None,
                "finishing_deadline_at": None,
            }
            continue
        all_jobs = list(
            db_session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == pr.id)
            ).scalars().all()
        )
        agg = aggregate_plan_run_finishing(
            all_jobs, now=base_now, db=db_session, run_context=pr.run_context,
        )
        expected_proj[pr.id] = {
            "ui_status": agg["ui_status"],
            "finishing_kind_counts": agg["finishing_kind_counts"],
            "finishing_deadline_at": agg["finishing_deadline_at"],
        }

    # 清空 identity map 与 Job 上的 _finishing_trace_hints_ready 缓存，保证走真实 SQL 预取
    db_session.expunge_all()

    with _SqlCounter(engine) as counter:
        page = build_plan_run_list_page(
            db_session,
            skip=0,
            limit=200,
            plan_id=plan.id,
            statuses=None,
            project_key=None,
            q=None,
        )

    assert page.total == 20 and len(page.items) == 20
    items_by_id = {it.id: it for it in page.items}
    for item in page.items:
        exp = expected_proj[item.id]
        assert item.ui_status == exp["ui_status"], (item.id, item.ui_status, exp)
        assert item.finishing_kind_counts == exp["finishing_kind_counts"]
        assert item.finishing_deadline_at == exp["finishing_deadline_at"]
        assert item.device_count == expected_device_counts[item.id]
        assert item.plan_snapshot is None
        assert "v2_dispatch_outbox" not in (item.run_context or {})

    # 具体语义锚点（防 Oracle 与新实现同源偏移）
    run0_item = items_by_id[run0.id]
    assert run0_item.ui_status == "finishing"
    assert run0_item.finishing_kind_counts == {
        FINISHING_KIND_TEARDOWN_DISARM: 2,
        FINISHING_KIND_ATOMIC_COMMIT: 0,
    }
    assert run0_item.finishing_deadline_at is not None
    for r in running_runs[1:]:
        it = items_by_id[r.id]
        assert it.ui_status == "running"
        assert it.finishing_kind_counts is None
        assert it.finishing_deadline_at is None
    for tid in terminal_ids:
        assert items_by_id[tid].ui_status is None

    # N+1 消除硬判据
    assert _host_from_count(counter) <= 1, counter.statements
    assert _step_trace_count(counter) <= 1, counter.statements
    assert _host_from_count(counter) == 1
    assert _step_trace_count(counter) == 1
    job_sqls = _job_detail_sqls(counter)
    assert len(job_sqls) == 1, job_sqls
    assert "not in" in _norm(job_sqls[0]) or "!= any" in _norm(job_sqls[0])
    job_sql_params = _flatten_params(counter.parameters[counter.statements.index(job_sqls[0])])
    assert not (set(terminal_ids) & set(job_sql_params))
    assert set(expected_device_counts.keys()) - terminal_ids <= set(job_sql_params)
    assert all("plan_snapshot" not in _norm(s) for s in counter.statements)

    # want_finishing=True 分支同样批量预取
    db_session.expunge_all()
    with _SqlCounter(engine) as fin_counter:
        fin_page = build_plan_run_list_page(
            db_session,
            skip=0,
            limit=200,
            plan_id=plan.id,
            statuses=["finishing"],
            project_key=None,
            q=None,
        )
    assert fin_page.total == 1
    assert [it.id for it in fin_page.items] == [run0.id]
    assert fin_page.items[0].ui_status == "finishing"
    assert fin_page.items[0].finishing_kind_counts == run0_item.finishing_kind_counts
    assert fin_page.items[0].finishing_deadline_at == run0_item.finishing_deadline_at
    assert fin_page.items[0].plan_snapshot is None
    assert _host_from_count(fin_counter) <= 1, fin_counter.statements
    assert _step_trace_count(fin_counter) <= 1, fin_counter.statements
    assert all("plan_snapshot" not in _norm(s) for s in fin_counter.statements)

    # want_finishing=True 与持久化状态多选并集（D1.15 / B3）：finishing 或 SUCCESS
    db_session.expunge_all()
    union_page = build_plan_run_list_page(
        db_session,
        skip=0,
        limit=200,
        plan_id=plan.id,
        statuses=["finishing", PlanRunStatus.SUCCESS],
        project_key=None,
        q=None,
    )
    success_ids = {
        it.id for it in page.items if it.status == PlanRunStatus.SUCCESS.value
    }
    assert union_page.total == len(success_ids) + 1
    assert {it.id for it in union_page.items} == (success_ids | {run0.id})
    for it in union_page.items:
        assert it.plan_snapshot is None
        assert it.ui_status == expected_proj[it.id]["ui_status"]

    # 显式 finishing + RUNNING + SUCCESS 三值并集正向断言（R1）：
    # RUNNING 成员正常投影，非 RUNNING 的 SUCCESS 成员仅由持久化并集保留且 ui_status=None。
    union3 = build_plan_run_list_page(
        db_session,
        skip=0,
        limit=200,
        plan_id=plan.id,
        statuses=['finishing', PlanRunStatus.RUNNING, PlanRunStatus.SUCCESS],
        project_key=None,
        q=None,
    )
    expected_union3_ids = {r.id for r in running_runs} | success_ids
    assert union3.total == len(union3.items) == len(expected_union3_ids)
    assert {it.id for it in union3.items} == expected_union3_ids
    for it in union3.items:
        assert it.ui_status == expected_proj[it.id]['ui_status']
        assert it.finishing_kind_counts == expected_proj[it.id]['finishing_kind_counts']
        assert it.finishing_deadline_at == expected_proj[it.id]['finishing_deadline_at']
        if it.status == PlanRunStatus.SUCCESS.value:
            assert it.ui_status is None
            assert it.finishing_kind_counts is None
            assert it.finishing_deadline_at is None
        assert it.plan_snapshot is None


@pytest.mark.parametrize("residual_unknown", [False, True], ids=["pure-terminal", "residual-unknown"])
def test_want_finishing_union_all_terminal_runs_zero_queries_and_none_ui_status(
    engine, db_session, residual_unknown,
):
    # 200 条 FAILED/SUCCESS 终态候选走 finishing+FAILED+SUCCESS 并集时零详情查询且 ui_status=None。
    base_now = datetime.now(timezone.utc)
    suffix = uuid4().hex[:6]
    host = _seed_host(
        db_session, suffix, 0, base_now,
        boot_id=f'boot-{suffix}', agent_inst=f'agent-{suffix}',
    )
    plan = Plan(name=f'Plan-4745-union-{suffix}')
    db_session.add(plan)
    db_session.flush()

    for i in range(200):
        st = PlanRunStatus.FAILED.value if i % 2 else PlanRunStatus.SUCCESS.value
        run = _seed_run(
            db_session, plan, st, base_now - timedelta(seconds=i),
            snapshot=_large_snapshot(plan.id, f'{suffix}-u{i}'),
            run_context=_big_run_context(base_now, f'u{i}'),
        )
        # 每 Run 固定 2 个不同 device_id（UNKNOWN 活跃部分唯一索引约束下可安全共存）
        dev1 = _seed_device(db_session, f'SER4745-U-{suffix}-{i}-1', host.id, DeviceStatus.OFFLINE.value)
        dev2 = _seed_device(db_session, f'SER4745-U-{suffix}-{i}-2', host.id, DeviceStatus.OFFLINE.value)
        job_status = JobStatus.UNKNOWN.value if residual_unknown else JobStatus.COMPLETED.value
        j1 = _seed_job(
            db_session, run, device=dev1, host_id=host.id, status=job_status,
            execution_state='EXECUTING_STEP',
        )
        _seed_job(
            db_session, run, device=dev2, host_id=host.id,
            status=JobStatus.COMPLETED.value, execution_state='EXECUTING_STEP',
        )
        _seed_trace(
            db_session, j1.id, 'pc_disarm', 'teardown', base_now - timedelta(seconds=30),
            f'utd-{i}',
        )
        _seed_trace(
            db_session, j1.id, 'pc_check', 'patrol', base_now - timedelta(seconds=60),
            f'upt-{i}',
        )

    db_session.commit()
    db_session.expunge_all()

    with _SqlCounter(engine) as counter:
        page = build_plan_run_list_page(
            db_session,
            skip=0,
            limit=200,
            plan_id=plan.id,
            statuses=['finishing', 'FAILED', 'SUCCESS'],
            project_key=None,
            q=None,
        )

    assert page.total == len(page.items) == 200
    counts = (
        len(_job_detail_sqls(counter)),
        _host_from_count(counter),
        _step_trace_count(counter),
    )
    assert counts == (0, 0, 0), (counts, counter.statements)
    for item in page.items:
        assert item.status in {PlanRunStatus.FAILED.value, PlanRunStatus.SUCCESS.value}
        assert item.ui_status is None
        assert item.finishing_kind_counts is None
        assert item.finishing_deadline_at is None
        assert item.device_count == 2
        assert item.plan_snapshot is None
        assert 'v2_dispatch_outbox' not in (item.run_context or {})
    assert all('plan_snapshot' not in _norm(s) for s in counter.statements)


def test_project_run_context_shallow_copy_never_mutates_orm_or_db(engine, db_session):
    """含 v2_dispatch_outbox 与 dispatch_state 的 run_context 经投影后 ORM 与 DB 原值零污染。"""
    base_now = datetime.now(timezone.utc)
    suffix = uuid4().hex[:6]
    plan = Plan(name=f"Plan-4745-ctx-{suffix}")
    db_session.add(plan)
    db_session.flush()

    ctx_a = {
        "execution_engine": "v2",
        "v2_dispatch_outbox": [{"command_id": "internal-1", "payload": {"secret": [1, 2, 3]}}],
        "dispatch_state": {
            "status": "running",
            "started_at": (base_now - timedelta(seconds=30)).isoformat(),
            "nested": {"keep": True},
        },
        "precheck": {"hosts": {"h1": {"status": "ok"}}},
    }
    summary_a = {"precheck_failed": True, "failures": [{"host": "h1"}]}
    run_a = _seed_run(
        db_session, plan, PlanRunStatus.FAILED.value, base_now,
        snapshot=_large_snapshot(plan.id, "ctx-a"), run_context=ctx_a,
    )
    run_a.result_summary = summary_a

    ctx_b = {
        "v2_dispatch_outbox": ["cmd-b"],
        "dispatch_state": "not-a-dict",
        "other": {"x": 1},
    }
    run_b = _seed_run(
        db_session, plan, PlanRunStatus.RUNNING.value, base_now - timedelta(seconds=1),
        snapshot=_large_snapshot(plan.id, "ctx-b"), run_context=ctx_b,
    )
    db_session.commit()

    orig_a = deepcopy(ctx_a)
    orig_summary_a = deepcopy(summary_a)
    orig_b = deepcopy(ctx_b)

    # 1) 直接调用 _project_run_context：响应正确且 ORM 内存对象不被标记 dirty / 不被原地改写
    pr_a = db_session.get(PlanRun, run_a.id)
    out_a = _project_run_context(pr_a)
    assert "v2_dispatch_outbox" not in out_a
    assert out_a["dispatch_state"]["retryable"] is True
    assert out_a["dispatch_state"]["deadline_at"] is not None
    assert "stale" in out_a["dispatch_state"]
    assert out_a["dispatch_state"]["nested"] == {"keep": True}
    assert pr_a.run_context == orig_a
    assert "deadline_at" not in pr_a.run_context["dispatch_state"]
    assert db_session.is_modified(pr_a) is False

    pr_b = db_session.get(PlanRun, run_b.id)
    out_b = _project_run_context(pr_b)
    assert "v2_dispatch_outbox" not in out_b
    assert out_b["dispatch_state"] == "not-a-dict"
    assert pr_b.run_context == orig_b

    # 纯字典引用（非 ORM）也不得被原地改动（反向钉住缺 dict() 拷贝的变异）
    raw_a = deepcopy(orig_a)
    ns = SimpleNamespace(
        run_context=raw_a, status=PlanRunStatus.FAILED.value, result_summary=orig_summary_a,
    )
    _project_run_context(ns)
    assert raw_a == orig_a

    # 2) 列表页 + 详情页走完后 commit，再用全新 Session 从 DB 直读原值核对
    db_session.expunge_all()
    page = build_plan_run_list_page(
        db_session, skip=0, limit=50, plan_id=plan.id, statuses=None, project_key=None, q=None,
    )
    listed_a = next(it for it in page.items if it.id == run_a.id)
    assert "v2_dispatch_outbox" not in listed_a.run_context
    assert listed_a.run_context["dispatch_state"]["retryable"] is True
    detail_a = build_plan_run_detail(db_session, run_a.id)
    assert "v2_dispatch_outbox" not in detail_a.run_context
    assert detail_a.plan_snapshot == _large_snapshot(plan.id, "ctx-a")
    db_session.commit()

    with Session(db_session.get_bind()) as fresh:
        reloaded_a = fresh.get(PlanRun, run_a.id)
        reloaded_b = fresh.get(PlanRun, run_b.id)
        assert reloaded_a.run_context == orig_a
        assert reloaded_a.result_summary == orig_summary_a
        assert reloaded_b.run_context == orig_b
