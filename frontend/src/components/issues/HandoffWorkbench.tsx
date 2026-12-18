/**
 * B11-U2 / #4199 + B20 W3-U3（#4447）：`/issue-tracker`「结果导出（Jira）」工作台。
 *
 * 只读展示后端 A 段预检与交付包事实；严禁自算去重计数或拼接 15.4 路径。
 * - 支持按根专项任务自动展开拓扑全树（`GET /api/v1/plan-runs/{id}/tree/plan-run-ids`），
 *   完整全树直传 `root_plan_run_id`，高级子集编辑回退显式 `plan_run_ids`（严格互斥）；
 * - 平台切换：MTK 走 A 段双门禁预检与冻结预览包；UNISOC 显式展示 `#4299` 平台指引且不绕过门禁；
 * - `PENDING_EXPORT` 必须以醒目标识标明「待导出（Path 尚未校验可达，不可直接送去提单）」。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  FileDown,
  GitBranch,
  Info,
  Loader2,
  Play,
  RefreshCw,
  Search,
} from 'lucide-react';
import { api } from '@/utils/api';
import type {
  HandoffArtifactKind,
  HandoffBundleOut,
  HandoffBundleSummaryOut,
  HandoffPreflightIn,
  HandoffPreflightOut,
  PlanRunTreeResolve,
} from '@/utils/api/types';
import { Button } from '@/components/ui/button';
import { InlineError } from '@/components/ui/error-state';
import { InlineEmpty } from '@/components/ui/empty-state';
import { SearchableSelect, type SearchableSelectOption } from '@/components/ui/searchable-select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { ALERT_BOX, FORM, STATUS_CHIP, TEXT } from '@/design-system';
import { cn } from '@/lib/utils';
import { formatLocalDateTime } from '@/utils/format';
import { toApiError } from '@/utils/api/client';

type HandoffPlatform = 'mtk' | 'unisoc';

const CHAIN_ROLE_LABELS: Record<string, string> = {
  root: '根任务',
  sequence: '串行',
  catchup: '补跑',
  fallback: '兜底',
  append: '追加',
  manual_attach: '归并',
};

export interface HandoffWorkbenchProps {
  /** 深链 `?planRunIds=1,2,3` 预填的正整数列表。 */
  initialPlanRunIds?: number[];
  /** B20 W3-U3：深链 `?rootRun=1594` 或 `?planRun=1594` 自动展开根专项任务树。 */
  initialRootPlanRunId?: number;
}

function formatPlanRunIdsInput(ids: number[] | undefined): string {
  return (ids ?? []).join(', ');
}

function parsePlanRunIdsInput(raw: string): number[] {
  const seen = new Set<number>();
  const out: number[] = [];
  for (const part of raw.split(/[,\s]+/)) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const n = Number(trimmed);
    if (!Number.isInteger(n) || n <= 0 || seen.has(n)) continue;
    seen.add(n);
    out.push(n);
  }
  return out;
}

