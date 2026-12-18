"""B21-U5（#4529）：展锐（UNISOC）B11 双平台 A 段预检/冻结与 B 段 15.4 Yloginfo 导出测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
import xlrd
import xlwt

from backend.services.jira_handoff_builder import (
    JiraHandoffError,
    create_handoff_bundle,
    run_handoff_preflight,
)
from backend.services.jira_handoff_export import (
    HANDOFF_STATUS_EXPORTED,
    export_handoff_bundle,
    reset_export_runtime_state_for_tests,
    set_extract_hook_for_tests,
)
from backend.services.jira_handoff_identity import (
    FORM_COLUMNS,
    extract_serial_and_entry,
    suggest_target_folder_name,
)
from backend.tests.services.test_jira_handoff_b11_u1 import (
    FakeHandoffDB,
    _write_mapping_json,
)


def _write_unisoc_org_xls(path: Path, rows: list[dict[str, object]]) -> None:
    """写出真实 Scan-Result-GT 格式的展锐 *_org.xls（第 14 列为整数 DeviceCount，串号在 Detail/Path）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("aeeexp")
    for c_idx, name in enumerate(FORM_COLUMNS):
        ws.write(0, c_idx, name)
    for r_idx, row in enumerate(rows, start=1):
        vals = [
            row.get("Id", r_idx - 1),
            row.get("Path", ""),
            row.get("Version", "MLY-LX2-16-261126V361"),
            row.get("ExpTime", "2026-12-18 10:05:00"),
            row.get("ExpClass", "Assert"),
            row.get("ExpType", "ModemAssert"),
            row.get("CurProcess", "modem_ctrl"),
            row.get("Package", "com.sprd.modem"),
            row.get("Detail", ""),
            row.get("CausedBy", "Modem Assert @ cp0"),
            row.get("extraTag", ""),
            row.get("Count", 1),
            row.get("Activity", ""),
            row.get("DeviceCount", 1),
            row.get("Rom_Ram", "256G+8G"),
        ]
        for c_idx, val in enumerate(vals):
            ws.write(r_idx, c_idx, val)
    wb.save(str(path))


