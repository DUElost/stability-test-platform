import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import PlanRunListPage from './PlanRunListPage';
import { formatDateTimeFull } from '@/utils/format';

const listPageMock = vi.fn();

vi.mock('@/utils/api', async () => {
  const actual = await vi.importActual<typeof import('@/utils/api')>('@/utils/api');
  return {
    ...actual,
    api: {
      ...actual.api,
      planRuns: {
        ...actual.api.planRuns,
        listPage: (...args: unknown[]) => listPageMock(...args),
      },
    },
  };
});

vi.mock('@/hooks/useDebouncedValue', () => ({
  useDebouncedValue: <T,>(value: T) => value,
}));

vi.mock('@/components/project/ProjectFilterSelect', () => ({
  ProjectFilterSelect: () => <div data-testid="plan-run-project-filter" />,
  ProjectKeyBadge: ({ projectKey }: { projectKey?: string | null }) =>
    projectKey ? <span>{projectKey}</span> : null,
}));

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <PlanRunListPage />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

const sampleRuns = [
  {
    id: 101,
    plan_id: 1,
    plan_name: 'MTBF overnight',
    status: 'RUNNING',
    run_type: 'MANUAL',
    triggered_by: 'alice',
    started_at: '2026-09-01T01:00:00Z',
    ended_at: null,
    project_key: 'proj-a',
    device_count: 12,
    result_summary: null,
  },
  {
    id: 102,
    plan_id: 2,
    plan_name: 'Smoke suite',
    status: 'FAILED',
    run_type: 'SCHEDULE',
    triggered_by: 'scheduler',
    started_at: '2026-08-31T12:00:00Z',
    ended_at: '2026-08-31T13:00:00Z',
    project_key: 'proj-a',
    device_count: 4,
    result_summary: { total: 4, completed: 1, failed: 3 },
  },
  {
    id: 103,
    plan_id: 3,
    plan_name: 'Idle check',
    status: 'SUCCESS',
    run_type: 'MANUAL',
    triggered_by: 'bob',
    started_at: '2026-08-30T08:00:00Z',
    ended_at: '2026-08-30T08:10:00Z',
    project_key: null,
    device_count: 1,
    result_summary: { total: 1, completed: 1 },
  },
];

function pageOf(items: readonly unknown[] = sampleRuns, overrides: Record<string, unknown> = {}) {
  return {
    items,
    total: items.length,
    skip: 0,
    limit: 50,
    stats: { total: items.length, running: 1, failed: 1 },
    ...overrides,
  };
}

