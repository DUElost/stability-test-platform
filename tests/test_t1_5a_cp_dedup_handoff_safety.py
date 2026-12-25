"""#4611 T1-5a-cp：纯控制面 MTK/15.4 安全与静默丢数止血回归（无 DB 单测）。

覆盖：
1. ``#4601-1``：``UNIVIEW`` 空/``UNKNOWN`` 平台归属 ``unisoc``，不误入 MTK 策略；
2. ``#4601-3``：``_select_upload_scan_artifacts`` 轮次隔离（显式兼容
   ``scan_round_id IS NULL`` 存量行）与损坏 ``.xls`` 回退原始表；
3. ``#4601-4``：``upload_task`` SQL 将空/``UNKNOWN`` 平台纳入 ``mtk`` 判定
   （DEDUP_FIRST 与 held 两处），不再漏拦；
4. ``#4602-1``：``extract_serial_and_entry`` 拒 ``.``/``..``，导出路径段单段校验，
   ``mkdir`` 前与 ``exists``/终验分支全祖先无软链校验；
5. ``#4602-2``：``_DETAIL_DEVICE_ID_RE`` 单一共享常量（不吞 ``;``/``,``、非行首可读）；
6. ``#4602-3``：DEC 补解 ``_ACTIVE_EXTRACT_COUNT`` 异常不泄漏、拒绝相对/``..``
   ``work_dir``、按 ``.dbg * 8.3`` 膨胀估算空间前检；
7. ``#4609-2``：``_read_dle_uniview_summary`` 路径不存在不 parent 上浮、``entry_dir``
   不出白名单根。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "sqlite:///./test-t1-5a-cp.db")

import pytest

from backend.models.plan_run_artifact import PlanRunArtifact

_EVENT = "2026_1219_100001_001_db.01.JE"


# ── #4601-1：UNIVIEW 平台归属 ─────────────────────────────────────────────


class _FakeScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeDB:
    def __init__(self, recorded=None):
        self.recorded = recorded
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _FakeScalarResult(self.recorded)


class _FakeSchedulerSettings:
    stp_scan_round_shadow_enabled = True

    def __init__(self, enabled_scopes):
        self.enabled_scopes = set(enabled_scopes)
        self.queried_scopes = []

    def is_dedup_first_enabled(self, scope):
        self.queried_scopes.append(scope)
        return scope in self.enabled_scopes

    def is_dedup_first_run_approved(self, run_id, *, platform=None):
        return platform in self.enabled_scopes


@pytest.mark.parametrize("platform", ["", "UNKNOWN", "unknown", "  "])
def test_uniview_empty_or_unknown_platform_uses_unisoc_scope(platform, monkeypatch):
    from backend.services import agent_device_log_events as module

    unisoc_settings = _FakeSchedulerSettings({"unisoc"})
    monkeypatch.setattr(module, "get_scheduler_settings", lambda: unisoc_settings)
    assert asyncio.run(
        module._should_suppress_auto_upload(
            _FakeDB(), event_type="UNIVIEW", platform=platform, plan_run_id=1,
        )
    ) is True
    assert unisoc_settings.queried_scopes == ["unisoc"]

    mtk_settings = _FakeSchedulerSettings({"mtk"})
    monkeypatch.setattr(module, "get_scheduler_settings", lambda: mtk_settings)
    assert asyncio.run(
        module._should_suppress_auto_upload(
            _FakeDB(), event_type="UNIVIEW", platform=platform, plan_run_id=1,
        )
    ) is False
    assert mtk_settings.queried_scopes == ["unisoc"]


def test_mtk_event_type_with_empty_platform_still_uses_mtk_scope(monkeypatch):
    from backend.services import agent_device_log_events as module

    settings = _FakeSchedulerSettings({"mtk"})
    monkeypatch.setattr(module, "get_scheduler_settings", lambda: settings)
    assert asyncio.run(
        module._should_suppress_auto_upload(
            _FakeDB(), event_type="ANR", platform="", plan_run_id=1,
        )
    ) is True
    assert settings.queried_scopes == ["mtk"]


# ── #4601-3：上传选择轮次隔离 / 损坏 xls 回退 ──────────────────────────────


def _write_scan_xls(path: Path, event_dirs: list[str], *, detail: str = "") -> None:
    xlwt = pytest.importorskip("xlwt")
    path.parent.mkdir(parents=True, exist_ok=True)
    book = xlwt.Workbook()
    sheet = book.add_sheet("aeeexp")
    sheet.write(0, 0, "Path")
    sheet.write(0, 1, "Detail")
    for idx, event_dir in enumerate(event_dirs, start=1):
        sheet.write(idx, 0, f"/hdd/f/{event_dir}/__exp_main.txt")
        sheet.write(idx, 1, detail)
    book.save(str(path))


def _artifact(
    path: Path,
    *,
    host_id: str | None = "host-a",
    scan_round_id: str | None = None,
    plan_run_id: int = 1,
) -> PlanRunArtifact:
    return PlanRunArtifact(
        plan_run_id=plan_run_id,
        host_id=host_id,
        storage_uri=str(path),
        artifact_type="scan_result_xls",
        scan_round_id=scan_round_id,
    )


def _selected_names(rows) -> set[str]:
    from backend.services.dedup_extract import _select_upload_scan_artifacts

    return {Path(row.storage_uri).name for row in _select_upload_scan_artifacts(rows)}


def test_select_artifacts_isolates_rounds_cross_round_raw_not_masked(tmp_path):
    round1_dedup = (
        tmp_path
        / "host-a_Result_None_None_MonkeyAEE_SH_20261219_100000_org_dedup_org_20261219_100005.xls"
    )
    round2_raw = tmp_path / "host-a_Result_None_None_MonkeyAEE_SH_20261220_100000_org.xls"
    _write_scan_xls(round1_dedup, ["2026_1219_100001_001_db.01.JE"])
    _write_scan_xls(round2_raw, ["2026_1220_100002_002_db.02.JE"])

    names = _selected_names([
        _artifact(round1_dedup, scan_round_id="2026-12-19T10:00:00+00:00"),
        _artifact(round2_raw, scan_round_id="2026-12-20T10:00:00+00:00"),
    ])
    assert names == {round1_dedup.name, round2_raw.name}


def test_select_artifacts_prefers_readable_dedup_within_same_round(tmp_path):
    raw = tmp_path / "host-a_Result_None_None_MonkeyAEE_SH_20261219_100000_org.xls"
    dedup = (
        tmp_path
        / "host-a_Result_None_None_MonkeyAEE_SH_20261219_100000_org_dedup_org_20261219_100005.xls"
    )
    _write_scan_xls(raw, ["2026_1219_100001_001_db.01.JE", "2026_1219_100002_002_db.02.JE"])
    _write_scan_xls(dedup, ["2026_1219_100001_001_db.01.JE"])
    round_id = "2026-12-19T10:00:00+00:00"

    names = _selected_names([
        _artifact(raw, scan_round_id=round_id),
        _artifact(dedup, scan_round_id=round_id),
    ])
    assert names == {dedup.name}


def test_select_artifacts_corrupt_dedup_falls_back_to_raw(tmp_path):
    from backend.services.dedup_extract import (
        _select_upload_scan_artifacts,
        parse_event_dir_names_from_xls,
    )

    corrupt = (
        tmp_path
        / "host-a_Result_None_None_MonkeyAEE_SH_20261219_100000_org_dedup_org_20261219_100005.xls"
    )
    corrupt.write_bytes(b"NOT-AN-XLS" * 4096)
    raw = tmp_path / "host-a_Result_None_None_MonkeyAEE_SH_20261219_100000_org.xls"
    _write_scan_xls(raw, ["2026_1219_100001_001_db.01.JE"])
    round_id = "2026-12-19T10:00:00+00:00"

    selected = _select_upload_scan_artifacts([
        _artifact(corrupt, scan_round_id=round_id),
        _artifact(raw, scan_round_id=round_id),
    ])
    assert str(raw) in {row.storage_uri for row in selected}
    names: set[str] = set()
    for row in selected:
        names |= parse_event_dir_names_from_xls(Path(row.storage_uri))
    assert names == {"2026_1219_100001_001_db.01.JE"}


def test_select_artifacts_null_scan_round_rows_are_own_bucket(tmp_path):
    legacy_raw = tmp_path / "host-a_Result_None_None_MonkeyAEE_SH_20261219_090000_org.xls"
    legacy_dedup = (
        tmp_path
        / "host-a_Result_None_None_MonkeyAEE_SH_20261219_090000_org_dedup_org_20261219_090005.xls"
    )
    new_raw = tmp_path / "host-a_Result_None_None_MonkeyAEE_SH_20261220_100000_org.xls"
    _write_scan_xls(legacy_raw, ["2026_1219_090001_001_db.01.JE", "2026_1219_090002_002_db.02.JE"])
    _write_scan_xls(legacy_dedup, ["2026_1219_090001_001_db.01.JE"])
    _write_scan_xls(new_raw, ["2026_1220_100002_002_db.02.JE"])

    names = _selected_names([
        _artifact(legacy_raw, scan_round_id=None),
        _artifact(legacy_dedup, scan_round_id=None),
        _artifact(new_raw, scan_round_id="2026-12-20T10:00:00+00:00"),
    ])
    assert legacy_dedup.name in names
    assert legacy_raw.name not in names  # legacy 同桶内仍由去重表遮蔽原始表
    assert new_raw.name in names  # 新轮原始表不被 legacy 去重表误丢


# ── #4601-4：upload_task SQL 平台归一化（SQLite 纯内存） ──────────────────


def _sqlite_upload_db(plan_run_id: int):
    from sqlalchemy import create_engine, event, text
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _register_now(dbapi_connection, _connection_record):
        dbapi_connection.create_function(
            "now", 0, lambda: datetime.now(timezone.utc).isoformat(),
        )

    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE device_log_event ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, serial TEXT, platform TEXT, "
            "event_type TEXT, state TEXT, local_path TEXT, host_id TEXT, "
            "plan_run_id INTEGER, detected_at TEXT, updated_at TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE partition_mode (plan_run_id INTEGER, platform TEXT, mode TEXT)"
        ))
        for platform in ("MTK", "UNISOC", "", "UNKNOWN", None):
            conn.execute(
                text(
                    "INSERT INTO device_log_event "
                    "(serial, platform, event_type, state, local_path, host_id, plan_run_id) "
                    "VALUES (:serial, :platform, 'JE', 'LOCAL', :local_path, 'host-a', :pid)"
                ),
                {
                    "serial": f"SN-{platform}",
                    "platform": platform,
                    "local_path": f"/data/aee/{_EVENT}",
                    "pid": plan_run_id,
                },
            )
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def _upload_states(engine) -> dict:
    from sqlalchemy import text

    with engine.connect() as conn:
        return {
            row.platform: row.state
            for row in conn.execute(text("SELECT platform, state FROM device_log_event"))
        }


def _patch_upload_task_runtime(monkeypatch, session_factory) -> None:
    from backend.core import database
    from backend.services import dedup_extract as dedup_extract_module
    from backend.services import partition_mode_admission
    from backend.services import plan_run_context

    monkeypatch.setattr(database, "SessionLocal", session_factory)
    monkeypatch.setattr(
        dedup_extract_module,
        "collect_upload_event_dir_names",
        lambda db, run_id: [_EVENT],
    )
    monkeypatch.setattr(
        partition_mode_admission,
        "partition_actions_at_entry",
        lambda *args, **kwargs: {},
    )
    monkeypatch.setattr(
        plan_run_context,
        "write_run_context_section",
        lambda *args, **kwargs: None,
    )


def test_upload_task_sql_blocks_empty_and_unknown_platform_as_mtk_dedup_first(
    monkeypatch,
):
    from sqlalchemy import text
    from backend.tasks import saq_tasks

    plan_run_id = 7
    engine, session_factory = _sqlite_upload_db(plan_run_id)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO partition_mode (plan_run_id, platform, mode) VALUES (7, 'mtk', 'DEDUP_FIRST')"),
        )
    _patch_upload_task_runtime(monkeypatch, session_factory)

    asyncio.run(saq_tasks.upload_task({}, plan_run_id=plan_run_id))

    states = _upload_states(engine)
    assert states["MTK"] == "LOCAL"
    assert states[""] == "LOCAL"
    assert states["UNKNOWN"] == "LOCAL"
    assert states[None] == "LOCAL"
    assert states["UNISOC"] == "UPLOAD_PENDING"


def test_upload_task_sql_hold_clause_blocks_empty_and_unknown_platform_as_mtk(
    monkeypatch,
):
    from backend.services import partition_mode_admission
    from backend.tasks import saq_tasks

    plan_run_id = 8
    engine, session_factory = _sqlite_upload_db(plan_run_id)
    _patch_upload_task_runtime(monkeypatch, session_factory)
    monkeypatch.setattr(
        partition_mode_admission,
        "partition_actions_at_entry",
        lambda *args, **kwargs: {
            "mtk": SimpleNamespace(mode=None, held=True),
            "unisoc": SimpleNamespace(mode=None, held=False),
        },
    )
    monkeypatch.setattr(
        partition_mode_admission,
        "other_current_partitions",
        lambda *args, **kwargs: ["unisoc"],
    )

    asyncio.run(saq_tasks.upload_task({}, plan_run_id=plan_run_id))

    states = _upload_states(engine)
    assert states["MTK"] == "LOCAL"
    assert states[""] == "LOCAL"
    assert states["UNKNOWN"] == "LOCAL"
    assert states[None] == "LOCAL"
    assert states["UNISOC"] == "UPLOAD_PENDING"


# ── #4602-1：路径段与软链安全 ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "device_id"),
    [
        ("/tmp/SN001/../etc", "SN001"),
        ("/tmp/SN001/aee_exp/../x", "SN001"),
        ("/tmp/SN001/aee_exp/SN001/../x", ""),
        ("/tmp/../aee_exp/x", ""),
    ],
)
def test_extract_serial_and_entry_rejects_dot_and_dotdot(raw, device_id):
    from backend.services.jira_handoff_identity import extract_serial_and_entry

    serial, entry = extract_serial_and_entry(raw, device_id)
    assert entry not in (".", "..")
    assert serial not in (".", "..")
    assert "/" not in entry and "\\" not in entry


def test_extract_serial_and_entry_keeps_valid_unisoc_paths():
    from backend.services.jira_handoff_identity import extract_serial_and_entry

    assert extract_serial_and_entry(
        "/mnt/hdd/aee_events/uniview_events/pr501/MLY-LX2_1218_MonkeyYloginfo/"
        "0008NX26C3000254/Assert.2026-12-18-100500"
    ) == ("0008NX26C3000254", "Assert.2026-12-18-100500")


@pytest.mark.parametrize(
    "bad",
    [".", "..", "", "a/b", "a\\b", " SN001", "SN001 ", "SN\x00", "SN\x1f"],
)
def test_validate_export_path_segment_rejects_unsafe_segments(bad):
    from backend.services.jira_handoff_builder import JiraHandoffError
    from backend.services.jira_handoff_export import _validate_export_path_segment

    with pytest.raises(JiraHandoffError) as ei:
        _validate_export_path_segment(bad, label="entry")
    assert ei.value.status_code == 400
    assert ei.value.code == "handoff_invalid_manifest_path"


@pytest.mark.parametrize("good", ["SN001", "Assert.2026-12-18-100500", "Reboot.103000002"])
def test_validate_export_path_segment_accepts_valid_segments(good):
    from backend.services.jira_handoff_export import _validate_export_path_segment

    assert _validate_export_path_segment(good, label="entry") == good


def test_copy_representative_exists_branch_rejects_symlink_ancestor(tmp_path):
    from backend.services.jira_handoff_builder import JiraHandoffError
    from backend.services.jira_handoff_export import _copy_representative_dir_safe

    src = tmp_path / "center" / "SN001" / "ev1"
    src.mkdir(parents=True)
    (src / "BUILD_INFO").write_text("x", encoding="utf-8")
    export_root = tmp_path / "export"
    export_root.mkdir()
    outside = tmp_path / "outside" / "SN001"
    (outside / "ev1").mkdir(parents=True)
    (outside / "ev1" / "BUILD_INFO").write_text("x", encoding="utf-8")
    (export_root / "SN001").symlink_to(outside, target_is_directory=True)

    with pytest.raises(JiraHandoffError) as ei:
        _copy_representative_dir_safe(
            src, export_root / "SN001" / "ev1", export_root=export_root,
        )
    assert ei.value.code == "handoff_symlink_rejected"


def test_copy_representative_create_branch_checks_ancestors_before_mkdir(tmp_path):
    from backend.services.jira_handoff_builder import JiraHandoffError
    from backend.services.jira_handoff_export import _copy_representative_dir_safe

    src = tmp_path / "center" / "SN001" / "ev1"
    src.mkdir(parents=True)
    (src / "BUILD_INFO").write_text("x", encoding="utf-8")
    export_root = tmp_path / "export"
    export_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (export_root / "SN001").symlink_to(outside, target_is_directory=True)

    with pytest.raises(JiraHandoffError) as ei:
        _copy_representative_dir_safe(
            src, export_root / "SN001" / "aee_exp" / "ev1", export_root=export_root,
        )
    assert ei.value.code == "handoff_symlink_rejected"
    assert not (outside / "aee_exp").exists()


def test_prepare_final_form_issues_unisoc_final_check_rejects_symlink_ancestor(tmp_path):
    from backend.services.jira_handoff_builder import JiraHandoffError
    from backend.services.jira_handoff_export import _prepare_final_form_issues

    export_root = tmp_path / "export"
    folder_dir = export_root / "FOLDER"
    folder_dir.mkdir(parents=True)
    outside_serial = tmp_path / "outside" / "SN001"
    (outside_serial / "ev1").mkdir(parents=True)
    (outside_serial / "ev1" / "unievent_info").write_text("{}", encoding="utf-8")
    (folder_dir / "SN001").symlink_to(outside_serial, target_is_directory=True)
    issues = [{"representative": {"serial": "SN001", "entry": "ev1"}}]

    with pytest.raises(JiraHandoffError) as ei:
        _prepare_final_form_issues(
            issues,
            folder_name="FOLDER",
            vendor_prefix="/vp",
            export_root=export_root,
            platform="unisoc",
        )
    assert ei.value.code == "handoff_symlink_rejected"


# ── #4602-2：Device_id 共享正则 ────────────────────────────────────────────


def test_detail_device_id_regex_is_single_shared_constant_and_handles_punctuation():
    from backend.services import jira_handoff_identity, scan_membership

    assert jira_handoff_identity._DETAIL_DEVICE_ID_RE is scan_membership._DETAIL_DEVICE_ID_RE
    assert scan_membership._DETAIL_DEVICE_ID_RE is scan_membership.DETAIL_DEVICE_ID_RE
    regex = scan_membership.DETAIL_DEVICE_ID_RE
    assert regex.search("Device_id: SN001, Process: foo").group(1) == "SN001"
    assert regex.search("Device_id: SN003; tag=1").group(1) == "SN003"
    assert regex.search("Prefix; Device_id: SN002").group(1) == "SN002"


# ── #4602-3：DEC 补解计数 / work_dir / 空间估算 ────────────────────────────


@pytest.fixture
def export_runtime(tmp_path, monkeypatch):
    from backend.services import jira_handoff_export as export_mod

    lock_dir = tmp_path / "dec-locks"
    lock_dir.mkdir()
    monkeypatch.setenv("STP_JIRA_HANDOFF_DEC_EXTRACT_LOCK_DIR", str(lock_dir))
    monkeypatch.setenv("STP_JIRA_HANDOFF_DEC_EXTRACT_MAX_CONCURRENT", "1")
    monkeypatch.setenv("STP_JIRA_HANDOFF_DEC_EXTRACT_NICE", "0")
    monkeypatch.setenv("STP_JIRA_HANDOFF_DEC_EXTRACT_MIN_FREE_MB", "1")
    monkeypatch.delenv("STP_JIRA_HANDOFF_DEC_EXTRACT_WORK_DIR", raising=False)
    export_mod.reset_export_runtime_state_for_tests()
    yield export_mod
    export_mod.reset_export_runtime_state_for_tests()


def _entry_with_dbg(tmp_path: Path, size: int = 3) -> Path:
    entry_dir = tmp_path / "entry"
    entry_dir.mkdir(exist_ok=True)
    dbg = entry_dir / "sample.dbg"
    if size > 1_000_000:
        with dbg.open("wb") as handle:
            handle.truncate(size)
    else:
        dbg.write_bytes(b"D" * size)
    return entry_dir


def test_dec_extract_counter_released_when_mkdtemp_raises(tmp_path, monkeypatch, export_runtime):
    export_mod = export_runtime
    entry_dir = _entry_with_dbg(tmp_path)
    export_mod.set_extract_hook_for_tests(lambda dbg, work: work / "x.DEC" / "__exp_main.txt")

    def _raise_enospc(*args, **kwargs):
        raise OSError("ENOSPC")

    monkeypatch.setattr(export_mod.tempfile, "mkdtemp", _raise_enospc)
    with pytest.raises(OSError):
        export_mod.ensure_dec_for_entry(entry_dir)
    assert export_mod._ACTIVE_EXTRACT_COUNT == 0


@pytest.mark.parametrize("bad_dir", ["relative/work", "/tmp/a/../b"])
def test_dec_extract_work_dir_rejects_relative_and_dotdot(
    bad_dir, tmp_path, monkeypatch, export_runtime,
):
    export_mod = export_runtime
    entry_dir = _entry_with_dbg(tmp_path)
    monkeypatch.setenv("STP_JIRA_HANDOFF_DEC_EXTRACT_WORK_DIR", bad_dir)
    export_mod.reset_export_runtime_state_for_tests()
    called = {"n": 0}

    def _hook(dbg, work):
        called["n"] += 1
        raise AssertionError("must not extract with unsafe work_dir")

    export_mod.set_extract_hook_for_tests(_hook)
    from backend.services.jira_handoff_builder import JiraHandoffError

    with pytest.raises(JiraHandoffError) as ei:
        export_mod.ensure_dec_for_entry(entry_dir)
    assert ei.value.code == "handoff_dec_extract_work_dir_unavailable"
    assert called["n"] == 0
    assert export_mod._ACTIVE_EXTRACT_COUNT == 0


def test_dec_extract_space_precheck_accounts_for_dbg_expansion(
    tmp_path, monkeypatch, export_runtime,
):
    export_mod = export_runtime
    entry_dir = _entry_with_dbg(tmp_path, size=100 * 1024 * 1024)  # 100 MiB sparse
    work_root = tmp_path / "work-root"
    monkeypatch.setenv("STP_JIRA_HANDOFF_DEC_EXTRACT_WORK_DIR", str(work_root))
    monkeypatch.setenv("STP_JIRA_HANDOFF_DEC_EXTRACT_MIN_FREE_MB", "512")
    export_mod.reset_export_runtime_state_for_tests()

    class _FakeUsage:
        total = 10 * 1024**3
        free = 600 * 1024**2  # > 512 MiB min_free，但 < 100 MiB * 8.3
        used = total - free

    monkeypatch.setattr(export_mod.shutil, "disk_usage", lambda _path: _FakeUsage())
    called = {"n": 0}

    def _hook(dbg, work):
        called["n"] += 1
        raise AssertionError("must not extract when free space < dbg estimate")

    export_mod.set_extract_hook_for_tests(_hook)
    from backend.services.jira_handoff_builder import JiraHandoffError

    with pytest.raises(JiraHandoffError) as ei:
        export_mod.ensure_dec_for_entry(entry_dir)
    assert ei.value.status_code == 507
    assert ei.value.code == "handoff_dec_extract_disk_low"
    assert called["n"] == 0
    assert export_mod._ACTIVE_EXTRACT_COUNT == 0


# ── #4609-2：UNIVIEW 摘要白名单父目录越界 ──────────────────────────────────


_UNIVIEW_INFO = (
    '{"sn":"0008NX26C3000113","software_version":"trunk-16-261205V406"}\n'
    '{"event_id":"103000002","event_type":"FAULT","event_level":"GENERAL",'
    '"event_name":"Boot Category"}\n'
    '{"kick_datetime":"2026-12-11_22:28:07.635","event_time":1796999287635,'
    '"reboot_reason":"uvlo pwroff","pwroff_reason":"uvlo pwroff"}\n'
)


def _isolate_allowlist_env(monkeypatch, root: Path) -> None:
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(root))
    monkeypatch.delenv("STP_CONTROL_PLANE_STORAGE_ROOT", raising=False)
    monkeypatch.delenv("STP_LEGACY_LOG_STORAGE_ROOT", raising=False)


def test_uniview_summary_does_not_float_parent_when_root_missing(tmp_path, monkeypatch):
    from backend.services.plan_run_result_views import _read_dle_uniview_summary

    (tmp_path / "unievent_info").write_text(_UNIVIEW_INFO, encoding="utf-8")
    missing_root = tmp_path / "missing-root"
    _isolate_allowlist_env(monkeypatch, missing_root)

    assert _read_dle_uniview_summary("UNIVIEW", str(missing_root), {}) == {}


def test_uniview_summary_rejects_entry_dir_outside_allowlist(tmp_path, monkeypatch):
    from backend.services.plan_run_result_views import _read_dle_uniview_summary

    (tmp_path / "unievent_info").write_text(_UNIVIEW_INFO, encoding="utf-8")
    root_file = tmp_path / "root-file"
    root_file.write_bytes(b"x")
    _isolate_allowlist_env(monkeypatch, root_file)

    assert _read_dle_uniview_summary("UNIVIEW", str(root_file), {}) == {}


def test_uniview_summary_reads_inside_allowlist(tmp_path, monkeypatch):
    from backend.services.plan_run_result_views import _read_dle_uniview_summary

    root = tmp_path / "root"
    entry_dir = root / "devices" / "1" / "ev1" / "Reboot.103000002"
    entry_dir.mkdir(parents=True)
    (entry_dir / "unievent_info").write_text(_UNIVIEW_INFO, encoding="utf-8")
    _isolate_allowlist_env(monkeypatch, root)

    summary = _read_dle_uniview_summary("UNIVIEW", str(entry_dir), {})
    assert summary.get("pwroff_reason") == "uvlo pwroff"
    assert summary.get("hint_category") == "environment_power"
