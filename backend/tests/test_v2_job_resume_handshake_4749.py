"""#4749 Unit 2：V2 JobResumeRequest/Response 恢复握手与 durable consumer 热升级测试。

覆盖矩阵（载体 `#4749` Unit 2）：
- 同 ``request_id`` 崩溃/发布失败重投幂等（绝不二次升代次、绝不误判 stale）；
- 确定性拒绝路径（旧代次、终态、失租、归属他作业、围栏令牌不匹配、主机/序列号不匹配、
  stream_state_missing、job_not_found）与 DB 零变更；
- 健康 ``RUNNING`` / ``PENDING`` 重连探活仅续租；
- 毒丸载荷 与 ``dispatch_funnel_envelope_bytes`` 路由；
- 存量 durable consumer ``filter_subjects`` 原地热升级（含 ``_consume_loop`` 接线）；
- 契约 v1.1：丢回包同 ``request_id`` 重放（``_last_resume`` 账本）、极端双重超时 A2
  单调升代次、不同 ``request_id`` 旧代次零放宽拒绝、终态结算清理 ``_last_resume``。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
from types import SimpleNamespace
from typing import Any, Optional
import uuid

import pytest
from nats.errors import TimeoutError as NatsTimeoutError
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy, ReplayPolicy
from nats.js.errors import NotFoundError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.core.database import normalize_async_database_url
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import LogFunnelV2Settings, reset_v2_infra_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.log_funnel_v2 import (
    FUNNEL_FILTER_SUBJECTS,
    JobResumeResult,
    PoisonPayloadError,
    V2LogFunnelConsumer,
    _ensure_durable_consumer_filter_subjects,
    dispatch_funnel_envelope_bytes,
    host_command_subject,
    ingest_job_completion,
    ingest_job_resume_request,
)
from backend.services.v2_lease_renewer import DEFAULT_LEASE_TTL_SECONDS

LEGACY_FUNNEL_SUBJECTS: tuple[str, ...] = (
    "stp.events.job.*.launch",
    "stp.events.job.*.collector_health",
    "stp.events.job.*.log_occurrence",
    "stp.events.job.*.complete",
    "stp.events.host.upload_receipt.*",
)

RESUME_FILTER_SUBJECT = "stp.events.job.*.resume_request"


class _FakeNatsBus:
    def __init__(self, *, fail_next_publish: bool = False) -> None:
        self.is_connected = True
        self.published: list[tuple[str, bytes, Optional[str]]] = []
        self.fail_next_publish = fail_next_publish

    async def publish_jetstream(
        self,
        subject: str,
        payload: bytes,
        *,
        msg_id: Optional[str] = None,
        **_kwargs: Any,
    ) -> object:
        if self.fail_next_publish:
            self.fail_next_publish = False
            raise RuntimeError("simulated transient NATS publish failure")
        self.published.append((subject, payload, msg_id))
        return object()


@dataclass
class _FakeJetStreamMsg:
    subject: str
    data: bytes
    acked: bool = False
    termed: bool = False
    naked: bool = False
    nak_delay: Optional[float] = None

    async def ack(self) -> None:
        self.acked = True

    async def term(self) -> None:
        self.termed = True

    async def nak(self, delay: Optional[float] = None) -> None:
        self.naked = True
        self.nak_delay = delay


@pytest.fixture(autouse=True)
def _reset_v2_settings():
    reset_v2_infra_settings_cache()
    yield
    reset_v2_infra_settings_cache()


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed_graph(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str,
    serial: str,
    job_status: str = JobStatus.UNKNOWN.value,
    lease_generation: int = 5,
    lease_status: str = LeaseStatus.ACTIVE.value,
    lease_type: str = LeaseType.JOB.value,
    lease_expires_delta_seconds: float = -60.0,
    state_epoch: int = 1,
    state_lease_token: int = 5,
    state_host_id: Optional[str] = None,
    state_device_serial: Optional[str] = None,
    state_terminal_status: Optional[str] = None,
    state_job_id: Optional[int] = None,
    collector_health_seq: int = 0,
    create_job: bool = True,
    create_lease: bool = True,
    create_state: bool = True,
    job_status_reason: Optional[str] = None,
    job_ended_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """创建 Host/Device/Plan/PlanRun/JobInstance (+DeviceLease, V2JobStreamState)。"""
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:8]
    async with factory() as session:
        host = Host(
            id=host_id, hostname=host_id, status="ONLINE", ip_address="198.51.100.10",
        )
        session.add(host)
        await session.flush()

        device = Device(
            serial=serial,
            host_id=host_id,
            status="BUSY",
            adb_connected=True,
            lease_generation=lease_generation,
        )
        session.add(device)
        await session.flush()

        plan = Plan(name=f"resume-plan-{suffix}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()

        pr = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.RUNNING.value,
            plan_snapshot={"plan": {"name": plan.name}, "steps": []},
            run_type="MANUAL",
            total_job_count=1,
        )
        session.add(pr)
        await session.flush()

        job_id: Optional[int] = None
        if create_job:
            job = JobInstance(
                plan_run_id=pr.id,
                plan_id=plan.id,
                device_id=device.id,
                host_id=host_id,
                status=job_status,
                status_reason=job_status_reason,
                ended_at=job_ended_at,
                pipeline_def={"lifecycle": {"init": [], "patrol": [], "teardown": []}},
            )
            session.add(job)
            await session.flush()
            job_id = int(job.id)

        lease_id: Optional[int] = None
        if create_lease and job_id is not None:
            lease = DeviceLease(
                device_id=device.id,
                job_id=job_id,
                host_id=host_id,
                lease_type=lease_type,
                status=lease_status,
                fencing_token=f"{device.id}:{lease_generation}:tok-{suffix}",
                lease_generation=lease_generation,
                agent_instance_id="agent-v2-test",
                acquired_at=now,
                renewed_at=now,
                expires_at=now + timedelta(seconds=lease_expires_delta_seconds),
            )
            session.add(lease)
            await session.flush()
            lease_id = int(lease.id)

        if create_state:
            resolved_state_job_id = (
                state_job_id if state_job_id is not None else int(job_id or 0)
            )
            session.add(
                V2JobStreamState(
                    job_id=resolved_state_job_id,
                    plan_run_id=int(pr.id),
                    root_plan_run_id=int(pr.id),
                    host_id=state_host_id if state_host_id is not None else host_id,
                    device_serial=(
                        state_device_serial if state_device_serial is not None else serial
                    ),
                    platform="MTK",
                    execution_epoch=state_epoch,
                    lease_fencing_token=state_lease_token,
                    terminal_status=state_terminal_status,
                    collector_health_seq=collector_health_seq,
                )
            )

        await session.commit()
        return {
            "plan_run_id": int(pr.id),
            "device_id": int(device.id),
            "job_id": job_id,
            "lease_id": lease_id,
            "host_id": host_id,
            "serial": serial,
        }


async def _snapshot(
    factory: async_sessionmaker[AsyncSession],
    job_id: int,
    *,
    state_job_id: Optional[int] = None,
) -> dict[str, Any]:
    target_state_job_id = state_job_id if state_job_id is not None else job_id
    async with factory() as session:
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == target_state_job_id)
            )
        ).scalar_one_or_none()
        job = await session.get(JobInstance, job_id)
        leases = (
            await session.execute(select(DeviceLease).order_by(DeviceLease.id))
        ).scalars().all()
        return {
            "job_status": job.status if job is not None else None,
            "job_status_reason": job.status_reason if job is not None else None,
            "job_ended_at": job.ended_at if job is not None else None,
            "state_epoch": int(state.execution_epoch) if state is not None else None,
            "state_lease_token": (
                int(state.lease_fencing_token) if state is not None else None
            ),
            "state_collector_health_seq": (
                int(state.collector_health_seq) if state is not None else None
            ),
            "state_updated_at": state.updated_at if state is not None else None,
            "state_terminal_status": (
                state.terminal_status if state is not None else None
            ),
            "state_metrics_json": (
                state.metrics_json if state is not None else None
            ),
            "leases": [
                (
                    int(lease.id),
                    lease.status,
                    lease.lease_type,
                    int(lease.job_id) if lease.job_id is not None else None,
                    int(lease.lease_generation or 0),
                    lease.renewed_at,
                    lease.expires_at,
                )
                for lease in leases
            ],
        }


async def _send_resume(
    factory: async_sessionmaker[AsyncSession],
    bus: _FakeNatsBus,
    *,
    request_id: str,
    job_id: int,
    host_id: str = "",
    device_serial: str = "",
    epoch: int = 1,
    token: int = 5,
    attempt: int = 1,
    now: Optional[datetime] = None,
) -> JobResumeResult:
    ts = now or datetime.now(timezone.utc)
    return await ingest_job_resume_request(
        agent_v2_pb2.JobResumeRequest(
            request_id=request_id,
            job_id=job_id,
            host_id=host_id,
            device_serial=device_serial,
            current_execution_epoch=epoch,
            lease_fencing_token=token,
            resume_attempt=attempt,
            requested_at_unix_ms=int(ts.timestamp() * 1000),
        ),
        session_factory=factory,
        bus=bus,
        now=ts,
    )


def _decode_published(bus: _FakeNatsBus) -> list[tuple[str, agent_v2_pb2.Envelope]]:
    out: list[tuple[str, agent_v2_pb2.Envelope]] = []
    for subject, payload, _msg_id in bus.published:
        env = agent_v2_pb2.Envelope()
        env.ParseFromString(payload)
        out.append((subject, env))
    return out


def _resume_envelope_bytes(**overrides: Any) -> bytes:
    fields: dict[str, Any] = {
        "request_id": "req-poison",
        "job_id": 1,
        "host_id": "h-poison",
        "device_serial": "SER-POISON",
        "current_execution_epoch": 1,
        "lease_fencing_token": 5,
        "resume_attempt": 1,
    }
    fields.update(overrides)
    return agent_v2_pb2.Envelope(
        schema_version=2,
        job_resume_request=agent_v2_pb2.JobResumeRequest(**fields),
    ).SerializeToString()


async def _load_lease(
    factory: async_sessionmaker[AsyncSession], lease_id: int,
) -> DeviceLease:
    async with factory() as session:
        lease = await session.get(DeviceLease, lease_id)
        assert lease is not None
        return lease


async def _force_job_state(
    factory: async_sessionmaker[AsyncSession],
    job_id: int,
    *,
    status: str,
    status_reason: str,
    ended_at: Optional[datetime] = None,
) -> None:
    """模拟 reconciler 将作业翻转为 UNKNOWN 并覆写 ``status_reason``。"""
    async with factory() as session:
        job = await session.get(JobInstance, job_id)
        assert job is not None
        job.status = status
        job.status_reason = status_reason
        job.ended_at = ended_at
        await session.commit()


async def _set_lease_expiry(
    factory: async_sessionmaker[AsyncSession],
    lease_id: int,
    expires_at: datetime,
) -> None:
    async with factory() as session:
        lease = await session.get(DeviceLease, lease_id)
        assert lease is not None
        lease.expires_at = expires_at
        await session.commit()


async def _load_state(
    factory: async_sessionmaker[AsyncSession], job_id: int,
) -> V2JobStreamState:
    async with factory() as session:
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        return state


# ── 1. 崩溃/发布失败后同 request_id 重投幂等 ──────────────────────────────────


@pytest.mark.asyncio
async def test_resume_redelivery_same_request_id_is_idempotent_after_publish_failure(
    async_db_factory,
):
    bus = _FakeNatsBus()
    host = f"h-res-{uuid.uuid4().hex[:6]}"
    serial = f"SER-R-{uuid.uuid4().hex[:6]}"
    seed = await _seed_graph(async_db_factory, host_id=host, serial=serial)
    job_id = seed["job_id"]
    lease_id = seed["lease_id"]
    t0 = datetime.now(timezone.utc)

    # 首次：事务提交成功后 NATS 发布失败 → 上抛由 JetStream nak 重投
    bus.fail_next_publish = True
    with pytest.raises(RuntimeError, match="simulated transient NATS publish failure"):
        await _send_resume(
            async_db_factory, bus,
            request_id="req-idem", job_id=job_id, host_id=host,
            device_serial=serial, epoch=1, token=5, now=t0,
        )
    assert bus.published == []

    async with async_db_factory() as session:
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        job = await session.get(JobInstance, job_id)
        assert job is not None
        assert state.execution_epoch == 2
        assert job.status == JobStatus.RUNNING.value
        assert job.status_reason == "v2_resume_granted:req-idem:e1->2"
    lease_first = await _load_lease(async_db_factory, lease_id)
    expires_after_first = lease_first.expires_at

    # 同 request_id（epoch=1）重投：命中幂等分支，绝不升到 e3、绝不报 stale
    t1 = t0 + timedelta(seconds=10)
    result = await _send_resume(
        async_db_factory, bus,
        request_id="req-idem", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, now=t1,
    )
    assert result.granted is True
    assert result.granted_execution_epoch == 2
    assert result.lease_fencing_token == 5
    assert result.reject_reason == ""
    assert result.idempotent_replay is True

    async with async_db_factory() as session:
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        job = await session.get(JobInstance, job_id)
        assert job is not None
        assert state.execution_epoch == 2  # 不二次递增
        assert job.status == JobStatus.RUNNING.value
        assert job.status_reason == "v2_resume_granted:req-idem:e1->2"
    lease_second = await _load_lease(async_db_factory, lease_id)
    assert lease_second.renewed_at == t1
    assert lease_second.expires_at == max(
        expires_after_first, t1 + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS)
    )

    published = _decode_published(bus)
    assert len(published) == 1
    subject, env = published[0]
    assert subject == host_command_subject(host, "resume_response")
    assert env.schema_version == 2
    assert env.trace_id == f"resume-resp:{job_id}:req-idem"
    resp = env.job_resume_response
    assert resp.request_id == "req-idem"
    assert resp.job_id == job_id
    assert resp.granted is True
    assert resp.granted_execution_epoch == 2
    assert resp.lease_fencing_token == 5
    assert resp.reject_reason == ""
    assert resp.responded_at_unix_ms == int(t1.timestamp() * 1000)


@pytest.mark.asyncio
async def test_resume_publish_failure_naks_and_redelivery_resends_granted_response(
    async_db_factory,
):
    bus = _FakeNatsBus()
    host = f"h-nak-{uuid.uuid4().hex[:6]}"
    serial = f"SER-N-{uuid.uuid4().hex[:6]}"
    seed = await _seed_graph(async_db_factory, host_id=host, serial=serial)
    job_id = seed["job_id"]
    msg_bytes = _resume_envelope_bytes(
        request_id="req-nak",
        job_id=job_id,
        host_id=host,
        device_serial=serial,
        current_execution_epoch=1,
        lease_fencing_token=5,
    )
    consumer = V2LogFunnelConsumer(
        bus=bus,  # type: ignore[arg-type]
        session_factory=async_db_factory,
    )

    # 第一次：提交成功但响应发布失败 → nak(delay=2.0) 等待 JetStream 重投
    bus.fail_next_publish = True
    msg1 = _FakeJetStreamMsg(
        subject=f"stp.events.job.{job_id}.resume_request", data=msg_bytes,
    )
    await consumer._handle_message(msg1, bus)  # type: ignore[arg-type]
    assert msg1.naked is True
    assert msg1.nak_delay == 2.0
    assert msg1.acked is False
    assert msg1.termed is False

    # 重投同一消息：命中幂等分支并补发 granted=true 响应
    msg2 = _FakeJetStreamMsg(
        subject=f"stp.events.job.{job_id}.resume_request", data=msg_bytes,
    )
    await consumer._handle_message(msg2, bus)  # type: ignore[arg-type]
    assert msg2.acked is True
    assert msg2.naked is False
    assert msg2.termed is False

    async with async_db_factory() as session:
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        job = await session.get(JobInstance, job_id)
        assert job is not None
        assert state.execution_epoch == 2
        assert job.status == JobStatus.RUNNING.value

    published = _decode_published(bus)
    assert len(published) == 1
    subject, env = published[0]
    assert subject == host_command_subject(host, "resume_response")
    assert env.job_resume_response.granted is True
    assert env.job_resume_response.granted_execution_epoch == 2
    assert env.job_resume_response.request_id == "req-nak"


# ── 2. 防脑裂：不同 request_id 携带旧/不匹配代次 → stale_execution_epoch ────


@pytest.mark.asyncio
async def test_resume_rejects_stale_execution_epoch_for_other_request_ids(async_db_factory):
    bus = _FakeNatsBus()
    host = f"h-stale-{uuid.uuid4().hex[:6]}"
    serial = f"SER-S-{uuid.uuid4().hex[:6]}"
    seed = await _seed_graph(async_db_factory, host_id=host, serial=serial)
    job_id = seed["job_id"]
    t0 = datetime.now(timezone.utc)

    ok = await _send_resume(
        async_db_factory, bus,
        request_id="req-ok", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, now=t0,
    )
    assert ok.granted is True
    assert ok.granted_execution_epoch == 2
    assert ok.idempotent_replay is False
    published_before = len(bus.published)

    before = await _snapshot(async_db_factory, job_id)
    # 不同 request_id 携带旧代次 e1（库内已 e2）→ 严格拒绝且 DB 零变更
    stale = await _send_resume(
        async_db_factory, bus,
        request_id="req-old", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, now=t0 + timedelta(seconds=5),
    )
    assert stale.granted is False
    assert stale.reject_reason == "stale_execution_epoch"
    assert stale.granted_execution_epoch == 0
    assert stale.idempotent_replay is False
    assert await _snapshot(async_db_factory, job_id) == before

    # 超前代次同样是不匹配代次
    future = await _send_resume(
        async_db_factory, bus,
        request_id="req-future", job_id=job_id, host_id=host,
        device_serial=serial, epoch=3, token=5, now=t0 + timedelta(seconds=6),
    )
    assert future.granted is False
    assert future.reject_reason == "stale_execution_epoch"
    assert await _snapshot(async_db_factory, job_id) == before

    responses = [env.job_resume_response for _s, env in _decode_published(bus)[published_before:]]
    assert [r.request_id for r in responses] == ["req-old", "req-future"]
    assert all(r.granted is False and r.reject_reason == "stale_execution_epoch" for r in responses)


# ── 3. 确定性拒绝路径（终态/失租/归属/令牌/身份/缺行） ────────────────────────


@pytest.mark.asyncio
async def test_resume_rejects_terminal_job_statuses(async_db_factory):
    bus = _FakeNatsBus()
    cases = [
        (JobStatus.COMPLETED.value, JobStatus.COMPLETED.value),
        (JobStatus.FAILED.value, None),
        (JobStatus.ABORTED.value, JobStatus.ABORTED.value),
    ]
    for status, state_terminal in cases:
        host = f"h-term-{status.lower()}-{uuid.uuid4().hex[:6]}"
        serial = f"SER-T-{uuid.uuid4().hex[:6]}"
        seed = await _seed_graph(
            async_db_factory,
            host_id=host,
            serial=serial,
            job_status=status,
            state_terminal_status=state_terminal,
        )
        before = await _snapshot(async_db_factory, seed["job_id"])
        result = await _send_resume(
            async_db_factory, bus,
            request_id=f"req-term-{status}", job_id=seed["job_id"],
            host_id=host, device_serial=serial, epoch=1, token=5,
        )
        assert result.granted is False
        assert result.reject_reason == f"job_already_terminal:{status}"
        assert await _snapshot(async_db_factory, seed["job_id"]) == before

    responses = [env.job_resume_response for _s, env in _decode_published(bus)]
    assert [r.reject_reason for r in responses] == [
        "job_already_terminal:COMPLETED",
        "job_already_terminal:FAILED",
        "job_already_terminal:ABORTED",
    ]
    assert all(r.granted is False for r in responses)


@pytest.mark.asyncio
async def test_resume_rejects_lease_missing(async_db_factory):
    bus = _FakeNatsBus()

    # (1) 租约已释放（RELEASED，无 ACTIVE 租约）
    host_rel = f"h-rel-{uuid.uuid4().hex[:6]}"
    serial_rel = f"SER-REL-{uuid.uuid4().hex[:6]}"
    seed_rel = await _seed_graph(
        async_db_factory,
        host_id=host_rel,
        serial=serial_rel,
        lease_status=LeaseStatus.RELEASED.value,
    )
    before_rel = await _snapshot(async_db_factory, seed_rel["job_id"])
    res_rel = await _send_resume(
        async_db_factory, bus,
        request_id="req-lease-released", job_id=seed_rel["job_id"],
        host_id=host_rel, device_serial=serial_rel,
    )
    assert res_rel.granted is False
    assert res_rel.reject_reason == "lease_missing"
    assert await _snapshot(async_db_factory, seed_rel["job_id"]) == before_rel

    # (2) 完全没有租约行
    host_none = f"h-nolease-{uuid.uuid4().hex[:6]}"
    serial_none = f"SER-NL-{uuid.uuid4().hex[:6]}"
    seed_none = await _seed_graph(
        async_db_factory,
        host_id=host_none,
        serial=serial_none,
        create_lease=False,
    )
    before_none = await _snapshot(async_db_factory, seed_none["job_id"])
    res_none = await _send_resume(
        async_db_factory, bus,
        request_id="req-lease-absent", job_id=seed_none["job_id"],
        host_id=host_none, device_serial=serial_none,
    )
    assert res_none.granted is False
    assert res_none.reject_reason == "lease_missing"
    assert await _snapshot(async_db_factory, seed_none["job_id"]) == before_none

    responses = [env.job_resume_response for _s, env in _decode_published(bus)]
    assert [r.reject_reason for r in responses] == ["lease_missing", "lease_missing"]


@pytest.mark.asyncio
async def test_resume_rejects_lease_owned_by_other(async_db_factory):
    bus = _FakeNatsBus()

    # (1) ACTIVE 租约指向其他作业
    host_a = f"h-own-a-{uuid.uuid4().hex[:6]}"
    serial_a = f"SER-OA-{uuid.uuid4().hex[:6]}"
    seed_a = await _seed_graph(async_db_factory, host_id=host_a, serial=serial_a)
    host_b = f"h-own-b-{uuid.uuid4().hex[:6]}"
    serial_b = f"SER-OB-{uuid.uuid4().hex[:6]}"
    seed_b = await _seed_graph(
        async_db_factory,
        host_id=host_b,
        serial=serial_b,
        job_status=JobStatus.RUNNING.value,
        create_lease=False,
        create_state=False,
    )
    async with async_db_factory() as session:
        lease = await session.get(DeviceLease, seed_a["lease_id"])
        assert lease is not None
        lease.job_id = seed_b["job_id"]
        await session.commit()
    before_a = await _snapshot(async_db_factory, seed_a["job_id"])
    res_a = await _send_resume(
        async_db_factory, bus,
        request_id="req-owned-other", job_id=seed_a["job_id"],
        host_id=host_a, device_serial=serial_a,
    )
    assert res_a.granted is False
    assert res_a.reject_reason == "lease_owned_by_other"
    assert await _snapshot(async_db_factory, seed_a["job_id"]) == before_a

    # (2) ACTIVE 租约类型不是 JOB（例如 SCRIPT）
    host_c = f"h-own-c-{uuid.uuid4().hex[:6]}"
    serial_c = f"SER-OC-{uuid.uuid4().hex[:6]}"
    seed_c = await _seed_graph(
        async_db_factory,
        host_id=host_c,
        serial=serial_c,
        lease_type=LeaseType.SCRIPT.value,
    )
    before_c = await _snapshot(async_db_factory, seed_c["job_id"])
    res_c = await _send_resume(
        async_db_factory, bus,
        request_id="req-lease-script", job_id=seed_c["job_id"],
        host_id=host_c, device_serial=serial_c,
    )
    assert res_c.granted is False
    assert res_c.reject_reason == "lease_owned_by_other"
    assert await _snapshot(async_db_factory, seed_c["job_id"]) == before_c

    responses = [env.job_resume_response for _s, env in _decode_published(bus)]
    assert [r.reject_reason for r in responses] == [
        "lease_owned_by_other",
        "lease_owned_by_other",
    ]


@pytest.mark.asyncio
async def test_resume_rejects_lease_fencing_and_stream_token_mismatches(async_db_factory):
    bus = _FakeNatsBus()

    # (1) active_lease.lease_generation != request token
    host_lg = f"h-lgen-{uuid.uuid4().hex[:6]}"
    serial_lg = f"SER-LG-{uuid.uuid4().hex[:6]}"
    seed_lg = await _seed_graph(
        async_db_factory,
        host_id=host_lg,
        serial=serial_lg,
        lease_generation=6,
        state_lease_token=5,
    )
    before_lg = await _snapshot(async_db_factory, seed_lg["job_id"])
    res_lg = await _send_resume(
        async_db_factory, bus,
        request_id="req-lease-token", job_id=seed_lg["job_id"],
        host_id=host_lg, device_serial=serial_lg, epoch=1, token=5,
    )
    assert res_lg.granted is False
    assert res_lg.reject_reason == "lease_fencing_token_mismatch"
    assert await _snapshot(async_db_factory, seed_lg["job_id"]) == before_lg

    # (2) lease 匹配但 state.lease_fencing_token 非 0 且不一致
    host_st = f"h-sttok-{uuid.uuid4().hex[:6]}"
    serial_st = f"SER-ST-{uuid.uuid4().hex[:6]}"
    seed_st = await _seed_graph(
        async_db_factory,
        host_id=host_st,
        serial=serial_st,
        lease_generation=5,
        state_lease_token=7,
    )
    before_st = await _snapshot(async_db_factory, seed_st["job_id"])
    res_st = await _send_resume(
        async_db_factory, bus,
        request_id="req-stream-token", job_id=seed_st["job_id"],
        host_id=host_st, device_serial=serial_st, epoch=1, token=5,
    )
    assert res_st.granted is False
    assert res_st.reject_reason == "stream_lease_token_mismatch"
    assert await _snapshot(async_db_factory, seed_st["job_id"]) == before_st

    responses = [env.job_resume_response for _s, env in _decode_published(bus)]
    assert [r.reject_reason for r in responses] == [
        "lease_fencing_token_mismatch",
        "stream_lease_token_mismatch",
    ]


@pytest.mark.asyncio
async def test_resume_rejects_host_and_device_serial_mismatches(async_db_factory):
    bus = _FakeNatsBus()

    # (1) 请求 host 与 state/job host 不一致
    host_h = f"h-hostm-{uuid.uuid4().hex[:6]}"
    serial_h = f"SER-HM-{uuid.uuid4().hex[:6]}"
    seed_h = await _seed_graph(async_db_factory, host_id=host_h, serial=serial_h)
    before_h = await _snapshot(async_db_factory, seed_h["job_id"])
    res_h = await _send_resume(
        async_db_factory, bus,
        request_id="req-host-mismatch", job_id=seed_h["job_id"],
        host_id="other-host-xyz", device_serial=serial_h,
    )
    assert res_h.granted is False
    assert res_h.reject_reason == "host_mismatch"
    assert await _snapshot(async_db_factory, seed_h["job_id"]) == before_h

    # (2) 请求 host 等于 job host，但 state.host_id 不同
    host_s = f"h-statehost-{uuid.uuid4().hex[:6]}"
    serial_s = f"SER-SH-{uuid.uuid4().hex[:6]}"
    seed_s = await _seed_graph(
        async_db_factory,
        host_id=host_s,
        serial=serial_s,
        state_host_id="state-host-other",
    )
    before_s = await _snapshot(async_db_factory, seed_s["job_id"])
    res_s = await _send_resume(
        async_db_factory, bus,
        request_id="req-state-host-mismatch", job_id=seed_s["job_id"],
        host_id=host_s, device_serial=serial_s,
    )
    assert res_s.granted is False
    assert res_s.reject_reason == "host_mismatch"
    assert await _snapshot(async_db_factory, seed_s["job_id"]) == before_s

    # (3) 请求 device_serial 非空且与 state.device_serial 不一致
    host_d = f"h-ser-m-{uuid.uuid4().hex[:6]}"
    serial_d = f"SER-DM-{uuid.uuid4().hex[:6]}"
    seed_d = await _seed_graph(async_db_factory, host_id=host_d, serial=serial_d)
    before_d = await _snapshot(async_db_factory, seed_d["job_id"])
    res_d = await _send_resume(
        async_db_factory, bus,
        request_id="req-serial-mismatch", job_id=seed_d["job_id"],
        host_id=host_d, device_serial="OTHER-SERIAL",
    )
    assert res_d.granted is False
    assert res_d.reject_reason == "device_serial_mismatch"
    assert await _snapshot(async_db_factory, seed_d["job_id"]) == before_d

    responses = [env.job_resume_response for _s, env in _decode_published(bus)]
    assert [r.reject_reason for r in responses] == [
        "host_mismatch",
        "host_mismatch",
        "device_serial_mismatch",
    ]


@pytest.mark.asyncio
async def test_resume_rejects_stream_state_missing_without_creating_dirty_row(async_db_factory):
    bus = _FakeNatsBus()
    host = f"h-nostate-{uuid.uuid4().hex[:6]}"
    serial = f"SER-NS-{uuid.uuid4().hex[:6]}"
    seed = await _seed_graph(
        async_db_factory,
        host_id=host,
        serial=serial,
        create_state=False,
    )
    before = await _snapshot(async_db_factory, seed["job_id"])
    assert before["state_epoch"] is None

    result = await _send_resume(
        async_db_factory, bus,
        request_id="req-no-state", job_id=seed["job_id"],
        host_id=host, device_serial=serial,
    )
    assert result.granted is False
    assert result.reject_reason == "stream_state_missing"
    assert await _snapshot(async_db_factory, seed["job_id"]) == before

    async with async_db_factory() as session:
        state_count = (
            await session.execute(
                select(func.count(V2JobStreamState.id)).where(
                    V2JobStreamState.job_id == seed["job_id"]
                )
            )
        ).scalar_one()
    assert state_count == 0  # 绝不自动建脏行

    responses = [env.job_resume_response for _s, env in _decode_published(bus)]
    assert len(responses) == 1
    assert responses[0].granted is False
    assert responses[0].reject_reason == "stream_state_missing"


@pytest.mark.asyncio
async def test_resume_rejects_job_not_found(async_db_factory):
    bus = _FakeNatsBus()
    host = f"h-nojob-{uuid.uuid4().hex[:6]}"
    serial = f"SER-NJ-{uuid.uuid4().hex[:6]}"
    missing_job_id = 980000 + int(uuid.uuid4().int % 10000)
    seed = await _seed_graph(
        async_db_factory,
        host_id=host,
        serial=serial,
        create_job=False,
        create_lease=False,
        create_state=True,
        state_job_id=missing_job_id,
    )
    before = await _snapshot(async_db_factory, missing_job_id, state_job_id=missing_job_id)
    assert before["job_status"] is None
    assert before["state_epoch"] == 1

    result = await _send_resume(
        async_db_factory, bus,
        request_id="req-no-job", job_id=missing_job_id,
        host_id=host, device_serial=serial,
    )
    assert result.granted is False
    assert result.reject_reason == "job_not_found"
    assert await _snapshot(
        async_db_factory, missing_job_id, state_job_id=missing_job_id
    ) == before

    responses = [env.job_resume_response for _s, env in _decode_published(bus)]
    assert len(responses) == 1
    assert responses[0].reject_reason == "job_not_found"
    assert seed["job_id"] is None


# ── 4. 健康作业重连探活幂等（仅续租） ────────────────────────────────────────


@pytest.mark.asyncio
async def test_resume_healthy_running_and_pending_probe_renews_lease_only(async_db_factory):
    bus = _FakeNatsBus()

    # (1) RUNNING + 过期 ACTIVE 租约（控制面冻结所致）→ 续租但 epoch 不变
    host_r = f"h-run-{uuid.uuid4().hex[:6]}"
    serial_r = f"SER-RUN-{uuid.uuid4().hex[:6]}"
    seed_r = await _seed_graph(
        async_db_factory,
        host_id=host_r,
        serial=serial_r,
        job_status=JobStatus.RUNNING.value,
        lease_expires_delta_seconds=-120.0,
        state_epoch=1,
        state_lease_token=5,
        collector_health_seq=4,
    )
    t0 = datetime.now(timezone.utc)
    res_r = await _send_resume(
        async_db_factory, bus,
        request_id="req-running-probe", job_id=seed_r["job_id"],
        host_id=host_r, device_serial=serial_r, epoch=1, token=5, now=t0,
    )
    assert res_r.granted is True
    assert res_r.granted_execution_epoch == 1
    assert res_r.reject_reason == ""
    assert res_r.idempotent_replay is False
    async with async_db_factory() as session:
        job_r = await session.get(JobInstance, seed_r["job_id"])
        state_r = (
            await session.execute(
                select(V2JobStreamState).where(
                    V2JobStreamState.job_id == seed_r["job_id"]
                )
            )
        ).scalar_one()
        assert job_r is not None
        assert job_r.status == JobStatus.RUNNING.value
        assert state_r.execution_epoch == 1
        assert state_r.collector_health_seq == 4
    lease_r = await _load_lease(async_db_factory, seed_r["lease_id"])
    assert lease_r.renewed_at == t0
    assert lease_r.expires_at == t0 + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS)

    # (2) PENDING + 未过期 ACTIVE 租约 → 仅续租 300s，不改变 PENDING 状态与 epoch
    host_p = f"h-pend-{uuid.uuid4().hex[:6]}"
    serial_p = f"SER-PEND-{uuid.uuid4().hex[:6]}"
    seed_p = await _seed_graph(
        async_db_factory,
        host_id=host_p,
        serial=serial_p,
        job_status=JobStatus.PENDING.value,
        lease_expires_delta_seconds=600.0,
        state_epoch=1,
        state_lease_token=5,
    )
    t1 = datetime.now(timezone.utc)
    res_p = await _send_resume(
        async_db_factory, bus,
        request_id="req-pending-probe", job_id=seed_p["job_id"],
        host_id=host_p, device_serial=serial_p, epoch=1, token=5, now=t1,
    )
    assert res_p.granted is True
    assert res_p.granted_execution_epoch == 1
    assert res_p.idempotent_replay is False
    async with async_db_factory() as session:
        job_p = await session.get(JobInstance, seed_p["job_id"])
        state_p = (
            await session.execute(
                select(V2JobStreamState).where(
                    V2JobStreamState.job_id == seed_p["job_id"]
                )
            )
        ).scalar_one()
        assert job_p is not None
        assert job_p.status == JobStatus.PENDING.value
        assert state_p.execution_epoch == 1
    lease_p = await _load_lease(async_db_factory, seed_p["lease_id"])
    assert lease_p.renewed_at == t1
    assert lease_p.expires_at == t1 + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS)

    responses = [env.job_resume_response for _s, env in _decode_published(bus)]
    assert [(r.request_id, r.granted, r.granted_execution_epoch) for r in responses] == [
        ("req-running-probe", True, 1),
        ("req-pending-probe", True, 1),
    ]


@pytest.mark.asyncio
async def test_resume_allows_blank_state_device_serial(async_db_factory):
    bus = _FakeNatsBus()
    host = f"h-blankser-{uuid.uuid4().hex[:6]}"
    serial = f"SER-BS-{uuid.uuid4().hex[:6]}"
    seed = await _seed_graph(
        async_db_factory,
        host_id=host,
        serial=serial,
        state_device_serial="",
    )
    result = await _send_resume(
        async_db_factory, bus,
        request_id="req-blank-state-serial", job_id=seed["job_id"],
        host_id=host, device_serial="ANY-SERIAL-OK",
    )
    assert result.granted is True
    assert result.granted_execution_epoch == 2


# ── 5. 毒丸载荷与 dispatch_funnel_envelope_bytes 路由 ────────────────────────


@pytest.mark.asyncio
async def test_dispatch_routes_job_resume_request_and_rejects_poison_payloads(
    async_db_factory,
):
    bus = _FakeNatsBus()
    poison_cases = [
        {"job_id": 0},
        {"request_id": ""},
        {"request_id": "   "},
        {"current_execution_epoch": 0},
        {"lease_fencing_token": 0},
    ]
    for overrides in poison_cases:
        raw = _resume_envelope_bytes(**overrides)
        with pytest.raises(PoisonPayloadError):
            await dispatch_funnel_envelope_bytes(
                raw, session_factory=async_db_factory, bus=bus,
            )

    # consumer._handle_message 对毒丸调 term()（不 nak、不 ack）
    consumer = V2LogFunnelConsumer(
        bus=bus,  # type: ignore[arg-type]
        session_factory=async_db_factory,
    )
    poison_msg = _FakeJetStreamMsg(
        subject="stp.events.job.0.resume_request",
        data=_resume_envelope_bytes(job_id=0),
    )
    await consumer._handle_message(poison_msg, bus)  # type: ignore[arg-type]
    assert poison_msg.termed is True
    assert poison_msg.acked is False
    assert poison_msg.naked is False

    # 合法载荷经 Envelope 统一分派到 ingest_job_resume_request
    host = f"h-disp-{uuid.uuid4().hex[:6]}"
    serial = f"SER-DS-{uuid.uuid4().hex[:6]}"
    seed = await _seed_graph(async_db_factory, host_id=host, serial=serial)
    t0 = datetime.now(timezone.utc)
    valid_raw = _resume_envelope_bytes(
        request_id="req-dispatch", job_id=seed["job_id"], host_id=host,
        device_serial=serial, current_execution_epoch=1, lease_fencing_token=5,
    )
    kind, result = await dispatch_funnel_envelope_bytes(
        valid_raw, session_factory=async_db_factory, bus=bus, now=t0,
    )
    assert kind == "job_resume_request"
    assert isinstance(result, JobResumeResult)
    assert result.granted is True
    assert result.granted_execution_epoch == 2
    assert result.request_id == "req-dispatch"
    assert result.lease_fencing_token == 5
    assert len(bus.published) == 1
    assert bus.published[0][0] == host_command_subject(host, "resume_response")


# ── 6. 存量 NATS durable consumer filter_subjects 原地热升级 ──────────────────


class _FakeJetStream:
    def __init__(
        self,
        *,
        existing_config: Optional[ConsumerConfig] = None,
        not_found: bool = False,
        fail_add: bool = False,
    ) -> None:
        self.existing_config = existing_config
        self.not_found = not_found
        self.fail_add = fail_add
        self.add_calls: list[tuple[str, ConsumerConfig]] = []

    async def consumer_info(self, stream: str, durable: str):
        if self.not_found:
            raise NotFoundError()
        return SimpleNamespace(config=self.existing_config)

    async def add_consumer(self, stream: str, *, config: ConsumerConfig):
        if self.fail_add:
            raise RuntimeError("simulated consumer update failure")
        self.add_calls.append((stream, config))
        self.existing_config = config
        return SimpleNamespace(config=config)


def _legacy_consumer_config() -> ConsumerConfig:
    return ConsumerConfig(
        durable_name="v2-cp-log-funnel",
        name="v2-cp-log-funnel",
        deliver_policy=DeliverPolicy.BY_START_SEQUENCE,
        opt_start_seq=4242,
        ack_policy=AckPolicy.EXPLICIT,
        ack_wait=60.0,
        max_deliver=-1,
        replay_policy=ReplayPolicy.ORIGINAL,
        filter_subjects=list(LEGACY_FUNNEL_SUBJECTS),
    )


def _desired_consumer_config() -> ConsumerConfig:
    return ConsumerConfig(
        durable_name="v2-cp-log-funnel",
        name="v2-cp-log-funnel",
        deliver_policy=DeliverPolicy.ALL,
        ack_policy=AckPolicy.EXPLICIT,
        ack_wait=45.0,
        max_deliver=-1,
        replay_policy=ReplayPolicy.INSTANT,
        filter_subjects=list(FUNNEL_FILTER_SUBJECTS),
    )


def test_funnel_filter_subjects_includes_resume_request():
    assert RESUME_FILTER_SUBJECT in FUNNEL_FILTER_SUBJECTS
    assert set(LEGACY_FUNNEL_SUBJECTS).issubset(set(FUNNEL_FILTER_SUBJECTS))


@pytest.mark.asyncio
async def test_ensure_durable_consumer_filter_subjects_updates_legacy_in_place(caplog):
    js = _FakeJetStream(existing_config=_legacy_consumer_config())
    desired = _desired_consumer_config()
    with caplog.at_level(logging.INFO, logger="backend.services.log_funnel_v2"):
        await _ensure_durable_consumer_filter_subjects(
            js,
            stream="STP_EVENTS",
            durable="v2-cp-log-funnel",
            consumer_cfg=desired,
        )

    assert len(js.add_calls) == 1
    stream, updated = js.add_calls[0]
    assert stream == "STP_EVENTS"
    # 缺失的 resume_request 主题被补入
    assert updated.filter_subjects == list(FUNNEL_FILTER_SUBJECTS)
    assert RESUME_FILTER_SUBJECT in (updated.filter_subjects or [])
    # 不可变字段保留自 existing.config（不被 consumer_cfg 默认值覆盖）
    assert updated.deliver_policy == DeliverPolicy.BY_START_SEQUENCE
    assert updated.opt_start_seq == 4242
    assert updated.ack_policy == AckPolicy.EXPLICIT
    assert updated.replay_policy == ReplayPolicy.ORIGINAL
    assert updated.durable_name == "v2-cp-log-funnel"
    assert updated.name == "v2-cp-log-funnel"
    assert updated.filter_subject is None
    # ack_wait / max_deliver 按当前 consumer_cfg 更新
    assert updated.ack_wait == 45.0
    assert updated.max_deliver == -1
    assert any(
        "v2_log_funnel_consumer_filter_subjects_updated" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_ensure_durable_consumer_filter_subjects_noop_when_already_current():
    cfg = _desired_consumer_config()
    js = _FakeJetStream(existing_config=cfg)
    await _ensure_durable_consumer_filter_subjects(
        js, stream="STP_EVENTS", durable="v2-cp-log-funnel", consumer_cfg=cfg,
    )
    assert js.add_calls == []


@pytest.mark.asyncio
async def test_ensure_durable_consumer_filter_subjects_handles_not_found():
    js = _FakeJetStream(not_found=True)
    await _ensure_durable_consumer_filter_subjects(
        js,
        stream="STP_EVENTS",
        durable="v2-cp-log-funnel",
        consumer_cfg=_desired_consumer_config(),
    )
    assert js.add_calls == []


@pytest.mark.asyncio
async def test_ensure_durable_consumer_filter_subjects_skips_js_without_api():
    class _NoApiJS:
        pass

    # 无 consumer_info/add_consumer 的测试 mock 直接放行
    await _ensure_durable_consumer_filter_subjects(
        _NoApiJS(),
        stream="STP_EVENTS",
        durable="v2-cp-log-funnel",
        consumer_cfg=_desired_consumer_config(),
    )


@pytest.mark.asyncio
async def test_ensure_durable_consumer_filter_subjects_reraises_update_failure(caplog):
    js = _FakeJetStream(existing_config=_legacy_consumer_config(), fail_add=True)
    with caplog.at_level(logging.ERROR, logger="backend.services.log_funnel_v2"):
        with pytest.raises(RuntimeError, match="simulated consumer update failure"):
            await _ensure_durable_consumer_filter_subjects(
                js,
                stream="STP_EVENTS",
                durable="v2-cp-log-funnel",
                consumer_cfg=_desired_consumer_config(),
            )
    assert any(
        "v2_log_funnel_consumer_filter_subjects_update_failed" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_consume_loop_hot_upgrades_filter_subjects_before_pull_subscribe():
    events: list[str] = []
    existing_cfg = _legacy_consumer_config()

    class _FakePullSub:
        async def fetch(self, *, batch: int, timeout: float):
            await asyncio.sleep(0.01)
            raise NatsTimeoutError()

        async def unsubscribe(self) -> None:
            return None

    class _FakeJS:
        def __init__(self) -> None:
            self.added: list[ConsumerConfig] = []
            self.pull_config: Optional[ConsumerConfig] = None

        async def consumer_info(self, stream: str, durable: str):
            events.append("consumer_info")
            return SimpleNamespace(config=existing_cfg)

        async def add_consumer(self, stream: str, *, config: ConsumerConfig):
            events.append("add_consumer")
            self.added.append(config)
            return SimpleNamespace(config=config)

        async def pull_subscribe(
            self,
            subject: str,
            durable: Optional[str] = None,
            stream: Optional[str] = None,
            config: Optional[ConsumerConfig] = None,
        ):
            events.append("pull_subscribe")
            self.pull_config = config
            return _FakePullSub()

    fake_js = _FakeJS()
    fake_bus = SimpleNamespace(jetstream=fake_js)
    consumer = V2LogFunnelConsumer(
        bus=fake_bus,  # type: ignore[arg-type]
        settings=LogFunnelV2Settings(stp_v2_log_funnel_consumer_name="v2-cp-log-funnel"),
        fetch_timeout=0.05,
    )
    await consumer.start()
    await consumer.wait_ready(timeout=2.0)
    await consumer.stop()

    assert events[:3] == ["consumer_info", "add_consumer", "pull_subscribe"]
    assert len(fake_js.added) == 1
    updated = fake_js.added[0]
    assert updated.filter_subjects == list(FUNNEL_FILTER_SUBJECTS)
    assert RESUME_FILTER_SUBJECT in (updated.filter_subjects or [])
    assert updated.deliver_policy == DeliverPolicy.BY_START_SEQUENCE
    assert updated.opt_start_seq == 4242
    assert updated.replay_policy == ReplayPolicy.ORIGINAL
    assert fake_js.pull_config is not None
    assert fake_js.pull_config.filter_subjects == list(FUNNEL_FILTER_SUBJECTS)


# ── 7. #4749 契约 v1.1：丢回包重放、A2 双重超时、防脑裂零放宽与账本清理 ────────


@pytest.mark.asyncio
async def test_resume_lost_response_same_request_id_retry_replays_via_ledger(
    async_db_factory,
):
    bus = _FakeNatsBus()
    host = f"h-lost-{uuid.uuid4().hex[:6]}"
    serial = f"SER-LS-{uuid.uuid4().hex[:6]}"
    seed = await _seed_graph(async_db_factory, host_id=host, serial=serial)
    job_id = seed["job_id"]
    lease_id = seed["lease_id"]
    t0 = datetime.now(timezone.utc)

    first = await _send_resume(
        async_db_factory, bus,
        request_id="req-stable", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, attempt=1, now=t0,
    )
    assert first.granted is True
    assert first.granted_execution_epoch == 2
    assert first.idempotent_replay is False
    assert len(bus.published) == 1
    first_msg_id = bus.published[0][2]
    assert first_msg_id is not None

    state = await _load_state(async_db_factory, job_id)
    assert state.metrics_json is not None
    assert state.metrics_json["_last_resume"] == {
        "request_id": "req-stable",
        "from_epoch": 1,
        "granted_epoch": 2,
    }

    # 模拟首次响应丢失且 status_reason marker 被覆写 → 只靠持久账本命中分支 A
    await _force_job_state(
        async_db_factory, job_id,
        status=JobStatus.RUNNING.value,
        status_reason="status_reason_overwritten",
        ended_at=None,
    )

    t1 = t0 + timedelta(seconds=15)
    retry = await _send_resume(
        async_db_factory, bus,
        request_id="req-stable", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, attempt=2, now=t1,
    )
    assert retry.granted is True
    assert retry.granted_execution_epoch == 2
    assert retry.idempotent_replay is True
    assert retry.reject_reason == ""

    async with async_db_factory() as session:
        state_after = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        job_after = await session.get(JobInstance, job_id)
        assert job_after is not None
        assert state_after.execution_epoch == 2  # 绝不升到 e3
        assert job_after.status == JobStatus.RUNNING.value
        assert state_after.metrics_json["_last_resume"] == {
            "request_id": "req-stable",
            "from_epoch": 1,
            "granted_epoch": 2,
        }
    lease_after = await _load_lease(async_db_factory, lease_id)
    assert lease_after.renewed_at == t1
    assert lease_after.expires_at == t1 + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS)

    published = _decode_published(bus)
    assert len(published) == 2
    assert bus.published[1][2] is not None
    assert bus.published[1][2] != first_msg_id  # 每次发布使用新 msg_id
    subject, env = published[1]
    assert subject == host_command_subject(host, "resume_response")
    resp = env.job_resume_response
    assert resp.request_id == "req-stable"
    assert resp.granted is True
    assert resp.granted_execution_epoch == 2
    assert resp.lease_fencing_token == 5
    assert resp.reject_reason == ""
    assert resp.responded_at_unix_ms == int(t1.timestamp() * 1000)


@pytest.mark.asyncio
async def test_resume_double_timeout_same_request_id_restores_next_epoch_a2(
    async_db_factory,
):
    bus = _FakeNatsBus()
    host = f"h-a2-{uuid.uuid4().hex[:6]}"
    serial = f"SER-A2-{uuid.uuid4().hex[:6]}"
    t0 = datetime.now(timezone.utc)
    seed = await _seed_graph(
        async_db_factory,
        host_id=host,
        serial=serial,
        job_ended_at=t0 - timedelta(seconds=100),
    )
    job_id = seed["job_id"]
    lease_id = seed["lease_id"]

    # 首次授权：提交 RUNNING(e2) 成功但响应发布失败（回包丢失）
    bus.fail_next_publish = True
    with pytest.raises(RuntimeError, match="simulated transient NATS publish failure"):
        await _send_resume(
            async_db_factory, bus,
            request_id="req-1", job_id=job_id, host_id=host,
            device_serial=serial, epoch=1, token=5, attempt=1, now=t0,
        )
    assert bus.published == []
    state_e2 = await _load_state(async_db_factory, job_id)
    assert state_e2.execution_epoch == 2
    assert state_e2.metrics_json["_last_resume"] == {
        "request_id": "req-1",
        "from_epoch": 1,
        "granted_epoch": 2,
    }

    # 模拟超过 300s 后 reconciler 将 RUNNING(e2) 再次翻回 UNKNOWN(e2) 并覆写 marker
    t1 = t0 + timedelta(seconds=360)
    await _set_lease_expiry(async_db_factory, lease_id, t1 - timedelta(seconds=5))
    await _force_job_state(
        async_db_factory, job_id,
        status=JobStatus.UNKNOWN.value,
        status_reason="lease_expired",
        ended_at=t1 - timedelta(seconds=10),
    )

    # 同一合法 worker 复用同一 (request_id, current_epoch=1) 重试 → A2 单调升 e3
    restored = await _send_resume(
        async_db_factory, bus,
        request_id="req-1", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, attempt=2, now=t1,
    )
    assert restored.granted is True
    assert restored.granted_execution_epoch == 3
    assert restored.idempotent_replay is False
    assert restored.reject_reason == ""

    async with async_db_factory() as session:
        state_e3 = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        job_e3 = await session.get(JobInstance, job_id)
        assert job_e3 is not None
        assert job_e3.status == JobStatus.RUNNING.value
        assert job_e3.ended_at is None
        assert job_e3.status_reason == "v2_resume_granted:req-1:e1->3"
        assert state_e3.execution_epoch == 3
        assert state_e3.collector_health_seq == 0
        assert state_e3.updated_at == t1
        assert state_e3.metrics_json["_last_resume"] == {
            "request_id": "req-1",
            "from_epoch": 1,
            "granted_epoch": 3,
        }
    lease_e3 = await _load_lease(async_db_factory, lease_id)
    assert lease_e3.renewed_at == t1
    assert lease_e3.expires_at == t1 + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS)
    assert len(bus.published) == 1
    env_a2 = _decode_published(bus)[0][1]
    assert env_a2.job_resume_response.granted is True
    assert env_a2.job_resume_response.granted_execution_epoch == 3

    # e3 回包再次丢失（覆写 marker，仅靠账本命中分支 A）：继续用 req-1(current_epoch=1)
    # 重投仍幂等返回 granted=True, granted_execution_epoch=3（绝不升 e4）
    await _force_job_state(
        async_db_factory, job_id,
        status=JobStatus.RUNNING.value,
        status_reason="lease_expired",
        ended_at=None,
    )
    t2 = t1 + timedelta(seconds=20)
    replay = await _send_resume(
        async_db_factory, bus,
        request_id="req-1", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, attempt=3, now=t2,
    )
    assert replay.granted is True
    assert replay.granted_execution_epoch == 3
    assert replay.idempotent_replay is True
    state_after = await _load_state(async_db_factory, job_id)
    assert state_after.execution_epoch == 3
    assert state_after.metrics_json["_last_resume"] == {
        "request_id": "req-1",
        "from_epoch": 1,
        "granted_epoch": 3,
    }
    lease_after = await _load_lease(async_db_factory, lease_id)
    assert lease_after.renewed_at == t2
    assert lease_after.expires_at == t2 + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS)
    published = _decode_published(bus)
    assert len(published) == 2
    assert published[1][1].job_resume_response.granted is True
    assert published[1][1].job_resume_response.granted_execution_epoch == 3


@pytest.mark.asyncio
async def test_resume_different_request_id_old_epoch_strictly_rejected_after_recovery_and_unknown(
    async_db_factory,
):
    bus = _FakeNatsBus()
    host = f"h-rogue-{uuid.uuid4().hex[:6]}"
    serial = f"SER-RG-{uuid.uuid4().hex[:6]}"
    seed = await _seed_graph(async_db_factory, host_id=host, serial=serial)
    job_id = seed["job_id"]
    lease_id = seed["lease_id"]
    t0 = datetime.now(timezone.utc)

    ok = await _send_resume(
        async_db_factory, bus,
        request_id="req-1", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, attempt=1, now=t0,
    )
    assert ok.granted is True
    assert ok.granted_execution_epoch == 2
    published_before = len(bus.published)

    # (1) RUNNING(e2) 下不同 request_id 携带旧代次 e1（相同 fencing token）→ 严格拒绝
    before_running = await _snapshot(async_db_factory, job_id)
    rogue_running = await _send_resume(
        async_db_factory, bus,
        request_id="req-rogue", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, attempt=1,
        now=t0 + timedelta(seconds=5),
    )
    assert rogue_running.granted is False
    assert rogue_running.reject_reason == "stale_execution_epoch"
    assert rogue_running.granted_execution_epoch == 0
    assert await _snapshot(async_db_factory, job_id) == before_running

    # (2) reconciler 再翻回 UNKNOWN(e2) 后，不同 request_id 仍不得命中 A2 → 严格拒绝
    t1 = t0 + timedelta(seconds=360)
    await _set_lease_expiry(async_db_factory, lease_id, t1 - timedelta(seconds=5))
    await _force_job_state(
        async_db_factory, job_id,
        status=JobStatus.UNKNOWN.value,
        status_reason="lease_expired",
        ended_at=t1 - timedelta(seconds=10),
    )
    before_unknown = await _snapshot(async_db_factory, job_id)
    rogue_unknown = await _send_resume(
        async_db_factory, bus,
        request_id="req-rogue", job_id=job_id, host_id=host,
        device_serial=serial, epoch=1, token=5, attempt=2, now=t1,
    )
    assert rogue_unknown.granted is False
    assert rogue_unknown.reject_reason == "stale_execution_epoch"
    assert rogue_unknown.granted_execution_epoch == 0
    assert await _snapshot(async_db_factory, job_id) == before_unknown

    responses = [
        env.job_resume_response
        for _s, env in _decode_published(bus)[published_before:]
    ]
    assert [(r.request_id, r.granted, r.reject_reason) for r in responses] == [
        ("req-rogue", False, "stale_execution_epoch"),
        ("req-rogue", False, "stale_execution_epoch"),
    ]


@pytest.mark.asyncio
async def test_resume_terminal_completion_clears_last_resume_ledger(async_db_factory):
    bus = _FakeNatsBus()

    # (1) e2 恢复后以空 metrics_json 结算 → metrics_json 无 _last_resume
    host_e2 = f"h-fin-e2-{uuid.uuid4().hex[:6]}"
    serial_e2 = f"SER-F2-{uuid.uuid4().hex[:6]}"
    seed_e2 = await _seed_graph(async_db_factory, host_id=host_e2, serial=serial_e2)
    t0 = datetime.now(timezone.utc)
    resume_e2 = await _send_resume(
        async_db_factory, bus,
        request_id="req-fin-e2", job_id=seed_e2["job_id"], host_id=host_e2,
        device_serial=serial_e2, epoch=1, token=5, attempt=1, now=t0,
    )
    assert resume_e2.granted is True
    assert resume_e2.granted_execution_epoch == 2
    state_before_done = await _load_state(async_db_factory, seed_e2["job_id"])
    assert "_last_resume" in (state_before_done.metrics_json or {})

    done_e2 = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-fin-e2",
            plan_run_id=seed_e2["plan_run_id"],
            root_plan_run_id=seed_e2["plan_run_id"],
            job_id=seed_e2["job_id"],
            host_id=host_e2,
            device_serial=serial_e2,
            execution_epoch=2,
            lease_fencing_token=5,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="c" * 64,
            log_stream_final_seq=1,
            log_occurrence_count=0,
            log_stream_complete=True,
        ),
        session_factory=async_db_factory,
        bus=bus,
        now=t0 + timedelta(seconds=1),
    )
    assert done_e2.ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    state_done = await _load_state(async_db_factory, seed_e2["job_id"])
    assert state_done.terminal_status == JobStatus.COMPLETED.value
    assert state_done.metrics_json is None
    assert "_last_resume" not in (state_done.metrics_json or {})

    # (2) A2 恢复至 e3 后以非空 metrics_json 结算 → 仅保留报表指标、无 _last_resume
    host_e3 = f"h-fin-e3-{uuid.uuid4().hex[:6]}"
    serial_e3 = f"SER-F3-{uuid.uuid4().hex[:6]}"
    seed_e3 = await _seed_graph(async_db_factory, host_id=host_e3, serial=serial_e3)
    resume_e3_first = await _send_resume(
        async_db_factory, bus,
        request_id="req-fin-e3", job_id=seed_e3["job_id"], host_id=host_e3,
        device_serial=serial_e3, epoch=1, token=5, attempt=1, now=t0,
    )
    assert resume_e3_first.granted is True
    assert resume_e3_first.granted_execution_epoch == 2
    t1 = t0 + timedelta(seconds=360)
    await _set_lease_expiry(
        async_db_factory, seed_e3["lease_id"], t1 - timedelta(seconds=5),
    )
    await _force_job_state(
        async_db_factory, seed_e3["job_id"],
        status=JobStatus.UNKNOWN.value,
        status_reason="lease_expired",
        ended_at=t1 - timedelta(seconds=10),
    )
    resume_e3 = await _send_resume(
        async_db_factory, bus,
        request_id="req-fin-e3", job_id=seed_e3["job_id"], host_id=host_e3,
        device_serial=serial_e3, epoch=1, token=5, attempt=2, now=t1,
    )
    assert resume_e3.granted is True
    assert resume_e3.granted_execution_epoch == 3
    state_e3 = await _load_state(async_db_factory, seed_e3["job_id"])
    assert state_e3.metrics_json["_last_resume"]["granted_epoch"] == 3

    done_e3 = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-fin-e3",
            plan_run_id=seed_e3["plan_run_id"],
            root_plan_run_id=seed_e3["plan_run_id"],
            job_id=seed_e3["job_id"],
            host_id=host_e3,
            device_serial=serial_e3,
            execution_epoch=3,
            lease_fencing_token=5,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="d" * 64,
            metrics_json='{"duration_ms": 1234, "note": "ok"}',
            log_stream_final_seq=2,
            log_occurrence_count=1,
            log_stream_complete=True,
        ),
        session_factory=async_db_factory,
        bus=bus,
        now=t1 + timedelta(seconds=1),
    )
    assert done_e3.ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    state_e3_done = await _load_state(async_db_factory, seed_e3["job_id"])
    assert state_e3_done.terminal_status == JobStatus.COMPLETED.value
    assert state_e3_done.metrics_json == {"duration_ms": 1234, "note": "ok"}
    assert "_last_resume" not in state_e3_done.metrics_json