def _create_stub_unisoc_scan_result_gt(
    tmp_path: Path,
    *,
    version: str = "2.0.0",
    tool: str = "scan-result-gt",
    git_dirty: bool = False,
) -> dict[str, str]:
    """创建仿真 Scan-Result-GT@2.0.0 `-merge_files_list` 行为的离线测试工具。"""
    tool_dir = tmp_path / f"scan_result_gt_{uuid4().hex[:8]}"
    tool_dir.mkdir(parents=True, exist_ok=True)
    (tool_dir / "release.json").write_text(
        json.dumps(
            {
                "tool": tool,
                "version": version,
                "git_commit": "09811a7f8a4dd85d4f573f3507409cc0a723ef84",
                "git_dirty": git_dirty,
            }
        ),
        encoding="utf-8",
    )
    script = tool_dir / "scan_result.py"
    script.write_text(
        '''
import argparse
import hashlib
import json
from pathlib import Path
import xlrd
import xlwt

FORM_COLS = [
    "Id", "Path", "Version", "ExpTime", "ExpClass", "ExpType ",
    "CurProcess", "Package", "Detail", "CausedBy", "extraTag",
    "Count", "Activity", "DeviceCount", "Rom_Ram",
]

parser = argparse.ArgumentParser()
parser.add_argument("-merge_files_list", required=True)
parser.add_argument("-o", required=True)
args = parser.parse_args()

org_files = [
    line.strip()
    for line in Path(args.merge_files_list).read_text(encoding="utf-8").splitlines()
    if line.strip()
]
rows = []
for fpath in org_files:
    wb = xlrd.open_workbook(fpath)
    ws = wb.sheet_by_name("aeeexp")
    hdr = [str(v).strip().lower() for v in ws.row_values(0)]
    cmap = {h: i for i, h in enumerate(hdr)}
    for r in range(1, ws.nrows):
        vals = ws.row_values(r)
        def g(k):
            idx = cmap.get(k.lower())
            if idx is None or idx >= len(vals):
                return ""
            v = vals[idx]
            if isinstance(v, float) and v.is_integer():
                return str(int(v))
            return str(v).strip()
        rows.append({
            "Path": g("Path"),
            "Version": g("Version"),
            "ExpTime": g("ExpTime"),
            "ExpClass": g("ExpClass"),
            "ExpType": g("ExpType"),
            "CurProcess": g("CurProcess"),
            "Package": g("Package"),
            "Detail": g("Detail"),
            "CausedBy": g("CausedBy"),
            "extraTag": g("extraTag"),
            "Activity": g("Activity"),
            "DeviceId": g("DeviceId"),
            "Rom_Ram": g("Rom_Ram"),
        })

groups_by_fp = {}
group_order = []
for idx, r in enumerate(rows, start=1):
    fp = (r["ExpClass"], r["CausedBy"])
    if fp not in groups_by_fp:
        groups_by_fp[fp] = []
        group_order.append(fp)
    groups_by_fp[fp].append(idx)

out_dir = Path(args.o)
out_dir.mkdir(parents=True, exist_ok=True)
final_xls = out_dir / "Result_MergeFiles.xls"
wb = xlwt.Workbook(encoding="utf-8")
ws = wb.add_sheet("aeeexp")
for c, name in enumerate(FORM_COLS):
    ws.write(0, c, name)

members_rows = [None] * len(rows)
members_groups = []
for g_idx, fp in enumerate(group_order, start=1):
    member_nums = groups_by_fp[fp]
    rep = rows[member_nums[0] - 1]
    dev_cnt = len({rows[n - 1]["DeviceId"] for n in member_nums if rows[n - 1]["DeviceId"]})
    vals = [
        g_idx - 1, rep["Path"], rep["Version"], rep["ExpTime"], rep["ExpClass"],
        rep["ExpType"], rep["CurProcess"], rep["Package"], rep["Detail"], rep["CausedBy"],
        rep["extraTag"], len(member_nums), rep["Activity"], max(1, dev_cnt), rep["Rom_Ram"],
    ]
    for c, v in enumerate(vals):
        ws.write(g_idx, c, v)
    branch = "singleton" if len(member_nums) == 1 else "similarity"
    for n in member_nums:
        members_rows[n - 1] = {
            "org_row": n,
            "path": rows[n - 1]["Path"],
            "branch": branch,
            "group": g_idx,
            "final_row": g_idx,
            "device_id": rows[n - 1]["DeviceId"],
        }
    members_groups.append({
        "group": g_idx,
        "final_row": g_idx,
        "representative_row": member_nums[0],
        "member_rows": member_nums,
    })

wb.save(str(final_xls))
final_sha = hashlib.sha256(final_xls.read_bytes()).hexdigest()
sidecar = {
    "schema": "stp.scan_membership",
    "schema_version": "1.0",
    "meta": {
        "run": {"mode": "merge_files_list", "input_files": len(org_files)},
        "reports": {
            "org_xls": None,
            "final_xls": {"file": final_xls.name, "sha256": final_sha, "rows": len(group_order)},
        },
    },
    "rows": members_rows,
    "groups": members_groups,
}
(out_dir / "Result_MergeFiles_members.json").write_text(
    json.dumps(sidecar, ensure_ascii=False), encoding="utf-8"
)
''',
        encoding="utf-8",
    )
    return {"python": sys.executable, "script": str(script)}


