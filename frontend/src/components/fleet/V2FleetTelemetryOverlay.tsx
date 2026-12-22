import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Activity } from 'lucide-react';
import { FLEET_DEVICES_SUBSCRIPTION } from '@/config';
import { STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { isV2WsEnabled, useRealtimeV2 } from '@/hooks/useRealtimeV2';
import { v2Keys } from '@/utils/api/queryKeys';
import {
  v2Api,
  type V2FleetLiveTelemetryQuery,
  type V2HostPresenceOut,
} from '@/utils/api/v2Client';

/**
 * V2-S4 U3：机队 KV 实时遥测独立只读叠加层（#4576 §1 I1/I4/I6、#4574）。
 *
 * - `variant="hosts"` 挂载 `HostsPage` 回显主机实时 CPU / 内存 / HDD / 能力；
 * - `variant="devices"` 挂载 `DevicesPage` 回显设备实时电量 / 温度 / `/data` 剩余 /
 *   `boot_completed`；
 * - 严格只传当前可见页的 `host_ids` / `serials`（去重后 ≤ 200），可见页为空时不发请求；
 * - 仅在开启 `VITE_V2_WS_ENABLED` 且后端返回 `v2_enabled === true` 时激活；
 *   `v2_enabled=false`（纯 V1）静默不渲染、零周期轮询，`kv_available=false` 或读取失败
 *   保持无红框中性降级，V1 行（无 V2 KV 键）不报错。
 */
export interface V2FleetTelemetryOverlayProps {
  variant: 'hosts' | 'devices';
  /** 当前可见页主机 ID（hosts 变体），仅取前 200 个非空唯一值。 */
  hostIds?: ReadonlyArray<string>;
  /** 当前可见页设备串号（devices 变体），仅取前 200 个非空唯一值。 */
  serials?: ReadonlyArray<string>;
  className?: string;
}

const MAX_FILTER_SELECTORS = 200;

const DEGRADED_CODE_LABEL: Record<string, string> = {
  V2_DISABLED: 'V2 未启用',
  V2_TELEMETRY_KV_DISABLED: '遥测 KV 未启用',
  V2_NATS_DISABLED: 'NATS 未启用',
  V2_NATS_NOT_READY: 'NATS 未就绪',
  V2_KV_UNAVAILABLE: 'KV 暂不可用',
};

function normalizeSelectors(raw: ReadonlyArray<string> | undefined): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of raw ?? []) {
    const cleaned = String(item ?? '').trim();
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    out.push(cleaned);
    if (out.length >= MAX_FILTER_SELECTORS) break;
  }
  return out;
}

function formatCapabilities(capabilities: V2HostPresenceOut['capabilities']): string {
  if (!capabilities) return '—';
  const names = capabilities.capabilities ?? [];
  if (capabilities.stale) return `已过期（${names.length} 项）`;
  if (names.length === 0) return '无';
  const head = names.slice(0, 4).join('/');
  return names.length > 4 ? `${head}+${names.length - 4}` : head;
}

