"""ADR-0032 v1.2 D11 / ADR-0062 v2.1 D6A：控制面 merge 按平台分引擎。

验收：MTK 与未指定平台仍是 ``StartLogScanMergeEngine``（``-merge_files_list``
argv 与历史门面等价、命令不变）；UNISOC 是 ``ScanResultGtMergeEngine``
（``scan_result.py -d <暂存目录>``，绝不出现 ``-merge_files_list``）；UNISOC
工具只认 ``STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF`` 指向的已发布且
整包 sha 校验通过的 Scan-Result-GT 包，未登记/已退役/sha 不符一律拒收。
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.services import dedup_scan as ds
from backend.services.dedup import (
    ScanResultGtMergeEngine,
    StartLogScanMergeEngine,
    get_control_plane_merge_engine,
    resolve_unisoc_merge_tool,
)
from backend.services.dedup.base import DedupMergeEngine, MergeArgv
from backend.tests.script_package_site import Site


@pytest.fixture(autouse=True)
def _reset_merge_probe_cache():
    ds.reset_merge_capability_cache_for_tests()
    yield
    ds.reset_merge_capability_cache_for_tests()


def test_get_control_plane_merge_engine_splits_by_platform():
    """D11：unisoc → GT 引擎；mtk / None → MTK 引擎（两实例不得同一）。"""
    mtk = get_control_plane_merge_engine("mtk")
    unisoc = get_control_plane_merge_engine("unisoc")
    none = get_control_plane_merge_engine(None)
    assert isinstance(mtk, StartLogScanMergeEngine)
    assert isinstance(unisoc, ScanResultGtMergeEngine)
    assert none is mtk
    assert unisoc is not mtk


def test_engines_are_dedup_merge_engine_acl():
    assert isinstance(get_control_plane_merge_engine("unisoc"), DedupMergeEngine)
    assert isinstance(get_control_plane_merge_engine("mtk"), DedupMergeEngine)


def test_mtk_engine_build_merge_argv_matches_facade(tmp_path: Path):
    """MTK 引擎直接构造的 argv 与 dedup_scan 门面行为等价（命令不变）。"""
    org = [str(tmp_path / "a_org.xls"), str(tmp_path / "b_org.xls")]
    script = tmp_path / "start_log_scan.py"
    script.write_text("# stub\n", encoding="utf-8")
    tool = {"python": "python", "script": str(script)}
    side = ["-side", "shanghai"]

    with patch.object(
        StartLogScanMergeEngine, "supports_merge_files_list", return_value=True
    ):
        via_engine = get_control_plane_merge_engine("mtk").build_merge_argv(
            tool, org, side
        )
        via_facade_argv, via_facade_list = ds.build_merge_argv(
            tool, org, side, platform="mtk"
        )

    assert isinstance(via_engine, MergeArgv)
    assert via_engine.argv[2] == "-merge_files_list"
    assert via_facade_argv[2] == "-merge_files_list"
    # 两次调用各写一份 listfile；内容必须相同
    assert via_engine.listfile is not None and via_facade_list is not None
    assert via_engine.listfile.read_text(encoding="utf-8").splitlines() == org
    assert via_facade_list.read_text(encoding="utf-8").splitlines() == org
    assert via_engine.argv[:3] == via_facade_argv[:3]
    assert via_engine.argv[4:] == via_facade_argv[4:] == side
    via_engine.listfile.unlink(missing_ok=True)
    via_facade_list.unlink(missing_ok=True)


def test_mtk_engine_module_does_not_build_gt_cli():
    """MTK 引擎不得挂 GT CLI / UNISOC 包键（分工在独立 GT 模块）。"""
    import backend.services.dedup.start_log_scan_merge as mod

    from tools.dev.source_anchor import SourceGuard

    guard = SourceGuard.of_module(mod).anchored(
        '"-merge_files_list"',
        expect=1,
    )
    guard.assert_absent(
        '"-d"',
        why="D11：MTK 引擎不得构造 GT 的 -d argv（docstring 提及工具分工不在此列）",
    )
    guard.assert_absent(
        "STP_BACKEND_UNISOC",
        why="D11：MTK 引擎不得读 UNISOC 包引用键",
    )


def test_gt_engine_module_never_builds_merge_files_list_argv():
    """GT 模块的 argv 构造只有 ``-d`` 一处入口，不得构造 MTK 清单参数。"""
    import backend.services.dedup.scan_result_gt_merge as mod

    from tools.dev.source_anchor import SourceGuard

    SourceGuard.of_module(mod).anchored('"-d"', expect=1)


def test_gt_engine_build_merge_argv_stages_inputs(tmp_path: Path):
    """GT argv = ``scan_result.py -d <staging>``；输入拷贝暂存，原件不动。"""
    org_a = tmp_path / "host-a_org.xls"
    org_a.write_bytes(b"aaa")
    org_b = tmp_path / "host-b_org.xls"
    org_b.write_bytes(b"bbb")
    tool = {"python": "/opt/py", "script": "/tools/scan_result.py"}

    engine = get_control_plane_merge_engine("unisoc")
    result = engine.build_merge_argv(tool, [str(org_a), str(org_b)], ["-side", "factory"])

    assert result.argv == ["/opt/py", "/tools/scan_result.py", "-d", str(result.staging_dir)]
    assert "-merge_files_list" not in result.argv
    assert "-side" not in result.argv
    assert result.listfile is None
    staging = result.staging_dir
    assert staging is not None
    assert (staging / "host-a_org.xls").read_bytes() == b"aaa"
    assert (staging / "host-b_org.xls").read_bytes() == b"bbb"
    assert engine.supports_merge_files_list(tool) is False


def test_gt_engine_harvest_picks_fresh_output_over_stale_inputs(tmp_path: Path):
    """收割排除未触碰的输入拷贝，取本轮新产出的 xls。"""
    import os
    import time

    staging = tmp_path / "staging"
    staging.mkdir()
    stale = staging / "host-a_org.xls"
    stale.write_bytes(b"old")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    fresh = staging / "merged_org.xls"
    fresh.write_bytes(b"new")

    engine = ScanResultGtMergeEngine()
    since = time.time() - 60
    assert engine.harvest_output(staging, [str(stale)], since=since) == fresh


def test_gt_engine_harvest_raises_without_output(tmp_path: Path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "host-a_org.xls").write_bytes(b"only input")
    import time

    with pytest.raises(RuntimeError, match="produced no merge xls"):
        ScanResultGtMergeEngine().harvest_output(
            staging, [str(staging / "host-a_org.xls")], since=time.time() + 60,
        )


def test_facade_unisoc_skips_mtk_capability_gate(tmp_path: Path):
    """门面 platform="unisoc" 不得走 MTK 能力门禁，直接产出 ``-d`` argv。"""
    org = tmp_path / "a_org.xls"
    org.write_bytes(b"x")
    tool = {"python": "/opt/py", "script": "/tools/scan_result.py"}

    with patch.object(
        ds, "scan_tool_supports_merge_files_list",
        side_effect=AssertionError("MTK gate must not run for unisoc"),
    ):
        argv, listfile = ds.build_merge_argv(
            tool, [str(org)], ["-side", "shanghai"], platform="unisoc",
        )

    assert argv[:3] == ["/opt/py", "/tools/scan_result.py", "-d"]
    assert "-merge_files_list" not in argv
    assert listfile is None


def test_build_merge_argv_mtk_unchanged(tmp_path: Path):
    org = [str(tmp_path / "a_org.xls")]
    script = tmp_path / "start_log_scan.py"
    script.write_text("# stub\n", encoding="utf-8")
    tool = {"python": "/opt/py", "script": str(script)}

    with patch.object(
        StartLogScanMergeEngine, "supports_merge_files_list", return_value=True
    ):
        argv_mtk, lf_mtk = ds.build_merge_argv(
            tool, org, ["-side", "factory"], platform="mtk"
        )
        argv_none, lf_none = ds.build_merge_argv(
            tool, org, ["-side", "factory"],
        )

    for argv in (argv_mtk, argv_none):
        assert argv[0] == "/opt/py"
        assert argv[1] == str(script)
        assert argv[2] == "-merge_files_list"
    lf_mtk.unlink(missing_ok=True)
    lf_none.unlink(missing_ok=True)


# ── resolve_unisoc_merge_tool：只认已发布且校验通过的包 ──────────────────


def _gt_site(tmp_path: Path, **add_kw) -> Site:
    site = Site(tmp_path)
    site.add(
        "Scan-Result-GT", "2026.11.20",
        {"scan_result.py": "# fake gt\n"},
        script="scan_result.py", kind="tool", **add_kw,
    )
    return site


def _gt_env(site: Site, tmp_path: Path, ref: str = "Scan-Result-GT/2026.11.20") -> dict:
    env = dict(site.env())
    env["STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF"] = ref
    env["STP_TOOLS_CACHE_ROOT"] = str(tmp_path / "tools_cache")
    return env


def test_resolve_unisoc_merge_tool_verified_package(tmp_path: Path):
    site = _gt_site(tmp_path)
    tool = resolve_unisoc_merge_tool(_gt_env(site, tmp_path))

    assert tool is not None
    assert tool["name"] == "Scan-Result-GT"
    assert tool["version"] == "2026.11.20"
    assert tool["python"] == sys.executable  # manifest python=null → 宿主解释器
    script = Path(tool["script"])
    assert script.name == "scan_result.py"
    assert script.is_file()
    assert "tools_cache" in script.parts
    # 校验标记落盘且内容为登记 sha；二次解析走缓存不重解压
    marker = script.parent / ".stp-verified"
    assert marker.is_file()
    assert resolve_unisoc_merge_tool(_gt_env(site, tmp_path)) == tool


def test_resolve_unisoc_merge_tool_unset_ref(tmp_path: Path):
    site = _gt_site(tmp_path)
    env = _gt_env(site, tmp_path)
    del env["STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF"]
    assert resolve_unisoc_merge_tool(env) is None


def test_resolve_unisoc_merge_tool_rejects_wrong_family(tmp_path: Path):
    site = _gt_site(tmp_path)
    env = _gt_env(site, tmp_path, ref="Monkey-Log-Scan-GT-SPRD/2026.11.20")
    assert resolve_unisoc_merge_tool(env) is None


def test_resolve_unisoc_merge_tool_rejects_unregistered_version(tmp_path: Path):
    site = _gt_site(tmp_path)
    env = _gt_env(site, tmp_path, ref="Scan-Result-GT/2099.01.01")
    assert resolve_unisoc_merge_tool(env) is None


def test_resolve_unisoc_merge_tool_rejects_sha_mismatch(tmp_path: Path):
    site = _gt_site(tmp_path, sha_override="0" * 64)
    assert resolve_unisoc_merge_tool(_gt_env(site, tmp_path)) is None


def test_resolve_unisoc_merge_tool_rejects_retired(tmp_path: Path):
    site = _gt_site(tmp_path, retired=True)
    assert resolve_unisoc_merge_tool(_gt_env(site, tmp_path)) is None


def test_resolve_unisoc_merge_tool_rejects_missing_tarball(tmp_path: Path):
    site = _gt_site(tmp_path, publish=False)
    assert resolve_unisoc_merge_tool(_gt_env(site, tmp_path)) is None
