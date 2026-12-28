import type { ReactNode } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { FileServerOverview } from '@/utils/api/types';
import FileServerPage from './FileServerPage';

const mocks = vi.hoisted(() => ({ fileServer: vi.fn(), systemHealth: vi.fn() }));

vi.mock('@/utils/api', () => ({
  api: { stats: { fileServer: mocks.fileServer } },
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    monitoring: {
      systemHealth: mocks.systemHealth,
    },
  },
}));

vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  LineChart: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  Line: () => null,
  Tooltip: () => null,
  XAxis: () => null,
  YAxis: () => null,
}));

const overview: FileServerOverview = {
  generated_at: '2026-07-27T13:30:00Z',
  status: 'healthy',
  control_plane: {
    node: {
      hostname: 'debian13',
      address: '192.0.2.202',
      cpu_count: 20,
      uptime_seconds: 172800,
    },
    system: {
      cpu_usage_pct: 12.3,
      memory_usage_pct: 42.1,
      memory_total_bytes: 24875495424,
      load1: 1.2,
      disk_read_bytes_per_second: 1024,
      disk_write_bytes_per_second: 2048,
      network_receive_bytes_per_second: 4096,
      network_transmit_bytes_per_second: 8192,
    },
    client_mount: {
      path: '/mnt/stp-aee',
      source: '/dev/sda1',
      filesystem: 'ext4',
      mounted: true,
      backend_write_access: true,
    },
    nfs: {
      service_ready: true,
      exported: true,
      export_targets: ['192.0.2.0/24', '198.51.100.0/24'],
      export_path: '/mnt/stp-aee',
      scope: 'shared_log_root',
      applicable: true,
      server_threads: 16,
    },
    monitoring: { prometheus_available: true, error: null, unmonitored_reason: null },
    processes: {
      available: true,
      error: null,
      items: [
        { comm: 'node', unit: 'app-ghostty-surface-transient-6337.scope', anon_bytes: 642000000 },
        { comm: 'uvicorn', unit: 'stability-backend.service', anon_bytes: 240000000 },
      ],
    },
  },
  storage_server: {
    node: {
      hostname: 'debian13',
      address: '192.0.2.202',
      cpu_count: 20,
      uptime_seconds: 172800,
    },
    same_source: true,
    system: {
      cpu_usage_pct: 12.3,
      memory_usage_pct: 42.1,
      memory_total_bytes: 24875495424,
      load1: 1.2,
      disk_read_bytes_per_second: 1024,
      disk_write_bytes_per_second: 2048,
      network_receive_bytes_per_second: 4096,
      network_transmit_bytes_per_second: 8192,
    },
    disk: {
      path: '/mnt/stp-aee',
      source: '/dev/sda1',
      filesystem: 'ext4',
      mounted: true,
      backend_write_access: true,
      total_bytes: 983349346304,
      used_bytes: 2142208,
      available_bytes: 983230406656,
      used_pct: 0.1,
      inode_total: 61054976,
      inode_used: 16,
      inode_available: 61054960,
      inode_used_pct: 0.1,
    },
    nfs: {
      service_ready: true,
      exported: true,
      export_targets: ['192.0.2.0/24', '198.51.100.0/24'],
      export_path: '/mnt/stp-aee',
      scope: 'shared_log_root',
      applicable: true,
      server_threads: 16,
      requests_per_second: 1.5,
      rpc_errors_per_second: 0,
      stale_file_handles_total: 0,
      connections_total: 45,
    },
    monitoring: { prometheus_available: true, error: null, unmonitored_reason: null },
  },
  agents: {
    total: 1,
    mounted: 1,
    failed: 0,
    unreported: 0,
    items: [{
      host_id: '198-51-100-124',
      ip: '198.51.100.124',
      status: 'ONLINE',
      mounted: true,
      last_heartbeat: '2026-07-27T13:29:58Z',
    }],
  },
  device_log_disks: {
    total: 1,
    reported: 1,
    warning: 0,
    critical: 0,
    items: [{
      host_id: '198-51-100-124',
      ip: '198.51.100.124',
      path: '/mnt/hdd/aee_events',
      total_bytes: 966367641600,
      used_bytes: 10737418240,
      available_bytes: 955630223360,
      usage_percent: 1.1,
      last_heartbeat: '2026-07-27T13:29:58Z',
    }],
  },
  history: {
    hours: 6,
    capacity_usage_pct: [{ timestamp: 1785158998, value: 0.1 }],
    cpu_usage_pct: [{ timestamp: 1785158998, value: 12.3 }],
    memory_usage_pct: [{ timestamp: 1785158998, value: 42.1 }],
    nfs_requests_per_second: [{ timestamp: 1785158998, value: 1.5 }],
    hostproc_total_anon_bytes: [
      { timestamp: 1785158998, value: 3200000000 },
      { timestamp: 1785159298, value: 3600000000 },
    ],
  },
  alerts: [],
};

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <FileServerPage />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe('FileServerPage', () => {
  beforeEach(() => {
    mocks.fileServer.mockReset();
    mocks.systemHealth.mockReset();
    mocks.systemHealth.mockResolvedValue({
      v2_enabled: false,
      sanitized: true,
      infrastructure: {},
      components: {},
      delivery_exports: { in_flight: 0, pending: 0, running: 0, stale: 0 },
    });
  });

  it('renders capacity, NFS health, and Agent mount compliance', async () => {
    mocks.fileServer.mockResolvedValueOnce(overview);
    renderPage();

    expect(await screen.findByText('916 GiB')).toBeInTheDocument();
    expect(screen.getByText(/中心存储挂载 1\/1/)).toBeInTheDocument();
    expect(screen.getByText('运行中')).toBeInTheDocument();
    expect(screen.getByText('192.0.2.0/24, 198.51.100.0/24')).toBeInTheDocument();
    expect(screen.getAllByText('已挂载').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText('与控制面同机')).toBeInTheDocument();
    expect(screen.getAllByText('debian13 · 192.0.2.202').length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText('/mnt/hdd/aee_events')).toBeInTheDocument();
    expect(screen.getByText('1.10%')).toBeInTheDocument();
  });

  it('shows inline empty state when history series are all empty', async () => {
    mocks.fileServer.mockResolvedValueOnce({
      ...overview,
      alerts: [{ code: 'STORAGE_METRICS_UNAVAILABLE', severity: 'warning', message: 'missing' }],
      history: {
        hours: 6,
        capacity_usage_pct: [],
        cpu_usage_pct: [],
        memory_usage_pct: [],
        nfs_requests_per_second: [],
        hostproc_total_anon_bytes: [],
      },
    });
    renderPage();

    expect(await screen.findByText('分源且未配置存储机 Prometheus job，历史趋势暂不可用')).toBeInTheDocument();
    expect(screen.getByTestId('file-server-history-chart')).toBeInTheDocument();
  });

  it('shows external-share unmonitored notice for CIFS NAS without collector', async () => {
    mocks.fileServer.mockResolvedValueOnce({
      ...overview,
      storage_server: {
        ...overview.storage_server,
        same_source: false,
        node: {
          ...overview.storage_server.node,
          hostname: '192.0.2.154',
          address: '192.0.2.154',
          cpu_count: null,
          uptime_seconds: null,
        },
        system: {
          ...overview.storage_server.system,
          cpu_usage_pct: null,
          memory_usage_pct: null,
          memory_total_bytes: null,
          load1: null,
        },
        disk: {
          ...overview.storage_server.disk,
          path: '/mnt/stp-log',
          source: '//192.0.2.154/jxtinno/sonic_tinno/stp',
          filesystem: 'cifs',
        },
        nfs: {
          ...overview.storage_server.nfs,
          scope: 'control_plane_root',
          export_path: '/mnt/stp-aee',
        },
        monitoring: {
          prometheus_available: false,
          error: null,
          unmonitored_reason: 'external_share_no_collector',
        },
      },
      control_plane: {
        ...overview.control_plane,
        client_mount: {
          ...overview.control_plane.client_mount,
          path: '/mnt/stp-log',
          source: '//192.0.2.154/jxtinno/sonic_tinno/stp',
          filesystem: 'cifs',
        },
        nfs: {
          service_ready: true,
          exported: true,
          export_targets: ['192.0.2.0/24'],
          export_path: '/mnt/stp-aee',
          scope: 'control_plane_root',
          applicable: true,
          server_threads: 16,
        },
      },
      history: {
        hours: 6,
        capacity_usage_pct: [],
        cpu_usage_pct: [],
        memory_usage_pct: [],
        nfs_requests_per_second: [],
        hostproc_total_anon_bytes: [],
      },
      alerts: [],
    });
    const user = userEvent.setup();
    renderPage();

    expect(await screen.findByText(/192\.0\.2\.154（存储机）/)).toBeInTheDocument();
    expect(screen.getByText('控制面根 NFS 导出')).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: '中心存储机' }));
    expect(screen.getAllByText('未配置采集器（外部共享存储）').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('外部共享存储')).toBeInTheDocument();
    expect(screen.getByText(/右栏展示中心存储地址与日志根容量/)).toBeInTheDocument();
  });

  it('renders control-plane process memory top list and total trend', async () => {
    mocks.fileServer.mockResolvedValueOnce(overview);
    renderPage();

    expect(await screen.findByText('进程内存 Top 2')).toBeInTheDocument();
    expect(screen.getByText('app-ghostty-surface-transient-6337.scope')).toBeInTheDocument();
    expect(screen.getByText('612 MiB')).toBeInTheDocument();
    expect(screen.getByText('229 MiB')).toBeInTheDocument();
    expect(screen.getByText(/匿名内存合计/)).toBeInTheDocument();
    expect(screen.getByTestId('hostproc-total-chart')).toBeInTheDocument();
  });

  it('shows unavailable message when the process sampler reports no data', async () => {
    mocks.fileServer.mockResolvedValueOnce({
      ...overview,
      control_plane: {
        ...overview.control_plane,
        processes: { available: false, error: null, items: [] },
      },
    });
    renderPage();

    expect(await screen.findByText(/未检测到进程内存采集器/)).toBeInTheDocument();
  });

  it('degrades to empty state when an older backend omits both new fields (#2016)', async () => {
    // 静态产物比运行中的后端新时的真实形状：字段**根本不存在**（不是 null、不是空数组）。
    // 修复前这里会在 render 期抛 TypeError，整页被 ErrorBoundary 吞掉。
    const stale = structuredClone(overview) as unknown as Record<string, unknown>;
    delete (stale.control_plane as Record<string, unknown>).processes;
    delete (stale.history as Record<string, unknown>).hostproc_total_anon_bytes;
    // 这里刻意「对类型撒谎」：运行时形状属于旧后端，静态契约（types.ts 与后端 schema
    // 同步）描述的是当前后端——#2016 的故障正是两者不同步的那一刻。
    mocks.fileServer.mockResolvedValueOnce(stale as unknown as typeof overview);
    renderPage();

    // 面板仍在、走空态，其余区块不受影响
    expect(await screen.findByText(/未检测到进程内存采集器/)).toBeInTheDocument();
    expect(screen.getByText('进程内存 Top 10')).toBeInTheDocument();
    expect(screen.queryByTestId('hostproc-total-chart')).not.toBeInTheDocument();
  });

  it('formats device log disk usage with two decimal places', async () => {
    mocks.fileServer.mockResolvedValueOnce({
      ...overview,
      device_log_disks: {
        ...overview.device_log_disks,
        items: [{
          ...overview.device_log_disks.items[0],
          usage_percent: 94.99,
        }],
      },
    });
    renderPage();

    expect(await screen.findByText('94.99%')).toBeInTheDocument();
    expect(screen.queryByText('95.0%')).not.toBeInTheDocument();
  });

  it('switches history range and refetches with the selected hours', async () => {
    mocks.fileServer.mockResolvedValue(overview);
    const user = userEvent.setup();
    renderPage();

    expect(await screen.findByText('916 GiB')).toBeInTheDocument();
    expect(mocks.fileServer).toHaveBeenCalledWith(6);
    expect(screen.getByText('最近 6 小时')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '24H' }));
    await waitFor(() => expect(mocks.fileServer).toHaveBeenCalledWith(24));

    await user.click(screen.getByRole('button', { name: '7D' }));
    await waitFor(() => expect(mocks.fileServer).toHaveBeenCalledWith(168));
    // 标题跟随本地选择而非返回数据：mock 数据 history.hours 仍是 6，
    // 旧实现会在此显示「最近 6 小时」（keepPreviousData 占位数据）。
    expect(await screen.findByText('最近 7 天')).toBeInTheDocument();
  });

  it('switches between control-plane and storage-server panels', async () => {
    mocks.fileServer.mockResolvedValueOnce(overview);
    const user = userEvent.setup();
    renderPage();

    await screen.findByText('916 GiB');
    const controlPanel = document.getElementById('panel-control-plane');
    const storagePanel = document.getElementById('panel-storage-server');
    expect(controlPanel).not.toBeNull();
    expect(storagePanel).not.toBeNull();
    expect(storagePanel).toHaveAttribute('hidden');

    await user.click(screen.getByRole('tab', { name: '中心存储机' }));
    expect(storagePanel).not.toHaveAttribute('hidden');
    expect(controlPanel).toHaveAttribute('hidden');
  });

  it('retains control-plane disk capacity and trend switcher in split-source mode', async () => {
    mocks.fileServer.mockResolvedValueOnce({
      ...overview,
      control_plane: {
        ...overview.control_plane,
        disk: {
          path: '/mnt/stp-aee',
          source: '/dev/sdb1',
          filesystem: 'ext4',
          mounted: true,
          backend_write_access: true,
          total_bytes: 536870912000,
          used_bytes: 107374182400,
          available_bytes: 429496729600,
          used_pct: 20.0,
          inode_total: 1000000,
          inode_used: 10000,
          inode_available: 990000,
          inode_used_pct: 1.0,
        },
      },
      storage_server: {
        ...overview.storage_server,
        same_source: false,
        node: {
          ...overview.storage_server.node,
          hostname: 'storage-host',
          address: '192.0.2.154',
        },
        disk: {
          ...overview.storage_server.disk,
          path: '/mnt/stp-log',
          source: '//192.0.2.154/share',
          filesystem: 'cifs',
        },
        monitoring: {
          prometheus_available: false,
          error: null,
          unmonitored_reason: 'external_share_no_collector',
        },
      },
      history: {
        ...overview.history,
        cpu_usage_pct: [],
        memory_usage_pct: [],
        nfs_requests_per_second: [],
        control_plane: {
          capacity_usage_pct: [{ timestamp: 1785158998, value: 20.0 }],
          cpu_usage_pct: [{ timestamp: 1785158998, value: 12.3 }],
          memory_usage_pct: [{ timestamp: 1785158998, value: 42.1 }],
          nfs_requests_per_second: [{ timestamp: 1785158998, value: 2.0 }],
        },
      },
    });
    const user = userEvent.setup();
    renderPage();

    expect(await screen.findByText('本地存储（控制面根）')).toBeInTheDocument();
    expect(screen.getByText('20.0%')).toBeInTheDocument();
    expect(screen.getByText('/dev/sdb1 · ext4')).toBeInTheDocument();

    const cpTrendBtn = screen.getByRole('button', { name: '控制平面' });
    const ssTrendBtn = screen.getByRole('button', { name: '中心存储机' });
    expect(cpTrendBtn).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText(/192\.0\.2\.202 · \/mnt\/stp-aee/)).toBeInTheDocument();
    expect(screen.queryByText('（CPU/内存未接采集器）')).not.toBeInTheDocument();

    await user.click(ssTrendBtn);
    expect(ssTrendBtn).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText(/192\.0\.2\.154 · \/mnt\/stp-log/)).toBeInTheDocument();
    expect(screen.getByText('（CPU/内存未接采集器）')).toBeInTheDocument();
  });

  it('mounts the independent V2 health card in the control-plane panel slot when v2_enabled=true', async () => {
    mocks.fileServer.mockResolvedValueOnce(overview);
    mocks.systemHealth.mockResolvedValueOnce({
      v2_enabled: true,
      sanitized: false,
      infrastructure: {
        nats_enabled: true,
        nats_ready: true,
        object_store_enabled: true,
        object_store_ready: true,
        nats: { connected: true, jetstream_ready: true, url: 'nats://control-plane.example:4222' },
        object_store: {
          endpoint: 'https://object-store.example',
          buckets: ['stp-evidence'],
          missing_buckets: [],
        },
      },
      components: {
        nats: { enabled: true, running: true, detail: {} },
        object_store: { enabled: true, running: true, detail: {} },
        log_funnel_consumer: { enabled: true, running: true, detail: {} },
        device_presence_watcher: { enabled: true, running: true, detail: {} },
        event_hub: { enabled: true, running: true, detail: {} },
        job_progress_bridge: { enabled: true, running: true, detail: {} },
      },
      delivery_exports: { in_flight: 2, pending: 1, running: 1, stale: 0 },
    });

    renderPage();

    expect(await screen.findByText('916 GiB')).toBeInTheDocument();
    const card = await screen.findByTestId('v2-system-health-card');
    expect(card.closest('#panel-control-plane')).not.toBeNull();
    expect(card).toHaveTextContent('V2LogFunnelConsumer');
    expect(card).toHaveTextContent('DevicePresenceWatcher');
    expect(card).toHaveTextContent('JobProgressBridge');
    expect(screen.getByTestId('v2-system-health-exports-in-flight')).toHaveTextContent('在途 2');
  });

  it('keeps the V1 control-plane panel unchanged when v2_enabled=false', async () => {
    mocks.fileServer.mockResolvedValueOnce(overview);
    renderPage();

    expect(await screen.findByText('916 GiB')).toBeInTheDocument();
    await waitFor(() => expect(mocks.systemHealth).toHaveBeenCalled());
    expect(screen.queryByTestId('v2-system-health-card')).not.toBeInTheDocument();
  });
});
