import { useCallback, useState } from 'react';
import { useInfiniteQuery } from '@tanstack/react-query';
import { AlertTriangle, Download, Loader2, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { InlineError } from '@/components/ui/error-state';
import { SearchableSelect } from '@/components/ui/searchable-select';
import { Skeleton } from '@/components/ui/skeleton';
import {
  Table,
  TableBody,
  TableCell,
  TableEmptyRow,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { ALERT_BOX, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { v2Keys } from '@/utils/api/queryKeys';
import {
  v2Api,
  type V2Custom4CJobSummaryOut,
  type V2CustomArtifactItemOut,
  type V2CustomArtifactDownloadUrlOut,
  type V2PlanRunLiveStateOut,
} from '@/utils/api/v2Client';
import type { PlanRunStatus } from '@/utils/api/types';
import { formatBytes, formatDateTimeFull, formatTimeFromMs } from '@/utils/format';
import { isPlanRunTerminal } from './planRunStatus';

/**
 * V2-S6 U3：PlanRun 4C 自定义循环摘要与自定义产物只读子面板（#4767 v1.2 / #4770）。
 *
 * - 摘要与事件复用父组件传入的 live.jobs[].custom_4c（不重复拉 planRunLiveState）；
 * - 列表仅在 live && v2_enabled !== false && execution_engine ∈ {v2, mixed} 时启用，
 *   纯 V1 或 v2_enabled === false 时 enabled: false 且返回 null（零网络请求）；
 * - 下载只走用户态 planRunCustomArtifactDownloadUrl，经临时 <a href rel="noopener noreferrer">
 *   原生点击导航触发（避开预签名跨域 fetch 的 CORS 限制），严禁复用 agent-secret 预签名下载端点。
 */
export interface V2Custom4CPanelProps {
  runId: number;
  live?: V2PlanRunLiveStateOut | null;
}

const PAGE_SIZE = 50;
const MAX_EVENT_ROWS = 20;

const DEGRADED_CODE_TEXT: Record<string, string> = {
  V2_OBJECT_STORE_UNAVAILABLE: '对象存储暂不可用，4C 产物列表已进入脱敏降级保护，稍后自动重试',
  V2_DISABLED: 'V2 对象存储开关未启用',
};

const PRIORITY_METRIC_KEYS = ['decision', 'recovery_count'];

function outcomeChipClass(outcome: string): string {
  const normalized = outcome.trim().toUpperCase();
  if (normalized === 'SUCCEEDED' || normalized === 'SUCCESS' || normalized === 'OK') {
    return STATUS_CHIP.success;
  }
  if (
    normalized === 'FAILED'
    || normalized === 'TIMED_OUT'
    || normalized === 'TIMEOUT'
    || normalized === 'ERROR'
  ) {
    return STATUS_CHIP.destructive;
  }
  if (normalized === 'RUNNING') return STATUS_CHIP.primary;
  return STATUS_CHIP.muted;
}

function isRecoveryEventName(eventName: string): boolean {
  return /restart|recover|heal|reboot|kill/i.test(eventName);
}

function formatLastMetrics(
  metrics: Record<string, unknown> | undefined,
): Array<{ key: string; text: string }> {
  if (!metrics || typeof metrics !== 'object') return [];
  const entries = Object.entries(metrics)
    .filter(([, value]) => value === null || ['string', 'number', 'boolean'].includes(typeof value))
    .map(([key, value]) => ({
      key,
      text: `${key}=${value === null ? 'null' : String(value)}`,
    }));
  entries.sort((a, b) => {
    const pa = PRIORITY_METRIC_KEYS.indexOf(a.key);
    const pb = PRIORITY_METRIC_KEYS.indexOf(b.key);
    const ra = pa === -1 ? PRIORITY_METRIC_KEYS.length : pa;
    const rb = pb === -1 ? PRIORITY_METRIC_KEYS.length : pb;
    if (ra !== rb) return ra - rb;
    return a.key.localeCompare(b.key);
  });
  return entries.slice(0, 8);
}

function triggerBrowserDownload(url: string): void {
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.rel = 'noopener noreferrer';
  anchor.style.display = 'none';
  document.body.appendChild(anchor);
  try {
    anchor.click();
  } finally {
    anchor.remove();
  }
}

function isSafeHttpUrl(url: unknown): url is string {
  if (typeof url !== 'string') return false;
  if (!url.startsWith('http://') && !url.startsWith('https://')) return false;
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

export function V2Custom4CPanel({ runId, live }: V2Custom4CPanelProps) {
  const [jobFilter, setJobFilter] = useState<string>('all');
  const jobFilterId =
    jobFilter !== 'all' && /^[1-9]\d*$/.test(jobFilter) ? Number(jobFilter) : null;

  const shouldQuery =
    Boolean(live)
    && live?.v2_enabled !== false
    && (live?.execution_engine === 'v2' || live?.execution_engine === 'mixed')
    && Number.isFinite(runId)
    && runId > 0;

  // useInfiniteQuery 承载游标「加载更多」：WS 前缀失效时按最新 next_cursor 顺序重取已加载页，
  // 避免手工累加 state 在前缀失效后残留旧游标页。
  const listQuery = useInfiniteQuery({
    queryKey: v2Keys.planRunCustomArtifacts(runId, {
      job_id: jobFilterId,
      limit: PAGE_SIZE,
    }),
    queryFn: ({ pageParam }) =>
      v2Api.monitoring.planRunCustomArtifacts(runId, {
        limit: PAGE_SIZE,
        ...(jobFilterId !== null ? { job_id: jobFilterId } : {}),
        ...(pageParam ? { cursor: pageParam } : {}),
      }),
    initialPageParam: '',
    getNextPageParam: (lastPage) =>
      lastPage.truncated && lastPage.next_cursor ? lastPage.next_cursor : undefined,
    enabled: shouldQuery,
    retry: false,
    refetchInterval: (query) => {
      const pages = query.state.data?.pages;
      if (pages?.some((page) => page.v2_enabled === false)) return false;
      if (isPlanRunTerminal(live?.status as PlanRunStatus | null | undefined)) return false;
      return 30_000;
    },
  });

  // 用 useState 惰性初始化持有稳定可变 Set（同一拍内同步 has/add 防双击，且不触发 react-hooks/refs）
  const [inFlightGuard] = useState(() => ({ keys: new Set<string>() }));
  const [downloadingKeys, setDownloadingKeys] = useState<ReadonlySet<string>>(() => new Set());
  const [downloadError, setDownloadError] = useState<string | null>(null);

  const handleDownload = useCallback(async (item: V2CustomArtifactItemOut) => {
    const objectKey = item.object_key;
    if (!objectKey || inFlightGuard.keys.has(objectKey)) return;
    inFlightGuard.keys.add(objectKey);
    setDownloadingKeys(new Set(inFlightGuard.keys));
    setDownloadError(null);
    try {
      const res: V2CustomArtifactDownloadUrlOut =
        await v2Api.monitoring.planRunCustomArtifactDownloadUrl(runId, {
          object_key: objectKey,
        });
      const downloadUrl = res?.download_url;
      if (!isSafeHttpUrl(downloadUrl)) {
        throw new Error('unsupported download url scheme');
      }
      triggerBrowserDownload(downloadUrl);
    } catch {
      setDownloadError('获取下载地址失败或链接不合法，请稍后重试（不影响其他产物下载）');
    } finally {
      inFlightGuard.keys.delete(objectKey);
      setDownloadingKeys(new Set(inFlightGuard.keys));
    }
  }, [inFlightGuard, runId]);

  if (!shouldQuery || !live) return null;

  const summaryJobs = (live.jobs ?? [])
    .filter((job) => job.custom_4c != null)
    .map((job) => ({
      jobKey: job.job_id,
      deviceSerial: job.device_serial,
      summary: job.custom_4c as V2Custom4CJobSummaryOut,
    }));

  const eventEntries = summaryJobs
    .flatMap(({ summary }) =>
      (summary.events ?? []).map((ev) => ({
        jobId: summary.job_id || 0,
        ev,
      })),
    )
    .sort((a, b) => (b.ev.ts_unix_ms ?? 0) - (a.ev.ts_unix_ms ?? 0))
    .slice(0, MAX_EVENT_ROWS);

  const pages = listQuery.data?.pages ?? [];
  const rawItems = pages.flatMap((page) => page.items ?? []);
  const seenObjectKeys = new Set<string>();
  const items: V2CustomArtifactItemOut[] = [];
  for (const item of rawItems) {
    if (seenObjectKeys.has(item.object_key)) continue;
    seenObjectKeys.add(item.object_key);
    items.push(item);
  }

  const lastPage = pages.length > 0 ? pages[pages.length - 1] : undefined;
  const hasMore = Boolean(lastPage && lastPage.truncated && lastPage.next_cursor);
  const degradedPage = pages.find((page) => page.degraded === true);
  const rawDegradedCode = degradedPage?.degraded_code ?? null;
  const safeDegradedCode =
    rawDegradedCode && /^[A-Z][A-Z0-9_]{0,63}$/.test(rawDegradedCode)
      ? rawDegradedCode
      : null;
  const listV2Disabled =
    pages.length > 0 && pages.every((page) => page.v2_enabled === false);

  const optionMap = new Map<number, string>();
  for (const job of live.jobs ?? []) {
    if (typeof job.job_id === 'number' && job.job_id > 0) {
      optionMap.set(job.job_id, `#${job.job_id}${job.device_serial ? ` · ${job.device_serial}` : ''}`);
    }
  }
  for (const item of items) {
    if (typeof item.job_id === 'number' && item.job_id > 0 && !optionMap.has(item.job_id)) {
      optionMap.set(item.job_id, `#${item.job_id}`);
    }
  }
  if (jobFilterId !== null && !optionMap.has(jobFilterId)) {
    optionMap.set(jobFilterId, `#${jobFilterId}`);
  }
  const jobOptions = [...optionMap.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([id, label]) => ({ value: String(id), label }));

  return (
    <section
      data-testid="v2-custom-4c-panel"
      className="space-y-3 border-t border-border pt-3"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <h3 className={cn('text-xs font-semibold', TEXT.heading)}>4C 自定义循环与产物</h3>
        <span className={cn('rounded border px-1.5 py-0.5 text-[11px]', STATUS_CHIP.primary)}>
          4C
        </span>
        <span className={cn('rounded border px-1.5 py-0.5 text-[11px]', STATUS_CHIP.muted)}>
          只读
        </span>
      </div>

      {/* 4C 循环摘要（复用 live.jobs[].custom_4c） */}
      <div className="space-y-2" data-testid="v2-custom-4c-summary">
        <h4 className={cn('text-xs font-medium', TEXT.subtitle)}>4C 循环摘要</h4>
        {summaryJobs.length === 0 ? (
          <p
            className="text-xs text-muted-foreground"
            data-testid="v2-custom-4c-summary-empty"
          >
            尚无 4C 循环摘要上报
          </p>
        ) : (
          <div className="space-y-2">
            {summaryJobs.map(({ jobKey, deviceSerial, summary }) => {
              const steps = Object.entries(summary.steps ?? {}).sort(([a], [b]) =>
                a.localeCompare(b),
              );
              return (
                <div
                  key={jobKey}
                  data-testid={`v2-custom-4c-job-${jobKey}`}
                  className="space-y-2 rounded-md border border-border bg-background p-2.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span className={cn('font-mono font-semibold', TEXT.heading)}>
                      作业 #{jobKey}
                      {deviceSerial ? ` · ${deviceSerial}` : ''}
                    </span>
                    <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
                      <span
                        data-testid={`v2-custom-4c-ticks-${jobKey}`}
                        className={cn('rounded px-1.5 py-0.5', STATUS_CHIP.muted)}
                      >
                        ticks {summary.ticks}
                      </span>
                      <span
                        data-testid={`v2-custom-4c-errors-${jobKey}`}
                        className={cn(
                          'rounded px-1.5 py-0.5',
                          summary.errors > 0 ? STATUS_CHIP.destructive : STATUS_CHIP.muted,
                        )}
                      >
                        errors {summary.errors}
                      </span>
                      <span
                        data-testid={`v2-custom-4c-upload-ok-${jobKey}`}
                        className={cn('rounded px-1.5 py-0.5', STATUS_CHIP.success)}
                      >
                        upload_ok {summary.upload_ok}
                      </span>
                      <span
                        data-testid={`v2-custom-4c-upload-errors-${jobKey}`}
                        className={cn(
                          'rounded px-1.5 py-0.5',
                          summary.upload_errors > 0
                            ? STATUS_CHIP.destructive
                            : STATUS_CHIP.muted,
                        )}
                      >
                        upload_errors {summary.upload_errors}
                      </span>
                    </div>
                  </div>

                  {steps.length > 0 && (
                    <div className="space-y-1.5">
                      {steps.map(([, step]) => {
                        const metricEntries = formatLastMetrics(step.last_metrics);
                        return (
                          <div
                            key={step.step_key}
                            data-testid={`v2-custom-4c-step-${step.step_key}`}
                            className="rounded border border-border/60 bg-muted/30 px-2 py-1.5 text-xs"
                          >
                            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                              <span className={cn('font-mono font-medium', TEXT.heading)}>
                                {step.action_name}@{step.action_version}
                              </span>
                              <span className={cn('font-mono text-[11px]', TEXT.caption)}>
                                {step.step_key}
                              </span>
                              <span
                                data-testid={`v2-custom-4c-outcome-${step.step_key}`}
                                className={cn(
                                  'inline-flex rounded px-1.5 py-0.5 text-[11px] font-medium',
                                  outcomeChipClass(step.last_outcome),
                                )}
                              >
                                {step.last_outcome || 'UNKNOWN'}
                              </span>
                            </div>
                            <div
                              className={cn(
                                'mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]',
                                TEXT.subtitle,
                              )}
                            >
                              <span
                                data-last-tick-ms={step.last_tick_unix_ms}
                                title={`last_tick_unix_ms=${step.last_tick_unix_ms}`}
                              >
                                最近拍{' '}
                                {step.last_tick_unix_ms > 0
                                  ? formatTimeFromMs(step.last_tick_unix_ms)
                                  : '—'}
                              </span>
                              <span className="font-mono">
                                ticks {step.ticks} · errors {step.errors}
                              </span>
                              {step.last_message ? (
                                <span className="truncate" title={step.last_message}>
                                  {step.last_message}
                                </span>
                              ) : null}
                            </div>
                            {metricEntries.length > 0 && (
                              <div className="mt-1 flex flex-wrap gap-1">
                                {metricEntries.map((metric) => (
                                  <span
                                    key={metric.key}
                                    data-metric-key={metric.key}
                                    className={cn(
                                      'rounded px-1.5 py-0.5 font-mono text-[11px]',
                                      STATUS_CHIP.muted,
                                    )}
                                  >
                                    {metric.text}
                                  </span>
                                ))}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* 4C 事件与自愈标注 */}
      <div className="space-y-1.5" data-testid="v2-custom-4c-events">
        <h4 className={cn('text-xs font-medium', TEXT.subtitle)}>4C 事件与自愈标注</h4>
        {eventEntries.length === 0 ? (
          <p className="text-xs text-muted-foreground" data-testid="v2-custom-4c-events-empty">
            暂无 4C 自愈或状态事件
          </p>
        ) : (
          <ul className="space-y-1">
            {eventEntries.map(({ jobId, ev }, index) => {
              const recovery = isRecoveryEventName(String(ev.event ?? ''));
              return (
                <li
                  key={`${jobId}-${ev.ts_unix_ms}-${ev.event}-${index}`}
                  data-testid={`v2-custom-4c-event-${index}`}
                  data-recovery={recovery ? 'true' : 'false'}
                  className={cn(
                    'flex flex-wrap items-center gap-x-2 gap-y-1 rounded border px-2 py-1 text-xs',
                    recovery
                      ? 'border-warning/25 bg-warning/5'
                      : 'border-border/60 bg-muted/20',
                  )}
                >
                  <span
                    className={cn(
                      'rounded px-1.5 py-0.5 text-[10px] font-medium',
                      recovery ? STATUS_CHIP.warning : STATUS_CHIP.muted,
                    )}
                  >
                    {recovery ? '自愈' : '事件'}
                  </span>
                  <span
                    className={cn(
                      'font-mono font-semibold',
                      recovery ? 'text-warning-text' : TEXT.heading,
                    )}
                  >
                    {ev.event || 'unknown'}
                  </span>
                  <span className="font-mono text-[11px] text-muted-foreground">
                    job #{jobId} · step {ev.step_id || '—'}
                  </span>
                  {ev.detail ? (
                    <span className="font-mono text-[11px]">{ev.detail}</span>
                  ) : null}
                  <span
                    className="ml-auto font-mono text-[11px] text-muted-foreground"
                    data-ts-unix-ms={ev.ts_unix_ms}
                    title={`ts_unix_ms=${ev.ts_unix_ms}`}
                  >
                    {ev.ts_unix_ms > 0 ? formatTimeFromMs(ev.ts_unix_ms) : '—'}
                  </span>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {/* 4C 自定义产物列表与下载 */}
      <div className="space-y-2" data-testid="v2-custom-4c-artifacts">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className={cn('text-xs font-medium', TEXT.subtitle)}>
            4C 自定义产物（{items.length}）
          </h4>
          <div className="flex items-center gap-2">
            <span className={cn('text-[11px]', TEXT.caption)}>按作业筛选</span>
            <SearchableSelect
              value={jobFilter}
              onChange={setJobFilter}
              options={jobOptions}
              allValue="all"
              allLabel="全部作业"
              searchPlaceholder="输入 Job ID 或序列号过滤"
              ariaLabel="按作业筛选 4C 产物"
              testId="v2-custom-4c-job-filter"
              className="w-48"
            />
          </div>
        </div>

        {degradedPage && (
          <div
            data-testid="v2-custom-4c-degraded"
            role="status"
            className={cn(
              'flex items-start gap-2 rounded-md px-3 py-2 text-xs',
              ALERT_BOX.warning,
            )}
          >
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <div className="min-w-0 space-y-0.5">
              <p className="font-medium">
                {safeDegradedCode
                  ? (DEGRADED_CODE_TEXT[safeDegradedCode] ?? '产物存储服务暂时降级')
                  : '产物存储服务暂时降级（已隐藏内部连接细节）'}
              </p>
              <p className="text-[11px]">
                脱敏错误码：{safeDegradedCode ?? 'DEGRADED'}；4C 循环摘要仍可正常查看。
              </p>
            </div>
          </div>
        )}

        {downloadError && (
          <div
            data-testid="v2-custom-4c-download-error"
            role="alert"
            className={cn(
              'flex items-center justify-between gap-2 rounded-md px-3 py-2 text-xs',
              ALERT_BOX.destructive,
            )}
          >
            <span>{downloadError}</span>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5"
              aria-label="关闭下载错误提示"
              onClick={() => setDownloadError(null)}
            >
              <X className="h-3.5 w-3.5" />
            </Button>
          </div>
        )}

        {listQuery.isError && pages.length === 0 ? (
          <InlineError
            message="4C 自定义产物列表加载失败"
            onRetry={() => void listQuery.refetch()}
          />
        ) : listQuery.isPending ? (
          <div className="space-y-1.5" data-testid="v2-custom-4c-loading">
            <Skeleton className="h-6 w-40" />
            <Skeleton className="h-20 w-full" />
          </div>
        ) : listV2Disabled ? (
          <p
            className="text-xs text-muted-foreground"
            data-testid="v2-custom-4c-list-disabled"
          >
            后端 V2 产物列举开关未启用（v2_enabled=false）。
          </p>
        ) : (
          <div className="overflow-x-auto rounded-md border border-border">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="h-8">文件名</TableHead>
                  <TableHead className="h-8">Job</TableHead>
                  <TableHead className="h-8">Step Key</TableHead>
                  <TableHead className="h-8">大小</TableHead>
                  <TableHead className="h-8">最后修改</TableHead>
                  <TableHead className="h-8">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.length === 0 ? (
                  <TableEmptyRow colSpan={6}>暂无 4C 自定义产物</TableEmptyRow>
                ) : (
                  items.map((item) => {
                    const isDownloading = downloadingKeys.has(item.object_key);
                    return (
                      <TableRow
                        key={item.object_key}
                        data-testid="v2-custom-4c-artifact-row"
                        data-object-key={item.object_key}
                      >
                        <TableCell className="py-1.5 text-xs">
                          <div className={cn('font-medium', TEXT.heading)}>{item.filename}</div>
                          <div
                            className={cn('max-w-[240px] truncate font-mono text-[11px]', TEXT.caption)}
                            title={item.object_key}
                          >
                            {item.rel_path || item.object_key}
                          </div>
                        </TableCell>
                        <TableCell className="py-1.5 font-mono text-xs">
                          {item.job_id != null ? `#${item.job_id}` : '—'}
                        </TableCell>
                        <TableCell className="py-1.5 font-mono text-xs">
                          {item.step_key || '—'}
                        </TableCell>
                        <TableCell className="py-1.5 font-mono text-xs">
                          <span
                            data-size-bytes={item.size_bytes}
                            title={`${item.size_bytes} B`}
                          >
                            {formatBytes(item.size_bytes)}
                          </span>
                        </TableCell>
                        <TableCell className="py-1.5 text-xs">
                          <span
                            data-last-modified={item.last_modified ?? ''}
                            title={item.last_modified ?? undefined}
                          >
                            {item.last_modified ? formatDateTimeFull(item.last_modified) : '—'}
                          </span>
                        </TableCell>
                        <TableCell className="py-1.5 text-xs">
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            disabled={isDownloading}
                            aria-label={`下载 ${item.filename}`}
                            data-object-key={item.object_key}
                            onClick={() => void handleDownload(item)}
                          >
                            {isDownloading ? (
                              <Loader2 className="h-3.5 w-3.5 animate-spin" />
                            ) : (
                              <Download className="h-3.5 w-3.5" />
                            )}
                            {isDownloading ? '下载中…' : '下载'}
                          </Button>
                        </TableCell>
                      </TableRow>
                    );
                  })
                )}
              </TableBody>
            </Table>
          </div>
        )}

        {hasMore && !listV2Disabled && (
          <div className="flex items-center justify-center gap-3 pt-1">
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-testid="v2-custom-4c-load-more"
              disabled={listQuery.isFetchingNextPage}
              onClick={() => void listQuery.fetchNextPage()}
            >
              {listQuery.isFetchingNextPage ? '加载中…' : '加载更多'}
            </Button>
          </div>
        )}
      </div>
    </section>
  );
}
