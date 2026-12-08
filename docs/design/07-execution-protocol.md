# 执行协议契约（Execution Protocol）

> **最后更新**：2026-12-08（批次 B18 U0 / ADR-0061 v1.3、ADR-0063 v1.6、ADR-0065 v1.1：义务族统一契约、人工放行前置确认与受控原子重刷原地交接）
> **关联**：主链路概览见 [`01-execution-pipeline.md`](./01-execution-pipeline.md)；实现见近期 migration `c8d9e0f1a2b3`、preflight `backend/scripts/migration/preflight_execution_protocol.py`；abort 时钟主体见 [`ADR-0043`](../adr/ADR-0043-abort-grace-subject-alignment.md)；收尾护盾与临界区见 [`ADR-0065`](../adr/ADR-0065-graceful-abort-critical-section-and-finishing-projection.md)。

本文记录 **PlanRun / Job / Agent** 的硬契约：状态机边界、abort、claim 门禁、snapshot 派发与 schema 约束。产品叙述级流程仍以 `01` 为准。

> **生效记录**：B6 已于 2026-10-25 激活，[生效证据](https://github.com/DUElost/stability-test-platform/issues/3723#issuecomment-6412678344)
> 汇总激活、U9/U10 前滚修复与 L0–L3 验收。规则依据为 [ADR-0061 Accepted v1.1](../adr/ADR-0061-device-return-contract.md)
> 与 [#3723](https://github.com/DUElost/stability-test-platform/issues/3723) 当前正文。

---

## 1. Job 状态机（权威）

`backend/services/state_machine.py`：

| From | To |
|------|-----|
| PENDING | RUNNING · FAILED · ABORTED |
| RUNNING | COMPLETED · FAILED · ABORTED · UNKNOWN |
| UNKNOWN | RUNNING · FAILED（**禁止**直接 COMPLETED） |
| COMPLETED / FAILED / ABORTED | ∅ |

要点：

- **终态写入唯一入口**：`POST /api/v1/agent/jobs/{id}/complete`。`/status` 与 heartbeat **只接受 RUNNING**；试图上报终态 → `TERMINAL_STATUS_REQUIRES_COMPLETE`。
- **UNKNOWN**：围栏恢复态。Agent 对晚到完成必须先续约/恢复为 RUNNING（token 匹配）再 complete；或 grace 到期 → FAILED。
  控制面必须经 §9.5 的统一入口决定释放或转换为欠账租约（ADR-0061 D3 第 5 条）。
- **`terminal_payload_digest`**：同 payload 幂等；冲突 → 409 `TERMINAL_PAYLOAD_CONFLICT`。
- **`trace_event_id`**：step_trace 幂等键（含 retry/cycle）；取代旧 `(job_id, step_id, event_type)` 唯一约束。

### 设备并发约束（DB）

- `uq_job_instance_plan_run_device`：同一 PlanRun × device 至多一行 Job。
- `uq_job_active_per_device`：同一 device 至多一个 `PENDING|RUNNING|UNKNOWN` Job（部分唯一索引）。

升级前跑：`python -m backend.scripts.migration.preflight_execution_protocol`。

---

## 2. PlanRun 状态机

| From | To |
|------|-----|
| QUEUED | PRECHECK · FAILED（abort / 不可重试错误） |
| PRECHECK | QUEUED（竞争回队 / reaper stale recovery）· RUNNING · FAILED |
| RUNNING | SUCCESS · PARTIAL_SUCCESS · FAILED（三态，ADR-0048 v1.1） |
| FAILED | QUEUED（仅 `retry_plan_run_dispatch` / precheck 重试，回准入队列） |
| SUCCESS / PARTIAL_SUCCESS | ∅ |

聚合（`plan_run_aggregation.py`，语义 = **ADR-0048 v1.1**，2026-09-20）：

- 存在 UNKNOWN Job **不得**落终态。
- 全部 Job 落终态后：`aborted > 0` 或 `abort_requested` → FAILED（#783 保留）；
  `failed_only > 0` → **PARTIAL_SUCCESS**（黄，v1.1 恢复产出；台数多少都不判红、
  不断链、不触发 RUN_FAILED）；其余 → SUCCESS。
- **阈值判定轴仍废止**：`failure_threshold` 列/API/表单不回灌，判定输入只有
  `failed_only/aborted/abort_requested` 三个计数；#1591-④ 里程碑豁免不恢复。

**成败语义（#815 + ADR-0048 v1.1）**：SUCCESS / PARTIAL_SUCCESS / FAILED 描述**执行链**
结果（是否完整跑完、过程中有无设备失败、是否被人工中止），不是**测试结论**；
「failure_threshold 判红轴」不属于执行链轴：

- Job 终态由 lifecycle `termination_reason` 决定（`completed` / `timeout` → COMPLETED；
  `abort` / `manual_exit` → ABORTED；其余 → FAILED，见 `pipeline_engine`），teardown
  步骤的成功与否不改变 Job 终态；teardown 结论写入 `teardown_status` metadata，
  解除结果另存 §9.1 的 `disarm_results`（ADR-0061 D4）；
- 测试脚本自判的结论（`final_status=FAIL`、`failed_rounds>0`、设备侧 INCOMPLETE 等）
  不参与该聚合，落在 metrics / `test_case_result` 结果层呈现；
- 因此 **「PlanRun 绿」≠「测试通过」**——判定测试结果须消费结果层字段；INCOMPLETE
  按「收取即成功」处理是同一设计的有意边界。

前端通过 `PlanRun.capabilities`（abort / retry_dispatch / final_archive）与设备矩阵 `is_stuck` / deadline 字段消费权威投影，避免重复实现超时策略。

---

## 3. Abort（保租约 ACK）

`plan_run_abort.py` + Agent `control abort` + `device_lease_reconciler` abort reaper：

1. PENDING → 直接 ABORTED（释租约若存在）。
2. RUNNING → **保持 RUNNING**，写 abort 请求并**按请求主体落时钟**（ADR-0043 D1：请求主体 ≡ 计时主体）：
   run 级 abort 写 `run_context.abort_requested` 的 `at` / `deadline_at`（含 job 列表）；
   host 级 abort **不写 run 级 `at`**，只维护 `abort_requested` 的名单语义，计时落在
   `abort_requested_hosts[host_id].at`，且**首次写入、后续不重置**（D2）。随后按 **host**
   分发 SocketIO `command=abort`（只带本机 `requested_job_ids`）。
3. Agent 必须保留解除的执行机会（§9.2），再经 `/complete` 回报 ABORTED 与解除结果。
   控制面必须在同一终态事务内经统一入口处理租约（§9.5），随后聚合（ADR-0061 D3 第 1–5 条）。
4. ACK 超时（`ABORT_REAPER_GRACE_SECONDS`）→ Job **UNKNOWN**（lease **不释放**）→ 再走 UNKNOWN grace → FAILED。
   reaper **按主体取时钟**：两把钟并存时取更早者（D1/D3），`abort_requested_hosts` 缺失的
   历史 run 退化为只看 run 级 `at`（D4，绝不变成无人回收）；回收主体差异落在 `status_reason`
   ——host 主体为 `abort_ack_timeout_host`、run 主体为 `abort_ack_timeout`（D6）。
   有效解除阶段的有界保护先于本步超时回收判定，保护失效后仍按现行规则回收（§9.2；ADR-0061 D3 第 8 条）。

禁止：在 Agent ACK 前释放 ACTIVE lease（避免设备被重新调度而旧进程仍存活）；
禁止 host 级 abort 写或重置 run 级 `at` —— 那正是 ADR-0043 删掉的「N×GRACE + 最后写入者赢」行为。
写入侧 `plan_run_abort.py::abort_plan_run` 的 host 级分支与消费侧
`device_lease_reconciler._reconcile_aborted_running_jobs` 都有测试钉子
（`backend/tests/api/test_plan_run_abort_api.py::test_host_abort_writes_host_clock_not_run_level_at`、
`backend/tests/scheduler/test_abort_reaper.py`）。

---

## 4. Claim 与版本门禁

`POST /agent/jobs/claim`：

- Host 须 ONLINE；容量 = 空闲设备计与 Agent capacity。Agent 侧认领槽位公式
  （`backend/agent/capacity_reporter.py`，#483）：`effective_slots =
  min(max(0, 在线健康设备 − 活跃设备), health_limit, STP_MAX_CLAIM_SLOTS 默认 5)`——
  `host.max_concurrent_jobs` 已删除（migration `q2r3s4t5u6v7`），空闲设备数之外
  的上限只有健康门控与认领上限两个。
- 仅 `PlanRun.status=RUNNING` 且未 abort 的 PENDING。
- `agent_version` 可选；仅当控制面设置了 `STP_AGENT_MIN_VERSION` 时比较（短版本按数字段零填充，如 `2.1` → `2.1.0`）。未设置门控 → 不拦截。

Watcher policy 取自 **PlanRun.plan_snapshot**，不再读 live `Plan.watcher_policy`。

---

## 5. Snapshot 派发

`prepare_plan_run` 写入不可变 `plan_snapshot`（含 `next_plan_id`、`timeout_seconds`、`auto_archive_interval_seconds`、步骤 sha 等）。

`complete_plan_run_dispatch`：

- 物化 lifecycle 仅来自 snapshot（`build_lifecycle_from_snapshot`）。
- `abort_requested` 或非 RUNNING → 跳过建 Job。
- ACTIVE 语义含 UNKNOWN（占容量，防双开）。

巡航约束：有 enabled patrol steps **当且仅当** `patrol_interval_seconds` 已设（API 422 + dispatch gate）。

---

## 6. Plan 链

- 触发读 snapshot 的 `next_plan_id`；旧 Run 缺键时 **fallback** live `Plan.next_plan_id`。
- 原子：子 PlanRun + `next_plan_triggered`；子 Run 经 `prepare_plan_run` 落 **QUEUED**，
  由 admission pump + `plan_admission_task` 物化（ADR-0026 现行主路径）——历史
  sync gate 任务 `precheck_and_dispatch_task` 仅存于 V1 兜底/显式重试路径。
- 补偿：`scheduler/plan_chain_reconciler.py` + `reconcile_chain_trigger_sync`（孤儿 flag / 缺子 Run）。
- enqueue 失败后：子 Run 可由 `precheck_reaper` 补队列。

---

## 7. Agent 运行时要点

- `PipelineEngine.cancel`：Agent 处理普通取消时必须保留正在执行的 teardown。
  Agent 确认失租时不得继续解除（§9.2；ADR-0061 D3 第 3、7 条）。
- step_trace：`trace_event_id` = hash(run, fencing, stage, step, event, retry, cycle)。
- pipeline 校验异常须仍能 `/complete` FAILED，避免无终态 ACK。
- 热更新 tarball 含 `stp_schemas/pipeline_schema.json`。

---

## 8. 相关测试

| 区域 | 用例入口（示例） |
|------|------------------|
| 协议 / complete | `backend/tests/api/test_agent_dual_write.py` |
| abort / reaper | `test_plan_run_abort_*`、`test_abort_reaper.py`、`test_abort_subject_predicate_2270.py`（ADR-0043 主体取钟） |
| 链 | `test_plan_chain_trigger.py`、`test_plan_chain_e2e.py` |
| 版本门禁 | `test_agent_version_gate.py` |
| 前端 capabilities | `PlanRunDetailPage.test.tsx`（final_archive 等） |

---

## 9. B6 执行与设备归还

开关机专项的设备归还排障见
[`powercycle-chain-disarm-runbook.md`](../operations/powercycle-chain-disarm-runbook.md)。

### 9.1 终态载荷与足迹

Agent 必须在 `POST /api/v1/agent/jobs/{job_id}/complete` 的可选字段 `disarm_results` 中，
按专项回报本 job 在 init 中开始执行建立足迹步骤的专项。条目键为专项，`result` 为下列六值之一，
条目同时保留步骤、退出码、原因与回读证据：

| `result` | 含义 |
|---|---|
| `confirmed` | 已确认：解除成功，可信探针本次回读无足迹 |
| `executed_unverified` | 已执行未验证：解除成功，组合没有可信验证 |
| `failed` | 失败：解除失败，或探针发现足迹 |
| `readback_failed` | 回读失败：解除动作完成，可信探针未取得读数 |
| `not_executed` | 未执行：解除没有开始 |
| `incomplete` | 未完成：解除被平台中断、缺少终态记录，或已建足迹而没有终态回报 |

Agent 不得把 `return_check.<family>` 的 init 检查条目放入终态 `disarm_results`。
控制面必须保持 job 测试结论与解除结果正交。控制面不得因解除失败改写 `status_reason` 或翻转 job 终态。
控制面只更新本 job 建立过足迹的专项；init 检查另走 §9.6 的入口。

代码入口：`backend/agent/contracts/device_return.py` 的 `note_footprint_started`、`make_disarm_result`；
`backend/agent/pipeline_engine.py` 的 `PipelineEngine._execute_lifecycle`、`_record_disarm_for_step`；
`backend/agent/pipeline_runner.py` 的 `execute_pipeline_run`；`backend/agent/api_client.py` 的 `_build_complete_payload`、`complete_job`；
`backend/services/agent_completion.py` 的 `complete_agent_job`、`apply_disarm_results`。
依据：ADR-0061 D1 第 2、5 条、D4；#3723 §3.5 v1.7.17。

### 9.2 解除执行与有界保护

Agent 必须在建立足迹后的每条结束路径上尝试解除，包括自然到点、abort、manual_exit、init/patrol 失败、
barrier 超时与优雅停机。Agent 处理 manual_exit 时可以跳过结果收取。Agent 不得因此跳过解除。
Agent 不得因普通取消、重复 abort、`ABORT_LOCAL` 或设备重连而丢弃排队的解除或终止执行中的解除。

优雅停机等待已开始的解除最多 20 秒；超时的解除以 `incomplete`、原因 `shutdown_disarm_window_elapsed` 写入本地 outbox。
Agent 写入停机 outbox 时必须先取 LocalDB `active_job_registry` 中该 job 的租约令牌，缺失时再取 `lease_renewer.get_fencing_token(job_id)`。
Agent 不得把 worker token 或 `active_job_tokens` 的值作为 fencing token。
两个来源都没有有效令牌时，Agent 必须记录 `shutdown_incomplete_outbox_skip_no_token` 并跳过该 job 的 outbox 写入。

Agent 必须按 job 冻结的实际步骤版本选择解除义务：旧 `powercycle_finish@1.0.x` 仍承担解除，
`powercycle_finish@1.1.0` 只收取，`powercycle_disarm` 承担解除。版本不明时 Agent 必须保守保留完整 teardown，
并记录 `unknown_legacy_version`。同 job 混用旧 finish 与新 disarm 时，Agent 必须按 pipeline 顺序执行全部启用的解除步骤。

解除排队使用 `WAITING_EXECUTION_SLOT` 加 `phase=queue`；执行使用 `EXECUTING_DISARM` 加 `phase=execute`，
不新增 Job 终态。控制面与 Agent 必须遵守以下预算与证据约束：

- 全部步骤共用排队预算 `Q=7200s`；`E_i` 为冻结的正整数 `timeout_seconds`，历史缺失或非法值取 `300s`，记录 `legacy_missing_wall_clock`。
- `T0` 取最早有效服务器退出触发；`D_job=T0+min(Q+ΣE_i,86400s)`，求和覆盖本次路径全部启用 teardown。
- 控制面首次收到步骤执行证据时冻结 `D_i=min(收到时刻+E_i,D_job)`；重试不重置 `E_i`，各次排队累计扣减 Q。
- Agent 排队存活证据与脚本实际 PROGRESS 分开取证；本地证据至少每 `15s` 推进，解除期间协调心跳间隔最多 `30s`。
  控制面以接收时刻判定两类证据的 `60s` 新鲜度；执行另要求执行心跳有效。extend-batch 不是唯一证据通道。
- Agent pump 对带 seq 的 PROGRESS 只计严格增加，对无 seq 的每条 PROGRESS 都计入；重复 seq 不刷新进度。
  控制面不得用 `updated_at`、续租成功或 Agent 自报时间代替存活或进度。
- Agent 在每个解除步骤启动前必须单次核对 `extend_lock`（超时 `5s`、不重试）；409 表示失租，记 `not_executed/lease_lost` 并停止解除。
  网络失败不阻止启动。Agent 取得 permit 并完成该核对后必须立即启动。Agent 不得等待阶段证据确认；本地执行窗口取 E_i 与最近 D_job 剩余时间的较小者。
- 控制面只在 host 心跳、租约有效期、token、boot 与设备占用均有效且证据新鲜、未到截止时保护 RUNNING；普通等待没有豁免。
  abort reaper、recycler 的 running/patrol/step-trace 候选与最终行锁/CAS 必须复读最新事实并使用同一政策。
- 控制面在 `job_instance.disarm_guard` 持久化锚点，Agent 在 LocalDB 活跃记录保存截止与序号。
  控制面与 Agent 不得因重启、重复/乱序回报或重复 abort 延长截止。
  控制面遇到服务器时钟回拨必须停用保护并记录 `clock_regressed`。Agent 无法恢复可信锚点时不得重建宽限。
- 任一适用截止到达时，Agent 必须停止尾段并记录义务。Agent 不得靠换步骤延长 job。
  保护因预算、证据或所有权失效后，控制面必须按无 guard 的现行规则判定回收与基础活性投影。控制面不得继续借 guard 到期时间推迟。
  控制面不得复活 UNKNOWN 或终态 job 来补偿解除缺口。

代码入口：`backend/agent/pipeline_engine.py` 的 `PipelineEngine.cancel`、`_run_step_with_permit`、`_teardown_lease_lost`、
`_begin_disarm_tail`、`_publish_disarm_phase`、`_execute_teardown_best_effort`，同文件的 `_pump_process`；
`backend/agent/recovery_executor.py` 的 `_cleanup_after_job_exit`；
`backend/agent/graceful_shutdown.py` 的 `shutdown_agent_runtime`、`_persist_incomplete_disarm_to_outbox`；
`backend/agent/contracts/device_return.py` 的 `select_disarm_steps`、`freeze_disarm_guard`、`receive_disarm_evidence`、`disarm_guard_deadline`；
`backend/agent/coordinator.py` 的 `HostRunCoordinator._loop`、`_tick`；
`backend/agent/registry/local_db.py` 的 `LocalDB.load_disarm_state`、`save_disarm_state`；
`backend/services/device_return.py` 的 `accept_job_disarm_evidence`、`guard_owner_valid`、`job_guard_deadline`；
`backend/scheduler/device_lease_reconciler.py` 的 `_reconcile_aborted_running_jobs`；
`backend/scheduler/recycler.py` 的 `recycle_once`、`_final_disarm_grace_blocks_write`；
`backend/services/plan_run_devices.py` 的 `running_heartbeat_deadline`。
依据：ADR-0061 D2 第 9 条、D3 第 1–4、7、8 条；#3723 §3.0 第 5 条（含 v1.7.13、v1.7.14）、§3.10（U10，#3795）。

### 9.3 平台终止与兼容推导

Agent 与控制面必须先识别平台墙钟/停滞终止（124/125）及信号中断（143/-15/137/-9），
将已开始的解除记为 `incomplete`，优先于成功 JSON、回读与普通失败。历史 trace 只有 124/125 时按平台保留码处理，
记录 `legacy_reserved_exit`；普通脚本失败仍为 `failed`。

控制面对无 `disarm_results` 的旧回报必须按实际步骤角色与 trace 的 `original_ts` 推导：
STARTED 无终态取 `incomplete`，真实 COMPLETED 最多取 `executed_unverified`，没有解除开始证据取 `not_executed`。
已建立足迹而没有终态回报时补 `incomplete`。同专项按最后真实执行结果取值，迟到 STARTED 与后续 SKIPPED 不覆盖已完成的结果。
控制面不得从 `job.status` 猜测设备已归还；未接入专项的 `incomplete` 同样转欠账，普通 `failed` 才沿用 D8 第 4 条的未验证过渡。

代码入口：`backend/agent/contracts/device_return.py` 的 `map_step_outcome_to_disarm_result`；
`backend/agent/pipeline_engine.py` 的 `PipelineEngine._record_disarm_for_step`；
`backend/services/disarm_derive.py` 的 `derive_disarm_results_from_traces`；
`backend/services/device_return.py` 的 `_supplement_incomplete_for_footprints`、`map_disarm_result_to_family_state`。
依据：ADR-0061 D1 第 6、9 条、D4 第 2 条、D8 第 4 条；#3723 §3.0 第 6 条。

### 9.4 四入口的统一核验

Agent 汇总与控制面必须使用共享 `probe_result_policy`，按平台、型号、权限模型、APK SHA、脚本版本与包 SHA
精确匹配附真机报告的登记组合，并核对 `boot_completed=1`。平台/型号来自设备事实；job 包身份来自冻结 pipeline 与 manifest，
init/清偿包身份来自回报的脚本名、版本经 manifest 派生。缺字段、权限 unknown 或自报 verified 都不产生可信确认。
`absent`、`not_installed` 不直接得到 `confirmed`；本批 1.0.8 的读取失败没有证明动作完成，正式值为 `failed`，不升级成 `readback_failed`。

控制面必须先按各入口的租约/token 规则核对所有权，再对不可信的 `confirmed/readback_failed` 分别处理：

- 普通 `/complete` 照常落终态与测试结论，该专项改按 trace 推导，不因核验失败整份返回 422。
- 迟到确认不关闭条目，不因此新增 4xx。
- 清偿与 init 检查对该专项返回 422 `UNVERIFIED_PROBE_RESULT`，包含 family、reason、expected/observed 与报告引用；
  被拒专项不改业务事实，同一回报的合法专项照常处理。非特权值 `executed_unverified/failed/incomplete/not_executed` 照常接收。

控制面必须对每个被替换或被拒的专项写 `unverified_probe_result` 诊断审计，保留入口、原值、替换值、原因与报告引用；
计数按审计聚合，同一回报的只读重放不重复写入。

代码入口：`backend/agent/contracts/device_return.py` 的 `probe_result_policy`、`probe_entry_response`；
`backend/services/device_return.py` 的 `evaluate_probe_entry`、`verify_job_results`、`try_apply_late_confirmed`、
`apply_discharge_sync`、`check_init_probe_result`、`audit_unverified_probe`、`audit_unverified_probe_async`；
`backend/api/routes/agent_device_return.py` 的 `agent_return_discharge`、`agent_init_return_check`。
依据：ADR-0061 D2 第 5、7、8 条；#3723 §3.8（含 v1.7.11、v1.7.12、v1.7.16）。

### 9.5 欠账生命周期

专项归还状态为 `returned/debt/unverified`；来源为 `job/init_check/discharge/override/stock`。
可写入 `device_return_debt` 的义务族由 `backend/agent/contracts/device_return.py::OBLIGATION_FAMILIES` 唯一登记，并区分为常驻足迹族与事件屏障族（如 `flash_integrity`）。
控制面不得为未在 `OBLIGATION_FAMILIES` 中登记的义务族写入 `device_return_debt` 条目。
控制面必须将全部专项的 `not_executed`、`incomplete`、已接入专项的 `readback_failed` 以及已接入专项中已拆分独立解除脚本的 `failed` 记为欠账。
对于未接入专项的 `failed` 以及已接入专项中实际执行未拆分旧 `finish` 脚本的 `failed`（ADR-0061 D2 第 11 条、D8 第 4 条），控制面必须将其记为 `unverified`，不得记为欠账。
设备聚合优先级为欠账＞未验证＞已归还。当任一已登记义务族（含常驻足迹族与事件屏障族）为欠账时，控制面必须将设备聚合归还状态判定为欠账。当不存在欠账且任一常驻足迹族为未验证或无记录、或任一已记录事件屏障族为未验证时，控制面必须将设备聚合归还状态判定为未验证。仅当全部常驻足迹族与全部已记录事件屏障族均为已确认时，控制面才可以将设备聚合归还状态判定为已归还。
归还状态只表示回读时刻的事实，派发时另有 init 检查。

欠账条目 `device_return_debt` 的 `source_kind` 只有 `job` 与 `stock`（阶段 B 初始化），与专项状态 source 的五种取值不同。
init 失败建立的条目仍来源于本 job。条目为 `open/closed`，关闭原因 `discharged/overridden`，关闭后保留原因与时间。
部分唯一索引 `uq_device_return_debt_open_source` 在 `state='open'` 时约束
`(device_id, family, source_kind, COALESCE(source_job_id, 0))` 唯一，与数据模型 §2 的索引一致。

控制面必须使终态处理、初始化、清偿、放行与退役在设备行锁下串行；涉及 job 的锁序为 Job → Device → Lease。
未退役设备有未关闭条目时，控制面必须保留恰一条 ACTIVE 租约；全部条目共用一条 `MAINTENANCE` 欠账租约
（holder=`platform`、reason=`归还欠账`），无自动到期回收。正在运行的其它占用继续持有原租约，释放时统一处理。
欠账租约的 `expires_at` 固定为 `datetime(9999, 1, 1, tzinfo=timezone.utc)`，只填充非空列，不作为回收依据。
该值在 UTC-12 至 UTC+14 的会话时区中都能解码，避免本地时间越过 Python 的年份上界（U9，#3793）。
控制面在通过任何路径（清偿、人工放行、迟到确认、原子交付核销或预登记撤销）关闭某义务族的最后一条未关闭欠账条目时，必须在同一数据库事务内更新 `device.return_state` 中该义务族的状态。控制面不得在某义务族已无未关闭欠账条目的情况下在 `device.return_state` 中残留 `state="debt"`。
控制面必须为每条未关闭欠账条目计算可清偿能力 `discharge_capability`（取值为 `auto_discharge`、`disarm_only_unverified`、`remediation_flash` 或 `manual_override_only`）。控制面必须在监控指标中按 `OBLIGATION_FAMILIES` 全部已登记义务族输出 `stp_device_return_debt_open{family}` 与停摆指标 `stp_device_return_debt_stalled{family, reason}`。
控制面在终态同一事务内经 `handle_job_lease_release` 或 `handle_job_lease_release_sync` 原地转换 JOB 租约并推进代次，
使旧 token 失效；没有欠账时才释放。reconciler 与紧急释放不得释放欠账租约。

代码入口：`backend/agent/contracts/device_return.py` 的 `OBLIGATION_FAMILIES`；
`backend/services/device_return.py` 的 `map_disarm_result_to_family_state`、`device_aggregate_return_state`、
`handle_job_lease_release`、`handle_job_lease_release_sync`、`_convert_active_job_to_debt_lease_sync`；
`backend/models/device_return_debt.py` 的 `DeviceReturnDebt`；
`backend/services/device_lease_emergency_release.py` 的 `release_terminal_job_lease`。
依据：ADR-0061 D1 第 3–8、10–11 条、D2 第 10–11 条、D3 第 5 条、D5 第 2–4、10 条、D7 第 4 条；#3723 §3.4.4；#4406 / #4407。

- **阻断派发**：控制面必须以 `device_return_debt` 原因拒绝欠账设备进入派发或链式继承；claim 的 ACTIVE 租约互斥继续有效。控制面仅可以对满足 ADR-0061 D5 第 12 条全部六项受控原子重刷前提的人工 `PlanRun` 豁免本阻断。
  入口：`backend/services/plan_dispatcher_sync.py::_classify_dispatch_devices_sync`、
  `backend/services/agent_claim.py::claim_jobs_for_host`；依据：ADR-0061 D5 第 1、9、12 条。
- **受控原子重刷原地交接**：控制面必须以 ADR-0061 D5 第 12 条全部六项条件作为受控原子重刷的唯一准入与认领门槛（设备未退役、未关闭欠账义务族严格等于 `{"flash_integrity"}`、唯一 `ACTIVE` 租约为 `MAINTENANCE` 欠账租约、来源 `JobInstance` 均以洁净脚本失败 `FAILED` 结束且不含 `force=true`/`UNKNOWN`/失租 `409`/优雅停机中断、人工触发 `run_type="MANUAL"` 且显式声明 `remediate_flash_integrity=true`、冻结 `plan_snapshot` 为纯原子交付刷机计划含 `vbus_cycle`，且目标 Agent host 协商支持 `atomic_commit` 与 `finishing_guard_v2`）。
  派发与准入期控制面必须确认该设备无任何活跃 `JobInstance`。
  在该修复 `JobInstance` 处于 `PENDING` 期间，控制面必须保持该设备的 `MAINTENANCE` 欠账租约不变。
  若该 `JobInstance` 在认领前被中止或取消，控制面必须保持原 `MAINTENANCE` 欠账租约零变动（此时不存在 `JOB` 租约，也不发生 `JOB → MAINTENANCE` 转换）。
  在 Agent host 认领该修复 `JobInstance` 时，控制面必须在无环锁序 `Host → JobInstance → Device → DeviceLease` 事务内复核上述全部条件以及「无除本条待认领 `PENDING` `JobInstance` 外的其他活跃 `JobInstance`」，并在同一事务内原地将该 `MAINTENANCE` 欠账租约原子转换为本 `JobInstance` 的 `ACTIVE JOB` 租约且单调递增 `device.lease_generation` 使原欠账租约令牌失效。
  原地转换完成之后，若该修复 `JobInstance` 通过合法 `/complete` 上报经核验的 `atomic_group_evidence`，控制面必须在终态事务内关闭该设备全部未关闭 `flash_integrity` 欠账条目并将 `device.return_state["flash_integrity"]` 更新为 `returned`（来源 `job`）。
  原地转换完成之后，若该修复 `JobInstance` 在未通过 C15.2 原子交付核验前以任何路径结束（含 `cancel_pre_registration` 按 `(request_id, source_job_id == job.id)` 仅撤销本 `JobInstance` 预登记义务），控制面必须保留前任未关闭欠账条目并经统一归还租约入口将该 `JOB` 租约原地转回 `MAINTENANCE` 欠账租约。
  依据：ADR-0061 D5 第 1、4、12 条；ADR-0063 D4 第 2、6 条、D5 第 2 条；ADR-0065 D3 第 21 条、D4 第 26、27、30 条；#4406 / #4407。
- **清偿**：可信 `confirmed` 关闭该专项全部未关闭条目；部分清偿保留共用租约，最后一个条目关闭才释放。
  `executed_unverified` 不关闭条目（§9.7）。控制面在心跳 `return_debts` 中不得下发自动清偿模式为 `none` 的义务族。控制面在心跳 `return_debts` 中必须保留 `disarm_only_unverified` 义务族的下发。Agent host 收到未支持义务族时必须去重记录 `return_debt_family_not_supported`。Agent host 清偿遇到 HTTP `422` 时必须记录 `unverified_rejected` 并输出 `return_debt_discharge_unverified_stalled`。
  入口：`backend/services/device_return.py::apply_discharge_sync`；依据：ADR-0061 D5 第 4、5 条。
- **迟到确认**：控制面只凭原 job、原 token 与可信 confirmed 关闭同源条目，不改 job 终态；重放不新增同源条目。
  入口：`backend/services/device_return.py::try_apply_late_confirmed`、`apply_late_confirmed`；依据：ADR-0061 D5 第 6 条。
- **人工放行**：Owner 或管理员可以经 `POST /api/v1/devices/{device_id}/return-override` 指定放行义务族（省略或空列表表示覆盖全部常驻足迹族及该设备当前存在未关闭欠账的事件屏障族），覆盖 `OBLIGATION_FAMILIES` 中全部允许人工放行的义务族。
  执行者必须填写 `reason_category` 与 `evidence_ref`。当放行范围包含未关闭 `flash_integrity` 欠账时，调用方必须额外显式提交目标 Agent host 无残留刷机进程确认标记，否则控制面必须拒绝放行请求。控制面必须在同一事务内关闭所选条目、将对应 `device.return_state` 记为 `unverified`（来源 `override`）并写 `device_return_override` 审计。控制面不得将人工放行结果记为 `returned`，且仅可以在最后一个未关闭条目关闭时释放欠账租约。API 使用 `require_admin`。
  入口：`backend/api/routes/devices.py::return_override_endpoint`、`backend/services/device_return.py::apply_override_sync`；依据：ADR-0061 D5 第 7 条、ADR-0065 D4 第 31 条、D6 第 5 条。
- **带欠账退役与取消退役**：只有欠账租约且无活跃 job/其它 ACTIVE 租约时，控制面可以执行退役，在同一事务内释放欠账租约，条目仍 open。
  取消退役时有 open 条目则同一事务重建欠账租约；退役状态本身阻断派发。
  入口：`backend/api/routes/devices.py::retire_device_endpoint`、`unretire_device_endpoint`，
  `backend/services/device_retirement.py::retire_device`、`unretire_device`，
  `backend/services/device_return.py::release_debt_lease_for_retirement_sync`、`restore_debt_lease_on_unretire_sync`；依据：ADR-0061 D5 第 8 条。
- **阶段 B 初始化**：控制面按各专项最近历史 job 映射状态，不初始化任何设备为已归还；空闲设备经 claim 同一获取机制建欠账租约，
  已被占用设备只写条目、不中断占用，释放时转换。重复执行保持幂等。
  入口：`backend/scripts/init_device_return.py::main`、`_process_one_device`，
  `backend/services/device_return.py::init_device_return_sync`；依据：ADR-0061 D1 第 7 条、D5 第 11 条。
  初始化与回退的窗口执行记录见[激活清单](../operations/2026-10-25-b6-device-return-activation-runbook.md)，生效结果见本文开头的证据链接。

### 9.6 U4 init 残留检查

本批只有 power-cycle 在 `ONBOARDED` 接入。Agent 必须在普通 job 任何建立足迹的计划步骤前，
用登记脚本及最低版本（`powercycle_disarm@1.0.8`）运行 probe。可信 `clear` 不再解除；其余未能可信确认无足迹的读数或组合，
先运行同版本 disarm，再按共享政策取正式值；平台中断或未执行直接以 init 失败结束。
Agent 对 `confirmed/executed_unverified` 继续 init，对 `failed/readback_failed/incomplete/not_executed` 以 init 失败结束。
包不可用时以 `package_unavailable` 失败，不上报归还结果、不改归还状态。

控制面在 host 心跳响应中声明可选 `return_init_check_available=true`。Agent 仅在声明后，
于继续 init 前经 `POST /api/v1/agent/jobs/{job_id}/return-check` 上报 `fencing_token` 与 `family_results`。
控制面核对本 job 的 JOB 租约，token 不符返回 409；核验规则见 §9.4。
合法 confirmed 关闭该专项全部条目，来源记 init_check，设备继续由本 job 租约占用；合法失败建立来源 job 的欠账条目，重放幂等。
confirmed 收到该专项 422 时，Agent 必须改报 executed_unverified 后继续；有界重试仍未送达则以 `init_check_unreported` 失败。

Agent 对每个专项至多上报一条 STARTED，并且恰好上报一条终态 trace（stage=`init`、step_id=`return_check.<family>`）；
通过时 event_type/status 为 COMPLETED，失败时为 FAILED。probe/disarm 子执行保存在终态 trace 的 metadata/output，
不分别上报 trace。init 检查未通过时，Agent 不得启动计划 teardown，终态 `teardown_status=SKIPPED`；
patrol 断点恢复时不重跑 init 检查，仍执行 teardown。该检查与终态载荷相互独立（§9.1）。

代码入口：`backend/agent/device_return.py` 的 `registered_step`、`execute_registered`、`run_init_checks`；
`backend/agent/pipeline_engine.py` 的 `PipelineEngine._check_init_returns`、`_execute_lifecycle`；
`backend/agent/api_client.py` 的 `report_init_return_check`；`backend/api/routes/heartbeat.py` 的 `_process_heartbeat_with_db`；
`backend/api/routes/agent_device_return.py` 的 `agent_init_return_check`；
`backend/services/device_return.py` 的 `apply_init_check_sync`、`check_init_probe_result`。
依据：ADR-0061 D1 第 5 条、D5 第 10 条、D6 第 1 条；#3723 §3.5 v1.7.15–v1.7.18。

### 9.7 U4 自动清偿

host 心跳的可选 `return_debts` 按设备携带 `device_id/serial/fencing_token/families`，只下发未退役且有欠账租约的条目。
Agent 未收到该字段时不动作；本批只执行已接入专项。设备重连、欠账 token 首次出现触发清偿；
failed/incomplete/not_executed 或回报未送达时至少间隔 30 分钟重试；executed_unverified 或收到 422 后不自动重试，等待重连或 token 变化。
Agent 只有在该设备没有本 Agent 活跃 job 且取得 OperationScheduler permit 后才执行，并在整个解除过程中持有 permit。

Agent 使用同一登记脚本最低版本的 disarm，经
`POST /api/v1/agent/devices/{device_id}/return-discharge` 回报欠账 token 与 `family_results`。
控制面先核对欠账 token（不符 409），再执行 §9.4 核验与 §9.5 清偿；Agent 收到 409 后必须丢弃该 token 的缓存且不再为其重试。
长期不可达或未接入专项的欠账保留，处置为恢复设备后清偿或人工放行，不以新建 PlanRun 为前提。

代码入口：`backend/services/device_return.py::open_debts_for_host_sync`、`apply_discharge_sync`；
`backend/api/routes/heartbeat.py::_process_heartbeat_with_db`；
`backend/agent/heartbeat_thread.py::HeartbeatThread._tick`；
`backend/agent/heartbeat_bindings.py::build_heartbeat_thread` 内的 `_on_devices_reconnected`；
`backend/agent/device_return.py::ReturnDebtConsumer.receive`、`reconnected`、`_schedule`、`_execute`；
`backend/agent/api_client.py::report_return_discharge`；`backend/api/routes/agent_device_return.py::agent_return_discharge`。
依据：ADR-0061 D5 第 5 条；#3723 §3.0 第 8 条、§3.5 v1.7.15 第 3 条。

### 9.8 版本交错兼容

控制面面对没有解除阶段证据的旧 Agent，沿用 v1.0 执行期续期，不伪造 queue 保护；已协商 guard 失效后不回落到更宽松的旧宽限。
Agent 发现旧控制面不支持阶段协议时沿用 v1.0 执行行为，记录 `disarm_protocol_unavailable`，不重建新保护。
旧控制面未声明 `return_init_check_available` 时，Agent 照常执行 init 检查与解除，不上报、不等待归还状态更新，解除失败仍使 init 失败；
未下发 `return_debts` 时不清偿。执行者不得在控制面与 Agent host 版本交错期间开展 B6 归还验收。

代码入口：`backend/core/job_timeout_config.py::disarm_grace_defers_reap`；
`backend/services/device_return.py::job_guard_deadline`；`backend/agent/coordinator.py::HostRunCoordinator._tick`；
`backend/agent/pipeline_engine.py::PipelineEngine._begin_disarm_tail`、`_refresh_disarm_guard`；
`backend/agent/device_return.py::run_init_checks`、`ReturnDebtConsumer.receive`。
依据：ADR-0061 D8 第 8 条、D6 第 1 条；#3723 §3.5 v1.7.15、§5。

---

## 10. ADR-0065 收尾护盾与刷机临界区

以下各条均为要求。执行者包括控制面、Agent 与声明了 `critical_section_guard` 的刷机脚本。

### 10.1 `FinishingGuard` 双类型语义

1. 控制面必须把有界收尾护盾统一承载为 `FinishingGuard`，且 `kind` 只允许
   `teardown_disarm`（A 类，后置解除）或 `atomic_commit`（B 类，不可中断临界区）。
2. 控制面必须把 Job 持久化 `status` 保持为 `RUNNING`；`finishing` 只作为只读 UI 投影，
   任何人不得新增持久化 `PlanRun.status` / `JobInstance.status` 枚举值。
3. 控制面与 Agent 必须把 `force=true` 视为覆盖普通护盾的强杀强度；任何人不得把旧版
   Agent 对 `force=true` 的拒绝伪装成强杀成功。

### 10.2 两阶段许可与 UDS 握手

1. Agent 必须在脚本首次不可逆硬件写入之前完成控制面两阶段握手：`pre_register` 成功后，
   再调用 `activate_permit`；本地租约/宿主心跳/预算余量不足时，Agent 必须拒绝向脚本
   写出 `grant`。
2. Agent 必须通过 Unix 域套接字向脚本提供同步门控，并以 `\n` 定界 JSON 行协议交换
   `enter` → `grant`/`deny` 与 `exit` → `ack`；脚本侧客户端不得把 EOF 半帧、非 JSON 或
   `request_id` 不匹配的响应当作 `grant`。
3. 当 Job 已协商 `atomic_commit` 且步骤需要临界区时，Agent 必须向子进程同时注入
   `STP_CRITICAL_SECTION_SOCK` 与 `STP_CRITICAL_SECTION_REQUIRED=1`。
4. 声明了 `critical_section_guard` 的脚本在 `STP_CRITICAL_SECTION_REQUIRED=1` 时必须
   阻塞等待 `grant`；脚本在收到 `deny`、套接字不可达、半帧或 `request_id` 不匹配时，
   必须零硬件写操作并以失败退出。
5. 脚本必须在持有宿主机刷机独占锁之后、第一次不可逆设备重启/进下载模式/端口写入之前
   发起 `enter`；脚本不得在固件缓存准备、`lock-wait`、`dry_run` 或只读预检之前发起
   `enter`。
6. 脚本在硬件刷写及必要烧录后校验完成后必须发送 UDS `{"op":"exit","request_id":...}`；
   若烧写已成功而 `exit` 时套接字断开，脚本必须记录日志且不得把已成功烧写改判失败。
7. 刷机脚本在发起 `enter` 时不得自行上报 `step_timeout_seconds`，脚本必须省略该字段或传 `None`。
8. 控制面在 `step_timeout_seconds` 为 `None` 时必须从冻结 `plan_snapshot` 成员的 `timeout_seconds` 取数，控制面必须以该冻结值计算临界区预算。

### 10.3 `atomic_group` 与 `skip_satisfies_delivery`

1. 实施者必须在刷机模板的 `lifecycle.init` 中为刷机步骤与紧随其后的 `oobe_skip` 标注
   同一 `atomic_group`；实施者不得把前置 `check_device` / `flash_preflight_*` 默认吞入
   `atomic_group`。
2. Agent 必须把 `atomic_group` 内返回 `skipped=true` 且未声明 `skip_satisfies_delivery=true`
   （或缺目标版本证据）的步骤判定为原子交付失败。
3. `oobe_skip` 默认不得设置 `skip_satisfies_delivery=true`；目标版本交付证据必须由主刷机
   步骤提供。

### 10.4 混合 Plan 排空与 `flash_integrity` 欠账

1. 对混合 Plan（`atomic_group` 之后仍有 `patrol` 等非原子阶段），Agent 在临界区已获批后
   收到普通 `abort` 时，必须先完成本机 `atomic_group`，再跳过 `patrol`，推进屏障并执行
   `teardown_disarm`（若有足迹），最终上报 `ABORTED` 且 `atomic_group_completed=true`。
2. 控制面必须在批准 `critical_section_enter` 预登记的同一事务内经 `OBLIGATION_FAMILIES` 持久化 `flash_integrity` 欠账条目。控制面不得绕过同机既有 B6 欠账提前释放设备。控制面仅可以在以下三种合法出口之一达成时关闭或撤销 `flash_integrity` 欠账条目，在此之前控制面不得关闭该条目：
   - 终态事务内取得完整且经核验的 `atomic_group_evidence` 后，控制面必须关闭该设备全部未关闭 `flash_integrity` 条目并更新 `device.return_state["flash_integrity"]` 为 `returned`（ADR-0065 D4 第 27 条）；
   - 收到合法 `cancel_pre_registration` 时，控制面必须按 `(request_id, source_job_id == job.id)` 仅撤销本 `JobInstance` 未触碰硬件的预登记条目，不得误清历史 `JobInstance` 欠账（ADR-0065 D3 第 21 条第 8 款）；
   - Owner 或管理员完成目标 Agent host 无残留刷机进程确认后执行显式人工放行时，控制面必须关闭所选 `flash_integrity` 条目并仅将 `device.return_state["flash_integrity"]` 更新为 `unverified`（ADR-0065 D4 第 31 条、D6 第 5 条）。

### 10.5 旧 Agent 滚动降级与 `force=true`

1. 当 Job 未协商 `atomic_commit`（脚本未声明 `critical_section_guard`、旧版 Agent 或旧版
   控制面）时，控制面与 Agent 必须退化为无临界区保护的现行 `abort` 行为，且不得伪造保护窗。
2. 脚本发布者不得把 `atomic_commit` 写入 `requires_agent_capabilities`；脚本必须在缺少
   `STP_CRITICAL_SECTION_REQUIRED=1` 时按无护盾旧兼容路径继续运行。
3. 控制面在下发给未协商 `atomic_commit` 的旧版 Agent 的响应副本中，必须剥离
   `atomic_group` 与 `skip_satisfies_delivery` 键，且不得改写库内持久化 `pipeline_def` /
   `plan_snapshot`。
4. 前端与控制面必须把 `force=true` 作为显式二次确认后的强杀；旧版 Agent 主机必须出现在
   `force_unsupported_hosts`，任何人不得把这些主机报成强杀成功。

代码入口：`backend/agent/critical_section.py`；`backend/agent/pipeline_engine.py` 环境注入与
排空分支；刷机脚本族 `flash_firmware_unisoc_bsl@1.0.11`、`flash_firmware_unisoc@1.0.8`、
`flash_firmware@1.4.7` 与模板 `flash_unisoc_bsl.json` / `flash_unisoc.json`。
依据：ADR-0065 D3.4–D3.5、D3.10、D3.14–D3.16、D3.23、D3.26、D5.1–D5.6；#4206 v2.0 U6。

---

> **关于本文的「最后更新」头部**：无机器校验（没有任何门禁把该日期与
> `git log -1 --format=%cs -- <本文件>` 对拍）。#3003 起 DOC-MAP 常驻义务要求改正文语义时同步
> 刷新本头部（做不到就删字段）；#2990 落地前正文已改多次而头部仍是 2026-07-15，即该义务写成前的漂证。
> 要么下次把它改成生成物（同 `environment-variables.md` 的附录块做法），要么按「可派生量不写死」（#2663）删掉。
