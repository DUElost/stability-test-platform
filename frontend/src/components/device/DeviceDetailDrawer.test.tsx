import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { DeviceDetailDrawer } from './DeviceDetailDrawer';
import type { DeviceTableData } from './ExpandableDeviceTable';

const mocks = vi.hoisted(() => ({
  returnDebts: vi.fn(),
  recentRuns: vi.fn(),
  activeByDevice: vi.fn(),
}));

vi.mock('@/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      devices: {
        ...actual.api.devices,
        returnDebts: (...args: unknown[]) => mocks.returnDebts(...args),
        recentRuns: (...args: unknown[]) => mocks.recentRuns(...args),
      },
      jobs: {
        ...actual.api.jobs,
        activeByDevice: (...args: unknown[]) => mocks.activeByDevice(...args),
      },
    },
  };
});

const SAMPLE: DeviceTableData = {
  id: 42,
  serial: 'DEV-DRAWER-42',
  model: 'Pixel 9',
  product: 'komodo',
  status: 'offline',
  build_display_id: 'AP2A.240805',
  host_id: 'host-7',
  host_name: 'lab-host-07',
  project_key: 'proj-alpha',
  battery_level: 64,
  temperature: 43.2,
  network_latency: 145,
  disk_total: 128 * 1024 ** 3,
  disk_used: 96 * 1024 ** 3,
  tags: ['smoke', 'shanghai'],
  last_seen: '2026-11-23T08:00:00Z',
};

function renderDrawer(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    </MemoryRouter>,
  );
}

