# 稳定性测试平台领域关系与前端 IA 重构总纲（v1.2）

> **最后更新**：2026-12-07  
> **状态**：Proposed v1.2（响应 PR `#4389` 第 2 轮权威复核与 Owner 针对 R1 的选项 a 裁决修订；Wave 1 批次载体 [#4388](https://github.com/DUElost/stability-test-platform/issues/4388) 已同步至 v1.2，待 R1 增量复核通过后由 Owner 翻为 ready）  
> **代码基线**：`origin/main@daf5f59d2`（`#4357` B15 U5a 已合入 `a11dc0dd2`、`#4382` 已合入 `70eb82017`、`#4369` 11 模板 `log_prepare@1.2.0` 已合入 `f18f597a2`、`#4370` UX 巡检器已合入 `631bc501d`、`#4381` ADR-0071 Accepted v1.0 已合入 `daf5f59d2`）  
> **关联载体与原型**：[#4388](https://github.com/DUElost/stability-test-platform/issues/4388)（批次 B16 Wave 1）、[#4182](https://github.com/DUElost/stability-test-platform/issues/4182)、[#4296](https://github.com/DUElost/stability-test-platform/issues/4296)、[#4299](https://github.com/DUElost/stability-test-platform/issues/4299)、[#4117](https://github.com/DUElost/stability-test-platform/issues/4117)；本地交互预览原型目录 `docs/design/ia-redesign-preview/`  
> **关联契约**：[`05-data-model.md`](./05-data-model.md)、[`2026-11-23-frontend-ui-governance-contract.md`](./2026-11-23-frontend-ui-governance-contract.md)、[`writing-conventions.md`](../development/writing-conventions.md)（ADR-0059）、[`batch-planning.md`](../development/ai/batch-planning.md)（ADR-0058 v1.8）

本文规则句按 ADR-0059（`docs/development/writing-conventions.md` §3）书写，只使用「必须 / 不得 / 建议 / 可以」并写明执行者。本总纲确立「项目 / 稳定性专项 / 测试方案 / 专项任务 / 物理设备 / 脚本库 / 结果与问题」七大核心对象的领域关系、中性化前端信息架构（IA）、ADR 修订清单，以及按 ADR-0058 Track B 拆分的 Wave 1–3 实施路线。

---

## 0. Gate-0 首审清单：原始诉求、入口复用与减法测验（ADR-0058 D13 Track B）

本重构属 **Track B（面向使用者的产品闭环与跨端架构演进）**。开工拆单前，规划者必须交 Owner 与独立复核工作面完成以下 Gate-0 首审：

### 0.1 原始场景（3 句）
1. 稳定性测试工程师与项目负责人从「项目管理」「物理设备」「测试方案」「发起测试」任意既有入口开展日常专项测试，希望复用通用测试方案而不按项目复制、独立归类 Aging DDR 与刷机、查看某项目某 Build 已覆盖哪些专项、并从设备反查历史任务或在终态按根任务树核对问题与导出至 Jira / 15.4。
2. 现状在 `origin/main@a40f9684c` 上存在实证断层：`aging-ddr` / `flash` 缺失专项键混在 `ops`；`project_log_profile.py:330` 对通用 `Plan(project_id IS NULL)` 短路跳过 `log_profile`；`shadow_merge.py:183-185` 新建 `IssueOccurrence` 未传归属上下文；`project_catalog.py:147-159` 仅返回扁平最近 5 次 Run 无覆盖矩阵；前端 14 个页面割裂（`/results` 与 `/issue-tracker` 分离、`/test-suites` 脱离 MTBF、`/devices` 无勾选发起测试与近 5 次历史反查、`/execution/plan-runs/:id` 并存两套树控件）。
3. 本重构分 Wave 1（后端真源、通用方案预设命中与只读接口，通过既有 `/execution/plan-execute` 与 `/orchestration/plans` 验证首批可见结果）与 Wave 2/3（全站 4 组 12 页中性前端收敛）推进，保持底层表名、API 路径与全部历史路由零破坏兼容。

### 0.2 Reuse-First 复用声明
- **复用既有路由与数据表，不建新顶层实体**：
  - 复用 `PlanRun` 根任务树（ADR-0070 / `plan_run_tree.py:119,134`）表达单专项整场执行，不新建 `Campaign` 表；跨专项验收在项目详情页派生 `Build × 专项` 只读矩阵。
  - 复用既有 `GET /api/v1/jobs/active-by-device`（`jobs.py:34-74`）表达设备当前在跑占用，不重造在跑占用接口。
  - 复用既有执行安全硬门禁（ADR-0030 v1.8 按启用 `mtbf_*` 脚本判套件、ADR-0061 `validate_onboarded_teardown_shape` 按启用 init 足迹判 `disarm`、ADR-0068 按 setup/finish 动作判段级覆盖），不用专项分类标签替代安全门禁。
  - 复用既有 `PUT /api/v1/plans/{id}` 持久化链路（含鉴权、行锁、`expected_updated_at` 与同事务审计），前置一键补齐采用纯无状态草稿合成接口。
  - 复用既有路由 `/projects`、`/orchestration/plans`、`/execution/plan-execute`、`/execution/plan-runs`、`/issue-tracker`、`/devices`、`/script-management`、`/schedules`；`/results` 与 `/test-suites` 保留兼容重定向。
  - 复用既有前端工程底盘（`FilterWorkbench`、`SearchableSelect`、`Sheet`、`ClickableRow`、`useUrlFilterParams`、`StatusBadge`、HSL 语义令牌）与 ADR-0054 共享契约包 `backend/agent/contracts/`。

### 0.3 减法测验（每项拟建改动必须回答「删掉会破坏哪条原始操作」）

| 拟建改动 | 删掉它哪条原始用户操作会失败 / 哪条约束会被破坏 | 归属期次 |
|---|---|---|
| `specialty_registry.py` 8 专项分类注册表 + `aging-ddr`/`flash` 种子 + 模板/`script_tags`/离线默认对齐 + 无状态草稿前置合成 + 快照冻结 `plan["specialty_key"]` | Aging DDR 与刷机无法独立分类；模板与脚本标签持续分散；编辑器无软自检与草稿一键补齐；历史 Run 随 Plan 改专项漂移（**已削减**：去掉「按标签触发安全硬拒」与「独立持久化写接口」） | Wave 1 |
| ADR-0067 §8 修订（通用 `Plan` 单归属自动命中 `log_profile` + 单次归属读快照 + `stp-l1-v3:`） | 工程师在 `/execution/plan-execute` 选通用 Plan 仍被迫按项目复制 N 份方案；双次读窗口会造成预设与报表归属分裂 | Wave 1 |
| `shadow_merge.py` 新首见 `IssueOccurrence` 可空上下文补写 + `GET /projects/{key}/matrix` + `GET /devices/{id}/runs`（仅近期历史） | 新问题无归属上下文；项目矩阵与设备近 5 次历史无数据源（**已削减**：放弃历史 `IssueOccurrence` 回填以严守 ADR-0056 D1/ADR-0062 I1；复用既有 `jobs/active-by-device` 不重造在跑查询） | Wave 1 |
| 4 组 12 页中性导航 + `ENTITY_LABELS` + `/results` & `/test-suites` 重定向 + 物理设备勾选发起测试 | 前端 14 个孤岛页与术语割裂依旧存在，四条端到端入口无法串联 | Wave 2 |
| `PlanEditPage` 前置/核心分层 + 无状态草稿一键补齐 + `PlanRunDetailPage` 单一树导航 | 新建/维护方案仍需手工拼接全部公共前置；详情页仍并存两套父子链控件 | Wave 2 |
| 「运行概览」替换报表墙 + 「项目管理」矩阵入口 + 「结果与问题」3 页签收敛 + 「脚本库」按族折叠 | 首页仍堆砌历史报表、结果与导出仍割裂、脚本页仍残留失效手动建版本入口 | Wave 3 |
| ~~新建独立 `Campaign` 表 / 顶栏全局项目切换器 / 重命名 DB 表与 API / 运行时隐式注入前置 / 回填改写历史 `IssueOccurrence`~~ | **删掉不影响任何原始操作**，反而引入冗余状态机、破坏既有契约或污染计数 | **否决（不做）** |

---

## 1. 核心领域关系模型与五大结构断层收口

### 1.1 目标领域拓扑（7 对象单一事实源）

```mermaid
flowchart LR
    P["测试项目<br/>TestProject + ProjectModel"]
    S["稳定性专项分类<br/>Specialty + specialty_registry.py"]
    PL["测试方案<br/>Plan + PlanStep"]
    TS["用例套件 (MTBF)<br/>TestSuite + TestCase"]
    SC["脚本库<br/>Script + tool_manifest.json"]
    D["物理设备<br/>Device + DeviceLease + ReturnDebt"]
    PR["专项任务（根树）<br/>PlanRun (root_plan_run_id) → JobInstance"]
    IS["结果与问题<br/>IssueSignature / IssueOccurrence / EvidencePublication"]

    SC -->|"引用版本与默认参数"| PL
    S -->|"定义分类、默认模板与软前置契约"| PL
    TS -->|"按启用 mtbf_* 步骤硬绑定 (ADR-0030)"| PL
    P -->|"device.model ⋈ project_model 唯一派生"| D
    P -->|"log_profile（派发时单次快照冻结）"| PR
    PL -->|"选机派发冻结快照"| PR
    D -->|"独占租约执行"| PR
    PR -->|"按根树聚合扫描、去重与导出"| IS
    P -.->|"Build × 专项只读聚合矩阵"| PR
```

### 1.2 五大后端断层与收口决策

| # | 现状断层（基线 `a40f9684c` 实证） | 目标架构裁决 |
|---|---|---|
| **B1** | 专项分类元数据分散在 `specialty` 种子（6 键，缺 `aging-ddr`/`flash`）、`pipeline.py:25`、`aging_ddr`/`flash_unisoc*` 模板 JSON、`script_tags.py:89-98`、`plan_run_offline_policy.py:26-34`；`build_plan_snapshot`（`plan_dispatcher_core.py:1111-1128`）未冻结 `plan["specialty_key"]`。 | **新立 ADR-0072（Proposed v0.2）**：在 `backend/agent/contracts/specialty_registry.py`（ADR-0054 纯契约）建立 8 专项分类单一注册表并迁移补齐 `aging-ddr` / `flash`；对齐 `pipeline.py`、3 份模板 JSON、`script_tags.py` 与 `plan_run_offline_policy.py`（保留任意标签下脚本级离线回退与巡检 `max_offline_seconds` 覆写）；`GET /api/v1/specialties` 保留既有 3 字段（`key / display_name / sort_order`）并增 `contract`；`build_plan_snapshot` 冻结 `plan["specialty_key"]`。 |
| **B2** | `project_log_profile.py:330`（ADR-0067 v1.0 D3）对 `plan.project_id IS NULL` 直接短路返回 `skipped_unbound_plan`；且 `prepare_plan_run` 中预设归属查询与 `_infer_frozen_project_id` 报表查询各自独立读取 `project_model`，并发解绑时可能分裂。 | **ADR-0067 §8 拟升 v1.1 修订草案**（头部维持 `Accepted v1.0` 直至 Owner 终裁）：当 `plan.project_id IS NULL` 且 `evaluated_device_ids` 非空时，若 **100%** 有效设备映射至同一 `USER+ACTIVE` 项目且 `log_profile` 非空，控制面必须自动命中并冻结该预设（`resolution_source="device_derived"`）；跨项目混选或含未映射设备必须 fail-closed 返回 `skipped_device_mismatch`；全 `serial_conflict` 维持抛出 `PlanDispatchError`；`prepare_plan_run` 在剔除 `#2649` 冲突设备后用**唯一一次** `READ COMMITTED` 归属读快照同时服务预设判定与 `PlanRun.project_id` 报表归因（Owner R1 选项 a：`applied(device_derived)` 直取派生项目，众数仅用于非 `applied` 态，冲突设备留痕在 `dispatch_rejected_devices` 且不计入他项目矩阵），在已持 `Plan (FOR SHARE)` 下对唯一派生 `TestProject` 追加 `FOR SHARE` 锁配对 `update_project_facets`；确认指纹协议升 `stp-l1-v3:`。 |
| **B3** | 专项分类标签与步骤/足迹安全义务易被混为一谈（如 `powercycle_adb` 标为 `power-cycle` 但无 APK disarm），同时编辑器缺少非阻断标准前置自检与一键补齐。 | **安全与分类彻底解耦（ADR-0072 D3）**：执行安全硬门禁继续完全归属既有 ADR——ADR-0030 v1.8（按启用 `mtbf_*` 步骤判套件）、ADR-0061（`validate_onboarded_teardown_shape` 按启用 init 足迹判 `disarm`，保留 `powercycle_adb` 与 `usb_net` 既有边界）、ADR-0068（按 setup/finish 动作判段级覆盖）。`specialty_registry.py` 仅驱动非阻断软警告（`contract_warnings`）与纯无状态草稿前置合成 `POST /api/v1/plans/sync-standard-presteps-draft`（零 DB 写，落库复用既有 `PUT/POST /api/v1/plans`）。 |
| **B4** | `shadow_merge.py:183-185` 新建首见 `IssueOccurrence` 未传递归属上下文；`project_catalog.py:147-159` 仅返回扁平最近 5 次 Run 无 `Build × 专项` 矩阵；设备当前占用虽已有 `GET /api/v1/jobs/active-by-device`，但缺单设备近期历史接口。 | ① **严守 ADR-0056 D1 与 ADR-0062 I1，不回填/不改写/不重放历史 `IssueOccurrence`**；仅在 `shadow_merge.py` 创建新首见行时按最佳可得上下文传入可空四列（`project_key`、`specialty_key`、`build_version`、`risk_level`，输入缺失/混 Build/无风险源时合法落 `NULL`）；② 新增 `GET /api/v1/projects/{key}/matrix`（按冻结 `PlanRun.project_id` 与根树聚合，混合 Build 显式分桶）；③ 复用 `GET /api/v1/jobs/active-by-device` 表达当前在跑，仅新增 `GET /api/v1/devices/{id}/runs` 返回近期历史专项任务。 |
| **B5** | `PlanRun` 根树后端（ADR-0070 / B15 `#4357` 已合入）与按根树导出 Jira（`#4299`）需要全站前端以根树为默认聚合粒度承接。 | 全站前端默认以根专项任务树（`parent_plan_run_id IS NULL`）为聚合与操作粒度，单次子任务退居树内节点与展开明细；对接 `plan_run_tree.py` 与 `#4299`。 |

---

## 2. 业务界面术语与底层代码对应（ADR-0059 单一维护点约定）

1. 实施者不得为了匹配界面中文命名而重命名既有数据库表（`plan`、`plan_run` 等）、API 路径（`/api/v1/plans`、`/api/v1/plan-runs` 等）或前端路由路径。
2. 文档作者必须以 [`docs/design/05-data-model.md`](./05-data-model.md) 中的三列「界面名对照」作为唯一 ADR-0059 跨边界术语对照表（已索引至 [`docs/development/writing-conventions.md`](../development/writing-conventions.md) §2），不得另建第二份权威术语表。
3. 前端实施者必须将业务界面实体名词收敛在唯一常量文件 `frontend/src/constants/entityLabels.ts` 中导出，并在 `frontend/src/layouts/navItems.ts` 与 `frontend/src/router/routeTitles.ts` 同源引用。

### 2.1 业务界面术语与代码对应速查（非权威对照，权威对照见 `05-data-model.md`）

| 界面术语（中性） | 代码模型 | DB 表 / 契约源 | API 入口 | 前端路由 |
|---|---|---|---|---|
| 测试项目 | `TestProject` / `ProjectModel` | `test_project` + `project_model` | `/api/v1/projects` | `/projects`、`/projects/:projectKey` |
| 稳定性专项 | `Specialty` / `SpecialtySpec` | `specialty` + `contracts/specialty_registry.py` | `/api/v1/specialties` | `/orchestration/plans?specialty=...` |
| 测试方案 | `Plan` / `PlanStep` | `plan` + `plan_step` | `/api/v1/plans` | `/orchestration/plans`、`/orchestration/plans/:id` |
| 专项任务 | `PlanRun`（Root Tree） | `plan_run` + `plan_run_host` + `plan_run_target_device` | `/api/v1/plan-runs` + `/tree` | `/execution/plan-runs`、`/execution/plan-runs/:runId` |
| 单机作业 | `JobInstance` | `job_instance` + `step_trace` + `segment_projection` | `/api/v1/plan-runs/{id}/jobs` | `/execution/plan-runs/:runId?drawer=:jobId` |
| 用例套件（MTBF） | `TestSuite` / `TestCase` | `test_suite` + `test_case` | `/api/v1/test-suites` | `/orchestration/plans?specialty=mtbf&tab=suites` |
| 物理设备 | `Device` / `DeviceLease` / `DeviceReturnDebt` | `device` + `device_leases` + `device_return_debt` | `/api/v1/devices` + `/api/v1/jobs/active-by-device` | `/devices` |
| 脚本库 | `Script` / `ToolManifest` | `script` + `tool_manifest.json` | `/api/v1/scripts` | `/script-management` |
| 结果与问题 | `IssueSignature` / `IssueOccurrence` / `EvidencePublication` | `issue_signature` + `issue_occurrence` + `evidence_publication` | `/api/v1/jira/handoff` + `/api/v1/results` | `/issue-tracker`（兼容 `/results` 重定向） |

---

## 3. 中性化前端信息架构（IA）与页面契约

本节在 Wave 2 随 [`2026-11-23-frontend-ui-governance-contract.md`](./2026-11-23-frontend-ui-governance-contract.md) v1.1 同步生效，解冻该契约 §5.2 中的 `Dashboard`、`ResultsPage`、`IssueTrackerPage` 与 `SchedulesPage`，同时保留其 §1–§4 与 §6 全部工程原语、URL Query 持久化与 `stp-ui-review` 实机验收门槛。

### 3.1 4 组 12 页侧栏导航（中性定稿）

| 侧栏分组 | 菜单名称 | 路由 | 权限 | 核心变化 |
|---|---|---|---|---|
| **（置顶）** | AI 助手 | `/assistant` | 全员（审批页 admin） | 保持独立页 + 侧栏置顶待审批角标（UI 契约 §4.3） |
| **概览与项目** | 运行概览 | `/` | 全员 | 取代历史报表墙：首屏聚焦在跑根任务树、设备状态、待提单 S 级问题、主机与归还状态及异常置顶条 |
| ↳ | 项目管理 | `/projects` | 全员 | 二级页签收纳「机型归属管理」；详情页 `/projects/:key` 提供 4 页签（`Build × 专项` 覆盖矩阵 / 专项任务含通用方案 / 项目设备池 / 项目配置） |
| **测试与执行** | 测试方案 | `/orchestration/plans` | 全员 | 按 8 专项一级切换；展示专项分类摘要；区分通用与项目特化方案；MTBF 内嵌「用例套件」页签；编辑页将显式 `PlanStep` 视觉分层为「标准前置步骤（默认收起）」+「专项核心步骤」，提供软警告与无状态草稿一键补齐 |
| ↳ | 发起测试 | `/execution/plan-execute` | 全员 | 3 步统一发起流程（选方案 → 按项目过滤选机与兼容性检查 → 实时预览 ADR-0067 派生 `log_profile` 命中与确认）；支持从项目矩阵、物理设备、测试方案带 URL 上下文进入 |
| ↳ | 专项任务 | `/execution/plan-runs` | 全员 | 列表默认按根任务树可折叠展示（保留平铺切换）；详情页移除旧双树并存，落地左侧唯一树导航在「整场汇总 / 单次子节点 Minimap」间切换 |
| ↳ | 定时调度 | `/schedules` | 全员 | 对接 ADR-0055，展示与新建「动态条件（`selector`）」与「固定名单（`fixed`）」双模式 |
| **分析报告** | 结果与问题 | `/issue-tracker` | 全员 | 合并原 `/results`；页内 3 页签：「结果概览」「问题台账」「结果导出（Jira）」（按根任务树导出，折叠收纳旧版手工 XLS 工具） |
| **资源管理** | 物理设备 | `/devices` | 全员 | 底部批量浮条新增主动作「发起测试」（透传 `?devices=...`）；右侧 `DeviceDetailDrawer` 复用 `GET /api/v1/jobs/active-by-device` 展示当前在跑任务并对接 `GET /api/v1/devices/{id}/runs` 展示近 5 次历史专项任务 |
| ↳ | 主机集群 | `/hosts` | 全员 | 保留高密运维视图，归入资源管理分组 |
| ↳ | 脚本库 | `/script-management` | 全员 | 移除 ADR-0051 前失效的手动建版本弹窗；按脚本族折叠；页内 2 页签「测试脚本（`kind=script`）」与「依赖包（`kind=tool`）」；统一「角色 × 专项 × 平台」筛选 |
| ↳ | 网络供给 | `/network-supply` | admin | 归入资源管理分组，保持 ADR-0066 v2.1 功能边界 |
| ↳ | 文件服务器 | `/storage` | admin | 归入资源管理分组，保持中心存储挂载与站点包源监控 |

### 3.2 旧路由兼容与 URL 状态约束
1. 前端路由器必须保留以下无损重定向，不得破坏历史书签、告警通知或外部脚本深链：
   - `/results` → `/issue-tracker?tab=overview`
   - `/test-suites` → `/orchestration/plans?specialty=mtbf&tab=suites`（`/test-suites/:suiteId` 保持可访问，面包屑指回 `/orchestration/plans?specialty=mtbf&tab=suites`）
2. 实施者必须继续维持**页面级项目筛选 + URL Query 持久化**（UI 契约 §4.1，新增跨页查询键 `specialty`、`rootRun`、`devices`），不得在 `AppShell` 顶栏引入全局项目切换器。
3. 实施者进行列表、筛选、抽屉与弹窗改造时必须遵守 UI 治理契约 §2 与 §6 静态守卫（超过 8 项选择器零原生 `<select>`、零裸 `<table>`、零手搓抽屉、零 `window.confirm`）。

---

## 4. ADR 修订与新立清单

> **编号核查（2026-12-07；rebase 后）**：`ADR-0070` / `ADR-0071` 均已 Accepted 合入 `main`（`#4381` 合入 `daf5f59d2`）。本总纲拟新立的专项分类注册表 ADR 使用 **`ADR-0072`**（仍为 Proposed，待独立复核与 Owner 裁决）。

| 文档 / ADR | 动作 | 归属域 (`2026-semantic-ownership.md`) | 核心变更摘要 | 落地 Wave |
|---|---|---|---|---|
| **ADR-0072**（新建，Proposed v0.2） | 新立 ADR | `project-taxonomy`（转 `Accepted` 时按 S15②/⑤ 补锚） | 确立 `backend/agent/contracts/specialty_registry.py`（ADR-0054）为 8 专项分类与软契约真源；明确与 ADR-0030/0061/0068 安全硬门禁解耦；提供无状态草稿前置合成与快照冻结 `plan["specialty_key"]`。 | Wave 1 |
| **ADR-0067**（头部保持 `Accepted v1.0`，新增 `§8` 拟升 v1.1 草案） | 修订 D3 / D4 / D5（§8 草案待终裁；R1 已裁选项 a） | `project-taxonomy`（已有实锚不变） | 放行通用 `Plan(project_id IS NULL)` 在 100% 有效设备唯一映射单一 `USER+ACTIVE` 项目时派生 `log_profile`（`resolution_source="device_derived"`）；单次 `READ COMMITTED` 归属读快照同时服务预设与 `PlanRun.project_id`（`applied(device_derived)` 直取派生项目，众数仅用于非 `applied` 态）；维持 `Plan → TestProject` `FOR SHARE` 无环锁序（配对 `update_project_facets`）；确认指纹协议升 `stp-l1-v3:`。 | Wave 1 |
| **ADR-0029**（v2.6 → v2.7） | 同步说明 | `project-taxonomy` | 记录项目管理页升级为含 `Build × 专项` 覆盖矩阵的派生视图；不解除被挂起的通用 `variables` / `storage_key`。 | Wave 2 |
| **`docs/design/05-data-model.md`** + `writing-conventions.md` | 同步唯一对照表 | — | 按 ADR-0059 §2.3–§2.4 维护三列对照（仅映射与证据，不写定义）。 | Wave 1 |
| **`docs/design/2026-11-23-frontend-ui-governance-contract.md`**（v1.0 → v1.1） | 修订 §4.1 / §5.2 | — | §4.1 增补查询键 `specialty`、`rootRun`、`devices`；§5.2 解除 `Dashboard`、`ResultsPage`、`IssueTrackerPage`、`SchedulesPage` 的 L3 冻结。 | Wave 2 |

---

## 5. Wave 1–3 分批实施路线（ADR-0058 Track B）

每批作为独立 ADR-0058 批次载体 Issue 推进，每批严格 ≤ 5 个实施单元；规划者可以在目录 scope 互不重叠的前提下并行拆单实施。

### 5.1 基线与外部依赖（截至 `origin/main@daf5f59d2`）
- **已合入基线**：`#4357`（B15 U5a 树详情与候选接口，`a11dc0dd2`）、`#4382`（`log_prepare@1.2.0` seed-face 登记，`70eb82017`）、`#4369`（11 套模板升级 `log_prepare@1.2.0`，`f18f597a2`）、`#4370`（`stp-ui-review` 通用 UX 巡检器，`631bc501d`，Wave 2/3 B 轨预览验收可以直接复用）、`#4381`（`ADR-0071` Accepted v1.0，`daf5f59d2`）。
- **仍在途依赖**：`#4299`（按根树展开 Jira Handoff，Wave 3-U3 对接其后端契约）。

### 5.2 Wave 1（载体 `#4388`）：领域真源、通用方案预设命中与跨实体读接口

> **交付状态（ADR-0058 D13.2）**：本批经既有 `/execution/plan-execute` 与 `/orchestration/plans` 直接交付「通用方案单归属命中 `log_profile`」与「`aging-ddr`/`flash` 独立分类」两项可见结果；其余全站新界面入口为底座就绪，归 Wave 2 / Wave 3 交付。

| 单元 | 覆盖范围 | 关键判据与不变量 | 实施档位 | 合入前复核 |
|---|---|---|---|---|
| **W1-U1** | 新立 **ADR-0072**（v0.2）+ **ADR-0067 §8** 拟升 v1.1 草案（保持 `Accepted v1.0` 头部）+ 更新 `05-data-model.md` / `writing-conventions.md` / `2026-semantic-ownership.md` / `adr/README.md` / 本总纲 + Agent Note | `#4381`/`ADR-0071` 已合入；`ADR-0067` 原日期与 v1.0 生效态不动；ADR-0059 自查与 S1–S15/S5x 全绿。 | 高阶 | **必须** |
| **W1-U2** | `backend/agent/contracts/specialty_registry.py` + Alembic 种子迁移（`aging-ddr`/`flash`）+ 对齐 `pipeline.py` / 3 份模板 JSON / `script_tags.py` / `plan_run_offline_policy.py` + `GET /api/v1/specialties`（保留 3 字段加 `contract`）+ `POST /api/v1/plans/sync-standard-presteps-draft` 与软警告 + `build_plan_snapshot` 冻结 `plan["specialty_key"]` | C6 纯度；不改 ADR-0030/0061/0068 安全门禁（`powercycle_adb` 保持合法）；离线策略保留任意标签脚本回退与 `max_offline_seconds` 覆写；草稿合成零 DB 写且尊重 `clean_env` 顺序。 | 高阶 | **必须** |
| **W1-U3** | `project_log_profile.py` + `plan_dispatcher_sync.py` + `plan_confirmation.py` + `plan_parameter_projection.py` + `plans.py` + 前端 `types.ts` 与指纹常量（落地 ADR-0067 §8，待 Owner 裁决后转 ready） | 全 `serial_conflict` 抛 `PlanDispatchError`；`prepare_plan_run` 用单次 `READ COMMITTED` 归属读快照同时产预设与 `PlanRun.project_id`（`applied(device_derived)` 直取派生项目、不被他项目冲突设备反超，众数仅用于非 `applied` 态）；保持 `Plan → TestProject` `FOR SHARE` 无环锁序；指纹协议升 `stp-l1-v3:`。 | 高阶 | **必须** |
| **W1-U4** | `shadow_merge.py`（仅新首见 `IssueOccurrence` 按最佳可得上下文传可空 4 列，不回填历史）+ `GET /api/v1/projects/{key}/matrix` + `GET /api/v1/devices/{id}/runs`（仅近期历史，复用 `jobs/active-by-device`）+ `frontend/src/utils/api/types.ts` | 严守 ADR-0056 D1 与 ADR-0062 I1；可证明输入落盘对应列，缺失/混 Build/无风险源合法落 `NULL`；矩阵按冻结 `PlanRun.project_id` 与根树聚合；`devices/{id}/runs` 索引查询无 N+1。 | 高阶 | **必须** |

### 5.3 Wave 2：全站 4 组 12 页导航与「方案 → 选机 → 执行」主闭环（5 单元）

| 单元 | 覆盖范围 | 关键判据与不变量 | 实施档位 | 合入前复核 |
|---|---|---|---|---|
| **W2-U1** | `2026-11-23-frontend-ui-governance-contract.md` v1.1 + `entityLabels.ts` + `navItems.ts` + `routeTitles.ts` + `router/index.tsx`（4 组 12 页 + `/results` & `/test-suites` 重定向） | 导航文案与 `RouteTitle` 同源；旧书签无 404；保持页面级项目筛选无顶栏切换器。 | 中/高阶 | 否 |
| **W2-U2** | `DevicesPage`（批量浮条主动作「发起测试」≤ 4 按钮，透传 `?devices=...`）+ `DeviceDetailDrawer`（复用 `jobs/active-by-device` + 对接 `devices/{id}/runs`） | 遵守 UI 契约 §2.2/§3.2（首屏高度预算、右侧 `Sheet` 懒加载、`docOverflow === 0`）。 | 中/高阶 | 否 |
| **W2-U3** | `PlanListPage`（8 专项切换 + 通用/项目分层 + MTBF 内嵌套件）+ `PlanEditPage`（标准前置默认折叠 + 软警告 + 调用无状态草稿合成并经既有 `PUT` 保存） | 底层保持显式 `PlanStep`（ADR-0020）；复用同一套件组件不双写。 | 高阶 | **必须** |
| **W2-U4** | `PlanExecutePage`（消费 `?project=&specialty=&plan=&devices=` 上下文透传 + 展示 ADR-0067 `device_derived` 命中/混选回退原因） | 预览与派发复用 `stp-l1-v3:` 指纹；不破坏 ADR-0063 vbus 与 ADR-0066 网络供给。 | 高阶 | **必须** |
| **W2-U5** | `PlanRunListPage`（默认根树可折叠 + 平铺切换）+ `PlanRunDetailPage`（移除旧双树并存，左侧唯一树导航切换「整场汇总 / 单次子节点 Minimap」） | 复用 `plan_run_tree.py` 与现有状态机（ADR-0065 `finishing` / ADR-0068 段级）；终态自动停轮询。 | 高阶 | **必须** |

### 5.4 Wave 3：运行概览、项目管理矩阵、结果与问题收敛、脚本库与定时调度（4 单元）

| 单元 | 覆盖范围 | 关键判据与不变量 | 实施档位 | 合入前复核 |
|---|---|---|---|---|
| **W3-U1** | `Dashboard` 重构为「运行概览」（在跑根任务树 + 异常置顶条 + 4 项紧凑 KPI + 活跃项目速览） | 历史统计图表迁至「结果与问题 · 结果概览」；错误态不得渲染 `0`。 | 中/高阶 | 否 |
| **W3-U2** | `ProjectsPage`（2 页签：项目列表 + 机型归属管理）+ `ProjectDetailPage`（4 页签：`Build × 专项` 矩阵、专项任务含通用方案、项目设备池、项目配置） | 矩阵空格跳 `/execution/plan-execute?project=&specialty=`；已测格跳根任务详情；遵循 ADR-0029 v2.5。 | 中/高阶 | 否 |
| **W3-U3** | `IssueTrackerPage` 升级为「结果与问题」（3 页签：结果概览 / 问题台账 / 按根树导出 Jira + 折叠旧版手工工具）+ 清理原 `ResultsPage` 冗余代码并保留路由重定向 | 结果概览按 `项目 × Build × 专项` 汇总；导出页签对接 `#4299` 按 `root_plan_run_id` 自动展开 MTK/UNISOC 导出。 | 高阶 | **必须** |
| **W3-U4** | `ScriptManagementPage` 升级为「脚本库」（移除失效手动建版本弹窗、按族折叠、`测试脚本 / 依赖包` 2 页签、统一角色×专项×平台筛选）+ `SchedulesPage` 展示 ADR-0055 动态选机 | 严格遵守 ADR-0051 只读包源语义；同步从静态守卫 allowlist 移除本批触及违例页。 | 中/高阶 | 否 |

---

## 6. 验收门槛与停止条件分级（ADR-0058 D12 / D13）

### 6.1 通用技术门禁（L0–L3）
- **后端单元（Wave 1）**：
  - 实施者必须经内存保护入口 `.venv/bin/python scripts/run_pytest.py` 执行受影响隔离单测与 testcontainers PostgreSQL 并发/迁移测试；
  - `.venv/bin/python scripts/run_gates.py check:quick` 与 required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）全绿。
- **前端单元（Wave 2 / Wave 3）**：
  - `npm --prefix frontend run typecheck` + 受影响 `vitest` 单测 + 静态 UI 契约守卫全绿；
  - 凡涉及列表页、壳层、抽屉或主工作流的单元，实施者必须在隔离预览栈 `stp-ui-review`（`.agents/skills/ui-preview-review/SKILL.md`，可以复用已合入 `#4370` 的 UX 巡检器）完成双视口（`1440×900` / `1280×800`）双主题（亮/暗）Playwright 截图人工审阅，满足 `docOverflow === 0`、同排控件高度差 ≤ 2px、抽屉焦点陷阱与 Esc 归位；验证结束后，执行者必须运行 `.venv/bin/python tools/dev/ui_review_env.py down` 清理容器。

### 6.2 真实用户入口验收（L4，由 Owner 指定独立执行工作面执行）
- **Wave 1 独立验收（经既有入口）**：
  1. 在既有 `/execution/plan-execute` 选通用 `Plan(project_id IS NULL)` 与单一 `USER+ACTIVE` 项目设备点击预览 → 界面确认 `project_preset` 自动命中（`device_derived`）；混入他项目设备后立即回退显示 `skipped_device_mismatch`；
  2. 在既有 `/orchestration/plans` 与模板选择器中可见独立分类 `aging-ddr` 与 `flash`，且 `powercycle_adb` 方案保存与派发正常。
- **Wave 2 / Wave 3 全站闭环验收**：
  1. `/projects/:key` 矩阵空位格 → 带上下文跳转 `/execution/plan-execute` 发起并回显；
  2. `/devices` 勾选空闲设备发起测试，点击「测试中」行打开右侧抽屉直达在跑任务与近 5 次历史；
  3. 含补跑子任务的根 `PlanRun` 详情页左侧树切换「整场汇总 / 子节点」→ 跳转「结果与问题 · 结果导出（Jira）」按根树自动展开预检与预览；
  4. `/orchestration/plans` 方案编辑器一键草稿补齐并保存；访问 `/results` 与 `/test-suites` 自动平滑重定向。

### 6.3 停止条件分级（ADR-0058 D12 第 8 条）
- **【安全停止】**（只有 Owner 可以裁定续行）：
  1. ADR-0067 派生 `log_profile` 在跨项目混选或含未映射设备时出现误命中；
  2. 出现 `TestProject → Plan` 逆序加锁风险；
  3. 迁移或写路径对既有生产数据或 `IssueOccurrence` 事实表造成覆盖、改写或重复发生计数；
  4. Jira / 15.4 导出流程在预检未通过时向共享根写入副作用。
- **【判据不符】**（规划者核实事实、写明依据后可以裁定续行并通知 Owner，不得扩大范围）：
  1. `#4381`（`ADR-0071` Accepted）已合入后引起的 `docs/adr/README.md` 正常 rebase 顺延（本分支已完成）；
  2. `#4299` 后端字段命名微调引起 Wave 3-U3 类型适配调整。

---

## 7. 明确不做（Out of Scope）

以下各项均不在本次重构范围内，实施者不得在 Wave 1–3 中执行：

1. 不得新建 `Campaign` 顶层数据库表或引入 `Plan` 与 `PlanRun` 之外的新调度实体；
2. 不得重命名既有数据库表名、API 路径或核心路由；
3. 不得在 `AppShell` 顶栏引入全局项目切换器；
4. 不得在运行时隐式注入未落库的公共前置步骤；
5. 不得以专项分类标签替代 ADR-0030、ADR-0061 或 ADR-0068 既有的步骤/足迹安全硬门禁；
6. 不得回填、改写或重放历史 `IssueOccurrence` 事实行，也不得重复实现既有 `GET /api/v1/jobs/active-by-device`；
7. 不得改造 `RunReportPage`、`FileServerPage`、`NetworkSupplyPage`、`Assistant*` 与 `SettingsPage` 的内部业务逻辑；
8. 不得触碰 FIFO auto-merge 队列脚本、生产 DB 连接池模型（ADR-0047）及 Agent 提权边界（ADR-0037）。
