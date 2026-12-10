import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { ConfirmProvider } from '@/hooks/useConfirm';
import PlanListPage from './PlanListPage';

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  listPlans: vi.fn(),
  createPlan: vi.fn(),
  deletePlan: vi.fn(),
  listProjects: vi.fn(),
  listSpecialties: vi.fn(),
  listTemplates: vi.fn(),
  listSuites: vi.fn(),
}));

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock('@/hooks/useAuthSession', () => ({
  useAuthSession: () => ({ data: { role: 'admin' } }),
}));

vi.mock('@/utils/api', () => ({
  api: {
    plans: {
      // #3147：`GET /plans` 现在返回 {items,total,skip,limit}；本文件各处 fixture 仍按
      // 行数组书写，在这一层统一包成新契约（断言看的是行，不该被传输形状污染）。
      list: (async (...a: unknown[]) => {
        const rows = await mocks.listPlans(...a);
        return Array.isArray(rows) ? { items: rows, total: rows.length, skip: 0, limit: 50 } : rows;
      }) as unknown as typeof mocks.listPlans,
      create: mocks.createPlan,
      delete: mocks.deletePlan,
      listSpecialties: mocks.listSpecialties,
    },
    // ADR-0029：项目筛选下拉（ProjectFilterSelect）依赖
    projects: { list: mocks.listProjects },
    pipeline: { listTemplates: mocks.listTemplates },
    suites: { list: mocks.listSuites, create: vi.fn() },
  },
  toApiError: (error: unknown) => ({
    message: error instanceof Error ? error.message : '请求失败',
    status: undefined,
  }),
}));

vi.mock('@/hooks/useToast', () => ({
  useToast: () => ({
    success: vi.fn(),
    error: vi.fn(),
  }),
}));

