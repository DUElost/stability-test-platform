import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import {
  AlertCircle,
  Cpu,
  ExternalLink,
  FileOutput,
  FileText,
  RefreshCw,
  Tag,
  X,
} from 'lucide-react';
import { ProjectFilterSelect } from '@/components/project/ProjectFilterSelect';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { ClickableRow } from '@/components/ui/clickable-row';
import { EmptyState, InlineEmpty, SearchEmptyState } from '@/components/ui/empty-state';
import { ErrorState, InlineError } from '@/components/ui/error-state';
import {
  FilterSearchInput,
  FilterWorkbench,
  type QuickViewOption,
} from '@/components/ui/filter-bar';
import { PaginationBar } from '@/components/ui/pagination-bar';
import { SearchableSelect, type SearchableSelectOption } from '@/components/ui/searchable-select';
import {
  Sheet,
  SheetBody,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { Skeleton } from '@/components/ui/skeleton';
import { StatusBadge } from '@/components/ui/status-badge';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { LAYOUT, STATUS_CHIP, TEXT } from '@/design-system';
import { useUrlFilterParams } from '@/hooks/useUrlFilterState';
import { cn } from '@/lib/utils';
import {
  api,
  toApiError,
  type IssueLedgerItem,
  type IssueLedgerPage,
} from '@/utils/api';
import { formatLocalDateTime } from '@/utils/format';

export type IssuesSubView = 'ledger' | 'drafts';

interface IssueLedgerTabProps {
  /** 来自旧深链 `?tab=drafts` 或 `?issuesView=drafts` 的初始子视图。 */
  initialSubView?: IssuesSubView;
  /** 从问题台账行跳转至「结果导出（Jira）」并自动展开指定根专项任务。 */
  onExportRootRun: (rootPlanRunId: number) => void;
}

const SPECIALTY_OPTIONS: SearchableSelectOption[] = [
  { value: 'monkey', label: 'Monkey' },
  { value: 'mtbf', label: 'MTBF' },
  { value: 'power-cycle', label: '开关机' },
  { value: 'sleep', label: '休眠唤醒' },
  { value: 'gpu', label: 'GPU' },
  { value: 'aging-ddr', label: '老化 DDR' },
  { value: 'flash', label: '刷机' },
  { value: 'ops', label: '运维诊断' },
];

const SPECIALTY_LABEL_MAP: Record<string, string> = Object.fromEntries(
  SPECIALTY_OPTIONS.map((o) => [o.value, o.label]),
);

const PLATFORM_OPTIONS: SearchableSelectOption[] = [
  { value: 'mtk', label: 'MTK' },
  { value: 'unisoc', label: '展锐 (UNISOC)' },
  { value: 'qcom', label: '高通 (QCOM)' },
];

const EMPTY_RISK_COUNTS = { s: 0, a: 0, b: 0, unknown: 0 } as const;

function parsePositiveIntParam(raw: string | null | undefined): number | undefined {
  if (!raw) return undefined;
  const n = Number(raw.trim());
  return Number.isInteger(n) && n > 0 ? n : undefined;
}

function IssueSignatureDetailSheet({
  item,
  onClose,
  onOpenPlanRun,
  onExportRootRun,
}: {
  item: IssueLedgerItem | null;
  onClose: () => void;
  onOpenPlanRun: (runId: number) => void;
  onExportRootRun: (rootRunId: number) => void;
}) {
  const targetRootId = item?.first_seen_root_plan_run_id ?? item?.first_seen_plan_run_id ?? null;

  return (
    <Sheet open={Boolean(item)} onOpenChange={(open) => { if (!open) onClose(); }}>
      <SheetContent size="lg" data-testid="issue-ledger-detail-sheet">
        {item && (
          <>
            <SheetHeader>
              <div className="flex flex-wrap items-center gap-2 pr-8">
                <StatusBadge kind="risk" status={item.risk_level} size="sm" fallbackToRaw />
                <span className={cn('rounded px-1.5 py-0.5 font-mono text-xs', STATUS_CHIP.muted)}>
                  {item.event_type || 'UNKNOWN'}
                </span>
                <span className={cn('rounded px-1.5 py-0.5 font-mono text-xs uppercase', STATUS_CHIP.primary)}>
                  {item.platform || '—'}
                </span>
                <SheetTitle className="font-mono text-sm">签名 #{item.signature_id}</SheetTitle>
              </div>
              <SheetDescription>
                只读终态事实聚合（ADR-0056 / ADR-0062 I1 · 发生与设备计数实时计算）
              </SheetDescription>
            </SheetHeader>

            <SheetBody className="space-y-4 text-xs">
              <div className="grid grid-cols-2 gap-3 rounded-lg border border-border/70 bg-muted/20 p-3 sm:grid-cols-4">
                <div>
                  <span className={TEXT.subtitle}>发生次数</span>
                  <p className="mt-0.5 text-base font-semibold tabular-nums text-foreground">
                    {item.occurrence_count}
                  </p>
                </div>
                <div>
                  <span className={TEXT.subtitle}>波及设备</span>
                  <p className="mt-0.5 text-base font-semibold tabular-nums text-foreground">
                    {item.device_count}
                  </p>
                </div>
                <div>
                  <span className={TEXT.subtitle}>首见时间</span>
                  <p className="mt-1 tabular-nums text-foreground">
                    {formatLocalDateTime(item.first_seen_at)}
                  </p>
                </div>
                <div>
                  <span className={TEXT.subtitle}>最近出现</span>
                  <p className="mt-1 tabular-nums text-foreground">
                    {formatLocalDateTime(item.last_seen_at)}
                  </p>
                </div>
              </div>

              <div>
                <span className={cn('font-medium', TEXT.subtitle)}>原始签名（signature_raw）</span>
                <pre
                  className={cn(
                    'mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-border/70 bg-muted/40 p-2.5 font-mono text-[11px]',
                    TEXT.body,
                  )}
                >
                  {item.signature_raw}
                </pre>
              </div>

              <div>
                <span className={cn('font-medium', TEXT.subtitle)}>归一化指纹（normalized_key）</span>
                <p className="mt-1 break-all rounded-md border border-border/60 bg-muted/20 px-2.5 py-1.5 font-mono text-[11px] text-foreground">
                  {item.normalized_key}
                </p>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="space-y-1">
                  <span className={TEXT.subtitle}>归属项目</span>
                  <div className="flex flex-wrap gap-1">
                    {item.project_keys.length === 0 ? (
                      <span className={TEXT.caption}>未归属</span>
                    ) : (
                      item.project_keys.map((pk) => (
                        <Badge key={pk} variant="secondary" className="font-mono font-normal">
                          {pk}
                        </Badge>
                      ))
                    )}
                  </div>
                </div>
                <div className="space-y-1">
                  <span className={TEXT.subtitle}>稳定性专项</span>
                  <div className="flex flex-wrap gap-1">
                    {item.specialty_keys.length === 0 ? (
                      <span className={TEXT.caption}>未设专项</span>
                    ) : (
                      item.specialty_keys.map((sk) => (
                        <Badge key={sk} variant="outline" className="font-normal">
                          {SPECIALTY_LABEL_MAP[sk] ?? sk}
                        </Badge>
                      ))
                    )}
                  </div>
                </div>
                <div className="space-y-1 sm:col-span-2">
                  <span className={TEXT.subtitle}>涉及构建版本（Build）</span>
                  <div className="flex flex-wrap gap-1">
                    {item.build_versions.length === 0 ? (
                      <span className={TEXT.caption}>未记录 Build</span>
                    ) : (
                      item.build_versions.map((bv) => (
                        <span
                          key={bv}
                          className={cn('rounded px-1.5 py-0.5 font-mono text-[11px]', STATUS_CHIP.muted)}
                        >
                          {bv}
                        </span>
                      ))
                    )}
                  </div>
                </div>
                <div className="space-y-1 sm:col-span-2">
                  <span className={TEXT.subtitle}>已关联 Jira 单号</span>
                  <div className="flex flex-wrap gap-1">
                    {item.issue_keys.length === 0 ? (
                      <span className={TEXT.caption}>尚未关联 Jira</span>
                    ) : (
                      item.issue_keys.map((jk) => (
                        <Badge key={jk} variant="info" className="font-mono">
                          {jk}
                        </Badge>
                      ))
                    )}
                  </div>
                </div>
              </div>
            </SheetBody>

            <SheetFooter>
              {targetRootId != null && (
                <>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      onClose();
                      onOpenPlanRun(targetRootId);
                    }}
                  >
                    <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
                    查看首见根任务 #{targetRootId}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    onClick={() => {
                      onClose();
                      onExportRootRun(targetRootId);
                    }}
                  >
                    <FileOutput className="mr-1.5 h-3.5 w-3.5" />
                    按根任务导出 Jira
                  </Button>
                </>
              )}
            </SheetFooter>
          </>
        )}
      </SheetContent>
    </Sheet>
  );
}

