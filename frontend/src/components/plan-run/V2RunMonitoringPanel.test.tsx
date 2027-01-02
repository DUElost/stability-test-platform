import { render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { V2PlanRunLiveStateOut, V2PlanRunLogMonitorOut } from '@/utils/api/v2Client';

const mocks = vi.hoisted(() => ({
  liveState: vi.fn(),
  logMonitor: vi.fn(),
  customArtifacts: vi.fn(),
  customArtifactDownloadUrl: vi.fn(),
  realtime: vi.fn(),
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    monitoring: {
      planRunLiveState: (...args: unknown[]) => mocks.liveState(...args),
      planRunLogMonitor: (...args: unknown[]) => mocks.logMonitor(...args),
      planRunCustomArtifacts: (...args: unknown[]) => mocks.customArtifacts(...args),
      planRunCustomArtifactDownloadUrl: (...args: unknown[]) =>
        mocks.customArtifactDownloadUrl(...args),
    },
  },
}));

vi.mock('@/hooks/useRealtimeV2', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useRealtimeV2')>();
  return {
    ...actual,
    isV2WsEnabled: () => true,
    useRealtimeV2: (room: string, options?: { enabled?: boolean }) => {
      mocks.realtime(room, options);
      return {
        isConnected: true,
        connectionStatus: 'connected' as const,
        lastMessage: null,
        sendFrame: () => true,
        reconnectAttempt: 0,
        connect: () => undefined,
        disconnect: () => undefined,
      };
    },
  };
});

import { V2RunMonitoringPanel } from './V2RunMonitoringPanel';

function liveStateFixture(overrides: Partial<V2PlanRunLiveStateOut> = {}): V2PlanRunLiveStateOut {
  return {
    plan_run_id: 42,
    v2_enabled: true,
    kv_available: true,
    execution_engine: 'v2',
    status: 'RUNNING',
    generated_at: '2026-12-22T01:00:00Z',
    blind_job_count: 1,
    collector_health_blind: true,
    launch_receipt_count: 1,
    effective_timing_start: '2026-12-22T01:02:03Z',
    stages: {
      FLASH: 'SUCCEEDED',
      PRE_TEST: 'SUCCEEDED',
      TEST_LAUNCH: 'RUNNING',
      LOOP: 'PENDING',
      POST_TEST: 'PENDING',
      FINALIZATION: 'PENDING',
    },
    jobs: [
      {
        job_id: 11,
        host_id: 'host-1',
        device_serial: 'SN-A',
        status: 'RUNNING',
        execution_epoch: 1,
        lease_fencing_token: 7,
        launch_receipt: {
          present: true,
          verified: true,
          specialty_key: 'aging_ddr',
          active_pid: 4321,
          launched_at: '2026-12-22T01:02:03Z',
        },
        collector_health: {
          status: 'ERROR',
          alert_active: true,
          blind: true,
          detail: 'probe failed',
        },
      },
      {
        job_id: 12,
        host_id: 'host-2',
        device_serial: 'SN-B',
        status: 'PENDING',
        execution_epoch: 1,
        lease_fencing_token: 8,
        launch_receipt: { present: false, verified: false },
      },
    ],
    ...overrides,
  };
}

