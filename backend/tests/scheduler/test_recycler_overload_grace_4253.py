"""Regression tests for #4253: defer recycler false stall/timeout kills during control-plane DB overload or startup reconnect windows."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from backend.core.database import SessionLocal, _record_pool_checkout
from backend.core.db_overload_state import (
    recent_liveness_disruption,
    record_control_plane_scheduler_started,
    record_db_overload,
    reset_disruption_state_for_tests,
    should_defer_liveness_check,
)
from backend.models.enums import HostStatus, JobStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun
from backend.scheduler import recycler


@pytest.fixture(autouse=True)
def _isolated_disruption_state(db_session):
    reset_disruption_state_for_tests()
    try:
        yield
    finally:
        reset_disruption_state_for_tests()


def _seed_job_for_overload_test(
    *,
    status: str,
    interval_seconds: int = 30,
    age_seconds: int = 120,
    execution_state: str | None = "PATROL_SLEEP",
    include_patrol: bool = True,
) -> int:
    suffix = uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    past = now - timedelta(seconds=age_seconds)
    pipeline_def = (
        {
            "lifecycle": {
                "init": [],
                "patrol": {
                    "interval_seconds": interval_seconds,
                    "steps": [
                        {
                            "step_id": "patrol_step",
                            "action": "script:check_device",
                            "version": "1.0.0",
                            "params": {},
                            "timeout_seconds": 30,
                            "retry": 0,
                        }
                    ],
                },
                "teardown": [],
            }
        }
        if include_patrol
        else {"lifecycle": {"init": [], "teardown": []}}
    )
    db = SessionLocal()
    try:
        host = Host(
            id=f"rec-ovl-{suffix}",
            hostname=f"rec-ovl-{suffix}",
            status=HostStatus.ONLINE.value,
            last_heartbeat=now,
            created_at=past,
        )
        device = Device(
            serial=f"ser-ovl-{suffix}",
            host_id=host.id,
            model="TEST",
            platform="UNISOC",
            status="BUSY" if status == JobStatus.RUNNING.value else "ONLINE",
            tags=[],
            created_at=past,
        )
        db.add_all([host, device])
        db.flush()

        plan = Plan(
            name=f"plan-ovl-{suffix}",
            description="pytest",
            created_by="pytest",
        )
        db.add(plan)
        db.flush()

        step = PlanStep(
            plan_id=plan.id,
            step_key="patrol_step",
            script_name="check_device",
            script_version="v1.0.0",
            stage="patrol" if include_patrol else "init",
            sort_order=0,
        )
        db.add(step)
        db.flush()

        plan_run = PlanRun(
            plan_id=plan.id,
            status="RUNNING",
            plan_snapshot={"name": plan.name, "plan_id": plan.id},
            triggered_by="pytest",
            started_at=past,
            run_type="MANUAL",
        )
        db.add(plan_run)
        db.flush()

        job = JobInstance(
            plan_run_id=plan_run.id,
            plan_id=plan.id,
            device_id=device.id,
            host_id=host.id,
            status=status,
            execution_state=execution_state,
            pipeline_def=pipeline_def,
            started_at=past if status == JobStatus.RUNNING.value else None,
            created_at=past,
            updated_at=past,
            last_patrol_heartbeat_at=past if (include_patrol and status == JobStatus.RUNNING.value) else None,
            last_execution_heartbeat_at=past if status == JobStatus.RUNNING.value else None,
        )
        db.add(job)
        db.commit()
        return int(job.id)
    finally:
        db.close()


def test_pool_checkout_overload_updates_disruption_state_only_for_overload_failures():
    assert recent_liveness_disruption(now_mono=100.0) is None

    # Generic error does not trigger overload deferral
    _record_pool_checkout("async", 0.5, "error")
    assert recent_liveness_disruption(now_mono=100.0) is None

    # Timeout and slots_exhausted trigger overload state
    _record_pool_checkout("async", 2.0, "timeout")
    info = recent_liveness_disruption()
    assert info is not None and info[1] == "pool_timeout"

    reset_disruption_state_for_tests()
    _record_pool_checkout("sync", 0.2, "slots_exhausted")
    info = recent_liveness_disruption()
    assert info is not None and info[1] == "pool_slots_exhausted"


def test_should_defer_picks_most_recent_disruption_window():
    record_control_plane_scheduler_started(now_mono=100.0)
    record_db_overload("pool_timeout", now_mono=250.0)

    defer, age, src = should_defer_liveness_check(120.0, now_mono=300.0)
    assert defer is True
    assert age == pytest.approx(50.0)
    assert src == "pool_timeout"

    defer2, age2, _ = should_defer_liveness_check(120.0, now_mono=380.0)
    assert defer2 is False
    assert age2 == pytest.approx(130.0)


def test_recycler_defers_patrol_stall_during_db_overload_and_resumes_after_grace(monkeypatch):
    """#4253: 30s patrol job missed heartbeats during DB 503 overload stays RUNNING within grace, then flips UNKNOWN."""
    job_id = _seed_job_for_overload_test(
        status=JobStatus.RUNNING.value,
        interval_seconds=30,
        age_seconds=120,  # > 30*3=90s threshold
        execution_state="PATROL_SLEEP",
        include_patrol=True,
    )
    record_db_overload("pool_timeout", now_mono=1000.0)

    # 30s after overload clears (< 120s grace): must NOT false-kill to UNKNOWN
    monkeypatch.setattr(
        recycler,
        "recent_liveness_disruption",
        lambda: recent_liveness_disruption(now_mono=1030.0),
    )
    recycler.recycle_once()

    db = SessionLocal()
    try:
        j = db.get(JobInstance, job_id)
        assert j is not None and j.status == JobStatus.RUNNING.value
    finally:
        db.close()

    # 125s after overload clears (>= 120s grace): genuinely stalled job flips UNKNOWN
    monkeypatch.setattr(
        recycler,
        "recent_liveness_disruption",
        lambda: recent_liveness_disruption(now_mono=1125.0),
    )
    recycler.recycle_once()

    db2 = SessionLocal()
    try:
        j2 = db2.get(JobInstance, job_id)
        assert j2 is not None and j2.status == JobStatus.UNKNOWN.value
        assert "patrol_stall" in (j2.status_reason or "")
    finally:
        db2.close()


