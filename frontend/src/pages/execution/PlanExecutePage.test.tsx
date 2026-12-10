import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import PlanExecutePage from './PlanExecutePage';
import { formatAtomicProtectionLost } from './atomicProtectionLost';
import { api, ApiError, fetchAllDevices, fetchAllHosts, fetchAllPlans } from '@/utils/api';
import { hostKeys } from '@/utils/api/queryKeys';
import type { ParameterProjection } from '@/utils/api/types';

const PREVIEW_FINGERPRINT = `stp-l1-v3:${'ab'.repeat(32)}`;

function LocationSearchProbe() {
  const loc = useLocation();
  return <output data-testid="test-location-search">{loc.search}</output>;
}

// 合成服务端 L1 DTO；展示事实独立于列表返回的 raw Plan。
const SETTINGS_PROJECTION: ParameterProjection = {
  layer: 'L1',
  context: { plan_id: 7, read_at: '2026-10-10T00:00:00.000000Z', authority: 'test' },
  steps: [],
  plan_settings: [
    {
      path: ['patrol_interval_seconds'],
      label: '巡检间隔',
      meaning: '轮间等待。没有启用的 patrol 步骤时不适用；有启用的 patrol 步骤时必须填写。',
      unit: '秒',
      state: 'explicit',
      value: 60,
      sensitive: false,
      is_set: true,
    },
    {
      path: ['timeout_seconds'],
      label: '巡检时长',
      meaning: '各设备 init 完成后开始计时，轮前到点则正常完成，然后再 teardown。没有 patrol 时不适用。',
      unit: '秒',
      state: 'explicit',
      value: 90,
      sensitive: false,
      is_set: true,
    },
  ],
  watcher_policy: { note: '独立策略', items: [] },
  dispatch_decisions: [],
  safe_debug: {
    steps: [],
    plan_settings: { patrol_interval_seconds: 60, timeout_seconds: 90 },
    watcher_policy: {},
  },
};

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  toast: {
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    action: vi.fn(),
  },
}));

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
  };
});

vi.mock('@/hooks/useToast', () => ({
  useToast: () => mocks.toast,
}));

vi.mock('@/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return {
    ...actual,
    fetchAllHosts: vi.fn().mockResolvedValue([]),
    fetchAllDevices: vi.fn().mockResolvedValue([]),
    // #3147：计划选择器改走翻页拉全量
    fetchAllPlans: vi.fn().mockResolvedValue([]),
    api: {
      plans: {
        list: vi.fn(),
        previewRun: vi.fn(),
        run: vi.fn(),
        parameterProjection: vi.fn(),
        listSpecialties: vi.fn().mockResolvedValue([]),
      },
      projects: {
        listActive: vi.fn().mockResolvedValue([]),
      },
      planRuns: {
        list: vi.fn().mockResolvedValue([]),
        get: vi.fn(),
        retryDispatch: vi.fn(),
      },
      scripts: {
        list: vi.fn().mockResolvedValue([]),
      },
      devices: {
        list: vi.fn(),
      },
      hosts: {
        list: vi.fn(),
        get: vi.fn(),
      },
      jobs: {
        activeByDevice: vi.fn().mockResolvedValue([]),
      },
      resourcePools: {
        list: vi.fn().mockResolvedValue([]),
        available: vi.fn().mockResolvedValue([]),
      },
    },
  };
});

function renderPage({
  plans = [
    {
      id: 7,
      name: 'Smoke Plan',
      description: null,
      steps: [{ step_key: 'check_device' }],
      patrol_interval_seconds: 3600,
      timeout_seconds: 7200,
    },
  ],
  devices = [],
  plansFailure,
  devicesFailure,
  initialEntry = '/execution/plan-execute?plan=7',
  hosts = [],
  hostDetail = { id: 'h1', status: 'ONLINE', active_jobs: [] },
  activeJobs = undefined as any[] | undefined,
  activeJobsFailure,
  getHost,
  wifiPools = [] as any[],
  wifiPoolsFailure,
  projection,
  projectionFailure,
}: {
  plans?: any[];
  devices?: any[];
  plansFailure?: Error;
  devicesFailure?: Error;
  initialEntry?: string;
  hosts?: any[];
  hostDetail?: any;
  activeJobs?: any[];
  /** #3495：占用查询失败注入（守卫失败路径）。 */
  activeJobsFailure?: Error;
  getHost?: (id: string) => any | Promise<any>;
  wifiPools?: any[];
  wifiPoolsFailure?: Error;
  projection?: any;
  projectionFailure?: Error;
} = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  if (plansFailure) (fetchAllPlans as any).mockRejectedValue(plansFailure);
  else (fetchAllPlans as any).mockResolvedValue(plans);
  if (devicesFailure) (fetchAllDevices as any).mockRejectedValue(devicesFailure);
  else (fetchAllDevices as any).mockResolvedValue(devices);
  (api.plans.previewRun as any).mockResolvedValue({
    plan_name: 'Smoke Plan',
    device_count: 1,
    job_count: 1,
    total_steps: 1,
    confirmation_fingerprint: PREVIEW_FINGERPRINT,
    parameter_projection: {
      layer: 'L1',
      context: { read_at: '2026-10-10T00:00:00.000000Z', authority: 'preview' },
      steps: [],
      plan_settings: [],
      watcher_policy: { note: '独立策略', items: [] },
      dispatch_decisions: [],
      safe_debug: { steps: [], plan_settings: {}, watcher_policy: {} },
    },
  });
  (api.plans.parameterProjection as any).mockResolvedValue(projection ?? {
    layer: 'L1',
    context: { read_at: '2026-10-10T00:00:00.000000Z', authority: 'test' },
    steps: [],
    plan_settings: [],
    watcher_policy: { note: '独立策略', items: [] },
    dispatch_decisions: [],
    safe_debug: { steps: [], plan_settings: {}, watcher_policy: {} },
  });
  if (projectionFailure) (api.plans.parameterProjection as any).mockRejectedValue(projectionFailure);
  (api.plans.run as any).mockResolvedValue({ id: 88 });
  (fetchAllHosts as any).mockResolvedValue(hosts);
  if (getHost) {
    (api.hosts.get as any).mockImplementation(async (id: string) => getHost(id));
  } else {
    (api.hosts.get as any).mockResolvedValue(hostDetail);
  }
  const derivedActiveJobs =
    activeJobs ??
    (Array.isArray(hostDetail?.active_jobs) ? hostDetail.active_jobs : []);
  if (activeJobsFailure) {
    (api.jobs.activeByDevice as any).mockRejectedValue(activeJobsFailure);
  } else {
    (api.jobs.activeByDevice as any).mockResolvedValue(derivedActiveJobs);
  }
  (api.planRuns.retryDispatch as any).mockResolvedValue({ plan_run_id: 88, status: 'RUNNING' });
  (api.resourcePools.available as any).mockResolvedValue(wifiPools);
  if (wifiPoolsFailure) {
    (api.resourcePools.available as any).mockRejectedValue(wifiPoolsFailure);
  }

  return {
    ...render(
      <MemoryRouter initialEntries={[initialEntry]}>
        <QueryClientProvider client={queryClient}>
          <PlanExecutePage />
          <LocationSearchProbe />
        </QueryClientProvider>
      </MemoryRouter>,
    ),
    queryClient,
  };
}

async function goToDeviceStep() {
  // 等 plans query 落定后再进选机；默认切到表格以覆盖占用列/预检文案等既有断言。
  await screen.findByText(/启用步骤/);
  fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));
  fireEvent.click(await screen.findByRole('button', { name: '表格' }));
}

function selectFirstNode() {
  const node = screen.getAllByRole('button').find(button => /auto-|h1/.test(button.textContent ?? ''));
  if (node) fireEvent.click(node);
}

describe('PlanExecutePage host 维度新鲜度（#2599）', () => {
  it('host 记录缺失的节点判为「未知」而不是在线（fail-closed），且容量未知可见', async () => {
    // 现场形态（#2599）：页面挂载后新注册的主机不在 hostMap 里，旧判据
    // `!host || host.status === 'ONLINE'` 把「不知道」当真——新节点以健康绿点进入
    // 选机决策，容量核算又静默跳过。这条用例把两侧都钉住。
    renderPage({
      devices: [{ id: 1, serial: 'DEV-NEW', host_id: 'h-new', status: 'ONLINE' }],
      hosts: [],
    });
    await goToDeviceStep();

    await waitFor(() =>
      expect(screen.getByTitle('节点信息未知（主机记录缺失）')).toBeInTheDocument(),
    );
    expect(screen.queryByTitle('在线')).not.toBeInTheDocument();
    expect(screen.getByText(/台节点容量未知/)).toBeInTheDocument();
  });

  it('host 查询登记了与同页 devices/占用同频的 20s 轮询', async () => {
    // 现场形态：host 维度只在挂载时取一次——页面挂载后新注册/变更的主机在长驻的
    // 选机工作台上看不到（标签退化成内部 slug、在线判定 fail-open、容量核算忽略）。
    const { queryClient } = renderPage();
    await waitFor(() => expect(fetchAllHosts).toHaveBeenCalledWith(true));
    const hostQuery = queryClient.getQueryCache().find({ queryKey: hostKeys.retiredList() });
    // 缓存上的 options 类型面不含 refetchInterval（它在 observer 选项里），收窄后读
    const options = hostQuery?.options as { refetchInterval?: number } | undefined;
    expect(options?.refetchInterval).toBe(20_000);
  });
});

