import { useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Archive,
  ArchiveRestore,
  ArrowLeft,
  ArrowRight,
  Link2,
  Pencil,
  Play,
  SlidersHorizontal,
  Smartphone,
  TicketCheck,
  X,
} from 'lucide-react';
import { PageContainer, PageHeader } from '@/components/layout';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { InlineEmpty } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import { Skeleton } from '@/components/ui/skeleton';
import { StateTabs } from '@/components/ui/state-tabs';
import { StatusBadge } from '@/components/ui/status-badge';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { LAYOUT, TEXT } from '@/design-system/tokens';
import { useAuthSession } from '@/hooks/useAuthSession';
import { useConfirm } from '@/hooks/useConfirm';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useBackTarget } from '@/hooks/useListBackNavigation';
import { useToast } from '@/hooks/useToast';
import { useUrlFilterParams } from '@/hooks/useUrlFilterState';
import { cn } from '@/lib/utils';
import { api, toApiError } from '@/utils/api';
import { projectKeys } from '@/utils/api/queryKeys';
import type { ProjectMatchType, ProjectUpdateInput } from '@/utils/api/types';
import EditProjectDialog from './components/EditProjectDialog';
import { ProjectCoverageMatrixTab } from './components/ProjectCoverageMatrixTab';
import { ProjectPlansAndRunsTab } from './components/ProjectPlansAndRunsTab';
import { FACET_FIELD_ENTRIES } from './facetFields';
import { coverageSummary } from './inventoryDisplay';
import {
  LOG_PROFILE_FIELD_SPECS,
  formatLogProfileValue,
  normalizeLogProfile,
} from './logProfileFields';

// v2.5 D12：JIRA 键宽松规范（大写字母开头的字母数字/连字符）——生产含中文键标「未验证」
const JIRA_KEY_RE = /^[A-Z][A-Z0-9-]*$/;

/** 卡内列表的预览条数上限：超过它的项目改由卡脚提示 + 引导到全量页面（#3134）。 */
const CARD_PREVIEW_LIMIT = 20;

type ProjectDetailTabKey = 'matrix' | 'plans' | 'devices' | 'config';

const VALID_DETAIL_TABS: ReadonlySet<string> = new Set([
  'matrix',
  'plans',
  'devices',
  'config',
]);

function resolveDetailTab(raw: string): ProjectDetailTabKey {
  return VALID_DETAIL_TABS.has(raw) ? (raw as ProjectDetailTabKey) : 'matrix';
}

/** #3134：卡内列表被预览上限截断时的卡脚说明——说清总数与上限，并给出全量入口。 */
function TruncationNote({
  count,
  unit,
  to,
  label,
}: {
  count: number;
  unit: string;
  to: string;
  label: string;
}) {
  return (
    <p className={cn('mt-2 border-t border-border pt-2 text-xs', TEXT.subtitle)}>
      共 {count} {unit}，此处最多显示 {CARD_PREVIEW_LIMIT} {unit}。
      <Link to={to} className="ml-1 underline underline-offset-2 hover:text-foreground">
        {label}
      </Link>
    </p>
  );
}

/** #1708：rename 已生效、字段 update 失败——携带新 key 供 onError 跳转，页面不停留在失效 URL。 */
class PartialSaveError extends Error {
  constructor(
    readonly renamedTo: string,
    readonly cause: unknown,
  ) {
    super('字段保存失败');
    this.name = 'PartialSaveError';
  }
}

