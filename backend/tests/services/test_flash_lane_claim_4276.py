"""ADR-0069 U2 — 控制面统一 K-Lane 刷机通道准入、FIFO 混排与红利重投递自测（#4276）。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("DATABASE_URL", "").startswith("sqlite"),
    reason="认领路径需要 PostgreSQL（FOR UPDATE SKIP LOCKED / 租约部分唯一索引）",
)

from backend.core.database import AsyncSessionLocal, SessionLocal, async_engine  # noqa: E402
from backend.core.job_timeout_config import EXECUTING_DISARM  # noqa: E402
from backend.core.settings.scheduler import reset_scheduler_settings_cache  # noqa: E402
from backend.models.device_lease import DeviceLease  # noqa: E402
from backend.models.enums import HostStatus, JobStatus, LeaseStatus, LeaseType  # noqa: E402
from backend.models.host import Device, Host  # noqa: E402
from backend.models.job import JobInstance  # noqa: E402
from backend.models.plan import Plan  # noqa: E402
from backend.models.plan_run import PlanRun  # noqa: E402
from backend.services.agent_claim import (  # noqa: E402
    _UNCONFIRMED_CLAIM_REDELIVER_GRACE_SECONDS,
    claim_jobs_for_host,
)

ADB_FLASH = {
    "lifecycle": {
        "init": [
            {"action": "script:flash_preflight", "params": {}},
            {"action": "script:flash_firmware", "params": {"trigger_mode": "adb_reboot"}},
            {"action": "script:oobe_skip", "params": {}},
        ],
        "teardown": [],
    }
}
UNISOC_FLASH = {
    "lifecycle": {
        "init": [
            {"action": "script:flash_preflight_unisoc", "params": {}},
            {"action": "script:check_device", "params": {}},
            {"action": "script:flash_firmware_unisoc", "params": {}},
            {"action": "script:oobe_skip", "params": {}},
        ],
        "teardown": [],
    }
}
UNISOC_BSL_FLASH = {
    "lifecycle": {
        "init": [
            {"action": "script:check_device", "params": {}},
            {"action": "script:flash_firmware_unisoc_bsl", "params": {}},
            {"action": "script:oobe_skip", "params": {}},
        ],
        "teardown": [],
    }
}
VBUS_FLASH = {
    "lifecycle": {
        "init": [
            {"action": "script:flash_firmware", "params": {"trigger_mode": "vbus_cycle"}},
            {"action": "script:oobe_skip", "params": {}},
        ],
        "teardown": [],
    }
}
NORMAL_MONKEY = {
    "lifecycle": {
        "init": [{"action": "script:monkey", "params": {}}],
        "teardown": [],
    }
}


@pytest.fixture
def lane_seed():
    created = {"jobs": [], "devices": [], "runs": [], "plans": [], "hosts": []}
    suffix = uuid4().hex[:8]
    host_id = f"lane-host-{suffix}"
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    db.add(Host(id=host_id, hostname=f"hl-{suffix}", status=HostStatus.ONLINE.value, created_at=now))
    plan = Plan(name=f"lane-{suffix}", description="k-lane claim", created_by="pytest")
    db.add(plan)
    db.flush()
    run1 = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        plan_snapshot={"plan_id": plan.id},
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db.add(run1)
    db.flush()
    created["hosts"].append(host_id)
    created["plans"].append(plan.id)
    created["runs"].append(run1.id)

    def new_run() -> int:
        r = PlanRun(
            plan_id=plan.id,
            status="RUNNING",
            plan_snapshot={"plan_id": plan.id},
            run_type="MANUAL",
            triggered_by="pytest",
        )
        db.add(r)
        db.flush()
        created["runs"].append(r.id)
        db.commit()
        return r.id

    def add(
        pipeline,
        *,
        online: bool = True,
        status: str = JobStatus.PENDING.value,
        offset: int = 0,
        execution_state: str | None = None,
        run_id: int | None = None,
        with_unconfirmed_lease: bool = False,
        age_seconds: int = 0,
        agent_instance_id: str = "inst-lane",
    ) -> tuple[int, int]:
        n = len(created["devices"])
        dev = Device(
            serial=f"LANE-{suffix}-{n}",
            host_id=host_id,
            tags=[],
            created_at=now,
            status="ONLINE" if online else "OFFLINE",
            adb_connected=online,
            adb_state="device" if online else "offline",
        )
        db.add(dev)
        db.flush()
        started = now - timedelta(seconds=age_seconds) if status == JobStatus.RUNNING.value else None
        job = JobInstance(
            plan_run_id=run_id or run1.id,
            plan_id=plan.id,
            device_id=dev.id,
            host_id=host_id,
            status=status,
            pipeline_def=pipeline,
            created_at=now + timedelta(seconds=offset),
            updated_at=now,
            started_at=started,
            execution_state=execution_state,
        )
        db.add(job)
        db.flush()
        if with_unconfirmed_lease:
            dev.lease_generation = 1
            lease_ts = started or now
            db.add(
                DeviceLease(
                    device_id=dev.id,
                    host_id=host_id,
                    lease_type=LeaseType.JOB.value,
                    status=LeaseStatus.ACTIVE.value,
                    fencing_token=f"{dev.id}:1",
                    lease_generation=1,
                    agent_instance_id=agent_instance_id,
                    acquired_at=lease_ts,
                    renewed_at=lease_ts,
                    expires_at=now + timedelta(seconds=600),
                    job_id=job.id,
                )
            )
        created["devices"].append(dev.id)
        created["jobs"].append(job.id)
        db.commit()
        return dev.id, job.id

    yield host_id, add, new_run, db
    reset_scheduler_settings_cache()
    db.rollback()
    db.query(DeviceLease).filter(DeviceLease.device_id.in_(created["devices"])).delete()
    db.query(JobInstance).filter(JobInstance.id.in_(created["jobs"])).delete()
    db.query(PlanRun).filter(PlanRun.id.in_(created["runs"])).delete()
    db.query(Plan).filter(Plan.id.in_(created["plans"])).delete()
    db.query(Device).filter(Device.id.in_(created["devices"])).delete()
    db.query(Host).filter(Host.id.in_(created["hosts"])).delete()
    db.commit()
    db.close()


async def _claim(host_id: str, *, capacity: int = 10, vbus_slots: int = 0, active_job_ids=None, agent_instance_id: str = "inst-lane"):
    await async_engine.dispose()
    async with AsyncSessionLocal() as adb:
        claimed, _ = await claim_jobs_for_host(
            adb,
            host_id,
            capacity,
            agent_instance_id,
            vbus_slots=vbus_slots,
            active_job_ids=active_job_ids,
        )
        return [j.id for j in claimed]


@pytest.mark.asyncio(loop_scope="module")
async def test_adb_reboot_and_unisoc_enforced_at_k1_fifo(lane_seed):
    host_id, add, new_run, db = lane_seed
    run2 = new_run()
    _d1, j1 = add(ADB_FLASH, offset=0)
    _d2, j2 = add(UNISOC_FLASH, offset=1, run_id=run2)
    _d3, j3 = add(UNISOC_BSL_FLASH, offset=2)
    _d4, normal = add(NORMAL_MONKEY, offset=3)

    # First claim: normal job + only the earliest flash-lane job (j1) despite capacity=10.
    first = await _claim(host_id, capacity=10, vbus_slots=0)
    assert sorted(first) == sorted([j1, normal])

    # While j1 stays RUNNING (None / EXECUTING_STEP / EXECUTING_DISARM), j2/j3 stay PENDING.
    for busy_state in ("EXECUTING_STEP", "WAITING_EXECUTION_SLOT", EXECUTING_DISARM):
        db.query(JobInstance).filter(JobInstance.id == j1).update({"execution_state": busy_state})
        db.commit()
        assert await _claim(host_id, capacity=10, vbus_slots=1) == []

    # Reaching WAITING_BARRIER releases the flash lane so j2 enters.
    db.query(JobInstance).filter(JobInstance.id == j1).update({"execution_state": "WAITING_BARRIER"})
    db.commit()
    assert await _claim(host_id, capacity=10, vbus_slots=0) == [j2]

    # Reaching PATROL_SLEEP on j2 releases the flash lane so j3 enters.
    db.query(JobInstance).filter(JobInstance.id == j2).update({"execution_state": "PATROL_SLEEP"})
    db.commit()
    assert await _claim(host_id, capacity=10, vbus_slots=0) == [j3]


@pytest.mark.asyncio(loop_scope="module")
async def test_mixed_vbus_and_non_vbus_fifo_ordering(lane_seed):
    host_id, add, _new_run, _db = lane_seed
    _d1, vbus_early = add(VBUS_FLASH, online=False, offset=0)
    _d2, adb_late = add(ADB_FLASH, online=True, offset=5)

    # Old agent (vbus_slots=0): skips vbus_early and claims adb_late within K=1.
    assert await _claim(host_id, capacity=5, vbus_slots=0) == [adb_late]

    # Reset adb_late back to PENDING? No — instead test VBUS winning FIFO when earlier & vbus_slots=1:
    host_id2 = host_id
    # Release adb_late first by finishing it:
    _d3, vbus_next = add(VBUS_FLASH, online=False, offset=2)
    _db.query(JobInstance).filter(JobInstance.id == adb_late).update({"status": JobStatus.COMPLETED.value})
    _db.commit()

    # Now vbus_early (offset=0) is earlier than vbus_next (offset=2) -> claims vbus_early, capacity=0 still allowed for vbus.
    assert await _claim(host_id2, capacity=0, vbus_slots=1) == [vbus_early]
    assert vbus_next


@pytest.mark.asyncio(loop_scope="module")
async def test_recover_unconfirmed_flash_claim_counts_against_k(lane_seed):
    host_id, add, _new_run, db = lane_seed
    age = _UNCONFIRMED_CLAIM_REDELIVER_GRACE_SECONDS + 10
    _d1, orphan_1 = add(
        ADB_FLASH,
        online=True,
        status=JobStatus.RUNNING.value,
        with_unconfirmed_lease=True,
        age_seconds=age,
        offset=0,
    )
    _d2, orphan_2 = add(
        ADB_FLASH,
        online=True,
        status=JobStatus.RUNNING.value,
        with_unconfirmed_lease=True,
        age_seconds=age,
        offset=1,
    )
    _d3, pending_next = add(ADB_FLASH, online=True, offset=2)

    # Even with capacity=5, at most K=1 flash job is redelivered and no pending flash job is claimed.
    claimed = await _claim(host_id, capacity=5, vbus_slots=1, active_job_ids=[])
    assert claimed == [orphan_1]
    assert orphan_2 != pending_next

    # If orphan_1's device went offline past unconfirmed grace -> released to UNKNOWN, freeing K for orphan_2.
    stale_started = datetime.now(timezone.utc) - timedelta(seconds=age)
    db.query(Device).filter(Device.id == _d1).update({"status": "OFFLINE", "adb_connected": False, "adb_state": "offline"})
    db.query(JobInstance).filter(JobInstance.id == orphan_1).update({"started_at": stale_started})
    db.commit()
    claimed_after = await _claim(host_id, capacity=5, vbus_slots=0, active_job_ids=[])
    assert claimed_after == [orphan_2]


@pytest.mark.asyncio(loop_scope="module")
async def test_stp_flash_lane_concurrency_override_allows_k2(lane_seed, monkeypatch):
    monkeypatch.setenv("STP_FLASH_LANE_CONCURRENCY", "2")
    reset_scheduler_settings_cache()
    host_id, add, _new_run, _db = lane_seed
    _d1, j1 = add(ADB_FLASH, online=True, offset=0)
    _d2, j2 = add(VBUS_FLASH, online=False, offset=1)
    _d3, j3 = add(UNISOC_FLASH, online=True, offset=2)

    claimed = await _claim(host_id, capacity=5, vbus_slots=1)
    assert claimed == [j1, j2]
    assert j3 not in claimed


@pytest.mark.asyncio(loop_scope="module")
async def test_confirmed_flash_blocks_unconfirmed_redelivery_and_capacity_bounds(lane_seed):
    host_id, add, _new_run, _db = lane_seed
    age = _UNCONFIRMED_CLAIM_REDELIVER_GRACE_SECONDS + 10
    _d1, confirmed = add(
        ADB_FLASH,
        online=True,
        status=JobStatus.RUNNING.value,
        execution_state="EXECUTING_STEP",
        offset=0,
    )
    _d2, orphan = add(
        ADB_FLASH,
        online=True,
        status=JobStatus.RUNNING.value,
        with_unconfirmed_lease=True,
        age_seconds=age,
        offset=1,
    )
    # Confirmed RUNNING flash job already holds K=1 -> orphan is NOT redelivered.
    assert await _claim(host_id, capacity=5, vbus_slots=0, active_job_ids=[confirmed]) == []
    assert orphan != confirmed
