"""V2 对象存储预签名传输 API 路由与安全边界测试（ADR-0076 D1）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from typing import Optional
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.core.nats_bus as nats_bus_mod
import backend.core.object_store as object_store_mod
from backend.core.object_store import (
    ObjectRole,
    PresignedUrlGrant,
    StoredObjectMeta,
    validate_object_key,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import (
    NatsSettings,
    ObjectStoreSettings,
    reset_v2_infra_settings_cache,
)
from backend.main import fastapi_app


@pytest.fixture(autouse=True)
def _reset_v2_api_state():
    reset_v2_infra_settings_cache()
    object_store_mod.reset_object_store_for_tests()
    nats_bus_mod.reset_nats_bus_for_tests()
    yield
    reset_v2_infra_settings_cache()
    object_store_mod.reset_object_store_for_tests()
    nats_bus_mod.reset_nats_bus_for_tests()


class _FakeObjectStore:
    def __init__(self, max_upload_bytes: int = 1024 * 1024) -> None:
        self.settings = ObjectStoreSettings(
            stp_v2_object_store_enabled=True,
            stp_v2_object_store_endpoint="127.0.0.1:19000",
            stp_v2_object_store_access_key="demo",
            stp_v2_object_store_secret_key="demo",
            stp_v2_object_store_max_upload_bytes=max_upload_bytes,
        )
        self.stored: dict[tuple[str, str], StoredObjectMeta] = {}

    def bucket_for_role(self, role: ObjectRole) -> str:
        return {
            ObjectRole.FIRMWARE: "stp-firmware",
            ObjectRole.TOOL: "stp-tools",
            ObjectRole.EVIDENCE: "stp-evidence",
            ObjectRole.CUSTOM_ARTIFACT: "stp-custom-artifacts",
        }[role]

    def presign_put(
        self, *, role: ObjectRole, object_key: str, ttl_seconds: Optional[int] = None
    ) -> PresignedUrlGrant:
        safe = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        ttl = ttl_seconds or 900
        return PresignedUrlGrant(
            url=f"http://storage.internal:9000/{bucket}/{safe}?X-Amz-Signature=putsig",
            method="PUT",
            bucket=bucket,
            object_key=safe,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
            ttl_seconds=ttl,
        )

    def presign_get(
        self, *, role: ObjectRole, object_key: str, ttl_seconds: Optional[int] = None
    ) -> PresignedUrlGrant:
        safe = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        ttl = ttl_seconds or 900
        return PresignedUrlGrant(
            url=f"http://storage.internal:9000/{bucket}/{safe}?X-Amz-Signature=getsig",
            method="GET",
            bucket=bucket,
            object_key=safe,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
            ttl_seconds=ttl,
        )

    async def stat_object(self, *, role: ObjectRole, object_key: str) -> Optional[StoredObjectMeta]:
        safe = validate_object_key(object_key)
        return self.stored.get((self.bucket_for_role(role), safe))

    async def health_check(self) -> dict:
        return {
            "ready": True,
            "endpoint": "127.0.0.1:19000",
            "public_endpoint": "127.0.0.1:19000",
            "buckets": list(self.settings.managed_buckets),
            "missing_buckets": [],
        }


@pytest.fixture
def agent_headers(monkeypatch) -> dict[str, str]:
    monkeypatch.setenv("AGENT_SECRET", "test-v2-agent-secret")
    return {"X-Agent-Secret": "test-v2-agent-secret"}


def test_artifacts_v2_requires_agent_auth(monkeypatch):
    monkeypatch.setenv("AGENT_SECRET", "test-v2-agent-secret")
    client = TestClient(fastapi_app)
    resp = client.get("/api/v2/artifacts/infra-health")
    assert resp.status_code == 401


def test_artifacts_v2_returns_503_when_disabled(monkeypatch, agent_headers):
    monkeypatch.setenv("STP_V2_OBJECT_STORE_ENABLED", "0")
    reset_v2_infra_settings_cache()
    object_store_mod.reset_object_store_for_tests()

    client = TestClient(fastapi_app)
    resp = client.post(
        "/api/v2/artifacts/presign-upload",
        headers=agent_headers,
        json={
            "role": "evidence",
            "object_key": "runs/10/mtk/BUILD/evt.tar.zst",
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 1024,
            "host_id": "host-01",
            "plan_run_id": 10,
        },
    )
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "V2_OBJECT_STORE_UNAVAILABLE"


def test_artifacts_v2_full_presign_complete_download_and_guards(monkeypatch, agent_headers):
    fake = _FakeObjectStore(max_upload_bytes=10_000)
    monkeypatch.setenv("STP_V2_OBJECT_STORE_ENABLED", "1")
    reset_v2_infra_settings_cache()
    monkeypatch.setattr(object_store_mod, "_object_store", fake)

    client = TestClient(fastapi_app)

    # 1) 路径穿越 -> 400
    bad_path = client.post(
        "/api/v2/artifacts/presign-upload",
        headers=agent_headers,
        json={
            "role": "evidence",
            "object_key": "runs/10/../secret.tar.zst",
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 512,
            "host_id": "host-01",
            "plan_run_id": 10,
        },
    )
    assert bad_path.status_code == 400
    assert bad_path.json()["detail"]["code"] == "INVALID_OBJECT_KEY"

    # 2) 跨 plan_run_id 越权前缀 -> 403
    cross_run = client.post(
        "/api/v2/artifacts/presign-upload",
        headers=agent_headers,
        json={
            "role": "evidence",
            "object_key": "runs/999/mtk/BUILD/evt.tar.zst",
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 512,
            "host_id": "host-01",
            "plan_run_id": 10,
        },
    )
    assert cross_run.status_code == 403
    assert cross_run.json()["detail"]["code"] == "OBJECT_KEY_RUN_SCOPE_MISMATCH"

    # 3) 超大上传 -> 413
    too_large = client.post(
        "/api/v2/artifacts/presign-upload",
        headers=agent_headers,
        json={
            "role": "evidence",
            "object_key": "runs/10/mtk/BUILD/evt.tar.zst",
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 50_000,
            "host_id": "host-01",
            "plan_run_id": 10,
        },
    )
    assert too_large.status_code == 413

    # 4) 正常签发 PUT URL
    key = "runs/10/mtk/BUILD/evt.tar.zst"
    presign_resp = client.post(
        "/api/v2/artifacts/presign-upload",
        headers=agent_headers,
        json={
            "role": "evidence",
            "object_key": key,
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 2048,
            "host_id": "host-01",
            "plan_run_id": 10,
            "job_id": 501,
            "execution_epoch": 2,
            "lease_fencing_token": 77,
        },
    )
    assert presign_resp.status_code == 200
    body = presign_resp.json()["data"]
    assert body["bucket"] == "stp-evidence"
    assert body["method"] == "PUT"
    assert "X-Amz-Signature=putsig" in body["upload_url"]

    # 5) 未真正上传即调用 complete -> 404
    missing_resp = client.post(
        "/api/v2/artifacts/complete-upload",
        headers=agent_headers,
        json={
            "role": "evidence",
            "object_key": key,
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 2048,
            "host_id": "host-01",
            "plan_run_id": 10,
        },
    )
    assert missing_resp.status_code == 404

    # 6) 模拟已上传但大小不匹配 -> 409
    fake.stored[("stp-evidence", key)] = StoredObjectMeta(
        bucket="stp-evidence",
        object_key=key,
        size_bytes=1024,
        etag="etag-demo",
        content_type="application/zstd",
        last_modified=datetime.now(timezone.utc),
        metadata={},
    )
    mismatch_resp = client.post(
        "/api/v2/artifacts/complete-upload",
        headers=agent_headers,
        json={
            "role": "evidence",
            "object_key": key,
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 2048,
            "host_id": "host-01",
            "plan_run_id": 10,
        },
    )
    assert mismatch_resp.status_code == 409
    assert mismatch_resp.json()["detail"]["code"] == "OBJECT_SIZE_MISMATCH"

    # 7) 大小匹配 -> complete 成功 + presign-download 成功 + infra-health 正常
    fake.stored[("stp-evidence", key)] = StoredObjectMeta(
        bucket="stp-evidence",
        object_key=key,
        size_bytes=2048,
        etag="etag-ok",
        content_type="application/zstd",
        last_modified=datetime.now(timezone.utc),
        metadata={},
    )
    ok_resp = client.post(
        "/api/v2/artifacts/complete-upload",
        headers=agent_headers,
        json={
            "role": "evidence",
            "object_key": key,
            "expected_sha256": "a" * 64,
            "expected_size_bytes": 2048,
            "host_id": "host-01",
            "plan_run_id": 10,
            "zstd_verified": True,
        },
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["data"]["verified"] is True
    assert ok_resp.json()["data"]["size_bytes"] == 2048

    dl_resp = client.get(
        "/api/v2/artifacts/presign-download",
        headers=agent_headers,
        params={"role": "evidence", "object_key": key},
    )
    assert dl_resp.status_code == 200
    assert "X-Amz-Signature=getsig" in dl_resp.json()["data"]["download_url"]

    health_resp = client.get("/api/v2/artifacts/infra-health", headers=agent_headers)
    assert health_resp.status_code == 200
    assert health_resp.json()["data"]["object_store_ready"] is True


@pytest.mark.asyncio
async def test_artifacts_v2_live_api_with_s3_and_nats(monkeypatch, agent_headers):
    """端到端实测 /api/v2/artifacts/* 对接真实 S3（SeaweedFS / RustFS）+ NATS JetStream（需同时配置两项测试环境）。"""
    live_nats_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    live_s3_endpoint = os.getenv("STP_TEST_S3_ENDPOINT", "").strip()
    if not live_nats_url or not live_s3_endpoint:
        pytest.skip("STP_TEST_NATS_URL and STP_TEST_S3_ENDPOINT required for full-stack V2 API test")

    monkeypatch.setenv("STP_V2_NATS_ENABLED", "1")
    monkeypatch.setenv("STP_V2_NATS_URL", live_nats_url)
    monkeypatch.setenv("STP_V2_OBJECT_STORE_ENABLED", "1")
    monkeypatch.setenv("STP_V2_OBJECT_STORE_ENDPOINT", live_s3_endpoint)
    monkeypatch.setenv("STP_V2_OBJECT_STORE_PUBLIC_ENDPOINT", live_s3_endpoint)
    monkeypatch.setenv(
        "STP_V2_OBJECT_STORE_ACCESS_KEY",
        os.getenv("STP_TEST_S3_ACCESS_KEY", "stp_v2_dev_admin"),
    )
    monkeypatch.setenv(
        "STP_V2_OBJECT_STORE_SECRET_KEY",
        os.getenv("STP_TEST_S3_SECRET_KEY", "stp_v2_dev_secret_key"),
    )
    monkeypatch.setenv("STP_V2_OBJECT_STORE_SECURE", "0")
    reset_v2_infra_settings_cache()

    bus = await nats_bus_mod.connect_nats_bus(
        NatsSettings(stp_v2_nats_enabled=True, stp_v2_nats_url=live_nats_url)
    )
    await object_store_mod.init_object_store(
        ObjectStoreSettings(
            stp_v2_object_store_enabled=True,
            stp_v2_object_store_endpoint=live_s3_endpoint,
            stp_v2_object_store_public_endpoint=live_s3_endpoint,
            stp_v2_object_store_access_key=os.getenv("STP_TEST_S3_ACCESS_KEY", "stp_v2_dev_admin"),
            stp_v2_object_store_secret_key=os.getenv("STP_TEST_S3_SECRET_KEY", "stp_v2_dev_secret_key"),
            stp_v2_object_store_secure=False,
        )
    )
    try:
        key = f"runs/777/mtk/LIVE_E2E/{uuid.uuid4().hex}.tar.zst"
        payload = b"live-v2-e2e-artifact-bytes-" * 512
        sha = hashlib.sha256(payload).hexdigest()

        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", trust_env=False
        ) as api:
            # 1) 签发 PUT 预签名 URL
            presign_res = await api.post(
                "/api/v2/artifacts/presign-upload",
                headers=agent_headers,
                json={
                    "role": "evidence",
                    "object_key": key,
                    "expected_sha256": sha,
                    "expected_size_bytes": len(payload),
                    "host_id": "host-e2e-01",
                    "plan_run_id": 777,
                    "execution_epoch": 3,
                    "lease_fencing_token": 9001,
                },
            )
            assert presign_res.status_code == 200, presign_res.text
            put_url = presign_res.json()["data"]["upload_url"]

            # 2) Agent 直传真实对象存储
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as direct:
                put_res = await direct.put(put_url, content=payload)
                assert put_res.status_code == 200, put_res.text

            # 3) 调 complete-upload 触发 stat_object + NATS RepresentativeUploadReceipt 投递
            complete_res = await api.post(
                "/api/v2/artifacts/complete-upload",
                headers=agent_headers,
                json={
                    "role": "evidence",
                    "object_key": key,
                    "expected_sha256": sha,
                    "expected_size_bytes": len(payload),
                    "host_id": "host-e2e-01",
                    "plan_run_id": 777,
                    "execution_epoch": 3,
                    "lease_fencing_token": 9001,
                    "zstd_verified": True,
                },
            )
            assert complete_res.status_code == 200, complete_res.text
            assert complete_res.json()["data"]["verified"] is True
            assert complete_res.json()["data"]["size_bytes"] == len(payload)

            # 4) 验证 RepresentativeUploadReceipt 真已落入 NATS STP_EVENTS
            raw_msg = await bus.jetstream.get_last_msg(
                nats_bus_mod.STREAM_EVENTS,
                subject="stp.events.artifacts.evidence.completed",
            )
            env = agent_v2_pb2.Envelope()
            env.ParseFromString(raw_msg.data)
            assert env.WhichOneof("payload") == "representative_upload_receipt"
            assert env.representative_upload_receipt.object_key == key
            assert env.representative_upload_receipt.sha256 == sha
            assert env.representative_upload_receipt.execution_epoch == 3
            assert env.representative_upload_receipt.lease_fencing_token == 9001

            # 5) 签发 GET URL 并直连对象存储核验下载 SHA256
            dl_res = await api.get(
                "/api/v2/artifacts/presign-download",
                headers=agent_headers,
                params={"role": "evidence", "object_key": key},
            )
            assert dl_res.status_code == 200, dl_res.text
            get_url = dl_res.json()["data"]["download_url"]
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as direct:
                get_res = await direct.get(get_url)
                assert get_res.status_code == 200
                assert hashlib.sha256(get_res.content).hexdigest() == sha

            # 6) 核验 /api/v2/artifacts/infra-health 真实汇报双就绪
            health_res = await api.get("/api/v2/artifacts/infra-health", headers=agent_headers)
            assert health_res.status_code == 200, health_res.text
            hdata = health_res.json()["data"]
            assert hdata["nats_ready"] is True
            assert hdata["object_store_ready"] is True
            assert hdata["nats"]["jetstream_ready"] is True
            assert hdata["object_store"]["missing_buckets"] == []
    finally:
        object_store_mod.close_object_store()
        await nats_bus_mod.close_nats_bus()
