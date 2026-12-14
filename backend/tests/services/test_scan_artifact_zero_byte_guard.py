"""单测：控制面登记扫描报表时拒绝 0 字节残缺 *_org.xls（legacy 扫盘 + manifest 分片双路径）。"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.services.dedup_scan import (
    _register_manifest_artifacts,
    _register_scan_artifacts_from_nfs,
)


def test_register_scan_artifacts_from_nfs_skips_zero_byte_xls(tmp_path: Path, caplog):
    dedup_dir = tmp_path / "dedup" / "2205" / "mtk"
    dedup_dir.mkdir(parents=True)
    bad = dedup_dir / "host-86_Result_None_None_MonkeyAEE_SH_20261212_221406_org.xls"
    bad.write_bytes(b"")
    good = dedup_dir / "host-87_Result_None_None_MonkeyAEE_SH_20261212_221406_org.xls"
    good.write_bytes(b"valid-xls-bytes")

    db = MagicMock()
    inserted: list[tuple[str, int]] = []

    def fake_insert(_db, _run_id, uri, *, host_id, size_bytes, scan_round_id):
        inserted.append((str(uri), int(size_bytes)))
        return True

    caplog.set_level(logging.WARNING)
    with patch("backend.services.dedup_scan._insert_artifact_row", side_effect=fake_insert):
        count = _register_scan_artifacts_from_nfs(db, 2205, dedup_dir)

    assert count == 1
    assert inserted == [(str(good), len(b"valid-xls-bytes"))]
    assert "scan_artifact_zero_byte_skipped" in caplog.text
    db.commit.assert_called_once()


def test_register_manifest_artifacts_skips_zero_byte_entry(tmp_path: Path, caplog):
    db = MagicMock()
    inserted: list[tuple[str, int]] = []

    def fake_insert(_db, _run_id, uri, *, host_id, size_bytes, scan_round_id):
        inserted.append((str(uri), int(size_bytes)))
        return True

    entries = [
        {
            "host_id": "host-86",
            "platform": "mtk",
            "file_key": "mtk/host-86_Result_zero_org.xls",
            "size_bytes": 0,
            "registerable": True,
        },
        {
            "host_id": "host-87",
            "platform": "mtk",
            "file_key": "mtk/host-87_Result_ok_org.xls",
            "size_bytes": 1024,
            "registerable": True,
        },
        {
            "host_id": "host-88",
            "platform": "mtk",
            "file_key": "mtk/host-88_Result_not_reg.xls",
            "size_bytes": 0,
            "registerable": False,
        },
    ]

    caplog.set_level(logging.WARNING)
    with patch("backend.services.dedup_scan._insert_artifact_row", side_effect=fake_insert):
        count = _register_manifest_artifacts(
            db, 2205, str(tmp_path), entries, scan_round_id="r1",
        )

    assert count == 1
    assert len(inserted) == 1
    assert inserted[0][0].endswith("mtk/host-87_Result_ok_org.xls")
    assert inserted[0][1] == 1024
    assert "scan_manifest_artifact_zero_byte_skipped" in caplog.text
    db.commit.assert_called_once()
