"""B11-U1（#4199 v1.1 / #4174）REST API 端点离线契约测试（不依赖外部 PG）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes.auth import get_current_active_user
from backend.api.routes.jira_handoff import router as jira_handoff_router
from backend.core.database import get_db
from backend.tests.services.test_jira_handoff_b11_u1 import (
    _create_stub_dedup_org_tool,
    _setup_base_db,
    _write_mapping_json,
    _write_org_xls,
)


def _build_app(db, *, authed: bool = True) -> FastAPI:
    app = FastAPI()
    app.include_router(jira_handoff_router)
    app.dependency_overrides[get_db] = lambda: db
    if authed:
        app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(
            id=7, username="qa_owner", role="admin", is_active=True,
        )
    return app


def test_jira_handoff_api_unauthenticated_rejected():
    db = _setup_base_db(run_id=201)
    client = TestClient(_build_app(db, authed=False))
    resp = client.post("/api/v1/jira/handoff/preflight", json={"plan_run_ids": [201]})
    assert resp.status_code == 401


def test_jira_handoff_api_end_to_end_and_error_codes(tmp_path: Path, monkeypatch):
    storage = tmp_path / "center"
    t0 = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=201, hosts=("host-a", "host-b"), started_at=t0)
    dle1 = uuid4()
    db.dles.append(
        SimpleNamespace(
            id=dle1, serial="SN001", platform="mtk", plan_run_id=201, host_id="host-a",
            occurrence_key="occ-api-1", detected_at=t0 + timedelta(minutes=15),
            local_path="/hdd/SN001/aee_exp/e1", remote_path=None,
        )
    )
    org_a = storage / "dedup" / "201" / "mtk" / "host-a_Result_org.xls"
    row_path = "/s/SN001/aee_exp/e1/d.DEC/__exp_main.txt"
    _write_org_xls(org_a, [{"Path": row_path, "DeviceId": "SN001", "CausedBy": "ApiCrash"}])
    _write_mapping_json(org_a, [{"sheet": "aeeexp", "row": 2, "path": row_path, "mapped": True, "dle_id": str(dle1), "occurrence_key": "occ-api-1"}])
    db.artifacts.append(
        SimpleNamespace(id=1, plan_run_id=201, host_id="host-a", storage_uri=str(org_a), artifact_type="scan_result_xls", created_at=t0 + timedelta(hours=1))
    )

    tool = _create_stub_dedup_org_tool(tmp_path)
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(storage))
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_PYTHON", tool["python"])
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", tool["script"])

    client = TestClient(_build_app(db, authed=True))

    # 1) platform 非白名单字面（仅允许 'mtk' / 'unisoc'）→ 400
    for bad_plat in ("qcom", "MTK ", "MTK", "UNISOC"):
        r_bad_plat = client.post(
            "/api/v1/jira/handoff/preflight",
            json={"plan_run_ids": [201], "platform": bad_plat},
        )
        assert r_bad_plat.status_code == 400
        assert r_bad_plat.json()["detail"]["code"] == "handoff_unsupported_platform"

    # 2) preflight → 200 且暴露缺失 host-b
    r_pre = client.post(
        "/api/v1/jira/handoff/preflight",
        json={"plan_run_ids": [201], "platform": "mtk"},
    )
    assert r_pre.status_code == 200
    pre_data = r_pre.json()["data"]
    assert pre_data["gates"]["coverage_complete"] is False
    assert pre_data["runs"][0]["jira_project_key"] == "MLD"
    assert pre_data["runs"][0]["missing_hosts"] == ["host-b"]

    # 3) 覆盖率硬门禁拦住 → 409；且不再接受 allow_incomplete_coverage 旁路字段（422 extra=forbid）
    r_409 = client.post(
        "/api/v1/jira/handoff/bundles",
        json={"plan_run_ids": [201], "platform": "mtk"},
    )
    assert r_409.status_code == 409
    assert r_409.json()["detail"]["code"] == "handoff_coverage_incomplete"

    r_bypass_rejected = client.post(
        "/api/v1/jira/handoff/bundles",
        json={"plan_run_ids": [201], "platform": "mtk", "allow_incomplete_coverage": True},
    )
    assert r_bypass_rejected.status_code == 422

    # 4) 补齐 host-b 合法报表后 → 200 生成 PENDING_EXPORT 交付包
    org_b = storage / "dedup" / "201" / "mtk" / "host-b_Result_org.xls"
    _write_org_xls(org_b, [])
    db.artifacts.append(
        SimpleNamespace(id=2, plan_run_id=201, host_id="host-b", storage_uri=str(org_b), artifact_type="scan_result_xls", created_at=t0 + timedelta(hours=1))
    )

    r_ok = client.post(
        "/api/v1/jira/handoff/bundles",
        json={"plan_run_ids": [201], "platform": "mtk"},
    )
    assert r_ok.status_code == 200
    bundle = r_ok.json()["data"]
    handoff_id = bundle["handoff_id"]
    assert bundle["status"] == "PENDING_EXPORT"
    assert bundle["manifest_sha256"]

    # 5) 列表 + 详情 + 三类安全下载
    r_list = client.get("/api/v1/jira/handoff/bundles")
    assert r_list.status_code == 200
    assert any(item["handoff_id"] == handoff_id for item in r_list.json()["data"])

    r_detail = client.get(f"/api/v1/jira/handoff/bundles/{handoff_id}")
    assert r_detail.status_code == 200
    assert r_detail.json()["data"]["handoff_id"] == handoff_id

    for kind in ("manifest", "preview_xls", "review_workbook"):
        r_dl = client.get(f"/api/v1/jira/handoff/bundles/{handoff_id}/files/{kind}")
        assert r_dl.status_code == 200
        assert len(r_dl.content) > 0

    r_bad_kind = client.get(f"/api/v1/jira/handoff/bundles/{handoff_id}/files/secret")
    assert r_bad_kind.status_code == 400


def test_jira_handoff_api_export_rejects_tampered_manifest_sha(tmp_path: Path, monkeypatch):
    """B11-U3：export 端点对篡改/错误 manifest_sha256 返回 409，且不写 15.4。"""
    from backend.services.jira_handoff_builder import (
        HANDOFF_MANIFEST_SCHEMA,
        HANDOFF_MANIFEST_SCHEMA_VERSION,
        _atomic_write_bytes,
        _canonical_json_bytes,
        compute_manifest_sha256,
    )
    from backend.services.jira_handoff_identity import HANDOFF_STATUS_PENDING_EXPORT

    storage = tmp_path / "center"
    export_root = tmp_path / "export"
    export_root.mkdir()
    handoff_id = "hf_api_export_1"
    bundle_dir = storage / "_meta" / "handoff" / handoff_id
    bundle_dir.mkdir(parents=True)
    body = {
        "schema": HANDOFF_MANIFEST_SCHEMA,
        "schema_version": HANDOFF_MANIFEST_SCHEMA_VERSION,
        "handoff_id": handoff_id,
        "status": HANDOFF_STATUS_PENDING_EXPORT,
        "platform": "mtk",
        "created_at": "2026-11-27T00:00:00+00:00",
        "created_by": "qa",
        "plan_run_ids": [201],
        "snapshot_cutoff": "2026-11-27T00:00:00+00:00",
        "gates": {"coverage_complete": True, "identity_degraded": False, "blocking_issues": [], "warnings": []},
        "identity_gate": {
            "total_org_rows": 0, "unique_events": 0, "keyed_rows": 0, "compat_fallback_rows": 0,
            "unbound_rows": 0, "after_cutoff_skipped_rows": 0, "unbound_by_reason": {},
        },
        "runs": [],
        "unbound_rows": [],
        "builds": [],
    }
    digest = compute_manifest_sha256(body)
    body["manifest_sha256"] = digest
    _atomic_write_bytes(bundle_dir / "manifest.json", _canonical_json_bytes(body))

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(storage))
    monkeypatch.setenv("STP_JIRA_HANDOFF_EXPORT_ROOT", str(export_root))
    monkeypatch.setenv("STP_JIRA_HANDOFF_VENDOR_PATH_PREFIX", "/home/jxtinno/sonic_tinno")
    monkeypatch.setenv("STP_JIRA_HANDOFF_DEC_EXTRACT_LOCK_DIR", str(tmp_path / "locks"))

    db = _setup_base_db(run_id=201)
    client = TestClient(_build_app(db, authed=True))
    bad = "0" * 64
    resp = client.post(
        f"/api/v1/jira/handoff/bundles/{handoff_id}/export",
        json={
            "manifest_sha256": bad,
            "builds": [
                {
                    "build": "V100",
                    "target_folder_name": "MLD_V100_1127_MonkeyAEEinfo",
                    "merge_strategy": "create_new",
                }
            ],
        },
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] in {
        "handoff_manifest_sha256_mismatch",
        "handoff_manifest_tampered",
        "handoff_export_empty_manifest",
    }
    assert list(export_root.iterdir()) == []


def test_jira_handoff_api_all_unbound_returns_422_with_row_details(tmp_path: Path, monkeypatch):
    storage = tmp_path / "center"
    t0 = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=202, hosts=("host-a",), started_at=t0)
    org_a = storage / "dedup" / "202" / "mtk" / "host-a_Result_org.xls"
    p1 = "/s/SN001/aee_exp/db.00.JE_temp/db.rand/__exp_main.txt"
    _write_org_xls(org_a, [{"Path": p1, "DeviceId": "SN001", "CausedBy": "TempOnly"}])
    _write_mapping_json(org_a, [{"sheet": "aeeexp", "row": 2, "path": p1, "mapped": False, "unmapped_reason": "no_source"}])
    db.artifacts.append(
        SimpleNamespace(id=1, plan_run_id=202, host_id="host-a", storage_uri=str(org_a), artifact_type="scan_result_xls", created_at=t0 + timedelta(hours=1))
    )

    tool = _create_stub_dedup_org_tool(tmp_path)
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(storage))
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_PYTHON", tool["python"])
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", tool["script"])

    client = TestClient(_build_app(db, authed=True))
    r_pre = client.post("/api/v1/jira/handoff/preflight", json={"plan_run_ids": [202], "platform": "mtk"})
    assert r_pre.status_code == 200
    assert len(r_pre.json()["data"]["unbound_rows"]) == 1
    assert r_pre.json()["data"]["unbound_rows"][0]["reason"] == "temp_path_placeholder"

    r_422 = client.post("/api/v1/jira/handoff/bundles", json={"plan_run_ids": [202], "platform": "mtk"})
    assert r_422.status_code == 422
    detail = r_422.json()["detail"]
    assert detail["code"] == "handoff_no_input"
    assert len(detail["unbound_rows"]) == 1
    assert detail["unbound_rows"][0]["reason"] == "temp_path_placeholder"


def test_jira_handoff_api_root_plan_run_id_validation_and_tree_expansion(
    tmp_path: Path, monkeypatch,
):
    """B20 W3-U3：可选 root_plan_run_id 互斥校验、平台硬拦截、上限守卫与全树拓扑展开。"""
    from backend.services.errors import NotFound

    storage = tmp_path / "center"
    t0 = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=301, hosts=("host-a",), started_at=t0)

    # 追加同一根树下的子节点 302（带各自报表与 DLE）
    db.runs[302] = SimpleNamespace(
        id=302,
        plan_id=1,
        status="SUCCESS",
        started_at=t0 + timedelta(hours=2),
        ended_at=t0 + timedelta(hours=4),
        project_id=10,
        build_version="MLD-NX2-16-261117V108",
        run_context={"device_builds": {"1001": "MLD-NX2-16-261117V108"}},
    )
    db.jobs.append(SimpleNamespace(plan_run_id=302, device_id=1001, host_id="host-a"))
    db.pr_hosts.append(SimpleNamespace(plan_run_id=302, host_id="host-a"))

    dle1 = uuid4()
    db.dles.append(
        SimpleNamespace(
            id=dle1, serial="SN001", platform="mtk", plan_run_id=301, host_id="host-a",
            occurrence_key="occ-tree-1", detected_at=t0 + timedelta(minutes=10),
            local_path="/hdd/SN001/aee_exp/e1", remote_path=None,
        )
    )
    org_301 = storage / "dedup" / "301" / "mtk" / "host-a_Result_org.xls"
    p1 = "/s/SN001/aee_exp/e1/d.DEC/__exp_main.txt"
    _write_org_xls(org_301, [{"Path": p1, "DeviceId": "SN001", "CausedBy": "TreeCrash"}])
    _write_mapping_json(
        org_301,
        [{"sheet": "aeeexp", "row": 2, "path": p1, "mapped": True, "dle_id": str(dle1), "occurrence_key": "occ-tree-1"}],
    )
    db.artifacts.append(
        SimpleNamespace(
            id=1, plan_run_id=301, host_id="host-a", storage_uri=str(org_301),
            artifact_type="scan_result_xls", created_at=t0 + timedelta(hours=1),
        )
    )

    tool = _create_stub_dedup_org_tool(tmp_path)
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(storage))
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_PYTHON", tool["python"])
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", tool["script"])

    def _fake_topo(_db, run_id: int):
        if run_id == 9999:
            raise NotFound("PlanRun 9999 not found")
        if run_id == 8888:
            return {"root_plan_run_id": 8888, "plan_run_ids": list(range(1, 22)), "nodes": []}
        return {"root_plan_run_id": 301, "plan_run_ids": [301, 302], "nodes": []}

    monkeypatch.setattr("backend.api.routes.jira_handoff.topological_plan_run_ids", _fake_topo)

    client = TestClient(_build_app(db, authed=True))

    # 1) 两者都缺或同时提供 → 422
    assert client.post("/api/v1/jira/handoff/preflight", json={"platform": "mtk"}).status_code == 422
    assert (
        client.post(
            "/api/v1/jira/handoff/preflight",
            json={"plan_run_ids": [301], "root_plan_run_id": 301, "platform": "mtk"},
        ).status_code
        == 422
    )

    # 2) root_plan_run_id + 非白名单平台（如 'qcom' / 'UNISOC'）仍被 400 硬拦截，无绕过
    r_bad_platform = client.post(
        "/api/v1/jira/handoff/preflight",
        json={"root_plan_run_id": 301, "platform": "qcom"},
    )
    assert r_bad_platform.status_code == 400
    assert r_bad_platform.json()["detail"]["code"] == "handoff_unsupported_platform"

    # 3) 不存在的 root_plan_run_id → 404；展开超过 20 节点 → 400 handoff_too_many_runs
    r_404 = client.post(
        "/api/v1/jira/handoff/preflight",
        json={"root_plan_run_id": 9999, "platform": "mtk"},
    )
    assert r_404.status_code == 404
    assert r_404.json()["detail"]["code"] == "handoff_root_plan_run_not_found"

    r_too_many = client.post(
        "/api/v1/jira/handoff/preflight",
        json={"root_plan_run_id": 8888, "platform": "mtk"},
    )
    assert r_too_many.status_code == 400
    assert r_too_many.json()["detail"]["code"] == "handoff_too_many_runs"

    # 4) 子节点 302 缺报表时，root_plan_run_id=301 展开 [301, 302] 并被覆盖率硬门禁拦截
    r_pre_gap = client.post(
        "/api/v1/jira/handoff/preflight",
        json={"root_plan_run_id": 301, "platform": "mtk"},
    )
    assert r_pre_gap.status_code == 200
    gap_data = r_pre_gap.json()["data"]
    assert [r["plan_run_id"] for r in gap_data["runs"]] == [301, 302]
    assert gap_data["gates"]["coverage_complete"] is False

    r_bundle_409 = client.post(
        "/api/v1/jira/handoff/bundles",
        json={"root_plan_run_id": 301, "platform": "mtk"},
    )
    assert r_bundle_409.status_code == 409
    assert r_bundle_409.json()["detail"]["code"] == "handoff_coverage_incomplete"

    # 5) 补齐子节点 302 报表后 → 200 生成 PENDING_EXPORT 交付包，manifest 记录全部 [301, 302]
    org_302 = storage / "dedup" / "302" / "mtk" / "host-a_Result_org.xls"
    _write_org_xls(org_302, [])
    db.artifacts.append(
        SimpleNamespace(
            id=2, plan_run_id=302, host_id="host-a", storage_uri=str(org_302),
            artifact_type="scan_result_xls", created_at=t0 + timedelta(hours=5),
        )
    )

    r_bundle_ok = client.post(
        "/api/v1/jira/handoff/bundles",
        json={"root_plan_run_id": 301, "platform": "mtk"},
    )
    assert r_bundle_ok.status_code == 200
    bundle = r_bundle_ok.json()["data"]
    assert bundle["status"] == "PENDING_EXPORT"
    assert bundle["plan_run_ids"] == [301, 302]


def test_jira_handoff_api_allow_periodic_snapshot_opt_in(tmp_path: Path, monkeypatch):
    """REST 契约：默认 allow_periodic_snapshot=False 拦截未终态 DEDUP_FIRST，显式 True 放行并透出 snapshot_source。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=401, hosts=("host-a",), started_at=t0)
    db.runs[401].status = "RUNNING"
    db.partition_modes.append(SimpleNamespace(plan_run_id=401, platform="mtk", mode="DEDUP_FIRST"))

    dle1 = uuid4()
    db.dles.append(
        SimpleNamespace(
            id=dle1, serial="SN001", platform="mtk", plan_run_id=401, host_id="host-a",
            occurrence_key="occ-api-periodic", detected_at=t0 + timedelta(minutes=20),
            local_path="/hdd/SN001/aee_exp/db.01.SWT", remote_path=None,
        )
    )
    org = storage / "dedup" / "401" / "_rounds" / "3" / "mtk" / "host-a_org.xls"
    row_path = "/s/SN001/aee_exp/db.01.SWT/d.DEC/__exp_main.txt"
    _write_org_xls(org, [{"Path": row_path, "DeviceId": "SN001", "CausedBy": "PeriodicApiCrash"}])
    _write_mapping_json(org, [{"sheet": "aeeexp", "row": 2, "path": row_path, "mapped": True, "dle_id": str(dle1), "occurrence_key": "occ-api-periodic"}])
    db.scan_rounds.append(
        SimpleNamespace(
            id=3, plan_run_id=401, platform="mtk", round_no=3, kind="PERIODIC", status="CLOSED",
            closed_at=t0 + timedelta(hours=1),
            expected_set=[
                {
                    "host_id": "host-a", "platform": "mtk", "expected": True, "coverage": "RECEIVED",
                    "reports": [{"storage_uri": str(org), "mapping_uri": str(org) + ".mapping.json", "empty_receipt": False}],
                }
            ],
        )
    )

    tool = _create_stub_dedup_org_tool(tmp_path)
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(storage))
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_PYTHON", tool["python"])
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", tool["script"])

    client = TestClient(_build_app(db, authed=True))
    cutoff = (t0 + timedelta(hours=2)).isoformat()

    r_default = client.post(
        "/api/v1/jira/handoff/preflight",
        json={"plan_run_ids": [401], "platform": "mtk", "snapshot_cutoff": cutoff},
    )
    assert r_default.status_code == 200
    assert r_default.json()["data"]["gates"]["coverage_complete"] is False
    assert r_default.json()["data"]["allow_periodic_snapshot"] is False

    r_periodic = client.post(
        "/api/v1/jira/handoff/preflight",
        json={"plan_run_ids": [401], "platform": "mtk", "snapshot_cutoff": cutoff, "allow_periodic_snapshot": True},
    )
    assert r_periodic.status_code == 200
    pdata = r_periodic.json()["data"]
    assert pdata["gates"]["coverage_complete"] is True
    assert pdata["allow_periodic_snapshot"] is True
    assert pdata["runs"][0]["snapshot_source"] == "periodic"
    assert pdata["runs"][0]["snapshot_round_no"] == 3

    r_bundle = client.post(
        "/api/v1/jira/handoff/bundles",
        json={"plan_run_ids": [401], "platform": "mtk", "snapshot_cutoff": cutoff, "allow_periodic_snapshot": True},
    )
    assert r_bundle.status_code == 200
    bdata = r_bundle.json()["data"]
    assert bdata["allow_periodic_snapshot"] is True
    assert bdata["runs"][0]["snapshot_source"] == "periodic"
    assert bdata["runs"][0]["snapshot_round_no"] == 3
