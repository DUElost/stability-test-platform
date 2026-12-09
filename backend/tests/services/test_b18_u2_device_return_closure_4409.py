"""B18 U2 (#4406 / #4409): control-plane closure, return_state consistency, cancel scope, #3837 & stalled metrics."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text

from backend.agent.contracts.device_return import (
    DISCHARGE_CAPABILITY_AUTO_DISCHARGE,
    DISCHARGE_CAPABILITY_DISARM_ONLY_UNVERIFIED,
    DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY,
    FLASH_INTEGRITY_FAMILY,
    OBLIGATION_FAMILIES,
)
from backend.core import task_queue
from backend.models.audit import AuditLog
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import HostStatus, JobStatus, LeaseStatus, LeaseType
from backend.models.finishing_guard_admission import ADMISSION_ROW_ID, FinishingGuardAdmission
from backend.models.host import Device, Host
from backend.models.job import JobInstance, StepTrace
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services import agent_completion, device_return as dr
from backend.services.finishing_guard import (
    CancelPreRegistrationIn,
    PreRegisterIn,
    cancel_pre_registration_sync,
    pre_register_atomic_commit_sync,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
IS_PG = TEST_DATABASE_URL.startswith("postgresql")
pytestmark = pytest.mark.skipif(not IS_PG, reason="B18 U2 closure tests require PostgreSQL")

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_open_source_index(db) -> None:
    db.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_device_return_debt_open_source
            ON device_return_debt (
                device_id, family, source_kind, (COALESCE(source_job_id, 0))
            )
            WHERE state = 'open'
            """
        )
    )
    db.commit()


def _seed_host_device_plan(
    db,
    *,
    platform: str = "UNISOC",
    model: str = "Z2581",
) -> tuple[Host, Device, Plan]:
    _ensure_open_source_index(db)
    now = _utc_now()
    suffix = uuid4().hex[:8]
    host = Host(
        id=f"b18u2-{suffix}",
        hostname=f"b18u2-{suffix}",
        status=HostStatus.ONLINE.value,
        last_heartbeat=now,
        boot_id=f"boot-{suffix}",
        last_agent_instance_id=f"agent-b18u2-{suffix}",
        created_at=now,
    )
    device = Device(
        serial=f"B18U2-{suffix}",
        host_id=host.id,
        platform=platform,
        model=model,
        status="ONLINE",
        tags=[],
        created_at=now,
        last_seen=now,
        lease_generation=1,
    )
    plan = Plan(name=f"b18u2-{suffix}", description="b18u2", created_by="test")
    db.add_all([host, device, plan])
    db.flush()
    return host, device, plan


def _seed_job_and_lease(
    db,
    *,
    host: Host,
    device: Device,
    plan: Plan,
    pipeline_def: dict | None = None,
    status: str = JobStatus.RUNNING.value,
    status_reason: str | None = None,
    disarm_results: dict | None = None,
    run_context: dict | None = None,
    finishing_guard: dict | None = None,
    negotiated_capabilities: dict | None = None,
    with_lease: bool = True,
    ended_at: datetime | None = None,
    lease_expires_at: datetime | None = None,
) -> tuple[PlanRun, JobInstance, DeviceLease | None]:
    now = _utc_now()
    run = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        plan_snapshot={
            "name": plan.name,
            "steps": [{"step_key": "flash", "action": "script:flash_unisoc", "timeout_seconds": 600}],
        },
        run_context=run_context,
        run_type="MANUAL",
        triggered_by="test",
    )
    db.add(run)
    db.flush()
    resolved_ended_at = (
        ended_at
        if ended_at is not None
        else (now if status in ("COMPLETED", "FAILED", "ABORTED") else None)
    )
    job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=device.id,
        host_id=host.id,
        status=status,
        status_reason=status_reason,
        pipeline_def=pipeline_def or {"lifecycle": {"init": [], "teardown": []}},
        started_at=now - timedelta(minutes=5),
        ended_at=resolved_ended_at,
        disarm_results=disarm_results,
        finishing_guard=finishing_guard,
        negotiated_capabilities=negotiated_capabilities,
    )
    db.add(job)
    db.flush()
    lease = None
    if with_lease:
        gen = int(device.lease_generation or 1)
        lease = DeviceLease(
            device_id=device.id,
            job_id=job.id,
            host_id=host.id,
            lease_type=LeaseType.JOB.value,
            status=LeaseStatus.ACTIVE.value,
            fencing_token=f"{device.id}:{gen}",
            lease_generation=gen,
            agent_instance_id=f"agent-{host.id}",
            acquired_at=now,
            renewed_at=now,
            expires_at=lease_expires_at if lease_expires_at is not None else now + timedelta(hours=1),
        )
        db.add(lease)
        db.flush()
    return run, job, lease


# ── 1. 全族参数化闭环与 D6.5 422 门禁 ────────────────────────────────────────


