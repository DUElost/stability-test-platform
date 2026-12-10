import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useNavigate } from 'react-router-dom';
import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  BarChart3,
  Clock,
  FolderKanban,
  GitBranch,
  Play,
  Server,
  ShieldAlert,
  Smartphone,
  Zap,
} from 'lucide-react';
import { DashboardStatCard } from '@/components/dashboard/DashboardStatCard';
import { PageContainer, PageHeader } from '@/components/layout';
import { ProjectKeyBadge } from '@/components/project/ProjectFilterSelect';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { InlineEmpty } from '@/components/ui/empty-state';
import { InlineError } from '@/components/ui/error-state';
import { Skeleton } from '@/components/ui/skeleton';
import { StatusBadge } from '@/components/ui/status-badge';
import { DASHBOARD_SUBSCRIPTION } from '@/config';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { ENTITY_STATUS_COLORS } from '@/design-system/colors';
import { ALERT_BOX, KPI_TONE, LAYOUT, STAT, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { useRealtimeDashboard } from '@/hooks/useRealtimeDashboard';
import { cn } from '@/lib/utils';
import {
  buildPlanRunListTreeRows,
  formatListChainRoleLabel,
  type PlanRunListTreeRow,
} from '@/pages/execution/planRunListTree';
import { api, loadErrorCopy } from '@/utils/api';
import type { PlanRunListStatusFilter } from '@/utils/api/planRuns';
import { projectKeys } from '@/utils/api/queryKeys';
import { formatLocalDateTime, formatTimeFromDate } from '@/utils/format';

const ACTIVE_RUN_STATUSES: PlanRunListStatusFilter[] = [
  'RUNNING',
  'QUEUED',
  'PRECHECK',
  'finishing',
];

const ACTIVE_PROJECTS_LIMIT = 6;

function treeCardDeviceTotal(row: PlanRunListTreeRow): number {
  if (row.kind === 'orphan_child') {
    return row.run.device_count ?? 0;
  }
  return (
    (row.run.device_count ?? 0) +
    row.children.reduce((sum, child) => sum + (child.run.device_count ?? 0), 0)
  );
}

export default function Dashboard() {
  const navigate = useNavigate();

  const {
    data: summary,
    isLoading: summaryLoading,
    error: summaryError,
    dataUpdatedAt: summaryUpdatedAt,
    refetch: refetchSummary,
  } = useQuery({
    queryKey: ['dashboard-summary'],
    queryFn: () => api.stats.dashboardSummary(),
    refetchInterval: 60_000,
  });

  // WS 订阅仍需保留（实时事件驱动失效），但「更新于」跟随 summary 实际落库时刻（#498 D1）。
  useRealtimeDashboard(DASHBOARD_SUBSCRIPTION);

  const activeRunsQ = useQuery({
    queryKey: ['plan-runs-list', 'dashboard-active'],
    queryFn: () =>
      api.planRuns.listPage({
        skip: 0,
        limit: 50,
        status: ACTIVE_RUN_STATUSES,
      }),
    refetchInterval: 30_000,
  });

  const projectsQ = useQuery({
    queryKey: projectKeys.active(),
    queryFn: () => api.projects.listActive(),
    refetchInterval: 60_000,
  });

  const {
    data: resultsSummary,
    isLoading: riskLoading,
    error: riskError,
    refetch: refetchRisk,
  } = useQuery({
    queryKey: ['results-summary', { projectKey: null, limit: 30 }],
    queryFn: () => api.results.summary(30),
    refetchInterval: 60_000,
  });

  // #2364 / #2447：风险统计错误分类与 404 非重试口径
  const riskErrorCopy = loadErrorCopy(riskError, {
    notFound: '接口不存在（前端与后端版本不一致？）',
  });

  const activeTreeRows = useMemo(
    () => buildPlanRunListTreeRows(activeRunsQ.data?.items ?? []),
    [activeRunsQ.data?.items],
  );

  const topActiveProjects = useMemo(() => {
    const items = projectsQ.data ?? [];
    return [...items]
      .sort(
        (a, b) =>
          b.running_run_count - a.running_run_count ||
          b.device_count - a.device_count ||
          a.display_name.localeCompare(b.display_name),
      )
      .slice(0, ACTIVE_PROJECTS_LIMIT);
  }, [projectsQ.data]);

  const hostStats = summary?.hosts;
  const deviceStats = summary?.devices;
  const alerts = summary?.alerts;
  const alertsCount = alerts?.total ?? 0;
  const sRiskCount = resultsSummary?.risk_distribution?.s ?? 0;
  const aRiskCount = resultsSummary?.risk_distribution?.a ?? 0;

  const hasHostAnomaly = Boolean(hostStats && (hostStats.degraded > 0 || hostStats.offline > 0));
  const hasDeviceAlert = Boolean(
    alerts && (alerts.error > 0 || alerts.low_battery > 0 || alerts.high_temp > 0),
  );
  const hasSRisk = Boolean(resultsSummary && sRiskCount > 0);
  const hasRiskError = Boolean(riskError);
  const showAnomalySection = hasHostAnomaly || hasDeviceAlert || hasSRisk || hasRiskError;

  const activeRunsTotal = activeRunsQ.data?.total ?? activeRunsQ.data?.items.length ?? 0;
  const activeRunsTruncated =
    !activeRunsQ.isLoading &&
    !activeRunsQ.isError &&
    activeRunsTotal > (activeRunsQ.data?.items.length ?? 0);

  if (summaryError && !summary) {
    return (
      <PageContainer width="wide" className={LAYOUT.pageGap}>
        <PageHeader
          title={ENTITY_LABELS.dashboard}
          subtitle="聚焦在跑专项任务树与需立即处理的异常；历史统计已迁至结果与问题"
        />
        <InlineError
          message="数据加载失败，请检查后端服务连接。"
          onRetry={() => void refetchSummary()}
        />
      </PageContainer>
    );
  }

  return (
    <PageContainer width="wide" className={LAYOUT.pageGap}>
      <PageHeader
        title={ENTITY_LABELS.dashboard}
        subtitle="聚焦在跑专项任务树与需立即处理的异常；历史统计已迁至「结果与问题」"
        action={
          <div className="flex flex-wrap items-center gap-2">
            <span
              className={cn('hidden items-center gap-1 text-xs sm:inline-flex', TEXT.caption)}
              data-testid="dashboard-updated-at"
            >
              <Clock size={12} aria-hidden />
              更新于 {formatTimeFromDate(summaryUpdatedAt ? new Date(summaryUpdatedAt) : null)}
            </span>
            <Button
              variant="outline"
              size="sm"
              onClick={() => navigate('/projects')}
            >
              {ENTITY_LABELS.project}
            </Button>
            <Button
              size="sm"
              onClick={() => navigate('/execution/plan-execute')}
            >
              <Play className="mr-1.5 h-3.5 w-3.5" />
              {ENTITY_LABELS.planExecute}
            </Button>
          </div>
        }
      />

      {/* 异常置顶条：仅存在异常信号或加载故障时显示，常态零噪音 */}
      {showAnomalySection && (
        <section
          aria-label="需立即处理的异常"
          data-testid="dashboard-anomaly-banner"
          className="space-y-2"
        >
          {hasDeviceAlert && alerts && (
            <div
              className={cn(
                'flex flex-wrap items-center justify-between gap-3 rounded-lg px-3.5 py-2.5 text-xs',
                alerts.error > 0 ? ALERT_BOX.destructive : ALERT_BOX.warning,
              )}
              data-testid="dashboard-alert-devices"
            >
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                <span className="inline-flex items-center gap-1.5 font-medium">
                  <AlertCircle className="h-4 w-4 shrink-0" />
                  设备异常告警（{alertsCount}）
                </span>
                {alerts.error > 0 && <span>错误设备 {alerts.error} 台</span>}
                {alerts.low_battery > 0 && <span>低电量 {alerts.low_battery} 台</span>}
                {alerts.high_temp > 0 && <span>高温 {alerts.high_temp} 台</span>}
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <Link
                  to="/devices"
                  className="font-medium underline underline-offset-2 hover:opacity-80"
                >
                  查看物理设备
                </Link>
                <Link
                  to="/notifications"
                  className="font-medium underline underline-offset-2 hover:opacity-80"
                >
                  告警通知
                </Link>
              </div>
            </div>
          )}

          {hasHostAnomaly && hostStats && (
            <div
              className={cn(
                'flex flex-wrap items-center justify-between gap-3 rounded-lg px-3.5 py-2.5 text-xs',
                hostStats.degraded > 0 ? ALERT_BOX.warning : ALERT_BOX.info,
              )}
              data-testid="dashboard-alert-hosts"
            >
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                <span className="inline-flex items-center gap-1.5 font-medium">
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  主机异常状态
                </span>
                {hostStats.degraded > 0 && <span>降级主机 {hostStats.degraded} 台</span>}
                {hostStats.offline > 0 && <span>离线主机 {hostStats.offline} 台</span>}
              </div>
              <Link
                to="/hosts"
                className="shrink-0 font-medium underline underline-offset-2 hover:opacity-80"
              >
                前往主机集群
              </Link>
            </div>
          )}

          {hasSRisk && (
            <div
              className={cn(
                'flex flex-wrap items-center justify-between gap-3 rounded-lg px-3.5 py-2.5 text-xs',
                ALERT_BOX.destructive,
              )}
              data-testid="dashboard-alert-s-risk"
            >
              <span className="inline-flex items-center gap-1.5 font-medium">
                <ShieldAlert className="h-4 w-4 shrink-0" />
                近期存在 {sRiskCount} 次 S 级致命风险运行
                {aRiskCount > 0 ? `（另有 A 级 ${aRiskCount} 次）` : ''}
              </span>
              <Link
                to="/issue-tracker?tab=overview"
                className="shrink-0 font-medium underline underline-offset-2 hover:opacity-80"
              >
                查看结果与问题
              </Link>
            </div>
          )}

          {riskError && !resultsSummary ? (
            <div data-testid="dashboard-risk-error">
              <InlineError
                message={`风险分布加载失败：${riskErrorCopy.description}`}
                onRetry={riskErrorCopy.retryable ? () => void refetchRisk() : undefined}
              />
            </div>
          ) : riskError && resultsSummary ? (
            <p
              className={cn('text-xs', TEXT.caption)}
              data-testid="dashboard-risk-stale-note"
            >
              风险分布最近一次刷新失败：{riskErrorCopy.description}（下方为上次成功的数据）
            </p>
          ) : null}
        </section>
      )}

      {/* 4 项紧凑 KPI：错误态绝不渲染 0 */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4" data-testid="dashboard-kpi-grid">
        <DashboardStatCard
          label="在跑专项任务"
          value={activeRunsQ.isError ? '—' : activeTreeRows.length}
          suffix={
            activeRunsQ.isLoading
              ? undefined
              : activeRunsQ.isError
                ? '加载失败'
                : `${activeRunsTotal} 个活跃节点`
          }
          loading={activeRunsQ.isLoading}
          valueClassName={cn(
            STAT.value,
            !activeRunsQ.isError && activeTreeRows.length > 0
              ? ENTITY_STATUS_COLORS.execution.running
              : undefined,
          )}
          icon={<Zap className={ENTITY_STATUS_COLORS.execution.running} />}
          iconWellClassName={STAT.iconWellPrimary}
          onClick={() => navigate('/execution/plan-runs')}
          ariaLabel="查看全部专项任务"
        />

        <DashboardStatCard
          label="物理设备"
          value={deviceStats ? deviceStats.testing : '—'}
          suffix={
            summaryLoading || !deviceStats
              ? undefined
              : `测试中 · 空闲 ${deviceStats.idle} / 共 ${deviceStats.total}`
          }
          loading={summaryLoading}
          icon={<Smartphone className={ENTITY_STATUS_COLORS.device.idle} />}
          iconWellClassName={STAT.iconWellSuccess}
          onClick={() => navigate('/devices')}
          ariaLabel="查看物理设备列表"
        />

        <DashboardStatCard
          label="近期 S 级风险"
          value={riskError && !resultsSummary ? '—' : sRiskCount}
          suffix={
            riskLoading
              ? undefined
              : riskError && !resultsSummary
                ? '加载失败'
                : `A 级 ${aRiskCount} · 告警 ${alertsCount}`
          }
          loading={riskLoading}
          valueClassName={cn(
            STAT.value,
            !riskError && sRiskCount > 0 ? KPI_TONE.destructive.value : undefined,
          )}
          icon={
            <ShieldAlert
              className={
                sRiskCount > 0 ? ENTITY_STATUS_COLORS.alert.high : ENTITY_STATUS_COLORS.alert.none
              }
            />
          }
          iconWellClassName={
            sRiskCount > 0 ? STAT.iconWellDestructive : STAT.iconWellMuted
          }
          onClick={() => navigate('/issue-tracker?tab=overview')}
          ariaLabel="查看结果与问题"
        />

        <DashboardStatCard
          label="主机集群"
          value={hostStats ? `${hostStats.online}/${hostStats.total}` : '—'}
          suffix={
            summaryLoading || !hostStats
              ? undefined
              : `在线 ${(hostStats.online_rate * 100).toFixed(1)}%${
                  hostStats.degraded > 0 ? ` · 降级 ${hostStats.degraded}` : ''
                }`
          }
          loading={summaryLoading}
          icon={<Server />}
          iconWellClassName={
            hostStats && hostStats.degraded > 0
              ? 'bg-warning/10 text-warning'
              : STAT.iconWellMuted
          }
          onClick={() => navigate('/hosts')}
          ariaLabel="查看主机集群列表"
        />
      </div>

      {/* 主区块 1：正在运行的专项任务（按根任务树聚合） */}
      <Card data-testid="dashboard-active-trees">
        <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
          <div className="flex items-center gap-2 min-w-0">
            <GitBranch className="h-4 w-4 shrink-0 text-primary" />
            <CardTitle className="text-sm font-semibold">
              正在运行的专项任务（根任务树）
            </CardTitle>
            {!activeRunsQ.isLoading && !activeRunsQ.isError && (
              <Badge variant="outline" className="font-mono text-[11px]">
                {activeTreeRows.length}
              </Badge>
            )}
          </div>
          <Button
            variant="ghost"
            size="sm"
            className="h-7 shrink-0 px-2 text-xs"
            onClick={() => navigate('/execution/plan-runs')}
          >
            全部专项任务
            <ArrowRight className="ml-1 h-3.5 w-3.5" />
          </Button>
        </CardHeader>
        <CardContent className="space-y-3 pt-0">
          {activeRunsQ.isLoading ? (
            <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
              <Skeleton className="h-28 w-full" />
              <Skeleton className="h-28 w-full" />
            </div>
          ) : activeRunsQ.isError ? (
            <InlineError
              message="在跑专项任务加载失败，请稍后重试。"
              onRetry={() => void activeRunsQ.refetch()}
            />
          ) : activeTreeRows.length === 0 ? (
            <InlineEmpty bordered>
              <div className="flex flex-col items-center gap-2 sm:flex-row sm:justify-center">
                <span>当前无进行中的专项任务</span>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => navigate('/execution/plan-execute')}
                >
                  <Play className="mr-1.5 h-3.5 w-3.5" />
                  发起测试
                </Button>
              </div>
            </InlineEmpty>
          ) : (
            <>
              <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                {activeTreeRows.map((row) => {
                  const run = row.run;
                  const targetRootId =
                    row.kind === 'orphan_child' ? row.effectiveRootId : run.id;
                  const totalDevices = treeCardDeviceTotal(row);
                  const displayStatus = run.ui_status || run.status;

                  return (
                    <div
                      key={row.kind === 'orphan_child' ? `orphan-${run.id}` : `root-${run.id}`}
                      role="button"
                      tabIndex={0}
                      data-testid={`dashboard-tree-card-${run.id}`}
                      onClick={() => navigate(`/execution/plan-runs/${targetRootId}`)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault();
                          navigate(`/execution/plan-runs/${targetRootId}`);
                        }
                      }}
                      className="flex cursor-pointer flex-col gap-2.5 rounded-lg border border-border p-3.5 transition-colors hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                          <span className="font-mono text-xs font-semibold text-foreground">
                            #{run.id}
                          </span>
                          <ProjectKeyBadge projectKey={run.project_key} />
                          {row.kind === 'orphan_child' && (
                            <span
                              className={cn(
                                'rounded px-1.5 py-0.5 text-[11px] whitespace-nowrap',
                                STATUS_CHIP.muted,
                              )}
                            >
                              根任务 #{row.effectiveRootId}
                            </span>
                          )}
                        </div>
                        <StatusBadge
                          kind="plan-run"
                          status={displayStatus}
                          size="sm"
                          className="shrink-0"
                        />
                      </div>

                      <div className="min-w-0">
                        <p className={cn('truncate text-sm font-medium', TEXT.heading)}>
                          {run.plan_name || `测试方案 #${run.plan_id}`}
                        </p>
                        <p className={cn('mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs', TEXT.caption)}>
                          <span>{totalDevices} 台设备</span>
                          <span>开始于 {formatLocalDateTime(run.started_at)}</span>
                          {run.triggered_by && <span>触发者 {run.triggered_by}</span>}
                        </p>
                      </div>

                      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-2 text-xs">
                        <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                          {row.kind === 'root' && row.children.length > 0 ? (
                            <>
                              <span className={cn('font-medium', TEXT.subtitle)}>
                                +{row.children.length} 个子任务
                              </span>
                              {row.children.slice(0, 3).map(({ run: child }) => {
                                const roleLabel = formatListChainRoleLabel(child.chain_role, true);
                                return (
                                  <span
                                    key={child.id}
                                    className={cn(
                                      'rounded px-1.5 py-0.5 font-mono text-[11px] whitespace-nowrap',
                                      STATUS_CHIP.muted,
                                    )}
                                  >
                                    {roleLabel ? `${roleLabel} ` : ''}#{child.id}
                                  </span>
                                );
                              })}
                              {row.children.length > 3 && (
                                <span className={TEXT.caption}>
                                  等 {row.children.length} 项
                                </span>
                              )}
                            </>
                          ) : row.kind === 'orphan_child' ? (
                            <span className={TEXT.caption}>
                              {formatListChainRoleLabel(run.chain_role, true) ?? '子任务'} · 点击进入整树监控
                            </span>
                          ) : (
                            <span className={TEXT.caption}>单根任务运行中</span>
                          )}
                        </div>
                        <span className="inline-flex shrink-0 items-center font-medium text-primary">
                          进入监控
                          <ArrowRight className="ml-1 h-3 w-3" />
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>

              {activeRunsTruncated && (
                <p className={cn('text-xs', TEXT.caption)}>
                  已展示最近 {activeRunsQ.data?.items.length ?? 0} 个活跃节点（共 {activeRunsTotal} 个），
                  <Link
                    to="/execution/plan-runs"
                    className="ml-1 underline underline-offset-2 hover:text-foreground"
                  >
                    前往专项任务页查看全量
                  </Link>
                </p>
              )}
            </>
          )}
        </CardContent>
      </Card>

      {/* 主区块 2：活跃项目速览 */}
      <Card data-testid="dashboard-active-projects">
        <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
          <div className="flex items-center gap-2 min-w-0">
            <FolderKanban className="h-4 w-4 shrink-0 text-muted-foreground" />
            <CardTitle className="text-sm font-semibold">活跃项目速览</CardTitle>
            {!projectsQ.isLoading && !projectsQ.isError && projectsQ.data && (
              <Badge variant="outline" className="font-mono text-[11px]">
                {projectsQ.data.length}
              </Badge>
            )}
          </div>
          <Button
            variant="ghost"
            size="sm"
            className="h-7 shrink-0 px-2 text-xs"
            onClick={() => navigate('/projects')}
          >
            全部项目
            <ArrowRight className="ml-1 h-3.5 w-3.5" />
          </Button>
        </CardHeader>
        <CardContent className="pt-0">
          {projectsQ.isLoading ? (
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
              <Skeleton className="h-24 w-full" />
              <Skeleton className="h-24 w-full" />
              <Skeleton className="h-24 w-full" />
            </div>
          ) : projectsQ.isError ? (
            <InlineError
              message="活跃项目列表加载失败，请稍后重试。"
              onRetry={() => void projectsQ.refetch()}
            />
          ) : topActiveProjects.length === 0 ? (
            <InlineEmpty bordered>
              暂无在用测试项目 ·{' '}
              <Link
                to="/projects"
                className="underline underline-offset-2 hover:text-foreground"
              >
                前往项目管理创建
              </Link>
            </InlineEmpty>
          ) : (
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
              {topActiveProjects.map((project) => (
                <div
                  key={project.project_key}
                  role="button"
                  tabIndex={0}
                  data-testid={`dashboard-project-card-${project.project_key}`}
                  onClick={() => navigate(`/projects/${project.project_key}`)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      navigate(`/projects/${project.project_key}`);
                    }
                  }}
                  className="flex cursor-pointer flex-col gap-2 rounded-lg border border-border p-3.5 transition-colors hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className={cn('truncate text-sm font-medium', TEXT.heading)}>
                        {project.display_name}
                      </p>
                      <p className={cn('truncate font-mono text-xs', TEXT.caption)}>
                        {project.project_key}
                        {project.customer ? ` · ${project.customer}` : ''}
                      </p>
                    </div>
                    {project.running_run_count > 0 ? (
                      <Badge variant="success" className="shrink-0 text-[11px] font-normal">
                        {project.running_run_count} 在跑
                      </Badge>
                    ) : (
                      <Badge variant="outline" className="shrink-0 text-[11px] font-normal">
                        空闲
                      </Badge>
                    )}
                  </div>
                  <div className={cn('flex items-center justify-between gap-2 text-xs', TEXT.subtitle)}>
                    <span>{project.device_count} 台设备</span>
                    <span className="truncate font-mono text-[11px]">
                      {(project.platforms ?? []).length > 0
                        ? project.platforms.join(' / ')
                        : '未上报平台'}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      {/* 历史统计图表迁移指引 */}
      <Card data-testid="dashboard-analytics-link">
        <CardContent className="flex flex-wrap items-center justify-between gap-3 py-3">
          <div className="flex items-center gap-2 text-xs">
            <BarChart3 className="h-4 w-4 shrink-0 text-muted-foreground" />
            <span className={TEXT.subtitle}>
              24h 活动趋势、30d 失败设备/通过率趋势与节点/方案失败率排行已迁移至「{ENTITY_LABELS.issueTracker} · {ENTITY_LABELS.resultsOverview}」。
            </span>
          </div>
          <Button
            variant="outline"
            size="sm"
            onClick={() => navigate('/issue-tracker?tab=overview')}
          >
            查看历史趋势
            <ArrowRight className="ml-1.5 h-3.5 w-3.5" />
          </Button>
        </CardContent>
      </Card>
    </PageContainer>
  );
}
