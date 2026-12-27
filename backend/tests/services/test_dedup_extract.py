"""Tests for ADR-0025 selective dedup upload/extract helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from backend.agent.contracts.aee_event_dirs import event_dir_basename_from_path
from backend.models.device_log_event import DeviceLogEvent
from backend.models.enums import EventState
from backend.models.plan_run_artifact import PlanRunArtifact
from backend.services.dedup_extract import (
    parse_event_dir_names_from_xls,
    run_extract_sync,
)
from backend.services.device_log_event import associate_unassigned_events_to_plan_run


def test_event_dir_basename_from_path_compact():
    assert event_dir_basename_from_path(
        "/mnt/hdd/f/s/2026_0629_174940_206_db.74.ANR/__exp_main.txt"
    ) == "2026_0629_174940_206_db.74.ANR"


def test_parse_event_dir_names_from_xls_filters_foreign_serial(tmp_path):
    xlwt = pytest.importorskip("xlwt")
    xls_path = tmp_path / "org.xls"
    book = xlwt.Workbook()
    sheet = book.add_sheet("Sheet1")
    sheet.write(0, 0, "Path")
    sheet.write(0, 1, "Detail")
    sheet.write(
        1, 0,
        "/hdd/V551A_0808_MonkeyAEEinfo/0000NX2622000670/2026_0808_010203_001_db.00.ANR/__exp_main.txt",
    )
    sheet.write(1, 1, "Device_id: 0000NX2622000670\nver")
    sheet.write(
        2, 0,
        "/hdd/V551A_0808_MonkeyAEEinfo/0000NX2622000662/2026_0808_010203_002_db.00.ANR/__exp_main.txt",
    )
    sheet.write(2, 1, "Device_id: 0000NX2622000662\nver")
    book.save(str(xls_path))

    names = parse_event_dir_names_from_xls(
        xls_path, allowed_serials=["0000NX2622000670"],
    )
    assert names == {"2026_0808_010203_001_db.00.ANR"}


def test_parse_event_dir_names_from_xls_empty_serials_keeps_none(tmp_path):
    xlwt = pytest.importorskip("xlwt")
    xls_path = tmp_path / "org.xls"
    book = xlwt.Workbook()
    sheet = book.add_sheet("Sheet1")
    sheet.write(0, 0, "Path")
    sheet.write(
        1, 0,
        "/hdd/f/0000NX2622000670/2026_0808_010203_001_db.00.ANR/__exp_main.txt",
    )
    book.save(str(xls_path))

    assert parse_event_dir_names_from_xls(xls_path, allowed_serials=[]) == set()


def test_parse_event_dir_names_from_xls_reads_path_column(tmp_path):
    xlwt = pytest.importorskip("xlwt")
    xls_path = tmp_path / "merge.xls"
    book = xlwt.Workbook()
    sheet = book.add_sheet("Sheet1")
    sheet.write(0, 0, "Path")
    sheet.write(0, 1, "ExpClass")
    sheet.write(
        1, 0,
        "/mnt/hdd/f/s/2026_0629_002306_121_db.71.JE/__exp_main.txt",
    )
    sheet.write(2, 0, "/mnt/hdd/f/s/2026_0629_004958_550_db.72.JE/main.dbg")
    sheet.write(3, 0, "/data/aee_exp/db.legacy")
    book.save(str(xls_path))

    names = parse_event_dir_names_from_xls(xls_path)
    assert names == {
        "2026_0629_002306_121_db.71.JE",
        "2026_0629_004958_550_db.72.JE",
    }


@pytest.mark.parametrize(
    ("header", "warns"),
    [
        ("Path", False),
        (" path ", False),     # 大小写与首尾空白容忍
        ("FilePath", True),    # 改名 → 必须留痕
        ("\ufeffPath", True),  # BOM：str.strip() 不剥，落进按名依赖的盲区
    ],
)
def test_parse_event_dir_names_xls_path_column_drift_is_visible(
    tmp_path, caplog, header, warns,
):
    """#2256：取不到 Path 列时不再静默返回空集——调用方把空集读作「本轮无事件」。

    工具已实证会改写表头（UNISOC 输入输出成 MTK 形态），本仓库按列名消费；
    「表头漂移」与「本轮确实无事件」必须能从日志里分辨。
    """
    import logging

    xlwt = pytest.importorskip("xlwt")
    xls_path = tmp_path / "merge.xls"
    book = xlwt.Workbook()
    sheet = book.add_sheet("Sheet1")
    sheet.write(0, 0, header)
    sheet.write(1, 0, "/mnt/hdd/f/s/2026_0629_002306_121_db.71.JE/__exp_main.txt")
    book.save(str(xls_path))

    with caplog.at_level(logging.WARNING, logger="backend.services.dedup_extract"):
        names = parse_event_dir_names_from_xls(xls_path)

    drift = [
        record for record in caplog.records
        if record.getMessage().startswith("dedup_xls_path_column_missing")
    ]
    assert bool(drift) is warns
    if warns:
        assert names == set()
        # 留痕带实际表头（不可见字符在日志里是转义形态，故比参数而非文本）。
        assert header in drift[0].args[1]
    else:
        assert names == {"2026_0629_002306_121_db.71.JE"}


def test_run_extract_sync_uses_dle_remote_paths_only(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """#213 B1/B4: extract copies only DLE remote_path dirs, not merge-xls Path names."""
    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    jira = nfs / "jira" / str(sample_plan_run.id)
    keep = devices / "2026_0629_002306_121_db.71.JE"
    skip = devices / "2026_0603_030136_973_db.38.JE"
    keep.mkdir(parents=True)
    skip.mkdir(parents=True)
    (keep / "main.dbg").write_text("keep", encoding="utf-8")
    (skip / "main.dbg").write_text("skip", encoding="utf-8")

    # Merge artifact must exist; Path column is ignored for event discovery (B1).
    merge_xls = tmp_path / "Result_MergeFiles.xls"
    merge_xls.write_bytes(b"fake-merge-xls")

    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_xls),
        artifact_type="merge_result_xls",
        size_bytes=200,
    ))
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="JE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path=str(keep),
        remote_path=str(keep),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    db_session.commit()

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    extracted = run_extract_sync(sample_plan_run.id)

    assert extracted == 2  # keep dir + merge xls
    assert (jira / "2026_0629_002306_121_db.71.JE" / "main.dbg").read_text(
        encoding="utf-8",
    ) == "keep"
    assert not (jira / "2026_0603_030136_973_db.38.JE").exists()
    assert (jira / "Result_MergeFiles.xls").is_file()
    # #3013：extract 成功后登记 extract_bundle（独立 SessionLocal commit）
    db_session.expire_all()
    bundle = db_session.query(PlanRunArtifact).filter_by(
        plan_run_id=sample_plan_run.id,
        artifact_type="extract_bundle",
    ).one()
    assert bundle.storage_uri == str(jira)
    assert bundle.size_bytes and bundle.size_bytes > 0


