import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { ConfirmProvider } from '@/hooks/useConfirm';
import ProjectsPage from './ProjectsPage';

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  listProjects: vi.fn(),
  getProject: vi.fn(),
  inventoryModels: vi.fn(),
  inventorySummary: vi.fn(),
  createProject: vi.fn(),
  mapPreview: vi.fn(),
  mapApply: vi.fn(),
  listSeed: vi.fn(),
  promoteSeed: vi.fn(),
  archiveSeed: vi.fn(),
  customers: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
  authRole: 'admin' as string,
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
  useToast: () => mocks.toast,
}));

vi.mock('@/utils/api', () => ({
  api: {
    projects: {
      list: mocks.listProjects,
      get: mocks.getProject,
      inventoryModels: mocks.inventoryModels,
      inventorySummary: mocks.inventorySummary,
      create: mocks.createProject,
      mapPreview: mocks.mapPreview,
      mapApply: mocks.mapApply,
      listSeed: mocks.listSeed,
      promoteSeed: mocks.promoteSeed,
      archive: mocks.archiveSeed,
      customers: mocks.customers,
    },
  },
  toApiError: (error: unknown) => ({
    message: error instanceof Error ? error.message : '请求失败',
  }),
}));

function LocationSearchProbe() {
  const location = useLocation();
  return <span data-testid="location-search">{location.search}</span>;
}

function makeProject(overrides: Record<string, unknown> = {}) {
  return {
    project_key: 'HONOR-CAMERA',
    display_name: '荣耀相机',
    jira_project_key: null,
    product_line: 'Sonic',
    customer: 'CustA',
    platforms: ['MTK'],
    form_factor: 'PHONE',
    status: 'ACTIVE',
    source: 'USER',
    match_models: ['MLD_LX2'],
    created_at: '2026-08-01T00:00:00Z',
    updated_at: '2026-08-01T00:00:00Z',
    device_count: 3,
    running_run_count: 1,
    ...overrides,
  };
}

function makeInventoryRow(overrides: Record<string, unknown> = {}) {
  return {
    model: 'MLD_LX2',
    device_count: 2,
    platforms: ['MTK'],
    mapped_project_keys: [],
    unassigned_device_count: 2,
    ...overrides,
  };
}

const emptySummary = {
  total_devices: 0,
  user_mapped_devices: 0,
  distinct_models: 0,
  unmapped_models: [],
  unassigned_devices: 0,
};

function renderPage(initialEntry = '/projects') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ConfirmProvider>
        <MemoryRouter initialEntries={[initialEntry]}>
          <ProjectsPage />
          <LocationSearchProbe />
        </MemoryRouter>
      </ConfirmProvider>
    </QueryClientProvider>,
  );
}

