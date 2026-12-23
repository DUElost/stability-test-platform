import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import PlanRunDetailPage from './PlanRunDetailPage';
import { PLAN_RUN_SOCKET_COALESCE_MS } from '@/hooks/plan-run/planRunDetailUtils';
import { HeaderSlotProvider, useHeaderSlot } from '@/contexts/HeaderSlotContext';
import { formatDateTimeFull } from '@/utils/format';

// #2369：JOB_STATUS / PRECHECK_UPDATE 的 REST 失效**合流 2s**（`PLAN_RUN_SOCKET_COALESCE_MS`）。
// 断言必须等过合流窗口——等 1s（waitFor 默认）测的是「立即失效」这个已经不存在的行为，
// main 全量 CI 2026-09-16 就是红在这里（#2441）。
const COALESCE_WAIT = { timeout: PLAN_RUN_SOCKET_COALESCE_MS + 2_000 };

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  getRun: vi.fn(),
  getTimeline: vi.fn(),
  getEvents: vi.fn(),
  getDevices: vi.fn(),
  getDevicesMinimap: vi.fn(),
  getJobDetail: vi.fn(),
  getJobTimeline: vi.fn(),
  getJobWatcherSignals: vi.fn(),
  getWatcherSummary: vi.fn(),
  getLogEvents: vi.fn().mockResolvedValue({
    plan_run_id: 12, data_authority: 'device_log_event', total: 0, items: [],
  }),
  getChain: vi.fn(),
  getTree: vi.fn(),
  deriveChild: vi.fn(),
  attachChild: vi.fn(),
  detachChild: vi.fn(),
  jobParameterProjection: vi.fn(),
  abort: vi.fn(),
  manualRetryJob: vi.fn(),
  manualExitJob: vi.fn(),
  exportReport: vi.fn(),
  retryDispatch: vi.fn(),
  listJobs: vi.fn(),
  getDedupStatus: vi.fn().mockResolvedValue({ plan_run_id: 12, artifacts: [] }),
  listJobArtifacts: vi.fn().mockResolvedValue([]),
  triggerExtract: vi.fn().mockResolvedValue({ plan_run_id: 12, extracted_count: 0 }),
  triggerScan: vi.fn().mockResolvedValue({ plan_run_id: 12, triggered_hosts: [], skipped_offline: [] }),
  triggerMerge: vi.fn().mockResolvedValue({ status: 'ok', plan_run_id: 12 }),
  v2LiveState: vi.fn(),
  v2LogMonitor: vi.fn(),
  v2Abort: vi.fn(),
  v2DeliveryProjection: vi.fn(),
  v2DeliveryListFreezePackages: vi.fn(),
  v2DeliveryGetFreezePackage: vi.fn(),
  v2DeliveryListExports: vi.fn(),
  v2DeliveryCreateFreezePackage: vi.fn(),
  v2DeliveryRequestExport: vi.fn(),
  v2DeliveryCancelExport: vi.fn(),
  v2DeliveryFreezeFileUrl: vi.fn(
    (packageId: string, artifactKind: string, opts?: { slice_key?: string | null }) =>
      `/api/v2/delivery/freeze-packages/${packageId}/files/${artifactKind}${opts?.slice_key ? `?slice_key=${opts.slice_key}` : ''}`,
  ),
  socketCallback: { current: undefined as undefined | ((msg: any) => void) },
  toast: {
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    promise: vi.fn(),
  },
}));

vi.mock('@/hooks/useToast', () => ({
  useToast: () => mocks.toast,
}));

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
    useParams: () => ({ runId: '12' }),
  };
});

vi.mock('@/utils/api', () => ({
  api: {
    planRuns: {
      get: mocks.getRun,
      getTimeline: mocks.getTimeline,
      getEvents: mocks.getEvents,
      getDevices: mocks.getDevices,
      getDevicesMinimap: mocks.getDevicesMinimap,
      getJobDetail: mocks.getJobDetail,
      getJobTimeline: mocks.getJobTimeline,
      getJobWatcherSignals: mocks.getJobWatcherSignals,
      getWatcherSummary: mocks.getWatcherSummary,
      getLogEvents: mocks.getLogEvents,
      getChain: mocks.getChain,
      getTree: mocks.getTree,
      deriveChild: mocks.deriveChild,
      attachChild: mocks.attachChild,
      detachChild: mocks.detachChild,
      jobParameterProjection: mocks.jobParameterProjection,
      abort: mocks.abort,
      manualRetryJob: mocks.manualRetryJob,
      manualExitJob: mocks.manualExitJob,
      exportReport: mocks.exportReport,
      retryDispatch: mocks.retryDispatch,
      listJobs: mocks.listJobs,
      getDedupStatus: mocks.getDedupStatus,
      listJobArtifacts: mocks.listJobArtifacts,
      triggerExtract: mocks.triggerExtract,
      triggerScan: mocks.triggerScan,
      triggerMerge: mocks.triggerMerge,
    },
  },
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    monitoring: {
      planRunLiveState: (...args: unknown[]) => mocks.v2LiveState(...args),
      planRunLogMonitor: (...args: unknown[]) => mocks.v2LogMonitor(...args),
    },
    planRuns: {
      abort: (...args: unknown[]) => mocks.v2Abort(...args),
    },
    delivery: {
      projection: (...args: unknown[]) => mocks.v2DeliveryProjection(...args),
      listFreezePackages: (...args: unknown[]) => mocks.v2DeliveryListFreezePackages(...args),
      getFreezePackage: (...args: unknown[]) => mocks.v2DeliveryGetFreezePackage(...args),
      listExports: (...args: unknown[]) => mocks.v2DeliveryListExports(...args),
      createFreezePackage: (...args: unknown[]) =>
        mocks.v2DeliveryCreateFreezePackage(...args),
      requestExport: (...args: unknown[]) => mocks.v2DeliveryRequestExport(...args),
      cancelExport: (...args: unknown[]) => mocks.v2DeliveryCancelExport(...args),
      freezePackageFileUrl: (...args: unknown[]) =>
        mocks.v2DeliveryFreezeFileUrl(
          args[0] as string,
          args[1] as string,
          args[2] as { slice_key?: string | null } | undefined,
        ),
    },
  },
}));

vi.mock('@/hooks/useAuthSession', () => ({
  useAuthSession: () => ({ data: { role: 'admin' } }),
}));

vi.mock('@/hooks/useSocketIO', () => ({
  useSocketIO: (_url: string, opts?: { onMessage?: (m: any) => void }) => {
    if (opts?.onMessage) mocks.socketCallback.current = opts.onMessage;
    return {
      isConnected: true,
      connectionStatus: 'connected',
      lastMessage: null,
      sendMessage: vi.fn(),
      reconnectAttempt: 0,
      connect: vi.fn(),
      disconnect: vi.fn(),
    };
  },
}));

// Mock AnomalyDashboard with backward-compatible testids so existing assertions still pass.
vi.mock('@/components/plan-run/AnomalyDashboard', () => ({
  default: () => <div data-testid="watcher-summary" />,
}));

/** 模拟 AppShell 消费 HeaderSlotContext,把页面注入的顶栏内容渲染到 DOM。 */
function HeaderSlotOutlet() {
  const { headerSlot } = useHeaderSlot();
  return <>{headerSlot}</>;
}