def test_run_extract_sync_writes_run_context_extract(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """#300 P3-4: extract 完成后 run_context.extract 记录 targets/copied/missing。"""
    from backend.models.plan_run import PlanRun

    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    jira = nfs / "jira" / str(sample_plan_run.id)
    keep = devices / "2026_0629_002306_121_db.71.JE"
    keep.mkdir(parents=True)
    (keep / "main.dbg").write_text("keep", encoding="utf-8")

    merge_xls = tmp_path / "Result_MergeFiles.xls"
    merge_xls.write_bytes(b"fake-merge-xls")
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_xls),
        artifact_type="merge_result_xls",
        size_bytes=200,
    ))
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="JE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path=str(keep),
        remote_path=str(keep),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    # NFS 上缺失的 remote path —— 计入 missing 缺口。
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="NE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path="/tmp/local",
        remote_path=str(devices / "missing_dir"),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    db_session.commit()

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    extracted = run_extract_sync(sample_plan_run.id)

    assert extracted == 2  # keep dir + merge xls
    assert (jira / "2026_0629_002306_121_db.71.JE" / "main.dbg").is_file()
    db_session.expire_all()
    pr = db_session.get(PlanRun, sample_plan_run.id)
    summary = pr.run_context["extract"]
    assert summary["targets"] == 2
    assert summary["copied"] == 1
    assert summary["missing"] == 1
    # #2186：缺口清单与总数（与 missing 同源，不互相矛盾）
    assert summary["missing_items"] == [str(devices / "missing_dir")]
    assert summary["missing_total"] == 1
    assert summary["merge_xls_copied"] == 1
    assert summary["archived"] == 1


def test_run_extract_sync_missing_items_are_bounded(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """#2186：缺口清单必须有界——每一条都是完整 NFS 路径，无界清单会随 fleet 线性增长。

    只留存前 ``_MISSING_ITEMS_MAX`` 条 + 总数，前端据此显示"还有 N 条未列出"。
    """
    from backend.services.dedup_extract import _MISSING_ITEMS_MAX

    from backend.models.plan_run import PlanRun

    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    devices.mkdir(parents=True)
    merge_xls = tmp_path / "Result_MergeFiles.xls"
    merge_xls.write_bytes(b"fake-merge-xls")
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_xls),
        artifact_type="merge_result_xls",
        size_bytes=200,
    ))

    total_missing = _MISSING_ITEMS_MAX + 5
    expected = set()
    for i in range(total_missing):
        path = str(devices / f"missing_dir_{i:02d}")
        expected.add(path)
        db_session.add(DeviceLogEvent(
            id=uuid4(),
            serial=sample_device.serial,
            platform="MTK",
            event_type="NE",
            detected_at=datetime.now(timezone.utc),
            state=EventState.REMOTE.value,
            local_path="/tmp/local",
            remote_path=path,
            plan_run_id=sample_plan_run.id,
            host_id=sample_host.id,
        ))
    db_session.commit()

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    run_extract_sync(sample_plan_run.id)

    db_session.expire_all()
    summary = db_session.get(PlanRun, sample_plan_run.id).run_context["extract"]
    assert summary["missing"] == total_missing
    assert summary["missing_total"] == total_missing
    items = summary["missing_items"]
    assert len(items) == _MISSING_ITEMS_MAX
    assert len(set(items)) == len(items)          # 去重
    assert set(items) <= expected                 # 只来自真实缺口路径
    assert len(items) < summary["missing_total"]  # 截断确实发生（前端据此显示"还有 N 条"）


