import { useMemo } from 'react';
import { Link } from 'react-router-dom';
import { ArrowRight, FileBox, GitBranch, Play } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ClickableRow } from '@/components/ui/clickable-row';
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
import { STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import {
  buildPlanRunListTreeRows,
  formatListChainRoleLabel,
} from '@/pages/execution/planRunListTree';
import type { Plan, PlanRun } from '@/utils/api/types';
import { formatLocalDateTime } from '@/utils/format';

const CARD_PREVIEW_LIMIT = 20;

export interface ProjectPlansAndRunsTabProps {
  projectKey: string;
  canLaunch?: boolean;
  rawPlanCount: number;
  plans: Plan[];
  plansTotal: number;
  plansLoading: boolean;
  plansError: boolean;
  onRetryPlans: () => void;
  runs: PlanRun[];
  runsTotal: number;
  runsLoading: boolean;
  runsError: boolean;
  onRetryRuns: () => void;
  onOpenPlanRun: (runId: number) => void;
  onOpenPlan: (planId: number) => void;
  onLaunchPlan: (planId: number) => void;
}

export function ProjectPlansAndRunsTab({
  projectKey,
  canLaunch = true,
  rawPlanCount,
  plans,
  plansTotal,
  plansLoading,
  plansError,
  onRetryPlans,
  runs,
  runsTotal,
  runsLoading,
  runsError,
  onRetryRuns,
  onOpenPlanRun,
  onOpenPlan,
  onLaunchPlan,
}: ProjectPlansAndRunsTabProps) {
  const plansTruncated = plansTotal > CARD_PREVIEW_LIMIT;
  const plansHiddenByFilter = !plansLoading && !plansError && plansTotal < rawPlanCount;

  const treeRows = useMemo(() => buildPlanRunListTreeRows(runs), [runs]);

  return (
    <div className="space-y-4" data-testid="project-tab-panel-plans">
      {/* 区块 1：本项目近期专项任务（含经通用测试方案发起的跑次，按根任务树折叠） */}
      <Card data-testid="project-runs-card">
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 pb-3">
          <div className="space-y-0.5">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <GitBranch size={16} className="text-muted-foreground" />
              近期专项任务（含通用测试方案）
              {!runsLoading && !runsError ? (
                <Badge variant="outline" className="font-mono text-[11px]">
                  {treeRows.length} 场
                </Badge>
              ) : null}
            </CardTitle>
            <p className={cn('text-xs', TEXT.caption)}>
              按冻结项目归属汇总，使用「通用测试方案」在本项目设备发起的跑次也会自动归入此处。
            </p>
          </div>
          <Link
            to={`/execution/plan-runs?project=${encodeURIComponent(projectKey)}`}
            className="inline-flex items-center text-xs font-medium text-primary hover:underline underline-offset-2"
          >
            在专项任务页全量查看
            <ArrowRight className="ml-1 h-3.5 w-3.5" />
          </Link>
        </CardHeader>
        <CardContent className="pt-0">
          {runsLoading ? (
            <Skeleton className="h-32 w-full" />
          ) : runsError ? (
            <div
              className={cn('flex items-center justify-between gap-2 text-xs', TEXT.destructive)}
              data-testid="project-runs-load-error"
            >
              <span>专项任务列表加载失败，无法确认近期运行记录。</span>
              <button
                type="button"
                onClick={onRetryRuns}
                className="underline underline-offset-2"
              >
                重试
              </button>
            </div>
          ) : treeRows.length === 0 ? (
            <InlineEmpty bordered>该项目暂无专项任务记录</InlineEmpty>
          ) : (
            <div className="overflow-x-auto rounded-lg border border-border">
              <Table className="min-w-[680px]">
                <TableHeader>
                  <TableRow className="border-b bg-muted/40 hover:bg-muted/40">
                    <TableHead className="h-9 px-3 text-xs">根任务</TableHead>
                    <TableHead className="h-9 px-3 text-xs">测试方案</TableHead>
                    <TableHead className="h-9 px-3 text-xs">状态</TableHead>
                    <TableHead className="h-9 px-3 text-xs">规模 / 子节点</TableHead>
                    <TableHead className="h-9 px-3 text-xs">开始时间</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {treeRows.map((row) => {
                    const run = row.run;
                    const targetId = row.kind === 'orphan_child' ? row.effectiveRootId : run.id;
                    const childCount = row.kind === 'root' ? row.children.length : 0;
                    // 对齐 PlanRunListPage：仅展示根任务设备数，不对 sequence/catchup 子节点累加避免重复计数
                    const rootDeviceCount = run.device_count ?? 0;

                    return (
                      <ClickableRow
                        key={row.kind === 'orphan_child' ? `orphan-${run.id}` : `root-${run.id}`}
                        className="border-b last:border-0 hover:bg-muted/40"
                        onClick={() => onOpenPlanRun(targetId)}
                        role="button"
                      >
                        <TableCell className="px-3 py-2 font-mono text-xs font-medium whitespace-nowrap">
                          #{run.id}
                          {row.kind === 'orphan_child' ? (
                            <span className={cn('ml-1.5 rounded px-1 py-0.5 text-[10px]', STATUS_CHIP.muted)}>
                              {formatListChainRoleLabel(run.chain_role, true) ?? '子任务'} · 根 #{row.effectiveRootId}
                            </span>
                          ) : null}
                        </TableCell>
                        <TableCell className="max-w-[240px] truncate px-3 py-2 text-xs">
                          <span className={cn('font-medium', TEXT.heading)}>
                            {run.plan_name || `测试方案 #${run.plan_id}`}
                          </span>
                        </TableCell>
                        <TableCell className="px-3 py-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <StatusBadge
                              kind="plan-run"
                              status={run.ui_status || run.status}
                              size="sm"
                            />
                            {row.kind === 'root' && row.hasActiveChild ? (
                              <span
                                className={cn('rounded px-1.5 py-0.5 text-[10px] whitespace-nowrap', STATUS_CHIP.primary)}
                                data-testid={`run-child-active-${run.id}`}
                              >
                                子任务运行中
                              </span>
                            ) : null}
                            {row.kind === 'root' && row.hasFailedChild ? (
                              <span
                                className={cn('rounded px-1.5 py-0.5 text-[10px] whitespace-nowrap', STATUS_CHIP.destructive)}
                                data-testid={`run-child-failed-${run.id}`}
                              >
                                含失败子任务
                              </span>
                            ) : null}
                          </div>
                        </TableCell>
                        <TableCell className={cn('px-3 py-2 text-xs whitespace-nowrap', TEXT.subtitle)}>
                          {rootDeviceCount} 台设备
                          {childCount > 0 ? ` · +${childCount} 子任务` : ''}
                        </TableCell>
                        <TableCell className={cn('px-3 py-2 text-xs whitespace-nowrap', TEXT.caption)}>
                          {formatLocalDateTime(run.started_at)}
                        </TableCell>
                      </ClickableRow>
                    );
                  })}
                </TableBody>
              </Table>
            </div>
          )}
          {!runsLoading && !runsError && runsTotal > runs.length ? (
            <p className={cn('mt-2 text-xs', TEXT.caption)}>
              共 {runsTotal} 条任务节点，此处展示最近 {runs.length} 条。
            </p>
          ) : null}
        </CardContent>
      </Card>

      {/* 区块 2：本项目专属测试方案（保留既有 #3194 口径与截断提示 + 通用方案跳转） */}
      <Card data-testid="project-plans-card">
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 pb-3">
          <CardTitle className="flex items-center gap-2 text-sm font-medium">
            <FileBox size={16} className="text-muted-foreground" />
            项目专属方案（{rawPlanCount}）
            {plansHiddenByFilter ? (
              <span
                className="text-xs font-normal text-muted-foreground"
                data-testid="plans-count-scope"
              >
                含 legacy 未显示
              </span>
            ) : null}
          </CardTitle>
          <div className="flex flex-wrap items-center gap-3 text-xs">
            <Link
              to={`/orchestration/plans?project=${encodeURIComponent(projectKey)}`}
              className="font-medium text-primary hover:underline underline-offset-2"
            >
              筛选本项目方案
            </Link>
            <Link
              to="/orchestration/plans"
              data-testid="generic-plans-library-link"
              className="text-muted-foreground hover:text-foreground hover:underline underline-offset-2"
            >
              查看通用方案库 →
            </Link>
          </div>
        </CardHeader>
        <CardContent className="py-3 pt-0">
          {plansLoading ? (
            <Skeleton className="h-24 w-full" />
          ) : plansError ? (
            <div
              className={cn('flex items-center justify-between gap-2 text-xs', TEXT.destructive)}
              data-testid="plans-load-error"
            >
              <span>计划列表加载失败，无法确认项目计划。</span>
              <button
                type="button"
                onClick={onRetryPlans}
                className="underline underline-offset-2"
              >
                重试
              </button>
            </div>
          ) : plans.length === 0 ? (
            <InlineEmpty bordered>
              该项目暂无专属测试方案；可直接选用「通用测试方案」发起测试（ADR-0067 v1.1 自动命中本项目日志预设）。
            </InlineEmpty>
          ) : (
            <ul className="divide-y">
              {plans.map((plan) => (
                <li
                  key={plan.id}
                  className="flex flex-wrap items-center justify-between gap-2 py-2.5"
                >
                  <div className="min-w-0">
                    <button
                      type="button"
                      onClick={() => onOpenPlan(plan.id)}
                      className={cn(
                        'truncate text-left text-sm font-medium hover:text-primary hover:underline underline-offset-2',
                        TEXT.heading,
                      )}
                    >
                      {plan.name}
                    </button>
                    <p className={cn('text-xs', TEXT.caption)}>
                      {plan.steps?.length ?? 0} 步骤
                      {plan.specialty_key ? ` · ${plan.specialty_key}` : ''}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-1.5">
                    <Button
                      size="sm"
                      variant="ghost"
                      className="h-7 px-2 text-xs"
                      onClick={() => onOpenPlan(plan.id)}
                    >
                      编辑
                    </Button>
                    {canLaunch ? (
                      <Button
                        size="sm"
                        variant="outline"
                        className="h-7 px-2 text-xs"
                        onClick={() => onLaunchPlan(plan.id)}
                      >
                        <Play className="mr-1 h-3 w-3" />
                        发起
                      </Button>
                    ) : null}
                  </div>
                </li>
              ))}
            </ul>
          )}
          {!plansLoading && !plansError && plansTruncated ? (
            <p className={cn('mt-2 border-t border-border pt-2 text-xs', TEXT.subtitle)}>
              共 {plansTotal} 个，此处最多显示 {CARD_PREVIEW_LIMIT} 个。
              <Link
                to={`/orchestration/plans?project=${encodeURIComponent(projectKey)}`}
                className="ml-1 underline underline-offset-2 hover:text-foreground"
              >
                在测试方案页筛选查看
              </Link>
            </p>
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