export function V2FleetTelemetryOverlay({
  variant,
  hostIds,
  serials,
  className,
}: V2FleetTelemetryOverlayProps) {
  const wsEnabled = isV2WsEnabled();
  const selectors = useMemo(
    () => normalizeSelectors(variant === 'hosts' ? hostIds : serials),
    [variant, hostIds, serials],
  );
  // 后端 `_split_filters` 同时支持重复 query 参数与逗号分隔；这里保持单元素逗号拼接，
  // 并在调用点传 `paramsSerializer: { indexes: null }`，使 axios 生成
  // `?host_ids=h1,h2`（而非 FastAPI 不识别的 `?host_ids%5B%5D=...`），同时保持总数 ≤ 200。
  const selectorCsv = selectors.join(',');
  const queryParams = useMemo<V2FleetLiveTelemetryQuery>(
    () =>
      variant === 'hosts'
        ? { host_ids: [selectorCsv] }
        : { serials: [selectorCsv] },
    [variant, selectorCsv],
  );
  const queryEnabled = wsEnabled && selectorCsv.length > 0;

  const telemetryQ = useQuery({
    queryKey: v2Keys.fleetLiveTelemetry({ variant, selectors: selectorCsv }),
    queryFn: () =>
      v2Api.monitoring.fleetLiveTelemetry(queryParams, {
        paramsSerializer: { indexes: null },
      }),
    enabled: queryEnabled,
    retry: false,
    refetchInterval: (query) => (query.state.data?.v2_enabled === true ? 15_000 : false),
  });

  const v2Enabled = telemetryQ.data?.v2_enabled === true;
  useRealtimeV2(FLEET_DEVICES_SUBSCRIPTION, {
    enabled: wsEnabled && v2Enabled,
  });

  const data = telemetryQ.data;
  if (!wsEnabled || !data || data.v2_enabled === false) return null;

  if (!data.kv_available) {
    const degradedLabel = data.degraded_code
      ? (DEGRADED_CODE_LABEL[data.degraded_code] ?? '遥测暂不可用')
      : '遥测暂不可用';
    return (
      <div
        data-testid="v2-fleet-telemetry-degraded"
        className={cn(
          'shrink-0 rounded-md border border-border bg-muted/40 px-3 py-1.5 text-xs',
          TEXT.subtitle,
          className,
        )}
      >
        V2 实时遥测暂不可用（{degradedLabel}），{variant === 'hosts' ? '主机' : '设备'}
        列表保持既有视图。
      </div>
    );
  }

  const hosts = variant === 'hosts' ? (data.hosts ?? []) : [];
  const devices = variant === 'devices' ? (data.devices ?? []) : [];
  const matchedCount = variant === 'hosts' ? hosts.length : devices.length;
  if (matchedCount === 0) return null;

  return (
    <div
      data-testid={`v2-fleet-telemetry-overlay-${variant}`}
      className={cn(
        'shrink-0 rounded-md border border-border bg-muted/30 px-3 py-2 text-xs',
        className,
      )}
    >
      <div className="mb-1 flex flex-wrap items-center gap-2">
        <span className={cn('inline-flex items-center gap-1 font-medium', TEXT.heading)}>
          <Activity className="h-3.5 w-3.5 text-primary" />
          V2 实时遥测
        </span>
        <span className={cn('rounded border px-1.5 py-0.5 text-[11px]', STATUS_CHIP.primary)}>
          本页命中 {matchedCount}/{selectors.length}
        </span>
        {data.degraded && data.degraded_code && (
          <span className={cn('text-[11px]', TEXT.caption)}>
            降级：{DEGRADED_CODE_LABEL[data.degraded_code] ?? '遥测暂不可用'}
          </span>
        )}
      </div>

      {variant === 'hosts' ? (
        <div className="flex flex-wrap gap-1.5">
          {hosts.map((host) => (
            <div
              key={host.host_id}
              data-testid={`v2-fleet-host-${host.host_id}`}
              className="rounded border border-border bg-card px-2 py-1"
            >
              <span className="font-mono text-[11px] font-medium text-foreground">
                {host.host_id}
              </span>
              {host.present ? (
                <span className="ml-2 text-[11px] text-muted-foreground">
                  CPU {host.cpu_percent.toFixed(1)}% · 内存{' '}
                  {host.memory_percent.toFixed(1)}% · HDD 余 {host.hdd_free_gb} GB · 能力{' '}
                  {formatCapabilities(host.capabilities)}
                </span>
              ) : (
                <span className="ml-2 text-[11px] text-muted-foreground">无实时快照</span>
              )}
            </div>
          ))}
        </div>
      ) : (
        <div className="flex flex-wrap gap-1.5">
          {devices.map((device) => (
            <div
              key={device.serial}
              data-testid={`v2-fleet-device-${device.serial}`}
              className="rounded border border-border bg-card px-2 py-1"
            >
              <span className="font-mono text-[11px] font-medium text-foreground">
                {device.serial}
              </span>
              <span className="ml-2 text-[11px] text-muted-foreground">
                电量 {device.battery_level}% · 温度 {device.temperature_c}°C · /data 剩余{' '}
                {device.data_free_mb} MB · {device.boot_completed ? '已启动完成' : '未启动完成'}
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
