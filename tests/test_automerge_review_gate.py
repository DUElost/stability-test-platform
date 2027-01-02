"""FIFO auto-merge 机械复核闸门全矩阵离线测试（#4622 v1.1）。

覆盖方案 v1.1 第五节全部 20 项有限红/绿验收清单：
- 纯函数层：轴 1（12 条路径/前缀 + 重命名 `previous_filename` + 分页展平）、
  轴 2（单向门 / 模板占位符排除 / 合入前复核 / `stp-require-review` / 标签 /
  代码块与引用块剥离 / 不可被正文豁免）、评论解析（身份隔离 / 翻红 / 同条冲突 /
  短 sha 拒绝 / 返修汇报不误放行 / 自身提示不自放行）、`update-branch` 6 项字段判定；
- 端到端层：用 fake `gh` 驱动真实 `scripts/ci/pr-automerge-queue.sh` +
  `scripts/ci/pr_review_gate.py`，验证零队头阻塞、后车顺位成队首、分页/重命名 fallback、
  >50 评论 / >20 自动 merge 翻页、按 `databaseId` PATCH 幂等更新、误挂 `--disable-auto`、
  瞬时 API 失败保序退出且不发评论、`pr_review_gate.py` 缺失 fail-closed，以及 workflow 契约。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
_QUEUE_SCRIPT = _REPO_ROOT / "scripts" / "ci" / "pr-automerge-queue.sh"
_GATE_SCRIPT = _REPO_ROOT / "scripts" / "ci" / "pr_review_gate.py"
_REPO = "acme/widgets"

sys.path.insert(0, str(_REPO_ROOT / "scripts" / "ci"))
import pr_review_gate as gate  # noqa: E402


# ── 测试夹具构造器 ─────────────────────────────────────────────────────────────


def _pr_row(
    number: int = 201,
    *,
    ref: str | None = None,
    created_at: str = "2026-12-24T01:00:00Z",
    head_oid: str = "aaaa1111bbbb2222cccc3333dddd4444eeee5555",
    auto_merge: bool = False,
    title: str = "fix(example): change",
    body: str = "",
    labels: list[str] | None = None,
    files: list[dict] | None = None,
) -> dict:
    return {
        "number": number,
        "url": f"https://github.com/{_REPO}/pull/{number}",
        "headRefName": ref or f"fix/pr-{number}",
        "headRefOid": head_oid,
        "createdAt": created_at,
        "isDraft": False,
        "isCrossRepository": False,
        "autoMergeRequest": {"mergeMethod": "MERGE"} if auto_merge else None,
        "title": title,
        "body": body,
        "labels": [{"name": name} for name in (labels or [])],
        "files": (
            [{"path": "backend/services/ordinary.py", "changeType": "MODIFIED"}]
            if files is None
            else files
        ),
    }


def _code_commit(
    oid: str = "aaaa1111bbbb2222cccc3333dddd4444eeee5555",
    *,
    committed_date: str = "2026-12-24T01:00:00Z",
    pushed_date: str | None = None,
    headline: str = "fix: real code change",
    parents: int = 1,
    committer_email: str = "dev@example.com",
    signature: dict | None = None,
) -> dict:
    return {
        "oid": oid,
        "committedDate": committed_date,
        "pushedDate": pushed_date,
        "messageHeadline": headline,
        "parents": {"totalCount": parents},
        "committer": {"email": committer_email},
        "signature": signature,
    }


def _github_update_branch_commit(
    oid: str = "9999888877776666555544443333222211110000",
    *,
    committed_date: str = "2026-12-24T03:00:00Z",
    branch: str = "fix/pr-201",
) -> dict:
    """实测 GitHub GraphQL update-branch merge commit 真实形状（#4636 样本）。"""
    return {
        "oid": oid,
        "committedDate": committed_date,
        "pushedDate": None,
        "messageHeadline": f"Merge branch 'main' into {branch}",
        "parents": {"totalCount": 2},
        "committer": {"email": "noreply@github.com"},
        "signature": {
            "isValid": True,
            "wasSignedByGitHub": True,
            "signer": {"login": "web-flow"},
        },
    }


def _comment(
    body: str,
    *,
    created_at: str = "2026-12-24T02:00:00Z",
    db_id: int = 1001,
    author_association: str = "OWNER",
    author: dict | None = None,
) -> dict:
    return {
        "databaseId": db_id,
        "createdAt": created_at,
        "authorAssociation": author_association,
        "author": author if author is not None else {"__typename": "User", "login": "DUElost"},
        "body": body,
    }


def _bot_notice_comment(
    body: str,
    *,
    created_at: str = "2026-12-24T00:30:00Z",
    db_id: int = 777888,
) -> dict:
    """实测 GitHub GraphQL github-actions[bot] 评论真实形状。"""
    return _comment(
        body,
        created_at=created_at,
        db_id=db_id,
        author_association="CONTRIBUTOR",
        author={"__typename": "Bot", "login": "github-actions"},
    )


def _gql_pr_response(
    *,
    head_oid: str = "aaaa1111bbbb2222cccc3333dddd4444eeee5555",
    commits: list[dict] | None = None,
    commits_has_prev: bool = False,
    commits_start_cursor: str | None = None,
    force_pushes: list[str] | None = None,
    comments: list[dict] | None = None,
    comments_has_prev: bool = False,
) -> dict:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": head_oid,
                    "commits": {
                        "pageInfo": {
                            "hasPreviousPage": commits_has_prev,
                            "startCursor": commits_start_cursor,
                        },
                        "nodes": [{"commit": c} for c in (commits or [])],
                    },
                    "timelineItems": {
                        "nodes": [
                            {"__typename": "HeadRefForcePushedEvent", "createdAt": ts}
                            for ts in (force_pushes or [])
                        ]
                    },
                    "comments": {
                        "pageInfo": {"hasPreviousPage": comments_has_prev},
                        "nodes": comments or [],
                    },
                }
            }
        }
    }


def _all_green_head_detail(ref: str, head_oid: str = "bbbb1111") -> dict:
    return {
        "autoMergeRequest": {"mergeMethod": "MERGE"},
        "headRefName": ref,
        "headRefOid": head_oid,
        "statusCheckRollup": [
            {"name": name, "status": "COMPLETED", "conclusion": "SUCCESS"}
            for name in (
                "lint",
                "CodeQL",
                "pr-typecheck",
                "pr-compileall",
                "pr-agent-tests",
                "pr-migrate-empty-db",
            )
        ],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
    }


def _write_fake_gh(bindir: Path, scenario: dict, call_log: Path) -> None:
    scenario_file = bindir / "scenario.json"
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    argv_log = call_log.with_name("argv.jsonl")
    token_log = call_log.with_name("tokens.jsonl")
    gh = bindir / "gh"
    gh.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys

scenario = json.load(open({str(scenario_file)!r}, encoding="utf-8"))
log_path = {str(call_log)!r}
argv_log_path = {str(argv_log)!r}
token_log_path = {str(token_log)!r}
args = sys.argv[1:]
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
with open(argv_log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")
with open(token_log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args, "gh_token": os.environ.get("GH_TOKEN", "")}}) + "\\n")

def out(text=""):
    if text:
        print(text)
    sys.exit(0)

