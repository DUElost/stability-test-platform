/**
 * Batch B19 / W2-U1（总纲 §3.2）：旧 `/results` 与 `/test-suites` 路由的无损重定向目标构造器。
 * 拆分独立 `.ts` 文件以保持 `legacyRedirects.tsx` 仅导出 React 组件（符合 react-refresh 约束）。
 */

export function buildLegacyResultsTarget(search: string, hash = ''): string {
  const params = new URLSearchParams(search);
  params.set('tab', 'overview');
  return `/issue-tracker?${params.toString()}${hash}`;
}

export function buildLegacyTestSuitesTarget(search: string, hash = ''): string {
  const params = new URLSearchParams(search);
  params.set('specialty', 'mtbf');
  params.set('tab', 'suites');
  return `/orchestration/plans?${params.toString()}${hash}`;
}
