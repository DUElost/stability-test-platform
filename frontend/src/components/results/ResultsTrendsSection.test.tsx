import { render, screen } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

vi.mock('@/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      stats: {
        dashboardSummary: vi.fn(),
        activity: vi.fn(),
        completionTrend: vi.fn(),
        hostFailureRate: vi.fn(),
        planFailedDevices: vi.fn(),
        planRunFailedDeviceTrend: vi.fn(),
        planRunPassRateTrend: vi.fn(),
      },
    },
  };
});

vi.mock('@/components/charts', () => ({
  DeviceStatusChart: () => <div data-testid="device-status-chart" />,
  HostResourceChart: () => <div data-testid="host-resource-chart" />,
  ActivityChart: () => <div data-testid="activity-chart" />,
  CompletionTrendChart: () => <div data-testid="completion-trend-chart" />,
  HostFailureRateChart: () => <div data-testid="host-failure-rate-chart" />,
  PlanFailedDevicesChart: () => <div data-testid="plan-failed-devices-chart" />,
  PlanRunFailedDeviceTrendChart: () => <div data-testid="plan-run-failed-device-trend-chart" />,
  PlanRunPassRateTrendChart: () => <div data-testid="plan-run-pass-rate-trend-chart" />,
}));

import { api } from '@/utils/api';
import { ResultsTrendsSection } from './ResultsTrendsSection';

function renderSection(props?: { projectKey?: string }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ResultsTrendsSection {...props} />
    </QueryClientProvider>,
  );
}

describe('ResultsTrendsSection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.stats.dashboardSummary).mockResolvedValue({
      hosts: {
        total: 10,
        online: 9,
        offline: 1,
        degraded: 0,
        avg_cpu_load: 1.2,
        avg_ram_usage: 40,
        avg_disk_usage: 30,
        online_rate: 0.9,
      },
      devices: {
        total: 50,
        idle: 30,
        testing: 15,
        offline: 4,
        error: 1,
        low_battery: 0,
        high_temp: 0,
      },
      alerts: { total: 1, low_battery: 0, high_temp: 0, error: 1 },
      host_resources: [{ ip: '203.0.113.10', cpu_load: 1.2, ram_usage: 40, disk_usage: 30 }],
    });
    vi.mocked(api.stats.activity).mockResolvedValue({ points: [], hours: 24 });
    vi.mocked(api.stats.completionTrend).mockResolvedValue({ points: [], days: 7 });
    vi.mocked(api.stats.hostFailureRate).mockResolvedValue({ items: [], days: 30 });
    vi.mocked(api.stats.planFailedDevices).mockResolvedValue({ items: [], days: 30 });
    vi.mocked(api.stats.planRunFailedDeviceTrend).mockResolvedValue({ points: [], days: 30 });
    vi.mocked(api.stats.planRunPassRateTrend).mockResolvedValue({ points: [], days: 30 });
  });

  it('renders all 8 migrated historical trend and distribution charts', async () => {
    renderSection();
    expect(await screen.findByTestId('activity-chart')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-failed-device-trend-chart')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-pass-rate-trend-chart')).toBeInTheDocument();
    expect(screen.getByTestId('completion-trend-chart')).toBeInTheDocument();
    expect(screen.getByTestId('host-failure-rate-chart')).toBeInTheDocument();
    expect(screen.getByTestId('plan-failed-devices-chart')).toBeInTheDocument();
    expect(screen.getByTestId('device-status-chart')).toBeInTheDocument();
    expect(screen.getByTestId('host-resource-chart')).toBeInTheDocument();
  });

  it('shows fleet scope hint when a project filter is active', async () => {
    renderSection({ projectKey: 'P535AA' });
    expect(await screen.findByText(/不受项目 P535AA 筛选/)).toBeInTheDocument();
  });

  it('renders inline errors instead of empty charts when summary or activity queries fail', async () => {
    vi.mocked(api.stats.dashboardSummary).mockRejectedValueOnce(new Error('summary boom'));
    vi.mocked(api.stats.activity).mockRejectedValueOnce(new Error('activity boom'));
    renderSection();

    expect(await screen.findByText('任务活动趋势加载失败')).toBeInTheDocument();
    expect(await screen.findByText('设备状态分布加载失败')).toBeInTheDocument();
    expect(screen.getByText('主机资源负载加载失败')).toBeInTheDocument();
    expect(screen.queryByTestId('device-status-chart')).not.toBeInTheDocument();
  });
});
