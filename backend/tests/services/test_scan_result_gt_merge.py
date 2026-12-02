"""Scan-Result-GT ``-merge_files_list`` 控制面集成契约测试（#4280）。

覆盖 ``DUElost/automation-toolkit#37``（``Scan-Result-GT/2026.12.01``）与
控制面 ``ScanResultGtMergeEngine`` / ``_run_unisoc_merge_sync`` 之间的真实 CLI
契约：

- 假 ``scan_result.py`` 与真实工具同态：对平铺 ``*_org.xls`` 传 ``-d`` 必以
  ``exit 1`` 拒收（``ERROR: no {version}/{device}/ problem directories found``），
  只接受 ``-merge_files_list <listfile>``（配合可选 ``-o <output_dir>``）；
- 复现 PlanRun 1750 3-host 归并（37 条问题、Assert 1 条 / Count 572 / DeviceCount 9
  由 ``Device_id:`` 与 ``DeviceCount`` 还原）；
- 验证中心输入 ``*_org.xls`` 原件字节不变、UTF-8 临时清单在 ``finally`` 清理、
  ``_exclusive_merge_tool_lock`` 串行护栏、无中心回落、非零退出/stderr 报错清理。
"""
from __future__ import annotations

import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import xlrd
from sqlalchemy import select

from backend.models.plan_run_artifact import PlanRunArtifact
from backend.services import dedup_scan as ds
from backend.tests.script_package_site import Site

