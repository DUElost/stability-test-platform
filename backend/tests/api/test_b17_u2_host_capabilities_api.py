"""Isolated PG & API counterexample tests for B17-U2 (#4392 v1.2 §3 / ADR-0071)."""

from __future__ import annotations

import shutil
import sys
import threading
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from backend.core.database import SessionLocal
from backend.core.settings.network_supply import reset_network_supply_settings_cache
from backend.models.host import Host, HostCapabilityPolicy
from backend.models.network_session import DeviceNetworkSession
from backend.services import host_capabilities as hc_svc
from backend.services.host_maintenance import in_maintenance_window
from backend.services.run_console import RunConsole


@pytest.fixture()
def ed25519_keypair(monkeypatch):
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    reset_network_supply_settings_cache()
    yield priv_pem
    reset_network_supply_settings_cache()


def _make_matched_digest(monkeypatch, host: Host, db_session, *, digest: str = "sha256:" + "a" * 64):
    import backend.api.routes.hosts as hosts_mod
    from backend.services.artifact_digest import ConvergencePlan

    host.agent_artifact_digest = digest
    db_session.commit()
    monkeypatch.setattr(
        hosts_mod,
        "plan_convergence",
        lambda _h, force=False: ConvergencePlan(
            code_digest=digest,
            code_drift=False,
            converged=True,
            no_op_result={
                "ok": True,
                "converged": True,
                "reason": "digest-matched",
                "message": "converged: artifact digest matched",
                "duration_ms": 0,
                "deps_refreshed": False,
                "env_keys_synced": [],
                "env_paths_missing": {},
                "env_keys_retired": [],
                "code_version": "",
                "priv_mode": "unknown",
                "artifact_digest": digest,
                "phases": {"digest": 0},
            },
        ),
    )


def test_policy_crud_permissions_and_missing_row_unconfigured(
    client, auth_headers, admin_headers, sample_host, db_session, ed25519_keypair
):
    # Read matrix on host with zero policy rows -> both unconfigured
    r_get = client.get(f"/api/v1/hosts/{sample_host.id}/capabilities", headers=auth_headers)
    assert r_get.status_code == 200, r_get.text
    caps = {c["capability_id"]: c for c in r_get.json()["capabilities"]}
    assert caps["usb_net"]["target_state"] == "unconfigured"
    assert caps["flash"]["target_state"] == "unconfigured"

    # Non-admin write forbidden
    r_403 = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "enabled", "allowed_usb_ports": ["1-1.2"], "usbnet_max_devices": 4},
        headers=auth_headers,
    )
    assert r_403.status_code == 403

    # Client cannot spoof control_plane_verify_pubkey (extra="forbid" -> 422)
    r_spoof = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={
            "target_state": "enabled",
            "allowed_usb_ports": ["1-1.2"],
            "usbnet_max_devices": 4,
            "control_plane_verify_pubkey": "evil-key",
        },
        headers=admin_headers,
    )
    assert r_spoof.status_code == 422

    # Missing allowed_usb_ports when enabling -> 422
    r_missing_ports = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "enabled", "allowed_usb_ports": [], "usbnet_max_devices": 4},
        headers=admin_headers,
    )
    assert r_missing_ports.status_code == 422

    # Upsert on missing row -> creates policy_version=1 & reads server pubkey
    r_put = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={
            "target_state": "enabled",
            "allowed_usb_ports": ["1-1.2", "1-1.3"],
            "allowed_egresses": ["direct"],
            "usbnet_max_devices": 4,
        },
        headers=admin_headers,
    )
    assert r_put.status_code == 200, r_put.text
    body = r_put.json()
    assert body["target_state"] == "enabled"
    assert body["policy_version"] == 1
    assert body["verify_pubkey_configured"] is True
    assert body["allowed_usb_ports"] == ["1-1.2", "1-1.3"]

    # Update increments policy_version -> 2
    r_put2 = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "disabled"},
        headers=admin_headers,
    )
    assert r_put2.status_code == 200
    assert r_put2.json()["policy_version"] == 2
    assert r_put2.json()["target_state"] == "disabled"