describe('ProjectsPage (B20 W3-U2 2-tab 项目管理)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.authRole = 'admin';
    mocks.listProjects.mockResolvedValue([
      makeProject(),
      makeProject({
        project_key: 'ODM-TABLET',
        display_name: 'ODM 平板',
        customer: 'CustB',
        platforms: ['QCOM'],
        match_models: [],
        device_count: 0,
        running_run_count: 0,
      }),
    ]);
    mocks.inventoryModels.mockResolvedValue([]);
    mocks.inventorySummary.mockResolvedValue(emptySummary);
    mocks.listSeed.mockResolvedValue([]);
    mocks.customers.mockResolvedValue([
      { key: '荣耀', display_name: '荣耀', sort_order: 1 },
    ]);
  });

  it('renders project cards with facet badges, 2 tabs, and quick launch button', async () => {
    const user = userEvent.setup();
    renderPage();

    expect(await screen.findByText('荣耀相机')).toBeInTheDocument();
    expect(screen.getByText('HONOR-CAMERA')).toBeInTheDocument();
    expect(screen.getByText('客户: CustA')).toBeInTheDocument();
    expect(screen.getByText('平台: MTK')).toBeInTheDocument();
    const cardA = screen.getByText('荣耀相机').closest('[data-testid="project-card"]');
    expect(within(cardA as HTMLElement).getByText('3')).toBeInTheDocument();
    expect(within(cardA as HTMLElement).getByText('台设备')).toBeInTheDocument();
    expect(screen.getByText('ODM 平板')).toBeInTheDocument();
    expect(screen.getByTestId('kpi-strip')).toBeInTheDocument();
    expect(screen.getByTestId('project-avatar-HONOR-CAMERA')).toHaveTextContent('荣');
    // Default tab is projects; models panel is hidden until switched
    expect(screen.getByTestId('projects-list-panel')).toBeInTheDocument();
    expect(screen.queryByTestId('projects-models-panel')).not.toBeInTheDocument();

    // Quick launch navigates directly to plan-execute without triggering card detail nav
    await user.click(screen.getByTestId('project-quick-launch-HONOR-CAMERA'));
    expect(mocks.navigate).toHaveBeenCalledWith(
      '/execution/plan-execute?project=HONOR-CAMERA',
    );
  });

  it('switches between 项目列表 and 机型归属管理 tabs and persists ?tab=models in URL', async () => {
    const user = userEvent.setup();
    mocks.inventorySummary.mockResolvedValue({
      ...emptySummary,
      unassigned_devices: 5,
    });
    renderPage();

    await screen.findByText('荣耀相机');
    await user.click(screen.getByTestId('projects-tab-models'));

    expect(await screen.findByTestId('projects-models-panel')).toBeInTheDocument();
    expect(screen.getByTestId('location-search')).toHaveTextContent('?tab=models');
    expect(screen.queryByTestId('projects-list-panel')).not.toBeInTheDocument();

    await user.click(screen.getByTestId('projects-tab-list'));
    expect(await screen.findByTestId('projects-list-panel')).toBeInTheDocument();
    expect(screen.getByTestId('location-search')).toHaveTextContent('');
  });

  it('filters cards by facet selection', async () => {
    const user = userEvent.setup();
    renderPage();

    await screen.findByText('荣耀相机');
    await user.click(screen.getByTestId('facet-customer-CustA'));

    await waitFor(() => {
      expect(screen.getByText('荣耀相机')).toBeInTheDocument();
      expect(screen.queryByText('ODM 平板')).not.toBeInTheDocument();
    });
  });

  it('navigates to detail page on card click', async () => {
    const user = userEvent.setup();
    renderPage();

    await screen.findByText('荣耀相机');
    await user.click(screen.getByText('荣耀相机').closest('[data-testid="project-card"]')!);

    expect(mocks.navigate).toHaveBeenCalledWith('/projects/HONOR-CAMERA', {
      state: { from: '/projects' },
    });
    expect(screen.queryByTestId('project-detail-sheet')).not.toBeInTheDocument();
  });

  it('shows empty state when no projects exist', async () => {
    mocks.listProjects.mockResolvedValue([]);
    renderPage();

    expect(await screen.findByText('暂无项目')).toBeInTheDocument();
    expect(screen.getByTestId('create-project-open')).toBeInTheDocument();
  });

  it('shows no-match state when facet filters out everything', async () => {
    const user = userEvent.setup();
    renderPage();

    await screen.findByText('荣耀相机');
    await user.click(screen.getByTestId('facet-customer-CustA'));
    await user.click(screen.getByTestId('facet-platforms-QCOM'));

    expect(await screen.findByText('没有匹配的项目')).toBeInTheDocument();
  });

  it('shows fleet mapping as unmapped on 机型归属管理 tab until a user project is attached', async () => {
    mocks.inventoryModels.mockResolvedValue([
      makeInventoryRow({ model: 'MLD_LX2', device_count: 260 }),
      makeInventoryRow({
        model: 'MYSTERY_X',
        device_count: 1,
        mapped_project_keys: ['HONOR-CAMERA'],
        unassigned_device_count: 0,
      }),
    ]);

    renderPage('/projects?tab=models');

    expect(await screen.findByText('MLD_LX2')).toBeInTheDocument();
    expect(screen.getByTestId('mapping-pending')).toHaveTextContent('未映射');
    expect(screen.getByText('HONOR-CAMERA')).toBeInTheDocument();
    expect(screen.queryByText('待手动填写')).not.toBeInTheDocument();
    expect(screen.queryByText('系统回填标签（非正式编组）')).not.toBeInTheDocument();
  });

  it('filters fleet table to unmapped models only', async () => {
    const user = userEvent.setup();
    mocks.inventoryModels.mockResolvedValue([
      makeInventoryRow(),
      makeInventoryRow({
        model: 'MYSTERY_X',
        device_count: 1,
        mapped_project_keys: ['HONOR-CAMERA'],
        unassigned_device_count: 0,
      }),
    ]);

    renderPage('/projects?tab=models');
    expect(await screen.findByText('MLD_LX2')).toBeInTheDocument();

    await user.click(screen.getByTestId('inventory-unmapped-only'));

    expect(screen.getByText('MLD_LX2')).toBeInTheDocument();
    expect(screen.queryByText('MYSTERY_X')).not.toBeInTheDocument();
  });

  it('creates a project from the admin dialog', async () => {
    const user = userEvent.setup();
    mocks.createProject.mockResolvedValue(makeProject());
    renderPage();

    await user.click(await screen.findByTestId('create-project-open'));
    await user.type(screen.getByTestId('create-project-key'), 'HONOR-CAMERA');
    await user.type(screen.getByTestId('create-project-name'), '荣耀相机');
    const customerInput = screen.getByTestId('create-project-customer');
    expect(customerInput).toHaveAttribute('list', 'create-project-customer-options');
    await waitFor(() => {
      const option = document.querySelector(
        '#create-project-customer-options option',
      );
      expect(option?.getAttribute('value')).toBe('荣耀');
    });
    await user.click(screen.getByTestId('create-project-confirm'));

    await waitFor(() => {
      expect(mocks.createProject).toHaveBeenCalledWith({
        project_key: 'HONOR-CAMERA',
        display_name: '荣耀相机',
        customer: null,
        jira_project_key: null,
      });
    });
  });

  it('previews and applies model mapping on models tab', async () => {
    const user = userEvent.setup();
    mocks.inventoryModels.mockResolvedValue([makeInventoryRow()]);
    mocks.mapPreview.mockResolvedValue({
      target_project_key: 'HONOR-CAMERA',
      models: ['MLD_LX2'],
      will_assign: 2,
      already_in_target: 0,
      conflicts: [],
      unknown_models: [],
    });
    mocks.mapApply.mockResolvedValue({
      target_project_key: 'HONOR-CAMERA',
      models: ['MLD_LX2'],
      will_assign: 2,
      already_in_target: 0,
      conflicts: [],
      unknown_models: [],
    });

    renderPage('/projects?tab=models');
    expect(await screen.findByText('MLD_LX2')).toBeInTheDocument();
    await user.click(screen.getByTestId('inventory-model-check'));
    await user.click(screen.getByTestId('map-models-open'));
    await user.click(screen.getByTestId('map-preview-btn'));
    expect(await screen.findByTestId('map-preview')).toHaveTextContent('将归入 2 台');
    expect(screen.getByTestId('map-preview')).toHaveTextContent('不视为冲突');
    await user.click(screen.getByTestId('map-apply-btn'));
    await waitFor(() => {
      expect(mocks.mapApply).toHaveBeenCalledWith('HONOR-CAMERA', ['MLD_LX2'], false, 'MODEL');
    });
  });

  it('warns when preview reports models unseen in fleet (#376)', async () => {
    const user = userEvent.setup();
    mocks.inventoryModels.mockResolvedValue([makeInventoryRow()]);
    mocks.mapPreview.mockResolvedValue({
      target_project_key: 'HONOR-CAMERA',
      models: ['MLD_LX2', 'GHOST_MODEL'],
      will_assign: 0,
      already_in_target: 0,
      conflicts: [],
      unknown_models: ['GHOST_MODEL'],
    });

    renderPage('/projects?tab=models');
    expect(await screen.findByText('MLD_LX2')).toBeInTheDocument();
    await user.click(screen.getByTestId('inventory-model-check'));
    await user.click(screen.getByTestId('map-models-open'));
    await user.click(screen.getByTestId('map-preview-btn'));
    expect(await screen.findByTestId('map-unknown-models')).toHaveTextContent('GHOST_MODEL');
    expect(screen.getByTestId('map-unknown-models')).toHaveTextContent('match_models');
  });

  it('keeps apply disabled when preview reports conflicts', async () => {
    const user = userEvent.setup();
    mocks.inventoryModels.mockResolvedValue([makeInventoryRow()]);
    mocks.mapPreview.mockResolvedValue({
      target_project_key: 'HONOR-CAMERA',
      models: ['MLD_LX2'],
      will_assign: 1,
      already_in_target: 0,
      conflicts: [
        {
          device_id: 9,
          serial: 's-conflict',
          model: 'MLD_LX2',
          from_project_key: 'ODM-TABLET',
        },
      ],
      unknown_models: [],
    });

    renderPage('/projects?tab=models');
    expect(await screen.findByText('MLD_LX2')).toBeInTheDocument();
    await user.click(screen.getByTestId('inventory-model-check'));
    await user.click(screen.getByTestId('map-models-open'));
    await user.click(screen.getByTestId('map-preview-btn'));
    expect(await screen.findByTestId('map-preview')).toHaveTextContent('冲突 1 台');
    expect(screen.getByTestId('map-apply-btn')).toBeDisabled();
    expect(mocks.mapApply).not.toHaveBeenCalled();
  });

  it('hides admin actions for non-admin users', async () => {
    mocks.authRole = 'user';
    renderPage('/projects?tab=models');
    expect(await screen.findByTestId('inventory-section')).toBeInTheDocument();
    expect(screen.queryByTestId('create-project-open')).not.toBeInTheDocument();
    expect(screen.queryByTestId('map-models-open')).not.toBeInTheDocument();
  });

  it('renders seed queue on models tab and promotes on confirm', async () => {
    const user = userEvent.setup();
    mocks.listSeed.mockResolvedValue([
      {
        project_key: 'HONOR-ELA',
        display_name: '荣耀 ELA',
        status: 'ACTIVE',
        source: 'SEED',
        match_models: [],
        device_count: 20,
        running_run_count: 0,
      },
      {
        project_key: 'LEGACY',
        display_name: 'Legacy',
        status: 'ACTIVE',
        source: 'SEED',
        match_models: [],
        device_count: 6,
        running_run_count: 0,
      },
    ]);
    mocks.promoteSeed.mockResolvedValue({
      project_key: 'HONOR-ELA',
      display_name: '荣耀 ELA',
      source: 'USER',
      match_models: ['MLD_LX2'],
      device_count: 20,
      running_run_count: 0,
    });
    renderPage('/projects?tab=models');
    expect(await screen.findByTestId('seed-queue')).toBeInTheDocument();
    expect(screen.getByText('荣耀 ELA')).toBeInTheDocument();
    expect(screen.getByText('20 台设备')).toBeInTheDocument();
    expect(screen.queryByTestId('seed-promote-LEGACY')).not.toBeInTheDocument();
    expect(screen.getByTestId('seed-abandon-HONOR-ELA')).toBeInTheDocument();
    expect(screen.getByTestId('seed-abandon-LEGACY')).toBeInTheDocument();

    await user.click(screen.getByTestId('seed-promote-HONOR-ELA'));
    await user.click(await screen.findByRole('button', { name: '确认转正' }));
    await waitFor(() => expect(mocks.promoteSeed).toHaveBeenCalledWith('HONOR-ELA'));
    await waitFor(() => expect(mocks.toast.success).toHaveBeenCalled());
  });

  it('skips promote when confirm is dismissed', async () => {
    const user = userEvent.setup();
    mocks.listSeed.mockResolvedValue([
      {
        project_key: 'HONOR-ELA',
        display_name: '荣耀 ELA',
        status: 'ACTIVE',
        source: 'SEED',
        match_models: [],
        device_count: 20,
        running_run_count: 0,
      },
    ]);

    renderPage('/projects?tab=models');
    await screen.findByTestId('seed-queue');
    await user.click(screen.getByTestId('seed-promote-HONOR-ELA'));
    await user.click(await screen.findByRole('button', { name: '取消' }));
    expect(mocks.promoteSeed).not.toHaveBeenCalled();
  });

  it('abandons a seed label with confirm on admin', async () => {
    const user = userEvent.setup();
    mocks.listSeed.mockResolvedValue([
      {
        project_key: 'HONOR-ELA',
        display_name: '荣耀 ELA',
        status: 'ACTIVE',
        source: 'SEED',
        match_models: [],
        device_count: 20,
        running_run_count: 0,
      },
    ]);
    mocks.archiveSeed.mockResolvedValue({
      project_key: 'HONOR-ELA',
      display_name: '荣耀 ELA',
      status: 'ARCHIVED',
      source: 'SEED',
      match_models: [],
      device_count: 20,
      running_run_count: 0,
    });

    renderPage('/projects?tab=models');
    await screen.findByTestId('seed-queue');
    await user.click(screen.getByTestId('seed-abandon-HONOR-ELA'));
    await user.click(await screen.findByRole('button', { name: '确认放弃' }));

    await waitFor(() => expect(mocks.archiveSeed).toHaveBeenCalledWith('HONOR-ELA'));
    await waitFor(() => expect(mocks.toast.success).toHaveBeenCalled());
  });

  it('maps product rules through the dialog (ADR-0029 v2.7)', async () => {
    const user = userEvent.setup();
    mocks.inventoryModels.mockResolvedValue([makeInventoryRow()]);
    const previewResult = {
      target_project_key: 'HONOR-CAMERA',
      models: ['MLD-LX3-Movi'],
      will_assign: 1,
      already_in_target: 0,
      conflicts: [],
      unknown_models: [],
    };
    mocks.mapPreview.mockResolvedValue(previewResult);
    mocks.mapApply.mockResolvedValue(previewResult);

    renderPage('/projects?tab=models');
    await user.click(await screen.findByTestId('map-models-open'));
    await user.click(screen.getByTestId('map-match-type-product'));
    await user.type(screen.getByTestId('map-product-input'), 'MLD-LX3-Movi');
    await user.click(screen.getByTestId('map-preview-btn'));
    expect(await screen.findByTestId('map-preview')).toBeInTheDocument();
    await waitFor(() => {
      expect(mocks.mapPreview).toHaveBeenCalledWith(
        'HONOR-CAMERA',
        ['MLD-LX3-Movi'],
        false,
        'PRODUCT',
      );
    });
    await user.click(screen.getByTestId('map-apply-btn'));
    await waitFor(() => {
      expect(mocks.mapApply).toHaveBeenCalledWith(
        'HONOR-CAMERA',
        ['MLD-LX3-Movi'],
        false,
        'PRODUCT',
      );
    });
  });
});
