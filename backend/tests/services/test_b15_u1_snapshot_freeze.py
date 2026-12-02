"""B15 U1 反例：派发快照与确认指纹冻结 on_fail 字段（#4296 §4.2）。"""

from __future__ import annotations

from backend.models.plan import Plan, PlanStep
from backend.services.plan_confirmation import _PLAN_FIELDS, canonical_confirmation_document
from backend.services.plan_dispatcher_core import build_plan_snapshot


def test_plan_fields_include_on_fail_contract():
    for name in ("on_fail_plan_id", "fallback_device_scope", "auto_merge_on_fail"):
        assert name in _PLAN_FIELDS


def test_build_plan_snapshot_freezes_on_fail_fields(db_session):
    fail = Plan(name="b15-snap-fail")
    plan = Plan(
        name="b15-snap-root",
        next_plan_id=None,
        on_fail_plan_id=None,
        fallback_device_scope="all",
        auto_merge_on_fail=True,
    )
    db_session.add_all([fail, plan])
    db_session.flush()
    plan.on_fail_plan_id = fail.id
    step = PlanStep(
        plan_id=plan.id,
        step_key="init_0",
        script_name="check_device",
        script_version="1.0.0",
        stage="init",
        sort_order=0,
    )
    db_session.add(step)
    db_session.commit()

    meta = {
        ("check_device", "1.0.0"): {
            "nfs_path": "/tmp/x",
            "param_schema": {},
            "default_params": {},
        }
    }
    snap = build_plan_snapshot(plan, [step], meta)
    frozen = snap["plan"]
    assert frozen["on_fail_plan_id"] == fail.id
    assert frozen["fallback_device_scope"] == "all"
    assert frozen["auto_merge_on_fail"] is True
    assert "next_plan_id" in frozen

    doc = canonical_confirmation_document(plan, [step], meta)
    plan_doc = doc["plan"]
    assert plan_doc["on_fail_plan_id"] == fail.id
    assert plan_doc["fallback_device_scope"] == "all"
    assert plan_doc["auto_merge_on_fail"] is True
