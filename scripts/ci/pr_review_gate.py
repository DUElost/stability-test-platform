#!/usr/bin/env python3
"""FIFO auto-merge 队列高危与声明自证机械复核闸门判定器（#4622）。

运行环境约束：
- 两条队列 workflow（enable-auto-merge.yml / pr-update-branch.yml）不跑
  actions/setup-python，直接使用 ubuntu-latest 系统 python3；
- 本模块严格仅依赖 Python 3.10+ 标准库，不引入第三方包。

协议：
- 从 stdin 读取 JSON 数组（每个元素为 gh pr list 的 PR 对象）；
- 从环境变量读取 GITHUB_REPOSITORY（或 --repo）与 GH_TOKEN / ALERT_TOKEN；
- 向 stdout 输出单个 JSON 对象：
    {
      "abort_preserve_order": bool,
      "abort_reason": str | null,
      "results": [
        {
          "number": int,
          "url": str,
          "headRefName": str,
          "has_auto": bool,
          "decision": "allow" | "block" | "api_error",
          "reason": str,
          "triggers": [str, ...],
          "code_sha": str,
          "existing_notice_id": int | null,
          "existing_notice_body": str | null,
          "notice_fingerprint": str | null,
          "notice_body": str | null
        }
      ]
    }
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable, Iterable

# ── 轴 1：静态高危路径常量表（按 #855 棘轮单调增补）────────────────────────────
HIGH_RISK_EXACT_PATHS: frozenset[str] = frozenset(
    {
        # 安全中间件、鉴权与提权边界
        "backend/api/middleware/csrf.py",
        "backend/api/routes/auth.py",
        "backend/core/security.py",
        "backend/agent/stp_agent_priv.py",
        # 核心数据库引擎与超时配置
        "backend/core/database.py",
        # 不可逆发布单向门与过渡治理台账
        "tool_manifest.json",
        "docs/governance/transitions.json",
        # 核心租约、归还欠账与 V2 主状态机
        "backend/services/device_return.py",
        "backend/services/lease_manager.py",
        "backend/services/admission_v2.py",
        "backend/services/trigger_v2.py",
        "backend/services/abort_v2.py",
        # Required CI、本地门禁清单、自动合入队列与本闸门自身
        ".github/workflows/ci.yml",
        "scripts/run_gates.py",
        "scripts/ci/pr-automerge-queue.sh",
        "scripts/ci/pr_review_gate.py",
        ".github/workflows/enable-auto-merge.yml",
        ".github/workflows/pr-update-branch.yml",
    }
)

HIGH_RISK_PREFIXES: tuple[str, ...] = (
    # Go Agent 提权边界
    "agent-go/internal/priv/",
    # 数据库单向门迁移
    "backend/alembic/versions/",
    # 生产切流运维脚本
    "tools/ops/wizard_",
)

# ── 身份、标签与标记常量 ───────────────────────────────────────────────────────
TRUSTED_AUTHOR_ASSOCIATIONS: frozenset[str] = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR"}
)
REVIEW_REQUIRED_LABEL = "review/required"
REVIEW_VERIFIED_LABEL = "review/verified"
NOTICE_MARKER_PREFIX = "<!-- stp-review-gate-notice:"
GATE_BOT_LOGIN = "github-actions"

FILES_FAST_PATH_LIMIT = 100
COMMITS_PAGE_SIZE = 20
COMMITS_MAX_PAGES = 5
COMMENTS_LAST_N = 50
FORCE_PUSH_LAST_N = 10
API_RETRY_ATTEMPTS = 3

# ── 正则定义 ───────────────────────────────────────────────────────────────────
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1")
_QUOTE_RE = re.compile(r"^\s*>")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]\s+)?")
_DOOR_TYPE_LINE_RE = re.compile(r"^门型\s*[：:]\s*(.+)$")
_REVIEW_REQ_LINE_RE = re.compile(r"^合入前复核\s*[：:]\s*(.+)$")
_REQUIRE_REVIEW_MARKER_RE = re.compile(r"<!--\s*stp-require-review\s*-->")
_NOTICE_STANDALONE_LINE_RE = re.compile(
    r"^\s*<!--\s*stp-review-gate-notice:\s+head=\S+\s+reason=\S+\s*-->\s*$"
)

# 兼容 <!-- stp-review-pass -->、<!-- stp-review-pass: sha=<hex> -->、<!-- stp-review-pass sha=<hex> -->
_REVIEW_PASS_MARKER_RE = re.compile(
    r"<!--\s*stp-review-pass(?::?\s+sha=([^\s>]+))?\s*-->"
)
_VALID_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_CONCLUSION_PASS_RE = re.compile(r"^结论\s*[：:]\s*通过(?:\s|$|[（(。；;，,])")
_CONCLUSION_REJECT_RE = re.compile(
    r"^结论\s*[：:]\s*(?:需修改|退回规划者)(?:\s|$|[（(。；;，,])"
)
_UPDATE_BRANCH_HEADLINE_PREFIX = "Merge branch 'main' into "

_COMMIT_GQL_FIELDS = (
    "oid committedDate pushedDate messageHeadline "
    "parents { totalCount } committer { email } "
    "signature { isValid wasSignedByGitHub signer { login } }"
)

_PR_EVIDENCE_QUERY = f"""
query($owner:String!, $repo:String!, $number:Int!, $commitsLast:Int!, $commentsLast:Int!, $forcePushLast:Int!) {{
  repository(owner:$owner, name:$repo) {{
    pullRequest(number:$number) {{
      headRefOid
      commits(last:$commitsLast) {{
        pageInfo {{ hasPreviousPage startCursor }}
        nodes {{ commit {{ {_COMMIT_GQL_FIELDS} }} }}
      }}
      timelineItems(last:$forcePushLast, itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]) {{
        nodes {{ __typename ... on HeadRefForcePushedEvent {{ createdAt }} }}
      }}
      comments(last:$commentsLast) {{
        pageInfo {{ hasPreviousPage }}
        nodes {{ databaseId createdAt authorAssociation author {{ __typename login }} body }}
      }}
    }}
  }}
}}
"""

_PR_COMMITS_BEFORE_QUERY = f"""
query($owner:String!, $repo:String!, $number:Int!, $commitsLast:Int!, $before:String!) {{
  repository(owner:$owner, name:$repo) {{
    pullRequest(number:$number) {{
      commits(last:$commitsLast, before:$before) {{
        pageInfo {{ hasPreviousPage startCursor }}
        nodes {{ commit {{ {_COMMIT_GQL_FIELDS} }} }}
      }}
    }}
  }}
}}
"""

_PR_HEAD_COMMIT_QUERY = f"""
query($owner:String!, $repo:String!, $number:Int!) {{
  repository(owner:$owner, name:$repo) {{
    pullRequest(number:$number) {{
      commits(last:{COMMITS_PAGE_SIZE}) {{ nodes {{ commit {{ {_COMMIT_GQL_FIELDS} }} }} }}
      timelineItems(last:50, itemTypes:[LABELED_EVENT, HEAD_REF_FORCE_PUSHED_EVENT]) {{
        nodes {{
          __typename
          ... on LabeledEvent {{ createdAt label {{ name }} }}
          ... on HeadRefForcePushedEvent {{ createdAt }}
        }}
      }}
    }}
  }}
}}
"""


class ApiError(RuntimeError):
    """GitHub 只读查询失败（经重试后仍不可用，触发 fail-closed）。"""


# ── 纯函数：Markdown 与文本解析 ────────────────────────────────────────────────


def strip_markdown_fences_and_quotes(text: str) -> list[str]:
    """剥离围栏代码块（``` / ~~~）与 Markdown 引用行（> ...），返回有效行列表。"""
    if not text:
        return []
    result: list[str] = []
    in_fence_char: str | None = None
    in_fence_len = 0
    for raw_line in text.splitlines():
        fence_match = _FENCE_RE.match(raw_line)
        if in_fence_char is None:
            if fence_match:
                marker = fence_match.group(1)
                in_fence_char = marker[0]
                in_fence_len = len(marker)
                continue
        else:
            stripped = raw_line.strip()
            if (
                len(stripped) >= in_fence_len
                and set(stripped) == {in_fence_char}
            ):
                in_fence_char = None
                in_fence_len = 0
            continue
        if _QUOTE_RE.match(raw_line):
            continue
        result.append(raw_line)
    return result


def _strip_inline_code_spans(text: str) -> str:
    """移除全部行内反引号代码片段（用于 HTML 标记提取，防引用示例误触发）。"""
    return _INLINE_CODE_SPAN_RE.sub("", text)


def _strip_quoted_code_spans(text: str) -> str:
    """移除包含冒号或 HTML 标记的行内反引号片段（防 `` `结论：通过` `` 误判，保留 `` `结论`：通过 ``）。"""
    return _INLINE_CODE_SPAN_RE.sub(
        lambda m: "" if any(ch in m.group(2) for ch in (":", "：", "<")) else m.group(2),
        text,
    )


def _strip_inline_emphasis(text: str) -> str:
    """移除行内成对或装饰性 Markdown 强调符（** / __ / * / `）并去首尾空白。"""
    cleaned = _strip_quoted_code_spans(text)
    cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
    cleaned = cleaned.replace("*", "")
    return cleaned.strip()


def normalize_repo_path(path: str) -> str:
    """规范化仓库相对路径（只去前导 './'，绝不破坏 '.github/' 等点目录）。"""
    p = path.strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def match_high_risk_paths(paths: Iterable[str]) -> list[str]:
    """轴 1：返回命中静态高危路径常量表的去重排序列表。"""
    hits: set[str] = set()
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            continue
        p = normalize_repo_path(raw)
        if p in HIGH_RISK_EXACT_PATHS or any(
            p.startswith(prefix) for prefix in HIGH_RISK_PREFIXES
        ):
            hits.add(p)
    return sorted(hits)


def extract_label_names(labels: Any) -> set[str]:
    """兼容 gh pr list 的 [{'name': ...}] 与纯字符串列表。"""
    names: set[str] = set()
    if not isinstance(labels, list):
        return names
    for item in labels:
        if isinstance(item, str) and item.strip():
            names.add(item.strip())
        elif isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                names.add(name.strip())
    return names


def evaluate_axis2_triggers(body: str, label_names: Iterable[str]) -> list[str]:
    """轴 2：评估 PR 声明自证与显式标签触发项（不接受正文豁免）。"""
    triggers: list[str] = []
    label_set = set(label_names)
    if REVIEW_REQUIRED_LABEL in label_set:
        triggers.append(f"label:{REVIEW_REQUIRED_LABEL}")

    lines = strip_markdown_fences_and_quotes(body or "")
    has_one_way_door = False
    has_review_req_line = False
    has_require_marker = False

    for line in lines:
        if _REQUIRE_REVIEW_MARKER_RE.search(_strip_inline_code_spans(line)):
            has_require_marker = True
        normalized = _strip_inline_emphasis(_LIST_PREFIX_RE.sub("", line))
        door_m = _DOOR_TYPE_LINE_RE.match(normalized)
        if door_m:
            val = door_m.group(1).strip()
            if "单向门" in val and "双向门" not in val:
                has_one_way_door = True
        req_m = _REVIEW_REQ_LINE_RE.match(normalized)
        if req_m:
            val = req_m.group(1).strip()
            if val.startswith("必须"):
                has_review_req_line = True

    if has_one_way_door:
        triggers.append("body:one-way-door")
    if has_review_req_line:
        triggers.append("body:review-required-line")
    if has_require_marker:
        triggers.append("body:stp-require-review-marker")
    return triggers


# ── 纯函数：评论、提交与新鲜度判定 ────────────────────────────────────────────


def parse_iso8601(ts: Any) -> datetime | None:
    """解析 GitHub UTC ISO8601 时间戳；非法或缺失返回 None。"""
    if not isinstance(ts, str) or not ts.strip():
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_github_update_branch_commit(commit: dict[str, Any]) -> bool:
    """判定是否为 GitHub 服务端自动生成的纯主干同步 merge commit（实测字段）。"""
    if not isinstance(commit, dict):
        return False
    parents = commit.get("parents")
    if not isinstance(parents, dict) or parents.get("totalCount") != 2:
        return False
    signature = commit.get("signature")
    if not isinstance(signature, dict):
        return False
    if signature.get("isValid") is not True:
        return False
    if signature.get("wasSignedByGitHub") is not True:
        return False
    signer = signature.get("signer")
    if not isinstance(signer, dict) or signer.get("login") != "web-flow":
        return False
    committer = commit.get("committer")
    if not isinstance(committer, dict) or committer.get("email") != "noreply@github.com":
        return False
    headline = commit.get("messageHeadline")
    if not isinstance(headline, str) or not headline.startswith(
        _UPDATE_BRANCH_HEADLINE_PREFIX
    ):
        return False
    return True


def is_bot_notice_author(comment: dict[str, Any]) -> bool:
    """判定评论作者是否为 GitHub Actions 机器人（绝不匹配维护者或外部 User 账号）。"""
    author = comment.get("author")
    if not isinstance(author, dict):
        return False
    return (
        author.get("__typename") == "Bot"
        and author.get("login") == GATE_BOT_LOGIN
    )


def has_standalone_notice_marker(body: str) -> bool:
    """剥离围栏代码块与引用行后，检查是否存在独立整行的闸门提示标记。"""
    for line in strip_markdown_fences_and_quotes(body):
        if _NOTICE_STANDALONE_LINE_RE.match(line):
            return True
    return False


def is_gate_notice_comment(comment: dict[str, Any]) -> bool:
    """判定评论是否为本闸门由 github-actions[bot] 发布的提示评论。"""
    if not isinstance(comment, dict):
        return False
    body = comment.get("body")
    if not isinstance(body, str) or not body.strip():
        return False
    return is_bot_notice_author(comment) and has_standalone_notice_marker(body)


def classify_review_comment(comment: dict[str, Any]) -> tuple[str | None, str | None]:
    """将单条 PR 评论归类为 ('notice' | 'pass' | 'reject' | None, bound_sha)。"""
    if not isinstance(comment, dict):
        return None, None
    body = comment.get("body")
    if not isinstance(body, str) or not body.strip():
        return None, None

    # 闸门自身提示评论（必须同时为 github-actions[bot] + 独立整行标记）：无条件跳过判定
    if is_gate_notice_comment(comment):
        return "notice", None

    # 公开仓库硬防线：仅认可维护者/协作者评论
    assoc = comment.get("authorAssociation")
    if assoc not in TRUSTED_AUTHOR_ASSOCIATIONS:
        return None, None

    lines = strip_markdown_fences_and_quotes(body)
    has_pass = False
    has_reject = False
    bound_sha: str | None = None

    for line in lines:
        for marker_m in _REVIEW_PASS_MARKER_RE.finditer(_strip_inline_code_spans(line)):
            raw_sha = marker_m.group(1)
            if raw_sha is None:
                has_pass = True
            elif _VALID_SHA_RE.match(raw_sha):
                has_pass = True
                bound_sha = raw_sha.lower()
            # 含非法短 sha（如 <7 位或非 hex）时不置 has_pass

        stripped = _LIST_PREFIX_RE.sub("", line)
        normalized = _strip_inline_emphasis(stripped)
        if _CONCLUSION_REJECT_RE.match(normalized):
            has_reject = True
        elif _CONCLUSION_PASS_RE.match(normalized):
            has_pass = True

    # 同条评论同时出现通过与否决行时，按否决处理
    if has_reject:
        return "reject", None
    if has_pass:
        return "pass", bound_sha
    return None, None


def find_latest_code_commit_and_trailing_updates(
    commits_chronological: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[str]]:
    """从末尾向前跳过自动 update-branch 提交，返回 ``(最后真实代码提交, 其后尾随的自动同步 SHA 列表)``。"""
    trailing_updates: list[str] = []
    for commit in reversed(commits_chronological):
        if is_github_update_branch_commit(commit):
            oid = commit.get("oid")
            if isinstance(oid, str) and oid:
                trailing_updates.append(oid)
            continue
        return commit, trailing_updates
    return None, trailing_updates


def find_latest_code_commit(commits_chronological: list[dict[str, Any]]) -> dict[str, Any] | None:
    """从按时间升序排列的提交列表中，从末尾向前跳过自动 update-branch 提交，返回最后一条真实代码提交。"""
    commit, _ = find_latest_code_commit_and_trailing_updates(commits_chronological)
    return commit


def find_existing_notice(comments: list[dict[str, Any]]) -> tuple[int | None, str | None]:
    """返回最近一条由 github-actions[bot] 发布的闸门提示评论 (databaseId, body)。"""
    matched: list[tuple[datetime, int, str]] = []
    for comment in comments:
        if not is_gate_notice_comment(comment):
            continue
        db_id = comment.get("databaseId")
        if not isinstance(db_id, int):
            continue
        dt = parse_iso8601(comment.get("createdAt")) or datetime.min.replace(
            tzinfo=timezone.utc
        )
        matched.append((dt, db_id, comment["body"]))
    if not matched:
        return None, None
    matched.sort(key=lambda item: (item[0], item[1]))
    _, latest_id, latest_body = matched[-1]
    return latest_id, latest_body


def build_notice_body(
    *,
    number: int,
    reason: str,
    triggers: list[str],
    code_sha: str,
) -> tuple[str, str]:
    """生成幂等提示评论指纹与正文（保证正文不含行首裸通过标记）。"""
    short_sha = (code_sha or "unknown")[:12]
    fingerprint = f"head={short_sha} reason={reason}"
    reason_map = {
        "missing-review": "尚未检测到来自维护者/协作者的独立复核通过评论",
        "review-rejected": "最新独立复核结论为需修改/退回规划者（补充复核翻红）",
        "stale-review": "已有复核通过评论早于最新代码提交或强推时间（复核已陈旧）",
        "stale-review-sha": "已有复核评论绑定的提交 SHA 与当前最新代码提交不匹配",
        "code-commit-not-found": "未能定位到可验证的代码提交（fail-closed）",
        "missing-commit-timestamp": "最新代码提交缺少可用时间戳（fail-closed）",
    }
    reason_text = reason_map.get(reason, reason)
    trigger_lines = "\n".join(f"  - `{t}`" for t in triggers) or "  - `unknown`"
    body = (
        "## FIFO 自动合入队列：高危 / 声明必复核拦截（#4622）\n\n"
        f"- **PR**：`#{number}`（已跳过本轮入队，不阻塞后续普通 PR，不触发 `ci/queue-blocked`）\n"
        f"- **当前状态**：{reason_text}（`{reason}`）\n"
        f"- **最新代码提交**：`{short_sha}`\n"
        "- **命中条件**：\n"
        f"{trigger_lines}\n"
        "- **放行方式（满足任一即可秒级重新入队）**：\n"
        "  1. 独立复核者在确认当前最新提交后，发表包含独立行 `结论：通过` 的复核评论"
        f"（或附 `<!-- stp-review-pass: sha={short_sha} -->`）；\n"
        f"  2. Owner 为本 PR 添加 `{REVIEW_VERIFIED_LABEL}` 标签。\n\n"
        f"{NOTICE_MARKER_PREFIX} {fingerprint} -->"
    )
    return fingerprint, body


def evaluate_review_evidence(
    *,
    number: int,
    triggers: list[str],
    code_commit: dict[str, Any] | None,
    force_push_times: list[str],
    comments: list[dict[str, Any]],
    fallback_head_sha: str,
    trailing_update_shas: Iterable[str] = (),
) -> dict[str, Any]:
    """纯函数核心：依据代码提交、强推时间线与评论证据输出 allow/block 决策。"""
    existing_notice_id, existing_notice_body = find_existing_notice(comments)

    def _block(reason: str, sha: str) -> dict[str, Any]:
        fp, body = build_notice_body(
            number=number, reason=reason, triggers=triggers, code_sha=sha
        )
        return {
            "decision": "block",
            "reason": reason,
            "code_sha": sha,
            "existing_notice_id": existing_notice_id,
            "existing_notice_body": existing_notice_body,
            "notice_fingerprint": fp,
            "notice_body": body,
        }

    def _allow(reason: str, sha: str) -> dict[str, Any]:
        return {
            "decision": "allow",
            "reason": reason,
            "code_sha": sha,
            "existing_notice_id": existing_notice_id,
            "existing_notice_body": existing_notice_body,
            "notice_fingerprint": None,
            "notice_body": None,
        }

    if code_commit is None or not isinstance(code_commit.get("oid"), str):
        return _block("code-commit-not-found", fallback_head_sha or "")

    code_sha = code_commit["oid"]
    activity_times: list[datetime] = []
    for raw_ts in (
        code_commit.get("committedDate"),
        code_commit.get("pushedDate"),
        *force_push_times,
    ):
        dt = parse_iso8601(raw_ts)
        if dt is not None:
            activity_times.append(dt)

    if not activity_times:
        return _block("missing-commit-timestamp", code_sha)

    last_code_activity_at = max(activity_times)

    pass_records: list[tuple[datetime, int, str | None]] = []
    reject_records: list[tuple[datetime, int]] = []
    for comment in comments:
        verdict, bound_sha = classify_review_comment(comment)
        if verdict not in ("pass", "reject"):
            continue
        dt = parse_iso8601(comment.get("createdAt"))
        if dt is None:
            continue
        db_id = comment.get("databaseId")
        sort_id = db_id if isinstance(db_id, int) else 0
        if verdict == "pass":
            pass_records.append((dt, sort_id, bound_sha))
        else:
            reject_records.append((dt, sort_id))

    pass_records.sort(key=lambda item: (item[0], item[1]))
    reject_records.sort(key=lambda item: (item[0], item[1]))

    if not pass_records:
        return _block("missing-review", code_sha)

    latest_pass_dt, latest_pass_id, bound_sha = pass_records[-1]

    # 翻红检查：任何晚于最新通过评论的否决评论（含同秒更大 databaseId）立即阻断
    if any(
        (rej_dt, rej_id) > (latest_pass_dt, latest_pass_id)
        for rej_dt, rej_id in reject_records
    ):
        return _block("review-rejected", code_sha)

    # 新鲜度检查：显式合法 sha= 绑定优先于时间戳比对（同时接受 code_sha 及其后尾随的 GitHub update-branch SHA）
    if bound_sha is not None:
        acceptable_shas = [code_sha] + [
            s for s in trailing_update_shas if isinstance(s, str) and s
        ]
        bound_low = bound_sha.lower()
        if any(sha.lower().startswith(bound_low) for sha in acceptable_shas):
            return _allow("review-pass-sha", code_sha)
        return _block("stale-review-sha", code_sha)

    if latest_pass_dt >= last_code_activity_at:
        return _allow("review-pass-timestamp", code_sha)

    return _block("stale-review", code_sha)


def can_use_files_fast_path(row_files: Any) -> bool:
    """<100 文件且无 RENAMED/COPIED 时走零额外 REST 的快路径。"""
    if not isinstance(row_files, list) or len(row_files) >= FILES_FAST_PATH_LIMIT:
        return False
    for entry in row_files:
        if not isinstance(entry, dict):
            return False
        path = entry.get("path")
        if not isinstance(path, str) or not path.strip():
            return False
        change_type = entry.get("changeType")
        if change_type in ("RENAMED", "COPIED"):
            return False
    return True


def extract_paths_from_rest_files(payload: Any) -> list[str]:
    """解析 gh api --paginate --slurp /pulls/{N}/files 返回，含 filename 与 previous_filename。"""
    if not isinstance(payload, list):
        raise ApiError("REST files payload is not a JSON list")
    items: list[dict[str, Any]] = []
    for elem in payload:
        if isinstance(elem, list):
            for sub in elem:
                if not isinstance(sub, dict):
                    raise ApiError("REST files page entry is not an object")
                items.append(sub)
        elif isinstance(elem, dict):
            items.append(elem)
        else:
            raise ApiError("REST files payload contains non-object element")
    paths: list[str] = []
    for item in items:
        filename = item.get("filename")
        if isinstance(filename, str) and filename.strip():
            paths.append(filename)
        prev = item.get("previous_filename")
        if isinstance(prev, str) and prev.strip():
            paths.append(prev)
    return paths


# ── gh CLI 只读适配层（带短退避重试）──────────────────────────────────────────


def _retry_sleep_seconds() -> float:
    raw = os.environ.get("STP_REVIEW_GATE_RETRY_SLEEP", "1")
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 1.0


def run_gh_json(
    args: list[str],
    *,
    attempts: int = API_RETRY_ATTEMPTS,
    check_graphql_errors: bool = False,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> Any:
    """调用 gh 并解析 JSON；失败或 GraphQL 含 errors 时做短退避重试，仍失败抛 ApiError。"""
    exec_fn = runner or (
        lambda cmd: subprocess.run(cmd, capture_output=True, text=True, check=False)
    )
    sleep_sec = _retry_sleep_seconds()
    last_err = ""
    for attempt in range(1, attempts + 1):
        proc = exec_fn(["gh", *args])
        if proc.returncode == 0:
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError as exc:
                last_err = f"invalid JSON from gh {args[:3]}: {exc}"
            else:
                if check_graphql_errors:
                    if not isinstance(payload, dict):
                        last_err = f"GraphQL response is not an object for gh {args[:3]}"
                    elif payload.get("errors"):
                        last_err = f"GraphQL errors from gh {args[:3]}: {payload['errors']}"
                    else:
                        return payload
                else:
                    return payload
        else:
            last_err = f"gh {args[:3]} exited {proc.returncode}: {proc.stderr.strip()}"
        if attempt < attempts and sleep_sec > 0:
            time.sleep(sleep_sec)
    raise ApiError(last_err)


def extract_graphql_pull_request(payload: Any, number: int) -> dict[str, Any]:
    """空安全解析 GraphQL pullRequest 节点；遇到 errors 或任一层为 null 一律抛 ApiError。"""
    if not isinstance(payload, dict):
        raise ApiError(f"PR #{number} GraphQL response is not an object")
    if payload.get("errors"):
        raise ApiError(f"PR #{number} GraphQL response contains errors: {payload['errors']}")
    data_obj = payload.get("data")
    if not isinstance(data_obj, dict):
        raise ApiError(f"PR #{number} GraphQL data is null or malformed")
    repo_obj = data_obj.get("repository")
    if not isinstance(repo_obj, dict):
        raise ApiError(f"PR #{number} GraphQL repository is null or malformed")
    pr_node = repo_obj.get("pullRequest")
    if not isinstance(pr_node, dict):
        raise ApiError(f"PR #{number} missing from GraphQL response")
    return pr_node


def fetch_pr_files_rest(repo: str, number: int) -> list[str]:
    payload = run_gh_json(
        [
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/pulls/{number}/files?per_page=100",
        ]
    )
    return extract_paths_from_rest_files(payload)


def fetch_pr_evidence_graphql(
    repo: str, number: int
) -> tuple[dict[str, Any] | None, list[str], list[dict[str, Any]], str, list[str]]:
    """拉取 PR 最新代码提交（含尾随自动 update-branch SHA）、强推事件与最近 50 条评论。"""
    owner, name = repo.split("/", 1)
    data = run_gh_json(
        [
            "api", "graphql", "-f", f"query={_PR_EVIDENCE_QUERY}",
            "-F", f"owner={owner}", "-F", f"repo={name}", "-F", f"number={number}",
            "-F", f"commitsLast={COMMITS_PAGE_SIZE}",
            "-F", f"commentsLast={COMMENTS_LAST_N}",
            "-F", f"forcePushLast={FORCE_PUSH_LAST_N}",
        ],
        check_graphql_errors=True,
    )
    pr_node = extract_graphql_pull_request(data, number)

    head_ref_oid = pr_node.get("headRefOid") or ""
    commits_conn = pr_node.get("commits")
    if not isinstance(commits_conn, dict):
        raise ApiError(f"PR #{number} commits missing from GraphQL response")

    timeline = pr_node.get("timelineItems")
    if not isinstance(timeline, dict) or not isinstance(timeline.get("nodes"), list):
        raise ApiError(f"PR #{number} timelineItems missing or malformed from GraphQL response")
    force_push_times: list[str] = []
    for node in timeline["nodes"]:
        if isinstance(node, dict) and isinstance(node.get("createdAt"), str):
            force_push_times.append(node["createdAt"])

    comments_conn = pr_node.get("comments")
    if not isinstance(comments_conn, dict) or not isinstance(
        comments_conn.get("nodes"), list
    ):
        raise ApiError(f"PR #{number} comments missing from GraphQL response")
    comments = [c for c in comments_conn["nodes"] if isinstance(c, dict)]

    # 定位最后一条真实代码提交；末尾全为自动 update-branch 时向前翻页并收集尾随同步 SHA
    code_commit: dict[str, Any] | None = None
    trailing_update_shas: list[str] = []
    cur_conn = commits_conn
    for page_idx in range(COMMITS_MAX_PAGES):
        nodes = cur_conn.get("nodes")
        if not isinstance(nodes, list):
            raise ApiError(f"PR #{number} commits nodes malformed on page {page_idx + 1}")
        page_commits = [
            n["commit"]
            for n in nodes
            if isinstance(n, dict) and isinstance(n.get("commit"), dict)
        ]
        code_commit, page_trailing = find_latest_code_commit_and_trailing_updates(page_commits)
        trailing_update_shas.extend(page_trailing)
        if code_commit is not None:
            break
        page_info = cur_conn.get("pageInfo")
        if not isinstance(page_info, dict):
            break
        has_prev = page_info.get("hasPreviousPage") is True
        cursor = page_info.get("startCursor")
        if not has_prev or not isinstance(cursor, str) or not cursor:
            break
        if page_idx + 1 >= COMMITS_MAX_PAGES:
            break
        next_data = run_gh_json(
            [
                "api", "graphql", "-f", f"query={_PR_COMMITS_BEFORE_QUERY}",
                "-F", f"owner={owner}", "-F", f"repo={name}", "-F", f"number={number}",
                "-F", f"commitsLast={COMMITS_PAGE_SIZE}", "-F", f"before={cursor}",
            ],
            check_graphql_errors=True,
        )
        next_pr = extract_graphql_pull_request(next_data, number)
        if not isinstance(next_pr.get("commits"), dict):
            raise ApiError(f"PR #{number} paginated commits missing")
        cur_conn = next_pr["commits"]

    return code_commit, force_push_times, comments, head_ref_oid, trailing_update_shas


def should_revoke_verified_on_head_commit(head_commit: dict[str, Any] | None) -> bool:
    """判定是否应摘除 review/verified（fail-closed：仅确认为 GitHub 签名 update-branch 才保留）。"""
    if not isinstance(head_commit, dict):
        return True
    return not is_github_update_branch_commit(head_commit)


def revoke_verified_if_code_push(
    repo: str,
    number: int,
    *,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """核验 review/verified 新鲜度；非自动同步且标签早于真实代码活动时摘除，异常/空提交均 fail-closed 抛 ApiError。"""
    owner, name = repo.split("/", 1)
    data = run_gh_json(
        [
            "api", "graphql", "-f", f"query={_PR_HEAD_COMMIT_QUERY}",
            "-F", f"owner={owner}", "-F", f"repo={name}", "-F", f"number={number}",
        ],
        check_graphql_errors=True,
        runner=runner,
    )
    pr_node = extract_graphql_pull_request(data, number)
    raw_nodes = (pr_node.get("commits") or {}).get("nodes")
    commits = [
        n["commit"] for n in (raw_nodes if isinstance(raw_nodes, list) else [])
        if isinstance(n, dict) and isinstance(n.get("commit"), dict)
    ]
    if not commits:
        raise ApiError(f"PR #{number} commits missing or empty (fail-closed)")
    head_commit = commits[-1]
    code_commit = find_latest_code_commit(commits)
    timeline_nodes = (pr_node.get("timelineItems") or {}).get("nodes") or []
    labeled_times = [
        dt for n in timeline_nodes
        if isinstance(n, dict) and n.get("__typename") == "LabeledEvent"
        and isinstance(n.get("label"), dict) and n["label"].get("name") == REVIEW_VERIFIED_LABEL
        and (dt := parse_iso8601(n.get("createdAt"))) is not None
    ]
    force_times = [
        dt for n in timeline_nodes
        if isinstance(n, dict) and n.get("__typename") == "HeadRefForcePushedEvent"
        and (dt := parse_iso8601(n.get("createdAt"))) is not None
    ]
    if labeled_times and code_commit is not None:
        code_times = [
            dt for raw_ts in (code_commit.get("committedDate"), code_commit.get("pushedDate"))
            if (dt := parse_iso8601(raw_ts)) is not None
        ] + force_times
        if code_times and max(labeled_times) >= max(code_times):
            return "kept-fresh-verified"
    elif not labeled_times and not should_revoke_verified_on_head_commit(head_commit):
        return "kept-update-branch"
    exec_fn = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, check=False))
    proc = exec_fn(["gh", "pr", "edit", str(number), "--repo", repo, "--remove-label", REVIEW_VERIFIED_LABEL])
    if proc.returncode != 0:
        raise ApiError(f"failed to remove {REVIEW_VERIFIED_LABEL} on PR #{number}: {proc.stderr.strip()}")
    return "revoked"


def evaluate_single_pr(
    row: dict[str, Any],
    repo: str,
    *,
    fetch_files_fn: Callable[[str, int], list[str]] = fetch_pr_files_rest,
    fetch_evidence_fn: Callable[[str, int], tuple[Any, ...]] = fetch_pr_evidence_graphql,
) -> dict[str, Any]:
    """评估单条 PR 记录，返回结构化决策字典。"""
    number = int(row["number"])
    url = str(row.get("url") or "")
    head_ref = str(row.get("headRefName") or "")
    head_oid = str(row.get("headRefOid") or "")
    has_auto = bool(row.get("autoMergeRequest"))
    body = row.get("body") if isinstance(row.get("body"), str) else ""
    labels = extract_label_names(row.get("labels"))

    base_out = {
        "number": number, "url": url, "headRefName": head_ref,
        "has_auto": has_auto, "code_sha": head_oid,
        "existing_notice_id": None, "existing_notice_body": None,
        "notice_fingerprint": None, "notice_body": None,
    }

    # 1. 轴 1 文件获取（快路径 / REST 分页 fallback）
    row_files = row.get("files")
    if can_use_files_fast_path(row_files):
        file_paths = [entry["path"] for entry in row_files]
    else:
        try:
            file_paths = fetch_files_fn(repo, number)
        except ApiError as exc:
            return {**base_out, "decision": "api_error", "reason": "api-error-fail-closed", "triggers": [f"api-files-error:{exc}"]}

    path_hits = match_high_risk_paths(file_paths)
    axis1_triggers = [f"path:{p}" for p in path_hits]
    axis2_triggers = evaluate_axis2_triggers(body, labels)
    triggers = [*axis1_triggers, *axis2_triggers]

    if not triggers:
        return {**base_out, "decision": "allow", "reason": "not-high-risk", "triggers": []}

    # 2. Owner 显式放行标签（零额外 API 调用）
    if REVIEW_VERIFIED_LABEL in labels:
        return {**base_out, "decision": "allow", "reason": "label-review-verified", "triggers": triggers}

    # 3. GraphQL 拉取提交、强推事件与评论证据（兼容 4 元组与 5 元组测试桩）
    try:
        ev_tuple = fetch_evidence_fn(repo, number)
    except ApiError as exc:
        return {**base_out, "decision": "api_error", "reason": "api-error-fail-closed", "triggers": [*triggers, f"api-evidence-error:{exc}"]}

    code_commit, force_push_times, comments, gql_head_oid = ev_tuple[:4]
    trailing_update_shas = ev_tuple[4] if len(ev_tuple) >= 5 else ()

    ev = evaluate_review_evidence(
        number=number,
        triggers=triggers,
        code_commit=code_commit,
        force_push_times=force_push_times,
        comments=comments,
        fallback_head_sha=gql_head_oid or head_oid,
        trailing_update_shas=trailing_update_shas,
    )
    return {
        **base_out,
        "triggers": triggers,
        **ev,
    }


def evaluate_batch(
    rows: list[dict[str, Any]],
    repo: str,
    *,
    fetch_files_fn: Callable[[str, int], list[str]] = fetch_pr_files_rest,
    fetch_evidence_fn: Callable[[str, int], tuple[Any, ...]] = fetch_pr_evidence_graphql,
) -> dict[str, Any]:
    """批处理全部 eligible PR 行；任一已挂 autoMergeRequest 的 PR 遇 api_error 时触发保序退出。"""
    results: list[dict[str, Any]] = []
    abort_preserve_order = False
    abort_reason: str | None = None
    for row in rows:
        item = evaluate_single_pr(
            row,
            repo,
            fetch_files_fn=fetch_files_fn,
            fetch_evidence_fn=fetch_evidence_fn,
        )
        results.append(item)
        if item["decision"] == "api_error" and item["has_auto"]:
            abort_preserve_order = True
            abort_reason = (
                f"PR #{item['number']} has auto-merge enabled but review gate "
                f"encountered transient API error ({item['reason']}); "
                "aborting reconcile to preserve FIFO order."
            )
            break
    return {
        "abort_preserve_order": abort_preserve_order,
        "abort_reason": abort_reason,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate high-risk and self-declared review gate for FIFO auto-merge PRs."
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="Target owner/repo (default: GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--revoke-verified-if-code-push",
        type=int,
        default=None,
        metavar="PR_NUMBER",
        help="On synchronize: remove review/verified label if head commit is not a GitHub update-branch merge",
    )
    args = parser.parse_args(argv)
    if not args.repo or "/" not in args.repo:
        print("pr_review_gate.py: valid --repo or GITHUB_REPOSITORY is required.", file=sys.stderr)
        return 2

    if args.revoke_verified_if_code_push is not None:
        try:
            outcome = revoke_verified_if_code_push(args.repo, args.revoke_verified_if_code_push)
            print(f"review/verified check on PR #{args.revoke_verified_if_code_push}: {outcome}")
            return 0
        except ApiError as exc:
            print(
                f"pr_review_gate.py: revoke-verified fail-closed error on PR #{args.revoke_verified_if_code_push}: {exc}",
                file=sys.stderr,
            )
            return 1

    try:
        raw_input = sys.stdin.read()
        rows = json.loads(raw_input) if raw_input.strip() else []
    except json.JSONDecodeError as exc:
        print(f"pr_review_gate.py: failed to parse stdin JSON: {exc}", file=sys.stderr)
        return 2

    if not isinstance(rows, list):
        print("pr_review_gate.py: stdin JSON must be a list of PR rows.", file=sys.stderr)
        return 2

    output = evaluate_batch(rows, args.repo)
    sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
