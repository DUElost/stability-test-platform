# ADR-0070：通用父子 PlanRun 树、子计划终态日志收齐与根级聚合边界

- 状态：**Proposed** v0.1（基于 `#4296` 需求与 `/grill-me` 对齐边界起草，待 Owner 评审裁决；`Accepted` 后按 ADR-0058 拆批实施）
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-12-01
- 版本记录：
  - v0.1（2026-12-01）：基于 `#4296` 与 2026-11-26 198 台 7D 长稳战役实证（`#1740–#1761`、`#1749/#1751/#1761` 孤立补跑）及代码基线 `origin/main@0b5e23b4d` 起草。
- 决策者：待 Owner 裁决；起草：Antigravity（本地工作面）
- 标签：PlanRun 树, 子计划, 链式执行, 日志收取, 根级聚合
- 归属域：n/a（PlanRun 执行树与日志收齐边界，不属于 semantic-ownership 域）
- 关联：
  [ADR-0020](./ADR-0020-plan-step-one-shot-migration.md)（`Plan` / `PlanRun` / `parent_plan_run_id` / `root_plan_run_id` 链式模型）；
  [ADR-0023](./ADR-0023-script-traceability.md)（`plan_snapshot` 派发期不可变快照）；
  [ADR-0028](./ADR-0028-device-log-event-and-continuous-upload.md)（DLE 与 `PlanRun FAILED` 触发上送）；
  [ADR-0048](./ADR-0048-execution-status-semantics-v2.md)（`PARTIAL_SUCCESS` 与不断链口径）；
  [ADR-0052](./ADR-0052-terminal-fact-parent-aggregation-decoupling.md)（终态聚合与后置副作用解耦）；
  [ADR-0058](./ADR-0058-planned-batch-execution.md)（批次交付流程）；
  [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md)（契约写作约定）；
  `#4296`（通用子计划与根级日志/报错汇总）、`#4299`（`/issue-tracker` 按根树自动展开与跨平台 Jira 表单，独立后续单）、`#4199`/`#4174`（B11 Jira Handoff）；
  `backend/models/plan_run.py`、`backend/services/plan_chain_trigger.py`、`backend/scheduler/plan_chain_reconciler.py`、`backend/services/plan_dispatcher_sync.py`、`backend/agent/contracts/evidence_layout.py`

---

## 1. 背景与现场实证（基线 `origin/main@0b5e23b4d`）

### 1.1 现网痛点

在 2026-11-26 启跑的 198 台 7D 长稳专项（`#1740–#1761`）中，现有「单次 `PlanRun` 固定快照 + 仅支持顺序终态续链」模型暴露出三类问题：

1. **掉线/失败设备无法归队，被迫产生孤立 `PlanRun`**：当少量设备在 `init_return_check` / `barrier_timeout` 失败或中途因 KE 重启离线后恢复 `ONLINE`，运维只能另起孤立 `PlanRun`（如 `#1749` 补 `#1740`、`#1751` 补 `#1742`、`#1761` 补 `#1758`）。这些补跑 Run 的 `root_plan_run_id` 指向自身，与原计划血缘断裂。
2. **链式触发与子计划形态单一**：`backend/services/plan_chain_trigger.py` 当前只支持整单进入 `TRIGGERABLE_TERMINAL_STATUSES = {"SUCCESS", "PARTIAL_SUCCESS"}` 时按 `Plan.next_plan_id` 顺延，且 `PlanRun` 唯一索引 `uniq_plan_run_chain_child`（`backend/models/plan_run.py:115-121`）限制同一 `(parent_plan_run_id, plan_id)` 在 `parent_plan_run_id IS NOT NULL` 时只能存在 1 条子 Run。
3. **日志收取与后续提单的根级口径割裂**：对于长稳测试，设备单次成功或失败属于次要指标，**核心目标是在每个子计划终态（或手工触发）时收齐设备日志，并让同一主计划树下所有主/子 Run 的日志、AEE 事件与报错天然归集到主 `PlanRun` 名下**，供后续 `/issue-tracker` 与 Monkey 结果收取 → Jira 清单生成（`#4299`）直接消费。

### 1.2 既有底座与可复用资产

- `PlanRun` 已具备 `parent_plan_run_id`、`root_plan_run_id`、`chain_index`、`next_plan_triggered` 四列；
- `EvidencePublication`、`CompatRerunSupply` 与 `backend/agent/contracts/evidence_layout.py`（`primary_folder_name(root_plan_run_id, ...)`）已以 `root_plan_run_id` 作为归档根标识；
- `PlanRunSummaryOut` 与 `PlanRunDetailOut` 已暴露 `parent_plan_run_id` 与 `root_plan_run_id`。

---

## 2. 备选方案对比