@pytest.mark.parametrize("family", sorted(OBLIGATION_FAMILIES))
def test_all_obligation_families_override_closure_and_return_state_consistency(
    client, db_session, admin_headers, family: str
):
    """#4406 §4.2 U2 #1: 全部 7 个注册族的欠账 → 聚合态 → 放行闭环与 D6.5 门禁。"""
    host, device, plan = _seed_host_device_plan(db_session)
    _run, job, _lease = _seed_job_and_lease(db_session, host=host, device=device, plan=plan)

    dr._upsert_open_debt_sync(
        db_session,
        device_id=device.id,
        family=family,
        source_kind="job",
        source_job_id=job.id,
        source_fencing_token=f"{device.id}:1",
        cause="atomic_pre_register" if family == FLASH_INTEGRITY_FAMILY else "incomplete",
        evidence={"test": True},
        now=_utc_now(),
    )
    # 模拟真实终态释放或直接核对欠账转换：建 MAINTENANCE 欠账租约并重算 return_state
    lease = (
        db_session.query(DeviceLease)
        .filter_by(device_id=device.id, status=LeaseStatus.ACTIVE.value)
        .one()
    )
    dr._convert_active_job_to_debt_lease_sync(db_session, device, lease, now=_utc_now())
    dr._recompute_return_state_from_open_debts(
        device, dr._open_debts_sync(db_session, device.id), now=_utc_now()
    )
    db_session.commit()

    db_session.refresh(device)
    assert device.return_state[family]["state"] == "debt"
    assert dr.device_aggregate_return_state(device.return_state) == "debt"

    # flash_integrity 欠账放行未勾选 D6.5 确认时必须 fail-closed 422（含显式与 None=全部专项）
    if family == FLASH_INTEGRITY_FAMILY:
        for req_families in ([FLASH_INTEGRITY_FAMILY], None):
            resp_422 = client.post(
                f"/api/v1/devices/{device.id}/return-override",
                headers=admin_headers,
                json={
                    "families": req_families,
                    "reason_category": "flashed",
                    "evidence_ref": "B18-U2-422",
                },
            )
            assert resp_422.status_code == 422, resp_422.text
            assert (
                resp_422.json()["detail"]["code"]
                == "FLASH_RESIDUAL_PROCESS_CONFIRM_REQUIRED"
            )
            db_session.expire_all()
            assert (
                db_session.query(DeviceReturnDebt)
                .filter_by(device_id=device.id, family=family, state="open")
                .count()
                == 1
            )

    payload: dict = {
        "families": None if family != FLASH_INTEGRITY_FAMILY else [family],
        "reason_category": "flashed",
        "evidence_ref": f"B18-U2-{family}",
    }
    if family == FLASH_INTEGRITY_FAMILY:
        payload["confirm_no_residual_flash_process"] = True

    resp_ok = client.post(
        f"/api/v1/devices/{device.id}/return-override",
        headers=admin_headers,
        json=payload,
    )
    assert resp_ok.status_code == 200, resp_ok.text
    data = resp_ok.json()["data"]
    assert data["closed_count"] >= 1
    assert data["debt_lease_released"] is True
    assert data["open_debt_count"] == 0

    db_session.expire_all()
    device = db_session.get(Device, device.id)
    assert device.return_state[family]["state"] == "unverified"
    assert device.return_state[family]["source"] == "override"
    if family != FLASH_INTEGRITY_FAMILY:
        # 非刷机设备 families=None 不得误写入 flash_integrity 污染 return_state
        assert FLASH_INTEGRITY_FAMILY not in (device.return_state or {})
    else:
        assert device.return_state[family]["confirm_no_residual_flash_process"] is True
        audit = (
            db_session.query(AuditLog)
            .filter_by(action="device_return_override", resource_id=str(device.id))
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert audit is not None
        assert audit.details["confirm_no_residual_flash_process"] is True
    assert dr.device_aggregate_return_state(device.return_state) != "debt"
    assert (
        db_session.query(DeviceLease)
        .filter_by(device_id=device.id, status=LeaseStatus.ACTIVE.value)
        .count()
        == 0
    )


def test_upsert_open_debt_rejects_unregistered_family_fail_closed(db_session):
    host, device, _plan = _seed_host_device_plan(db_session)
    with pytest.raises(ValueError, match="Unregistered device-return obligation family"):
        dr._upsert_open_debt_sync(
            db_session,
            device_id=device.id,
            family="bogus_family",
            source_kind="stock",
            source_job_id=None,
            source_fencing_token=None,
            cause="test",
            evidence=None,
            now=_utc_now(),
        )


@pytest.mark.asyncio
async def test_upsert_open_debt_async_rejects_unregistered_family_fail_closed(db_session):
    from backend.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as adb:
        with pytest.raises(ValueError, match="Unregistered device-return obligation family"):
            await dr._upsert_open_debt_async(
                adb,
                device_id=1,
                family="bogus_family",
                source_kind="stock",
                source_job_id=None,
                source_fencing_token=None,
                cause="test",
                evidence=None,
                now=_utc_now(),
            )


def test_device_aggregate_return_state_includes_event_scoped_only_when_present():
    standing_all_returned = {
        f: {"state": "returned", "source": "job"}
        for f, spec in OBLIGATION_FAMILIES.items()
        if spec["aggregate_mode"] == "standing"
    }
    assert dr.device_aggregate_return_state(standing_all_returned) == "returned"
    assert (
        dr.device_aggregate_return_state(
            {**standing_all_returned, FLASH_INTEGRITY_FAMILY: {"state": "unverified"}}
        )
        == "unverified"
    )
    assert (
        dr.device_aggregate_return_state(
            {**standing_all_returned, FLASH_INTEGRITY_FAMILY: {"state": "debt"}}
        )
        == "debt"
    )
    assert (
        dr.device_aggregate_return_state(
            {**standing_all_returned, FLASH_INTEGRITY_FAMILY: {"state": "returned"}}
        )
        == "returned"
    )


# ── 2. 幽灵 debt 修复反例（C15.2 核销 + 双向一致性）───────────────────────────


def test_c15_2_atomic_completion_clears_flash_integrity_debt_and_ghost_return_state(
    client, db_session, monkeypatch
):
    """#4406 §4.2 U2 #2: C15.2 核销关闭 open flash_integrity 行并同步写 returned，无残留 debt。"""
    monkeypatch.setattr(agent_completion.PlanAggregator, "on_job_terminal", AsyncMock())
    monkeypatch.setattr(agent_completion, "broadcast_run_job_update", AsyncMock())
    monkeypatch.setattr(task_queue, "get_queue", lambda: SimpleNamespace(enqueue=AsyncMock()))

    host, device, plan = _seed_host_device_plan(db_session)
    _run, job, lease = _seed_job_and_lease(db_session, host=host, device=device, plan=plan)
    assert lease is not None
    # 模拟：既有未闭环的 flash_integrity 欠账 + return_state["flash_integrity"]=="debt"
    dr._upsert_open_debt_sync(
        db_session,
        device_id=device.id,
        family=FLASH_INTEGRITY_FAMILY,
        source_kind="job",
        source_job_id=job.id,
        source_fencing_token=lease.fencing_token,
        cause="atomic_pre_register",
        evidence={"request_id": "req-c152"},
        now=_utc_now(),
    )
    device.return_state = {FLASH_INTEGRITY_FAMILY: {"state": "debt", "source": "job", "job_id": job.id}}
    db_session.commit()

    resp = client.post(
        f"/api/v1/agent/jobs/{job.id}/complete",
        json={
            "update": {
                "status": "FINISHED",
                "exit_code": 0,
                "atomic_group_completed": True,
                "atomic_group_evidence": {
                    "members": [
                        {
                            "step_key": "flash",
                            "success": True,
                            "skipped": False,
                            "delivery_evidence": {"target_version": "v2"},
                        }
                    ]
                },
            },
            "fencing_token": lease.fencing_token,
        },
    )
    assert resp.status_code == 200, resp.text

    db_session.expire_all()
    device = db_session.get(Device, device.id)
    assert (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, family=FLASH_INTEGRITY_FAMILY, state="open")
        .count()
        == 0
    )
    assert device.return_state[FLASH_INTEGRITY_FAMILY]["state"] == "returned"
    assert device.return_state[FLASH_INTEGRITY_FAMILY]["source"] == "job"
    assert device.return_state[FLASH_INTEGRITY_FAMILY]["job_id"] == job.id
    assert (
        db_session.query(DeviceLease)
        .filter_by(device_id=device.id, status=LeaseStatus.ACTIVE.value)
        .count()
        == 0
    )


