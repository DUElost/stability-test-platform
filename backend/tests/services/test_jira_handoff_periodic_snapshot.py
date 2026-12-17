"""B11 显式运行中快照（allow_periodic_snapshot）契约与边界测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import xlrd

from backend.services.jira_handoff_builder import (
    JiraHandoffError,
    create_handoff_bundle,
    run_handoff_preflight,
)
from backend.tests.services.test_jira_handoff_b11_u1 import (
    _create_stub_dedup_org_tool,
    _setup_base_db,
    _write_mapping_json,
    _write_org_xls,
)


def _round(
    *,
    round_id: int,
    plan_run_id: int,
    round_no: int,
    kind: str,
    status: str,
    closed_at: datetime | None,
    units: list[dict],
) -> SimpleNamespace:
    return SimpleNamespace(
        id=round_id,
        plan_run_id=plan_run_id,
        platform="mtk",
        round_no=round_no,
        kind=kind,
        status=status,
        closed_at=closed_at,
        expected_set=units,
    )


def _received_unit(host_id: str, org_path: Path) -> dict:
    return {
        "host_id": host_id,
        "platform": "mtk",
        "expected": True,
        "coverage": "RECEIVED",
        "reports": [
            {
                "storage_uri": str(org_path),
                "mapping_uri": str(org_path) + ".mapping.json",
                "empty_receipt": False,
            }
        ],
    }


def test_dedup_first_periodic_snapshot_opt_in_reads_latest_closed_and_keeps_default_locked(tmp_path: Path):
    """默认 allow_periodic_snapshot=False 拦截未终态任务；显式 True 读取截止前最新已关闭 PERIODIC 轮并标告警。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=601, hosts=("host-a",), started_at=t0)
    db.runs[601].status = "RUNNING"
    db.runs[601].ended_at = None
    db.partition_modes.append(SimpleNamespace(plan_run_id=601, platform="mtk", mode="DEDUP_FIRST"))

    d1, d2, d3 = uuid4(), uuid4(), uuid4()
    db.dles.extend([
        SimpleNamespace(
            id=d1, serial="SN001", platform="mtk", plan_run_id=601, host_id="host-a",
            occurrence_key="occ-r1", detected_at=t0 + timedelta(hours=1),
            local_path="/hdd/SN001/aee_exp/db.01.SWT", remote_path=None,
        ),
        SimpleNamespace(
            id=d2, serial="SN001", platform="mtk", plan_run_id=601, host_id="host-a",
            occurrence_key="occ-r2", detected_at=t0 + timedelta(hours=7),
            local_path="/hdd/SN001/aee_exp/db.02.NE", remote_path=None,
        ),
        SimpleNamespace(
            id=d3, serial="SN001", platform="mtk", plan_run_id=601, host_id="host-a",
            occurrence_key="occ-r3", detected_at=t0 + timedelta(hours=13),
            local_path="/hdd/SN001/aee_exp/db.03.JE", remote_path=None,
        ),
    ])

    org1 = storage / "dedup" / "601" / "_rounds" / "1" / "mtk" / "host-a_org.xls"
    p1 = "/s/SN001/aee_exp/db.01.SWT/d.DEC/__exp_main.txt"
    _write_org_xls(org1, [{"Path": p1, "DeviceId": "SN001", "CausedBy": "Round1Only"}])
    _write_mapping_json(org1, [{"sheet": "aeeexp", "row": 2, "path": p1, "mapped": True, "dle_id": str(d1), "occurrence_key": "occ-r1"}])

    org2 = storage / "dedup" / "601" / "_rounds" / "2" / "mtk" / "host-a_org.xls"
    p2 = "/s/SN001/aee_exp/db.02.NE/d.DEC/__exp_main.txt"
    _write_org_xls(org2, [
        {"Path": p1, "DeviceId": "SN001", "CausedBy": "Round1Only"},
        {"Path": p2, "DeviceId": "SN001", "CausedBy": "Round2Added"},
    ])
    _write_mapping_json(org2, [
        {"sheet": "aeeexp", "row": 2, "path": p1, "mapped": True, "dle_id": str(d1), "occurrence_key": "occ-r1"},
        {"sheet": "aeeexp", "row": 3, "path": p2, "mapped": True, "dle_id": str(d2), "occurrence_key": "occ-r2"},
    ])

    org3 = storage / "dedup" / "601" / "_rounds" / "3" / "mtk" / "host-a_org.xls"
    p3 = "/s/SN001/aee_exp/db.03.JE/d.DEC/__exp_main.txt"
    _write_org_xls(org3, [{"Path": p3, "DeviceId": "SN001", "CausedBy": "Round3AfterCutoff"}])
    _write_mapping_json(org3, [{"sheet": "aeeexp", "row": 2, "path": p3, "mapped": True, "dle_id": str(d3), "occurrence_key": "occ-r3"}])

    cutoff = t0 + timedelta(hours=10)
    db.scan_rounds.extend([
        _round(round_id=1, plan_run_id=601, round_no=1, kind="PERIODIC", status="CLOSED", closed_at=t0 + timedelta(hours=2), units=[_received_unit("host-a", org1)]),
        _round(round_id=2, plan_run_id=601, round_no=2, kind="PERIODIC", status="CLOSED", closed_at=t0 + timedelta(hours=8), units=[_received_unit("host-a", org2)]),
        # 截止时间之后才关闭的 PERIODIC 与未关闭的 PERIODIC 均不得纳入
        _round(round_id=3, plan_run_id=601, round_no=3, kind="PERIODIC", status="CLOSED", closed_at=t0 + timedelta(hours=14), units=[_received_unit("host-a", org3)]),
        _round(round_id=4, plan_run_id=601, round_no=4, kind="PERIODIC", status="OPEN", closed_at=None, units=[_received_unit("host-a", org3)]),
    ])

    # 1) 默认模式仍阻断
    pre_default = run_handoff_preflight(db, plan_run_ids=[601], platform="mtk", snapshot_cutoff=cutoff, storage_root=str(storage))
    assert pre_default["allow_periodic_snapshot"] is False
    assert pre_default["gates"]["coverage_complete"] is False
    assert pre_default["runs"][0]["snapshot_source"] == "none"
    assert any("FINAL" in issue for issue in pre_default["gates"]["blocking_issues"])

    # 2) 显式开启 allow_periodic_snapshot=True 读取 round_no=2（最新截止前已关闭 PERIODIC）
    pre_periodic = run_handoff_preflight(
        db, plan_run_ids=[601], platform="mtk", snapshot_cutoff=cutoff,
        allow_periodic_snapshot=True, storage_root=str(storage),
    )
    assert pre_periodic["allow_periodic_snapshot"] is True
    assert pre_periodic["gates"]["coverage_complete"] is True
    assert pre_periodic["runs"][0]["snapshot_source"] == "periodic"
    assert pre_periodic["runs"][0]["snapshot_round_no"] == 2
    assert pre_periodic["identity_gate"]["unique_events"] == 2
    assert any("PERIODIC" in w for w in pre_periodic["gates"]["warnings"])

    # 3) 生成冻结交付包，manifest 与复核工作簿均显式标记非终态快照
    manifest = create_handoff_bundle(
        db, plan_run_ids=[601], platform="mtk", snapshot_cutoff=cutoff,
        allow_periodic_snapshot=True, storage_root=str(storage),
        scan_tool=_create_stub_dedup_org_tool(tmp_path),
    )
    assert manifest["allow_periodic_snapshot"] is True
    assert manifest["runs"][0]["snapshot_source"] == "periodic"
    assert manifest["runs"][0]["snapshot_round_no"] == 2
    assert manifest["builds"][0]["issue_count"] == 2

    review_rel = manifest["builds"][0]["artifacts"]["review_workbook"]["rel_path"]
    review_path = storage / "_meta" / "handoff" / manifest["handoff_id"] / review_rel
    wb = xlrd.open_workbook(str(review_path))
    overview = dict(
        zip(wb.sheet_by_name("概览").col_values(0), wb.sheet_by_name("概览").col_values(1), strict=True)
    )
    assert "PERIODIC" in str(overview.get("快照模式", ""))