describe('PlanExecutePage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    (api.planRuns.list as any).mockResolvedValue([]);
    (api.planRuns.get as any).mockReset();
  });

  // #2385：0 台时空态只说「请先添加测试设备」，却没给出口；执行条还把空集画成
  // 绿色「0 版本 · 一致 ✓」——这一步的真实状态是「还没选机」。
  it('gives the empty device pool a link to /devices instead of a dead-end copy', async () => {
    renderPage();

    await screen.findByText(/启用步骤/);
    fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));

    expect(await screen.findByText('暂无设备')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /添加测试设备/ })).toHaveAttribute('href', '/devices');
    // 指挥条：空集按缺省态渲染，不再宣称「一致 ✓」
    expect(screen.getByText('版本 —')).toBeInTheDocument();
    expect(screen.queryByText(/一致/)).not.toBeInTheDocument();
  });

  it('keeps the page title and view-specific subtitle visible in selection phase', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await screen.findByText(/启用步骤/);
    fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));

    expect(screen.getByRole('heading', { name: '执行测试计划' })).toBeInTheDocument();
    expect(screen.getByText(/中区展示筛选结果候选池/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '表格' }));
    expect(screen.getByText(/表格用于明细核对/)).toBeInTheDocument();
  });

  it('就绪度必须拿到退役主机（includeRetired=true），否则退役门恒空转（#2053）', async () => {
    renderPage({
      hosts: [
        {
          id: 'auto-fdaf1d55e319',
          name: 'Retired-Host',
          ip: '192.0.2.55',
          status: 'ONLINE',
          extra: {},
          retired_at: '2026-09-13T00:00:00Z',
        },
      ],
      devices: [
        {
          id: 3001,
          serial: 'RETIRED01',
          model: 'Infinix_X6851',
          host_id: 'auto-fdaf1d55e319',
          status: 'ONLINE',
        },
      ],
    });

    await goToDeviceStep();

    // 关键断言：默认的 fetchAllHosts(false) 会被后端把退役主机
    // 过滤掉 → hostMap 查不到 → `retired_at` 门禁与「节点离线」都不会命中。
    await waitFor(() => expect(fetchAllHosts).toHaveBeenCalledWith(true));

    // 行为断言：退役主机上的 ONLINE 设备不得被算成「可用」（ready=false）。
    // 修复前 hostMap 查不到该主机 → retired 分支与「节点离线」分支都不命中 → 算成可用。
    // 页面级只钉「调用参数」——退役分支本身的判定由
    // `src/utils/planExecuteReadiness.test.ts` 覆盖；本用例补的正是 #2053 的
    // 缺口：调用方拿不到退役主机（默认 include_retired=false）→ 门恒空转。
    await waitFor(() => expect(fetchAllHosts).toHaveBeenCalledWith(true));
    expect(await screen.findByLabelText(/RETIRED01/i)).toBeInTheDocument();
  });

  it('disables BUSY devices and excludes them from available count', async () => {
    renderPage({
      devices: [
        {
          id: 2429,
          serial: '457854125444LMKJ',
          model: 'Infinix_X6851',
          host_id: 'auto-fdaf1d55e319',
          status: 'BUSY',
        },
        {
          id: 2430,
          serial: 'FREE123',
          model: 'Infinix_X6851',
          host_id: 'auto-fdaf1d55e319',
          status: 'ONLINE',
        },
      ],
    });

    await goToDeviceStep();

    const busyCheckbox = await screen.findByLabelText(/457854125444LMKJ/i);
    const freeCheckbox = screen.getByLabelText(/FREE123/i);

    expect(busyCheckbox).toBeDisabled();
    expect(screen.getByText(/已选 0 \/ 1 台可用/)).toBeInTheDocument();

    fireEvent.click(busyCheckbox);
    expect(screen.getByText(/已选 0 \/ 1 台可用/)).toBeInTheDocument();

    fireEvent.click(freeCheckbox);
    expect(screen.getByText(/已选 1 \/ 1 台可用/)).toBeInTheDocument();
  });

  // #786：后端不产出 `schedulable`（DeviceOut 全仓零产出），原用例断言的是生产
  // 不可能发生的行为（「后端准入覆盖 status」）。改为锁定真实准入规则：只有 ONLINE 可选。
  it('admits devices by status: only ONLINE is selectable（#786）', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'ONLINE-OK', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'BUSY-BLOCKED', host_id: 'h1', status: 'BUSY' },
      ],
    });

    await goToDeviceStep();

    expect(await screen.findByLabelText(/ONLINE-OK/)).not.toBeDisabled();
    expect(screen.getByLabelText(/BUSY-BLOCKED/)).toBeDisabled();
    expect(screen.getByText(/已选 0 \/ 1 台可用/)).toBeInTheDocument();
  });

  it('renders Plan query failure instead of an empty selector', async () => {
    renderPage({ plansFailure: new Error('plans unavailable') });

    expect(await screen.findByText('加载 Plan 失败')).toBeInTheDocument();
    expect(screen.getByText('plans unavailable')).toBeInTheDocument();
  });

  it('rejects zero-step plans before preview', async () => {
    renderPage({
      plans: [{
        id: 7,
        name: 'Empty Plan',
        description: null,
        steps: [],
      }],
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    expect(screen.queryByRole('button', { name: /生成执行预览/ })).not.toBeInTheDocument();
    expect(await screen.findByText(/没有已启用步骤/)).toBeInTheDocument();
    expect(api.plans.previewRun).not.toHaveBeenCalled();
  });

  it('freezes preview device IDs for the confirmed run', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    await screen.findByText(/预览已生成并冻结 1 台设备/);

    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));

    await waitFor(() => {
      expect(api.plans.run).toHaveBeenCalledWith(7, {
        device_ids: [1],
        confirmation_fingerprint: PREVIEW_FINGERPRINT,
      });
    });
  });

  it('offers detail navigation and retry for a 503 with plan_run_id', async () => {
    const error = new ApiError('DISPATCH_QUEUE_UNAVAILABLE', 'SAQ unavailable', {
      status: 503,
      details: {
        code: 'DISPATCH_QUEUE_UNAVAILABLE',
        message: 'SAQ unavailable',
        retryable: true,
        plan_run_id: 91,
      },
    });
    (api.plans.run as any).mockRejectedValueOnce(error);
    (api.planRuns.retryDispatch as any).mockResolvedValueOnce({
      plan_run_id: 91,
      status: 'RUNNING',
    });
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    fireEvent.click(await screen.findByRole('button', { name: /确认发起/ }));

    expect(await screen.findByText('PlanRun #91 派发失败')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /重试派发/ }));

    await waitFor(() => expect(api.planRuns.retryDispatch).toHaveBeenCalledWith(91));
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs/91');
  });

  it('prefills rerun devices from ?devices= and reports unavailable ones', async () => {
    renderPage({
      initialEntry: '/execution/plan-execute?plan=7&devices=1,2,999',
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'BUSY' },
      ],
    });

    // 恢复 1 台可调度样机后自动跳到选机工作台
    expect(await screen.findByText('已选样机 Minimap')).toBeInTheDocument();
    expect(screen.getByText(/已选 1 台/)).toBeInTheDocument();
    expect(mocks.toast.info).toHaveBeenCalledWith(
      expect.stringContaining('DEV-2'),
    );
    expect(mocks.toast.info).toHaveBeenCalledWith(
      expect.stringContaining('#999'),
    );
  });

  it('stays on selection flow when no rerun device is available', async () => {
    renderPage({
      initialEntry: '/execution/plan-execute?plan=7&devices=2',
      devices: [{ id: 2, serial: 'DEV-2', host_id: 'h1', status: 'BUSY' }],
    });

    expect(await screen.findByText('选择测试计划')).toBeInTheDocument();
    await waitFor(() => {
      expect(mocks.toast.info).toHaveBeenCalledWith(expect.stringContaining('DEV-2'));
    });
    // 第 0 步不显示设备计数；进入样机选择后计数为 0
    expect(screen.queryByText(/已选 0 台/)).not.toBeInTheDocument();
    await goToDeviceStep();
    expect(await screen.findByText(/已选 0 台/)).toBeInTheDocument();
  });

  it('surfaces host capacity and per-device occupancy for the selected node', async () => {
    renderPage({
      hosts: [{
        id: 'h1',
        name: null,
        ip: null,
        status: 'ONLINE',
        capacity: { active_jobs: 3, active_devices: 3, online_healthy_devices: 5 },
        health: { status: 'DEGRADED', reasons: ['disk 90%'] },
      }],
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'BUSY' },
      ],
      hostDetail: {
        id: 'h1',
        status: 'ONLINE',
        active_jobs: [{ id: 9, device_id: 2, plan_run_id: 55, status: 'RUNNING' }],
      },
    });

    await goToDeviceStep();
    selectFirstNode();

    expect(await screen.findByText(/忙 3/)).toBeInTheDocument();
    const occupancyLink = await screen.findByText('执行中 · PlanRun #55');
    expect(occupancyLink).toHaveAttribute('href', '/execution/plan-runs/55');
  });

  it('shows occupancy links in all-nodes view via active-by-device API', async () => {
    renderPage({
      hosts: [
        { id: 'h1', ip: '192.0.2.143', status: 'ONLINE' },
        { id: 'h2', ip: '192.0.2.192', status: 'ONLINE' },
      ],
      devices: [
        { id: 1, serial: 'DEV-FREE', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-BUSY', host_id: 'h2', status: 'BUSY' },
      ],
      activeJobs: [{ id: 11, device_id: 2, plan_run_id: 77, status: 'RUNNING' }],
    });

    await goToDeviceStep();
    // 全部节点视图：不钻取节点也应看到占用跳转
    expect(await screen.findByText('执行中 · PlanRun #77')).toBeInTheDocument();
    expect(screen.getByLabelText(/DEV-FREE/)).toBeInTheDocument();
  });

  // ── #3495：派发前两个守卫查询失败不得被读成「确定事实」─────────────
  // 占用查询失败 → 不得把「查不到」画成全部空闲；重复检测失败 → 不得静默
  // （与「没有重复」不可分）。两处都只提示 + 重试，不阻断派发。

  it('占用查询失败时选机界面出现「占用未知」提示，且不阻断派发（#3495）', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
      activeJobsFailure: new Error('jobs unavailable'),
    });

    await screen.findByText(/启用步骤/);
    fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));

    // 矩阵视图（默认）：提示可见，替代「全部设备空闲」的假象
    expect(await screen.findByTestId('occupancy-unknown-hint')).toHaveTextContent(
      '设备占用信息加载失败，无法确认是否空闲',
    );

    // 表格视图同样不得沉默
    fireEvent.click(await screen.findByRole('button', { name: '表格' }));
    expect(await screen.findByTestId('occupancy-unknown-hint')).toBeInTheDocument();

    // 只提示、不阻断：仍可选中 → 预览 → 确认发起
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(await screen.findByRole('button', { name: /生成执行预览/ }));
    expect(await screen.findByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /确认发起/ })).toBeEnabled();
  });

  it('重复检测查询失败时驾驶舱出现「检查不可用」提示，且不阻断派发（#3495）', async () => {
    const startedAt = new Date().toISOString();
    (api.planRuns.list as any).mockResolvedValue([
      {
        id: 9100,
        plan_id: 7,
        status: 'RUNNING',
        run_type: 'MANUAL',
        started_at: startedAt,
        result_summary: { total: 4 },
      },
    ]);
    // 列表缺 dispatch_device_ids → 需要 get 明细；明细失败即重复检测失败
    (api.planRuns.get as any).mockRejectedValue(new Error('detail unavailable'));
    renderPage({
      devices: [
        { id: 1, serial: 'D1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'D2', host_id: 'h1', status: 'ONLINE' },
        { id: 3, serial: 'D3', host_id: 'h1', status: 'ONLINE' },
        { id: 4, serial: 'D4', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    for (const serial of ['D1', 'D2', 'D3', 'D4']) {
      fireEvent.click(await screen.findByRole('checkbox', { name: new RegExp(serial) }));
    }
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

    const hint = await screen.findByTestId('duplicate-check-unavailable-hint');
    expect(hint).toHaveTextContent('重复发起检查不可用');
    expect(within(hint).getByRole('button', { name: '重试' })).toBeInTheDocument();
    // 失败态与「没有重复」可区分：空白成功态（无横幅）不得冒充
    expect(screen.queryByTestId('duplicate-launch-banner')).not.toBeInTheDocument();

    // 只提示、不阻断
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    expect(await screen.findByText(/预览已生成并冻结 4 台设备/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /确认发起/ })).toBeEnabled();
  });

  it('refetch 失败保留旧重复命中时，失败提示优先于旧横幅（#3495 复核修订）', async () => {
    const startedAt = new Date().toISOString();
    (api.planRuns.list as any).mockResolvedValue([
      {
        id: 9300,
        plan_id: 7,
        status: 'RUNNING',
        run_type: 'MANUAL',
        started_at: startedAt,
        result_summary: { total: 4 }, // 缺 dispatch_device_ids → 每次求值都要 get 明细
      },
    ]);
    (api.planRuns.get as any).mockResolvedValue({
      id: 9300,
      plan_id: 7,
      status: 'RUNNING',
      run_type: 'MANUAL',
      started_at: startedAt,
      run_context: { dispatch_device_ids: [1, 2, 3, 9] },
    });
    const { queryClient } = renderPage({
      devices: [
        { id: 1, serial: 'D1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'D2', host_id: 'h1', status: 'ONLINE' },
        { id: 3, serial: 'D3', host_id: 'h1', status: 'ONLINE' },
        { id: 4, serial: 'D4', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    for (const serial of ['D1', 'D2', 'D3', 'D4']) {
      fireEvent.click(await screen.findByRole('checkbox', { name: new RegExp(serial) }));
    }
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

    // 首次求值成功命中：旧横幅可见（这正是 refetch 后必须让位的 last successful data）
    expect(await screen.findByTestId('duplicate-launch-banner')).toHaveTextContent('#9300');

    // 同一 query key 的 refetch 失败——TanStack v5 保留上次成功 data 且 isError=true
    (api.planRuns.get as any).mockRejectedValue(new Error('refetch failed'));
    await act(async () => {
      await queryClient.refetchQueries({
        predicate: (query) => query.queryKey[0] === 'plan-execute-duplicate',
      });
    });

    // 失败态优先：出现「检查不可用」+ 重试，旧命中不得冒充当前检查结果
    const hint = await screen.findByTestId('duplicate-check-unavailable-hint');
    expect(hint).toHaveTextContent('重复发起检查不可用');
    expect(within(hint).getByRole('button', { name: '重试' })).toBeInTheDocument();
    expect(screen.queryByTestId('duplicate-launch-banner')).not.toBeInTheDocument();
  });

  it('两个守卫查询成功且为空时不出现失败提示（#3495）', async () => {
    const startedAt = new Date().toISOString();
    (api.planRuns.list as any).mockResolvedValue([
      {
        id: 9200,
        plan_id: 7,
        status: 'SUCCESS',
        run_type: 'MANUAL',
        started_at: startedAt,
        run_context: { dispatch_device_ids: [9, 10, 11, 12] },
      },
    ]);
    renderPage({
      devices: [
        { id: 1, serial: 'D1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'D2', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    // 占用查询成功且为空（无占用）→ 不出现占用未知提示
    expect(screen.queryByTestId('occupancy-unknown-hint')).not.toBeInTheDocument();

    fireEvent.click(await screen.findByRole('checkbox', { name: /D1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    await screen.findByTestId('dispatch-cockpit');

    // 重复检测成功且无匹配 → 既无「不可用」提示，也无重复横幅
    expect(screen.queryByTestId('duplicate-check-unavailable-hint')).not.toBeInTheDocument();
    expect(screen.queryByTestId('duplicate-launch-banner')).not.toBeInTheDocument();
  });

  it('warns when selected devices exceed host effective_slots', async () => {
    renderPage({
      hosts: [{
        id: 'h1',
        ip: '192.0.2.143',
        status: 'ONLINE',
        capacity: {
          active_jobs: 1,
          active_devices: 1,
          online_healthy_devices: 3,
          effective_slots: 1,
          available_slots: 2,
        },
      }],
      devices: [
        { id: 1, serial: 'DEV-A', host_id: 'h1', status: 'ONLINE', model: 'M1', build_display_id: 'V1' },
        { id: 2, serial: 'DEV-B', host_id: 'h1', status: 'ONLINE', model: 'M1', build_display_id: 'V1' },
      ],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-A/));
    fireEvent.click(await screen.findByLabelText(/DEV-B/));
    expect(await screen.findByText(/1 个节点超选/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    expect(await screen.findByText(/1 立即 · 1 将排队/)).toBeInTheDocument();
    expect(screen.getByText(/不是 PlanRun 级 QUEUED 准入/)).toBeInTheDocument();
  });

  it('does not warn when effective_slots is missing', async () => {
    renderPage({
      hosts: [{
        id: 'h1',
        ip: '192.0.2.143',
        status: 'ONLINE',
        capacity: { active_jobs: 0, active_devices: 0, online_healthy_devices: 2 },
      }],
      devices: [
        { id: 1, serial: 'DEV-A', host_id: 'h1', status: 'ONLINE', model: 'M1', build_display_id: 'V1' },
        { id: 2, serial: 'DEV-B', host_id: 'h1', status: 'ONLINE', model: 'M1', build_display_id: 'V1' },
      ],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-A/));
    fireEvent.click(await screen.findByLabelText(/DEV-B/));
    expect(screen.queryByText(/节点超选/)).not.toBeInTheDocument();
  });

  it('shows all-nodes device table and selects across hosts', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'A-1', host_id: 'h1', status: 'ONLINE', model: 'M1', build_display_id: 'V1' },
        { id: 2, serial: 'B-1', host_id: 'h2', status: 'ONLINE', model: 'M2', build_display_id: 'V2' },
        { id: 3, serial: 'B-BUSY', host_id: 'h2', status: 'BUSY', model: 'M2', build_display_id: 'V2' },
      ],
    });

    await goToDeviceStep();

    expect(await screen.findByRole('button', { name: /全部节点/ })).toBeInTheDocument();
    expect(screen.getByLabelText(/A-1/)).toBeInTheDocument();
    expect(screen.getByLabelText(/B-1/)).toBeInTheDocument();
    expect(screen.queryByText('请先从左侧选择一个节点')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /全选筛选 \(2\)/ }));
    expect(screen.getByText(/已选 2 \/ 2 台可用/)).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: /A-1/ })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: /B-1/ })).toBeChecked();
  });

  it('shows registered L1 setting labels, meanings and values even when raw Plan differs', async () => {
    renderPage({
      plans: [{
        id: 7,
        name: 'Smoke Plan',
        description: null,
        steps: [{ step_key: 'check_device' }],
        patrol_interval_seconds: 3600,
        timeout_seconds: 125,
      }],
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
      projection: SETTINGS_PROJECTION,
    });

    const settings = within(await screen.findByTestId('parameter-plan-settings'));
    const rows = settings.getAllByTestId('parameter-item');
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText('巡检间隔')).toBeInTheDocument();
    expect(
      within(rows[0]).queryByText(
        '轮间等待。没有启用的 patrol 步骤时不适用；有启用的 patrol 步骤时必须填写。',
      ),
    ).not.toBeInTheDocument();
    expect(within(rows[0]).getByRole('button', { name: '巡检间隔的说明' })).toBeInTheDocument();
    expect(within(rows[0]).getByTestId('parameter-value')).toHaveTextContent(/^60$/);
    expect(within(rows[1]).getByText('巡检时长')).toBeInTheDocument();
    expect(
      within(rows[1]).queryByText(
        '各设备 init 完成后开始计时，轮前到点则正常完成，然后再 teardown。没有 patrol 时不适用。',
      ),
    ).not.toBeInTheDocument();
    expect(within(rows[1]).getByRole('button', { name: '巡检时长的说明' })).toBeInTheDocument();
    expect(within(rows[1]).getByTestId('parameter-value')).toHaveTextContent(/^90$/);
    expect(settings.queryByText('3600')).not.toBeInTheDocument();
    expect(settings.queryByText('125')).not.toBeInTheDocument();
    expect(screen.queryByText(/巡检周期：1h 0m/)).not.toBeInTheDocument();
    expect(screen.queryByText(/巡检时长：2m 5s/)).not.toBeInTheDocument();

    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

    expect(await screen.findByRole('button', { name: '编辑 Plan' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '巡检周期说明' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '巡检时长说明' })).not.toBeInTheDocument();
    expect(screen.getByTestId('dispatch-parameter-list')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '编辑 Plan' }));
    expect(mocks.navigate).toHaveBeenCalledWith('/orchestration/plans/7');
  });

  it.each(['empty', 'failed'] as const)('does not rebuild local timing summaries when L1 projection is %s', async (state) => {
    renderPage({
      plans: [{
        id: 7,
        name: 'Smoke Plan',
        description: null,
        steps: [{ step_key: 'check_device' }],
        patrol_interval_seconds: 3600,
        timeout_seconds: 125,
      }],
      projectionFailure: state === 'failed' ? new Error('projection unavailable') : undefined,
    });

    await screen.findByText(/启用步骤/);
    if (state === 'failed') {
      expect(await screen.findByTestId('parameter-projection-unavailable')).toHaveTextContent('参数清单不可用');
      expect(screen.queryByTestId('parameter-plan-settings')).not.toBeInTheDocument();
    } else {
      expect(await screen.findByTestId('parameter-plan-settings')).toBeEmptyDOMElement();
    }
    expect(screen.queryByText(/巡检周期：1h 0m/)).not.toBeInTheDocument();
    expect(screen.queryByText(/巡检时长：2m 5s/)).not.toBeInTheDocument();
    expect(screen.queryByText('巡检间隔')).not.toBeInTheDocument();
    expect(screen.queryByText('巡检时长')).not.toBeInTheDocument();
  });

  it('falls back to device step when selection is cleared on later steps', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    expect(await screen.findByTestId('dispatch-cockpit')).toBeInTheDocument();

    // 清空选择需二次确认
    fireEvent.click(screen.getByRole('button', { name: '清空选择' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '确认清空' }));

    await waitFor(() => {
      expect(screen.getByText('已选样机 Minimap')).toBeInTheDocument();
    });
    expect(mocks.toast.info).toHaveBeenCalledWith('已无选中样机，已返回样机选择');
  });

  it('offers undo when removing a device via minimap hover remove control', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-1/));
    expect(screen.getByText(/已选 1 台/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '移除已选设备 DEV-1' }));
    expect(screen.getByText(/已选 0 台/)).toBeInTheDocument();
    expect(mocks.toast.action).toHaveBeenCalledWith(
      '已移除 1 台样机',
      expect.objectContaining({ label: '撤销' }),
    );

    // 撤销后恢复选中
    const [, options] = mocks.toast.action.mock.calls[0];
    options.onClick();
    await waitFor(() => {
      expect(screen.getByText(/已选 1 台/)).toBeInTheDocument();
    });
    expect(screen.getByRole('checkbox', { name: /DEV-1/ })).toBeChecked();
  });

  it('locates a selected device from minimap without removing it', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE', build_display_id: 'V104' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE', build_display_id: 'V103' },
      ],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-1/));
    fireEvent.click(screen.getByRole('button', { name: 'V103' }));
    expect(screen.getByTestId('active-filter-chips')).toHaveTextContent('版本:V103');

    fireEvent.click(screen.getByRole('button', { name: /定位已选设备 DEV-1/ }));
    await waitFor(() => {
      expect(mocks.toast.info).toHaveBeenCalledWith('已清除筛选以定位该样机');
    });
    expect(screen.getByText(/已选 1 台/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /定位已选设备 DEV-1/ })).toBeInTheDocument();
  });

  it('marks blocked minimap tiles with pattern legend and locate aria-label', async () => {
    renderPage({
      hosts: [{ id: 'h1', ip: '192.0.2.143', status: 'OFFLINE' }],
      devices: [{
        id: 1,
        serial: 'DEV-BLOCK',
        host_id: 'h1',
        status: 'ONLINE',
        adb_connected: false,
        adb_state: 'offline',
      }],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-BLOCK/));
    expect(screen.getByText(/已选阻塞（斜纹/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /定位已选设备 DEV-BLOCK 阻塞/ })).toBeInTheDocument();
  });

  it('serializes active filters into URL and clears via chips', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE', build_display_id: 'V104', model: 'ELA', tags: ['回归'] },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE', build_display_id: 'V103', model: 'X200' },
      ],
      hosts: [{ id: 'h1', ip: '10.0.0.1', status: 'ONLINE' }],
      initialEntry: '/execution/plan-execute?plan=7&version=V104&ready=1&view=matrix',
    });

    await goToDeviceStep();
    const chips = await screen.findByTestId('active-filter-chips');
    expect(chips).toHaveTextContent('版本:V104');
    expect(chips).toHaveTextContent('仅就绪');

    fireEvent.click(screen.getByRole('button', { name: '清除筛选 版本:V104' }));
    await waitFor(() => {
      expect(screen.getByTestId('active-filter-chips')).not.toHaveTextContent('版本:V104');
    });
    expect(screen.getByTestId('active-filter-chips')).toHaveTextContent('仅就绪');
  });

  it('copies selected serials to clipboard', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });

    renderPage({
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-1/));
    fireEvent.click(await screen.findByLabelText(/DEV-2/));
    fireEvent.click(screen.getByRole('button', { name: /复制 serials/ }));

    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith('DEV-1\nDEV-2');
    });
    expect(mocks.toast.success).toHaveBeenCalledWith('已复制 2 个 serial');
  });

  // ── 执行时可选 WiFi ────────────────────────────────────────────────
  // 需求：缺省不连接，但保留连接选项。凭据来自资源池，不在发起弹窗里明文填写。

  const WIFI_POOLS = [
    { id: 3, name: 'office-5G', resource_type: 'wifi', config: { ssid: 'office-5G' },
      max_concurrent_devices: 50, host_group: null, is_active: true },
    { id: 4, name: 'lab-test', resource_type: 'wifi', config: { ssid: 'lab-test-2.4G' },
      max_concurrent_devices: 50, host_group: null, is_active: true },
  ];

  async function goToDispatchWithWifi(wifiPools: any[]) {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
      wifiPools,
    });
    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    await screen.findByTestId('dispatch-cockpit');
  }

  it('defaults to not connecting network and omits network_pool_id from the run payload', async () => {
    await goToDispatchWithWifi(WIFI_POOLS);

    expect((await screen.findByLabelText(/不连接/)) as HTMLInputElement).toBeChecked();

    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    await screen.findByText(/预览已生成并冻结 1 台设备/);
    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));

    await waitFor(() => expect(api.plans.run).toHaveBeenCalled());
    expect((api.plans.run as any).mock.calls[0][1]).not.toHaveProperty('network_pool_id');
    expect((api.plans.run as any).mock.calls[0][1]).not.toHaveProperty('wifi_pool_id');
  });

  it('sends the chosen network_pool_id when the operator picks a WiFi network pool and ignores legacy usb_net pools', async () => {
    const MIXED_POOLS = [
      ...WIFI_POOLS,
      {
        id: 12,
        name: 'usbnet-dir-1',
        resource_type: 'usb_net',
        config: { egress: 'direct', bridge_name: 'br-stpusb-dir', subnet_cidr: '10.200.0.0/22' },
        max_concurrent_devices: 8,
        host_group: null,
        is_active: true,
      },
    ];
    await goToDispatchWithWifi(MIXED_POOLS);

    expect(screen.queryByLabelText(/usbnet-dir-1/)).not.toBeInTheDocument();
    expect(screen.getAllByText('WiFi').length).toBeGreaterThan(0);

    fireEvent.click(await screen.findByLabelText(/office-5G/));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    await screen.findByText(/预览已生成并冻结 1 台设备/);
    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));

    await waitFor(() => expect(api.plans.run).toHaveBeenCalled());
    expect((api.plans.run as any).mock.calls[0][1].network_pool_id).toBe(3);
  });

  it('never asks for a password in the dispatch form', async () => {
    await goToDispatchWithWifi(WIFI_POOLS);
    expect(screen.queryByLabelText(/密码/)).not.toBeInTheDocument();
  });

  it('points to the network supply page when no matching network pool is configured', async () => {
    await goToDispatchWithWifi([]);

    expect(await screen.findByLabelText(/不连接/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/office-5G/)).not.toBeInTheDocument();
    expect(screen.getByText(/尚未配置符合当前 Plan 约束的网络供给池/)).toBeInTheDocument();
  });

  it('keeps preview confirmation inline without reopening a dialog', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));

    expect(await screen.findByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /确认发起/ })).toBeEnabled();
  });

  it('hides device counters on the plan step and shows them from device step', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await screen.findByText(/启用步骤/);
    expect(screen.queryByText(/已选 0 台/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '清空选择' })).not.toBeInTheDocument();

    await goToDeviceStep();
    expect(await screen.findByText(/已选 0 台/)).toBeInTheDocument();
  });

  it('sorts node sidebar by numeric IP with unassigned last', async () => {
    renderPage({
      hosts: [
        { id: 'h2', ip: '198.51.100.124', name: null, status: 'ONLINE' },
        { id: 'h1', ip: '192.0.2.103', name: null, status: 'ONLINE' },
      ],
      devices: [
        { id: 1, serial: 'A-1', host_id: 'h2', status: 'ONLINE' },
        { id: 2, serial: 'B-1', host_id: 'h1', status: 'ONLINE' },
        { id: 3, serial: 'C-1', host_id: null, status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    await screen.findByLabelText(/A-1/);

    const nodeLabels = screen.getAllByRole('button')
      .map(button => button.querySelector('.font-mono')?.textContent ?? '')
      .filter(Boolean);
    expect(nodeLabels).toEqual(['192.0.2.103', '198.51.100.124', '未分配节点']);
  });

  it('restores draft selection and step after a remount', async () => {
    const first = renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });
    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-1/));
    expect(await screen.findByText(/已选 1 台/)).toBeInTheDocument();

    // 等防抖写入落盘（停在选机态）
    await waitFor(() => {
      const raw = sessionStorage.getItem('stp.planExecute.draft.v2');
      expect(raw).toBeTruthy();
      const draft = JSON.parse(raw as string);
      expect(draft.deviceIds).toEqual([1]);
      expect(draft.phase).toBe('select');
    });
    first.unmount();

    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });
    // 设备集与步骤均恢复：直接进入选机工作台且计数为 1
    expect(await screen.findByText('已选样机 Minimap')).toBeInTheDocument();
    expect(screen.getByText(/已选 1 台/)).toBeInTheDocument();
  });

  it('prefers URL devices over the draft and overwrites it', async () => {
    sessionStorage.setItem('stp.planExecute.draft.v2', JSON.stringify({
      planId: 7,
      deviceIds: [2],
      phase: 'select',
      view: 'table',
      deviceFilter: '',
      deviceVersionFilter: 'all',
      deviceHostFilter: 'all',
      deviceModelFilter: 'all',
    }));
    renderPage({
      initialEntry: '/execution/plan-execute?plan=7&devices=1',
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    // URL 预填生效：仅 DEV-1 被恢复并跳到选机工作台
    expect(await screen.findByText('已选样机 Minimap')).toBeInTheDocument();
    expect(screen.getByText(/已选 1 台/)).toBeInTheDocument();

    // 切到表格核对：DEV-1 选中、DEV-2 未选（草稿 [2] 被忽略）
    fireEvent.click(screen.getByRole('button', { name: '表格' }));
    expect(await screen.findByRole('checkbox', { name: /DEV-1/ })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: /DEV-2/ })).not.toBeChecked();
  });

  it('keeps URL plan authoritative while restoring draft devices', async () => {
    sessionStorage.setItem('stp.planExecute.draft.v2', JSON.stringify({
      planId: 99,
      deviceIds: [1],
      phase: 'select',
      view: 'table',
      deviceFilter: '',
      deviceVersionFilter: 'all',
      deviceHostFilter: 'all',
      deviceModelFilter: 'all',
    }));
    renderPage({
      initialEntry: '/execution/plan-execute?plan=7',
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    // 恢复后直接落在样机选择且 DEV-1 选中（跳转守卫要求 plan=7 有效）
    expect(await screen.findByRole('checkbox', { name: /DEV-1/ })).toBeChecked();
    // 回到计划配置确认 URL plan=7 生效（草稿 planId=99 被忽略）
    fireEvent.click(screen.getByRole('button', { name: /Plan ·/ }));
    expect(await screen.findByText(/启用步骤/)).toBeInTheDocument();
  });

  it('clears the draft after a successful launch and on cancel', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });
    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    await screen.findByText(/预览已生成并冻结 1 台设备/);
    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));

    await waitFor(() => expect(api.plans.run).toHaveBeenCalled());
    expect(sessionStorage.getItem('stp.planExecute.draft.v2')).toBeNull();
  });

  it('keeps the draft when dispatch fails with 503', async () => {
    const error = new ApiError('DISPATCH_QUEUE_UNAVAILABLE', 'SAQ unavailable', {
      status: 503,
      details: { code: 'DISPATCH_QUEUE_UNAVAILABLE', message: 'SAQ unavailable', retryable: true, plan_run_id: 91 },
    });
    (api.plans.run as any).mockRejectedValueOnce(error);
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });
    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-1/));
    // 等防抖写入落盘后再发起
    await waitFor(() => {
      const raw = sessionStorage.getItem('stp.planExecute.draft.v2');
      expect(raw).toBeTruthy();
      expect(JSON.parse(raw as string).deviceIds).toEqual([1]);
    });
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    fireEvent.click(await screen.findByRole('button', { name: /确认发起/ }));

    expect(await screen.findByText('PlanRun #91 派发失败')).toBeInTheDocument();
    const raw = sessionStorage.getItem('stp.planExecute.draft.v2');
    expect(raw).toBeTruthy();
    expect(JSON.parse(raw as string).deviceIds).toEqual([1]);
  });

  it('shows the host node column in the device table', async () => {
    renderPage({
      hosts: [{ id: 'h1', ip: '192.0.2.103', name: null, status: 'ONLINE' }],
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: null, status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    expect(await screen.findByRole('columnheader', { name: '节点' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: '192.0.2.103' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: '未分配节点' })).toBeInTheDocument();
  });

  it('shows readiness reasons before any selection', async () => {
    renderPage({
      hosts: [{ id: 'h1', ip: null, name: null, status: 'ONLINE' }],
      devices: [
        { id: 1, serial: 'DEV-OK', host_id: 'h1', status: 'ONLINE', adb_connected: true, adb_state: 'device' },
        { id: 2, serial: 'DEV-ADB', host_id: 'h1', status: 'ONLINE', adb_connected: false, adb_state: 'offline' },
      ],
    });

    await goToDeviceStep();
    // 未勾选即见阻塞原因与就绪状态，「选择后检查」不再出现
    expect(await screen.findByText('ADB offline')).toBeInTheDocument();
    expect(screen.getByText('就绪')).toBeInTheDocument();
    expect(screen.queryByText('选择后检查')).not.toBeInTheDocument();
  });

  it('filters devices by tags for pool-based selection', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'DEV-SMOKE', host_id: 'h1', status: 'ONLINE', tags: ['smoke'] },
        { id: 2, serial: 'DEV-REG', host_id: 'h1', status: 'ONLINE', tags: ['regression'] },
        { id: 3, serial: 'DEV-NONE', host_id: 'h1', status: 'ONLINE', tags: [] },
      ],
    });

    await goToDeviceStep();
    expect(await screen.findByLabelText(/DEV-SMOKE/)).toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /全部标签/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'regression' }));
    // 多选菜单保持展开（preventDefault），关闭后再断言（modal 模式会使主区域 inert）
    await user.keyboard('{Escape}');

    expect(screen.queryByLabelText(/DEV-SMOKE/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/DEV-NONE/)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/DEV-REG/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /全选筛选 \(1\)/ })).toBeInTheDocument();
  });

  it('matches serial search case-insensitively', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'AbC-123', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'OTHER', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    const search = await screen.findByPlaceholderText('搜索 serial…');
    fireEvent.change(search, { target: { value: 'abc' } });

    expect(await screen.findByLabelText(/AbC-123/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/OTHER/)).not.toBeInTheDocument();
  });

  it('passes optional run note into launch payload and preview', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

    const note = await screen.findByLabelText(/执行备注/);
    fireEvent.change(note, { target: { value: '  sprint4 smoke  ' } });

    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    expect(await screen.findByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();
    expect(note).toHaveValue('  sprint4 smoke  ');

    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));
    await waitFor(() => {
      expect(api.plans.run).toHaveBeenCalledWith(7, {
        device_ids: [1],
        note: 'sprint4 smoke',
        confirmation_fingerprint: PREVIEW_FINGERPRINT,
      });
    });
  });

  it('disables preview button while preview request is in flight', async () => {
    let resolvePreview!: (value: unknown) => void;
    (api.plans.previewRun as any).mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePreview = resolve;
      }),
    );
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));

    expect(await screen.findByRole('button', { name: /预览中/ })).toBeDisabled();
    resolvePreview({
      plan_name: 'Smoke Plan',
      device_count: 1,
      job_count: 1,
      total_steps: 1,
      device_ids: [1],
    });
    expect(await screen.findByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();
  });

  it('discards a stale in-flight preview after the device selection changes (#819)', async () => {
    let resolvePreview!: (value: unknown) => void;
    (api.plans.previewRun as any).mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePreview = resolve;
      }),
    );
    renderPage({
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('checkbox', { name: /DEV-2/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));

    // 在途期间返回修改并移除 DEV-2：previewResetKey 变化使本次请求作废
    fireEvent.click(screen.getByRole('button', { name: /返回修改/ }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-2/ }));
    expect(await screen.findByText(/已选 1 \/ 2 台可用/)).toBeInTheDocument();

    // 旧响应此刻才到达，且携带已被移除的 DEV-2
    resolvePreview({
      plan_name: 'Smoke Plan',
      device_count: 2,
      job_count: 2,
      total_steps: 1,
      device_ids: [1, 2],
    });

    // 再进派发阶段：旧预览不得复活（「确认发起」只在本次预览结果上可用）
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    const previewButton = await screen.findByRole('button', { name: /生成执行预览/ });
    expect(screen.queryByText(/预览已生成并冻结/)).not.toBeInTheDocument();
    expect(mocks.toast.info).not.toHaveBeenCalledWith(expect.stringContaining('预览已生成'));

    // 重新预览后确认发起：派发集只含仍被选中的 DEV-1
    await waitFor(() => expect(previewButton).toBeEnabled());
    fireEvent.click(previewButton);
    fireEvent.click(await screen.findByRole('button', { name: /确认发起/ }));
    await waitFor(() => {
      expect(api.plans.run).toHaveBeenCalledWith(7, {
        device_ids: [1],
        confirmation_fingerprint: PREVIEW_FINGERPRINT,
      });
    });
  });

  it('shows the saved projection instead of script default_params', async () => {
    (api.plans.parameterProjection as any).mockResolvedValueOnce({
      layer: 'L1',
      context: { read_at: '2026-10-10T00:00:00.000000Z', authority: 'test' },
      steps: [{
        step_key: 'check_device',
        script_name: 'check_device',
        script_version: '1.0.0',
        stage: 'init',
        sort_order: 0,
        enabled: true,
        executes: true,
        metadata_missing: false,
        params: [{
          path: ['timeout'],
          label: '超时',
          meaning: '步骤墙钟上限',
          source: 'script_default',
          state: 'explicit',
          value: 30,
          sensitive: false,
          is_set: true,
        }],
        settings: [],
      }],
      plan_settings: [],
      watcher_policy: { note: '独立策略', items: [] },
      dispatch_decisions: [],
      safe_debug: { steps: [], plan_settings: {}, watcher_policy: {} },
    });
    renderPage({
      plans: [{
        id: 7,
        name: 'Smoke Plan',
        description: null,
        steps: [{
          id: 1,
          step_key: 'check_device',
          script_name: 'check_device',
          script_version: '1.0.0',
          stage: 'init',
          enabled: true,
          params: { password: 'SENTINEL_PASSWORD' },
        }],
      }],
      initialEntry: '/execution/plan-execute?plan=7',
    });

    expect(await screen.findByText(/check_device · 1\.0\.0/)).toBeInTheDocument();
    expect(screen.getByText('超时')).toBeInTheDocument();
    expect(screen.queryByText('步骤墙钟上限')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '超时的说明' })).toBeInTheDocument();
    expect(screen.getByText('30')).toBeInTheDocument();
    expect(screen.queryByText(/default_params/)).not.toBeInTheDocument();
    expect(screen.queryByText('SENTINEL_PASSWORD')).not.toBeInTheDocument();
    expect(api.scripts.list).not.toHaveBeenCalled();
  });

  it('shows recent plan runs after selecting a plan', async () => {
    const startedAt = new Date().toISOString();
    (api.planRuns.list as any).mockResolvedValue([
      {
        id: 8841,
        plan_id: 7,
        status: 'RUNNING',
        run_type: 'MANUAL',
        started_at: startedAt,
        run_context: { dispatch_device_ids: [1, 2, 3] },
      },
      {
        id: 8810,
        plan_id: 7,
        status: 'SUCCESS',
        run_type: 'MANUAL',
        started_at: startedAt,
        result_summary: { total: 30 },
      },
    ]);
    renderPage({ initialEntry: '/execution/plan-execute?plan=7' });

    expect(await screen.findByTestId('recent-plan-runs-inline')).toBeInTheDocument();
    expect(screen.getByTestId('recent-plan-run-8841')).toHaveTextContent('3 台');
    expect(screen.getByTestId('recent-plan-run-8810')).toHaveTextContent('30 台');

    fireEvent.click(screen.getByTestId('recent-plan-run-8841'));
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs/8841');
  });

  it('keeps duplicate warning visible after inline preview without blocking confirm', async () => {
    const startedAt = new Date().toISOString();
    (api.planRuns.list as any).mockResolvedValue([
      {
        id: 9001,
        plan_id: 7,
        status: 'RUNNING',
        run_type: 'MANUAL',
        started_at: startedAt,
        run_context: { dispatch_device_ids: [1, 2, 3, 9] },
      },
    ]);
    renderPage({
      devices: [
        { id: 1, serial: 'D1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'D2', host_id: 'h1', status: 'ONLINE' },
        { id: 3, serial: 'D3', host_id: 'h1', status: 'ONLINE' },
        { id: 4, serial: 'D4', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    for (const serial of ['D1', 'D2', 'D3', 'D4']) {
      fireEvent.click(await screen.findByLabelText(new RegExp(serial)));
    }
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

    expect(await screen.findByTestId('duplicate-launch-banner')).toHaveTextContent('疑似重复发起');
    expect(screen.getByTestId('duplicate-launch-banner')).toHaveTextContent('#9001');

    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    expect(await screen.findByText(/预览已生成并冻结 4 台设备/)).toBeInTheDocument();
    const banners = screen.getAllByTestId('duplicate-launch-banner');
    expect(banners).toHaveLength(1);
    expect(screen.getByRole('button', { name: /确认发起/ })).toBeEnabled();
  });

  it('fetches plan run detail when list lacks dispatch_device_ids and shows weak tip otherwise', async () => {
    const startedAt = new Date().toISOString();
    (api.planRuns.list as any).mockResolvedValue([
      {
        id: 9100,
        plan_id: 7,
        status: 'RUNNING',
        run_type: 'MANUAL',
        started_at: startedAt,
        result_summary: { total: 4 },
      },
    ]);
    (api.planRuns.get as any).mockResolvedValue({
      id: 9100,
      plan_id: 7,
      status: 'RUNNING',
      run_type: 'MANUAL',
      started_at: startedAt,
      result_summary: { total: 4 },
    });
    renderPage({
      devices: [
        { id: 1, serial: 'D1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'D2', host_id: 'h1', status: 'ONLINE' },
        { id: 3, serial: 'D3', host_id: 'h1', status: 'ONLINE' },
        { id: 4, serial: 'D4', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    for (const serial of ['D1', 'D2', 'D3', 'D4']) {
      fireEvent.click(await screen.findByLabelText(new RegExp(serial)));
    }
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

    expect(await screen.findByTestId('duplicate-launch-banner')).toHaveTextContent('设备数接近');
    // #2623：重复检测只读 run_context.dispatch_device_ids——必须显式 opt-out
    // 内嵌 jobs（占 detail 响应 98.9%）；退回不传参本断言即红。
    await waitFor(() =>
      expect(api.planRuns.get).toHaveBeenCalledWith(9100, { includeJobs: false }),
    );
  });

  it('groups plan steps by stage with colored badges', async () => {
    const step = (stage: string, script: string) => ({
      step_key: script,
      script_name: script,
      script_version: '1.0.0',
      stage,
      sort_order: 1,
      enabled: true,
      executes: true,
      metadata_missing: false,
      params: [],
      settings: [],
    });
    renderPage({
      plans: [{
        id: 7,
        name: 'Smoke Plan',
        description: null,
        steps: [
          { id: 1, step_key: 'a', script_name: 'init_a', script_version: '1.0.0', stage: 'init', enabled: true, sort_order: 1 },
          { id: 2, step_key: 'b', script_name: 'patrol_b', script_version: '1.0.0', stage: 'patrol', enabled: true, sort_order: 1 },
          { id: 3, step_key: 'c', script_name: 'tear_c', script_version: '1.0.0', stage: 'teardown', enabled: true, sort_order: 1 },
        ],
      }],
      projection: {
        layer: 'L1',
        context: { read_at: '2026-10-10T00:00:00.000000Z', authority: 'test' },
        steps: [step('init', 'init_a'), step('patrol', 'patrol_b'), step('teardown', 'tear_c')],
        plan_settings: [],
        watcher_policy: { note: '独立策略', items: [] },
        dispatch_decisions: [],
        safe_debug: { steps: [], plan_settings: {}, watcher_policy: {} },
      },
      initialEntry: '/execution/plan-execute?plan=7',
    });

    const list = await screen.findByTestId('plan-step-list');
    expect(within(list).getByText('init')).toBeInTheDocument();
    expect(within(list).getByText('patrol')).toBeInTheDocument();
    expect(within(list).getByText('teardown')).toBeInTheDocument();
    expect(within(list).getByText(/init_a · 1\.0\.0/)).toBeInTheDocument();
  });

  it('saves a named selection preset from current selection', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    fireEvent.click(await screen.findByLabelText(/DEV-1/));
    fireEvent.click(screen.getByRole('checkbox', { name: /DEV-2/ }));

    fireEvent.click(screen.getByRole('button', { name: /存为方案/ }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByPlaceholderText(/周五回归/), {
      target: { value: '周五回归 · ELA' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: '保存' }));

    expect(mocks.toast.success).toHaveBeenCalledWith(expect.stringContaining('已保存方案「周五回归 · ELA」'));
    expect(screen.getByText('周五回归 · ELA')).toBeInTheDocument();
  });

  it('applies preset intersection and skips unschedulable devices', async () => {
    const { PRESETS_STORAGE_KEY } = await import('@/components/execution/plan-execute/planExecutePresets');
    localStorage.setItem(PRESETS_STORAGE_KEY, JSON.stringify([{
      id: 'p1',
      name: 'Smoke 8',
      deviceIds: [1, 2, 99],
      createdAt: '2026-07-21T00:00:00Z',
    }]));

    renderPage({
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE' },
      ],
    });

    await goToDeviceStep();
    expect(await screen.findByText('Smoke 8')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '应用' }));

    expect(mocks.toast.info).toHaveBeenCalledWith(expect.stringContaining('1 台已失效并跳过'));
    expect(screen.getByRole('checkbox', { name: /DEV-1/ })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: /DEV-2/ })).toBeChecked();
  });

  it('renders select workspace as three-column shell (node | stage | selected)', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });

    await goToDeviceStep();

    const layout = document.querySelector('[data-plan-execute-layout="three-column"]');
    expect(layout).toBeTruthy();
    expect(screen.getByTestId('plan-execute-node-rail')).toBeInTheDocument();
    expect(screen.getByTestId('plan-execute-stage')).toBeInTheDocument();
    expect(screen.getByTestId('selected-devices-rail')).toBeInTheDocument();
    expect(screen.getByText('已选集')).toBeInTheDocument();
    expect(screen.getByText('已选样机 Minimap')).toBeInTheDocument();
  });

  it('uses full-bleed workspace shell in select phase (no side gutter clamp)', async () => {
    const { container } = renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });
    await goToDeviceStep();
    const page = container.firstElementChild as HTMLElement | null;
    expect(page?.className ?? '').toMatch(/\bw-full\b/);
    expect(page?.className ?? '').not.toMatch(/max-w-7xl/);
    expect(page?.className ?? '').not.toMatch(/mx-auto/);
    expect(page?.className ?? '').toMatch(/overflow-hidden/);
    expect(screen.getByTestId('device-workspace')).toBeInTheDocument();
    expect(screen.getByTestId('execute-command-bar')).toHaveAttribute('data-compact', 'true');
  });

  it('selects all filtered devices with Ctrl/Meta+A in select phase', async () => {
    renderPage({
      devices: [
        { id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' },
        { id: 2, serial: 'DEV-2', host_id: 'h1', status: 'ONLINE' },
        { id: 3, serial: 'DEV-BUSY', host_id: 'h1', status: 'BUSY' },
      ],
    });

    await goToDeviceStep();
    const workspace = document.querySelector('[data-plan-execute-workspace]');
    expect(workspace).toBeTruthy();
    (document.activeElement as HTMLElement | null)?.blur?.();

    fireEvent.keyDown(window, { key: 'a', ctrlKey: true });
    expect(screen.getByRole('checkbox', { name: /DEV-1/ })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: /DEV-2/ })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: /DEV-BUSY/ })).toBeDisabled();
  });

  it('advances with Enter from plan phase when primary is enabled', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });
    await screen.findByText(/启用步骤/);
    fireEvent.keyDown(window, { key: 'Enter' });
    expect(await screen.findByLabelText('样机选择')).toBeInTheDocument();
  });

  it('sorts table rows by serial when header is clicked', async () => {
    renderPage({
      hosts: [
        { id: 'h1', ip: '10.0.0.1', name: 'rack-a', status: 'ONLINE' },
      ],
      devices: [
        { id: 2, serial: 'ZZZ-2', host_id: 'h1', status: 'ONLINE', model: 'M', build_display_id: 'V2' },
        { id: 1, serial: 'AAA-1', host_id: 'h1', status: 'ONLINE', model: 'M', build_display_id: 'V1' },
      ],
    });
    await goToDeviceStep();
    fireEvent.click(screen.getByRole('button', { name: '按Serial排序' }));
    const rows = screen.getAllByRole('row').slice(1);
    expect(within(rows[0]).getByText('AAA-1')).toBeInTheDocument();
    expect(within(rows[1]).getByText('ZZZ-2')).toBeInTheDocument();
  });

  it('groups recently executed plans ahead in the plan list', async () => {
    (api.planRuns.list as any).mockImplementation(async (_skip: number, _limit: number, planId?: number) => {
      if (planId == null) {
        return [
          { id: 501, plan_id: 9, started_at: '2026-07-20T12:00:00Z', status: 'COMPLETED' },
        ];
      }
      return [];
    });
    renderPage({
      plans: [
        {
          id: 7,
          name: 'Smoke Plan',
          description: null,
          steps: [{ step_key: 'check_device' }],
          updated_at: '2026-07-01T00:00:00Z',
        },
        {
          id: 9,
          name: 'Nightly Plan',
          description: null,
          steps: [{ step_key: 'patrol' }],
          updated_at: '2026-06-01T00:00:00Z',
        },
      ],
      initialEntry: '/execution/plan-execute',
    });
    const list = await screen.findByTestId('plan-execute-plan-layout');
    await waitFor(() => {
      expect(screen.getByTestId('plan-select-recent-group')).toBeInTheDocument();
      const names = Array.from(list.querySelectorAll('button'))
        .map((el) => el.textContent ?? '')
        .filter((t) => t.includes('Plan'));
      const nightlyIdx = names.findIndex((t) => t.includes('Nightly Plan'));
      const smokeIdx = names.findIndex((t) => t.includes('Smoke Plan'));
      expect(nightlyIdx).toBeGreaterThanOrEqual(0);
      expect(smokeIdx).toBeGreaterThanOrEqual(0);
      expect(nightlyIdx).toBeLessThan(smokeIdx);
    });
  });

  it('clears the preview on 409 and keeps device, wifi, and note until two explicit actions', async () => {
    await goToDispatchWithWifi(WIFI_POOLS);
    fireEvent.click(await screen.findByLabelText(/lab-test/));
    const note = await screen.findByLabelText(/执行备注/);
    fireEvent.change(note, { target: { value: 'keep me' } });
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    expect(await screen.findByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();

    (api.plans.run as any).mockRejectedValueOnce(new ApiError(
      'PLAN_CONFIRMATION_CHANGED',
      '计划配置已变化，请重新预览并确认',
      { status: 409 },
    ));
    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));

    expect(await screen.findByTestId('plan-confirmation-changed')).toHaveTextContent(
      '计划配置已变化，请重新预览并确认',
    );
    expect(screen.queryByText(/预览已生成并冻结/)).not.toBeInTheDocument();
    expect(note).toHaveValue('keep me');
    expect(screen.getByLabelText(/lab-test/)).toBeChecked();
    expect(api.plans.run).toHaveBeenCalledTimes(1);
    expect(api.plans.previewRun).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: /生成执行预览/ })).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: /返回修改/ }));
    expect(await screen.findByRole('checkbox', { name: /DEV-1/ })).toBeChecked();

    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(await screen.findByRole('button', { name: /生成执行预览/ }));
    expect(await screen.findByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();
    expect(screen.queryByTestId('plan-confirmation-changed')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));
    await waitFor(() => expect(api.plans.run).toHaveBeenCalledTimes(2));
    expect(api.plans.previewRun).toHaveBeenCalledTimes(2);
  });

  it('discards an in-flight preview token when the WiFi selection changes', async () => {
    const staleFingerprint = `stp-l1-v3:${'cd'.repeat(32)}`;
    let resolvePreview!: (value: unknown) => void;
    (api.plans.previewRun as any).mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePreview = resolve;
      }),
    );
    await goToDispatchWithWifi(WIFI_POOLS);
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    fireEvent.click(await screen.findByLabelText(/lab-test/));

    await act(async () => {
      resolvePreview({
        plan_name: 'Smoke Plan',
        device_count: 1,
        job_count: 1,
        total_steps: 1,
        device_ids: [1],
        confirmation_fingerprint: staleFingerprint,
      });
    });

    expect(screen.queryByText(/预览已生成并冻结/)).not.toBeInTheDocument();
    expect(mocks.toast.info).not.toHaveBeenCalledWith(expect.stringContaining('预览已生成'));
    expect(screen.queryByRole('button', { name: /预览中/ })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    expect(await screen.findByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));
    await waitFor(() => expect(api.plans.run).toHaveBeenCalled());
    expect((api.plans.run as any).mock.calls[0][1].confirmation_fingerprint).toBe(PREVIEW_FINGERPRINT);
    expect((api.plans.run as any).mock.calls[0][1].confirmation_fingerprint).not.toBe(staleFingerprint);
  });

  it('keeps the preview token when only the note changes', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
    });
    await goToDeviceStep();
    fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    expect(await screen.findByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/执行备注/), { target: { value: 'after preview' } });
    expect(screen.getByText(/预览已生成并冻结 1 台设备/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));
    await waitFor(() => {
      expect(api.plans.run).toHaveBeenCalledWith(7, {
        device_ids: [1],
        note: 'after preview',
        confirmation_fingerprint: PREVIEW_FINGERPRINT,
      });
    });
    expect(api.plans.previewRun).toHaveBeenCalledTimes(1);
  });
});

  it('#955: shows wifi list failure banner instead of silently empty pools', async () => {
    renderPage({
      devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE' }],
      wifiPoolsFailure: new Error('network down'),
    });

    expect(await screen.findByText(/网络供给池列表加载失败/)).toBeInTheDocument();
  });

