"""V2 心跳 NATS KV 卸载、边沿触发异步落库与 TTL 离线驱动测试（ADR-0074 D3）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import uuid

from nats.js.api import KeyValueConfig, StorageType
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
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import (
    NatsSettings,
    reset_v2_infra_settings_cache,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import LeaseStatus, LeaseType
from backend.models.host import Device, Host
from backend.realtime.event_hub import ROOM_FLEET_DEVICES
from backend.services.device_return import DEBT_LEASE_HOLDER, DEBT_LEASE_REASON
from backend.services.inventory_status import effective_host_status
import backend.services.telemetry_kv as telemetry_kv_mod
from backend.services.telemetry_kv import (
    DevicePresenceWatcher,
    TelemetryEdgeCache,
    _load_pg_confirmed_state,
    decode_kv_segment,
    device_presence_key,
    encode_kv_segment,
    ingest_host_telemetry_v2,
    mark_device_offline_on_kv_expiry,
    publish_host_capabilities,
    read_host_capabilities,
    read_host_presence,
    reconcile_device_presence_put,
    reset_telemetry_edge_cache_for_tests,
)
from backend.tasks.session_watchdog import _reconcile_host_heartbeat_timeouts


class _FakeNatsBus:
    def __init__(self) -> None:
        self.is_connected = True
        self._rev = 0
        self.kv: dict[str, dict[str, bytes]] = {
            KV_DEVICE_PRESENCE: {},
            KV_HOST_CAPABILITIES: {},
        }
        self.kv_revs: dict[str, dict[str, int]] = {
            KV_DEVICE_PRESENCE: {},
            KV_HOST_CAPABILITIES: {},
        }
        self.core_events: list[tuple[str, bytes]] = []
        self.js_events: list[tuple[str, bytes, str | None]] = []

    async def kv_put(self, bucket: str, key: str, value: bytes) -> int:
        self._rev += 1
        self.kv.setdefault(bucket, {})[key] = value
        self.kv_revs.setdefault(bucket, {})[key] = self._rev
        return self._rev

    async def kv_get_entry(self, bucket: str, key: str) -> tuple[bytes, int] | None:
        val = self.kv.get(bucket, {}).get(key)
        if val is None:
            return None
        return val, self.kv_revs.get(bucket, {}).get(key, 1)

    async def kv_get(self, bucket: str, key: str) -> bytes | None:
        return self.kv.get(bucket, {}).get(key)

    async def kv_delete(self, bucket: str, key: str) -> None:
        self.kv.get(bucket, {}).pop(key, None)
        self.kv_revs.get(bucket, {}).pop(key, None)

    async def kv_keys(self, bucket: str) -> list[str]:
        return list(self.kv.get(bucket, {}).keys())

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
    """ADR-0074 §5 量化验收：150 Host × 25 Device 稳态 20 拍（覆盖 240s 兜底），PG 写降幅 ≥95%。"""
    bus = _FakeNatsBus()
    counter = _CountingSessionFactory(async_db_factory)
    cache = TelemetryEdgeCache()
    base_time = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    host_count = 150
    devices_per_host = 25

    def _make_req(h_idx: int, tick: int) -> V2HeartbeatRequest:
        return V2HeartbeatRequest(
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

    # 1) 初始冷建档（tick 0）
    for h_idx in range(host_count):
        out0 = await ingest_host_telemetry_v2(
            _make_req(h_idx, 0), bus=bus, session_factory=counter, cache=cache, now=base_time
        )
        assert out0.pg_write_performed is True
        assert "host_first_seen" in out0.edges_detected

    # 2) 稳态巡检 20 拍（每拍 15s，跨越 300s 窗口，在 t=240s 触发 1 次 pg_periodic_sync）
    counter.open_count = 0
    steady_ticks = 20
    for tick in range(1, steady_ticks + 1):
        now = base_time + timedelta(seconds=tick * 15)
        for h_idx in range(host_count):
            out = await ingest_host_telemetry_v2(
                _make_req(h_idx, tick), bus=bus, session_factory=counter, cache=cache, now=now
            )
            if tick == 16:  # t=240s 兜底同步，提前于 300s 超时 60s 刷新 PG last_heartbeat
                assert out.pg_write_performed is True
                assert out.edges_detected == ["pg_periodic_sync"]
            else:
                assert out.pg_write_performed is False
                assert out.edges_detected == []

    total_steady_heartbeats = host_count * steady_ticks  # 3,000
    assert counter.open_count == host_count  # 150（仅 t=240s 兜底同步 1 次）
    reduction_pct = (1.0 - counter.open_count / total_steady_heartbeats) * 100.0
    assert reduction_pct >= 95.0

    # 3) 校验在 t=300s 边界上 PG effective_host_status 仍为 ONLINE（未发生误判离线）
    async with async_db_factory() as session:
        sample_host = await session.get(Host, "host-000")
        assert sample_host is not None
        assert effective_host_status(sample_host, now=base_time + timedelta(seconds=300)) == "ONLINE"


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

    # 3) 模拟 NATS KV 45s TTL 过期（键从 KV 消失）-> 异步标 OFFLINE 并扇出事件
    await bus.kv_delete(KV_DEVICE_PRESENCE, device_presence_key("DEV-1"))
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
async def test_r3_pg_failure_on_first_tick_retries_and_persists_host_and_device(async_db_factory):
    """R3 反例 1：首拍 KV 成功但 PG 失败，后续心跳必须重落 Host 与 Device，绝不吞掉结构边。"""
    bus = _FakeNatsBus()
    cache = TelemetryEdgeCache()
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    fail_once = {"should_fail": True}

    def _flaky_factory():
        if fail_once["should_fail"]:
            fail_once["should_fail"] = False
            raise RuntimeError("simulated PG connection failure")
        return async_db_factory()

    req = V2HeartbeatRequest(
        host_id="host-r3-fail",
        host_ip="198.51.100.31",
        agent_instance_id="inst-r3",
        devices=[
            DeviceTelemetryIn(
                serial="DEV-R3-FAIL",
                adb_state="device",
                adb_connected=True,
                model="NX3",
                platform="MTK",
            )
        ],
    )

    with pytest.raises(RuntimeError, match="simulated PG connection failure"):
        await ingest_host_telemetry_v2(req, bus=bus, session_factory=_flaky_factory, cache=cache, now=t0)

    # 15s 后相同心跳到达（即便模拟冷缓存清空）必须重试落库并同时写入 Host 与 Device
    cold_cache = TelemetryEdgeCache()
    out_retry = await ingest_host_telemetry_v2(
        req, bus=bus, session_factory=async_db_factory, cache=cold_cache, now=t0 + timedelta(seconds=15)
    )
    assert out_retry.pg_write_performed is True
    assert "host_first_seen" in out_retry.edges_detected

    async with async_db_factory() as session:
        host = await session.get(Host, "host-r3-fail")
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-R3-FAIL"))).scalar_one_or_none()
        assert host is not None
        assert dev is not None
        assert dev.host_id == "host-r3-fail"
        assert dev.status == "ONLINE"


@pytest.mark.asyncio
async def test_r3_lease_blocked_device_rebinds_after_lease_release(async_db_factory):
    """R3 反例 2：跨机 ACTIVE JOB 租约阻断改绑后，租约释放后后续同构心跳立即收敛到 Host B。"""
    bus = _FakeNatsBus()
    cache = TelemetryEdgeCache()
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)

    dev_payload = DeviceTelemetryIn(
        serial="DEV-R3-MOVE",
        adb_state="device",
        adb_connected=True,
        model="NX3",
        platform="MTK",
    )
    await ingest_host_telemetry_v2(
        V2HeartbeatRequest(host_id="review-move-a", host_ip="198.51.100.41", devices=[dev_payload]),
        bus=bus,
        session_factory=async_db_factory,
        cache=cache,
        now=t0,
    )

    async with async_db_factory() as session:
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-R3-MOVE"))).scalar_one()
        lease = DeviceLease(
            device_id=dev.id,
            host_id="review-move-a",
            lease_type=LeaseType.JOB.value,
            status=LeaseStatus.ACTIVE.value,
            fencing_token="tok-r3-move",
            lease_generation=1,
            agent_instance_id="inst-a",
            acquired_at=t0,
            renewed_at=t0,
            expires_at=t0 + timedelta(minutes=5),
        )
        session.add(lease)
        await session.commit()
        lease_id = lease.id

    # Host B 抢报被阻断，设备不进入 Host B 已确认缓存
    req_b = V2HeartbeatRequest(host_id="review-move-b", host_ip="198.51.100.42", devices=[dev_payload])
    await ingest_host_telemetry_v2(
        req_b, bus=bus, session_factory=async_db_factory, cache=cache, now=t0 + timedelta(seconds=15)
    )
    async with async_db_factory() as session:
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-R3-MOVE"))).scalar_one()
        assert dev.host_id == "review-move-a"

    # 释放租约后，Host B 持续上报同一状态 -> 立即改绑到 review-move-b，随后稳态恢复 0 PG 写
    async with async_db_factory() as session:
        lease_row = await session.get(DeviceLease, lease_id)
        assert lease_row is not None
        lease_row.status = LeaseStatus.RELEASED.value
        await session.commit()

    out_rebind = await ingest_host_telemetry_v2(
        req_b, bus=bus, session_factory=async_db_factory, cache=cache, now=t0 + timedelta(seconds=30)
    )
    assert out_rebind.pg_write_performed is True
    async with async_db_factory() as session:
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-R3-MOVE"))).scalar_one()
        assert dev.host_id == "review-move-b"
        assert dev.status == "ONLINE"

    out_steady = await ingest_host_telemetry_v2(
        req_b, bus=bus, session_factory=async_db_factory, cache=cache, now=t0 + timedelta(seconds=45)
    )
    assert out_steady.pg_write_performed is False


@pytest.mark.asyncio
async def test_r6_v2_fresh_kv_prevents_watchdog_false_offline_and_periodic_heals_device(
    async_db_factory, monkeypatch
):
    """R6 反例：新鲜 V2 KV 避免旧 session_watchdog 误判离线；即便外部标离线，周期兜底也同时修复设备。"""
    # 刻意将兜底间隔设为 300s 复现 R6 边界（t=0..285 无周期写，t=301 watchdog 扫描）
    monkeypatch.setenv("STP_V2_TELEMETRY_PG_FALLBACK_INTERVAL_SECONDS", "300")
    reset_v2_infra_settings_cache()

    bus = _FakeNatsBus()
    cache = TelemetryEdgeCache()
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    req = V2HeartbeatRequest(
        host_id="host-r6-watchdog",
        host_ip="198.51.100.61",
        devices=[
            DeviceTelemetryIn(
                serial="DEV-R6-1",
                adb_state="device",
                adb_connected=True,
                model="NX3",
                platform="MTK",
            )
        ],
    )
    for sec in range(0, 300, 15):
        await ingest_host_telemetry_v2(
            req, bus=bus, session_factory=async_db_factory, cache=cache, now=t0 + timedelta(seconds=sec)
        )

    # 1) t=301s watchdog 运行且传入 V2 bus：KV 中 t=285s 仅 16s 前（<45s TTL），跳过判死并刷新心跳
    async with async_db_factory() as session:
        reconciled = await _reconcile_host_heartbeat_timeouts(
            session, now=t0 + timedelta(seconds=301), v2_bus=bus
        )
        await session.commit()
    assert reconciled == (0, 0, 0)
    async with async_db_factory() as session:
        host = await session.get(Host, "host-r6-watchdog")
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-R6-1"))).scalar_one()
        assert host is not None and host.status == "ONLINE"
        assert dev.status == "ONLINE"
        assert dev.adb_connected is True

    # 2) 即便外部无 V2 感知的 watchdog 强行将 PG Host/Device 标为 OFFLINE，下一拍兜底也同时修复设备
    async with async_db_factory() as session:
        host = await session.get(Host, "host-r6-watchdog")
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-R6-1"))).scalar_one()
        assert host is not None
        host.status = "OFFLINE"
        dev.status = "OFFLINE"
        await session.commit()

    out_heal = await ingest_host_telemetry_v2(
        req, bus=bus, session_factory=async_db_factory, cache=cache, now=t0 + timedelta(seconds=302)
    )
    assert out_heal.pg_write_performed is True
    async with async_db_factory() as session:
        host = await session.get(Host, "host-r6-watchdog")
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-R6-1"))).scalar_one()
        assert host is not None and host.status == "ONLINE"
        assert dev.status == "ONLINE"
        assert dev.adb_connected is True


@pytest.mark.asyncio
async def test_stale_kv_expiry_does_not_overwrite_fresh_put(async_db_factory):
    """补充风险：设备已恢复上报（新 PUT rev > 过期 rev）时，迟到的 DEL/PURGE 不得覆盖在线态。"""
    bus = _FakeNatsBus()
    cache = TelemetryEdgeCache()
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    req = V2HeartbeatRequest(
        host_id="host-race",
        host_ip="198.51.100.71",
        devices=[
            DeviceTelemetryIn(serial="DEV-RACE-1", adb_state="device", adb_connected=True, platform="MTK")
        ],
    )
    await ingest_host_telemetry_v2(req, bus=bus, session_factory=async_db_factory, cache=cache, now=t0)
    stale_rev = bus.kv_revs[KV_DEVICE_PRESENCE][device_presence_key("DEV-RACE-1")]

    # 设备重新上报写入更新的 revision
    await ingest_host_telemetry_v2(
        req, bus=bus, session_factory=async_db_factory, cache=cache, now=t0 + timedelta(seconds=5)
    )
    assert bus.kv_revs[KV_DEVICE_PRESENCE][device_presence_key("DEV-RACE-1")] > stale_rev

    # 迟到的过期事件携带旧 revision 到达 -> 必须被拒绝
    flipped = await mark_device_offline_on_kv_expiry(
        "DEV-RACE-1",
        session_factory=async_db_factory,
        bus=bus,
        cache=cache,
        expired_revision=stale_rev,
    )
    assert flipped is False
    async with async_db_factory() as session:
        dev = (await session.execute(select(Device).where(Device.serial == "DEV-RACE-1"))).scalar_one()
        assert dev.status == "ONLINE"
        assert dev.adb_connected is True


@pytest.mark.asyncio
async def test_device_presence_watcher_real_nats_ttl_expiry_and_restart_reconcile(async_db_factory):
    """R1 + R2 + 补充风险实连 NATS 验证：真实 watcher 订阅、ADR-43 TTL 自动标离线与宕机重连对账。"""
    live_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if not live_url:
        pytest.skip("STP_TEST_NATS_URL not set — skipping live DevicePresenceWatcher TTL test")

    bus = NatsBus(NatsSettings(stp_v2_nats_enabled=True, stp_v2_nats_url=live_url))
    await bus.connect(ensure_topology=True)
    test_bucket = f"test_presence_{uuid.uuid4().hex[:8]}"
    await bus.jetstream.create_key_value(
        KeyValueConfig(
            bucket=test_bucket,
            history=1,
            ttl=2.0,
            limit_marker_ttl=60.0,
            storage=StorageType.FILE,
        )
    )
    watcher = DevicePresenceWatcher(
        bus=bus,
        session_factory=async_db_factory,
        cache=TelemetryEdgeCache(),
        bucket=test_bucket,
    )
    try:
        # 1) 启动真实 watcher（使用 nats-py 2.17 合法签名，无 updates_only TypeError）
        await watcher.start()
        await watcher.wait_ready(timeout=5.0)

        host_id = f"host-watch-{uuid.uuid4().hex[:6]}"
        serial_live = f"SER-TTL-{uuid.uuid4().hex[:6]}"
        await ingest_host_telemetry_v2(
            V2HeartbeatRequest(
                host_id=host_id,
                host_ip="198.51.100.81",
                devices=[
                    DeviceTelemetryIn(serial=serial_live, adb_state="device", adb_connected=True, platform="MTK")
                ],
            ),
            bus=bus,
            session_factory=async_db_factory,
            cache=watcher._cache,
            presence_bucket=test_bucket,
        )

        # 等待真实 2s TTL 到期并由 watcher 异步驱动 PG 翻 OFFLINE（不手工调用 mark_device_offline）
        deadline = asyncio.get_running_loop().time() + 8.0
        while True:
            async with async_db_factory() as session:
                dev = (
                    await session.execute(select(Device).where(Device.serial == serial_live))
                ).scalar_one()
                if dev.status == "OFFLINE" and dev.adb_connected is False:
                    break
            assert asyncio.get_running_loop().time() < deadline, (
                f"Device {serial_live} did not flip OFFLINE via real NATS TTL watcher"
            )
            await asyncio.sleep(0.2)

        # 2) 停止 watcher 模拟重启窗口，设备在停机期间过期，重启后自动对账收敛为 OFFLINE
        await watcher.stop()
        serial_down = f"SER-DOWN-{uuid.uuid4().hex[:6]}"
        await ingest_host_telemetry_v2(
            V2HeartbeatRequest(
                host_id=host_id,
                host_ip="198.51.100.81",
                devices=[
                    DeviceTelemetryIn(serial=serial_down, adb_state="device", adb_connected=True, platform="MTK")
                ],
            ),
            bus=bus,
            session_factory=async_db_factory,
            cache=watcher._cache,
            presence_bucket=test_bucket,
        )
        await asyncio.sleep(3.0)  # 在 watcher 离线期间自然过期

        watcher2 = DevicePresenceWatcher(
            bus=bus,
            session_factory=async_db_factory,
            cache=TelemetryEdgeCache(),
            bucket=test_bucket,
        )
        try:
            await watcher2.start()
            await watcher2.wait_ready(timeout=5.0)
            async with async_db_factory() as session:
                dev2 = (
                    await session.execute(select(Device).where(Device.serial == serial_down))
                ).scalar_one()
                assert dev2.status == "OFFLINE"
                assert dev2.adb_connected is False
        finally:
            await watcher2.stop()
    finally:
        await watcher.stop()
        try:
            await bus.jetstream.delete_key_value(test_bucket)
        except Exception:
            pass
        await bus.close()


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


def _make_go_delta_bytes(
    *,
    serial: str,
    host_id: str,
    adb_state: str = "device",
    platform: int = agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
    model: str = "T606",
    product: str = "ums9230",
    build_version: str = "V1.0",
    usb_path: str = "1-2.1",
    battery_level: int = 85,
    temperature_c: float = 31.0,
    data_free_mb: int = 8192,
    observed_at_unix_ms: int = 1_760_000_000_000,
) -> bytes:
    """按 Go Agent publisher.go 协议构造 DeviceTelemetryDelta 字节（无 adb_connected 字段）。"""
    return agent_v2_pb2.DeviceTelemetryDelta(
        serial=serial,
        host_id=host_id,
        adb_state=adb_state,
        boot_completed=(adb_state == "device"),
        product=product,
        model=model,
        build_version=build_version,
        platform=platform,
        battery_level=battery_level,
        temperature_c=temperature_c,
        data_free_mb=data_free_mb,
        usb_path=usb_path,
        observed_at_unix_ms=observed_at_unix_ms,
    ).SerializeToString()


@pytest.mark.asyncio
async def test_kv_put_steady_state_zero_sql_write_amplification(async_db_factory):
    """#4796 稳态零 SQL 写放大：在线设备结构态未变时连续 5 次高频 PUT 触发 0 次 PG 会话。"""
    bus = _FakeNatsBus()
    counter = _CountingSessionFactory(async_db_factory)
    cache = TelemetryEdgeCache()
    t0 = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)

    # 先通过心跳建立 Host 与 ONLINE Device（预热 cache）
    await ingest_host_telemetry_v2(
        V2HeartbeatRequest(
            host_id="host-steady-put",
            host_ip="198.51.100.101",
            devices=[
                DeviceTelemetryIn(
                    serial="DEV-STEADY-1",
                    adb_state="device",
                    adb_connected=True,
                    model="T606",
                    product="ums9230",
                    platform="UNISOC",
                    build_version="V1.0",
                    usb_path="1-2.1",
                )
            ],
        ),
        bus=bus,
        session_factory=counter,
        cache=cache,
        now=t0,
    )
    assert counter.open_count == 1
    counter.open_count = 0

    emitted: list[tuple[str, str, dict]] = []

    async def _record(room: str, etype: str, payload: dict) -> None:
        emitted.append((room, etype, payload))

    # 连续推送 5 次仅变电量/温度/磁盘/时间戳的 PUT：必须命中内存快路径，0 DB 会话、0 UI 事件
    for idx in range(5):
        raw = _make_go_delta_bytes(
            serial="DEV-STEADY-1",
            host_id="host-steady-put",
            adb_state="device",
            battery_level=90 - idx * 3,
            temperature_c=30.0 + idx * 0.5,
            data_free_mb=8192 - idx * 100,
            observed_at_unix_ms=1_760_000_000_000 + idx * 15_000,
        )
        rev = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-STEADY-1"), raw)
        written = await reconcile_device_presence_put(
            "DEV-STEADY-1",
            raw,
            bus=bus,
            session_factory=counter,
            cache=cache,
            put_revision=rev,
            now=t0 + timedelta(seconds=15 * (idx + 1)),
            emit_ui_event=_record,
        )
        assert written is False

    assert counter.open_count == 0
    assert emitted == []


