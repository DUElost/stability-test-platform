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
from backend.core.settings.v2_infra import (
    NatsSettings,
    reset_v2_infra_settings_cache,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import LeaseStatus, LeaseType
from backend.models.host import Device, Host
from backend.services.inventory_status import effective_host_status
from backend.services.telemetry_kv import (
    DevicePresenceWatcher,
    TelemetryEdgeCache,
    decode_kv_segment,
    device_presence_key,
    encode_kv_segment,
    ingest_host_telemetry_v2,
    mark_device_offline_on_kv_expiry,
    publish_host_capabilities,
    read_host_capabilities,
    read_host_presence,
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
