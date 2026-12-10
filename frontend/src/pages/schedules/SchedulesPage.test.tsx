import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

const mocks = vi.hoisted(() => ({
  schedulesList: vi.fn(),
  plansList: vi.fn(),
  schedulesCreate: vi.fn(),
  schedulesUpdate: vi.fn(),
  schedulesToggle: vi.fn(),
  schedulesRunNow: vi.fn(),
  schedulesDelete: vi.fn(),
  confirm: vi.fn().mockResolvedValue(false),
}));

vi.mock('@/utils/api', () => ({
  api: {
    schedules: {
      list: (...a: unknown[]) => mocks.schedulesList(...a),
      create: (...a: unknown[]) => mocks.schedulesCreate(...a),
      update: (...a: unknown[]) => mocks.schedulesUpdate(...a),
      toggle: (...a: unknown[]) => mocks.schedulesToggle(...a),
      runNow: (...a: unknown[]) => mocks.schedulesRunNow(...a),
      delete: (...a: unknown[]) => mocks.schedulesDelete(...a),
    },
    plans: {
      list: (...a: unknown[]) => mocks.plansList(...a),
    },
  },
  // #3147：计划选择器改为翻页拉全量（`fetchAllPlans`，模块顶层导出），mock 返回数组
  fetchAllPlans: (...a: unknown[]) => mocks.plansList(...a),
  fetchAllDevices: vi.fn().mockResolvedValue([]),
  toApiError: (e: unknown) => ({ message: String(e) }),
}));

vi.mock('@/hooks/useToast', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }),
}));

vi.mock('@/hooks/useConfirm', () => ({
  useConfirm: () => mocks.confirm,
}));

import SchedulesPage from './SchedulesPage';

