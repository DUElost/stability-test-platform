"""V2 NATS JetStream 核心端口单元测试与隔离容器集成测试（ADR-0074 D1）。"""

from __future__ import annotations

import os
import uuid

import pytest
from nats.js.api import RetentionPolicy

from backend.core.nats_bus import (
    ALL_KV_BUCKETS,
    ALL_STREAMS,
    KV_DEVICE_PRESENCE,
    KV_HOST_CAPABILITIES,
    NatsBus,
    NatsBusError,
    STREAM_EVENTS,
    STREAM_JOBS,
    build_default_topology,
    get_nats_bus,
    is_nats_enabled,
    is_nats_ready,
    redact_nats_url,
    reset_nats_bus_for_tests,
)
from backend.core.settings.v2_infra import (
    NatsSettings,
    get_nats_settings,
    reset_v2_infra_settings_cache,
)


@pytest.fixture(autouse=True)
def _reset_nats_v2_state():
    reset_v2_infra_settings_cache()
    reset_nats_bus_for_tests()
    yield
    reset_v2_infra_settings_cache()
    reset_nats_bus_for_tests()


def test_nats_settings_default_disabled(monkeypatch):
    monkeypatch.delenv("STP_V2_NATS_ENABLED", raising=False)
    reset_v2_infra_settings_cache()
    cfg = get_nats_settings()
    assert cfg.stp_v2_nats_enabled is False
    assert is_nats_enabled() is False


def test_redact_nats_url_strips_embedded_credentials():
    assert redact_nats_url("nats://user:supersecret@127.0.0.1:4222") == "nats://***@127.0.0.1:4222"
    assert redact_nats_url("nats://127.0.0.1:4222") == "nats://127.0.0.1:4222"


def test_build_default_topology_matches_adr0074_spec():
    settings = NatsSettings(
        stp_v2_nats_enabled=True,
        stp_v2_nats_kv_presence_ttl_seconds=60,
        stp_v2_nats_stream_max_bytes=128 * 1024 * 1024,
    )
    topo = build_default_topology(settings)
    stream_map = {s.name: s for s in topo.streams}
    kv_map = {k.bucket: k for k in topo.kv_buckets}

    assert tuple(stream_map.keys()) == ALL_STREAMS
    assert tuple(kv_map.keys()) == ALL_KV_BUCKETS
    assert stream_map[STREAM_JOBS].retention == RetentionPolicy.WORK_QUEUE
    assert stream_map[STREAM_EVENTS].max_bytes == 128 * 1024 * 1024
    assert kv_map[KV_DEVICE_PRESENCE].ttl == 60.0
    assert kv_map[KV_DEVICE_PRESENCE].limit_marker_ttl is not None
    assert kv_map[KV_DEVICE_PRESENCE].limit_marker_ttl >= 240.0


@pytest.mark.asyncio
async def test_disconnected_bus_guards():
    reset_nats_bus_for_tests()
    assert is_nats_ready() is False
    with pytest.raises(NatsBusError):
        get_nats_bus()

    bus = NatsBus(NatsSettings(stp_v2_nats_url="nats://127.0.0.1:14222"))
    health = await bus.health_check()
    assert health["connected"] is False
    assert health["jetstream_ready"] is False


@pytest.mark.asyncio
async def test_nats_bus_live_jetstream_roundtrip():
    """真实连接隔离 NATS JetStream（设置 STP_TEST_NATS_URL 时自动执行）。"""
    live_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if not live_url:
        pytest.skip("STP_TEST_NATS_URL not set — skipping live NATS JetStream integration test")

    settings = NatsSettings(
        stp_v2_nats_enabled=True,
        stp_v2_nats_url=live_url,
        stp_v2_nats_kv_presence_ttl_seconds=30,
        stp_v2_nats_stream_max_bytes=64 * 1024 * 1024,
    )
    bus = NatsBus(settings)
    await bus.connect(ensure_topology=True)
    try:
        # 幂等重跑 ensure_topology 必须零报错，且 KV_device_presence 启用 ADR-43 delete marker
        await bus.ensure_topology()
        si = await bus.jetstream.stream_info(f"KV_{KV_DEVICE_PRESENCE}")
        assert si.config.allow_msg_ttl is True
        assert si.config.subject_delete_marker_ttl is not None
        assert si.config.subject_delete_marker_ttl > 0

        msg_id = f"test-{uuid.uuid4().hex}"
        ack1 = await bus.publish_jetstream("stp.events.test.ping", b"hello-v2", msg_id=msg_id)
        ack2 = await bus.publish_jetstream("stp.events.test.ping", b"hello-v2", msg_id=msg_id)
        assert ack1.stream == STREAM_EVENTS
        assert ack2.duplicate is True

        kv_key = f"host-{uuid.uuid4().hex[:8]}"
        await bus.kv_put(KV_HOST_CAPABILITIES, kv_key, b'{"agent":"2.0.0"}')
        val = await bus.kv_get(KV_HOST_CAPABILITIES, kv_key)
        assert val == b'{"agent":"2.0.0"}'
        assert kv_key in await bus.kv_keys(KV_HOST_CAPABILITIES)
        await bus.kv_delete(KV_HOST_CAPABILITIES, kv_key)
        assert await bus.kv_get(KV_HOST_CAPABILITIES, kv_key) is None

        health = await bus.health_check()
        assert health["connected"] is True
        assert health["jetstream_ready"] is True
        assert health["streams"] >= len(ALL_STREAMS)
    finally:
        await bus.close()
        assert bus.is_connected is False
