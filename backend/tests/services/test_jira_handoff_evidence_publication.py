"""B8 ↔ B11 接缝回归测试：从 EvidencePublication(VERIFIED) 定位代表证据并优先选中心已有代表。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import xlrd

from backend.models.device_log_event import DeviceLogEvent
from backend.models.host import Device, Host
from backend.models.issue_fact import EvidencePublication, PartitionMode, ScanRound
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.jira_handoff_builder import (
    create_handoff_bundle,
    run_handoff_preflight,
)
from backend.services.jira_handoff_export import export_handoff_bundle
from backend.services.jira_handoff_identity import collect_handoff_identity
from backend.tests.services.test_jira_handoff_b11_u1 import (
    _create_stub_dedup_org_tool,
    _setup_base_db,
    _write_mapping_json,
    _write_org_xls,
)


def _closed_final_round(
    *,
    round_id: int,
    plan_run_id: int,
    host_id: str,
    org_path: Path,
    closed_at: datetime,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=round_id,
        plan_run_id=plan_run_id,
        platform="mtk",
        round_no=1,
        kind="FINAL",
        status="CLOSED",
        closed_at=closed_at,
        expected_set=[
            {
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
        ],
    )


def test_verified_evidence_publication_resolves_location_when_dle_remote_path_is_none(tmp_path: Path):
    """DEDUP_FIRST 非溢出代表 DLE.remote_path 为空时，必须从 VERIFIED EvidencePublication 解析 evidence/ 路径。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=501, hosts=("host-a",), started_at=t0)
    db.partition_modes.append(SimpleNamespace(plan_run_id=501, platform="mtk", mode="DEDUP_FIRST"))

    d_verified, d_pending, d_failed = uuid4(), uuid4(), uuid4()
    db.dles.extend([
        SimpleNamespace(
            id=d_verified, serial="SN001", platform="mtk", plan_run_id=501, host_id="host-a",
            occurrence_key="occ-verified", detected_at=t0 + timedelta(minutes=10),
            local_path="/hdd/MLD_16_261216V100_1216_MonkeyAEEinfo/SN001/aee_exp/db.01.SWT",
            remote_path=None,
        ),
        SimpleNamespace(
            id=d_pending, serial="SN001", platform="mtk", plan_run_id=501, host_id="host-a",
            occurrence_key="occ-pending", detected_at=t0 + timedelta(minutes=15),
            local_path="/hdd/MLD_16_261216V100_1216_MonkeyAEEinfo/SN001/aee_exp/db.02.NE",
            remote_path=None,
        ),
        SimpleNamespace(
            id=d_failed, serial="SN001", platform="mtk", plan_run_id=501, host_id="host-a",
            occurrence_key="occ-failed", detected_at=t0 + timedelta(minutes=20),
            local_path="/hdd/MLD_16_261216V100_1216_MonkeyAEEinfo/SN001/aee_exp/db.03.JE",
            remote_path="devices/501/SN001/db.03.JE",
        ),
    ])

    verified_rel = "evidence/501_MLD_16_261216V100_1216_MonkeyAEEinfo/SN001/db.01.SWT"
    db.evidence_publications.extend([
        SimpleNamespace(
            id=1, plan_run_id=501, platform="mtk", dle_id=d_verified,
            state="VERIFIED", destination_rel_path=verified_rel,
        ),
        SimpleNamespace(
            id=2, plan_run_id=501, platform="mtk", dle_id=d_pending,
            state="PENDING", destination_rel_path="evidence/501_MLD/SN001/db.02.NE",
        ),
        SimpleNamespace(
            id=3, plan_run_id=501, platform="mtk", dle_id=d_failed,
            state="FAILED", destination_rel_path="evidence/501_MLD/SN001/db.03.JE",
        ),
    ])

    org = storage / "dedup" / "501" / "_rounds" / "10" / "mtk" / "host-a_org.xls"
    rows = [
        {"Path": "/s/SN001/aee_exp/db.01.SWT/d.DEC/__exp_main.txt", "DeviceId": "SN001", "CausedBy": "CrashVerified"},
        {"Path": "/s/SN001/aee_exp/db.02.NE/d.DEC/__exp_main.txt", "DeviceId": "SN001", "CausedBy": "CrashPending"},
        {"Path": "/s/SN001/aee_exp/db.03.JE/d.DEC/__exp_main.txt", "DeviceId": "SN001", "CausedBy": "CrashFailed"},
    ]
    _write_org_xls(org, rows)
    _write_mapping_json(org, [
        {"sheet": "aeeexp", "row": 2, "path": rows[0]["Path"], "mapped": True, "dle_id": str(d_verified), "occurrence_key": "occ-verified"},
        {"sheet": "aeeexp", "row": 3, "path": rows[1]["Path"], "mapped": True, "dle_id": str(d_pending), "occurrence_key": "occ-pending"},
        {"sheet": "aeeexp", "row": 4, "path": rows[2]["Path"], "mapped": True, "dle_id": str(d_failed), "occurrence_key": "occ-failed"},
    ])
    db.scan_rounds.append(
        _closed_final_round(round_id=10, plan_run_id=501, host_id="host-a", org_path=org, closed_at=t0 + timedelta(hours=1))
    )

    col = collect_handoff_identity(
        db, plan_run_ids=[501], platform="mtk", snapshot_cutoff=t0 + timedelta(hours=2), storage_root=str(storage),
    )
    by_occ = {ev.occurrence_key: ev for ev in col.events}
    assert by_occ["occ-verified"].evidence_tier == "evidence"
    assert by_occ["occ-verified"].evidence_location == verified_rel
    # 未校验/失败的发布记录不得被当成中心可用证据
    assert by_occ["occ-pending"].evidence_tier == "local"
    assert by_occ["occ-pending"].evidence_location == "/hdd/MLD_16_261216V100_1216_MonkeyAEEinfo/SN001/aee_exp/db.02.NE"
    assert by_occ["occ-failed"].evidence_tier == "devices"
    assert by_occ["occ-failed"].evidence_location == "devices/501/SN001/db.03.JE"


