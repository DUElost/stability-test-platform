import { AlertTriangle, Radio } from 'lucide-react';
import { useQuery } from '@tanstack/react-query';
import {
  Table,
  TableBody,
  TableCell,
  TableEmptyRow,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { InlineError } from '@/components/ui/error-state';
import { Skeleton } from '@/components/ui/skeleton';
import {
  ALERT_BOX,
  PANEL,
  RISK_RATING_TEXT,
  STATUS_CHIP,
  TEXT,
} from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { planRunSubscription } from '@/config';
import { isV2WsEnabled, useRealtimeV2 } from '@/hooks/useRealtimeV2';
import { v2Keys } from '@/utils/api/queryKeys';
import { v2Api } from '@/utils/api/v2Client';
import type { PlanRunStatus } from '@/utils/api/types';
import { formatDateTimeFull } from '@/utils/format';
import { isPlanRunTerminal } from './planRunStatus';
import { V2Custom4CPanel } from './V2Custom4CPanel';

/**
 * V2-S4 U3：PlanRun 运行监控面板（#4576 §1 I1/I6、#4574）。
 *
 * 仅在 `?section=monitoring` 且 `run_context.execution_engine` 为 `v2`/`mixed` 时由
 * `PlanRunDetailPage` 挂载；纯 V1 Run 不挂载（零额外查询/零周期轮询）。
 * 内置独立 `useRealtimeV2(planRunSubscription(runId))`，不受 V1 `isTerminal` 门控，
 * 终态后仍保持订阅直至日志流收敛，避免漏掉 `v2.job.completed` / 交付事件。
 */
export interface V2RunMonitoringPanelProps {
  runId: number;
}

const SIX_STAGES: ReadonlyArray<{ key: string; label: string }> = [
  { key: 'FLASH', label: '1. 刷机' },
  { key: 'PRE_TEST', label: '2. 测试前置' },
  { key: 'TEST_LAUNCH', label: '3. 测试启动' },
  { key: 'LOOP', label: '4. 循环' },
  { key: 'POST_TEST', label: '5. 测试后置' },
  { key: 'FINALIZATION', label: '6. 测试结束' },
];

const STAGE_STATUS_LABEL: Record<string, string> = {
  PENDING: '待开始',
  RUNNING: '进行中',
  SUCCEEDED: '已完成',
  FAILED: '失败',
  ABORTED: '已中止',
  SKIPPED: '已跳过',
  TIMED_OUT: '超时',
  MIXED: '混合',
  UNSPECIFIED: '未开始',
};

const STAGE_STATUS_CHIP: Record<string, string> = {
  RUNNING: STATUS_CHIP.primary,
  SUCCEEDED: STATUS_CHIP.success,
  FAILED: STATUS_CHIP.destructive,
  TIMED_OUT: STATUS_CHIP.destructive,
  ABORTED: STATUS_CHIP.warning,
  SKIPPED: STATUS_CHIP.muted,
  MIXED: STATUS_CHIP.warning,
  PENDING: STATUS_CHIP.muted,
  UNSPECIFIED: STATUS_CHIP.muted,
};

const STAGE_STATUS_BAR: Record<string, string> = {
  RUNNING: 'bg-primary',
  SUCCEEDED: 'bg-success',
  FAILED: 'bg-destructive',
  TIMED_OUT: 'bg-destructive',
  ABORTED: 'bg-warning',
  SKIPPED: 'bg-muted-foreground/40',
  MIXED: 'bg-warning',
  PENDING: 'bg-muted-foreground/25',
  UNSPECIFIED: 'bg-muted-foreground/25',
};

const RISK_LABEL: Record<string, string> = {
  S: 'S 级',
  A: 'A 级',
  B: 'B 级',
  UNKNOWN: '未分级',
};

const RISK_TEXT: Record<string, string> = {
  S: RISK_RATING_TEXT.S,
  A: RISK_RATING_TEXT.A,
  B: RISK_RATING_TEXT.B,
  UNKNOWN: TEXT.subtitle,
};

const UPLOAD_STATE_ORDER: ReadonlyArray<string> = ['VERIFIED', 'GRANTED', 'FAILED', 'NONE'];

const UPLOAD_STATE_LABEL: Record<string, string> = {
  VERIFIED: '已验证',
  GRANTED: '已授权',
  FAILED: '失败',
  NONE: '未上传',
};

const COLLECTOR_HEALTH_LABEL: Record<string, string> = {
  OK: '正常',
  UNSPECIFIED: '未上报',
  ERROR: '采集异常',
  STORAGE_FULL: '存储已满',
  PERMISSION_DENIED: '权限不足',
  TOOL_MISSING: '工具缺失',
};

const BLIND_REASON_LABEL: Record<string, string> = {
  no_stream_state: '无流状态记录',
  collector_alert_active: '采集器告警活跃',
  collector_health_unresolved: '采集器健康未恢复',
};

const REALTIME_STATUS_LABEL: Record<string, string> = {
  connected: '实时连接已建立',
  connecting: '实时连接中',
  disconnected: '实时连接已断开',
  error: '实时连接异常',
};

function stageStatusOf(stages: Record<string, string>, key: string): string {
  return String(stages[key] ?? 'PENDING').trim().toUpperCase() || 'PENDING';
}

export function V2RunMonitoringPanel({ runId }: V2RunMonitoringPanelProps) {
  const wsEnabled = isV2WsEnabled();
  const liveStateQ = useQuery({
    queryKey: v2Keys.planRunLiveState(runId),
    queryFn: () => v2Api.monitoring.planRunLiveState(runId),
    enabled: Number.isFinite(runId) && runId > 0,
    retry: false,
    refetchInterval: (query) => {
      const data = query.state.data;
      if (!data || data.v2_enabled === false) return false;
      const terminal = isPlanRunTerminal(data.status as PlanRunStatus | null | undefined);
      return terminal ? false : 10_000;
    },
  });

  const liveTerminal = isPlanRunTerminal(
    liveStateQ.data?.status as PlanRunStatus | null | undefined,
  );

  const logMonitorQ = useQuery({
    queryKey: v2Keys.planRunLogMonitor(runId),
    queryFn: () => v2Api.monitoring.planRunLogMonitor(runId),
    enabled: Number.isFinite(runId) && runId > 0,
    retry: false,
    refetchInterval: (query) => {
      const data = query.state.data;
      if (!data || data.v2_enabled === false) return false;
      const streams = data.streams ?? [];
      const converged =
        streams.length > 0 && streams.every((stream) => stream.log_stream_complete === true);
      if (liveTerminal && converged) return false;
      return 15_000;
    },
  });

  // 独立订阅 `plan_run:{id}`：不按 `isTerminal` 断连，日志未收敛前持续接收
  // `v2.job.launch_receipt` / `v2.collector.health_alert` / `v2.log.*` / `v2.job.completed`。
  const realtimeEnabled = wsEnabled && liveStateQ.data?.v2_enabled === true;
  const { connectionStatus } = useRealtimeV2(planRunSubscription(runId), {
    enabled: realtimeEnabled,
  });

  const live = liveStateQ.data;
  if (live && live.v2_enabled === false) return null;

  if (liveStateQ.isError && !live) {
    return (
      <section
        data-testid="v2-run-monitoring-panel"
        className={cn(PANEL.root, 'p-3')}
      >
        <InlineError
          message="V2 实时监控加载失败"
          onRetry={() => void liveStateQ.refetch()}
        />
      </section>
    );
  }

  if (!live) {
    return (
      <section
        data-testid="v2-run-monitoring-panel-loading"
        className={cn(PANEL.root, 'space-y-2 p-3')}
      >
        <Skeleton className="h-4 w-40" />
        <Skeleton className="h-20 w-full" />
      </section>
    );
  }

  const jobs = live.jobs ?? [];
  const stages = live.stages ?? {};
  const monitor = logMonitorQ.data;
  const hostAlerts = (monitor?.host_alerts ?? []).filter(
    (alert) => alert.blind || alert.alert_active,
  );
  const blindHostCount = monitor?.blind_host_count ?? 0;
  const collectorBlind =
    live.collector_health_blind
    || live.blind_job_count > 0
    || blindHostCount > 0
    || hostAlerts.length > 0;
  const receiptJobs = jobs.filter((job) => job.launch_receipt?.present === true);
  const issueGroups = monitor?.issue_groups ?? [];
  const riskCounts = monitor?.risk_counts ?? {};
  const uploadCounts = monitor?.representative_upload_counts ?? {};

  return (
    <section
      data-testid="v2-run-monitoring-panel"
      className={cn(PANEL.root, 'space-y-3 p-3')}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <Radio className="h-4 w-4 text-primary" />
          <h2 className={cn('text-sm font-semibold', TEXT.heading)}>V2 实时监控</h2>
          <span className={cn('rounded border px-1.5 py-0.5 text-[11px]', STATUS_CHIP.primary)}>
            六阶段
          </span>
        </div>
        <span
          className={cn('text-[11px]', TEXT.caption)}
          data-testid="v2-monitoring-realtime-status"
        >
          {wsEnabled
            ? (REALTIME_STATUS_LABEL[connectionStatus] ?? '实时状态未知')
            : '实时推送未启用'}
        </span>
      </div>

      {!live.kv_available && (
        <div
          data-testid="v2-kv-unavailable-note"
          className={cn('rounded-md px-3 py-2 text-xs', ALERT_BOX.info)}
        >
          KV 实时进度不可用：当前阶段与凭证来自持久化流状态，不等于实时采集进度。
        </div>
      )}

      {/* 六阶段进度条 */}
      <div className="space-y-2" data-testid="v2-six-stage-progress">
        <div
          className="flex h-1.5 w-full overflow-hidden rounded-full bg-muted"
          aria-hidden
          data-testid="v2-six-stage-bar"
        >
          {SIX_STAGES.map((stage) => {
            const status = stageStatusOf(stages, stage.key);
            return (
              <div
                key={stage.key}
                className={cn(
                  'flex-1 border-r border-border last:border-r-0',
                  STAGE_STATUS_BAR[status] ?? STAGE_STATUS_BAR.PENDING,
                )}
              />
            );
          })}
        </div>
        <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-3 lg:grid-cols-6">
          {SIX_STAGES.map((stage) => {
            const status = stageStatusOf(stages, stage.key);
            return (
              <div
                key={stage.key}
                data-testid={`v2-stage-${stage.key}`}
                className="rounded-md border border-border bg-background px-2 py-1.5"
              >
                <div className={cn('truncate text-[11px] font-medium', TEXT.subtitle)}>
                  {stage.label}
                </div>
                <span
                  className={cn(
                    'mt-1 inline-flex rounded border px-1.5 py-0.5 text-[11px] font-medium',
                    STAGE_STATUS_CHIP[status] ?? STATUS_CHIP.muted,
                  )}
                >
                  {STAGE_STATUS_LABEL[status] ?? '未知'}
                </span>
              </div>
            );
          })}
        </div>
      </div>

      {/* LaunchReceipt 活跃实证与有效计时起点 */}
      <div className="space-y-1.5">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
          <span className={TEXT.subtitle}>启动凭证（LaunchReceipt）</span>
          <span
            className={cn('font-medium', TEXT.heading)}
            data-testid="v2-launch-receipt-count"
          >
            {live.launch_receipt_count}/{jobs.length} 作业已记录
          </span>
          <span className={TEXT.subtitle}>有效计时起点</span>
          <span
            className={cn('font-medium', TEXT.heading)}
            data-testid="v2-effective-timing-start"
          >
            {live.effective_timing_start
              ? formatDateTimeFull(live.effective_timing_start)
              : '尚未确定（等待全部作业启动凭证验证）'}
          </span>
        </div>
        {receiptJobs.length > 0 ? (
          <div className="max-h-48 overflow-auto rounded-md border border-border">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="h-8">Job</TableHead>
                  <TableHead className="h-8">设备</TableHead>
                  <TableHead className="h-8">主机</TableHead>
                  <TableHead className="h-8">凭证</TableHead>
                  <TableHead className="h-8">活跃 PID</TableHead>
                  <TableHead className="h-8">启动时间</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {receiptJobs.map((job) => {
                  const receipt = job.launch_receipt;
                  return (
                    <TableRow
                      key={job.job_id}
                      data-testid={`v2-launch-receipt-${job.job_id}`}
                    >
                      <TableCell className="py-1.5 font-mono text-xs">#{job.job_id}</TableCell>
                      <TableCell className="py-1.5 font-mono text-xs">
                        {job.device_serial || '—'}
                      </TableCell>
                      <TableCell className="py-1.5 font-mono text-xs">
                        {job.host_id || '—'}
                      </TableCell>
                      <TableCell className="py-1.5 text-xs">
                        <span
                          className={cn(
                            'inline-flex rounded border px-1.5 py-0.5 text-[11px]',
                            receipt?.verified ? STATUS_CHIP.success : STATUS_CHIP.warning,
                          )}
                        >
                          {receipt?.verified ? '已验证' : '待验证'}
                        </span>
                      </TableCell>
                      <TableCell
                        className="py-1.5 font-mono text-xs"
                        data-testid={`v2-launch-pid-${job.job_id}`}
                      >
                        {receipt?.active_pid != null ? receipt.active_pid : '—'}
                      </TableCell>
                      <TableCell className="py-1.5 text-xs">
                        {receipt?.launched_at ? formatDateTimeFull(receipt.launched_at) : '—'}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        ) : (
          <p
            className="text-xs text-muted-foreground"
            data-testid="v2-launch-receipt-empty"
          >
            尚无 LaunchReceipt 活跃实证
          </p>
        )}
      </div>

      {/* 各主机 collector_health 盲态告警横幅 */}
      {collectorBlind && (
        <div
          data-testid="v2-collector-blind-banner"
          className={cn('flex items-start gap-2 rounded-md px-3 py-2 text-xs', ALERT_BOX.warning)}
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <div className="min-w-0 space-y-1">
            <p className="font-semibold">
              日志盲态告警：
              {blindHostCount > 0
                ? `${blindHostCount} 台主机采集器健康异常`
                : `${live.blind_job_count} 个作业采集器健康异常`}
            </p>
            {hostAlerts.length > 0 ? (
              <ul className="space-y-0.5">
                {hostAlerts.map((alert) => {
                  const healthStatus = String(alert.collector_health_status || '').toUpperCase();
                  const reasons = (alert.reasons ?? [])
                    .map((reason) => BLIND_REASON_LABEL[reason] ?? '其他异常')
                    .join('、');
                  return (
                    <li
                      key={`${alert.host_id}-${alert.state}`}
                      data-testid={`v2-blind-host-${alert.host_id}`}
                    >
                      <span className="font-mono font-medium">{alert.host_id || '未知主机'}</span>
                      {' · '}
                      {COLLECTOR_HEALTH_LABEL[healthStatus] ?? '状态未知'}
                      {reasons ? ` · ${reasons}` : ''}
                      {alert.collector_health_detail ? ` · ${alert.collector_health_detail}` : ''}
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p>运行态尚未收敛，检测到采集器盲态；请结合下方日志监控确认受影响主机。</p>
            )}
          </div>
        </div>
      )}

      {/* 实时去重问题摘要 */}
      <div className="space-y-2" data-testid="v2-log-monitor-section">
        <h3 className={cn('text-xs font-semibold', TEXT.heading)}>实时去重问题摘要</h3>
        {logMonitorQ.isError && !monitor ? (
          <InlineError
            message="V2 实时日志监控加载失败"
            onRetry={() => void logMonitorQ.refetch()}
          />
        ) : !monitor ? (
          <Skeleton className="h-16 w-full" />
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
              <span
                className={cn('rounded border px-2 py-0.5 font-medium', STATUS_CHIP.muted)}
                data-testid="v2-log-occurrence-count"
              >
                发生次数 {monitor.occurrence_count}
              </span>
              <span
                className={cn('rounded border px-2 py-0.5 font-medium', STATUS_CHIP.muted)}
                data-testid="v2-log-device-count"
              >
                涉及设备 {monitor.device_count}
              </span>
              {(['S', 'A', 'B'] as const).map((level) => (
                <span
                  key={level}
                  data-testid={`v2-risk-count-${level}`}
                  className={cn('font-semibold', RISK_TEXT[level])}
                >
                  {RISK_LABEL[level]} {riskCounts[level] ?? 0}
                </span>
              ))}
              <span className={TEXT.subtitle} data-testid="v2-representative-upload-counts">
                代表直传：
                {UPLOAD_STATE_ORDER.map(
                  (state) => `${UPLOAD_STATE_LABEL[state]} ${uploadCounts[state] ?? 0}`,
                ).join(' · ')}
              </span>
            </div>
            <div className="overflow-x-auto rounded-md border border-border">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead className="h-8">平台 / 版本</TableHead>
                    <TableHead className="h-8">问题签名</TableHead>
                    <TableHead className="h-8">风险</TableHead>
                    <TableHead className="h-8">Count</TableHead>
                    <TableHead className="h-8">DeviceCount</TableHead>
                    <TableHead className="h-8">代表直传状态</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {issueGroups.length === 0 ? (
                    <TableEmptyRow colSpan={6}>暂无去重问题</TableEmptyRow>
                  ) : (
                    issueGroups.map((group) => {
                      const risk = String(group.risk_level || 'UNKNOWN').toUpperCase();
                      const representative = group.representative ?? {};
                      const uploadState = (
                        typeof representative.upload_state === 'string'
                          ? representative.upload_state
                          : 'NONE'
                      ).toUpperCase();
                      const zstdVerified = representative.zstd_verified === true;
                      return (
                        <TableRow
                          key={`${group.platform}-${group.build_version}-${group.issue_signature_id}`}
                          data-testid={`v2-issue-group-${group.issue_signature_id}`}
                        >
                          <TableCell className="py-1.5 text-xs">
                            <span className="font-medium">{group.platform || '未知平台'}</span>
                            <span className={cn('ml-1', TEXT.subtitle)}>
                              {group.build_version || '未知版本'}
                              {group.build_version_missing ? '（缺失）' : ''}
                            </span>
                          </TableCell>
                          <TableCell className="py-1.5 text-xs">
                            <div className="font-medium">{group.event_subtype || '未知事件'}</div>
                            <div
                              className={cn('max-w-[220px] truncate text-[11px]', TEXT.subtitle)}
                              title={group.process_name || undefined}
                            >
                              {group.process_name || '—'}
                            </div>
                          </TableCell>
                          <TableCell className="py-1.5 text-xs">
                            <span
                              className={cn(
                                'font-semibold',
                                RISK_TEXT[risk] ?? TEXT.subtitle,
                              )}
                            >
                              {RISK_LABEL[risk] ?? '未分级'}
                            </span>
                          </TableCell>
                          <TableCell className="py-1.5 font-mono text-xs">{group.count}</TableCell>
                          <TableCell className="py-1.5 font-mono text-xs">
                            {group.device_count}
                          </TableCell>
                          <TableCell className="py-1.5 text-xs">
                            <span
                              data-testid={`v2-issue-representative-${group.issue_signature_id}`}
                            >
                              {UPLOAD_STATE_LABEL[uploadState] ?? '未上传'}
                              {zstdVerified ? ' · zstd 校验' : ''}
                            </span>
                          </TableCell>
                        </TableRow>
                      );
                    })
                  )}
              </TableBody>
            </Table>
          </div>
          </>
        )}
      </div>

      {/* V2-S6 U3：4C 自定义循环摘要与产物只读子面板（复用 live，非 V2 / v2_enabled=false 零请求） */}
      <V2Custom4CPanel runId={runId} live={live} />
    </section>
  );
}
