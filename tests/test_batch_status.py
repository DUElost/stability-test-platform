"""tools/dev/batch_status.py 离线红绿全矩阵测试（零网络依赖）。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.dev import batch_status  # noqa: E402
from tools.dev.queue_head_telemetry import FALLBACK_REQUIRED  # noqa: E402


def _make_pr(
    number: int,
    *,
    title: str,
    state: str = "OPEN",
    is_draft: bool = True,
    body: str = "Refs #5000",
    files: list[str] | None = None,
    labels: list[str] | None = None,
    commits: list[dict] | None = None,
    comments: list[dict] | None = None,
    force_pushes: list[str] | None = None,
    ci_conclusions: dict[str, str] | None = None,
    rollup_state: str = "SUCCESS",
    merged_at: str | None = None,
    updated_at: str = "2026-12-28T01:00:00Z",
    repo: str = "DUElost/stability-test-platform",
) -> dict:
    commit_nodes = [
        {"commit": c}
        for c in (
            commits
            if commits is not None
            else [
                {
                    "oid": f"{number:07d}abcdef",
                    "committedDate": "2026-12-27T10:00:00Z",
                    "pushedDate": "2026-12-27T10:00:00Z",
                    "messageHeadline": f"impl #{number}",
                    "parents": {"totalCount": 1},
                    "committer": {"email": "dev@example.invalid"},
                    "signature": None,
                }
            ]
        )
    ]
    ctx_nodes = []
    if ci_conclusions is not None:
        for name, val in ci_conclusions.items():
            if val == "PENDING":
                ctx_nodes.append(
                    {
                        "__typename": "CheckRun",
                        "name": name,
                        "status": "IN_PROGRESS",
                        "conclusion": None,
                    }
                )
            else:
                ctx_nodes.append(
                    {
                        "__typename": "CheckRun",
                        "name": name,
                        "status": "COMPLETED",
                        "conclusion": val,
                    }
                )
    else:
        for name in FALLBACK_REQUIRED:
            ctx_nodes.append(
                {
                    "__typename": "CheckRun",
                    "name": name,
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                }
            )
    return {
        "__typename": "PullRequest",
        "number": number,
        "title": title,
        "state": state,
        "isDraft": is_draft,
        "url": f"https://github.com/{repo}/pull/{number}",
        "createdAt": "2026-12-27T00:00:00Z",
        "updatedAt": updated_at,
        "mergedAt": merged_at,
        "headRefOid": commit_nodes[-1]["commit"]["oid"] if commit_nodes else "0000000",
        "body": body,
        "repository": {"nameWithOwner": repo},
        "autoMergeRequest": None,
        "labels": {"nodes": [{"name": lb} for lb in (labels or [])]},
        "files": {"nodes": [{"path": p} for p in (files or ["backend/services/a.py"])]},
        "commits": {"nodes": commit_nodes},
        "latestCommit": {
            "nodes": [
                {
                    "commit": {
                        "statusCheckRollup": {
                            "state": rollup_state,
                            "contexts": {"nodes": ctx_nodes},
                        }
                    }
                }
            ]
        },
        "timelineItems": {
            "nodes": [
                {"__typename": "HeadRefForcePushedEvent", "createdAt": ts}
                for ts in (force_pushes or [])
            ]
        },
        "comments": {"nodes": comments or []},
    }


def _comment(
    body: str,
    *,
    created_at: str = "2026-12-27T12:00:00Z",
    db_id: int = 1,
    assoc: str = "OWNER",
    login: str = "DUElost",
    typename: str = "User",
) -> dict:
    return {
        "databaseId": db_id,
        "createdAt": created_at,
        "authorAssociation": assoc,
        "author": {"__typename": typename, "login": login},
        "body": body,
    }


class TestCarrierAndUnitExtraction:
    @pytest.mark.parametrize(
        ("title", "expected", "code"),
        [
            ("批次 V2-S5（Track B）：无前端 Agent 触发", True, "V2-S5"),
            ("批次 V2-Runtime-Bridge（Track A）：长稳", True, "V2-Runtime-Bridge"),
            ("批次 B21：展锐接入", True, "B21"),
            ("[批次 V2-S5] U4：外部 Skill", False, None),
            ("[批次 B18] U0：ADR 修订", False, None),
            ("fix(#4622): review gate", False, None),
        ],
    )
    def test_carrier_issue_detection(
        self, title: str, expected: bool, code: str | None
    ) -> None:
        assert batch_status.is_batch_carrier_issue(title) is expected
        assert batch_status.extract_batch_code(title) == code

    @pytest.mark.parametrize(
        ("title", "unit"),
        [
            ("fix(#4624 U3): isolate slow commands", "U3"),
            ("feat(#4576 U0): revise ADR-0078", "U0"),
            ("feat(dedup): dual-platform (B21-U3/U4)", "U3/U4"),
            ("feat(v2-s5): snapshot compat (V2-S5-U1a)", "U1a"),
            ("fix(#4263 u1): lowercase unit normalized", "U1"),
            ("fix(v2): rb-u2 bridge", "RB-U2"),
            ("fix(agent): misc cleanup without unit code", "-"),
        ],
    )
    def test_unit_label_extraction(self, title: str, unit: str) -> None:
        assert batch_status.extract_unit_label(title) == unit


class TestReviewAndCiEvaluation:
    def test_web_flow_update_branch_does_not_stale_pass(self) -> None:
        pr = _make_pr(
            6001,
            title="fix(#5000 U1): pass survives update-branch",
            is_draft=True,
            commits=[
                {
                    "oid": "1111111aaaaaaaa",
                    "committedDate": "2026-12-27T10:00:00Z",
                    "pushedDate": "2026-12-27T10:00:00Z",
                    "messageHeadline": "real code",
                    "parents": {"totalCount": 1},
                    "committer": {"email": "dev@example.invalid"},
                    "signature": None,
                },
                {
                    "oid": "9999999ffffffff",
                    "committedDate": "2026-12-27T15:00:00Z",
                    "pushedDate": None,
                    "messageHeadline": "Merge branch 'main' into fix/u1",
                    "parents": {"totalCount": 2},
                    "committer": {"email": "noreply@github.com"},
                    "signature": {
                        "isValid": True,
                        "wasSignedByGitHub": True,
                        "signer": {"login": "web-flow"},
                    },
                },
            ],
            comments=[_comment("结论：通过\nA. OK", created_at="2026-12-27T12:00:00Z")],
        )
        info = batch_status.evaluate_pr_review_status(pr)
        assert info["review_state"] == "PASSED"

    def test_untrusted_author_and_return_to_planner_vs_needs_changes(self) -> None:
        # 外部 NONE 账号评论不得算通过
        pr_untrusted = _make_pr(
            6002,
            title="fix(#5000 U2): untrusted comment",
            comments=[_comment("结论：通过", assoc="NONE", login="stranger")],
        )
        assert batch_status.evaluate_pr_review_status(pr_untrusted)["review_state"] == "NONE"

        # 退回规划者
        pr_return = _make_pr(
            6003,
            title="fix(#5000 U3): return to planner",
            comments=[_comment("结论：退回规划者\nB. 缺口在方案外", db_id=1)],
        )
        assert (
            batch_status.evaluate_pr_review_status(pr_return)["review_state"]
            == "RETURN_TO_PLANNER"
        )

        # 通过后翻红为需修改
        pr_flip_reject = _make_pr(
            6004,
            title="fix(#5000 U4): flipped to needs changes",
            comments=[
                _comment("结论：通过", created_at="2026-12-27T11:00:00Z", db_id=1),
                _comment("结论：需修改\n新增回归", created_at="2026-12-27T12:00:00Z", db_id=2),
            ],
        )
        assert (
            batch_status.evaluate_pr_review_status(pr_flip_reject)["review_state"]
            == "CHANGES_REQUESTED"
        )

        # 新 commit 覆盖旧通过 → STALE
        pr_stale = _make_pr(
            6005,
            title="fix(#5000 U5): stale review after new commit",
            comments=[_comment("结论：通过", created_at="2026-12-27T09:00:00Z", db_id=1)],
        )
        assert batch_status.evaluate_pr_review_status(pr_stale)["review_state"] == "STALE"

        # review/verified 标签直放
        pr_label = _make_pr(
            6006,
            title="fix(#5000 U6): label verified",
            labels=["review/verified"],
            comments=[],
        )
        assert batch_status.evaluate_pr_review_status(pr_label)["review_state"] == "PASSED_LABEL"

    def test_ci_evaluation_treats_neutral_as_green_and_flags_failed_or_pending(self) -> None:
        conclusions_neutral = {name: "SUCCESS" for name in FALLBACK_REQUIRED}
        conclusions_neutral["CodeQL"] = "NEUTRAL"
        pr_ok = _make_pr(6010, title="fix(#5000 U1): ok", ci_conclusions=conclusions_neutral)
        ci_ok = batch_status.evaluate_pr_ci(
            pr_ok["latestCommit"]["nodes"][0]["commit"]["statusCheckRollup"]
        )
        assert ci_ok["status"] == "GREEN"

        conclusions_fail = {name: "SUCCESS" for name in FALLBACK_REQUIRED}
        conclusions_fail["lint"] = "FAILURE"
        pr_fail = _make_pr(
            6011, title="fix(#5000 U2): fail", ci_conclusions=conclusions_fail, rollup_state="FAILURE"
        )
        ci_fail = batch_status.evaluate_pr_ci(
            pr_fail["latestCommit"]["nodes"][0]["commit"]["statusCheckRollup"]
        )
        assert ci_fail["status"] == "FAILED"
        assert ci_fail["failed"] == ["lint"]

        conclusions_pend = {name: "SUCCESS" for name in FALLBACK_REQUIRED}
        conclusions_pend["pr-agent-tests"] = "PENDING"
        pr_pend = _make_pr(
            6012, title="fix(#5000 U3): pend", ci_conclusions=conclusions_pend, rollup_state="PENDING"
        )
        ci_pend = batch_status.evaluate_pr_ci(
            pr_pend["latestCommit"]["nodes"][0]["commit"]["statusCheckRollup"]
        )
        assert ci_pend["status"] == "PENDING"


class TestBatchAlertsAndRendering:
    def test_all_prs_merged_still_open_and_stale_batch(self) -> None:
        now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
        issue = {
            "number": 5100,
            "title": "批次 B88：已全部合入却忘关单",
            "state": "OPEN",
            "url": "https://example.invalid/issues/5100",
            "createdAt": "2026-12-01T00:00:00Z",
            "updatedAt": "2026-12-10T00:00:00Z",
            "body": "| 单元 | 说明 |\n|---|---|\n| **U1** | done |\n",
            "comments": {"nodes": []},
            "timelineItems": {
                "nodes": [
                    {
                        "source": _make_pr(
                            5101,
                            title="fix(#5100 U1): done",
                            state="MERGED",
                            is_draft=False,
                            body="Refs #5100",
                            merged_at="2026-12-10T00:00:00Z",
                            updated_at="2026-12-10T00:00:00Z",
                            comments=[_comment("结论：通过", created_at="2026-12-10T00:00:00Z")],
                        )
                    },
                    {
                        # 外部顺带提及的 PR 不应混入 unit_prs
                        "source": _make_pr(
                            5199,
                            title="docs: mention #5100 in passing",
                            state="OPEN",
                            is_draft=False,
                            body="顺带提一下 #5100 的背景",
                            updated_at="2026-12-28T00:00:00Z",
                            comments=[],
                        )
                    },
                ]
            },
        }
        rep = batch_status.analyze_batch_payload(
            issue, repo_full_name="DUElost/stability-test-platform", now=now, stale_days=7
        )
        assert [p["number"] for p in rep["unit_prs"]] == [5101]
        assert [p["number"] for p in rep["related_prs"]] == [5199]
        assert "ALL_PRS_MERGED_STILL_OPEN" in rep["batch_alerts"]
        assert "STALE_BATCH" in rep["batch_alerts"]
        assert rep["unit_prs"][0]["alerts"] == []

        rendered_default = batch_status.render_batch_report(rep)
        assert "已折叠" in rendered_default and "#5199" not in rendered_default
        rendered_expanded = batch_status.render_batch_report(rep, include_related=True)
        assert "#5199" in rendered_expanded

    def test_open_non_draft_high_risk_pr_triggers_unreviewed_ready(self) -> None:
        now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
        issue = {
            "number": 5200,
            "title": "批次 B77：拦截未复核非 draft PR",
            "state": "OPEN",
            "url": "https://example.invalid/issues/5200",
            "createdAt": "2026-12-27T00:00:00Z",
            "updatedAt": "2026-12-28T00:00:00Z",
            "body": "",
            "comments": {"nodes": []},
            "timelineItems": {
                "nodes": [
                    {
                        "source": _make_pr(
                            5201,
                            title="fix(#5200 U1): non-draft without review",
                            state="OPEN",
                            is_draft=False,
                            body="Refs #5200\n合入前复核：必须",
                            files=["tool_manifest.json"],
                            comments=[],
                        )
                    }
                ]
            },
        }
        rep = batch_status.analyze_batch_payload(
            issue, repo_full_name="DUElost/stability-test-platform", now=now, stale_days=7
        )
        p = rep["unit_prs"][0]
        assert p["gate_required"] is True
        assert "UNREVIEWED_READY" in p["alerts"]

    def test_merged_with_rejection_triggers_distinct_alert(self) -> None:
        now = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
        issue = {
            "number": 5210,
            "title": "批次 B76：否决态直合告警",
            "state": "OPEN",
            "url": "https://example.invalid/issues/5210",
            "createdAt": "2026-12-27T00:00:00Z",
            "updatedAt": "2026-12-28T00:00:00Z",
            "body": "",
            "comments": {"nodes": []},
            "timelineItems": {
                "nodes": [
                    {
                        "source": _make_pr(
                            5211,
                            title="fix(#5210 U9): merged despite changes requested",
                            state="MERGED",
                            is_draft=False,
                            body="Refs #5210",
                            merged_at="2026-12-27T15:00:00Z",
                            comments=[
                                _comment("结论：需修改\nA. 还有缺口", created_at="2026-12-27T12:00:00Z")
                            ],
                        )
                    }
                ]
            },
        }
        rep = batch_status.analyze_batch_payload(
            issue, repo_full_name="DUElost/stability-test-platform", now=now, stale_days=7
        )
        assert rep["unit_prs"][0]["alerts"] == ["MERGED_WITH_REJECTION"]
        assert "否决态直合" in batch_status.render_batch_report(rep)

    def test_merged_pr_post_merge_comment_and_web_flow_sha_regression_matrix(self) -> None:
        now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
        web_flow_commits = [
            {
                "oid": "eb25563a72000000000000000000000000000000",
                "committedDate": "2026-12-28T02:31:38Z",
                "pushedDate": "2026-12-28T02:31:38Z",
                "messageHeadline": "impl rb-u2",
                "parents": {"totalCount": 1},
                "committer": {"email": "dev@example.invalid"},
                "signature": None,
            },
            {
                "oid": "be85b7d1dcff0731ba6df4e53ab7ced849b426ce",
                "committedDate": "2026-12-28T07:44:40Z",
                "pushedDate": None,
                "messageHeadline": "Merge branch 'main' into fix/v2-rb-u2",
                "parents": {"totalCount": 2},
                "committer": {"email": "noreply@github.com"},
                "signature": {
                    "isValid": True,
                    "wasSignedByGitHub": True,
                    "signer": {"login": "web-flow"},
                },
            },
        ]

        # 1. #4701 实网形态：合入前已通过(eb25563a72)，合入后补发评论绑 web-flow SHA(be85b7d1dc) → PASSED 零告警
        pr_4701 = _make_pr(
            4701,
            title="fix(v2-runtime): compat (V2-RB-U2)",
            state="MERGED",
            is_draft=False,
            body="Part of #4682\n合入前复核：必须",
            files=["backend/services/device_return.py"],
            commits=web_flow_commits,
            merged_at="2026-12-28T07:52:55Z",
            comments=[
                _comment(
                    "结论：通过\n<!-- stp-review-pass: sha=eb25563a72 -->",
                    created_at="2026-12-28T07:28:02Z",
                    db_id=1,
                ),
                _comment(
                    "结论：通过\n<!-- stp-review-pass: sha=be85b7d1dcff0731ba6df4e53ab7ced849b426ce -->",
                    created_at="2026-12-28T08:34:41Z",
                    db_id=2,
                ),
            ],
        )
        info_4701 = batch_status.evaluate_pr_review_status(pr_4701)
        assert info_4701["review_state"] == "PASSED"
        assert info_4701["reason"] == "review-pass-before-merge"

        # 2. 合入后激活前补做复核，绑定末尾 web-flow 合并提交 SHA（无新代码提交）→ PASSED
        pr_post_only = _make_pr(
            4708,
            title="fix(#5000 U2): post-merge review bound to web-flow head",
            state="MERGED",
            is_draft=False,
            body="Refs #5000\n合入前复核：必须",
            commits=web_flow_commits,
            merged_at="2026-12-28T07:52:55Z",
            comments=[
                _comment(
                    "结论：通过\n<!-- stp-review-pass: sha=be85b7d1dc -->",
                    created_at="2026-12-28T08:34:41Z",
                    db_id=1,
                ),
            ],
        )
        info_post = batch_status.evaluate_pr_review_status(pr_post_only)
        assert info_post["review_state"] == "PASSED"
        assert info_post["reason"] == "review-pass-merge-head-sha"

        # 3. 合入前确有未审新代码提交 → 仍判 STALE，不得漏报
        pr_true_stale = _make_pr(
            4709,
            title="fix(#5000 U3): unreviewed new code commit before merge",
            state="MERGED",
            is_draft=False,
            body="Refs #5000\n合入前复核：必须",
            commits=[
                {
                    "oid": "1111111aaaaaaaa",
                    "committedDate": "2026-12-28T01:00:00Z",
                    "pushedDate": "2026-12-28T01:00:00Z",
                    "messageHeadline": "initial",
                    "parents": {"totalCount": 1},
                    "committer": {"email": "dev@example.invalid"},
                    "signature": None,
                },
                {
                    "oid": "2222222bbbbbbbb",
                    "committedDate": "2026-12-28T03:00:00Z",
                    "pushedDate": "2026-12-28T03:00:00Z",
                    "messageHeadline": "unreviewed extra code change",
                    "parents": {"totalCount": 1},
                    "committer": {"email": "dev@example.invalid"},
                    "signature": None,
                },
            ],
            merged_at="2026-12-28T04:00:00Z",
            comments=[
                _comment(
                    "结论：通过\n<!-- stp-review-pass: sha=1111111 -->",
                    created_at="2026-12-28T02:00:00Z",
                    db_id=1,
                ),
            ],
        )
        assert batch_status.evaluate_pr_review_status(pr_true_stale)["review_state"] == "STALE"

        # 4. 合入前通过但合入后发现问题翻红「结论：需修改」→ 必须保留 MERGED_WITH_REJECTION，绝不吞掉
        pr_post_reject = _make_pr(
            4710,
            title="fix(#5000 U4): post-merge rejection must remain visible",
            state="MERGED",
            is_draft=False,
            body="Refs #5000\n合入前复核：必须",
            commits=web_flow_commits,
            merged_at="2026-12-28T07:52:55Z",
            comments=[
                _comment(
                    "结论：通过\n<!-- stp-review-pass: sha=eb25563a72 -->",
                    created_at="2026-12-28T07:28:02Z",
                    db_id=1,
                ),
                _comment(
                    "结论：需修改\n合入后复核发现回归",
                    created_at="2026-12-28T08:40:00Z",
                    db_id=2,
                ),
            ],
        )
        issue = {
            "number": 5000,
            "title": "批次 B75：事后翻红保护",
            "state": "OPEN",
            "url": "https://example.invalid/issues/5000",
            "createdAt": "2026-12-28T00:00:00Z",
            "updatedAt": "2026-12-28T09:00:00Z",
            "body": "",
            "comments": {"nodes": []},
            "timelineItems": {"nodes": [{"source": pr_post_reject}]},
        }
        rep = batch_status.analyze_batch_payload(
            issue, repo_full_name="DUElost/stability-test-platform", now=now, stale_days=7
        )
        assert rep["unit_prs"][0]["review_state"] == "CHANGES_REQUESTED"
        assert rep["unit_prs"][0]["alerts"] == ["MERGED_WITH_REJECTION"]

        # 5. OPEN PR 经 GitHub update-branch 后绑定尾随 web-flow SHA → 与 pr_review_gate 一致判 PASSED
        pr_open_wf = _make_pr(
            4711,
            title="fix(#5000 U5): open PR with trailing update-branch SHA",
            state="OPEN",
            is_draft=False,
            body="Refs #5000\n合入前复核：必须",
            commits=web_flow_commits,
            comments=[
                _comment(
                    "结论：通过\n<!-- stp-review-pass: sha=be85b7d1dc -->",
                    created_at="2026-12-28T07:50:00Z",
                    db_id=1,
                )
            ],
        )
        res_open = batch_status.evaluate_pr_review_status(pr_open_wf)
        assert res_open["review_state"] == "PASSED"
        assert res_open["reason"] == "review-pass-sha"

    def test_self_test_cli_succeeds_offline(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "dev" / "batch_status.py"), "--self-test"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert "[OK] batch_status self-test 通过" in proc.stdout
