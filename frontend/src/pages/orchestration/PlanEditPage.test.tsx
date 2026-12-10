import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import PlanEditPage from './PlanEditPage';
import { HeaderSlotProvider, useHeaderSlot } from '@/contexts/HeaderSlotContext';
import { api } from '@/utils/api';
import type { ParameterProjection } from '@/utils/api/types';
import { planKeys } from '@/utils/api/queryKeys';

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
}));

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock('@/components/pipeline/PlanChainPanel', () => ({
  default: (props: { onCollapse?: () => void }) => (
    <div data-testid="plan-chain-panel">
      {props.onCollapse && (
        <button type="button" onClick={props.onCollapse}>
          收起执行链面板
        </button>
      )}
    </div>
  ),
}));

vi.mock('@/components/pipeline/PlanCanvas', () => ({
  default: (props: {
    planName: string;
    onPlanNameChange: (name: string) => void;
    description: string;
    onDescriptionChange: (description: string) => void;
    onSpecialtyKeyChange: (key: string) => void;
    suiteName?: string;
    onSuiteNameChange?: (name: string) => void;
    onTimeoutChange: (value: number | null) => void;
    onSelectStep?: (key: string | null) => void;
    planSettings?: {
      barrierMaxWaitSeconds: number | null;
    };
    contractWarnings?: Array<{ code: string; message: string }>;
    onSyncStandardPresteps?: () => void;
    lastPrestepSyncChanges?: Array<{ script_name: string }> | null;
    onPlanSettingsChange?: (next: {
      patrolIntervalSeconds: number | null;
      timeoutSeconds: number | null;
      barrierTimeoutSeconds: number | null;
      barrierMaxWaitSeconds: number | null;
      autoArchiveIntervalSeconds: number | null;
      watcherPolicy: Record<string, unknown> | null;
    }) => void;
  }) => (
    <div data-testid="plan-canvas">
      <button onClick={() => props.onTimeoutChange(11)}>草稿时长11</button>
      <button onClick={() => props.onTimeoutChange(22)}>草稿时长22</button>
      {props.contractWarnings && props.contractWarnings.length > 0 && (
        <div data-testid="mock-contract-warnings">{props.contractWarnings.length}</div>
      )}
      {props.onSyncStandardPresteps && (
        <button
          type="button"
          data-testid="mock-sync-presteps-btn"
          onClick={props.onSyncStandardPresteps}
        >
          一键补齐标准前置
        </button>
      )}
      {props.lastPrestepSyncChanges && props.lastPrestepSyncChanges.length > 0 && (
        <div data-testid="mock-sync-changes-count">{props.lastPrestepSyncChanges.length}</div>
      )}
      <button type="button" onClick={() => props.onSelectStep?.('step_init_1')}>
        选中步骤1
      </button>
      <button type="button" onClick={() => props.onSelectStep?.('step_patrol_1')}>
        选中步骤2
      </button>
      <button
        type="button"
        data-testid="edit-barrier-max-wait"
        onClick={() =>
          props.onPlanSettingsChange?.({
            patrolIntervalSeconds: null,
            timeoutSeconds: 22,
            barrierTimeoutSeconds: null,
            barrierMaxWaitSeconds: 900,
            autoArchiveIntervalSeconds: null,
            watcherPolicy: {},
          })
        }
      >
        草稿硬顶900
      </button>
      <input
        data-testid="plan-name-input"
        aria-label="Plan 名称"
        value={props.planName}
        onChange={(e) => props.onPlanNameChange(e.target.value)}
      />
      <input
        data-testid="plan-description-input"
        aria-label="Plan 描述"
        value={props.description}
        onChange={(e) => props.onDescriptionChange(e.target.value)}
      />
      <button
        type="button"
        onClick={() => props.onSpecialtyKeyChange('SPEC-DRAFT')}
      >
        选择专项草稿
      </button>
      <button
        type="button"
        data-testid="bind-mtbf-suite"
        onClick={() => props.onSuiteNameChange?.('MTBF-legacy')}
      >
        绑定套件
      </button>
    </div>
  ),
}));

vi.mock('@/components/pipeline/PlanStepInspector', () => ({
  default: (props: {
    step?: { step_id?: string } | null;
    stepPosition?: number;
    totalSteps?: number;
    onPrevStep?: () => void;
    onNextStep?: () => void;
    onClose?: () => void;
  }) => (
    <div data-testid="plan-step-inspector">
      <span data-testid="inspector-step-id">{props.step?.step_id ?? 'none'}</span>
      {props.stepPosition != null && props.totalSteps != null && (
        <span data-testid="inspector-step-pos">{`${props.stepPosition}/${props.totalSteps}`}</span>
      )}
      {props.onPrevStep && (
        <button type="button" onClick={props.onPrevStep}>
          上一步骤
        </button>
      )}
      {props.onNextStep && (
        <button type="button" onClick={props.onNextStep}>
          下一步骤
        </button>
      )}
      {props.onClose && (
        <button type="button" onClick={props.onClose}>
          关闭步骤属性
        </button>
      )}
    </div>
  ),
}));

