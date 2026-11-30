"""B12 U7：Job 详情只读透出 completed_during_abort_drain / atomic_group_completed。"""

from __future__ import annotations

import json

from backend.api.schemas.plan_run import PlanRunJobDetailOut
from backend.services.plan_run_job_detail import parse_terminal_update_bools


def test_parse_terminal_update_bools_reads_both_true():
    output = json.dumps(
        {
            "update": {
                "completed_during_abort_drain": True,
                "atomic_group_completed": True,
                "status": "COMPLETED",
            },
            "artifact": None,
        }
    )
    drain, atomic = parse_terminal_update_bools(output)
    assert drain is True
    assert atomic is True


def test_parse_terminal_update_bools_mixed_and_missing():
    output = json.dumps({"update": {"atomic_group_completed": False}})
    drain, atomic = parse_terminal_update_bools(output)
    assert drain is None
    assert atomic is False


def test_parse_terminal_update_bools_rejects_non_bool_and_corrupt():
    assert parse_terminal_update_bools(None) == (None, None)
    assert parse_terminal_update_bools("") == (None, None)
    assert parse_terminal_update_bools("{") == (None, None)
    assert parse_terminal_update_bools(json.dumps(["x"])) == (None, None)
    assert parse_terminal_update_bools(json.dumps({"update": "x"})) == (None, None)
    assert parse_terminal_update_bools(
        json.dumps({"update": {"completed_during_abort_drain": "yes", "atomic_group_completed": 1}})
    ) == (None, None)


def test_plan_run_job_detail_out_declares_optional_terminal_flags():
    fields = PlanRunJobDetailOut.model_fields
    assert "completed_during_abort_drain" in fields
    assert "atomic_group_completed" in fields
    # Minimap 7 字段契约不因本单元扩展（对照字段集仍独立）。
    from backend.api.schemas.plan_run import PlanRunMinimapDeviceOut

    assert set(PlanRunMinimapDeviceOut.model_fields) == {
        "job_id",
        "device_id",
        "device_serial",
        "host_id",
        "job_exec_status",
        "device_link_status",
        "log_signal_count",
    }
