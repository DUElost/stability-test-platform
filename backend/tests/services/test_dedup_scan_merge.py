"""Tests for run_merge_sync argv selection and post-merge validation."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from backend.core import metrics
from backend.services import dedup_extract as ds_extract
from backend.services import dedup_scan as ds
from tools.dev.source_anchor import SourceGuard


@pytest.fixture(autouse=True)
def _reset_merge_probe_cache():
    ds.reset_merge_capability_cache_for_tests()
    yield
    ds.reset_merge_capability_cache_for_tests()


def test_multi_instance_merge_warning_reflects_adapter_state(monkeypatch):
    """#2189 / ADR-0027 v1.8 清单第 7 条：多实例形态下 merge 实例绑定必须可见。

    单实例（adapter 关）→ 无告警，保证默认形态零噪音；多实例 → 告警含 ``merge_instance_bound``
    与 ``ref=#2189``，使部署方能从启动日志就知道 merge 没有跨实例互斥。
    """
    monkeypatch.setattr(
        "backend.realtime.socketio_redis.socketio_redis_adapter_enabled", lambda: False
    )
    assert ds.multi_instance_merge_warning() is None

    monkeypatch.setattr(
        "backend.realtime.socketio_redis.socketio_redis_adapter_enabled", lambda: True
    )
    warning = ds.multi_instance_merge_warning()
    assert warning is not None
    assert "merge_instance_bound=true" in warning
    assert "ref=#2189" in warning


def test_build_merge_argv_prefers_merge_files_list_when_supported(tmp_path):
    org = [str(tmp_path / "a_org.xls"), str(tmp_path / "b_org.xls")]
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")

    with patch.object(ds, "scan_tool_supports_merge_files_list", return_value=True):
        argv, listfile = ds.build_merge_argv(tool, org, ["-side", "shanghai"])

    assert "-merge_files_list" in argv
    assert listfile is not None
    assert listfile.read_text(encoding="utf-8").splitlines() == org
    listfile.unlink(missing_ok=True)


def test_build_merge_argv_unsupported_tool_raises(tmp_path):
    """#291: 探测失败 = 配置错误，直接抛错；不再回落 -merge_files。"""
    org = [str(tmp_path / "a_org.xls")]
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")

    with patch.object(ds, "scan_tool_supports_merge_files_list", return_value=False):
        with pytest.raises(RuntimeError, match="does not support -merge_files_list"):
            ds.build_merge_argv(tool, org, ["-side", "shanghai"])


def test_resolve_scan_tool_prefers_backend_keys(monkeypatch):
    """#295: 控制面专用键优先；旧无前缀键已移除（#3075 收口）且不使用。"""
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_PYTHON", "/backend/python")
    monkeypatch.setenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", "/backend/scan.py")
    monkeypatch.setenv("STP_DEDUP_SCAN_PYTHON", "/legacy/python")  # 已移除
    monkeypatch.setenv("STP_DEDUP_SCAN_SCRIPT", "/legacy/scan.py")  # 已移除

    assert ds.resolve_scan_tool() == {
        "python": "/backend/python",
        "script": "/backend/scan.py",
    }


def test_resolve_scan_tool_none_when_unset(monkeypatch):
    """#518: 未配置 STP_BACKEND_DEDUP_SCAN_* → None（config-gated 503 语义不变）。"""
    monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_PYTHON", raising=False)
    monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", raising=False)
    monkeypatch.delenv("STP_DEDUP_SCAN_PYTHON", raising=False)  # 已移除
    monkeypatch.delenv("STP_DEDUP_SCAN_SCRIPT", raising=False)  # 已移除

    assert ds.resolve_scan_tool() is None


def test_find_fresh_merge_output_dir_requires_new_subdir(tmp_path):
    merge_root = tmp_path / "merge_result"
    old = merge_root / "2026_06_25_21_25_13"
    old.mkdir(parents=True)
    (old / "Result_MergeFiles.xls").write_bytes(b"x")
    baseline = ds.latest_merge_output_mtime(merge_root)

    with pytest.raises(RuntimeError, match="no fresh merge output"):
        ds.find_fresh_merge_output_dir(merge_root, baseline, before_names={"2026_06_25_21_25_13"})

    new = merge_root / "2026_06_30_11_02_25"
    new.mkdir()
    (new / "Result_MergeFiles.xls").write_bytes(b"y")
    found = ds.find_fresh_merge_output_dir(merge_root, baseline, before_names={"2026_06_25_21_25_13"})
    assert found == new


def test_find_fresh_picks_newest_when_two_new_dirs(tmp_path):
    """#1072 根因：共享 merge_result 下两轮新目录并存时 max(mtime) 会错绑。"""
    import time

    merge_root = tmp_path / "merge_result"
    merge_root.mkdir()
    before: set[str] = set()
    baseline = 0.0
    a = merge_root / "out_a"
    a.mkdir()
    (a / "Result_MergeFiles.xls").write_bytes(b"A")
    time.sleep(0.02)
    b = merge_root / "out_b"
    b.mkdir()
    (b / "Result_MergeFiles.xls").write_bytes(b"B")
    found = ds.find_fresh_merge_output_dir(merge_root, baseline, before_names=before)
    assert found == b


def test_exclusive_merge_lock_serializes_harvest(tmp_path):
    """#1072：持锁 snapshot→落盘→收割时，两 PlanRun 各自拿到自己的产物。"""
    import threading
    import time

    merge_root = tmp_path / "merge_result"
    merge_root.mkdir()
    results: list[tuple[str, bytes]] = []
    errors: list[BaseException] = []

    def worker(tag: bytes) -> None:
        try:
            with ds._exclusive_merge_tool_lock(tmp_path):
                before = ds._merge_output_dir_names(merge_root)
                baseline = ds.latest_merge_output_mtime(merge_root)
                time.sleep(0.05)  # 放大交错窗口；无锁时必交叉
                sub = merge_root / f"out_{tag.decode()}"
                sub.mkdir()
                (sub / "Result_MergeFiles.xls").write_bytes(tag)
                found = ds.find_fresh_merge_output_dir(merge_root, baseline, before)
                results.append((found.name, found.joinpath("Result_MergeFiles.xls").read_bytes()))
        except BaseException as exc:  # noqa: BLE001 — 收集线程错误
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(b"runA",)),
        threading.Thread(target=worker, args=(b"runB",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert sorted(c for _, c in results) == [b"runA", b"runB"]
    assert {name for name, _ in results} == {"out_runA", "out_runB"}


def test_run_merge_sync_holds_merge_lock_during_harvest(tmp_path, monkeypatch):
    """run_merge_sync 在收割窗口内持有 .stp_merge.lock。"""
    import fcntl

    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    merge_root = tmp_path / "merge_result"
    lock_held = {"ok": False}

    def fake_run(*_a, **_k):
        lock_path = merge_root / ".stp_merge.lock"
        assert lock_path.is_file()
        with open(lock_path, "a+", encoding="utf-8") as fh:
            # 非阻塞抢锁应失败 → 证明 run_merge_sync 仍持 LOCK_EX
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_held["ok"] = True
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                lock_held["ok"] = False
        out = merge_root / "2026_09_08_18_00_00"
        out.mkdir(parents=True, exist_ok=True)
        (out / "Result_MergeFiles.xls").write_bytes(b"x")
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        proc.stdout = ""
        return proc

    monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
    with patch.object(ds, "resolve_scan_tool", return_value=tool), \
         patch.object(ds, "_load_org_files_for_merge", return_value=["/fake/a_org.xls"]), \
         patch.object(ds, "build_merge_argv", return_value=(["python", "scan.py", "-merge_files_list", "x"], None)), \
         patch.object(ds, "scan_tool_supports_merge_files_list", return_value=True), \
         patch("backend.services.dedup_scan.subprocess.run", side_effect=fake_run), \
         patch.object(ds, "_register_merge_artifacts", return_value=1):
        assert ds.run_merge_sync(42) == "ok"
    assert lock_held["ok"] is True


def test_run_merge_sync_raises_on_center_publish_oserror(tmp_path, monkeypatch):
    """#1074: 中心发布 OSError 时不登记本机产物、不返回 ok。"""
    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    merge_root = tmp_path / "merge_result"
    center = tmp_path / "center"
    center.mkdir()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))

    def fake_run(*_a, **_k):
        out = merge_root / "2026_09_08_20_00_00"
        out.mkdir(parents=True, exist_ok=True)
        (out / "Result_MergeFiles.xls").write_bytes(b"x")
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        proc.stdout = ""
        return proc

    register = MagicMock(return_value=1)
    with patch.object(ds, "resolve_scan_tool", return_value=tool), \
         patch.object(ds, "_load_org_files_for_merge", return_value=["/fake/a_org.xls"]), \
         patch.object(ds, "build_merge_argv", return_value=(["python", "scan.py", "-merge_files_list", "x"], None)), \
         patch.object(ds, "scan_tool_supports_merge_files_list", return_value=True), \
         patch("backend.services.dedup_scan.subprocess.run", side_effect=fake_run), \
         patch("backend.services.dedup_scan.shutil.copytree", side_effect=OSError("ENOSPC")), \
         patch.object(ds, "_register_merge_artifacts", register):
        with pytest.raises(RuntimeError, match="merge center publish failed"):
            ds.run_merge_sync(42)
    register.assert_not_called()
    # I-13 方案 A：发布失败**不得**删本机中转——它既是重试依据也是现场诊断对象。
    assert (merge_root / "2026_09_08_20_00_00" / "Result_MergeFiles.xls").is_file()