def parse_f_flags(argv):
    res = {{}}
    i = 0
    while i < len(argv):
        if argv[i] in ("-f", "-F") and i + 1 < len(argv):
            k, _, v = argv[i + 1].partition("=")
            res[k] = v
            i += 2
        else:
            i += 1
    return res

if args[:2] == ["pr", "list"]:
    for row in scenario.get("pr_rows", []):
        print(json.dumps(row))
    sys.exit(0)

if args[:2] == ["pr", "view"]:
    pr_num = args[2]
    details = scenario.get("head_details", {{}})
    if pr_num in details:
        out(json.dumps(details[pr_num]))
    out(json.dumps(scenario.get("head_detail", {{}})))

if args[:2] == ["pr", "merge"]:
    if "--disable-auto" in args and scenario.get("disable_auto_fail"):
        print("GraphQL: failed to disable auto-merge", file=sys.stderr)
        sys.exit(1)
    out()

if args[:2] == ["pr", "update-branch"]:
    out()

if args[0] == "api":
    # 支持 -X PATCH / --paginate --slurp 等参数
    method = "GET"
    if "-X" in args:
        method = args[args.index("-X") + 1]
    flags = parse_f_flags(args)
    non_flags = []
    i = 1
    while i < len(args):
        if args[i] in ("-X", "-f", "-F", "--jq"):
            i += 2
        elif args[i].startswith("-"):
            i += 1
        else:
            non_flags.append(args[i])
            i += 1
    endpoint = non_flags[0] if non_flags else ""

    if endpoint == "graphql":
        query = flags.get("query", "")
        if "autoMergeRequest" in query and "comments" not in query:
            out(scenario.get("merge_method_out", ""))
        pr_num = str(flags.get("number", ""))
        before = flags.get("before", "")
        if scenario.get("gql_fail_prs") and pr_num in [str(x) for x in scenario["gql_fail_prs"]]:
            print("HTTP 502 Bad Gateway", file=sys.stderr)
            sys.exit(1)
        if before:
            pages = scenario.get("gql_commits_pages", {{}})
            key = f"{{pr_num}}:{{before}}"
            if key in pages:
                out(json.dumps(pages[key]))
            print(f"missing commits page {{key}}", file=sys.stderr)
            sys.exit(1)
        gql_map = scenario.get("gql_evidence", {{}})
        if pr_num in gql_map:
            out(json.dumps(gql_map[pr_num]))
        print(f"unexpected graphql for PR {{pr_num}}", file=sys.stderr)
        sys.exit(1)

    endpoint_path = endpoint.split("?", 1)[0]
    if "/pulls/" in endpoint_path and endpoint_path.endswith("/files"):
        pr_num = endpoint_path.split("/pulls/")[1].split("/")[0]
        if scenario.get("files_fail_prs") and pr_num in [str(x) for x in scenario["files_fail_prs"]]:
            print("HTTP 502 Bad Gateway", file=sys.stderr)
            sys.exit(1)
        files_map = scenario.get("rest_files", {{}})
        if pr_num in files_map:
            out(json.dumps(files_map[pr_num]))
        out("[]")

    if method == "PATCH" and "/issues/comments/" in endpoint:
        out('{{"id": 1}}')

    if "actions/runs?" in endpoint:
        out('{{"workflow_runs": []}}')
    if "issues?labels=" in endpoint:
        out(scenario.get("open_issue", ""))
    if "/compare/" in endpoint:
        out(str(scenario.get("behind_by", 0)))
    out()

if args[:2] in (["issue", "comment"], ["issue", "close"], ["issue", "create"], ["issue", "edit"]):
    out()

out()
""",
        encoding="utf-8",
    )
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)


def _run_queue(
    tmp_path: Path,
    scenario: dict,
    *,
    alert_token: str | None = "tok-alert",
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], str, list[list[str]]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    call_log = tmp_path / "calls.log"
    call_log.write_text("", encoding="utf-8")
    argv_log = tmp_path / "argv.jsonl"
    if argv_log.exists():
        argv_log.unlink()
    _write_fake_gh(bindir, scenario, call_log)

    env = dict(os.environ)
    env["GITHUB_REPOSITORY"] = _REPO
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["GH_TOKEN"] = "tok-pat"
    env["STP_REVIEW_GATE_RETRY_SLEEP"] = "0"
    env.pop("ALERT_TOKEN", None)
    if alert_token is not None:
        env["ALERT_TOKEN"] = alert_token
    if extra_env:
        env.update(extra_env)

    result = subprocess.run(
        ["bash", str(_QUEUE_SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    calls = call_log.read_text(encoding="utf-8")
    argv_calls = (
        [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines() if line]
        if argv_log.exists()
        else []
    )
    return result, calls, argv_calls


# ── 清单 1–8：轴 1（静态高危路径）与轴 2（PR 声明自证）纯函数测试 ──────────────


@pytest.mark.parametrize(
    "path",
    [
        "backend/api/middleware/csrf.py",
        "agent-go/internal/priv/usbnet_cmds.go",
        "backend/agent/stp_agent_priv.py",
        "tool_manifest.json",
        "backend/alembic/versions/20261224_add_col.py",
        "tools/ops/wizard_control_plane_cutover.sh",
        "backend/services/device_return.py",
        "backend/services/lease_manager.py",
        "scripts/ci/pr-automerge-queue.sh",
        "scripts/ci/pr_review_gate.py",
        ".github/workflows/enable-auto-merge.yml",
        ".github/workflows/pr-update-branch.yml",
        "./.github/workflows/enable-auto-merge.yml",
    ],
)
def test_axis1_matches_all_12_high_risk_paths_and_dot_dir(path: str):
    hits = gate.match_high_risk_paths([path])
    assert hits, f"expected high-risk hit for {path}"


def test_axis1_ignores_ordinary_paths():
    assert gate.match_high_risk_paths(
        [
            "backend/services/plan_service.py",
            "docs/development/repository-workflow.md",
            "tools/ops/other_script.sh",
            "agent-go/internal/engine/engine.go",
        ]
    ) == []


def test_axis2_template_placeholder_not_false_positive():
    """清单 2：未删除 PR 模板占位符的普通 PR 不误触发。"""
    template_body = (
        "# Summary\n"
        "## 合并风险\n"
        "- 门型：`双向门（可低成本回滚）` / `单向门（含 DB 迁移、不可变发布单元或协议破坏）`\n"
        "- 爆炸半径：单模块\n"
    )
    assert gate.evaluate_axis2_triggers(template_body, []) == []


@pytest.mark.parametrize(
    ("body", "labels", "expected_trigger"),
    [
        ("- **门型**：`单向门（DB 迁移）`", [], "body:one-way-door"),
        ("- 门型：单向门", [], "body:one-way-door"),
        ("- **门型：** 单向门", [], "body:one-way-door"),
        ("- 合入前复核：必须", [], "body:review-required-line"),
        ("- **合入前复核**：**必须（draft）**", [], "body:review-required-line"),
        ("普通说明\n<!-- stp-require-review -->\n", [], "body:stp-require-review-marker"),
        ("普通说明", ["review/required"], "label:review/required"),
    ],
)
def test_axis2_triggers_on_self_declared_or_label(
    body: str, labels: list[str], expected_trigger: str
):
    """清单 6：轴 2 各类合法声明与标签均准确触发。"""
    triggers = gate.evaluate_axis2_triggers(body, labels)
    assert expected_trigger in triggers


def test_axis2_ignores_fenced_code_blocks_and_blockquotes():
    """清单 7：代码块（``` / ~~~）与引用行（>）内的假标记不误触发。"""
    body = (
        "## 示例说明\n"
        "```markdown\n"
        "- 门型：单向门\n"
        "- 合入前复核：必须\n"
        "<!-- stp-require-review -->\n"
        "```\n"
        "~~~\n"
        "- 门型：单向门\n"
        "~~~\n"
        "> - 门型：单向门\n"
        "> - 合入前复核：必须\n"
        "> <!-- stp-require-review -->\n"
        "- 门型：`双向门（可低成本回滚）`\n"
    )
    assert gate.evaluate_axis2_triggers(body, []) == []


