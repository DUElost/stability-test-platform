import { useMemo, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AlertCircle, ChevronDown, ChevronRight, FileOutput, History, Upload } from 'lucide-react';
import { PageContainer, PageHeader } from '@/components/layout';
import HandoffWorkbench from '@/components/issues/HandoffWorkbench';
import IssueLedgerTab, { type IssuesSubView } from '@/components/issues/IssueLedgerTab';
import JiraRunHistory from '@/components/issues/JiraRunHistory';
import JiraSubmitPanel from '@/components/issues/JiraSubmitPanel';
import { Button } from '@/components/ui/button';
import { StateTabs } from '@/components/ui/state-tabs';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { LAYOUT, TEXT } from '@/design-system';
import { cn } from '@/lib/utils';
import ResultsPage from '@/pages/results/ResultsPage';

/**
 * B20 W3-U3（#4447）：`/issue-tracker` 收敛为 3 主页签（`overview | issues | handoff`）。
 * 向后兼容旧深链：`?tab=drafts` 映射至 `issues`（自动草稿子视图）；
 * `?tab=form` / `?tab=history` / `?planRunId=` 映射至 `handoff` 并自动展开底部旧版兼容工具区。
 */
type PrimaryTabKey = 'overview' | 'issues' | 'handoff';
type LegacyToolMode = 'form' | 'history';

function parsePositiveInt(raw: string | null): number | undefined {
  if (!raw) return undefined;
  const n = Number(raw.trim());
  return Number.isInteger(n) && n > 0 ? n : undefined;
}

/** 解析逗号分隔正整数列表（深链 `planRunIds`）。 */
function parsePlanRunIdsParam(raw: string | null): number[] {
  if (!raw) return [];
  const seen = new Set<number>();
  const out: number[] = [];
  for (const part of raw.split(',')) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const n = Number(trimmed);
    if (!Number.isInteger(n) || n <= 0 || seen.has(n)) continue;
    seen.add(n);
    out.push(n);
  }
  return out;
}

function resolveTabState(searchParams: URLSearchParams): {
  tab: PrimaryTabKey;
  issuesSubView: IssuesSubView;
  autoLegacyMode: LegacyToolMode | null;
} {
  const rawTab = searchParams.get('tab');
  if (rawTab === 'overview') {
    return { tab: 'overview', issuesSubView: 'ledger', autoLegacyMode: null };
  }
  if (rawTab === 'issues') {
    const sub = searchParams.get('issuesView') === 'drafts' ? 'drafts' : 'ledger';
    return { tab: 'issues', issuesSubView: sub, autoLegacyMode: null };
  }
  if (rawTab === 'drafts') {
    return { tab: 'issues', issuesSubView: 'drafts', autoLegacyMode: null };
  }
  if (rawTab === 'handoff') {
    return { tab: 'handoff', issuesSubView: 'ledger', autoLegacyMode: null };
  }
  if (rawTab === 'form') {
    return { tab: 'handoff', issuesSubView: 'ledger', autoLegacyMode: 'form' };
  }
  if (rawTab === 'history') {
    return { tab: 'handoff', issuesSubView: 'ledger', autoLegacyMode: 'history' };
  }

  // 无显式 tab 时的深链向后兼容分流
  if (parsePositiveInt(searchParams.get('planRunId')) != null) {
    return { tab: 'handoff', issuesSubView: 'ledger', autoLegacyMode: 'form' };
  }
  if (
    parsePositiveInt(searchParams.get('rootRun')) != null ||
    parsePositiveInt(searchParams.get('planRun')) != null ||
    parsePlanRunIdsParam(searchParams.get('planRunIds')).length > 0
  ) {
    return { tab: 'handoff', issuesSubView: 'ledger', autoLegacyMode: null };
  }
  return { tab: 'overview', issuesSubView: 'ledger', autoLegacyMode: null };
}

