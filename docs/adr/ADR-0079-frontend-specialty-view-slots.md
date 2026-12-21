# ADR-0079：前端专项结果展示架构——统一平台底座与契约化专项视图插槽

- 状态：**Accepted** v1.1（2026-12-12 Owner 确认「底座统一、插槽定制、契约驱动、原语复用」原则并批准先行固化为平台规范；2026-12-21 v1.1 修订：同步 `ADR-0078 v1.1` 高频实时掌控面定位，复用既有 `PlanRunDetailPage` 入口与独立子组件挂载时沿用本 ADR 插槽注册表与四类原语）
- 优先级：P1
- 目标里程碑：M8
- 日期：2026-12-12
- 版本记录：
  - v1.0（2026-12-12）：初版定稿，确立前端专项结果展示的「统一底座 + 契约化专项视图插槽（Shell + Specialty Slots）」架构、四类数据形态原语复用模型、前后端契约分工与渐进落地路径。
  - v1.1（2026-12-21）：依批次 `V2-S4` `#4576` v1.2 同步关联区与 §5 阶段 3——对齐 `ADR-0078 v1.1` 摒弃重型前端编排 UI、聚焦高频实时掌控面的定位，明确 `V2-S4` 复用既有 `PlanRunDetailPage` 入口并以独立子组件挂载时沿用本 ADR 插槽注册表与四类原语组件。
- 决策者：Owner（2026-12-12 裁决拍板、2026-12-21 `#4576` v1.1 同步裁决）；起草：Claude Code
- 标签：前端架构, 专项视图, 可观测性, 契约驱动
- 归属域：semantic-ownership frontend-specialty-views
- 关联：
  [ADR-0013](./ADR-0013-frontend-feature-expansion.md)（前端功能模块扩展）；
  [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md)（契约写作约定）；
  [ADR-0068](./ADR-0068-specialty-segment-evidence.md)（开关机与 Aging DDR 段级设备执行量与证据归属）；
  [ADR-0070](./ADR-0070-plan-run-subplan-tree-and-log-rollup.md)（父子 PlanRun 树与根级聚合边界）；
  [ADR-0072](./ADR-0072-specialty-registry-and-plan-contract.md)（8 专项规范分类注册表 `specialty_registry.py` 与 `plan_snapshot` 冻结 `specialty_key`）；
  [ADR-0078](./ADR-0078-v2-frontend-openapi-ws-and-workbench.md)（V2 前端 OpenAPI 自动类型生成、原生 WS/SSE 增量推流与高频实时掌控面）；
  [`docs/design/2026-11-23-frontend-ui-governance-contract.md`](../design/2026-11-23-frontend-ui-governance-contract.md)（前端 UI 治理契约）；
  `#4467`、`#4468`、`#4469`、`#4263`、`#4296`。

---

## 1. 背景与现场实证

### 1.1 四层问题拆解：为什么单一通用视图必然失效

用户打开专项任务（`PlanRun`）结果页时，本质上需要依次回答四层问题：

| 层次 | 核心问题 | 跨专项是否同构 |
|---|---|---|
| **L1 调度与执行层** | 跑了哪些设备？每台在线或离线、执行态如何？卡在哪一步？租约与归还是否干净？ | **100% 同构**（平台通用） |
| **L2 动作有效性层** | 要求的测试动作实际执行了多少？ | **高度异构**（计量单位按专项不同） |
| **L3 异常与定性层** | 失败或异常是产品缺陷还是测试环境/工具问题？ | **高度异构**（故障模型按专项不同） |
| **L4 交付产物层** | 本轮需要提取什么报告或证据用于过门禁或提单？ | **高度异构**（产物形态按专项不同） |

对照 `backend/agent/contracts/specialty_registry.py`（ADR-0072）登记的 8 个规范专项，L2–L4 的核心数据形态存在根本差异：