def test_axis1_and_axis2_cannot_be_exempted_by_body_no_review():
    """清单 8：命中轴 1 或轴 2 时，正文写 `合入前复核：否` 不可豁免。"""
    row_axis1 = _pr_row(
        201,
        body="- 合入前复核：否\n",
        files=[{"path": "tool_manifest.json", "changeType": "MODIFIED"}],
    )
    res1 = gate.evaluate_single_pr(
        row_axis1,
        _REPO,
        fetch_evidence_fn=lambda _r, _n: (_code_commit(), [], [], "aaaa1111"),
    )
    assert res1["decision"] == "block"
    assert res1["reason"] == "missing-review"

    row_axis2 = _pr_row(
        202,
        body="- 门型：单向门\n- 合入前复核：否\n",
    )
    res2 = gate.evaluate_single_pr(
        row_axis2,
        _REPO,
        fetch_evidence_fn=lambda _r, _n: (_code_commit(), [], [], "aaaa1111"),
    )
    assert res2["decision"] == "block"
    assert res2["reason"] == "missing-review"


# ── 清单 9–17：评论身份、翻红、update-branch、sha 绑定、防误放行 ──────────────


@pytest.mark.parametrize(
    "comment_body",
    [
        "结论：通过\n\nA. 逐项核对：✓",
        "结论: 通过（无阻塞项）",
        "结论:通过",
        "**结论**：**通过**",
        "- `结论`：通过",
        "审核完毕\n<!-- stp-review-pass -->",
    ],
)
def test_trusted_pass_comment_formats(comment_body: str):
    """清单 9：OWNER/MEMBER/COLLABORATOR 各类合法通过评论均放行。"""
    for assoc in ("OWNER", "MEMBER", "COLLABORATOR"):
        verdict, bound_sha = gate.classify_review_comment(
            _comment(comment_body, author_association=assoc)
        )
        assert verdict == "pass"
        assert bound_sha is None


def test_external_account_comments_ignored_for_pass_and_reject():
    """清单 10 & 11：公开仓外部账号（NONE）既不能放行也不能翻红 DoS。"""
    # 清单 10：外部通过评论被忽略 → 仍拦截
    ev_blocked = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:backend/api/middleware/csrf.py"],
        code_commit=_code_commit(committed_date="2026-12-24T01:00:00Z"),
        force_push_times=[],
        comments=[
            _comment("结论：通过\n<!-- stp-review-pass -->", created_at="2026-12-24T02:00:00Z", author_association="NONE"),
            _comment("结论：通过", created_at="2026-12-24T02:05:00Z", author_association="CONTRIBUTOR"),
        ],
        fallback_head_sha="aaaa1111",
    )
    assert ev_blocked["decision"] == "block"
    assert ev_blocked["reason"] == "missing-review"

    # 清单 11：OWNER 已通过，外部账号发「结论：需修改」被忽略 → 保持放行
    ev_allowed = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:backend/api/middleware/csrf.py"],
        code_commit=_code_commit(committed_date="2026-12-24T01:00:00Z"),
        force_push_times=[],
        comments=[
            _comment("结论：通过", created_at="2026-12-24T02:00:00Z", db_id=10, author_association="OWNER"),
            _comment("结论：需修改", created_at="2026-12-24T02:10:00Z", db_id=11, author_association="NONE"),
        ],
        fallback_head_sha="aaaa1111",
    )
    assert ev_allowed["decision"] == "allow"


def test_update_branch_commit_skipped_but_manual_merge_and_force_push_invalidate():
    """清单 12 & 13：自动 update-branch 跳过；新提交 / 本地手工 merge / force-push 均使旧复核失效。"""
    code_c = _code_commit("aaaa1111bbbb2222", committed_date="2026-12-24T01:00:00Z")
    auto_merge_c = _github_update_branch_commit(committed_date="2026-12-24T03:00:00Z")

    assert gate.is_github_update_branch_commit(auto_merge_c) is True
    assert gate.find_latest_code_commit([code_c, auto_merge_c]) == code_c

    # 清单 12：复核在 02:00 通过，队列 03:00 自动 update-branch → 保持放行
    ev_auto = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:tool_manifest.json"],
        code_commit=gate.find_latest_code_commit([code_c, auto_merge_c]),
        force_push_times=[],
        comments=[_comment("结论：通过", created_at="2026-12-24T02:00:00Z")],
        fallback_head_sha=auto_merge_c["oid"],
    )
    assert ev_auto["decision"] == "allow"

    # 清单 13a：本地手工 merge main（无 GitHub 签名）不得跳过 → 旧复核失效
    manual_merge = _code_commit(
        "cccc3333dddd4444",
        committed_date="2026-12-24T03:00:00Z",
        headline="Merge branch 'main' into fix/pr-201",
        parents=2,
        committer_email="dev@example.com",
        signature=None,
    )
    assert gate.is_github_update_branch_commit(manual_merge) is False
    ev_manual = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:tool_manifest.json"],
        code_commit=gate.find_latest_code_commit([code_c, manual_merge]),
        force_push_times=[],
        comments=[_comment("结论：通过", created_at="2026-12-24T02:00:00Z")],
        fallback_head_sha=manual_merge["oid"],
    )
    assert ev_manual["decision"] == "block"
    assert ev_manual["reason"] == "stale-review"

    # 清单 13b：force-push 推入旧时间戳 commit → force-push 事件时间使旧复核失效
    ev_force = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:tool_manifest.json"],
        code_commit=code_c,
        force_push_times=["2026-12-24T02:30:00Z"],
        comments=[_comment("结论：通过", created_at="2026-12-24T02:00:00Z")],
        fallback_head_sha=code_c["oid"],
    )
    assert ev_force["decision"] == "block"
    assert ev_force["reason"] == "stale-review"