def test_run_merge_sync_removes_local_intermediate_after_publish(tmp_path, monkeypatch):
    """I-13 方案 A：发布 + 登记完成后，本机 `merge_result/{ts}/` 不再保留。

    判据 E-3：控制面本地 `merge_result/` 稳态为 0——登记指向的必须是**中心**路径，
    而本机中转副本（工具唯一能写的位置）事后删除。
    """
    from pathlib import Path

    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    merge_root = tmp_path / "merge_result"
    center = tmp_path / "center"
    center.mkdir()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))
    out = merge_root / "2026_09_15_10_00_00"

    def fake_run(*_a, **_k):
        out.mkdir(parents=True, exist_ok=True)
        (out / "Result_MergeFiles.xls").write_bytes(b"x")
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        proc.stdout = ""
        return proc

    registered: list[Path] = []

    def _register(_db, _run_id, merge_dir):
        registered.append(Path(merge_dir))
        return 1

    with patch.object(ds, "resolve_scan_tool", return_value=tool), \
         patch.object(ds, "_load_org_files_for_merge", return_value=["/fake/a_org.xls"]), \
         patch.object(ds, "build_merge_argv", return_value=(["python", "scan.py", "-merge_files_list", "x"], None)), \
         patch.object(ds, "scan_tool_supports_merge_files_list", return_value=True), \
         patch("backend.services.dedup_scan.subprocess.run", side_effect=fake_run), \
         patch.object(ds, "_register_merge_artifacts", side_effect=_register):
        assert ds.run_merge_sync(42) == "ok"

    assert registered and registered[0] == center / "dedup" / "42" / "merge"
    assert (center / "dedup" / "42" / "merge" / "Result_MergeFiles.xls").is_file()
    assert not out.exists()
    assert ds._merge_output_dir_names(merge_root) == set()


def test_run_merge_sync_keeps_local_when_center_unconfigured(tmp_path, monkeypatch):
    """中心未配置时本机目录**就是交付物**（artifact 指向它）——不得删。"""
    from pathlib import Path

    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    merge_root = tmp_path / "merge_result"
    monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
    out = merge_root / "2026_09_15_10_00_01"

    def fake_run(*_a, **_k):
        out.mkdir(parents=True, exist_ok=True)
        (out / "Result_MergeFiles.xls").write_bytes(b"x")
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        proc.stdout = ""
        return proc

    registered: list[Path] = []

    with patch.object(ds, "resolve_scan_tool", return_value=tool), \
         patch.object(ds, "_load_org_files_for_merge", return_value=["/fake/a_org.xls"]), \
         patch.object(ds, "build_merge_argv", return_value=(["python", "scan.py", "-merge_files_list", "x"], None)), \
         patch.object(ds, "scan_tool_supports_merge_files_list", return_value=True), \
         patch("backend.services.dedup_scan.subprocess.run", side_effect=fake_run), \
         patch.object(ds, "_register_merge_artifacts",
                      side_effect=lambda _db, _run_id, merge_dir: registered.append(Path(merge_dir)) or 1):
        assert ds.run_merge_sync(42) == "ok"

    assert registered and registered[0] == out
    assert (out / "Result_MergeFiles.xls").is_file()


def test_run_merge_sync_keeps_registered_local_output_after_center_configured(
    db_session, sample_plan_run, tmp_path, monkeypatch,
):
    """#2281：中心**配置之前**登记的本机产物，在中心配置之后仍不被兜底 sweep 回收。

    「先本机登记、后配中心」是被支持的过渡态（``_publish_merge_to_center`` 返回 None 时
    回退登记本机路径，`#1074` 有意保留）。此后 sweep 若只看「此刻中心是否配置」就会把
    这些**唯一副本**删掉，而 artifact 行仍指着它们——同批里真正的中转残留必须照常回收，
    故本用例带一个无引用的负向对照。
    """
    import os
    import time

    from backend.models.plan_run_artifact import PlanRunArtifact

    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    merge_root = tmp_path / "merge_result"
    center = tmp_path / "center"
    center.mkdir()

    old_ts = time.time() - 48 * 3600
    # 无中心态登记的产物：artifact 指向本机路径，且已超期。
    legacy = merge_root / "2026_09_10_10_00_00"
    legacy.mkdir(parents=True)
    (legacy / "Result_MergeFiles.xls").write_bytes(b"old")
    os.utime(legacy, (old_ts, old_ts))
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(legacy / "Result_MergeFiles.xls"),
        artifact_type=ds.ARTIFACT_TYPE_MERGE,
        size_bytes=3,
    ))
    db_session.commit()
    # 负向对照：同批里没有 artifact 指着的中转残留 → 必须照常回收。
    transit = merge_root / "2026_09_10_11_00_00"
    transit.mkdir()
    (transit / "Result_MergeFiles.xls").write_bytes(b"tmp")
    os.utime(transit, (old_ts, old_ts))

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))
    out = merge_root / "2026_09_16_10_00_00"

    def fake_run(*_a, **_k):
        out.mkdir(parents=True, exist_ok=True)
        (out / "Result_MergeFiles.xls").write_bytes(b"x")
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        proc.stdout = ""
        return proc

    with patch.object(ds, "resolve_scan_tool", return_value=tool), \
         patch.object(ds, "_load_org_files_for_merge", return_value=["/fake/a_org.xls"]), \
         patch.object(ds, "build_merge_argv", return_value=(["python", "scan.py", "-merge_files_list", "x"], None)), \
         patch.object(ds, "scan_tool_supports_merge_files_list", return_value=True), \
         patch("backend.services.dedup_scan.subprocess.run", side_effect=fake_run), \
         patch.object(ds, "_register_merge_artifacts", side_effect=lambda *_a, **_k: 1):
        assert ds.run_merge_sync(sample_plan_run.id) == "ok"

    assert (legacy / "Result_MergeFiles.xls").is_file()
    assert not transit.exists()
    assert not out.exists()  # 本轮产物发布到中心后本机中转照常删除


def test_run_merge_sync_skips_sweep_when_reference_lookup_fails(
    db_session, sample_plan_run, tmp_path, monkeypatch, caplog,
):
    """#2281：引用查询失败 → 本轮不清理（删错不可逆，留残留优于毁交付物）。"""
    import logging
    import os
    import time

    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    merge_root = tmp_path / "merge_result"
    center = tmp_path / "center"
    center.mkdir()
    stale = merge_root / "2026_09_10_10_00_00"
    stale.mkdir(parents=True)
    (stale / "Result_MergeFiles.xls").write_bytes(b"old")
    old_ts = time.time() - 48 * 3600
    os.utime(stale, (old_ts, old_ts))

    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))
    out = merge_root / "2026_09_16_10_00_00"

    def fake_run(*_a, **_k):
        out.mkdir(parents=True, exist_ok=True)
        (out / "Result_MergeFiles.xls").write_bytes(b"x")
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        proc.stdout = ""
        return proc

    with patch.object(ds, "resolve_scan_tool", return_value=tool), \
         patch.object(ds, "_load_org_files_for_merge", return_value=["/fake/a_org.xls"]), \
         patch.object(ds, "build_merge_argv", return_value=(["python", "scan.py", "-merge_files_list", "x"], None)), \
         patch.object(ds, "scan_tool_supports_merge_files_list", return_value=True), \
         patch.object(ds, "local_merge_artifact_refs", side_effect=RuntimeError("db down")), \
         patch("backend.services.dedup_scan.subprocess.run", side_effect=fake_run), \
         patch.object(ds, "_register_merge_artifacts", side_effect=lambda *_a, **_k: 1):
        with caplog.at_level(logging.WARNING, logger=ds.__name__):
            assert ds.run_merge_sync(sample_plan_run.id) == "ok"

    assert stale.is_dir()
    assert "merge_local_sweep_skipped_ref_lookup_failed" in caplog.text


def test_sweep_stale_local_merge_outputs_bounded(tmp_path):
    """超期残留清理只动"像产物目录"且超期的那些：锁文件、新鲜目录、非产物目录都不碰。"""
    import os
    import time

    merge_root = tmp_path / "merge_result"
    merge_root.mkdir()
    stale = merge_root / "old"
    stale.mkdir()
    (stale / "Result_MergeFiles.xls").write_bytes(b"x")
    fresh = merge_root / "new"
    fresh.mkdir()
    (fresh / "Result_MergeFiles.xls").write_bytes(b"y")
    not_a_product = merge_root / "notes"
    not_a_product.mkdir()
    (not_a_product / "readme.txt").write_text("keep me", encoding="utf-8")
    (merge_root / ".stp_merge.lock").write_text("", encoding="utf-8")

    old = time.time() - 48 * 3600
    os.utime(stale, (old, old))

    assert ds.sweep_stale_local_merge_outputs(merge_root) == 1
    assert not stale.exists()
    assert (fresh / "Result_MergeFiles.xls").is_file()
    assert not_a_product.is_dir()
    assert (merge_root / ".stp_merge.lock").is_file()


