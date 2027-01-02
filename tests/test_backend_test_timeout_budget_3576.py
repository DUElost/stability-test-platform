"""#3576（2027-01-02 更新为并行分片拓扑）：夜间全量测试各并行 job 必须显式配置合理超时，
且 `backend-test` 聚合门禁以 fail-closed 方式依赖全部 4 组夜间子作业。

实测背景：
- 拆分前单 runner monolith `backend-test` 串行耗时 56–71 min（`backend/tests` 44–51m、
  `agent` 4.5m、`tests/` 13m、`go` 1m），逼近 90m 上限；
- 拆分后复用 `scripts/ci/pytest_shard.py`：`nightly-backend-tests`（4 路分片，单分片约 12–15m）、
  `nightly-agent-tests`（~4.5m）、`nightly-repo-tests`（2 路分片，单分片约 6–7m）、
  `nightly-go-tests`（~1m），各自保留 3 倍左右抖动余量。
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CI = _REPO_ROOT / ".github" / "workflows" / "ci.yml"

_WORKER_MIN_TIMEOUTS = {
    "nightly-backend-tests": 30,
    "nightly-agent-tests": 15,
    "nightly-repo-tests": 20,
    "nightly-go-tests": 10,
}


@pytest.fixture(scope="module")
def ci() -> dict:
    return yaml.safe_load(_CI.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("job_name", "min_minutes"), sorted(_WORKER_MIN_TIMEOUTS.items()))
def test_nightly_worker_timeout_has_jitter_headroom(ci: dict, job_name: str, min_minutes: int):
    t = ci["jobs"][job_name].get("timeout-minutes")
    assert isinstance(t, int), f"{job_name} 未设整数 timeout，实际 {t!r}"
    assert t >= min_minutes, (
        f"{job_name} timeout={t}min 低于最小安全余量 {min_minutes}min"
    )


def test_nightly_workers_declare_expected_test_steps(ci: dict):
    expected = {
        "nightly-backend-tests": "Run backend tests",
        "nightly-agent-tests": "Run agent tests",
        "nightly-repo-tests": "Run repo-level tests",
        "nightly-go-tests": "Run Go agent tests (ADR-0075)",
    }
    for job_name, step_name in expected.items():
        names = {s.get("name") for s in ci["jobs"][job_name]["steps"]}
        assert step_name in names, f"{job_name} 少了步骤 {step_name}"


def test_other_jobs_timeout_untouched(ci: dict):
    """只动夜间后端测试拓扑：另两个全量 job 的超时不该被顺带改。"""
    assert ci["jobs"]["frontend-check"].get("timeout-minutes") == 60
    assert ci["jobs"]["docker-build"].get("timeout-minutes") == 60


def test_nightly_jobs_remain_excluded_from_pr_path(ci: dict):
    """本改动不改变门控：所有夜间子作业与聚合门禁仍只在非 PR 全量路径跑。"""
    for job_name in _WORKER_MIN_TIMEOUTS:
        assert ci["jobs"][job_name].get("if") == "github.event_name != 'pull_request'"
    agg_if = str(ci["jobs"]["backend-test"].get("if") or "")
    assert "!cancelled()" in agg_if and "github.event_name != 'pull_request'" in agg_if
    assert set(ci["jobs"]["backend-test"].get("needs") or []) == set(_WORKER_MIN_TIMEOUTS)