def test_recompute_return_state_clears_ghost_debt_when_no_open_rows(db_session):
    _host, device, _plan = _seed_host_device_plan(db_session)
    device.return_state = {
        FLASH_INTEGRITY_FAMILY: {"state": "debt", "source": "job"},
        "power-cycle": {"state": "debt", "source": "stock"},
    }
    dr._recompute_return_state_from_open_debts(device, [], now=_utc_now())
    assert FLASH_INTEGRITY_FAMILY not in device.return_state
    assert device.return_state["power-cycle"]["state"] == "unverified"


# ── 3. 跨 Job cancel 隔离反例 ─────────────────────────────────────────────────


@pytest.mark.parametrize("cancel_stage", ["pre_registered", "granted"])
def test_cancel_pre_registration_scopes_to_source_job_id_and_preserves_prior_debt(
    db_session, cancel_stage: str
):
    """#4406 §4.2 U2 #3: Job #2 cancel 不得误清 Job #1 的 open flash_integrity 欠账。"""
    host, device, plan = _seed_host_device_plan(db_session)
    _run1, job1, _lease1 = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        status=JobStatus.FAILED.value,
        with_lease=False,
    )
    dr._upsert_open_debt_sync(
        db_session,
        device_id=device.id,
        family=FLASH_INTEGRITY_FAMILY,
        source_kind="job",
        source_job_id=job1.id,
        source_fencing_token=f"{device.id}:1",
        cause="atomic_pre_register",
        evidence={"request_id": "req-job1"},
        now=_utc_now() - timedelta(minutes=10),
    )
    device.return_state = {FLASH_INTEGRITY_FAMILY: {"state": "debt", "source": "job", "job_id": job1.id}}

    guard2 = {
        "kind": "atomic_commit",
        "guard_state": cancel_stage,
        "request_id": "req-job2",
        "permit_id": "req-job2",
        "post_grant_liveness_count": 0,
        "progress_seq": 0,
        "progress_seq_at_grant": 0,
    }
    _run2, job2, lease2 = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        status=JobStatus.RUNNING.value,
        finishing_guard=guard2,
        with_lease=True,
    )
    assert lease2 is not None
    dr._upsert_open_debt_sync(
        db_session,
        device_id=device.id,
        family=FLASH_INTEGRITY_FAMILY,
        source_kind="job",
        source_job_id=job2.id,
        source_fencing_token=lease2.fencing_token,
        cause="atomic_pre_register",
        evidence={"request_id": "req-job2"},
        now=_utc_now(),
    )
    db_session.commit()

    out = cancel_pre_registration_sync(
        db_session,
        job_id=job2.id,
        payload=CancelPreRegistrationIn(
            request_id="req-job2",
            permit_id="req-job2",
            fencing_token=lease2.fencing_token,
            grant_never_dispatched=True,
            script_exited=True,
            non_delivery_reason="local_margin_insufficient",
        ),
    )
    db_session.commit()
    assert out["status"] == "cancelled"

    db_session.expire_all()
    row1 = (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, family=FLASH_INTEGRITY_FAMILY, source_job_id=job1.id)
        .one()
    )
    row2 = (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, family=FLASH_INTEGRITY_FAMILY, source_job_id=job2.id)
        .one()
    )
    assert row1.state == "open"
    assert row2.state == "closed"
    assert row2.closed_reason == "cancelled_pre_registration"
    # 仍有 Job #1 open 欠账，return_state["flash_integrity"] 必须保持 "debt"
    assert db_session.get(Device, device.id).return_state[FLASH_INTEGRITY_FAMILY]["state"] == "debt"


