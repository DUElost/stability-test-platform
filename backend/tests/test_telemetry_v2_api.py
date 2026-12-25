"""V2 心跳 KV 卸载与零同步 RPC 准入评估 API 路由测试（ADR-0074 D3 & D4）。"""

from __future__ import annotations

import os

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.core.database import normalize_async_database_url
import backend.core.nats_bus as nats_bus_mod
from backend.core.settings.v2_infra import reset_v2_infra_settings_cache
from backend.main import fastapi_app
import backend.services.telemetry_kv as telemetry_kv_mod


class _FakeNatsBus:
    def __init__(self) -> None:
        self.is_connected = True
        self.kv: dict[str, dict[str, bytes]] = {
            nats_bus_mod.KV_DEVICE_PRESENCE: {},
            nats_bus_mod.KV_HOST_CAPABILITIES: {},
        }
        self.core_events: list[tuple[str, bytes]] = []

    async def kv_put(self, bucket: str, key: str, value: bytes) -> int:
        self.kv.setdefault(bucket, {})[key] = value
        return len(self.kv[bucket])

    async def kv_get(self, bucket: str, key: str) -> bytes | None:
        return self.kv.get(bucket, {}).get(key)

    async def publish_core(self, subject: str, payload: bytes) -> None:
        self.core_events.append((subject, payload))


@pytest.fixture(autouse=True)
def _reset_v2_telemetry_api_state():
    reset_v2_infra_settings_cache()
    nats_bus_mod.reset_nats_bus_for_tests()
    telemetry_kv_mod.reset_telemetry_edge_cache_for_tests()
    yield
    reset_v2_infra_settings_cache()
    nats_bus_mod.reset_nats_bus_for_tests()
    telemetry_kv_mod.reset_telemetry_edge_cache_for_tests()


@pytest.fixture
def agent_headers(monkeypatch) -> dict[str, str]:
    monkeypatch.setenv("AGENT_SECRET", "test-v2-telemetry-secret")
    return {"X-Agent-Secret": "test-v2-telemetry-secret"}


def test_v2_telemetry_and_admission_routes_require_agent_auth(monkeypatch):
    monkeypatch.setenv("AGENT_SECRET", "test-v2-telemetry-secret")
    client = TestClient(fastapi_app)
    assert client.get("/api/v2/telemetry/hosts/host-1/presence").status_code == 401
    # #4596：/api/v2/* 非安全方法先过 CSRFOriginMiddleware；带白名单 Origin 才能
    # 到达鉴权依赖（无 agent secret → 401 而非 403）。
    assert (
        client.post(
            "/api/v2/admission/evaluate/1",
            headers={"Origin": "http://localhost:5173"},
        ).status_code
        == 401
    )


def test_v2_telemetry_and_admission_routes_return_503_when_disabled(monkeypatch, agent_headers):
    monkeypatch.setenv("STP_V2_TELEMETRY_KV_ENABLED", "0")
    monkeypatch.setenv("STP_V2_ADMISSION_ENABLED", "0")
    reset_v2_infra_settings_cache()

    client = TestClient(fastapi_app)
    r1 = client.post(
        "/api/v2/telemetry/heartbeat",
        headers=agent_headers,
        json={"host_id": "host-1", "devices": []},
    )
    assert r1.status_code == 503
    assert r1.json()["detail"]["code"] == "V2_TELEMETRY_KV_DISABLED"

    r2 = client.post("/api/v2/admission/evaluate/1", headers=agent_headers)
    assert r2.status_code == 503
    assert r2.json()["detail"]["code"] == "V2_ADMISSION_DISABLED"


@pytest.mark.asyncio
async def test_v2_telemetry_api_roundtrip_writes_kv_and_suppresses_steady_pg(
    monkeypatch, agent_headers, db_session  # noqa: ARG001
):
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    fake_bus = _FakeNatsBus()
    monkeypatch.setenv("STP_V2_NATS_ENABLED", "1")
    monkeypatch.setenv("STP_V2_TELEMETRY_KV_ENABLED", "1")
    reset_v2_infra_settings_cache()
    monkeypatch.setattr(nats_bus_mod, "_nats_bus", fake_bus)
    monkeypatch.setattr(telemetry_kv_mod, "AsyncSessionLocal", factory)

    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", trust_env=False
        ) as client:
            hb_payload = {
                "host_id": "host-api-1",
                "host_ip": "198.51.100.77",
                "agent_instance_id": "inst-api-1",
                "cpu_percent": 15.0,
                "memory_percent": 32.0,
                "hdd_free_gb": 500,
                "devices": [
                    {
                        "serial": "API-DEV-01",
                        "adb_state": "device",
                        "adb_connected": True,
                        "model": "NX3",
                        "platform": "MTK",
                        "build_version": "B2",
                        "battery_level": 91,
                        "temperature_c": 33.2,
                    }
                ],
            }
            r1 = await client.post("/api/v2/telemetry/heartbeat", headers=agent_headers, json=hb_payload)
            assert r1.status_code == 200, r1.text
            assert r1.json()["data"]["pg_write_performed"] is True

            # 第二拍仅电量波动 -> 零 PG 写
            hb_payload["devices"][0]["battery_level"] = 89
            r2 = await client.post("/api/v2/telemetry/heartbeat", headers=agent_headers, json=hb_payload)
            assert r2.status_code == 200, r2.text
            assert r2.json()["data"]["pg_write_performed"] is False
            assert r2.json()["data"]["edges_detected"] == []

            # 能力声明接口 -> 写入 KV_HOST_CAPABILITIES
            r_cap = await client.post(
                "/api/v2/telemetry/capabilities",
                headers=agent_headers,
                json={
                    "host_id": "host-api-1",
                    "agent_version": "2.0.0",
                    "capabilities": ["vbus_flash"],
                    "installed_packages": [
                        {"name": "monkey_start", "version": "2.0.0", "kind": "script", "sha256": "a" * 64}
                    ],
                },
            )
            assert r_cap.status_code == 200, r_cap.text
            assert r_cap.json()["data"]["stale"] is False

            # 查询实时在线快照（零 PG 查询，直读 NATS KV）
            r_pres = await client.get("/api/v2/telemetry/hosts/host-api-1/presence", headers=agent_headers)
            assert r_pres.status_code == 200, r_pres.text
            pdata = r_pres.json()["data"]
            assert pdata["present"] is True
            assert pdata["devices"][0]["battery_level"] == 89
            assert pdata["capabilities"]["agent_version"] == "2.0.0"
    finally:
        await engine.dispose()
