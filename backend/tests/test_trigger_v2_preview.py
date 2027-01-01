"""V2-S5 U2（#4686 / #4683 v1.2）：/api/v2/triggers catalog/devices/preview 隔离测试。

覆盖：
- ``STP_V2_*=0``：catalog/devices 返 200 ``v2_enabled=false``（零 NATS 连接/查询），
  preview 返 503 ``V2_TRIGGER_DISABLED``；
- 系统锚点 ``plan_id`` 返 422 ``SYSTEM_V2_ANCHOR_PLAN_FORBIDDEN``；
- catalog/devices/preview 响应 JSON 零 ``router_ip`` / 明文 ``password`` / 内网 IP / ``nats://``；
- 高危门禁：``usb_net`` 池 422、``skip_disarm`` 422、固件 object_key/64-hex sha256、
  VBUS 槽位、MTBF ``suite_id`` 缺失拦截；
- 稳定性 Stage 2 默认 ``sync_device_time``@1.0.1 ``Asia/Shanghai``；
- ``MAINTENANCE`` 租约 / open ``DeviceReturnDebt`` 阻断 ``device_return_debt_open``；
- 不可变确认指纹确定性、排序无关与任意字段漂移；
- 与 U1b ``admission_v2.compile_v2_steps`` 及 U1a ``is_vbus_flash_snapshot`` /
  ``resolve_run_offline_policy`` 联测 100% 互通；
- 隔离 ``nats:2.15.3-alpine -js`` 真实 KV 主机能力读取。
"""

from __future__ import annotations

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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.agent.contracts.device_return import OBLIGATION_FAMILIES
from backend.agent.contracts.specialty_registry import SPECIALTY_REGISTRY
from backend.api.routes.auth import get_current_active_user_async
from backend.api.routes.trigger_v2 import router as trigger_v2_router
from backend.api.schemas.telemetry_v2 import HostCapabilitiesIn
import backend.core.nats_bus as nats_bus_mod
from backend.core.nats_bus import (
    close_nats_bus,
    connect_nats_bus,
    reset_nats_bus_for_tests,
)
from backend.core.database import get_async_db, normalize_async_database_url
from backend.core.settings.v2_infra import NatsSettings, reset_v2_infra_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.project import Specialty, TestProject as ProjectRow
from backend.models.resource_pool import ResourceAllocation, ResourcePool
from backend.models.script import Script
from backend.models.suite import TestCase, TestSuite
from backend.services.admission_v2 import compile_v2_steps
from backend.services.plan_contract import V2_TRIGGER_ANCHOR_CREATED_BY
from backend.services.plan_run_offline_policy import resolve_run_offline_policy
from backend.services.telemetry_kv import publish_host_capabilities
import backend.services.trigger_v2 as trigger_v2_mod
from backend.services.vbus_flash_admission import is_vbus_flash_snapshot

_FINGERPRINT_RE = re.compile(r"^stp-v2-trigger-v1:[0-9a-f]{64}$")
_PRIVATE_IP_RE = re.compile(
    r"(?<![\w.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\w.])"
)
_HOST_IP_SEQ = itertools.count(21)
_SENSITIVE_IP = "192.168.10.21"
_POOL_IP = "192.168.10.20"
_POOL_NATS_URL = "nats://10.0.0.5:4222"
_POOL_SECRET = "pool-secret-pw"
_SECRET_STEP_PASSWORD = "step-secret-pw"

_CORE_SCRIPTS: tuple[tuple[str, str], ...] = (
    ("sync_device_time", "1.0.1"),
    ("teardown_network", "1.0.3"),
    ("setup_network", "1.0.0"),
    ("monkey_setup", "1.0.0"),
    ("monkey_check", "1.0.0"),
    ("monkey_teardown", "1.0.0"),
    ("flash_firmware", "1.4.9"),
    ("flash_firmware_unisoc_bsl_vbus", "1.0.0"),
    ("mtbf_setup", "1.0.0"),
    ("mtbf_check", "1.0.0"),
    ("mtbf_finish", "1.0.0"),
)


@pytest.fixture(autouse=True)
def _reset_trigger_state():
    reset_v2_infra_settings_cache()
    reset_nats_bus_for_tests()
    yield
    reset_v2_infra_settings_cache()
    reset_nats_bus_for_tests()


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


def _build_app(factory: async_sessionmaker[AsyncSession]) -> FastAPI:
    app = FastAPI()
    app.include_router(trigger_v2_router)

    async def _override_async_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_db] = _override_async_db
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(
        id=7, username="qa_u2", role="user", is_active=True
    )
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


def _assert_no_sensitive_text(text: str) -> None:
    lowered = text.lower()
    assert "router_ip" not in text
    assert "password" not in lowered
    assert _POOL_SECRET not in text
    assert _SECRET_STEP_PASSWORD not in text
    assert _POOL_IP not in text
    assert _SENSITIVE_IP not in text
    assert "10.0.0.5" not in text
    assert "nats://" not in text
    assert "subnet_cidr" not in lowered
    assert _PRIVATE_IP_RE.search(text) is None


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