def test_run_extract_sync_missing_items_dedupe_same_path(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """同一 remote_path 挂多条 DLE 行：缺口**计数**如实为 2，清单只记一条。

    计数口径不能因去重而变小（那会与既有 "missing" 语义冲突），清单去重只为可读。
    """
    from backend.models.plan_run import PlanRun

    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    devices.mkdir(parents=True)
    merge_xls = tmp_path / "Result_MergeFiles.xls"
    merge_xls.write_bytes(b"fake-merge-xls")
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_xls),
        artifact_type="merge_result_xls",
        size_bytes=200,
    ))
    dup = str(devices / "dup_dir")
    for _ in range(2):
        db_session.add(DeviceLogEvent(
            id=uuid4(),
            serial=sample_device.serial,
            platform="MTK",
            event_type="NE",
            detected_at=datetime.now(timezone.utc),
            state=EventState.REMOTE.value,
            local_path="/tmp/local",
            remote_path=dup,
            plan_run_id=sample_plan_run.id,
            host_id=sample_host.id,
        ))
    db_session.commit()

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    run_extract_sync(sample_plan_run.id)

    db_session.expire_all()
    summary = db_session.get(PlanRun, sample_plan_run.id).run_context["extract"]
    assert summary["missing"] == 2
    assert summary["missing_total"] == 2
    assert summary["missing_items"] == [dup]


def test_summarize_upload_states_groups_by_state(
    db_session, sample_plan_run, sample_host, sample_device,
):
    """#300 P3-2: upload_summary 按 state 分组，pending/remote 为聚合口径。"""
    from backend.services.device_log_event import summarize_upload_states

    now = datetime.now(timezone.utc)
    for state in (
        EventState.LOCAL,
        EventState.UPLOAD_PENDING,
        EventState.UPLOAD_FAILED,
        EventState.REMOTE,
        EventState.ARCHIVED,
    ):
        db_session.add(DeviceLogEvent(
            id=uuid4(),
            serial=sample_device.serial,
            platform="MTK",
            event_type="JE",
            detected_at=now,
            state=state.value,
            local_path="/tmp/x",
            plan_run_id=sample_plan_run.id,
            host_id=sample_host.id,
        ))
    db_session.commit()

    summary = summarize_upload_states(db_session, sample_plan_run.id)
    assert summary["total"] == 5
    assert summary["local"] == 1
    assert summary["pending"] == 2  # UPLOAD_PENDING + UPLOAD_FAILED
    assert summary["failed"] == 1
    assert summary["remote"] == 2   # REMOTE + ARCHIVED
    assert summary["archived"] == 1


def test_write_run_context_section_preserves_existing_keys(db_session, sample_plan_run):
    """#300: 分段写入只覆盖目标键，不动 run_context 既有内容。"""
    from backend.models.plan_run import PlanRun
    from backend.services.plan_run_context import write_run_context_section

    sample_plan_run.run_context = {"note": "keep-me"}
    db_session.commit()

    assert write_run_context_section(
        db_session, sample_plan_run.id, "upload_summary", {"total": 0},
    ) is True
    db_session.expire_all()
    pr = db_session.get(PlanRun, sample_plan_run.id)
    assert pr.run_context["note"] == "keep-me"
    assert pr.run_context["upload_summary"] == {"total": 0}


def test_run_extract_sync_rejects_non_integer_plan_run_id(db_session):
    """CodeQL #70: plan_run_id must normalize to an int before path construction."""
    from backend.core.artifact_paths import ArtifactPathError

    with pytest.raises(ArtifactPathError):
        run_extract_sync("1/../../outside")  # type: ignore[arg-type]


def test_associate_unassigned_by_job_then_extract(
    db_session,
    sample_plan_run,
    sample_job_instance,
    sample_host,
    sample_device,
    tmp_path,
    monkeypatch,
):
    """#213 B3: unassigned REMOTE event linked via job_id is extractable."""
    nfs = tmp_path / "nfs"
    event_id = uuid4()
    unassigned = nfs / "devices" / "unassigned" / str(event_id) / "2026_0803_db.02.NE"
    unassigned.mkdir(parents=True)
    (unassigned / "main.dbg").write_text("ne", encoding="utf-8")
    jira = nfs / "jira" / str(sample_plan_run.id)

    merge_xls = tmp_path / "Result_MergeFiles.xls"
    merge_xls.write_bytes(b"fake-merge-xls")
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_xls),
        artifact_type="merge_result_xls",
        size_bytes=100,
    ))
    db_session.add(DeviceLogEvent(
        id=event_id,
        serial=sample_device.serial,
        platform="MTK",
        event_type="NE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path="/tmp/local",
        remote_path=str(unassigned),
        plan_run_id=None,
        host_id=sample_host.id,
        job_id=sample_job_instance.id,
    ))
    db_session.commit()

    n = associate_unassigned_events_to_plan_run(db_session, sample_plan_run.id)
    assert n == 1
    db_session.expire_all()
    row = db_session.get(DeviceLogEvent, event_id)
    assert row is not None
    assert row.plan_run_id == sample_plan_run.id

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    extracted = run_extract_sync(sample_plan_run.id)
    assert extracted >= 2
    assert (jira / "2026_0803_db.02.NE" / "main.dbg").read_text(encoding="utf-8") == "ne"