it('selects Carrier devices independently from ordinary NX3 and restores the product URL filter', async () => {
  renderPage({
    initialEntry: '/execution/plan-execute?plan=7&view=table&product=sys_mssi_64_cn_armv82',
    devices: [
      { id: 801, serial: 'NX3-ORDINARY', model: 'MLD_NX3', product: 'MLD-NX3', host_id: 'h1', status: 'ONLINE', adb_connected: true },
      { id: 802, serial: 'NX3-CARRIER', model: 'MLD_NX3', product: 'sys_mssi_64_cn_armv82', host_id: 'h1', status: 'ONLINE', adb_connected: true },
    ],
    hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
  });
  await goToDeviceStep();
  const productCombobox = screen.getByRole('combobox', { name: 'Product 筛选' });
  expect(productCombobox).toHaveTextContent('sys_mssi_64_cn_armv82');
  const table = screen.getByTestId('device-table-panel');
  expect(within(table).getByText('NX3-CARRIER')).toBeInTheDocument();
  expect(within(table).getByText('Product: NX3Carrier · sys_mssi_64_cn_armv82')).toBeInTheDocument();
  expect(within(table).queryByText('NX3-ORDINARY')).not.toBeInTheDocument();
  fireEvent.click(productCombobox);
  fireEvent.click(screen.getByRole('option', { name: 'MLD-NX3' }));
  expect(within(table).getByText('NX3-ORDINARY')).toBeInTheDocument();
  expect(within(table).queryByText('NX3-CARRIER')).not.toBeInTheDocument();
});

