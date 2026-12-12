# B20 W3-U2：项目管理 2 页签收纳与项目详情 4 页签（Build × 专项覆盖矩阵）

Status: implemented
Class: feature
Refs: #4447

## Decision

按批次 B20（载体 #4447）与领域/前端 IA 重构总纲 v1.2 §5.4 实施 `W3-U2`：

1. **`ProjectsPage` 拆分为 2 个 URL 同步页签（`?tab=projects|models`）**：
   - 标题同源 `ENTITY_LABELS.project`（「项目管理」）；
   - 「项目列表」页签聚焦项目卡片、生命周期/facet 筛选与卡片内「发起测试」直达入口（`/execution/plan-execute?project=:key`）；
   - 低频「机型归属管理」页签收纳 `InventoryModelsTable`、`MapModelsDialog` 与 SEED 待转正队列（页签显示待归属 + SEED 待办计数，点击顶栏「待归属设备」KPI 亦可直切）。
2. **`ProjectDetailPage` 拆分为 4 个 URL 同步页签（`?tab=matrix|plans|devices|config`）**：
   - **Build × 专项矩阵（默认）**：由 `ProjectCoverageMatrixTab.tsx` 消费 Wave 1 W1-U4 `GET /api/v1/projects/{key}/matrix` 与近 30 天风险摘要；已测格显示根任务 ID、状态、全树设备/节点数与通用方案标记并直达 `/execution/plan-runs/:rootId`；常规未测空位格带入 `/execution/plan-execute?project=:key&specialty=:spec`（后端合成 `unassigned`「未分类」列与归档项目渲染只读占位 `—`）；兼容 `single` / `mixed` / `unknown` 三桶与 `truncated` 截断提示，报错时渲染错误条不吞空矩阵；
   - **专项任务与方案**：由 `ProjectPlansAndRunsTab.tsx` 按根任务树展示本项目近期专项任务（仅展示根行设备数避免顺序链/补跑重复累加，并提示 `子任务运行中` / `含失败子任务`）与项目专属测试方案，并提供跳转测试方案库（`/orchestration/plans`）与受 `ACTIVE` 状态门控的发起入口；
   - **项目设备池**：以标准 `Table` 展示项目设备，保留 `#3194` 过滤后截断判据与 `#3497 F1` 错误态，并在页签头部提供受 `ACTIVE` 状态门控的「发起测试」入口；
   - **项目配置**：收纳 ADR-0029 v2.7 `MODEL`/`PRODUCT` 归属规则与 ADR-0067 v1.1 `log_profile` 展示/编辑，同步修正旧文案以准确说明通用测试方案单归属自动派生生效语义，不解除挂起的 `variables` / `storage_key`。

## Alternatives

- **在 `ProjectDetailPage` 继续单页垂直堆叠矩阵、任务、设备与配置卡片**：页面过长且在默认首屏并发发起全部 6 个查询；改为 4 个按需启用查询的 URL 页签可同时降低首屏负载与视觉噪音。

## Verification

- 前端类型/静态检查与单测：`npm --prefix frontend run type-check`、`eslint --max-warnings 0`、`knip --include files --dependencies`（0 孤儿文件）、定向 Vitest `ProjectsPage.test.tsx` + `ProjectDetailPage.test.tsx` **39/39 passed**、全量 Vitest **170 文件 1591 用例通过**。
- 仓级门禁：Python 前端静态守卫 `tests/test_frontend*.py` **31 passed**；`scripts/run_gates.py check:quick` **17/17 gates PASS**。
- 隔离实机预览（`stp-ui-review`）：首轮实机探针捕获 flex-col 容器内 `StateTabs` 缺 `shrink-0` 导致长表页签塌缩，补齐 `shrink-0` 与计数内嵌并复测后，Playwright 双视口（`1440×900` & `1280×800`）双主题（亮/暗）定向探针 **19/19 PASS**（`docOverflow === 0`、0 `pageerror`、0 `console.error`、0 HTTP 5xx），人工审阅 6 张截图并顺手修正 `detail-rules` `CardHeader` 缺 `flex-row` 导致标题居中；预览容器经 `ui_review_env.py down` 清理。
- 远端 required CI：待 PR 推送后观察 6 项 required checks。

## Revisit

- 待生产部署后在 L4 联调验证 `Build × 专项` 空位格 → `/execution/plan-execute?project=&specialty=` → 派发完成回流矩阵全闭环。
