"""tools/dev/doc_search.py 逻辑分层与检索引擎单元测试。"""
from __future__ import annotations

import json
from pathlib import Path

from tools.dev import doc_search as ds


def _build_fixture_repo(tmp_path: Path) -> Path:
    (tmp_path / "AGENTS.md").write_text("# AGENTS\n\n全局约束。\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").symlink_to("AGENTS.md")
    (tmp_path / ".claude" / "skills" / "demo").mkdir(parents=True)
    (tmp_path / ".claude" / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: 示例排障流程\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "adr").mkdir(parents=True)
    (tmp_path / "docs" / "adr" / "ADR-0061-device-return.md").write_text(
        "# ADR-0061: 设备归还契约\n- 状态：Accepted（v1.2）\n- 日期：2026-10-14\n\n"
        "## 决策\n\n所有结束路径必须回读设备状态。\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "adr" / "ADR-0053-old-dedup.md").write_text(
        "# ADR-0053: 旧去重方案\n- 状态：Superseded（2026-11-02 由 ADR-0062 取代）\n- 日期：2026-09-25\n\n"
        "## 决策\n\n内容寻址去重。\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "notes" / "bug-fix").mkdir(parents=True)
    (tmp_path / "docs" / "notes" / "bug-fix" / "2026-11-20-lock-order-3999.md").write_text(
        "# 修复设备归还锁序死锁\n\nStatus: implemented（2026-11-20 已合入）\nClass: bug-fix\n\n"
        "检索词：锁序、I5、死锁\n\n## Decision\n\n修正 `backend/services/device_return.py` 锁序（#3999）。\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "notes" / "bug-fix" / "2026-08-20-legacy-note.md").write_text(
        "# 早期无状态头笔记\n\n## Decision\n\n早期修复记录。\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "notes" / "process").mkdir(parents=True)
    (tmp_path / "docs" / "notes" / "process" / "2026-10-01-rejected-idea.md").write_text(
        "# 被否决方案\n\nStatus: rejected\nClass: process\n\n## Decision\n\n不再使用。\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "operations").mkdir(parents=True)
    (tmp_path / "docs" / "operations" / "production-diagnostics.md").write_text(
        "# 生产只读诊断\n\n只读诊断步骤。\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "operations" / "incident-2026-11-28-deadlock.md").write_text(
        "# 2026-11-28 开机死锁复盘\n\n现场排查与锁序无关。\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "reviews").mkdir(parents=True)
    (tmp_path / "docs" / "reviews" / "AUDIT_2026-09-11.md").write_text(
        "# 平台审计快照\n\n基线 `deadbeef1`：设备归还历史快照。\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "archive").mkdir(parents=True)
    (tmp_path / "docs" / "archive" / "ancient.md").write_text(
        "# 历史归档\n\n设备归还早期草稿。\n",
        encoding="utf-8",
    )
    return tmp_path


def test_discover_skips_symlinks_and_classifies_tiers(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    index = ds.load_index(root=repo, use_cache=False)
    by_path = {rec.path: rec for rec, _ in index}

    assert "CLAUDE.md" not in by_path
    assert by_path["AGENTS.md"].tier == "L1"
    assert by_path[".claude/skills/demo/SKILL.md"].tier == "L1"
    assert by_path["docs/adr/ADR-0061-device-return.md"].tier == "L1"
    assert by_path["docs/adr/ADR-0061-device-return.md"].version == "v1.2"
    assert by_path["docs/adr/ADR-0053-old-dedup.md"].tier == "L4"
    assert by_path["docs/adr/ADR-0053-old-dedup.md"].superseded_by == "ADR-0062"
    assert by_path["docs/operations/production-diagnostics.md"].tier == "L1"
    assert by_path["docs/operations/incident-2026-11-28-deadlock.md"].tier == "L2"
    assert by_path["docs/notes/bug-fix/2026-11-20-lock-order-3999.md"].tier == "L2"
    assert by_path["docs/notes/bug-fix/2026-11-20-lock-order-3999.md"].status == "implemented"
    assert by_path["docs/notes/bug-fix/2026-08-20-legacy-note.md"].status == "legacy"
    assert by_path["docs/notes/process/2026-10-01-rejected-idea.md"].tier == "L4"
    assert by_path["docs/reviews/AUDIT_2026-09-11.md"].tier == "L3"
    assert by_path["docs/reviews/AUDIT_2026-09-11.md"].baseline_sha == "deadbeef1"
    assert by_path["docs/archive/ancient.md"].tier == "L4"


def test_mode_routing_and_filters(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    index = ds.load_index(root=repo, use_cache=False)

    cur = ds.search_docs(index, "设备归还", mode="current")
    assert [h.record.path for h in cur] == ["docs/adr/ADR-0061-device-return.md"]

    trace = ds.search_docs(index, "锁序", mode="trace")
    assert len(trace) == 2
    assert all(h.record.tier == "L2" for h in trace)
    assert trace[0].record.path.endswith("2026-11-20-lock-order-3999.md")

    by_issue = ds.search_docs(index, mode="trace", issue="#3999")
    assert [h.record.path for h in by_issue] == [
        "docs/notes/bug-fix/2026-11-20-lock-order-3999.md"
    ]

    by_file = ds.search_docs(index, mode="all", file_filter="backend/services/device_return.py")
    assert [h.record.path for h in by_file] == [
        "docs/notes/bug-fix/2026-11-20-lock-order-3999.md"
    ]

    all_default = ds.search_docs(index, "设备归还", mode="all")
    assert [h.record.tier for h in all_default] == ["L1", "L2", "L3"]

    all_with_arch = ds.search_docs(index, "设备归还", mode="all", include_archived=True)
    assert [h.record.tier for h in all_with_arch] == ["L1", "L2", "L3", "L4"]


def test_incremental_cache_tracks_update_and_delete(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    idx1 = ds.load_index(root=repo, use_cache=True)
    assert len(ds.search_docs(idx1, "新关键词哨兵", mode="current")) == 0

    target = repo / "docs" / "operations" / "production-diagnostics.md"
    target.write_text("# 生产只读诊断\n\n新增 新关键词哨兵 说明。\n", encoding="utf-8")
    idx2 = ds.load_index(root=repo, use_cache=True)
    hits2 = ds.search_docs(idx2, "新关键词哨兵", mode="current")
    assert [h.record.path for h in hits2] == ["docs/operations/production-diagnostics.md"]

    target.unlink()
    idx3 = ds.load_index(root=repo, use_cache=True)
    assert ds.search_docs(idx3, "新关键词哨兵", mode="current") == []


def test_format_and_audit_output(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    index = ds.load_index(root=repo, use_cache=False)

    hits = ds.search_docs(index, "内容寻址", mode="all", include_archived=True)
    rendered = ds.format_hits(hits, mode="all", query="内容寻址")
    assert "⚠ 已取代 → ADR-0062" in rendered

    report = ds.build_audit_report(index, root=repo)
    assert "L1(现行权威)=" in report
    assert "L4(归档/已取代)=" in report

    # 验证 JSON 序列化无异常
    payload = [{"path": h.record.path, "tier": h.record.tier} for h in hits]
    assert json.loads(json.dumps(payload, ensure_ascii=False))[0]["tier"] == "L4"


def test_all_mode_balances_tiers_under_tight_limit(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    # 追加多篇 L1 文档，验证 tight limit 下 L2/L3/L4 不会被 L1 完全挤出
    for i in range(4):
        (repo / "docs" / "adr" / f"ADR-009{i}-extra.md").write_text(
            f"# ADR-009{i}: 设备归还补充 {i}\n- 状态：Accepted（v1.0）\n\n## 2. 决策\n\n补充规则 {i}。\n",
            encoding="utf-8",
        )
    index = ds.load_index(root=repo, use_cache=False)
    hits = ds.search_docs(index, "设备归还", mode="all", include_archived=True, limit=5)
    tiers = [h.record.tier for h in hits]
    assert "L1" in tiers and "L2" in tiers and "L3" in tiers and "L4" in tiers
    # 带编号的「## 2. 决策」也能正确提取摘要
    extra_rec = next(r for r, _ in index if r.path.endswith("ADR-0090-extra.md"))
    assert "补充规则 0" in extra_rec.summary