it('scopes version, model, and product filter options when readyOnly is enabled', async () => {
  renderPage({
    initialEntry: '/execution/plan-execute?plan=7',
    devices: [
      { id: 901, serial: 'DEV-READY', model: 'M-READY', product: 'P-READY', build_display_id: 'V-READY', host_id: 'h1', status: 'ONLINE', adb_connected: true },
      { id: 902, serial: 'DEV-OFFLINE', model: 'M-OFFLINE', product: 'P-OFFLINE', build_display_id: 'V-OFFLINE', host_id: 'h1', status: 'OFFLINE', adb_connected: false },
    ],
    hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
  });
  await goToDeviceStep();

  fireEvent.click(screen.getByLabelText('仅显示就绪'));

  const versionCombo = screen.getByRole('combobox', { name: '版本筛选' });
  fireEvent.click(versionCombo);
  expect(screen.getByRole('option', { name: 'V-READY' })).toBeInTheDocument();
  expect(screen.queryByRole('option', { name: 'V-OFFLINE' })).not.toBeInTheDocument();
  fireEvent.click(versionCombo);

  const modelCombo = screen.getByRole('combobox', { name: '型号筛选' });
  fireEvent.click(modelCombo);
  expect(screen.getByRole('option', { name: 'M-READY' })).toBeInTheDocument();
  expect(screen.queryByRole('option', { name: 'M-OFFLINE' })).not.toBeInTheDocument();
  fireEvent.click(modelCombo);

  fireEvent.click(screen.getByRole('combobox', { name: 'Product 筛选' }));
  expect(screen.getByRole('option', { name: 'P-READY' })).toBeInTheDocument();
  expect(screen.queryByRole('option', { name: 'P-OFFLINE' })).not.toBeInTheDocument();
});