def _setup_unisoc_db(
    *,
    run_id: int = 501,
    hosts: tuple[str, ...] = ("172-21-15-66",),
    started_at: datetime | None = None,
    plan_name: str = "P525AAN_Monkey_UNISOC",
    build: str = "MLY-LX2-16-261126V361",
    product: str = "MLY-LX2",
) -> FakeHandoffDB:
    db = FakeHandoffDB()
    t0 = started_at or datetime(2026, 12, 18, 2, 0, 0, tzinfo=timezone.utc)
    db.projects[1] = SimpleNamespace(id=1, project_key="P525", jira_project_key="P525AAN")
    db.plans[10] = SimpleNamespace(id=10, name=plan_name)
    dev_builds = {str(100 + idx): build for idx in range(len(hosts))}
    db.runs[run_id] = SimpleNamespace(
        id=run_id,
        plan_id=10,
        project_id=1,
        status="COMPLETED",
        started_at=t0,
        ended_at=t0 + timedelta(hours=2),
        build_version=build,
        run_context={"device_builds": dev_builds},
    )
    for idx, h in enumerate(hosts):
        dev_id = 100 + idx
        serial = f"0008NX26C300025{idx + 4}"
        db.devices[dev_id] = SimpleNamespace(
            id=dev_id,
            serial=serial,
            host_id=h,
            platform="UNISOC",
            product=product,
            build_display_id=build,
        )
        db.jobs.append(
            SimpleNamespace(id=dev_id, plan_run_id=run_id, device_id=dev_id, host_id=h)
        )
        db.targets.append(
            SimpleNamespace(id=dev_id, plan_run_id=run_id, device_id=dev_id, host_id_snapshot=h)
        )
    return db


def test_b21_u5_extract_serial_and_entry_unisoc_paths():
    assert extract_serial_and_entry(
        "/mnt/hdd/aee_events/uniview_events/pr501/MLY-LX2_1218_MonkeyYloginfo/0008NX26C3000254/Assert.2026-12-18-100500"
    ) == ("0008NX26C3000254", "Assert.2026-12-18-100500")
    assert extract_serial_and_entry(
        "/tmp/staging/MLY-LX2-16-261126V361/0008NX26C3000254/JE_2026-12-18-100600_s1/unievent_info"
    ) == ("0008NX26C3000254", "JE_2026-12-18-100600_s1")
    assert extract_serial_and_entry(
        "/mnt/stp-log/evidence/501_MLY-LX2_1218_MonkeyYloginfo/0008NX26C3000254/Reboot.103000002",
        "0008NX26C3000254",
    ) == ("0008NX26C3000254", "Reboot.103000002")


def test_b21_u5_suggest_target_folder_name_conventions():
    dt = datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)
    assert (
        suggest_target_folder_name(
            platform="mtk",
            build="X6851-OP_16.3.0.170_172825_SU",
            product="X6851-OP",
            plan_names=["X6851_PowerCycle_200"],
            reference_dt=dt,
        )
        == "X6851-OP_16.3.0.170_172825_SU_1216_PowerCycleAEEinfo"
    )
    assert (
        suggest_target_folder_name(
            platform="unisoc",
            build="MLY-LX2-16-261126V361",
            product="MLY-LX2",
            plan_names=["P525AAN_Monkey_UNISOC"],
            reference_dt=datetime(2026, 12, 18, 2, 0, 0, tzinfo=timezone.utc),
        )
        == "MLY-LX2-16-261126V361_1218_MonkeyYloginfo"
    )
    assert (
        suggest_target_folder_name(
            platform="unisoc",
            build="261126V361",
            product="MLY-LX2",
            plan_names=["P525 休眠唤醒测试"],
            reference_dt=datetime(2026, 12, 18, 2, 0, 0, tzinfo=timezone.utc),
        )
        == "MLY-LX2_261126V361_1218_SleepYloginfo"
    )