- **Monkey / 通用长稳**：有效时长、AEE / UNIVIEW 崩溃与 ANR 签名排行、主机汇总与控制面 merge 报表、Jira 交付包；
- **MTBF**：多用例 Pass / Fail 矩阵与测试套件覆盖率；
- **Aging DDR**：`module_pass` 轮次（如 `7/7`）、每轮 `REBOOT_DST` 耗时分布、`/cache/ddr_test_flag` 校验、运行期电量与 USB 供电档位、单机 `ddr_report_*.csv`；
- **开关机 / 休眠唤醒**：实际完成循环次数、单次耗时分位、卡死或掉入下载模式设备分布；
- **刷机**：烧录前后版本号迁移对照、失败阶段漏斗（端口枚举 / 传输 / 校验 / 后置 root）与成功设备集合。

现行 `PlanRunDetailPage` 围绕「Monkey 崩溃统计 + Scan/Merge 归档」演化成单一隐式模板。2026-12-10 至 2026-12-12 对 P525AA 7 轮 Aging DDR 挂测（Plan `#378`，4 个 PlanRun 共 194 台去重设备）的复盘暴露了套用单一模板的典型失效：

1. **核心判定证据不可见**（`#4467`）：`aging_ddr_finish` 产出的轮次指标仅停留在 `step_trace.output`，`.csv`/`.json` 未登记为 `JobArtifact`，页面既看不到完成轮次也下载不到报告；
2. **环境根因被实时快照掩盖**（`#4468`）：3 台设备在第 7 轮 DST 临近结束时因主板直插 500mA USB 口供电不足触发 UVLO 欠压断电（同机 1500mA 工业 Hub 口全程稳在 70%），事后充回 70% 后前端完全无痕；
3. **异常摘要过浅且产生误导性红警**（`#4469`）：UNIVIEW `Reboot.103000002` 在前端仅呈现 `uvlo` 标签而非 `pwroff_reason` 摘要，同时不走 Scan-Result-GT 链路的 Aging DDR 持续展示 `scan_failed: true` 状态。

### 1.2 另一端陷阱：避免按专项复制整套分叉页面

与「一刀切通用页」相对的另一端陷阱，是为每个专项复制一套独立的 `PlanRun` 详情页与单机抽屉。一旦页面整套分叉，每增加一项平台通用能力（如父子 PlanRun 树 `#4296`、筛选与切机抽屉、设备归还面板、分级中止弹窗或 OpenAPI 类型迁移），都需要同步修改多套页面，导致维护成本线性膨胀。

因此，平台需要确立**「底座统一、插槽定制、契约驱动、原语复用」**的长期架构边界。

---

## 2. 决策

> 以下 D1–D5 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 双层结构：统一平台底座（Shell）与声明式专项视图插槽（Specialty Slots）

1. 前端必须将 `PlanRun` 详情页与单机作业（`JobInstance`）详情抽屉划分为「统一平台底座（Shell）」与「专项视图插槽（Specialty Slots）」两层。
2. 前端必须在统一平台底座中收敛全部跨专项同构能力，包括：`PlanRun` 状态与时间窗、父子 PlanRun 树（ADR-0070）、主机维度分布、设备筛选与切机抽屉框架、重试/中止/设备归还操作、运行事件流及通用环境遥测（如 USB 供电档位与运行期最低电量）。
3. 实施者不得为单一专项复制或维护独立分叉的整套 `PlanRun` 详情页壳子或单机抽屉壳子。
4. 前端必须以 `specialty_key`（真源为 ADR-0072 的 `SPECIALTY_REGISTRY`，运行期优先读取 `PlanRun` 冻结快照中的 `specialty_key`）作为索引，在统一注册表中声明式装配以下 3 个标准插槽：
   - **插槽 1（专项 KPI 与有效性摘要区）**：展示该专项的核心有效性度量与结论摘要，并声明式控制不适用通用卡片的显隐；对于不依赖日志扫描合并链路的专项（如 `aging-ddr`、`flash`），前端默认不得将空置的 AEE 崩溃面板或 `scan_failed` 告警作为主视图呈现。
   - **插槽 2（设备表专项扩展列）**：为每个专项声明 2 至 4 个高价值摘要列（例如 `aging-ddr` 的轮次进度 / Flag / 最低电量，`flash` 的刷前→刷后版本 / 阶段，`mtbf` 的用例通过/失败数）。
   - **插槽 3（单机抽屉专项详情与交付产物区）**：展示单机维度的专项结构化证据摘要，以及该专项专属产物（如 `ddr_report_*.csv`、用例报告或归档包）的受控下载入口。
