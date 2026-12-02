# ADR-0070：通用父子 PlanRun 树、子计划终态日志收齐与根级聚合边界

- 状态：**Accepted** v1.0（2026-12-02 经 PR #4313 第 2 轮独立复核通过，并由 Owner 同日裁决接受且定清两项非阻塞语义；按 ADR-0058 拆批待实施）
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-12-01
- 版本记录：
  - v1.0（2026-12-02）：PR #4313 第 2 轮独立复核通过，Owner 同日裁决转 `Accepted`，并吸收两项非阻塞语义定稿：① `PARTIAL_SUCCESS` 下 `next_plan_id` 与 `on_fail_plan_id` 并行各自独立触发与幂等防重（新增 `fallback_plan_triggered`、合并图环路校验与 `uniq_plan_run_chain_child` 按 `chain_role IN ('sequence', 'fallback')` 防重）；② `manual_attach` 保留原 `PlanRun.run_type` 不变。
  - v0.2（2026-12-02）：响应 `#4296#issuecomment-7333221212` 全部 4 项阻塞发现与非阻塞建议：① D4/D5 对齐 `PlanRunStatus`（移除 `ABORTED`）、ADR-0048（设备失败落 `PARTIAL_SUCCESS`、`abort` 才落 `FAILED`）与 ADR-0028/0032（`should_trigger_dedup` 已对 `FAILED` 自动走 `scan → upload`，显式区分 `scan/upload` 与 `run_merge_sync` `merge`）；② D3.2 确立 `EvidencePublication.root_plan_run_id` 为发布期不可变物理锚点，移除不存在的 `primary_folder` 列名，收口一期 `manual_attach` 仅限无子孙的终态孤立 `PlanRun`，并同步约束 `evidence_publication.py`、`compat_rerun.py`、`compat_rerun_supply.py` 与 `evidence_layout.parse_evidence_rel_path`；③ D2 明确列出 `uniq_plan_run_chain_child`、`plan_chain_reconciler.py`、`plan_chain_trigger.py` 与 `plan_run_chain.py` 四处必须收窄至 `chain_role = 'sequence'` 的线性链强假设调用点；④ 按 ADR-0059 逐句重写 `§3 决策` 规则句，并补齐 `run_type` 映射、剩余时长 `<= 0` 拒绝、`manual_attach` 审计/可逆性、独立 retention 与 `#4299` 批量上限衔接。
  - v0.1（2026-12-01）：基于 `#4296` 与 2026-11-26 198 台 7D 长稳战役实证（`#1740–#1761`、`#1749/#1751/#1761` 孤立补跑）及代码基线 `origin/main@0b5e23b4d` 起草（PR #4301）。
- 决策者：Owner（2026-12-02 裁决接受）；起草：Antigravity（本地工作面）
- 标签：PlanRun 树, 子计划, 链式执行, 日志收取, 根级聚合
- 归属域：n/a（PlanRun 执行树与日志收齐边界，不属于 semantic-ownership 域）
- 关联：
  [ADR-0020](./ADR-0020-plan-step-one-shot-migration.md)（`Plan` / `PlanRun` / `parent_plan_run_id` / `root_plan_run_id` 链式模型）；
  [ADR-0023](./ADR-0023-script-traceability.md)（`plan_snapshot` 派发期不可变快照）；
  [ADR-0028](./ADR-0028-device-log-event-and-continuous-upload.md)（DLE 与 `PlanRun FAILED` 触发 `scan → upload`）；
  [ADR-0048](./ADR-0048-execution-status-semantics-v2.md)（`PARTIAL_SUCCESS` 与 `FAILED` 终态语义）；
  [ADR-0052](./ADR-0052-terminal-fact-parent-aggregation-decoupling.md)（终态聚合与后置副作用解耦）；
  [ADR-0058](./ADR-0058-planned-batch-execution.md)（批次交付流程）；
  [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md)（契约写作约定）；
  `#4296`（通用子计划与根级日志/报错汇总）、`#4299`（`/issue-tracker` 按根树自动展开与跨平台 Jira 表单，独立后续单）、`#4199`/`#4174`（B11 Jira Handoff）；
  `backend/models/plan_run.py`、`backend/models/enums.py`、`backend/models/issue_fact.py`、`backend/services/plan_run_aggregation.py`、`backend/services/plan_chain_trigger.py`、`backend/services/plan_run_chain.py`、`backend/scheduler/plan_chain_reconciler.py`、`backend/services/dedup_scan.py`、`backend/services/evidence_publication.py`、`backend/services/compat_rerun.py`、`backend/services/compat_rerun_supply.py`、`backend/agent/contracts/evidence_layout.py`

