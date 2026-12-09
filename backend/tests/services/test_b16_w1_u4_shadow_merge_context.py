"""B16 W1-U4：shadow_merge 新首见 IssueOccurrence 可空 4 列上下文与不可变性测试。

覆盖 ADR-0056 D1/D6、ADR-0062 I1、ADR-0045 与 ADR-0072 D2.2：
1. 单次事件风险评级（S / B / None，无默认 B 降级、无短词误命中）；
2. 新首见 IssueOccurrence 仅在输入可证明时落盘 project_key / specialty_key / build_version / risk_level；
3. 混 Build、缺失归属、显式冻结 specialty_key=None、无风险规则时合法落 NULL（绝不回读活表 Device/Plan）；
4. 同 occurrence_key 跨轮次/跨 PlanRun 重放时绝不改写或回填原行（含历史 NULL 行）；
5. 无 occurrence_key（fail-open）按 dle_id 复用，不重复新建发生行。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
import xlwt
from sqlalchemy import select

from backend.agent.contracts.aee_metadata import parse_exp_main_summary
from backend.models.device_log_event import DeviceLogEvent
from backend.models.host import Device
from backend.models.issue_fact import IssueOccurrence
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.project import Specialty, TestProject
from backend.models.project_model import ProjectModel
from backend.services import issue_fact_store as facts
from backend.services.report_service import classify_single_event_risk_level
from backend.services.shadow_merge import merge_round


def _fixture_report_with_exp_class(tmp_path: Path, *, exp_class: str, serial: str = "SN1"):
    path = tmp_path / "Result_test_org.xls"
    book = xlwt.Workbook()
    sheet = book.add_sheet("aeeexp")
    headers = [
        "Id", "Path", "Version", "ExpClass", "ExpType", "Time", "Package",
        "Detail", "CausedBy", "X", "Y", "Count", "Z", "DeviceId", "W",
    ]
    for i, v in enumerate(headers):
        sheet.write(0, i, v)
    row_vals = [0, "/event/db.dbg", "", exp_class, "", "", "com.a", "", "raw", "", "", 1, "", serial, ""]
    for i, v in enumerate(row_vals):
        sheet.write(1, i, v)
    book.save(str(path))

    sidecar = {
        "schema": "stp.scan_membership",
        "schema_version": "1.0",
        "meta": {"reports": {"org_xls": {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}},
        "rows": [{"org_row": 1, "path": "/event/db.dbg", "branch": "similarity", "group": "g1"}],
        "groups": [{
            "group": "g1",
            "representative_row": 1,
            "member_rows": [1],
            "representative_signature": {
                "exp_class": exp_class,
                "package": "com.a",
                "caused_by": "raw",
                "caused_by_norm": "raw",
            },
        }],
    }
    mp, sp = tmp_path / "mapping.json", tmp_path / "members.json"
    mp.write_text(json.dumps({"rows": [{"sheet": "aeeexp", "row": 2, "path": "/event/db.dbg", "mapped": False}]}))
    sp.write_text(json.dumps(sidecar))
    return {"storage_uri": str(path), "mapping_uri": str(mp), "membership_uri": str(sp), "host_id": "h"}


def _prepare_closed_round(
    db,
    tmp_path: Path,
    sample_host,
    *,
    plan_run: PlanRun,
    round_no: int = 1,
    exp_class: str = "JE",
    dle: DeviceLogEvent | None = None,
    occurrence_key: str | None = None,
    dle_job_id: int | None = None,
    dle_event_type: str = "JE",
    dle_event_subtype: str | None = None,
    serial: str = "SN1",
):
    root = tmp_path / f"r{plan_run.id}_{round_no}_{uuid4().hex[:6]}"
    root.mkdir(parents=True)
    ref = _fixture_report_with_exp_class(root, exp_class=exp_class, serial=serial)
    if dle is None:
        dle = DeviceLogEvent(
            id=uuid4(),
            serial=serial,
            platform="MTK",
            event_type=dle_event_type,
            event_subtype=dle_event_subtype,
            state="LOCAL",
            local_path="/event",
            host_id=sample_host.id,
            plan_run_id=plan_run.id,
            job_id=dle_job_id,
            occurrence_key=occurrence_key,
            detected_at=datetime.now(timezone.utc),
        )
        db.add(dle)
        db.flush()
    ref["host_id"] = sample_host.id
    Path(ref["mapping_uri"]).write_text(
        json.dumps({
            "rows": [{
                "sheet": "aeeexp",
                "row": 2,
                "path": "/event/db.dbg",
                "mapped": True,
                "dle_id": str(dle.id),
                "occurrence_key": occurrence_key,
                "source": "local",
                "evidence": {"dblog": True, "mobilelog": True, "bugreport": True},
            }],
        })
    )
    row = facts.record_scan_round(
        db,
        plan_run_id=plan_run.id,
        platform="mtk",
        round_no=round_no,
        kind="PERIODIC",
        input_cutoff_at=datetime.now(timezone.utc),
        expected_set=[{
            "host_id": sample_host.id,
            "platform": "mtk",
            "coverage": "RECEIVED",
            "reports": [ref],
        }],
    )
    facts.set_scan_round_status(db, round_id=row.id, status="CLOSED")
    return row, dle


def _match_all_same(req):
    return {
        "schema": "stp.issue_match_result",
        "schema_version": "1.0",
        "results": [
            {
                "ref": r["ref"],
                "matched_issue_id": req["existing"][0]["issue_id"] if req["existing"] else None,
                "new_group": None if req["existing"] else "n1",
                "branch": "similarity",
            }
            for r in req["rows"]
        ],
    }


def _ensure_specialty(db, key: str, display_name: str, sort_order: int = 10) -> Specialty:
    existing = db.execute(select(Specialty).where(Specialty.key == key)).scalar_one_or_none()
    if existing is not None:
        return existing
    spec = Specialty(key=key, display_name=display_name, sort_order=sort_order)
    db.add(spec)
    db.flush()
    return spec


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("SWT", "S"),
        ("HWT", "S"),
        ("Kernel (KE)", "S"),
        ("KE", "S"),
        ("Fatal NE", "S"),
        ("Fatal JE", "S"),
        ("Hardware Reboot", "S"),
        ("HW Reboot", "S"),
        ("HANG", "S"),
        ("HANG_DETECT", "S"),
        ("JE", "B"),
        ("Java (JE)", "B"),
        ("NE", "B"),
        ("Native (NE)", "B"),
        ("ANR", "B"),
        ("Kernel API Dump", "B"),
        ("None", None),
        ("UNKNOWN", None),
        ("CRASH", None),
        ("AEE", None),
        ("VENDOR_AEE", None),
        ("其他", None),
        ("GENERIC_ENGINE", None),
        ("KERNEL_OTHER", None),
        ("Modem EE", None),
        ("", None),
        (None, None),
    ],
)
def test_classify_single_event_risk_level_respects_adr0045_null_and_boundaries(label, expected):
    assert classify_single_event_risk_level(label) == expected


def test_new_first_seen_occurrence_records_all_four_provable_columns(
    db_session, sample_host, tmp_path
):
    proj = TestProject(project_key="u4-proj-a", display_name="U4 A", source="USER")
    monkey = _ensure_specialty(db_session, "monkey", "Monkey", 10)
    db_session.add(proj)
    db_session.flush()

    dev = Device(serial="U4SN001", host_id=sample_host.id, build_display_id="LIVE-DRIFT")
    plan = Plan(name=f"u4-plan-{uuid4()}", project_id=proj.id, specialty_id=monkey.id, created_by="pytest")
    db_session.add_all([dev, plan])
    db_session.flush()

    run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "monkey"}},
        run_context={"device_builds": {str(dev.id): "BUILD-100"}},
        build_version="BUILD-100",
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db_session.add(run)
    db_session.flush()

    r1, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run,
        round_no=1,
        exp_class="SWT",
        occurrence_key="1" * 64,
        dle_event_type="SWT",
        serial=dev.serial,
    )
    r2, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run,
        round_no=2,
        exp_class="JE",
        occurrence_key="2" * 64,
        dle_event_type="JE",
        serial=dev.serial,
    )
    assert merge_round(db_session, r1.id, matcher=_match_all_same).merge_status == "OK"
    assert merge_round(db_session, r2.id, matcher=_match_all_same).merge_status == "OK"

    occ_swt = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == "1" * 64)
    ).scalar_one()
    assert occ_swt.project_key == "u4-proj-a"
    assert occ_swt.specialty_key == "monkey"
    assert occ_swt.build_version == "BUILD-100"
    assert occ_swt.risk_level == "S"

    occ_je = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == "2" * 64)
    ).scalar_one()
    assert occ_je.project_key == "u4-proj-a"
    assert occ_je.specialty_key == "monkey"
    assert occ_je.build_version == "BUILD-100"
    assert occ_je.risk_level == "B"


def test_mixed_build_resolves_per_device_when_job_linked_and_null_when_unprovable(
    db_session, sample_host, tmp_path
):
    proj = TestProject(project_key="u4-proj-mix", display_name="U4 Mix", source="USER")
    db_session.add(proj)
    dev1 = Device(serial="U4MIX1", host_id=sample_host.id, build_display_id="LIVE-X")
    dev2 = Device(serial="U4MIX2", host_id=sample_host.id, build_display_id="LIVE-Y")
    plan = Plan(name=f"u4-mix-{uuid4()}", project_id=proj.id, created_by="pytest")
    db_session.add_all([dev1, dev2, plan])
    db_session.flush()

    mixed_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "mtbf"}},
        run_context={"device_builds": {str(dev1.id): "BUILD-A", str(dev2.id): "BUILD-B"}},
        build_version=None,
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db_session.add(mixed_run)
    db_session.flush()

    job1 = JobInstance(
        plan_run_id=mixed_run.id,
        plan_id=plan.id,
        device_id=dev1.id,
        host_id=sample_host.id,
        status="RUNNING",
        pipeline_def={"lifecycle": {}},
    )
    db_session.add(job1)
    db_session.flush()

    # 1) 关联 job1 → 可证明归属 dev1 的冻结 BUILD-A
    r_linked, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=mixed_run,
        round_no=1,
        exp_class="NE",
        occurrence_key="3" * 64,
        dle_job_id=job1.id,
        dle_event_type="NE",
        serial=dev1.serial,
    )
    # 2) 无 job_id 的混 Build 发生 → 无法证明具体设备 build，合法写 NULL
    r_unlinked, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=mixed_run,
        round_no=2,
        exp_class="NE",
        occurrence_key="4" * 64,
        dle_job_id=None,
        dle_event_type="NE",
        serial=dev2.serial,
    )
    assert merge_round(db_session, r_linked.id, matcher=_match_all_same).merge_status == "OK"
    assert merge_round(db_session, r_unlinked.id, matcher=_match_all_same).merge_status == "OK"

    occ_linked = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == "3" * 64)
    ).scalar_one()
    occ_unlinked = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == "4" * 64)
    ).scalar_one()
    assert occ_linked.build_version == "BUILD-A"
    assert occ_unlinked.build_version is None

    # 3) 部分设备缺 build（dev1=BUILD-A, dev2=None, plan_run.build_version=BUILD-A）：
    # dev2 关联 job 不得窃取 dev1 的 BUILD-A；无 job_id 亦不得假设为 BUILD-A。
    partial_run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "mtbf"}},
        run_context={"device_builds": {str(dev1.id): "BUILD-A", str(dev2.id): None}},
        build_version="BUILD-A",
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db_session.add(partial_run)
    db_session.flush()
    job2 = JobInstance(
        plan_run_id=partial_run.id,
        plan_id=plan.id,
        device_id=dev2.id,
        host_id=sample_host.id,
        status="RUNNING",
        pipeline_def={"lifecycle": {}},
    )
    db_session.add(job2)
    db_session.flush()

    r_dev2, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=partial_run,
        round_no=1,
        exp_class="ANR",
        occurrence_key="5" * 64,
        dle_job_id=job2.id,
        dle_event_type="ANR",
        serial=dev2.serial,
    )
    r_nojob, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=partial_run,
        round_no=2,
        exp_class="ANR",
        occurrence_key="6" * 64,
        dle_job_id=None,
        dle_event_type="ANR",
        serial=dev1.serial,
    )
    assert merge_round(db_session, r_dev2.id, matcher=_match_all_same).merge_status == "OK"
    assert merge_round(db_session, r_nojob.id, matcher=_match_all_same).merge_status == "OK"

    assert db_session.execute(
        select(IssueOccurrence.build_version).where(IssueOccurrence.occurrence_key == "5" * 64)
    ).scalar_one() is None
    assert db_session.execute(
        select(IssueOccurrence.build_version).where(IssueOccurrence.occurrence_key == "6" * 64)
    ).scalar_one() is None


def test_missing_context_explicit_null_specialty_and_unratable_risk_legally_write_null(
    db_session, sample_host, tmp_path
):
    proj = TestProject(project_key="u4-live-proj", display_name="Live Proj", source="USER")
    monkey = _ensure_specialty(db_session, "monkey", "Monkey", 10)
    db_session.add(proj)
    db_session.flush()

    # 活表设备归属 proj 且有 build_display_id，活表 Plan 有 specialty=monkey，
    # 但 PlanRun 冻结为 project_id=None、build_version=None、plan.specialty_key=None。
    dev = Device(
        serial="U4NULL1",
        model="U4ModelNull",
        host_id=sample_host.id,
        build_display_id="LIVE-BUILD-SHOULD-NOT-LEAK",
    )
    db_session.add_all([
        dev,
        ProjectModel(project_id=proj.id, match_value="U4ModelNull", is_active=True),
    ])
    plan = Plan(name=f"u4-null-{uuid4()}", project_id=None, specialty_id=monkey.id, created_by="pytest")
    db_session.add(plan)
    db_session.flush()

    run = PlanRun(
        plan_id=plan.id,
        project_id=None,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": None}},
        run_context={},
        build_version=None,
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db_session.add(run)
    db_session.flush()

    r1, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run,
        round_no=1,
        exp_class="UNKNOWN",
        occurrence_key="7" * 64,
        dle_event_type="AEE",
        dle_event_subtype="其他",
        serial=dev.serial,
    )
    # 具体但无风险规则的 exp_class（Modem EE）且 DLE 亦无可判定风险标签 → 合法写 NULL
    r2, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run,
        round_no=2,
        exp_class="Modem EE",
        occurrence_key="8" * 64,
        dle_event_type="Modem EE",
        serial=dev.serial,
    )
    assert merge_round(db_session, r1.id, matcher=_match_all_same).merge_status == "OK"
    assert merge_round(db_session, r2.id, matcher=_match_all_same).merge_status == "OK"

    occ1 = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == "7" * 64)
    ).scalar_one()
    assert occ1.project_key is None
    assert occ1.specialty_key is None
    assert occ1.build_version is None
    assert occ1.risk_level is None

    occ2 = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == "8" * 64)
    ).scalar_one()
    assert occ2.risk_level is None


def test_legacy_snapshot_missing_specialty_key_falls_back_to_plan_specialty(
    db_session, sample_host, tmp_path
):
    aging = _ensure_specialty(db_session, "aging-ddr", "Aging DDR", 60)
    plan = Plan(name=f"u4-legacy-{uuid4()}", project_id=None, specialty_id=aging.id, created_by="pytest")
    db_session.add(plan)
    db_session.flush()

    # 历史快照不含 specialty_key 键 → 允许回退活表 Plan.specialty_id
    run = PlanRun(
        plan_id=plan.id,
        project_id=None,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan.id}},
        run_context={},
        build_version="LEGACY-B1",
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db_session.add(run)
    db_session.flush()

    r1, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run,
        round_no=1,
        exp_class="UNKNOWN",
        occurrence_key="9" * 64,
        dle_event_type="Kernel (KE)",
    )
    assert merge_round(db_session, r1.id, matcher=_match_all_same).merge_status == "OK"

    occ = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == "9" * 64)
    ).scalar_one()
    assert occ.specialty_key == "aging-ddr"
    assert occ.build_version == "LEGACY-B1"
    assert occ.risk_level == "S"


def test_same_occurrence_key_replay_never_mutates_existing_row_or_backfills_nulls(
    db_session, sample_host, tmp_path
):
    """ADR-0056 D1 / ADR-0062 I1 停止条件红线：重放同 occurrence_key 绝不回填或改写原行。"""
    proj_rich = TestProject(project_key="u4-proj-rich", display_name="Rich", source="USER")
    monkey = _ensure_specialty(db_session, "monkey", "Monkey", 10)
    db_session.add(proj_rich)
    db_session.flush()

    plan_empty = Plan(name=f"u4-empty-{uuid4()}", project_id=None, specialty_id=None, created_by="pytest")
    plan_rich = Plan(name=f"u4-rich-{uuid4()}", project_id=proj_rich.id, specialty_id=monkey.id, created_by="pytest")
    db_session.add_all([plan_empty, plan_rich])
    db_session.flush()

    run_old = PlanRun(
        plan_id=plan_empty.id,
        project_id=None,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan_empty.id, "specialty_key": None}},
        run_context={},
        build_version=None,
        run_type="MANUAL",
        triggered_by="pytest",
    )
    run_new = PlanRun(
        plan_id=plan_rich.id,
        project_id=proj_rich.id,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan_rich.id, "specialty_key": "monkey"}},
        run_context={},
        build_version="BUILD-NEW",
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db_session.add_all([run_old, run_new])
    db_session.flush()

    shared_key = "a" * 64
    r1, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run_old,
        round_no=1,
        exp_class="UNKNOWN",
        occurrence_key=shared_key,
        dle_event_type="AEE",
    )
    assert merge_round(db_session, r1.id, matcher=_match_all_same).merge_status == "OK"

    occ_before = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == shared_key)
    ).scalar_one()
    assert (
        occ_before.project_key,
        occ_before.specialty_key,
        occ_before.build_version,
        occ_before.risk_level,
    ) == (None, None, None, None)

    # 后续新 PlanRun 携带完整 4 列上下文再次观察到同一个 occurrence_key
    r2, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run_new,
        round_no=1,
        exp_class="SWT",
        occurrence_key=shared_key,
        dle_event_type="SWT",
    )
    merged2 = merge_round(db_session, r2.id, matcher=_match_all_same)
    assert merged2.merge_status == "OK"
    assert merged2.merge_summary["new_occurrences"] == 0
    assert merged2.merge_summary["reused_occurrences"] == 1

    all_rows = db_session.scalars(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == shared_key)
    ).all()
    assert len(all_rows) == 1
    occ_after = all_rows[0]
    assert occ_after.id == occ_before.id
    assert occ_after.first_seen_plan_run_id == run_old.id
    # 历史四列 NULL 保持原样，绝不被新轮次上下文回填
    assert (
        occ_after.project_key,
        occ_after.specialty_key,
        occ_after.build_version,
        occ_after.risk_level,
    ) == (None, None, None, None)


def test_keyless_occurrence_reused_by_dle_without_duplicate_or_mutation(
    db_session, sample_host, tmp_path
):
    proj = TestProject(project_key="u4-keyless", display_name="Keyless", source="USER")
    db_session.add(proj)
    plan = Plan(name=f"u4-kl-{uuid4()}", project_id=proj.id, created_by="pytest")
    db_session.add(plan)
    db_session.flush()

    run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "sleep"}},
        run_context={},
        build_version="BUILD-KL1",
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db_session.add(run)
    db_session.flush()

    r1, dle = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run,
        round_no=1,
        exp_class="JE",
        occurrence_key=None,
        dle_event_type="JE",
    )
    assert merge_round(db_session, r1.id, matcher=_match_all_same).merge_status == "OK"

    # 同 DLE 第二轮再次被观察：必须复用原发生行，不得重复新建或改写原列
    r2, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run,
        round_no=2,
        exp_class="SWT",
        dle=dle,
        occurrence_key=None,
    )
    merged2 = merge_round(db_session, r2.id, matcher=_match_all_same)
    assert merged2.merge_status == "OK"
    assert merged2.merge_summary["new_occurrences"] == 0
    assert merged2.merge_summary["reused_occurrences"] == 1

    rows = db_session.scalars(
        select(IssueOccurrence).where(IssueOccurrence.first_seen_plan_run_id == run.id)
    ).all()
    assert len(rows) == 1
    assert rows[0].project_key == "u4-keyless"
    assert rows[0].specialty_key == "sleep"
    assert rows[0].build_version == "BUILD-KL1"
    assert rows[0].risk_level == "B"


def test_b1_unratable_vendor_exp_class_falls_through_to_aee_dle_subtype_hwt(
    db_session, sample_host, tmp_path
):
    """R1-B1 回归：厂商粗类 External (EE) 无法定级时必须继续检查 DLE event_subtype=HWT → S。"""
    entry_dir = tmp_path / "db.00.HWT"
    entry_dir.mkdir()
    (entry_dir / "__exp_main.txt").write_text(
        "Exception Class: External (EE)\nException Type: HWT\n",
        encoding="utf-8",
    )
    parsed = parse_exp_main_summary(entry_dir)
    assert parsed.get("event_subtype") == "HWT"

    proj = TestProject(project_key="u4-b1-hwt", display_name="U4 B1", source="USER")
    db_session.add(proj)
    plan = Plan(name=f"u4-b1-{uuid4()}", project_id=proj.id, created_by="pytest")
    db_session.add(plan)
    db_session.flush()

    run = PlanRun(
        plan_id=plan.id,
        project_id=proj.id,
        status="RUNNING",
        plan_snapshot={"plan": {"id": plan.id, "specialty_key": "monkey"}},
        run_context={},
        build_version="BUILD-B1",
        run_type="MANUAL",
        triggered_by="pytest",
    )
    db_session.add(run)
    db_session.flush()

    r1, _ = _prepare_closed_round(
        db_session,
        tmp_path,
        sample_host,
        plan_run=run,
        round_no=1,
        exp_class="External (EE)",
        occurrence_key="b" * 64,
        dle_event_type="AEE",
        dle_event_subtype=parsed["event_subtype"],
    )
    assert merge_round(db_session, r1.id, matcher=_match_all_same).merge_status == "OK"

    occ = db_session.execute(
        select(IssueOccurrence).where(IssueOccurrence.occurrence_key == "b" * 64)
    ).scalar_one()
    assert occ.risk_level == "S"
