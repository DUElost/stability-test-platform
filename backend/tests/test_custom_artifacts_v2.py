"""V2-S6 U2（#4769）：4C 自定义产物用户态只读 API、上传 WS 推送与 4C 监控聚合测试。

覆盖：
- GET /api/v2/plan-runs/{id}/custom-artifacts 全状态码/开关/降级脱敏/越权/分页分支；
- GET /api/v2/plan-runs/{id}/custom-artifacts/download-url 全状态码/围栏/脱敏/Content-Disposition；
- verify_completed_upload 对 CUSTOM_ARTIFACT 推送 v2.custom_artifact.uploaded（故障不阻断）；
- build_plan_run_live_state 对 custom_4c 强类型合并与共享向量解析。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit
import uuid

from fastapi import FastAPI
import httpx
from minio.error import S3Error
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from backend.api.routes.auth import get_current_active_user_async
from backend.api.routes.monitoring_v2 import router as monitoring_v2_router
from backend.api.schemas.artifacts_v2 import CompleteUploadRequest
from backend.api.schemas.monitoring_v2 import Custom4CJobSummaryOut, JobLiveStateOut
import backend.core.nats_bus as nats_bus_mod
from backend.core.database import get_async_db, normalize_async_database_url
from backend.core.object_store import (
    ObjectRole,
    ObjectStoreClient,
    ObjectStoreError,
    StoredObjectMeta,
)
from backend.core.settings.v2_infra import ObjectStoreSettings, reset_v2_infra_settings_cache
from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.realtime.event_hub import reset_event_hub_for_tests
import backend.services.artifact_store_v2 as artifact_store_mod
from backend.services.artifact_store_v2 import PresignedDownloadDetail, verify_completed_upload
import backend.services.monitoring_v2 as monitoring_v2_mod
from backend.services.monitoring_v2 import (
    build_plan_run_live_state,
    issue_plan_run_custom_artifact_download_url,
)

_INTERNAL_S3_IP = "10.77.88.99"
_BUCKET_NAME = "ut-secret-bucket-4c"
_STEP_KEY = "s4c-freeze_4cc7f758"
_FIXED_MOD_TIME = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)



_PRIVATE_IP_RE = re.compile(
    r"(?<![\w.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\w.])"
)


def _assert_no_private_ip(text: str) -> None:
    assert _PRIVATE_IP_RE.search(text) is None


@pytest.fixture(autouse=True)
def _reset_state():
    reset_v2_infra_settings_cache()
    reset_event_hub_for_tests()
    nats_bus_mod.reset_nats_bus_for_tests()
    yield
    reset_v2_infra_settings_cache()
    reset_event_hub_for_tests()
    nats_bus_mod.reset_nats_bus_for_tests()


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


class _FakeS3Admin:
    """模拟 MinIO 底层同步 SDK（惰性生成器抛错与 stat_object 行为贴合真实端口）。"""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.list_error: Optional[Exception] = None
        self.stat_error: Optional[Exception] = None
        self.list_calls: list[dict[str, Any]] = []
        self.stat_calls: list[dict[str, Any]] = []

    def list_objects(self, bucket: str, prefix: str = "", recursive: bool = False, start_after: Optional[str] = None):
        self.list_calls.append({
            "bucket": bucket, "prefix": prefix,
            "recursive": recursive, "start_after": start_after,
        })

        def _gen():
            if self.list_error is not None:
                raise self.list_error
            for k in sorted(self.blobs):
                if not k.startswith(prefix):
                    continue
                if start_after is not None and k <= start_after:
                    continue
                data = self.blobs[k]
                yield SimpleNamespace(
                    object_name=k, size=len(data), etag=f'"{len(data):032x}"',
                    content_type="application/octet-stream", last_modified=_FIXED_MOD_TIME,
                )

        return _gen()

    def stat_object(self, bucket: str, key: str):
        self.stat_calls.append({"bucket": bucket, "key": key})
        if self.stat_error is not None:
            raise self.stat_error
        data = self.blobs.get(key)
        if data is None:
            raise S3Error(None, "NoSuchKey", "The specified key does not exist.", key, "req-id", "host-id")
        return SimpleNamespace(
            size=len(data), etag='"etag-meta-1"', content_type="application/octet-stream",
            metadata={}, last_modified=_FIXED_MOD_TIME,
        )


@pytest.fixture
def s3_env(monkeypatch, async_db_factory):
    settings = ObjectStoreSettings(
        stp_v2_object_store_enabled=True,
        stp_v2_object_store_endpoint=f"{_INTERNAL_S3_IP}:9000",
        stp_v2_object_store_public_endpoint="files.public.example.invalid:8443",
        stp_v2_object_store_access_key="ut-access-key",
        stp_v2_object_store_secret_key="ut-secret-key",
        stp_v2_object_store_secure=False,
        stp_v2_object_store_region="us-east-1",
        stp_v2_object_store_bucket_custom_artifacts=_BUCKET_NAME,
    )
    client = ObjectStoreClient(settings)
    admin = _FakeS3Admin()
    client._admin_client = admin
    monkeypatch.setattr(monitoring_v2_mod, "get_object_store", lambda: client)
    return SimpleNamespace(client=client, admin=admin, factory=async_db_factory)


def _set_switches(monkeypatch, *, v2: bool, obj_store: bool) -> None:
    for key in (
        "STP_V2_NATS_ENABLED",
        "STP_V2_OBJECT_STORE_ENABLED",
        "STP_V2_TELEMETRY_KV_ENABLED",
        "STP_V2_ADMISSION_ENABLED",
        "STP_V2_WS_ENABLED",
        "STP_V2_LOG_FUNNEL_ENABLED",
    ):
        monkeypatch.setenv(key, "0")
    if v2:
        monkeypatch.setenv("STP_V2_ADMISSION_ENABLED", "1")
    if obj_store:
        monkeypatch.setenv("STP_V2_OBJECT_STORE_ENABLED", "1")
    reset_v2_infra_settings_cache()


def _build_app(factory, *, role: str = "user") -> FastAPI:
    app = FastAPI()
    app.include_router(monitoring_v2_router)

    async def _override_async_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_db] = _override_async_db
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(
        id=7 if role == "user" else 1, username=f"qa_{role}", role=role, is_active=True
    )
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def _seed_run(factory, *, status: str = PlanRunStatus.RUNNING.value) -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        plan = Plan(name=f"ca-{uuid.uuid4().hex[:8]}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()
        run = PlanRun(
            plan_id=int(plan.id), status=status, run_type="MANUAL", chain_role="root",
            chain_index=0, plan_snapshot={"plan": {"name": "ca"}, "steps": []},
            run_context={"execution_engine": "v2"}, started_at=now, total_job_count=0,
        )
        session.add(run)
        await session.commit()
        return int(plan.id), int(run.id)


async def _seed_job(factory, *, plan_id: int, plan_run_id: int, job_status: str = JobStatus.RUNNING.value) -> int:
    now = datetime.now(timezone.utc)
    host_id = f"host-ca-{uuid.uuid4().hex[:8]}"
    async with factory() as session:
        session.add(Host(
            id=host_id, hostname=host_id, status="ONLINE",
            ip_address="198.51.100.77", last_heartbeat=now,
        ))
        device = Device(
            serial=f"SER-{uuid.uuid4().hex[:10]}", host_id=host_id, model="NX3",
            platform="MTK", status="BUSY", adb_connected=True, adb_state="device",
            lease_generation=1, last_seen=now,
        )
        session.add(device)
        await session.flush()
        job = JobInstance(
            plan_run_id=plan_run_id, plan_id=plan_id, device_id=int(device.id),
            host_id=host_id, status=job_status,
            pipeline_def={"lifecycle": {"init": [], "patrol": [], "teardown": []}},
        )
        session.add(job)
        await session.commit()
        return int(job.id)


def _art_key(run_id: int, job_id: int, filename: str, step_key: str = _STEP_KEY) -> str:
    return f"custom-artifacts/{run_id}/jobs/{job_id}/steps/{step_key}/{filename}"


# ── 1. GET /custom-artifacts ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("v2,obj_store", [(False, False), (True, False)])
async def test_list_switch_off_returns_200_disabled_and_zero_s3(
    monkeypatch, s3_env, v2, obj_store
):
    _set_switches(monkeypatch, v2=v2, obj_store=obj_store)
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get("/api/v2/plan-runs/999999/custom-artifacts")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["v2_enabled"] is False
    assert data["items"] == []
    assert data["truncated"] is False
    assert data["next_cursor"] is None
    assert data["degraded"] is False
    assert s3_env.admin.list_calls == []
    assert s3_env.admin.stat_calls == []


@pytest.mark.asyncio
async def test_list_missing_plan_run_404(monkeypatch, s3_env):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get("/api/v2/plan-runs/987654/custom-artifacts")
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"]["code"] == "V2_PLAN_RUN_NOT_FOUND"
    assert s3_env.admin.list_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    {"limit": 0}, {"limit": 501}, {"job_id": 0}, {"job_id": -1}, {"cursor": "x" * 513},
])
async def test_list_invalid_params_422(monkeypatch, s3_env, query):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(f"/api/v2/plan-runs/{rid}/custom-artifacts", params=query)
    assert resp.status_code == 422, resp.text
    assert s3_env.admin.list_calls == []


@pytest.mark.asyncio
async def test_list_job_id_must_belong_to_plan_run(monkeypatch, s3_env):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    pid_a, rid_a = await _seed_run(s3_env.factory)
    pid_b, rid_b = await _seed_run(s3_env.factory)
    job_b = await _seed_job(s3_env.factory, plan_id=pid_b, plan_run_id=rid_b)
    job_a = await _seed_job(s3_env.factory, plan_id=pid_a, plan_run_id=rid_a)

    s3_env.admin.blobs[_art_key(rid_a, job_a, "a.txt")] = b"12345"
    s3_env.admin.blobs[_art_key(rid_b, job_b, "b.txt")] = b"1234567890"

    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        cross = await client.get(
            f"/api/v2/plan-runs/{rid_a}/custom-artifacts", params={"job_id": job_b},
        )
        missing = await client.get(
            f"/api/v2/plan-runs/{rid_a}/custom-artifacts", params={"job_id": 987654},
        )
        scoped = await client.get(
            f"/api/v2/plan-runs/{rid_a}/custom-artifacts", params={"job_id": job_a},
        )

    assert cross.status_code == 404
    assert cross.json()["detail"]["code"] == "V2_JOB_NOT_FOUND"
    assert missing.status_code == 404
    assert s3_env.admin.list_calls == [
        {
            "bucket": _BUCKET_NAME,
            "prefix": f"custom-artifacts/{rid_a}/jobs/{job_a}/",
            "recursive": True,
            "start_after": None,
        }
    ]
    items = scoped.json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["job_id"] == job_a
    assert items[0]["filename"] == "a.txt"


@pytest.mark.asyncio
async def test_list_non_admin_normal_fields_prefix_isolation_and_no_topology(monkeypatch, s3_env):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    pid_a, rid_a = await _seed_run(s3_env.factory)
    _pid_b, rid_b = await _seed_run(s3_env.factory)
    job_id = await _seed_job(s3_env.factory, plan_id=pid_a, plan_run_id=rid_a)

    k1 = _art_key(rid_a, job_id, "meminfo_heap.txt")
    k2 = _art_key(rid_a, job_id, "recovery.jsonl")
    k_sub = f"custom-artifacts/{rid_a}/jobs/{job_id}/steps/{_STEP_KEY}/sub/heap2.txt"
    s3_env.admin.blobs[k1] = b"a" * 128
    s3_env.admin.blobs[k2] = b"b" * 256
    s3_env.admin.blobs[k_sub] = b"c" * 512
    # 另一次 run 的对象不得串入
    s3_env.admin.blobs[_art_key(rid_b, job_id, "other.txt")] = b"other-run"

    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(f"/api/v2/plan-runs/{rid_a}/custom-artifacts")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["v2_enabled"] is True
    assert data["plan_run_id"] == rid_a
    assert data["degraded"] is False
    assert data["degraded_code"] is None
    assert data["truncated"] is False
    assert data["next_cursor"] is None
    assert len(data["items"]) == 3

    expected_keys = {"object_key", "filename", "job_id", "step_key", "rel_path", "size_bytes", "last_modified", "etag"}
    for item in data["items"]:
        assert set(item.keys()) == expected_keys
        assert item["job_id"] == job_id
        assert item["step_key"] == _STEP_KEY
        assert item["object_key"].startswith(f"custom-artifacts/{rid_a}/")
        assert item["size_bytes"] in (128, 256, 512)
        assert isinstance(item["last_modified"], str) and item["last_modified"]
        assert item["etag"] == f"{item['size_bytes']:032x}"
    by_name = {i["filename"]: i for i in data["items"]}
    assert by_name["recovery.jsonl"]["rel_path"] == "recovery.jsonl"
    assert by_name["meminfo_heap.txt"]["size_bytes"] == 128
    assert by_name["heap2.txt"]["rel_path"] == "sub/heap2.txt"
    rel_paths = sorted(i["rel_path"] for i in data["items"])
    assert rel_paths == ["meminfo_heap.txt", "recovery.jsonl", "sub/heap2.txt"]

    assert _BUCKET_NAME not in resp.text
    assert _INTERNAL_S3_IP not in resp.text
    assert "9000" not in resp.text
    _assert_no_private_ip(resp.text)


@pytest.mark.asyncio
async def test_list_pagination_cursor_truncated_end_to_end(monkeypatch, s3_env):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    all_expected = [f"custom-artifacts/{rid}/f{i:02d}.txt" for i in range(5)]
    for k in all_expected:
        s3_env.admin.blobs[k] = b"x" * 10

    app = _build_app(s3_env.factory, role="user")
    seen: list[str] = []
    cursor = None
    async with _client(app) as client:
        for expected_trunc in (True, True, False):
            params: dict[str, Any] = {"limit": 2}
            if cursor is not None:
                params["cursor"] = cursor
            resp = await client.get(f"/api/v2/plan-runs/{rid}/custom-artifacts", params=params)
            assert resp.status_code == 200, resp.text
            d = resp.json()["data"]
            assert d["truncated"] is expected_trunc
            if expected_trunc:
                assert len(d["items"]) == 2
                assert d["next_cursor"] == d["items"][-1]["object_key"]
            else:
                assert len(d["items"]) == 1
                assert d["next_cursor"] is None
            seen.extend(i["object_key"] for i in d["items"])
            cursor = d["next_cursor"]

    assert seen == all_expected
    assert len(s3_env.admin.list_calls) == 3
    assert s3_env.admin.list_calls[0]["start_after"] is None
    assert s3_env.admin.list_calls[1]["start_after"] == all_expected[1]
    assert s3_env.admin.list_calls[2]["start_after"] == all_expected[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_factory", [
    lambda: S3Error(None, "AccessDenied", f"denied endpoint http://{_INTERNAL_S3_IP}:9000 bucket={_BUCKET_NAME} secretmsg", "/x", "r", "h"),
    lambda: Urllib3HTTPError(f"MaxRetryError at {_INTERNAL_S3_IP}:9000 leaky-detail"),
    lambda: OSError(f"dial tcp {_INTERNAL_S3_IP}:9000 connection refused leaky-detail"),
])
async def test_list_s3_exception_returns_200_degraded_sanitized(monkeypatch, s3_env, exc_factory):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    s3_env.admin.list_error = exc_factory()

    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(f"/api/v2/plan-runs/{rid}/custom-artifacts")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["v2_enabled"] is True
    assert data["degraded"] is True
    assert data["degraded_code"] == "V2_OBJECT_STORE_UNAVAILABLE"
    assert data["items"] == []
    assert data["truncated"] is False
    for needle in (_INTERNAL_S3_IP, "9000", _BUCKET_NAME, "leaky-detail", "secretmsg", "MaxRetryError", "AccessDenied"):
        assert needle not in resp.text, needle


@pytest.mark.asyncio
async def test_list_uninitialised_store_returns_200_degraded(monkeypatch, s3_env):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)

    def _raise_store():
        raise ObjectStoreError(f"Object store not initialised at {_INTERNAL_S3_IP}:9000")

    monkeypatch.setattr(monitoring_v2_mod, "get_object_store", _raise_store)
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(f"/api/v2/plan-runs/{rid}/custom-artifacts")
    assert resp.status_code == 200
    assert resp.json()["data"]["degraded"] is True
    assert resp.json()["data"]["degraded_code"] == "V2_OBJECT_STORE_UNAVAILABLE"
    assert _INTERNAL_S3_IP not in resp.text and "9000" not in resp.text


# ── 2. GET /custom-artifacts/download-url ────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("v2,obj_store", [(False, False), (True, False)])
async def test_download_switch_off_returns_503_sanitized_and_zero_s3(
    monkeypatch, s3_env, v2, obj_store
):
    _set_switches(monkeypatch, v2=v2, obj_store=obj_store)
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(
            "/api/v2/plan-runs/1/custom-artifacts/download-url",
            params={"object_key": "custom-artifacts/1/jobs/1/a.txt"},
        )
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"]["code"] == "V2_OBJECT_STORE_UNAVAILABLE"
    assert _INTERNAL_S3_IP not in resp.text and _BUCKET_NAME not in resp.text
    assert s3_env.admin.stat_calls == []


@pytest.mark.asyncio
async def test_download_missing_plan_run_404(monkeypatch, s3_env):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(
            "/api/v2/plan-runs/888888/custom-artifacts/download-url",
            params={"object_key": "custom-artifacts/888888/jobs/1/a.txt"},
        )
    assert resp.status_code == 404
    assert s3_env.admin.stat_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("object_key,expected_status,expected_code", [
    ("custom-artifacts/../escape.txt", 400, "INVALID_OBJECT_KEY"),
    ("custom-artifacts//double.txt", 400, "INVALID_OBJECT_KEY"),
    ("", 400, "INVALID_OBJECT_KEY"),
    ("runs/8/evidence.tar.zst", 403, "OBJECT_KEY_PREFIX_FORBIDDEN"),
    ("custom-artifacts2/8/jobs/1/a.txt", 403, "OBJECT_KEY_PREFIX_FORBIDDEN"),
    ("custom-artifacts/99999999/jobs/1/steps/a_12345678/a.txt", 403, "OBJECT_KEY_RUN_SCOPE_MISMATCH"),
])
async def test_download_key_fences_rejected_before_s3(
    monkeypatch, s3_env, object_key, expected_status, expected_code
):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    # 若跨 run 键替换为本 run 仍可测通；固定用 rid+1 保证必跨 run
    if object_key.startswith("custom-artifacts/99999999/"):
        object_key = f"custom-artifacts/{rid + 100}/jobs/1/steps/a_12345678/a.txt"
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(
            f"/api/v2/plan-runs/{rid}/custom-artifacts/download-url",
            params={"object_key": object_key},
        )
    assert resp.status_code == expected_status, resp.text
    assert resp.json()["detail"]["code"] == expected_code
    assert s3_env.admin.stat_calls == []
    assert _BUCKET_NAME not in resp.text and _INTERNAL_S3_IP not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [
    {"ttl_seconds": 59, "object_key": "custom-artifacts/1/a.txt"},
    {"ttl_seconds": 901, "object_key": "custom-artifacts/1/a.txt"},
    {"ttl_seconds": 300},
])
async def test_download_invalid_query_params_422(monkeypatch, s3_env, params):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(f"/api/v2/plan-runs/{rid}/custom-artifacts/download-url", params=params)
    assert resp.status_code == 422, resp.text
    assert s3_env.admin.stat_calls == []


@pytest.mark.asyncio
async def test_download_object_stat_none_404_no_bucket_leak(monkeypatch, s3_env):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    key = _art_key(rid, 101, "missing.txt")
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(
            f"/api/v2/plan-runs/{rid}/custom-artifacts/download-url",
            params={"object_key": key},
        )
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"]["code"] == "OBJECT_NOT_FOUND"
    assert _BUCKET_NAME not in resp.text and _INTERNAL_S3_IP not in resp.text


@pytest.mark.asyncio
async def test_download_s3_exception_503_fixed_sanitized(monkeypatch, s3_env):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    key = _art_key(rid, 101, "heap.hprof")
    s3_env.admin.stat_error = OSError(
        f"connect tcp {_INTERNAL_S3_IP}:9000 timeout: very-secret-internal-str-exc bucket={_BUCKET_NAME}"
    )
    app = _build_app(s3_env.factory, role="user")
    async with _client(app) as client:
        resp = await client.get(
            f"/api/v2/plan-runs/{rid}/custom-artifacts/download-url",
            params={"object_key": key},
        )
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == {
        "code": "V2_OBJECT_STORE_UNAVAILABLE",
        "message": "object store is temporarily unavailable",
    }
    for needle in (_INTERNAL_S3_IP, "9000", _BUCKET_NAME, "very-secret-internal-str-exc", "timeout"):
        assert needle not in resp.text, needle


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "admin"])
async def test_download_happy_non_admin_and_admin_single_stat_and_disposition(monkeypatch, s3_env, role):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    fname = "leak_system_123.hprof"
    key = _art_key(rid, 101, fname)
    payload = b"H" * 4096
    s3_env.admin.blobs[key] = payload

    app = _build_app(s3_env.factory, role=role)
    async with _client(app) as client:
        resp = await client.get(
            f"/api/v2/plan-runs/{rid}/custom-artifacts/download-url",
            params={"object_key": key},
        )
        resp_custom_ttl = await client.get(
            f"/api/v2/plan-runs/{rid}/custom-artifacts/download-url",
            params={"object_key": key, "ttl_seconds": 120},
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert set(data.keys()) == {
        "download_url", "object_key", "filename", "size_bytes", "expires_at", "ttl_seconds",
    }
    assert data["object_key"] == key
    assert data["filename"] == fname
    assert data["size_bytes"] == 4096
    assert data["ttl_seconds"] == 300
    exp = datetime.fromisoformat(data["expires_at"])
    assert exp.tzinfo is not None

    q = parse_qs(urlsplit(data["download_url"]).query)
    assert q["response-content-disposition"] == [f'attachment; filename="{fname}"']
    assert "X-Amz-Signature" in q
    assert urlsplit(data["download_url"]).netloc == "files.public.example.invalid:8443"
    # 两次请求各仅一次 stat_object（无重复 stat）
    assert len(s3_env.admin.stat_calls) == 2

    assert resp_custom_ttl.status_code == 200
    d2 = resp_custom_ttl.json()["data"]
    assert d2["ttl_seconds"] == 120
    q2 = parse_qs(urlsplit(d2["download_url"]).query)
    assert int(q2["X-Amz-Expires"][0]) == 120


@pytest.mark.asyncio
async def test_download_filename_content_disposition_header_injection_scrubbed(
    monkeypatch, s3_env, db_session,
):
    _set_switches(monkeypatch, v2=True, obj_store=True)
    _pid, rid = await _seed_run(s3_env.factory)
    captured: dict[str, Any] = {}

    async def _fake_detail(**kwargs):
        captured.update(kwargs)
        return PresignedDownloadDetail(
            download_url="https://files.public.example.invalid/signed",
            method="GET",
            bucket=_BUCKET_NAME,
            object_key=kwargs["object_key"],
            size_bytes=12,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=300),
            ttl_seconds=300,
        )

    evil_name = 'evil"\r\nX-Injected: yes.txt'
    evil_key = f"custom-artifacts/{rid}/jobs/101/steps/{_STEP_KEY}/{evil_name}"
    monkeypatch.setattr(monitoring_v2_mod, "_validate_role_scoped_key", lambda *a, **k: evil_key)
    monkeypatch.setattr(monitoring_v2_mod, "issue_presigned_download_detail", _fake_detail)

    async with s3_env.factory() as session:
        result = await issue_plan_run_custom_artifact_download_url(
            session, rid, object_key=evil_key, ttl_seconds=300, store=s3_env.client,
        )

    cd = captured["response_content_disposition"]
    assert cd.startswith('attachment; filename="') and cd.endswith('"')
    assert "\r" not in cd and "\n" not in cd
    assert cd.count('"') == 2
    assert "X-Injected" in cd and "yes.txt" in cd
    assert result["size_bytes"] == 12


# ── 3. verify_completed_upload 的 v2.custom_artifact.uploaded WS 推送 ──────────


class _UploadVerifyStore:
    settings = SimpleNamespace(stp_v2_object_store_max_upload_bytes=10 * 1024 * 1024)

    def __init__(self, size_bytes: int) -> None:
        self._size = size_bytes

    def bucket_for_role(self, role: ObjectRole) -> str:
        return "bucket-" + role.value

    async def stat_object(self, *, role: ObjectRole, object_key: str) -> Optional[StoredObjectMeta]:
        return StoredObjectMeta(
            bucket=self.bucket_for_role(role), object_key=object_key,
            size_bytes=self._size, etag="etag-u", content_type="application/octet-stream",
            last_modified=datetime.now(timezone.utc), metadata={},
        )


def _upload_req(role: ObjectRole, key: str, size: int = 2048, **overrides) -> CompleteUploadRequest:
    base = dict(
        role=role, object_key=key, expected_sha256="a" * 64, expected_size_bytes=size,
        host_id="host-upload-1", zstd_verified=False,
    )
    base.update(overrides)
    return CompleteUploadRequest(**base)


@pytest.mark.asyncio
async def test_verify_completed_upload_pushes_custom_artifact_ws_payload_exact_vector(
    monkeypatch,
):
    events = []

    async def _record(room, event_type, payload, **kwargs):
        events.append((room, event_type, payload))
        return None

    monkeypatch.setattr(artifact_store_mod, "is_nats_ready", lambda: False)
    monkeypatch.setattr(artifact_store_mod, "is_ws_v2_enabled", lambda: True)
    monkeypatch.setattr(artifact_store_mod, "publish_ui_event", _record)
    store = _UploadVerifyStore(2048)

    key = f"custom-artifacts/8/jobs/101/steps/{_STEP_KEY}/meminfo_heap.txt"
    out = await verify_completed_upload(
        _upload_req(ObjectRole.CUSTOM_ARTIFACT, key, plan_run_id=8, job_id=101),
        store=store,  # type: ignore[arg-type]
    )
    assert out.verified is True and out.size_bytes == 2048
    assert len(events) == 1
    room, ev_type, payload = events[0]
    assert room == "plan_run:8"
    assert ev_type == "v2.custom_artifact.uploaded"
    assert set(payload.keys()) == {
        "plan_run_id", "job_id", "object_key", "size_bytes", "uploaded_at_unix_ms",
    }
    assert payload["plan_run_id"] == 8
    assert payload["job_id"] == 101
    assert payload["object_key"] == key
    assert payload["size_bytes"] == 2048
    assert isinstance(payload["uploaded_at_unix_ms"], int) and payload["uploaded_at_unix_ms"] > 0

    # plan_run_id / job_id 未显式给出时从规范键解析
    events.clear()
    out2 = await verify_completed_upload(
        _upload_req(ObjectRole.CUSTOM_ARTIFACT, key), store=store,  # type: ignore[arg-type]
    )
    assert out2.verified is True
    assert len(events) == 1
    assert events[0][2]["plan_run_id"] == 8 and events[0][2]["job_id"] == 101


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ws_disabled", "other_role", "unresolvable_ids"])
async def test_verify_completed_upload_skips_ws_in_non_target_cases(monkeypatch, case):
    events = []

    async def _record(room, event_type, payload, **kwargs):
        events.append((room, event_type, payload))

    monkeypatch.setattr(artifact_store_mod, "is_nats_ready", lambda: False)
    monkeypatch.setattr(artifact_store_mod, "is_ws_v2_enabled", lambda: case != "ws_disabled")
    monkeypatch.setattr(artifact_store_mod, "publish_ui_event", _record)
    store = _UploadVerifyStore(512)

    if case == "other_role":
        req = _upload_req(ObjectRole.EVIDENCE, "runs/8/mtk/B1/ev.tar.zst", size=512)
    elif case == "unresolvable_ids":
        req = _upload_req(ObjectRole.CUSTOM_ARTIFACT, "custom-artifacts/8/root-only.txt", size=512)
    else:
        req = _upload_req(
            ObjectRole.CUSTOM_ARTIFACT, f"custom-artifacts/8/jobs/101/steps/{_STEP_KEY}/a.txt", size=512,
        )
    out = await verify_completed_upload(req, store=store)  # type: ignore[arg-type]
    assert out.verified is True
    assert events == []


@pytest.mark.asyncio
async def test_verify_completed_upload_ws_publish_failure_never_blocks_confirmation(
    monkeypatch,
):
    monkeypatch.setattr(artifact_store_mod, "is_nats_ready", lambda: False)
    monkeypatch.setattr(artifact_store_mod, "is_ws_v2_enabled", lambda: True)

    async def _boom(*args, **kwargs):
        raise RuntimeError("event hub backend exploded")

    monkeypatch.setattr(artifact_store_mod, "publish_ui_event", _boom)
    store = _UploadVerifyStore(999)
    key = f"custom-artifacts/8/jobs/101/steps/{_STEP_KEY}/freeze_recovery_events.jsonl"
    out = await verify_completed_upload(
        _upload_req(ObjectRole.CUSTOM_ARTIFACT, key, size=999),
        store=store,  # type: ignore[arg-type]
    )
    assert out.verified is True
    assert out.size_bytes == 999
    assert out.object_key == key


# ── 4. build_plan_run_live_state custom_4c 直接服务契约（与强类型 schema）────────


class _Direct4CBus:
    is_connected = True

    def __init__(self, kv: dict[str, bytes]) -> None:
        self.kv = kv

    async def kv_get(self, bucket: str, key: str):
        return self.kv.get(key)


@pytest.mark.asyncio
async def test_build_plan_run_live_state_custom_4c_typed_via_job_schema(async_db_factory):
    _pid, rid = await _seed_run(async_db_factory)
    job_id = await _seed_job(async_db_factory, plan_id=_pid, plan_run_id=rid)
    summary = {
        "job_id": job_id,
        "execution_epoch": 1,
        "updated_at_unix_ms": 1767225600000,
        "ticks": 3,
        "errors": 0,
        "upload_ok": 2,
        "upload_errors": 0,
        "steps": {
            "s4c-freeze": {
                "step_key": _STEP_KEY,
                "action_name": "custom_freeze_recovery",
                "action_version": "1.0.0",
                "ticks": 3,
                "errors": 0,
                "last_outcome": "SUCCEEDED",
                "last_message": "ok",
                "last_tick_unix_ms": 1767225600000,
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
    async with async_db_factory() as session:
        session.add(V2JobStreamState(
            job_id=job_id, plan_run_id=rid, root_plan_run_id=rid,
            host_id="host-ca-direct", device_serial="SER-DIRECT", platform="MTK",
            execution_epoch=1, lease_fencing_token=1, metrics_json={"custom_4c": summary},
        ))
        await session.commit()

        # 无 KV（bus=None）时直接取同 epoch PG
        res_pg = await build_plan_run_live_state(session, rid, bus=None)
        j_pg = JobLiveStateOut.model_validate(res_pg["jobs"][0])
        assert isinstance(j_pg.custom_4c, Custom4CJobSummaryOut)
        assert j_pg.custom_4c.steps["s4c-freeze"].step_key == _STEP_KEY

        # KV 同 epoch 更新时取 KV
        kv_summary = dict(summary, updated_at_unix_ms=1767225609999, ticks=9)
        bus = _Direct4CBus({f"job4c.{job_id}": json.dumps(kv_summary).encode("utf-8")})
        res_kv = await build_plan_run_live_state(session, rid, bus=bus)  # type: ignore[arg-type]
        j_kv = JobLiveStateOut.model_validate(res_kv["jobs"][0])
        assert j_kv.custom_4c is not None
        assert j_kv.custom_4c.ticks == 9

        # KV 携带异构 dict 字段导致强类型失败时安全降级为 PG，绝不 500
        bad_summary = dict(summary, steps={"bad": {"ticks": "not-an-int"}})
        bus_bad = _Direct4CBus({f"job4c.{job_id}": json.dumps(bad_summary).encode("utf-8")})
        res_bad = await build_plan_run_live_state(session, rid, bus=bus_bad)  # type: ignore[arg-type]
        j_bad = JobLiveStateOut.model_validate(res_bad["jobs"][0])
        assert j_bad.custom_4c is not None
        assert j_bad.custom_4c.ticks == 3


@pytest.mark.asyncio
async def test_custom_4c_null_collections_normalized_without_dropping_summary(async_db_factory):
    """V2-S6 F2 回归：历史/旧版 Go Agent 写入 events/steps/last_metrics=null 时不得丢弃摘要。"""
    _pid, rid = await _seed_run(async_db_factory)
    job_id = await _seed_job(async_db_factory, plan_id=_pid, plan_run_id=rid)
    # 复现 15.201 KV job4c.17 真实零事件载荷（events: null, last_metrics: null）
    null_events_payload = {
        "job_id": job_id,
        "execution_epoch": 1,
        "updated_at_unix_ms": 1767341191000,
        "ticks": 5,
        "errors": 0,
        "upload_ok": 16,
        "upload_errors": 0,
        "steps": {
            "s4c-layer": {
                "step_key": "s4c-layer_12345678",
                "action_name": "custom_layer_leak_monitor",
                "action_version": "1.0.0",
                "ticks": 5,
                "errors": 0,
                "last_outcome": "SUCCEEDED",
                "last_message": "layers=88 | windows=10",
                "last_tick_unix_ms": 1767341191000,
                "last_metrics": None,
            }
        },
        "events": None,
    }

    direct_model = Custom4CJobSummaryOut.model_validate(null_events_payload)
    assert direct_model.events == []
    assert direct_model.steps["s4c-layer"].last_metrics == {}
    assert direct_model.ticks == 5
    assert direct_model.upload_ok == 16

    null_steps_model = Custom4CJobSummaryOut.model_validate(
        dict(null_events_payload, steps=None, events=None)
    )
    assert null_steps_model.steps == {}
    assert null_steps_model.events == []

    validated = monitoring_v2_mod._validate_custom_4c_summary(
        null_events_payload, expected_job_id=job_id, expected_epoch=1
    )
    assert validated is not None
    assert validated["events"] == []
    assert validated["steps"]["s4c-layer"]["last_metrics"] == {}
    assert validated["ticks"] == 5
    assert validated["errors"] == 0
    assert validated["upload_ok"] == 16
    assert validated["upload_errors"] == 0

    async with async_db_factory() as session:
        session.add(V2JobStreamState(
            job_id=job_id, plan_run_id=rid, root_plan_run_id=rid,
            host_id="host-ca-f2", device_serial="SER-F2", platform="MTK",
            execution_epoch=1, lease_fencing_token=1,
            metrics_json={"custom_4c": null_events_payload},
        ))
        await session.commit()

        res_pg = await build_plan_run_live_state(session, rid, bus=None)
        j_pg = JobLiveStateOut.model_validate(res_pg["jobs"][0])
        assert j_pg.custom_4c is not None
        assert j_pg.custom_4c.events == []
        assert j_pg.custom_4c.steps["s4c-layer"].last_metrics == {}
        assert j_pg.custom_4c.ticks == 5
        assert j_pg.custom_4c.upload_ok == 16

        kv_newer = dict(null_events_payload, updated_at_unix_ms=1767341200000, ticks=6, upload_ok=17)
        bus = _Direct4CBus({f"job4c.{job_id}": json.dumps(kv_newer).encode("utf-8")})
        res_kv = await build_plan_run_live_state(session, rid, bus=bus)  # type: ignore[arg-type]
        j_kv = JobLiveStateOut.model_validate(res_kv["jobs"][0])
        assert j_kv.custom_4c is not None
        assert j_kv.custom_4c.events == []
        assert j_kv.custom_4c.steps["s4c-layer"].last_metrics == {}
        assert j_kv.custom_4c.ticks == 6
        assert j_kv.custom_4c.upload_ok == 17
