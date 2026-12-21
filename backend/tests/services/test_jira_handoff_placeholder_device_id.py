"""#4520 回归测试：B11 身份解析对 org.xls DeviceId 占位值（如 "None"）与 vendor_aee_exp 路径的归一化。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.agent.contracts.scan_device_id import UNKNOWN_DEVICE_ID_VALUES
from backend.services.jira_handoff_builder import create_handoff_bundle, run_handoff_preflight
from backend.services.jira_handoff_identity import (
    collect_handoff_identity,
    extract_serial_and_entry,
)
from backend.tests.services.test_jira_handoff_b11_u1 import (
    _create_stub_dedup_org_tool,
    _setup_base_db,
    _write_mapping_json,
    _write_org_xls,
)


def _closed_round(
    *,
    round_id: int,
    plan_run_id: int,
    host_id: str,
    org_path: Path,
    closed_at: datetime,
    kind: str = "FINAL",
    include_mapping: bool = True,
) -> SimpleNamespace:
    report_entry: dict[str, object] = {
        "storage_uri": str(org_path),
        "empty_receipt": False,
    }
    if include_mapping:
        report_entry["mapping_uri"] = str(org_path) + ".mapping.json"
    return SimpleNamespace(
        id=round_id,
        plan_run_id=plan_run_id,
        platform="mtk",
        round_no=1,
        kind=kind,
        status="CLOSED",
        closed_at=closed_at,
        expected_set=[
            {
                "host_id": host_id,
                "platform": "mtk",
                "expected": True,
                "coverage": "RECEIVED",
                "reports": [report_entry],
            }
        ],
    )


@pytest.mark.parametrize("placeholder", ["None", "none", "NONE", "undefined", "UNKNOWN_DEVICE_ID", "discard_device_id"])
def test_extract_serial_and_entry_handles_vendor_aee_exp_and_placeholder_device_id(placeholder: str):
    """vendor_aee_exp 路径必须提取真实串号，且占位 DeviceId 不得覆盖路径串号或作为有效串号返回。"""
    vendor_path = (
        "/mnt/hdd/aee_events/.stp-scan/pr2291/X6851_1216_MonkeyAEEinfo/"
        "78985874LKKI8765/vendor_aee_exp/2026_1216_022717_508_db.00.KernelAPI/"
        "db.00.KernelAPI.dbg.DEC/__exp_main.txt"
    )
    serial, entry = extract_serial_and_entry(vendor_path, placeholder)
    assert serial == "78985874LKKI8765"
    assert entry == "2026_1216_022717_508_db.00.KernelAPI"

    # 无路径时，占位 DeviceId 必须归一为空串，不得回显 "None" 等字面量。
    assert extract_serial_and_entry("", placeholder) == ("", "")

    # 不含 aee_exp/vendor_aee_exp 但含 .DEC 的路径：占位 DeviceId 必须回退到路径段串号。
    dec_only_path = "/custom/SN_FROM_PATH/2026_1216_db.00.NE/db.00.NE.dbg.DEC/__exp_main.txt"
    assert extract_serial_and_entry(dec_only_path, placeholder) == ("SN_FROM_PATH", "2026_1216_db.00.NE")


@pytest.mark.parametrize("placeholder", sorted(UNKNOWN_DEVICE_ID_VALUES) + ["None", "UNDEFINED"])
def test_collect_identity_mapped_dedup_first_accepts_placeholder_device_id(tmp_path: Path, placeholder: str):
    """DEDUP_FIRST 伴随映射分支：KernelAPI/vendor_aee_exp 报表写占位 DeviceId 时不得误判 dle_serial_mismatch。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=601, hosts=("host-a",), started_at=t0)
    db.partition_modes.append(SimpleNamespace(plan_run_id=601, platform="mtk", mode="DEDUP_FIRST"))

    dle_vendor = uuid4()
    dle_no_path_serial = uuid4()
    db.dles.extend([
        SimpleNamespace(
            id=dle_vendor,
            serial="78985874LKKI8765",
            platform="mtk",
            plan_run_id=601,
            host_id="host-a",
            occurrence_key="occ-kapi-1",
            detected_at=t0 + timedelta(minutes=10),
            local_path="/hdd/X6851/78985874LKKI8765/vendor_aee_exp/2026_1216_022717_508_db.00.KernelAPI",
            remote_path=None,
        ),
        SimpleNamespace(
            id=dle_no_path_serial,
            serial="121512542H003665",
            platform="mtk",
            plan_run_id=601,
            host_id="host-a",
            occurrence_key="occ-kapi-2",
            detected_at=t0 + timedelta(minutes=12),
            local_path="/hdd/X6851/121512542H003665/vendor_aee_exp/2026_1216_023000_000_db.01.KernelAPI",
            remote_path=None,
        ),
    ])
    db.evidence_publications.extend([
        SimpleNamespace(
            id=1,
            plan_run_id=601,
            platform="mtk",
            dle_id=dle_vendor,
            state="VERIFIED",
            destination_rel_path="evidence/601_X6851/78985874LKKI8765/2026_1216_022717_508_db.00.KernelAPI",
        ),
        SimpleNamespace(
            id=2,
            plan_run_id=601,
            platform="mtk",
            dle_id=dle_no_path_serial,
            state="VERIFIED",
            destination_rel_path="evidence/601_X6851/121512542H003665/2026_1216_023000_000_db.01.KernelAPI",
        ),
    ])

    org = storage / "dedup" / "601" / "_rounds" / "11" / "mtk" / "host-a_org.xls"
    rows = [
        {
            "Path": "/s/X6851/78985874LKKI8765/vendor_aee_exp/2026_1216_022717_508_db.00.KernelAPI/db.00.KernelAPI.dbg.DEC/__exp_main.txt",
            "DeviceId": placeholder,
            "ExpClass": "Kernel API Dump",
            "ExpType": "Kernel API Dump",
            "CurProcess": "kernel",
            "Package": "kernel",
            "CausedBy": "KernelAPI_Crash",
        },
        {
            # 即使 Path 不含标准目录结构，占位 DeviceId 归一后也应由 matched_dle.serial 回填。
            "Path": "/flat/no_serial_dir/__exp_main.txt",
            "DeviceId": placeholder,
            "ExpClass": "Kernel API Dump",
            "ExpType": "Kernel API Dump",
            "CurProcess": "kernel",
            "Package": "kernel",
            "CausedBy": "KernelAPI_Crash_Flat",
        },
    ]
    _write_org_xls(org, rows)
    _write_mapping_json(org, [
        {"sheet": "aeeexp", "row": 2, "path": rows[0]["Path"], "mapped": True, "dle_id": str(dle_vendor), "occurrence_key": "occ-kapi-1"},
        {"sheet": "aeeexp", "row": 3, "path": rows[1]["Path"], "mapped": True, "dle_id": str(dle_no_path_serial), "occurrence_key": "occ-kapi-2"},
    ])
    db.scan_rounds.append(
        _closed_round(round_id=11, plan_run_id=601, host_id="host-a", org_path=org, closed_at=t0 + timedelta(hours=1))
    )

    res = collect_handoff_identity(
        db,
        plan_run_ids=[601],
        snapshot_cutoff=t0 + timedelta(hours=2),
        storage_root=str(storage),
    )
    assert res.unbound_rows == []
    assert res.keyed_rows == 2
    assert len(res.events) == 2
    by_occ = {ev.occurrence_key: ev for ev in res.events}
    assert by_occ["occ-kapi-1"].serial == "78985874LKKI8765"
    assert by_occ["occ-kapi-1"].entry == "2026_1216_022717_508_db.00.KernelAPI"
    assert by_occ["occ-kapi-1"].evidence_tier == "evidence"
    assert by_occ["occ-kapi-2"].serial == "121512542H003665"
    assert by_occ["occ-kapi-2"].entry == "2026_1216_023000_000_db.01.KernelAPI"