vi.mock('@/utils/api', () => ({
  // #3147：Plan 编辑器经 usePlanEditForm 拉全量计划（`fetchAllPlans`）
  fetchAllPlans: vi.fn().mockResolvedValue([]),
  api: {
    plans: {
      get: vi.fn(),
      parameterProjection: vi.fn().mockResolvedValue(undefined),
      draftParameterProjection: vi.fn().mockResolvedValue(undefined),
      list: vi.fn(),
      create: vi.fn(),
      update: vi.fn(),
      listSpecialties: vi.fn(),
      syncStandardPrestepsDraft: vi.fn(),
    },
    projects: {
      list: vi.fn(),
      listActive: vi.fn(),
    },
    suites: {
      list: vi.fn(),
    },
    scripts: {
      list: vi.fn(),
    },
    pipeline: {
      listTemplates: vi.fn().mockResolvedValue([]),
      getTemplate: vi.fn(),
    },
  },
}));

vi.mock('@/hooks/useToast', () => ({
  useToast: () => ({
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    promise: vi.fn(),
  }),
}));

/** 模拟 AppShell 消费 HeaderSlotContext,把页面注入的顶栏内容渲染到 DOM。 */
function HeaderSlotOutlet() {
  const { headerSlot } = useHeaderSlot();
  return <div>{headerSlot}</div>;
}

function renderPage(path: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });

  render(
    <HeaderSlotProvider>
      <MemoryRouter initialEntries={[path]}>
        <QueryClientProvider client={queryClient}>
          <HeaderSlotOutlet />
          <Routes>
            <Route path="/orchestration/plans/:id" element={<PlanEditPage />} />
          </Routes>
        </QueryClientProvider>
      </MemoryRouter>
    </HeaderSlotProvider>,
  );

  // 供 #967 用例模拟跨端失效（useCrossClientSync 对 planKeys 的 invalidate）。
  return { queryClient };
}

const safeProjection = (marker = 'step_init_1'): ParameterProjection => ({
  layer: 'L1', context: { read_at: '', authority: 'server' }, steps: [], plan_settings: [],
  watcher_policy: { note: '', items: [] }, dispatch_decisions: [],
  safe_debug: { steps: [{ step_key: marker, script_name: 'check_device' }], plan_settings: {}, watcher_policy: {} },
});

