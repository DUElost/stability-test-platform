"""V2-RB-U1：V2 围栏租约续期、回收隔离、PENDING 过期回收与设备态复位测试（#4682）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any, Optional
import uuid

import pytest
from nats.js.errors import NotFoundError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.pool import NullPool

from backend.core.database import SessionLocal, normalize_async_database_url
from backend.core.db_overload_state import reset_disruption_state_for_tests
from backend.core.nats_bus import KV_JOB_PROGRESS, NatsBus
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import NatsSettings, reset_v2_infra_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import (
    HostStatus,
    JobStatus,
    LeaseStatus,
    LeaseType,
    PlanRunStatus,
)
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunHost
from backend.scheduler import device_lease_reconciler as reconciler_mod
from backend.scheduler import recycler as recycler_mod
from backend.services.abort_v2 import abort_plan_run_v2
from backend.services.log_funnel_v2 import ingest_job_completion
from backend.services.v2_lease_renewer import (
    RenewalStats,
    V2LeaseRenewer,
    check_v2_job_progress_fresh,
    reset_v2_lease_renewer_for_tests,
)

DEFAULT_PIPELINE_DEF = {"lifecycle": {"init": [], "patrol": [], "teardown": []}}
DEFAULT_RECYCLER_PIPELINE = {
    "stages": {"prepare": [], "execute": [], "post_process": []}
}


@pytest.fixture(autouse=True)
def _reset_v2_settings():
    reset_disruption_state_for_tests()
    reset_v2_infra_settings_cache()
    reset_v2_lease_renewer_for_tests()
    yield
    reset_v2_infra_settings_cache()
    reset_v2_lease_renewer_for_tests()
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


# ── 隔离真实 NATS（优先 STP_TEST_NATS_URL，否则自起 nats:2.15.3-alpine -js）───


def _wait_tcp(host: str, port: int, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


@pytest.fixture(scope="module")
def live_nats_url():
    env_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if env_url:
        yield env_url
        return
    if shutil.which("docker") is None:
        pytest.skip("STP_TEST_NATS_URL not set and docker unavailable")

    image = "nats:2.15.3-alpine"
    try:
        cid = subprocess.check_output(
            [
                "docker", "run", "-d", "--rm",
                "-p", "127.0.0.1::4222", image, "-js",
            ],
            text=True,
            timeout=60,
        ).strip()
    except Exception as exc:  # pragma: no cover - env dependent
        pytest.skip(f"failed to start isolated {image}: {exc}")

    try:
        port_out = subprocess.check_output(
            ["docker", "port", cid, "4222/tcp"], text=True, timeout=10,
        ).strip()
        port = int(port_out.splitlines()[0].rsplit(":", 1)[1])
        if not _wait_tcp("127.0.0.1", port):
            pytest.fail(f"isolated {image} did not open port {port}")
        time.sleep(0.2)
        yield f"nats://127.0.0.1:{port}"
    finally:
        subprocess.run(
            ["docker", "rm", "-f", cid],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


@asynccontextmanager
async def _live_bus(url: str):
    bus = NatsBus(NatsSettings(stp_v2_nats_enabled=True, stp_v2_nats_url=url))
    last_err: Optional[Exception] = None
    for _ in range(20):
        try:
            await bus.connect(ensure_topology=True)
            last_err = None
            break
        except Exception as exc:  # pragma: no cover - startup race
            last_err = exc
            await asyncio.sleep(0.1)
    if last_err is not None:
        raise last_err
    try:
        yield bus
    finally:
        await bus.close()


class _FakeNatsBus:
    def __init__(self) -> None:
        self.is_connected = True
        self.published: list[tuple[str, bytes, Optional[str]]] = []

    async def publish_jetstream(
        self, subject: str, payload: bytes, *, msg_id: Optional[str] = None,
        **_kwargs: Any,
    ) -> object:
        self.published.append((subject, payload, msg_id))
        return object()


# ── 通用 seed / 读回 helpers ─────────────────────────────────────────────────


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def _seed_v2_job(
    factory: async_sessionmaker[AsyncSession],
    *,
    status: str = JobStatus.PENDING.value,
    device_status: str = "BUSY",
    adb_connected: bool = True,
    adb_state: str = "device",
    lease_status: str = LeaseStatus.ACTIVE.value,
    lease_generation: int = 3,
    lease_expires_delta: int = 300,
    lease_renewed_age: int = 120,
    lease_type: str = LeaseType.JOB.value,
    with_lease: bool = True,
    with_stream: bool = True,
    execution_epoch: int = 1,
    stream_fencing_token: Optional[int] = None,
    pipeline_def: Optional[dict[str, Any]] = None,
    disarm_results: Optional[dict[str, Any]] = None,
    plan_run_status: str = PlanRunStatus.RUNNING.value,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:10]
    host_id = f"rb1-host-{suffix}"
    serial = f"RB1-SER-{suffix}"
    async with factory() as session:
        session.add(
            Host(
                id=host_id,
                hostname=host_id,
                status=HostStatus.ONLINE.value,
                last_heartbeat=now,
                last_agent_instance_id="inst-rb1",
            )
        )
        device = Device(
            serial=serial,
            host_id=host_id,
            model="NX3",
            platform="MTK",
            status=device_status,
            adb_connected=adb_connected,
            adb_state=adb_state,
            lease_generation=lease_generation,
            last_seen=now,
        )
        session.add(device)
        await session.flush()

        plan = Plan(name=f"rb1-plan-{suffix}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()

        run = PlanRun(
            plan_id=int(plan.id),
            status=plan_run_status,
            run_type="MANUAL",
            plan_snapshot={"plan": {"name": plan.name}, "steps": []},
            started_at=now,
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
            pipeline_def=pipeline_def or DEFAULT_PIPELINE_DEF,
            disarm_results=disarm_results,
            created_at=now,
            updated_at=now,
            started_at=now if status == JobStatus.RUNNING.value else None,
        )
        session.add(job)
        await session.flush()

        lease = None
        if with_lease:
            renewed_at = now - timedelta(seconds=lease_renewed_age)
            lease = DeviceLease(
                device_id=int(device.id),
                job_id=int(job.id),
                host_id=host_id,
                lease_type=lease_type,
                status=lease_status,
                fencing_token=f"{device.id}:{lease_generation}:tok-{suffix}",
                lease_generation=lease_generation,
                agent_instance_id="agent-v2-test",
                acquired_at=renewed_at,
                renewed_at=renewed_at,
                expires_at=now + timedelta(seconds=lease_expires_delta),
            )
            session.add(lease)
            await session.flush()

        if with_stream:
            session.add(
                V2JobStreamState(
                    job_id=int(job.id),
                    plan_run_id=int(run.id),
                    root_plan_run_id=int(run.id),
                    host_id=host_id,
                    device_serial=serial,
                    platform="MTK",
                    execution_epoch=execution_epoch,
                    lease_fencing_token=int(
                        stream_fencing_token
                        if stream_fencing_token is not None
                        else lease_generation
                    ),
                    created_at=now,
                    updated_at=now,
                )
            )
        await session.commit()
        return {
            "host_id": host_id,
            "serial": serial,
            "device_id": int(device.id),
            "plan_id": int(plan.id),
            "plan_run_id": int(run.id),
            "job_id": int(job.id),
            "lease_id": int(lease.id) if lease is not None else None,
            "lease_generation": lease_generation,
        }


async def _load_lease(factory, lease_id: int) -> dict[str, Any]:
    async with factory() as session:
        lease = await session.get(DeviceLease, lease_id)
        assert lease is not None
        return {
            "status": lease.status,
            "lease_type": lease.lease_type,
            "renewed_at": lease.renewed_at,
            "expires_at": lease.expires_at,
            "lease_generation": lease.lease_generation,
        }


async def _load_device_status(factory, device_id: int) -> str:
    async with factory() as session:
        device = await session.get(Device, device_id)
        assert device is not None
        return device.status


def _progress_bytes(
    *,
    job_id: int,
    epoch: int = 1,
    token: int = 1,
    outcome: Optional[int] = None,
    stage: Optional[int] = None,
    step_id: str = "step-1",
    emitted_at_ms: Optional[int] = None,
) -> bytes:
    now_ms = int(time.time() * 1000)
    ev = agent_v2_pb2.StageProgressEvent(
        job_id=int(job_id),
        device_serial="RB1-SER",
        execution_epoch=int(epoch),
        lease_fencing_token=int(token),
        stage=stage if stage is not None else agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST,
        step_id=step_id,
        outcome=(
            outcome
            if outcome is not None
            else agent_v2_pb2.STAGE_OUTCOME_RUNNING
        ),
        emitted_at_unix_ms=int(
            emitted_at_ms if emitted_at_ms is not None else now_ms
        ),
    )
    return ev.SerializeToString()


class _TrackingSessionFactory:
    """统计同时打开的 AsyncSession 数，证明 Step 2 的 NATS 读取无 DB 会话/锁。"""

    def __init__(self, inner: async_sessionmaker[AsyncSession]) -> None:
        self._inner = inner
        self.active = 0
        self.max_active = 0

    def __call__(self):
        outer = self

        class _Ctx:
            def __init__(self) -> None:
                self._session: Any = None

            async def __aenter__(self):
                self._session = outer._inner()
                session = await self._session.__aenter__()
                outer.active += 1
                outer.max_active = max(outer.max_active, outer.active)
                return session

            async def __aexit__(self, exc_type, exc, tb):
                try:
                    return await self._session.__aexit__(exc_type, exc, tb)
                finally:
                    outer.active -= 1

        return _Ctx()


class _ProbeJetStream:
    def __init__(self, inner: Any, factory: _TrackingSessionFactory) -> None:
        self._inner = inner
        self._factory = factory

    async def get_msg(self, *args: Any, **kwargs: Any):
        assert self._factory.active == 0, (
            "NATS KV 进度读取必须发生在零 DB 事务/会话状态下"
        )
        return await self._inner.get_msg(*args, **kwargs)


class _ProbeBus:
    def __init__(self, bus: NatsBus, factory: _TrackingSessionFactory) -> None:
        self._bus = bus
        self.jetstream = _ProbeJetStream(bus.jetstream, factory)


# ── 1. 真实 NATS KV 续租 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_v2_lease_renewer_live_nats_periodic_refresh_with_agent_clock_skew(
    async_db_factory, live_nats_url,
):
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=5,
        lease_expires_delta=120,
        lease_renewed_age=120,
        execution_epoch=1,
        stream_fencing_token=5,
    )
    assert seed["lease_id"] is not None
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    # Agent 宿主机时钟快 +20s：emitted_at 在未来 20s 仍必须允许续租。
    payload = _progress_bytes(
        job_id=seed["job_id"], epoch=1, token=5,
        emitted_at_ms=now_ms + 20_000,
    )
    async with _live_bus(live_nats_url) as bus:
        await bus.kv_put(KV_JOB_PROGRESS, f"job.{seed['job_id']}", payload)
        raw = await bus.jetstream.get_msg(
            f"KV_{KV_JOB_PROGRESS}",
            subject=f"$KV.{KV_JOB_PROGRESS}.job.{seed['job_id']}",
        )
        assert raw.time is not None and raw.time.tzinfo is not None

        tracking = _TrackingSessionFactory(async_db_factory)
        renewer = V2LeaseRenewer(
            session_factory=tracking,
            bus=_ProbeBus(bus, tracking),
            interval_seconds=0.05,
            lease_ttl_seconds=300,
        )
        before = await _load_lease(async_db_factory, seed["lease_id"])
        stats = await renewer.renew_once()
        assert stats == RenewalStats(scanned=1, renewed=1, rejected=0, errors=0)
        assert tracking.active == 0
        assert tracking.max_active == 1

        after = await _load_lease(async_db_factory, seed["lease_id"])
        assert after["status"] == LeaseStatus.ACTIVE.value
        assert _utc(after["renewed_at"]) > _utc(before["renewed_at"])
        assert _utc(after["expires_at"]) > _utc(before["expires_at"])
        ttl_left = (
            _utc(after["expires_at"]) - datetime.now(timezone.utc)
        ).total_seconds()
        assert 295 <= ttl_left <= 305

        # 后台周期循环持续刷新；停表后不再续期。
        await renewer.start()
        try:
            first_renewed = _utc(after["renewed_at"])
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                current = await _load_lease(async_db_factory, seed["lease_id"])
                if _utc(current["renewed_at"]) > first_renewed:
                    break
                await asyncio.sleep(0.03)
            else:
                pytest.fail("background V2LeaseRenewer did not refresh lease again")
        finally:
            await renewer.stop()
        stopped_at = await _load_lease(async_db_factory, seed["lease_id"])
        await asyncio.sleep(0.2)
        after_stop = await _load_lease(async_db_factory, seed["lease_id"])
        assert _utc(after_stop["renewed_at"]) == _utc(stopped_at["renewed_at"])


@pytest.mark.asyncio
async def test_v2_lease_renewer_rejects_progress_older_than_150s(
    async_db_factory, live_nats_url,
):
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=4,
        lease_expires_delta=300,
        execution_epoch=1,
        stream_fencing_token=4,
    )
    now = datetime.now(timezone.utc)
    payload = _progress_bytes(
        job_id=seed["job_id"], epoch=1, token=4,
        emitted_at_ms=int(now.timestamp() * 1000),
    )
    async with _live_bus(live_nats_url) as bus:
        await bus.kv_put(KV_JOB_PROGRESS, f"job.{seed['job_id']}", payload)
        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        before = await _load_lease(async_db_factory, seed["lease_id"])

        stale = await renewer.renew_once(now=now + timedelta(seconds=152))
        assert stale.scanned == 1
        assert stale.renewed == 0
        assert stale.rejected == 1
        still = await _load_lease(async_db_factory, seed["lease_id"])
        assert _utc(still["renewed_at"]) == _utc(before["renewed_at"])
        assert _utc(still["expires_at"]) == _utc(before["expires_at"])

        fresh = await renewer.renew_once(now=now + timedelta(seconds=148))
        assert fresh.renewed == 1
        renewed = await _load_lease(async_db_factory, seed["lease_id"])
        assert _utc(renewed["renewed_at"]) > _utc(before["renewed_at"])


@pytest.mark.asyncio
async def test_v2_lease_renewer_rejects_deleted_and_purged_progress(
    async_db_factory, live_nats_url,
):
    seed_a = await _seed_v2_job(
        async_db_factory, status=JobStatus.RUNNING.value,
        lease_generation=3, lease_expires_delta=300,
    )
    seed_b = await _seed_v2_job(
        async_db_factory, status=JobStatus.RUNNING.value,
        lease_generation=3, lease_expires_delta=300,
    )
    async with _live_bus(live_nats_url) as bus:
        for seed in (seed_a, seed_b):
            await bus.kv_put(
                KV_JOB_PROGRESS,
                f"job.{seed['job_id']}",
                _progress_bytes(
                    job_id=seed["job_id"], epoch=1, token=3,
                    emitted_at_ms=int(time.time() * 1000),
                ),
            )
        await bus.kv_delete(KV_JOB_PROGRESS, f"job.{seed_a['job_id']}")
        kv = await bus.get_kv(KV_JOB_PROGRESS)
        await kv.purge(f"job.{seed_b['job_id']}")

        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        before_a = await _load_lease(async_db_factory, seed_a["lease_id"])
        before_b = await _load_lease(async_db_factory, seed_b["lease_id"])
        stats = await renewer.renew_once()
        assert stats.scanned == 2
        assert stats.renewed == 0
        assert stats.rejected == 2
        after_a = await _load_lease(async_db_factory, seed_a["lease_id"])
        after_b = await _load_lease(async_db_factory, seed_b["lease_id"])
        assert _utc(after_a["expires_at"]) == _utc(before_a["expires_at"])
        assert _utc(after_b["expires_at"]) == _utc(before_b["expires_at"])


# 注：#4749 后「租约过期 + KV 新鲜且围栏匹配」进入受控复活而非拒续，
# 过期场景见下方 revival / expired_lease_still_rejects_bad_kv 用例。
@pytest.mark.parametrize(
    "case",
    ["unknown_job", "old_epoch", "old_token", "aborted", "future_skew"],
)
@pytest.mark.asyncio
async def test_v2_lease_renewer_rejects_fenced_or_aborted_progress(
    async_db_factory, live_nats_url, case,
):
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    seed_kwargs: dict[str, Any] = {
        "status": JobStatus.RUNNING.value,
        "lease_generation": 4,
        "lease_expires_delta": 300,
        "execution_epoch": 1,
        "stream_fencing_token": 4,
    }
    progress_kwargs: dict[str, Any] = {
        "epoch": 1,
        "token": 4,
        "emitted_at_ms": now_ms,
    }
    if case == "unknown_job":
        seed_kwargs["status"] = JobStatus.UNKNOWN.value
    elif case == "old_epoch":
        progress_kwargs["epoch"] = 2
    elif case == "old_token":
        progress_kwargs["token"] = 3
    elif case == "aborted":
        progress_kwargs["outcome"] = agent_v2_pb2.STAGE_OUTCOME_ABORTED
    elif case == "future_skew":
        progress_kwargs["emitted_at_ms"] = now_ms + 31_000

    seed = await _seed_v2_job(async_db_factory, **seed_kwargs)
    payload = _progress_bytes(job_id=seed["job_id"], **progress_kwargs)
    async with _live_bus(live_nats_url) as bus:
        await bus.kv_put(KV_JOB_PROGRESS, f"job.{seed['job_id']}", payload)
        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        before = await _load_lease(async_db_factory, seed["lease_id"])
        # renew_once 默认 now 在 KV 写入之后，保证 server_ts 不晚于控制面 now。
        stats = await renewer.renew_once()
        assert stats.renewed == 0
        if case == "unknown_job":
            assert stats.scanned == 0
        else:
            assert stats.scanned == 1
            assert stats.rejected == 1
        after = await _load_lease(async_db_factory, seed["lease_id"])
        assert _utc(after["renewed_at"]) == _utc(before["renewed_at"])
        assert _utc(after["expires_at"]) == _utc(before["expires_at"])


@pytest.mark.asyncio
async def test_v2_lease_renewer_step3_rechecks_unknown_job_under_lock(
    async_db_factory, live_nats_url,
):
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=4,
        lease_expires_delta=300,
        execution_epoch=1,
        stream_fencing_token=4,
    )
    async with _live_bus(live_nats_url) as bus:
        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        candidates = await renewer._scan_candidates()
        assert len(candidates) == 1
        async with async_db_factory() as session:
            job = await session.get(JobInstance, seed["job_id"])
            assert job is not None
            job.status = JobStatus.UNKNOWN.value
            await session.commit()
        before = await _load_lease(async_db_factory, seed["lease_id"])
        outcome = await renewer._renew_candidate(
            candidates[0], now_dt=datetime.now(timezone.utc),
        )
        assert outcome == "skipped"
        after = await _load_lease(async_db_factory, seed["lease_id"])
        assert _utc(after["expires_at"]) == _utc(before["expires_at"])
        assert _utc(after["renewed_at"]) == _utc(before["renewed_at"])


@pytest.mark.asyncio
async def test_v2_lease_renewer_isolates_scan_errors():
    class _BoomFactory:
        def __call__(self):
            raise RuntimeError("db unavailable")

    renewer = V2LeaseRenewer(session_factory=_BoomFactory(), bus=None)
    stats = await renewer.renew_once()
    assert stats.errors == 1
    assert stats.renewed == 0


# ── 2. recycler V2 隔离（V1 零变化）─────────────────────────────────────────


def _seed_recycler_job(
    *,
    status: str,
    age_seconds: int,
    is_v2: bool,
    execution_state: Optional[str] = None,
    pipeline_def: Optional[dict[str, Any]] = None,
    last_patrol_heartbeat_at: Optional[datetime] = None,
    fresh_coordinator: bool = False,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    old = now - timedelta(seconds=age_seconds)
    suffix = uuid.uuid4().hex[:10]
    host_id = f"rb1-rec-host-{suffix}"
    db = SessionLocal()
    try:
        host = Host(
            id=host_id,
            hostname=f"rb1-rec-{suffix}",
            status=HostStatus.ONLINE.value,
            last_heartbeat=now,
            created_at=now,
        )
        device = Device(
            serial=f"RB1-REC-{suffix}",
            host_id=host_id,
            status="BUSY" if status == JobStatus.RUNNING.value else "ONLINE",
            tags=[],
            created_at=old,
            adb_connected=True,
            adb_state="device",
        )
        db.add_all([host, device])
        db.flush()
        plan = Plan(name=f"rb1-rec-plan-{suffix}", description="rb1", created_by="pytest")
        db.add(plan)
        db.flush()
        run = PlanRun(
            plan_id=int(plan.id),
            status=PlanRunStatus.RUNNING.value,
            triggered_by="pytest",
            plan_snapshot={"name": plan.name, "plan_id": int(plan.id)},
            run_type="MANUAL",
            started_at=old,
            total_job_count=1,
        )
        db.add(run)
        db.flush()
        run.root_plan_run_id = int(run.id)
        if fresh_coordinator:
            db.add(
                PlanRunHost(
                    plan_run_id=int(run.id),
                    host_id=host_id,
                    device_count=1,
                    total_job_count=1,
                    coordinator_heartbeat_at=now,
                )
            )
        job = JobInstance(
            plan_run_id=int(run.id),
            plan_id=int(plan.id),
            device_id=int(device.id),
            host_id=host_id,
            status=status,
            pipeline_def=pipeline_def or DEFAULT_RECYCLER_PIPELINE,
            created_at=old,
            updated_at=old,
            started_at=old if status == JobStatus.RUNNING.value else None,
            execution_state=execution_state,
            last_patrol_heartbeat_at=last_patrol_heartbeat_at,
        )
        db.add(job)
        db.flush()
        if is_v2:
            db.add(
                V2JobStreamState(
                    job_id=int(job.id),
                    plan_run_id=int(run.id),
                    root_plan_run_id=int(run.id),
                    host_id=host_id,
                    device_serial=f"RB1-REC-{suffix}",
                    platform="MTK",
                    execution_epoch=1,
                    lease_fencing_token=1,
                    created_at=old,
                    updated_at=old,
                )
            )
        db.commit()
        return {
            "job_id": int(job.id),
            "device_id": int(device.id),
            "plan_run_id": int(run.id),
            "host_id": host_id,
        }
    finally:
        db.close()


# ── 1b. 过期租约受控复活与公共 KV 新鲜度校验器（#4749 U1）───────────────────────


@pytest.mark.parametrize("status", [JobStatus.RUNNING.value, JobStatus.PENDING.value])
@pytest.mark.asyncio
async def test_v2_lease_renewer_revives_expired_lease_after_300s_pause(
    async_db_factory, live_nats_url, caplog, status,
):
    """控制面暂停 > 300s（租约已过期 120s）回放：KV 新鲜且围栏匹配 → 复活至 now+300s。"""
    seed = await _seed_v2_job(
        async_db_factory,
        status=status,
        lease_generation=5,
        lease_expires_delta=-120,
        lease_renewed_age=420,  # 距上次续租 420s（控制面暂停 > 300s TTL）
        execution_epoch=2,
        stream_fencing_token=5,
    )
    payload = _progress_bytes(
        job_id=seed["job_id"],
        epoch=2,
        token=5,
        outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING,
        emitted_at_ms=int(time.time() * 1000),
    )
    async with _live_bus(live_nats_url) as bus:
        await bus.kv_put(KV_JOB_PROGRESS, f"job.{seed['job_id']}", payload)
        renewer = V2LeaseRenewer(
            session_factory=async_db_factory, bus=bus, lease_ttl_seconds=300,
        )
        with caplog.at_level(
            logging.INFO, logger="backend.services.v2_lease_renewer",
        ):
            stats = await renewer.renew_once()

        assert stats == RenewalStats(
            scanned=1, renewed=1, rejected=0, errors=0, revived=1,
        )
        assert stats.revived == 1
        assert any(
            "v2_lease_renewer_revived_expired_lease" in r.getMessage()
            and f"job={seed['job_id']}" in r.getMessage()
            and "expired_by_s=" in r.getMessage()
            for r in caplog.records
        ), [r.getMessage() for r in caplog.records]

        after = await _load_lease(async_db_factory, seed["lease_id"])
        assert after["status"] == LeaseStatus.ACTIVE.value
        assert _utc(after["renewed_at"]) is not None
        ttl_left = (
            _utc(after["expires_at"]) - datetime.now(timezone.utc)
        ).total_seconds()
        assert 290 <= ttl_left <= 301

        # 复活后再次续租属于普通未过期续租：revived 必须为 0，兼容既有等值断言。
        second = await renewer.renew_once()
        assert second == RenewalStats(
            scanned=1, renewed=1, rejected=0, errors=0,
        )
        assert second.revived == 0


@pytest.mark.asyncio
async def test_v2_lease_renewer_expired_unknown_job_never_revived(
    async_db_factory, live_nats_url,
):
    """租约过期 + job 已是 UNKNOWN：Step 3 锁内严格 skipped（即便 Step 2 KV 新鲜）。"""
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=4,
        lease_expires_delta=-60,
        execution_epoch=1,
        stream_fencing_token=4,
    )
    async with _live_bus(live_nats_url) as bus:
        await bus.kv_put(
            KV_JOB_PROGRESS, f"job.{seed['job_id']}",
            _progress_bytes(job_id=seed["job_id"], epoch=1, token=4),
        )
        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        candidates = await renewer._scan_candidates()
        assert len(candidates) == 1
        assert await renewer._progress_is_fresh(
            bus, candidates[0], now_dt=datetime.now(timezone.utc),
        ) is True

        async with async_db_factory() as session:
            job = await session.get(JobInstance, seed["job_id"])
            assert job is not None
            job.status = JobStatus.UNKNOWN.value
            await session.commit()

        before = await _load_lease(async_db_factory, seed["lease_id"])
        outcome = await renewer._renew_candidate(
            candidates[0], now_dt=datetime.now(timezone.utc),
        )
        assert outcome == "skipped"
        after = await _load_lease(async_db_factory, seed["lease_id"])
        assert _utc(after["expires_at"]) == _utc(before["expires_at"])
        assert _utc(after["renewed_at"]) == _utc(before["renewed_at"])

        stats = await renewer.renew_once()
        assert stats.scanned == 0 and stats.renewed == 0 and stats.revived == 0


@pytest.mark.asyncio
async def test_v2_lease_renewer_expired_terminal_stream_state_never_revived(
    async_db_factory, live_nats_url,
):
    """租约过期 + V2JobStreamState.terminal_status 非空 → skipped（统计入 rejected）。"""
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=4,
        lease_expires_delta=-60,
        execution_epoch=1,
        stream_fencing_token=4,
    )
    async with async_db_factory() as session:
        state = (await session.execute(
            select(V2JobStreamState).where(
                V2JobStreamState.job_id == seed["job_id"]
            )
        )).scalar_one()
        state.terminal_status = JobStatus.COMPLETED.value
        await session.commit()

    async with _live_bus(live_nats_url) as bus:
        await bus.kv_put(
            KV_JOB_PROGRESS, f"job.{seed['job_id']}",
            _progress_bytes(job_id=seed["job_id"], epoch=1, token=4),
        )
        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        before = await _load_lease(async_db_factory, seed["lease_id"])
        stats = await renewer.renew_once()
        assert stats.scanned == 1
        assert stats.renewed == 0 and stats.revived == 0
        assert stats.rejected == 1
        after = await _load_lease(async_db_factory, seed["lease_id"])
        assert _utc(after["expires_at"]) == _utc(before["expires_at"])


@pytest.mark.parametrize(
    "case",
    ["stale_kv", "epoch_mismatch", "token_mismatch", "aborted", "del_tombstone"],
)
@pytest.mark.asyncio
async def test_v2_lease_renewer_expired_lease_still_rejects_bad_kv(
    async_db_factory, live_nats_url, case,
):
    """租约已过期，但 KV 过期 / epoch 不符 / token 不符 / ABORTED / DEL 墓碑 → rejected。"""
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=7,
        lease_expires_delta=-120,
        execution_epoch=2,
        stream_fencing_token=7,
    )
    progress_kwargs: dict[str, Any] = {
        "job_id": seed["job_id"],
        "epoch": 2,
        "token": 7,
        "emitted_at_ms": int(time.time() * 1000),
    }
    if case == "epoch_mismatch":
        progress_kwargs["epoch"] = 1
    elif case == "token_mismatch":
        progress_kwargs["token"] = 6
    elif case == "aborted":
        progress_kwargs["outcome"] = agent_v2_pb2.STAGE_OUTCOME_ABORTED

    async with _live_bus(live_nats_url) as bus:
        await bus.kv_put(
            KV_JOB_PROGRESS,
            f"job.{seed['job_id']}",
            _progress_bytes(**progress_kwargs),
        )
        if case == "del_tombstone":
            await bus.kv_delete(KV_JOB_PROGRESS, f"job.{seed['job_id']}")

        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        before = await _load_lease(async_db_factory, seed["lease_id"])
        if case == "stale_kv":
            stats = await renewer.renew_once(
                now=datetime.now(timezone.utc) + timedelta(seconds=200),
            )
        else:
            stats = await renewer.renew_once()

        assert stats.scanned == 1
        assert stats.renewed == 0 and stats.revived == 0 and stats.rejected == 1
        after = await _load_lease(async_db_factory, seed["lease_id"])
        assert _utc(after["expires_at"]) == _utc(before["expires_at"])


@pytest.mark.parametrize("mutation", ["released", "rebound_other_job"])
@pytest.mark.asyncio
async def test_v2_lease_renewer_expired_lease_released_or_rebound_skipped(
    async_db_factory, live_nats_url, mutation,
):
    """预扫描后租约已 RELEASED 或 job_id 换绑他人 → Step 3 锁内 skipped。"""
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=4,
        lease_expires_delta=-60,
        execution_epoch=1,
        stream_fencing_token=4,
    )
    other_seed = None
    if mutation == "rebound_other_job":
        other_seed = await _seed_v2_job(
            async_db_factory,
            status=JobStatus.RUNNING.value,
            lease_generation=4,
            lease_expires_delta=300,
            with_lease=False,
            execution_epoch=1,
            stream_fencing_token=4,
        )

    async with _live_bus(live_nats_url) as bus:
        await bus.kv_put(
            KV_JOB_PROGRESS, f"job.{seed['job_id']}",
            _progress_bytes(job_id=seed["job_id"], epoch=1, token=4),
        )
        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        candidates = [
            c for c in await renewer._scan_candidates()
            if c.job_id == seed["job_id"]
        ]
        assert len(candidates) == 1

        async with async_db_factory() as session:
            lease = await session.get(DeviceLease, seed["lease_id"])
            assert lease is not None
            if mutation == "released":
                lease.status = LeaseStatus.RELEASED.value
            else:
                assert other_seed is not None
                lease.job_id = int(other_seed["job_id"])
            await session.commit()

        outcome = await renewer._renew_candidate(
            candidates[0], now_dt=datetime.now(timezone.utc),
        )
        assert outcome == "skipped"
        async with async_db_factory() as session:
            lease = await session.get(DeviceLease, seed["lease_id"])
            assert lease is not None
            assert _utc(lease.expires_at) <= datetime.now(timezone.utc)


class _FakeRawMsg:
    def __init__(self, *, data: bytes, time_dt: Optional[datetime], headers=None):
        self.data = data
        self.time = time_dt
        self.headers = headers or {}


def _fake_bus_for_msg(msg):
    class _JS:
        async def get_msg(self, bucket, *, subject):
            assert bucket == f"KV_{KV_JOB_PROGRESS}"
            assert subject.startswith(f"$KV.{KV_JOB_PROGRESS}.job.")
            if isinstance(msg, BaseException):
                raise msg
            return msg

    return type("_FakeBus", (), {"jetstream": _JS()})()


@pytest.mark.asyncio
async def test_check_v2_job_progress_fresh_fences_and_tombstones():
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    base = dict(job_id=11, epoch=2, token=9, emitted_at_ms=now_ms)

    async def _check(msg, **overrides):
        kw = dict(job_id=11, expected_epoch=2, expected_lease_token=9, now_dt=now)
        kw.update(overrides)
        return await check_v2_job_progress_fresh(_fake_bus_for_msg(msg), **kw)

    ok_msg = _FakeRawMsg(data=_progress_bytes(**base), time_dt=now)
    assert await _check(ok_msg) is True
    # 客户端时钟未来偏斜在阈值内允许。
    skew_ok = _FakeRawMsg(
        data=_progress_bytes(**{**base, "emitted_at_ms": now_ms + 20_000}),
        time_dt=now,
    )
    assert await _check(skew_ok) is True

    assert await _check(_FakeRawMsg(data=ok_msg.data, time_dt=now, headers={"KV-Operation": "DEL"})) is False
    assert await _check(_FakeRawMsg(data=ok_msg.data, time_dt=now, headers={"kv-operation": "purge"})) is False
    assert await _check(_FakeRawMsg(data=ok_msg.data, time_dt=None)) is False
    assert await _check(_FakeRawMsg(data=ok_msg.data, time_dt=now - timedelta(seconds=151))) is False
    assert await _check(_FakeRawMsg(data=ok_msg.data, time_dt=now + timedelta(seconds=1))) is False
    assert await _check(_FakeRawMsg(data=b"not-a-proto", time_dt=now)) is False
    assert await _check(_FakeRawMsg(data=_progress_bytes(**{**base, "job_id": 12}), time_dt=now)) is False
    assert await _check(_FakeRawMsg(data=_progress_bytes(**{**base, "emitted_at_ms": now_ms + 31_000}), time_dt=now)) is False
    assert await _check(_fake_not_found_bus()) is False


def _fake_not_found_bus():
    return _fake_bus_for_msg(NotFoundError())


@pytest.mark.asyncio
async def test_check_v2_job_progress_fresh_timeout_and_cancellation():
    now = datetime.now(timezone.utc)

    class _HangJS:
        async def get_msg(self, *args, **kwargs):
            await asyncio.sleep(60)

    hang_bus = type("_B", (), {"jetstream": _HangJS()})()
    t0 = time.monotonic()
    assert await check_v2_job_progress_fresh(
        hang_bus, job_id=1, expected_epoch=1, expected_lease_token=1,
        now_dt=now, timeout_seconds=0.05,
    ) is False
    assert time.monotonic() - t0 < 2.0

    # 外部取消等待中的 task：CancelledError 必须透传，不得吞成 False。
    task = asyncio.create_task(check_v2_job_progress_fresh(
        hang_bus, job_id=1, expected_epoch=1, expected_lease_token=1,
        now_dt=now, timeout_seconds=30.0,
    ))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # get_msg 内部直接抛 CancelledError 同样透传。
    with pytest.raises(asyncio.CancelledError):
        await check_v2_job_progress_fresh(
            _fake_bus_for_msg(asyncio.CancelledError()),
            job_id=1, expected_epoch=1, expected_lease_token=1, now_dt=now,
        )


# ── 1c. #4777 R1：观测时间在 get_msg 返回后采样，拒绝真正未来时间戳 ─────────────


@pytest.mark.parametrize("status", [JobStatus.RUNNING.value, JobStatus.PENDING.value])
@pytest.mark.asyncio
async def test_v2_lease_renewer_samples_obs_now_after_get_msg_returns(
    async_db_factory, status,
):
    """R1：renew_once(now=None) 在 get_msg 期间推进时钟，读取期间写入的新鲜 KV 必须复活。"""
    t0 = datetime.now(timezone.utc)
    clock = {"t": t0}
    seed = await _seed_v2_job(
        async_db_factory,
        status=status,
        lease_generation=5,
        lease_expires_delta=-60,
        lease_renewed_age=420,
        execution_epoch=2,
        stream_fencing_token=5,
    )
    server_ts = t0 + timedelta(milliseconds=80)  # 晚于轮次起点 80ms

    class _JS:
        async def get_msg(self, bucket, *, subject):
            assert bucket == f"KV_{KV_JOB_PROGRESS}"
            # 模拟网络/排队耗时：get_msg 返回时服务端已写入 server_ts 且本地时钟推进
            clock["t"] = server_ts + timedelta(milliseconds=10)
            return _FakeRawMsg(
                data=_progress_bytes(
                    job_id=seed["job_id"],
                    epoch=2,
                    token=5,
                    emitted_at_ms=int(server_ts.timestamp() * 1000),
                ),
                time_dt=server_ts,
            )

    bus = type("_FakeBus", (), {"jetstream": _JS()})()
    renewer = V2LeaseRenewer(
        session_factory=async_db_factory,
        bus=bus,
        lease_ttl_seconds=300,
        now_provider=lambda: clock["t"],
    )
    stats = await renewer.renew_once()  # 不传固定 now（生产路径）
    assert stats == RenewalStats(
        scanned=1, renewed=1, rejected=0, errors=0, revived=1,
    )
    after = await _load_lease(async_db_factory, seed["lease_id"])
    expires_at = _utc(after["expires_at"])
    assert expires_at is not None
    expected_expiry = clock["t"] + timedelta(seconds=300)
    assert abs((expires_at - expected_expiry).total_seconds()) < 2.0


@pytest.mark.asyncio
async def test_v2_lease_renewer_live_nats_written_during_get_msg_is_revived(
    async_db_factory, live_nats_url, monkeypatch,
):
    """R1 真实 NATS：get_msg 执行期间才 kv_put 新鲜进度，server_ts 晚于轮次开始仍复活。"""
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=5,
        lease_expires_delta=-30,
        lease_renewed_age=400,
        execution_epoch=1,
        stream_fencing_token=5,
    )
    async with _live_bus(live_nats_url) as bus:
        original_get = bus.jetstream.get_msg
        written = {"done": False}

        async def write_then_get(*args, **kwargs):
            if not written["done"]:
                written["done"] = True
                now = datetime.now(timezone.utc)
                await bus.kv_put(
                    KV_JOB_PROGRESS,
                    f"job.{seed['job_id']}",
                    _progress_bytes(
                        job_id=seed["job_id"],
                        epoch=1,
                        token=5,
                        emitted_at_ms=int(now.timestamp() * 1000),
                    ),
                )
            return await original_get(*args, **kwargs)

        monkeypatch.setattr(bus.jetstream, "get_msg", write_then_get)
        renewer = V2LeaseRenewer(session_factory=async_db_factory, bus=bus)
        stats = await renewer.renew_once()  # 不传固定 now

    assert written["done"] is True
    assert stats.renewed == 1 and stats.revived == 1 and stats.rejected == 0


@pytest.mark.parametrize("future_kind", ["server_ts", "emitted_at"])
@pytest.mark.asyncio
async def test_v2_lease_renewer_rejects_true_future_timestamps_dynamic_obs_now(
    async_db_factory, future_kind,
):
    """R1 护栏：now_dt=None 动态观测模式下，真正未来 server_ts / 超 30s emitted_at 仍拒绝。"""
    fixed_now = datetime.now(timezone.utc)
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        lease_generation=5,
        lease_expires_delta=200,
        execution_epoch=1,
        stream_fencing_token=5,
    )
    if future_kind == "server_ts":
        server_ts = fixed_now + timedelta(seconds=10)
        emitted_ms = int(server_ts.timestamp() * 1000)
    else:
        server_ts = fixed_now - timedelta(seconds=1)
        emitted_ms = int((fixed_now + timedelta(seconds=31)).timestamp() * 1000)
    msg = _FakeRawMsg(
        data=_progress_bytes(
            job_id=seed["job_id"], epoch=1, token=5, emitted_at_ms=emitted_ms,
        ),
        time_dt=server_ts,
    )
    renewer = V2LeaseRenewer(
        session_factory=async_db_factory,
        bus=_fake_bus_for_msg(msg),
        now_provider=lambda: fixed_now,
    )
    stats = await renewer.renew_once()
    assert stats.scanned == 1
    assert stats.renewed == 0 and stats.revived == 0 and stats.rejected == 1


def test_recycle_once_skips_v2_but_reclaims_same_age_v1(
    db_session, monkeypatch,  # noqa: ARG001
):
    v2_pending = _seed_recycler_job(
        status=JobStatus.PENDING.value, age_seconds=240, is_v2=True,
    )
    v1_pending = _seed_recycler_job(
        status=JobStatus.PENDING.value, age_seconds=240, is_v2=False,
    )
    v2_running = _seed_recycler_job(
        status=JobStatus.RUNNING.value, age_seconds=1200, is_v2=True,
    )
    v1_running = _seed_recycler_job(
        status=JobStatus.RUNNING.value, age_seconds=1200, is_v2=False,
    )
    monkeypatch.setattr(recycler_mod, "_fill_deferred_post_completions", lambda db, current: 0)
    monkeypatch.setattr(recycler_mod, "_prune_steptrace_artifacts", lambda db, current: None)
    monkeypatch.setattr(recycler_mod, "schedule_emit", lambda *args, **kwargs: None)

    recycler_mod.recycle_once()

    db = SessionLocal()
    try:
        v2p = db.get(JobInstance, v2_pending["job_id"])
        v1p = db.get(JobInstance, v1_pending["job_id"])
        v2r = db.get(JobInstance, v2_running["job_id"])
        v1r = db.get(JobInstance, v1_running["job_id"])
        assert v2p is not None and v2p.status == JobStatus.PENDING.value
        assert v2r is not None and v2r.status == JobStatus.RUNNING.value
        assert v1p is not None and v1p.status == JobStatus.FAILED.value
        assert "pending_timeout" in (v1p.status_reason or "")
        assert v1r is not None and v1r.status == JobStatus.UNKNOWN.value
        assert "running_timeout" in (v1r.status_reason or "")
    finally:
        db.close()



def test_recycle_once_excludes_v2_patrol_stall_but_reclaims_v1(
    db_session, monkeypatch,  # noqa: ARG001
):
    now = datetime.now(timezone.utc)
    old_hb = now - timedelta(seconds=1200)
    patrol_pipeline = {
        "lifecycle": {
            "init": [],
            "patrol": {
                "interval_seconds": 60,
                "steps": [
                    {
                        "step_id": "patrol_step",
                        "action": "script:check_device",
                        "version": "v1.0.0",
                        "params": {},
                        "timeout_seconds": 30,
                        "retry": 0,
                    }
                ],
            },
            "teardown": [],
        }
    }
    v2_patrol = _seed_recycler_job(
        status=JobStatus.RUNNING.value,
        age_seconds=1200,
        is_v2=True,
        execution_state="PATROL_SLEEP",
        pipeline_def=patrol_pipeline,
        last_patrol_heartbeat_at=old_hb,
        fresh_coordinator=True,
    )
    v1_patrol = _seed_recycler_job(
        status=JobStatus.RUNNING.value,
        age_seconds=1200,
        is_v2=False,
        execution_state="PATROL_SLEEP",
        pipeline_def=patrol_pipeline,
        last_patrol_heartbeat_at=old_hb,
        fresh_coordinator=True,
    )
    monkeypatch.setattr(recycler_mod, "_fill_deferred_post_completions", lambda db, current: 0)
    monkeypatch.setattr(recycler_mod, "_prune_steptrace_artifacts", lambda db, current: None)
    monkeypatch.setattr(recycler_mod, "schedule_emit", lambda *args, **kwargs: None)

    recycler_mod.recycle_once()

    db = SessionLocal()
    try:
        v2_job = db.get(JobInstance, v2_patrol["job_id"])
        v1_job = db.get(JobInstance, v1_patrol["job_id"])
        assert v2_job is not None and v2_job.status == JobStatus.RUNNING.value
        assert v1_job is not None and v1_job.status == JobStatus.UNKNOWN.value
        assert "patrol_stall" in (v1_job.status_reason or "")
    finally:
        db.close()


# ── 3. reconciler Check 1：V2 PENDING 过期回收 + Device.status 复位 ─────────


@pytest.mark.asyncio
async def test_reconciler_check1_reclaims_expired_v2_pending_and_resets_device_status(
    async_db_factory,
):
    states = [
        (True, "device", "ONLINE"),
        (False, "offline", "OFFLINE"),
        (False, "unauthorized", "ERROR"),
    ]
    v2_seeds: list[tuple[dict[str, Any], str]] = []
    for adb_connected, adb_state, expected in states:
        seed = await _seed_v2_job(
            async_db_factory,
            status=JobStatus.PENDING.value,
            device_status="BUSY",
            adb_connected=adb_connected,
            adb_state=adb_state,
            lease_generation=3,
            lease_expires_delta=-30,
        )
        v2_seeds.append((seed, expected))

    debt_seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.PENDING.value,
        device_status="MAINTENANCE",
        lease_generation=3,
        lease_expires_delta=-30,
        disarm_results={
            "power-cycle": {
                "result": "readback_failed",
                "probe_evidence": "usb offline during probe",
            }
        },
    )
    v1_seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.PENDING.value,
        device_status="BUSY",
        lease_generation=3,
        lease_expires_delta=-30,
    )
    async with async_db_factory() as session:
        v1_state = (
            await session.execute(
                select(V2JobStreamState).where(
                    V2JobStreamState.job_id == v1_seed["job_id"]
                )
            )
        ).scalar_one()
        await session.delete(v1_state)
        await session.commit()

    async with async_db_factory() as session:
        unknown, failed, terminal = await reconciler_mod._reconcile_expired_leases(
            session
        )
        await session.commit()

    assert unknown == 0
    assert failed == len(states) + 1
    assert terminal == 0

    async with async_db_factory() as session:
        for seed, expected in v2_seeds:
            job = await session.get(JobInstance, seed["job_id"])
            assert job is not None
            assert job.status == JobStatus.FAILED.value
            assert job.status_reason == "v2_pending_lease_expired"
            assert job.ended_at is not None
            lease = await session.get(DeviceLease, seed["lease_id"])
            assert lease is not None and lease.status == LeaseStatus.RELEASED.value
            device = await session.get(Device, seed["device_id"])
            assert device is not None and device.status == expected

        debt_job = await session.get(JobInstance, debt_seed["job_id"])
        assert debt_job is not None and debt_job.status == JobStatus.FAILED.value
        debt_lease = await session.get(DeviceLease, debt_seed["lease_id"])
        assert debt_lease is not None
        assert debt_lease.status == LeaseStatus.ACTIVE.value
        assert debt_lease.lease_type == LeaseType.MAINTENANCE.value
        debt_device = await session.get(Device, debt_seed["device_id"])
        assert debt_device is not None and debt_device.status == "MAINTENANCE"
        debt_count = (
            await session.execute(
                select(func.count()).select_from(DeviceReturnDebt).where(
                    DeviceReturnDebt.device_id == debt_seed["device_id"]
                )
            )
        ).scalar_one()
        assert debt_count == 1

        v1_job = await session.get(JobInstance, v1_seed["job_id"])
        assert v1_job is not None and v1_job.status == JobStatus.PENDING.value
        v1_lease = await session.get(DeviceLease, v1_seed["lease_id"])
        assert v1_lease is not None and v1_lease.status == LeaseStatus.ACTIVE.value
        v1_device = await session.get(Device, v1_seed["device_id"])
        assert v1_device is not None and v1_device.status == "BUSY"


# ── 4. log_funnel_v2 / abort_v2 释租后的 Device.status 复位 ──────────────────


@pytest.mark.parametrize(
    ("adb_connected", "adb_state", "expected"),
    [
        (True, "device", "ONLINE"),
        (False, "offline", "OFFLINE"),
        (False, "unauthorized", "ERROR"),
    ],
)
@pytest.mark.asyncio
async def test_log_funnel_v2_completion_resets_device_status(
    async_db_factory, adb_connected, adb_state, expected,
):
    seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        device_status="BUSY",
        adb_connected=adb_connected,
        adb_state=adb_state,
        lease_generation=4,
        lease_expires_delta=300,
        stream_fencing_token=4,
    )
    result = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id=f"cid-{uuid.uuid4().hex}",
            plan_run_id=seed["plan_run_id"],
            root_plan_run_id=seed["plan_run_id"],
            job_id=seed["job_id"],
            host_id=seed["host_id"],
            device_serial=seed["serial"],
            execution_epoch=1,
            lease_fencing_token=4,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="a" * 64,
            log_stream_final_seq=0,
            log_occurrence_count=0,
            log_stream_complete=True,
        ),
        session_factory=async_db_factory,
        bus=_FakeNatsBus(),
    )
    assert result.ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    assert result.lease_disposition == "released"
    lease = await _load_lease(async_db_factory, seed["lease_id"])
    assert lease["status"] == LeaseStatus.RELEASED.value
    assert await _load_device_status(async_db_factory, seed["device_id"]) == expected


@pytest.mark.asyncio
async def test_log_funnel_v2_debt_or_non_busy_status_not_overwritten(
    async_db_factory,
):
    pipeline_def = {
        "lifecycle": {
            "init": [{"step_id": "s1", "action": "script:powercycle_setup"}],
            "patrol": [],
            "teardown": [{"step_id": "t1", "action": "script:powercycle_finish"}],
        }
    }
    debt_seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        device_status="MAINTENANCE",
        lease_generation=4,
        lease_expires_delta=300,
        pipeline_def=pipeline_def,
        stream_fencing_token=4,
    )
    debt_result = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id=f"cid-debt-{uuid.uuid4().hex}",
            plan_run_id=debt_seed["plan_run_id"],
            root_plan_run_id=debt_seed["plan_run_id"],
            job_id=debt_seed["job_id"],
            host_id=debt_seed["host_id"],
            device_serial=debt_seed["serial"],
            execution_epoch=1,
            lease_fencing_token=4,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_ABORTED,
            terminal_payload_digest="b" * 64,
            disarm_results=[
                agent_v2_pb2.FamilyDisarmResult(
                    obligation_family="power-cycle",
                    result=agent_v2_pb2.DISARM_RESULT_READBACK_FAILED,
                    probe_evidence="usb offline during probe",
                    disarm_action_name="powercycle_finish",
                )
            ],
            log_stream_complete=True,
        ),
        session_factory=async_db_factory,
        bus=_FakeNatsBus(),
    )
    assert debt_result.lease_disposition == "converted_to_maintenance_debt"
    assert await _load_device_status(async_db_factory, debt_seed["device_id"]) == "MAINTENANCE"

    non_busy_seed = await _seed_v2_job(
        async_db_factory,
        status=JobStatus.RUNNING.value,
        device_status="ONLINE",
        adb_connected=False,
        adb_state="offline",
        lease_generation=4,
        lease_expires_delta=300,
        stream_fencing_token=4,
    )
    non_busy_result = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id=f"cid-nonbusy-{uuid.uuid4().hex}",
            plan_run_id=non_busy_seed["plan_run_id"],
            root_plan_run_id=non_busy_seed["plan_run_id"],
            job_id=non_busy_seed["job_id"],
            host_id=non_busy_seed["host_id"],
            device_serial=non_busy_seed["serial"],
            execution_epoch=1,
            lease_fencing_token=4,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="c" * 64,
            log_stream_complete=True,
        ),
        session_factory=async_db_factory,
        bus=_FakeNatsBus(),
    )
    assert non_busy_result.lease_disposition == "released"
    assert await _load_device_status(async_db_factory, non_busy_seed["device_id"]) == "ONLINE"


async def _seed_abort_set_a_job(
    factory: async_sessionmaker[AsyncSession],
    *,
    device_status: str = "BUSY",
    adb_connected: bool = True,
    adb_state: str = "device",
    lease_generation: int = 4,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:10]
    host_id = f"rb1-abort-host-{suffix}"
    serial = f"RB1-ABORT-{suffix}"
    async with factory() as session:
        session.add(
            Host(
                id=host_id,
                hostname=host_id,
                status=HostStatus.ONLINE.value,
                last_heartbeat=now,
                last_agent_instance_id="inst-rb1",
            )
        )
        device = Device(
            serial=serial,
            host_id=host_id,
            model="NX3",
            platform="MTK",
            status=device_status,
            adb_connected=adb_connected,
            adb_state=adb_state,
            lease_generation=lease_generation,
            last_seen=now,
        )
        session.add(device)
        await session.flush()
        plan = Plan(name=f"rb1-abort-plan-{suffix}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()
        run = PlanRun(
            plan_id=int(plan.id),
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            chain_role="root",
            chain_index=0,
            plan_snapshot={"plan": {"name": plan.name}, "steps": []},
            run_context={"execution_engine": "v2", "dispatch_state": {"status": "publishing"}},
            started_at=now,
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
            status=JobStatus.PENDING.value,
            pipeline_def=DEFAULT_PIPELINE_DEF,
        )
        session.add(job)
        await session.flush()
        lease = DeviceLease(
            device_id=int(device.id),
            job_id=int(job.id),
            host_id=host_id,
            lease_type=LeaseType.JOB.value,
            status=LeaseStatus.ACTIVE.value,
            fencing_token=f"{device.id}:{lease_generation}:tok-{suffix}",
            lease_generation=lease_generation,
            agent_instance_id="inst-rb1",
            acquired_at=now,
            renewed_at=now,
            expires_at=now + timedelta(seconds=300),
        )
        session.add(lease)
        session.add(
            V2JobStreamState(
                job_id=int(job.id),
                plan_run_id=int(run.id),
                root_plan_run_id=int(run.id),
                host_id=host_id,
                device_serial=serial,
                platform="MTK",
                execution_epoch=1,
                lease_fencing_token=lease_generation,
            )
        )
        run.run_context = {
            "execution_engine": "v2",
            "dispatch_state": {"status": "publishing"},
            "v2_dispatch_outbox": [
                {
                    "command_id": f"dispatch-{job.id}-e1",
                    "plan_run_id": int(run.id),
                    "root_plan_run_id": int(run.id),
                    "job_id": int(job.id),
                    "host_id": host_id,
                    "device_serial": serial,
                    "execution_epoch": 1,
                    "lease_fencing_token": lease_generation,
                    "specialty_key": "stability",
                    "effective_duration_seconds": 60,
                    "steps": [],
                }
            ],
        }
        flag_modified(run, "run_context")
        await session.commit()
        return {
            "plan_run_id": int(run.id),
            "job_id": int(job.id),
            "device_id": int(device.id),
            "lease_id": int(lease.id),
        }


@pytest.mark.parametrize(
    ("device_status", "adb_connected", "adb_state", "expected"),
    [
        ("BUSY", True, "device", "ONLINE"),
        ("BUSY", False, "offline", "OFFLINE"),
        ("BUSY", False, "unauthorized", "ERROR"),
        ("MAINTENANCE", True, "device", "MAINTENANCE"),
    ],
)
@pytest.mark.asyncio
async def test_abort_v2_set_a_resets_device_status(
    async_db_factory, device_status, adb_connected, adb_state, expected,
):
    seed = await _seed_abort_set_a_job(
        async_db_factory,
        device_status=device_status,
        adb_connected=adb_connected,
        adb_state=adb_state,
    )
    async with async_db_factory() as session:
        result = await abort_plan_run_v2(
            session,
            plan_run_id=seed["plan_run_id"],
            reason="operator_cancel",
            operator="alice",
            bus=_FakeNatsBus(),
        )
    assert result.aborted_jobs == [seed["job_id"]]
    assert result.commands_published == 0
    lease = await _load_lease(async_db_factory, seed["lease_id"])
    assert lease["status"] == LeaseStatus.RELEASED.value
    assert await _load_device_status(async_db_factory, seed["device_id"]) == expected


# ── 5. main lifespan 关停顺序 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_lifespan_cleanup_stops_v2_lease_renewer_before_close_nats_bus(
    monkeypatch,
):
    import backend.main as main_mod

    events: list[str] = []

    async def _stop_renewer():
        events.append("stop_v2_lease_renewer")

    async def _close_nats():
        events.append("close_nats_bus")

    async def _noop_async(*_args, **_kwargs):
        return None

    monkeypatch.setattr(main_mod, "stop_v2_lease_renewer", _stop_renewer)
    monkeypatch.setattr(main_mod, "close_nats_bus", _close_nats)
    for name in (
        "stop_log_funnel_consumer",
        "stop_job_progress_bridge",
        "stop_event_hub",
        "stop_presence_watcher",
        "stop_saq_worker",
        "stop_saq_producer",
    ):
        if hasattr(main_mod, name):
            monkeypatch.setattr(main_mod, name, _noop_async)
    monkeypatch.setattr(main_mod, "close_object_store", lambda: None)

    class _DummyEngine:
        async def dispose(self):
            return None

    monkeypatch.setattr(main_mod, "async_engine", _DummyEngine())
    monkeypatch.setattr(main_mod, "redis_client", None, raising=False)

    await main_mod._lifespan_cleanup(None)
    assert "stop_v2_lease_renewer" in events
    assert "close_nats_bus" in events
    assert events.index("stop_v2_lease_renewer") < events.index("close_nats_bus")
    source = (
        Path(__file__).resolve().parents[2] / "backend" / "main.py"
    ).read_text(encoding="utf-8")
    assert "is_admission_v2_enabled() or is_log_funnel_v2_enabled()" in source
    assert "await start_v2_lease_renewer()" in source
