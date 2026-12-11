import { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { FolderKanban, Layers, Link2, Play, Plus, X } from 'lucide-react';
import { PageContainer, PageHeader } from '@/components/layout';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader } from '@/components/ui/card';
import { EmptyState } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import { PageSkeleton } from '@/components/ui/loading-skeleton';
import { StateTabs } from '@/components/ui/state-tabs';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { LAYOUT, STAT, TEXT } from '@/design-system/tokens';
import { useAuthSession } from '@/hooks/useAuthSession';
import { useConfirm } from '@/hooks/useConfirm';
import { useListNavigationState } from '@/hooks/useListBackNavigation';
import { useToast } from '@/hooks/useToast';
import { useUrlFilterParams } from '@/hooks/useUrlFilterState';
import { cn } from '@/lib/utils';
import { api, toApiError } from '@/utils/api';
import { projectKeys } from '@/utils/api/queryKeys';
import type {
  ProjectCreateInput,
  ProjectMapPreview,
  ProjectMatchType,
  ProjectSummary,
} from '@/utils/api/types';
import CreateProjectDialog from './components/CreateProjectDialog';
import InventoryModelsTable from './components/InventoryModelsTable';
import MapModelsDialog from './components/MapModelsDialog';
import { FACET_FIELDS, FACET_LABEL, type FacetField } from './facetFields';

type ProjectsTabKey = 'projects' | 'models';

function resolveTab(raw: string): ProjectsTabKey {
  return raw === 'models' ? 'models' : 'projects';
}

function facetChipClass(active: boolean): string {
  return cn(
    'rounded-full border px-2.5 py-0.5 text-xs transition-colors',
    active
      ? 'border-primary/40 bg-accent font-medium text-foreground'
      : 'border-border text-muted-foreground hover:bg-accent hover:text-foreground',
  );
}

/** 字段匹配：platforms 数组含 filter；其余标量相等。 */
function facetMatches(p: ProjectSummary, field: FacetField, filter: string): boolean {
  const v = p[field];
  if (Array.isArray(v)) return v.includes(filter);
  return v === filter;
}

function facetOptions(projects: ProjectSummary[], field: FacetField): string[] {
  const values = new Set<string>();
  for (const p of projects) {
    const v = p[field];
    if (Array.isArray(v)) {
      for (const item of v) values.add(item);
    } else if (v) {
      values.add(v);
    }
  }
  return Array.from(values).sort();
}

