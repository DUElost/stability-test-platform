/**
 * 路由级标题表（#2363）。
 *
 * 失效形态：标题靠「每个页面自己调 `useDocumentTitle('xxx')`」——漏调的那页，
 * 浏览器标签就停留在默认「稳定性测试平台」（`/hosts`、`/issue-tracker`、
 * `/execution/plan-execute` 实测如此），且新增页面还会再漏。这里把**默认标题**
 * 收敛成一份路由表，由 `<RouteTitle/>` 每次路由变化登记一次：
 *
 * - 侧栏里有的路由，名字**直接取自 `Sidebar` 的同一份 `navGroups`**——标签与
 *   用户在导航里看到的词必须同源，否则改一处就漂移；
 * - 其余路由（详情、账户、管理员菜单项、登录/注册）在本表登记一份；
 * - 未命中的路径返回 `null` → 不登记，留给页面自己的 claim（如 404 页）。
 */
import { ENTITY_LABELS, ROUTE_DETAIL_TITLES } from '@/constants/entityLabels';
import { navGroups } from '@/layouts/navItems';

/** 非导航路由：这些地方不在侧栏/管理员菜单的名字来源里，只能在此登记一份。 */
const EXTRA_TITLES: ReadonlyArray<readonly [string, string]> = [
  // #2660：报告页的权威形状是 `jobs/:jobId/report`（#2420：端点与 RecentRun.run_id
  // 一直是 JobInstance.id 口径）；`runs/:runId/report` 如今只剩重定向，保留登记
  // 只为旧书签在跳转过程中的标签页标题不至于是上一个页面。
  ['/jobs/:jobId/report', ROUTE_DETAIL_TITLES.jobReport],
  ['/runs/:runId/report', ROUTE_DETAIL_TITLES.jobReport],
  ['/execution/plan-runs/:runId/logs', ROUTE_DETAIL_TITLES.planRunLogs],
  ['/execution/plan-runs/:runId', ROUTE_DETAIL_TITLES.planRunDetail],
  ['/orchestration/plans/:id', ROUTE_DETAIL_TITLES.planEdit],
  ['/test-suites/:suiteId', ROUTE_DETAIL_TITLES.testSuiteDetail],
  ['/projects/:projectKey', ROUTE_DETAIL_TITLES.projectDetail],
  // B19 / W2-U1：旧路由已改为无损重定向，保留过渡标题避免跳转瞬间残留上一页标题。
  ['/results', ENTITY_LABELS.resultsOverview],
  ['/test-suites', ENTITY_LABELS.testSuite],
  ['/assistant/approvals', ROUTE_DETAIL_TITLES.assistantApprovals],
  ['/assistant', ENTITY_LABELS.aiAssistant],
  ['/settings/ai-assistant', ROUTE_DETAIL_TITLES.assistantSettings],
  ['/account/password', ROUTE_DETAIL_TITLES.changePassword],
  ['/users', ROUTE_DETAIL_TITLES.users],
  ['/notifications', ROUTE_DETAIL_TITLES.notifications],
  ['/audit', ROUTE_DETAIL_TITLES.audit],
  ['/settings', ROUTE_DETAIL_TITLES.settings],
  ['/login', ROUTE_DETAIL_TITLES.login],
  ['/register', ROUTE_DETAIL_TITLES.register],
];

function segmentCount(pattern: string): number {
  return pattern.split('/').filter(Boolean).length;
}

/** `:param` 段匹配任意一段；段数必须相等（不做前缀吞并）。 */
function patternMatches(pattern: string, pathname: string): boolean {
  const want = pattern.split('/').filter(Boolean);
  const have = pathname.split('/').filter(Boolean);
  if (want.length !== have.length) return false;
  return want.every((seg, index) => seg.startsWith(':') || seg === have[index]);
}

const TITLE_TABLE: ReadonlyArray<readonly [string, string]> = [
  ...navGroups.flatMap((group) =>
    group.items.map((item) => [item.path, item.label] as [string, string]),
  ),
  ...EXTRA_TITLES,
].sort((a, b) => segmentCount(b[0]) - segmentCount(a[0]));
// 排序稳定（ES2020 起语言保证）→ 同深度时导航条目在前即先命中，
// 因此 `/hosts` 永远取侧栏名字，不会被 EXTRA 里的同路径条目抢走。

/** 当前路径的标题；`null` = 本表未覆盖（页面可自行 claim，或维持上一标题）。 */
export function resolveRouteTitle(pathname: string): string | null {
  for (const [pattern, title] of TITLE_TABLE) {
    if (patternMatches(pattern, pathname)) return title;
  }
  return null;
}
