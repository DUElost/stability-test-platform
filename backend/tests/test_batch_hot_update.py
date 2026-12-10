"""Tests for batch_hot_update.py capability convergence, RunConsole waiting & exit codes (B17-U3 / #4392)."""

from __future__ import annotations

import shutil
import sys
from unittest.mock import MagicMock

from backend.models.enums import HostStatus
from backend.models.host import HostCapabilityPolicy
from backend.scripts import batch_hot_update as bhu
from backend.services import host_capabilities as hc_svc
from backend.services.artifact_digest import ConvergencePlan
from backend.services.run_console import RunConsole


def _json_resp(status_code: int, payload: dict):
    resp = MagicMock(status_code=status_code)
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


class _FakeApiClient:
    def __init__(self, *, hosts: list[dict], post_fn, get_fn):
        self._hosts = hosts
        self._post_fn = post_fn
        self._get_fn = get_fn
        self.post_calls: list[tuple[str, dict | None]] = []
        self.get_calls: list[str] = []

    def get(self, path: str, params=None):
        self.get_calls.append(path)
        if path == "/api/v1/hosts":
            return _json_resp(200, {"items": self._hosts, "total": len(self._hosts)})
        return self._get_fn(path, params)

    def post(self, path: str, params=None):
        self.post_calls.append((path, params))
        return self._post_fn(path, params)


