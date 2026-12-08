import { useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Archive,
  ArchiveRestore,
  ArrowLeft,
  Pencil,
  Smartphone,
  FileBox,
  ListTodo,
  Link2,
  SlidersHorizontal,
  TicketCheck,
  X,
} from 'lucide-react';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { StatusBadge } from '@/components/ui/status-badge';
import { PageContainer, PageHeader } from '@/components/layout';
import { ErrorState } from '@/components/ui/error-state';
import { InlineEmpty } from '@/components/ui/empty-state';
import { Skeleton } from '@/components/ui/skeleton';
import { LAYOUT, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useBackTarget } from '@/hooks/useListBackNavigation';
import { useAuthSession } from '@/hooks/useAuthSession';
import { useConfirm } from '@/hooks/useConfirm';
import { useToast } from '@/hooks/useToast';
import { api, toApiError } from '@/utils/api';
import { projectKeys } from '@/utils/api/queryKeys';
import type { ProjectMatchType, ProjectUpdateInput } from '@/utils/api/types';
import { formatLocalDateTime } from '@/utils/format';
import EditProjectDialog from './components/EditProjectDialog';

// v2.5 D12：JIRA 键宽松规范（大写字母开头的字母数字/连字符）——生产含中文键标「未验证」
const JIRA_KEY_RE = /^[A-Z][A-Z0-9-]*$/;
import { coverageSummary } from './inventoryDisplay';
import { FACET_FIELD_ENTRIES } from './facetFields';
import {
  LOG_PROFILE_FIELD_SPECS,
  formatLogProfileValue,
  normalizeLogProfile,
} from './logProfileFields';