function renderPage(initialEntry = '/orchestration/plans') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <QueryClientProvider client={queryClient}>
        <ConfirmProvider>
          <PlanListPage />
        </ConfirmProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe('PlanListPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listPlans.mockResolvedValue([]);
    mocks.deletePlan.mockResolvedValue({ deleted: 1 });
    mocks.listProjects.mockResolvedValue([]);
    mocks.listSpecialties.mockResolvedValue([
      { key: 'mtbf', display_name: 'MTBF', sort_order: 1 },
      { key: 'monkey', display_name: 'MONKEY', sort_order: 3 },
    ]);
    mocks.listTemplates.mockResolvedValue([]);
    mocks.listSuites.mockResolvedValue([]);
  });

  it('opens the new-plan editor without creating an empty Plan', async () => {
    renderPage();

    await screen.findByText('测试方案');
    const newPlanButtons = screen.getAllByRole('button', { name: /新建 Plan/ });
    fireEvent.click(newPlanButtons[0]);

    expect(mocks.navigate).toHaveBeenCalledWith('/orchestration/plans/new', {
      state: { from: '/orchestration/plans' },
    });
    await waitFor(() => expect(mocks.createPlan).not.toHaveBeenCalled());
  });

  it('renders query errors with a retry instead of an empty list', async () => {
    mocks.listPlans
      .mockRejectedValueOnce(new Error('database unavailable'))
      .mockResolvedValueOnce([]);

    renderPage();

    expect(await screen.findByText('加载 Plan 列表失败')).toBeInTheDocument();
    expect(screen.queryByText('还没有 Plan')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));

    await waitFor(() => expect(mocks.listPlans).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('还没有 Plan')).toBeInTheDocument();
  });

  it('filters the list by specialty via the specialty tabs (#448 / W2-U3)', async () => {
    mocks.listPlans.mockResolvedValue([
      { id: 1, name: 'MLD-MTBF', steps: [], created_at: '2026-08-26T00:00:00Z', updated_at: '2026-08-26T00:00:00Z', specialty_key: 'mtbf' },
      { id: 2, name: '裸 Plan', steps: [], created_at: '2026-08-26T00:00:00Z', updated_at: '2026-08-26T00:00:00Z', specialty_key: null },
    ]);

    renderPage();
    expect(await screen.findByText('MLD-MTBF')).toBeInTheDocument();
    // 初始不传 specialty_key（#3195：页大小 = 后端 `le` 上限 200）
    expect(mocks.listPlans).toHaveBeenLastCalledWith(0, 200, undefined, undefined);

    fireEvent.click(await screen.findByTestId('plan-specialty-tab-mtbf'));

    await waitFor(() =>
      expect(mocks.listPlans).toHaveBeenLastCalledWith(0, 200, undefined, 'mtbf'),
    );
  });

  // #3195（批次 B2 G3，#3497 §4）：带专项筛选后服务端 total 超一页时，翻页请求必须
  // 仍携带筛选参数——丢筛选参数的第二页会按「未过滤集偏移」取行，混入其他专项的计划。
  it('carries the specialty filter on every page when the filtered set spans multiple pages (#3195)', async () => {
    const rows = Array.from({ length: 260 }, (_, i) => ({
      id: i + 1,
      name: `PAGED-MTBF-${i}`,
      steps: [],
      specialty_key: 'mtbf',
      created_at: '2026-08-26T00:00:00Z',
      updated_at: '2026-08-26T00:00:00Z',
    }));
    mocks.listPlans.mockImplementation(async (skip = 0, limit = 50) => ({
      items: rows.slice(skip, skip + limit),
      total: rows.length,
      skip,
      limit,
    }));

    renderPage();
    await screen.findByText('PAGED-MTBF-0');

    fireEvent.click(await screen.findByTestId('plan-specialty-tab-mtbf'));

    // 筛选生效后的第二页：页大小 200 + 偏移 200 + 原样透传的 specialty_key
    await waitFor(() =>
      expect(mocks.listPlans).toHaveBeenLastCalledWith(200, 200, undefined, 'mtbf'),
    );
    expect(await screen.findByText('PAGED-MTBF-259')).toBeInTheDocument();
  });

  // #748：表格化（606b4350）丢掉了卡片态的「创建者」信息行，数据一直在 Plan.created_by。
  it('renders the plan creator restored from the card layout (#748)', async () => {
    mocks.listPlans.mockResolvedValue([
      { id: 1, name: 'MTBF-CREATOR', created_by: 'alice', steps: [],
        created_at: '2026-08-26T00:00:00Z', updated_at: '2026-08-26T00:00:00Z' },
      { id: 2, name: 'MTBF-ANON', steps: [],
        created_at: '2026-08-26T00:00:00Z', updated_at: '2026-08-26T00:00:00Z' },
    ]);

    renderPage();

    expect(await screen.findByText('MTBF-CREATOR')).toBeInTheDocument();
    expect(screen.getByText('创建者: alice')).toBeInTheDocument();
    // 无 created_by 的 Plan 不渲染占位行（全表仅 1 处「创建者:」）
    expect(screen.getAllByText(/创建者: /)).toHaveLength(1);
  });

  it('hydrates project, specialty and search filters from URL query params', async () => {
    mocks.listProjects.mockResolvedValue([
      { id: 1, key: 'V552AA', name: 'V552AA', status: 'ACTIVE', created_at: '', updated_at: '' },
    ]);
    mocks.listPlans.mockResolvedValue([
      {
        id: 1,
        name: 'MTBF-TARGET',
        steps: [],
        project_key: 'V552AA',
        specialty_key: 'mtbf',
        created_at: '2026-08-26T00:00:00Z',
        updated_at: '2026-08-26T00:00:00Z',
      },
      {
        id: 2,
        name: 'MTBF-OTHER',
        steps: [],
        project_key: 'V552AA',
        specialty_key: 'mtbf',
        created_at: '2026-08-26T00:00:00Z',
        updated_at: '2026-08-26T00:00:00Z',
      },
    ]);

    renderPage('/orchestration/plans?project=V552AA&specialty=mtbf&q=TARGET');

    expect(await screen.findByText('MTBF-TARGET')).toBeInTheDocument();
    expect(screen.queryByText('MTBF-OTHER')).not.toBeInTheDocument();
    expect(mocks.listPlans).toHaveBeenCalledWith(0, 200, 'V552AA', 'mtbf');
  });
});