def test_group_representative_prefers_verified_evidence_and_exports_end_to_end(tmp_path: Path, monkeypatch):
    """同组 2 次发生中仅第 2 条由 B8 上传至 evidence/ 且工具 rep_row 选第 1 条（local）时，
    A 段必须改选中心已有 evidence/ 成员，B 段零 aee_extract 补解直接导出到 15.4。"""
    storage = tmp_path / "center"
    export_root = tmp_path / "export_15_4"
    export_root.mkdir()
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=502, hosts=("host-a",), started_at=t0)
    db.partition_modes.append(SimpleNamespace(plan_run_id=502, platform="mtk", mode="DEDUP_FIRST"))

    d_local, d_published = uuid4(), uuid4()
    db.dles.extend([
        SimpleNamespace(
            id=d_local, serial="SN001", platform="mtk", plan_run_id=502, host_id="host-a",
            occurrence_key="occ-same-1", detected_at=t0 + timedelta(minutes=10),
            local_path="/hdd/MLD_16_261216V100_1216_MonkeyAEEinfo/SN001/aee_exp/db.01.SWT",
            remote_path=None,
        ),
        SimpleNamespace(
            id=d_published, serial="SN001", platform="mtk", plan_run_id=502, host_id="host-a",
            occurrence_key="occ-same-2", detected_at=t0 + timedelta(minutes=20),
            local_path="/hdd/MLD_16_261216V100_1216_MonkeyAEEinfo/SN001/aee_exp/db.02.SWT",
            remote_path=None,
        ),
    ])

    pub_rel = "evidence/502_MLD_16_261216V100_1216_MonkeyAEEinfo/SN001/db.02.SWT"
    ev_dir = storage / pub_rel
    dec_dir = ev_dir / "db.02.SWT.dbg.DEC"
    dec_dir.mkdir(parents=True)
    (ev_dir / "db.02.SWT.dbg").write_bytes(b"fake-dbg-payload")
    (dec_dir / "__exp_main.txt").write_text("Exception Class: SWT\n", encoding="utf-8")

    db.evidence_publications.append(
        SimpleNamespace(
            id=11, plan_run_id=502, platform="mtk", dle_id=d_published,
            state="VERIFIED", destination_rel_path=pub_rel,
        )
    )

    org = storage / "dedup" / "502" / "_rounds" / "20" / "mtk" / "host-a_org.xls"
    rows = [
        {"Path": "/s/SN001/aee_exp/db.01.SWT/d.DEC/__exp_main.txt", "DeviceId": "SN001", "ExpTime": "2026-12-16 18:10:00", "CausedBy": "SharedSystemServerSwt"},
        {"Path": "/s/SN001/aee_exp/db.02.SWT/d.DEC/__exp_main.txt", "DeviceId": "SN001", "ExpTime": "2026-12-16 18:20:00", "CausedBy": "SharedSystemServerSwt"},
    ]
    _write_org_xls(org, rows)
    _write_mapping_json(org, [
        {"sheet": "aeeexp", "row": 2, "path": rows[0]["Path"], "mapped": True, "dle_id": str(d_local), "occurrence_key": "occ-same-1"},
        {"sheet": "aeeexp", "row": 3, "path": rows[1]["Path"], "mapped": True, "dle_id": str(d_published), "occurrence_key": "occ-same-2"},
    ])
    db.scan_rounds.append(
        _closed_final_round(round_id=20, plan_run_id=502, host_id="host-a", org_path=org, closed_at=t0 + timedelta(hours=1))
    )

    tool = _create_stub_dedup_org_tool(tmp_path)
    pre = run_handoff_preflight(
        db, plan_run_ids=[502], platform="mtk", snapshot_cutoff=t0 + timedelta(hours=2), storage_root=str(storage),
    )
    assert pre["gates"]["coverage_complete"] is True

    manifest = create_handoff_bundle(
        db,
        plan_run_ids=[502],
        platform="mtk",
        snapshot_cutoff=t0 + timedelta(hours=2),
        storage_root=str(storage),
        scan_tool=tool,
    )
    issues = manifest["builds"][0]["issues"]
    assert len(issues) == 1
    assert issues[0]["count"] == 2
    rep = issues[0]["representative"]
    assert rep["dle_id"] == str(d_published)
    assert rep["entry"] == "db.02.SWT"
    assert rep["evidence_tier"] == "evidence"
    assert rep["evidence_location"] == pub_rel

    # B 段导出：已带 B11-U4 .DEC，禁止触发任何控制面 aee_extract
    import backend.services.jira_handoff_export as export_mod

    def _forbid_extract(*_args, **_kwargs):
        raise AssertionError("aee_extract must not be called when EvidencePublication already contains .DEC")

    monkeypatch.setattr(export_mod, "_EXTRACT_HOOK", _forbid_extract)
    receipt = export_handoff_bundle(
        db,
        manifest["handoff_id"],
        manifest_sha256=manifest["manifest_sha256"],
        builds=[
            {
                "build": manifest["builds"][0]["build"],
                "target_folder_name": "MLD_502_MonkeyAEEinfo",
                "merge_strategy": "create_new",
            }
        ],
        storage_root=str(storage),
        export_root=str(export_root),
        vendor_prefix="/home/jxtinno/sonic_tinno",
    )
    assert receipt["status"] == "EXPORTED"
    exported_exp = export_root / "MLD_502_MonkeyAEEinfo" / "SN001" / "aee_exp" / "db.02.SWT" / "db.02.SWT.dbg.DEC" / "__exp_main.txt"
    assert exported_exp.is_file()
    final_xls = export_root / "MLD_502_MonkeyAEEinfo" / receipt["builds"][0]["final_xls"]["filename"]
    book = xlrd.open_workbook(str(final_xls))
    sheet = book.sheet_by_name("aeeexp")
    assert sheet.nrows == 2
    assert sheet.cell_value(1, 1) == "/home/jxtinno/sonic_tinno/MLD_502_MonkeyAEEinfo/SN001/aee_exp/db.02.SWT/db.02.SWT.dbg.DEC/__exp_main.txt"
    assert int(sheet.cell_value(1, 11)) == 2