---

## 1. 背景与现场实证（基线 `origin/main@50564683b`）

### 1.1 现网痛点

在 2026-11-26 启跑的 198 台 7D 长稳专项（`#1740–#1761`）中，现有「单次 `PlanRun` 固定快照 + 仅支持顺序终态续链」模型暴露出三类问题：

1. **掉线/失败设备无法归队，被迫产生孤立 `PlanRun`**：当少量设备在 `init_return_check` / `barrier_timeout` 失败或中途因 KE 重启离线后恢复 `ONLINE`，运维只能另起孤立 `PlanRun`（如 `#1749` 补 `#1740`、`#1751` 补 `#1742`、`#1761` 补 `#1758`）。这些补跑 Run 的 `root_plan_run_id` 指向自身，与原计划血缘断裂。
2. **链式触发与线性单子假设耦合**：
   - `backend/models/enums.py:22-31` 定义 `PlanRunStatus` 终态集合为 `{"SUCCESS", "PARTIAL_SUCCESS", "FAILED"}`（`ABORTED` 仅属于 `JobStatus`）；
   - `backend/services/plan_run_aggregation.py:37-58`（ADR-0048）规定仅 `aborted > 0 or abort_requested` 落 `FAILED`，设备失败（`failed_only > 0`）落 `PARTIAL_SUCCESS`；
   - `backend/models/plan_run.py:115-121`（`uniq_plan_run_chain_child`）、`backend/scheduler/plan_chain_reconciler.py:27-46`、`backend/services/plan_chain_trigger.py:77-83,414-464` 与 `backend/services/plan_run_chain.py:64-90` 均隐式假设「单父单子线性链」。
3. **日志收取（`scan/upload` vs `merge`）与物理归档锚点边界**：
   - `backend/services/dedup_scan.py:1758-1773`（`should_trigger_dedup`）已对 `SUCCESS / PARTIAL_SUCCESS / FAILED` 全部自动触发 `scan → upload`；真正跳过 `FAILED` 的是 `run_merge_sync` 中的控制面 `merge`（`dedup_scan.py:552-559` 返回 `"skipped_failed"`，仅在 `allow_failed=True` 时放行）；
   - `EvidencePublication`（`backend/models/issue_fact.py:278-290`）无 `primary_folder` 列，物理目录锚点由 `EvidencePublication.root_plan_run_id`、`collection_folder` 与 `destination_rel_path` 表达，且 `compat_rerun.py:605`、`compat_rerun_supply.py:319` 与 `evidence_publication.py:110-114` 均从 `PlanRun.root_plan_run_id` 取值传给 `evidence_layout.parse_evidence_rel_path`（前缀不等即抛 `EvidenceLayoutError`）。

---

## 2. 备选方案对比

| 方案 | 做法 | 优点 | 缺点 / 结论 |
|---|---|---|---|
| **方案 A（本文采纳）**：通用父子 `PlanRun` 树 | 复用并扩展 `PlanRun` 的 `parent_plan_run_id / root_plan_run_id`，通过 `chain_role` 区分 `root`/`sequence`/`catchup`/`fallback`/`append`/`manual_attach`，并将 `EvidencePublication.root_plan_run_id` 确立为不可变物理锚点 | 零新增顶层 Campaign 表，兼容既有链式与归档底座，同时支持派生与事后归并 | 需收窄 4 处 `sequence` 线性链假设调用点，并在读/补扫路径改读 `EvidencePublication.root_plan_run_id` |
| 方案 B：向在跑 `PlanRun` 原地插入新 `JobInstance` | 恢复设备直接向原 `PlanRun` 追加 Job | 单 Run ID 不变 | **拒绝**：破坏 `plan_snapshot`、`PlanRunHost`、`PlanRunTargetDevice` 与 `total_job_count` 不可变及 ADR-0052 聚合不变量 |
| 方案 C：新建独立 `Campaign` 容器表 | 所有 `PlanRun` 挂到 `campaign_id` | 层级概念清晰 | **暂不采纳**：需重写 `evidence_layout`、`PlanRun` 详情与现有链式面板的全部 `root_plan_run_id` 锚点 |

