"""B21-U2：展锐离线 S4 扫描、三条件 EMPTY 回执、溢出回扫、S8 代表上传与能力探针测试。"""

from __future__ import annotations

import gzip
import io
import json
import sys
import tarfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from backend.agent.aee.paths import unisoc_collection_health_path
from backend.agent.contracts.capabilities import (
    AGENT_CAPABILITIES,
    UNISOC_DEDUP_FIRST_V1,
    capabilities_for_host,
)
from backend.agent.contracts.evidence import UNISOC_EVENT_META_FILENAME
from backend.agent.contracts.evidence_layout import (
    EvidenceLayoutError,
    collection_folder_from_event_path,
    dir_sha256_and_size,
    evidence_rel_path,
    parse_evidence_rel_path,
)
from backend.agent.evidence_uploader import EvidenceUploader
from backend.agent.scan_runner import ScanRunner, _ScanJob
from backend.agent.unisoc_scan_runner import (
    UnisocScanRunner,
    probe_unisoc_dedup_first_host_status,
)
from backend.agent.upload_manager import UploadManager
from backend.agent.usb_net_manager import collect_host_capability_heartbeat_fields


def _tar_gz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue())


@pytest.fixture(autouse=True)
def _reset_singletons():
    UnisocScanRunner._reset_for_tests()
    ScanRunner._reset_for_tests()
    UploadManager._reset_for_tests()
    EvidenceUploader._reset_for_tests()
    yield
    UnisocScanRunner._reset_for_tests()
    ScanRunner._reset_for_tests()
    UploadManager._reset_for_tests()
    EvidenceUploader._reset_for_tests()