def test_sweep_stale_local_merge_outputs_keeps_referenced(tmp_path, caplog):
    """#2281：仍被 artifact 指着的目录即使超期也不删——它不是中转残留，是交付物本身。"""
    import logging
    import os
    import time

    merge_root = tmp_path / "merge_result"
    merge_root.mkdir()
    referenced = merge_root / "2026_09_10_10_00_00"
    referenced.mkdir()
    (referenced / "Result_MergeFiles.xls").write_bytes(b"x")
    orphan = merge_root / "2026_09_10_11_00_00"
    orphan.mkdir()
    (orphan / "Result_MergeFiles.xls").write_bytes(b"y")
    old = time.time() - 48 * 3600
    os.utime(referenced, (old, old))
    os.utime(orphan, (old, old))

    protected = {ds._normalized_dir(referenced): {270}}

    with caplog.at_level(logging.INFO, logger=ds.__name__):
        assert ds.sweep_stale_local_merge_outputs(merge_root, protected=protected) == 1

    assert (referenced / "Result_MergeFiles.xls").is_file()
    assert not orphan.exists()
    assert "merge_local_sweep_kept_referenced" in caplog.text
    assert "plan_runs=270" in caplog.text
    # 留痕带上被删目录名（run 号对无引用的中转残留不可得，故记名不记号）。
    assert "dirs=2026_09_10_11_00_00" in caplog.text


def test_local_merge_artifact_refs_maps_uri_to_dir(db_session, sample_plan_run, tmp_path):
    """#2281：引用查询按「目录 → run 号」归并，且值取规范化后的目录身份。"""
    from pathlib import Path

    from backend.models.plan_run_artifact import PlanRunArtifact

    merge_root = tmp_path / "merge_result"
    merge_dir = merge_root / "2026_09_10_10_00_00"
    merge_dir.mkdir(parents=True)
    xls = merge_dir / "Result_MergeFiles.xls"
    xls.write_bytes(b"x")
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(xls),
        artifact_type=ds.ARTIFACT_TYPE_MERGE,
        size_bytes=1,
    ))
    # 同目录的第二个产物文件 → 归并到同一个 run，不产生两个身份。
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(merge_dir / "Result_MergeFiles_2.xls"),
        artifact_type=ds.ARTIFACT_TYPE_MERGE,
        size_bytes=1,
    ))
    # 中心路径的 merge artifact 不落在本机 merge_root 下 → 不进引用集。
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(tmp_path / "center" / "dedup" / "1" / "merge" / "Result_MergeFiles.xls"),
        artifact_type=ds.ARTIFACT_TYPE_MERGE,
        size_bytes=1,
    ))
    db_session.commit()

    assert ds.local_merge_artifact_refs(merge_root) == {
        ds._normalized_dir(merge_dir): {sample_plan_run.id},
    }
    # 尾随分隔符不产生第二个身份（调用点两边的路径写法不一定一致）。
    assert ds.local_merge_artifact_refs(Path(f"{merge_root}/")) == {
        ds._normalized_dir(merge_dir): {sample_plan_run.id},
    }


def test_merge_stderr_indicates_failure():
    assert ds.merge_stderr_indicates_failure("start_log_scan.py: error: argument -m/--mode")
    assert not ds.merge_stderr_indicates_failure("[INFO] merge done")


def test_run_merge_sync_raises_when_subprocess_stderr_has_error(tmp_path):
    merge_root = tmp_path / "merge_result"
    merge_root.mkdir()
    tool = {"python": "python", "script": str(tmp_path / "start_log_scan.py")}
    (tmp_path / "start_log_scan.py").write_text("# stub", encoding="utf-8")

    proc = MagicMock()
    proc.returncode = 0
    proc.stderr = "start_log_scan.py: error: invalid int value: 'erge_files_list'"
    proc.stdout = ""

    with patch.object(ds, "resolve_scan_tool", return_value=tool), \
         patch.object(ds, "_load_org_files_for_merge", return_value=["/fake/a_org.xls"]), \
         patch.object(ds, "build_merge_argv", return_value=(["python", "scan.py", "-merge_files_list", "x"], None)), \
         patch.object(ds, "latest_merge_output_mtime", return_value=0.0), \
         patch.object(ds, "_merge_output_dir_names", return_value=set()), \
         patch("backend.services.dedup_scan.subprocess.run", return_value=proc):
        with pytest.raises(RuntimeError, match="merge subprocess reported errors"):
            ds.run_merge_sync(99)


def test_run_merge_sync_skips_failed_plan_run(db_session, sample_plan_run, monkeypatch):
    """ADR-0028 D2: FAILED PlanRun must not merge even with scan artifacts present."""
    from backend.models.enums import PlanRunStatus

    failed_counter = MagicMock()
    monkeypatch.setattr(metrics, "merge_skip_failed_plan_run_total", failed_counter)

    sample_plan_run.status = PlanRunStatus.FAILED.value
    db_session.commit()

    def _must_not_resolve_tool():
        raise AssertionError("merge tool must not be resolved for a FAILED PlanRun")

    with patch.object(ds, "resolve_scan_tool", side_effect=_must_not_resolve_tool):
        assert ds.run_merge_sync(sample_plan_run.id) == "skipped_failed"
    # P1：跳过路径计数（failed_plan_run 是预期门禁，计数不告警）
    failed_counter.inc.assert_called_once_with()


def test_run_merge_sync_allow_failed_does_not_skip(db_session, sample_plan_run, monkeypatch):
    """#697: 手动 allow_failed=True 时 FAILED 不再短路。"""
    from backend.models.enums import PlanRunStatus

    sample_plan_run.status = PlanRunStatus.FAILED.value
    db_session.commit()

    with patch.object(ds, "resolve_scan_tool", return_value=None):
        # 越过 FAILED 门禁后，缺工具仍返回空串（非 skipped_failed）
        assert ds.run_merge_sync(sample_plan_run.id, allow_failed=True) == ""


def test_run_merge_sync_skips_when_tool_not_configured(
    db_session, sample_plan_run, monkeypatch,
):
    """#518: STP_BACKEND_DEDUP_SCAN_* 缺失 → 静默跳过；P1 非零即告警计数。"""
    tool_counter = MagicMock()
    monkeypatch.setattr(metrics, "merge_skip_tool_not_configured_total", tool_counter)

    with patch.object(ds, "resolve_scan_tool", return_value=None):
        assert ds.run_merge_sync(sample_plan_run.id) == ""

    tool_counter.inc.assert_called_once_with()


def test_run_merge_sync_skips_no_org_files(db_session, sample_plan_run, monkeypatch):
    """无本轮 org 文件 → 静默跳过（空产物自然跳过，计数不告警）。"""
    no_files_counter = MagicMock()
    monkeypatch.setattr(metrics, "merge_skip_no_org_files_total", no_files_counter)

    tool = {"python": "python", "script": "/tmp/start_log_scan.py"}
    with patch.object(ds, "resolve_scan_tool", return_value=tool):
        assert ds.run_merge_sync(sample_plan_run.id) == ""

    no_files_counter.inc.assert_called_once_with()


def test_run_merge_all_platforms_records_per_platform_outcomes(
    db_session, sample_plan_run, monkeypatch,
):
    """多平台路由可观测：逐平台结果落 ``run_context.merge_platforms``。

    ADR-0032 B1 的「分区各自产出」此前只能靠查中心目录反推。工具/校验/发布**真失败**
    走 raise 而不是空串（见 ``test_run_merge_sync_raises_*``），本函数只记录正常返回的
    三种状态。
    """
    from backend.models.plan_run import PlanRun

    by_platform = {"mtk": "ok", "unisoc": ""}
    monkeypatch.setattr(
        ds, "run_merge_sync",
        lambda _run_id, *, platform=None, **_kw: by_platform[str(platform)],
    )

    assert ds.run_merge_all_platforms_sync(sample_plan_run.id) == "ok"

    db_session.expire_all()
    run = db_session.get(PlanRun, sample_plan_run.id)
    assert run.run_context["merge_platforms"]["platforms"] == {
        "mtk": "ok",
        "unisoc": "no_input",
    }


def test_run_merge_all_platforms_records_skipped_failed(
    db_session, sample_plan_run, monkeypatch,
):
    """全平台 skipped_failed → 聚合 skipped_failed，逐平台状态原样保留。"""
    from backend.models.plan_run import PlanRun

    monkeypatch.setattr(
        ds, "run_merge_sync",
        lambda _run_id, *, platform=None, **_kw: "skipped_failed",
    )

    assert ds.run_merge_all_platforms_sync(sample_plan_run.id) == "skipped_failed"

    db_session.expire_all()
    run = db_session.get(PlanRun, sample_plan_run.id)
    assert run.run_context["merge_platforms"]["platforms"] == {
        "mtk": "skipped_failed",
        "unisoc": "skipped_failed",
    }