def test_collect_identity_still_rejects_genuine_serial_mismatch(tmp_path: Path):
    """非占位真实串号与 DLE.serial 冲突时，必须仍严格阻断为 dle_serial_mismatch。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=602, hosts=("host-a",), started_at=t0)
    db.partition_modes.append(SimpleNamespace(plan_run_id=602, platform="mtk", mode="DEDUP_FIRST"))

    dle_id = uuid4()
    db.dles.append(
        SimpleNamespace(
            id=dle_id,
            serial="SN_REAL_001",
            platform="mtk",
            plan_run_id=602,
            host_id="host-a",
            occurrence_key="occ-real-mismatch",
            detected_at=t0 + timedelta(minutes=10),
            local_path="/hdd/X6851/SN_REAL_001/vendor_aee_exp/2026_1216_db.00.KernelAPI",
            remote_path=None,
        )
    )
    org = storage / "dedup" / "602" / "_rounds" / "12" / "mtk" / "host-a_org.xls"
    rows = [
        {
            "Path": "/s/X6851/SN_REAL_001/vendor_aee_exp/2026_1216_db.00.KernelAPI/db.00.KernelAPI.dbg.DEC/__exp_main.txt",
            "DeviceId": "SN_OTHER_999",
            "CausedBy": "MismatchCrash",
        },
    ]
    _write_org_xls(org, rows)
    _write_mapping_json(org, [
        {"sheet": "aeeexp", "row": 2, "path": rows[0]["Path"], "mapped": True, "dle_id": str(dle_id), "occurrence_key": "occ-real-mismatch"},
    ])
    db.scan_rounds.append(
        _closed_round(round_id=12, plan_run_id=602, host_id="host-a", org_path=org, closed_at=t0 + timedelta(hours=1))
    )

    res = collect_handoff_identity(
        db,
        plan_run_ids=[602],
        snapshot_cutoff=t0 + timedelta(hours=2),
        storage_root=str(storage),
    )
    assert res.keyed_rows == 0
    assert len(res.unbound_rows) == 1
    assert res.unbound_rows[0].reason == "dle_serial_mismatch"
    assert res.unbound_rows[0].serial == "SN_OTHER_999"


def test_collect_identity_compat_fallback_and_preflight_bundle_with_kernel_api_none_device_id(tmp_path: Path):
    """历史 CURRENT 无伴随映射兼容回退与预检/Bundle 端到端：vendor_aee_exp + DeviceId='None' 正常绑定并进入问题归并。"""
    storage = tmp_path / "center"
    t0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    db = _setup_base_db(run_id=603, hosts=("host-a",), started_at=t0)
    db.partition_modes.append(SimpleNamespace(plan_run_id=603, platform="mtk", mode="CURRENT"))

    dle_id = uuid4()
    db.dles.append(
        SimpleNamespace(
            id=dle_id,
            serial="78985874LKKI8765",
            platform="mtk",
            plan_run_id=603,
            host_id="host-a",
            occurrence_key="occ-compat-kapi",
            detected_at=t0 + timedelta(minutes=10),
            local_path="/hdd/X6851/78985874LKKI8765/vendor_aee_exp/2026_1216_022717_508_db.00.KernelAPI",
            remote_path="devices/603/78985874LKKI8765/2026_1216_022717_508_db.00.KernelAPI",
        )
    )
    org = storage / "dedup" / "603" / "_rounds" / "13" / "mtk" / "host-a_org.xls"
    rows = [
        {
            "Path": "/s/X6851/78985874LKKI8765/vendor_aee_exp/2026_1216_022717_508_db.00.KernelAPI/db.00.KernelAPI.dbg.DEC/__exp_main.txt",
            "DeviceId": "None",
            "ExpClass": "Kernel API Dump",
            "ExpType": "Kernel API Dump",
            "CurProcess": "kernel",
            "Package": "kernel",
            "CausedBy": "KernelAPI_Compat_Crash",
        },
    ]
    _write_org_xls(org, rows)
    db.scan_rounds.append(
        _closed_round(
            round_id=13,
            plan_run_id=603,
            host_id="host-a",
            org_path=org,
            closed_at=t0 + timedelta(hours=1),
            kind="PERIODIC",
            include_mapping=False,
        )
    )

    preflight = run_handoff_preflight(
        db,
        plan_run_ids=[603],
        snapshot_cutoff=t0 + timedelta(hours=2),
        allow_periodic_snapshot=True,
        storage_root=str(storage),
    )
    assert preflight["gates"]["coverage_complete"] is True
    assert preflight["gates"]["identity_degraded"] is False
    assert preflight["identity_gate"]["unique_events"] == 1
    assert preflight["identity_gate"]["unbound_rows"] == 0

    stub_tool = _create_stub_dedup_org_tool(tmp_path)
    manifest = create_handoff_bundle(
        db,
        plan_run_ids=[603],
        platform="mtk",
        snapshot_cutoff=t0 + timedelta(hours=2),
        allow_periodic_snapshot=True,
        storage_root=str(storage),
        scan_tool=stub_tool,
        username="tester",
    )
    assert manifest["identity_gate"]["unbound_rows"] == 0
    assert manifest["builds"][0]["issue_count"] == 1
    rep = manifest["builds"][0]["issues"][0]["representative"]
    assert rep["serial"] == "78985874LKKI8765"
    assert rep["evidence_tier"] == "devices"
