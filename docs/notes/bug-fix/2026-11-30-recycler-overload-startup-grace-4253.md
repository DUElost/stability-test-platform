# Issue #4253 Part 2：控制面 DB 过载与重启恢复期延迟 recycler 假 stall/timeout 误杀

Status: implemented
Class: bug-fix
Refs: #4253

## Decision

针对 Issue #4253 上游触发链（控制面 DB 连接池 503 过载风暴或进程重启重连窗期间，Agent 的 `/patrol-heartbeat` / `/jobs/claim` / 执行心跳无法成功落库，`recycler` 却在固定阈值到期后批量将健康在跑 Job 误判为 `patrol_stall` / `running_timeout` / `pending_timeout` 并打入 `UNKNOWN`/`FAILED`），新增轻量级控制面扰动窗跟踪并在 `recycler` 中延迟误杀：

1. **控制面扰动时间锚点（`backend/core/db_overload_state.py`）**：
   - 在 `_record_pool_checkout`（`timeout` / `slots_exhausted`）、`terminal_slot` 舱壁拒绝（`TerminalBulkheadFull`）与 `main.py` 的 `is_db_overload` 503 处理入口记录单调时钟 `last_db_overload_mono`；
   - 在 `app_scheduler.register_schedules` 记录实时服务启动锚点 `scheduler_started_mono`（不写库、不在纯测试直接调 `recycle_once()` 时误触发，保持现有单测零耦合）。
2. **有序延迟 `recycler` 四条超时/失联路径（`backend/scheduler/recycler.py`）**：
   - **Pass 1（`PENDING` 超时）**：最近扰动距今 `< DISPATCHED_TIMEOUT_SECONDS`（120s）时跳过本轮；
   - **Pass 2（`RUNNING` 超时）**：扰动距今 `< min(max(120, timeout_seconds), 180)` 时延迟置 `UNKNOWN`；
   - **Pass 2b（`PATROL` stall）**：按每条作业 `min(max(120, interval * PATROL_STALL_MULTIPLIER), 300)` 的宽限窗（30s 巡检给足 120s ≈ 4 个周期，上限封顶 300s）跳过误杀并汇总日志；同时保持 `#2974` 单一 `sorted(..., key=lambda item: item[0].id)` 锁序 AST 契约不变；
   - **Pass 2c（`step_trace` stall）**：扰动距今 `< 180s` 时延迟回收。
   - 宽限窗结束且健康 Agent 重新刷入心跳后自动退出候选集；真正失联的作业在窗后随即被正常回收，无假阴性积压。

## Alternatives

- **在数据库持久化控制面重启/503 事件表**：在 DB 连接池已过载时再查/写事件表会加重连接争夺并把故障放大，内存单调时钟零 IO 开销且只在当前活跃控制面进程内做短期保守延后，更稳妥。
- **直接全局调高 `PATROL_STALL_MULTIPLIER` 或各专项 `patrol_interval_seconds`**：会等比例拉长真卡死场景的检出延迟，不能解决短周期（30s）专项在控制面 503/重启窗内被集中误杀的根本问题。

## Verification

- 使用隔离测试库（`unset TEST_DATABASE_URL`，经 `scripts/run_pytest.py`）运行 `backend/tests/scheduler/test_recycler_overload_grace_4253.py`、`backend/tests/scheduler/test_recycler.py`、`backend/tests/test_recycler_terminalization_audit_guard.py`、`tests/test_lock_order_collection_total_order.py`、`tests/test_device_return_u3_sourceguard_3728.py`、`backend/tests/test_database_config.py`、`backend/tests/test_db_overload_response_2959.py`，并执行 `scripts/run_gates.py check:quick`。

## Revisit

- 本 PR 与 `#4255` 共同闭合 `#4253` 下游误杀与同实例恢复双 worker 链；连接池为何在稳态/重连潮被打满继续由 `#4259` 单独根治。
