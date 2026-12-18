"""B13 S2 Agent tests: bulk_usb_net control RPC and manual usb_net preservation in PipelineEngine."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock

from backend.agent.control_handler import ControlHandlerDeps, build_control_handler
from backend.agent.pipeline_engine import PipelineEngine
from backend.agent.script_packages import ResolvedScript


def _handler():
    deps = ControlHandlerDeps(
        job_runner_state=MagicMock(),
        coordinator=MagicMock(),
        operation_scheduler=MagicMock(),
        heartbeat_thread=MagicMock(),
    )
    return build_control_handler(
        deps=deps,
        mq_producer=MagicMock(),
        host_id="host-s2-ag",
        api_url="http://127.0.0.1:8000",
        agent_secret="sec",
        adb_path="adb",
        local_db=MagicMock(),
        active_jobs_lock=MagicMock(),
        active_job_ids=set(),
        ensure_adb_server=MagicMock(return_value=True),
    )


def test_agent_bulk_usb_net_rejects_non_whitelist_script():
    handle = _handler()
    assert handle(
        {
            "command": "bulk_usb_net",
            "payload": {
                "action": "enable",
                "script": {
                    "name": "evil_script",
                    "version": "1.0.0",
                    "script_type": "python",
                    "nfs_path": "evil/1.0.0",
                    "package_sha256": "a" * 64,
                },
                "items": [{"serial": "SER1"}],
            },
        }
    ) == {"ok": False, "error": "invalid setup_network script descriptor"}


def test_agent_bulk_usb_net_runs_packaged_enable_and_disable(monkeypatch, tmp_path):
    handle = _handler()
    setup_file = tmp_path / "setup_network.py"
    teardown_file = tmp_path / "teardown_network.py"
    setup_file.write_text("# setup\n", encoding="utf-8")
    teardown_file.write_text("# teardown\n", encoding="utf-8")

    def fake_resolve(entry):
        if entry.name == "setup_network":
            return ResolvedScript(path=str(setup_file), cwd=str(tmp_path))
        return ResolvedScript(path=str(teardown_file), cwd=str(tmp_path))

    seen_envs: list[dict] = []

    def fake_run(_argv, **kwargs):
        env = dict(kwargs["env"])
        seen_envs.append(env)
        serial = env["STP_DEVICE_SERIAL"]
        if env["STP_SCRIPT_SOURCE"] and "setup_network" in kwargs["env"].get("STP_STEP_PARAMS", "") or _argv[1].endswith("setup_network.py"):
            if serial == "SER_OK":
                return MagicMock(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "metrics": {"assigned_ip": "10.200.0.42", "prior_wifi_on": "1"},
                    }) + "\n",
                    stderr="",
                )
            return MagicMock(
                returncode=0,
                stdout=json.dumps({
                    "success": False,
                    "error_message": "non-MTK device",
                    "metrics": {"resource_type": "usb_net", "rollback_clean": True},
                }) + "\n",
                stderr="",
            )
        return MagicMock(
            returncode=0,
            stdout=json.dumps({
                "success": True,
                "disarm_result": "confirmed",
                "readback": "clear",
                "evidence": {"mode": "disarm", "device_usb_state": "adb", "host_bridge_detached": True},
            }) + "\n",
            stderr="",
        )

    monkeypatch.setattr("backend.agent.control_handler.resolve_script_path", fake_resolve)
    monkeypatch.setattr("backend.agent.control_handler.inject_required_tools", lambda _p, _e: None)
    monkeypatch.setattr("backend.agent.control_handler.subprocess.run", fake_run)

    ack_en = handle({
        "command": "bulk_usb_net",
        "payload": {
            "action": "enable",
            "script": {
                "name": "setup_network",
                "version": "1.0.0",
                "script_type": "python",
                "nfs_path": "setup_network/1.0.0/setup_network.py",
                "package_sha256": "b" * 64,
            },
            "items": [
                {
                    "serial": "SER_OK",
                    "device_id": 11,
                    "session_id": 101,
                    "generation": 1,
                    "params": {"resource_type": "usb_net", "egress": "direct"},
                    "network_session": {"session_id": 101, "generation": 1, "usbnet_grant": "tok"},
                },
                {
                    "serial": "SER_FAIL",
                    "device_id": 12,
                    "session_id": 102,
                    "generation": 1,
                    "params": {"resource_type": "usb_net", "egress": "direct"},
                    "network_session": {"session_id": 102, "generation": 1, "usbnet_grant": "tok2"},
                },
            ],
        },
    })
    assert ack_en["ok"] is True
    by_ser = {r["serial"]: r for r in ack_en["results"]}
    assert by_ser["SER_OK"]["ok"] is True
    assert by_ser["SER_OK"]["metrics"]["assigned_ip"] == "10.200.0.42"
    assert by_ser["SER_FAIL"]["ok"] is False
    assert by_ser["SER_FAIL"]["rollback_clean"] is True
    assert "non-MTK" in by_ser["SER_FAIL"]["error"]
    assert seen_envs[0]["STP_HOST_ID"] == "host-s2-ag"
    assert json.loads(seen_envs[0]["STP_NETWORK_SESSION"])["usbnet_grant"] == "tok"

    ack_dis = handle({
        "command": "bulk_usb_net",
        "payload": {
            "action": "disable",
            "script": {
                "name": "teardown_network",
                "version": "1.0.0",
                "script_type": "python",
                "nfs_path": "teardown_network/1.0.0/teardown_network.py",
                "package_sha256": "c" * 64,
            },
            "items": [
                {
                    "serial": "SER_OK",
                    "device_id": 11,
                    "session_id": 101,
                    "generation": 1,
                    "params": {"mode": "disarm"},
                    "network_session": {"session_id": 101, "generation": 1, "source": "manual"},
                },
            ],
        },
    })
    assert ack_dis["ok"] is True
    assert ack_dis["results"][0]["ok"] is True
    assert ack_dis["results"][0]["disarm_result"] == "confirmed"


def test_pipeline_engine_preserves_reused_manual_usbnet_without_footprint_or_disarm():
    mq = MagicMock()
    engine = PipelineEngine(
        adb=MagicMock(adb_path="adb"),
        serial="SER-MAN",
        run_id=88,
        mq_producer=mq,
        host_id="host-s2",
        nfs_root="/tmp/nfs",
        network_session={
            "session_id": 99,
            "generation": 3,
            "source": "manual",
            "reused_manual": True,
            "resource_type": "usb_net",
            "egress": "direct",
        },
    )
    ok_init = engine._run_step_with_permit(
        "init",
        {"step_id": "net_in", "action": "script:setup_network", "version": "1.0.0", "params": {}},
    )
    ok_td = engine._run_step_with_permit(
        "teardown",
        {"step_id": "net_td", "action": "script:teardown_network", "version": "1.0.0", "params": {"mode": "disarm"}},
    )
    assert ok_init is True
    assert ok_td is True
    assert engine._footprint_families == set()
    assert engine._disarm_results == {}


def test_control_handler_bulk_usbnet_timeout_triggers_fallback_rollback(monkeypatch, tmp_path):
    handle = _handler()
    setup_file = tmp_path / "setup_network.py"
    setup_file.write_text("# setup\n", encoding="utf-8")

    def fake_resolve(entry):
        return ResolvedScript(path=str(setup_file), cwd=str(tmp_path))

    def fake_run(cmd, env=None, cwd=None, capture_output=True, text=True, timeout=None, check=False):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout or 90)

    td_calls = []

    def fake_teardown(**kwargs):
        td_calls.append(kwargs)
        # First call fails rollback, second succeeds.
        return {"success": len(td_calls) >= 2}

    monkeypatch.setattr("backend.agent.control_handler.resolve_script_path", fake_resolve)
    monkeypatch.setattr("backend.agent.control_handler.inject_required_tools", lambda _p, _e: None)
    monkeypatch.setattr("backend.agent.control_handler.subprocess.run", fake_run)
    monkeypatch.setattr("backend.agent.control_handler.teardown_usbnet_session", fake_teardown)

    ack = handle({
        "command": "bulk_usb_net",
        "payload": {
            "action": "enable",
            "script": {
                "name": "setup_network",
                "version": "1.0.2",
                "script_type": "python",
                "nfs_path": "setup_network/1.0.2/setup_network.py",
                "package_sha256": "d" * 64,
            },
            "items": [
                {
                    "serial": "SER_TO_FAIL",
                    "device_id": 21,
                    "session_id": 201,
                    "generation": 1,
                    "params": {"resource_type": "usb_net"},
                    "network_session": {"session_id": 201, "generation": 1, "usb_devpath": "1-4.1"},
                },
                {
                    "serial": "SER_TO_RECOVER",
                    "device_id": 22,
                    "session_id": 202,
                    "generation": 1,
                    "params": {"resource_type": "usb_net"},
                    "network_session": {"session_id": 202, "generation": 1, "usb_devpath": "1-4.2"},
                },
            ],
        },
    })
    assert ack["ok"] is True
    by_ser = {r["serial"]: r for r in ack["results"]}
    assert by_ser["SER_TO_FAIL"]["ok"] is False
    assert by_ser["SER_TO_FAIL"]["rollback_clean"] is False
    assert by_ser["SER_TO_RECOVER"]["ok"] is False
    assert by_ser["SER_TO_RECOVER"]["rollback_clean"] is True
    assert len(td_calls) == 2


def test_pipeline_engine_record_disarm_parses_json_with_trailing_progress_stderr(monkeypatch):
    engine = PipelineEngine(
        adb=MagicMock(adb_path="adb"),
        serial="SER-DISARM",
        run_id=99,
        mq_producer=MagicMock(),
        host_id="host-s2",
        nfs_root="/tmp/nfs",
    )
    engine._footprint_families = {"usb_net"}
    monkeypatch.setattr(engine, "_disarm_device_identity", lambda: ("MTK", "MLD_NX3"))

    step_output = (
        '{"success": true, "disarm_result": "confirmed", "readback": "clear", '
        '"readback_summary": "clear", "mode": "disarm", '
        '"evidence": {"mode": "disarm", "readback": "clear", "kind": "ok", "success": true, '
        '"device_usb_state": "adb", "host_bridge_detached": true, '
        '"script_name": "teardown_network", "script_version": "1.0.1"}}\n'
        'PROGRESS: {"phase": "usbnet_disarm", "serial": "SER-DISARM"}'
    )
    engine._record_disarm_for_step(
        {
            "step_id": "auto_usbnet_teardown",
            "action": "script:teardown_network",
            "version": "1.0.1",
            "params": {"mode": "disarm"},
        },
        started=True,
        success=True,
        exit_code=0,
        output=step_output,
    )

    entry = engine._disarm_results["usb_net"]
    assert entry["result"] == "confirmed"
    assert entry["readback_summary"] == "clear"
    assert entry["evidence"]["mode"] == "disarm"
    assert entry["evidence"]["success"] is True


def test_init_return_check_preserves_manual_usbnet_for_reused_and_offline_plans_only(monkeypatch, tmp_path):
    """Defect #2 regression: init return-check must preserve ACTIVE manual usb_net for compatible/offline plans,
    never skip for flash / job-owned / non-active residue, and never inject new job's STP_NETWORK_SESSION into _return_check.
    """
    from backend.agent import device_return as dr
    from backend.agent.pipeline_engine import StepResult
    from backend.agent.settings import reset_agent_settings_caches
    from backend.agent.usb_net_manager import UsbNetLedger

    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    reset_agent_settings_caches()
    ledger = UsbNetLedger(ledger_path)

    executed: list[tuple[str, str]] = []
    reported: list[dict] = []

    def fake_exec(engine, family, mode, **_kw):
        executed.append((family, mode))
        return {"result": "confirmed", "step_id": f"return_check.{family}", "evidence": {}}

    monkeypatch.setattr(dr, "execute_registered", fake_exec)
    monkeypatch.setattr(
        dr,
        "report_init_return_check",
        lambda _url, _rid, _tok, family_results: reported.append(family_results),
    )

    def _make_engine(net_sess=None, steps=None, serial="SER-MAN-INIT"):
        e = PipelineEngine(
            adb=MagicMock(adb_path="adb"),
            serial=serial,
            run_id=101,
            mq_producer=MagicMock(),
            host_id="host-init",
            nfs_root="/tmp/nfs",
            api_url="http://cp.invalid",
            local_db=MagicMock(get_state=lambda k: "1" if k == dr.INIT_CHECK_CAPABILITY_KEY else None),
            fencing_token="1:1",
            network_session=net_sess,
        )
        e._current_lifecycle_steps = steps
        return e

    # Case 1: Compatible Plan explicitly reusing ACTIVE manual usb_net -> skip usb_net, keep other families
    executed.clear()
    reported.clear()
    e_reuse = _make_engine(
        net_sess={
            "session_id": 64,
            "generation": 3,
            "source": "manual",
            "reused_manual": True,
            "resource_type": "usb_net",
            "egress": "direct",
        },
        steps=[{"step_id": "net_in", "action": "script:setup_network"}],
    )
    res1 = dr.run_init_checks(e_reuse, StepResult)
    assert res1.success is True
    assert all(fam != "usb_net" for fam, _ in executed)
    assert any(fam == "power-cycle" for fam, _ in executed)
    assert all("usb_net" not in r for r in reported)
    usb_traces = [
        c.kwargs
        for c in e_reuse._mq.send_step_trace.call_args_list
        if c.kwargs.get("step_id") == "return_check.usb_net"
    ]
    assert usb_traces and usb_traces[-1]["status"] == "COMPLETED"
    assert json.loads(usb_traces[-1]["output"]) == {
        "skipped": True,
        "reason": "preserve_manual_usb_net",
        "session_id": 64,
    }

    # Case 2: Non-network, non-flash Plan with ACTIVE manual ledger entry -> skip usb_net
    ledger.register_provisioning(
        session_id=65,
        generation=4,
        serial="SER-MAN-OFF",
        usb_devpath="1-1.2",
        source="manual",
    )
    ledger.update_entry(65, status="ACTIVE", auto_heal_enabled=True)
    executed.clear()
    reported.clear()
    e_off = _make_engine(
        net_sess=None,
        steps=[{"step_id": "work", "action": "script:monkey_launch"}],
        serial="SER-MAN-OFF",
    )
    res2 = dr.run_init_checks(e_off, StepResult)
    assert res2.success is True
    assert all(fam != "usb_net" for fam, _ in executed)

    # Case 3 (Negative): Flash Plan MUST NOT skip usb_net even if manual ledger row is ACTIVE
    executed.clear()
    e_flash = _make_engine(
        net_sess=None,
        steps=[{"step_id": "fl", "action": "script:flash_firmware"}],
        serial="SER-MAN-OFF",
    )
    res3 = dr.run_init_checks(e_flash, StepResult)
    assert res3.success is True
    assert ("usb_net", "probe") in executed

    # Case 4 (Negative): Job-owned usb_net session MUST NOT skip usb_net init check
    executed.clear()
    e_job = _make_engine(
        net_sess={"session_id": 70, "generation": 5, "source": "job", "resource_type": "usb_net"},
        steps=[{"step_id": "net_in", "action": "script:setup_network"}],
        serial="SER-MAN-OFF",
    )
    res4 = dr.run_init_checks(e_job, StepResult)
    assert res4.success is True
    assert ("usb_net", "probe") in executed

    # Case 5 (Negative): RELEASING manual or job-owned ledger residue MUST NOT skip usb_net
    ledger.update_entry(65, status="RELEASING", auto_heal_enabled=False)
    executed.clear()
    e_rel = _make_engine(
        net_sess=None,
        steps=[{"step_id": "work", "action": "script:monkey_launch"}],
        serial="SER-MAN-OFF",
    )
    res5 = dr.run_init_checks(e_rel, StepResult)
    assert res5.success is True
    assert ("usb_net", "probe") in executed


def test_pipeline_engine_does_not_inject_new_job_network_session_into_return_check(monkeypatch, tmp_path):
    """Init return-check teardown_network must NOT receive the NEW job's STP_NETWORK_SESSION (prevents self-revocation)."""
    from backend.agent.pipeline_engine import StepContext
    from backend.agent.script_packages import ResolvedScript

    script_file = tmp_path / "teardown_network.py"
    script_file.write_text("# td\n", encoding="utf-8")

    captured_envs: list[dict] = []

    class _FakeProc:
        def __init__(self, env):
            import io
            captured_envs.append(dict(env))
            self.returncode = 0
            self.stdout = io.StringIO('{"success": true}\n')
            self.stderr = io.StringIO("")
            self.pid = 9999

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(
        "backend.agent.pipeline_engine.resolve_script_path",
        lambda _e: ResolvedScript(path=str(script_file), cwd=str(tmp_path), source="package"),
    )
    monkeypatch.setattr(
        "backend.agent.pipeline_engine.subprocess.Popen",
        lambda cmd, env=None, **_kw: _FakeProc(env or {}),
    )

    reg = MagicMock()
    reg.resolve.return_value = MagicMock(
        name="teardown_network",
        version="1.0.2",
        script_type="python",
        nfs_path=str(script_file),
        package_sha256="a" * 64,
    )
    engine = PipelineEngine(
        adb=MagicMock(adb_path="adb"),
        serial="SER-JOB",
        run_id=102,
        mq_producer=MagicMock(),
        host_id="host-init",
        nfs_root="/tmp/nfs",
        script_registry=reg,
        network_session={"session_id": 88, "generation": 5, "source": "job", "resource_type": "usb_net"},
    )
    ctx = StepContext(
        adb=MagicMock(adb_path="adb"),
        serial="SER-JOB",
        params={"mode": "disarm"},
        run_id=102,
        step_id=1,
        logger=MagicMock(),
        log_dir=str(tmp_path),
        adb_path="adb",
        nfs_root="/tmp/nfs",
        phase="init",
    )

    # 1) _return_check=True -> STP_NETWORK_SESSION MUST NOT be injected
    engine._run_script_action(
        ctx,
        {"step_id": "return_check.usb_net", "action": "script:teardown_network", "version": "1.0.2", "_return_check": True},
    )
    assert captured_envs and "STP_NETWORK_SESSION" not in captured_envs[-1]

    # 2) Regular teardown step (_return_check absent/False) -> STP_NETWORK_SESSION IS injected
    engine._run_script_action(
        ctx,
        {"step_id": "teardown_network", "action": "script:teardown_network", "version": "1.0.2"},
    )
    assert "STP_NETWORK_SESSION" in captured_envs[-1]
    assert json.loads(captured_envs[-1]["STP_NETWORK_SESSION"])["session_id"] == 88
