"""V2 零同步 RPC 纯异步准入引擎单元、事务与 8.31 并发压测（ADR-0074 D4）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import itertools
import json
import os
import time
import uuid

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from backend.api.schemas.telemetry_v2 import HostCapabilitiesIn, PackageDigestIn
from backend.core.database import normalize_async_database_url, normalize_sync_database_url
from backend.core.nats_bus import KV_HOST_CAPABILITIES, NatsBus, STREAM_COMMANDS
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import (
    NatsSettings,
    reset_v2_infra_settings_cache,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.script import Script
import backend.services.admission_v2 as admission_v2_mod
from backend.services.admission_v2 import (
    _build_v2_wire_step_specs,
    _build_wire_step_specs,
    admit_plan_run_v2,
    classify_plan_run_engine,
    compile_v2_steps,
    evaluate_hosts_from_kv,
    evaluate_plan_run_readiness_v2,
    flush_pending_dispatches_v2,
)
from backend.services.plan_run_abort import abort_plan_run
from backend.services.telemetry_kv import (
    encode_kv_segment,
    publish_host_capabilities,
)


class _FakeNatsBus:
    def __init__(
        self,
        *,
        kv_delay_seconds: float = 0.0,
        js_delay_seconds: float = 0.0,
        fail_js_publish: bool = False,
    ) -> None:
        self.is_connected = True
        self.kv_delay_seconds = kv_delay_seconds
        self.js_delay_seconds = js_delay_seconds
        self.fail_js_publish = fail_js_publish
        self.kv: dict[str, dict[str, bytes]] = {KV_HOST_CAPABILITIES: {}}
        self.core_events: list[tuple[str, bytes]] = []
        self.js_events: list[tuple[str, bytes, str | None]] = []

    async def kv_put(self, bucket: str, key: str, value: bytes) -> int:
        self.kv.setdefault(bucket, {})[key] = value
        return len(self.kv[bucket])

    async def kv_get(self, bucket: str, key: str) -> bytes | None:
        if self.kv_delay_seconds > 0:
            await asyncio.sleep(self.kv_delay_seconds)
        return self.kv.get(bucket, {}).get(key)

    async def publish_core(self, subject: str, payload: bytes) -> None:
        self.core_events.append((subject, payload))

    async def publish_jetstream(
        self, subject: str, payload: bytes, *, msg_id: str | None = None, **kwargs
    ) -> object:
        if self.js_delay_seconds > 0:
            await asyncio.sleep(self.js_delay_seconds)
        if self.fail_js_publish:
            raise RuntimeError("simulated NATS JetStream publish failure")
        self.js_events.append((subject, payload, msg_id))
        return object()


@pytest.fixture(autouse=True)
def _reset_v2_admission_settings():
    reset_v2_infra_settings_cache()
    yield
    reset_v2_infra_settings_cache()


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


_PRECHECK_HOST_IP_SEQ = itertools.count(1)


def _next_precheck_host_ip() -> str:
    """顺序分配 RFC 5737 TEST-NET-2 IP，避免 PYTHONHASHSEED 触发 uq_host_ip 碰撞。"""
    octet = ((next(_PRECHECK_HOST_IP_SEQ) - 1) % 250) + 1
    return f"198.51.100.{octet}"


async def _seed_precheck_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    host_id: str = "host-1",
    retired_host: bool = False,
    device_online: bool = True,
    device_host_override: str | None = None,
    script_active: bool = True,
) -> tuple[int, str, int]:
    now = datetime.now(timezone.utc)
    attempt_id = f"att-{uuid.uuid4().hex[:10]}"
    async with factory() as session:
        host = Host(
            id=host_id,
            hostname=host_id,
            name=host_id,
            ip=_next_precheck_host_ip(),
            status="ONLINE",
            last_heartbeat=now,
            last_agent_instance_id="inst-1",
            retired_at=now if retired_host else None,
        )
        session.add(host)
        if device_host_override and device_host_override != host_id:
            session.add(
                Host(
                    id=device_host_override,
                    hostname=device_host_override,
                    name=device_host_override,
                    ip=_next_precheck_host_ip(),
                    status="ONLINE",
                    last_heartbeat=now,
                )
            )
        script = (
            await session.execute(
                select(Script).where(Script.name == "monkey_start", Script.version == "2.0.0")
            )
        ).scalar_one_or_none()
        if script is None:
            script = Script(
                name="monkey_start",
                display_name="Monkey Start",
                category="stability",
                script_type="python",
                version="2.0.0",
                nfs_path="/scripts/monkey_start/v2/run.py",
                content_sha256="b" * 64,
                package_sha256="a" * 64,
                is_active=script_active,
            )
            session.add(script)
        else:
            script.is_active = script_active
        plan = Plan(
            name=f"plan-{uuid.uuid4().hex[:6]}",
            description="v2 admission test",
        )
        session.add(plan)
        await session.flush()

        dev = Device(
            serial=f"SER-{uuid.uuid4().hex[:8]}",
            host_id=device_host_override or host_id,
            model="NX3",
            platform="MTK",
            status="ONLINE" if device_online else "OFFLINE",
            adb_state="device" if device_online else "offline",
            adb_connected=device_online,
            last_seen=now,
        )
        session.add(dev)
        await session.flush()

        pr = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.PRECHECK.value,
            run_type="MANUAL",
            plan_snapshot={
                "plan_name": plan.name,
                "plan": {
                    "specialty_key": "monkey",
                    "timeout_seconds": 3600,
                    "patrol_interval_seconds": 60,
                },
                "steps": [
                    {
                        "step_key": "s1",
                        "stage": "patrol",
                        "script_name": "monkey_start",
                        "script_version": "2.0.0",
                        "default_params": {"throttle_ms": 300},
                        "params": {"seed": 42},
                        "timeout_seconds": 300,
                    }
                ],
            },
            run_context={},
            enqueued_at=now - timedelta(seconds=10),
            precheck_started_at=now,
            admission_attempt_id=attempt_id,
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
                device_id=dev.id,
                host_id_snapshot=host_id,
                sort_order=0,
            )
        )
        await session.commit()
        return pr.id, attempt_id, dev.id


@pytest.mark.asyncio
async def test_admit_plan_run_v2_happy_path_materializes_job_lease_and_dispatch(async_db_factory):
    """全量纯异步准入成功路径：KV 命中 → 单短异步事务落 Job+Lease → 发布 Protobuf 派发指令。"""
    bus = _FakeNatsBus()
    run_id, attempt_id, dev_id = await _seed_precheck_run(async_db_factory, host_id="host-ready")
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-ready",
            agent_version="2.0.0",
            installed_packages=[
                PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
            ],
        ),
        bus=bus,
    )

    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "admitted"
    assert result["jobs_created"] == 1
    assert result["commands_published"] == 1

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr is not None
        assert pr.status == PlanRunStatus.RUNNING.value
        assert pr.total_job_count == 1
        assert pr.run_context["execution_engine"] == "v2"
        job = (await session.execute(select(JobInstance).where(JobInstance.plan_run_id == run_id))).scalar_one()
        assert job.status == JobStatus.PENDING.value
        assert job.device_id == dev_id
        lease = (await session.execute(select(DeviceLease).where(DeviceLease.device_id == dev_id))).scalar_one()
        assert lease.status == LeaseStatus.ACTIVE.value
        assert lease.lease_generation == 1
        st = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job.id)
            )
        ).scalar_one()
        assert st.plan_run_id == run_id
        assert st.root_plan_run_id == (pr.root_plan_run_id or pr.id)
        assert st.execution_epoch == 1
        assert st.lease_fencing_token == 1
        assert st.device_serial
        assert st.host_id == "host-ready"
        assert await classify_plan_run_engine(session, plan_run_id=run_id) == "v2"
        assert await classify_plan_run_engine(session, root_plan_run_id=run_id) == "v2"

    # 校验发往 NATS STP_COMMANDS 的 Protobuf StageDispatchCommand 携带完整步骤、专项、有效时长与代次（R5）
    dispatch_msgs = [m for m in bus.js_events if ".dispatch" in m[0]]
    assert len(dispatch_msgs) == 1
    env = agent_v2_pb2.Envelope()
    env.ParseFromString(dispatch_msgs[0][1])
    assert env.WhichOneof("payload") == "stage_dispatch"
    cmd = env.stage_dispatch
    assert cmd.plan_run_id == run_id
    assert cmd.execution_epoch == 1
    assert cmd.lease_fencing_token == 1
    assert cmd.specialty_key == "monkey"
    assert cmd.effective_duration_seconds == 3600
    assert len(cmd.steps) == 1
    step0 = cmd.steps[0]
    assert step0.step_id == "s1"
    assert step0.stage == agent_v2_pb2.WORKFLOW_STAGE_LOOP_4A_MONITOR
    assert step0.action_kind == agent_v2_pb2.ACTION_KIND_SCRIPT
    assert step0.action_name == "monkey_start"
    assert step0.action_version == "2.0.0"
    assert json.loads(step0.params_json) == {"seed": 42, "throttle_ms": 300}
    assert step0.timeout_seconds == 300
    assert step0.interval_seconds == 60
    assert len(step0.required_packages) == 1
    assert step0.required_packages[0].sha256 == "a" * 64


@pytest.mark.asyncio
async def test_classify_plan_run_engine_handles_explicit_v1_mixed_and_legacy_rows(async_db_factory):
    """I2：统一引擎判据兼容显式 v1/v2 标记、混合根树与无标记的存量 V2 事实行。"""
    from backend.models.plan_run import PlanRun

    now = datetime.now(timezone.utc)
    async with async_db_factory() as session:
        plan = Plan(name=f"engine-{uuid.uuid4().hex[:6]}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()
        v1_run = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.SUCCESS.value,
            run_type="MANUAL",
            chain_role="root",
            plan_snapshot={"plan": {}, "steps": []},
            run_context={"execution_engine": "v1"},
            started_at=now,
        )
        session.add(v1_run)
        await session.flush()
        assert await classify_plan_run_engine(session, plan_run_id=v1_run.id) == "v1"

        v2_child = PlanRun(
            plan_id=plan.id,
            root_plan_run_id=v1_run.id,
            parent_plan_run_id=v1_run.id,
            status=PlanRunStatus.SUCCESS.value,
            run_type="MANUAL",
            chain_role="catchup",
            chain_index=1,
            plan_snapshot={"plan": {}, "steps": []},
            run_context={"execution_engine": "v2"},
            started_at=now,
        )
        session.add(v2_child)
        await session.flush()
        assert await classify_plan_run_engine(session, plan_run_id=v2_child.id) == "v2"
        assert await classify_plan_run_engine(session, root_plan_run_id=v1_run.id) == "mixed"

        # 存量数据：无 execution_engine 键，但存在 v2_job_stream_state 行 → v2
        legacy_run = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            chain_role="root",
            plan_snapshot={"plan": {}, "steps": []},
            run_context={},
            started_at=now,
        )
        session.add(legacy_run)
        await session.flush()
        session.add(V2JobStreamState(
            job_id=990001,
            plan_run_id=legacy_run.id,
            root_plan_run_id=legacy_run.id,
            host_id="host-legacy",
            device_serial="SER-LEGACY",
            platform="MTK",
            execution_epoch=1,
            lease_fencing_token=1,
        ))
        await session.flush()
        assert await classify_plan_run_engine(session, plan_run_id=legacy_run.id) == "v2"
        assert await classify_plan_run_engine(session, root_plan_run_id=legacy_run.id) == "v2"
        await session.rollback()


@pytest.mark.asyncio
async def test_classify_single_run_ignores_root_delivery_package(async_db_factory):
    """v1.4 §1 I2：单 Run 模式仅查自身，根树冻结包不得污染纯 V1 子 Run。"""
    from backend.models.delivery_v2 import V2DeliveryPackage
    from backend.models.plan_run import PlanRun

    now = datetime.now(timezone.utc)
    async with async_db_factory() as session:
        plan = Plan(name=f"engine-pkg-{uuid.uuid4().hex[:6]}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()
        root = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.SUCCESS.value,
            run_type="MANUAL",
            chain_role="root",
            plan_snapshot={"plan": {}, "steps": []},
            run_context={},
            started_at=now,
            total_job_count=0,
        )
        session.add(root)
        await session.flush()
        child_marked = PlanRun(
            plan_id=plan.id,
            root_plan_run_id=root.id,
            parent_plan_run_id=root.id,
            status=PlanRunStatus.SUCCESS.value,
            run_type="MANUAL",
            chain_role="catchup",
            chain_index=1,
            plan_snapshot={"plan": {}, "steps": []},
            run_context={"execution_engine": "v1"},
            started_at=now,
            total_job_count=0,
        )
        child_unmarked = PlanRun(
            plan_id=plan.id,
            root_plan_run_id=root.id,
            parent_plan_run_id=root.id,
            status=PlanRunStatus.SUCCESS.value,
            run_type="MANUAL",
            chain_role="catchup",
            chain_index=2,
            plan_snapshot={"plan": {}, "steps": []},
            run_context={},
            started_at=now,
            total_job_count=0,
        )
        session.add_all([child_marked, child_unmarked])
        await session.flush()
        session.add(V2DeliveryPackage(
            package_id=f"dlv_test_{uuid.uuid4().hex[:10]}",
            root_plan_run_id=root.id,
            plan_run_ids_json=[root.id, child_marked.id, child_unmarked.id],
            manifest_sha256="d" * 64,
            execution_state="SETTLED",
            log_convergence_state="CONVERGED",
            confirm_known_gaps=False,
        ))
        await session.flush()

        seen_sql: list[str] = []
        original_execute = session.execute

        async def _spy_execute(statement, *args, **kwargs):
            seen_sql.append(str(statement))
            return await original_execute(statement, *args, **kwargs)

        session.execute = _spy_execute  # type: ignore[method-assign]
        assert await classify_plan_run_engine(session, plan_run_id=child_marked.id) == "v1"
        assert await classify_plan_run_engine(session, plan_run_id=child_unmarked.id) == "v1"
        assert all("v2_delivery_package" not in sql for sql in seen_sql), (
            f"单 Run 模式不得查询根树级 V2DeliveryPackage: {seen_sql}"
        )

        seen_sql.clear()
        # 根树模式仍兼容仅含 V2DeliveryPackage 的存量场景，并与显式 v1 子 Run 判 mixed
        assert await classify_plan_run_engine(session, root_plan_run_id=root.id) == "mixed"
        assert any("v2_delivery_package" in sql for sql in seen_sql)
        await session.rollback()


@pytest.mark.asyncio
async def test_r4_dispatch_publish_failure_records_outbox_and_recovers_on_retry(async_db_factory):
    """R4 反例：Phase B 提交后 NATS 发布失败如实返回 dispatch_pending，同 attempt 重试与后台补发均可收敛。"""
    bus = _FakeNatsBus(fail_js_publish=True)
    run_id, attempt_id, dev_id = await _seed_precheck_run(async_db_factory, host_id="host-r4-outbox")
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-r4-outbox",
            agent_version="2.0.0",
            installed_packages=[
                PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
            ],
        ),
        bus=bus,
    )

    # 1) 首次准入：Phase B 提交 RUNNING/Job/Lease + outbox，NATS 发布失败 -> 如实返回 dispatch_pending
    res1 = await admit_plan_run_v2(run_id, attempt_id, bus=bus, session_factory=async_db_factory)
    assert res1["outcome"] == "dispatch_pending"
    assert res1["commands_published"] == 0
    assert res1["commands_pending"] == 1
    assert bus.js_events == []

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr is not None
        assert pr.status == PlanRunStatus.RUNNING.value
        assert pr.run_context["dispatch_state"]["status"] == "dispatch_pending"
        assert len(pr.run_context["v2_dispatch_outbox"]) == 1
        lease = (await session.execute(select(DeviceLease).where(DeviceLease.device_id == dev_id))).scalar_one()
        assert lease.status == LeaseStatus.ACTIVE.value

    # 2) 不同 attempt_id 仍受 ownership CAS 保护被拒
    wrong_res = await admit_plan_run_v2(
        run_id, "wrong-attempt", bus=bus, session_factory=async_db_factory
    )
    assert wrong_res["outcome"] == "skipped_not_owner"

    # 3) 恢复 NATS 后，以同一 attempt 重试 -> 补发完整 StageDispatchCommand 并清空 outbox
    bus.fail_js_publish = False
    res2 = await admit_plan_run_v2(run_id, attempt_id, bus=bus, session_factory=async_db_factory)
    assert res2["outcome"] == "admitted"
    assert res2["recovered_dispatch"] is True
    assert res2["commands_published"] == 1
    assert res2["commands_pending"] == 0
    assert len(bus.js_events) == 1

    env = agent_v2_pb2.Envelope()
    env.ParseFromString(bus.js_events[0][1])
    assert len(env.stage_dispatch.steps) == 1
    assert env.stage_dispatch.steps[0].action_name == "monkey_start"

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr is not None
        assert "v2_dispatch_outbox" not in pr.run_context
        assert pr.run_context["dispatch_state"]["status"] == "completed"


@pytest.mark.asyncio
async def test_sync_packages_publish_failure_still_requeues_plan_run_cleanly(async_db_factory):
    """补充风险：缺包 sync_packages 发布失败时不得卡死 PRECHECK，仍确定性回队 QUEUED 保留 enqueued_at。"""
    bus = _FakeNatsBus(fail_js_publish=True)
    run_id, attempt_id, _ = await _seed_precheck_run(async_db_factory, host_id="host-sync-fail")
    await publish_host_capabilities(
        HostCapabilitiesIn(host_id="host-sync-fail", agent_version="2.0.0", installed_packages=[]),
        bus=bus,
    )
    async with async_db_factory() as session:
        enqueued_before = (await session.get(PlanRun, run_id)).enqueued_at

    res = await admit_plan_run_v2(run_id, attempt_id, bus=bus, session_factory=async_db_factory)
    assert res["outcome"] == "requeued"
    assert res["queue_reason"] == "HOST_NOT_READY"
    assert res["blockers"][0]["sync_publish_error"]

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr is not None
        assert pr.status == PlanRunStatus.QUEUED.value
        assert pr.enqueued_at == enqueued_before
        assert pr.admission_attempt_id is None


@pytest.mark.asyncio
async def test_wall_budget_timeout_after_commit_reports_dispatch_pending_not_requeued(async_db_factory):
    """补充风险：Phase B 提交后在发布阶段触及墙钟超时，如实报告 dispatch_pending 并可经后台冲刷收敛。"""
    bus = _FakeNatsBus(js_delay_seconds=0.35)
    run_id, attempt_id, _ = await _seed_precheck_run(async_db_factory, host_id="host-post-timeout")
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-post-timeout",
            agent_version="2.0.0",
            installed_packages=[
                PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
            ],
        ),
        bus=bus,
    )

    res = await admit_plan_run_v2(
        run_id,
        attempt_id,
        bus=bus,
        session_factory=async_db_factory,
        wall_budget_seconds=0.15,
    )
    assert res["outcome"] == "dispatch_pending"
    assert res["commands_pending"] == 1

    # 取消延迟后，独立后台 sweep 可完成补发并清空 outbox
    bus.js_delay_seconds = 0.0
    sweep = await flush_pending_dispatches_v2(bus=bus, session_factory=async_db_factory)
    assert sweep["commands_published"] == 1
    assert sweep["commands_pending"] == 0
    assert len(bus.js_events) == 1


def _run_formal_abort_sync(
    plan_run_id: int,
    *,
    reason: str = "r4_r2_test_abort",
    host_id: str | None = None,
) -> None:
    """使用独立同步 PG 会话调用真实 ``abort_plan_run`` 服务并提交，复现正式中止交错。"""
    sync_url = normalize_sync_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_engine(sync_url, poolclass=NullPool)
    try:
        with Session(engine) as sync_db:
            abort_plan_run(plan_run_id, db=sync_db, reason=reason, host_id=host_id)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_r4_r2_targeted_flush_after_formal_abort_plan_run_sends_zero_and_cancels(
    async_db_factory,
):
    """R4-R2 反例 1：正式 abort_plan_run 提交后，定点 flush 绝不发送执行指令，且不写成 completed。"""
    bus = _FakeNatsBus(fail_js_publish=True)
    run_id, attempt_id, _ = await _seed_precheck_run(async_db_factory, host_id="host-r4-abort-1")
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-r4-abort-1",
            agent_version="2.0.0",
            installed_packages=[
                PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
            ],
        ),
        bus=bus,
    )

    res1 = await admit_plan_run_v2(run_id, attempt_id, bus=bus, session_factory=async_db_factory)
    assert res1["outcome"] == "dispatch_pending"

    # 调用正式中止服务：PENDING 作业转 ABORTED、PlanRun 转 FAILED
    _run_formal_abort_sync(run_id, reason="targeted_flush_abort")

    bus.fail_js_publish = False
    flush_out = await flush_pending_dispatches_v2(
        bus=bus, session_factory=async_db_factory, plan_run_id=run_id
    )
    assert flush_out["commands_published"] == 0
    assert flush_out["commands_pending"] == 0
    assert flush_out["commands_cancelled"] == 1
    assert bus.js_events == []

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        job = (await session.execute(select(JobInstance).where(JobInstance.plan_run_id == run_id))).scalar_one()
        assert pr is not None
        assert pr.status == PlanRunStatus.FAILED.value
        assert job.status == JobStatus.ABORTED.value
        assert "v2_dispatch_outbox" not in pr.run_context
        assert pr.run_context["dispatch_state"]["status"] == "cancelled"
        assert pr.run_context["abort_requested"]["reason"] == "targeted_flush_abort"


@pytest.mark.asyncio
async def test_r4_r2_scan_interleaving_abort_before_flush_sends_zero_and_cancels(
    async_db_factory, monkeypatch
):
    """R4-R2 反例 2：扫描选中 RUNNING 后、进入 flush 前正式 abort 提交，flush 必须零发送并标 cancelled。"""
    bus = _FakeNatsBus(fail_js_publish=True)
    run_id, attempt_id, _ = await _seed_precheck_run(async_db_factory, host_id="host-r4-abort-scan")
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-r4-abort-scan",
            agent_version="2.0.0",
            installed_packages=[
                PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
            ],
        ),
        bus=bus,
    )

    res1 = await admit_plan_run_v2(run_id, attempt_id, bus=bus, session_factory=async_db_factory)
    assert res1["outcome"] == "dispatch_pending"

    real_flush = admission_v2_mod._flush_dispatch_outbox_async
    aborted_once = {"done": False}

    async def _interleaved_flush(session_factory, *, bus, plan_run_id):
        if plan_run_id == run_id and not aborted_once["done"]:
            aborted_once["done"] = True
            _run_formal_abort_sync(run_id, reason="scan_interleave_abort")
        return await real_flush(session_factory, bus=bus, plan_run_id=plan_run_id)

    monkeypatch.setattr(admission_v2_mod, "_flush_dispatch_outbox_async", _interleaved_flush)

    bus.fail_js_publish = False
    sweep = await flush_pending_dispatches_v2(bus=bus, session_factory=async_db_factory)
    assert aborted_once["done"] is True
    assert sweep["runs_scanned"] == 1
    assert sweep["commands_published"] == 0
    assert sweep["commands_pending"] == 0
    assert sweep["commands_cancelled"] == 1
    assert bus.js_events == []

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr is not None
        assert pr.status == PlanRunStatus.FAILED.value
        assert "v2_dispatch_outbox" not in pr.run_context
        assert pr.run_context["dispatch_state"]["status"] == "cancelled"
        assert pr.run_context["abort_requested"]["reason"] == "scan_interleave_abort"


@pytest.mark.asyncio
async def test_r4_r2_same_attempt_retry_after_abort_and_released_lease_send_zero(async_db_factory):
    """R4-R2 补充：同 attempt 重试遇已中止 Run，或租约已释放时，均零发送并标 cancelled。"""
    # Part A：正式 abort 后以相同 attempt_id 重入 admit_plan_run_v2
    bus1 = _FakeNatsBus(fail_js_publish=True)
    run_a, att_a, _ = await _seed_precheck_run(async_db_factory, host_id="host-r4-retry-abort")
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-r4-retry-abort",
            agent_version="2.0.0",
            installed_packages=[
                PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
            ],
        ),
        bus=bus1,
    )
    res_a1 = await admit_plan_run_v2(run_a, att_a, bus=bus1, session_factory=async_db_factory)
    assert res_a1["outcome"] == "dispatch_pending"

    _run_formal_abort_sync(run_a, reason="retry_after_abort")
    bus1.fail_js_publish = False
    res_a2 = await admit_plan_run_v2(run_a, att_a, bus=bus1, session_factory=async_db_factory)
    assert res_a2["outcome"] == "cancelled"
    assert res_a2["commands_published"] == 0
    assert res_a2["commands_cancelled"] == 1
    assert bus1.js_events == []

    # Part B：PlanRun 仍 RUNNING 但租约已被释放（无匹配 ACTIVE 租约）
    bus2 = _FakeNatsBus(fail_js_publish=True)
    run_b, att_b, dev_b = await _seed_precheck_run(async_db_factory, host_id="host-r4-unleased")
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-r4-unleased",
            agent_version="2.0.0",
            installed_packages=[
                PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
            ],
        ),
        bus=bus2,
    )
    res_b1 = await admit_plan_run_v2(run_b, att_b, bus=bus2, session_factory=async_db_factory)
    assert res_b1["outcome"] == "dispatch_pending"

    async with async_db_factory() as session:
        lease = (await session.execute(select(DeviceLease).where(DeviceLease.device_id == dev_b))).scalar_one()
        lease.status = LeaseStatus.RELEASED.value
        await session.commit()

    bus2.fail_js_publish = False
    flush_b = await flush_pending_dispatches_v2(
        bus=bus2, session_factory=async_db_factory, plan_run_id=run_b
    )
    assert flush_b["commands_published"] == 0
    assert flush_b["commands_cancelled"] == 1
    assert bus2.js_events == []
    async with async_db_factory() as session:
        pr_b = await session.get(PlanRun, run_b)
        assert pr_b is not None
        assert "v2_dispatch_outbox" not in pr_b.run_context
        assert pr_b.run_context["dispatch_state"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_r4_r2_host_scoped_abort_cancels_only_aborted_host_and_flushes_healthy_host(
    async_db_factory,
):
    """R4-R2 多机 host 级中止：仅剪除被中止主机作业，未中止主机仍正常补发。"""
    now = datetime.now(timezone.utc)
    attempt_id = f"att-multi-{uuid.uuid4().hex[:8]}"
    async with async_db_factory() as session:
        for hid, ip_tail in (("host-multi-1", 101), ("host-multi-2", 102)):
            session.add(
                Host(
                    id=hid,
                    hostname=hid,
                    name=hid,
                    ip=f"198.51.100.{ip_tail}",
                    status="ONLINE",
                    last_heartbeat=now,
                    last_agent_instance_id="inst-m",
                )
            )
        script = (
            await session.execute(
                select(Script).where(Script.name == "monkey_start", Script.version == "2.0.0")
            )
        ).scalar_one_or_none()
        if script is None:
            session.add(
                Script(
                    name="monkey_start",
                    display_name="Monkey Start",
                    category="stability",
                    script_type="python",
                    version="2.0.0",
                    nfs_path="/scripts/monkey_start/v2/run.py",
                    content_sha256="b" * 64,
                    package_sha256="a" * 64,
                    is_active=True,
                )
            )
        plan = Plan(name=f"plan-multi-{uuid.uuid4().hex[:6]}", description="multi-host abort test")
        session.add(plan)
        await session.flush()

        dev1 = Device(
            serial=f"SER-M1-{uuid.uuid4().hex[:6]}",
            host_id="host-multi-1",
            model="NX3",
            platform="MTK",
            status="ONLINE",
            adb_state="device",
            adb_connected=True,
            last_seen=now,
        )
        dev2 = Device(
            serial=f"SER-M2-{uuid.uuid4().hex[:6]}",
            host_id="host-multi-2",
            model="NX3",
            platform="MTK",
            status="ONLINE",
            adb_state="device",
            adb_connected=True,
            last_seen=now,
        )
        session.add_all([dev1, dev2])
        await session.flush()

        pr = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.PRECHECK.value,
            run_type="MANUAL",
            plan_snapshot={
                "plan_name": plan.name,
                "plan": {"specialty_key": "monkey", "timeout_seconds": 1800, "patrol_interval_seconds": 60},
                "steps": [
                    {
                        "step_key": "s1",
                        "stage": "patrol",
                        "script_name": "monkey_start",
                        "script_version": "2.0.0",
                        "params": {},
                        "timeout_seconds": 300,
                    }
                ],
            },
            run_context={},
            enqueued_at=now - timedelta(seconds=10),
            precheck_started_at=now,
            admission_attempt_id=attempt_id,
        )
        session.add(pr)
        await session.flush()
        prh1 = PlanRunHost(plan_run_id=pr.id, host_id="host-multi-1", status="QUEUED")
        prh2 = PlanRunHost(plan_run_id=pr.id, host_id="host-multi-2", status="QUEUED")
        session.add_all([prh1, prh2])
        await session.flush()
        session.add_all(
            [
                PlanRunTargetDevice(
                    plan_run_id=pr.id,
                    plan_run_host_id=prh1.id,
                    device_id=dev1.id,
                    host_id_snapshot="host-multi-1",
                    sort_order=0,
                ),
                PlanRunTargetDevice(
                    plan_run_id=pr.id,
                    plan_run_host_id=prh2.id,
                    device_id=dev2.id,
                    host_id_snapshot="host-multi-2",
                    sort_order=1,
                ),
            ]
        )
        await session.commit()
        run_id = pr.id

    bus = _FakeNatsBus(fail_js_publish=True)
    for hid in ("host-multi-1", "host-multi-2"):
        await publish_host_capabilities(
            HostCapabilitiesIn(
                host_id=hid,
                agent_version="2.0.0",
                installed_packages=[
                    PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
                ],
            ),
            bus=bus,
        )

    res1 = await admit_plan_run_v2(run_id, attempt_id, bus=bus, session_factory=async_db_factory)
    assert res1["outcome"] == "dispatch_pending"
    assert res1["commands_pending"] == 2

    # 仅中止 host-multi-1，host-multi-2 仍有效
    _run_formal_abort_sync(run_id, host_id="host-multi-1", reason="host_upgrade")

    bus.fail_js_publish = False
    flush_out = await flush_pending_dispatches_v2(
        bus=bus, session_factory=async_db_factory, plan_run_id=run_id
    )
    assert flush_out["commands_published"] == 1
    assert flush_out["commands_cancelled"] == 1
    assert flush_out["commands_pending"] == 0
    assert len(bus.js_events) == 1
    assert "host-multi-2" in bus.js_events[0][0]
    assert "host-multi-1" not in bus.js_events[0][0]


@pytest.mark.asyncio
async def test_admit_plan_run_v2_missing_packages_publishes_async_sync_and_requeues(async_db_factory):
    """缺包主机绝不阻塞 SFTP：异步发 sync_packages 指令并将 PlanRun 写回 QUEUED 保留 enqueued_at。"""
    bus = _FakeNatsBus()
    run_id, attempt_id, _ = await _seed_precheck_run(async_db_factory, host_id="host-outdated")
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-outdated",
            agent_version="2.0.0",
            installed_packages=[],
        ),
        bus=bus,
    )

    async with async_db_factory() as session:
        enqueued_before = (await session.get(PlanRun, run_id)).enqueued_at

    result = await admit_plan_run_v2(
        run_id, attempt_id, bus=bus, session_factory=async_db_factory
    )
    assert result["outcome"] == "requeued"
    assert result["queue_reason"] == "HOST_NOT_READY"
    assert any("sync_packages" in subj for subj, _, _ in bus.js_events)

    async with async_db_factory() as session:
        pr = await session.get(PlanRun, run_id)
        assert pr.status == PlanRunStatus.QUEUED.value
        assert pr.enqueued_at == enqueued_before
        assert pr.admission_attempt_id is None
        assert pr.run_context["queue_blockers"][0]["reason"] == "packages_sync_pending"


@pytest.mark.asyncio
async def test_admit_plan_run_v2_retired_host_and_drift_fail_fast_and_wall_budget_requeues(async_db_factory):
    """退役主机/跨机漂移确定性 FAILED；超墙钟预算自动回队 PRECHECK_STALE 不悬挂。"""
    bus = _FakeNatsBus()

    # 1) 退役主机 -> HOST_RETIRED fatal，不发同步指令
    r_ret, att_ret, _ = await _seed_precheck_run(
        async_db_factory, host_id="host-ret", retired_host=True
    )
    out_ret = await admit_plan_run_v2(r_ret, att_ret, bus=bus, session_factory=async_db_factory)
    assert out_ret["outcome"] == "fatal"
    assert out_ret["reason"] == "HOST_RETIRED"
    assert bus.js_events == []

    # 2) 设备跨主机漂移 -> device_host_drift fatal
    r_drift, att_drift, _ = await _seed_precheck_run(
        async_db_factory, host_id="host-d1", device_host_override="host-d2"
    )
    await publish_host_capabilities(
        HostCapabilitiesIn(
            host_id="host-d1",
            installed_packages=[
                PackageDigestIn(name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64)
            ],
        ),
        bus=bus,
    )
    out_drift = await admit_plan_run_v2(
        r_drift, att_drift, bus=bus, session_factory=async_db_factory
    )
    assert out_drift["outcome"] == "fatal"
    assert out_drift["reason"] == "device_host_drift"

    # 3) 超墙钟预算 -> 自动回队 QUEUED(PRECHECK_STALE)
    slow_bus = _FakeNatsBus(kv_delay_seconds=0.3)
    r_slow, att_slow, _ = await _seed_precheck_run(async_db_factory, host_id="host-slow")
    out_slow = await admit_plan_run_v2(
        r_slow,
        att_slow,
        bus=slow_bus,
        session_factory=async_db_factory,
        wall_budget_seconds=0.05,
    )
    assert out_slow["outcome"] == "requeued"
    assert out_slow["queue_reason"] == "PRECHECK_STALE"


@pytest.mark.asyncio
async def test_evaluate_plan_run_inactive_script_is_fatal(async_db_factory):
    bus = _FakeNatsBus()
    run_id, _, _ = await _seed_precheck_run(
        async_db_factory, host_id="host-inact", script_active=False
    )
    out = await evaluate_plan_run_readiness_v2(
        run_id, bus=bus, session_factory=async_db_factory
    )
    assert out.outcome == "fatal"
    assert out.fatal_reason == "script_version_inactive_or_missing"


@pytest.mark.asyncio
async def test_50_concurrent_admissions_with_dead_hosts_p99_under_150ms_live_nats():
    """ADR-0074 §5 量化验收：50 并发含失联/缺包主机准入实连 NATS，p99 <150ms 且零挂死。"""
    live_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if not live_url:
        pytest.skip("STP_TEST_NATS_URL not set — skipping live 50-concurrent admission benchmark")

    bus = NatsBus(NatsSettings(stp_v2_nats_enabled=True, stp_v2_nats_url=live_url))
    await bus.connect(ensure_topology=True)
    try:
        prefix = f"adm-{uuid.uuid4().hex[:6]}"
        ready_hosts = [f"{prefix}-ok-{i}" for i in range(10)]
        outdated_hosts = [f"{prefix}-old-{i}" for i in range(5)]
        dead_hosts = [f"{prefix}-dead-{i}" for i in range(5)]  # 从未写入 KV，模拟断连失联

        expected = [{"name": "monkey_start", "version": "2.0.0", "sha256": "a" * 64, "kind": "script"}]

        await asyncio.gather(
            *(
                publish_host_capabilities(
                    HostCapabilitiesIn(
                        host_id=h,
                        agent_version="2.0.0",
                        installed_packages=[
                            PackageDigestIn(
                                name="monkey_start", version="2.0.0", kind="script", sha256="a" * 64
                            )
                        ],
                    ),
                    bus=bus,
                )
                for h in ready_hosts
            ),
            *(
                publish_host_capabilities(
                    HostCapabilitiesIn(host_id=h, agent_version="2.0.0", installed_packages=[]),
                    bus=bus,
                )
                for h in outdated_hosts
            ),
        )

        async def _eval_one(idx: int) -> tuple[float, str]:
            # 每 5 个中混入失联主机与缺包主机，其余全就绪
            if idx % 5 == 0:
                hosts = [ready_hosts[idx % 10], dead_hosts[(idx // 5) % 5]]
            elif idx % 5 == 1:
                hosts = [ready_hosts[idx % 10], outdated_hosts[(idx // 5) % 5]]
            else:
                hosts = [ready_hosts[idx % 10], ready_hosts[(idx + 1) % 10]]
            t0 = time.perf_counter()
            res = await evaluate_hosts_from_kv(
                plan_run_id=9000 + idx,
                host_ids=hosts,
                retired_host_ids=set(),
                expected_scripts=expected,
                required_capabilities=set(),
                bus=bus,
                publish_sync_commands=True,
            )
            return (time.perf_counter() - t0) * 1000.0, res.outcome

        outcomes = await asyncio.gather(*(_eval_one(i) for i in range(50)))
        latencies = sorted(lat for lat, _ in outcomes)
        p99_ms = latencies[int(len(latencies) * 0.99) - 1]
        assert p99_ms < 150.0, f"50-concurrent zero-RPC admission p99={p99_ms:.2f}ms >= 150ms"

        # 确认缺包主机已收到 STP_COMMANDS 异步拉包指令
        raw_sync = await bus.jetstream.get_last_msg(
            STREAM_COMMANDS,
            subject=f"stp.commands.host.{encode_kv_segment(outdated_hosts[0])}.sync_packages",
        )
        assert b"sync_packages" in raw_sync.data
    finally:
        await bus.close()


# ── #4259：admission_v2 三处 PlanRun 父行锁收口（FOR NO KEY UPDATE 不阻塞子表 FK FOR KEY SHARE） ──


class _CommitGateSessionProxy:
    """把 commit 卡在行锁已全部获取之后，确定性地留出并发子表写入窗口（无 sleep 猜测）。"""

    def __init__(self, session, locked: asyncio.Event, release: asyncio.Event):
        self._session = session
        self._locked = locked
        self._release = release

    def __getattr__(self, name):
        return getattr(self._session, name)

    async def commit(self):
        self._locked.set()
        await asyncio.wait_for(self._release.wait(), timeout=15.0)
        await self._session.commit()


def _commit_gated_session_factory(base_factory, locked: asyncio.Event, release: asyncio.Event):
    @asynccontextmanager
    async def _factory():
        async with base_factory() as session:
            yield _CommitGateSessionProxy(session, locked, release)

    return _factory


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["requeue", "fail", "commit_admission"])
async def test_admission_v2_plan_run_lock_does_not_block_child_fk_key_share(
    async_db_factory, path
):
    """三处 admission_v2 PlanRun 锁在 PG 上为 FOR NO KEY UPDATE，不阻塞子表外键 FOR KEY SHARE。

    反证机制：若任一被测路径退回裸 with_for_update()（PG FOR UPDATE），子行 INSERT 触发的外键
    检查（对被引用父行取 FOR KEY SHARE）会撞父行 FOR UPDATE 锁，在子事务自身
    lock_timeout=1500ms 处报 SQLSTATE 55P03，本用例随之失败。
    子行使用 PlanRun.parent_plan_run_id 自引用外键：只额外持有 plan.id（未被锁定）的 FK 锁，
    不碰 PlanRunHost / Host / Device 行，隔离出「PlanRun 父行锁 vs 子表外键锁」单一变量。
    """
    run_id, attempt_id, _ = await _seed_precheck_run(
        async_db_factory, host_id=f"host-lk-{path[:5]}-{uuid.uuid4().hex[:4]}"
    )
    async with async_db_factory() as session:
        plan_id = (
            await session.execute(select(PlanRun.plan_id).where(PlanRun.id == run_id))
        ).scalar_one()

    locked = asyncio.Event()
    release = asyncio.Event()
    factory = _commit_gated_session_factory(async_db_factory, locked, release)

    async def _run_holder():
        if path == "requeue":
            return await admission_v2_mod._requeue_plan_run_async(
                factory,
                plan_run_id=run_id,
                attempt_id=attempt_id,
                queue_reason="lock_probe",
                blockers=[],
            )
        if path == "fail":
            return await admission_v2_mod._fail_plan_run_async(
                factory,
                plan_run_id=run_id,
                attempt_id=attempt_id,
                reason="lock_probe",
                detail={},
            )
        outcome, _detail, _payloads = await admission_v2_mod._commit_admission_tx_async(
            factory, plan_run_id=run_id, attempt_id=attempt_id
        )
        return outcome

    holder = asyncio.create_task(_run_holder())
    holder_result = None
    try:
        await asyncio.wait_for(locked.wait(), timeout=15.0)
        try:
            async with async_db_factory() as child_session:
                await child_session.execute(text("SET LOCAL lock_timeout = '1500ms'"))
                child_session.add(
                    PlanRun(
                        plan_id=plan_id,
                        parent_plan_run_id=run_id,
                        status=PlanRunStatus.QUEUED.value,
                        run_type="MANUAL",
                        plan_snapshot={},
                        run_context={},
                    )
                )
                await asyncio.wait_for(child_session.flush(), timeout=5.0)
                await child_session.rollback()
        finally:
            release.set()
        holder_result = await asyncio.wait_for(holder, timeout=15.0)
    finally:
        # 即使子表断言先抛错，也必须先放行并回收持锁事务，避免残留锁泄漏到下一用例 TRUNCATE
        release.set()
        if not holder.done():
            try:
                await asyncio.wait_for(holder, timeout=10.0)
            except Exception:
                pass
        elif not holder.cancelled():
            holder.exception()  # 已结束时吞掉未读取异常告警；正常路径上面已 await

    if path in ("requeue", "fail"):
        assert holder_result is True
    else:
        assert holder_result == "admitted"



# ── 4C 编译固化与双路径 wire spec 兜底（#4767 v1.2 §2.4 / #4769 U2）────────────────


def test_compile_v2_steps_custom_4c_canonical_defaults():
    snapshot = {
        "workflow_version": 2,
        "plan": {"specialty_key": "ops"},
        "v2_steps": [
            {
                "step_id": "c4c-default",
                "stage": "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
                "action": "script:custom_freeze_recovery",
                "action_version": "1.0.0",
                "params": {},
            },
            {
                "step_id": "c4c-explicit",
                "stage": "loop_4c_custom",
                "sort_order": 1,
                "action": "script:custom_memleak_monitor@1.0.0",
                "params": {},
                "non_fatal": False,
                "interval_seconds": 30,
                "timeout_seconds": 600,
            },
            {
                "step_id": "c4c-bad-wire-values",
                "stage": 6,
                "sort_order": 2,
                "action": "script:custom_layer_leak_monitor",
                "action_version": "1.0.0",
                "params": {},
                "non_fatal": False,
                "interval_seconds": 0,
                "timeout_seconds": 0,
            },
        ],
    }
    canonical = compile_v2_steps(snapshot)
    assert len(canonical) == 3
    for step in canonical:
        assert step["stage"] == "WORKFLOW_STAGE_LOOP_4C_CUSTOM"
        assert step["non_fatal"] is True
        assert step["interval_seconds"] >= 10
        assert step["timeout_seconds"] >= 5
    assert canonical[0]["interval_seconds"] == 60
    assert canonical[0]["timeout_seconds"] == 120
    assert canonical[1]["interval_seconds"] == 30
    assert canonical[1]["timeout_seconds"] == 600
    assert canonical[2]["interval_seconds"] == 60
    assert canonical[2]["timeout_seconds"] == 120
    # 非 4C 步骤的可选时序字段原样保留
    non_4c = compile_v2_steps({
        "workflow_version": 2,
        "plan": {"specialty_key": "ops"},
        "v2_steps": [{
            "step_id": "pre-1",
            "stage": "WORKFLOW_STAGE_PRE_TEST",
            "action": "script:sync_device_time",
            "action_version": "1.0.1",
            "non_fatal": False,
        }],
    })[0]
    assert non_4c["non_fatal"] is False
    assert "interval_seconds" not in non_4c


def test_build_v2_wire_step_specs_custom_4c_dual_fallback_no_false_or_zero():
    canonical_steps = [
        {
            "step_id": "c4c-wire-1",
            "stage": "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
            "action_kind": "ACTION_KIND_SCRIPT",
            "action_name": "custom_freeze_recovery",
            "action_version": "1.0.0",
            "params": {},
            "non_fatal": False,
            "timeout_seconds": 0,
            "interval_seconds": 0,
            "enabled": True,
        },
        {
            "step_id": "c4c-wire-2",
            "stage": "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
            "action_kind": "ACTION_KIND_SCRIPT",
            "action_name": "custom_memleak_monitor",
            "action_version": "1.0.0",
            "params": {},
            "non_fatal": False,
            "timeout_seconds": -3,
            "interval_seconds": -1,
            "enabled": True,
        },
        {
            "step_id": "non-4c-wire",
            "stage": "WORKFLOW_STAGE_PRE_TEST",
            "action_kind": "ACTION_KIND_SCRIPT",
            "action_name": "sync_device_time",
            "action_version": "1.0.1",
            "params": {},
            "non_fatal": False,
            "timeout_seconds": 0,
            "interval_seconds": 0,
            "enabled": True,
        },
    ]
    wire = _build_v2_wire_step_specs(canonical_steps, {("custom_freeze_recovery", "1.0.0"): "a" * 64})
    assert len(wire) == 3
    for s in wire[:2]:
        assert s["stage"] == int(agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM)
        assert s["non_fatal"] is True
        assert s["timeout_seconds"] > 0
        assert s["interval_seconds"] > 0
    assert wire[0]["timeout_seconds"] == 120
    assert wire[0]["interval_seconds"] == 60
    # 非 4C 不受影响
    assert wire[2]["non_fatal"] is False
    assert wire[2]["timeout_seconds"] == 0


def test_build_wire_step_specs_custom_4c_v1_mixed_path_fallback():
    pipeline_def = {
        "init": [
            {
                "step_id": "c4c-init-v2stage",
                "action": "script:custom_freeze_recovery",
                "version": "1.0.0",
                "params": {},
                "non_fatal": False,
                "timeout_seconds": 0,
            },
            {
                "step_id": "c4c-init-raw-stage",
                "action": "script:custom_layer_leak_monitor",
                "version": "1.0.0",
                "params": {},
                "stage": "loop_4c_custom",
                "non_fatal": False,
                "timeout_seconds": 0,
                "interval_seconds": 0,
            },
            {
                "step_id": "plain-init",
                "action": "script:sync_device_time",
                "version": "1.0.1",
                "params": {},
                "non_fatal": False,
                "timeout_seconds": 0,
            },
        ],
        "patrol": {
            "interval_seconds": 0,
            "steps": [
                {
                    "step_id": "c4c-patrol-wf",
                    "action": "script:custom_memleak_monitor",
                    "version": "1.0.0",
                    "params": {},
                    "non_fatal": False,
                    "timeout_seconds": 0,
                },
            ],
        },
        "teardown": [],
    }
    plan_snapshot = {
        "steps": [
            {"step_key": "c4c-init-v2stage", "stage": "init", "v2_stage": "loop_4c_custom"},
            {"step_key": "c4c-patrol-wf", "stage": "patrol", "workflow_stage": "loop_4c_custom"},
        ]
    }
    wire = _build_wire_step_specs(pipeline_def, plan_snapshot, {})
    by_id = {s["step_id"]: s for s in wire}

    s1 = by_id["c4c-init-v2stage"]
    assert s1["stage"] == int(agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM)
    assert s1["non_fatal"] is True
    assert s1["timeout_seconds"] == 120
    assert s1["interval_seconds"] == 60

    s2 = by_id["c4c-init-raw-stage"]
    assert s2["non_fatal"] is True
    assert s2["timeout_seconds"] > 0
    assert s2["interval_seconds"] > 0

    s3 = by_id["c4c-patrol-wf"]
    assert s3["stage"] == int(agent_v2_pb2.WORKFLOW_STAGE_LOOP_4C_CUSTOM)
    assert s3["non_fatal"] is True
    assert s3["timeout_seconds"] == 120
    assert s3["interval_seconds"] == 60

    plain = by_id["plain-init"]
    assert plain["non_fatal"] is False
    assert plain["timeout_seconds"] == 0