it('runs setup_network required_type=usb_net without querying or requiring a resource pool', async () => {
  renderPage({
    plans: [
      {
        id: 7,
        name: 'USB Direct Plan',
        description: null,
        steps: [
          {
            step_key: 'setup_network',
            script_name: 'setup_network',
            params: { required_type: 'usb_net', required_egress: 'direct', required: true },
          },
        ],
        updated_at: '2026-07-01T00:00:00Z',
      },
    ],
    devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE', adb_connected: true }],
    hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    wifiPools: [
      {
        id: 3,
        name: 'office-5G',
        resource_type: 'wifi',
        config: { ssid: 'office-5G' },
        max_concurrent_devices: 50,
        host_group: null,
        is_active: true,
      },
    ],
  });

  await goToDeviceStep();
  fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
  fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

  expect(await screen.findByText('网络供给（USB 直连自动供网）')).toBeInTheDocument();
  expect(
    await screen.findByLabelText(/USB 反向供网（直连 · 宿主自动供网，无需选池）（默认）/),
  ).toBeChecked();
  expect(api.resourcePools.available).not.toHaveBeenCalledWith(
    expect.objectContaining({ requiredType: 'usb_net' }),
  );
  expect(screen.queryByText(/尚未配置符合当前 Plan 约束的网络供给池/)).not.toBeInTheDocument();

  const previewBtn = screen.getByRole('button', { name: /生成执行预览/ });
  expect(previewBtn).toBeEnabled();
  fireEvent.click(previewBtn);
  await screen.findByText(/预览已生成并冻结 1 台设备/);
  fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));

  await waitFor(() => expect(api.plans.run).toHaveBeenCalled());
  expect((api.plans.run as any).mock.calls[0][1]).not.toHaveProperty('network_pool_id');
});

