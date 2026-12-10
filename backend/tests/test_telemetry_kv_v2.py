"""V2 心跳 NATS KV 卸载、边沿触发异步落库与 TTL 离线驱动测试（ADR-0074 D3）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.api.schemas.telemetry_v2 import (
    DeviceTelemetryIn,
    HostCapabilitiesIn,
    PackageDigestIn,
    V2HeartbeatRequest,
)
from backend.core.database import normalize_async_database_url
from backend.core.nats_bus import (
    KV_DEVICE_PRESENCE,
    KV_HOST_CAPABILITIES,
    NatsBus,
)
from backend.core.settings.v2_infra import (
    NatsSettings,
    reset_v2_infra_settings_cache,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import LeaseStatus, LeaseType
from backend.models.host import Device
from backend.services.telemetry_kv import (
    TelemetryEdgeCache,
    decode_kv_segment,
    encode_kv_segment,
    ingest_host_telemetry_v2,
    mark_device_offline_on_kv_expiry,
    publish_host_capabilities,
    read_host_capabilities,
    read_host_presence,
    reset_telemetry_edge_cache_for_tests,
)


class _FakeNatsBus:
    def __init__(self) -> None:
        self.is_connected = True
        self.kv: dict[str, dict[str, bytes]] = {
            KV_DEVICE_PRESENCE: {},
            KV_HOST_CAPABILITIES: {},
        }
        self.core_events: list[tuple[str, bytes]] = []
        self.js_events: list[tuple[str, bytes, str | None]] = []

    async def kv_put(self, bucket: str, key: str, value: bytes) -> int:
        self.kv.setdefault(bucket, {})[key] = value
        return len(self.kv[bucket])

    async def kv_get(self, bucket: str, key: str) -> bytes | None:
        return self.kv.get(bucket, {}).get(key)

    async def publish_core(self, subject: str, payload: bytes) -> None:
        self.core_events.append((subject, payload))

    async def publish_jetstream(
        self, subject: str, payload: bytes, *, msg_id: str | None = None, **kwargs
    ) -> object:
        self.js_events.append((subject, payload, msg_id))
        return object()


class _CountingSessionFactory:
    """包装 async_sessionmaker，精确统计实际开启 PG 写事务的次数。"""

    def __init__(self, inner: async_sessionmaker[AsyncSession]) -> None:
        self.inner = inner
        self.open_count = 0

    def __call__(self):
        self.open_count += 1
        return self.inner()


@pytest.fixture(autouse=True)
def _reset_v2_telemetry_state():
    reset_v2_infra_settings_cache()
    reset_telemetry_edge_cache_for_tests()
    yield
    reset_v2_infra_settings_cache()
    reset_telemetry_edge_cache_for_tests()


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


def test_kv_segment_encode_decode_is_lossless_for_wifi_adb_serials():
    samples = [
        "host-01",
        "A123456789",
        "198.51.100.50:5555",
        "usb/1-2.3:1.0",
        "eq=sign.dot",
    ]
    for raw in samples:
        encoded = encode_kv_segment(raw)
        assert "." not in encoded
        assert ":" not in encoded
        assert "/" not in encoded
        assert decode_kv_segment(encoded) == raw


@pytest.mark.asyncio
async def test_150_hosts_x_25_devices_steady_state_cuts_pg_writes_by_95_percent(async_db_factory):
    """ADR-0074 §5 量化验收：150 Host × 25 Device 连续 20 拍稳态心跳，PG 写降幅 ≥95%。"""
    bus = _FakeNatsBus()
    counter = _CountingSessionFactory(async_db_factory)
    cache = TelemetryEdgeCache()
    base_time = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    host_count = 150
    devices_per_host = 25
    ticks = 20

    for tick in range(ticks):
        now = base_time + timedelta(seconds=tick * 15)  # 19 * 15 = 285s < 300s fallback
        for h_idx in range(host_count):
            req = V2HeartbeatRequest(
                host_id=f"host-{h_idx:03d}",
                host_ip=f"198.51.100.{h_idx % 250 + 1}",
                agent_instance_id="inst-1",
                status="ONLINE",
                cpu_percent=10.0 + (tick % 30),
                memory_percent=40.0 + (tick % 10),
                hdd_free_gb=500 - tick,
                devices=[
                    DeviceTelemetryIn(
                        serial=f"SER-{h_idx:03d}-{d_idx:02d}",
                        adb_state="device",
                        adb_connected=True,
                        model="NX3",
                        platform="MTK",
                        build_version="V2.0.1",
                        battery_level=max(10, 100 - tick),
                        temperature_c=32.0 + (tick * 0.2),
                        data_free_mb=10240 - tick * 10,
                    )
                    for d_idx in range(devices_per_host)
                ],
            )
            out = await ingest_host_telemetry_v2(
                req, bus=bus, session_factory=counter, cache=cache, now=now
            )
            if tick == 0:
                assert out.pg_write_performed is True
                assert "host_first_seen" in out.edges_detected
            else:
                assert out.pg_write_performed is False
                assert out.edges_detected == []

    total_heartbeats = host_count * ticks  # 3,000
    assert counter.open_count == host_count  # 150 (仅首拍落库)
    reduction_pct = (1.0 - counter.open_count / total_heartbeats) * 100.0
    assert reduction_pct >= 95.0


@pytest.mark.asyncio
async def test_rolling_restart_cold_cache_rebuilds_from_kv_with_zero_pg_storm(async_db_factory):
    """控制面重启后进程内缓存清空，回查 NATS KV 恢复结构态，稳态心跳 0 次 PG 写。"""
    bus = _FakeNatsBus()
    counter = _CountingSessionFactory(async_db_factory)
    cache1 = TelemetryEdgeCache()
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    req = V2HeartbeatRequest(
        host_id="host-restart",
        host_ip="198.51.100.20",
        agent_instance_id="inst-a",
        devices=[
            DeviceTelemetryIn(
                serial="DEV-R1",
                adb_state="device",
                adb_connected=True,
                model="P525",
                platform="UNISOC",
                build_version="B100",
                battery_level=88,
            )
        ],
    )
    out1 = await ingest_host_telemetry_v2(req, bus=bus, session_factory=counter, cache=cache1, now=t0)
    assert out1.pg_write_performed is True
    assert counter.open_count == 1

    # 模拟控制面新实例冷缓存 + 电量变化但无结构性状态边
    cache2 = TelemetryEdgeCache()
    req2 = req.model_copy(
        update={
            "devices": [req.devices[0].model_copy(update={"battery_level": 82, "temperature_c": 37.5})]
        }
    )
    out2 = await ingest_host_telemetry_v2(
        req2, bus=bus, session_factory=counter, cache=cache2, now=t0 + timedelta(seconds=15)
    )
    assert out2.pg_write_performed is False
    assert counter.open_count == 1

    presence = await read_host_presence("host-restart", bus=bus)
    assert presence.present is True
    assert presence.devices[0].battery_level == 82


@pytest.mark.asyncio
async def test_structural_edges_active_lease_guard_and_kv_expiry_offline(async_db_factory):
    """验证状态翻转、#3856 活跃 JOB 租约禁跨机改绑、#73 平台保护及 KV TTL 过期标离线。"""
    bus = _FakeNatsBus()
    counter = _CountingSessionFactory(async_db_factory)
    cache = TelemetryEdgeCache()
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    # 1) host-A 首次上报设备 DEV-1 (MTK)
    await ingest_host_telemetry_v2(
        V2HeartbeatRequest(
            host_id="host-A",
            host_ip="198.51.100.1",
            devices=[
                DeviceTelemetryIn(
                    serial="DEV-1",
                    adb_state="device",
                    adb_connected=True,
                    platform="MTK",
                    build_version="V1",
                )
            ],
        ),
        bus=bus,
        session_factory=counter,
        cache=cache,
        now=t0,
    )

    # 给 DEV-1 挂一条 host-A 上的 ACTIVE JOB 租约
    async with async_db_factory() as session:
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-1"))).scalar_one()
        assert dev.platform == "MTK"
        session.add(
            DeviceLease(
                device_id=dev.id,
                host_id="host-A",
                lease_type=LeaseType.JOB.value,
                status=LeaseStatus.ACTIVE.value,
                fencing_token="tok-1",
                lease_generation=1,
                agent_instance_id="inst-a",
                acquired_at=t0,
                renewed_at=t0,
                expires_at=t0 + timedelta(minutes=5),
            )
        )
        await session.commit()

    # 2) host-B 异常抢报 DEV-1（同时带 UNKNOWN 平台）-> #3856 阻断改绑，host_id 仍为 host-A，平台仍 MTK
    await ingest_host_telemetry_v2(
        V2HeartbeatRequest(
            host_id="host-B",
            host_ip="198.51.100.2",
            devices=[
                DeviceTelemetryIn(
                    serial="DEV-1",
                    adb_state="device",
                    adb_connected=True,
                    platform="UNKNOWN",
                )
            ],
        ),
        bus=bus,
        session_factory=counter,
        cache=cache,
        now=t0 + timedelta(seconds=15),
    )
    async with async_db_factory() as session:
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-1"))).scalar_one()
        assert dev.host_id == "host-A"
        assert dev.platform == "MTK"

    # 3) 模拟 NATS KV 45s TTL 过期回调 -> 异步标 OFFLINE 并扇出事件
    flipped = await mark_device_offline_on_kv_expiry(
        "DEV-1", session_factory=async_db_factory, bus=bus, cache=cache
    )
    assert flipped is True
    async with async_db_factory() as session:
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-1"))).scalar_one()
        assert dev.status == "OFFLINE"
        assert dev.adb_connected is False
        assert dev.adb_state == "offline"
    assert any("device_offline" in subj for subj, _ in bus.core_events)


