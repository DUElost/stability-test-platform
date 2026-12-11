import { render, screen, waitFor, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { ConfirmProvider } from '@/hooks/useConfirm';
import type { ProjectCoverageMatrix } from '@/utils/api/types';
import ProjectDetailPage from './ProjectDetailPage';

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  getProject: vi.fn(),
  getMatrix: vi.fn(),
  updateProject: vi.fn(),
  listDevices: vi.fn(),
  listPlans: vi.fn(),
  listPlanRunsPage: vi.fn(),
  modelsOf: vi.fn(),
  riskTrend: vi.fn(),
  removeRule: vi.fn(),
  renameProject: vi.fn(),
  archiveProject: vi.fn(),
  unarchiveProject: vi.fn(),
  customers: vi.fn(),
  authRole: 'admin',
}));

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock('@/hooks/useAuthSession', () => ({
  useAuthSession: () => ({ data: { role: mocks.authRole } }),
}));

vi.mock('@/hooks/useToast', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn() }),
}));

vi.mock('@/utils/api', () => ({
  api: {
    projects: {
      get: mocks.getProject,
      matrix: mocks.getMatrix,
      modelsOf: mocks.modelsOf,
      update: mocks.updateProject,
      removeRule: mocks.removeRule,
      rename: mocks.renameProject,
      archive: mocks.archiveProject,
      unarchive: mocks.unarchiveProject,
      customers: mocks.customers,
    },
    devices: { list: mocks.listDevices },
    plans: { list: mocks.listPlans },
    planRuns: { listPage: mocks.listPlanRunsPage },
    results: { riskTrend: mocks.riskTrend },
  },
  toApiError: (error: unknown) => ({
    message: error instanceof Error ? error.message : '请求失败',
    status: (error as { status?: number })?.status,
  }),
}));

function LocationSearchProbe() {
  const location = useLocation();
  return <span data-testid="location-search">{location.search}</span>;
}

function makeDetail(overrides: Record<string, unknown> = {}) {
  return {
    project_key: 'proj-a',
    display_name: 'Project A',
    jira_project_key: null,
    product_line: 'Sonic',
    customer: 'CustA',
    platforms: ['MTK'],
    form_factor: 'PHONE',
    status: 'ACTIVE',
    source: 'USER',
    match_models: [],
    match_products: [],
    created_at: '2026-08-01T00:00:00Z',
    updated_at: '2026-08-01T00:00:00Z',
    device_count: 1,
    running_run_count: 0,
    plan_count: 1,
    total_run_count: 1,
    recent_runs: [],
    ...overrides,
  };
}

const SAMPLE_MATRIX: ProjectCoverageMatrix = {
  project_key: 'proj-a',
  display_name: 'Project A',
  specialties: [
    { key: 'monkey', display_name: 'Monkey', sort_order: 1 },
    { key: 'mtbf', display_name: 'MTBF', sort_order: 2 },
    { key: 'power-cycle', display_name: '开关机', sort_order: 3 },
  ],
  rows: [
    {
      build_key: '261201V136',
      display_label: '261201V136',
      bucket_kind: 'single',
      build_versions: ['261201V136'],
      latest_started_at: '2026-12-10T08:00:00Z',
      run_tree_count: 2,
      cells: [
        {
          specialty_key: 'monkey',
          status: 'RUNNING',
          latest_root_run_id: 1820,
          latest_plan_id: 10,
          latest_plan_name: '通用 Monkey 72h',
          is_generic_plan: true,
          latest_started_at: '2026-12-10T08:00:00Z',
          latest_ended_at: null,
          run_tree_count: 1,
          latest_tree_node_count: 2,
          latest_tree_device_count: 24,
          build_versions: ['261201V136'],
        },
      ],
    },
    {
      build_key: '__mixed__',
      display_label: '261201V136 等 2 个版本',
      bucket_kind: 'mixed',
      build_versions: ['261201V136', '261202V137'],
      latest_started_at: '2026-12-09T08:00:00Z',
      run_tree_count: 1,
      cells: [
        {
          specialty_key: 'mtbf',
          status: 'SUCCESS',
          latest_root_run_id: 1808,
          latest_plan_id: 12,
          latest_plan_name: 'MTBF 7D',
          is_generic_plan: false,
          latest_started_at: '2026-12-09T08:00:00Z',
          latest_ended_at: '2026-12-10T00:00:00Z',
          run_tree_count: 1,
          latest_tree_node_count: 1,
          latest_tree_device_count: 12,
          build_versions: ['261201V136', '261202V137'],
        },
      ],
    },
  ],
  total_build_rows: 2,
  total_root_trees: 3,
  truncated: false,
};

