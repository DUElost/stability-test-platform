import { Fragment, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Button } from '@/components/ui/button';
import { StatusBadge } from '@/components/ui/status-badge';
import { StateTabs } from '@/components/ui/state-tabs';
import {
  FilterSearchInput,
  FilterWorkbench,
  MoreFiltersPopover,
  type ActiveFilterChip,
} from '@/components/ui/filter-bar';
import { SearchableSelect } from '@/components/ui/searchable-select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { ClickableRow } from '@/components/ui/clickable-row';
import { PaginationBar } from '@/components/ui/pagination-bar';
import { api, toApiError, type PlanRun } from '@/utils/api';
import type { PlanRunListStatusFilter } from '@/utils/api/planRuns';
import { planRunKeys } from '@/utils/api/queryKeys';
import {
  ChevronDown,
  ChevronRight,
  Clock,
  CornerDownRight,
  GitBranch,
  List,
  Loader2,
  X,
} from 'lucide-react';
import { PageContainer, PageHeader } from '@/components/layout';
import { PageSkeleton } from '@/components/ui/loading-skeleton';
import { EmptyState, SearchEmptyState } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import { ProjectFilterSelect, ProjectKeyBadge } from '@/components/project/ProjectFilterSelect';
import { DashboardStatCard } from '@/components/dashboard/DashboardStatCard';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { FORM, KPI_TONE, LAYOUT, SEGMENTED, STAT, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { formatDateTimeFull, formatDurationSeconds, parseIsoToDate } from '@/utils/format';
import { useDebouncedValue } from '@/hooks/useDebouncedValue';
import { useUrlFilterParams } from '@/hooks/useUrlFilterState';
import { useListNavigationState } from '@/hooks/useListBackNavigation';
import { useToast } from '@/hooks/useToast';
import {
  getPlanRunDisplayStatus,
  getRunFinishingSummary,
  isPlanRunTerminal,
} from '@/components/plan-run/planRunStatus';
import {
  PlanRunAbortDialog,
  type PlanRunAbortPayload,
} from '@/components/plan-run/PlanRunAbortDialog';
import { describePlanRunAbortResult } from '@/components/plan-run/planRunAbortFeedback';
import {
  buildPlanRunListTreeRows,
  effectivePlanRunRootId,
  formatListChainRoleLabel,
  isPlanRunChild,
  type PlanRunListTreeRow,
} from './planRunListTree';

/** 列表状态筛选：全部 + 常用终态/运行态；排队合并 QUEUED+PRECHECK；收尾中为投影态 */
type StatusFilter =
  | 'all'
  | 'RUNNING'
  | 'finishing'
  | 'SUCCESS'
  | 'PARTIAL_SUCCESS'
  | 'FAILED'
  | 'queued';
type TimeRangeFilter = 'all' | 'today' | '7d' | '30d';
type ListViewMode = 'tree' | 'flat';

const STATUS_TABS: { key: StatusFilter; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'RUNNING', label: '运行中' },
  { key: 'finishing', label: '收尾中' },
  { key: 'SUCCESS', label: '成功' },
  { key: 'PARTIAL_SUCCESS', label: '部分成功' },
  { key: 'FAILED', label: '失败' },
  { key: 'queued', label: '排队中' },
];

function computeStartedAfter(range: TimeRangeFilter): string | undefined {
  if (range === 'all') return undefined;
  const now = new Date();
  if (range === 'today') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    return start.toISOString();
  }
  const days = range === '7d' ? 7 : 30;
  return new Date(now.getTime() - days * 24 * 60 * 60 * 1000).toISOString();
}

function statusToApi(filter: StatusFilter): PlanRunListStatusFilter | PlanRunListStatusFilter[] | undefined {
  if (filter === 'all') return undefined;
  if (filter === 'queued') return ['QUEUED', 'PRECHECK'];
  return filter;
}

function runDurationSeconds(run: PlanRun): number | null {
  const start = parseIsoToDate(run.started_at);
  if (!start) return null;
  const end = run.ended_at ? parseIsoToDate(run.ended_at) : new Date();
  if (!end) return null;
  return Math.max(0, Math.floor((end.getTime() - start.getTime()) / 1000));
}