describe('DeviceDetailDrawer（#4117 U2-1b / D2 / B19 W2-U2）', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.returnDebts.mockResolvedValue([]);
    mocks.activeByDevice.mockResolvedValue([]);
    mocks.recentRuns.mockResolvedValue({
      device_id: 42,
      serial: 'DEV-DRAWER-42',
      runs: [],
    });
  });

  it('展示设备核心元信息、遥测指标、项目/AI 助手/发起测试深链与上下台导航', () => {
    const onPrev = vi.fn();
    const onNext = vi.fn();
    const onClose = vi.fn();

    renderDrawer(
      <DeviceDetailDrawer
        device={SAMPLE}
        onClose={onClose}
        isAdmin
        currentIndex={1}
        totalCount={5}
        onPrev={onPrev}
        onNext={onNext}
      />,
    );

    const drawer = screen.getByTestId('fleet-device-drawer');
    expect(drawer).toHaveAttribute('role', 'dialog');
    expect(drawer).toHaveAttribute('aria-modal', 'true');
    expect(drawer).toHaveTextContent('DEV-DRAWER-42');
    expect(drawer).toHaveTextContent('Pixel 9');
    expect(drawer).toHaveTextContent('64%');
    expect(drawer).toHaveTextContent('43.2');
    expect(drawer).toHaveTextContent('128 GiB');

    const launchLink = screen.getByTestId('fleet-device-drawer-launch-test');
    expect(launchLink.getAttribute('href')).toBe('/execution/plan-execute?devices=42&project=proj-alpha');

    const aiLink = screen.getByRole('link', { name: /向 AI 助手提问/ });
    expect(aiLink.getAttribute('href')).toContain('/assistant?prompt=');
    expect(aiLink.getAttribute('href')).toContain('DEV-DRAWER-42');

    fireEvent.click(screen.getByTestId('fleet-device-drawer-prev'));
    fireEvent.click(screen.getByTestId('fleet-device-drawer-next'));
    expect(onPrev).toHaveBeenCalledOnce();
    expect(onNext).toHaveBeenCalledOnce();

    fireEvent.keyDown(drawer, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledOnce();
  });

  it('B19 W2-U2: 抽屉展示当前在跑任务（jobs/active-by-device）与近 5 次历史任务及根树/日志/报告深链', async () => {
    mocks.activeByDevice.mockResolvedValue([
      {
        id: 701,
        device_id: 42,
        plan_run_id: 901,
        plan_id: 11,
        status: 'RUNNING',
        started_at: '2026-12-09T09:00:00Z',
        abort_pending: true,
      },
      // 他机在跑任务不得混入本机抽屉
      {
        id: 702,
        device_id: 99,
        plan_run_id: 902,
        plan_id: 12,
        status: 'RUNNING',
        started_at: '2026-12-09T09:00:00Z',
        abort_pending: false,
      },
    ]);
    mocks.recentRuns.mockResolvedValue({
      device_id: 42,
      serial: 'DEV-DRAWER-42',
      runs: [
        {
          plan_run_id: 880,
          root_plan_run_id: 870,
          parent_plan_run_id: 870,
          chain_role: 'catchup',
          plan_id: 11,
          plan_name: '通用 Monkey 长稳',
          is_generic_plan: true,
          project_key: 'proj-alpha',
          specialty_key: 'monkey',
          build_version: 'AP2A.240805.001',
          run_status: 'SUCCESS',
          run_type: 'manual',
          started_at: '2026-12-08T10:00:00Z',
          ended_at: '2026-12-08T18:00:00Z',
          job_id: 5001,
          job_status: 'COMPLETED',
          job_started_at: '2026-12-08T10:00:00Z',
          job_ended_at: '2026-12-08T18:00:00Z',
        },
      ],
    });

    renderDrawer(
      <DeviceDetailDrawer
        device={{ ...SAMPLE, status: 'testing' }}
        onClose={vi.fn()}
      />,
    );

    expect(await screen.findByTestId('device-active-job-701')).toBeInTheDocument();
    expect(screen.queryByTestId('device-active-job-702')).not.toBeInTheDocument();
    expect(screen.getByTestId('device-active-job-701')).toHaveTextContent('中止中');
    expect(screen.getByTestId('device-active-job-run-link-901')).toHaveAttribute(
      'href',
      '/execution/plan-runs/901',
    );
    expect(screen.getByTestId('device-active-job-logs-link-901')).toHaveAttribute(
      'href',
      '/execution/plan-runs/901/logs?q=DEV-DRAWER-42',
    );

    expect(mocks.recentRuns).toHaveBeenCalledWith(42, 5);
    const runRow = await screen.findByTestId('device-recent-run-880');
    expect(runRow).toHaveTextContent('通用 Monkey 长稳');
    expect(runRow).toHaveTextContent('monkey');
    expect(runRow).toHaveTextContent('proj-alpha · 通用');
    expect(runRow).toHaveTextContent('AP2A.240805.001');
    expect(screen.getByTestId('device-recent-run-root-link-880')).toHaveAttribute(
      'href',
      '/execution/plan-runs/870',
    );
    expect(screen.getByTestId('device-recent-run-logs-link-880')).toHaveAttribute(
      'href',
      '/execution/plan-runs/880/logs?q=DEV-DRAWER-42',
    );
    expect(screen.getByTestId('device-recent-run-report-link-880')).toHaveAttribute(
      'href',
      '/jobs/5001/report?planRun=880',
    );
  });

  it('B19 W2-U2: 接口失败时渲染错误态与重试按钮，不得静默伪装为空态；退役设备隐藏发起测试按钮', async () => {
    mocks.activeByDevice.mockRejectedValueOnce(new Error('active jobs timeout'));
    mocks.recentRuns.mockRejectedValueOnce(new Error('recent runs failed'));

    renderDrawer(
      <DeviceDetailDrawer
        device={{ ...SAMPLE, retired_at: '2026-12-01T00:00:00Z' }}
        onClose={vi.fn()}
      />,
    );

    expect(await screen.findByText(/在跑任务加载失败/)).toBeInTheDocument();
    expect(await screen.findByText(/近期历史加载失败/)).toBeInTheDocument();
    expect(screen.queryByText('当前无在跑任务')).not.toBeInTheDocument();
    expect(screen.queryByText('暂无近期专项任务记录')).not.toBeInTheDocument();
    expect(screen.queryByTestId('fleet-device-drawer-launch-test')).not.toBeInTheDocument();

    mocks.activeByDevice.mockResolvedValueOnce([]);
    mocks.recentRuns.mockResolvedValueOnce({ device_id: 42, serial: 'DEV-DRAWER-42', runs: [] });
    fireEvent.click(screen.getByTestId('device-run-activity-refresh'));

    await waitFor(() => {
      expect(screen.getByText('当前无在跑任务')).toBeInTheDocument();
      expect(screen.getByText('暂无近期专项任务记录')).toBeInTheDocument();
    });
  });
});