def test_hot_update_unconfigured_noop_returns_converged_and_frozen_fields(
    client, admin_headers, sample_host, db_session, monkeypatch
):
    _make_matched_digest(monkeypatch, sample_host, db_session)
    resp = client.post(f"/api/v1/hosts/{sample_host.id}/hot-update", headers=admin_headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["converged"] is True
    assert data["code_status"] == "matched"
    assert data["capability_status"] == "converged"
    assert data["capability_console_run_id"] is None
    assert data["capability_room"] is None
    assert "usb_net" in data["capability_outcomes"]
    assert "flash" in data["capability_outcomes"]


def test_hot_update_missing_management_creds_returns_200_with_converged_false(
    client, admin_headers, sample_host, db_session, monkeypatch, ed25519_keypair
):
    _make_matched_digest(monkeypatch, sample_host, db_session)
    r_put = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "enabled", "allowed_usb_ports": ["1-1.2"], "usbnet_max_devices": 4},
        headers=admin_headers,
    )
    assert r_put.status_code == 200

    # Simulate missing ansible-playbook on control plane
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    resp = client.post(f"/api/v1/hosts/{sample_host.id}/hot-update", headers=admin_headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["converged"] is False
    assert data["code_status"] == "matched"
    assert data["capability_status"] in ("blocked", "partial_failed")
    assert data["capability_console_run_id"] is None
    assert data["capability_outcomes"]["usb_net"]["error_code"] == "MISSING_MANAGEMENT_CREDS"

    # Standalone converge endpoint MUST fail with 501 MISSING_MANAGEMENT_CREDS
    r_conv = client.post(
        f"/api/v1/hosts/{sample_host.id}/capabilities/converge",
        json={"capabilities": ["usb_net"]},
        headers=admin_headers,
    )
    assert r_conv.status_code == 501
    assert r_conv.json()["detail"]["code"] == "MISSING_MANAGEMENT_CREDS"


def test_hot_update_dual_track_handoff_holds_gate_across_runconsole_and_heartbeat_confirms(
    client, admin_headers, sample_host, db_session, monkeypatch, tmp_path, ed25519_keypair
):
    RunConsole._reset_for_tests()
    rc = RunConsole.instance().configure(log_root=str(tmp_path))
    _make_matched_digest(monkeypatch, sample_host, db_session)

    client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "enabled", "allowed_usb_ports": ["1-1.2"], "usbnet_max_devices": 4},
        headers=admin_headers,
    )

    gate_seen = threading.Event()
    allow_finish = threading.Event()

    def fake_prepare(host_id, **_kw):
        script = (
            "import time; "
            f"open({str(tmp_path / 'started.flag')!r}, 'w').write('1'); "
            "time.sleep(0.25)"
        )
        return {
            "ok": True,
            "host_id": host_id,
            "ip": sample_host.ip,
            "cmd": [sys.executable, "-c", script],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: None,
            "cmd_line": "python -c ...",
        }

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(hc_svc, "prepare_capability_converge", fake_prepare)
    monkeypatch.setattr(
        "backend.api.routes.hosts.check_management_credentials",
        lambda _h: (True, [], 200, "ok"),
    )

    try:
        resp = client.post(f"/api/v1/hosts/{sample_host.id}/hot-update", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["converged"] is False
        assert data["code_status"] == "matched"
        assert data["capability_status"] == "in_progress"
        run_id = data["capability_console_run_id"]
        assert run_id is not None

        # Window MUST remain locked while RunConsole is running (not prematurely released!)
        db_session.expire_all()
        refreshed = db_session.get(Host, sample_host.id)
        assert in_maintenance_window(refreshed.maintenance_until)
        assert refreshed.maintenance_holder

        # Pre-completion heartbeat while in_progress must NOT confirm readiness
        client.post(
            "/api/v1/heartbeat",
            json={
                "host_id": sample_host.id,
                "status": "ONLINE",
                "agent_instance_id": "inst-old",
                "capabilities": ["scan_round_v1", "usb_net"],
                "usbnet_max_devices": 4,
            },
        )
        db_session.expire_all()
        pol_during = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        assert pol_during.convergence_stage == "in_progress"

        rc._runs[run_id]._thread.join(timeout=5.0)

        # After RunConsole completes, gate is released and stage becomes pending_verify
        db_session.expire_all()
        refreshed_after = db_session.get(Host, sample_host.id)
        assert not in_maintenance_window(refreshed_after.maintenance_until)
        pol_after = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        assert pol_after.convergence_stage == "pending_verify"

        # Post-convergence heartbeat confirms usb_net -> ready + confirmed_at
        client.post(
            "/api/v1/heartbeat",
            json={
                "host_id": sample_host.id,
                "status": "ONLINE",
                "agent_instance_id": "inst-new",
                "capabilities": ["scan_round_v1", "usb_net"],
                "usbnet_max_devices": 4,
            },
        )
        db_session.expire_all()
        pol_confirmed = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        assert pol_confirmed.convergence_stage == "ready"
        assert pol_confirmed.confirmed_at is not None
        assert pol_confirmed.confirmed_instance_id == "inst-new"

        # Now hot-update is a true zero-window converged no-op
        r_noop = client.post(f"/api/v1/hosts/{sample_host.id}/hot-update", headers=admin_headers)
        assert r_noop.status_code == 200
        assert r_noop.json()["converged"] is True
        assert r_noop.json()["capability_status"] == "converged"
    finally:
        gate_seen.set()
        allow_finish.set()
        RunConsole._reset_for_tests()


def test_converge_offline_host_and_heartbeat_no_row_creation_for_unconfigured(
    client, admin_headers, sample_offline_host, db_session, monkeypatch, tmp_path
):
    RunConsole._reset_for_tests()
    rc = RunConsole.instance().configure(log_root=str(tmp_path))

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        "backend.api.routes.hosts.check_management_credentials",
        lambda _h: (True, [], 200, "ok"),
    )
    monkeypatch.setattr(
        hc_svc,
        "prepare_capability_converge",
        lambda host_id, **_kw: {
            "ok": True,
            "host_id": host_id,
            "ip": sample_offline_host.ip,
            "cmd": [sys.executable, "-c", "print('flash ok')"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: None,
            "cmd_line": "python -c ...",
        },
    )

    try:
        # Unconfigured OFFLINE host receives heartbeat with "flash" -> does NOT upsert row!
        client.post(
            "/api/v1/heartbeat",
            json={
                "host_id": sample_offline_host.id,
                "status": "OFFLINE",
                "agent_instance_id": "inst-off",
                "capabilities": ["scan_round_v1", "flash"],
            },
        )
        assert (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_offline_host.id, capability_id="flash")
            .first()
            is None
        )

        # Standalone converge supports OFFLINE host -> starts RunConsole and transitions to pending_verify
        r_conv = client.post(
            f"/api/v1/hosts/{sample_offline_host.id}/capabilities/converge",
            json={"capabilities": ["flash"]},
            headers=admin_headers,
        )
        assert r_conv.status_code == 200, r_conv.text
        run_id = r_conv.json()["console_run_id"]
        rc._runs[run_id]._thread.join(timeout=5.0)

        db_session.expire_all()
        pol = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_offline_host.id, capability_id="flash")
            .one()
        )
        assert pol.convergence_stage == "pending_verify"
    finally:
        RunConsole._reset_for_tests()


