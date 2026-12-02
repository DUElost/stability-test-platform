"""ADR-0069 U4 — 刷机通道控制面-Agent-回收器-投影端到端验收测试（#4276 §3）。"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("DATABASE_URL", "").startswith("sqlite"),
    reason="端到端认领/回收/投影验收需要 PostgreSQL",
)

from backend.agent.critical_section import CriticalSectionGate  # noqa: E402
from backend.agent.operation_scheduler import OperationScheduler  # noqa: E402
from backend.agent.pipeline_engine import PipelineEngine, StepResult  # noqa: E402
from backend.core.database import AsyncSessionLocal, SessionLocal, async_engine  # noqa: E402
from backend.core.job_timeout_config import DISPATCHED_TIMEOUT_SECONDS, HOST_HEARTBEAT_TIMEOUT_SECONDS  # noqa: E402
from backend.core.settings.scheduler import reset_scheduler_settings_cache  # noqa: E402
from backend.models.device_lease import DeviceLease  # noqa: E402
from backend.models.enums import HostStatus, JobStatus, LeaseStatus  # noqa: E402
from backend.models.host import Device, Host  # noqa: E402
from backend.models.job import JobInstance  # noqa: E402
from backend.models.plan import Plan  # noqa: E402
from backend.models.plan_run import PlanRun, PlanRunHost  # noqa: E402
from backend.scheduler import recycler  # noqa: E402
from backend.services.agent_claim import claim_jobs_for_host  # noqa: E402
from backend.services.plan_run_abort import abort_plan_run  # noqa: E402
from backend.services.plan_run_devices import build_plan_run_devices  # noqa: E402


MTK_ADB_PIPELINE = {
    "lifecycle": {
        "timeout_seconds": 60,
        "init": [
            {"step_id": "pre", "action": "script:flash_preflight", "version": "1.0.8", "params": {}, "timeout_seconds": 10},
            {"step_id": "flash", "action": "script:flash_firmware", "version": "1.4.7", "params": {"trigger_mode": "adb_reboot"}, "timeout_seconds": 30, "atomic_group": "flash_delivery"},
            {"step_id": "oobe", "action": "script:oobe_skip", "version": "1.1.2", "params": {}, "timeout_seconds": 20, "atomic_group": "flash_delivery"},
            {"step_id": "root", "action": "script:ensure_root", "version": "1.0.0", "params": {}, "timeout_seconds": 10},
            {"step_id": "check", "action": "script:check_device", "version": "1.0.0", "params": {}, "timeout_seconds": 10},
        ],
        "teardown": [],
    }
}
UNISOC_PIPELINE = {
    "lifecycle": {
        "timeout_seconds": 60,
        "init": [
            {"step_id": "pre_u", "action": "script:flash_preflight_unisoc", "version": "1.0.0", "params": {}, "timeout_seconds": 10},
            {"step_id": "pre_chk", "action": "script:check_device", "version": "1.0.0", "params": {}, "timeout_seconds": 10},
            {"step_id": "flash_u", "action": "script:flash_firmware_unisoc", "version": "1.0.8", "params": {}, "timeout_seconds": 30},
            {"step_id": "oobe_u", "action": "script:oobe_skip", "version": "1.1.2", "params": {}, "timeout_seconds": 20},
        ],
        "teardown": [],
    }
}
UNISOC_BSL_PIPELINE = {
    "lifecycle": {
        "timeout_seconds": 60,
        "init": [
            {"step_id": "pre_chk", "action": "script:check_device", "version": "1.0.0", "params": {}, "timeout_seconds": 10},
            {"step_id": "flash_bsl", "action": "script:flash_firmware_unisoc_bsl", "version": "1.0.11", "params": {}, "timeout_seconds": 30},
            {"step_id": "oobe_bsl", "action": "script:oobe_skip", "version": "1.1.2", "params": {}, "timeout_seconds": 20},
        ],
        "teardown": [],
    }
}
VBUS_PIPELINE = {
    "lifecycle": {
        "timeout_seconds": 60,
        "init": [
            {"step_id": "flash_v", "action": "script:flash_firmware", "version": "1.4.7", "params": {"trigger_mode": "vbus_cycle"}, "timeout_seconds": 30},
            {"step_id": "oobe_v", "action": "script:oobe_skip", "version": "1.1.2", "params": {}, "timeout_seconds": 20},
        ],
        "teardown": [],
    }
}
MIXED_BARRIER_PIPELINE = {
    "lifecycle": {
        "timeout_seconds": 60,
        "init": [
            {"step_id": "flash", "action": "script:flash_firmware", "version": "1.4.7", "params": {"trigger_mode": "adb_reboot"}, "timeout_seconds": 30},
            {"step_id": "oobe", "action": "script:oobe_skip", "version": "1.1.2", "params": {}, "timeout_seconds": 20},
            {"step_id": "setup", "action": "script:monkey_setup", "version": "1.0.0", "params": {}, "timeout_seconds": 10},
        ],
        "patrol": {"interval_seconds": 60, "steps": [{"step_id": "p1", "action": "script:check_device", "version": "1.0.0", "params": {}, "timeout_seconds": 10}]},
        "teardown": [],
    }
}


@pytest.fixture
def e2e_env(db_session):
    created = {"jobs": [], "devices": [], "runs": [], "plans": [], "hosts": []}
    suffix = uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    host_id = f"e2e-lane-{suffix}"
    db = SessionLocal()
    db.add(
        Host(
            id=host_id,
            hostname=f"e2e-{suffix}",
            status=HostStatus.ONLINE.value,
            last_heartbeat=now,
            created_at=now,
        )
    )
    plan = Plan(name=f"e2e-{suffix}", description="adr0069 u4 e2e", created_by="pytest")
    db.add(plan)
    db.flush()
    created["hosts"].append(host_id)
    created["plans"].append(plan.id)
    db.commit()

    def create_run(*, device_count: int = 1) -> int:
        r = PlanRun(
            plan_id=plan.id,
            status="RUNNING",
            plan_snapshot={"plan_id": plan.id, "plan": {}, "steps": []},
            run_type="MANUAL",
            triggered_by="pytest",
        )
        db.add(r)
        db.flush()
        db.add(
            PlanRunHost(
                plan_run_id=r.id,
                host_id=host_id,
                device_count=device_count,
                coordinator_heartbeat_at=datetime.now(timezone.utc),
            )
        )
        created["runs"].append(r.id)
        db.commit()
        return r.id

    def add_job(
        *,
        run_id: int,
        pipeline: dict,
        online: bool = True,
        offset_s: int = 0,
        created_at: datetime | None = None,
    ) -> tuple[int, int]:
        idx = len(created["devices"])
        dev = Device(
            serial=f"E2E-{suffix}-{idx:02d}",
            host_id=host_id,
            tags=[],
            status="ONLINE" if online else "OFFLINE",
            adb_connected=online,
            adb_state="device" if online else "offline",
            created_at=now,
        )
        db.add(dev)
        db.flush()
        ts = (created_at or now) + timedelta(seconds=offset_s)
        job = JobInstance(
            plan_run_id=run_id,
            plan_id=plan.id,
            device_id=dev.id,
            host_id=host_id,
            status=JobStatus.PENDING.value,
            pipeline_def=pipeline,
            created_at=ts,
            updated_at=ts,
        )
        db.add(job)
        db.flush()
        created["devices"].append(dev.id)
        created["jobs"].append(job.id)
        db.commit()
        return dev.id, job.id

    yield host_id, plan.id, create_run, add_job, db
    reset_scheduler_settings_cache()
    db.rollback()
    db.query(DeviceLease).filter(DeviceLease.device_id.in_(created["devices"])).delete()
    db.query(PlanRunHost).filter(PlanRunHost.plan_run_id.in_(created["runs"])).delete()
    db.query(JobInstance).filter(JobInstance.id.in_(created["jobs"])).delete()
    db.query(PlanRun).filter(PlanRun.id.in_(created["runs"])).delete()
    db.query(Plan).filter(Plan.id.in_(created["plans"])).delete()
    db.query(Device).filter(Device.id.in_(created["devices"])).delete()
    db.query(Host).filter(Host.id.in_(created["hosts"])).delete()
    db.commit()
    db.close()


async def _claim_tick(host_id: str, *, capacity: int = 16, vbus_slots: int = 1, active_job_ids=None):
    await async_engine.dispose()
    async with AsyncSessionLocal() as adb:
        claimed, _ = await claim_jobs_for_host(
            adb,
            host_id,
            capacity,
            host_id,
            vbus_slots=vbus_slots,
            active_job_ids=active_job_ids,
        )
        return [j.id for j in claimed]


def _make_engine(scheduler: OperationScheduler, device_id: int, job_id: int) -> PipelineEngine:
    uploader = MagicMock()
    uploader.send.return_value = {"manual_action": None}
    mq = MagicMock()
    mq.connected = True
    engine = PipelineEngine(
        adb=MagicMock(),
        serial=f"S-{device_id}",
        run_id=job_id,
        log_dir="/tmp/test_logs",
        mq_producer=mq,
        api_url=None,
        is_aborted=lambda: False,
        patrol_heartbeat_uploader=uploader,
        operation_scheduler=scheduler,
        device_id=device_id,
    )
    engine._verify_device_lease = lambda: None
    engine._archive_logs = lambda: None
    engine._check_init_returns = lambda: StepResult(success=True)
    engine._execute_teardown_best_effort = lambda defs, **kw: StepResult(
        success=True, metadata={"teardown_status": "SUCCESS"}
    )
    return engine


@pytest.mark.asyncio(loop_scope="module")
async def test_15_device_mtk_batch_k1_projection_and_oobe_latency(e2e_env, monkeypatch):
    """ADR-0069 §3：同主机 15 台 MTK adb_reboot 压测、并发 OperationScheduler 干扰下 flash→oobe 零队列延迟与投影。"""
    host_id, _plan_id, create_run, add_job, db = e2e_env
    monkeypatch.setattr(recycler, "_fill_deferred_post_completions", lambda db_, cur: 0)
    monkeypatch.setattr(recycler, "_prune_steptrace_artifacts", lambda db_, cur: None)
    monkeypatch.setattr(recycler, "schedule_emit", lambda *a, **k: None)

    run_id = create_run(device_count=15)
    old_created = datetime.now(timezone.utc) - timedelta(seconds=DISPATCHED_TIMEOUT_SECONDS + 30)
    pairs = [
        add_job(run_id=run_id, pipeline=MTK_ADB_PIPELINE, online=True, offset_s=i, created_at=old_created)
        for i in range(15)
    ]

    # Queued devices must project pending_reason="flash_lane" before any claim.
    projection_initial = build_plan_run_devices(db, run_id)
    assert projection_initial.total == 15
    assert all(d.pending_reason == "flash_lane" for d in projection_initial.devices)

    scheduler = OperationScheduler(max_concurrent=5)
    flash_lock = threading.Lock()
    active_flash_locks = {"cur": 0, "peak": 0}
    stop_monkeys = threading.Event()

    def _monkey_noise(dev_id: int):
        while not stop_monkeys.is_set():
            with scheduler.acquire(dev_id, timeout=1.0):
                time.sleep(0.02)
            time.sleep(0.002)

    noise_threads = [
        threading.Thread(target=_monkey_noise, args=(9000 + idx,), daemon=True)
        for idx in range(4)
    ]
    for t in noise_threads:
        t.start()

    oobe_gaps_seconds: list[float] = []
    try:
        for expected_idx, (dev_id, job_id) in enumerate(pairs):
            claimed = await _claim_tick(host_id, capacity=16, vbus_slots=0)
            assert claimed == [job_id]

            # All remaining queued jobs stay PENDING + flash_lane; recycler must not kill them.
            recycler.recycle_once()
            db.expire_all()
            for _rem_dev, rem_job_id in pairs[expected_idx + 1 :]:
                assert db.get(JobInstance, rem_job_id).status == JobStatus.PENDING.value

            proj_mid = build_plan_run_devices(db, run_id)
            by_jid = {item.job_id: item for item in proj_mid.devices}
            assert by_jid[job_id].pending_reason is None
            for _rem_dev, rem_job_id in pairs[expected_idx + 1 :]:
                assert by_jid[rem_job_id].pending_reason == "flash_lane"

            engine = _make_engine(scheduler, dev_id, job_id)
            stamps: dict[str, float] = {}

            def _exec(
                phase,
                step,
                retry_attempt=0,
                suppress_success_trace=False,
                disarm_step=False,
                *,
                step_stamps: dict[str, float] = stamps,
            ):
                sid = step["step_id"]
                if sid == "flash":
                    assert flash_lock.acquire(blocking=False), "concurrent /tmp/stp-flash-firmware.lock violation"
                    try:
                        active_flash_locks["cur"] += 1
                        active_flash_locks["peak"] = max(active_flash_locks["peak"], active_flash_locks["cur"])
                        time.sleep(0.005)
                        step_stamps["flash_end"] = time.monotonic()
                    finally:
                        active_flash_locks["cur"] -= 1
                        flash_lock.release()
                elif sid == "oobe":
                    step_stamps["oobe_start"] = time.monotonic()
                return StepResult(success=True, exit_code=0, output="{}")

            engine._execute_step = _exec
            with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
                res = engine._execute_lifecycle({"lifecycle": MTK_ADB_PIPELINE["lifecycle"]})
            assert res.success is True
            gap = stamps["oobe_start"] - stamps["flash_end"]
            oobe_gaps_seconds.append(gap)
            assert gap < 5.0

            # Complete job & release lease -> brief ~host_has_running_job window; recycler defers within grace.
            finish_ts = datetime.now(timezone.utc)
            db.query(JobInstance).filter(JobInstance.id == job_id).update(
                {"status": JobStatus.COMPLETED.value, "ended_at": finish_ts}
            )
            db.query(DeviceLease).filter(DeviceLease.job_id == job_id).update({"status": LeaseStatus.RELEASED.value})
            db.commit()
            recycler.recycle_once()
            db.expire_all()
            if expected_idx + 1 < len(pairs):
                assert db.get(JobInstance, pairs[expected_idx + 1][1]).status == JobStatus.PENDING.value
    finally:
        stop_monkeys.set()
        for t in noise_threads:
            t.join(timeout=2.0)

    assert len(oobe_gaps_seconds) == 15
    assert max(oobe_gaps_seconds) < 0.5
    assert active_flash_locks["peak"] == 1
    assert scheduler._held == 0


@pytest.mark.asyncio(loop_scope="module")
async def test_multi_run_mixed_vendor_fifo_barrier_release_and_abort(e2e_env):
    """ADR-0069 §3：双 PlanRun、MTK/展锐/VBUS 混排 FIFO、混合计划过 barrier 提前放通道及 PENDING 取消直接终止。"""
    host_id, _plan_id, create_run, add_job, db = e2e_env
    run_a = create_run(device_count=3)
    run_b = create_run(device_count=2)

    _d1, j_mixed = add_job(run_id=run_a, pipeline=MIXED_BARRIER_PIPELINE, online=True, offset_s=0)
    _d2, j_unisoc = add_job(run_id=run_b, pipeline=UNISOC_PIPELINE, online=True, offset_s=1)
    _d3, j_vbus = add_job(run_id=run_a, pipeline=VBUS_PIPELINE, online=False, offset_s=2)
    _d4, j_bsl = add_job(run_id=run_b, pipeline=UNISOC_BSL_PIPELINE, online=True, offset_s=3)
    _d5, j_pending_abort = add_job(run_id=run_a, pipeline=MTK_ADB_PIPELINE, online=True, offset_s=4)

    # 1) Earliest FIFO is j_mixed; while RUNNING in init, blocks all others.
    assert await _claim_tick(host_id, capacity=10, vbus_slots=1) == [j_mixed]
    assert await _claim_tick(host_id, capacity=10, vbus_slots=1) == []

    # 2) Once j_mixed enters WAITING_BARRIER (after post-flash init steps), j_unisoc claims immediately!
    db.query(JobInstance).filter(JobInstance.id == j_mixed).update({"execution_state": "WAITING_BARRIER"})
    db.commit()
    assert await _claim_tick(host_id, capacity=10, vbus_slots=1) == [j_unisoc]

    # 3) Abort run_a: j_mixed (RUNNING with atomic/or plain running) gets abort flag; queued j_vbus & j_pending_abort go straight to ABORTED!
    abort_plan_run(run_a, db=db, triggered_by="pytest", reason="user_cancel")
    db.expire_all()
    assert db.get(JobInstance, j_vbus).status == JobStatus.ABORTED.value
    assert db.get(JobInstance, j_pending_abort).status == JobStatus.ABORTED.value

    # 4) Once j_unisoc reaches COMPLETED -> j_bsl enters cleanly; simulate claim drop redelivery counting in active_lanes.
    db.query(JobInstance).filter(JobInstance.id == j_unisoc).update(
        {"status": JobStatus.COMPLETED.value, "ended_at": datetime.now(timezone.utc)}
    )
    db.query(DeviceLease).filter(DeviceLease.job_id == j_unisoc).update({"status": LeaseStatus.RELEASED.value})
    db.commit()
    assert await _claim_tick(host_id, capacity=10, vbus_slots=1) == [j_bsl]
    _d6, j_after_bsl = add_job(run_id=run_b, pipeline=MTK_ADB_PIPELINE, online=True, offset_s=10)
    db.query(JobInstance).filter(JobInstance.id == j_bsl).update(
        {"started_at": datetime.now(timezone.utc) - timedelta(seconds=15)}
    )
    db.commit()
    # Missing j_bsl from active_job_ids triggers redelivery while keeping j_after_bsl blocked at K=1.
    assert await _claim_tick(host_id, capacity=10, vbus_slots=1, active_job_ids=[]) == [j_bsl]
    assert j_after_bsl != j_bsl


def test_atomic_group_drain_unknown_resume_and_host_offline_recycle(e2e_env, monkeypatch):
    """ADR-0069 §3：atomic_group 普通中止连续持槽收尾、UNKNOWN->RESUME 与主机失联后 recycler 正常收口。"""
    host_id, _plan_id, create_run, add_job, db = e2e_env
    monkeypatch.setattr(recycler, "_fill_deferred_post_completions", lambda db_, cur: 0)
    monkeypatch.setattr(recycler, "_prune_steptrace_artifacts", lambda db_, cur: None)
    monkeypatch.setattr(recycler, "schedule_emit", lambda *a, **k: None)

    run_id = create_run(device_count=2)
    stale_created = datetime.now(timezone.utc) - timedelta(seconds=DISPATCHED_TIMEOUT_SECONDS + 30)
    d1, j1 = add_job(run_id=run_id, pipeline=MTK_ADB_PIPELINE, online=True, created_at=stale_created)
    _d2, j2 = add_job(run_id=run_id, pipeline=MTK_ADB_PIPELINE, online=True, created_at=stale_created)

    scheduler = OperationScheduler(max_concurrent=1)
    engine = _make_engine(scheduler, d1, j1)
    gate = CriticalSectionGate(job_id=j1, http=None, fencing_token="tok")
    engine._critical_section = gate
    ran: list[str] = []

    def _exec_drain(phase, step, retry_attempt=0, suppress_success_trace=False, disarm_step=False):
        ran.append(step["step_id"])
        if step["step_id"] == "flash":
            gate.granted = True
            engine.cancel(force=False)
        return StepResult(success=True, exit_code=0, output="{}")

    engine._execute_step = _exec_drain
    with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
        res = engine._execute_lifecycle({"lifecycle": MTK_ADB_PIPELINE["lifecycle"]})
    assert res.success is True
    assert ran == ["pre", "flash", "oobe"]
    assert gate.atomic_group_completed is True
    assert scheduler._held == 0

    # UNKNOWN -> RESUME at patrol checkpoint skips init and avoids flash-lane permit hold.
    resume_engine = _make_engine(scheduler, d1, j1)
    resume_engine.set_patrol_cycle_resume({"cycle": 1, "failure_streak": 0})
    resume_phases: list[str] = []
    resume_engine._execute_step = lambda phase, step, **kw: (
        resume_phases.append(phase) or StepResult(success=True, metadata={"patrol_complete": True})
    )
    with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
        res_r = resume_engine._execute_lifecycle({"lifecycle": MIXED_BARRIER_PIPELINE["lifecycle"]})
    assert res_r.success is True
    assert "init" not in resume_phases
    assert scheduler._held == 0

    # Mark host heartbeat stale -> j2 must transition cleanly to FAILED (pending_timeout) in recycler!
    db.query(Host).filter(Host.id == host_id).update(
        {"last_heartbeat": datetime.now(timezone.utc) - timedelta(seconds=HOST_HEARTBEAT_TIMEOUT_SECONDS + 30)}
    )
    db.commit()
    recycler.recycle_once()
    db.expire_all()
    assert db.get(JobInstance, j2).status == JobStatus.FAILED.value