def _write_fake_scan_result_script(tool_dir: Path, *, with_release: bool = True, git_dirty: bool = False) -> Path:
    """构造自包含的 Scan-Result-GT v2.0 仿真脚本（不依赖站点外部目录，可在 CI 独立运行）。"""
    tool_dir.mkdir(parents=True, exist_ok=True)
    script = tool_dir / "scan_result.py"
    script.write_text(
        '''import hashlib, json, os, sys
from pathlib import Path
import xlwt

args = sys.argv[1:]
scan_dir = Path(args[args.index("-d") + 1])
allow_empty = "--allow-empty" in args

pkgs = []
for vdir in sorted(scan_dir.iterdir()):
    if not vdir.is_dir():
        continue
    for sdir in sorted(vdir.iterdir()):
        if not sdir.is_dir():
            continue
        for pdir in sorted(sdir.iterdir()):
            if pdir.is_dir() and (pdir / "unievent_info").is_file():
                pkgs.append((vdir.name, sdir.name, pdir))

ts = "20261218_100000"
stem = f"Result_None_None_MonkeyAEE_SPRD_{ts}"
if not pkgs:
    if not allow_empty:
        sys.exit(1)
    (scan_dir / f"{stem}_members.json").write_text(json.dumps({
        "schema": "stp.scan_membership", "schema_version": "1.0",
        "meta": {"tool": {"name": "scan-result-gt", "version": "2.0.0"}, "rule": {"id": "unisoc-ylog-dedup", "version": "1"}},
        "rows": [], "groups": [], "stats": {"rows": 0, "groups": 0},
    }), encoding="utf-8")
    (scan_dir / f"{stem}_summary.json").write_text(json.dumps({
        "schema": "stp.scan_summary", "schema_version": "1.0",
        "counts": {"aee_result_org_count": 0, "aee_result_final_count": 0, "scanned_packages": 0, "filtered_normal_reboots": 0, "parse_errors": 0},
    }), encoding="utf-8")
    sys.exit(0)

org_path = scan_dir / f"{stem}_org.xls"
wb = xlwt.Workbook()
ws = wb.add_sheet("aeeexp")
cols = ["Id","Path","Version","ExpTime","ExpClass","ExpType","CurProcess","Package","Detail","CausedBy","extraTag","Count","Activity","DeviceCount","Rom_Ram"]
for c, name in enumerate(cols):
    ws.write(0, c, name)
rows_meta = []
for idx, (ver, sn, pdir) in enumerate(pkgs, 1):
    path_str = str(pdir / "unievent_info")
    vals = [idx, path_str, ver, "2026-12-18-100000", "Assert", "Assert", "Assert", "Assert", f"Device_id: {sn}", "WCN loopcheck", "", 1, "None", 1, "128GB+8GB"]
    for c, v in enumerate(vals):
        ws.write(idx, c, v)
    rows_meta.append({"org_row": idx, "path": path_str, "path_raw": path_str, "device_id": sn, "branch": "similarity", "filter_reason": None, "group": "g1", "is_representative": idx == 1, "similarity_to_rep": None if idx == 1 else 1.0, "signature": {"exp_class": "Assert", "package": "Assert", "caused_by_sha256": "a", "caused_by_norm_sha256": "a"}})
wb.save(str(org_path))
sha = hashlib.sha256(org_path.read_bytes()).hexdigest()
(scan_dir / f"{stem}_members.json").write_text(json.dumps({
    "schema": "stp.scan_membership", "schema_version": "1.0",
    "meta": {"tool": {"name": "scan-result-gt", "version": "2.0.0"}, "rule": {"id": "unisoc-ylog-dedup", "version": "1"}, "reports": {"org_xls": {"file": org_path.name, "sha256": sha, "rows": len(pkgs)}}},
    "rows": rows_meta,
    "groups": [{"group": "g1", "final_row": 1, "representative_row": 1, "member_rows": list(range(1, len(pkgs) + 1)), "count": len(pkgs), "device_ids": sorted({s for _, s, _ in pkgs}), "entered_by": "similarity", "representative_signature": {"exp_class": "Assert", "package": "Assert", "caused_by": "WCN loopcheck", "caused_by_norm": "WCN loopcheck"}}],
    "stats": {"rows": len(pkgs), "groups": 1},
}), encoding="utf-8")
(scan_dir / f"{stem}_summary.json").write_text(json.dumps({
    "schema": "stp.scan_summary", "schema_version": "1.0",
    "counts": {"aee_result_org_count": len(pkgs), "aee_result_final_count": 1, "scanned_packages": len(pkgs), "filtered_normal_reboots": 0, "parse_errors": 0},
}), encoding="utf-8")
''',
        encoding="utf-8",
    )
    if with_release:
        (tool_dir / "release.json").write_text(
            json.dumps({
                "tool": "scan-result-gt",
                "version": "2.0.0",
                "tag": "scan-result-gt/v2.0.0",
                "git_commit": "09811a7f8a4dd85d4f573f3507409cc0a723ef84",
                "git_dirty": git_dirty,
            }),
            encoding="utf-8",
        )
    return script


def _write_health(hdd: Path, plan_run_id: int, serial: str, *, healthy: bool, last_error: str | None = None) -> None:
    hp = unisoc_collection_health_path(hdd, plan_run_id)
    hp.parent.mkdir(parents=True, exist_ok=True)
    hp.write_text(
        json.dumps({
            "schema_version": 1,
            "plan_run_id": plan_run_id,
            "serials": {
                serial: {
                    "healthy": healthy,
                    "baseline_freeze_enabled": True,
                    "baseline_frozen": healthy,
                    "ticks_succeeded": 1 if healthy else 0,
                    "last_error": last_error,
                }
            },
        }),
        encoding="utf-8",
    )


