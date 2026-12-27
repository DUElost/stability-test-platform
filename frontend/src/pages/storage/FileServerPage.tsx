import { useMemo, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Database,
  HardDrive,
  MemoryStick,
  Network,
  RefreshCw,
  Server,
} from 'lucide-react';
import {
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { PageContainer, PageHeader } from '@/components/layout';
import { V2SystemHealthCard } from '@/components/system/V2SystemHealthCard';
import { FilterSearchInput } from '@/components/ui/filter-bar';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { InlineEmpty } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import { Progress } from '@/components/ui/progress';
import { Skeleton } from '@/components/ui/skeleton';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
  TableEmptyRow,
} from '@/components/ui/table';
import { CHART_COLORS, STATUS_TEXT_COLORS } from '@/design-system/colors';
import { tabLinkClass, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { api } from '@/utils/api';
import { formatUnixSeconds } from '@/utils/format';
import type {
  FileServerClientMount,
  FileServerHostProcessPanel,
  FileServerMetricPoint,
  FileServerNodeHistory,
  FileServerNodeIdentity,
  FileServerNodeMonitoring,
  FileServerNodeSystem,
  FileServerNfs,
  FileServerOverview,
  FileServerStorage,
} from '@/utils/api/types';

const HISTORY_RANGES = [
  { hours: 6, label: '6H' },
  { hours: 24, label: '24H' },
  { hours: 168, label: '7D' },
] as const;

type PanelKey = 'control-plane' | 'storage-server';

function formatBytes(value: number | null | undefined, rate = false): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let scaled = Math.max(0, value);
  let unit = 0;
  while (scaled >= 1024 && unit < units.length - 1) {
    scaled /= 1024;
    unit += 1;
  }
  const digits = scaled >= 100 || unit === 0 ? 0 : scaled >= 10 ? 1 : 2;
  return `${scaled.toFixed(digits)} ${units[unit]}${rate ? '/s' : ''}`;
}

function formatRate(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return `${value < 10 ? value.toFixed(2) : value.toFixed(1)}/s`;
}

function formatUptime(value: number | null): string {
  if (value == null) return '—';
  const days = Math.floor(value / 86400);
  const hours = Math.floor((value % 86400) / 3600);
  return days > 0 ? `${days} 天 ${hours} 小时` : `${hours} 小时`;
}