describe('PlanRunListPage', () => {
  beforeEach(() => {
    listPageMock.mockReset();
    listPageMock.mockResolvedValue(pageOf());
  });

  it('shows Run summaries without Job-only wording or countdowns', async () => {
    const deadline = '2026-11-28T06:01:30Z';
    const counts = { teardown_disarm: 1, atomic_commit: 2 };
    const projectedRuns = [
      { ...sampleRuns[0], ui_status: 'finishing', finishing_kind_counts: counts, finishing_deadline_at: deadline },
      { ...sampleRuns[0], id: 104, ui_status: 'running', finishing_kind_counts: counts, finishing_deadline_at: null },
    ];
    listPageMock.mockResolvedValue(pageOf(projectedRuns));
    renderPage();

    const finishing = await screen.findByTestId('plan-run-row-101-finishing');
    expect(finishing.querySelector('[data-kind="plan-run"]')).toHaveTextContent('收尾中');
    expect(finishing).toHaveTextContent('剩余设备：解除配置 ×1 · 刷机临界区保护 ×2');
    expect(finishing).toHaveTextContent(`最近截止 ${formatDateTimeFull(deadline)}`);
    const mixed = screen.getByTestId('plan-run-row-104-status');
    expect(mixed.querySelector('[data-kind="plan-run"]')).toHaveTextContent('运行中');
    expect(mixed).toHaveTextContent('部分设备收尾中：解除配置 ×1 · 刷机临界区保护 ×2');
    expect(mixed).not.toHaveTextContent('最近截止');
    for (const cell of [finishing, mixed]) {
      expect(cell).not.toHaveTextContent(/解除配置中|刷机临界区保护中|\d+s|已到期/);
    }
  });

  it('renders table rows instead of card stack', async () => {
    renderPage();
    expect(await screen.findByText('MTBF overnight')).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Plan' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '设备' })).toBeInTheDocument();
    expect(screen.getByText('#101')).toBeInTheDocument();
    expect(screen.getByText('12')).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: '失败设备' })).toBeInTheDocument();
    expect(screen.getAllByText('3').length).toBeGreaterThan(0);  // ADR-0048：失败台数
    // ADR-0048 v1.1（#2982）：通过率列=前端派生 completed/total，与失败设备列双口径并存
    expect(screen.getByRole('columnheader', { name: '通过率' })).toBeInTheDocument();
    expect(screen.getByText('25%')).toBeInTheDocument();   // #102: 1/4
    expect(screen.getByText('100%')).toBeInTheDocument();  // #103: 1/1
  });

  it('filters PARTIAL_SUCCESS tab via API (ADR-0048 v1.1 恢复三态)', async () => {
    const user = userEvent.setup();
    listPageMock
      .mockResolvedValueOnce(pageOf())
      .mockResolvedValue(pageOf([]));
    renderPage();
    await screen.findByText('MTBF overnight');

    await user.click(screen.getByTestId('plan-run-status-PARTIAL_SUCCESS'));
    await waitFor(() => {
      expect(listPageMock).toHaveBeenCalledWith(
        expect.objectContaining({ status: 'PARTIAL_SUCCESS', skip: 0 }),
      );
    });
  });

  it('filters by status tab via API', async () => {
    const user = userEvent.setup();
    listPageMock
      .mockResolvedValueOnce(pageOf())
      .mockResolvedValue(pageOf([sampleRuns[1]]));
    renderPage();
    await screen.findByText('MTBF overnight');

    await user.click(screen.getByTestId('plan-run-status-FAILED'));
    await waitFor(() => {
      expect(listPageMock).toHaveBeenCalledWith(
        expect.objectContaining({ status: 'FAILED', skip: 0 }),
      );
    });
  });

  it('passes search query to API', async () => {
    renderPage();
    await screen.findByText('MTBF overnight');

    fireEvent.change(screen.getByTestId('plan-run-search'), { target: { value: 'smoke' } });
    await waitFor(() => {
      expect(listPageMock).toHaveBeenCalledWith(
        expect.objectContaining({ q: 'smoke' }),
      );
    });
  });

  it('KPI click switches status filter', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('MTBF overnight');

    await user.click(screen.getByLabelText('筛选失败'));
    await waitFor(() => {
      expect(listPageMock).toHaveBeenCalledWith(
        expect.objectContaining({ status: 'FAILED' }),
      );
    });
  });

  it('clamps to the last page when total shrinks below the current page', async () => {
    const user = userEvent.setup();
    listPageMock.mockImplementation(async (args: { skip?: number }) => {
      if ((args.skip ?? 0) >= 50) {
        return pageOf([], { total: 30, skip: 50, limit: 50, stats: { total: 30, running: 0, failed: 0 } });
      }
      return pageOf(sampleRuns, { total: 120, skip: 0, limit: 50, stats: { total: 120, running: 1, failed: 1 } });
    });
    renderPage();
    await screen.findByText('MTBF overnight');

    await user.click(screen.getByLabelText('下一页'));
    await waitFor(() => {
      expect(listPageMock).toHaveBeenCalledWith(
        expect.objectContaining({ skip: 50, limit: 50 }),
      );
    });

    listPageMock.mockResolvedValue(
      pageOf(sampleRuns, { total: 30, skip: 0, limit: 50, stats: { total: 30, running: 1, failed: 1 } }),
    );
    await user.click(screen.getByTestId('plan-run-status-RUNNING'));

    await waitFor(() => {
      expect(listPageMock).toHaveBeenCalledWith(
        expect.objectContaining({ skip: 0, limit: 50 }),
      );
    });
    expect(screen.getByText('MTBF overnight')).toBeInTheDocument();
    expect(screen.queryByText(/未找到/)).not.toBeInTheDocument();
  });

  it('paginates with skip/limit', async () => {
    const user = userEvent.setup();
    listPageMock.mockResolvedValue(
      pageOf(sampleRuns, { total: 120, skip: 0, limit: 50 }),
    );
    renderPage();
    await screen.findByText('MTBF overnight');
    expect(screen.getByText('共 120 条')).toBeInTheDocument();

    await user.click(screen.getByLabelText('下一页'));
    await waitFor(() => {
      expect(listPageMock).toHaveBeenCalledWith(
        expect.objectContaining({ skip: 50, limit: 50 }),
      );
    });
  });

  it('W2-U5: defaults to collapsible root task tree and switches to flat view cleanly', async () => {
    const user = userEvent.setup();
    const treeRuns = [
      {
        ...sampleRuns[0],
        id: 200,
        plan_name: 'MTBF 72h 主计划',
        root_plan_run_id: 200,
        parent_plan_run_id: null,
        chain_role: 'root',
        status: 'PARTIAL_SUCCESS',
        ended_at: '2026-09-02T01:00:00Z',
      },
      {
        ...sampleRuns[1],
        id: 201,
        plan_name: 'MTBF 72h 补跑',
        root_plan_run_id: 200,
        parent_plan_run_id: 200,
        chain_role: 'catchup',
        chain_index: 1,
        status: 'SUCCESS',
      },
      {
        ...sampleRuns[2],
        id: 205,
        plan_name: '独立巡检',
        root_plan_run_id: null,
        parent_plan_run_id: null,
      },
    ];
    listPageMock.mockResolvedValue(pageOf(treeRuns));
    renderPage();

    // 默认「根任务树」视图：主计划可见并折叠子任务
    expect(await screen.findByText('MTBF 72h 主计划')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-view-tree')).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('plan-run-tree-children-badge-200')).toHaveTextContent('含 1 个子任务');
    expect(screen.queryByTestId('plan-run-child-row-201')).not.toBeInTheDocument();

    // 点击展开按钮展示缩进子行
    const toggleBtn = screen.getByTestId('plan-run-tree-toggle-200');
    expect(toggleBtn).toHaveAttribute('aria-expanded', 'false');
    await user.click(toggleBtn);
    expect(toggleBtn).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('plan-run-child-row-201')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-role-badge-201')).toHaveTextContent('补跑');

    // 再次点击收起
    await user.click(toggleBtn);
    expect(screen.queryByTestId('plan-run-child-row-201')).not.toBeInTheDocument();

    // 全部展开 / 全部收起按钮
    await user.click(screen.getByTestId('plan-run-tree-expand-all'));
    expect(screen.getByTestId('plan-run-child-row-201')).toBeInTheDocument();
    await user.click(screen.getByTestId('plan-run-tree-expand-all'));
    expect(screen.queryByTestId('plan-run-child-row-201')).not.toBeInTheDocument();

    // 切换至「平铺列表」：全部行按平铺展开并保留根树提示
    await user.click(screen.getByTestId('plan-run-view-flat'));
    expect(screen.getByTestId('plan-run-view-flat')).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('plan-run-row-201')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-root-ref-201')).toHaveTextContent('根树 #200');
  });

  it('W2-U5: preserves orphan child runs in tree view when root is filtered out', async () => {
    const filteredOrphanRuns = [
      {
        ...sampleRuns[1],
        id: 305,
        plan_name: '掉队补跑失败',
        root_plan_run_id: 300,
        parent_plan_run_id: 300,
        chain_role: 'catchup',
        status: 'FAILED',
      },
    ];
    listPageMock.mockResolvedValue(pageOf(filteredOrphanRuns));
    renderPage();

    expect(await screen.findByText('掉队补跑失败')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-row-305')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-root-ref-305')).toHaveTextContent('根树 #300');
  });
});