| 方案 | 做法 | 优点 | 缺点 / 结论 |
|---|---|---|---|
| **方案 A（本文采纳）**：通用父子 `PlanRun` 树 | 复用并扩展 `PlanRun` 的 `parent_plan_run_id / root_plan_run_id`，通过新增 `chain_role` 支持派生（`sequence` / `catchup` / `fallback` / `append`）与事后挂载（`manual_attach`），严守 `plan_snapshot` 不可变 | 零新增顶层 Campaign 表，天然复用既有 `root_plan_run_id` 归档与链式骨架，兼顾派生与事后归并 | 需收窄 `uniq_plan_run_chain_child` 仅限 `sequence`，并明确事后挂载不搬迁物理目录 |
| 方案 B：向在跑 `PlanRun` 原地插入新 `JobInstance` | 恢复设备直接向原 `PlanRun` 追加 Job | 单 Run ID 不变 | **拒绝**：破坏 `plan_snapshot`、`PlanRunHost`、`PlanRunTargetDevice` 与 `total_job_count` 不可变及 ADR-0052 聚合不变量 |
| 方案 C：在 `PlanRun` 之上新建独立 `Campaign` 容器表 | 所有 `PlanRun` 挂到 `campaign_id` | 层级概念清晰 | **暂不采纳**：需重写 `evidence_layout`、`PlanRun` 详情、现有链式面板与 B11/B14 全部 `root_plan_run_id` 锚点，迁移成本过高 |

---

## 3. 决策（Decision）

> 本节规则句按 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 书写。

### D1. 通用父子 `PlanRun` 树与 `chain_role` 语义

1. 实施者必须在 `PlanRun` 上新增 `chain_role`（非空字符串或枚举，规范值集合为 `{"root", "sequence", "catchup", "fallback", "append", "manual_attach"}`）与可选 `target_device_scope` 字段，用于区分根计划与各类子计划的产生来源。
2. 控制面创建根 `PlanRun`（`parent_plan_run_id IS NULL`）时，必须将 `chain_role` 设为 `"root"`；`root_plan_run_id` 为 `NULL` 时，读路径与树解析器必须将其视为自身 `id`（等效根标识）。
3. 控制面派生任意子 `PlanRun` 时，必须同步写入 `parent_plan_run_id` 与祖先链的 `root_plan_run_id`（不得新建孤立 `root_plan_run_id = self`），且不得修改父 `PlanRun` 或同树其他在跑 `PlanRun` 的 `plan_snapshot`、`PlanRunHost` 或 `JobInstance` 集合。
4. 控制面不得向任何处于运行中或已终态的 `PlanRun` 原地插入新的 `JobInstance`；一切掉队补跑、阶段续链、失败兜底与设备追加均必须通过新建子 `PlanRun` 承载。

### D2. 唯一索引与并发占用边界

1. 实施者必须将数据库部分唯一索引 `uniq_plan_run_chain_child`（`(parent_plan_run_id, plan_id)`）的适用谓词收窄为 `parent_plan_run_id IS NOT NULL AND chain_role = 'sequence'`。
2. 调度器触发 `chain_role = "sequence"` 自动顺序链时，必须继续遵守单父单 `plan_id` 幂等防重约束；控制面派生 `catchup` / `append` / `fallback` 或执行 `manual_attach` 时，可以同一 `parent_plan_run_id` 与同 `plan_id` 创建多个子 `PlanRun`。
3. 派发与抢占冲突控制面与 Agent 必须继续以 `device_leases` 作为唯一设备独占事实源；子计划创建请求中如包含仍被父计划或其他活跃租约占用的设备，控制面必须按既有准入/冲突语义拒绝或排队，不得强行剥夺父计划在跑设备。

### D3. 子计划派生与事后归并挂载边界

1. 控制面必须提供从父 `PlanRun` 派生子计划的入口（例如 `POST /api/v1/plan-runs/{id}/children` 或 `/catchup`），允许调用方显式指定目标设备子集（或快捷筛选父计划内 `FAILED` / `ABORTED` 且当前 `ONLINE` 设备）、目标 `Plan`（默认同父 `Plan`）、`chain_role`（`catchup` / `append`）及可选 `timeout_seconds`（支持固定值或按根计划剩余窗口换算）。
2. 控制面必须提供将历史已创建的独立 `PlanRun` 事后归并挂载到指定目标父/根 `PlanRun` 的入口（标记 `chain_role = "manual_attach"`），并按以下不变量校验：
   - 控制面必须校验挂载目标 `PlanRun` 存在且挂载后不得形成父子环；
   - 如果被挂载 `PlanRun` 自身已有下游子孙节点，控制面必须拒绝挂载或递归同步更新其整棵子树的 `root_plan_run_id`（一期建议拒绝非叶孤立树之外的跨树重挂，或明确只允许整棵子根重挂）；
   - 控制面执行事后挂载时，不得搬迁、重命名或删除中心存储上已归档的物理目录与历史 `EvidencePublication.primary_folder` 记录；跨 Run 聚合与下游导出必须通过 `PlanRun` 树血缘解析完成。

### D4. 链式执行策略与失败兜底（`sequence` / `fallback`）

