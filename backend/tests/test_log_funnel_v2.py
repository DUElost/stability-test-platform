"""V2 控制面实时日志漏斗消费器、PG 原生去重与代表顺位切换测试（V2-S3-U2 / ADR-0076 D2/D3）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from typing import Any, Optional
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.core.database import normalize_async_database_url
from backend.core.object_store import (
    ObjectRole,
    ObjectStoreError,
    PresignedUrlGrant,
    StoredObjectMeta,
    validate_object_key,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import (
    LogFunnelV2Settings,
    ObjectStoreSettings,
    reset_v2_infra_settings_cache,
)
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.issue_fact import IssueOccurrence
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.realtime.event_hub import ROOM_GLOBAL, get_event_hub
from backend.services.artifact_store_v2 import _validate_role_scoped_key
from backend.services.device_return import DEBT_LEASE_REASON
from backend.services.log_funnel_v2 import (
    UPLOAD_STATE_FAILED,
    UPLOAD_STATE_GRANTED,
    UPLOAD_STATE_NONE,
    UPLOAD_STATE_VERIFIED,
    PoisonPayloadError,
    V2LogFunnelConsumer,
    _PendingGrantDispatch,
    _publish_representative_grant_or_rollback,
    build_representative_object_key,
    dispatch_funnel_envelope_bytes,
    host_command_subject,
    ingest_collector_health,
    ingest_job_completion,
    ingest_launch_receipt,
    ingest_log_occurrence,
    ingest_upload_receipt,
    normalize_build_version,
    parse_issue_signature_parts,
    reconcile_expired_representative_grants,
)
from backend.services.v2_lease_renewer import DEFAULT_LEASE_TTL_SECONDS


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


class _FakeObjectStore:
    def __init__(self) -> None:
        self.settings = ObjectStoreSettings(
            stp_v2_object_store_enabled=True,
            stp_v2_object_store_endpoint="127.0.0.1:9000",
            stp_v2_object_store_access_key="ak",
            stp_v2_object_store_secret_key="sk",
            stp_v2_object_store_max_upload_bytes=512 * 1024 * 1024,
        )
        self.objects: dict[str, StoredObjectMeta] = {}
        self.raise_on_stat: Optional[Exception] = None
        self.raise_on_presign: Optional[Exception] = None

    def bucket_for_role(self, role: ObjectRole) -> str:
        assert role == ObjectRole.EVIDENCE
        return self.settings.stp_v2_object_store_bucket_evidence

    def presign_put(
        self,
        *,
        role: ObjectRole,
        object_key: str,
        ttl_seconds: Optional[int] = None,
    ) -> PresignedUrlGrant:
        if self.raise_on_presign is not None:
            raise self.raise_on_presign
        safe = validate_object_key(object_key)
        ttl = int(ttl_seconds or 900)
        return PresignedUrlGrant(
            url=f"http://127.0.0.1:9000/{self.bucket_for_role(role)}/{safe}?sig=test",
            method="PUT",
            bucket=self.bucket_for_role(role),
            object_key=safe,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
            ttl_seconds=ttl,
        )

    async def stat_object(
        self,
        *,
        role: ObjectRole,
        object_key: str,
    ) -> Optional[StoredObjectMeta]:
        if self.raise_on_stat is not None:
            raise self.raise_on_stat
        assert role == ObjectRole.EVIDENCE
        return self.objects.get(object_key)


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


async def _seed_job_graph(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str,
    serial: str,
    job_status: str = JobStatus.PENDING.value,
    lease_generation: int = 1,
    pipeline_def: Optional[dict[str, Any]] = None,
    create_lease: bool = True,
) -> tuple[int, int, int]:
    """创建 Host + Device + Plan + PlanRun + JobInstance (+ DeviceLease)，返回 (plan_run_id, device_id, job_id)。"""
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:8]
    async with factory() as session:
        host = await session.get(Host, host_id)
        if host is None:
            host = Host(
                id=host_id,
                hostname=host_id,
                status="ONLINE",
                ip_address="198.51.100.10",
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

        plan = Plan(
            name=f"v2-funnel-plan-{suffix}",
            timeout_seconds=3600,
        )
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

        job = JobInstance(
            plan_run_id=pr.id,
            plan_id=plan.id,
            device_id=device.id,
            host_id=host_id,
            status=job_status,
            pipeline_def=pipeline_def or {"lifecycle": {"init": [], "patrol": [], "teardown": []}},
        )
        session.add(job)
        await session.flush()

        if create_lease:
            lease = DeviceLease(
                device_id=device.id,
                job_id=job.id,
                host_id=host_id,
                lease_type=LeaseType.JOB.value,
                status=LeaseStatus.ACTIVE.value,
                fencing_token=f"{device.id}:{lease_generation}:tok-{suffix}",
                lease_generation=lease_generation,
                agent_instance_id="agent-v2-test",
                acquired_at=now,
                renewed_at=now,
                expires_at=now + timedelta(seconds=600),
            )
            session.add(lease)

        await session.commit()
        return int(pr.id), int(device.id), int(job.id)


# ── 1. 纯函数与双端对象键契约测试 ─────────────────────────────────────────────


def test_build_version_normalization_and_object_key_contract():
    assert normalize_build_version("") == ("", True)
    assert normalize_build_version("   ") == ("", True)
    assert normalize_build_version("unknown") == ("", True)
    assert normalize_build_version("UNKNOWN") == ("", True)
    assert normalize_build_version("MLD-NX2-16-V150") == ("MLD-NX2-16-V150", False)

    assert parse_issue_signature_parts("mtk|JE|com.demo.app|detail") == ("JE", "com.demo.app")
    assert parse_issue_signature_parts("unisoc|ANR|com.foo") == ("ANR", "com.foo")
    assert parse_issue_signature_parts("bare") == ("UNKNOWN", "PROCESS_UNKNOWN")

    key = build_representative_object_key(1234, "MTK", "a" * 64, "grant-1234-99-abcdef12")
    assert key.startswith("runs/1234/evidence/mtk/")
    assert key.endswith(".tar.zst")
    assert _validate_role_scoped_key(ObjectRole.EVIDENCE, key, plan_run_id=1234) == key
    assert host_command_subject("host.01:8080", "upload_grant") == "stp.commands.host.host=2E01=3A8080.upload_grant"


# ── 2. LaunchReceipt 与代次围栏 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_launch_receipt_transitions_job_and_rejects_stale_epoch(async_db_factory):
    pr_id, _dev_id, job_id = await _seed_job_graph(
        async_db_factory,
        host_id=f"h-launch-{uuid.uuid4().hex[:6]}",
        serial=f"SER-L-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.PENDING.value,
        lease_generation=3,
    )

    res = await ingest_launch_receipt(
        agent_v2_pb2.LaunchReceipt(
            job_id=job_id,
            device_serial="SER-L",
            execution_epoch=2,
            lease_fencing_token=3,
            specialty_key="monkey",
            active_pid=4242,
            process_probe_evidence="pid=4242",
            segment_id="seg-1",
            launched_at_unix_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
            verified=True,
        ),
        session_factory=async_db_factory,
    )
    assert res.accepted is True

    # 旧代次 epoch=1 必须被拒绝
    stale = await ingest_launch_receipt(
        agent_v2_pb2.LaunchReceipt(
            job_id=job_id,
            device_serial="SER-L",
            execution_epoch=1,
            lease_fencing_token=3,
            specialty_key="monkey",
            active_pid=9999,
            verified=True,
        ),
        session_factory=async_db_factory,
    )
    assert stale.accepted is False
    assert stale.reason == "stale_epoch"

    async with async_db_factory() as session:
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        job = await session.get(JobInstance, job_id)
        assert state.plan_run_id == pr_id
        assert state.has_launch_receipt is True
        assert state.active_pid == 4242
        assert state.execution_epoch == 2
        assert job is not None
        assert job.status == JobStatus.RUNNING.value


# ── 3. CollectorHealthReport 围栏与显性告警（#3786）───────────────────────────


@pytest.mark.asyncio
async def test_collector_health_fences_stale_epoch_and_emits_explicit_alert(
    async_db_factory, monkeypatch,
):
    monkeypatch.setenv("STP_V2_WS_ENABLED", "1")
    reset_v2_infra_settings_cache()
    hub = get_event_hub()
    sub = hub.register_subscriber()
    hub.subscribe(sub, ROOM_GLOBAL)

    try:
        pr_id, _dev_id, job_id = await _seed_job_graph(
            async_db_factory,
            host_id=f"h-health-{uuid.uuid4().hex[:6]}",
            serial=f"SER-H-{uuid.uuid4().hex[:6]}",
            job_status=JobStatus.RUNNING.value,
        )
        t0_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

        # epoch=2 权限拒绝必须立即告警并激活 health_alert_active
        r1 = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job_id,
                host_id="h-health",
                device_serial="SER-H",
                platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
                status=agent_v2_pb2.COLLECTOR_HEALTH_PERMISSION_DENIED,
                detail="cat /data/aee_exp/db_history: Permission denied",
                last_poll_ok_unix_ms=t0_ms,
                execution_epoch=2,
                lease_fencing_token=1,
                stream_seq=5,
            ),
            session_factory=async_db_factory,
        )
        assert r1.accepted is True
        assert r1.alert_emitted is True
        assert r1.status == "PERMISSION_DENIED"

        # 确认 EventHub 收到显性告警事件
        ev = sub.queue.get_nowait()
        assert ev is not None
        assert ev.type == "v2.collector.health_alert"
        assert ev.payload["status"] == "PERMISSION_DENIED"
        assert ev.payload["plan_run_id"] == pr_id

        # 旧代次 epoch=1 的 OK 心跳不得清除当前代次告警！
        r_stale_epoch = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job_id,
                host_id="h-health",
                device_serial="SER-H",
                platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
                status=agent_v2_pb2.COLLECTOR_HEALTH_OK,
                last_poll_ok_unix_ms=t0_ms + 5000,
                execution_epoch=1,
                lease_fencing_token=1,
                stream_seq=99,
            ),
            session_factory=async_db_factory,
        )
        assert r_stale_epoch.accepted is False
        assert r_stale_epoch.reason == "stale_epoch"

        # 同代次更小 stream_seq 的迟到 OK 也不得清除告警
        r_stale_seq = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job_id,
                host_id="h-health",
                device_serial="SER-H",
                platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
                status=agent_v2_pb2.COLLECTOR_HEALTH_OK,
                last_poll_ok_unix_ms=t0_ms + 5000,
                execution_epoch=2,
                lease_fencing_token=1,
                stream_seq=4,
            ),
            session_factory=async_db_factory,
        )
        assert r_stale_seq.accepted is False
        assert r_stale_seq.reason == "stale_stream_seq"

        # R3（#3786）：同代次同 stream_seq 且同 last_poll_ok_unix_ms 的重投/乱序旧 OK
        # 绝不得静默清除刚触发的 PERMISSION_DENIED 告警！
        r_same_ts_ok = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job_id,
                host_id="h-health",
                device_serial="SER-H",
                platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
                status=agent_v2_pb2.COLLECTOR_HEALTH_OK,
                last_poll_ok_unix_ms=t0_ms,
                execution_epoch=2,
                lease_fencing_token=1,
                stream_seq=5,
            ),
            session_factory=async_db_factory,
        )
        assert r_same_ts_ok.accepted is False
        assert r_same_ts_ok.reason == "stale_poll_timestamp"

        # R3 边界：last_poll_ok_unix_ms=0 的空时间戳 OK 同样不得清除活跃告警
        r_zero_ts_ok = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job_id,
                host_id="h-health",
                device_serial="SER-H",
                platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
                status=agent_v2_pb2.COLLECTOR_HEALTH_OK,
                last_poll_ok_unix_ms=0,
                execution_epoch=2,
                lease_fencing_token=1,
                stream_seq=5,
            ),
            session_factory=async_db_factory,
        )
        assert r_zero_ts_ok.accepted is False
        assert r_zero_ts_ok.reason == "stale_poll_timestamp"

        async with async_db_factory() as session:
            still_alert = (
                await session.execute(
                    select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
                )
            ).scalar_one()
            assert still_alert.collector_health_status == "PERMISSION_DENIED"
            assert still_alert.health_alert_active is True

        # 真实恢复：同代次同 stream_seq 但严格更新的 last_poll_ok_unix_ms
        r_ok = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job_id,
                host_id="h-health",
                device_serial="SER-H",
                platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
                status=agent_v2_pb2.COLLECTOR_HEALTH_OK,
                last_poll_ok_unix_ms=t0_ms + 10000,
                execution_epoch=2,
                lease_fencing_token=1,
                stream_seq=5,
            ),
            session_factory=async_db_factory,
        )
        assert r_ok.accepted is True
        assert r_ok.alert_emitted is False

        async with async_db_factory() as session:
            state = (
                await session.execute(
                    select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
                )
            ).scalar_one()
            assert state.collector_health_status == "OK"
            assert state.health_alert_active is False

        # R3 另一关键分支：FreezeBaseline 失败（last_poll_ok_at=None, seq=0）时，
        # 空时间戳 OK(seq=0, last_poll_ok=0) 拒收，但首次健康轮询 OK(seq=0, last_poll_ok=t1) 必须允许恢复！
        _pr2, _dev2, job2 = await _seed_job_graph(
            async_db_factory,
            host_id=f"h-health-b-{uuid.uuid4().hex[:6]}",
            serial=f"SER-HB-{uuid.uuid4().hex[:6]}",
            job_status=JobStatus.RUNNING.value,
        )
        r_base_err = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job2,
                host_id="h-health-b",
                device_serial="SER-HB",
                platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
                status=agent_v2_pb2.COLLECTOR_HEALTH_PERMISSION_DENIED,
                detail="baseline EACCES",
                last_poll_ok_unix_ms=0,
                execution_epoch=1,
                lease_fencing_token=1,
                stream_seq=0,
            ),
            session_factory=async_db_factory,
        )
        assert r_base_err.accepted is True and r_base_err.alert_emitted is True

        r_base_null_ok = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job2,
                host_id="h-health-b",
                device_serial="SER-HB",
                platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
                status=agent_v2_pb2.COLLECTOR_HEALTH_OK,
                last_poll_ok_unix_ms=0,
                execution_epoch=1,
                lease_fencing_token=1,
                stream_seq=0,
            ),
            session_factory=async_db_factory,
        )
        assert r_base_null_ok.accepted is False
        assert r_base_null_ok.reason == "stale_poll_timestamp"

        r_base_rec = await ingest_collector_health(
            agent_v2_pb2.CollectorHealthReport(
                job_id=job2,
                host_id="h-health-b",
                device_serial="SER-HB",
                platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
                status=agent_v2_pb2.COLLECTOR_HEALTH_OK,
                last_poll_ok_unix_ms=t0_ms + 20000,
                execution_epoch=1,
                lease_fencing_token=1,
                stream_seq=0,
            ),
            session_factory=async_db_factory,
        )
        assert r_base_rec.accepted is True and r_base_rec.alert_emitted is False
    finally:
        hub.unregister_subscriber(sub)


# ── 4. LogOccurrenceSummary PG 原生去重 + 缺失 build + 代表选单与回滚 ─────────


@pytest.mark.asyncio
async def test_occurrence_dedup_build_isolation_single_rep_and_publish_rollback(async_db_factory):
    bus = _FakeNatsBus()
    store = _FakeObjectStore()
    root_id = 880000 + int(uuid.uuid4().int % 10000)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    occ_a = uuid.uuid4().hex + uuid.uuid4().hex
    occ_b = uuid.uuid4().hex + uuid.uuid4().hex
    occ_missing_build = uuid.uuid4().hex + uuid.uuid4().hex

    # 设备 1（host-a）上报 JE 发生
    r1 = await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            event_id="ev-1",
            plan_run_id=root_id,
            root_plan_run_id=root_id,
            job_id=91001,
            host_id="host-a",
            device_serial="SER-A",
            platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
            build_version="V150",
            occurrence_key=occ_a,
            issue_signature="mtk|JE|com.demo.crash",
            risk_level=agent_v2_pb2.RISK_LEVEL_B,
            event_dir_name="db.01.JE",
            summary_excerpt="NullPointerException",
            occurred_at_unix_ms=now_ms,
            collector_health=agent_v2_pb2.COLLECTOR_HEALTH_OK,
            execution_epoch=1,
            lease_fencing_token=10,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert r1.accepted is True
    assert r1.deduplicated is False
    assert r1.grant_issued is True
    assert r1.grant_id is not None
    assert len(bus.published) == 1
    assert bus.published[0][0] == host_command_subject("host-a", "upload_grant")

    # 同 occurrence_key 重复重投 → 严格幂等不增行不重发授权
    r1_dup = await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            event_id="ev-1",
            plan_run_id=root_id,
            root_plan_run_id=root_id,
            job_id=91001,
            host_id="host-a",
            device_serial="SER-A",
            platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
            build_version="V150",
            occurrence_key=occ_a,
            issue_signature="mtk|JE|com.demo.crash",
            risk_level=agent_v2_pb2.RISK_LEVEL_B,
            event_dir_name="db.01.JE",
            occurred_at_unix_ms=now_ms,
            execution_epoch=1,
            lease_fencing_token=10,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert r1_dup.accepted is True
    assert r1_dup.deduplicated is True
    assert r1_dup.grant_issued is False
    assert len(bus.published) == 1

    # 设备 2（host-b）同 build 同 signature 再次崩溃 → 入库计数+1，但同问题组已有代表，不重复签发授权！
    r2 = await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            event_id="ev-2",
            plan_run_id=root_id,
            root_plan_run_id=root_id,
            job_id=91002,
            host_id="host-b",
            device_serial="SER-B",
            platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
            build_version="V150",
            occurrence_key=occ_b,
            issue_signature="mtk|JE|com.demo.crash",
            risk_level=agent_v2_pb2.RISK_LEVEL_B,
            event_dir_name="db.02.JE",
            occurred_at_unix_ms=now_ms + 1000,
            execution_epoch=1,
            lease_fencing_token=11,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert r2.accepted is True
    assert r2.deduplicated is False
    assert r2.issue_signature_id == r1.issue_signature_id
    assert r2.grant_issued is False
    assert len(bus.published) == 1

    # 缺失 build_version（含 "unknown"）不得折叠进 V150，也不得落字面量 "unknown"（#4417）
    # 同时模拟本次 NATS 发布瞬态失败：必须自动回滚 GRANTED 占位至 NONE！
    bus.fail_next_publish = True
    with pytest.raises(RuntimeError, match="simulated transient NATS publish failure"):
        await ingest_log_occurrence(
            agent_v2_pb2.LogOccurrenceSummary(
                event_id="ev-3",
                plan_run_id=root_id,
                root_plan_run_id=root_id,
                job_id=91003,
                host_id="host-c",
                device_serial="SER-C",
                platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
                build_version="unknown",
                occurrence_key=occ_missing_build,
                issue_signature="unisoc|ANR|com.uni.app",
                risk_level=agent_v2_pb2.RISK_LEVEL_UNKNOWN,
                event_dir_name="ANR.103000001",
                occurred_at_unix_ms=now_ms + 2000,
                execution_epoch=1,
                lease_fencing_token=12,
                stream_seq=1,
            ),
            session_factory=async_db_factory,
            bus=bus,
            store=store,
        )

    async with async_db_factory() as session:
        row_c = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.occurrence_key == occ_missing_build)
            )
        ).scalar_one()
        assert row_c.build_version == ""
        assert row_c.build_version_missing is True
        assert row_c.upload_state == UPLOAD_STATE_NONE
        assert row_c.is_representative is False
        assert row_c.upload_grant_id is None

        # 验证长期事实表仅 1 条 MTK IssueSignature、2 条 IssueOccurrence
        occ_cnt = (
            await session.execute(
                select(func.count())
                .select_from(IssueOccurrence)
                .where(IssueOccurrence.signature_id == r1.issue_signature_id)
            )
        ).scalar_one()
        assert int(occ_cnt) == 2

        st_a = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == 91001)
            )
        ).scalar_one()
        assert st_a.received_occurrence_count == 1
        assert st_a.max_received_seq == 1


# ── 5. 代表回执 stat_object 核验 + 跨主机顺位切换 + 过期补偿 ───────────────────


@pytest.mark.asyncio
async def test_upload_receipt_stat_verification_failover_and_expiry_reconcile(async_db_factory):
    bus = _FakeNatsBus()
    store = _FakeObjectStore()
    root_id = 890000 + int(uuid.uuid4().int % 10000)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    occ_1 = uuid.uuid4().hex + uuid.uuid4().hex
    occ_2 = uuid.uuid4().hex + uuid.uuid4().hex
    occ_3 = uuid.uuid4().hex + uuid.uuid4().hex

    # 同问题组 3 个发生：host-1 (occ_1), host-1 (occ_2), host-2 (occ_3)
    res1 = await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            plan_run_id=root_id,
            root_plan_run_id=root_id,
            job_id=92001,
            host_id="host-1",
            device_serial="SER-1",
            platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
            build_version="V200",
            occurrence_key=occ_1,
            issue_signature="mtk|KE|kernel",
            risk_level=agent_v2_pb2.RISK_LEVEL_S,
            event_dir_name="db.01.KE",
            occurred_at_unix_ms=now_ms,
            execution_epoch=1,
            lease_fencing_token=1,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            plan_run_id=root_id,
            root_plan_run_id=root_id,
            job_id=92002,
            host_id="host-1",
            device_serial="SER-1B",
            platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
            build_version="V200",
            occurrence_key=occ_2,
            issue_signature="mtk|KE|kernel",
            risk_level=agent_v2_pb2.RISK_LEVEL_S,
            event_dir_name="db.02.KE",
            occurred_at_unix_ms=now_ms + 100,
            execution_epoch=1,
            lease_fencing_token=2,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            plan_run_id=root_id,
            root_plan_run_id=root_id,
            job_id=92003,
            host_id="host-2",
            device_serial="SER-2",
            platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
            build_version="V200",
            occurrence_key=occ_3,
            issue_signature="mtk|KE|kernel",
            risk_level=agent_v2_pb2.RISK_LEVEL_S,
            event_dir_name="db.03.KE",
            occurred_at_unix_ms=now_ms + 200,
            execution_epoch=1,
            lease_fencing_token=3,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert res1.grant_id is not None

    # 解析首份授权 object_key
    env1 = agent_v2_pb2.Envelope()
    env1.ParseFromString(bus.published[0][1])
    grant1 = env1.representative_upload_grant
    assert grant1.host_id == "host-1"

    # (A0) R2.1 围栏：旧代次 / 旧租约 / 零值绕过失败回执不得打翻当前活跃 GRANTED 代表！
    for bad_epoch, bad_lease in ((0, 0), (1, 0), (2, 1), (1, 99)):
        stale_rec = await ingest_upload_receipt(
            agent_v2_pb2.RepresentativeUploadReceipt(
                grant_id=grant1.grant_id,
                occurrence_key=occ_1,
                object_key=grant1.object_key,
                error_message="stale_worker_error",
                execution_epoch=bad_epoch,
                lease_fencing_token=bad_lease,
            ),
            session_factory=async_db_factory,
            bus=bus,
            store=store,
        )
        assert stale_rec.handled is False
        assert stale_rec.reason == "stale_epoch_or_lease"
    assert len(bus.published) == 1

    # (A) 对象存储瞬态故障必须上抛供 JetStream nak，绝不误判代表 FAILED！
    store.raise_on_stat = ObjectStoreError("transient S3 503")
    with pytest.raises(ObjectStoreError):
        await ingest_upload_receipt(
            agent_v2_pb2.RepresentativeUploadReceipt(
                grant_id=grant1.grant_id,
                occurrence_key=occ_1,
                object_key=grant1.object_key,
                sha256="a" * 64,
                size_bytes=1024,
                zstd_verified=True,
                execution_epoch=grant1.execution_epoch,
                lease_fencing_token=grant1.lease_fencing_token,
            ),
            session_factory=async_db_factory,
            bus=bus,
            store=store,
        )
    store.raise_on_stat = None

    # (B) 虚假回执（对象根本没在 SeaweedFS 落盘）→ 标 FAILED 并优先跨主机顺位切换至 host-2 (occ_3)！
    fail_res = await ingest_upload_receipt(
        agent_v2_pb2.RepresentativeUploadReceipt(
            grant_id=grant1.grant_id,
            occurrence_key=occ_1,
            object_key=grant1.object_key,
            sha256="a" * 64,
            size_bytes=1024,
            zstd_verified=True,
            execution_epoch=grant1.execution_epoch,
            lease_fencing_token=grant1.lease_fencing_token,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert fail_res.verified is False
    assert fail_res.reason == "object_not_found_in_store"
    assert fail_res.failover_triggered is True
    assert fail_res.failover_grant_id is not None
    assert len(bus.published) == 2
    assert bus.published[1][0] == host_command_subject("host-2", "upload_grant")

    env2 = agent_v2_pb2.Envelope()
    env2.ParseFromString(bus.published[1][1])
    grant2 = env2.representative_upload_grant
    assert grant2.occurrence_key == occ_3
    assert grant2.object_key != grant1.object_key

    # (C) 模拟 grant2 超期未回执 → reconcile_expired_representative_grants 自动切换至最后候选 occ_2！
    future_now = datetime.now(timezone.utc) + timedelta(seconds=1200)
    expired_n, failover_n = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=LogFunnelV2Settings(stp_v2_log_funnel_grant_ttl_seconds=900),
        now=future_now,
    )
    assert expired_n == 1
    assert failover_n == 1
    assert len(bus.published) == 3

    env3 = agent_v2_pb2.Envelope()
    env3.ParseFromString(bus.published[2][1])
    grant3 = env3.representative_upload_grant
    assert grant3.occurrence_key == occ_2

    # (D) grant3 真实落盘 SeaweedFS 并通过 stat_object + 大小核验 → VERIFIED！
    store.objects[grant3.object_key] = StoredObjectMeta(
        bucket=grant3.bucket,
        object_key=grant3.object_key,
        size_bytes=4096,
        etag="etag-ok",
        content_type="application/zstd",
        last_modified=datetime.now(timezone.utc),
        metadata={},
    )
    ok_res = await ingest_upload_receipt(
        agent_v2_pb2.RepresentativeUploadReceipt(
            grant_id=grant3.grant_id,
            occurrence_key=occ_2,
            object_key=grant3.object_key,
            sha256="b" * 64,
            size_bytes=4096,
            zstd_verified=True,
            execution_epoch=grant3.execution_epoch,
            lease_fencing_token=grant3.lease_fencing_token,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert ok_res.verified is True
    assert ok_res.failover_triggered is False

    # 重复回执完全幂等
    ok_dup = await ingest_upload_receipt(
        agent_v2_pb2.RepresentativeUploadReceipt(
            grant_id=grant3.grant_id,
            occurrence_key=occ_2,
            object_key=grant3.object_key,
            sha256="b" * 64,
            size_bytes=4096,
            zstd_verified=True,
            execution_epoch=grant3.execution_epoch,
            lease_fencing_token=grant3.lease_fencing_token,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert ok_dup.verified is True
    assert ok_dup.idempotent is True

    async with async_db_factory() as session:
        rows = (
            await session.execute(
                select(V2LogOccurrence)
                .where(V2LogOccurrence.root_plan_run_id == root_id)
                .order_by(V2LogOccurrence.id.asc())
            )
        ).scalars().all()
        states_by_key = {r.occurrence_key: (r.upload_state, r.is_representative) for r in rows}
        assert states_by_key[occ_1] == (UPLOAD_STATE_FAILED, False)
        assert states_by_key[occ_3] == (UPLOAD_STATE_FAILED, False)
        assert states_by_key[occ_2] == (UPLOAD_STATE_VERIFIED, True)


# ── 6. JobCompletionReport 终态、欠账清算、围栏、迟到摘要与防去重 ACK ─────────


@pytest.mark.asyncio
async def test_job_completion_settlement_debt_fencing_and_non_deduped_ack(async_db_factory):
    bus = _FakeNatsBus()
    host_clean = f"h-clean-{uuid.uuid4().hex[:6]}"
    pr1, dev1, job1 = await _seed_job_graph(
        async_db_factory,
        host_id=host_clean,
        serial=f"SER-C1-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.RUNNING.value,
        lease_generation=7,
    )

    # 错误 fencing_token=0 必须被围栏拒绝（防止零值绕过）
    stale_res = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-job1-bad",
            plan_run_id=pr1,
            root_plan_run_id=pr1,
            job_id=job1,
            host_id=host_clean,
            device_serial="SER-C1",
            execution_epoch=1,
            lease_fencing_token=0,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="d" * 64,
        ),
        session_factory=async_db_factory,
        bus=bus,
    )
    assert stale_res.ack_status == agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE

    # 合法完成（epoch=2, lease=7）：释放租约、持久化终态水印、发 ACCEPTED ACK
    good_rep = agent_v2_pb2.JobCompletionReport(
        completion_id="cid-job1-ok",
        plan_run_id=pr1,
        root_plan_run_id=pr1,
        job_id=job1,
        host_id=host_clean,
        device_serial="SER-C1",
        execution_epoch=2,
        lease_fencing_token=7,
        terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
        terminal_payload_digest="e" * 64,
        log_stream_final_seq=1,
        log_occurrence_count=1,
        log_stream_complete=True,
        has_launch_receipt=True,
    )
    ok_res = await ingest_job_completion(
        good_rep, session_factory=async_db_factory, bus=bus,
    )
    assert ok_res.ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    assert ok_res.lease_disposition == "released"

    # 重放完全相同的终态报告 → IDEMPOTENT_DUPLICATE 且 ACK 的 msg_id 必须不同于上次（防 2m 去重吞 ACK！）
    dup_res = await ingest_job_completion(
        good_rep, session_factory=async_db_factory, bus=bus,
    )
    assert dup_res.ack_status == agent_v2_pb2.TERMINAL_ACK_IDEMPOTENT_DUPLICATE
    ack_msg_ids = [item[2] for item in bus.published if item[0] == host_command_subject(host_clean, "ack")]
    assert len(ack_msg_ids) == 3
    assert ack_msg_ids[-1] != ack_msg_ids[-2]

    # R2.2：已终态后收到旧 worker 的迟到报告（epoch=1 < 2, 不同 digest）→ 必须返回
    # TERMINAL_ACK_STALE_EPOCH_OR_LEASE 而非 PAYLOAD_CONFLICT！
    stale_after_settle = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-job1-old-worker",
            plan_run_id=pr1,
            root_plan_run_id=pr1,
            job_id=job1,
            host_id=host_clean,
            device_serial="SER-C1",
            execution_epoch=1,
            lease_fencing_token=2,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_FAILED,
            terminal_payload_digest="c" * 64,
        ),
        session_factory=async_db_factory,
        bus=bus,
    )
    assert stale_after_settle.ack_status == agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE

    # 同代次同租约不同 digest 冲突重放 → PAYLOAD_CONFLICT
    conflict_rep = agent_v2_pb2.JobCompletionReport(
        completion_id="cid-job1-conflict",
        plan_run_id=pr1,
        root_plan_run_id=pr1,
        job_id=job1,
        host_id=host_clean,
        device_serial="SER-C1",
        execution_epoch=2,
        lease_fencing_token=7,
        terminal_status=agent_v2_pb2.JOB_TERMINAL_FAILED,
        terminal_payload_digest="f" * 64,
    )
    conflict_res = await ingest_job_completion(
        conflict_rep, session_factory=async_db_factory, bus=bus,
    )
    assert conflict_res.ack_status == agent_v2_pb2.TERMINAL_ACK_PAYLOAD_CONFLICT

    # 乱序迟到的同代次 LogOccurrenceSummary 仍必须被幂等吸收以对齐水线（ADR-0076 D3.2）
    late_occ = await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            plan_run_id=pr1,
            root_plan_run_id=pr1,
            job_id=job1,
            host_id=host_clean,
            device_serial="SER-C1",
            platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
            build_version="V200",
            occurrence_key=uuid.uuid4().hex + uuid.uuid4().hex,
            issue_signature="mtk|NE|com.late",
            risk_level=agent_v2_pb2.RISK_LEVEL_B,
            event_dir_name="db.01.NE",
            execution_epoch=2,
            lease_fencing_token=7,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
    )
    assert late_occ.accepted is True

    async with async_db_factory() as session:
        st1 = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job1)
            )
        ).scalar_one()
        assert st1.max_received_seq == st1.log_stream_final_seq == 1
        assert st1.received_occurrence_count == st1.log_occurrence_count == 1
        active_l1 = (
            await session.execute(
                select(DeviceLease).where(
                    DeviceLease.device_id == dev1,
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).scalars().first()
        assert active_l1 is None

    # ADR-0061 解除失败转欠账租约验证（power-cycle READBACK_FAILED → MAINTENANCE 归还欠账）
    host_debt = f"h-debt-{uuid.uuid4().hex[:6]}"
    pr2, dev2, job2 = await _seed_job_graph(
        async_db_factory,
        host_id=host_debt,
        serial=f"SER-D2-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.RUNNING.value,
        lease_generation=4,
        pipeline_def={
            "lifecycle": {
                "init": [{"step_id": "s1", "action": "script:powercycle_setup"}],
                "patrol": [],
                "teardown": [{"step_id": "t1", "action": "script:powercycle_finish"}],
            }
        },
    )
    debt_res = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-job2-debt",
            plan_run_id=pr2,
            root_plan_run_id=pr2,
            job_id=job2,
            host_id=host_debt,
            device_serial="SER-D2",
            execution_epoch=1,
            lease_fencing_token=4,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_ABORTED,
            terminal_payload_digest="9" * 64,
            disarm_results=[
                agent_v2_pb2.FamilyDisarmResult(
                    obligation_family="power-cycle",
                    result=agent_v2_pb2.DISARM_RESULT_READBACK_FAILED,
                    probe_evidence="usb offline during probe",
                    disarm_action_name="powercycle_finish",
                )
            ],
            log_stream_final_seq=0,
            log_occurrence_count=0,
            log_stream_complete=True,
        ),
        session_factory=async_db_factory,
        bus=bus,
    )
    assert debt_res.ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    assert debt_res.lease_disposition == "converted_to_maintenance_debt"
    assert "power-cycle" in debt_res.opened_debt_families

    async with async_db_factory() as session:
        debt_lease = (
            await session.execute(
                select(DeviceLease).where(
                    DeviceLease.device_id == dev2,
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).scalar_one()
        assert debt_lease.lease_type == LeaseType.MAINTENANCE.value
        assert debt_lease.reason == DEBT_LEASE_REASON
        debts = (
            await session.execute(
                select(DeviceReturnDebt).where(DeviceReturnDebt.device_id == dev2)
            )
        ).scalars().all()
        assert len(debts) == 1
        assert debts[0].family == "power-cycle"


# ── 7. Consumer 毒丸 term() vs 瞬态错 nak() 语义 ─────────────────────────────


@pytest.mark.asyncio
async def test_consumer_terms_poison_and_naks_transient_errors(async_db_factory):
    bus = _FakeNatsBus()
    store = _FakeObjectStore()
    consumer = V2LogFunnelConsumer(
        bus=bus,  # type: ignore[arg-type]
        store=store,  # type: ignore[arg-type]
        session_factory=async_db_factory,
    )

    # 1) 毒丸（空字节 / 缺必填字段）→ term()
    poison_msg = _FakeJetStreamMsg(subject="stp.events.job.1.launch", data=b"")
    await consumer._handle_message(poison_msg, bus)  # type: ignore[arg-type]
    assert poison_msg.termed is True
    assert poison_msg.acked is False

    bad_env = agent_v2_pb2.Envelope(
        schema_version=2,
        launch_receipt=agent_v2_pb2.LaunchReceipt(job_id=0, execution_epoch=0),
    )
    poison_msg2 = _FakeJetStreamMsg(
        subject="stp.events.job.0.launch", data=bad_env.SerializeToString(),
    )
    await consumer._handle_message(poison_msg2, bus)  # type: ignore[arg-type]
    assert poison_msg2.termed is True

    # 2) 瞬态对象存储错误 → nak(delay=2.0) 供 JetStream 重投
    occ_k = uuid.uuid4().hex + uuid.uuid4().hex
    res = await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            plan_run_id=930001,
            root_plan_run_id=930001,
            job_id=930011,
            host_id="h-nak",
            device_serial="SER-NAK",
            platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
            build_version="V300",
            occurrence_key=occ_k,
            issue_signature="mtk|ANR|com.nak",
            risk_level=agent_v2_pb2.RISK_LEVEL_B,
            execution_epoch=1,
            lease_fencing_token=1,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert res.grant_id is not None
    env_grant = agent_v2_pb2.Envelope()
    env_grant.ParseFromString(bus.published[0][1])
    grant = env_grant.representative_upload_grant

    store.raise_on_stat = ObjectStoreError("S3 timeout")
    rec_env = agent_v2_pb2.Envelope(
        schema_version=2,
        representative_upload_receipt=agent_v2_pb2.RepresentativeUploadReceipt(
            grant_id=grant.grant_id,
            occurrence_key=occ_k,
            object_key=grant.object_key,
            sha256="c" * 64,
            size_bytes=512,
            zstd_verified=True,
            execution_epoch=grant.execution_epoch,
            lease_fencing_token=grant.lease_fencing_token,
        ),
    )
    transient_msg = _FakeJetStreamMsg(
        subject="stp.events.host.upload_receipt.h-nak",
        data=rec_env.SerializeToString(),
    )
    await consumer._handle_message(transient_msg, bus)  # type: ignore[arg-type]
    assert transient_msg.naked is True
    assert transient_msg.nak_delay == 2.0
    assert transient_msg.acked is False
    assert transient_msg.termed is False

    # N2: 指数退避 nak 延迟校验（2s → 4s → 8s → ... → 60s）
    assert V2LogFunnelConsumer._nak_backoff_seconds(type("_M", (), {"metadata": type("_MD", (), {"num_delivered": 1})()})()) == 2.0
    assert V2LogFunnelConsumer._nak_backoff_seconds(type("_M", (), {"metadata": type("_MD", (), {"num_delivered": 4})()})()) == 16.0
    assert V2LogFunnelConsumer._nak_backoff_seconds(type("_M", (), {"metadata": type("_MD", (), {"num_delivered": 20})()})()) == 60.0

    # N4: 超长 occurrence_key (>64) 必须显式按毒丸拒收，不得静默截断合并！
    with pytest.raises(PoisonPayloadError, match="exceeds 64 chars"):
        await ingest_log_occurrence(
            agent_v2_pb2.LogOccurrenceSummary(
                plan_run_id=930001,
                root_plan_run_id=930001,
                job_id=930011,
                host_id="h-nak",
                device_serial="SER-NAK",
                platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
                build_version="V300",
                occurrence_key="x" * 71,
                issue_signature="mtk|ANR|com.nak",
                execution_epoch=1,
                lease_fencing_token=1,
                stream_seq=2,
            ),
            session_factory=async_db_factory,
        )

    # 3) 瞬态故障自愈测试：若顺位切换时 NATS 发布失败，重投失败回执必须自动补发下一候选授权
    #    且全部候选耗尽时返回 exhausted=True
    root_heal = 940000 + int(uuid.uuid4().int % 10000)
    occ_h1 = uuid.uuid4().hex + uuid.uuid4().hex
    occ_h2 = uuid.uuid4().hex + uuid.uuid4().hex
    r_h1 = await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            plan_run_id=root_heal,
            root_plan_run_id=root_heal,
            job_id=940011,
            host_id="h-heal-1",
            device_serial="SER-H1",
            platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
            build_version="UNI-V1",
            occurrence_key=occ_h1,
            issue_signature="unisoc|JE|com.heal",
            risk_level=agent_v2_pb2.RISK_LEVEL_B,
            execution_epoch=1,
            lease_fencing_token=1,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    await ingest_log_occurrence(
        agent_v2_pb2.LogOccurrenceSummary(
            plan_run_id=root_heal,
            root_plan_run_id=root_heal,
            job_id=940012,
            host_id="h-heal-2",
            device_serial="SER-H2",
            platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
            build_version="UNI-V1",
            occurrence_key=occ_h2,
            issue_signature="unisoc|JE|com.heal",
            risk_level=agent_v2_pb2.RISK_LEVEL_B,
            execution_epoch=1,
            lease_fencing_token=2,
            stream_seq=1,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert r_h1.grant_id is not None

    # 首次收到 h-heal-1 失败回执时模拟 NATS 发布顺位授权失败
    bus.fail_next_publish = True
    failed_rec_h1 = agent_v2_pb2.RepresentativeUploadReceipt(
        grant_id=r_h1.grant_id,
        occurrence_key=occ_h1,
        error_message="spool_dir_missing",
        execution_epoch=1,
        lease_fencing_token=1,
    )
    with pytest.raises(RuntimeError, match="simulated transient NATS publish failure"):
        await ingest_upload_receipt(
            failed_rec_h1, session_factory=async_db_factory, bus=bus, store=store,
        )

    # JetStream 重投同一条失败回执 → 自愈补发 h-heal-2 顺位授权！
    healed = await ingest_upload_receipt(
        failed_rec_h1, session_factory=async_db_factory, bus=bus, store=store,
    )
    assert healed.failover_triggered is True
    assert healed.failover_grant_id is not None

    async with async_db_factory() as session:
        row_h2 = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.occurrence_key == occ_h2)
            )
        ).scalar_one()
        assert row_h2.upload_state == UPLOAD_STATE_GRANTED

    # h-heal-2 也失败 → 候选耗尽 exhausted=True
    exhausted_res = await ingest_upload_receipt(
        agent_v2_pb2.RepresentativeUploadReceipt(
            grant_id=healed.failover_grant_id,
            occurrence_key=occ_h2,
            error_message="disk_io_error",
            execution_epoch=1,
            lease_fencing_token=2,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert exhausted_res.verified is False
    assert exhausted_res.failover_triggered is False
    assert exhausted_res.exhausted is True

    # 4) Envelope 未知载荷 → ack() 安全忽略
    other_env = agent_v2_pb2.Envelope(schema_version=2)
    kind, out = await dispatch_funnel_envelope_bytes(
        other_env.SerializeToString(), session_factory=async_db_factory,
    )
    assert kind == "ignored"
    assert out is None
    with pytest.raises(PoisonPayloadError):
        await dispatch_funnel_envelope_bytes(b"\xff\xff\xff\xff", session_factory=async_db_factory)


# ── 8. R1 专项：UNKNOWN 作业必须拒收直接终态，且过期租约不得结算 ─────────────


@pytest.mark.asyncio
async def test_job_completion_rejects_unknown_job_and_expired_lease(async_db_factory):
    bus = _FakeNatsBus()

    # (1) UNKNOWN 态作业即便持有未过期 ACTIVE 租约，也必须拒收直接 COMPLETED（ADR-0074 D5.2）
    host_u = f"h-unk-{uuid.uuid4().hex[:6]}"
    pr_u, _dev_u, job_u = await _seed_job_graph(
        async_db_factory,
        host_id=host_u,
        serial=f"SER-U-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.UNKNOWN.value,
        lease_generation=5,
    )
    unk_res = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-unk-bypass",
            plan_run_id=pr_u,
            root_plan_run_id=pr_u,
            job_id=job_u,
            host_id=host_u,
            device_serial="SER-U",
            execution_epoch=1,
            lease_fencing_token=5,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="1" * 64,
        ),
        session_factory=async_db_factory,
        bus=bus,
    )
    assert unk_res.ack_status == agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE
    assert unk_res.detail == "unknown_job_requires_resume_handshake"

    async with async_db_factory() as session:
        job_row = await session.get(JobInstance, job_u)
        assert job_row is not None
        assert job_row.status == JobStatus.UNKNOWN.value

    # (2) RUNNING 作业若 ACTIVE 租约已过期（expires_at <= now）同样必须拒收终态
    host_e = f"h-exp-{uuid.uuid4().hex[:6]}"
    pr_e, dev_e, job_e = await _seed_job_graph(
        async_db_factory,
        host_id=host_e,
        serial=f"SER-E-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.RUNNING.value,
        lease_generation=6,
    )
    async with async_db_factory() as session:
        lease_row = (
            await session.execute(
                select(DeviceLease).where(
                    DeviceLease.device_id == dev_e,
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).scalar_one()
        lease_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=30)
        await session.commit()

    exp_res = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-exp-lease",
            plan_run_id=pr_e,
            root_plan_run_id=pr_e,
            job_id=job_e,
            host_id=host_e,
            device_serial="SER-E",
            execution_epoch=1,
            lease_fencing_token=6,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="2" * 64,
        ),
        session_factory=async_db_factory,
        bus=bus,
    )
    assert exp_res.ack_status == agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE
    assert exp_res.detail == "lease_expired"

    async with async_db_factory() as session:
        job_e_row = await session.get(JobInstance, job_e)
        assert job_e_row is not None
        assert job_e_row.status == JobStatus.RUNNING.value


# ── 9. R4 专项：批量超期切换发布失败隔离与全 NONE 遗留组自动补选 ─────────────


@pytest.mark.asyncio
async def test_reconcile_expired_grants_isolates_publish_failure_and_backfills_unrepresented_groups(
    async_db_factory,
):
    bus = _FakeNatsBus()
    store = _FakeObjectStore()
    root_id = 950000 + int(uuid.uuid4().int % 10000)
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    # 构造两个独立问题组 Group A (JE) 与 Group B (NE)，每组各 2 个候选（首候选 GRANTED，次候选 NONE）
    occ_a1, occ_a2 = uuid.uuid4().hex + uuid.uuid4().hex, uuid.uuid4().hex + uuid.uuid4().hex
    occ_b1, occ_b2 = uuid.uuid4().hex + uuid.uuid4().hex, uuid.uuid4().hex + uuid.uuid4().hex
    for idx, (occ_k, sig, hid, ser) in enumerate(
        [
            (occ_a1, "mtk|JE|com.group.a", "h-a-1", "SER-A1"),
            (occ_a2, "mtk|JE|com.group.a", "h-a-2", "SER-A2"),
            (occ_b1, "mtk|NE|com.group.b", "h-b-1", "SER-B1"),
            (occ_b2, "mtk|NE|com.group.b", "h-b-2", "SER-B2"),
        ],
        start=1,
    ):
        await ingest_log_occurrence(
            agent_v2_pb2.LogOccurrenceSummary(
                plan_run_id=root_id,
                root_plan_run_id=root_id,
                job_id=950100 + idx,
                host_id=hid,
                device_serial=ser,
                platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
                build_version="V400",
                occurrence_key=occ_k,
                issue_signature=sig,
                risk_level=agent_v2_pb2.RISK_LEVEL_B,
                execution_epoch=1,
                lease_fencing_token=idx,
                stream_seq=1,
                occurred_at_unix_ms=now_ms + idx,
            ),
            session_factory=async_db_factory,
            bus=bus,
            store=store,
            now=now,
        )
    assert len(bus.published) == 2

    # 模拟第 1 组（occ_a2）顺位授权 NATS 发布失败，但第 2 组（occ_b2）必须正常发出且不中断！
    bus.fail_next_publish = True
    future_now = now + timedelta(seconds=1200)
    expired_n, failover_n = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=LogFunnelV2Settings(stp_v2_log_funnel_grant_ttl_seconds=900),
        now=future_now,
        root_plan_run_id=root_id,
    )
    assert expired_n == 2
    assert failover_n == 1
    assert len(bus.published) == 3  # Group B 的 occ_b2 已成功发出 NATS 授权！

    async with async_db_factory() as session:
        rows = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.root_plan_run_id == root_id)
            )
        ).scalars().all()
        state_map = {r.occurrence_key: r.upload_state for r in rows}
        assert state_map[occ_a1] == UPLOAD_STATE_FAILED
        assert state_map[occ_a2] == UPLOAD_STATE_NONE  # 失败自身干净回滚
        assert state_map[occ_b1] == UPLOAD_STATE_FAILED
        assert state_map[occ_b2] == UPLOAD_STATE_GRANTED  # 兄弟组未被中断、已发出指令

    # 下轮 NATS 恢复后再跑 reconcile：自动兜底补选无活跃代表的 Group A (occ_a2)！
    expired_n2, failover_n2 = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=LogFunnelV2Settings(stp_v2_log_funnel_grant_ttl_seconds=900),
        now=future_now + timedelta(seconds=60),
        root_plan_run_id=root_id,
    )
    assert expired_n2 == 0
    assert failover_n2 == 1
    assert len(bus.published) == 4

    async with async_db_factory() as session:
        row_a2 = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.occurrence_key == occ_a2)
            )
        ).scalar_one()
        assert row_a2.upload_state == UPLOAD_STATE_GRANTED
        assert row_a2.is_representative is True


# ── 10. #4697 U5：代表授权异常回滚、空 host_id 候选过滤与 grace 回收窗口 ────────


def _u5_occurrence_summary(
    *,
    root_id: int,
    job_id: int,
    host_id: str,
    serial: str,
    occurrence_key: str,
    issue_signature: str,
    occurred_at_ms: int,
    token: int = 1,
) -> agent_v2_pb2.LogOccurrenceSummary:
    return agent_v2_pb2.LogOccurrenceSummary(
        plan_run_id=root_id,
        root_plan_run_id=root_id,
        job_id=job_id,
        host_id=host_id,
        device_serial=serial,
        platform=agent_v2_pb2.DEVICE_PLATFORM_MTK,
        build_version="V500",
        occurrence_key=occurrence_key,
        issue_signature=issue_signature,
        risk_level=agent_v2_pb2.RISK_LEVEL_B,
        event_dir_name="db.01.JE",
        occurred_at_unix_ms=occurred_at_ms,
        execution_epoch=1,
        lease_fencing_token=token,
        stream_seq=1,
    )


@pytest.mark.asyncio
async def test_u5_presign_put_failure_rolls_back_granted_placeholder(async_db_factory):
    bus = _FakeNatsBus()
    store = _FakeObjectStore()
    root_id = 960000 + int(uuid.uuid4().int % 10000)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    occ_1 = uuid.uuid4().hex + uuid.uuid4().hex
    occ_2 = uuid.uuid4().hex + uuid.uuid4().hex
    sig = "mtk|JE|com.u5.presign"

    store.raise_on_presign = ObjectStoreError("simulated presign_put failure")
    with pytest.raises(ObjectStoreError, match="simulated presign_put failure"):
        await ingest_log_occurrence(
            _u5_occurrence_summary(
                root_id=root_id, job_id=96101, host_id="host-u5-a",
                serial="SER-U5-A", occurrence_key=occ_1, issue_signature=sig,
                occurred_at_ms=now_ms,
            ),
            session_factory=async_db_factory,
            bus=bus,
            store=store,
        )

    assert bus.published == []
    async with async_db_factory() as session:
        row = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.occurrence_key == occ_1)
            )
        ).scalar_one()
        assert row.upload_state == UPLOAD_STATE_NONE
        assert row.upload_state == "NONE"
        assert row.is_representative is False
        assert row.upload_grant_id is None
        assert row.upload_bucket is None
        assert row.upload_object_key is None
        assert row.upload_granted_at is None

    # 占位已回滚后下一发生可重新申领（无孤儿 GRANTED 占住唯一索引槽位）。
    store.raise_on_presign = None
    res_2 = await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_id, job_id=96102, host_id="host-u5-b",
            serial="SER-U5-B", occurrence_key=occ_2, issue_signature=sig,
            occurred_at_ms=now_ms + 100, token=2,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert res_2.grant_issued is True
    assert len(bus.published) == 1


@pytest.mark.parametrize("bad_host_id", ["", "   "])
@pytest.mark.asyncio
async def test_u5_blank_host_id_publish_rolls_back_granted_placeholder(
    async_db_factory, bad_host_id
):
    bus = _FakeNatsBus()
    store = _FakeObjectStore()
    root_id = 961000 + int(uuid.uuid4().int % 10000)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    occ = uuid.uuid4().hex + uuid.uuid4().hex

    res = await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_id, job_id=96201, host_id="host-u5-blank",
            serial="SER-U5-BLANK", occurrence_key=occ,
            issue_signature="mtk|JE|com.u5.blankhost", occurred_at_ms=now_ms,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert res.grant_issued is True
    assert len(bus.published) == 1

    async with async_db_factory() as session:
        row = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.occurrence_key == occ)
            )
        ).scalar_one()
        dispatch = _PendingGrantDispatch(
            occurrence_row_id=int(row.id),
            grant_id=str(row.upload_grant_id),
            occurrence_key=str(row.occurrence_key),
            issue_signature=str(row.issue_signature),
            host_id=bad_host_id,
            device_serial=str(row.device_serial),
            bucket=str(row.upload_bucket),
            object_key=str(row.upload_object_key),
            execution_epoch=int(row.execution_epoch),
            lease_fencing_token=int(row.lease_fencing_token),
        )

    with pytest.raises(ValueError):
        await _publish_representative_grant_or_rollback(
            dispatch,
            store=store,
            bus=bus,
            session_factory=async_db_factory,
            grant_ttl_seconds=900,
        )

    # 部署消息构造/发布前即失败，不得再发出任何 NATS 指令。
    assert len(bus.published) == 1
    async with async_db_factory() as session:
        row = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.occurrence_key == occ)
            )
        ).scalar_one()
        assert row.upload_state == UPLOAD_STATE_NONE
        assert row.upload_state == "NONE"
        assert row.is_representative is False
        assert row.upload_grant_id is None
        assert row.upload_bucket is None
        assert row.upload_object_key is None
        assert row.upload_granted_at is None


@pytest.mark.asyncio
async def test_u5_try_claim_skips_empty_and_whitespace_host_id_candidates(async_db_factory):
    bus = _FakeNatsBus()
    store = _FakeObjectStore()
    root_id = 962000 + int(uuid.uuid4().int % 10000)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    occ_empty = uuid.uuid4().hex + uuid.uuid4().hex
    occ_ws = uuid.uuid4().hex + uuid.uuid4().hex
    occ_valid = uuid.uuid4().hex + uuid.uuid4().hex
    occ_blank_only = uuid.uuid4().hex + uuid.uuid4().hex
    sig = "mtk|ANR|com.u5.claim"

    # 空 host_id 候选入库后不申领授权。
    r_empty = await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_id, job_id=96301, host_id="",
            serial="SER-U5-EMPTY", occurrence_key=occ_empty,
            issue_signature=sig, occurred_at_ms=now_ms,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert r_empty.accepted is True
    assert r_empty.grant_issued is False

    # 全空白 host_id（ingest 归一为空后，模拟库内已存在空白行）。
    r_ws = await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_id, job_id=96302, host_id="   ",
            serial="SER-U5-WS", occurrence_key=occ_ws,
            issue_signature=sig, occurred_at_ms=now_ms + 1, token=2,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert r_ws.accepted is True
    assert r_ws.grant_issued is False
    async with async_db_factory() as session:
        row_ws = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.occurrence_key == occ_ws)
            )
        ).scalar_one()
        row_ws.host_id = "   "
        await session.commit()
    assert bus.published == []

    # 合法 host_id 候选必须跳过前两条不可投递行，直接被选中并成功发布授权。
    r_valid = await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_id, job_id=96303, host_id="host-u5-valid",
            serial="SER-U5-VALID", occurrence_key=occ_valid,
            issue_signature=sig, occurred_at_ms=now_ms + 2, token=3,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert r_valid.grant_issued is True
    assert len(bus.published) == 1
    env = agent_v2_pb2.Envelope()
    env.ParseFromString(bus.published[0][1])
    grant = env.representative_upload_grant
    assert grant.host_id == "host-u5-valid"
    assert grant.occurrence_key == occ_valid

    async with async_db_factory() as session:
        rows = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.root_plan_run_id == root_id)
            )
        ).scalars().all()
        by_key = {r.occurrence_key: r for r in rows}
        assert by_key[occ_empty].upload_state == UPLOAD_STATE_NONE
        assert by_key[occ_empty].is_representative is False
        assert by_key[occ_ws].upload_state == UPLOAD_STATE_NONE
        assert by_key[occ_ws].is_representative is False
        assert by_key[occ_valid].upload_state == UPLOAD_STATE_GRANTED
        assert by_key[occ_valid].is_representative is True

    # 独立问题组仅有空白 host_id 候选：兜底补选不得选中并发布不可投递授权。
    r_blank_only = await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_id, job_id=96304, host_id="",
            serial="SER-U5-BLANKONLY", occurrence_key=occ_blank_only,
            issue_signature="mtk|ANR|com.u5.blankonly",
            occurred_at_ms=now_ms + 3, token=4,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
    )
    assert r_blank_only.accepted is True
    assert r_blank_only.grant_issued is False
    expired_n, failover_n = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=LogFunnelV2Settings(stp_v2_log_funnel_grant_ttl_seconds=900),
        now=datetime.now(timezone.utc),
        root_plan_run_id=root_id,
    )
    assert (expired_n, failover_n) == (0, 0)
    assert len(bus.published) == 1


@pytest.mark.asyncio
async def test_u5_reconcile_expired_grants_honors_grace_window_and_override(async_db_factory):
    bus = _FakeNatsBus()
    store = _FakeObjectStore()
    root_id = 963000 + int(uuid.uuid4().int % 10000)
    t0 = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    ttl = 900
    occ_1 = uuid.uuid4().hex + uuid.uuid4().hex
    occ_2 = uuid.uuid4().hex + uuid.uuid4().hex
    sig = "mtk|KE|com.u5.grace"

    r1 = await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_id, job_id=96401, host_id="host-u5-g1",
            serial="SER-U5-G1", occurrence_key=occ_1, issue_signature=sig,
            occurred_at_ms=int(t0.timestamp() * 1000),
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        now=t0,
    )
    assert r1.grant_issued is True
    await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_id, job_id=96402, host_id="host-u5-g2",
            serial="SER-U5-G2", occurrence_key=occ_2, issue_signature=sig,
            occurred_at_ms=int((t0 + timedelta(seconds=1)).timestamp() * 1000),
            token=2,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        now=t0 + timedelta(seconds=1),
    )
    assert len(bus.published) == 1

    settings = LogFunnelV2Settings(stp_v2_log_funnel_grant_ttl_seconds=ttl)

    # grace 窗口内与精确 ttl+grace 边界均不得误回收在途 GRANTED。
    n_in, f_in = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=settings,
        now=t0 + timedelta(seconds=ttl + 29),
        root_plan_run_id=root_id,
    )
    assert (n_in, f_in) == (0, 0)
    n_edge, f_edge = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=settings,
        now=t0 + timedelta(seconds=ttl + 30),
        root_plan_run_id=root_id,
    )
    assert (n_edge, f_edge) == (0, 0)
    assert len(bus.published) == 1

    async with async_db_factory() as session:
        rows = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.root_plan_run_id == root_id)
            )
        ).scalars().all()
        by_key = {r.occurrence_key: r for r in rows}
        assert by_key[occ_1].upload_state == UPLOAD_STATE_GRANTED
        assert by_key[occ_1].is_representative is True
        assert by_key[occ_2].upload_state == UPLOAD_STATE_NONE

    # 超过 ttl+grace 后正常回收并补选下一候选。
    n_out, f_out = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=settings,
        now=t0 + timedelta(seconds=ttl + 31),
        root_plan_run_id=root_id,
    )
    assert (n_out, f_out) == (1, 1)
    assert len(bus.published) == 2
    env_2 = agent_v2_pb2.Envelope()
    env_2.ParseFromString(bus.published[1][1])
    grant_2 = env_2.representative_upload_grant
    assert grant_2.occurrence_key == occ_2
    assert grant_2.host_id == "host-u5-g2"
    async with async_db_factory() as session:
        rows = (
            await session.execute(
                select(V2LogOccurrence).where(V2LogOccurrence.root_plan_run_id == root_id)
            )
        ).scalars().all()
        by_key = {r.occurrence_key: r for r in rows}
        assert by_key[occ_1].upload_state == UPLOAD_STATE_FAILED
        assert by_key[occ_1].upload_error == "grant_expired"
        assert by_key[occ_2].upload_state == UPLOAD_STATE_GRANTED
        assert by_key[occ_2].is_representative is True

    # 函数参数 grace_seconds 覆盖默认常量：默认 30s 下 ttl+60 已到期，
    # 显式 120s 时必须延后到 ttl+120 之后才回收。
    root_override = 964000 + int(uuid.uuid4().int % 10000)
    occ_a = uuid.uuid4().hex + uuid.uuid4().hex
    occ_b = uuid.uuid4().hex + uuid.uuid4().hex
    r_a = await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_override, job_id=96411, host_id="host-u5-o1",
            serial="SER-U5-O1", occurrence_key=occ_a,
            issue_signature="mtk|KE|com.u5.graceoverride",
            occurred_at_ms=int(t0.timestamp() * 1000),
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        now=t0,
    )
    assert r_a.grant_issued is True
    await ingest_log_occurrence(
        _u5_occurrence_summary(
            root_id=root_override, job_id=96412, host_id="host-u5-o2",
            serial="SER-U5-O2", occurrence_key=occ_b,
            issue_signature="mtk|KE|com.u5.graceoverride",
            occurred_at_ms=int((t0 + timedelta(seconds=1)).timestamp() * 1000),
            token=2,
        ),
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        now=t0 + timedelta(seconds=1),
    )
    published_before = len(bus.published)
    n_override_in, f_override_in = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=settings,
        now=t0 + timedelta(seconds=ttl + 60),
        root_plan_run_id=root_override,
        grace_seconds=120,
    )
    assert (n_override_in, f_override_in) == (0, 0)
    assert len(bus.published) == published_before
    n_override_out, f_override_out = await reconcile_expired_representative_grants(
        session_factory=async_db_factory,
        bus=bus,
        store=store,
        settings=settings,
        now=t0 + timedelta(seconds=ttl + 121),
        root_plan_run_id=root_override,
        grace_seconds=120,
    )
    assert (n_override_out, f_override_out) == (1, 1)
    assert len(bus.published) == published_before + 1


# ── 10. #4749 U2：JobResumeRequest/Response 恢复握手闭环 ──────────────────────


@pytest.mark.asyncio
async def test_job_resume_unknown_to_running_to_completed_e2e_4749(async_db_factory):
    """UNKNOWN + 过期 ACTIVE 租约 → 直接终态被拒 → resume 升代次 → 新代次结算 COMPLETED。"""
    bus = _FakeNatsBus()
    host_r = f"h-resume-{uuid.uuid4().hex[:6]}"
    serial_r = f"SER-RES-{uuid.uuid4().hex[:6]}"
    t0 = datetime.now(timezone.utc)
    pr_id, dev_id, job_id = await _seed_job_graph(
        async_db_factory,
        host_id=host_r,
        serial=serial_r,
        job_status=JobStatus.UNKNOWN.value,
        lease_generation=5,
    )
    async with async_db_factory() as session:
        job = await session.get(JobInstance, job_id)
        assert job is not None
        job.ended_at = t0 - timedelta(seconds=120)
        await session.flush()
        lease = (
            await session.execute(
                select(DeviceLease).where(
                    DeviceLease.device_id == dev_id,
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).scalar_one()
        lease.expires_at = t0 - timedelta(seconds=30)
        session.add(
            V2JobStreamState(
                job_id=job_id,
                plan_run_id=pr_id,
                root_plan_run_id=pr_id,
                host_id=host_r,
                device_serial=serial_r,
                platform="MTK",
                execution_epoch=1,
                lease_fencing_token=5,
                collector_health_seq=7,
            )
        )
        await session.commit()

    # 1) UNKNOWN 态直接上报终态仍被严格拒绝（既有行为保持不变）
    rejected = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-resume-pre",
            plan_run_id=pr_id,
            root_plan_run_id=pr_id,
            job_id=job_id,
            host_id=host_r,
            device_serial=serial_r,
            execution_epoch=1,
            lease_fencing_token=5,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="a" * 64,
        ),
        session_factory=async_db_factory,
        bus=bus,
        now=t0,
    )
    assert rejected.ack_status == agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE
    assert rejected.detail == "unknown_job_requires_resume_handshake"
    assert len(bus.published) == 1
    ack_subject, ack_payload, _ = bus.published[0]
    assert ack_subject == host_command_subject(host_r, "ack")
    ack_env = agent_v2_pb2.Envelope()
    ack_env.ParseFromString(ack_payload)
    assert (
        ack_env.job_completion_ack.ack_status
        == agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE
    )
    assert ack_env.job_completion_ack.detail == "unknown_job_requires_resume_handshake"

    # 2) JobResumeRequest 经 Envelope 统一分派：UNKNOWN → RUNNING，epoch 1 → 2
    resume_env = agent_v2_pb2.Envelope(
        schema_version=2,
        job_resume_request=agent_v2_pb2.JobResumeRequest(
            request_id="req-1",
            job_id=job_id,
            host_id=host_r,
            device_serial=serial_r,
            current_execution_epoch=1,
            lease_fencing_token=5,
            resume_attempt=1,
            requested_at_unix_ms=int(t0.timestamp() * 1000),
        ),
    )
    kind, result = await dispatch_funnel_envelope_bytes(
        resume_env.SerializeToString(),
        session_factory=async_db_factory,
        bus=bus,
        now=t0,
    )
    assert kind == "job_resume_request"
    assert result.granted is True
    assert result.granted_execution_epoch == 2
    assert result.lease_fencing_token == 5
    assert result.reject_reason == ""
    assert result.idempotent_replay is False

    assert len(bus.published) == 2
    resp_subject, resp_payload, _ = bus.published[1]
    assert resp_subject == host_command_subject(host_r, "resume_response")
    resp_env = agent_v2_pb2.Envelope()
    resp_env.ParseFromString(resp_payload)
    assert resp_env.schema_version == 2
    assert resp_env.trace_id == f"resume-resp:{job_id}:req-1"
    resp = resp_env.job_resume_response
    assert resp.request_id == "req-1"
    assert resp.job_id == job_id
    assert resp.granted is True
    assert resp.granted_execution_epoch == 2
    assert resp.lease_fencing_token == 5
    assert resp.reject_reason == ""
    assert resp.responded_at_unix_ms == int(t0.timestamp() * 1000)

    async with async_db_factory() as session:
        job_after = await session.get(JobInstance, job_id)
        state_after = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        lease_after = (
            await session.execute(
                select(DeviceLease).where(
                    DeviceLease.device_id == dev_id,
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).scalar_one()
        assert job_after is not None
        assert job_after.status == JobStatus.RUNNING.value
        assert job_after.ended_at is None
        assert job_after.status_reason == "v2_resume_granted:req-1:e1->2"
        assert state_after.execution_epoch == 2
        assert state_after.collector_health_seq == 0
        assert lease_after.renewed_at == t0
        assert lease_after.expires_at == t0 + timedelta(
            seconds=DEFAULT_LEASE_TTL_SECONDS
        )
        assert lease_after.expires_at > t0

    # 3) 新代次 e2 终态上报正常结算为 COMPLETED
    completed = await ingest_job_completion(
        agent_v2_pb2.JobCompletionReport(
            completion_id="cid-resume-post",
            plan_run_id=pr_id,
            root_plan_run_id=pr_id,
            job_id=job_id,
            host_id=host_r,
            device_serial=serial_r,
            execution_epoch=2,
            lease_fencing_token=5,
            terminal_status=agent_v2_pb2.JOB_TERMINAL_COMPLETED,
            terminal_payload_digest="b" * 64,
            log_stream_final_seq=10,
            log_occurrence_count=2,
            log_stream_complete=True,
        ),
        session_factory=async_db_factory,
        bus=bus,
        now=t0 + timedelta(seconds=1),
    )
    assert completed.ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    assert completed.detail == ""

    assert len(bus.published) == 3
    final_subject, final_payload, _ = bus.published[2]
    assert final_subject == host_command_subject(host_r, "ack")
    final_env = agent_v2_pb2.Envelope()
    final_env.ParseFromString(final_payload)
    assert final_env.job_completion_ack.ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    assert final_env.job_completion_ack.execution_epoch == 2

    async with async_db_factory() as session:
        job_final = await session.get(JobInstance, job_id)
        state_final = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        assert job_final is not None
        assert job_final.status == JobStatus.COMPLETED.value
        assert state_final.terminal_status == JobStatus.COMPLETED.value
        assert state_final.execution_epoch == 2
        assert state_final.completion_id == "cid-resume-post"


@pytest.mark.asyncio
async def test_job_resume_poison_dispatch_and_consumer_term_4749(async_db_factory):
    bus = _FakeNatsBus()
    defaults = {
        "request_id": "req-poison",
        "job_id": 1,
        "host_id": "h-poison",
        "device_serial": "SER-POISON",
        "current_execution_epoch": 1,
        "lease_fencing_token": 5,
        "resume_attempt": 1,
    }
    for overrides in (
        {"job_id": 0},
        {"request_id": ""},
        {"current_execution_epoch": 0},
        {"lease_fencing_token": 0},
    ):
        fields = dict(defaults)
        fields.update(overrides)
        env = agent_v2_pb2.Envelope(
            schema_version=2,
            job_resume_request=agent_v2_pb2.JobResumeRequest(**fields),
        )
        with pytest.raises(PoisonPayloadError):
            await dispatch_funnel_envelope_bytes(
                env.SerializeToString(),
                session_factory=async_db_factory,
                bus=bus,
            )

    consumer = V2LogFunnelConsumer(
        bus=bus,  # type: ignore[arg-type]
        session_factory=async_db_factory,
    )
    bad_env = agent_v2_pb2.Envelope(
        schema_version=2,
        job_resume_request=agent_v2_pb2.JobResumeRequest(
            request_id="   ",
            job_id=1,
            current_execution_epoch=1,
            lease_fencing_token=5,
        ),
    )
    poison_msg = _FakeJetStreamMsg(
        subject="stp.events.job.1.resume_request",
        data=bad_env.SerializeToString(),
    )
    await consumer._handle_message(poison_msg, bus)  # type: ignore[arg-type]
    assert poison_msg.termed is True
    assert poison_msg.acked is False
    assert poison_msg.naked is False
