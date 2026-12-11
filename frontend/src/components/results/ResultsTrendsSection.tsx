import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  Activity,
  AlertTriangle,
  BarChart3,
  Server,
  ShieldAlert,
  Smartphone,
  TrendingUp,
} from 'lucide-react';
import {
  ActivityChart,
  CompletionTrendChart,
  DeviceStatusChart,
  HostFailureRateChart,
  HostResourceChart,
  PlanFailedDevicesChart,
  PlanRunFailedDeviceTrendChart,
  PlanRunPassRateTrendChart,
} from '@/components/charts';
import { Card, CardHeader, CardTitle } from '@/components/ui/card';
import { InlineError } from '@/components/ui/error-state';
import { Skeleton } from '@/components/ui/skeleton';
import { CHART_SECTION, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { api } from '@/utils/api';

export interface ResultsTrendsSectionProps {
  /** 当前页面是否启用了项目筛选——`/stats/*` 为全站历史口径，按需展示口径提示。 */
  projectKey?: string;
  className?: string;
}

/**
 * B20 W3-U1：从原首页报表墙整体迁入「结果与问题 · 结果概览」的历史趋势与排行图区。
 *
 * 每张卡片独立承载 loading / error 状态，查询报错时渲染 `InlineError`，不以 `0` 伪装空数据。
 */
export function ResultsTrendsSection({
  projectKey,
  className,
}: ResultsTrendsSectionProps) {
  const {
    data: summary,
    isLoading: summaryLoading,
    error: summaryError,
    refetch: refetchSummary,
  } = useQuery({
    queryKey: ['dashboard-summary'],
    queryFn: () => api.stats.dashboardSummary(),
    refetchInterval: 60_000,
  });

  const {
    data: activityData,
    isLoading: activityLoading,
    error: activityError,
    refetch: refetchActivity,
  } = useQuery({
    queryKey: ['stats-activity'],
    queryFn: () => api.stats.activity(24),
    refetchInterval: 60_000,
  });

  const {
    data: trendData,
    isLoading: trendLoading,
    error: trendError,
    refetch: refetchTrend,
  } = useQuery({
    queryKey: ['stats-completion-trend'],
    queryFn: () => api.stats.completionTrend(7),
    refetchInterval: 60_000,
  });

  const {
    data: hostFailureData,
    isLoading: hostFailureLoading,
    error: hostFailureError,
    refetch: refetchHostFailure,
  } = useQuery({
    queryKey: ['stats-host-failure-rate'],
    queryFn: () => api.stats.hostFailureRate(30, 10),
    refetchInterval: 60_000,
  });

  const {
    data: planFailedData,
    isLoading: planFailedLoading,
    error: planFailedError,
    refetch: refetchPlanFailed,
  } = useQuery({
    queryKey: ['stats-plan-failed-devices'],
    queryFn: () => api.stats.planFailedDevices(30, 10),
    refetchInterval: 60_000,
  });

  const {
    data: failedTrendData,
    isLoading: failedTrendLoading,
    error: failedTrendError,
    refetch: refetchFailedTrend,
  } = useQuery({
    queryKey: ['stats-plan-run-failed-device-trend'],
    queryFn: () => api.stats.planRunFailedDeviceTrend(30),
    refetchInterval: 60_000,
  });

  // ADR-0048 v1.1（#2982）：通过率趋势回归纯展示位，与失败设备数趋势双口径并存
  const {
    data: passRateTrendData,
    isLoading: passRateTrendLoading,
    error: passRateTrendError,
    refetch: refetchPassRateTrend,
  } = useQuery({
    queryKey: ['stats-plan-run-pass-rate-trend'],
    queryFn: () => api.stats.planRunPassRateTrend(30),
    refetchInterval: 60_000,
  });

  const deviceStatusData = useMemo(() => {
    const d = summary?.devices;
    if (!d) return null;
    return {
      idle: d.idle,
      testing: d.testing,
      offline: d.offline,
      error: d.error,
    };
  }, [summary?.devices]);

  const hostResourceData = useMemo(
    () =>
      (summary?.host_resources ?? []).map((h) => ({
        ip: h.ip,
        cpu_load: h.cpu_load,
        ram_usage: h.ram_usage,
        disk_usage: h.disk_usage,
      })),
    [summary?.host_resources],
  );

  return (
    <section
      aria-label="历史趋势与排行"
      data-testid="results-trends-section"
      className={cn('space-y-4', className)}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <BarChart3 size={16} className={CHART_SECTION.icon} />
          <h3 className={cn(CHART_SECTION.title, 'text-base tracking-[-0.02em]')}>
            历史趋势与排行
          </h3>
        </div>
        {projectKey ? (
          <span className={cn('text-xs', TEXT.caption)}>
            下方趋势与资源图按全站统计窗口聚合（不受项目 {projectKey} 筛选）
          </span>
        ) : null}
      </div>

      <div className="grid grid-cols-1 gap-4">
        <Card className="p-4">
          <CardHeader className="px-0 pt-0 pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <Activity size={14} className={CHART_SECTION.icon} />
              任务活动趋势 (24h)
            </CardTitle>
          </CardHeader>
          {activityError ? (
            <InlineError
              message="任务活动趋势加载失败"
              onRetry={() => void refetchActivity()}
            />
          ) : activityLoading ? (
            <Skeleton className="h-[220px] w-full" />
          ) : (
            <ActivityChart data={activityData?.points ?? []} />
          )}
        </Card>

        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <div>
            {failedTrendError ? (
              <Card className="p-4">
                <CardHeader className="px-0 pt-0 pb-3">
                  <CardTitle className="flex items-center gap-2 text-sm font-medium">
                    <TrendingUp size={14} className={CHART_SECTION.icon} />
                    失败设备数趋势 (30d)
                  </CardTitle>
                </CardHeader>
                <InlineError
                  message="失败设备数趋势加载失败"
                  onRetry={() => void refetchFailedTrend()}
                />
              </Card>
            ) : (
              <PlanRunFailedDeviceTrendChart
                data={failedTrendData?.points ?? []}
                isLoading={failedTrendLoading}
              />
            )}
          </div>
          <div>
            {passRateTrendError ? (
              <Card className="p-4">
                <CardHeader className="px-0 pt-0 pb-3">
                  <CardTitle className="flex items-center gap-2 text-sm font-medium">
                    <TrendingUp size={14} className={CHART_SECTION.icon} />
                    运行通过率趋势 (30d)
                  </CardTitle>
                </CardHeader>
                <InlineError
                  message="运行通过率趋势加载失败"
                  onRetry={() => void refetchPassRateTrend()}
                />
              </Card>
            ) : (
              <PlanRunPassRateTrendChart
                data={passRateTrendData?.points ?? []}
                isLoading={passRateTrendLoading}
              />
            )}
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <Card className="p-4">
          <CardHeader className="px-0 pt-0 pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <TrendingUp size={14} className={CHART_SECTION.icon} />
              完成趋势 (7d)
            </CardTitle>
          </CardHeader>
          {trendError ? (
            <InlineError
              message="完成趋势加载失败"
              onRetry={() => void refetchTrend()}
            />
          ) : trendLoading ? (
            <Skeleton className="h-[200px] w-full" />
          ) : (
            <CompletionTrendChart data={trendData?.points ?? []} />
          )}
        </Card>

        {hostFailureError ? (
          <Card className="p-4">
            <CardHeader className="px-0 pt-0 pb-3">
              <CardTitle className="flex items-center gap-2 text-sm font-medium">
                <AlertTriangle size={14} className={CHART_SECTION.icon} />
                节点失败率排行 (30d)
              </CardTitle>
            </CardHeader>
            <InlineError
              message="主机故障率加载失败"
              onRetry={() => void refetchHostFailure()}
            />
          </Card>
        ) : (
          <HostFailureRateChart
            data={hostFailureData?.items ?? []}
            isLoading={hostFailureLoading}
          />
        )}

        {planFailedError ? (
          <Card className="p-4">
            <CardHeader className="px-0 pt-0 pb-3">
              <CardTitle className="flex items-center gap-2 text-sm font-medium">
                <ShieldAlert size={14} className={CHART_SECTION.icon} />
                方案失败设备数排行 (30d)
              </CardTitle>
            </CardHeader>
            <InlineError
              message="失败设备数排行加载失败"
              onRetry={() => void refetchPlanFailed()}
            />
          </Card>
        ) : (
          <PlanFailedDevicesChart
            data={planFailedData?.items ?? []}
            isLoading={planFailedLoading}
          />
        )}

        <Card className="p-4">
          <CardHeader className="px-0 pt-0 pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <Smartphone size={14} className={CHART_SECTION.icon} />
              设备状态分布
            </CardTitle>
          </CardHeader>
          {summaryError && !deviceStatusData ? (
            <InlineError
              message="设备状态分布加载失败"
              onRetry={() => void refetchSummary()}
            />
          ) : summaryLoading || !deviceStatusData ? (
            <Skeleton className="h-[200px] w-full" />
          ) : (
            <DeviceStatusChart data={deviceStatusData} />
          )}
        </Card>

        <Card className="p-4 md:col-span-2">
          <CardHeader className="px-0 pt-0 pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <Server size={14} className={CHART_SECTION.icon} />
              主机资源负载
            </CardTitle>
          </CardHeader>
          {summaryError && !summary ? (
            <InlineError
              message="主机资源负载加载失败"
              onRetry={() => void refetchSummary()}
            />
          ) : summaryLoading ? (
            <Skeleton className="h-[200px] w-full" />
          ) : (
            <HostResourceChart hosts={hostResourceData} />
          )}
        </Card>
      </div>
    </section>
  );
}
