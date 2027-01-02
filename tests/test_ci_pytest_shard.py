"""Tests for deterministic CI pytest sharding (`scripts/ci/pytest_shard.py`) and
parallel `pr-agent-tests` fan-out / fail-closed aggregator wiring in `ci.yml`.
"""
from __future__ import annotations

import copy
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.ci import pytest_shard
from tests import ci_workflow_probe as probe

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"

EXPECTED_WORKER_JOBS = (
    "pr-agent-preflight",
    "pr-agent-python-tests",
    "pr-repo-tests",
    "pr-agent-go-tests",
)
EXPECTED_SHARDED_JOBS = ("pr-agent-python-tests", "pr-repo-tests")

EXPECTED_NIGHTLY_WORKER_JOBS = (
    "nightly-backend-tests",
    "nightly-agent-tests",
    "nightly-repo-tests",
    "nightly-go-tests",
)
EXPECTED_NIGHTLY_SHARDED_JOBS = ("nightly-backend-tests", "nightly-repo-tests")


def _fake_items(spec: dict[str, int]) -> list[SimpleNamespace]:
    items: list[SimpleNamespace] = []
    for path, count in spec.items():
        for idx in range(count):
            items.append(SimpleNamespace(nodeid=f"{path}::test_{idx}"))
    return items


class TestSelectShardItems:
    @pytest.mark.parametrize("num_shards", [1, 2, 3, 5])
    def test_exact_disjoint_partition_and_order_preserved(self, num_shards: int):
        items = _fake_items(
            {
                "tests/test_alpha.py": 17,
                "tests/test_beta.py": 5,
                "tests/test_gamma.py": 31,
                "tests/test_delta.py": 12,
                "tests/test_epsilon.py": 9,
                "tests/test_zeta.py": 2,
                "tests/test_eta.py": 19,
            }
        )
        seen: list[str] = []
        file_owner: dict[str, int] = {}
        orig_index = {item.nodeid: idx for idx, item in enumerate(items)}

        for shard_id in range(num_shards):
            selected, deselected = pytest_shard.select_shard_items(
                items,
                shard_id=shard_id,
                num_shards=num_shards,
                key_fn=pytest_shard.item_file_key,
            )
            assert len(selected) + len(deselected) == len(items)
            selected_ids = [it.nodeid for it in selected]
            deselected_ids = [it.nodeid for it in deselected]
            assert set(selected_ids).isdisjoint(deselected_ids)
            assert [orig_index[nid] for nid in selected_ids] == sorted(
                orig_index[nid] for nid in selected_ids
            )
            for it in selected:
                fkey = pytest_shard.item_file_key(it)
                if fkey in file_owner:
                    assert file_owner[fkey] == shard_id, (
                        f"file {fkey} split across shards {file_owner[fkey]} and {shard_id}"
                    )
                else:
                    file_owner[fkey] = shard_id
            seen.extend(selected_ids)

        assert sorted(seen) == sorted(it.nodeid for it in items)
        assert len(seen) == len(items)

    def test_lpt_spreads_largest_files_across_different_shards(self):
        items = _fake_items(
            {
                "tests/test_big_a.py": 100,
                "tests/test_big_b.py": 95,
                "tests/test_big_c.py": 90,
                "tests/test_small_1.py": 10,
                "tests/test_small_2.py": 15,
            }
        )
        owners: dict[str, int] = {}
        for shard_id in range(3):
            selected, _ = pytest_shard.select_shard_items(
                items,
                shard_id=shard_id,
                num_shards=3,
                key_fn=pytest_shard.item_file_key,
            )
            for it in selected:
                owners[pytest_shard.item_file_key(it)] = shard_id
        assert len(
            {owners["tests/test_big_a.py"], owners["tests/test_big_b.py"], owners["tests/test_big_c.py"]}
        ) == 3

    def test_invalid_arguments_raise_value_error(self):
        items = _fake_items({"tests/test_a.py": 2})
        for shard_id, num_shards in [(0, 0), (-1, 2), (2, 2), (3, 2)]:
            with pytest.raises(ValueError):
                pytest_shard.select_shard_items(
                    items,
                    shard_id=shard_id,
                    num_shards=num_shards,
                    key_fn=pytest_shard.item_file_key,
                )