/** ADR-0048 v1.1（#2982）：通过率=completed/total 纯前端派生显示（不消费任何后端 pass_rate 字段——该字段仍废止）。非终态行 result_summary 为空 →「—」。 */
function formatPassRate(run: PlanRun): string {
  const total = run.result_summary?.total;
  const completed = run.result_summary?.completed;
  if (typeof total !== 'number' || total <= 0 || typeof completed !== 'number') return '—';
  return `${Math.round((completed / total) * 100)}%`;
}

/** 失败设备台数事实（ADR-0048 v1.0 保留，与通过率双口径并存）。 */
function formatFailedDevices(run: PlanRun): string {
  const failed = run.result_summary?.failed;
  return typeof failed === 'number' && failed > 0 ? String(failed) : '—';
}

function RunStatusCell({ run }: { run: PlanRun }) {
  const status = getPlanRunDisplayStatus(run);
  const summary = getRunFinishingSummary(run);
  return (
    <TableCell
      className="px-3 py-2.5"
      data-testid={`plan-run-row-${run.id}-${status === 'finishing' ? 'finishing' : 'status'}`}
    >
      <div className="flex flex-col items-start gap-0.5">
        <StatusBadge kind="plan-run" status={status} size="sm" spin={status === 'RUNNING'} />
        {summary.counts && (
          <span className={cn('text-[10px]', TEXT.caption)} data-testid={`plan-run-row-${run.id}-finishing-kinds`}>
            {summary.counts}
          </span>
        )}
        {summary.deadline && (
          <span className={cn('whitespace-nowrap text-[10px]', TEXT.caption)}>{summary.deadline}</span>
        )}
      </div>
    </TableCell>
  );
}

function canAbortRun(run: PlanRun): boolean {
  if (run.capabilities) return run.capabilities.abort === true;
  return !isPlanRunTerminal(run.status);
}

