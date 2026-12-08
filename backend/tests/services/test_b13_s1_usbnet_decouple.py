"""B13 S1 PG-backed tests: poolless usb_net in-plan, auto teardown, manual ownership & pre-flash clear."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy.exc import IntegrityError

import backend.core.admission_queue as admission_queue
from backend.agent.contracts.pipeline_validator import validate_pipeline_def
from backend.core.database import AsyncSessionLocal, async_engine
from backend.core.settings.network_supply import reset_network_supply_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import (
    DeviceStatus,
    HostStatus,
    JobStatus,
    PlanRunStatus,
)
from backend.models.host import Device, Host, HostCapabilityPolicy
from backend.models.job import JobInstance, StepTrace
from backend.models.network_session import DeviceNetworkSession
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRunHost
from backend.models.resource_pool import ResourceAllocation, ResourcePool
from backend.models.script import Script
from backend.services.agent_claim import ClaimRequest, claim_agent_jobs
from backend.services.device_return import (
    apply_discharge_sync,
    handle_job_lease_release_sync,
    verify_job_results,
)
from backend.services.disarm_derive import derive_disarm_results_from_traces
from backend.services.errors import BadRequest, Conflict
from backend.services.network_grant import verify_usbnet_grant
from backend.services.network_return import (
    audit_override_network_session_sync,
    pending_manual_network_releases_for_host_sync,
    report_manual_network_release_sync,
    request_manual_network_release_sync,
)
from backend.services.network_supply import (
    finalize_manual_usbnet_enable_sync,
    list_network_sessions_sync,
    renew_manual_network_session_sync,
    renew_usbnet_grant_sync,
    reserve_manual_usbnet_session_sync,
)
from backend.services.plan_dispatcher_core import build_lifecycle_from_snapshot
from backend.services.plan_dispatcher_sync import (
    AllocationError,
    materialize_jobs_and_allocations,
    prepare_plan_run,
)
from backend.services.plan_wifi import require_network_pool_matches_plan
from backend.services.precheck.scripts import expected_scripts_for_run
from backend.services.resource_pool import current_host_usbnet_device_sets_sync


@pytest.fixture()
def ed25519_keypair(monkeypatch):
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    monkeypatch.setenv("STP_USBNET_GRANT_TTL_SECONDS", "900")
    reset_network_supply_settings_cache()
    yield priv, pub
    reset_network_supply_settings_cache()


@pytest.fixture()
def admission_ready(monkeypatch):
    monkeypatch.setenv("STP_PLAN_ADMISSION_QUEUE_ENABLED", "1")
    admission_queue.mark_queue_pump_ready(True)
    yield
    admission_queue.mark_queue_pump_ready(False)


def _ensure_script(db, name: str, version: str = "1.0.0", default_params: dict | None = None) -> Script:
    existing = db.query(Script).filter_by(name=name, version=version).first()
    if existing is not None:
        return existing
    s = Script(
        name=name,
        version=version,
        script_type="python",
        category="network",
        content_sha256="a" * 64,
        nfs_path=f"{name}/{version}",
        is_active=True,
        default_params=default_params or {},
        param_schema={},
    )
    db.add(s)
    db.flush()
    return s


def _make_host(db, host_id: str, *, usbnet: bool = True, usbnet_max_devices: int = 4) -> Host:
    host = Host(
        id=host_id,
        name=host_id,
        hostname=host_id,
        ip="10.210.0.10",
        status=HostStatus.ONLINE.value,
        last_heartbeat=datetime.now(timezone.utc),
        agent_capabilities=["usb_net"] if usbnet else [],
        usbnet_max_devices=usbnet_max_devices,
    )
    db.add(host)
    db.flush()
    if usbnet:
        db.add(HostCapabilityPolicy(host_id=host.id, capability_id="usb_net", target_state="enabled"))
        db.flush()
    return host


def _make_device(db, host_id: str, serial: str, *, usb_devpath: str = "1-2.1") -> Device:
    dev = Device(
        serial=serial,
        host_id=host_id,
        status=DeviceStatus.ONLINE.value,
        adb_connected=True,
        adb_state="device",
        extra={"usb_devpath": usb_devpath},
    )
    db.add(dev)
    db.flush()
    return dev


def _make_plan(db, name: str, steps: list[tuple[str, str, str, dict]]) -> Plan:
    plan = Plan(name=name)
    db.add(plan)
    db.flush()
    for idx, (stage, key, script_name, params) in enumerate(steps):
        _ensure_script(db, script_name)
        db.add(
            PlanStep(
                plan_id=plan.id,
                step_key=key,
                script_name=script_name,
                script_version="1.0.0",
                stage=stage,
                sort_order=idx,
                params=params,
                enabled=True,
            )
        )
    db.flush()
    return plan


def _confirmed_usbnet_entry() -> dict:
    return {
        "result": "confirmed",
        "step_id": "auto_usbnet_teardown",
        "exit_code": 0,
        "evidence": _confirmed_usbnet_evidence(),
    }


def _confirmed_usbnet_evidence() -> dict:
    return {
        "mode": "disarm",
        "success": True,
        "readback": "clear",
        "kind": "ok",
        "device_usb_state": "adb",
        "host_bridge_detached": True,
        "script_name": "teardown_network",
        "script_version": "1.0.0",
    }


def _run_claim_sync(host_id: str) -> list:
    async def _claim():
        try:
            async with AsyncSessionLocal() as adb:
                return await claim_agent_jobs(
                    adb,
                    ClaimRequest(host_id=host_id, agent_instance_id=f"agent-{host_id}", capacity=10),
                )
        finally:
            await async_engine.dispose()

    return asyncio.run(_claim())


def test_s1_pg_constraints_poolless_and_leaseless_usbnet(db_session):
    host = _make_host(db_session, "host-s1-ck")
    dev1 = _make_device(db_session, host.id, "SN-S1-CK-1")
    dev2 = _make_device(db_session, host.id, "SN-S1-CK-2", usb_devpath="1-2.2")

    # 1. Poolless + leaseless + no-TTL manual usb_net passes all PG CHECK constraints
    manual_usb = DeviceNetworkSession(
        device_id=dev1.id,
        host_id=host.id,
        resource_pool_id=None,
        resource_type="usb_net",
        egress="direct",
        source="manual",
        plan_run_id=None,
        job_instance_id=None,
        lease_id=None,
        generation=1,
        status="ACTIVE",
        usb_devpath="1-2.1",
        expires_at=None,
    )
    db_session.add(manual_usb)
    db_session.flush()

    # 2. wifi with resource_pool_id=None is rejected by ck_device_network_session_pool_by_type
    bad_wifi = DeviceNetworkSession(
        device_id=dev2.id,
        host_id=host.id,
        resource_pool_id=None,
        resource_type="wifi",
        egress="direct",
        source="manual",
        plan_run_id=None,
        job_instance_id=None,
        lease_id=None,
        generation=1,
        status="ACTIVE",
        expires_at=datetime.now(timezone.utc),
    )
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(bad_wifi)
            db_session.flush()

    # 3. manual usb_net still contributes to per-host usb_net hard cap when pool_id is None
    host_sets, pool_sets = current_host_usbnet_device_sets_sync(db_session, [host.id])
    assert dev1.id in host_sets[host.id]
    assert pool_sets == {}


def test_s1_in_plan_poolless_usbnet_auto_teardown_and_claim(
    client, db_session, admin_headers, ed25519_keypair, admission_ready
):
    _, pub = ed25519_keypair
    host = _make_host(db_session, "host-s1-plan", usbnet=True, usbnet_max_devices=2)
    d1 = _make_device(db_session, host.id, "SN-S1-P-1", usb_devpath="1-3.1")
    d2 = _make_device(db_session, host.id, "SN-S1-P-2", usb_devpath="1-3.2")
    _ensure_script(db_session, "setup_network")
    _ensure_script(db_session, "teardown_network", default_params={"wait_device_online_seconds": 60})
    _ensure_script(db_session, "noop_work")
    db_session.commit()

    # 1. Plan save with ONLY init setup_network (no manual teardown_network) succeeds
    r_create = client.post(
        "/api/v1/plans",
        json={
            "name": "s1-poolless-usbnet-plan",
            "specialty_key": "ops",
            "steps": [
                {
                    "step_key": "net_in",
                    "script_name": "setup_network",
                    "script_version": "1.0.0",
                    "stage": "init",
                    "sort_order": 0,
                    "params": {"required": True, "required_type": "usb_net"},
                },
                {
                    "step_key": "work",
                    "script_name": "noop_work",
                    "script_version": "1.0.0",
                    "stage": "init",
                    "sort_order": 1,
                    "params": {},
                },
            ],
        },
        headers=admin_headers,
    )
    assert r_create.status_code in (200, 201), r_create.text
    plan_id = r_create.json()["data"]["id"]

    # 2. Preview & Run WITHOUT network_pool_id succeed (usb_net decoupled from pools)
    r_prev = client.post(
        f"/api/v1/plans/{plan_id}/run/preview",
        json={"device_ids": [d1.id, d2.id]},
        headers=admin_headers,
    )
    assert r_prev.status_code == 200, r_prev.text
    fp = r_prev.json()["data"]["confirmation_fingerprint"]

    r_run = client.post(
        f"/api/v1/plans/{plan_id}/run",
        json={"device_ids": [d1.id, d2.id], "confirmation_fingerprint": fp},
        headers=admin_headers,
    )
    assert r_run.status_code in (200, 201), r_run.text
    pr_id = r_run.json()["data"]["id"]

    # 3. Pure wifi required plan without pool_id still raises NETWORK_POOL_REQUIRED
    wifi_only = _make_plan(
        db_session,
        "s1-wifi-only",
        [("init", "net_in", "setup_network", {"required": True, "required_type": "wifi"})],
    )
    db_session.commit()
    with pytest.raises(BadRequest) as exc_info:
        require_network_pool_matches_plan(db_session, wifi_only.id, None)
    assert exc_info.value.detail["code"] == "NETWORK_POOL_REQUIRED"

    # 4. expected_scripts_for_run freezes teardown_network alongside plan_snapshot steps
    db_session.expire_all()
    from backend.models.plan_run import PlanRun

    pr = db_session.get(PlanRun, pr_id)
    expected_names = {entry["name"] for entry in expected_scripts_for_run(pr, db_session)}
    assert {"setup_network", "noop_work", "teardown_network"}.issubset(expected_names)

    # 5. Materialize transitions PlanRun -> RUNNING, creates poolless sessions & auto teardown_network
    pr.status = PlanRunStatus.RUNNING.value
    for row in db_session.query(PlanRunHost).filter_by(plan_run_id=pr.id).all():
        row.status = "RUNNING"
    lifecycle = build_lifecycle_from_snapshot(pr.plan_snapshot)
    pairs = materialize_jobs_and_allocations(
        db_session,
        pr,
        lifecycle,
        [d1.id, d2.id],
        {d1.id: host.id, d2.id: host.id},
    )
    db_session.commit()
    assert len(pairs) == 2

    # No ResourceAllocation created; RESERVED job sessions have resource_pool_id=None;
    # pipeline_def.lifecycle.teardown automatically includes teardown_network(mode='disarm').
    assert db_session.query(ResourceAllocation).filter(ResourceAllocation.job_instance_id.in_(pairs)).count() == 0
    for jid, _did in pairs.items():
        job = db_session.get(JobInstance, jid)
        ok_valid, errs = validate_pipeline_def(job.pipeline_def)
        assert ok_valid, errs
        td_steps = job.pipeline_def["lifecycle"]["teardown"]
        assert any(
            s["action"] == "script:teardown_network" and s["params"].get("mode") == "disarm"
            for s in td_steps
        )
        init_net = next(s for s in job.pipeline_def["lifecycle"]["init"] if s["action"] == "script:setup_network")
        assert init_net["params"]["resource_type"] == "usb_net"
        assert init_net["params"]["egress"] == "direct"
        sess = db_session.query(DeviceNetworkSession).filter_by(job_instance_id=jid).one()
        assert sess.resource_pool_id is None
        assert sess.resource_type == "usb_net"
        assert sess.source == "job"
        assert sess.status == "RESERVED"

    # 6. Host usbnet_max_devices cap blocks a 3rd device during materialize
    d3 = _make_device(db_session, host.id, "SN-S1-P-3", usb_devpath="1-3.3")
    pr2 = prepare_plan_run(plan_id, [d3.id], "pytest", db_session)
    with pytest.raises(AllocationError):
        materialize_jobs_and_allocations(
            db_session,
            pr2,
            build_lifecycle_from_snapshot(pr2.plan_snapshot),
            [d3.id],
            {d3.id: host.id},
        )
    db_session.rollback()

    # 7. Claim binds lease, transitions RESERVED -> PROVISIONING, and returns signed usbnet_grant
    claimed = _run_claim_sync(host.id)
    assert len(claimed) == 2
    for job_out in claimed:
        ns = job_out.network_session
        assert ns is not None
        assert ns["resource_pool_id"] is None
        assert ns["resource_type"] == "usb_net"
        assert ns["source"] == "job"
        payload = verify_usbnet_grant(ns["usbnet_grant"], pub, now_ts=int(time.time()))
        assert payload["session_id"] == str(ns["session_id"])


def test_s1_manual_usbnet_reuse_preservation_and_incompatibility(
    db_session, ed25519_keypair, admission_ready
):
    _, pub = ed25519_keypair
    host = _make_host(db_session, "host-s1-man", usbnet=True, usbnet_max_devices=4)
    d_manual = _make_device(db_session, host.id, "SN-S1-MAN-1", usb_devpath="1-4.1")
    d_fresh = _make_device(db_session, host.id, "SN-S1-FRESH-2", usb_devpath="1-4.2")
    _ensure_script(db_session, "setup_network")
    _ensure_script(db_session, "teardown_network")
    _ensure_script(db_session, "adb_work")
    db_session.commit()

    # 1. Reserve & finalize leaseless manual usb_net (no DeviceLease, expires_at=None)
    res = reserve_manual_usbnet_session_sync(db_session, device_id=d_manual.id, admin_username="op")
    assert res["already_enabled"] is False
    sess_id = res["session"]["id"]
    gen = res["session"]["generation"]
    assert res["session"]["resource_pool_id"] is None
    assert res["session"]["lease_id"] is None
    assert res["session"]["expires_at"] is None
    verify_usbnet_grant(res["session"]["usbnet_grant"], pub, now_ts=int(time.time()))
    assert db_session.query(DeviceLease).filter_by(device_id=d_manual.id).count() == 0

    fin = finalize_manual_usbnet_enable_sync(
        db_session,
        session_id=sess_id,
        host_id=host.id,
        generation=gen,
        success=True,
        assigned_ip="10.200.0.2",
        prior_network_snapshot={"wifi_on": "1"},
    )
    assert fin["status"] == "ACTIVE"

    # Idempotent reserve returns already_enabled=True; TTL renew rejects SESSION_HAS_NO_TTL; grant renew works
    res2 = reserve_manual_usbnet_session_sync(db_session, device_id=d_manual.id, admin_username="op")
    assert res2["already_enabled"] is True
    with pytest.raises(BadRequest) as ttl_exc:
        renew_manual_network_session_sync(
            db_session, session_id=sess_id, extend_seconds=600, admin_username="op"
        )
    assert ttl_exc.value.detail["code"] == "SESSION_HAS_NO_TTL"

    renewed = renew_usbnet_grant_sync(
        db_session, session_id=sess_id, host_id=host.id, generation=gen, usb_devpath="1-4.1"
    )
    verify_usbnet_grant(renewed["usbnet_grant"], pub, now_ts=renewed["iat"])
    listed = list_network_sessions_sync(db_session, host_id=host.id)
    assert any(row["id"] == sess_id and row["pool_name"] is None for row in listed)

    # 2. Offline / no-network plan admits, claims, completes, and preserves manual usb_net
    offline_plan = _make_plan(db_session, "s1-offline", [("init", "step1", "adb_work", {})])
    db_session.commit()
    pr_off = prepare_plan_run(offline_plan.id, [d_manual.id], "pytest", db_session)
    pr_off.status = PlanRunStatus.RUNNING.value
    for row in db_session.query(PlanRunHost).filter_by(plan_run_id=pr_off.id).all():
        row.status = "RUNNING"
    off_pairs = materialize_jobs_and_allocations(
        db_session,
        pr_off,
        build_lifecycle_from_snapshot(pr_off.plan_snapshot),
        [d_manual.id],
        {d_manual.id: host.id},
    )
    db_session.commit()

    claimed_off = _run_claim_sync(host.id)
    assert len(claimed_off) == 1
    assert claimed_off[0].network_session is None

    # Active manual release with require_idle_device=True fails DEVICE_IN_USE while job runs
    with pytest.raises(Conflict) as in_use_exc:
        request_manual_network_release_sync(
            db_session, session_id=sess_id, admin_username="op", require_idle_device=True
        )
    assert in_use_exc.value.detail["code"] == "DEVICE_IN_USE"

    off_job = db_session.get(JobInstance, next(iter(off_pairs)))
    off_job.status = JobStatus.COMPLETED.value
    handle_job_lease_release_sync(db_session, device_id=d_manual.id, job_id=off_job.id, job=off_job)
    db_session.commit()
    db_session.expire_all()
    assert db_session.get(DeviceNetworkSession, sess_id).status == "ACTIVE"

    # 3. Compatible setup_network(usb_net) plan across [d_manual, d_fresh] reuses d_manual & opens d_fresh
    net_plan = _make_plan(
        db_session,
        "s1-compat-net",
        [
            ("init", "net_in", "setup_network", {"required": True, "required_type": "usb_net"}),
            ("init", "work", "adb_work", {}),
        ],
    )
    db_session.commit()
    pr_mix = prepare_plan_run(net_plan.id, [d_manual.id, d_fresh.id], "pytest", db_session)
    pr_mix.status = PlanRunStatus.RUNNING.value
    for row in db_session.query(PlanRunHost).filter_by(plan_run_id=pr_mix.id).all():
        row.status = "RUNNING"
    mix_pairs = materialize_jobs_and_allocations(
        db_session,
        pr_mix,
        build_lifecycle_from_snapshot(pr_mix.plan_snapshot),
        [d_manual.id, d_fresh.id],
        {d_manual.id: host.id, d_fresh.id: host.id},
    )
    db_session.commit()

    jid_manual = next(j for j, d in mix_pairs.items() if d == d_manual.id)
    jid_fresh = next(j for j, d in mix_pairs.items() if d == d_fresh.id)
    assert db_session.query(DeviceNetworkSession).filter_by(job_instance_id=jid_manual).count() == 0
    assert db_session.query(DeviceNetworkSession).filter_by(job_instance_id=jid_fresh).count() == 1
    assert db_session.get(JobInstance, jid_manual).pipeline_def["lifecycle"]["teardown"] == []
    assert any(
        s["action"] == "script:teardown_network"
        for s in db_session.get(JobInstance, jid_fresh).pipeline_def["lifecycle"]["teardown"]
    )

    claimed_mix = {j.device_id: j for j in _run_claim_sync(host.id)}
    assert claimed_mix[d_manual.id].network_session["reused_manual"] is True
    assert claimed_mix[d_manual.id].network_session["session_id"] == sess_id
    assert claimed_mix[d_fresh.id].network_session["source"] == "job"

    # Completing d_manual's compatible job keeps manual usb_net ACTIVE; d_fresh tears down on disarm confirm
    jm = db_session.get(JobInstance, jid_manual)
    jm.status = JobStatus.COMPLETED.value
    handle_job_lease_release_sync(db_session, device_id=d_manual.id, job_id=jm.id, job=jm)
    jf = db_session.get(JobInstance, jid_fresh)
    jf.status = JobStatus.COMPLETED.value
    jf.disarm_results = {"usb_net": _confirmed_usbnet_entry()}
    handle_job_lease_release_sync(db_session, device_id=d_fresh.id, job_id=jf.id, job=jf)
    db_session.commit()
    db_session.expire_all()
    assert db_session.get(DeviceNetworkSession, sess_id).status == "ACTIVE"
    fresh_sess = db_session.query(DeviceNetworkSession).filter_by(job_instance_id=jid_fresh).one()
    assert fresh_sess.status == "RELEASED"
    assert fresh_sess.release_reason == "teardown_confirmed"

    # 4. Incompatible wifi-only plan still queues/blocks d_manual with active_network_session
    wifi_pool = ResourcePool(
        name="s1-wifi-p",
        resource_type="wifi",
        config={"egress": "direct", "ssid": "LabS1", "password": "pw"},
        max_concurrent_devices=4,
        is_active=True,
    )
    db_session.add(wifi_pool)
    wifi_plan = _make_plan(db_session, "s1-incompat-wifi", [("init", "cw", "connect_wifi", {})])
    db_session.commit()
    pr_wifi = prepare_plan_run(
        wifi_plan.id,
        [d_manual.id],
        "pytest",
        db_session,
        run_context={"network_pool_id": wifi_pool.id},
    )
    assert pr_wifi.queue_reason == "DEVICE_BUSY"
    blockers = (pr_wifi.run_context or {}).get("queue_blockers") or []
    assert blockers and blockers[0]["reason"] == "active_network_session"


def test_s1_flash_plan_pre_clear_and_leaseless_debt_recovery(
    db_session, ed25519_keypair, admission_ready
):
    host = _make_host(db_session, "host-s1-flash", usbnet=True, usbnet_max_devices=4)
    d_flash = _make_device(db_session, host.id, "SN-S1-FL-1", usb_devpath="1-5.1")
    d_debt = _make_device(db_session, host.id, "SN-S1-DB-2", usb_devpath="1-5.2")
    _ensure_script(db_session, "flash_firmware")
    db_session.commit()

    # 1. Pre-flash clear flow on manual ACTIVE usb_net
    res = reserve_manual_usbnet_session_sync(db_session, device_id=d_flash.id, admin_username="op")
    sess_id = res["session"]["id"]
    gen = res["session"]["generation"]
    finalize_manual_usbnet_enable_sync(
        db_session, session_id=sess_id, host_id=host.id, generation=gen, success=True
    )

    flash_plan = _make_plan(db_session, "s1-flash", [("init", "fl", "flash_firmware", {"atomic_group": "g1"})])
    db_session.commit()
    pr_fl = prepare_plan_run(flash_plan.id, [d_flash.id], "pytest", db_session)
    assert pr_fl.queue_reason is None  # not blocked by active_network_session
    pr_fl.status = PlanRunStatus.RUNNING.value
    for row in db_session.query(PlanRunHost).filter_by(plan_run_id=pr_fl.id).all():
        row.status = "RUNNING"
    materialize_jobs_and_allocations(
        db_session,
        pr_fl,
        build_lifecycle_from_snapshot(pr_fl.plan_snapshot),
        [d_flash.id],
        {d_flash.id: host.id},
    )
    db_session.commit()

    # First claim defers flash job & transitions manual usb_net -> RELEASING(pre_flash_cleared target)
    assert _run_claim_sync(host.id) == []
    db_session.expire_all()
    sess = db_session.get(DeviceNetworkSession, sess_id)
    assert sess.status == "RELEASING"

    # Heartbeat picks up leaseless RELEASING manual usb_net release directive
    hb_releases = pending_manual_network_releases_for_host_sync(db_session, host.id)
    assert [r["session_id"] for r in hb_releases] == [sess_id]

    # Confirmed release sets release_reason='pre_flash_cleared', freeing next claim poll for flash job
    rel_out = report_manual_network_release_sync(
        db_session,
        session_id=sess_id,
        host_id=host.id,
        generation=gen,
        confirmed=True,
        evidence=_confirmed_usbnet_evidence(),
    )
    assert rel_out["status"] == "RELEASED"
    assert rel_out["release_reason"] == "pre_flash_cleared"

    claimed_after = _run_claim_sync(host.id)
    assert len(claimed_after) == 1
    assert claimed_after[0].device_id == d_flash.id

    # 2. Leaseless manual usb_net unconfirmed release creates debt lease & discharge closes cleanly
    res_d = reserve_manual_usbnet_session_sync(db_session, device_id=d_debt.id, admin_username="op")
    sid_d = res_d["session"]["id"]
    gen_d = res_d["session"]["generation"]
    finalize_manual_usbnet_enable_sync(
        db_session, session_id=sid_d, host_id=host.id, generation=gen_d, success=True
    )
    request_manual_network_release_sync(
        db_session, session_id=sid_d, admin_username="op", require_idle_device=True
    )
    fail_out = report_manual_network_release_sync(
        db_session,
        session_id=sid_d,
        host_id=host.id,
        generation=gen_d,
        confirmed=False,
        error_message="unplugged during manual close",
    )
    assert fail_out["status"] == "RELEASE_FAILED"
    assert fail_out["converted_to_debt"] is True
    assert fail_out["fencing_token"] == f"{d_debt.id}:{gen_d + 1}"
    assert db_session.query(DeviceReturnDebt).filter_by(device_id=d_debt.id, state="open").count() == 1

    dis = apply_discharge_sync(
        db_session,
        device_id=d_debt.id,
        fencing_token=fail_out["fencing_token"],
        family_results={"usb_net": _confirmed_usbnet_entry()},
    )
    db_session.commit()
    assert dis["ok"] is True
    assert dis["debt_lease_released"] is True
    db_session.expire_all()
    sess_d = db_session.get(DeviceNetworkSession, sid_d)
    assert sess_d.status == "RELEASED"
    assert sess_d.release_reason == "debt_discharged"

    # 3. Audit-override also handles leaseless active/releasing manual usb_net cleanly
    res_ov = reserve_manual_usbnet_session_sync(db_session, device_id=d_debt.id, admin_username="op")
    ov = audit_override_network_session_sync(
        db_session,
        session_id=res_ov["session"]["id"],
        reason_category="cable_removed",
        evidence_ref="manual check",
        admin_username="op",
    )
    assert ov["session"]["status"] == "RELEASED"
    assert ov["session"]["release_reason"] == "manual_override"
    assert ov["session"]["pool_name"] is None
    assert ov["usbnet_revoke_directive"] is not None


def test_s1_skipped_reused_manual_setup_network_trace_does_not_open_usbnet_debt(
    db_session, ed25519_keypair, admission_ready
):
    """Skipped setup_network (reused_manual_usb_net) must not derive usb_net debt or release manual session."""
    host = _make_host(db_session, "host-s1-skip", usbnet=True, usbnet_max_devices=4)
    dev = _make_device(db_session, host.id, "SN-S1-SKIP-1", usb_devpath="1-5.3")
    _ensure_script(db_session, "setup_network", default_params={})
    _ensure_script(db_session, "teardown_network", default_params={"mode": "disarm"})
    _ensure_script(db_session, "noop")
    db_session.commit()

    res = reserve_manual_usbnet_session_sync(db_session, device_id=dev.id, admin_username="op")
    sess_id = res["session"]["id"]
    finalize_manual_usbnet_enable_sync(
        db_session,
        session_id=sess_id,
        host_id=host.id,
        generation=res["session"]["generation"],
        success=True,
    )

    plan = _make_plan(
        db_session,
        "s1-skip-reuse-plan",
        [
            ("init", "setup_network", "setup_network", {"required": True, "required_type": "usb_net"}),
            ("patrol", "noop", "noop", {}),
        ],
    )
    plan.patrol_interval_seconds = 10
    db_session.commit()

    pr = prepare_plan_run(plan.id, [dev.id], "pytest", db_session)
    pr.status = PlanRunStatus.RUNNING.value
    for row in db_session.query(PlanRunHost).filter_by(plan_run_id=pr.id).all():
        row.status = "RUNNING"
    pairs = materialize_jobs_and_allocations(
        db_session,
        pr,
        build_lifecycle_from_snapshot(pr.plan_snapshot),
        [dev.id],
        {dev.id: host.id},
    )
    job_id = next(iter(pairs))
    db_session.add(
        StepTrace(
            job_id=job_id,
            step_id="setup_network",
            stage="init",
            event_type="COMPLETED",
            status="SKIPPED",
            output="reused_manual_usb_net",
            original_ts=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    job = db_session.get(JobInstance, job_id)
    traces = db_session.query(StepTrace).filter_by(job_id=job_id).all()
    derived = derive_disarm_results_from_traces(job.pipeline_def, traces)
    assert "usb_net" not in derived

    verified = verify_job_results(db_session, job, {}, derived, token_valid=True)
    assert "usb_net" not in verified

    # Even if a legacy placeholder {"usb_net": {"result": "not_executed", "step_id": ""}}
    # is present without any job usb_net session, it must not open a usb_net debt.
    job.disarm_results = {"usb_net": {"result": "not_executed", "step_id": "", "exit_code": None}}
    job.status = JobStatus.COMPLETED.value
    handle_job_lease_release_sync(db_session, device_id=dev.id, job_id=job.id, job=job)
    db_session.commit()
    db_session.expire_all()

    assert db_session.query(DeviceReturnDebt).filter_by(device_id=dev.id, family="usb_net", state="open").count() == 0
    assert db_session.get(DeviceNetworkSession, sess_id).status == "ACTIVE"