class TestParseShardOptions:
    @staticmethod
    def _cfg(shard_id: int | None, num_shards: int | None) -> Any:
        opts = {"--shard-id": shard_id, "--num-shards": num_shards}
        return SimpleNamespace(getoption=lambda key: opts[key])

    def test_both_none_is_noop(self):
        assert pytest_shard._parse_shard_options(self._cfg(None, None)) is None

    def test_valid_pair(self):
        assert pytest_shard._parse_shard_options(self._cfg(1, 3)) == (1, 3)

    @pytest.mark.parametrize(
        ("shard_id", "num_shards"),
        [(0, None), (None, 2), (0, 0), (-1, 2), (2, 2)],
    )
    def test_invalid_options_raise_usage_error(self, shard_id, num_shards):
        with pytest.raises(pytest.UsageError):
            pytest_shard._parse_shard_options(self._cfg(shard_id, num_shards))


def _assert_parallel_pr_agent_tests_wiring(jobs: dict[str, Any]) -> None:
    """Assert `pr-agent-tests` fail-closed aggregates all 4 parallel workers and
    every sharded worker's matrix exactly matches its `--num-shards` flag.
    """
    assert "pr-agent-tests" in jobs, "ci.yml 缺少 required 聚合 job pr-agent-tests"
    agg = jobs["pr-agent-tests"]
    assert probe.is_pr_reachable(agg), "pr-agent-tests 必须在 pull_request 上可达"
    agg_if = str(agg.get("if") or "")
    assert "!cancelled()" in agg_if, (
        "pr-agent-tests 的 if 必须含 `!cancelled()`，否则上游 shard 失败时聚合 job "
        "会变 SKIPPED 而在分支保护中被误判放行"
    )
    needs = agg.get("needs") or []
    if isinstance(needs, str):
        needs = [needs]
    assert set(needs) == set(EXPECTED_WORKER_JOBS), (
        f"pr-agent-tests.needs 漂移：实为 {sorted(needs)}，期望 {sorted(EXPECTED_WORKER_JOBS)}"
    )
    agg_code = "\n".join(probe.code_text(s) for s in (agg.get("steps") or []))
    for worker in EXPECTED_WORKER_JOBS:
        assert worker in jobs, f"ci.yml 缺少并行子作业 {worker}"
        assert probe.is_pr_reachable(jobs[worker]), f"{worker} 必须在 pull_request 上可达"
        assert "continue-on-error" not in jobs[worker], f"{worker} 不得设 continue-on-error"
        assert f"needs.{worker}.result" in agg_code, (
            f"pr-agent-tests 聚合脚本未校验 needs.{worker}.result"
        )

    for worker in EXPECTED_SHARDED_JOBS:
        job = jobs[worker]
        strategy = job.get("strategy") or {}
        assert strategy.get("fail-fast") is False, f"{worker} 应设 fail-fast: false 避免截断其他分片诊断"
        shards = ((strategy.get("matrix") or {}).get("shard")) or []
        assert isinstance(shards, list) and len(shards) >= 2, f"{worker} 缺少有效 matrix.shard"
        assert shards == list(range(len(shards))), (
            f"{worker} 的 matrix.shard 必须为 0..N-1 连续整数，实为 {shards!r}"
        )
        code = "\n".join(probe.code_text(s) for s in (job.get("steps") or []))
        assert "scripts.ci.pytest_shard" in code, f"{worker} 未启用 scripts.ci.pytest_shard"
        m = re.search(r"--num-shards=(\d+)", code)
        assert m, f"{worker} 缺少 --num-shards=<N>"
        assert int(m.group(1)) == len(shards), (
            f"{worker} 的 --num-shards={m.group(1)} 与 matrix.shard 长度 {len(shards)} 不一致（会漏跑用例）"
        )
        assert "--shard-id=${{ matrix.shard }}" in code, f"{worker} 未传递 matrix.shard 给 --shard-id"