function logMonitorFixture(
  overrides: Partial<V2PlanRunLogMonitorOut> = {},
): V2PlanRunLogMonitorOut {
  return {
    plan_run_id: 42,
    v2_enabled: true,
    execution_engine: 'v2',
    generated_at: '2026-12-22T01:00:00Z',
    blind_host_count: 1,
    occurrence_count: 12,
    device_count: 3,
    host_alerts: [
      {
        host_id: 'host-1',
        state: 'BLIND',
        blind: true,
        alert_active: true,
        collector_health_status: 'ERROR',
        collector_health_detail: 'probe failed',
        job_ids: [11],
        jobs_total: 1,
        jobs_with_state: 1,
        reasons: ['collector_alert_active'],
      },
      {
        host_id: 'host-2',
        state: 'HEALTHY',
        blind: false,
        alert_active: false,
        collector_health_status: 'OK',
        job_ids: [12],
        jobs_total: 1,
        jobs_with_state: 1,
        reasons: [],
      },
    ],
    streams: [
      {
        job_id: 11,
        host_id: 'host-1',
        device_serial: 'SN-A',
        collector_health_status: 'ERROR',
        alert_active: true,
        blind: true,
        max_received_seq: 5,
        received_occurrence_count: 12,
        log_stream_complete: false,
      },
    ],
    issue_groups: [
      {
        platform: 'mtk',
        build_version: 'V1.2.3',
        build_version_missing: false,
        issue_signature_id: 7,
        issue_signature: 'ANR in com.example',
        event_subtype: 'ANR',
        process_name: 'com.example',
        risk_level: 'S',
        count: 12,
        device_count: 3,
        device_ids: ['SN-A'],
        host_ids: ['host-1'],
        representative: {
          upload_state: 'VERIFIED',
          zstd_verified: true,
          is_representative: true,
        },
      },
    ],
    risk_counts: { S: 12, A: 2, B: 1, UNKNOWN: 0 },
    representative_upload_counts: { VERIFIED: 1, GRANTED: 0, FAILED: 0, NONE: 0 },
    ...overrides,
  };
}

function renderPanel(runId = 42) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <V2RunMonitoringPanel runId={runId} />
    </QueryClientProvider>,
  );
}

