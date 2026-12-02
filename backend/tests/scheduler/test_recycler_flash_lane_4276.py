"""ADR-0069 U2 — #3976 刷机通道交接宽限期（recycler 加合推迟）测试（#4276）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from backend.core.database import SessionLocal
from backend.core.job_timeout_config import (
    DISPATCHED_TIMEOUT_SECONDS,
    HOST_HEARTBEAT_TIMEOUT_SECONDS,
)
from backend.core.settings.scheduler import reset_scheduler_settings_cache
from backend.models.enums import HostStatus, JobStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunHost
from backend.scheduler import recycler

FLASH_PIPELINE = {
    "lifecycle": {
        "init": [
            {"action": "script:flash_preflight", "params": {}},
            {"action": "script:flash_firmware", "params": {"trigger_mode": "adb_reboot"}},
            {"action": "script:oobe_skip", "params": {}},
        ],
        "teardown": [],
    }
}
NORMAL_PIPELINE = {
    "lifecycle": {
        "init": [{"action": "script:monkey", "params": {}}],
        "teardown": [],
    }
}


@pytest.fixture(autouse=True)
def _reset_db(db_session):
    yield
    reset_scheduler_settings_cache()


def _setup_recycler_mocks(monkeypatch):
    monkeypatch.setattr(recycler, "_fill_deferred_post_completions", lambda db, current: 0)
    monkeypatch.setattr(recycler, "_prune_steptrace_artifacts", lambda db, current: None)
    monkeypatch.setattr(recycler, "schedule_emit", lambda *args, **kwargs: None)


def _seed_host(
    *,
    host_status: str = HostStatus.ONLINE.value,
    last_heartbeat: datetime | None = None,
    retired_at: datetime | None = None,
):
    now = datetime.now(timezone.utc)
    suffix = uuid4().hex[:8]
    host_id = f"rfl-host-{suffix}"
    db = SessionLocal()
    host = Host(
        id=host_id,
        hostname=f"rh-{suffix}",
        status=host_status,
        last_heartbeat=last_heartbeat,
        retired_at=retired_at,
        created_at=now,
    )
    plan = Plan(name=f"rfl-{suffix}", description="recycler flash lane", created_by="pytest")
    db.add(host)
    db.add(plan)
    db.flush()
    run = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        plan_snapshot={"plan_id": plan.id},
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db.add(run)
    db.flush()
    plan_id = plan.id
    run_id = run.id
    db.commit()
    db.close()
    return host_id, plan_id, run_id


def _add_job(
    *,
    host_id: str,
    plan_id: int,
    run_id: int,
    pipeline: dict,
    status: str = JobStatus.PENDING.value,
    created_at: datetime,
    ended_at: datetime | None = None,
    last_progress_at: datetime | None = None,
    execution_state: str | None = None,
) -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    dev = Device(
        serial=f"RFL-{uuid4().hex[:8]}",
        host_id=host_id,
        status="ONLINE",
        tags=[],
        created_at=now,
        adb_connected=True,
        adb_state="device",
    )
    db.add(dev)
    db.flush()
    job = JobInstance(
        plan_run_id=run_id,
        plan_id=plan_id,
        device_id=dev.id,
        host_id=host_id,
        status=status,
        pipeline_def=pipeline,
        created_at=created_at,
        updated_at=now,
        ended_at=ended_at,
        last_progress_at=last_progress_at,
        execution_state=execution_state,
    )
    db.add(job)
    db.commit()
    jid, did = job.id, dev.id
    db.close()
    return jid, did


def _cleanup(host_id: str, plan_id: int, run_id: int, device_ids: list[int], job_ids: list[int]):
    db = SessionLocal()
    db.query(PlanRunHost).filter(PlanRunHost.plan_run_id == run_id).delete()
    db.query(JobInstance).filter(JobInstance.id.in_(job_ids)).delete()
    db.query(PlanRun).filter(PlanRun.id == run_id).delete()
    db.query(Plan).filter(Plan.id == plan_id).delete()
    db.query(Device).filter(Device.id.in_(device_ids)).delete()
    db.query(Host).filter(Host.id == host_id).delete()
    db.commit()
    db.close()


def test_host_has_running_job_protects_waiting_barrier_and_patrol_sleep(monkeypatch):
    _setup_recycler_mocks(monkeypatch)
    now = datetime.now(timezone.utc)
    old_created = now - timedelta(seconds=DISPATCHED_TIMEOUT_SECONDS + 3600)
    # Host heartbeat stale would disallow handoff grace, proving host_has_running_job itself protects!
    host_id, plan_id, run_id = _seed_host(last_heartbeat=now - timedelta(hours=1))
    pending_id, d1 = _add_job(
        host_id=host_id,
        plan_id=plan_id,
        run_id=run_id,
        pipeline=FLASH_PIPELINE,
        status=JobStatus.PENDING.value,
        created_at=old_created,
    )
    running_id, d2 = _add_job(
        host_id=host_id,
        plan_id=plan_id,
        run_id=run_id,
        pipeline=FLASH_PIPELINE,
        status=JobStatus.RUNNING.value,
        created_at=old_created,
        execution_state="WAITING_BARRIER",
    )
    db = SessionLocal()
    try:
        db.add(
            PlanRunHost(
                plan_run_id=run_id,
                host_id=host_id,
                device_count=2,
                coordinator_heartbeat_at=now,
            )
        )
        db.commit()
    finally:
        db.close()
    try:
        recycler.recycle_once()
        db = SessionLocal()
        try:
            assert db.get(JobInstance, pending_id).status == JobStatus.PENDING.value
        finally:
            db.close()

        db = SessionLocal()
        try:
            db.query(JobInstance).filter(JobInstance.id == running_id).update({"execution_state": "PATROL_SLEEP"})
            db.commit()
        finally:
            db.close()

        recycler.recycle_once()
        db = SessionLocal()
        try:
            assert db.get(JobInstance, pending_id).status == JobStatus.PENDING.value
        finally:
            db.close()
    finally:
        _cleanup(host_id, plan_id, run_id, [d1, d2], [pending_id, running_id])


def test_handoff_grace_defers_after_terminal_ended_or_progress_and_expires(monkeypatch):
    _setup_recycler_mocks(monkeypatch)
    monkeypatch.setenv("FLASH_LANE_HANDOFF_GRACE_SECONDS", "180")
    reset_scheduler_settings_cache()

    now = datetime.now(timezone.utc)
    old_created = now - timedelta(seconds=DISPATCHED_TIMEOUT_SECONDS + 300)
    host_id, plan_id, run_id = _seed_host(last_heartbeat=now - timedelta(seconds=10))
    pending_flash, d1 = _add_job(
        host_id=host_id,
        plan_id=plan_id,
        run_id=run_id,
        pipeline=FLASH_PIPELINE,
        status=JobStatus.PENDING.value,
        created_at=old_created,
    )
    # Normal non-flash job on same host (~host_has_running_job) must NOT be deferred by flash handoff grace.
    pending_normal, d2 = _add_job(
        host_id=host_id,
        plan_id=plan_id,
        run_id=run_id,
        pipeline=NORMAL_PIPELINE,
        status=JobStatus.PENDING.value,
        created_at=old_created,
    )
    finished_flash, d3 = _add_job(
        host_id=host_id,
        plan_id=plan_id,
        run_id=run_id,
        pipeline=FLASH_PIPELINE,
        status=JobStatus.COMPLETED.value,
        created_at=old_created,
        ended_at=now - timedelta(seconds=60),
    )
    try:
        recycler.recycle_once()
        db = SessionLocal()
        try:
            assert db.get(JobInstance, pending_flash).status == JobStatus.PENDING.value
            assert db.get(JobInstance, pending_normal).status == JobStatus.FAILED.value
        finally:
            db.close()

        # Fallback to last_progress_at when ended_at is None: still within 180s -> stays PENDING.
        db = SessionLocal()
        try:
            db.query(JobInstance).filter(JobInstance.id == finished_flash).update(
                {"ended_at": None, "last_progress_at": now - timedelta(seconds=90)}
            )
            db.commit()
        finally:
            db.close()
        recycler.recycle_once()
        db = SessionLocal()
        try:
            assert db.get(JobInstance, pending_flash).status == JobStatus.PENDING.value
        finally:
            db.close()

        # Once past grace window (181s+) -> expires to FAILED.
        db = SessionLocal()
        try:
            db.query(JobInstance).filter(JobInstance.id == finished_flash).update(
                {"ended_at": now - timedelta(seconds=200), "last_progress_at": None}
            )
            db.commit()
        finally:
            db.close()
        recycler.recycle_once()
        db = SessionLocal()
        try:
            assert db.get(JobInstance, pending_flash).status == JobStatus.FAILED.value
        finally:
            db.close()
    finally:
        _cleanup(
            host_id,
            plan_id,
            run_id,
            [d1, d2, d3],
            [pending_flash, pending_normal, finished_flash],
        )


def test_handoff_grace_no_terminal_uses_earliest_pending_and_host_offline_expires(monkeypatch):
    _setup_recycler_mocks(monkeypatch)
    monkeypatch.setenv("FLASH_LANE_HANDOFF_GRACE_SECONDS", "180")
    reset_scheduler_settings_cache()

    now = datetime.now(timezone.utc)
    # Between DISPATCHED_TIMEOUT (120s) and grace (180s): deferred when host online & fresh.
    within_grace_created = now - timedelta(seconds=DISPATCHED_TIMEOUT_SECONDS + 20)
    host_id, plan_id, run_id = _seed_host(last_heartbeat=now - timedelta(seconds=5))
    j_within, d1 = _add_job(
        host_id=host_id,
        plan_id=plan_id,
        run_id=run_id,
        pipeline=FLASH_PIPELINE,
        status=JobStatus.PENDING.value,
        created_at=within_grace_created,
    )
    try:
        recycler.recycle_once()
        db = SessionLocal()
        try:
            assert db.get(JobInstance, j_within).status == JobStatus.PENDING.value
        finally:
            db.close()

        # Host heartbeat stale -> NO deferral, marks FAILED immediately even inside grace window!
        db = SessionLocal()
        try:
            db.query(Host).filter(Host.id == host_id).update(
                {"last_heartbeat": now - timedelta(seconds=HOST_HEARTBEAT_TIMEOUT_SECONDS + 10)}
            )
            db.commit()
        finally:
            db.close()
        recycler.recycle_once()
        db = SessionLocal()
        try:
            assert db.get(JobInstance, j_within).status == JobStatus.FAILED.value
        finally:
            db.close()
    finally:
        _cleanup(host_id, plan_id, run_id, [d1], [j_within])


def test_handoff_grace_no_terminal_expires_after_grace_and_drains_past_batch_size(monkeypatch):
    _setup_recycler_mocks(monkeypatch)
    monkeypatch.setenv("FLASH_LANE_HANDOFF_GRACE_SECONDS", "180")
    monkeypatch.setenv("RECYCLER_BATCH_SIZE", "1")
    reset_scheduler_settings_cache()

    now = datetime.now(timezone.utc)
    # Host A: fresh flash job with no terminal job (deferred via pending_skip_ids despite batch_size=1)
    host_a, plan_a, run_a = _seed_host(last_heartbeat=now - timedelta(seconds=5))
    j_defer, da1 = _add_job(
        host_id=host_a,
        plan_id=plan_a,
        run_id=run_a,
        pipeline=FLASH_PIPELINE,
        status=JobStatus.PENDING.value,
        created_at=now - timedelta(seconds=DISPATCHED_TIMEOUT_SECONDS + 20),
    )
    # Host B: flash job with no terminal job AND created_at past 180s grace (must NOT starve behind batch_size=1!)
    host_b, plan_b, run_b = _seed_host(last_heartbeat=now - timedelta(seconds=5))
    j_expired, db1 = _add_job(
        host_id=host_b,
        plan_id=plan_b,
        run_id=run_b,
        pipeline=FLASH_PIPELINE,
        status=JobStatus.PENDING.value,
        created_at=now - timedelta(seconds=220),
    )
    try:
        recycler.recycle_once()
        db = SessionLocal()
        try:
            assert db.get(JobInstance, j_defer).status == JobStatus.PENDING.value
            assert db.get(JobInstance, j_expired).status == JobStatus.FAILED.value
        finally:
            db.close()
    finally:
        _cleanup(host_a, plan_a, run_a, [da1], [j_defer])
        _cleanup(host_b, plan_b, run_b, [db1], [j_expired])