describe('PlanListPage grouping', () => {
  it('groups plans by project key with group headers', async () => {
    mocks.listPlans.mockResolvedValue([
      { id: 1, name: 'MTBF-A', steps: [], project_key: 'V552AA', specialty_key: 'mtbf',
        created_at: '2026-08-26T00:00:00Z', updated_at: '2026-08-26T00:00:00Z' },
      { id: 2, name: 'MTBF-B', steps: [], project_key: 'V552AA', specialty_key: 'mtbf',
        created_at: '2026-08-26T00:00:00Z', updated_at: '2026-08-26T00:00:00Z' },
      { id: 3, name: 'Ops-C', steps: [], project_key: 'A57', specialty_key: 'ops',
        created_at: '2026-08-26T00:00:00Z', updated_at: '2026-08-26T00:00:00Z' },
    ]);
    renderPage();

    expect(await screen.findByText('MTBF-A')).toBeInTheDocument();
    // 二维分组：#448——两个组标题 + 组内计数
    const groupV = screen.getByTestId('plan-group-V552AA');
    expect(groupV).toHaveTextContent('V552AA（2）');
    expect(within(groupV).getByText('MTBF-A')).toBeInTheDocument();
    expect(within(groupV).getByText('MTBF-B')).toBeInTheDocument();
    const groupA = screen.getByTestId('plan-group-A57');
    expect(groupA).toHaveTextContent('A57（1）');
    expect(within(groupA).getByText('Ops-C')).toBeInTheDocument();
  });

  // #3195（批次 B2 G3，#3497 §4）：旧行为＝固定单页 `list(0, 100)` 把已取子集当全集——
  // total 越过页大小时尾部行静默消失、KPI 跟着少报（#3147 当时的解法是 KPI 单独读服务端
  // total）。修复＝按服务端 total 翻页取全量后，「已加载条数 ≡ 总数」由翻页本身保证。
  // 260 条 > 页大小 200：两页取全，第 260 条必须出现，KPI 报 260。
  it('fetches every page when the server total exceeds one page, rendering all rows', async () => {
    const rows = Array.from({ length: 260 }, (_, i) => ({
      id: i + 1,
      name: `PLAN-${i}`,
      steps: [],
      created_at: '2026-08-26T00:00:00Z',
      updated_at: '2026-08-26T00:00:00Z',
    }));
    mocks.listPlans.mockImplementation(async (skip = 0, limit = 50) => ({
      items: rows.slice(skip, skip + limit),
      total: rows.length,
      skip,
      limit,
    }));

    renderPage();

    expect(await screen.findByText('PLAN-0')).toBeInTheDocument();
    expect(screen.getByText('PLAN-259')).toBeInTheDocument();
    expect(mocks.listPlans).toHaveBeenCalledWith(0, 200, undefined, undefined);
    expect(mocks.listPlans).toHaveBeenCalledWith(200, 200, undefined, undefined);

    // label 与数值在卡片内是兄弟节点，定位到「Plan 总数」卡片断言（全无 project_key 时通用方案也为 260）
    const totalCard = screen.getByText('Plan 总数').closest('div.rounded-xl');
    expect(totalCard).not.toBeNull();
    expect(within(totalCard as HTMLElement).getByText('260')).toBeInTheDocument();
  });

  it('opens template picker dialog, filters by specialty, and navigates with ?template= (#4182)', async () => {
    mocks.listTemplates.mockResolvedValue([
      {
        name: 'monkey',
        display_name: 'Monkey 标准长稳',
        specialty_key: 'monkey',
        status: 'ready',
        requires_suite: false,
        description: 'Standard Monkey template',
        pipeline_def: { lifecycle: { init: [{ step_id: 'check_device', action: 'script:check_device', version: '1.0.2', params: {} }], teardown: [] } },
      },
      {
        name: 'mtbf',
        display_name: 'MTBF 稳定性',
        specialty_key: 'mtbf',
        status: 'ready',
        requires_suite: true,
        description: 'MTBF template',
        pipeline_def: { lifecycle: { init: [{ step_id: 'mtbf_setup', action: 'script:mtbf_setup', version: '1.4.2', params: {} }], teardown: [] } },
      },
    ]);

    renderPage();
    await screen.findByText('测试方案');

    fireEvent.click(screen.getByTestId('create-from-template-btn'));
    expect(await screen.findByTestId('template-card-monkey')).toBeInTheDocument();
    expect(screen.getByTestId('template-card-mtbf')).toBeInTheDocument();

    // 互斥筛选：切到 MTBF 后 Monkey 模板不出现，切回全部可恢复
    fireEvent.click(screen.getByTestId('template-filter-mtbf'));
    expect(screen.queryByTestId('template-card-monkey')).not.toBeInTheDocument();
    expect(screen.getByTestId('template-card-mtbf')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('template-filter-all'));
    expect(screen.getByTestId('template-card-monkey')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('template-card-monkey'));
    expect(mocks.navigate).toHaveBeenCalledWith('/orchestration/plans/new?template=monkey', {
      state: { from: '/orchestration/plans' },
    });
  });

  it('navigates to clone-to-draft route when clicking clone button on a plan row (#4182)', async () => {
    mocks.listPlans.mockResolvedValue([
      {
        id: 77,
        name: '线上 Monkey 计划',
        steps: [],
        specialty_key: 'monkey',
        created_at: '2026-08-26T00:00:00Z',
        updated_at: '2026-08-26T00:00:00Z',
      },
    ]);

    renderPage();
    await screen.findByText('线上 Monkey 计划');
    fireEvent.click(screen.getByRole('button', { name: '复制 线上 Monkey 计划 为草稿' }));
    expect(mocks.navigate).toHaveBeenCalledWith('/orchestration/plans/new?clone=77', {
      state: { from: '/orchestration/plans' },
    });
  });

  it('B19 W2-U1: ?specialty=mtbf&tab=suites 渲染内嵌用例套件并支持切回测试方案', async () => {
    mocks.listSuites.mockResolvedValue([
      {
        id: 7,
        name: 'mtbf_camera_suite',
        display_name: '相机套件',
        project_key: 'V552AA',
        case_count: 10,
        enabled_case_count: 10,
        is_active: true,
        export_stale: false,
        created_at: '2026-08-01T00:00:00Z',
        updated_at: '2026-08-01T00:00:00Z',
      },
    ]);
    mocks.listPlans.mockResolvedValue([
      {
        id: 11,
        name: 'MTBF-NIGHTLY',
        steps: [],
        specialty_key: 'mtbf',
        created_at: '2026-08-26T00:00:00Z',
        updated_at: '2026-08-26T00:00:00Z',
      },
    ]);

    renderPage('/orchestration/plans?specialty=mtbf&tab=suites');

    expect(await screen.findByTestId('embedded-test-suites')).toBeInTheDocument();
    expect(await screen.findByText('mtbf_camera_suite')).toBeInTheDocument();
    expect(mocks.listPlans).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('plan-list-tab-plans'));
    expect(await screen.findByText('MTBF-NIGHTLY')).toBeInTheDocument();
    expect(screen.queryByTestId('embedded-test-suites')).not.toBeInTheDocument();
  });

  it('B19 W2-U3: 展示 8 专项 Tab、专项契约摘要卡与基于默认模板新建入口', async () => {
    mocks.listSpecialties.mockResolvedValue([
      {
        key: 'monkey',
        display_name: 'MONKEY',
        sort_order: 3,
        contract: {
          offline_expected: false,
          default_abnormal_offline_seconds: 1800,
          requires_standard_presteps: true,
          default_template: 'monkey',
          standard_presteps: [
            {
              stage: 'init',
              script_name: 'check_device',
              recommended_min_version: '1.0.2',
              default_timeout_seconds: 180,
              default_retry: 1,
              default_params: {},
            },
            {
              stage: 'init',
              script_name: 'log_prepare',
              recommended_min_version: '1.2.0',
              default_timeout_seconds: 120,
              default_retry: 1,
              default_params: {},
            },
          ],
        },
      },
      {
        key: 'aging-ddr',
        display_name: 'Aging DDR',
        sort_order: 6,
        contract: {
          offline_expected: true,
          default_abnormal_offline_seconds: 0,
          requires_standard_presteps: true,
          default_template: 'aging_ddr',
          standard_presteps: [],
        },
      },
      {
        key: 'ops',
        display_name: '运维',
        sort_order: 10,
        contract: {
          offline_expected: false,
          default_abnormal_offline_seconds: 1800,
          requires_standard_presteps: false,
          default_template: null,
          standard_presteps: [],
        },
      },
    ]);
    mocks.listPlans.mockResolvedValue([]);

    renderPage('/orchestration/plans?specialty=monkey');

    const summary = await screen.findByTestId('plan-specialty-summary');
    expect(summary).toHaveTextContent('MONKEY');
    expect(summary).toHaveTextContent('异常离线默认阈值 30 分钟（1800s）');
    expect(summary).toHaveTextContent('check_device ≥1.0.2');
    expect(summary).toHaveTextContent('log_prepare ≥1.2.0');

    fireEvent.click(screen.getByTestId('specialty-default-template-btn'));
    expect(mocks.navigate).toHaveBeenCalledWith('/orchestration/plans/new?template=monkey', {
      state: { from: '/orchestration/plans?specialty=monkey' },
    });

    // 切到预期离线专项 aging-ddr，验证离线策略文案变化
    fireEvent.click(screen.getByTestId('plan-specialty-tab-aging-ddr'));
    await waitFor(() =>
      expect(screen.getByTestId('plan-specialty-summary')).toHaveTextContent('允许预期离线（重启 / 关机 / 刷机态不计异常离线）'),
    );

    // 切到 ops（无默认模板），不展示「基于默认模板新建」按钮
    fireEvent.click(screen.getByTestId('plan-specialty-tab-ops'));
    await waitFor(() =>
      expect(screen.getByTestId('plan-specialty-summary')).toHaveTextContent('无强制稳定性标准前置要求'),
    );
    expect(screen.queryByTestId('specialty-default-template-btn')).not.toBeInTheDocument();
  });

  it('B19 W2-U3: 区分通用方案与项目专属方案分层、支持范围切换并展示 contract_warnings 徽章', async () => {
    mocks.listPlans.mockResolvedValue([
      {
        id: 101,
        name: 'Monkey 通用基准',
        steps: [],
        project_key: null,
        specialty_key: 'monkey',
        contract_warnings: [
          {
            code: 'missing_standard_prestep',
            severity: 'warning',
            script_name: 'log_prepare',
            stage: 'init',
            recommended_min_version: '1.2.0',
            message: '建议在 init 阶段配置标准前置步骤 log_prepare',
          },
        ],
        created_at: '2026-08-26T00:00:00Z',
        updated_at: '2026-08-26T00:00:00Z',
      },
      {
        id: 102,
        name: 'P525 Monkey 专项',
        steps: [],
        project_key: 'P525',
        specialty_key: 'monkey',
        contract_warnings: [],
        created_at: '2026-08-26T00:00:00Z',
        updated_at: '2026-08-26T00:00:00Z',
      },
    ]);

    renderPage();

    const genericLayer = await screen.findByTestId('plan-layer-generic');
    expect(within(genericLayer).getByText('Monkey 通用基准')).toBeInTheDocument();
    expect(within(genericLayer).getByTestId('plan-warnings-badge-101')).toHaveTextContent('前置待补齐 (1)');

    const projectLayer = screen.getByTestId('plan-layer-project');
    expect(within(projectLayer).getByText('P525 Monkey 专项')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-warnings-badge-102')).not.toBeInTheDocument();

    // 切至「仅通用方案」
    fireEvent.click(screen.getByTestId('plan-scope-generic'));
    expect(screen.getByTestId('plan-layer-generic')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-layer-project')).not.toBeInTheDocument();

    // 切至「仅项目专属」
    fireEvent.click(screen.getByTestId('plan-scope-project'));
    expect(screen.queryByTestId('plan-layer-generic')).not.toBeInTheDocument();
    expect(screen.getByTestId('plan-layer-project')).toBeInTheDocument();
  });

  it('B19 W2-U3: 从 MTBF 用例套件切往其他专项时自动退出套件子页签', async () => {
    mocks.listSuites.mockResolvedValue([]);
    mocks.listPlans.mockResolvedValue([
      {
        id: 201,
        name: 'MONKEY-PLAN',
        steps: [],
        specialty_key: 'monkey',
        created_at: '2026-08-26T00:00:00Z',
        updated_at: '2026-08-26T00:00:00Z',
      },
    ]);

    renderPage('/orchestration/plans?specialty=mtbf&tab=suites');
    expect(await screen.findByTestId('embedded-test-suites')).toBeInTheDocument();

    fireEvent.click(await screen.findByTestId('plan-specialty-tab-monkey'));
    expect(await screen.findByText('MONKEY-PLAN')).toBeInTheDocument();
    expect(screen.queryByTestId('embedded-test-suites')).not.toBeInTheDocument();
  });
});
