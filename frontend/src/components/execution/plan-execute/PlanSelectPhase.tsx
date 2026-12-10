import { useMemo } from 'react';
import { Input } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { SearchableSelect } from '@/components/ui/searchable-select';
import { Skeleton } from '@/components/ui/skeleton';
import { ErrorState } from '@/components/ui/error-state';
import { ALERT_BOX, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import type { Plan, PlanRun } from '@/utils/api';
import type { ParameterProjection, Specialty } from '@/utils/api/types';
import { AlertCircle, AlertTriangle, Globe2, RotateCcw, Smartphone } from 'lucide-react';
import { GENERIC_PROJECT_FILTER, groupPlansForSelect } from './planExecutePlanOptions';
import { PlanStepList } from './PlanStepList';
import { RecentPlanRunsInline } from './RecentPlanRunsInline';

interface PlanSelectPhaseProps {
  plans: Plan[];
  recentExecutedRuns: PlanRun[];
  plansLoading: boolean;
  plansError: boolean;
  plansErrorMessage?: string;
  onRetryPlans: () => void;
  planSearch: string;
  onPlanSearchChange: (value: string) => void;
  specialties?: Specialty[];
  specialtyFilter?: string;
  onSpecialtyFilterChange?: (value: string) => void;
  projectOptions?: string[];
  projectFilter?: string;
  onProjectFilterChange?: (value: string) => void;
  prefilledDeviceCount?: number;
  pendingVbusDeviceCount?: number;
  onClearContextFilters?: () => void;
  selectedPlanId: number | null;
  onSelectPlan: (planId: number) => void;
  selectedPlan: Plan | null | undefined;
  executableStepCount: number;
  projection: ParameterProjection | null | undefined;
  projectionUnavailable?: boolean;
  recentPlanRuns: PlanRun[];
  recentPlanRunsLoading: boolean;
  onOpenRun: (runId: number) => void;
}

function PlanListButton({
  plan,
  active,
  specialtyLabel,
  onSelect,
}: {
  plan: Plan;
  active: boolean;
  specialtyLabel: (key: string) => string;
  onSelect: (planId: number) => void;
}) {
  const steps = plan.steps?.length ?? 0;
  const warningCount = plan.contract_warnings?.length ?? 0;
  return (
    <button
      type="button"
      data-testid={`plan-select-item-${plan.id}`}
      onClick={() => onSelect(plan.id)}
      className={cn(
        'w-full rounded-lg border px-3 py-2.5 text-left transition-colors',
        active ? 'border-primary/40 bg-primary/10' : 'border-transparent hover:bg-muted',
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="truncate text-sm font-semibold">{plan.name}</span>
        <span className={cn('shrink-0 text-xs', TEXT.subtitle)}>#{plan.id}</span>
      </div>
      <div className="mt-1 flex flex-wrap items-center gap-1.5 text-xs">
        <span className={TEXT.subtitle}>{steps} 步</span>
        {plan.specialty_key ? (
          <Badge variant="default" className="px-1.5 py-0 text-[10px]">
            {specialtyLabel(plan.specialty_key)}
          </Badge>
        ) : null}
        {plan.project_key ? (
          <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
            {plan.project_key}
          </span>
        ) : (
          <span className="inline-flex items-center gap-0.5 rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
            <Globe2 className="h-2.5 w-2.5" />
            通用
          </span>
        )}
        {warningCount > 0 ? (
          <span className={cn('inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px]', STATUS_CHIP.warning)}>
            <AlertTriangle className="h-2.5 w-2.5" />
            前置待补齐 ({warningCount})
          </span>
        ) : null}
      </div>
    </button>
  );
}

/** 态 0：左 Plan 列表 + 右详情（对齐 mockup 00-plan-select；W2-U4 接入 ?project=&specialty=&devices= 上下文）。 */
export function PlanSelectPhase({
  plans,
  recentExecutedRuns,
  plansLoading,
  plansError,
  plansErrorMessage,
  onRetryPlans,
  planSearch,
  onPlanSearchChange,
  specialties = [],
  specialtyFilter = 'all',
  onSpecialtyFilterChange,
  projectOptions = [],
  projectFilter = 'all',
  onProjectFilterChange,
  prefilledDeviceCount = 0,
  pendingVbusDeviceCount = 0,
  onClearContextFilters,
  selectedPlanId,
  onSelectPlan,
  selectedPlan,
  executableStepCount,
  projection,
  projectionUnavailable = false,
  recentPlanRuns,
  recentPlanRunsLoading,
  onOpenRun,
}: PlanSelectPhaseProps) {
  const specialtyLabelMap = useMemo(
    () => new Map(specialties.map((s) => [s.key.toLowerCase(), s.display_name])),
    [specialties],
  );
  const specialtyLabel = (key: string) => specialtyLabelMap.get(key.toLowerCase()) ?? key;

  const specialtySelectOptions = useMemo(() => {
    const sorted = [...specialties].sort((a, b) => a.sort_order - b.sort_order);
    const items = sorted.map((s) => ({ value: s.key, label: s.display_name }));
    const existing = new Set(items.map((item) => item.value.toLowerCase()));
    if (specialtyFilter !== 'all' && !existing.has(specialtyFilter.toLowerCase())) {
      items.push({ value: specialtyFilter, label: specialtyFilter });
    }
    return items;
  }, [specialties, specialtyFilter]);

  const projectSelectOptions = useMemo(() => {
    const items = [
      { value: GENERIC_PROJECT_FILTER, label: '仅通用方案' },
      ...projectOptions.map((key) => ({ value: key, label: key })),
    ];
    if (
      projectFilter !== 'all' &&
      projectFilter !== GENERIC_PROJECT_FILTER &&
      !projectOptions.includes(projectFilter)
    ) {
      items.push({ value: projectFilter, label: projectFilter });
    }
    return items;
  }, [projectOptions, projectFilter]);

  const { recent, all } = useMemo(
    () =>
      groupPlansForSelect(plans, recentExecutedRuns, planSearch, 5, {
        specialtyKey: specialtyFilter,
        projectKey: projectFilter,
      }),
    [plans, recentExecutedRuns, planSearch, specialtyFilter, projectFilter],
  );
  const hasPlans = recent.length > 0 || all.length > 0;
  const hasActiveContextFilter = specialtyFilter !== 'all' || projectFilter !== 'all';
  const showContextBanner =
    prefilledDeviceCount > 0 || pendingVbusDeviceCount > 0 || hasActiveContextFilter;

  return (
    <div
      className="grid min-h-[min(70vh,720px)] flex-1 gap-3 lg:grid-cols-[minmax(280px,1.1fr)_minmax(0,0.9fr)]"
      data-testid="plan-execute-plan-layout"
    >
      <div className="flex min-h-0 flex-col overflow-hidden rounded-lg border bg-card shadow-none">
        <div className="shrink-0 border-b px-3 py-2.5 text-sm font-semibold">选择测试计划</div>
        <div className="flex min-h-0 flex-1 flex-col gap-2.5 overflow-hidden p-3">
          {plansLoading ? (
            <Skeleton className="h-10 w-full" />
          ) : plansError ? (
            <ErrorState
              title="加载 Plan 失败"
              description={plansErrorMessage || '请检查网络连接或稍后重试'}
              onRetry={onRetryPlans}
            />
          ) : (
            <>
              {showContextBanner && (
                <div
                  data-testid="plan-select-context-banner"
                  className={cn(
                    'flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-xs',
                    ALERT_BOX.info,
                  )}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    {prefilledDeviceCount > 0 && (
                      <span className="inline-flex items-center gap-1 font-medium">
                        <Smartphone className="h-3.5 w-3.5" />
                        已预选 {prefilledDeviceCount} 台设备
                      </span>
                    )}
                    {pendingVbusDeviceCount > 0 && (
                      <span
                        data-testid="plan-select-pending-vbus-hint"
                        className="inline-flex items-center gap-1 font-medium"
                      >
                        <Smartphone className="h-3.5 w-3.5" />
                        含 {pendingVbusDeviceCount} 台关机 VBUS 候选（选中 VBUS 方案后自动勾选）
                      </span>
                    )}
                    {projectFilter !== 'all' && (
                      <span>
                        {projectFilter === GENERIC_PROJECT_FILTER
                          ? '范围：仅通用方案'
                          : `项目：${projectFilter}（含专属与通用方案）`}
                      </span>
                    )}
                    {specialtyFilter !== 'all' && (
                      <span>专项：{specialtyLabel(specialtyFilter)}</span>
                    )}
                  </div>
                  {hasActiveContextFilter && onClearContextFilters && (
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      data-testid="plan-select-clear-context-btn"
                      className="h-6 px-2 text-xs"
                      onClick={onClearContextFilters}
                    >
                      <RotateCcw className="mr-1 h-3 w-3" />
                      清除筛选
                    </Button>
                  )}
                </div>
              )}

              <div className="flex shrink-0 flex-wrap items-center gap-2">
                <Input
                  value={planSearch}
                  onChange={(event) => onPlanSearchChange(event.target.value)}
                  placeholder="搜索 Plan 名称…"
                  className="h-9 min-w-[160px] flex-1"
                />
                {onSpecialtyFilterChange && (
                  <SearchableSelect
                    value={specialtyFilter}
                    onChange={onSpecialtyFilterChange}
                    options={specialtySelectOptions}
                    allLabel="全部专项"
                    searchPlaceholder="筛选专项..."
                    ariaLabel="按专项筛选方案"
                    testId="plan-select-specialty-filter"
                    className="w-32"
                  />
                )}
                {onProjectFilterChange && (
                  <SearchableSelect
                    value={projectFilter}
                    onChange={onProjectFilterChange}
                    options={projectSelectOptions}
                    allLabel="全部项目"
                    searchPlaceholder="筛选项目..."
                    ariaLabel="按项目筛选方案"
                    testId="plan-select-project-filter"
                    className="w-36"
                  />
                )}
              </div>

              <div className="min-h-0 flex-1 space-y-1 overflow-auto">
                {!hasPlans ? (
                  <div className={cn('px-3 py-8 text-center text-sm', TEXT.subtitle)}>无匹配 Plan</div>
                ) : (
                  <>
                    {recent.length > 0 && (
                      <div className="space-y-1" data-testid="plan-select-recent-group">
                        <div className={cn('px-2 pb-0.5 text-[11px] font-medium', TEXT.subtitle)}>
                          最近执行
                        </div>
                        {recent.map((plan) => (
                          <PlanListButton
                            key={plan.id}
                            plan={plan}
                            active={selectedPlanId === plan.id}
                            specialtyLabel={specialtyLabel}
                            onSelect={onSelectPlan}
                          />
                        ))}
                      </div>
                    )}
                    {all.length > 0 && (
                      <div className="space-y-1" data-testid="plan-select-all-group">
                        {recent.length > 0 && (
                          <div className={cn('px-2 pt-2 pb-0.5 text-[11px] font-medium', TEXT.subtitle)}>
                            全部 Plan
                          </div>
                        )}
                        {all.map((plan) => (
                          <PlanListButton
                            key={plan.id}
                            plan={plan}
                            active={selectedPlanId === plan.id}
                            specialtyLabel={specialtyLabel}
                            onSelect={onSelectPlan}
                          />
                        ))}
                      </div>
                    )}
                  </>
                )}
              </div>
            </>
          )}
        </div>
      </div>

      <div className="flex min-h-0 flex-col overflow-hidden rounded-lg border bg-card shadow-none">
        <div className="flex shrink-0 items-center justify-between gap-2 border-b px-3 py-2.5">
          <span className="text-sm font-semibold">Plan 详情</span>
          {selectedPlan && (
            <span className="rounded-md bg-muted px-2 py-0.5 text-xs font-medium">
              {executableStepCount} 启用 / {selectedPlan.steps?.length ?? 0}
            </span>
          )}
        </div>
        <div className="min-h-0 flex-1 space-y-3 overflow-auto p-3">
          {!selectedPlan ? (
            <div className={cn('flex h-full min-h-[200px] items-center justify-center text-sm', TEXT.subtitle)}>
              从左侧选择一个 Plan
            </div>
          ) : (
            <>
              {selectedPlan.description && (
                <p className={cn('text-sm', TEXT.subtitle)}>{selectedPlan.description}</p>
              )}
              <div className="grid grid-cols-2 gap-2">
                <div className="rounded-lg bg-muted/50 p-3">
                  <div className={cn('text-xs', TEXT.subtitle)}>启用步骤</div>
                  <div className="mt-1 font-semibold">
                    {executableStepCount} / {selectedPlan.steps?.length ?? 0}
                  </div>
                </div>
                <div className="rounded-lg bg-muted/50 p-3">
                  <div className={cn('text-xs', TEXT.subtitle)}>专项与归属</div>
                  <div className="mt-1 flex flex-wrap items-center gap-1.5 text-xs font-semibold">
                    <span>{selectedPlan.specialty_key ? specialtyLabel(selectedPlan.specialty_key) : '未指定专项'}</span>
                    <span className={cn('font-normal', TEXT.subtitle)}>·</span>
                    <span className="font-mono text-[11px]">
                      {selectedPlan.project_key ? selectedPlan.project_key : '通用方案（按设备推导预设）'}
                    </span>
                  </div>
                </div>
              </div>

              <div className="rounded-lg border p-3">
                <RecentPlanRunsInline
                  runs={recentPlanRuns}
                  loading={recentPlanRunsLoading}
                  onOpenRun={onOpenRun}
                />
              </div>
              {executableStepCount === 0 && (
                <div
                  className={`flex items-center gap-2 rounded-lg px-3 py-2 text-sm ${STATUS_CHIP.warning}`}
                >
                  <AlertCircle className="h-4 w-4" /> 此 Plan 没有已启用步骤，无法执行
                </div>
              )}
              {(selectedPlan.contract_warnings?.length ?? 0) > 0 && (
                <div
                  data-testid="plan-select-contract-warnings"
                  className={cn('flex items-center gap-2 rounded-lg px-3 py-2 text-xs', ALERT_BOX.warning)}
                >
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span>
                    该方案存在 {selectedPlan.contract_warnings!.length} 项标准前置软提示（不阻断发起，可在方案编辑器一键补齐草稿）。
                  </span>
                </div>
              )}
              <div className="overflow-hidden rounded-lg border">
                <PlanStepList projection={projection} unavailable={projectionUnavailable} />
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