describe('PlanEditPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.plans.parameterProjection).mockReset().mockResolvedValue(safeProjection());
    vi.mocked(api.plans.draftParameterProjection).mockReset().mockResolvedValue(safeProjection());
    (api.plans.list as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (api.plans.listSpecialties as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (api.projects.list as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (api.projects.listActive as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (api.suites.list as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (api.scripts.list as ReturnType<typeof vi.fn>).mockResolvedValue([]);
  });

  it('shows loading spinner while an existing plan is fetched', () => {
    let resolveGet: (value: unknown) => void = () => {};
    (api.plans.get as ReturnType<typeof vi.fn>).mockImplementation(
      () => new Promise((resolve) => { resolveGet = resolve; }),
    );

    renderPage('/orchestration/plans/42');

    expect(document.querySelector('.animate-spin')).toBeInTheDocument();

    resolveGet({
      id: 42,
      name: 'Loaded Plan',
      description: '',
      steps: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });
  });

  it('renders detail query failure with a retry action', async () => {
    (api.plans.get as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce(new Error('plan unavailable'))
      .mockResolvedValueOnce({
        id: 42,
        name: 'Recovered Plan',
        description: '',
        steps: [],
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
      });

    renderPage('/orchestration/plans/42');

    expect(await screen.findByText('加载 Plan 详情失败')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));

    expect(await screen.findByText('Recovered Plan')).toBeInTheDocument();
    expect(api.plans.get).toHaveBeenCalledTimes(2);
  });

  // #2384：新 Plan 服务端还没有这条记录——`!isDirty` 只说明「相对空模板没改过」。
  // 三态由本用例与下方两条已存在 Plan 的用例共同锁住：待创建 / 未保存 / 已保存。
  it('shows 待创建 (not 已保存) for a new plan and switches to 未保存 on first edit', async () => {
    renderPage('/orchestration/plans/new');

    expect(await screen.findByText('新建 Plan')).toBeInTheDocument();
    expect(screen.getByText('待创建')).toBeInTheDocument();
    expect(screen.queryByText('已保存')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /创建/ })).toBeDisabled();
    // U5-4：无链单 Plan 默认折叠执行链面板，且未选中步骤时不渲染步骤属性抽屉
    expect(screen.queryByTestId('plan-chain-panel')).not.toBeInTheDocument();
    expect(screen.getByTestId('expand-plan-chain-btn')).toBeInTheDocument();
    expect(screen.getByTestId('plan-canvas')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-step-inspector')).not.toBeInTheDocument();

    fireEvent.change(screen.getByTestId('plan-name-input'), { target: { value: 'My Plan' } });

    await waitFor(() => {
      expect(screen.getByText('未保存')).toBeInTheDocument();
    });
    expect(screen.getByRole('button', { name: /创建/ })).not.toBeDisabled();
  });

  it('opens lifecycle JSON dialog from toolbar action', async () => {
    renderPage('/orchestration/plans/new');

    await screen.findByText('新建 Plan');
    fireEvent.click(screen.getByRole('button', { name: /查看 JSON/ }));

    expect(await screen.findByText('Plan 安全参数 JSON')).toBeInTheDocument();
    const jsonPre = document.querySelector('pre');
    expect(jsonPre?.textContent).toContain('step_init_1');
    expect(jsonPre?.textContent).toContain('check_device');
  });

  it('hydrates existing plan name and shows save label', async () => {
    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      id: 7,
      name: 'Nightly',
      description: 'overnight',
      patrol_interval_seconds: 60,
      timeout_seconds: null,
      next_plan_id: null,
      steps: [
        {
          id: 1,
          plan_id: 7,
          step_key: 'step_init_1',
          script_name: 'check_device',
          script_version: '1.0.0',
          stage: 'init',
          sort_order: 0,
          timeout_seconds: 30,
          retry: 0,
          enabled: true,
        },
      ],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });

    renderPage('/orchestration/plans/7');

    expect(await screen.findByText('Nightly')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /保存修改/ })).toBeDisabled();
    expect(screen.getByText('已保存')).toBeInTheDocument();
  });

  it('navigates back to plan list from header back button', async () => {
    renderPage('/orchestration/plans/new');

    await screen.findByText('新建 Plan');
    fireEvent.click(screen.getByRole('button', { name: '返回 Plan 列表' }));

    expect(mocks.navigate).toHaveBeenCalledWith('/orchestration/plans');
  });

  it('prompts to save before execute when plan has unsaved edits', async () => {
    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      id: 9,
      name: 'Dirty Plan',
      description: '',
      steps: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });
    (api.plans.update as ReturnType<typeof vi.fn>).mockResolvedValue({
      id: 9,
      name: 'Dirty Plan v2',
      description: '',
      steps: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });

    renderPage('/orchestration/plans/9');

    await screen.findByText('Dirty Plan');
    fireEvent.change(screen.getByTestId('plan-name-input'), { target: { value: 'Dirty Plan v2' } });
    fireEvent.click(screen.getByRole('button', { name: /发起测试/ }));

    expect(await screen.findByText('有未保存的修改')).toBeInTheDocument();
    expect(screen.getByText('是否先保存当前 Plan 再发起测试？')).toBeInTheDocument();
  });

  it('marks dirty and enables save when only the specialty binding changes (#966)', async () => {
    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      id: 9,
      name: 'Bound Plan',
      description: '',
      specialty_key: 'SPEC-OLD',
      steps: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });

    renderPage('/orchestration/plans/9');

    await screen.findByText('Bound Plan');
    expect(screen.getByText('已保存')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /保存修改/ })).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: '选择专项草稿' }));

    await waitFor(() => expect(screen.getByText('未保存')).toBeInTheDocument());
    expect(screen.getByRole('button', { name: /保存修改/ })).not.toBeDisabled();
  });

  it('keeps the local draft and offers reload when the plan changes remotely (#967)', async () => {
    const initial = {
      id: 9,
      name: 'Plan v1',
      description: '',
      specialty_key: 'S1',
      steps: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    const remote = { ...initial, name: 'Plan v2', description: 'peer edit', updated_at: '2026-01-02T00:00:00Z' };
    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue(initial);
    const { queryClient } = renderPage('/orchestration/plans/9');

    await screen.findByText('Plan v1');
    fireEvent.change(screen.getByTestId('plan-name-input'), { target: { value: 'My Draft' } });
    await waitFor(() => expect(screen.getByText('未保存')).toBeInTheDocument());

    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue(remote);
    await queryClient.invalidateQueries({ queryKey: planKeys.detail(9) });

    expect(await screen.findByText(/已在其他会话更新/)).toBeInTheDocument();
    expect(screen.getByTestId('plan-name-input')).toHaveValue('My Draft');

    fireEvent.click(screen.getByRole('button', { name: '重新加载远端版本' }));

    await waitFor(() => {
      expect(screen.getByTestId('plan-name-input')).toHaveValue('Plan v2');
      expect(screen.getByText('已保存')).toBeInTheDocument();
    });
    expect(screen.queryByText(/已在其他会话更新/)).not.toBeInTheDocument();
  });

  it('continues editing with the original lock base after dismissing the remote notice (#967)', async () => {
    const initial = {
      id: 9,
      name: 'Plan v1',
      description: '',
      specialty_key: 'S1',
      steps: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    const remote = { ...initial, name: 'Plan v2', updated_at: '2026-01-02T00:00:00Z' };
    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue(initial);
    const { queryClient } = renderPage('/orchestration/plans/9');

    await screen.findByText('Plan v1');
    fireEvent.change(screen.getByTestId('plan-name-input'), { target: { value: 'My Draft' } });
    await waitFor(() => expect(screen.getByText('未保存')).toBeInTheDocument());

    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue(remote);
    await queryClient.invalidateQueries({ queryKey: planKeys.detail(9) });
    await screen.findByText(/已在其他会话更新/);

    fireEvent.click(screen.getByRole('button', { name: '继续编辑' }));
    expect(screen.queryByText(/已在其他会话更新/)).not.toBeInTheDocument();
    expect(screen.getByTestId('plan-name-input')).toHaveValue('My Draft');

    (api.plans.update as ReturnType<typeof vi.fn>).mockResolvedValue({ ...remote, name: 'My Draft' });
    fireEvent.click(screen.getByRole('button', { name: /保存修改/ }));

    // 草稿基准仍是加载时的版本：乐观锁令牌不因远端刷新而推进
    await waitFor(() => {
      expect(api.plans.update).toHaveBeenCalledWith(
        9,
        expect.objectContaining({ expected_updated_at: '2026-01-01T00:00:00Z' }),
      );
    });
  });

  it('applies a remote change silently when there is no local draft (#967)', async () => {
    const initial = {
      id: 9,
      name: 'Plan v1',
      description: '',
      specialty_key: 'S1',
      steps: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };
    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue(initial);
    const { queryClient } = renderPage('/orchestration/plans/9');

    await screen.findByText('Plan v1');

    (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      ...initial,
      name: 'Plan v2',
      updated_at: '2026-01-02T00:00:00Z',
    });
    await queryClient.invalidateQueries({ queryKey: planKeys.detail(9) });

    await waitFor(() => expect(screen.getByTestId('plan-name-input')).toHaveValue('Plan v2'));
    expect(screen.queryByText(/已在其他会话更新/)).not.toBeInTheDocument();
  });

  describe('描述清空（#1198）', () => {
    const planWithDescription = {
      id: 9,
      name: 'Desc Plan',
      description: '旧描述',
      specialty_key: 'S1',
      steps: [],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    };

    it('清空描述后保存提交空串（不再被省略）', async () => {
      (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue(planWithDescription);
      (api.plans.update as ReturnType<typeof vi.fn>).mockResolvedValue({
        ...planWithDescription,
        description: '',
      });
      renderPage('/orchestration/plans/9');

      const descInput = await screen.findByTestId('plan-description-input');
      expect(descInput).toHaveValue('旧描述');
      fireEvent.change(descInput, { target: { value: '' } });
      fireEvent.click(screen.getByRole('button', { name: /保存修改/ }));

      await waitFor(() => {
        expect(api.plans.update).toHaveBeenCalledWith(
          9,
          expect.objectContaining({ description: '' }),
        );
      });
    });

    it('未改描述时保存不携带 description（不误写、不 trim 回写原值）', async () => {
      (api.plans.get as ReturnType<typeof vi.fn>).mockResolvedValue(planWithDescription);
      (api.plans.update as ReturnType<typeof vi.fn>).mockResolvedValue(planWithDescription);
      renderPage('/orchestration/plans/9');

      const nameInput = await screen.findByTestId('plan-name-input');
      fireEvent.change(nameInput, { target: { value: 'Desc Plan v2' } });
      fireEvent.click(screen.getByRole('button', { name: /保存修改/ }));

      await waitFor(() => expect(api.plans.update).toHaveBeenCalled());
      const payload = (api.plans.update as ReturnType<typeof vi.fn>).mock.calls[0][1] as Record<string, unknown>;
      expect(payload.description).toBeUndefined();
    });

    it('新建 Plan 时描述语义不变（空仍省略）', async () => {
      (api.plans.create as ReturnType<typeof vi.fn>).mockResolvedValue({
        id: 42,
        name: 'New Plan',
        description: null,
        steps: [],
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
      });
      renderPage('/orchestration/plans/new');

      fireEvent.change(await screen.findByTestId('plan-name-input'), { target: { value: 'New Plan' } });
      fireEvent.click(screen.getByRole('button', { name: '选择专项草稿' }));
      fireEvent.click(screen.getByRole('button', { name: /创建/ }));

      await waitFor(() => expect(api.plans.create).toHaveBeenCalled());
      const payload = (api.plans.create as ReturnType<typeof vi.fn>).mock.calls[0][0] as Record<string, unknown>;
      expect(payload.description).toBeUndefined();
    });
  });
});

