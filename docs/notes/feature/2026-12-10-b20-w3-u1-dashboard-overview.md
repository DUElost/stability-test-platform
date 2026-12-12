# B20 W3-U1：首页重构为「运行概览」并迁移历史统计图表至「结果与问题 · 结果概览」

Status: implemented
Class: feature
Refs: #4447

## Decision

按批次 B20（载体 #4447）与领域/前端 IA 重构总纲 v1.2 §5.4 实施 `W3-U1`：

1. 将 `frontend/src/pages/Dashboard.tsx` 从历史报表墙重构为「运行概览」（标题同源 `ENTITY_LABELS.dashboard`），首屏聚焦 4 项实时运行能力：
   - **异常置顶条**：仅在存在设备异常告警、降级/离线主机、近期 S 级风险或风险查询异常时渲染，提供直达 `/devices`、`/notifications`、`/hosts`、`/issue-tracker?tab=overview` 的深链，保留 `#2364`/`#2447` 分类错误文案与陈旧数据提示；
   - **4 项紧凑 KPI**：在跑专项任务（根任务树）、物理设备（测试中 / 空闲 / 总量）、近期 S 级风险与主机集群在线态；任何查询失败时严格显示 `—` 与 `加载失败`（严守 UI 契约 §1.4，不得渲染 `0`）；
   - **正在运行的专项任务（按根任务树聚合）**：复用 W2-U5 `buildPlanRunListTreeRows` 折叠 `RUNNING / QUEUED / PRECHECK / finishing` 活跃节点，卡片直达 `/execution/plan-runs/:rootId`；
   - **活跃项目速览**：消费 `api.projects.listActive()`，按在跑数与设备数排序展示前 6 个在用项目并直达 `/projects/:key`。
2. 抽离原首页 8 张历史趋势/分布/排行图至 `frontend/src/components/results/ResultsTrendsSection.tsx`，挂载于 `frontend/src/pages/results/ResultsPage.tsx`（即 `/issue-tracker?tab=overview`「结果与问题 · 结果概览」），保证既有历史统计能力零丢失且 `knip --include files` 零孤儿文件。

## Alternatives

- **直接从 `Dashboard.tsx` 删除 8 张历史图表待 `W3-U3` 再恢复**：会触发 `knip` 孤儿文件失败并在 `W3-U1` 与 `W3-U3` 之间造成历史趋势视图断档，否决。
- **在 `Dashboard` 中新建专用聚合后端端点**：当前 `stats/dashboard-summary`、`plan-runs`、`projects?status=ACTIVE`、`results/summary` 均已就绪，按 Gate-0 Reuse-First 复用既有只读接口即可，避免引入冗余聚合路由。

## Verification

- 前端类型/静态检查与单测：`npm --prefix frontend run type-check`、`eslint --max-warnings 0`、`knip --include files --dependencies`（0 孤儿文件）、全量 Vitest **171 文件 1600 用例通过**（含新增 `Dashboard.test.tsx` 8 项与 `ResultsTrendsSection.test.tsx` 3 项）。
- 仓级门禁：Python 前端静态守卫 `tests/test_frontend*.py` **31 passed**；`scripts/run_gates.py check:quick` **17/17 gates PASS**。
- 隔离实机预览（`stp-ui-review`）：Playwright 双视口（`1440×900` & `1280×800`）双主题（亮/暗）定向探针 **14/14 通过**（`docOverflow === 0`、0 `pageerror`、0 `console.error`、0 HTTP 5xx），人工审阅首轮截图发现 `1280×800` 顶栏因副标题过长截断标题「运行概览」，已按 UI 契约 §3.1.3 精简顶栏副标题与动作按钮并复测确认；`tools/dev/ux_invariant_crawler.mjs` 巡检 **14 路由 0 错误**；预览容器经 `ui_review_env.py down` 清理。
- 远端 required CI：待 PR 推送后观察 6 项 required checks。

## Revisit

- 待 `W3-U3` 清理 `ResultsPage.tsx` 独立壳层并升级「结果与问题」3 页签时，直接复用 `ResultsTrendsSection.tsx` 作为「结果概览」下半区历史趋势模块。
- 若后续 `dashboard-summary` 增补设备归还欠账（`return_debt`）汇总计数，可在异常置顶条直接挂载欠账告警并链接 `/devices`。
