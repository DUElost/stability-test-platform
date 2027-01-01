"""V2 单节点 MinIO / S3 对象存储端口单元测试与隔离容器集成测试（ADR-0076 D1）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import os
import shlex
from types import SimpleNamespace
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from minio.error import S3Error
from urllib3.exceptions import HTTPError as Urllib3HTTPError

import backend.core.object_store as object_store_mod

import httpx
import pytest
import yaml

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


def _parse_systemd_service_directives(unit_path: Path) -> dict[str, str]:
    """Parse non-comment key=value directives in [Service], joining trailing backslashes."""
    directives: dict[str, str] = {}
    in_service = False
    current_key: str | None = None
    current_parts: list[str] = []

    for raw_line in unit_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            if current_key is not None:
                directives[current_key] = " ".join(current_parts)
                current_key = None
                current_parts = []
            in_service = stripped == "[Service]"
            continue
        if not in_service:
            continue
        if current_key is not None:
            continued = stripped.endswith("\\")
            current_parts.append(stripped[:-1].strip() if continued else stripped)
            if not continued:
                directives[current_key] = " ".join(current_parts)
                current_key = None
                current_parts = []
            continue
        if "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip()
        if val.endswith("\\"):
            current_key = key
            current_parts = [val[:-1].strip()]
        else:
            directives[key] = val

    if current_key is not None:
        directives[current_key] = " ".join(current_parts)
    return directives


def test_storage_154_systemd_unit_pins_ports_and_restart_boundaries():
    repo_root = Path(__file__).resolve().parents[2]
    unit_path = repo_root / "deploy" / "storage-154" / "systemd" / "stp-object-store.service"
    directives = _parse_systemd_service_directives(unit_path)

    exec_tokens = shlex.split(directives["ExecStart"])
    assert exec_tokens[:2] == ["/usr/local/bin/weed", "mini"]

    # Explicit port pinning ensures SeaweedFS 4.57 fails closed (rc=1) instead of
    # silently auto-shifting master to :9334 / m9334 and freezing volume growth.
    for required_flag in (
        "-master.port=9333",
        "-volume.port=9340",
        "-filer.port=8888",
        "-s3.port=9000",
        "-admin.port=12535",
        "-master.garbageThreshold=0.1",
        "-admin.allowInsecureBind=false",
    ):
        assert required_flag in exec_tokens, f"Missing required weed mini flag: {required_flag}"

    # Upstream PR #11384 memory guard: never pre-set -s3.readerCacheSizeMB.
    assert not any(tok.startswith("-s3.readerCacheSizeMB") for tok in exec_tokens)
    assert directives["Environment"] == "GOMEMLIMIT=1GiB"

    # Restart & process-group termination boundaries.
    assert directives["KillMode"] == "control-group"
    assert directives["TimeoutStopSec"] == "30"
    assert directives["Restart"] == "always"
    assert directives["RestartSec"] == "5"

    # Production Samba share isolation guard (ADR-0076 D1).
    assert "/home/jxtinno" not in directives["ExecStart"]
    assert "/home/jxtinno" not in directives["ReadWritePaths"]


def test_dev_compose_v2_object_store_pins_ports_matching_systemd():
    repo_root = Path(__file__).resolve().parents[2]
    compose_path = repo_root / "deploy" / "dev" / "docker-compose.v2.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    svc = compose["services"]["object-store-v2"]
    cmd = list(svc["command"])

    for required_flag in (
        "-master.port=9333",
        "-volume.port=9340",
        "-filer.port=8888",
        "-s3.port=9000",
        "-admin.port=12535",
        "-master.garbageThreshold=0.1",
        "-admin.allowInsecureBind=false",
    ):
        assert required_flag in cmd, f"Missing required compose flag: {required_flag}"

    assert not any(str(tok).startswith("-s3.readerCacheSizeMB") for tok in cmd)
    assert svc["environment"]["GOMEMLIMIT"] == "1GiB"


def _offline_object_store_client() -> ObjectStoreClient:
    settings = ObjectStoreSettings(
        stp_v2_object_store_enabled=True,
        stp_v2_object_store_endpoint="internal-s3.invalid:9000",
        stp_v2_object_store_public_endpoint="public-s3.invalid:9000",
        stp_v2_object_store_access_key="test-access",
        stp_v2_object_store_secret_key="test-secret",
        stp_v2_object_store_secure=False,
        stp_v2_object_store_region="us-east-1",
    )
    return ObjectStoreClient(settings)


def test_presign_get_response_headers_optional_and_offline():
    client = _offline_object_store_client()
    key = "custom-artifacts/8/jobs/101/steps/s4c-freeze_4cc7f758/meminfo_heap.txt"
    plain = client.presign_get(role=ObjectRole.CUSTOM_ARTIFACT, object_key=key, ttl_seconds=300)
    plain_q = parse_qs(urlsplit(plain.url).query)
    assert "response-content-disposition" not in plain_q
    assert "X-Amz-Signature" in plain_q
    assert plain.bucket == client.bucket_for_role(ObjectRole.CUSTOM_ARTIFACT)

    disp = "attachment; filename=\"meminfo_heap.txt\""
    custom = client.presign_get(
        role=ObjectRole.CUSTOM_ARTIFACT,
        object_key=key,
        ttl_seconds=300,
        response_headers={"response-content-disposition": disp},
    )
    custom_q = parse_qs(urlsplit(custom.url).query)
    assert custom_q["response-content-disposition"] == [disp]
    assert "X-Amz-Signature" in custom_q
    assert urlsplit(custom.url).netloc == "public-s3.invalid:9000"


def _fake_s3_object(name: str, size: int = 1024, last_mod=None):
    return SimpleNamespace(
        object_name=name,
        size=size,
        etag=f'"{hashlib.sha256(name.encode()).hexdigest()[:32]}"',
        content_type="text/plain",
        last_modified=last_mod,
    )


@pytest.mark.asyncio
async def test_list_objects_bounded_truncated_cursor_and_to_thread(monkeypatch):
    client = _offline_object_store_client()
    mod_time = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)
    prefix = "custom-artifacts/8/jobs/101/steps/s4c-freeze_4cc7f758/"
    all_keys = [f"{prefix}part-{i}.txt" for i in range(6)]
    call_log = []

    def fake_list(bucket, prefix="", recursive=False, start_after=None, **_kw):
        assert bucket == client.bucket_for_role(ObjectRole.CUSTOM_ARTIFACT)
        assert recursive is True
        emitted = 0

        def _gen():
            nonlocal emitted
            # 目录占位对象必须被跳过，不占 limit 配额
            yield _fake_s3_object(f"{prefix}/", 0, mod_time)
            for k in all_keys:
                if start_after is not None and k <= start_after:
                    continue
                emitted += 1
                yield _fake_s3_object(k, 100 + emitted, mod_time)

        gen = _gen()
        call_log.append({"start_after": start_after, "counter": lambda: emitted})
        return gen

    client._admin_client = SimpleNamespace(list_objects=fake_list)
    orig_to_thread = asyncio.to_thread
    offload_names = []

    async def _spy_to_thread(fn, *args, **kwargs):
        offload_names.append(getattr(fn, "__name__", str(fn)))
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(object_store_mod.asyncio, "to_thread", _spy_to_thread)

    page1 = await client.list_objects(
        role=ObjectRole.CUSTOM_ARTIFACT,
        prefix="custom-artifacts/8/",
        limit=2,
    )
    assert "_list_objects_sync" in offload_names
    assert [m.object_key for m in page1.items] == all_keys[:2]
    assert page1.truncated is True
    assert page1.next_cursor == all_keys[1]
    # 目录占位被跳过，仅产出 3 个文件条目（limit+1）
    assert call_log[0]["counter"]() == 3
    assert page1.items[0].etag and '"' not in page1.items[0].etag
    assert page1.items[0].size_bytes == 101
    assert page1.items[0].last_modified == mod_time

    page2 = await client.list_objects(
        role=ObjectRole.CUSTOM_ARTIFACT,
        prefix="custom-artifacts/8/",
        limit=4,
        start_after=page1.next_cursor,
    )
    assert [m.object_key for m in page2.items] == all_keys[2:]
    assert page2.truncated is False
    assert page2.next_cursor is None
    assert call_log[1]["start_after"] == page1.next_cursor
    assert call_log[1]["counter"]() == 4

    # 恰好等于 limit 时不得误报 truncated
    page_exact = await client.list_objects(
        role=ObjectRole.CUSTOM_ARTIFACT,
        prefix=prefix,
        limit=6,
    )
    assert len(page_exact.items) == 6
    assert page_exact.truncated is False
    assert page_exact.next_cursor is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["s3_lazy", "urllib3_lazy", "oserror_immediate"])
async def test_list_objects_wraps_storage_failures_without_leaking_endpoint(kind):
    client = _offline_object_store_client()
    boom_msg = "connect http://10.99.99.99:9000 failed bucket=stp-custom-artifacts secret-message-payload"

    def fake_list(bucket, prefix="", recursive=False, start_after=None):
        def _gen():
            if kind == "s3_lazy":
                yield _fake_s3_object("custom-artifacts/8/a.txt")
                raise S3Error(None, "AccessDenied", boom_msg, "/bucket", "req", "host", "stp-custom-artifacts")
            if kind == "urllib3_lazy":
                yield _fake_s3_object("custom-artifacts/8/a.txt")
                raise Urllib3HTTPError(boom_msg)
            raise OSError(boom_msg)
            yield  # pragma: no cover
        return _gen()

    client._admin_client = SimpleNamespace(list_objects=fake_list)
    with pytest.raises(ObjectStoreError) as exc_info:
        await client.list_objects(
            role=ObjectRole.CUSTOM_ARTIFACT,
            prefix="custom-artifacts/8/",
            limit=10,
        )
    text = str(exc_info.value)
    assert "10.99.99.99" not in text
    assert "9000" not in text
    assert "secret-message-payload" not in text
    assert "stp-custom-artifacts" not in text
    assert "stp-custom-artifacts" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_prefix",
    ["", "/custom-artifacts/8/", "custom-artifacts/../secret/", r"custom-artifacts\8"],
)
async def test_list_objects_rejects_unsafe_prefix(bad_prefix):
    client = _offline_object_store_client()
    called = []
    client._admin_client = SimpleNamespace(list_objects=lambda *a, **k: called.append(1))
    with pytest.raises(InvalidObjectKeyError):
        await client.list_objects(
            role=ObjectRole.CUSTOM_ARTIFACT,
            prefix=bad_prefix,
            limit=10,
        )
    assert called == []