def test_run_merge_all_platforms_publishes_and_registers_partitioned_uris(
    db_session, sample_plan_run, tmp_path, monkeypatch,
):
    """#2253：平台侧发布路径打通「发布 → 登记 → 下游判定」三段。

    既有 6 处 ``_publish_merge_to_center`` 调用**全部不传 ``platform``**，多平台聚合
    用例又把 ``run_merge_sync`` 整个 mock 掉——于是 ``merge/{platform}/`` 这条分支
    从未被执行，而下游 ``dedup_extract`` 是按 URI **形状**判平台分区的：发布落分区、
    登记落 flat 时下游会静默合并到错误位置（#766 的形态）。本用例用 stub 工具走真实
    ``run_merge_sync``，把三段的路径一致性钉住。
    """
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    import xlwt
    from backend.core.dedup_platform import scan_artifact_uri_platform
    from backend.models.plan_run_artifact import PlanRunArtifact
    from sqlalchemy import select

    run_id = sample_plan_run.id
    center = tmp_path / "center"
    center.mkdir()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))
    tool_dir = tmp_path / "tool"
    tool_dir.mkdir()
    (tool_dir / "start_log_scan.py").write_text("# stub", encoding="utf-8")
    tool = {"python": "python", "script": str(tool_dir / "start_log_scan.py")}
    merge_root = tool_dir / "merge_result"

    watermark = datetime.now(timezone.utc) - timedelta(hours=1)
    org_uris = {}
    for platform, host, name in (
        ("mtk", "host-a", "pr-a_org.xls"), ("unisoc", "host-b", "pr-b_org.xls"),
    ):
        org_path = center / "dedup" / str(run_id) / "scan" / platform / name
        org_path.parent.mkdir(parents=True, exist_ok=True)
        wb0 = xlwt.Workbook()
        ws0 = wb0.add_sheet("S")
        ws0.write(0, 0, "Path")
        ws0.write(1, 0, "/mnt/hdd/aee_events/.stp-scan/pr-x/F/S/aee_exp/"
                        "2026_0916_000000_000_db.00.NE/main.dbg")
        wb0.save(str(org_path))
        org_uris[platform] = str(org_path)
        db_session.add(PlanRunArtifact(
            plan_run_id=run_id, host_id=host,
            storage_uri=str(org_path),
            artifact_type=ds.ARTIFACT_TYPE_SCAN, size_bytes=1, created_at=watermark,
        ))
    db_session.commit()

    gt_script = tool_dir / "scan_result.py"
    gt_script.write_text("# fake gt", encoding="utf-8")
    gt_tool = {"python": "python", "script": str(gt_script)}
    seen_argv: list[list[str]] = []
    seen_mtk_listfiles: list[str] = []
    seen_gt_listfiles: list[str] = []

    def fake_run(argv, **_kwargs):
        seen_argv.append(list(argv))
        wb = xlwt.Workbook()
        ws = wb.add_sheet("S")
        ws.write(0, 0, "Path")
        ws.write(1, 0, "/mnt/hdd/aee_events/.stp-scan/pr-x/F/S/aee_exp/"
                       "2026_0916_000000_000_db.00.NE/main.dbg")
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        proc.stdout = ""
        script_name = Path(argv[1]).name
        listfile = Path(argv[argv.index("-merge_files_list") + 1])
        content = listfile.read_text(encoding="utf-8")
        if script_name == "scan_result.py":
            # UNISOC：GT 必须走 -merge_files_list + -o，绝不走 -d（平铺 *_org.xls 上 RC=1）
            if "-d" in argv:
                proc.returncode = 1
                proc.stderr = "ERROR: -d cannot merge flat *_org.xls"
                return proc
            seen_gt_listfiles.append(content)
            out = Path(argv[argv.index("-o") + 1])
            out.mkdir(parents=True, exist_ok=True)
            wb.save(str(out / "Result_MergeFiles.xls"))
            return proc
        # MTK 工具固定写 cwd/merge_result/{ts}/；清单在调用方 finally 里会被删，先存内容。
        seen_mtk_listfiles.append(content)
        out = merge_root / "2026_09_16_10_00_00_mtk"
        out.mkdir(parents=True, exist_ok=True)
        wb.save(str(out / "Result_MergeFiles.xls"))
        return proc

    with patch.object(ds, "resolve_scan_tool", return_value=tool), \
         patch.object(ds, "resolve_unisoc_merge_tool", return_value=gt_tool), \
         patch.object(ds, "scan_tool_supports_merge_files_list", return_value=True), \
         patch("backend.services.dedup_scan.subprocess.run", side_effect=fake_run):
        assert ds.run_merge_all_platforms_sync(
            run_id, round_started_at=watermark,
        ) == "ok"

    # 平台分工钉死：MTK 只收到 mtk 清单；UNISOC 只走 scan_result.py -merge_files_list -o、绝不带 -d/-side。
    gt_argv = next(a for a in seen_argv if Path(a[1]).name == "scan_result.py")
    assert "-merge_files_list" in gt_argv
    assert "-o" in gt_argv
    assert "-d" not in gt_argv
    assert "-side" not in gt_argv
    assert len(seen_mtk_listfiles) == 1
    assert org_uris["mtk"] in seen_mtk_listfiles[0]
    assert "/unisoc/" not in seen_mtk_listfiles[0]
    assert len(seen_gt_listfiles) == 1
    assert org_uris["unisoc"] in seen_gt_listfiles[0]
    assert "/mtk/" not in seen_gt_listfiles[0]

    db_session.expire_all()
    uris = db_session.execute(
        select(PlanRunArtifact.storage_uri).where(
            PlanRunArtifact.plan_run_id == run_id,
            PlanRunArtifact.artifact_type == ds.ARTIFACT_TYPE_MERGE,
        )
    ).scalars().all()
    assert len(uris) == 2
    for platform in ("mtk", "unisoc"):
        uri = next(u for u in uris if f"/merge/{platform}/" in u)
        # 登记形状 = 发布形状 = 下游判定形状。
        assert ds_extract._merge_uri_is_platform_partitioned(uri)
        assert scan_artifact_uri_platform(uri) == platform
    # 发布后本机中转照常删除（E-3：稳态下 merge_result/ 为空）。
    assert ds._merge_output_dir_names(merge_root) == set()


def test_run_merge_sync_unisoc_skips_when_gt_not_configured(
    db_session, sample_plan_run, monkeypatch,
):
    """ADR-0032 D11：UNISOC 工具未配置 → 跳过，且**不得**改走 MTK 工具解析。"""
    monkeypatch.delenv("STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF", raising=False)
    with patch.object(
        ds, "resolve_scan_tool",
        side_effect=AssertionError("unisoc must not resolve the MTK tool"),
    ):
        assert ds.run_merge_sync(sample_plan_run.id, platform="unisoc") == ""


_FAKE_GT_SCRIPT = '''
import sys
from pathlib import Path

import xlrd
import xlwt


def main() -> None:
    argv = sys.argv[1:]
    if "-d" in argv:
        print("ERROR: -d requires {version}/{device}/ tree, cannot merge flat *_org.xls", file=sys.stderr)
        sys.exit(1)
    listfile = Path(argv[argv.index("-merge_files_list") + 1])
    out_dir = Path(argv[argv.index("-o") + 1]) if "-o" in argv else Path.cwd()
    out_dir.mkdir(parents=True, exist_ok=True)
    groups: dict = {}
    order: list = []
    headers: list = []
    for raw_path in listfile.read_text(encoding="utf-8").splitlines():
        raw_path = raw_path.strip()
        if not raw_path:
            continue
        book = xlrd.open_workbook(raw_path)
        sheet = book.sheet_by_index(0)
        headers = [str(sheet.cell_value(0, c)).strip() for c in range(sheet.ncols)]
        for r in range(1, sheet.nrows):
            row = {headers[c]: sheet.cell_value(r, c) for c in range(sheet.ncols)}
            key = (row.get("ExpClass"), row.get("Detail"))
            if key not in groups:
                groups[key] = dict(row)
                groups[key]["Count"] = 0
                groups[key]["DeviceCount"] = 0
                order.append(key)
            groups[key]["Count"] += int(float(row.get("Count") or 0))
            groups[key]["DeviceCount"] += int(float(row.get("DeviceCount") or 0))
    wb = xlwt.Workbook()
    ws = wb.add_sheet("aeeexp")
    for c, header in enumerate(headers):
        ws.write(0, c, header)
    for r, key in enumerate(order, start=1):
        for c, header in enumerate(headers):
            ws.write(r, c, groups[key].get(header, ""))
    wb.save(str(out_dir / "Result_MergeFiles.xls"))


main()
'''


def test_run_merge_sync_unisoc_replay_keeps_assert_1_count_572(
    db_session, sample_plan_run, tmp_path, monkeypatch,
):
    """1750 同类回放（ADR-0032 v1.3 D11 第 6 条）：跨 3 host 的 Assert 同指纹行
    经已发布 Scan-Result-GT ``-merge_files_list`` 归并后必须保留——终表 37 条、
    Assert 恰 1 条、Count 合计 572、DeviceCount 合计 9；MTK 工具不得参与，
    且假 GT 遇到 ``-d`` 会退出码 1。
    """
    from datetime import datetime, timedelta, timezone

    import xlrd
    from sqlalchemy import select

    from backend.models.plan_run_artifact import PlanRunArtifact
    from backend.tests.script_package_site import Site

    run_id = sample_plan_run.id
    center = tmp_path / "center"
    center.mkdir()
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))
    # MTK 工具键刻意不配：UNISOC 成功即证明没有回落 MTK 链。
    monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_PYTHON", raising=False)
    monkeypatch.delenv("STP_BACKEND_DEDUP_SCAN_SCRIPT", raising=False)

    site = Site(tmp_path)
    site.add(
        "Scan-Result-GT", "2026.12.01", {"scan_result.py": _FAKE_GT_SCRIPT},
        script="scan_result.py", kind="tool",
    )
    for key, value in site.env().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(
        "STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF", "Scan-Result-GT/2026.12.01",
    )
    monkeypatch.setenv("STP_TOOLS_CACHE_ROOT", str(tmp_path / "tools_cache"))

    assert_row = {
        "ExpClass": "Assert", "ExpType": "assert",
        "Detail": "Check failed: mNative == 1", "CurProcess": "system_server",
        "Package": "android", "Path": "/agent/h/.stp-scan/e/aee_exp/db/main.dbg",
    }
    inputs = {
        "host-a": [dict(assert_row, Count=200, DeviceCount=3)],
        "host-b": [dict(assert_row, Count=190, DeviceCount=3)],
        "host-c": [dict(assert_row, Count=182, DeviceCount=3)],
    }
    hosts = ("host-a", "host-b", "host-c")
    for idx in range(36):
        inputs[hosts[idx % 3]].append({
            "ExpClass": "NativeCrash" if idx % 2 == 0 else "JavaCrash",
            "Detail": f"Other issue #{idx + 1}",
            "Count": 1,
            "DeviceCount": 1,
        })
    watermark = datetime.now(timezone.utc) - timedelta(hours=1)
    original_bytes: dict[str, bytes] = {}
    for host, rows in inputs.items():
        org_path = (
            center / "dedup" / str(run_id) / "scan" / "unisoc" / f"{host}_org.xls"
        )
        ds.write_dedup_xls(org_path, rows)
        original_bytes[host] = org_path.read_bytes()
        db_session.add(PlanRunArtifact(
            plan_run_id=run_id, host_id=host,
            storage_uri=str(org_path),
            artifact_type=ds.ARTIFACT_TYPE_SCAN,
            size_bytes=org_path.stat().st_size, created_at=watermark,
        ))
    db_session.commit()

    assert ds.run_merge_sync(
        run_id, platform="unisoc", round_started_at=watermark,
    ) == "ok"

    # 中心原件未被改写（只读打开，无原地修改）。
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
    assert merge_uris == [
        str(center / "dedup" / str(run_id) / "merge" / "unisoc" / "Result_MergeFiles.xls")
    ]

    book = xlrd.open_workbook(merge_uris[0])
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