def test_cancel_single_job_pre_registration_clears_own_debt_mark(db_session):
    if db_session.get(FinishingGuardAdmission, ADMISSION_ROW_ID) is None:
        db_session.add(FinishingGuardAdmission(id=ADMISSION_ROW_ID, admission_open=True))
        db_session.flush()
    host, device, plan = _seed_host_device_plan(db_session)
    _run, job, _lease = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        negotiated_capabilities={"finishing_guard_v2": True, "atomic_commit": True},
    )
    db_session.commit()
    pre_register_atomic_commit_sync(
        db_session,
        job_id=job.id,
        payload=PreRegisterIn(
            request_id="req-single",
            atomic_group_frozen=[{"step_key": "flash", "timeout_seconds": 600}],
            current_step_key="flash",
            min_critical_section_seconds=1,
        ),
    )
    device = db_session.get(Device, device.id)
    device.return_state = {FLASH_INTEGRITY_FAMILY: {"state": "debt", "source": "job", "job_id": job.id}}
    db_session.commit()

    cancel_pre_registration_sync(
        db_session,
        job_id=job.id,
        payload=CancelPreRegistrationIn(request_id="req-single"),
    )
    db_session.commit()
    db_session.expire_all()
    assert (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, family=FLASH_INTEGRITY_FAMILY, state="open")
        .count()
        == 0
    )
    assert FLASH_INTEGRITY_FAMILY not in (db_session.get(Device, device.id).return_state or {})


# ── 4. #3837 复现反例（按 Job 实际 teardown 步骤角色区分拆分 disarm 与旧 finish）──


