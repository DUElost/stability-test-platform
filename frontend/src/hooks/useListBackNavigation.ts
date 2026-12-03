import { useLocation } from 'react-router-dom';

export interface ListBackState {
  from: string;
}

/**
 * 构建列表页跳往详情页时的路由 state，用于保留当前筛选/分页查询参数。
 */
export function buildFromState(location: { pathname: string; search: string }): ListBackState {
  return { from: `${location.pathname}${location.search}` };
}

/**
 * 解析详情页返回列表页的目标路径：
 * 仅当 `location.state.from` 为站内路径且匹配 `fallback` 列表路由时还原其查询参数，
 * 否则安全回退到 `fallback`。
 */
export function resolveBackTarget(state: unknown, fallback: string): string {
  const from = (state as { from?: unknown } | null)?.from;
  if (typeof from !== 'string') return fallback;
  if (!from.startsWith('/') || from.startsWith('//')) return fallback;
  if (from === fallback || from.startsWith(`${fallback}?`) || from.startsWith(`${fallback}#`)) {
    return from;
  }
  return fallback;
}

/**
 * 列表页使用：返回可直接传给 `navigate(..., { state })` 的来源位置对象。
 */
export function useListNavigationState(): ListBackState {
  const location = useLocation();
  return buildFromState(location);
}

/**
 * 详情页使用：根据当前 `location.state` 解析返回列表页的目标 URL（保留筛选 query）。
 */
export function useBackTarget(fallback: string): string {
  const location = useLocation();
  return resolveBackTarget(location.state, fallback);
}
