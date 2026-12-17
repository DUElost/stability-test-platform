# 夜间全量 CI 红灯：R523 回流压测 `/api/v1/heartbeat` p99 超 1s 根因与修复（#4502）

Status: implemented
Class: bug-fix

关联：[#4502](https://github.com/DUElost/stability-test-platform/issues/4502)（2026-12-15 夜间全量 CI 两次均红）、
[#4473](https://github.com/DUElost/stability-test-platform/issues/4473)（2026-12-12 首次同类红灯，重跑偶绿）、
[#3243 Note](./2026-09-24-abort-backflow-scale-3243.md)（R523 回流压测）、
[#3403 Note](./2026-09-26-terminal-bulkhead-recalibration-3403.md)（终态舱壁重校 16 → 8）、
[ADR-0052](../../adr/ADR-0052-terminal-fact-parent-aggregation-decoupling.md)（终态事实与父聚合解耦）、
[ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md) D2（非对称连接池拆分 `sync=5+5=10`）。

## Decision

针对 `Main CI backstop`（run `49552709116`，两轮 `backend-test` 均在 `test_plan_run_abort_backflow_scale_3243.py::test_r523_backflow_meets_all_acceptance_lines` 报 `AssertionError: /api/v1/heartbeat p99=1.026s / 1.033s ≥ 1.0s`，且 12-12 run `48955280376` 首跑同类报 `1.005s`）做四处热路径定向修补，不放宽 1.0s 验收线（遵守 owner 2026-09-26 裁决）：

1. **`TESTING=1` 内联聚合按 `plan_run_id` 单飞合并（`backend/services/job_terminalization.py`）**：
   - 根因：生产路径通过 SAQ `key="agg:{plan_run_id}"` 对并发唤醒去重，且立即返回不占用终态舱壁；但 `TESTING=1` 的 `_wake_parent_aggregation_async` 此前对每次终态无去重地执行 `await asyncio.to_thread(drain_plan_run_aggregation_sync, plan_run_id)`。在 8 并发终态风暴下，4 vCPU 上默认 `asyncio.to_thread` 线程池（共 8 线程）全部被占用并同时持有 8/10 条 `SessionLocal` 同步连接，集中堵死在同一行 `SELECT plan_run ... FOR NO KEY UPDATE`（本机实测单次压测执行 711 次、累计耗时 9,083 ms），直接饿死共享同一 `asyncio.to_thread` 执行器与同步连接池的 `/api/v1/heartbeat`，同时拉长舱壁持有时间、放大 503 拒绝（CI 达 1,170–1,329 次、9–10 轮、33.9–38.4 s）。
   - 修复：为 `TESTING=1` 引入按 `(loop, plan_run_id)` 的单调 epoch 单飞合并闸 `_InlineDrainGate`——同 `plan_run_id` 任一时刻至多 1 条线程 / 1 条同步连接在排空，晚到的并发调用方共享同一轮**严格晚于自己进入后启动**的 follow-up 排空，既保持「函数返回时父 Run 计数/终态已收敛」的线性一致测试契约，又将同步池峰值从 8–9/10 压降至 2–3/10、释放 7/8 默认工作线程给心跳。生产 SAQ 路径不变。

2. **消除 `/complete` 生产热路径上的 8 条严格冗余 SQL 往返（`backend/services/agent_completion.py`、`backend/services/device_return.py`）**：
   - 根因：自 #3403（2026-09-26，每条 `/complete` ~12 次 DB 往返）以来，B12/B13/B18 义务族逻辑演进使单条 `/complete` 膨胀到 **23 次 SQL 往返**（实测 490 job 产生 11,297 条 async SQL），即使空 pipeline / 无解除结果 / 无网络会话的作业也全量执行。
   - 修复（零语义变化）：
     - `agent_completion.py`：将 `job.ended_at` 与 `job.terminal_payload_digest` 提前至首次 `select(StepTrace)` 之前，与 `JobStateMachine.transition` 合并为单次 `UPDATE job_instance`（-1 SQL）；`pipeline_def` 无任何映射步骤时跳过 `StepTrace` 查询，且 `reported` 为空时跳过 `verify_job_results` 的 `db.run_sync` 桥接与 `SELECT device`（-2 SQL）。
     - `device_return.py`：`verify_job_results` 在 `reported` 为空时直接返回 `derived` 副本、不查 `Device`；`_footprint_families_for_job_{sync,async}` 在无映射步骤时跳过 `StepTrace` 查询（-1 SQL）并接受调用方预计算的 `usbnet_decision`，消除 `_apply_job_disarm_to_debt_{sync,async}` 中紧邻两行重复调用 `job_usbnet_footprint_decision_*` 的双查（-1 SQL）；仅在 `results` 非空时开启 `db.begin_nested()`（空结果作业省去 `SAVEPOINT`/`RELEASE SAVEPOINT`，-2 SQL）；`handle_job_lease_release` / `handle_job_lease_release_sync` 复用 `_apply_job_disarm_to_debt_*` 已查得的 `open_count`，消除 10 行后的重复 `_open_debts_*` 查询（-1 SQL，`settle_job_network_session_*` 不修改 `device_return_debt`）。

3. **消除 `/api/v1/heartbeat` 提交后的冗余 `SELECT host` 懒加载（`backend/api/routes/heartbeat.py`）**：
   - 根因：`db.commit()` 使 ORM 实例 `host` 过期，随后访问 `host.id` / `host.maintenance_until` 触发一次额外的 `SELECT host`（本机实测最高 10.6 ms）。
   - 修复：在 `db.commit()` 前提取标量 `host_id` 与 `host_maintenance_until` 供提交后的响应组装复用，同时保持 `db.commit()` 位置不变以尽快释放 `host`/`device` 行锁。

## Alternatives

1. **放宽 CI `P99_BUDGET_SECONDS`（1.0s → 1.5s 或 2.0s）**：驳回。owner 在 #3403 已裁决保持 1s 线，且根因确为真实的热路径退化（`/complete` SQL 翻倍至 23 条 + `TESTING=1` 无去重排空占满线程池与同步池），放宽会掩盖回归。
2. **继续下调 `STP_TERMINAL_BULKHEAD_CONCURRENCY`（8 → 4）**：暂不采用。会改变生产默认削峰系数并提高 outbox 重放轮次；在不改变生产舱壁默认值的前提下，消除热路径冗余查询与 `TESTING=1` 线程池争用已获得 ~2× 心跳延迟余量与 ~68% 503 降幅。
3. **修改 `backend/services/network_return.py` 进一步合并 `job_usbnet_footprint_decision_async` 与 `settle_job_network_session_async`**：暂不做。PR #4501 正在修改 `network_return.py`，保持零冲突；现有优化已将 `/complete` 从 23 条降至 15 条并显著拉开余量。

## Verification

本机隔离环境（`unset TEST_DATABASE_URL`，testcontainers PG，经 `scripts/run_pytest.py` 6 GiB 内存硬顶）：

- **修复前 vs 修复后定量对比（`test_r523_backflow_meets_all_acceptance_lines`，`taskset -c 0-3` 模拟 4 vCPU，另加 `taskset -c 0-1` 2 vCPU 压测）**：
  - `SYNC_SQL` 累计耗时：`11,512.7 ms` → `1,938.7 ms`（`-83%`）；`SELECT plan_run` 耗时：`9,083.2 ms`（711 次）→ `456.0 ms`（333 次）；
  - `pool_peak_sync`：`8.0–9.0 / 10` → `2.0–3.0 / 10`；
  - `ASYNC_SQL` 总语句数：`11,297` → `7,377`（`-35%`）；
  - `to_thread queue_wait` p99：`19.7 ms` → `0.91 ms`；
  - `heartbeat` p99：`175–239 ms` → `67.5–136.7 ms`（4 vCPU）/ `97.2–125.4 ms`（2 vCPU）；
  - `shed_503` / 放大系数 / 收敛耗时：`317–400` / `1.65–1.82×` / `8.2–11.0 s` → `115–124` / `1.24–1.25×` / `5.73–6.18 s`（4 vCPU）。
- **新增单测**：`backend/tests/services/test_terminal_aggregation_decoupling_3244.py` 新增 2 个用例，覆盖同 `plan_run_id` 并发单飞（`max_inflight == 1`、`calls == 2`）、晚到调用者线性一致等待以及异常退出清理。
- **回归测试（全绿）**：
  - 受影响核心与压测套件（`test_heartbeat.py`、`test_agent_routes.py`、`test_terminal_aggregation_decoupling_3244.py`、`test_plan_run_abort_aggregator_race.py`、`test_plan_run_abort_backflow_scale_3243.py`、`test_b13_s1_usbnet_decouple.py`、`test_teardown_resume_4222.py`、`test_terminal_bulkhead_2959.py`、`test_db_overload_response_2959.py`）：**127 passed**；
  - 义务族 / 欠账 / 解除 / USB-Net / 补全回归套件（14 个测试文件）：**143 passed**；
  - 义务族静态契约守卫（`tests/test_obligation_family_contract.py`）：**14 passed**。
- **门禁**：`ruff`、`eslint`、`tsc`、`env-inventory`、`compileall`、`layering`（5/5）、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`（602/602）、`tool-contract-fixture`、`tool-manifest`、`proto-drift`、`sync-db-ratchet`（77/77）、`pollution`、`invariant-diff`、`ip-leak` 全绿；`transitions` 因 `main` 上既有两条 `due=2026-12-15` 条目当日到期红灯（同 #4505，非本 PR 引入），`knip` 与 `openapi-drift` 因本地主检出 `frontend/node_modules` 未更新 `openapi-typescript` 未在本地通过（待 PR CI `npm ci` 验证）。

## Revisit

- 若未来全量 CI 进程内对象图继续增长导致 Python gen2 GC 停顿再次逼近 1s 探针线，可单独评估 `backend-test` 分片或按 `network_return.py` 合并同事务的 `DeviceNetworkSession` 双查（待 PR #4501 合入后）。
- 本 PR 不改变生产默认连接池与舱壁参数；若 #4502 对应 PR 合入后下一次夜间 `Main CI backstop` 绿灯，工作流将自动关闭 #4502。