def test_scan_completeness_scopes_to_since_watermark(
    db_session, sample_plan_run,
):
    """Earlier-round artifacts for the same host must not satisfy this round.

    Incremental scans reuse the same plan_run_id; without the ``since`` filter,
    host-a's stale row makes the first poll read 1/1 and break before host-a's
    new upload lands.
    """
    from datetime import datetime, timedelta, timezone

    from backend.models.plan_run_artifact import PlanRunArtifact

    run_id = sample_plan_run.id
    expected = {"host-a": {"mtk"}}
    stale_at = datetime(2026, 8, 8, 6, 0, tzinfo=timezone.utc)
    fresh_at = datetime(2026, 8, 8, 7, 0, tzinfo=timezone.utc)
    watermark = datetime(2026, 8, 8, 6, 30, tzinfo=timezone.utc)

    db_session.add_all([
        PlanRunArtifact(
            plan_run_id=run_id,
            host_id="host-a",
            storage_uri="/tmp/stale_org.xls",
            artifact_type=ds.ARTIFACT_TYPE_SCAN,
            size_bytes=100,
            created_at=stale_at,
        ),
        PlanRunArtifact(
            plan_run_id=run_id,
            host_id="host-a",
            storage_uri="/tmp/fresh_org.xls",
            artifact_type=ds.ARTIFACT_TYPE_SCAN,
            size_bytes=100,
            created_at=fresh_at,
        ),
    ])
    db_session.commit()

    # Stale row alone does not count once the watermark is past it.
    got = ds.scan_completeness(run_id, expected, since=watermark)
    assert (got.units_satisfied, got.units_expected) == (1, 1)
    assert got.hosts_with_artifacts == 1
    assert ds.scan_completeness(run_id, expected, since=fresh_at).complete
    assert not ds.scan_completeness(
        run_id, expected, since=fresh_at + timedelta(seconds=1)
    ).complete

    # Only the stale row exists before watermark — this is the re-trigger case.
    db_session.query(PlanRunArtifact).filter(
        PlanRunArtifact.storage_uri == "/tmp/fresh_org.xls"
    ).delete()
    db_session.commit()
    assert not ds.scan_completeness(run_id, expected, since=watermark).complete


def _scan_artifact(run_id, host_id, uri, *, at):
    from backend.models.plan_run_artifact import PlanRunArtifact

    return PlanRunArtifact(
        plan_run_id=run_id,
        host_id=host_id,
        storage_uri=uri,
        artifact_type=ds.ARTIFACT_TYPE_SCAN,
        size_bytes=100,
        created_at=at,
    )


def test_scan_completeness_pure_mtk_host_needs_only_mtk(db_session, sample_plan_run):
    """ADR-0032 B1「分区各自完备性判定」：纯 MTK host 不得被要求产出 UNISOC 报表。

    回归护栏：``require_platforms=DEDUP_PLATFORMS`` 期间要求**每个 host** 双平台齐，
    纯 MTK host 因此永远判不齐、每轮烧满轮询预算并误报 partial。
    """
    from datetime import datetime, timezone

    run_id = sample_plan_run.id
    expected = {"host-a": {"mtk"}}
    since = datetime(2026, 9, 15, 10, 0, tzinfo=timezone.utc)

    assert not ds.scan_completeness(run_id, expected, since=since).complete

    db_session.add(_scan_artifact(
        run_id, "host-a", "/nfs/dedup/1/mtk/host-a_Result_org.xls", at=since,
    ))
    db_session.commit()
    got = ds.scan_completeness(run_id, expected, since=since)
    assert got.complete
    assert (got.units_satisfied, got.units_expected) == (1, 1)


def test_scan_completeness_pure_unisoc_host_needs_only_unisoc(
    db_session, sample_plan_run,
):
    """对称面：纯 UNISOC host 不得被要求产出 MTK 报表。"""
    from datetime import datetime, timezone

    run_id = sample_plan_run.id
    since = datetime(2026, 9, 15, 10, 0, tzinfo=timezone.utc)
    db_session.add(_scan_artifact(
        run_id, "host-u", "/nfs/dedup/1/unisoc/host-u_Result_org.xls", at=since,
    ))
    db_session.commit()
    assert ds.scan_completeness(run_id, {"host-u": {"unisoc"}}, since=since).complete


def test_scan_completeness_mixed_host_waits_for_both_platforms(
    db_session, sample_plan_run,
):
    """混平台 host 仍必须两平台都到齐——MTK 先到不得提前满足屏障（#1071 原意）。"""
    from datetime import datetime, timezone

    run_id = sample_plan_run.id
    expected = {"host-mixed": {"mtk", "unisoc"}}
    since = datetime(2026, 9, 15, 10, 0, tzinfo=timezone.utc)

    db_session.add(_scan_artifact(
        run_id, "host-mixed", "/nfs/dedup/1/mtk/host-mixed_Result_org.xls", at=since,
    ))
    db_session.commit()
    got = ds.scan_completeness(run_id, expected, since=since)
    assert (got.units_satisfied, got.units_expected) == (1, 2)
    assert not got.complete

    db_session.add(_scan_artifact(
        run_id, "host-mixed", "/nfs/dedup/1/unisoc/host-mixed_Result_org.xls", at=since,
    ))
    db_session.commit()
    got = ds.scan_completeness(run_id, expected, since=since)
    assert got.complete
    assert got.units_satisfied == 2


def test_scan_completeness_mixed_fleet_counts_units_per_host_platform(
    db_session, sample_plan_run,
):
    """三型 host 混跑（纯 MTK / 纯 UNISOC / 混平台）→ 4 个完备性单位。"""
    from datetime import datetime, timezone

    run_id = sample_plan_run.id
    expected = {
        "host-mtk": {"mtk"},
        "host-unisoc": {"unisoc"},
        "host-mixed": {"mtk", "unisoc"},
    }
    since = datetime(2026, 9, 15, 10, 0, tzinfo=timezone.utc)
    db_session.add_all([
        _scan_artifact(run_id, "host-mtk", "/nfs/dedup/1/mtk/a.xls", at=since),
        _scan_artifact(run_id, "host-unisoc", "/nfs/dedup/1/unisoc/b.xls", at=since),
        _scan_artifact(run_id, "host-mixed", "/nfs/dedup/1/mtk/c.xls", at=since),
    ])
    db_session.commit()

    got = ds.scan_completeness(run_id, expected, since=since)
    assert (got.units_satisfied, got.units_expected) == (3, 4)
    assert got.hosts_with_artifacts == 3
    assert not got.complete


def test_scan_completeness_empty_expectation_is_trivially_complete(
    db_session, sample_plan_run,
):
    """无采集实现的平台（如 QCOM）不产生期望 → 不为它等待、也不误报缺产物。"""
    from datetime import datetime, timezone

    got = ds.scan_completeness(
        sample_plan_run.id, {}, since=datetime(2026, 9, 15, tzinfo=timezone.utc),
    )
    assert got.complete
    assert (got.units_satisfied, got.units_expected, got.hosts_with_artifacts) == (0, 0, 0)


# ── merge 产物中心化（2026-08-31）────────────────────────────────────