---

## 3. 决策（Decision）

> 本节规则句按 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 书写。

### D1. 通用父子 `PlanRun` 树与 `chain_role` 语义

1. 实施者必须在 `PlanRun` 上新增 `chain_role`（非空字符串，规范值集合为 `{"root", "sequence", "catchup", "fallback", "append", "manual_attach"}`）与可选 `target_device_scope` 字段，用于区分根计划与各类子计划的产生来源。
2. 控制面创建根 `PlanRun`（`parent_plan_run_id IS NULL`）时，必须将 `chain_role` 设为 `"root"`。
3. 读路径与树解析器遇到 `root_plan_run_id` 为 `NULL` 的 `PlanRun` 时，必须将其等效根标识解析为该 `PlanRun` 自身的 `id`。
4. 控制面派生任意子 `PlanRun` 时，必须同步写入 `parent_plan_run_id` 与祖先链的 `root_plan_run_id`，且不得新建孤立的 `root_plan_run_id = self`。
5. 控制面派发 `catchup` 或 `append` 形态的新子 `PlanRun` 时，必须将 `PlanRun.run_type` 设为 `"MANUAL"`；调度器自动触发 `sequence` 或 `fallback` 子 `PlanRun` 时，必须将 `PlanRun.run_type` 设为 `"CHAIN"`；控制面执行 `manual_attach` 时，必须保留原 `PlanRun.run_type` 不变（不得覆写历史 `"SCHEDULE"` / `"MANUAL"` 来源）。
6. 控制面不得向任何处于运行中或已终态的 `PlanRun` 原地插入新的 `JobInstance`，也不得修改父 `PlanRun` 或同树其他 `PlanRun` 的 `plan_snapshot`、`PlanRunHost` 或 `PlanRunTargetDevice` 集合。

### D2. 唯一索引收窄与线性链调用点隔离

1. 实施者必须将数据库部分唯一索引 `uniq_plan_run_chain_child` 更新为覆盖 `(parent_plan_run_id, plan_id, chain_role)` 且适用谓词收窄为 `parent_plan_run_id IS NOT NULL AND chain_role IN ('sequence', 'fallback')`。
2. 实施者必须将以下三处线性顺序链逻辑的查询过滤条件收窄为 `chain_role = 'sequence'`：
   - `backend/scheduler/plan_chain_reconciler.py` 中的 `child_exists` 子查询；
   - `backend/services/plan_chain_trigger.py` 中的 `_rollback_chain_trigger_*` 与 `_chain_missing_segments`；
   - `backend/services/plan_run_chain.py` 中的 `build_plan_run_chain` 线性链尾展开逻辑。
3. 调度器触发 `chain_role = "sequence"` 或 `"fallback"` 自动链时，必须各自独立遵守单父单 `chain_role` 幂等防重约束（分别由 `next_plan_triggered` 与 `fallback_plan_triggered` 承载）。
4. 控制面派生 `catchup`、`append` 或执行 `manual_attach` 时，可以同一 `parent_plan_run_id` 与同一 `plan_id` 创建或挂载多个子 `PlanRun`。
5. 控制面与 Agent 必须继续以 `device_leases` 作为唯一设备独占事实源；当子计划创建请求包含仍被活跃租约占用的设备时，控制面必须按既有准入或冲突语义拒绝或排队，不得强制剥夺父 `PlanRun` 在跑设备。

### D3. 子计划派生、事后归并挂载与物理归档不变性

