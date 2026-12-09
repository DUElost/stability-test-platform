"""B13 S2 PG-backed tests for POST /api/v1/devices/bulk-usb-net and inventory projection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from backend.core.settings.network_supply import reset_network_supply_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import DeviceStatus, HostStatus, JobStatus, LeaseStatus, LeaseType
from backend.models.host import Device, Host, HostCapabilityPolicy
from backend.models.job import JobInstance
from backend.models.network_session import DeviceNetworkSession
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.script import Script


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


def _seed_packaged_script(db, name: str, version: str = "1.0.0") -> Script:
    existing = db.query(Script).filter_by(name=name, version=version).first()
    if existing is not None:
        return existing
    s = Script(
        name=name,
        version=version,
        script_type="python",
        category="network",
        nfs_path=f"{name}/{version}",
        content_sha256="a" * 64,
        package_sha256="b" * 64,
        is_active=True,
        default_params={},
        param_schema={},
    )
    db.add(s)
    db.flush()
    return s


def _make_host(db, host_id: str, *, status: str = HostStatus.ONLINE.value) -> Host:
    ip = f"10.215.{(abs(hash(host_id)) // 200) % 200}.{(abs(hash(host_id)) % 200) + 10}"
    h = Host(
        id=host_id,
        name=host_id,
        hostname=host_id,
        ip=ip,
        status=status,
        last_heartbeat=datetime.now(timezone.utc),
        agent_capabilities=["usb_net"],
        usbnet_max_devices=4,
    )
    db.add(h)
    db.flush()
    db.add(HostCapabilityPolicy(host_id=h.id, capability_id="usb_net", target_state="enabled"))
    db.flush()
    return h


def _make_device(
    db,
    host_id: str,
    serial: str,
    *,
    usb_devpath: str = "1-2.1",
    status: str = DeviceStatus.ONLINE.value,
) -> Device:
    d = Device(
        serial=serial,
        host_id=host_id,
        status=status,
        adb_connected=(status == DeviceStatus.ONLINE.value),
        adb_state="device" if status == DeviceStatus.ONLINE.value else "offline",
        extra={"usb_devpath": usb_devpath},
    )
    db.add(d)
    db.flush()
    return d


def _confirmed_evidence() -> dict:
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


def test_s2_bulk_usbnet_enable_idempotent_in_use_skip_and_projection(
    client, db_session, admin_headers, ed25519_keypair, monkeypatch
):
    _seed_packaged_script(db_session, "setup_network")
    _seed_packaged_script(db_session, "teardown_network")
    h_on = _make_host(db_session, "h-s2-on")
    h_off = _make_host(db_session, "h-s2-off", status=HostStatus.OFFLINE.value)

    d_ok = _make_device(db_session, h_on.id, "SN-S2-OK", usb_devpath="1-1.1")
    d_fail_rpc = _make_device(db_session, h_on.id, "SN-S2-FAIL", usb_devpath="1-1.2")
    d_already = _make_device(db_session, h_on.id, "SN-S2-ALREADY", usb_devpath="1-1.3")
    d_busy = _make_device(db_session, h_on.id, "SN-S2-BUSY", usb_devpath="1-1.4")
    d_skip_off = _make_device(db_session, h_off.id, "SN-S2-OFFHOST", usb_devpath="1-1.5")

    db_session.add(
        DeviceNetworkSession(
            device_id=d_already.id,
            host_id=h_on.id,
            resource_pool_id=None,
            resource_type="usb_net",
            egress="direct",
            source="manual",
            lease_id=None,
            generation=1,
            status="ACTIVE",
            assigned_ip="10.200.0.13",
            usb_devpath="1-1.3",
            expires_at=None,
        )
    )
    plan = Plan(name="s2-busy-plan")
    db_session.add(plan)
    db_session.flush()
    pr = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        run_type="MANUAL",
        triggered_by="op",
        plan_snapshot={"plan": {"id": plan.id}, "steps": []},
    )
    db_session.add(pr)
    db_session.flush()
    db_session.add(
        JobInstance(
            plan_run_id=pr.id,
            plan_id=plan.id,
            device_id=d_busy.id,
            host_id=h_on.id,
            status=JobStatus.RUNNING.value,
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        )
    )
    db_session.commit()

    rpc_calls: list[tuple[str, str, dict]] = []

    async def fake_rpc(host_id: str, event: str, payload: dict, timeout: float = 60.0):
        rpc_calls.append((host_id, event, payload))
        items = payload["payload"]["items"]
        assert payload["command"] == "bulk_usb_net"
        assert payload["payload"]["action"] == "enable"
        assert {it["serial"] for it in items} == {d_ok.serial, d_fail_rpc.serial}
        return {
            "ok": True,
            "script_version": "1.0.0",
            "results": [
                {
                    "serial": d_ok.serial,
                    "ok": True,
                    "metrics": {
                        "assigned_ip": "10.200.0.21",
                        "prior_wifi_on": "1",
                        "usb0_default_route": True,
                        "dns_ok": True,
                        "tcp_ok": True,
                    },
                },
                {
                    "serial": d_fail_rpc.serial,
                    "ok": False,
                    "rollback_clean": True,
                    "error": "device EthernetTracker disabled",
                },
            ],
        }

    monkeypatch.setattr("backend.services.device_usbnet_bulk.call_agent_rpc", fake_rpc)

    resp = client.post(
        "/api/v1/devices/bulk-usb-net",
        json={
            "action": "enable",
            "device_ids": [d_ok.id, d_fail_rpc.id, d_already.id, d_busy.id, d_skip_off.id],
        },
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["action"] == "enable"
    assert data["script_version"] == "1.0.0"
    assert data["ok"] == 1
    assert data["already_enabled"] == 1
    assert data["in_use"] == 1
    assert data["skipped"] == 1
    assert data["failed"] == 1
    assert len(rpc_calls) == 1

    by_id = {row["device_id"]: row for row in data["results"]}
    assert by_id[d_ok.id]["status"] == "enabled"
    assert by_id[d_ok.id]["assigned_ip"] == "10.200.0.21"
    assert by_id[d_already.id]["status"] == "already_enabled"
    assert by_id[d_busy.id]["status"] == "in_use"
    assert by_id[d_skip_off.id]["status"] == "skipped"
    assert by_id[d_fail_rpc.id]["status"] == "failed"

    db_session.expire_all()
    sess_ok = db_session.query(DeviceNetworkSession).filter_by(device_id=d_ok.id).one()
    assert sess_ok.status == "ACTIVE"
    assert sess_ok.source == "manual"
    assert sess_ok.resource_pool_id is None
    assert sess_ok.lease_id is None
    assert sess_ok.expires_at is None
    assert sess_ok.assigned_ip == "10.200.0.21"
    # Failed enable rolled back cleanly to RELEASED (no stuck PROVISIONING row)
    sess_fail = db_session.query(DeviceNetworkSession).filter_by(device_id=d_fail_rpc.id).one()
    assert sess_fail.status == "RELEASED"

    # Inventory list & detail API expose active_network_type='usb_net'
    r_list = client.get("/api/v1/devices?projection=list&limit=50", headers=admin_headers)
    assert r_list.status_code == 200
    items_by_id = {item["id"]: item for item in r_list.json()["items"]}
    assert items_by_id[d_ok.id]["active_network_type"] == "usb_net"
    assert items_by_id[d_ok.id]["active_network_status"] == "ACTIVE"
    assert items_by_id[d_ok.id]["active_network_source"] == "manual"
    assert items_by_id[d_fail_rpc.id]["active_network_type"] is None

    r_detail = client.get(f"/api/v1/devices/{d_ok.id}", headers=admin_headers)
    assert r_detail.status_code == 200
    assert r_detail.json()["active_network_type"] == "usb_net"


def test_s2_bulk_usbnet_disable_confirmed_unplugged_debt_and_in_use(
    client, db_session, admin_headers, monkeypatch
):
    _seed_packaged_script(db_session, "teardown_network")
    h_on = _make_host(db_session, "h-s2-dis")

    d_clean = _make_device(db_session, h_on.id, "SN-S2-DIS-OK", usb_devpath="1-2.1")
    d_unplugged = _make_device(db_session, h_on.id, "SN-S2-DIS-UNPLUG", usb_devpath="1-2.2")
    d_reused = _make_device(db_session, h_on.id, "SN-S2-DIS-REUSE", usb_devpath="1-2.3")
    d_none = _make_device(db_session, h_on.id, "SN-S2-DIS-NONE", usb_devpath="1-2.4")

    for dev, gen in ((d_clean, 1), (d_unplugged, 1), (d_reused, 1)):
        db_session.add(
            DeviceNetworkSession(
                device_id=dev.id,
                host_id=h_on.id,
                resource_pool_id=None,
                resource_type="usb_net",
                egress="direct",
                source="manual",
                lease_id=None,
                generation=gen,
                status="ACTIVE",
                usb_devpath=dev.extra["usb_devpath"],
                expires_at=None,
            )
        )
    plan = Plan(name="s2-compat-running")
    db_session.add(plan)
    db_session.flush()
    pr = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        run_type="MANUAL",
        triggered_by="op",
        plan_snapshot={"plan": {"id": plan.id}, "steps": []},
    )
    db_session.add(pr)
    db_session.flush()
    now = datetime.now(timezone.utc)
    job = JobInstance(
        plan_run_id=pr.id,
        plan_id=plan.id,
        device_id=d_reused.id,
        host_id=h_on.id,
        status=JobStatus.RUNNING.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
    )
    db_session.add(job)
    db_session.flush()
    db_session.add(
        DeviceLease(
            device_id=d_reused.id,
            job_id=job.id,
            host_id=h_on.id,
            lease_type=LeaseType.JOB.value,
            status=LeaseStatus.ACTIVE.value,
            fencing_token=f"{d_reused.id}:2",
            lease_generation=2,
            agent_instance_id="agent-s2",
            acquired_at=now,
            renewed_at=now,
            expires_at=now + timedelta(minutes=10),
        )
    )
    db_session.commit()

    async def fake_disable_rpc(host_id: str, event: str, payload: dict, timeout: float = 60.0):
        assert payload["command"] == "bulk_usb_net"
        assert payload["payload"]["action"] == "disable"
        items = payload["payload"]["items"]
        assert {it["serial"] for it in items} == {d_clean.serial, d_unplugged.serial}
        return {
            "ok": True,
            "script_version": "1.0.0",
            "results": [
                {
                    "serial": d_clean.serial,
                    "ok": True,
                    "disarm_result": "confirmed",
                    "evidence": _confirmed_evidence(),
                },
                {
                    "serial": d_unplugged.serial,
                    "ok": False,
                    "disarm_result": "failed",
                    "error": "unable to read sys.usb.state via adb",
                    "evidence": {"mode": "disarm", "readback": "readback_failed"},
                },
            ],
        }

    monkeypatch.setattr("backend.services.device_usbnet_bulk.call_agent_rpc", fake_disable_rpc)

    resp = client.post(
        "/api/v1/devices/bulk-usb-net",
        json={
            "action": "disable",
            "device_ids": [d_clean.id, d_unplugged.id, d_reused.id, d_none.id],
        },
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["action"] == "disable"
    assert data["ok"] == 1
    assert data["pending_cleanup"] == 1
    assert data["in_use"] == 1
    assert data["skipped"] == 1
    assert data["failed"] == 0

    by_id = {row["device_id"]: row for row in data["results"]}
    assert by_id[d_clean.id]["status"] == "disabled"
    assert by_id[d_unplugged.id]["status"] == "pending_cleanup"
    assert by_id[d_reused.id]["status"] == "in_use"
    assert by_id[d_none.id]["status"] == "skipped"

    db_session.expire_all()
    assert db_session.query(DeviceNetworkSession).filter_by(device_id=d_clean.id).one().status == "RELEASED"
    # Unplugged device gets RELEASE_FAILED + open usb_net return debt for reconnection recovery
    unplugged_sess = db_session.query(DeviceNetworkSession).filter_by(device_id=d_unplugged.id).one()
    assert unplugged_sess.status == "RELEASE_FAILED"
    assert db_session.query(DeviceReturnDebt).filter_by(device_id=d_unplugged.id, state="open").count() == 1
    # Compatible job still running -> manual session stays ACTIVE
    assert db_session.query(DeviceNetworkSession).filter_by(device_id=d_reused.id).one().status == "ACTIVE"


def test_s2_bulk_usbnet_enable_timeout_and_unverified_rollback_stay_releasing(
    client, db_session, admin_headers, ed25519_keypair, monkeypatch
):
    from backend.realtime.socketio_server import AgentRpcError

    _seed_packaged_script(db_session, "setup_network")
    h_timeout = _make_host(db_session, "h-s2-to")
    h_unverified = _make_host(db_session, "h-s2-uv")
    d_timeout = _make_device(db_session, h_timeout.id, "SN-S2-TIMEOUT", usb_devpath="1-3.1")
    d_missing = _make_device(db_session, h_unverified.id, "SN-S2-MISSING", usb_devpath="1-3.2")
    d_unverified = _make_device(db_session, h_unverified.id, "SN-S2-UNVERIFIED", usb_devpath="1-3.3")
    db_session.commit()

    async def fake_rpc(host_id: str, event: str, payload: dict, timeout: float = 60.0):
        if host_id == h_timeout.id:
            raise AgentRpcError("rpc timed out after 115s")
        # Return only d_unverified with rollback_clean=False; d_missing omitted completely.
        return {
            "ok": True,
            "script_version": "1.0.0",
            "results": [
                {
                    "serial": d_unverified.serial,
                    "ok": False,
                    "rollback_clean": False,
                    "error": "dns probe failed; usbnet-detach failed",
                },
            ],
        }

    monkeypatch.setattr("backend.services.device_usbnet_bulk.call_agent_rpc", fake_rpc)

    resp = client.post(
        "/api/v1/devices/bulk-usb-net",
        json={
            "action": "enable",
            "device_ids": [d_timeout.id, d_missing.id, d_unverified.id],
        },
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["ok"] == 0
    assert data["failed"] == 0
    assert data["pending_cleanup"] == 3

    by_id = {row["device_id"]: row for row in data["results"]}
    for dev in (d_timeout, d_missing, d_unverified):
        assert by_id[dev.id]["status"] == "pending_cleanup"

    db_session.expire_all()
    for dev in (d_timeout, d_missing, d_unverified):
        sess = db_session.query(DeviceNetworkSession).filter_by(device_id=dev.id).one()
        assert sess.status == "RELEASING", f"{dev.serial} must stay RELEASING, got {sess.status}"
        assert sess.released_at is None