@pytest.mark.asyncio
async def test_telemetry_kv_live_nats_roundtrip_and_capabilities(async_db_factory):
    """实连 8.31 / 隔离容器 NATS JetStream 验证心跳 KV 与能力快照读写（需 STP_TEST_NATS_URL）。"""
    live_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if not live_url:
        pytest.skip("STP_TEST_NATS_URL not set — skipping live NATS telemetry KV test")

    bus = NatsBus(NatsSettings(stp_v2_nats_enabled=True, stp_v2_nats_url=live_url))
    await bus.connect(ensure_topology=True)
    try:
        host_id = f"host-live-{uuid.uuid4().hex[:8]}"
        serial = f"198.51.100.9:5555-{uuid.uuid4().hex[:6]}"
        counter = _CountingSessionFactory(async_db_factory)
        cache = TelemetryEdgeCache()

        cap_out = await publish_host_capabilities(
            HostCapabilitiesIn(
                host_id=host_id,
                agent_version="2.0.0-go",
                capabilities=["usb_net_supply", "vbus_flash"],
                installed_packages=[
                    PackageDigestIn(
                        name="monkey_start",
                        version="2.0.0",
                        kind="script",
                        sha256="a" * 64,
                    )
                ],
                flash_k_lane_limit=2,
                vbus_slot_count=8,
            ),
            bus=bus,
        )
        assert cap_out.stale is False

        req = V2HeartbeatRequest(
            host_id=host_id,
            host_ip="198.51.100.9",
            agent_instance_id="live-inst-1",
            cpu_percent=12.5,
            memory_percent=33.0,
            hdd_free_gb=640,
            devices=[
                DeviceTelemetryIn(
                    serial=serial,
                    adb_state="device",
                    adb_connected=True,
                    model="NX3",
                    platform="MTK",
                    build_version="LIVE_B1",
                    battery_level=95,
                    temperature_c=31.5,
                )
            ],
        )
        out1 = await ingest_host_telemetry_v2(req, bus=bus, session_factory=counter, cache=cache)
        out2 = await ingest_host_telemetry_v2(
            req.model_copy(update={"cpu_percent": 18.0}),
            bus=bus,
            session_factory=counter,
            cache=cache,
        )
        assert out1.pg_write_performed is True
        assert out2.pg_write_performed is False
        assert counter.open_count == 1

        presence = await read_host_presence(host_id, bus=bus)
        assert presence.present is True
        assert presence.devices[0].serial == serial
        assert presence.capabilities is not None
        assert presence.capabilities.agent_version == "2.0.0-go"

        caps_read = await read_host_capabilities(host_id, bus=bus)
        assert caps_read is not None
        assert caps_read.installed_packages[0].sha256 == "a" * 64
    finally:
        await bus.close()
