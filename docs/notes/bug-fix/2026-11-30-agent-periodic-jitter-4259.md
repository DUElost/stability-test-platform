# Issue #4259：Agent 周期定时器与 Socket.IO 重连抖动防同相共振（Slice 1）

Status: implemented
Class: bug-fix
Refs: #4259, #3242, #3518

## Decision

针对 Issue #4259 归档日志与线上指标取证结果（`53d81e97` 重启后 70+ Agent 在 1s 内同步重连 Socket.IO 并同相触发 `recovery/sync`、`lease_renewer`、`coordinator-heartbeat` 与心跳轮询，引发 `14:46–15:06` 周期性 `async_engine` `QueuePool` 503 风暴；线上 `/metrics` 显示 `async` 借出次数与平均耗时远高于 `sync` 池），新增共享抖动工具 `backend/agent/jitter.py` 并接入 5 处 Agent 周期/重连入口：

1. `jittered_interval`（默认 `±15%` 对称抖动，支持 `max_seconds` 硬上限）：
   - `backend/agent/lease_renewer.py`：`_renewal_loop` 每次等待按 `±15%` 抖动，同时受 `lease_ttl / 2 - 1` 上限约束以不破续租安全边界；
   - `backend/agent/coordinator.py`：`_loop` 初始及每轮 `next_tick` 按 `±15%` 抖动，进入 `disarm_evidence` 时上限仍受 `DISARM_COORDINATOR_MAX_SECONDS` 约束；
   - `backend/agent/recovery_runtime.py`：`start_periodic_recovery_sync` 周期等待加 `±15%` 抖动；
   - `backend/agent/heartbeat_thread.py`：`HeartbeatThread._loop` 主心跳等待加 `±15%` 抖动。
2. `reconnect_backoff_with_jitter`（`+0..4s` 正向随机延迟）：
   - `backend/agent/socketio_client.py`：`_reconnect_loop` 断开重连等待加随机延迟，打散控制面重启后的全网重连潮。

## Alternatives

- **直接调大 `STP_DB_POOL_SIZE`**：受 PG `max_connections=100` 与 ADR-0047 `app_total=80` 预算上限约束，不能单边扩容；先消除 Agent 端确定性同相共振，再视线上表现评估 `sync/async` 负载拆分（Slice 2）。
- **在每个线程各自手写 `random.uniform`**：抽取 `backend/agent/jitter.py` 单一共享实现，便于统一边界钳制与单测覆盖。

## Verification

- 运行 `backend/agent/tests/test_agent_jitter_4259.py` 及既有的 `lease_renewer` / `coordinator` / `heartbeat` / `socketio` / `recovery` Agent 单测，并运行 `scripts/run_gates.py check:quick`。

## Revisit

- 本 PR 合入并随下一轮 Agent 热更新下发后，观察控制面重启窗及稳态周期内 `stability_db_pool_checkout_failures_total` 与 `async` 池峰值；若稳态高并发下 `async_engine` 仍存在单边饱和，在 Slice 2 进一步拆分高频只读接口或批量化 `patrol-heartbeat`。