async def _seed_core_specialties(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        existing = {
            str(row.key)
            for row in (
                await session.execute(select(Specialty))
            ).scalars().all()
        }
        for key, spec in SPECIALTY_REGISTRY.items():
            if key in existing:
                continue
            session.add(
                Specialty(
                    key=key,
                    display_name=spec.display_name,
                    sort_order=spec.sort_order,
                )
            )
        await session.commit()


async def _seed_core_scripts(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    for name, version in _CORE_SCRIPTS:
        await _seed_script(factory, name=name, version=version)


async def _seed_script(
    factory: async_sessionmaker[AsyncSession],
    *,
    name: str,
    version: str,
    active: bool = True,
    package_sha256: str | None = None,
) -> int:
    digest = hashlib.sha256(f"{name}@{version}".encode("utf-8")).hexdigest()
    async with factory() as session:
        row = Script(
            name=name,
            display_name=name,
            category="stability",
            script_type="python",
            version=version,
            nfs_path=f"/scripts/{name}/{version}/run.py",
            content_sha256=digest,
            package_sha256=package_sha256 or digest,
            capabilities=[],
            param_schema={},
            default_params={},
            is_active=active,
        )
        session.add(row)
        await session.commit()
        return int(row.id)


async def _seed_project(
    factory: async_sessionmaker[AsyncSession],
    *,
    project_key: str = "U2PROJ",
    display_name: str = "U2 Project",
    log_profile_version: int = 3,
    status: str = "ACTIVE",
) -> int:
    async with factory() as session:
        row = ProjectRow(
            project_key=project_key,
            display_name=display_name,
            jira_project_key="U2J",
            customer="internal",
            source="USER",
            status=status,
            log_profile_version=log_profile_version,
        )
        session.add(row)
        await session.commit()
        return int(row.id)


async def _seed_suite(
    factory: async_sessionmaker[AsyncSession],
    *,
    name: str = "u2-mtbf-suite",
    display_name: str = "U2 MTBF Suite",
    project_id: int | None = None,
    is_active: bool = True,
    case_count: int = 2,
) -> int:
    async with factory() as session:
        suite = TestSuite(
            name=name,
            display_name=display_name,
            project_id=project_id,
            is_active=is_active,
            root_config={},
        )
        session.add(suite)
        await session.flush()
        for idx in range(case_count):
            session.add(
                TestCase(
                    suite_id=int(suite.id),
                    name=f"case-{idx + 1}",
                    ordinal=idx,
                    times=1,
                    enabled=True,
                    exec_descs=[{"type": "testpoint"}],
                )
            )
        await session.commit()
        return int(suite.id)


async def _seed_pool(
    factory: async_sessionmaker[AsyncSession],
    *,
    resource_type: str = "wifi",
    config: dict | None = None,
    is_active: bool = True,
    max_concurrent_devices: int = 5,
    name: str | None = None,
) -> int:
    cfg = (
        config
        if config is not None
        else {
            "ssid": "lab-ssid",
            "band": "5g",
            "egress": "direct",
            "max_devices_per_host": 4,
            "router_ip": _POOL_IP,
            "password": _POOL_SECRET,
            "subnet_cidr": "192.168.10.0/24",
            "nats_url": _POOL_NATS_URL,
        }
    )
    async with factory() as session:
        pool = ResourcePool(
            name=name or f"u2-pool-{uuid.uuid4().hex[:8]}",
            resource_type=resource_type,
            config=cfg,
            max_concurrent_devices=max_concurrent_devices,
            is_active=is_active,
        )
        session.add(pool)
        await session.commit()
        return int(pool.id)


def _next_host_ip() -> str:
    octet = ((next(_HOST_IP_SEQ) - 1) % 230) + 21
    return f"192.168.10.{octet}"


async def _seed_host(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str | None = None,
    status: str = "ONLINE",
    agent_capabilities: list[str] | None = None,
    ip: str | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    host_ip = ip or _next_host_ip()
    hid = host_id or f"u2-host-{uuid.uuid4().hex[:8]}"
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
                ip=host_ip,
                ip_address=host_ip,
                status=status,
                last_heartbeat=now,
                last_agent_instance_id="inst-u2",
                agent_capabilities=caps,
            )
        )
        await session.commit()
    return hid


async def _seed_device(
    factory: async_sessionmaker[AsyncSession],
    host_id: str,
    *,
    status: str = "ONLINE",
    serial: str | None = None,
    lease_generation: int = 0,
) -> int:
    now = datetime.now(timezone.utc)
    online = status == "ONLINE"
    async with factory() as session:
        device = Device(
            serial=serial or f"u2-dev-{uuid.uuid4().hex[:8]}",
            host_id=host_id,
            model="NX3",
            platform="MTK",
            status=status,
            adb_state="device" if online else "offline",
            adb_connected=online,
            last_seen=now,
            lease_generation=lease_generation,
        )
        session.add(device)
        await session.commit()
        return int(device.id)


async def _seed_host_device(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str | None = None,
    host_status: str = "ONLINE",
    device_status: str = "ONLINE",
    serial: str | None = None,
    agent_capabilities: list[str] | None = None,
    lease_generation: int = 0,
) -> tuple[str, int]:
    hid = await _seed_host(
        factory,
        host_id=host_id,
        status=host_status,
        agent_capabilities=agent_capabilities,
    )
    did = await _seed_device(
        factory,
        hid,
        status=device_status,
        serial=serial,
        lease_generation=lease_generation,
    )
    return hid, did


async def _seed_lease(
    factory: async_sessionmaker[AsyncSession],
    *,
    device_id: int,
    host_id: str,
    lease_type: str,
    job_id: int | None = None,
    generation: int = 1,
) -> int:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        lease = DeviceLease(
            device_id=device_id,
            job_id=job_id,
            host_id=host_id,
            lease_type=lease_type,
            status=LeaseStatus.ACTIVE.value,
            fencing_token=f"{device_id}:{generation}",
            lease_generation=generation,
            agent_instance_id="platform",
            reason="u2-test",
            holder="platform",
            acquired_at=now,
            renewed_at=now,
            expires_at=now + timedelta(hours=1),
        )
        session.add(lease)
        await session.commit()
        return int(lease.id)


async def _seed_debt(
    factory: async_sessionmaker[AsyncSession],
    *,
    device_id: int,
    family: str = "flash_integrity",
) -> int:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        debt = DeviceReturnDebt(
            device_id=device_id,
            family=family,
            source_kind="job",
            source_job_id=None,
            cause="failed",
            state="open",
            created_at=now,
        )
        session.add(debt)
        await session.commit()
        return int(debt.id)


async def _seed_queued_occupancy(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str,
    device_id: int,
    plan_id: int,
    status: str = PlanRunStatus.QUEUED.value,
) -> int:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        run = PlanRun(
            plan_id=plan_id,
            status=status,
            run_type="MANUAL",
            plan_snapshot={"plan": {}, "steps": []},
            run_context={"execution_engine": "v2"},
            started_at=now,
        )
        session.add(run)
        await session.flush()
        prh = PlanRunHost(
            plan_run_id=int(run.id),
            host_id=host_id,
            device_count=1,
            status="QUEUED",
        )
        session.add(prh)
        await session.flush()
        session.add(
            PlanRunTargetDevice(
                plan_run_id=int(run.id),
                plan_run_host_id=int(prh.id),
                device_id=device_id,
                host_id_snapshot=host_id,
                sort_order=0,
            )
        )
        await session.commit()
        return int(run.id)


async def _seed_plan(
    factory: async_sessionmaker[AsyncSession],
    *,
    specialty_key: str | None = None,
    project_id: int | None = None,
    suite_id: int | None = None,
    steps: list[dict] | None = None,
    created_by: str = "tester",
    timeout_seconds: int = 3600,
) -> int:
    specialty_id: int | None = None
    if specialty_key:
        specialty_id = await _seed_specialty(factory, specialty_key)
    async with factory() as session:
        plan = Plan(
            name=f"u2-plan-{uuid.uuid4().hex[:8]}",
            description="u2 test plan",
            timeout_seconds=timeout_seconds,
            specialty_id=specialty_id,
            project_id=project_id,
            suite_id=suite_id,
            created_by=created_by,
        )
        session.add(plan)
        await session.flush()
        for idx, spec in enumerate(steps or []):
            session.add(
                PlanStep(
                    plan_id=int(plan.id),
                    step_key=str(spec.get("step_key") or f"step-{idx + 1}"),
                    script_name=str(spec["script_name"]),
                    script_version=str(spec["script_version"]),
                    stage=str(spec.get("stage") or "init"),
                    sort_order=int(spec.get("sort_order", idx)),
                    timeout_seconds=spec.get("timeout_seconds"),
                    params=spec.get("params"),
                    retry=int(spec.get("retry", 0)),
                    enabled=bool(spec.get("enabled", True)),
                )
            )
        await session.commit()
        return int(plan.id)


async def _seed_active_allocation(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str,
    device_id: int,
    plan_id: int,
    pool_id: int,
) -> None:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        run = PlanRun(
            plan_id=plan_id,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            plan_snapshot={"plan": {}, "steps": []},
            run_context={"execution_engine": "v2"},
            started_at=now,
        )
        session.add(run)
        await session.flush()
        job = JobInstance(
            plan_run_id=int(run.id),
            plan_id=plan_id,
            device_id=device_id,
            host_id=host_id,
            status="PENDING",
            pipeline_def={"workflow_version": 2, "v2_steps": []},
        )
        session.add(job)
        await session.flush()
        session.add(
            ResourceAllocation(
                job_instance_id=int(job.id),
                resource_pool_id=pool_id,
                device_id=device_id,
                allocated_params={},
            )
        )
        await session.commit()


def _monkey_body(
    device_ids: list[int],
    *,
    steps: list[dict] | None = None,
    **extra,
) -> dict:
    body = {
        "mode": "declarative",
        "specialty_key": "monkey",
        "device_ids": device_ids,
        "steps": steps
        if steps is not None
        else [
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


def _flash_body(
    device_ids: list[int],
    *,
    action: str = "script:flash_firmware",
    version: str = "1.4.9",
    params: dict | None = None,
    specialty_key: str = "ops",
    **extra,
) -> dict:
    body = {
        "mode": "declarative",
        "specialty_key": specialty_key,
        "device_ids": device_ids,
        "steps": [
            {
                "step_id": "flash-1",
                "stage": "WORKFLOW_STAGE_FLASH",
                "action": action,
                "action_version": version,
                "params": params or {},
            }
        ],
    }
    body.update(extra)
    return body


# ── 开关门禁：STP_V2_*=0 200/503 且零 NATS ────────────────────────────────────


@pytest.mark.asyncio
async def test_disabled_surface_returns_degraded_and_zero_nats(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=False)
    calls = {"connect": 0, "kv": 0}

    async def _fail_connect(self, *args, **kwargs):
        calls["connect"] += 1
        raise AssertionError("disabled trigger API must not connect NATS")

    async def _fail_kv(*args, **kwargs):
        calls["kv"] += 1
        raise AssertionError("disabled trigger API must not query NATS KV")

    monkeypatch.setattr(nats_bus_mod.NatsBus, "connect", _fail_connect)
    monkeypatch.setattr(trigger_v2_mod, "read_host_capabilities", _fail_kv)

    app = _build_app(async_db_factory)
    async with _client(app) as client:
        catalog = await client.get("/api/v2/triggers/catalog")
        devices = await client.get("/api/v2/triggers/devices")
        preview = await client.post("/api/v2/triggers/preview", json={})

    assert catalog.status_code == 200, catalog.text
    assert catalog.json()["data"]["v2_enabled"] is False
    assert catalog.json()["data"]["degraded"] is True
    assert catalog.json()["data"]["degraded_code"] == "V2_DISABLED"
    assert catalog.json()["data"]["projects"] == []
    assert devices.status_code == 200, devices.text
    assert devices.json()["data"]["v2_enabled"] is False
    assert devices.json()["data"]["kv_available"] is False
    assert devices.json()["data"]["devices"] == []
    assert preview.status_code == 503, preview.text
    assert preview.json()["detail"]["code"] == "V2_TRIGGER_DISABLED"
    assert calls == {"connect": 0, "kv": 0}


# ── catalog 脱敏与摘要 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_catalog_lists_safe_surface_and_redacts_secrets(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_specialties(async_db_factory)
    project_id = await _seed_project(async_db_factory)
    await _seed_core_scripts(async_db_factory)
    await _seed_script(
        async_db_factory, name="monkey_check", version="0.9.0", active=False
    )
    pool_id = await _seed_pool(async_db_factory, max_concurrent_devices=5)
    await _seed_pool(
        async_db_factory,
        resource_type="usb_net",
        config={"ssid": "usb-ssid", "egress": "direct"},
    )
    await _seed_pool(
        async_db_factory,
        resource_type="wifi",
        is_active=False,
        config={"ssid": "disabled-wifi", "egress": "direct"},
    )
    suite_id = await _seed_suite(
        async_db_factory, project_id=project_id, case_count=2
    )
    host_id, device_id = await _seed_host_device(async_db_factory)
    plan_id = await _seed_plan(async_db_factory, specialty_key="monkey")
    await _seed_active_allocation(
        async_db_factory,
        host_id=host_id,
        device_id=device_id,
        plan_id=plan_id,
        pool_id=pool_id,
    )

    app = _build_app(async_db_factory)
    async with _client(app) as client:
        resp = await client.get("/api/v2/triggers/catalog")
    assert resp.status_code == 200, resp.text
    text = resp.text
    _assert_no_sensitive_text(text)
    data = resp.json()["data"]
    assert data["v2_enabled"] is True
    assert data["degraded"] is False

    assert [p["project_key"] for p in data["projects"]] == ["U2PROJ"]
    assert data["projects"][0]["log_profile_version"] == 3

    spec_keys = {item["key"] for item in data["specialties"]}
    assert {"monkey", "mtbf", "flash", "ops"} <= spec_keys
    monkey_spec = next(item for item in data["specialties"] if item["key"] == "monkey")
    assert monkey_spec["requires_standard_presteps"] is True
    assert any(
        pre["script_name"] == "sync_device_time"
        for pre in monkey_spec["standard_presteps"]
    )

    scripts = {item["name"]: item for item in data["scripts"]}
    assert "sync_device_time" in scripts
    sync_versions = [v["version"] for v in scripts["sync_device_time"]["active_versions"]]
    assert sync_versions == ["1.0.1"]
    monkey_versions = [v["version"] for v in scripts["monkey_check"]["active_versions"]]
    assert monkey_versions == ["1.0.0"]
    assert all("nfs_path" not in v for v in scripts["monkey_check"]["active_versions"])

    assert len(data["network_pools"]) == 1
    pool = data["network_pools"][0]
    assert pool["id"] == pool_id
    assert pool["resource_type"] == "wifi"
    assert pool["egress"] == "direct"
    assert pool["ssid"] == "lab-ssid"
    assert pool["band"] == "5g"
    assert pool["max_devices_per_host"] == 4
    assert pool["max_concurrent_devices"] == 5
    assert pool["active_devices"] == 1
    assert pool["available_capacity"] == 4
    assert "router_ip" not in pool
    assert "password" not in pool
    assert "config" not in pool

    suites = {item["id"]: item for item in data["mtbf_suites"]}
    assert suites[suite_id]["case_count"] == 2
    assert suites[suite_id]["name"] == "u2-mtbf-suite"
    assert "sync_device_time" in data["builtin_actions"]
    assert "stop_process" in data["builtin_actions"]


# ── devices 可用性 / 欠账 / 租约 / 排队 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_devices_reports_availability_debt_lease_queue_and_no_ip_leak(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    host_id = await _seed_host(async_db_factory)
    free_id = await _seed_device(
        async_db_factory, host_id, serial="u2-free", lease_generation=2
    )
    debt_id = await _seed_device(async_db_factory, host_id, serial="u2-debt")
    await _seed_debt(async_db_factory, device_id=debt_id, family="flash_integrity")
    maint_id = await _seed_device(
        async_db_factory, host_id, status="MAINTENANCE", serial="u2-maint"
    )
    await _seed_lease(
        async_db_factory,
        device_id=maint_id,
        host_id=host_id,
        lease_type=LeaseType.MAINTENANCE.value,
    )
    busy_id = await _seed_device(async_db_factory, host_id, serial="u2-busy")
    await _seed_lease(
        async_db_factory,
        device_id=busy_id,
        host_id=host_id,
        lease_type=LeaseType.JOB.value,
    )
    queued_id = await _seed_device(async_db_factory, host_id, serial="u2-queued")
    plan_id = await _seed_plan(async_db_factory, specialty_key="monkey")
    queued_run_id = await _seed_queued_occupancy(
        async_db_factory, host_id=host_id, device_id=queued_id, plan_id=plan_id
    )
    offline_id = await _seed_device(
        async_db_factory, host_id, status="OFFLINE", serial="u2-offline"
    )
    offline_host_id = await _seed_host(
        async_db_factory, status="OFFLINE", agent_capabilities=[]
    )
    offline_host_dev_id = await _seed_device(
        async_db_factory, offline_host_id, serial="u2-host-offline"
    )

    app = _build_app(async_db_factory)
    async with _client(app) as client:
        resp = await client.get("/api/v2/triggers/devices", params={"limit": 50})
    assert resp.status_code == 200, resp.text
    _assert_no_sensitive_text(resp.text)
    data = resp.json()["data"]
    assert data["v2_enabled"] is True
    assert data["total"] >= 7
    items = {item["device_id"]: item for item in data["devices"]}

    free_item = items[free_id]
    assert free_item["available"] is True
    assert free_item["availability"] == "available"
    assert free_item["device_online"] is True
    assert free_item["host_online"] is True
    assert free_item["host_v2_capable"] is True
    assert free_item["blocking_reasons"] == []
    assert free_item["lease_generation"] == 2

    debt_item = items[debt_id]
    assert debt_item["available"] is False
    assert debt_item["device_return_debt_open"] is True
    assert debt_item["open_debt_families"] == ["flash_integrity"]
    assert "device_return_debt_open" in debt_item["blocking_reasons"]
    assert debt_item["availability"] == "blocked"

    maint_item = items[maint_id]
    assert maint_item["available"] is False
    assert maint_item["maintenance_lease"] is True
    assert maint_item["device_return_debt_open"] is True
    assert "device_return_debt_open" in maint_item["blocking_reasons"]

    busy_item = items[busy_id]
    assert busy_item["available"] is False
    assert busy_item["availability"] == "busy"
    assert busy_item["active_lease"] is not None
    assert busy_item["active_lease"]["lease_type"] == LeaseType.JOB.value
    assert "device_busy" in busy_item["blocking_reasons"]

    queued_item = items[queued_id]
    assert queued_item["available"] is False
    assert queued_item["queued_plan_runs"] == [queued_run_id]
    assert "device_queued" in queued_item["blocking_reasons"]

    offline_item = items[offline_id]
    assert offline_item["available"] is False
    assert offline_item["device_online"] is False
    assert "device_offline" in offline_item["blocking_reasons"]

    host_offline_item = items[offline_host_dev_id]
    assert host_offline_item["host_online"] is False
    assert host_offline_item["host_v2_capable"] is False
    assert "host_offline" in host_offline_item["blocking_reasons"]
    assert "host_not_v2_capable" in host_offline_item["blocking_reasons"]

    async with _client(app) as client:
        filtered = await client.get(
            "/api/v2/triggers/devices",
            params={"device_ids": f"{free_id},{debt_id}"},
        )
    assert filtered.status_code == 200, filtered.text
    assert [d["device_id"] for d in filtered.json()["data"]["devices"]] == [
        free_id,
        debt_id,
    ]


# ── preview：稳定性 Stage 2 默认前置 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_declarative_stability_injects_sync_device_time_default(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)

    async with _client(app) as client:
        resp = await client.post(
            "/api/v2/triggers/preview", json=_monkey_body([device_id])
        )
    assert resp.status_code == 200, resp.text
    _assert_no_sensitive_text(resp.text)
    data = resp.json()["data"]
    assert data["v2_enabled"] is True
    steps = data["v2_steps"]
    sync_steps = [s for s in steps if s["action_name"] == "sync_device_time"]
    assert len(sync_steps) == 1
    sync = sync_steps[0]
    assert sync["stage"] == "WORKFLOW_STAGE_PRE_TEST"
    assert sync["action_kind"] == "ACTION_KIND_SCRIPT"
    assert sync["action"] == "script:sync_device_time"
    assert sync["action_version"] == "1.0.1"
    assert sync["params"] == {"timezone": "Asia/Shanghai"}
    assert sync["sort_order"] < next(
        s["sort_order"] for s in steps if s["step_id"] == "noop-1"
    )
    assert _FINGERPRINT_RE.fullmatch(data["confirmation_fingerprint"] or "")
    snapshot = data["plan_snapshot"]
    assert snapshot["workflow_version"] == 2
    assert compile_v2_steps(snapshot) == snapshot["v2_steps"]

    # 显式声明不存在的 sync_device_time 版本 → 422
    bad_body = _monkey_body(
        [device_id],
        steps=[
            {
                "step_id": "sync-bad",
                "stage": "WORKFLOW_STAGE_PRE_TEST",
                "action": "script:sync_device_time",
                "action_version": "9.9.9",
                "params": {"timezone": "Asia/Shanghai"},
            }
        ],
    )
    async with _client(app) as client:
        bad_resp = await client.post("/api/v2/triggers/preview", json=bad_body)
    assert bad_resp.status_code == 422, bad_resp.text
    assert bad_resp.json()["detail"]["code"] == "SCRIPT_VERSION_UNAVAILABLE"


# ── preview：高危参数硬门禁 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_rejects_skip_disarm_and_credentials(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)

    async with _client(app) as client:
        top_resp = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body([device_id], skip_disarm=True),
        )
        step_resp = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body(
                [device_id],
                steps=[
                    {
                        "step_id": "noop-1",
                        "stage": "WORKFLOW_STAGE_TEST_LAUNCH",
                        "action": "builtin:noop",
                        "params": {"skip_disarm": True},
                    }
                ],
            ),
        )
        cred_resp = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body(
                [device_id],
                steps=[
                    {
                        "step_id": "setup-net",
                        "stage": "WORKFLOW_STAGE_PRE_TEST",
                        "action": "script:setup_network",
                        "action_version": "1.0.0",
                        "params": {"password": _SECRET_STEP_PASSWORD},
                    }
                ],
            ),
        )
    assert top_resp.status_code == 422, top_resp.text
    assert top_resp.json()["detail"]["code"] == "SKIP_DISARM_FORBIDDEN"
    assert step_resp.status_code == 422, step_resp.text
    assert step_resp.json()["detail"]["code"] == "SKIP_DISARM_FORBIDDEN"
    assert cred_resp.status_code == 422, cred_resp.text
    assert cred_resp.json()["detail"]["code"] == "CREDENTIAL_IN_STEP_PARAMS_FORBIDDEN"
    assert _SECRET_STEP_PASSWORD not in cred_resp.text