def test_sha_bound_pass_priority_and_short_or_mismatched_sha_rejected():
    """清单 14：合法 sha 绑定优先于时间戳比对；少于 7 位或不匹配均拦截。"""
    code_c = _code_commit("abcdef1234567890", committed_date="2026-12-24T05:00:00Z")

    # 合法 7 位 hex 匹配（即便 committedDate 略超前于评论时间，规避时钟偏移）
    ev_ok = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:tool_manifest.json"],
        code_commit=code_c,
        force_push_times=[],
        comments=[
            _comment("<!-- stp-review-pass: sha=abcdef1 -->", created_at="2026-12-24T02:00:00Z")
        ],
        fallback_head_sha=code_c["oid"],
    )
    assert ev_ok["decision"] == "allow"
    assert ev_ok["reason"] == "review-pass-sha"

    # 无冒号兼容形态
    verdict, sha = gate.classify_review_comment(
        _comment("<!-- stp-review-pass sha=ABCDEF1234 -->")
    )
    assert verdict == "pass" and sha == "abcdef1234"

    # 少于 7 位 hex → 不构成合法通过
    ev_short = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:tool_manifest.json"],
        code_commit=code_c,
        force_push_times=[],
        comments=[
            _comment("<!-- stp-review-pass: sha=abcdef -->", created_at="2026-12-24T06:00:00Z")
        ],
        fallback_head_sha=code_c["oid"],
    )
    assert ev_short["decision"] == "block"
    assert ev_short["reason"] == "missing-review"

    # 合法长度但与当前 code_sha 不匹配 → stale-review-sha
    ev_mismatch = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:tool_manifest.json"],
        code_commit=code_c,
        force_push_times=[],
        comments=[
            _comment("结论：通过\n<!-- stp-review-pass: sha=1234567 -->", created_at="2026-12-24T06:00:00Z")
        ],
        fallback_head_sha=code_c["oid"],
    )
    assert ev_mismatch["decision"] == "block"
    assert ev_mismatch["reason"] == "stale-review-sha"


def test_review_rejection_overrides_prior_pass_and_same_comment_conflict():
    """清单 15：后续翻红评论（含半角）与同条评论通过+否决冲突均判拦截。"""
    code_c = _code_commit("aaaa1111bbbb2222", committed_date="2026-12-24T01:00:00Z")

    # 补充复核翻红（无新 commit）
    ev_rej = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:backend/services/device_return.py"],
        code_commit=code_c,
        force_push_times=[],
        comments=[
            _comment("结论：通过", created_at="2026-12-24T02:00:00Z", db_id=100),
            _comment("结论: 退回规划者（范围缺失）", created_at="2026-12-24T02:05:00Z", db_id=101),
        ],
        fallback_head_sha=code_c["oid"],
    )
    assert ev_rej["decision"] == "block"
    assert ev_rej["reason"] == "review-rejected"

    # 同条评论同时含通过与否决 → 按否决处理
    verdict, _ = gate.classify_review_comment(
        _comment("结论：通过\n补充核对发现阻塞项\n结论：需修改")
    )
    assert verdict == "reject"


def test_false_pass_sources_rejected_including_body_quotes_progress_and_own_notice():
    """清单 16：返修汇报、引用块、代码块、PR 正文与闸门自身提示均不误放行。"""
    _, notice_body = gate.build_notice_body(
        number=201,
        reason="missing-review",
        triggers=["path:tool_manifest.json"],
        code_sha="aaaa1111bbbb2222",
    )
    # github-actions[bot] 自身提示评论直接归类为 notice，绝不归类为 pass
    assert gate.classify_review_comment(_bot_notice_comment(notice_body)) == ("notice", None)

    non_pass_comments = [
        _comment("结论：第 1 轮复核发现的唯一阻塞项已修复（PR head `ea9fb5655`），待第 2 轮复核。"),
        _comment("> 结论：通过\n> <!-- stp-review-pass -->"),
        _comment("```text\n结论：通过\n<!-- stp-review-pass -->\n```"),
    ]
    for c in non_pass_comments:
        assert gate.classify_review_comment(c) == (None, None)

    # PR body 里写「结论：通过」绝不参与放行判定
    row = _pr_row(
        201,
        body="- 门型：单向门\n结论：通过\n<!-- stp-review-pass -->\n",
    )
    res = gate.evaluate_single_pr(
        row,
        _REPO,
        fetch_evidence_fn=lambda _r, _n: (_code_commit(), [], non_pass_comments, "aaaa1111"),
    )
    assert res["decision"] == "block"
    assert res["reason"] == "missing-review"


def test_review_verified_label_allows_with_zero_graphql():
    """清单 17：PR 带 review/verified 标签直接放行，零 GraphQL 调用。"""
    called = False

    def _boom(_repo: str, _num: int):
        nonlocal called
        called = True
        raise AssertionError("GraphQL must not be called when review/verified label is present")

    row = _pr_row(
        201,
        labels=["review/verified"],
        files=[{"path": "backend/api/middleware/csrf.py", "changeType": "MODIFIED"}],
    )
    res = gate.evaluate_single_pr(row, _REPO, fetch_evidence_fn=_boom)
    assert res["decision"] == "allow"
    assert res["reason"] == "label-review-verified"
    assert called is False


# ── 清单 1、3、4、5、18、19、20：端到端队列脚本集成测试 ───────────────────────


def test_e2e_ordinary_pr_zero_extra_calls_and_enables_automerge(tmp_path: Path):
    """清单 1：普通双向门 PR 零 GraphQL/REST 额外调用并正常入队。"""
    ordinary = _pr_row(201, ref="fix/ordinary-201")
    result, calls, _ = _run_queue(
        tmp_path,
        {
            "pr_rows": [ordinary],
            "head_details": {"201": _all_green_head_detail("fix/ordinary-201")},
        },
    )
    assert result.returncode == 0, result.stderr
    assert "Queue head: PR #201" in result.stdout
    assert "pulls/201/files" not in calls
    assert "issue comment" not in calls
    assert "pr merge https://github.com/acme/widgets/pull/201 --auto --merge" in calls