function sameIdSequence(a: number[], b: number[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function PendingExportBanner({ status }: { status: string }) {
  if (status === 'EXPORTED') {
    return (
      <div
        className={cn('rounded-md px-3 py-2 text-sm', ALERT_BOX.success)}
        data-testid="handoff-status-exported"
      >
        状态：EXPORTED（终稿已发布，Path 已校验可达）
      </div>
    );
  }
  return (
    <div
      className={cn('rounded-md px-3 py-2 text-sm font-semibold', ALERT_BOX.warning)}
      data-testid="handoff-status-pending-export"
      role="status"
    >
      待导出（Path 尚未校验可达，不可直接送去提单）
      <span className={cn('mt-0.5 block text-xs font-normal opacity-90')}>
        状态：{status || 'PENDING_EXPORT'} · A 段预览件，非终稿
      </span>
    </div>
  );
}

function CoverageGatePanel({ preflight }: { preflight: HandoffPreflightOut }) {
  const { gates, unbound_rows, runs, builds, identity_gate } = preflight;
  return (
    <div className="space-y-3" data-testid="handoff-preflight-result">
      <div
        className={cn(
          'rounded-md px-3 py-2 text-sm',
          gates.coverage_complete ? ALERT_BOX.success : ALERT_BOX.destructive,
        )}
        data-testid="handoff-coverage-gate"
      >
        {gates.coverage_complete
          ? '覆盖率门禁通过：期望主机报表齐全'
          : '覆盖率门禁未通过：禁止生成交付包'}
        {gates.blocking_issues.length > 0 && (
          <ul className="mt-1 list-disc pl-5 text-xs">
            {gates.blocking_issues.map((issue) => (
              <li key={issue}>{issue}</li>
            ))}
          </ul>
        )}
        {gates.warnings.length > 0 && (
          <ul className="mt-1 list-disc pl-5 text-xs opacity-90" data-testid="handoff-preflight-warnings">
            {gates.warnings.map((w) => (
              <li key={w}>{w}</li>
            ))}
          </ul>
        )}
      </div>

      <div className="rounded-md border border-border">
        <Table className="min-w-[720px] text-xs">
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <TableHead className="h-8 px-2 py-1.5">PlanRun</TableHead>
              <TableHead className="h-8 px-2 py-1.5">Jira 项目</TableHead>
              <TableHead className="h-8 px-2 py-1.5">分区</TableHead>
              <TableHead className="h-8 px-2 py-1.5">缺失主机</TableHead>
              <TableHead className="h-8 px-2 py-1.5">多余主机</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {runs.map((run) => (
              <TableRow key={run.plan_run_id} data-testid={`handoff-run-${run.plan_run_id}`}>
                <TableCell className="px-2 py-1.5 font-mono">#{run.plan_run_id}</TableCell>
                <TableCell className="px-2 py-1.5 font-mono">
                  {run.jira_project_key || run.project_key || '—'}
                </TableCell>
                <TableCell className="px-2 py-1.5">
                  <span>{run.partition_mode}</span>
                  {run.snapshot_source === 'periodic' && (
                    <span
                      className={cn('ml-1.5 rounded px-1.5 py-0.5 text-[10px]', STATUS_CHIP.warning)}
                      data-testid={`handoff-periodic-badge-${run.plan_run_id}`}
                    >
                      PERIODIC{run.snapshot_round_no != null ? ` #${run.snapshot_round_no}` : ''}
                    </span>
                  )}
                </TableCell>
                <TableCell
                  className={cn('px-2 py-1.5', TEXT.destructive)}
                  data-testid={`handoff-missing-hosts-${run.plan_run_id}`}
                >
                  {run.missing_hosts.length > 0 ? run.missing_hosts.join(', ') : '—'}
                </TableCell>
                <TableCell className="px-2 py-1.5">
                  {run.unexpected_hosts.length > 0 ? run.unexpected_hosts.join(', ') : '—'}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>

      <div className={cn('text-xs', TEXT.caption)} data-testid="handoff-identity-gate">
        发生身份：总行 {identity_gate.total_org_rows} · 唯一事件 {identity_gate.unique_events} ·
        已绑定 {identity_gate.keyed_rows} · 兼容回退 {identity_gate.compat_fallback_rows} ·
        未绑定 {identity_gate.unbound_rows}
      </div>

      {unbound_rows.length > 0 && (
        <div className="space-y-1" data-testid="handoff-unbound-rows">
          <div className={cn('text-xs font-medium', TEXT.heading)}>
            未绑定行明细（{unbound_rows.length}）
          </div>
          <div className="max-h-48 overflow-auto rounded-md border border-border">
            <Table className="min-w-[640px] text-[11px]" containerClassName="overflow-visible">
              <TableHeader className="sticky top-0 bg-card [&_tr]:border-b">
                <TableRow className="hover:bg-transparent">
                  <TableHead className="h-7 px-2 py-1">Run</TableHead>
                  <TableHead className="h-7 px-2 py-1">Host</TableHead>
                  <TableHead className="h-7 px-2 py-1">行</TableHead>
                  <TableHead className="h-7 px-2 py-1">串号</TableHead>
                  <TableHead className="h-7 px-2 py-1">原因</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {unbound_rows.map((row) => (
                  <TableRow
                    key={`${row.plan_run_id}-${row.host_id}-${row.row_no}-${row.reason}`}
                  >
                    <TableCell className="px-2 py-1 font-mono">#{row.plan_run_id}</TableCell>
                    <TableCell className="px-2 py-1 font-mono">{row.host_id}</TableCell>
                    <TableCell className="px-2 py-1 font-mono">{row.row_no}</TableCell>
                    <TableCell className="px-2 py-1 font-mono">{row.serial || '—'}</TableCell>
                    <TableCell className="px-2 py-1">{row.reason}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </div>
      )}

      {builds.length > 0 && (
        <div className="flex flex-wrap gap-2" data-testid="handoff-build-preview">
          {builds.map((b) => (
            <span
              key={b.build}
              className={cn('rounded px-2 py-0.5 text-[11px] font-mono', STATUS_CHIP.muted)}
            >
              {b.build}
              {b.product ? ` · ${b.product}` : ''} · 设备 {b.device_count} · 事件 {b.unique_event_count}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function BundleDetail({
  bundle,
  onDownload,
  downloadingKey,
}: {
  bundle: HandoffBundleOut;
  onDownload: (kind: HandoffArtifactKind, build?: string) => void;
  downloadingKey: string | null;
}) {
  return (
    <div className="space-y-3" data-testid="handoff-bundle-detail">
      <PendingExportBanner status={bundle.status} />
      <div className={cn('flex flex-wrap gap-x-4 gap-y-1 text-xs', TEXT.caption)}>
        <span className="font-mono">handoff_id={bundle.handoff_id}</span>
        <span>问题总数 {bundle.builds.reduce((n, b) => n + b.issue_count, 0)}</span>
        <span>build 数 {bundle.builds.length}</span>
        <span className="font-mono truncate" title={bundle.manifest_sha256}>
          sha256={bundle.manifest_sha256.slice(0, 12)}…
        </span>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          data-testid="handoff-download-manifest"
          disabled={downloadingKey === 'manifest'}
          onClick={() => onDownload('manifest')}
        >
          {downloadingKey === 'manifest' ? (
            <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
          ) : (
            <FileDown className="mr-1.5 h-3.5 w-3.5" />
          )}
          下载 manifest.json
        </Button>
      </div>

      <div className="space-y-3">
        {bundle.builds.map((build) => {
          const dist = build.baseline_distribution;
          return (
            <div
              key={build.build_slug || build.build}
              className="space-y-2 rounded-md border border-border p-3"
              data-testid={`handoff-build-${build.build_slug || build.build}`}
            >
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <div className={cn('font-mono text-sm font-semibold', TEXT.heading)}>
                  {build.build}
                  {build.product ? (
                    <span className={cn('ml-2 text-xs font-normal', TEXT.caption)}>
                      {build.product}
                    </span>
                  ) : null}
                </div>
                <div className={cn('text-[11px]', TEXT.caption)}>
                  本次 {dist.current_only} · 混合 {dist.mixed} · 仅基线 {dist.baseline_only}
                  {' · '}问题 {build.issue_count}
                  {' · '}过滤 {build.filtered_events}
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  data-testid={`handoff-download-preview-${build.build_slug || build.build}`}
                  disabled={downloadingKey === `preview_xls:${build.build}`}
                  onClick={() => onDownload('preview_xls', build.build)}
                >
                  <FileDown className="mr-1.5 h-3.5 w-3.5" />
                  预览 .xls
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  data-testid={`handoff-download-review-${build.build_slug || build.build}`}
                  disabled={downloadingKey === `review_workbook:${build.build}`}
                  onClick={() => onDownload('review_workbook', build.build)}
                >
                  <FileDown className="mr-1.5 h-3.5 w-3.5" />
                  复核工作簿
                </Button>
              </div>
              {build.issues.length > 0 && (
                <div className="rounded border border-border/60">
                  <Table className="min-w-[560px] text-[11px]">
                    <TableHeader>
                      <TableRow className="hover:bg-transparent">
                        <TableHead className="h-7 px-2 py-1">#</TableHead>
                        <TableHead className="h-7 px-2 py-1">Count</TableHead>
                        <TableHead className="h-7 px-2 py-1">DeviceCount</TableHead>
                        <TableHead className="h-7 px-2 py-1">基线</TableHead>
                        <TableHead className="h-7 px-2 py-1">代表串号</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {build.issues.map((issue) => (
                        <TableRow key={issue.issue_index}>
                          <TableCell className="px-2 py-1 font-mono">{issue.issue_index}</TableCell>
                          <TableCell className="px-2 py-1 font-mono">{issue.count}</TableCell>
                          <TableCell className="px-2 py-1 font-mono">{issue.device_count}</TableCell>
                          <TableCell className="px-2 py-1">{issue.baseline_class}</TableCell>
                          <TableCell className="px-2 py-1 font-mono">
                            {issue.representative?.serial || '—'}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

export default function HandoffWorkbench({
  initialPlanRunIds,
  initialRootPlanRunId,
}: HandoffWorkbenchProps) {
  const qc = useQueryClient();
  const hasPlanRunsApi =
    typeof api.planRuns?.listPage === 'function' &&
    typeof api.planRuns?.getTreePlanRunIds === 'function';

  const [platform, setPlatform] = useState<HandoffPlatform>('mtk');
  const [selectedRootValue, setSelectedRootValue] = useState<string>(() =>
    initialRootPlanRunId != null ? String(initialRootPlanRunId) : 'all',
  );
  const [expandedTree, setExpandedTree] = useState<PlanRunTreeResolve | null>(null);
  const [expandingRoot, setExpandingRoot] = useState(false);
  const [planRunIdsText, setPlanRunIdsText] = useState(() =>
    formatPlanRunIdsInput(initialPlanRunIds),
  );
  const [snapshotCutoff, setSnapshotCutoff] = useState('');
  const [allowPeriodicSnapshot, setAllowPeriodicSnapshot] = useState(false);
  const [targetFolderHint, setTargetFolderHint] = useState('');
  const [preflight, setPreflight] = useState<HandoffPreflightOut | null>(null);
  const [activeBundle, setActiveBundle] = useState<HandoffBundleOut | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const autoExpandedRootRef = useRef<number | null>(null);

  const planRunIds = useMemo(() => parsePlanRunIdsInput(planRunIdsText), [planRunIdsText]);
  const usingWholeRootTree = useMemo(
    () =>
      expandedTree != null &&
      expandedTree.plan_run_ids.length > 0 &&
      sameIdSequence(planRunIds, expandedTree.plan_run_ids),
    [expandedTree, planRunIds],
  );
  const coverageOk = preflight?.gates.coverage_complete === true;

  const recentRunsQ = useQuery({
    queryKey: ['handoff-recent-root-runs'],
    enabled: hasPlanRunsApi && platform === 'mtk',
    queryFn: () => api.planRuns.listPage({ limit: 50 }),
    staleTime: 30_000,
  });

  const rootRunOptions = useMemo<SearchableSelectOption[]>(() => {
    const items = recentRunsQ.data?.items ?? [];
    const seen = new Set<number>();
    const opts: SearchableSelectOption[] = [];
    for (const run of items) {
      const rootId = run.root_plan_run_id ?? run.id;
      if (seen.has(rootId)) continue;
      seen.add(rootId);
      const proj = run.project_key ? `[${run.project_key}] ` : '';
      const name = run.plan_name || `Plan #${run.plan_id}`;
      opts.push({
        value: String(rootId),
        label: `#${rootId} · ${proj}${name} (${run.status})`,
      });
    }
    return opts;
  }, [recentRunsQ.data?.items]);

  const expandRootTree = useCallback(
    async (rootId: number) => {
      if (!hasPlanRunsApi) return;
      setExpandingRoot(true);
      setActionError(null);
      try {
        const resolved = await api.planRuns.getTreePlanRunIds(rootId);
        setExpandedTree(resolved);
        setSelectedRootValue(String(resolved.root_plan_run_id));
        setPlanRunIdsText(formatPlanRunIdsInput(resolved.plan_run_ids));
        setPreflight(null);
        setActiveBundle(null);
      } catch (err) {
        setActionError(toApiError(err).message);
      } finally {
        setExpandingRoot(false);
      }
    },
    [hasPlanRunsApi],
  );

  useEffect(() => {
    if (
      initialRootPlanRunId != null &&
      hasPlanRunsApi &&
      autoExpandedRootRef.current !== initialRootPlanRunId
    ) {
      autoExpandedRootRef.current = initialRootPlanRunId;
      void expandRootTree(initialRootPlanRunId);
    }
  }, [initialRootPlanRunId, hasPlanRunsApi, expandRootTree]);

  const historyQ = useQuery({
    queryKey: ['jira-handoff-bundles'],
    queryFn: () => api.jiraHandoff.listBundles(20),
    enabled: showHistory && platform === 'mtk',
  });

  const buildPreflightScope = (): HandoffPreflightIn => {
    const cutoff = snapshotCutoff.trim() ? snapshotCutoff.trim() : null;
    const periodicExtra = allowPeriodicSnapshot ? { allow_periodic_snapshot: true } : {};
    if (usingWholeRootTree && expandedTree) {
      return {
        root_plan_run_id: expandedTree.root_plan_run_id,
        platform: 'mtk',
        snapshot_cutoff: cutoff,
        ...periodicExtra,
      };
    }
    return {
      plan_run_ids: planRunIds,
      platform: 'mtk',
      snapshot_cutoff: cutoff,
      ...periodicExtra,
    };
  };

  const preflightMut = useMutation({
    mutationFn: () => api.jiraHandoff.preflight(buildPreflightScope()),
    onSuccess: (data) => {
      setActionError(null);
      setPreflight(data);
      setActiveBundle(null);
    },
    onError: (err) => {
      setActionError(toApiError(err).message);
    },
  });

  const createMut = useMutation({
    mutationFn: () =>
      api.jiraHandoff.createBundle({
        ...buildPreflightScope(),
        target_folder_hint: targetFolderHint.trim() ? targetFolderHint.trim() : null,
      }),
    onSuccess: (data) => {
      setActionError(null);
      setActiveBundle(data);
      void qc.invalidateQueries({ queryKey: ['jira-handoff-bundles'] });
    },
    onError: (err) => {
      setActionError(toApiError(err).message);
    },
  });

  const openHistoryItem = async (item: HandoffBundleSummaryOut) => {
    setActionError(null);
    try {
      const detail = await api.jiraHandoff.getBundle(item.handoff_id);
      setActiveBundle(detail);
    } catch (err) {
      setActionError(toApiError(err).message);
    }
  };

  const handleDownload = async (kind: HandoffArtifactKind, build?: string) => {
    if (!activeBundle) return;
    const key = kind === 'manifest' ? 'manifest' : `${kind}:${build ?? ''}`;
    setDownloadingKey(key);
    setActionError(null);
    try {
      await api.jiraHandoff.downloadArtifact(activeBundle.handoff_id, kind, { build });
    } catch (err) {
      setActionError(toApiError(err).message);
    } finally {
      setDownloadingKey(null);
    }
  };

  const generateBlockedReason =
    platform !== 'mtk'
      ? '当前仅支持 MTK（aee_exp）自动导出预检'
      : !planRunIds.length
        ? '请先选择根专项任务或填写至少一个有效的 PlanRun ID'
        : !preflight
          ? '请先运行预检'
          : !coverageOk
            ? '覆盖率门禁未通过，禁止生成'
            : null;

  return (
    <div className="space-y-4" data-testid="handoff-workbench">
      {/* 平台切换条：明确区分 MTK（A 段双门禁）与 UNISOC（#4299 独立写盘引擎前仅指引） */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 pb-3">
        <div
          role="group"
          aria-label="导出目标平台"
          className="inline-flex items-center gap-1 rounded-lg bg-muted/60 p-1"
        >
          <button
            type="button"
            data-testid="handoff-platform-mtk"
            aria-pressed={platform === 'mtk'}
            onClick={() => {
              setPlatform('mtk');
              setActionError(null);
            }}
            className={cn(
              'rounded-md border border-transparent px-3 py-1 text-xs font-medium transition-colors',
              platform === 'mtk'
                ? 'border-border/80 bg-background text-foreground shadow-xs'
                : 'text-muted-foreground hover:text-foreground',
            )}
          >
            MTK（aee_exp）
          </button>
          <button
            type="button"
            data-testid="handoff-platform-unisoc"
            aria-pressed={platform === 'unisoc'}
            onClick={() => {
              setPlatform('unisoc');
              setActionError(null);
            }}
            className={cn(
              'rounded-md border border-transparent px-3 py-1 text-xs font-medium transition-colors',
              platform === 'unisoc'
                ? 'border-border/80 bg-background text-foreground shadow-xs'
                : 'text-muted-foreground hover:text-foreground',
            )}
          >
            展锐（UNISOC）
          </button>
        </div>

        <span className={cn('text-xs', TEXT.caption)}>
          A 段只读预检与冻结预览，不写 15.4 共享根
        </span>
      </div>

      {platform === 'unisoc' ? (
        <div
          data-testid="handoff-unisoc-guidance"
          className="space-y-3 rounded-lg border border-border bg-muted/20 p-4 text-sm"
        >
          <div className="flex items-start gap-2.5">
            <Info className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
            <div className="space-y-1">
              <div className={cn('font-medium', TEXT.heading)}>
                展锐（UNISOC）15.4 Yloginfo 自动导出正在独立需求 #4299 推进中
              </div>
              <p className={cn('text-xs leading-relaxed', TEXT.subtitle)}>
                现行控制面{' '}
                <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px] text-foreground">
                  /api/v1/jira/handoff/*
                </code>{' '}
                后端强校验仅允许字面{' '}
                <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px] text-foreground">
                  mtk
                </code>
                （非 mtk 均由后端 400 硬拦截），不会绕过覆盖率门禁或向 15.4 共享根写入任何未校验产物。
              </p>
            </div>
          </div>
          <ol className={cn('list-decimal space-y-1.5 pl-6 text-xs', TEXT.body)}>
            <li>
              在专项任务详情页核对目标主机 Agent{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">
                Scan-Result-GT
              </code>{' '}
              版本（需 2026.12.01+ 以规避 Assert CausedBy 乱码）。
            </li>
            <li>
              确认目标 PlanRun 进入终态后，按{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">
                unisoc-stability-result-collect
              </code>{' '}
              SOP 执行过滤 ADB 扫描并上送 org 报表。
            </li>
            <li>
              在控制面触发 merge 与冻结 DLE 后，按标准流程完成 15.4{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">
                Yloginfo
              </code>{' '}
              / Ngong 交付。
            </li>
          </ol>
        </div>
      ) : (
        <>
          <p className={cn('text-sm', TEXT.subtitle)}>
            选择根专项任务（自动展开整棵主/子任务树）或显式指定 1..N 个 PlanRun，运行 A 段双门禁预检并生成冻结预览包（manifest / 预览 .xls / 复核工作簿）。
          </p>

          {hasPlanRunsApi && (
            <div className="space-y-2 rounded-lg border border-border/80 bg-muted/20 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className={cn('inline-flex items-center gap-1.5 text-xs font-medium', TEXT.heading)}>
                  <GitBranch className="h-3.5 w-3.5 text-primary" />
                  按根专项任务自动展开全树
                </span>
                {expandingRoot && (
                  <span className={cn('inline-flex items-center gap-1 text-xs', TEXT.subtitle)}>
                    <Loader2 className="h-3 w-3 animate-spin" />
                    正在展开任务树…
                  </span>
                )}
              </div>
              <SearchableSelect
                value={selectedRootValue}
                onChange={(nextVal) => {
                  setSelectedRootValue(nextVal);
                  if (nextVal === 'all') {
                    setExpandedTree(null);
                    setPreflight(null);
                    return;
                  }
                  const rid = Number(nextVal);
                  if (Number.isInteger(rid) && rid > 0) {
                    void expandRootTree(rid);
                  }
                }}
                options={rootRunOptions}
                allLabel="选择近期根专项任务（自动展开主/子任务）"
                searchPlaceholder="搜索根任务 ID、项目 key 或方案名称…"
                ariaLabel="按根专项任务选择"
                testId="handoff-root-run-select"
                className="w-full"
              />
              {expandedTree && (
                <div
                  className="flex flex-wrap items-center gap-1.5 pt-1 text-xs"
                  data-testid="handoff-expanded-tree-nodes"
                >
                  <span className={TEXT.caption}>
                    已展开根树 #{expandedTree.root_plan_run_id}（{expandedTree.plan_run_ids.length} 节点 ·{' '}
                    {usingWholeRootTree ? '整树模式 root_plan_run_id' : '已手动微调为子集 plan_run_ids'}）：
                  </span>
                  {expandedTree.items.map((node) => (
                    <span
                      key={node.plan_run_id}
                      className={cn(
                        'inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[11px]',
                        node.chain_role === 'root' ? STATUS_CHIP.primary : STATUS_CHIP.muted,
                      )}
                    >
                      <span>#{node.plan_run_id}</span>
                      <span className="font-sans text-[10px]">
                        {CHAIN_ROLE_LABELS[node.chain_role] ?? node.chain_role}
                      </span>
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          <div className="grid gap-3 sm:grid-cols-2">
            <label className="block space-y-1 sm:col-span-2">
              <span className={FORM.label}>PlanRun ID（逗号分隔；选根任务后自动回填，可手动微调子集）</span>
              <input
                className={FORM.input}
                data-testid="handoff-plan-run-ids"
                value={planRunIdsText}
                onChange={(e) => {
                  setPlanRunIdsText(e.target.value);
                  setPreflight(null);
                }}
                placeholder="例如 1594, 1595"
              />
            </label>
            <label className="block space-y-1">
              <span className={FORM.label}>快照截止（可选，ISO-8601）</span>
              <input
                className={FORM.input}
                data-testid="handoff-snapshot-cutoff"
                value={snapshotCutoff}
                onChange={(e) => {
                  setSnapshotCutoff(e.target.value);
                  setPreflight(null);
                }}
                placeholder="留空 = 当前 UTC"
              />
            </label>
            <label className="block space-y-1">
              <span className={FORM.label}>目标目录提示（可选，仅预览占位）</span>
              <input
                className={FORM.input}
                data-testid="handoff-target-folder-hint"
                value={targetFolderHint}
                onChange={(e) => setTargetFolderHint(e.target.value)}
                placeholder="不写 15.4，仅 Path 占位"
              />
            </label>
            <label className="flex items-center gap-2 text-xs sm:col-span-2">
              <input
                type="checkbox"
                className="h-3.5 w-3.5 rounded border-border accent-primary"
                data-testid="handoff-allow-periodic-snapshot"
                checked={allowPeriodicSnapshot}
                onChange={(e) => {
                  setAllowPeriodicSnapshot(e.target.checked);
                  setPreflight(null);
                }}
              />
              <span className={TEXT.body}>
                允许运行中快照（无已关闭 FINAL / 现行报表时读取最新已关闭 PERIODIC 轮次，默认仅终态）
              </span>
            </label>
          </div>

          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              size="sm"
              data-testid="handoff-preflight-btn"
              disabled={planRunIds.length === 0 || preflightMut.isPending || expandingRoot}
              onClick={() => preflightMut.mutate()}
            >
              {preflightMut.isPending ? (
                <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
              ) : (
                <Search className="mr-1.5 h-3.5 w-3.5" />
              )}
              运行预检
            </Button>
            <Button
              type="button"
              size="sm"
              data-testid="handoff-generate-btn"
              disabled={generateBlockedReason != null || createMut.isPending || expandingRoot}
              title={generateBlockedReason ?? '生成 A 段 PENDING_EXPORT 交付包'}
              onClick={() => createMut.mutate()}
            >
              {createMut.isPending ? (
                <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
              ) : (
                <Play className="mr-1.5 h-3.5 w-3.5" />
              )}
              生成交付包
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              data-testid="handoff-history-toggle"
              onClick={() => setShowHistory((v) => !v)}
            >
              <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
              {showHistory ? '隐藏历史' : '历史交付包'}
            </Button>
          </div>

          {generateBlockedReason && preflight && !coverageOk && (
            <div
              className={cn('rounded-md px-3 py-2 text-sm', ALERT_BOX.destructive)}
              data-testid="handoff-generate-blocked"
            >
              {generateBlockedReason}
              {preflight.runs.some((r) => r.missing_hosts.length > 0) && (
                <span className="mt-0.5 block text-xs">
                  缺失主机：
                  {preflight.runs
                    .filter((r) => r.missing_hosts.length > 0)
                    .map((r) => `#${r.plan_run_id}[${r.missing_hosts.join(',')}]`)
                    .join('；')}
                </span>
              )}
            </div>
          )}

          {actionError && (
            <InlineError message={actionError} onRetry={() => setActionError(null)} />
          )}

          {!preflight && !activeBundle && (
            <InlineEmpty bordered testId="handoff-empty-state">
              选择根专项任务或填写 PlanRun ID 后先运行预检，确认覆盖率双门禁通过再生成交付包
            </InlineEmpty>
          )}

          {preflight && <CoverageGatePanel preflight={preflight} />}

          {showHistory && (
            <div className="space-y-2" data-testid="handoff-history-panel">
              <div className={cn('text-sm font-medium', TEXT.heading)}>历史交付包</div>
              {historyQ.isError && (
                <InlineError
                  message="历史交付包加载失败"
                  onRetry={() => void historyQ.refetch()}
                />
              )}
              {historyQ.isPending ? (
                <div className={cn('flex items-center gap-1.5 text-xs', TEXT.subtitle)}>
                  <Loader2 className="h-3 w-3 animate-spin" /> 加载中…
                </div>
              ) : (historyQ.data?.length ?? 0) === 0 ? (
                <InlineEmpty bordered>暂无历史交付包</InlineEmpty>
              ) : (
                <ul className="divide-y rounded-md border border-border text-xs">
                  {historyQ.data?.map((item) => (
                    <li key={item.handoff_id} className="flex flex-wrap items-center gap-2 px-3 py-2">
                      <button
                        type="button"
                        className="font-mono underline-offset-2 hover:underline"
                        data-testid={`handoff-history-${item.handoff_id}`}
                        onClick={() => void openHistoryItem(item)}
                      >
                        {item.handoff_id}
                      </button>
                      <span
                        className={cn(
                          'rounded px-1.5 py-0.5',
                          item.status === 'PENDING_EXPORT' ? STATUS_CHIP.warning : STATUS_CHIP.success,
                        )}
                      >
                        {item.status}
                      </span>
                      <span className={TEXT.caption}>
                        runs [{item.plan_run_ids.join(',')}] · {item.issue_count_total} 问题 ·{' '}
                        {formatLocalDateTime(item.created_at)}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {activeBundle && (
            <BundleDetail
              bundle={activeBundle}
              onDownload={(kind, build) => void handleDownload(kind, build)}
              downloadingKey={downloadingKey}
            />
          )}
        </>
      )}
    </div>
  );
}
