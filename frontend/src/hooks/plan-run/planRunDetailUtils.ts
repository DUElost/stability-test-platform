import type {
  DeviceMatrixItem,
  PlanDispatchState,
  PlanRun,
  PlanRunStatus,
  PlanRunTree,
  WatcherTimeScope,
} from '@/utils/api/types';
import { dedupKeys, planRunKeys } from '@/utils/api/queryKeys';
import { isPlanRunTerminal } from '@/components/plan-run/planRunStatus';

export const GATE_ACTIVE_REFETCH_MS = 3_000;
export const FAST_REFETCH_MS = 10_000;
export const SLOW_REFETCH_MS = 30_000;

/** Socket JOB_STATUS / PRECHECK / WATCHER 合流窗口（#2369，对齐 Watcher）。 */
export const PLAN_RUN_SOCKET_COALESCE_MS = 2_000;

/** JOB_STATUS 密集推送时合流失效的查询键（devices + timeline + logs）。 */
export function planRunJobStatusInvalidateKeys(id: number) {
  return [
    planRunKeys.devicesByRun(id),
    planRunKeys.timeline(id),
    planRunKeys.logsByRun(id),
  ] as const;
}

/** PRECHECK_UPDATE 合流失效键（含 detail，再加 JOB_STATUS 三联）。 */
export function planRunPrecheckInvalidateKeys(id: number) {
  return [
    planRunKeys.detail(id),
    ...planRunJobStatusInvalidateKeys(id),
  ] as const;
}

/** Patrol/init stale thresholds removed (#520) — recycler owns stuck policy via API fields. */

const WATCHER_TIME_SCOPE_MAP: Record<string, WatcherTimeScope> = {
  all: 'all',
  '15m': '15m',
  '1h': '1h',
  '6h': '6h',
  '24h': '24h',
  '15': '15m',
  '60': '1h',
  '360': '6h',
  '1440': '24h',
};

export function normalizeWatcherTimeScope(value: string | null): WatcherTimeScope {
  if (!value) return 'all';
  return WATCHER_TIME_SCOPE_MAP[value] ?? 'all';
}

/** Backfill V2 runs that reached RUNNING before dispatch_state was completed. */
export function normalizeDispatchStateForRun(
  run: PlanRun | undefined,
  dispatchState: PlanDispatchState | null | undefined,
): PlanDispatchState | null {
  if (!run || !dispatchState) return dispatchState ?? null;
  if (
    run.status === 'RUNNING' &&
    !run.run_context?.precheck &&
    dispatchState.status === 'queued'
  ) {
    return { ...dispatchState, status: 'completed' };
  }
  return dispatchState;
}

export function shouldShowDispatchGate(run: PlanRun | undefined): boolean {
  if (!run) return false;

  if (run.status === 'QUEUED' || run.status === 'PRECHECK') {
    return true;
  }

  const summary = run.result_summary;
  const admissionFailed =
    run.status === 'FAILED' &&
    (summary?.dispatch_failed === true || summary?.precheck_failed === true);
  const dispatchState = normalizeDispatchStateForRun(run, run.run_context?.dispatch_state);
  const dispatchFailed =
    dispatchState?.status === 'failed' || admissionFailed;

  if (dispatchFailed) return true;
  if (run.run_context?.precheck) return true;

  // V2 admission path: no precheck blob; dispatch_state is the gate contract.
  if (run.status === 'RUNNING' && dispatchState) return true;

  return false;
}

export function isDispatchGateActive(run: PlanRun | undefined): boolean {
  if (!run) return false;

  if (run.status === 'QUEUED' || run.status === 'PRECHECK') {
    return true;
  }

  if (run.status !== 'RUNNING') {
    const summary = run.result_summary;
    return (
      run.status === 'FAILED' &&
      (summary?.dispatch_failed === true || summary?.precheck_failed === true)
    );
  }

  const precheck = run.run_context?.precheck;
  const dispatch = run.run_context?.dispatch_state;

  if (!precheck) {
    return dispatch?.status === 'queued' || dispatch?.status === 'running';
  }

  if (precheck.phase !== 'ready' && precheck.phase !== 'failed') {
    return true;
  }

  if (precheck.phase === 'ready') {
    const dispatchStatus = dispatch?.status;
    return dispatchStatus !== 'completed' && dispatchStatus !== 'failed';
  }

  return false;
}

export function isJobStuck(d: DeviceMatrixItem, now = Date.now()): boolean {
  if (d.job_status !== 'RUNNING') return false;
  if (typeof d.is_stuck === 'boolean') return d.is_stuck;
  if (d.heartbeat_deadline_at) {
    const deadline = new Date(d.heartbeat_deadline_at).getTime();
    if (!Number.isNaN(deadline)) return now >= deadline;
  }
  return false;
}

export function planRunRefetchInterval(
  run: PlanRun | undefined,
  isTerminal: boolean,
): number | false {
  if (isTerminal) return false;
  return isDispatchGateActive(run) ? GATE_ACTIVE_REFETCH_MS : FAST_REFETCH_MS;
}

/**
 * ADR-0070 / B19 W2-U5：根任务树轮询策略。
 * - 若当前 Run 处于非终态（含 FAILED 经 retry-dispatch 重新入队 QUEUED），无论旧树缓存状态如何必须维持轮询；
 * - 若当前 Run 已终态，则仅当整树全部节点均终态时自动停止轮询（false），同树仍有活跃子节点时降频慢轮询。
 */
export function planRunTreeRefetchInterval(
  tree: PlanRunTree | undefined,
  run: PlanRun | undefined,
  isRunTerminal: boolean,
): number | false {
  if (!isRunTerminal) {
    return planRunRefetchInterval(run, false);
  }
  const nodes = tree?.nodes;
  if (nodes && nodes.length > 0) {
    const allTreeTerminal = nodes.every((node) =>
      isPlanRunTerminal(node.status as PlanRunStatus),
    );
    if (allTreeTerminal) return false;
    return SLOW_REFETCH_MS;
  }
  return false;
}

/**
 * #1193：手动刷新（refreshAll）覆盖的查询键全集。
 * 必须含后处理产物查询——去重状态（scan/merge/extract）与逐条用例结果在终态后
 * 仍会异步到达，被「刷新」遗漏时用户看不到新产物。纯函数便于回归断言键表。
 */
export function planRunRefreshKeys(id: number) {
  return [
    planRunKeys.detail(id),
    planRunKeys.timeline(id),
    planRunKeys.devicesByRun(id),
    planRunKeys.watcherByRun(id),
    // #2288：前缀键。原先用精确键 `logEvents(id)`（默认参数对象），选中平台 chip 或
    // 点过「加载更多」后那条缓存不再被部分匹配命中 → 头部「刷新」漏掉 DLE 卡片。
    planRunKeys.logEventsByRun(id),
    planRunKeys.chain(id),
    planRunKeys.tree(id),
    planRunKeys.logsByRun(id),
    dedupKeys.status(id),
    planRunKeys.testCaseResults(id),
  ];
}

export { isPlanRunTerminal };