def test_e2e_high_risk_blocked_without_blocking_following_ordinary_pr(tmp_path: Path):
    """清单 3：高危 PR 拦截并写幂等提示，排在其后的普通 PR 顺位成队首，无 ci/queue-blocked。"""
    high_risk = _pr_row(
        201,
        ref="fix/csrf-201",
        created_at="2026-12-24T01:00:00Z",
        files=[{"path": "backend/api/middleware/csrf.py", "changeType": "MODIFIED"}],
    )
    ordinary = _pr_row(
        202,
        ref="fix/ordinary-202",
        created_at="2026-12-24T01:05:00Z",
    )
    result, calls, argv_calls = _run_queue(
        tmp_path,
        {
            "pr_rows": [high_risk, ordinary],
            "gql_evidence": {
                "201": _gql_pr_response(commits=[_code_commit()], comments=[]),
            },
            "head_details": {"202": _all_green_head_detail("fix/ordinary-202")},
        },
    )
    assert result.returncode == 0, result.stderr
    assert "Review gate blocked PR #201" in result.stdout
    assert "Queue head: PR #202" in result.stdout
    assert "issue comment 201" in calls
    assert "pr merge https://github.com/acme/widgets/pull/202 --auto --merge" in calls
    assert not any(argv[:2] == ["issue", "create"] for argv in argv_calls)
    assert not any(argv[:2] == ["label", "create"] for argv in argv_calls)

    # 验证 GraphQL 证据查询与提示评论均使用 ALERT_TOKEN，不依赖 AUTO_MERGE_PAT
    tokens = [
        json.loads(line)
        for line in (tmp_path / "tokens.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    gql_tokens = [
        t["gh_token"]
        for t in tokens
        if t["args"][:2] == ["api", "graphql"] and any("comments" in a for a in t["args"])
    ]
    comment_tokens = [t["gh_token"] for t in tokens if t["args"][:2] == ["issue", "comment"]]
    assert gql_tokens and all(tok == "tok-alert" for tok in gql_tokens)
    assert comment_tokens and all(tok == "tok-alert" for tok in comment_tokens)


def test_e2e_large_pr_pagination_and_rename_previous_filename_fallback(tmp_path: Path):
    """清单 4 & 5：≥100 文件分页第 2 页命中轴 1 + git mv 重命名 previous_filename 命中轴 1。"""
    # 清单 4：100 条普通文件触发 REST --paginate --slurp，第 2 页含高危路径
    hundred_ordinary = [
        {"path": f"backend/services/mod_{i}.py", "changeType": "MODIFIED"}
        for i in range(100)
    ]
    large_pr = _pr_row(201, ref="feat/large-201", files=hundred_ordinary)

    # 清单 5：重命名高危文件（新文件名普通，previous_filename 为高危文件）
    rename_pr = _pr_row(
        202,
        ref="refactor/rename-202",
        created_at="2026-12-24T01:05:00Z",
        files=[{"path": "backend/services/renamed_target.py", "changeType": "RENAMED"}],
    )

    result, calls, _ = _run_queue(
        tmp_path,
        {
            "pr_rows": [large_pr, rename_pr],
            "rest_files": {
                "201": [
                    [{"filename": "backend/services/a.py"}],
                    [{"filename": "backend/alembic/versions/20261224_x.py"}],
                ],
                "202": [
                    [
                        {
                            "filename": "backend/services/renamed_target.py",
                            "previous_filename": "backend/services/lease_manager.py",
                        }
                    ]
                ],
            },
            "gql_evidence": {
                "201": _gql_pr_response(commits=[_code_commit()], comments=[]),
                "202": _gql_pr_response(commits=[_code_commit()], comments=[]),
            },
        },
    )
    assert result.returncode == 0, result.stderr
    assert "pulls/201/files" in calls
    assert "pulls/202/files" in calls
    assert "Review gate blocked PR #201" in result.stdout
    assert "Review gate blocked PR #202" in result.stdout
    assert "No eligible PRs in auto-merge queue." in result.stdout


def test_e2e_over_50_comments_and_over_20_update_branch_commits_pagination(tmp_path: Path):
    """清单 18：超 50 历史评论不锁死 + 末 20 条全为自动 update-branch 时向前翻页定位代码提交。"""
    pr = _pr_row(
        201,
        ref="fix/busy-pr-201",
        files=[{"path": "tools/ops/wizard_cutover.sh", "changeType": "MODIFIED"}],
    )
    twenty_auto_merges = [
        _github_update_branch_commit(
            oid=f"{i:040x}",
            committed_date=f"2026-12-24T04:{i:02d}:00Z",
            branch="fix/busy-pr-201",
        )
        for i in range(1, 21)
    ]
    real_code = _code_commit(
        "deadbeef1234567890abcdef1234567890abcdef",
        committed_date="2026-12-24T01:00:00Z",
    )

    result, _, _ = _run_queue(
        tmp_path,
        {
            "pr_rows": [pr],
            "gql_evidence": {
                "201": _gql_pr_response(
                    head_oid=twenty_auto_merges[-1]["oid"],
                    commits=twenty_auto_merges,
                    commits_has_prev=True,
                    commits_start_cursor="cursor-page-1",
                    comments=[_comment("结论：通过", created_at="2026-12-24T02:00:00Z")],
                    comments_has_prev=True,
                )
            },
            "gql_commits_pages": {
                "201:cursor-page-1": {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "commits": {
                                    "pageInfo": {
                                        "hasPreviousPage": False,
                                        "startCursor": None,
                                    },
                                    "nodes": [{"commit": real_code}],
                                }
                            }
                        }
                    }
                }
            },
            "head_details": {"201": _all_green_head_detail("fix/busy-pr-201")},
        },
    )
    assert result.returncode == 0, result.stderr
    assert "Queue head: PR #201" in result.stdout


def test_e2e_blocked_pr_disables_automerge_and_patches_notice_by_database_id(tmp_path: Path):
    """清单 19：已误挂 auto-merge 的被拦截 PR 主动 --disable-auto，并按 databaseId PATCH 更新提示。"""
    pr = _pr_row(
        201,
        ref="fix/manifest-201",
        auto_merge=True,
        files=[{"path": "tool_manifest.json", "changeType": "MODIFIED"}],
    )
    stale_notice = _bot_notice_comment(
        "旧提示\n<!-- stp-review-gate-notice: head=000000000000 reason=missing-review -->",
        created_at="2026-12-24T00:30:00Z",
        db_id=777888,
    )
    result, calls, argv_calls = _run_queue(
        tmp_path,
        {
            "pr_rows": [pr],
            "gql_evidence": {
                "201": _gql_pr_response(
                    commits=[_code_commit("aaaa1111bbbb2222")],
                    comments=[stale_notice],
                )
            },
        },
    )
    assert result.returncode == 0, result.stderr
    assert "pr merge https://github.com/acme/widgets/pull/201 --disable-auto" in calls
    assert "api -X PATCH repos/acme/widgets/issues/comments/777888" in calls
    assert "--edit-last" not in calls
    assert "issue comment 201" not in calls
    assert not any(argv[:2] == ["issue", "create"] for argv in argv_calls)
    assert not any(argv[:2] == ["label", "create"] for argv in argv_calls)

    # 回环校验：若同指纹提示已存在，则零写入（既不 PATCH 也不新建）
    patch_body = None
    for argv in argv_calls:
        if "PATCH" in argv and "repos/acme/widgets/issues/comments/777888" in argv:
            for item in argv:
                if item.startswith("body="):
                    patch_body = item[len("body="):]
    assert patch_body is not None

    second_dir = tmp_path / "second"
    second_dir.mkdir()
    result2, calls2, _ = _run_queue(
        second_dir,
        {
            "pr_rows": [_pr_row(201, ref="fix/manifest-201", files=[{"path": "tool_manifest.json", "changeType": "MODIFIED"}])],
            "gql_evidence": {
                "201": _gql_pr_response(
                    commits=[_code_commit("aaaa1111bbbb2222")],
                    comments=[_bot_notice_comment(patch_body, db_id=777888)],
                )
            },
        },
    )
    assert result2.returncode == 0, result2.stderr
    assert "unchanged (fingerprint match)" in result2.stdout
    assert "PATCH" not in calls2
    assert "issue comment" not in calls2


