# B19 W2-U5：专项任务列表默认根任务树折叠与详情页左侧唯一树导航

Status: implemented
Class: feature
Batch: B19（载体 [#4432](https://github.com/DUElost/stability-test-platform/issues/4432)，Wave 2 / W2-U5）
References: `docs/design/2026-12-07-domain-and-frontend-ia-redesign.md` v1.2 §3.1 / §5.3、ADR-0070、ADR-0065、ADR-0068、UI 治理契约 v1.1

## Decision

1. **专项任务列表默认按根任务树可折叠展示，并保留平铺切换（`PlanRunListPage.tsx` + `planRunListTree.ts`）**：
   - 将页头标题收敛至全站单一真源 `ENTITY_LABELS.planRun`（「专项任务」），在 `FilterWorkbench` 顶部右侧提供 `根任务树`（默认）/ `平铺列表` 切换控件，状态同步至 URL 参数 `?view=flat`（默认根树省略该参数），保持既有 `?project=`、`?status=`、`?q=`、`?range=`、`?runType=`、`?page=`、`?pageSize=` 兼容。
   - 纯函数 `buildPlanRunListTreeRows` 按 `root_plan_run_id ?? id` 将当前页记录归组，保持各组按首次出现位置排序（最新活动靠前），根节点默认折叠其子任务并展示「含 N 个子任务」徽标与展开按钮（含「全部展开 / 全部收起」快捷按钮）；当筛选或翻页导致子任务的根节点不在当前页时，以 `orphan_child` 行原样呈现并标注 `根树 #<rootId>`，不得静默隐藏记录。
2. **详情页移除 `PlanChainSidebar` + `PlanRunTreePanel` 旧双树并存，落地左侧唯一树导航切换「整场汇总 / 单次子节点 Minimap」（`PlanRunDetailPage.tsx` + `PlanRunTreeSidebar.tsx` + `PlanRunTreeSummaryView.tsx` + `PlanRunTreeDialogs.tsx`）**：
   - 删除原左侧线性链组件 `PlanChainSidebar.tsx` 与原主区树卡片 `PlanRunTreePanel.tsx`，避免同一详情页在左右两处同时渲染两套树控件。
   - 左侧 `<aside>` 在固定 `PlanRunHero`（保留 ADR-0065 `finishing` 摘要、中止、导出、快照与复跑）之下放置唯一 `PlanRunTreeSidebar`（消费 `GET /api/v1/plan-runs/{id}/tree`）：
     - 顶层提供「整场汇总」入口（同步至 URL `?focus=summary`）与各树节点入口（默认单次节点 Minimap，保留 `?drawer=`、`?section=`、筛选与 ADR-0065/ADR-0068 状态投影）；
     - 保留派生子计划、事后归并挂载、合规叶子节点解绑与根级汇总报错；仅将尚未触发的下游顺序链占位节点（`plan_run_id == null`）与 `chain_dispatch_failed` 提示收纳在同一树尾，不重复渲染已触发节点。
   - 主区在 `?focus=summary` 态渲染 `PlanRunTreeSummaryView`，直接复用 `plan_run_tree.py` 返回的 `planned_device_count` / `passed_device_count` / `failed_device_count` / `recoverable_online_count`、`nodes`、`latest_devices` 与 `device_log_summary`，并支持一键跳转 `/issue-tracker?tab=handoff&planRunIds=...`（按根树拓扑序预填）及点击设备行直达对应子 Run 的 `?drawer=<jobId>`。
3. **终态自动停轮询（`queryKeys.ts` + `planRunDetailUtils.ts` + `usePlanRunDetailData.ts`）**：
   - 将根树查询键收敛为 `planRunKeys.tree(id)` 并纳入 `planRunRefreshKeys(id)`；
   - 新增 `planRunTreeRefetchInterval`，整树全部节点终态时自动停止轮询（`false`），当前节点已终态但同树仍有活跃子节点时降频至 `SLOW_REFETCH_MS` 并在整树收敛后自动停止；单节点查询与 `useSocketIO` 维持终态停轮询与断连。

## Alternatives

- **方案 A（未采纳）**：保留右侧主区 `PlanRunTreePanel`，仅把左侧 `PlanChainSidebar` 折叠收起。未能消除双树并存与主区 Minimap 下方空间挤占，也缺少整场汇总视图，违背总纲 §5.3 W2-U5 约束。
- **方案 B（未采纳）**：新增后端列表分组端点或在列表页对每条记录逐一发 `GET /plan-runs/{id}/tree`。违反载体 `#4432` §4「不新建后端 API」与性能约束（避免 N+1 请求）；现有 `GET /api/v1/plan-runs` 已稳定返回 `parent_plan_run_id` / `root_plan_run_id` / `chain_index`，前端归组叠加 `orphan_child` 兜底即可零增量满足需求。

## Verification

- **类型、静态规范与死代码**：`npm run type-check`、`npx eslint src --max-warnings 0`、`npx knip --include files --dependencies` 全通过（0 错误、0 警告、0 孤立文件）。
- **前端单元测试**：全量 `npx vitest run --maxWorkers=4` **169 files / 1561 passed**；定向回归 5 套（`planRunListTree.test.ts`、`PlanRunListPage.test.tsx`、`PlanRunDetailPage.test.tsx`、`planRunDetailUtils.test.ts`、`usePlanRunDetailData.test.ts`）共 **69 passed**，覆盖列表默认根树折叠/展开/孤儿子行兜底/平铺切换、旧双树移除、左侧唯一树切换「整场汇总 / 单次子节点 Minimap」、提单导出深链、以及整树终态自动停轮询。
- **后端 UI 静态守卫与仓库门禁**：`.venv/bin/python scripts/run_pytest.py tests/test_frontend_filter_workbench_guard.py tests/test_frontend_product_layout.py tests/test_frontend_bulk_selection_guard_2614.py tests/test_frontend_device_table_virtual_guard_83.py tests/test_frontend_sticky_header_opacity.py` **28 passed**；`check-internal-ip-leak.py --check`、`check_invariant_diff.py --base origin/main`、`check_governance_surface.py --check --base origin/main`（S1–S15、S5x）与 `scripts/run_gates.py check:quick` **16/16 PASS**。
- **隔离实机预览自检（`stp-ui-review`，UI 契约 §6.2）**：在独立预览栈经真实 `POST /api/v1/plan-runs/1/children` 派生 `catchup` 子任务 `#2` 后，Playwright 实测 **22/22 passed**（`1280×800` 与 `1440×900`、亮/暗双主题 `docOverflow === 0`，列表筛选栏主控件等高 `[36,36,36,36]`，详情页单树存在且旧 `PlanRunTreePanel` 为 0，整场汇总与子节点 Minimap 往返切换及提单深链无误，登录后 `pageErrors`/`consoleErrors`/`http5xx` 全为 0）；人工 `read_file` 审图 6 张并修复摘要表徽标与列表表头折行后复测通过；`ux_invariant_crawler.mjs` 14 路由 **0 errors**；验收完毕已执行 `ui_review_env.py down` 清理容器。
- **远端 required CI**：推分支开 Draft PR 后以 GitHub Actions 实际完成态为准（当前 pending）。
- **第 1 轮独立复核返修验证（PR #4442 R1 B1）**：
  - `planRunDetailUtils.ts::planRunTreeRefetchInterval` 优先判断 `!isRunTerminal`（当前 Run 为非终态时无论旧树缓存状态如何必须恢复/维持轮询），仅当前 Run 终态时再按全树节点终态停轮询；`usePlanRunDetailData.ts` 在 `retryDispatchMut.onSuccess` 与 `abortMut.onSuccess` 同步失效 `planRunKeys.tree(id)` 与 `planRunKeys.chain(id)`，确保 `FAILED → QUEUED` 重试派发后侧栏与整场汇总立即刷新并恢复周期轮询；
  - 复跑 `type-check` / `eslint --max-warnings 0` / `knip` 全绿；定向 5 套 Vitest（含新增 `planRunTreeRefetchInterval` 与 `retryDispatchMut` 交错回归）**71/71 passed**；Python UI 静态守卫 **28 passed**；`check-internal-ip-leak.py`、`check_invariant_diff.py`、`check_governance_surface.py` 与 `check:quick` **16/16 PASS**。

## Revisit

- Wave 3-U3（`IssueTrackerPage` 升级为「结果与问题」3 页签并接入 `#4299` 按 `root_plan_run_id` 自动展开）合入后，可将 `PlanRunTreeSummaryView` 的「按根树提单导出」按钮从 `planRunIds=...` 升级为直接携带 `rootRun=<root_plan_run_id>`，复用同一套后端根树解析口径。
- 若后续后端 `build_plan_run_list_page` 的 `_plan_run_out` 透出真实 `chain_role`，`formatListChainRoleLabel` 将自动展示细粒度角色标签（`补跑` / `兜底` / `事后归并`），无需改动列表组件。
