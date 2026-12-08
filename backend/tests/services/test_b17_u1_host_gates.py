"""B17-U1 PG & RunConsole regression tests (#4392 / ADR-0071).

Covers:
1. Maintenance window periodic renewal, cross-TTL lease keeper, Agent renew endpoint,
   and orphan restart reconciliation.
2. RunConsole cancel()/on_complete() ordering: status & run_key stay active until
   cleanup/rollback completes and maintenance gate is ready to release.
3. Full-entry host_upgrade_gate protection against active source="manual"/"device"
   network sessions across install, flash-prereqs/ensure, hot-update (including
   abort_running_jobs=True BEFORE job abort), and precheck/sync.py.
4. Immediate DB HostCapabilityPolicy ("disabled" / "unconfigured") enforcement
   even with stale Host.agent_capabilities=["usb_net"]: blocks manual supply,
   PlanRun allocation & reused_manual, _bind_network_session_on_claim,
   _recover_unconfirmed_claims, and PROVISIONING manual/device grant renewal,
   while preserving in-flight RUNNING source="job" & ACTIVE manual sessions AND
   never blocking unrelated non-usb_net JobInstances.
5. Maintenance window mutual exclusion for device_usbnet_bulk enable/disable and
   manual usb_net reservation; Host deletion cascading cleanly to policy rows.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from backend.core.agent_secret import get_agent_secret
from backend.core.database import AsyncSessionLocal, SessionLocal, async_engine
from backend.core.settings.network_supply import reset_network_supply_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.enums import (
    DeviceStatus,
    HostStatus,
    JobStatus,
    LeaseStatus,
    LeaseType,
    PlanRunStatus,
)
from backend.models.host import Device, Host, HostCapabilityPolicy
from backend.models.job import JobInstance
from backend.models.network_session import DeviceNetworkSession
from backend.api.routes.dedup import _on_jira_run_complete
from backend.models.jira_run import JiraRun
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunHost
from backend.models.script import Script
from backend.services import run_console as rc_module
from backend.services.agent_claim import ClaimRequest, claim_agent_jobs
from backend.services.device_usbnet_bulk import bulk_manage_device_usbnet
from backend.services.errors import Conflict
from backend.services.network_return import request_manual_network_release_sync
from backend.services.host_maintenance import (
    HostMaintenanceConflict,
    acquire_maintenance_window,
    in_maintenance_window,
    reconcile_orphan_maintenance_window,
    renew_maintenance_window,
    start_maintenance_lease_keeper,
)
from backend.services.host_upgrade_gate import (
    HostHasActiveManualNetworkSessionError,
    begin_host_upgrade,
    end_host_upgrade,
    wrap_runconsole_with_upgrade_gate,
)
from backend.services.network_supply import (
    host_supports_usbnet,
    renew_usbnet_grant_sync,
    reserve_manual_usbnet_session_sync,
)
from backend.services.plan_dispatcher_sync import AllocationError, materialize_jobs_and_allocations
from backend.services.precheck.sync import sync_host_via_hot_update
from backend.services.run_console import RunConsole, RunKeyBusyError


@pytest.fixture()
def ed25519_keypair(monkeypatch):
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    monkeypatch.setenv("STP_USBNET_GRANT_TTL_SECONDS", "900")
    reset_network_supply_settings_cache()
    yield
    reset_network_supply_settings_cache()


def _seed_host_device(
    db,
    *,
    host_id: str,
    serial: str,
    policy_state: str | None = "enabled",
    usb_devpath: str = "1-2.1",
) -> tuple[Host, Device]:
    now = datetime.now(timezone.utc)
    host = Host(
        id=host_id,
        name=host_id,
        hostname=host_id,
        ip=f"10.217.{(abs(hash(host_id)) // 200) % 200}.{(abs(hash(host_id)) % 200) + 10}",
        status=HostStatus.ONLINE.value,
        last_heartbeat=now,
        last_agent_instance_id=f"inst-{host_id}",
        agent_capabilities=["usb_net"],
        usbnet_max_devices=4,
    )
    db.add(host)
    db.flush()
    if policy_state is not None:
        db.add(
            HostCapabilityPolicy(
                host_id=host.id,
                capability_id="usb_net",
                target_state=policy_state,
                convergence_stage="ready" if policy_state == "enabled" else policy_state,
            )
        )
        db.flush()
    dev = Device(
        serial=serial,
        host_id=host.id,
        status=DeviceStatus.ONLINE.value,
        adb_connected=True,
        adb_state="device",
        extra={"usb_devpath": usb_devpath},
    )
    db.add(dev)
    db.flush()
    return host, dev


def _seed_manual_session(
    db,
    *,
    host: Host,
    device: Device,
    source: str = "manual",
    status: str = "ACTIVE",
    resource_type: str = "usb_net",
    generation: int = 1,
) -> DeviceNetworkSession:
    now = datetime.now(timezone.utc)
    sess = DeviceNetworkSession(
        device_id=device.id,
        host_id=host.id,
        resource_pool_id=None if resource_type == "usb_net" else 1,
        resource_type=resource_type,
        egress="direct",
        source=source,
        plan_run_id=None,
        job_instance_id=None,
        lease_id=None,
        generation=generation,
        status=status,
        usb_devpath="1-2.1" if resource_type == "usb_net" else None,
        expires_at=None,
        created_at=now,
        updated_at=now,
    )
    db.add(sess)
    db.flush()
    return sess


def _run_claim_sync(host_id: str) -> list:
    async def _claim():
        try:
            async with AsyncSessionLocal() as adb:
                return await claim_agent_jobs(
                    adb,
                    ClaimRequest(
                        host_id=host_id,
                        agent_instance_id=f"agent-{host_id}",
                        capacity=10,
                        active_job_ids=[],
                    ),
                )
        finally:
            await async_engine.dispose()

    return asyncio.run(_claim())


# ── 1. Maintenance Window Renewal, Keeper, Agent API & Orphan Reconcile ────


def test_maintenance_window_renewal_and_keeper_extends_beyond_ttl(db_session, sample_host):
    now = datetime.now(timezone.utc)
    assert acquire_maintenance_window(db_session, sample_host.id, holder="h-keep", ttl_seconds=10)
    db_session.refresh(sample_host)
    first_until = sample_host.maintenance_until
    assert first_until is not None

    # Wrong holder never extends
    assert renew_maintenance_window(
        db_session, sample_host.id, "wrong-holder", ttl_seconds=60, now=now + timedelta(milliseconds=200),
    ) is False
    db_session.refresh(sample_host)
    assert sample_host.maintenance_until == first_until

    keeper = start_maintenance_lease_keeper(
        host_id=sample_host.id,
        holder="h-keep",
        session_factory=SessionLocal,
        ttl_seconds=60,
        interval_seconds=0.05,
    )
    try:
        deadline = time.time() + 3.0
        extended = False
        while time.time() < deadline:
            db_session.rollback()
            db_session.expire_all()
            h = db_session.get(Host, sample_host.id)
            if h and h.maintenance_until and h.maintenance_until > first_until + timedelta(seconds=10):
                extended = True
                break
            time.sleep(0.05)
        assert extended, "MaintenanceWindowLeaseKeeper should extend maintenance_until"
    finally:
        keeper.stop()
        end_host_upgrade(db_session, sample_host.id, "h-keep")


def test_agent_upgrade_gate_renew_endpoint(client, db_session, sample_host):
    headers = {"X-Agent-Secret": get_agent_secret()}
    assert acquire_maintenance_window(db_session, sample_host.id, holder="ansible-1", ttl_seconds=30)
    db_session.refresh(sample_host)
    initial_until = sample_host.maintenance_until
    assert initial_until is not None

    bad_resp = client.post(
        f"/api/v1/agent/hosts/{sample_host.id}/upgrade-gate/renew",
        json={"holder": "other-holder", "ttl_seconds": 300},
        headers=headers,
    )
    assert bad_resp.status_code == 409

    ok_resp = client.post(
        f"/api/v1/agent/hosts/{sample_host.id}/upgrade-gate/renew",
        json={"holder": "ansible-1", "ttl_seconds": 300},
        headers=headers,
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()["data"]
    assert body["renewed"] is True
    db_session.refresh(sample_host)
    assert sample_host.maintenance_until > initial_until

    end_host_upgrade(db_session, sample_host.id, "ansible-1")


def test_reconcile_orphan_maintenance_window_marks_pending_verify(db_session, sample_host):
    pol = HostCapabilityPolicy(
        host_id=sample_host.id,
        capability_id="usb_net",
        target_state="enabled",
        convergence_stage="in_progress",
    )
    db_session.add(pol)
    db_session.commit()
    # Force-seed orphan holder without triggering unverified takeover check
    sample_host.maintenance_holder = "orphan:1"
    sample_host.maintenance_until = datetime.now(timezone.utc) + timedelta(seconds=120)
    db_session.commit()

    # Holder mismatch must not disturb window or policy
    assert reconcile_orphan_maintenance_window(
        db_session, sample_host.id, "other", remote_verifier=lambda _h: (True, "ok")
    ) is False
    db_session.refresh(sample_host)
    db_session.refresh(pol)
    assert in_maintenance_window(sample_host.maintenance_until)
    assert pol.convergence_stage == "in_progress"

    # Without remote confirmation, orphan reconcile marks pending_verify and refuses release (fail-closed)
    assert reconcile_orphan_maintenance_window(db_session, sample_host.id, "orphan:1") is False
    db_session.refresh(sample_host)
    db_session.refresh(pol)
    assert sample_host.maintenance_holder == "orphan:1"
    assert pol.convergence_stage == "pending_verify"
    assert pol.last_error == "control_plane_restart_orphan"

    # Once remote state is verified clean, reconcile transitions pending_verify and releases lock
    assert reconcile_orphan_maintenance_window(
        db_session, sample_host.id, "orphan:1", remote_verifier=lambda _h: (True, "clean")
    ) is True
    db_session.refresh(sample_host)
    db_session.refresh(pol)
    assert not in_maintenance_window(sample_host.maintenance_until)
    assert sample_host.maintenance_holder == ""
    assert pol.convergence_stage == "failed"


# ── 2. RunConsole cancel() & _finalize() Ordering ──────────────────────────


def test_run_console_cancel_waits_for_on_complete_before_terminal_and_key_release(tmp_path):
    RunConsole._reset_for_tests()
    events: list[tuple] = []
    cleanup_entered = threading.Event()
    cleanup_allow_exit = threading.Event()
    cleanup_order: list[str] = []

    rc = RunConsole.instance().configure(
        log_root=str(tmp_path / "rc"),
        cancel_grace_seconds=0.5,
        emit=lambda ev, data, room: events.append((ev, data, room)),
    )

    def slow_cleanup(_run):
        cleanup_entered.set()
        assert cleanup_allow_exit.wait(timeout=5.0)
        cleanup_order.append("cleaned")

    try:
        run_id = rc.start(
            run_key="b17-cancel-order",
            cmd=[sys.executable, "-c", "import time; time.sleep(30)"],
            label="cancel-order",
            on_complete=slow_cleanup,
        )
        assert rc.cancel(run_id) is True
        assert cleanup_entered.wait(timeout=5.0), "on_complete should begin after process terminates"

        # BEFORE on_complete returns: status MUST still be RUNNING, run_key STILL locked, no terminal status event
        mid_status = rc.status(run_id)
        assert mid_status is not None and mid_status["status"] == "RUNNING"
        with pytest.raises(RunKeyBusyError):
            rc.start(run_key="b17-cancel-order", cmd=[sys.executable, "-c", "print(1)"], label="dup")
        assert not any(
            ev == "console_status" and data.get("status") == "CANCELED"
            for ev, data, _ in events
        )

        # Unblock cleanup -> terminal status & key release happen cleanly AFTER on_complete
        cleanup_allow_exit.set()
        deadline = time.time() + 5.0
        final_status = None
        while time.time() < deadline:
            st = rc.status(run_id)
            if st and st["status"] == "CANCELED":
                final_status = st
                break
            time.sleep(0.02)
        assert final_status is not None
        assert cleanup_order == ["cleaned"]
        run_id2 = rc.start(
            run_key="b17-cancel-order",
            cmd=[sys.executable, "-c", "print('ok')"],
            label="after",
        )
        assert run_id2 != run_id
    finally:
        cleanup_allow_exit.set()
        RunConsole._reset_for_tests()


def test_wrap_runconsole_with_upgrade_gate_releases_only_after_inner_callback(db_session, sample_host):
    holder = "wrap:test:1"
    acquire_maintenance_window(db_session, sample_host.id, holder=holder, ttl_seconds=60)
    observed_in_window: list[bool] = []

    def inner(_run):
        with SessionLocal() as s:
            h = s.get(Host, sample_host.id)
            observed_in_window.append(in_maintenance_window(h.maintenance_until if h else None))

    wrapped, _abort = wrap_runconsole_with_upgrade_gate(
        sample_host.id,
        holder,
        inner,
        session_factory=SessionLocal,
    )
    wrapped(object())
    assert observed_in_window == [True], "gate must remain held while inner on_complete runs"
    db_session.expire_all()
    assert not in_maintenance_window(db_session.get(Host, sample_host.id).maintenance_until)


# ── 3. Full-Entry Gate & Manual Session Protection ─────────────────────────


def test_begin_host_upgrade_abort_true_checks_manual_session_before_aborting_jobs(
    db_session, sample_host, sample_device, sample_running_job
):
    _seed_manual_session(db_session, host=sample_host, device=sample_device, source="manual", status="ACTIVE")
    db_session.commit()

    with pytest.raises(HostHasActiveManualNetworkSessionError):
        begin_host_upgrade(
            db_session,
            sample_host.id,
            holder="hot:abort-manual",
            abort_running_jobs=True,
        )

    db_session.refresh(sample_running_job)
    assert sample_running_job.status == JobStatus.RUNNING.value, "running job must NOT be aborted"
    db_session.refresh(sample_host)
    assert not in_maintenance_window(sample_host.maintenance_until)


def test_install_and_flash_prereqs_block_manual_sessions_and_hold_gate(
    client, admin_headers, db_session, sample_host, sample_device, monkeypatch
):
    monkeypatch.setenv("STP_AGENT_INSTALL_API_URL", "http://127.0.0.1:8000")
    _seed_manual_session(db_session, host=sample_host, device=sample_device, source="manual", status="PROVISIONING")
    db_session.commit()

    with patch("shutil.which", return_value="/usr/bin/ansible-playbook"):
        r_inst = client.post(
            f"/api/v1/hosts/{sample_host.id}/install",
            headers=admin_headers,
        )
        r_flash = client.post(f"/api/v1/hosts/{sample_host.id}/flash-prereqs/ensure", headers=admin_headers)
    assert r_inst.status_code == 409
    assert r_flash.status_code == 409
    assert r_inst.json()["detail"]["code"] == "HOST_HAS_ACTIVE_NETWORK_SESSIONS"
    assert r_flash.json()["detail"]["code"] == "HOST_HAS_ACTIVE_NETWORK_SESSIONS"

    # Release session -> launch succeeds and passes gate_holder; busy/error releases gate
    db_session.query(DeviceNetworkSession).filter_by(device_id=sample_device.id).update({"status": "RELEASED"})
    db_session.commit()

    captured_holders: list[str | None] = []

    def fake_flash_start(host_id, *, initiated_by=None, gate_holder=None):
        captured_holders.append(gate_holder)
        return {"ok": False, "message": "prepare failed"}

    with patch("shutil.which", return_value="/usr/bin/ansible-playbook"), patch(
        "backend.api.routes.hosts.start_ensure_flash_prereqs_runconsole",
        side_effect=fake_flash_start,
    ):
        r_fail = client.post(f"/api/v1/hosts/{sample_host.id}/flash-prereqs/ensure", headers=admin_headers)
    assert r_fail.status_code == 400
    assert len(captured_holders) == 1 and captured_holders[0]
    db_session.refresh(sample_host)
    assert not in_maintenance_window(sample_host.maintenance_until)


def test_precheck_sync_blocks_active_job_and_manual_network_session(db_session, sample_host, sample_device):
    _seed_manual_session(db_session, host=sample_host, device=sample_device, source="manual", status="ACTIVE")
    db_session.commit()

    with patch(
        "backend.services.precheck.sync.resolve_host_ssh_credentials",
        return_value=(type("Creds", (), {"user": "u", "password": "p", "key_path": "", "known_hosts_path": ""})(), False),
    ), patch("backend.services.precheck.sync.execute_hot_update") as hot_mock:
        ok_sync, err = sync_host_via_hot_update(sample_host.id, db_session)

    assert ok_sync is False
    assert err == "host_has_active_manual_network_sessions"
    hot_mock.assert_not_called()
    db_session.refresh(sample_host)
    assert not in_maintenance_window(sample_host.maintenance_until)


# ── 4. Immediate DB Policy Enforcement & Normal Job Isolation ──────────────


@pytest.mark.parametrize("policy_state", ["disabled", "unconfigured", None])
def test_non_enabled_usbnet_policy_blocks_all_new_usbnet_but_allows_normal_jobs(
    db_session, ed25519_keypair, policy_state
):
    host, dev = _seed_host_device(
        db_session,
        host_id=f"h-pol-{policy_state or 'missing'}",
        serial=f"SN-POL-{policy_state or 'missing'}",
        policy_state=policy_state,
    )
    dev_normal = Device(
        serial=f"SN-NORM-{policy_state or 'missing'}",
        host_id=host.id,
        status=DeviceStatus.ONLINE.value,
        adb_connected=True,
        adb_state="device",
    )
    db_session.add(dev_normal)
    db_session.commit()

    assert host_supports_usbnet(host, db=db_session) is False

    # 1) Manual reserve rejected even though heartbeat says ["usb_net"]
    with pytest.raises(Exception) as excinfo:
        reserve_manual_usbnet_session_sync(db_session, device_id=dev.id, admin_username="ops")
    assert "HOST_USBNET_UNSUPPORTED" in str(excinfo.value)

    # 2) Existing ACTIVE manual session cannot be reused by PlanRun dispatch OR agent_claim
    manual_active = _seed_manual_session(db_session, host=host, device=dev, source="manual", status="ACTIVE")
    plan = Plan(name=f"p-usb-{policy_state}")
    db_session.add(plan)
    db_session.flush()
    pr = PlanRun(plan_id=plan.id, status=PlanRunStatus.RUNNING.value, run_type="MANUAL", plan_snapshot={})
    db_session.add(pr)
    db_session.flush()
    lifecycle_usb = {
        "init": [
            {
                "id": "net1",
                "action": "script:setup_network",
                "params": {"resource_type": "usb_net", "egress": "direct", "required": True},
            }
        ],
        "run": [],
        "finally": [],
    }
    with pytest.raises(AllocationError):
        materialize_jobs_and_allocations(
            db_session, pr, lifecycle_usb, [dev.id], {dev.id: host.id},
        )

    # 3) _bind_network_session_on_claim blocks both manual_sess reuse AND RESERVED job session
    job_manual_reuse = JobInstance(
        plan_run_id=pr.id,
        plan_id=plan.id,
        host_id=host.id,
        device_id=dev.id,
        status=JobStatus.PENDING.value,
        pipeline_def={"lifecycle": lifecycle_usb},
    )
    db_session.add(job_manual_reuse)
    # Also a normal non-usb_net job on dev_normal MUST be claimed cleanly!
    normal_plan_run = PlanRun(plan_id=plan.id, status=PlanRunStatus.RUNNING.value, run_type="MANUAL", plan_snapshot={})
    db_session.add(normal_plan_run)
    db_session.flush()
    normal_job = JobInstance(
        plan_run_id=normal_plan_run.id,
        plan_id=plan.id,
        host_id=host.id,
        device_id=dev_normal.id,
        status=JobStatus.PENDING.value,
        pipeline_def={"lifecycle": {"init": [], "run": [{"id": "r1", "action": "script:noop", "params": {}}], "finally": []}},
    )
    db_session.add(normal_job)
    db_session.commit()

    claimed_jobs = _run_claim_sync(host.id)
    claimed_ids = {j.id for j in claimed_jobs}
    assert normal_job.id in claimed_ids, "normal offline job must NOT be blocked by usb_net policy"
    assert job_manual_reuse.id not in claimed_ids, "usb_net manual reuse must be blocked"

    # Also test RESERVED job session blocking
    db_session.expire_all()
    manual_active = db_session.get(DeviceNetworkSession, manual_active.id)
    manual_active.status = "RELEASED"
    reserved_sess = DeviceNetworkSession(
        device_id=dev.id,
        host_id=host.id,
        resource_pool_id=None,
        resource_type="usb_net",
        egress="direct",
        source="job",
        plan_run_id=pr.id,
        job_instance_id=job_manual_reuse.id,
        lease_id=None,
        generation=None,
        status="RESERVED",
        usb_devpath="1-2.1",
    )
    db_session.add(reserved_sess)
    db_session.commit()
    claimed_jobs2 = _run_claim_sync(host.id)
    assert job_manual_reuse.id not in {j.id for j in claimed_jobs2}


def test_grant_renew_and_unconfirmed_claim_recovery_under_disabled_policy(db_session, ed25519_keypair):
    host, dev = _seed_host_device(db_session, host_id="h-renew-rec", serial="SN-RENEW-REC", policy_state="enabled")
    plan = Plan(name="p-renew-rec")
    db_session.add(plan)
    db_session.flush()
    pr = PlanRun(plan_id=plan.id, status=PlanRunStatus.RUNNING.value, run_type="MANUAL", plan_snapshot={})
    db_session.add(pr)
    db_session.flush()
    prh = PlanRunHost(plan_run_id=pr.id, host_id=host.id, status="ACTIVE")
    db_session.add(prh)

    now = datetime.now(timezone.utc)
    # (a) In-flight RUNNING source="job" PROVISIONING session
    job_running = JobInstance(
        plan_run_id=pr.id,
        plan_id=plan.id,
        host_id=host.id,
        device_id=dev.id,
        status=JobStatus.RUNNING.value,
        pipeline_def={"lifecycle": {"init": [{"id": "n", "action": "script:setup_network", "params": {"resource_type": "usb_net", "egress": "direct"}}], "run": [], "finally": []}},
        started_at=now - timedelta(minutes=2),
    )
    db_session.add(job_running)
    db_session.flush()
    dev.lease_generation = 1
    lease_run = DeviceLease(
        device_id=dev.id,
        host_id=host.id,
        job_id=job_running.id,
        lease_type=LeaseType.JOB.value,
        status=LeaseStatus.ACTIVE.value,
        lease_generation=1,
        fencing_token=f"{dev.id}:1",
        agent_instance_id=f"agent-{host.id}",
        acquired_at=now - timedelta(minutes=2),
        renewed_at=now - timedelta(seconds=10),
        expires_at=now + timedelta(minutes=5),
    )
    db_session.add(lease_run)
    db_session.flush()
    sess_job = DeviceNetworkSession(
        device_id=dev.id,
        host_id=host.id,
        resource_pool_id=None,
        resource_type="usb_net",
        egress="direct",
        source="job",
        plan_run_id=pr.id,
        job_instance_id=job_running.id,
        lease_id=lease_run.id,
        generation=1,
        status="PROVISIONING",
        usb_devpath="1-2.1",
    )
    db_session.add(sess_job)

    # (b) Unconfirmed RUNNING job with un-renewed lease and PROVISIONING usb_net session on dev2
    dev2 = Device(
        serial="SN-UNCONF-2",
        host_id=host.id,
        status=DeviceStatus.ONLINE.value,
        adb_connected=True,
        adb_state="device",
        extra={"usb_devpath": "1-2.2"},
        lease_generation=1,
    )
    db_session.add(dev2)
    db_session.flush()
    job_unconf = JobInstance(
        plan_run_id=pr.id,
        plan_id=plan.id,
        host_id=host.id,
        device_id=dev2.id,
        status=JobStatus.RUNNING.value,
        pipeline_def={"lifecycle": {"init": [{"id": "n", "action": "script:setup_network", "params": {"resource_type": "usb_net", "egress": "direct"}}], "run": [], "finally": []}},
        started_at=now - timedelta(seconds=30),
    )
    db_session.add(job_unconf)
    db_session.flush()
    lease_unconf = DeviceLease(
        device_id=dev2.id,
        host_id=host.id,
        job_id=job_unconf.id,
        lease_type=LeaseType.JOB.value,
        status=LeaseStatus.ACTIVE.value,
        lease_generation=1,
        fencing_token=f"{dev2.id}:1",
        agent_instance_id=f"agent-{host.id}",
        acquired_at=now - timedelta(seconds=30),
        renewed_at=now - timedelta(seconds=30),
        expires_at=now + timedelta(minutes=5),
    )
    db_session.add(lease_unconf)
    db_session.flush()
    sess_unconf = DeviceNetworkSession(
        device_id=dev2.id,
        host_id=host.id,
        resource_pool_id=None,
        resource_type="usb_net",
        egress="direct",
        source="job",
        plan_run_id=pr.id,
        job_instance_id=job_unconf.id,
        lease_id=lease_unconf.id,
        generation=1,
        status="PROVISIONING",
        usb_devpath="1-2.2",
    )
    db_session.add(sess_unconf)

    # (c) Manual sessions on dev3 (PROVISIONING) & dev4 (ACTIVE)
    dev3 = Device(serial="SN-MAN-PROV", host_id=host.id, status=DeviceStatus.ONLINE.value, extra={"usb_devpath": "1-2.3"})
    dev4 = Device(serial="SN-MAN-ACT", host_id=host.id, status=DeviceStatus.ONLINE.value, extra={"usb_devpath": "1-2.4"})
    db_session.add_all([dev3, dev4])
    db_session.flush()
    sess_man_prov = _seed_manual_session(db_session, host=host, device=dev3, source="manual", status="PROVISIONING", generation=1)
    sess_man_act = _seed_manual_session(db_session, host=host, device=dev4, source="manual", status="ACTIVE", generation=1)

    # Now flip DB policy to "disabled"
    db_session.query(HostCapabilityPolicy).filter_by(host_id=host.id).update({"target_state": "disabled"})
    db_session.commit()

    # 1. Running source="job" STILL renews grant cleanly (never forcibly torn down)
    renewed_job = renew_usbnet_grant_sync(
        db_session, session_id=sess_job.id, host_id=host.id, generation=1, usb_devpath="1-2.1",
    )
    assert renewed_job["usbnet_grant"]

    # 2. ACTIVE manual STILL renews grant cleanly; PROVISIONING manual is REJECTED
    renewed_act = renew_usbnet_grant_sync(
        db_session, session_id=sess_man_act.id, host_id=host.id, generation=1, usb_devpath="1-2.4",
    )
    assert renewed_act["usbnet_grant"]
    with pytest.raises(Conflict) as exc_man_prov:
        renew_usbnet_grant_sync(
            db_session, session_id=sess_man_prov.id, host_id=host.id, generation=1, usb_devpath="1-2.3",
        )
    assert "HOST_USBNET_UNSUPPORTED" in str(exc_man_prov.value)

    # 3. _recover_unconfirmed_claims stops redelivering job_unconf & escalates via handle_job_lease_release
    claimed_jobs = _run_claim_sync(host.id)
    assert job_unconf.id not in {j.id for j in claimed_jobs}
    db_session.expire_all()
    assert db_session.get(JobInstance, job_unconf.id).status == JobStatus.UNKNOWN.value
    assert db_session.get(DeviceNetworkSession, sess_unconf.id).status == "RELEASE_FAILED"
    assert db_session.get(Device, dev2.id).lease_generation == 2


def test_maintenance_window_blocks_bulk_usbnet_rpc_and_reserve(db_session, ed25519_keypair):
    host, dev = _seed_host_device(db_session, host_id="h-maint-net", serial="SN-MAINT-NET", policy_state="enabled")
    for sname in ("setup_network", "teardown_network"):
        if not db_session.query(Script).filter_by(name=sname, version="1.0.0").first():
            db_session.add(
                Script(
                    name=sname,
                    version="1.0.0",
                    script_type="python",
                    category="network",
                    nfs_path=f"{sname}/1.0.0",
                    content_sha256="a" * 64,
                    package_sha256="b" * 64,
                    is_active=True,
                    default_params={},
                    param_schema={},
                )
            )
    db_session.commit()
    assert acquire_maintenance_window(db_session, host.id, holder="maint:net", ttl_seconds=60)

    with pytest.raises(Conflict) as excinfo:
        reserve_manual_usbnet_session_sync(db_session, device_id=dev.id, admin_username="ops")
    assert "HOST_IN_MAINTENANCE" in str(excinfo.value)

    with patch("backend.services.device_usbnet_bulk._dispatch_host_usbnet_rpc") as rpc_mock:
        out_enable = asyncio.run(
            bulk_manage_device_usbnet(
                db_session, device_ids=[dev.id], action="enable", admin_username="ops",
            )
        )
        rpc_mock.assert_not_called()
    assert out_enable.results[0].status == "failed"
    assert "维护窗口" in (out_enable.results[0].error or "")

    # Active manual session on disable goes straight to pending_cleanup without RPC
    sess = _seed_manual_session(db_session, host=host, device=dev, source="manual", status="ACTIVE")
    db_session.commit()
    with patch("backend.services.device_usbnet_bulk._dispatch_host_usbnet_rpc") as rpc_mock:
        out_disable = asyncio.run(
            bulk_manage_device_usbnet(
                db_session, device_ids=[dev.id], action="disable", admin_username="ops",
            )
        )
        rpc_mock.assert_not_called()
    assert out_disable.results[0].status == "pending_cleanup"
    db_session.refresh(sess)
    assert sess.status == "RELEASING"


def test_host_delete_endpoint_cascades_capability_policy(client, admin_headers, db_session):
    host = Host(
        id="h-del-pol",
        name="h-del-pol",
        hostname="h-del-pol",
        ip="10.217.99.99",
        status=HostStatus.OFFLINE.value,
        agent_capabilities=["usb_net"],
    )
    db_session.add(host)
    db_session.flush()
    db_session.add(
        HostCapabilityPolicy(
            host_id=host.id,
            capability_id="usb_net",
            target_state="enabled",
        )
    )
    db_session.commit()
    resp = client.delete(f"/api/v1/hosts/{host.id}", headers=admin_headers)
    assert resp.status_code == 200, resp.text
    assert db_session.query(HostCapabilityPolicy).filter_by(host_id=host.id).count() == 0


# ── 5. PR #4405 Round-1 Independent Review Regression Tests ────────────────


def test_lease_survives_long_on_complete_and_release_failure_not_success(db_session, sample_host):
    hid = sample_host.id
    assert acquire_maintenance_window(db_session, hid, "keeper-long", ttl_seconds=1)

    def long_cleanup(_run):
        time.sleep(1.3)
        with SessionLocal() as second:
            assert not acquire_maintenance_window(second, hid, "intruder"), (
                "other holder must not acquire window while on_complete is still cleaning up"
            )

    wrapped, _ = wrap_runconsole_with_upgrade_gate(
        hid,
        "keeper-long",
        long_cleanup,
        session_factory=SessionLocal,
        ttl_seconds=1,
        interval_seconds=0.08,
    )
    wrapped(None)

    # Release write failure must downgrade RunConsole outcome away from SUCCESS
    assert acquire_maintenance_window(db_session, hid, "fail-holder", ttl_seconds=30)
    wrapped_fail, _ = wrap_runconsole_with_upgrade_gate(
        hid, "fail-holder", lambda _r: None, session_factory=SessionLocal,
    )
    rc = RunConsole()
    run = rc_module.ConsoleRun("rel-fail", "gate-rel-fail", "rel-fail", on_complete=wrapped_fail)
    rc._runs[run.run_id] = run
    with patch("backend.services.host_upgrade_gate.end_host_upgrade", side_effect=RuntimeError("db write fail")):
        rc._finalize(run, 0)
    assert run.to_status()["status"] == "FAILED"
    assert rc.status("rel-fail")["status"] == "FAILED"


def test_expired_orphan_holder_takeover_and_monotonic_renewal(db_session, client, sample_host):
    pol = HostCapabilityPolicy(
        host_id=sample_host.id,
        capability_id="usb_net",
        target_state="enabled",
        convergence_stage="in_progress",
    )
    db_session.add(pol)
    sample_host.maintenance_until = datetime.now(timezone.utc) - timedelta(seconds=2)
    sample_host.maintenance_holder = "crashed-holder"
    db_session.commit()

    # Unverified expired orphan via real agent upgrade-gate API MUST return 409 (not 200),
    # persist pending_verify, and NOT overwrite maintenance_holder
    resp = client.post(
        f"/api/v1/agent/hosts/{sample_host.id}/upgrade-gate",
        json={"holder": "fresh-api-takeover"},
        headers={"X-Agent-Secret": get_agent_secret()},
    )
    assert resp.status_code == 409, resp.text
    db_session.expire_all()
    sample_host = db_session.get(Host, sample_host.id)
    db_session.refresh(pol)
    assert sample_host.maintenance_holder == "crashed-holder"
    assert pol.convergence_stage == "pending_verify"
    assert "stale_maintenance_holder:crashed-holder" in (pol.last_error or "")

    # Subsequent acquire without remote verification STILL refuses takeover
    with pytest.raises(HostMaintenanceConflict):
        begin_host_upgrade(db_session, sample_host.id, holder="fresh-takeover-2")

    # Verified clean remote state unlocks takeover cleanly
    assert acquire_maintenance_window(
        db_session,
        sample_host.id,
        holder="fresh-takeover",
        ttl_seconds=60,
        remote_verifier=lambda _h: (True, "clean_idle"),
    )
    db_session.refresh(pol)
    assert pol.convergence_stage == "failed"

    now = datetime.now(timezone.utc)
    assert renew_maintenance_window(
        db_session, sample_host.id, "fresh-takeover", ttl_seconds=900, now=now + timedelta(seconds=40),
    )
    db_session.refresh(sample_host)
    extended_until = sample_host.maintenance_until
    assert extended_until is not None

    # Older clock must never shorten existing deadline
    with SessionLocal() as older:
        assert renew_maintenance_window(
            older, sample_host.id, "fresh-takeover", ttl_seconds=900, now=now + timedelta(seconds=10),
        )
    db_session.refresh(sample_host)
    assert sample_host.maintenance_until >= extended_until


def test_keeper_limit_hands_off_and_protects_live_work(db_session, sample_host):
    hid = sample_host.id
    limit_called = threading.Event()
    assert acquire_maintenance_window(db_session, hid, "limit-holder", ttl_seconds=1)
    keeper = start_maintenance_lease_keeper(
        host_id=hid,
        holder="limit-holder",
        session_factory=SessionLocal,
        ttl_seconds=1,
        interval_seconds=0.05,
        max_duration_seconds=0.16,
        on_limit=limit_called.set,
    )
    try:
        assert limit_called.wait(timeout=3.0)
        time.sleep(1.3)
        with SessionLocal() as s:
            assert in_maintenance_window(s.get(Host, hid).maintenance_until)
    finally:
        keeper.stop()


@pytest.mark.parametrize("returncode", [0, 1, -15])
def test_console_read_log_and_registry_renew_during_cleanup(tmp_path, returncode):
    rc = RunConsole().configure(log_root=str(tmp_path))
    entered, release_cb = threading.Event(), threading.Event()

    def slow_cb(_run):
        entered.set()
        release_cb.wait(timeout=5.0)

    run = rc_module.ConsoleRun(f"probe-{returncode}", "key-clean", "review", on_complete=slow_cb)
    rc._runs[run.run_id] = run
    fin = threading.Thread(target=rc._finalize, args=(run, returncode))
    fin.start()
    try:
        assert entered.wait(timeout=3.0)
        with patch.object(
            rc_module._console_registry,
            "renew_run_key",
            return_value=rc_module._console_registry.RENEW_UNAVAILABLE,
        ) as renew_mock:
            rc._renew_registrations_once()
            assert rc.status(run.run_id)["status"] == "RUNNING"
            assert rc.read_log(run.run_id)["status"] == "RUNNING"
            assert renew_mock.call_count == 1
    finally:
        release_cb.set()
        fin.join(timeout=5.0)


@pytest.mark.parametrize(("code", "expected"), [(0, "SUCCESS"), (3, "FAILED"), (-15, "CANCELED")])
def test_jira_run_complete_callback_persists_true_exit_status(db_session, tmp_path, code, expected):
    rc = RunConsole.instance().configure(log_root=str(tmp_path))
    rid = f"jira-fix-{code}"
    row = JiraRun(
        console_run_id=rid,
        vendor="transsion",
        stage="upload_list",
        dry_run=True,
        status="RUNNING",
    )
    db_session.add(row)
    db_session.commit()
    rc._finalize(
        rc_module.ConsoleRun(rid, f"jira:{code}", "jira-review", on_complete=_on_jira_run_complete),
        code,
    )
    db_session.refresh(row)
    assert (row.status, row.exit_code, row.ended_at is not None) == (expected, code, True)


@pytest.mark.parametrize("already_claimed", [False, True])
def test_reused_manual_releasing_blocked_when_usbnet_disabled(
    db_session, ed25519_keypair, already_claimed
):
    host, dev = _seed_host_device(
        db_session,
        host_id=f"h-rel-block-{already_claimed}",
        serial=f"SN-REL-{already_claimed}",
        policy_state="enabled",
    )
    sess = _seed_manual_session(db_session, host=host, device=dev)
    plan = Plan(name=f"p-rel-{already_claimed}")
    db_session.add(plan)
    db_session.flush()
    pr = PlanRun(plan_id=plan.id, status=PlanRunStatus.RUNNING.value, run_type="MANUAL", plan_snapshot={})
    db_session.add(pr)
    db_session.flush()
    db_session.add(PlanRunHost(plan_run_id=pr.id, host_id=host.id, status="ACTIVE"))
    lifecycle = {
        "init": [
            {
                "id": "net",
                "action": "script:setup_network",
                "params": {"resource_type": "usb_net", "egress": "direct", "required": True},
            }
        ],
        "run": [],
        "finally": [],
    }
    job_id = next(iter(materialize_jobs_and_allocations(db_session, pr, lifecycle, [dev.id], {dev.id: host.id})))
    db_session.commit()

    if already_claimed:
        assert job_id in {j.id for j in _run_claim_sync(host.id)}
        job = db_session.get(JobInstance, job_id)
        job.started_at = datetime.now(timezone.utc) - timedelta(seconds=40)
        db_session.commit()

    request_manual_network_release_sync(db_session, session_id=sess.id, admin_username="ops")
    db_session.query(HostCapabilityPolicy).filter_by(host_id=host.id).update({"target_state": "disabled"})
    db_session.commit()

    claimed = _run_claim_sync(host.id)
    assert job_id not in {j.id for j in claimed}
    if already_claimed:
        db_session.expire_all()
        assert db_session.get(JobInstance, job_id).status == JobStatus.UNKNOWN.value


def test_fast_exiting_flash_prereqs_and_install_allow_subsequent_requests(
    db_session, client, admin_headers, sample_host, monkeypatch, tmp_path
):
    from backend.services import agent_installer, flash_prereqs

    hid = sample_host.id
    rc = RunConsole.instance().configure(log_root=str(tmp_path))
    monkeypatch.setenv("STP_AGENT_INSTALL_API_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(
        flash_prereqs,
        "prepare_ensure_flash_prereqs",
        lambda _hid: {
            "ok": True,
            "cmd": [sys.executable, "-c", "pass"],
            "cwd": str(tmp_path),
            "env": {},
            "cleanup": lambda: None,
            "cmd_line": "fast",
        },
    )
    monkeypatch.setattr(
        agent_installer,
        "prepare_install_agent",
        lambda _hid, install_options=None: {
            "ok": True,
            "cmd": [sys.executable, "-c", "pass"],
            "cwd": str(tmp_path),
            "env": {},
            "cleanup": lambda: None,
            "cmd_line": "fast-inst",
        },
    )
    orig_start = rc.start

    def finish_before_return(**kwargs):
        rid = orig_start(**kwargs)
        rc._runs[rid]._thread.join(timeout=4.0)
        assert rc.status(rid)["status"] == "SUCCESS"
        return rid

    monkeypatch.setattr(rc, "start", finish_before_return)
    try:
        with patch("shutil.which", return_value="/usr/bin/ansible-playbook"):
            assert client.post(f"/api/v1/hosts/{hid}/flash-prereqs/ensure", headers=admin_headers).status_code == 200
            assert client.post(f"/api/v1/hosts/{hid}/flash-prereqs/ensure", headers=admin_headers).status_code == 200
            assert client.post(f"/api/v1/hosts/{hid}/install", headers=admin_headers).status_code == 200
            assert client.post(f"/api/v1/hosts/{hid}/install", headers=admin_headers).status_code == 200
    finally:
        flash_prereqs._clear_active(hid)
        agent_installer._clear_active(hid)


# ── 6. PR #4405 Round-2 Independent Review Regression Tests ────────────────


def test_sync_hot_update_entries_hold_lease_across_short_ttl(
    db_session, client, admin_headers, sample_host, monkeypatch
):
    from backend.core.ssh_security import ResolvedSshCredentials
    from backend.scripts import batch_hot_update
    from backend.services.precheck import sync as precheck_sync

    hid = sample_host.id
    sample_host.ip = "10.0.0.99"
    sample_host.status = "ONLINE"
    db_session.commit()

    monkeypatch.setenv("STP_HOST_MAINTENANCE_TTL_SECONDS", "1")
    monkeypatch.setattr(
        precheck_sync,
        "resolve_host_ssh_credentials",
        lambda *_a, **_kw: (ResolvedSshCredentials(user="root", password="pw"), False),
    )
    monkeypatch.setattr(
        "backend.api.routes.hosts.resolve_host_ssh_credentials",
        lambda *_a, **_kw: (ResolvedSshCredentials(user="root", password="pw"), False),
    )
    monkeypatch.setattr(
        "backend.core.ssh_security.resolve_host_ssh_credentials",
        lambda *_a, **_kw: (ResolvedSshCredentials(user="root", password="pw"), False),
    )

    intruder_results: list[bool] = []

    def slow_hot_update(**_kwargs):
        time.sleep(1.35)
        with SessionLocal() as second:
            intruder_results.append(acquire_maintenance_window(second, hid, "intruder-sync"))
        return {
            "ok": True,
            "converged": True,
            "reason": "updated",
            "message": "ok",
            "artifact_digest": "d1",
            "code_version": "v1",
        }

    # 1) precheck/sync.py
    monkeypatch.setattr(precheck_sync, "execute_hot_update", slow_hot_update)
    ok, err = precheck_sync.sync_host_via_hot_update(hid, db_session)
    assert ok is True and err is None
    assert intruder_results == [False]

    # 2) POST /api/v1/hosts/{id}/hot-update
    intruder_results.clear()
    monkeypatch.setattr("backend.api.routes.hosts.execute_hot_update", slow_hot_update)
    resp = client.post(
        f"/api/v1/hosts/{hid}/hot-update?force=true",
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    assert intruder_results == [False]

    # 3) batch_hot_update.py --direct
    intruder_results.clear()
    monkeypatch.setattr("backend.services.host_updater.execute_hot_update", slow_hot_update)
    monkeypatch.setattr("backend.services.host_updater._build_tarball", lambda **_kw: b"tar")
    assert (
        batch_hot_update._hot_update_direct(
            include_active=True, abort_running_jobs=False, force=True
        )
        == 0
    )
    assert intruder_results == [False]


def test_keeper_limit_during_slow_cleanup_keeps_lease_and_never_reports_success(
    db_session, sample_host
):
    from backend.services import host_maintenance as hm

    hid = sample_host.id
    assert acquire_maintenance_window(db_session, hid, "limit-cleanup", ttl_seconds=1)
    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()
    rc = RunConsole()
    run_box: list[str] = []

    def slow_cleanup(_run):
        cleanup_entered.set()
        # Even while blocked in cleanup, cancel(run_id) must be accepted (not_terminal_ready)
        assert cleanup_release.wait(timeout=5.0)

    def _on_limit():
        if run_box:
            rc.cancel(run_box[0], wait=False)

    orig_keeper = hm.MaintenanceWindowLeaseKeeper

    def short_limit_keeper(**kwargs):
        kwargs["max_duration_seconds"] = 0.16
        kwargs["interval_seconds"] = 0.05
        kwargs["ttl_seconds"] = 1
        return orig_keeper(**kwargs)

    with patch("backend.services.host_upgrade_gate.start_maintenance_lease_keeper", side_effect=lambda **kw: short_limit_keeper(**kw).start()):
        wrapped, _ = wrap_runconsole_with_upgrade_gate(
            hid,
            "limit-cleanup",
            slow_cleanup,
            session_factory=SessionLocal,
            on_limit=_on_limit,
        )
    run = rc_module.ConsoleRun("lim-run", "lim-key", "lim", on_complete=wrapped)
    run._proc = object()
    rc._runs[run.run_id] = run
    run_box.append(run.run_id)

    fin = threading.Thread(target=rc._finalize, args=(run, 0))
    fin.start()
    try:
        assert cleanup_entered.wait(timeout=3.0)
        time.sleep(1.3)
        # During cleanup past keeper limit, cancel must succeed (not False), status stays RUNNING, and second holder blocked
        assert rc.status(run.run_id)["status"] == "RUNNING"
        with SessionLocal() as second:
            assert not acquire_maintenance_window(second, hid, "intruder-limit"), (
                "keeper must continue holding maintenance window until cleanup completes"
            )
        assert rc.cancel(run.run_id, wait=False) is True
    finally:
        cleanup_release.set()
        fin.join(timeout=5.0)

    assert run.to_status()["status"] in ("FAILED", "CANCELED")
    assert run.to_status()["status"] != "SUCCESS"


def test_run_console_shutdown_waits_for_cleanup_and_keeps_key_if_still_running(
    tmp_path, monkeypatch
):
    RunConsole._reset_for_tests()
    console_registry = rc_module._console_registry

    rc = RunConsole.instance().configure(log_root=str(tmp_path), cancel_grace_seconds=0.3)
    release_calls: list[str] = []
    monkeypatch.setattr(console_registry, "console_registry_enabled", lambda: True)
    monkeypatch.setattr(console_registry, "acquire_run_key", lambda *a, **kw: "ok")
    monkeypatch.setattr(console_registry, "register_owner", lambda *a, **kw: None)
    monkeypatch.setattr(console_registry, "renew_run_key", lambda *a, **kw: console_registry.RENEW_OK)
    monkeypatch.setattr(console_registry, "renew_owner", lambda *a, **kw: "ok")
    monkeypatch.setattr(console_registry, "refresh_status_ttl", lambda *a, **kw: True)
    monkeypatch.setattr(console_registry, "read_cancel_request", lambda *a, **kw: None)
    monkeypatch.setattr(console_registry, "publish_status_snapshot", lambda *a, **kw: None)
    monkeypatch.setattr(console_registry, "delete_status_snapshot", lambda *a, **kw: None)
    monkeypatch.setattr(console_registry, "release_owner", lambda *a, **kw: None)
    monkeypatch.setattr(console_registry, "release_run_key", lambda k, **_kw: release_calls.append(k))

    entered = threading.Event()
    allow_exit = threading.Event()

    def blocked_cleanup(_run):
        entered.set()
        allow_exit.wait(timeout=1.5)

    try:
        rid = rc.start(
            run_key="shutdown-key",
            cmd=[sys.executable, "-c", "print('done')"],
            label="sd-cleanup",
            on_complete=blocked_cleanup,
        )
        assert entered.wait(timeout=3.0)
        # Shrink shutdown join by setting low _cancel_grace and calling shutdown while cleanup still waits;
        # shutdown must NOT release local/global key while public status is RUNNING.
        t_sd = threading.Thread(target=rc.shutdown)
        t_sd.start()
        time.sleep(0.25)
        assert rc.status(rid)["status"] == "RUNNING"
        assert "shutdown-key" in rc._inflight_keys
        assert release_calls == []
        allow_exit.set()
        t_sd.join(timeout=5.0)
        assert rc.status(rid)["status"] in ("SUCCESS", "CANCELED")
        assert release_calls == ["shutdown-key"]
    finally:
        allow_exit.set()
        RunConsole._reset_for_tests()


def test_install_and_flash_prereqs_status_reflect_gate_release_failure(
    db_session, client, admin_headers, sample_host, monkeypatch, tmp_path
):
    from backend.services import agent_installer, flash_prereqs

    hid = sample_host.id
    rc = RunConsole.instance().configure(log_root=str(tmp_path))
    monkeypatch.setenv("STP_AGENT_INSTALL_API_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(
        flash_prereqs,
        "prepare_ensure_flash_prereqs",
        lambda _hid: {
            "ok": True,
            "cmd": [sys.executable, "-c", "print('ok')"],
            "cwd": str(tmp_path),
            "env": {},
            "cleanup": lambda: None,
            "cmd_line": "flash-rel-fail",
        },
    )
    monkeypatch.setattr(
        agent_installer,
        "prepare_install_agent",
        lambda _hid, install_options=None: {
            "ok": True,
            "cmd": [sys.executable, "-c", "print('ok')"],
            "cwd": str(tmp_path),
            "env": {},
            "cleanup": lambda: None,
            "cmd_line": "inst-rel-fail",
        },
    )

    with patch("shutil.which", return_value="/usr/bin/ansible-playbook"):
        with patch("backend.services.host_upgrade_gate.end_host_upgrade", side_effect=RuntimeError("release write fail")):
            r_inst = client.post(f"/api/v1/hosts/{hid}/install", headers=admin_headers)
            assert r_inst.status_code == 200, r_inst.text
            inst_id = r_inst.json()["console_run_id"]
            rc._runs[inst_id]._thread.join(timeout=5.0)
            st_inst = client.get(f"/api/v1/hosts/{hid}/install/status", headers=admin_headers).json()
            assert st_inst["console_run_id"] == inst_id
            assert st_inst["status"] == "failed"
            assert st_inst["console_status"] == "FAILED"

            # Clear stale holder manually before next endpoint test
            sample_host.maintenance_holder = ""
            sample_host.maintenance_until = None
            db_session.commit()

            r_fp = client.post(f"/api/v1/hosts/{hid}/flash-prereqs/ensure", headers=admin_headers)
            assert r_fp.status_code == 200, r_fp.text
            fp_id = r_fp.json()["console_run_id"]
            rc._runs[fp_id]._thread.join(timeout=5.0)
            st_fp = client.get(f"/api/v1/hosts/{hid}/flash-prereqs/status", headers=admin_headers).json()
            assert st_fp["console_run_id"] == fp_id
            assert st_fp["status"] == "failed"
            assert st_fp["console_status"] == "FAILED"