def test_recycler_defers_running_and_pending_timeouts_during_startup_reconnect_window(monkeypatch):
    """#4253: control-plane restart reconnect window defers RUNNING and PENDING timeouts, then resumes."""
    running_job_id = _seed_job_for_overload_test(
        status=JobStatus.RUNNING.value,
        age_seconds=1200,  # > 900s running timeout
        execution_state="EXECUTING_STEP",
        include_patrol=False,
    )
    pending_job_id = _seed_job_for_overload_test(
        status=JobStatus.PENDING.value,
        age_seconds=200,  # > 120s dispatched timeout
        execution_state=None,
        include_patrol=False,
    )
    record_control_plane_scheduler_started(now_mono=500.0)

    # 60s after scheduler startup: both stay intact
    monkeypatch.setattr(
        recycler,
        "recent_liveness_disruption",
        lambda: recent_liveness_disruption(now_mono=560.0),
    )
    recycler.recycle_once()

    db = SessionLocal()
    try:
        assert db.get(JobInstance, running_job_id).status == JobStatus.RUNNING.value
        assert db.get(JobInstance, pending_job_id).status == JobStatus.PENDING.value
    finally:
        db.close()

    # 185s after startup (>= 180s running grace & >= 120s pending grace): genuine timeouts fire
    monkeypatch.setattr(
        recycler,
        "recent_liveness_disruption",
        lambda: recent_liveness_disruption(now_mono=685.0),
    )
    recycler.recycle_once()

    db2 = SessionLocal()
    try:
        assert db2.get(JobInstance, running_job_id).status == JobStatus.UNKNOWN.value
        assert db2.get(JobInstance, pending_job_id).status == JobStatus.FAILED.value
    finally:
        db2.close()