def test_rollback_guards_snapshot_wrapper_downgrade_residual_and_manual_session(
    client, admin_headers, sample_host, sample_device, db_session, monkeypatch, tmp_path, ed25519_keypair
):
    RunConsole._reset_for_tests()
    rc = RunConsole.instance().configure(log_root=str(tmp_path))

    # 1) Missing snapshot -> 409 NO_ROLLBACK_SNAPSHOT
    client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "enabled", "allowed_usb_ports": ["1-1.2"], "usbnet_max_devices": 4},
        headers=admin_headers,
    )
    r_no_snap = client.post(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/rollback",
        headers=admin_headers,
    )
    assert r_no_snap.status_code == 409
    assert r_no_snap.json()["detail"]["code"] == "NO_ROLLBACK_SNAPSHOT"

    # Seed rollback_snapshot
    pol = (
        db_session.query(HostCapabilityPolicy)
        .filter_by(host_id=sample_host.id, capability_id="usb_net")
        .one()
    )
    pol.rollback_snapshot = {
        "capability_id": "usb_net",
        "usbnet_enabled": False,
        "allowed_usb_ports": [],
        "allowed_egresses": ["direct"],
        "usbnet_max_devices": 4,
        "wrapper_capabilities": [
            "apply-code",
            "install-schema",
            "write-version",
            "write-digest",
            "sync-env",
            "fix-ownership",
            "deps-marker",
            "restart",
            "sync-env/retired-keys",
        ],
    }
    pol.rollback_snapshot_digest = "sha256:" + "d" * 64
    db_session.commit()

    # 2) Wrapper downgrade below running agent minimum capabilities -> 409 WRAPPER_DOWNGRADE_BLOCKED
    r_downgrade = client.post(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/rollback",
        json={"target_wrapper_capabilities": ["apply-code", "restart"]},
        headers=admin_headers,
    )
    assert r_downgrade.status_code == 409
    assert r_downgrade.json()["detail"]["code"] == "WRAPPER_DOWNGRADE_BLOCKED"

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        "backend.api.routes.hosts.check_management_credentials",
        lambda _h: (True, [], 200, "ok"),
    )

    # 3) Active manual session blocks rollback
    sess = DeviceNetworkSession(
        host_id=sample_host.id,
        device_id=sample_device.id,
        resource_type="usb_net",
        source="manual",
        status="ACTIVE",
        generation=1,
        egress="direct",
    )
    db_session.add(sess)
    db_session.commit()
    r_manual = client.post(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/rollback",
        headers=admin_headers,
    )
    assert r_manual.status_code == 409
    assert r_manual.json()["detail"]["code"] == "HOST_HAS_ACTIVE_NETWORK_SESSIONS"
    sess.status = "RELEASED"
    db_session.commit()

    # 4) Residual or probe failure blocks rollback and marks manual_required
    for bad_probe in (
        {"status": "residual_detected", "reason": "residual_usbnet_state", "residuals": ["kernel_bridge:br-stpusb-dir"]},
        {"status": "probe_failed", "reason": "remote_probe_exit:1", "residuals": []},
    ):
        monkeypatch.setattr(
            "backend.api.routes.hosts.verify_usbnet_host_idle_readonly",
            lambda _h, res=bad_probe: res,
        )
        r_bad = client.post(
            f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/rollback",
            headers=admin_headers,
        )
        assert r_bad.status_code == 409
        assert r_bad.json()["detail"]["code"] == "USBNET_HOST_RESIDUAL_OR_UNVERIFIED"
        db_session.expire_all()
        assert (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
            .convergence_stage
            == "manual_required"
        )
        assert not in_maintenance_window(db_session.get(Host, sample_host.id).maintenance_until)

    # 5) Clean idle + valid snapshot -> runs rollback in RunConsole
    monkeypatch.setattr(
        "backend.api.routes.hosts.verify_usbnet_host_idle_readonly",
        lambda _h: {"status": "idle", "reason": "verified_idle", "residuals": []},
    )
    monkeypatch.setattr(
        hc_svc,
        "prepare_capability_converge",
        lambda host_id, **_kw: {
            "ok": True,
            "host_id": host_id,
            "ip": sample_host.ip,
            "cmd": [sys.executable, "-c", "print('rollback ok')"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: None,
            "cmd_line": "python -c ...",
        },
    )
    try:
        r_ok = client.post(
            f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/rollback",
            json={"reason": "test controlled rollback"},
            headers=admin_headers,
        )
        assert r_ok.status_code == 200, r_ok.text
        run_id = r_ok.json()["console_run_id"]
        rc._runs[run_id]._thread.join(timeout=5.0)
        db_session.expire_all()
        pol_final = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        assert pol_final.convergence_stage == "rolled_back"
        assert not in_maintenance_window(db_session.get(Host, sample_host.id).maintenance_until)
    finally:
        RunConsole._reset_for_tests()


def test_heartbeat_disabled_policy_conflict_and_confirmed_disabled(
    client, admin_headers, sample_host, db_session
):
    client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "disabled"},
        headers=admin_headers,
    )
    # Heartbeat still declares usb_net -> conflict
    client.post(
        "/api/v1/heartbeat",
        json={
            "host_id": sample_host.id,
            "status": "ONLINE",
            "agent_instance_id": "inst-1",
            "capabilities": ["scan_round_v1", "usb_net"],
        },
    )
    db_session.expire_all()
    pol = (
        db_session.query(HostCapabilityPolicy)
        .filter_by(host_id=sample_host.id, capability_id="usb_net")
        .one()
    )
    assert pol.convergence_stage == "conflict"

    # Simulate disable convergence completed (pending_verify) followed by clean heartbeat
    pol.convergence_stage = "pending_verify"
    pol.last_converged_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    client.post(
        "/api/v1/heartbeat",
        json={
            "host_id": sample_host.id,
            "status": "ONLINE",
            "agent_instance_id": "inst-2",
            "capabilities": ["scan_round_v1"],
        },
    )
    db_session.expire_all()
    pol_after = (
        db_session.query(HostCapabilityPolicy)
        .filter_by(host_id=sample_host.id, capability_id="usb_net")
        .one()
    )
    assert pol_after.convergence_stage == "disabled_by_policy"
    assert pol_after.confirmed_at is not None
    assert pol_after.confirmed_instance_id == "inst-2"


