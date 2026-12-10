import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import {
  Activity,
  ExternalLink,
  FileText,
  GitBranch,
  History,
  RefreshCw,
  ScrollText,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { StatusBadge } from '@/components/ui/status-badge';
import { TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { api, toApiError } from '@/utils/api';
import { deviceKeys, jobKeys } from '@/utils/api/queryKeys';
import { formatLocalDateTime } from '@/utils/format';
import type { DeviceStatus } from './ExpandableDeviceTable';

const RECENT_RUN_LIMIT = 5;

interface DeviceRunActivitySectionProps {
  deviceId: number;
  deviceSerial: string;
  deviceStatus: DeviceStatus;
  inRouter: boolean;
}

/**
 * Batch B19 / W2-U2：设备详情抽屉内的「当前在跑任务 + 近 5 次专项任务」懒加载区。
 *
 * - 仅抽屉打开挂载时请求，不污染设备列表首屏；
 * - 实时在跑复用 `GET /api/v1/jobs/active-by-device`（与 PlanExecutePage 共用 `jobKeys.activeByDevice()`）；
 * - 近期历史对接 `GET /api/v1/devices/{id}/runs?limit=5`（`deviceKeys.recentRuns(deviceId, 5)`）；
 * - 严格区分加载态、错误态与空态（报错时提供重试，不吞成「无任务」）。
 */
export function DeviceRunActivitySection({
  deviceId,
  deviceSerial,
  deviceStatus,
  inRouter,
}: DeviceRunActivitySectionProps) {
  const activeJobsQ = useQuery({
    queryKey: jobKeys.activeByDevice(),
    queryFn: () => api.jobs.activeByDevice(),
    staleTime: 10_000,
    refetchInterval: deviceStatus === 'testing' ? 15_000 : false,
  });

  const recentRunsQ = useQuery({
    queryKey: deviceKeys.recentRuns(deviceId, RECENT_RUN_LIMIT),
    queryFn: () => api.devices.recentRuns(deviceId, RECENT_RUN_LIMIT),
    staleTime: 15_000,
  });

  const activeJobs = (activeJobsQ.data ?? []).filter((job) => job.device_id === deviceId);
  const recentRuns = recentRunsQ.data?.runs ?? [];
  const isRefreshing = activeJobsQ.isFetching || recentRunsQ.isFetching;

  const handleRefresh = () => {
    void activeJobsQ.refetch();
    void recentRunsQ.refetch();
  };

  return (
    <section
      className="space-y-3 rounded-lg border border-border bg-card p-3.5"
      data-testid="device-run-activity-section"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Activity className="h-4 w-4 text-muted-foreground" />
          <h3 className="text-sm font-medium text-foreground">任务动态与近期历史</h3>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          onClick={handleRefresh}
          disabled={isRefreshing}
          aria-label="刷新任务动态"
          data-testid="device-run-activity-refresh"
          className="h-6 px-2 text-xs text-muted-foreground"
        >
          <RefreshCw className={cn('mr-1 h-3 w-3', isRefreshing && 'animate-spin')} />
          刷新
        </Button>
      </div>

      {/* 1. 当前在跑任务（复用 GET /api/v1/jobs/active-by-device） */}
      <div className="space-y-2" data-testid="device-active-job-section">
        <div className={cn('text-xs font-medium', TEXT.subtitle)}>当前在跑任务</div>
        {activeJobsQ.isLoading ? (
          <Skeleton className="h-11 w-full" />
        ) : activeJobsQ.isError ? (
          <div className="flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/5 px-2.5 py-2 text-xs">
            <span className="text-destructive-text">
              在跑任务加载失败：{toApiError(activeJobsQ.error).message || '请稍后重试'}
            </span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void activeJobsQ.refetch()}
              className="h-6 shrink-0 px-2 text-xs"
            >
              重试
            </Button>
          </div>
        ) : activeJobs.length === 0 ? (
          <div className="rounded-md border border-dashed border-border/80 px-2.5 py-2 text-xs text-muted-foreground">
            当前无在跑任务
          </div>
        ) : (
          <div className="space-y-2">
            {activeJobs.map((job) => (
              <div
                key={job.id}
                data-testid={`device-active-job-${job.id}`}
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-primary/25 bg-primary/5 px-2.5 py-2 text-xs"
              >
                <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                  <StatusBadge kind="job" status={job.status} size="sm" fallbackToRaw />
                  {job.abort_pending ? (
                    <span className="rounded-full bg-warning/20 px-1.5 py-0.5 text-[10px] font-medium text-warning">
                      中止中
                    </span>
                  ) : null}
                  <span className="font-mono font-medium text-foreground">Job #{job.id}</span>
                  {job.started_at ? (
                    <span className="font-mono text-[11px] text-muted-foreground">
                      {formatLocalDateTime(job.started_at)}
                    </span>
                  ) : null}
                </div>
                {inRouter && job.plan_run_id != null ? (
                  <div className="flex shrink-0 items-center gap-2">
                    <Link
                      to={`/execution/plan-runs/${job.plan_run_id}`}
                      data-testid={`device-active-job-run-link-${job.plan_run_id}`}
                      className="inline-flex items-center gap-1 font-medium text-primary hover:underline"
                    >
                      专项任务 #{job.plan_run_id}
                      <ExternalLink className="h-3 w-3" />
                    </Link>
                    <Link
                      to={`/execution/plan-runs/${job.plan_run_id}/logs?q=${encodeURIComponent(deviceSerial)}`}
                      data-testid={`device-active-job-logs-link-${job.plan_run_id}`}
                      className="inline-flex items-center gap-1 text-muted-foreground hover:text-foreground hover:underline"
                    >
                      <ScrollText className="h-3 w-3" />
                      日志
                    </Link>
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* 2. 近 5 次历史专项任务（GET /api/v1/devices/{id}/runs?limit=5） */}
      <div className="space-y-2 border-t border-border/60 pt-2.5" data-testid="device-recent-runs-section">
        <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
          <History className="h-3.5 w-3.5" />
          <span>近 {RECENT_RUN_LIMIT} 次专项任务</span>
        </div>
        {recentRunsQ.isLoading ? (
          <div className="space-y-1.5">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        ) : recentRunsQ.isError ? (
          <div className="flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/5 px-2.5 py-2 text-xs">
            <span className="text-destructive-text">
              近期历史加载失败：{toApiError(recentRunsQ.error).message || '请稍后重试'}
            </span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void recentRunsQ.refetch()}
              className="h-6 shrink-0 px-2 text-xs"
            >
              重试
            </Button>
          </div>
        ) : recentRuns.length === 0 ? (
          <div className="rounded-md border border-dashed border-border/80 px-2.5 py-2 text-xs text-muted-foreground">
            暂无近期专项任务记录
          </div>
        ) : (
          <ul className="divide-y divide-border/60 rounded-md border border-border/80">
            {recentRuns.map((run) => {
              const titleText = run.plan_name || `方案 #${run.plan_id}`;
              const hasRootLink =
                run.chain_role !== 'root' && run.root_plan_run_id !== run.plan_run_id;
              return (
                <li
                  key={run.plan_run_id}
                  data-testid={`device-recent-run-${run.plan_run_id}`}
                  className="space-y-1 px-2.5 py-2 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-1.5">
                      {inRouter ? (
                        <Link
                          to={`/execution/plan-runs/${run.plan_run_id}`}
                          className="min-w-0 truncate font-medium text-foreground hover:text-primary hover:underline"
                          title={`#${run.plan_run_id} ${titleText}`}
                        >
                          <span className="mr-1 font-mono text-primary">#{run.plan_run_id}</span>
                          {titleText}
                        </Link>
                      ) : (
                        <span className="min-w-0 truncate font-medium text-foreground">
                          #{run.plan_run_id} {titleText}
                        </span>
                      )}
                    </div>
                    <StatusBadge kind="plan-run" status={run.run_status} size="sm" fallbackToRaw />
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
                    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5">
                      {run.specialty_key ? (
                        <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-foreground">
                          {run.specialty_key}
                        </span>
                      ) : null}
                      {run.project_key ? (
                        <span className="font-mono">
                          {run.project_key}
                          {run.is_generic_plan ? ' · 通用' : ''}
                        </span>
                      ) : run.is_generic_plan ? (
                        <span>通用方案</span>
                      ) : null}
                      {hasRootLink ? (
                        inRouter ? (
                          <Link
                            to={`/execution/plan-runs/${run.root_plan_run_id}`}
                            data-testid={`device-recent-run-root-link-${run.plan_run_id}`}
                            className="inline-flex items-center gap-0.5 font-mono text-primary hover:underline"
                            title={`所属根任务 #${run.root_plan_run_id}（${run.chain_role}）`}
                          >
                            <GitBranch className="h-3 w-3" />
                            根 #{run.root_plan_run_id}
                          </Link>
                        ) : (
                          <span className="font-mono">根 #{run.root_plan_run_id}</span>
                        )
                      ) : null}
                      {run.build_version ? (
                        <span
                          className="max-w-[160px] truncate font-mono"
                          title={run.build_version}
                        >
                          {run.build_version}
                        </span>
                      ) : null}
                      <span className="font-mono">{formatLocalDateTime(run.started_at)}</span>
                    </div>

                    {inRouter ? (
                      <div className="flex shrink-0 items-center gap-2">
                        <Link
                          to={`/execution/plan-runs/${run.plan_run_id}/logs?q=${encodeURIComponent(deviceSerial)}`}
                          data-testid={`device-recent-run-logs-link-${run.plan_run_id}`}
                          className="inline-flex items-center gap-0.5 hover:text-foreground hover:underline"
                        >
                          <ScrollText className="h-3 w-3" />
                          日志
                        </Link>
                        {run.job_id != null ? (
                          <Link
                            to={`/jobs/${run.job_id}/report?planRun=${run.plan_run_id}`}
                            data-testid={`device-recent-run-report-link-${run.plan_run_id}`}
                            className="inline-flex items-center gap-0.5 hover:text-foreground hover:underline"
                          >
                            <FileText className="h-3 w-3" />
                            报告
                          </Link>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </section>
  );
}