describe('V2RunMonitoringPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.liveState.mockReset();
    mocks.logMonitor.mockReset();
    mocks.customArtifacts.mockReset();
    mocks.customArtifactDownloadUrl.mockReset();
    mocks.realtime.mockReset();
    mocks.customArtifacts.mockResolvedValue({
      v2_enabled: true,
      plan_run_id: 42,
      items: [],
      truncated: false,
      next_cursor: null,
      degraded: false,
      degraded_code: null,
    });
  });

  it('renders six-stage progress, launch receipts, effective timing, blind banner and dedup summary', async () => {
    mocks.liveState.mockResolvedValue(liveStateFixture());
    mocks.logMonitor.mockResolvedValue(logMonitorFixture());

    renderPanel();

    const panel = await screen.findByTestId('v2-run-monitoring-panel');
    expect(panel).toBeInTheDocument();

    expect(screen.getByTestId('v2-stage-FLASH')).toHaveTextContent('已完成');
    expect(screen.getByTestId('v2-stage-TEST_LAUNCH')).toHaveTextContent('进行中');
    expect(screen.getByTestId('v2-stage-FINALIZATION')).toHaveTextContent('待开始');

    expect(screen.getByTestId('v2-launch-receipt-count')).toHaveTextContent('1/2 作业已记录');
    expect(screen.getByTestId('v2-effective-timing-start')).not.toHaveTextContent('尚未确定');
    expect(screen.getByTestId('v2-launch-receipt-11')).toBeInTheDocument();
    expect(screen.getByTestId('v2-launch-pid-11')).toHaveTextContent('4321');

    const banner = screen.getByTestId('v2-collector-blind-banner');
    expect(banner).toHaveTextContent('1 台主机采集器健康异常');
    expect(screen.getByTestId('v2-blind-host-host-1')).toHaveTextContent('host-1');
    expect(screen.getByTestId('v2-blind-host-host-1')).toHaveTextContent('采集异常');
    expect(screen.getByTestId('v2-blind-host-host-1')).toHaveTextContent('采集器告警活跃');

    expect(await screen.findByTestId('v2-log-occurrence-count')).toHaveTextContent('发生次数 12');
    expect(screen.getByTestId('v2-log-device-count')).toHaveTextContent('涉及设备 3');
    expect(screen.getByTestId('v2-risk-count-S')).toHaveTextContent('S 级 12');
    expect(screen.getByTestId('v2-risk-count-A')).toHaveTextContent('A 级 2');
    expect(screen.getByTestId('v2-risk-count-B')).toHaveTextContent('B 级 1');
    expect(screen.getByTestId('v2-representative-upload-counts')).toHaveTextContent('已验证 1');
    const row = screen.getByTestId('v2-issue-group-7');
    expect(row).toHaveTextContent('mtk');
    expect(row).toHaveTextContent('ANR');
    expect(row).toHaveTextContent('S 级');
    expect(row).toHaveTextContent('12');
    expect(row).toHaveTextContent('3');
    expect(screen.getByTestId('v2-issue-representative-7')).toHaveTextContent(
      '已验证 · zstd 校验',
    );
    expect(screen.queryByTestId('v2-kv-unavailable-note')).not.toBeInTheDocument();

    await waitFor(() =>
      expect(mocks.realtime).toHaveBeenLastCalledWith('plan_run:42', { enabled: true }),
    );
  });

  it('keeps the independent plan_run subscription active for a terminal run before logs converge', async () => {
    mocks.liveState.mockResolvedValue(
      liveStateFixture({
        status: 'SUCCESS',
        blind_job_count: 0,
        collector_health_blind: false,
        stages: {
          FLASH: 'SUCCEEDED',
          PRE_TEST: 'SUCCEEDED',
          TEST_LAUNCH: 'SUCCEEDED',
          LOOP: 'SUCCEEDED',
          POST_TEST: 'SUCCEEDED',
          FINALIZATION: 'SUCCEEDED',
        },
      }),
    );
    mocks.logMonitor.mockResolvedValue(
      logMonitorFixture({
        blind_host_count: 0,
        host_alerts: [],
        streams: [
          {
            job_id: 11,
            host_id: 'host-1',
            device_serial: 'SN-A',
            collector_health_status: 'OK',
            alert_active: false,
            blind: false,
            max_received_seq: 5,
            received_occurrence_count: 12,
            log_stream_complete: false,
          },
        ],
      }),
    );

    renderPanel();

    await screen.findByTestId('v2-run-monitoring-panel');
    await waitFor(() =>
      expect(mocks.realtime).toHaveBeenLastCalledWith('plan_run:42', { enabled: true }),
    );
    expect(screen.queryByTestId('v2-collector-blind-banner')).not.toBeInTheDocument();
  });

  it('renders nothing when backend reports v2_enabled=false and never enables realtime', async () => {
    mocks.liveState.mockResolvedValue({
      plan_run_id: 42,
      v2_enabled: false,
      kv_available: false,
      execution_engine: 'v1',
      blind_job_count: 0,
      collector_health_blind: false,
      launch_receipt_count: 0,
    });
    mocks.logMonitor.mockResolvedValue({
      plan_run_id: 42,
      v2_enabled: false,
      execution_engine: 'v1',
      blind_host_count: 0,
      occurrence_count: 0,
      device_count: 0,
    });

    const { container } = renderPanel();

    await waitFor(() => expect(mocks.liveState).toHaveBeenCalledWith(42));
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(screen.queryByTestId('v2-run-monitoring-panel')).not.toBeInTheDocument();
    expect(mocks.customArtifacts).not.toHaveBeenCalled();
    expect(
      mocks.realtime.mock.calls.every(([, options]) => (options as { enabled?: boolean })?.enabled !== true),
    ).toBe(true);
  });

  it('shows a neutral KV-unavailable note without a red error box', async () => {
    mocks.liveState.mockResolvedValue(
      liveStateFixture({
        kv_available: false,
        blind_job_count: 0,
        collector_health_blind: false,
        stages: {
          FLASH: 'PENDING',
          PRE_TEST: 'PENDING',
          TEST_LAUNCH: 'PENDING',
          LOOP: 'PENDING',
          POST_TEST: 'PENDING',
          FINALIZATION: 'PENDING',
        },
      }),
    );
    mocks.logMonitor.mockResolvedValue(
      logMonitorFixture({
        blind_host_count: 0,
        host_alerts: [],
        occurrence_count: 0,
        device_count: 0,
        issue_groups: [],
        streams: [],
      }),
    );

    renderPanel();

    await screen.findByTestId('v2-run-monitoring-panel');
    expect(screen.getByTestId('v2-kv-unavailable-note')).toHaveTextContent('KV 实时进度不可用');
    expect(screen.queryByTestId('v2-collector-blind-banner')).not.toBeInTheDocument();
    expect(await screen.findByText('暂无去重问题')).toBeInTheDocument();
  });

  it('shows an inline error for failed log monitor instead of fabricating zero counts', async () => {
    mocks.liveState.mockResolvedValue(liveStateFixture());
    mocks.logMonitor.mockRejectedValue(new Error('monitor down'));

    renderPanel();

    await screen.findByTestId('v2-run-monitoring-panel');
    expect(await screen.findByText('V2 实时日志监控加载失败')).toBeInTheDocument();
    expect(screen.queryByTestId('v2-log-occurrence-count')).not.toBeInTheDocument();
  });

  it('shows an inline error when live-state fails', async () => {
    mocks.liveState.mockRejectedValue(new Error('live state down'));
    mocks.logMonitor.mockResolvedValue(logMonitorFixture());

    renderPanel();

    expect(await screen.findByText('V2 实时监控加载失败')).toBeInTheDocument();
  });

  it('mounts V2Custom4CPanel at the bottom of the monitoring panel without refetching live-state', async () => {
    mocks.liveState.mockResolvedValue(liveStateFixture({ execution_engine: 'v2' }));
    mocks.logMonitor.mockResolvedValue(logMonitorFixture());

    renderPanel();

    const root = await screen.findByTestId('v2-run-monitoring-panel');
    const custom4c = await screen.findByTestId('v2-custom-4c-panel');
    expect(root.contains(custom4c)).toBe(true);
    const logSection = screen.getByTestId('v2-log-monitor-section');
    expect(
      logSection.compareDocumentPosition(custom4c) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    await waitFor(() => expect(mocks.customArtifacts).toHaveBeenCalledTimes(1));
    expect(mocks.customArtifacts).toHaveBeenCalledWith(
      42,
      expect.objectContaining({ limit: expect.any(Number) }),
    );
    expect(mocks.liveState).toHaveBeenCalledTimes(1);
  });

  it('enables V2Custom4CPanel query for mixed execution engine', async () => {
    mocks.liveState.mockResolvedValue(liveStateFixture({ execution_engine: 'mixed' }));
    mocks.logMonitor.mockResolvedValue(
      logMonitorFixture({ execution_engine: 'mixed', blind_host_count: 0, host_alerts: [] }),
    );

    renderPanel();

    expect(await screen.findByTestId('v2-custom-4c-panel')).toBeInTheDocument();
    await waitFor(() => expect(mocks.customArtifacts).toHaveBeenCalled());
  });

  it('mounts nothing for 4C and sends zero custom-artifacts requests when execution_engine is v1', async () => {
    mocks.liveState.mockResolvedValue(
      liveStateFixture({
        execution_engine: 'v1',
        v2_enabled: true,
        blind_job_count: 0,
        collector_health_blind: false,
      }),
    );
    mocks.logMonitor.mockResolvedValue(
      logMonitorFixture({ execution_engine: 'v1', blind_host_count: 0, host_alerts: [] }),
    );

    renderPanel();

    await screen.findByTestId('v2-run-monitoring-panel');
    await waitFor(() => expect(mocks.logMonitor).toHaveBeenCalled());
    expect(screen.queryByTestId('v2-custom-4c-panel')).not.toBeInTheDocument();
    expect(mocks.customArtifacts).not.toHaveBeenCalled();
    expect(mocks.customArtifactDownloadUrl).not.toHaveBeenCalled();
  });
});