export default function ProjectDetailPage() {
  const { projectKey = '' } = useParams<{ projectKey: string }>();
  const navigate = useNavigate();
  const backTarget = useBackTarget('/projects');
  useDocumentTitle(`项目 ${projectKey}`);

  const { getString, updateParams } = useUrlFilterParams();
  const tab = resolveDetailTab(getString('tab', 'matrix'));
  const setTab = (next: ProjectDetailTabKey) => {
    updateParams({ tab: next === 'matrix' ? undefined : next });
  };

  const detailQ = useQuery({
    queryKey: projectKeys.detail(projectKey),
    queryFn: () => api.projects.get(projectKey),
  });

  const matrixQ = useQuery({
    queryKey: projectKeys.matrix(projectKey, 20),
    queryFn: () => api.projects.matrix(projectKey, 20),
    enabled: Boolean(detailQ.data) && tab === 'matrix',
  });

  // ADR-0029 P2：项目级风险趋势（按天 S/A/B，run 级 DLE 权威聚合）
  const riskTrendQ = useQuery({
    queryKey: ['project-risk-trend', projectKey],
    queryFn: () => api.results.riskTrend(projectKey, 30),
    enabled: Boolean(detailQ.data) && tab === 'matrix',
  });

  // #3194：保留整个分页响应——截断判据要用过滤后 total（items 会把 legacy 计划算丢）
  const plansQ = useQuery({
    queryKey: projectKeys.plansOf(projectKey),
    queryFn: () => api.plans.list(0, CARD_PREVIEW_LIMIT, projectKey),
    enabled: Boolean(detailQ.data) && tab === 'plans',
  });

  const runsQ = useQuery({
    queryKey: ['plan-runs-list', 'project-detail', projectKey],
    queryFn: () => api.planRuns.listPage({ skip: 0, limit: 20, projectKey }),
    enabled: Boolean(detailQ.data) && tab === 'plans',
  });

  const devicesQ = useQuery({
    queryKey: projectKeys.devicesOf(projectKey),
    queryFn: () => api.devices.list(0, CARD_PREVIEW_LIMIT, undefined, undefined, projectKey),
    enabled: Boolean(detailQ.data) && tab === 'devices',
  });

  const modelsQ = useQuery({
    queryKey: projectKeys.modelsOf(projectKey),
    queryFn: () => api.projects.modelsOf(projectKey),
    enabled: Boolean(detailQ.data) && tab === 'config',
  });

  // G17 收尾：登记簿编辑入口（后端 PUT 仅 admin；fields_set 语义，显式 null 即清空）
  const sessionQ = useAuthSession();
  const isAdmin = sessionQ.data?.role === 'admin';
  const toast = useToast();
  const confirmDialog = useConfirm();
  const queryClient = useQueryClient();
  const [editOpen, setEditOpen] = useState(false);

  // #1708：字段更新与 key 重命名必须串行提交：rename → 用新 key update。
  const saveMutation = useMutation({
    mutationFn: async ({
      payload,
      newKey,
    }: {
      payload: ProjectUpdateInput;
      newKey?: string;
    }): Promise<{ renamedTo: string | null }> => {
      if (!newKey) {
        await api.projects.update(projectKey, payload);
        return { renamedTo: null };
      }
      const renamed = await api.projects.rename(projectKey, newKey);
      try {
        await api.projects.update(renamed.project_key, payload);
      } catch (error) {
        throw new PartialSaveError(renamed.project_key, error);
      }
      return { renamedTo: renamed.project_key };
    },
    onSuccess: ({ renamedTo }) => {
      setEditOpen(false);
      if (renamedTo) {
        toast.success(`已重命名为 ${renamedTo}`);
        void queryClient.invalidateQueries({ queryKey: projectKeys.list() });
        navigate(`/projects/${renamedTo}`);
        return;
      }
      toast.success('项目信息已更新');
      void queryClient.invalidateQueries({ queryKey: projectKeys.detail(projectKey) });
      void queryClient.invalidateQueries({ queryKey: projectKeys.list() });
    },
    onError: (error) => {
      const message = toApiError(
        error instanceof PartialSaveError ? error.cause : error,
      ).message;
      if (error instanceof PartialSaveError) {
        setEditOpen(false);
        void queryClient.invalidateQueries({ queryKey: projectKeys.list() });
        toast.error(
          `已重命名为 ${error.renamedTo}，但字段保存失败: ${message || '请稍后重试'}`,
        );
        navigate(`/projects/${error.renamedTo}`);
        return;
      }
      toast.error(`更新失败: ${message || '请稍后重试'}`);
    },
  });

  // ADR-0029 复盘：移除型号规则（admin）。已归属设备不动，心跳按新状态收敛。
  const removeRuleMutation = useMutation({
    mutationFn: ({ model, matchType }: { model: string; matchType?: ProjectMatchType }) =>
      api.projects.removeRule(projectKey, model, matchType ?? 'MODEL'),
    onSuccess: () => {
      toast.success('规则已移除');
      void queryClient.invalidateQueries({ queryKey: projectKeys.detail(projectKey) });
      void queryClient.invalidateQueries({ queryKey: projectKeys.inventoryModels() });
      void queryClient.invalidateQueries({ queryKey: projectKeys.inventorySummary() });
      // #958: modelsOf（型号列表查询）缺失效——否则详情页仍显示旧归属型号。
      void queryClient.invalidateQueries({ queryKey: projectKeys.modelsOf(projectKey) });
    },
    onError: (error) => {
      toast.error(`移除失败: ${toApiError(error).message || '请稍后重试'}`);
    },
  });

  const handleRemoveRule = async (
    model: string,
    matchType: ProjectMatchType = 'MODEL',
  ) => {
    const ok = await confirmDialog({
      title: '移除归属规则',
      description: `移除${matchType === 'PRODUCT' ? '产品' : '型号'} ${model} 的归属规则？设备归属派生即时收敛；型号规则若仍命中该设备，设备回归型号归属。`,
      variant: 'destructive',
      confirmText: '确认移除',
    });
    if (!ok) return;
    removeRuleMutation.mutate({ model, matchType });
  };

  // 归档：登记簿的终结操作（无删除设计）。归档后从活跃列表消失，历史数据保留。
  const archiveMutation = useMutation({
    mutationFn: () => api.projects.archive(projectKey),
    onSuccess: () => {
      toast.success('项目已归档');
      void queryClient.invalidateQueries({ queryKey: projectKeys.detail(projectKey) });
      void queryClient.invalidateQueries({ queryKey: projectKeys.list() });
    },
    onError: (error) => {
      toast.error(`归档失败: ${toApiError(error).message || '请稍后重试'}`);
    },
  });

  const handleArchive = async () => {
    const ok = await confirmDialog({
      title: '归档项目',
      description:
        '归档此项目？归档后从活跃列表消失（历史 Run 与设备归属保留），可在列表用状态筛选查看。',
      variant: 'destructive',
      confirmText: '确认归档',
    });
    if (!ok) return;
    archiveMutation.mutate();
  };

  // #644 P1-4：解档——归档守卫的对称操作，误归档可撤销。
  const unarchiveMutation = useMutation({
    mutationFn: () => api.projects.unarchive(projectKey),
    onSuccess: () => {
      toast.success('项目已恢复');
      void queryClient.invalidateQueries({ queryKey: projectKeys.detail(projectKey) });
      void queryClient.invalidateQueries({ queryKey: projectKeys.list() });
    },
    onError: (error) => {
      toast.error(`恢复失败: ${toApiError(error).message || '请稍后重试'}`);
    },
  });

  if (detailQ.isLoading) {
    return (
      <PageContainer width="content" className={LAYOUT.pageGap}>
        <PageHeader title="项目详情" subtitle={projectKey} />
        <div className="space-y-4">
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-48 w-full" />
        </div>
      </PageContainer>
    );
  }

  if (detailQ.isError) {
    const status = toApiError(detailQ.error).status;
    const isNotFound = status === 404;
    return (
      <PageContainer width="content" className={LAYOUT.pageGap}>
        <PageHeader title="项目详情" subtitle={projectKey} />
        <ErrorState
          // 约束 2：未知 key 是路由错误（后端统一 404），按错误态渲染不吞成空态
          title={isNotFound ? '项目不存在' : '加载项目失败'}
          description={
            isNotFound
              ? `项目 "${projectKey}" 不存在，请检查链接或返回列表`
              : (detailQ.error as Error)?.message || '请检查网络连接或稍后重试'
          }
          action={
            <Button variant="outline" onClick={() => navigate(backTarget)}>
              <ArrowLeft className="mr-2 h-4 w-4" />
              返回项目列表
            </Button>
          }
          onRetry={isNotFound ? undefined : () => void detailQ.refetch()}
        />
      </PageContainer>
    );
  }

  const project = detailQ.data!;
  const devices = devicesQ.data?.items ?? [];
  const plans = plansQ.data?.items ?? [];
  const devicesTotal = devicesQ.data?.total ?? 0;
  const plansTotal = plansQ.data?.total ?? 0;
  const devicesTruncated = devicesTotal > CARD_PREVIEW_LIMIT;
  const devicesHiddenByFilter =
    devicesQ.data != null && devicesTotal < (project.device_count ?? 0);

  const normalizedProfile = normalizeLogProfile(project.log_profile);
  const profileEntries = normalizedProfile
    ? LOG_PROFILE_FIELD_SPECS.filter((spec) => normalizedProfile[spec.key] !== undefined)
    : [];
  const logProfileVersion = project.log_profile_version ?? 0;

  const detailTabs = [
    {
      key: 'matrix',
      label: 'Build × 专项矩阵',
      testId: 'project-detail-tab-matrix',
    },
    {
      key: 'plans',
      label:
        project.total_run_count > 0
          ? `专项任务与方案（${project.total_run_count}）`
          : '专项任务与方案',
      testId: 'project-detail-tab-plans',
    },
    {
      key: 'devices',
      label: `项目设备池（${project.device_count}）`,
      testId: 'project-detail-tab-devices',
    },
    {
      key: 'config',
      label: '项目配置',
      testId: 'project-detail-tab-config',
    },
  ];

  return (
    <PageContainer width="content" className={LAYOUT.pageGap}>
      <PageHeader
        title={project.display_name}
        subtitle={project.project_key}
        breadcrumbs={[{ label: ENTITY_LABELS.project, path: backTarget }]}
        action={
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={() =>
                navigate(`/issue-tracker?tab=overview&project=${encodeURIComponent(projectKey)}`)
              }
            >
              查看本项目结果
            </Button>
            {project.status === 'ACTIVE' ? (
              <Button
                size="sm"
                data-testid="project-detail-launch-btn"
                onClick={() =>
                  navigate(`/execution/plan-execute?project=${encodeURIComponent(projectKey)}`)
                }
              >
                <Play className="mr-1.5 h-3.5 w-3.5" />
                发起测试
              </Button>
            ) : null}
          </div>
        }
      />

      {/* 头部：facet + jira + status + admin actions */}
      <Card className="shrink-0">
        <CardContent className="py-4">
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant={project.status === 'ACTIVE' ? 'success' : 'secondary'}>
              {project.status === 'ACTIVE' ? '启用' : '归档'}
            </Badge>
            {FACET_FIELD_ENTRIES.map(([field, label]) => {
              const value = project[field];
              if (Array.isArray(value)) {
                if (value.length === 0) return null;
                return (
                  <Badge key={field} variant="outline">
                    {label}: {value.join('、')}
                  </Badge>
                );
              }
              if (!value) return null;
              return (
                <Badge key={field} variant="outline">
                  {label}: {value}
                </Badge>
              );
            })}
            {project.jira_project_key ? (
              <Badge variant="info">
                <TicketCheck className="mr-1 h-3 w-3" />
                JIRA: {project.jira_project_key}
                {!JIRA_KEY_RE.test(project.jira_project_key) && (
                  <span
                    className="ml-1 text-[10px] text-warning"
                    title="不符合 JIRA 项目键规范（大写字母开头）；提单时以厂商工具默认映射兜底"
                  >
                    未验证
                  </span>
                )}
              </Badge>
            ) : (
              <Badge variant="outline" data-testid="jira-not-configured">
                JIRA: 未配置
              </Badge>
            )}
            {project.source === 'SEED' ? (
              <Badge variant="secondary" className="text-[11px] font-normal">
                系统回填（不在工作台列出）
              </Badge>
            ) : null}
            {isAdmin ? (
              <Button
                variant="outline"
                size="sm"
                className="ml-auto"
                data-testid="edit-project-open"
                onClick={() => setEditOpen(true)}
                disabled={project.status === 'ARCHIVED'}
              >
                <Pencil className="mr-1 h-3.5 w-3.5" />
                编辑
              </Button>
            ) : null}
            {isAdmin && project.status === 'ACTIVE' ? (
              <Button
                variant="ghost"
                size="sm"
                data-testid="archive-project-open"
                onClick={() => void handleArchive()}
              >
                <Archive size={14} className="mr-1.5" />
                归档
              </Button>
            ) : null}
            {isAdmin && project.status === 'ARCHIVED' ? (
              <Button
                variant="ghost"
                size="sm"
                data-testid="unarchive-project-open"
                onClick={() => unarchiveMutation.mutate()}
              >
                <ArchiveRestore size={14} className="mr-1.5" />
                恢复
              </Button>
            ) : null}
          </div>
          {project.source === 'SEED' ? (
            <p className={cn('mt-3 text-xs', TEXT.subtitle)} data-testid="seed-disclaimer">
              这是 P1 脚本灌入的回填标签，不能代表客户、项目或机型。请在工作台新建人工项目并映射型号。
            </p>
          ) : null}
        </CardContent>
      </Card>

      {/* KPI 带 */}
      <Card data-testid="detail-kpi-strip" className="shrink-0">
        <CardContent className="py-3">
          <div className="grid grid-cols-2 divide-x md:grid-cols-4">
            <div className="px-4 py-1 text-center">
              <p className="text-lg font-bold leading-none text-foreground">
                {project.device_count}
              </p>
              <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>设备</p>
            </div>
            <div className="px-4 py-1 text-center">
              <p className="text-lg font-bold leading-none text-foreground">
                {project.plan_count}
              </p>
              <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>专属方案</p>
            </div>
            <div className="px-4 py-1 text-center">
              <p className="text-lg font-bold leading-none text-foreground">
                {project.total_run_count}
              </p>
              <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>历史任务</p>
            </div>
            <div className="px-4 py-1 text-center">
              <p
                className={cn(
                  'text-lg font-bold leading-none',
                  project.running_run_count > 0 ? 'text-success' : 'text-foreground',
                )}
              >
                {project.running_run_count}
              </p>
              <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>在跑任务</p>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* 4 页签工作台 */}
      <StateTabs
        items={detailTabs}
        activeKey={tab}
        onChange={(next) => setTab(resolveDetailTab(next))}
        testId="project-detail-tabs"
        ariaLabel="项目详情视图切换"
        className="shrink-0"
      />

      {tab === 'matrix' ? (
        <ProjectCoverageMatrixTab
          projectKey={projectKey}
          canLaunch={project.status === 'ACTIVE'}
          matrix={matrixQ.data}
          matrixLoading={matrixQ.isLoading}
          matrixError={matrixQ.isError}
          matrixErrorMessage={matrixQ.error ? toApiError(matrixQ.error).message : undefined}
          onRetryMatrix={() => void matrixQ.refetch()}
          riskTrend={riskTrendQ.data}
          riskTrendLoading={riskTrendQ.isLoading}
          riskTrendError={riskTrendQ.isError}
          onRetryRiskTrend={() => void riskTrendQ.refetch()}
          onOpenPlanRun={(runId) => navigate(`/execution/plan-runs/${runId}`)}
          onLaunchCell={(specialtyKey) =>
            navigate(
              specialtyKey && specialtyKey !== 'unassigned'
                ? `/execution/plan-execute?project=${encodeURIComponent(projectKey)}&specialty=${encodeURIComponent(specialtyKey)}`
                : `/execution/plan-execute?project=${encodeURIComponent(projectKey)}`,
            )
          }
          onLaunchProject={() =>
            navigate(`/execution/plan-execute?project=${encodeURIComponent(projectKey)}`)
          }
        />
      ) : null}

      {tab === 'plans' ? (
        <ProjectPlansAndRunsTab
          projectKey={projectKey}
          canLaunch={project.status === 'ACTIVE'}
          rawPlanCount={project.plan_count}
          plans={plans}
          plansTotal={plansTotal}
          plansLoading={plansQ.isLoading}
          plansError={plansQ.isError}
          onRetryPlans={() => void plansQ.refetch()}
          runs={runsQ.data?.items ?? []}
          runsTotal={runsQ.data?.total ?? 0}
          runsLoading={runsQ.isLoading}
          runsError={runsQ.isError}
          onRetryRuns={() => void runsQ.refetch()}
          onOpenPlanRun={(runId) => navigate(`/execution/plan-runs/${runId}`)}
          onOpenPlan={(planId) => navigate(`/orchestration/plans/${planId}`)}
          onLaunchPlan={(planId) =>
            navigate(
              `/execution/plan-execute?project=${encodeURIComponent(projectKey)}&plan=${planId}`,
            )
          }
        />
      ) : null}

      {tab === 'devices' ? (
        <Card data-testid="project-tab-panel-devices">
          <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <Smartphone size={16} className="text-muted-foreground" />
              设备（{project.device_count}）
              {devicesHiddenByFilter ? (
                <span
                  className="text-xs font-normal text-muted-foreground"
                  data-testid="devices-count-scope"
                >
                  含退役未显示
                </span>
              ) : null}
            </CardTitle>
            <div className="flex flex-wrap items-center gap-3">
              {project.status === 'ACTIVE' ? (
                <Button
                  size="sm"
                  variant="outline"
                  className="h-7 px-2.5 text-xs"
                  data-testid="devices-tab-launch-btn"
                  onClick={() =>
                    navigate(`/execution/plan-execute?project=${encodeURIComponent(projectKey)}`)
                  }
                >
                  <Play className="mr-1 h-3 w-3" />
                  发起测试
                </Button>
              ) : null}
              <Link
                to={`/devices?project=${encodeURIComponent(projectKey)}`}
                className="inline-flex items-center text-xs font-medium text-primary hover:underline underline-offset-2"
              >
                在物理设备页筛选查看
                <ArrowRight className="ml-1 h-3.5 w-3.5" />
              </Link>
            </div>
          </CardHeader>
          <CardContent className="py-3 pt-0">
            {devicesQ.isLoading ? (
              <Skeleton className="h-32 w-full" />
            ) : devicesQ.isError ? (
              <div
                className={cn('flex items-center justify-between gap-2 text-xs', TEXT.destructive)}
                data-testid="devices-load-error"
              >
                <span>设备列表加载失败，无法确认项目设备。</span>
                <button
                  type="button"
                  onClick={() => void devicesQ.refetch()}
                  className="underline underline-offset-2"
                >
                  重试
                </button>
              </div>
            ) : devices.length === 0 ? (
              <InlineEmpty bordered>该项目暂无设备</InlineEmpty>
            ) : (
              <div className="overflow-x-auto rounded-lg border border-border">
                <Table className="min-w-[540px]">
                  <TableHeader>
                    <TableRow className="border-b bg-muted/40 hover:bg-muted/40">
                      <TableHead className="h-9 px-3 text-xs">设备串号</TableHead>
                      <TableHead className="h-9 px-3 text-xs">型号</TableHead>
                      <TableHead className="h-9 px-3 text-xs">产品 / 平台</TableHead>
                      <TableHead className="h-9 px-3 text-xs text-right">状态</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {devices.map((device) => (
                      <TableRow key={device.id} className="border-b last:border-0">
                        <TableCell className="px-3 py-2 font-mono text-xs font-medium">
                          {device.serial}
                        </TableCell>
                        <TableCell className={cn('px-3 py-2 text-xs', TEXT.subtitle)}>
                          {device.model || '未知设备'}
                        </TableCell>
                        <TableCell
                          className={cn('max-w-[200px] truncate px-3 py-2 font-mono text-xs', TEXT.caption)}
                          title={[device.product, device.platform].filter(Boolean).join(' · ') || undefined}
                        >
                          {[device.product, device.platform].filter(Boolean).join(' · ') || '—'}
                        </TableCell>
                        <TableCell className="px-3 py-2 text-right">
                          <StatusBadge kind="device" status={device.status} size="sm" />
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
            {!devicesQ.isLoading && !devicesQ.isError && devicesTruncated ? (
              <TruncationNote
                count={devicesTotal}
                unit="台"
                to={`/devices?project=${encodeURIComponent(projectKey)}`}
                label="在物理设备页筛选查看"
              />
            ) : null}
          </CardContent>
        </Card>
      ) : null}

      {tab === 'config' ? (
        <div className="space-y-4" data-testid="project-tab-panel-config">
          {/* 归属规则（ADR-0029 v2.7） */}
          <Card data-testid="detail-rules">
            <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
              <CardTitle className="flex items-center gap-2 text-sm font-medium">
                <Link2 size={16} className="text-muted-foreground" />
                归属规则
              </CardTitle>
            </CardHeader>
            <CardContent className="py-3 pt-0">
              {(project.match_products ?? []).length > 0 ? (
                <div
                  className="mb-2 flex flex-wrap items-center gap-1.5"
                  data-testid="detail-rules-products"
                >
                  <span className="text-xs text-muted-foreground">产品规则（优先）</span>
                  {(project.match_products ?? []).map((product) => (
                    <span key={product} className="inline-flex items-center gap-1">
                      <Badge
                        variant="outline"
                        className="border-primary/40 font-mono text-xs text-primary"
                      >
                        {product}
                      </Badge>
                      {isAdmin && (
                        <button
                          type="button"
                          aria-label={`移除产品规则 ${product}`}
                          title="删除此 product 规则（删除后设备回退型号规则归属）"
                          className="text-muted-foreground hover:text-destructive"
                          onClick={() => void handleRemoveRule(product, 'PRODUCT')}
                        >
                          <X size={12} />
                        </button>
                      )}
                    </span>
                  ))}
                </div>
              ) : null}
              {(project.match_models ?? []).length > 0 ||
              (project.match_products ?? []).length > 0 ? (
                <div className="flex flex-wrap items-center gap-1.5">
                  {(project.match_models ?? []).map((model) => (
                    <span key={model} className="inline-flex items-center gap-1">
                      <Badge variant="outline" className="font-mono text-xs">
                        {model}
                      </Badge>
                      {isAdmin && (
                        <button
                          type="button"
                          aria-label={`移除规则 ${model}`}
                          title="删除此型号规则（设备归属不动，心跳按新规则状态收敛）"
                          className="text-muted-foreground hover:text-destructive"
                          onClick={() => void handleRemoveRule(model)}
                        >
                          <X size={12} />
                        </button>
                      )}
                    </span>
                  ))}
                </div>
              ) : (
                <p className={cn('text-xs', TEXT.subtitle)} data-testid="rules-empty">
                  暂无归属规则
                </p>
              )}
              {modelsQ.isLoading ? (
                <Skeleton className="mt-2 h-5 w-40" />
              ) : modelsQ.isError ? (
                <div
                  className={cn(
                    'mt-2 flex items-center justify-between gap-2 text-xs',
                    TEXT.destructive,
                  )}
                  data-testid="models-load-error"
                >
                  <span>归属型号加载失败，无法确认是否有设备归属此项目。</span>
                  <button
                    type="button"
                    onClick={() => void modelsQ.refetch()}
                    className="underline underline-offset-2"
                  >
                    重试
                  </button>
                </div>
              ) : modelsQ.data && modelsQ.data.length > 0 ? (
                <p className={cn('mt-2 text-xs', TEXT.subtitle)} data-testid="hanging-models">
                  当前归属此项目的设备型号：{coverageSummary(modelsQ.data)}
                </p>
              ) : (
                <p
                  className={cn('mt-2 text-xs', TEXT.subtitle)}
                  data-testid="hanging-models-empty"
                >
                  当前没有设备归属此项目
                </p>
              )}
              <Button
                variant="link"
                size="sm"
                className="mt-1 h-auto p-0 text-xs"
                onClick={() => navigate('/projects?tab=models')}
              >
                前往「{ENTITY_LABELS.project} · 机型归属管理」维护映射规则
              </Button>
            </CardContent>
          </Card>

          {/* ADR-0067 v1.1：项目级日志预设（log_profile）只读展示与版本可见性 */}
          <Card data-testid="detail-log-profile">
            <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 pb-3">
              <div className="flex flex-wrap items-center gap-2">
                <CardTitle className="flex items-center gap-2 text-sm font-medium">
                  <SlidersHorizontal size={16} className="text-muted-foreground" />
                  项目日志预设（log_profile）
                </CardTitle>
                <Badge
                  variant="outline"
                  className="font-mono text-[11px]"
                  data-testid="project-log-profile-version"
                >
                  v{logProfileVersion}
                </Badge>
                {project.source === 'SEED' ? (
                  <Badge variant="secondary" data-testid="project-log-profile-status">
                    SEED 不可配置
                  </Badge>
                ) : profileEntries.length > 0 ? (
                  <Badge variant="info" data-testid="project-log-profile-status">
                    已配置 {profileEntries.length} 项
                  </Badge>
                ) : (
                  <Badge variant="outline" data-testid="project-log-profile-status">
                    未配置（沿用脚本默认）
                  </Badge>
                )}
              </div>
              {isAdmin && project.status === 'ACTIVE' && project.source !== 'SEED' ? (
                <Button
                  variant="outline"
                  size="sm"
                  data-testid="edit-log-profile-open"
                  onClick={() => setEditOpen(true)}
                >
                  <Pencil className="mr-1 h-3.5 w-3.5" />
                  配置预设
                </Button>
              ) : null}
            </CardHeader>
            <CardContent className="space-y-2 py-3 pt-0">
              {profileEntries.length > 0 && normalizedProfile ? (
                <dl className="grid grid-cols-1 gap-x-6 gap-y-2 text-xs sm:grid-cols-2 lg:grid-cols-3">
                  {profileEntries.map((spec) => (
                    <div
                      key={spec.key}
                      className="rounded border bg-muted/20 px-2.5 py-1.5"
                      data-testid={`log-profile-item-${spec.key}`}
                    >
                      <dt className={cn('text-[11px]', TEXT.subtitle)}>{spec.label}</dt>
                      <dd className="mt-0.5 font-mono font-medium text-foreground">
                        {formatLogProfileValue(spec.key, normalizedProfile[spec.key])}
                      </dd>
                    </div>
                  ))}
                </dl>
              ) : (
                <p className={cn('text-xs', TEXT.subtitle)} data-testid="log-profile-empty">
                  {project.source === 'SEED'
                    ? '系统回填（SEED）项目不支持日志预设；请创建 USER 项目并映射型号后再配置。'
                    : '未配置项目级日志预设；关联测试方案将沿用脚本默认（如 4096 MB）或步骤显式覆盖。'}
                </p>
              )}
              <p className={cn('text-[11px]', TEXT.subtitle)}>
                生效范围（ADR-0067 v1.1）：作用于绑定本项目的测试方案，以及所选有效目标设备 100% 归属本项目时派发的「通用测试方案」（步骤显式覆盖优先级高于项目预设）；每次内容变更自动递增版本号并写入系统审计。
              </p>
            </CardContent>
          </Card>
        </div>
      ) : null}

      {/* 编辑项目（G17 收尾：JIRA 键与 log_profile 的人工修正通道） */}
      {isAdmin && project ? (
        <EditProjectDialog
          isOpen={editOpen}
          isSubmitting={saveMutation.isPending}
          project={project}
          onClose={() => setEditOpen(false)}
          canRename={isAdmin}
          onSubmit={(payload, newKey) => saveMutation.mutate({ payload, newKey })}
        />
      ) : null}
    </PageContainer>
  );
}
