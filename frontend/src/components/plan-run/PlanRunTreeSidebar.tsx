import { useMemo } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Clock,
  FileSearch,
  GitBranch,
  Layers,
  Link2,
  Loader2,
  Plus,
  Unlink,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { ALERT_BANNER, CHAIN_DOT, PANEL, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import type {
  ChainDispatchFailed,
  ChainNode,
  PlanChain,
  PlanRunTree,
} from '@/utils/api/types';
import SectionHeader from './SectionHeader';
import {
  CHAIN_ROLE_LABELS,
  CHAIN_ROLE_STYLES,
  formatTreeErrorText,
  getDetachEligibility,
  getTreeNodeStatusChip,
  orderTreeNodes,
} from './planRunTreeUtils';

export type PlanRunFocusMode = 'node' | 'summary';

interface Props {
  currentRunId: number;
  planName?: string | null;
  tree?: PlanRunTree;
  chain?: PlanChain;
  isLoading?: boolean;
  isError?: boolean;
  chainDispatchFailed?: ChainDispatchFailed | null;
  focusMode: PlanRunFocusMode;
  isDetaching?: boolean;
  actionError?: string | null;
  onSelectSummary: () => void;
  onSelectNode: (planRunId: number) => void;
  onNavigateLogs: (planRunId: number) => void;
  onOpenDerive: () => void;
  onOpenAttach: () => void;
  onDetachChild: (planRunId: number) => Promise<unknown>;
}

function TreeStatusDot({ status }: { status: string }) {
  const upper = status.toUpperCase();
  if (upper === 'RUNNING' || upper === 'PRECHECK') {
    return (
      <span
        className={cn(
          'flex h-4 w-4 shrink-0 items-center justify-center rounded-full border',
          CHAIN_DOT.running,
        )}
      >
        <Loader2 className="h-2.5 w-2.5 animate-spin text-warning" />
      </span>
    );
  }
  if (upper === 'SUCCESS') {
    return (
      <span
        className={cn(
          'flex h-4 w-4 shrink-0 items-center justify-center rounded-full border',
          CHAIN_DOT.done,
        )}
      >
        <CheckCircle2 className="h-2.5 w-2.5 text-success" />
      </span>
    );
  }
  if (upper === 'PARTIAL_SUCCESS') {
    return (
      <span
        className={cn(
          'flex h-4 w-4 shrink-0 items-center justify-center rounded-full border',
          CHAIN_DOT.running,
        )}
      >
        <AlertTriangle className="h-2.5 w-2.5 text-warning" />
      </span>
    );
  }
  if (upper === 'FAILED') {
    return (
      <span
        className={cn(
          'flex h-4 w-4 shrink-0 items-center justify-center rounded-full border',
          CHAIN_DOT.failed,
        )}
      >
        <AlertCircle className="h-2.5 w-2.5 text-destructive" />
      </span>
    );
  }
  return (
    <span
      className={cn(
        'flex h-4 w-4 shrink-0 items-center justify-center rounded-full border',
        CHAIN_DOT.pending,
      )}
    >
      <Clock className="h-2.5 w-2.5 text-muted-foreground" />
    </span>
  );
}

/**
 * 左侧唯一根任务树导航（Batch B19 / W2-U5）。
 *
 * 取代旧 `PlanChainSidebar` + `PlanRunTreePanel` 双树并存：
 * - 顶部提供「整场汇总」与逐节点「单次子节点 Minimap」切换；
 * - 主数据源为 `plan_run_tree.py`（`GET /plan-runs/{id}/tree`）；
 * - 仅将尚未触发的下游链占位节点（`plan_run_id == null`）与派发失败提示融入同一树尾。
 */
export default function PlanRunTreeSidebar({
  currentRunId,
  planName,
  tree,
  chain,
  isLoading,
  isError,
  chainDispatchFailed,
  focusMode,
  isDetaching = false,
  actionError,
  onSelectSummary,
  onSelectNode,
  onNavigateLogs,
  onOpenDerive,
  onOpenAttach,
  onDetachChild,
}: Props) {
  const orderedNodes = useMemo(
    () => orderTreeNodes(tree?.nodes ?? []),
    [tree?.nodes],
  );

  // 用 chain 中既有节点补全 plan_name（不重复渲染已触发节点）
  const planNameByRunId = useMemo(() => {
    const map = new Map<number, string>();
    for (const node of chain?.nodes ?? []) {
      if (node.plan_run_id && node.plan_name) {
        map.set(node.plan_run_id, node.plan_name);
      }
    }
    if (planName) {
      map.set(currentRunId, planName);
    }
    return map;
  }, [chain?.nodes, currentRunId, planName]);

  const pendingChainNodes = useMemo<ChainNode[]>(
    () => (chain?.nodes ?? []).filter((n) => !n.plan_run_id),
    [chain?.nodes],
  );

  const plannedCount = tree?.planned_device_count ?? 0;
  const passedCount = tree?.passed_device_count ?? 0;
  const rootErrorCount = tree?.root_errors?.length ?? 0;

  return (
    <nav
      aria-label="根任务树导航"
      data-testid="plan-run-tree-sidebar"
      className="space-y-2"
    >
      <div className="flex items-center justify-between gap-1.5">
        <SectionHeader title="根任务树" color="blue" />
        <div className="flex shrink-0 items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-testid="derive-child-btn"
            onClick={onOpenDerive}
            className="h-6 px-1.5 text-[11px]"
          >
            <Plus className="mr-0.5 h-3 w-3" />
            派生
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-testid="attach-child-btn"
            onClick={onOpenAttach}
            className="h-6 px-1.5 text-[11px]"
          >
            <Link2 className="mr-0.5 h-3 w-3" />
            挂载
          </Button>
        </div>
      </div>

      {tree && (
        <div className={cn('flex items-center justify-between text-[11px]', TEXT.subtitle)}>
          <span>根 #{tree.root_plan_run_id}</span>
          <span className="tabular-nums">{orderedNodes.length} 个节点</span>
        </div>
      )}

      {actionError && (
        <div
          data-testid="plan-run-tree-action-error"
          className={cn('flex items-start gap-1.5 rounded-lg px-2.5 py-2 text-[11px]', ALERT_BANNER.destructive)}
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span className="min-w-0 break-words">{actionError}</span>
        </div>
      )}

      {chainDispatchFailed && (
        <div
          data-testid="chain-dispatch-failed-banner"
          className={cn('flex items-start gap-1.5 rounded-lg px-2.5 py-2 text-xs', ALERT_BANNER.destructive)}
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <div className="min-w-0 space-y-0.5">
            <p className="font-semibold">下游 Plan 派发失败</p>
            {chainDispatchFailed.error && (
              <p className="break-words text-[11px] opacity-90">{chainDispatchFailed.error}</p>
            )}
          </div>
        </div>
      )}

      {tree && rootErrorCount > 0 && (
        <div
          data-testid="plan-run-tree-root-errors"
          className={cn('space-y-1 rounded-lg px-2.5 py-2 text-[11px]', ALERT_BANNER.destructive)}
        >
          <div className="flex items-center gap-1.5 font-semibold">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
            <span>根级汇总报错（{rootErrorCount} 条）</span>
          </div>
          <ul className="list-disc space-y-0.5 pl-4">
            {tree.root_errors.map((item, idx) => (
              <li key={`${item.plan_run_id}-${idx}`} className="break-words">
                PlanRun #{item.plan_run_id}: {formatTreeErrorText(item.error)}
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className={cn(PANEL.root, 'space-y-1.5 p-2')}>
        {/* 顶层入口：整场汇总 */}
        <button
          type="button"
          data-testid="plan-run-tree-summary-item"
          aria-current={focusMode === 'summary' ? 'page' : undefined}
          onClick={onSelectSummary}
          className={cn(
            'flex w-full items-center justify-between gap-2 rounded-md border px-2.5 py-2 text-left text-xs transition-colors',
            focusMode === 'summary'
              ? 'border-primary/50 bg-primary/10 font-semibold text-foreground'
              : 'border-transparent bg-muted/40 text-foreground hover:border-border hover:bg-muted/70',
          )}
        >
          <span className="flex min-w-0 items-center gap-1.5">
            <Layers className="h-3.5 w-3.5 shrink-0 text-primary" />
            <span className="truncate">整场汇总</span>
          </span>
          {tree && (
            <span
              className={cn(
                'shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium tabular-nums',
                rootErrorCount > 0 ? STATUS_CHIP.destructive : STATUS_CHIP.muted,
              )}
            >
              {plannedCount > 0 ? `${passedCount}/${plannedCount}` : `${orderedNodes.length} 节点`}
            </span>
          )}
        </button>

        {isLoading && (
          <div className="space-y-1.5 pt-1">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-5/6" />
          </div>
        )}

        {isError && (
          <div className="px-1 py-1 text-[11px] text-destructive">根任务树加载失败</div>
        )}

        {!isLoading && !isError && tree && orderedNodes.length === 0 && (
          <div className={cn('px-1 py-1 text-[11px]', TEXT.subtitle)}>暂无树节点</div>
        )}

        {!isLoading && !isError && orderedNodes.length > 0 && (
          <div className="space-y-1.5 pt-0.5">
            {orderedNodes.map(({ node, depth, hasDescendants }) => {
              const isCurrent = node.plan_run_id === currentRunId;
              const isSelectedNode = focusMode === 'node' && isCurrent;
              const { isRoot, canDetach, disabledReason } = getDetachEligibility(
                node,
                hasDescendants,
              );
              const resolvedPlanName = planNameByRunId.get(node.plan_run_id);

              return (
                <div
                  key={node.plan_run_id}
                  data-testid={`tree-node-${node.plan_run_id}`}
                  style={{ marginLeft: `${Math.min(depth, 3) * 10}px` }}
                  className={cn(
                    'rounded-md border p-2 text-xs transition-colors',
                    isSelectedNode
                      ? 'border-primary/50 bg-primary/5'
                      : isCurrent
                        ? 'border-border bg-muted/30'
                        : 'border-border/70 bg-background/60 hover:border-border hover:bg-muted/30',
                  )}
                >
                  <button
                    type="button"
                    data-testid={`tree-node-select-${node.plan_run_id}`}
                    aria-current={isSelectedNode ? 'page' : undefined}
                    onClick={() => onSelectNode(node.plan_run_id)}
                    className="w-full text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-sm"
                  >
                    <div className="flex items-center gap-1.5">
                      {depth > 0 && (
                        <GitBranch className="h-3 w-3 shrink-0 text-muted-foreground" />
                      )}
                      <TreeStatusDot status={node.status} />
                      <span
                        className={cn(
                          'font-mono text-[11px] font-semibold tabular-nums',
                          isSelectedNode ? 'text-primary' : TEXT.heading,
                        )}
                      >
                        #{node.plan_run_id}
                      </span>
                      {isCurrent && (
                        <span
                          className={cn(
                            'rounded-full px-1.5 py-0.2 text-[10px] font-semibold',
                            STATUS_CHIP.warning,
                          )}
                        >
                          当前
                        </span>
                      )}
                      <span
                        data-testid={`tree-node-role-${node.plan_run_id}`}
                        className={cn(
                          'rounded-full px-1.5 py-0.2 text-[10px] font-medium',
                          CHAIN_ROLE_STYLES[node.chain_role] ?? STATUS_CHIP.muted,
                        )}
                      >
                        {CHAIN_ROLE_LABELS[node.chain_role] ?? node.chain_role}
                      </span>
                    </div>

                    {resolvedPlanName && (
                      <div className={cn('mt-1 truncate text-[11px]', TEXT.body)} title={resolvedPlanName}>
                        {resolvedPlanName}
                      </div>
                    )}

                    <div className="mt-1 flex flex-wrap items-center gap-1">
                      <span
                        data-testid={`tree-node-status-${node.plan_run_id}`}
                        className={cn(
                          'rounded-full px-1.5 py-0.2 text-[10px] font-medium',
                          getTreeNodeStatusChip(node.status),
                        )}
                      >
                        {node.status}
                      </span>
                      <span className={cn('text-[10px]', TEXT.subtitle)}>
                        Scan: {node.scan_status ?? '未触发'}
                      </span>
                      <span className={cn('text-[10px]', TEXT.subtitle)}>
                        Merge: {node.merge_status ?? '未触发'}
                      </span>
                    </div>

                    {node.physical_root_plan_run_id !== node.root_plan_run_id && (
                      <div className={cn('mt-0.5 text-[10px]', TEXT.caption)}>
                        物理锚点 #{node.physical_root_plan_run_id}
                      </div>
                    )}
                  </button>

                  <div className="mt-1.5 flex items-center justify-end gap-1 border-t border-border/50 pt-1">
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      data-testid={`tree-node-logs-${node.plan_run_id}`}
                      onClick={() => onNavigateLogs(node.plan_run_id)}
                      className="h-6 px-1.5 text-[10px]"
                    >
                      <FileSearch className="mr-0.5 h-3 w-3" />
                      查看日志
                    </Button>
                    {!isRoot && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        data-testid={`detach-node-${node.plan_run_id}`}
                        disabled={!canDetach || isDetaching}
                        title={disabledReason}
                        onClick={() => void onDetachChild(node.plan_run_id)}
                        className="h-6 px-1.5 text-[10px]"
                      >
                        <Unlink className="mr-0.5 h-3 w-3" />
                        解绑
                      </Button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {/* 仅补充未触发的顺序链占位节点，不重复渲染已触发节点 */}
        {pendingChainNodes.length > 0 && (
          <div className="space-y-1 border-t border-dashed border-border pt-2">
            <div className={cn('px-1 text-[10px] font-medium', TEXT.caption)}>
              待触发下游顺序链
            </div>
            {pendingChainNodes.map((node) => (
              <div
                key={node.plan_id}
                data-testid={`chain-node-${node.plan_id}`}
                title={node.block_reason ?? undefined}
                className="flex items-center justify-between gap-1.5 rounded-md border border-dashed border-border/80 px-2 py-1.5 text-[11px] opacity-75"
              >
                <span className="flex min-w-0 items-center gap-1.5">
                  <Clock className="h-3 w-3 shrink-0 text-muted-foreground" />
                  <span className={cn('truncate', TEXT.subtitle)}>
                    {node.plan_name ?? `Plan #${node.plan_id}`}
                  </span>
                </span>
                {node.is_blocked && node.block_reason && (
                  <span className={cn('shrink-0 rounded-full px-1.5 py-0.2 text-[10px]', STATUS_CHIP.muted)}>
                    暂不触发
                  </span>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </nav>
  );
}