def test_associate_skips_unassigned_with_foreign_job_id(
    db_session,
    sample_plan_run,
    sample_plan,
    sample_host,
    sample_device,
):
    """Serial+time fallback must not steal events whose job_id is another PlanRun."""
    from backend.models.enums import JobStatus
    from backend.models.job import JobInstance
    from backend.models.plan_run import PlanRun

    now = datetime.now(timezone.utc)
    sample_plan_run.started_at = now
    # Serials come from this PlanRun's jobs; COMPLETED avoids uq_job_active_per_device.
    db_session.add(JobInstance(
        plan_run_id=sample_plan_run.id,
        plan_id=sample_plan.id,
        device_id=sample_device.id,
        host_id=sample_host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        started_at=now,
        ended_at=now,
    ))

    other_run = PlanRun(
        plan_id=sample_plan.id,
        status="RUNNING",
        plan_snapshot={"name": sample_plan.name, "plan_id": sample_plan.id},
        run_type="MANUAL",
        triggered_by="test-other",
        started_at=now,
    )
    db_session.add(other_run)
    db_session.flush()
    other_job = JobInstance(
        plan_run_id=other_run.id,
        plan_id=sample_plan.id,
        device_id=sample_device.id,
        host_id=sample_host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        started_at=now,
        ended_at=now,
    )
    db_session.add(other_job)
    db_session.flush()

    event_id = uuid4()
    db_session.add(DeviceLogEvent(
        id=event_id,
        serial=sample_device.serial,
        platform="MTK",
        event_type="ANR",
        detected_at=now,
        state=EventState.REMOTE.value,
        local_path="/tmp/local",
        remote_path="/tmp/remote",
        plan_run_id=None,
        host_id=sample_host.id,
        job_id=other_job.id,
    ))
    db_session.commit()

    n = associate_unassigned_events_to_plan_run(db_session, sample_plan_run.id)
    assert n == 0
    db_session.expire_all()
    row = db_session.get(DeviceLogEvent, event_id)
    assert row is not None
    assert row.plan_run_id is None


def test_associate_serial_fallback_when_job_id_null(
    db_session,
    sample_plan_run,
    sample_plan,
    sample_device,
    sample_host,
):
    """job_id IS NULL + serial in PlanRun window still associates."""
    from backend.models.enums import JobStatus
    from backend.models.job import JobInstance

    now = datetime.now(timezone.utc)
    sample_plan_run.started_at = now
    db_session.add(JobInstance(
        plan_run_id=sample_plan_run.id,
        plan_id=sample_plan.id,
        device_id=sample_device.id,
        host_id=sample_host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        started_at=now,
        ended_at=now,
    ))
    event_id = uuid4()
    db_session.add(DeviceLogEvent(
        id=event_id,
        serial=sample_device.serial,
        platform="MTK",
        event_type="ANR",
        detected_at=now,
        state=EventState.REMOTE.value,
        local_path="/tmp/local",
        remote_path="/tmp/remote",
        plan_run_id=None,
        host_id=sample_host.id,
        job_id=None,
    ))
    db_session.commit()

    n = associate_unassigned_events_to_plan_run(db_session, sample_plan_run.id)
    assert n == 1
    db_session.expire_all()
    row = db_session.get(DeviceLogEvent, event_id)
    assert row is not None
    assert row.plan_run_id == sample_plan_run.id


def test_resolve_extract_event_src_accepts_unassigned_absolute(tmp_path):
    from backend.core.artifact_paths import resolve_extract_event_src

    nfs = tmp_path / "nfs"
    event_dir = nfs / "devices" / "unassigned" / str(uuid4()) / "db.01.ANR"
    event_dir.mkdir(parents=True)
    (event_dir / "f.txt").write_text("x", encoding="utf-8")

    located = resolve_extract_event_src(
        str(event_dir),
        nfs_root=str(nfs),
        plan_run_id=999,
    )
    assert located is not None
    src, scope = located
    assert src == event_dir.resolve()
    assert scope == (nfs / "devices").resolve()


def test_resolve_extract_event_src_rejects_traversal_without_raising(tmp_path) -> None:
    """Bad DLE remote_path must return None, not abort the whole extract."""
    from backend.core.artifact_paths import resolve_extract_event_src

    nfs = tmp_path / "nfs"
    nfs.mkdir()

    assert (
        resolve_extract_event_src(
            "../etc/passwd",
            nfs_root=str(nfs),
                plan_run_id=1,
        )
        is None
    )
    assert (
        resolve_extract_event_src(
            "devices/1/../../etc/passwd",
            nfs_root=str(nfs),
                plan_run_id=1,
        )
        is None
    )