it('requires selecting a WiFi pool when setup_network explicitly requires wifi', async () => {
  renderPage({
    plans: [
      {
        id: 7,
        name: 'WiFi Required Plan',
        description: null,
        steps: [
          {
            step_key: 'setup_network',
            script_name: 'setup_network',
            params: { required_type: 'wifi', required_egress: 'direct', required: true },
          },
        ],
        updated_at: '2026-07-01T00:00:00Z',
      },
    ],
    devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE', adb_connected: true }],
    hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    wifiPools: [
      {
        id: 3,
        name: 'office-5G',
        resource_type: 'wifi',
        config: { ssid: 'office-5G' },
        max_concurrent_devices: 50,
        host_group: null,
        is_active: true,
      },
    ],
  });

  await waitFor(() =>
    expect(api.resourcePools.available).toHaveBeenCalledWith({
      requiredType: 'wifi',
      requiredEgress: 'direct',
    }),
  );

  await goToDeviceStep();
  fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
  fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

  expect(await screen.findByText('网络供给（必选 WiFi 池）')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /生成执行预览/ })).toBeDisabled();

  fireEvent.click(screen.getByLabelText(/office-5G/));
  expect(screen.getByRole('button', { name: /生成执行预览/ })).toBeEnabled();
});

it('shows optional skip copy instead of auto-usbnet copy when setup_network has empty required_type and required=false', async () => {
  renderPage({
    plans: [
      {
        id: 7,
        name: 'Optional Network Plan',
        description: null,
        steps: [
          {
            step_key: 'setup_network',
            script_name: 'setup_network',
            params: { required_type: '', required_egress: 'direct', required: false },
          },
        ],
        updated_at: '2026-07-01T00:00:00Z',
      },
    ],
    devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE', adb_connected: true }],
    hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    wifiPools: [],
  });

  await goToDeviceStep();
  fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
  fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

  expect(await screen.findByText('网络供给（选填）')).toBeInTheDocument();
  expect((await screen.findByLabelText(/不连接（默认）/)) as HTMLInputElement).toBeChecked();
  expect(
    screen.getByText(/当前 Plan 的 setup_network 为可选配置（未固定 usb_net 且 required=false）/),
  ).toBeInTheDocument();
  expect(screen.queryByText(/无需为 USB 供网建池或选池，平台自动开启并安排收尾/)).not.toBeInTheDocument();
});