function formatTime(value: string | null): string {
  if (!value) return '—';
  return new Intl.DateTimeFormat('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).format(new Date(value));
}

function statusBadge(status: FileServerOverview['status']) {
  if (status === 'healthy') return <Badge variant="success">正常</Badge>;
  if (status === 'warning') return <Badge variant="warning">需关注</Badge>;
  return <Badge variant="destructive">异常</Badge>;
}

function metricTone(value: number | null, warning: number, critical: number): string {
  if (value == null) return STATUS_TEXT_COLORS.muted;
  if (value >= critical) return STATUS_TEXT_COLORS.error;
  if (value >= warning) return STATUS_TEXT_COLORS.warning;
  return STATUS_TEXT_COLORS.success;
}

/** 与 Agent / 控制面 API 一致：usage_percent 为 2 位小数，避免 toFixed(1) 向上取整误读。 */
function formatUsagePercent(value: number): string {
  return `${value.toFixed(2)}%`;
}

function isHistoryEmpty(history: FileServerNodeHistory): boolean {
  return (
    history.capacity_usage_pct.length === 0
    && history.cpu_usage_pct.length === 0
    && history.memory_usage_pct.length === 0
    && (history.nfs_requests_per_second?.length ?? 0) === 0
  );
}

function historyTrendEmptyMessage(data: FileServerOverview): string {
  if (data.storage_server.monitoring.unmonitored_reason === 'external_share_no_collector') {
    return '外部共享存储未接入宿主机采集器，主机/NFS 历史趋势暂不可用';
  }
  if (data.alerts.some((alert) => alert.code === 'STORAGE_METRICS_UNAVAILABLE')) {
    return '分源且未配置存储机 Prometheus job，历史趋势暂不可用';
  }
  if (!data.control_plane.monitoring.prometheus_available) {
    return 'Prometheus 不可用，无法加载趋势数据';
  }
  if (data.storage_server.monitoring.error) {
    return '存储机指标不可用，趋势数据可能不完整';
  }
  return '所选时间范围内暂无趋势数据';
}

function MetricCard({
  icon: Icon,
  label,
  value,
  detail,
}: {
  icon: typeof HardDrive;
  label: string;
  value: string;
  detail: string;
}) {
  return (
    <Card className="min-w-0 rounded-xl p-4 shadow-none">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className={cn('text-xs', TEXT.caption)}>{label}</div>
          <div className={cn('mt-2 truncate text-xl font-semibold', TEXT.heading)}>{value}</div>
          <div className={cn('mt-1 truncate text-xs', TEXT.subtitle)}>{detail}</div>
        </div>
        <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-md bg-muted">
          <Icon className={cn('h-4 w-4', TEXT.subtitle)} />
        </div>
      </div>
    </Card>
  );
}

type ChartPoint = {
  timestamp: number;
  capacity?: number;
  cpu?: number;
  memory?: number;
};

function mergeHistory(data: FileServerNodeHistory): ChartPoint[] {
  const points = new Map<number, ChartPoint>();
  const add = (series: FileServerMetricPoint[], key: keyof Omit<ChartPoint, 'timestamp'>) => {
    series.forEach((point) => {
      const current = points.get(point.timestamp) ?? { timestamp: point.timestamp };
      current[key] = point.value;
      points.set(point.timestamp, current);
    });
  };
  add(data.capacity_usage_pct, 'capacity');
  add(data.cpu_usage_pct, 'cpu');
  add(data.memory_usage_pct, 'memory');
  return [...points.values()].sort((a, b) => a.timestamp - b.timestamp);
}

function CapacityChart({
  data,
  emptyMessage,
}: {
  data: FileServerNodeHistory;
  emptyMessage?: string;
}) {
  const points = useMemo(() => mergeHistory(data), [data]);
  if (isHistoryEmpty(data)) {
    return (
      <div className="h-60 w-full" data-testid="file-server-history-chart">
        <InlineEmpty chart className="h-60">
          {emptyMessage ?? '所选时间范围内暂无趋势数据'}
        </InlineEmpty>
      </div>
    );
  }
  return (
    <div className="h-60 w-full" data-testid="file-server-history-chart">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={points} margin={{ top: 8, right: 12, bottom: 0, left: -18 }}>
          <XAxis
            dataKey="timestamp"
            tickFormatter={(value) => formatTime(new Date(value * 1000).toISOString()).slice(0, 5)}
            minTickGap={32}
            tick={{ fontSize: 11 }}
          />
          <YAxis domain={[0, 100]} tickFormatter={(value) => `${value}%`} tick={{ fontSize: 11 }} />
          <Tooltip
            labelFormatter={(value) => formatUnixSeconds(Number(value))}
            formatter={(value, name) => [
              formatUsagePercent(Number(value)),
              name === 'capacity' ? '存储' : name === 'cpu' ? 'CPU' : '内存',
            ]}
          />
          <Line type="monotone" dataKey="capacity" stroke={CHART_COLORS.warning} dot={false} strokeWidth={2} connectNulls />
          <Line type="monotone" dataKey="cpu" stroke={CHART_COLORS.primary} dot={false} strokeWidth={1.5} connectNulls />
          <Line type="monotone" dataKey="memory" stroke={CHART_COLORS.success} dot={false} strokeWidth={1.5} connectNulls />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function LoadingState() {
  return (
    <div className="space-y-6">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        {[0, 1, 2, 3].map((item) => <Skeleton key={item} className="h-28" />)}
      </div>
      <Skeleton className="h-72" />
      <Skeleton className="h-80" />
    </div>
  );
}

const alertText: Record<string, string> = {
  STORAGE_NOT_MOUNTED: '共享日志根未挂载',
  STORAGE_NOT_WRITABLE: '共享日志根不可写',
  NFS_EXPORT_MISSING: '控制面根 NFS export 缺失',
  METRICS_UNAVAILABLE: '控制面监控指标暂不可用',
  STORAGE_METRICS_UNAVAILABLE: '存储机监控指标暂不可用',
  CAPACITY_CRITICAL: '共享日志根容量告警（严重）',
  CAPACITY_WARNING: '共享日志根容量告警（警告）',
  AGENT_MOUNT_INCOMPLETE: '部分 Agent 尚未确认共享挂载',
  DEVICE_LOG_DISK_CRITICAL: '设备日志盘超过 95%',
  DEVICE_LOG_DISK_WARNING: '设备日志盘超过 90%',
};

function MonitoringBadge({ monitoring }: { monitoring: FileServerNodeMonitoring }) {
  if (monitoring.prometheus_available) {
    return <Badge variant="success">Prometheus 在线</Badge>;
  }
  if (monitoring.unmonitored_reason === 'external_share_no_collector') {
    return <Badge variant="outline">未配置采集器（外部共享存储）</Badge>;
  }
  return <Badge variant="destructive">Prometheus 不可用</Badge>;
}

function NodeHeader({
  title,
  node,
  monitoring,
  trailing,
}: {
  title: string;
  node: FileServerNodeIdentity;
  monitoring: FileServerNodeMonitoring;
  trailing?: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3">
      <div>
        <h2 className={cn('text-sm font-semibold', TEXT.heading)}>{title}</h2>
        <p className={cn('mt-0.5 text-xs', TEXT.caption)}>
          {node.hostname} · {node.address}
        </p>
      </div>
      <div className="flex items-center gap-2">
        {trailing}
        <MonitoringBadge monitoring={monitoring} />
      </div>
    </div>
  );
}

function SystemLoadSection({
  system,
  node,
  idPrefix,
}: {
  system: FileServerNodeSystem;
  node: FileServerNodeIdentity;
  idPrefix: string;
}) {
  const cpu = system.cpu_usage_pct;
  const memory = system.memory_usage_pct;
  const titleId = `${idPrefix}-load-title`;
  return (
    <section className="py-4" aria-labelledby={titleId}>
      <div className="mb-4 flex items-center gap-2">
        <Cpu className={cn('h-4 w-4', TEXT.subtitle)} />
        <h2 id={titleId} className={cn('text-sm font-semibold', TEXT.heading)}>主机负载</h2>
      </div>
      <div className="space-y-4">
        <div>
          <div className="mb-1.5 flex justify-between text-xs">
            <span className={TEXT.subtitle}>CPU</span>
            <span className={metricTone(cpu, 75, 90)}>{cpu != null ? cpu.toFixed(1) : '—'}%</span>
          </div>
          <Progress value={cpu ?? 0} />
        </div>
        <div>
          <div className="mb-1.5 flex justify-between text-xs">
            <span className={TEXT.subtitle}>内存</span>
            <span className={metricTone(memory, 80, 90)}>{memory != null ? memory.toFixed(1) : '—'}%</span>
          </div>
          <Progress value={memory ?? 0} />
        </div>
        <div className="grid grid-cols-2 gap-x-6 gap-y-3 text-xs sm:grid-cols-4">
          <div><div className={TEXT.caption}>Load 1m</div><div className="mt-1 font-mono">{system.load1 != null ? system.load1.toFixed(2) : '—'}</div></div>
          <div><div className={TEXT.caption}>CPU 核心</div><div className="mt-1 font-mono">{node.cpu_count ?? '—'}</div></div>
          <div><div className={TEXT.caption}>总内存</div><div className="mt-1 font-mono">{formatBytes(system.memory_total_bytes)}</div></div>
          <div><div className={TEXT.caption}>运行时间</div><div className="mt-1 font-mono">{formatUptime(node.uptime_seconds)}</div></div>
        </div>
        <div className="grid grid-cols-2 gap-x-6 gap-y-3 border-t pt-3 text-xs sm:grid-cols-4">
          <div><div className={TEXT.caption}>磁盘读取</div><div className="mt-1 font-mono">{formatBytes(system.disk_read_bytes_per_second, true)}</div></div>
          <div><div className={TEXT.caption}>磁盘写入</div><div className="mt-1 font-mono">{formatBytes(system.disk_write_bytes_per_second, true)}</div></div>
          <div><div className={TEXT.caption}>网络接收</div><div className="mt-1 font-mono">{formatBytes(system.network_receive_bytes_per_second, true)}</div></div>
          <div><div className={TEXT.caption}>网络发送</div><div className="mt-1 font-mono">{formatBytes(system.network_transmit_bytes_per_second, true)}</div></div>
        </div>
      </div>
    </section>
  );
}

function LocalStorageSection({
  disk,
  idPrefix,
}: {
  disk: FileServerStorage;
  idPrefix: string;
}) {
  const titleId = `${idPrefix}-local-storage-title`;
  return (
    <section className="border-t py-4" aria-labelledby={titleId}>
      <div className="mb-4 flex items-center gap-2">
        <Database className={cn('h-4 w-4', TEXT.subtitle)} />
        <h2 id={titleId} className={cn('text-sm font-semibold', TEXT.heading)}>本地存储（控制面根）</h2>
      </div>
      <div className="space-y-4">
        <div>
          <div className="mb-1.5 flex justify-between text-xs">
            <span className={TEXT.subtitle}>容量使用率</span>
            <span className={metricTone(disk.used_pct, 80, 90)}>{disk.used_pct.toFixed(1)}%</span>
          </div>
          <Progress value={disk.used_pct} />
        </div>
        <div className="grid grid-cols-2 gap-x-6 gap-y-3 text-xs sm:grid-cols-4">
          <div><div className={TEXT.caption}>路径</div><div className="mt-1 truncate font-mono">{disk.path}</div></div>
          <div><div className={TEXT.caption}>可用容量</div><div className="mt-1 font-mono">{formatBytes(disk.available_bytes)}</div></div>
          <div><div className={TEXT.caption}>总容量</div><div className="mt-1 font-mono">{formatBytes(disk.total_bytes)}</div></div>
          <div><div className={TEXT.caption}>inode 使用率</div><div className="mt-1 font-mono">{disk.inode_used_pct.toFixed(1)}%</div></div>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3 text-xs">
          <span className={cn('truncate font-mono', TEXT.caption)}>
            {[disk.source, disk.filesystem].filter(Boolean).join(' · ') || '—'}
          </span>
          <div className="flex items-center gap-2">
            {disk.mounted ? <Badge variant="success">已挂载</Badge> : <Badge variant="destructive">未挂载</Badge>}
            {disk.backend_write_access ? <Badge variant="success">可写</Badge> : <Badge variant="destructive">不可写</Badge>}
          </div>
        </div>
      </div>
    </section>
  );
}

function ClientMountSection({
  mount,
  idPrefix,
}: {
  mount: FileServerClientMount;
  idPrefix: string;
}) {
  const titleId = `${idPrefix}-client-mount-title`;
  return (
    <section className="border-t py-4" aria-labelledby={titleId}>
      <div className="mb-4 flex items-center gap-2">
        <HardDrive className={cn('h-4 w-4', TEXT.subtitle)} />
        <h2 id={titleId} className={cn('text-sm font-semibold', TEXT.heading)}>客户端挂载</h2>
      </div>
      <dl className="divide-y text-sm">
        <div className="flex items-center justify-between gap-4 py-2"><dt className={cn('shrink-0', TEXT.subtitle)}>挂载路径</dt><dd className="truncate font-mono text-xs">{mount.path}</dd></div>
        <div className="flex items-center justify-between gap-4 py-2"><dt className={cn('shrink-0', TEXT.subtitle)}>源</dt><dd className="truncate font-mono text-xs">{[mount.source, mount.filesystem].filter(Boolean).join(' · ') || '—'}</dd></div>
        <div className="flex items-center justify-between py-2"><dt className={TEXT.subtitle}>挂载状态</dt><dd>{mount.mounted ? <Badge variant="success">已挂载</Badge> : <Badge variant="destructive">未挂载</Badge>}</dd></div>
        <div className="flex items-center justify-between py-2"><dt className={TEXT.subtitle}>写权限</dt><dd>{mount.backend_write_access ? <Badge variant="success">可写</Badge> : <Badge variant="destructive">不可写</Badge>}</dd></div>
      </dl>
    </section>
  );
}

function ProcessMemorySection({
  processes,
  totalSeries,
}: {
  // #2016：静态 dist-prod 可以比运行中的后端新（控制面不自动重载，须重启进程），
  // 旧响应的 `control_plane.processes` 与 `history.hostproc_total_anon_bytes` 根本不存在。
  // 一个展示用面板取不到值只能降级为空态，不得让整页在 render 期抛错。
  processes?: FileServerHostProcessPanel | null;
  totalSeries?: FileServerMetricPoint[] | null;
}) {
  const titleId = 'control-plane-process-memory-title';
  const items = processes?.items ?? [];
  const series = totalSeries ?? [];
  const totalBytes = items.reduce((acc, item) => acc + item.anon_bytes, 0);
  const unavailableMessage = processes?.error
    ? `进程内存指标查询失败（${processes.error}）`
    : '未检测到进程内存采集器（stp-mem-top.timer 未部署或未运行）';
  return (
    <section className="border-t py-4" aria-labelledby={titleId}>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <MemoryStick className={cn('h-4 w-4', TEXT.subtitle)} />
          <h2 id={titleId} className={cn('text-sm font-semibold', TEXT.heading)}>进程内存 Top {items.length || 10}</h2>
        </div>
        {items.length > 0 && (
          <span className={cn('text-xs', TEXT.caption)}>
            匿名内存合计 {formatBytes(totalBytes)}（按 comm+cgroup 单元聚合）
          </span>
        )}
      </div>
      {processes?.available ? (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>进程</TableHead>
              <TableHead>单元（systemd cgroup）</TableHead>
              <TableHead className="w-40">匿名内存</TableHead>
              <TableHead className="w-36 text-right">占比</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {items.map((item) => {
              const share = totalBytes > 0 ? (item.anon_bytes / totalBytes) * 100 : 0;
              return (
                <TableRow key={`${item.comm}-${item.unit}`}>
                  <TableCell className="font-mono text-xs">{item.comm}</TableCell>
                  <TableCell className="max-w-0 truncate font-mono text-xs" title={item.unit}>
                    {item.unit}
                  </TableCell>
                  <TableCell className={cn('font-mono text-xs', metricTone(share, 30, 50))}>
                    {formatBytes(item.anon_bytes)}
                  </TableCell>
                  <TableCell className="text-right font-mono text-xs">{share.toFixed(1)}%</TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      ) : (
        <InlineEmpty>{unavailableMessage}</InlineEmpty>
      )}
      {series.length > 1 && (
        <div className="mt-3 h-40 w-full" data-testid="hostproc-total-chart">
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={series} margin={{ top: 8, right: 12, bottom: 0, left: 0 }}>
              <XAxis
                dataKey="timestamp"
                tickFormatter={(value) => formatTime(new Date(value * 1000).toISOString()).slice(0, 5)}
                minTickGap={32}
                tick={{ fontSize: 11 }}
              />
              <YAxis tickFormatter={(value) => formatBytes(Number(value))} tick={{ fontSize: 11 }} width={72} />
              <Tooltip
                labelFormatter={(value) => formatUnixSeconds(Number(value))}
                formatter={(value) => [formatBytes(Number(value)), '进程匿名内存']}
              />
              <Line type="monotone" dataKey="value" stroke={CHART_COLORS.primary} dot={false} strokeWidth={1.5} />
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
    </section>
  );
}

function StorageMetricCards({
  disk,
  nfs,
  agents,
}: {
  disk: FileServerStorage;
  nfs: FileServerNfs;
  agents: FileServerOverview['agents'];
}) {
  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <MetricCard
        icon={HardDrive}
        label="可用容量"
        value={formatBytes(disk.available_bytes)}
        detail={`总计 ${formatBytes(disk.total_bytes)}`}
      />
      <MetricCard
        icon={Database}
        label="存储使用率"
        value={`${disk.used_pct.toFixed(1)}%`}
        detail={`inode ${disk.inode_used_pct.toFixed(1)}%`}
      />
      <MetricCard
        icon={Activity}
        label="NFS 请求"
        value={formatRate(nfs.requests_per_second)}
        detail={`累计连接 ${nfs.connections_total ?? '—'}`}
      />
      <MetricCard
        icon={Server}
        label="Agent 挂载"
        value={`${agents.mounted}/${agents.total}`}
        detail={`异常 ${agents.failed} · 未上报 ${agents.unreported}`}
      />
    </div>
  );
}

function NfsSection({
  nfs,
  idPrefix,
}: {
  nfs: FileServerNfs;
  idPrefix: string;
}) {
  if (nfs.applicable === false) return null;
  const titleId = `${idPrefix}-nfs-service-title`;
  const isControlPlaneRoot = nfs.scope === 'control_plane_root';
  const title = isControlPlaneRoot ? '控制面根 NFS 导出' : 'NFS 服务';
  const statusBadge = nfs.service_ready == null ? (
    <Badge variant="outline">不适用</Badge>
  ) : nfs.service_ready ? (
    <Badge variant="success">运行中</Badge>
  ) : (
    <Badge variant="destructive">异常</Badge>
  );
  return (
    <section className="border-t py-4" aria-labelledby={titleId}>
      <div className="mb-4 flex items-center gap-2">
        <Network className={cn('h-4 w-4', TEXT.subtitle)} />
        <h2 id={titleId} className={cn('text-sm font-semibold', TEXT.heading)}>{title}</h2>
      </div>
      <dl className="divide-y text-sm">
        <div className="flex items-center justify-between py-2"><dt className={TEXT.subtitle}>服务状态</dt><dd>{statusBadge}</dd></div>
        {nfs.export_path ? (
          <div className="flex items-center justify-between gap-4 py-2">
            <dt className={cn('shrink-0', TEXT.subtitle)}>导出路径</dt>
            <dd className="truncate text-right font-mono text-xs">{nfs.export_path}</dd>
          </div>
        ) : null}
        <div className="flex items-center justify-between gap-4 py-2"><dt className={cn('shrink-0', TEXT.subtitle)}>Export</dt><dd className="truncate text-right font-mono text-xs">{nfs.export_targets.join(', ') || '—'}</dd></div>
        <div className="flex items-center justify-between py-2"><dt className={TEXT.subtitle}>服务线程</dt><dd className="font-mono">{nfs.server_threads ?? '—'}</dd></div>
        <div className="flex items-center justify-between py-2"><dt className={TEXT.subtitle}>RPC 错误</dt><dd className={cn('font-mono', (nfs.rpc_errors_per_second ?? 0) > 0 && 'text-destructive')}>{formatRate(nfs.rpc_errors_per_second)}</dd></div>
        <div className="flex items-center justify-between py-2"><dt className={TEXT.subtitle}>Stale handle</dt><dd className={cn('font-mono', (nfs.stale_file_handles_total ?? 0) > 0 && 'text-destructive')}>{nfs.stale_file_handles_total ?? '—'}</dd></div>
      </dl>
    </section>
  );
}

function ExternalShareUnmonitoredNotice() {
  return (
    <section className="border-t py-4" aria-label="外部共享存储采集器状态">
      <InlineEmpty>
        未配置采集器（外部共享存储）。右栏展示中心存储地址与日志根容量/挂载；宿主机 CPU/内存/nfsd
        需配置 STP_STORAGE_NODE_JOB 后接入 Prometheus。
      </InlineEmpty>
    </section>
  );
}

function AgentStatusSection({
  agents,
  disks,
}: {
  agents: FileServerOverview['agents'];
  disks: FileServerOverview['device_log_disks'];
}) {
  const [hostSearch, setHostSearch] = useState('');
  const diskByHost = useMemo(
    () => new Map(disks.items.map((item) => [item.host_id, item])),
    [disks.items],
  );
  const filteredAgents = useMemo(() => {
    const q = hostSearch.trim().toLowerCase();
    if (!q) return agents.items;
    return agents.items.filter((host) => {
      const disk = diskByHost.get(host.host_id);
      return (
        host.host_id.toLowerCase().includes(q) ||
        (host.ip ?? '').toLowerCase().includes(q) ||
        (disk?.path ?? '').toLowerCase().includes(q)
      );
    });
  }, [agents.items, diskByHost, hostSearch]);
  const warningCount = disks.warning + disks.critical;
  return (
    <section className="rounded-xl border" aria-labelledby="agent-status-title">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b px-4 py-3">
        <div>
          <h2 id="agent-status-title" className={cn('text-sm font-semibold', TEXT.heading)}>Agent 状态（挂载与设备日志盘）</h2>
          <p className={cn('mt-0.5 text-xs', TEXT.caption)}>
            中心存储挂载 {agents.mounted}/{agents.total}
            {' · 设备日志盘上报 '}{disks.reported}/{disks.total}
            {` · 告警 ${warningCount}`}
          </p>
        </div>
        {agents.items.length > 0 && (
          <FilterSearchInput
            value={hostSearch}
            onChange={setHostSearch}
            placeholder="过滤主机 IP / ID / 路径..."
            ariaLabel="过滤 Agent 主机"
            className="w-56"
          />
        )}
      </div>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>主机</TableHead>
            <TableHead>Agent</TableHead>
            <TableHead>中心存储挂载</TableHead>
            <TableHead>设备日志盘</TableHead>
            <TableHead>已用 / 总容量</TableHead>
            <TableHead className="w-36">使用率</TableHead>
            <TableHead className="text-right">最近心跳</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {filteredAgents.length === 0 ? (
            <TableEmptyRow colSpan={7}>
              {agents.items.length === 0 ? '暂无在线 host' : '无匹配的主机'}
            </TableEmptyRow>
          ) : filteredAgents.map((host) => {
            const disk = diskByHost.get(host.host_id);
            const hostLabel = host.ip ?? host.host_id;
            return (
              <TableRow key={host.host_id}>
                <TableCell className="font-mono text-xs">
                  <Link
                    to={`/hosts?q=${encodeURIComponent(hostLabel)}`}
                    className="text-primary hover:underline"
                  >
                    {hostLabel}
                  </Link>
                </TableCell>
                <TableCell><Badge variant={host.status === 'ONLINE' ? 'success' : 'secondary'}>{host.status}</Badge></TableCell>
                <TableCell>
                  {host.mounted === true ? (
                    <Badge variant="success">已挂载</Badge>
                  ) : host.mounted === false ? (
                    <Badge variant="destructive">异常</Badge>
                  ) : (
                    <Badge variant="outline">未上报</Badge>
                  )}
                </TableCell>
                <TableCell className="font-mono text-xs">{disk?.path || '—'}</TableCell>
                <TableCell className="font-mono text-xs">
                  {disk ? `${formatBytes(disk.used_bytes)} / ${formatBytes(disk.total_bytes)}` : '—'}
                </TableCell>
                <TableCell>
                  {disk ? (
                    <div className="flex items-center gap-2">
                      <Progress
                        value={disk.usage_percent}
                        indicatorClassName={
                          disk.usage_percent >= 95 ? 'bg-destructive' : disk.usage_percent >= 90 ? 'bg-warning' : 'bg-success'
                        }
                      />
                      <span className={cn('font-mono text-xs', metricTone(disk.usage_percent, 90, 95))}>
                        {formatUsagePercent(disk.usage_percent)}
                      </span>
                    </div>
                  ) : (
                    <span className={cn('text-xs', TEXT.subtitle)}>未上报</span>
                  )}
                </TableCell>
                <TableCell className="text-right font-mono text-xs">{formatTime(host.last_heartbeat)}</TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </section>
  );
}

export default function FileServerPage() {
  const [hours, setHours] = useState(6);
  const [activePanel, setActivePanel] = useState<PanelKey>('control-plane');
  const [trendPanel, setTrendPanel] = useState<PanelKey>('control-plane');
  const query = useQuery({
    queryKey: ['file-server-overview', hours],
    queryFn: () => api.stats.fileServer(hours),
    refetchInterval: hours <= 6 ? 15000 : 60000,
    placeholderData: keepPreviousData,
  });

  const data = query.data;
  const refreshAction = (
    <Button
      type="button"
      variant="outline"
      size="icon"
      onClick={() => query.refetch()}
      disabled={query.isFetching}
      aria-label="刷新文件服务器状态"
      title="刷新"
    >
      <RefreshCw className={cn('h-4 w-4', query.isFetching && 'animate-spin')} />
    </Button>
  );

  if (query.isError && !data) {
    return (
      <PageContainer width="bleed" className="space-y-6 p-4 lg:p-6">
        <PageHeader title="文件服务器" subtitle="控制面与中心存储" action={refreshAction} />
        <ErrorState title="文件服务器状态加载失败" onRetry={() => query.refetch()} />
      </PageContainer>
    );
  }

  return (
    <PageContainer width="bleed" className="space-y-6 p-4 lg:p-6">
      <PageHeader
        title="文件服务器"
        subtitle={
          data
            ? `${data.control_plane.node.address}（控制面） · ${data.storage_server.node.address}（存储机）`
            : '控制面与中心存储'
        }
        action={refreshAction}
      />

      {/* D4：keepPreviousData 保住了旧数据，但刷新失败时页面与此前一模一样——
          用户无法区分「数据没变」和「根本没刷到」。这里显式说明展示的是陈旧数据。 */}
      {query.isError && data && (
        <div
          role="status"
          className="flex flex-wrap items-center gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          <AlertTriangle className="h-4 w-4 shrink-0" />
          <span>
            刷新失败，以下为上一次成功获取的数据
            {data.generated_at ? `（生成于 ${formatTime(data.generated_at)}）` : ''}
          </span>
          <Button type="button" variant="outline" size="sm" onClick={() => query.refetch()}>
            重试
          </Button>
        </div>
      )}

      {query.isLoading || !data ? <LoadingState /> : (
        <>
          <div className="flex flex-wrap items-center justify-between gap-3 border-y py-3">
            <div className="flex items-center gap-2">
              {data.status === 'healthy' ? (
                <CheckCircle2 className="h-5 w-5 text-success" />
              ) : (
                <AlertTriangle className={cn('h-5 w-5', data.status === 'critical' ? 'text-destructive' : 'text-warning')} />
              )}
              <span className={cn('text-sm font-medium', TEXT.heading)}>共享存储健康</span>
              {statusBadge(data.status)}
            </div>
            <div className={cn('text-xs', TEXT.caption)}>
              更新于 {formatTime(data.generated_at)}
            </div>
          </div>

          {data.alerts.length > 0 && (
            <div className="space-y-2" aria-label="存储告警">
              {data.alerts.map((alert) => (
                <div
                  key={alert.code}
                  className={cn(
                    'flex items-center gap-2 rounded-md border px-3 py-2 text-sm',
                    alert.severity === 'critical'
                      ? 'border-destructive/30 bg-destructive/10 text-destructive'
                      : 'border-warning/30 bg-warning/10 text-warning',
                  )}
                >
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span>{alertText[alert.code] ?? alert.message}</span>
                </div>
              ))}
            </div>
          )}

          {(() => {
            const hasControlHistory = !data.storage_server.same_source && Boolean(data.history.control_plane);
            const activeTrendPanel: PanelKey = hasControlHistory ? trendPanel : 'storage-server';
            const isControlTrend = activeTrendPanel === 'control-plane' && Boolean(data.history.control_plane);
            const trendData: FileServerNodeHistory = isControlTrend
              ? data.history.control_plane!
              : data.history;
            const trendEmptyMessage = isControlTrend
              ? (data.control_plane.monitoring.prometheus_available
                ? '所选时间范围内暂无趋势数据'
                : 'Prometheus 不可用，无法加载控制面趋势数据')
              : historyTrendEmptyMessage(data);
            const trendSubject = isControlTrend
              ? `${data.control_plane.node.address}${data.control_plane.disk?.path ? ` · ${data.control_plane.disk.path}` : ''}`
              : (!data.storage_server.same_source
                ? `${data.storage_server.node.address} · ${data.storage_server.disk.path}`
                : null);
            const storageCpuUnmonitored = (
              !isControlTrend
              && data.storage_server.monitoring.unmonitored_reason === 'external_share_no_collector'
            );
            return (
              <section className="rounded-xl border" aria-labelledby="resource-trend-title">
                <div className="flex flex-wrap items-center justify-between gap-3 border-b px-4 py-3">
                  <div>
                    <h2 id="resource-trend-title" className={cn('text-sm font-semibold', TEXT.heading)}>资源趋势</h2>
                    <p className={cn('mt-0.5 text-xs', TEXT.caption)}>
                      {trendSubject ? `${trendSubject} · ` : ''}
                      最近 {hours === 168 ? '7 天' : `${hours} 小时`}
                      {query.isPlaceholderData ? '（更新中…）' : ''}
                    </p>
                  </div>
                  <div className="flex flex-wrap items-center gap-3">
                    <div className={cn('flex items-center gap-4 text-xs', TEXT.caption)}>
                      <span className="text-warning">存储</span>
                      <span className={cn('text-primary', storageCpuUnmonitored && 'line-through opacity-50')}>CPU</span>
                      <span className={cn('text-success', storageCpuUnmonitored && 'line-through opacity-50')}>内存</span>
                      {storageCpuUnmonitored ? (
                        <span className={TEXT.caption}>（CPU/内存未接采集器）</span>
                      ) : null}
                    </div>
                    {hasControlHistory ? (
                      <div className="flex rounded-md border" role="group" aria-label="趋势主机">
                        {([
                          { key: 'control-plane', label: '控制平面' },
                          { key: 'storage-server', label: '中心存储机' },
                        ] as const).map((item) => (
                          <Button
                            key={item.key}
                            type="button"
                            variant="ghost"
                            size="sm"
                            className={cn(
                              'rounded-none first:rounded-l-md last:rounded-r-md',
                              activeTrendPanel === item.key && 'bg-muted font-medium',
                            )}
                            aria-pressed={activeTrendPanel === item.key}
                            onClick={() => setTrendPanel(item.key)}
                          >
                            {item.label}
                          </Button>
                        ))}
                      </div>
                    ) : null}
                    <div className="flex rounded-md border" role="group" aria-label="历史时间范围">
                      {HISTORY_RANGES.map((range) => (
                        <Button
                          key={range.hours}
                          type="button"
                          variant="ghost"
                          size="sm"
                          className={cn(
                            'rounded-none first:rounded-l-md last:rounded-r-md',
                            hours === range.hours && 'bg-muted font-medium',
                          )}
                          aria-pressed={hours === range.hours}
                          onClick={() => setHours(range.hours)}
                        >
                          {range.label}
                        </Button>
                      ))}
                    </div>
                  </div>
                </div>
                <div className="p-3">
                  <CapacityChart
                    data={trendData}
                    emptyMessage={trendEmptyMessage}
                  />
                </div>
              </section>
            );
          })()}

          <div className="flex border-b" role="tablist" aria-label="节点面板">
            <button
              id="panel-tab-control-plane"
              type="button"
              role="tab"
              aria-selected={activePanel === 'control-plane'}
              aria-controls="panel-control-plane"
              className={tabLinkClass(activePanel === 'control-plane')}
              onClick={() => setActivePanel('control-plane')}
            >
              控制平面
            </button>
            <button
              id="panel-tab-storage-server"
              type="button"
              role="tab"
              aria-selected={activePanel === 'storage-server'}
              aria-controls="panel-storage-server"
              className={tabLinkClass(activePanel === 'storage-server')}
              onClick={() => setActivePanel('storage-server')}
            >
              中心存储机
            </button>
          </div>

          <div
            id="panel-control-plane"
            role="tabpanel"
            aria-labelledby="panel-tab-control-plane"
            hidden={activePanel !== 'control-plane'}
          >
            {/* #4576 §5.2 窄只读插槽：独立 V2 控制平面健康卡，纯 V1 时静默不渲染 */}
            <V2SystemHealthCard mode="admin-detail" className="mb-3" />
            <div className="rounded-md border">
              <NodeHeader
                title="控制面"
                node={data.control_plane.node}
                monitoring={data.control_plane.monitoring}
              />
              <div className="space-y-4 px-4 pb-4">
                <SystemLoadSection system={data.control_plane.system} node={data.control_plane.node} idPrefix="control-plane" />
                {data.control_plane.disk ? (
                  <LocalStorageSection disk={data.control_plane.disk} idPrefix="control-plane" />
                ) : null}
                <ProcessMemorySection
                  processes={data.control_plane.processes}
                  totalSeries={data.history.hostproc_total_anon_bytes}
                />
                <ClientMountSection mount={data.control_plane.client_mount} idPrefix="control-plane" />
                {/* 切盘后控制面根 NFS 归左栏；同源过渡期仍只在右栏展示，避免双份「运行中」。 */}
                {data.control_plane.nfs
                  && data.control_plane.nfs.scope === 'control_plane_root'
                  && !data.storage_server.same_source ? (
                  <NfsSection nfs={data.control_plane.nfs} idPrefix="control-plane" />
                ) : null}
              </div>
            </div>
          </div>

          <div
            id="panel-storage-server"
            role="tabpanel"
            aria-labelledby="panel-tab-storage-server"
            hidden={activePanel !== 'storage-server'}
          >
            <div className="space-y-6">
              <StorageMetricCards
                disk={data.storage_server.disk}
                nfs={data.storage_server.nfs}
                agents={data.agents}
              />
              <div className="rounded-md border">
                <NodeHeader
                  title="中心存储机"
                  node={data.storage_server.node}
                  monitoring={data.storage_server.monitoring}
                  trailing={
                    data.storage_server.same_source ? (
                      <Badge variant="outline">与控制面同机</Badge>
                    ) : data.storage_server.monitoring.unmonitored_reason === 'external_share_no_collector' ? (
                      <Badge variant="outline">外部共享存储</Badge>
                    ) : null
                  }
                />
                <div className="space-y-4 px-4 pb-4">
                  {data.storage_server.monitoring.unmonitored_reason === 'external_share_no_collector' ? (
                    <ExternalShareUnmonitoredNotice />
                  ) : (
                    <SystemLoadSection system={data.storage_server.system} node={data.storage_server.node} idPrefix="storage-server" />
                  )}
                  {/* 远程 CIFS 时 NFS 已在左栏「控制面根 NFS 导出」展示，右栏避免重复。 */}
                  {data.storage_server.nfs.scope === 'control_plane_root'
                    && !data.storage_server.same_source
                    ? null
                    : <NfsSection nfs={data.storage_server.nfs} idPrefix="storage-server" />}
                </div>
              </div>
            </div>
          </div>

          <AgentStatusSection agents={data.agents} disks={data.device_log_disks} />
        </>
      )}
    </PageContainer>
  );
}
