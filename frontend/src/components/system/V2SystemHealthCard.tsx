import { useQuery } from '@tanstack/react-query';
import { Activity, AlertTriangle, CheckCircle2 } from 'lucide-react';
import { ALERT_BOX, PANEL, STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { v2Keys } from '@/utils/api/queryKeys';
import { v2Api } from '@/utils/api/v2Client';

/**
 * V2-S4 U3：V2 控制平面健康卡（#4576 §1 I4/I6、#4574）。
 *
 * 消费 `GET /api/v2/system/health`（`v2Keys.systemHealth()`）：
 * - `mode="admin-detail"`：挂载至 `FileServerPage` 控制平面页签顶部只读插槽，
 *   展示 NATS / ObjectStore / 消费器 / 桥与导出在途、僵死计数；
 * - `mode="compact-strip"`：挂载至 `Dashboard` 顶部，仅展示服务端脱敏后的汇总条，
 *   不展示 URL / endpoint / 原始内部错误，不调用任何 admin-only 端点。
 *
 * 当后端返回 `v2_enabled: false`、首个请求尚未返回或读取失败时静默不渲染，
 * 保证现网 V1 零布局变化、零红框错误、零额外周期轮询。
 */
export interface V2SystemHealthCardProps {
  mode: 'admin-detail' | 'compact-strip';
  className?: string;
}

type SystemHealthOut = Awaited<ReturnType<typeof v2Api.monitoring.systemHealth>>;
type HealthComponentState = NonNullable<SystemHealthOut['components']>[string];

const COMPONENT_LABELS: ReadonlyArray<{ key: string; label: string }> = [
  { key: 'nats', label: 'NATS' },
  { key: 'object_store', label: 'ObjectStore' },
  { key: 'log_funnel_consumer', label: 'V2LogFunnelConsumer' },
  { key: 'device_presence_watcher', label: 'DevicePresenceWatcher' },
  { key: 'event_hub', label: 'EventHub' },
  { key: 'job_progress_bridge', label: 'JobProgressBridge' },
];

function asRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asText(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function componentStatus(state: HealthComponentState | undefined) {
  if (!state) {
    return { label: '未上报', chip: STATUS_CHIP.muted };
  }
  if (!state.enabled) {
    return { label: '未启用', chip: STATUS_CHIP.muted };
  }
  if (state.running) {
    return { label: '运行中', chip: STATUS_CHIP.success };
  }
  return { label: '未运行', chip: STATUS_CHIP.warning };
}

export function V2SystemHealthCard({ mode, className }: V2SystemHealthCardProps) {
  const healthQ = useQuery({
    queryKey: v2Keys.systemHealth(),
    queryFn: () => v2Api.monitoring.systemHealth(),
    retry: false,
    refetchInterval: (query) => (query.state.data?.v2_enabled === true ? 15_000 : false),
  });

  const data = healthQ.data;
  if (!data || data.v2_enabled === false) return null;

  const components = data.components ?? {};
  const componentEntries = COMPONENT_LABELS.map(({ key, label }) => {
    const state = components[key];
    return { key, label, enabled: state?.enabled === true, running: state?.running === true };
  });
  const enabledComponents = componentEntries.filter((entry) => entry.enabled);
  const runningComponents = enabledComponents.filter((entry) => entry.running);
  const exportsCounts = data.delivery_exports;
  const inFlight = exportsCounts?.in_flight;
  const pending = exportsCounts?.pending;
  const running = exportsCounts?.running;
  const stale = exportsCounts?.stale;
  const degraded = runningComponents.length < enabledComponents.length || (stale ?? 0) > 0;

  if (mode === 'compact-strip') {
    return (
      <section
        data-testid="v2-system-health-strip"
        className={cn(
          'flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg px-3 py-1.5 text-xs',
          degraded ? ALERT_BOX.warning : ALERT_BOX.success,
          className,
        )}
      >
        <span className="inline-flex items-center gap-1.5 font-medium">
          {degraded ? (
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
          ) : (
            <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
          )}
          V2 控制平面{degraded ? '降级' : '正常'}
        </span>
        <span>
          消费器 {runningComponents.length}/{enabledComponents.length} 运行中
        </span>
        <span>
          导出在途 {inFlight ?? '—'}
          {stale != null && stale > 0 ? ` · 僵死 ${stale}` : ''}
        </span>
        <span className={TEXT.caption}>仅展示服务端脱敏汇总</span>
      </section>
    );
  }

  const infra = asRecord(data.infrastructure);
  const infraNats = asRecord(infra.nats);
  const infraStore = asRecord(infra.object_store);
  const natsEnabled = typeof infra.nats_enabled === 'boolean'
    ? infra.nats_enabled
    : infraNats.enabled === true;
  const natsReady = typeof infra.nats_ready === 'boolean'
    ? infra.nats_ready
    : infraNats.ready === true;
  const storeEnabled = typeof infra.object_store_enabled === 'boolean'
    ? infra.object_store_enabled
    : infraStore.enabled === true;
  const storeReady = typeof infra.object_store_ready === 'boolean'
    ? infra.object_store_ready
    : infraStore.ready === true;
  // 仅在服务端未脱敏（admin）时展示 URL / endpoint；非 admin 响应由服务端剔除。
  const natsUrl = data.sanitized ? null : asText(infraNats.url);
  const storeEndpoint = data.sanitized
    ? null
    : (asText(infraStore.endpoint) ?? asText(infraStore.public_endpoint));
  const natsConnected = infraNats.connected === true;
  const jetstreamReady = infraNats.jetstream_ready === true;
  const natsStreams = asNumber(infraNats.streams);
  const natsConsumers = asNumber(infraNats.consumers);
  const bucketsRaw = infraStore.buckets;
  const missingBucketsRaw = infraStore.missing_buckets;
  const bucketCount = asNumber(infraStore.bucket_count)
    ?? (Array.isArray(bucketsRaw) ? bucketsRaw.length : null);
  const missingBucketCount = asNumber(infraStore.missing_bucket_count)
    ?? (Array.isArray(missingBucketsRaw) ? missingBucketsRaw.length : null);

  return (
    <section
      data-testid="v2-system-health-card"
      className={cn(PANEL.root, 'space-y-3 p-3', className)}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <Activity className="h-4 w-4 text-primary" />
          <h2 className={cn('text-sm font-semibold', TEXT.heading)}>V2 控制平面健康</h2>
          <span
            data-testid="v2-system-health-overall"
            className={cn(
              'rounded border px-1.5 py-0.5 text-[11px]',
              degraded ? STATUS_CHIP.warning : STATUS_CHIP.success,
            )}
          >
            {degraded ? '降级' : '正常'}
          </span>
        </div>
        {data.sanitized && (
          <span className={cn('text-[11px]', TEXT.caption)}>服务端脱敏视图</span>
        )}
      </div>

      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2" data-testid="v2-system-health-infra">
        <div
          data-testid="v2-system-health-infra-nats"
          className="rounded-md border border-border bg-background px-3 py-2 text-xs"
        >
          <div className="flex flex-wrap items-center gap-2">
            <span className={cn('font-medium', TEXT.heading)}>NATS</span>
            <span
              className={cn(
                'rounded border px-1.5 py-0.5 text-[11px]',
                !natsEnabled
                  ? STATUS_CHIP.muted
                  : natsReady
                    ? STATUS_CHIP.success
                    : STATUS_CHIP.warning,
              )}
            >
              {!natsEnabled ? '未启用' : natsReady ? '就绪' : '未就绪'}
            </span>
            <span className={TEXT.subtitle}>
              连接 {natsConnected ? '正常' : '异常'} · JetStream{' '}
              {jetstreamReady ? '就绪' : '未就绪'}
            </span>
            {natsStreams != null && (
              <span className={TEXT.subtitle}>
                Streams {natsStreams} · Consumers {natsConsumers ?? '—'}
              </span>
            )}
          </div>
          {natsUrl && (
            <div className={cn('mt-1 truncate font-mono text-[11px]', TEXT.caption)} title={natsUrl}>
              {natsUrl}
            </div>
          )}
        </div>

        <div
          data-testid="v2-system-health-infra-object-store"
          className="rounded-md border border-border bg-background px-3 py-2 text-xs"
        >
          <div className="flex flex-wrap items-center gap-2">
            <span className={cn('font-medium', TEXT.heading)}>ObjectStore</span>
            <span
              className={cn(
                'rounded border px-1.5 py-0.5 text-[11px]',
                !storeEnabled
                  ? STATUS_CHIP.muted
                  : storeReady
                    ? STATUS_CHIP.success
                    : STATUS_CHIP.warning,
              )}
            >
              {!storeEnabled ? '未启用' : storeReady ? '就绪' : '未就绪'}
            </span>
            {bucketCount != null && (
              <span className={TEXT.subtitle}>
                Buckets {bucketCount}
                {missingBucketCount != null ? ` · 缺失 ${missingBucketCount}` : ''}
              </span>
            )}
          </div>
          {storeEndpoint && (
            <div
              className={cn('mt-1 truncate font-mono text-[11px]', TEXT.caption)}
              title={storeEndpoint}
            >
              {storeEndpoint}
            </div>
          )}
        </div>
      </div>

      <div
        className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6"
        data-testid="v2-system-health-components"
      >
        {COMPONENT_LABELS.map(({ key, label }) => {
          const state = components[key];
          const status = componentStatus(state);
          return (
            <div
              key={key}
              data-testid={`v2-health-component-${key}`}
              className="rounded-md border border-border bg-background px-2 py-1.5"
            >
              <div className={cn('truncate text-[11px] font-medium', TEXT.heading)} title={label}>
                {label}
              </div>
              <span
                className={cn(
                  'mt-1 inline-flex rounded border px-1.5 py-0.5 text-[11px] font-medium',
                  status.chip,
                )}
              >
                {status.label}
              </span>
            </div>
          );
        })}
      </div>

      <div
        data-testid="v2-system-health-exports"
        className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs"
      >
        <span className={cn('font-medium', TEXT.heading)}>导出队列</span>
        {exportsCounts ? (
          <>
            <span data-testid="v2-system-health-exports-in-flight">
              在途 {inFlight ?? 0}
            </span>
            <span className={TEXT.subtitle}>
              PENDING {pending ?? 0} · RUNNING {running ?? 0}
            </span>
            <span
              data-testid="v2-system-health-exports-stale"
              className={cn((stale ?? 0) > 0 && 'font-semibold text-warning-text')}
            >
              僵死 {stale ?? 0}
            </span>
          </>
        ) : (
          <span className={TEXT.subtitle}>服务端未返回导出队列计数</span>
        )}
      </div>
    </section>
  );
}

export default V2SystemHealthCard;