class TestPublishMergeToCenter:
    def test_publishes_to_center_dedup_merge(self, tmp_path, monkeypatch):
        merge_dir = tmp_path / "merge_result" / "2026_08_30_22_18_02"
        merge_dir.mkdir(parents=True)
        (merge_dir / "Result_MergeFiles.xls").write_text("x", encoding="utf-8")
        (merge_dir / "statistics.txt").write_text("s", encoding="utf-8")
        center = tmp_path / "center"
        center.mkdir()
        monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))

        dest = ds._publish_merge_to_center(270, merge_dir)
        assert dest is not None
        assert dest == center / "dedup" / "270" / "merge"
        assert (dest / "Result_MergeFiles.xls").is_file()
        assert (dest / "statistics.txt").is_file()

    def test_returns_none_when_center_unconfigured(self, tmp_path, monkeypatch):
        merge_dir = tmp_path / "merge_result" / "d1"
        merge_dir.mkdir(parents=True)
        (merge_dir / "Result_MergeFiles.xls").write_text("x", encoding="utf-8")
        monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
        assert ds._publish_merge_to_center(270, merge_dir) is None

    def test_raises_when_center_copy_oserror(self, tmp_path, monkeypatch):
        """#1074: 中心已配置但 copy 失败不得静默 None。"""
        merge_dir = tmp_path / "merge_result" / "d_fail"
        merge_dir.mkdir(parents=True)
        (merge_dir / "Result_MergeFiles.xls").write_text("x", encoding="utf-8")
        center = tmp_path / "center"
        center.mkdir()
        monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))

        with patch("backend.services.dedup_scan.shutil.copytree", side_effect=OSError("disk full")):
            with pytest.raises(RuntimeError, match="merge center publish failed"):
                ds._publish_merge_to_center(270, merge_dir)

    def test_publish_is_idempotent_overwrite(self, tmp_path, monkeypatch):
        merge_dir = tmp_path / "merge_result" / "d2"
        merge_dir.mkdir(parents=True)
        (merge_dir / "Result_MergeFiles.xls").write_text("new", encoding="utf-8")
        center = tmp_path / "center"
        center.mkdir()
        monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))
        ds._publish_merge_to_center(270, merge_dir)
        dest = ds._publish_merge_to_center(270, merge_dir)  # 重跑覆盖
        assert (dest / "Result_MergeFiles.xls").read_text(encoding="utf-8") == "new"

    def test_publishes_to_platform_partitioned_dest(self, tmp_path, monkeypatch):
        """#2253：带 platform 的发布落 ``merge/{platform}/``，且下游按形状判定为分区 URI。

        ADR-0032 B1 的平台分区此前**零覆盖**（既有 6 处调用全部不传 platform）：
        发布路径与登记路径必须同形，否则 ``dedup_extract`` 会按形状把 jira bundle
        放到错误位置（#766 的静默丢弃形态）。
        """
        center = tmp_path / "center"
        center.mkdir()
        monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))

        dests = {}
        for platform in ("mtk", "unisoc"):
            merge_dir = tmp_path / f"merge_result_{platform}" / "d1"
            merge_dir.mkdir(parents=True)
            (merge_dir / "Result_MergeFiles.xls").write_text("x", encoding="utf-8")
            dests[platform] = ds._publish_merge_to_center(270, merge_dir, platform=platform)

        assert dests["mtk"] == center / "dedup" / "270" / "merge" / "mtk"
        assert dests["unisoc"] == center / "dedup" / "270" / "merge" / "unisoc"
        for platform, dest in dests.items():
            assert (dest / "Result_MergeFiles.xls").is_file()
            uri = str(dest / "Result_MergeFiles.xls")
            assert ds_extract._merge_uri_is_platform_partitioned(uri)
            assert ds_extract._resolve_merge_xls_jira_dest(
                tmp_path / "jira", dest / "Result_MergeFiles.xls",
            ) == tmp_path / "jira" / "merge" / platform / "Result_MergeFiles.xls"

    def test_flat_publish_is_not_platform_partitioned(self, tmp_path, monkeypatch):
        """不带 platform 的发布保持 flat 形状（既有行为，回归钉住）。"""
        merge_dir = tmp_path / "merge_result" / "d3"
        merge_dir.mkdir(parents=True)
        (merge_dir / "Result_MergeFiles.xls").write_text("x", encoding="utf-8")
        center = tmp_path / "center"
        center.mkdir()
        monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))

        dest = ds._publish_merge_to_center(270, merge_dir)

        assert dest == center / "dedup" / "270" / "merge"
        assert not ds_extract._merge_uri_is_platform_partitioned(
            str(dest / "Result_MergeFiles.xls"))


# ── merge 报告 Path 对外重写（2026-08-31）────────────────────────────

class TestMapAgentPathToCenter:
    def test_maps_stp_scan_path_to_center(self):
        src = ("/mnt/hdd/aee_events/.stp-scan/pr280-mc7gh7g0/"
               "MLD-LX2_16_260804V71_0831_MonkeyAEEinfo/AYCGNX6728006411/aee_exp/"
               "2026_0831_020000_789_db.fatal.04.KE/db.fatal.00.KEx/"
               "db.fatal.00.KE.dbg.DEC/__exp_main.txt")
        got = ds._map_agent_path_to_center(src, 280, "/mnt/stp-aee")
        assert got == "/mnt/stp-aee/devices/280/2026_0831_020000_789_db.fatal.04.KE/"

    def test_maps_vendor_aee_exp(self):
        src = ("/mnt/hdd/aee_events/.stp-scan/pr280-x/"
               "FOLDER/SERIAL/vendor_aee_exp/2026_0807_231846_000_db.00.NE/main.dbg")
        got = ds._map_agent_path_to_center(src, 280, "/mnt/stp-aee")
        assert got == "/mnt/stp-aee/devices/280/2026_0807_231846_000_db.00.NE/"

    def test_non_event_path_unchanged(self):
        assert ds._map_agent_path_to_center(
            "/mnt/hdd/aee_events/Result_x.xls", 280, "/mnt/stp-aee"
        ) == "/mnt/hdd/aee_events/Result_x.xls"


class TestRewriteMergeReportPaths:
    def test_rewrites_path_column_in_xls(self, tmp_path):
        import xlwt

        # 隔离 center：建 devices/280/04（本 run 候选存在——不触发兜底）
        center = tmp_path / "center"
        ev = center / "devices" / "280" / "2026_0831_020000_789_db.fatal.04.KE"
        ev.mkdir(parents=True)

        xls = tmp_path / "Result_MergeFiles.xls"
        wb = xlwt.Workbook()
        ws = wb.add_sheet("Sheet1")
        ws.write(0, 0, "Id"); ws.write(0, 1, "Path"); ws.write(0, 2, "ExpClass")
        ws.write(1, 0, "0.0")
        ws.write(1, 1, ("/mnt/hdd/aee_events/.stp-scan/pr280-x/F/S/aee_exp/"
                        "2026_0831_020000_789_db.fatal.04.KE/__exp_main.txt"))
        ws.write(1, 2, "Kernel (KE)")
        wb.save(str(xls))

        n = ds._rewrite_merge_report_paths_to_center(tmp_path, 280, str(center))
        assert n == 1
        import xlrd
        book = xlrd.open_workbook(str(xls))
        sheet = book.sheet_by_index(0)
        assert sheet.cell_value(1, 1) == (
            f"{center}/devices/280/2026_0831_020000_789_db.fatal.04.KE/")
        assert sheet.cell_value(1, 2) == "Kernel (KE)"  # 其余列原样

    @pytest.mark.parametrize(
        ("header", "warns"),
        [
            ("Path", False),
            ("path", False),      # 大小写容忍
            (" Path ", False),    # 首尾空白容忍
            ("FilePath", True),   # 改名 → 必须留痕
            # BOM（U+FEFF）：str.strip() 不剥，落进按名依赖的盲区
            ("\ufeffPath", True),
        ],
    )
    def test_path_column_drift_is_visible(self, tmp_path, caplog, header, warns):
        """#2256：按名依赖取不到 Path 列时不再静默跳过，且容忍面与盲区边界可钉。

        工具已实证会改写表头（UNISOC→MTK 形态归一），本仓库按列名消费——
        「表头漂移」必须与「本轮确实没有可重写的行」在日志上可分。
        """
        import logging

        import xlwt

        xls = tmp_path / "Result_MergeFiles.xls"
        wb = xlwt.Workbook()
        ws = wb.add_sheet("Sheet1")
        ws.write(0, 0, header)
        ws.write(1, 0, "/mnt/hdd/aee_events/.stp-scan/pr280-x/F/S/aee_exp/"
                       "2026_0831_020000_789_db.fatal.04.KE/__exp_main.txt")
        wb.save(str(xls))

        with caplog.at_level(logging.WARNING, logger=ds.__name__):
            ds._rewrite_merge_report_paths_to_center(tmp_path, 280, str(tmp_path / "center"))

        drift = [
            record for record in caplog.records
            if record.getMessage().startswith("merge_report_path_column_missing")
        ]
        assert bool(drift) is warns
        if warns:
            # 留痕带实际表头（不可见字符在日志里是转义形态，故比参数而非文本）。
            assert header in drift[0].args[1]

    def test_publish_rewrites_center_copy(self, tmp_path, monkeypatch):
        import xlwt

        merge_dir = tmp_path / "merge_result" / "d1"
        merge_dir.mkdir(parents=True)
        xls = merge_dir / "Result_MergeFiles.xls"
        wb = xlwt.Workbook()
        ws = wb.add_sheet("S")
        ws.write(0, 0, "Path")
        ws.write(1, 0, ("/mnt/hdd/aee_events/.stp-scan/pr280-x/F/S/aee_exp/"
                        "2026_0807_231846_000_db.00.NE/main.dbg"))
        wb.save(str(xls))
        center = tmp_path / "center"
        center.mkdir()
        monkeypatch.setenv("STP_AEE_NFS_ROOT", str(center))

        dest = ds._publish_merge_to_center(280, merge_dir)
        assert dest is not None
        import xlrd
        book = xlrd.open_workbook(str(dest / "Result_MergeFiles.xls"))
        assert book.sheet_by_index(0).cell_value(1, 0) == (
            f"{center}/devices/280/2026_0807_231846_000_db.00.NE/")