it('blocks dispatch preview when Plan has conflicting network step types', async () => {
  renderPage({
    plans: [
      {
        id: 7,
        name: 'Conflicting Network Plan',
        description: null,
        steps: [
          { step_key: 'step_wifi', script_name: 'connect_wifi', params: {} },
          { step_key: 'step_usb', script_name: 'setup_network', params: { required_type: 'usb_net' } },
        ],
        updated_at: '2026-07-01T00:00:00Z',
      },
    ],
    devices: [{ id: 1, serial: 'DEV-1', host_id: 'h1', status: 'ONLINE', adb_connected: true }],
    hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
  });

  await goToDeviceStep();
  fireEvent.click(await screen.findByRole('checkbox', { name: /DEV-1/ }));
  fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));

  expect(await screen.findByTestId('network-step-conflict-banner')).toHaveTextContent(
    /usb_net 与 connect_wifi\/monkey_setup 不能混用/,
  );
  expect(screen.getByRole('button', { name: /生成执行预览/ })).toBeDisabled();
});

describe('formatAtomicProtectionLost (B12-U9)', () => {
  it('如实展示机读原因码与违规步骤/主机', () => {
    const err = new ApiError('atomic_protection_lost', 'atomic_protection_lost', {
      status: 400,
      details: {
        code: 'atomic_protection_lost',
        message: 'atomic_protection_lost',
        violations: [
          { step_key: 'flash', script_name: 'flash_firmware', host_id: 'host-a', device_ids: [11] },
        ],
      },
    });
    const text = formatAtomicProtectionLost(err);
    expect(text).toContain('atomic_protection_lost');
    expect(text).toContain('flash @ host-a');
  });

  it('非该原因码返回 null，不拦截既有错误展示', () => {
    expect(formatAtomicProtectionLost(new ApiError('OTHER', 'x'))).toBeNull();
  });
});

