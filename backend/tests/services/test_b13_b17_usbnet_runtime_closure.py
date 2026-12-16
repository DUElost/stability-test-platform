"""Integrated PG + Agent runtime closure tests for B13/B17 PR 1 (#4212, #4392).

Wires the real FastAPI control plane (``/api/v1/devices/bulk-usb-net``,
``/api/v1/agent/network-sessions/{id}/release-report``, ``device_usbnet_bulk``,
``network_supply``, ``network_return``) directly to the real Agent runtime
(``control_handler``, ``setup_network.py``, ``teardown_network.py``,
``UsbNetLedger``, ``UsbNetRuntimeCoordinator``) against isolated PostgreSQL.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import io
from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from backend.agent import api_client as agent_api_client
from backend.agent import usb_net_manager as um
from backend.agent.contracts.usb_net import DEFAULT_USBNET_UPSTREAM_DNS, default_direct_egress_profile
from backend.agent.control_handler import ControlHandlerDeps, build_control_handler
from backend.agent.script_packages import ResolvedScript
from backend.agent.settings import reset_agent_settings_caches
from backend.agent.usb_net_manager import UsbNetLedger, UsbNetRuntimeCoordinator
from backend.core.settings.network_supply import reset_network_supply_settings_cache
from backend.models.device_lease import DeviceLease
from backend.models.enums import DeviceStatus, HostStatus, JobStatus, LeaseStatus, LeaseType
from backend.models.host import Device, Host, HostCapabilityPolicy
from backend.models.job import JobInstance
from backend.models.network_session import DeviceNetworkSession
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.script import Script
from backend.services.errors import BadRequest
from backend.services.host_capabilities import _DEFAULT_DIRECT_EGRESS_PROFILE
from backend.services.network_return import report_manual_network_release_sync

REPO_ROOT = Path(__file__).resolve().parents[3]
SETUP_SCRIPT = REPO_ROOT / "backend" / "agent" / "scripts" / "setup_network" / "setup_network.py"
TEARDOWN_SCRIPT = REPO_ROOT / "backend" / "agent" / "scripts" / "teardown_network" / "teardown_network.py"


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


def _seed_script(db, name: str, version: str) -> Script:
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


def _make_host_and_device(db, *, host_id: str, serial: str, usb_devpath: str = "1-5.2"):
    h = db.get(Host, host_id)
    if h is None:
        ip = f"10.216.{(abs(hash(host_id)) // 200) % 200}.{(abs(hash(host_id)) % 200) + 10}"
        h = Host(
            id=host_id,
            name=host_id,
            hostname=host_id,
            ip=ip,
            status=HostStatus.ONLINE.value,
            last_heartbeat=datetime.now(timezone.utc),
            agent_capabilities=["usb_net"],
            usbnet_max_devices=4,
        )
        db.add(h)
        db.flush()
        db.add(HostCapabilityPolicy(host_id=h.id, capability_id="usb_net", target_state="enabled"))
    d = Device(
        serial=serial,
        host_id=host_id,
        status=DeviceStatus.ONLINE.value,
        adb_connected=True,
        adb_state="device",
        extra={"usb_devpath": usb_devpath},
    )
    db.add(d)
    db.flush()
    return h, d


def _run_script_in_process(script_path: Path, env: dict[str, str]):
    """Run setup_network.py or teardown_network.py in-process so monkeypatched ADB/priv apply."""
    script_dir = str(script_path.parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    sys.modules.pop("_adb", None)
    saved_env = {}
    managed_keys = {
        "STP_DEVICE_SERIAL",
        "STP_DEVICE_ID",
        "STP_JOB_ID",
        "STP_STEP_PARAMS",
        "STP_NETWORK_SESSION",
        "STP_HOST_ID",
        "STP_API_URL",
        "STP_ADB_PATH",
    }
    import os

    for k in managed_keys:
        saved_env[k] = os.environ.get(k)
        if k in env:
            os.environ[k] = str(env[k])
        else:
            os.environ.pop(k, None)

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    old_out, old_err, old_argv = sys.stdout, sys.stderr, sys.argv
    try:
        sys.stdout = buf_out
        sys.stderr = buf_err
        sys.argv = [str(script_path)]
        spec = importlib.util.spec_from_file_location(f"inproc_{script_path.stem}", script_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.main()
        rc = 0
    finally:
        sys.stdout, sys.stderr, sys.argv = old_out, old_err, old_argv
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return MagicMock(returncode=rc, stdout=buf_out.getvalue(), stderr=buf_err.getvalue())


def _wire_agent_control_handler(monkeypatch, *, host_id: str, ledger_path: Path, drop_fast_confirm: bool = False):
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    deps = ControlHandlerDeps(
        job_runner_state=MagicMock(),
        coordinator=MagicMock(),
        operation_scheduler=MagicMock(),
        heartbeat_thread=MagicMock(),
    )
    handle = build_control_handler(
        deps=deps,
        mq_producer=MagicMock(),
        host_id=host_id,
        api_url="http://testserver",
        agent_secret="test-secret",
        adb_path="adb",
        local_db=MagicMock(),
        active_jobs_lock=MagicMock(),
        active_job_ids=set(),
        ensure_adb_server=MagicMock(return_value=True),
    )

    def fake_resolve(entry):
        if entry.name == "setup_network":
            return ResolvedScript(path=str(SETUP_SCRIPT), cwd=str(SETUP_SCRIPT.parent))
        return ResolvedScript(path=str(TEARDOWN_SCRIPT), cwd=str(TEARDOWN_SCRIPT.parent))

    monkeypatch.setattr("backend.agent.control_handler.resolve_script_path", fake_resolve)
    monkeypatch.setattr("backend.agent.control_handler.inject_required_tools", lambda _p, _e: None)
    monkeypatch.setattr(
        "backend.agent.control_handler.subprocess.run",
        lambda argv, **kwargs: _run_script_in_process(Path(argv[1]), dict(kwargs["env"])),
    )

    control_pushes: list[tuple[str, str, dict]] = []

    async def fake_call_agent_rpc(target_host_id: str, event: str, payload=None, timeout: float = 120.0):
        assert target_host_id == host_id
        assert event == "control"
        return handle(dict(payload or {}))

    async def fake_call_agent_control(target_host_id: str, command: str, payload=None, timeout: float = 5.0):
        control_pushes.append((target_host_id, command, dict(payload or {})))
        if drop_fast_confirm:
            return False
        res = handle({"command": command, "payload": payload or {}})
        return bool(isinstance(res, dict) and res.get("ok") is True)

    monkeypatch.setattr("backend.services.device_usbnet_bulk.call_agent_rpc", fake_call_agent_rpc)
    monkeypatch.setattr("backend.services.device_usbnet_bulk.call_agent_control", fake_call_agent_control)
    return handle, control_pushes


def _bridge_release_report_to_client(monkeypatch, client):
    """Route Agent ``api_client.report_manual_network_release`` into the real FastAPI TestClient."""
    from backend.core.agent_secret import get_agent_secret

    headers = {"X-Agent-Secret": get_agent_secret()}
    calls: list[dict] = []

    def real_http_report(_api_url, session_id, *, host_id, generation, confirmed, evidence=None, error_message=None):
        resp = client.post(
            f"/api/v1/agent/network-sessions/{int(session_id)}/release-report",
            headers=headers,
            json={
                "host_id": host_id,
                "generation": int(generation),
                "confirmed": bool(confirmed),
                "evidence": evidence,
                "error_message": error_message,
            },
        )
        calls.append({"session_id": int(session_id), "status_code": resp.status_code, "body": resp.json()})
        if resp.status_code >= 400:
            raise RuntimeError(f"release-report failed status={resp.status_code}: {resp.text}")
        return resp.json().get("data")

    monkeypatch.setattr(agent_api_client, "report_manual_network_release", real_http_report)
    return calls


def test_e2e_manual_enable_auto_root_disable_and_fast_path_settlement_confirm(
    client, db_session, admin_headers, ed25519_keypair, monkeypatch, tmp_path,
):
    _seed_script(db_session, "setup_network", "1.0.3")
    _seed_script(db_session, "teardown_network", "1.0.2")
    host, dev = _make_host_and_device(db_session, host_id="h-pr1-fast", serial="MTK-FAST-01", usb_devpath="1-5.2")
    db_session.commit()

    ledger_path = tmp_path / "usbnet-sessions.json"
    _handle, control_pushes = _wire_agent_control_handler(
        monkeypatch, host_id=host.id, ledger_path=ledger_path, drop_fast_confirm=False,
    )

    hw = {"uid": "2000", "usb_state": "adb", "wifi_on": "1", "bound": False, "unroot_count": 0}

    def fake_adb(_adb, serial, args, **_k):
        cmd = " ".join(args)
        if args == ["get-serialno"]:
            return 0, serial, ""
        if args == ["root"]:
            hw["uid"] = "0"
            return 0, "restarting adbd as root", ""
        if args == ["unroot"]:
            hw["unroot_count"] += 1
            hw["uid"] = "2000"
            return 0, "restarting adbd as non root", ""
        if "id -u" in cmd:
            return 0, hw["uid"], ""
        if "getprop ro.debuggable" in cmd:
            return 0, "1", ""
        if "getprop sys.usb.state" in cmd:
            return 0, hw["usb_state"], ""
        if "settings get global wifi_on" in cmd:
            return 0, hw["wifi_on"], ""
        if "dumpsys ethernet" in cmd:
            return 0, "Ethernet State: enabled", ""
        if "svc usb setFunctions rndis" in cmd:
            hw["usb_state"] = "rndis,adb"
            return 0, "", ""
        if args == ["shell", "svc", "usb", "setFunctions"]:
            hw["usb_state"] = "adb"
            return 0, "", ""
        if "svc wifi enable" in cmd:
            hw["wifi_on"] = "1"
            return 0, "", ""
        if "svc wifi disable" in cmd:
            hw["wifi_on"] = "0"
            return 0, "", ""
        return 0, "", ""

    def fake_priv(args, **_k):
        sub = args[0] if args else ""
        if sub == "usbnet-attach":
            hw["bound"] = True
        elif sub == "usbnet-detach":
            hw["bound"] = False
        bindings = (
            [{"session_id": 1, "generation": 1, "device_serial": dev.serial, "usb_devpath": "1-5.2"}]
            if hw["bound"]
            else []
        )
        return {
            "ok": True,
            "rc": 0,
            "stdout": "",
            "stderr": "",
            "data": {
                "usbnet_enabled": True,
                "active_bindings": bindings,
                "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}},
            },
        }

    monkeypatch.setattr(um, "_detect_mtk_platform", lambda *_a: (True, "mt6768"))
    monkeypatch.setattr(um, "_run_adb", fake_adb)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)
    monkeypatch.setattr(um, "find_usbnet_iface_for_devpath", lambda *_a: "usb0host")
    monkeypatch.setattr(um, "_ensure_device_usb0_name", lambda *_a: True)
    monkeypatch.setattr(um, "_read_device_usb0_ip", lambda *_a: "10.200.1.100")
    monkeypatch.setattr(um, "run_priv_usbnet", fake_priv)
    monkeypatch.setattr(um, "_verify_usb0_real_egress", lambda *_a, **_k: (True, {"prior_wifi_on": "1", "http_ok": True}, None))
    # Teardown script's own _adb.adb_shell_quiet uses subprocess.run; patch subprocess inside teardown helper
    monkeypatch.setattr(
        um,
        "scan_usb_devpaths_by_serial",
        lambda **_k: {dev.serial: "1-5.2"},
    )

    # 1) Enable via real API
    r_en = client.post(
        "/api/v1/devices/bulk-usb-net",
        headers=admin_headers,
        json={"action": "enable", "device_ids": [dev.id]},
    )
    assert r_en.status_code == 200
    body_en = r_en.json()["data"]
    assert body_en["ok"] == 1
    db_session.expire_all()
    sess = db_session.query(DeviceNetworkSession).filter_by(device_id=dev.id).one()
    sid = sess.id
    assert sess.status == "ACTIVE"
    assert sess.prior_network_snapshot["prior_wifi_on"] == "1"
    assert sess.prior_network_snapshot["prior_root_uid"] == "2000"
    assert sess.prior_network_snapshot["root_elevated_by_session"] is True

    ledger = UsbNetLedger(ledger_path)
    le = ledger.get_entry(sid)
    assert le is not None and le["status"] == "ACTIVE" and le["source"] == "manual"
    assert hw["uid"] == "0"

    # 2) Disable via real API -> teardown runs conditional unroot + control plane pushes fast-path settlement confirm!
    # Patch teardown_network's _adb.adb_shell_quiet probe via subprocess only for `getprop sys.usb.state`
    import subprocess as _sp

    real_sp_run = _sp.run

    def fake_sp_run(cmd, *a, **kw):
        if isinstance(cmd, list) and "getprop sys.usb.state" in " ".join(str(x) for x in cmd):
            return _sp.CompletedProcess(cmd, 0, hw["usb_state"] + "\n", "")
        return real_sp_run(cmd, *a, **kw)

    monkeypatch.setattr(_sp, "run", fake_sp_run)

    r_dis = client.post(
        "/api/v1/devices/bulk-usb-net",
        headers=admin_headers,
        json={"action": "disable", "device_ids": [dev.id]},
    )
    assert r_dis.status_code == 200
    body_dis = r_dis.json()["data"]
    assert body_dis["ok"] == 1

    db_session.expire_all()
    sess_after = db_session.get(DeviceNetworkSession, sid)
    assert sess_after.status == "RELEASED"
    assert hw["uid"] == "2000" and hw["unroot_count"] == 1
    assert any(cmd == "usbnet_settlement_confirm" for _, cmd, _ in control_pushes)
    # Local ledger is CLEANLY cleared only after control plane confirmed RELEASED!
    assert UsbNetLedger(ledger_path).get_entry(sid) is None


def test_e2e_mid_stage_egress_fail_lost_fast_confirm_healed_by_heartbeat_replay_and_legacy_84_row(
    client, db_session, admin_headers, ed25519_keypair, monkeypatch, tmp_path,
):
    _seed_script(db_session, "setup_network", "1.0.3")
    _seed_script(db_session, "teardown_network", "1.0.2")
    host, dev = _make_host_and_device(db_session, host_id="h-pr1-replay", serial="MTK-REPLAY-01", usb_devpath="1-5.5")
    _, dev_legacy = _make_host_and_device(db_session, host_id="h-pr1-replay", serial="MTK-LEGACY-84", usb_devpath="1-5.6")
    db_session.commit()

    # Pre-seed DB with already-RELEASED legacy session (like .84 session 44)
    legacy_sess = DeviceNetworkSession(
        device_id=dev_legacy.id,
        host_id=host.id,
        resource_pool_id=None,
        resource_type="usb_net",
        egress="direct",
        source="manual",
        lease_id=None,
        generation=1,
        status="RELEASED",
        release_reason="provision_rollback_clean",
        usb_devpath="1-5.6",
    )
    db_session.add(legacy_sess)
    db_session.commit()

    ledger_path = tmp_path / "usbnet-sessions.json"
    # Drop fast-path usbnet_settlement_confirm to simulate network blip / Agent restart!
    _wire_agent_control_handler(
        monkeypatch, host_id=host.id, ledger_path=ledger_path, drop_fast_confirm=True,
    )
    report_calls = _bridge_release_report_to_client(monkeypatch, client)

    # Plant .84-style legacy local row (no local_teardown_confirmed, wrong source="job")
    ledger = UsbNetLedger(ledger_path)
    ledger.register_provisioning(
        session_id=legacy_sess.id,
        generation=1,
        serial=dev_legacy.serial,
        usb_devpath="1-5.6",
        source="job",
    )
    ledger.update_entry(legacy_sess.id, status="RELEASING", auto_heal_enabled=False)

    adb_log: list[tuple[str, list[str]]] = []

    def fake_adb(_adb, serial, args, **_k):
        adb_log.append((serial, list(args)))
        cmd = " ".join(args)
        if args == ["get-serialno"]:
            return 0, serial, ""
        if "id -u" in cmd:
            return 0, "0", ""
        if "dumpsys ethernet" in cmd:
            return 0, "Ethernet State: enabled", ""
        if "settings get global wifi_on" in cmd:
            return 0, "0", ""
        if "getprop sys.usb.state" in cmd:
            return 0, "adb", ""
        return 0, "", ""

    fake_priv = lambda args, **_k: {
        "ok": True,
        "rc": 0,
        "stdout": "",
        "stderr": "",
        "data": {
            "usbnet_enabled": True,
            "active_bindings": [],
            "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}},
        },
    }

    monkeypatch.setattr(um, "_detect_mtk_platform", lambda *_a: (True, "mt6768"))
    monkeypatch.setattr(um, "_run_adb", fake_adb)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)
    monkeypatch.setattr(um, "find_usbnet_iface_for_devpath", lambda *_a: "usb0host")
    monkeypatch.setattr(um, "_ensure_device_usb0_name", lambda *_a: True)
    monkeypatch.setattr(um, "_read_device_usb0_ip", lambda *_a: "10.200.1.105")
    monkeypatch.setattr(um, "run_priv_usbnet", fake_priv)
    monkeypatch.setattr(um, "scan_usb_devpaths_by_serial", lambda **_k: {dev.serial: "1-5.5", dev_legacy.serial: "1-5.6"})
    monkeypatch.setattr(
        um,
        "_verify_usb0_real_egress",
        lambda *_a, **_k: (False, {"error_stage": "dns", "dns_probe_rc": 1}, "dns probe failed"),
    )

    # 1) Enable fails at DNS -> rolls back locally & control plane commits RELEASED,
    #    but fast-path confirm was DROPPED!
    r_en = client.post(
        "/api/v1/devices/bulk-usb-net",
        headers=admin_headers,
        json={"action": "enable", "device_ids": [dev.id]},
    )
    assert r_en.status_code == 200
    body_en = r_en.json()["data"]
    assert body_en["failed"] == 1
    db_session.expire_all()
    failed_sess = db_session.query(DeviceNetworkSession).filter_by(device_id=dev.id).one()
    failed_sid = failed_sess.id
    assert failed_sess.status == "RELEASED"

    # ADR-0066 D5.2: Because fast-path confirm was dropped, local row MUST remain RELEASING!
    local_failed = UsbNetLedger(ledger_path).get_entry(failed_sid)
    assert local_failed is not None
    assert local_failed["status"] == "RELEASING"
    assert local_failed["local_teardown_confirmed"] is True

    # 2) Simulate Agent restart with a brand new coordinator -> heartbeat replays settlement!
    adb_log.clear()
    restarted_coord = UsbNetRuntimeCoordinator(
        api_url="http://testserver",
        host_id=host.id,
        adb_path="adb",
        ledger=UsbNetLedger(ledger_path),
        priv_runner=fake_priv,
    )
    restarted_coord.handle_heartbeat_response(
        {"pending_usbnet_revokes": [], "pending_manual_network_releases": []},
        [
            {"serial": dev.serial, "adb_connected": True},
            {"serial": dev_legacy.serial, "adb_connected": True},
        ],
    )
    assert restarted_coord.wait_idle(timeout=5.0) is True

    # Both the lost-confirm rollback row AND the legacy .84 row settled via real release-report!
    assert UsbNetLedger(ledger_path).get_entry(failed_sid) is None
    assert UsbNetLedger(ledger_path).get_entry(legacy_sess.id) is None
    assert {c["session_id"] for c in report_calls} == {failed_sid, legacy_sess.id}
    assert all(c["status_code"] == 200 and c["body"]["data"]["status"] == "RELEASED" for c in report_calls)
    # Legacy .84 row (already adb) MUST NOT have called `svc usb setFunctions`!
    assert not any(s == dev_legacy.serial and "setFunctions" in " ".join(a) for s, a in adb_log)


def test_release_report_idempotent_for_released_job_but_rejects_active_job(db_session):
    host, dev_released = _make_host_and_device(db_session, host_id="h-pr1-job", serial="MTK-JOB-REL", usb_devpath="1-6.1")
    _, dev_active = _make_host_and_device(db_session, host_id="h-pr1-job", serial="MTK-JOB-ACT", usb_devpath="1-6.2")

    plan = Plan(name="pr1-job-release-report-plan")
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
    job_rel = JobInstance(
        plan_run_id=pr.id,
        plan_id=plan.id,
        device_id=dev_released.id,
        host_id=host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
    )
    job_act = JobInstance(
        plan_run_id=pr.id,
        plan_id=plan.id,
        device_id=dev_active.id,
        host_id=host.id,
        status=JobStatus.RUNNING.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
    )
    db_session.add_all([job_rel, job_act])
    db_session.flush()

    exp = datetime.now(timezone.utc) + timedelta(hours=1)
    lease_rel = DeviceLease(
        device_id=dev_released.id,
        job_id=job_rel.id,
        host_id=host.id,
        lease_type=LeaseType.JOB.value,
        status=LeaseStatus.RELEASED.value,
        lease_generation=3,
        fencing_token=f"{dev_released.id}:3",
        agent_instance_id="agent-pr1-1",
        expires_at=exp,
    )
    lease_act = DeviceLease(
        device_id=dev_active.id,
        job_id=job_act.id,
        host_id=host.id,
        lease_type=LeaseType.JOB.value,
        status=LeaseStatus.ACTIVE.value,
        lease_generation=4,
        fencing_token=f"{dev_active.id}:4",
        agent_instance_id="agent-pr1-1",
        expires_at=exp,
    )
    db_session.add_all([lease_rel, lease_act])
    db_session.flush()

    s_rel = DeviceNetworkSession(
        device_id=dev_released.id,
        host_id=host.id,
        resource_pool_id=None,
        resource_type="usb_net",
        egress="direct",
        source="job",
        plan_run_id=pr.id,
        job_instance_id=job_rel.id,
        lease_id=lease_rel.id,
        generation=3,
        status="RELEASED",
        release_reason="teardown_confirmed",
        usb_devpath="1-6.1",
    )
    s_act = DeviceNetworkSession(
        device_id=dev_active.id,
        host_id=host.id,
        resource_pool_id=None,
        resource_type="usb_net",
        egress="direct",
        source="job",
        plan_run_id=pr.id,
        job_instance_id=job_act.id,
        lease_id=lease_act.id,
        generation=4,
        status="ACTIVE",
        usb_devpath="1-6.2",
    )
    db_session.add_all([s_rel, s_act])
    db_session.flush()

    # Already-RELEASED job session returns idempotent RELEASED so stale local ledger settles
    res = report_manual_network_release_sync(
        db_session,
        session_id=s_rel.id,
        host_id=host.id,
        generation=3,
        confirmed=True,
        evidence={"mode": "disarm", "device_usb_state": "adb", "host_bridge_detached": True},
    )
    assert res["status"] == "RELEASED" and res["idempotent"] is True

    # Active job session STILL rejected with NOT_MANUAL_SESSION (cannot hijack active job!)
    with pytest.raises(BadRequest) as exc_info:
        report_manual_network_release_sync(
            db_session,
            session_id=s_act.id,
            host_id=host.id,
            generation=4,
            confirmed=True,
            evidence={"mode": "disarm", "device_usb_state": "adb", "host_bridge_detached": True},
        )
    detail = exc_info.value.detail
    assert isinstance(detail, dict) and detail.get("code") == "NOT_MANUAL_SESSION"


def test_host_capabilities_default_dns_matches_shared_contract():
    assert _DEFAULT_DIRECT_EGRESS_PROFILE == default_direct_egress_profile()
    assert tuple(_DEFAULT_DIRECT_EGRESS_PROFILE["upstream_dns"]) == DEFAULT_USBNET_UPSTREAM_DNS
