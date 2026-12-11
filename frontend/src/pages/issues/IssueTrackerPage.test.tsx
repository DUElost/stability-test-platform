import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

const listRecentJiraDrafts = vi.fn();
const resultsIssues = vi.fn();
const projectsListActive = vi.fn();
const planRunsList = vi.fn();
const planRunsListJobs = vi.fn();
const getCachedJiraDraft = vi.fn();
const navigate = vi.fn();

vi.mock('@/utils/api', () => ({
  api: {
    planRuns: {
      list: (...a: unknown[]) => planRunsList(...a),
      listJobs: (...a: unknown[]) => planRunsListJobs(...a),
    },
    runs: {
      listRecentJiraDrafts: (...a: unknown[]) => listRecentJiraDrafts(...a),
      getCachedJiraDraft: (...a: unknown[]) => getCachedJiraDraft(...a),
    },
    results: {
      issues: (...a: unknown[]) => resultsIssues(...a),
    },
    projects: {
      listActive: (...a: unknown[]) => projectsListActive(...a),
    },
  },
  toApiError: (e: unknown) => {
    const err = e as { status?: number; message?: string };
    return { status: err?.status ?? 500, message: err?.message ?? String(e) };
  },
}));

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return { ...actual, useNavigate: () => navigate };
});

vi.mock('@/components/issues/JiraSubmitPanel', () => ({
  default: ({ initialPlanRunId }: { initialPlanRunId?: number }) => (
    <div data-testid="jira-submit-panel-stub" data-plan-run-id={initialPlanRunId ?? ''} />
  ),
}));

vi.mock('@/components/issues/JiraRunHistory', () => ({
  default: () => <div data-testid="jira-run-history-stub" />,
}));

vi.mock('@/components/issues/HandoffWorkbench', () => ({
  default: ({
    initialPlanRunIds,
    initialRootPlanRunId,
  }: {
    initialPlanRunIds?: number[];
    initialRootPlanRunId?: number;
  }) => (
    <div
      data-testid="handoff-workbench-stub"
      data-plan-run-ids={(initialPlanRunIds ?? []).join(',')}
      data-root-plan-run-id={initialRootPlanRunId ?? ''}
    />
  ),
}));

vi.mock('@/pages/results/ResultsPage', () => ({
  default: ({ embedded }: { embedded?: boolean }) => (
    <div data-testid="results-page-stub" data-embedded={embedded ? 'true' : 'false'} />
  ),
}));

import IssueTrackerPage from './IssueTrackerPage';

function makeDraftItem(overrides: Record<string, unknown> = {}) {
  return {
    job_id: 900,
    plan_run_id: 42,
    ended_at: '2026-06-01T00:00:00Z',
    post_processed_at: '2026-06-01T00:00:00Z',
    draft: {
      summary: 'Crash on boot',
      priority: 'Minor',
      project_key: 'ABC',
      issue_type: 'Bug',
      component: 'system',
      description: 'Device crashes repeatedly during boot sequence testing.',
      labels: ['crash', 'boot'],
      environment: {},
      custom_fields: {},
      extra: {},
    },
    ...overrides,
  };
}

function makeIssueLedgerPage(overrides: Record<string, unknown> = {}) {
  return {
    items: [
      {
        signature_id: 101,
        platform: 'mtk',
        event_type: 'KE',
        normalized_key: 'ke-gpu-null-deref',
        signature_raw: 'KE: null pointer dereference in gpu_driver',
        risk_level: 'S',
        occurrence_count: 5,
        device_count: 3,
        project_keys: ['P525'],
        specialty_keys: ['monkey'],
        build_versions: ['V108'],
        issue_keys: ['TINNO-1234'],
        first_seen_plan_run_id: 702,
        first_seen_root_plan_run_id: 700,
        first_seen_at: '2026-12-09T01:00:00Z',
        last_seen_at: '2026-12-10T02:00:00Z',
      },
    ],
    total: 1,
    skip: 0,
    limit: 20,
    total_occurrences: 5,
    risk_counts: { s: 1, a: 0, b: 0, unknown: 0 },
    ...overrides,
  };
}