_REALISTIC_GT_CLI_SCRIPT = '''
import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

import xlrd
import xlwt


def _extract_devices(row: dict, file_idx: int) -> set[str]:
    detail = str(row.get("Detail") or "")
    matches = re.findall(r"Device_id:\\s*([^\\s,;]+)", detail)
    if matches:
        return set(matches)
    raw = row.get("DeviceCount") or 0
    try:
        n = int(float(raw))
    except (TypeError, ValueError):
        n = 0
    return {f"anon:{file_idx}:{i}" for i in range(max(n, 0))}


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("-d", "--dir", dest="scan_dir")
    group.add_argument("-merge_files_list", dest="merge_files_list")
    parser.add_argument("-o", "--output-dir", dest="output_dir")
    args = parser.parse_args()

    if args.scan_dir:
        if args.output_dir:
            print("ERROR: -o/--output-dir is only valid with -merge_files_list", file=sys.stderr)
            return 2
        scan_dir = Path(args.scan_dir)
        # 真实 Scan-Result-GT 的 -d 要求 {version}/{device}/ 两层目录树；
        # 控制面平铺 *_org.xls 副本不满足该树形，直接退出码 1。
        has_tree = any(
            sub.is_dir() and any(dev.is_dir() for dev in sub.iterdir())
            for sub in scan_dir.iterdir()
        ) if scan_dir.is_dir() else False
        if not has_tree:
            print(
                f"ERROR: no {{version}}/{{device}}/ problem directories found under {scan_dir}",
                file=sys.stderr,
            )
            return 1
        return 0

    listfile = Path(args.merge_files_list)
    paths = [
        line.strip()
        for line in listfile.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not paths:
        print("ERROR: empty merge_files_list", file=sys.stderr)
        return 1

    groups: dict = {}
    devices: dict = {}
    order: list = []
    headers: list = []
    for file_idx, raw_path in enumerate(paths):
        xls = Path(raw_path)
        if not xls.is_file():
            print(f"ERROR: input xls not found: {xls}", file=sys.stderr)
            return 1
        book = xlrd.open_workbook(str(xls))
        sheet = book.sheet_by_index(0)
        headers = [str(sheet.cell_value(0, c)).strip() for c in range(sheet.ncols)]
        for r in range(1, sheet.nrows):
            row = {headers[c]: sheet.cell_value(r, c) for c in range(sheet.ncols)}
            key = (
                row.get("ExpClass"),
                row.get("ExpType"),
                row.get("Detail"),
                row.get("CurProcess"),
                row.get("Package"),
            )
            if key not in groups:
                groups[key] = dict(row)
                groups[key]["Count"] = 0
                devices[key] = set()
                order.append(key)
            groups[key]["Count"] += int(float(row.get("Count") or 0))
            devices[key].update(_extract_devices(row, file_idx))

    if args.output_dir:
        out_dir = Path(args.output_dir)
    else:
        ts = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
        out_dir = Path.cwd() / "merge_result" / ts
    out_dir.mkdir(parents=True, exist_ok=True)
    wb = xlwt.Workbook()
    ws = wb.add_sheet("aeeexp")
    if not headers:
        headers = list(groups[order[0]].keys()) if order else ["ExpClass", "Count", "DeviceCount"]
    for c, header in enumerate(headers):
        ws.write(0, c, header)
    for r, key in enumerate(order, start=1):
        row = dict(groups[key])
        row["DeviceCount"] = len(devices[key])
        for c, header in enumerate(headers):
            ws.write(r, c, row.get(header, ""))
    wb.save(str(out_dir / "Result_MergeFiles.xls"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _install_gt_site(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script_body: str = _REALISTIC_GT_CLI_SCRIPT,
) -> Path:
    site = Site(tmp_path)
    site.add(
        "Scan-Result-GT",
        "2026.12.01",
        {"scan_result.py": script_body},
        script="scan_result.py",
        kind="tool",
    )
    for key, value in site.env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(
        "STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF",
        "Scan-Result-GT/2026.12.01",
    )
    cache_root = tmp_path / "tools_cache"
    monkeypatch.setenv("STP_TOOLS_CACHE_ROOT", str(cache_root))
    return cache_root


def test_gt_cli_rejects_d_on_flat_org_xls_with_rc1(tmp_path: Path):
    """与真实 Scan-Result-GT 同态：-d 面对平铺 *_org.xls 必退出码 1。"""
    script = tmp_path / "scan_result.py"
    script.write_text(_REALISTIC_GT_CLI_SCRIPT, encoding="utf-8")
    flat_dir = tmp_path / "flat_staging"
    flat_dir.mkdir()
    ds.write_dedup_xls(
        flat_dir / "host-a_org.xls",
        [{"ExpClass": "Assert", "Detail": "Check failed", "Count": 10, "DeviceCount": 1}],
    )

    proc = subprocess.run(
        [sys.executable, str(script), "-d", str(flat_dir)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert "ERROR:" in proc.stderr


def test_run_merge_sync_unisoc_1750_3host_replay_merge_files_list(
    db_session, sample_plan_run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """PlanRun 1750 3-host 回放：37 问题 / Assert=1 / Count=572 / DeviceCount=9。"""
    run_id = sample_plan_run.id
    center = tmp_path / "center"
    center.mkdir()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))
    monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_PYTHON", raising=False)
    monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", raising=False)

    _install_gt_site(tmp_path, monkeypatch)

    # 3 hosts 合计 37 个去重问题（1 个跨 3 台共 9 设备的 Assert 累计 572 次 + 36 个其他问题）
    host_rows: dict[str, list[dict]] = {
        "host-1": [
            {
                "ExpClass": "Assert",
                "ExpType": "assert",
                "Detail": "Check failed: mNative == 1",
                "CurProcess": "system_server",
                "Package": "android",
                "Path": "/agent/h1/.stp-scan/e1/aee_exp/db/main.dbg",
                "Count": 200,
                "DeviceCount": 3,
            },
        ],
        "host-2": [
            {
                "ExpClass": "Assert",
                "ExpType": "assert",
                "Detail": "Check failed: mNative == 1",
                "CurProcess": "system_server",
                "Package": "android",
                "Path": "/agent/h2/.stp-scan/e2/aee_exp/db/main.dbg",
                "Count": 190,
                "DeviceCount": 3,
            },
        ],
        "host-3": [
            {
                "ExpClass": "Assert",
                "ExpType": "assert",
                "Detail": "Check failed: mNative == 1",
                "CurProcess": "system_server",
                "Package": "android",
                "Path": "/agent/h3/.stp-scan/e3/aee_exp/db/main.dbg",
                "Count": 182,
                "DeviceCount": 3,
            },
        ],
    }

    hosts = ("host-1", "host-2", "host-3")
    for idx in range(36):
        host = hosts[idx % 3]
        host_rows[host].append(
            {
                "ExpClass": "NativeCrash" if idx % 2 == 0 else "JavaCrash",
                "ExpType": "native" if idx % 2 == 0 else "java",
                "Detail": f"Issue #{idx + 1} in {host}",
                "CurProcess": f"proc_{idx}",
                "Package": f"pkg.{idx}",
                "Path": f"/agent/{host}/.stp-scan/e_{idx}/aee_exp/db/main.dbg",
                "Count": 1,
                "DeviceCount": 1,
            }
        )

    watermark = datetime.now(timezone.utc) - timedelta(hours=1)
    original_bytes: dict[str, bytes] = {}
    for host, rows in host_rows.items():
        org_path = (
            center / "dedup" / str(run_id) / "scan" / "unisoc" / f"{host}_org.xls"
        )
        ds.write_dedup_xls(org_path, rows)
        original_bytes[host] = org_path.read_bytes()
        db_session.add(
            PlanRunArtifact(
                plan_run_id=run_id,
                host_id=host,
                storage_uri=str(org_path),
                artifact_type=ds.ARTIFACT_TYPE_SCAN,
                size_bytes=org_path.stat().st_size,
                created_at=watermark,
            )
        )
    db_session.commit()

    seen_argv: list[list[str]] = []
    lock_events: list[str] = []
    real_subprocess_run = subprocess.run
    real_lock = ds._exclusive_merge_tool_lock

    @contextmanager
    def _spy_lock(lock_dir: Path):
        lock_events.append(f"enter:{lock_dir}")
        with real_lock(lock_dir):
            yield
        lock_events.append(f"exit:{lock_dir}")

    def _spy_run(argv, **kwargs):
        seen_argv.append(list(argv))
        return real_subprocess_run(argv, **kwargs)

    tmp_root = tmp_path / "run_tmp"
    tmp_root.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_root))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_root))

    with patch.object(ds, "_exclusive_merge_tool_lock", side_effect=_spy_lock), \
         patch("backend.services.dedup_scan.subprocess.run", side_effect=_spy_run):
        assert ds.run_merge_sync(
            run_id, platform="unisoc", round_started_at=watermark,
        ) == "ok"

    # 必须走 -merge_files_list + -o，绝不走 -d 或 -side
    assert len(seen_argv) == 1
    argv = seen_argv[0]
    assert "-merge_files_list" in argv
    assert "-o" in argv
    assert "-d" not in argv
    assert "-side" not in argv

    # 持锁执行
    assert len(lock_events) == 2
    assert lock_events[0].startswith("enter:") and lock_events[1].startswith("exit:")

    # 临时 listfile 与发布后的 -o 临时目录都已清理
    assert list(tmp_root.iterdir()) == []

    # 中心原件字节级不可变
    for host, blob in original_bytes.items():
        org_path = (
            center / "dedup" / str(run_id) / "scan" / "unisoc" / f"{host}_org.xls"
        )
        assert org_path.read_bytes() == blob

    merge_uris = db_session.execute(
        select(PlanRunArtifact.storage_uri).where(
            PlanRunArtifact.plan_run_id == run_id,
            PlanRunArtifact.artifact_type == ds.ARTIFACT_TYPE_MERGE,
        )
    ).scalars().all()
    expected_uri = str(
        center / "dedup" / str(run_id) / "merge" / "unisoc" / "Result_MergeFiles.xls"
    )
    assert merge_uris == [expected_uri]

    book = xlrd.open_workbook(expected_uri)
    sheet = book.sheet_by_index(0)
    headers = [str(sheet.cell_value(0, c)).strip() for c in range(sheet.ncols)]
    rows = [
        {headers[c]: sheet.cell_value(r, c) for c in range(sheet.ncols)}
        for r in range(1, sheet.nrows)
    ]
    assert len(rows) == 37
    asserts = [r for r in rows if r["ExpClass"] == "Assert"]
    assert len(asserts) == 1
    assert int(float(asserts[0]["Count"])) == 572
    assert int(float(asserts[0]["DeviceCount"])) == 9


def test_run_merge_sync_unisoc_no_center_preserves_output_dir_and_cleans_listfile(
    db_session, sample_plan_run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """未配置中心存储时保留 -o 输出目录作为交付物，但仍清理临时 listfile。"""
    run_id = sample_plan_run.id
    monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
    monkeypatch.delenv("STP_CENTER_STORAGE_ROOT", raising=False)
    _install_gt_site(tmp_path, monkeypatch)

    org_path = (
        tmp_path / "local_scan" / "dedup" / str(run_id) / "scan" / "unisoc" / "host-a_org.xls"
    )
    ds.write_dedup_xls(
        org_path,
        [{"ExpClass": "Assert", "Detail": "Check failed", "Count": 5, "DeviceCount": 1}],
    )
    watermark = datetime.now(timezone.utc) - timedelta(hours=1)
    db_session.add(
        PlanRunArtifact(
            plan_run_id=run_id,
            host_id="host-a",
            storage_uri=str(org_path),
            artifact_type=ds.ARTIFACT_TYPE_SCAN,
            size_bytes=org_path.stat().st_size,
            created_at=watermark,
        )
    )
    db_session.commit()

    tmp_root = tmp_path / "run_tmp"
    tmp_root.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_root))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_root))

    assert ds.run_merge_sync(
        run_id, platform="unisoc", round_started_at=watermark,
    ) == "ok"

    merge_uris = db_session.execute(
        select(PlanRunArtifact.storage_uri).where(
            PlanRunArtifact.plan_run_id == run_id,
            PlanRunArtifact.artifact_type == ds.ARTIFACT_TYPE_MERGE,
        )
    ).scalars().all()
    assert len(merge_uris) == 1
    out_file = Path(merge_uris[0])
    assert out_file.is_file()
    assert out_file.name == "Result_MergeFiles.xls"
    # listfile 已删；只留输出目录本身
    assert [p.name for p in tmp_root.iterdir()] == [out_file.parent.name]


def test_run_merge_sync_unisoc_cleans_listfile_and_output_on_error(
    db_session, sample_plan_run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """exit 0 但 stderr 报错或非零退出均抛 RuntimeError，且清理 listfile 与 -o 目录。"""
    run_id = sample_plan_run.id
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(tmp_path / "center"))
    (tmp_path / "center").mkdir()
    _install_gt_site(
        tmp_path,
        monkeypatch,
        script_body=(
            "import sys\n"
            "print('ERROR: simulated GT failure', file=sys.stderr)\n"
            "sys.exit(0)\n"
        ),
    )

    org_path = tmp_path / "center" / "dedup" / str(run_id) / "scan" / "unisoc" / "h_org.xls"
    ds.write_dedup_xls(
        org_path,
        [{"ExpClass": "Assert", "Detail": "x", "Count": 1, "DeviceCount": 1}],
    )
    watermark = datetime.now(timezone.utc) - timedelta(hours=1)
    db_session.add(
        PlanRunArtifact(
            plan_run_id=run_id,
            host_id="h",
            storage_uri=str(org_path),
            artifact_type=ds.ARTIFACT_TYPE_SCAN,
            size_bytes=org_path.stat().st_size,
            created_at=watermark,
        )
    )
    db_session.commit()

    tmp_root = tmp_path / "run_tmp"
    tmp_root.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_root))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_root))

    with pytest.raises(RuntimeError, match="reported errors in stderr"):
        ds.run_merge_sync(run_id, platform="unisoc", round_started_at=watermark)

    assert list(tmp_root.iterdir()) == []
