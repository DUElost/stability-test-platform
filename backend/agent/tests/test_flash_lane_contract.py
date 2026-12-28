"""ADR-0069 U1 — 刷机通道识别谓词与最小后继连续持槽范围单测（#4276）。"""

from __future__ import annotations

import json
from pathlib import Path

from backend.agent.contracts.vbus_flash import (
    FLASH_LANE_ACTIONS,
    FLASH_LANE_POST_ACTIONS,
    deferred_flash_init_prefix_len,
    flash_lane_permit_hold_span,
    is_flash_lane_init,
    is_flash_lane_lifecycle,
    is_flash_lane_pipeline,
    is_flash_lane_step,
    is_vbus_flash_init,
    is_vbus_flash_lifecycle,
)

_TEMPLATES_DIR = (
    Path(__file__).resolve().parents[2] / "schemas" / "pipeline_templates"
)


def _load_template_init(filename: str) -> list[dict]:
    data = json.loads((_TEMPLATES_DIR / filename).read_text(encoding="utf-8"))
    return data["lifecycle"]["init"]


class TestFlashLanePredicate:
    def test_covers_real_unisoc_and_mtk_pipelines(self):
        for template_name in ("flash_unisoc.json", "flash_unisoc_bsl.json", "flash_unisoc_bsl_vbus.json"):
            init = _load_template_init(template_name)
            assert is_flash_lane_init(init), template_name
            assert is_flash_lane_lifecycle({"init": init}), template_name
            assert is_flash_lane_pipeline({"lifecycle": {"init": init}}), template_name

        mtk_init = [
            {"action": "script:flash_preflight", "params": {}},
            {"action": "script:flash_firmware", "params": {"trigger_mode": "adb_reboot"}},
            {"action": "script:oobe_skip", "params": {}},
            {"action": "script:ensure_root", "params": {}},
            {"action": "script:check_device", "params": {}},
        ]
        assert is_flash_lane_init(mtk_init)
        assert is_flash_lane_lifecycle({"init": mtk_init})
        assert is_flash_lane_pipeline({"lifecycle": {"init": mtk_init}})

    def test_deferred_init_prefix_covers_unisoc_vbus_template(self):
        init = _load_template_init("flash_unisoc_bsl_vbus.json")
        assert deferred_flash_init_prefix_len(init) == 2
        assert deferred_flash_init_prefix_len(init[:1]) == 1
        wrong_trigger = [dict(init[0], params={"trigger_mode": "adb_reboot"}), init[1]]
        assert deferred_flash_init_prefix_len(wrong_trigger) == 0

    def test_non_flash_templates_rejected(self):
        for template_name in ("monkey.json", "powercycle.json", "sleep.json"):
            init = _load_template_init(template_name)
            assert is_flash_lane_init(init) is False, template_name
            assert is_flash_lane_pipeline({"lifecycle": {"init": init}}) is False

    def test_vbus_strict_predicate_unchanged(self):
        adb_reboot_init = [
            {"action": "script:flash_preflight", "params": {}},
            {"action": "script:flash_firmware", "params": {"trigger_mode": "adb_reboot"}},
            {"action": "script:oobe_skip", "params": {}},
        ]
        unisoc_init = _load_template_init("flash_unisoc.json")
        bsl_init = _load_template_init("flash_unisoc_bsl.json")

        assert is_flash_lane_init(adb_reboot_init) is True
        assert is_vbus_flash_init(adb_reboot_init) is False
        assert is_vbus_flash_lifecycle({"init": unisoc_init}) is False
        assert is_vbus_flash_lifecycle({"init": bsl_init}) is False

        vbus_init = [
            {"action": "script:flash_firmware", "params": {"trigger_mode": "vbus_cycle"}},
            {"action": "script:oobe_skip", "params": {}},
        ]
        assert is_vbus_flash_init(vbus_init) is True
        assert is_flash_lane_init(vbus_init) is True

        bsl_vbus_init = _load_template_init("flash_unisoc_bsl_vbus.json")
        assert is_vbus_flash_init(bsl_vbus_init) is True
        assert is_vbus_flash_lifecycle({"init": bsl_vbus_init}) is True
        assert flash_lane_permit_hold_span(bsl_vbus_init) == (0, 2)

    def test_disabled_flash_step_excluded(self):
        init = [
            {"action": "script:flash_preflight", "enabled": True},
            {"action": "script:flash_firmware", "enabled": False},
            {"action": "script:oobe_skip", "enabled": True},
        ]
        assert is_flash_lane_step(init[1]) is False
        assert is_flash_lane_init(init) is False
        assert flash_lane_permit_hold_span(init) is None

    def test_malformed_inputs_fail_closed(self):
        for bad in (None, [], {}, "flash", {"lifecycle": None}, {"lifecycle": {"init": "bad"}}):
            assert is_flash_lane_pipeline(bad) is False
        assert is_flash_lane_init([{"action": "script:oobe_skip"}]) is False


