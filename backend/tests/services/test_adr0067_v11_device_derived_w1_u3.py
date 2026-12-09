"""ADR-0067 Accepted v1.1 / 批次 B16 (#4388) W1-U3 验收测试。

覆盖：
1. 全 serial_conflict 设备硬拒（通用 Plan 与绑定 Plan 的 preview / prepare 均抛 PlanDispatchError）；
2. 通用 Plan（plan.project_id IS NULL）路径 B 完整真值表：
   - 100% 单归属 USER+ACTIVE 非空 log_profile → applied (device_derived) + L1/L2/L3 投影；
   - 跨项目混选（含多数占优）/ 部分未映射 / 全未映射 → skipped_device_mismatch（绝不用众数激活预设）；
   - 唯一派生项目为 ARCHIVED / SEED → skipped_project_inactive (device_derived)；
   - 唯一派生项目为空 log_profile → skipped_empty_profile (device_derived)；
   - 无启用 log_prepare 步骤 → not_applicable 且单快照冻结 PlanRun.project_id；
   - PRODUCT 规则优先于 MODEL 规则（ADR-0029 v2.7）。
3. 单次 SQL 归属读快照证明（SQLAlchemy before_cursor_execute 断言 project_model 仅查 1 次）；
4. 隔离 PostgreSQL 并发交错测试：
   - 单次归属读快照后并发解绑 project_model，PlanRun.project_id 与
     plan_snapshot["project_log_profile"]["project_id"] 保持一致不分裂，且派生
     TestProject (FOR SHARE) 阻塞并发 FOR UPDATE；
   - 并发 update_project_facets (FOR UPDATE) 提交 v1→v2 后，路径 B 锁后重验拒绝旧指纹。
5. 隔离 PostgreSQL R1 Owner 选项 a 反例（ADR-0067 §5 反例 13）：
   - 通用 Plan 传入 [d1(A), d2(B, serial_conflict), d3(B, serial_conflict)]（2 > 1）→
     applied(device_derived, A) 且 PlanRun.project_id == A.id（不被 B 反超）、
     无误报 project_mixed、dispatch_rejected_devices 与 excluded_serial_conflict_device_ids
     保留 d2/d3、物化 2 条拒绝态 FAILED job 且项目 B 覆盖查询不纳管该 Run。
6. stp-l1-v3: 协议升级与漂移拒收（HTTP 409 拒旧 v1/v2；resolution_source 变化与归属重映射拒收）；
7. 全入口一致性（定时 SCHEDULE、链式 CHAIN、AI 助手与 B15 catchup/append 子计划独立解析）。
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from backend.models.enums import HostStatus, JobStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun
from backend.models.project import TestProject
from backend.models.project_model import ProjectModel
from backend.models.resource_pool import ResourcePool
from backend.models.script import Script
from backend.services.ai_assistant.dispatch import execute_dispatch_plan_run
from backend.services.plan_confirmation import (
    PlanConfirmationChanged,
    canonical_confirmation_document,
    confirmation_fingerprint,
    fingerprint_format_ok,
    is_legacy_fingerprint_format,
    load_plan_graph_for_confirmation,
)
from backend.services.plan_dispatcher_core import (
    PlanDispatchError,
    build_lifecycle_from_snapshot,
)
from backend.services.plan_dispatcher_sync import (
    _fetch_script_metadata,
    _prepare_queued_plan_run,
    dispatch_plan_sync,
    materialize_serial_rejected_jobs,
    prepare_plan_run,
    preview_plan_dispatch_sync,
)
from backend.services.plan_parameter_projection import project_job, project_snapshot
from backend.services.plan_run_tree import create_child_plan_run
from backend.services.project_log_profile import (
    RESOLUTION_SOURCE_DEVICE_DERIVED,
    RESOLUTION_SOURCE_PLAN_BOUND,
    STATUS_APPLIED,
    STATUS_NOT_APPLICABLE,
    STATUS_SKIPPED_DEVICE_MISMATCH,
    STATUS_SKIPPED_EMPTY_PROFILE,
    STATUS_SKIPPED_PROJECT_INACTIVE,
    STATUS_SKIPPED_UNBOUND_PLAN,
    resolve_project_log_profile_static,
)


def _seed_log_prepare_110(db) -> Script:
    row = (
        db.query(Script)
        .filter_by(name="log_prepare", version="1.1.0")
        .one_or_none()
    )
    if row is None:
        row = Script(
            name="log_prepare",
            display_name="log_prepare",
            category="device",
            script_type="python",
            version="1.1.0",
            nfs_path="/opt/stability-test-agent/agent/scripts/log_prepare/v1.1.0/log_prepare.py",
            content_sha256="96e59b4d719ec5047e59de194bc7366d4d5bc17a3c0c011c1096db004928de3d",
            param_schema={
                "mobilelog_size_mb": {"type": "integer", "default": 4096, "minimum": 256, "maximum": 20480},
                "mtk_auto_start": {"type": "boolean", "default": True},
                "aee_mode": {"type": "string", "nullable": True, "pattern": "^[0-9]{1,2}$"},
                "ylog_size_mb": {"type": "integer", "default": 4096, "minimum": 64, "maximum": 10240},
                "ylog_rotate": {"type": "boolean", "default": True},
                "ylog_required_streams": {
                    "type": "array",
                    "default": ["android", "kernel"],
                    "minItems": 1,
                    "items": {"type": "string", "enum": ["android", "kernel", "uboot", "lastlog"]},
                    "required_items": ["android", "kernel"],
                },
            },
            default_params={
                "mobilelog_size_mb": 4096,
                "mtk_auto_start": True,
                "ylog_size_mb": 4096,
                "ylog_rotate": True,
                "ylog_required_streams": ["android", "kernel"],
            },
            is_active=True,
        )
        db.add(row)
        db.flush()
    return row


def _seed_noop_script(db) -> Script:
    row = (
        db.query(Script)
        .filter_by(name="check_device", version="1.0.0")
        .one_or_none()
    )
    if row is None:
        row = Script(
            name="check_device",
            display_name="check_device",
            category="device",
            script_type="python",
            version="1.0.0",
            nfs_path="/opt/stability-test-agent/agent/scripts/check_device/v1.0.0/check_device.py",
            content_sha256="deadbeef" * 8,
            param_schema={},
            default_params={},
            is_active=True,
        )
        db.add(row)
        db.flush()
    return row


def _make_project(
    db,
    key: str,
    *,
    source: str = "USER",
    status: str = "ACTIVE",
    log_profile: dict | None = None,
    version: int = 0,
) -> TestProject:
    proj = TestProject(
        project_key=key,
        display_name=key,
        source=source,
        status=status,
        log_profile=log_profile,
        log_profile_version=version,
    )
    db.add(proj)
    db.flush()
    return proj


def _bind_rule(
    db,
    project: TestProject,
    match_value: str,
    *,
    match_type: str = "MODEL",
    active: bool = True,
) -> ProjectModel:
    row = ProjectModel(
        project_id=project.id,
        match_type=match_type,
        match_value=match_value,
        is_active=active,
    )
    db.add(row)
    db.flush()
    return row


def _make_device(
    db,
    host_id: str,
    serial: str,
    *,
    model: str | None = None,
    product: str | None = None,
    status: str = "ONLINE",
) -> Device:
    host = db.get(Host, host_id)
    if host is None:
        host = Host(id=host_id, hostname=host_id, status=HostStatus.ONLINE.value)
        db.add(host)
        db.flush()
    dev = Device(
        serial=serial,
        host_id=host_id,
        model=model,
        product=product,
        status=status,
    )
    db.add(dev)
    db.flush()
    return dev


def _make_plan(
    db,
    name: str,
    *,
    project_id: int | None = None,
    with_log_prepare: bool = True,
    step_params: dict | None = None,
) -> Plan:
    plan = Plan(name=name, project_id=project_id, created_by="tester")
    db.add(plan)
    db.flush()
    if with_log_prepare:
        _seed_log_prepare_110(db)
        db.add(
            PlanStep(
                plan_id=plan.id,
                step_key="log_prepare",
                script_name="log_prepare",
                script_version="1.1.0",
                stage="init",
                sort_order=0,
                params=step_params if step_params is not None else {},
                enabled=True,
            )
        )
    else:
        _seed_noop_script(db)
        db.add(
            PlanStep(
                plan_id=plan.id,
                step_key="check",
                script_name="check_device",
                script_version="1.0.0",
                stage="init",
                sort_order=0,
                params={},
                enabled=True,
            )
        )
    db.flush()
    return plan


class TestGenericPlanPathBTruthTable:
    """ADR-0067 v1.1 路径 B：通用 Plan 设备推导全真值表与全冲突硬拒。"""

    def test_all_serial_conflict_rejected_for_generic_plan(self, db_session):
        plan = _make_plan(db_session, "u3-generic-all-sc", project_id=None)
        d_sc1 = _make_device(db_session, "h-u3-sc", "0123456789ABCDEF", model="M_SC")
        d_sc2 = _make_device(db_session, "h-u3-sc2", "1234567890ABCDEF", model="M_SC")
        db_session.commit()

        with pytest.raises(PlanDispatchError, match="serial conflicts"):
            preview_plan_dispatch_sync(plan.id, [d_sc1.id, d_sc2.id], db_session)
        with pytest.raises(PlanDispatchError, match="serial conflicts"):
            prepare_plan_run(plan.id, [d_sc1.id, d_sc2.id], "tester", db_session)

    def test_generic_plan_derives_single_active_user_project_end_to_end(self, db_session):
        proj_a = _make_project(
            db_session,
            "u3-honor-a",
            log_profile={"aee_mode": "3", "mobilelog_size_mb": 2048},
            version=2,
        )
        _bind_rule(db_session, proj_a, "U3_MLD_NX2")
        d1 = _make_device(db_session, "h-u3-a", "SN-U3-A01", model="U3_MLD_NX2")
        d2 = _make_device(db_session, "h-u3-a", "SN-U3-A02", model="U3_MLD_NX2")
        plan = _make_plan(db_session, "u3-generic-monkey", project_id=None)
        db_session.commit()

        preview = preview_plan_dispatch_sync(plan.id, [d1.id, d2.id], db_session)
        plp = preview["project_log_profile"]
        assert plp["status"] == STATUS_APPLIED
        assert plp["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        assert plp["project_id"] == proj_a.id
        assert plp["project_key"] == "u3-honor-a"
        assert plp["log_profile_version"] == 2
        assert plp["effective_profile"] == {"aee_mode": "3", "mobilelog_size_mb": 2048}
        assert plp["evaluated_device_ids"] == sorted([d1.id, d2.id])
        assert preview["confirmation_fingerprint"].startswith("stp-l1-v3:")
        assert preview["lifecycle"]["init"][0]["params"]["aee_mode"] == "3"
        assert preview["lifecycle"]["init"][0]["params"]["mobilelog_size_mb"] == 2048

        # L1 dispatch_decisions 明确标注设备推导
        decisions = preview["parameter_projection"]["dispatch_decisions"]
        assert any(
            d["kind"] == "project_log_profile" and "自动推导" in (d["factors"] or [""])[0]
            for d in decisions
        )

        pr = prepare_plan_run(
            plan.id,
            [d1.id, d2.id],
            "tester",
            db_session,
            confirmation_fingerprint=preview["confirmation_fingerprint"],
        )
        assert pr.project_id == proj_a.id
        assert pr.run_context.get("project_inferred") is True
        assert "project_mixed" not in pr.run_context
        assert pr.plan_snapshot["project_log_profile"]["status"] == STATUS_APPLIED
        assert pr.plan_snapshot["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        assert pr.plan_snapshot["project_log_profile"]["project_id"] == proj_a.id
        assert pr.plan_snapshot["steps"][0]["params"] == {}

        # L2 & L3 投影保留 resolution_source 与 project_preset
        l2 = project_snapshot(pr.plan_snapshot, pr.run_context, plan_id=plan.id, plan_run_id=pr.id)
        assert l2.project_log_profile is not None
        assert l2.project_log_profile.status == STATUS_APPLIED
        assert l2.project_log_profile.resolution_source == RESOLUTION_SOURCE_DEVICE_DERIVED
        l2_items = {tuple(i.path): i for i in l2.steps[0].params}
        assert l2_items[("aee_mode",)].source == "project_preset"
        assert l2_items[("aee_mode",)].authority == "project_preset:u3-honor-a@v2"

        lc = build_lifecycle_from_snapshot(pr.plan_snapshot)
        l3 = project_job(
            plan_snapshot=pr.plan_snapshot,
            run_context=pr.run_context,
            job_id=77,
            device_id=d1.id,
            host_id="h-u3-a",
            plan_run_id=pr.id,
            plan_id=plan.id,
            pipeline_def={"lifecycle": lc},
            allocation_params=None,
            claim_watcher_policy=None,
        )
        assert l3.project_log_profile is not None
        assert l3.project_log_profile.resolution_source == RESOLUTION_SOURCE_DEVICE_DERIVED
        l3_items = {tuple(i.path): i for i in l3.steps[0].params}
        assert l3_items[("mobilelog_size_mb",)].value == 2048
        assert l3_items[("mobilelog_size_mb",)].source == "project_preset"

    def test_generic_plan_skip_states_mixed_unmapped_inactive_empty_and_not_applicable(
        self, db_session,
    ):
        proj_a = _make_project(
            db_session, "u3-sk-a", log_profile={"aee_mode": "3"}, version=1,
        )
        proj_b = _make_project(
            db_session, "u3-sk-b", log_profile={"aee_mode": "4"}, version=1,
        )
        proj_arch = _make_project(
            db_session, "u3-sk-arch", status="ARCHIVED", log_profile={"aee_mode": "3"}, version=1,
        )
        proj_seed = _make_project(
            db_session, "u3-sk-seed", source="SEED", log_profile={"aee_mode": "3"}, version=1,
        )
        proj_empty = _make_project(
            db_session, "u3-sk-empty", log_profile=None, version=0,
        )
        _bind_rule(db_session, proj_a, "SK_A")
        _bind_rule(db_session, proj_b, "SK_B")
        _bind_rule(db_session, proj_arch, "SK_ARCH")
        _bind_rule(db_session, proj_seed, "SK_SEED")
        _bind_rule(db_session, proj_empty, "SK_EMPTY")

        da1 = _make_device(db_session, "h-sk", "SN-SK-A1", model="SK_A")
        da2 = _make_device(db_session, "h-sk", "SN-SK-A2", model="SK_A")
        db1 = _make_device(db_session, "h-sk", "SN-SK-B1", model="SK_B")
        du = _make_device(db_session, "h-sk", "SN-SK-U1", model="SK_UNMAPPED")
        d_arch = _make_device(db_session, "h-sk", "SN-SK-ARCH", model="SK_ARCH")
        d_seed = _make_device(db_session, "h-sk", "SN-SK-SEED", model="SK_SEED")
        d_empty = _make_device(db_session, "h-sk", "SN-SK-EMPTY", model="SK_EMPTY")

        generic_plan = _make_plan(db_session, "u3-sk-generic", project_id=None)
        noop_plan = _make_plan(
            db_session, "u3-sk-noop", project_id=None, with_log_prepare=False,
        )
        db_session.commit()

        # 1) 混选（A 占 2:1 众数）→ skipped_device_mismatch，绝不激活 A 预设；报表仍按众数冻为 A + project_mixed
        mix_prev = preview_plan_dispatch_sync(generic_plan.id, [da1.id, da2.id, db1.id], db_session)
        assert mix_prev["project_log_profile"]["status"] == STATUS_SKIPPED_DEVICE_MISMATCH
        assert mix_prev["project_log_profile"]["resolution_source"] is None
        assert mix_prev["project_log_profile"]["project_id"] is None
        assert mix_prev["project_log_profile"]["mismatch_summary"] == {
            "unmapped_count": 0,
            "other_project_keys": ["u3-sk-a", "u3-sk-b"],
            "other_project_device_count": 3,
        }
        assert "aee_mode" not in mix_prev["lifecycle"]["init"][0]["params"]
        pr_mix = prepare_plan_run(
            generic_plan.id, [da1.id, da2.id, db1.id], "tester", db_session,
            confirmation_fingerprint=mix_prev["confirmation_fingerprint"],
        )
        assert pr_mix.project_id == proj_a.id
        assert pr_mix.run_context["project_inferred"] is True
        assert pr_mix.run_context["project_mixed"] == ["u3-sk-a", "u3-sk-b"]

        # 2) 部分未映射 → skipped_device_mismatch；报表按已映射设备冻为 A，无 project_mixed
        part_prev = preview_plan_dispatch_sync(generic_plan.id, [da1.id, du.id], db_session)
        assert part_prev["project_log_profile"]["status"] == STATUS_SKIPPED_DEVICE_MISMATCH
        assert part_prev["project_log_profile"]["mismatch_summary"] == {
            "unmapped_count": 1,
            "other_project_keys": ["u3-sk-a"],
            "other_project_device_count": 1,
        }
        pr_part = prepare_plan_run(generic_plan.id, [da1.id, du.id], "tester", db_session)
        assert pr_part.project_id == proj_a.id
        assert pr_part.run_context["project_inferred"] is True
        assert "project_mixed" not in pr_part.run_context

        # 3) 全未映射 → skipped_device_mismatch；PlanRun.project_id 为 None
        unmapped_prev = preview_plan_dispatch_sync(generic_plan.id, [du.id], db_session)
        assert unmapped_prev["project_log_profile"]["status"] == STATUS_SKIPPED_DEVICE_MISMATCH
        assert unmapped_prev["project_log_profile"]["mismatch_summary"] == {
            "unmapped_count": 1,
            "other_project_keys": [],
            "other_project_device_count": 0,
        }
        pr_unmapped = prepare_plan_run(generic_plan.id, [du.id], "tester", db_session)
        assert pr_unmapped.project_id is None
        assert "project_inferred" not in pr_unmapped.run_context

        # 4) 唯一派生 ARCHIVED / SEED → skipped_project_inactive (device_derived)
        for dev, expected_proj in ((d_arch, proj_arch), (d_seed, proj_seed)):
            p = preview_plan_dispatch_sync(generic_plan.id, [dev.id], db_session)
            assert p["project_log_profile"]["status"] == STATUS_SKIPPED_PROJECT_INACTIVE
            assert p["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
            assert p["project_log_profile"]["project_id"] == expected_proj.id

        # 5) 唯一派生空配置 → skipped_empty_profile (device_derived)
        empty_prev = preview_plan_dispatch_sync(generic_plan.id, [d_empty.id], db_session)
        assert empty_prev["project_log_profile"]["status"] == STATUS_SKIPPED_EMPTY_PROFILE
        assert empty_prev["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        assert empty_prev["project_log_profile"]["project_id"] == proj_empty.id

        # 6) 无 log_prepare → not_applicable 且单快照冻结 PlanRun.project_id
        noop_prev = preview_plan_dispatch_sync(noop_plan.id, [da1.id], db_session)
        assert noop_prev["project_log_profile"]["status"] == STATUS_NOT_APPLICABLE
        assert noop_prev["project_log_profile"]["resolution_source"] is None
        pr_noop = prepare_plan_run(noop_plan.id, [da1.id], "tester", db_session)
        assert pr_noop.project_id == proj_a.id
        assert pr_noop.run_context["project_inferred"] is True

    def test_product_rule_takes_precedence_over_model_rule_in_device_derived(self, db_session):
        proj_model = _make_project(
            db_session, "u3-pm-model", log_profile={"aee_mode": "1"}, version=1,
        )
        proj_prod = _make_project(
            db_session, "u3-pm-prod", log_profile={"aee_mode": "9"}, version=3,
        )
        _bind_rule(db_session, proj_model, "SHARED_MODEL", match_type="MODEL")
        _bind_rule(db_session, proj_prod, "SPECIAL_PRODUCT", match_type="PRODUCT")
        dev = _make_device(
            db_session, "h-pm", "SN-PM-1", model="SHARED_MODEL", product="SPECIAL_PRODUCT",
        )
        plan = _make_plan(db_session, "u3-pm-plan", project_id=None)
        db_session.commit()

        preview = preview_plan_dispatch_sync(plan.id, [dev.id], db_session)
        assert preview["project_log_profile"]["status"] == STATUS_APPLIED
        assert preview["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        assert preview["project_log_profile"]["project_id"] == proj_prod.id
        assert preview["lifecycle"]["init"][0]["params"]["aee_mode"] == "9"


class TestSingleReadSnapshotAndPgConcurrency:
    """单次 project_model 读快照 SQL 计数与隔离 PG 并发交错 / R1 选项 a 反例。"""

    def test_prepare_plan_run_queries_project_model_at_most_once(self, db_session, engine):
        proj_a = _make_project(
            db_session, "u3-sql-a", log_profile={"aee_mode": "3"}, version=1,
        )
        proj_b = _make_project(
            db_session, "u3-sql-b", log_profile={"aee_mode": "4"}, version=1,
        )
        _bind_rule(db_session, proj_a, "SQL_A")
        _bind_rule(db_session, proj_b, "SQL_B")
        da = _make_device(db_session, "h-sql", "SN-SQL-A", model="SQL_A")
        db_dev = _make_device(db_session, "h-sql", "SN-SQL-B", model="SQL_B")
        plan = _make_plan(db_session, "u3-sql-generic", project_id=None)
        noop_plan = _make_plan(
            db_session, "u3-sql-noop", project_id=None, with_log_prepare=False,
        )
        db_session.commit()

        def count_pm_queries(fn) -> int:
            hits: list[str] = []

            def listener(_conn, _cursor, statement, _params, _ctx, _executemany):
                if "project_model" in statement.lower():
                    hits.append(statement)

            event.listen(engine, "before_cursor_execute", listener)
            try:
                fn()
            finally:
                event.remove(engine, "before_cursor_execute", listener)
            return len(hits)

        # applied (device_derived): 精确 1 次
        assert count_pm_queries(
            lambda: prepare_plan_run(plan.id, [da.id], "tester", db_session)
        ) == 1
        # skipped_device_mismatch: 精确 1 次
        assert count_pm_queries(
            lambda: prepare_plan_run(plan.id, [da.id, db_dev.id], "tester", db_session)
        ) == 1
        # not_applicable: 精确 1 次
        assert count_pm_queries(
            lambda: prepare_plan_run(noop_plan.id, [da.id], "tester", db_session)
        ) == 1

    def test_pg_single_snapshot_no_split_on_concurrent_unbind_and_derived_for_share_lock(
        self, db_session, engine,
    ):
        """隔离 PG 并发交错（ADR-0067 §5 反例 8 / #4388 W1-U3）：
        1. 通用 Plan 派生项目 A 后在已持 Plan (FOR SHARE) 下获取 TestProject(A) (FOR SHARE)，
           阻塞并发 TestProject FOR UPDATE；
        2. 单次归属读快照后另一事务立即解绑 project_model 并提交 →
           PlanRun.project_id 与 plan_snapshot["project_log_profile"]["project_id"]
           保持一致等于 A.id（无 A/NULL 分裂）；
        3. 紧随其后的新预览立即看到 skipped_device_mismatch；
        4. QUEUED 后修改活表 log_profile 不影响已冻结快照重放。
        """
        bind = db_session.get_bind()
        assert bind is not None and bind.dialect.name == "postgresql"

        proj_a = _make_project(
            db_session,
            "u3-pg-a",
            log_profile={"aee_mode": "3", "mobilelog_size_mb": 2048},
            version=1,
        )
        _bind_rule(db_session, proj_a, "U3_PG_MODEL")
        dev = _make_device(db_session, "h-u3-pg", "SN-U3-PG-1", model="U3_PG_MODEL")
        plan = _make_plan(db_session, "u3-pg-generic", project_id=None)
        db_session.commit()

        preview = preview_plan_dispatch_sync(plan.id, [dev.id], db_session)
        assert preview["project_log_profile"]["status"] == STATUS_APPLIED
        assert preview["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        token = preview["confirmation_fingerprint"]
        db_session.commit()

        plan_id, proj_id, dev_id = plan.id, proj_a.id, dev.id
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        parked_evt = threading.Event()
        release_evt = threading.Event()
        errors: list[BaseException] = []
        result: dict = {}

        def parked(**kwargs):
            parked_evt.set()
            assert release_evt.wait(timeout=15), "主线程未释放快照落库"
            return _prepare_queued_plan_run(**kwargs)

        def worker():
            try:
                with patch(
                    "backend.services.plan_dispatcher_sync._prepare_queued_plan_run",
                    parked,
                ):
                    with Session() as sess:
                        pr = prepare_plan_run(
                            plan_id,
                            [dev_id],
                            "tester",
                            sess,
                            confirmation_fingerprint=token,
                        )
                        result["run_id"] = pr.id
                        result["run_project_id"] = pr.project_id
                        result["snapshot_profile"] = pr.plan_snapshot["project_log_profile"]
                        result["project_inferred"] = pr.run_context.get("project_inferred")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        assert parked_evt.wait(timeout=15), errors
        try:
            # 1) 派生 TestProject 行正被 FOR SHARE 锁定：并发 FOR UPDATE 必须超时阻塞
            with Session() as blocker:
                blocker.execute(text("SET LOCAL lock_timeout = '300ms'"))
                with pytest.raises(OperationalError):
                    blocker.execute(
                        text("SELECT id FROM test_project WHERE id = :pid FOR UPDATE"),
                        {"pid": proj_id},
                    )
            # 2) 单次归属读快照后另一事务立即解绑型号并提交（无跨表排他锁，不阻塞）
            with Session() as unbinder:
                unbinder.query(ProjectModel).filter_by(
                    project_id=proj_id, match_value="U3_PG_MODEL",
                ).delete()
                unbinder.commit()
        finally:
            release_evt.set()
            t.join(timeout=20)

        assert not t.is_alive()
        assert errors == [], errors
        # 核心不变量：预设冻结与 PlanRun.project_id 同源一致，无 A/NULL 分裂
        assert result["snapshot_profile"]["status"] == STATUS_APPLIED
        assert result["snapshot_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        assert result["snapshot_profile"]["project_id"] == proj_id
        assert result["run_project_id"] == proj_id
        assert result["project_inferred"] is True

        # 紧随其后的新预览立即看到 skipped_device_mismatch
        with Session() as after_sess:
            next_prev = preview_plan_dispatch_sync(plan_id, [dev_id], after_sess)
            assert next_prev["project_log_profile"]["status"] == STATUS_SKIPPED_DEVICE_MISMATCH

            # QUEUED 后修改活表 log_profile 不影响已冻结快照重放
            live_proj = after_sess.get(TestProject, proj_id)
            assert live_proj is not None
            live_proj.log_profile = {"aee_mode": "9", "mobilelog_size_mb": 8192}
            live_proj.log_profile_version = 2
            after_sess.commit()

            pr = after_sess.get(PlanRun, result["run_id"])
            assert pr is not None
            assert pr.project_id == proj_id
            lc = build_lifecycle_from_snapshot(pr.plan_snapshot)
            assert lc["init"][0]["params"]["aee_mode"] == "3"
            assert lc["init"][0]["params"]["mobilelog_size_mb"] == 2048

    def test_pg_derived_project_lock_rechecks_committed_profile_update(
        self, db_session, engine,
    ):
        """隔离 PG：派生项目在 FOR SHARE 锁前被并发 FOR UPDATE 改写并提交，
        路径 B 锁后 populate_existing 重验必须读到新值并拒绝旧指纹。"""
        bind = db_session.get_bind()
        assert bind is not None and bind.dialect.name == "postgresql"

        proj = _make_project(
            db_session, "u3-pg-race", log_profile={"aee_mode": "3"}, version=1,
        )
        _bind_rule(db_session, proj, "U3_RACE_M")
        dev = _make_device(db_session, "h-u3-race", "SN-U3-RACE-1", model="U3_RACE_M")
        plan = _make_plan(db_session, "u3-pg-race-plan", project_id=None)
        db_session.commit()

        preview = preview_plan_dispatch_sync(plan.id, [dev.id], db_session)
        stale_token = preview["confirmation_fingerprint"]
        db_session.commit()

        plan_id, proj_id, dev_id = plan.id, proj.id, dev.id
        Session = sessionmaker(bind=engine, expire_on_commit=False)

        with Session() as writer:
            # 模拟管理员先持 TestProject FOR UPDATE 更新 log_profile v1 -> v2
            locked_proj = writer.execute(
                text("SELECT id FROM test_project WHERE id = :pid FOR UPDATE"),
                {"pid": proj_id},
            ).one()
            assert locked_proj is not None

            entered = threading.Event()
            worker_exc: list[BaseException] = []

            def worker():
                try:
                    with Session() as sess:
                        entered.set()
                        prepare_plan_run(
                            plan_id,
                            [dev_id],
                            "tester",
                            sess,
                            confirmation_fingerprint=stale_token,
                        )
                except BaseException as exc:  # noqa: BLE001
                    worker_exc.append(exc)

            t = threading.Thread(target=worker)
            t.start()
            assert entered.wait(timeout=10)
            # 在 writer 提交前稍作让步，随后提交新配置 v2
            writer.execute(
                text(
                    "UPDATE test_project SET log_profile = :lp, log_profile_version = 2 "
                    "WHERE id = :pid"
                ),
                {"lp": '{"aee_mode": "4"}', "pid": proj_id},
            )
            writer.commit()
            t.join(timeout=15)

        assert not t.is_alive()
        assert len(worker_exc) == 1
        assert isinstance(worker_exc[0], PlanConfirmationChanged)

    def test_pg_r1_option_a_applied_not_overridden_by_other_project_serial_conflicts(
        self, db_session,
    ):
        """隔离 PG R1 Owner 选项 a 反例（ADR-0067 §5 反例 13 / #4388 W1-U3）：
        通用 Plan 传入 [d1(A), d2(B, serial_conflict), d3(B, serial_conflict)]（他项目冲突台数 2 > 1）：
        - 预设 applied(device_derived, A)；
        - PlanRun.project_id == A.id（与 plan_snapshot["project_log_profile"]["project_id"] 相等，不被 B 反超）；
        - run_context["project_inferred"] is True 且无误报 project_mixed；
        - dispatch_rejected_devices 与 excluded_serial_conflict_device_ids 保留 d2/d3；
        - 准入阶段为 d2/d3 物化 2 条拒绝态 FAILED job；
        - 项目 B 覆盖矩阵（按 PlanRun.project_id == B.id 查询）不纳管该 Run。
        """
        bind = db_session.get_bind()
        assert bind is not None and bind.dialect.name == "postgresql"

        proj_a = _make_project(
            db_session,
            "u3-r1-proj-a",
            log_profile={"aee_mode": "3", "mobilelog_size_mb": 2048},
            version=1,
        )
        proj_b = _make_project(
            db_session,
            "u3-r1-proj-b",
            log_profile={"aee_mode": "7", "mobilelog_size_mb": 8192},
            version=1,
        )
        _bind_rule(db_session, proj_a, "R1_MODEL_A")
        _bind_rule(db_session, proj_b, "R1_MODEL_B")

        d1 = _make_device(db_session, "h-r1-1", "REAL-R1-A001", model="R1_MODEL_A")
        d2 = _make_device(db_session, "h-r1-1", "0123456789ABCDEF", model="R1_MODEL_B")
        d3 = _make_device(db_session, "h-r1-2", "1234567890ABCDEF", model="R1_MODEL_B")
        plan = _make_plan(db_session, "u3-r1-generic-plan", project_id=None)
        db_session.commit()

        requested = [d1.id, d2.id, d3.id]
        expected_excluded = sorted([d2.id, d3.id])

        preview = preview_plan_dispatch_sync(plan.id, requested, db_session)
        assert preview["device_ids"] == requested
        plp = preview["project_log_profile"]
        assert plp["status"] == STATUS_APPLIED
        assert plp["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        assert plp["project_id"] == proj_a.id
        assert plp["project_key"] == "u3-r1-proj-a"
        assert plp["evaluated_device_ids"] == [d1.id]
        assert plp["excluded_serial_conflict_device_ids"] == expected_excluded

        pr = prepare_plan_run(
            plan.id,
            requested,
            "tester",
            db_session,
            confirmation_fingerprint=preview["confirmation_fingerprint"],
        )
        assert pr.project_id == proj_a.id
        assert pr.project_id == pr.plan_snapshot["project_log_profile"]["project_id"]
        assert pr.plan_snapshot["project_log_profile"]["status"] == STATUS_APPLIED
        assert pr.plan_snapshot["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        assert pr.plan_snapshot["project_log_profile"]["evaluated_device_ids"] == [d1.id]
        assert pr.plan_snapshot["project_log_profile"]["excluded_serial_conflict_device_ids"] == expected_excluded
        assert pr.run_context.get("project_inferred") is True
        assert "project_mixed" not in pr.run_context
        rejected_ids = sorted(int(e["id"]) for e in pr.run_context["dispatch_rejected_devices"])
        assert rejected_ids == expected_excluded

        # 准入物化 2 条拒绝态 FAILED job
        created = materialize_serial_rejected_jobs(db_session, pr)
        db_session.commit()
        assert created == 2
        failed_jobs = (
            db_session.query(JobInstance)
            .filter(
                JobInstance.plan_run_id == pr.id,
                JobInstance.device_id.in_(expected_excluded),
            )
            .all()
        )
        assert len(failed_jobs) == 2
        assert all(j.status == JobStatus.FAILED.value for j in failed_jobs)

        # 项目 B 覆盖矩阵不纳管该 Run，项目 A 覆盖矩阵纳管该 Run
        proj_b_runs = db_session.query(PlanRun.id).filter(PlanRun.project_id == proj_b.id).all()
        proj_a_runs = db_session.query(PlanRun.id).filter(PlanRun.project_id == proj_a.id).all()
        assert (pr.id,) not in proj_b_runs
        assert (pr.id,) in proj_a_runs


class TestProtocolV3AndAllDispatchEntrypoints:
    """ADR-0067 v1.1 D3.6 / D4.1 / D4.4：stp-l1-v3 指纹漂移与全派发入口独立解析。"""

    def test_v3_fingerprint_tracks_resolution_source_and_rejects_legacy_http_409(
        self, client, auth_headers, db_session,
    ):
        proj_a = _make_project(
            db_session, "u3-v3-a", log_profile={"aee_mode": "3"}, version=1,
        )
        proj_b = _make_project(
            db_session, "u3-v3-b", log_profile={"aee_mode": "4"}, version=1,
        )
        _bind_rule(db_session, proj_a, "V3_MA")
        _bind_rule(db_session, proj_b, "V3_MB")
        dev = _make_device(db_session, "h-v3", "SN-V3-1", model="V3_MA")
        plan = _make_plan(db_session, "u3-v3-plan", project_id=None)
        db_session.commit()

        # 旧 v1 / v2 指纹均返回 HTTP 409 PLAN_CONFIRMATION_CHANGED 且零落库
        before_runs = db_session.query(PlanRun).count()
        for legacy in ("stp-l1-v1:" + "1" * 64, "stp-l1-v2:" + "2" * 64):
            assert is_legacy_fingerprint_format(legacy)
            assert not fingerprint_format_ok(legacy)
            resp = client.post(
                f"/api/v1/plans/{plan.id}/run",
                headers=auth_headers,
                json={"device_ids": [dev.id], "confirmation_fingerprint": legacy},
            )
            assert resp.status_code == 409, resp.text
            assert resp.json()["detail"]["code"] == "PLAN_CONFIRMATION_CHANGED"
        assert db_session.query(PlanRun).count() == before_runs

        # canonical_confirmation_document 纳入 resolution_source 且拒 skipped_unbound_plan
        plan_obj, steps = load_plan_graph_for_confirmation(db_session, plan.id)
        meta = _fetch_script_metadata(db_session, steps)
        static_unbound = resolve_project_log_profile_static(db_session, steps, plan_project_id=None)
        assert static_unbound["status"] == STATUS_SKIPPED_UNBOUND_PLAN
        with pytest.raises(ValueError, match="skipped_unbound_plan"):
            canonical_confirmation_document(plan_obj, steps, meta, project_log_profile=static_unbound)

        fp_derived = confirmation_fingerprint(
            plan_obj,
            steps,
            meta,
            project_log_profile={
                "status": STATUS_APPLIED,
                "resolution_source": RESOLUTION_SOURCE_DEVICE_DERIVED,
                "project_id": proj_a.id,
                "project_key": proj_a.project_key,
                "log_profile_version": 1,
                "effective_profile": {"aee_mode": "3"},
            },
        )
        fp_bound = confirmation_fingerprint(
            plan_obj,
            steps,
            meta,
            project_log_profile={
                "status": STATUS_APPLIED,
                "resolution_source": RESOLUTION_SOURCE_PLAN_BOUND,
                "project_id": proj_a.id,
                "project_key": proj_a.project_key,
                "log_profile_version": 1,
                "effective_profile": {"aee_mode": "3"},
            },
        )
        assert fp_derived.startswith("stp-l1-v3:")
        assert fp_derived != fp_bound

        # HTTP preview 通用 Plan → device_derived v3 指纹 → 型号重映射到 B 后旧指纹返回 409
        prev_resp = client.post(
            f"/api/v1/plans/{plan.id}/run/preview",
            headers=auth_headers,
            json={"device_ids": [dev.id]},
        )
        assert prev_resp.status_code == 200, prev_resp.text
        pdata = prev_resp.json()["data"]
        assert pdata["project_log_profile"]["status"] == STATUS_APPLIED
        assert pdata["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        v3_token = pdata["confirmation_fingerprint"]
        assert v3_token.startswith("stp-l1-v3:")

        dev.model = "V3_MB"
        db_session.commit()
        drift_resp = client.post(
            f"/api/v1/plans/{plan.id}/run",
            headers=auth_headers,
            json={"device_ids": [dev.id], "confirmation_fingerprint": v3_token},
        )
        assert drift_resp.status_code == 409, drift_resp.text
        assert drift_resp.json()["detail"]["code"] == "PLAN_CONFIRMATION_CHANGED"

    def test_legacy_v1_and_v2_return_409_even_after_selected_wifi_pool_disabled(
        self, client, auth_headers, db_session,
    ):
        """PR #4423 第 1 轮复核阻断项回归（ADR-0067 D4.4 / §5 反例 14）：
        使用有效 WiFi 池预览（200）后停用该池，再以相同设备与池 ID 提交合法格式的
        stp-l1-v1: 或 stp-l1-v2: 令牌，必须仍返回 409 PLAN_CONFIRMATION_CHANGED（零落库）
        以触发前端清空旧预览；而携带有效 v3 令牌或不带令牌时仍返回 400 拒绝停用池。
        """
        proj = _make_project(
            db_session, "u3-pool-a", log_profile={"aee_mode": "3"}, version=1,
        )
        _bind_rule(db_session, proj, "POOL_MA")
        dev = _make_device(db_session, "h-pool", "SN-POOL-1", model="POOL_MA")
        plan = _make_plan(db_session, "u3-pool-plan", project_id=None)
        wifi_script = (
            db_session.query(Script)
            .filter_by(name="connect_wifi", version="1.0.0")
            .one_or_none()
        )
        if wifi_script is None:
            wifi_script = Script(
                name="connect_wifi",
                display_name="connect_wifi",
                category="device",
                script_type="python",
                version="1.0.0",
                nfs_path="/opt/stability-test-agent/agent/scripts/connect_wifi/v1.0.0/connect_wifi.py",
                content_sha256="11223344" * 8,
                param_schema={},
                default_params={},
                is_active=True,
            )
            db_session.add(wifi_script)
            db_session.flush()
        db_session.add(
            PlanStep(
                plan_id=plan.id,
                step_key="connect_wifi",
                script_name="connect_wifi",
                script_version="1.0.0",
                stage="init",
                sort_order=1,
                params={},
                enabled=True,
            )
        )
        pool = ResourcePool(
            name="u3-wifi-pool",
            resource_type="wifi",
            config={"ssid": "LabWiFi", "password": "secret", "egress": "direct"},
            max_concurrent_devices=10,
            is_active=True,
        )
        db_session.add(pool)
        db_session.commit()

        # 1) 有效 WiFi 池预览成功（200）并拿到 v3 指纹
        prev = client.post(
            f"/api/v1/plans/{plan.id}/run/preview",
            headers=auth_headers,
            json={"device_ids": [dev.id], "wifi_pool_id": pool.id},
        )
        assert prev.status_code == 200, prev.text
        v3_token = prev.json()["data"]["confirmation_fingerprint"]
        assert v3_token.startswith("stp-l1-v3:")

        # 2) 停用同一资源池
        pool.is_active = False
        db_session.commit()

        before_runs = db_session.query(PlanRun).count()
        # 3) 提交格式合法的旧 v1 / v2（覆盖 wifi_pool_id 与 network_pool_id）必须返回 409 而非 400
        for legacy in ("stp-l1-v1:" + "a" * 64, "stp-l1-v2:" + "b" * 64):
            for key in ("wifi_pool_id", "network_pool_id"):
                resp = client.post(
                    f"/api/v1/plans/{plan.id}/run",
                    headers=auth_headers,
                    json={
                        "device_ids": [dev.id],
                        key: pool.id,
                        "confirmation_fingerprint": legacy,
                    },
                )
                assert resp.status_code == 409, resp.text
                assert resp.json()["detail"] == {
                    "code": "PLAN_CONFIRMATION_CHANGED",
                    "message": "计划配置已变化，请重新预览并确认",
                }
        assert db_session.query(PlanRun).count() == before_runs

        # 4) 原有停用池守卫不受破坏：携带 v3 令牌或不带令牌均返回 400
        for token in (v3_token, None):
            payload: dict = {"device_ids": [dev.id], "wifi_pool_id": pool.id}
            if token is not None:
                payload["confirmation_fingerprint"] = token
            resp_disabled = client.post(
                f"/api/v1/plans/{plan.id}/run",
                headers=auth_headers,
                json=payload,
            )
            assert resp_disabled.status_code == 400, resp_disabled.text
        assert db_session.query(PlanRun).count() == before_runs

    def test_all_entrypoints_schedule_chain_ai_and_b15_child_resolve_independently(
        self, db_session,
    ):
        proj_a = _make_project(
            db_session, "u3-ent-a", log_profile={"aee_mode": "3"}, version=1,
        )
        proj_b = _make_project(
            db_session, "u3-ent-b", log_profile={"aee_mode": "8"}, version=2,
        )
        _bind_rule(db_session, proj_a, "ENT_MA")
        _bind_rule(db_session, proj_b, "ENT_MB")

        da = _make_device(db_session, "h-ent", "SN-ENT-A", model="ENT_MA")
        db_dev = _make_device(db_session, "h-ent", "SN-ENT-B", model="ENT_MB")
        generic_plan = _make_plan(db_session, "u3-ent-generic", project_id=None)
        db_session.commit()

        # 1) 定时调度（SCHEDULE）
        pr_sched = dispatch_plan_sync(
            generic_plan.id, [da.id], "cron", db_session, run_type="SCHEDULE",
        )
        assert pr_sched.project_id == proj_a.id
        assert pr_sched.plan_snapshot["project_log_profile"]["status"] == STATUS_APPLIED
        assert pr_sched.plan_snapshot["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED

        # 2) 链式派发（CHAIN，涵盖 next_plan_id / on_fail_plan_id 共享路径）
        pr_chain = prepare_plan_run(
            generic_plan.id, [db_dev.id], "chain", db_session, run_type="CHAIN",
        )
        assert pr_chain.project_id == proj_b.id
        assert pr_chain.plan_snapshot["project_log_profile"]["status"] == STATUS_APPLIED
        assert pr_chain.plan_snapshot["project_log_profile"]["project_key"] == "u3-ent-b"

        # 3) AI 助手派发
        ai_run_id, _summary = execute_dispatch_plan_run(
            db_session,
            {"plan_id": generic_plan.id, "device_ids": [da.id]},
            triggered_by="ai-tester",
        )
        pr_ai = db_session.get(PlanRun, ai_run_id)
        assert pr_ai is not None
        assert pr_ai.project_id == proj_a.id
        assert pr_ai.plan_snapshot["project_log_profile"]["status"] == STATUS_APPLIED
        assert pr_ai.plan_snapshot["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED

        # 4) B15 子计划派生（catchup / append）：父 Run 跑项目 A，子 Run 分别跑项目 B 与混选 A+B，
        # 绝不继承父 Run 的 project_log_profile 或 project_id
        child_catchup = create_child_plan_run(
            db_session,
            parent_id=pr_sched.id,
            chain_role="catchup",
            device_ids=[db_dev.id],
            timeout_seconds=3600,
            triggered_by="tester",
        )
        assert child_catchup.project_id == proj_b.id
        assert child_catchup.plan_snapshot["project_log_profile"]["status"] == STATUS_APPLIED
        assert child_catchup.plan_snapshot["project_log_profile"]["resolution_source"] == RESOLUTION_SOURCE_DEVICE_DERIVED
        assert child_catchup.plan_snapshot["project_log_profile"]["project_id"] == proj_b.id

        child_append_mixed = create_child_plan_run(
            db_session,
            parent_id=pr_sched.id,
            chain_role="append",
            device_ids=[da.id, db_dev.id],
            timeout_seconds=3600,
            triggered_by="tester",
        )
        assert child_append_mixed.plan_snapshot["project_log_profile"]["status"] == STATUS_SKIPPED_DEVICE_MISMATCH
        assert child_append_mixed.plan_snapshot["project_log_profile"]["effective_profile"] == {}
        assert child_append_mixed.run_context["project_mixed"] == ["u3-ent-a", "u3-ent-b"]