1. 控制面必须提供从父 `PlanRun` 派生子计划的入口（如 `POST /api/v1/plan-runs/{id}/children`）；调用方可以指定目标设备子集（或快捷筛选父 `PlanRun` 内 `FAILED`/`ABORTED` 作业对应的当前 `ONLINE` 设备）、目标 `Plan`（默认同父 `Plan`）、`chain_role`（`"catchup"` 或 `"append"`）与可选 `timeout_seconds`（固定正整数或按根 `PlanRun` 剩余窗口换算）。
2. 当调用方选择按根 `PlanRun` 剩余窗口换算时长且剩余秒数 `<= 0` 时，控制面必须拒绝创建该 `catchup` 子 `PlanRun`（要求显式正整数 `timeout_seconds`），不得创建 `timeout_seconds <= 0` 的 `PlanRun`。
3. 控制面必须提供将历史已终态的孤立 `PlanRun` 事后挂载归并到目标父 `PlanRun` 的入口（将 `chain_role` 置为 `"manual_attach"`），并按以下规则校验与落账：
   - 仅具备管理员或对应项目写权限的用户可以执行 `manual_attach` 与解绑（`detach`）操作，且控制面必须写入 `AuditLog` 审计记录；
   - 控制面必须校验目标父 `PlanRun` 存在且被挂载 `PlanRun` 处于终态（`SUCCESS`、`PARTIAL_SUCCESS` 或 `FAILED`），不得挂载仍在 `QUEUED`/`PRECHECK`/`RUNNING` 的 `PlanRun`；
   - 控制面一期必须拒绝挂载自身已拥有下游子 `PlanRun` 的非叶 `PlanRun`，且必须校验挂载后不得形成父子环；
   - 控制面必须提供可逆的 `detach` 入口，将 `manual_attach` 子 `PlanRun` 恢复为 `parent_plan_run_id = NULL`、`root_plan_run_id = self.id`、`chain_role = "root"`。
4. 控制面与 Agent 必须将 `EvidencePublication.root_plan_run_id` 确立为发布时刻冻结的不可变物理目录锚点：
   - 控制面执行 `manual_attach` 或 `detach` 时，不得修改既有 `EvidencePublication.root_plan_run_id` 行，也不得搬迁、重命名或删除中心存储上已归档的物理目录；
   - `backend/services/evidence_publication.py` 执行补扫或再发布时，如果该 `PlanRun` 已存在 `EvidencePublication` 行（或历史物理归档前缀），必须沿用既有物理锚点写入，不得因 `PlanRun.root_plan_run_id` 变更而分裂同 Run 物理前缀；
   - `backend/services/compat_rerun.py`、`backend/services/compat_rerun_supply.py` 与下游读路径校验 `evidence_layout.parse_evidence_rel_path` 时，必须传入该记录自身的 `EvidencePublication.root_plan_run_id`（不得假定 `EvidencePublication.root_plan_run_id == PlanRun.root_plan_run_id`）。

### D4. 链式执行策略与设备失败兜底链（`sequence` / `fallback`）

1. 运维在编排 `Plan` 时，可以在保留 `next_plan_id`（顺序链）的同时配置 `on_fail_plan_id`（失败兜底链）及子计划目标设备过滤规则（`all`、`succeeded_only` 或 `failed_only`）；控制面在创建或更新 `Plan` 时，必须对 `next_plan_id` 与 `on_fail_plan_id` 组成的有向合并图执行环路校验并拒绝成环配置。
2. 调度器（`plan_chain_trigger` 与 `plan_chain_reconciler`）在父 `PlanRun` 达到终态并完成 ADR-0052 父终态聚合提交后，如果该父 `PlanRun` 存在人工中止标志（`abort_requested=True` 或 `aborted_job_count > 0`，即 ADR-0048 语义下的 `FAILED`），不得触发 `next_plan_id`（`sequence`）或 `on_fail_plan_id`（`fallback`）。
3. 当父 `PlanRun` 未发生人工中止且 `failed_job_count > 0`（ADR-0048 语义下的 `PARTIAL_SUCCESS`）时，如果同时配置了 `next_plan_id` 与 `on_fail_plan_id`，调度器必须相互独立地并行评估并触发两者（`next_plan_id` 由 `next_plan_triggered` 承载幂等防重，`on_fail_plan_id` 由 `fallback_plan_triggered` 承载幂等防重且仅针对 `failed_only` 设备子集），两者不得互斥阻塞。
4. 调度器在执行设备过滤后如果待派发目标设备集为空，必须记录跳过原因并结束本次触发，不得创建空设备集 `PlanRun`。

### D5. 子计划终态日志 `scan/upload` 与 `merge` 语义（核心原则）