def test_run_extract_sync_same_basename_only_first_row_archived(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """#386: 同 basename 多行只标「真正落进 jira 的那一行」ARCHIVED。

    其余行保持 REMOTE —— 盲目标 ARCHIVED 会让未拷贝目录永远进不了 jira
    且无法靠重跑恢复（ARCHIVED 行重跑命中 dest 已存在即跳过）。
    """
    from backend.models.plan_run import PlanRun

    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    jira = nfs / "jira" / str(sample_plan_run.id)
    name = "2026_0629_002306_121_db.71.JE"
    primary = devices / name
    primary.mkdir(parents=True)
    (primary / "main.dbg").write_text("primary", encoding="utf-8")
    # 同 basename 的第二个来源（如 unassigned 上传后补关联）
    sibling_root = nfs / "devices" / "unassigned"
    sibling = sibling_root / name
    sibling.mkdir(parents=True)
    (sibling / "main.dbg").write_text("sibling", encoding="utf-8")

    merge_xls = tmp_path / "Result_MergeFiles.xls"
    merge_xls.write_bytes(b"fake-merge-xls")
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_xls),
        artifact_type="merge_result_xls",
        size_bytes=200,
    ))
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="JE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path=str(primary),
        remote_path=str(primary),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="JE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path=str(sibling),
        remote_path=str(sibling),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    db_session.commit()

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    extracted = run_extract_sync(sample_plan_run.id)

    assert extracted == 2  # primary dir + merge xls
    assert (jira / name / "main.dbg").read_text(encoding="utf-8") == "primary"
    db_session.expire_all()
    rows = db_session.query(DeviceLogEvent).filter(
        DeviceLogEvent.plan_run_id == sample_plan_run.id,
    ).all()
    by_content = {row.remote_path: row.state for row in rows}
    assert by_content[str(primary)] == EventState.ARCHIVED.value
    assert by_content[str(sibling)] == EventState.REMOTE.value
    pr = db_session.get(PlanRun, sample_plan_run.id)
    assert pr.run_context["extract"]["same_basename_left_remote"] == 1


def test_run_extract_sync_replaces_incomplete_dest_without_marker(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """#1070: 无完成标记的残缺 dest 不得跳过；重跑应完整复制并 ARCHIVED。"""
    from backend.services.dedup_extract import _EXTRACT_COMPLETE_MARKER

    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    jira = nfs / "jira" / str(sample_plan_run.id)
    name = "2026_0908_partial_db.01.KE"
    src = devices / name
    src.mkdir(parents=True)
    (src / "main.dbg").write_text("full-payload", encoding="utf-8")

    incomplete = jira / name
    incomplete.mkdir(parents=True)
    (incomplete / "main.dbg").write_text("truncated", encoding="utf-8")
    assert not (incomplete / _EXTRACT_COMPLETE_MARKER).exists()

    merge_xls = tmp_path / "Result_MergeFiles.xls"
    merge_xls.write_bytes(b"fake-merge-xls")
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_xls),
        artifact_type="merge_result_xls",
        size_bytes=200,
    ))
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="KE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path=str(src),
        remote_path=str(src),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    db_session.commit()

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    extracted = run_extract_sync(sample_plan_run.id)
    assert extracted == 2
    assert (jira / name / "main.dbg").read_text(encoding="utf-8") == "full-payload"
    assert (jira / name / _EXTRACT_COMPLETE_MARKER).is_file()
    db_session.expire_all()
    row = db_session.query(DeviceLogEvent).filter(
        DeviceLogEvent.plan_run_id == sample_plan_run.id,
    ).one()
    assert row.state == EventState.ARCHIVED.value


def test_run_extract_sync_failed_copy_does_not_archive_or_leave_complete_dest(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """#1070: 复制中途失败不留下可被误认完整的 dest，也不标 ARCHIVED。"""
    from backend.services import dedup_extract as extract_mod
    from backend.services.dedup_extract import _EXTRACT_COMPLETE_MARKER

    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    jira = nfs / "jira" / str(sample_plan_run.id)
    name = "2026_0908_fail_db.02.NE"
    src = devices / name
    src.mkdir(parents=True)
    (src / "main.dbg").write_text("source", encoding="utf-8")

    merge_xls = tmp_path / "Result_MergeFiles.xls"
    merge_xls.write_bytes(b"fake-merge-xls")
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_xls),
        artifact_type="merge_result_xls",
        size_bytes=200,
    ))
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="NE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path=str(src),
        remote_path=str(src),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    db_session.commit()

    def boom(*_a, **_k):
        raise OSError("disk full mid-copy")

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    monkeypatch.setattr(extract_mod, "_copy_event_dir_atomically", boom)
    extracted = run_extract_sync(sample_plan_run.id)
    # merge xls 仍可能成功
    assert extracted >= 0
    dest = jira / name
    assert not (dest.is_dir() and (dest / _EXTRACT_COMPLETE_MARKER).is_file())
    db_session.expire_all()
    row = db_session.query(DeviceLogEvent).filter(
        DeviceLogEvent.plan_run_id == sample_plan_run.id,
    ).one()
    assert row.state == EventState.REMOTE.value