/** 卡内列表的预览条数上限：超过它的项目改由卡脚提示 + 引导到全量页面（#3134）。 */
const CARD_PREVIEW_LIMIT = 20;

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

  const detailQ = useQuery({
    queryKey: projectKeys.detail(projectKey),
    queryFn: () => api.projects.get(projectKey),
  });

  const devicesQ = useQuery({
    queryKey: projectKeys.devicesOf(projectKey),
    queryFn: () => api.devices.list(0, CARD_PREVIEW_LIMIT, undefined, undefined, projectKey),
  });

  // #3194：保留整个分页响应——截断判据要用过滤后 total（items 会把 legacy 计划算丢）
  const plansQ = useQuery({
    queryKey: projectKeys.plansOf(projectKey),
    queryFn: () => api.plans.list(0, CARD_PREVIEW_LIMIT, projectKey),
  });

  // ADR-0029 P2：项目级风险趋势（按天 S/A/B，run 级 DLE 权威聚合）
  const riskTrendQ = useQuery({
    queryKey: ['project-risk-trend', projectKey],
    queryFn: () => api.results.riskTrend(projectKey, 30),
  });

  const modelsQ = useQuery({
    queryKey: projectKeys.modelsOf(projectKey),
    queryFn: () => api.projects.modelsOf(projectKey),
  });

  // G17 收尾：登记簿编辑入口（后端 PUT 仅 admin；fields_set 语义，显式 null 即清空）
  const sessionQ = useAuthSession();
  const isAdmin = sessionQ.data?.role === 'admin';
  const toast = useToast();
  const confirmDialog = useConfirm();
  const queryClient = useQueryClient();
  const [editOpen, setEditOpen] = useState(false);
  // #1708：字段更新与 key 重命名必须**串行**提交。此前 onSubmit/onRename 在同一
  // tick 发两个独立请求，无顺序保证——rename 先落地则 update 按旧 key 查 404，
  // 而 rename 的 onSuccess 已关窗跳转，用户刚编辑的字段静默丢失。
  // 顺序取 rename → 用新 key update（与 issue 建议一致）：重命名是最易失败的半步
  // （key 冲突），失败时尚未写入字段；rename 已生效而 update 失败时用 PartialSaveError
  // 带上新 key，仍跳转，避免把页面留在已失效的旧 URL。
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
      const message = toApiError(error instanceof PartialSaveError ? error.cause : error)
        .message;
      if (error instanceof PartialSaveError) {
        setEditOpen(false);
        void queryClient.invalidateQueries({ queryKey: projectKeys.list() });
        toast.error(`已重命名为 ${error.renamedTo}，但字段保存失败: ${message || '请稍后重试'}`);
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

  const handleRemoveRule = async (model: string, matchType: ProjectMatchType = 'MODEL') => {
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
      description: '归档此项目？归档后从活跃列表消失（历史 Run 与设备归属保留），可在列表用状态筛选查看。',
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
              <ArrowLeft className="h-4 w-4 mr-2" />
              返回项目列表
            </Button>
          }
          onRetry={isNotFound ? undefined : () => void detailQ.refetch()}
        />
      </PageContainer>
    );
  }

  // isLoading / isError 已 return；此处必然有值（TS 无法收窄 useQuery.data）
  const project = detailQ.data!;
  const devices = devicesQ.data?.items ?? [];
  const plans = plansQ.data?.items ?? [];
  // #3194：截断判据与卡内列表必须是同一口径——列表端点是过滤后集合（设备默认隐藏
  // 退役、计划排除 legacy AEE），判据就用其响应里的过滤后 total。原始计数
  // （project.*_count）含列表点不进去的部分，拿它判截断会「未截断也报截断」。
  const devicesTotal = devicesQ.data?.total ?? 0;
  const plansTotal = plansQ.data?.total ?? 0;
  const devicesTruncated = devicesTotal > CARD_PREVIEW_LIMIT;
  const plansTruncated = plansTotal > CARD_PREVIEW_LIMIT;
  // 卡标题保留原始计数时必须注明口径：过滤后 total 小于原始计数，差的部分
  // （退役设备 / legacy 计划）不在此列表显示，否则同屏两个数字再次互相矛盾。
  const devicesHiddenByFilter =
    devicesQ.data != null && devicesTotal < (project.device_count ?? 0);
  const plansHiddenByFilter = plansQ.data != null && plansTotal < (project.plan_count ?? 0);

  return (
    <PageContainer width="content" className={LAYOUT.pageGap}>
      <PageHeader
        title={project.display_name}
        subtitle={project.project_key}
        breadcrumbs={[{ label: '项目登记簿', path: backTarget }]}
      />

      {/* 头部：facet + jira + status */}
      <Card>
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
                <TicketCheck className="h-3 w-3 mr-1" />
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
                <Pencil className="h-3.5 w-3.5 mr-1" />
                编辑
              </Button>
            ) : null}
            {isAdmin && project.status === 'ACTIVE' ? (
              <Button
                variant="ghost"
                size="sm"
                data-testid="archive-project-open"
                onClick={() => handleArchive()}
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

      {/* 归属规则（规则就是项目的定义本身——提为主块） */}
      <Card data-testid="detail-rules">
        <CardHeader className="flex items-center justify-between gap-2 pb-3">
          <CardTitle className="flex items-center gap-2 text-sm font-medium">
            <Link2 size={16} className="text-muted-foreground" />
            归属规则
          </CardTitle>

        </CardHeader>
        <CardContent className="py-3">
          {(project.match_products ?? []).length > 0 ? (
            <div className="mb-2 flex flex-wrap items-center gap-1.5" data-testid="detail-rules-products">
              <span className="text-xs text-muted-foreground">产品规则（优先）</span>
              {(project.match_products ?? []).map((product) => (
                <span key={product} className="inline-flex items-center gap-1">
                  <Badge variant="outline" className="font-mono text-xs border-primary/40 text-primary">
                    {product}
                  </Badge>
                  {isAdmin && (
                    <button
                      type="button"
                      aria-label={`移除产品规则 ${product}`}
                      title="删除此 product 规则（删除后设备回退型号规则归属）"
                      className="text-muted-foreground hover:text-destructive"
                      onClick={() => handleRemoveRule(product, 'PRODUCT')}
                    >
                      <X size={12} />
                    </button>
                  )}
                </span>
              ))}
            </div>
          ) : null}
          {(project.match_models ?? []).length > 0 || (project.match_products ?? []).length > 0 ? (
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
                      onClick={() => handleRemoveRule(model)}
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
            // 查询失败不得读成「当前没有设备归属此项目」——那是成功空结果的语义
            <div
              className={cn('mt-2 flex items-center justify-between gap-2 text-xs', TEXT.destructive)}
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
            <p className={cn('mt-2 text-xs', TEXT.subtitle)} data-testid="hanging-models-empty">
              当前没有设备归属此项目
            </p>
          )}
          <Button
            variant="link"
            size="sm"
            className="mt-1 h-auto p-0 text-xs"
            onClick={() => navigate('/projects')}
          >
            在项目登记簿维护归属规则（型号 → 项目映射）
          </Button>
        </CardContent>
      </Card>

      {/* ADR-0067 D1：项目级日志预设（log_profile）只读展示与版本可见性 */}
      {(() => {
        const normalizedProfile = normalizeLogProfile(project.log_profile);
        const profileEntries = normalizedProfile
          ? LOG_PROFILE_FIELD_SPECS.filter(
              (spec) => normalizedProfile[spec.key] !== undefined,
            )
          : [];
        const version = project.log_profile_version ?? 0;
        return (
          <Card data-testid="detail-log-profile">
            <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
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
                  v{version}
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
            <CardContent className="space-y-2 py-3">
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
                    : '未配置项目级日志预设；关联 Plan 将沿用脚本默认（如 4096 MB）或步骤显式覆盖。'}
                </p>
              )}
              <p className={cn('text-[11px]', TEXT.subtitle)}>
                生效范围：仅作用于绑定本项目且全部有效目标设备均归属本项目的 Plan（步骤显式覆盖优先级高于项目预设）；每次内容变更自动递增版本号并写入系统审计。
              </p>
            </CardContent>
          </Card>
        );
      })()}

      {/* KPI 带（与列表页/抽屉同款形态） */}
      <Card data-testid="detail-kpi-strip">
        <CardContent className="py-3">
          <div className="grid grid-cols-2 divide-x md:grid-cols-4">
            <div className="px-4 py-1 text-center">
              <p className="text-lg font-bold leading-none text-foreground">{project.device_count}</p>
              <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>设备</p>
            </div>
            <div className="px-4 py-1 text-center">
              <p className="text-lg font-bold leading-none text-foreground">{project.plan_count}</p>
              <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>Plan</p>
            </div>
            <div className="px-4 py-1 text-center">
              <p className="text-lg font-bold leading-none text-foreground">{project.total_run_count}</p>
              <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>历史 Run</p>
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
              <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>在跑 Run</p>
            </div>
          </div>
        </CardContent>
      </Card>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {/* 设备块 */}
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <Smartphone size={16} className="text-muted-foreground" />
              设备（{project.device_count}）
              {devicesHiddenByFilter && (
                <span
                  className="text-xs font-normal text-muted-foreground"
                  data-testid="devices-count-scope"
                >
                  含退役未显示
                </span>
              )}
            </CardTitle>
          </CardHeader>
          <CardContent className="py-3">
            {devicesQ.isLoading ? (
              <Skeleton className="h-24 w-full" />
            ) : devicesQ.isError ? (
              // 查询失败不得读成「该项目暂无设备」——那是成功空结果的语义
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
              <InlineEmpty>该项目暂无设备</InlineEmpty>
            ) : (
              <ul className="divide-y">
                {devices.map((device) => (
                  <li key={device.id} className="flex items-center justify-between py-2">
                    <span className="font-mono text-xs">{device.serial}</span>
                    <div className="flex items-center gap-2">
                      <span className={cn('text-xs', TEXT.subtitle)}>
                        {device.model || '未知设备'}
                      </span>
                      <StatusBadge kind="device" status={device.status} size="sm" />
                    </div>
                  </li>
                ))}
              </ul>
            )}
            {!devicesQ.isLoading && !devicesQ.isError && devicesTruncated && (
              <TruncationNote
                count={devicesTotal}
                unit="台"
                to={`/devices?project=${encodeURIComponent(projectKey)}`}
                label="在设备页筛选查看"
              />
            )}
          </CardContent>
        </Card>

        {/* 计划块 */}
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <FileBox size={16} className="text-muted-foreground" />
              计划（{project.plan_count}）
              {plansHiddenByFilter && (
                <span
                  className="text-xs font-normal text-muted-foreground"
                  data-testid="plans-count-scope"
                >
                  含 legacy 未显示
                </span>
              )}
            </CardTitle>
          </CardHeader>
          <CardContent className="py-3">
            {plansQ.isLoading ? (
              <Skeleton className="h-24 w-full" />
            ) : plansQ.isError ? (
              // 查询失败不得读成「该项目暂无计划」——那是成功空结果的语义
              <div
                className={cn('flex items-center justify-between gap-2 text-xs', TEXT.destructive)}
                data-testid="plans-load-error"
              >
                <span>计划列表加载失败，无法确认项目计划。</span>
                <button
                  type="button"
                  onClick={() => void plansQ.refetch()}
                  className="underline underline-offset-2"
                >
                  重试
                </button>
              </div>
            ) : plans.length === 0 ? (
              <InlineEmpty>该项目暂无计划</InlineEmpty>
            ) : (
              <ul className="divide-y">
                {plans.map((plan) => (
                  <li key={plan.id} className="flex items-center justify-between py-2">
                    <span className="truncate text-sm">{plan.name}</span>
                    <span className={cn('shrink-0 text-xs', TEXT.subtitle)}>
                      {plan.steps?.length ?? 0} 步骤
                    </span>
                  </li>
                ))}
              </ul>
            )}
            {!plansQ.isLoading && !plansQ.isError && plansTruncated && (
              <TruncationNote
                count={plansTotal}
                unit="个"
                to={`/orchestration/plans?project=${encodeURIComponent(projectKey)}`}
                label="在 Plan 管理页筛选查看"
              />
            )}
          </CardContent>
        </Card>

        {/* 结果块：最近跑得怎么样（v2.5 D13——KPI + S 级清单；堆叠趋势留给全局） */}
        <Card className="lg:col-span-2">
          <CardHeader className="pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              <ListTodo size={16} className="text-muted-foreground" />
              最近 30 天
            </CardTitle>
          </CardHeader>
          <CardContent>
            {riskTrendQ.isLoading ? (
              <Skeleton className="h-24 w-full" />
            ) : riskTrendQ.isError ? (
              // 查询失败不得画成 0 Run / 0%——那是「全部失败 / 无数据」的语义
              <div
                className={cn('flex items-center justify-between gap-2 text-xs', TEXT.destructive)}
                data-testid="risk-trend-load-error"
              >
                <span>结果数据加载失败，暂无法确认近 30 天运行情况。</span>
                <button
                  type="button"
                  onClick={() => void riskTrendQ.refetch()}
                  className="underline underline-offset-2"
                >
                  重试
                </button>
              </div>
            ) : (
              <div className="space-y-4">
                {/* KPI 行：run 数 / 成功率 / S 级事件数 */}
                <div className="grid grid-cols-3 divide-x">
                  <div className="px-4 text-center">
                    <p className="text-lg font-bold leading-none text-foreground">
                      {riskTrendQ.data?.total_runs ?? 0}
                    </p>
                    <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>Run</p>
                  </div>
                  <div className="px-4 text-center">
                    {/* 无 Run 时成功率为 0/0——渲染成 0% 会与「全部失败」不可分，显示「—」 */}
                    <p
                      className="text-lg font-bold leading-none text-foreground"
                      data-testid="success-rate-kpi"
                    >
                      {riskTrendQ.data?.total_runs === 0
                        ? '—'
                        : `${((riskTrendQ.data?.success_rate ?? 0) * 100).toFixed(0)}%`}
                    </p>
                    <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>成功率</p>
                  </div>
                  <div className="px-4 text-center">
                    <p className={cn(
                      'text-lg font-bold leading-none',
                      (riskTrendQ.data?.s_runs?.length ?? 0) > 0 ? 'text-destructive' : 'text-foreground',
                    )}>
                      {riskTrendQ.data?.s_runs?.length ?? 0}
                    </p>
                    <p className={cn('mt-1 text-[11px]', TEXT.subtitle)}>S 级事件</p>
                  </div>
                </div>

                {/* S 级事件清单（可点进 run） */}
                {(riskTrendQ.data?.s_runs?.length ?? 0) > 0 ? (
                  <div className="space-y-1">
                    {riskTrendQ.data!.s_runs!.map((s) => (
                      <button
                        key={s.run_id}
                        type="button"
                        className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs hover:bg-muted/60"
                        onClick={() => navigate(`/execution/plan-runs/${s.run_id}`)}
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
                    {riskTrendQ.data?.total_runs
                      ? '近 30 天无 S 级事件'
                      : '暂无运行数据——新 Run 派发完成后开始积累'}
                  </p>
                )}
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* 编辑项目（G17 收尾：JIRA 键等登记簿字段的人工修正通道） */}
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
