"""B15 U1 反例：next/on_fail 合并图环路与删除前置校验（#4296 §4.2）。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from backend.models.plan import Plan


def _uniq(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


def _minimal_steps() -> list[dict]:
    return [
        {
            "step_key": "init_0",
            "script_name": "check_device",
            "script_version": "1.0.0",
            "stage": "init",
            "sort_order": 0,
            "timeout_seconds": 30,
        },
    ]


@pytest.fixture(autouse=True)
def _seed_plan_defaults(db_session):
    from backend.models.project import Specialty, TestProject

    if not db_session.query(TestProject).filter_by(project_key="GENERIC").first():
        db_session.add(
            TestProject(project_key="GENERIC", display_name="通用（不限项目）")
        )
    if not db_session.query(Specialty).filter_by(key="ops").first():
        db_session.add(Specialty(key="ops", display_name="运维", sort_order=10))
    db_session.commit()
    yield


def _create_plan(client, auth_headers, name: str, **extra) -> dict:
    payload = {
        "name": name,
        "steps": _minimal_steps(),
        "project_key": "GENERIC",
        "specialty_key": "ops",
        **extra,
    }
    resp = client.post("/api/v1/plans", json=payload, headers=auth_headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]


class TestMergedGraphCycle:
    def test_cross_next_on_fail_cycle_rejected_on_update(
        self, client, auth_headers, sample_script,
    ):
        plan_a = _create_plan(client, auth_headers, _uniq("b15_a"))
        plan_b = _create_plan(client, auth_headers, _uniq("b15_b"))

        link_a = client.put(
            f"/api/v1/plans/{plan_a['id']}",
            json={
                "next_plan_id": plan_b["id"],
                "expected_updated_at": plan_a["updated_at"],
            },
            headers=auth_headers,
        )
        assert link_a.status_code == 200, link_a.text
        plan_a = link_a.json()["data"]

        # B.on_fail → A 与 A.next → B 构成交叉环。
        cycle = client.put(
            f"/api/v1/plans/{plan_b['id']}",
            json={
                "on_fail_plan_id": plan_a["id"],
                "expected_updated_at": plan_b["updated_at"],
            },
            headers=auth_headers,
        )
        assert cycle.status_code == 422, cycle.text
        assert "Cycle detected" in cycle.json()["detail"]

    def test_create_with_on_fail_and_next_round_trip(
        self, client, auth_headers, sample_script,
    ):
        fail_plan = _create_plan(client, auth_headers, _uniq("b15_fail"))
        next_plan = _create_plan(client, auth_headers, _uniq("b15_next"))
        created = _create_plan(
            client,
            auth_headers,
            _uniq("b15_root"),
            next_plan_id=next_plan["id"],
            on_fail_plan_id=fail_plan["id"],
            fallback_device_scope="succeeded_only",
            auto_merge_on_fail=True,
        )
        assert created["next_plan_id"] == next_plan["id"]
        assert created["on_fail_plan_id"] == fail_plan["id"]
        assert created["fallback_device_scope"] == "succeeded_only"
        assert created["auto_merge_on_fail"] is True


class TestDeleteOnFailReference:
    def test_delete_referenced_as_on_fail_returns_409(
        self, client, auth_headers, sample_script, db_session,
    ):
        target = _create_plan(client, auth_headers, _uniq("b15_del_tgt"))
        parent = _create_plan(
            client,
            auth_headers,
            _uniq("b15_del_parent"),
            on_fail_plan_id=target["id"],
        )
        assert parent["on_fail_plan_id"] == target["id"]

        resp = client.delete(
            f"/api/v1/plans/{target['id']}",
            headers=auth_headers,
            params={"expected_updated_at": target["updated_at"]},
        )
        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert "on_fail_plan" in detail
        assert str(parent["id"]) in detail
        # 目标仍在库中（非外键 500）。
        assert db_session.get(Plan, target["id"]) is not None
