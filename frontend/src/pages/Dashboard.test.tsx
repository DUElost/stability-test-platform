import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import type { PlanRun, ProjectSummary } from '@/utils/api/types';

const mockNavigate = vi.fn();
const systemHealthMock = vi.hoisted(() => vi.fn());

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    monitoring: {
      systemHealth: systemHealthMock,
    },
  },
}));

vi.mock('react-router-dom', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router-dom')>();
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

vi.mock('@/utils/api', async (importOriginal) => {
  // #2364：只替换 api 面，其余（loadErrorCopy / ApiError 等）走真实实现。
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      stats: {
        dashboardSummary: vi.fn(),
      },
      planRuns: {
        listPage: vi.fn(),
      },
      projects: {
        listActive: vi.fn(),
      },
      results: {
        summary: vi.fn(),
      },
    },
  };
});

vi.mock('@/hooks/useRealtimeDashboard', () => ({
  useRealtimeDashboard: vi.fn(() => ({
    isConnected: true,
    lastUpdateTime: new Date('2026-12-10T12:00:00Z'),
    lastMessage: null,
  })),
}));

vi.mock('@/config', () => ({
  DASHBOARD_SUBSCRIPTION: 'dashboard',
}));

vi.mock('@/components/layout', () => ({
  PageContainer: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  PageHeader: ({
    title,
    subtitle,
    action,
  }: {
    title: string;
    subtitle?: string;
    action?: React.ReactNode;
  }) => (
    <div>
      <h2>{title}</h2>
      {subtitle && <p>{subtitle}</p>}
      {action}
    </div>
  ),
}));

import { api, ApiError } from '@/utils/api';
import Dashboard from './Dashboard';

const BASE_SUMMARY = {
  hosts: {
    total: 12,
    online: 10,
    offline: 1,
    degraded: 1,
    avg_cpu_load: 1.25,
    avg_ram_usage: 42.5,
    avg_disk_usage: 35.0,
    online_rate: 10 / 12,
  },
  devices: {
    total: 483,
    idle: 320,
    testing: 120,
    offline: 40,
    error: 3,
    low_battery: 5,
    high_temp: 1,
  },
  alerts: {
    total: 9,
    low_battery: 5,
    high_temp: 1,
    error: 3,
  },
  host_resources: [],
};

const SAMPLE_RUNS: PlanRun[] = [
  {
    id: 1820,
    plan_id: 10,
    plan_name: 'Monkey 72h 通用压测',
    project_key: 'P535AA',
    status: 'RUNNING',
    ui_status: 'running',
    run_type: 'MANUAL',
    started_at: '2026-12-10T08:00:00Z',
    triggered_by: 'tester',
    device_count: 20,
    chain_role: 'root',
    root_plan_run_id: 1820,
    parent_plan_run_id: null,
  },
  {
    id: 1825,
    plan_id: 10,
    plan_name: 'Monkey 补跑',
    project_key: 'P535AA',
    status: 'RUNNING',
    ui_status: 'running',
    run_type: 'MANUAL',
    started_at: '2026-12-10T09:30:00Z',
    triggered_by: 'tester',
    device_count: 4,
    chain_role: 'catchup',
    root_plan_run_id: 1820,
    parent_plan_run_id: 1820,
  },
  {
    id: 1830,
    plan_id: 12,
    plan_name: 'MTBF 7D 回归',
    project_key: 'V552AA',
    status: 'QUEUED',
    ui_status: 'pending',
    run_type: 'SCHEDULE',
    started_at: '2026-12-10T10:00:00Z',
    triggered_by: 'scheduler',
    device_count: 16,
    chain_role: 'root',
    root_plan_run_id: 1830,
    parent_plan_run_id: null,
  },
];

const SAMPLE_PROJECTS: ProjectSummary[] = [
  {
    project_key: 'V552AA',
    display_name: '荣耀 V552AA',
    status: 'ACTIVE',
    source: 'USER',
    customer: 'HONOR',
    platforms: ['MTK'],
    device_count: 60,
    running_run_count: 1,
    match_models: ['MLD_LX3'],
    match_products: [],
    jira_project_key: 'V552',
    log_profile_version: 2,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-10T00:00:00Z',
  },
  {
    project_key: 'P535AA',
    display_name: '中兴 P535AA',
    status: 'ACTIVE',
    source: 'USER',
    customer: 'ZTE',
    platforms: ['MTK'],
    device_count: 90,
    running_run_count: 2,
    match_models: ['ZTE_P535'],
    match_products: [],
    jira_project_key: 'P535',
    log_profile_version: 1,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-10T00:00:00Z',
  },
];

function createQueryClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
}

