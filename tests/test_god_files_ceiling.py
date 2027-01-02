"""#736：上帝文件行数封顶全仓棘轮门禁的语料与自证守卫。

门禁本体 `tools/dev/check_god_files_ceiling.py`：
1. 重点瘦身表 `CEILINGS` 覆盖历史核心文件且不得删条目；
2. 全仓扫描 `backend/`、`agent-go/`、`frontend/src/`、`tools/`、`scripts/`
   下的全部手写生产/工具源码：新建/普通文件硬顶 ≤1,000 行，`LEGACY_CEILINGS`
   存量超千行基线只降不升；
3. 超限、新建超千行、存量增长、过期条目、测试/生成文件豁免、瘦身提示均双向可判。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    "check_god_files_ceiling",
    REPO_ROOT / "tools" / "dev" / "check_god_files_ceiling.py",
)
_mod = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
sys.modules["check_god_files_ceiling"] = _mod
_spec.loader.exec_module(_mod)

#: 棘轮必须覆盖的三条基线（#736 点名；删条目 = 撤销门禁）。
_GOD_FILES = (
    "backend/api/routes/plan_runs.py",
    "backend/api/routes/agent_api.py",
    "backend/agent/main.py",
)


def test_repo_files_are_under_their_ceilings():
    """当前树重点封顶表与全仓棘轮均必须在封顶值之内。"""
    offenders = _mod.check_ceilings()
    assert offenders == [], (
        "以下重点文件超过行数封顶（#736）："
        + "; ".join(f"{rel} {actual}>{limit}" for rel, actual, limit in offenders)
    )
    repo_offenders, _, scanned_count = _mod.check_repo_ratchet()
    assert scanned_count > 100, f"全仓扫描文件数异常偏低：{scanned_count}"
    assert repo_offenders == [], (
        "以下文件违反全仓行数棘轮："
        + "; ".join(f"{rel} {actual}>{limit}" for rel, actual, limit in repo_offenders)
    )


def test_ceiling_table_covers_the_named_god_files():
    """三条基线不得从封顶表里消失——删条目等于把棘轮拆掉。"""
    missing = [rel for rel in _GOD_FILES if rel not in _mod.CEILINGS]
    assert missing == [], f"封顶表缺少条目（不可靠删条目变绿）：{missing}"


def test_ceiling_entries_point_to_existing_files():
    """重点封顶表与存量基线表条目均必须指向真实文件，且互不重叠。"""
    missing = [rel for rel in _mod.CEILINGS if not (REPO_ROOT / rel).exists()]
    assert missing == [], f"CEILINGS 条目过期（文件不存在）：{missing}"
    missing_legacy = [
        rel for rel in _mod.LEGACY_CEILINGS if not (REPO_ROOT / rel).exists()
    ]
    assert missing_legacy == [], f"LEGACY_CEILINGS 条目过期（文件不存在）：{missing_legacy}"
    overlap = set(_mod.CEILINGS) & set(_mod.LEGACY_CEILINGS)
    assert not overlap, f"CEILINGS 与 LEGACY_CEILINGS 不得重复登记：{sorted(overlap)}"


def test_over_ceiling_file_is_reported(tmp_path):
    """红态：超限文件被报出（含实际行数与封顶值）；未超限的不报。"""
    (tmp_path / "big.py").write_text("x\n" * 30, encoding="utf-8")
    (tmp_path / "small.py").write_text("x\n" * 10, encoding="utf-8")

    offenders = _mod.check_ceilings({"big.py": 20, "small.py": 10}, tmp_path)

    assert [rel for rel, _, _ in offenders] == ["big.py"]
    assert offenders[0][1] == 30 and offenders[0][2] == 20


def test_missing_file_is_reported_as_stale_entry(tmp_path):
    """红态：条目指向不存在的文件（拆分/改名后忘记维护）。"""
    offenders = _mod.check_ceilings({"gone.py": 100}, tmp_path)
    assert [rel for rel, _, _ in offenders] == ["gone.py"]


def test_repo_ratchet_blocks_new_over_limit_file_and_exempts_tests_and_generated(
    tmp_path,
):
    """全仓棘轮：新建超限源码拦截；测试与生成文件豁免；存量增长拦截；瘦身至阈值内放行。"""
    (tmp_path / "backend" / "services").mkdir(parents=True)
    (tmp_path / "backend" / "tests").mkdir(parents=True)
    (tmp_path / "agent-go" / "internal").mkdir(parents=True)

    (tmp_path / "backend" / "services" / "ok.py").write_text("a\n" * 20, encoding="utf-8")
    (tmp_path / "backend" / "services" / "new_big.py").write_text("a\n" * 21, encoding="utf-8")
    (tmp_path / "backend" / "services" / "legacy.py").write_text("a\n" * 31, encoding="utf-8")
    (tmp_path / "backend" / "tests" / "test_big.py").write_text("a\n" * 200, encoding="utf-8")
    (tmp_path / "agent-go" / "internal" / "foo_test.go").write_text("a\n" * 200, encoding="utf-8")
    (tmp_path / "agent-go" / "internal" / "v2.pb.go").write_text("a\n" * 200, encoding="utf-8")

    offenders, slimmed, scanned = _mod.check_repo_ratchet(
        root=tmp_path,
        ceilings={},
        legacy_ceilings={"backend/services/legacy.py": 30, "backend/services/gone.py": 30},
        default_max_lines=20,
        scan_dirs=("backend", "agent-go"),
    )
    assert scanned == 3  # ok.py, new_big.py, legacy.py（测试与 pb.go 豁免）
    assert slimmed == []
    assert [rel for rel, _, _ in offenders] == [
        "backend/services/gone.py",
        "backend/services/legacy.py",
        "backend/services/new_big.py",
    ]

    # 瘦身至 ≤20 行后不再报红，且给出可移出提示
    (tmp_path / "backend" / "services" / "legacy.py").write_text("a\n" * 19, encoding="utf-8")
    (tmp_path / "backend" / "services" / "new_big.py").unlink()
    offenders2, slimmed2, _ = _mod.check_repo_ratchet(
        root=tmp_path,
        ceilings={},
        legacy_ceilings={"backend/services/legacy.py": 30},
        default_max_lines=20,
        scan_dirs=("backend", "agent-go"),
    )
    assert offenders2 == []
    assert [rel for rel, _, _ in slimmed2] == ["backend/services/legacy.py"]


def test_line_count_matches_wc_l(tmp_path):
    """行数口径与 `wc -l` 一致：末尾换行不算额外一行。"""
    path = tmp_path / "exact.py"
    path.write_text("a\nb\nc\n", encoding="utf-8")
    assert _mod.count_lines(path) == 3


def test_tool_self_test_passes():
    """门禁自带的离线红绿自证必须通过（CI 与本 gate 同 step 运行它）。"""
    assert _mod.main(["--self-test"]) == 0
    assert _mod.main([]) == 0