export default function PlanRunListPage() {
  const navigate = useNavigate();
  const listNavState = useListNavigationState();
  const toast = useToast();
  const qc = useQueryClient();
  const { getString, getPositiveInt, updateParams, clearParams } = useUrlFilterParams();
  const [abortTarget, setAbortTarget] = useState<PlanRun | null>(null);
  const [expandedRoots, setExpandedRoots] = useState<Set<number>>(() => new Set());

  // ADR-0029 + URL 持久化：筛选、分页与根任务树/平铺视图同步到 URL
  const projectKey = getString('project') || undefined;
  const rawStatus = getString('status', 'all');
  const statusFilter: StatusFilter = STATUS_TABS.some((t) => t.key === rawStatus)
    ? (rawStatus as StatusFilter)
    : 'all';
  const search = getString('q', '');
  const debouncedSearch = useDebouncedValue(search, 300);
  const rawRange = getString('range', 'all');
  const timeRange: TimeRangeFilter =
    rawRange === 'today' || rawRange === '7d' || rawRange === '30d' ? rawRange : 'all';
  const runType = getString('runType', 'all');
  const viewMode: ListViewMode = getString('view') === 'flat' ? 'flat' : 'tree';
  // PaginationBar 为 1-based
  const page = getPositiveInt('page', 1);
  const rawPageSize = getPositiveInt('pageSize', 50);
  const pageSize = [20, 50, 100].includes(rawPageSize) ? rawPageSize : 50;

  const skip = (page - 1) * pageSize;
  const q = debouncedSearch.trim() || undefined;
  const startedAfter = useMemo(() => computeStartedAfter(timeRange), [timeRange]);

  const {
    data: listPage,
    isLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    queryKey: [
      ...planRunKeys.list(projectKey, {
        page,
        pageSize,
        status: statusFilter === 'all' ? null : statusFilter,
        q: q ?? null,
      }),
      { range: timeRange === 'all' ? null : timeRange, runType: runType === 'all' ? null : runType },
    ],
    queryFn: () =>
      api.planRuns.listPage({
        skip,
        limit: pageSize,
        projectKey,
        status: statusToApi(statusFilter),
        q,
        runType: runType === 'all' ? undefined : runType,
        startedAfter,
      }),
    refetchInterval: 15_000,
  });

  const abortMut = useMutation({
    mutationFn: ({ runId, payload }: { runId: number; payload: PlanRunAbortPayload }) =>
      api.planRuns.abort(runId, {
        reason: payload.reason,
        ...(payload.force ? { force: true } : {}),
      }),
    onSuccess: (data, variables) => {
      const feedback = describePlanRunAbortResult(data, {
        forceRequested: variables.payload.force === true,
      });
      if (feedback.tone === 'warning') toast.info(feedback.message);
      else toast.success(feedback.message);
      void qc.invalidateQueries({ queryKey: ['plan-runs-list'] });
    },
    onError: (err: unknown) => {
      const msg = err instanceof Error ? err.message : String(err);
      toast.error(`中止失败: ${msg}`);
    },
  });

  const isProject404 = isError && toApiError(error).status === 404;
  const runs = useMemo(() => listPage?.items ?? [], [listPage?.items]);
  const total = listPage?.total ?? 0;
  const stats = listPage?.stats ?? { total: 0, running: 0, failed: 0 };
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const safePage = Math.min(page, totalPages);
  const setPage = (nextPage: number | ((p: number) => number)) => {
    const resolved = typeof nextPage === 'function' ? nextPage(safePage) : nextPage;
    updateParams({ page: resolved <= 1 ? undefined : resolved });
  };
  const hasActiveFilter =
    statusFilter !== 'all' ||
    Boolean(search.trim()) ||
    timeRange !== 'all' ||
    runType !== 'all' ||
    Boolean(projectKey);
  const showEmpty = !isLoading && !isError && stats.total === 0 && !hasActiveFilter;
  const showFilteredEmpty =
    !isLoading
    && !isError
    && !showEmpty
    && runs.length === 0
    && hasActiveFilter
    && total === 0;

  const treeRows = useMemo<PlanRunListTreeRow[]>(
    () => buildPlanRunListTreeRows(runs),
    [runs],
  );

  const expandableRootIds = useMemo(
    () =>
      treeRows
        .filter(
          (row): row is Extract<PlanRunListTreeRow, { kind: 'root' }> =>
            row.kind === 'root' && row.children.length > 0,
        )
        .map((row) => row.run.id),
    [treeRows],
  );

  const allExpanded =
    expandableRootIds.length > 0 &&
    expandableRootIds.every((rootId) => expandedRoots.has(rootId));

  const toggleRootExpanded = (rootId: number) => {
    setExpandedRoots((prev) => {
      const next = new Set(prev);
      if (next.has(rootId)) next.delete(rootId);
      else next.add(rootId);
      return next;
    });
  };

  const toggleExpandAll = () => {
    setExpandedRoots((prev) => {
      if (expandableRootIds.every((id) => prev.has(id))) {
        return new Set();
      }
      return new Set(expandableRootIds);
    });
  };

  const projectFilter = (
    <ProjectFilterSelect
      value={projectKey}
      onChange={(key) => updateParams({ project: key }, { resetPage: true })}
      className="w-full sm:w-44"
      testId="plan-run-project-filter"
    />
  );

  // 只为「更多筛选」内部专属的条件渲染 Chip，避免与状态 Tabs / 项目 / 时间 / 搜索重复
  const hiddenChips = useMemo<ActiveFilterChip[]>(() => {
    const chips: ActiveFilterChip[] = [];
    if (runType !== 'all') {
      chips.push({
        key: 'runType',
        label: '类型',
        value: runType,
        onRemove: () => updateParams({ runType: undefined }, { resetPage: true }),
      });
    }
    return chips;
  }, [runType, updateParams]);

  const viewModeSwitcher = (
    <div className="flex items-center gap-1.5">
      {viewMode === 'tree' && expandableRootIds.length > 0 && (
        <Button
          type="button"
          variant="ghost"
          size="sm"
          data-testid="plan-run-tree-expand-all"
          onClick={toggleExpandAll}
          className="h-7 px-2 text-xs text-muted-foreground"
        >
          {allExpanded ? '全部收起' : '全部展开'}
        </Button>
      )}
      <div
        role="tablist"
        aria-label="列表展示模式"
        data-testid="plan-run-view-mode"
        className={cn(SEGMENTED.track, 'text-xs')}
      >
        <button
          type="button"
          role="tab"
          aria-selected={viewMode === 'tree'}
          data-testid="plan-run-view-tree"
          onClick={() => updateParams({ view: undefined })}
          className={cn(
            'inline-flex items-center gap-1 rounded px-2.5 py-1 text-xs transition-colors',
            viewMode === 'tree' ? SEGMENTED.toggleActive : SEGMENTED.toggleIdle,
          )}
        >
          <GitBranch className="h-3.5 w-3.5" />
          根任务树
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={viewMode === 'flat'}
          data-testid="plan-run-view-flat"
          onClick={() => updateParams({ view: 'flat' })}
          className={cn(
            'inline-flex items-center gap-1 rounded px-2.5 py-1 text-xs transition-colors',
            viewMode === 'flat' ? SEGMENTED.toggleActive : SEGMENTED.toggleIdle,
          )}
        >
          <List className="h-3.5 w-3.5" />
          平铺列表
        </button>
      </div>
    </div>
  );

  const renderRunRow = (
    run: PlanRun,
    opts: {
      rowKind: 'flat' | 'root' | 'child' | 'orphan_child';
      childCount?: number;
      hasActiveChild?: boolean;
      hasFailedChild?: boolean;
      isExpanded?: boolean;
      depth?: number;
      orphanRootId?: number;
    },
  ) => {
    const isChild = opts.rowKind === 'child' || opts.rowKind === 'orphan_child' || isPlanRunChild(run);
    const roleLabel = formatListChainRoleLabel(run.chain_role, isChild);
    const effectiveRootId = opts.orphanRootId ?? effectivePlanRunRootId(run);
    const showExpandBtn = opts.rowKind === 'root' && (opts.childCount ?? 0) > 0;
    const childIndentPx = opts.rowKind === 'child' ? Math.max(1, opts.depth ?? 1) * 18 : 0;

    return (
      <ClickableRow
        key={run.id}
        data-testid={
          opts.rowKind === 'child' ? `plan-run-child-row-${run.id}` : `plan-run-row-${run.id}`
        }
        className={cn(
          'border-b transition-colors last:border-0 hover:bg-muted/50',
          opts.rowKind === 'child' && 'bg-muted/20',
        )}
        onClick={() => navigate(`/execution/plan-runs/${run.id}`, { state: listNavState })}
        role="button"
      >
        <TableCell className={cn('px-3 py-2.5 font-mono text-xs', TEXT.subtitle)}>
          <div
            className="flex items-center gap-1"
            style={childIndentPx > 0 ? { paddingLeft: `${childIndentPx}px` } : undefined}
          >
            {showExpandBtn ? (
              <button
                type="button"
                aria-expanded={Boolean(opts.isExpanded)}
                aria-label={opts.isExpanded ? `收起 #${run.id} 的子任务` : `展开 #${run.id} 的子任务`}
                data-testid={`plan-run-tree-toggle-${run.id}`}
                onClick={(e) => {
                  e.stopPropagation();
                  toggleRootExpanded(run.id);
                }}
                className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded hover:bg-muted text-muted-foreground hover:text-foreground"
              >
                {opts.isExpanded ? (
                  <ChevronDown className="h-3.5 w-3.5" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" />
                )}
              </button>
            ) : opts.rowKind === 'child' ? (
              <CornerDownRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
            ) : viewMode === 'tree' && expandableRootIds.length > 0 ? (
              <span className="inline-block w-5 shrink-0" aria-hidden="true" />
            ) : null}
            <span>#{run.id}</span>
          </div>
        </TableCell>
        <RunStatusCell run={run} />
        <TableCell className="max-w-[300px] px-3 py-2.5">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            <span className={cn('truncate text-sm', TEXT.heading)}>
              {run.plan_name || `Plan #${run.plan_id}`}
            </span>
            <ProjectKeyBadge projectKey={run.project_key} />
            {opts.rowKind === 'root' && (opts.childCount ?? 0) > 0 && (
              <span
                data-testid={`plan-run-tree-children-badge-${run.id}`}
                className={cn(
                  'shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium tabular-nums',
                  opts.hasFailedChild
                    ? STATUS_CHIP.destructive
                    : opts.hasActiveChild
                      ? STATUS_CHIP.primary
                      : STATUS_CHIP.muted,
                )}
              >
                含 {opts.childCount} 个子任务
              </span>
            )}
            {roleLabel && (
              <span
                data-testid={`plan-run-role-badge-${run.id}`}
                className={cn('shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-medium', STATUS_CHIP.muted)}
              >
                {roleLabel}
              </span>
            )}
            {(opts.rowKind === 'orphan_child' || (opts.rowKind === 'flat' && isChild)) && (
              <span
                data-testid={`plan-run-root-ref-${run.id}`}
                className={cn('shrink-0 rounded-full px-1.5 py-0.5 font-mono text-[10px]', STATUS_CHIP.primary)}
              >
                根树 #{effectiveRootId}
              </span>
            )}
          </div>
        </TableCell>
        <TableCell className={cn('px-3 py-2.5 text-xs tabular-nums', TEXT.caption)}>
          {run.device_count ?? 0}
        </TableCell>
        <TableCell className={cn('px-3 py-2.5 text-xs tabular-nums', TEXT.caption)}>
          {formatPassRate(run)}
        </TableCell>
        <TableCell className={cn('px-3 py-2.5 text-xs tabular-nums', TEXT.caption)}>
          {formatFailedDevices(run)}
        </TableCell>
        <TableCell className={cn('px-3 py-2.5 text-xs', TEXT.caption)}>
          {run.run_type}
        </TableCell>
        <TableCell className={cn('px-3 py-2.5 text-xs', TEXT.caption)}>
          {run.triggered_by || '—'}
        </TableCell>
        <TableCell className={cn('px-3 py-2.5 text-xs', TEXT.caption)}>
          {formatDurationSeconds(runDurationSeconds(run), 'brief', '—')}
        </TableCell>
        <TableCell className={cn('px-3 py-2.5 text-xs whitespace-nowrap', TEXT.caption)}>
          {formatDateTimeFull(run.started_at)}
        </TableCell>
        <TableCell className={cn('px-3 py-2.5 text-xs whitespace-nowrap', TEXT.caption)}>
          {run.ended_at ? formatDateTimeFull(run.ended_at) : '—'}
        </TableCell>
        <TableCell className="px-3 py-2.5">
          {canAbortRun(run) ? (
            <Button
              variant="ghost"
              size="sm"
              className="h-7 px-2 text-[11px] text-destructive hover:text-destructive"
              data-testid={`plan-run-list-abort-btn-${run.id}`}
              disabled={abortMut.isPending && abortMut.variables?.runId === run.id}
              onClick={(e) => {
                e.stopPropagation();
                setAbortTarget(run);
              }}
            >
              {abortMut.isPending && abortMut.variables?.runId === run.id ? (
                <Loader2 className="mr-1 h-3 w-3 animate-spin" />
              ) : (
                <X className="mr-1 h-3 w-3" />
              )}
              中止
            </Button>
          ) : (
            <span className={cn('text-[11px]', TEXT.caption)}>—</span>
          )}
        </TableCell>
      </ClickableRow>
    );
  };

  return (
    <PageContainer width="wide" className={LAYOUT.pageGap}>
      <PageHeader
        title={ENTITY_LABELS.planRun}
        subtitle="按根任务树或平铺列表查看专项执行记录"
      />

      {/* KPI：项目作用域聚合（不受 status/q 影响）；点击切筛、再点取消 */}
      {!isLoading && !isError && stats.total > 0 && (
        <div className="grid shrink-0 grid-cols-3 gap-4">
          <DashboardStatCard
            label="总数"
            value={stats.total}
            onClick={() => updateParams({ status: undefined }, { resetPage: true })}
            ariaLabel="显示全部执行记录"
            valueClassName={cn(STAT.value, statusFilter === 'all' && KPI_TONE.primary.value)}
          />
          <DashboardStatCard
            label="运行中"
            value={stats.running}
            onClick={() =>
              updateParams(
                { status: statusFilter === 'RUNNING' ? undefined : 'RUNNING' },
                { resetPage: true },
              )
            }
            ariaLabel="筛选运行中"
            valueClassName={cn(STAT.value, KPI_TONE.primary.value)}
          />
          <DashboardStatCard
            label="失败"
            value={stats.failed}
            onClick={() =>
              updateParams(
                { status: statusFilter === 'FAILED' ? undefined : 'FAILED' },
                { resetPage: true },
              )
            }
            ariaLabel="筛选失败"
            valueClassName={cn(
              STAT.value,
              stats.failed > 0 ? KPI_TONE.destructive.value : undefined,
            )}
          />
        </div>
      )}

      {/* 统一筛选工作台：顶部左侧状态分段、右侧总数与树/平铺切换，下方收纳次级筛选控件 */}
      <div className="shrink-0">
        <FilterWorkbench
          headerLeft={
            <StateTabs
              items={STATUS_TABS.map((t) => ({
                key: t.key,
                label: t.label,
                testId: `plan-run-status-${t.key}`,
              }))}
              activeKey={statusFilter}
              onChange={(key) =>
                updateParams({ status: key === 'all' ? undefined : key }, { resetPage: true })
              }
              ariaLabel="按状态筛选"
              testId="plan-run-status-tabs"
              className="shrink-0"
            />
          }
          headerRight={viewModeSwitcher}
          hiddenChips={hiddenChips}
          hasAnyActiveFilter={hasActiveFilter}
          onResetAll={() => clearParams(['status', 'project', 'q', 'range', 'runType'])}
          matchSummary={!isLoading && !isError ? `共 ${total} 条执行记录` : undefined}
          chipsTestId="plan-run-filter-chips"
        >
          <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center">
            <FilterSearchInput
              id="plan-run-search"
              value={search}
              onChange={(val) => updateParams({ q: val || undefined }, { resetPage: true })}
              placeholder="搜索 ID / Plan / 触发者..."
              ariaLabel="搜索执行记录"
              testId="plan-run-search"
              className="flex-1 sm:max-w-md"
            />
            {projectFilter}
            <SearchableSelect
              value={timeRange}
              onChange={(val) =>
                updateParams({ range: val === 'all' ? undefined : val }, { resetPage: true })
              }
              options={[
                { value: 'today', label: '今天' },
                { value: '7d', label: '近 7 天' },
                { value: '30d', label: '近 30 天' },
              ]}
              allLabel="全部时间"
              searchable={false}
              icon={<Clock />}
              ariaLabel="按时间范围筛选"
              className="w-full sm:w-36"
              testId="plan-run-time-filter"
            />
            <MoreFiltersPopover
              activeCount={runType !== 'all' ? 1 : 0}
              testId="plan-run-more-filters"
            >
              <div className="space-y-1.5">
                <label className="text-xs font-medium text-foreground">执行类型 (run_type)</label>
                <select
                  value={runType}
                  onChange={(e) =>
                    updateParams(
                      { runType: e.target.value === 'all' ? undefined : e.target.value },
                      { resetPage: true },
                    )
                  }
                  aria-label="按执行类型筛选"
                  className={cn(FORM.select, 'h-8 w-full text-xs')}
                >
                  <option value="all">全部类型</option>
                  <option value="MANUAL">手动触发 (MANUAL)</option>
                  <option value="SCHEDULE">定时调度 (SCHEDULE)</option>
                  <option value="CHAIN">链路触发 (CHAIN)</option>
                </select>
              </div>
            </MoreFiltersPopover>
          </div>
        </FilterWorkbench>
      </div>

      {isLoading ? (
        <PageSkeleton>
          <PageSkeleton.Cards count={2} />
        </PageSkeleton>
      ) : isError ? (
        <ErrorState
          title={isProject404 ? '项目不存在' : '加载执行记录失败'}
          description={isProject404
            ? `项目 "${projectKey}" 不存在，请清除筛选或核对 key`
            : toApiError(error).message || '请检查网络连接或稍后重试'}
          onRetry={isProject404 ? undefined : () => void refetch()}
          action={isProject404 ? (
            <Button variant="outline" onClick={() => updateParams({ project: undefined })}>
              清除项目筛选
            </Button>
          ) : undefined}
        />
      ) : showEmpty ? (
        <EmptyState
          title="暂无执行记录"
          description={projectKey ? '该项目下还没有执行记录' : '还没有专项任务执行记录'}
          icon={<Clock className="h-10 w-10" />}
        />
      ) : (
        <div className="space-y-4">
          {showFilteredEmpty ? (
            <SearchEmptyState
              keyword={search || STATUS_TABS.find((t) => t.key === statusFilter)?.label || '筛选'}
            />
          ) : (
            <>
              <div className="overflow-x-auto rounded-lg border border-border">
                <Table className="min-w-[1100px]">
                  <TableHeader>
                    <TableRow className="border-b text-left text-xs text-muted-foreground hover:bg-transparent">
                      <TableHead className="h-9 whitespace-nowrap px-3">Run</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">状态</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">Plan</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">设备</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">通过率</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">失败设备</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">类型</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">触发者</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">时长</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">开始时间</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">结束时间</TableHead>
                      <TableHead className="h-9 whitespace-nowrap px-3">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {viewMode === 'flat'
                      ? runs.map((run) => renderRunRow(run, { rowKind: 'flat' }))
                      : treeRows.map((entry) => {
                          if (entry.kind === 'orphan_child') {
                            return renderRunRow(entry.run, {
                              rowKind: 'orphan_child',
                              orphanRootId: entry.effectiveRootId,
                            });
                          }
                          const isExpanded = expandedRoots.has(entry.run.id);
                          return (
                            <Fragment key={entry.run.id}>
                              {renderRunRow(entry.run, {
                                rowKind: 'root',
                                childCount: entry.children.length,
                                hasActiveChild: entry.hasActiveChild,
                                hasFailedChild: entry.hasFailedChild,
                                isExpanded,
                              })}
                              {isExpanded &&
                                entry.children.map(({ run: childRun, depth }) =>
                                  renderRunRow(childRun, {
                                    rowKind: 'child',
                                    depth,
                                  }),
                                )}
                            </Fragment>
                          );
                        })}
                  </TableBody>
                </Table>
              </div>

              <PlanRunAbortDialog
                open={abortTarget != null}
                onOpenChange={(open) => {
                  if (!open) setAbortTarget(null);
                }}
                run={abortTarget ?? undefined}
                testIdPrefix="plan-run-list-abort"
                onConfirm={(payload) => {
                  if (!abortTarget) return;
                  abortMut.mutate({ runId: abortTarget.id, payload });
                  setAbortTarget(null);
                }}
              />

              {total > 0 && (
                <PaginationBar
                  page={safePage}
                  totalPages={totalPages}
                  total={total}
                  pageSize={pageSize}
                  canPreviousPage={safePage > 1}
                  canNextPage={safePage < totalPages}
                  onGoToPage={setPage}
                  onNextPage={() => setPage((p) => p + 1)}
                  onPrevPage={() => setPage((p) => Math.max(1, p - 1))}
                  onChangePageSize={(size) => {
                    updateParams({ pageSize: size === 50 ? undefined : size, page: undefined });
                  }}
                  pageSizeOptions={[20, 50, 100]}
                />
              )}
            </>
          )}
        </div>
      )}
    </PageContainer>
  );
}
