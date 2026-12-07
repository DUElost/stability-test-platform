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

const NAV_SEARCH_STORAGE_PREFIX = 'stp_nav_search:';

/**
 * 记录侧边栏列表路由最近一次的查询参数（不含敏感状态，仅 `sessionStorage` 会话级保留）。
 */
export function rememberRouteSearch(pathname: string, search: string): void {
  try {
    const key = `${NAV_SEARCH_STORAGE_PREFIX}${pathname}`;
    if (search && search.startsWith('?')) {
      window.sessionStorage.setItem(key, search);
    } else {
      window.sessionStorage.removeItem(key);
    }
  } catch {
    // 隐私模式或测试环境存储不可用时静默降级
  }
}

export function getRememberedRouteSearch(pathname: string): string {
  try {
    const saved = window.sessionStorage.getItem(`${NAV_SEARCH_STORAGE_PREFIX}${pathname}`);
    return saved && saved.startsWith('?') ? saved : '';
  } catch {
    return '';
  }
}

/**
 * 解析侧边栏导航目标：若当前正处于该列表路由则保留当前 search，
 * 否则还原该路由最近一次记录的筛选/分页 search。
 */
export function resolveNavLinkTarget(
  basePath: string,
  currentLocation: { pathname: string; search: string },
): string {
  if (currentLocation.pathname === basePath) {
    return `${basePath}${currentLocation.search}`;
  }
  return `${basePath}${getRememberedRouteSearch(basePath)}`;
}
