"""B12 U8 / C12：新鲜 teardown_disarm guard 必须与 D1.6 三情形严格取合取。

夹具复刻 2026-11-30 21:41 (+08) 线上 #1760/#1758/#1759 实测形态：
- 3 条开关机（power-cycle）Run，分别 11 / 10 / 2 共 23 个 RUNNING + PATROL_SLEEP Job；
- 持有新鲜 teardown_disarm guard，status_reason="recovery_resume_unknown"；
- StepTrace 含历史 teardown STARTED（11-28 11:32 +08）及后续 patrol STARTED（11-30 21:19 +08），
  并经生产同路径 attach_finishing_trace_hints / 四面读入口核验稳态零 finishing；
- 同一批 Job 转入真实解除窗口（排队 phase="queue" / EXECUTING_DISARM）后投影
  ui_status="finishing" + finishing_kind="teardown_disarm" 且 deadline 非空；
- Minimap 严格 7 字段不变。
线上只读复查须等本单元合入部署后由验证面执行，本文件不冒充该证据。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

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
from backend.api.schemas.plan_run import PlanRunMinimapDeviceOut
from backend.core.job_timeout_config import EXECUTING_DISARM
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
from backend.models.plan_run import PlanRun, PlanRunHost
from backend.services.device_return import job_guard_deadline, manifest_package_sha
from backend.services.plan_run_devices import (
    aggregate_plan_run_finishing,
    attach_finishing_trace_hints,
    build_plan_run_devices,
    build_plan_run_devices_minimap,
    job_exec_status_for_job,
    project_job_finishing,
    ui_status_for_job,
)
from backend.services.plan_run_job_detail import build_plan_run_job_detail

NOW = datetime(2026, 11, 30, 13, 41, tzinfo=timezone.utc)  # 21:41 (+08)
HIST_INIT_TS = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
HIST_TEARDOWN_TS = datetime(2026, 11, 28, 3, 32, tzinfo=timezone.utc)  # 11-28 11:32 (+08)
RECENT_PATROL_TS = datetime(2026, 11, 30, 13, 19, 59, tzinfo=timezone.utc)  # 11-30 21:19:59 (+08)

_PC_DISARM_VER = str(ONBOARDED["power-cycle"]["disarm_min_version"])
_PC_FINISH_VER = str(ONBOARDED["power-cycle"]["finish_min_version"])

# 3 条线上开关机 Run（#1760 / #1758 / #1759）的 PATROL_SLEEP Job 数分布（合计 23）。
_ONLINE_RUN_JOB_COUNTS = (11, 10, 2)
_MINIMAP_EXPECTED_FIELDS = {
    "job_id",
    "device_id",
    "device_serial",
    "host_id",
    "job_exec_status",
    "device_link_status",
    "log_signal_count",
}


def _fresh_wire_and_guard(
    *,
    phase: str = "execute",
    at: datetime = NOW,
    fencing_token: str = "tok",
    agent_instance_id: str = "inst",
    boot_id: str = "boot-u8",
    trigger: str = "manual_abort",
) -> tuple[dict, dict]:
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
        fencing_token=fencing_token,
        agent_instance_id=agent_instance_id,
    )
    wire["boot_id"] = boot_id
    wire = receive_disarm_evidence(
        wire,
        {
            "step_id": "pc_disarm",
            "seq": 1,
            "phase": phase,
            "progress_seq": 1,
            "script_name": "powercycle_disarm",
            "script_version": _PC_DISARM_VER,
            "package_sha256": "d" * 64,
        },
        now=t0,
        via_coordinator=True,
    )
    return wire, wrap_disarm_as_finishing_guard(wire, trigger=trigger)


def _fresh_guard(*, phase: str = "execute", at: datetime = NOW) -> dict:
    _wire, guard = _fresh_wire_and_guard(phase=phase, at=at)
    return guard


def _powercycle_pipeline(*, include_collect_finish: bool = True) -> dict:
    teardown = [
        {
            "step_id": "pc_disarm",
            "action": "script:powercycle_disarm",
            "version": _PC_DISARM_VER,
            "enabled": True,
            "timeout_seconds": 600,
        }
    ]
    if include_collect_finish:
        teardown.append(
            {
                "step_id": "pc_finish",
                "action": "script:powercycle_finish",
                "version": _PC_FINISH_VER,
                "enabled": True,
                "timeout_seconds": 420,
            }
        )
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
            "teardown": teardown,
        }
    }


def _job(job_id: int, **kwargs):
    defaults = dict(
        id=job_id,
        status=JobStatus.RUNNING.value,
        manual_action=None,
        next_retry_at=None,
        execution_state="PATROL_SLEEP",
        last_patrol_heartbeat_at=None,
        disarm_guard=None,
        finishing_guard=_fresh_guard(),
        pipeline_def=_powercycle_pipeline(),
        host_id="h1",
        lifecycle_stage=None,
        patrol_cycle_count=3,
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _connected_device():
    return SimpleNamespace(adb_connected=True, adb_state="device", status="BUSY")


def test_c12_online_patrol_after_historical_teardown_db_four_surfaces(db_session):
    """生产同路径复刻：11/10/2 共 23 个含历史 teardown STARTED 后继续 patrol 的 Job。"""
    base_now = datetime.now(timezone.utc)
    hist_init_ts = base_now - timedelta(days=3, hours=4)
    hist_teardown_ts = base_now - timedelta(days=2, hours=10)
    recent_patrol_ts = base_now - timedelta(minutes=21)
    suffix = uuid4().hex[:6]
    boot_id = f"boot-{suffix}"
    agent_inst = f"agent-{suffix}"
    host = Host(
        id=f"u8-h-{suffix}",
        hostname=f"u8-{suffix}",
        name=f"U8Host-{suffix}",
        ip="10.88.1.10",
        ip_address="10.88.1.10",
        status=HostStatus.ONLINE.value,
        boot_id=boot_id,
        last_agent_instance_id=agent_inst,
        last_heartbeat=base_now,
    )
    plan = Plan(name=f"U8-PowerCycle-{suffix}")
    db_session.add_all([host, plan])
    db_session.flush()

    runs_and_jobs: list[tuple[PlanRun, list[JobInstance]]] = []
    dev_seq = 0
    for _run_idx, count in enumerate(_ONLINE_RUN_JOB_COUNTS):
        run = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            triggered_by="pytest-u8",
            plan_snapshot={"steps": []},
            run_context={},
        )
        db_session.add(run)
        db_session.flush()
        run_jobs: list[JobInstance] = []
        for _ in range(count):
            dev_seq += 1
            dev = Device(
                serial=f"U8SER-{suffix}-{dev_seq:02d}",
                model="u8",
                status=DeviceStatus.BUSY.value,
                host_id=host.id,
                adb_state="device",
                adb_connected=True,
            )
            db_session.add(dev)
            db_session.flush()
            fence = f"{dev.id}:1"
            wire, fin_guard = _fresh_wire_and_guard(
                phase="execute",
                at=base_now,
                fencing_token=fence,
                agent_instance_id=agent_inst,
                boot_id=boot_id,
                trigger=FINISHING_TRIGGER_NATURAL_END,
            )
            job = JobInstance(
                plan_run_id=run.id,
                plan_id=plan.id,
                device_id=dev.id,
                host_id=host.id,
                status=JobStatus.RUNNING.value,
                status_reason="recovery_resume_unknown",
                manual_action=None,
                execution_state="PATROL_SLEEP",
                patrol_cycle_count=120,
                current_patrol_step="pc_check",
                last_patrol_heartbeat_at=base_now - timedelta(seconds=20),
                last_execution_heartbeat_at=base_now - timedelta(seconds=10),
                started_at=hist_init_ts,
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
                    acquired_at=hist_init_ts,
                    renewed_at=base_now - timedelta(seconds=5),
                    expires_at=base_now + timedelta(minutes=15),
                )
            )
            db_session.add_all(
                [
                    StepTrace(
                        job_id=job.id,
                        step_id="pc_setup",
                        stage="init",
                        status="RUNNING",
                        event_type="STARTED",
                        original_ts=hist_init_ts,
                    ),
                    StepTrace(
                        job_id=job.id,
                        step_id="pc_disarm",
                        stage="teardown",
                        status="RUNNING",
                        event_type="STARTED",
                        original_ts=hist_teardown_ts,
                    ),
                    StepTrace(
                        job_id=job.id,
                        step_id="pc_check",
                        stage="patrol",
                        status="RUNNING",
                        event_type="STARTED",
                        original_ts=recent_patrol_ts,
                    ),
                ]
            )
            run_jobs.append(job)
        runs_and_jobs.append((run, run_jobs))
    db_session.commit()

    assert sum(len(jobs) for _, jobs in runs_and_jobs) == 23

    # 1) 稳态四面同源核验：Run 聚合 / Minimap / 设备分页表 / 单 Job 详情均不得 finishing。
    for (run, jobs), expected_count in zip(runs_and_jobs, _ONLINE_RUN_JOB_COUNTS, strict=True):
        for job in jobs:
            job.__dict__.pop("_finishing_trace_hints_ready", None)
        agg = aggregate_plan_run_finishing(
            jobs, now=base_now, db=db_session, run_context=run.run_context,
        )
        assert agg["finishing_job_count"] == 0
        assert agg["ui_status"] == "running"
        assert agg["finishing_deadline_at"] is None

        minimap = build_plan_run_devices_minimap(db_session, run.id, now=base_now)
        assert minimap.facets.by_status.get("finishing", 0) == 0
        assert minimap.facets.by_status.get("running", 0) == expected_count
        for d in minimap.devices:
            assert set(d.model_dump().keys()) == _MINIMAP_EXPECTED_FIELDS
            assert d.job_exec_status == "running"

        page = build_plan_run_devices(db_session, run.id, skip=0, limit=50)
        assert page.by_status.get("finishing", 0) == 0
        assert len(page.devices) == expected_count
        for item in page.devices:
            assert item.ui_status == "running"
            assert item.job_exec_status == "running"
            assert item.current_stage == "patrol"
            assert item.finishing_kind is None
            assert item.finishing_trigger is None
            assert item.finishing_deadline_at is None

        detail = build_plan_run_job_detail(db_session, run.id, jobs[0].id, now=base_now)
        assert detail.ui_status == "running"
        assert detail.job_exec_status == "running"
        assert detail.finishing_kind is None
        assert detail.finishing_deadline_at is None

    # 2) 再触发真实解除：同一 Run 转入排队（phase="queue"）与 EXECUTING_DISARM，四面同源投影且 deadline 非空。
    disarm_now = datetime.now(timezone.utc)
    target_run, target_jobs = runs_and_jobs[0]
    target_run.run_context = {
        "abort_requested": {
            "at": disarm_now.isoformat(),
            "requested_job_ids": [j.id for j in target_jobs],
        }
    }
    host.last_heartbeat = disarm_now
    for idx, job in enumerate(target_jobs):
        phase = "queue" if idx < 6 else "execute"
        job.execution_state = (
            "WAITING_EXECUTION_SLOT" if phase == "queue" else EXECUTING_DISARM
        )
        job.last_execution_heartbeat_at = disarm_now
        fence = f"{job.device_id}:1"
        wire, fin_guard = _fresh_wire_and_guard(
            phase=phase,
            at=disarm_now,
            fencing_token=fence,
            agent_instance_id=agent_inst,
            boot_id=boot_id,
            trigger="manual_abort",
        )
        job.disarm_guard = wire
        job.finishing_guard = fin_guard
        job.__dict__.pop("_finishing_trace_hints_ready", None)
    db_session.commit()

    check_now = datetime.now(timezone.utc)
    agg_after = aggregate_plan_run_finishing(
        target_jobs,
        now=check_now,
        db=db_session,
        run_context=target_run.run_context,
    )
    assert agg_after["finishing_job_count"] == 11
    assert agg_after["ui_status"] == "finishing"
    assert agg_after["finishing_deadline_at"] is not None

    minimap_after = build_plan_run_devices_minimap(
        db_session, target_run.id, now=check_now,
    )
    assert minimap_after.facets.by_status.get("finishing", 0) == 11
    for d in minimap_after.devices:
        assert set(d.model_dump().keys()) == _MINIMAP_EXPECTED_FIELDS
        assert d.job_exec_status == "finishing"

    page_after = build_plan_run_devices(db_session, target_run.id, skip=0, limit=50)
    assert page_after.by_status.get("finishing", 0) == 11
    for item in page_after.devices:
        assert item.ui_status == "finishing"
        assert item.job_exec_status == "finishing"
        assert item.finishing_kind == FINISHING_KIND_TEARDOWN_DISARM
        assert item.finishing_deadline_at is not None

    for sample_job in (target_jobs[0], target_jobs[-1]):
        detail_after = build_plan_run_job_detail(
            db_session, target_run.id, sample_job.id, now=check_now,
        )
        assert detail_after.ui_status == "finishing"
        assert detail_after.job_exec_status == "finishing"
        assert detail_after.finishing_kind == FINISHING_KIND_TEARDOWN_DISARM
        assert detail_after.finishing_deadline_at is not None


@pytest.mark.parametrize("phase", ["execute", "queue"])
def test_c12_patrol_sleep_with_preattached_teardown_hint_never_finishing(phase):
    """即便 _finishing_teardown_started=True 预置在对象上，PATROL_SLEEP 稳态仍不得投影 finishing。"""
    total = 0
    for run_index, count in enumerate(_ONLINE_RUN_JOB_COUNTS):
        jobs = [
            _job(
                1000 * (run_index + 1) + i,
                finishing_guard=_fresh_guard(phase=phase),
                _finishing_trace_hints_ready=True,
                _finishing_teardown_started=True,
            )
            for i in range(count)
        ]
        total += len(jobs)
        for job in jobs:
            assert project_job_finishing(job, now=NOW, db=None, run_context={}) is None
            assert job_exec_status_for_job(job, NOW, run_context={}) == "running"
            assert ui_status_for_job(
                job, NOW, _connected_device(), "ONLINE", run_context={},
            ) == "running"
        agg = aggregate_plan_run_finishing(jobs, now=NOW, db=None, run_context={})
        assert agg["finishing_job_count"] == 0
        assert agg["ui_status"] == "running"
    assert total == 23


def test_patrol_waiting_slot_with_fresh_linger_guard_never_finishing():
    """R1 复现 1：patrol 期间 WAITING_EXECUTION_SLOT + 残留新鲜 guard（非解除排队）不得 finishing。"""
    job_linger_exec = _job(
        2101,
        execution_state="WAITING_EXECUTION_SLOT",
        finishing_guard=_fresh_guard(phase="execute"),
    )
    assert project_job_finishing(job_linger_exec, now=NOW, db=None, run_context={}) is None
    assert job_exec_status_for_job(job_linger_exec, NOW, run_context={}) == "running"

    # 显式处于 init / patrol 阶段时，即使 phase="queue" 也不得计入 teardown 解除排队。
    for stage in ("init", "patrol"):
        job_stage = _job(
            2102,
            execution_state="WAITING_EXECUTION_SLOT",
            lifecycle_stage=stage,
            finishing_guard=_fresh_guard(phase="queue"),
        )
        assert project_job_finishing(job_stage, now=NOW, db=None, run_context={}) is None

    # ADR-0022 成功巡检不写 StepTrace 但更新 last_patrol_heartbeat_at：
    # 若巡检心跳晚于历史 queue guard 时间戳，再次进入 WAITING_EXECUTION_SLOT 不得误判为解除排队。
    stale_queue_guard = _fresh_guard(phase="queue", at=NOW - timedelta(minutes=5))
    job_resumed_patrol = _job(
        2103,
        execution_state="WAITING_EXECUTION_SLOT",
        last_patrol_heartbeat_at=NOW - timedelta(seconds=10),
        finishing_guard=stale_queue_guard,
    )
    assert project_job_finishing(job_resumed_patrol, now=NOW, db=None, run_context={}) is None


def test_historical_teardown_superseded_by_patrol_blocks_active_patrol_step(db_session):
    """历史 teardown 后已恢复 patrol 时，即使瞬时进入 WAITING_EXECUTION_SLOT / EXECUTING_STEP 也不得 finishing。"""
    suffix = uuid4().hex[:6]
    plan = Plan(name=f"U8-Hist-{suffix}")
    host = Host(
        id=f"u8-hist-{suffix}",
        hostname=f"u8-hist-{suffix}",
        name=f"U8Hist-{suffix}",
        ip="10.88.2.10",
        ip_address="10.88.2.10",
        status=HostStatus.ONLINE.value,
        last_heartbeat=NOW,
    )
    db_session.add_all([plan, host])
    db_session.flush()
    dev = Device(
        serial=f"U8HIST-{suffix}",
        model="u8",
        status=DeviceStatus.BUSY.value,
        host_id=host.id,
        adb_state="device",
        adb_connected=True,
    )
    run = PlanRun(
        plan_id=plan.id,
        status=PlanRunStatus.RUNNING.value,
        run_type="MANUAL",
        triggered_by="pytest-u8",
        plan_snapshot={"steps": []},
        run_context={},
    )
    db_session.add_all([dev, run])
    db_session.flush()

    job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=dev.id,
        host_id=host.id,
        status=JobStatus.RUNNING.value,
        execution_state="EXECUTING_STEP",
        finishing_guard=_fresh_guard(phase="execute"),
        pipeline_def=_powercycle_pipeline(include_collect_finish=True),
    )
    db_session.add(job)
    db_session.flush()
    db_session.add_all(
        [
            StepTrace(
                job_id=job.id,
                step_id="pc_disarm",
                stage="teardown",
                status="RUNNING",
                event_type="STARTED",
                original_ts=HIST_TEARDOWN_TS,
            ),
            StepTrace(
                job_id=job.id,
                step_id="pc_check",
                stage="patrol",
                status="RUNNING",
                event_type="STARTED",
                original_ts=RECENT_PATROL_TS,
            ),
        ]
    )
    db_session.commit()

    for exec_state in ("WAITING_EXECUTION_SLOT", "EXECUTING_STEP", "PATROL_SLEEP"):
        job.execution_state = exec_state
        job.__dict__.pop("_finishing_trace_hints_ready", None)
        attach_finishing_trace_hints(db_session, [job])
        assert job._finishing_teardown_started is False
        assert project_job_finishing(job, now=NOW, db=db_session, run_context={}) is None


@pytest.mark.parametrize(
    "exec_state,phase",
    [
        ("WAITING_EXECUTION_SLOT", "queue"),
        (EXECUTING_DISARM, "execute"),
    ],
)
def test_c12_disarm_window_projects_finishing_with_deadline(monkeypatch, exec_state, phase):
    deadline = NOW + timedelta(seconds=500)
    monkeypatch.setattr(
        "backend.services.plan_run_devices.job_guard_deadline",
        lambda *a, **k: deadline,
    )
    job = _job(2001, execution_state=exec_state, finishing_guard=_fresh_guard(phase=phase))
    proj = project_job_finishing(job, now=NOW, db=MagicMock(), run_context={})
    assert proj is not None
    assert proj.kind == FINISHING_KIND_TEARDOWN_DISARM
    assert proj.deadline_at == deadline
    assert job_exec_status_for_job(job, NOW, db=MagicMock(), run_context={}) == "finishing"
    assert ui_status_for_job(
        job, NOW, _connected_device(), "ONLINE", db=MagicMock(), run_context={},
    ) == "finishing"


def test_c12_teardown_collect_stage_with_fresh_guard_projects_finishing(monkeypatch):
    """D1.6 第三情形：含解除+采集 teardown 的 Job 已进入真实收尾采集步时投影 finishing。"""
    deadline = NOW + timedelta(seconds=500)
    monkeypatch.setattr(
        "backend.services.plan_run_devices.job_guard_deadline",
        lambda *a, **k: deadline,
    )
    job = _job(
        2002,
        execution_state="EXECUTING_STEP",
        lifecycle_stage="teardown",
        pipeline_def=_powercycle_pipeline(include_collect_finish=True),
    )
    proj = project_job_finishing(job, now=NOW, db=MagicMock(), run_context={})
    assert proj is not None
    assert proj.kind == FINISHING_KIND_TEARDOWN_DISARM
    assert proj.deadline_at == deadline

    # 若 teardown 仅含解除步骤而无采集步骤，EXECUTING_STEP 不属于 D1.6 第三情形。
    disarm_only_job = _job(
        2009,
        execution_state="EXECUTING_STEP",
        lifecycle_stage="teardown",
        pipeline_def=_powercycle_pipeline(include_collect_finish=False),
    )
    assert project_job_finishing(disarm_only_job, now=NOW, db=MagicMock(), run_context={}) is None


@pytest.mark.parametrize("exec_state", ["EXECUTING_STEP", "WAITING_BARRIER", "PATROL_SLEEP", None])
def test_fresh_guard_outside_d16_stage_never_finishing(exec_state):
    job = _job(2003, execution_state=exec_state, lifecycle_stage="init")
    assert project_job_finishing(job, now=NOW, db=None, run_context={}) is None


def test_c12_clock_regressed_guard_in_disarm_window_never_finishing():
    guard = _fresh_guard(phase="queue")
    guard["guard_invalidated_reason"] = "clock_regressed"
    job_waiting = _job(2005, execution_state="WAITING_EXECUTION_SLOT", finishing_guard=guard)
    assert project_job_finishing(job_waiting, now=NOW, db=None, run_context={}) is None


def test_c12_minimap_dto_still_exactly_seven_fields():
    assert set(PlanRunMinimapDeviceOut.model_fields.keys()) == _MINIMAP_EXPECTED_FIELDS


def test_c12_http_coordinator_and_steps_replay_all_read_surfaces(
    client, db_session, auth_headers, monkeypatch,
):
    """独立复核 B1/B2 全链路 HTTP 回放：真实 Coordinator 心跳 + Agent /steps + 5 个只读 HTTP 面。"""
    agent_secret = "u8-c12-agent-secret"
    monkeypatch.setenv("AGENT_SECRET", agent_secret)
    agent_headers = {"X-Agent-Secret": agent_secret}

    suffix = uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    agent_inst = f"u8-agent-{suffix}"
    host = Host(
        id=f"u8-http-h-{suffix}",
        hostname=f"u8-http-{suffix}",
        name=f"U8HttpHost-{suffix}",
        ip="10.88.9.1",
        ip_address="10.88.9.1",
        status=HostStatus.ONLINE.value,
        boot_id=f"boot-{suffix}",
        last_agent_instance_id=agent_inst,
        last_heartbeat=now,
    )
    plan_prefix = f"U8-HTTP-{suffix}"
    plan = Plan(name=plan_prefix)
    db_session.add_all([host, plan])
    db_session.flush()

    pkg_sha = manifest_package_sha("powercycle_disarm", _PC_DISARM_VER)

    def _seed_one_case(tag: str) -> tuple[PlanRun, JobInstance, PlanRunHost, str]:
        run = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            triggered_by="pytest-u8-http",
            plan_snapshot={"steps": []},
            run_context={},
            started_at=now - timedelta(minutes=10),
            total_job_count=1,
        )
        db_session.add(run)
        db_session.flush()
        dev = Device(
            serial=f"U8HTTP-{suffix}-{tag}",
            model="u8-http",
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
            started_at=now - timedelta(minutes=10),
            pipeline_def=_powercycle_pipeline(include_collect_finish=True),
        )
        db_session.add(job)
        db_session.flush()
        tok = f"tok-{suffix}-{tag}"
        db_session.add(
            DeviceLease(
                device_id=dev.id,
                host_id=host.id,
                job_id=job.id,
                status=LeaseStatus.ACTIVE.value,
                lease_type=LeaseType.JOB.value,
                lease_generation=1,
                fencing_token=tok,
                agent_instance_id=agent_inst,
                acquired_at=now - timedelta(minutes=10),
                renewed_at=now - timedelta(seconds=5),
                expires_at=now + timedelta(minutes=30),
            )
        )
        prh = PlanRunHost(
            plan_run_id=run.id,
            host_id=host.id,
            device_count=1,
            status="RUNNING",
            phase="PATROL",
            coordinator_epoch=1,
            admitted_at=now - timedelta(minutes=10),
        )
        db_session.add(prh)
        db_session.commit()
        return run, job, prh, tok

    def _post_coord(
        run: PlanRun,
        prh: PlanRunHost,
        job: JobInstance,
        *,
        host_phase: str,
        exec_state: str | None = None,
        disarm_evidence: dict | None = None,
    ) -> None:
        job_item: dict = {"job_id": job.id}
        if exec_state is not None:
            job_item["execution_state"] = exec_state
        if disarm_evidence is not None:
            job_item["disarm_evidence"] = disarm_evidence
        resp = client.post(
            "/api/v1/agent/coordinator-heartbeat",
            headers=agent_headers,
            json={
                "host_id": host.id,
                "agent_instance_id": agent_inst,
                "plan_run_hosts": [
                    {
                        "id": prh.id,
                        "plan_run_id": run.id,
                        "host_id": host.id,
                        "coordinator_epoch": 1,
                        "phase": host_phase,
                    }
                ],
                "jobs": [job_item],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["accepted"] is True
        db_session.expire_all()

    def _disarm_ev(tok: str, *, phase: str, seq: int) -> dict:
        ev = {
            "protocol": 1,
            "step_id": "pc_disarm",
            "seq": seq,
            "phase": phase,
            "script_name": "powercycle_disarm",
            "script_version": _PC_DISARM_VER,
            "package_sha256": pkg_sha,
            "fencing_token": tok,
        }
        if phase == "execute":
            ev["progress_seq"] = seq
        return ev

    def _assert_five_http_surfaces(run: PlanRun, job: JobInstance, *, expect_finishing: bool) -> None:
        expected_status = "finishing" if expect_finishing else "running"

        mm_resp = client.get(f"/api/v1/plan-runs/{run.id}/devices/minimap", headers=auth_headers)
        assert mm_resp.status_code == 200, mm_resp.text
        mm = mm_resp.json()["data"]
        assert len(mm["devices"]) == 1
        assert set(mm["devices"][0].keys()) == _MINIMAP_EXPECTED_FIELDS
        assert mm["devices"][0]["job_exec_status"] == expected_status
        assert mm["facets"]["by_status"].get("finishing", 0) == (1 if expect_finishing else 0)

        dev_resp = client.get(f"/api/v1/plan-runs/{run.id}/devices", headers=auth_headers)
        assert dev_resp.status_code == 200, dev_resp.text
        dev_data = dev_resp.json()["data"]
        assert dev_data["by_status"].get("finishing", 0) == (1 if expect_finishing else 0)
        row = dev_data["devices"][0]
        assert row["ui_status"] == expected_status
        assert row["job_exec_status"] == expected_status
        assert row["job_status"] == JobStatus.RUNNING.value
        if expect_finishing:
            assert row["finishing_kind"] == FINISHING_KIND_TEARDOWN_DISARM
            assert row["finishing_deadline_at"] is not None
        else:
            assert row["finishing_kind"] is None
            assert row["finishing_deadline_at"] is None

        jd_resp = client.get(f"/api/v1/plan-runs/{run.id}/jobs/{job.id}", headers=auth_headers)
        assert jd_resp.status_code == 200, jd_resp.text
        jd = jd_resp.json()["data"]
        assert jd["ui_status"] == expected_status
        assert jd["job_exec_status"] == expected_status
        if expect_finishing:
            assert jd["finishing_kind"] == FINISHING_KIND_TEARDOWN_DISARM
            assert jd["finishing_deadline_at"] is not None
        else:
            assert jd["finishing_kind"] is None
            assert jd["finishing_deadline_at"] is None

        rd_resp = client.get(f"/api/v1/plan-runs/{run.id}", headers=auth_headers)
        assert rd_resp.status_code == 200, rd_resp.text
        rd = rd_resp.json()["data"]
        assert rd["ui_status"] == expected_status
        assert (rd["finishing_kind_counts"] or {}).get(
            FINISHING_KIND_TEARDOWN_DISARM, 0
        ) == (1 if expect_finishing else 0)
        if expect_finishing:
            assert rd["finishing_deadline_at"] is not None
        else:
            assert rd["finishing_deadline_at"] is None
        db_session.expire_all()
        agg = aggregate_plan_run_finishing(
            [db_session.get(JobInstance, job.id)],
            now=datetime.now(timezone.utc),
            db=db_session,
        )
        assert agg["finishing_job_count"] == (1 if expect_finishing else 0)

        ls_resp = client.get(
            "/api/v1/plan-runs",
            params=[("status", "finishing"), ("q", plan_prefix)],
            headers=auth_headers,
        )
        assert ls_resp.status_code == 200, ls_resp.text
        finishing_ids = {item["id"] for item in ls_resp.json()["data"]["items"]}
        if expect_finishing:
            assert run.id in finishing_ids
        else:
            assert run.id not in finishing_ids

    # B1 负例（execute guard 与 queue guard 两种前序）+ 普通排队心跳（INIT / PATROL）。
    for initial_guard_phase in ("execute", "queue"):
        for host_phase in ("INIT", "PATROL"):
            run, job, prh, tok = _seed_one_case(f"b1-{initial_guard_phase}-{host_phase.lower()}")
            _post_coord(
                run,
                prh,
                job,
                host_phase="TEARDOWN",
                disarm_evidence=_disarm_ev(tok, phase=initial_guard_phase, seq=1),
            )
            if initial_guard_phase == "queue":
                # 正向对照：真实 teardown 解除排队心跳当下，五个 HTTP 面均须为 finishing。
                _assert_five_http_surfaces(run, job, expect_finishing=True)
            _post_coord(
                run,
                prh,
                job,
                host_phase=host_phase,
                exec_state="WAITING_EXECUTION_SLOT",
            )
            db_session.expire_all()
            refreshed = db_session.get(JobInstance, job.id)
            assert (
                job_guard_deadline(
                    db_session, refreshed, datetime.now(timezone.utc), read_only=True
                )
                is not None
            )
            _assert_five_http_surfaces(run, job, expect_finishing=False)

    # B2 负例：真实 Coordinator 写新鲜 guard + 活动阶段，再经 POST /steps 写入历史 teardown STARTED 与更新的 init/patrol STARTED。
    for host_phase, exec_state, active_stage in (
        ("INIT", "EXECUTING_STEP", "init"),
        ("PATROL", "PATROL_SLEEP", "patrol"),
    ):
        run, job, prh, tok = _seed_one_case(f"b2-{active_stage}")
        _post_coord(
            run,
            prh,
            job,
            host_phase="TEARDOWN",
            disarm_evidence=_disarm_ev(tok, phase="execute", seq=1),
        )
        _post_coord(run, prh, job, host_phase=host_phase, exec_state=exec_state)
        step_now = datetime.now(timezone.utc)
        steps_resp = client.post(
            "/api/v1/agent/steps",
            headers=agent_headers,
            json=[
                {
                    "job_id": job.id,
                    "step_id": "pc_disarm",
                    "stage": "teardown",
                    "event_type": "STARTED",
                    "status": "RUNNING",
                    "original_ts": (step_now - timedelta(seconds=20)).isoformat(),
                    "trace_event_id": f"u8-http-{suffix}-{active_stage}-td",
                    "fencing_token": tok,
                },
                {
                    "job_id": job.id,
                    "step_id": f"{active_stage}_step",
                    "stage": active_stage,
                    "event_type": "STARTED",
                    "status": "RUNNING",
                    "original_ts": step_now.isoformat(),
                    "trace_event_id": f"u8-http-{suffix}-{active_stage}-act",
                    "fencing_token": tok,
                },
            ],
        )
        assert steps_resp.status_code == 200, steps_resp.text
        db_session.expire_all()
        _assert_five_http_surfaces(run, job, expect_finishing=False)