def test_run_extract_sync_dual_platform_merge_xls_same_basename(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """#766: mtk/unisoc Result_MergeFiles.xls 同名时都必须进 jira bundle。"""
    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    jira = nfs / "jira" / str(sample_plan_run.id)
    keep = devices / "2026_0908_120000_000_db.1.NE"
    keep.mkdir(parents=True)
    (keep / "main.dbg").write_text("keep", encoding="utf-8")

    mtk_dir = nfs / "dedup" / str(sample_plan_run.id) / "merge" / "mtk"
    uni_dir = nfs / "dedup" / str(sample_plan_run.id) / "merge" / "unisoc"
    mtk_dir.mkdir(parents=True)
    uni_dir.mkdir(parents=True)
    mtk_xls = mtk_dir / "Result_MergeFiles.xls"
    uni_xls = uni_dir / "Result_MergeFiles.xls"
    mtk_xls.write_bytes(b"mtk-report")
    uni_xls.write_bytes(b"unisoc-report")

    for uri in (mtk_xls, uni_xls):
        db_session.add(PlanRunArtifact(
            plan_run_id=sample_plan_run.id,
            host_id=None,
            storage_uri=str(uri),
            artifact_type="merge_result_xls",
            size_bytes=uri.stat().st_size,
        ))
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="NE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path=str(keep),
        remote_path=str(keep),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    db_session.commit()

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    extracted = run_extract_sync(sample_plan_run.id)

    assert (jira / "merge" / "mtk" / "Result_MergeFiles.xls").read_bytes() == b"mtk-report"
    assert (jira / "merge" / "unisoc" / "Result_MergeFiles.xls").read_bytes() == b"unisoc-report"
    # event dir + 2 merge xls
    assert extracted == 3
    from backend.models.plan_run import PlanRun
    db_session.expire_all()
    pr = db_session.get(PlanRun, sample_plan_run.id)
    assert pr.run_context["extract"]["merge_xls_copied"] == 2
    assert pr.run_context["extract"]["merge_xls_skipped_same_name"] == 0


def test_run_extract_sync_legacy_flat_merge_collision_renames(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch, caplog,
):
    """#766: 非分区 URI 同名时改名落盘并 warning，不得静默跳过。"""
    nfs = tmp_path / "nfs"
    devices = nfs / "devices" / str(sample_plan_run.id)
    jira = nfs / "jira" / str(sample_plan_run.id)
    keep = devices / "2026_0908_120000_001_db.2.NE"
    keep.mkdir(parents=True)
    (keep / "main.dbg").write_text("keep", encoding="utf-8")

    a = tmp_path / "a" / "Result_MergeFiles.xls"
    b = tmp_path / "b" / "Result_MergeFiles.xls"
    a.parent.mkdir(parents=True)
    b.parent.mkdir(parents=True)
    a.write_bytes(b"first")
    b.write_bytes(b"second")

    for uri in (a, b):
        db_session.add(PlanRunArtifact(
            plan_run_id=sample_plan_run.id,
            host_id=None,
            storage_uri=str(uri),
            artifact_type="merge_result_xls",
            size_bytes=10,
        ))
    db_session.add(DeviceLogEvent(
        id=uuid4(),
        serial=sample_device.serial,
        platform="MTK",
        event_type="NE",
        detected_at=datetime.now(timezone.utc),
        state=EventState.REMOTE.value,
        local_path=str(keep),
        remote_path=str(keep),
        plan_run_id=sample_plan_run.id,
        host_id=sample_host.id,
    ))
    db_session.commit()

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    with caplog.at_level("WARNING"):
        extracted = run_extract_sync(sample_plan_run.id)

    assert (jira / "Result_MergeFiles.xls").read_bytes() == b"first"
    # legacy URI without /merge/{platform}/ defaults to mtk classifier → suffix
    assert (jira / "Result_MergeFiles_mtk.xls").read_bytes() == b"second"
    assert extracted == 3
    assert "dedup_extract_merge_xls_renamed_same_name" in caplog.text


# ── #2316（方案 C）：关联后把 unassigned 事件目录搬进 run 作用域 ──────────────


def _seed_unassigned_row(db, plan_run_id, host_id, device, event_id, nfs, *, state, basename):
    """真实形态：remote_path = {nfs}/devices/unassigned/{event_id}/{basename}。"""
    src = nfs / "devices" / "unassigned" / str(event_id) / basename
    src.mkdir(parents=True, exist_ok=True)
    (src / "main.dbg").write_text("ne", encoding="utf-8")
    db.add(DeviceLogEvent(
        id=event_id,
        serial=device.serial,
        platform="MTK",
        event_type="NE",
        detected_at=datetime.now(timezone.utc),
        state=state,
        local_path="/tmp/local",
        remote_path=str(src),
        plan_run_id=plan_run_id,
        host_id=str(host_id),
    ))
    db.commit()
    return src


def test_adopt_unassigned_moves_event_dir_into_run_scope(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """#2316：搬移后 remote_path 指向 devices/{run_id}/{event_id}/…，源目录消失。"""
    from backend.services.device_log_event import adopt_unassigned_event_dirs

    nfs = tmp_path / "nfs"
    nfs.mkdir()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    event_id = uuid4()
    src = _seed_unassigned_row(
        db_session, sample_plan_run.id, sample_host.id, sample_device,
        event_id, nfs, state=EventState.REMOTE.value, basename="2026_0812_spike_db.99.ANR",
    )

    n = adopt_unassigned_event_dirs(db_session, sample_plan_run.id)

    assert n == 1
    db_session.expire_all()
    row = db_session.get(DeviceLogEvent, event_id)
    dst = nfs / "devices" / str(sample_plan_run.id) / str(event_id) / "2026_0812_spike_db.99.ANR"
    assert row.remote_path == str(dst)
    assert not src.exists() and (dst / "main.dbg").read_text(encoding="utf-8") == "ne"


def test_adopt_unassigned_is_resumable_after_crash(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """崩溃窗（已 rename、未 commit）→ 下次只补行更新（以盘上实况为准）。"""
    from backend.services.device_log_event import adopt_unassigned_event_dirs

    nfs = tmp_path / "nfs"
    nfs.mkdir()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    event_id = uuid4()
    src = _seed_unassigned_row(
        db_session, sample_plan_run.id, sample_host.id, sample_device,
        event_id, nfs, state=EventState.REMOTE.value, basename="b",
    )
    # 模拟「rename 完成、commit 前崩溃」：**整个事件目录**已搬走，行还指着旧路径
    src_event_dir = src.parent
    dst = nfs / "devices" / str(sample_plan_run.id) / str(event_id) / "b"
    dst.parent.mkdir(parents=True)
    src_event_dir.rename(dst.parent)

    n = adopt_unassigned_event_dirs(db_session, sample_plan_run.id)

    assert n == 1
    db_session.expire_all()
    assert db_session.get(DeviceLogEvent, event_id).remote_path == str(dst)


def test_adopt_unassigned_skips_inflight_states(
    db_session, sample_plan_run, sample_host, sample_device, tmp_path, monkeypatch,
):
    """在途态（UPLOADING）不搬：Agent 仍按自己算出的 unassigned 路径写，搬了会分叉。"""
    from backend.services.device_log_event import adopt_unassigned_event_dirs

    nfs = tmp_path / "nfs"
    nfs.mkdir()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(nfs))
    event_id = uuid4()
    src = _seed_unassigned_row(
        db_session, sample_plan_run.id, sample_host.id, sample_device,
        event_id, nfs, state=EventState.UPLOADING.value, basename="b",
    )

    assert adopt_unassigned_event_dirs(db_session, sample_plan_run.id) == 0
    db_session.expire_all()
    assert db_session.get(DeviceLogEvent, event_id).remote_path == str(src)
    assert src.exists()


def _write_scan_xls(path, rows: list[tuple[str, str]]) -> None:
    xlwt = pytest.importorskip("xlwt")
    path.parent.mkdir(parents=True, exist_ok=True)
    book = xlwt.Workbook()
    sheet = book.add_sheet("aeeexp")
    sheet.write(0, 0, "Path")
    sheet.write(0, 1, "Detail")
    for idx, (event_path, detail) in enumerate(rows, start=1):
        sheet.write(idx, 0, event_path)
        sheet.write(idx, 1, detail)
    book.save(str(path))


def test_collect_upload_event_dir_names_prefers_dedup_org_over_raw_org_per_host(
    db_session, sample_plan_run, sample_host, tmp_path, monkeypatch,
):
    """#4495: 同 (host, platform) 已有非空 *_dedup_org_*.xls 时，不得混入未去重 *_org.xls。"""
    from backend.services.dedup_extract import collect_upload_event_dir_names

    serial = "SN4495A"
    monkeypatch.setattr(
        "backend.services.plan_run_scan_scope.load_plan_run_device_serials",
        lambda _db, _pid: [serial],
    )

    mtk_dir = tmp_path / "dedup" / str(sample_plan_run.id) / "mtk"
    unisoc_dir = tmp_path / "dedup" / str(sample_plan_run.id) / "unisoc"

    # Host A (MTK): has both raw _org.xls (3 events) and _dedup_org_*.xls (1 rep)
    raw_a = mtk_dir / f"{sample_host.id}_Result_None_None_MonkeyAEE_SH_20261219_100000_org.xls"
    dedup_a = mtk_dir / f"{sample_host.id}_Result_None_None_MonkeyAEE_SH_20261219_100000_org_dedup_org_20261219_100005.xls"
    _write_scan_xls(raw_a, [
        (f"/hdd/f/{serial}/aee_exp/2026_1219_100001_001_db.01.JE/__exp_main.txt", f"Device_id: {serial}"),
        (f"/hdd/f/{serial}/aee_exp/2026_1219_100002_002_db.02.JE/__exp_main.txt", f"Device_id: {serial}"),
        (f"/hdd/f/{serial}/aee_exp/2026_1219_100003_003_db.03.JE/__exp_main.txt", f"Device_id: {serial}"),
    ])
    _write_scan_xls(dedup_a, [
        (f"/hdd/f/{serial}/aee_exp/2026_1219_100001_001_db.01.JE/__exp_main.txt", f"Device_id: {serial}"),
    ])

    # Host B (MTK): only has raw _org.xls (plus a 0-byte broken dedup_org) -> must fall back to raw _org.xls
    raw_b = mtk_dir / "host-b_Result_None_None_MonkeyAEE_SH_20261219_100000_org.xls"
    empty_dedup_b = mtk_dir / "host-b_Result_None_None_MonkeyAEE_SH_20261219_100000_org_dedup_org_20261219_100005.xls"
    _write_scan_xls(raw_b, [
        (f"/hdd/f/{serial}/aee_exp/2026_1219_100010_010_db.01.ANR/__exp_main.txt", f"Device_id: {serial}"),
    ])
    empty_dedup_b.write_bytes(b"")

    # Host A (UNISOC): only emits _org.xls -> must keep UNISOC raw _org.xls independently of MTK dedup_org
    raw_unisoc = unisoc_dir / f"{sample_host.id}_Result_None_None_MonkeyAEE_SPRD_20261219_100000_org.xls"
    _write_scan_xls(raw_unisoc, [
        (f"/hdd/f/{serial}/ylog/2026_1219_100020_020_db.01.JE/__exp_main.txt", f"Device_id: {serial}"),
    ])

    db_session.add_all([
        PlanRunArtifact(
            plan_run_id=sample_plan_run.id, host_id=sample_host.id,
            storage_uri=str(raw_a), artifact_type="scan_result_xls", size_bytes=raw_a.stat().st_size,
        ),
        PlanRunArtifact(
            plan_run_id=sample_plan_run.id, host_id=sample_host.id,
            storage_uri=str(dedup_a), artifact_type="scan_result_xls", size_bytes=dedup_a.stat().st_size,
        ),
        PlanRunArtifact(
            plan_run_id=sample_plan_run.id, host_id="host-b",
            storage_uri=str(raw_b), artifact_type="scan_result_xls", size_bytes=raw_b.stat().st_size,
        ),
        PlanRunArtifact(
            plan_run_id=sample_plan_run.id, host_id="host-b",
            storage_uri=str(empty_dedup_b), artifact_type="scan_result_xls", size_bytes=0,
        ),
        PlanRunArtifact(
            plan_run_id=sample_plan_run.id, host_id=sample_host.id,
            storage_uri=str(raw_unisoc), artifact_type="scan_result_xls", size_bytes=raw_unisoc.stat().st_size,
        ),
    ])
    db_session.commit()

    # Full run: Host A MTK uses ONLY dedup_a (excludes db.02/db.03), Host B falls back to raw_b, Host A UNISOC keeps raw_unisoc
    full_names = collect_upload_event_dir_names(db_session, sample_plan_run.id)
    assert full_names == [
        "2026_1219_100001_001_db.01.JE",
        "2026_1219_100010_010_db.01.ANR",
        "2026_1219_100020_020_db.01.JE",
    ]

    # Targeted host_ids filter: only scans host-b artifacts
    targeted_names = collect_upload_event_dir_names(
        db_session, sample_plan_run.id, target_host_ids=["host-b"],
    )
    assert targeted_names == ["2026_1219_100010_010_db.01.ANR"]


def test_collect_upload_event_dir_names_target_filter_keeps_legacy_null_host_rows(
    db_session, sample_plan_run, tmp_path, monkeypatch,
):
    """#4601-3: target_host_ids 过滤须兼容 host_id IS NULL 历史行（按文件名主机键匹配）。"""
    from backend.services.dedup_extract import collect_upload_event_dir_names

    serial = "SN4601NULL"
    monkeypatch.setattr(
        "backend.services.plan_run_scan_scope.load_plan_run_device_serials",
        lambda _db, _pid: [serial],
    )
    mtk_dir = tmp_path / "dedup" / str(sample_plan_run.id) / "mtk"
    legacy_raw = mtk_dir / "host-legacy_Result_None_None_MonkeyAEE_SH_20261219_100000_org.xls"
    _write_scan_xls(legacy_raw, [
        (
            f"/hdd/f/{serial}/aee_exp/2026_1219_100001_001_db.01.JE/__exp_main.txt",
            f"Device_id: {serial}",
        ),
    ])
    other_raw = mtk_dir / "host-other_Result_None_None_MonkeyAEE_SH_20261219_100000_org.xls"
    _write_scan_xls(other_raw, [
        (
            f"/hdd/f/{serial}/aee_exp/2026_1219_100002_002_db.02.JE/__exp_main.txt",
            f"Device_id: {serial}",
        ),
    ])
    db_session.add_all([
        PlanRunArtifact(
            plan_run_id=sample_plan_run.id, host_id=None,
            storage_uri=str(legacy_raw), artifact_type="scan_result_xls",
            size_bytes=legacy_raw.stat().st_size,
        ),
        PlanRunArtifact(
            plan_run_id=sample_plan_run.id, host_id="host-other",
            storage_uri=str(other_raw), artifact_type="scan_result_xls",
            size_bytes=other_raw.stat().st_size,
        ),
    ])
    db_session.commit()

    assert collect_upload_event_dir_names(
        db_session, sample_plan_run.id, target_host_ids=["host-legacy"],
    ) == ["2026_1219_100001_001_db.01.JE"]
