# Issue #4253：同实例 UNKNOWN 恢复改为 NOOP 并清除残留 ended_at

Status: implemented
Class: bug-fix
Refs: #4253

## Decision

针对 Issue #4253（控制面 DB 连接池 503 抖动触发 `recycler` 将正常在跑 Job 误判为 `patrol_stall` 并置为 `UNKNOWN` + 写入 `ended_at` 后，存活 Agent 通过 `recovery_sync` 对同一 `agent_instance_id` 下发 `RESUME`，进而在同进程内拉起并发双 worker 并触发原 worker 意外 teardown/disarm 锁死），修改 `backend/services/agent_recovery.py` 的 `sync_agent_recovery` `UNKNOWN` 恢复分支：

1. **区分同存活实例与重启后新实例**：
   - 在 `job.status == JobStatus.UNKNOWN.value` 且宽限期内 `resume_expired_lease_for_recovery` 成功续租后，判定 `same_live_instance = bool(lease_agent_id) and lease_agent_id == payload.agent_instance_id`。
   - **同存活实例（`same_live_instance=True`）**：保留租约既有 `fencing_token` 不轮转，将 Job 状态恢复为 `RUNNING`（reason=`recovery_resume_unknown`），并返回 `action="NOOP"`（reason=`same_instance_worker_already_owned`），避免在存活 Agent 进程上重复派生 `resume-*` worker、取代 `active_job_tokens` 并把健康在跑 worker 逼入 teardown/disarm 流程。
   - **不同实例（重启/旧无实例租约，`same_live_instance=False`）**：保持既有行为，轮转 `fencing_token` 后构造 `job_payload` 并下发 `action="RESUME"`（reason=`recovery_resume_unknown`）。
2. **清除 `recycler` 写入的残留 `ended_at`**：
   - `recycler` 在 `_mark_running_timeout` / `_mark_patrol_stall` / `_mark_step_trace_stall` 置 `UNKNOWN` 时会写入 `job.ended_at = now`，而 `JobStateMachine.transition(job, JobStatus.RUNNING, ...)` 不清零该字段。本次在 `resume_expired_lease_for_recovery` 完成宽限校验并过渡回 `RUNNING` 后显式设置 `job.ended_at = None`，避免已复活的 `RUNNING` Job 持续残留陈旧 `ended_at`。

## Alternatives

- **在 `backend/agent/recovery_executor.py` 中对同进程已存在 worker 忽略 `RESUME`**：只拦住单端且与当前在飞 Agent 分支冲突；问题本质在控制面未按 `lease.agent_instance_id == payload.agent_instance_id` 对 `UNKNOWN` 与 `RUNNING` 分支采用一致的 `NOOP` 语义，控制面修正即可消除同实例双开和 `ended_at` 残留。
- **修改 `JobStateMachine.transition` 自动清空 `ended_at`**：涉及全局状态机契约变更，影响面过大；先收敛在 `UNKNOWN → RUNNING` 复活入口精确清零，风险最小。

## Verification

- 使用隔离 PostgreSQL 测试库（`unset TEST_DATABASE_URL`，经 `scripts/run_pytest.py`）执行 `test_agent_dual_write.py -k recovery`、`test_agent_recovery.py`、`test_recovery_step_trace_deadlock_3426.py`、`test_recovery_sync_lock_order_2015.py`、`test_recovery_sync_lock_order_2871.py`，并运行 `scripts/run_gates.py check:quick`。

## Revisit

- 已开追踪 Issue #4253 中的并发根因（DB pool 503 下 `StepExecution` 未幂等 / `patrol_stall` 与 `recovery_sync` 竞争），若后续出现 `RUNNING` Job 被提前锁死 `disarm_guard` 的补偿需求或 `step_trace` 去重重构，可单独推进。