class TestResolveCenterEventPath:
    """#2476：历史 run 兜底改查 DLE 台账（不再对中心盘做 devices/* 跨 run glob）。"""

    @staticmethod
    def _seed_run(db_session, name="risk-obs-plan"):
        """真 PlanRun 行（`device_log_event.plan_run_id` 有 FK，不能凭空填号）。"""
        from backend.models.plan import Plan
        from backend.models.plan_run import PlanRun

        plan = Plan(name=name)
        db_session.add(plan)
        db_session.flush()
        run = PlanRun(
            plan_id=plan.id, status="SUCCESS", plan_snapshot={}, run_type="MANUAL",
        )
        db_session.add(run)
        db_session.flush()
        return run.id

    @staticmethod
    def _seed_dle(db_session, sample_device, remote_path, run_id=None):
        from datetime import datetime, timezone

        from backend.models.device_log_event import DeviceLogEvent

        db_session.add(DeviceLogEvent(
            serial=sample_device.serial,
            platform="MTK",
            event_type="AEE",
            detected_at=datetime.now(timezone.utc),
            state="REMOTE",
            local_path="/tmp/local",
            remote_path=remote_path,
            host_id=sample_device.host_id,
            plan_run_id=run_id,
        ))
        db_session.commit()

    def test_prefers_current_run(self, tmp_path):
        center = tmp_path / "center"
        ev = center / "devices" / "287" / "2026_0807_231846_000_db.00.NE"
        ev.mkdir(parents=True)
        assert ds._resolve_center_event_path(
            str(center), 287, "2026_0807_231846_000_db.00.NE"
        ) == f"{center}/devices/287/2026_0807_231846_000_db.00.NE/"

    def test_falls_back_to_history_run_via_dle(
        self, tmp_path, db_session, sample_device,
    ):
        center = tmp_path / "center"
        hist_run = self._seed_run(db_session, "hist-plan")
        old = center / "devices" / str(hist_run) / "2026_0830_223000_456_db.fatal.02.KE"
        old.mkdir(parents=True)
        self._seed_dle(db_session, sample_device, str(old), run_id=hist_run)

        got = ds._resolve_center_event_path(
            str(center), 987654, "2026_0830_223000_456_db.fatal.02.KE")
        assert got == f"{old}/"

    def test_prefers_newest_run(self, tmp_path, db_session, sample_device):
        """多条候选时取**最新** run 的副本（旧实现取字典序最小 = 最旧）。"""
        center = tmp_path / "center"
        older_run = self._seed_run(db_session, "older-plan")
        newer_run = self._seed_run(db_session, "newer-plan")
        older = center / "devices" / str(older_run) / "2026_0830_223000_456_db.fatal.02.KE"
        newer = center / "devices" / str(newer_run) / "2026_0830_223000_456_db.fatal.02.KE"
        older.mkdir(parents=True)
        newer.mkdir(parents=True)
        self._seed_dle(db_session, sample_device, str(older), run_id=older_run)
        self._seed_dle(db_session, sample_device, str(newer), run_id=newer_run)

        got = ds._resolve_center_event_path(
            str(center), 987654, "2026_0830_223000_456_db.fatal.02.KE")
        assert got == f"{newer}/"

    def test_ignores_candidate_outside_center_root(
        self, tmp_path, db_session, sample_device,
    ):
        """台账里可能有别的站点根的路径——只认落在本 center_root 下的副本。"""
        center = tmp_path / "center"
        (center / "devices").mkdir(parents=True)
        other_run = self._seed_run(db_session, "other-plan")
        other_root = tmp_path / "other-site" / "devices" / str(other_run) / "2026_0830_223000_456_db.fatal.02.KE"
        other_root.mkdir(parents=True)
        self._seed_dle(db_session, sample_device, str(other_root), run_id=other_run)

        got = ds._resolve_center_event_path(
            str(center), 987654, "2026_0830_223000_456_db.fatal.02.KE")
        assert got == f"{center}/devices/987654/2026_0830_223000_456_db.fatal.02.KE/"

    def test_dle_dir_missing_on_disk_keeps_candidate(
        self, tmp_path, db_session, sample_device,
    ):
        """台账有行但副本已不在盘上（retention 已清）→ 仍回落到原映射。"""
        center = tmp_path / "center"
        (center / "devices").mkdir(parents=True)
        gone_run = self._seed_run(db_session, "gone-plan")
        self._seed_dle(
            db_session, sample_device,
            f"{center}/devices/{gone_run}/2026_0830_223000_456_db.fatal.02.KE",
            run_id=gone_run,
        )

        got = ds._resolve_center_event_path(
            str(center), 987654, "2026_0830_223000_456_db.fatal.02.KE")
        assert got == f"{center}/devices/987654/2026_0830_223000_456_db.fatal.02.KE/"

    def test_no_dle_row_keeps_candidate(self, tmp_path, db_session):
        center = tmp_path / "center"
        (center / "devices").mkdir(parents=True)
        got = ds._resolve_center_event_path(
            str(center), 287, "2026_0830_223000_456_db.fatal.02.KE")
        assert got == f"{center}/devices/287/2026_0830_223000_456_db.fatal.02.KE/"

    def test_rewrite_falls_back_integration(
        self, tmp_path, db_session, sample_device,
    ):
        import xlwt

        # 历史 run 270 有 02 事件副本；报表引用 02（本 run 287 未上送）
        center = tmp_path / "center"
        hist_run = self._seed_run(db_session, "int-plan")
        old = center / "devices" / str(hist_run) / "2026_0830_223000_456_db.fatal.02.KE"
        old.mkdir(parents=True)
        (old / "__exp_main.txt").write_text("x", encoding="utf-8")
        self._seed_dle(db_session, sample_device, str(old), run_id=hist_run)

        xls = tmp_path / "Result_MergeFiles.xls"
        wb = xlwt.Workbook()
        ws = wb.add_sheet("S")
        ws.write(0, 0, "Path")
        ws.write(1, 0, ("/mnt/hdd/aee_events/.stp-scan/pr287-x/F/S/aee_exp/"
                        "2026_0830_223000_456_db.fatal.02.KE/__exp_main.txt"))
        wb.save(str(xls))

        ds._rewrite_merge_report_paths_to_center(tmp_path, 287, str(center))
        import xlrd
        book = xlrd.open_workbook(str(xls))
        assert book.sheet_by_index(0).cell_value(1, 0) == f"{old}/"

    def test_source_has_no_cross_run_glob(self):
        """契约测试 ③：本路径不得再对着中心盘做 `devices/*` 跨 run glob。"""
        # 锚点编在「取代跨 run glob 的那一样东西」上：按 DLE 事件目录精确定位中心目录。
        # 用 def 行并钉次数——函数被复制或多处各写一份也是漂移（#2639）。
        guard = SourceGuard.of_module(ds).anchored("def _center_event_dir_from_dle", expect=1)
        guard.assert_absent(
            'Path(center_root, "devices").glob',
            why="中心盘 devices/* 跨 run glob 会串到别的 plan_run 的产物（#2888 契约 ③）",
        )


# ── #2888：二次 merge 覆盖中心同名产物时，登记行随内容刷新 ──────────────────

def _merge_xls_row(db_session, plan_run_id, uri):
    from sqlalchemy import select

    from backend.models.plan_run_artifact import PlanRunArtifact

    return db_session.execute(
        select(PlanRunArtifact).where(
            PlanRunArtifact.plan_run_id == plan_run_id,
            PlanRunArtifact.storage_uri == uri,
        )
    ).scalars().all()


def test_merge_artifact_register_refreshes_size_on_overwrite(
    db_session, sample_plan_run, tmp_path, caplog,
):
    """#2888：中心固定路径 + copytree 覆盖 => 内容换了而 URI 不变。

    旧行为：命中既有行直接跳过 ⇒ `size_bytes` 停在旧值（DB 说 X、盘上 Y）。
    新语义：同一 URI = 该 run+platform 的**最新** merge 结果，登记行随之刷新，
    旧值进 warning 日志留痕。
    """
    import logging

    merge_dir = tmp_path / "merge"
    merge_dir.mkdir()
    xls = merge_dir / "Result_MergeFiles.xls"
    xls.write_bytes(b"a" * 100)

    assert ds._register_merge_artifacts(db_session, sample_plan_run.id, merge_dir) == 1
    rows = _merge_xls_row(db_session, sample_plan_run.id, str(xls))
    assert [r.size_bytes for r in rows] == [100]

    # 第二次 merge：同名文件被覆盖（内容变了），URI 不变
    xls.write_bytes(b"b" * 250)
    with caplog.at_level(logging.WARNING):
        assert ds._register_merge_artifacts(db_session, sample_plan_run.id, merge_dir) == 0
    db_session.expire_all()
    rows = _merge_xls_row(db_session, sample_plan_run.id, str(xls))
    assert len(rows) == 1, "不得产生重复行（唯一约束 + 先查后写不变）"
    assert rows[0].size_bytes == 250, "磁盘内容已换，登记行必须同步"
    assert "merge_artifact_overwritten" in caplog.text
    assert "old_size=100" in caplog.text and "new_size=250" in caplog.text


def test_merge_artifact_register_noop_when_size_unchanged(
    db_session, sample_plan_run, tmp_path, caplog,
):
    """尺寸未变（幂等重跑）：不写库、不告警。"""
    import logging

    merge_dir = tmp_path / "merge"
    merge_dir.mkdir()
    xls = merge_dir / "Result_MergeFiles.xls"
    xls.write_bytes(b"x" * 64)
    assert ds._register_merge_artifacts(db_session, sample_plan_run.id, merge_dir) == 1

    with caplog.at_level(logging.WARNING):
        assert ds._register_merge_artifacts(db_session, sample_plan_run.id, merge_dir) == 0
    assert "merge_artifact_overwritten" not in caplog.text
    rows = _merge_xls_row(db_session, sample_plan_run.id, str(xls))
    assert [r.size_bytes for r in rows] == [64]


