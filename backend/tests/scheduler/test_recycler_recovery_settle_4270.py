"""Regression tests for #4270: recycler settles for 60s after recovery_resume_unknown before re-killing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from backend.core.database import SessionLocal
from backend.models.enums import HostStatus, JobStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun
from backend.scheduler import recycler


def _seed_resurrected_job(db_session, *, updated_age_seconds: int) -> int:
    suffix = uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    stale = now - timedelta(seconds=1500)
    resumed_at = now - timedelta(seconds=updated_age_seconds)

    db = SessionLocal()
    try:
        host = Host(
            id=f"rec-set-{suffix}",
            hostname=f"rec-set-{suffix}",
            status=HostStatus.ONLINE.value,
            last_heartbeat=now,
            created_at=stale,
        )
        device = Device(
            serial=f"ser-set-{suffix}",
            host_id=host.id,
            model="TEST",
            platform="UNISOC",
            status="BUSY",
            tags=[],
            created_at=stale,
        )
        db.add_all([host, device])
        db.flush()

        plan = Plan(
            name=f"plan-set-{suffix}",
            description="pytest",
            created_by="pytest",
        )
        db.add(plan)
        db.flush()

        step = PlanStep(
            plan_id=plan.id,
            step_key="init_step",
            script_name="check_device",
            script_version="v1.0.0",
            stage="init",
            sort_order=0,
        )
        db.add(step)
        db.flush()

        run = PlanRun(
            plan_id=plan.id,
            status="RUNNING",
            plan_snapshot={"name": plan.name, "plan_id": plan.id},
            triggered_by="pytest",
            started_at=stale,
            run_type="MANUAL",
        )
        db.add(run)
        db.flush()

        job = JobInstance(
            plan_run_id=run.id,
            plan_id=plan.id,
            device_id=device.id,
            host_id=host.id,
            status=JobStatus.RUNNING.value,
            status_reason="recovery_resume_unknown",
            execution_state="EXECUTING_STEP",
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            started_at=stale,
            created_at=stale,
            updated_at=resumed_at,
            last_execution_heartbeat_at=stale,
        )
        db.add(job)
        db.commit()
        return int(job.id)
    finally:
        db.close()


def test_recycler_defers_rekill_within_recovery_settle_window_then_kills(db_session):
    settling_job_id = _seed_resurrected_job(db_session, updated_age_seconds=15)
    expired_settle_job_id = _seed_resurrected_job(db_session, updated_age_seconds=75)

    recycler.recycle_once()

    db = SessionLocal()
    try:
        settling = db.get(JobInstance, settling_job_id)
        expired = db.get(JobInstance, expired_settle_job_id)
        assert settling is not None and settling.status == JobStatus.RUNNING.value
        assert expired is not None and expired.status == JobStatus.UNKNOWN.value
        assert "running_timeout" in (expired.status_reason or "")
    finally:
        db.close()