@pytest.mark.asyncio
async def test_kv_put_lease_guardrails_unhealthy_states_race_and_poison(async_db_factory):
    """#4796 租约护栏、非健康状态映射、迟到 PUT 前置/锁内双复验、未知主机与毒丸容错。"""
    bus = _FakeNatsBus()
    cache = TelemetryEdgeCache()
    t0 = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)

    async with async_db_factory() as session:
        session.add_all(
            [
                Host(
                    id="host-guard-a",
                    hostname="host-guard-a",
                    name="host-guard-a",
                    ip="198.51.100.111",
                    ip_address="198.51.100.111",
                    status="ONLINE",
                    last_heartbeat=t0,
                ),
                Host(
                    id="host-guard-b",
                    hostname="host-guard-b",
                    name="host-guard-b",
                    ip="198.51.100.112",
                    ip_address="198.51.100.112",
                    status="ONLINE",
                    last_heartbeat=t0,
                ),
                Host(
                    id="host-guard-offline",
                    hostname="host-guard-offline",
                    name="host-guard-offline",
                    ip="198.51.100.113",
                    ip_address="198.51.100.113",
                    status="OFFLINE",
                    last_heartbeat=t0 - timedelta(minutes=10),
                ),
            ]
        )
        await session.flush()

        dev_leased = Device(
            serial="DEV-LEASE-1",
            host_id="host-guard-a",
            status="OFFLINE",
            adb_connected=False,
            adb_state="offline",
            platform="MTK",
        )
        dev_debt = Device(
            serial="DEV-DEBT-1",
            host_id="host-guard-a",
            status="OFFLINE",
            adb_connected=False,
            adb_state="offline",
            platform="UNISOC",
        )
        dev_maint = Device(
            serial="DEV-MAINT-1",
            host_id="host-guard-a",
            status="MAINTENANCE",
            adb_connected=False,
            adb_state="offline",
            platform="MTK",
        )
        dev_unauth = Device(
            serial="DEV-UNAUTH-1",
            host_id="host-guard-a",
            status="OFFLINE",
            adb_connected=False,
            adb_state="offline",
            platform="MTK",
        )
        dev_race = Device(
            serial="DEV-RACE-PUT",
            host_id="host-guard-a",
            status="OFFLINE",
            adb_connected=False,
            adb_state="offline",
            platform="MTK",
        )
        session.add_all([dev_leased, dev_debt, dev_maint, dev_unauth, dev_race])
        await session.flush()

        session.add_all(
            [
                DeviceLease(
                    device_id=dev_leased.id,
                    host_id="host-guard-a",
                    lease_type=LeaseType.JOB.value,
                    status=LeaseStatus.ACTIVE.value,
                    fencing_token="tok-job-1",
                    lease_generation=1,
                    agent_instance_id="inst-a",
                    acquired_at=t0,
                    renewed_at=t0,
                    expires_at=t0 + timedelta(minutes=10),
                ),
                DeviceLease(
                    device_id=dev_debt.id,
                    host_id="host-guard-a",
                    lease_type=LeaseType.MAINTENANCE.value,
                    status=LeaseStatus.ACTIVE.value,
                    reason=DEBT_LEASE_REASON,
                    holder=DEBT_LEASE_HOLDER,
                    fencing_token="tok-debt-1",
                    lease_generation=1,
                    agent_instance_id="platform",
                    acquired_at=t0,
                    renewed_at=t0,
                    expires_at=t0 + timedelta(days=365),
                ),
            ]
        )
        await session.commit()

    # 1) 持有 ACTIVE JOB 租约的设备在同主机收到 PUT(device) -> 保持 BUSY，绝不覆写为 ONLINE
    raw_leased_a = _make_go_delta_bytes(serial="DEV-LEASE-1", host_id="host-guard-a", adb_state="device")
    rev_leased_a = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-LEASE-1"), raw_leased_a)
    assert await reconcile_device_presence_put(
        "DEV-LEASE-1", raw_leased_a, bus=bus, session_factory=async_db_factory, cache=cache, put_revision=rev_leased_a
    ) is True
    async with async_db_factory() as session:
        d = (await session.execute(select(Device).where(Device.serial == "DEV-LEASE-1"))).scalar_one()
        assert d.status == "BUSY"
        assert d.adb_connected is True
        assert d.adb_state == "device"

    # 2) 持有 ACTIVE JOB 租约的设备收到另一主机 host-guard-b 的 PUT -> #3856 阻断改绑且不污染 host-guard-b 缓存
    raw_leased_b = _make_go_delta_bytes(serial="DEV-LEASE-1", host_id="host-guard-b", adb_state="device")
    rev_leased_b = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-LEASE-1"), raw_leased_b)
    assert await reconcile_device_presence_put(
        "DEV-LEASE-1", raw_leased_b, bus=bus, session_factory=async_db_factory, cache=cache, put_revision=rev_leased_b
    ) is False
    async with async_db_factory() as session:
        d = (await session.execute(select(Device).where(Device.serial == "DEV-LEASE-1"))).scalar_one()
        assert d.host_id == "host-guard-a"
    host_b_cached = cache.get("host-guard-b")
    assert host_b_cached is None or "DEV-LEASE-1" not in host_b_cached.devices

    # 3) MAINTENANCE 欠账租约跨机改绑 -> 同事务迁移 lease.host_id 与 device.host_id，保持 BUSY
    raw_debt_b = _make_go_delta_bytes(serial="DEV-DEBT-1", host_id="host-guard-b", adb_state="device")
    rev_debt_b = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-DEBT-1"), raw_debt_b)
    assert await reconcile_device_presence_put(
        "DEV-DEBT-1", raw_debt_b, bus=bus, session_factory=async_db_factory, cache=cache, put_revision=rev_debt_b
    ) is True
    async with async_db_factory() as session:
        d = (await session.execute(select(Device).where(Device.serial == "DEV-DEBT-1"))).scalar_one()
        lease = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.device_id == d.id, DeviceLease.status == LeaseStatus.ACTIVE.value)
            )
        ).scalar_one()
        assert d.host_id == "host-guard-b"
        assert d.status == "BUSY"
        assert lease.host_id == "host-guard-b"

    # 4) 手动 MAINTENANCE 态设备收到 PUT(device) -> 不覆写为 ONLINE
    raw_maint = _make_go_delta_bytes(serial="DEV-MAINT-1", host_id="host-guard-a", adb_state="device")
    rev_maint = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-MAINT-1"), raw_maint)
    assert await reconcile_device_presence_put(
        "DEV-MAINT-1", raw_maint, bus=bus, session_factory=async_db_factory, cache=cache, put_revision=rev_maint
    ) is True
    async with async_db_factory() as session:
        d = (await session.execute(select(Device).where(Device.serial == "DEV-MAINT-1"))).scalar_one()
        assert d.status == "MAINTENANCE"
        assert d.adb_connected is True

    # 5) PUT(adb_state="unauthorized") -> 判 ERROR 而非 ONLINE
    raw_unauth = _make_go_delta_bytes(serial="DEV-UNAUTH-1", host_id="host-guard-a", adb_state="unauthorized")
    rev_unauth = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-UNAUTH-1"), raw_unauth)
    assert await reconcile_device_presence_put(
        "DEV-UNAUTH-1", raw_unauth, bus=bus, session_factory=async_db_factory, cache=cache, put_revision=rev_unauth
    ) is True
    async with async_db_factory() as session:
        d = (await session.execute(select(Device).where(Device.serial == "DEV-UNAUTH-1"))).scalar_one()
        assert d.status == "ERROR"
        assert d.adb_connected is False
        assert d.adb_state == "unauthorized"

    # 6) 迟到旧 PUT：KV 已删除/缺失 -> 前置检查直接拦截（0 DB 会话），保持 OFFLINE
    counter = _CountingSessionFactory(async_db_factory)
    raw_stale = _make_go_delta_bytes(serial="DEV-RACE-PUT", host_id="host-guard-a", adb_state="device")
    rev_stale = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-RACE-PUT"), raw_stale)
    await bus.kv_delete(KV_DEVICE_PRESENCE, device_presence_key("DEV-RACE-PUT"))
    assert await reconcile_device_presence_put(
        "DEV-RACE-PUT", raw_stale, bus=bus, session_factory=counter, cache=cache, put_revision=rev_stale
    ) is False
    assert counter.open_count == 0

    # 6b) 迟到旧 PUT：KV 已有更新 revision 且切换为 offline -> 前置拦截
    rev_old = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-RACE-PUT"), raw_stale)
    raw_newer_off = _make_go_delta_bytes(serial="DEV-RACE-PUT", host_id="host-guard-a", adb_state="offline")
    await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-RACE-PUT"), raw_newer_off)
    assert await reconcile_device_presence_put(
        "DEV-RACE-PUT", raw_stale, bus=bus, session_factory=counter, cache=cache, put_revision=rev_old
    ) is False
    assert counter.open_count == 0

    # 6c) 加锁窗口内 KV 突遭删除 -> 锁内二次复验拦截并回滚，保持 OFFLINE
    rev_window = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-RACE-PUT"), raw_stale)

    class _RaceDeleteOnOpenFactory:
        def __call__(self):
            bus.kv[KV_DEVICE_PRESENCE].pop(device_presence_key("DEV-RACE-PUT"), None)
            bus.kv_revs[KV_DEVICE_PRESENCE].pop(device_presence_key("DEV-RACE-PUT"), None)
            return async_db_factory()

    assert await reconcile_device_presence_put(
        "DEV-RACE-PUT",
        raw_stale,
        bus=bus,
        session_factory=_RaceDeleteOnOpenFactory(),
        cache=cache,
        put_revision=rev_window,
    ) is False
    async with async_db_factory() as session:
        d = (await session.execute(select(Device).where(Device.serial == "DEV-RACE-PUT"))).scalar_one()
        assert d.status == "OFFLINE"
        assert d.adb_connected is False

    # 7) 未知 host_id、损坏 Protobuf 字节、空载荷与 serial 失配 -> 优雅返回 False，不建幽灵主机
    raw_ghost = _make_go_delta_bytes(serial="DEV-GHOST", host_id="host-does-not-exist", adb_state="device")
    rev_ghost = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-GHOST"), raw_ghost)
    assert await reconcile_device_presence_put(
        "DEV-GHOST", raw_ghost, bus=bus, session_factory=async_db_factory, cache=cache, put_revision=rev_ghost
    ) is False
    assert await reconcile_device_presence_put(
        "DEV-GHOST", b"\xff\xff\xff\xff\x80", bus=bus, session_factory=async_db_factory, cache=cache
    ) is False
    assert await reconcile_device_presence_put(
        "DEV-GHOST", b"", bus=bus, session_factory=async_db_factory, cache=cache
    ) is False
    assert await reconcile_device_presence_put(
        "DEV-OTHER-KEY", raw_ghost, bus=bus, session_factory=async_db_factory, cache=cache
    ) is False
    async with async_db_factory() as session:
        assert await session.get(Host, "host-does-not-exist") is None

    # 8) 已登记但处于 OFFLINE 的主机接入新设备 PUT(device) -> 复活主机为 ONLINE 并插入新设备
    raw_new = _make_go_delta_bytes(
        serial="DEV-NEW-REVIVE", host_id="host-guard-offline", adb_state="device", platform=agent_v2_pb2.DEVICE_PLATFORM_MTK
    )
    rev_new = await bus.kv_put(KV_DEVICE_PRESENCE, device_presence_key("DEV-NEW-REVIVE"), raw_new)
    assert await reconcile_device_presence_put(
        "DEV-NEW-REVIVE", raw_new, bus=bus, session_factory=async_db_factory, cache=cache, put_revision=rev_new, now=t0
    ) is True
    async with async_db_factory() as session:
        h = await session.get(Host, "host-guard-offline")
        d = (await session.execute(select(Device).where(Device.serial == "DEV-NEW-REVIVE"))).scalar_one()
        assert h is not None and h.status == "ONLINE"
        assert d.host_id == "host-guard-offline"
        assert d.status == "ONLINE"
        assert d.adb_connected is True


