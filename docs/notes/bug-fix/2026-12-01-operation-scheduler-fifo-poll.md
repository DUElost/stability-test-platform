# Agent Note: OperationScheduler 轮询保序修复（#4276 方向 C）

Status: implemented
Class: bug-fix

## Decision

1. 在 `OperationScheduler.acquire()` 新增可选参数 `poll_interval` 与 `on_poll` 回调：当传入 `on_poll` 时，等待线程在每个 `poll_interval` 切片唤醒并执行 `on_poll()` 检查，**同时保留 `device_id` 在 `_waiters` OrderedDict 中的原始 FIFO 排位**，不再每 5 秒出队再重新插回队尾。
2. `PipelineEngine._run_step_with_permit()` 改用 `scheduler.acquire(device_id, poll_interval=5.0, on_poll=_poll_wait_guard)` 完成每 5 秒的 `disarm_guard` 队列状态刷新、截止时间检查与 `abort` / `lease_lost` 轮询；仅当 `_poll_wait_guard` 主动抛出 `_PermitWaitStop` 或总 `timeout` 耗尽时才从 `_waiters` 移除（若同时已被并发唤醒进 `_pending_handoff`，则释放预留槽并唤醒下一位）。

## Alternatives

- **保持外层 `while True: acquire(timeout=5.0)` 并改 `OperationScheduler` 内部记录入队时间戳排序**：改动数据结构且需额外堆/排序维护，不如直接把周期检查作为 `on_poll` 钩子保留原 `OrderedDict` 结构简洁。
- **直接取消 5 秒轮询改用无限阻塞 + `cancel_device` 唤醒**：会漏掉 `teardown` 的 `disarm_guard` 截止时间动态收缩与 `queue` 阶段状态上报，且无法检查 `_is_aborted()` 回调。

## Verification

- 定向测试：`./scripts/project_python.sh ./scripts/run_pytest.py backend/agent/tests/test_operation_scheduler.py backend/agent/tests/test_teardown_resume_4222.py -q` → `20 passed in 0.22s`
- 全量 Agent 套件：`./scripts/project_python.sh ./scripts/run_pytest.py backend/agent/tests/ -q` → `3841 passed, 2 skipped, 1 failed`（唯一失败为宿主环境相关测试 `backend/agent/tests/test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails`）
- 本地门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick` → `[OK] check:quick (16 gates)`（含 `ruff` / `compileall` / `layering` / `god-files` / `inner-imports`）

## Revisit

- 本修复仅解决同级 wait 队列的 FIFO 饥饿，不替代 #4276 方向 A（ADR-0069 K-Lane 刷机通道调度与刷后连续执行保障）。
