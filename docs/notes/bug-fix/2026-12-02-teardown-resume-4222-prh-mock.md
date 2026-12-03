# 修复 `test_teardown_resume_4222` 夹具以适配 `#4318` 段投影水位查询

Status: implemented
Class: bug-fix

日期：2026-12-02　基线：`origin/main@035c80aab`

## Decision

- 为 `backend/tests/services/test_teardown_resume_4222.py::test_build_recovery_job_payload_marks_teardown_resumed` 中的轻量 DB 结果桩 `_PRHResult` 补齐 `all() -> []`。
- 根因：`#4318`（B14-U1）在 `backend/services/agent_recovery.py::build_recovery_job_payload` 中新增 `get_segment_watermarks_for_job(db, job.id)`，对 `db.execute(...)` 返回值调用 `.all()`；原单测只为 `PlanRunHost` 查询实现了 `scalar_one_or_none()`，合入后导致 `#4319` / `#4321` / `#4322` 等后续 PR 的 `pr-backend-tests-informational` 全部在该用例报 `AttributeError: '_PRHResult' object has no attribute 'all'`。

## Alternatives

- 曾考虑在测试中 monkeypatch `get_segment_watermarks_for_job` 为空协程，但会跳过 `build_recovery_job_payload` 到 `segment_evidence` 的真实调用链；在 `_PRHResult` 补 `all()` 既保留真实查询路径，又使该单测改动最小。

## Verification

- `unset TEST_DATABASE_URL && TESTING=1 JWT_SECRET_KEY=test-secret .venv/bin/python scripts/run_pytest.py backend/tests/services/test_teardown_resume_4222.py -q`：`3 passed in 1.74s`。
- `ruff check backend/tests/services/test_teardown_resume_4222.py`、`check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py --check`、`compileall`：全部通过。
- 前端门禁（未改前端文件）与完整 PR required CI + `pr-backend-tests-informational`：pending（交由 PR CI 闭环）。

## Revisit

- 若后续 `build_recovery_job_payload` 引入更多需结构化返回行的查询，可将 `_PRHResult` 拆分为按 SQL 目标分派的轻量结果桩或改用真实测试库夹具。