def _assert_parallel_nightly_backend_test_wiring(jobs: dict[str, Any]) -> None:
    """Assert `backend-test` fail-closed aggregates all 4 parallel nightly workers and
    every sharded nightly worker's matrix exactly matches its `--num-shards` flag.
    """
    assert "backend-test" in jobs, "ci.yml 缺少夜间聚合 job backend-test"
    agg = jobs["backend-test"]
    assert not probe.is_pr_reachable(agg), "backend-test 不得在 pull_request 上可达"
    agg_if = str(agg.get("if") or "")
    assert "!cancelled()" in agg_if, (
        "backend-test 的 if 必须含 `!cancelled()`，否则上游 shard 失败时聚合 job "
        "会变 SKIPPED 而导致 docker-build/backstop 误判"
    )
    needs = agg.get("needs") or []
    if isinstance(needs, str):
        needs = [needs]
    assert set(needs) == set(EXPECTED_NIGHTLY_WORKER_JOBS), (
        f"backend-test.needs 漂移：实为 {sorted(needs)}，期望 {sorted(EXPECTED_NIGHTLY_WORKER_JOBS)}"
    )
    agg_code = "\n".join(probe.code_text(s) for s in (agg.get("steps") or []))
    for worker in EXPECTED_NIGHTLY_WORKER_JOBS:
        assert worker in jobs, f"ci.yml 缺少夜间并行子作业 {worker}"
        assert not probe.is_pr_reachable(jobs[worker]), f"{worker} 不得在 pull_request 上可达"
        assert "continue-on-error" not in jobs[worker], f"{worker} 不得设 continue-on-error"
        assert f"needs.{worker}.result" in agg_code, (
            f"backend-test 聚合脚本未校验 needs.{worker}.result"
        )

    for worker in EXPECTED_NIGHTLY_SHARDED_JOBS:
        job = jobs[worker]
        strategy = job.get("strategy") or {}
        assert strategy.get("fail-fast") is False, f"{worker} 应设 fail-fast: false 避免截断其他分片诊断"
        shards = ((strategy.get("matrix") or {}).get("shard")) or []
        assert isinstance(shards, list) and len(shards) >= 2, f"{worker} 缺少有效 matrix.shard"
        assert shards == list(range(len(shards))), (
            f"{worker} 的 matrix.shard 必须为 0..N-1 连续整数，实为 {shards!r}"
        )
        code = "\n".join(probe.code_text(s) for s in (job.get("steps") or []))
        assert "scripts.ci.pytest_shard" in code, f"{worker} 未启用 scripts.ci.pytest_shard"
        m = re.search(r"--num-shards=(\d+)", code)
        assert m, f"{worker} 缺少 --num-shards=<N>"
        assert int(m.group(1)) == len(shards), (
            f"{worker} 的 --num-shards={m.group(1)} 与 matrix.shard 长度 {len(shards)} 不一致（会漏跑用例）"
        )
        assert "--shard-id=${{ matrix.shard }}" in code, f"{worker} 未传递 matrix.shard 给 --shard-id"


def test_ci_parallel_pr_agent_tests_wiring():
    _assert_parallel_pr_agent_tests_wiring(probe.load_jobs(CI_YML))


def test_ci_parallel_nightly_backend_test_wiring():
    _assert_parallel_nightly_backend_test_wiring(probe.load_jobs(CI_YML))


class TestCiShardingGuardSelfTest:
    """守卫自证：漏接 worker、删 `!cancelled()` 或 matrix 与 --num-shards 错配必红。"""

    @staticmethod
    def _base_jobs() -> dict[str, Any]:
        return copy.deepcopy(probe.load_jobs(CI_YML))

    def test_missing_not_cancelled_fails(self):
        jobs = self._base_jobs()
        jobs["pr-agent-tests"]["if"] = "github.event_name == 'pull_request'"
        with pytest.raises(AssertionError, match="!cancelled"):
            _assert_parallel_pr_agent_tests_wiring(jobs)

    def test_dropping_worker_from_needs_fails(self):
        jobs = self._base_jobs()
        jobs["pr-agent-tests"]["needs"] = [
            w for w in jobs["pr-agent-tests"]["needs"] if w != "pr-agent-go-tests"
        ]
        with pytest.raises(AssertionError, match="needs 漂移"):
            _assert_parallel_pr_agent_tests_wiring(jobs)

    def test_matrix_num_shards_mismatch_fails(self):
        jobs = self._base_jobs()
        jobs["pr-repo-tests"]["strategy"]["matrix"]["shard"] = [0, 1]
        with pytest.raises(AssertionError, match="--num-shards"):
            _assert_parallel_pr_agent_tests_wiring(jobs)

    def test_nightly_missing_not_cancelled_fails(self):
        jobs = self._base_jobs()
        jobs["backend-test"]["if"] = "github.event_name != 'pull_request'"
        with pytest.raises(AssertionError, match="!cancelled"):
            _assert_parallel_nightly_backend_test_wiring(jobs)

    def test_nightly_dropping_worker_from_needs_fails(self):
        jobs = self._base_jobs()
        jobs["backend-test"]["needs"] = [
            w for w in jobs["backend-test"]["needs"] if w != "nightly-go-tests"
        ]
        with pytest.raises(AssertionError, match="needs 漂移"):
            _assert_parallel_nightly_backend_test_wiring(jobs)

    def test_nightly_matrix_num_shards_mismatch_fails(self):
        jobs = self._base_jobs()
        jobs["nightly-backend-tests"]["strategy"]["matrix"]["shard"] = [0, 1, 2]
        with pytest.raises(AssertionError, match="--num-shards"):
            _assert_parallel_nightly_backend_test_wiring(jobs)