def test_e2e_transient_api_error_preserves_order_and_never_comments(tmp_path: Path):
    """清单 20a：瞬时 API 失败严禁发评论；未挂 auto 跳过，已挂 auto 保序退出不踢飞真队首。"""
    # 情况 A：未挂 auto-merge 的高危 PR 遇 GraphQL 502 → 跳过不发评论，后车普通 PR 正常成队首
    dir_a = tmp_path / "no_auto"
    dir_a.mkdir()
    pr_a1 = _pr_row(
        201,
        ref="fix/csrf-201",
        auto_merge=False,
        created_at="2026-12-24T01:00:00Z",
        files=[{"path": "backend/api/middleware/csrf.py", "changeType": "MODIFIED"}],
    )
    pr_a2 = _pr_row(
        202,
        ref="fix/ordinary-202",
        auto_merge=False,
        created_at="2026-12-24T01:05:00Z",
    )
    res_a, calls_a, _ = _run_queue(
        dir_a,
        {
            "pr_rows": [pr_a1, pr_a2],
            "gql_fail_prs": ["201"],
            "head_details": {"202": _all_green_head_detail("fix/ordinary-202")},
        },
    )
    assert res_a.returncode == 0, res_a.stderr
    assert "Queue head: PR #202" in res_a.stdout
    assert "issue comment" not in calls_a
    assert "PATCH" not in calls_a

    # 情况 B：已挂 auto-merge 的队首遇 REST files 502 → 保序退出，不 --disable-auto、不让后车插队、不发评论
    dir_b = tmp_path / "has_auto"
    dir_b.mkdir()
    pr_b1 = _pr_row(
        201,
        ref="fix/head-201",
        auto_merge=True,
        created_at="2026-12-24T01:00:00Z",
        files=[{"path": "a.py", "changeType": "RENAMED"}],  # 触发 REST fallback
    )
    pr_b2 = _pr_row(
        202,
        ref="fix/behind-202",
        auto_merge=False,
        created_at="2026-12-24T01:05:00Z",
    )
    res_b, calls_b, _ = _run_queue(
        dir_b,
        {
            "pr_rows": [pr_b1, pr_b2],
            "files_fail_prs": ["201"],
        },
    )
    assert res_b.returncode == 0, res_b.stderr
    assert "preserve FIFO order" in res_b.stderr
    assert "--disable-auto" not in calls_b
    assert "--auto" not in calls_b
    assert "issue comment" not in calls_b
    assert "PATCH" not in calls_b


def test_e2e_missing_review_gate_script_fails_closed_preserving_order(tmp_path: Path):
    """清单 20b：pr_review_gate.py 缺失时 fail-closed 显性非零退出并建 ci/queue-blocked 告警。"""
    ordinary = _pr_row(201, ref="fix/ordinary-201")
    result, calls, argv_calls = _run_queue(
        tmp_path,
        {"pr_rows": [ordinary]},
        extra_env={"REVIEW_GATE_SCRIPT": str(tmp_path / "nonexistent_gate.py")},
    )
    assert result.returncode != 0
    assert "Review gate script missing" in result.stderr
    assert "--auto" not in calls
    assert "--disable-auto" not in calls
    assert "issue comment" not in calls
    assert any(argv[:2] == ["issue", "create"] for argv in argv_calls)


def test_owner_review_quoting_notice_marker_passes_and_never_patched(tmp_path: Path):
    """复核必改 #2a：OWNER 复核评论在反引号/代码块中引用 notice marker 正常通过，且绝不被选作 PATCH 目标。"""
    owner_pass_quoting_notice = _comment(
        "结论：通过\n\nA. 逐项核对：\n"
        "- 提示评论含 `<!-- stp-review-gate-notice: head=aaaa1111bbbb reason=missing-review -->` ✓\n"
        "```html\n<!-- stp-review-gate-notice: head=aaaa1111bbbb reason=missing-review -->\n```\n",
        created_at="2026-12-24T02:00:00Z",
        db_id=999999,
        author_association="OWNER",
    )
    assert gate.classify_review_comment(owner_pass_quoting_notice) == ("pass", None)
    assert gate.find_existing_notice([owner_pass_quoting_notice]) == (None, None)

    ev = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:scripts/ci/pr_review_gate.py"],
        code_commit=_code_commit("aaaa1111bbbb2222", committed_date="2026-12-24T01:00:00Z"),
        force_push_times=[],
        comments=[owner_pass_quoting_notice],
        fallback_head_sha="aaaa1111bbbb2222",
    )
    assert ev["decision"] == "allow"
    assert ev["existing_notice_id"] is None

    # OWNER 发出「结论：需修改」且正文中提及 notice marker → 拦截时必须新建提示，严禁 PATCH 覆写 OWNER 评论
    owner_reject_quoting_notice = _comment(
        "结论：需修改\n\n"
        "请核对 `<!-- stp-review-gate-notice: head=aaaa1111bbbb reason=missing-review -->` 格式。\n",
        created_at="2026-12-24T02:10:00Z",
        db_id=888888,
        author_association="OWNER",
    )
    pr = _pr_row(
        201,
        ref="fix/gate-201",
        files=[{"path": "scripts/ci/pr_review_gate.py", "changeType": "MODIFIED"}],
    )
    res, calls, _ = _run_queue(
        tmp_path,
        {
            "pr_rows": [pr],
            "gql_evidence": {
                "201": _gql_pr_response(
                    commits=[_code_commit("aaaa1111bbbb2222")],
                    comments=[owner_reject_quoting_notice],
                )
            },
        },
    )
    assert res.returncode == 0, res.stderr
    assert "Review gate blocked PR #201" in res.stdout
    assert "PATCH" not in calls
    assert "888888" not in calls
    assert "issue comment 201" in calls


def test_external_user_forged_notice_marker_cannot_hijack_patch_target():
    """复核必改 #2b：公开仓外部 User 伪造独立整行 notice marker，不得劫持 find_existing_notice。"""
    real_bot_notice = _bot_notice_comment(
        "真实 bot 提示\n<!-- stp-review-gate-notice: head=000000000000 reason=missing-review -->",
        created_at="2026-12-24T01:00:00Z",
        db_id=100,
    )
    forged_external = _comment(
        "伪造提示\n<!-- stp-review-gate-notice: head=aaaa1111bbbb reason=missing-review -->",
        created_at="2026-12-24T02:00:00Z",
        db_id=200,
        author_association="NONE",
        author={"__typename": "User", "login": "random-stranger"},
    )
    assert gate.is_gate_notice_comment(real_bot_notice) is True
    assert gate.is_gate_notice_comment(forged_external) is False
    assert gate.find_existing_notice([real_bot_notice, forged_external]) == (
        100,
        real_bot_notice["body"],
    )


def test_graphql_data_null_and_partial_errors_handled_as_api_error_fail_closed(tmp_path: Path):
    """复核必改 #1：GraphQL 返回 data: null 或局部 errors / timelineItems: null 不崩溃且不吞错。"""
    # 1. 纯函数校验：data=null、errors 非空均抛 ApiError（而非 AttributeError）
    with pytest.raises(gate.ApiError):
        gate.extract_graphql_pull_request(
            {"data": None, "errors": [{"message": "API rate limit exceeded"}]}, 201
        )
    with pytest.raises(gate.ApiError):
        gate.extract_graphql_pull_request(
            {
                "data": {"repository": {"pullRequest": {"headRefOid": "abc"}}},
                "errors": [{"message": "partial failure", "path": ["timelineItems"]}],
            },
            201,
        )

    # 2. 端到端：未挂 auto-merge 的 PR #201 遇 GraphQL data: null → 优雅转 api_error（不崩溃），
    #    不发评论，且不阻塞其后的普通 PR #202 入队
    dir_null = tmp_path / "data_null"
    dir_null.mkdir()
    pr1 = _pr_row(
        201,
        ref="fix/csrf-201",
        created_at="2026-12-24T01:00:00Z",
        files=[{"path": "backend/api/middleware/csrf.py", "changeType": "MODIFIED"}],
    )
    pr2 = _pr_row(
        202,
        ref="fix/ordinary-202",
        created_at="2026-12-24T01:05:00Z",
    )
    res1, calls1, _ = _run_queue(
        dir_null,
        {
            "pr_rows": [pr1, pr2],
            "gql_evidence": {
                "201": {"data": None, "errors": [{"message": "API rate limit exceeded"}]}
            },
            "head_details": {"202": _all_green_head_detail("fix/ordinary-202")},
        },
    )
    assert res1.returncode == 0, res1.stderr
    assert "Queue head: PR #202" in res1.stdout
    assert "Review gate transient API error on PR #201" in res1.stderr
    assert "issue comment" not in calls1

    # 3. 端到端：局部 errors（timelineItems=null 但评论已通过）→ 严禁静默绕过强推校验，必须转 api_error 拦截
    dir_partial = tmp_path / "partial_err"
    dir_partial.mkdir()
    partial_resp = _gql_pr_response(
        commits=[_code_commit("aaaa1111bbbb2222", committed_date="2026-12-24T01:00:00Z")],
        comments=[_comment("结论：通过", created_at="2026-12-24T02:00:00Z")],
    )
    partial_resp["data"]["repository"]["pullRequest"]["timelineItems"] = None
    partial_resp["errors"] = [
        {"message": "Something went wrong", "path": ["repository", "pullRequest", "timelineItems"]}
    ]
    res2, calls2, _ = _run_queue(
        dir_partial,
        {
            "pr_rows": [pr1],
            "gql_evidence": {"201": partial_resp},
        },
    )
    assert res2.returncode == 0, res2.stderr
    assert "No eligible PRs in auto-merge queue." in res2.stdout
    assert "Review gate transient API error on PR #201" in res2.stderr
    assert "--auto" not in calls2
    assert "issue comment" not in calls2