function renderPage(initialEntry = '/issue-tracker') {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <QueryClientProvider client={queryClient}>
        <IssueTrackerPage />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe('IssueTrackerPage（B20 W3-U3 三页签收敛与向后兼容）', () => {
  beforeEach(() => {
    listRecentJiraDrafts.mockReset();
    resultsIssues.mockReset();
    projectsListActive.mockReset();
    planRunsList.mockReset();
    planRunsListJobs.mockReset();
    getCachedJiraDraft.mockReset();
    navigate.mockReset();
    listRecentJiraDrafts.mockResolvedValue([]);
    resultsIssues.mockResolvedValue(makeIssueLedgerPage());
    projectsListActive.mockResolvedValue([]);
  });

  it('收敛为 3 主页签（结果概览 / 问题台账 / 结果导出 Jira），默认落地「结果概览」', () => {
    renderPage();
    expect(screen.getAllByRole('tab')).toHaveLength(3);
    expect(screen.getByTestId('issue-tracker-tab-overview')).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('issue-tracker-tab-issues')).toBeInTheDocument();
    expect(screen.getByTestId('issue-tracker-tab-handoff')).toBeInTheDocument();
    expect(screen.getByTestId('results-page-stub')).toHaveAttribute('data-embedded', 'true');
    expect(resultsIssues).not.toHaveBeenCalled();
    expect(listRecentJiraDrafts).not.toHaveBeenCalled();
  });

  it('B11-U2: ?planRunId=1594 向后兼容自动切至导出页签并展开旧版批量提单工具', () => {
    renderPage('/issue-tracker?planRunId=1594');
    expect(screen.getByTestId('issue-tracker-tab-handoff')).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('jira-submit-panel-stub')).toHaveAttribute('data-plan-run-id', '1594');
  });

  it('B11-U2: ?tab=handoff&planRunIds=1594,1595 预填并默认折叠旧版手工工具', () => {
    renderPage('/issue-tracker?tab=handoff&planRunIds=1594,1595');
    expect(screen.getByTestId('handoff-workbench-stub')).toHaveAttribute(
      'data-plan-run-ids',
      '1594,1595',
    );
    expect(screen.queryByTestId('jira-submit-panel-stub')).not.toBeInTheDocument();
    expect(screen.getByTestId('legacy-jira-tools-toggle')).toHaveAttribute('aria-expanded', 'false');
  });

  it('W3-U3: ?rootRun=1594 自动落地「结果导出（Jira）」并透传 initialRootPlanRunId', () => {
    renderPage('/issue-tracker?rootRun=1594');
    expect(screen.getByTestId('handoff-workbench-stub')).toHaveAttribute(
      'data-root-plan-run-id',
      '1594',
    );
  });

  it('兼容旧 ?tab=history 自动展开旧版提单历史', () => {
    renderPage('/issue-tracker?tab=history');
    expect(screen.getByTestId('jira-run-history-stub')).toBeInTheDocument();
    expect(listRecentJiraDrafts).not.toHaveBeenCalled();
  });

  it('W3-U3: 「问题台账」页签消费 GET /results/issues，支持详情抽屉与一键按根任务导出', async () => {
    renderPage('/issue-tracker?tab=issues');

    expect(
      await screen.findByText('KE: null pointer dereference in gpu_driver'),
    ).toBeInTheDocument();
    expect(screen.getByText('TINNO-1234')).toBeInTheDocument();
    expect(screen.getByText('#700')).toBeInTheDocument();

    // 点击行打开只读签名详情抽屉
    fireEvent.click(screen.getByText('KE: null pointer dereference in gpu_driver'));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('ke-gpu-null-deref')).toBeInTheDocument();

    // 点击「按根任务导出 Jira」直切 handoff 并带入 rootRun=700
    fireEvent.click(within(dialog).getByRole('button', { name: /按根任务导出 Jira/ }));
    await waitFor(() => {
      expect(screen.getByTestId('handoff-workbench-stub')).toHaveAttribute(
        'data-root-plan-run-id',
        '700',
      );
    });
  });

  it('W3-U3: 问题台账查询报错时渲染错误态而不伪造空台账', async () => {
    resultsIssues.mockRejectedValueOnce({ status: 500, message: 'ledger db error' });
    renderPage('/issue-tracker?tab=issues');

    expect(await screen.findByText('加载问题台账失败')).toBeInTheDocument();
    expect(screen.queryByText('暂无终态问题记录')).not.toBeInTheDocument();
  });

  it('#1532: 兼容旧 ?tab=drafts 切至任务自动草稿子视图，单请求取数且按 plan_run_id 跳转', async () => {
    listRecentJiraDrafts.mockResolvedValue([makeDraftItem()]);
    renderPage('/issue-tracker?tab=drafts');

    expect(await screen.findByText('Crash on boot')).toBeInTheDocument();
    expect(listRecentJiraDrafts).toHaveBeenCalledWith(50);
    expect(planRunsList).not.toHaveBeenCalled();
    expect(planRunsListJobs).not.toHaveBeenCalled();
    expect(getCachedJiraDraft).not.toHaveBeenCalled();

    // 显示 PlanRun id（42），不是 JobInstance id（900）
    expect(screen.getByText('#42')).toBeInTheDocument();
    expect(screen.queryByText('#900')).not.toBeInTheDocument();

    fireEvent.click(screen.getByText('Crash on boot').closest('tr') as HTMLElement);
    expect(navigate).toHaveBeenCalledWith('/execution/plan-runs/42');
  });

  it('#1532: 无 PlanRun 归属的草稿行不可跳转；草稿接口失败显式报错', async () => {
    listRecentJiraDrafts.mockResolvedValueOnce([makeDraftItem({ plan_run_id: null })]);
    const { unmount } = renderPage('/issue-tracker?tab=drafts');

    expect(await screen.findByText('Crash on boot')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Crash on boot').closest('tr') as HTMLElement);
    expect(navigate).not.toHaveBeenCalled();
    unmount();

    listRecentJiraDrafts.mockRejectedValueOnce(new Error('network down'));
    renderPage('/issue-tracker?tab=drafts');
    expect(await screen.findByText(/JIRA 草稿列表加载失败/)).toBeInTheDocument();
  });

  it('B19 W2-U1: ?tab=overview&project=P525 渲染内嵌结果概览（承接 /results 重定向）', () => {
    renderPage('/issue-tracker?tab=overview&project=P525');
    expect(screen.getByTestId('results-page-stub')).toHaveAttribute('data-embedded', 'true');
  });
});
