#!/usr/bin/env python3
"""批次状态只读四态看板（ADR-0058 只读观测工具）。

只回答一个问题：**当前各开放批次（或指定批次）每个单元处于什么状态，哪里需要人介入。**

设计约束（严守 ADR-0058 D6 / D13，零治理债务）：
- **严格只读、零副作用**：不写本地 Registry、不修改任何 issue/PR 状态、不新增字段/标签/门禁。
  GitHub 是事实来源，本工具只是只读聚合解释器；
- **单一权威复用**：
  - 独立复核结论、高危/声明自证触发与 `web-flow` 合并提交跳过，直接复用
    `scripts/ci/pr_review_gate.py` 的权威解析函数（零双轨正则漂移）；
  - Required CI 判定复用 `tools/dev/queue_head_telemetry.py` 的满足态口径
    （`SUCCESS` / `NEUTRAL` / `SKIPPED`）；
- **单次 GraphQL 取证**：每个批次仅发 1 次 GraphQL 请求取回全部交叉引用 PR、文件、
  提交、强推、评论与 `statusCheckRollup`（仅最新 commit 展开），避免 N+1 限流。

用法：
    python tools/dev/batch_status.py --issue 4683               # 查看单个批次
    python tools/dev/batch_status.py --issue 4683 --issue 4682  # 查看多个指定批次
    python tools/dev/batch_status.py --all                      # 扫描全部 OPEN 批次载体
    python tools/dev/batch_status.py --all --stale-days 7       # 自定义停滞告警阈值
    python tools/dev/batch_status.py --issue 4683 --json        # 机器可读 JSON
    python tools/dev/batch_status.py --self-test                # 离线红绿自证（零网络）
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.ci import pr_review_gate as gate  # noqa: E402
from tools.dev.queue_head_telemetry import FALLBACK_REQUIRED  # noqa: E402

# ── 正则常量 ──────────────────────────────────────────────────────────────────

# 批次载体 issue 标题（排除 `[批次 V2-S5] U4：...` 类子单元 issue）
_BATCH_CARRIER_TITLE_RE = re.compile(r"^\s*批次\s+([A-Za-z0-9][A-Za-z0-9_-]*)")
_SUB_UNIT_ISSUE_TITLE_RE = re.compile(r"^\s*\[批次\s+[^\]]+\]\s*([A-Za-z0-9][A-Za-z0-9_/-]*)")

# PR 标题提取单元标识（覆盖仓库真实命名形态：(#4624 U3)、(B21-U3/U4)、(V2-S5-U1a)、RB-U1 等）
_UNIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\(#\d+\s+([A-Za-z]{1,4}\d+[a-z]?(?:/[A-Za-z]?\d+[a-z]?)*)\)", re.IGNORECASE),
    re.compile(r"\((?:B\d+|V2-[A-Za-z0-9-]+)-([A-Za-z]?\d+[a-z]?(?:/[A-Za-z]?\d+[a-z]?)*)\)", re.IGNORECASE),
    re.compile(r"\b(RB-U\d+[a-z]?|T\d+-\d+[a-z]?)\b", re.IGNORECASE),
    re.compile(r"\b(U\d+[a-z]?(?:/U?\d+[a-z]?)*)\b"),
)

# 复核否决细判：区分「退回规划者」与「需修改」
_CONCLUSION_RETURN_RE = re.compile(r"^结论\s*[：:]\s*退回规划者(?:\s|$|[（(。；;，,])")

# PR 正文显式关联批次号
_EXPLICIT_REF_TEMPLATE = r"(?:Refs|Ref|Closes|Close|Fixes|Fix|Part\s+of)\s*:?\s*#{num}\b"

# 从批次正文表格提取已规划单元码（advisory，覆盖 U0/U1a/RB-U1/B21-U1/T1-3/G1 等）
_TABLE_UNIT_CELL_RE = re.compile(
    r"^\|\s*(?:\*\*|`)?((?:RB-U|B\d+-U|V2-[A-Za-z0-9-]+-U|T\d+-|U|G)\d+[a-z]?(?:/[A-Za-z]?\d+[a-z]?)*)(?:\*\*|`)?\s*\|"
)

# 满足态 / 失败态 CheckRun & StatusContext 归一化
_PASS_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_FAIL_CONCLUSIONS = frozenset(
    {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED", "STALE", "STARTUP_FAILURE", "ERROR"}
)
_PENDING_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED", "EXPECTED"})

# ── GraphQL 单次取证查询 ──────────────────────────────────────────────────────

_BATCH_ISSUE_QUERY = """
query($owner:String!, $repo:String!, $num:Int!) {
  repository(owner:$owner, name:$repo) {
    issue(number:$num) {
      number
      title
      state
      url
      createdAt
      updatedAt
      body
      labels(first: 20) { nodes { name } }
      comments(last: 50) {
        nodes {
          createdAt
          body
        }
      }
      timelineItems(last: 100, itemTypes: [CROSS_REFERENCED_EVENT]) {
        nodes {
          ... on CrossReferencedEvent {
            source {
              __typename
              ... on Issue {
                number
                title
                state
                url
              }
              ... on PullRequest {
                number
                title
                state
                isDraft
                url
                createdAt
                updatedAt
                mergedAt
                closedAt
                headRefOid
                body
                repository { nameWithOwner }
                autoMergeRequest { enabledAt }
                labels(first: 20) { nodes { name } }
                files(first: 100) { nodes { path } }
                commits(last: 20) {
                  nodes {
                    commit {
                      oid
                      committedDate
                      pushedDate
                      messageHeadline
                      parents { totalCount }
                      committer { email }
                      signature {
                        isValid
                        wasSignedByGitHub
                        signer { login }
                      }
                    }
                  }
                }
                latestCommit: commits(last: 1) {
                  nodes {
                    commit {
                      statusCheckRollup {
                        state
                        contexts(first: 100) {
                          nodes {
                            __typename
                            ... on CheckRun { name status conclusion }
                            ... on StatusContext { context state }
                          }
                        }
                      }
                    }
                  }
                }
                timelineItems(last: 10, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) {
                  nodes {
                    __typename
                    ... on HeadRefForcePushedEvent { createdAt }
                  }
                }
                comments(last: 50) {
                  nodes {
                    databaseId
                    createdAt
                    authorAssociation
                    author { __typename login }
                    body
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


# ── 纯函数：识别、提取、分类与告警 ────────────────────────────────────────────

def is_batch_carrier_issue(title: str) -> bool:
    """判断 issue 标题是否为批次载体单（排除 `[批次 X] Un：...` 子单元单）。"""
    return bool(_BATCH_CARRIER_TITLE_RE.match(title or ""))


def extract_batch_code(title: str) -> str | None:
    """从批次载体标题提取批次代号（如 B21、V2-S5、V2-Runtime-Bridge）。"""
    m = _BATCH_CARRIER_TITLE_RE.match(title or "")
    return m.group(1) if m else None


def _normalize_unit_code(raw: str) -> str:
    """规范化单元前缀大小写（u1 -> U1、rb-u1 -> RB-U1），保留尾部小写子单元后缀（如 U1a/U4b）。"""
    return re.sub(r"[A-Za-z]+(?=\d|-)", lambda m: m.group(0).upper(), raw)


def extract_unit_label(title: str, body: str = "") -> str:
    """从 PR 标题（兜底正文首段）提取单元号；无显式单元号返回 `-`。"""
    for text in (title or "", (body or "")[:400]):
        for pat in _UNIT_PATTERNS:
            m = pat.search(text)
            if m:
                return _normalize_unit_code(m.group(1))
    return "-"


def extract_planned_units(issue_body: str) -> list[str]:
    """从批次方案正文表格中提取已规划单元码（advisory，去重保序）。"""
    units: list[str] = []
    seen: set[str] = set()
    for line in (issue_body or "").splitlines():
        m = _TABLE_UNIT_CELL_RE.match(line.strip())
        if not m:
            continue
        code = m.group(1)
        if code not in seen:
            seen.add(code)
            units.append(code)
    return units


def extract_comment_mentioned_prs(issue_comments: list[dict[str, Any]]) -> set[int]:
    """提取批次 issue 评论中显式提及的 PR 号（用于识别待复核/复核通过登记的 PR）。"""
    mentioned: set[int] = set()
    pat = re.compile(r"(?:PR\s*#|/pull/)(\d+)\b", re.IGNORECASE)
    for c in issue_comments or []:
        body = c.get("body") or ""
        for m in pat.finditer(body):
            mentioned.add(int(m.group(1)))
    return mentioned


def classify_pr_relation(
    *,
    pr_number: int,
    pr_title: str,
    pr_body: str,
    batch_number: int,
    batch_code: str | None,
    comment_mentioned_prs: set[int],
) -> str:
    """区分交叉引用 PR 是本批次交付单元 (`unit`) 还是外部顺带提及 (`related`)。"""
    title = pr_title or ""
    body = pr_body or ""
    if re.search(rf"\(\s*#{batch_number}\b", title):
        return "unit"
    if batch_code and re.search(rf"(?<![A-Za-z0-9]){re.escape(batch_code)}(?![A-Za-z0-9])", title, re.IGNORECASE):
        return "unit"
    if re.search(_EXPLICIT_REF_TEMPLATE.format(num=batch_number), body, re.IGNORECASE):
        return "unit"
    if pr_number in comment_mentioned_prs:
        return "unit"
    return "related"


def _is_return_to_planner_comment(comment: dict[str, Any]) -> bool:
    """在 `pr_review_gate` 同款剥离规则下，细判否决评论是否为「结论：退回规划者」。"""
    body = comment.get("body") or ""
    for line in gate.strip_markdown_fences_and_quotes(body):
        stripped = gate._strip_inline_emphasis(line)
        if _CONCLUSION_RETURN_RE.match(stripped):
            return True
    return False


def evaluate_pr_ci(
    rollup: dict[str, Any] | None,
    required_names: list[str] | None = None,
) -> dict[str, Any]:
    """基于 `statusCheckRollup` 评估 required checks 状态（`GREEN|PENDING|FAILED|UNKNOWN`）。"""
    required = list(required_names or FALLBACK_REQUIRED)
    if not isinstance(rollup, dict):
        return {"status": "UNKNOWN", "failed": [], "pending": [], "missing": required}

    contexts = (rollup.get("contexts") or {}).get("nodes") or []
    by_name: dict[str, str] = {}
    for ctx in contexts:
        if not isinstance(ctx, dict):
            continue
        typename = ctx.get("__typename")
        if typename == "CheckRun":
            name = ctx.get("name")
            if not name:
                continue
            status = (ctx.get("status") or "").upper()
            conclusion = (ctx.get("conclusion") or "").upper()
            if status and status != "COMPLETED":
                by_name[name] = "PENDING"
            elif conclusion in _PASS_CONCLUSIONS:
                by_name[name] = "GREEN"
            elif conclusion in _FAIL_CONCLUSIONS:
                by_name[name] = "FAILED"
            else:
                by_name[name] = "PENDING"
        elif typename == "StatusContext":
            name = ctx.get("context")
            if not name:
                continue
            state = (ctx.get("state") or "").upper()
            if state == "SUCCESS":
                by_name[name] = "GREEN"
            elif state in _FAIL_CONCLUSIONS:
                by_name[name] = "FAILED"
            elif state in _PENDING_STATUSES:
                by_name[name] = "PENDING"
            else:
                by_name[name] = "PENDING"

    failed = [n for n in required if by_name.get(n) == "FAILED"]
    pending = [n for n in required if by_name.get(n) == "PENDING"]
    missing = [n for n in required if n not in by_name]

    if failed:
        status = "FAILED"
    elif pending:
        status = "PENDING"
    elif not missing:
        status = "GREEN"
    else:
        overall = (rollup.get("state") or "").upper()
        if overall == "SUCCESS":
            status = "GREEN"
        elif overall in ("FAILURE", "ERROR"):
            status = "FAILED"
        elif overall == "PENDING":
            status = "PENDING"
        else:
            status = "UNKNOWN"
    return {"status": status, "failed": failed, "pending": pending, "missing": missing}


def _trailing_web_flow_merge_oids(commits: list[dict[str, Any]]) -> list[str]:
    """收集 commits 末尾连续的 GitHub 服务端自动 update-branch 合并提交 OID。"""
    oids: list[str] = []
    for commit in reversed(commits):
        if not gate.is_github_update_branch_commit(commit):
            break
        oid = commit.get("oid")
        if isinstance(oid, str) and oid:
            oids.append(oid)
    return oids


def evaluate_pr_review_status(pr: dict[str, Any]) -> dict[str, Any]:
    """复用 `scripts/ci/pr_review_gate.py` 权威函数评估 PR 的复核状态与门禁触发。"""
    number = int(pr["number"])
    pr_state = (pr.get("state") or "OPEN").upper()
    body = pr.get("body") or ""
    labels = gate.extract_label_names((pr.get("labels") or {}).get("nodes") or [])
    file_paths = [
        n["path"]
        for n in ((pr.get("files") or {}).get("nodes") or [])
        if isinstance(n, dict) and isinstance(n.get("path"), str)
    ]

    axis1 = gate.match_high_risk_paths(file_paths)
    axis2 = gate.evaluate_axis2_triggers(body, labels)
    triggers = axis1 + axis2
    gate_required = bool(triggers)

    comments = [
        c for c in ((pr.get("comments") or {}).get("nodes") or []) if isinstance(c, dict)
    ]
    commits = [
        node["commit"]
        for node in ((pr.get("commits") or {}).get("nodes") or [])
        if isinstance(node, dict) and isinstance(node.get("commit"), dict)
    ]
    force_push_times = [
        ev["createdAt"]
        for ev in ((pr.get("timelineItems") or {}).get("nodes") or [])
        if isinstance(ev, dict) and isinstance(ev.get("createdAt"), str)
    ]

    # 统计独立复核评论（沿用 pr_review_gate 同一身份与格式判据）
    review_events: list[tuple[datetime, int, str, bool, str | None]] = []
    for c in comments:
        verdict, bound_sha = gate.classify_review_comment(c)
        if verdict not in ("pass", "reject"):
            continue
        dt = gate.parse_iso8601(c.get("createdAt"))
        if dt is None:
            continue
        db_id = c.get("databaseId") if isinstance(c.get("databaseId"), int) else 0
        is_ret = verdict == "reject" and _is_return_to_planner_comment(c)
        review_events.append((dt, db_id, verdict, is_ret, bound_sha))
    review_events.sort(key=lambda x: (x[0], x[1]))

    if gate.REVIEW_VERIFIED_LABEL in labels:
        return {
            "review_state": "PASSED_LABEL",
            "reason": "label-review-verified",
            "gate_required": gate_required,
            "triggers": triggers,
            "review_comment_count": len(review_events),
        }

    code_commit, trailing_updates = gate.find_latest_code_commit_and_trailing_updates(commits)
    evidence = gate.evaluate_review_evidence(
        number=number, triggers=triggers or ["batch-observation"],
        code_commit=code_commit, force_push_times=force_push_times, comments=comments,
        fallback_head_sha=pr.get("headRefOid") or "",
        trailing_update_shas=trailing_updates if pr_state != "MERGED" else (),
    )
    decision = evidence["decision"]
    reason = evidence["reason"]

    # 已 MERGED PR 的事后评论修正（不影响 OPEN PR，也不吞事后 review-rejected 翻红）：
    # 1. 合入时刻（createdAt <= mergedAt）已通过的 PR，不因合入后补发绑定 merge SHA 的评论而假过期（#4701 实网形态）；
    # 2. 合入后激活前补做复核若绑定末尾 GitHub 服务端 web-flow 自动合并提交 SHA（无新代码改动），同样视为有效通过。
    if pr_state == "MERGED" and decision != "allow" and reason in ("stale-review", "stale-review-sha"):
        merged_dt = gate.parse_iso8601(pr.get("mergedAt"))
        if merged_dt is not None:
            pre_merge_comments = [
                c
                for c in comments
                if (cdt := gate.parse_iso8601(c.get("createdAt"))) is not None
                and cdt <= merged_dt
            ]
            if len(pre_merge_comments) != len(comments):
                pre_ev = gate.evaluate_review_evidence(
                    number=number,
                    triggers=triggers or ["batch-observation"],
                    code_commit=code_commit,
                    force_push_times=force_push_times,
                    comments=pre_merge_comments,
                    fallback_head_sha=pr.get("headRefOid") or "",
                )
                if pre_ev["decision"] == "allow":
                    decision = "allow"
                    reason = "review-pass-before-merge"

        if decision != "allow" and reason == "stale-review-sha":
            trailing_merge_oids = _trailing_web_flow_merge_oids(commits)
            pass_shas = [ev[4] for ev in review_events if ev[2] == "pass" and ev[4]]
            if trailing_merge_oids and pass_shas:
                latest_bound = pass_shas[-1].lower()
                if any(oid.lower().startswith(latest_bound) for oid in trailing_merge_oids):
                    decision = "allow"
                    reason = "review-pass-merge-head-sha"

    if decision == "allow":
        review_state = "PASSED"
    elif reason == "review-rejected":
        latest_is_return = bool(review_events) and review_events[-1][3]
        review_state = "RETURN_TO_PLANNER" if latest_is_return else "CHANGES_REQUESTED"
    elif reason in ("stale-review", "stale-review-sha"):
        review_state = "STALE"
    elif reason == "missing-review":
        if review_events and review_events[-1][2] == "reject":
            review_state = (
                "RETURN_TO_PLANNER" if review_events[-1][3] else "CHANGES_REQUESTED"
            )
        else:
            review_state = "NONE"
    else:
        review_state = "UNKNOWN"

    return {
        "review_state": review_state,
        "reason": reason,
        "gate_required": gate_required,
        "triggers": triggers,
        "review_comment_count": len(review_events),
    }


def evaluate_pr_alerts(
    *,
    pr_state: str,
    is_draft: bool,
    review_info: dict[str, Any],
    ci_info: dict[str, Any],
    is_unit_pr: bool,
) -> list[str]:
    """为单个 PR 生成可行动异常告警列表。"""
    alerts: list[str] = []
    rstate = review_info["review_state"]
    gate_req = review_info["gate_required"]
    ci_status = ci_info["status"]

    if pr_state == "MERGED":
        if rstate in ("CHANGES_REQUESTED", "RETURN_TO_PLANNER"):
            alerts.append("MERGED_WITH_REJECTION")
        elif rstate not in ("PASSED", "PASSED_LABEL"):
            if gate_req or (is_unit_pr and review_info["review_comment_count"] == 0):
                alerts.append("UNREVIEWED_MERGED")
        return alerts

    if pr_state != "OPEN":
        return alerts

    if rstate == "RETURN_TO_PLANNER":
        alerts.append("RETURN_TO_PLANNER")
    elif rstate == "CHANGES_REQUESTED":
        alerts.append("CHANGES_REQUESTED")
    elif rstate == "STALE":
        alerts.append("REVIEW_STALE")

    if ci_status == "FAILED":
        alerts.append("CI_FAILED")

    if is_draft:
        if rstate in ("PASSED", "PASSED_LABEL") and ci_status == "GREEN":
            alerts.append("READY_FOR_OWNER_FLIP")
    else:
        if gate_req and rstate not in ("PASSED", "PASSED_LABEL"):
            alerts.append("UNREVIEWED_READY")
        elif is_unit_pr and rstate == "NONE":
            alerts.append("UNREVIEWED_READY")

    return alerts


def analyze_batch_payload(
    issue_node: dict[str, Any],
    *,
    repo_full_name: str,
    now: datetime,
    stale_days: int = 7,
) -> dict[str, Any]:
    """纯函数：把单次 GraphQL 批次节点转为结构化四态报告（含单元 PR、子单与告警）。"""
    batch_num = int(issue_node["number"])
    title = issue_node.get("title") or ""
    issue_state = (issue_node.get("state") or "OPEN").upper()
    batch_code = extract_batch_code(title)
    issue_comments = (issue_node.get("comments") or {}).get("nodes") or []
    mentioned_prs = extract_comment_mentioned_prs(issue_comments)
    planned_units = extract_planned_units(issue_node.get("body") or "")

    seen_prs: dict[int, dict[str, Any]] = {}
    sub_issues: dict[int, dict[str, Any]] = {}
    for ev in (issue_node.get("timelineItems") or {}).get("nodes") or []:
        if not isinstance(ev, dict):
            continue
        src = ev.get("source")
        if not isinstance(src, dict):
            continue
        typename = src.get("__typename")
        if typename == "PullRequest":
            pr_repo = (src.get("repository") or {}).get("nameWithOwner") or ""
            if pr_repo and repo_full_name and pr_repo.lower() != repo_full_name.lower():
                continue
            num = int(src["number"])
            seen_prs[num] = src
        elif typename == "Issue":
            s_title = src.get("title") or ""
            if _SUB_UNIT_ISSUE_TITLE_RE.match(s_title) and (
                not batch_code or batch_code.lower() in s_title.lower()
            ):
                s_num = int(src["number"])
                sub_issues[s_num] = {
                    "number": s_num,
                    "state": (src.get("state") or "").upper(),
                    "unit": _SUB_UNIT_ISSUE_TITLE_RE.match(s_title).group(1),  # type: ignore[union-attr]
                    "title": s_title,
                    "url": src.get("url") or "",
                }

    unit_prs: list[dict[str, Any]] = []
    related_prs: list[dict[str, Any]] = []
    activity_times: list[datetime] = []

    for ts_raw in (issue_node.get("updatedAt"), issue_node.get("createdAt")):
        dt = gate.parse_iso8601(ts_raw)
        if dt is not None:
            activity_times.append(dt)
    for c in issue_comments:
        dt = gate.parse_iso8601(c.get("createdAt"))
        if dt is not None:
            activity_times.append(dt)

    for num in sorted(seen_prs):
        pr = seen_prs[num]
        pr_state = (pr.get("state") or "OPEN").upper()
        is_draft = bool(pr.get("isDraft"))
        relation = classify_pr_relation(
            pr_number=num,
            pr_title=pr.get("title") or "",
            pr_body=pr.get("body") or "",
            batch_number=batch_num,
            batch_code=batch_code,
            comment_mentioned_prs=mentioned_prs,
        )
        is_unit = relation == "unit"
        review_info = evaluate_pr_review_status(pr)
        latest_nodes = (pr.get("latestCommit") or {}).get("nodes") or []
        rollup = None
        if latest_nodes and isinstance(latest_nodes[-1], dict):
            rollup = (latest_nodes[-1].get("commit") or {}).get("statusCheckRollup")
        ci_info = evaluate_pr_ci(rollup)
        alerts = evaluate_pr_alerts(
            pr_state=pr_state,
            is_draft=is_draft,
            review_info=review_info,
            ci_info=ci_info,
            is_unit_pr=is_unit,
        )
        entry = {
            "number": num,
            "unit": extract_unit_label(pr.get("title") or "", pr.get("body") or ""),
            "title": pr.get("title") or "",
            "url": pr.get("url") or "",
            "state": pr_state,
            "is_draft": is_draft,
            "auto_merge": bool(pr.get("autoMergeRequest")),
            "merged_at": pr.get("mergedAt"),
            "updated_at": pr.get("updatedAt"),
            "relation": relation,
            "review_state": review_info["review_state"],
            "review_reason": review_info["reason"],
            "gate_required": review_info["gate_required"],
            "gate_triggers": review_info["triggers"],
            "review_comment_count": review_info["review_comment_count"],
            "ci_status": ci_info["status"],
            "ci_failed": ci_info["failed"],
            "ci_pending": ci_info["pending"],
            "alerts": alerts,
        }
        if is_unit:
            unit_prs.append(entry)
            for ts_raw in (pr.get("updatedAt"), pr.get("mergedAt")):
                dt = gate.parse_iso8601(ts_raw)
                if dt is not None:
                    activity_times.append(dt)
        else:
            related_prs.append(entry)

    last_activity = max(activity_times) if activity_times else None
    idle_days = (
        round((now - last_activity).total_seconds() / 86400.0, 1)
        if last_activity is not None
        else None
    )

    batch_alerts: list[str] = []
    open_unit_prs = [p for p in unit_prs if p["state"] == "OPEN"]
    merged_unit_prs = [p for p in unit_prs if p["state"] == "MERGED"]
    open_sub_issues = [s for s in sub_issues.values() if s["state"] == "OPEN"]

    if issue_state == "OPEN":
        if merged_unit_prs and not open_unit_prs and not open_sub_issues:
            batch_alerts.append("ALL_PRS_MERGED_STILL_OPEN")
        if idle_days is not None and idle_days >= float(stale_days):
            batch_alerts.append("STALE_BATCH")

    # 汇总本批所有单元级告警计数
    unit_alert_counts: dict[str, int] = {}
    for p in unit_prs:
        for code in p["alerts"]:
            unit_alert_counts[code] = unit_alert_counts.get(code, 0) + 1

    return {
        "number": batch_num,
        "code": batch_code,
        "title": title,
        "state": issue_state,
        "url": issue_node.get("url") or "",
        "last_activity_at": last_activity.isoformat().replace("+00:00", "Z") if last_activity else None,
        "idle_days": idle_days,
        "planned_units": planned_units,
        "sub_issues": sorted(sub_issues.values(), key=lambda x: x["number"]),
        "unit_prs": unit_prs,
        "related_prs": related_prs,
        "batch_alerts": batch_alerts,
        "unit_alert_counts": unit_alert_counts,
        "summary": {
            "unit_pr_total": len(unit_prs),
            "unit_pr_open": len(open_unit_prs),
            "unit_pr_merged": len(merged_unit_prs),
            "open_sub_issues": len(open_sub_issues),
        },
    }


# ── 人类可读渲染 ──────────────────────────────────────────────────────────────

_REVIEW_BADGE = {
    "PASSED": "通过",
    "PASSED_LABEL": "通过(label)",
    "CHANGES_REQUESTED": "需修改",
    "RETURN_TO_PLANNER": "退回规划者",
    "STALE": "复核过期",
    "NONE": "0复核",
    "UNKNOWN": "未知",
}

_ALERT_TEXT = {
    "MERGED_WITH_REJECTION": "⚠ 否决态直合",
    "UNREVIEWED_MERGED": "⚠ 零复核直合",
    "UNREVIEWED_READY": "⚠ 非draft未复核",
    "READY_FOR_OWNER_FLIP": "★ 复核+CI已绿待Owner翻ready",
    "RETURN_TO_PLANNER": "⚠ 退回规划者",
    "CHANGES_REQUESTED": "↻ 需修改",
    "REVIEW_STALE": "⚠ 复核过期",
    "CI_FAILED": "✗ CI失败",
    "ALL_PRS_MERGED_STILL_OPEN": "● PR已全合待激活/L4/关单",
    "STALE_BATCH": "⏱ 长期停滞",
}


def render_batch_report(report: dict[str, Any], *, include_related: bool = False) -> str:
    """将单个批次结构化结果渲染为简洁人类可读四态面板。"""
    lines: list[str] = []
    code_prefix = f"[{report['code']}] " if report.get("code") else ""
    idle = f"idle={report['idle_days']}d" if report.get("idle_days") is not None else "idle=?"
    s = report["summary"]
    lines.append(
        f"=== #{report['number']} {code_prefix}({report['state']}, {idle}) | "
        f"PRs: {s['unit_pr_merged']} merged / {s['unit_pr_open']} open / {s['unit_pr_total']} total ==="
    )
    lines.append(f"标题: {report['title']}")
    if report["batch_alerts"]:
        tags = ", ".join(_ALERT_TEXT.get(a, a) for a in report["batch_alerts"])
        lines.append(f"批次告警: {tags}")

    if report["unit_prs"]:
        lines.append(
            f"{'单元':<10} {'PR':<7} {'状态':<12} {'复核':<11} {'CI':<8} {'门禁':<6} 告警"
        )
        lines.append("-" * 78)
        for p in report["unit_prs"]:
            st = (
                "OPEN(draft)"
                if p["state"] == "OPEN" and p["is_draft"]
                else ("OPEN(auto)" if p["state"] == "OPEN" and p["auto_merge"] else p["state"])
            )
            rev = _REVIEW_BADGE.get(p["review_state"], p["review_state"])
            gate_flag = "必核" if p["gate_required"] else "-"
            alerts_str = (
                ", ".join(_ALERT_TEXT.get(a, a) for a in p["alerts"]) if p["alerts"] else "-"
            )
            lines.append(
                f"{p['unit']:<10} #{p['number']:<6} {st:<12} {rev:<11} "
                f"{p['ci_status']:<8} {gate_flag:<6} {alerts_str}"
            )
    else:
        lines.append("  (尚无关联单元 PR)")

    open_subs = [sub for sub in report["sub_issues"] if sub["state"] == "OPEN"]
    if open_subs:
        sub_str = ", ".join(f"#{sub['number']}({sub['unit']})" for sub in open_subs)
        lines.append(f"开放子单元单({len(open_subs)}): {sub_str}")

    if report["related_prs"]:
        if include_related:
            rel_str = ", ".join(f"#{p['number']}({p['state']})" for p in report["related_prs"])
            lines.append(f"外部顺带提及 PR({len(report['related_prs'])}): {rel_str}")
        else:
            lines.append(
                f"外部顺带提及 PR: {len(report['related_prs'])} 个（已折叠，加 --include-related 展开）"
            )
    return "\n".join(lines)


# ── GitHub 只读采集层 ─────────────────────────────────────────────────────────

def detect_repo(cwd: Path = REPO_ROOT) -> str:
    """用 `gh repo view`（回退 git remote）获取 `owner/repo`。"""
    proc = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode == 0 and "/" in proc.stdout.strip():
        return proc.stdout.strip()
    remote = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote)
    if m:
        return m.group(1)
    raise RuntimeError("无法识别 GitHub 仓库 owner/repo，请显式传 --repo")


def list_open_batch_issue_numbers(repo: str, limit: int = 100) -> list[int]:
    """查询仓库中所有 OPEN 的批次载体 issue 号（升序）。"""
    proc = subprocess.run(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            str(limit),
            "--json",
            "number,title",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh issue list 失败: {proc.stderr.strip()}")
    items = json.loads(proc.stdout or "[]")
    return sorted(
        int(it["number"]) for it in items if is_batch_carrier_issue(it.get("title") or "")
    )


def fetch_batch_issue(repo: str, number: int) -> dict[str, Any]:
    """单次 GraphQL 查询获取指定批次 issue 及全部交叉引用 PR 证据。"""
    owner, name = repo.split("/", 1)
    proc = subprocess.run(
        [
            "gh",
            "api",
            "graphql",
            "-F",
            f"owner={owner}",
            "-F",
            f"repo={name}",
            "-F",
            f"num={number}",
            "-f",
            f"query={_BATCH_ISSUE_QUERY}",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"GraphQL 查询 #{number} 失败: {proc.stderr.strip()}")
    payload = json.loads(proc.stdout or "{}")
    if payload.get("errors"):
        raise RuntimeError(f"GraphQL 返回 errors（#{number}）: {payload['errors']}")
    issue_node = ((payload.get("data") or {}).get("repository") or {}).get("issue")
    if not isinstance(issue_node, dict):
        raise RuntimeError(f"未找到 issue #{number}")
    return issue_node


# ── 离线红绿自证 ──────────────────────────────────────────────────────────────

def _self_test() -> int:
    now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)

    # 1. 批次载体识别与代号提取
    assert is_batch_carrier_issue("批次 V2-S5（Track B）：无前端 Agent 触发")
    assert is_batch_carrier_issue("批次 B21：展锐接入")
    assert not is_batch_carrier_issue("[批次 V2-S5] U4：外部 Skill")
    assert not is_batch_carrier_issue("[ci][gov][P1] FIFO 机械复核闸门")
    assert extract_batch_code("批次 V2-Runtime-Bridge（Track A）：长稳") == "V2-Runtime-Bridge"
    assert extract_batch_code("批次 B21：展锐") == "B21"

    # 2. 单元编号提取与 PR 归属分类
    assert extract_unit_label("fix(#4624 U3): isolate slow commands") == "U3"
    assert extract_unit_label("feat(dedup): dual-platform (B21-U3/U4)") == "U3/U4"
    assert extract_unit_label("feat(v2-s5): snapshot compat (V2-S5-U1a)") == "U1a"
    assert extract_unit_label("fix(v2): RB-U1 keepalive") == "RB-U1"
    assert classify_pr_relation(
        pr_number=4648,
        pr_title="feat(#4622): FIFO review gate",
        pr_body="背景提到 B21 #4529 零复核直合事故",
        batch_number=4529,
        batch_code="B21",
        comment_mentioned_prs=set(),
    ) == "related"
    assert classify_pr_relation(
        pr_number=4530,
        pr_title="feat(agent): UNISOC collect (B21-U1)",
        pr_body="Refs #4529",
        batch_number=4529,
        batch_code="B21",
        comment_mentioned_prs=set(),
    ) == "unit"

    # 3. 完整批次分析：覆盖 READY_FOR_OWNER_FLIP、UNREVIEWED_MERGED、RETURN_TO_PLANNER、折叠外部提及
    sample_issue = {
        "number": 5000,
        "title": "批次 B99：离线自测样板",
        "state": "OPEN",
        "url": "https://github.com/DUElost/stability-test-platform/issues/5000",
        "createdAt": "2026-12-20T00:00:00Z",
        "updatedAt": "2026-12-28T01:00:00Z",
        "body": "| 单元 | 内容 |\n|---|---|\n| **U1** | A |\n| **U2** | B |\n",
        "comments": {"nodes": []},
        "timelineItems": {
            "nodes": [
                {
                    "source": {
                        "__typename": "PullRequest",
                        "number": 5001,
                        "title": "fix(#5000 U1): ready for flip",
                        "state": "OPEN",
                        "isDraft": True,
                        "url": "https://example.invalid/5001",
                        "createdAt": "2026-12-27T00:00:00Z",
                        "updatedAt": "2026-12-28T00:00:00Z",
                        "mergedAt": None,
                        "headRefOid": "1111111aaaaaaaa",
                        "body": "Refs #5000\n合入前复核：必须",
                        "repository": {"nameWithOwner": "DUElost/stability-test-platform"},
                        "autoMergeRequest": None,
                        "labels": {"nodes": []},
                        "files": {"nodes": [{"path": "backend/services/x.py"}]},
                        "commits": {
                            "nodes": [
                                {
                                    "commit": {
                                        "oid": "1111111aaaaaaaa",
                                        "committedDate": "2026-12-27T10:00:00Z",
                                        "pushedDate": "2026-12-27T10:00:00Z",
                                        "messageHeadline": "impl u1",
                                        "parents": {"totalCount": 1},
                                        "committer": {"email": "dev@example.invalid"},
                                        "signature": None,
                                    }
                                }
                            ]
                        },
                        "latestCommit": {
                            "nodes": [
                                {
                                    "commit": {
                                        "statusCheckRollup": {
                                            "state": "SUCCESS",
                                            "contexts": {
                                                "nodes": [
                                                    {
                                                        "__typename": "CheckRun",
                                                        "name": n,
                                                        "status": "COMPLETED",
                                                        "conclusion": "SUCCESS",
                                                    }
                                                    for n in FALLBACK_REQUIRED
                                                ]
                                            },
                                        }
                                    }
                                }
                            ]
                        },
                        "timelineItems": {"nodes": []},
                        "comments": {
                            "nodes": [
                                {
                                    "databaseId": 10,
                                    "createdAt": "2026-12-27T12:00:00Z",
                                    "authorAssociation": "OWNER",
                                    "author": {"__typename": "User", "login": "DUElost"},
                                    "body": "结论：通过\nA. 全部符合",
                                }
                            ]
                        },
                    }
                },
                {
                    "source": {
                        "__typename": "PullRequest",
                        "number": 5002,
                        "title": "fix(#5000 U2): merged without review",
                        "state": "MERGED",
                        "isDraft": False,
                        "url": "https://example.invalid/5002",
                        "createdAt": "2026-12-27T00:00:00Z",
                        "updatedAt": "2026-12-27T05:00:00Z",
                        "mergedAt": "2026-12-27T05:00:00Z",
                        "headRefOid": "2222222bbbbbbbb",
                        "body": "Refs #5000",
                        "repository": {"nameWithOwner": "DUElost/stability-test-platform"},
                        "autoMergeRequest": None,
                        "labels": {"nodes": []},
                        "files": {"nodes": [{"path": "backend/services/y.py"}]},
                        "commits": {"nodes": []},
                        "latestCommit": {"nodes": []},
                        "timelineItems": {"nodes": []},
                        "comments": {"nodes": []},
                    }
                },
            ]
        },
    }
    rep = analyze_batch_payload(
        sample_issue, repo_full_name="DUElost/stability-test-platform", now=now, stale_days=7
    )
    by_num = {p["number"]: p for p in rep["unit_prs"]}
    assert by_num[5001]["review_state"] == "PASSED"
    assert by_num[5001]["ci_status"] == "GREEN"
    assert "READY_FOR_OWNER_FLIP" in by_num[5001]["alerts"]
    assert "UNREVIEWED_MERGED" in by_num[5002]["alerts"]
    rendered = render_batch_report(rep)
    assert "#5001" in rendered and "待Owner翻ready" in rendered and "零复核直合" in rendered

    print("[OK] batch_status self-test 通过（载体识别/PR归属/复核五态/CI聚合/告警红绿双向）")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ADR-0058 批次状态只读四态看板")
    ap.add_argument(
        "--issue",
        action="append",
        type=int,
        metavar="N",
        help="指定批次 issue 号（可重复）",
    )
    ap.add_argument(
        "--all",
        action="store_true",
        help="扫描仓库全部 OPEN 批次载体 issue",
    )
    ap.add_argument(
        "--stale-days",
        type=int,
        default=7,
        help="判定批次长期停滞的天数阈值（默认 7）",
    )
    ap.add_argument(
        "--include-related",
        action="store_true",
        help="展开外部顺带提及本批次的关联 PR",
    )
    ap.add_argument("--repo", help="GitHub 仓库 owner/repo（默认自动检测）")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    ap.add_argument("--self-test", action="store_true", help="离线红绿自证（零网络）")
    args = ap.parse_args(argv)

    if args.self_test:
        return _self_test()

    if not args.issue and not args.all:
        args.all = True

    try:
        repo = args.repo or detect_repo()
        targets: list[int] = list(args.issue or [])
        if args.all:
            for n in list_open_batch_issue_numbers(repo):
                if n not in targets:
                    targets.append(n)
    except RuntimeError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc)
    fetched: dict[int, dict[str, Any]] = {}
    if len(targets) <= 1:
        for num in targets:
            try:
                fetched[num] = fetch_batch_issue(repo, num)
            except RuntimeError as exc:
                print(f"[WARN] 跳过 #{num}: {exc}", file=sys.stderr)
    else:
        def _load(num: int) -> tuple[int, dict[str, Any] | None, str | None]:
            try:
                return num, fetch_batch_issue(repo, num), None
            except RuntimeError as exc:
                return num, None, str(exc)

        with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
            for num, node, err in pool.map(_load, targets):
                if err is not None:
                    print(f"[WARN] 跳过 #{num}: {err}", file=sys.stderr)
                elif node is not None:
                    fetched[num] = node

    reports: list[dict[str, Any]] = [
        analyze_batch_payload(
            fetched[num], repo_full_name=repo, now=now, stale_days=args.stale_days
        )
        for num in targets
        if num in fetched
    ]

    if args.json:
        print(
            json.dumps(
                {
                    "repo": repo,
                    "generated_at": now.isoformat().replace("+00:00", "Z"),
                    "stale_days": args.stale_days,
                    "batches": reports,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not reports:
        print("（未发现开放批次载体 issue）")
        return 0

    blocks = [render_batch_report(r, include_related=args.include_related) for r in reports]
    print("\n\n".join(blocks))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