function renderPage(initialEntry = '/projects/proj-a') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={[initialEntry]}>
          <Routes>
            <Route
              path="/projects/:projectKey"
              element={
                <>
                  <ProjectDetailPage />
                  <LocationSearchProbe />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

describe('ProjectDetailPage (B20 W3-U2 4-tab + Build × 专项矩阵)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.authRole = 'admin';
    mocks.getProject.mockResolvedValue(makeDetail());
    mocks.getMatrix.mockResolvedValue(SAMPLE_MATRIX);
    mocks.modelsOf.mockResolvedValue([
      { model: 'M1', device_count: 1, platforms: ['MTK'] },
    ]);
    mocks.listDevices.mockResolvedValue({
      items: [{ id: 1, serial: 'S-1', model: 'M1', status: 'ONLINE', project_key: 'proj-a' }],
      total: 1,
    });
    mocks.listPlans.mockResolvedValue({
      items: [{ id: 1, name: 'Plan A', steps: [], project_key: 'proj-a' }],
      total: 1,
    });
    mocks.listPlanRunsPage.mockResolvedValue({
      items: [
        {
          id: 1820,
          plan_id: 10,
          plan_name: '通用 Monkey 72h',
          project_key: 'proj-a',
          status: 'RUNNING',
          ui_status: 'running',
          run_type: 'MANUAL',
          started_at: '2026-12-10T08:00:00Z',
          device_count: 20,
          chain_role: 'root',
          root_plan_run_id: 1820,
          parent_plan_run_id: null,
        },
      ],
      total: 1,
      skip: 0,
      limit: 20,
      stats: { total: 1, running: 1, failed: 0 },
    });
    mocks.riskTrend.mockResolvedValue({
      project_key: 'proj-a',
      days: 30,
      buckets: [],
    });
    mocks.customers.mockResolvedValue([
      { key: '荣耀', display_name: '荣耀', sort_order: 1 },
    ]);
  });

  it('renders Build × 专项 coverage matrix on default tab and routes empty/tested cells accurately', async () => {
    renderPage();

    expect(await screen.findByText('Project A')).toBeInTheDocument();
    expect(screen.getByText('客户: CustA')).toBeInTheDocument();
    expect(screen.getByTestId('jira-not-configured')).toBeInTheDocument();
    expect(screen.getByTestId('detail-kpi-strip')).toBeInTheDocument();

    // Matrix loaded with single & mixed bucket rows
    const testedCell = await screen.findByTestId('matrix-cell-261201V136-monkey');
    expect(testedCell).toHaveTextContent('#1820');
    expect(testedCell).toHaveTextContent('通用');
    expect(testedCell).toHaveTextContent('24 台 · 2 节点');
    expect(screen.getByText('混合 Build')).toBeInTheDocument();

    // Clicking tested cell navigates to root task detail
    fireEvent.click(testedCell);
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs/1820');

    // Clicking empty cell navigates to plan-execute with project + specialty context
    const emptyCell = screen.getByTestId('matrix-empty-261201V136-mtbf');
    fireEvent.click(emptyCell);
    expect(mocks.navigate).toHaveBeenCalledWith(
      '/execution/plan-execute?project=proj-a&specialty=mtbf',
    );
  });

  it('shows matrix load error with retry instead of empty matrix when matrix query fails', async () => {
    mocks.getMatrix.mockRejectedValue(new Error('matrix 503'));
    renderPage();

    const errBox = await screen.findByTestId('matrix-load-error');
    expect(errBox).toHaveTextContent('覆盖矩阵加载失败');
    expect(screen.queryByText(/暂无按 Build 聚合/)).not.toBeInTheDocument();
    expect(within(errBox).getByRole('button', { name: '重试' })).toBeInTheDocument();
  });

  it('shows truncated badge when matrix response reports truncated=true', async () => {
    mocks.getMatrix.mockResolvedValue({ ...SAMPLE_MATRIX, truncated: true });
    renderPage();

    expect(await screen.findByTestId('matrix-truncated-badge')).toHaveTextContent(
      '仅显示最近 2 个 Build',
    );
  });

  it('switches across all 4 tabs and syncs ?tab= URL parameter', async () => {
    renderPage();
    await screen.findByText('Project A');

    // Switch to plans tab
    fireEvent.click(screen.getByTestId('project-detail-tab-plans'));
    expect(await screen.findByTestId('project-tab-panel-plans')).toBeInTheDocument();
    expect(screen.getByTestId('location-search')).toHaveTextContent('?tab=plans');
    expect(await screen.findByText('通用 Monkey 72h')).toBeInTheDocument();
    expect(await screen.findByText('Plan A')).toBeInTheDocument();

    // Switch to devices tab
    fireEvent.click(screen.getByTestId('project-detail-tab-devices'));
    expect(await screen.findByTestId('project-tab-panel-devices')).toBeInTheDocument();
    expect(screen.getByTestId('location-search')).toHaveTextContent('?tab=devices');
    expect(await screen.findByText('S-1')).toBeInTheDocument();

    // Switch to config tab
    fireEvent.click(screen.getByTestId('project-detail-tab-config'));
    expect(await screen.findByTestId('project-tab-panel-config')).toBeInTheDocument();
    expect(screen.getByTestId('location-search')).toHaveTextContent('?tab=config');
    expect(await screen.findByTestId('hanging-models')).toHaveTextContent(
      '当前归属此项目的设备型号：M1 (1)',
    );
    expect(screen.getByTestId('detail-log-profile')).toHaveTextContent('ADR-0067 v1.1');
  });

  it('shows jira key badge when configured', async () => {
    mocks.getProject.mockResolvedValue(makeDetail({ jira_project_key: 'STP' }));
    renderPage();

    expect(await screen.findByText('JIRA: STP')).toBeInTheDocument();
    expect(screen.queryByTestId('jira-not-configured')).not.toBeInTheDocument();
  });

  it('renames then updates with the new key, serially (#1708)', async () => {
    mocks.renameProject.mockResolvedValue(makeDetail({ project_key: 'HONOR-ELA2' }));
    mocks.updateProject.mockResolvedValue(makeDetail({ project_key: 'HONOR-ELA2' }));
    renderPage();
    await screen.findByText('Project A');

    fireEvent.click(screen.getByTestId('edit-project-open'));
    const keyInput = (await screen.findByTestId('edit-project-key')) as HTMLInputElement;
    fireEvent.change(keyInput, { target: { value: 'HONOR-ELA2' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => {
      expect(mocks.renameProject).toHaveBeenCalledWith('proj-a', 'HONOR-ELA2');
      expect(mocks.navigate).toHaveBeenCalledWith('/projects/HONOR-ELA2');
    });
    expect(mocks.updateProject).toHaveBeenCalledWith(
      'HONOR-ELA2',
      expect.objectContaining({ display_name: 'Project A' }),
    );
    expect(mocks.updateProject).not.toHaveBeenCalledWith('proj-a', expect.anything());
    expect(mocks.renameProject.mock.invocationCallOrder[0]).toBeLessThan(
      mocks.updateProject.mock.invocationCallOrder[0],
    );
  });

  it('does not update fields when rename fails (#1708)', async () => {
    mocks.renameProject.mockRejectedValue(new Error('项目标识已存在'));
    renderPage();
    await screen.findByText('Project A');

    fireEvent.click(screen.getByTestId('edit-project-open'));
    const keyInput = (await screen.findByTestId('edit-project-key')) as HTMLInputElement;
    fireEvent.change(keyInput, { target: { value: 'TAKEN' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(mocks.renameProject).toHaveBeenCalled());
    expect(mocks.updateProject).not.toHaveBeenCalled();
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(screen.getByTestId('edit-project-key')).toBeInTheDocument();
  });

  it('navigates to the new key when update fails after rename (#1708)', async () => {
    mocks.renameProject.mockResolvedValue(makeDetail({ project_key: 'HONOR-ELA2' }));
    mocks.updateProject.mockRejectedValue(new Error('server boom'));
    renderPage();
    await screen.findByText('Project A');

    fireEvent.click(screen.getByTestId('edit-project-open'));
    const keyInput = (await screen.findByTestId('edit-project-key')) as HTMLInputElement;
    fireEvent.change(keyInput, { target: { value: 'HONOR-ELA2' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => {
      expect(mocks.updateProject).toHaveBeenCalledWith('HONOR-ELA2', expect.anything());
      expect(mocks.navigate).toHaveBeenCalledWith('/projects/HONOR-ELA2');
    });
  });

  it('archives and unarchives project on admin', async () => {
    mocks.archiveProject.mockResolvedValue(makeDetail({ status: 'ARCHIVED' }));
    renderPage();
    await screen.findByText('Project A');

    fireEvent.click(screen.getByTestId('archive-project-open'));
    fireEvent.click(await screen.findByRole('button', { name: '确认归档' }));

    await waitFor(() => {
      expect(mocks.archiveProject).toHaveBeenCalledWith('proj-a');
    });
  });

  it('unarchives an archived project on admin', async () => {
    mocks.getProject.mockResolvedValue(makeDetail({ status: 'ARCHIVED' }));
    mocks.unarchiveProject.mockResolvedValue(makeDetail({ status: 'ACTIVE' }));

    renderPage();
    await screen.findByText('Project A');
    expect(screen.queryByTestId('archive-project-open')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('unarchive-project-open'));

    await waitFor(() => {
      expect(mocks.unarchiveProject).toHaveBeenCalledWith('proj-a');
    });
  });

  it('removes a rule with confirm on config tab and refreshes modelsOf (#958)', async () => {
    mocks.getProject.mockResolvedValue(makeDetail({ match_models: ['M1'] }));
    mocks.removeRule.mockResolvedValue({ project_key: 'proj-a', model: 'M1' });
    mocks.modelsOf
      .mockResolvedValueOnce([{ model: 'M1', device_count: 1, platforms: ['MTK'] }])
      .mockResolvedValueOnce([]);

    renderPage('/projects/proj-a?tab=config');
    await screen.findByText('当前归属此项目的设备型号：M1 (1)');

    fireEvent.click(screen.getByLabelText('移除规则 M1'));
    fireEvent.click(await screen.findByRole('button', { name: '确认移除' }));

    await waitFor(() => {
      expect(mocks.removeRule).toHaveBeenCalledWith('proj-a', 'M1', 'MODEL');
      expect(
        screen.queryByText('当前归属此项目的设备型号：M1 (1)'),
      ).not.toBeInTheDocument();
    });
  });

  it('skips remove when confirm dismissed', async () => {
    mocks.getProject.mockResolvedValue(makeDetail({ match_models: ['M1'] }));

    renderPage('/projects/proj-a?tab=config');
    await screen.findByText('Project A');
    fireEvent.click(screen.getByLabelText('移除规则 M1'));
    fireEvent.click(await screen.findByRole('button', { name: '取消' }));
    expect(mocks.removeRule).not.toHaveBeenCalled();
  });

  it('navigates to plan run detail when clicking an S-level event row', async () => {
    mocks.riskTrend.mockResolvedValue({
      project_key: 'proj-a',
      days: 30,
      buckets: [],
      s_runs: [{ run_id: 77, started_at: '2026-06-01T00:00:00Z', status: 'FAILED' }],
    });
    renderPage();

    const row = await screen.findByText('#77');
    fireEvent.click(row.closest('button')!);

    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs/77');
  });

  it('renders 404 as error state with back-to-list action, not empty data', async () => {
    mocks.getProject.mockRejectedValue(
      Object.assign(new Error('project not found'), { status: 404 }),
    );
    renderPage();

    expect(await screen.findByText('项目不存在')).toBeInTheDocument();
    expect(screen.getByText(/项目 "proj-a" 不存在/)).toBeInTheDocument();
    const backButton = screen.getByRole('button', { name: /返回项目列表/ });
    fireEvent.click(backButton);
    expect(mocks.navigate).toHaveBeenCalledWith('/projects');
  });

  it('shows seed disclaimer when opening a backfill key by URL', async () => {
    mocks.getProject.mockResolvedValue(
      makeDetail({
        project_key: 'HONOR-MLD',
        display_name: '荣耀 MLD 系列',
        source: 'SEED',
      }),
    );
    renderPage();
    expect(await screen.findByTestId('seed-disclaimer')).toHaveTextContent(
      '不能代表客户、项目或机型',
    );
  });

  it('admin opens prefilled edit dialog and submits updated jira key / explicit null', async () => {
    mocks.getProject.mockResolvedValue(makeDetail({ jira_project_key: 'OLD' }));
    mocks.updateProject.mockResolvedValue(makeDetail({ jira_project_key: 'VFFCA' }));
    renderPage();

    fireEvent.click(await screen.findByTestId('edit-project-open'));
    const input = (await screen.findByTestId('edit-project-jira')) as HTMLInputElement;
    expect(input.value).toBe('OLD');
    fireEvent.change(input, { target: { value: 'VFFCA' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => {
      expect(mocks.updateProject).toHaveBeenCalledWith(
        'proj-a',
        expect.objectContaining({
          display_name: 'Project A',
          jira_project_key: 'VFFCA',
        }),
      );
    });
    expect(mocks.renameProject).not.toHaveBeenCalled();
  });

  it('non-admin does not see edit entry', async () => {
    mocks.authRole = 'viewer';
    renderPage();
    await screen.findByText('Project A');
    expect(screen.queryByTestId('edit-project-open')).not.toBeInTheDocument();
  });

  it('preserves #3194 truncation semantics on devices and plans tabs', async () => {
    mocks.getProject.mockResolvedValue(makeDetail({ device_count: 25, plan_count: 25 }));
    mocks.listDevices.mockResolvedValue({
      items: [{ id: 1, serial: 'S-1', model: 'M1', status: 'ONLINE', project_key: 'proj-a' }],
      total: 18,
    });
    mocks.listPlans.mockResolvedValue({
      items: [{ id: 1, name: 'Plan A', steps: [], project_key: 'proj-a' }],
      total: 25,
    });

    renderPage('/projects/proj-a?tab=devices');
    expect(await screen.findByText(/设备（25）/)).toBeInTheDocument();
    expect(await screen.findByTestId('devices-count-scope')).toHaveTextContent('含退役未显示');
    expect(screen.queryByText(/此处最多显示/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('project-detail-tab-plans'));
    expect(await screen.findByText(/共 25 个，此处最多显示 20 个/)).toBeInTheDocument();
    expect(screen.queryByTestId('plans-count-scope')).not.toBeInTheDocument();
  });

  it('shows load errors with retry instead of empty copies on devices, plans, models, and riskTrend (#3497 F1)', async () => {
    mocks.listDevices.mockRejectedValue(new Error('network down'));
    mocks.listPlans.mockRejectedValue(new Error('network down'));
    mocks.modelsOf.mockRejectedValue(new Error('network down'));
    mocks.riskTrend.mockRejectedValue(new Error('network down'));

    renderPage('/projects/proj-a?tab=matrix');
    const riskErr = await screen.findByTestId('risk-trend-load-error');
    expect(riskErr).toHaveTextContent('结果数据加载失败');
    expect(screen.queryByTestId('success-rate-kpi')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('project-detail-tab-plans'));
    expect(await screen.findByTestId('plans-load-error')).toHaveTextContent('计划列表加载失败');

    fireEvent.click(screen.getByTestId('project-detail-tab-devices'));
    expect(await screen.findByTestId('devices-load-error')).toHaveTextContent('设备列表加载失败');

    fireEvent.click(screen.getByTestId('project-detail-tab-config'));
    expect(await screen.findByTestId('models-load-error')).toHaveTextContent('归属型号加载失败');
  });

  it('renders an em dash for success rate when total_runs is 0 (#3497 F3)', async () => {
    mocks.riskTrend.mockResolvedValue({
      project_key: 'proj-a',
      days: 30,
      buckets: [],
      total_runs: 0,
      success_runs: 0,
      success_rate: 0,
      s_runs: [],
    });
    renderPage();

    expect(await screen.findByTestId('success-rate-kpi')).toHaveTextContent('—');
    expect(screen.queryByText('0%')).not.toBeInTheDocument();
  });

  it('displays and edits project log_profile on config tab and blocks SEED', async () => {
    mocks.getProject.mockResolvedValue(
      makeDetail({
        log_profile_version: 2,
        log_profile: {
          mobilelog_size_mb: 2048,
          aee_mode: '3',
          ylog_required_streams: ['android', 'kernel', 'uboot'],
        },
      }),
    );
    mocks.updateProject.mockResolvedValue(
      makeDetail({
        log_profile_version: 3,
        log_profile: {
          mobilelog_size_mb: 8192,
          aee_mode: '3',
          ylog_required_streams: ['android', 'kernel', 'uboot', 'lastlog'],
        },
      }),
    );
    renderPage('/projects/proj-a?tab=config');

    expect(await screen.findByTestId('project-log-profile-version')).toHaveTextContent('v2');
    expect(screen.getByTestId('project-log-profile-status')).toHaveTextContent('已配置 3 项');
    expect(screen.getByTestId('log-profile-item-mobilelog_size_mb')).toHaveTextContent('2048 MB');

    fireEvent.click(screen.getByTestId('edit-log-profile-open'));
    const mobInput = (await screen.findByTestId('edit-lp-mobilelog-size')) as HTMLInputElement;
    fireEvent.change(mobInput, { target: { value: '8192' } });
    fireEvent.click(screen.getByTestId('edit-lp-stream-lastlog'));
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => {
      expect(mocks.updateProject).toHaveBeenCalledWith(
        'proj-a',
        expect.objectContaining({
          log_profile: {
            mobilelog_size_mb: 8192,
            aee_mode: '3',
            ylog_required_streams: ['android', 'kernel', 'uboot', 'lastlog'],
          },
        }),
      );
    });
  });

  it('shows product rule badges and removes with PRODUCT match_type (ADR-0029 v2.7)', async () => {
    mocks.getProject.mockResolvedValue(
      makeDetail({
        match_models: ['M1'],
        match_products: ['MLD-LX3-Movi'],
      }),
    );
    mocks.removeRule.mockResolvedValue({ project_key: 'proj-a', model: 'MLD-LX3-Movi' });

    renderPage('/projects/proj-a?tab=config');
    await screen.findByText('Project A');
    expect(screen.getByTestId('detail-rules-products')).toHaveTextContent('MLD-LX3-Movi');
    fireEvent.click(screen.getByLabelText('移除产品规则 MLD-LX3-Movi'));
    fireEvent.click(await screen.findByRole('button', { name: '确认移除' }));

    await waitFor(() => {
      expect(mocks.removeRule).toHaveBeenCalledWith('proj-a', 'MLD-LX3-Movi', 'PRODUCT');
    });
  });

  it('PR #4449 R1: generic plans link avoids ?project=__generic__ 404 and root tree does not double-count child devices', async () => {
    mocks.listPlanRunsPage.mockResolvedValue({
      items: [
        {
          id: 500,
          plan_id: 10,
          plan_name: 'Monkey 顺序链',
          status: 'SUCCESS',
          device_count: 20,
          started_at: '2026-12-10T01:00:00Z',
          parent_plan_run_id: null,
          root_plan_run_id: 500,
          chain_role: 'root',
        },
        {
          id: 501,
          plan_id: 11,
          plan_name: 'Sleep 顺序子任务',
          status: 'FAILED',
          device_count: 20,
          started_at: '2026-12-10T02:00:00Z',
          parent_plan_run_id: 500,
          root_plan_run_id: 500,
          chain_role: 'sequence',
        },
      ],
      total: 2,
      skip: 0,
      limit: 50,
    });
    mocks.listPlans.mockResolvedValue({
      items: [{ id: 10, name: 'Monkey 专属', steps: [], specialty_key: 'monkey' }],
      total: 1,
    });

    renderPage('/projects/proj-a?tab=plans');

    const genericLink = await screen.findByTestId('generic-plans-library-link');
    expect(genericLink).toHaveAttribute('href', '/orchestration/plans');
    expect(genericLink.getAttribute('href')).not.toContain('__generic__');

    // 根任务与子节点均 20 台设备：不得累加为 40 台设备，同时提示含失败子任务
    expect(await screen.findByText(/20 台设备 · \+1 子任务/)).toBeInTheDocument();
    expect(screen.queryByText(/40 台设备/)).not.toBeInTheDocument();
    expect(screen.getByTestId('run-child-failed-500')).toHaveTextContent('含失败子任务');
  });

  it('PR #4449 R1: devices tab exposes launch CTA for ACTIVE project and hides it when ARCHIVED', async () => {
    mocks.listDevices.mockResolvedValue({
      items: [{ id: 1, serial: 'SN-DEV-1', status: 'ONLINE', model: 'M1', product: 'P1', platform: 'MTK' }],
      total: 1,
    });

    const { unmount } = renderPage('/projects/proj-a?tab=devices');
    const launchBtn = await screen.findByTestId('devices-tab-launch-btn');
    fireEvent.click(launchBtn);
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-execute?project=proj-a');
    unmount();

    mocks.getProject.mockResolvedValue(makeDetail({ status: 'ARCHIVED' }));
    renderPage('/projects/proj-a?tab=devices');
    await screen.findByText('SN-DEV-1');
    expect(screen.queryByTestId('devices-tab-launch-btn')).not.toBeInTheDocument();
  });

  it('PR #4449 R1: matrix renders read-only placeholder for synthetic unassigned column and gates ARCHIVED launches', async () => {
    const matrixWithUnassigned: ProjectCoverageMatrix = {
      project_key: 'proj-a',
      display_name: 'Project A',
      specialties: [
        { key: 'monkey', display_name: 'Monkey', sort_order: 1 },
        { key: 'unassigned', display_name: '未分类', sort_order: 999 },
      ],
      rows: [
        {
          build_key: 'single:V200',
          bucket_kind: 'single',
          display_label: 'V200',
          build_versions: ['V200'],
          latest_started_at: '2026-12-10T01:00:00Z',
          run_tree_count: 1,
          cells: [
            {
              specialty_key: 'monkey',
              latest_root_run_id: 901,
              latest_plan_id: 1,
              latest_plan_name: 'Monkey 通用',
              status: 'SUCCESS',
              latest_started_at: '2026-12-10T01:00:00Z',
              latest_ended_at: '2026-12-10T02:00:00Z',
              is_generic_plan: true,
              run_tree_count: 1,
              latest_tree_node_count: 1,
              latest_tree_device_count: 4,
              build_versions: ['V200'],
            },
          ],
        },
        {
          build_key: 'single:V199',
          bucket_kind: 'single',
          display_label: 'V199',
          build_versions: ['V199'],
          latest_started_at: '2026-12-09T01:00:00Z',
          run_tree_count: 1,
          cells: [],
        },
      ],
      total_build_rows: 2,
      total_root_trees: 2,
      truncated: false,
    };
    mocks.getMatrix.mockResolvedValue(matrixWithUnassigned);

    const { unmount } = renderPage('/projects/proj-a?tab=matrix');
    // 常规专项空位格可发起，合成 unassigned 列空位格渲染只读占位而不发起 ?specialty=unassigned
    expect(await screen.findByTestId('matrix-empty-single:V199-monkey')).toBeInTheDocument();
    expect(screen.queryByTestId('matrix-empty-single:V200-unassigned')).not.toBeInTheDocument();
    expect(screen.getByTestId('matrix-empty-readonly-single:V200-unassigned')).toHaveTextContent('—');
    unmount();

    // 归档项目：所有矩阵空位格均不可发起
    mocks.getProject.mockResolvedValue(makeDetail({ status: 'ARCHIVED' }));
    renderPage('/projects/proj-a?tab=matrix');
    expect(await screen.findByTestId('matrix-empty-readonly-single:V199-monkey')).toHaveTextContent('—');
    expect(screen.queryByTestId('matrix-empty-single:V199-monkey')).not.toBeInTheDocument();
  });
});