def test_offline_s4_scan_stages_local_and_spill_without_adb_and_uploads_sidecar(tmp_path: Path, monkeypatch):
    """ADR-0062 场景 17：展锐离线 S4 零 ADB，同时挂载本地不可变目录 + 溢出副本，上送 org/members/mapping 并回收临时根。"""
    hdd = tmp_path / "hdd"
    nfs = tmp_path / "nfs"
    nfs.mkdir()
    folder = "MLY-LX2_16_261126V361_1218_MonkeyYloginfo"
    serial = "0008NX26C3000254"

    # 本地事件 1
    local_occ = hdd / "uniview_events" / "601" / folder / serial / "Assert.110000001-2026-12-18-100001"
    local_occ.mkdir(parents=True)
    (local_occ / "unievent_info").write_text('{"kick_datetime":"2026-12-18_10:00:01.000"}\n', encoding="utf-8")
    (local_occ / "001-2026-12-18_10-00-01.tar.gz").write_bytes(
        _tar_gz_bytes({"DUMPSYS_WINDOW": b"tar-local"}),
    )
    (local_occ.parent / "rom_ram.json").write_text(json.dumps({"rom": 128, "ram": 8}), encoding="utf-8")

    # 溢出事件 2（已从本地 prune，仅存中心 devices/601/dle-spill/）
    spill_remote = nfs / "devices" / "601" / "dle-spill" / "Assert.110000001-2026-12-18-100005"
    spill_remote.mkdir(parents=True)
    (spill_remote / "unievent_info").write_text('{"kick_datetime":"2026-12-18_10:00:05.000"}\n', encoding="utf-8")
    (spill_remote / "002-2026-12-18_10-00-05.tar.gz").write_bytes(
        _tar_gz_bytes({"DUMPSYS_WINDOW": b"tar-spill"}),
    )
    spill_local_orig = hdd / "uniview_events" / "601" / folder / serial / "Assert.110000001-2026-12-18-100005"

    events = [
        {
            "id": "dle-local",
            "serial": serial,
            "platform": "UNISOC",
            "host_id": "host-66",
            "plan_run_id": 601,
            "local_path": str(local_occ),
            "remote_path": None,
            "occurrence_key": "k-local",
            "detected_at": "2026-12-18T10:00:02+00:00",
        },
        {
            "id": "dle-spill",
            "serial": serial,
            "platform": "UNISOC",
            "host_id": "host-66",
            "plan_run_id": 601,
            "local_path": str(spill_local_orig),
            "remote_path": str(spill_remote),
            "occurrence_key": "k-spill",
            "detected_at": "2026-12-18T10:00:06+00:00",
        },
    ]

    script = _write_fake_scan_result_script(tmp_path / "tool")
    UploadManager.instance().configure(nfs_root=str(nfs), force=True)
    runner = UnisocScanRunner.instance()
    # 注意：故意不传 scan_tool_script，验证离线 S4 完全不依赖 scan_log_gt.py
    runner.configure(
        result_python=sys.executable,
        result_script=str(script),
        hdd_root=str(hdd),
        force=True,
    )
    assert runner.is_offline_s4_configured()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    monkeypatch.setattr("backend.agent.unisoc_scan_runner.load_scan_events", lambda _h, _r: events)
    monkeypatch.setattr(
        "backend.agent.unisoc_scan_runner.detect_device_platform",
        lambda *_a, **_k: pytest.fail("离线 S4 禁止触碰 ADB detect_device_platform"),
    )

    runner.run_scan_and_upload(
        601,
        "host-66",
        is_final=False,
        device_serials=(serial,),
        fact_round_id=77,
        spill_inputs=[{"dle_id": "dle-spill", "remote_path": str(spill_remote), "occurrence_key": "k-spill"}],
    )

    round_dir = nfs / "dedup" / "601" / "_rounds" / "77" / "unisoc"
    org_files = list(round_dir.glob("*_org.xls"))
    member_files = list(round_dir.glob("*_members.json"))
    mapping_files = list(round_dir.glob("*.mapping.json"))
    assert len(org_files) == 1
    assert len(member_files) == 1
    assert len(mapping_files) == 1

    mapping = json.loads(mapping_files[0].read_text(encoding="utf-8"))
    assert len(mapping["rows"]) == 2
    by_dle = {r["dle_id"]: r for r in mapping["rows"]}
    assert by_dle["dle-local"]["source"] == "local"
    assert by_dle["dle-local"]["occurrence_key"] == "k-local"
    assert by_dle["dle-local"]["evidence"]["unievent_info"] is True
    assert by_dle["dle-local"]["evidence"]["primary_archive"] is True
    assert by_dle["dle-spill"]["source"] == "spill"
    assert by_dle["dle-spill"]["occurrence_key"] == "k-spill"

    manifest = json.loads((nfs / "_meta" / "601" / "_rounds" / "77" / "host-66.json").read_text(encoding="utf-8"))
    org_art = [a for a in manifest["artifacts"] if a.get("registerable")][0]
    assert org_art["membership_file_key"].endswith("_members.json")

    # 临时 staging 必须已回收，本地不可变原件丝毫不损
    assert list((hdd / ".stp-scan").glob("*")) == []
    assert local_occ.is_dir()