def test_dedup_first_periodic_flag_never_downgrades_closed_final_and_still_enforces_coverage(tmp_path: Path):
    """已有已关闭 FINAL 时不降级为 PERIODIC；最新已关闭 PERIODIC 缺主机时覆盖率门禁仍硬阻断。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)

    # 场景 A：已有已关闭 FINAL → 即使传 allow_periodic_snapshot=True 仍取 FINAL
    db_final = _setup_base_db(run_id=602, hosts=("host-a",), started_at=t0)
    db_final.partition_modes.append(SimpleNamespace(plan_run_id=602, platform="mtk", mode="DEDUP_FIRST"))
    org_p = storage / "dedup" / "602" / "_rounds" / "1" / "mtk" / "host-a_org.xls"
    org_f = storage / "dedup" / "602" / "_rounds" / "2" / "mtk" / "host-a_org.xls"
    _write_org_xls(org_p, [])
    _write_org_xls(org_f, [])
    db_final.scan_rounds.extend([
        _round(round_id=1, plan_run_id=602, round_no=1, kind="PERIODIC", status="CLOSED", closed_at=t0 + timedelta(hours=1), units=[_received_unit("host-a", org_p)]),
        _round(round_id=2, plan_run_id=602, round_no=2, kind="FINAL", status="CLOSED", closed_at=t0 + timedelta(hours=2), units=[_received_unit("host-a", org_f)]),
    ])
    pre_final = run_handoff_preflight(
        db_final, plan_run_ids=[602], platform="mtk", snapshot_cutoff=t0 + timedelta(hours=3),
        allow_periodic_snapshot=True, storage_root=str(storage),
    )
    assert pre_final["gates"]["coverage_complete"] is True
    assert pre_final["runs"][0]["snapshot_source"] == "final"
    assert pre_final["runs"][0]["snapshot_round_no"] is None
    assert not any("PERIODIC" in w for w in pre_final["gates"]["warnings"])

    # 场景 B：最新已关闭 PERIODIC 缺 host-b → 覆盖率门禁硬阻断 409
    db_gap = _setup_base_db(run_id=603, hosts=("host-a", "host-b"), started_at=t0)
    db_gap.partition_modes.append(SimpleNamespace(plan_run_id=603, platform="mtk", mode="DEDUP_FIRST"))
    org_a = storage / "dedup" / "603" / "_rounds" / "1" / "mtk" / "host-a_org.xls"
    _write_org_xls(org_a, [])
    db_gap.scan_rounds.append(
        _round(
            round_id=1,
            plan_run_id=603,
            round_no=1,
            kind="PERIODIC",
            status="CLOSED",
            closed_at=t0 + timedelta(hours=1),
            units=[
                _received_unit("host-a", org_a),
                {"host_id": "host-b", "platform": "mtk", "expected": True, "coverage": "MISSING", "reports": []},
            ],
        )
    )
    pre_gap = run_handoff_preflight(
        db_gap, plan_run_ids=[603], platform="mtk", snapshot_cutoff=t0 + timedelta(hours=2),
        allow_periodic_snapshot=True, storage_root=str(storage),
    )
    assert pre_gap["gates"]["coverage_complete"] is False
    assert pre_gap["runs"][0]["missing_hosts"] == ["host-b"]
    with pytest.raises(JiraHandoffError) as exc_info:
        create_handoff_bundle(
            db_gap, plan_run_ids=[603], platform="mtk", snapshot_cutoff=t0 + timedelta(hours=2),
            allow_periodic_snapshot=True, storage_root=str(storage),
            scan_tool=_create_stub_dedup_org_tool(tmp_path),
        )
    assert exc_info.value.code == "handoff_coverage_incomplete"


def test_current_mode_shadow_periodic_fallback_only_when_explicitly_opted_in(tmp_path: Path):
    """CURRENT 运行中无现行 scan_result_xls 产物时：默认阻断，显式 allow_periodic_snapshot=True 回退影子 PERIODIC 轮。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=604, hosts=("host-a",), started_at=t0)
    db.runs[604].status = "RUNNING"
    db.partition_modes.append(SimpleNamespace(plan_run_id=604, platform="mtk", mode="CURRENT"))

    dle1 = uuid4()
    db.dles.append(
        SimpleNamespace(
            id=dle1, serial="SN001", platform="mtk", plan_run_id=604, host_id="host-a",
            occurrence_key="occ-cur-shadow", detected_at=t0 + timedelta(minutes=30),
            local_path="/hdd/SN001/aee_exp/db.01.SWT", remote_path=None,
        )
    )
    org = storage / "dedup" / "604" / "_rounds" / "5" / "mtk" / "host-a_org.xls"
    p1 = "/s/SN001/aee_exp/db.01.SWT/d.DEC/__exp_main.txt"
    _write_org_xls(org, [{"Path": p1, "DeviceId": "SN001", "CausedBy": "ShadowCurrentSwt"}])
    _write_mapping_json(org, [{"sheet": "aeeexp", "row": 2, "path": p1, "mapped": True, "dle_id": str(dle1), "occurrence_key": "occ-cur-shadow"}])
    db.scan_rounds.append(
        _round(round_id=5, plan_run_id=604, round_no=5, kind="PERIODIC", status="CLOSED", closed_at=t0 + timedelta(hours=1), units=[_received_unit("host-a", org)])
    )

    pre_default = run_handoff_preflight(db, plan_run_ids=[604], platform="mtk", snapshot_cutoff=t0 + timedelta(hours=2), storage_root=str(storage))
    assert pre_default["gates"]["coverage_complete"] is False
    assert pre_default["runs"][0]["snapshot_source"] == "none"

    pre_shadow = run_handoff_preflight(
        db, plan_run_ids=[604], platform="mtk", snapshot_cutoff=t0 + timedelta(hours=2),
        allow_periodic_snapshot=True, storage_root=str(storage),
    )
    assert pre_shadow["gates"]["coverage_complete"] is True
    assert pre_shadow["runs"][0]["snapshot_source"] == "periodic"
    assert pre_shadow["runs"][0]["snapshot_round_no"] == 5
    assert pre_shadow["identity_gate"]["unique_events"] == 1
    assert any("CURRENT" in w and "PERIODIC" in w for w in pre_shadow["gates"]["warnings"])