def test_hot_update_code_drift_plus_capability_converge_hands_off_same_gate(
    client, admin_headers, sample_host, db_session, monkeypatch, tmp_path, ed25519_keypair
):
    """When both code_drift and capability convergence are needed, the same holder stays locked."""
    import backend.api.routes.hosts as hosts_mod
    from backend.services.artifact_digest import ConvergencePlan

    RunConsole._reset_for_tests()
    rc = RunConsole.instance().configure(log_root=str(tmp_path))

    sample_host.ssh_user = "android"
    sample_host.ssh_auth_type = "key"
    sample_host.ssh_key_path = "/tmp/fake.key"
    db_session.commit()

    client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "enabled", "allowed_usb_ports": ["1-1.2"], "usbnet_max_devices": 4},
        headers=admin_headers,
    )

    monkeypatch.setattr(
        hosts_mod,
        "plan_convergence",
        lambda _h, force=False: ConvergencePlan(
            code_digest="sha256:" + "b" * 64,
            code_drift=True,
            converged=False,
            no_op_result=None,
        ),
    )

    seen_holder_during_code = []

    def fake_exec(**_kw):
        with SessionLocal() as s:
            h = s.get(Host, sample_host.id)
            assert in_maintenance_window(h.maintenance_until)
            seen_holder_during_code.append(h.maintenance_holder)
        return {
            "ok": True,
            "converged": False,
            "reason": "deployed",
            "message": "OK",
            "duration_ms": 1,
            "deps_refreshed": False,
            "env_keys_synced": [],
            "env_paths_missing": {},
            "env_keys_retired": [],
            "code_version": "deadbeef",
            "priv_mode": "wrapper",
            "artifact_digest": "sha256:" + "b" * 64,
            "phases": {},
        }

    monkeypatch.setattr(hosts_mod, "execute_hot_update", fake_exec)
    monkeypatch.setattr(hosts_mod, "get_agent_code_version", lambda: "deadbeef")
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        hc_svc,
        "prepare_capability_converge",
        lambda host_id, **_kw: {
            "ok": True,
            "host_id": host_id,
            "ip": sample_host.ip,
            "cmd": [sys.executable, "-c", "import time; time.sleep(0.2)"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: None,
            "cmd_line": "python -c ...",
        },
    )

    try:
        resp = client.post(f"/api/v1/hosts/{sample_host.id}/hot-update", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["converged"] is False
        assert data["code_status"] == "updated"
        assert data["capability_status"] == "in_progress"
        run_id = data["capability_console_run_id"]
        assert run_id is not None

        db_session.expire_all()
        h_during = db_session.get(Host, sample_host.id)
        assert in_maintenance_window(h_during.maintenance_until)
        assert h_during.maintenance_holder == seen_holder_during_code[0]

        rc._runs[run_id]._thread.join(timeout=5.0)
        db_session.expire_all()
        h_after = db_session.get(Host, sample_host.id)
        assert not in_maintenance_window(h_after.maintenance_until)

        # GET /hosts/{id} projects capabilities matrix
        r_host = client.get(f"/api/v1/hosts/{sample_host.id}", headers=admin_headers)
        assert r_host.status_code == 200
        assert "usb_net" in r_host.json()["capabilities"]
        assert r_host.json()["capabilities"]["usb_net"]["convergence_stage"] == "pending_verify"

        # GET /hosts/{id}/capabilities/status replays terminal outcome after hot-update handoff
        r_st = client.get(
            f"/api/v1/hosts/{sample_host.id}/capabilities/status",
            headers=admin_headers,
        )
        assert r_st.status_code == 200, r_st.text
        st_body = r_st.json()
        assert st_body["status"] == "succeeded"
        assert st_body["console_status"] == "SUCCESS"
        assert st_body["console_run_id"] == run_id
        assert st_body["exit_code"] == 0
    finally:
        RunConsole._reset_for_tests()


def test_hot_update_capability_failure_replays_terminal_status_and_edge_cases(
    client, auth_headers, admin_headers, sample_host, db_session, monkeypatch, tmp_path, ed25519_keypair
):
    """Regression: hot-update capability RunConsole failure must replay terminal status, never hang on idle."""
    from backend.models.audit import AuditLog

    RunConsole._reset_for_tests()
    rc = RunConsole.instance().configure(log_root=str(tmp_path))
    _make_matched_digest(monkeypatch, sample_host, db_session)

    client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "enabled", "allowed_usb_ports": ["1-1.2"], "usbnet_max_devices": 4},
        headers=admin_headers,
    )

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        "backend.api.routes.hosts.check_management_credentials",
        lambda _h: (True, [], 200, "ok"),
    )
    monkeypatch.setattr(
        hc_svc,
        "prepare_capability_converge",
        lambda host_id, **_kw: {
            "ok": True,
            "host_id": host_id,
            "ip": sample_host.ip,
            "cmd": [sys.executable, "-c", "import sys; sys.exit(2)"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: None,
            "cmd_line": "python -c 'sys.exit(2)'",
        },
    )

    try:
        resp = client.post(f"/api/v1/hosts/{sample_host.id}/hot-update", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        run_id = resp.json()["capability_console_run_id"]
        assert run_id is not None

        rc._runs[run_id]._thread.join(timeout=5.0)
        db_session.expire_all()

        # 1) hot-update recorded host_capability_converge_request AND /capabilities/status replays FAILED
        req_row = (
            db_session.query(AuditLog)
            .filter(
                AuditLog.action == "host_capability_converge_request",
                AuditLog.resource_id == sample_host.id,
            )
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert req_row is not None
        assert (req_row.details or {}).get("console_run_id") == run_id
        assert (req_row.details or {}).get("entry") == "hot_update"

        r_st = client.get(
            f"/api/v1/hosts/{sample_host.id}/capabilities/status",
            headers=auth_headers,
        )
        assert r_st.status_code == 200, r_st.text
        body = r_st.json()
        assert body["status"] == "failed"
        assert body["console_status"] == "FAILED"
        assert body["console_run_id"] == run_id
        assert body["exit_code"] == 2

        # 2) Fast-fail race: outcome timestamp slightly earlier than request timestamp for same run_id
        out_row = (
            db_session.query(AuditLog)
            .filter(
                AuditLog.action == "host_capability_converge",
                AuditLog.resource_id == sample_host.id,
            )
            .order_by(AuditLog.id.desc())
            .first()
        )
        assert out_row is not None
        out_row.timestamp = req_row.timestamp - timedelta(milliseconds=50)
        db_session.commit()

        r_race = client.get(
            f"/api/v1/hosts/{sample_host.id}/capabilities/status",
            headers=auth_headers,
        )
        assert r_race.status_code == 200
        assert r_race.json()["status"] == "failed"
        assert r_race.json()["console_run_id"] == run_id

        # 3) Historical outcome without request row still replays failed (never idle)
        db_session.delete(req_row)
        db_session.commit()
        r_orphan = client.get(
            f"/api/v1/hosts/{sample_host.id}/capabilities/status",
            headers=auth_headers,
        )
        assert r_orphan.status_code == 200
        assert r_orphan.json()["status"] == "failed"
        assert r_orphan.json()["console_run_id"] == run_id

        # 4) Newer request for a different run without outcome -> status == lost
        lost_req = AuditLog(
            action="host_capability_converge_request",
            resource_type="host",
            resource_id=sample_host.id,
            details={"host_id": sample_host.id, "console_run_id": "con-lost-run"},
            timestamp=out_row.timestamp + timedelta(seconds=5),
        )
        db_session.add(lost_req)
        db_session.commit()
        r_lost = client.get(
            f"/api/v1/hosts/{sample_host.id}/capabilities/status",
            headers=auth_headers,
        )
        assert r_lost.status_code == 200
        assert r_lost.json()["status"] == "lost"
        assert r_lost.json()["console_run_id"] == "con-lost-run"
    finally:
        RunConsole._reset_for_tests()


def test_disable_converge_accepts_standby_empty_bridge_and_blocks_lingering_job_session(
    client, admin_headers, sample_host, sample_device, db_session, monkeypatch, tmp_path, ed25519_keypair
):
    """PR 2 API closure: idle warm standby bridge passes disable converge, while lingering source='job' RELEASING session returns 409."""
    RunConsole._reset_for_tests()
    rc = RunConsole.instance().configure(log_root=str(tmp_path))

    client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "disabled"},
        headers=admin_headers,
    )
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        "backend.api.routes.hosts.check_management_credentials",
        lambda _h: (True, [], 200, "ok"),
    )

    # 1) Lingering source='job' RELEASING session (after JobInstance reached FAILED) blocks disable converge with 409
    from backend.models.device_lease import DeviceLease
    from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
    from backend.models.job import JobInstance
    from backend.models.plan import Plan
    from backend.models.plan_run import PlanRun

    now = datetime.now(timezone.utc)
    plan = Plan(name="p-disable-lingering-job")
    db_session.add(plan)
    db_session.flush()
    pr = PlanRun(plan_id=plan.id, status=PlanRunStatus.FAILED.value, run_type="MANUAL", plan_snapshot={})
    db_session.add(pr)
    db_session.flush()
    job_done = JobInstance(
        plan_run_id=pr.id,
        plan_id=plan.id,
        host_id=sample_host.id,
        device_id=sample_device.id,
        status=JobStatus.FAILED.value,
        pipeline_def={},
    )
    db_session.add(job_done)
    db_session.flush()
    lease = DeviceLease(
        device_id=sample_device.id,
        host_id=sample_host.id,
        job_id=job_done.id,
        lease_type=LeaseType.JOB.value,
        status=LeaseStatus.RELEASED.value,
        lease_generation=1,
        fencing_token=f"{sample_device.id}:1",
        agent_instance_id="agent-disable-test",
        acquired_at=now - timedelta(minutes=2),
        renewed_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=5),
    )
    db_session.add(lease)
    db_session.flush()
    lingering = DeviceNetworkSession(
        host_id=sample_host.id,
        device_id=sample_device.id,
        resource_type="usb_net",
        source="job",
        plan_run_id=pr.id,
        job_instance_id=job_done.id,
        lease_id=lease.id,
        status="RELEASING",
        generation=1,
        egress="direct",
    )
    db_session.add(lingering)
    db_session.commit()

    r_blocked = client.post(
        f"/api/v1/hosts/{sample_host.id}/capabilities/converge",
        json={"capabilities": ["usb_net"]},
        headers=admin_headers,
    )
    assert r_blocked.status_code == 409, r_blocked.text
    assert r_blocked.json()["detail"]["code"] == "HOST_HAS_ACTIVE_NETWORK_SESSIONS"
    db_session.expire_all()
    assert not in_maintenance_window(db_session.get(Host, sample_host.id).maintenance_until)

    # 2) Once session is RELEASED, idle warm standby bridge (facility_state='enabled_standby') enters RunConsole cleanly
    lingering.status = "RELEASED"
    db_session.commit()

    monkeypatch.setattr(
        "backend.api.routes.hosts.verify_usbnet_host_idle_readonly",
        lambda _h: {
            "status": "idle",
            "reason": "verified_idle_with_standby_facility",
            "residuals": [],
            "facility_state": "enabled_standby",
            "standby_bridges": ["br-stpusb-dir"],
            "standby_egresses": ["direct"],
        },
    )
    monkeypatch.setattr(
        hc_svc,
        "prepare_capability_converge",
        lambda host_id, **_kw: {
            "ok": True,
            "host_id": host_id,
            "ip": sample_host.ip,
            "cmd": [sys.executable, "-c", "print('teardown and disable ok')"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: None,
            "cmd_line": "python -c ...",
        },
    )
    try:
        r_ok = client.post(
            f"/api/v1/hosts/{sample_host.id}/capabilities/converge",
            json={"capabilities": ["usb_net"]},
            headers=admin_headers,
        )
        assert r_ok.status_code == 200, r_ok.text
        run_id = r_ok.json()["console_run_id"]
        assert run_id
        rc._runs[run_id]._thread.join(timeout=5.0)
        db_session.expire_all()
        pol = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        assert pol.convergence_stage == "pending_verify"
        assert not in_maintenance_window(db_session.get(Host, sample_host.id).maintenance_until)
    finally:
        RunConsole._reset_for_tests()


def test_policy_put_rejects_invalid_egress_profiles_and_accepts_valid_profile(
    client, admin_headers, sample_host, db_session, ed25519_keypair
):
    """A7 defect #2 regression: PUT /capabilities/usb_net/policy rejects invalid egress_profiles with 422."""
    # Invalid key dns_servers (exact A7 failure shape) -> 422 INVALID_EGRESS_PROFILES, nothing persisted
    r_bad = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={
            "target_state": "enabled",
            "allowed_usb_ports": ["1-1.2"],
            "allowed_egresses": ["direct"],
            "usbnet_max_devices": 4,
            "egress_profiles": {"direct": {"dns_servers": ["223.5.5.5", "223.6.6.6"]}},
        },
        headers=admin_headers,
    )
    assert r_bad.status_code == 422, r_bad.text
    assert r_bad.json()["detail"]["code"] == "INVALID_EGRESS_PROFILES"
    assert (
        db_session.query(HostCapabilityPolicy)
        .filter_by(host_id=sample_host.id, capability_id="usb_net")
        .first()
        is None
    )

    # Round 1 review blocking finding: target_state="enabled" + allowed_egresses containing "vpn"
    # with egress_profiles omitted (None) MUST be rejected upfront with 422 INVALID_EGRESS_PROFILES
    r_vpn_omitted = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={
            "target_state": "enabled",
            "allowed_usb_ports": ["1-1.2"],
            "allowed_egresses": ["direct", "vpn"],
            "usbnet_max_devices": 4,
        },
        headers=admin_headers,
    )
    assert r_vpn_omitted.status_code == 422, r_vpn_omitted.text
    assert r_vpn_omitted.json()["detail"]["code"] == "INVALID_EGRESS_PROFILES"
    assert "vpn" in r_vpn_omitted.json()["detail"]["message"]

    # Valid profile -> 200 with normalized fields
    r_good = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={
            "target_state": "enabled",
            "allowed_usb_ports": ["1-1.2"],
            "allowed_egresses": ["direct"],
            "usbnet_max_devices": 4,
            "egress_profiles": {
                "direct": {
                    "bridge": "br-stpusb-dir",
                    "subnet_cidr": "10.200.0.0/22",
                    "upstream_dns": ["223.5.5.5", "223.6.6.6"],
                    "uplink_iface": None,
                    "local_dns_forward": False,
                    "vpn_gateway_ips": [],
                }
            },
        },
        headers=admin_headers,
    )
    assert r_good.status_code == 200, r_good.text
    assert r_good.json()["egress_profiles"]["direct"]["upstream_dns"] == ["223.5.5.5", "223.6.6.6"]

    # M5 coverage: if existing DB row contains corrupted egress_profiles, PUT target_state="enabled"
    # without sending egress_profiles MUST re-validate & reject the corrupted DB profile (422)
    pol_existing = (
        db_session.query(HostCapabilityPolicy)
        .filter_by(host_id=sample_host.id, capability_id="usb_net")
        .one()
    )
    pol_existing.egress_profiles = {"direct": {"dns_servers": ["223.5.5.5"]}}
    db_session.commit()

    r_existing_bad = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={
            "target_state": "enabled",
            "allowed_usb_ports": ["1-1.2"],
            "allowed_egresses": ["direct"],
            "usbnet_max_devices": 4,
        },
        headers=admin_headers,
    )
    assert r_existing_bad.status_code == 422, r_existing_bad.text
    assert r_existing_bad.json()["detail"]["code"] == "INVALID_EGRESS_PROFILES"