describe('B19 W2-U4: URL 上下文透传（?project=&specialty=&plan=&devices=）与 ADR-0067 预设预览', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    (api.planRuns.list as any).mockResolvedValue([]);
    (api.plans.listSpecialties as any).mockResolvedValue([
      { key: 'monkey', display_name: 'MONKEY', sort_order: 3 },
      { key: 'mtbf', display_name: 'MTBF', sort_order: 1 },
    ]);
    (api.projects.listActive as any).mockResolvedValue([
      { id: 1, project_key: 'P525', display_name: 'P525', status: 'ACTIVE' },
      { id: 2, project_key: 'A57', display_name: 'A57', status: 'ACTIVE' },
    ]);
  });

  it('消费 ?project=P525&specialty=monkey 过滤方案与选机池，且不被陈旧草稿覆盖', async () => {
    sessionStorage.setItem(
      'stp.planExecute.draft.v2',
      JSON.stringify({ planId: 99, deviceIds: [3], phase: 'select', view: 'matrix' }),
    );
    renderPage({
      initialEntry: '/execution/plan-execute?project=P525&specialty=monkey',
      plans: [
        { id: 10, name: 'Monkey 通用方案', specialty_key: 'monkey', project_key: null, steps: [{ step_key: 's1' }], updated_at: '2026-12-01T00:00:00Z' },
        { id: 11, name: 'P525 Monkey 专属', specialty_key: 'monkey', project_key: 'P525', steps: [{ step_key: 's1' }], updated_at: '2026-12-02T00:00:00Z' },
        { id: 12, name: 'A57 Monkey 专属', specialty_key: 'monkey', project_key: 'A57', steps: [{ step_key: 's1' }], updated_at: '2026-12-03T00:00:00Z' },
        { id: 99, name: 'P525 MTBF 方案', specialty_key: 'mtbf', project_key: 'P525', steps: [{ step_key: 's1' }], updated_at: '2026-12-04T00:00:00Z' },
      ],
      devices: [
        { id: 1, serial: 'P525-DEV-1', host_id: 'h1', status: 'ONLINE', adb_connected: true, project_key: 'P525' },
        { id: 2, serial: 'A57-DEV-2', host_id: 'h1', status: 'ONLINE', adb_connected: true, project_key: 'A57' },
      ],
      hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    });

    // Step 1: 显示上下文条，不回填陈旧草稿 Plan #99，仅保留 P525 专属与通用 Monkey 方案
    const ctxBanner = await screen.findByTestId('plan-select-context-banner');
    expect(ctxBanner).toHaveTextContent('项目：P525');
    expect(ctxBanner).toHaveTextContent('专项：MONKEY');
    expect(screen.getByRole('button', { name: /进入选机/ })).toBeDisabled();
    expect(screen.getByTestId('plan-select-item-11')).toBeInTheDocument();
    expect(screen.getByTestId('plan-select-item-10')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-select-item-12')).not.toBeInTheDocument();
    expect(screen.queryByTestId('plan-select-item-99')).not.toBeInTheDocument();

    // 选择通用 Monkey 方案进入选机：默认按 P525 过滤，切表格视图核验仅见 P525-DEV-1 且带活动芯片
    fireEvent.click(screen.getByTestId('plan-select-item-10'));
    fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));
    fireEvent.click(await screen.findByRole('button', { name: '表格' }));

    expect(await screen.findByLabelText(/P525-DEV-1/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/A57-DEV-2/)).not.toBeInTheDocument();
    expect(screen.getByTestId('active-filter-chips')).toHaveTextContent('项目:P525');

    // 清除项目筛选芯片后，跨项目设备 A57-DEV-2 立即重新可见
    fireEvent.click(screen.getByRole('button', { name: '清除筛选 项目:P525' }));
    expect(await screen.findByLabelText(/A57-DEV-2/)).toBeInTheDocument();
  });

  it('消费 ?devices=1,2&project=P525（设备页批量入口）预选设备并闭环展示 device_derived 预览与 stp-l1-v3 派发', async () => {
    renderPage({
      initialEntry: '/execution/plan-execute?devices=1,2&project=P525',
      plans: [
        { id: 10, name: 'Monkey 通用方案', specialty_key: 'monkey', project_key: null, steps: [{ step_key: 'log_prepare' }], updated_at: '2026-12-01T00:00:00Z' },
      ],
      devices: [
        { id: 1, serial: 'P525-DEV-1', host_id: 'h1', status: 'ONLINE', adb_connected: true, project_key: 'P525' },
        { id: 2, serial: 'P525-DEV-2', host_id: 'h1', status: 'ONLINE', adb_connected: true, project_key: 'P525' },
        { id: 3, serial: 'A57-DEV-3', host_id: 'h1', status: 'ONLINE', adb_connected: true, project_key: 'A57' },
      ],
      hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    });

    (api.plans.previewRun as any).mockResolvedValue({
      plan_id: 10,
      plan_name: 'Monkey 通用方案',
      device_ids: [1, 2],
      device_count: 2,
      job_count: 2,
      total_steps: 1,
      confirmation_fingerprint: PREVIEW_FINGERPRINT,
      project_log_profile: {
        status: 'applied',
        resolution_source: 'device_derived',
        project_id: 1,
        project_key: 'P525',
        log_profile_version: 3,
        effective_profile: { aee_mode: '3', mobilelog_size_mb: 2048 },
        evaluated_device_ids: [1, 2],
        excluded_serial_conflict_device_ids: [],
        mismatch_summary: null,
      },
      parameter_projection: SETTINGS_PROJECTION,
    });
    (api.plans.run as any).mockResolvedValue({ id: 501 });

    // Step 1 展示已预选 2 台设备
    const ctxBanner = await screen.findByTestId('plan-select-context-banner');
    expect(ctxBanner).toHaveTextContent('已预选 2 台设备');
    fireEvent.click(screen.getByTestId('plan-select-item-10'));
    fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));

    // Step 2 右栏展示通用方案单项目推导就绪
    const attrHint = await screen.findByTestId('selection-project-attribution');
    expect(attrHint).toHaveAttribute('data-outcome', 'device_derived_ready');
    expect(attrHint).toHaveTextContent('P525');

    // Step 3 先展示待预览推导提示，点生成执行预览后展示服务端 device_derived 权威结果与 KV 芯片
    fireEvent.click(screen.getByRole('button', { name: /预览发起/ }));
    expect(await screen.findByTestId('dispatch-prepreview-attribution')).toHaveTextContent('待预览推导');

    fireEvent.click(screen.getByRole('button', { name: /生成执行预览/ }));
    const banner = await screen.findByTestId('project-log-profile-banner');
    expect(banner).toHaveAttribute('data-resolution-source', 'device_derived');
    expect(screen.getByTestId('project-log-profile-effective-kv')).toHaveTextContent('aee_mode=3');
    expect(screen.getByTestId('dispatch-fingerprint-ready')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /确认发起/ }));
    await waitFor(() =>
      expect(api.plans.run).toHaveBeenCalledWith(10, {
        device_ids: [1, 2],
        confirmation_fingerprint: PREVIEW_FINGERPRINT,
      }),
    );
  });

  it('R1: 无 ?plan= 入口传入合法 VBUS 关机候选设备时，选 VBUS 方案后自动承接；普通方案保持不可调度', async () => {
    const vbusOfflineDevice = {
      id: 1,
      serial: 'VBUS-OFF-1',
      host_id: 'h1',
      status: 'OFFLINE',
      adb_connected: false,
      usb_presence: { state: 'powered_off', host_online: true },
      project_key: 'P525',
    };
    const plansFixture = [
      { id: 7, name: 'VBUS 刷机方案', specialty_key: 'flash', project_key: null, is_vbus_flash: true, steps: [{ step_key: 'flash' }], updated_at: '2026-12-01T00:00:00Z' },
      { id: 8, name: '普通 Monkey 方案', specialty_key: 'monkey', project_key: null, is_vbus_flash: false, steps: [{ step_key: 'm1' }], updated_at: '2026-12-02T00:00:00Z' },
    ];

    // 路径 1：无 ?plan=（?devices=1）→ 先看到暂存提示，选中 VBUS 方案后自动勾选关机候选
    const view1 = renderPage({
      initialEntry: '/execution/plan-execute?devices=1',
      plans: plansFixture,
      devices: [vbusOfflineDevice],
      hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    });
    expect(await screen.findByTestId('plan-select-pending-vbus-hint')).toHaveTextContent('含 1 台关机 VBUS 候选');
    fireEvent.click(screen.getByTestId('plan-select-item-7'));
    await waitFor(() =>
      expect(screen.getByTestId('plan-select-context-banner')).toHaveTextContent('已预选 1 台设备'),
    );
    fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));
    fireEvent.click(await screen.findByRole('button', { name: '表格' }));
    expect(await screen.findByRole('checkbox', { name: /VBUS-OFF-1/ })).toBeChecked();
    view1.unmount();

    // 路径 2：无 ?plan=（?devices=1）→ 选普通非 VBUS 方案并进入选机，不得放宽普通方案离线准入
    const view2 = renderPage({
      initialEntry: '/execution/plan-execute?devices=1',
      plans: plansFixture,
      devices: [vbusOfflineDevice],
      hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    });
    expect(await screen.findByTestId('plan-select-pending-vbus-hint')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('plan-select-item-8'));
    fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));
    fireEvent.click(await screen.findByRole('button', { name: '表格' }));
    const checkboxNormal = await screen.findByRole('checkbox', { name: /VBUS-OFF-1/ });
    expect(checkboxNormal).not.toBeChecked();
    expect(checkboxNormal).toBeDisabled();
    view2.unmount();

    // 路径 3（对照）：显式 ?plan=7&devices=1 依然直接预选并进入选机
    renderPage({
      initialEntry: '/execution/plan-execute?plan=7&devices=1',
      plans: plansFixture,
      devices: [vbusOfflineDevice],
      hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    });
    fireEvent.click(await screen.findByRole('button', { name: '表格' }));
    expect(await screen.findByRole('checkbox', { name: /VBUS-OFF-1/ })).toBeChecked();
  });

  it('R2: 「仅通用方案」筛选同步至 URL ?project=__generic__ 往返不丢失，且绝不污染设备项目筛选', async () => {
    const plansFixture = [
      { id: 10, name: 'Monkey 通用方案', specialty_key: 'monkey', project_key: null, steps: [{ step_key: 's1' }], updated_at: '2026-12-01T00:00:00Z' },
      { id: 11, name: 'P525 Monkey 专属', specialty_key: 'monkey', project_key: 'P525', steps: [{ step_key: 's1' }], updated_at: '2026-12-02T00:00:00Z' },
    ];
    const devicesFixture = [
      { id: 1, serial: 'P525-DEV-1', host_id: 'h1', status: 'ONLINE', adb_connected: true, project_key: 'P525' },
      { id: 2, serial: 'A57-DEV-2', host_id: 'h1', status: 'ONLINE', adb_connected: true, project_key: 'A57' },
    ];

    // 1. UI 选「仅通用方案」→ 仅保留通用方案，且 URL 写入 project=__generic__
    const user = userEvent.setup();
    const first = renderPage({
      initialEntry: '/execution/plan-execute',
      plans: plansFixture,
      devices: devicesFixture,
      hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    });
    expect(await screen.findByTestId('plan-select-item-11')).toBeInTheDocument();
    await user.click(screen.getByTestId('plan-select-project-filter'));
    await user.click(await screen.findByRole('option', { name: '仅通用方案' }));

    expect(screen.getByTestId('plan-select-item-10')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-select-item-11')).not.toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('test-location-search').textContent).toContain('project=__generic__'),
    );
    first.unmount();

    // 2. 刷新/直接访问 ?project=__generic__ → Step 1 恢复「仅通用方案」，Step 2 设备列表保持全量可用且无 __generic__ 芯片
    renderPage({
      initialEntry: '/execution/plan-execute?project=__generic__',
      plans: plansFixture,
      devices: devicesFixture,
      hosts: [{ id: 'h1', ip: '192.0.2.88', status: 'ONLINE' }],
    });
    expect(await screen.findByTestId('plan-select-context-banner')).toHaveTextContent('范围：仅通用方案');
    expect(screen.getByTestId('plan-select-item-10')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-select-item-11')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('plan-select-item-10'));
    fireEvent.click(screen.getByRole('button', { name: /进入选机/ }));
    fireEvent.click(await screen.findByRole('button', { name: '表格' }));

    expect(await screen.findByLabelText(/P525-DEV-1/)).toBeInTheDocument();
    expect(screen.getByLabelText(/A57-DEV-2/)).toBeInTheDocument();
    expect(screen.queryByText(/项目:__generic__/)).not.toBeInTheDocument();
  });
});