class TestFlashLanePermitHoldSpan:
    def test_mtk_plan_263_and_vbus_spans(self):
        plan_263_init = [
            {"action": "script:flash_preflight"},
            {"action": "script:flash_firmware", "params": {"trigger_mode": "adb_reboot"}},
            {"action": "script:oobe_skip"},
            {"action": "script:ensure_root"},
            {"action": "script:check_device"},
        ]
        assert flash_lane_permit_hold_span(plan_263_init) == (1, 4)

        vbus_first_init = [
            {"action": "script:flash_firmware", "params": {"trigger_mode": "vbus_cycle"}},
            {"action": "script:oobe_skip"},
            {"action": "script:ensure_root"},
            {"action": "script:check_device"},
        ]
        assert flash_lane_permit_hold_span(vbus_first_init) == (0, 3)

    def test_unisoc_templates_do_not_hold_pre_flash_check_device(self):
        # flash_unisoc.json: [flash_preflight_unisoc(0), check_device(1), flash_firmware_unisoc(2), oobe_skip(3)]
        unisoc_init = _load_template_init("flash_unisoc.json")
        assert flash_lane_permit_hold_span(unisoc_init) == (2, 3)

        # flash_unisoc_bsl.json: [check_device(0), flash_firmware_unisoc_bsl(1), oobe_skip(2)]
        bsl_init = _load_template_init("flash_unisoc_bsl.json")
        assert flash_lane_permit_hold_span(bsl_init) == (1, 2)

        # flash_unisoc_bsl_vbus.json: [flash_firmware_unisoc_bsl_vbus(0), oobe_skip(1), check_device(2)]
        bsl_vbus_init = _load_template_init("flash_unisoc_bsl_vbus.json")
        assert flash_lane_permit_hold_span(bsl_vbus_init) == (0, 2)

    def test_stops_before_non_post_step_and_skips_disabled_gap(self):
        mixed_init = [
            {"action": "script:flash_firmware"},
            {"action": "script:oobe_skip", "enabled": False},
            {"action": "script:ensure_root", "enabled": True},
            {"action": "script:check_device", "enabled": True},
            {"action": "script:monkey_setup", "enabled": True},
            {"action": "script:check_device", "enabled": True},
        ]
        assert flash_lane_permit_hold_span(mixed_init) == (0, 3)

    def test_disabled_post_trailing_and_disabled_non_post_gap(self):
        trailing_disabled_post = [
            {"action": "script:flash_firmware"},
            {"action": "script:oobe_skip", "enabled": True},
            {"action": "script:check_device", "enabled": False},
        ]
        assert flash_lane_permit_hold_span(trailing_disabled_post) == (0, 1)

        middle_disabled_non_post = [
            {"action": "script:flash_firmware"},
            {"action": "script:monkey_setup", "enabled": False},
            {"action": "script:oobe_skip", "enabled": True},
        ]
        assert flash_lane_permit_hold_span(middle_disabled_non_post) == (0, 2)

    def test_action_sets_match_adr0069(self):
        assert FLASH_LANE_ACTIONS == frozenset({
            "script:flash_firmware",
            "script:flash_firmware_unisoc",
            "script:flash_firmware_unisoc_bsl",
            "script:flash_firmware_unisoc_bsl_vbus",
        })
        assert FLASH_LANE_POST_ACTIONS == frozenset({
            "script:oobe_skip",
            "script:ensure_root",
            "script:check_device",
        })
