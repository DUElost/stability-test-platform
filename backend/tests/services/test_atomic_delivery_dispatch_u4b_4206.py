"""ADR-0065 / #4206 U4b — atomic_group 端到端承载与旧 Agent 滚动剥离（C9.4）。

文件名故意不含 ``guard``（静态守卫路径契约）。覆盖：
PlanStepIn 装配 → build_lifecycle_from_steps / snapshot → validate_pipeline_def
→ claim / RESUME 响应副本剥离（库内 pipeline_def 不变）。
"""
from __future__ import annotations

from backend.agent.contracts.capabilities import ATOMIC_COMMIT, FINISHING_GUARD_V2
from backend.agent.contracts.pipeline_validator import validate_pipeline_def
from backend.api.routes.plans import PlanStepIn, _assemble_lifecycle_for_validation
from backend.models.plan import Plan, PlanStep
from backend.services.finishing_guard import pipeline_def_for_agent
from backend.services.plan_dispatcher_core import (
    build_lifecycle_from_snapshot,
    build_lifecycle_from_steps,
    build_plan_snapshot,
)


def _plan(**kw):
    defaults = dict(
        id=1,
        name="atomic-u4b",
        description=None,
        patrol_interval_seconds=None,
        timeout_seconds=None,
        barrier_timeout_seconds=None,
        auto_archive_interval_seconds=None,
        next_plan_id=None,
        watcher_policy=None,
    )
    defaults.update(kw)
    return Plan(**defaults)


def _flash_step(**kw):
    defaults = dict(
        plan_id=1,
        step_key="flash",
        script_name="flash_firmware",
        script_version="1.4.4",
        stage="init",
        sort_order=0,
        timeout_seconds=1800,
        retry=0,
        enabled=True,
        atomic_group="flash_atomic",
        skip_satisfies_delivery=False,
    )
    defaults.update(kw)
    return PlanStep(**defaults)


def _oobe_step(**kw):
    defaults = dict(
        plan_id=1,
        step_key="oobe_skip",
        script_name="oobe_skip",
        script_version="1.0.0",
        stage="init",
        sort_order=1,
        timeout_seconds=300,
        retry=0,
        enabled=True,
        atomic_group="flash_atomic",
        skip_satisfies_delivery=True,
    )
    defaults.update(kw)
    return PlanStep(**defaults)


_META = {
    ("flash_firmware", "1.4.4"): {
        "default_params": {},
        "nfs_path": "/s/flash.py",
        "param_schema": {},
    },
    ("oobe_skip", "1.0.0"): {
        "default_params": {},
        "nfs_path": "/s/oobe.py",
        "param_schema": {},
    },
    ("check_device", "1.0.0"): {
        "default_params": {},
        "nfs_path": "/s/check.py",
        "param_schema": {},
    },
}


class TestAtomicFieldsInLifecycle:
    def test_plan_step_in_assemble_writes_configured_keys_only(self):
        steps = [
            PlanStepIn(
                step_key="flash",
                script_name="flash_firmware",
                script_version="1.4.4",
                stage="init",
                timeout_seconds=1800,
                atomic_group="flash_atomic",
            ),
            PlanStepIn(
                step_key="plain",
                script_name="check_device",
                script_version="1.0.0",
                stage="teardown",
                timeout_seconds=30,
            ),
        ]
        lc = _assemble_lifecycle_for_validation(steps, None, None)
        flash = lc["init"][0]
        assert flash["atomic_group"] == "flash_atomic"
        assert "skip_satisfies_delivery" not in flash
        plain = lc["teardown"][0]
        assert "atomic_group" not in plain
        assert "skip_satisfies_delivery" not in plain
        ok, errors = validate_pipeline_def({"lifecycle": lc})
        assert ok, errors

    def test_blank_atomic_group_normalizes_to_none(self):
        step = PlanStepIn(
            step_key="flash",
            script_name="flash_firmware",
            script_version="1.4.4",
            stage="init",
            atomic_group="   ",
        )
        assert step.atomic_group is None

    def test_build_lifecycle_from_steps_carries_atomic_fields(self):
        lc = build_lifecycle_from_steps(
            _plan(),
            [_flash_step(), _oobe_step()],
            _META,
        )
        flash, oobe = lc["init"]
        assert flash["atomic_group"] == "flash_atomic"
        assert "skip_satisfies_delivery" not in flash
        assert oobe["atomic_group"] == "flash_atomic"
        assert oobe["skip_satisfies_delivery"] is True
        ok, errors = validate_pipeline_def({"lifecycle": lc})
        assert ok, errors

    def test_non_atomic_plan_lifecycle_zero_diff_keys(self):
        plain = PlanStep(
            plan_id=1,
            step_key="check_device",
            script_name="check_device",
            script_version="1.0.0",
            stage="init",
            sort_order=0,
            timeout_seconds=30,
            retry=0,
            enabled=True,
        )
        lc = build_lifecycle_from_steps(_plan(), [plain], _META)
        step = lc["init"][0]
        assert "atomic_group" not in step
        assert "skip_satisfies_delivery" not in step

    def test_snapshot_round_trip_preserves_atomic_fields(self):
        snap = build_plan_snapshot(
            _plan(),
            [_flash_step(), _oobe_step()],
            _META,
        )
        assert snap["steps"][0]["atomic_group"] == "flash_atomic"
        assert snap["steps"][1]["skip_satisfies_delivery"] is True
        lc = build_lifecycle_from_snapshot(snap)
        assert lc["init"][0]["atomic_group"] == "flash_atomic"
        assert lc["init"][1]["skip_satisfies_delivery"] is True
        ok, errors = validate_pipeline_def({"lifecycle": lc})
        assert ok, errors


class TestClaimResumeRollingCompat:
    def _pipeline(self) -> dict:
        lc = build_lifecycle_from_steps(
            _plan(),
            [_flash_step(), _oobe_step()],
            _META,
        )
        return {"lifecycle": lc}

    def test_old_agent_response_copy_strips_atomic_keys(self):
        stored = self._pipeline()
        negotiated = {FINISHING_GUARD_V2: False, ATOMIC_COMMIT: False}
        out = pipeline_def_for_agent(stored, negotiated)
        assert out is not stored
        for step in out["lifecycle"]["init"]:
            assert "atomic_group" not in step
            assert "skip_satisfies_delivery" not in step
        # 库内原件不变
        assert stored["lifecycle"]["init"][0]["atomic_group"] == "flash_atomic"
        assert stored["lifecycle"]["init"][1]["skip_satisfies_delivery"] is True
        ok, errors = validate_pipeline_def(out)
        assert ok, errors

    def test_new_agent_keeps_atomic_keys(self):
        stored = self._pipeline()
        negotiated = {FINISHING_GUARD_V2: True, ATOMIC_COMMIT: True}
        out = pipeline_def_for_agent(stored, negotiated)
        assert out is stored
        assert out["lifecycle"]["init"][0]["atomic_group"] == "flash_atomic"

    def test_missing_negotiated_capabilities_strips(self):
        stored = self._pipeline()
        out = pipeline_def_for_agent(stored, None)
        assert "atomic_group" not in out["lifecycle"]["init"][0]
