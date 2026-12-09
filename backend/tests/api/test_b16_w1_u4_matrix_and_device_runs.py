"""B16 W1-U4：项目 Build × 专项覆盖矩阵与单设备近期历史 API 隔离 PG 测试。

覆盖：
- ``GET /api/v1/projects/{project_key}/matrix``：
  1. 鉴权（401）与未知项目（404）；
  2. 空项目返回规范 8 专项列（按 ``SPECIALTY_REGISTRY`` 顺序）；
  3. 按冻结 ``PlanRun.project_id`` 聚合，自动包含通用方案（``Plan.project_id IS NULL``），
     严格排除他项目根树与未归属 Run；
  4. 按根任务树（``effective_root_id``）聚合父 + ``catchup``/``append`` 子 Run；
  5. 混 Build（``__mixed__``）与未上报 Build（``__unknown__``）显式分桶，及 ``limit_builds`` 截断；
  6. O(1) 常量 SQL 查询数（零 N+1）。
- ``GET /api/v1/devices/{device_id}/runs``：
  1. 鉴权（401）、未知设备（404 DEVICE_NOT_FOUND）与 ``limit`` 边界校验（422）；
  2. 默认返回近 5 条按 ``started_at DESC, id DESC`` 排序，保留冻结上下文、根树指针与单机 build；
  3. 不重复实现 ``jobs/active-by-device`` 实时占用字段；
  4. O(1) 常量 SQL 查询数（零 N+1）且经 PostgreSQL ``EXPLAIN`` 证实命中 ``idx_prtd_device`` 索引。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import event, select, text

from backend.agent.contracts.specialty_registry import SPECIALTY_REGISTRY
from backend.models.host import Device
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.project import Specialty, TestProject
from backend.services.device_run_history import (
    _device_recent_runs_stmt,
    build_device_recent_runs,
)
from backend.services.plan_dispatcher_sync import materialize_serial_rejected_jobs
from backend.services.project_matrix import (
    MIXED_BUILD_KEY,
    UNKNOWN_BUILD_KEY,
    UNASSIGNED_SPECIALTY_KEY,
    build_project_coverage_matrix,
)


@contextmanager
def _count_sql_queries(db_session):
    engine = db_session.get_bind()
    statements: list[str] = []

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _before_cursor_execute)


def _ensure_specialty(db, key: str, display_name: str, sort_order: int) -> Specialty:
    spec = db.execute(select(Specialty).where(Specialty.key == key)).scalar_one_or_none()
    if spec is not None:
        return spec
    spec = Specialty(key=key, display_name=display_name, sort_order=sort_order)
    db.add(spec)
    db.flush()
    return spec


def _attach_target_device(
    db,
    *,
    plan_run: PlanRun,
    device: Device,
    host_id: str,
    job_status: str | None = "COMPLETED",
    job_started_at: datetime | None = None,
    job_ended_at: datetime | None = None,
) -> JobInstance | None:
    prh = db.execute(
        select(PlanRunHost).where(
            PlanRunHost.plan_run_id == plan_run.id,
            PlanRunHost.host_id == host_id,
        )
    ).scalar_one_or_none()
    if prh is None:
        prh = PlanRunHost(
            plan_run_id=plan_run.id,
            host_id=host_id,
            device_count=1,
            status="ADMITTED",
        )
        db.add(prh)
        db.flush()
    else:
        prh.device_count += 1
        db.flush()

    db.add(
        PlanRunTargetDevice(
            plan_run_id=plan_run.id,
            plan_run_host_id=prh.id,
            device_id=device.id,
            host_id_snapshot=host_id,
            sort_order=0,
        )
    )
    job = None
    if job_status is not None:
        job = JobInstance(
            plan_run_id=plan_run.id,
            plan_id=plan_run.plan_id,
            device_id=device.id,
            host_id=host_id,
            status=job_status,
            pipeline_def={"lifecycle": {}},
            started_at=job_started_at or plan_run.started_at,
            ended_at=job_ended_at,
        )
        db.add(job)
    db.flush()
    return job


# ---------------------------------------------------------------------------
# Pillar 2: GET /api/v1/projects/{project_key}/matrix
# ---------------------------------------------------------------------------


def test_project_matrix_auth_and_404(client, auth_headers):
    assert client.get("/api/v1/projects/any-proj/matrix").status_code == 401
    resp = client.get("/api/v1/projects/non-existent-proj/matrix", headers=auth_headers)
    assert resp.status_code == 404


def test_project_matrix_empty_project_returns_canonical_specialty_columns(
    client, db_session, auth_headers
):
    proj = TestProject(project_key="mx-empty", display_name="Empty Matrix", source="USER")
    db_session.add(proj)
    db_session.commit()

    resp = client.get("/api/v1/projects/mx-empty/matrix", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["project_key"] == "mx-empty"
    assert data["display_name"] == "Empty Matrix"
    expected_keys = [
        s.key
        for s in sorted(SPECIALTY_REGISTRY.values(), key=lambda item: (item.sort_order, item.key))
    ]
    assert [c["key"] for c in data["specialties"]] == expected_keys
    assert data["rows"] == []
    assert data["total_build_rows"] == 0
    assert data["total_root_trees"] == 0
    assert data["truncated"] is False


def test_project_matrix_includes_generic_plans_and_aggregates_root_trees(
    client, db_session, sample_host, auth_headers
):
    proj_a = TestProject(project_key="mx-proj-a", display_name="Matrix A", source="USER")
    proj_b = TestProject(project_key="mx-proj-b", display_name="Matrix B", source="USER")
    monkey = _ensure_specialty(db_session, "monkey", "Monkey", 10)
    mtbf = _ensure_specialty(db_session, "mtbf", "MTBF", 20)
    db_session.add_all([proj_a, proj_b])
    db_session.flush()

    d1 = Device(serial="MXDEV1", host_id=sample_host.id)
    d2 = Device(serial="MXDEV2", host_id=sample_host.id)
    d3 = Device(serial="MXDEV3", host_id=sample_host.id)
    db_session.add_all([d1, d2, d3])

    generic_monkey = Plan(
        name="Generic Monkey Plan",
        project_id=None,
        specialty_id=monkey.id,
        created_by="pytest",
    )
    proj_a_mtbf = Plan(
        name="Proj A MTBF Plan",
        project_id=proj_a.id,
        specialty_id=mtbf.id,
        created_by="pytest",
    )
    proj_b_monkey = Plan(
        name="Proj B Monkey Plan",
        project_id=proj_b.id,
        specialty_id=monkey.id,
        created_by="pytest",
    )
    unassigned_plan = Plan(
        name="Unassigned Spec Plan",
        project_id=proj_a.id,
        specialty_id=None,
        created_by="pytest",
    )
    db_session.add_all([generic_monkey, proj_a_mtbf, proj_b_monkey, unassigned_plan])
    db_session.flush()

    t0 = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)

    # 1) 通用方案冻结归属到 proj_a + 1 个 catchup 子 Run → 合并为 1 棵根树，设备数去重=2
    root_generic = PlanRun(
        plan_id=generic_monkey.id,
        project_id=proj_a.id,
        status="PARTIAL_SUCCESS",
        plan_snapshot={"plan": {"id": generic_monkey.id, "specialty_key": "monkey"}},
        run_context={"device_builds": {str(d1.id): "B-200"}},
        build_version="B-200",
        run_type="MANUAL",
        chain_role="root",
        started_at=t0,
        ended_at=t0 + timedelta(hours=2),
    )
    db_session.add(root_generic)
    db_session.flush()
    _attach_target_device(db_session, plan_run=root_generic, device=d1, host_id=sample_host.id)

    child_catchup = PlanRun(
        plan_id=generic_monkey.id,
        project_id=proj_a.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": generic_monkey.id, "specialty_key": "monkey"}},
        run_context={"device_builds": {str(d2.id): "B-200"}},
        build_version="B-200",
        run_type="MANUAL",
        parent_plan_run_id=root_generic.id,
        root_plan_run_id=root_generic.id,
        chain_role="catchup",
        chain_index=1,
        started_at=t0 + timedelta(hours=3),
        ended_at=t0 + timedelta(hours=4),
    )
    db_session.add(child_catchup)
    db_session.flush()
    _attach_target_device(db_session, plan_run=child_catchup, device=d2, host_id=sample_host.id)

    # 2) proj_a 的 MTBF 在同 Build 上跑过 2 棵根树：旧 FAILED + 新 RUNNING → 单元格展示最新 RUNNING
    old_mtbf = PlanRun(
        plan_id=proj_a_mtbf.id,
        project_id=proj_a.id,
        status="FAILED",
        plan_snapshot={"plan": {"id": proj_a_mtbf.id, "specialty_key": "mtbf"}},
        run_context={"device_builds": {str(d1.id): "B-200"}},
        build_version="B-200",
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=1),
        ended_at=t0 + timedelta(hours=2),
    )
    new_mtbf = PlanRun(
        plan_id=proj_a_mtbf.id,
        project_id=proj_a.id,
        status="RUNNING",
        plan_snapshot={"plan": {"id": proj_a_mtbf.id, "specialty_key": "mtbf"}},
        run_context={"device_builds": {str(d1.id): "B-200", str(d3.id): "B-200"}},
        build_version="B-200",
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=5),
        ended_at=None,
    )
    db_session.add_all([old_mtbf, new_mtbf])
    db_session.flush()
    _attach_target_device(db_session, plan_run=new_mtbf, device=d1, host_id=sample_host.id, job_status="RUNNING")
    _attach_target_device(db_session, plan_run=new_mtbf, device=d3, host_id=sample_host.id, job_status="RUNNING")

    # 3) 显式冻结 specialty_key=None 的 Run → 追加 unassigned 列
    unassigned_run = PlanRun(
        plan_id=unassigned_plan.id,
        project_id=proj_a.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": unassigned_plan.id, "specialty_key": None}},
        run_context={"device_builds": {str(d1.id): "B-200"}},
        build_version="B-200",
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=6),
        ended_at=t0 + timedelta(hours=7),
    )
    db_session.add(unassigned_run)

    # 4) 他项目（proj_b）根树及其意外挂靠 proj_a 的子节点 + 未归属 Run → 均不得污染 proj_a 矩阵
    proj_b_root = PlanRun(
        plan_id=proj_b_monkey.id,
        project_id=proj_b.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": proj_b_monkey.id, "specialty_key": "monkey"}},
        run_context={},
        build_version="B-OTHER",
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=8),
    )
    unmapped_run = PlanRun(
        plan_id=generic_monkey.id,
        project_id=None,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": generic_monkey.id, "specialty_key": "monkey"}},
        run_context={},
        build_version="B-UNMAPPED",
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=9),
    )
    db_session.add_all([proj_b_root, unmapped_run])
    db_session.flush()
    cross_child = PlanRun(
        plan_id=proj_b_monkey.id,
        project_id=proj_a.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": proj_b_monkey.id, "specialty_key": "monkey"}},
        run_context={},
        build_version="B-OTHER",
        run_type="MANUAL",
        parent_plan_run_id=proj_b_root.id,
        root_plan_run_id=proj_b_root.id,
        chain_role="catchup",
        chain_index=1,
        started_at=t0 + timedelta(hours=8, minutes=30),
    )
    unmapped_child_for_a = PlanRun(
        plan_id=generic_monkey.id,
        project_id=proj_a.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": generic_monkey.id, "specialty_key": "monkey"}},
        run_context={},
        build_version="B-UNMAPPED",
        run_type="MANUAL",
        parent_plan_run_id=unmapped_run.id,
        root_plan_run_id=unmapped_run.id,
        chain_role="catchup",
        chain_index=1,
        started_at=t0 + timedelta(hours=9, minutes=30),
    )
    db_session.add_all([cross_child, unmapped_child_for_a])
    db_session.commit()

    resp = client.get("/api/v1/projects/mx-proj-a/matrix", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()["data"]

    assert data["total_build_rows"] == 1
    assert data["total_root_trees"] == 4
    assert data["truncated"] is False
    col_keys = [c["key"] for c in data["specialties"]]
    assert col_keys[-1] == UNASSIGNED_SPECIALTY_KEY
    assert len(data["rows"]) == 1

    row = data["rows"][0]
    assert row["build_key"] == "B-200"
    assert row["bucket_kind"] == "single"
    assert row["run_tree_count"] == 4
    cells_by_spec = {cell["specialty_key"]: cell for cell in row["cells"]}
    assert set(cells_by_spec) == {"monkey", "mtbf", UNASSIGNED_SPECIALTY_KEY}

    monkey_cell = cells_by_spec["monkey"]
    assert monkey_cell["latest_root_run_id"] == root_generic.id
    assert monkey_cell["is_generic_plan"] is True
    assert monkey_cell["run_tree_count"] == 1
    assert monkey_cell["latest_tree_node_count"] == 2
    assert monkey_cell["latest_tree_device_count"] == 2
    assert monkey_cell["status"] == "PARTIAL_SUCCESS"

    mtbf_cell = cells_by_spec["mtbf"]
    assert mtbf_cell["latest_root_run_id"] == new_mtbf.id
    assert mtbf_cell["is_generic_plan"] is False
    assert mtbf_cell["run_tree_count"] == 2
    assert mtbf_cell["latest_tree_device_count"] == 2
    assert mtbf_cell["status"] == "RUNNING"
    assert mtbf_cell["latest_ended_at"] is None


def test_project_matrix_explicit_mixed_and_unknown_build_buckets_and_truncation(
    client, db_session, auth_headers
):
    proj = TestProject(project_key="mx-buckets", display_name="Buckets", source="USER")
    db_session.add(proj)
    db_session.flush()
    plan = Plan(name="Bucket Plan", project_id=proj.id, created_by="pytest")
    db_session.add(plan)
    db_session.flush()

    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
    # 1) 单 Build 行
    single_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "monkey"}},
        run_context={"device_builds": {"1": "B-SINGLE"}},
        build_version="B-SINGLE",
        run_type="MANUAL",
        started_at=t0,
        ended_at=t0 + timedelta(hours=1),
    )
    # 2) 单 Run 内混 Build（device_builds 有 B-1 与 B-2，build_version=None）
    mixed_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "monkey"}},
        run_context={"device_builds": {"1": "B-1", "2": "B-2"}},
        build_version=None,
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=2),
        ended_at=t0 + timedelta(hours=3),
    )
    # 3) 跨父子根树混 Build（root=B-3, child=B-4）
    mixed_tree_root = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="PARTIAL_SUCCESS",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "mtbf"}},
        run_context={"device_builds": {"1": "B-3"}},
        build_version="B-3",
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=4),
        ended_at=t0 + timedelta(hours=5),
    )
    # 4) 未上报 Build 桶
    unknown_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="FAILED",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "sleep"}},
        run_context={},
        build_version=None,
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=6),
        ended_at=t0 + timedelta(hours=7),
    )
    db_session.add_all([single_run, mixed_run, mixed_tree_root, unknown_run])
    db_session.flush()
    mixed_tree_child = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "mtbf"}},
        run_context={"device_builds": {"2": "B-4"}},
        build_version="B-4",
        run_type="MANUAL",
        parent_plan_run_id=mixed_tree_root.id,
        root_plan_run_id=mixed_tree_root.id,
        chain_role="catchup",
        chain_index=1,
        started_at=t0 + timedelta(hours=4, minutes=30),
        ended_at=t0 + timedelta(hours=5, minutes=30),
    )
    db_session.add(mixed_tree_child)
    db_session.commit()

    resp = client.get("/api/v1/projects/mx-buckets/matrix", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total_build_rows"] == 3
    assert data["total_root_trees"] == 4
    assert data["truncated"] is False

    rows_by_key = {r["build_key"]: r for r in data["rows"]}
    assert set(rows_by_key) == {"B-SINGLE", MIXED_BUILD_KEY, UNKNOWN_BUILD_KEY}

    mixed_row = rows_by_key[MIXED_BUILD_KEY]
    assert mixed_row["bucket_kind"] == "mixed"
    assert mixed_row["display_label"] == "混合 Build"
    assert mixed_row["build_versions"] == ["B-1", "B-2", "B-3", "B-4"]
    mixed_cells = {c["specialty_key"]: c for c in mixed_row["cells"]}
    assert mixed_cells["monkey"]["build_versions"] == ["B-1", "B-2"]
    assert mixed_cells["mtbf"]["build_versions"] == ["B-3", "B-4"]
    assert mixed_cells["mtbf"]["latest_tree_node_count"] == 2

    unknown_row = rows_by_key[UNKNOWN_BUILD_KEY]
    assert unknown_row["bucket_kind"] == "unknown"
    assert unknown_row["display_label"] == "未上报 Build"
    assert unknown_row["build_versions"] == []

    # limit_builds 截断校验
    resp_cap = client.get("/api/v1/projects/mx-buckets/matrix?limit_builds=2", headers=auth_headers)
    assert resp_cap.status_code == 200
    capped = resp_cap.json()["data"]
    assert capped["total_build_rows"] == 3
    assert capped["truncated"] is True
    assert len(capped["rows"]) == 2
    assert [r["build_key"] for r in capped["rows"]] == [UNKNOWN_BUILD_KEY, MIXED_BUILD_KEY]


def test_project_matrix_query_count_is_o1_no_n_plus_1(db_session, sample_host):
    proj = TestProject(project_key="mx-o1", display_name="Matrix O1", source="USER")
    db_session.add(proj)
    dev = Device(serial="MXO1DEV", host_id=sample_host.id)
    plan = Plan(name="Matrix O1 Plan", project_id=proj.id, created_by="pytest")
    db_session.add_all([dev, plan])
    db_session.flush()

    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    def _add_trees(start_idx: int, count: int) -> None:
        for i in range(start_idx, start_idx + count):
            root = PlanRun(
                plan_id=plan.id,
                project_id=proj.id,
                status="SUCCESS",
                plan_snapshot={"plan": {"id": plan.id, "specialty_key": "monkey"}},
                run_context={"device_builds": {str(dev.id): f"B-{i}"}},
                build_version=f"B-{i}",
                run_type="MANUAL",
                started_at=t0 + timedelta(minutes=i),
                ended_at=t0 + timedelta(minutes=i + 1),
            )
            db_session.add(root)
            db_session.flush()
            _attach_target_device(db_session, plan_run=root, device=dev, host_id=sample_host.id)
        db_session.flush()

    _add_trees(0, 2)
    with _count_sql_queries(db_session) as q_small:
        res_small = build_project_coverage_matrix(db_session, "mx-o1")
    assert res_small.total_root_trees == 2

    _add_trees(2, 10)
    with _count_sql_queries(db_session) as q_large:
        res_large = build_project_coverage_matrix(db_session, "mx-o1")
    assert res_large.total_root_trees == 12
    # 查询条数与根树数量无关（严格零 N+1）
    assert len(q_small) == len(q_large)
    assert len(q_large) <= 8


# ---------------------------------------------------------------------------
# Pillar 3: GET /api/v1/devices/{device_id}/runs
# ---------------------------------------------------------------------------


def test_device_runs_auth_404_and_limit_validation(client, sample_device, auth_headers):
    assert client.get(f"/api/v1/devices/{sample_device.id}/runs").status_code == 401

    resp_404 = client.get("/api/v1/devices/99999999/runs", headers=auth_headers)
    assert resp_404.status_code == 404
    assert resp_404.json()["detail"]["code"] == "DEVICE_NOT_FOUND"

    resp_overflow = client.get("/api/v1/devices/9999999999999/runs", headers=auth_headers)
    assert resp_overflow.status_code == 404
    assert resp_overflow.json()["detail"]["code"] == "DEVICE_NOT_FOUND"

    assert client.get(
        f"/api/v1/devices/{sample_device.id}/runs?limit=0", headers=auth_headers
    ).status_code == 422
    assert client.get(
        f"/api/v1/devices/{sample_device.id}/runs?limit=51", headers=auth_headers
    ).status_code == 422


def test_device_runs_recent_history_ordering_frozen_context_and_no_occupancy_duplication(
    client, db_session, sample_host, auth_headers
):
    proj = TestProject(project_key="dr-proj", display_name="DR Proj", source="USER")
    monkey = _ensure_specialty(db_session, "monkey", "Monkey", 10)
    db_session.add(proj)
    db_session.flush()

    target_dev = Device(serial="DR-TARGET", host_id=sample_host.id, build_display_id="LIVE-IGNORE")
    other_dev = Device(serial="DR-OTHER", host_id=sample_host.id)
    db_session.add_all([target_dev, other_dev])

    generic_plan = Plan(
        name="DR Generic Monkey",
        project_id=None,
        specialty_id=monkey.id,
        created_by="pytest",
    )
    proj_plan = Plan(
        name="DR Proj Plan",
        project_id=proj.id,
        specialty_id=monkey.id,
        created_by="pytest",
    )
    db_session.add_all([generic_plan, proj_plan])
    db_session.flush()

    t0 = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)
    created_run_ids: list[int] = []

    # 建 5 个基础历史 Run + 1 个混 Build 含单机冻结 build 的子 catchup Run + 1 个未建 Job 的 QUEUED Run（共 7 个）
    for i in range(5):
        r = PlanRun(
            plan_id=proj_plan.id,
            project_id=proj.id,
            status="SUCCESS",
            plan_snapshot={"plan": {"id": proj_plan.id, "specialty_key": "monkey"}},
            run_context={"device_builds": {str(target_dev.id): f"B-HIST-{i}"}},
            build_version=f"B-HIST-{i}",
            run_type="MANUAL",
            started_at=t0 + timedelta(minutes=i),
            ended_at=t0 + timedelta(minutes=i, seconds=30),
        )
        db_session.add(r)
        db_session.flush()
        _attach_target_device(db_session, plan_run=r, device=target_dev, host_id=sample_host.id)
        created_run_ids.append(r.id)

    # 第 6 个：catchup 子 Run，通用方案 + 混 Build（target_dev=B-MIX-T, other_dev=B-MIX-O）
    catchup_run = PlanRun(
        plan_id=generic_plan.id,
        project_id=proj.id,
        status="PARTIAL_SUCCESS",
        plan_snapshot={"plan": {"id": generic_plan.id, "specialty_key": "power-cycle"}},
        run_context={"device_builds": {str(target_dev.id): "B-MIX-T", str(other_dev.id): "B-MIX-O"}},
        build_version=None,
        run_type="MANUAL",
        parent_plan_run_id=created_run_ids[0],
        root_plan_run_id=created_run_ids[0],
        chain_role="catchup",
        chain_index=1,
        started_at=t0 + timedelta(minutes=10),
        ended_at=t0 + timedelta(minutes=11),
    )
    db_session.add(catchup_run)
    db_session.flush()
    catchup_job = _attach_target_device(
        db_session,
        plan_run=catchup_run,
        device=target_dev,
        host_id=sample_host.id,
        job_status="FAILED",
        job_ended_at=t0 + timedelta(minutes=11),
    )
    created_run_ids.append(catchup_run.id)

    # 第 7 个（最新）：显式冻结 specialty_key=None 且处于 QUEUED（尚无 JobInstance）
    queued_run = PlanRun(
        plan_id=proj_plan.id,
        project_id=None,
        status="QUEUED",
        plan_snapshot={"plan": {"id": proj_plan.id, "specialty_key": None}},
        run_context={"device_builds": {str(target_dev.id): "B-QUEUED"}},
        build_version="B-QUEUED",
        run_type="SCHEDULE",
        started_at=t0 + timedelta(minutes=20),
    )
    db_session.add(queued_run)
    db_session.flush()
    _attach_target_device(
        db_session,
        plan_run=queued_run,
        device=target_dev,
        host_id=sample_host.id,
        job_status=None,
    )
    created_run_ids.append(queued_run.id)

    # 他设备 Run 不得混入 target_dev 历史
    other_run = PlanRun(
        plan_id=proj_plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": proj_plan.id, "specialty_key": "monkey"}},
        run_context={},
        build_version="B-OTHER",
        run_type="MANUAL",
        started_at=t0 + timedelta(minutes=30),
    )
    db_session.add(other_run)
    db_session.flush()
    _attach_target_device(db_session, plan_run=other_run, device=other_dev, host_id=sample_host.id)
    db_session.commit()

    # 默认 limit=5：仅返回最新 5 条，倒序排列
    resp_default = client.get(f"/api/v1/devices/{target_dev.id}/runs", headers=auth_headers)
    assert resp_default.status_code == 200
    payload = resp_default.json()["data"]
    assert payload["device_id"] == target_dev.id
    assert payload["serial"] == "DR-TARGET"
    assert [r["plan_run_id"] for r in payload["runs"]] == list(reversed(created_run_ids))[:5]

    # 验证第 1 条（最新 QUEUED，显式冻结 specialty_key=None，无 Job，不重复实现实时占用字段）
    latest = payload["runs"][0]
    assert latest["plan_run_id"] == queued_run.id
    assert latest["root_plan_run_id"] == queued_run.id
    assert latest["project_key"] is None
    assert latest["specialty_key"] is None
    assert latest["build_version"] == "B-QUEUED"
    assert latest["run_status"] == "QUEUED"
    assert latest["run_type"] == "SCHEDULE"
    assert latest["job_id"] is None
    assert latest["job_status"] is None
    for forbidden_occupancy_key in ("active_job", "active_lease_type", "current_patrol_step"):
        assert forbidden_occupancy_key not in latest

    # 验证第 2 条（catchup 子 Run，通用方案 + 混 Build 精确取到本机冻结 B-MIX-T + root 指针）
    second = payload["runs"][1]
    assert second["plan_run_id"] == catchup_run.id
    assert second["root_plan_run_id"] == created_run_ids[0]
    assert second["parent_plan_run_id"] == created_run_ids[0]
    assert second["chain_role"] == "catchup"
    assert second["is_generic_plan"] is True
    assert second["project_key"] == "dr-proj"
    assert second["specialty_key"] == "power-cycle"
    assert second["build_version"] == "B-MIX-T"
    assert second["job_id"] == catchup_job.id
    assert second["job_status"] == "FAILED"

    # limit=10 返回全部 7 条且不含 other_run
    resp_all = client.get(f"/api/v1/devices/{target_dev.id}/runs?limit=10", headers=auth_headers)
    assert resp_all.status_code == 200
    all_ids = [r["plan_run_id"] for r in resp_all.json()["data"]["runs"]]
    assert all_ids == list(reversed(created_run_ids))
    assert other_run.id not in all_ids


def test_device_runs_uses_idx_prtd_device_and_has_o1_query_count(db_session, sample_host):
    proj = TestProject(project_key="dr-o1", display_name="DR O1", source="USER")
    db_session.add(proj)
    dev = Device(serial="DR-O1-DEV", host_id=sample_host.id)
    plan = Plan(name=f"dr-o1-{uuid4()}", project_id=proj.id, created_by="pytest")
    db_session.add_all([dev, plan])
    db_session.flush()

    t0 = datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc)
    for i in range(12):
        run = PlanRun(
            plan_id=plan.id,
            project_id=proj.id,
            status="SUCCESS",
            plan_snapshot={"plan": {"id": plan.id, "specialty_key": "monkey"}},
            run_context={"device_builds": {str(dev.id): f"B-{i}"}},
            build_version=f"B-{i}",
            run_type="MANUAL",
            started_at=t0 + timedelta(minutes=i),
            ended_at=t0 + timedelta(minutes=i + 1),
        )
        db_session.add(run)
        db_session.flush()
        _attach_target_device(db_session, plan_run=run, device=dev, host_id=sample_host.id)
    db_session.flush()

    with _count_sql_queries(db_session) as q_one:
        res_one = build_device_recent_runs(db_session, dev.id, limit=1)
    with _count_sql_queries(db_session) as q_ten:
        res_ten = build_device_recent_runs(db_session, dev.id, limit=10)

    assert len(res_one.runs) == 1
    assert len(res_ten.runs) == 10
    # 无论返回 1 条还是 10 条，SQL 查询次数完全恒定（O(1)，零 N+1）
    assert len(q_one) == len(q_ten)
    assert len(q_ten) <= 6

    # 证实 PostgreSQL 同时存在 idx_prtd_device 与 idx_job_instance_device_plan_run，
    # 且实际查询计划在两张表上均直接命中索引（无全表扫）。
    existing_indexes = set(
        db_session.execute(
            text(
                "SELECT indexname FROM pg_indexes "
                "WHERE indexname IN ('idx_prtd_device', 'idx_job_instance_device_plan_run')"
            )
        ).scalars().all()
    )
    assert existing_indexes == {"idx_prtd_device", "idx_job_instance_device_plan_run"}

    compiled = _device_recent_runs_stmt(dev.id, limit=5).compile(
        dialect=db_session.get_bind().dialect,
        compile_kwargs={"literal_binds": True},
    )
    with db_session.begin_nested():
        db_session.execute(text("SET LOCAL enable_seqscan = off"))
        plan_lines = db_session.execute(text(f"EXPLAIN {compiled}")).scalars().all()
    plan_text = "\n".join(plan_lines)
    assert "idx_prtd_device" in plan_text
    assert "idx_job_instance_device_plan_run" in plan_text


def test_b2_cross_specialty_attached_child_preserves_own_specialty_and_build(
    client, db_session, sample_host, auth_headers, admin_headers
):
    """R1-B2 回归：通过 attach-child 将 GPU/REVIEW-B 挂到 Monkey/REVIEW-A 后各自独立归属且不误产混合桶。"""
    proj = TestProject(project_key="mx-b2-cross", display_name="B2 Cross", source="USER")
    monkey = _ensure_specialty(db_session, "monkey", "Monkey", 1)
    gpu = _ensure_specialty(db_session, "gpu", "GPU压测", 5)
    db_session.add(proj)
    db_session.flush()

    d1 = Device(serial="B2DEV1", host_id=sample_host.id)
    d2 = Device(serial="B2DEV2", host_id=sample_host.id)
    monkey_plan = Plan(name="B2 Monkey", project_id=proj.id, specialty_id=monkey.id, created_by="pytest")
    gpu_plan = Plan(name="B2 GPU", project_id=proj.id, specialty_id=gpu.id, created_by="pytest")
    db_session.add_all([d1, d2, monkey_plan, gpu_plan])
    db_session.flush()

    t0 = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
    root_monkey = PlanRun(
        plan_id=monkey_plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": monkey_plan.id, "specialty_key": "monkey"}},
        run_context={"device_builds": {str(d1.id): "REVIEW-A"}},
        build_version="REVIEW-A",
        run_type="MANUAL",
        started_at=t0,
        ended_at=t0 + timedelta(hours=1),
    )
    orphan_gpu = PlanRun(
        plan_id=gpu_plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": gpu_plan.id, "specialty_key": "gpu"}},
        run_context={"device_builds": {str(d2.id): "REVIEW-B"}},
        build_version="REVIEW-B",
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=2),
        ended_at=t0 + timedelta(hours=3),
    )
    db_session.add_all([root_monkey, orphan_gpu])
    db_session.flush()
    _attach_target_device(db_session, plan_run=root_monkey, device=d1, host_id=sample_host.id)
    _attach_target_device(db_session, plan_run=orphan_gpu, device=d2, host_id=sample_host.id)
    db_session.commit()

    attach_resp = client.post(
        f"/api/v1/plan-runs/{root_monkey.id}/attach-child",
        json={"child_plan_run_id": orphan_gpu.id},
        headers=admin_headers,
    )
    assert attach_resp.status_code == 200

    resp = client.get("/api/v1/projects/mx-b2-cross/matrix", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total_root_trees"] == 1
    assert data["total_build_rows"] == 2

    rows_by_key = {row["build_key"]: row for row in data["rows"]}
    assert set(rows_by_key) == {"REVIEW-A", "REVIEW-B"}
    assert MIXED_BUILD_KEY not in rows_by_key

    row_a = rows_by_key["REVIEW-A"]
    assert row_a["bucket_kind"] == "single"
    assert len(row_a["cells"]) == 1
    cell_monkey = row_a["cells"][0]
    assert cell_monkey["specialty_key"] == "monkey"
    assert cell_monkey["latest_root_run_id"] == root_monkey.id
    assert cell_monkey["latest_plan_id"] == monkey_plan.id
    assert cell_monkey["latest_tree_node_count"] == 1
    assert cell_monkey["latest_tree_device_count"] == 1
    assert cell_monkey["build_versions"] == ["REVIEW-A"]

    row_b = rows_by_key["REVIEW-B"]
    assert row_b["bucket_kind"] == "single"
    assert len(row_b["cells"]) == 1
    cell_gpu = row_b["cells"][0]
    assert cell_gpu["specialty_key"] == "gpu"
    assert cell_gpu["latest_root_run_id"] == root_monkey.id
    assert cell_gpu["latest_plan_id"] == gpu_plan.id
    assert cell_gpu["latest_plan_name"] == "B2 GPU"
    assert cell_gpu["latest_tree_node_count"] == 1
    assert cell_gpu["latest_tree_device_count"] == 1
    assert cell_gpu["build_versions"] == ["REVIEW-B"]


def test_b3_matrix_excludes_materialized_serial_conflict_rejected_jobs(
    client, db_session, sample_host, auth_headers
):
    """R1-B3 回归：serial_conflict 物化拒绝态 Job 不得计入覆盖设备数，同时兼容早期无快照真实 Job。"""
    proj = TestProject(project_key="mx-b3-rej", display_name="B3 Rej", source="USER")
    db_session.add(proj)
    db_session.flush()

    d_real = Device(serial="B3-REAL-1", host_id=sample_host.id)
    d_rejected = Device(serial="0123456789ABCDEF", host_id=sample_host.id)
    d_legacy = Device(serial="B3-LEGACY-1", host_id=sample_host.id)
    plan = Plan(name="B3 Plan", project_id=proj.id, created_by="pytest")
    db_session.add_all([d_real, d_rejected, d_legacy, plan])
    db_session.flush()

    t0 = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)
    run_with_rejected = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="PARTIAL_SUCCESS",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "monkey"}, "steps": []},
        run_context={
            "device_builds": {str(d_real.id): "B3-NEW"},
            "dispatch_rejected_devices": [
                {
                    "id": d_rejected.id,
                    "serial": d_rejected.serial,
                    "host_id": sample_host.id,
                    "reason": "serial_conflict",
                }
            ],
        },
        build_version="B3-NEW",
        run_type="MANUAL",
        started_at=t0,
        ended_at=t0 + timedelta(minutes=30),
    )
    # 早期无 plan_run_target_device 但有真实执行 Job 的历史 Run
    legacy_job_only_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "mtbf"}, "steps": []},
        run_context={},
        build_version="B3-LEGACY",
        run_type="MANUAL",
        started_at=t0 - timedelta(days=1),
        ended_at=t0 - timedelta(days=1) + timedelta(hours=1),
    )
    db_session.add_all([run_with_rejected, legacy_job_only_run])
    db_session.flush()

    _attach_target_device(db_session, plan_run=run_with_rejected, device=d_real, host_id=sample_host.id)
    materialized = materialize_serial_rejected_jobs(db_session, run_with_rejected)
    assert materialized == 1

    db_session.add(
        JobInstance(
            plan_run_id=legacy_job_only_run.id,
            plan_id=plan.id,
            device_id=d_legacy.id,
            host_id=sample_host.id,
            status="COMPLETED",
            pipeline_def={"lifecycle": {}},
            started_at=legacy_job_only_run.started_at,
            ended_at=legacy_job_only_run.ended_at,
        )
    )
    db_session.commit()

    resp = client.get("/api/v1/projects/mx-b3-rej/matrix", headers=auth_headers)
    assert resp.status_code == 200
    rows_by_key = {row["build_key"]: row for row in resp.json()["data"]["rows"]}
    assert rows_by_key["B3-NEW"]["cells"][0]["latest_tree_device_count"] == 1
    assert rows_by_key["B3-LEGACY"]["cells"][0]["latest_tree_device_count"] == 1


def test_b4_device_runs_includes_legacy_job_only_and_excludes_serial_rejected(
    client, db_session, sample_host, auth_headers
):
    """R1-B4 回归：仅有 JobInstance 无 PlanRunTargetDevice 的早期历史必须返回，且排除 serial_conflict 拒绝态。"""
    proj = TestProject(project_key="dr-b4-legacy", display_name="B4 Legacy", source="USER")
    db_session.add(proj)
    db_session.flush()

    dev = Device(serial="DR-B4-DEV", host_id=sample_host.id)
    plan = Plan(name="B4 Plan", project_id=proj.id, created_by="pytest")
    db_session.add_all([dev, plan])
    db_session.flush()

    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
    # 1) 早期无 PlanRunTargetDevice、仅含已完成 JobInstance 的历史 Run
    legacy_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "monkey"}},
        run_context={},
        build_version="B4-OLD",
        run_type="MANUAL",
        started_at=t0 - timedelta(days=3),
        ended_at=t0 - timedelta(days=3) + timedelta(hours=1),
    )
    # 2) 新派发同时含 PlanRunTargetDevice 与 JobInstance 的 Run（须去重只出现 1 次）
    modern_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="SUCCESS",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "mtbf"}},
        run_context={"device_builds": {str(dev.id): "B4-NEW"}},
        build_version="B4-NEW",
        run_type="MANUAL",
        started_at=t0,
        ended_at=t0 + timedelta(hours=1),
    )
    # 3) serial_conflict 拒绝态物化 Job（无 PlanRunTargetDevice，命中 dispatch_rejected_devices → 须排除）
    rejected_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="FAILED",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "sleep"}, "steps": []},
        run_context={
            "dispatch_rejected_devices": [
                {
                    "id": dev.id,
                    "serial": dev.serial,
                    "host_id": sample_host.id,
                    "reason": "serial_conflict",
                }
            ]
        },
        build_version=None,
        run_type="MANUAL",
        started_at=t0 + timedelta(hours=2),
        ended_at=t0 + timedelta(hours=2),
    )
    db_session.add_all([legacy_run, modern_run, rejected_run])
    db_session.flush()

    legacy_job = JobInstance(
        plan_run_id=legacy_run.id,
        plan_id=plan.id,
        device_id=dev.id,
        host_id=sample_host.id,
        status="COMPLETED",
        pipeline_def={"lifecycle": {}},
        started_at=legacy_run.started_at,
        ended_at=legacy_run.ended_at,
    )
    db_session.add(legacy_job)
    _attach_target_device(db_session, plan_run=modern_run, device=dev, host_id=sample_host.id)
    assert materialize_serial_rejected_jobs(db_session, rejected_run) == 1
    db_session.commit()

    resp = client.get(f"/api/v1/devices/{dev.id}/runs?limit=5", headers=auth_headers)
    assert resp.status_code == 200
    runs = resp.json()["data"]["runs"]
    assert [r["plan_run_id"] for r in runs] == [modern_run.id, legacy_run.id]
    assert runs[0]["build_version"] == "B4-NEW"
    assert runs[1]["build_version"] == "B4-OLD"
    assert runs[1]["job_id"] == legacy_job.id
    assert runs[1]["job_status"] == "COMPLETED"
    assert runs[1]["project_key"] == "dr-b4-legacy"
    assert runs[1]["specialty_key"] == "monkey"