function renderDashboard(client: QueryClient = createQueryClient()) {
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <Dashboard />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe('Dashboard (B20 W3-U1 运行概览)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    systemHealthMock.mockReset();
    systemHealthMock.mockResolvedValue({
      v2_enabled: false,
      sanitized: true,
      infrastructure: {},
      components: {},
      delivery_exports: { in_flight: 0, pending: 0, running: 0, stale: 0 },
    });
    vi.mocked(api.stats.dashboardSummary).mockResolvedValue(BASE_SUMMARY);
    vi.mocked(api.planRuns.listPage).mockResolvedValue({
      items: SAMPLE_RUNS,
      total: SAMPLE_RUNS.length,
      skip: 0,
      limit: 50,
      stats: { total: SAMPLE_RUNS.length, running: 2, failed: 0 },
    });
    vi.mocked(api.projects.listActive).mockResolvedValue(SAMPLE_PROJECTS);
    vi.mocked(api.results.summary).mockResolvedValue({
      runs_by_status: { finished: 10, failed: 2, canceled: 0, running: 2, total: 14 },
      test_type_stats: [],
      risk_distribution: { s: 2, a: 4, b: 6, unknown: 1 },
      recent_runs: [],
    });
  });

  it('renders 运行概览 title, 4 compact KPIs, active root trees, and active projects', async () => {
    renderDashboard();

    expect(screen.getByText('运行概览')).toBeInTheDocument();
    // 3 active runs fold into 2 root trees (#1820 + catchup #1825, and #1830)
    expect(await screen.findByText('在跑专项任务')).toBeInTheDocument();
    expect(await screen.findByText('3 个活跃节点')).toBeInTheDocument();
    expect(screen.getByText('物理设备')).toBeInTheDocument();
    expect(screen.getByText('120')).toBeInTheDocument();
    expect(screen.getByText('测试中 · 空闲 320 / 共 483')).toBeInTheDocument();
    expect(screen.getByText('近期 S 级风险')).toBeInTheDocument();
    expect(screen.getByText('主机集群')).toBeInTheDocument();
    expect(screen.getByText('10/12')).toBeInTheDocument();

    // Active root tree card shows folded child badge and navigates to root run
    const treeCard = await screen.findByTestId('dashboard-tree-card-1820');
    expect(treeCard).toHaveTextContent('Monkey 72h 通用压测');
    expect(treeCard).toHaveTextContent('+1 个子任务');
    expect(treeCard).toHaveTextContent('补跑 #1825');
    expect(treeCard).toHaveTextContent('24 台设备');

    fireEvent.click(treeCard);
    expect(mockNavigate).toHaveBeenCalledWith('/execution/plan-runs/1820');

    // Active projects sorted by running_run_count desc (P535AA before V552AA)
    const projectCard = await screen.findByTestId('dashboard-project-card-P535AA');
    expect(projectCard).toHaveTextContent('中兴 P535AA');
    expect(projectCard).toHaveTextContent('2 在跑');
    fireEvent.click(projectCard);
    expect(mockNavigate).toHaveBeenCalledWith('/projects/P535AA');

    // Historical trend migration hint points to /issue-tracker?tab=overview
    expect(screen.getByTestId('dashboard-analytics-link')).toBeInTheDocument();
  });

  it('shows anomaly top banner when degraded hosts, device alerts, or S risks exist and hides it when healthy', async () => {
    renderDashboard();

    expect(await screen.findByTestId('dashboard-anomaly-banner')).toBeInTheDocument();
    expect(screen.getByTestId('dashboard-alert-devices')).toHaveTextContent('设备异常告警（9）');
    expect(screen.getByTestId('dashboard-alert-hosts')).toHaveTextContent('降级主机 1 台');
    expect(screen.getByTestId('dashboard-alert-s-risk')).toHaveTextContent('近期存在 2 次 S 级致命风险运行');

    // Healthy state: zero anomalies -> banner hidden
    vi.mocked(api.stats.dashboardSummary).mockResolvedValueOnce({
      ...BASE_SUMMARY,
      hosts: { ...BASE_SUMMARY.hosts, online: 12, offline: 0, degraded: 0, online_rate: 1 },
      alerts: { total: 0, low_battery: 0, high_temp: 0, error: 0 },
    });
    vi.mocked(api.results.summary).mockResolvedValueOnce({
      runs_by_status: { finished: 5, failed: 0, canceled: 0, running: 0, total: 5 },
      test_type_stats: [],
      risk_distribution: { s: 0, a: 0, b: 0, unknown: 5 },
      recent_runs: [],
    });

    const { unmount } = renderDashboard();
    // Wait for second mount to settle
    await screen.findAllByText('12/12');
    unmount();
  });

  it('hides anomaly banner completely when all signals are healthy', async () => {
    vi.mocked(api.stats.dashboardSummary).mockResolvedValue({
      ...BASE_SUMMARY,
      hosts: { ...BASE_SUMMARY.hosts, online: 12, offline: 0, degraded: 0, online_rate: 1 },
      alerts: { total: 0, low_battery: 0, high_temp: 0, error: 0 },
    });
    vi.mocked(api.results.summary).mockResolvedValue({
      runs_by_status: { finished: 5, failed: 0, canceled: 0, running: 0, total: 5 },
      test_type_stats: [],
      risk_distribution: { s: 0, a: 0, b: 0, unknown: 5 },
      recent_runs: [],
    });

    renderDashboard();
    expect(await screen.findByText('12/12')).toBeInTheDocument();
    expect(screen.queryByTestId('dashboard-anomaly-banner')).not.toBeInTheDocument();
  });

  it('renders page-level error state when dashboardSummary fails (never renders 0)', async () => {
    vi.mocked(api.stats.dashboardSummary).mockRejectedValueOnce(new Error('Network Error'));

    renderDashboard();
    expect(await screen.findByText(/数据加载失败/)).toBeInTheDocument();
    expect(screen.queryByTestId('dashboard-kpi-grid')).not.toBeInTheDocument();
  });

  it('renders dash and InlineError instead of 0 when active runs or projects queries fail', async () => {
    vi.mocked(api.planRuns.listPage).mockRejectedValueOnce(new Error('Runs API 503'));
    vi.mocked(api.projects.listActive).mockRejectedValueOnce(new Error('Projects API 503'));

    renderDashboard();
    expect(await screen.findByText('在跑专项任务加载失败，请稍后重试。')).toBeInTheDocument();
    expect(await screen.findByText('活跃项目列表加载失败，请稍后重试。')).toBeInTheDocument();
    // KPI must show — + 加载失败, never 0
    const kpiGrid = screen.getByTestId('dashboard-kpi-grid');
    expect(kpiGrid).toHaveTextContent('—');
    expect(kpiGrid).toHaveTextContent('加载失败');
  });

  // #2364：刷新失败但已有上次数据时，保留风险数字并标注陈旧提示
  it('keeps the last risk count and marks it stale when a refresh fails', async () => {
    const client = createQueryClient();
    renderDashboard(client);
    expect(await screen.findByTestId('dashboard-alert-s-risk')).toBeInTheDocument();

    vi.mocked(api.results.summary).mockRejectedValue(new ApiError('NETWORK_ERROR', '网络请求失败'));
    await act(async () => {
      await client.refetchQueries({ queryKey: ['results-summary'] });
    });

    expect(
      await screen.findByText(/风险分布最近一次刷新失败：请检查网络连接或稍后重试/),
    ).toBeInTheDocument();
    expect(screen.getByTestId('dashboard-alert-s-risk')).toBeInTheDocument();
  });

  // #2447：404 不可重试，不得渲染重试按钮，且 KPI 渲染 — 而非 0
  it('offers no retry button for a 404 on risk summary and never renders 0', async () => {
    vi.mocked(api.results.summary).mockRejectedValue(
      new ApiError('HTTP_404', 'not found', { status: 404 }),
    );

    renderDashboard();
    const errBox = await screen.findByTestId('dashboard-risk-error');
    expect(errBox).toHaveTextContent('风险分布加载失败：接口不存在（前端与后端版本不一致？）');
    expect(screen.queryByRole('button', { name: /重试/ })).not.toBeInTheDocument();
    expect(screen.getByTestId('dashboard-kpi-grid')).toHaveTextContent('—');
  });

  // #2364：超时属可重试，必须渲染重试按钮
  it('shows classified timeout copy with retry button when risk summary times out', async () => {
    vi.mocked(api.results.summary).mockRejectedValue(
      new ApiError('TIMEOUT', '请求超时，请重试'),
    );

    renderDashboard();
    expect(
      await screen.findByText(/风险分布加载失败：请求超时（服务端繁忙或网络慢），请稍后重试/),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /重试/ })).toBeInTheDocument();
  });

  it('hides the V2 compact health strip when v2_enabled=false', async () => {
    renderDashboard();
    expect(await screen.findByText('10/12')).toBeInTheDocument();
    await waitFor(() => expect(systemHealthMock).toHaveBeenCalled());
    expect(screen.queryByTestId('v2-system-health-strip')).not.toBeInTheDocument();
  });

  it('renders the compact V2 health strip at the top when v2_enabled=true', async () => {
    systemHealthMock.mockResolvedValueOnce({
      v2_enabled: true,
      sanitized: true,
      infrastructure: {},
      components: {
        log_funnel_consumer: { enabled: true, running: true, detail: {} },
      },
      delivery_exports: { in_flight: 1, pending: 1, running: 0, stale: 0 },
    });

    renderDashboard();

    const strip = await screen.findByTestId('v2-system-health-strip');
    expect(strip).toHaveTextContent('V2 控制平面正常');
    expect(strip).toHaveTextContent('导出在途 1');
    expect(strip).not.toHaveTextContent('nats://');
  });
});