export default function ProjectsPage() {
  const navigate = useNavigate();
  const listNavState = useListNavigationState();
  const toast = useToast();
  const confirmDialog = useConfirm();
  const queryClient = useQueryClient();
  const sessionQ = useAuthSession();
  const isAdmin = sessionQ.data?.role === 'admin';
  const { getString, updateParams } = useUrlFilterParams();

  const tab = resolveTab(getString('tab', 'projects'));
  const setTab = (next: ProjectsTabKey) => {
    updateParams({ tab: next === 'projects' ? undefined : next });
  };

  const [facetFilters, setFacetFilters] = useState<Partial<Record<FacetField, string>>>({});
  // #709：默认只列 ACTIVE 项目；ARCHIVED/全部 作为复查入口显式切换。
  const [statusFilter, setStatusFilter] = useState<'ACTIVE' | 'ARCHIVED' | 'ALL'>('ACTIVE');
  const [selectedModels, setSelectedModels] = useState<string[]>([]);
  const [createOpen, setCreateOpen] = useState(false);
  const [mapOpen, setMapOpen] = useState(false);
  const [mapPreview, setMapPreview] = useState<ProjectMapPreview | null>(null);

  const { data: projects, isLoading, isError, error, refetch } = useQuery({
    queryKey: projectKeys.list(),
    queryFn: () => api.projects.list(),
  });

  const inventoryQ = useQuery({
    queryKey: projectKeys.inventoryModels(),
    queryFn: () => api.projects.inventoryModels(),
    enabled: tab === 'models',
  });

  const summaryQ = useQuery({
    queryKey: projectKeys.inventorySummary(),
    queryFn: () => api.projects.inventorySummary(),
  });

  // ADR-0029 P0：SEED 待转正队列（P1 脚本灌入的归属标签）
  const seedQ = useQuery({
    queryKey: projectKeys.seed(),
    queryFn: () => api.projects.listSeed(),
  });

  const promoteMutation = useMutation({
    mutationFn: (projectKey: string) => api.projects.promoteSeed(projectKey),
    onSuccess: (promoted) => {
      void queryClient.invalidateQueries({ queryKey: projectKeys.list() });
      void queryClient.invalidateQueries({ queryKey: projectKeys.seed() });
      void queryClient.invalidateQueries({ queryKey: projectKeys.inventoryModels() });
      void queryClient.invalidateQueries({ queryKey: projectKeys.inventorySummary() });
      toast.success(`已转正 ${promoted.project_key}`);
    },
    onError: (err: unknown) => {
      toast.error(`转正失败: ${toApiError(err).message}`);
    },
  });

  const handlePromote = async (seed: ProjectSummary) => {
    const ok = await confirmDialog({
      title: '转为人工项目',
      description: `将「${seed.display_name}」转为人工项目？其 ${seed.device_count} 台设备归属不变。`,
      confirmText: '确认转正',
    });
    if (!ok) return;
    promoteMutation.mutate(seed.project_key);
  };

  // #644 P2-7：SEED 显式放弃（退场路径）——归档后从待转正队列消失。
  const abandonSeedMutation = useMutation({
    mutationFn: (projectKey: string) => api.projects.archive(projectKey),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: projectKeys.seed() });
      toast.success('已放弃该回填标签');
    },
    onError: (err: unknown) => {
      toast.error(`放弃失败: ${toApiError(err).message}`);
    },
  });

  const handleAbandonSeed = async (seed: ProjectSummary) => {
    const ok = await confirmDialog({
      title: '放弃回填标签',
      description: `放弃回填标签「${seed.display_name}」？其 ${seed.device_count} 台设备不受影响（型号归属由 project_model 成员行决定），标签将从待转正队列移除。`,
      variant: 'destructive',
      confirmText: '确认放弃',
    });
    if (!ok) return;
    abandonSeedMutation.mutate(seed.project_key);
  };

  const invalidateProjects = () => {
    void queryClient.invalidateQueries({ queryKey: projectKeys.list() });
    void queryClient.invalidateQueries({ queryKey: projectKeys.inventoryModels() });
    void queryClient.invalidateQueries({ queryKey: projectKeys.inventorySummary() });
  };

  const createMutation = useMutation({
    mutationFn: (payload: ProjectCreateInput) => api.projects.create(payload),
    onSuccess: (created) => {
      invalidateProjects();
      setCreateOpen(false);
      toast.success(`已创建 ${created.project_key}`);
    },
    onError: (err: unknown) => {
      toast.error(`创建项目失败: ${toApiError(err).message}`);
    },
  });

  const previewMutation = useMutation({
    mutationFn: ({
      projectKey,
      reassign,
      values,
      matchType,
    }: {
      projectKey: string;
      reassign: boolean;
      values: string[];
      matchType: ProjectMatchType;
    }) => api.projects.mapPreview(projectKey, values, reassign, matchType),
    onSuccess: (preview) => setMapPreview(preview),
    onError: (err: unknown) => {
      toast.error(`预览失败: ${toApiError(err).message}`);
    },
  });

  const applyMutation = useMutation({
    mutationFn: ({
      projectKey,
      reassign,
      values,
      matchType,
    }: {
      projectKey: string;
      reassign: boolean;
      values: string[];
      matchType: ProjectMatchType;
    }) => api.projects.mapApply(projectKey, values, reassign, matchType),
    onSuccess: (preview) => {
      invalidateProjects();
      setMapOpen(false);
      setMapPreview(null);
      setSelectedModels([]);
      toast.success(`已映射 ${preview.models.join('、')}，归入 ${preview.will_assign} 台`);
    },
    onError: (err: unknown) => {
      toast.error(`映射失败: ${toApiError(err).message}`);
    },
  });

  const filtered = useMemo(() => {
    if (!projects) return [];
    return projects.filter(
      (p) =>
        (statusFilter === 'ALL' || p.status === statusFilter) &&
        FACET_FIELDS.every((f) => !facetFilters[f] || facetMatches(p, f, facetFilters[f])),
    );
  }, [projects, facetFilters, statusFilter]);

  const activeFacetCount = Object.values(facetFilters).filter(Boolean).length;

  const totals = useMemo(() => {
    if (!projects) return { projects: 0, devices: 0, running: 0 };
    return {
      projects: projects.length,
      devices: projects.reduce((sum, p) => sum + p.device_count, 0),
      running: projects.reduce((sum, p) => sum + p.running_run_count, 0),
    };
  }, [projects]);

  const unassignedCount = summaryQ.data?.unassigned_devices ?? 0;
  const seedCount = (seedQ.data ?? []).length;
  const modelsAttentionCount = unassignedCount + seedCount;

  const tabItems = [
    {
      key: 'projects',
      label: projects ? `项目列表（${projects.length}）` : '项目列表',
      testId: 'projects-tab-list',
    },
    {
      key: 'models',
      label:
        modelsAttentionCount > 0
          ? `机型归属管理（${modelsAttentionCount}）`
          : '机型归属管理',
      testId: 'projects-tab-models',
    },
  ];

  return (
    <PageContainer width="content" className={LAYOUT.pageGap}>
      <PageHeader
        title={ENTITY_LABELS.project}
        action={
          isAdmin ? (
            <Button
              size="sm"
              data-testid="create-project-open"
              onClick={() => setCreateOpen(true)}
            >
              <Plus className="mr-1.5 h-4 w-4" />
              新建项目
            </Button>
          ) : undefined
        }
      />

      {/* KPI 带：稀疏数字条，待归属优先 */}
      <Card data-testid="kpi-strip" className="shrink-0">
        <CardContent className="py-3.5">
          <div className="grid grid-cols-3 divide-x divide-border">
            <button
              type="button"
              onClick={() => setTab('models')}
              className="px-4 text-left transition-colors hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded-l-md"
              aria-label="切换至机型归属管理"
            >
              <p className={STAT.label}>待归属设备</p>
              <p
                className={cn(
                  STAT.value,
                  'mt-2 text-2xl',
                  summaryQ.isError
                    ? 'text-muted-foreground'
                    : unassignedCount > 0
                      ? 'text-warning'
                      : 'text-success',
                )}
              >
                {summaryQ.isError ? '—' : (summaryQ.data?.unassigned_devices ?? '—')}
              </p>
            </button>
            <div className="px-4">
              <p className={STAT.label}>人工项目</p>
              <p className={cn(STAT.value, 'mt-2 text-2xl')}>
                {isLoading || isError ? '—' : totals.projects}
              </p>
            </div>
            <div className="px-4">
              <p className={STAT.label}>在跑专项任务</p>
              <p
                className={cn(
                  STAT.value,
                  'mt-2 text-2xl',
                  !isLoading && !isError && totals.running > 0 ? 'text-success' : undefined,
                )}
              >
                {isLoading || isError ? '—' : totals.running}
              </p>
            </div>
          </div>
        </CardContent>
      </Card>

      <StateTabs
        items={tabItems}
        activeKey={tab}
        onChange={(next) => setTab(resolveTab(next))}
        testId="projects-tabs"
        ariaLabel="项目管理视图切换"
        className="shrink-0"
      />

      {tab === 'projects' ? (
        <section aria-label="人工项目" className="space-y-3" data-testid="projects-list-panel">
          <div className="flex flex-wrap items-center justify-between gap-2">
            {/* #709：生命周期筛选，默认 ACTIVE；归档项目经此复查/解档 */}
            <div
              role="group"
              aria-label="生命周期筛选"
              className="flex flex-wrap items-center gap-1.5"
            >
              <span className={cn('mr-0.5 text-xs', TEXT.subtitle)}>生命周期</span>
              {([
                ['ACTIVE', '在用'],
                ['ARCHIVED', '已归档'],
                ['ALL', '全部'],
              ] as const).map(([value, label]) => (
                <button
                  key={value}
                  type="button"
                  data-testid={`status-${value}`}
                  aria-pressed={statusFilter === value}
                  onClick={() => setStatusFilter(value)}
                  className={facetChipClass(statusFilter === value)}
                >
                  {label}
                </button>
              ))}
            </div>
            <p className={cn('text-xs', TEXT.subtitle)}>
              点击卡片进入项目覆盖矩阵与配置
            </p>
          </div>

          {/* facet 筛选：chip 单选（点选中值过滤，选「全部」恢复） */}
          <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
            {FACET_FIELDS.map((field) => (
              <div
                key={field}
                role="group"
                aria-label={`${FACET_LABEL[field]}筛选`}
                className="flex flex-wrap items-center gap-1.5"
              >
                <span className={cn('mr-0.5 text-xs', TEXT.subtitle)}>
                  {FACET_LABEL[field]}
                </span>
                <button
                  type="button"
                  data-testid={`facet-${field}-all`}
                  aria-pressed={!facetFilters[field]}
                  onClick={() => setFacetFilters((prev) => ({ ...prev, [field]: undefined }))}
                  className={facetChipClass(!facetFilters[field])}
                >
                  全部
                </button>
                {facetOptions(projects ?? [], field).map((value) => (
                  <button
                    key={value}
                    type="button"
                    data-testid={`facet-${field}-${value}`}
                    aria-pressed={facetFilters[field] === value}
                    onClick={() =>
                      setFacetFilters((prev) => ({
                        ...prev,
                        [field]: prev[field] === value ? undefined : value,
                      }))
                    }
                    className={facetChipClass(facetFilters[field] === value)}
                  >
                    {value}
                  </button>
                ))}
              </div>
            ))}
          </div>

          {activeFacetCount > 0 && (
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className={TEXT.subtitle}>命中 {filtered.length} 个：</span>
              {Object.entries(facetFilters)
                .filter(([, v]) => v)
                .map(([k, v]) => (
                  <Badge key={k} variant="secondary" className="gap-1 py-1 pl-2.5 pr-1">
                    {FACET_LABEL[k as FacetField]}: {v}
                    <button
                      type="button"
                      aria-label={`清除${FACET_LABEL[k as FacetField]}筛选`}
                      data-testid={`facet-clear-${k}`}
                      className="rounded-full p-0.5 hover:bg-muted"
                      onClick={() => setFacetFilters((prev) => ({ ...prev, [k]: undefined }))}
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </Badge>
                ))}
              <button
                type="button"
                data-testid="facet-clear-all"
                onClick={() => setFacetFilters({})}
                className={cn(TEXT.subtitle, 'underline-offset-2 hover:underline')}
              >
                清空全部
              </button>
            </div>
          )}

          {isLoading ? (
            <PageSkeleton.Cards count={3} layout="grid" />
          ) : isError ? (
            <ErrorState
              title="加载项目失败"
              description={(error as Error)?.message || '请检查网络连接或稍后重试'}
              onRetry={() => void refetch()}
            />
          ) : filtered.length === 0 && !projects?.length ? (
            <EmptyState
              title="暂无项目"
              description="点击右上角「新建项目」创建第一个项目；再到「机型归属管理」页签把设备型号归入项目。"
              icon={<FolderKanban className="w-16 h-16" />}
            />
          ) : filtered.length === 0 ? (
            <EmptyState
              title="没有匹配的项目"
              description="点击筛选项的「全部」或清空全部后重试。"
              icon={<Layers className="w-16 h-16" />}
            />
          ) : (
            <div className="grid grid-cols-1 gap-5 md:grid-cols-2 xl:grid-cols-3">
              {filtered.map((project) => (
                <Card
                  key={project.project_key}
                  data-testid="project-card"
                  role="button"
                  tabIndex={0}
                  className="cursor-pointer transition-colors hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  onClick={() =>
                    navigate(`/projects/${project.project_key}`, { state: listNavState })
                  }
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault();
                      navigate(`/projects/${project.project_key}`, { state: listNavState });
                    }
                  }}
                >
                  <CardContent className="py-5">
                    <div className="flex items-start justify-between gap-3">
                      <div className="flex min-w-0 items-start gap-3">
                        <div
                          data-testid={`project-avatar-${project.project_key}`}
                          aria-hidden
                          className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-sm font-semibold text-primary"
                        >
                          {project.display_name.slice(0, 1).toUpperCase()}
                        </div>
                        <div className="min-w-0">
                          <h3 className={cn('truncate font-medium', TEXT.heading)}>
                            {project.display_name}
                          </h3>
                          <p className={cn('font-mono text-xs', TEXT.subtitle)}>
                            {project.project_key}
                          </p>
                        </div>
                      </div>
                      <div className="shrink-0 text-right">
                        <p className={cn(STAT.value, 'text-2xl')}>{project.device_count}</p>
                        <p className={cn('mt-1', STAT.label)}>台设备</p>
                      </div>
                    </div>

                    <div className="mt-3 flex flex-wrap items-center gap-2">
                      {project.status === 'ARCHIVED' ? (
                        <Badge variant="secondary" className="text-[11px] font-normal">
                          已归档
                        </Badge>
                      ) : project.running_run_count > 0 ? (
                        <Badge variant="success" className="text-[11px] font-normal">
                          {project.running_run_count} 在跑
                        </Badge>
                      ) : (
                        <Badge variant="outline" className="text-[11px] font-normal">
                          空闲
                        </Badge>
                      )}
                      {FACET_FIELDS.map((field) => {
                        const value = project[field];
                        if (Array.isArray(value)) {
                          if (value.length === 0) return null;
                          return (
                            <Badge
                              key={field}
                              variant="outline"
                              className="text-[11px] font-normal"
                            >
                              {FACET_LABEL[field]}: {value.join('、')}
                            </Badge>
                          );
                        }
                        if (!value) return null;
                        return (
                          <Badge
                            key={field}
                            variant="outline"
                            className="text-[11px] font-normal"
                          >
                            {FACET_LABEL[field]}: {value}
                          </Badge>
                        );
                      })}
                    </div>

                    {(project.match_models ?? []).length > 0 ? (
                      <p
                        className={cn(
                          'mt-2 truncate font-mono text-[11px]',
                          TEXT.subtitle,
                        )}
                        title={(project.match_models ?? []).join(' · ')}
                      >
                        映射型号：{(project.match_models ?? []).join(' · ')}
                      </p>
                    ) : null}
                    {(project.match_products ?? []).length > 0 ? (
                      <p
                        className={cn(
                          'mt-1 truncate font-mono text-[11px]',
                          TEXT.subtitle,
                        )}
                        title={(project.match_products ?? []).join(' · ')}
                        data-testid="project-match-products"
                      >
                        映射产品：{(project.match_products ?? []).join(' · ')}
                      </p>
                    ) : null}

                    {project.status === 'ACTIVE' ? (
                      <div className="mt-3 flex items-center justify-end border-t border-border/60 pt-2.5">
                        <Button
                          size="sm"
                          variant="ghost"
                          className="h-7 px-2 text-xs"
                          data-testid={`project-quick-launch-${project.project_key}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            navigate(
                              `/execution/plan-execute?project=${encodeURIComponent(project.project_key)}`,
                            );
                          }}
                        >
                          <Play className="mr-1 h-3 w-3" />
                          发起测试
                        </Button>
                      </div>
                    ) : null}
                  </CardContent>
                </Card>
              ))}
            </div>
          )}
        </section>
      ) : (
        <div className="space-y-4" data-testid="projects-models-panel">
          {/* ── 归属规则（规则目标 vs 实际台数） ────────── */}
          <Card data-testid="inventory-section">
            <CardHeader className="pb-3">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className={cn('text-sm font-medium', TEXT.heading)}>归属规则</h2>
                  <p className={cn('mt-0.5 text-xs', TEXT.subtitle)}>
                    勾选型号批量归入项目（ADR-0029 v2.7 支持 product 优先、model 回退）；规则目标与实际台数不一致（⚠）即页面待办
                  </p>
                </div>
                {isAdmin ? (
                  <Button
                    size="sm"
                    variant="outline"
                    data-testid="map-models-open"
                    onClick={() => {
                      setMapPreview(null);
                      setMapOpen(true);
                    }}
                  >
                    <Link2 className="mr-1.5 h-4 w-4" />
                    映射所选型号{selectedModels.length ? `（${selectedModels.length}）` : ''}
                  </Button>
                ) : null}
              </div>
            </CardHeader>
            <CardContent>
              <InventoryModelsTable
                models={inventoryQ.data}
                summary={summaryQ.data}
                selectedModels={selectedModels}
                onSelectedModelsChange={setSelectedModels}
                isLoading={inventoryQ.isLoading}
                isError={inventoryQ.isError}
                errorMessage={(inventoryQ.error as Error)?.message}
                onRetry={() => {
                  void inventoryQ.refetch();
                  void summaryQ.refetch();
                }}
              />
            </CardContent>
          </Card>

          {/* ── 次区块：SEED 待转正队列 ────────────────────────── */}
          {(seedQ.data ?? []).length > 0 && (
            <Card data-testid="seed-queue">
              <CardHeader className="pb-3">
                <div>
                  <h2 className={cn('text-sm font-medium', TEXT.heading)}>
                    待转正（SEED 回填）
                  </h2>
                  <p className={cn('mt-0.5 text-xs', TEXT.subtitle)}>
                    P1 脚本灌入的归属标签；转正为人工项目后出现在项目列表与筛选下拉，
                    持有设备按型号预填归属规则
                  </p>
                </div>
              </CardHeader>
              <CardContent>
                <div className="space-y-2">
                  {seedQ.data?.map((seed) => (
                    <div
                      key={seed.project_key}
                      className="flex items-center justify-between gap-3 rounded-lg border px-3 py-2"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="truncate text-sm font-medium">
                            {seed.display_name}
                          </span>
                          <span className="shrink-0 font-mono text-xs text-muted-foreground">
                            {seed.project_key}
                          </span>
                        </div>
                        <p className="mt-0.5 text-xs text-muted-foreground">
                          {seed.device_count} 台设备
                          {(seed.match_models ?? []).length > 0
                            ? ` · ${(seed.match_models ?? []).length} 个型号`
                            : ''}
                        </p>
                      </div>
                      {seed.project_key === 'LEGACY' ? (
                        <div className="flex shrink-0 items-center gap-2">
                          <span
                            className="text-xs text-muted-foreground"
                            title="无型号设备兜底"
                          >
                            兜底标签
                          </span>
                          {isAdmin && (
                            <Button
                              size="sm"
                              variant="ghost"
                              data-testid={`seed-abandon-${seed.project_key}`}
                              disabled={abandonSeedMutation.isPending}
                              onClick={() => void handleAbandonSeed(seed)}
                            >
                              放弃
                            </Button>
                          )}
                        </div>
                      ) : isAdmin ? (
                        <div className="flex shrink-0 items-center gap-2">
                          <Button
                            size="sm"
                            variant="outline"
                            data-testid={`seed-promote-${seed.project_key}`}
                            disabled={promoteMutation.isPending}
                            onClick={() => void handlePromote(seed)}
                          >
                            转为项目
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            data-testid={`seed-abandon-${seed.project_key}`}
                            disabled={abandonSeedMutation.isPending}
                            onClick={() => void handleAbandonSeed(seed)}
                          >
                            放弃
                          </Button>
                        </div>
                      ) : null}
                    </div>
                  ))}
                </div>
              </CardContent>
            </Card>
          )}
        </div>
      )}

      <CreateProjectDialog
        isOpen={createOpen}
        isSubmitting={createMutation.isPending}
        onClose={() => setCreateOpen(false)}
        onSubmit={(payload) => createMutation.mutate(payload)}
      />
      <MapModelsDialog
        isOpen={mapOpen}
        models={selectedModels}
        projects={projects ?? []}
        preview={mapPreview}
        isPreviewing={previewMutation.isPending}
        isSubmitting={applyMutation.isPending}
        onClose={() => {
          setMapOpen(false);
          setMapPreview(null);
        }}
        onInvalidatePreview={() => setMapPreview(null)}
        onPreview={(projectKey, reassign, values, matchType) =>
          previewMutation.mutate({ projectKey, reassign, values, matchType })
        }
        onApply={(projectKey, reassign, values, matchType) =>
          applyMutation.mutate({ projectKey, reassign, values, matchType })
        }
      />
    </PageContainer>
  );
}
