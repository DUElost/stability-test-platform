import { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useUrlFilterParams } from '@/hooks/useUrlFilterState';
import { useListNavigationState } from '@/hooks/useListBackNavigation';
import { Button } from '@/components/ui/button';
import { FilterSearchInput, FilterWorkbench } from '@/components/ui/filter-bar';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { planKeys } from '@/utils/api/queryKeys';
import { fetchAllPages } from '@/utils/api/paginate';
import { useToast } from '@/hooks/useToast';
import { useConfirm } from '@/hooks/useConfirm';
import { api, toApiError, type Plan } from '@/utils/api';
import type { Specialty } from '@/utils/api/types';
import { PageSkeleton } from '@/components/ui/loading-skeleton';
import { EmptyState, SearchEmptyState } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import {
  AlertTriangle,
  Copy,
  Edit,
  FileText,
  Globe2,
  LayoutTemplate,
  Play,
  Plus,
  Trash2,
} from 'lucide-react';
import TemplatePickerDialog from '@/components/pipeline/TemplatePickerDialog';
import { PageContainer, PageHeader } from '@/components/layout';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { Badge } from '@/components/ui/badge';
import { StateTabs } from '@/components/ui/state-tabs';
import TestSuitesPage from '@/pages/suites/TestSuitesPage';
import { ProjectFilterSelect, ProjectKeyBadge } from '@/components/project/ProjectFilterSelect';
import { DashboardStatCard } from '@/components/dashboard/DashboardStatCard';
import { LAYOUT, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { formatLocalDate } from '@/utils/format';

type PlanScopeFilter = 'all' | 'generic' | 'project';

function SpecialtyContractSummaryCard({
  specialty,
  onCreateFromDefaultTemplate,
}: {
  specialty: Specialty;
  onCreateFromDefaultTemplate: (templateName: string) => void;
}) {
  const contract = specialty.contract;
  if (!contract) return null;

  const offlineText = contract.offline_expected
    ? '允许预期离线（重启 / 关机 / 刷机态不计异常离线）'
    : `异常离线默认阈值 ${Math.round(contract.default_abnormal_offline_seconds / 60)} 分钟（${contract.default_abnormal_offline_seconds}s）`;

  return (
    <div
      data-testid="plan-specialty-summary"
      className="flex shrink-0 flex-col gap-2.5 rounded-lg border border-border bg-card px-4 py-3 sm:flex-row sm:items-center sm:justify-between"
    >
      <div className="min-w-0 space-y-1.5">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className={cn('text-sm font-semibold', TEXT.heading)}>{specialty.display_name}</span>
          <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
            {specialty.key}
          </span>
          <span className={cn('text-xs', TEXT.subtitle)}>{offlineText}</span>
        </div>

        <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
          {contract.requires_standard_presteps && contract.standard_presteps.length > 0 ? (
            <>
              <span className="font-medium text-foreground">
                标准前置（{contract.standard_presteps.length} 步）：
              </span>
              {contract.standard_presteps.map((pre) => (
                <span
                  key={`${pre.stage}-${pre.script_name}`}
                  className="rounded border border-border bg-muted/40 px-1.5 py-0.5 font-mono text-[10px] text-foreground"
                >
                  {pre.script_name} ≥{pre.recommended_min_version}
                </span>
              ))}
            </>
          ) : (
            <span>无强制稳定性标准前置要求</span>
          )}
        </div>
      </div>

      {contract.default_template ? (
        <Button
          size="sm"
          variant="outline"
          data-testid="specialty-default-template-btn"
          onClick={() => onCreateFromDefaultTemplate(contract.default_template!)}
          className="shrink-0 self-start sm:self-center"
        >
          <LayoutTemplate className="mr-1.5 h-3.5 w-3.5" />
          基于默认模板新建
        </Button>
      ) : null}
    </div>
  );
}

interface PlanRowsTableProps {
  plans: Plan[];
  specialtyLabel: (key: string) => string;
  onExecute: (plan: Plan) => void;
  onEdit: (plan: Plan) => void;
  onClone: (plan: Plan) => void;
  onDelete: (plan: Plan) => void;
  isGenericLayer?: boolean;
}

function PlanRowsTable({
  plans,
  specialtyLabel,
  onExecute,
  onEdit,
  onClone,
  onDelete,
  isGenericLayer = false,
}: PlanRowsTableProps) {
  return (
    <div className="overflow-x-auto rounded-lg border border-border">
      <Table className="min-w-[720px]">
        <TableHeader>
          <TableRow className="border-b text-left text-xs text-muted-foreground hover:bg-transparent">
            <TableHead className="h-9 px-3">方案</TableHead>
            <TableHead className="h-9 px-3">专项</TableHead>
            <TableHead className="h-9 px-3">步骤</TableHead>
            <TableHead className="h-9 px-3">更新</TableHead>
            <TableHead className="h-9 px-3 text-right">操作</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {plans.map((plan) => {
            const warningCount = plan.contract_warnings?.length ?? 0;
            const warningSummary = warningCount > 0
              ? plan.contract_warnings!.map((w) => w.message).join('；')
              : undefined;
            return (
              <TableRow
                key={plan.id}
                className="border-b last:border-0 hover:bg-muted/30"
              >
                <TableCell className="max-w-[300px] px-3 py-2.5">
                  <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                    <span className={cn('truncate text-sm font-medium', TEXT.heading)}>
                      {plan.name}
                    </span>
                    {isGenericLayer && (
                      <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                        通用
                      </span>
                    )}
                    {plan.suite_name && (
                      <Badge variant="info" className="px-1.5 py-0.5 text-xs" title="托管模式：已绑定套件">
                        套件:{plan.suite_name}
                      </Badge>
                    )}
                    {plan.next_plan_id != null && (
                      <Badge variant="info" className="px-1.5 py-0.5 text-xs">链式</Badge>
                    )}
                    {warningCount > 0 && (
                      <Badge
                        variant="warning"
                        data-testid={`plan-warnings-badge-${plan.id}`}
                        className="gap-1 px-1.5 py-0.5 text-[11px]"
                        title={warningSummary}
                      >
                        <AlertTriangle className="h-3 w-3" />
                        前置待补齐 ({warningCount})
                      </Badge>
                    )}
                  </div>
                  {plan.description && (
                    <p className={cn('mt-0.5 truncate text-xs', TEXT.caption)}>
                      {plan.description}
                    </p>
                  )}
                  {/* #748：卡片态原有的「创建者」在表格化（606b4350）时丢失；数据一直
                      在（Plan.created_by ← route 读出，见 routes/plans.py）。 */}
                  {plan.created_by && (
                    <p className={cn('mt-0.5 truncate text-xs', TEXT.caption)}>
                      创建者: {plan.created_by}
                    </p>
                  )}
                </TableCell>
                <TableCell className="px-3 py-2.5">
                  {plan.specialty_key ? (
                    <Badge
                      variant="default"
                      className="px-1.5 py-0.5 text-xs"
                      title={plan.specialty_key}
                    >
                      {specialtyLabel(plan.specialty_key)}
                    </Badge>
                  ) : (
                    <span className={cn('text-xs', TEXT.caption)}>—</span>
                  )}
                </TableCell>
                <TableCell className={cn('px-3 py-2.5 text-xs tabular-nums', TEXT.caption)}>
                  {plan.steps?.length ?? 0}
                </TableCell>
                <TableCell className={cn('whitespace-nowrap px-3 py-2.5 text-xs', TEXT.caption)}>
                  {formatLocalDate(plan.updated_at)}
                </TableCell>
                <TableCell className="px-3 py-2.5">
                  <div className="flex items-center justify-end gap-0.5">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onExecute(plan)}
                      title="发起测试"
                      aria-label={`执行 ${plan.name}`}
                    >
                      <Play className="h-4 w-4" />
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onEdit(plan)}
                      title="编辑"
                      aria-label={`编辑 ${plan.name}`}
                    >
                      <Edit className="h-4 w-4" />
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onClone(plan)}
                      title="复制为草稿"
                      aria-label={`复制 ${plan.name} 为草稿`}
                    >
                      <Copy className="h-4 w-4" />
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onDelete(plan)}
                      className={cn(TEXT.destructive, 'hover:text-destructive')}
                      title="删除"
                      aria-label={`删除 ${plan.name}`}
                    >
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </div>
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </div>
  );
}

export default function PlanListPage() {
  const navigate = useNavigate();
  const listNavState = useListNavigationState();
  const toast = useToast();
  const confirmDialog = useConfirm();
  const queryClient = useQueryClient();
  const [templateDialogOpen, setTemplateDialogOpen] = useState(false);
  const [scopeFilter, setScopeFilter] = useState<PlanScopeFilter>('all');
  const { getString, updateParams, clearParams } = useUrlFilterParams();

  // ADR-0029 / D4：页面级筛选与 URL 双向同步（?q= / ?project= / ?specialty= / ?tab=）
  const search = getString('q', '');
  const setSearch = (next: string) => updateParams({ q: next || undefined });
  const projectKey = getString('project', '') || undefined;
  const setProjectKey = (next: string | undefined) => updateParams({ project: next || undefined });
  const specialtyKey = getString('specialty', '') || undefined;
  const activeTab = getString('tab', '') === 'suites' ? 'suites' : 'plans';
  const showSuiteTabs = specialtyKey === 'mtbf' || activeTab === 'suites';

  // #3195：按服务端 total 翻页取全量，页大小取后端 le 上限 200；筛选参数随每一页透传。
  const {
    data: plans,
    isLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    queryKey: planKeys.list(200, projectKey, specialtyKey),
    enabled: activeTab === 'plans',
    queryFn: () =>
      fetchAllPages(
        (skip, limit) => api.plans.list(skip, limit, projectKey, specialtyKey),
        200,
      ).then((res) => res.items),
  });

  const isProject404 = isError && toApiError(error).status === 404;

  // ADR-0072 D4.1：GET /api/v1/specialties 驱动 8 专项一级切换与只读契约摘要
  const { data: specialties } = useQuery({
    queryKey: ['specialties'],
    queryFn: () => api.plans.listSpecialties(),
  });

  const sortedSpecialties = useMemo(
    () => [...(specialties ?? [])].sort((a, b) => a.sort_order - b.sort_order),
    [specialties],
  );

  const selectedSpecialty = useMemo(
    () => (specialtyKey ? sortedSpecialties.find((s) => s.key === specialtyKey) : undefined),
    [sortedSpecialties, specialtyKey],
  );

  const specialtyTabItems = useMemo(
    () => [
      { key: 'all', label: '全部专项', testId: 'plan-specialty-tab-all' },
      ...sortedSpecialties.map((s) => ({
        key: s.key,
        label: s.display_name,
        testId: `plan-specialty-tab-${s.key}`,
      })),
    ],
    [sortedSpecialties],
  );

  const handleSpecialtyTabChange = (nextKey: string) => {
    if (nextKey === 'all') {
      updateParams({ specialty: null, tab: null });
      return;
    }
    updateParams({
      specialty: nextKey,
      ...(nextKey !== 'mtbf' ? { tab: null } : {}),
    });
  };

  const {
    data: templates,
    isLoading: templatesLoading,
    isError: templatesIsError,
    error: templatesError,
    refetch: refetchTemplates,
  } = useQuery({
    queryKey: planKeys.templates(),
    queryFn: () => api.pipeline.listTemplates(),
    enabled: templateDialogOpen,
    staleTime: 60_000,
  });

  const specialtyLabel = useMemo(() => {
    const byKey = new Map(sortedSpecialties.map((s) => [s.key, s.display_name]));
    return (key: string) => byKey.get(key) ?? key;
  }, [sortedSpecialties]);

  const deleteMutation = useMutation({
    mutationFn: (plan: Plan) => api.plans.delete(plan.id, plan.updated_at),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: planKeys.allLists() });
      toast.success('Plan 已删除');
    },
    onError: (err: unknown) => toast.error(toApiError(err).message),
  });

  const filtered = useMemo(() => {
    if (!plans) return [];
    const q = search.toLowerCase();
    return plans.filter((p) => {
      if (q && !p.name.toLowerCase().includes(q) && !(p.description || '').toLowerCase().includes(q)) {
        return false;
      }
      if (scopeFilter === 'generic' && p.project_key) return false;
      if (scopeFilter === 'project' && !p.project_key) return false;
      return true;
    });
  }, [plans, search, scopeFilter]);

  const handleDelete = async (plan: Plan) => {
    const ok = await confirmDialog({
      title: '删除 Plan',
      description: `确定删除 "${plan.name}"？此操作不可撤销。`,
      variant: 'destructive',
    });
    if (ok) deleteMutation.mutate(plan);
  };

  const stats = useMemo(() => {
    const list = plans ?? [];
    const genericCount = list.filter((p) => !p.project_key).length;
    return {
      total: list.length,
      generic: genericCount,
      projectSpecific: list.length - genericCount,
    };
  }, [plans]);

  // B19 W2-U3：按「通用方案（project_key=null）」与「项目特化方案（按 project_key 分组）」清晰分层
  const { genericPlans, projectGroups } = useMemo(() => {
    const generic: Plan[] = [];
    const byProject = new Map<string, Plan[]>();
    for (const plan of filtered) {
      if (!plan.project_key) {
        generic.push(plan);
        continue;
      }
      const list = byProject.get(plan.project_key) ?? [];
      list.push(plan);
      byProject.set(plan.project_key, list);
    }
    return {
      genericPlans: generic,
      projectGroups: Array.from(byProject.entries()),
    };
  }, [filtered]);

  const newPlanTarget = useMemo(() => {
    const params = new URLSearchParams();
    if (specialtyKey) params.set('specialty', specialtyKey);
    if (projectKey) params.set('project', projectKey);
    const qs = params.toString();
    return qs ? `/orchestration/plans/new?${qs}` : '/orchestration/plans/new';
  }, [specialtyKey, projectKey]);

  return (
    <PageContainer width="content" className={LAYOUT.pageGap}>
      <PageHeader
        title={ENTITY_LABELS.plan}
        subtitle="按 8 专项维护通用与项目方案"
        action={
          activeTab === 'plans' ? (
            <div className="flex shrink-0 items-center gap-2">
              <Button
                size="sm"
                variant="outline"
                onClick={() => setTemplateDialogOpen(true)}
                data-testid="create-from-template-btn"
                className="shrink-0"
              >
                <LayoutTemplate className="mr-1.5 h-4 w-4" /> 从模板创建
              </Button>
              <Button
                size="sm"
                onClick={() => navigate(newPlanTarget, { state: listNavState })}
                className="shrink-0"
              >
                <Plus className="mr-1.5 h-4 w-4" /> 新建 Plan
              </Button>
            </div>
          ) : undefined
        }
      />

      {/* B19 W2-U3：8 专项一级切换（真源 GET /api/v1/specialties）；shrink-0 防 flex-col 高度受限时纵向压扁 */}
      <StateTabs
        items={specialtyTabItems}
        activeKey={specialtyKey ?? 'all'}
        onChange={handleSpecialtyTabChange}
        testId="plan-specialty-tabs"
        ariaLabel="按专项切换测试方案"
        className="shrink-0"
      />

      {showSuiteTabs && (
        <StateTabs
          variant="segmented"
          items={[
            { key: 'plans', label: ENTITY_LABELS.plan, testId: 'plan-list-tab-plans' },
            { key: 'suites', label: ENTITY_LABELS.testSuite, testId: 'plan-list-tab-suites' },
          ]}
          activeKey={activeTab}
          onChange={(key) => {
            if (key === 'suites') {
              updateParams({ specialty: 'mtbf', tab: 'suites' });
            } else {
              updateParams({ tab: null });
            }
          }}
          testId="plan-list-mtbf-tabs"
          ariaLabel="测试方案与用例套件切换"
          className="shrink-0"
        />
      )}

      {activeTab === 'suites' ? (
        <TestSuitesPage embedded />
      ) : (
        <>
          {selectedSpecialty && (
            <SpecialtyContractSummaryCard
              specialty={selectedSpecialty}
              onCreateFromDefaultTemplate={(tplName) => {
                const params = new URLSearchParams({ template: tplName });
                if (projectKey) params.set('project', projectKey);
                navigate(`/orchestration/plans/new?${params.toString()}`, {
                  state: listNavState,
                });
              }}
            />
          )}

          <div className="grid shrink-0 grid-cols-3 gap-4">
            <DashboardStatCard label="Plan 总数" value={stats.total} />
            <DashboardStatCard label="通用方案" value={stats.generic} />
            <DashboardStatCard label="项目特化" value={stats.projectSpecific} />
          </div>

          <FilterWorkbench
            headerLeft={
              <span className="text-xs font-medium tabular-nums text-muted-foreground">
                共 {filtered.length} 个方案
              </span>
            }
            hasAnyActiveFilter={Boolean(search || projectKey || specialtyKey || scopeFilter !== 'all')}
            onResetAll={() => {
              setScopeFilter('all');
              clearParams(['q', 'project', 'specialty', 'tab']);
            }}
          >
            <div className="flex flex-wrap items-center gap-2.5">
              <FilterSearchInput
                id="plan-search"
                value={search}
                onChange={setSearch}
                placeholder="搜索 Plan 名称或描述..."
                ariaLabel="搜索 Plan"
                testId="plan-search"
                className="min-w-[200px] flex-1 sm:max-w-sm"
              />
              <ProjectFilterSelect
                value={projectKey}
                onChange={setProjectKey}
                className="w-full sm:w-44"
                testId="plan-project-filter"
              />
              <div
                role="group"
                aria-label="方案归属范围筛选"
                data-testid="plan-scope-filter"
                className="inline-flex items-center rounded-md border border-border bg-muted/40 p-0.5 text-xs"
              >
                {(
                  [
                    { key: 'all', label: '全部范围' },
                    { key: 'generic', label: '仅通用' },
                    { key: 'project', label: '仅项目特化' },
                  ] as const
                ).map((item) => (
                  <button
                    key={item.key}
                    type="button"
                    data-testid={`plan-scope-${item.key}`}
                    aria-pressed={scopeFilter === item.key}
                    onClick={() => setScopeFilter(item.key)}
                    className={cn(
                      'rounded px-2.5 py-1 font-medium transition-colors',
                      scopeFilter === item.key
                        ? 'bg-background text-foreground shadow-sm'
                        : 'text-muted-foreground hover:text-foreground',
                    )}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
            </div>
          </FilterWorkbench>

          {isLoading ? (
            <PageSkeleton>
              <PageSkeleton.Cards count={3} />
            </PageSkeleton>
          ) : isError ? (
            <ErrorState
              title={isProject404 ? '项目不存在' : '加载 Plan 列表失败'}
              description={isProject404
                ? `项目 "${projectKey}" 不存在，请清除筛选或核对 key`
                : toApiError(error).message || '请检查网络连接或稍后重试'}
              onRetry={isProject404 ? undefined : () => void refetch()}
              action={isProject404 ? (
                <Button variant="outline" onClick={() => setProjectKey(undefined)}>
                  清除项目筛选
                </Button>
              ) : undefined}
            />
          ) : filtered.length === 0 ? (
            search ? (
              <SearchEmptyState keyword={search} />
            ) : (
              <EmptyState
                title="还没有 Plan"
                description={
                  specialtyKey
                    ? `当前「${specialtyLabel(specialtyKey)}」专项下暂无匹配方案`
                    : '创建您的第一个测试方案'
                }
                icon={<FileText className="h-16 w-16" />}
                action={
                  <Button onClick={() => navigate(newPlanTarget, { state: listNavState })}>
                    <Plus className="mr-2 h-4 w-4" /> 新建 Plan
                  </Button>
                }
              />
            )
          ) : (
            <div className="space-y-5">
              {genericPlans.length > 0 && (
                <section className="space-y-2" data-testid="plan-layer-generic">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className={cn('flex items-center gap-2 text-xs font-semibold tracking-wide', TEXT.subtitle)}>
                      <Globe2 className="h-3.5 w-3.5 text-primary" />
                      <span>通用方案</span>
                      <span className="font-normal">（{genericPlans.length}）</span>
                    </h3>
                    <span className={cn('text-[11px]', TEXT.caption)}>
                      跨项目复用 · 派发至单一 ACTIVE 项目设备时自动命中项目日志预设
                    </span>
                  </div>
                  <PlanRowsTable
                    plans={genericPlans}
                    specialtyLabel={specialtyLabel}
                    isGenericLayer
                    onExecute={(plan) => navigate(`/execution/plan-execute?plan=${plan.id}`)}
                    onEdit={(plan) => navigate(`/orchestration/plans/${plan.id}`, { state: listNavState })}
                    onClone={(plan) => navigate(`/orchestration/plans/new?clone=${plan.id}`, { state: listNavState })}
                    onDelete={(plan) => void handleDelete(plan)}
                  />
                </section>
              )}

              {projectGroups.length > 0 && (
                <div className="space-y-4" data-testid="plan-layer-project">
                  {projectGroups.map(([groupKey, groupPlans]) => (
                    <section key={groupKey} className="space-y-2" data-testid={`plan-group-${groupKey}`}>
                      <h3 className={cn('flex items-center gap-2 text-xs font-semibold uppercase tracking-wide', TEXT.subtitle)}>
                        <ProjectKeyBadge projectKey={groupKey} />
                        <span>{groupKey}</span>
                        <span className="font-normal">（{groupPlans.length}）</span>
                      </h3>
                      <PlanRowsTable
                        plans={groupPlans}
                        specialtyLabel={specialtyLabel}
                        onExecute={(plan) => navigate(`/execution/plan-execute?plan=${plan.id}`)}
                        onEdit={(plan) => navigate(`/orchestration/plans/${plan.id}`, { state: listNavState })}
                        onClone={(plan) => navigate(`/orchestration/plans/new?clone=${plan.id}`, { state: listNavState })}
                        onDelete={(plan) => void handleDelete(plan)}
                      />
                    </section>
                  ))}
                </div>
              )}
            </div>
          )}

          <TemplatePickerDialog
            open={templateDialogOpen}
            onOpenChange={setTemplateDialogOpen}
            templates={templates ?? []}
            isLoading={templatesLoading}
            isError={templatesIsError}
            errorMessage={templatesIsError ? toApiError(templatesError).message : undefined}
            onRetry={() => void refetchTemplates()}
            specialties={sortedSpecialties}
            initialSpecialtyKey={specialtyKey}
            onSelectTemplate={(tpl) => {
              navigate(`/orchestration/plans/new?template=${encodeURIComponent(tpl.name)}`, { state: listNavState });
            }}
          />
        </>
      )}
    </PageContainer>
  );
}