@pytest.mark.asyncio
async def test_preview_rejects_nested_params_json(monkeypatch, async_db_factory):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)
    nested_secret = "nested-secret-pw"

    async with _client(app) as client:
        for params in (
            {"params_json": '{"password": "' + nested_secret + '"}'},
            {"nested": {"Params_Json": '{"password": "' + nested_secret + '"}'}},
            {"items": [{"PARAMS_JSON": "{}"}]},
        ):
            resp = await client.post(
                "/api/v2/triggers/preview",
                json=_monkey_body(
                    [device_id],
                    steps=[
                        {
                            "step_id": "noop-1",
                            "stage": "WORKFLOW_STAGE_TEST_LAUNCH",
                            "action": "builtin:noop",
                            "params": params,
                        }
                    ],
                ),
            )
            assert resp.status_code == 422, resp.text
            assert resp.json()["detail"]["code"] == "PARAMS_JSON_FORBIDDEN"
            assert nested_secret not in resp.text


@pytest.mark.asyncio
async def test_host_v2_capable_rejects_v1_only_capabilities(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    v1_host = await _seed_host(
        async_db_factory,
        agent_capabilities=["usb_net", "flash", "finishing_guard_v2"],
    )
    v1_dev = await _seed_device(async_db_factory, v1_host, serial="u2-v1-only")
    v2_host = await _seed_host(
        async_db_factory, agent_capabilities=["v2_six_stage"]
    )
    v2_dev = await _seed_device(async_db_factory, v2_host, serial="u2-v2-cap")
    app = _build_app(async_db_factory)

    async with _client(app) as client:
        resp = await client.get(
            "/api/v2/triggers/devices",
            params={"device_ids": f"{v1_dev},{v2_dev}"},
        )
    assert resp.status_code == 200, resp.text
    items = {item["device_id"]: item for item in resp.json()["data"]["devices"]}
    assert items[v1_dev]["host_v2_capable"] is False
    assert "host_not_v2_capable" in items[v1_dev]["blocking_reasons"]
    assert items[v1_dev]["available"] is False
    assert items[v2_dev]["host_v2_capable"] is True

    # 正反直测能力集判据与 KV agent_version 分支
    assert trigger_v2_mod._host_v2_capable(
        SimpleNamespace(agent_capabilities=["usb_net", "flash"]), None
    ) is False
    assert trigger_v2_mod._host_v2_capable(
        SimpleNamespace(agent_capabilities=["finishing_guard_v2", "atomic_commit"]),
        None,
    ) is False
    assert trigger_v2_mod._host_v2_capable(
        SimpleNamespace(agent_capabilities=["v2_six_stage"]), None
    ) is True
    assert trigger_v2_mod._host_v2_capable(
        None,
        SimpleNamespace(capabilities=["usb_net"], agent_version="1.9.9"),
    ) is False
    assert trigger_v2_mod._host_v2_capable(
        None,
        SimpleNamespace(capabilities=["finishing_guard_v2"], agent_version="2.0.0"),
    ) is True


@pytest.mark.asyncio
async def test_preview_firmware_and_vbus_slot_gates(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)
    sha = "a" * 64

    async with _client(app) as client:
        no_key = await client.post(
            "/api/v2/triggers/preview", json=_flash_body([device_id])
        )
        no_sha = await client.post(
            "/api/v2/triggers/preview",
            json=_flash_body(
                [device_id], firmware_object_key="firmware/u2/fw.zip"
            ),
        )
        bad_sha = await client.post(
            "/api/v2/triggers/preview",
            json=_flash_body(
                [device_id],
                firmware_object_key="firmware/u2/fw.zip",
                firmware_manifest_sha256="not-a-sha",
            ),
        )
        no_slot = await client.post(
            "/api/v2/triggers/preview",
            json=_flash_body(
                [device_id],
                action="script:flash_firmware_unisoc_bsl_vbus",
                version="1.0.0",
                params={"trigger_mode": "vbus_cycle"},
                firmware_object_key="firmware/u2/fw.zip",
                firmware_manifest_sha256=sha,
            ),
        )
        ok_vbus = await client.post(
            "/api/v2/triggers/preview",
            json=_flash_body(
                [device_id],
                action="script:flash_firmware_unisoc_bsl_vbus",
                version="1.0.0",
                params={"trigger_mode": "vbus_cycle"},
                firmware_object_key="firmware/u2/fw.zip",
                firmware_manifest_sha256=sha,
                vbus_slot="1-2:3",
                specialty_key="flash",
            ),
        )

    assert no_key.status_code == 422, no_key.text
    assert no_key.json()["detail"]["code"] == "FIRMWARE_OBJECT_KEY_REQUIRED"
    assert no_sha.status_code == 422, no_sha.text
    assert no_sha.json()["detail"]["code"] == "FIRMWARE_SHA256_REQUIRED"
    assert bad_sha.status_code == 422, bad_sha.text
    assert bad_sha.json()["detail"]["code"] == "FIRMWARE_SHA256_INVALID"
    assert no_slot.status_code == 422, no_slot.text
    assert no_slot.json()["detail"]["code"] == "VBUS_SLOT_REQUIRED"
    assert ok_vbus.status_code == 200, ok_vbus.text
    data = ok_vbus.json()["data"]
    assert data["firmware_object_key"] == "firmware/u2/fw.zip"
    assert data["firmware_manifest_sha256"] == sha
    assert data["vbus_slot"] == "1-2:3"
    flash_step = data["v2_steps"][0]
    assert flash_step["action"] == "script:flash_firmware_unisoc_bsl_vbus"
    assert flash_step["action_version"] == "1.0.0"
    assert flash_step["params"]["vbus_slot"] == "1-2:3"
    assert flash_step["params"]["firmware_object_key"] == "firmware/u2/fw.zip"
    assert flash_step["params"]["firmware_manifest_sha256"] == sha
    assert "@" not in flash_step["action"]
    assert _FINGERPRINT_RE.fullmatch(data["confirmation_fingerprint"] or "")


@pytest.mark.asyncio
async def test_preview_network_pool_gates_and_teardown_pairing(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    wifi_pool_id = await _seed_pool(
        async_db_factory,
        max_concurrent_devices=5,
        config={
            "ssid": "lab-ssid",
            "band": "5g",
            "egress": "direct",
            "router_ip": _POOL_IP,
            "password": _POOL_SECRET,
            "subnet_cidr": "192.168.10.0/24",
            "nats_url": _POOL_NATS_URL,
        },
    )
    usb_pool_id = await _seed_pool(
        async_db_factory,
        resource_type="usb_net",
        config={"ssid": "usb-ssid", "egress": "direct"},
    )
    app = _build_app(async_db_factory)
    setup_step = {
        "step_id": "setup-net",
        "stage": "WORKFLOW_STAGE_PRE_TEST",
        "action": "script:setup_network",
        "action_version": "1.0.0",
        "params": {"resource_type": "wifi"},
    }

    async with _client(app) as client:
        usb_resp = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body(
                [device_id], steps=[setup_step], network_pool_id=usb_pool_id
            ),
        )
        missing_pool = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body([device_id], steps=[setup_step]),
        )
        no_consumer = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body(
                [device_id],
                steps=[
                    {
                        "step_id": "noop-1",
                        "stage": "WORKFLOW_STAGE_TEST_LAUNCH",
                        "action": "builtin:noop",
                        "params": {},
                    }
                ],
                network_pool_id=wifi_pool_id,
            ),
        )
        ok_resp = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body(
                [device_id], steps=[setup_step], network_pool_id=wifi_pool_id
            ),
        )
        wrong_location = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body(
                [device_id],
                steps=[
                    {
                        **setup_step,
                        "params": {
                            "resource_type": "wifi",
                            "network_pool_id": wifi_pool_id,
                        },
                    }
                ],
            ),
        )

    assert usb_resp.status_code == 422, usb_resp.text
    assert usb_resp.json()["detail"]["code"] == "V2_TRIGGER_USBNET_POOL_UNSUPPORTED"
    assert missing_pool.status_code == 422, missing_pool.text
    assert missing_pool.json()["detail"]["code"] == "NETWORK_POOL_REQUIRED"
    assert no_consumer.status_code == 422, no_consumer.text
    assert (
        no_consumer.json()["detail"]["code"]
        == "NETWORK_POOL_REQUIRES_NETWORK_STEP"
    )
    assert wrong_location.status_code == 422, wrong_location.text
    assert (
        wrong_location.json()["detail"]["code"]
        == "NETWORK_POOL_ID_LOCATION_INVALID"
    )
    assert ok_resp.status_code == 200, ok_resp.text
    _assert_no_sensitive_text(ok_resp.text)
    data = ok_resp.json()["data"]
    steps = data["v2_steps"]
    teardown = [
        s
        for s in steps
        if s["action_name"] == "teardown_network"
        and s["stage"] == "WORKFLOW_STAGE_POST_5A_DISARM"
    ]
    assert len(teardown) == 1
    assert teardown[0]["action"] == "script:teardown_network"
    assert teardown[0]["action_version"] == "1.0.3"
    assert teardown[0]["params"] == {}
    setup_step_out = next(s for s in steps if s["step_id"] == "setup-net")
    assert "network_pool_id" not in setup_step_out["params"]
    snapshot = data["plan_snapshot"]
    assert snapshot["network_pool_id"] == wifi_pool_id
    assert "network_pool_id" not in data["run_context"]
    assert data["run_context"] == {"execution_engine": "v2"}
    # 单一落位：network_pool_id 仅出现在 plan_snapshot 顶层
    assert "network_pool_id" not in json_dumps_steps(snapshot["v2_steps"])
    assert json_dumps_steps(snapshot).count('"network_pool_id"') == 1
    assert "password" not in json_dumps_steps(snapshot).lower()


