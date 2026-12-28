"""V2-S5 U1a（#4684 / #4683）：系统锚点 Plan V1 隔离、run_context 脱敏、V1 准入泵隔离与 V2 快照只读兼容。"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from backend.models.enums import PlanRunStatus
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun
from backend.models.project import Specialty
from backend.models.schedule import TaskSchedule
from backend.services.admission_pump import (
    _pump_admission_tick_body,
    claim_queued_plan_runs,
)
from backend.services.ai_assistant.tools import execute_query
from backend.services.plan_contract import (
    V2_TRIGGER_ANCHOR_CREATED_BY,
    is_v2_trigger_anchor_plan,
)
from backend.services.plan_run_catalog import _project_run_context
from backend.services.plan_run_offline_policy import (
    DEFAULT_ABNORMAL_OFFLINE_SECONDS,
    _iter_snapshot_steps,
    resolve_run_offline_policy,
)
from backend.services.vbus_flash_admission import (
    is_vbus_flash_pipeline,
    is_vbus_flash_snapshot,
)


def _uniq(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


def _minimal_step_payload() -> list[dict]:
    return [
        {
            "step_key": "init_0",
            "script_name": "check_device",
            "script_version": "1.0.0",
            "stage": "init",
            "sort_order": 0,
            "timeout_seconds": 30,
        }
    ]


def _make_anchor_plan(db_session, *, name: str | None = None) -> Plan:
    spec = db_session.query(Specialty).filter_by(key="ops").first()
    plan = Plan(
        name=name or _uniq("[V2] Anchor"),
        description="system V2 trigger anchor",
        specialty_id=spec.id if spec else None,
        created_by=V2_TRIGGER_ANCHOR_CREATED_BY,
    )
    db_session.add(plan)
    db_session.commit()
    db_session.refresh(plan)
    return plan


def _make_normal_plan(
    db_session,
    *,
    created_by: str | None = None,
    name: str | None = None,
    with_step: bool = True,
) -> Plan:
    spec = db_session.query(Specialty).filter_by(key="ops").first()
    plan = Plan(
        name=name or _uniq("normal-plan"),
        description="normal plan",
        specialty_id=spec.id if spec else None,
        created_by=created_by,
    )
    db_session.add(plan)
    db_session.flush()
    if with_step:
        db_session.add(
            PlanStep(
                plan_id=plan.id,
                step_key="init_0",
                script_name="check_device",
                script_version="1.0.0",
                stage="init",
                sort_order=0,
                timeout_seconds=30,
                retry=0,
                enabled=True,
            )
        )
    db_session.commit()
    db_session.refresh(plan)
    return plan


class TestPlanContractAnchorPredicate:
    def test_constant_and_predicate_cases(self):
        assert V2_TRIGGER_ANCHOR_CREATED_BY == "system:v2_trigger_anchor"
        assert is_v2_trigger_anchor_plan(Plan(name="a", created_by=V2_TRIGGER_ANCHOR_CREATED_BY)) is True
        assert is_v2_trigger_anchor_plan({"created_by": V2_TRIGGER_ANCHOR_CREATED_BY}) is True
        assert is_v2_trigger_anchor_plan(Plan(name="b", created_by=None)) is False
        assert is_v2_trigger_anchor_plan(Plan(name="c", created_by="admin")) is False
        assert is_v2_trigger_anchor_plan(Plan(name="d", created_by="system:other")) is False
        assert is_v2_trigger_anchor_plan({"created_by": None}) is False
        assert is_v2_trigger_anchor_plan({}) is False
        assert is_v2_trigger_anchor_plan(None) is False


class TestPlansApiAnchorIsolation:
    def test_list_plans_hides_anchor_and_keeps_null_created_by_plan(
        self, client, auth_headers, db_session, sample_script,
    ):
        anchor = _make_anchor_plan(db_session, name="[V2] Monkey Anchor")
        null_owner = _make_normal_plan(db_session, created_by=None, name="legacy-null-owner")
        named_owner = _make_normal_plan(db_session, created_by="tester", name="named-owner")

        resp = client.get("/api/v1/plans", headers=auth_headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        ids = {item["id"] for item in body["items"]}
        assert anchor.id not in ids
        assert null_owner.id in ids
        assert named_owner.id in ids
        assert body["total"] == 2

        # 分页 total 与逐页遍历同样不包含锚点，且不漏普通 Plan
        page1 = client.get("/api/v1/plans?skip=0&limit=1", headers=auth_headers).json()
        page2 = client.get("/api/v1/plans?skip=1&limit=1", headers=auth_headers).json()
        assert page1["total"] == 2
        assert page2["total"] == 2
        paged_ids = {item["id"] for item in page1["items"] + page2["items"]}
        assert paged_ids == {null_owner.id, named_owner.id}

    def test_get_and_parameter_projection_hide_anchor_with_404(
        self, client, auth_headers, db_session, sample_script,
    ):
        anchor = _make_anchor_plan(db_session)
        null_owner = _make_normal_plan(db_session, created_by=None)

        get_anchor = client.get(f"/api/v1/plans/{anchor.id}", headers=auth_headers)
        assert get_anchor.status_code == 404, get_anchor.text

        proj_anchor = client.get(
            f"/api/v1/plans/{anchor.id}/parameter-projection",
            headers=auth_headers,
        )
        assert proj_anchor.status_code == 404, proj_anchor.text
        assert proj_anchor.json()["detail"]["code"] == "PLAN_NOT_FOUND"

        assert client.get(f"/api/v1/plans/{null_owner.id}", headers=auth_headers).status_code == 200
        assert (
            client.get(
                f"/api/v1/plans/{null_owner.id}/parameter-projection",
                headers=auth_headers,
            ).status_code
            == 200
        )

    def test_anchor_write_chain_and_run_endpoints_rejected_even_for_admin(
        self, client, admin_headers, db_session, sample_script, sample_device,
    ):
        anchor = _make_anchor_plan(db_session)

        # PUT（即使管理员且携带合法 expected_updated_at）
        put_resp = client.put(
            f"/api/v1/plans/{anchor.id}",
            json={
                "name": "hijacked",
                "expected_updated_at": anchor.updated_at.isoformat(),
            },
            headers=admin_headers,
        )
        assert put_resp.status_code in (403, 409), put_resp.text
        assert put_resp.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

        # DELETE
        del_resp = client.delete(f"/api/v1/plans/{anchor.id}", headers=admin_headers)
        assert del_resp.status_code in (403, 409), del_resp.text
        assert del_resp.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"
        assert db_session.get(Plan, anchor.id) is not None

        # POST append-chain-tail
        tail_resp = client.post(
            f"/api/v1/plans/{anchor.id}/append-chain-tail",
            json={"name": "tail-child", "steps": _minimal_step_payload()},
            headers=admin_headers,
        )
        assert tail_resp.status_code in (403, 409), tail_resp.text
        assert tail_resp.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

        # POST run/preview
        preview_resp = client.post(
            f"/api/v1/plans/{anchor.id}/run/preview",
            json={"device_ids": [sample_device.id]},
            headers=admin_headers,
        )
        assert preview_resp.status_code in (403, 409), preview_resp.text
        assert preview_resp.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

        # POST run
        run_resp = client.post(
            f"/api/v1/plans/{anchor.id}/run",
            json={"device_ids": [sample_device.id]},
            headers=admin_headers,
        )
        assert run_resp.status_code in (403, 409), run_resp.text
        assert run_resp.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

    def test_dag_next_and_on_fail_references_to_anchor_rejected(
        self, client, admin_headers, db_session, sample_script,
    ):
        anchor = _make_anchor_plan(db_session)
        normal = _make_normal_plan(db_session, created_by="admin")

        # POST /plans with next_plan_id -> anchor
        r_create_next = client.post(
            "/api/v1/plans",
            json={
                "name": _uniq("bad-next"),
                "specialty_key": "ops",
                "steps": _minimal_step_payload(),
                "next_plan_id": anchor.id,
            },
            headers=admin_headers,
        )
        assert r_create_next.status_code in (403, 409), r_create_next.text
        assert r_create_next.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

        # POST /plans with on_fail_plan_id -> anchor
        r_create_fail = client.post(
            "/api/v1/plans",
            json={
                "name": _uniq("bad-fail"),
                "specialty_key": "ops",
                "steps": _minimal_step_payload(),
                "on_fail_plan_id": anchor.id,
            },
            headers=admin_headers,
        )
        assert r_create_fail.status_code in (403, 409), r_create_fail.text
        assert r_create_fail.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

        # PUT /plans/{normal} setting next_plan_id -> anchor
        r_put_next = client.put(
            f"/api/v1/plans/{normal.id}",
            json={
                "expected_updated_at": normal.updated_at.isoformat(),
                "next_plan_id": anchor.id,
            },
            headers=admin_headers,
        )
        assert r_put_next.status_code in (403, 409), r_put_next.text
        assert r_put_next.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

        # PUT /plans/{normal} setting on_fail_plan_id -> anchor
        r_put_fail = client.put(
            f"/api/v1/plans/{normal.id}",
            json={
                "expected_updated_at": normal.updated_at.isoformat(),
                "on_fail_plan_id": anchor.id,
            },
            headers=admin_headers,
        )
        assert r_put_fail.status_code in (403, 409), r_put_fail.text
        assert r_put_fail.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

        # 正例：普通 Plan 正常挂链不受影响
        r_ok = client.post(
            "/api/v1/plans",
            json={
                "name": _uniq("good-next"),
                "specialty_key": "ops",
                "steps": _minimal_step_payload(),
                "next_plan_id": normal.id,
            },
            headers=admin_headers,
        )
        assert r_ok.status_code == 201, r_ok.text
        assert r_ok.json()["data"]["next_plan_id"] == normal.id


class TestSchedulesAnchorIsolation:
    def test_schedule_create_update_and_run_now_reject_anchor_plan(
        self, client, auth_headers, db_session, sample_device,
    ):
        anchor = _make_anchor_plan(db_session)
        normal = _make_normal_plan(db_session, created_by=None, with_step=False)

        # POST 绑定系统锚点被拒
        r_create = client.post(
            "/api/v1/schedules",
            json={
                "name": "Anchor Cron",
                "cron_expr": "0 3 * * *",
                "plan_id": anchor.id,
                "device_ids": [sample_device.id],
                "enabled": True,
            },
            headers=auth_headers,
        )
        assert r_create.status_code in (400, 409), r_create.text
        assert r_create.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"

        # 正例：普通 created_by=None Plan 可正常创建定时任务
        r_ok = client.post(
            "/api/v1/schedules",
            json={
                "name": "Normal Cron",
                "cron_expr": "0 4 * * *",
                "plan_id": normal.id,
                "device_ids": [sample_device.id],
                "enabled": True,
            },
            headers=auth_headers,
        )
        assert r_ok.status_code == 200, r_ok.text
        sched_id = r_ok.json()["id"]

        # PUT 将既有定时任务改指系统锚点被拒
        r_put = client.put(
            f"/api/v1/schedules/{sched_id}",
            json={"plan_id": anchor.id},
            headers=auth_headers,
        )
        assert r_put.status_code in (400, 409), r_put.text
        assert r_put.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"
        db_session.expire_all()
        assert db_session.get(TaskSchedule, sched_id).plan_id == normal.id

        # 即使 DB 已有指向锚点的定时任务，run-now 同样拦截
        bad_sched = TaskSchedule(
            name="Preexisting Anchor Cron",
            cron_expression="0 5 * * *",
            plan_id=anchor.id,
            device_ids=[sample_device.id],
            enabled=True,
        )
        db_session.add(bad_sched)
        db_session.commit()
        r_run = client.post(
            f"/api/v1/schedules/{bad_sched.id}/run-now",
            headers=auth_headers,
        )
        assert r_run.status_code in (400, 409), r_run.text
        assert r_run.json()["detail"]["code"] == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"


class TestAiAssistantAndRunContextOutboxStripping:
    def test_ai_assistant_tools_isolate_anchor_and_strip_outbox(
        self, db_session, sample_script, sample_device,
    ):
        anchor = _make_anchor_plan(db_session, name="[V2] Anchor Monkey")
        normal_null = _make_normal_plan(db_session, created_by=None, name="Normal Null Plan")

        listed = execute_query(db_session, "list_plans", {"limit": 20})
        assert anchor.name not in listed
        assert f"#{anchor.id}" not in listed
        assert normal_null.name in listed

        anchor_detail = execute_query(db_session, "get_plan_detail", {"plan_id": anchor.id})
        assert "不存在" in anchor_detail

        normal_detail = execute_query(db_session, "get_plan_detail", {"plan_id": normal_null.id})
        assert normal_null.name in normal_detail

        anchor_preview = execute_query(
            db_session,
            "preview_plan_dispatch",
            {"plan_id": anchor.id, "device_ids": [sample_device.id]},
        )
        assert "预检失败" in anchor_preview
        assert "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE" in anchor_preview

        # 挂在锚点 Plan 下的 V2 PlanRun：助手详情可正常查看，但剥离 v2_dispatch_outbox
        run = PlanRun(
            plan_id=anchor.id,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            triggered_by="tester",
            plan_snapshot={"workflow_version": 2, "plan": {"specialty_key": "monkey"}, "v2_steps": []},
            run_context={
                "execution_engine": "v2",
                "note": "visible-key",
                "v2_dispatch_outbox": [{"command_id": "dispatch-1-e1", "steps": []}],
            },
        )
        db_session.add(run)
        db_session.commit()

        run_detail = execute_query(db_session, "get_plan_run_detail", {"run_id": run.id})
        assert f"PlanRun #{run.id}" in run_detail
        assert "v2_dispatch_outbox" not in run_detail
        assert "execution_engine" in run_detail
        assert "note" in run_detail

    def test_project_run_context_strips_outbox_without_mutating_orm(self):
        # 无 dispatch_state 场景
        pr_plain = PlanRun(
            plan_id=1,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            plan_snapshot={},
            run_context={
                "execution_engine": "v2",
                "note": "keep-me",
                "v2_dispatch_outbox": [{"job_id": 10}],
            },
        )
        projected = _project_run_context(pr_plain)
        assert projected is not None
        assert "v2_dispatch_outbox" not in projected
        assert projected["execution_engine"] == "v2"
        assert projected["note"] == "keep-me"
        # 不修改原 ORM dict
        assert "v2_dispatch_outbox" in pr_plain.run_context

        # 含 dispatch_state 场景
        pr_with_state = PlanRun(
            plan_id=1,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            plan_snapshot={},
            run_context={
                "execution_engine": "v2",
                "dispatch_state": {"status": "publishing"},
                "v2_dispatch_outbox": [{"job_id": 11}],
            },
        )
        projected_state = _project_run_context(pr_with_state)
        assert projected_state is not None
        assert "v2_dispatch_outbox" not in projected_state
        assert projected_state["dispatch_state"]["status"] == "publishing"
        assert projected_state["dispatch_state"]["stale"] is False

        # run_context=None 透传 None
        pr_none = PlanRun(
            plan_id=1,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            plan_snapshot={},
            run_context=None,
        )
        assert _project_run_context(pr_none) is None

    def test_plan_run_list_and_detail_display_anchor_plan_runs_without_outbox(
        self, client, auth_headers, db_session,
    ):
        anchor = _make_anchor_plan(db_session, name="[V2] Monkey")
        run = PlanRun(
            plan_id=anchor.id,
            status=PlanRunStatus.RUNNING.value,
            run_type="MANUAL",
            triggered_by="tester",
            plan_snapshot={
                "workflow_version": 2,
                "plan": {"id": anchor.id, "specialty_key": "monkey"},
                "v2_steps": [
                    {
                        "step_id": "s4a",
                        "stage": "WORKFLOW_STAGE_LOOP_4A_MONITOR",
                        "action": "builtin:probe_process",
                        "params": {},
                    }
                ],
            },
            run_context={
                "execution_engine": "v2",
                "note": "anchor-run-visible",
                "dispatch_state": {"status": "publishing"},
                "v2_dispatch_outbox": [{"command_id": "secret-internal-cmd"}],
            },
        )
        db_session.add(run)
        db_session.commit()

        # PlanRun 列表页仍可正常展示锚点 Plan 下的历史 Run 与 plan_name，且不含 outbox
        list_resp = client.get("/api/v1/plan-runs", headers=auth_headers)
        assert list_resp.status_code == 200, list_resp.text
        items = list_resp.json()["data"]["items"]
        matched = [item for item in items if item["id"] == run.id]
        assert len(matched) == 1
        assert matched[0]["plan_name"] == "[V2] Monkey"
        assert "v2_dispatch_outbox" not in (matched[0]["run_context"] or {})
        assert matched[0]["run_context"]["execution_engine"] == "v2"
        assert matched[0]["run_context"]["note"] == "anchor-run-visible"

        # PlanRun 详情页同样正常展示 plan_name 且不含 outbox
        detail_resp = client.get(f"/api/v1/plan-runs/{run.id}", headers=auth_headers)
        assert detail_resp.status_code == 200, detail_resp.text
        detail = detail_resp.json()["data"]
        assert detail["plan_name"] == "[V2] Monkey"
        assert "v2_dispatch_outbox" not in (detail["run_context"] or {})
        assert detail["run_context"]["execution_engine"] == "v2"
        assert detail["run_context"]["note"] == "anchor-run-visible"

        # DB 原值未被破坏
        db_session.expire_all()
        reloaded = db_session.get(PlanRun, run.id)
        assert "v2_dispatch_outbox" in (reloaded.run_context or {})


class TestAdmissionPumpV1V2Isolation:
    def test_claim_and_queue_depth_ignore_v2_and_keep_null_and_v1_runs(
        self, db_session, monkeypatch,
    ):
        import backend.services.admission_pump as pump_mod

        plan = _make_normal_plan(db_session, created_by="tester", with_step=False)
        now = datetime.now(timezone.utc)

        v2_run = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.QUEUED.value,
            run_type="MANUAL",
            triggered_by="v2-api",
            plan_snapshot={"workflow_version": 2, "v2_steps": []},
            run_context={"execution_engine": "v2", "dispatch_state": {"status": "queued"}},
            enqueued_at=now,
        )
        v1_null_ctx = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.QUEUED.value,
            run_type="MANUAL",
            triggered_by="legacy",
            plan_snapshot={"steps": []},
            run_context=None,
            enqueued_at=now,
        )
        v1_no_key_ctx = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.QUEUED.value,
            run_type="MANUAL",
            triggered_by="v1-api",
            plan_snapshot={"steps": []},
            run_context={"note": "missing-execution-engine"},
            enqueued_at=now,
        )
        v1_explicit_ctx = PlanRun(
            plan_id=plan.id,
            status=PlanRunStatus.QUEUED.value,
            run_type="MANUAL",
            triggered_by="v1-api",
            plan_snapshot={"steps": []},
            run_context={"execution_engine": "v1"},
            enqueued_at=now,
        )
        db_session.add_all([v2_run, v1_null_ctx, v1_no_key_ctx, v1_explicit_ctx])
        db_session.commit()

        class _BorrowSession:
            def __enter__(self):
                return db_session

            def __exit__(self, exc_type, exc, tb):
                return False

        observed_depths: list[int] = []
        enqueued_ids: list[int] = []

        monkeypatch.setattr(pump_mod, "SessionLocal", lambda: _BorrowSession())
        monkeypatch.setattr(
            pump_mod, "set_admission_queue_depth", lambda depth: observed_depths.append(depth),
        )

        summary = {
            "claimed": 0,
            "enqueued": 0,
            "requeued_on_enqueue_failure": 0,
            "skipped_not_leader": 0,
        }
        result = _pump_admission_tick_body(
            summary,
            lambda _name, **kw: enqueued_ids.append(kw["plan_run_id"]) or True,
            lambda: True,
        )

        # 仅统计并认领 3 条 V1 Run（含 run_context IS NULL / 缺键 / v1），忽略 v2_run
        assert observed_depths == [3]
        assert result["claimed"] == 3
        assert set(enqueued_ids) == {v1_null_ctx.id, v1_no_key_ctx.id, v1_explicit_ctx.id}
        assert v2_run.id not in enqueued_ids

        db_session.expire_all()
        assert db_session.get(PlanRun, v2_run.id).status == PlanRunStatus.QUEUED.value
        assert db_session.get(PlanRun, v2_run.id).admission_attempt_id is None
        assert db_session.get(PlanRun, v1_null_ctx.id).status == PlanRunStatus.PRECHECK.value
        assert db_session.get(PlanRun, v1_no_key_ctx.id).status == PlanRunStatus.PRECHECK.value
        assert db_session.get(PlanRun, v1_explicit_ctx.id).status == PlanRunStatus.PRECHECK.value

        # 队列仅剩 V2 Run 时，再次 tick 深度为 0 且不认领任何记录
        observed_depths.clear()
        assert claim_queued_plan_runs(db_session) == []
        summary_second = {
            "claimed": 0,
            "enqueued": 0,
            "requeued_on_enqueue_failure": 0,
            "skipped_not_leader": 0,
        }
        _pump_admission_tick_body(summary_second, lambda *_a, **_kw: True, lambda: True)
        assert observed_depths == [0]
        assert summary_second["claimed"] == 0


class TestVbusFlashAdmissionV2Compat:
    @pytest.mark.parametrize(
        "payload,expected",
        [
            # MTK vbus_cycle（FLASH / WORKFLOW_STAGE_FLASH / int 1）
            (
                {
                    "workflow_version": 2,
                    "v2_steps": [
                        {
                            "stage": "FLASH",
                            "action": "script:flash_firmware",
                            "params": {"trigger_mode": "vbus_cycle"},
                        }
                    ],
                },
                True,
            ),
            (
                {
                    "workflow_version": 2,
                    "v2_steps": [
                        {
                            "stage": "WORKFLOW_STAGE_FLASH",
                            "action": "script:flash_firmware_unisoc_bsl_vbus",
                            "params": {"trigger_mode": "vbus_cycle"},
                        },
                        {
                            "stage": "WORKFLOW_STAGE_LOOP_4A_MONITOR",
                            "action": "script:monkey_check",
                            "params": {},
                        },
                    ],
                },
                True,
            ),
            (
                {
                    "workflow_version": 2,
                    "v2_steps": [
                        {
                            "stage": 1,
                            "action_kind": 2,
                            "action_name": "flash_firmware",
                            "params_json": '{"trigger_mode":"vbus_cycle"}',
                        }
                    ],
                },
                True,
            ),
            # 禁用的前置步骤被跳过后，首个启用 Stage 1 是 vbus_cycle → True
            (
                {
                    "workflow_version": 2,
                    "v2_steps": [
                        {
                            "stage": "FLASH",
                            "action": "script:check_device",
                            "enabled": False,
                            "params": {},
                        },
                        {
                            "stage": "FLASH",
                            "action": "script:flash_firmware",
                            "enabled": True,
                            "params": {"trigger_mode": "vbus_cycle"},
                        },
                    ],
                },
                True,
            ),
            # 启用中的非刷机步骤排在 Stage 1 首位 → False（守 ADR-0063 D4 首步不变量）
            (
                {
                    "workflow_version": 2,
                    "v2_steps": [
                        {
                            "stage": "FLASH",
                            "action": "script:check_device",
                            "enabled": True,
                            "params": {},
                        },
                        {
                            "stage": "FLASH",
                            "action": "script:flash_firmware",
                            "enabled": True,
                            "params": {"trigger_mode": "vbus_cycle"},
                        },
                    ],
                },
                False,
            ),
            # adb_reboot / 缺 trigger_mode / 非 vbus 脚本 / 非 Stage 1 → False
            (
                {
                    "workflow_version": 2,
                    "v2_steps": [
                        {
                            "stage": "FLASH",
                            "action": "script:flash_firmware",
                            "params": {"trigger_mode": "adb_reboot"},
                        }
                    ],
                },
                False,
            ),
            (
                {
                    "workflow_version": 2,
                    "v2_steps": [
                        {
                            "stage": "FLASH",
                            "action": "script:flash_firmware_unisoc_bsl_vbus",
                            "params": {},
                        }
                    ],
                },
                False,
            ),
            (
                {
                    "workflow_version": 2,
                    "v2_steps": [
                        {
                            "stage": "PRE_TEST",
                            "action": "script:flash_firmware",
                            "params": {"trigger_mode": "vbus_cycle"},
                        }
                    ],
                },
                False,
            ),
            ({"workflow_version": 2, "v2_steps": []}, False),
            ({"workflow_version": 2, "v2_steps": "invalid"}, False),
        ],
    )
    def test_v2_snapshot_and_pipeline_vbus_detection(self, payload, expected):
        assert is_vbus_flash_snapshot(payload) is expected
        assert is_vbus_flash_pipeline(payload) is expected

    def test_v1_regression_unchanged(self):
        v1_vbus_snapshot = {
            "steps": [
                {
                    "step_key": "flash",
                    "stage": "init",
                    "sort_order": 0,
                    "script_name": "flash_firmware",
                    "script_version": "1.4.0",
                    "enabled": True,
                    "params": {"trigger_mode": "vbus_cycle"},
                }
            ]
        }
        v1_adb_snapshot = {
            "steps": [
                {
                    "step_key": "flash",
                    "stage": "init",
                    "sort_order": 0,
                    "script_name": "flash_firmware",
                    "script_version": "1.4.0",
                    "enabled": True,
                    "params": {"trigger_mode": "adb_reboot"},
                }
            ]
        }
        assert is_vbus_flash_snapshot(v1_vbus_snapshot) is True
        assert is_vbus_flash_snapshot(v1_adb_snapshot) is False
        assert (
            is_vbus_flash_pipeline(
                {
                    "lifecycle": {
                        "init": [
                            {
                                "action": "script:flash_firmware",
                                "params": {"trigger_mode": "vbus_cycle"},
                            }
                        ]
                    }
                }
            )
            is True
        )


class TestPlanRunOfflinePolicyV2Compat:
    def test_v2_pure_stage1_flash_is_offline_expected(self):
        pure_flash = {
            "workflow_version": 2,
            "plan": {"specialty_key": "ops"},
            "v2_steps": [
                {
                    "stage": "WORKFLOW_STAGE_FLASH",
                    "action": "script:flash_firmware_unisoc_bsl_vbus",
                    "params": {"trigger_mode": "vbus_cycle"},
                },
                {
                    "stage": "WORKFLOW_STAGE_PRE_TEST",
                    "action": "script:oobe_skip",
                    "params": {},
                },
            ],
        }
        assert resolve_run_offline_policy(pure_flash) == (True, 0)

    @pytest.mark.parametrize(
        "stage_4a",
        [
            "EXECUTE",
            "WORKFLOW_STAGE_EXECUTE",
            "LOOP_4A_MONITOR",
            "WORKFLOW_STAGE_LOOP_4A_MONITOR",
            4,
        ],
    )
    def test_v2_stage1_flash_plus_stage4a_monkey_is_not_offline_expected(self, stage_4a):
        combined = {
            "workflow_version": 2,
            "plan": {"specialty_key": "monkey"},
            "v2_steps": [
                {
                    "stage": "FLASH",
                    "action": "script:flash_firmware",
                    "params": {"trigger_mode": "vbus_cycle", "max_offline_seconds": 120},
                },
                {
                    "stage": "PRE_TEST",
                    "action": "script:sync_device_time",
                    "params": {},
                },
                {
                    "stage": stage_4a,
                    "action": "script:monkey_check",
                    "params": {},
                },
            ],
        }
        # 对齐 ADR-0073 D2.1：不被 Stage 1 flash_* 误判为 offline_expected=True，且忽略 Stage 1 阈值
        assert resolve_run_offline_policy(combined) == (False, DEFAULT_ABNORMAL_OFFLINE_SECONDS)

    def test_v2_stage1_flash_plus_stage4a_powercycle_still_offline_expected(self):
        combined_pc = {
            "workflow_version": 2,
            "plan": {"specialty_key": "ops"},
            "v2_steps": [
                {
                    "stage": "FLASH",
                    "action": "script:flash_firmware",
                    "params": {},
                },
                {
                    "stage": "WORKFLOW_STAGE_LOOP_4A_MONITOR",
                    "action": "script:powercycle_check",
                    "params": {},
                },
            ],
        }
        assert resolve_run_offline_policy(combined_pc) == (True, 0)

    def test_v2_max_offline_seconds_override_from_stage4b_and_stage4a(self):
        # Stage 4A 覆写（含 builtin:* 步骤）
        override_4a = {
            "workflow_version": 2,
            "plan": {"specialty_key": "monkey"},
            "v2_steps": [
                {"stage": "FLASH", "action": "script:flash_firmware", "params": {}},
                {
                    "stage": "EXECUTE",
                    "action": "builtin:probe_process",
                    "params": {"max_offline_seconds": 900},
                },
            ],
        }
        assert resolve_run_offline_policy(override_4a) == (False, 900)

        # Stage 4B 覆写（PATROL / WORKFLOW_STAGE_PATROL / LOOP_4B_LOG_FUNNEL）
        override_4b = {
            "workflow_version": 2,
            "plan": {"specialty_key": "sleep"},
            "v2_steps": [
                {"stage": "FLASH", "action": "script:flash_firmware", "params": {}},
                {"stage": "WORKFLOW_STAGE_EXECUTE", "action": "script:sleep_check", "params": {"max_offline_seconds": 900}},
                {"stage": "WORKFLOW_STAGE_PATROL", "action": "builtin:noop", "params": {"max_offline_seconds": 600}},
            ],
        }
        assert resolve_run_offline_policy(override_4b) == (False, 600)

        # Stage 4B 使用 proto 枚举名 + 显式 0 关闭
        disable_4b = {
            "workflow_version": 2,
            "plan": {"specialty_key": "gpu"},
            "v2_steps": [
                {
                    "stage": "WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL",
                    "action": "builtin:noop",
                    "params": {"max_offline_seconds": 0},
                },
            ],
        }
        assert resolve_run_offline_policy(disable_4b) == (False, 0)

    def test_iter_snapshot_steps_and_v1_regression_unchanged(self):
        v2_snap = {
            "workflow_version": 2,
            "v2_steps": [
                {"stage": "FLASH", "action": "script:flash_firmware", "enabled": False},
                {"stage": "EXECUTE", "action": "script:monkey_check", "enabled": True},
            ],
        }
        assert len(_iter_snapshot_steps(v2_snap)) == 1

        # 存量 V1 快照（monkey 夹带 init flash_firmware）行为零变化：仍返回 (True, 0)
        v1_mixed = {
            "plan": {"specialty_key": "monkey"},
            "steps": [
                {"stage": "init", "script_name": "flash_firmware", "params": {}},
                {
                    "stage": "patrol",
                    "script_name": "monkey_check",
                    "params": {"max_offline_seconds": 900},
                },
            ],
        }
        assert resolve_run_offline_policy(v1_mixed) == (True, 0)