def test_merge_artifact_register_backfills_null_size(
    db_session, sample_plan_run, tmp_path,
):
    """历史行为 nullable：既有行 size 为 None 时也要补齐（同一条刷新路径）。"""
    from backend.models.plan_run_artifact import PlanRunArtifact

    merge_dir = tmp_path / "merge"
    merge_dir.mkdir()
    xls = merge_dir / "Result_MergeFiles.xls"
    xls.write_bytes(b"y" * 40)
    db_session.add(PlanRunArtifact(
        plan_run_id=sample_plan_run.id,
        host_id=None,
        storage_uri=str(xls),
        artifact_type=ds.ARTIFACT_TYPE_MERGE,
        size_bytes=None,
    ))
    db_session.commit()

    assert ds._register_merge_artifacts(db_session, sample_plan_run.id, merge_dir) == 0
    db_session.expire_all()
    rows = _merge_xls_row(db_session, sample_plan_run.id, str(xls))
    assert [r.size_bytes for r in rows] == [40]


def _add_merge_artifact(db_session, run_id, *, host, name, round_id, created_at):
    from backend.models.plan_run_artifact import PlanRunArtifact

    uri = f"/center/dedup/{run_id}/scan/mtk/{name}"
    db_session.add(PlanRunArtifact(
        plan_run_id=run_id,
        host_id=host,
        storage_uri=uri,
        artifact_type=ds.ARTIFACT_TYPE_SCAN,
        size_bytes=1,
        scan_round_id=round_id,
        created_at=created_at,
    ))
    return uri


def test_load_org_files_for_merge_dedupes_same_host_within_round(
    db_session, sample_plan_run,
):
    """#3935 反例①：选中轮内同一主机多份报表只取最新一份（不再重复计数）。"""
    from datetime import datetime, timedelta

    round_id = "2026-11-11T03:03:07.007712+00:00"
    started = datetime.fromisoformat(round_id)
    run_id = sample_plan_run.id
    older = _add_merge_artifact(
        db_session, run_id, host="15.83", name="15.83_Result_1_org.xls",
        round_id=round_id, created_at=started + timedelta(seconds=1),
    )
    newer = _add_merge_artifact(
        db_session, run_id, host="15.83", name="15.83_Result_2_org.xls",
        round_id=round_id, created_at=started + timedelta(seconds=2),
    )
    db_session.commit()

    paths = ds._load_org_files_for_merge(
        run_id, scan_round_id=round_id, round_started_at=started, platform="mtk",
    )
    assert paths == [newer], paths
    assert older not in paths


def test_load_org_files_for_merge_covers_late_hosts_without_unbounding_history(
    db_session, sample_plan_run,
):
    """#3935 反例②：最新轮只登记部分主机时，窗口内旧轮主机仍进入 merge 输入。

    窗口下界 = run 终态时刻（1256：中止后 11:01/11:03 两轮都晚于终态）；
    同一主机跨轮只取最新一份，每台主机每平台一份。
    """
    from datetime import datetime, timedelta, timezone

    run_id = sample_plan_run.id
    ended = datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc)
    sample_plan_run.status = "FAILED"
    sample_plan_run.ended_at = ended
    old_round = "2026-11-11T03:01:30.767403+00:00"
    new_round = "2026-11-11T03:03:07.007712+00:00"
    old_at = datetime.fromisoformat(old_round)
    new_at = datetime.fromisoformat(new_round)
    a_old = _add_merge_artifact(
        db_session, run_id, host="15.84", name="15.84_Result_old_org.xls",
        round_id=old_round, created_at=old_at + timedelta(seconds=1),
    )
    c_old = _add_merge_artifact(
        db_session, run_id, host="9.126", name="9.126_Result_old_org.xls",
        round_id=old_round, created_at=old_at + timedelta(seconds=1),
    )
    a_new = _add_merge_artifact(
        db_session, run_id, host="15.84", name="15.84_Result_new_org.xls",
        round_id=new_round, created_at=new_at + timedelta(seconds=1),
    )
    b_new = _add_merge_artifact(
        db_session, run_id, host="15.86", name="15.86_Result_new_org.xls",
        round_id=new_round, created_at=new_at + timedelta(seconds=1),
    )
    db_session.commit()

    strict = ds._load_org_files_for_merge(
        run_id, scan_round_id=new_round, round_started_at=new_at, platform="mtk",
    )
    assert sorted(strict) == sorted([a_new, b_new])

    # 无终态时刻（run 仍在跑）时窗口不扩大：仍是单轮行为（#1077）。
    anchor_only = ds._load_org_files_for_merge(
        run_id, scan_round_id=new_round, round_started_at=new_at, platform="mtk",
        include_late_hosts=True,
    )
    assert sorted(anchor_only) == sorted([a_new, b_new])

    # 终态窗口：旧轮只有 9.126 的报表 → 补进来；15.84 用最新轮那份。
    window = ds._load_org_files_for_merge(
        run_id, scan_round_id=new_round, round_started_at=ended, platform="mtk",
        include_late_hosts=True,
    )
    assert sorted(window) == sorted([a_new, b_new, c_old])
    assert a_old not in window


def test_load_org_files_for_merge_refuses_unbounded_history_with_late_hosts(
    db_session, sample_plan_run,
):
    """#1077 不放松：即使允许迟到主机，没有轮次下界仍拒绝合并全部历史。"""
    from datetime import datetime, timezone

    _add_merge_artifact(
        db_session, sample_plan_run.id, host="15.84", name="15.84_Result_org.xls",
        round_id="2026-11-11T03:01:30+00:00",
        created_at=datetime(2026, 11, 11, 3, 1, tzinfo=timezone.utc),
    )
    db_session.commit()

    assert ds._load_org_files_for_merge(
        sample_plan_run.id, include_late_hosts=True,
    ) == []


def test_load_org_files_for_merge_dedupes_per_host_and_platform(
    db_session, sample_plan_run,
):
    """同一主机的 MTK/UNISOC 报表是两份输入，去重键必须带平台。"""
    from datetime import datetime, timedelta

    from backend.models.plan_run_artifact import PlanRunArtifact

    run_id = sample_plan_run.id
    round_id = "2026-11-11T03:03:07+00:00"
    started = datetime.fromisoformat(round_id)
    mtk_old = _add_merge_artifact(
        db_session, run_id, host="host-a", name="host-a_Result_1_org.xls",
        round_id=round_id, created_at=started + timedelta(seconds=1),
    )
    mtk_new = _add_merge_artifact(
        db_session, run_id, host="host-a", name="host-a_Result_2_org.xls",
        round_id=round_id, created_at=started + timedelta(seconds=2),
    )
    unisoc = f"/center/dedup/{run_id}/scan/unisoc/host-a_Result_1_org.xls"
    db_session.add(PlanRunArtifact(
        plan_run_id=run_id, host_id="host-a", storage_uri=unisoc,
        artifact_type=ds.ARTIFACT_TYPE_SCAN, size_bytes=1,
        scan_round_id=round_id, created_at=started + timedelta(seconds=1),
    ))
    db_session.commit()

    paths = ds._load_org_files_for_merge(
        run_id, scan_round_id=round_id, round_started_at=started,
    )
    assert sorted(paths) == sorted([mtk_new, unisoc])
    assert mtk_old not in paths


def test_run_merge_sync_manual_window_starts_at_run_end(
    db_session, sample_plan_run, monkeypatch,
):
    """扩窗只在终态 + ended_at；RUNNING 即便残留 ended_at 也保持单轮（#3935 r2）。"""
    from datetime import datetime, timezone

    round_id = "2026-11-11T03:03:07+00:00"
    started = datetime.fromisoformat(round_id)
    ended = datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc)
    captured = {}

    def _fake_loader(_run_id, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(ds, "_load_org_files_for_merge", _fake_loader)
    tool = {"python": "python", "script": "/tmp/start_log_scan.py"}

    with patch.object(ds, "resolve_scan_tool", return_value=tool):
        # RUNNING 且无 ended_at：单轮，窗口下界 = 锚点开始时刻。
        assert ds.run_merge_sync(
            sample_plan_run.id, scan_round_id=round_id,
            round_started_at=started, include_late_hosts=True,
            allow_failed=True,
        ) == ""
        assert captured["round_started_at"] == started
        assert captured["include_late_hosts"] is False

        # RUNNING 但存量 ended_at 非空：仍不扩窗（B2 回归）。
        captured.clear()
        sample_plan_run.ended_at = ended
        db_session.commit()
        assert ds.run_merge_sync(
            sample_plan_run.id, scan_round_id=round_id,
            round_started_at=started, include_late_hosts=True,
            allow_failed=True,
        ) == ""
        assert captured["round_started_at"] == started
        assert captured["include_late_hosts"] is False

        # 终态 + ended_at：窗口下界取较早者，允许回退。
        captured.clear()
        sample_plan_run.status = "FAILED"
        db_session.commit()
        assert ds.run_merge_sync(
            sample_plan_run.id, scan_round_id=round_id,
            round_started_at=started, include_late_hosts=True,
            allow_failed=True,
        ) == ""
        assert captured["round_started_at"] == ended
        assert captured["include_late_hosts"] is True