@pytest.mark.asyncio
async def test_3837_unsplit_gpu_finish_failed_maps_to_unverified_across_all_three_entries(
    db_session,
):
    """#4406 §4.2 U2 #4: 旧版 gpu_finish@1.0.8 报 failed 落 unverified，零欠账/零 MAINTENANCE 租约。"""
    from backend.core.database import AsyncSessionLocal

    legacy_pipeline = {
        "lifecycle": {
            "init": [{"step_id": "gpu_setup", "action": "script:gpu_setup", "version": "1.0.8"}],
            "teardown": [{"step_id": "gpu_finish", "action": "script:gpu_finish", "version": "1.0.8"}],
        }
    }
    split_pipeline = {
        "lifecycle": {
            "init": [{"step_id": "gpu_setup", "action": "script:gpu_setup", "version": "1.0.8"}],
            "teardown": [{"step_id": "gpu_disarm", "action": "script:gpu_disarm", "version": "1.0.0"}],
        }
    }

    # Entry A: sync handle_job_lease_release_sync on legacy gpu_finish@1.0.8 failed
    host_a, dev_a, plan_a = _seed_host_device_plan(db_session)
    _r1, job_a, lease_a = _seed_job_and_lease(
        db_session,
        host=host_a,
        device=dev_a,
        plan=plan_a,
        pipeline_def=legacy_pipeline,
        status=JobStatus.COMPLETED.value,
        disarm_results={
            "gpu": {
                "result": "failed",
                "step_id": "gpu_finish",
                "exit_code": 1,
                "readback_summary": "[Errno 28] No space left on device",
            }
        },
    )
    db_session.commit()
    outcome_a = dr.handle_job_lease_release_sync(db_session, device_id=dev_a.id, job_id=job_a.id, job=job_a)
    db_session.commit()
    assert outcome_a.released is True
    assert outcome_a.converted_to_debt is False
    assert outcome_a.open_debt_count == 0
    db_session.expire_all()
    assert db_session.get(Device, dev_a.id).return_state["gpu"]["state"] == "unverified"
    assert db_session.get(DeviceLease, lease_a.id).status == LeaseStatus.RELEASED.value

    # Entry B: async handle_job_lease_release on legacy gpu_finish@1.0.8 failed
    host_b, dev_b, plan_b = _seed_host_device_plan(db_session)
    _r2, job_b, lease_b = _seed_job_and_lease(
        db_session,
        host=host_b,
        device=dev_b,
        plan=plan_b,
        pipeline_def=legacy_pipeline,
        status=JobStatus.COMPLETED.value,
        disarm_results={"gpu": {"result": "failed", "step_id": "gpu_finish", "exit_code": 1}},
    )
    db_session.commit()
    async with AsyncSessionLocal() as adb:
        outcome_b = await dr.handle_job_lease_release(adb, device_id=dev_b.id, job_id=job_b.id)
        await adb.commit()
    assert outcome_b.released is True
    assert outcome_b.converted_to_debt is False
    assert outcome_b.open_debt_count == 0
    db_session.expire_all()
    assert db_session.get(Device, dev_b.id).return_state["gpu"]["state"] == "unverified"
    assert db_session.get(DeviceLease, lease_b.id).status == LeaseStatus.RELEASED.value

    # Entry C: init_device_return_sync on legacy gpu_finish@1.0.8 failed → unverified, no stock debt
    host_c, dev_c, plan_c = _seed_host_device_plan(db_session)
    _r3, _job_c, _ = _seed_job_and_lease(
        db_session,
        host=host_c,
        device=dev_c,
        plan=plan_c,
        pipeline_def=legacy_pipeline,
        status=JobStatus.COMPLETED.value,
        disarm_results={"gpu": {"result": "failed", "step_id": "gpu_finish", "exit_code": 1}},
        with_lease=False,
    )
    db_session.commit()
    init_c = dr.init_device_return_sync(db_session, device_id=dev_c.id, dry_run=False)
    db_session.commit()
    assert init_c["open_debt_count"] == 0
    assert db_session.get(Device, dev_c.id).return_state["gpu"]["state"] == "unverified"

    # 对照组 1：拆分版 gpu_disarm@1.0.0 报 failed 仍记 DEBT 并转 MAINTENANCE 租约
    host_d, dev_d, plan_d = _seed_host_device_plan(db_session)
    _r4, job_d, lease_d = _seed_job_and_lease(
        db_session,
        host=host_d,
        device=dev_d,
        plan=plan_d,
        pipeline_def=split_pipeline,
        status=JobStatus.COMPLETED.value,
        disarm_results={"gpu": {"result": "failed", "step_id": "gpu_disarm", "exit_code": 1}},
    )
    db_session.commit()
    outcome_d = dr.handle_job_lease_release_sync(db_session, device_id=dev_d.id, job_id=job_d.id, job=job_d)
    db_session.commit()
    assert outcome_d.converted_to_debt is True
    assert outcome_d.open_debt_count == 1
    assert dr.is_debt_lease(db_session.get(DeviceLease, lease_d.id))

    # 对照组 2：旧版 gpu_finish@1.0.8 报 incomplete / not_executed 仍记 DEBT
    for non_failed in ("incomplete", "not_executed"):
        host_e, dev_e, plan_e = _seed_host_device_plan(db_session)
        _r5, job_e, lease_e = _seed_job_and_lease(
            db_session,
            host=host_e,
            device=dev_e,
            plan=plan_e,
            pipeline_def=legacy_pipeline,
            status=JobStatus.ABORTED.value,
            disarm_results={"gpu": {"result": non_failed, "step_id": "gpu_finish"}},
        )
        db_session.commit()
        outcome_e = dr.handle_job_lease_release_sync(db_session, device_id=dev_e.id, job_id=job_e.id, job=job_e)
        db_session.commit()
        assert outcome_e.converted_to_debt is True
        assert outcome_e.open_debt_count == 1
        assert dr.is_debt_lease(db_session.get(DeviceLease, lease_e.id))


# ── 5. 心跳筛选、能力派生（含来源信号）与停摆告警指标反例 ──────────────────────────


def test_heartbeat_filters_none_mode_and_retains_disarm_only_unverified(db_session):
    """#4406 §4.2 U2 #5a: open_debts_for_host_sync 过滤 flash_integrity/monkey，保留 gpu/power-cycle。"""
    host, device, plan = _seed_host_device_plan(db_session, platform="UNISOC", model="Z2581")
    _run, job, lease = _seed_job_and_lease(db_session, host=host, device=device, plan=plan)
    assert lease is not None
    debt_lease = dr._convert_active_job_to_debt_lease_sync(db_session, device, lease, now=_utc_now())
    for fam in (FLASH_INTEGRITY_FAMILY, "monkey", "gpu", "power-cycle"):
        dr._upsert_open_debt_sync(
            db_session,
            device_id=device.id,
            family=fam,
            source_kind="job",
            source_job_id=job.id,
            source_fencing_token=debt_lease.fencing_token,
            cause="incomplete",
            evidence={},
            now=_utc_now(),
        )
    db_session.commit()

    payload = dr.open_debts_for_host_sync(db_session, host.id)
    assert len(payload) == 1
    assert set(payload[0]["families"]) == {"gpu", "power-cycle"}

    # 若设备只有 flash_integrity / monkey 欠账，则心跳不下发该设备
    host2, dev2, plan2 = _seed_host_device_plan(db_session, platform="UNISOC", model="Z2581")
    _run2, job2, lease2 = _seed_job_and_lease(db_session, host=host2, device=dev2, plan=plan2)
    assert lease2 is not None
    debt_lease2 = dr._convert_active_job_to_debt_lease_sync(db_session, dev2, lease2, now=_utc_now())
    for fam in (FLASH_INTEGRITY_FAMILY, "monkey"):
        dr._upsert_open_debt_sync(
            db_session,
            device_id=dev2.id,
            family=fam,
            source_kind="job",
            source_job_id=job2.id,
            source_fencing_token=debt_lease2.fencing_token,
            cause="incomplete",
            evidence={},
            now=_utc_now(),
        )
    db_session.commit()
    assert dr.open_debts_for_host_sync(db_session, host2.id) == []


