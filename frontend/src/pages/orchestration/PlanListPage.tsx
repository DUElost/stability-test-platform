import { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useUrlFilterParams } from '@/hooks/useUrlFilterState';
import { useListNavigationState } from '@/hooks/useListBackNavigation';
import { Button } from '@/components/ui/button';
import { FilterSearchInput, FilterWorkbench } from '@/components/ui/filter-bar';
import { SearchableSelect } from '@/components/ui/searchable-select';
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
import { PageSkeleton } from '@/components/ui/loading-skeleton';
import { EmptyState, SearchEmptyState } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import { Plus, Edit, Trash2, FileText, Play, Layers, LayoutTemplate, Copy } from 'lucide-react';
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

/** ADR-0029 D6（#448 半段）：专项筛选下拉，字典源 GET /specialties（与编辑器共用缓存）。 */
function SpecialtyFilterSelect({
  value,
  onChange,
}: {
  value: string | undefined;
  onChange: (value: string | undefined) => void;
}) {
  const { data: specialties } = useQuery({
    queryKey: ['specialties'],
    queryFn: () => api.plans.listSpecialties(),
  });

  return (
    <SearchableSelect
      value={value ?? 'all'}
      onChange={(next) => onChange(next === 'all' ? undefined : next)}
      options={(specialties ?? []).map((s) => ({
        value: s.key,
        label: s.display_name,
      }))}
      allLabel="全部专项"
      searchPlaceholder="搜索专项..."
      icon={<Layers />}
      ariaLabel="按专项筛选"
      className="w-full sm:w-40"
      testId="plan-specialty-filter"
    />
  );
}

