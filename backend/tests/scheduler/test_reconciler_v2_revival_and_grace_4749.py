"""#4749 Unit 1：device_lease_reconciler 启动/过载冷静期与 V2 NATS-First 豁免测试。

覆盖：
- 120s 启动/DB 过载冷静期内暂缓 RUNNING→UNKNOWN、UNKNOWN→FAILED、V2 PENDING→FAILED，
  但孤儿租约、D5 已终态租约、显式 abort reaper、claim_unconfirmed 不暂缓；
- 超过 120s 冷静期后过期且无新鲜 KV 的作业正常收敛；
- 冷静期外 V2 判死前 NATS KV 新鲜度豁免 + 锁内二次复核，配合 V2LeaseRenewer 复活零误杀；
- NATS 不可用/超时/异常 fail-closed、UNKNOWN 绝不豁免、纯 V1 零 NATS 调用。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
import time
from typing import Any, Optional
import uuid

import pytest
from nats.js.errors import NotFoundError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.core.database import normalize_async_database_url
from backend.core.db_overload_state import (
    record_control_plane_scheduler_started,
    record_db_overload,
    reset_disruption_state_for_tests,
    should_defer_liveness_check,
)
from backend.core.job_timeout_config import ABORT_ACK_GRACE_SECONDS
from backend.core.nats_bus import KV_JOB_PROGRESS
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import reset_v2_infra_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.enums import HostStatus, JobStatus, LeaseStatus, LeaseType
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.scheduler import device_lease_reconciler as reconciler_mod
from backend.services.v2_lease_renewer import V2LeaseRenewer

PIPELINE_DEF = {"lifecycle": {"init": [], "patrol": [], "teardown": []}}


@pytest.fixture(autouse=True)
def _reset_disruption_state():
    reset_disruption_state_for_tests()
    reset_v2_infra_settings_cache()
    yield
    reset_v2_infra_settings_cache()
    reset_disruption_state_for_tests()


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


class _FakeRawMsg:
    def __init__(self, *, data: bytes, time_dt: datetime, headers: Optional[dict] = None):
        self.data = data
        self.time = time_dt
        self.headers = headers or {}


class _FakeJetStream:
    def __init__(self) -> None:
        self.messages: dict[str, _FakeRawMsg] = {}
        self.calls: list[str] = []
        self.error: Optional[BaseException] = None
        self.hang = False

    async def get_msg(self, bucket: str, *, subject: str):
        self.calls.append(subject)
        if self.hang:
            await asyncio.sleep(60)
        if self.error is not None:
            raise self.error
        msg = self.messages.get(subject)
        if msg is None:
            raise NotFoundError()
        return msg


class _FakeBus:
    def __init__(self) -> None:
        self.is_connected = True
        self.jetstream = _FakeJetStream()


def _put_progress(
    bus: _FakeBus,
    job_id: int,
    *,
    epoch: int = 1,
    token: int = 3,
    server_age_seconds: float = 0.0,
    outcome: int = agent_v2_pb2.STAGE_OUTCOME_RUNNING,
) -> None:
    now = datetime.now(timezone.utc)
    ev = agent_v2_pb2.StageProgressEvent(
        job_id=int(job_id),
        device_serial="SER-4749",
        execution_epoch=int(epoch),
        lease_fencing_token=int(token),
        stage=agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST,
        step_id="step-1",
        outcome=int(outcome),
        emitted_at_unix_ms=int(now.timestamp() * 1000),
    )
    subject = f"$KV.{KV_JOB_PROGRESS}.job.{job_id}"
    bus.jetstream.messages[subject] = _FakeRawMsg(
        data=ev.SerializeToString(),
        time_dt=now - timedelta(seconds=server_age_seconds),
    )


async def _seed_job(
    factory: async_sessionmaker[AsyncSession],
    *,
    status: str = JobStatus.RUNNING.value,
    is_v2: bool = True,
    with_lease: bool = True,
    orphan_lease: bool = False,
    lease_type: str = LeaseType.JOB.value,
    lease_status: str = LeaseStatus.ACTIVE.value,
    lease_generation: int = 3,
    lease_expires_delta: float = -60.0,
    lease_renewed_age: int = 400,
    execution_epoch: int = 1,
    stream_fencing_token: Optional[int] = None,
    stream_terminal_status: Optional[str] = None,
    ended_age: Optional[int] = None,
    status_reason: Optional[str] = None,
    abort_requested: bool = False,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:10]
    host_id = f"u1-host-{suffix}"
    serial = f"U1-SER-{suffix}"
    async with factory() as session:
        session.add(
            Host(
                id=host_id,
                hostname=host_id,
                status=HostStatus.ONLINE.value,
                last_heartbeat=now,
            )
        )
        device = Device(
            serial=serial,
            host_id=host_id,
            model="NX3",
            platform="MTK",
            status="BUSY",
            adb_connected=True,
            adb_state="device",
            lease_generation=lease_generation,
            last_seen=now,
        )
        session.add(device)
        await session.flush()

        job = None
        run = None
        if not orphan_lease:
            plan = Plan(name=f"u1-plan-{suffix}", timeout_seconds=3600)
            session.add(plan)
            await session.flush()
            run = PlanRun(
                plan_id=int(plan.id),
                status="RUNNING",
                run_type="MANUAL",
                plan_snapshot={"plan": {"name": plan.name}, "steps": []},
                started_at=now - timedelta(seconds=3600),
                total_job_count=1,
            )
            session.add(run)
            await session.flush()
            run.root_plan_run_id = int(run.id)

            job = JobInstance(
                plan_run_id=int(run.id),
                plan_id=int(plan.id),
                device_id=int(device.id),
                host_id=host_id,
                status=status,
                status_reason=status_reason,
                pipeline_def=PIPELINE_DEF,
                created_at=now - timedelta(seconds=3600),
                updated_at=now,
                started_at=now - timedelta(seconds=1800),
                ended_at=(
                    now - timedelta(seconds=ended_age)
                    if ended_age is not None else None
                ),
            )
            session.add(job)
            await session.flush()
            if abort_requested:
                abort_at = now - timedelta(seconds=int(ABORT_ACK_GRACE_SECONDS) + 60)
                run.run_context = {
                    "abort_requested": {
                        "at": abort_at.isoformat(),
                        "requested_job_ids": [int(job.id)],
                    }
                }

        lease = None
        if with_lease or orphan_lease:
            renewed_at = now - timedelta(seconds=lease_renewed_age)
            lease = DeviceLease(
                device_id=int(device.id),
                job_id=None if orphan_lease or job is None else int(job.id),
                host_id=host_id,
                lease_type=lease_type,
                status=lease_status,
                fencing_token=f"{device.id}:{lease_generation}:tok-{suffix}",
                lease_generation=lease_generation,
                agent_instance_id="agent-u1",
                acquired_at=renewed_at - timedelta(seconds=60),
                renewed_at=renewed_at,
                expires_at=now + timedelta(seconds=lease_expires_delta),
            )
            session.add(lease)
            await session.flush()

        if is_v2 and job is not None:
            session.add(
                V2JobStreamState(
                    job_id=int(job.id),
                    plan_run_id=int(run.id),
                    root_plan_run_id=int(run.root_plan_run_id or run.id),
                    host_id=host_id,
                    device_serial=serial,
                    platform="MTK",
                    execution_epoch=execution_epoch,
                    lease_fencing_token=int(
                        stream_fencing_token
                        if stream_fencing_token is not None
                        else lease_generation
                    ),
                    terminal_status=stream_terminal_status,
                    created_at=now,
                    updated_at=now,
                )
            )
        await session.commit()
        return {
            "host_id": host_id,
            "device_id": int(device.id),
            "job_id": int(job.id) if job is not None else None,
            "lease_id": int(lease.id) if lease is not None else None,
        }


async def _job_state(factory, job_id: int) -> tuple[str, Optional[str]]:
    async with factory() as session:
        job = await session.get(JobInstance, job_id)
        assert job is not None
        return job.status, job.status_reason


async def _lease_status(factory, lease_id: int) -> str:
    async with factory() as session:
        lease = await session.get(DeviceLease, lease_id)
        assert lease is not None
        return lease.status


# ── 1. 启动 / DB 过载 120s 冷静期 ─────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["startup", "overload"])
async def test_grace_defers_running_unknown_v2_pending_and_v1(
    async_db_factory, trigger, caplog,
):
    factory = async_db_factory
    s_run = await _seed_job(factory, status=JobStatus.RUNNING.value)
    s_v1_run = await _seed_job(
        factory, status=JobStatus.RUNNING.value, is_v2=False,
    )
    s_unk = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        ended_age=900,
        status_reason="unknown_grace_timeout",
    )
    s_pend = await _seed_job(factory, status=JobStatus.PENDING.value)

    bus = _FakeBus()
    for s in (s_run, s_unk, s_pend):
        _put_progress(bus, s["job_id"], epoch=1, token=3)

    if trigger == "startup":
        record_control_plane_scheduler_started()
    else:
        record_db_overload("pool_timeout")

    async with factory() as db:
        unknown, failed, terminal = await reconciler_mod._reconcile_expired_leases(
            db, nats_bus=bus,
        )
        await db.commit()
        stale_failed = await reconciler_mod._reconcile_stale_unknown_jobs(db)
        await db.commit()

    assert (unknown, failed, terminal) == (0, 0, 0)
    assert stale_failed == 0
    assert bus.jetstream.calls == [], "冷静期内不需要发起 KV 预检网络调用"

    for s, expected_status in (
        (s_run, JobStatus.RUNNING.value),
        (s_v1_run, JobStatus.RUNNING.value),
        (s_unk, JobStatus.UNKNOWN.value),
        (s_pend, JobStatus.PENDING.value),
    ):
        st, _ = await _job_state(factory, s["job_id"])
        assert st == expected_status
        assert await _lease_status(factory, s["lease_id"]) == LeaseStatus.ACTIVE.value


@pytest.mark.asyncio
async def test_grace_still_cleans_orphan_d5_and_aborted_and_claim_unconfirmed(
    async_db_factory, caplog,
):
    factory = async_db_factory
    s_orphan = await _seed_job(factory, orphan_lease=True, is_v2=False)
    s_d5 = await _seed_job(factory, status=JobStatus.COMPLETED.value)
    s_d5_unexpired = await _seed_job(
        factory, status=JobStatus.FAILED.value, lease_expires_delta=300.0,
    )
    s_abort = await _seed_job(
        factory,
        status=JobStatus.RUNNING.value,
        lease_expires_delta=300.0,
        abort_requested=True,
    )
    s_stale_grace = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        with_lease=False,
        ended_age=900,
        status_reason="unknown_grace_timeout",
    )
    s_unconfirmed = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        with_lease=False,
        ended_age=10,
        status_reason="claim_unconfirmed",
    )

    record_control_plane_scheduler_started()
    record_db_overload("pool_slots_exhausted")

    async with factory() as db:
        unknown, failed, terminal = await reconciler_mod._reconcile_expired_leases(db)
        await db.commit()
        d5_released = await reconciler_mod._reconcile_terminal_job_active_leases(db)
        await db.commit()
        stale_failed = await reconciler_mod._reconcile_stale_unknown_jobs(db)
        await db.commit()
        aborted_count, items = await reconciler_mod._reconcile_aborted_running_jobs(db)
        await db.commit()

    assert (unknown, failed) == (0, 0)
    assert terminal == 2  # orphan + 过期 D5 租约仍照常清理
    assert await _lease_status(factory, s_orphan["lease_id"]) == LeaseStatus.RELEASED.value
    assert await _lease_status(factory, s_d5["lease_id"]) == LeaseStatus.RELEASED.value
    assert (await _job_state(factory, s_d5["job_id"]))[0] == JobStatus.COMPLETED.value

    assert d5_released == 1
    assert await _lease_status(factory, s_d5_unexpired["lease_id"]) == LeaseStatus.RELEASED.value

    # 显式人工 abort 绝不暂缓。
    assert aborted_count == 1
    assert s_abort["job_id"] in [item["job_id"] for item in items]
    st, reason = await _job_state(factory, s_abort["job_id"])
    assert st == JobStatus.UNKNOWN.value
    assert reason == "abort_ack_timeout"

    # unknown_grace_timeout 暂缓，claim_unconfirmed 不暂缓。
    assert stale_failed == 1
    assert (await _job_state(factory, s_stale_grace["job_id"]))[0] == JobStatus.UNKNOWN.value
    st_u, reason_u = await _job_state(factory, s_unconfirmed["job_id"])
    assert st_u == JobStatus.FAILED.value
    assert reason_u == "claim_unconfirmed"


@pytest.mark.asyncio
async def test_grace_skips_self_continue_drain_and_resumes_after_120s(monkeypatch):
    calls: list[int] = []

    async def _fake_checks():
        return None

    async def _fake_backlog():
        return {"grace_expired": 4, "within_grace": 0, "missing_ended_at": 0}

    async def _fake_drain(first_remaining: int) -> int:
        calls.append(first_remaining)
        return 0

    monkeypatch.setattr(reconciler_mod, "_reconcile_checks", _fake_checks)
    monkeypatch.setattr(reconciler_mod, "_record_unknown_backlog", _fake_backlog)
    monkeypatch.setattr(reconciler_mod, "_drain_remaining_rounds", _fake_drain)

    record_control_plane_scheduler_started()
    await reconciler_mod.device_lease_reconcile_once()
    assert calls == [], "启动冷静期内不得自续排空重试"

    record_db_overload("pool_timeout")
    await reconciler_mod.device_lease_reconcile_once()
    assert calls == [], "DB 过载冷静期内不得自续排空重试"

    # 直接构造 121s 前的单调时间戳（超过 120s 窗口），无需 sleep：
    # 清掉启动打点，仅留 121s 前的过载打点，确认窗口自然到期即恢复。
    reset_disruption_state_for_tests()
    record_db_overload("pool_timeout", now_mono=time.monotonic() - 121.0)
    await reconciler_mod.device_lease_reconcile_once()
    assert calls == [4]


@pytest.mark.asyncio
async def test_after_120s_grace_expired_jobs_converge_normally(async_db_factory):
    factory = async_db_factory
    s_run = await _seed_job(factory, status=JobStatus.RUNNING.value)
    s_unk = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        ended_age=900,
        status_reason="unknown_grace_timeout",
    )
    s_pend = await _seed_job(factory, status=JobStatus.PENDING.value)

    record_control_plane_scheduler_started(now_mono=time.monotonic() - 125.0)
    record_db_overload("pool_timeout", now_mono=time.monotonic() - 130.0)

    bus = _FakeBus()  # 无任何 KV 记录 → 过期且无新鲜 NATS KV
    async with factory() as db:
        unknown, failed, terminal = await reconciler_mod._reconcile_expired_leases(
            db, nats_bus=bus,
        )
        await db.commit()

    assert (unknown, failed, terminal) == (1, 2, 0)
    assert (await _job_state(factory, s_run["job_id"])) == (
        JobStatus.UNKNOWN.value, "lease_expired",
    )
    assert (await _job_state(factory, s_unk["job_id"])) == (
        JobStatus.FAILED.value, "unknown_grace_timeout",
    )
    assert (await _job_state(factory, s_pend["job_id"])) == (
        JobStatus.FAILED.value, "v2_pending_lease_expired",
    )
    assert await _lease_status(factory, s_run["lease_id"]) == LeaseStatus.ACTIVE.value
    assert await _lease_status(factory, s_unk["lease_id"]) == LeaseStatus.RELEASED.value
    assert await _lease_status(factory, s_pend["lease_id"]) == LeaseStatus.RELEASED.value


# ── 2. V2 判死前 NATS-First 新鲜度豁免 ────────────────────────────────────────


@pytest.mark.asyncio
async def test_nats_first_exempts_v2_running_and_pending_then_renewer_revives(
    async_db_factory, caplog,
):
    factory = async_db_factory
    s_run = await _seed_job(
        factory,
        status=JobStatus.RUNNING.value,
        lease_generation=4,
        execution_epoch=2,
        lease_expires_delta=-120.0,
    )
    s_pend = await _seed_job(
        factory,
        status=JobStatus.PENDING.value,
        lease_generation=4,
        execution_epoch=2,
        lease_expires_delta=-120.0,
    )
    bus = _FakeBus()
    for s in (s_run, s_pend):
        _put_progress(bus, s["job_id"], epoch=2, token=4)

    async with factory() as db:
        result = await reconciler_mod._reconcile_expired_leases(db, nats_bus=bus)
        await db.commit()
    assert result == (0, 0, 0)
    assert (await _job_state(factory, s_run["job_id"]))[0] == JobStatus.RUNNING.value
    assert (await _job_state(factory, s_pend["job_id"]))[0] == JobStatus.PENDING.value
    assert await _lease_status(factory, s_run["lease_id"]) == LeaseStatus.ACTIVE.value
    assert await _lease_status(factory, s_pend["lease_id"]) == LeaseStatus.ACTIVE.value

    # 紧接着 V2LeaseRenewer 复活过期租约，全程误杀数 = 0。
    renewer = V2LeaseRenewer(session_factory=factory, bus=bus, lease_ttl_seconds=300)
    stats = await renewer.renew_once()
    assert stats.renewed == 2 and stats.revived == 2 and stats.rejected == 0

    for s in (s_run, s_pend):
        async with factory() as session:
            lease = await session.get(DeviceLease, s["lease_id"])
            assert lease is not None
            expires_at = lease.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            assert (expires_at - datetime.now(timezone.utc)).total_seconds() > 280
            assert lease.status == LeaseStatus.ACTIVE.value
    assert (await _job_state(factory, s_run["job_id"]))[0] == JobStatus.RUNNING.value
    assert (await _job_state(factory, s_pend["job_id"]))[0] == JobStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["nats_disabled", "not_found", "raises", "hangs"])
async def test_nats_first_fail_closed_on_unavailable_timeout_or_error(
    async_db_factory, monkeypatch, mode,
):
    factory = async_db_factory
    s_run = await _seed_job(
        factory, status=JobStatus.RUNNING.value, lease_expires_delta=-60.0,
    )
    bus = _FakeBus()
    if mode == "hangs":
        bus.jetstream.hang = True
    elif mode == "raises":
        bus.jetstream.error = ConnectionError("nats connection lost")
    # mode == "not_found": messages 为空 → NotFoundError

    kwargs: dict[str, Any] = {}
    if mode == "nats_disabled":
        monkeypatch.setattr(reconciler_mod, "is_nats_enabled", lambda: False)
        monkeypatch.setattr(reconciler_mod, "is_nats_ready", lambda: False)
    else:
        kwargs["nats_bus"] = bus

    t0 = time.monotonic()
    async with factory() as db:
        unknown, failed, terminal = await reconciler_mod._reconcile_expired_leases(
            db, **kwargs,
        )
        await db.commit()
    elapsed = time.monotonic() - t0

    assert (unknown, failed, terminal) == (1, 0, 0)
    assert elapsed < 5.0, f"NATS 异常/挂起不得无限阻塞 reconciler（elapsed={elapsed:.2f}s）"
    st, reason = await _job_state(factory, s_run["job_id"])
    assert st == JobStatus.UNKNOWN.value
    assert reason == "lease_expired"
    if mode == "nats_disabled":
        assert bus.jetstream.calls == []


@pytest.mark.asyncio
async def test_reconciler_propagates_cancellation_from_kv_read(async_db_factory):
    factory = async_db_factory
    s_run = await _seed_job(factory, status=JobStatus.RUNNING.value)
    bus = _FakeBus()
    bus.jetstream.error = asyncio.CancelledError()

    async with factory() as db:
        with pytest.raises(asyncio.CancelledError):
            await reconciler_mod._reconcile_expired_leases(db, nats_bus=bus)
        await db.rollback()

    assert (await _job_state(factory, s_run["job_id"]))[0] == JobStatus.RUNNING.value


@pytest.mark.asyncio
async def test_unknown_and_final_jobs_never_exempted_by_fresh_kv(async_db_factory):
    factory = async_db_factory
    s_unk_expired_grace = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        ended_age=900,
        status_reason="unknown_grace_timeout",
        lease_generation=5,
        execution_epoch=1,
    )
    s_unk_within_grace = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        ended_age=10,
        status_reason="lease_expired",
        lease_generation=5,
        execution_epoch=1,
    )
    s_final = await _seed_job(
        factory,
        status=JobStatus.COMPLETED.value,
        lease_generation=5,
        execution_epoch=1,
    )
    bus = _FakeBus()
    for s in (s_unk_expired_grace, s_unk_within_grace, s_final):
        _put_progress(bus, s["job_id"], epoch=1, token=5)

    async with factory() as db:
        unknown, failed, terminal = await reconciler_mod._reconcile_expired_leases(
            db, nats_bus=bus,
        )
        await db.commit()

    assert unknown == 0
    assert failed == 1
    assert terminal == 1
    assert (await _job_state(factory, s_unk_expired_grace["job_id"]))[0] == JobStatus.FAILED.value
    assert await _lease_status(factory, s_unk_expired_grace["lease_id"]) == LeaseStatus.RELEASED.value
    assert (await _job_state(factory, s_unk_within_grace["job_id"]))[0] == JobStatus.UNKNOWN.value
    assert await _lease_status(factory, s_unk_within_grace["lease_id"]) == LeaseStatus.ACTIVE.value
    assert await _lease_status(factory, s_final["lease_id"]) == LeaseStatus.RELEASED.value


@pytest.mark.asyncio
async def test_pure_v1_expired_jobs_make_zero_nats_calls(async_db_factory, monkeypatch):
    factory = async_db_factory
    s_v1_run = await _seed_job(
        factory, status=JobStatus.RUNNING.value, is_v2=False,
    )
    bus = _FakeBus()

    # 即便全局 NATS 显示启用且就绪，纯 V1 候选也绝不发起 KV get_msg。
    monkeypatch.setattr(reconciler_mod, "is_nats_enabled", lambda: True)
    monkeypatch.setattr(reconciler_mod, "is_nats_ready", lambda: True)
    monkeypatch.setattr(reconciler_mod, "get_nats_bus", lambda: bus)

    async with factory() as db:
        unknown, failed, terminal = await reconciler_mod._reconcile_expired_leases(db)
        await db.commit()

    assert (unknown, failed, terminal) == (1, 0, 0)
    assert bus.jetstream.calls == []
    assert (await _job_state(factory, s_v1_run["job_id"]))[0] == JobStatus.UNKNOWN.value


@pytest.mark.asyncio
async def test_lock_recheck_rejects_fence_changed_after_precheck(
    async_db_factory, monkeypatch,
):
    """预检 KV 新鲜，但进入行锁前 V2JobStreamState epoch 已升代 → 锁内复核拦截。"""
    factory = async_db_factory
    s_run = await _seed_job(
        factory,
        status=JobStatus.RUNNING.value,
        lease_generation=6,
        execution_epoch=1,
        stream_fencing_token=6,
    )
    bus = _FakeBus()
    _put_progress(bus, s_run["job_id"], epoch=1, token=6)

    real_check = reconciler_mod.check_v2_job_progress_fresh

    async def _check_then_bump_epoch(*args, **kwargs):
        ok = await real_check(*args, **kwargs)
        assert ok is True
        async with factory() as s:
            state = (await s.execute(
                select(V2JobStreamState).where(
                    V2JobStreamState.job_id == s_run["job_id"]
                )
            )).scalar_one()
            state.execution_epoch = 2
            await s.commit()
        return ok

    monkeypatch.setattr(
        reconciler_mod, "check_v2_job_progress_fresh", _check_then_bump_epoch,
    )
    async with factory() as db:
        unknown, failed, terminal = await reconciler_mod._reconcile_expired_leases(
            db, nats_bus=bus,
        )
        await db.commit()

    assert (unknown, failed, terminal) == (1, 0, 0)
    assert (await _job_state(factory, s_run["job_id"]))[0] == JobStatus.UNKNOWN.value


# ── 3. #4777 R1 / R2 时序回归：预检期间新 KV 与轮次内 overload ──────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [JobStatus.RUNNING.value, JobStatus.PENDING.value])
async def test_reconciler_progress_written_during_kv_precheck_not_killed(
    async_db_factory, monkeypatch, status,
):
    """R1：get_msg 回调期间才写入新鲜 KV（server_ts 晚于轮次起点）→ 豁免判死 (0,0,0)。"""
    factory = async_db_factory
    seed = await _seed_job(
        factory,
        status=status,
        lease_generation=3,
        execution_epoch=1,
        lease_expires_delta=-60.0,
    )
    bus = _FakeBus()
    round_started = datetime.now(timezone.utc)

    async def write_fresh_kv_in_get(bucket, *, subject):
        assert bucket == f"KV_{KV_JOB_PROGRESS}"
        assert subject == f"$KV.{KV_JOB_PROGRESS}.job.{seed['job_id']}"
        # 模拟网络/排队期间 Agent 写入：服务端时间戳严格晚于轮次开始时刻
        await asyncio.sleep(0.02)
        server_ts = datetime.now(timezone.utc)
        assert server_ts > round_started
        ev = agent_v2_pb2.StageProgressEvent(
            job_id=seed["job_id"],
            device_serial="SER-4749",
            execution_epoch=1,
            lease_fencing_token=3,
            stage=agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST,
            step_id="step-1",
            outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING,
            emitted_at_unix_ms=int(server_ts.timestamp() * 1000),
        )
        return _FakeRawMsg(data=ev.SerializeToString(), time_dt=server_ts)

    monkeypatch.setattr(bus.jetstream, "get_msg", write_fresh_kv_in_get)
    async with factory() as db:
        result = await reconciler_mod._reconcile_expired_leases(db, nats_bus=bus)
        await db.commit()

    assert result == (0, 0, 0)
    assert (await _job_state(factory, seed["job_id"]))[0] == status
    assert await _lease_status(factory, seed["lease_id"]) == LeaseStatus.ACTIVE.value


@pytest.mark.asyncio
async def test_overload_during_kv_precheck_defers_liveness_but_cleans_orphan_and_d5(
    async_db_factory, monkeypatch,
):
    """R2：KV 预检期间记录 overload → RUNNING/UNKNOWN(过宽限)/V2 PENDING 全不判死；孤儿与 D5 照清。"""
    factory = async_db_factory
    s_run = await _seed_job(factory, status=JobStatus.RUNNING.value)
    s_unk = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        ended_age=1000,
        status_reason="unknown_grace_timeout",
    )
    s_pend = await _seed_job(factory, status=JobStatus.PENDING.value)
    s_orphan = await _seed_job(factory, orphan_lease=True, is_v2=False)
    s_d5 = await _seed_job(factory, status=JobStatus.COMPLETED.value)

    # bus 无任何 KV → 预检确实发起网络读取，且 fresh_v2_fences 为空（纯靠冷静期保护）。
    bus = _FakeBus()
    original_get = bus.jetstream.get_msg
    injected = {"done": False}

    async def overload_in_get(bucket, *, subject):
        if not injected["done"]:
            injected["done"] = True
            record_db_overload("pool_timeout")
        return await original_get(bucket, subject=subject)

    monkeypatch.setattr(bus.jetstream, "get_msg", overload_in_get)

    async with factory() as db:
        result = await reconciler_mod._reconcile_expired_leases(db, nats_bus=bus)
        await db.commit()

    assert injected["done"] is True
    assert should_defer_liveness_check(120.0)[0] is True
    assert result == (0, 0, 2)  # unknown=0, failed=0, 孤儿 + D5 两个过期租约正常释放
    for s, expected in (
        (s_run, JobStatus.RUNNING.value),
        (s_unk, JobStatus.UNKNOWN.value),
        (s_pend, JobStatus.PENDING.value),
    ):
        assert (await _job_state(factory, s["job_id"]))[0] == expected
        assert await _lease_status(factory, s["lease_id"]) == LeaseStatus.ACTIVE.value
    assert await _lease_status(factory, s_orphan["lease_id"]) == LeaseStatus.RELEASED.value
    assert await _lease_status(factory, s_d5["lease_id"]) == LeaseStatus.RELEASED.value


@pytest.mark.asyncio
async def test_overload_after_stale_scan_defers_unknown_grace_keeps_claim_unconfirmed(
    async_db_factory, monkeypatch,
):
    """R2：stale 扫描 SELECT 返回后记录 overload → unknown_grace_timeout 返回 0，claim_unconfirmed 照做。"""
    factory = async_db_factory
    s_grace = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        with_lease=False,
        ended_age=1000,
        status_reason="unknown_grace_timeout",
    )
    s_claim = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        with_lease=False,
        ended_age=10,
        status_reason="claim_unconfirmed",
    )
    async with factory() as db:
        original_execute = db.execute
        injected = {"done": False}

        async def execute_and_record(*args, **kwargs):
            result = await original_execute(*args, **kwargs)
            if not injected["done"]:
                injected["done"] = True
                record_db_overload("pool_timeout")
            return result

        monkeypatch.setattr(db, "execute", execute_and_record)
        failed = await reconciler_mod._reconcile_stale_unknown_jobs(db)
        await db.commit()

    assert injected["done"] is True
    assert should_defer_liveness_check(120.0)[0] is True
    assert failed == 1  # 仅 claim_unconfirmed 终态化；unknown_grace_timeout 贡献 0
    assert (await _job_state(factory, s_grace["job_id"]))[0] == JobStatus.UNKNOWN.value
    st_c, reason_c = await _job_state(factory, s_claim["job_id"])
    assert st_c == JobStatus.FAILED.value
    assert reason_c == "claim_unconfirmed"


# ── 4. #4749 契约 v1.2（R3）：零打开 PG 事务、候选过滤与总预算 ──────────────────


@pytest.mark.asyncio
async def test_precheck_no_idle_in_transaction_under_pg_idle_timeout(
    async_db_factory, monkeypatch,
):
    """真实 PG GUC idle_in_transaction_session_timeout=500ms：NATS 慢读 1.0s 不掐连接。

    若预检未先 rollback 关闭只读事务，PG 会在 500ms 后掐断空闲事务后端，后续
    SAVEPOINT/查询抛 InterfaceError/PendingRollbackError，commit 与孤儿/D5 清理全部失败。
    """
    factory = async_db_factory
    s_run = await _seed_job(factory, status=JobStatus.RUNNING.value)
    s_orphan = await _seed_job(factory, orphan_lease=True, is_v2=False)
    s_d5 = await _seed_job(factory, status=JobStatus.COMPLETED.value)

    # 使用带 QueuePool 的独立引擎 + server_settings：每条物理连接从出生即带 500ms
    # GUC（不依赖 SET 所在事务是否提交/回滚），rollback 后连接归还池仍可复用。
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(
        async_url,
        connect_args={"server_settings": {"idle_in_transaction_session_timeout": "500"}},
    )
    test_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False,
    )

    bus = _FakeBus()
    observed_idle_in_tx: list[tuple] = []

    async with test_factory() as db:
        # 会话内显式 SET 钉住测试意图（与 server_settings 一致），commit 后连接仍在池中复用。
        await db.execute(text("SET idle_in_transaction_session_timeout = '500ms'"))
        await db.commit()

        async def slow_get_msg(bucket, *, subject):
            assert bucket == f"KV_{KV_JOB_PROGRESS}"
            # 用独立连接查询 pg_stat_activity：预检慢 NATS 等待期间本库其它会话
            # 不应有任何处于 'idle in transaction' 的连接。
            async with test_factory() as probe_db:
                rows = (await probe_db.execute(
                    text(
                        "SELECT pid, state, left(query, 80) FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid() "
                        "AND state = 'idle in transaction'"
                    )
                )).all()
                observed_idle_in_tx.extend(rows)
            await asyncio.sleep(1.0)  # 1.0s > 500ms GUC，但 < 2.0s 单次 KV 超时
            raise NotFoundError()

        monkeypatch.setattr(bus.jetstream, "get_msg", slow_get_msg)
        try:
            result = await reconciler_mod._reconcile_expired_leases(db, nats_bus=bus)
            await db.commit()
        finally:
            try:
                await db.rollback()
                await db.execute(
                    text("RESET idle_in_transaction_session_timeout")
                )
                await db.commit()
            except Exception:
                await db.rollback()
    await engine.dispose()

    assert observed_idle_in_tx == [], (
        f"NATS 等待期间仍存在打开的 PG 只读事务：{observed_idle_in_tx}"
    )
    assert result == (1, 0, 2)
    assert (await _job_state(factory, s_run["job_id"])) == (
        JobStatus.UNKNOWN.value, "lease_expired",
    )
    assert await _lease_status(factory, s_orphan["lease_id"]) == LeaseStatus.RELEASED.value
    assert await _lease_status(factory, s_d5["lease_id"]) == LeaseStatus.RELEASED.value


@pytest.mark.asyncio
async def test_unknown_and_terminal_v2_jobs_make_zero_precheck_calls(
    async_db_factory, monkeypatch,
):
    """UNKNOWN（过宽限）与 COMPLETED（D5）的过期 V2 作业：0 次 KV 新鲜度预检调用。"""
    factory = async_db_factory
    s_unk = await _seed_job(
        factory,
        status=JobStatus.UNKNOWN.value,
        ended_age=1000,
        status_reason="unknown_grace_timeout",
        lease_generation=3,
        execution_epoch=1,
    )
    s_done = await _seed_job(
        factory,
        status=JobStatus.COMPLETED.value,
        lease_generation=3,
        execution_epoch=1,
    )
    bus = _FakeBus()
    # 即使 KV 里有新鲜进度，UNKNOWN 与终态也绝不应进入预检。
    _put_progress(bus, s_unk["job_id"], epoch=1, token=3)
    _put_progress(bus, s_done["job_id"], epoch=1, token=3)

    real_check = reconciler_mod.check_v2_job_progress_fresh
    calls: list[int] = []

    async def _counting_check(*args, **kwargs):
        calls.append(int(kwargs["job_id"]))
        return await real_check(*args, **kwargs)

    monkeypatch.setattr(reconciler_mod, "check_v2_job_progress_fresh", _counting_check)
    async with factory() as db:
        result = await reconciler_mod._reconcile_expired_leases(db, nats_bus=bus)
        await db.commit()

    assert calls == []
    assert bus.jetstream.calls == []
    assert result == (0, 1, 1)
    assert (await _job_state(factory, s_unk["job_id"])) == (
        JobStatus.FAILED.value, "unknown_grace_timeout",
    )
    assert await _lease_status(factory, s_unk["lease_id"]) == LeaseStatus.RELEASED.value
    assert await _lease_status(factory, s_done["lease_id"]) == LeaseStatus.RELEASED.value


@pytest.mark.asyncio
async def test_precheck_budget_retains_done_and_cancels_pending(
    async_db_factory, caplog,
):
    """总墙钟预算 0.15s：保留已完成健康候选豁免，取消挂起项 fail-closed 且无残留子任务。"""
    factory = async_db_factory
    s_fast = await _seed_job(factory, status=JobStatus.RUNNING.value, lease_generation=3)
    s_slows = [
        await _seed_job(factory, status=JobStatus.RUNNING.value, lease_generation=3)
        for _ in range(4)
    ]
    fast_subject = f"$KV.{KV_JOB_PROGRESS}.job.{s_fast['job_id']}"
    slow_subjects = {
        f"$KV.{KV_JOB_PROGRESS}.job.{s['job_id']}" for s in s_slows
    }

    bus = _FakeBus()
    cancelled_slow: set[str] = set()

    async def _get_msg(bucket, *, subject):
        if subject == fast_subject:
            now = datetime.now(timezone.utc)
            ev = agent_v2_pb2.StageProgressEvent(
                job_id=s_fast["job_id"],
                device_serial="SER-4749",
                execution_epoch=1,
                lease_fencing_token=3,
                stage=agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST,
                step_id="step-1",
                outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING,
                emitted_at_unix_ms=int(now.timestamp() * 1000),
            )
            return _FakeRawMsg(data=ev.SerializeToString(), time_dt=now)
        assert subject in slow_subjects
        try:
            # 1.2s > 0.8s 上限且 < 2.0s 单次超时：既能在预算触发时被取消，
            # 又能在「去掉预算」变异下让用例在 <2s 内快速变红而非干等。
            await asyncio.sleep(1.2)
        except asyncio.CancelledError:
            cancelled_slow.add(subject)
            raise
        raise NotFoundError()

    bus.jetstream.get_msg = _get_msg
    with caplog.at_level(logging.WARNING, logger="backend.scheduler.device_lease_reconciler"):
        t0 = time.monotonic()
        async with factory() as db:
            result = await reconciler_mod._reconcile_expired_leases(
                db, nats_bus=bus, precheck_budget_seconds=0.15,
            )
            await db.commit()
        elapsed = time.monotonic() - t0

    assert elapsed < 0.8, f"预检总预算未生效：耗时 {elapsed:.3f}s"
    assert result == (4, 0, 0)
    assert (await _job_state(factory, s_fast["job_id"]))[0] == JobStatus.RUNNING.value
    assert await _lease_status(factory, s_fast["lease_id"]) == LeaseStatus.ACTIVE.value
    for s in s_slows:
        st, reason = await _job_state(factory, s["job_id"])
        assert st == JobStatus.UNKNOWN.value
        assert reason == "lease_expired"
    assert cancelled_slow == slow_subjects, "未完成子任务未被全部取消并清理"

    budget_logs = [
        r.getMessage() for r in caplog.records
        if "reconciler_v2_nats_precheck_budget_exhausted" in r.getMessage()
    ]
    assert len(budget_logs) == 1, budget_logs
    assert "total=5" in budget_logs[0] and "checked=1" in budget_logs[0] and "skipped=4" in budget_logs[0]


@pytest.mark.asyncio
async def test_precheck_outer_cancellation_propagates_and_reaps_children(
    async_db_factory, monkeypatch,
):
    """外层 task.cancel()：清理全部预检子任务后严格向上抛 CancelledError，无悬空任务。"""
    factory = async_db_factory
    await _seed_job(factory, status=JobStatus.RUNNING.value, lease_generation=3)
    bus = _FakeBus()
    entered = asyncio.Event()
    child_cancelled = {"flag": False}

    async def _hang_get_msg(bucket, *, subject):
        entered.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            child_cancelled["flag"] = True
            raise
        raise NotFoundError()

    monkeypatch.setattr(bus.jetstream, "get_msg", _hang_get_msg)
    db = factory()
    task = asyncio.create_task(
        reconciler_mod._reconcile_expired_leases(
            db, nats_bus=bus, precheck_budget_seconds=30.0,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await db.rollback()
        await db.close()

    assert task.cancelled() is True
    assert child_cancelled["flag"] is True, "取消向上抛时子任务未收到取消并完成清理"