def test_return_debts_api_and_gauges_preserve_source_job_terminal_signals(
    client, db_session, auth_headers
):
    """#4406 §4.2 U2 #5b & U1 C节观察: 保留真实中断信号 + stp_device_return_debt_open/stalled 指标。"""
    from backend.core import metrics as metrics_mod

    host, dev_unverified, plan = _seed_host_device_plan(db_session, platform="UNISOC", model="Z2581")
    _run_u, job_u, _ = _seed_job_and_lease(
        db_session, host=host, device=dev_unverified, plan=plan, status=JobStatus.FAILED.value, with_lease=False
    )
    dr._upsert_open_debt_sync(
        db_session,
        device_id=dev_unverified.id,
        family="gpu",
        source_kind="job",
        source_job_id=job_u.id,
        source_fencing_token=None,
        cause="not_executed",
        evidence={},
        now=_utc_now(),
    )

    # 多种真实中断信号的 flash_integrity 来源 Job：force_abort / unknown_recovery / lease_lost / graceful_shutdown / clean FAILED
    cases = [
        (
            "force_abort",
            {"status": JobStatus.ABORTED.value, "run_context": {"abort_requested": {"at": _utc_now().isoformat(), "force": True}}},
            "force_abort",
        ),
        (
            "unknown_recovery",
            {"status": JobStatus.FAILED.value, "status_reason": "recovery_resume_unknown"},
            "unknown_recovery",
        ),
        (
            "lease_lost",
            {"status": JobStatus.FAILED.value, "status_reason": "device_lease_not_held"},
            "lease_lost",
        ),
        (
            "graceful_shutdown",
            {"status": JobStatus.ABORTED.value, "status_reason": "shutdown_atomic_unverified"},
            "graceful_shutdown_unverified",
        ),
        (
            "clean_failed",
            {"status": JobStatus.FAILED.value, "status_reason": "script_exit_1"},
            "remediation_disabled",
        ),
    ]
    created_devices: list[tuple[int, str]] = []
    for _label, job_kwargs, expected_blocker in cases:
        _h, d, p = _seed_host_device_plan(db_session, platform="MTK", model="MLD_LX3")
        _r, j, _ = _seed_job_and_lease(db_session, host=_h, device=d, plan=p, with_lease=False, **job_kwargs)
        dr._upsert_open_debt_sync(
            db_session,
            device_id=d.id,
            family=FLASH_INTEGRITY_FAMILY,
            source_kind="job",
            source_job_id=j.id,
            source_fencing_token=None,
            cause="atomic_pre_register",
            evidence={},
            now=_utc_now(),
        )
        created_devices.append((d.id, expected_blocker))

    # 再加一条经 StepTrace RUN_COMPLETE 携带真实中断信号的 flash_integrity 欠账
    _ht, dev_trace, pt = _seed_host_device_plan(db_session, platform="MTK", model="MLD_LX3")
    _rt, jt, _ = _seed_job_and_lease(
        db_session,
        host=_ht,
        device=dev_trace,
        plan=pt,
        status=JobStatus.FAILED.value,
        with_lease=False,
    )
    db_session.add(
        StepTrace(
            job_id=jt.id,
            step_id="__job__",
            stage="post_process",
            status="FAILED",
            event_type="RUN_COMPLETE",
            error_message="device_lease_not_held",
            original_ts=_utc_now(),
        )
    )
    dr._upsert_open_debt_sync(
        db_session,
        device_id=dev_trace.id,
        family=FLASH_INTEGRITY_FAMILY,
        source_kind="job",
        source_job_id=jt.id,
        source_fencing_token=None,
        cause="atomic_pre_register",
        evidence={},
        now=_utc_now(),
    )
    created_devices.append((dev_trace.id, "lease_lost"))

    # 再加 1 条可自动清偿的 verified power-cycle（不应计入 stalled）
    _hv, dev_verified, pv = _seed_host_device_plan(db_session, platform="MTK", model="MLD_LX2")
    _rv, jv, _ = _seed_job_and_lease(db_session, host=_hv, device=dev_verified, plan=pv, with_lease=False)
    dr._upsert_open_debt_sync(
        db_session,
        device_id=dev_verified.id,
        family="power-cycle",
        source_kind="job",
        source_job_id=jv.id,
        source_fencing_token=None,
        cause="not_executed",
        evidence={},
        now=_utc_now(),
    )
    db_session.commit()

    # 验证 GET /devices/{id}/return-debts 只读派生字段
    resp_gpu = client.get(f"/api/v1/devices/{dev_unverified.id}/return-debts", headers=auth_headers)
    assert resp_gpu.status_code == 200
    gpu_rows = resp_gpu.json()["data"]
    assert len(gpu_rows) == 1
    assert gpu_rows[0]["discharge_capability"] == DISCHARGE_CAPABILITY_DISARM_ONLY_UNVERIFIED
    assert gpu_rows[0]["discharge_blocker_reason"] == "combination_unverified"

    for did, expected_blocker in created_devices:
        resp_fi = client.get(f"/api/v1/devices/{did}/return-debts", headers=auth_headers)
        assert resp_fi.status_code == 200
        fi_rows = resp_fi.json()["data"]
        assert len(fi_rows) == 1
        assert fi_rows[0]["discharge_capability"] == DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY
        assert fi_rows[0]["discharge_blocker_reason"] == expected_blocker

    resp_pc = client.get(f"/api/v1/devices/{dev_verified.id}/return-debts", headers=auth_headers)
    assert resp_pc.status_code == 200
    assert resp_pc.json()["data"][0]["discharge_capability"] == DISCHARGE_CAPABILITY_AUTO_DISCHARGE
    assert resp_pc.json()["data"][0]["discharge_blocker_reason"] is None

    # 验证 refresh_device_return_debt_gauges 覆盖 flash_integrity（unknown=0）与 stp_device_return_debt_stalled
    dr.refresh_device_return_debt_gauges(db_session)
    assert metrics_mod.device_return_debt_open.labels(family=FLASH_INTEGRITY_FAMILY)._value.get() >= len(cases)
    assert metrics_mod.device_return_debt_open.labels(family="unknown")._value.get() == 0
    assert (
        metrics_mod.device_return_debt_stalled.labels(
            family="gpu", reason="combination_unverified"
        )._value.get()
        >= 1
    )
    for _label, _kwargs, expected_blocker in cases:
        assert (
            metrics_mod.device_return_debt_stalled.labels(
                family=FLASH_INTEGRITY_FAMILY, reason=expected_blocker
            )._value.get()
            >= 1
        )
    # 可自动清偿的 power-cycle 不得记为 stalled
    assert (
        metrics_mod.device_return_debt_stalled.labels(
            family="power-cycle", reason="auto_discharge"
        )._value.get()
        == 0
    )

    # 放行清空所有 open 欠账后，refresh 必须清理残留 stalled 序列
    db_session.query(DeviceReturnDebt).update({"state": "closed", "closed_reason": "overridden"})
    db_session.commit()
    dr.refresh_device_return_debt_gauges(db_session)
    assert metrics_mod.device_return_debt_open.labels(family=FLASH_INTEGRITY_FAMILY)._value.get() == 0
    assert (
        metrics_mod.device_return_debt_stalled.labels(
            family=FLASH_INTEGRITY_FAMILY, reason="remediation_disabled"
        )._value.get()
        == 0
    )
    assert (
        metrics_mod.device_return_debt_stalled.labels(
            family="gpu", reason="combination_unverified"
        )._value.get()
        == 0
    )


