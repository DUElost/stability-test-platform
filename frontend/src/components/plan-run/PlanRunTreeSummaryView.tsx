import { useMemo } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  ExternalLink,
  FileSearch,
  GitBranch,
  Grid3X3,
  Layers,
  Link2,
  Plus,
  Unlink,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ClickableRow } from '@/components/ui/clickable-row';
import { Skeleton } from '@/components/ui/skeleton';
import { StatusBadge } from '@/components/ui/status-badge';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import {
  ALERT_BANNER,
  BORDER,
  KPI_TONE,
  PANEL,
  STAT,
  STATUS_CHIP,
  SURFACE,
  TEXT,
  type KpiTone,
} from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { formatDateTimeFull } from '@/utils/format';
import type { PlanRunStatus, PlanRunTree } from '@/utils/api/types';
import SectionHeader from './SectionHeader';
import {
  CHAIN_ROLE_LABELS,
  CHAIN_ROLE_STYLES,
  formatRecoveryBlocker,
  formatTreeErrorText,
  getDetachEligibility,
  isTreeFullyTerminal,
  orderTreeNodes,
} from './planRunTreeUtils';

interface Props {
  currentRunId: number;
  tree?: PlanRunTree;
  isLoading?: boolean;
  isError?: boolean;
  isDetaching?: boolean;
  onRetry?: () => void;
  onSelectNode: (planRunId: number) => void;
  onBackToCurrentNode: () => void;
  onNavigateLogs: (planRunId: number) => void;
  onOpenDeviceDrawer: (planRunId: number, jobId: number) => void;
  onNavigateHandoff: (planRunIds: number[]) => void;
  onOpenDerive: (recoverableDeviceIds?: number[]) => void;
  onOpenAttach: () => void;
  onDetachChild: (planRunId: number) => Promise<unknown>;
}

function SummaryStatCard({
  label,
  value,
  tone = 'default',
  testId,
}: {
  label: string;
  value: number;
  tone?: KpiTone;
  testId: string;
}) {
  const cls = KPI_TONE[tone];
  return (
    <div
      data-testid={testId}
      className={cn(
        'rounded-lg border px-3.5 py-3 shadow-none',
        SURFACE.elevated,
        BORDER.default,
      )}
    >
      <div className={cn('text-xs', STAT.label, cls.label)}>{label}</div>
      <div className={cn('mt-1 text-2xl tabular-nums', STAT.value, cls.value)}>{value}</div>
    </div>
  );
}

/**
 * 根任务树「整场汇总」主工作区（Batch B19 / W2-U5）。
 *
 * 消费 `GET /api/v1/plan-runs/{id}/tree` 返回的整树聚合口径：
 * - 覆盖 / 通过 / 失败 / 可补跑设备 KPI；
 * - 全树执行节点表（点击任一行直达该节点 Minimap）；
 * - 按设备最新一次执行态与可补跑就绪表（点击直达单机抽屉）；
 * - 整树归档 DLE 事件汇总与「按根树导出 / 提单」深链。
 */