def test_b21_u5_unisoc_preflight_bundle_and_154_yloginfo_export_e2e(tmp_path: Path):
    """端到端验收：展锐 DEDUP_FIRST 报表（DeviceCount 列）→ 预检 → A 段冻结 → B 段 15.4 Yloginfo 导出（零 aee_extract）。"""
    reset_export_runtime_state_for_tests()
    extract_called = {"n": 0}

    def _forbid_extract(dbg_path: Path, work_dir: Path) -> Path:
        extract_called["n"] += 1
        raise AssertionError("UNISOC export must never invoke aee_extract")

    set_extract_hook_for_tests(_forbid_extract)
    try:
        storage = tmp_path / "center"
        export_root = tmp_path / "jxtinno_sonic"
        export_root.mkdir()
        t0 = datetime(2026, 12, 18, 2, 0, 0, tzinfo=timezone.utc)
        db = _setup_unisoc_db(run_id=501, hosts=("172-21-15-66",), started_at=t0)

        # 固化 DEDUP_FIRST 模式 + 已关闭 FINAL 轮次 + 2 条同类 Assert 与 1 条独立 JE
        db.partition_modes.append(
            SimpleNamespace(plan_run_id=501, platform="unisoc", mode="DEDUP_FIRST")
        )
        sn = "0008NX26C3000254"
        e1 = "Assert.2026-12-18-100500"
        e2 = "Assert.2026-12-18-100800"
        e3 = "JE.2026-12-18-101200"
        dle1, dle2, dle3 = uuid4(), uuid4(), uuid4()
        for dle_id, entry, mins in ((dle1, e1, 10), (dle2, e2, 15), (dle3, e3, 20)):
            db.dles.append(
                SimpleNamespace(
                    id=dle_id,
                    serial=sn,
                    platform="unisoc",
                    plan_run_id=501,
                    host_id="172-21-15-66",
                    occurrence_key=f"occ-{entry}",
                    detected_at=t0 + timedelta(minutes=mins),
                    local_path=f"/mnt/hdd/aee_events/uniview_events/pr501/MLY-LX2_1218_MonkeyYloginfo/{sn}/{entry}",
                    remote_path=None,
                )
            )

        # 中心代表证据区只存两条代表（e1 与 e3），不含任何 .dbg / .DEC
        ev_root_rel = "evidence/501_MLY-LX2_1218_MonkeyYloginfo"
        for dle_id, entry in ((dle1, e1), (dle3, e3)):
            ev_dir = storage / ev_root_rel / sn / entry
            ev_dir.mkdir(parents=True, exist_ok=True)
            (ev_dir / "unievent_info").write_text('{"type":"event"}\n', encoding="utf-8")
            (ev_dir / "rom_ram.json").write_text('{"rom_ram":"256G+8G"}\n', encoding="utf-8")
            db.evidence_publications.append(
                SimpleNamespace(
                    plan_run_id=501,
                    platform="unisoc",
                    dle_id=dle_id,
                    state="VERIFIED",
                    destination_rel_path=f"{ev_root_rel}/{sn}/{entry}",
                )
            )

        org_path = storage / "dedup" / "501" / "unisoc" / "172-21-15-66_Result_org.xls"
        p1 = f"/tmp/stage/MLY-LX2-16-261126V361/{sn}/{e1}"
        p2 = f"/tmp/stage/MLY-LX2-16-261126V361/{sn}/{e2}"
        p3 = f"/tmp/stage/MLY-LX2-16-261126V361/{sn}/{e3}"
        _write_unisoc_org_xls(
            org_path,
            [
                {
                    "Path": p1,
                    "ExpClass": "Assert",
                    "ExpType": "ModemAssert",
                    "Detail": f"Device_id: {sn}\nModem Assert cp0",
                    "CausedBy": "Modem Assert @ cp0",
                    "DeviceCount": 1,
                },
                {
                    "Path": p2,
                    "ExpClass": "Assert",
                    "ExpType": "ModemAssert",
                    "Detail": f"Device_id: {sn}\nModem Assert cp0",
                    "CausedBy": "Modem Assert @ cp0",
                    "DeviceCount": 1,
                },
                {
                    "Path": p3,
                    "ExpClass": "JE",
                    "ExpType": "JavaCrash",
                    "Detail": f"Device_id: {sn}\nNullPointerException",
                    "CausedBy": "java.lang.NullPointerException",
                    "DeviceCount": 1,
                },
            ],
        )
        mapping_path = _write_mapping_json(
            org_path,
            [
                {"sheet": "aeeexp", "row": 2, "path": p1, "mapped": True, "dle_id": str(dle1), "occurrence_key": f"occ-{e1}"},
                {"sheet": "aeeexp", "row": 3, "path": p2, "mapped": True, "dle_id": str(dle2), "occurrence_key": f"occ-{e2}"},
                {"sheet": "aeeexp", "row": 4, "path": p3, "mapped": True, "dle_id": str(dle3), "occurrence_key": f"occ-{e3}"},
            ],
        )
        db.scan_rounds.append(
            SimpleNamespace(
                id=11,
                plan_run_id=501,
                platform="unisoc",
                round_no=1,
                kind="FINAL",
                status="CLOSED",
                closed_at=t0 + timedelta(hours=1),
                expected_set=[
                    {
                        "host_id": "172-21-15-66",
                        "platform": "unisoc",
                        "expected": True,
                        "coverage": "RECEIVED",
                        "reports": [
                            {"storage_uri": str(org_path), "mapping_uri": str(mapping_path)}
                        ],
                    }
                ],
            )
        )

        # 1) Preflight
        pre = run_handoff_preflight(
            db,
            plan_run_ids=[501],
            platform="unisoc",
            snapshot_cutoff=t0 + timedelta(hours=2),
            storage_root=str(storage),
        )
        assert pre["platform"] == "unisoc"
        assert pre["gates"]["coverage_complete"] is True
        assert pre["identity_gate"]["unique_events"] == 3
        assert pre["identity_gate"]["keyed_rows"] == 3
        assert pre["builds"][0]["suggested_target_folder_name"] == "MLY-LX2-16-261126V361_1218_MonkeyYloginfo"

        # 2) Build A-stage bundle with stub Scan-Result-GT@2.0.0
        tool = _create_stub_unisoc_scan_result_gt(tmp_path)
        manifest = create_handoff_bundle(
            db,
            plan_run_ids=[501],
            platform="unisoc",
            snapshot_cutoff=t0 + timedelta(hours=2),
            storage_root=str(storage),
            scan_tool=tool,
            username="qa_owner",
        )
        assert manifest["platform"] == "unisoc"
        assert manifest["status"] == "PENDING_EXPORT"
        assert manifest["scan_tool_release"]["tool"] == "scan-result-gt"
        assert manifest["scan_tool_release"]["version"] == "2.0.0"
        build_entry = manifest["builds"][0]
        assert build_entry["suggested_target_folder_name"] == "MLY-LX2-16-261126V361_1218_MonkeyYloginfo"
        assert build_entry["issue_count"] == 2
        assert build_entry["artifacts"]["preview_xls"]["filename"].startswith(
            "preview_Result_None_None_MonkeyAEE_SPRD_"
        )
        # 预览 Path 无 aee_exp / 无 <dec_pending>
        for issue in build_entry["issues"]:
            assert "/aee_exp/" not in issue["preview_path"]
            assert "<dec_pending>" not in issue["preview_path"]
        assert sorted(i["count"] for i in build_entry["issues"]) == [1, 2]

        # 3) B-stage export to 15.4 Yloginfo
        target_folder = build_entry["suggested_target_folder_name"]
        receipt = export_handoff_bundle(
            db,
            manifest["handoff_id"],
            manifest_sha256=manifest["manifest_sha256"],
            builds=[
                {
                    "build": build_entry["build"],
                    "target_folder_name": target_folder,
                    "merge_strategy": "create_new",
                }
            ],
            storage_root=str(storage),
            export_root=str(export_root),
            vendor_prefix="/home/jxtinno/sonic_tinno",
            username="qa_owner",
        )
        assert receipt["status"] == HANDOFF_STATUS_EXPORTED
        assert extract_called["n"] == 0
        out_build = receipt["builds"][0]
        assert out_build["verified_path_count"] == 2
        assert out_build["final_xls"]["filename"].startswith("Result_None_None_MonkeyAEE_SPRD_")
        assert all(rep["dec_exp_main"] is None for rep in out_build["representatives"])

        # 验证 15.4 物理布局：<folder>/<SN>/<entry>/（绝无 aee_exp）
        folder_dir = export_root / target_folder
        assert (folder_dir / sn / e1 / "unievent_info").is_file()
        assert (folder_dir / sn / e3 / "unievent_info").is_file()
        assert not (folder_dir / sn / e2).exists()  # 重复事件不导出！
        assert not (folder_dir / sn / "aee_exp").exists()

        # 验证终稿 .xls 里的 Path 列指向厂商 Yloginfo 目录
        final_xls_path = folder_dir / out_build["final_xls"]["filename"]
        wb = xlrd.open_workbook(str(final_xls_path))
        ws = wb.sheet_by_name("aeeexp")
        assert ws.nrows == 3  # 表头 + 2 个去重问题
        paths = [str(ws.cell_value(r, 1)) for r in range(1, ws.nrows)]
        assert set(paths) == {
            f"/home/jxtinno/sonic_tinno/{target_folder}/{sn}/{e1}/",
            f"/home/jxtinno/sonic_tinno/{target_folder}/{sn}/{e3}/",
        }
    finally:
        set_extract_hook_for_tests(None)
        reset_export_runtime_state_for_tests()