5. 当 `PlanRun` 未标记 `specialty_key` 或命中的 `specialty_key` 尚未注册专属模板时，前端必须回退到通用默认视图模板，不得抛错或渲染空白页。

### D2 契约驱动：后端沉淀结构化事实，前端只做薄消费

1. 实施者必须在后端通过受控 Schema 输出专项结构化摘要与标准产物登记（新端点必须遵循 ADR-0078 D1，通过 OpenAPI 3.1 自动生成前端类型），前端不得在浏览器端用正则解析自由文本日志或脆弱的 stdout 字符串来推导业务结论。
2. 实施者必须将专项收尾脚本产出的可交付文件（如 `aging_ddr_finish` 的 `.csv` / `.json` 报告）登记为受控产物，并经带归属校验（`plan_run_id` / `job_id`）的下载端点暴露给前端；实施者不得要求用户在前端页面上通过中心存储裸路径手工查盘。
3. 专项视图标签仅用于界面装配与可视化组织；实施者不得以 `specialty_key` 或前端模板配置替代 ADR-0030、ADR-0061、ADR-0068 定义的后端执行安全与有效性判定门禁（与 ADR-0072 边界一致）。

### D3 四类数据形态原语复用模型

1. 前端必须将跨专项复用的视觉呈现抽象为数据形态原语组件，由各专项模板通过声明式配置组合；实施者不得为同一数据形态重复实现平行图表或表格：
   - **轮次/进度型原语**：服务于 `aging-ddr`、`power-cycle`、`sleep` 等按循环/阶段计量的专项（呈现完成轮次分布、单轮耗时分位、标志位与失败轮次归因）；
   - **崩溃/事件排行型原语**：服务于 `monkey`、`mtbf` 及带异常日志采集的长稳专项（复用 `AnomalyDashboard`、`DedupReportCard` 与带事件摘要的 `LogEventsCard`）；
   - **用例矩阵型原语**：服务于 `mtbf` 等多用例套件专项（复用 `TestCaseResultsCard`）；
   - **状态迁移/阶段漏斗型原语**：服务于 `flash`、`ops` 等一次性动作专项（呈现版本/状态前后对照与失败阶段漏斗）。
2. 实施者新增专项模板时，必须优先复用上述原语并仅补充该专项独有的数据映射；只有现有原语无法承载新专项的本质度量时，实施者才可以新增原语组件并在注册表中登记。

### D4 与通用环境遥测及异常摘要的正交关系

1. 实施者必须将属于基础设施与设备通用健康度的观测项——包括设备 USB 供电能力（`usb/current_max`）、单机作业运行期最低电量（`#4468`）以及 UNIVIEW/AEE 异常事件元数据摘要（`#4469`）——作为平台底座能力接入，不得将其绑定为单一专项的私有字段，使所有专项自动共享环境误报定性能力。
2. 控制面与前端跨多个关联 `PlanRun` 的去重汇总与根树聚合必须遵循 ADR-0070（`#4296`）的父子 `PlanRun` 树契约；前端专项视图插槽可以消费根树聚合投影，但不得在前端自行拼凑第二套跨 `PlanRun` 去重口径。

### D5 渐进演进与验证纪律

1. 实施者必须采用渐进接入方式落地本规范，不得在单次变更中推倒重写全部 8 个专项的既有前端页面。
2. 实施者必须以 `aging-ddr` 作为首个非崩溃型标杆专项跑通前端专项视图注册表与三个标准插槽（承接 `#4467` 与 ADR-0068 段级证据）；随后建议优先将 `power-cycle` 与 `sleep` 接入轮次/进度型原语以验证跨专项复用度；存量 `monkey` 与 `mtbf` 可以保留现有崩溃与用例视图作为默认实现。
3. 涉及页面布局、插槽显隐切换、扩展列排版与产物下载交互的实施 PR，实施者必须遵循 `docs/development/testing.md` §4 与 ADR-0078 D4，经隔离预览与真实浏览器（Playwright）验收，不得仅以 jsdom 单元测试替代。