export default function PlanRunTreeSummaryView({
  currentRunId,
  tree,
  isLoading,
  isError,
  isDetaching = false,
  onRetry,
  onSelectNode,
  onBackToCurrentNode,
  onNavigateLogs,
  onOpenDeviceDrawer,
  onNavigateHandoff,
  onOpenDerive,
  onOpenAttach,
  onDetachChild,
}: Props) {
  const orderedNodes = useMemo(
    () => orderTreeNodes(tree?.nodes ?? []),
    [tree?.nodes],
  );

  const recoverableDeviceIds = useMemo(
    () =>
      (tree?.latest_devices ?? [])
        .filter((d) => d.is_recoverable_online)
        .map((d) => d.device_id),
    [tree?.latest_devices],
  );

  const orderedRunIds = useMemo(
    () => orderedNodes.map(({ node }) => node.plan_run_id),
    [orderedNodes],
  );

  const allTerminal = isTreeFullyTerminal(tree);

  if (isLoading) {
    return (
      <div data-testid="plan-run-tree-summary-view" className="space-y-3">
        <Skeleton className="h-20 w-full rounded-lg" />
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <Skeleton className="h-20 w-full rounded-lg" />
          <Skeleton className="h-20 w-full rounded-lg" />
          <Skeleton className="h-20 w-full rounded-lg" />
          <Skeleton className="h-20 w-full rounded-lg" />
        </div>
        <Skeleton className="h-48 w-full rounded-lg" />
      </div>
    );
  }

  if (isError || !tree) {
    return (
      <div
        data-testid="plan-run-tree-summary-view"
        className={cn(PANEL.root, 'flex flex-wrap items-center justify-between gap-3 p-4')}
      >
        <div className="text-sm text-destructive">根任务树整场汇总加载失败</div>
        <div className="flex items-center gap-2">
          {onRetry && (
            <Button type="button" variant="outline" size="sm" onClick={onRetry}>
              重试
            </Button>
          )}
          <Button type="button" variant="outline" size="sm" onClick={onBackToCurrentNode}>
            返回当前节点 Minimap
          </Button>
        </div>
      </div>
    );
  }

  const logSummary = tree.device_log_summary;
  const logTypeEntries = Object.entries(logSummary?.by_event_type ?? {});

  return (
    <div data-testid="plan-run-tree-summary-view" className="space-y-3">
      {/* 顶部汇总头 */}
      <section className={cn(PANEL.root, 'flex flex-wrap items-center justify-between gap-3 p-4')}>
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Layers className="h-4 w-4 shrink-0 text-primary" />
            <h2 className={cn('text-base font-semibold', TEXT.heading)}>
              整场汇总 · 根任务树 #{tree.root_plan_run_id}
            </h2>
            <span
              className={cn(
                'rounded-full px-2 py-0.5 text-[11px] font-medium',
                allTerminal ? STATUS_CHIP.success : STATUS_CHIP.primary,
              )}
            >
              {allTerminal ? '整树已终态' : '含运行中节点'}
            </span>
          </div>
          <p className={cn('text-xs', TEXT.subtitle)}>
            共 {orderedNodes.length} 个执行节点 · 聚合主计划与全部派生/归并子任务的设备最新态与归档事件
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-testid="tree-summary-back-to-node"
            onClick={onBackToCurrentNode}
          >
            <Grid3X3 className="mr-1.5 h-3.5 w-3.5" />
            当前节点 Minimap (#{currentRunId})
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-testid="tree-summary-derive-btn"
            onClick={() => onOpenDerive(recoverableDeviceIds)}
          >
            <Plus className="mr-1 h-3.5 w-3.5" />
            派生子计划
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-testid="tree-summary-attach-btn"
            onClick={onOpenAttach}
          >
            <Link2 className="mr-1 h-3.5 w-3.5" />
            挂载子计划
          </Button>
          {orderedRunIds.length > 0 && (
            <Button
              type="button"
              size="sm"
              data-testid="tree-summary-handoff-btn"
              onClick={() => onNavigateHandoff(orderedRunIds)}
            >
              <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
              按根树提单导出
            </Button>
          )}
        </div>
      </section>

      {/* 整场 4 项聚合 KPI */}
      <div className="grid shrink-0 grid-cols-2 gap-3 lg:grid-cols-4">
        <SummaryStatCard
          label="计划覆盖设备"
          value={tree.planned_device_count ?? 0}
          testId="tree-summary-kpi-planned"
        />
        <SummaryStatCard
          label="整场通过设备"
          value={tree.passed_device_count ?? 0}
          tone={(tree.passed_device_count ?? 0) > 0 ? 'success' : 'default'}
          testId="tree-summary-kpi-passed"
        />
        <SummaryStatCard
          label="最新失败设备"
          value={tree.failed_device_count ?? 0}
          tone={(tree.failed_device_count ?? 0) > 0 ? 'destructive' : 'default'}
          testId="tree-summary-kpi-failed"
        />
        <SummaryStatCard
          label="在线可补跑"
          value={tree.recoverable_online_count ?? 0}
          tone={(tree.recoverable_online_count ?? 0) > 0 ? 'warning' : 'default'}
          testId="tree-summary-kpi-recoverable"
        />
      </div>

      {/* 根级汇总报错 */}
      {tree.root_errors.length > 0 && (
        <div
          data-testid="tree-summary-root-errors"
          className={cn('space-y-1 rounded-lg px-3.5 py-2.5 text-xs', ALERT_BANNER.destructive)}
        >
          <div className="flex items-center gap-1.5 font-semibold">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            <span>根级汇总报错（{tree.root_errors.length} 条）</span>
          </div>
          <ul className="list-disc space-y-0.5 pl-5 text-[11px]">
            {tree.root_errors.map((item, idx) => (
              <li key={`${item.plan_run_id}-${idx}`}>
                PlanRun #{item.plan_run_id}: {formatTreeErrorText(item.error)}
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* 执行节点拓扑表 */}
      <section className={cn(PANEL.root, 'space-y-2.5 p-3.5')}>
        <div className="flex items-center justify-between gap-2">
          <SectionHeader title="树内执行节点" color="blue" />
          <span className={cn('text-xs', TEXT.subtitle)}>
            点击任意行进入该节点单次 Minimap
          </span>
        </div>

        <div className="overflow-x-auto rounded-lg border border-border">
          <Table className="min-w-[820px]">
            <TableHeader>
              <TableRow className="border-b text-left text-xs text-muted-foreground hover:bg-transparent">
                <TableHead className="h-9 whitespace-nowrap px-3">节点 Run</TableHead>
                <TableHead className="h-9 whitespace-nowrap px-3">角色</TableHead>
                <TableHead className="h-9 whitespace-nowrap px-3">状态</TableHead>
                <TableHead className="h-9 whitespace-nowrap px-3">类型</TableHead>
                <TableHead className="h-9 whitespace-nowrap px-3">归档 / 去重</TableHead>
                <TableHead className="h-9 whitespace-nowrap px-3">开始时间</TableHead>
                <TableHead className="h-9 whitespace-nowrap px-3 text-right">操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {orderedNodes.map(({ node, depth, hasDescendants }) => {
                const { isRoot, canDetach, disabledReason } = getDetachEligibility(
                  node,
                  hasDescendants,
                );
                return (
                  <ClickableRow
                    key={node.plan_run_id}
                    data-testid={`tree-summary-node-row-${node.plan_run_id}`}
                    className="border-b transition-colors last:border-0 hover:bg-muted/50"
                    onClick={() => onSelectNode(node.plan_run_id)}
                  >
                    <TableCell className="whitespace-nowrap px-3 py-2 font-mono text-xs">
                      <div
                        className="flex items-center gap-1.5 whitespace-nowrap"
                        style={{ paddingLeft: `${Math.min(depth, 4) * 14}px` }}
                      >
                        {depth > 0 && (
                          <GitBranch className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                        )}
                        <span className={cn('font-semibold', TEXT.heading)}>
                          #{node.plan_run_id}
                        </span>
                        {node.plan_run_id === currentRunId && (
                          <span className={cn('shrink-0 whitespace-nowrap rounded-full px-1.5 py-0.2 text-[10px]', STATUS_CHIP.warning)}>
                            当前
                          </span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell className="whitespace-nowrap px-3 py-2">
                      <span
                        className={cn(
                          'inline-block whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] font-medium',
                          CHAIN_ROLE_STYLES[node.chain_role] ?? STATUS_CHIP.muted,
                        )}
                      >
                        {CHAIN_ROLE_LABELS[node.chain_role] ?? node.chain_role}
                      </span>
                    </TableCell>
                    <TableCell className="whitespace-nowrap px-3 py-2">
                      <StatusBadge
                        kind="plan-run"
                        status={node.status as PlanRunStatus}
                        size="sm"
                        spin={node.status === 'RUNNING'}
                      />
                    </TableCell>
                    <TableCell className={cn('whitespace-nowrap px-3 py-2 text-xs', TEXT.caption)}>
                      {node.run_type}
                    </TableCell>
                    <TableCell className={cn('whitespace-nowrap px-3 py-2 text-xs', TEXT.caption)}>
                      Scan: {node.scan_status ?? '未触发'} · Merge: {node.merge_status ?? '未触发'}
                    </TableCell>
                    <TableCell className={cn('whitespace-nowrap px-3 py-2 text-xs', TEXT.caption)}>
                      {node.started_at ? formatDateTimeFull(node.started_at) : '—'}
                    </TableCell>
                    <TableCell className="whitespace-nowrap px-3 py-2 text-right">
                      <div className="inline-flex items-center gap-1">
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-7 px-2 text-xs"
                          onClick={(e) => {
                            e.stopPropagation();
                            onSelectNode(node.plan_run_id);
                          }}
                        >
                          Minimap
                          <ArrowRight className="ml-1 h-3 w-3" />
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-7 px-2 text-xs"
                          onClick={(e) => {
                            e.stopPropagation();
                            onNavigateLogs(node.plan_run_id);
                          }}
                        >
                          <FileSearch className="mr-1 h-3 w-3" />
                          日志
                        </Button>
                        {!isRoot && (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            className="h-7 px-2 text-xs"
                            disabled={!canDetach || isDetaching}
                            title={disabledReason}
                            onClick={(e) => {
                              e.stopPropagation();
                              void onDetachChild(node.plan_run_id);
                            }}
                          >
                            <Unlink className="mr-1 h-3 w-3" />
                            解绑
                          </Button>
                        )}
                      </div>
                    </TableCell>
                  </ClickableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      </section>

      {/* 整树按设备最新执行态 */}
      <section className={cn(PANEL.root, 'space-y-2.5 p-3.5')}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <SectionHeader title="整树设备最新态" color="gray" />
          <span className={cn('text-xs tabular-nums', TEXT.subtitle)}>
            共 {tree.latest_devices.length} 台设备（点击行定位该设备单机详情）
          </span>
        </div>

        {tree.latest_devices.length === 0 ? (
          <div className={cn('py-4 text-center text-xs', TEXT.subtitle)}>
            当前根任务树暂无设备执行记录
          </div>
        ) : (
          <div className="overflow-x-auto rounded-lg border border-border">
            <Table>
              <TableHeader>
                <TableRow className="border-b text-left text-xs text-muted-foreground hover:bg-transparent">
                  <TableHead className="h-9 px-3">设备串号</TableHead>
                  <TableHead className="h-9 px-3">主机</TableHead>
                  <TableHead className="h-9 px-3">设备在线态</TableHead>
                  <TableHead className="h-9 px-3">最新归属 Run</TableHead>
                  <TableHead className="h-9 px-3">最新 Job 状态</TableHead>
                  <TableHead className="h-9 px-3">补跑就绪</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {tree.latest_devices.map((device) => (
                  <ClickableRow
                    key={`${device.device_id}-${device.job_id}`}
                    data-testid={`tree-summary-device-${device.device_id}`}
                    className="border-b transition-colors last:border-0 hover:bg-muted/50"
                    onClick={() => onOpenDeviceDrawer(device.plan_run_id, device.job_id)}
                  >
                    <TableCell className={cn('px-3 py-2 font-mono text-xs font-medium', TEXT.heading)}>
                      {device.device_serial || `#${device.device_id}`}
                    </TableCell>
                    <TableCell className={cn('px-3 py-2 text-xs', TEXT.caption)}>
                      {device.host_id ?? '—'}
                    </TableCell>
                    <TableCell className={cn('px-3 py-2 text-xs', TEXT.caption)}>
                      {device.device_status}
                    </TableCell>
                    <TableCell className={cn('px-3 py-2 font-mono text-xs', TEXT.subtitle)}>
                      #{device.plan_run_id}
                    </TableCell>
                    <TableCell className="px-3 py-2">
                      <span
                        className={cn(
                          'rounded-full px-2 py-0.5 text-[11px] font-medium',
                          device.job_status === 'COMPLETED'
                            ? STATUS_CHIP.success
                            : device.job_status === 'FAILED' || device.job_status === 'ABORTED'
                              ? STATUS_CHIP.destructive
                              : device.job_status === 'RUNNING'
                                ? STATUS_CHIP.primary
                                : STATUS_CHIP.muted,
                        )}
                      >
                        {device.job_status}
                      </span>
                    </TableCell>
                    <TableCell className="px-3 py-2 text-xs">
                      {device.is_recoverable_online ? (
                        <span className={cn('rounded-full px-2 py-0.5 text-[11px] font-medium', STATUS_CHIP.warning)}>
                          在线可补跑
                        </span>
                      ) : (
                        <span className={TEXT.caption}>
                          {formatRecoveryBlocker(device.recovery_blocker)}
                        </span>
                      )}
                    </TableCell>
                  </ClickableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      {/* 整树归档异常事件概览 */}
      {logSummary && (
        <section className={cn(PANEL.root, 'space-y-2.5 p-3.5')} data-testid="tree-summary-log-section">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <SectionHeader title="整树归档事件摘要" color="gray" />
            <span className={cn('text-xs tabular-nums', TEXT.subtitle)}>
              累计 {logSummary.total} 条归档日志事件
            </span>
          </div>

          {logTypeEntries.length === 0 ? (
            <div className={cn('py-2 text-xs', TEXT.subtitle)}>
              当前根任务树尚无归档日志事件
            </div>
          ) : (
            <div className="space-y-2.5">
              <div className="flex flex-wrap gap-1.5">
                {logTypeEntries.map(([eventType, count]) => (
                  <span
                    key={eventType}
                    className={cn(
                      'inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-xs font-medium tabular-nums',
                      STATUS_CHIP.muted,
                    )}
                  >
                    <span>{eventType}</span>
                    <span className="font-semibold text-foreground">{count}</span>
                  </span>
                ))}
              </div>

              {logSummary.representative_events.length > 0 && (
                <div className="overflow-x-auto rounded-lg border border-border">
                  <Table>
                    <TableHeader>
                      <TableRow className="border-b text-left text-xs text-muted-foreground hover:bg-transparent">
                        <TableHead className="h-8 px-3">类型 / 子类</TableHead>
                        <TableHead className="h-8 px-3">设备串号</TableHead>
                        <TableHead className="h-8 px-3">来源 Run</TableHead>
                        <TableHead className="h-8 px-3">发现时间</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {logSummary.representative_events.map((ev) => (
                        <ClickableRow
                          key={ev.id}
                          className="border-b transition-colors last:border-0 hover:bg-muted/50"
                          onClick={() => onNavigateLogs(ev.plan_run_id)}
                        >
                          <TableCell className={cn('px-3 py-2 text-xs font-medium', TEXT.heading)}>
                            {ev.event_type}
                            {ev.event_subtype ? ` / ${ev.event_subtype}` : ''}
                          </TableCell>
                          <TableCell className={cn('px-3 py-2 font-mono text-xs', TEXT.subtitle)}>
                            {ev.device_serial}
                          </TableCell>
                          <TableCell className={cn('px-3 py-2 font-mono text-xs', TEXT.subtitle)}>
                            #{ev.plan_run_id}
                          </TableCell>
                          <TableCell className={cn('px-3 py-2 text-xs whitespace-nowrap', TEXT.caption)}>
                            {formatDateTimeFull(ev.detected_at)}
                          </TableCell>
                        </ClickableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
              )}
            </div>
          )}
        </section>
      )}
    </div>
  );
}