function renderPage(
  initialEntries: Array<string | { pathname: string; state?: unknown }> = ['/execution/plan-runs/12'],
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return render(
    <HeaderSlotProvider>
      <MemoryRouter initialEntries={initialEntries}>
        <QueryClientProvider client={queryClient}>
          <HeaderSlotOutlet />
          <PlanRunDetailPage />
        </QueryClientProvider>
      </MemoryRouter>
    </HeaderSlotProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  mocks.v2LiveState.mockResolvedValue({
    plan_run_id: 12,
    v2_enabled: false,
    kv_available: false,
    execution_engine: 'v1',
    status: null,
    blind_job_count: 0,
    collector_health_blind: false,
    launch_receipt_count: 0,
  });
  mocks.v2LogMonitor.mockResolvedValue({
    plan_run_id: 12,
    v2_enabled: false,
    execution_engine: 'v1',
    blind_host_count: 0,
    occurrence_count: 0,
    device_count: 0,
  });
  mocks.v2DeliveryProjection.mockResolvedValue({
    root_plan_run_id: 12,
    plan_run_ids: [12],
    execution_engine: 'v2',
    execution_state: 'SETTLED',
    log_convergence_state: 'CONVERGED',
    delivery_state: 'READY',
    requires_gap_confirmation: false,
    generated_at: '2026-12-22T01:00:00Z',
    execution: {
      runs_total: 1,
      runs_terminal: 1,
      jobs_total: 0,
      jobs_terminal: 0,
      jobs_active: 0,
      runs: [],
      active_job_ids: [],
      pending_effects_run_ids: [],
    },
    log_convergence: {
      build_version_missing_occurrence_count: 0,
      expected_hosts: [],
      hosts_with_log_state: [],
      missing_hosts: [],
      issue_groups_total: 0,
      jobs_total: 0,
      jobs_with_stream_state: 0,
      occurrence_count: 0,
      representative_groups_missing: 0,
      representative_groups_pending: 0,
      representative_groups_verified: 0,
      stream_converged_jobs: 0,
      slices: [],
    },
    gaps: [],
    latest_package: null,
  });
  mocks.v2DeliveryListFreezePackages.mockResolvedValue([]);
  mocks.v2DeliveryGetFreezePackage.mockResolvedValue(null);
  mocks.v2DeliveryListExports.mockResolvedValue([]);
  mocks.getTree.mockResolvedValue({
    root_plan_run_id: 12,
    request_plan_run_id: 12,
    nodes: [
      {
        plan_run_id: 12,
        plan_id: 7,
        parent_plan_run_id: null,
        root_plan_run_id: 12,
        chain_role: 'root',
        chain_index: 0,
        status: 'RUNNING',
        run_type: 'MANUAL',
        target_device_scope: null,
        started_at: '2026-12-03T00:00:00Z',
        ended_at: null,
        scan_status: null,
        merge_status: null,
        physical_root_plan_run_id: 12,
        is_request_anchor: true,
      },
    ],
    root_errors: [],
    latest_devices: [],
  });
  mocks.deriveChild.mockResolvedValue({ id: 100 });
  mocks.attachChild.mockResolvedValue({ id: 99 });
  mocks.detachChild.mockResolvedValue({ id: 99 });
  mocks.jobParameterProjection.mockResolvedValue({
    layer: 'L3',
    context: {
      plan_id: 7,
      plan_run_id: 12,
      job_id: 3001,
      device_id: 1,
      host_id: 'host-101',
      read_at: '2026-10-11T00:00:00.000000Z',
      authority: 'job pipeline_def',
    },
    steps: [{
      step_key: 'monkey_check',
      script_name: 'monkey_check',
      script_version: '1.0.0',
      stage: 'patrol',
      sort_order: 0,
      enabled: true,
      executes: true,
      metadata_missing: false,
      params: [{
        path: ['ssid'],
        label: 'SSID',
        meaning: 'WiFi',
        state: 'actual',
        source: 'dispatch_injection',
        value: 'ssid-device-1',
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
  mocks.getRun.mockResolvedValue({
    id: 12,
    plan_id: 7,
    status: 'RUNNING',
    run_type: 'MANUAL',
    triggered_by: 'tester@local',
    project_key: 'MLD',
    started_at: new Date(Date.now() - 90_000).toISOString(),
    ended_at: null,
    plan_snapshot: {
      schema_version: 1,
      plan: {
        id: 7,
        name: '24h 烧机',
        patrol_interval_seconds: 60,
        timeout_seconds: 86400,
        watcher_policy: { enabled: true, password: 'RAW_WATCHER' },
      },
      steps: [{
        stage: 'patrol',
        step_key: 'monkey_check',
        script_name: 'monkey_check',
        script_version: '1.0.0',
        nfs_path: '/nfs/monkey_check',
        param_schema: { type: 'object' },
        default_params: { password: 'RAW_DEFAULT' },
        timeout_seconds: 300,
        retry: 0,
        enabled: true,
        sort_order: 0,
      }],
    },
    parameter_projection: {
      layer: 'L2',
      context: {
        plan_id: 7,
        plan_run_id: 12,
        read_at: '2026-10-11T00:00:00.000000Z',
        authority: 'plan_snapshot 冻结；未回读当前 PlanStep 或 Script',
      },
      steps: [{
        step_key: 'monkey_check',
        script_name: 'monkey_check',
        script_version: '1.0.0',
        stage: 'patrol',
        sort_order: 0,
        enabled: true,
        executes: true,
        metadata_missing: false,
        params: [{
          path: ['password'],
          label: '密码',
          meaning: '敏感',
          state: 'explicit',
          source: 'step_override',
          value: 'SHOULD_NOT_RENDER',
          sensitive: true,
          is_set: true,
        }],
        settings: [],
      }],
      plan_settings: [],
      watcher_policy: {
        note: '异常采集策略独立于步骤参数',
        items: [{
          path: ['watcher', 'enabled'],
          label: '采集开关',
          meaning: '开关',
          state: 'explicit',
          source: 'schema_default',
          value: true,
          sensitive: false,
          is_set: true,
        }],
      },
      dispatch_decisions: [],
      safe_debug: {
        steps: [{ params: { password: '***' } }],
        plan_settings: {},
        watcher_policy: { enabled: true },
      },
    },
    run_context: {
      precheck: {
        phase: 'syncing',
        started_at: '2026-05-08T11:59:00Z',
        completed_at: null,
        hosts: {
          'host-101': {
            status: 'ok',
            checked_at: '2026-05-08T11:59:10Z',
            synced_at: null,
            scripts: [
              {
                name: 'monkey_check',
                version: '1.0.0',
                expected_sha: 'abcdef0123',
                actual_sha: 'abcdef0123',
                exists: true,
                ok: true,
              },
            ],
            sync_attempts: 0,
            error: null,
          },
          'host-202': {
            status: 'syncing',
            checked_at: '2026-05-08T11:59:11Z',
            synced_at: null,
            scripts: [
              {
                name: 'monkey_check',
                version: '1.0.0',
                expected_sha: 'abcdef0123',
                actual_sha: 'deadbeef99',
                exists: true,
                ok: false,
              },
            ],
            sync_attempts: 1,
            error: null,
          },
        },
        final_result: null,
        errors: [],
      },
    },
  });
  mocks.getTimeline.mockResolvedValue({
    plan_run_id: 12,
    current_stage: 'patrol',
    plan_name: '24h 烧机',
    triggered_at: new Date(Date.now() - 90_000).toISOString(),
    triggered_by: 'tester@local',
    run_type: 'MANUAL',
    stages: [
      {
        stage: 'init',
        status: 'completed',
        device_total: 8,
        device_succeeded: 8,
        device_failed: 0,
        steps: [],
      },
      {
        stage: 'patrol',
        status: 'running',
        device_total: 8,
        device_succeeded: 7,
        device_failed: 1,
        patrol_cycle_index: 142,
        patrol_interval_seconds: 60,
        steps: [],
      },
      {
        stage: 'teardown',
        status: 'pending',
        device_total: 0,
        device_succeeded: 0,
        device_failed: 0,
        steps: [],
      },
    ],
  });
  mocks.getEvents.mockResolvedValue({
    plan_run_id: 12,
    total: 3,
    events: [
      {
        ts: '2026-05-08T12:31:20Z',
        stage: 'patrol',
        severity: 'info',
        category: 'system',
        title: 'PATROL 进行中 · 周期 #12',
        description: '最近 3 分钟内 1 台设备上报心跳',
      },
      {
        ts: '2026-05-08T12:30:00Z',
        stage: 'patrol',
        severity: 'err',
        category: 'step',
        title: 'monkey_check 失败',
        description: 'DEV-3064 连续失败',
        device_serial: 'DEV-3064',
        job_id: 3064,
      },
      {
        ts: '2026-05-08T12:00:00Z',
        stage: 'trigger',
        severity: 'ok',
        category: 'trigger',
        title: 'PlanRun #12 启动',
        description: '触发方式 MANUAL · 用户 tester@local',
      },
    ],
    facets: {
      by_stage: { all: 3, trigger: 1, patrol: 2 },
      by_severity: { all: 3, ok: 1, info: 1, err: 1 },
    },
  });
  mocks.abort.mockResolvedValue({ plan_run_id: 12, status: 'FAILED' });
  const defaultDeviceItems = [
      {
        device_id: 1,
        device_serial: 'DEV-AAAA',
        device_model: 'Pixel 8',
        host_id: 'host-101',
        job_id: 3001,
        job_status: 'RUNNING',
        ui_status: 'running',
        job_exec_status: 'running',
        device_link_status: 'online',
        current_stage: 'patrol',
        current_step: 'monkey_check',
        patrol_cycle_count: 12,
        patrol_success_cycle_count: 12,
        patrol_failed_cycle_count: 0,
        current_failure_streak: 0,
        next_retry_at: null,
        manual_action: null,
        log_signal_count: 0,
        last_heartbeat_at: null,
        started_at: null,
        ended_at: null,
        plan_run_id: 12,
        host_name: 'Host-101',
        step_trace_count: 2,
        artifact_count: 0,
      },
      {
        device_id: 2,
        device_serial: 'DEV-BBBB',
        device_model: 'Pixel 8',
        host_id: 'host-101',
        job_id: 3002,
        job_status: 'RUNNING',
        ui_status: 'backoff',
        job_exec_status: 'backoff',
        device_link_status: 'online',
        current_stage: 'patrol',
        current_step: 'monkey_check',
        patrol_cycle_count: 12,
        patrol_success_cycle_count: 9,
        patrol_failed_cycle_count: 3,
        current_failure_streak: 4,
        next_retry_at: new Date(Date.now() + 30_000).toISOString(),
        manual_action: null,
        log_signal_count: 2,
        last_heartbeat_at: null,
        started_at: null,
        ended_at: null,
        plan_run_id: 12,
        host_name: 'Host-101',
        step_trace_count: 4,
        artifact_count: 0,
      },
    ];
  mocks.getDevices.mockResolvedValue({
    plan_run_id: 12,
    total: 2,
    filtered_total: 2,
    by_status: { all: 2, running: 1, backoff: 1 },
    by_link_status: { all: 2, online: 2 },
    by_host: { 'host-101': 2 },
    devices: defaultDeviceItems,
  });
  mocks.getDevicesMinimap.mockResolvedValue({
    plan_run_id: 12,
    facets: {
      total: 2,
      by_status: { all: 2, running: 1, backoff: 1 },
      by_link_status: { all: 2, online: 2 },
      by_host: { 'host-101': 2 },
    },
    hosts: { 'host-101': 'Host-101' },
    stuck_job_ids: [],
    devices: [
      {
        job_id: 3001,
        device_id: 1,
        device_serial: 'DEV-AAAA',
        host_id: 'host-101',
        job_exec_status: 'running',
        device_link_status: 'online',
        log_signal_count: 0,
      },
      {
        job_id: 3002,
        device_id: 2,
        device_serial: 'DEV-BBBB',
        host_id: 'host-101',
        job_exec_status: 'backoff',
        device_link_status: 'online',
        log_signal_count: 2,
      },
    ],
  });
  mocks.getJobDetail.mockImplementation(async (_runId: number, jobId: number) => {
    const found = defaultDeviceItems.find((item) => item.job_id === jobId);
    return found ?? { ...defaultDeviceItems[0], job_id: jobId, device_id: jobId, device_serial: `DEV-${jobId}` };
  });
  mocks.getJobTimeline.mockResolvedValue({
    plan_run_id: 12,
    job_id: 3001,
    total: 0,
    skip: 0,
    limit: 50,
    items: [],
  });
  mocks.getJobWatcherSignals.mockResolvedValue({
    plan_run_id: 12,
    job_id: 3002,
    total: 0,
    skip: 0,
    limit: 50,
    items: [],
  });
  mocks.getChain.mockResolvedValue({
    plan_run_id: 12,
    root_plan_run_id: 12,
    nodes: [],
  });
  mocks.getWatcherSummary.mockResolvedValue({
    plan_run_id: 12,
    time_scope: 'all',
    window_minutes: null,
    window_start_at: '2026-05-08T11:30:00Z',
    window_end_at: '2026-05-08T12:30:00Z',
    categories: [
      {
        category: 'AEE',
        count: 2,
        affected_device_count: 1,
        trend_change: 1,
        latest_device_serial: 'DEV-BBBB',
        latest_detected_at: '2026-05-08T12:25:00Z',
      },
    ],
    total: 2,
    affected_device_count: 1,
    total_devices: 2,
    abnormal_rate: 0.5,
    supports_origin_split: true,
    current_run: {
      total_events: 2,
      affected_device_count: 1,
      top_package_name: 'com.runtime.camera',
      top_subtype: 'JE',
      subtype_distribution: [{ subtype: 'JE', group: 'AEE', count: 2, share: 1 }],
      package_ranking: [
        {
          package_name: 'com.runtime.camera',
          total_count: 2,
          affected_device_count: 1,
          latest_detected_at: '2026-05-08T12:25:00Z',
          subtype_breakdown: [{ subtype: 'JE', count: 2 }],
        },
      ],
    },
    preexisting: {
      total_events: 0,
      affected_device_count: 0,
      top_package_name: null,
      top_subtype: null,
      subtype_distribution: [],
      package_ranking: [],
    },
  });
  mocks.manualRetryJob.mockResolvedValue({
    job_id: 3002,
    plan_run_id: 12,
    action: 'manual_retry',
    status: 'RUNNING',
    manual_action: 'RETRY_NOW',
    next_retry_at: new Date().toISOString(),
    current_failure_streak: 4,
  });
  mocks.manualExitJob.mockResolvedValue({
    job_id: 3002,
    plan_run_id: 12,
    action: 'manual_exit',
    status: 'RUNNING',
    manual_action: 'EXIT_REQUESTED',
    current_failure_streak: 4,
  });
  mocks.socketCallback.current = undefined;
});

describe('PlanRunDetailPage', () => {
  it.each([
    ['finishing', '收尾中', '剩余设备'],
    ['running', '运行中', '部分设备收尾中'],
  ])('uses the %s projection as the sole Run status with a separate device summary', async (uiStatus, label, prefix) => {
    const deadline = '2026-11-28T06:01:30Z';
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'RUNNING',
      ui_status: uiStatus,
      finishing_kind_counts: { teardown_disarm: 1, atomic_commit: 2 },
      finishing_deadline_at: deadline,
    });
    renderPage();

    const pill = await screen.findByTestId('plan-run-status-pill');
    expect(pill).toHaveTextContent(label);
    expect(pill).not.toHaveTextContent('RUNNING');
    const summary = screen.getByTestId('plan-run-finishing-summary');
    expect(summary).toHaveTextContent(`${prefix}：解除配置 ×1 · 刷机临界区保护 ×2`);
    expect(summary).toHaveTextContent(`最近截止 ${formatDateTimeFull(deadline)}`);
    expect(summary).not.toHaveTextContent(/解除配置中|刷机临界区保护中|\d+s|已到期/);
    expect(summary.querySelector('[data-kind="plan-run"]')).toBeNull();
  });

  it('#2623：详情页显式 opt-out 内嵌 jobs（占 detail 响应 98.9%，本页不消费）', async () => {
    renderPage();
    await waitFor(() =>
      expect(mocks.getRun).toHaveBeenCalledWith(12, { includeJobs: false }),
    );
  });

  it('renders Hero / Minimap / Stepper / DeviceTable / Watcher without duplicate dispatch/stepper blocks', async () => {
    renderPage();
    await waitFor(() =>
      expect(screen.getByTestId('plan-run-status-pill')).toHaveTextContent('运行中'),
    );
    // #447：hero 显示归属项目 key（plan_run 快照归属）
    expect(screen.getByTitle('归属项目 MLD')).toBeInTheDocument();
    // 派发门禁与业务流进展收口在「派发与诊断」子栏，Minimap 下方不再重复显示
    expect(screen.queryByTestId('precheck-row')).not.toBeInTheDocument();
    expect(screen.queryByTestId('business-flow-stepper')).not.toBeInTheDocument();
    expect(await screen.findByTestId('device-overview')).toBeInTheDocument();
    // AnomalyDashboard (mocked) uses watcher-summary testid for backward compat
    expect(await screen.findByTestId('watcher-summary')).toBeInTheDocument();
    // 切换至「派发与诊断」子栏后，派发门禁与业务流进展完整可见且仅出现一次
    fireEvent.click(screen.getByTestId('plan-run-section-diagnostics'));
    expect(screen.getByTestId('precheck-row')).toHaveTextContent('健康预检');
    expect(screen.getByTestId('precheck-row')).toHaveTextContent('host-202');
    expect(screen.getByTestId('precheck-row')).toHaveTextContent('1/2');
    expect(screen.getAllByTestId('business-flow-stepper')).toHaveLength(1);
    // Switch to table view to verify row content
    fireEvent.click(screen.getByTestId('device-overview-table-btn'));
    // BACKOFF row visible with red failure streak
    expect(await screen.findByTestId('device-row-3002')).toHaveTextContent('退避');
    // 概览/日志 tab 存在;逐条事件流已迁至日志页(详情页无 event-list)
    expect(screen.getByTestId('plan-run-tabs')).toBeInTheDocument();
    expect(screen.queryByTestId('event-list')).not.toBeInTheDocument();
  });

  it('aborts the PlanRun via the Topbar confirm dialog', async () => {
    renderPage();
    await waitFor(() => screen.getByTestId('plan-run-abort-btn'));
    fireEvent.click(screen.getByTestId('plan-run-abort-btn'));
    fireEvent.click(await screen.findByTestId('plan-run-abort-confirm'));
    await waitFor(() =>
      expect(mocks.abort).toHaveBeenCalledWith(12, { reason: 'aborted_by_user' }),
    );
  });

  it('navigates back to the PlanRun list', async () => {
    renderPage();
    fireEvent.click(await screen.findByText(/返回执行列表/));
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs');
  });

  it('preserves list filter query when navigating back via state.from', async () => {
    renderPage([
      {
        pathname: '/execution/plan-runs/12',
        state: { from: '/execution/plan-runs?project=P532AA' },
      },
    ]);
    fireEvent.click(await screen.findByText(/返回执行列表/));
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs?project=P532AA');
  });

  it('reruns a terminal PlanRun with the recorded device set', async () => {
    mocks.getRun.mockResolvedValue({
      id: 12,
      plan_id: 7,
      status: 'SUCCESS',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date(Date.now() - 90_000).toISOString(),
      ended_at: new Date().toISOString(),
      run_context: { dispatch_device_ids: [3, 5, 8] },
    });
    renderPage();

    fireEvent.click(await screen.findByTestId('plan-run-rerun-btn'));

    await waitFor(() => {
      expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-execute?plan=7&devices=3,5,8');
    });
    expect(mocks.listJobs).not.toHaveBeenCalled();
  });

  it('falls back to job device ids when dispatch_device_ids is absent', async () => {
    mocks.getRun.mockResolvedValue({
      id: 12,
      plan_id: 7,
      status: 'FAILED',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date(Date.now() - 90_000).toISOString(),
      ended_at: new Date().toISOString(),
      run_context: {},
    });
    mocks.listJobs.mockResolvedValue([
      { id: 1, device_id: 3, status: 'FAILED' },
      { id: 2, device_id: 3, status: 'FAILED' },
      { id: 3, device_id: 9, status: 'COMPLETED' },
    ]);
    renderPage();

    fireEvent.click(await screen.findByTestId('plan-run-rerun-btn'));

    await waitFor(() => {
      expect(mocks.listJobs).toHaveBeenCalledWith(12);
      expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-execute?plan=7&devices=3,9');
    });
  });

  it('opens the device drawer and triggers manual retry via confirm dialog', async () => {
    renderPage();
    // Click grid cell to open drawer (default grid view in DeviceOverview)
    fireEvent.click(await screen.findByTestId('minimap-cell-3002'));
    expect(await screen.findByTestId('device-drawer')).toBeInTheDocument();
    fireEvent.click(await screen.findByTestId('device-drawer-retry-btn'));
    fireEvent.click(await screen.findByTestId('device-drawer-confirm'));
    await waitFor(() => expect(mocks.manualRetryJob).toHaveBeenCalledWith(12, 3002));
  });

  it('opens device report via the drawer', async () => {
    renderPage();
    // Click grid cell to open drawer (default grid view in DeviceOverview)
    fireEvent.click(await screen.findByTestId('minimap-cell-3001'));
    fireEvent.click(await screen.findByTestId('device-drawer-open-report'));
    // #2420：权威形状改为 /jobs/:jobId/report，且带上当前的 run id 让报告端点做归属
    // 校验（本文件把 useParams 桩成 { runId: '12' }，所以这里断言的是**带参数**那一支；
    // 拿不到数字 run id 时不编 `planRun=undefined` 的行为由 PlanRunDetailPage 里的
    // /^\d+$/ 守卫保证）。
    expect(mocks.navigate).toHaveBeenCalledWith('/jobs/3001/report?planRun=12');
  });

  it('renders device overview at top and business-flow stepper in diagnostics tab', async () => {
    renderPage();
    expect(await screen.findByTestId('device-overview')).toBeInTheDocument();
    expect(screen.queryByTestId('business-flow-stepper')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('plan-run-section-diagnostics'));
    expect(await screen.findByTestId('business-flow-stepper')).toBeInTheDocument();
  });

  // #2441：本组原为一个长用例（JOB_STATUS + WATCHER_SIGNAL + PRECHECK_UPDATE 串跑）。
  // #2369 给 JOB_STATUS / PRECHECK_UPDATE 加了 2s 合流后，串跑会在默认 5s 用例超时内
  // 攒够三段等待而超时；拆成各自只等一个窗口——既避开超时，也让失败点自己说话。
  // #2442 合入 main 后保留 PLAN_RUN_STATUS 覆盖，作为独立用例。
  it('invalidates devices+timeline on a JOB_STATUS burst (coalesced), never watcher', async () => {
    renderPage();
    await waitFor(() => screen.getByTestId('device-overview'));
    expect(typeof mocks.socketCallback.current).toBe('function');

    mocks.getDevicesMinimap.mockClear();
    mocks.getTimeline.mockClear();
    mocks.getWatcherSummary.mockClear();

    // 连推两次：合流窗口内只应触发**一次** REST 失效（#2369 的合流语义本身也得有断言，
    // 否则「去掉合流」不会让任何用例变红）。
    mocks.socketCallback.current!({
      type: 'JOB_STATUS',
      payload: { job_id: 3002, status: 'RUNNING' },
    });
    mocks.socketCallback.current!({
      type: 'JOB_STATUS',
      payload: { job_id: 3002, status: 'RUNNING' },
    });

    await waitFor(() => expect(mocks.getDevicesMinimap).toHaveBeenCalled(), COALESCE_WAIT);
    expect(mocks.getDevicesMinimap).toHaveBeenCalledTimes(1);
    expect(mocks.getTimeline).toHaveBeenCalled();
    // watcher 只由 WATCHER_SIGNAL 失效
    expect(mocks.getWatcherSummary).not.toHaveBeenCalled();
  });

  it('invalidates watcher (debounced) on WATCHER_SIGNAL, devices untouched', async () => {
    renderPage();
    await waitFor(() => screen.getByTestId('device-overview'));

    mocks.getDevicesMinimap.mockClear();
    mocks.getWatcherSummary.mockClear();

    // Push a WATCHER_SIGNAL — watcher should refetch (coalesced), devices should not.
    mocks.socketCallback.current!({
      type: 'WATCHER_SIGNAL',
      payload: { job_id: 3002, category: 'AEE', inserted_count: 1 },
    });

    await waitFor(() => expect(mocks.getWatcherSummary).toHaveBeenCalled(), COALESCE_WAIT);
    expect(mocks.getDevicesMinimap).not.toHaveBeenCalled();
  });

  it('invalidates run+timeline+devices on PLAN_RUN_STATUS', async () => {
    renderPage();
    await waitFor(() => screen.getByTestId('device-overview'));

    mocks.getRun.mockClear();
    mocks.getTimeline.mockClear();
    mocks.getDevicesMinimap.mockClear();

    mocks.socketCallback.current!({
      type: 'PLAN_RUN_STATUS',
      payload: { status: 'SUCCESS' },
    });
    await waitFor(() => expect(mocks.getRun).toHaveBeenCalled());
    expect(mocks.getTimeline).toHaveBeenCalled();
    expect(mocks.getDevicesMinimap).toHaveBeenCalled();
  });

  it('invalidates run+timeline+devices on PRECHECK_UPDATE (coalesced)', async () => {
    renderPage();
    await waitFor(() => screen.getByTestId('device-overview'));

    mocks.getRun.mockClear();
    mocks.getTimeline.mockClear();
    mocks.getDevicesMinimap.mockClear();

    mocks.socketCallback.current!({
      type: 'PRECHECK_UPDATE',
      payload: { phase: 'syncing', dispatch_status: 'running' },
    });

    await waitFor(() => expect(mocks.getRun).toHaveBeenCalled(), COALESCE_WAIT);
    expect(mocks.getTimeline).toHaveBeenCalled();
    expect(mocks.getDevicesMinimap).toHaveBeenCalled();
  });

  it('hides the dispatch gate card when precheck is absent', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'SUCCESS',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-05-08T11:00:00Z',
      ended_at: '2026-05-08T11:30:00Z',
      run_context: null,
    });
    renderPage();
    await waitFor(() => screen.getByTestId('plan-run-status-pill'));
    expect(screen.queryByTestId('precheck-row')).not.toBeInTheDocument();
    // Hero should NOT render the abort button on terminal runs.
    expect(screen.queryByTestId('plan-run-abort-btn')).not.toBeInTheDocument();
    // #529 + U5-2：终态 PlanRun 切至「日志与交付」页签后展示 DLE 归档卡
    fireEvent.click(screen.getByTestId('plan-run-section-delivery'));
    await waitFor(() => expect(mocks.getLogEvents).toHaveBeenCalled());
    expect(screen.getByTestId('log-events-card')).toBeInTheDocument();
  });

  it('keeps precheck summary visible for active runs after precheck ready', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-05-08T11:00:00Z',
      ended_at: null,
      run_context: {
        precheck: {
          phase: 'ready',
          started_at: '2026-05-08T11:00:05Z',
          completed_at: '2026-05-08T11:01:00Z',
          hosts: {
            'host-101': {
              status: 'ok',
              checked_at: '2026-05-08T11:00:10Z',
              synced_at: null,
              scripts: [],
              sync_attempts: 0,
              error: null,
            },
          },
          final_result: 'ready',
          errors: [],
        },
        dispatch_state: {
          status: 'completed',
          enqueued_at: '2026-05-08T11:01:01Z',
          started_at: '2026-05-08T11:01:05Z',
          completed_at: '2026-05-08T11:01:20Z',
          last_error: null,
        },
      },
    });

    renderPage();

    await waitFor(() => screen.getByTestId('plan-run-status-pill'));
    fireEvent.click(screen.getByTestId('plan-run-section-diagnostics'));
    expect(screen.getByTestId('precheck-row')).toBeInTheDocument();
    expect(screen.getByTestId('precheck-row')).toHaveTextContent('通过');
  });

  it('keeps host details visible while dispatch is still running after precheck ready', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-05-08T11:00:00Z',
      ended_at: null,
      run_context: {
        precheck: {
          phase: 'syncing',
          started_at: '2026-05-08T11:00:05Z',
          completed_at: null,
          hosts: {
            'host-101': {
              status: 'syncing',
              checked_at: '2026-05-08T11:00:10Z',
              synced_at: null,
              scripts: [],
              sync_attempts: 1,
              error: null,
            },
          },
          final_result: null,
          errors: [],
        },
        dispatch_state: {
          status: 'running',
          enqueued_at: '2026-05-08T11:01:01Z',
          started_at: '2026-05-08T11:01:05Z',
          completed_at: null,
          last_error: null,
        },
      },
    });

    renderPage();

    await waitFor(() => screen.getByTestId('plan-run-status-pill'));
    fireEvent.click(screen.getByTestId('plan-run-section-diagnostics'));
    expect(screen.getByTestId('precheck-row')).toBeInTheDocument();
    expect(screen.getByTestId('precheck-row')).toHaveTextContent('同步中');
    expect(screen.getByTestId('precheck-row')).toHaveTextContent('host-101');
  });

  it('shows chain dispatch failure banner when result_summary records failure', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'SUCCESS',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-05-08T11:00:00Z',
      ended_at: '2026-05-08T13:00:00Z',
      result_summary: {
        total: 2,
        completed: 2,
        chain_dispatch_failed: {
          at: '2026-05-08T13:00:01Z',
          error: 'Plan 8: scripts unavailable at dispatch',
        },
      },
      run_context: null,
    });
    mocks.getChain.mockResolvedValueOnce({
      plan_run_id: 12,
      root_plan_run_id: 12,
      nodes: [
        {
          plan_id: 7,
          plan_name: '24h 烧机',
          plan_run_id: 12,
          status: 'SUCCESS',
          chain_index: 0,
          is_current: true,
          is_blocked: false,
        },
        {
          plan_id: 11,
          plan_name: '后置回收',
          plan_run_id: null,
          status: 'pending',
          chain_index: 1,
          is_current: false,
          is_blocked: true,
          block_reason: '下游 Plan 派发失败: Plan 8: scripts unavailable at dispatch',
        },
      ],
    });

    renderPage();

    const banner = await screen.findByTestId('chain-dispatch-failed-banner');
    expect(banner).toHaveTextContent('下游 Plan 派发失败');
    expect(banner).toHaveTextContent('scripts unavailable');
    expect(screen.getByTestId('chain-node-11')).toHaveTextContent('暂不触发');
  });

  it('shows stuck-jobs banner when backend marks RUNNING job as stuck', async () => {
    mocks.getDevicesMinimap.mockResolvedValueOnce({
      plan_run_id: 12,
      facets: {
        total: 1,
        by_status: { all: 1, running: 1 },
        by_link_status: { all: 1, online: 1 },
        by_host: { 'host-101': 1 },
      },
      hosts: { 'host-101': 'Host-101' },
      stuck_job_ids: [3001],
      devices: [
        {
          job_id: 3001,
          device_id: 1,
          device_serial: 'DEV-STALE',
          host_id: 'host-101',
          job_exec_status: 'running',
          device_link_status: 'online',
          log_signal_count: 0,
        },
      ],
    });

    renderPage();

    const banner = await screen.findByTestId('stuck-jobs-banner');
    expect(banner).toHaveTextContent('1 个 Job 心跳超时');
    expect(banner).toHaveTextContent('可能已断开');
    expect(banner).toHaveTextContent('DEV-STALE');
  });

  it('renders agent_offline precheck failure in dispatch gate', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'FAILED',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-05-08T11:00:00Z',
      ended_at: '2026-05-08T11:00:30Z',
      run_context: {
        precheck: {
          phase: 'failed',
          started_at: '2026-05-08T11:00:00Z',
          completed_at: '2026-05-08T11:00:30Z',
          final_result: 'failed',
          errors: ['agent_offline: host-202'],
          sync_max_attempts: 1,
          hosts: {
            'host-202': {
              status: 'failed',
              checked_at: '2026-05-08T11:00:11Z',
              synced_at: null,
              scripts: [],
              sync_attempts: 0,
              error: 'agent_offline',
            },
          },
        },
        dispatch_state: {
          status: 'failed',
          enqueued_at: '2026-05-08T11:00:00Z',
          started_at: '2026-05-08T11:00:05Z',
          completed_at: '2026-05-08T11:00:30Z',
          last_error: 'precheck:agent_offline: host-202',
        },
      },
    });
    renderPage();
    await waitFor(() => screen.getByTestId('plan-run-section-diagnostics'));
    fireEvent.click(screen.getByTestId('plan-run-section-diagnostics'));
    await waitFor(() => screen.getByTestId('dispatch-gate-card'));
    expect(screen.getAllByText(/agent_offline: host-202/).length).toBeGreaterThan(0);
    expect(screen.getByTestId('dispatch-gate-host-host-202')).toHaveTextContent(
      'agent_offline',
    );
  });

  it('renders failed dispatch state without precheck and honors retryable=false', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'FAILED',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-05-08T11:00:00Z',
      ended_at: '2026-05-08T11:00:10Z',
      run_context: {
        dispatch_state: {
          status: 'failed',
          enqueued_at: '2026-05-08T11:00:00Z',
          completed_at: '2026-05-08T11:00:10Z',
          last_error: 'dispatch queue unavailable',
          retryable: false,
        },
      },
    });

    renderPage();

    await waitFor(() => screen.getByTestId('plan-run-section-diagnostics'));
    fireEvent.click(screen.getByTestId('plan-run-section-diagnostics'));
    const gate = await screen.findByTestId('dispatch-gate-card');
    expect(gate).toHaveTextContent('dispatch queue unavailable');
    expect(gate).toHaveTextContent('failed');
    expect(screen.queryByTestId('precheck-row')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dispatch-gate-retry-button')).not.toBeInTheDocument();
  });

  it('keeps dispatch gate visible for RUNNING V2 runs without precheck blob', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 96,
      plan_id: 7,
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-07-23T08:00:00Z',
      ended_at: null,
      run_context: {
        dispatch_state: {
          status: 'queued',
          enqueued_at: '2026-07-23T08:00:00Z',
          started_at: '2026-07-23T08:00:05Z',
          completed_at: null,
          last_error: null,
        },
      },
    });

    renderPage();

    await waitFor(() => screen.getByTestId('plan-run-section-diagnostics'));
    fireEvent.click(screen.getByTestId('plan-run-section-diagnostics'));
    const gate = await screen.findByTestId('dispatch-gate-card');
    expect(gate).toHaveTextContent('派发完成');
    expect(screen.queryByTestId('precheck-row')).not.toBeInTheDocument();
  });

  it('keeps an open drawer synchronized with the latest single-job detail query', async () => {
    let job3002Calls = 0;
    mocks.getJobDetail.mockImplementation(async (_runId: number, jobId: number) => {
      if (jobId === 3002) {
        job3002Calls += 1;
        return {
          plan_run_id: 12,
          device_id: 2,
          device_serial: 'DEV-LIVE',
          host_id: 'host-101',
          host_name: 'Host-101',
          job_id: 3002,
          job_status: 'RUNNING',
          ui_status: job3002Calls === 1 ? 'running' : 'backoff',
          job_exec_status: job3002Calls === 1 ? 'running' : 'backoff',
          device_link_status: 'online',
          current_stage: 'patrol',
          current_step: job3002Calls === 1 ? 'before-refetch' : 'after-refetch',
          patrol_cycle_count: job3002Calls,
          patrol_success_cycle_count: 1,
          patrol_failed_cycle_count: job3002Calls === 1 ? 0 : 1,
          current_failure_streak: job3002Calls === 1 ? 0 : 1,
          manual_action: null,
          log_signal_count: 0,
          step_trace_count: 0,
          artifact_count: 0,
        };
      }
      return {
        plan_run_id: 12,
        device_id: 1,
        device_serial: 'DEV-AAAA',
        host_id: 'host-101',
        host_name: 'Host-101',
        job_id: jobId,
        job_status: 'RUNNING',
        ui_status: 'running',
        job_exec_status: 'running',
        device_link_status: 'online',
        current_stage: 'patrol',
        current_step: 'monkey_check',
        patrol_cycle_count: 1,
        patrol_success_cycle_count: 1,
        patrol_failed_cycle_count: 0,
        current_failure_streak: 0,
        manual_action: null,
        log_signal_count: 0,
        step_trace_count: 0,
        artifact_count: 0,
      };
    });

    renderPage();
    fireEvent.click(await screen.findByTestId('minimap-cell-3002'));
    await waitFor(() =>
      expect(screen.getByTestId('device-drawer')).toHaveTextContent('before-refetch'),
    );
    // 详情加载成功后预取相邻 3001 单机详情，绝不预取时间线或异常明细
    await waitFor(() => expect(mocks.getJobDetail).toHaveBeenCalledWith(12, 3001));
    expect(mocks.getJobTimeline).not.toHaveBeenCalled();
    expect(mocks.getJobWatcherSignals).not.toHaveBeenCalled();

    mocks.socketCallback.current!({
      type: 'JOB_STATUS',
      payload: { job_id: 3002, status: 'RUNNING' },
    });

    await waitFor(
      () => expect(screen.getByTestId('device-drawer')).toHaveTextContent('after-refetch'),
      COALESCE_WAIT,
    );
  }, PLAN_RUN_SOCKET_COALESCE_MS + 8_000);

  // #780：归档提示的真实触发形状——后端只产出 `archive.scan_status`
  // （`readiness` / `ready_for_extract` 全 git 史从不产出，原夹具属「盲区自洽」）。
  const finalArchiveRun = (status: string) => ({
    id: 12,
    plan_id: 7,
    status,
    run_type: 'MANUAL',
    started_at: '2026-05-08T11:00:00Z',
    ended_at: '2026-05-08T11:30:00Z',
    run_context: null,
    capabilities: { final_archive: true },
  });

  const finalArchiveSummary = (scanStatus: string | null) => ({
    plan_run_id: 12,
    time_scope: 'all',
    window_start_at: '2026-05-08T11:00:00Z',
    window_end_at: '2026-05-08T11:30:00Z',
    categories: [],
    total: 0,
    affected_device_count: 0,
    total_devices: 0,
    abnormal_rate: 0,
    archive: {
      ops_metrics: {
        pruned_total: 0,
        local_disk_usage_pct: null,
        spill_cycles: 0,
        spilled_total: 0,
      },
      scan_status: scanStatus,
    },
  });

  it('#780: 成功终态且 scan 已 merge 时弹出最终归档提示', async () => {
    mocks.getRun.mockResolvedValueOnce(finalArchiveRun('SUCCESS'));
    mocks.getWatcherSummary.mockResolvedValueOnce(finalArchiveSummary('merged'));

    renderPage();

    expect(
      await screen.findByText('PlanRun 已结束 — 是否最终归档？'),
    ).toBeInTheDocument();
  });

  // GUI 评测 2026-09-14：曾被报「暂不归档点击无效」——线上复现为自动化点击
  // 被 DOM 重渲染打断的伪象，代码路径无缺陷；此回归测试钉住取消行为。
  it('#780 回归: 点击「暂不归档」关闭弹窗且不触发 extract', async () => {
    mocks.getRun.mockResolvedValueOnce(finalArchiveRun('SUCCESS'));
    mocks.getWatcherSummary.mockResolvedValueOnce(finalArchiveSummary('merged'));

    renderPage();

    fireEvent.click(await screen.findByRole('button', { name: '暂不归档' }));

    await waitFor(() => {
      expect(
        screen.queryByText('PlanRun 已结束 — 是否最终归档？'),
      ).not.toBeInTheDocument();
    });
    expect(mocks.triggerExtract).not.toHaveBeenCalled();
  });

  it('#780: FAILED 终态不弹提示（后端 extract 对 FAILED 无条件 409）', async () => {
    mocks.getRun.mockResolvedValueOnce(finalArchiveRun('FAILED'));
    mocks.getWatcherSummary.mockResolvedValueOnce(finalArchiveSummary('merged'));

    renderPage();
    await screen.findByTestId('watcher-summary');

    expect(
      screen.queryByText('PlanRun 已结束 — 是否最终归档？'),
    ).not.toBeInTheDocument();
  });

  it('#780: scan 未 merge 时不弹提示（extract 会因缺 merge 结果 409）', async () => {
    mocks.getRun.mockResolvedValueOnce(finalArchiveRun('SUCCESS'));
    mocks.getWatcherSummary.mockResolvedValueOnce(finalArchiveSummary('scanned'));

    renderPage();
    await screen.findByTestId('watcher-summary');

    expect(
      screen.queryByText('PlanRun 已结束 — 是否最终归档？'),
    ).not.toBeInTheDocument();
  });

  it('surfaces mixed watcher failure in precheck summary row', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'FAILED',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-05-08T11:00:00Z',
      ended_at: '2026-05-08T11:00:30Z',
      run_context: {
        precheck: {
          phase: 'failed',
          started_at: '2026-05-08T11:00:00Z',
          completed_at: '2026-05-08T11:00:30Z',
          final_result: 'failed',
          errors: ['watch激活与不激活的节点不能同时在一个计划中'],
          sync_max_attempts: 1,
          gate_failure: {
            code: 'MIXED_WATCHER_ACTIVITY',
            message: 'watch激活与不激活的节点不能同时在一个计划中',
            inactive_host_ids: ['host-202', 'host-303'],
          },
          hosts: {
            'host-101': {
              status: 'pending',
              checked_at: null,
              synced_at: null,
              scripts: [],
              sync_attempts: 0,
              error: null,
            },
            'host-202': {
              status: 'failed',
              checked_at: null,
              synced_at: null,
              scripts: [],
              sync_attempts: 0,
              error: 'watcher_inactive',
            },
            'host-303': {
              status: 'failed',
              checked_at: null,
              synced_at: null,
              scripts: [],
              sync_attempts: 0,
              error: 'watcher_inactive',
            },
          },
        },
        dispatch_state: {
          status: 'failed',
          enqueued_at: '2026-05-08T11:00:00Z',
          started_at: '2026-05-08T11:00:05Z',
          completed_at: '2026-05-08T11:00:30Z',
          last_error: 'precheck:MIXED_WATCHER_ACTIVITY',
        },
      },
    });

    renderPage();

    await waitFor(() => screen.getByTestId('plan-run-section-diagnostics'));
    fireEvent.click(screen.getByTestId('plan-run-section-diagnostics'));
    const row = await screen.findByTestId('precheck-row');
    expect(row).toHaveTextContent('失败');
    expect(row).toHaveTextContent('watch激活与不激活的节点不能同时在一个计划中');
    expect(row).toHaveTextContent('不激活节点ID：host-202, host-303');
  });

  it('exports report via backend API', async () => {
    const blob = new Blob(['# PlanRun #12 Report'], { type: 'text/plain' });
    mocks.exportReport.mockResolvedValueOnce(blob);
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const createObjectURL = vi.fn(() => 'blob:mock');
    const revokeObjectURL = vi.fn();
    vi.stubGlobal('URL', {
      ...URL,
      createObjectURL,
      revokeObjectURL,
    });

    const user = userEvent.setup();
    renderPage();
    await waitFor(() => screen.getByTestId('plan-run-export-btn'));
    await user.click(screen.getByTestId('plan-run-export-btn'));
    await user.click(await screen.findByTestId('plan-run-export-md'));

    await waitFor(() => {
      expect(mocks.exportReport).toHaveBeenCalledWith(12, 'markdown');
    });
    expect(createObjectURL).toHaveBeenCalledWith(blob);
    clickSpy.mockRestore();
    vi.unstubAllGlobals();
  });

  it('#3653 U4: 查看快照消费 L2，切设备读 L3，不渲染原始参数', async () => {
    renderPage();
    await waitFor(() => screen.getByTestId('plan-run-snapshot-btn'));
    expect(mocks.jobParameterProjection).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('plan-run-snapshot-btn'));
    expect(await screen.findByTestId('plan-snapshot-drawer')).toBeInTheDocument();
    expect(screen.getByTestId('parameter-layer')).toHaveTextContent('L2');
    expect(screen.queryByText('RAW_DEFAULT')).not.toBeInTheDocument();
    expect(screen.queryByText('RAW_WATCHER')).not.toBeInTheDocument();
    expect(screen.queryByText('SHOULD_NOT_RENDER')).not.toBeInTheDocument();
    expect(screen.getByText('异常采集策略独立于步骤参数')).toBeInTheDocument();

    fireEvent.change(screen.getByTestId('snapshot-job-select'), { target: { value: '3001' } });
    await waitFor(() => expect(mocks.jobParameterProjection).toHaveBeenCalledWith(12, 3001));
    expect(await screen.findByTestId('snapshot-context-job')).toHaveTextContent('3001');
    expect(screen.getByTestId('snapshot-context-device')).toHaveTextContent('1');
    expect(screen.getByText('ssid-device-1')).toBeInTheDocument();

    mocks.jobParameterProjection.mockResolvedValueOnce({
      layer: 'L3',
      context: {
        plan_id: 7,
        plan_run_id: 12,
        job_id: 3002,
        device_id: 2,
        host_id: 'host-101',
        read_at: '2026-10-11T00:05:00.000000Z',
        authority: 'job pipeline_def',
      },
      steps: [{
        step_key: 'monkey_check',
        script_name: 'monkey_check',
        script_version: '1.0.0',
        stage: 'patrol',
        sort_order: 0,
        enabled: true,
        executes: true,
        metadata_missing: false,
        params: [{
          path: ['ssid'],
          label: 'SSID',
          meaning: 'WiFi',
          state: 'actual',
          source: 'dispatch_injection',
          value: 'ssid-device-2',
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
    fireEvent.change(screen.getByTestId('snapshot-job-select'), { target: { value: '3002' } });
    await waitFor(() => expect(mocks.jobParameterProjection).toHaveBeenCalledWith(12, 3002));
    expect(await screen.findByText('ssid-device-2')).toBeInTheDocument();
    expect(screen.queryByText('ssid-device-1')).not.toBeInTheDocument();
    expect(screen.queryByText('RAW_DEFAULT')).not.toBeInTheDocument();
  });

  it('#3653 U4: detail 缺少 parameter_projection 时抽屉不回退原始 JSON', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date(Date.now() - 90_000).toISOString(),
      ended_at: null,
      parameter_projection: null,
      plan_snapshot: {
        schema_version: 1,
        plan: { id: 7, name: 'legacy', watcher_policy: { password: 'LEGACY_SECRET' } },
        steps: [{
          stage: 'init',
          step_key: 'prepare',
          script_name: 'device_prepare',
          script_version: '1.0.0',
          default_params: { password: 'LEGACY_SECRET' },
          param_schema: { type: 'object' },
          timeout_seconds: 60,
          retry: 0,
          enabled: true,
          sort_order: 0,
        }],
      },
      run_context: null,
    });
    renderPage();
    fireEvent.click(await screen.findByTestId('plan-run-snapshot-btn'));
    expect(await screen.findByTestId('parameter-projection-unavailable')).toBeInTheDocument();
    expect(screen.queryByText('LEGACY_SECRET')).not.toBeInTheDocument();
    expect(screen.queryByText('default_params')).not.toBeInTheDocument();
  });

  it('B3-3: 默认 Minimap 视图不拉重表接口，切表格视图按 limit=50 真分页且支持 KPI 并集筛选', async () => {
    renderPage();
    await screen.findByTestId('minimap-cell-3001');
    expect(mocks.getDevicesMinimap).toHaveBeenCalledWith(12);
    expect(mocks.getDevices).not.toHaveBeenCalled();

    // 切到表格视图 → 按 limit=50 真分页拉取
    fireEvent.click(screen.getByTestId('device-overview-table-btn'));
    await waitFor(() => {
      expect(mocks.getDevices).toHaveBeenCalledWith(
        12,
        expect.objectContaining({ skip: 0, limit: 50 }),
      );
    });

    // 点击「Job 失联/退避」与「设备连接异常」发送真实并集参数
    fireEvent.click(screen.getByTestId('kpi-disconnected-backoff'));
    await waitFor(() => {
      expect(mocks.getDevices).toHaveBeenLastCalledWith(
        12,
        expect.objectContaining({ status: 'lost_or_backoff', skip: 0, limit: 50 }),
      );
    });

    fireEvent.click(screen.getByTestId('kpi-link-abnormal'));
    await waitFor(() => {
      expect(mocks.getDevices).toHaveBeenLastCalledWith(
        12,
        expect.objectContaining({ link_status: 'abnormal', skip: 0, limit: 50 }),
      );
    });
  });

  it('B3-3: ?drawer= 深链不在浏览集合中时独立加载单机详情且不猜测邻居', async () => {
    mocks.getJobDetail.mockResolvedValueOnce({
      plan_run_id: 12,
      job_id: 9999,
      device_id: 99,
      device_serial: 'DEV-OFFPAGE-9999',
      host_id: 'host-999',
      host_name: 'Host-999',
      job_status: 'RUNNING',
      ui_status: 'running',
      job_exec_status: 'running',
      device_link_status: 'online',
      current_stage: 'patrol',
      current_step: 'monkey_check',
      patrol_cycle_count: 5,
      patrol_success_cycle_count: 5,
      patrol_failed_cycle_count: 0,
      current_failure_streak: 0,
      manual_action: null,
      log_signal_count: 0,
      step_trace_count: 0,
      artifact_count: 0,
    });

    renderPage(['/execution/plan-runs/12?drawer=9999']);

    await waitFor(() => {
      expect(screen.getByTestId('device-drawer')).toHaveTextContent('DEV-OFFPAGE-9999');
    });
    expect(mocks.getJobDetail).toHaveBeenCalledWith(12, 9999);
    // 不在当前浏览集合中 → 不渲染猜测的上一台/下一台按钮，也不触发邻居预取
    expect(screen.queryByTestId('device-drawer-prev')).not.toBeInTheDocument();
    expect(screen.queryByTestId('device-drawer-next')).not.toBeInTheDocument();
    expect(mocks.getJobTimeline).not.toHaveBeenCalled();
    expect(mocks.getJobWatcherSignals).not.toHaveBeenCalled();
  });

  it('B15-U4: 含 FAILED 子计划的树视图正常展示扫描状态、根级汇总报错且不禁用日志入口', async () => {
    mocks.getTree.mockResolvedValueOnce({
      root_plan_run_id: 12,
      request_plan_run_id: 12,
      nodes: [
        {
          plan_run_id: 12,
          plan_id: 7,
          parent_plan_run_id: null,
          root_plan_run_id: 12,
          chain_role: 'root',
          chain_index: 0,
          status: 'SUCCESS',
          run_type: 'SCHEDULE',
          target_device_scope: null,
          started_at: '2026-12-03T00:00:00Z',
          ended_at: '2026-12-03T01:00:00Z',
          scan_status: 'done',
          merge_status: 'done',
          physical_root_plan_run_id: 12,
          is_request_anchor: true,
        },
        {
          plan_run_id: 15,
          plan_id: 7,
          parent_plan_run_id: 12,
          root_plan_run_id: 12,
          chain_role: 'catchup',
          chain_index: 1,
          status: 'FAILED',
          run_type: 'MANUAL',
          target_device_scope: 'failed_only',
          started_at: '2026-12-03T01:10:00Z',
          ended_at: '2026-12-03T01:40:00Z',
          scan_status: 'done',
          merge_status: 'skipped_failed',
          physical_root_plan_run_id: 12,
          is_request_anchor: false,
        },
      ],
      root_errors: [{ plan_run_id: 15, error: 'device_timeout' }],
      latest_devices: [],
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByTestId('tree-node-15')).toBeInTheDocument();
    });
    expect(screen.getByTestId('tree-node-role-15')).toHaveTextContent('补跑');
    expect(screen.getByTestId('tree-node-status-15')).toHaveTextContent('FAILED');
    expect(screen.getByTestId('tree-node-15')).toHaveTextContent('Scan: done');
    expect(screen.getByTestId('tree-node-15')).toHaveTextContent('Merge: skipped_failed');
    expect(screen.getByTestId('plan-run-tree-root-errors')).toHaveTextContent('PlanRun #15: device_timeout');

    const logsBtn = screen.getByTestId('tree-node-logs-15');
    expect(logsBtn).toBeEnabled();
    fireEvent.click(logsBtn);
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs/15?section=delivery');
  });

  it('B15-U4: 非 manual_attach、非终态或含子节点的子 Run 禁用解绑，仅合规叶子节点可解绑', async () => {
    mocks.getTree.mockResolvedValueOnce({
      root_plan_run_id: 12,
      request_plan_run_id: 12,
      nodes: [
        {
          plan_run_id: 12,
          plan_id: 7,
          parent_plan_run_id: null,
          root_plan_run_id: 12,
          chain_role: 'root',
          chain_index: 0,
          status: 'SUCCESS',
          run_type: 'SCHEDULE',
          target_device_scope: null,
          started_at: '2026-12-03T00:00:00Z',
          ended_at: '2026-12-03T01:00:00Z',
          scan_status: 'done',
          merge_status: 'done',
          physical_root_plan_run_id: 12,
          is_request_anchor: true,
        },
        {
          plan_run_id: 15,
          plan_id: 7,
          parent_plan_run_id: 12,
          root_plan_run_id: 12,
          chain_role: 'catchup',
          chain_index: 1,
          status: 'FAILED',
          run_type: 'MANUAL',
          target_device_scope: 'failed_only',
          started_at: null,
          ended_at: null,
          scan_status: null,
          merge_status: null,
          physical_root_plan_run_id: 12,
          is_request_anchor: false,
        },
        {
          plan_run_id: 16,
          plan_id: 7,
          parent_plan_run_id: 12,
          root_plan_run_id: 12,
          chain_role: 'manual_attach',
          chain_index: 0,
          status: 'RUNNING',
          run_type: 'MANUAL',
          target_device_scope: null,
          started_at: null,
          ended_at: null,
          scan_status: null,
          merge_status: null,
          physical_root_plan_run_id: 16,
          is_request_anchor: false,
        },
        {
          plan_run_id: 17,
          plan_id: 7,
          parent_plan_run_id: 12,
          root_plan_run_id: 12,
          chain_role: 'manual_attach',
          chain_index: 0,
          status: 'SUCCESS',
          run_type: 'SCHEDULE',
          target_device_scope: null,
          started_at: null,
          ended_at: null,
          scan_status: null,
          merge_status: null,
          physical_root_plan_run_id: 17,
          is_request_anchor: false,
        },
        {
          plan_run_id: 18,
          plan_id: 7,
          parent_plan_run_id: 17,
          root_plan_run_id: 12,
          chain_role: 'manual_attach',
          chain_index: 1,
          status: 'SUCCESS',
          run_type: 'MANUAL',
          target_device_scope: null,
          started_at: null,
          ended_at: null,
          scan_status: null,
          merge_status: null,
          physical_root_plan_run_id: 18,
          is_request_anchor: false,
        },
      ],
      root_errors: [],
      latest_devices: [],
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByTestId('detach-node-18')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('detach-node-12')).not.toBeInTheDocument();
    expect(screen.getByTestId('detach-node-15')).toBeDisabled();
    expect(screen.getByTestId('detach-node-16')).toBeDisabled();
    expect(screen.getByTestId('detach-node-17')).toBeDisabled();
    expect(screen.getByTestId('detach-node-18')).toBeEnabled();

    fireEvent.click(screen.getByTestId('detach-node-18'));
    await waitFor(() => {
      expect(mocks.detachChild).toHaveBeenCalledWith(18);
    });
  });

  it('B15-U4: 挂载自身被前端拦截，后端拒绝非孤立/非终态子 Run 时展示明确错误反馈', async () => {
    mocks.attachChild.mockRejectedValueOnce(
      new Error('PlanRun 99 is not an orphan root (root_plan_run_id=50)'),
    );
    renderPage();

    await waitFor(() => {
      expect(screen.getByTestId('attach-child-btn')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId('attach-child-btn'));
    fireEvent.change(screen.getByTestId('attach-child-id-input'), { target: { value: '12' } });
    fireEvent.click(screen.getByTestId('attach-child-submit'));

    expect(screen.getByTestId('attach-child-error')).toHaveTextContent('不能将当前 PlanRun 挂载到自身');
    expect(mocks.attachChild).not.toHaveBeenCalled();

    fireEvent.change(screen.getByTestId('attach-child-id-input'), { target: { value: '99' } });
    fireEvent.click(screen.getByTestId('attach-child-submit'));

    await waitFor(() => {
      expect(screen.getByTestId('attach-child-error')).toHaveTextContent('PlanRun 99 is not an orphan root');
    });
  });

  it('B15-U4: 派生子计划校验正整数超时并正确提交参数', async () => {
    const user = userEvent.setup();
    renderPage();

    await waitFor(() => {
      expect(screen.getByTestId('derive-child-btn')).toBeInTheDocument();
    });

    await user.click(screen.getByTestId('derive-child-btn'));
    const timeoutToggle = screen.getByLabelText(/沿用主计划剩余时长/);
    await user.click(timeoutToggle);
    const timeoutInput = screen.getByLabelText(/自定义超时时长/);
    await user.clear(timeoutInput);
    await user.type(timeoutInput, '0');
    await user.type(screen.getByPlaceholderText('例如：101, 102'), '101');
    await user.click(screen.getByTestId('derive-child-submit'));

    expect(screen.getByTestId('derive-child-error')).toHaveTextContent('自定义超时时长必须为正整数');
    expect(mocks.deriveChild).not.toHaveBeenCalled();

    await user.clear(timeoutInput);
    await user.type(timeoutInput, '600');
    await user.click(screen.getByTestId('derive-child-submit'));

    await waitFor(() => {
      expect(mocks.deriveChild).toHaveBeenCalledWith(12, {
        chain_role: 'catchup',
        device_ids: [101],
        target_device_scope: 'failed_only',
        use_root_remaining_timeout: false,
        timeout_seconds: 600,
      });
    });
  });

  it('W2-U5: 移除旧双树并存，左侧唯一树导航支持在整场汇总与单次子节点 Minimap 间切换', async () => {
    mocks.getTree.mockResolvedValue({
      root_plan_run_id: 12,
      request_plan_run_id: 12,
      planned_device_count: 3,
      passed_device_count: 2,
      failed_device_count: 1,
      recoverable_online_count: 1,
      device_log_summary: {
        total: 4,
        by_event_type: { AEE: 3, ANR: 1 },
        representative_events: [
          {
            id: 'ev-1',
            plan_run_id: 15,
            device_serial: 'DEV-BBBB',
            event_type: 'AEE',
            event_subtype: 'JE',
            detected_at: '2026-12-03T01:25:00Z',
          },
        ],
      },
      nodes: [
        {
          plan_run_id: 12,
          plan_id: 7,
          parent_plan_run_id: null,
          root_plan_run_id: 12,
          chain_role: 'root',
          chain_index: 0,
          status: 'PARTIAL_SUCCESS',
          run_type: 'SCHEDULE',
          target_device_scope: null,
          started_at: '2026-12-03T00:00:00Z',
          ended_at: '2026-12-03T01:00:00Z',
          scan_status: 'done',
          merge_status: 'done',
          physical_root_plan_run_id: 12,
          is_request_anchor: true,
        },
        {
          plan_run_id: 15,
          plan_id: 7,
          parent_plan_run_id: 12,
          root_plan_run_id: 12,
          chain_role: 'catchup',
          chain_index: 1,
          status: 'SUCCESS',
          run_type: 'MANUAL',
          target_device_scope: 'failed_only',
          started_at: '2026-12-03T01:10:00Z',
          ended_at: '2026-12-03T01:40:00Z',
          scan_status: 'done',
          merge_status: 'done',
          physical_root_plan_run_id: 12,
          is_request_anchor: false,
        },
      ],
      root_errors: [],
      latest_devices: [
        {
          device_id: 1,
          device_serial: 'DEV-AAAA',
          host_id: 'host-101',
          device_status: 'ONLINE',
          has_active_lease: false,
          is_recoverable_online: false,
          recovery_blocker: 'job_not_recoverable',
          plan_run_id: 12,
          job_id: 3001,
          job_status: 'COMPLETED',
          ended_at: '2026-12-03T01:00:00Z',
        },
        {
          device_id: 2,
          device_serial: 'DEV-BBBB',
          host_id: 'host-101',
          device_status: 'ONLINE',
          has_active_lease: false,
          is_recoverable_online: true,
          recovery_blocker: null,
          plan_run_id: 15,
          job_id: 4002,
          job_status: 'FAILED',
          ended_at: '2026-12-03T01:40:00Z',
        },
      ],
    });

    renderPage();

    // 左侧唯一树导航渲染，且不再存在旧右侧主区 PlanRunTreePanel
    expect(await screen.findByTestId('plan-run-tree-sidebar')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-run-tree-panel')).not.toBeInTheDocument();
    expect(await screen.findByTestId('device-overview')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-node-context-bar')).toBeInTheDocument();

    // 点击「整场汇总」→ 主区切为整场汇总视图，隐藏单节点 Minimap
    fireEvent.click(screen.getByTestId('plan-run-tree-summary-item'));
    expect(await screen.findByTestId('plan-run-tree-summary-view')).toBeInTheDocument();
    expect(screen.queryByTestId('device-overview')).not.toBeInTheDocument();
    expect(screen.getByTestId('tree-summary-kpi-planned')).toHaveTextContent('3');
    expect(screen.getByTestId('tree-summary-kpi-passed')).toHaveTextContent('2');
    expect(screen.getByTestId('tree-summary-kpi-failed')).toHaveTextContent('1');
    expect(screen.getByTestId('tree-summary-kpi-recoverable')).toHaveTextContent('1');
    expect(screen.getByTestId('tree-summary-device-2')).toHaveTextContent('在线可补跑');
    expect(screen.getByTestId('tree-summary-log-section')).toHaveTextContent('累计 4 条归档日志事件');

    // 点击「按根树提单导出」→ 透传拓扑序 planRunIds 至提单工作台
    fireEvent.click(screen.getByTestId('tree-summary-handoff-btn'));
    expect(mocks.navigate).toHaveBeenCalledWith('/issue-tracker?tab=handoff&planRunIds=12,15');

    // 点击左侧子节点 #15 → 导航至子节点详情 Minimap
    fireEvent.click(screen.getByTestId('tree-node-select-15'));
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs/15', { state: null });

    // 点击整场汇总设备表中的子节点设备 #2 → 直达该子节点抽屉深链
    fireEvent.click(screen.getByTestId('tree-summary-device-2'));
    expect(mocks.navigate).toHaveBeenCalledWith('/execution/plan-runs/15?drawer=4002', { state: null });

    // 点击左侧当前节点 #12 → 切回当前节点 Minimap
    fireEvent.click(screen.getByTestId('tree-node-select-12'));
    expect(await screen.findByTestId('device-overview')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-run-tree-summary-view')).not.toBeInTheDocument();
  });

  it('#4574 U3: pure V1 run never mounts V2RunMonitoringPanel or calls V2 monitoring APIs', async () => {
    renderPage();

    expect(await screen.findByTestId('plan-run-section-monitoring')).toBeInTheDocument();
    await waitFor(() => expect(mocks.getRun).toHaveBeenCalled());
    expect(screen.queryByTestId('v2-run-monitoring-panel')).not.toBeInTheDocument();
    expect(mocks.v2LiveState).not.toHaveBeenCalled();
    expect(mocks.v2LogMonitor).not.toHaveBeenCalled();
  });

  it('#4574 U3: V2 run mounts V2RunMonitoringPanel only on monitoring section with six stages', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      plan_name: '24h 烧机',
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date().toISOString(),
      ended_at: null,
      run_context: { execution_engine: 'v2' },
    });
    mocks.v2LiveState.mockResolvedValue({
      plan_run_id: 12,
      v2_enabled: true,
      kv_available: true,
      execution_engine: 'v2',
      status: 'RUNNING',
      blind_job_count: 0,
      collector_health_blind: false,
      launch_receipt_count: 0,
      effective_timing_start: null,
      stages: {
        FLASH: 'RUNNING',
        PRE_TEST: 'PENDING',
        TEST_LAUNCH: 'PENDING',
        LOOP: 'PENDING',
        POST_TEST: 'PENDING',
        FINALIZATION: 'PENDING',
      },
      jobs: [],
    });
    mocks.v2LogMonitor.mockResolvedValue({
      plan_run_id: 12,
      v2_enabled: true,
      execution_engine: 'v2',
      blind_host_count: 0,
      occurrence_count: 0,
      device_count: 0,
      host_alerts: [],
      issue_groups: [],
      streams: [],
      risk_counts: { S: 0, A: 0, B: 0, UNKNOWN: 0 },
      representative_upload_counts: { VERIFIED: 0, GRANTED: 0, FAILED: 0, NONE: 0 },
    });

    renderPage();

    expect(await screen.findByTestId('v2-run-monitoring-panel')).toBeInTheDocument();
    expect(screen.getByTestId('v2-six-stage-progress')).toBeInTheDocument();
    expect(screen.getByTestId('watcher-summary')).toBeInTheDocument();
    expect(mocks.v2LiveState).toHaveBeenCalledWith(12);
    expect(mocks.v2LogMonitor).toHaveBeenCalledWith(12);
  });

  it('#4574 U3: V2 run does not mount the monitoring panel outside ?section=monitoring', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      plan_name: '24h 烧机',
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date().toISOString(),
      ended_at: null,
      run_context: { execution_engine: 'v2' },
    });

    renderPage(['/execution/plan-runs/12?section=diagnostics']);

    expect(await screen.findByTestId('plan-run-section-monitoring')).toBeInTheDocument();
    await waitFor(() => expect(mocks.getRun).toHaveBeenCalled());
    expect(screen.queryByTestId('v2-run-monitoring-panel')).not.toBeInTheDocument();
    expect(mocks.v2LiveState).not.toHaveBeenCalled();
  });

  it('#4574 U3: V2 run abort button routes to the tiered V2 abort dialog', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      plan_name: '24h 烧机',
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date().toISOString(),
      ended_at: null,
      run_context: { execution_engine: 'v2' },
    });
    mocks.v2LiveState.mockResolvedValue({
      plan_run_id: 12,
      v2_enabled: false,
      kv_available: false,
      execution_engine: 'v2',
      blind_job_count: 0,
      collector_health_blind: false,
      launch_receipt_count: 0,
    });

    renderPage();

    const abortBtn = await screen.findByTestId('plan-run-abort-btn');
    fireEvent.click(abortBtn);
    expect(await screen.findByTestId('plan-run-abort-v2-graceful')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-abort-v2-force')).toBeInTheDocument();
    expect(screen.getByTestId('plan-run-abort-v2-kill-open')).toBeInTheDocument();
    expect(screen.queryByTestId('plan-run-abort-confirm')).not.toBeInTheDocument();
  });

  it('#4575 U4: pure V1 run on ?section=delivery keeps V1 cards and never mounts V2DeliveryWorkbench or calls delivery APIs', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'SUCCESS',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: '2026-05-08T11:00:00Z',
      ended_at: '2026-05-08T11:30:00Z',
      run_context: null,
    });

    renderPage(['/execution/plan-runs/12?section=delivery']);

    expect(await screen.findByTestId('log-events-card')).toBeInTheDocument();
    expect(screen.queryByTestId('v2-delivery-workbench')).not.toBeInTheDocument();
    expect(mocks.v2DeliveryProjection).not.toHaveBeenCalled();
    expect(mocks.v2DeliveryListFreezePackages).not.toHaveBeenCalled();
  });

  it('#4575 U4: V2 run mounts V2DeliveryWorkbench on ?section=delivery and consumes delivery projection', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      plan_name: '24h 烧机',
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date().toISOString(),
      ended_at: null,
      run_context: { execution_engine: 'v2' },
    });

    renderPage(['/execution/plan-runs/12?section=delivery']);

    expect(await screen.findByTestId('v2-delivery-workbench')).toBeInTheDocument();
    expect(screen.getByTestId('v2-delivery-projection-states')).toBeInTheDocument();
    await waitFor(() => expect(mocks.v2DeliveryProjection).toHaveBeenCalledWith(12));
    await waitFor(() =>
      expect(mocks.v2DeliveryListFreezePackages).toHaveBeenCalledWith({
        root_plan_run_id: 12,
        limit: 20,
      }),
    );
    expect(screen.queryByTestId('v2-run-monitoring-panel')).not.toBeInTheDocument();
    expect(mocks.v2LiveState).not.toHaveBeenCalled();
  });

  it('#4575 U4: mixed engine run mounts V2DeliveryWorkbench on ?section=delivery', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      plan_name: '24h 烧机',
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date().toISOString(),
      ended_at: null,
      run_context: { execution_engine: 'mixed' },
    });

    renderPage(['/execution/plan-runs/12?section=delivery']);

    expect(await screen.findByTestId('v2-delivery-workbench')).toBeInTheDocument();
    await waitFor(() => expect(mocks.v2DeliveryProjection).toHaveBeenCalledWith(12));
  });

  it('#4575 U4: V2 run outside ?section=delivery never mounts V2DeliveryWorkbench or calls delivery projection', async () => {
    mocks.getRun.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      plan_name: '24h 烧机',
      status: 'RUNNING',
      run_type: 'MANUAL',
      triggered_by: 'tester@local',
      started_at: new Date().toISOString(),
      ended_at: null,
      run_context: { execution_engine: 'v2' },
    });

    renderPage(['/execution/plan-runs/12?section=diagnostics']);

    expect(await screen.findByTestId('plan-run-section-monitoring')).toBeInTheDocument();
    await waitFor(() => expect(mocks.getRun).toHaveBeenCalled());
    expect(screen.queryByTestId('v2-delivery-workbench')).not.toBeInTheDocument();
    expect(mocks.v2DeliveryProjection).not.toHaveBeenCalled();
    expect(mocks.v2LiveState).not.toHaveBeenCalled();
  });
});
