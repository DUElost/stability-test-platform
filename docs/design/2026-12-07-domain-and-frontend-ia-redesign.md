# 稳定性测试平台领域关系与前端 IA 重构总纲（v1.0）

> **最后更新**：2026-12-07  
> **状态**：Proposed v1.0（版式、核心架构裁决与中性用词已获 Owner 确认；Wave 1 批次载体已立 [#4388](https://github.com/DUElost/stability-test-platform/issues/4388)，待完成 ADR-0058 Gate-0 独立审查与 W1-U1 复核）  
> **代码基线**：`origin/main@70eb82017`（PR `#4357` B15 U5a 与 `#4382` `log_prepare@1.2.0` 已合入；与在途 PR `#4369`、`#4370`、`#4381` ADR-0071 占位已完成交叉对证）  
> **关联载体与原型**：[#4388](https://github.com/DUElost/stability-test-platform/issues/4388)（批次 B16 Wave 1）、[#4182](https://github.com/DUElost/stability-test-platform/issues/4182)、[#4296](https://github.com/DUElost/stability-test-platform/issues/4296)、[#4299](https://github.com/DUElost/stability-test-platform/issues/4299)、[#4117](https://github.com/DUElost/stability-test-platform/issues/4117)；本地交互预览原型目录 `docs/design/ia-redesign-preview/`  
> **关联契约**：[`05-data-model.md`](./05-data-model.md)、[`2026-11-23-frontend-ui-governance-contract.md`](./2026-11-23-frontend-ui-governance-contract.md)、[`writing-conventions.md`](../development/writing-conventions.md)（ADR-0059）、[`batch-planning.md`](../development/ai/batch-planning.md)（ADR-0058 v1.8）

本文规则句按 ADR-0059（`docs/development/writing-conventions.md` §3）书写，只使用「必须 / 不得 / 建议 / 可以」并写明执行者。本总纲确立「项目 / 稳定性专项 / 测试方案 / 专项任务 / 物理设备 / 脚本库 / 结果与问题」七大核心对象的领域关系、中性化前端信息架构（IA）、业务术语↔底层代码权威映射、ADR 修订清单，以及按 ADR-0058 Track B 拆分的 Wave 1–3 垂直实施路线。

---

## 0. Gate-0 首审清单：原始诉求、入口复用与减法测验（ADR-0058 D13 Track B）

本重构属 **Track B（面向使用者的产品闭环与跨端架构演进）**。开工拆单前，规划者必须交 Owner 与独立复核工作面完成以下 Gate-0 首审：

### 0.1 原始场景（3 句）
1. 稳定性测试工程师与项目负责人从「项目版本进度」「物理设备池」或「测试方案」任意入口开展日常专项测试，希望一站式完成：查看某项目某 Build 已覆盖哪些专项、复用通用测试方案选机开跑、追踪含补跑子任务的整场专项任务、并在终态一键核对问题并导出至 Jira / 15.4 共享根。
2. 当前前后端存在结构性断层：后端专项语义散落在 6 处代码且通用方案无法命中项目 `log_profile`、`IssueOccurrence` 未落盘项目/专项/Build 上下文；前端导航按开发期技术对象平铺为 14 个孤岛页（如 `/results` 与 `/issue-tracker` 割裂、`/test-suites` 脱离 MTBF、`/devices` 无法选机发起测试也无法反查在跑任务、`/execution/plan-runs/:id` 并存两套树控件）。
3. 本重构通过收拢单一专项注册表、补齐跨实体的派生连接与数据落盘、将全站前端收敛为 4 组 12 页的业务工作流，打通上述四条端到端主链路，同时保持底层数据模型与全部历史路由零破坏兼容。

### 0.2 Reuse-First 复用声明
- **复用既有路由与数据库表，不建新顶层实体**：
  - 复用 `PlanRun` 根任务树（ADR-0070，`root_plan_run_id`）表达「一场专项测试」，**不新建** `Campaign` 表；跨专项版本验收通过项目详情页派生 `Build × 专项` 矩阵聚合呈现。
  - 复用既有路由 `/projects`、`/orchestration/plans`、`/execution/plan-execute`、`/execution/plan-runs`、`/issue-tracker`、`/devices`、`/script-management`、`/schedules`；`/results` 与 `/test-suites` 保留兼容重定向，无新增顶层页面路由。
  - 复用既有前端工程底盘（`FilterWorkbench`、`SearchableSelect`、`Sheet`、`ClickableRow`、`useUrlFilterParams`、`StatusBadge`、HSL 语义令牌）与 ADR-0054 共享契约包 `backend/agent/contracts/`。
  - 复用 `PlanDispatcher` 现有 `Plan (FOR SHARE) → TestProject (FOR SHARE)` 锁序与 `stp-l1-v2:` 确认指纹机制（ADR-0067 D4/D5），不新建第二套参数解析管道。
  - 复用既有 `#4296`（B15 根树接口 `plan_run_tree.py`）与 `#4299`（按根树展开 Jira Handoff），不重复建设树解析能力。

### 0.3 减法测验（每项拟建改动必须通过「删掉会破坏哪条原始操作」）

| 拟建改动 | 删掉它哪条原始用户操作会失败 / 哪条约束会被破坏 | 归属期次 |
|---|---|---|
| `specialty_registry.py` 单一注册表 + 迁移补齐 `aging-ddr` / `flash` | 离线容忍、归还探针、段级证据、前置校验与 UI 模板继续 6 处漂移；Aging DDR / 刷机无法在项目矩阵与方案页独立归类 | Wave 1 |
| ADR-0067 v1.1 修订（通用 `Plan` 自动命中单一 `USER+ACTIVE` 项目 `log_profile`） | 工程师仍被迫为每个项目复制 N 份 Monkey/MTBF/开关机方案，通用方案无法落地 | Wave 1 |
| `shadow_merge.py` 写入 `IssueOccurrence` 补齐 `project_key / specialty_key / build_version / risk_level` | 「结果与问题」页无法按项目 × Build × 专项跨任务检索去重问题 | Wave 1 |
| `GET /projects/{key}/matrix` 与 `GET /devices/{id}/runs`（含在跑与近 5 次任务） | 项目详情无法渲染 `Build × 专项` 覆盖矩阵；物理设备抽屉无法反查当前在跑与近期专项任务 | Wave 1 |
| 4 组 12 页中性导航 + `ENTITY_LABELS` + `/results` & `/test-suites` 重定向 + 物理设备勾选发起测试 | 前端 14 个孤岛页与术语割裂依旧存在，四条端到端入口无法串联 | Wave 2 |
| `PlanEditPage` 前置/核心分层 + 专项契约软提示一键补齐 + `PlanRunDetailPage` 单一树导航 | 新建/维护方案仍需手工拼接全部公共前置；详情页仍并存两套父子链控件 | Wave 2 |
| 「运行概览」替换报表墙 + 「项目管理」矩阵入口 + 「结果与问题」3 页签收敛 + 「脚本库」按族折叠 | 首页仍堆砌历史报表、结果与提单仍割裂、脚本页仍残留失效手动建版本入口 | Wave 3 |
| ~~新建独立 `Campaign` 表与 CRUD 路由~~ | **删掉不影响任何原始操作**：单专项战役 = 根 `PlanRun` 树，跨专项验收 = 派生矩阵 | **否决（不做）** |
| ~~顶栏全局项目切换器~~ | **删掉不影响任何原始操作**：反而破坏多标签并行盯控不同项目的能力（ADR-0029 v2.5） | **否决（不做）** |
| ~~数据库表 / API 路径重命名（`plan` → `scheme` 等）~~ | **删掉不影响任何原始操作**：引发高风险生产表迁移并破坏全部外部脚本与历史深链 | **否决（不做）** |
| ~~运行时隐式自动注入公共前置步骤~~ | **删掉不影响任何原始操作**：反而破坏 ADR-0020 显式 `PlanStep` 可观测性与快照透明性 | **否决（不做）** |

---

## 1. 核心领域关系模型与五大结构断层收口

### 1.1 目标领域拓扑（7 对象单一事实源）

```mermaid
flowchart LR
    P["测试项目<br/>TestProject + ProjectModel"]
    S["稳定性专项定义<br/>Specialty + specialty_registry.py"]
    PL["测试方案<br/>Plan + PlanStep"]
    TS["用例套件 (MTBF)<br/>TestSuite + TestCase"]
    SC["脚本库<br/>Script + tool_manifest.json"]
    D["物理设备<br/>Device + DeviceLease + ReturnDebt"]
    PR["专项任务（根树）<br/>PlanRun (root_plan_run_id) → JobInstance"]
    IS["结果与问题<br/>IssueSignature / IssueOccurrence / EvidencePublication"]

    SC -->|"引用版本与默认参数"| PL
    S -->|"定义标准前置、离线/归还/段级契约"| PL
    TS -->|"仅 MTBF 专项硬绑定"| PL
    P -->|"device.model ⋈ project_model 唯一派生"| D
    P -->|"log_profile（派发时自动命中冻结）"| PR
    PL -->|"选机派发冻结快照"| PR
    D -->|"独占租约执行"| PR
    PR -->|"按根树聚合扫描、去重与导出"| IS
    P -.->|"Build × 专项只读聚合矩阵"| PR
```

### 1.2 五大后端断层与收口决策

| # | 现状断层（基线 `0b036a5c7` 实证） | 目标架构裁决 |
|---|---|---|
| **B1** | 专项语义散落 6 处：`specialty` 表仅 3 列；`plan_run_offline_policy.py:26-34` 硬编码离线集；`device_return.py` 维护归还表；`segment_evidence.py:60` 维护段级映射；`pipeline.py:27` 维护模板白名单；`stability-plan-launch` 维护前置 SOP；`aging-ddr` 与 `flash` 混在 `ops` 中。 | **新立 ADR-0072**：在 `backend/agent/contracts/specialty_registry.py`（ADR-0054）建立 8 专项单一静态注册表（`monkey` / `mtbf` / `power-cycle` / `sleep` / `gpu` / `aging-ddr` / `flash` / `ops`）；迁移补齐 `specialty` 表中 `aging-ddr` 与 `flash` 两行；原 5 处散落判定统一改为读取该注册表；暴露只读 `GET /api/v1/specialties` 含完整契约元数据供前端消费。 |
| **B2** | `plan_dispatcher_sync.py:1068` 的 `_infer_frozen_project_id` 会在通用 `Plan(project_id IS NULL)` 派发时按目标设备推导 `PlanRun.project_id`，但 `project_log_profile.py:330`（ADR-0067 D3）却对 `plan_project_id is None` 直接短路返回 `skipped_unbound_plan`，导致通用方案无法命中项目 `log_profile`，倒逼按项目复制方案。 | **修订 ADR-0067 v1.1**：当 `plan.project_id IS NULL` 且 `evaluated_device_ids` 非空时，若 **100%** 有效目标设备经 `Device.model ⋈ ProjectModel(is_active=TRUE) ⋈ TestProject` 唯一映射至同一个 `USER+ACTIVE` 项目且 `log_profile` 非空，服务端必须自动命中并冻结该项目的 `log_profile`（`resolution_source="device_derived"`）；跨项目混选或含未映射设备必须 fail-closed 返回 `skipped_device_mismatch`（不得将 A 项目预设注入 B 项目设备）。 |
| **B3** | `Plan` 缺少基于专项契约的保存期 / 派发期校验与一键修复：缺失 `sync_device_time`、过期 `log_prepare` 等问题仅靠人工记忆或 Skill 巡检。 | **分级校验契约（ADR-0072）**：① **硬拒绝**：安全与正确性不变量（MTBF 未绑定 `TestSuite`、已接入 ADR-0061 专项缺失对应 `disarm` 步骤）；② **软警告 + 一键补齐**：标准公共前置（`check_device` / `sync_device_time` / `log_prepare` 缺失或低于最新推荐版本）；③ 公共前置保持显式 `PlanStep` 行（遵守 ADR-0020），后端提供纯数据合成接口 `POST /api/v1/plans/{id}/sync-standard-presteps`（或前端草稿合成）供一键补齐/升级，不得在派发时隐式注入。 |
| **B4** | `shadow_merge.py:183-185` 调用 `facts.record_issue_occurrence` 时未传递 `project_key`、`specialty_key`、`build_version`、`risk_level`，导致 `issue_occurrence` 四列长期全为 `NULL`；`project_catalog.py:147-159` 仅返回 5 条扁平 `recent_runs`，不支持 `Build × 专项` 矩阵；`DeviceOut` 未暴露当前在跑任务与近期任务。 | ① `shadow_merge.py` 写入 `IssueOccurrence` 时从 `PlanRun` / `plan_snapshot` / `DeviceLogEvent` 回填上述四列，并补齐历史存量幂等回填迁移/脚本；② 新增 `GET /api/v1/projects/{key}/matrix`（只读派生 `Build × 专项` 根任务覆盖矩阵，包含通用方案跑出的本项目根任务）；③ 新增 `GET /api/v1/devices/{id}/runs` 返回当前在跑 `PlanRun/Job` 与最近 N 次历史专项任务。 |
| **B5** | `PlanRun` 根树后端（ADR-0070 / B15）与按根树导出 Jira（`#4299`）正在落地，但前端与项目页/结果页尚未以其为默认聚合粒度。 | 全站默认以「根专项任务树（`parent_plan_run_id IS NULL`）」为展示与操作粒度，单次子任务退居树内节点与展开明细；对接 `#4296`（`plan_run_tree.py`）与 `#4299`（按 `root_plan_run_id` 自动展开 Jira Handoff）。 |

---

## 2. 业务界面术语 ↔ 底层代码权威映射（ADR-0059 落点）

**核心规则**：
1. 实施者不得为了匹配界面中文命名而重命名既有数据库表（`plan`、`plan_run` 等）、API 路径（`/api/v1/plans`、`/api/v1/plan-runs` 等）或前端路由路径。
2. 文档作者必须将跨边界术语对照表按 ADR-0059 §2.3 格式（「推荐名 | 合法别称 | 不要当成」）登记在对应 owner 文档 [`docs/design/05-data-model.md`](./05-data-model.md) 中，并同步更新 [`docs/development/writing-conventions.md`](../development/writing-conventions.md) §2 第 1 条索引表；作者不得新建独立中心术语表。
3. 前端实施者必须将全部业务界面实体名词收敛在唯一常量文件 `frontend/src/constants/entityLabels.ts` 中导出（附带对应后端模型与表名注释），并在 `frontend/src/layouts/navItems.ts` 与 `frontend/src/router/routeTitles.ts` 同源引用，确保界面文案与代码血缘零脱离。

### 2.1 权威映射总表（正式实施时同步登记至 `05-data-model.md` 与 `entityLabels.ts`）

| 界面术语（中性） | 推荐名（契约/代码） | 代码模型 | DB 表 / 契约源 | API 入口 | 前端路由 | 职责边界 |
|---|---|---|---|---|---|---|
| **测试项目** | `TestProject` | `TestProject` / `ProjectModel` | `test_project` + `project_model` | `/api/v1/projects` | `/projects`、`/projects/:projectKey` | 业务身份、机型成员真源、Jira 键、项目日志预设（`log_profile`） |
| **稳定性专项** | `Specialty` | `Specialty` / `SpecialtySpec` | `specialty` + `contracts/specialty_registry.py` | `/api/v1/specialties` | `/orchestration/plans?specialty=...` | 专项唯一元契约：离线容忍、归还探针、段级证据、前置规则、默认模板 |
| **测试方案** | `Plan` | `Plan` / `PlanStep` | `plan` + `plan_step` | `/api/v1/plans` | `/orchestration/plans`、`/orchestration/plans/:id` | 可复用编排配方；默认跨项目通用（`project_id=NULL`），按需项目特化 |
| **专项任务** | `PlanRun` | `PlanRun`（Root Tree） | `plan_run` + `plan_run_host` + `plan_run_target_device` | `/api/v1/plan-runs` + `/tree` | `/execution/plan-runs`、`/execution/plan-runs/:runId` | 一次冻结执行实绩；`root_plan_run_id` 树串联主跑/补跑/顺序链/兜底/归并 |
| **单机作业** | `JobInstance` | `JobInstance` | `job_instance` + `step_trace` + `segment_projection` | `/api/v1/plan-runs/{id}/jobs` | `/execution/plan-runs/:runId?drawer=:jobId` | 专项任务扇出到单台设备的原子执行体，受 `device_leases` 独占保护 |
| **用例套件（MTBF）** | `TestSuite` | `TestSuite` / `TestCase` | `test_suite` + `test_case` | `/api/v1/test-suites` | `/orchestration/plans?specialty=mtbf&tab=suites`（兼容 `/test-suites` 重定向） | MTBF 专项使用的用例清单元数据 |
| **物理设备** | `Device` | `Device` / `DeviceLease` / `DeviceReturnDebt` | `device` + `device_leases` + `device_return_debt` | `/api/v1/devices` | `/devices` | 通过 `device.model ⋈ project_model` 派生归属项目；支持反查当前与历史专项任务 |
| **脚本库** | `Script` / `Tool` | `Script` / `ToolManifest` | `script` + `tool_manifest.json` | `/api/v1/scripts` | `/script-management` | ADR-0051 只读包目录（`kind=script` 为测试脚本，`kind=tool` 为 `requires_tools` 声明的依赖包） |
| **结果与问题** | `IssueOccurrence` / `Handoff` | `IssueSignature` / `IssueOccurrence` / `EvidencePublication` | `issue_signature` + `issue_occurrence` + `evidence_publication` | `/api/v1/jira/handoff` + `/api/v1/results` | `/issue-tracker`（兼容 `/results` 重定向） | 聚合结果概览、跨任务去重问题台账与按根任务树导出至 Jira / 15.4 |

> **ADR-0059 歧义防呆（「不要当成」摘要，落点 `05-data-model.md`）**：
> - `测试方案`（`Plan`）：不得当成运行实例（`PlanRun`）或单机作业（`JobInstance`）。
> - `专项任务`（`PlanRun`）：不得当成 `SAQ` 后台队列任务、`task_schedules` 定时调度规则、`systemd timer` 或单台设备的 `JobInstance`。

---

## 3. 中性化前端信息架构（IA）与页面契约

本节解冻 [`2026-11-23-frontend-ui-governance-contract.md`](./2026-11-23-frontend-ui-governance-contract.md) §5.2 中的 `Dashboard`、`ResultsPage`、`IssueTrackerPage` 与 `SchedulesPage`（L3 产品定位已拍板），同时严格保留该契约 §1–§4 与 §6 的全部工程原语、URL Query 持久化与 `stp-ui-review` 实机验收门槛。

### 3.1 4 组 12 页侧栏导航（中性定稿）

| 侧栏分组 | 菜单名称 | 路由 | 权限 | 核心变化 |
|---|---|---|---|---|
| **（置顶）** | AI 助手 | `/assistant` | 全员（审批页 admin） | 保持独立页 + 侧栏置顶待审批角标（遵循既有 UI 契约 §4.3） |
| **概览与项目** | 运行概览 | `/` | 全员 | 取代历史报表墙：首屏展示「在跑根任务树」「设备状态」「待提单 S 级问题」「主机与归还状态」及异常置顶条 |
| ↳ | 项目管理 | `/projects` | 全员 | 从静态登记簿升级为业务列表；二级页签收纳「机型归属管理」；详情页 `/projects/:key` 提供 4 页签（`Build × 专项` 覆盖矩阵 / 专项任务含通用方案 / 项目设备池 / 项目配置） |
| **测试与执行** | 测试方案 | `/orchestration/plans` | 全员 | 按 8 专项一级切换；展示专项契约摘要条；区分「通用测试方案」与「项目特化方案」；MTBF 下内嵌「用例套件」页签；编辑页将显式 `PlanStep` 视觉分层为「标准前置步骤（默认收起）」+「专项核心步骤」，提供契约自检与一键补齐 |
| ↳ | 发起测试 | `/execution/plan-execute` | 全员 | 3 步统一发起流程（选方案 → 按项目过滤选机与兼容性检查 → 实时预览 ADR-0067 `log_profile` 命中与确认）；支持从项目矩阵空格、物理设备勾选、测试方案三入口带 URL 上下文进入 |
| ↳ | 专项任务 | `/execution/plan-runs` | 全员 | 列表默认按根任务树可折叠展示（保留平铺切换）；详情页合并移除旧双树并存，改用左侧唯一树导航在「整场汇总」与「单次子节点 Minimap」间切换，提供一键派生补跑与按树跳转导出 |
| ↳ | 定时调度 | `/schedules` | 全员 | 对接 ADR-0055，支持「动态条件（`selector`）」与「固定名单（`fixed`）」双模式展示与新建 |
| **分析报告** | 结果与问题 | `/issue-tracker` | 全员 | 合并吸收原 `/results`；页内 3 页签：「结果概览」（按项目 × Build × 专项汇总）、「问题台账」（消费补齐归属上下文的 `IssueOccurrence`）、「结果导出（Jira）」（按根任务树 3 步导出，折叠收纳旧版手工 XLS 工具） |
| **资源管理** | 物理设备 | `/devices` | 全员 | 底部批量浮条新增主动作「发起测试」（透传 `?devices=...`）；右侧 `DeviceDetailDrawer` 新增「当前在跑任务」与「最近 5 次专项任务」反查并可一键跳转日志/详情 |
| ↳ | 主机集群 | `/hosts` | 全员 | 保留高密运维视图，归入资源管理分组 |
| ↳ | 脚本库 | `/script-management` | 全员 | 移除 ADR-0051 生效前遗留的失效手动建版本弹窗；按脚本族折叠版本；页内 2 页签「测试脚本（`kind=script`）」与「依赖包（`kind=tool`）」；筛选统一为「角色 × 专项 × 平台」 |
| ↳ | 网络供给 | `/network-supply` | admin | 归入资源管理分组，保持 ADR-0066 v2.1 功能边界 |
| ↳ | 文件服务器 | `/storage` | admin | 归入资源管理分组，保持中心存储挂载与站点包源监控 |

### 3.2 旧路由兼容与 URL 状态约束
1. 前端路由器必须保留以下无损重定向，不得破坏历史书签、告警通知或外部脚本深链：
   - `/results` → `/issue-tracker?tab=overview`
   - `/test-suites` → `/orchestration/plans?specialty=mtbf&tab=suites`（`/test-suites/:suiteId` 保持可访问，面包屑指回 `/orchestration/plans?specialty=mtbf&tab=suites`）
2. 本平台必须继续维持**页面级项目筛选 + URL Query 持久化**（遵循 UI 治理契约 §4.1，新增跨页查询键 `specialty`、`rootRun`、`devices`），不得在 `AppShell` 顶栏引入全局项目切换器。
3. 实施者进行列表、筛选、抽屉与弹窗改造时必须遵守 UI 治理契约 §2 与 §6 静态守卫（零原生 `<select>` 超过 8 项、零裸 `<table>`、零手搓抽屉、零 `window.confirm`）。

---

## 4. ADR 修订与新立清单

> **编号核查（2026-12-07 实查开放 PR）**：`ADR-0070` 已 Accepted 合入 `main`；开放草案 PR `#4381` 已占位 **`ADR-0071`**（USB 供网主机依赖随普通热更新分发）。本总纲拟新立的专项注册表 ADR 必须从 **`ADR-0072`** 起顺延编号（提交 PR 前再次复查开放 PR 确认不撞号）。

| 文档 / ADR | 动作 | 归属域 (`2026-semantic-ownership.md`) | 核心变更摘要 | 落地 Wave |
|---|---|---|---|---|
| **ADR-0072**（新建，Proposed） | 新立 ADR | `project-taxonomy`（转 `Accepted` 时按 S15⑤ 补锚） | 确立 `backend/agent/contracts/specialty_registry.py`（ADR-0054）为 8 专项元契约单一事实源；`aging-ddr` / `flash` 从 `ops` 升格独立；确立测试方案软/硬分级校验与显式前置一键补齐规则。 | Wave 1 |
| **ADR-0067**（v1.0 → v1.1） | 修订 D3 / D4 | `project-taxonomy`（已有，同 PR 同步索引） | 修订 D3：通用 `Plan(project_id IS NULL)` 在 100% 有效设备唯一映射至单一 `USER+ACTIVE` 项目时自动命中 `log_profile`（新增 `resolution_source: "plan_bound" \| "device_derived"`；混选或含未映射设备 fail-closed 返回 `skipped_device_mismatch`）；修订 D4：保持 `Plan (FOR SHARE) → TestProject (FOR SHARE)` 无环锁序（先查映射后对派生 `TestProject` 加 `FOR SHARE` 锁并重验 `source/status/log_profile`），`stp-l1-v2:` 指纹自动覆盖派生结果。 | Wave 1 |
| **ADR-0029**（v2.6 → v2.7） | 同步说明 | `project-taxonomy` | 记录项目管理页升级为含 `Build × 专项` 覆盖矩阵的业务视图（派生读，不新增持久化列）；不解除被挂起的通用 `variables` / `storage_key`。 | Wave 2 |
| **`docs/design/05-data-model.md`** + `writing-conventions.md` | 同步对照表 | — | 按 ADR-0059 §2.3 补全 `Plan → 测试方案`、`PlanRun → 专项任务`、`TestSuite`、`Script/Tool` 等跨边界对照条目。 | Wave 1 |
| **`docs/design/2026-11-23-frontend-ui-governance-contract.md`**（v1.0 → v1.1） | 修订 §4.1 / §5.2 | — | §4.1 增补跨页查询键 `specialty`、`rootRun`、`devices`；§5.2 解除 `Dashboard`、`ResultsPage`、`IssueTrackerPage`、`SchedulesPage` 的 L3 冻结，明确 `RunReportPage` / `FileServerPage` / `Assistant*` / `SettingsPage` 保持既有范围不变。 | Wave 2 |

---

## 5. Wave 1–3 分批实施路线（ADR-0058 Track B）

每批作为独立 ADR-0058 批次载体 Issue 推进，每批严格 ≤ 5 个实施单元，单元之间目录 scope 不重叠可并行，均经垂直切片直达可见用户价值。

### 5.1 并行边界与上游依赖
- **与 `#4296`（B15，在途 PR `#4357`）**：Wave 2/3 直接消费 B15 已提供的 `/plan-runs/{id}/tree` 与 `/tree/plan-run-ids`；不重复修改 `plan_run_tree.py` 核心树逻辑。
- **与 `#4299`（根树 Jira Handoff）**：Wave 3 的「结果与问题 · 结果导出（Jira）」页签直接承接 `#4299` 后端契约；若 `#4299` 后端尚未合入，Wave 3 前端单元按其既定 API 契约先行或与 `#4299` 合并排期。
- **与 `#4369`/`#4382`（`log_prepare@1.2.0`）**：Wave 1 专项注册表推荐标准前置版本直接对齐 `log_prepare@1.2.0`（以合入后 `main` 为准）。
- **与 `#4370`（UX 巡检器）**：Wave 2/3 的 B 轨实机预览验收可复用该通用 UX 不变量巡检脚本。

### 5.2 Wave 1：领域单一事实源、通用方案预设命中与跨实体读接口（底座 + 首批可见收益）

> **切片定位**：底座就绪 + 立即可见的 API 与数据闭环（通用方案派发即自动命中项目 `log_profile`，项目矩阵与设备反查接口就绪，新增问题事件自动带项目/专项/Build 上下文）。  
> **建议拆分为 4 个单元（W1-U1 ~ W1-U4）**：

| 单元 | 覆盖范围 | 关键判据与不变量 | 实施档位 | 合入前复核 |
|---|---|---|---|---|
| **W1-U1** | 新立 **ADR-0072** + 修订 **ADR-0067 v1.1** + 更新 `05-data-model.md` / `writing-conventions.md` / `2026-semantic-ownership.md` / `adr/README.md` | ADR-0072 编号避开 PR `#4381`（ADR-0071）；全部规则句通过 ADR-0059 自查；S15 语义归属门禁绿灯。 | 高阶 | **必须**（ADR 定稿与模型级裁决） |
| **W1-U2** | `backend/agent/contracts/specialty_registry.py`（ADR-0054 纯度）+ Alembic 迁移补齐 `specialty` 表 `aging-ddr` / `flash` + 替换 5 处硬编码 + `GET /api/v1/specialties` 扩展 + `POST /api/v1/plans/{id}/sync-standard-presteps` 与分级校验 | `specialty_registry.py` 满足 C6 纯度（零 ORM/外部副作用）；空库迁移与回退门禁绿灯；`Plan` 保存/派发硬拒 MTBF 无套件与已接入 ADR-0061 缺 `disarm`，软提示不阻断保存。 | 高阶 | **必须**（涉及 DB 迁移与共享契约 C6） |
| **W1-U3** | `backend/services/project_log_profile.py` + `plan_dispatcher_sync.py` + `plan_confirmation.py`（落地 ADR-0067 v1.1） | `plan.project_id IS NULL` 且 100% 有效设备归属同一 `USER+ACTIVE` 项目时命中 `log_profile`；维持 `Plan (FOR SHARE) → TestProject (FOR SHARE)` 锁序；跨项目混选与含未映射设备必返 `skipped_device_mismatch`（带 PG 并发交错与反例测试）。 | 高阶 | **必须**（涉及派发参数冻结、指纹与行锁序） |
| **W1-U4** | `backend/services/shadow_merge.py`（补写 `IssueOccurrence` 归属 4 列 + 幂等回填命令）+ `GET /api/v1/projects/{key}/matrix` + `GET /api/v1/devices/{id}/runs` + 前端 `types.ts` 同步 | 仅经 `issue_fact_store` 写入；矩阵按根 `PlanRun` 树聚合且包含通用方案跑出的本项目根任务；`devices/{id}/runs` 仅走索引查询，不引入列表 N+1。 | 高阶 | 否（增量只读接口 + 幂等字段补写，常规单元测试覆盖） |

### 5.3 Wave 2：全站导航骨架、术语映射与「方案 → 选机 → 执行」核心闭环（垂直切片）

> **切片定位**：完整交付用户日常高频链路（导览 ①②④）：4 组 12 页中性导航、旧路由无缝重定向、物理设备选机发起测试 + 抽屉反查在跑任务、测试方案分层编辑与一键补齐、发起测试实时 `log_profile` 预览、专项任务单一树导航。  
> **建议拆分为 5 个单元（W2-U1 ~ W2-U5）**：

| 单元 | 覆盖范围 | 关键判据与不变量 | 实施档位 | 合入前复核 |
|---|---|---|---|---|
| **W2-U1** | `docs/design/2026-11-23-frontend-ui-governance-contract.md` v1.1 + `frontend/src/constants/entityLabels.ts` + `navItems.ts` + `routeTitles.ts` + `router/index.tsx`（4 组 12 页 + `/results` & `/test-suites` 重定向） | 导航文案与 `RouteTitle` 同源；旧书签 `/results`、`/test-suites` 无 404 且保留 `/test-suites/:suiteId`；全站保持页面级项目筛选无顶栏切换器。 | 中/高阶 | 否 |
| **W2-U2** | `DevicesPage`（批量浮条主动作「发起测试」≤ 4 按钮，透传 `?devices=...`）+ `DeviceDetailDrawer`（对接 `GET /devices/{id}/runs`，展示当前在跑任务与近期 5 次任务 + 跳日志/详情） | 严格遵守 UI 治理契约 §2.2/§3.2（首屏行政区高度预算、右侧 `Sheet` 懒加载、`docOverflow === 0`）；`DeviceBulkActionBar` 平铺按钮 ≤ 4 个。 | 中/高阶 | 否 |
| **W2-U3** | `PlanListPage`（按 8 专项切换 + 专项契约摘要 + 通用/项目方案分层 + MTBF 内嵌套件页签）+ `PlanEditPage`（标准前置步骤默认折叠/可展开 + 契约软提示一键补齐 + 硬错误阻断） | 底层提交与展示仍为显式 `PlanStep`（ADR-0020）；调用真实 `GET /api/v1/pipeline/templates` 与 `POST /plans/{id}/sync-standard-presteps`；旧 `TestSuitesPage` 复用同一套件组件不双写逻辑。 | 高阶 | **必须**（涉及编排保存与步骤修改正确性） |
| **W2-U4** | `PlanExecutePage`（消费 `?project=&specialty=&plan=&devices=` 上下文透传 + 选机按项目/兼容性过滤 + 展示 ADR-0067 v1.1 派生 `log_profile` 命中/混选阻断原因） | 预览与实际派发复用同一 `stp-l1-v2:` 确认指纹；不破坏 ADR-0063 vbus 关机选机与 ADR-0066 网络供给参数。 | 高阶 | **必须**（涉及生产派发入口与确认指纹） |
| **W2-U5** | `PlanRunListPage`（默认按根任务树可折叠 + 平铺切换 + 专项筛选）+ `PlanRunDetailPage`（移除旧双树并存，落地左侧唯一树导航切换「整场汇总 / 单次子节点 Minimap」+ 派生补跑与跳转导出入口） | 复用 B15 `/plan-runs/{id}/tree` 与现有 `RunDetail` 状态机（含 ADR-0065 `finishing` 投影与 ADR-0068 段级展示）；终态自动停轮询。 | 高阶 | **必须**（高频主监控页，需防回归状态与轮询泄漏） |

### 5.4 Wave 3：运行概览、项目管理矩阵、结果与问题收敛、脚本库与定时调度收口（垂直切片）

> **切片定位**：完整收口剩余 4 页（导览 ③ + 全站体验一致化），彻底消除历史孤岛页面。  
> **建议拆分为 4 个单元（W3-U1 ~ W3-U4）**：

| 单元 | 覆盖范围 | 关键判据与不变量 | 实施档位 | 合入前复核 |
|---|---|---|---|---|
| **W3-U1** | `Dashboard` 重构为「运行概览」（在跑根任务树卡片 + 异常离线/归还欠账/待导出置顶条 + 4 项紧凑 KPI + 活跃项目速览） | 历史统计图表全部迁往「结果与问题 · 结果概览」，首屏无报表墙阻塞；错误态不得渲染 `0`。 | 中/高阶 | 否 |
| **W3-U2** | `ProjectsPage`（2 页签：项目列表 + 机型归属管理）+ `ProjectDetailPage`（4 页签：`Build × 专项` 覆盖矩阵、专项任务含通用方案、项目设备池、项目配置） | 矩阵空格点击带 `?project=&specialty=` 跳转 `/execution/plan-execute`；已测格点击跳转根 `PlanRun` 详情；保持 ADR-0029 v2.5 派生归属原则。 | 中/高阶 | 否 |
| **W3-U3** | `IssueTrackerPage` 升级为「结果与问题」（3 页签：结果概览 / 问题台账 / 按根树结果导出 Jira + 折叠旧版手工工具）；清理原 `ResultsPage` 冗余代码并保持路由重定向 | 「结果概览」以 `项目 × Build × 专项` 为主轴不再与单机 Job 混排；「结果导出」对接 `#4299` 按 `root_plan_run_id` 自动展开 MTK/UNISOC 导出。 | 高阶 | **必须**（涉及 Jira/15.4 受控导出入口） |
| **W3-U4** | `ScriptManagementPage` 升级为「脚本库」（移除失效手动建版本弹窗、按族折叠、`测试脚本 / 依赖包` 2 页签、统一角色×专项×平台筛选）+ `SchedulesPage` 对接 ADR-0055 动态条件选机展示 | 严格遵守 ADR-0051 只读包源语义（不写 DB 新建脚本版本）；清理静态守卫 allowlist 中本批触及的违例页。 | 中/高阶 | 否 |

---

## 6. 验收门槛与停止条件分级（ADR-0058 D12 / D13）

### 6.1 通用技术门禁（L0–L3）
- **后端单元（Wave 1）**：
  - `python -m pytest` 覆盖受影响服务与隔离 PG 测试（含 ADR-0067 v1.1 并发/混选反例、`specialty_registry` C6 纯度测试、空库 Alembic 迁移测试）；
  - `python scripts/run_gates.py check:quick` 全绿；required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）全绿。
- **前端单元（Wave 2 / Wave 3）**：
  - `npm --prefix frontend run typecheck` + 受影响 `vitest` 单测 + 静态 UI 契约守卫测试全绿；
  - 凡涉及列表页、壳层、抽屉或主工作流的单元，实施者必须在隔离预览栈 `stp-ui-review`（`.agents/skills/ui-preview-review/SKILL.md`）完成双视口（`1440×900` / `1280×800`）双主题（亮/暗）Playwright 截图人工审阅，满足 `docOverflow === 0`、同排控件高度差 ≤ 2px、抽屉焦点陷阱与 Esc 归位；验证结束后，执行者必须运行 `ui_review_env.py down` 清理容器。

### 6.2 真实用户入口验收（L4，由 Owner 或指定独立工作面执行）
1. **链路 ①**：在 `/projects/:key` 矩阵点击空位格 → 自动跳转 `/execution/plan-execute` 并预选通用方案与本项目空闲设备 → 确认 `log_profile` 自动显示「设备归属推导命中」→ 发起成功并回显于矩阵与运行概览。
2. **链路 ②**：在 `/devices` 勾选空闲设备点「发起测试」→ 正常进入发起页；点击任一「测试中」设备行打开右侧抽屉 → 可直接跳转该设备当前在跑的专项任务与实时日志。
3. **链路 ③**：在含补跑子任务的根 `PlanRun` 详情页左侧树切换「整场汇总 / 子节点」→ 点击「按树导出至 Jira」→ 自动展开全树节点完成预检与冻结预览（无需手工输入 Run ID）。
4. **链路 ④**：在 `/orchestration/plans` 切换至 `sleep` 选中缺校时前置的方案 → 点「一键补齐」后保存生效；访问旧链接 `/results` 与 `/test-suites` 自动平滑重定向至对应新页签。

### 6.3 停止条件分级（ADR-0058 D12 第 8 条）
- **【安全停止】**（只有 Owner 可以裁定续行）：
  1. ADR-0067 v1.1 派生 `log_profile` 在跨项目混选或含未映射设备时出现误命中（可能把 A 项目系统属性写入 B 项目真机）；
  2. 锁序检查发现 `TestProject → Plan` 逆序加锁风险（可能引发派发死锁）；
  3. 数据迁移或 `IssueOccurrence` 历史回填对生产既有数据产生破坏性覆盖或不可逆截断；
  4. Jira / 15.4 导出流程在预检未通过时产生向共享根写入的副作用。
- **【判据不符】**（规划者核实事实、写明依据后可以裁定续行并通知 Owner，不得扩大范围）：
  1. 在途 PR `#4357`、`#4369`、`#4381` 合入导致行号、模板 pin 版本（如 `log_prepare@1.2.0`）或 ADR 编号需要顺延；
  2. `#4299` 后端字段命名微调导致 Wave 3-U3 接口类型适配调整。

---

## 7. 明确不做（Out of Scope）

1. **不新建 `Campaign` 顶层数据库表**，不引入 `Plan` 与 `PlanRun` 之外的新调度实体。
2. **不重命名既有数据库表名、API 路径或核心路由**，不引入无益的生产迁移风险。
3. **不在顶栏引入全局项目切换器**，保持页面级项目筛选与 URL Query 持久化。
4. **不在运行时隐式注入公共前置步骤**，保持显式 `PlanStep` 与派发快照透明（ADR-0020）。
5. **不改造 `RunReportPage`、`FileServerPage`、`NetworkSupplyPage`、`Assistant*` 与 `SettingsPage` 的内部业务逻辑**，仅按 4 组导航完成归位。
6. **不触碰 FIFO auto-merge 队列脚本、生产 DB 连接池模型（ADR-0047）及 Agent 提权边界（ADR-0037）**。
