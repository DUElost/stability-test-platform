import { useMemo } from 'react';
import { Grid3X3, ListTodo, Play, Plus } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { InlineEmpty } from '@/components/ui/empty-state';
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
import { ALERT_BOX, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import type {
  ProjectCoverageMatrix,
  ProjectMatrixCell,
  RiskTrend,
} from '@/utils/api/types';
import { formatLocalDateTime } from '@/utils/format';

export interface ProjectCoverageMatrixTabProps {
  projectKey: string;
  canLaunch?: boolean;
  matrix: ProjectCoverageMatrix | undefined;
  matrixLoading: boolean;
  matrixError: boolean;
  matrixErrorMessage?: string;
  onRetryMatrix: () => void;
  riskTrend: RiskTrend | undefined;
  riskTrendLoading: boolean;
  riskTrendError: boolean;
  onRetryRiskTrend: () => void;
  onOpenPlanRun: (runId: number) => void;
  onLaunchCell: (specialtyKey: string) => void;
  onLaunchProject: () => void;
}

function bucketBadge(kind: 'single' | 'mixed' | 'unknown'): {
  label: string;
  className: string;
} | null {
  if (kind === 'mixed') {
    return { label: '混合 Build', className: STATUS_CHIP.warning };
  }
  if (kind === 'unknown') {
    return { label: '未上报 Build', className: STATUS_CHIP.muted };
  }
  return null;
}

function cellBorderTone(status: string): string {
  const upper = status.toUpperCase();
  if (upper === 'RUNNING' || upper === 'QUEUED' || upper === 'PRECHECK' || upper === 'FINISHING') {
    return 'border-primary/40 bg-primary/5 hover:bg-primary/10';
  }
  if (upper === 'SUCCESS') {
    return 'border-success/35 bg-success/5 hover:bg-success/10';
  }
  if (upper === 'FAILED') {
    return 'border-destructive/35 bg-destructive/5 hover:bg-destructive/10';
  }
  if (upper === 'PARTIAL_SUCCESS') {
    return 'border-warning/40 bg-warning/5 hover:bg-warning/10';
  }
  return 'border-border bg-card hover:bg-muted/40';
}

export function ProjectCoverageMatrixTab({
  projectKey,
  canLaunch = true,
  matrix,
  matrixLoading,
  matrixError,
  matrixErrorMessage,
  onRetryMatrix,
  riskTrend,
  riskTrendLoading,
  riskTrendError,
  onRetryRiskTrend,
  onOpenPlanRun,
  onLaunchCell,
  onLaunchProject,
}: ProjectCoverageMatrixTabProps) {
  const sortedSpecialties = useMemo(
    () =>
      [...(matrix?.specialties ?? [])].sort(
        (a, b) => a.sort_order - b.sort_order || a.key.localeCompare(b.key),
      ),
    [matrix?.specialties],
  );

  return (
    <div className="space-y-4" data-testid="project-tab-panel-matrix">
      {/* Build × 专项覆盖矩阵（消费 W1-U4 GET /api/v1/projects/{key}/matrix） */}
      <Card data-testid="project-coverage-matrix-card">
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 pb-3">
          <div className="space-y-0.5">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <Grid3X3 size={16} className="text-muted-foreground" />
              Build × 稳定性专项覆盖矩阵
            </CardTitle>
            <p className={cn('text-xs', TEXT.caption)}>
              按冻结项目归属与根专项任务树聚合；点击已测格查看根树监控，点击未测空位格带入项目与专项直达发起测试。
            </p>
          </div>
          {matrix && !matrixLoading && !matrixError ? (
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <Badge variant="outline" className="font-mono text-[11px]">
                {matrix.total_build_rows} 个 Build 分桶 · {matrix.total_root_trees} 场根任务树
              </Badge>
              {matrix.truncated ? (
                <Badge
                  variant="secondary"
                  className="text-[11px]"
                  data-testid="matrix-truncated-badge"
                >
                  仅显示最近 {matrix.rows.length} 个 Build
                </Badge>
              ) : null}
            </div>
          ) : null}
        </CardHeader>
        <CardContent className="pt-0">
          {matrixLoading ? (
            <Skeleton className="h-44 w-full" />
          ) : matrixError ? (
            <div
              className={cn(
                'flex items-center justify-between gap-3 rounded-lg px-3.5 py-2.5 text-xs',
                ALERT_BOX.destructive,
              )}
              data-testid="matrix-load-error"
            >
              <span>
                覆盖矩阵加载失败：{matrixErrorMessage || '请检查网络连接或稍后重试'}
              </span>
              <button
                type="button"
                onClick={onRetryMatrix}
                className="shrink-0 font-medium underline underline-offset-2"
              >
                重试
              </button>
            </div>
          ) : !matrix || matrix.rows.length === 0 ? (
            <InlineEmpty bordered>
              <div className="flex flex-col items-center gap-2 sm:flex-row sm:justify-center">
                <span>该项目暂无按 Build 聚合的专项任务覆盖记录</span>
                {canLaunch ? (
                  <Button size="sm" variant="outline" onClick={onLaunchProject}>
                    <Play className="mr-1.5 h-3.5 w-3.5" />
                    为 {projectKey} 发起测试
                  </Button>
                ) : null}
              </div>
            </InlineEmpty>
          ) : (
            <div className="overflow-x-auto rounded-lg border border-border">
              <Table className="min-w-[820px]">
                <TableHeader>
                  <TableRow className="border-b bg-muted/40 hover:bg-muted/40">
                    <TableHead className="h-9 min-w-[200px] px-3 text-xs font-medium whitespace-nowrap">
                      软件版本 (Build)
                    </TableHead>
                    {sortedSpecialties.map((spec) => (
                      <TableHead
                        key={spec.key}
                        className="h-9 min-w-[120px] px-2 text-center text-xs font-medium whitespace-nowrap"
                      >
                        {spec.display_name}
                      </TableHead>
                    ))}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {matrix.rows.map((row) => {
                    const cellBySpec = new Map<string, ProjectMatrixCell>(
                      row.cells.map((c) => [c.specialty_key, c]),
                    );
                    const bBadge = bucketBadge(row.bucket_kind);
                    const buildTooltip =
                      row.build_versions.length > 0
                        ? row.build_versions.join(', ')
                        : row.display_label;

                    return (
                      <TableRow
                        key={row.build_key}
                        data-testid={`matrix-row-${row.build_key}`}
                        className="border-b last:border-0 hover:bg-transparent"
                      >
                        <TableCell className="align-top px-3 py-2.5">
                          <div className="flex flex-col gap-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span
                                className={cn(
                                  'max-w-[200px] truncate text-xs font-medium',
                                  row.bucket_kind === 'single' ? 'font-mono' : '',
                                  TEXT.heading,
                                )}
                                title={buildTooltip}
                              >
                                {row.display_label}
                              </span>
                              {bBadge ? (
                                <span
                                  className={cn(
                                    'rounded px-1.5 py-0.5 text-[10px] whitespace-nowrap',
                                    bBadge.className,
                                  )}
                                >
                                  {bBadge.label}
                                </span>
                              ) : null}
                            </div>
                            <span className={cn('text-[11px]', TEXT.caption)}>
                              {row.run_tree_count} 场根树 · {formatLocalDateTime(row.latest_started_at)}
                            </span>
                          </div>
                        </TableCell>

                        {sortedSpecialties.map((spec) => {
                          const cell = cellBySpec.get(spec.key);
                          if (!cell) {
                            const isSyntheticUnassigned = spec.key === 'unassigned';
                            if (isSyntheticUnassigned || !canLaunch) {
                              return (
                                <TableCell key={spec.key} className="p-1.5 align-middle">
                                  <div
                                    data-testid={`matrix-empty-readonly-${row.build_key}-${spec.key}`}
                                    title={
                                      isSyntheticUnassigned
                                        ? '「未分类」仅承接无专项历史任务，请从具体专项列发起测试'
                                        : '项目已归档，不可发起新测试'
                                    }
                                    className="flex min-h-[60px] w-full items-center justify-center rounded-md border border-dashed border-border/50 bg-muted/15 px-2 py-1.5 text-xs text-muted-foreground/70"
                                  >
                                    —
                                  </div>
                                </TableCell>
                              );
                            }
                            return (
                              <TableCell key={spec.key} className="p-1.5 align-middle">
                                <button
                                  type="button"
                                  data-testid={`matrix-empty-${row.build_key}-${spec.key}`}
                                  onClick={() => onLaunchCell(spec.key)}
                                  title={`为 ${projectKey} 发起「${spec.display_name}」测试`}
                                  className="flex min-h-[60px] w-full flex-col items-center justify-center gap-0.5 rounded-md border border-dashed border-border/80 px-2 py-1.5 text-xs text-muted-foreground transition-colors hover:border-primary/50 hover:bg-primary/5 hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                                >
                                  <span className="inline-flex items-center gap-0.5 font-medium whitespace-nowrap">
                                    <Plus className="h-3 w-3" />
                                    发起
                                  </span>
                                  <span className="text-[10px] opacity-80">未测</span>
                                </button>
                              </TableCell>
                            );
                          }

                          return (
                            <TableCell key={spec.key} className="p-1.5 align-middle">
                              <button
                                type="button"
                                data-testid={`matrix-cell-${row.build_key}-${spec.key}`}
                                onClick={() => onOpenPlanRun(cell.latest_root_run_id)}
                                title={`${cell.latest_plan_name ?? `Plan #${cell.latest_plan_id}`} · 根任务 #${cell.latest_root_run_id}`}
                                className={cn(
                                  'flex min-h-[60px] w-full flex-col items-start justify-between gap-1 rounded-md border px-2 py-1.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                                  cellBorderTone(cell.status),
                                )}
                              >
                                <div className="flex w-full items-center justify-between gap-1">
                                  <span className="font-mono text-[11px] font-semibold text-foreground">
                                    #{cell.latest_root_run_id}
                                  </span>
                                  {cell.is_generic_plan ? (
                                    <span
                                      className={cn(
                                        'rounded px-1 py-0 text-[10px] whitespace-nowrap',
                                        STATUS_CHIP.muted,
                                      )}
                                    >
                                      通用
                                    </span>
                                  ) : null}
                                </div>
                                <StatusBadge kind="plan-run" status={cell.status} size="sm" />
                                <span className={cn('text-[10px] whitespace-nowrap', TEXT.caption)}>
                                  {cell.latest_tree_device_count} 台
                                  {cell.latest_tree_node_count > 1
                                    ? ` · ${cell.latest_tree_node_count} 节点`
                                    : ''}
                                  {cell.run_tree_count > 1 ? ` · ${cell.run_tree_count} 场` : ''}
                                </span>
                              </button>
                            </TableCell>
                          );
                        })}
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            </div>
          )}
        </CardContent>
      </Card>

      {/* 结果块：最近 30 天运行摘要与 S 级清单（ADR-0029 v2.5 D13） */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="flex items-center gap-2 text-sm font-medium">
            <ListTodo size={16} className="text-muted-foreground" />
            最近 30 天
          </CardTitle>
        </CardHeader>
        <CardContent>
          {riskTrendLoading ? (
            <Skeleton className="h-24 w-full" />
          ) : riskTrendError ? (
            <div
              className={cn('flex items-center justify-between gap-2 text-xs', TEXT.destructive)}
              data-testid="risk-trend-load-error"
            >
              <span>结果数据加载失败，暂无法确认近 30 天运行情况。</span>
              <button
                type="button"
                onClick={onRetryRiskTrend}
                className="underline underline-offset-2"
              >
                重试
              </button>
            </div>
          ) : (
            <div className="space-y-4">
              <div className="grid grid-cols-3 divide-x">
                <div className="px-4 text-center">
                  <p className="text-lg font-bold leading-none text-foreground">
                    {riskTrend?.total_runs ?? 0}
                  </p>
                  <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>Run</p>
                </div>
                <div className="px-4 text-center">
                  <p
                    className="text-lg font-bold leading-none text-foreground"
                    data-testid="success-rate-kpi"
                  >
                    {!riskTrend?.total_runs
                      ? '—'
                      : `${((riskTrend?.success_rate ?? 0) * 100).toFixed(0)}%`}
                  </p>
                  <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>成功率</p>
                </div>
                <div className="px-4 text-center">
                  <p
                    className={cn(
                      'text-lg font-bold leading-none',
                      (riskTrend?.s_runs?.length ?? 0) > 0
                        ? 'text-destructive'
                        : 'text-foreground',
                    )}
                  >
                    {riskTrend?.s_runs?.length ?? 0}
                  </p>
                  <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>S 级事件</p>
                </div>
              </div>

              {(riskTrend?.s_runs?.length ?? 0) > 0 ? (
                <div className="space-y-1">
                  {riskTrend!.s_runs!.map((s) => (
                    <button
                      key={s.run_id}
                      type="button"
                      className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs hover:bg-muted/60"
                      onClick={() => onOpenPlanRun(s.run_id)}
                    >
                      <span className="shrink-0 rounded bg-destructive/10 px-1.5 py-0.5 font-mono text-[10px] font-bold text-destructive">
                        S
                      </span>
                      <span className="font-mono">#{s.run_id}</span>
                      <span className="ml-auto text-muted-foreground">
                        {s.started_at ? formatLocalDateTime(s.started_at) : ''}
                      </span>
                    </button>
                  ))}
                </div>
              ) : (
                <p className={cn('text-xs', TEXT.subtitle)}>
                  {riskTrend?.total_runs
                    ? '近 30 天无 S 级事件'
                    : '暂无运行数据——新 Run 派发完成后开始积累'}
                </p>
              )}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