def test_offline_s4_empty_receipt_requires_all_three_conditions(tmp_path: Path, monkeypatch):
    """ADR-0062 场景 15：三条件全满足才签发 EMPTY；ADB 采集异常时拒绝签发 EMPTY。"""
    hdd = tmp_path / "hdd"
    nfs = tmp_path / "nfs"
    nfs.mkdir()
    serial = "0008NX26C3000254"
    script = _write_fake_scan_result_script(tmp_path / "tool")
    UploadManager.instance().configure(nfs_root=str(nfs), force=True)
    runner = UnisocScanRunner.instance()
    runner.configure(result_python=sys.executable, result_script=str(script), hdd_root=str(hdd), force=True)
    monkeypatch.setattr("backend.agent.unisoc_scan_runner.load_scan_events", lambda _h, _r: [])

    # 1) 采集健康异常（ADB 断联）→ 拒绝签发 EMPTY
    _write_health(hdd, 602, serial, healthy=False, last_error="remote_list_failed")
    runner.run_scan_and_upload(602, "host-66", is_final=False, device_serials=(serial,), fact_round_id=81)
    shard_81 = nfs / "_meta" / "602" / "_rounds" / "81" / "host-66.json"
    assert not shard_81.exists()

    # 2) 采集健康正常 + 工具零结果证明 + 0 DLE → 签发 platform=unisoc 的 EMPTY 回执
    _write_health(hdd, 602, serial, healthy=True)
    runner.run_scan_and_upload(602, "host-66", is_final=False, device_serials=(serial,), fact_round_id=82)
    shard_82 = nfs / "_meta" / "602" / "_rounds" / "82" / "host-66.json"
    assert shard_82.is_file()
    manifest = json.loads(shard_82.read_text(encoding="utf-8"))
    assert manifest["artifacts"] == [{
        "platform": "unisoc",
        "registerable": False,
        "fact_round_id": 82,
        "empty_receipt": True,
    }]


def test_offline_s4_empty_receipt_uses_host_local_health_scope(tmp_path: Path, monkeypatch):
    """#4600-1：多主机 payload 含外机串号时，只按本机已启动设备健康集校验 HEALTH。"""
    hdd = tmp_path / "hdd"
    nfs = tmp_path / "nfs"
    nfs.mkdir()
    local_serial = "SN_LOCAL_STARTED"
    remote_serial = "SN_REMOTE_HOST"
    script = _write_fake_scan_result_script(tmp_path / "tool")
    UploadManager.instance().configure(nfs_root=str(nfs), force=True)
    runner = UnisocScanRunner.instance()
    runner.configure(result_python=sys.executable, result_script=str(script), hdd_root=str(hdd), force=True)
    monkeypatch.setattr("backend.agent.unisoc_scan_runner.load_scan_events", lambda _h, _r: [])
    _write_health(hdd, 603, local_serial, healthy=True)

    runner.run_scan_and_upload(
        603, "host-66", is_final=False,
        device_serials=(local_serial, remote_serial),
        host_device_serials=(local_serial,),
        fact_round_id=83,
    )
    shard = nfs / "_meta" / "603" / "_rounds" / "83" / "host-66.json"
    assert shard.is_file()
    manifest = json.loads(shard.read_text(encoding="utf-8"))
    assert manifest["artifacts"] == [{
        "platform": "unisoc",
        "registerable": False,
        "fact_round_id": 83,
        "empty_receipt": True,
    }]
    # 旧控制面兼容：未提供 host_device_serials 时仍按全量 payload 校验，不能用外机串号放行
    assert runner._collection_health_verified(
        hdd, 603, (local_serial, remote_serial),
    ) == (False, f"collection_health_missing:{remote_serial}")


