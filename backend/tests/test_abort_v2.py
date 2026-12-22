"""V2-S4 U2 纯异步分级 force 中止与并发交错测试（#4576 / #4573）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.api.routes.abort_v2 import router as abort_v2_router
from backend.api.routes.auth import get_current_active_user_async
from backend.core.database import get_async_db, normalize_async_database_url
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import reset_v2_infra_settings_cache
from backend.models.audit import AuditLog
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.abort_v2 import abort_command_subject, abort_plan_run_v2
import backend.services.abort_v2 as abort_v2_mod
from backend.services.admission_v2 import _flush_dispatch_outbox_async
from backend.services.log_funnel_v2 import ingest_job_completion, ingest_launch_receipt
from backend.services.telemetry_kv import encode_kv_segment


class _FakeNatsBus:
    def __init__(self, *, fail_publish: bool = False) -> None:
        self.is_connected = True
        self.fail_publish = fail_publish
        self.js_events: list[tuple[str, bytes, str | None]] = []

    async def publish_jetstream(
        self, subject: str, payload: bytes, *, msg_id: str | None = None, **kwargs
    ) -> object:
        _ = kwargs
        if self.fail_publish:
            raise RuntimeError("simulated JetStream publish failure")
        self.js_events.append((subject, payload, msg_id))
        return object()


@pytest.fixture(autouse=True)
def _reset_v2_settings():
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


async def _seed_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    status: str = PlanRunStatus.RUNNING.value,
    engine: str | None = "v2",
    job_specs: list[dict] | None = None,
) -> dict:
    """Seed Host/Device/Plan/PlanRun/Jobs/(Leases)/(StreamState)/outbox. 返回 ids。"""
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:8]
    host_id = f"host-{suffix}"
    specs = job_specs if job_specs is not None else [{"status": JobStatus.PENDING.value}]
    async with factory() as session:
        session.add(
            Host(
                id=host_id,
                hostname=host_id,
                name=host_id,
                status="ONLINE",
                last_heartbeat=now,
                last_agent_instance_id="inst-1",
            )
        )
        await session.flush()
        plan = Plan(name=f"plan-{suffix}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()

        run_ctx: dict = {}
        if engine is not None:
            run_ctx["execution_engine"] = engine
        run = PlanRun(
            plan_id=int(plan.id),
            status=status,
            run_type="MANUAL",
            chain_role="root",
            chain_index=0,
            root_plan_run_id=None,
            plan_snapshot={"plan": {"name": "v2-abort"}, "steps": []},
            run_context=run_ctx,
            started_at=now,
            total_job_count=len(specs),
        )
        session.add(run)
        await session.flush()
        run.root_plan_run_id = int(run.id)

        job_ids: list[int] = []
        device_ids: list[int] = []
        serials: list[str] = []
        lease_ids: list[int | None] = []
        outbox_items: list[dict] = []
        for idx, spec in enumerate(specs):
            serial = f"SN-{suffix}-{idx}"
            gen = int(spec.get("lease_generation", 1))
            device = Device(
                serial=serial,
                host_id=host_id,
                model="NX3",
                platform=spec.get("platform", "MTK"),
                status="BUSY" if spec.get("active_lease", False) else "ONLINE",
                adb_connected=True,
                adb_state="device",
                lease_generation=gen,
                last_seen=now,
            )
            session.add(device)
            await session.flush()
            job = JobInstance(
                plan_run_id=int(run.id),
                plan_id=int(plan.id),
                device_id=int(device.id),
                host_id=host_id,
                status=spec.get("status", JobStatus.PENDING.value),
                pipeline_def={"lifecycle": {"init": [], "patrol": [], "teardown": []}},
            )
            session.add(job)
            await session.flush()

            lease_id: int | None = None
            if spec.get("active_lease", False):
                lease = DeviceLease(
                    device_id=int(device.id),
                    job_id=int(job.id),
                    host_id=host_id,
                    lease_type=LeaseType.JOB.value,
                    status=LeaseStatus.ACTIVE.value,
                    fencing_token=f"{device.id}:{gen}:tok{idx}",
                    lease_generation=gen,
                    agent_instance_id="inst-1",
                    acquired_at=now,
                    renewed_at=now,
                    expires_at=now + timedelta(seconds=300),
                )
                session.add(lease)
                await session.flush()
                lease_id = int(lease.id)

            if spec.get("with_stream", True):
                state = V2JobStreamState(
                    job_id=int(job.id),
                    plan_run_id=int(run.id),
                    root_plan_run_id=int(run.id),
                    host_id=host_id,
                    device_serial=serial,
                    platform=spec.get("platform", "MTK"),
                    execution_epoch=int(spec.get("execution_epoch", 1)),
                    lease_fencing_token=int(spec.get("stream_fencing_token", gen)),
                    terminal_status=spec.get("stream_terminal_status"),
                )
                session.add(state)

            if spec.get("in_outbox", False):
                outbox_items.append(
                    {
                        "command_id": f"dispatch-{job.id}-e1",
                        "plan_run_id": int(run.id),
                        "root_plan_run_id": int(run.id),
                        "job_id": int(job.id),
                        "host_id": host_id,
                        "device_serial": serial,
                        "execution_epoch": 1,
                        "lease_fencing_token": gen,
                        "specialty_key": "stability",
                        "effective_duration_seconds": 60,
                        "steps": [],
                    }
                )
            job_ids.append(int(job.id))
            device_ids.append(int(device.id))
            serials.append(serial)
            lease_ids.append(lease_id)

        if outbox_items:
            run_ctx["v2_dispatch_outbox"] = outbox_items
            run_ctx["dispatch_state"] = {"status": "publishing"}
            run.run_context = dict(run_ctx)
            flag_modified(run, "run_context")

        await session.commit()
        return {
            "plan_id": int(plan.id),
            "run_id": int(run.id),
            "host_id": host_id,
            "job_ids": job_ids,
            "device_ids": device_ids,
            "serials": serials,
            "lease_ids": lease_ids,
        }


def _build_app(factory: async_sessionmaker[AsyncSession]) -> FastAPI:
    app = FastAPI()
    app.include_router(abort_v2_router)

    async def _override_async_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_db] = _override_async_db
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(
        id=None, username="qa_operator", role="user", is_active=True
    )
    return app


async def _post_abort(app: FastAPI, run_id: int, body: dict) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(f"/api/v2/plan-runs/{run_id}/abort", json=body)


# ── 参数校验 / 引擎判定 ──────────────────────────────────────────────────────


async def test_abort_v2_route_validation_422_and_engine_409(async_db_factory):
    app = _build_app(async_db_factory)
    v2_seed = await _seed_run(async_db_factory, engine="v2", job_specs=[])
    run_id = v2_seed["run_id"]

    for body in (
        {"force": False, "skip_disarm": True},
        {"force": False, "disarm_timeout_seconds": 31},
        {"force": False, "disarm_timeout_seconds": 4},
    ):
        resp = await _post_abort(app, run_id, body)
        assert resp.status_code == 422, (body, resp.text)

    v1_seed = await _seed_run(async_db_factory, engine="v1", job_specs=[])
    resp_v1 = await _post_abort(app, v1_seed["run_id"], {})
    assert resp_v1.status_code == 409
    assert resp_v1.json()["detail"]["code"] == "V2_ABORT_USE_V1_ENDPOINT"

    queued_seed = await _seed_run(
        async_db_factory,
        status=PlanRunStatus.QUEUED.value,
        engine="v2",
        job_specs=[],
    )
    resp_queued = await _post_abort(app, queued_seed["run_id"], {})
    assert resp_queued.status_code == 409

    precheck_seed = await _seed_run(
        async_db_factory,
        status=PlanRunStatus.PRECHECK.value,
        engine="v2",
        job_specs=[],
    )
    resp_precheck = await _post_abort(app, precheck_seed["run_id"], {})
    assert resp_precheck.status_code == 409

    resp_missing = await _post_abort(app, 9_999_999, {})
    assert resp_missing.status_code == 404


# ── 未发布 outbox 子集 ───────────────────────────────────────────────────────


async def test_abort_v2_route_happy_path_wires_operator_and_reports_delivery(
    async_db_factory, monkeypatch
):
    seed = await _seed_run(
        async_db_factory,
        job_specs=[
            {
                "status": JobStatus.RUNNING.value,
                "active_lease": True,
                "lease_generation": 1,
                "execution_epoch": 1,
                "stream_fencing_token": 1,
            }
        ],
    )
    monkeypatch.setenv("STP_V2_NATS_ENABLED", "0")
    reset_v2_infra_settings_cache()
    app = _build_app(async_db_factory)
    resp = await _post_abort(
        app,
        seed["run_id"],
        {"force": True, "disarm_timeout_seconds": 15, "reason": "route_stop"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()["data"]
    assert body["plan_run_id"] == seed["run_id"]
    assert body["execution_engine"] == "v2"
    assert body["abort_requested_jobs"] == seed["job_ids"]
    assert body["delivery_status"] == "failed"
    assert body["commands_failed"] == 1
    assert "V2_NATS_UNAVAILABLE" in (body["delivery_error"] or "")

    async with async_db_factory() as session:
        run = await session.get(PlanRun, seed["run_id"])
        abort_ctx = (run.run_context or {}).get("abort_requested") or {}
        assert abort_ctx.get("operator") == "qa_operator"
        assert abort_ctx.get("reason") == "route_stop"
        assert abort_ctx.get("disarm_timeout_seconds") == 15
        job = await session.get(JobInstance, seed["job_ids"][0])
        assert job.status == JobStatus.RUNNING.value
        lease = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.job_id == job.id)
            )
        ).scalar_one()
        assert lease.status == LeaseStatus.ACTIVE.value


async def test_abort_unpublished_outbox_jobs_closes_state_and_releases_lease(async_db_factory):
    seed = await _seed_run(
        async_db_factory,
        job_specs=[
            {
                "status": JobStatus.PENDING.value,
                "in_outbox": True,
                "active_lease": True,
                "lease_generation": 4,
                "execution_epoch": 1,
                "stream_fencing_token": 4,
            }
        ],
    )
    bus = _FakeNatsBus()
    async with async_db_factory() as session:
        result = await abort_plan_run_v2(
            session,
            plan_run_id=seed["run_id"],
            reason="operator_cancel",
            operator="alice",
            bus=bus,
        )

    assert result.aborted_jobs == seed["job_ids"]
    assert result.abort_requested_jobs == []
    assert result.commands_published == 0
    assert result.command_results == []
    assert result.delivery_status == "not_required"
    assert bus.js_events == []

    async with async_db_factory() as session:
        job = await session.get(JobInstance, seed["job_ids"][0])
        assert job is not None
        assert job.status == JobStatus.ABORTED.value
        assert job.ended_at is not None
        assert job.status_reason == "operator_cancel"

        lease = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.job_id == job.id)
            )
        ).scalar_one()
        assert lease.status == LeaseStatus.RELEASED.value
        assert lease.released_at is not None

        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job.id)
            )
        ).scalar_one()
        assert state.terminal_status == JobStatus.ABORTED.value
        assert state.log_stream_final_seq == 0
        assert state.log_occurrence_count == 0
        assert state.log_stream_complete is True
        assert state.collector_health_status == "OK"
        assert state.collector_health_detail == "cancelled_before_dispatch"

        run = await session.get(PlanRun, seed["run_id"])
        assert "v2_dispatch_outbox" not in (run.run_context or {})
        assert (run.run_context.get("dispatch_state") or {}).get("status") == "cancelled"
        abort_ctx = (run.run_context or {}).get("abort_requested") or {}
        assert abort_ctx.get("at")
        assert abort_ctx.get("reason") == "operator_cancel"
        assert abort_ctx.get("operator") == "alice"

        assert run.status == PlanRunStatus.FAILED.value
        assert int(run.aborted_job_count or 0) == 1

        audit = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == "v2_abort_plan_run",
                    AuditLog.resource_id == str(seed["run_id"]),
                )
            )
        ).scalar_one_or_none()
        assert audit is not None
        assert audit.details.get("aborted_jobs") == seed["job_ids"]

        active_leases = (
            await session.execute(
                select(func.count()).select_from(DeviceLease).where(
                    DeviceLease.device_id == seed["device_ids"][0],
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).scalar_one()
        assert active_leases == 0


# ── 已派发 PENDING / RUNNING 子集 ─────────────────────────────────────────────


async def test_abort_dispatched_pending_and_running_sends_fenced_command_without_tearing_lease(
    async_db_factory,
):
    seed = await _seed_run(
        async_db_factory,
        job_specs=[
            {
                "status": JobStatus.PENDING.value,
                "in_outbox": False,
                "active_lease": True,
                "lease_generation": 3,
                "execution_epoch": 1,
                "stream_fencing_token": 3,
            },
            {
                "status": JobStatus.RUNNING.value,
                "in_outbox": False,
                "active_lease": True,
                "lease_generation": 2,
                "execution_epoch": 1,
                "stream_fencing_token": 2,
            },
            {
                "status": JobStatus.PENDING.value,
                "in_outbox": False,
                "active_lease": False,
                "execution_epoch": 1,
                "stream_fencing_token": 0,
            },
            {
                "status": JobStatus.COMPLETED.value,
                "in_outbox": False,
                "active_lease": False,
                "execution_epoch": 1,
                "stream_fencing_token": 1,
                "stream_terminal_status": JobStatus.COMPLETED.value,
            },
            {
                "status": JobStatus.PENDING.value,
                "in_outbox": False,
                "active_lease": False,
                "execution_epoch": 1,
                "stream_fencing_token": 9,
            },
        ],
    )
    bus = _FakeNatsBus()
    async with async_db_factory() as session:
        result = await abort_plan_run_v2(
            session,
            plan_run_id=seed["run_id"],
            force=True,
            skip_disarm=True,
            disarm_timeout_seconds=12,
            reason="force_stop",
            operator="operator-1",
            bus=bus,
        )

    assert result.aborted_jobs == []
    assert set(result.abort_requested_jobs) == {seed["job_ids"][0], seed["job_ids"][1], seed["job_ids"][2], seed["job_ids"][4]}
    assert result.commands_published == 2
    assert result.commands_failed == 0
    assert result.delivery_status == "ok"
    skipped_reasons = {item.job_id: item.reason for item in result.skipped_jobs}
    assert skipped_reasons[seed["job_ids"][2]] == "zero_fencing_token"
    assert skipped_reasons[seed["job_ids"][3]] == "already_terminal"
    assert skipped_reasons[seed["job_ids"][4]] == "no_active_lease"
    assert len(bus.js_events) == 2
    sent_jobs: set[int] = set()
    for subject, payload, msg_id in bus.js_events:
        assert subject.startswith("stp.commands.host.")
        assert subject.endswith(".abort")
        assert msg_id
        env = agent_v2_pb2.Envelope()
        env.ParseFromString(payload)
        assert env.schema_version == 2
        cmd = env.abort_command
        assert cmd.job_id in seed["job_ids"][:2]
        assert cmd.plan_run_id == seed["run_id"]
        assert cmd.execution_epoch == 1
        assert cmd.lease_fencing_token in (2, 3)
        assert cmd.lease_fencing_token > 0
        assert cmd.force is True
        assert cmd.skip_disarm is True
        assert cmd.disarm_timeout_seconds == 12
        assert cmd.operator == "operator-1"
        assert cmd.reason == "force_stop"
        assert cmd.issued_at_unix_ms > 0
        assert cmd.command_id
        sent_jobs.add(int(cmd.job_id))
    assert sent_jobs == set(seed["job_ids"][:2])

    async with async_db_factory() as session:
        jobs = {
            int(j.id): j
            for j in (
                await session.execute(
                    select(JobInstance).where(JobInstance.id.in_(seed["job_ids"]))
                )
            ).scalars().all()
        }
        assert jobs[seed["job_ids"][0]].status == JobStatus.PENDING.value
        assert jobs[seed["job_ids"][1]].status == JobStatus.RUNNING.value
        assert jobs[seed["job_ids"][2]].status == JobStatus.PENDING.value
        assert jobs[seed["job_ids"][3]].status == JobStatus.COMPLETED.value
        assert jobs[seed["job_ids"][4]].status == JobStatus.PENDING.value

        leases = {
            int(ls.job_id): ls
            for ls in (
                await session.execute(
                    select(DeviceLease).where(DeviceLease.job_id.in_(seed["job_ids"][:2]))
                )
            ).scalars().all()
        }
        assert leases[seed["job_ids"][0]].status == LeaseStatus.ACTIVE.value
        assert leases[seed["job_ids"][1]].status == LeaseStatus.ACTIVE.value

        states = {
            int(st.job_id): st
            for st in (
                await session.execute(
                    select(V2JobStreamState).where(V2JobStreamState.job_id.in_(seed["job_ids"][:2]))
                )
            ).scalars().all()
        }
        assert states[seed["job_ids"][0]].terminal_status is None
        assert states[seed["job_ids"][1]].terminal_status is None

        run = await session.get(PlanRun, seed["run_id"])
        abort_ctx = (run.run_context or {}).get("abort_requested") or {}
        assert abort_ctx.get("at")
        assert abort_ctx.get("reason") == "force_stop"
        assert abort_ctx.get("force") is True
        assert abort_ctx.get("skip_disarm") is True
        assert abort_ctx.get("disarm_timeout_seconds") == 12
        assert abort_ctx.get("operator") == "operator-1"
        assert set(abort_ctx.get("requested_job_ids") or []) == {
            seed["job_ids"][0],
            seed["job_ids"][1],
            seed["job_ids"][2],
            seed["job_ids"][4],
        }


async def test_abort_reports_nats_unavailable_and_publish_failure_explicitly(
    async_db_factory, monkeypatch
):
    seed = await _seed_run(
        async_db_factory,
        job_specs=[
            {
                "status": JobStatus.RUNNING.value,
                "active_lease": True,
                "lease_generation": 5,
                "execution_epoch": 1,
                "stream_fencing_token": 5,
            }
        ],
    )
    monkeypatch.setenv("STP_V2_NATS_ENABLED", "0")
    reset_v2_infra_settings_cache()
    async with async_db_factory() as session:
        unavailable = await abort_plan_run_v2(
            session, plan_run_id=seed["run_id"], bus=None, reason="nats_down",
        )
    assert unavailable.delivery_status == "failed"
    assert unavailable.commands_failed == 1
    assert unavailable.commands_published == 0
    assert unavailable.delivery_error and "V2_NATS_UNAVAILABLE" in unavailable.delivery_error
    assert unavailable.command_results[0].published is False
    assert unavailable.command_results[0].error

    failing_bus = _FakeNatsBus(fail_publish=True)
    async with async_db_factory() as session:
        failed = await abort_plan_run_v2(
            session, plan_run_id=seed["run_id"], bus=failing_bus, reason="publish_fail",
        )
    assert failed.delivery_status == "failed"
    assert failed.commands_failed == 1
    assert failed.delivery_error
    assert failed.command_results[0].published is False
    assert "simulated JetStream publish failure" in (failed.command_results[0].error or "")


# ── 可回放并发交错测试 ────────────────────────────────────────────────────────


async def test_interleave_abort_x_outbox_flush_zero_dispatch_and_zero_lease_leak(
    async_db_factory, monkeypatch
):
    """① 中止 × outbox 冲刷：abort 持锁后 flush 排队，释放后零派发、零泄漏租约。"""
    seed = await _seed_run(
        async_db_factory,
        job_specs=[
            {
                "status": JobStatus.PENDING.value,
                "in_outbox": True,
                "active_lease": True,
                "lease_generation": 6,
                "execution_epoch": 1,
                "stream_fencing_token": 6,
            }
        ],
    )
    bus = _FakeNatsBus()
    entered = asyncio.Event()
    release = asyncio.Event()
    real_on_job_terminal = abort_v2_mod.on_job_terminal

    async def _gated_on_job_terminal(job, db):
        entered.set()
        await release.wait()
        return await real_on_job_terminal(job, db)

    monkeypatch.setattr(abort_v2_mod, "on_job_terminal", _gated_on_job_terminal)

    async def _abort_once():
        async with async_db_factory() as session:
            return await abort_plan_run_v2(
                session, plan_run_id=seed["run_id"], bus=bus, reason="interleave_outbox",
            )

    abort_task = asyncio.create_task(_abort_once())
    await asyncio.wait_for(entered.wait(), timeout=5)
    flush_task = asyncio.create_task(
        _flush_dispatch_outbox_async(
            async_db_factory, bus=bus, plan_run_id=seed["run_id"],
        )
    )
    await asyncio.sleep(0.05)
    assert not flush_task.done()
    release.set()
    abort_result, flush_result = await asyncio.gather(abort_task, flush_task)

    assert abort_result.aborted_jobs == seed["job_ids"]
    assert flush_result.published == 0
    assert flush_result.remaining == 0
    assert bus.js_events == []

    async with async_db_factory() as session:
        job = await session.get(JobInstance, seed["job_ids"][0])
        assert job.status == JobStatus.ABORTED.value
        active_leases = (
            await session.execute(
                select(func.count()).select_from(DeviceLease).where(
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                    DeviceLease.device_id == seed["device_ids"][0],
                )
            )
        ).scalar_one()
        assert active_leases == 0
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job.id)
            )
        ).scalar_one()
        assert state.terminal_status == JobStatus.ABORTED.value
        assert state.log_stream_complete is True
        assert state.collector_health_detail == "cancelled_before_dispatch"


async def test_interleave_abort_x_launch_receipt_keeps_state_and_emits_fenced_command(
    async_db_factory, monkeypatch
):
    """③a 中止 × LaunchReceipt：并发交错下不撕裂终态/租约，AbortCommand 携带非零围栏。"""
    seed = await _seed_run(
        async_db_factory,
        job_specs=[
            {
                "status": JobStatus.PENDING.value,
                "active_lease": True,
                "lease_generation": 7,
                "execution_epoch": 1,
                "stream_fencing_token": 7,
            }
        ],
    )
    bus = _FakeNatsBus()
    entered = asyncio.Event()
    release = asyncio.Event()
    real_record_audit = abort_v2_mod.record_audit_async

    async def _gated_record_audit(*args, **kwargs):
        entered.set()
        await release.wait()
        return await real_record_audit(*args, **kwargs)

    monkeypatch.setattr(abort_v2_mod, "record_audit_async", _gated_record_audit)

    async def _abort_once():
        async with async_db_factory() as session:
            return await abort_plan_run_v2(
                session,
                plan_run_id=seed["run_id"],
                bus=bus,
                reason="interleave_launch",
                operator="op",
            )

    abort_task = asyncio.create_task(_abort_once())
    await asyncio.wait_for(entered.wait(), timeout=5)
    receipt = agent_v2_pb2.LaunchReceipt(
        job_id=seed["job_ids"][0],
        device_serial=seed["serials"][0],
        execution_epoch=1,
        lease_fencing_token=7,
        specialty_key="stability",
        active_pid=4321,
        verified=True,
        segment_id="seg-1",
        launched_at_unix_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
    )
    launch_task = asyncio.create_task(
        ingest_launch_receipt(receipt, session_factory=async_db_factory)
    )
    await asyncio.sleep(0.05)
    assert not launch_task.done()
    release.set()
    abort_result, launch_result = await asyncio.gather(abort_task, launch_task)

    assert launch_result.accepted is True
    assert abort_result.commands_published == 1
    assert bus.js_events
    env = agent_v2_pb2.Envelope()
    env.ParseFromString(bus.js_events[0][1])
    assert env.abort_command.execution_epoch == 1
    assert env.abort_command.lease_fencing_token == 7

    async with async_db_factory() as session:
        job = await session.get(JobInstance, seed["job_ids"][0])
        assert job.status == JobStatus.RUNNING.value
        lease = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.job_id == job.id)
            )
        ).scalar_one()
        assert lease.status == LeaseStatus.ACTIVE.value
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job.id)
            )
        ).scalar_one()
        assert state.has_launch_receipt is True
        assert state.terminal_status is None
        run = await session.get(PlanRun, seed["run_id"])
        assert ((run.run_context or {}).get("abort_requested") or {}).get("at")


async def test_interleave_abort_x_completion_report_preserves_single_terminal_boundary(
    async_db_factory, monkeypatch
):
    """③b 中止 × JobCompletionReport：终态边界唯一、租约释放、无撕裂。"""
    seed = await _seed_run(
        async_db_factory,
        job_specs=[
            {
                "status": JobStatus.RUNNING.value,
                "active_lease": True,
                "lease_generation": 8,
                "execution_epoch": 1,
                "stream_fencing_token": 8,
            }
        ],
    )
    bus = _FakeNatsBus()
    entered = asyncio.Event()
    release = asyncio.Event()
    real_record_audit = abort_v2_mod.record_audit_async

    async def _gated_record_audit(*args, **kwargs):
        entered.set()
        await release.wait()
        return await real_record_audit(*args, **kwargs)

    monkeypatch.setattr(abort_v2_mod, "record_audit_async", _gated_record_audit)

    async def _abort_once():
        async with async_db_factory() as session:
            return await abort_plan_run_v2(
                session,
                plan_run_id=seed["run_id"],
                bus=bus,
                reason="interleave_complete",
            )

    abort_task = asyncio.create_task(_abort_once())
    await asyncio.wait_for(entered.wait(), timeout=5)
    report = agent_v2_pb2.JobCompletionReport(
        completion_id=f"cid-{uuid.uuid4().hex[:8]}",
        plan_run_id=seed["run_id"],
        root_plan_run_id=seed["run_id"],
        job_id=seed["job_ids"][0],
        host_id=seed["host_id"],
        device_serial=seed["serials"][0],
        execution_epoch=1,
        lease_fencing_token=8,
        terminal_status=agent_v2_pb2.JOB_TERMINAL_ABORTED,
        terminal_payload_digest="a" * 64,
        termination_reason="operator_abort",
        log_stream_final_seq=3,
        log_occurrence_count=2,
        log_stream_complete=True,
        has_launch_receipt=True,
        completed_at_unix_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
    )
    completion_task = asyncio.create_task(
        ingest_job_completion(report, session_factory=async_db_factory, bus=bus)
    )
    await asyncio.sleep(0.05)
    assert not completion_task.done()
    release.set()
    abort_result, completion_result = await asyncio.gather(abort_task, completion_task)

    assert completion_result.ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    assert completion_result.lease_disposition == "released"
    assert abort_result.commands_published == 1
    abort_env = agent_v2_pb2.Envelope()
    abort_payload = next(
        payload for subject, payload, _ in bus.js_events if subject.endswith(".abort")
    )
    abort_env.ParseFromString(abort_payload)
    assert abort_env.abort_command.lease_fencing_token == 8

    async with async_db_factory() as session:
        job = await session.get(JobInstance, seed["job_ids"][0])
        assert job.status == JobStatus.ABORTED.value
        lease = (
            await session.execute(
                select(DeviceLease).where(DeviceLease.job_id == job.id)
            )
        ).scalar_one()
        assert lease.status == LeaseStatus.RELEASED.value
        state = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job.id)
            )
        ).scalar_one()
        assert state.terminal_status == JobStatus.ABORTED.value
        assert state.log_stream_final_seq == 3
        assert state.log_occurrence_count == 2
        assert state.log_stream_complete is True
        run = await session.get(PlanRun, seed["run_id"])
        assert ((run.run_context or {}).get("abort_requested") or {}).get("at")


async def test_abort_repeat_is_monotonic_and_never_downgrades(async_db_factory):
    seed = await _seed_run(
        async_db_factory,
        job_specs=[
            {
                "status": JobStatus.RUNNING.value,
                "active_lease": True,
                "lease_generation": 4,
                "execution_epoch": 1,
                "stream_fencing_token": 4,
            }
        ],
    )
    bus = _FakeNatsBus()
    async with async_db_factory() as session:
        first = await abort_plan_run_v2(
            session,
            plan_run_id=seed["run_id"],
            force=True,
            skip_disarm=True,
            disarm_timeout_seconds=10,
            reason="escalate",
            operator="op-1",
            bus=bus,
        )
    assert first.commands_published == 1
    async with async_db_factory() as session:
        first_run = await session.get(PlanRun, seed["run_id"])
        first_ctx = (first_run.run_context or {}).get("abort_requested") or {}
        assert first_ctx.get("at")

    async with async_db_factory() as session:
        second = await abort_plan_run_v2(
            session,
            plan_run_id=seed["run_id"],
            force=False,
            skip_disarm=False,
            disarm_timeout_seconds=30,
            reason="repeat-weaker",
            operator="op-2",
            bus=bus,
        )
    assert second.commands_published == 1

    async with async_db_factory() as session:
        run = await session.get(PlanRun, seed["run_id"])
        ctx = (run.run_context or {}).get("abort_requested") or {}
        assert ctx.get("at") == first_ctx.get("at")
        assert ctx.get("force") is True
        assert ctx.get("skip_disarm") is True
        assert ctx.get("disarm_timeout_seconds") == 10
        assert ctx.get("reason") == "repeat-weaker"
        assert ctx.get("operator") == "op-2"
        assert ctx.get("requested_job_ids") == seed["job_ids"]


def test_abort_command_subject_uses_encoded_host_id():
    host_id = "host/lab:1"
    assert abort_command_subject(host_id) == (
        f"stp.commands.host.{encode_kv_segment(host_id)}.abort"
    )
