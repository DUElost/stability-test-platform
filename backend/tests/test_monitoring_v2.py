"""V2-S4-U1 异步监控 API、EventHub 生产桥与机队 KV 有界读面测试（#4576 / #4572）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace
from typing import Any, Optional
import uuid

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.api.routes.auth import get_current_active_user_async
from backend.api.routes.delivery_v2 import router as delivery_v2_router
from backend.api.routes.monitoring_v2 import router as monitoring_v2_router
from backend.api.schemas.artifacts_v2 import V2InfraHealthOut
from backend.api.schemas.telemetry_v2 import DeviceTelemetryIn, V2HeartbeatRequest
import backend.core.nats_bus as nats_bus_mod
from backend.core.database import get_async_db, get_db, normalize_async_database_url
from backend.core.nats_bus import (
    KV_DEVICE_PRESENCE,
    KV_HOST_CAPABILITIES,
    KV_JOB_PROGRESS,
    NatsBusError,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import reset_v2_infra_settings_cache
from backend.models.delivery_v2 import V2DeliveryExport
from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.issue_fact import IssueOccurrence, IssueSignature
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunHost
from backend.realtime.event_hub import (
    ROOM_FLEET_DEVICES,
    reset_event_hub_for_tests,
)
from backend.services.errors import ServiceUnavailable
import backend.services.monitoring_v2 as monitoring_v2_mod
import backend.services.telemetry_kv as telemetry_kv_mod
from backend.services.monitoring_v2 import (
    JobProgressBridge,
    reset_job_progress_bridge_for_tests,
)
from backend.services.telemetry_kv import TelemetryEdgeCache, device_presence_key, host_presence_key


@pytest.fixture(autouse=True)
def _reset_monitoring_state():
    reset_v2_infra_settings_cache()
    reset_event_hub_for_tests()
    reset_job_progress_bridge_for_tests()
    nats_bus_mod.reset_nats_bus_for_tests()
    telemetry_kv_mod.reset_telemetry_edge_cache_for_tests()
    yield
    reset_v2_infra_settings_cache()
    reset_event_hub_for_tests()
    reset_job_progress_bridge_for_tests()
    nats_bus_mod.reset_nats_bus_for_tests()
    telemetry_kv_mod.reset_telemetry_edge_cache_for_tests()


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


class _FakeKvBus:
    """仅实现有界 KV 读取面的假总线：kv_keys 显式报错证明绝不整桶扫描。"""

    def __init__(self, kv: Optional[dict[str, dict[str, bytes]]] = None) -> None:
        self.is_connected = True
        self._kv = kv if kv is not None else {}

    async def kv_get(self, bucket: str, key: str) -> Optional[bytes]:
        return self._kv.get(bucket, {}).get(key)

    async def kv_put(self, bucket: str, key: str, value: bytes) -> int:
        self._kv.setdefault(bucket, {})[key] = value
        return 1

    async def kv_keys(self, bucket: str) -> list[str]:
        raise AssertionError("fleet live-telemetry must never scan the entire KV bucket")

    async def publish_core(self, subject: str, payload: bytes) -> None:
        return None


def _build_app(async_db_factory, *, role: str = "user") -> FastAPI:
    app = FastAPI()
    app.include_router(monitoring_v2_router)
    app.include_router(delivery_v2_router)

    async def _override_async_db():
        async with async_db_factory() as session:
            yield session

    def _dummy_sync_db():
        yield None

    app.dependency_overrides[get_async_db] = _override_async_db
    app.dependency_overrides[get_db] = _dummy_sync_db
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(
        id=7, username=f"qa_{role}", role=role, is_active=True
    )
    return app


async def _set_v2_env(monkeypatch, **overrides: str) -> None:
    keys = (
        "STP_V2_NATS_ENABLED",
        "STP_V2_OBJECT_STORE_ENABLED",
        "STP_V2_TELEMETRY_KV_ENABLED",
        "STP_V2_ADMISSION_ENABLED",
        "STP_V2_WS_ENABLED",
        "STP_V2_LOG_FUNNEL_ENABLED",
    )
    for key in keys:
        monkeypatch.setenv(key, overrides.get(key, "0"))
    reset_v2_infra_settings_cache()


async def _seed_plan_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    status: str = PlanRunStatus.RUNNING.value,
    run_context: Optional[dict[str, Any]] = None,
    terminal_effects_state: Optional[str] = None,
) -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        plan = Plan(name=f"mon-{uuid.uuid4().hex[:8]}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()
        run = PlanRun(
            plan_id=int(plan.id),
            status=status,
            run_type="MANUAL",
            chain_role="root",
            chain_index=0,
            plan_snapshot={"plan": {"name": "mon"}, "steps": []},
            run_context=run_context or {},
            terminal_effects_state=terminal_effects_state,
            started_at=now,
            total_job_count=0,
        )
        session.add(run)
        await session.commit()
        return int(plan.id), int(run.id)


async def _seed_job(
    factory: async_sessionmaker[AsyncSession],
    *,
    plan_id: int,
    plan_run_id: int,
    host_id: str,
    serial: str,
    job_status: str = JobStatus.RUNNING.value,
    platform: str = "MTK",
) -> int:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        host = await session.get(Host, host_id)
        if host is None:
            host = Host(
                id=host_id,
                hostname=host_id,
                status="ONLINE",
                ip_address="198.51.100.10",
                last_heartbeat=now,
            )
            session.add(host)
            await session.flush()
        device = Device(
            serial=serial,
            host_id=host_id,
            model="NX3",
            platform=platform,
            status="BUSY",
            adb_connected=True,
            adb_state="device",
            lease_generation=1,
            last_seen=now,
        )
        session.add(device)
        await session.flush()
        job = JobInstance(
            plan_run_id=plan_run_id,
            plan_id=plan_id,
            device_id=int(device.id),
            host_id=host_id,
            status=job_status,
            pipeline_def={"lifecycle": {"init": [], "patrol": [], "teardown": []}},
        )
        session.add(job)
        await session.commit()
        return int(job.id)


async def _seed_occurrence(
    factory: async_sessionmaker[AsyncSession],
    *,
    plan_run_id: int,
    root_plan_run_id: int,
    job_id: int,
    host_id: str,
    serial: str,
    issue_signature: str,
    event_subtype: str = "JE",
    risk_level: str = "A",
    platform: str = "MTK",
    build_version: str = "MLD-NX2-16-V150",
    occurrence_key: Optional[str] = None,
    is_representative: bool = False,
    upload_state: str = "NONE",
    zstd_verified: bool = False,
    upload_error: Optional[str] = None,
) -> str:
    now = datetime.now(timezone.utc)
    key = occurrence_key or f"occ-{uuid.uuid4().hex[:16]}"
    async with factory() as session:
        sig = (
            await session.execute(
                select(IssueSignature).where(
                    IssueSignature.platform == platform,
                    IssueSignature.event_type == event_subtype,
                    IssueSignature.normalized_key == issue_signature[:512],
                )
            )
        ).scalar_one_or_none()
        if sig is None:
            sig = IssueSignature(
                signature_raw=issue_signature,
                normalized_key=issue_signature[:512],
                platform=platform,
                event_type=event_subtype,
                issue_keys=[],
                first_seen_at=now,
                last_seen_at=now,
            )
            session.add(sig)
            await session.flush()
        issue_occ = IssueOccurrence(
            signature_id=int(sig.id),
            occurrence_key=key,
            serial=serial,
            build_version=build_version,
            risk_level=risk_level,
            observed_at=now,
            first_seen_source="local",
            first_seen_plan_run_id=plan_run_id,
        )
        session.add(issue_occ)
        await session.flush()
        session.add(
            V2LogOccurrence(
                occurrence_key=key,
                plan_run_id=plan_run_id,
                root_plan_run_id=root_plan_run_id,
                job_id=job_id,
                host_id=host_id,
                device_serial=serial,
                platform=platform,
                build_version=build_version,
                build_version_missing=False,
                issue_signature_id=int(sig.id),
                issue_occurrence_id=int(issue_occ.id),
                issue_signature=issue_signature,
                event_subtype=event_subtype,
                process_name="com.demo.app",
                risk_level=risk_level,
                event_dir_name="JE.1001",
                summary_excerpt="summary",
                occurred_at=now,
                collector_health="OK",
                execution_epoch=1,
                lease_fencing_token=1,
                stream_seq=1,
                is_representative=is_representative,
                upload_state=upload_state,
                upload_error=upload_error,
                zstd_verified=zstd_verified,
                upload_granted_at=now if upload_state in ("GRANTED", "VERIFIED") else None,
                upload_verified_at=now if upload_state == "VERIFIED" else None,
            )
        )
        await session.commit()
    return key


# ── 1. STP_V2_*=0：四个浏览器只读接口统一 200 + v2_enabled=false ───────────────


@pytest.mark.asyncio
async def test_monitoring_read_endpoints_disabled_return_200_with_flag_false(
    monkeypatch, async_db_factory,
):
    await _set_v2_env(monkeypatch)
    app = _build_app(async_db_factory, role="user")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for path in (
            "/api/v2/system/health",
            "/api/v2/fleet/live-telemetry",
            "/api/v2/plan-runs/1/live-state",
            "/api/v2/plan-runs/1/log-monitor",
        ):
            resp = await client.get(path)
            assert resp.status_code == 200, (path, resp.text)
            assert resp.json()["data"]["v2_enabled"] is False


# ── 2. system/health 服务端按角色脱敏 + 导出在途/僵死计数 ─────────────────────


@pytest.mark.asyncio
async def test_system_health_redacts_non_admin_and_reports_export_counts(
    monkeypatch, async_db_factory,
):
    await _set_v2_env(monkeypatch, STP_V2_WS_ENABLED="1", STP_V2_NATS_ENABLED="1")
    now = datetime.now(timezone.utc)

    async def _fake_infra_health():
        return V2InfraHealthOut(
            nats_enabled=True,
            nats_ready=True,
            object_store_enabled=True,
            object_store_ready=False,
            nats={
                "connected": True,
                "url": "nats://127.0.0.1:4222",
                "jetstream_ready": True,
                "streams": 3,
                "consumers": 2,
                "error": "raw-internal-nats-secret",
            },
            object_store={
                "ready": False,
                "endpoint": "127.0.0.1:9000",
                "public_endpoint": "s3.internal.example:9000",
                "buckets": ["stp-evidence"],
                "missing_buckets": ["stp-tools"],
                "error": "raw-internal-s3-secret",
            },
        )

    monkeypatch.setattr(monitoring_v2_mod, "collect_v2_infra_health", _fake_infra_health)

    async with async_db_factory() as session:
        common = dict(
            root_plan_run_id=1,
            manifest_sha256="a" * 64,
            target_folder_name="T",
            merge_strategy="create_new",
            vendor_path_prefix="/home/jxtinno",
        )
        session.add(V2DeliveryExport(
            export_id="exp_pending_1", package_id="pkg-pending",
            status="PENDING", attempt=0, created_at=now, updated_at=now, **common,
        ))
        session.add(V2DeliveryExport(
            export_id="exp_stale_1", package_id="pkg-stale",
            status="RUNNING", attempt=1, claim_expires_at=now - timedelta(seconds=10),
            created_at=now, updated_at=now, **common,
        ))
        session.add(V2DeliveryExport(
            export_id="exp_active_1", package_id="pkg-active",
            status="RUNNING", attempt=1, claim_expires_at=now + timedelta(minutes=10),
            exporter_host_id="storage-831", created_at=now, updated_at=now, **common,
        ))
        await session.commit()

    app_user = _build_app(async_db_factory, role="user")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_user), base_url="http://testserver"
    ) as client:
        r_user = await client.get("/api/v2/system/health")
    assert r_user.status_code == 200
    user_data = r_user.json()["data"]
    assert user_data["v2_enabled"] is True
    assert user_data["sanitized"] is True
    assert user_data["delivery_exports"] == {
        "in_flight": 3, "pending": 1, "running": 2, "stale": 1,
    }
    assert user_data["components"]["nats"]["enabled"] is True
    assert user_data["components"]["nats"]["running"] is True
    assert user_data["components"]["object_store"]["running"] is False
    assert user_data["components"]["job_progress_bridge"]["enabled"] is True
    serialized = json.dumps(user_data, ensure_ascii=False)
    for forbidden in (
        "nats://", "127.0.0.1", "s3.internal.example", "raw-internal",
        "public_endpoint", '"endpoint"', '"url"', '"error"',
    ):
        assert forbidden not in serialized, f"non-admin health leaked {forbidden!r}: {serialized}"

    app_admin = _build_app(async_db_factory, role="admin")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_admin), base_url="http://testserver"
    ) as client:
        r_admin = await client.get("/api/v2/system/health")
    assert r_admin.status_code == 200
    admin_data = r_admin.json()["data"]
    assert admin_data["sanitized"] is False
    assert admin_data["infrastructure"]["nats"]["url"] == "nats://127.0.0.1:4222"
    assert admin_data["infrastructure"]["object_store"]["public_endpoint"] == "s3.internal.example:9000"
    assert admin_data["delivery_exports"]["stale"] == 1


# ── 3. fleet/live-telemetry 有界过滤（空过滤/超 200 拒绝，绝不整桶扫描）─────────


@pytest.mark.asyncio
async def test_fleet_live_telemetry_requires_bounded_filter_and_reads_single_keys(
    monkeypatch, async_db_factory,
):
    await _set_v2_env(
        monkeypatch, STP_V2_NATS_ENABLED="1", STP_V2_TELEMETRY_KV_ENABLED="1",
    )
    app = _build_app(async_db_factory, role="user")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r_empty = await client.get("/api/v2/fleet/live-telemetry")
        assert r_empty.status_code in (400, 422)
        assert r_empty.json()["detail"]["code"] == "V2_FLEET_FILTER_REQUIRED"

        too_many_hosts = ",".join(f"h{i}" for i in range(200))
        r_over = await client.get(
            "/api/v2/fleet/live-telemetry",
            params={"host_ids": too_many_hosts, "serials": "s-extra"},
        )
        assert r_over.status_code in (400, 422)
        assert r_over.json()["detail"]["code"] == "V2_FLEET_FILTER_TOO_LARGE"

    snap = agent_v2_pb2.HostTelemetrySnapshot(
        host_id="host-1",
        agent_instance_id="inst-1",
        cpu_percent=12.5,
        memory_percent=33.0,
        hdd_free_gb=100,
        active_jobs=1,
        observed_at_unix_ms=1700000000000,
    )
    d = snap.devices.add()
    d.serial = "serial-1"
    d.host_id = "host-1"
    d.adb_state = "device"
    d.boot_completed = True
    d.product = "P"
    d.model = "M"
    d.build_version = "V1"
    d.platform = agent_v2_pb2.DEVICE_PLATFORM_MTK
    d.battery_level = 80
    d.temperature_c = 30.5
    d.data_free_mb = 2048
    d.usb_path = "1-1"
    d.observed_at_unix_ms = 1700000000000
    dev_proto = agent_v2_pb2.DeviceTelemetryDelta(
        serial="serial-2",
        host_id="host-9",
        adb_state="device",
        boot_completed=True,
        product="P2",
        model="M2",
        build_version="V2",
        platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
        battery_level=50,
        temperature_c=25.0,
        data_free_mb=1024,
        usb_path="2-1",
        observed_at_unix_ms=1700000000000,
    )
    fake_bus = _FakeKvBus(
        {
            KV_DEVICE_PRESENCE: {
                host_presence_key("host-1"): snap.SerializeToString(),
                device_presence_key("serial-2"): dev_proto.SerializeToString(),
            }
        }
    )
    monkeypatch.setattr(nats_bus_mod, "_nats_bus", fake_bus)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r_ok = await client.get(
            "/api/v2/fleet/live-telemetry",
            params={"host_ids": ["host-1", "host-missing"], "serials": ["serial-2", "serial-missing"]},
        )
    assert r_ok.status_code == 200, r_ok.text
    data = r_ok.json()["data"]
    assert data["v2_enabled"] is True
    assert data["kv_available"] is True
    assert data["degraded"] is False
    assert [h["host_id"] for h in data["hosts"]] == ["host-1"]
    assert data["hosts"][0]["devices"][0]["serial"] == "serial-1"
    assert [d["serial"] for d in data["devices"]] == ["serial-2"]
    assert data["devices"][0]["platform"] == "UNISOC"
    assert data["missing_host_ids"] == ["host-missing"]
    assert data["missing_serials"] == ["serial-missing"]


# ── 4. JobProgressBridge：跳过初始快照/DEL/PURGE + 节流 + LRU 缓存 ─────────────


class _FakeEntry:
    def __init__(
        self,
        key: str,
        value: Optional[bytes],
        *,
        operation: str = "PUT",
        revision: int = 1,
    ) -> None:
        self.key = key
        self.value = value
        self.operation = operation
        self.revision = revision


class _FakeWatcher:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._closed = False

    def __aiter__(self) -> "_FakeWatcher":
        return self

    async def __anext__(self) -> Any:
        if self._closed:
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is _STOP_WATCH:
            self._closed = True
            raise StopAsyncIteration
        return item

    async def stop(self) -> None:
        self._closed = True
        self._queue.put_nowait(_STOP_WATCH)

    async def push(self, item: Any) -> None:
        await self._queue.put(item)


_STOP_WATCH = object()


class _FakeWatchKV:
    def __init__(self, bus: "_FakeWatchBus") -> None:
        self._bus = bus

    async def watch(self, pattern: str) -> _FakeWatcher:
        assert pattern == "job.*"
        watcher = _FakeWatcher()
        self._bus.watchers.append(watcher)
        return watcher


class _FakeWatchBus:
    def __init__(self) -> None:
        self.is_connected = True
        self.watchers: list[_FakeWatcher] = []
        self._kv = _FakeWatchKV(self)

    async def get_kv(self, bucket: str) -> _FakeWatchKV:
        assert bucket == KV_JOB_PROGRESS
        return self._kv


class _CountingSessionFactory:
    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = factory
        self.opens = 0

    def __call__(self):
        self.opens += 1
        return self._factory()


def _progress_bytes(
    job_id: int,
    *,
    stage: int,
    step_id: str,
    outcome: int,
    message: str = "",
    serial: str = "SER-1",
    epoch: int = 1,
    lease: int = 1,
    emitted_ms: int = 1700000000000,
) -> bytes:
    ev = agent_v2_pb2.StageProgressEvent(
        job_id=job_id,
        device_serial=serial,
        execution_epoch=epoch,
        lease_fencing_token=lease,
        stage=stage,
        step_id=step_id,
        outcome=outcome,
        message=message,
        emitted_at_unix_ms=emitted_ms,
    )
    return ev.SerializeToString()


@pytest.mark.asyncio
async def test_job_progress_bridge_skips_initial_snapshot_and_del_purge(
    monkeypatch, async_db_factory,
):
    plan_id, run_id = await _seed_plan_run(async_db_factory)
    job_id = await _seed_job(
        async_db_factory, plan_id=plan_id, plan_run_id=run_id, host_id="h-bridge", serial="SER-B",
    )
    published: list[tuple[str, str, dict[str, Any]]] = []

    async def _record(room: str, event_type: str, payload: dict[str, Any]):
        published.append((room, event_type, dict(payload)))
        return None

    monkeypatch.setattr(monitoring_v2_mod, "is_ws_v2_enabled", lambda: True)
    monkeypatch.setattr(monitoring_v2_mod, "publish_ui_event", _record)

    bus = _FakeWatchBus()
    bridge = JobProgressBridge(bus=bus, session_factory=async_db_factory)
    await bridge.start()
    try:
        deadline = asyncio.get_running_loop().time() + 3.0
        while not bus.watchers:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        watcher = bus.watchers[0]
        # 初始快照（哨兵 None 之前）与 DELETE/PURGE 均必须跳过
        await watcher.push(_FakeEntry(
            f"job.{job_id}",
            _progress_bytes(job_id, stage=agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                            step_id="s0", outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING),
            operation="PUT",
        ))
        await watcher.push(_FakeEntry(f"job.{job_id}", None, operation="DEL"))
        await watcher.push(None)
        await bridge.wait_ready(timeout=2.0)
        await asyncio.sleep(0.05)
        assert published == []

        # 哨兵后的实时 PUT 必须立即产出 v2.job.stage_progress 至 plan_run:{id}
        await watcher.push(_FakeEntry(
            f"job.{job_id}",
            _progress_bytes(
                job_id,
                stage=agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
                step_id="s1",
                outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING,
                message="patrol",
            ),
        ))
        deadline = asyncio.get_running_loop().time() + 2.0
        while len(published) < 1:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        room, event_type, payload = published[0]
        assert room == f"plan_run:{run_id}"
        assert event_type == "v2.job.stage_progress"
        assert payload["job_id"] == job_id
        assert payload["stage"] == "WORKFLOW_STAGE_LOOP_4A_MONITOR"
        assert payload["stage_key"] == "LOOP"
        assert payload["track"] == "4A"
        assert payload["step_id"] == "s1"

        # 实时 DEL/PURGE 不得发布
        await watcher.push(_FakeEntry(f"job.{job_id}", None, operation="DEL"))
        await watcher.push(_FakeEntry(f"job.{job_id}", None, operation="PURGE"))
        await asyncio.sleep(0.05)
        assert len(published) == 1
    finally:
        await bridge.stop()


@pytest.mark.asyncio
async def test_job_progress_bridge_throttles_per_job_and_caches_plan_run_lru(
    monkeypatch, async_db_factory,
):
    plan_id, run_id = await _seed_plan_run(async_db_factory)
    job_ids = []
    for idx in range(3):
        job_ids.append(
            await _seed_job(
                async_db_factory,
                plan_id=plan_id,
                plan_run_id=run_id,
                host_id=f"h-thr-{idx}",
                serial=f"SER-THR-{idx}",
            )
        )
    published: list[tuple[str, str, dict[str, Any]]] = []

    async def _record(room: str, event_type: str, payload: dict[str, Any]):
        published.append((room, event_type, dict(payload)))
        return None

    monkeypatch.setattr(monitoring_v2_mod, "is_ws_v2_enabled", lambda: True)
    monkeypatch.setattr(monitoring_v2_mod, "publish_ui_event", _record)
    clock = [10.0]
    counting_factory = _CountingSessionFactory(async_db_factory)
    bridge = JobProgressBridge(
        session_factory=counting_factory,
        cache_size=2,
        throttle_seconds=0.5,
        clock=lambda: clock[0],
    )
    job0, job1, job2 = job_ids

    def entry(job_id: int, stage: int, step: str, outcome: int) -> _FakeEntry:
        return _FakeEntry(
            f"job.{job_id}",
            _progress_bytes(job_id, stage=stage, step_id=step, outcome=outcome),
        )

    # 初始快照与 DEL/PURGE 直接跳过
    assert await bridge.handle_watch_entry(entry(job0, agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                                                  "s0", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
                                           initial_sync_done=False) is False
    assert await bridge.handle_watch_entry(
        _FakeEntry(f"job.{job0}", None, operation="PURGE"), initial_sync_done=True) is False
    # 无有效 stage 的畸形/未知枚举 Protobuf 必须拒绝发射（不得广播 UNSPECIFIED）
    assert await bridge.handle_watch_entry(
        entry(job0, 0, "bad-stage", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
        initial_sync_done=True,
    ) is False
    assert await bridge.handle_watch_entry(
        entry(job0, 999, "bad-enum", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
        initial_sync_done=True,
    ) is False
    assert published == []

    # 阶段/步骤变化立即发，同阶段 <500ms 节流，>=500ms 放行
    assert await bridge.handle_watch_entry(entry(job0, agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                                                  "s1", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
                                           initial_sync_done=True) is True
    clock[0] = 10.1
    assert await bridge.handle_watch_entry(entry(job0, agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                                                  "s1", agent_v2_pb2.STAGE_OUTCOME_SUCCEEDED),
                                           initial_sync_done=True) is False
    clock[0] = 10.2
    assert await bridge.handle_watch_entry(entry(job0, agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
                                                  "s2", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
                                           initial_sync_done=True) is True
    clock[0] = 10.3
    assert await bridge.handle_watch_entry(entry(job0, agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
                                                  "s2", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
                                           initial_sync_done=True) is False
    clock[0] = 10.8
    assert await bridge.handle_watch_entry(entry(job0, agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
                                                  "s2", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
                                           initial_sync_done=True) is True
    assert len(published) == 3
    assert all(item[0] == f"plan_run:{run_id}" for item in published)
    assert counting_factory.opens == 1  # 同 job 只按需单行查库一次

    # LRU 有界（cache_size=2）：job1/job2 入缓存后挤掉 job0，再查 job0 重新单行查库
    assert await bridge.handle_watch_entry(entry(job1, agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                                                  "s1", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
                                           initial_sync_done=True) is True
    assert await bridge.handle_watch_entry(entry(job2, agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                                                  "s1", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
                                           initial_sync_done=True) is True
    assert bridge.cache_size == 2
    assert counting_factory.opens == 3
    clock[0] = 12.0
    assert await bridge.handle_watch_entry(entry(job0, agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                                                  "s1", agent_v2_pb2.STAGE_OUTCOME_RUNNING),
                                           initial_sync_done=True) is True
    assert counting_factory.opens == 4
    assert bridge.cache_size == 2

    # WS 关闭时不得递增 published_count、不得查库，也不得回报已发布
    monkeypatch.setattr(monitoring_v2_mod, "is_ws_v2_enabled", lambda: False)
    bridge_no_ws = JobProgressBridge(session_factory=counting_factory)
    before_events = len(published)
    assert await bridge_no_ws.handle_watch_entry(
        entry(job0, agent_v2_pb2.WORKFLOW_STAGE_FLASH, "s-no-ws",
              agent_v2_pb2.STAGE_OUTCOME_RUNNING),
        initial_sync_done=True,
    ) is False
    assert bridge_no_ws.published_count == 0
    assert counting_factory.opens == 4
    assert len(published) == before_events


# ── 5. live-state 与 log-monitor 聚合 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_plan_run_live_state_and_log_monitor_aggregate_kv_db_and_host_blind(
    monkeypatch, async_db_factory,
):
    plan_id, run_id = await _seed_plan_run(
        async_db_factory,
        run_context={"execution_engine": "v2", "nested": True},
        status=PlanRunStatus.RUNNING.value,
    )
    job1 = await _seed_job(
        async_db_factory, plan_id=plan_id, plan_run_id=run_id,
        host_id="host-ok", serial="SER-OK",
    )
    job2 = await _seed_job(
        async_db_factory, plan_id=plan_id, plan_run_id=run_id,
        host_id="host-blind", serial="SER-BLIND", platform="UNISOC",
    )
    async with async_db_factory() as session:
        session.add(Host(
            id="host-nostate", hostname="host-nostate", status="ONLINE",
            ip_address="198.51.100.11",
        ))
        await session.flush()
        session.add(PlanRunHost(plan_run_id=run_id, host_id="host-nostate", status="ADMITTED"))
        t_launch = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
        session.add(V2JobStreamState(
            job_id=job1, plan_run_id=run_id, root_plan_run_id=run_id,
            host_id="host-ok", device_serial="SER-OK", platform="MTK",
            execution_epoch=1, lease_fencing_token=1,
            has_launch_receipt=True, specialty_key="monkey", active_pid=4321,
            launch_segment_id="seg-1", launch_verified=True, launched_at=t_launch,
            collector_health_status="OK", health_alert_active=False,
            max_received_seq=2, received_occurrence_count=2,
            log_stream_final_seq=2, log_occurrence_count=2, log_stream_complete=True,
        ))
        session.add(V2JobStreamState(
            job_id=job2, plan_run_id=run_id, root_plan_run_id=run_id,
            host_id="host-blind", device_serial="SER-BLIND", platform="UNISOC",
            execution_epoch=1, lease_fencing_token=1,
            collector_health_status="PERMISSION_DENIED", health_alert_active=True,
            collector_health_detail="logcat permission denied",
        ))
        await session.commit()

    kv = {
        KV_JOB_PROGRESS: {
            f"job.{job1}": _progress_bytes(
                job1,
                stage=agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
                step_id="step-watch",
                outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING,
                message="patrol ok",
                serial="SER-OK",
            ),
            f"job.{job2}": _progress_bytes(
                job2,
                stage=agent_v2_pb2.WORKFLOW_STAGE_PRE_TEST,
                step_id="prep",
                outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING,
                serial="SER-BLIND",
            ),
        }
    }
    fake_bus = _FakeKvBus(kv)
    monkeypatch.setattr(nats_bus_mod, "_nats_bus", fake_bus)
    await _set_v2_env(
        monkeypatch, STP_V2_NATS_ENABLED="1", STP_V2_WS_ENABLED="1",
    )

    await _seed_occurrence(
        async_db_factory, plan_run_id=run_id, root_plan_run_id=run_id, job_id=job1,
        host_id="host-ok", serial="SER-OK",
        issue_signature="mtk|JE|com.demo|sig-a", risk_level="B",
        occurrence_key="occ-a-1", is_representative=True, upload_state="VERIFIED",
        zstd_verified=True,
    )
    await _seed_occurrence(
        async_db_factory, plan_run_id=run_id, root_plan_run_id=run_id, job_id=job1,
        host_id="host-ok", serial="SER-OK-2",
        issue_signature="mtk|JE|com.demo|sig-a", risk_level="S",
        occurrence_key="occ-a-2",
    )
    await _seed_occurrence(
        async_db_factory, plan_run_id=run_id, root_plan_run_id=run_id, job_id=job2,
        host_id="host-blind", serial="SER-BLIND", platform="UNISOC",
        build_version="P532AA-V56",
        issue_signature="unisoc|ANR|com.demo|sig-b", event_subtype="ANR",
        risk_level="A", occurrence_key="occ-b-1", is_representative=True,
        upload_state="FAILED", upload_error="upload timeout",
    )

    app = _build_app(async_db_factory, role="user")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r_live = await client.get(f"/api/v2/plan-runs/{run_id}/live-state")
        r_log = await client.get(f"/api/v2/plan-runs/{run_id}/log-monitor")

    assert r_live.status_code == 200, r_live.text
    live = r_live.json()["data"]
    assert live["v2_enabled"] is True
    assert live["execution_engine"] == "v2"
    assert live["kv_available"] is True
    assert len(live["jobs"]) == 2
    job_by_id = {j["job_id"]: j for j in live["jobs"]}
    j1 = job_by_id[job1]
    assert [s["stage"] for s in j1["six_stage_progress"]] == [
        "FLASH", "PRE_TEST", "TEST_LAUNCH", "LOOP", "POST_TEST", "FINALIZATION",
    ]
    assert j1["current_stage"]["proto_stage"] == "WORKFLOW_STAGE_LOOP_4A_MONITOR"
    assert j1["current_stage"]["stage"] == "LOOP"
    assert j1["current_stage"]["track"] == "4A"
    assert j1["current_stage"]["step_id"] == "step-watch"
    assert j1["current_stage"]["outcome"] == "RUNNING"
    assert j1["launch_receipt"]["present"] is True
    assert j1["launch_receipt"]["verified"] is True
    assert j1["launch_receipt"]["specialty_key"] == "monkey"
    assert j1["effective_timing_start"].startswith("2026-12-21T10:00:00")
    assert j1["collector_health"]["blind"] is False
    j2 = job_by_id[job2]
    assert j2["current_stage"]["stage"] == "PRE_TEST"
    assert j2["collector_health"]["blind"] is True
    assert live["blind_job_count"] == 1
    assert live["launch_receipt_count"] == 1
    assert live["collector_health_blind"] is True
    assert set(live["stages"]) == {
        "FLASH", "PRE_TEST", "TEST_LAUNCH", "LOOP", "POST_TEST", "FINALIZATION",
    }

    assert r_log.status_code == 200, r_log.text
    log = r_log.json()["data"]
    assert log["v2_enabled"] is True
    assert log["execution_engine"] == "v2"
    alerts = {a["host_id"]: a for a in log["host_alerts"]}
    assert alerts["host-blind"]["blind"] is True
    assert "collector_alert_active" in alerts["host-blind"]["reasons"]
    assert alerts["host-nostate"]["blind"] is True
    assert "no_stream_state" in alerts["host-nostate"]["reasons"]
    assert alerts["host-ok"]["blind"] is False
    assert log["blind_host_count"] == 2
    groups = {
        (g["platform"], g["build_version"], g["issue_signature_id"]): g
        for g in log["issue_groups"]
    }
    assert len(groups) == 2
    mtk = next(g for g in log["issue_groups"] if g["platform"] == "mtk")
    assert mtk["count"] == 2
    assert mtk["device_count"] == 2
    assert mtk["risk_level"] == "S"
    assert mtk["representative"]["upload_state"] == "VERIFIED"
    assert mtk["representative"]["zstd_verified"] is True
    assert mtk["representative"]["occurrence_key"] == "occ-a-1"
    unisoc = next(g for g in log["issue_groups"] if g["platform"] == "unisoc")
    assert unisoc["count"] == 1
    assert unisoc["representative"]["upload_state"] == "FAILED"
    assert unisoc["representative"]["upload_error"] == "upload timeout"
    assert log["occurrence_count"] == 3
    assert log["device_count"] == 3
    assert log["risk_counts"]["S"] == 1
    assert log["risk_counts"]["A"] == 1
    assert log["risk_counts"]["B"] == 1
    assert log["representative_upload_counts"]["VERIFIED"] == 1
    assert log["representative_upload_counts"]["FAILED"] == 1


# ── 6. telemetry_kv 边沿事件转发 + EventHub 房间/主题契约 ──────────────────────


@pytest.mark.asyncio
async def test_telemetry_kv_emits_fleet_edge_events_when_ws_v2_enabled(
    monkeypatch, async_db_factory,
):
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def _record(room: str, event_type: str, payload: dict[str, Any]):
        events.append((room, event_type, dict(payload)))
        return None

    monkeypatch.setattr(telemetry_kv_mod, "is_ws_v2_enabled", lambda: True)
    monkeypatch.setattr(telemetry_kv_mod, "publish_ui_event", _record)
    bus = _FakeKvBus({KV_DEVICE_PRESENCE: {}, KV_HOST_CAPABILITIES: {}})
    cache = TelemetryEdgeCache()
    req = V2HeartbeatRequest(
        host_id="host-edge",
        host_ip="198.51.100.55",
        devices=[
            DeviceTelemetryIn(
                serial="SER-EDGE", adb_state="device", adb_connected=True,
                platform="MTK", boot_completed=True,
            )
        ],
    )
    out = await telemetry_kv_mod.ingest_host_telemetry_v2(
        req, bus=bus, session_factory=async_db_factory, cache=cache,
    )
    assert out.edges_detected
    host_events = [e for e in events if e[1] == "v2.host.telemetry_edge"]
    assert len(host_events) == 1
    room, _etype, payload = host_events[0]
    assert room == ROOM_FLEET_DEVICES
    assert payload["host_id"] == "host-edge"
    assert payload["online_device_count"] == 1
    assert len(payload["edges"]) >= 1

    # 模拟 KV TTL 过期：删除 device_presence 键后驱动离线边沿
    bus._kv[KV_DEVICE_PRESENCE].pop(device_presence_key("SER-EDGE"), None)
    flipped = await telemetry_kv_mod.mark_device_offline_on_kv_expiry(
        "SER-EDGE",
        session_factory=async_db_factory,
        bus=bus,
        cache=cache,
    )
    assert flipped is True
    offline_events = [e for e in events if e[1] == "v2.device.offline_edge"]
    assert len(offline_events) == 1
    assert offline_events[0][0] == ROOM_FLEET_DEVICES
    assert offline_events[0][2]["serial"] == "SER-EDGE"
    assert offline_events[0][2]["host_id"] == "host-edge"


@pytest.mark.asyncio
async def test_job_progress_bridge_live_nats_kv_skips_initial_snapshot_and_del(
    monkeypatch, async_db_factory,
):
    """可选实连 NATS JetStream（STP_TEST_NATS_URL）：真实 KV watch 初始快照与 DEL 不触发事件。"""
    live_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if not live_url:
        pytest.skip("STP_TEST_NATS_URL not set — skipping live NATS JobProgressBridge test")

    from nats.js.api import KeyValueConfig, StorageType

    from backend.core.nats_bus import NatsBus, NatsSettings

    plan_id, run_id = await _seed_plan_run(async_db_factory)
    job_id = await _seed_job(
        async_db_factory, plan_id=plan_id, plan_run_id=run_id,
        host_id="h-live", serial="SER-LIVE",
    )
    bucket = f"test_job_progress_{uuid.uuid4().hex[:8]}"
    bus = NatsBus(NatsSettings(stp_v2_nats_enabled=True, stp_v2_nats_url=live_url))
    await bus.connect(ensure_topology=False)
    await bus.jetstream.create_key_value(
        KeyValueConfig(bucket=bucket, history=2, storage=StorageType.FILE)
    )
    try:
        # 桥启动前先写入一条初始快照：watch 会重放并发送 None 哨兵，桥必须跳过
        await bus.kv_put(
            bucket,
            f"job.{job_id}",
            _progress_bytes(
                job_id, stage=agent_v2_pb2.WORKFLOW_STAGE_FLASH,
                step_id="initial", outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING,
            ),
        )
        published: list[tuple[str, str, dict[str, Any]]] = []

        async def _record(room: str, event_type: str, payload: dict[str, Any]):
            published.append((room, event_type, dict(payload)))
            return None

        monkeypatch.setattr(monitoring_v2_mod, "is_ws_v2_enabled", lambda: True)
        monkeypatch.setattr(monitoring_v2_mod, "publish_ui_event", _record)
        bridge = JobProgressBridge(
            bus=bus, session_factory=async_db_factory, progress_bucket=bucket,
        )
        await bridge.start()
        try:
            await bridge.wait_ready(timeout=5.0)
            await asyncio.sleep(0.2)
            assert published == [], "初始快照被误当成实时事件发布"

            # 实时 PUT 必须产出事件
            await bus.kv_put(
                bucket,
                f"job.{job_id}",
                _progress_bytes(
                    job_id, stage=agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR,
                    step_id="live-1", outcome=agent_v2_pb2.STAGE_OUTCOME_RUNNING,
                ),
            )
            deadline = asyncio.get_running_loop().time() + 5.0
            while len(published) < 1:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.02)
            assert published[0][0] == f"plan_run:{run_id}"
            assert published[0][1] == "v2.job.stage_progress"
            assert published[0][2]["step_id"] == "live-1"

            # 实时 DEL 必须跳过（仅首条实时 PUT 产生 1 条事件）
            await bus.kv_delete(bucket, f"job.{job_id}")
            await asyncio.sleep(0.3)
            assert len(published) == 1
        finally:
            await bridge.stop()
    finally:
        try:
            await bus.jetstream.delete_key_value(bucket)
        except Exception:
            pass
        await bus.close()


# ── 7. fleet/live-telemetry 部分开关/NATS 异常统一 200 降级且零原文泄漏 ──────────


@pytest.mark.asyncio
async def test_fleet_live_telemetry_partial_switches_and_nats_errors_degrade_200_no_leak(
    monkeypatch, async_db_factory,
):
    app = _build_app(async_db_factory, role="user")

    async def _get(params: dict[str, str]):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return await client.get("/api/v2/fleet/live-telemetry", params=params)

    # 1) 部分开关开启（WS=1）但 TelemetryKV/NATS 关闭 → HTTP 200 + kv_available=false
    await _set_v2_env(monkeypatch, STP_V2_WS_ENABLED="1")
    r_tkv = await _get({"host_ids": "host-1"})
    assert r_tkv.status_code == 200, r_tkv.text
    data_tkv = r_tkv.json()["data"]
    assert data_tkv["v2_enabled"] is True
    assert data_tkv["kv_available"] is False
    assert data_tkv["degraded"] is True
    assert data_tkv["degraded_code"] == "V2_TELEMETRY_KV_DISABLED"
    assert data_tkv["hosts"] == [] and data_tkv["devices"] == []

    # 2) TelemetryKV 开启但 NATS 关闭 → HTTP 200 + kv_available=false
    await _set_v2_env(
        monkeypatch, STP_V2_WS_ENABLED="1", STP_V2_TELEMETRY_KV_ENABLED="1",
    )
    r_nats_off = await _get({"host_ids": "host-1"})
    assert r_nats_off.status_code == 200, r_nats_off.text
    assert r_nats_off.json()["data"]["kv_available"] is False
    assert r_nats_off.json()["data"]["degraded_code"] == "V2_NATS_DISABLED"

    # 3) NATS 开启但瞬时未就绪 → HTTP 200 + kv_available=false（不返 503）
    await _set_v2_env(
        monkeypatch,
        STP_V2_WS_ENABLED="1",
        STP_V2_NATS_ENABLED="1",
        STP_V2_TELEMETRY_KV_ENABLED="1",
    )
    nats_bus_mod.reset_nats_bus_for_tests()
    r_not_ready = await _get({"host_ids": "host-1"})
    assert r_not_ready.status_code == 200, r_not_ready.text
    data_nr = r_not_ready.json()["data"]
    assert data_nr["kv_available"] is False
    assert data_nr["degraded_code"] == "V2_NATS_NOT_READY"

    # 4) 查询过程注入含敏感内网地址的 NatsBusError / ServiceUnavailable →
    #    HTTP 200 + kv_available=false + 响应体零异常原文泄漏
    sensitive = "10.20.30.40:4222 token=very-secret-credential"
    for exc_factory in (
        lambda: NatsBusError(f"failed to connect nats://{sensitive}"),
        lambda: ServiceUnavailable({
            "code": "V2_NATS_UNAVAILABLE",
            "message": f"NatsBusError at {sensitive}",
        }),
    ):
        class _RaisingBus:
            is_connected = True

            async def kv_get(self, bucket: str, key: str, _factory=exc_factory):
                raise _factory()

        monkeypatch.setattr(nats_bus_mod, "_nats_bus", _RaisingBus())
        r_err = await _get({"host_ids": "host-1"})
        assert r_err.status_code == 200, r_err.text
        data_err = r_err.json()["data"]
        assert data_err["kv_available"] is False
        assert data_err["degraded"] is True
        assert data_err["degraded_code"] == "V2_KV_UNAVAILABLE"
        assert data_err["hosts"] == [] and data_err["devices"] == []
        body_text = json.dumps(data_err, ensure_ascii=False)
        for forbidden in (
            "10.20.30.40", "very-secret-credential", "NatsBusError",
            "failed to connect", "nats://", "V2_NATS_UNAVAILABLE",
        ):
            assert forbidden not in body_text, (
                f"degraded fleet response leaked {forbidden!r}: {body_text}"
            )


# ── 8. 纯 V1 Run 的 live-state / log-monitor 不误报盲态 ─────────────────────────


@pytest.mark.asyncio
async def test_pure_v1_run_live_state_and_log_monitor_do_not_mark_blind(
    monkeypatch, async_db_factory,
):
    plan_id, run_id = await _seed_plan_run(
        async_db_factory,
        status=PlanRunStatus.SUCCESS.value,
        run_context={"execution_engine": "v1"},
        terminal_effects_state="done",
    )
    await _seed_job(
        async_db_factory,
        plan_id=plan_id,
        plan_run_id=run_id,
        host_id="host-v1",
        serial="SER-V1",
        job_status=JobStatus.COMPLETED.value,
    )
    await _set_v2_env(monkeypatch, STP_V2_WS_ENABLED="1")
    app = _build_app(async_db_factory, role="user")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r_live = await client.get(f"/api/v2/plan-runs/{run_id}/live-state")
        r_log = await client.get(f"/api/v2/plan-runs/{run_id}/log-monitor")
    assert r_live.status_code == 200, r_live.text
    live = r_live.json()["data"]
    assert live["execution_engine"] == "v1"
    assert live["blind_job_count"] == 0
    assert live["collector_health_blind"] is False
    assert len(live["jobs"]) == 1
    assert live["jobs"][0]["collector_health"]["blind"] is False

    assert r_log.status_code == 200, r_log.text
    log = r_log.json()["data"]
    assert log["execution_engine"] == "v1"
    assert log["blind_host_count"] == 0
    assert len(log["host_alerts"]) == 1
    alert = log["host_alerts"][0]
    assert alert["blind"] is False
    assert alert["reasons"] == []
    assert alert["state"] == "HEALTHY"



# ── 9. live-state custom_4c 合并规则（#4767 v1.2 §2.3 / #4769 U2）─────────────────


def _c4c_vector(job_id: int, *, epoch: int = 1, updated: int = 1767225600000, ticks: int = 3, message: str = "ok") -> dict[str, Any]:
    return {
        "job_id": job_id,
        "execution_epoch": epoch,
        "updated_at_unix_ms": updated,
        "ticks": ticks,
        "errors": 0,
        "upload_ok": 2,
        "upload_errors": 0,
        "steps": {
            "s4c-freeze": {
                "step_key": "s4c-freeze_4cc7f758",
                "action_name": "custom_freeze_recovery",
                "action_version": "1.0.0",
                "ticks": ticks,
                "errors": 0,
                "last_outcome": "SUCCEEDED",
                "last_message": message,
                "last_tick_unix_ms": updated,
                "last_metrics": {"recovery_count": 1},
            }
        },
        "events": [
            {
                "ts_unix_ms": 1767225590000,
                "step_id": "s4c-freeze",
                "event": "systemui_restarted",
                "detail": "1760->4032",
            }
        ],
    }


class _Custom4CKvBus(_FakeKvBus):
    def __init__(self, kv=None, *, raise_on_keys: set[str] | None = None) -> None:
        super().__init__(kv=kv)
        self.raise_on_keys = set(raise_on_keys or ())
        self.requested_keys: list[str] = []

    async def kv_get(self, bucket: str, key: str) -> Optional[bytes]:
        self.requested_keys.append(key)
        if key in self.raise_on_keys:
            raise RuntimeError("simulated NATS KV outage for job4c")
        return await super().kv_get(bucket, key)


@pytest.mark.asyncio
async def test_live_state_custom_4c_merge_kv_pg_epoch_terminal_and_kv_errors(
    monkeypatch, async_db_factory,
):
    plan_id, run_id = await _seed_plan_run(
        async_db_factory,
        run_context={"execution_engine": "v2"},
        status=PlanRunStatus.RUNNING.value,
    )

    async def _mk_job(tag: str, *, job_status: str = JobStatus.RUNNING.value):
        jid = await _seed_job(
            async_db_factory, plan_id=plan_id, plan_run_id=run_id,
            host_id=f"host-{tag}", serial=f"SER-{tag}",
            job_status=job_status,
        )
        return jid

    j_kv_newer = await _mk_job("kv-newer")
    j_pg_newer = await _mk_job("pg-newer")
    j_terminal = await _mk_job("terminal", job_status=JobStatus.COMPLETED.value)
    j_cross_epoch = await _mk_job("cross-epoch")
    j_kv_err = await _mk_job("kv-err")
    j_bad_json = await _mk_job("bad-json")
    j_no_4c = await _mk_job("no-4c")

    pg_payloads = {
        j_kv_newer: _c4c_vector(j_kv_newer, updated=1767225600000, ticks=1, message="pg-old"),
        j_pg_newer: _c4c_vector(j_pg_newer, updated=1767225609000, ticks=7, message="pg-newer"),
        j_terminal: _c4c_vector(j_terminal, updated=1767225600000, ticks=4, message="pg-terminal"),
        j_cross_epoch: _c4c_vector(j_cross_epoch, epoch=2, updated=1767225603000, ticks=6, message="pg-epoch2"),
        j_kv_err: _c4c_vector(j_kv_err, updated=1767225601000, ticks=3, message="pg-fallback"),
        j_bad_json: _c4c_vector(j_bad_json, updated=1767225601000, ticks=8, message="pg-badjson"),
        j_no_4c: None,
    }

    async with async_db_factory() as session:
        for jid, pg_sum in pg_payloads.items():
            row = V2JobStreamState(
                job_id=jid, plan_run_id=run_id, root_plan_run_id=run_id,
                host_id=f"h-{jid}", device_serial=f"s-{jid}", platform="MTK",
                execution_epoch=2 if jid == j_cross_epoch else 1,
                lease_fencing_token=1,
                collector_health_status="OK", health_alert_active=False,
                metrics_json={"custom_4c": pg_sum} if pg_sum is not None else {},
                terminal_status="COMPLETED" if jid == j_terminal else None,
            )
            session.add(row)
        await session.commit()

    kv4c: dict[str, bytes] = {
        f"job4c.{j_kv_newer}": json.dumps(
            _c4c_vector(j_kv_newer, updated=1767225608000, ticks=5, message="kv-newer")
        ).encode("utf-8"),
        f"job4c.{j_pg_newer}": json.dumps(
            _c4c_vector(j_pg_newer, updated=1767225602000, ticks=2, message="kv-older")
        ).encode("utf-8"),
        f"job4c.{j_terminal}": json.dumps(
            _c4c_vector(j_terminal, updated=1767225699999, ticks=99, message="kv-should-not-win")
        ).encode("utf-8"),
        f"job4c.{j_cross_epoch}": json.dumps(
            _c4c_vector(j_cross_epoch, epoch=1, updated=1767225699999, ticks=88, message="kv-old-epoch")
        ).encode("utf-8"),
        f"job4c.{j_bad_json}": b"{this-is-not-valid-json",
    }

    fake_bus = _Custom4CKvBus(
        kv={KV_JOB_PROGRESS: kv4c},
        raise_on_keys={f"job4c.{j_kv_err}"},
    )
    monkeypatch.setattr(nats_bus_mod, "_nats_bus", fake_bus)
    await _set_v2_env(monkeypatch, STP_V2_NATS_ENABLED="1", STP_V2_WS_ENABLED="1")

    app = _build_app(async_db_factory, role="user")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.get(f"/api/v2/plan-runs/{run_id}/live-state")
    assert resp.status_code == 200, resp.text

    jobs = {j["job_id"]: j for j in resp.json()["data"]["jobs"]}

    got_kv = jobs[j_kv_newer]["custom_4c"]
    assert got_kv is not None
    assert got_kv["ticks"] == 5
    assert got_kv["updated_at_unix_ms"] == 1767225608000
    assert got_kv["steps"]["s4c-freeze"]["last_message"] == "kv-newer"
    # 共享向量逐字段解析（强类型 schema 校验）
    assert set(got_kv.keys()) == {
        "job_id", "execution_epoch", "updated_at_unix_ms", "ticks", "errors",
        "upload_ok", "upload_errors", "steps", "events",
    }
    step_sum = got_kv["steps"]["s4c-freeze"]
    assert step_sum["step_key"] == "s4c-freeze_4cc7f758"
    assert step_sum["action_name"] == "custom_freeze_recovery"
    assert step_sum["action_version"] == "1.0.0"
    assert step_sum["last_metrics"] == {"recovery_count": 1}
    assert got_kv["events"] == [{
        "ts_unix_ms": 1767225590000,
        "step_id": "s4c-freeze",
        "event": "systemui_restarted",
        "detail": "1760->4032",
    }]

    assert jobs[j_pg_newer]["custom_4c"]["ticks"] == 7
    assert jobs[j_terminal]["custom_4c"]["ticks"] == 4
    assert jobs[j_terminal]["custom_4c"]["steps"]["s4c-freeze"]["last_message"] == "pg-terminal"
    assert f"job4c.{j_terminal}" not in fake_bus.requested_keys

    assert jobs[j_cross_epoch]["custom_4c"]["execution_epoch"] == 2
    assert jobs[j_cross_epoch]["custom_4c"]["ticks"] == 6

    assert jobs[j_kv_err]["custom_4c"]["ticks"] == 3
    assert jobs[j_kv_err]["custom_4c"]["steps"]["s4c-freeze"]["last_message"] == "pg-fallback"
    assert jobs[j_bad_json]["custom_4c"]["ticks"] == 8
    assert jobs[j_no_4c]["custom_4c"] is None

    # KV 整桶抛错降级（bus 存在但所有 kv_get 均抛异常）同样返回 200 + PG 兜底
    class _AllKvFailBus(_Custom4CKvBus):
        async def kv_get(self, bucket: str, key: str):
            raise RuntimeError("all kv unavailable")

    monkeypatch.setattr(nats_bus_mod, "_nats_bus", _AllKvFailBus())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        r2 = await client.get(f"/api/v2/plan-runs/{run_id}/live-state")
    assert r2.status_code == 200, r2.text
    j2 = {j["job_id"]: j for j in r2.json()["data"]["jobs"]}
    assert j2[j_kv_newer]["custom_4c"]["ticks"] == 1
    assert j2[j_kv_newer]["custom_4c"]["steps"]["s4c-freeze"]["last_message"] == "pg-old"
