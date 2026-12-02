# Agent Note: 修复 `atomic_commit` 在 `ordinary_abort_drain` 真实 `device_id` 路径下被 `_poll_wait_guard` 与 `_run_step_with_retry` 误杀（#4331）

Status: implemented
Class: bug-fix

- **日期**：2026-12-02
- **关联**：Refs #4331, Refs #4206

## Decision

在 `backend/agent/pipeline_engine.py` 中提取单一判定 helper `_is_ordinary_abort_drain_step(self, phase, step, *, include_return_check=False) -> bool`，仅当 `phase == "init"`、`not self._is_lock_lost()`、`bool(getattr(self, "_canceled", False))`、`self._atomic_drain_active()` 且 `bool(step.get("atomic_group")) or (include_return_check and bool(step.get("_return_check")))` 全部成立时返回 `True`。将该 helper 统一接入：

1. `_run_step_with_permit` 内 `_poll_wait_guard()`：仅在 `_is_lock_lost()` 或非 `ordinary_abort_drain` 的 `self._canceled` 时抛出 `_PermitWaitStop()`；
2. `_run_step_with_retry()` 失败边界与退避 sleep 循环：对 `ordinary_abort_drain` 组内步骤（含 `_return_check=True`）保留重试机会，同时保持 `teardown` 与 `force_abort` / `lock_lost` 的既有 fail-closed 语义；
3. `_execute_step()` 推迟刷机入口：复用同一 helper（`include_return_check=False`），消除重复判断并保持仅限 `atomic_group` 的原有语义。

## Alternatives

- **仅在 `_poll_wait_guard()` 放行 `self._atomic_drain_active()`**：未校验 `phase == "init"` 与 `step.get("atomic_group") / _return_check`，且遗漏 `_run_step_with_retry()` 在退避期间对 `self._canceled` 的二次拦截，在 `oobe_skip` 配置 `retry > 0` 时仍会提前失败。
- **在 `_run_step_with_permit` 外层跳过 `OperationScheduler`**：会破坏单设备 permit 互斥与 `on_poll` 抢占检查，不可接受。

## Verification

- 使用内存保护 runner 运行：
  - `scripts/run_pytest.py backend/agent/tests/test_atomic_drain_permit_4331.py backend/agent/tests/test_b12_u5_critical_section_4206.py -v`：30 passed；
  - `scripts/run_pytest.py backend/tests/services/test_cross_contract_u10_4206.py -k TestC14AtomicDrainInGroupExemption -v`：4 passed；
  - `python -m compileall -q backend/agent/pipeline_engine.py backend/agent/tests/test_atomic_drain_permit_4331.py`：通过；
  - `scripts/run_gates.py --profile quick`：`schema-at-head`（WARN，未配置 `DATABASE_URL`）、`env-inventory`（OK）、`ruff`（All checks passed!）；`eslint` 因 linked worktree 未安装 `frontend/node_modules` 跳过，交由 CI 覆盖。

## Revisit

- 若后续引入新的 `init` 阶段保护性合成步骤（除 `_return_check` 外），需显式评估是否纳入 `_is_ordinary_abort_drain_step` 并补充真实 `OperationScheduler` 路径测试。
