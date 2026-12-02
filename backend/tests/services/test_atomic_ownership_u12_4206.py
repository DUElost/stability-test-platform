"""B12 U12 / #4206 C17：atomic_commit 所有权字段闭环与端到端反 mock 守卫（真实 PG）。"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy.orm.attributes import flag_modified

from backend.agent.contracts.capabilities import (
    ATOMIC_COMMIT,
    FINISHING_GUARD_V2,
    FORCE_ABORT,
)
from backend.agent.contracts.finishing_guard import (
    FINISHING_KIND_ATOMIC_COMMIT,
    GUARD_STATE_GRANTED,
    GUARD_STATE_PRE_REGISTERED,
)
from backend.core.database import AsyncSessionLocal, SessionLocal, async_engine
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, LeaseType
from backend.models.finishing_guard_admission import FinishingGuardAdmission
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.scheduler.device_lease_reconciler import _reconcile_aborted_running_jobs
from backend.services.device_return import guard_owner_valid, job_guard_deadline
from backend.services.finishing_guard import (
    ActivatePermitIn,
    FinishingGuardError,
    PreRegisterIn,
    activate_permit_sync,
    pre_register_atomic_commit_sync,
)
from backend.services.plan_run_abort import abort_plan_run
from backend.services.plan_run_devices import project_job_finishing

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
IS_PG = TEST_DATABASE_URL.startswith("postgresql")
requires_pg = pytest.mark.skipif(not IS_PG, reason="U12 C17 requires PostgreSQL")


def _fresh_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_admission_row(db, *, open_state: bool = True) -> None:
    row = db.get(FinishingGuardAdmission, 1)
    if row is None:
        db.add(FinishingGuardAdmission(id=1, admission_open=open_state))
    else:
        row.admission_open = open_state
    db.flush()


def _seed_atomic_job(
    db,
    *,
    adb_connected: bool = False,
    host_boot_id: str | None = None,
    host_agent_instance_id: str | None = None,
    lease_agent_instance_id: str | None = None,
) -> tuple[JobInstance, PlanRun, Host, Device, DeviceLease]:
    _ensure_admission_row(db, open_state=True)
    now = _fresh_now()
    suffix = uuid4().hex[:8]
    inst_id = f"inst-{suffix}" if host_agent_instance_id is None else host_agent_instance_id
    boot_id = f"boot-{suffix}" if host_boot_id is None else host_boot_id
    host = Host(
        id=f"u12-{suffix}",
        hostname=f"u12-{suffix}",
        status="ONLINE",
        last_heartbeat=now,
        created_at=now,
        boot_id=boot_id,
        last_agent_instance_id=inst_id,
        agent_capabilities=[FINISHING_GUARD_V2, ATOMIC_COMMIT, FORCE_ABORT],
    )
    device = Device(
        serial=f"U12-{suffix}",
        host_id=host.id,
        status="ONLINE",
        adb_connected=adb_connected,
        tags=[],
        created_at=now,
        last_seen=now,
        lease_generation=1,
    )
    plan = Plan(name=f"u12-{suffix}", description="u12", created_by="test")
    db.add_all([host, device, plan])
    db.flush()
    run = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        plan_snapshot={
            "name": plan.name,
            "plan_id": plan.id,
            "steps": [
                {
                    "stage": "init",
                    "step_key": "flash",
                    "script_name": "flash_firmware_unisoc_bsl",
                    "timeout_seconds": 1800,
                    "atomic_group": "flash_atomic",
                    "enabled": True,
                    "sort_order": 0,
                },
                {
                    "stage": "init",
                    "step_key": "oobe_skip",
                    "script_name": "oobe_skip",
                    "timeout_seconds": 300,
                    "atomic_group": "flash_atomic",
                    "enabled": True,
                    "sort_order": 1,
                },
            ],
        },
        run_type="MANUAL",
        triggered_by="test",
        started_at=now,
        total_job_count=1,
    )
    db.add(run)
    db.flush()
    job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=device.id,
        host_id=host.id,
        status=JobStatus.RUNNING.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        negotiated_capabilities={
            FINISHING_GUARD_V2: True,
            ATOMIC_COMMIT: True,
            FORCE_ABORT: True,
        },
        started_at=now,
    )
    db.add(job)
    db.flush()
    lease = DeviceLease(
        device_id=device.id,
        job_id=job.id,
        host_id=host.id,
        lease_type=LeaseType.JOB.value,
        status=LeaseStatus.ACTIVE.value,
        fencing_token=f"{device.id}:1",
        lease_generation=1,
        agent_instance_id=(
            inst_id if lease_agent_instance_id is None else lease_agent_instance_id
        ),
        acquired_at=now,
        renewed_at=now,
        expires_at=now + timedelta(hours=1),
    )
    db.add(lease)
    db.commit()
    for row in (host, device, job, run, lease):
        db.refresh(row)
    return job, run, host, device, lease


async def _run_abort_reaper_once() -> tuple[int, list[dict]]:
    try:
        async with AsyncSessionLocal() as adb:
            result = await _reconcile_aborted_running_jobs(adb)
            await adb.commit()
            return result
    finally:
        await async_engine.dispose()


def _assert_projection_surfaces(client, headers, *, run_id: int, job_id: int) -> None:
    """C17.1: plan-run / devices / minimap / job detail all expose finishing."""
    rd = client.get(f"/api/v1/plan-runs/{run_id}", headers=headers)
    assert rd.status_code == 200, rd.text
    rd_body = rd.json()["data"]
    assert rd_body["ui_status"] == "finishing"
    assert (rd_body.get("finishing_kind_counts") or {}).get(
        FINISHING_KIND_ATOMIC_COMMIT, 0
    ) >= 1
    assert rd_body.get("finishing_deadline_at") is not None

    dev = client.get(f"/api/v1/plan-runs/{run_id}/devices", headers=headers)
    assert dev.status_code == 200, dev.text
    row = next(d for d in dev.json()["data"]["devices"] if d["job_id"] == job_id)
    assert row["ui_status"] == "finishing"
    assert row["finishing_kind"] == FINISHING_KIND_ATOMIC_COMMIT
    assert row["finishing_trigger"] == "manual_abort"
    assert row["finishing_deadline_at"] is not None

    mm = client.get(f"/api/v1/plan-runs/{run_id}/devices/minimap", headers=headers)
    assert mm.status_code == 200, mm.text
    mm_body = mm.json()["data"]
    assert mm_body["facets"]["by_status"].get("finishing", 0) >= 1
    mm_row = next(d for d in mm_body["devices"] if d["job_id"] == job_id)
    assert mm_row["job_exec_status"] == "finishing"

    jd = client.get(f"/api/v1/plan-runs/{run_id}/jobs/{job_id}", headers=headers)
    assert jd.status_code == 200, jd.text
    jd_body = jd.json()["data"]
    assert jd_body["ui_status"] == "finishing"
    assert jd_body["finishing_kind"] == FINISHING_KIND_ATOMIC_COMMIT
    assert jd_body["finishing_trigger"] == "manual_abort"
    assert jd_body["finishing_deadline_at"] is not None


@requires_pg
class TestC17AtomicOwnershipAntiMock:
    def test_pre_register_and_activate_write_ownership_fields_and_survive_reaper(
        self, client, auth_headers, db_session,
    ):
        """C17.1 + C17.2: pre_register -> activate -> POST /abort(force=false) under adb=False.

        Zero mocks on guard_owner_valid / job_guard_deadline / project_job_finishing.
        """
        job, run, host, dev, lease = _seed_atomic_job(db_session, adb_connected=False)
        req_id = f"u12-req-{uuid4().hex[:8]}"

        with SessionLocal() as db:
            pre = pre_register_atomic_commit_sync(
                db,
                job_id=job.id,
                payload=PreRegisterIn(
                    request_id=req_id,
                    current_step_key="flash",
                    min_critical_section_seconds=1,
                    client_boot_id=host.boot_id or "",
                ),
            )
            db.commit()
            pre_guard = pre["finishing_guard"]
            assert pre_guard["guard_state"] == GUARD_STATE_PRE_REGISTERED
            assert pre_guard["fencing_token"] == lease.fencing_token
            assert pre_guard["agent_instance_id"] == host.last_agent_instance_id
            assert pre_guard["boot_id"] == host.boot_id

        with SessionLocal() as db:
            act = activate_permit_sync(
                db,
                job_id=job.id,
                host_id=host.id,
                payload=ActivatePermitIn(
                    request_id=req_id,
                    client_boot_id=host.boot_id or "",
                ),
            )
            db.commit()
            act_guard = act["finishing_guard"]
            assert act_guard["guard_state"] == GUARD_STATE_GRANTED
            assert act_guard["fencing_token"] == lease.fencing_token
            assert act_guard["agent_instance_id"] == host.last_agent_instance_id
            assert act_guard["boot_id"] == host.boot_id

        abort_resp = client.post(
            f"/api/v1/plan-runs/{run.id}/abort",
            json={"reason": "u12-ordinary-abort", "force": False},
            headers=auth_headers,
        )
        assert abort_resp.status_code == 200, abort_resp.text

        with SessionLocal() as db:
            fresh_job = db.get(JobInstance, job.id)
            fresh_run = db.get(PlanRun, run.id)
            fresh_host = db.get(Host, host.id)
            fresh_dev = db.get(Device, dev.id)
            assert fresh_job is not None and fresh_run is not None and fresh_host is not None
            assert fresh_dev is not None and fresh_dev.adb_connected is False

            # Keep host heartbeat fresh for projection / reaper owner checks.
            fresh_host.last_heartbeat = _fresh_now()
            db.commit()
            db.refresh(fresh_job)
            db.refresh(fresh_run)
            db.refresh(fresh_host)

            now = _fresh_now()
            assert guard_owner_valid(db, fresh_job, now, fresh_job.finishing_guard) is True
            deadline = job_guard_deadline(db, fresh_job, now, read_only=True)
            assert deadline is not None

            for compute_deadline in (True, False):
                proj = project_job_finishing(
                    fresh_job,
                    now=now,
                    db=db,
                    run_context=fresh_run.run_context,
                    compute_deadline=compute_deadline,
                    host_status=fresh_host.status,
                    host_last_heartbeat=fresh_host.last_heartbeat,
                )
                assert proj is not None
                assert proj.kind == FINISHING_KIND_ATOMIC_COMMIT
                assert proj.trigger == "manual_abort"
                if compute_deadline:
                    assert proj.deadline_at is not None

        db_session.expire_all()
        _assert_projection_surfaces(
            client, auth_headers, run_id=run.id, job_id=job.id,
        )

        with SessionLocal() as db:
            fresh_run = db.get(PlanRun, run.id)
            fresh_host = db.get(Host, host.id)
            assert fresh_run is not None and fresh_host is not None
            now = _fresh_now()
            fresh_host.last_heartbeat = now
            ctx = dict(fresh_run.run_context or {})
            abort_req = dict(ctx.get("abort_requested") or {})
            abort_req["at"] = (now - timedelta(seconds=95)).isoformat()
            ctx["abort_requested"] = abort_req
            fresh_run.run_context = ctx
            flag_modified(fresh_run, "run_context")
            db.commit()

        reaped_count, items = asyncio.run(_run_abort_reaper_once())
        with SessionLocal() as db:
            after_job = db.get(JobInstance, job.id)
            assert after_job is not None
            assert after_job.status == JobStatus.RUNNING.value
            assert all(it.get("job_id") != job.id for it in items)
            assert reaped_count >= 0

        db_session.expire_all()
        _assert_projection_surfaces(
            client, auth_headers, run_id=run.id, job_id=job.id,
        )

    @pytest.mark.parametrize("mutated_field", ["boot_id", "last_agent_instance_id"])
    def test_host_identity_change_invalidates_owner_and_exits_protection(
        self, db_session, mutated_field: str,
    ):
        """C17.3: changing host.boot_id or host.last_agent_instance_id invalidates protection."""
        job, run, host, _dev, _lease = _seed_atomic_job(db_session, adb_connected=False)
        req_id = f"u12-neg-{uuid4().hex[:8]}"

        with SessionLocal() as db:
            pre_register_atomic_commit_sync(
                db,
                job_id=job.id,
                payload=PreRegisterIn(
                    request_id=req_id,
                    current_step_key="flash",
                    min_critical_section_seconds=1,
                ),
            )
            activate_permit_sync(
                db,
                job_id=job.id,
                host_id=host.id,
                payload=ActivatePermitIn(request_id=req_id),
            )
            abort_plan_run(run.id, db=db, reason="u12-neg-abort", force=False)
            db.commit()

        with SessionLocal() as db:
            h = db.get(Host, host.id)
            r = db.get(PlanRun, run.id)
            j = db.get(JobInstance, job.id)
            assert h is not None and r is not None and j is not None
            if mutated_field == "boot_id":
                h.boot_id = f"rebooted-{uuid4().hex[:6]}"
            else:
                h.last_agent_instance_id = f"restarted-{uuid4().hex[:6]}"
            ctx = dict(r.run_context or {})
            abort_req = dict(ctx.get("abort_requested") or {})
            abort_req["at"] = (_fresh_now() - timedelta(seconds=95)).isoformat()
            ctx["abort_requested"] = abort_req
            r.run_context = ctx
            flag_modified(r, "run_context")
            db.commit()

            now = _fresh_now()
            assert guard_owner_valid(db, j, now, j.finishing_guard) is False
            assert job_guard_deadline(db, j, now, read_only=True) is None
            assert (
                project_job_finishing(
                    j,
                    now=now,
                    db=db,
                    run_context=r.run_context,
                    compute_deadline=True,
                    host_status=h.status,
                    host_last_heartbeat=h.last_heartbeat,
                )
                is None
            )

        reaped_count, items = asyncio.run(_run_abort_reaper_once())
        assert reaped_count >= 1
        assert any(it.get("job_id") == job.id for it in items)
        with SessionLocal() as db:
            after = db.get(JobInstance, job.id)
            assert after is not None
            assert after.status == JobStatus.UNKNOWN.value

    def test_pre_register_rejects_incomplete_or_mismatched_ownership(self, db_session):
        job_mismatch, _run, _host, _dev, _lease = _seed_atomic_job(
            db_session,
            lease_agent_instance_id="stale-agent-instance",
        )
        with SessionLocal() as db:
            with pytest.raises(FinishingGuardError) as exc:
                pre_register_atomic_commit_sync(
                    db,
                    job_id=job_mismatch.id,
                    payload=PreRegisterIn(
                        request_id="u12-mismatch",
                        current_step_key="flash",
                        min_critical_section_seconds=1,
                    ),
                )
            assert exc.value.code == "lease_ownership_mismatch"

        job_incomplete, _run2, host2, _dev2, _lease2 = _seed_atomic_job(db_session)
        with SessionLocal() as db:
            h = db.get(Host, host2.id)
            assert h is not None
            h.last_agent_instance_id = ""
            db.commit()
            with pytest.raises(FinishingGuardError) as exc2:
                pre_register_atomic_commit_sync(
                    db,
                    job_id=job_incomplete.id,
                    payload=PreRegisterIn(
                        request_id="u12-incomplete",
                        current_step_key="flash",
                        min_critical_section_seconds=1,
                        client_boot_id=host2.boot_id or "",
                    ),
                )
            assert exc2.value.code == "host_ownership_incomplete"

    def test_admission_close_and_open_routes_and_pre_register_gate(
        self, client, admin_headers, auth_headers, db_session,
    ):
        """C17.4: /admission/close -> pre_register blocked -> /admission/open -> pre_register succeeds."""
        job, _run, host, _dev, lease = _seed_atomic_job(db_session, adb_connected=False)

        denied = client.post(
            "/api/v1/finishing-guard/admission/open",
            headers=auth_headers,
        )
        assert denied.status_code == 403

        res_close = client.post(
            "/api/v1/finishing-guard/admission/close",
            headers=admin_headers,
        )
        assert res_close.status_code == 200
        assert res_close.json()["data"]["admission_open"] is False

        with SessionLocal() as db:
            with pytest.raises(FinishingGuardError) as exc:
                pre_register_atomic_commit_sync(
                    db,
                    job_id=job.id,
                    payload=PreRegisterIn(
                        request_id="u12-closed",
                        current_step_key="flash",
                        min_critical_section_seconds=1,
                    ),
                )
            assert exc.value.code == "admission_closed"

        res_open = client.post(
            "/api/v1/finishing-guard/admission/open",
            headers=admin_headers,
        )
        assert res_open.status_code == 200
        assert res_open.json()["data"]["admission_open"] is True
        assert "active_guards" in res_open.json()["data"]

        with SessionLocal() as db:
            out = pre_register_atomic_commit_sync(
                db,
                job_id=job.id,
                payload=PreRegisterIn(
                    request_id="u12-reopened",
                    current_step_key="flash",
                    min_critical_section_seconds=1,
                    client_boot_id=host.boot_id or "",
                ),
            )
            db.commit()
            assert out["status"] == "pre_registered"
            guard = out["finishing_guard"]
            assert guard["fencing_token"] == lease.fencing_token
            assert guard["agent_instance_id"] == host.last_agent_instance_id
            assert guard["boot_id"] == host.boot_id