def test_rollback_disabled_to_enabled_syncs_policy_target_state_and_reaches_ready_on_heartbeat(
    client, admin_headers, sample_host, db_session, monkeypatch, tmp_path, ed25519_keypair
):
    """A7 defect #1 regression: rollback from disabled -> enabled syncs policy.target_state='enabled' & reaches 'ready' on heartbeat."""
    RunConsole._reset_for_tests()
    rc = RunConsole.instance().configure(log_root=str(tmp_path))

    # Host currently disabled_by_policy, with a captured pre-disable enabled rollback_snapshot
    r_dis = client.put(
        f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/policy",
        json={"target_state": "disabled"},
        headers=admin_headers,
    )
    assert r_dis.status_code == 200, r_dis.text

    pol = (
        db_session.query(HostCapabilityPolicy)
        .filter_by(host_id=sample_host.id, capability_id="usb_net")
        .one()
    )
    pol.convergence_stage = "disabled_by_policy"
    pol.rollback_snapshot = {
        "capability_id": "usb_net",
        "usbnet_enabled": True,
        "allowed_usb_ports": ["1-1.1", "1-1.2"],
        "allowed_egresses": ["direct"],
        "usbnet_max_devices": 16,
        "egress_profiles": {
            "direct": {
                "bridge": "br-stpusb-dir",
                "subnet_cidr": "10.200.0.0/22",
                "upstream_dns": ["223.5.5.5", "223.6.6.6"],
                "uplink_iface": None,
                "local_dns_forward": False,
                "vpn_gateway_ips": [],
            }
        },
        "previous_version": "usbnet/grant-v1",
        "wrapper_capabilities": [
            "apply-code",
            "install-schema",
            "write-version",
            "write-digest",
            "sync-env",
            "fix-ownership",
            "deps-marker",
            "restart",
            "sync-env/retired-keys",
        ],
    }
    pol.rollback_snapshot_digest = "sha256:" + "e" * 64
    db_session.commit()

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        "backend.api.routes.hosts.check_management_credentials",
        lambda _h: (True, [], 200, "ok"),
    )
    monkeypatch.setattr(
        "backend.api.routes.hosts.verify_usbnet_host_idle_readonly",
        lambda _h: {"status": "idle", "reason": "verified_idle", "residuals": []},
    )
    monkeypatch.setattr(
        hc_svc,
        "prepare_capability_converge",
        lambda host_id, **_kw: {
            "ok": True,
            "host_id": host_id,
            "ip": sample_host.ip,
            "cmd": [sys.executable, "-c", "print('rollback to enabled ok')"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: None,
            "cmd_line": "python -c ...",
        },
    )

    try:
        r_rb = client.post(
            f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/rollback",
            json={"reason": "A7 rollback disabled -> enabled"},
            headers=admin_headers,
        )
        assert r_rb.status_code == 200, r_rb.text
        run_id = r_rb.json()["console_run_id"]
        rc._runs[run_id]._thread.join(timeout=5.0)

        db_session.expire_all()
        pol_mid = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        assert pol_mid.target_state == "enabled"
        assert pol_mid.convergence_stage == "pending_verify"
        assert pol_mid.allowed_usb_ports == ["1-1.1", "1-1.2"]
        assert pol_mid.usbnet_max_devices == 16
        assert pol_mid.egress_profiles["direct"]["upstream_dns"] == ["223.5.5.5", "223.6.6.6"]

        # Subsequent Agent heartbeat declaring usb_net MUST confirm straight to "ready" (NOT "conflict")
        r_hb = client.post(
            "/api/v1/heartbeat",
            json={
                "host_id": sample_host.id,
                "status": "ONLINE",
                "agent_instance_id": "inst-rb-enabled",
                "capabilities": ["scan_round_v1", "usb_net"],
                "usbnet_max_devices": 16,
            },
        )
        assert r_hb.status_code == 200, r_hb.text

        db_session.expire_all()
        pol_ready = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        assert pol_ready.target_state == "enabled"
        assert pol_ready.convergence_stage == "ready"
        assert pol_ready.last_error is None
        assert pol_ready.current_digest == pol_ready.target_digest
        assert pol_ready.confirmed_instance_id == "inst-rb-enabled"

        # Verify /capabilities API matrix projects ready=True immediately
        r_mat = client.get(f"/api/v1/hosts/{sample_host.id}/capabilities", headers=admin_headers)
        assert r_mat.status_code == 200, r_mat.text
        usb_row = {c["capability_id"]: c for c in r_mat.json()["capabilities"]}["usb_net"]
        assert usb_row["target_state"] == "enabled"
        assert usb_row["convergence_stage"] == "ready"
        assert usb_row["ready"] is True

        # Non-blocking #2 regression: legacy 3-key snapshot & snapshot missing egress_profiles
        # must normalize via _resolve_effective_egress_profiles instead of leaking stale policy.egress_profiles
        pol_ready.target_state = "disabled"
        pol_ready.convergence_stage = "disabled_by_policy"
        pol_ready.egress_profiles = {
            "direct": {
                "bridge": "br-stpusb-dir",
                "subnet_cidr": "10.200.0.0/22",
                "upstream_dns": ["1.1.1.1"],
                "uplink_iface": None,
                "local_dns_forward": False,
                "vpn_gateway_ips": [],
            }
        }
        pol_ready.rollback_snapshot = {
            "capability_id": "usb_net",
            "usbnet_enabled": True,
            "allowed_usb_ports": ["1-1.1"],
            "allowed_egresses": ["direct"],
            "usbnet_max_devices": 8,
            # Snapshot has NO egress_profiles -> must default to standard direct profile, NOT stale 1.1.1.1
            "previous_version": "usbnet/grant-v1",
            "wrapper_capabilities": pol_ready.rollback_snapshot["wrapper_capabilities"],
        }
        db_session.commit()

        r_rb2 = client.post(
            f"/api/v1/hosts/{sample_host.id}/capabilities/usb_net/rollback",
            json={"reason": "rollback snapshot without egress_profiles"},
            headers=admin_headers,
        )
        assert r_rb2.status_code == 200, r_rb2.text
        run_id2 = r_rb2.json()["console_run_id"]
        rc._runs[run_id2]._thread.join(timeout=5.0)

        db_session.expire_all()
        pol_rb2 = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        assert pol_rb2.target_state == "enabled"
        assert pol_rb2.egress_profiles["direct"]["upstream_dns"] == ["223.5.5.5", "223.6.6.6"]
        assert pol_rb2.egress_profiles["direct"]["local_dns_forward"] is False
        assert pol_rb2.egress_profiles["direct"]["vpn_gateway_ips"] == []
    finally:
        RunConsole._reset_for_tests()