---

## 3. 备选方案与权衡

- **备选 A（继续维持单一通用 `PlanRun` 页面，仅在抽屉底部叠加更多折叠块）**：不采用。不同专项的 L2–L4 核心指标与不适用模块存在本质差异，继续堆叠折叠块会让主视区充斥空置图表与假红警（如无 scan 专项的 `scan_failed`），关键判定依据被埋在多层折叠之后。
- **备选 B（为每个专项新建完全独立的页面路由与整套组件树）**：不采用。8 个专项并行维护 8 套页面壳子会令通用能力（父子 Run 树、归还面板、筛选器、WS 增量更新）的改动成本乘以 8，违背长期复利与维护带宽约束。
- **备选 C（完全由后端下发 JSON Schema 动态表单/低代码页面描述）**：不采用。过度抽象会丧失高密度工程工作台的交互精度与静态类型安全，且在当前仅 8 个规范专项的规模下投入产出比偏低。

---

## 4. 影响与边界

- **前端结构**：引入 `specialty_key → SpecialtyViewConfig` 注册表与 3 个标准插槽点，收拢分散的专项条件判断，避免在 `PlanRunDetailPage` 各处散落 `if (specialty === ...)` 补丁。
- **前后端协作**：推动专项收尾产出（如 `aging_ddr_finish`、`powercycle_finish`）与 ADR-0068 段级证据、OpenAPI 3.1 自动生成类型（ADR-0078 D1）对齐，使同一份结构化投影复用于前端视图、导出报表、根树聚合与 AI 诊断。
- **语义归属表同步**：在 `docs/design/2026-semantic-ownership.md` 新增 `frontend-specialty-views` 归属行，锚定本 ADR 决策节，与 `frontend-feature-expansion`（ADR-0078）及 `project-taxonomy`（ADR-0072）明确划界。

---

## 5. 落地与后续动作

1. **阶段 1（底座注册表 + `aging-ddr` 标杆）**：落地前端 `SpecialtyViewRegistry` 与 3 个标准插槽；承接 `#4467`（Aging DDR CSV/JSON 产物登记与结构化摘要展示），并协同 ADR-0068（`#4263`）段级证据落地；同步推进底座级能力 `#4468`（USB 供电档位与运行期最低电量）与 `#4469`（UNIVIEW 事件摘要与终态前补拉）。
2. **阶段 2（轮次型原语复用验证）**：将 `power-cycle` 与 `sleep` 接入同一套轮次/进度型原语组件；为 `flash` 接入状态迁移/阶段漏斗型原语。
3. **阶段 3（与 V2 高频实时掌控面合流）**：在 `ADR-0078 v1.1` 竖切 4（`V2-S4`）高频实时掌控面复用既有 `PlanRunDetailPage` 入口并以独立子组件挂载时，直接沿用本 ADR 的插槽注册表与四类原语组件，避免 V1 到 V2 的重复建设。

---

## 6. 关联实现与文档

- 专项分类真源：`backend/agent/contracts/specialty_registry.py`（[ADR-0072](./ADR-0072-specialty-registry-and-plan-contract.md)）
- 段级证据契约：[ADR-0068](./ADR-0068-specialty-segment-evidence.md)（`#4263`）
- 父子 PlanRun 树与根级聚合：[ADR-0070](./ADR-0070-plan-run-subplan-tree-and-log-rollup.md)（`#4296`）
- V2 前端契约：[ADR-0078](./ADR-0078-v2-frontend-openapi-ws-and-workbench.md)
- 现行 `PlanRun` 详情页与单机抽屉：`frontend/src/pages/execution/PlanRunDetailPage.tsx`、`frontend/src/components/plan-run/DeviceDetailDrawer.tsx`、`frontend/src/components/plan-run/AnomalyDashboard.tsx`、`frontend/src/components/plan-run/LogEventsCard.tsx`
- 关联缺口单：`#4467`、`#4468`、`#4469`
