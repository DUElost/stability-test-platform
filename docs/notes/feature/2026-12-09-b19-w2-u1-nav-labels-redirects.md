# B19 W2-U1：前端 UI 治理契约 v1.1、全站 4 组 12 页中性导航、术语单一真源与旧路由无损重定向

Status: implemented
Class: feature

## Decision

承接批次载体 [#4432](https://github.com/DUElost/stability-test-platform/issues/4432)（ADR-0058 Track B · Wave 2 首个实施单元 `W2-U1`，对齐总纲 `docs/design/2026-12-07-domain-and-frontend-ia-redesign.md` §3 / §5.3），落地全站中性化导航骨架、文案单一真源与旧路由无损过渡方案，为后续 `W2-U2`–`W2-U5` 及 Wave 3 铺路：

1. **升级 `docs/design/2026-11-23-frontend-ui-governance-contract.md` 至 v1.1**（按 ADR-0059 写作约定仅修订触及句子）：
   - §3.1 第 5 条同步 4 组 12 页侧栏业务分组全部默认展开（不再保留默认折叠的「更多功能」分组）；
   - §4.1 第 3 条增补跨页通用查询键 `specialty`、`rootRun`、`devices`；维持页面级项目筛选与 URL Query 持久化，不在顶栏引入全局项目切换器；
   - §5.2 解除 `Dashboard`、`ResultsPage`、`IssueTrackerPage` 与 `SchedulesPage` 的 L3 冻结，保留其余 5 页最小止血边界。

2. **建立全站界面实体与导航文案单一真源（`frontend/src/constants/entityLabels.ts`）**：
   - 统一导出 `NAV_GROUP_LABELS`、`ENTITY_LABELS` 与 `ROUTE_DETAIL_TITLES`，对齐 `docs/design/05-data-model.md` 与总纲 §3.1；
   - `frontend/src/layouts/navItems.ts` 收敛为 4 组 12 页中性导航（置顶 `AI 助手` 维持在 `Sidebar.tsx`）：
     - **概览与项目**：`运行概览`（`/`）、`项目管理`（`/projects`）
     - **测试与执行**：`测试方案`（`/orchestration/plans`）、`发起测试`（`/execution/plan-execute`）、`专项任务`（`/execution/plan-runs`）、`定时调度`（`/schedules`）
     - **分析报告**：`结果与问题`（`/issue-tracker`）
     - **资源管理**：`物理设备`（`/devices`）、`主机集群`（`/hosts`）、`脚本库`（`/script-management`）、`网络供给`（`/network-supply`，`adminOnly`）、`文件服务器`（`/storage`，`adminOnly`）
   - `frontend/src/router/routeTitles.ts` 直接消费 `navGroups` 与 `ROUTE_DETAIL_TITLES`，确保侧栏标签与浏览器标签页标题同源，并为重定向旧路径保留过渡标题。

3. **旧路由无损重定向与过渡期零回退内嵌挂载**：
   - 新增 `frontend/src/router/legacyRedirects.tsx` 并在 `frontend/src/router/index.tsx` 接入：
     - `/results` → `/issue-tracker?tab=overview`（保留 `?project=` 等全部原有查询串与 hash）
     - `/test-suites` → `/orchestration/plans?specialty=mtbf&tab=suites`（保留 `?project=`、`?q=` 等查询串与 hash）
     - `/test-suites/:suiteId` 保持直连可访问，`TestSuiteDetailPage` 默认返回路径与面包屑回落至 `/orchestration/plans?specialty=mtbf&tab=suites`；`RunReportPage` 无 `?planRun=` 时的回落面包屑更新为 `/issue-tracker?tab=overview`。
   - 为避免在 Wave 3-U3 / W2-U3 合入前令既有「测试结果概览」与「MTBF 用例套件」功能失达或触发 `knip` 孤儿文件告警，为 `ResultsPage` 与 `TestSuitesPage` 增加 `embedded?: boolean` 过渡支持，分别内嵌挂载于 `IssueTrackerPage`（`?tab=overview`「结果概览」页签，且 `ResultsPage` 同步 `?project=` URL 参数）与 `PlanListPage`（`?specialty=mtbf&tab=suites`「用例套件」页签）；未内嵌路径保持原有 `PageContainer` 结构，零新增静态守卫豁免。

## Alternatives

- **方案 B（仅删侧栏项、暂不重定向 `/results` 与 `/test-suites`）**：会导致总纲 §3.2 旧书签/深链与新 IA 目标页（`/issue-tracker?tab=overview`、`/orchestration/plans?specialty=mtbf&tab=suites`）割裂，且后续 `W2-U3`/`W3-U3` 仍需补重定向。未采纳。
- **方案 C（直接重定向但先卸载 `ResultsPage` / `TestSuitesPage`）**：会在 `W2-U3` 与 `W3-U3` 合入前造成线上用户失去测试结果概览与用例套件列表入口，且直接触发 `knip --include files` 门禁失败。未采纳。

## Verification

- **前端类型、Lint、死代码与单元测试（隔离 worktree）**：
  - `npm --prefix frontend run type-check`（`tsc --noEmit && tsc --noEmit -p tsconfig.node.json`）：通过；
  - `npx --prefix frontend eslint frontend/src --max-warnings 0`：0 errors / 0 warnings；
  - `npm --prefix frontend run test -- --run`：168 个测试文件、1537 项用例全绿（含 `Sidebar.test.tsx`、`routeTitles.test.ts`、`useDocumentTitle.test.tsx`、`IssueTrackerPage.test.tsx`、`PlanListPage.test.tsx` 与新增 `legacyRedirects.test.tsx` 5 项）；
  - `knip --include files --dependencies`：无未引用文件或依赖。
- **静态契约守卫与全量本地门禁**：
  - `.venv/bin/python scripts/run_pytest.py tests/test_frontend_filter_workbench_guard.py tests/test_frontend_product_layout.py tests/test_frontend_bulk_selection_guard_2614.py tests/test_frontend_device_table_virtual_guard_83.py tests/test_frontend_sticky_header_opacity.py`：28 passed；
  - `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`、`check_invariant_diff.py --base origin/main`、`check_governance_surface.py --check --base origin/main`：全绿（S1–S15 / S5x）；
  - `.venv/bin/python scripts/run_gates.py check:quick`：16/16 gates PASS。
- **隔离预览栈 `stp-ui-review` 实机 Playwright 验收（UI 治理契约 §6.2）**：
  - 启动 `.venv/bin/python tools/dev/ui_review_env.py up --sha cafd5d9a55c1d3fb59add95975b8021007795c33`；
  - 定向 W2-U1 Playwright 探针 26/26 项通过（`failures: []`、`pageErrors: []`、`http5xx: []`）：
    - admin 侧栏 4 组 12 页全部默认展开，非 admin 隐藏 `/network-supply` 与 `/storage`（10 项）；
    - `/results?project=P525` 无损重定向至 `/issue-tracker?project=P525&tab=overview` 并挂载 `results-overview-panel`、`document.title === '结果与问题 | STP'`；
    - `/test-suites?q=demo` 无损重定向至 `/orchestration/plans?q=demo&specialty=mtbf&tab=suites` 并挂载 `embedded-test-suites`、`document.title === '测试方案 | STP'`，切回「测试方案」页签清除 `tab`；
    - `1440×900` 与 `1280×800` × 亮/暗双主题覆盖 `/`、`/issue-tracker?tab=overview`、`/orchestration/plans?specialty=mtbf&tab=suites`、`/devices`、`/hosts` 全部 `docOverflow === 0`；`/devices` 同排 6 枚筛选控件等高（`36px`，`delta = 0px`）；
    - 通过 `read_file` 人工审阅 6 张亮/暗双主题截图，布局、对比度与页签状态正常；
  - 仓库内置 `node tools/dev/ux_invariant_crawler.mjs --out-dir /tmp/ux-probe-w2-u1 --slow-ms 300`：`routesChecked: 14`、`errors: 0`；
  - 验收完成后已执行 `.venv/bin/python tools/dev/ui_review_env.py down` 清理全部预览容器。

## Revisit

- `W2-U3` 落地 `PlanListPage` 8 专项一级页签时，直接复用本次 `PlanListPage` 的 `?tab=suites` 内嵌挂载与 `TestSuitesPage embedded` 形态，无需再改路由重定向；
- `W3-U3` 落地 `IssueTrackerPage` 3 页签（「结果概览 / 问题台账 / 结果导出（Jira）」）按 `项目 × Build × 专项` 重写结果概览后，移除 `ResultsPage.tsx` 过渡内嵌文件并保留 `/results → /issue-tracker?tab=overview` 重定向。
