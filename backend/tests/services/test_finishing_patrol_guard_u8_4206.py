"""B12 U8 / C12：新鲜 teardown_disarm guard 必须与 D1.6 阶段取合取。

夹具复用 2026-11-30 21:41 (+08) 线上观察形态：3 条开关机（power-cycle）
Run、共 23 个 RUNNING + PATROL_SLEEP Job 持有新鲜 guard。稳态不得投影
finishing；进入真实解除窗口后必须投影，且 Minimap 严格 7 字段不变。
线上只读复查须等本单元合入部署后由验证面执行，本文件不冒充该证据。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend.agent.contracts.device_return import freeze_disarm_guard, receive_disarm_evidence
from backend.agent.contracts.finishing_guard import (
    FINISHING_KIND_TEARDOWN_DISARM,
    wrap_disarm_as_finishing_guard,
)
from backend.api.schemas.plan_run import PlanRunMinimapDeviceOut
from backend.core.job_timeout_config import EXECUTING_DISARM
from backend.models.enums import JobStatus
from backend.services.plan_run_devices import (
    aggregate_plan_run_finishing,
    job_exec_status_for_job,
    project_job_finishing,
    ui_status_for_job,
)

NOW = datetime(2026, 11, 30, 13, 41, tzinfo=timezone.utc)  # 21:41 (+08)


def _fresh_guard(*, phase: str = "execute"):
    t0 = NOW.timestamp()
    step = {
        "step_id": "pc_disarm",
        "action": "script:powercycle_disarm",
        "version": "1.0.8",
        "timeout_seconds": 600,
        "package_sha256": "d" * 64,
    }
    wire = freeze_disarm_guard(
        [step], now=t0, abort_at=t0, fencing_token="tok", agent_instance_id="inst",
    )
    wire = receive_disarm_evidence(
        wire,
        {
            "step_id": "pc_disarm",
            "seq": 1,
            "phase": phase,
            "progress_seq": 1,
            "script_name": "powercycle_disarm",
            "script_version": "1.0.8",
            "package_sha256": "d" * 64,
        },
        now=t0,
        via_coordinator=True,
    )
    return wrap_disarm_as_finishing_guard(wire, trigger="manual_abort")


def _powercycle_pipeline():
    return {
        "lifecycle": {
            "init": [{"step_id": "pc_setup", "action": "script:powercycle_setup", "version": "1.0.8", "enabled": True}],
            "patrol": [{"step_id": "pc_check", "action": "script:powercycle_check", "version": "1.0.8", "enabled": True}],
            "teardown": [{
                "step_id": "pc_disarm",
                "action": "script:powercycle_disarm",
                "version": "1.0.8",
                "enabled": True,
                "timeout_seconds": 600,
            }],
        }
    }


def _job(job_id: int, **kwargs):
    defaults = dict(
        id=job_id,
        status=JobStatus.RUNNING.value,
        manual_action=None,
        next_retry_at=None,
        execution_state="PATROL_SLEEP",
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


# 3 条线上开关机 Run 的 Job 数分布（合计 23）。
_ONLINE_RUN_JOB_COUNTS = (8, 8, 7)


def test_c12_patrol_steady_state_with_fresh_guard_never_finishing():
    total = 0
    for run_index, count in enumerate(_ONLINE_RUN_JOB_COUNTS):
        jobs = [_job(1000 * (run_index + 1) + i) for i in range(count)]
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


def test_c12_teardown_stage_with_fresh_guard_projects_finishing(monkeypatch):
    """D1.6 第三情形：已进入 teardown 阶段（非纯采集，含解除步骤）。"""
    deadline = NOW + timedelta(seconds=500)
    monkeypatch.setattr(
        "backend.services.plan_run_devices.job_guard_deadline",
        lambda *a, **k: deadline,
    )
    job = _job(2002, execution_state="EXECUTING_STEP", lifecycle_stage="teardown")
    proj = project_job_finishing(job, now=NOW, db=MagicMock(), run_context={})
    assert proj is not None
    assert proj.kind == FINISHING_KIND_TEARDOWN_DISARM
    assert proj.deadline_at == deadline


@pytest.mark.parametrize("exec_state", ["EXECUTING_STEP", "WAITING_BARRIER", None])
def test_fresh_guard_outside_d16_stage_never_finishing(exec_state):
    job = _job(2003, execution_state=exec_state, lifecycle_stage="init")
    assert project_job_finishing(job, now=NOW, db=None, run_context={}) is None


def test_c12_clock_regressed_guard_in_disarm_window_never_finishing():
    guard = _fresh_guard()
    guard["guard_invalidated_reason"] = "clock_regressed"
    job_waiting = _job(2005, execution_state="WAITING_EXECUTION_SLOT", finishing_guard=guard)
    assert project_job_finishing(job_waiting, now=NOW, db=None, run_context={}) is None


def test_c12_minimap_dto_still_exactly_seven_fields():
    assert set(PlanRunMinimapDeviceOut.model_fields.keys()) == {
        "job_id", "device_id", "device_serial", "host_id",
        "job_exec_status", "device_link_status", "log_signal_count",
    }
