"""tools/dev/doc_search.py 逻辑分层与检索引擎单元测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat

import pytest

from tools.dev import doc_search as ds


def _build_fixture_repo(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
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


def test_private_cache_dir_and_file_permissions(tmp_path: Path, monkeypatch) -> None:
    """缓存落于用户独占目录（0700），文件严格 0600，不受 umask 022 影响。"""
    repo = _build_fixture_repo(tmp_path / "repo")
    cache_home = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))

    old_umask = os.umask(0o022)
    try:
        ds.load_index(root=repo, use_cache=True)
    finally:
        os.umask(old_umask)

    db_path = ds._cache_db_path(repo)
    assert db_path is not None and db_path.is_file()
    assert db_path.parent == cache_home / "stp-doc-search"
    dir_mode = stat.S_IMODE(db_path.parent.stat().st_mode)
    file_mode = stat.S_IMODE(db_path.stat().st_mode)
    assert dir_mode == 0o700, oct(dir_mode)
    assert file_mode == 0o600, oct(file_mode)


def test_design_draft_excluded_from_current_and_marked_in_card(tmp_path: Path) -> None:
    """docs/design/ 明示「设计草案」的文档不归 L1 current，卡片必须标出 draft。"""
    repo = _build_fixture_repo(tmp_path)
    (repo / "docs" / "design").mkdir(parents=True)
    (repo / "docs" / "design" / "2026-08-mtbf-p0-runner-design.md").write_text(
        "# MTBF 专项 P0 设计\n- 日期：2026-08-19\n- 状态：**设计草案**（供 P0 实施 PR 引用）\n\n"
        "MTBF P0 设计内容。\n",
        encoding="utf-8",
    )
    (repo / "docs" / "design" / "2026-device-log-chain-contract.md").write_text(
        "# 设备日志链路契约\n- **状态**：Living Draft（#2546）\n\n设备日志全链地图。\n",
        encoding="utf-8",
    )
    index = ds.load_index(root=repo, use_cache=False)
    by_path = {r.path: r for r, _ in index}

    draft_rec = by_path["docs/design/2026-08-mtbf-p0-runner-design.md"]
    assert draft_rec.status == "draft"
    assert draft_rec.tier == "L3"
    assert ds.search_docs(index, "MTBF P0", mode="current") == []

    all_hits = ds.search_docs(index, "MTBF P0", mode="all")
    assert len(all_hits) == 1
    rendered = ds.format_hits(all_hits, mode="all", query="MTBF P0")
    assert "draft" in rendered
    assert "L1 现行权威" not in rendered

    living_draft = by_path["docs/design/2026-device-log-chain-contract.md"]
    assert living_draft.status == "living-draft"
    assert living_draft.tier == "L1"


def test_superseded_by_markdown_link_and_issue_url_extraction() -> None:
    """支持 `Superseded by [ADR-xxxx](...)` 英文链接与 `/issues/<N>#issuecomment-...` URL 反查。"""
    adr_en = ds.parse_document(
        "docs/adr/ADR-0053-center-storage-event-dedup.md",
        "# ADR-0053：去重\n- 状态：**Superseded** by [ADR-0062](./ADR-0062.md)（2026-11-02）\n",
    )
    assert adr_en.tier == "L4"
    assert adr_en.superseded_by == "ADR-0062"

    adr_plain = ds.parse_document(
        "docs/adr/ADR-0002-single-process.md",
        "# ADR-0002：单进程\n- 状态：Superseded by [ADR-0018](./ADR-0018.md)\n",
    )
    assert adr_plain.tier == "L4"
    assert adr_plain.superseded_by == "ADR-0018"

    note_url = ds.parse_document(
        "docs/notes/bug-fix/2026-11-07-b8-shadow-settled-capability-guard.md",
        "# B8 影子守卫\n\nStatus: implemented\nClass: bug-fix\n\n## Decision\n\n"
        "见 [分诊](https://github.com/DUElost/stability-test-platform/issues/3800#issuecomment-6736794195)。\n",
    )
    assert "3800" in note_url.issues
    hits = ds.search_docs([(note_url, "body")], mode="trace", issue="3800")
    assert len(hits) == 1 and hits[0].record.path == note_url.path

    # 文件名后缀 -<issue>.md 反查（排除年份段 2020-2039）
    note_suffix = ds.parse_document(
        "docs/notes/bug-fix/2026-09-15-drop-released-leases-2089.md",
        "# 释放租约清理\n\nStatus: implemented\nClass: bug-fix\n\n## Decision\n\n无正文中井号。\n",
    )
    assert "2089" in note_suffix.issues
    note_year = ds.parse_document(
        "docs/notes/bug-fix/2026-09-15-review-2026.md",
        "# 年度复盘\n\nStatus: implemented\nClass: bug-fix\n",
    )
    assert "2026" not in note_year.issues


def test_false_l1_guards_and_living_status_priority() -> None:
    """历史记录/已由…取代与已过期运维手册降 L4；Living 括号内含 Accepted 不被覆盖。"""
    sup_design = ds.parse_document(
        "docs/design/2026-08-project-registry-p25-mapping-workbench.md",
        "# ADR-0029 P2.5\n\n- 状态：**历史记录**（v2.4；已由 ADR-0029 v2.5 取代）\n",
    )
    assert sup_design.tier == "L4"
    assert sup_design.status == "superseded"
    assert sup_design.superseded_by == "ADR-0029"

    expired_op = ds.parse_document(
        "docs/operations/2026-08-29-post-review-deploy-runbook.md",
        "# 2026-08-29 部署手册\n\n> **已过期（2026-10-12）**：本文记录旧形态。\n"
        "> 执行者不得按本文部署，必须改按 `control-plane-deploy` skill。\n",
    )
    assert expired_op.tier == "L4"
    assert expired_op.status == "expired"
    assert "control-plane-deploy" in expired_op.superseded_by

    living_design = ds.parse_document(
        "docs/design/2026-storage-roles-and-aliases.md",
        "# 存储与部署角色\n\n- **状态**：Living（2026-11-22：同步 ADR-0064 Accepted v1.0）\n",
    )
    assert living_design.tier == "L1"
    assert living_design.status == "Living"


def test_corrupted_cache_falls_back_gracefully(tmp_path: Path, monkeypatch) -> None:
    """缓存表 meta_json 损坏时，load_index 透明降级为纯内存扫描且不崩溃。"""
    repo = _build_fixture_repo(tmp_path / "repo")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    ds.load_index(root=repo, use_cache=True)

    db_path = ds._cache_db_path(repo)
    assert db_path is not None and db_path.is_file()
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE docs SET meta_json = '{corrupted'")
    conn.commit()
    conn.close()

    recovered = ds.load_index(root=repo, use_cache=True)
    assert len(recovered) >= 5
    assert any(r.path == "docs/adr/ADR-0061-device-return.md" for r, _ in recovered)


def test_non_positive_limit_and_audit_suspect_l1(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    (repo / "docs" / "development").mkdir(parents=True)
    (repo / "docs" / "development" / "old-guide.md").write_text(
        "# 旧指南\n\n本文已由新方案取代，仅留存背景。\n\n## 正文\n",
        encoding="utf-8",
    )
    index = ds.load_index(root=repo, use_cache=False)
    assert ds.search_docs(index, "设备归还", mode="current", limit=0) == []
    assert ds.search_docs(index, "设备归还", mode="current", limit=-1) == []

    with pytest.raises(SystemExit) as exc_info:
        ds.main(["设备归还", "--limit", "-1"])
    assert exc_info.value.code == 2

    report = ds.build_audit_report(index, root=repo)
    assert "L1 导语疑似含过期/取代措辞" in report
    assert "docs/development/old-guide.md" in report