function renderPage(initialPath = '/schedules') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialPath]}>
        <SchedulesPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('SchedulesPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.plansList.mockResolvedValue([]);
    mocks.schedulesList.mockResolvedValue({ items: [], total: 0 });
  });

  it('renders cron values from the cron_expr wire field with fixed selection mode', async () => {
    mocks.schedulesList.mockResolvedValue({
      items: [{
        id: 1,
        name: '夜跑',
        cron_expr: '0 2 * * *',
        plan_id: 7,
        device_ids: [1, 2],
        enabled: true,
        created_at: '2026-08-14T00:00:00Z',
      }],
      total: 1,
    });

    renderPage();

    expect(await screen.findByText('夜跑')).toBeInTheDocument();
    expect(screen.getByText('0 2 * * *')).toBeInTheDocument();
    expect(screen.getByText('固定名单')).toBeInTheDocument();
    expect(screen.getByText('2 台设备')).toBeInTheDocument();
  });

  it('narrow-viewport 下保留表格高度下限与外层兜底滚动（#750）', async () => {
    mocks.schedulesList.mockResolvedValue({
      items: [{
        id: 1,
        name: '夜跑',
        cron_expr: '0 2 * * *',
        plan_id: 7,
        device_ids: [1, 2],
        enabled: true,
        created_at: '2026-08-14T00:00:00Z',
      }],
      total: 1,
    });

    const { container } = renderPage();
    await screen.findByText('夜跑');

    const page = container.firstElementChild as HTMLElement;
    expect(page.className).toContain('overflow-auto');
    const tableArea = page.querySelector('[class*="min-h-[240px]"]') as HTMLElement | null;
    expect(tableArea).not.toBeNull();
    expect(tableArea?.className).toContain('overflow-auto');
  });

  it('opens edit dialog and prefills cron_expr without crashing', async () => {
    mocks.schedulesList.mockResolvedValue({
      items: [{
        id: 2,
        name: '早跑',
        cron_expr: '0 6 * * *',
        plan_id: 8,
        device_ids: [3],
        enabled: true,
        created_at: '2026-08-14T00:00:00Z',
      }],
      total: 1,
    });

    renderPage();

    const edit = await screen.findByRole('button', { name: '编辑' });
    fireEvent.click(edit);

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByDisplayValue('0 6 * * *')).toBeInTheDocument();
    expect(within(dialog).getByTestId('schedule-mode-fixed')).toBeInTheDocument();
    expect(within(dialog).getByTestId('schedule-mode-selector')).toHaveAttribute(
      'aria-disabled',
      'true',
    );
  });

  it('ignores duplicate run-now clicks while request is in flight (#820)', async () => {
    let resolveRun!: (v: { plan_run_id: number }) => void;
    mocks.schedulesRunNow.mockImplementation(
      () => new Promise((resolve) => { resolveRun = resolve; }),
    );
    mocks.schedulesList.mockResolvedValue({
      items: [{
        id: 9,
        name: 'dup',
        cron_expr: '0 1 * * *',
        plan_id: 1,
        device_ids: [1],
        enabled: true,
        created_at: '2026-08-14T00:00:00Z',
      }],
      total: 1,
    });

    renderPage();
    const runBtn = await screen.findByRole('button', { name: '立即执行' });
    fireEvent.click(runBtn);
    fireEvent.click(runBtn);

    await waitFor(() => expect(mocks.schedulesRunNow).toHaveBeenCalledTimes(1));

    resolveRun({ plan_run_id: 42 });
    await waitFor(() => expect(mocks.schedulesRunNow).toHaveBeenCalledTimes(1));
  });

  // #3195（批次 B2 G3，#3497 §4）：按服务端 total 翻页取全量。
  it('fetches all schedules across pages when the server total exceeds one page', async () => {
    const rows = Array.from({ length: 260 }, (_, i) => ({
      id: i + 1,
      name: `sched-${i}`,
      cron_expr: '0 2 * * *',
      plan_id: 1,
      device_ids: [1],
      enabled: true,
      created_at: '2026-08-14T00:00:00Z',
    }));
    mocks.schedulesList.mockImplementation(async (skip = 0, limit = 50) => ({
      items: rows.slice(skip, skip + limit),
      total: rows.length,
      skip,
      limit,
    }));

    renderPage();

    expect(await screen.findByText('sched-0')).toBeInTheDocument();
    expect(screen.getByText('sched-259')).toBeInTheDocument();
    expect(mocks.schedulesList).toHaveBeenCalledWith(0, 200);
    expect(mocks.schedulesList).toHaveBeenCalledWith(200, 200);
  });

  it('新建弹窗中的测试方案选择器可搜索并回填（#627）', async () => {
    mocks.plansList.mockResolvedValue(
      Array.from({ length: 100 }, (_, i) => ({
        id: i + 1,
        name: `夜跑计划 ${i + 1}`,
        patrol_interval_seconds: null,
        timeout_seconds: null,
      })),
    );

    renderPage();
    const createButtons = await screen.findAllByRole('button', { name: /新建定时调度/ });
    fireEvent.click(createButtons[0]);

    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '测试方案' }));
    fireEvent.change(within(dialog).getByLabelText('搜索 Plan'), { target: { value: '87' } });
    fireEvent.click(within(dialog).getByRole('button', { name: '选择 Plan 夜跑计划 87' }));

    expect(within(dialog).queryByLabelText('搜索 Plan')).not.toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: '测试方案' })).toHaveTextContent(
      '夜跑计划 87 (#87)',
    );
    expect(
      within(dialog).getByRole('button', { name: '清除已选 Plan 夜跑计划 87' }),
    ).toBeInTheDocument();
  });

  it('supports FilterWorkbench status quick views and search filtering', async () => {
    mocks.plansList.mockResolvedValue([
      { id: 1, name: 'Monkey 回归', patrol_interval_seconds: null, timeout_seconds: null },
      { id: 2, name: 'GPU 压力', patrol_interval_seconds: null, timeout_seconds: null },
    ]);
    mocks.schedulesList.mockResolvedValue({
      items: [
        {
          id: 1,
          name: '凌晨 Monkey',
          cron_expr: '0 2 * * *',
          plan_id: 1,
          device_ids: [1],
          enabled: true,
          created_at: '2026-08-14T00:00:00Z',
        },
        {
          id: 2,
          name: '周末 GPU',
          cron_expr: '0 8 * * 6',
          plan_id: 2,
          device_ids: [2, 3],
          enabled: false,
          created_at: '2026-08-14T00:00:00Z',
        },
      ],
      total: 2,
    });

    renderPage();
    expect(await screen.findByText('凌晨 Monkey')).toBeInTheDocument();
    expect(screen.getByText('周末 GPU')).toBeInTheDocument();

    // 切到「已停用」快捷视图
    fireEvent.click(screen.getByRole('tab', { name: /已停用/ }));
    await waitFor(() => {
      expect(screen.queryByText('凌晨 Monkey')).not.toBeInTheDocument();
      expect(screen.getByText('周末 GPU')).toBeInTheDocument();
    });

    // 重置筛选恢复全部，再按关键词搜索
    fireEvent.click(screen.getByRole('button', { name: /重置筛选/ }));
    await waitFor(() => expect(screen.getByText('凌晨 Monkey')).toBeInTheDocument());

    fireEvent.change(screen.getByTestId('schedule-search'), { target: { value: 'Monkey' } });
    await waitFor(() => {
      expect(screen.getByText('凌晨 Monkey')).toBeInTheDocument();
      expect(screen.queryByText('周末 GPU')).not.toBeInTheDocument();
    });
  });
});
