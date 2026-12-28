"""#4707：展锐 uniview 归档物理类型与内容完整性校验纯逻辑单测。

覆盖验收清单 §4.1 的纯逻辑部分（目录态 `.tar.gz/`、空壳展开目录、
截断/损坏 regular `.tar.gz`）以及 `unisoc_event_evidence()` 的收口。
"""

from __future__ import annotations

import gzip
import io
import tarfile
from pathlib import Path

from backend.agent.contracts.evidence import (
    UNISOC_EVENT_META_FILENAME,
    evidence_complete,
    unisoc_event_evidence,
    validate_uniview_archive,
)


def _tar_raw(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _tar_gz(members: dict[str, bytes]) -> bytes:
    return gzip.compress(_tar_raw(members))


def _write_event_info(event_dir: Path) -> None:
    (event_dir / "unievent_info").write_text(
        '{"kick_datetime":"2026-12-23_23:01:05.984"}\n', encoding="utf-8",
    )


def test_expanded_tar_gz_directory_is_valid_expanded_dir(tmp_path: Path):
    """目录态 `001-...tar.gz/` 是合法展开归档，不得按文件后缀猜类型。"""
    arch = tmp_path / "001-2026-12-23_23-01-05.tar.gz"
    arch.mkdir()
    (arch / "exp_main.txt").write_text("meta", encoding="utf-8")
    (arch / "DUMPSYS_ACTIVITY").write_text("payload", encoding="utf-8")

    result = validate_uniview_archive(arch)

    assert result["ok"] is True
    assert result["kind"] == "expanded_dir"
    assert result["committed"] is True
    assert result["payload_files"] == 1
    assert result["reason"] is None

    # 无后缀工作目录同规则通过校验，但不是提交态。
    work = tmp_path / "002-2026-12-23_23-01-06"
    work.mkdir()
    (work / "DUMPSYS_WINDOW").write_text("payload", encoding="utf-8")
    work_result = validate_uniview_archive(work)
    assert work_result["ok"] is True
    assert work_result["kind"] == "expanded_dir"
    assert work_result["committed"] is False


def test_shell_only_expanded_dir_is_meta_only_and_incomplete(tmp_path: Path):
    """仅壳文件/0 字节文件/空子目录 ⇒ meta_only，证据层不得判 primary_archive。"""
    event_dir = tmp_path / "Jank.102200004-2026-12-23-230105"
    event_dir.mkdir()
    _write_event_info(event_dir)
    (event_dir / UNISOC_EVENT_META_FILENAME).write_text(
        '{"tar_expected": true, "payload_oversized_skipped": false}',
        encoding="utf-8",
    )
    arch = event_dir / "001-2026-12-23_23-01-05"
    arch.mkdir()
    (arch / "exp_main.txt").write_text("meta", encoding="utf-8")
    (arch / "exp_detail.txt").write_text("detail", encoding="utf-8")
    (arch / "NOT_DUMPED_FILES_RECORD").write_text("record", encoding="utf-8")
    (arch / "empty.bin").write_bytes(b"")
    (arch / "SYS_WINSCOPE").mkdir()

    result = validate_uniview_archive(arch)
    assert result["ok"] is False
    assert result["kind"] == "meta_only"
    assert result["payload_files"] == 0

    evidence = unisoc_event_evidence(event_dir)
    assert evidence["unievent_info"] is True
    assert evidence["primary_archive"] is False
    assert evidence_complete(evidence) is False


def test_truncated_or_corrupt_regular_tar_gz_rejected(tmp_path: Path):
    """截断 gzip / 截断 tar / 坏 gzip 一律 corrupt，证据层 primary_archive=False。"""
    raw = _tar_raw({"001-2026-12-23_22-35-58/DUMPSYS_WINDOW": b"W" * 2048})
    gz = gzip.compress(raw)
    bad_gz = bytearray(gz)
    bad_gz[-5] ^= 0xFF

    event_dir = tmp_path / "JE.103000004-2026-12-23-223558"
    event_dir.mkdir()
    _write_event_info(event_dir)
    arch = event_dir / "001-2026-12-23_22-35-58.tar.gz"

    for payload in (gz[: len(gz) // 2], gzip.compress(raw[:300]), bytes(bad_gz)):
        arch.write_bytes(payload)
        result = validate_uniview_archive(arch)
        assert result["ok"] is False
        assert result["kind"] == "corrupt"
        evidence = unisoc_event_evidence(event_dir)
        assert evidence["primary_archive"] is False
        assert evidence_complete(evidence) is False


def test_valid_regular_tar_gz_requires_real_payload(tmp_path: Path):
    """合法 gzip+tar 需含非壳非零字节成员；仅有壳成员的 tar 不得判完整。"""
    event_dir = tmp_path / "JE.103000004-2026-12-23-223558"
    event_dir.mkdir()
    _write_event_info(event_dir)
    arch = event_dir / "001-2026-12-23_22-35-58.tar.gz"

    arch.write_bytes(_tar_gz({"exp_main.txt": b"meta"}))
    shell_only = validate_uniview_archive(arch)
    assert shell_only["ok"] is False
    assert shell_only["kind"] == "meta_only"
    assert unisoc_event_evidence(event_dir)["primary_archive"] is False

    arch.write_bytes(_tar_gz({"001-2026-12-23_22-35-58/DUMPSYS_WINDOW": b"payload"}))
    valid = validate_uniview_archive(arch)
    assert valid["ok"] is True
    assert valid["kind"] == "tar_gz"
    assert valid["committed"] is True
    assert valid["payload_files"] == 1
    evidence = unisoc_event_evidence(event_dir)
    assert evidence["primary_archive"] is True
    assert evidence_complete(evidence) is True


def test_symlink_archive_rejected(tmp_path: Path):
    real = tmp_path / "real_payload"
    real.write_bytes(b"payload")
    link = tmp_path / "001-2026-12-23_22-35-58.tar.gz"
    link.symlink_to(real)

    result = validate_uniview_archive(link)
    assert result["ok"] is False
    assert result["committed"] is False


def test_reboot_tar_expected_false_exemption_preserved(tmp_path: Path):
    """既有 Reboot 无 tar 豁免（meta tar_expected=False 且未 oversized）保持不变。"""
    event_dir = tmp_path / "Reboot.103000002-2026-12-18-090000"
    event_dir.mkdir()
    _write_event_info(event_dir)
    (event_dir / UNISOC_EVENT_META_FILENAME).write_text(
        '{"tar_expected": false, "payload_oversized_skipped": false}',
        encoding="utf-8",
    )

    evidence = unisoc_event_evidence(event_dir)
    assert evidence["primary_archive"] is True
    assert evidence_complete(evidence) is True
