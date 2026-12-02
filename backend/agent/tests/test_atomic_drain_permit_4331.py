# -*- coding: utf-8 -*-
"""#4331: real device_id != None + OperationScheduler atomic_drain permit/retry tests."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

from backend.agent import pipeline_engine
from backend.agent.operation_scheduler import OperationScheduler
from backend.agent.pipeline_engine import PipelineEngine, StepResult


def _patch_advancing_clock(monkeypatch, mod, *, start: float = 1_000_000.0):
    """Advance fake clock whenever time.sleep is stubbed (#3202)."""
    state = {"now": start}

    def fake_time() -> float:
        return state["now"]

    def fake_sleep(seconds: float) -> None:
        state["now"] += float(seconds)

    monkeypatch.setattr(mod.time, "time", fake_time)
    monkeypatch.setattr(mod.time, "monotonic", fake_time)
    monkeypatch.setattr(mod.time, "sleep", fake_sleep)
    return state


def _make_engine(*, device_id: int = 1985, scheduler: OperationScheduler | None = None, **kwargs) -> PipelineEngine:
    """Create a PipelineEngine with a real integer device_id and real OperationScheduler."""
    mq = MagicMock()
    mq.connected = True
    sched = scheduler or OperationScheduler()
    engine = PipelineEngine(
        adb=MagicMock(),
        serial="P532AA_1985",
        run_id=kwargs.pop("run_id", 1875),
        log_dir=str(kwargs.pop("log_dir", "/tmp/stp-4331-test")),
        mq_producer=mq,
        api_url=None,
        is_aborted=kwargs.pop("is_aborted", lambda: False),
        host_id="host-172-21-15-72",
        device_id=device_id,
        operation_scheduler=sched,
        **kwargs,
    )
    engine._verify_device_lease = lambda: None
    engine._archive_logs = lambda: None
    engine._arrive_phase_barrier = lambda *a, **k: None
    assert engine._device_id == device_id
    assert engine._scheduler._supports_on_poll is True
    return engine


def _grant_critical_section(engine: PipelineEngine, request_id: str = "req-4331") -> object:
    gate = engine._critical_section
    gate.granted = True
    gate.request_id = request_id
    return gate


class TestAtomicDrainPermit4331:
    """Positive and fail-closed tests along the real _run_step_with_permit path."""

    def test_pure_delivery_plan_287_completes_oobe_skip_under_ordinary_abort(self):
        """Positive 1 (Plan #287): check_device -> flash -> oobe_skip completes on ordinary abort."""
        engine = _make_engine()
        gate = engine._critical_section
        calls: list[tuple[str, str]] = []

        def _fake_run_script_action(_ctx, step):
            step_key = str(step.get("step_id") or step.get("action"))
            calls.append(("init", step_key))
            if step_key == "flash":
                gate.granted = True
                gate.request_id = "req-4331-p1"
                engine.cancel(force=False)
                gate.abort_requested = True
                gate.hardware_exited = True
            return StepResult(success=True, metadata={})

        engine._run_script_action = _fake_run_script_action
        engine._check_init_returns = lambda: StepResult(success=True)

        pipeline = {
            "lifecycle": {
                "timeout_seconds": 30,
                "init": [
                    {
                        "step_id": "check_device",
                        "action": "script:check_device",
                        "timeout_seconds": 5,
                    },
                    {
                        "step_id": "flash",
                        "action": "script:flash_firmware_unisoc_bsl",
                        "atomic_group": "flash_delivery",
                        "timeout_seconds": 5,
                        "version": "1.0.11",
                    },
                    {
                        "step_id": "oobe_skip",
                        "action": "script:oobe_skip",
                        "atomic_group": "flash_delivery",
                        "timeout_seconds": 5,
                        "version": "1.1.4",
                    },
                ],
                "teardown": [],
            }
        }

        result = engine.execute(pipeline)
        assert calls == [("init", "check_device"), ("init", "flash"), ("init", "oobe_skip")]
        assert result.success is True
        assert gate.atomic_group_completed is True
        assert gate.completed_during_abort_drain is True

    def test_mixed_plan_oobe_skip_retry_succeeds_during_ordinary_abort_drain(self, monkeypatch):
        """Positive 2: mixed plan with oobe_skip retry=1 fails once, retries, and completes group."""
        _patch_advancing_clock(monkeypatch, pipeline_engine)
        engine = _make_engine()
        gate = _grant_critical_section(engine, "req-4331-p2")
        engine._footprint_families.add("power-cycle")
        calls: list[tuple[str, str]] = []
        oobe_attempts = 0

        def _fake_run_script_action(_ctx, step):
            nonlocal oobe_attempts
            action = str(step.get("action") or "")
            script_name = action.split(":", 1)[-1] if action.startswith("script:") else action
            step_key = str(step.get("step_id") or script_name)
            phase = "teardown" if script_name == "powercycle_disarm" else "init"
            calls.append((phase, step_key))
            if step_key == "flash":
                engine.cancel(force=False)
                gate.abort_requested = True
                gate.hardware_exited = True
                return StepResult(success=True, metadata={})
            if step_key == "oobe_skip":
                oobe_attempts += 1
                if oobe_attempts == 1:
                    return StepResult(success=False, exit_code=1, error_message="adb transient")
                return StepResult(success=True, metadata={})
            return StepResult(success=True, metadata={})

        engine._run_script_action = _fake_run_script_action
        engine._check_init_returns = lambda: StepResult(success=True)

        pipeline = {
            "lifecycle": {
                "timeout_seconds": 30,
                "init": [
                    {
                        "step_id": "flash",
                        "action": "script:flash_firmware_unisoc_bsl",
                        "atomic_group": "flash_delivery",
                        "timeout_seconds": 5,
                        "version": "1.0.11",
                    },
                    {
                        "step_id": "oobe_skip",
                        "action": "script:oobe_skip",
                        "atomic_group": "flash_delivery",
                        "timeout_seconds": 5,
                        "retry": 1,
                        "version": "1.1.4",
                    },
                ],
                "patrol": {
                    "interval_seconds": 1,
                    "steps": [
                        {"step_id": "patrol_probe", "action": "script:noop_probe", "timeout_seconds": 1},
                    ],
                },
                "teardown": [
                    {
                        "step_id": "disarm",
                        "action": "script:powercycle_disarm",
                        "timeout_seconds": 5,
                        "params": {"role": "teardown_disarm"},
                    },
                ],
            }
        }

        result = engine.execute(pipeline)
        assert oobe_attempts == 2
        assert calls == [
            ("init", "flash"),
            ("init", "oobe_skip"),
            ("init", "oobe_skip"),
            ("teardown", "disarm"),
        ]
        assert result.success is False
        assert gate.atomic_group_completed is True
        assert gate.completed_during_abort_drain is True

    def test_deferred_return_check_and_oobe_skip_pass_permit_under_ordinary_abort(self, monkeypatch):
        """Positive 3 (defer_prefix > 0): _return_check=True and oobe_skip pass permit & retry."""
        _patch_advancing_clock(monkeypatch, pipeline_engine)
        engine = _make_engine()
        gate = _grant_critical_section(engine, "req-4331-p3")
        calls: list[tuple[str, str]] = []
        return_check_attempts = 0

        def _fake_run_script_action(_ctx, step):
            nonlocal return_check_attempts
            step_key = str(step.get("step_id") or step.get("action"))
            calls.append(("init", step_key))
            if step_key == "flash":
                engine.cancel(force=False)
                gate.abort_requested = True
                gate.hardware_exited = True
                return StepResult(success=True, metadata={})
            if step.get("_return_check"):
                return_check_attempts += 1
                if return_check_attempts == 1:
                    return StepResult(success=False, exit_code=1, error_message="probe transient")
                return StepResult(success=True, metadata={})
            return StepResult(success=True, metadata={})

        def _fake_check_init_returns():
            ok = engine._run_step_with_permit(
                "init",
                {
                    "step_id": "return_check.power-cycle",
                    "action": "script:powercycle_probe",
                    "_return_check": True,
                    "retry": 1,
                    "timeout_seconds": 5,
                },
            )
            return StepResult(success=ok, exit_code=0 if ok else 1)

        engine._run_script_action = _fake_run_script_action
        engine._check_init_returns = _fake_check_init_returns

        pipeline = {
            "lifecycle": {
                "timeout_seconds": 30,
                "init": [
                    {
                        "step_id": "flash",
                        "action": "script:flash_firmware",
                        "atomic_group": "flash_delivery",
                        "timeout_seconds": 5,
                        "params": {"trigger_mode": "vbus_cycle"},
                    },
                    {
                        "step_id": "oobe_skip",
                        "action": "script:oobe_skip",
                        "atomic_group": "flash_delivery",
                        "timeout_seconds": 5,
                        "version": "1.1.4",
                    },
                ],
                "teardown": [],
            }
        }

        result = engine.execute(pipeline)
        assert return_check_attempts == 2
        assert calls == [
            ("init", "flash"),
            ("init", "oobe_skip"),
            ("init", "return_check.power-cycle"),
            ("init", "return_check.power-cycle"),
        ]
        assert result.success is True
        assert gate.atomic_group_completed is True
        assert gate.completed_during_abort_drain is True

    def test_force_abort_during_permit_wait_blocks_oobe_skip_and_retry(self):
        """Negative 1: escalating cancel(force=True) while waiting permit raises _PermitWaitStop."""
        scheduler = OperationScheduler()
        engine = _make_engine(device_id=1985, scheduler=scheduler)
        gate = _grant_critical_section(engine, "req-4331-n1")
        engine.cancel(force=False)
        gate.abort_requested = True
        gate.hardware_exited = True

        ran = {"oobe": False}
        engine._run_script_action = lambda _ctx, _step: (
            ran.__setitem__("oobe", True) or StepResult(success=True)
        )

        # Hold the device permit from another caller so _run_step_with_permit enters on_poll wait.
        holder_permit = scheduler.acquire(1985, timeout=2.0)
        escalated = threading.Event()
        holder_released = threading.Event()

        def _escalate_force():
            time.sleep(0.08)
            engine.cancel(force=True)
            escalated.set()
            time.sleep(0.05)
            holder_permit.release()
            holder_released.set()

        t = threading.Thread(target=_escalate_force, daemon=True)
        t.start()
        try:
            ok = engine._run_step_with_permit(
                "init",
                {
                    "step_id": "oobe_skip",
                    "action": "script:oobe_skip",
                    "atomic_group": "flash_delivery",
                    "retry": 1,
                    "timeout_seconds": 5,
                },
            )
        finally:
            t.join(timeout=2.0)
            if not holder_released.is_set():
                holder_permit.release()

        assert escalated.is_set()
        assert ok is False
        assert ran["oobe"] is False

    def test_lock_lost_blocks_even_during_atomic_drain(self):
        """Negative 2: _is_lock_lost() == True must fail-closed in permit guard and retry."""
        engine = _make_engine()
        gate = _grant_critical_section(engine, "req-4331-n2")
        engine.cancel(force=False)
        gate.abort_requested = True
        gate.hardware_exited = True
        engine._is_lock_lost = lambda: True

        ran = {"oobe": False}
        engine._run_script_action = lambda _ctx, _step: (
            ran.__setitem__("oobe", True) or StepResult(success=True)
        )

        oobe_step = {
            "step_id": "oobe_skip",
            "action": "script:oobe_skip",
            "atomic_group": "flash_delivery",
            "retry": 1,
            "timeout_seconds": 5,
        }
        assert engine._run_step_with_permit("init", oobe_step) is False
        assert engine._run_step_with_retry("init", oobe_step) is False
        assert ran["oobe"] is False

    def test_non_atomic_group_step_blocked_under_ordinary_abort(self):
        """Negative 3: non-atomic_group ordinary step (not _return_check) is blocked when canceled."""
        engine = _make_engine()
        gate = _grant_critical_section(engine, "req-4331-n3")
        engine.cancel(force=False)
        gate.abort_requested = True
        gate.hardware_exited = True

        attempts = {"count": 0}

        def _fail_once(_ctx, _step):
            attempts["count"] += 1
            return StepResult(success=False, exit_code=1, error_message="fail")

        engine._run_script_action = _fail_once

        ordinary_step = {
            "step_id": "ordinary_probe",
            "action": "script:noop_probe",
            "retry": 1,
            "timeout_seconds": 5,
        }
        assert engine._run_step_with_permit("init", ordinary_step) is False
        assert attempts["count"] == 0
        # Even if _run_step_with_retry is called directly and fails once, it must not retry.
        assert engine._run_step_with_retry("init", ordinary_step) is False
        assert attempts["count"] == 1
