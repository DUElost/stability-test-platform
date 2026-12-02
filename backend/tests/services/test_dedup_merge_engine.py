"""ADR-0032 v1.3 D11 / ADR-0062 v2.2 D6A：控制面 merge 按平台分引擎。

验收：MTK 与未指定平台仍是 ``StartLogScanMergeEngine``（``-merge_files_list``
argv 与历史门面等价、命令不变）；UNISOC 是 ``ScanResultGtMergeEngine``
（``scan_result.py -merge_files_list <listfile> -o <output_dir>``，绝不传
``-d`` 或 MTK ``-side``）；UNISOC 工具只认 ``STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF``
指向的已发布且整包 sha 校验通过的 Scan-Result-GT 包，未登记/已退役/sha 不符一律拒收。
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


def test_gt_engine_module_builds_merge_files_list_and_never_d_or_side():
    """GT 模块的 argv 构造只走 ``-merge_files_list`` + ``-o``，不得传 ``-d`` 或 ``-side``。"""
    import backend.services.dedup.scan_result_gt_merge as mod

    from tools.dev.source_anchor import SourceGuard

    guard = SourceGuard.of_module(mod).anchored('"-merge_files_list"', expect=1)
    guard.anchored('"-o"', expect=1)
    guard.assert_absent(
        '"-d"',
        why="ADR-0032 v1.3 D11：控制面平铺 *_org.xls 不得再调用 scan_result.py -d",
    )
    guard.assert_absent(
        '"-side"',
        why="Scan-Result-GT 不接受 MTK -side 参数",
    )


def test_gt_engine_build_merge_argv_writes_listfile_and_output_dir(tmp_path: Path):
    """GT argv = ``scan_result.py -merge_files_list <listfile> -o <output_dir>``。"""
    import shutil

    org_a = tmp_path / "host-a_org.xls"
    org_a.write_bytes(b"aaa")
    org_b = tmp_path / "中文目录" / "host-b_org.xls"
    org_b.parent.mkdir(parents=True)
    org_b.write_bytes(b"bbb")
    tool = {"python": "/opt/py", "script": "/tools/scan_result.py"}

    engine = get_control_plane_merge_engine("unisoc")
    result = engine.build_merge_argv(
        tool, [str(org_a), str(org_b)], ["-side", "factory"]
    )
    try:
        assert result.listfile is not None
        assert result.staging_dir is not None
        assert result.argv == [
            "/opt/py",
            "/tools/scan_result.py",
            "-merge_files_list",
            str(result.listfile),
            "-o",
            str(result.staging_dir),
        ]
        assert "-d" not in result.argv
        assert "-side" not in result.argv
        assert result.listfile.read_text(encoding="utf-8").splitlines() == [
            str(org_a),
            str(org_b),
        ]
        # 不拷贝输入 *_org.xls 到输出目录
        assert list(result.staging_dir.iterdir()) == []
        assert engine.supports_merge_files_list(tool) is True
    finally:
        if result.listfile is not None:
            result.listfile.unlink(missing_ok=True)
        if result.staging_dir is not None:
            shutil.rmtree(result.staging_dir, ignore_errors=True)


def test_gt_engine_harvest_picks_result_merge_files_xls(tmp_path: Path):
    """收割要求 ``-o <output_dir>`` 内产出 ``Result_MergeFiles.xls``。"""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    target = output_dir / ScanResultGtMergeEngine.OUTPUT_FILENAME
    target.write_bytes(b"merged")

    engine = ScanResultGtMergeEngine()
    assert engine.harvest_output(output_dir) == target


def test_gt_engine_harvest_raises_without_output(tmp_path: Path):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "other.xls").write_bytes(b"not target")

    with pytest.raises(RuntimeError, match="produced no Result_MergeFiles.xls"):
        ScanResultGtMergeEngine().harvest_output(output_dir)


def test_facade_unisoc_skips_mtk_capability_gate(tmp_path: Path):
    """门面 platform="unisoc" 不走 MTK 能力门禁，直接产出 ``-merge_files_list`` argv。"""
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

    try:
        assert argv[:3] == ["/opt/py", "/tools/scan_result.py", "-merge_files_list"]
        assert "-o" in argv
        assert "-d" not in argv
        assert "-side" not in argv
        assert listfile is not None
        assert listfile.read_text(encoding="utf-8").splitlines() == [str(org)]
    finally:
        if listfile is not None:
            listfile.unlink(missing_ok=True)
        if "-o" in argv:
            import shutil

            shutil.rmtree(argv[argv.index("-o") + 1], ignore_errors=True)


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
        "Scan-Result-GT", "2026.12.01",
        {"scan_result.py": "# fake gt\n"},
        script="scan_result.py", kind="tool", **add_kw,
    )
    return site


def _gt_env(site: Site, tmp_path: Path, ref: str = "Scan-Result-GT/2026.12.01") -> dict:
    env = dict(site.env())
    env["STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF"] = ref
    env["STP_TOOLS_CACHE_ROOT"] = str(tmp_path / "tools_cache")
    return env


def test_resolve_unisoc_merge_tool_verified_package(tmp_path: Path):
    site = _gt_site(tmp_path)
    tool = resolve_unisoc_merge_tool(_gt_env(site, tmp_path))

    assert tool is not None
    assert tool["name"] == "Scan-Result-GT"
    assert tool["version"] == "2026.12.01"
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