def json_dumps_steps(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@pytest.mark.asyncio
async def test_preview_mtbf_suite_gate(monkeypatch, async_db_factory):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    project_id = await _seed_project(async_db_factory)
    inactive_suite_id = await _seed_suite(
        async_db_factory, name="u2-inactive-suite", is_active=False, case_count=1
    )
    active_suite_id = await _seed_suite(
        async_db_factory,
        name="u2-active-suite",
        project_id=project_id,
        case_count=1,
    )
    app = _build_app(async_db_factory)
    mtbf_steps = [
        {
            "step_id": "mtbf-setup",
            "stage": "WORKFLOW_STAGE_PRE_TEST",
            "action": "script:mtbf_setup",
            "action_version": "1.0.0",
            "params": {},
        }
    ]

    async with _client(app) as client:
        missing = await client.post(
            "/api/v2/triggers/preview",
            json={
                "mode": "declarative",
                "specialty_key": "mtbf",
                "device_ids": [device_id],
                "steps": mtbf_steps,
            },
        )
        inactive = await client.post(
            "/api/v2/triggers/preview",
            json={
                "mode": "declarative",
                "specialty_key": "mtbf",
                "device_ids": [device_id],
                "steps": mtbf_steps,
                "suite_id": inactive_suite_id,
            },
        )
        ok_resp = await client.post(
            "/api/v2/triggers/preview",
            json={
                "mode": "declarative",
                "specialty_key": "mtbf",
                "device_ids": [device_id],
                "steps": mtbf_steps,
                "suite_id": active_suite_id,
                "project_id": project_id,
            },
        )

    assert missing.status_code == 422, missing.text
    assert missing.json()["detail"]["code"] == "MTBF_SUITE_REQUIRED"
    assert inactive.status_code == 422, inactive.text
    assert inactive.json()["detail"]["code"] == "MTBF_SUITE_UNAVAILABLE"
    assert ok_resp.status_code == 200, ok_resp.text
    data = ok_resp.json()["data"]
    assert data["suite_id"] == active_suite_id
    assert data["plan_snapshot"]["suite_id"] == active_suite_id
    assert _FINGERPRINT_RE.fullmatch(data["confirmation_fingerprint"] or "")


# ── plan_id 模式与 H3 系统锚点 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_plan_id_anchor_forbidden_and_v1_derivation(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    project_id = await _seed_project(async_db_factory)
    anchor_plan_id = await _seed_plan(
        async_db_factory,
        specialty_key="monkey",
        project_id=project_id,
        created_by=V2_TRIGGER_ANCHOR_CREATED_BY,
        steps=[],
    )
    v1_plan_id = await _seed_plan(
        async_db_factory,
        specialty_key="monkey",
        project_id=project_id,
        steps=[
            {
                "step_key": "sync-1",
                "script_name": "sync_device_time",
                "script_version": "1.0.1",
                "stage": "init",
                "sort_order": 0,
                "params": {"timezone": "Asia/Shanghai"},
            },
            {
                "step_key": "flash-1",
                "script_name": "flash_firmware",
                "script_version": "1.4.9",
                "stage": "init",
                "sort_order": 1,
                "params": {"trigger_mode": "vbus_cycle"},
            },
            {
                "step_key": "monkey-1",
                "script_name": "monkey_check",
                "script_version": "1.0.0",
                "stage": "patrol",
                "sort_order": 0,
                "params": {"max_offline_seconds": 900},
            },
            {
                "step_key": "teardown-1",
                "script_name": "monkey_teardown",
                "script_version": "1.0.0",
                "stage": "teardown",
                "sort_order": 0,
                "params": {},
            },
        ],
    )
    app = _build_app(async_db_factory)
    base = {
        "mode": "plan_id",
        "plan_id": anchor_plan_id,
        "device_ids": [device_id],
    }

    async with _client(app) as client:
        anchor_resp = await client.post("/api/v2/triggers/preview", json=base)
        ok_resp = await client.post(
            "/api/v2/triggers/preview",
            json={
                "mode": "plan_id",
                "plan_id": v1_plan_id,
                "device_ids": [device_id],
                "firmware_object_key": "firmware/u2/fw.zip",
                "firmware_manifest_sha256": "b" * 64,
                "vbus_slot": "1-4.2",
            },
        )

    assert anchor_resp.status_code == 422, anchor_resp.text
    assert (
        anchor_resp.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_FORBIDDEN"
    )
    assert ok_resp.status_code == 200, ok_resp.text
    data = ok_resp.json()["data"]
    assert data["mode"] == "plan_id"
    assert data["plan_id"] == v1_plan_id
    assert data["specialty_key"] == "monkey"
    steps = {s["step_id"]: s for s in data["v2_steps"]}
    assert steps["flash-1"]["stage"] == "WORKFLOW_STAGE_FLASH"
    assert steps["flash-1"]["action"] == "script:flash_firmware"
    assert steps["flash-1"]["action_version"] == "1.4.9"
    assert steps["flash-1"]["params"]["firmware_object_key"] == "firmware/u2/fw.zip"
    assert steps["flash-1"]["params"]["firmware_manifest_sha256"] == "b" * 64
    assert steps["flash-1"]["params"]["vbus_slot"] == "1-4.2"
    assert steps["sync-1"]["stage"] == "WORKFLOW_STAGE_PRE_TEST"
    assert steps["monkey-1"]["stage"] == "WORKFLOW_STAGE_LOOP_4A_MONITOR"
    assert steps["teardown-1"]["stage"] == "WORKFLOW_STAGE_POST_5A_DISARM"
    assert all("@" not in s["action"] for s in data["v2_steps"])
    assert "params_json" not in json_dumps_steps(data["v2_steps"])
    assert _FINGERPRINT_RE.fullmatch(data["confirmation_fingerprint"] or "")
    assert compile_v2_steps(data["plan_snapshot"]) == data["plan_snapshot"]["v2_steps"]


# ── 欠账 / MAINTENANCE 确定性阻断 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_debt_and_maintenance_are_deterministic_fatal(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    host_id = await _seed_host(async_db_factory)
    free_id = await _seed_device(async_db_factory, host_id, serial="u2-free")
    debt_id = await _seed_device(async_db_factory, host_id, serial="u2-debt")
    await _seed_debt(async_db_factory, device_id=debt_id, family="flash_integrity")
    maint_id = await _seed_device(
        async_db_factory, host_id, status="MAINTENANCE", serial="u2-maint"
    )
    await _seed_lease(
        async_db_factory,
        device_id=maint_id,
        host_id=host_id,
        lease_type=LeaseType.MAINTENANCE.value,
    )
    app = _build_app(async_db_factory)

    async with _client(app) as client:
        resp = await client.post(
            "/api/v2/triggers/preview",
            json=_monkey_body([free_id, debt_id, maint_id]),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    fatal = [b for b in data["fatal_blockers"] if b["code"] == "device_return_debt_open"]
    assert {b["device_id"] for b in fatal} == {debt_id, maint_id}
    resolved = {dev["device_id"]: dev for dev in data["resolved_devices"]}
    assert resolved[free_id]["available"] is True
    assert resolved[debt_id]["available"] is False
    assert resolved[debt_id]["device_return_debt_open"] is True
    assert "device_return_debt_open" in resolved[debt_id]["blocking_reasons"]
    assert resolved[maint_id]["available"] is False
    assert resolved[maint_id]["maintenance_lease"] is True
    assert "device_return_debt_open" in resolved[maint_id]["blocking_reasons"]
    assert data["confirmation_fingerprint"] is None
    assert any(
        item["code"] == "device_return_debt_open"
        and item["severity"] == "blocking"
        for item in data["confirmation_items"]
    )


# ── 确认指纹：确定性与漂移 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_fingerprint_deterministic_and_drifts(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    project_id = await _seed_project(async_db_factory, log_profile_version=3)
    host_id = await _seed_host(async_db_factory)
    dev_a = await _seed_device(
        async_db_factory, host_id, serial="u2-fp-a", lease_generation=1
    )
    dev_b = await _seed_device(
        async_db_factory, host_id, serial="u2-fp-b", lease_generation=1
    )
    pool_id = await _seed_pool(async_db_factory, max_concurrent_devices=5)
    app = _build_app(async_db_factory)

    def _body(device_ids: list[int], *, marker: str = "A") -> dict:
        return _monkey_body(
            device_ids,
            steps=[
                {
                    "step_id": "setup-net",
                    "stage": "WORKFLOW_STAGE_PRE_TEST",
                    "action": "script:setup_network",
                    "action_version": "1.0.0",
                    "params": {"resource_type": "wifi", "marker": marker},
                }
            ],
            project_id=project_id,
            network_pool_id=pool_id,
        )

    async with _client(app) as client:
        first = await client.post(
            "/api/v2/triggers/preview", json=_body([dev_a, dev_b])
        )
        second = await client.post(
            "/api/v2/triggers/preview", json=_body([dev_a, dev_b])
        )
        reversed_order = await client.post(
            "/api/v2/triggers/preview", json=_body([dev_b, dev_a])
        )
        marker_b = await client.post(
            "/api/v2/triggers/preview", json=_body([dev_a, dev_b], marker="B")
        )

    for resp in (first, second, reversed_order, marker_b):
        assert resp.status_code == 200, resp.text
    fp_first = first.json()["data"]["confirmation_fingerprint"]
    assert _FINGERPRINT_RE.fullmatch(fp_first or "")
    assert second.json()["data"]["confirmation_fingerprint"] == fp_first
    assert reversed_order.json()["data"]["confirmation_fingerprint"] == fp_first
    fp_marker_b = marker_b.json()["data"]["confirmation_fingerprint"]
    assert fp_marker_b != fp_first

    # 漂移 1：ResourcePool 配置（密码轮换，仅以摘要进入指纹输入）
    async with async_db_factory() as session:
        pool = await session.get(ResourcePool, pool_id)
        cfg = dict(pool.config or {})
        cfg["password"] = "rotated-secret-pw"
        pool.config = cfg
        await session.commit()
    async with _client(app) as client:
        pool_rotated = await client.post(
            "/api/v2/triggers/preview", json=_body([dev_a, dev_b])
        )
    fp_pool = pool_rotated.json()["data"]["confirmation_fingerprint"]
    assert fp_pool != fp_first

    # 漂移 2：项目日志预设版本
    async with async_db_factory() as session:
        project = await session.get(ProjectRow, project_id)
        project.log_profile_version = 4
        await session.commit()
    async with _client(app) as client:
        project_changed = await client.post(
            "/api/v2/triggers/preview", json=_body([dev_a, dev_b])
        )
    fp_project = project_changed.json()["data"]["confirmation_fingerprint"]
    assert fp_project != fp_pool

    # 漂移 3：设备 lease_generation
    async with async_db_factory() as session:
        device = await session.get(Device, dev_a)
        device.lease_generation = int(device.lease_generation or 0) + 1
        await session.commit()
    async with _client(app) as client:
        lease_changed = await client.post(
            "/api/v2/triggers/preview", json=_body([dev_a, dev_b])
        )
    fp_lease = lease_changed.json()["data"]["confirmation_fingerprint"]
    assert fp_lease != fp_project

    # 漂移 4：脚本包摘要（package_sha256）
    async with async_db_factory() as session:
        script = (
            await session.execute(
                select(Script).where(
                    Script.name == "setup_network",
                    Script.version == "1.0.0",
                )
            )
        ).scalar_one()
        script.package_sha256 = "f" * 64
        await session.commit()
    async with _client(app) as client:
        script_changed = await client.post(
            "/api/v2/triggers/preview", json=_body([dev_a, dev_b])
        )
    fp_script = script_changed.json()["data"]["confirmation_fingerprint"]
    assert fp_script != fp_lease

    # 漂移 5：网络池 ID 切换
    async with _client(app) as client:
        pool_switched = await client.post(
            "/api/v2/triggers/preview",
            json=_body([dev_a, dev_b])
            | {"network_pool_id": await _seed_pool(async_db_factory)},
        )
    fp_switched = pool_switched.json()["data"]["confirmation_fingerprint"]
    assert fp_switched != fp_script


# ── 敏感信息零泄漏（catalog / devices / preview）────────────────────────────


@pytest.mark.asyncio
async def test_preview_responses_leak_no_sensitive_values(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    project_id = await _seed_project(async_db_factory)
    pool_id = await _seed_pool(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    await _seed_suite(async_db_factory, project_id=project_id, case_count=1)
    app = _build_app(async_db_factory)
    body = _monkey_body(
        [device_id],
        steps=[
            {
                "step_id": "setup-net",
                "stage": "WORKFLOW_STAGE_PRE_TEST",
                "action": "script:setup_network",
                "action_version": "1.0.0",
                "params": {"resource_type": "wifi"},
            }
        ],
        project_id=project_id,
        network_pool_id=pool_id,
    )

    async with _client(app) as client:
        catalog = await client.get("/api/v2/triggers/catalog")
        devices = await client.get("/api/v2/triggers/devices")
        preview = await client.post("/api/v2/triggers/preview", json=body)

    for resp in (catalog, devices, preview):
        assert resp.status_code == 200, resp.text
        _assert_no_sensitive_text(resp.text)
    assert preview.json()["data"]["plan_snapshot"]["network_pool_id"] == pool_id


# ── 与 U1b compile_v2_steps / U1a 读面联测 ──────────────────────────────────


@pytest.mark.asyncio
async def test_preview_interop_with_u1b_compile_and_u1a_readers(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)

    monkey_body = _monkey_body(
        [device_id],
        steps=[
            {
                "step_id": "flash-1",
                "stage": "WORKFLOW_STAGE_FLASH",
                "action": "script:flash_firmware",
                "action_version": "1.4.9",
                "params": {"trigger_mode": "vbus_cycle"},
            },
            {
                "step_id": "monkey-1",
                "stage": "WORKFLOW_STAGE_LOOP_4A_MONITOR",
                "action": "script:monkey_check",
                "action_version": "1.0.0",
                "params": {"max_offline_seconds": 1234},
            },
            {
                "step_id": "stop-1",
                "stage": "WORKFLOW_STAGE_POST_5A_DISARM",
                "action": "builtin:stop_process",
                "params": {"pattern": "monkey"},
            },
        ],
        firmware_object_key="firmware/u2/fw.zip",
        firmware_manifest_sha256="c" * 64,
        vbus_slot="1-2:3",
    )
    flash_body = _flash_body(
        [device_id],
        action="script:flash_firmware_unisoc_bsl_vbus",
        version="1.0.0",
        params={"trigger_mode": "vbus_cycle"},
        specialty_key="flash",
        firmware_object_key="firmware/u2/fw.zip",
        firmware_manifest_sha256="d" * 64,
        vbus_slot="1-2:3",
    )

    async with _client(app) as client:
        monkey_resp = await client.post(
            "/api/v2/triggers/preview", json=monkey_body
        )
        flash_resp = await client.post(
            "/api/v2/triggers/preview", json=flash_body
        )

    assert monkey_resp.status_code == 200, monkey_resp.text
    assert flash_resp.status_code == 200, flash_resp.text

    for resp in (monkey_resp, flash_resp):
        data = resp.json()["data"]
        snapshot = data["plan_snapshot"]
        compiled = compile_v2_steps(snapshot)
        assert compiled == snapshot["v2_steps"]
        for step in data["v2_steps"]:
            assert "@" not in step["action"]
            assert step["action_version"] == "" or "@" not in step["action_name"]
            assert isinstance(step["params"], dict)
            assert "params_json" not in step
            assert step["stage"].startswith("WORKFLOW_STAGE_")
        assert snapshot["workflow_version"] == 2
        assert snapshot["plan"]["specialty_key"] == data["specialty_key"]

    monkey_data = monkey_resp.json()["data"]
    monkey_snapshot = monkey_data["plan_snapshot"]
    stop_step = next(
        step
        for step in monkey_data["v2_steps"]
        if step["action"] == "builtin:stop_process"
    )
    assert stop_step["action_kind"] == "ACTION_KIND_BUILTIN"
    assert stop_step["params"]["obligation_family"] == "monkey"
    assert stop_step["params"]["obligation_family"] in OBLIGATION_FAMILIES
    assert is_vbus_flash_snapshot(monkey_snapshot) is True
    assert resolve_run_offline_policy(monkey_snapshot) == (False, 1234)

    flash_data = flash_resp.json()["data"]
    flash_snapshot = flash_data["plan_snapshot"]
    assert is_vbus_flash_snapshot(flash_snapshot) is True
    assert resolve_run_offline_policy(flash_snapshot) == (True, 0)

    # replacement: compile fail-closed for missing obligation_family on ops
    ops_stop_body = {
        "mode": "declarative",
        "specialty_key": "ops",
        "device_ids": [device_id],
        "steps": [
            {
                "step_id": "stop-1",
                "stage": "WORKFLOW_STAGE_POST_5A_DISARM",
                "action": "builtin:stop_process",
                "params": {"pattern": "monkey"},
            }
        ],
    }
    async with _client(app) as client:
        ops_stop = await client.post(
            "/api/v2/triggers/preview", json=ops_stop_body
        )
        ops_stop_bad = await client.post(
            "/api/v2/triggers/preview",
            json=ops_stop_body
            | {
                "steps": [
                    {
                        "step_id": "stop-1",
                        "stage": "WORKFLOW_STAGE_POST_5A_DISARM",
                        "action": "builtin:stop_process",
                        "params": {
                            "pattern": "monkey",
                            "obligation_family": "not-a-family",
                        },
                    }
                ]
            },
        )
    assert ops_stop.status_code == 422, ops_stop.text
    assert ops_stop.json()["detail"]["code"] == "OBLIGATION_FAMILY_REQUIRED"
    assert ops_stop_bad.status_code == 422, ops_stop_bad.text
    assert ops_stop_bad.json()["detail"]["code"] == "INVALID_OBLIGATION_FAMILY"


# ── 隔离 NATS：KV 主机能力读取 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_devices_enabled_reads_host_capabilities_from_isolated_nats(
    monkeypatch, async_db_factory, live_nats_url
):
    _set_v2_env(monkeypatch, enabled=True)
    host_id, device_id = await _seed_host_device(
        async_db_factory, agent_capabilities=[]
    )
    settings = NatsSettings(
        stp_v2_nats_enabled=True, stp_v2_nats_url=live_nats_url
    )
    bus = await connect_nats_bus(settings)
    try:
        await publish_host_capabilities(
            HostCapabilitiesIn(
                host_id=host_id,
                agent_version="2.0.0",
                capabilities=["finishing_guard_v2"],
                vbus_slot_count=4,
            ),
            bus=bus,
        )
        app = _build_app(async_db_factory)
        async with _client(app) as client:
            resp = await client.get(
                "/api/v2/triggers/devices",
                params={"device_ids": str(device_id)},
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["kv_available"] is True
        item = data["devices"][0]
        assert item["host_v2_capable"] is True
        assert item["vbus_slot_count"] == 4
    finally:
        await close_nats_bus()
        reset_nats_bus_for_tests()



# ── 4C 自定义脚本触发门禁（#4767 v1.2 §2.4 / #4769 U2）────────────────────────────


def _c4c_step(step_id: str = "c4c-freeze", **overrides) -> dict:
    step = {
        "step_id": step_id,
        "stage": "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
        "action": "script:custom_freeze_recovery",
        "action_version": "1.0.0",
        "params": {},
    }
    step.update(overrides)
    return step


def _c4c_body(device_ids: list[int], steps: list[dict], specialty_key: str = "ops") -> dict:
    return {
        "mode": "declarative",
        "specialty_key": specialty_key,
        "device_ids": device_ids,
        "steps": steps,
    }


async def _seed_c4c_scripts(factory) -> None:
    await _seed_script(factory, name="custom_freeze_recovery", version="1.0.0")
    await _seed_script(factory, name="custom_memleak_monitor", version="1.0.0")
    await _seed_script(factory, name="custom_layer_leak_monitor", version="1.0.0")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "step_override",
    [
        {"interval_seconds": -1},
        {"interval_seconds": 7_776_001},
        {"timeout_seconds": -5},
        {"timeout_seconds": 7_776_001},
        {"non_fatal": "definitely-not-a-bool"},
        {"stage": "LOOP_4C_DOES_NOT_EXIST"},
    ],
)
async def test_custom_4c_schema_level_422(monkeypatch, async_db_factory, step_override):
    _set_v2_env(monkeypatch, enabled=True)
    app = _build_app(async_db_factory)
    body = _c4c_body([1], [_c4c_step(**step_override)])
    async with _client(app) as client:
        resp = await client.post("/api/v2/triggers/preview", json=body)
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_custom_4c_non_fatal_false_rejected_with_exact_code(monkeypatch, async_db_factory):
    _set_v2_env(monkeypatch, enabled=True)
    app = _build_app(async_db_factory)
    async with _client(app) as client:
        resp = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([1], [_c4c_step(non_fatal=False)]),
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "CUSTOM_4C_MUST_BE_NON_FATAL"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_interval", [0, 9, 86401])
async def test_custom_4c_invalid_interval_rejected_with_exact_code(
    monkeypatch, async_db_factory, bad_interval
):
    _set_v2_env(monkeypatch, enabled=True)
    app = _build_app(async_db_factory)
    async with _client(app) as client:
        resp = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([1], [_c4c_step(interval_seconds=bad_interval)]),
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "INVALID_CUSTOM_4C_INTERVAL"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_timeout", [0, 4, 1801])
async def test_custom_4c_invalid_timeout_rejected_with_exact_code(
    monkeypatch, async_db_factory, bad_timeout
):
    _set_v2_env(monkeypatch, enabled=True)
    app = _build_app(async_db_factory)
    async with _client(app) as client:
        resp = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([1], [_c4c_step(timeout_seconds=bad_timeout)]),
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "INVALID_CUSTOM_4C_TIMEOUT"


@pytest.mark.asyncio
async def test_custom_4c_step_limit_boundary_8_ok_9_rejected(monkeypatch, async_db_factory):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_c4c_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)

    nine_steps = [_c4c_step(f"c4c-{i}", non_fatal=None) for i in range(9)]
    async with _client(app) as client:
        too_many = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([device_id], nine_steps),
        )
    assert too_many.status_code == 422, too_many.text
    assert too_many.json()["detail"]["code"] == "CUSTOM_4C_STEP_LIMIT_EXCEEDED"

    eight_steps = [_c4c_step(f"c4c-{i}") for i in range(8)]
    async with _client(app) as client:
        ok_eight = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([device_id], eight_steps),
        )
    assert ok_eight.status_code == 200, ok_eight.text
    data = ok_eight.json()["data"]
    c4c_out = [
        s for s in data["v2_steps"] if s["stage"] == "WORKFLOW_STAGE_LOOP_4C_CUSTOM"
    ]
    assert len(c4c_out) == 8
    assert all(s["non_fatal"] is True for s in c4c_out)
    assert all(s["interval_seconds"] == 60 for s in c4c_out)
    assert all(s["timeout_seconds"] == 120 for s in c4c_out)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "step_kwargs,specialty",
    [
        ({"action_version": None}, "ops"),
        ({"action": "script:custom_freeze_recovery", "action_version": None}, "ops"),
        # sync_device_time 在其他阶段的默认版本回退对 4C 不得生效，必须显式声明版本
        (
            {
                "action": "script:sync_device_time",
                "action_version": None,
            },
            "monkey",
        ),
    ],
)
async def test_custom_4c_missing_explicit_version_rejected(
    monkeypatch, async_db_factory, step_kwargs, specialty
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_c4c_scripts(async_db_factory)
    app = _build_app(async_db_factory)
    kwargs = {"action": "script:custom_freeze_recovery", "action_version": "1.0.0"}
    kwargs.update(step_kwargs)
    body = _c4c_body([1], [_c4c_step(**kwargs)], specialty_key=specialty)
    async with _client(app) as client:
        resp = await client.post("/api/v2/triggers/preview", json=body)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "SCRIPT_VERSION_REQUIRED"


@pytest.mark.asyncio
async def test_custom_4c_green_defaults_bounds_preview_item_and_fingerprint(
    monkeypatch, async_db_factory
):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_c4c_scripts(async_db_factory)
    await _seed_core_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)

    steps = [
        _c4c_step("c4c-defaults"),
        _c4c_step(
            "c4c-bounds-min",
            action="script:custom_memleak_monitor",
            interval_seconds=10,
            timeout_seconds=5,
            non_fatal=True,
        ),
        _c4c_step(
            "c4c-bounds-max",
            action="script:custom_layer_leak_monitor",
            interval_seconds=86400,
            timeout_seconds=1800,
        ),
    ]
    async with _client(app) as client:
        resp = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([device_id], steps),
        )
    assert resp.status_code == 200, resp.text
    _assert_no_sensitive_text(resp.text)
    data = resp.json()["data"]
    assert data["fatal_blockers"] == []
    assert _FINGERPRINT_RE.fullmatch(data["confirmation_fingerprint"] or "")

    by_id = {s["step_id"]: s for s in data["v2_steps"] if s["stage"] == "WORKFLOW_STAGE_LOOP_4C_CUSTOM"}
    assert len(by_id) == 3
    assert by_id["c4c-defaults"]["non_fatal"] is True
    assert by_id["c4c-defaults"]["interval_seconds"] == 60
    assert by_id["c4c-defaults"]["timeout_seconds"] == 120
    assert by_id["c4c-bounds-min"]["interval_seconds"] == 10
    assert by_id["c4c-bounds-min"]["timeout_seconds"] == 5
    assert by_id["c4c-bounds-max"]["interval_seconds"] == 86400
    assert by_id["c4c-bounds-max"]["timeout_seconds"] == 1800

    snap_c4c = [
        s for s in data["plan_snapshot"]["v2_steps"] if s["stage"] == "WORKFLOW_STAGE_LOOP_4C_CUSTOM"
    ]
    assert len(snap_c4c) == 3
    assert all(s["non_fatal"] is True for s in snap_c4c)
    assert compile_v2_steps(data["plan_snapshot"]) == data["plan_snapshot"]["v2_steps"]

    custom_items = [item for item in data["confirmation_items"] if item["code"] == "custom_4c"]
    assert len(custom_items) == 1
    assert "c4c-defaults" in custom_items[0]["detail"]
    assert custom_items[0]["severity"] == "info"

    # 显式默认值与省略默认值产生完全相同的规范 v2_steps 与不可变确认指纹
    explicit_steps = [
        _c4c_step("c4c-defaults", non_fatal=True, interval_seconds=60, timeout_seconds=120),
        _c4c_step(
            "c4c-bounds-min",
            action="script:custom_memleak_monitor",
            interval_seconds=10,
            timeout_seconds=5,
            non_fatal=True,
        ),
        _c4c_step(
            "c4c-bounds-max",
            action="script:custom_layer_leak_monitor",
            interval_seconds=86400,
            timeout_seconds=1800,
            non_fatal=True,
        ),
    ]
    async with _client(app) as client:
        resp_explicit = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([device_id], explicit_steps),
        )
    assert resp_explicit.status_code == 200, resp_explicit.text
    assert (
        resp_explicit.json()["data"]["confirmation_fingerprint"]
        == data["confirmation_fingerprint"]
    )


