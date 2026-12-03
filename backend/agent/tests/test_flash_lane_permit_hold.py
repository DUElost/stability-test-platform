# -*- coding: utf-8 -*-
"""ADR-0069 U3 — 刷机核心步至最小后继集连续持 OperationScheduler permit 测试（#4276）。"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from backend.agent.critical_section import CriticalSectionGate
from backend.agent.operation_scheduler import OperationScheduler
from backend.agent.pipeline_engine import PipelineEngine, StepResult


def _make_engine(
    scheduler: OperationScheduler,
    *,
    device_id: int = 101,
    run_id: int = 1,
    is_aborted=None,
):
    uploader = MagicMock()
    uploader.send.return_value = {"manual_action": None}
    mq = MagicMock()
    mq.connected = True
    engine = PipelineEngine(
        adb=MagicMock(),
        serial=f"S-{device_id}",
        run_id=run_id,
        log_dir="/tmp/test_logs",
        mq_producer=mq,
        api_url=None,
        is_aborted=is_aborted or (lambda: False),
        patrol_heartbeat_uploader=uploader,
        operation_scheduler=scheduler,
        device_id=device_id,
    )
    engine._verify_device_lease = lambda: None
    engine._archive_logs = lambda: None
    engine._execute_teardown_best_effort = lambda defs, **kw: StepResult(
        success=True, metadata={"teardown_status": "SUCCESS"}
    )
    return engine


def _step(
    step_id: str,
    action: str,
    *,
    enabled: bool = True,
    timeout_seconds: int = 10,
    params: dict | None = None,
    atomic_group: str | None = None,
    skip_satisfies_delivery: bool = False,
) -> dict:
    item = {
        "step_id": step_id,
        "action": action,
        "version": "1.0.0",
        "enabled": enabled,
        "timeout_seconds": timeout_seconds,
        "retry": 0,
        "params": dict(params or {}),
    }
    if atomic_group is not None:
        item["atomic_group"] = atomic_group
        item["skip_satisfies_delivery"] = skip_satisfies_delivery
    return item


class TestFlashLanePermitHold:
    def test_mtk_plan_263_holds_single_permit_through_post_steps_against_competing_monkey(self):
        scheduler = OperationScheduler(max_concurrent=1)
        engine = _make_engine(scheduler, device_id=101, run_id=1001)

        init_def = [
            _step("pre", "script:flash_preflight"),
            _step("flash", "script:flash_firmware", params={"trigger_mode": "adb_reboot"}, timeout_seconds=120),
            _step("oobe", "script:oobe_skip", timeout_seconds=60),
            _step("root", "script:ensure_root", timeout_seconds=30),
            _step("check", "script:check_device", timeout_seconds=15),
        ]

        events: list[tuple[str, int, int, int]] = []
        states: list[str | None] = []
        monkey_started = threading.Event()
        monkey_done = threading.Event()
        competing_done = []

        orig_update_state = engine._update_execution_state

        def record_state(state):
            states.append(state)
            orig_update_state(state)

        engine._update_execution_state = record_state

        def compete_monkey():
            monkey_started.set()
            with scheduler.acquire(202, timeout=5.0):
                competing_done.append("monkey_ran")
                monkey_done.set()

        competitor = threading.Thread(target=compete_monkey, daemon=True)

        def fake_execute(phase, step, retry_attempt=0, suppress_success_trace=False, disarm_step=False):
            sid = step["step_id"]
            if step.get("enabled") is False:
                return StepResult(success=True, skipped=True, skip_reason="disabled")
            # Record (step_id, _held, _acquired_total, timeout_seconds)
            events.append((sid, scheduler._held, scheduler._acquired_total, step.get("timeout_seconds", 0)))
            if sid == "flash":
                # Launch competitor trying to preempt the scheduler before oobe runs!
                competitor.start()
                monkey_started.wait(timeout=2.0)
                time.sleep(0.03)
            # If permit were released before check completes, monkey competitor would slip in here!
            assert not competing_done, f"competing monkey stole scheduler before {sid}"
            return StepResult(success=True, exit_code=0, output="{}")

        def fake_check_returns():
            # Simulate init return check calling _run_step_with_permit on max_concurrent=1:
            # must reuse held permit without deadlocking!
            ok = engine._run_step_with_permit(
                "init",
                {
                    "step_id": "return_check.powercycle",
                    "action": "script:powercycle_disarm",
                    "version": "1.0.0",
                    "timeout_seconds": 10,
                    "params": {},
                    "_return_check": True,
                },
            )
            assert ok is True
            return StepResult(success=True)

        engine._execute_step = fake_execute
        engine._check_init_returns = fake_check_returns

        with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
            result = engine._execute_lifecycle({"lifecycle": {"init": init_def, "teardown": []}})

        assert result.success is True
        assert monkey_done.wait(timeout=2.0)
        assert competing_done == ["monkey_ran"]

        # pre acquired #1 (released); flash acquired #2, and oobe/return_check/root/check reused #2!
        assert [(e[0], e[1], e[2], e[3]) for e in events] == [
            ("pre", 1, 1, 10),
            ("flash", 1, 2, 120),
            ("oobe", 1, 2, 60),
            ("return_check.powercycle", 1, 2, 10),
            ("root", 1, 2, 30),
            ("check", 1, 2, 15),
        ]
        # Only 1 permit existed; after pre->None, flash held through check without WAITING_EXECUTION_SLOT!
        pre_done_idx = states.index("EXECUTING_STEP") + 1
        assert states[pre_done_idx] is None  # released after pre
        after_pre = states[pre_done_idx + 1 :]
        assert after_pre[0] == "WAITING_EXECUTION_SLOT"  # flash wait
        assert "WAITING_EXECUTION_SLOT" not in after_pre[1:]
        # Finally competitor acquired #3 cleanly after check released #2.
        assert scheduler._held == 0
        assert scheduler._acquired_total == 3

    def test_releases_permit_before_non_post_step_and_handles_unisoc_prefix(self):
        scheduler = OperationScheduler(max_concurrent=1)
        engine = _make_engine(scheduler, device_id=102)

        # flash_unisoc pattern: [flash_preflight_unisoc, check_device, flash_firmware_unisoc, oobe_skip, monkey_setup]
        init_def = [
            _step("pre", "script:flash_preflight_unisoc"),
            _step("pre_chk", "script:check_device"),
            _step("flash", "script:flash_firmware_unisoc"),
            _step("oobe", "script:oobe_skip"),
            _step("setup", "script:monkey_setup"),
        ]
        seen = []

        def fake_execute(phase, step, retry_attempt=0, suppress_success_trace=False, disarm_step=False):
            seen.append((step["step_id"], scheduler._held, scheduler._acquired_total))
            return StepResult(success=True, exit_code=0, output="{}")

        engine._execute_step = fake_execute
        engine._check_init_returns = lambda: StepResult(success=True)

        with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
            res = engine._execute_lifecycle({"lifecycle": {"init": init_def, "teardown": []}})

        assert res.success is True
        # pre=1, pre_chk=2, flash=3, oobe=3 (reused!), setup=4 (released & re-acquired!)
        assert seen == [
            ("pre", 1, 1),
            ("pre_chk", 1, 2),
            ("flash", 1, 3),
            ("oobe", 1, 3),
            ("setup", 1, 4),
        ]
        assert scheduler._held == 0

    def test_skips_disabled_post_gap_and_releases_on_step_failure(self):
        scheduler = OperationScheduler(max_concurrent=1)
        engine = _make_engine(scheduler, device_id=103)

        init_def = [
            _step("flash", "script:flash_firmware", params={"trigger_mode": "vbus_cycle"}),
            _step("oobe_disabled", "script:oobe_skip", enabled=False),
            _step("check", "script:check_device"),
        ]
        seen = []

        def fake_execute(phase, step, retry_attempt=0, suppress_success_trace=False, disarm_step=False):
            if step.get("enabled") is False:
                seen.append((step["step_id"], "skipped", scheduler._held, scheduler._acquired_total))
                return StepResult(success=True, skipped=True, skip_reason="step disabled")
            seen.append((step["step_id"], "ran", scheduler._held, scheduler._acquired_total))
            if step["step_id"] == "check":
                return StepResult(success=False, exit_code=1, error_message="check_failed")
            return StepResult(success=True, exit_code=0, output="{}")

        engine._execute_step = fake_execute
        engine._check_init_returns = lambda: StepResult(success=True)

        with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
            res = engine._execute_lifecycle({"lifecycle": {"init": init_def, "teardown": []}})

        assert res.success is False
        assert seen == [
            ("flash", "ran", 1, 1),
            ("oobe_disabled", "skipped", 1, 1),
            ("check", "ran", 1, 1),
        ]
        assert scheduler._held == 0
        assert engine._flash_lane_hold_permit is None

    def test_releases_permit_if_deferred_return_check_raises(self):
        scheduler = OperationScheduler(max_concurrent=1)
        engine = _make_engine(scheduler, device_id=104)

        init_def = [
            _step("flash", "script:flash_firmware", params={"trigger_mode": "adb_reboot"}),
            _step("oobe", "script:oobe_skip"),
            _step("root", "script:ensure_root"),
        ]

        engine._execute_step = lambda *a, **k: StepResult(success=True, exit_code=0, output="{}")

        def boom():
            assert scheduler._held == 1
            raise RuntimeError("return check exploded")

        engine._check_init_returns = boom

        try:
            with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
                engine._execute_lifecycle({"lifecycle": {"init": init_def, "teardown": []}})
            raise AssertionError("expected RuntimeError")
        except RuntimeError:
            pass
        assert scheduler._held == 0
        assert engine._flash_lane_hold_permit is None

    def test_ordinary_abort_atomic_group_drains_on_held_permit_and_releases(self):
        scheduler = OperationScheduler(max_concurrent=1)
        engine = _make_engine(scheduler, device_id=105, is_aborted=lambda: False)
        gate = CriticalSectionGate(job_id=105, http=None, fencing_token="t")
        gate.granted = True
        engine._critical_section = gate

        init_def = [
            _step("flash", "script:flash_firmware", params={"trigger_mode": "adb_reboot"}, atomic_group="flash_delivery"),
            _step("oobe", "script:oobe_skip", atomic_group="flash_delivery"),
            _step("check", "script:check_device"),  # non-atomic -> skipped during drain
        ]
        ran = []

        def fake_execute(phase, step, retry_attempt=0, suppress_success_trace=False, disarm_step=False):
            ran.append((step["step_id"], scheduler._held, scheduler._acquired_total))
            if step["step_id"] == "flash":
                engine.cancel(force=False)
            return StepResult(success=True, exit_code=0, output="{}")

        engine._execute_step = fake_execute
        engine._check_init_returns = lambda: StepResult(success=True)

        with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
            res = engine._execute_lifecycle({"lifecycle": {"init": init_def, "teardown": []}})

        assert res.success is True
        assert ran == [
            ("flash", 1, 1),
            ("oobe", 1, 1),
        ]
        assert gate.atomic_group_completed is True
        assert scheduler._held == 0

    def test_non_atomic_abort_blocks_reused_permit_step_and_releases(self):
        scheduler = OperationScheduler(max_concurrent=1)
        engine = _make_engine(scheduler, device_id=106, is_aborted=lambda: False)

        init_def = [
            _step("flash", "script:flash_firmware", params={"trigger_mode": "adb_reboot"}),
            _step("oobe", "script:oobe_skip"),
        ]
        ran = []

        def fake_execute(phase, step, retry_attempt=0, suppress_success_trace=False, disarm_step=False):
            ran.append(step["step_id"])
            if step["step_id"] == "flash":
                engine.cancel(force=False)
            return StepResult(success=True, exit_code=0, output="{}")

        engine._execute_step = fake_execute
        engine._check_init_returns = lambda: StepResult(success=True)

        with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
            res = engine._execute_lifecycle({"lifecycle": {"init": init_def, "teardown": []}})

        assert res.success is False
        assert ran == ["flash"]
        assert scheduler._held == 0
        assert engine._flash_lane_hold_permit is None

    def test_unknown_resume_skips_init_and_never_holds_flash_lane_permit(self):
        scheduler = OperationScheduler(max_concurrent=1)
        init_def = [
            _step("flash", "script:flash_firmware", params={"trigger_mode": "adb_reboot"}),
            _step("oobe", "script:oobe_skip"),
        ]
        patrol_def = {
            "interval_seconds": 60,
            "steps": [_step("patrol_chk", "script:check_device")],
        }
        teardown_def = [_step("td", "script:check_device")]

        # 1) Patrol resume (skip_init=True)
        e_patrol = _make_engine(scheduler, device_id=107)
        e_patrol.set_patrol_cycle_resume({"cycle": 2, "failure_streak": 0})
        seen_patrol = []
        e_patrol._execute_step = lambda phase, step, **kw: (
            seen_patrol.append((phase, step["step_id"])) or StepResult(success=True, metadata={"patrol_complete": True})
        )
        with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
            res_p = e_patrol._execute_lifecycle(
                {"lifecycle": {"timeout_seconds": 60, "init": init_def, "patrol": patrol_def, "teardown": teardown_def}}
            )
        assert res_p.success is True
        assert all(phase != "init" for phase, _ in seen_patrol)
        assert scheduler._held == 0
        assert e_patrol._flash_lane_hold_permit is None

        # 2) Teardown resume (skip_init=True)
        e_td = _make_engine(scheduler, device_id=108)
        e_td.set_teardown_resume({"termination_reason": "timeout"})
        seen_td = []
        e_td._execute_step = lambda phase, step, **kw: (
            seen_td.append((phase, step["step_id"])) or StepResult(success=True)
        )
        with patch("backend.agent.pipeline_engine.time.sleep", return_value=None):
            e_td._execute_lifecycle(
                {"lifecycle": {"timeout_seconds": 60, "init": init_def, "patrol": patrol_def, "teardown": teardown_def}}
            )
        assert seen_td == []
        assert scheduler._held == 0
        assert e_td._flash_lane_hold_permit is None
