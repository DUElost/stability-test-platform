# B20 W3-U3：结果与问题 3 页签收敛、只读问题台账与按根任务树 Jira 导出

Status: implemented
Class: feature
Refs: #4447

## Decision

按批次 B20（载体 #4447）与领域/前端 IA 重构总纲 v1.2 §5.4 实施 `W3-U3`（高阶，需独立复核后由 Owner 转 ready）：

1. **后端新增零迁移只读问题台账端点 `GET /api/v1/results/issues`**：
   - 在 `backend/services/issue_fact_query.py` 实现 `list_issue_ledger()`，严格只读聚合 `issue_signature` 与 `issue_occurrence`（零写副作用、绝不回填历史发生行，遵守 ADR-0056 D1 / ADR-0062 I1）；
   - 按签名维度汇总（1 行 = 1 签名），实时计算 `occurrence_count` 与 `device_count`，风险等级取作用域内最高级别（`S > A > B > UNKNOWN`，`NULL` 落 `UNKNOWN`），风险分桶计数 `risk_counts` 对未筛风险的同作用域签名构成精确划分；支持 `project_key`（未知项目 404）、`specialty_key`、`build_version`、`platform`、`risk_level`（非法值 400）、`root_plan_run_id`（调用 `topological_plan_run_ids` 展开全树）、`q` 筛选，且单请求恒为 O(1) 次 SQL（并兼容已清理 `plan_run` 的首见 ID 兜底）；
   - 在 `backend/api/routes/results.py` 注册 `GET /api/v1/results/issues`，同步前端 `types.ts` / `index.ts` / `analytics.ts` 并登记 `tests/test_api_response_shape_contract.py` 双向对拍（`IssueLedgerItemOut` / `IssueLedgerPageOut`）。
2. **后端 `jira_handoff` 增补可选 `root_plan_run_id` 整树解析（不放松任何安全门禁）**：
   - `backend/api/schemas/jira_handoff.py` `HandoffPreflightIn`（`HandoffBundleCreateIn` 继承）新增可选 `root_plan_run_id` 并通过 `@model_validator` 强制与 `plan_run_ids` 严格互斥（同时提供或同时缺省均 422），保留 `extra="forbid"`；
   - `backend/api/routes/jira_handoff.py` 先强制校验 `validate_platform`（仅字面 `'mtk'`，非 `'mtk'` 400 硬拦截），再经 `topological_plan_run_ids` 展开全树并守住 20 节点上限（超限 400 `handoff_too_many_runs`、未知根任务 404 `handoff_root_plan_run_not_found`），原有覆盖率硬门禁与 A 段零 15.4 写入不变。
3. **`/issue-tracker` 收敛为 3 主页签（`overview | issues | handoff`）与向后兼容**：
   - 顶栏标题同源 `ENTITY_LABELS.issueTracker`（「结果与问题」）；
   - **`overview`（结果概览，默认）**：继续复用 `<ResultsPage embedded />`（零修改 `ResultsPage.tsx`，避免与 W3-U1 `#4448` 冲突，合入后自动承接 `ResultsTrendsSection` 8 图表），顶部提供直达「问题台账」与「按根任务导出 Jira」入口；
   - **`issues`（问题台账）**：新增 `IssueLedgerTab.tsx` 消费 `GET /api/v1/results/issues`，提供 `FilterWorkbench`（风险分桶快筛 + 搜索 × 项目 × 专项 × 平台）、只读签名详情 `Sheet`（支持直跳首见根任务或一键带入 `handoff&rootRun=`），并内置「任务自动草稿」子视图兼容旧 `?tab=drafts`（完整保留 `#1532` 单请求懒加载与 `plan_run_id` 跳转）；
   - **`handoff`（结果导出 Jira）**：升级 `HandoffWorkbench.tsx` 支持按根专项任务选择并自动调用 `GET /api/v1/plan-runs/{id}/tree/plan-run-ids` 展开拓扑树（未改子集发 `root_plan_run_id`，微调子集自动清空旧预检并回退 `plan_run_ids`）；显式提供「MTK / 展锐 UNISOC」平台切换，选择 UNISOC 时展示 `#4299` 与 `unisoc-stability-result-collect` 指引且不触发 MTK 预检/写盘；底部折叠收纳旧版 `JiraSubmitPanel` 与 `JiraRunHistory`（向后兼容 `?tab=form|history` 与 `?planRunId=`）。

## Alternatives

- **按发生行（`WHERE risk_level = ...`）直接过滤风险并计数**：若同一签名下同时存在 `S` 与 `A` 发生，会造成签名在 `S` / `A` 两个快筛桶重复计数且总和不等于全量签名数；采用签名级最高风险 `HAVING max_risk_rank = target` 保证分桶构成精确划分、无重复行。
- **在 `W3-U3` 同步删除 `ResultsPage.tsx` 独立页壳代码**：`ResultsPage.tsx` 由 W3-U1 `#4448` 挂载 `ResultsTrendsSection` 且受 `routeTitleWiring.test.tsx` 与 `require-page-container` 静态守卫约束，同时 `/results` 已在 W2-U1 重定向至 `/issue-tracker?tab=overview`；保持 `ResultsPage.tsx` 零改动可完全避免与 `#4448` 的合并冲突。

## Verification

- 后端与契约测试：`scripts/run_pytest.py backend/tests/api/test_results.py backend/tests/api/test_jira_handoff_api.py tests/test_api_response_shape_contract.py` **36 passed**（含隔离 PostgreSQL 根树展开、风险分桶精确划分、历史事实行不可变性与 `root_plan_run_id` / `platform` / 20 节点上限负向校验）。
- 前端质量与单测：`npm --prefix frontend run type-check`、`eslint --max-warnings 0`、`knip --include files --dependencies`（0 问题）、定向 Vitest **2 files / 15 passed**、全量 Vitest **170 files / 1598 passed**；Python 前端静态守卫 `tests/test_frontend*.py` **31 passed**。
- 仓级门禁：`scripts/run_gates.py check:quick` **17/17 gates PASS**（`layering` 5 kept / 0 broken）。
- 隔离实机预览（`stp-ui-review`）：Playwright 双视口（`1440×900` & `1280×800`）双主题定向探针 **22/22 PASS**（3 主页签非塌缩、`问题台账` + `任务自动草稿`、`结果导出` 根树选择与 UNISOC 指引、旧版手工工具折叠、`/results` 重定向、`docOverflow === 0`、0 `pageerror` / 0 `console.error` / 0 5xx），`ux_invariant_crawler.mjs` **14 routes / 0 errors**；人工审阅全部 8 张截图并修复 UNISOC 指引中字面反引号与平台切换胶囊边框；预览容器已通过 `ui_review_env.py down` 清理。
- 远端 required CI：待 PR 推送后观察 6 项 required checks。

## Revisit

- 本单属高阶单元（含 `#4299` 导出边界与只读事实台账），PR 保持 Draft 待独立复核通过后由 Owner 转 ready。
- 待 `#4299` 展锐（UNISOC）15.4 写盘引擎合入后端后，替换 `HandoffWorkbench` 中 UNISOC 指引面板为真实预检与受控导出流。