1. `Plan` 在保留 `next_plan_id`（顺序链）的同时，可以配置 `on_fail_plan_id`（失败兜底链）及子计划设备过滤策略（如按父 Run 终态设备筛选 `all` / `succeeded_only` / `failed_only`）。
2. 调度器（`plan_chain_trigger` 与 `plan_chain_reconciler`）在父 `PlanRun` 达到终态并完成 ADR-0052 父终态聚合提交后，如果命中已配置的 `next_plan_id` 或 `on_fail_plan_id` 规则，必须以对应 `chain_role`（`"sequence"` 或 `"fallback"`）创建子 `PlanRun` 并继承 `root_plan_run_id`。
3. 如父 `PlanRun` 中仅部分设备失败、其余设备成功，控制面按配置的设备过滤策略筛选子计划目标设备；无可派发目标设备时，调度器必须记录跳过原因且不得创建空 `PlanRun`。

### D5. 子计划终态日志收齐不变量（核心原则）

1. 任何子 `PlanRun`（含 `catchup`、`sequence`、`fallback`、`append`）进入任意终态（`SUCCESS`、`PARTIAL_SUCCESS`、`FAILED`、`ABORTED`）后，控制面必须确保按既定策略自动触发设备日志扫描与上送收口（不得因 `PlanRun.status == 'FAILED'` 跳过该 Run 的设备日志采集与归档）。
2. 控制面必须保留并支持对主 `PlanRun` 及任意子 `PlanRun` 手工触发日志扫描，作为网络恢复或延迟上传后的兜底补扫路径。
3. 控制面与前端在结果收取维度必须将设备 `COMPLETED` / `FAILED` 视为执行状态标注而非日志收取前提；只要设备产生了本地日志或 AEE 事件，日志扫描与根级归并就必须覆盖该设备。

### D6. 根级聚合视图与下游工作流接口预留（对齐 `#4299`）

1. 控制面必须提供基于 `root_plan_run_id` 的根级树聚合读接口，返回该根计划下的全部主/子 `PlanRun` 节点、`chain_role`、各节点日志扫描状态、汇总报错列表以及按 `(root_plan_run_id, device_id)` 归并后的最新设备视图。
2. 控制面必须提供稳定的「根树 `PlanRun` ID 列表解析」读接口或服务函数（输入 `root_plan_run_id`，按拓扑序返回含根及所有子孙在内的完整 `plan_run_ids`），供 `#4299`（`/issue-tracker` 与 `/api/v1/jira/handoff`）直接展开整棵树消费；本 ADR 不在同批改造 `/issue-tracker` 表单生成与 UNISOC Jira 导出本身（该部分归 `#4299` 独立交付）。

---

## 4. 风险与兼容性影响

1. **历史数据回填**：存量 `PlanRun` 需在迁移时对 `chain_role` 按 `parent_plan_run_id IS NULL -> 'root'`、`parent_plan_run_id IS NOT NULL -> 'sequence'` 回填（纯 additive 列 + 默认值，支持在线平滑迁移）。
2. **`root_plan_run_id` 一致性**：对于历史非链式 `PlanRun`，部分行 `root_plan_run_id` 为 `NULL`；树查询与聚合服务必须统一按 `COALESCE(root_plan_run_id, id)` 或显式树遍历处理，不得假设存量根行 `root_plan_run_id` 恒非空。
3. **事后挂载的物理目录路径**：若历史孤立 `PlanRun`（如 `#1749`）当初以 `root_plan_run_id = 1749` 归档过证据，事后挂载到 `#1740` 后，其数据库 `root_plan_run_id` 变为 `1740`，但已归档文件仍在原目录下。因此任何下游打包/导出服务（`#4299`）必须按 `plan_run_ids` 集合或 `EvidencePublication` 自身记录的 `primary_folder` 读取，不得盲目假设全树所有历史文件都在根 ID 前缀目录下。

---

## 5. 验收与后续拆分建议（`Proposed → Accepted` 门槛）

本 ADR 由 Owner 裁决转 `Accepted` 后，建议按 ADR-0058 拆分为 4 个独立实施单元（不阻塞 `#4299` 独立排期）：

1. **U1（数据模型与迁移）**：`PlanRun.chain_role` / `target_device_scope`、`Plan.on_fail_plan_id`、收窄 `uniq_plan_run_chain_child`、存量回填迁移与 Schema 契约。
2. **U2（子计划派生与事后归并服务 + API）**：`POST /plan-runs/{id}/children`（含 `catchup` / 剩余时长计算）与 `POST /plan-runs/{id}/attach-child`（防环/树更新/零物理搬迁），以及根树解析读接口。
3. **U3（链式兜底触发与终态日志扫描保障）**：`plan_chain_trigger` / `reconciler` 支持 `on_fail_plan_id` 与子集过滤，确保所有子计划终态（含 `FAILED`）触发日志扫描收齐。
4. **U4（前端根级聚合视图与运维入口）**：`PlanRunDetailPage` 展示主/子 `PlanRun` 树、汇总报错、一键派生补跑子计划与事后归并挂载入口。
