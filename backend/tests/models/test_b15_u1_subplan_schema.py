"""B15 U1 反例：PlanRun chain_role / 部分唯一索引 / Schema 枚举（#4296 §4.2）。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from backend.api.schemas.plan_run import PlanRunDetailOut
from backend.models.enums import PLAN_RUN_CHAIN_ROLES, PlanRunChainRole
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun


def _plan(db_session, name: str = "b15-u1-plan") -> Plan:
    plan = Plan(name=name)
    db_session.add(plan)
    db_session.commit()
    return plan


def _run(
    db_session,
    *,
    plan_id: int,
    run_type: str = "MANUAL",
    parent_plan_run_id: int | None = None,
    root_plan_run_id: int | None = None,
    chain_role: str = PlanRunChainRole.ROOT.value,
    target_device_scope: str | None = None,
) -> PlanRun:
    pr = PlanRun(
        plan_id=plan_id,
        run_type=run_type,
        plan_snapshot={"plan": {"id": plan_id}},
        parent_plan_run_id=parent_plan_run_id,
        root_plan_run_id=root_plan_run_id,
        chain_role=chain_role,
        target_device_scope=target_device_scope,
    )
    db_session.add(pr)
    db_session.commit()
    return pr


class TestChainRoleModelAndSchema:
    def test_all_six_chain_roles_accepted(self, db_session):
        plan = _plan(db_session)
        root = _run(db_session, plan_id=plan.id, chain_role="root")
        for role in sorted(PLAN_RUN_CHAIN_ROLES - {"root"}):
            child = _run(
                db_session,
                plan_id=plan.id,
                run_type="MANUAL" if role != "sequence" else "CHAIN",
                parent_plan_run_id=root.id,
                root_plan_run_id=root.id,
                chain_role=role,
            )
            assert child.chain_role == role
            PlanRunDetailOut.model_validate(
                {
                    "id": child.id,
                    "plan_id": plan.id,
                    "status": "RUNNING",
                    "run_type": child.run_type,
                    "started_at": "2026-12-02T00:00:00Z",
                    "chain_role": role,
                }
            )

    def test_illegal_chain_role_rejected_by_model_and_schema(self, db_session):
        plan = _plan(db_session, "b15-u1-bad-role")
        bad = PlanRun(
            plan_id=plan.id,
            run_type="MANUAL",
            plan_snapshot={"plan": {"id": plan.id}},
            chain_role="not_a_role",
        )
        db_session.add(bad)
        with pytest.raises(IntegrityError):
            db_session.commit()
        db_session.rollback()

        with pytest.raises(ValidationError):
            PlanRunDetailOut.model_validate(
                {
                    "id": 1,
                    "plan_id": plan.id,
                    "status": "RUNNING",
                    "run_type": "MANUAL",
                    "started_at": "2026-12-02T00:00:00Z",
                    "chain_role": "not_a_role",
                }
            )


class TestUniqPlanRunChainChildNarrowing:
    def test_duplicate_sequence_rejected(self, db_session):
        plan = _plan(db_session, "b15-u1-seq")
        root = _run(db_session, plan_id=plan.id)
        _run(
            db_session,
            plan_id=plan.id,
            run_type="CHAIN",
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="sequence",
        )
        dup = PlanRun(
            plan_id=plan.id,
            run_type="CHAIN",
            plan_snapshot={"plan": {"id": plan.id}},
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="sequence",
        )
        db_session.add(dup)
        with pytest.raises(IntegrityError):
            db_session.commit()
        db_session.rollback()

    def test_duplicate_fallback_rejected(self, db_session):
        plan = _plan(db_session, "b15-u1-fb")
        root = _run(db_session, plan_id=plan.id)
        _run(
            db_session,
            plan_id=plan.id,
            run_type="CHAIN",
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="fallback",
        )
        dup = PlanRun(
            plan_id=plan.id,
            run_type="CHAIN",
            plan_snapshot={"plan": {"id": plan.id}},
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="fallback",
        )
        db_session.add(dup)
        with pytest.raises(IntegrityError):
            db_session.commit()
        db_session.rollback()

    @pytest.mark.parametrize("role", ["catchup", "append", "manual_attach"])
    def test_multiple_non_unique_roles_allowed(self, db_session, role):
        plan = _plan(db_session, f"b15-u1-{role}")
        root = _run(db_session, plan_id=plan.id)
        first = _run(
            db_session,
            plan_id=plan.id,
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role=role,
        )
        second = _run(
            db_session,
            plan_id=plan.id,
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role=role,
        )
        assert first.id != second.id
        assert first.chain_role == second.chain_role == role

    def test_sequence_and_fallback_coexist_for_same_parent_plan(self, db_session):
        plan = _plan(db_session, "b15-u1-seq-fb")
        root = _run(db_session, plan_id=plan.id)
        seq = _run(
            db_session,
            plan_id=plan.id,
            run_type="CHAIN",
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="sequence",
        )
        fb = _run(
            db_session,
            plan_id=plan.id,
            run_type="CHAIN",
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="fallback",
        )
        assert seq.id != fb.id


class TestPlanOnFailConstraints:
    def test_self_on_fail_rejected(self, db_session):
        plan = _plan(db_session, "b15-u1-self-fail")
        plan.on_fail_plan_id = plan.id
        db_session.add(plan)
        with pytest.raises(IntegrityError):
            db_session.commit()
        db_session.rollback()

    def test_defaults(self, db_session):
        plan = _plan(db_session, "b15-u1-defaults")
        db_session.refresh(plan)
        assert plan.fallback_device_scope == "failed_only"
        assert plan.auto_merge_on_fail is False
        root = _run(db_session, plan_id=plan.id)
        assert root.chain_role == "root"
        assert root.fallback_plan_triggered is False
