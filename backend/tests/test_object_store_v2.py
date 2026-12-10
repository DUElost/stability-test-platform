"""V2 单节点 MinIO / S3 对象存储端口单元测试与隔离容器集成测试（ADR-0076 D1）。"""

from __future__ import annotations

import hashlib
import os
import uuid
from urllib.parse import urlsplit

import httpx
import pytest

from backend.core.object_store import (
    InvalidDigestError,
    InvalidObjectKeyError,
    ObjectRole,
    ObjectStoreClient,
    ObjectStoreError,
    validate_object_key,
    validate_sha256,
)
from backend.core.settings.v2_infra import (
    ObjectStoreSettings,
    get_object_store_settings,
    reset_v2_infra_settings_cache,
)


@pytest.fixture(autouse=True)
def _reset_object_store_v2_state():
    reset_v2_infra_settings_cache()
    yield
    reset_v2_infra_settings_cache()


def test_object_store_settings_default_disabled(monkeypatch):
    monkeypatch.delenv("STP_V2_OBJECT_STORE_ENABLED", raising=False)
    reset_v2_infra_settings_cache()
    cfg = get_object_store_settings()
    assert cfg.stp_v2_object_store_enabled is False
    assert len(cfg.managed_buckets) == 4


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "   ",
        "/runs/1/a.zst",
        "runs/1/a.zst/",
        "runs/../etc/passwd",
        "runs/1//a.zst",
        r"runs\1\a.zst",
        "runs/1/bad name.zst",
        "runs/1/bad\x00.zst",
        "a" * 513,
    ],
)
def test_validate_object_key_rejects_traversal_and_unsafe_paths(bad_key):
    with pytest.raises(InvalidObjectKeyError):
        validate_object_key(bad_key)


def test_validate_object_key_and_sha256_accept_canonical_values():
    assert validate_object_key("runs/1000/mtk/NX3_V2.1/db.fatal.01.tar.zst") == (
        "runs/1000/mtk/NX3_V2.1/db.fatal.01.tar.zst"
    )
    digest = "A" * 64
    assert validate_sha256(digest) == "a" * 64
    with pytest.raises(InvalidDigestError):
        validate_sha256("not-a-sha")


def test_object_store_requires_credentials_and_signs_against_public_endpoint():
    with pytest.raises(ObjectStoreError):
        ObjectStoreClient(ObjectStoreSettings(stp_v2_object_store_access_key="", stp_v2_object_store_secret_key=""))

    settings = ObjectStoreSettings(
        stp_v2_object_store_enabled=True,
        stp_v2_object_store_endpoint="127.0.0.1:19000",
        stp_v2_object_store_public_endpoint="storage-public.internal:9000",
        stp_v2_object_store_access_key="demo-access",
        stp_v2_object_store_secret_key="demo-secret",
        stp_v2_object_store_secure=False,
        stp_v2_object_store_region="us-east-1",
    )
    client = ObjectStoreClient(settings)
    put_grant = client.presign_put(
        role=ObjectRole.EVIDENCE,
        object_key="runs/42/mtk/BUILD1/event.tar.zst",
        ttl_seconds=300,
    )
    get_grant = client.presign_get(
        role=ObjectRole.EVIDENCE,
        object_key="runs/42/mtk/BUILD1/event.tar.zst",
        ttl_seconds=300,
    )
    assert urlsplit(put_grant.url).netloc == "storage-public.internal:9000"
    assert urlsplit(get_grant.url).netloc == "storage-public.internal:9000"
    assert put_grant.bucket == "stp-evidence"
    assert put_grant.method == "PUT"
    assert get_grant.method == "GET"


@pytest.mark.asyncio
async def test_object_store_live_s3_presigned_put_stat_get():
    """真实连接隔离 S3 对象存储服务端（SeaweedFS / RustFS）验证预签名 PUT -> stat -> GET 全链路。"""
    endpoint = os.getenv("STP_TEST_S3_ENDPOINT", "").strip()
    if not endpoint:
        pytest.skip("STP_TEST_S3_ENDPOINT not set — skipping live S3 object store integration test")

    settings = ObjectStoreSettings(
        stp_v2_object_store_enabled=True,
        stp_v2_object_store_endpoint=endpoint,
        stp_v2_object_store_public_endpoint=endpoint,
        stp_v2_object_store_access_key=os.getenv("STP_TEST_S3_ACCESS_KEY", "stp_v2_dev_admin"),
        stp_v2_object_store_secret_key=os.getenv("STP_TEST_S3_SECRET_KEY", "stp_v2_dev_secret_key"),
        stp_v2_object_store_secure=False,
    )
    client = ObjectStoreClient(settings)
    await client.ensure_buckets()
    # 幂等重跑 ensure_buckets
    assert await client.ensure_buckets() == []

    key = f"runs/999/mtk/TEST_BUILD/{uuid.uuid4().hex}.tar.zst"
    payload = b"zstd-simulated-representative-log-archive-" * 2048
    expected_sha = hashlib.sha256(payload).hexdigest()

    assert await client.stat_object(role=ObjectRole.EVIDENCE, object_key=key) is None

    put_grant = client.presign_put(role=ObjectRole.EVIDENCE, object_key=key, ttl_seconds=300)
    async with httpx.AsyncClient(timeout=15.0, trust_env=False) as http:
        put_resp = await http.put(put_grant.url, content=payload)
        assert put_resp.status_code == 200, put_resp.text

    meta = await client.stat_object(role=ObjectRole.EVIDENCE, object_key=key)
    assert meta is not None
    assert meta.size_bytes == len(payload)
    assert meta.bucket == "stp-evidence"

    get_grant = client.presign_get(role=ObjectRole.EVIDENCE, object_key=key, ttl_seconds=300)
    async with httpx.AsyncClient(timeout=15.0, trust_env=False) as http:
        get_resp = await http.get(get_grant.url)
        assert get_resp.status_code == 200
        assert hashlib.sha256(get_resp.content).hexdigest() == expected_sha

    health = await client.health_check()
    assert health["ready"] is True
    assert health["missing_buckets"] == []