def test_workflows_contract_pin_main_and_checkout_review_gate():
    """验证两条队列 workflow 均检出 pr_review_gate.py，且 enable-auto-merge 固定 ref: main 与双层校验。"""
    enable_wf = yaml.safe_load(
        (_REPO_ROOT / ".github" / "workflows" / "enable-auto-merge.yml").read_text(
            encoding="utf-8"
        )
    )
    update_wf = yaml.safe_load(
        (_REPO_ROOT / ".github" / "workflows" / "pr-update-branch.yml").read_text(
            encoding="utf-8"
        )
    )

    # YAML 1.1 中 `on` 键会被 PyYAML 解析为布尔 True
    enable_on = enable_wf.get("on", enable_wf.get(True))
    assert set(enable_on["pull_request"]["types"]) >= {"labeled", "unlabeled", "edited"}
    assert set(enable_on["issue_comment"]["types"]) == {"created", "edited", "deleted"}

    job = enable_wf["jobs"]["reconcile-queue"]
    job_if = job["if"]
    assert "author_association" in job_if
    assert "github-actions[bot]" in job_if
    assert "github.event.action == 'edited'" in job_if
    assert "head.repo.full_name == github.repository" in job_if

    enable_checkout = job["steps"][0]["with"]
    assert enable_checkout["ref"] == "main"
    assert "scripts/ci/pr_review_gate.py" in enable_checkout["sparse-checkout"]

    update_checkout = update_wf["jobs"]["update-if-behind"]["steps"][0]["with"]
    assert update_checkout["ref"] == "main"
    assert "scripts/ci/pr_review_gate.py" in update_checkout["sparse-checkout"]

    # 校验 draft+review/verified 的 synchronize 可进 job，且 synchronize/ready_for_review 摘除位于 Reconcile 之前
    assert "review/verified" in job_if
    step_names = [s.get("name", "") for s in job["steps"]]
    revoke_idx = next(
        i for i, s in enumerate(job["steps"]) if "--revoke-verified-if-code-push" in str(s.get("run", ""))
    )
    reconcile_idx = next(
        i for i, s in enumerate(job["steps"]) if "pr-automerge-queue.sh" in str(s.get("run", ""))
    )
    assert revoke_idx < reconcile_idx, step_names
    revoke_if = str(job["steps"][revoke_idx].get("if", ""))
    assert "synchronize" in revoke_if and "ready_for_review" in revoke_if


# ── #4763 P1-17 闸门加固回归测试 ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        "scripts/run_gates.py",
        "docs/governance/transitions.json",
        "backend/core/security.py",
        "backend/api/routes/auth.py",
        "backend/core/database.py",
        "backend/services/admission_v2.py",
        "backend/services/trigger_v2.py",
        "backend/services/abort_v2.py",
    ],
)
def test_axis1_covers_ci_auth_db_and_v2_core_paths(path: str):
    """P1-17：CI、门禁总入口、过渡台账、鉴权、数据库引擎与 V2 核心状态机均纳入轴 1 高危路径。"""
    assert gate.match_high_risk_paths([path]) == [path]


def test_inline_backtick_quoted_markers_and_conclusions_do_not_pass_or_trigger():
    """P1-17：行内反引号引用的通过标记或结论示例不得误放行，也不得误触发轴 2。"""
    non_pass = [
        _comment("请复核后补发 `<!-- stp-review-pass -->` 放行"),
        _comment("请回复 `<!-- stp-review-pass: sha=abcdef1 -->`"),
        _comment("`结论：通过` 请在确认后另起一行发送"),
        _comment("- `结论：通过` 后即可合入"),
        _comment("确认无误后发 `结论: 通过` 即可"),
        _comment("若不通过请发 `结论：需修改`"),
    ]
    for c in non_pass:
        assert gate.classify_review_comment(c) == (None, None), c["body"]

    # PR body 行内反引号引用 stp-require-review 也不得误触发轴 2
    assert gate.evaluate_axis2_triggers("说明：可附 `<!-- stp-require-review -->` 标记", []) == []


def test_sha_bound_pass_accepts_trailing_github_update_branch_sha_but_rejects_newer_code(tmp_path: Path):
    """P1-17：开放 PR 经 GitHub update-branch 后，绑定同步 merge SHA 应放行；新代码提交仍判陈旧。"""
    code_c = _code_commit("aaaa1111bbbb2222cccc3333", committed_date="2026-12-24T01:00:00Z")
    auto_merge_c = _github_update_branch_commit(
        oid="999988887777666655554444",
        committed_date="2026-12-24T02:00:00Z",
        branch="fix/pr-201",
    )
    found_commit, trailing = gate.find_latest_code_commit_and_trailing_updates([code_c, auto_merge_c])
    assert found_commit == code_c
    assert trailing == [auto_merge_c["oid"]]

    # 复核者对着 PR 当前 head（update-branch SHA）写 sha=9999888 → 放行
    ev_ok = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:tool_manifest.json"],
        code_commit=found_commit,
        force_push_times=[],
        comments=[
            _comment("结论：通过\n<!-- stp-review-pass: sha=9999888 -->", created_at="2026-12-24T02:05:00Z")
        ],
        fallback_head_sha=auto_merge_c["oid"],
        trailing_update_shas=trailing,
    )
    assert ev_ok["decision"] == "allow"
    assert ev_ok["reason"] == "review-pass-sha"

    # 其后有人推送了新的真实代码提交 → 旧的 update-branch SHA 立即判 stale-review-sha
    newer_code = _code_commit("dddd4444eeee5555ffff6666", committed_date="2026-12-24T03:00:00Z")
    found2, trailing2 = gate.find_latest_code_commit_and_trailing_updates(
        [code_c, auto_merge_c, newer_code]
    )
    assert found2 == newer_code and trailing2 == []
    ev_stale = gate.evaluate_review_evidence(
        number=201,
        triggers=["path:tool_manifest.json"],
        code_commit=found2,
        force_push_times=[],
        comments=[
            _comment("结论：通过\n<!-- stp-review-pass: sha=9999888 -->", created_at="2026-12-24T02:05:00Z")
        ],
        fallback_head_sha=newer_code["oid"],
        trailing_update_shas=trailing2,
    )
    assert ev_stale["decision"] == "block"
    assert ev_stale["reason"] == "stale-review-sha"

    # E2E 验证 fetch_pr_evidence_graphql 自动传递 trailing_update_shas
    pr = _pr_row(
        201,
        ref="fix/pr-201",
        head_oid=auto_merge_c["oid"],
        files=[{"path": "tool_manifest.json", "changeType": "MODIFIED"}],
    )
    res, calls, _ = _run_queue(
        tmp_path,
        {
            "pr_rows": [pr],
            "gql_evidence": {
                "201": _gql_pr_response(
                    head_oid=auto_merge_c["oid"],
                    commits=[code_c, auto_merge_c],
                    comments=[
                        _comment(
                            "<!-- stp-review-pass: sha=9999888 -->",
                            created_at="2026-12-24T02:05:00Z",
                        )
                    ],
                )
            },
            "head_details": {"201": _all_green_head_detail("fix/pr-201", auto_merge_c["oid"])},
        },
    )
    assert res.returncode == 0, res.stderr
    assert "Queue head: PR #201" in res.stdout
    assert "--auto --merge" in calls