export default function IssueTrackerPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const resolved = useMemo(() => resolveTabState(searchParams), [searchParams]);

  const initialPlanRunId = parsePositiveInt(searchParams.get('planRunId'));
  const initialRootPlanRunId = parsePositiveInt(
    searchParams.get('rootRun') ?? searchParams.get('planRun'),
  );
  const initialHandoffPlanRunIds = useMemo(
    () => parsePlanRunIdsParam(searchParams.get('planRunIds')),
    [searchParams],
  );

  const [legacyOverrideOpen, setLegacyOverrideOpen] = useState<boolean | null>(null);
  const [legacyOverrideMode, setLegacyOverrideMode] = useState<LegacyToolMode | null>(null);

  const legacyToolsOpen = legacyOverrideOpen ?? resolved.autoLegacyMode !== null;
  const legacyMode: LegacyToolMode = legacyOverrideMode ?? resolved.autoLegacyMode ?? 'form';

  const handleTabChange = (nextKey: string) => {
    const nextTab = nextKey as PrimaryTabKey;
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set('tab', nextTab);
        if (nextTab !== 'issues') {
          next.delete('issuesView');
        }
        return next;
      },
      { replace: true },
    );
  };

  const handleExportRootRun = (rootPlanRunId: number) => {
    setLegacyOverrideOpen(false);
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set('tab', 'handoff');
        next.set('rootRun', String(rootPlanRunId));
        next.delete('planRunIds');
        next.delete('planRunId');
        next.delete('issuesView');
        return next;
      },
      { replace: true },
    );
  };

  const tabs: { key: PrimaryTabKey; label: string; panelId: string; testId: string }[] = [
    {
      key: 'overview',
      label: ENTITY_LABELS.resultsOverview,
      panelId: 'issue-tracker-panel-overview',
      testId: 'issue-tracker-tab-overview',
    },
    {
      key: 'issues',
      label: '问题台账',
      panelId: 'issue-tracker-panel-issues',
      testId: 'issue-tracker-tab-issues',
    },
    {
      key: 'handoff',
      label: '结果导出（Jira）',
      panelId: 'issue-tracker-panel-handoff',
      testId: 'issue-tracker-tab-handoff',
    },
  ];

  return (
    <PageContainer width="content" className={LAYOUT.pageGap}>
      <PageHeader title={ENTITY_LABELS.issueTracker} />

      <StateTabs
        className="shrink-0"
        items={tabs}
        activeKey={resolved.tab}
        onChange={handleTabChange}
        testId="issue-tracker-tabs"
        ariaLabel="结果与问题视图切换"
      />

      {resolved.tab === 'overview' && (
        <div
          id="issue-tracker-panel-overview"
          role="tabpanel"
          className={cn('flex flex-col', LAYOUT.pageGap)}
        >
          <div className="shrink-0 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border/80 bg-muted/20 px-3.5 py-2.5">
            <span className={cn('text-xs', TEXT.subtitle)}>
              汇总测试运行统计、风险分布与近期趋势；按问题排查或按根任务导出请直达对应工作台。
            </span>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => handleTabChange('issues')}
              >
                <AlertCircle className="mr-1.5 h-3.5 w-3.5" />
                查看问题台账
              </Button>
              <Button
                type="button"
                size="sm"
                onClick={() => handleTabChange('handoff')}
              >
                <FileOutput className="mr-1.5 h-3.5 w-3.5" />
                按根任务导出 Jira
              </Button>
            </div>
          </div>

          <ResultsPage embedded />
        </div>
      )}

      {resolved.tab === 'issues' && (
        <div id="issue-tracker-panel-issues" role="tabpanel">
          <IssueLedgerTab
            initialSubView={resolved.issuesSubView}
            onExportRootRun={handleExportRootRun}
          />
        </div>
      )}

      {resolved.tab === 'handoff' && (
        <div
          id="issue-tracker-panel-handoff"
          role="tabpanel"
          className={cn('flex flex-col', LAYOUT.pageGap)}
        >
          <div
            className="rounded-xl border border-border bg-card p-4"
            data-testid="issue-tracker-handoff-panel"
          >
            <HandoffWorkbench
              key={initialRootPlanRunId != null ? `root-${initialRootPlanRunId}` : 'manual'}
              initialPlanRunIds={initialHandoffPlanRunIds}
              initialRootPlanRunId={initialRootPlanRunId}
            />
          </div>

          {/* 折叠收纳旧版手工 XLS 批量提单与历史记录（兼容既有 ?tab=form|history & ?planRunId=） */}
          <div
            className="rounded-xl border border-border bg-card"
            data-testid="legacy-jira-tools"
          >
            <button
              type="button"
              data-testid="legacy-jira-tools-toggle"
              aria-expanded={legacyToolsOpen}
              onClick={() => setLegacyOverrideOpen(!legacyToolsOpen)}
              className="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-sm font-medium text-foreground transition-colors hover:bg-muted/30"
            >
              <span className="flex items-center gap-2">
                {legacyToolsOpen ? (
                  <ChevronDown className="h-4 w-4 text-muted-foreground" />
                ) : (
                  <ChevronRight className="h-4 w-4 text-muted-foreground" />
                )}
                <span>旧版手工 XLS 批量提单与提单历史（兼容工具）</span>
              </span>
              <span className={cn('text-xs font-normal', TEXT.caption)}>
                {legacyToolsOpen ? '收起' : '展开'}
              </span>
            </button>

            {legacyToolsOpen && (
              <div className="space-y-4 border-t border-border p-4">
                <div
                  role="group"
                  aria-label="旧版兼容工具切换"
                  className="inline-flex items-center gap-1 rounded-lg bg-muted/60 p-1"
                >
                  <button
                    type="button"
                    data-testid="legacy-tool-form-btn"
                    aria-pressed={legacyMode === 'form'}
                    onClick={() => setLegacyOverrideMode('form')}
                    className={cn(
                      'inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-xs font-medium transition-colors',
                      legacyMode === 'form'
                        ? 'bg-background text-foreground shadow-xs'
                        : 'text-muted-foreground hover:text-foreground',
                    )}
                  >
                    <Upload className="h-3.5 w-3.5" />
                    <span>批量提单</span>
                  </button>
                  <button
                    type="button"
                    data-testid="legacy-tool-history-btn"
                    aria-pressed={legacyMode === 'history'}
                    onClick={() => setLegacyOverrideMode('history')}
                    className={cn(
                      'inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-xs font-medium transition-colors',
                      legacyMode === 'history'
                        ? 'bg-background text-foreground shadow-xs'
                        : 'text-muted-foreground hover:text-foreground',
                    )}
                  >
                    <History className="h-3.5 w-3.5" />
                    <span>历史记录</span>
                  </button>
                </div>

                {legacyMode === 'form' ? (
                  <JiraSubmitPanel initialPlanRunId={initialPlanRunId} />
                ) : (
                  <JiraRunHistory />
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </PageContainer>
  );
}