describe('B5 U3 编辑器投影代次与安全保存', () => {
  const secret = 'SYNTHETIC_PLAN_EDIT_SECRET_3656';
  const plan = {
    id: 42, name: '安全计划', description: '', specialty_key: 'GENERIC', updated_at: '2026-10-11T00:00:00Z',
    steps: [{ id: 1, plan_id: 42, step_key: 'init_1', script_name: 'connect_wifi', script_version: '1.0.2',
      stage: 'init', sort_order: 0, timeout_seconds: 30, retry: 0, enabled: true,
      params: { password: secret, nested: { token: secret, untouched: 0 } } }],
  };
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.plans.get).mockResolvedValue(plan as never);
    vi.mocked(api.plans.parameterProjection).mockReset().mockResolvedValue(safeProjection('SAVED_SERVER'));
    vi.mocked(api.plans.draftParameterProjection).mockReset().mockResolvedValue(safeProjection('DRAFT_SERVER'));
    vi.mocked(api.plans.update).mockResolvedValue(plan as never);
    vi.mocked(api.plans.list).mockResolvedValue([] as never);
    vi.mocked(api.plans.listSpecialties).mockResolvedValue([]);
    vi.mocked(api.scripts.list).mockResolvedValue([]);
    vi.mocked(api.suites.list).mockResolvedValue([] as never);
    vi.mocked(api.projects.listActive).mockResolvedValue([]);
  });
  it('已保存 JSON 读 L1；错误不回退内部 raw；保存其它字段不改变 secret', async () => {
    renderPage('/orchestration/plans/42');
    await screen.findByText('安全计划');
    await waitFor(() => expect(api.plans.parameterProjection).toHaveBeenCalledWith(42));
    fireEvent.click(screen.getByRole('button', { name: /查看 JSON/ }));
    await waitFor(() => expect(document.querySelector('pre')).toHaveTextContent('SAVED_SERVER'));
    expect(document.body.innerHTML).not.toContain(secret);
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    vi.mocked(api.plans.draftParameterProjection).mockRejectedValueOnce(new Error('synthetic projection failure'));
    fireEvent.change(screen.getByTestId('plan-description-input'), { target: { value: '新说明' } });
    await waitFor(() => expect(api.plans.draftParameterProjection).toHaveBeenCalled());
    fireEvent.click(screen.getByRole('button', { name: /查看 JSON/ }));
    await waitFor(() => expect(document.querySelector('pre')).toHaveTextContent('安全投影不可用'));
    expect(document.body.innerHTML).not.toContain(secret);
    expect(document.querySelector('pre')).not.toHaveTextContent('SAVED_SERVER');
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    fireEvent.click(screen.getByRole('button', { name: /保存/ }));
    await waitFor(() => expect(api.plans.update).toHaveBeenCalled());
    const payload = vi.mocked(api.plans.update).mock.calls[0][1];
    // U6：只改说明时省略 steps，避免全量重建；未编辑的 secret 事实由后端保留。
    expect(payload).not.toHaveProperty('steps');
    expect(payload.description).toBe('新说明');
    expect(payload.expected_updated_at).toBe(plan.updated_at);
    expect(document.body.innerHTML).not.toContain(secret);
  });
  it('较旧 draft 响应不覆盖新草稿，等待期间也不显示旧 JSON', async () => {
    let resolveOld!: (value: ParameterProjection) => void;
    let resolveNew!: (value: ParameterProjection) => void;
    renderPage('/orchestration/plans/42');
    await screen.findByText('安全计划');
    await waitFor(() => expect(api.plans.parameterProjection).toHaveBeenCalled());
    vi.mocked(api.plans.draftParameterProjection)
      .mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve; }))
      .mockImplementationOnce(() => new Promise(resolve => { resolveNew = resolve; }));
    fireEvent.click(screen.getByText('草稿时长11'));
    await waitFor(() => expect(api.plans.draftParameterProjection).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByText('草稿时长22'));
    await waitFor(() => expect(api.plans.draftParameterProjection).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole('button', { name: /查看 JSON/ }));
    expect(document.querySelector('pre')).toHaveTextContent('正在读取安全投影');
    resolveNew(safeProjection('NEW_GENERATION'));
    await waitFor(() => expect(document.querySelector('pre')).toHaveTextContent('NEW_GENERATION'));
    resolveOld(safeProjection('OLD_GENERATION'));
    await waitFor(() => expect(document.querySelector('pre')).not.toHaveTextContent('OLD_GENERATION'));
    expect(document.querySelector('pre')).toHaveTextContent('NEW_GENERATION');
    expect(screen.getByText('L1草稿，未保存')).toBeVisible();
  });

  it('U5-4：点击步骤弹出右侧 Sheet 抽屉并支持上下步切换与关闭，左侧单/多链按需折叠', async () => {
    const { fetchAllPlans } = await import('@/utils/api');
    vi.mocked(fetchAllPlans).mockResolvedValue([
      {
        id: 42,
        name: '安全计划',
        description: '',
        next_plan_id: 43,
        steps: [],
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
      },
      {
        id: 43,
        name: '下游计划',
        description: '',
        next_plan_id: null,
        steps: [],
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
      },
    ]);
    vi.mocked(api.plans.get).mockResolvedValue({
      id: 42,
      name: '安全计划',
      description: '',
      next_plan_id: 43,
      steps: [
        {
          id: 1,
          step_key: 'step_init_1',
          stage: 'init',
          sort_order: 1,
          script_name: 'check_device',
          script_version: '1.0.0',
          params: {},
          timeout_seconds: 30,
          retry: 0,
          enabled: true,
        },
        {
          id: 2,
          step_key: 'step_patrol_1',
          stage: 'patrol',
          sort_order: 1,
          script_name: 'monkey_test',
          script_version: '1.0.0',
          params: {},
          timeout_seconds: 60,
          retry: 0,
          enabled: true,
        },
      ],
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });

    renderPage('/orchestration/plans/42');
    await screen.findByText('安全计划');

    // 多节点执行链默认展开，且支持手动收起与重新展开
    expect(await screen.findByTestId('plan-chain-panel')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '收起执行链面板' }));
    expect(screen.queryByTestId('plan-chain-panel')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('expand-plan-chain-btn'));
    expect(screen.getByTestId('plan-chain-panel')).toBeInTheDocument();

    // 默认未选中步骤不弹抽屉；点击步骤 1 弹出抽屉并支持切到步骤 2 及关闭
    expect(screen.queryByTestId('plan-step-inspector')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '选中步骤1' }));
    expect(await screen.findByTestId('plan-step-inspector')).toBeInTheDocument();
    expect(screen.getByTestId('inspector-step-id')).toHaveTextContent('step_init_1');
    expect(screen.getByTestId('inspector-step-pos')).toHaveTextContent('1/2');

    fireEvent.click(screen.getByRole('button', { name: '下一步骤' }));
    expect(screen.getByTestId('inspector-step-id')).toHaveTextContent('step_patrol_1');
    expect(screen.getByTestId('inspector-step-pos')).toHaveTextContent('2/2');

    fireEvent.click(screen.getByRole('button', { name: '关闭步骤属性' }));
    expect(screen.queryByTestId('plan-step-inspector')).not.toBeInTheDocument();
  });

  it('loads Monkey template via ?template=monkey_watcher_patrol with watcher_policy and creates Plan (#4182)', async () => {
    vi.mocked(api.pipeline.getTemplate).mockResolvedValue({
      name: 'monkey_watcher_patrol',
      display_name: 'Monkey Watcher 巡检',
      specialty_key: 'monkey',
      status: 'ready',
      requires_suite: false,
      description: 'Monkey watcher template',
      plan_defaults: { watcher_policy: { enabled: true } },
      pipeline_def: {
        lifecycle: {
          timeout_seconds: 604800,
          init: [
            { step_id: 'check_device', action: 'script:check_device', version: '1.0.2', timeout_seconds: 180, retry: 1, params: {} },
            { step_id: 'monkey_launch', action: 'script:monkey_launch', version: '5.2.0', timeout_seconds: 1200, retry: 0, params: { throttle_ms: 300 } },
          ],
          patrol: {
            interval_seconds: 300,
            steps: [
              { step_id: 'monkey_check', action: 'script:monkey_check', version: '2.0.3', timeout_seconds: 60, retry: 0, params: {} },
            ],
          },
          teardown: [
            { step_id: 'monkey_teardown', action: 'script:monkey_teardown', version: '1.0.3', timeout_seconds: 600, retry: 0, params: {} },
          ],
        },
      },
    });
    vi.mocked(api.plans.create).mockResolvedValue({
      id: 201,
      name: 'Monkey-Watcher-验证',
      description: 'Monkey watcher template',
      specialty_key: 'monkey',
      timeout_seconds: 604800,
      patrol_interval_seconds: 300,
      watcher_policy: { enabled: true },
      steps: [],
      created_at: '2026-11-26T00:00:00Z',
      updated_at: '2026-11-26T00:00:00Z',
    });

    renderPage('/orchestration/plans/new?template=monkey_watcher_patrol');
    await waitFor(() => expect(api.pipeline.getTemplate).toHaveBeenCalledWith('monkey_watcher_patrol'));
    await waitFor(() => expect(screen.getByTestId('plan-description-input')).toHaveValue('Monkey watcher template'));

    fireEvent.change(screen.getByTestId('plan-name-input'), { target: { value: 'Monkey-Watcher-验证' } });
    fireEvent.click(screen.getByRole('button', { name: /创建/ }));

    await waitFor(() => expect(api.plans.create).toHaveBeenCalledTimes(1));
    const payload = vi.mocked(api.plans.create).mock.calls[0][0];
    expect(payload.specialty_key).toBe('monkey');
    expect(payload.timeout_seconds).toBe(604800);
    expect(payload.patrol_interval_seconds).toBe(300);
    expect(payload.watcher_policy).toEqual({ enabled: true });
    expect(payload.steps?.map((s) => `${s.stage}:${s.script_name}@${s.script_version}`)).toEqual([
      'init:check_device@1.0.2',
      'init:monkey_launch@5.2.0',
      'patrol:monkey_check@2.0.3',
      'teardown:monkey_teardown@1.0.3',
    ]);
    expect(payload.steps?.[1].params).toEqual({ throttle_ms: 300 });
  });

  it('loads MTBF template via ?template=mtbf, binds suite, and saves full steps (#4182)', async () => {
    vi.mocked(api.pipeline.getTemplate).mockResolvedValue({
      name: 'mtbf',
      display_name: 'MTBF 稳定性',
      specialty_key: 'mtbf',
      status: 'ready',
      requires_suite: true,
      description: 'MTBF template',
      pipeline_def: {
        lifecycle: {
          timeout_seconds: 604800,
          init: [
            { step_id: 'check_device', action: 'script:check_device', version: '1.0.2', timeout_seconds: 180, retry: 1, params: {} },
            { step_id: 'mtbf_setup', action: 'script:mtbf_setup', version: '1.4.2', timeout_seconds: 900, retry: 1, params: {} },
          ],
          patrol: {
            interval_seconds: 300,
            steps: [
              { step_id: 'mtbf_check', action: 'script:mtbf_check', version: '1.5.0', timeout_seconds: 60, retry: 0, params: {} },
            ],
          },
          teardown: [
            { step_id: 'mtbf_finish', action: 'script:mtbf_finish', version: '1.6.0', timeout_seconds: 600, retry: 1, params: {} },
          ],
        },
      },
    });
    vi.mocked(api.plans.create).mockResolvedValue({
      id: 202,
      name: 'MTBF-模板验证',
      specialty_key: 'mtbf',
      suite_name: 'MTBF-legacy',
      steps: [],
      created_at: '2026-11-26T00:00:00Z',
      updated_at: '2026-11-26T00:00:00Z',
    });

    renderPage('/orchestration/plans/new?template=mtbf');
    await waitFor(() => expect(api.pipeline.getTemplate).toHaveBeenCalledWith('mtbf'));
    await waitFor(() => expect(screen.getByTestId('plan-description-input')).toHaveValue('MTBF template'));

    fireEvent.change(screen.getByTestId('plan-name-input'), { target: { value: 'MTBF-模板验证' } });
    fireEvent.click(screen.getByTestId('bind-mtbf-suite'));
    fireEvent.click(screen.getByRole('button', { name: /创建/ }));

    await waitFor(() => expect(api.plans.create).toHaveBeenCalledTimes(1));
    const payload = vi.mocked(api.plans.create).mock.calls[0][0];
    expect(payload.specialty_key).toBe('mtbf');
    expect(payload.suite_name).toBe('MTBF-legacy');
    expect(payload.steps?.map((s) => `${s.stage}:${s.script_name}@${s.script_version}`)).toEqual([
      'init:check_device@1.0.2',
      'init:mtbf_setup@1.4.2',
      'patrol:mtbf_check@1.5.0',
      'teardown:mtbf_finish@1.6.0',
    ]);
  });

  it('clones an existing Plan into an independent draft via ?clone=42 without next_plan_id (#4182)', async () => {
    vi.mocked(api.plans.get).mockResolvedValue({
      id: 42,
      name: '原计划',
      description: '源描述',
      project_key: 'V552AA',
      specialty_key: 'monkey',
      suite_name: null,
      next_plan_id: 99,
      timeout_seconds: 86400,
      patrol_interval_seconds: 300,
      watcher_policy: { enabled: true },
      steps: [
        {
          id: 1,
          step_key: 'check_device',
          stage: 'init',
          sort_order: 0,
          script_name: 'check_device',
          script_version: '1.0.2',
          params: {},
          timeout_seconds: 180,
          retry: 1,
          enabled: true,
        },
      ],
      created_at: '2026-11-26T00:00:00Z',
      updated_at: '2026-11-26T00:00:00Z',
    });
    vi.mocked(api.plans.create).mockResolvedValue({
      id: 203,
      name: '原计划（副本）',
      specialty_key: 'monkey',
      steps: [],
      created_at: '2026-11-26T00:00:00Z',
      updated_at: '2026-11-26T00:00:00Z',
    });

    renderPage('/orchestration/plans/new?clone=42');
    await waitFor(() => expect(screen.getByTestId('plan-name-input')).toHaveValue('原计划（副本）'));

    fireEvent.click(screen.getByRole('button', { name: /创建/ }));
    await waitFor(() => expect(api.plans.create).toHaveBeenCalledTimes(1));
    expect(api.plans.update).not.toHaveBeenCalled();

    const payload = vi.mocked(api.plans.create).mock.calls[0][0];
    expect(payload.name).toBe('原计划（副本）');
    expect(payload.project_key).toBe('V552AA');
    expect(payload.specialty_key).toBe('monkey');
    expect(payload.next_plan_id).toBeNull();
    expect(payload.watcher_policy).toEqual({ enabled: true });
  });

  it('B19 W2-U3: 编辑器页头面包屑显示「测试方案」，且一键补齐先写草稿、确认保存后 PUT 落库', async () => {
    vi.mocked(api.plans.get).mockResolvedValue({
      id: 42,
      name: 'Monkey 待补齐',
      description: '',
      specialty_key: 'monkey',
      contract_warnings: [
        {
          code: 'missing_standard_prestep',
          severity: 'warning',
          script_name: 'log_prepare',
          stage: 'init',
          recommended_min_version: '1.2.0',
          message: '建议配置 log_prepare',
        },
      ],
      steps: [
        {
          id: 1,
          step_key: 'check_device',
          stage: 'init',
          sort_order: 0,
          script_name: 'check_device',
          script_version: '1.0.2',
          params: {},
          timeout_seconds: 180,
          retry: 1,
          enabled: true,
        },
      ],
      created_at: '2026-11-26T00:00:00Z',
      updated_at: '2026-11-26T00:00:00Z',
    });
    vi.mocked(api.plans.syncStandardPrestepsDraft).mockResolvedValue({
      specialty_key: 'monkey',
      applied: true,
      changed: true,
      steps: [
        {
          step_key: 'check_device',
          stage: 'init',
          sort_order: 0,
          script_name: 'check_device',
          script_version: '1.0.2',
          params: {},
          timeout_seconds: 180,
          stall_seconds: null,
          retry: 1,
          enabled: true,
        },
        {
          step_key: 'log_prepare',
          stage: 'init',
          sort_order: 1,
          script_name: 'log_prepare',
          script_version: '1.2.0',
          params: {},
          timeout_seconds: 120,
          stall_seconds: null,
          retry: 1,
          enabled: true,
        },
      ],
      changes: [
        {
          action: 'added',
          script_name: 'log_prepare',
          step_key: 'log_prepare',
          from_version: null,
          to_version: '1.2.0',
          reason: '补齐缺失的标准前置步骤 log_prepare@1.2.0',
        },
      ],
      contract_warnings: [],
    });
    vi.mocked(api.plans.update).mockResolvedValue({
      id: 42,
      name: 'Monkey 待补齐',
      specialty_key: 'monkey',
      contract_warnings: [],
      steps: [],
      created_at: '2026-11-26T00:00:00Z',
      updated_at: '2026-11-26T01:00:00Z',
    });

    renderPage('/orchestration/plans/42');
    expect(await screen.findByText('Monkey 待补齐')).toBeInTheDocument();
    expect(screen.getByText('测试方案')).toBeInTheDocument();
    expect(screen.getByTestId('mock-contract-warnings')).toHaveTextContent('1');

    fireEvent.click(screen.getByTestId('mock-sync-presteps-btn'));
    await waitFor(() => expect(api.plans.syncStandardPrestepsDraft).toHaveBeenCalledTimes(1));
    expect(api.plans.update).not.toHaveBeenCalled();
    expect(await screen.findByTestId('mock-sync-changes-count')).toHaveTextContent('1');
    expect(screen.queryByTestId('mock-contract-warnings')).not.toBeInTheDocument();
    expect(await screen.findByText('未保存')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /保存修改/ }));
    await waitFor(() => expect(api.plans.update).toHaveBeenCalledTimes(1));
    const payload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(payload.steps?.map((s) => `${s.script_name}@${s.script_version}`)).toEqual([
      'check_device@1.0.2',
      'log_prepare@1.2.0',
    ]);
  });
});