def test_mixed_baseline_group_never_picks_baseline_over_current_and_prefers_verified_current(tmp_path: Path):
    """mixed 问题仅在 current 成员内择优：优先带 VERIFIED EvidencePublication 的 current 成员，绝不选 baseline。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=503, hosts=("host-a",), started_at=t0)
    db.partition_modes.append(SimpleNamespace(plan_run_id=503, platform="mtk", mode="DEDUP_FIRST"))

    d_base, d_cur_local, d_cur_pub = uuid4(), uuid4(), uuid4()
    db.dles.extend([
        SimpleNamespace(
            id=d_base, serial="SN001", platform="mtk", plan_run_id=503, host_id="host-a",
            occurrence_key="occ-base", detected_at=t0 - timedelta(hours=3),
            local_path="/hdd/SN001/aee_exp/db.00.BASE", remote_path=None,
        ),
        SimpleNamespace(
            id=d_cur_local, serial="SN001", platform="mtk", plan_run_id=503, host_id="host-a",
            occurrence_key="occ-cur-local", detected_at=t0 + timedelta(minutes=10),
            local_path="/hdd/SN001/aee_exp/db.01.CUR", remote_path=None,
        ),
        SimpleNamespace(
            id=d_cur_pub, serial="SN001", platform="mtk", plan_run_id=503, host_id="host-a",
            occurrence_key="occ-cur-pub", detected_at=t0 + timedelta(minutes=30),
            local_path="/hdd/SN001/aee_exp/db.02.CUR", remote_path=None,
        ),
    ])
    pub_rel = "evidence/503_MLD_MonkeyAEEinfo/SN001/db.02.CUR"
    db.evidence_publications.extend([
        SimpleNamespace(
            id=21, plan_run_id=503, platform="mtk", dle_id=d_base,
            state="VERIFIED", destination_rel_path="evidence/503_MLD_MonkeyAEEinfo/SN001/db.00.BASE",
        ),
        SimpleNamespace(
            id=22, plan_run_id=503, platform="mtk", dle_id=d_cur_pub,
            state="VERIFIED", destination_rel_path=pub_rel,
        ),
    ])

    org = storage / "dedup" / "503" / "_rounds" / "30" / "mtk" / "host-a_org.xls"
    rows = [
        {"Path": "/s/SN001/aee_exp/db.00.BASE/d.DEC/__exp_main.txt", "DeviceId": "SN001", "ExpTime": "2026-12-16 15:00:00", "CausedBy": "MixedCrash"},
        {"Path": "/s/SN001/aee_exp/db.01.CUR/d.DEC/__exp_main.txt", "DeviceId": "SN001", "ExpTime": "2026-12-16 18:10:00", "CausedBy": "MixedCrash"},
        {"Path": "/s/SN001/aee_exp/db.02.CUR/d.DEC/__exp_main.txt", "DeviceId": "SN001", "ExpTime": "2026-12-16 18:30:00", "CausedBy": "MixedCrash"},
    ]
    _write_org_xls(org, rows)
    _write_mapping_json(org, [
        {"sheet": "aeeexp", "row": 2, "path": rows[0]["Path"], "mapped": True, "dle_id": str(d_base), "occurrence_key": "occ-base"},
        {"sheet": "aeeexp", "row": 3, "path": rows[1]["Path"], "mapped": True, "dle_id": str(d_cur_local), "occurrence_key": "occ-cur-local"},
        {"sheet": "aeeexp", "row": 4, "path": rows[2]["Path"], "mapped": True, "dle_id": str(d_cur_pub), "occurrence_key": "occ-cur-pub"},
    ])
    db.scan_rounds.append(
        _closed_final_round(round_id=30, plan_run_id=503, host_id="host-a", org_path=org, closed_at=t0 + timedelta(hours=1))
    )

    manifest = create_handoff_bundle(
        db,
        plan_run_ids=[503],
        platform="mtk",
        snapshot_cutoff=t0 + timedelta(hours=2),
        storage_root=str(storage),
        scan_tool=_create_stub_dedup_org_tool(tmp_path),
    )
    issue = manifest["builds"][0]["issues"][0]
    assert issue["baseline_class"] == "mixed"
    assert issue["representative"]["entry"] == "db.02.CUR"
    assert issue["representative"]["evidence_location"] == pub_rel


def test_real_postgres_evidence_publication_lookup(db_session, tmp_path: Path):
    """隔离 PostgreSQL 实库集成校验：真实 ORM EvidencePublication 行被 collect_handoff_identity 正确关联。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    host_id = f"h-pub-{uuid4().hex[:8]}"
    addr = f"192.0.2.{uuid4().int % 200 + 10}"
    db_session.add(Host(id=host_id, hostname=host_id, name=host_id, ip_address=addr, ip=addr, status="ONLINE"))
    plan = Plan(name=f"plan-b8-b11-{uuid4().hex[:8]}", created_by="pytest")
    db_session.add(plan)
    db_session.flush()
    run = PlanRun(
        plan_id=plan.id,
        status="SUCCESS",
        plan_snapshot={},
        run_type="MANUAL",
        triggered_by="pytest",
        build_version="V200",
        started_at=t0,
        ended_at=t0 + timedelta(hours=2),
    )
    db_session.add(run)
    db_session.flush()
    dev = Device(
        serial=f"SNPUB{uuid4().hex[:6]}", host_id=host_id, platform="MTK",
        status="ONLINE", model="X6851", product="X6851", build_display_id="V200", tags=[],
    )
    db_session.add(dev)
    db_session.flush()
    job = JobInstance(
        plan_run_id=run.id, plan_id=plan.id, device_id=dev.id,
        host_id=host_id, status="COMPLETED", pipeline_def={},
    )
    db_session.add(job)
    db_session.flush()
    db_session.add(PartitionMode(plan_run_id=run.id, platform="mtk", mode="DEDUP_FIRST"))
    dle = DeviceLogEvent(
        plan_run_id=run.id,
        host_id=host_id,
        job_id=job.id,
        serial=dev.serial,
        platform="mtk",
        event_type="SWT",
        occurrence_key=f"occ-pg-{uuid4().hex[:8]}",
        local_path=f"/hdd/X6851_16_261216V200_1216_MonkeyAEEinfo/{dev.serial}/aee_exp/db.01.SWT",
        remote_path=None,
        state="ARCHIVED",
        detected_at=t0 + timedelta(minutes=15),
    )
    db_session.add(dle)
    db_session.flush()

    pub_rel = f"evidence/{run.id}_X6851_16_261216V200_1216_MonkeyAEEinfo/{dev.serial}/db.01.SWT"
    db_session.add(
        EvidencePublication(
            plan_run_id=run.id,
            platform="mtk",
            dle_id=dle.id,
            root_plan_run_id=run.id,
            source_kind="LOCAL",
            source_path=dle.local_path,
            collection_folder="X6851_16_261216V200_1216_MonkeyAEEinfo",
            naming_rule_version="aee-folder-name/v1",
            destination_rel_path=pub_rel,
            state="VERIFIED",
            verified_at=t0 + timedelta(minutes=30),
            executor_host_id=host_id,
        )
    )

    org = storage / "dedup" / str(run.id) / "_rounds" / "1" / "mtk" / f"{host_id}_org.xls"
    row_path = f"/s/{dev.serial}/aee_exp/db.01.SWT/d.DEC/__exp_main.txt"
    _write_org_xls(org, [{"Path": row_path, "DeviceId": dev.serial, "CausedBy": "PgVerifiedSwt"}])
    _write_mapping_json(
        org,
        [{"sheet": "aeeexp", "row": 2, "path": row_path, "mapped": True, "dle_id": str(dle.id), "occurrence_key": dle.occurrence_key}],
    )
    db_session.add(
        ScanRound(
            plan_run_id=run.id,
            platform="mtk",
            round_no=1,
            kind="FINAL",
            status="CLOSED",
            closed_at=t0 + timedelta(hours=1),
            input_cutoff_at=t0 + timedelta(hours=2),
            expected_set=[
                {
                    "host_id": host_id,
                    "platform": "mtk",
                    "expected": True,
                    "coverage": "RECEIVED",
                    "reports": [
                        {
                            "storage_uri": str(org),
                            "mapping_uri": str(org) + ".mapping.json",
                            "empty_receipt": False,
                        }
                    ],
                }
            ],
        )
    )
    db_session.commit()

    col = collect_handoff_identity(
        db_session,
        plan_run_ids=[run.id],
        platform="mtk",
        snapshot_cutoff=t0 + timedelta(hours=2),
        storage_root=str(storage),
    )
    assert col.coverage_complete is True
    assert len(col.events) == 1
    assert col.events[0].evidence_tier == "evidence"
    assert col.events[0].evidence_location == pub_rel