export default function PlanListPage() {
  const navigate = useNavigate();
  const listNavState = useListNavigationState();
  const toast = useToast();
  const confirmDialog = useConfirm();
  const queryClient = useQueryClient();
  const [templateDialogOpen, setTemplateDialogOpen] = useState(false);
  const { getString, updateParams, clearParams } = useUrlFilterParams();
  // ADR-0029 / D4：页面级筛选与 URL 双向同步（?q= / ?project= / ?specialty=），刷新与跨页深链不丢
  const search = getString('q', '');
  const setSearch = (next: string) => updateParams({ q: next || undefined });
  const projectKey = getString('project', '') || undefined;
  const setProjectKey = (next: string | undefined) => updateParams({ project: next || undefined });
  const specialtyKey = getString('specialty', '') || undefined;
  const setSpecialtyKey = (next: string | undefined) => updateParams({ specialty: next || undefined });
  const activeTab = getString('tab', '') === 'suites' ? 'suites' : 'plans';
  const showSuiteTabs = specialtyKey === 'mtbf' || activeTab === 'suites';

  // #3195（批次 B2 G3，规划单 #3497 §3）：固定单页取数（`list(0, 100)`）把「已取到的
  // 子集」当全集渲染，计划数越过上限后尾部静默消失。改为按服务端 `total` 翻页取全量，
  // 页大小取后端 `le` 上限 200；筛选参数（projectKey/specialtyKey）必须随每一页透传。
  // 无筛选态与选择器的 `fetchAllPlans` 查询同键同形状（都是全量 `Plan[]`），共享缓存。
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

  // D6：卡片徽章此前直接渲染 specialty_key 原始 key，而筛选下拉用 display_name，
  // 同一概念两处文案对不上。取同一份字典（与 SpecialtyFilterSelect 共用
  // ['specialties'] 缓存，不额外发请求）做展示名映射；字典未就绪时回落 key。
  const { data: specialties } = useQuery({
    queryKey: ['specialties'],
    queryFn: () => api.plans.listSpecialties(),
  });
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
    const byKey = new Map((specialties ?? []).map((s) => [s.key, s.display_name]));
    return (key: string) => byKey.get(key) ?? key;
  }, [specialties]);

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
    return plans.filter(p =>
      !q || p.name.toLowerCase().includes(q) || (p.description || '').toLowerCase().includes(q)
    );
  }, [plans, search]);

  const handleDelete = async (plan: Plan) => {
    const ok = await confirmDialog({
      title: '删除 Plan',
      description: `确定删除 "${plan.name}"？此操作不可撤销。`,
      variant: 'destructive',
    });
    if (ok) deleteMutation.mutate(plan);
  };

  const stats = useMemo(() => ({
    // #3195：翻页取全量后，全集计数 = `plans.length`——#3147 担心的
    // 「单页上限把已加载条数当总数」已不存在（拿全量本身就由 total 驱动）。
    total: plans?.length ?? 0,
    withSteps: plans?.filter(p => p.steps?.length > 0).length ?? 0,
    chained: plans?.filter(p => p.next_plan_id != null).length ?? 0,
  }), [plans]);

  // ADR-0029 D6（#448）：项目×专项二维分组——按 project_key 保序分组。
  const grouped = useMemo(() => {
    const groups = new Map<string, Plan[]>();
    for (const plan of filtered) {
      const key = plan.project_key || '未归属';
      const list = groups.get(key) ?? [];
      list.push(plan);
      groups.set(key, list);
    }
    return Array.from(groups.entries());
  }, [filtered]);

  return (
    <PageContainer width="content" className={LAYOUT.pageGap}>
      <PageHeader
        title={ENTITY_LABELS.plan}
        subtitle="基于 Plan-Step 模型管理测试编排，支持链接式 Plan 链"
        action={
          activeTab === 'plans' ? (
            <div className="flex items-center gap-2 shrink-0">
              <Button
                size="sm"
                variant="outline"
                onClick={() => setTemplateDialogOpen(true)}
                data-testid="create-from-template-btn"
                className="shrink-0"
              >
                <LayoutTemplate className="w-4 h-4 mr-1.5" /> 从模板创建
              </Button>
              <Button size="sm" onClick={() => navigate('/orchestration/plans/new', { state: listNavState })} className="shrink-0">
                <Plus className="w-4 h-4 mr-1.5" /> 新建 Plan
              </Button>
            </div>
          ) : undefined
        }
      />

      {showSuiteTabs && (
        <StateTabs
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
        />
      )}

      {activeTab === 'suites' ? (
        <TestSuitesPage embedded />
      ) : (
        <>
          <div className="grid grid-cols-3 gap-4">
        <DashboardStatCard label="Plan 总数" value={stats.total} />
        <DashboardStatCard label="已配置步骤" value={stats.withSteps} />
        <DashboardStatCard label="链式 Plan" value={stats.chained} />
      </div>

      <FilterWorkbench
        headerLeft={
          <span className="text-xs font-medium text-muted-foreground tabular-nums">
            共 {filtered.length} 个 Plan
          </span>
        }
        hasAnyActiveFilter={Boolean(search || projectKey || specialtyKey)}
        onResetAll={() => clearParams(['q', 'project', 'specialty'])}
      >
        <div className="flex flex-wrap items-center gap-2.5">
          <FilterSearchInput
            id="plan-search"
            value={search}
            onChange={setSearch}
            placeholder="搜索 Plan 名称或描述..."
            ariaLabel="搜索 Plan"
            testId="plan-search"
            className="flex-1 min-w-[200px] sm:max-w-sm"
          />
          <ProjectFilterSelect
            value={projectKey}
            onChange={setProjectKey}
            className="w-full sm:w-44"
            testId="plan-project-filter"
          />
          <SpecialtyFilterSelect value={specialtyKey} onChange={setSpecialtyKey} />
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
            description="创建您的第一个测试计划"
            icon={<FileText className="w-16 h-16" />}
            action={
              <Button onClick={() => navigate('/orchestration/plans/new', { state: listNavState })}>
                <Plus className="w-4 h-4 mr-2" /> 新建 Plan
              </Button>
            }
          />
        )
      ) : (
        <div className="space-y-4">
          {grouped.map(([groupKey, groupPlans]) => (
            <section key={groupKey} className="space-y-2" data-testid={`plan-group-${groupKey}`}>
              <h3 className={cn('flex items-center gap-2 text-xs font-semibold uppercase tracking-wide', TEXT.subtitle)}>
                <ProjectKeyBadge projectKey={groupKey === '未归属' ? undefined : groupKey} />
                <span>{groupKey}</span>
                <span className="font-normal">（{groupPlans.length}）</span>
              </h3>
              <div className="overflow-x-auto rounded-lg border border-border">
                <Table className="min-w-[720px]">
                  <TableHeader>
                    <TableRow className="border-b text-left text-xs text-muted-foreground hover:bg-transparent">
                      <TableHead className="h-9 px-3">Plan</TableHead>
                      <TableHead className="h-9 px-3">专项</TableHead>
                      <TableHead className="h-9 px-3">步骤</TableHead>
                      <TableHead className="h-9 px-3">更新</TableHead>
                      <TableHead className="h-9 px-3 text-right">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {groupPlans.map((plan) => (
                      <TableRow
                        key={plan.id}
                        className="border-b last:border-0 hover:bg-muted/30"
                      >
                        <TableCell className="max-w-[280px] px-3 py-2.5">
                          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                            <span className={cn('truncate text-sm font-medium', TEXT.heading)}>
                              {plan.name}
                            </span>
                            {plan.suite_name && (
                              <Badge variant="info" className="text-xs px-1.5 py-0.5" title="托管模式：已绑定套件">
                                套件:{plan.suite_name}
                              </Badge>
                            )}
                            {plan.next_plan_id != null && (
                              <Badge variant="info" className="text-xs px-1.5 py-0.5">链式</Badge>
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
                              className="text-xs px-1.5 py-0.5"
                              title={plan.specialty_key}
                            >
                              {specialtyLabel(plan.specialty_key)}
                            </Badge>
                          ) : (
                            <span className={cn('text-xs', TEXT.caption)}>—</span>
                          )}
                        </TableCell>
                        <TableCell className={cn('px-3 py-2.5 text-xs', TEXT.caption)}>
                          {plan.steps?.length ?? 0}
                        </TableCell>
                        <TableCell className={cn('px-3 py-2.5 text-xs whitespace-nowrap', TEXT.caption)}>
                          {formatLocalDate(plan.updated_at)}
                        </TableCell>
                        <TableCell className="px-3 py-2.5">
                          <div className="flex items-center justify-end gap-0.5">
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => navigate(`/execution/plan-execute?plan=${plan.id}`)}
                              title="执行"
                              aria-label={`执行 ${plan.name}`}
                            >
                              <Play className="w-4 h-4" />
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => navigate(`/orchestration/plans/${plan.id}`, { state: listNavState })}
                              title="编辑"
                              aria-label={`编辑 ${plan.name}`}
                            >
                              <Edit className="w-4 h-4" />
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => navigate(`/orchestration/plans/new?clone=${plan.id}`, { state: listNavState })}
                              title="复制为草稿"
                              aria-label={`复制 ${plan.name} 为草稿`}
                            >
                              <Copy className="w-4 h-4" />
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => void handleDelete(plan)}
                              className={cn(TEXT.destructive, 'hover:text-destructive')}
                              title="删除"
                              aria-label={`删除 ${plan.name}`}
                            >
                              <Trash2 className="w-4 h-4" />
                            </Button>
                          </div>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </section>
          ))}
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
            specialties={specialties}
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
