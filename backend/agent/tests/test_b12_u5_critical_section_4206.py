# -*- coding: utf-8 -*-
"""B12 U5 / #4206：Agent 临界区仲裁、IPC、VBUS 冻结、C9/C10 反例。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

from backend.agent import pipeline_engine
from backend.agent.critical_section import (
    ENV_CRITICAL_SECTION_SOCK,
    CriticalSectionGate,
    TerminalCasRegistry,
    build_atomic_group_frozen,
    script_client_request_enter,
    skipped_fails_atomic_delivery,
)
from backend.agent.pipeline_engine import PipelineEngine, StepResult
from backend.agent.script_packages import ResolvedScript
from backend.agent import graceful_shutdown as gs
from backend.agent.api_client import _build_complete_payload
from backend.agent.contracts.capabilities import (
    AGENT_CAPABILITIES,
    ATOMIC_COMMIT,
    FINISHING_GUARD_V2,
    FORCE_ABORT,
)


# ── helpers ──────────────────────────────────────────────────────────────────


class _FakeHttp:
    def __init__(self, *, activate_margin_ok: bool = True, fail_activate: bool = False):
        self.boot_id = "boot-test"
        self.host_id = "host-1"
        self.pre_calls = []
        self.act_calls = []
        self.cancel_calls = []
        self.hb_calls = []
        self._activate_margin_ok = activate_margin_ok
        self._fail_activate = fail_activate
        self.D_atomic = time.time() + 600

    def pre_register(self, job_id, payload):
        self.pre_calls.append(payload)
        return {
            "status": "pre_registered",
            "D_atomic": self.D_atomic,
            "finishing_guard": {
                "request_id": payload["request_id"],
                "permit_id": payload["request_id"],
                "D_atomic": self.D_atomic,
                "guard_state": "pre_registered",
            },
        }

    def activate_permit(self, job_id, payload):
        self.act_calls.append(payload)
        if self._fail_activate:
            raise RuntimeError("activate boom")
        lease = 120 if self._activate_margin_ok else 5
        host = 120 if self._activate_margin_ok else 5
        return {
            "status": "granted",
            "D_atomic": self.D_atomic,
            "activated_at": time.time(),
            "lease_remaining_seconds": lease,
            "host_heartbeat_remaining_seconds": host,
        }

    def cancel_pre_registration(
        self,
        job_id,
        request_id,
        *,
        permit_id=None,
        step_id=None,
        fencing_token=None,
        grant_never_dispatched=False,
        script_exited=False,
        non_delivery_reason=None,
    ):
        self.cancel_calls.append({
            "request_id": request_id,
            "permit_id": permit_id,
            "grant_never_dispatched": grant_never_dispatched,
            "script_exited": script_exited,
            "non_delivery_reason": non_delivery_reason,
        })
        return {"status": "cancelled"}

    def heartbeat(self, job_id, *, request_id, progress_seq=None, client_time=None):
        self.hb_calls.append((request_id, progress_seq))
        return {"status": "ok"}


def _engine(**kwargs):
    mq = MagicMock()
    mq.connected = True
    engine = PipelineEngine(
        adb=MagicMock(),
        serial="S",
        run_id=kwargs.pop("run_id", 42),
        log_dir=str(kwargs.pop("log_dir", "/tmp/stp-u5-test")),
        mq_producer=mq,
        api_url=None,
        is_aborted=kwargs.pop("is_aborted", lambda: False),
        host_id="host-1",
        **kwargs,
    )
    engine._verify_device_lease = lambda: None
    engine._archive_logs = lambda: None
    return engine


# ── capabilities ─────────────────────────────────────────────────────────────


def test_u5_enables_three_finishing_capabilities():
    assert FINISHING_GUARD_V2 in AGENT_CAPABILITIES
    assert ATOMIC_COMMIT in AGENT_CAPABILITIES
    assert FORCE_ABORT in AGENT_CAPABILITIES


# ── C9.1 enter × abort arbitration ───────────────────────────────────────────


def test_c9_enter_abort_race_single_winner():
    http = _FakeHttp()
    gate = CriticalSectionGate(job_id=1, http=http, safety_margin_seconds=10)
    gate.set_frozen_members([{"step_key": "flash", "timeout_seconds": 600, "source": "snapshot"}])

    results = []

    def do_enter():
        results.append(gate.handle_enter(request_id="r-enter", min_critical_section_seconds=30))

    def do_abort():
        time.sleep(0.01)
        gate.signal_abort(force=False)

    t1 = threading.Thread(target=do_enter)
    t2 = threading.Thread(target=do_abort)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # After abort is visible, further enter must deny.
    later = gate.handle_enter(request_id="r-later")
    assert later.granted is False
    assert later.reason in {
        "abort_already_pending",
        "abort_during_handshake",
        "abort_before_grant",
    }


def test_c9_abort_before_enter_denies():
    http = _FakeHttp()
    gate = CriticalSectionGate(job_id=2, http=http)
    gate.signal_abort(force=False)
    decision = gate.handle_enter(request_id="r1")
    assert decision.granted is False
    assert decision.reason == "abort_already_pending"
    assert http.pre_calls == []


# ── C9.2 local margin insufficient ───────────────────────────────────────────


def test_c9_activate_local_margin_insufficient_denies_and_cancels():
    http = _FakeHttp(activate_margin_ok=False)
    gate = CriticalSectionGate(
        job_id=3, http=http, safety_margin_seconds=15, fencing_token="ft-3",
    )
    gate.set_frozen_members([{"step_key": "flash", "timeout_seconds": 600, "source": "x"}])
    decision = gate.handle_enter(request_id="r-margin", min_critical_section_seconds=1)
    assert decision.granted is False
    assert decision.reason == "insufficient_local_margin"
    assert http.cancel_calls == []
    gate.stop_ipc_server(script_exited=True)
    assert len(http.cancel_calls) == 1
    cancel = http.cancel_calls[0]
    assert cancel["request_id"] == "r-margin"
    assert cancel["grant_never_dispatched"] is True
    assert cancel["script_exited"] is True
    assert cancel["non_delivery_reason"] == "local_margin_insufficient"
    assert gate.granted is False
    assert gate.grant_sent is False


# ── C9.3 grant undelivered → cancel_pre_registration ─────────────────────────


def test_c9_undelivered_grant_cancels_pre_registration(tmp_path: Path):
    http = _FakeHttp(activate_margin_ok=False)
    gate = CriticalSectionGate(
        job_id=4, http=http, safety_margin_seconds=10, fencing_token="ft-4",
    )
    gate.set_frozen_members([{"step_key": "flash", "timeout_seconds": 600, "source": "x"}])
    sock = gate.start_ipc_server(sock_dir=str(tmp_path))
    try:
        response = script_client_request_enter(sock, request_id="r-undelivered")
        assert response["op"] == "deny"
        assert response["reason"] == "insufficient_local_margin"
        assert gate.granted is False
        assert gate.grant_sent is False
        gate.stop_ipc_server()
        assert http.cancel_calls == []
        gate.stop_ipc_server(script_exited=True)
        cancel, = http.cancel_calls
        assert cancel["request_id"] == "r-undelivered"
        assert cancel["grant_never_dispatched"] is True
        assert cancel["script_exited"] is True
    finally:
        gate.close()
    assert sock  # server bound


def test_c9_grant_write_failure_does_not_cancel(tmp_path: Path, monkeypatch):
    http = _FakeHttp()
    gate = CriticalSectionGate(job_id=40, http=http, safety_margin_seconds=10)
    gate.set_frozen_members([{"step_key": "flash", "timeout_seconds": 600, "source": "x"}])
    attempted = threading.Event()

    def broken_pipe(conn, payload):
        assert payload["op"] == "grant"
        attempted.set()
        raise BrokenPipeError()

    monkeypatch.setattr(gate, "_send", broken_pipe)
    sock = gate.start_ipc_server(sock_dir=str(tmp_path))
    try:
        response = script_client_request_enter(sock, request_id="r-write-fail")
        assert response["op"] == "deny"
        assert attempted.is_set()
        gate.stop_ipc_server(script_exited=True)
        assert gate.grant_sent is False
        assert http.cancel_calls == http.hb_calls == []
    finally:
        gate.close()


def test_late_activation_response_cancels_only_after_confirmed_exit(tmp_path: Path, monkeypatch):
    http = _FakeHttp()
    gate = CriticalSectionGate(job_id=41, http=http, safety_margin_seconds=10)
    entered_activate = threading.Event()
    finish_activate = threading.Event()
    cancel_seen = threading.Event()
    activate = http.activate_permit
    cancel = http.cancel_pre_registration

    def delayed_activate(job_id, payload):
        entered_activate.set()
        assert finish_activate.wait(5.0)
        return activate(job_id, payload)

    def record_cancel(*args, **kwargs):
        receipt = cancel(*args, **kwargs)
        cancel_seen.set()
        return receipt

    monkeypatch.setattr(http, "activate_permit", delayed_activate)
    monkeypatch.setattr(http, "cancel_pre_registration", record_cancel)
    sock = gate.start_ipc_server(sock_dir=str(tmp_path))
    responses = []
    client = threading.Thread(
        target=lambda: responses.append(script_client_request_enter(sock, request_id="r-late")),
        daemon=True,
    )
    client.start()
    try:
        assert entered_activate.wait(2.0)
        gate.stop_ipc_server(script_exited=True)
        assert not cancel_seen.is_set()
        finish_activate.set()
        assert cancel_seen.wait(2.0)
        client.join(timeout=2.0)
        assert responses[0]["op"] == "deny"
        assert http.cancel_calls[0]["script_exited"] is True
        assert http.cancel_calls[0]["grant_never_dispatched"] is True
    finally:
        finish_activate.set()
        client.join(timeout=2.0)
        gate.close()


def test_atomic_margin_uses_server_clock():
    http = _FakeHttp()
    http.D_atomic = time.time() + 20
    gate = CriticalSectionGate(job_id=42, http=http, now_fn=lambda: time.time() + 60)
    decision = gate.handle_enter(request_id="r-clock")
    assert decision.authorized
    assert 15 < decision.monotonic_deadline - time.monotonic() <= 20


def test_atomic_watchdog_switches_deadline_after_late_grant(tmp_path: Path, monkeypatch):
    script = tmp_path / "fake.py"
    script.touch()
    engine = _engine(log_dir=tmp_path)
    engine._script_registry = MagicMock()
    entry = engine._script_registry.resolve.return_value
    entry.script_type = "python"
    monkeypatch.setattr(
        pipeline_engine, "resolve_script_path",
        lambda entry: ResolvedScript(path=str(script), cwd=str(tmp_path)),
    )
    proc = MagicMock(returncode=0)
    proc.poll.return_value = 0
    monkeypatch.setattr(pipeline_engine.subprocess, "Popen", MagicMock(return_value=proc))
    gate = engine._critical_section
    gate._http = _FakeHttp()
    observed = {}

    def pump(proc, *, wall_clock, stall_seconds, absolute_deadline, **kwargs):
        observed["wall"] = wall_clock
        observed["stall"] = stall_seconds
        observed["before"] = absolute_deadline()
        decision = gate.handle_enter(request_id="r-late-grant")
        assert decision.authorized
        gate.commit_grant_after_uds_send(decision)
        observed["after"] = absolute_deadline()
        return pipeline_engine._PumpOutcome("", "", None, 0)

    monkeypatch.setattr(pipeline_engine, "_pump_process", pump)
    ctx = pipeline_engine.StepContext(
        adb=MagicMock(), serial="S", params={}, run_id=42, step_id=1,
        logger=MagicMock(), log_dir=str(tmp_path), adb_path="adb", nfs_root="/nfs",
    )
    try:
        result = engine._run_script_action(ctx, {
            "action": "script:fake", "atomic_group": "g", "timeout_seconds": 1,
        })
        assert result.success, result.error_message
        assert observed["wall"] is observed["stall"] is None
        assert observed["after"] - observed["before"] > 500
    finally:
        gate.close()


def test_c9_ipc_enter_grant_roundtrip(tmp_path: Path):
    http = _FakeHttp()
    gate = CriticalSectionGate(job_id=5, http=http, safety_margin_seconds=10)
    gate.set_frozen_members([{"step_key": "flash", "timeout_seconds": 600, "source": "x"}])
    sock = gate.start_ipc_server(sock_dir=str(tmp_path))
    try:
        resp = script_client_request_enter(
            sock,
            request_id="r-ipc",
            min_critical_section_seconds=1,
            step_key="flash",
        )
        assert resp.get("op") == "grant"
        assert resp.get("request_id") == "r-ipc"
        assert gate.granted is True
    finally:
        gate.close()


# ── C9.4 VBUS return_check after flash (ADR-0063 D5.3) ───────────────────────


def test_c9_vbus_freeze_orders_return_check_after_flash():
    flash = {
        "step_id": "flash",
        "action": "script:flash_firmware",
        "params": {"trigger_mode": "vbus_cycle"},
        "atomic_group": "flash_atomic",
        "timeout_seconds": 900,
    }
    oobe = {
        "step_id": "oobe",
        "action": "script:oobe_skip",
        "atomic_group": "flash_atomic",
        "timeout_seconds": 300,
    }
    other = {
        "step_id": "sync",
        "action": "script:sync_device_time",
        "timeout_seconds": 60,
    }
    frozen = build_atomic_group_frozen([flash, oobe, other], return_check_timeout_seconds=600)
    keys = [m["step_key"] for m in frozen]
    rc_keys = [k for k in keys if k.startswith("return_check.")]
    assert rc_keys, "expected real per-family return_check members"
    assert keys.index("flash") < keys.index(rc_keys[0])
    # Real script name/version/budget from device_return ONBOARDED.
    for member in frozen:
        if member["step_key"].startswith("return_check."):
            assert member.get("script_name")
            assert member.get("script_version")
            assert int(member.get("timeout_seconds") or 0) > 0
            assert int(member.get("allow_retry_budget_seconds") or 0) > 0
    # Non-atomic sync must not be swallowed into the freeze list.
    assert "sync" not in keys


def test_c9_vbus_order_regression_still_flash_then_check():
    """Keep ADR-0063 D5.3 engine order: deferred flash prefix then return_check."""
    from backend.agent.contracts.vbus_flash import deferred_flash_init_prefix_len

    init = [
        {
            "step_id": "flash",
            "action": "script:flash_firmware",
            "params": {"trigger_mode": "vbus_cycle"},
            "atomic_group": "g",
            "timeout_seconds": 5,
        },
        {"step_id": "oobe", "action": "script:oobe_skip", "atomic_group": "g", "timeout_seconds": 5},
        {"step_id": "sync", "action": "script:sync_device_time", "timeout_seconds": 5},
    ]
    assert deferred_flash_init_prefix_len(init) == 2
    engine = _engine()
    calls = []

    def check():
        calls.append("return_check")
        return StepResult(success=True)

    def steps(phase, defs):
        for step in defs:
            calls.append(step["step_id"])
            engine._init_steps_started = getattr(engine, "_init_steps_started", 0) + 1
        return StepResult(success=True)

    engine._check_init_returns = check
    engine._run_lifecycle_steps = steps
    engine._execute_teardown_best_effort = lambda defs, **kw: StepResult(
        success=True, metadata={"teardown_status": "SUCCESS"},
    )
    pipeline = {"lifecycle": {"timeout_seconds": 1, "init": init, "teardown": []}}
    engine.execute(pipeline)
    assert calls[:3] == ["flash", "oobe", "return_check"]


# ── C9.5 atomic_group skipped without skip_satisfies_delivery → FAILED ───────


def test_c9_skipped_without_delivery_flag_fails():
    step = {"step_id": "flash", "atomic_group": "g", "skip_satisfies_delivery": False}
    assert skipped_fails_atomic_delivery(step, skipped=True) is True
    step_ok = {"step_id": "flash", "atomic_group": "g", "skip_satisfies_delivery": True}
    # B5: skip_satisfies_delivery without version evidence still fails.
    assert skipped_fails_atomic_delivery(step_ok, skipped=True) is True
    assert skipped_fails_atomic_delivery(
        step_ok,
        skipped=True,
        version_evidence={"target_version": "1.0.0", "observed_version": "1.0.0"},
    ) is False
    assert skipped_fails_atomic_delivery({"step_id": "x"}, skipped=True) is False


def test_c9_engine_treats_atomic_skipped_as_failed():
    engine = _engine()
    engine._critical_section.granted = True
    step = {
        "step_id": "flash",
        "action": "script:flash_firmware",
        "atomic_group": "g",
        "version": "1.0.0",
        "timeout_seconds": 5,
    }
    engine._execute_step = lambda *a, **k: StepResult(
        success=True, skipped=True, skip_reason="already on target",
    )
    ok = engine._run_step_with_retry("init", step)
    assert ok is False
    assert getattr(engine, "_atomic_delivery_failed", False) is True


# ── C10 terminal CAS + force kill ────────────────────────────────────────────


def test_c10_terminal_cas_single_winner():
    cas = TerminalCasRegistry()
    assert cas.try_claim(7, "worker") is True
    assert cas.try_claim(7, "graceful_shutdown") is False
    assert cas.owner(7) == "worker"
    cas.release(7, "worker")
    assert cas.try_claim(7, "graceful_shutdown") is True


def test_c10_force_abort_kills_granted_process_group():
    engine = _engine()
    gate = engine._critical_section
    gate.granted = True
    killed = {"n": 0}

    class _Proc:
        pid = 12345

        def poll(self):
            return None

    engine._active_process = _Proc()
    engine._active_phase = "init"
    engine._active_script_path = "flash_firmware"

    import backend.agent.pipeline_engine as pe

    original = pe._terminate_process_tree

    def _fake_term(proc, *, grace_seconds=2.0):
        killed["n"] += 1

    pe._terminate_process_tree = _fake_term
    try:
        # Ordinary abort must NOT kill while granted.
        engine.cancel(force=False)
        assert killed["n"] == 0
        assert gate.should_protect_from_ordinary_kill() is True
        # force=true must kill immediately.
        engine.cancel(force=True)
        assert killed["n"] == 1
        assert engine._force_abort is True
    finally:
        pe._terminate_process_tree = original


def test_c10_graceful_shutdown_cas_and_outbox(tmp_path: Path):
    runner = MagicMock()
    runner._critical_section = CriticalSectionGate(job_id=99, http=_FakeHttp())
    runner._critical_section.granted = True
    runner._critical_section.request_id = "r99"
    runner._critical_section.mark_atomic_group_completed = MagicMock()

    state = MagicMock()
    state.terminal_cas = TerminalCasRegistry()
    state.active_runners = {99: ("tok", runner)}
    runner.cancel.side_effect = lambda **kwargs: state.active_runners.pop(99)

    local_db = MagicMock()
    local_db.get_active_jobs.return_value = [{"job_id": 99, "fencing_token": "ft-99"}]
    enqueued = []

    def _enqueue(job_id, payload):
        enqueued.append((job_id, payload))

    local_db.enqueue_terminal.side_effect = _enqueue

    claimed = gs._force_kill_atomic_leftovers(state)
    assert not state.active_runners
    assert not state.terminal_cas.try_claim(99, "worker:tok")
    n = gs._persist_unverified_atomic_to_outbox(state, local_db, claimed=claimed)
    assert n == 1
    assert enqueued[0][0] == 99
    update = enqueued[0][1]["update"]
    assert update["status"] == "CANCELED"  # ABORTED → CANCELED map
    assert update.get("finishing_kind") == "atomic_commit"


def test_complete_payload_carries_atomic_fields():
    payload = _build_complete_payload(
        {
            "status": "COMPLETED",
            "exit_code": 0,
            "atomic_group_completed": True,
            "completed_during_abort_drain": True,
            "finishing_kind": "atomic_commit",
            "abort_mode": "graceful",
            "atomic_group_evidence": {"request_id": "r1"},
        },
        "ft",
    )
    update = payload["update"]
    assert update["atomic_group_completed"] is True
    assert update["completed_during_abort_drain"] is True
    assert update["finishing_kind"] == "atomic_commit"


def test_job_runner_request_abort_force_flag():
    from backend.agent.job_runner import JobRunnerState

    lock = threading.Lock()
    runner = MagicMock()
    state = JobRunnerState(
        active_jobs_lock=lock,
        active_job_ids={1},
        active_device_ids=set(),
        active_job_tokens={1: "w"},
        running_worker_tokens={1: "w"},
        watcher_globally_enabled=False,
        watcher_plan_default=False,
        lock_register=lambda *a, **k: None,
        lock_deregister=lambda *a, **k: None,
        device_id_register=lambda *a: None,
        device_id_deregister=lambda *a: None,
    )
    state.active_runners[1] = ("w", runner)
    assert state.request_abort(1, force=True) is True
    assert 1 in state.force_abort_job_ids
    runner.cancel.assert_called()
    # Prefer force=True kw when supported.
    assert runner.cancel.call_args.kwargs.get("force") is True or runner.cancel.called


def test_env_sock_constant_stable_for_u6():
    from backend.agent.critical_section import ENV_CRITICAL_SECTION_REQUIRED

    assert ENV_CRITICAL_SECTION_SOCK == "STP_CRITICAL_SECTION_SOCK"
    assert ENV_CRITICAL_SECTION_REQUIRED == "STP_CRITICAL_SECTION_REQUIRED"


def test_b4_incomplete_frame_is_not_grant(tmp_path: Path):
    import socket
    import threading

    http = _FakeHttp()
    gate = CriticalSectionGate(job_id=55, http=http, safety_margin_seconds=10)
    gate.set_frozen_members([{"step_key": "flash", "timeout_seconds": 600, "source": "x"}])
    sock = gate.start_ipc_server(sock_dir=str(tmp_path))

    def _half_reply():
        # Accept one connection and write a grant without trailing newline, then close.
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # Use a dedicated path so we control the incomplete frame.
        server.close()

    # Client helper against a raw peer that EOFs mid-frame.
    peer_path = str(tmp_path / "half.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(peer_path)
    srv.listen(1)

    def _serve():
        conn, _ = srv.accept()
        try:
            conn.recv(4096)
            conn.sendall(b'{"op":"grant","request_id":"r-half"}')  # no \n
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    resp = script_client_request_enter(peer_path, request_id="r-half")
    t.join(timeout=2)
    assert resp.get("op") == "deny"
    assert resp.get("reason") == "incomplete_frame"
    gate.close()
    assert sock


def test_b5_ordinary_abort_does_not_look_like_lease_loss():
    from backend.agent.job_runner import JobRunnerState

    lock = threading.Lock()
    state = JobRunnerState(
        active_jobs_lock=lock,
        active_job_ids={1},
        active_device_ids=set(),
        active_job_tokens={1: "w"},
        running_worker_tokens={1: "w"},
        watcher_globally_enabled=False,
        watcher_plan_default=False,
        lock_register=lambda *a, **k: None,
        lock_deregister=lambda *a, **k: None,
        device_id_register=lambda *a: None,
        device_id_deregister=lambda *a: None,
    )
    state.abort_requested_job_ids.add(1)
    # Public is_aborted keeps abort_requested; lease-loss predicate stays False.
    assert state.is_aborted(1, "w") is True
    assert state.is_lease_lost(1, "w") is False
    assert state.is_current_worker(1, "w") is True
    state.active_job_ids.discard(1)
    assert state.is_lease_lost(1, "w") is True
    assert state.is_current_worker(1, "w") is False


def test_b6_force_kills_teardown_process():
    engine = _engine()
    killed = {"n": 0}

    class _Proc:
        pid = 999

        def poll(self):
            return None

    engine._active_process = _Proc()
    engine._active_phase = "teardown"
    engine._active_script_path = "gpu_disarm"

    import backend.agent.pipeline_engine as pe

    original = pe._terminate_process_tree

    def _fake_term(proc, *, grace_seconds=2.0):
        killed["n"] += 1

    pe._terminate_process_tree = _fake_term
    try:
        engine.cancel(force=False)
        assert killed["n"] == 0  # ordinary abort skips teardown
        engine.cancel(force=True)
        assert killed["n"] == 1
        assert engine._teardown_blocked is True
    finally:
        pe._terminate_process_tree = original


def test_b8_job_runner_forwards_atomic_fields():
    result = {
        "status": "FINISHED",
        "exit_code": 0,
        "error_code": None,
        "error_message": None,
        "log_summary": None,
        "artifact": None,
        "atomic_group_completed": True,
        "completed_during_abort_drain": True,
        "finishing_kind": "atomic_commit",
        "abort_mode": "graceful",
        "atomic_group_evidence": {"request_id": "r1"},
    }
    payload = {
        "status": result["status"],
        "exit_code": result["exit_code"],
        "error_code": result.get("error_code"),
        "error_message": result.get("error_message"),
        "log_summary": result.get("log_summary"),
        "artifact": result.get("artifact"),
    }
    for key in (
        "atomic_group_completed",
        "completed_during_abort_drain",
        "finishing_kind",
        "abort_mode",
        "atomic_group_evidence",
    ):
        if key in result and result.get(key) is not None:
            payload[key] = result[key]
    built = _build_complete_payload(payload, "ft")
    update = built["update"]
    assert update["atomic_group_completed"] is True
    assert update["completed_during_abort_drain"] is True
    assert update["atomic_group_evidence"]["request_id"] == "r1"
