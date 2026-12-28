"""V2-S5 U1b（#4685 / #4683 v1.1）：原生六阶段准入、WiFi 水合与 V2AdmissionPump。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.agent.contracts.device_return import OBLIGATION_FAMILIES
from backend.api.schemas.telemetry_v2 import HostCapabilitiesIn, PackageDigestIn
from backend.core.database import normalize_async_database_url
from backend.core.db_overload_state import reset_disruption_state_for_tests
from backend.core.nats_bus import KV_HOST_CAPABILITIES, STREAM_COMMANDS, NatsBus
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import NatsSettings, reset_v2_infra_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.network_session import DeviceNetworkSession
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.resource_pool import ResourceAllocation, ResourcePool
from backend.models.script import Script
from backend.scheduler.precheck_reaper import reconcile_stale_precheck_v2
from backend.services.abort_v2 import abort_plan_run_v2
from backend.services.admission_v2 import (
    V2CompileError,
    V2AdmissionPump,
    _commit_admission_tx_async,
    _flush_dispatch_outbox_async,
    admit_plan_run_v2,
    compile_v2_steps,
    get_v2_admission_pump,
    get_v2_admission_pump_status,
    reset_v2_admission_pump_for_tests,
    start_v2_admission_pump,
    stop_v2_admission_pump,
)
from backend.services.device_return import handle_job_lease_release
from backend.services.plan_run_offline_policy import resolve_run_offline_policy
from backend.services.telemetry_kv import encode_kv_segment, publish_host_capabilities
from backend.services.vbus_flash_admission import (
    is_vbus_flash_pipeline,
    is_vbus_flash_snapshot,
)

_HOST_IP_SEQ = itertools.count(1)


def _next_host_ip() -> str:
    octet = ((next(_HOST_IP_SEQ) - 1) % 250) + 1
    return f"198.51.100.{octet}"


@pytest.fixture(autouse=True)
def _reset_global_state():
    reset_v2_infra_settings_cache()
    reset_v2_admission_pump_for_tests()
    reset_disruption_state_for_tests()
    yield
    reset_v2_infra_settings_cache()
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


# ── 隔离真实 NATS（优先 STP_TEST_NATS_URL，否则自起 nats:2.15.3-alpine -js）───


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


@asynccontextmanager
async def _live_bus(url: str):
    bus = NatsBus(NatsSettings(stp_v2_nats_enabled=True, stp_v2_nats_url=url))
    await bus.connect(ensure_topology=True)
    try:
        yield bus
    finally:
        await bus.close()


class _FakeNatsBus:
    def __init__(self) -> None:
        self.is_connected = True
        self.kv: dict[str, dict[str, bytes]] = {KV_HOST_CAPABILITIES: {}}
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


# ── seed / 读回 helpers ──────────────────────────────────────────────────────


async def _seed_host_device(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str | None = None,
    device_status: str = "ONLINE",
    adb_connected: bool = True,
    serial: str | None = None,
) -> tuple[str, int, int]:
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:8]
    hid = host_id or f"u1b-host-{suffix}"
    async with factory() as session:
        session.add(
            Host(
                id=hid,
                hostname=hid,
                name=hid,
                ip=_next_host_ip(),
                status="ONLINE",
                last_heartbeat=now,
                last_agent_instance_id="inst-1",
            )
        )
        plan = Plan(name=f"u1b-plan-{suffix}", description="u1b", timeout_seconds=3600)
        session.add(plan)
        await session.flush()
        device = Device(
            serial=serial or f"U1B-{suffix}",
            host_id=hid,
            model="NX3",
            platform="MTK",
            status=device_status,
            adb_state="device" if adb_connected else "offline",
            adb_connected=adb_connected,
            last_seen=now,
            lease_generation=0,
        )
        session.add(device)
        await session.flush()
        await session.commit()
        return hid, int(plan.id), int(device.id)


async def _seed_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str,
    device_id: int,
    plan_id: int,
    snapshot: dict,
    status: str = PlanRunStatus.PRECHECK.value,
    run_context: dict | None = None,
    attempt_id: str | None = None,
    precheck_started_at: datetime | None = None,
    next_admission_at: datetime | None = None,
    enqueued_at: datetime | None = None,
) -> tuple[int, str]:
    now = datetime.now(timezone.utc)
    attempt = attempt_id or uuid.uuid4().hex
    ctx: dict = {"execution_engine": "v2"}
    if run_context:
        ctx.update(run_context)
    async with factory() as session:
        pr = PlanRun(
            plan_id=plan_id,
            status=status,
            run_type="MANUAL",
            plan_snapshot=snapshot,
            run_context=ctx,
            enqueued_at=enqueued_at or (now - timedelta(seconds=10)),
            precheck_started_at=(
                precheck_started_at
                if precheck_started_at is not None
                else (now if status == PlanRunStatus.PRECHECK.value else None)
            ),
            admission_attempt_id=(
                attempt if status == PlanRunStatus.PRECHECK.value else None
            ),
            next_admission_at=next_admission_at,
        )
        session.add(pr)
        await session.flush()
        prh = PlanRunHost(plan_run_id=pr.id, host_id=host_id, status="QUEUED")
        session.add(prh)
        await session.flush()
        session.add(
            PlanRunTargetDevice(
                plan_run_id=pr.id,
                plan_run_host_id=prh.id,
                device_id=device_id,
                host_id_snapshot=host_id,
                sort_order=0,
            )
        )
        await session.commit()
        return int(pr.id), attempt


async def _publish_caps(
    bus: object,
    host_id: str,
    *,
    packages: list[PackageDigestIn] | None = None,
) -> None:
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id=host_id,
            agent_version="2.0.0",
            installed_packages=packages or [],
        ),
        bus=bus,
    )


async def _seed_script(
    factory: async_sessionmaker[AsyncSession],
    *,
    name: str,
    version: str,
    sha256: str,
) -> None:
    async with factory() as session:
        session.add(
            Script(
                name=name,
                display_name=name,
                category="stability",
                script_type="python",
                version=version,
                nfs_path=f"/scripts/{name}/{version}/run.py",
                content_sha256=sha256,
                package_sha256=sha256,
                is_active=True,
            )
        )
        await session.commit()


async def _seed_pool(
    factory: async_sessionmaker[AsyncSession],
    *,
    max_concurrent_devices: int = 5,
    resource_type: str = "wifi",
    config: dict | None = None,
) -> int:
    async with factory() as session:
        pool = ResourcePool(
            name=f"u1b-pool-{uuid.uuid4().hex[:8]}",
            resource_type=resource_type,
            config=config
            if config is not None
            else {
                "ssid": "pool-ssid",
                "password": "pool-real-secret",
                "egress": "direct",
            },
            max_concurrent_devices=max_concurrent_devices,
            is_active=True,
        )
        session.add(pool)
        await session.commit()
        return int(pool.id)


async def _seed_released_lease(
    session: AsyncSession,
    *,
    device_id: int,
    host_id: str,
    generation: int = 1,
) -> int:
    now = datetime.now(timezone.utc)
    lease = DeviceLease(
        device_id=device_id,
        job_id=None,
        host_id=host_id,
        lease_type=LeaseType.MAINTENANCE.value,
        status=LeaseStatus.RELEASED.value,
        fencing_token=f"{device_id}:{generation}",
        lease_generation=generation,
        agent_instance_id="manual",
        acquired_at=now,
        renewed_at=now,
        expires_at=now + timedelta(hours=1),
        released_at=now,
    )
    session.add(lease)
    await session.flush()
    return int(lease.id)


async def _seed_manual_wifi_session(
    factory: async_sessionmaker[AsyncSession],
    *,
    device_id: int,
    host_id: str,
    pool_id: int,
) -> int:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        lease_id = await _seed_released_lease(
            session, device_id=device_id, host_id=host_id
        )
        sess = DeviceNetworkSession(
            device_id=device_id,
            host_id=host_id,
            resource_pool_id=pool_id,
            resource_type="wifi",
            egress="direct",
            source="manual",
            plan_run_id=None,
            job_instance_id=None,
            lease_id=lease_id,
            generation=1,
            legacy_path=False,
            status="ACTIVE",
            release_reason=None,
            created_by="admin",
            expires_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(sess)
        await session.commit()
        return int(sess.id)


async def _seed_existing_allocation(
    factory: async_sessionmaker[AsyncSession],
    *,
    device_id: int,
    host_id: str,
    plan_id: int,
    pool_id: int,
) -> int:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        run = PlanRun(
            plan_id=plan_id,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            plan_snapshot={"plan": {}, "steps": []},
            run_context={"execution_engine": "v2"},
            started_at=now,
            total_job_count=1,
        )
        session.add(run)
        await session.flush()
        job = JobInstance(
            plan_run_id=int(run.id),
            plan_id=plan_id,
            device_id=device_id,
            host_id=host_id,
            status=JobStatus.PENDING.value,
            pipeline_def={"workflow_version": 2, "v2_steps": []},
        )
        session.add(job)
        await session.flush()
        alloc = ResourceAllocation(
            job_instance_id=int(job.id),
            resource_pool_id=pool_id,
            device_id=device_id,
            allocated_params={},
        )
        session.add(alloc)
        await session.commit()
        return int(alloc.id)


def _builtin_snapshot(
    *,
    specialty_key: str = "monkey",
    step_id: str = "disarm-1",
    obligation_family: str | None = None,
) -> dict:
    step = {
        "step_id": step_id,
        "stage": "WORKFLOW_STAGE_POST_5A_DISARM",
        "sort_order": 10,
        "enabled": True,
        "action_kind": "ACTION_KIND_BUILTIN",
        "action_name": "stop_process",
        "action_version": "",
        "action": "builtin:stop_process",
        "params": {"pattern": "monkey"},
    }
    if obligation_family is not None:
        step["params"]["obligation_family"] = obligation_family
    return {
        "workflow_version": 2,
        "plan": {"specialty_key": specialty_key, "timeout_seconds": 3600},
        "v2_steps": [step],
    }


def _v2_snapshot_with_steps(
    steps: list[dict],
    *,
    specialty_key: str = "monkey",
    timeout_seconds: int = 3600,
) -> dict:
    return {
        "workflow_version": 2,
        "plan": {"specialty_key": specialty_key, "timeout_seconds": timeout_seconds},
        "v2_steps": steps,
    }


def _v2_script_step(
    *,
    step_id: str,
    stage: str,
    action_name: str,
    action_version: str,
    sort_order: int = 0,
    params: dict | None = None,
    enabled: bool = True,
) -> dict:
    return {
        "step_id": step_id,
        "stage": stage,
        "sort_order": sort_order,
        "enabled": enabled,
        "action_kind": "ACTION_KIND_SCRIPT",
        "action_name": action_name,
        "action_version": action_version,
        "action": f"script:{action_name}",
        "params": params or {},
    }


async def _wait_until(predicate, *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.05)
    return False


# ── a) 原生 workflow_version=2 纯 builtin:* 准入 + 唯一规范契约 ────────────────


def test_compile_v2_steps_canonicalizes_contract_and_obligation_family():
    snapshot = {
        "workflow_version": 2,
        "plan": {"specialty_key": "power-cycle"},
        "v2_steps": [
            {
                "step_id": "s-script",
                "stage": 7,
                "sort_order": 2,
                "enabled": True,
                "action": "script:powercycle_disarm@1.0.12",
                "params": {},
            },
            {
                "step_id": "s-builtin",
                "stage": "POST_5A_DISARM",
                "sort_order": 1,
                "enabled": False,
                "action_kind": "ACTION_KIND_BUILTIN",
                "action_name": "stop_process",
                "action_version": "9.9",
                "action": "builtin:stop_process@9.9",
                "params": {},
            },
        ],
    }
    steps = compile_v2_steps(snapshot)
    assert [s["step_id"] for s in steps] == ["s-builtin", "s-script"]
    builtin, script = steps
    assert builtin["stage"] == "WORKFLOW_STAGE_POST_5A_DISARM"
    assert builtin["action_kind"] == "ACTION_KIND_BUILTIN"
    assert builtin["action_name"] == "stop_process"
    assert builtin["action_version"] == ""
    assert builtin["action"] == "builtin:stop_process"
    assert builtin["params"]["obligation_family"] == "power-cycle"
    assert script["stage"] == "WORKFLOW_STAGE_POST_5A_DISARM"
    assert script["action"] == "script:powercycle_disarm"
    assert script["action_version"] == "1.0.12"
    assert script["action_kind"] == "ACTION_KIND_SCRIPT"
    assert "@" not in script["action"]
    assert "power-cycle" in OBLIGATION_FAMILIES
    with pytest.raises(V2CompileError):
        compile_v2_steps(
            {
                "workflow_version": 2,
                "v2_steps": [
                    {
                        "step_id": "bad",
                        "stage": "NOT_A_STAGE",
                        "action": "builtin:stop_process",
                        "params": {"obligation_family": "monkey"},
                    }
                ],
            }
        )


@pytest.mark.asyncio
async def test_native_v2_pure_builtin_admission_succeeds(async_db_factory):
    bus = _FakeNatsBus()
    host_id, plan_id, dev_id = await _seed_host_device(async_db_factory)
    await _publish_caps(bus, host_id)
    snapshot = _builtin_snapshot(specialty_key="monkey")
    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=snapshot,
    )

    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "admitted", result
    assert result["jobs_created"] == 1
    assert result["commands_published"] == 1

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr is not None
        assert pr.status == PlanRunStatus.RUNNING.value
        assert pr.run_context["execution_engine"] == "v2"
        job = (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalar_one()
        assert job.status == JobStatus.PENDING.value
        assert job.pipeline_def == {
            "workflow_version": 2,
            "v2_steps": [
                {
                    "step_id": "disarm-1",
                    "stage": "WORKFLOW_STAGE_POST_5A_DISARM",
                    "sort_order": 10,
                    "enabled": True,
                    "action_kind": "ACTION_KIND_BUILTIN",
                    "action_name": "stop_process",
                    "action_version": "",
                    "action": "builtin:stop_process",
                    "params": {"pattern": "monkey", "obligation_family": "monkey"},
                }
            ],
        }

    dispatch_msgs = [evt for evt in bus.js_events if ".dispatch" in evt[0]]
    assert len(dispatch_msgs) == 1
    env = agent_v2_pb2.Envelope()
    env.ParseFromString(dispatch_msgs[0][1])
    assert env.WhichOneof("payload") == "stage_dispatch"
    cmd = env.stage_dispatch
    assert cmd.plan_run_id == run_id
    assert cmd.specialty_key == "monkey"
    assert len(cmd.steps) == 1
    step0 = cmd.steps[0]
    assert step0.stage == agent_v2_pb2.WORKFLOW_STAGE_POST_5A_DISARM
    assert step0.action_kind == agent_v2_pb2.ACTION_KIND_BUILTIN
    assert step0.action_name == "stop_process"
    assert step0.action_version == ""
    assert json.loads(step0.params_json)["obligation_family"] == "monkey"


# ── b) 跨批联测：真实编译产物直喂 U1a 与 RB-U2 async handle_job_lease_release ──


@pytest.mark.asyncio
async def test_compiled_v2_snapshot_and_pipeline_feed_u1a_readers(async_db_factory):
    bus = _FakeNatsBus()
    host_id, plan_id, dev_id = await _seed_host_device(async_db_factory)
    await _seed_script(
        async_db_factory, name="flash_firmware", version="1.0.5", sha256="c" * 64
    )
    await _publish_caps(
        bus,
        host_id,
        packages=[
            PackageDigestIn(
                name="flash_firmware", version="1.0.5", kind="script", sha256="c" * 64
            )
        ],
    )
    flash_snapshot = _v2_snapshot_with_steps(
        [
            _v2_script_step(
                step_id="flash-1",
                stage="WORKFLOW_STAGE_FLASH",
                action_name="flash_firmware",
                action_version="1.0.5",
                params={"trigger_mode": "vbus_cycle"},
            )
        ],
        specialty_key="flash",
    )
    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=flash_snapshot,
    )
    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "admitted", result

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        job = (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalar_one()
        stored_snapshot = pr.plan_snapshot
        stored_pipeline = job.pipeline_def

    assert is_vbus_flash_snapshot(stored_snapshot) is True
    assert is_vbus_flash_pipeline(stored_pipeline) is True
    assert resolve_run_offline_policy(stored_snapshot) == (True, 0)

    # Stage 4A 常在线专项（非离线预期）+ max_offline_seconds 覆写
    monkey_snapshot = _v2_snapshot_with_steps(
        [
            _v2_script_step(
                step_id="monkey-start",
                stage="WORKFLOW_STAGE_LOOP_4A_MONITOR",
                action_name="monkey_start",
                action_version="2.0.0",
                params={"max_offline_seconds": 1234},
            )
        ],
        specialty_key="monkey",
    )
    compiled = compile_v2_steps(monkey_snapshot)
    # 使用 admission_v2 真实编译器输出的规范步骤构造快照/管线，直喂 U1a 读端。
    real_snapshot = {
        "workflow_version": 2,
        "plan": {"specialty_key": "monkey"},
        "v2_steps": compiled,
    }
    real_pipeline = {"workflow_version": 2, "v2_steps": compiled}
    assert is_vbus_flash_snapshot(real_snapshot) is False
    assert is_vbus_flash_pipeline(real_pipeline) is False
    assert resolve_run_offline_policy(real_snapshot) == (False, 1234)


V2_FAMILY_CASES = [
    {
        "case_id": "power-cycle",
        "family": "power-cycle",
        "step": _v2_script_step(
            step_id="pc-disarm",
            stage="WORKFLOW_STAGE_POST_5A_DISARM",
            action_name="powercycle_disarm",
            action_version="1.0.12",
        ),
        "disarm_action_name": "powercycle_disarm",
        "disarm_action_version": "1.0.12",
        "action_version": "1.0.12",
    },
    {
        "case_id": "gpu",
        "family": "gpu",
        "step": _v2_script_step(
            step_id="gpu-disarm",
            stage="WORKFLOW_STAGE_POST_5A_DISARM",
            action_name="gpu_disarm",
            action_version="1.0.0",
            params={"obligation_family": "gpu"},
        ),
        "disarm_action_name": "gpu_disarm",
        "disarm_action_version": "1.0.0",
    },
    {
        "case_id": "aging-ddr",
        "family": "aging-ddr",
        "step": _v2_script_step(
            step_id="aging-ddr-disarm",
            stage="WORKFLOW_STAGE_POST_5A_DISARM",
            action_name="aging_ddr_disarm",
            action_version="1.0.1",
        ),
        "disarm_action_name": "aging_ddr_disarm",
        "disarm_action_version": "1.0.1",
    },
    {
        "case_id": "monkey",
        "family": "monkey",
        "step": _v2_script_step(
            step_id="monkey-teardown",
            stage="WORKFLOW_STAGE_POST_5A_DISARM",
            action_name="monkey_teardown",
            action_version="1.0.3",
        ),
        "disarm_action_name": "monkey_teardown",
        "disarm_action_version": "1.0.3",
    },
    {
        "case_id": "sleep",
        "family": "sleep",
        "step": _v2_script_step(
            step_id="sleep-finish",
            stage="WORKFLOW_STAGE_POST_5A_DISARM",
            action_name="sleep_finish",
            action_version="1.0.6",
        ),
        "disarm_action_name": "sleep_finish",
        "disarm_action_version": "1.0.6",
    },
    {
        "case_id": "mtbf",
        "family": "mtbf",
        "step": _v2_script_step(
            step_id="mtbf-finish",
            stage="WORKFLOW_STAGE_POST_5A_DISARM",
            action_name="mtbf_finish",
            action_version="1.6.0",
        ),
        "disarm_action_name": "mtbf_finish",
        "disarm_action_version": "1.6.0",
    },
    {
        "case_id": "usb_net",
        "family": "usb_net",
        "step": _v2_script_step(
            step_id="teardown-network",
            stage="WORKFLOW_STAGE_POST_5A_DISARM",
            action_name="teardown_network",
            action_version="1.0.3",
        ),
        "disarm_action_name": "teardown_network",
        "disarm_action_version": "1.0.3",
    },
    {
        "case_id": "flash_integrity",
        "family": "flash_integrity",
        "step": _v2_script_step(
            step_id="flash-1",
            stage="WORKFLOW_STAGE_FLASH",
            action_name="flash_firmware",
            action_version="1.0.5",
        ),
        "disarm_action_name": "",
        "disarm_action_version": "",
    },
]


async def _seed_async_return_job(
    factory: async_sessionmaker[AsyncSession],
    *,
    pipeline_def: dict,
    disarm_results: dict,
) -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:8]
    async with factory() as session:
        host = Host(
            id=f"u1b-dr-host-{suffix}",
            hostname=f"u1b-dr-host-{suffix}",
            status="ONLINE",
            last_heartbeat=now,
            last_agent_instance_id="inst-1",
        )
        plan = Plan(name=f"u1b-dr-plan-{suffix}", description="u1b", timeout_seconds=3600)
        session.add_all([host, plan])
        await session.flush()
        device = Device(
            serial=f"U1B-DR-{suffix}",
            host_id=host.id,
            platform="UNISOC",
            model="Z2581",
            status="BUSY",
            adb_state="device",
            adb_connected=True,
            last_seen=now,
            lease_generation=1,
        )
        session.add(device)
        await session.flush()
        run = PlanRun(
            plan_id=int(plan.id),
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            plan_snapshot={"plan": {}, "steps": []},
            run_context={"execution_engine": "v2"},
            started_at=now,
            total_job_count=1,
        )
        session.add(run)
        await session.flush()
        job = JobInstance(
            plan_run_id=int(run.id),
            plan_id=int(plan.id),
            device_id=int(device.id),
            host_id=host.id,
            status=JobStatus.COMPLETED.value,
            pipeline_def=pipeline_def,
            started_at=now - timedelta(minutes=5),
            ended_at=now,
            disarm_results=disarm_results,
        )
        session.add(job)
        await session.flush()
        session.add(
            DeviceLease(
                device_id=int(device.id),
                job_id=int(job.id),
                host_id=host.id,
                lease_type=LeaseType.JOB.value,
                status=LeaseStatus.ACTIVE.value,
                fencing_token=f"{device.id}:1",
                lease_generation=1,
                agent_instance_id="inst-1",
                acquired_at=now,
                renewed_at=now,
                expires_at=now + timedelta(hours=1),
            )
        )
        await session.commit()
        return int(device.id), int(job.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", V2_FAMILY_CASES, ids=[c["case_id"] for c in V2_FAMILY_CASES]
)
async def test_compiled_v2_pipeline_feeds_rb_u2_async_8_family_5a_debt(async_db_factory, case):
    family = case["family"]
    snapshot = _v2_snapshot_with_steps([case["step"]], specialty_key=family)
    compiled = compile_v2_steps(snapshot)
    pipeline_def = {"workflow_version": 2, "v2_steps": compiled}
    disarm_entry = {"result": "failed", "probe_evidence": "simulated_5a_failure"}
    if case["disarm_action_name"]:
        disarm_entry["disarm_action_name"] = case["disarm_action_name"]
        disarm_entry["disarm_action_version"] = case["disarm_action_version"]
    device_id, job_id = await _seed_async_return_job(
        async_db_factory,
        pipeline_def=pipeline_def,
        disarm_results={family: disarm_entry},
    )

    async with async_db_factory() as session:
        outcome = await handle_job_lease_release(
            session, device_id=device_id, job_id=job_id
        )
        await session.commit()
    assert outcome.converted_to_debt is True
    assert outcome.open_debt_count >= 1
    async with async_db_factory() as session:
        debt = (
            await session.execute(
                select(DeviceReturnDebt).where(
                    DeviceReturnDebt.device_id == device_id,
                    DeviceReturnDebt.family == family,
                    DeviceReturnDebt.state == "open",
                )
            )
        ).scalars().all()
        assert len(debt) == 1
        device = await session.get(Device, device_id)
        assert device.return_state[family]["state"] == "debt"
        active_lease = (
            await session.execute(
                select(DeviceLease).where(
                    DeviceLease.device_id == device_id,
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).scalar_one()
        assert active_lease.lease_type == LeaseType.MAINTENANCE.value


@pytest.mark.parametrize(
    "family,specialty_key",
    [
        ("monkey", "monkey"),
        ("sleep", "sleep"),
        ("aging-ddr", "aging-ddr"),
        ("power-cycle", "power-cycle"),
        ("gpu", "gpu"),
        ("mtbf", "mtbf"),
        ("usb_net", "usb_net"),
    ],
)
@pytest.mark.asyncio
async def test_compiled_builtin_stop_process_obligation_family_matches_go_disarm_keys(
    async_db_factory, family, specialty_key
):
    snapshot = _builtin_snapshot(
        specialty_key=specialty_key, step_id=f"stop-{family}"
    )
    compiled = compile_v2_steps(snapshot)
    assert len(compiled) == 1
    step = compiled[0]
    assert step["action"] == "builtin:stop_process"
    assert step["action_version"] == ""
    obligation_family = step["params"]["obligation_family"]
    assert obligation_family == family
    assert obligation_family in OBLIGATION_FAMILIES
    pipeline_def = {"workflow_version": 2, "v2_steps": compiled}
    device_id, job_id = await _seed_async_return_job(
        async_db_factory,
        pipeline_def=pipeline_def,
        disarm_results={
            obligation_family: {
                "result": "failed",
                "disarm_action_name": "stop_process",
                "disarm_action_version": "",
            }
        },
    )
    async with async_db_factory() as session:
        outcome = await handle_job_lease_release(
            session, device_id=device_id, job_id=job_id
        )
        await session.commit()
    assert outcome.converted_to_debt is True
    async with async_db_factory() as session:
        debt = (
            await session.execute(
                select(DeviceReturnDebt).where(
                    DeviceReturnDebt.device_id == device_id,
                    DeviceReturnDebt.family == obligation_family,
                    DeviceReturnDebt.state == "open",
                )
            )
        ).scalars().all()
        assert len(debt) == 1


@pytest.mark.parametrize(
    "family,finish_script,version",
    [
        ("power-cycle", "powercycle_finish", "1.0.5"),
        ("gpu", "gpu_finish", "1.0.8"),
        ("aging-ddr", "aging_ddr_finish", "1.0.1"),
    ],
)
@pytest.mark.asyncio
async def test_compiled_legacy_finish_scripts_do_not_build_debt(
    async_db_factory, family, finish_script, version
):
    snapshot = _v2_snapshot_with_steps(
        [
            _v2_script_step(
                step_id=finish_script,
                stage="WORKFLOW_STAGE_POST_5A_DISARM",
                action_name=finish_script,
                action_version=version,
            )
        ],
        specialty_key=family,
    )
    compiled = compile_v2_steps(snapshot)
    device_id, job_id = await _seed_async_return_job(
        async_db_factory,
        pipeline_def={"workflow_version": 2, "v2_steps": compiled},
        disarm_results={
            family: {
                "result": "failed",
                "disarm_action_name": finish_script,
                "disarm_action_version": version,
            }
        },
    )
    async with async_db_factory() as session:
        outcome = await handle_job_lease_release(
            session, device_id=device_id, job_id=job_id
        )
        await session.commit()
    assert outcome.converted_to_debt is False
    assert outcome.open_debt_count == 0
    async with async_db_factory() as session:
        debt_count = len(
            (
                await session.execute(
                    select(DeviceReturnDebt).where(
                        DeviceReturnDebt.device_id == device_id,
                        DeviceReturnDebt.state == "open",
                    )
                )
            ).scalars().all()
        )
        assert debt_count == 0
        device = await session.get(Device, device_id)
        assert device.return_state[family]["state"] == "unverified"
        leases = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.device_id == device_id)
            )
        ).scalars().all()
        assert any(row.status == LeaseStatus.RELEASED.value for row in leases)


@pytest.mark.parametrize(
    "family,finish_script,version",
    [
        ("sleep", "sleep_finish", "1.0.6"),
        ("mtbf", "mtbf_finish", "1.6.0"),
    ],
)
@pytest.mark.asyncio
async def test_compiled_unsplit_finish_scripts_build_debt(
    async_db_factory, family, finish_script, version
):
    snapshot = _v2_snapshot_with_steps(
        [
            _v2_script_step(
                step_id=finish_script,
                stage="WORKFLOW_STAGE_POST_5A_DISARM",
                action_name=finish_script,
                action_version=version,
            )
        ],
        specialty_key=family,
    )
    compiled = compile_v2_steps(snapshot)
    device_id, job_id = await _seed_async_return_job(
        async_db_factory,
        pipeline_def={"workflow_version": 2, "v2_steps": compiled},
        disarm_results={
            family: {
                "result": "failed",
                "disarm_action_name": finish_script,
                "disarm_action_version": version,
            }
        },
    )
    async with async_db_factory() as session:
        outcome = await handle_job_lease_release(
            session, device_id=device_id, job_id=job_id
        )
        await session.commit()
    assert outcome.converted_to_debt is True
    async with async_db_factory() as session:
        assert (
            await session.execute(
                select(DeviceReturnDebt).where(
                    DeviceReturnDebt.device_id == device_id,
                    DeviceReturnDebt.family == family,
                    DeviceReturnDebt.state == "open",
                )
            )
        ).scalars().all()


# ── c) B3：MAINTENANCE 租约 / open DeviceReturnDebt 确定性拒单 ────────────────


@pytest.mark.asyncio
async def test_maintenance_lease_fatal_device_return_debt_open_and_not_overwritten(
    async_db_factory,
):
    bus = _FakeNatsBus()
    host_id, plan_id, dev_id = await _seed_host_device(
        async_db_factory, device_status="MAINTENANCE"
    )
    await _publish_caps(bus, host_id)
    now = datetime.now(timezone.utc)
    async with async_db_factory() as session:
        lease = DeviceLease(
            device_id=dev_id,
            job_id=None,
            host_id=host_id,
            lease_type=LeaseType.MAINTENANCE.value,
            status=LeaseStatus.ACTIVE.value,
            fencing_token=f"{dev_id}:1",
            lease_generation=1,
            agent_instance_id="platform",
            reason="归还欠账",
            holder="platform",
            acquired_at=now,
            renewed_at=now,
            expires_at=now + timedelta(hours=1),
        )
        session.add(lease)
        await session.commit()
        lease_id = int(lease.id)

    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
    )
    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "fatal"
    assert result["reason"] == "device_return_debt_open"

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr.status == PlanRunStatus.FAILED.value
        assert pr.result_summary["reason"] == "device_return_debt_open"
        lease = await session.get(DeviceLease, lease_id)
        assert lease.lease_type == LeaseType.MAINTENANCE.value
        assert lease.status == LeaseStatus.ACTIVE.value
        leases = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.device_id == dev_id)
            )
        ).scalars().all()
        assert len(leases) == 1
        jobs = (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalars().all()
        assert jobs == []


@pytest.mark.parametrize("family", ["flash_integrity", "monkey"])
@pytest.mark.asyncio
async def test_open_device_return_debt_fatal_device_return_debt_open(async_db_factory, family):
    bus = _FakeNatsBus()
    host_id, plan_id, dev_id = await _seed_host_device(async_db_factory)
    await _publish_caps(bus, host_id)
    now = datetime.now(timezone.utc)
    async with async_db_factory() as session:
        session.add(
            DeviceReturnDebt(
                device_id=dev_id,
                family=family,
                source_kind="job",
                source_job_id=None,
                cause="failed",
                state="open",
                created_at=now,
            )
        )
        await session.commit()
    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
    )
    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "fatal"
    assert result["reason"] == "device_return_debt_open"
    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr.status == PlanRunStatus.FAILED.value
        assert pr.result_summary["reason"] == "device_return_debt_open"
        assert (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalars().all() == []


# ── d) H1：WiFi 明文 password 零落盘 + 发前内存水合（真实 NATS） ──────────────


@pytest.mark.asyncio
async def test_h1_wifi_password_never_persisted_and_hydrated_before_dispatch(
    async_db_factory, live_nats_url
):
    snapshot_secret = "snapshot-plaintext-password"
    pool_secret = "pool-real-secret"
    async with _live_bus(live_nats_url) as bus:
        host_id, plan_id, dev_id = await _seed_host_device(async_db_factory)
        await _seed_script(
            async_db_factory, name="setup_network", version="1.0.0", sha256="d" * 64
        )
        await _seed_script(
            async_db_factory, name="connect_wifi", version="1.0.0", sha256="e" * 64
        )
        await _publish_caps(
            bus,
            host_id,
            packages=[
                PackageDigestIn(
                    name="setup_network", version="1.0.0", kind="script", sha256="d" * 64
                ),
                PackageDigestIn(
                    name="connect_wifi", version="1.0.0", kind="script", sha256="e" * 64
                ),
            ],
        )
        pool_id = await _seed_pool(
            async_db_factory,
            max_concurrent_devices=5,
            config={"ssid": "pool-ssid", "password": pool_secret, "egress": "direct"},
        )
        snapshot = _v2_snapshot_with_steps(
            [
                _v2_script_step(
                    step_id="setup-net",
                    stage="WORKFLOW_STAGE_PRE_TEST",
                    action_name="setup_network",
                    action_version="1.0.0",
                    params={"resource_type": "wifi", "password": snapshot_secret},
                ),
                _v2_script_step(
                    step_id="connect-wifi",
                    stage="WORKFLOW_STAGE_PRE_TEST",
                    action_name="connect_wifi",
                    action_version="1.0.0",
                    sort_order=1,
                    params={"ssid": "step-ssid", "password": snapshot_secret},
                ),
            ],
            specialty_key="monkey",
        )
        run_id, attempt_id = await _seed_run(
            async_db_factory,
            host_id=host_id,
            device_id=dev_id,
            plan_id=plan_id,
            snapshot=snapshot,
            run_context={"execution_engine": "v2", "network_pool_id": pool_id},
        )

        outcome, detail, dispatches = await _commit_admission_tx_async(
            async_db_factory, plan_run_id=run_id, attempt_id=attempt_id
        )
        assert outcome == "admitted", (outcome, detail)
        assert len(dispatches) == 1

        async with async_db_factory() as session:
            pr = await session.get(PlanRun, run_id)
            job = (
                await session.execute(
                    select(JobInstance).where(JobInstance.plan_run_id == run_id)
                )
            ).scalar_one()
            allocation = (
                await session.execute(
                    select(ResourceAllocation).where(
                        ResourceAllocation.job_instance_id == job.id
                    )
                )
            ).scalar_one()
            outbox = pr.run_context.get("v2_dispatch_outbox")
            assert outbox
            snapshot_text = json.dumps(pr.plan_snapshot, sort_keys=True)
            pipeline_text = json.dumps(job.pipeline_def, sort_keys=True)
            outbox_text = json.dumps(outbox, sort_keys=True)
            allocation_text = json.dumps(allocation.allocated_params, sort_keys=True)
            for text_blob in (snapshot_text, pipeline_text, outbox_text, allocation_text):
                assert "password" not in text_blob
                assert snapshot_secret not in text_blob
                assert pool_secret not in text_blob
            assert pr.plan_snapshot["v2_steps"][0]["params"].get("ssid") is None
            assert job.pipeline_def["v2_steps"][0]["params"].get("ssid") == "pool-ssid"
            assert (
                job.pipeline_def["v2_steps"][0]["params"].get("network_pool_id")
                == pool_id
            )
            outbox_step0_params = json.loads(outbox[0]["steps"][0]["params_json"])
            assert outbox_step0_params.get("ssid") == "pool-ssid"
            assert outbox_step0_params.get("network_pool_id") == pool_id

        flush_res = await _flush_dispatch_outbox_async(
            async_db_factory, bus=bus, plan_run_id=run_id
        )
        assert flush_res.state == "completed", flush_res
        assert flush_res.published == 1

        subject = f"stp.commands.host.{encode_kv_segment(host_id)}.dispatch"
        raw = await bus.jetstream.get_last_msg(STREAM_COMMANDS, subject=subject)
        env = agent_v2_pb2.Envelope()
        env.ParseFromString(raw.data)
        assert env.WhichOneof("payload") == "stage_dispatch"
        cmd = env.stage_dispatch
        steps_by_name = {s.action_name: s for s in cmd.steps}
        assert set(steps_by_name) == {"setup_network", "connect_wifi"}
        setup_params = json.loads(steps_by_name["setup_network"].params_json)
        connect_params = json.loads(steps_by_name["connect_wifi"].params_json)
        assert setup_params["password"] == pool_secret
        assert setup_params["ssid"] == "pool-ssid"
        assert setup_params["network_pool_id"] == pool_id
        assert connect_params["password"] == pool_secret
        # 发前水合绝不回写 PG
        async with async_db_factory() as session:
            pr_after = await session.get(PlanRun, run_id)
            job_after = (
                await session.execute(
                    select(JobInstance).where(JobInstance.plan_run_id == run_id)
                )
            ).scalar_one()
            assert pool_secret not in json.dumps(pr_after.plan_snapshot)
            assert pool_secret not in json.dumps(job_after.pipeline_def)
            assert "password" not in json.dumps(job_after.pipeline_def)
            assert "v2_dispatch_outbox" not in (pr_after.run_context or {})


# ── e) H2：wifi 池容量联去重、活跃会话拦截、预留与 abort_v2 释放 ─────────────


@pytest.mark.asyncio
async def test_h2_wifi_pool_union_deduplicated_capacity_and_reserved_session(
    async_db_factory,
):
    bus = _FakeNatsBus()
    pool_id = await _seed_pool(async_db_factory, max_concurrent_devices=2)
    host_a, plan_a, dev_a = await _seed_host_device(async_db_factory)
    host_c, plan_c, dev_c = await _seed_host_device(async_db_factory)
    await _publish_caps(bus, host_a)
    await _publish_caps(bus, host_c)
    # 同一设备 A 同时出现在活跃 DeviceNetworkSession 与 ResourceAllocation -> 联合去重计 1
    await _seed_manual_wifi_session(
        async_db_factory, device_id=dev_a, host_id=host_a, pool_id=pool_id
    )
    await _seed_existing_allocation(
        async_db_factory,
        device_id=dev_a,
        host_id=host_a,
        plan_id=plan_a,
        pool_id=pool_id,
    )

    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_c,
        device_id=dev_c,
        plan_id=plan_c,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        run_context={"execution_engine": "v2", "network_pool_id": pool_id},
    )
    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "admitted", result

    async with async_db_factory() as session:
        job = (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalar_one()
        alloc = (
            await session.execute(
                select(ResourceAllocation).where(
                    ResourceAllocation.job_instance_id == job.id
                )
            )
        ).scalar_one()
        assert alloc.device_id == dev_c
        assert alloc.resource_pool_id == pool_id
        assert "password" not in json.dumps(alloc.allocated_params)
        sess = (
            await session.execute(
                select(DeviceNetworkSession).where(
                    DeviceNetworkSession.job_instance_id == job.id
                )
            )
        ).scalar_one()
        assert sess.resource_type == "wifi"
        assert sess.source == "job"
        assert sess.status == "RESERVED"
        assert sess.resource_pool_id == pool_id
        assert sess.lease_id is None
        assert sess.generation is None
        assert sess.device_id == dev_c


@pytest.mark.asyncio
async def test_h2_wifi_pool_full_requeues_resource_busy(async_db_factory):
    bus = _FakeNatsBus()
    pool_id = await _seed_pool(async_db_factory, max_concurrent_devices=2)
    host_a, plan_a, dev_a = await _seed_host_device(async_db_factory)
    host_b, plan_b, dev_b = await _seed_host_device(async_db_factory)
    host_c, plan_c, dev_c = await _seed_host_device(async_db_factory)
    await _publish_caps(bus, host_c)
    await _seed_manual_wifi_session(
        async_db_factory, device_id=dev_a, host_id=host_a, pool_id=pool_id
    )
    await _seed_existing_allocation(
        async_db_factory,
        device_id=dev_b,
        host_id=host_b,
        plan_id=plan_b,
        pool_id=pool_id,
    )
    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_c,
        device_id=dev_c,
        plan_id=plan_c,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        run_context={"execution_engine": "v2", "network_pool_id": pool_id},
    )
    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "requeued"
    assert result["queue_reason"] == "RESOURCE_BUSY"
    blockers = result["blockers"]
    assert blockers[0]["reason"] == "wifi_pool_full"
    assert blockers[0]["network_pool_id"] == pool_id
    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr.status == PlanRunStatus.QUEUED.value
        assert pr.queue_reason == "RESOURCE_BUSY"
        assert (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalars().all() == []


@pytest.mark.asyncio
async def test_h2_wifi_pool_concurrent_admissions_serialize_at_capacity(async_db_factory):
    bus = _FakeNatsBus()
    pool_id = await _seed_pool(async_db_factory, max_concurrent_devices=1)
    host_1, plan_1, dev_1 = await _seed_host_device(async_db_factory)
    host_2, plan_2, dev_2 = await _seed_host_device(async_db_factory)
    await _publish_caps(bus, host_1)
    await _publish_caps(bus, host_2)
    run1, att1 = await _seed_run(
        async_db_factory,
        host_id=host_1,
        device_id=dev_1,
        plan_id=plan_1,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        run_context={"execution_engine": "v2", "network_pool_id": pool_id},
    )
    run2, att2 = await _seed_run(
        async_db_factory,
        host_id=host_2,
        device_id=dev_2,
        plan_id=plan_2,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        run_context={"execution_engine": "v2", "network_pool_id": pool_id},
    )
    results = await asyncio.gather(
        admit_plan_run_v2(run1, att1, bus=bus, session_factory=async_db_factory),
        admit_plan_run_v2(run2, att2, bus=bus, session_factory=async_db_factory),
    )
    outcomes = sorted(r["outcome"] for r in results)
    assert outcomes == ["admitted", "requeued"], results
    requeued = [r for r in results if r["outcome"] == "requeued"][0]
    assert requeued["queue_reason"] == "RESOURCE_BUSY"


@pytest.mark.asyncio
async def test_h2_active_network_session_blocks_target_device(async_db_factory):
    bus = _FakeNatsBus()
    pool_id = await _seed_pool(async_db_factory, max_concurrent_devices=5)
    host_id, plan_id, dev_id = await _seed_host_device(async_db_factory)
    await _publish_caps(bus, host_id)
    session_id = await _seed_manual_wifi_session(
        async_db_factory, device_id=dev_id, host_id=host_id, pool_id=pool_id
    )
    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        run_context={"execution_engine": "v2", "network_pool_id": pool_id},
    )
    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "requeued"
    assert result["queue_reason"] == "DEVICE_BUSY"
    assert any(
        b.get("reason") == "active_network_session" and b.get("device_id") == dev_id
        for b in result["blockers"]
    )
    async with async_db_factory() as session:
        sess = await session.get(DeviceNetworkSession, session_id)
        assert sess.status == "ACTIVE"
        assert (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalars().all() == []


@pytest.mark.asyncio
async def test_h2_usb_net_pool_rejected_deterministically(async_db_factory):
    bus = _FakeNatsBus()
    pool_id = await _seed_pool(
        async_db_factory,
        resource_type="usb_net",
        config={"egress": "direct"},
    )
    host_id, plan_id, dev_id = await _seed_host_device(async_db_factory)
    await _publish_caps(bus, host_id)
    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        run_context={"execution_engine": "v2", "network_pool_id": pool_id},
    )
    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "fatal"
    assert result["reason"] == "network_pool_type_unsupported"
    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr.status == PlanRunStatus.FAILED.value
        assert pr.result_summary["reason"] == "network_pool_type_unsupported"
        assert (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalars().all() == []
        assert (
            await session.execute(
                select(DeviceNetworkSession).where(
                    DeviceNetworkSession.device_id == dev_id
                )
            )
        ).scalars().all() == []


@pytest.mark.asyncio
async def test_h2_abort_v2_set_a_releases_reserved_wifi_session_and_resets_device(
    async_db_factory,
):
    bus = _FakeNatsBus()
    pool_id = await _seed_pool(async_db_factory, max_concurrent_devices=5)
    host_id, plan_id, dev_id = await _seed_host_device(
        async_db_factory, device_status="ONLINE", adb_connected=True
    )
    await _publish_caps(bus, host_id)
    run_id, attempt_id = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        run_context={"execution_engine": "v2", "network_pool_id": pool_id},
    )
    outcome, detail, _dispatches = await _commit_admission_tx_async(
        async_db_factory, plan_run_id=run_id, attempt_id=attempt_id
    )
    assert outcome == "admitted", (outcome, detail)
    async with async_db_factory() as session:
        job = (
            await session.execute(
                select(JobInstance).where(JobInstance.plan_run_id == run_id)
            )
        ).scalar_one()
        job_id = int(job.id)
        sess = (
            await session.execute(
                select(DeviceNetworkSession).where(
                    DeviceNetworkSession.job_instance_id == job_id
                )
            )
        ).scalar_one()
        assert sess.status == "RESERVED"
        device = await session.get(Device, dev_id)
        assert device.status == "BUSY"

    async with async_db_factory() as session:
        abort_result = await abort_plan_run_v2(
            session,
            plan_run_id=run_id,
            reason="operator_cancel",
            operator="alice",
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
        device = await session.get(Device, dev_id)
        assert device.status == "ONLINE"
        lease = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.job_id == job_id)
            )
        ).scalar_one()
        assert lease.status == LeaseStatus.RELEASED.value
        pr = await session.get(PlanRun, run_id)
        assert "v2_dispatch_outbox" not in (pr.run_context or {})
        job = await session.get(JobInstance, job_id)
        assert job.status == JobStatus.ABORTED.value

    source = (
        Path(__file__).resolve().parents[2]
        / "backend"
        / "services"
        / "abort_v2.py"
    ).read_text(encoding="utf-8")
    assert "settle_job_network_session_async" in source
    device_lock_idx = source.index("select(Device)\n")
    dns_lock_idx = source.index(
        "DeviceNetworkSession.job_instance_id.in_(sorted(unpublished_ids))"
    )
    lease_lock_idx = source.index("leases_by_job: dict[int, DeviceLease] = {}")
    assert device_lock_idx < dns_lock_idx < lease_lock_idx


# ── f) H5 + U1a C2：reaper 排除 V2、V2AdmissionPump、main 关停顺序 ────────────


def test_precheck_reaper_ignores_v2_precheck_but_keeps_v1_and_null_context(
    db_session, monkeypatch
):
    from backend.scheduler import precheck_reaper

    # 全量套件里 task_queue 的全局事件循环可能已被其他用例关闭；按现有
    # precheck_reaper 测试惯例显式桩掉 SAQ 读接口，保证用例与执行顺序无关。
    monkeypatch.setattr(precheck_reaper, "get_saq_job_state_sync", lambda _key: None)
    monkeypatch.setattr(precheck_reaper, "is_worker_alive_sync", lambda _wid: False)
    now = datetime.now(timezone.utc)
    plan = Plan(name=f"u1b-reaper-{uuid.uuid4().hex[:6]}", timeout_seconds=3600)
    db_session.add(plan)
    db_session.flush()
    stale_at = now - timedelta(seconds=10_000)

    def _add_run(run_context):
        pr = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.PRECHECK.value,
            plan_snapshot={},
            run_type="MANUAL",
            run_context=run_context,
            precheck_started_at=stale_at,
            enqueued_at=stale_at - timedelta(seconds=60),
        )
        db_session.add(pr)
        db_session.flush()
        return pr

    v2_run = _add_run({"execution_engine": "v2"})
    null_run = _add_run(None)
    v1_run = _add_run({"execution_engine": "v1", "dispatch_device_ids": [1]})
    db_session.commit()

    summary = reconcile_stale_precheck_v2(db=db_session)
    assert summary["checked"] == 2, summary
    assert summary["requeued"] == 2, summary
    assert summary["failed"] == 0, summary
    db_session.expire_all()
    v2_after = db_session.get(PlanRun, v2_run.id)
    assert v2_after.status == PlanRunStatus.PRECHECK.value
    assert v2_after.precheck_started_at is not None
    for run in (null_run, v1_run):
        after = db_session.get(PlanRun, run.id)
        assert after.status == PlanRunStatus.QUEUED.value
        assert after.queue_reason == "PRECHECK_STALE"
        assert (after.run_context or {}).get("admission_requeue_attempts") == 1


@pytest.mark.asyncio
async def test_v2_pump_exclusively_reclaims_stale_v2_precheck(async_db_factory):
    now = datetime.now(timezone.utc)
    host_id, plan_id, dev_id = await _seed_host_device(async_db_factory)
    stale_at = now - timedelta(seconds=10_000)

    v2_requeue_id, _ = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        status=PlanRunStatus.PRECHECK.value,
        precheck_started_at=stale_at,
        run_context={"execution_engine": "v2"},
    )
    v2_failed_id, _ = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        status=PlanRunStatus.PRECHECK.value,
        precheck_started_at=stale_at,
        run_context={
            "execution_engine": "v2",
            "admission_requeue_attempts": 3,
        },
    )
    v1_precheck_id, _ = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        status=PlanRunStatus.PRECHECK.value,
        precheck_started_at=stale_at,
        run_context={"execution_engine": "v1"},
    )
    v1_queued_id, _ = await _seed_run(
        async_db_factory,
        host_id=host_id,
        device_id=dev_id,
        plan_id=plan_id,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        status=PlanRunStatus.QUEUED.value,
        run_context={"execution_engine": "v1"},
    )

    pump = V2AdmissionPump(
        session_factory=async_db_factory,
        bus=_FakeNatsBus(),
        interval_seconds=60.0,
    )
    stats = await pump.tick_once(now=now)
    assert stats["precheck_requeued"] == 1, stats
    assert stats["precheck_failed"] == 1, stats
    assert stats["claimed"] == 0, stats

    async with async_db_factory() as session:
        requeued = await session.get(PlanRun, v2_requeue_id)
        assert requeued.status == PlanRunStatus.QUEUED.value
        assert requeued.queue_reason == "PRECHECK_STALE"
        assert requeued.precheck_started_at is None
        assert requeued.admission_attempt_id is None
        assert requeued.next_admission_at is not None
        assert requeued.next_admission_at > now
        assert requeued.run_context["admission_requeue_attempts"] == 1
        failed = await session.get(PlanRun, v2_failed_id)
        assert failed.status == PlanRunStatus.FAILED.value
        assert failed.result_summary["reason"] == "admission_requeue_exhausted"
        assert failed.ended_at is not None
        v1_pre = await session.get(PlanRun, v1_precheck_id)
        assert v1_pre.status == PlanRunStatus.PRECHECK.value
        assert v1_pre.precheck_started_at is not None
        v1_queued = await session.get(PlanRun, v1_queued_id)
        assert v1_queued.status == PlanRunStatus.QUEUED.value
        assert v1_queued.admission_attempt_id is None
    assert pump.queued_depth == 1


@pytest.mark.asyncio
async def test_v2_pump_bad_row_isolation_and_structured_status(async_db_factory):
    bus = _FakeNatsBus()
    bad_host, bad_plan, bad_dev = await _seed_host_device(async_db_factory)
    good_host, good_plan, good_dev = await _seed_host_device(async_db_factory)
    await _seed_script(
        async_db_factory, name="monkey_start", version="2.0.0", sha256="a" * 64
    )
    await _publish_caps(
        bus,
        bad_host,
        packages=[
            PackageDigestIn(
                name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64
            )
        ],
    )
    await _publish_caps(bus, good_host)
    bad_snapshot = {
        "plan": {"specialty_key": "monkey", "timeout_seconds": 60},
        "steps": [
            {
                "step_key": "s1",
                "stage": "init",
                "script_name": "monkey_start",
                "script_version": "2.0.0",
                "params": {},
            },
            {
                "step_key": "s2",
                "stage": "bogus",
                "script_name": "monkey_start",
                "script_version": "2.0.0",
                "params": {},
            },
        ],
    }
    bad_run_id, _ = await _seed_run(
        async_db_factory,
        host_id=bad_host,
        device_id=bad_dev,
        plan_id=bad_plan,
        snapshot=bad_snapshot,
        status=PlanRunStatus.QUEUED.value,
        run_context={"execution_engine": "v2"},
    )
    good_run_id, _ = await _seed_run(
        async_db_factory,
        host_id=good_host,
        device_id=good_dev,
        plan_id=good_plan,
        snapshot=_builtin_snapshot(specialty_key="monkey"),
        status=PlanRunStatus.QUEUED.value,
        run_context={"execution_engine": "v2"},
    )

    await start_v2_admission_pump(
        session_factory=async_db_factory,
        bus=bus,
        interval_seconds=3600.0,
        batch_size=5,
    )

    async def _tick_done() -> bool:
        status = get_v2_admission_pump_status()
        if not status["last_tick_at"]:
            return False
        async with async_db_factory() as session:
            good = await session.get(PlanRun, good_run_id)
            return good.status == PlanRunStatus.RUNNING.value

    assert await _wait_until(_tick_done, timeout=15.0), get_v2_admission_pump_status()
    status = get_v2_admission_pump_status()
    assert set(status) == {
        "running",
        "last_tick_at",
        "queued_depth",
        "consecutive_failures",
        "last_error_code",
    }
    assert status["running"] is True
    assert isinstance(status["last_tick_at"], str) and status["last_tick_at"]
    assert status["queued_depth"] == 0
    assert status["consecutive_failures"] == 1
    assert status["last_error_code"] and "admission_error" in status["last_error_code"]
    pump = get_v2_admission_pump()
    assert pump is not None
    assert pump.last_stats["admitted"] == 1
    assert pump.last_stats["errors"] >= 1
    async with async_db_factory() as session:
        bad = await session.get(PlanRun, bad_run_id)
        assert bad.status == PlanRunStatus.PRECHECK.value
        good = await session.get(PlanRun, good_run_id)
        assert good.status == PlanRunStatus.RUNNING.value
    assert get_v2_admission_pump_status()["running"] is True

    await stop_v2_admission_pump()
    stopped = get_v2_admission_pump_status()
    assert stopped["running"] is False
    assert set(stopped) == {
        "running",
        "last_tick_at",
        "queued_depth",
        "consecutive_failures",
        "last_error_code",
    }


@pytest.mark.asyncio
async def test_lifespan_cleanup_stops_v2_admission_pump_before_close_nats_bus(
    monkeypatch,
):
    import backend.main as main_mod

    events: list[str] = []

    async def _stop_pump():
        events.append("stop_v2_admission_pump")

    async def _stop_renewer():
        events.append("stop_v2_lease_renewer")

    async def _close_nats():
        events.append("close_nats_bus")

    async def _noop_async(*_args, **_kwargs):
        return None

    monkeypatch.setattr(main_mod, "stop_v2_admission_pump", _stop_pump)
    monkeypatch.setattr(main_mod, "stop_v2_lease_renewer", _stop_renewer)
    monkeypatch.setattr(main_mod, "close_nats_bus", _close_nats)
    for name in (
        "stop_log_funnel_consumer",
        "stop_job_progress_bridge",
        "stop_event_hub",
        "stop_presence_watcher",
        "stop_saq_worker",
        "stop_saq_producer",
    ):
        if hasattr(main_mod, name):
            monkeypatch.setattr(main_mod, name, _noop_async)
    monkeypatch.setattr(main_mod, "close_object_store", lambda: None)

    class _DummyEngine:
        async def dispose(self):
            return None

    monkeypatch.setattr(main_mod, "async_engine", _DummyEngine())
    monkeypatch.setattr(main_mod, "redis_client", None, raising=False)

    await main_mod._lifespan_cleanup(None)
    assert "stop_v2_admission_pump" in events
    assert "close_nats_bus" in events
    assert events.index("stop_v2_admission_pump") < events.index("close_nats_bus")

    source = (
        Path(__file__).resolve().parents[2] / "backend" / "main.py"
    ).read_text(encoding="utf-8")
    assert re.search(
        r"if is_nats_enabled\(\) and is_admission_v2_enabled\(\):\s*\n\s*await start_v2_admission_pump\(\)",
        source,
    )
    assert "await start_v2_admission_pump()" in source