def test_offline_s4_empty_receipt_rejects_missing_or_unhealthy_local_scope(tmp_path: Path, monkeypatch):
    """#4600-1：本机预期串号缺健康记录或不健康时仍 fail-closed 拒绝 EMPTY。"""
    hdd = tmp_path / "hdd"
    nfs = tmp_path / "nfs"
    nfs.mkdir()
    local_serial = "SN_LOCAL_STARTED"
    remote_serial = "SN_REMOTE_HOST"
    script = _write_fake_scan_result_script(tmp_path / "tool")
    UploadManager.instance().configure(nfs_root=str(nfs), force=True)
    runner = UnisocScanRunner.instance()
    runner.configure(result_python=sys.executable, result_script=str(script), hdd_root=str(hdd), force=True)
    monkeypatch.setattr("backend.agent.unisoc_scan_runner.load_scan_events", lambda _h, _r: [])

    # 1) 本机健康文件缺失 → 拒绝
    runner.run_scan_and_upload(
        604, "host-66", is_final=False,
        device_serials=(local_serial, remote_serial),
        host_device_serials=(local_serial,),
        fact_round_id=84,
    )
    assert not (nfs / "_meta" / "604" / "_rounds" / "84" / "host-66.json").exists()

    # 2) 本机健康记录不健康 → 拒绝
    _write_health(hdd, 605, local_serial, healthy=False, last_error="remote_list_failed")
    runner.run_scan_and_upload(
        605, "host-66", is_final=False,
        device_serials=(local_serial, remote_serial),
        host_device_serials=(local_serial,),
        fact_round_id=85,
    )
    assert not (nfs / "_meta" / "605" / "_rounds" / "85" / "host-66.json").exists()


def test_offline_s4_empty_receipt_allows_explicit_empty_host_scope(tmp_path: Path, monkeypatch):
    """#4600-1 / #4677：本机无实际启动 JobSession 的设备时，空预期集不要求伪造健康记录。"""
    hdd = tmp_path / "hdd"
    nfs = tmp_path / "nfs"
    nfs.mkdir()
    script = _write_fake_scan_result_script(tmp_path / "tool")
    UploadManager.instance().configure(nfs_root=str(nfs), force=True)
    runner = UnisocScanRunner.instance()
    runner.configure(result_python=sys.executable, result_script=str(script), hdd_root=str(hdd), force=True)
    monkeypatch.setattr("backend.agent.unisoc_scan_runner.load_scan_events", lambda _h, _r: [])

    runner.run_scan_and_upload(
        606, "host-66", is_final=False,
        device_serials=("SN_REMOTE_HOST",),
        host_device_serials=(),
        fact_round_id=86,
    )
    shard = nfs / "_meta" / "606" / "_rounds" / "86" / "host-66.json"
    assert shard.is_file()
    assert json.loads(shard.read_text(encoding="utf-8"))["artifacts"][0]["empty_receipt"] is True