def test_http_exits_nonzero_on_no_id_blocked_and_partial_failed(capsys):
    hosts = [{"id": "h1", "hostname": "h1", "status": "ONLINE", "active_jobs": []}]

    def _post(_path, _params):
        return _json_resp(
            200,
            {
                "ok": True,
                "host_id": "h1",
                "converged": False,
                "code_status": "matched",
                "capability_status": "blocked",
                "capability_console_run_id": None,
                "capability_room": None,
                "capability_outcomes": {
                    "usb_net": {
                        "capability_id": "usb_net",
                        "target_state": "enabled",
                        "status": "blocked",
                        "error_code": "MISSING_MANAGEMENT_CREDS",
                        "missing_items": ["ansible-playbook", "sshpass"],
                        "message": "missing ansible",
                    }
                },
            },
        )

    client = _FakeApiClient(hosts=hosts, post_fn=_post, get_fn=lambda _p, _q: _json_resp(404, {}))
    rc = bhu._hot_update_http(
        client,
        expected_code="abc123",
        include_active=False,
        abort_running_jobs=False,
        retry_abort_pending=False,
        capability_poll_interval=0.01,
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "blocked=1" in out
    assert "MISSING_MANAGEMENT_CREDS" in out

    # Explicit --ignore-capabilities passes code_only=true and exits 0
    def _post_code_only(_path, params):
        assert params == {"code_only": "true"}
        return _json_resp(
            200,
            {
                "ok": True,
                "host_id": "h1",
                "converged": False,
                "code_status": "matched",
                "capability_status": "skipped",
                "capability_console_run_id": None,
                "capability_outcomes": {},
            },
        )

    client2 = _FakeApiClient(
        hosts=hosts, post_fn=_post_code_only, get_fn=lambda _p, _q: _json_resp(404, {})
    )
    rc_ignored = bhu._hot_update_http(
        client2,
        expected_code="abc123",
        include_active=False,
        abort_running_jobs=False,
        retry_abort_pending=False,
        ignore_capabilities=True,
        capability_poll_interval=0.01,
    )
    assert rc_ignored == 0


def test_http_waits_for_capability_console_run_id_and_enforces_pending_verify_gate(capsys):
    hosts = [{"id": "h2", "hostname": "h2", "status": "ONLINE", "active_jobs": []}]
    status_seq = iter(
        [
            {
                "host_id": "h2",
                "status": "running",
                "console_run_id": "con-cap-1",
                "console_status": "RUNNING",
                "console_found": True,
                "room": "console:con-cap-1",
            },
            {
                "host_id": "h2",
                "status": "succeeded",
                "console_run_id": "con-cap-1",
                "console_status": "SUCCESS",
                "console_found": False,
                "room": None,
            },
        ]
    )

    def _post(_path, _params):
        return _json_resp(
            200,
            {
                "ok": True,
                "host_id": "h2",
                "converged": False,
                "code_status": "matched",
                "capability_status": "in_progress",
                "capability_console_run_id": "con-cap-1",
                "capability_room": "console:con-cap-1",
                "capability_outcomes": {
                    "usb_net": {
                        "capability_id": "usb_net",
                        "target_state": "enabled",
                        "status": "in_progress",
                        "missing_items": [],
                    }
                },
            },
        )

    def _get(path, _params):
        if path == "/api/v1/hosts/h2/capabilities/status":
            return _json_resp(200, next(status_seq))
        if path == "/api/v1/hosts/h2/capabilities":
            return _json_resp(
                200,
                {
                    "host_id": "h2",
                    "agent_capabilities": [],
                    "capabilities": [
                        {
                            "capability_id": "usb_net",
                            "target_state": "enabled",
                            "convergence_stage": "pending_verify",
                            "reported": False,
                            "ready": False,
                            "missing_items": ["heartbeat_verify"],
                        },
                        {
                            "capability_id": "flash",
                            "target_state": "unconfigured",
                            "convergence_stage": "unconfigured",
                            "reported": False,
                            "ready": False,
                            "missing_items": [],
                        },
                    ],
                },
            )
        return _json_resp(404, {})

    client = _FakeApiClient(hosts=hosts, post_fn=_post, get_fn=_get)
    rc_default = bhu._hot_update_http(
        client,
        expected_code="abc123",
        include_active=False,
        abort_running_jobs=False,
        retry_abort_pending=False,
        allow_pending_verify=False,
        capability_poll_interval=0.01,
    )
    out = capsys.readouterr().out
    assert rc_default == 1
    assert "pending_verify=1" in out
    assert client.get_calls.count("/api/v1/hosts/h2/capabilities/status") == 2

    # Same RunConsole flow with allow_pending_verify=True exits 0
    status_seq2 = iter(
        [
            {
                "host_id": "h2",
                "status": "succeeded",
                "console_run_id": "con-cap-2",
                "console_status": "SUCCESS",
                "console_found": False,
                "room": None,
            }
        ]
    )
    client2 = _FakeApiClient(
        hosts=hosts,
        post_fn=lambda _p, _q: _json_resp(
            200,
            {
                "ok": True,
                "host_id": "h2",
                "converged": False,
                "code_status": "matched",
                "capability_status": "in_progress",
                "capability_console_run_id": "con-cap-2",
                "capability_outcomes": {},
            },
        ),
        get_fn=lambda path, _q: (
            _json_resp(200, next(status_seq2))
            if path.endswith("/capabilities/status")
            else _json_resp(
                200,
                {
                    "host_id": "h2",
                    "capabilities": [
                        {
                            "capability_id": "usb_net",
                            "target_state": "enabled",
                            "convergence_stage": "pending_verify",
                            "reported": False,
                            "ready": False,
                            "missing_items": ["heartbeat_verify"],
                        }
                    ],
                },
            )
        ),
    )
    rc_allowed = bhu._hot_update_http(
        client2,
        expected_code="abc123",
        include_active=False,
        abort_running_jobs=False,
        retry_abort_pending=False,
        allow_pending_verify=True,
        capability_poll_interval=0.01,
    )
    assert rc_allowed == 0


def test_http_partial_failed_from_console_failure_always_exits_nonzero_unless_ignored(capsys):
    hosts = [{"id": "h3", "hostname": "h3", "status": "ONLINE", "active_jobs": []}]
    client = _FakeApiClient(
        hosts=hosts,
        post_fn=lambda _p, _q: _json_resp(
            200,
            {
                "ok": True,
                "host_id": "h3",
                "converged": False,
                "code_status": "updated",
                "capability_status": "in_progress",
                "capability_console_run_id": "con-fail",
                "capability_outcomes": {},
            },
        ),
        get_fn=lambda path, _q: (
            _json_resp(
                200,
                {
                    "host_id": "h3",
                    "status": "failed",
                    "console_run_id": "con-fail",
                    "console_status": "FAILED",
                    "console_found": False,
                    "room": None,
                },
            )
            if path.endswith("/capabilities/status")
            else _json_resp(
                200,
                {
                    "host_id": "h3",
                    "capabilities": [
                        {
                            "capability_id": "usb_net",
                            "target_state": "enabled",
                            "convergence_stage": "failed",
                            "reported": False,
                            "ready": False,
                            "missing_items": [],
                            "last_error": "converge FAILED (rc=2)",
                        },
                        {
                            "capability_id": "flash",
                            "target_state": "enabled",
                            "convergence_stage": "ready",
                            "reported": True,
                            "ready": True,
                            "missing_items": [],
                        },
                    ],
                },
            )
        ),
    )
    rc = bhu._hot_update_http(
        client,
        expected_code="abc123",
        include_active=False,
        abort_running_jobs=False,
        retry_abort_pending=False,
        allow_pending_verify=True,  # partial_failed MUST NOT be bypassed by allow_pending_verify
        capability_poll_interval=0.01,
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "partial_failed=1" in out


def test_direct_mode_capability_blocked_and_runconsole_wait_exit_codes(
    db_session, sample_host, monkeypatch, tmp_path, capsys
):
    """--direct mode evaluates capabilities, waits for RunConsole, and enforces exit codes."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from backend.core.settings.network_supply import reset_network_supply_settings_cache

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    reset_network_supply_settings_cache()

    digest = "sha256:" + "d" * 64
    sample_host.status = HostStatus.ONLINE.value
    sample_host.ip = "10.217.88.10"
    sample_host.agent_artifact_digest = digest
    db_session.add(
        HostCapabilityPolicy(
            host_id=sample_host.id,
            capability_id="usb_net",
            target_state="enabled",
            convergence_stage="missing",
            allowed_usb_ports=["1-1.2"],
            allowed_egresses=["direct"],
            usbnet_max_devices=4,
            policy_version=1,
            missing_items=["convergence_required"],
        )
    )
    db_session.commit()

    monkeypatch.setattr(
        "backend.services.artifact_digest.plan_convergence",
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

    # 1) Missing management creds in --direct mode -> partial_failed=1 (flash unconfigured + usb_net blocked), rc=1
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    rc_blocked = bhu._hot_update_direct(
        include_active=False,
        abort_running_jobs=False,
        capability_poll_interval=0.01,
    )
    out1 = capsys.readouterr().out
    assert rc_blocked == 1
    assert "partial_failed=1" in out1
    assert "MISSING_MANAGEMENT_CREDS" in out1

    # 2) Valid creds + RunConsole completes -> waits until pending_verify -> rc=1 default, rc=0 with allow_pending_verify
    RunConsole._reset_for_tests()
    RunConsole.instance().configure(log_root=str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        hc_svc,
        "check_management_credentials",
        lambda _h: (True, [], 200, "ok"),
    )
    monkeypatch.setattr(
        hc_svc,
        "prepare_capability_converge",
        lambda host_id, **_kw: {
            "ok": True,
            "host_id": host_id,
            "ip": sample_host.ip,
            "cmd": [sys.executable, "-c", "import time; time.sleep(0.05)"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: None,
            "cmd_line": "python -c ...",
        },
    )

    rc_pv = bhu._hot_update_direct(
        include_active=False,
        abort_running_jobs=False,
        allow_pending_verify=False,
        capability_poll_interval=0.01,
    )
    out2 = capsys.readouterr().out
    assert rc_pv == 1
    assert "pending_verify=1" in out2

    # Second pass while stage is pending_verify with allow_pending_verify=True -> rc=0
    rc_allowed = bhu._hot_update_direct(
        include_active=False,
        abort_running_jobs=False,
        allow_pending_verify=True,
        capability_poll_interval=0.01,
    )
    assert rc_allowed == 0

    # 3) Explicit ignore_capabilities -> rc=0
    rc_ignored = bhu._hot_update_direct(
        include_active=False,
        abort_running_jobs=False,
        ignore_capabilities=True,
        capability_poll_interval=0.01,
    )
    assert rc_ignored == 0
    reset_network_supply_settings_cache()


def test_direct_mode_waits_for_existing_in_progress_runconsole_when_code_matched(
    db_session, sample_host, monkeypatch, capsys
):
    """R1 counterexample: matched code + in_progress RunConsole MUST wait for terminal state."""
    digest = "sha256:" + "e" * 64
    sample_host.status = HostStatus.ONLINE.value
    sample_host.ip = "10.217.88.11"
    sample_host.agent_artifact_digest = digest
    usb_policy = HostCapabilityPolicy(
        host_id=sample_host.id,
        capability_id="usb_net",
        target_state="enabled",
        convergence_stage="in_progress",
        allowed_usb_ports=["1-1.2"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        policy_version=1,
        missing_items=[],
    )
    db_session.add(usb_policy)
    db_session.commit()

    monkeypatch.setattr(
        "backend.services.artifact_digest.plan_convergence",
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

    # Case 1: Active RunConsole finishes as FAILED after 2 polls -> partial_failed & rc=1
    poll_state = {"active_checks": 0, "terminal": "FAILED", "stage": "failed"}

    def _fake_active_id(hid: str) -> str | None:
        if hid != sample_host.id:
            return None
        poll_state["active_checks"] += 1
        if poll_state["active_checks"] < 3:
            return "con-existing-1"
        row = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=sample_host.id, capability_id="usb_net")
            .one()
        )
        row.convergence_stage = poll_state["stage"]
        db_session.commit()
        return None

    def _fake_snap(run_id: str) -> dict:
        assert run_id == "con-existing-1"
        if poll_state["active_checks"] < 3:
            return {"found": True, "status": "RUNNING"}
        return {"found": True, "status": poll_state["terminal"]}

    monkeypatch.setattr(hc_svc, "get_active_capability_console_id", _fake_active_id)
    monkeypatch.setattr(hc_svc, "capability_outcome_snapshot", _fake_snap)

    rc_failed = bhu._hot_update_direct(
        include_active=False,
        abort_running_jobs=False,
        allow_pending_verify=True,
        capability_poll_interval=0.01,
    )
    out_failed = capsys.readouterr().out
    assert rc_failed == 1
    assert poll_state["active_checks"] >= 3
    assert "WAIT " in out_failed
    assert "con-existing-1" in out_failed
    assert "partial_failed=1" in out_failed

    # Case 2: Active RunConsole finishes as SUCCESS -> pending_verify -> rc=1 by default
    usb_policy.convergence_stage = "in_progress"
    db_session.commit()
    poll_state.update({"active_checks": 0, "terminal": "SUCCESS", "stage": "pending_verify"})

    rc_pv = bhu._hot_update_direct(
        include_active=False,
        abort_running_jobs=False,
        allow_pending_verify=False,
        capability_poll_interval=0.01,
    )
    out_pv = capsys.readouterr().out
    assert rc_pv == 1
    assert poll_state["active_checks"] >= 3
    assert "pending_verify=1" in out_pv

    # Case 3: With allow_pending_verify=True and console SUCCESS -> pending_verify -> rc=0
    usb_policy.convergence_stage = "in_progress"
    db_session.commit()
    poll_state.update({"active_checks": 0, "terminal": "SUCCESS", "stage": "pending_verify"})

    rc_allowed = bhu._hot_update_direct(
        include_active=False,
        abort_running_jobs=False,
        allow_pending_verify=True,
        capability_poll_interval=0.01,
    )
    assert rc_allowed == 0