1. 任何子 `PlanRun`（含 `catchup`、`sequence`、`fallback`、`append`）进入任意终态（`SUCCESS`、`PARTIAL_SUCCESS`、`FAILED`）后，控制面必须按 ADR-0028 既定通道（`should_trigger_dedup`）自动触发 `scan → upload` 收取设备日志与 AEE 事件。
2. 当子 `PlanRun` 以 `FAILED` 结束时，控制面在自动路径上遵循 ADR-0028 现有 `run_merge_sync` 口径默认跳过自动 `merge`（返回 `"skipped_failed"`）；运维可以通过手工 `merge` 入口（`allow_failed=True`）补齐汇总，且当 `Plan` 显式配置了允许失败子计划自动归并策略时，控制面可以在非人工中止场景下以 `allow_failed=True` 触发 `merge`。
3. 控制面必须保留并支持对主 `PlanRun` 及任意子 `PlanRun` 手工触发日志扫描（`scan → upload → merge`）。
4. 控制面与前端在日志收取维度必须将设备或 Job 的 `COMPLETED` / `FAILED` 仅视为执行状态标注，不得将「Job 成功」作为子计划日志扫描或根级日志归并的前置条件。

### D6. 根级聚合视图与下游树解析接口

1. 控制面必须提供基于 `root_plan_run_id` 的根级树聚合读接口，返回该根计划下的全部主/子 `PlanRun` 节点、`chain_role`、各节点日志扫描与 `merge` 状态、根级汇总报错列表以及按 `(root_plan_run_id, device_id)` 归并后的最新设备执行状态视图。
2. 控制面必须提供稳定的「根树 `PlanRun` ID 列表解析」读接口或服务函数，输入 `root_plan_run_id` 后按拓扑序返回含根及所有子孙在内的完整 `plan_run_ids` 列表与各自物理归档锚点提示，供下游 Monkey 结果收取与 Jira 清单工作流（`#4299`）直接消费。

---

## 4. 风险、边界说明与兼容性

1. **与 `#4299` 的分工边界**：本 ADR 仅定义通用父子 `PlanRun` 树、日志扫描/merge 保障与树解析读接口；`/issue-tracker` 页面按根展开、打破 `HandoffPreflightIn.plan_run_ids` `max_length=20` 上限及 UNISOC/MTK 双平台 Jira `.xls` 表单生成由 `#4299` 独立实施交付。
2. **历史数据回填**：存量 `PlanRun` 在迁移时按 `parent_plan_run_id IS NULL -> 'root'`、`parent_plan_run_id IS NOT NULL -> 'sequence'` 回填 `chain_role`（纯 additive 列 + 默认值）。
3. **单 Run 独立保留期（Retention）**：每个主/子 `PlanRun` 各自保留基于自身 `started_at` 的独立数据保留与清理周期，不因挂载到更早的根 `PlanRun` 而提前随根过期或阻断根清理。

---

## 5. 验收与后续拆分建议（`Proposed → Accepted` 门槛）

本 ADR 经复核确认并由 Owner 裁决转 `Accepted` 后，按 ADR-0058 拆分为 4 个独立实施单元（不阻塞 `#4299` 独立排期）：

1. **U1（数据模型与迁移）**：`PlanRun.chain_role` / `target_device_scope`、`Plan.on_fail_plan_id`、收窄 `uniq_plan_run_chain_child` 至 `chain_role = 'sequence'`、存量回填迁移与 Schema 契约。
2. **U2（子计划派生、事后归并、`EvidencePublication` 物理锚点保护与树解析接口）**：`POST /plan-runs/{id}/children`（含 `catchup` / 剩余时长正数校验）、`POST /plan-runs/{id}/attach-child` & `detach`（审计/防环/禁跨树/零物理搬迁）、修正 `evidence_publication` / `compat_rerun` / `compat_rerun_supply` 使用 `EvidencePublication.root_plan_run_id`、根树解析读接口。
3. **U3（线性链隔离、`on_fail_plan_id` 兜底与子计划终态日志收齐）**：收窄 `plan_chain_reconciler` / `plan_chain_trigger` / `plan_run_chain` 至 `chain_role = 'sequence'`，支持 ADR-0048 `PARTIAL_SUCCESS` 设备失败触发 `fallback` 子计划，确保子计划终态 `scan → upload` 与可选 `allow_failed` `merge` 收齐。
4. **U4（前端根级聚合视图与运维入口）**：`PlanRunDetailPage` 展示主/子 `PlanRun` 树、根级报错与日志扫描状态、一键派生补跑子计划与事后归并挂载/解绑入口。