def test_evidence_uploader_unisoc_skips_aee_extract_and_verifies_hash(tmp_path: Path, monkeypatch):
    """展锐代表证据上送跳过 aee_extract，直拷不可变目录并带正确哈希回执 VERIFIED。"""
    hdd = tmp_path / "hdd"
    nfs = tmp_path / "nfs"
    nfs.mkdir()
    folder = "MLY-LX2_16_261126V361_1218_MonkeyYloginfo"
    serial = "0008NX26C3000254"
    event_dir = "NE.103000003-2026-12-18-103000"
    src = hdd / "uniview_events" / "700" / folder / serial / event_dir
    src.mkdir(parents=True)
    (src / "unievent_info").write_text('{"kick_datetime":"2026-12-18_10:30:00.000"}\n', encoding="utf-8")
    (src / "001-2026-12-18_10-30-00.tar.gz").write_bytes(b"unisoc-evidence-bytes")
    (src / UNISOC_EVENT_META_FILENAME).write_text("{}", encoding="utf-8")

    # 契约函数端到端验证
    extracted_folder, extracted_event = collection_folder_from_event_path(
        str(src), serial=serial, platform="unisoc",
    )
    assert extracted_folder == folder
    assert extracted_event == event_dir
    rel = evidence_rel_path(
        root_plan_run_id=700, collection_folder=folder, serial=serial, event_dir=event_dir,
    )
    assert rel == f"evidence/700_{folder}/{serial}/{event_dir}"
    assert parse_evidence_rel_path(rel, root_plan_run_id=700, serial=serial, event_dir=event_dir)[3] == event_dir

    # 跨平台混配必须 fail-closed
    with pytest.raises(EvidenceLayoutError):
        evidence_rel_path(
            root_plan_run_id=700, collection_folder=folder, serial=serial, event_dir="20261218_103000_db.01",
        )

    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(hdd))
    uploader = EvidenceUploader.instance()
    uploader.configure(api_url="http://127.0.0.1:8000", agent_secret="s", host_id="host-66", nfs_root=str(nfs), force=True)
    monkeypatch.setattr(
        uploader,
        "_materialize_dec_in_temp",
        lambda *_a, **_k: pytest.fail("UNISOC 不得触发 MTK aee_extract"),
    )
    posted: list[dict] = []
    monkeypatch.setattr(uploader, "_post", lambda task, **kw: posted.append(kw) or True)

    uploader._upload({
        "publication_id": 91,
        "dle_id": "dle-u1",
        "platform": "unisoc",
        "local_path": str(src),
        "destination_rel_path": rel,
        "root_plan_run_id": 700,
        "serial": serial,
        "event_dir": event_dir,
        "attempts": 0,
    })

    dest = nfs / rel
    assert dest.is_dir()
    assert (dest / "001-2026-12-18_10-30-00.tar.gz").read_bytes() == b"unisoc-evidence-bytes"
    assert len(posted) == 1
    assert posted[0]["state"] == "VERIFIED"
    assert (posted[0]["checksum"], posted[0]["size_bytes"]) == dir_sha256_and_size(src)


def test_dynamic_unisoc_dedup_first_capability_probe(tmp_path: Path, monkeypatch):
    """ADR-0062 D2.4 + D4.9：仅 Scan-Result-GT 含干净 release.json 且共享存储可写才上报 unisoc_dedup_first_v1。"""
    nfs = tmp_path / "nfs"
    nfs.mkdir()
    runner = UnisocScanRunner.instance()

    # 1) 无 release.json（旧 2026.12.07 形态）→ 不上报
    old_script = _write_fake_scan_result_script(tmp_path / "old_tool", with_release=False)
    runner.configure(result_python=sys.executable, result_script=str(old_script), force=True)
    assert probe_unisoc_dedup_first_host_status(runner=runner, shared_root=str(nfs))["capability"] is False

    # 2) git_dirty=True → 不上报
    dirty_script = _write_fake_scan_result_script(tmp_path / "dirty_tool", with_release=True, git_dirty=True)
    runner.configure(result_python=sys.executable, result_script=str(dirty_script), force=True)
    assert probe_unisoc_dedup_first_host_status(runner=runner, shared_root=str(nfs))["capability"] is False

    # 3) 干净 release.json + 共享存储可写 → 上报 unisoc_dedup_first_v1
    clean_script = _write_fake_scan_result_script(tmp_path / "clean_tool", with_release=True, git_dirty=False)
    runner.configure(result_python=sys.executable, result_script=str(clean_script), force=True)
    res = probe_unisoc_dedup_first_host_status(runner=runner, shared_root=str(nfs))
    assert res["ready"] is True and res["capability"] is True
    assert capabilities_for_host(unisoc_dedup_first_ready=True) == (*AGENT_CAPABILITIES, UNISOC_DEDUP_FIRST_V1)

    hb = collect_host_capability_heartbeat_fields(
        usbnet_runner=MagicMock(return_value=MagicMock(returncode=1, stdout="", stderr="")),
        flash_probe=lambda: {"ready": False, "capability": False},
        unisoc_dedup_first_probe=lambda: res,
    )
    assert UNISOC_DEDUP_FIRST_V1 in hb["capabilities"]


