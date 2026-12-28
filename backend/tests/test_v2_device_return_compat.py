"""#4682 V2-RB-U2: V2 workflow_version==2 device-return compatibility & 8-family alignment."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from backend.agent.contracts.device_return import OBLIGATION_FAMILIES
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import HostStatus, JobStatus, LeaseStatus, LeaseType
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services import device_return as dr

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
IS_PG = TEST_DATABASE_URL.startswith("postgresql")
pytestmark = pytest.mark.skipif(not IS_PG, reason="V2 device-return compat tests require PostgreSQL")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _seed_host_device_plan(db) -> tuple[Host, Device, Plan]:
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
    now = _utc_now()
    suffix = uuid4().hex[:8]
    host = Host(
        id=f"rb-u2-{suffix}",
        hostname=f"rb-u2-{suffix}",
        status=HostStatus.ONLINE.value,
        last_heartbeat=now,
        boot_id=f"boot-{suffix}",
        last_agent_instance_id=f"agent-rb-u2-{suffix}",
        created_at=now,
    )
    device = Device(
        serial=f"RB-U2-{suffix}",
        host_id=host.id,
        platform="UNISOC",
        model="Z2581",
        status="ONLINE",
        tags=[],
        created_at=now,
        last_seen=now,
        lease_generation=1,
    )
    plan = Plan(name=f"rb-u2-{suffix}", description="rb-u2", created_by="test")
    db.add_all([host, device, plan])
    db.flush()
    return host, device, plan


def _seed_job_and_lease(
    db,
    *,
    host: Host,
    device: Device,
    plan: Plan,
    pipeline_def: dict,
    disarm_results: dict | None = None,
    status: str = JobStatus.COMPLETED.value,
    with_lease: bool = True,
) -> tuple[PlanRun, JobInstance, DeviceLease | None]:
    now = _utc_now()
    run = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        plan_snapshot={"name": plan.name, "steps": []},
        run_type="MANUAL",
        triggered_by="test",
    )
    db.add(run)
    db.flush()
    job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=device.id,
        host_id=host.id,
        status=status,
        pipeline_def=pipeline_def,
        started_at=now - timedelta(minutes=5),
        ended_at=now if status in ("COMPLETED", "FAILED", "ABORTED") else None,
        disarm_results=disarm_results,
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
            expires_at=now + timedelta(hours=1),
        )
        db.add(lease)
        db.flush()
    return run, job, lease


def _v2_step(
    *,
    step_id: str,
    action_name: str,
    stage: object = "WORKFLOW_STAGE_POST_5A_DISARM",
    action_kind: object = "ACTION_KIND_SCRIPT",
    action_version: str = "1.0.0",
    action: str | None = None,
    params: dict | None = None,
    include_action: bool = True,
    include_pair: bool = True,
    sort_order: int = 1,
    enabled: bool = True,
) -> dict:
    kind_norm = str(action_kind).upper()
    prefix = "builtin" if kind_norm in ("ACTION_KIND_BUILTIN", "BUILTIN", "1") else "script"
    step: dict = {
        "step_id": step_id,
        "stage": stage,
        "sort_order": sort_order,
        "enabled": enabled,
    }
    if include_pair:
        step["action_kind"] = action_kind
        step["action_name"] = action_name
        step["action_version"] = action_version
    if include_action:
        step["action"] = action or f"{prefix}:{action_name}"
    step["params"] = params if params is not None else {}
    return step


def _v2_pipeline(steps: list[dict]) -> dict:
    return {"workflow_version": 2, "v2_steps": steps}


def test_init_device_return_sync_skips_event_scoped_aging_ddr_for_v1_returned_device(db_session):
    host, device, plan = _seed_host_device_plan(db_session)
    standing_returned = {
        family: {"state": "returned", "source": "job", "updated_at": _utc_now().isoformat()}
        for family, spec in OBLIGATION_FAMILIES.items()
        if spec.get("aggregate_mode") == "standing"
    }
    assert len(standing_returned) == 6
    device.return_state = dict(standing_returned)
    db_session.commit()

    result = dr.init_device_return_sync(db_session, device_id=device.id, dry_run=False)
    db_session.commit()
    db_session.expire_all()

    refreshed = db_session.get(Device, device.id)
    assert "aging-ddr" not in (refreshed.return_state or {})
    assert "aging-ddr" not in (result.get("families") or {})
    assert dr.device_aggregate_return_state(refreshed.return_state) == "returned"
    assert (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, state="open")
        .count()
        == 0
    )
    assert result["status"] == "ok"


V2_FAMILY_CASES = [
    {
        "case_id": "power-cycle-int7-action-only",
        "family": "power-cycle",
        "pipeline": _v2_pipeline(
            [
                _v2_step(
                    step_id="pc-disarm",
                    stage=7,
                    action_name="powercycle_disarm",
                    action_version="1.0.12",
                    action="script:powercycle_disarm",
                    include_pair=False,
                )
            ]
        ),
        "action_name": "powercycle_disarm",
        "action_version": "1.0.12",
    },
    {
        "case_id": "sleep-short-stage-pair-only",
        "family": "sleep",
        "pipeline": _v2_pipeline(
            [
                _v2_step(
                    step_id="sleep-finish",
                    stage="POST_5A_DISARM",
                    action_name="sleep_finish",
                    action_version="1.0.6",
                    include_action=False,
                )
            ]
        ),
        "action_name": "sleep_finish",
        "action_version": "1.0.6",
    },
    {
        "case_id": "mtbf-enum-stage-canonical",
        "family": "mtbf",
        "pipeline": _v2_pipeline(
            [
                _v2_step(
                    step_id="mtbf-finish",
                    stage="WORKFLOW_STAGE_POST_5A_DISARM",
                    action_name="mtbf_finish",
                    action_version="1.6.0",
                )
            ]
        ),
        "action_name": "mtbf_finish",
        "action_version": "1.6.0",
    },
    {
        "case_id": "gpu-int7-canonical",
        "family": "gpu",
        "pipeline": _v2_pipeline(
            [
                _v2_step(
                    step_id="gpu-disarm",
                    stage=7,
                    action_name="gpu_disarm",
                    action_version="1.0.0",
                    params={"obligation_family": "gpu"},
                )
            ]
        ),
        "action_name": "gpu_disarm",
        "action_version": "1.0.0",
    },
    {
        "case_id": "monkey-short-stage",
        "family": "monkey",
        "pipeline": _v2_pipeline(
            [
                _v2_step(
                    step_id="monkey-teardown",
                    stage="POST_5A_DISARM",
                    action_name="monkey_teardown",
                    action_version="1.0.3",
                    action_kind="SCRIPT",
                )
            ]
        ),
        "action_name": "monkey_teardown",
        "action_version": "1.0.3",
    },
    {
        "case_id": "usb-net-enum-stage",
        "family": "usb_net",
        "pipeline": _v2_pipeline(
            [
                _v2_step(
                    step_id="teardown-network",
                    stage="WORKFLOW_STAGE_POST_5A_DISARM",
                    action_name="teardown_network",
                    action_version="1.0.3",
                    action_kind=2,
                )
            ]
        ),
        "action_name": "teardown_network",
        "action_version": "1.0.3",
    },
    {
        "case_id": "aging-ddr-int7",
        "family": "aging-ddr",
        "pipeline": _v2_pipeline(
            [
                _v2_step(
                    step_id="aging-ddr-disarm",
                    stage=7,
                    action_name="aging_ddr_disarm",
                    action_version="1.0.1",
                )
            ]
        ),
        "action_name": "aging_ddr_disarm",
        "action_version": "1.0.1",
    },
    {
        "case_id": "builtin-stop-process",
        "family": "sleep",
        "pipeline": _v2_pipeline(
            [
                _v2_step(
                    step_id="stop-process",
                    stage=7,
                    action_kind="ACTION_KIND_BUILTIN",
                    action_name="stop_process",
                    action_version="",
                    action="builtin:stop_process",
                    params={"obligation_family": "sleep"},
                )
            ]
        ),
        "action_name": "stop_process",
        "action_version": "",
    },
]


@pytest.mark.parametrize(
    "case",
    V2_FAMILY_CASES,
    ids=[c["case_id"] for c in V2_FAMILY_CASES],
)
def test_v2_8_family_5a_failure_builds_debt(db_session, case):
    host, device, plan = _seed_host_device_plan(db_session)
    family = case["family"]
    disarm_results = {
        family: {
            "result": "failed",
            "probe_evidence": "simulated_5a_failure",
            "disarm_action_name": case["action_name"],
            "disarm_action_version": case["action_version"],
        }
    }
    _run, job, _lease = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        pipeline_def=case["pipeline"],
        disarm_results=disarm_results,
    )
    db_session.commit()

    outcome = dr.handle_job_lease_release_sync(
        db_session, device_id=device.id, job_id=job.id, job=job
    )
    db_session.commit()
    db_session.expire_all()

    assert outcome.converted_to_debt is True
    assert outcome.open_debt_count >= 1
    device_after = db_session.get(Device, device.id)
    assert device_after.return_state[family]["state"] == "debt"
    open_debt = (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, family=family, state="open")
        .one()
    )
    assert open_debt.cause == "failed"
    lease_after = (
        db_session.query(DeviceLease)
        .filter_by(device_id=device.id, status=LeaseStatus.ACTIVE.value)
        .one()
    )
    assert lease_after.lease_type == LeaseType.MAINTENANCE.value


def test_v2_flash_integrity_stage1_failure_builds_debt(db_session):
    host, device, plan = _seed_host_device_plan(db_session)
    pipeline = _v2_pipeline(
        [
            _v2_step(
                step_id="flash-1",
                stage="WORKFLOW_STAGE_FLASH",
                action_name="flash_firmware",
                action_version="1.0.5",
                include_pair=False,
            )
        ]
    )
    disarm_results = {
        "flash_integrity": {
            "result": "failed",
            "probe_evidence": "flash_step_failed",
        }
    }
    _run, job, _lease = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        pipeline_def=pipeline,
        disarm_results=disarm_results,
    )
    db_session.commit()

    outcome = dr.handle_job_lease_release_sync(
        db_session, device_id=device.id, job_id=job.id, job=job
    )
    db_session.commit()
    db_session.expire_all()

    assert outcome.converted_to_debt is True
    device_after = db_session.get(Device, device.id)
    assert device_after.return_state["flash_integrity"]["state"] == "debt"
    assert (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, family="flash_integrity", state="open")
        .count()
        == 1
    )


V2_LEGACY_FINISH_CASES = [
    ("power-cycle", "powercycle_finish", "1.0.5"),
    ("gpu", "gpu_finish", "1.0.8"),
    ("aging-ddr", "aging_ddr_finish", "1.0.1"),
]


@pytest.mark.parametrize("family,finish_script,version", V2_LEGACY_FINISH_CASES)
def test_v2_legacy_unsplit_finish_failure_does_not_build_debt(
    db_session, family, finish_script, version
):
    host, device, plan = _seed_host_device_plan(db_session)
    pipeline = _v2_pipeline(
        [
            _v2_step(
                step_id=finish_script,
                stage="WORKFLOW_STAGE_POST_5A_DISARM",
                action_name=finish_script,
                action_version=version,
            )
        ]
    )
    disarm_results = {
        family: {
            "result": "failed",
            "disarm_action_name": finish_script,
            "disarm_action_version": version,
        }
    }
    _run, job, _lease = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        pipeline_def=pipeline,
        disarm_results=disarm_results,
    )
    db_session.commit()

    outcome = dr.handle_job_lease_release_sync(
        db_session, device_id=device.id, job_id=job.id, job=job
    )
    db_session.commit()
    db_session.expire_all()

    assert outcome.converted_to_debt is False
    assert outcome.released is True
    assert outcome.open_debt_count == 0
    device_after = db_session.get(Device, device.id)
    assert device_after.return_state[family]["state"] == "unverified"
    assert (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, state="open")
        .count()
        == 0
    )
    lease_after = db_session.get(DeviceLease, _lease.id)
    assert lease_after.status == LeaseStatus.RELEASED.value


V1_STANDING_CASES = [
    ("power-cycle", "powercycle_disarm", "1.0.12", "debt", True),
    ("gpu", "gpu_disarm", "1.0.0", "debt", True),
    ("gpu", "gpu_finish", "1.0.8", "unverified", False),
    ("usb_net", "teardown_network", "1.0.3", "debt", True),
    ("sleep", "sleep_finish", "1.0.6", "unverified", False),
    ("mtbf", "mtbf_finish", "1.6.0", "unverified", False),
    ("monkey", "monkey_teardown", "1.0.3", "unverified", False),
]


@pytest.mark.parametrize(
    "family,script_name,version,expected_state,expect_debt",
    V1_STANDING_CASES,
    ids=[f"{c[0]}-{c[1]}-{c[2]}" for c in V1_STANDING_CASES],
)
def test_v1_standing_six_family_behavior_unchanged(
    db_session, family, script_name, version, expected_state, expect_debt
):
    host, device, plan = _seed_host_device_plan(db_session)
    pipeline_def = {
        "lifecycle": {
            "init": [],
            "teardown": [
                {
                    "step_id": script_name,
                    "action": f"script:{script_name}",
                    "version": version,
                }
            ],
        }
    }
    disarm_results = {
        family: {
            "result": "failed",
            "step_id": script_name,
            "exit_code": 1,
        }
    }
    _run, job, lease = _seed_job_and_lease(
        db_session,
        host=host,
        device=device,
        plan=plan,
        pipeline_def=pipeline_def,
        disarm_results=disarm_results,
    )
    db_session.commit()

    outcome = dr.handle_job_lease_release_sync(
        db_session, device_id=device.id, job_id=job.id, job=job
    )
    db_session.commit()
    db_session.expire_all()

    assert outcome.converted_to_debt is expect_debt
    device_after = db_session.get(Device, device.id)
    assert device_after.return_state[family]["state"] == expected_state
    open_debts = (
        db_session.query(DeviceReturnDebt)
        .filter_by(device_id=device.id, state="open")
        .count()
    )
    assert (open_debts > 0) is expect_debt
    lease_after = db_session.get(DeviceLease, lease.id)
    if expect_debt:
        assert lease_after.lease_type == LeaseType.MAINTENANCE.value
    else:
        assert lease_after.status == LeaseStatus.RELEASED.value
