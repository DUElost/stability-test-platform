"""#3572 观察期收口：PR 侧信息性全量后端测试退役与防回潮守卫。

背景：
- 2026-10-01（#3572）为采集 PR 路径上的 flake 率，在 `ci.yml` 新增了非阻塞的
  `pr-backend-tests-informational`（`backend-test` 的 PR 侧副本）；
- 2026-12-02 Owner 关闭 #3572，裁定全量后端测试不转 required（见
  `docs/governance/out-of-scope.md`）；
- 2027-01-02 复盘近 60 个已合入 PR（#4670–#4780）：该 job 中位耗时 39.0m（p90 53.1m、
  最长 68.3m），20%（12/60）因已知 flake 失败，且 93.3%（56/60）在 PR 已合入后才跑完，
  同时延迟并误阻 `workflow_run` 链的 `pr-update-branch.yml`；
- 遂从 PR 路径退役 `pr-backend-tests-informational`，全量 `backend/tests/` 统一留在夜间
  `main-ci-backstop` 与手工 `workflow_dispatch` 的 `backend-test` job 中。

本守卫钉住三件事（防回潮）：
1. `pr-backend-tests-informational` 不得重新出现在 `ci.yml`；
2. 任何 PR 可达 job 都不得执行全量 `python -m pytest backend/tests/`（PR 侧只允许在
   `pr-migrate-empty-db` 中跑定点并发回归与静态守卫）；
3. 全量 `backend-test` 仍在非 PR 路径（`workflow_dispatch`）运行，且不在 PR required 基线内。
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests import ci_workflow_probe as probe

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CI = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_RETIRED_JOB = "pr-backend-tests-informational"

# main 分支保护的 required 集合（`gh api .../branches/main/protection` 实测）。
_REQUIRED_BASELINE = {
    "lint", "CodeQL", "pr-typecheck", "pr-compileall",
    "pr-agent-tests", "pr-migrate-empty-db",
}


@pytest.fixture(scope="module")
def ci() -> dict:
    return yaml.safe_load(_CI.read_text(encoding="utf-8"))


def test_informational_job_is_retired_from_ci(ci: dict):
    """观察期已结束：pr-backend-tests-informational 不得再存在于 ci.yml。"""
    assert _RETIRED_JOB not in ci["jobs"], (
        f"{_RETIRED_JOB} 已于 2027-01-02 退役（见 docs/notes/process/"
        "2027-01-02-ci-retire-info-backend-and-parallelize-pr-agent-tests.md），"
        "请勿在 PR 路径重加全量后端测试副本"
    )


def test_no_pr_reachable_job_runs_full_backend_tests(ci: dict):
    """任何 pull_request 可达 job 不得执行全量 `pytest backend/tests/`。"""
    offenders = [
        (job_name, step.get("name"))
        for job_name, _idx, step in probe.steps_running(
            "backend/tests/", only_pr=True, jobs=ci["jobs"]
        )
        # `backend/tests/foo.py` 是定向回归/静态守卫；目录根 `backend/tests/`（后接空白或行尾）才是全量。
        if any(
            tok.rstrip("/") == "backend/tests"
            for tok in probe.code_text(step).split()
        )
    ]
    assert offenders == [], (
        f"PR 路径出现全量 backend/tests/ 调用：{offenders}——全量后端测试归夜间 "
        "main-ci-backstop 与手工 workflow_dispatch（docs/governance/out-of-scope.md）"
    )


def test_nightly_backend_test_still_runs_full_suite(ci: dict):
    """退役 PR 副本不得影响夜间全量 `nightly-backend-tests` 与 `backend-test` 聚合门禁。"""
    job = ci["jobs"]["nightly-backend-tests"]
    assert job.get("if") == "github.event_name != 'pull_request'"
    run_steps = [s for s in job["steps"] if s.get("name") == "Run backend tests"]
    assert run_steps, "nightly-backend-tests 缺少 Run backend tests 步骤"
    assert "python -m pytest backend/tests/" in probe.code_text(run_steps[0])
    agg = ci["jobs"]["backend-test"]
    assert "!cancelled()" in str(agg.get("if") or "")
    assert "nightly-backend-tests" in (agg.get("needs") or [])


def test_full_backend_tests_are_not_in_required_baseline():
    """required 基线不得包含全量后端测试或已退役的信息性 job。"""
    assert _RETIRED_JOB not in _REQUIRED_BASELINE
    assert "backend-test" not in _REQUIRED_BASELINE
