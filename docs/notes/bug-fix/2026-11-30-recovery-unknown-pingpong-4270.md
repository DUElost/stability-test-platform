# Issue #4270：同实例 UNKNOWN↔RUNNING 60s 无限乒乓熔断与复活结算宽限

Status: implemented
Class: bug-fix
Refs: #4270, #4255, #4253, #2872, ADR-0015

## Decision

针对 Issue #4270（`PlanRun #1832 / job=211779` 线上实证：本地僵尸 worker 超过 2 小时无任何执行心跳/进展，`recovery_sync` 每 60s 通过 `#4255` 在 300s `UNKNOWN` 宽限内将 `UNKNOWN → RUNNING` 并清 `ended_at=None`，9s 后 `recycler` 因陈旧心跳再度翻回 `UNKNOWN` 并写入新 `ended_at`，无限循环阻止释放租约与关闭 PlanRun），补齐双侧防线：

1. **`recycler` 复活后 60s 心跳结算宽限（`backend/scheduler/recycler.py`）**：
   - 新增 `_recovery_resurrected_settling(job, now)`：当 `job.status_reason == "recovery_resume_unknown"` 且 `(now - job.updated_at) < 60s` 时，在 Pass 2（`running_timeout`）、Pass 2b（`patrol_stall`）与 Pass 2c（`step_trace_stall`）均暂缓立即回杀，让健康复活的同实例 worker 拥有一个心跳周期补报最新心跳。
2. **`sync_agent_recovery` 连续无活性超时熔断（`backend/services/agent_recovery.py`）**：
   - 新增 `_same_instance_liveness_exhausted(db, job)`：取 `job` 最近一次真实活性信号（`last_execution_heartbeat_at` / `last_patrol_heartbeat_at` / `last_progress_at`），查询 `AuditLog`（复用既有复合索引 `ix_audit_resource`）中自该时间以来是否已发生 `>= 2` 次 `job_running_timeout` / `patrol_stall_detected` / `step_trace_stall_detected`；
   - 读侧 `resource_type` 必须经 `expand_resource_type_filter("job_instance")` 展开（#2872 / ADR-0015），不得对规范值做精确相等——否则会静默漏掉历史别名行（`job`）；
   - 若同存活实例（`lease_agent_id == payload.agent_instance_id`）已连续 `>= 2` 次无新活性推进而被 `recycler` 超时置 `UNKNOWN`，拒绝再度 `UNKNOWN → RUNNING` 续命，立即调用 `handle_job_lease_release(...)` 并向 Agent 返回 `action="CLEANUP"`（`reason="recovery_liveness_exhausted"`），使 Agent 清理本地 `active_job`、控制面由 `device_lease_reconciler` 按既定通道收口终态。

## Alternatives

- **彻底禁止 `UNKNOWN` 同实例复活**：会回退 `#4255` 修复，导致 DB 503/短暂失联下正常在跑 worker 无法回到 `RUNNING`。保留一次复活机会 + 60s 结算宽限，并在二次无推进超时时熔断为 `CLEANUP`，兼顾恢复与防死循环。
- **在 `JobInstance` 表新增 `recovery_resume_count` 字段**：需额外 DB 迁移；复用既有带索引的 `AuditLog` + `last_*` 活性锚点零迁移即可精确判定且不改表结构。

## Verification

- 使用隔离测试库（`unset TEST_DATABASE_URL`，经 `scripts/run_pytest.py`）运行 `backend/tests/api/test_agent_dual_write.py -k recovery`、`backend/tests/scheduler/test_recycler_recovery_settle_4270.py`、`backend/tests/scheduler/test_recycler_overload_grace_4253.py`、`backend/tests/scheduler/test_recycler.py`、`backend/tests/services/test_recovery_step_trace_deadlock_3426.py` 与锁序/审计守卫，并运行 `scripts/run_gates.py check:quick`。
- CI 补丁验证：`backend/tests/test_audit_read_side_alias_guard.py`（含 `test_read_side_resource_type_filters_expand_aliases`）、`backend/tests/scheduler/test_recycler_recovery_settle_4270.py`、`backend/tests/api/test_agent_dual_write.py -k recovery` 均通过。

## Revisit

- 本 PR 合入并部署后，此前陷入 60s 乒乓循环的僵死任务将在下一次 `recovery_sync` 直接触发 `CLEANUP` 释放并收口。
