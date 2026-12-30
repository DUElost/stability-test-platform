"""V2-S5 U3（#4687 / #4683 v1.3）：/api/v2/triggers/dispatch 隔离测试。

覆盖：
- ``STP_V2_*=0`` 返 503 ``V2_TRIGGER_DISABLED``；
- ``preview → dispatch`` 完整入队（PlanRun/PlanRunHost/PlanRunTargetDevice/
  ``root_plan_run_id``/``enqueued_at``/首建与复用系统锚点 Plan/审计行/零明文凭据）；
- 真实并发双 ``dispatch``（同设备无幂等键）：至少 1 路 409
  ``V2_TRIGGER_CONFIRMATION_DRIFT`` 且错误体不回吐新指纹；
- H4 跨用户同 ``idempotency_key`` 零碰撞零泄漏、同用户同/异指纹、24h 有界窗；
- CSRF：带 Cookie 缺/恶意 Origin 返 403，白名单 Origin 放行；
- U1b C2 端到端：dispatch wifi 池 Run → V2AdmissionPump 预留 ``RESERVED`` →
  ``abort_v2`` 取消后 PG 零残留 ``RESERVED`` 且 Device.status 复原；
- 隔离 PG + 隔离 ``nats:2.15.3-alpine -js`` 真实 KV 能力读取（KV ``agent_version=2.0.0``）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import itertools
import json
import os
import re
import shutil
import socket
import subprocess
import time
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.agent.contracts.specialty_registry import SPECIALTY_REGISTRY
from backend.api.middleware.csrf import CSRFOriginMiddleware
from backend.api.routes.auth import get_current_active_user_async
from backend.api.routes.trigger_v2 import router as trigger_v2_router
from backend.api.schemas.telemetry_v2 import HostCapabilitiesIn, PackageDigestIn
from backend.core.database import get_async_db, normalize_async_database_url
from backend.core.db_overload_state import reset_disruption_state_for_tests
from backend.core.nats_bus import (
    close_nats_bus,
    connect_nats_bus,
    reset_nats_bus_for_tests,
)
from backend.core.security import ACCESS_COOKIE_NAME
from backend.core.settings.v2_infra import NatsSettings, reset_v2_infra_settings_cache
from backend.models.audit import AuditLog
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.network_session import (
    ACTIVE_NETWORK_SESSION_STATUSES,
    DeviceNetworkSession,
)
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.project import Specialty, TestProject as ProjectRow
from backend.models.resource_pool import ResourceAllocation, ResourcePool
from backend.models.script import Script
from backend.models.user import User
from backend.services.abort_v2 import abort_plan_run_v2
from backend.services.admission_v2 import (
    V2AdmissionPump,
    compile_v2_steps,
    reset_v2_admission_pump_for_tests,
    stop_v2_admission_pump,
)
from backend.services.plan_contract import (
    V2_TRIGGER_ANCHOR_CREATED_BY,
    is_v2_trigger_anchor_plan,
)
from backend.services.telemetry_kv import publish_host_capabilities

_FINGERPRINT_RE = re.compile(r"^stp-v2-trigger-v1:[0-9a-f]{64}$")
_PRIVATE_IP_RE = re.compile(
    r"(?<![\w.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\w.])"
)
_HOST_IP_SEQ = itertools.count(1)
_POOL_SECRET = "dispatch-pool-secret-pw"
_POOL_SSID = "dispatch-lab-ssid"
_SENSITIVE_POOL_IP = "192.168.10.21"

_CORE_SCRIPTS: tuple[tuple[str, str], ...] = (
    ("sync_device_time", "1.0.1"),
    ("teardown_network", "1.0.3"),
    ("setup_network", "1.0.0"),
    ("monkey_setup", "1.0.0"),
    ("monkey_check", "1.0.0"),
    ("monkey_teardown", "1.0.0"),
)


@pytest.fixture(autouse=True)
def _reset_trigger_state():
    reset_v2_infra_settings_cache()
    reset_nats_bus_for_tests()
    reset_v2_admission_pump_for_tests()
    reset_disruption_state_for_tests()
    yield
    reset_v2_infra_settings_cache()
    reset_nats_bus_for_tests()
    reset_v2_admission_pump_for_tests()
    reset_disruption_state_for_tests()


@pytest.fixture(autouse=True)
async def _stop_pump_after_test():
    yield
    await stop_v2_admission_pump()


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


def _wait_tcp(host: str, port: int, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


@pytest.fixture(scope="module")
def live_nats_url():
    env_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if env_url:
        yield env_url
        return
    if shutil.which("docker") is None:
        pytest.skip("STP_TEST_NATS_URL not set and docker unavailable")
    image = "nats:2.15.3-alpine"
    try:
        cid = subprocess.check_output(
            ["docker", "run", "-d", "--rm", "-p", "127.0.0.1::4222", image, "-js"],
            text=True,
            timeout=60,
        ).strip()
    except Exception as exc:  # pragma: no cover - env dependent
        pytest.skip(f"failed to start isolated {image}: {exc}")
    try:
        port_out = subprocess.check_output(
            ["docker", "port", cid, "4222/tcp"], text=True, timeout=10
        ).strip()
        port = int(port_out.splitlines()[0].rsplit(":", 1)[1])
        if not _wait_tcp("127.0.0.1", port):
            pytest.fail(f"isolated {image} did not open port {port}")
        time.sleep(0.2)
        yield f"nats://127.0.0.1:{port}"
    finally:
        subprocess.run(
            ["docker", "rm", "-f", cid],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def _set_v2_env(monkeypatch, *, enabled: bool) -> None:
    keys = (
        "STP_V2_NATS_ENABLED",
        "STP_V2_OBJECT_STORE_ENABLED",
        "STP_V2_TELEMETRY_KV_ENABLED",
        "STP_V2_ADMISSION_ENABLED",
        "STP_V2_WS_ENABLED",
        "STP_V2_LOG_FUNNEL_ENABLED",
    )
    for key in keys:
        monkeypatch.setenv(key, "0")
    if enabled:
        monkeypatch.setenv("STP_V2_NATS_ENABLED", "1")
        monkeypatch.setenv("STP_V2_ADMISSION_ENABLED", "1")
    reset_v2_infra_settings_cache()


def _user(user_id: int = 7, username: str = "qa_u3") -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id, username=username, role="user", is_active=True
    )


def _build_app(
    factory: async_sessionmaker[AsyncSession],
    *,
    user: SimpleNamespace | None = None,
    csrf_allowed_origins: tuple[str, ...] | None = None,
) -> FastAPI:
    app = FastAPI()
    if csrf_allowed_origins is not None:
        app.add_middleware(
            CSRFOriginMiddleware,
            allowed_origins=csrf_allowed_origins,
            enabled=True,
        )
    app.include_router(trigger_v2_router)

    async def _override_async_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_db] = _override_async_db
    current_user = user or _user()
    app.dependency_overrides[get_current_active_user_async] = lambda: current_user
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


def _assert_no_sensitive_text(text: str) -> None:
    lowered = text.lower()
    assert "router_ip" not in lowered
    assert "password" not in lowered
    assert _POOL_SECRET not in text
    assert _SENSITIVE_POOL_IP not in text
    assert "nats://" not in text
    assert "subnet_cidr" not in lowered
    assert _PRIVATE_IP_RE.search(text) is None


async def _seed_user(
    factory: async_sessionmaker[AsyncSession],
    *,
    user_id: int,
    username: str,
) -> None:
    async with factory() as session:
        existing = await session.get(User, user_id)
        if existing is not None:
            return
        session.add(
            User(
                id=user_id,
                username=username,
                hashed_password="x",
                role="user",
                is_active="Y",
                token_version=1,
                created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        )
        await session.commit()


async def _seed_specialty(
    factory: async_sessionmaker[AsyncSession],
    key: str,
) -> int:
    spec = SPECIALTY_REGISTRY.get(key)
    async with factory() as session:
        row = (
            await session.execute(select(Specialty).where(Specialty.key == key))
        ).scalar_one_or_none()
        if row is not None:
            return int(row.id)
        row = Specialty(
            key=key,
            display_name=spec.display_name if spec is not None else key,
            sort_order=spec.sort_order if spec is not None else 99,
        )
        session.add(row)
        await session.commit()
        return int(row.id)


async def _seed_script(
    factory: async_sessionmaker[AsyncSession],
    *,
    name: str,
    version: str,
) -> str:
    digest = hashlib.sha256(f"{name}@{version}".encode("utf-8")).hexdigest()
    async with factory() as session:
        session.add(
            Script(
                name=name,
                display_name=name,
                category="stability",
                script_type="python",
                version=version,
                nfs_path=f"/scripts/{name}/{version}/run.py",
                content_sha256=digest,
                package_sha256=digest,
                capabilities=[],
                param_schema={},
                default_params={},
                is_active=True,
            )
        )
        await session.commit()
    return digest


async def _seed_core_scripts(
    factory: async_sessionmaker[AsyncSession],
) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, version in _CORE_SCRIPTS:
        out[f"{name}@{version}"] = await _seed_script(
            factory, name=name, version=version
        )
    return out


async def _seed_project(
    factory: async_sessionmaker[AsyncSession],
    *,
    project_key: str = "U3PROJ",
    log_profile_version: int = 3,
) -> int:
    async with factory() as session:
        row = ProjectRow(
            project_key=project_key,
            display_name="U3 Project",
            jira_project_key="U3J",
            customer="internal",
            source="USER",
            status="ACTIVE",
            log_profile_version=log_profile_version,
        )
        session.add(row)
        await session.commit()
        return int(row.id)


async def _seed_pool(
    factory: async_sessionmaker[AsyncSession],
    *,
    max_concurrent_devices: int = 5,
) -> int:
    async with factory() as session:
        pool = ResourcePool(
            name=f"u3-pool-{uuid.uuid4().hex[:8]}",
            resource_type="wifi",
            config={
                "ssid": _POOL_SSID,
                "band": "5g",
                "egress": "direct",
                "max_devices_per_host": 4,
                "router_ip": _SENSITIVE_POOL_IP,
                "password": _POOL_SECRET,
                "subnet_cidr": "192.168.10.0/24",
            },
            max_concurrent_devices=max_concurrent_devices,
            is_active=True,
        )
        session.add(pool)
        await session.commit()
        return int(pool.id)


def _next_host_ip() -> str:
    octet = next(_HOST_IP_SEQ)
    return f"198.51.100.{octet}"


async def _seed_host(
    factory: async_sessionmaker[AsyncSession],
    *,
    status: str = "ONLINE",
    agent_capabilities: list[str] | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    hid = f"u3-host-{uuid.uuid4().hex[:8]}"
    caps = (
        ["v2_six_stage"]
        if agent_capabilities is None
        else list(agent_capabilities)
    )
    async with factory() as session:
        session.add(
            Host(
                id=hid,
                hostname=hid,
                name=hid,
                ip=_next_host_ip(),
                ip_address=_next_host_ip(),
                status=status,
                last_heartbeat=now,
                last_agent_instance_id="inst-u3",
                agent_capabilities=caps,
            )
        )
        await session.commit()
    return hid


async def _seed_device(
    factory: async_sessionmaker[AsyncSession],
    host_id: str,
    *,
    serial: str | None = None,
    status: str = "ONLINE",
    adb_state: str | None = None,
    adb_connected: bool | None = None,
    build_display_id: str | None = None,
) -> int:
    now = datetime.now(timezone.utc)
    online = status == "ONLINE"
    if adb_state is None:
        adb_state = "device" if online else "offline"
    if adb_connected is None:
        adb_connected = online
    async with factory() as session:
        device = Device(
            serial=serial or f"u3-dev-{uuid.uuid4().hex[:8]}",
            host_id=host_id,
            model="NX3",
            platform="MTK",
            status=status,
            adb_state=adb_state,
            adb_connected=adb_connected,
            last_seen=now,
            lease_generation=0,
            build_display_id=build_display_id,
        )
        session.add(device)
        await session.commit()
        return int(device.id)


async def _seed_host_device(
    factory: async_sessionmaker[AsyncSession],
    *,
    serial: str | None = None,
    agent_capabilities: list[str] | None = None,
) -> tuple[str, int]:
    hid = await _seed_host(factory, agent_capabilities=agent_capabilities)
    did = await _seed_device(factory, hid, serial=serial)
    return hid, did


def _monkey_body(device_ids: list[int], **extra) -> dict:
    body = {
        "mode": "declarative",
        "specialty_key": "monkey",
        "device_ids": device_ids,
        "steps": [
            {
                "step_id": "noop-1",
                "stage": "WORKFLOW_STAGE_TEST_LAUNCH",
                "action": "builtin:noop",
                "params": {},
            }
        ],
    }
    body.update(extra)
    return body


async def _preview(
    client: httpx.AsyncClient,
    body: dict,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> tuple[str, dict]:
    resp = await client.post(
        "/api/v2/triggers/preview",
        json=body,
        headers=headers,
        cookies=cookies,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    fp = data["confirmation_fingerprint"]
    assert _FINGERPRINT_RE.fullmatch(fp or "")
    return fp, data


def _dispatch_body(
    body: dict, fingerprint: str, *, idempotency_key: str | None = None
) -> dict:
    out = dict(body)
    out["confirmation_fingerprint"] = fingerprint
    if idempotency_key is not None:
        out["idempotency_key"] = idempotency_key
    return out


class _FakeNatsBus:
    def __init__(self) -> None:
        self.is_connected = True
        self.kv: dict[str, dict[str, bytes]] = {"host_capabilities": {}}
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
        _ = kwargs
        self.js_events.append((subject, payload, msg_id))
        return object()


class _FailPublishBus(_FakeNatsBus):
    async def publish_jetstream(
        self, subject: str, payload: bytes, *, msg_id: str | None = None, **kwargs
    ) -> object:
        _ = (subject, payload, msg_id, kwargs)
        raise RuntimeError("injected publish failure")


async def _publish_caps(
    bus: object,
    host_id: str,
    *,
    packages: list[PackageDigestIn] | None = None,
    capabilities: list[str] | None = None,
    agent_version: str = "2.0.0",
) -> None:
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id=host_id,
            agent_version=agent_version,
            capabilities=capabilities or ["v2_six_stage"],
            installed_packages=packages or [],
        ),
        bus=bus,
    )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


# ── 开关门禁 ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_disabled_returns_503(monkeypatch, async_db_factory):
    _set_v2_env(monkeypatch, enabled=False)
    app = _build_app(async_db_factory)
    body = _dispatch_body(
        _monkey_body([1]), "stp-v2-trigger-v1:" + "a" * 64
    )
    async with _client(app) as client:
        resp = await client.post("/api/v2/triggers/dispatch", json=body)
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"]["code"] == "V2_TRIGGER_DISABLED"
    async with async_db_factory() as session:
        assert (await session.execute(select(func.count(PlanRun.id)))).scalar_one() == 0


# ── preview → dispatch 完整入队 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_then_dispatch_enqueues_rows_anchor_and_audit(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    user = _user(7, "qa_u3")
    await _seed_user(async_db_factory, user_id=7, username="qa_u3")
    specialty_id = await _seed_specialty(async_db_factory, "monkey")
    await _seed_core_scripts(async_db_factory)
    project_id = await _seed_project(async_db_factory)
    pool_id = await _seed_pool(async_db_factory)
    host_id = await _seed_host(async_db_factory)
    dev_a = await _seed_device(async_db_factory, host_id, serial="U3-A")
    dev_b = await _seed_device(async_db_factory, host_id, serial="U3-B")
    dev_c = await _seed_device(async_db_factory, host_id, serial="U3-C")
    app = _build_app(async_db_factory, user=user)

    steps = [
        {
            "step_id": "setup-net",
            "stage": "WORKFLOW_STAGE_PRE_TEST",
            "action": "script:setup_network",
            "action_version": "1.0.0",
            "params": {"resource_type": "wifi"},
        },
        {
            "step_id": "monkey-1",
            "stage": "WORKFLOW_STAGE_LOOP_4A_MONITOR",
            "action": "script:monkey_check",
            "action_version": "1.0.0",
            "params": {"max_offline_seconds": 600},
        },
    ]
    body = _monkey_body(
        [dev_a, dev_b],
        steps=steps,
        project_id=project_id,
        network_pool_id=pool_id,
        timeout_seconds=1800,
    )
    async with _client(app) as client:
        fp, preview_data = await _preview(client, body)
        assert preview_data["network_pool_id"] == pool_id
        resp = await client.post(
            "/api/v2/triggers/dispatch", json=_dispatch_body(body, fp)
        )

    assert resp.status_code == 200, resp.text
    _assert_no_sensitive_text(resp.text)
    data = resp.json()["data"]
    run_id = int(data["plan_run_id"])
    assert run_id > 0
    assert data["root_plan_run_id"] == run_id
    assert data["status"] == "QUEUED"
    assert data["idempotent_replay"] is False
    assert data["workflow_version"] == 2
    assert data["specialty_key"] == "monkey"
    assert data["confirmation_fingerprint"] == fp
    assert data["idempotency_key"] is None
    assert data["enqueued_at"] is not None
    assert data["monitor_url"] == f"/execution/plan-runs/{run_id}?section=monitoring"
    assert data["delivery_url"] == f"/execution/plan-runs/{run_id}?section=delivery"
    plan_id = int(data["plan_id"])

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr is not None
        assert pr.status == PlanRunStatus.QUEUED.value
        assert pr.plan_id == plan_id
        assert pr.root_plan_run_id == run_id
        assert pr.enqueued_at is not None
        assert pr.precheck_started_at is None
        assert pr.admission_attempt_id is None
        assert pr.triggered_by == "qa_u3"
        assert pr.project_id == project_id
        snapshot = pr.plan_snapshot
        assert snapshot["workflow_version"] == 2
        assert snapshot["network_pool_id"] == pool_id
        assert compile_v2_steps(snapshot) == snapshot["v2_steps"]
        assert _json(snapshot).count('"network_pool_id"') == 1
        assert "password" not in _json(snapshot).lower()
        assert _POOL_SECRET not in _json(snapshot)
        assert _SENSITIVE_POOL_IP not in _json(snapshot)
        run_ctx = pr.run_context
        assert run_ctx["execution_engine"] == "v2"
        assert run_ctx["dispatch_state"]["status"] == "queued"
        assert run_ctx["dispatch_state"]["enqueued_at"] is not None
        assert run_ctx["v2_trigger"] == {
            "confirmation_fingerprint": fp,
            "idempotency_key": None,
            "triggered_by_user_id": 7,
        }
        assert run_ctx["dispatch_device_ids"] == sorted([dev_a, dev_b])
        assert "network_pool_id" not in run_ctx
        assert "password" not in _json(run_ctx).lower()
        assert _POOL_SECRET not in _json(run_ctx)

        host_rows = (
            await session.execute(
                select(PlanRunHost).where(PlanRunHost.plan_run_id == run_id)
            )
        ).scalars().all()
        assert len(host_rows) == 1
        assert host_rows[0].host_id == host_id
        assert host_rows[0].device_count == 2
        assert host_rows[0].status == "PENDING_ADMISSION"

        targets = (
            await session.execute(
                select(PlanRunTargetDevice)
                .where(PlanRunTargetDevice.plan_run_id == run_id)
                .order_by(PlanRunTargetDevice.sort_order)
            )
        ).scalars().all()
        assert [t.device_id for t in targets] == sorted([dev_a, dev_b])
        assert [t.sort_order for t in targets] == [0, 1]
        assert all(t.host_id_snapshot == host_id for t in targets)
        assert all(t.plan_run_host_id == host_rows[0].id for t in targets)

        anchors = (
            await session.execute(
                select(Plan).where(Plan.created_by == V2_TRIGGER_ANCHOR_CREATED_BY)
            )
        ).scalars().all()
        assert len(anchors) == 1
        anchor = anchors[0]
        assert int(anchor.id) == plan_id
        assert anchor.specialty_id == specialty_id
        assert is_v2_trigger_anchor_plan(anchor) is True
        anchor_steps = (
            await session.execute(
                select(func.count(PlanStep.id)).where(PlanStep.plan_id == anchor.id)
            )
        ).scalar_one()
        assert anchor_steps == 0

        audits = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == "v2_trigger_plan_run_dispatched"
                )
            )
        ).scalars().all()
        assert len(audits) == 1
        audit = audits[0]
        assert audit.resource_type == "plan_run"
        assert audit.resource_id == str(run_id)
        assert audit.user_id == 7
        assert audit.username == "qa_u3"
        assert audit.details["plan_run_id"] == run_id
        assert audit.details["confirmation_fingerprint"] == fp
        assert audit.details["specialty_key"] == "monkey"
        assert "password" not in _json(audit.details).lower()
        assert _POOL_SECRET not in _json(audit.details)

    # 二次 dispatch 复用同一系统锚点 Plan（不双建）
    async with _client(app) as client:
        fp_c, _ = await _preview(client, _monkey_body([dev_c]))
        second = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(_monkey_body([dev_c]), fp_c),
        )
    assert second.status_code == 200, second.text
    second_data = second.json()["data"]
    assert second_data["plan_id"] == plan_id
    assert second_data["plan_run_id"] != run_id
    async with async_db_factory() as session:
        anchor_count = (
            await session.execute(
                select(func.count(Plan.id)).where(
                    Plan.created_by == V2_TRIGGER_ANCHOR_CREATED_BY
                )
            )
        ).scalar_one()
        assert anchor_count == 1


# ── 并发双 dispatch 防 TOCTOU ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_double_dispatch_one_wins_and_one_409_drift(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    user = _user()
    await _seed_user(async_db_factory, user_id=7, username="qa_u3")
    await _seed_specialty(async_db_factory, "monkey")
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory, serial="U3-RACE")
    app = _build_app(async_db_factory, user=user)
    body = _monkey_body([device_id])
    async with _client(app) as client:
        fp, _ = await _preview(client, body)
    dispatch_body = _dispatch_body(body, fp)

    async def _fire():
        async with _client(app) as client:
            return await client.post(
                "/api/v2/triggers/dispatch", json=dispatch_body
            )

    responses = await asyncio.gather(_fire(), _fire())
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 409], [r.text for r in responses]
    winner = next(r for r in responses if r.status_code == 200)
    loser = next(r for r in responses if r.status_code == 409)
    assert loser.json()["detail"]["code"] == "V2_TRIGGER_CONFIRMATION_DRIFT"
    assert loser.json()["detail"].get("requires_preview") is True

    async with _client(app) as client:
        new_fp, _ = await _preview(client, body)
    assert new_fp != fp
    assert "stp-v2-trigger-v1:" not in loser.text
    assert new_fp not in loser.text
    assert fp not in loser.text

    async with async_db_factory() as session:
        runs = (await session.execute(select(PlanRun))).scalars().all()
        assert len(runs) == 1
        assert int(runs[0].id) == winner.json()["data"]["plan_run_id"]
        targets = (await session.execute(select(PlanRunTargetDevice))).scalars().all()
        assert len(targets) == 1
        assert targets[0].device_id == device_id
        anchors = (
            await session.execute(
                select(func.count(Plan.id)).where(
                    Plan.created_by == V2_TRIGGER_ANCHOR_CREATED_BY
                )
            )
        ).scalar_one()
        assert anchors == 1


# ── H4 按用户作用域幂等 + 24h 窗口 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_idempotency_scoped_per_user_and_24h_window(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    user_a = _user(101, "alice")
    user_b = _user(202, "bob")
    user_c = _user(303, "carol")
    for uid, name in ((101, "alice"), (202, "bob"), (303, "carol")):
        await _seed_user(async_db_factory, user_id=uid, username=name)
    await _seed_specialty(async_db_factory, "monkey")
    await _seed_core_scripts(async_db_factory)
    host_id = await _seed_host(async_db_factory)
    dev_a = await _seed_device(async_db_factory, host_id, serial="U3-IDEM-A")
    dev_b = await _seed_device(async_db_factory, host_id, serial="U3-IDEM-B")
    dev_c = await _seed_device(async_db_factory, host_id, serial="U3-IDEM-C")

    app_a = _build_app(async_db_factory, user=user_a)
    app_b = _build_app(async_db_factory, user=user_b)
    app_c = _build_app(async_db_factory, user=user_c)

    body_a = _monkey_body([dev_a])
    body_b = _monkey_body([dev_b])
    body_c = _monkey_body([dev_c])
    async with _client(app_a) as client:
        fp_a, _ = await _preview(client, body_a)
    async with _client(app_b) as client:
        fp_b, _ = await _preview(client, body_b)
    async with _client(app_c) as client:
        fp_c, _ = await _preview(client, body_c)

    key = "shared-idem-key"
    async with _client(app_a) as client:
        resp_a = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(body_a, fp_a, idempotency_key=key),
        )
    async with _client(app_b) as client:
        resp_b = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(body_b, fp_b, idempotency_key=key),
        )
    assert resp_a.status_code == 200, resp_a.text
    assert resp_b.status_code == 200, resp_b.text
    plan_a = int(resp_a.json()["data"]["plan_run_id"])
    plan_b = int(resp_b.json()["data"]["plan_run_id"])
    assert plan_a != plan_b
    assert resp_a.json()["data"]["idempotent_replay"] is False
    assert resp_b.json()["data"]["idempotent_replay"] is False
    assert f"/execution/plan-runs/{plan_b}" in resp_b.json()["data"]["monitor_url"]
    assert resp_b.json()["data"]["plan_run_id"] == plan_b
    assert f"/execution/plan-runs/{plan_a}" not in resp_b.text

    # 同用户同指纹 → 幂等回放原 plan_run_id 且零二次写入
    async with async_db_factory() as session:
        runs_before = (
            await session.execute(select(func.count(PlanRun.id)))
        ).scalar_one()
        audits_before = (
            await session.execute(
                select(func.count(AuditLog.id)).where(
                    AuditLog.action == "v2_trigger_plan_run_dispatched"
                )
            )
        ).scalar_one()
    async with _client(app_a) as client:
        replay_a = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(body_a, fp_a, idempotency_key=key),
        )
    async with _client(app_b) as client:
        replay_b = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(body_b, fp_b, idempotency_key=key),
        )
    assert replay_a.status_code == 200, replay_a.text
    assert replay_b.status_code == 200, replay_b.text
    assert replay_a.json()["data"]["plan_run_id"] == plan_a
    assert replay_a.json()["data"]["idempotent_replay"] is True
    assert replay_a.json()["data"]["root_plan_run_id"] == plan_a
    assert replay_b.json()["data"]["plan_run_id"] == plan_b
    assert replay_b.json()["data"]["idempotent_replay"] is True
    async with async_db_factory() as session:
        assert (
            await session.execute(select(func.count(PlanRun.id)))
        ).scalar_one() == runs_before
        assert (
            await session.execute(
                select(func.count(AuditLog.id)).where(
                    AuditLog.action == "v2_trigger_plan_run_dispatched"
                )
            )
        ).scalar_one() == audits_before

    # 同用户同 key 异指纹 → 409，且不回吐新指纹/原 plan_run_id
    changed_body_a = _monkey_body(
        [dev_a],
        steps=[
            {
                "step_id": "noop-1",
                "stage": "WORKFLOW_STAGE_TEST_LAUNCH",
                "action": "builtin:noop",
                "params": {"marker": "changed"},
            }
        ],
    )
    async with _client(app_a) as client:
        fp_a_changed, _ = await _preview(client, changed_body_a)
    assert fp_a_changed != fp_a
    async with _client(app_a) as client:
        conflict = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(changed_body_a, fp_a_changed, idempotency_key=key),
        )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["code"] == "V2_TRIGGER_IDEMPOTENCY_CONFLICT"
    assert set(conflict.json()["detail"]) == {"code", "message"}
    assert "stp-v2-trigger-v1:" not in conflict.text
    assert fp_a not in conflict.text
    assert fp_a_changed not in conflict.text
    assert "plan_run_id" not in conflict.json()["detail"]
    assert f"/execution/plan-runs/{plan_a}" not in conflict.text
    assert f"/execution/plan-runs/{plan_b}" not in conflict.text

    # 超过 24h 窗口的旧单不得误命中
    now = datetime.now(timezone.utc)
    async with async_db_factory() as session:
        anchor_plan_id = (await session.get(PlanRun, plan_a)).plan_id
        old_run = PlanRun(
            plan_id=anchor_plan_id,
            status=PlanRunStatus.FAILED.value,
            plan_snapshot={"workflow_version": 2, "plan": {"specialty_key": "monkey"}, "v2_steps": []},
            run_type="MANUAL",
            run_context={
                "execution_engine": "v2",
                "v2_trigger": {
                    "confirmation_fingerprint": fp_c,
                    "idempotency_key": "old-key",
                    "triggered_by_user_id": 303,
                },
            },
            triggered_by="carol",
            started_at=now - timedelta(hours=25),
            enqueued_at=now - timedelta(hours=25),
        )
        session.add(old_run)
        await session.commit()
        old_run_id = int(old_run.id)

    async with _client(app_c) as client:
        fresh = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(body_c, fp_c, idempotency_key="old-key"),
        )
    assert fresh.status_code == 200, fresh.text
    fresh_data = fresh.json()["data"]
    assert fresh_data["idempotent_replay"] is False
    assert int(fresh_data["plan_run_id"]) != old_run_id


# ── CSRF 保护 ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_csrf_requires_allowed_origin_with_cookie(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    allowed = "http://localhost:5173"
    await _seed_specialty(async_db_factory, "monkey")
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory, serial="U3-CSRF")
    user = _user()
    await _seed_user(async_db_factory, user_id=7, username="qa_u3")
    app = _build_app(
        async_db_factory, user=user, csrf_allowed_origins=(allowed,)
    )
    cookie = {ACCESS_COOKIE_NAME: "cookie-session-token"}
    body = _monkey_body([device_id])
    async with _client(app) as client:
        fp, _ = await _preview(
            client, body, headers={"Origin": allowed}, cookies=cookie
        )
        dispatch_body = _dispatch_body(body, fp)
        missing = await client.post(
            "/api/v2/triggers/dispatch", json=dispatch_body, cookies=cookie
        )
        evil = await client.post(
            "/api/v2/triggers/dispatch",
            json=dispatch_body,
            cookies=cookie,
            headers={"Origin": "https://evil.example.com"},
        )
        allowed_resp = await client.post(
            "/api/v2/triggers/dispatch",
            json=dispatch_body,
            cookies=cookie,
            headers={"Origin": allowed},
        )
    for denied in (missing, evil):
        assert denied.status_code == 403, denied.text
        assert denied.json() == {"detail": "CSRF check failed"}
    assert allowed_resp.status_code == 200, allowed_resp.text
    assert int(allowed_resp.json()["data"]["plan_run_id"]) > 0


# ── U1b C2 端到端：wifi 池 RESERVED → abort_v2 释放 ─────────────────────────


@pytest.mark.asyncio
async def test_dispatch_wifi_pool_pump_reserves_then_abort_v2_releases_all(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    user = _user()
    await _seed_user(async_db_factory, user_id=7, username="qa_u3")
    await _seed_specialty(async_db_factory, "ops")
    scripts = await _seed_core_scripts(async_db_factory)
    pool_id = await _seed_pool(async_db_factory, max_concurrent_devices=5)
    host_id, device_id = await _seed_host_device(async_db_factory, serial="U3-E2E")
    app = _build_app(async_db_factory, user=user)
    body = {
        "mode": "declarative",
        "specialty_key": "ops",
        "device_ids": [device_id],
        "network_pool_id": pool_id,
        "steps": [
            {
                "step_id": "setup-net",
                "stage": "WORKFLOW_STAGE_PRE_TEST",
                "action": "script:setup_network",
                "action_version": "1.0.0",
                "params": {"resource_type": "wifi"},
            },
            {
                "step_id": "teardown-net",
                "stage": "WORKFLOW_STAGE_POST_5A_DISARM",
                "action": "script:teardown_network",
                "action_version": "1.0.3",
                "params": {},
            },
        ],
    }
    async with _client(app) as client:
        fp, _ = await _preview(client, body)
        resp = await client.post(
            "/api/v2/triggers/dispatch", json=_dispatch_body(body, fp)
        )
    assert resp.status_code == 200, resp.text
    run_id = int(resp.json()["data"]["plan_run_id"])

    bus = _FailPublishBus()
    await _publish_caps(
        bus,
        host_id,
        packages=[
            PackageDigestIn(
                name="setup_network", version="1.0.0",
                sha256=scripts["setup_network@1.0.0"],
            ),
            PackageDigestIn(
                name="teardown_network", version="1.0.3",
                sha256=scripts["teardown_network@1.0.3"],
            ),
        ],
    )
    pump = V2AdmissionPump(
        session_factory=async_db_factory,
        bus=bus,
        interval_seconds=60.0,
    )
    stats = await pump.tick_once()
    assert stats["claimed"] == 1, stats

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr.status == PlanRunStatus.RUNNING.value
        device = await session.get(Device, device_id)
        assert device.status == "BUSY"
        job = (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalar_one()
        job_id = int(job.id)
        lease = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.job_id == job_id)
            )
        ).scalar_one()
        assert lease.status == LeaseStatus.ACTIVE.value
        sess = (
            await session.execute(
                select(DeviceNetworkSession).where(
                    DeviceNetworkSession.job_instance_id == job_id
                )
            )
        ).scalar_one()
        assert sess.status == "RESERVED"
        assert "v2_dispatch_outbox" in (pr.run_context or {})
        assert _POOL_SECRET not in _json(pr.plan_snapshot)
        assert _POOL_SECRET not in _json(pr.run_context)
        assert "password" not in _json(job.pipeline_def).lower()
        alloc = (
            await session.execute(
                select(ResourceAllocation).where(
                    ResourceAllocation.job_instance_id == job_id
                )
            )
        ).scalar_one()
        assert _POOL_SECRET not in _json(alloc.allocated_params)

    async with async_db_factory() as session:
        abort_result = await abort_plan_run_v2(
            session,
            plan_run_id=run_id,
            reason="operator_cancel",
            operator="qa_u3",
            user_id=7,
            bus=_FakeNatsBus(),
        )
    assert abort_result.aborted_jobs == [job_id]

    async with async_db_factory() as session:
        sess = (
            await session.execute(
                select(DeviceNetworkSession).where(
                    DeviceNetworkSession.job_instance_id == job_id
                )
            )
        ).scalar_one()
        assert sess.status == "RELEASED"
        assert sess.release_reason == "unclaimed_canceled"
        residual = (
            await session.execute(
                select(func.count(DeviceNetworkSession.id)).where(
                    DeviceNetworkSession.device_id == device_id,
                    DeviceNetworkSession.status.in_(
                        ACTIVE_NETWORK_SESSION_STATUSES
                    ),
                )
            )
        ).scalar_one()
        assert residual == 0
        reserved = (
            await session.execute(
                select(func.count(DeviceNetworkSession.id)).where(
                    DeviceNetworkSession.device_id == device_id,
                    DeviceNetworkSession.status == "RESERVED",
                )
            )
        ).scalar_one()
        assert reserved == 0
        device = await session.get(Device, device_id)
        assert device.status == "ONLINE"
        lease = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.job_id == job_id)
            )
        ).scalar_one()
        assert lease.status == LeaseStatus.RELEASED.value
        job = await session.get(JobInstance, job_id)
        assert job.status == JobStatus.ABORTED.value
        pr = await session.get(PlanRun, run_id)
        assert "v2_dispatch_outbox" not in (pr.run_context or {})


# ── plan_id 模式与 H3 系统锚点 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_plan_id_mode_uses_requested_plan_and_rejects_anchor(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    user = _user()
    await _seed_user(async_db_factory, user_id=7, username="qa_u3")
    await _seed_specialty(async_db_factory, "monkey")
    await _seed_core_scripts(async_db_factory)
    host_id = await _seed_host(async_db_factory)
    dev_a = await _seed_device(async_db_factory, host_id, serial="U3-PLAN-A")
    dev_b = await _seed_device(async_db_factory, host_id, serial="U3-PLAN-B")
    app = _build_app(async_db_factory, user=user)

    async with async_db_factory() as session:
        v1_plan = Plan(
            name=f"u3-v1-plan-{uuid.uuid4().hex[:8]}",
            description="u3 v1 plan",
            timeout_seconds=1800,
            specialty_id=(
                await session.execute(
                    select(Specialty.id).where(Specialty.key == "monkey")
                )
            ).scalar_one(),
            created_by="tester",
        )
        session.add(v1_plan)
        await session.flush()
        session.add(
            PlanStep(
                plan_id=int(v1_plan.id),
                step_key="sync-1",
                script_name="sync_device_time",
                script_version="1.0.1",
                stage="init",
                sort_order=0,
                params={"timezone": "Asia/Shanghai"},
                enabled=True,
            )
        )
        session.add(
            PlanStep(
                plan_id=int(v1_plan.id),
                step_key="monkey-1",
                script_name="monkey_check",
                script_version="1.0.0",
                stage="patrol",
                sort_order=0,
                params={"max_offline_seconds": 600},
                enabled=True,
            )
        )
        session.add(
            PlanStep(
                plan_id=int(v1_plan.id),
                step_key="teardown-1",
                script_name="monkey_teardown",
                script_version="1.0.0",
                stage="teardown",
                sort_order=0,
                params={},
                enabled=True,
            )
        )
        anchor = Plan(
            name=f"u3-anchor-{uuid.uuid4().hex[:6]}",
            specialty_id=(
                await session.execute(
                    select(Specialty.id).where(Specialty.key == "monkey")
                )
            ).scalar_one(),
            created_by=V2_TRIGGER_ANCHOR_CREATED_BY,
        )
        session.add(anchor)
        await session.commit()
        v1_plan_id = int(v1_plan.id)
        anchor_id = int(anchor.id)

    plan_body = {
        "mode": "plan_id",
        "plan_id": v1_plan_id,
        "device_ids": [dev_a],
    }
    async with _client(app) as client:
        fp, _ = await _preview(client, plan_body)
        ok_resp = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(plan_body, fp),
        )
        anchor_resp = await client.post(
            "/api/v2/triggers/dispatch",
            json=_dispatch_body(
                {
                    "mode": "plan_id",
                    "plan_id": anchor_id,
                    "device_ids": [dev_b],
                },
                "stp-v2-trigger-v1:" + "b" * 64,
            ),
        )
    assert ok_resp.status_code == 200, ok_resp.text
    data = ok_resp.json()["data"]
    assert data["plan_id"] == v1_plan_id
    assert data["plan_id"] != anchor_id
    async with async_db_factory() as session:
        pr = await session.get(PlanRun, int(data["plan_run_id"]))
        assert pr.plan_id == v1_plan_id

    assert anchor_resp.status_code == 422, anchor_resp.text
    assert (
        anchor_resp.json()["detail"]["code"]
        == "SYSTEM_V2_ANCHOR_PLAN_FORBIDDEN"
    )


# ── 隔离 NATS：KV agent_version 2.x 能力判据 ────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_reads_v2_capability_from_isolated_nats_kv(
    monkeypatch, async_db_factory, live_nats_url
):
    _set_v2_env(monkeypatch, enabled=True)
    user = _user()
    await _seed_user(async_db_factory, user_id=7, username="qa_u3")
    await _seed_specialty(async_db_factory, "monkey")
    await _seed_core_scripts(async_db_factory)
    host_id, device_id = await _seed_host_device(
        async_db_factory, serial="U3-NATS", agent_capabilities=[]
    )
    settings = NatsSettings(
        stp_v2_nats_enabled=True, stp_v2_nats_url=live_nats_url
    )
    await connect_nats_bus(settings)
    try:
        await publish_host_capabilities(
            HostCapabilitiesIn(
                host_id=host_id,
                agent_version="2.0.0",
                capabilities=["finishing_guard_v2"],
                vbus_slot_count=4,
            )
        )
        app = _build_app(async_db_factory, user=user)
        body = _monkey_body([device_id])
        async with _client(app) as client:
            fp, preview_data = await _preview(client, body)
            assert preview_data["resolved_devices"][0]["host_v2_capable"] is True
            resp = await client.post(
                "/api/v2/triggers/dispatch", json=_dispatch_body(body, fp)
            )
        assert resp.status_code == 200, resp.text
        assert int(resp.json()["data"]["plan_run_id"]) > 0
    finally:
        await close_nats_bus()
        reset_nats_bus_for_tests()