/** #1532 保留：任务自动生成的 Jira 草稿列表（单请求 `/runs/jira-drafts`，按需懒加载）。 */
function AutoJiraDraftsPanel() {
  const navigate = useNavigate();
  const [isRefreshing, setIsRefreshing] = useState(false);

  const { data: drafts, isPending, isError, refetch } = useQuery({
    queryKey: ['runs-with-jira-drafts'],
    queryFn: () => api.runs.listRecentJiraDrafts(50),
  });

  const handleRefresh = async () => {
    setIsRefreshing(true);
    await refetch();
    setIsRefreshing(false);
  };

  return (
    <div className="space-y-3" data-testid="issue-tracker-drafts-panel">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className={cn('text-xs', TEXT.caption)}>
          任务终态后自动汇总的 Jira 提单草稿（点击行按 PlanRun ID 跳转详情）。
        </p>
        <Button
          variant="outline"
          size="sm"
          onClick={() => void handleRefresh()}
          disabled={isRefreshing}
          aria-label="刷新 JIRA 草稿列表"
          className="shrink-0"
        >
          <RefreshCw className={cn('mr-1.5 h-3.5 w-3.5', isRefreshing && 'animate-spin')} />
          刷新
        </Button>
      </div>

      {isError && (
        <InlineError
          message="JIRA 草稿列表加载失败，请检查后端服务连接。"
          onRetry={() => void refetch()}
        />
      )}

      {isPending ? (
        <div className="space-y-2">
          {Array.from({ length: 5 }).map((_, i) => (
            <Skeleton key={i} className="h-10 w-full" />
          ))}
        </div>
      ) : drafts?.length === 0 ? (
        <InlineEmpty bordered>暂无 JIRA 草稿 · 完成任务执行后会自动生成</InlineEmpty>
      ) : (
        <div className="overflow-x-auto rounded-xl border border-border bg-card">
          <Table className="min-w-[720px]">
            <TableHeader>
              <TableRow className="border-b bg-muted/40 text-left text-xs text-muted-foreground hover:bg-muted/40">
                <TableHead className="h-9 px-3.5">摘要</TableHead>
                <TableHead className="h-9 px-3">优先级</TableHead>
                <TableHead className="h-9 px-3">项目</TableHead>
                <TableHead className="h-9 px-3">专项任务</TableHead>
                <TableHead className="h-9 px-3.5">结束时间</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {drafts?.map(({ job_id, plan_run_id, draft, ended_at }) => {
                const priority = draft.priority || 'Minor';
                // #1532：跳转必须使用 PlanRun id（job_id 属另一 ID 域，不可当 PlanRun id 用）。
                const openPlanRun = () => {
                  if (plan_run_id != null) navigate(`/execution/plan-runs/${plan_run_id}`);
                };
                return (
                  <ClickableRow
                    key={job_id}
                    className="border-b transition-colors last:border-0 hover:bg-muted/50"
                    onClick={openPlanRun}
                    role="button"
                  >
                    <TableCell className="max-w-[300px] px-3.5 py-2.5">
                      <span className={cn('block truncate text-sm', TEXT.heading)}>
                        {draft.summary || '—'}
                      </span>
                      <span className={cn('mt-0.5 block truncate text-xs', TEXT.caption)}>
                        {draft.issue_type || '—'}
                        {draft.component ? ` · ${draft.component}` : ''}
                      </span>
                    </TableCell>
                    <TableCell className="px-3 py-2.5">
                      <StatusBadge kind="priority" status={priority} size="sm" />
                    </TableCell>
                    <TableCell className={cn('px-3 py-2.5 font-mono text-xs', TEXT.caption)}>
                      {draft.project_key || '—'}
                    </TableCell>
                    <TableCell className={cn('px-3 py-2.5 font-mono text-xs', TEXT.subtitle)}>
                      {plan_run_id != null ? `#${plan_run_id}` : '—'}
                    </TableCell>
                    <TableCell className={cn('whitespace-nowrap px-3.5 py-2.5 text-xs', TEXT.caption)}>
                      {formatLocalDateTime(ended_at ?? null)}
                    </TableCell>
                  </ClickableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}
    </div>
  );
}

export default function IssueLedgerTab({
  initialSubView = 'ledger',
  onExportRootRun,
}: IssueLedgerTabProps) {
  const navigate = useNavigate();
  const { searchParams, getString, getPositiveInt, updateParams, clearParams } =
    useUrlFilterParams();

  const rawView = searchParams.get('issuesView');
  const subView: IssuesSubView =
    rawView === 'drafts' || (rawView == null && initialSubView === 'drafts')
      ? 'drafts'
      : 'ledger';

  const projectKey = getString('project', '') || undefined;
  const specialtyKey = getString('specialty', 'all');
  const platformFilter = getString('platform', 'all');
  const riskFilter = getString('risk', 'all');
  const search = getString('q', '');
  const rootRunId = parsePositiveIntParam(
    searchParams.get('rootRun') ?? searchParams.get('planRun'),
  );
  const page = getPositiveInt('page', 1);
  const [pageSize, setPageSize] = useState(20);
  const [selectedItem, setSelectedItem] = useState<IssueLedgerItem | null>(null);

  const queryParams = useMemo(
    () => ({
      project_key: projectKey,
      specialty_key: specialtyKey !== 'all' ? specialtyKey : undefined,
      platform: platformFilter !== 'all' ? platformFilter : undefined,
      risk_level: riskFilter !== 'all' ? riskFilter : undefined,
      root_plan_run_id: rootRunId,
      q: search.trim() || undefined,
      skip: (page - 1) * pageSize,
      limit: pageSize,
    }),
    [projectKey, specialtyKey, platformFilter, riskFilter, rootRunId, search, page, pageSize],
  );

  const ledgerQ = useQuery<IssueLedgerPage>({
    queryKey: ['results-issues-ledger', queryParams],
    enabled: subView === 'ledger',
    queryFn: () => api.results.issues(queryParams),
  });

  const data = ledgerQ.data;
  const riskCounts = data?.risk_counts ?? EMPTY_RISK_COUNTS;
  const allRiskTotal = riskCounts.s + riskCounts.a + riskCounts.b + riskCounts.unknown;
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / pageSize));

  const hasAnyFilter = Boolean(
    projectKey ||
      specialtyKey !== 'all' ||
      platformFilter !== 'all' ||
      riskFilter !== 'all' ||
      search.trim() ||
      rootRunId != null,
  );

  const quickViews = useMemo<QuickViewOption[]>(
    () => [
      {
        key: 'all',
        label: '全部',
        count: data ? allRiskTotal : undefined,
        active: riskFilter === 'all',
        onClick: () =>
          updateParams({ risk: 'all' }, { defaults: { risk: 'all' }, resetPage: true }),
      },
      {
        key: 'S',
        label: 'S 高',
        count: data ? riskCounts.s : undefined,
        tone: 'danger',
        active: riskFilter === 'S',
        onClick: () =>
          updateParams({ risk: 'S' }, { defaults: { risk: 'all' }, resetPage: true }),
      },
      {
        key: 'A',
        label: 'A 中',
        count: data ? riskCounts.a : undefined,
        tone: 'warning',
        active: riskFilter === 'A',
        onClick: () =>
          updateParams({ risk: 'A' }, { defaults: { risk: 'all' }, resetPage: true }),
      },
      {
        key: 'B',
        label: 'B 低',
        count: data ? riskCounts.b : undefined,
        tone: 'success',
        active: riskFilter === 'B',
        onClick: () =>
          updateParams({ risk: 'B' }, { defaults: { risk: 'all' }, resetPage: true }),
      },
      {
        key: 'UNKNOWN',
        label: '未知',
        count: data ? riskCounts.unknown : undefined,
        active: riskFilter === 'UNKNOWN',
        onClick: () =>
          updateParams({ risk: 'UNKNOWN' }, { defaults: { risk: 'all' }, resetPage: true }),
      },
    ],
    [data, allRiskTotal, riskCounts, riskFilter, updateParams],
  );

  const is404 = ledgerQ.isError && toApiError(ledgerQ.error).status === 404;

  const setSubView = (next: IssuesSubView) => {
    updateParams(
      { issuesView: next, tab: 'issues' },
      { defaults: { issuesView: 'ledger' } },
    );
  };

  return (
    <div className={cn('flex flex-col', LAYOUT.pageGap)} data-testid="issue-ledger-tab">
      <div className="shrink-0 flex flex-wrap items-center justify-between gap-2">
        <div
          role="group"
          aria-label="问题台账子视图"
          className="inline-flex items-center gap-1 rounded-lg bg-muted/60 p-1"
        >
          <button
            type="button"
            data-testid="issues-subview-ledger"
            aria-pressed={subView === 'ledger'}
            onClick={() => setSubView('ledger')}
            className={cn(
              'inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-xs font-medium transition-colors',
              subView === 'ledger'
                ? 'bg-background text-foreground shadow-xs'
                : 'text-muted-foreground hover:text-foreground',
            )}
          >
            <AlertCircle className="h-3.5 w-3.5" />
            <span>去重问题签名</span>
          </button>
          <button
            type="button"
            data-testid="issues-subview-drafts"
            aria-pressed={subView === 'drafts'}
            onClick={() => setSubView('drafts')}
            className={cn(
              'inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-xs font-medium transition-colors',
              subView === 'drafts'
                ? 'bg-background text-foreground shadow-xs'
                : 'text-muted-foreground hover:text-foreground',
            )}
          >
            <FileText className="h-3.5 w-3.5" />
            <span>任务自动草稿</span>
          </button>
        </div>

        {rootRunId != null && subView === 'ledger' && (
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center gap-1.5 rounded-full border border-primary/30 bg-primary/10 px-2.5 py-1 text-xs font-medium text-primary">
              <span>根任务树 #{rootRunId}</span>
              <button
                type="button"
                aria-label="清除根任务筛选"
                onClick={() => clearParams(['rootRun', 'planRun'])}
                className="rounded-full p-0.5 hover:bg-primary/15"
              >
                <X className="h-3 w-3" />
              </button>
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => onExportRootRun(rootRunId)}
            >
              <FileOutput className="mr-1.5 h-3.5 w-3.5" />
              导出此根任务
            </Button>
          </div>
        )}
      </div>

      {subView === 'drafts' ? (
        <AutoJiraDraftsPanel />
      ) : (
        <>
          <IssueSignatureDetailSheet
            item={selectedItem}
            onClose={() => setSelectedItem(null)}
            onOpenPlanRun={(rid) => navigate(`/execution/plan-runs/${rid}`)}
            onExportRootRun={onExportRootRun}
          />

          <div className="shrink-0">
            <FilterWorkbench
              quickViews={quickViews}
              matchSummary={
                data
                  ? `共 ${data.total} 个签名 · ${data.total_occurrences} 次发生`
                  : undefined
              }
              hasAnyActiveFilter={hasAnyFilter}
              onResetAll={() =>
                clearParams(['project', 'specialty', 'platform', 'risk', 'q', 'rootRun', 'planRun'])
              }
            >
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-[minmax(220px,1.5fr)_repeat(3,minmax(145px,1fr))]">
                <FilterSearchInput
                  id="issue-ledger-search"
                  value={search}
                  onChange={(nextVal) => updateParams({ q: nextVal }, { resetPage: true })}
                  placeholder="搜索签名、事件类型、Build、串号或 Jira 单号…"
                  ariaLabel="搜索问题台账"
                  testId="issue-ledger-search"
                />
                <ProjectFilterSelect
                  value={projectKey}
                  onChange={(next) =>
                    updateParams({ project: next || undefined }, { resetPage: true })
                  }
                  testId="issue-ledger-project-filter"
                />
                <SearchableSelect
                  value={specialtyKey}
                  onChange={(next) =>
                    updateParams(
                      { specialty: next },
                      { defaults: { specialty: 'all' }, resetPage: true },
                    )
                  }
                  options={SPECIALTY_OPTIONS}
                  allLabel="全部专项"
                  ariaLabel="按专项筛选"
                  icon={<Tag />}
                  testId="issue-ledger-specialty-filter"
                />
                <SearchableSelect
                  value={platformFilter}
                  onChange={(next) =>
                    updateParams(
                      { platform: next },
                      { defaults: { platform: 'all' }, resetPage: true },
                    )
                  }
                  options={PLATFORM_OPTIONS}
                  allLabel="全部平台"
                  ariaLabel="按平台筛选"
                  searchable={false}
                  icon={<Cpu />}
                  testId="issue-ledger-platform-filter"
                />
              </div>
            </FilterWorkbench>
          </div>

          {ledgerQ.isError ? (
            <ErrorState
              title={is404 ? '筛选目标不存在' : '加载问题台账失败'}
              description={toApiError(ledgerQ.error).message || '请检查后端服务状态'}
              onRetry={is404 ? undefined : () => void ledgerQ.refetch()}
              action={
                is404 ? (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => clearParams(['project', 'rootRun', 'planRun'])}
                  >
                    清除筛选条件
                  </Button>
                ) : undefined
              }
            />
          ) : ledgerQ.isLoading ? (
            <div className="space-y-2">
              {Array.from({ length: 5 }).map((_, i) => (
                <Skeleton key={i} className="h-11 w-full" />
              ))}
            </div>
          ) : !data || data.items.length === 0 ? (
            search.trim() ? (
              <SearchEmptyState keyword={search.trim()} />
            ) : hasAnyFilter ? (
              <EmptyState
                title="没有匹配的问题签名"
                description="当前筛选作用域下暂无终态问题记录"
                action={
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() =>
                      clearParams([
                        'project',
                        'specialty',
                        'platform',
                        'risk',
                        'q',
                        'rootRun',
                        'planRun',
                      ])
                    }
                  >
                    重置筛选
                  </Button>
                }
                icon={<AlertCircle className="h-16 w-16" />}
              />
            ) : (
              <EmptyState
                title="暂无终态问题记录"
                description="当专项任务完成扫描并归并问题事实后，将在此按问题签名聚合展示"
                icon={<AlertCircle className="h-16 w-16" />}
              />
            )
          ) : (
            <>
              <div className="overflow-x-auto rounded-xl border border-border bg-card">
                <Table className="min-w-[880px]">
                  <TableHeader>
                    <TableRow className="border-b bg-muted/40 text-left text-xs text-muted-foreground hover:bg-muted/40">
                      <TableHead className="h-9 px-3.5">风险</TableHead>
                      <TableHead className="h-9 px-3">问题签名</TableHead>
                      <TableHead className="h-9 px-3">平台</TableHead>
                      <TableHead className="h-9 px-3">项目 / 专项</TableHead>
                      <TableHead className="h-9 px-3">Build</TableHead>
                      <TableHead className="h-9 px-3">发生 / 设备</TableHead>
                      <TableHead className="h-9 px-3">首见根任务</TableHead>
                      <TableHead className="h-9 px-3.5">最近出现</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {data.items.map((item) => {
                      const targetRoot =
                        item.first_seen_root_plan_run_id ?? item.first_seen_plan_run_id;
                      return (
                        <ClickableRow
                          key={item.signature_id}
                          role="button"
                          onClick={() => setSelectedItem(item)}
                          className="border-b last:border-0 hover:bg-muted/30"
                        >
                          <TableCell className="px-3.5 py-2.5">
                            <StatusBadge
                              kind="risk"
                              status={item.risk_level}
                              size="sm"
                              fallbackToRaw
                            />
                          </TableCell>
                          <TableCell className="max-w-[320px] px-3 py-2.5">
                            <div className="flex items-center gap-1.5">
                              <span
                                className={cn(
                                  'shrink-0 rounded px-1.5 py-0.2 font-mono text-[11px]',
                                  STATUS_CHIP.muted,
                                )}
                              >
                                {item.event_type || '—'}
                              </span>
                              <span
                                className={cn('truncate text-sm font-medium', TEXT.heading)}
                                title={item.signature_raw}
                              >
                                {item.signature_raw}
                              </span>
                            </div>
                            {item.issue_keys.length > 0 && (
                              <div className="mt-1 flex flex-wrap gap-1">
                                {item.issue_keys.slice(0, 3).map((jk) => (
                                  <span
                                    key={jk}
                                    className={cn(
                                      'rounded px-1.5 py-0.2 font-mono text-[10px]',
                                      STATUS_CHIP.primary,
                                    )}
                                  >
                                    {jk}
                                  </span>
                                ))}
                              </div>
                            )}
                          </TableCell>
                          <TableCell className="px-3 py-2.5">
                            <span
                              className={cn(
                                'rounded px-1.5 py-0.5 font-mono text-xs uppercase',
                                STATUS_CHIP.muted,
                              )}
                            >
                              {item.platform || '—'}
                            </span>
                          </TableCell>
                          <TableCell className="max-w-[180px] px-3 py-2.5 text-xs">
                            <div className="flex flex-wrap gap-1">
                              {item.project_keys.slice(0, 2).map((pk) => (
                                <span
                                  key={pk}
                                  className={cn(
                                    'rounded px-1.5 py-0.2 font-mono text-[11px]',
                                    STATUS_CHIP.muted,
                                  )}
                                >
                                  {pk}
                                </span>
                              ))}
                              {item.specialty_keys.slice(0, 2).map((sk) => (
                                <span
                                  key={sk}
                                  className={cn('rounded px-1.5 py-0.2 text-[11px]', STATUS_CHIP.primary)}
                                >
                                  {SPECIALTY_LABEL_MAP[sk] ?? sk}
                                </span>
                              ))}
                              {item.project_keys.length === 0 &&
                                item.specialty_keys.length === 0 && (
                                  <span className={TEXT.caption}>—</span>
                                )}
                            </div>
                          </TableCell>
                          <TableCell className="max-w-[160px] px-3 py-2.5 font-mono text-xs">
                            {item.build_versions.length === 0 ? (
                              <span className={TEXT.caption}>—</span>
                            ) : (
                              <span className="block truncate" title={item.build_versions.join(', ')}>
                                {item.build_versions[0]}
                                {item.build_versions.length > 1
                                  ? ` +${item.build_versions.length - 1}`
                                  : ''}
                              </span>
                            )}
                          </TableCell>
                          <TableCell className="whitespace-nowrap px-3 py-2.5 text-xs tabular-nums">
                            <span className="font-semibold text-foreground">
                              {item.occurrence_count}
                            </span>
                            <span className={TEXT.caption}> 次 / </span>
                            <span className="font-medium text-foreground">{item.device_count}</span>
                            <span className={TEXT.caption}> 台</span>
                          </TableCell>
                          <TableCell className="px-3 py-2.5 font-mono text-xs">
                            {targetRoot != null ? (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  navigate(`/execution/plan-runs/${targetRoot}`);
                                }}
                                className="text-primary underline-offset-2 hover:underline"
                              >
                                #{targetRoot}
                              </button>
                            ) : (
                              <span className={TEXT.caption}>—</span>
                            )}
                          </TableCell>
                          <TableCell
                            className={cn(
                              'whitespace-nowrap px-3.5 py-2.5 text-xs tabular-nums',
                              TEXT.caption,
                            )}
                          >
                            {formatLocalDateTime(item.last_seen_at)}
                          </TableCell>
                        </ClickableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </div>

              {data.total > 0 && (
                <PaginationBar
                  page={page}
                  totalPages={totalPages}
                  total={data.total}
                  pageSize={pageSize}
                  canPreviousPage={page > 1}
                  canNextPage={page < totalPages}
                  onGoToPage={(p) => updateParams({ page: p }, { defaults: { page: 1 } })}
                  onNextPage={() =>
                    updateParams({ page: Math.min(totalPages, page + 1) }, { defaults: { page: 1 } })
                  }
                  onPrevPage={() =>
                    updateParams({ page: Math.max(1, page - 1) }, { defaults: { page: 1 } })
                  }
                  onChangePageSize={(size) => {
                    setPageSize(size);
                    updateParams({ page: 1 }, { defaults: { page: 1 } });
                  }}
                />
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}