def test_b21_u5_unisoc_rejects_dirty_or_old_scan_result_gt_release(tmp_path: Path):
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 18, 2, 0, 0, tzinfo=timezone.utc)
    db = _setup_unisoc_db(run_id=502, hosts=("172-21-15-66",), started_at=t0)
    sn = "0008NX26C3000254"
    e1 = "Assert.2026-12-18-100500"
    dle1 = uuid4()
    db.dles.append(
        SimpleNamespace(
            id=dle1,
            serial=sn,
            platform="unisoc",
            plan_run_id=502,
            host_id="172-21-15-66",
            occurrence_key=f"occ-{e1}",
            detected_at=t0 + timedelta(minutes=10),
            local_path=f"/hdd/{sn}/{e1}",
            remote_path=None,
        )
    )
    org_path = storage / "dedup" / "502" / "unisoc" / "172-21-15-66_Result_org.xls"
    p1 = f"/stage/MLY-LX2/{sn}/{e1}"
    _write_unisoc_org_xls(
        org_path, [{"Path": p1, "Detail": f"Device_id: {sn}", "CausedBy": "Assert0"}]
    )
    _write_mapping_json(
        org_path,
        [{"sheet": "aeeexp", "row": 2, "path": p1, "mapped": True, "dle_id": str(dle1), "occurrence_key": f"occ-{e1}"}],
    )
    db.artifacts.append(
        SimpleNamespace(
            id=1,
            plan_run_id=502,
            host_id="172-21-15-66",
            storage_uri=str(org_path),
            artifact_type="scan_result_xls",
            created_at=t0 + timedelta(minutes=30),
        )
    )

    for bad_kwargs in (
        {"git_dirty": True},
        {"version": "1.9.9"},
        {"tool": "start-log-scan"},
    ):
        bad_tool = _create_stub_unisoc_scan_result_gt(tmp_path, **bad_kwargs)
        with pytest.raises(JiraHandoffError) as exc_info:
            create_handoff_bundle(
                db,
                plan_run_ids=[502],
                platform="unisoc",
                snapshot_cutoff=t0 + timedelta(hours=1),
                storage_root=str(storage),
                scan_tool=bad_tool,
            )
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == "handoff_scan_tool_release_invalid"