def test_e2e_disable_auto_failure_aborts_to_prevent_dual_queue_heads(tmp_path: Path):
    """P1-17：被拦截 PR 的 --disable-auto 失败时必须立即中止，严禁顺延开启下一 PR 的 auto-merge。"""
    pr_blocked = _pr_row(
        201,
        ref="fix/csrf-201",
        auto_merge=True,
        created_at="2026-12-24T01:00:00Z",
        files=[{"path": "backend/api/middleware/csrf.py", "changeType": "MODIFIED"}],
    )
    pr_next = _pr_row(
        202,
        ref="fix/ordinary-202",
        auto_merge=False,
        created_at="2026-12-24T01:05:00Z",
    )
    res, calls, _ = _run_queue(
        tmp_path,
        {
            "pr_rows": [pr_blocked, pr_next],
            "disable_auto_fail": True,
            "gql_evidence": {"201": _gql_pr_response(commits=[_code_commit()], comments=[])},
            "head_details": {"202": _all_green_head_detail("fix/ordinary-202")},
        },
    )
    assert res.returncode != 0
    assert "prevent dual queue heads" in res.stderr
    assert "--disable-auto" in calls
    assert "--auto --merge" not in calls


def test_e2e_waiting_queue_disable_auto_failure_aborts_before_enabling_head(tmp_path: Path):
    """P1-17 R1：等待队列非队首 PR 的 --disable-auto 失败时必须先中止并发告警，绝不给新队首挂 auto-merge。"""
    pr_older = _pr_row(
        199,
        ref="fix/older-199",
        auto_merge=False,
        created_at="2026-12-24T00:30:00Z",
    )
    pr_waiting_auto = _pr_row(
        202,
        ref="fix/waiting-202",
        auto_merge=True,
        created_at="2026-12-24T01:05:00Z",
    )
    res, calls, argv_calls = _run_queue(
        tmp_path,
        {
            "pr_rows": [pr_older, pr_waiting_auto],
            "disable_auto_fail": True,
            "head_details": {"199": _all_green_head_detail("fix/older-199")},
        },
    )
    assert res.returncode != 0
    assert "prevent dual queue heads" in res.stderr
    assert "--disable-auto" in calls
    assert "--auto --merge" not in calls
    assert any(argv[:2] == ["issue", "create"] for argv in argv_calls)


def test_revoke_verified_on_real_code_push_but_keeps_on_github_update_branch(monkeypatch):
    """P1-17 R1：真实代码推送/draft 推送后摘除；GitHub update-branch 或标签更新于代码时保留；异常/空提交 fail-closed。"""
    real_c = _code_commit("aaaa1111bbbb2222", committed_date="2026-12-24T03:00:00Z")
    auto_c = _github_update_branch_commit(oid="9999888877776666", committed_date="2026-12-24T04:00:00Z")
    assert gate.should_revoke_verified_on_head_commit(real_c) is True
    assert gate.should_revoke_verified_on_head_commit(auto_c) is False
    assert gate.should_revoke_verified_on_head_commit(None) is True

    cmds_seen: list[list[str]] = []

    def _make_runner(commits_list, timeline_nodes=None, *, gql_rc=0, edit_rc=0):
        def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            cmds_seen.append(cmd)
            if cmd[:3] == ["gh", "api", "graphql"]:
                if gql_rc != 0:
                    return subprocess.CompletedProcess(cmd, gql_rc, "", "HTTP 502 Bad Gateway")
                payload = {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "commits": {"nodes": [{"commit": c} for c in commits_list]},
                                "timelineItems": {"nodes": timeline_nodes or []},
                            }
                        }
                    }
                }
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            return subprocess.CompletedProcess(cmd, edit_rc, "", "perm denied" if edit_rc else "")
        return _runner

    # 1. 新真实代码推送（labeled 02:00 < commit 03:00，覆盖 draft→push→ready）→ revoked
    stale_label = [{"__typename": "LabeledEvent", "createdAt": "2026-12-24T02:00:00Z", "label": {"name": "review/verified"}}]
    assert gate.revoke_verified_if_code_push(_REPO, 201, runner=_make_runner([real_c], stale_label)) == "revoked"
    assert any(c[:4] == ["gh", "pr", "edit", "201"] and "--remove-label" in c for c in cmds_seen)

    # 2. 标签晚于最新代码提交（labeled 03:30 >= commit 03:00，覆盖 draft 已审转 ready 与自动 update-branch）→ kept-fresh-verified
    cmds_seen.clear()
    fresh_label = [{"__typename": "LabeledEvent", "createdAt": "2026-12-24T03:30:00Z", "label": {"name": "review/verified"}}]
    assert gate.revoke_verified_if_code_push(_REPO, 201, runner=_make_runner([real_c, auto_c], fresh_label)) == "kept-fresh-verified"
    assert not any(c[:3] == ["gh", "pr", "edit"] for c in cmds_seen)

    # 3. 无 LabeledEvent 记录但顶部为自动 update-branch → kept-update-branch
    cmds_seen.clear()
    assert gate.revoke_verified_if_code_push(_REPO, 201, runner=_make_runner([auto_c], [])) == "kept-update-branch"
    assert not any(c[:3] == ["gh", "pr", "edit"] for c in cmds_seen)

    # 4. 空 commits.nodes → 必须抛 ApiError（fail-closed）
    with pytest.raises(gate.ApiError):
        gate.revoke_verified_if_code_push(_REPO, 201, runner=_make_runner([], []))

    # 5. CLI 在 ApiError（GraphQL 502 / gh pr edit 失败）时必须返回非零（阻断后续 reconcile）
    monkeypatch.setenv("STP_REVIEW_GATE_RETRY_SLEEP", "0")
    monkeypatch.setattr(gate, "revoke_verified_if_code_push", lambda *_a, **_kw: (_ for _ in ()).throw(gate.ApiError("502")))
    assert gate.main(["--repo", _REPO, "--revoke-verified-if-code-push", "201"]) == 1