def test_complete_endpoint_preserves_unknown_late_recovery_signal_after_failed(
    client, db_session, auth_headers, monkeypatch
):
    """B18-U2 R1 阻塞 #2 (a): UNKNOWN(lease_expired) + 过期 ACTIVE 租约经真实 /complete FAILED 后保留 unknown_recovery。"""
    from backend.core import metrics as metrics_mod

    monkeypatch.setattr(agent_completion.PlanAggregator, "on_job_terminal", AsyncMock())
    monkeypatch.setattr(agent_completion, "broadcast_run_job_update", AsyncMock())
    monkeypatch.setattr(task_queue, "get_queue", lambda: SimpleNamespace(enqueue=AsyncMock()))

    now = _utc_now()
    host, device, plan = _seed_host_device_plan(db_session, platform="MTK", model="MLD_LX3")
    _run, job, lease = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        status=JobStatus.UNKNOWN.value,
        status_reason="lease_expired",
        ended_at=now - timedelta(seconds=30),
        lease_expires_at=now - timedelta(seconds=30),
    )
    assert lease is not None
    dr._upsert_open_debt_sync(
        db_session,
        device_id=device.id,
        family=FLASH_INTEGRITY_FAMILY,
        source_kind="job",
        source_job_id=job.id,
        source_fencing_token=lease.fencing_token,
        cause="atomic_pre_register",
        evidence={"request_id": "req-unknown-late"},
        now=now,
    )
    db_session.commit()

    resp = client.post(
        f"/api/v1/agent/jobs/{job.id}/complete",
        json={
            "update": {
                "status": "FAILED",
                "exit_code": 1,
                "error_message": "script_exit_1",
            },
            "fencing_token": lease.fencing_token,
        },
    )
    assert resp.status_code == 200, resp.text

    db_session.expire_all()
    refreshed_job = db_session.get(JobInstance, job.id)
    assert refreshed_job is not None
    assert refreshed_job.status == JobStatus.FAILED.value
    assert refreshed_job.status_reason == "script_exit_1"

    audit = (
        db_session.query(AuditLog)
        .filter_by(action="job_terminalized", resource_id=str(job.id))
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert audit is not None
    assert audit.details.get("recovered_from_unknown") is True
    assert audit.details.get("prior_status_reason") == "lease_expired"

    resp_debts = client.get(f"/api/v1/devices/{device.id}/return-debts", headers=auth_headers)
    assert resp_debts.status_code == 200, resp_debts.text
    rows = resp_debts.json()["data"]
    assert len(rows) == 1
    assert rows[0]["discharge_capability"] == DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY
    assert rows[0]["discharge_blocker_reason"] == "unknown_recovery"

    dr.refresh_device_return_debt_gauges(db_session)
    assert (
        metrics_mod.device_return_debt_stalled.labels(
            family=FLASH_INTEGRITY_FAMILY, reason="unknown_recovery"
        )._value.get()
        >= 1
    )


def test_complete_endpoint_preserves_recovery_resume_unknown_signal_after_failed(
    client, db_session, auth_headers, monkeypatch
):
    """B18-U2 R1 阻塞 #2 (b): RUNNING(recovery_resume_unknown) 经真实 /complete FAILED 后保留 unknown_recovery。"""
    from backend.core import metrics as metrics_mod

    monkeypatch.setattr(agent_completion.PlanAggregator, "on_job_terminal", AsyncMock())
    monkeypatch.setattr(agent_completion, "broadcast_run_job_update", AsyncMock())
    monkeypatch.setattr(task_queue, "get_queue", lambda: SimpleNamespace(enqueue=AsyncMock()))

    now = _utc_now()
    host, device, plan = _seed_host_device_plan(db_session, platform="MTK", model="MLD_LX3")
    _run, job, lease = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        status=JobStatus.RUNNING.value,
        status_reason="recovery_resume_unknown",
    )
    assert lease is not None
    dr._upsert_open_debt_sync(
        db_session,
        device_id=device.id,
        family=FLASH_INTEGRITY_FAMILY,
        source_kind="job",
        source_job_id=job.id,
        source_fencing_token=lease.fencing_token,
        cause="atomic_pre_register",
        evidence={"request_id": "req-resume-unknown"},
        now=now,
    )
    db_session.commit()

    resp = client.post(
        f"/api/v1/agent/jobs/{job.id}/complete",
        json={
            "update": {
                "status": "FAILED",
                "exit_code": 1,
                "error_message": "script_exit_1",
            },
            "fencing_token": lease.fencing_token,
        },
    )
    assert resp.status_code == 200, resp.text

    db_session.expire_all()
    refreshed_job = db_session.get(JobInstance, job.id)
    assert refreshed_job is not None
    assert refreshed_job.status == JobStatus.FAILED.value
    assert refreshed_job.status_reason == "script_exit_1"

    audit = (
        db_session.query(AuditLog)
        .filter_by(action="job_terminalized", resource_id=str(job.id))
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert audit is not None
    assert audit.details.get("recovered_from_unknown") is True
    assert audit.details.get("prior_status_reason") == "recovery_resume_unknown"

    resp_debts = client.get(f"/api/v1/devices/{device.id}/return-debts", headers=auth_headers)
    assert resp_debts.status_code == 200, resp_debts.text
    rows = resp_debts.json()["data"]
    assert len(rows) == 1
    assert rows[0]["discharge_capability"] == DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY
    assert rows[0]["discharge_blocker_reason"] == "unknown_recovery"

    dr.refresh_device_return_debt_gauges(db_session)
    assert (
        metrics_mod.device_return_debt_stalled.labels(
            family=FLASH_INTEGRITY_FAMILY, reason="unknown_recovery"
        )._value.get()
        >= 1
    )


def test_step_trace_error_message_with_lease_lost_substring_classified_as_lease_lost(
    client, db_session, auth_headers
):
    """B18-U2 R1 观察 #3: StepTrace RUN_COMPLETE error_message 含 device_lease_lost/not_executed:lease_lost 识别为 lease_lost。"""
    now = _utc_now()
    for err_msg in ("device_lease_lost", "not_executed:lease_lost"):
        host, device, plan = _seed_host_device_plan(db_session, platform="MTK", model="MLD_LX3")
        _run, job, _ = _seed_job_and_lease(
            db_session,
            host=host,
            device=device,
            plan=plan,
            status=JobStatus.FAILED.value,
            status_reason="script_exit_1",
            with_lease=False,
        )
        db_session.add(
            StepTrace(
                job_id=job.id,
                step_id="__job__",
                stage="post_process",
                status="FAILED",
                event_type="RUN_COMPLETE",
                error_message=err_msg,
                original_ts=now,
            )
        )
        dr._upsert_open_debt_sync(
            db_session,
            device_id=device.id,
            family=FLASH_INTEGRITY_FAMILY,
            source_kind="job",
            source_job_id=job.id,
            source_fencing_token=None,
            cause="atomic_pre_register",
            evidence={},
            now=now,
        )
        db_session.commit()

        resp = client.get(f"/api/v1/devices/{device.id}/return-debts", headers=auth_headers)
        assert resp.status_code == 200, resp.text
        rows = resp.json()["data"]
        assert len(rows) == 1
        assert rows[0]["discharge_capability"] == DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY
        assert rows[0]["discharge_blocker_reason"] == "lease_lost"