@pytest.mark.asyncio
async def test_device_presence_watcher_real_nats_kv_put_reconnect_and_startup_heal(
    async_db_factory, monkeypatch
):
    """#4796 实连 NATS KV + 隔离 PG 闭环：TTL 断连→Go 风格 KV PUT 重连翻 ONLINE、启动快照自愈与稳态零 SQL。"""
    live_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if not live_url:
        pytest.skip("STP_TEST_NATS_URL not set — skipping live NATS KV PUT reconcile test")

    ui_events: list[tuple[str, str, dict]] = []

    async def _record_ui(room: str, event_type: str, payload: dict) -> None:
        ui_events.append((room, event_type, dict(payload)))

    monkeypatch.setattr(telemetry_kv_mod, "is_ws_v2_enabled", lambda: True)
    monkeypatch.setattr(telemetry_kv_mod, "publish_ui_event", _record_ui)

    bus = NatsBus(NatsSettings(stp_v2_nats_enabled=True, stp_v2_nats_url=live_url))
    await bus.connect(ensure_topology=True)
    test_bucket = f"test_presence_put_{uuid.uuid4().hex[:8]}"
    await bus.jetstream.create_key_value(
        KeyValueConfig(
            bucket=test_bucket,
            history=1,
            ttl=2.0,
            limit_marker_ttl=60.0,
            storage=StorageType.FILE,
        )
    )
    kv = await bus.get_kv(test_bucket)

    host_id = f"host-put-{uuid.uuid4().hex[:6]}"
    serial_reconn = f"SER-RECONN-{uuid.uuid4().hex[:6]}"
    serial_stuck = f"SER-STUCK-{uuid.uuid4().hex[:6]}"
    serial_warm = f"SER-WARM-{uuid.uuid4().hex[:6]}"

    watcher_cache = TelemetryEdgeCache()
    counter = _CountingSessionFactory(async_db_factory)
    watcher = DevicePresenceWatcher(
        bus=bus,
        session_factory=counter,
        cache=watcher_cache,
        bucket=test_bucket,
    )
    try:
        # ── 场景 1：核心断连→重连闭环（ONLINE -> TTL DEL/PURGE OFFLINE -> Go 风格 kv.put -> ONLINE）
        await watcher.start()
        await watcher.wait_ready(timeout=5.0)

        await ingest_host_telemetry_v2(
            V2HeartbeatRequest(
                host_id=host_id,
                host_ip="198.51.100.121",
                devices=[
                    DeviceTelemetryIn(
                        serial=serial_reconn,
                        adb_state="device",
                        adb_connected=True,
                        model="T606",
                        product="ums9230",
                        platform="UNISOC",
                        build_version="V1.0",
                        usb_path="1-2.1",
                    )
                ],
            ),
            bus=bus,
            session_factory=async_db_factory,
            cache=watcher_cache,
            presence_bucket=test_bucket,
        )

        # 等待 2s TTL 过期，由 watcher 驱动 PG 翻 OFFLINE
        deadline = asyncio.get_running_loop().time() + 8.0
        while True:
            async with async_db_factory() as session:
                dev = (await session.execute(select(Device).where(Device.serial == serial_reconn))).scalar_one()
                if dev.status == "OFFLINE" and dev.adb_connected is False:
                    break
            assert asyncio.get_running_loop().time() < deadline, "device did not expire to OFFLINE"
            await asyncio.sleep(0.2)

        ui_events.clear()
        # 先塞一条损坏毒丸载荷，验证 watcher 不崩溃且能继续处理紧随其后的合法 PUT
        await kv.put(device_presence_key("SER-POISON"), b"\xff\xff\xff\xff\x80")
        # 模拟 Go Agent 物理重插后直接 kv.put("dev.<serial>", DeviceTelemetryDelta(adb_state="device"))
        reconn_bytes = _make_go_delta_bytes(
            serial=serial_reconn,
            host_id=host_id,
            adb_state="device",
            platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
            battery_level=88,
        )
        await kv.put(device_presence_key(serial_reconn), reconn_bytes)

        deadline = asyncio.get_running_loop().time() + 6.0
        while True:
            async with async_db_factory() as session:
                dev = (await session.execute(select(Device).where(Device.serial == serial_reconn))).scalar_one()
                pg_healed = (
                    dev.status == "ONLINE"
                    and dev.adb_connected is True
                    and dev.adb_state == "device"
                )
            ui_emitted = any(
                room == ROOM_FLEET_DEVICES
                and etype == "v2.host.telemetry_edge"
                and payload.get("host_id") == host_id
                and payload.get("serial") == serial_reconn
                for room, etype, payload in ui_events
            )
            if pg_healed and ui_emitted:
                break
            assert asyncio.get_running_loop().time() < deadline, "device did not heal back to ONLINE on KV PUT"
            await asyncio.sleep(0.15)

        pgsync = await _load_pg_confirmed_state(bus, host_id)
        assert pgsync is not None
        assert serial_reconn in pgsync.devices
        assert pgsync.devices[serial_reconn].adb_connected is True
        assert pgsync.devices[serial_reconn].adb_state == "device"

        # 稳态零 SQL：设备已 ONLINE 且缓存已热，连续 5 次仅变电量的真实 KV PUT 不开任何 PG 会话
        counter.open_count = 0
        for idx in range(5):
            steady_bytes = _make_go_delta_bytes(
                serial=serial_reconn,
                host_id=host_id,
                adb_state="device",
                platform=agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
                battery_level=85 - idx,
                temperature_c=31.0 + idx * 0.3,
                observed_at_unix_ms=1_760_000_100_000 + idx * 1000,
            )
            await kv.put(device_presence_key(serial_reconn), steady_bytes)
        await asyncio.sleep(0.4)
        assert counter.open_count == 0
        await watcher.stop()

        # ── 场景 2：启动快照滞留 OFFLINE 自愈（复现 15.201 UNISOC 设备重插后重启自愈）
        # 同时验证冷缓存对已 ONLINE 同伴设备仅回温不发多余 UI 事件
        now_utc = datetime.now(timezone.utc)
        async with async_db_factory() as session:
            session.add_all(
                [
                    Device(
                        serial=serial_stuck,
                        host_id=host_id,
                        status="OFFLINE",
                        adb_connected=False,
                        adb_state="offline",
                        model="T606",
                        product="ums9230",
                        platform="UNISOC",
                        build_display_id="V1.0",
                        last_seen=now_utc - timedelta(minutes=5),
                    ),
                    Device(
                        serial=serial_warm,
                        host_id=host_id,
                        status="ONLINE",
                        adb_connected=True,
                        adb_state="device",
                        model="T606",
                        product="ums9230",
                        platform="UNISOC",
                        build_display_id="V1.0",
                        last_seen=now_utc,
                    ),
                ]
            )
            await session.commit()

        # 在新 watcher 启动前，向 NATS KV 写入存活 PUT（延长 bucket TTL 避免重放窗口误过期）
        test_bucket_start = f"test_presence_start_{uuid.uuid4().hex[:8]}"
        await bus.jetstream.create_key_value(
            KeyValueConfig(
                bucket=test_bucket_start,
                history=1,
                ttl=30.0,
                limit_marker_ttl=60.0,
                storage=StorageType.FILE,
            )
        )
        try:
            kv_start = await bus.get_kv(test_bucket_start)
            await kv_start.put(
                device_presence_key(serial_stuck),
                _make_go_delta_bytes(serial=serial_stuck, host_id=host_id, adb_state="device"),
            )
            await kv_start.put(
                device_presence_key(serial_warm),
                _make_go_delta_bytes(serial=serial_warm, host_id=host_id, adb_state="device"),
            )
            ui_events.clear()

            cold_cache = TelemetryEdgeCache()
            watcher2 = DevicePresenceWatcher(
                bus=bus,
                session_factory=async_db_factory,
                cache=cold_cache,
                bucket=test_bucket_start,
            )
            try:
                await watcher2.start()
                await watcher2.wait_ready(timeout=5.0)
                async with async_db_factory() as session:
                    stuck_row = (
                        await session.execute(select(Device).where(Device.serial == serial_stuck))
                    ).scalar_one()
                    warm_row = (
                        await session.execute(select(Device).where(Device.serial == serial_warm))
                    ).scalar_one()
                    assert stuck_row.status == "ONLINE"
                    assert stuck_row.adb_connected is True
                    assert stuck_row.adb_state == "device"
                    assert warm_row.status == "ONLINE"

                # 启动自愈为滞留 OFFLINE 设备触发 1 次 UI 边沿事件，但不为已 ONLINE 同伴发多余事件
                healed_events = [
                    p for _r, t, p in ui_events if t == "v2.host.telemetry_edge" and p.get("serial") == serial_stuck
                ]
                warm_events = [
                    p for _r, t, p in ui_events if t == "v2.host.telemetry_edge" and p.get("serial") == serial_warm
                ]
                assert len(healed_events) == 1
                assert warm_events == []
                cached_after_start = cold_cache.get(host_id)
                assert cached_after_start is not None
                assert serial_stuck in cached_after_start.devices
                assert serial_warm in cached_after_start.devices
            finally:
                await watcher2.stop()
        finally:
            try:
                await bus.jetstream.delete_key_value(test_bucket_start)
            except Exception:
                pass
    finally:
        await watcher.stop()
        try:
            await bus.jetstream.delete_key_value(test_bucket)
        except Exception:
            pass
        await bus.close()