def test_scan_runner_execute_job_respects_explicit_platform(monkeypatch):
    """混合主机上 platform='unisoc' 轮次不得触发 MTK 扫描，反之亦然。"""
    mtk_calls: list[dict] = []
    unisoc_calls: list[dict] = []

    mtk = ScanRunner.instance()
    mtk._configured = True
    monkeypatch.setattr(mtk, "run_scan_and_upload", lambda *a, **kw: mtk_calls.append(kw))

    unisoc = UnisocScanRunner.instance()
    unisoc._result_python = sys.executable
    unisoc._result_script = "/fake/scan_result.py"
    monkeypatch.setattr(unisoc, "run_scan_and_upload", lambda *a, **kw: unisoc_calls.append(kw))

    ScanRunner._execute_job(_ScanJob(
        plan_run_id=801, host_id="h1", is_final=False,
        device_serials=("UNI_SN",), fact_round_id=10, platform="unisoc",
    ))
    assert mtk_calls == []
    assert len(unisoc_calls) == 1 and unisoc_calls[0]["device_serials"] == ("UNI_SN",)

    ScanRunner._execute_job(_ScanJob(
        plan_run_id=801, host_id="h1", is_final=False,
        device_serials=("MTK_SN",), fact_round_id=11, platform="mtk",
    ))
    assert len(mtk_calls) == 1 and len(unisoc_calls) == 1


def test_mtk_scan_runner_ignores_unisoc_events_for_empty_proof(monkeypatch):
    """ADR-0062 场景 18：混部 PlanRun 中展锐 DLE 不得阻断 MTK 零故障空回执。"""
    import backend.agent.scan_runner as scan_runner_mod

    runner = ScanRunner.instance()
    runner._configured = True
    monkeypatch.setattr(
        scan_runner_mod,
        "load_scan_events",
        lambda host_id, plan_run_id: [
            {"id": "dle-u1", "platform": "unisoc", "serial": "UNISOC_SN_1"},
            {"id": "dle-u2", "platform": "UNISOC", "serial": "UNISOC_SN_1"},
        ],
    )
    captured: dict = {}

    def _fake_local_scan(**kwargs):
        captured.update(kwargs)
        runner._last_empty_result_proof = "proven_empty"
        return None

    registered: list[tuple] = []
    monkeypatch.setattr(runner, "run_local_scan", _fake_local_scan)
    monkeypatch.setattr(
        runner,
        "_register_empty_receipt",
        lambda plan_run_id, host_id, fact_round_id: registered.append(
            (plan_run_id, host_id, fact_round_id)
        ),
    )

    runner.run_scan_and_upload(
        2337,
        "host-mixed-1",
        is_final=True,
        device_serials=("MTK_SN_1",),
        fact_round_id=2296,
    )
    assert captured["empty_result_proof_blocked"] is None
    assert runner._scan_events == []
    assert registered == [(2337, "host-mixed-1", 2296)]