@pytest.mark.asyncio
async def test_custom_4c_gates_do_not_leak_into_non_4c_stages(monkeypatch, async_db_factory):
    _set_v2_env(monkeypatch, enabled=True)
    await _seed_c4c_scripts(async_db_factory)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)

    steps = [
        _c4c_step("c4c-ok"),
        {
            "step_id": "mon-4a-nonfatal-false",
            "stage": "WORKFLOW_STAGE_LOOP_4A_MONITOR",
            "action": "script:custom_freeze_recovery",
            "action_version": "1.0.0",
            "non_fatal": False,
            "interval_seconds": 3,
            "timeout_seconds": 2,
        },
    ]
    async with _client(app) as client:
        resp = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([device_id], steps),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    by_id = {s["step_id"]: s for s in data["v2_steps"]}
    assert by_id["mon-4a-nonfatal-false"]["non_fatal"] is False
    assert by_id["mon-4a-nonfatal-false"]["interval_seconds"] == 3
    assert by_id["mon-4a-nonfatal-false"]["timeout_seconds"] == 2
    custom_items = [i for i in data["confirmation_items"] if i["code"] == "custom_4c"]
    assert len(custom_items) == 1
    assert "mon-4a-nonfatal-false" not in custom_items[0]["detail"]


@pytest.mark.asyncio
async def test_custom_4c_no_confirmation_item_when_no_4c_steps(monkeypatch, async_db_factory):
    _set_v2_env(monkeypatch, enabled=True)
    _host_id, device_id = await _seed_host_device(async_db_factory)
    app = _build_app(async_db_factory)
    async with _client(app) as client:
        resp = await client.post(
            "/api/v2/triggers/preview",
            json=_c4c_body([device_id], [{
                "step_id": "noop-only",
                "stage": "WORKFLOW_STAGE_TEST_LAUNCH",
                "action": "builtin:noop",
                "params": {},
            }]),
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert all(item["code"] != "custom_4c" for item in data["confirmation_items"])
