import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  applyRealtimeDeltaPatch,
  disconnectRealtimeV2,
  isV2WsEnabled,
  parseV2Subscription,
  resetRealtimeV2ForTests,
  useRealtimeV2,
  v2DashboardWsUrl,
  v2EventsStreamUrl,
} from './useRealtimeV2';
import { deviceKeys, planRunKeys, v2Keys } from '@/utils/api/queryKeys';
import { SOCKET_MESSAGE_TYPES } from '@/utils/socketEvents';

const mockRefreshAccessToken = vi.fn();

vi.mock('@/utils/auth', () => ({
  refreshAccessToken: () => mockRefreshAccessToken(),
}));

class FakeWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  url: string;
  readyState = FakeWebSocket.CONNECTING;
  sent: string[] = [];
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(data);
  }

  close(code = 1000, reason = '') {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason } as CloseEvent);
  }

  simulateOpen() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.(new Event('open'));
  }

  simulateMessage(payload: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }

  simulateClose(code: number, reason = '') {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason } as CloseEvent);
  }
}

function createWrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        {children}
      </QueryClientProvider>
    );
  };
}

describe('useRealtimeV2 (ADR-0078 D2)', () => {
  const OriginalWebSocket = globalThis.WebSocket;

  beforeEach(() => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    mockRefreshAccessToken.mockReset();
    vi.stubGlobal('WebSocket', FakeWebSocket as unknown as typeof WebSocket);
    resetRealtimeV2ForTests();
  });

  afterEach(() => {
    act(() => {
      resetRealtimeV2ForTests();
    });
    vi.stubGlobal('WebSocket', OriginalWebSocket);
    vi.unstubAllEnvs();
    vi.useRealTimers();
  });

  it('defaults VITE_V2_WS_ENABLED to false and parses V1/V2 room descriptors', () => {
    expect(isV2WsEnabled()).toBe(false);
    vi.stubEnv('VITE_V2_WS_ENABLED', '1');
    expect(isV2WsEnabled()).toBe(true);

    expect(parseV2Subscription('dashboard')).toBe('global');
    expect(parseV2Subscription('fleet:devices')).toBe('fleet:devices');
    expect(parseV2Subscription('plan_run:42')).toBe('plan_run:42');
    expect(parseV2Subscription('device:198.51.100.10:5555')).toBe('device:198.51.100.10:5555');
    expect(parseV2Subscription('host:lab-01')).toBe('host:lab-01');
    expect(parseV2Subscription('job:99')).toBe('job:99');
    expect(parseV2Subscription('plan_run:0')).toBeNull();
    expect(parseV2Subscription('invalid:foo')).toBeNull();

    expect(v2DashboardWsUrl(['global', 'plan_run:42'])).toContain('/ws/v2/dashboard?rooms=global%2Cplan_run%3A42');
    expect(v2EventsStreamUrl(['global'])).toContain('/api/v2/events/stream?rooms=global');
  });

  it('connects once, subscribes rooms, replies to PING, and delta-patches TanStack Query cache', () => {
    const qc = new QueryClient();
    qc.setQueryData(deviceKeys.all(), [
      { id: 10, serial: 'SN-A', status: 'ONLINE', battery_level: 50, temperature: 30 },
      { id: 11, serial: 'SN-B', status: 'ONLINE', battery_level: 80, temperature: 29 },
    ]);
    qc.setQueryData(planRunKeys.detail(42), { id: 42, status: 'PENDING', progress: 0 });
    qc.setQueryData(planRunKeys.list(), {
      items: [{ id: 42, status: 'PENDING' }],
      total: 1,
    });

    const onMessage = vi.fn();
    const wrapper = createWrapper(qc);
    const { result } = renderHook(
      () => useRealtimeV2('fleet:devices', { onMessage }),
      { wrapper },
    );

    expect(FakeWebSocket.instances).toHaveLength(1);
    const ws = FakeWebSocket.instances[0];
    // R3：首连 URL 必须显式携带目标房间，避免服务端隐式订阅 global 破坏房间隔离
    expect(ws.url).toContain('/ws/v2/dashboard?rooms=fleet%3Adevices');

    act(() => {
      ws.simulateOpen();
    });
    expect(result.current.isConnected).toBe(true);
    expect(ws.sent.map((s) => JSON.parse(s))).toContainEqual({
      action: 'subscribe',
      room: 'fleet:devices',
    });

    // Server PING triggers client ping reply
    act(() => {
      ws.simulateMessage({ type: 'PING', timestamp: '2026-12-11T10:00:00Z' });
    });
    expect(ws.sent.some((s) => JSON.parse(s).action === 'ping')).toBe(true);

    // DEVICE_UPDATE patches only SN-A in place without refetch
    act(() => {
      ws.simulateMessage({
        type: SOCKET_MESSAGE_TYPES.DEVICE_UPDATE,
        room: 'fleet:devices',
        payload: { serial: 'SN-A', battery_level: 77, temperature: 34 },
        timestamp: '2026-12-11T10:00:01Z',
        seq: 5,
      });
    });

    const devices = qc.getQueryData<Array<Record<string, unknown>>>(deviceKeys.all());
    expect(devices?.[0]).toMatchObject({ serial: 'SN-A', battery_level: 77, temperature: 34 });
    expect(devices?.[1]).toMatchObject({ serial: 'SN-B', battery_level: 80, temperature: 29 });
    expect(onMessage).toHaveBeenCalledTimes(1);

    // Direct delta patch helper updates PlanRun detail + list items
    expect(
      applyRealtimeDeltaPatch(qc, {
        type: SOCKET_MESSAGE_TYPES.PLAN_RUN_STATUS,
        room: 'plan_run:42',
        payload: { run_id: 42, status: 'RUNNING', progress: 35 },
        timestamp: '2026-12-11T10:00:02Z',
      }),
    ).toBe(true);
    expect(qc.getQueryData(planRunKeys.detail(42))).toMatchObject({
      id: 42,
      status: 'RUNNING',
      progress: 35,
    });
    expect(qc.getQueryData(planRunKeys.list())).toMatchObject({
      items: [{ id: 42, status: 'RUNNING', progress: 35 }],
    });

    // R2：JOB_STATUS 必须命中真实 PlanRunDevicesPayload 与 PlanRunDevicesMinimapPayload 的 .devices 结构
    qc.setQueryData(planRunKeys.devicesPage(42, { page: 1 }), {
      devices: [
        { job_id: 101, serial: 'SN-A', status: 'RUNNING' },
        { job_id: 102, serial: 'SN-B', status: 'RUNNING' },
      ],
      total: 2,
    });
    qc.setQueryData(planRunKeys.devicesMinimap(42), {
      devices: [
        { job_id: 101, status: 'RUNNING' },
        { job_id: 102, status: 'RUNNING' },
      ],
    });
    expect(
      applyRealtimeDeltaPatch(qc, {
        type: SOCKET_MESSAGE_TYPES.JOB_STATUS,
        room: 'plan_run:42',
        payload: { job_id: 101, status: 'COMPLETED' },
        timestamp: '2026-12-11T10:00:03Z',
      }),
    ).toBe(true);
    expect(qc.getQueryData(planRunKeys.devicesPage(42, { page: 1 }))).toMatchObject({
      devices: [
        { job_id: 101, serial: 'SN-A', status: 'COMPLETED' },
        { job_id: 102, serial: 'SN-B', status: 'RUNNING' },
      ],
    });
    expect(qc.getQueryData(planRunKeys.devicesMinimap(42))).toMatchObject({
      devices: [
        { job_id: 101, status: 'COMPLETED' },
        { job_id: 102, status: 'RUNNING' },
      ],
    });
  });

  it('recovers handshake 401 via refreshAccessToken once and bounds retries when server keeps rejecting', async () => {
    const qc = new QueryClient();
    const wrapper = createWrapper(qc);
    mockRefreshAccessToken.mockResolvedValue('recovered');

    const { result } = renderHook(() => useRealtimeV2('dashboard'), { wrapper });
    expect(FakeWebSocket.instances).toHaveLength(1);

    // 1st handshake rejected before open → triggers refreshAccessToken
    await act(async () => {
      FakeWebSocket.instances[0].simulateClose(1006);
      await Promise.resolve();
    });
    expect(mockRefreshAccessToken).toHaveBeenCalledTimes(1);
    expect(FakeWebSocket.instances).toHaveLength(2);

    // 2nd handshake also rejected → triggers 2nd bounded refresh
    await act(async () => {
      FakeWebSocket.instances[1].simulateClose(1006);
      await Promise.resolve();
    });
    expect(mockRefreshAccessToken).toHaveBeenCalledTimes(2);
    expect(FakeWebSocket.instances).toHaveLength(3);

    // 3rd handshake still rejected → stops immediate refresh loop, moves to error + bounded 3s retry
    await act(async () => {
      FakeWebSocket.instances[2].simulateClose(1006);
      await Promise.resolve();
    });
    expect(mockRefreshAccessToken).toHaveBeenCalledTimes(2);
    expect(result.current.connectionStatus).toBe('error');

    // After 3s auth retry delay, attempts reconnect cleanly
    act(() => {
      vi.advanceTimersByTime(3_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(4);
    act(() => {
      FakeWebSocket.instances[3].simulateOpen();
    });
    expect(result.current.isConnected).toBe(true);
  });

  it('reconnects after mid-session drop, re-subscribes active rooms, supports idle & logout cleanup', () => {
    const qc = new QueryClient();
    const wrapper = createWrapper(qc);

    const { unmount } = renderHook(() => useRealtimeV2('plan_run:99'), { wrapper });
    const ws1 = FakeWebSocket.instances[0];
    act(() => {
      ws1.simulateOpen();
    });

    // Drop after open → schedules 1s exponential backoff reconnect
    act(() => {
      ws1.simulateClose(1006);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);

    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
    const ws2 = FakeWebSocket.instances[1];
    act(() => {
      ws2.simulateOpen();
    });
    expect(ws2.sent.map((s) => JSON.parse(s))).toContainEqual({
      action: 'subscribe',
      room: 'plan_run:99',
    });

    // Unmount schedules 30s idle disconnect
    unmount();
    expect(ws2.readyState).toBe(FakeWebSocket.OPEN);
    act(() => {
      vi.advanceTimersByTime(30_000);
    });
    expect(ws2.readyState).toBe(FakeWebSocket.CLOSED);

    // Explicit logout cleanup closes immediately
    renderHook(() => useRealtimeV2('dashboard'), { wrapper });
    const ws3 = FakeWebSocket.instances[2];
    act(() => {
      ws3.simulateOpen();
      disconnectRealtimeV2();
    });
    expect(ws3.readyState).toBe(FakeWebSocket.CLOSED);
  });

  it('delivers arbitrary event types on SSE transport and closes EventSource on disconnectRealtimeV2 (R4)', () => {
    class FakeEventSource {
      static instances: FakeEventSource[] = [];
      url: string;
      withCredentials: boolean;
      closed = false;
      onopen: ((ev: Event) => void) | null = null;
      onmessage: ((ev: MessageEvent) => void) | null = null;
      onerror: ((ev: Event) => void) | null = null;

      constructor(url: string, init?: { withCredentials?: boolean }) {
        this.url = url;
        this.withCredentials = Boolean(init?.withCredentials);
        FakeEventSource.instances.push(this);
      }

      close() {
        this.closed = true;
      }

      simulateOpen() {
        this.onopen?.(new Event('open'));
      }

      simulateMessage(payload: Record<string, unknown>) {
        this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
      }
    }

    const OriginalES = globalThis.EventSource;
    vi.stubGlobal('EventSource', FakeEventSource as unknown as typeof EventSource);
    try {
      const qc = new QueryClient();
      const wrapper = createWrapper(qc);
      const onMessage = vi.fn();

      const { result } = renderHook(
        () => useRealtimeV2('console:run-abc', { transport: 'sse', onMessage }),
        { wrapper },
      );

      expect(FakeEventSource.instances).toHaveLength(1);
      const es = FakeEventSource.instances[0];
      expect(es.url).toContain('/api/v2/events/stream?rooms=console%3Arun-abc');
      expect(es.withCredentials).toBe(true);

      act(() => {
        es.simulateOpen();
      });
      expect(result.current.isConnected).toBe(true);

      // R4a：非 SOCKET_MESSAGE_TYPES 的任意业务事件（console_log / STAGE_PROGRESS）均不丢弃
      act(() => {
        es.simulateMessage({
          type: 'CONSOLE_LOG',
          room: 'console:run-abc',
          payload: { line: 'hello world' },
          timestamp: '2026-12-12T10:00:00Z',
          seq: 1,
        });
        es.simulateMessage({
          type: 'STAGE_PROGRESS',
          room: 'console:run-abc',
          payload: { stage: 'LOOP', percent: 50 },
          timestamp: '2026-12-12T10:00:01Z',
          seq: 2,
        });
      });
      expect(onMessage).toHaveBeenCalledTimes(2);
      expect(onMessage.mock.calls[0][0].type).toBe('CONSOLE_LOG');
      expect(onMessage.mock.calls[1][0].type).toBe('STAGE_PROGRESS');

      // R4b：登出/401 全局清理 disconnectRealtimeV2() 必须立即关闭活跃 SSE 流
      act(() => {
        disconnectRealtimeV2();
      });
      expect(es.closed).toBe(true);
      expect(result.current.connectionStatus).toBe('disconnected');
    } finally {
      vi.stubGlobal('EventSource', OriginalES);
    }
  });

  it('handles all 11 v2.* JSON events with precise invalidation / partial patch', () => {
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries');
    const patch = (type: string, room: string, payload: Record<string, unknown>) =>
      applyRealtimeDeltaPatch(qc, {
        type,
        room,
        payload,
        timestamp: '2026-12-21T10:00:00Z',
      });

    const initialSixStage = [
      'FLASH',
      'PRE_TEST',
      'TEST_LAUNCH',
      'LOOP',
      'POST_TEST',
      'FINALIZATION',
    ].map((stage) => ({
      stage,
      status: 'PENDING',
      proto_stage: '',
      track: '',
      step_id: '',
      outcome: '',
      message: '',
      emitted_at_unix_ms: 0,
      execution_epoch: 1,
      lease_fencing_token: 1,
      observed: false,
    }));
    qc.setQueryData(v2Keys.planRunLiveState(42), {
      plan_run_id: 42,
      execution_engine: 'v2',
      stages: {
        FLASH: 'PENDING',
        PRE_TEST: 'PENDING',
        TEST_LAUNCH: 'PENDING',
        LOOP: 'PENDING',
        POST_TEST: 'PENDING',
        FINALIZATION: 'PENDING',
      },
      jobs: [
        {
          job_id: 101,
          status: 'PENDING',
          execution_epoch: 1,
          lease_fencing_token: 1,
          launch_receipt: { present: false, verified: false },
          collector_health: { status: 'UNSPECIFIED', alert_active: false, blind: false },
          six_stage_progress: initialSixStage,
          stream_state: {},
        },
      ],
    });

    // 1) launch_receipt patches job status + receipt
    expect(
      patch('v2.job.launch_receipt', 'plan_run:42', {
        job_id: 101,
        plan_run_id: 42,
        device_serial: 'SN-1',
        specialty_key: 'stability',
        active_pid: 123,
        verified: true,
        execution_epoch: 1,
      }),
    ).toBe(true);
    let live = qc.getQueryData<Record<string, any>>(v2Keys.planRunLiveState(42));
    expect(live?.jobs[0].status).toBe('RUNNING');
    expect(live?.jobs[0].launch_receipt).toMatchObject({
      present: true,
      verified: true,
      active_pid: 123,
      specialty_key: 'stability',
    });

    // 2) stage_progress: real U1 JobProgressBridge payload (stage=WORKFLOW_STAGE_*,
    //    stage_key=FLASH, outcome UNSPECIFIED/SUCCEEDED) updates the fixed 6-slot cache in place.
    expect(
      patch('v2.job.stage_progress', 'plan_run:42', {
        job_id: 101,
        plan_run_id: 42,
        device_serial: 'SN-1',
        stage: 'WORKFLOW_STAGE_FLASH',
        stage_key: 'FLASH',
        track: '',
        step_id: 'flash_1',
        outcome: 'UNSPECIFIED',
        message: '',
        emitted_at_unix_ms: 1111,
        execution_epoch: 1,
        lease_fencing_token: 1,
      }),
    ).toBe(true);
    live = qc.getQueryData<Record<string, any>>(v2Keys.planRunLiveState(42));
    expect(live?.jobs[0].six_stage_progress).toHaveLength(6);
    expect(live?.jobs[0].six_stage_progress[0]).toMatchObject({
      stage: 'FLASH',
      status: 'RUNNING',
      proto_stage: 'WORKFLOW_STAGE_FLASH',
      step_id: 'flash_1',
      outcome: 'UNSPECIFIED',
      observed: true,
    });
    expect(
      live?.jobs[0].six_stage_progress.filter((row: any) => row.stage === 'FLASH'),
    ).toHaveLength(1);
    expect(live?.jobs[0].current_stage).toMatchObject({
      stage: 'FLASH',
      status: 'RUNNING',
      proto_stage: 'WORKFLOW_STAGE_FLASH',
      step_id: 'flash_1',
    });
    expect(live?.stages.FLASH).toBe('RUNNING');
    expect(live?.stages.WORKFLOW_STAGE_FLASH).toBeUndefined();

    expect(
      patch('v2.job.stage_progress', 'plan_run:42', {
        job_id: 101,
        plan_run_id: 42,
        device_serial: 'SN-1',
        stage: 'WORKFLOW_STAGE_FLASH',
        stage_key: 'FLASH',
        track: '',
        step_id: 'flash_2',
        outcome: 'SUCCEEDED',
        message: 'flash done',
        emitted_at_unix_ms: 2222,
        execution_epoch: 1,
        lease_fencing_token: 1,
      }),
    ).toBe(true);
    live = qc.getQueryData<Record<string, any>>(v2Keys.planRunLiveState(42));
    expect(live?.jobs[0].six_stage_progress).toHaveLength(6);
    expect(live?.jobs[0].six_stage_progress[0]).toMatchObject({
      stage: 'FLASH',
      status: 'SUCCEEDED',
      proto_stage: 'WORKFLOW_STAGE_FLASH',
      step_id: 'flash_2',
      outcome: 'SUCCEEDED',
      observed: true,
    });
    expect(live?.stages.FLASH).toBe('SUCCEEDED');
    expect(live?.stages.WORKFLOW_STAGE_FLASH).toBeUndefined();

    // fallback without stage_key strips WORKFLOW_STAGE_ prefix; empty outcome -> RUNNING
    expect(
      patch('v2.job.stage_progress', 'plan_run:42', {
        job_id: 101,
        plan_run_id: 42,
        device_serial: 'SN-1',
        stage: 'WORKFLOW_STAGE_PRE_TEST',
        track: '',
        step_id: 'pre_1',
        outcome: '',
        message: '',
        emitted_at_unix_ms: 3333,
        execution_epoch: 1,
        lease_fencing_token: 1,
      }),
    ).toBe(true);
    live = qc.getQueryData<Record<string, any>>(v2Keys.planRunLiveState(42));
    expect(live?.jobs[0].six_stage_progress).toHaveLength(6);
    expect(live?.jobs[0].six_stage_progress[1]).toMatchObject({
      stage: 'PRE_TEST',
      status: 'RUNNING',
      proto_stage: 'WORKFLOW_STAGE_PRE_TEST',
      step_id: 'pre_1',
    });
    expect(live?.stages.PRE_TEST).toBe('RUNNING');
    expect(live?.stages.WORKFLOW_STAGE_PRE_TEST).toBeUndefined();

    // 3) collector.health_alert patches health + invalidates log-monitor
    invalidateSpy.mockClear();
    expect(
      patch('v2.collector.health_alert', 'plan_run:42', {
        job_id: 101,
        plan_run_id: 42,
        host_id: 'host-1',
        device_serial: 'SN-1',
        status: 'ERROR',
        detail: 'adb denied',
        execution_epoch: 1,
      }),
    ).toBe(true);
    live = qc.getQueryData<Record<string, any>>(v2Keys.planRunLiveState(42));
    expect(live?.jobs[0].collector_health).toMatchObject({
      status: 'ERROR',
      alert_active: true,
      blind: true,
      detail: 'adb denied',
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.planRunLogMonitor(42),
    });

    // 4) log.occurrence invalidates log-monitor
    invalidateSpy.mockClear();
    expect(
      patch('v2.log.occurrence', 'plan_run:42', {
        plan_run_id: 42,
        job_id: 101,
        occurrence_key: 'occ-1',
        issue_signature: 'mtk|NE|x',
        risk_level: 'A',
      }),
    ).toBe(true);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.planRunLogMonitor(42),
    });

    // 5) log.representative_verified invalidates log-monitor
    invalidateSpy.mockClear();
    expect(
      patch('v2.log.representative_verified', 'plan_run:42', {
        plan_run_id: 42,
        grant_id: 'grant-1',
        object_key: 'runs/42/rep.gz',
        sha256: 'a'.repeat(64),
        size_bytes: 128,
      }),
    ).toBe(true);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.planRunLogMonitor(42),
    });

    // 6) job.completed patches terminal status/stream watermark + invalidates log-monitor
    invalidateSpy.mockClear();
    expect(
      patch('v2.job.completed', 'plan_run:42', {
        job_id: 101,
        plan_run_id: 42,
        terminal_status: 'COMPLETED',
        lease_disposition: 'released',
        log_stream_final_seq: 5,
        log_occurrence_count: 3,
        log_stream_complete: true,
      }),
    ).toBe(true);
    live = qc.getQueryData<Record<string, any>>(v2Keys.planRunLiveState(42));
    expect(live?.jobs[0].status).toBe('COMPLETED');
    expect(live?.jobs[0].stream_state).toMatchObject({
      terminal_status: 'COMPLETED',
      lease_disposition: 'released',
      log_stream_final_seq: 5,
      log_occurrence_count: 3,
      log_stream_complete: true,
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.planRunLogMonitor(42),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.planRunCustomArtifactsAll(42),
    });

    // 7) delivery.package_frozen invalidates projection / package / list keys
    invalidateSpy.mockClear();
    expect(
      patch('v2.delivery.package_frozen', 'plan_run:42', {
        package_id: 'pkg-1',
        root_plan_run_id: 42,
        plan_run_ids: [42, 43],
        status: 'PENDING_EXPORT',
      }),
    ).toBe(true);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryProjection(42),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryProjection(43),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.freezePackage('pkg-1'),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.freezePackagesAll(),
    });

    // 8) delivery.export_status patches cached export and invalidates all related keys
    qc.setQueryData(v2Keys.deliveryExport('exp-1'), {
      export_id: 'exp-1',
      package_id: 'pkg-1',
      status: 'PENDING',
    });
    invalidateSpy.mockClear();
    expect(
      patch('v2.delivery.export_status', 'plan_run:42', {
        export_id: 'exp-1',
        package_id: 'pkg-1',
        root_plan_run_id: 42,
        status: 'RUNNING',
        attempt: 1,
      }),
    ).toBe(true);
    expect(qc.getQueryData<Record<string, unknown>>(v2Keys.deliveryExport('exp-1'))).toMatchObject({
      status: 'RUNNING',
      attempt: 1,
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryExport('exp-1'),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryExports('pkg-1'),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.freezePackage('pkg-1'),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryProjection(42),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryProjectionAll(),
    });

    // 9/10) host.telemetry_edge & device.offline_edge patch fleet telemetry + invalidate fleet keys
    qc.setQueryData(v2Keys.fleetLiveTelemetry({ host_ids: ['host-1'] }), {
      v2_enabled: true,
      kv_available: true,
      hosts: [
        { host_id: 'host-1', present: false, agent_instance_id: 'inst-1', observed_at_unix_ms: 0 },
      ],
      devices: [{ serial: 'SN-1', host_id: 'host-1', adb_state: 'device' }],
    });
    invalidateSpy.mockClear();
    expect(
      patch('v2.host.telemetry_edge', 'fleet:devices', {
        host_id: 'host-1',
        status: 'ONLINE',
        agent_instance_id: 'inst-2',
        edges: ['online'],
        device_count: 1,
        online_device_count: 1,
        observed_at_unix_ms: 12345,
      }),
    ).toBe(true);
    const fleet = qc.getQueryData<Record<string, any>>(
      v2Keys.fleetLiveTelemetry({ host_ids: ['host-1'] }),
    );
    expect(fleet?.hosts[0]).toMatchObject({
      present: true,
      status: 'ONLINE',
      agent_instance_id: 'inst-2',
      observed_at_unix_ms: 12345,
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.fleetLiveTelemetryAll(),
    });

    // OFFLINE edge must not optimistically patch present: true
    expect(
      patch('v2.host.telemetry_edge', 'fleet:devices', {
        host_id: 'host-1',
        status: 'OFFLINE',
        agent_instance_id: 'inst-2',
        edges: ['offline'],
        device_count: 1,
        online_device_count: 0,
        observed_at_unix_ms: 12399,
      }),
    ).toBe(true);
    const fleetOffline = qc.getQueryData<Record<string, any>>(
      v2Keys.fleetLiveTelemetry({ host_ids: ['host-1'] }),
    );
    expect(fleetOffline?.hosts[0]).toMatchObject({
      present: false,
      status: 'OFFLINE',
      observed_at_unix_ms: 12399,
    });

    expect(
      patch('v2.device.offline_edge', 'fleet:devices', {
        serial: 'SN-1',
        host_id: 'host-1',
        reason: 'kv_ttl_expired',
        expired_revision: 9,
      }),
    ).toBe(true);
    const fleetAfter = qc.getQueryData<Record<string, any>>(
      v2Keys.fleetLiveTelemetry({ host_ids: ['host-1'] }),
    );
    expect(fleetAfter?.devices[0].adb_state).toBe('offline');
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.fleetLiveTelemetryAll(),
    });
  });

  it('v2.custom_artifact.uploaded 共享向量仅定向失效目标 run 的 4C 产物与 live-state（不误伤其他 run）', () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { staleTime: Infinity, retry: false } },
    });
    const k8Page = v2Keys.planRunCustomArtifacts(8, { limit: 200 });
    const k8Filtered = v2Keys.planRunCustomArtifacts(8, { limit: 200, job_id: 101 });
    const k8Live = v2Keys.planRunLiveState(8);
    const k9Page = v2Keys.planRunCustomArtifacts(9, { limit: 200 });
    const k9Live = v2Keys.planRunLiveState(9);
    for (const key of [k8Page, k8Filtered, k8Live, k9Page, k9Live]) {
      qc.setQueryData(key, { seeded: true });
    }

    const sharedVector = {
      plan_run_id: 8,
      job_id: 101,
      object_key: 'custom-artifacts/8/jobs/101/steps/s4c-freeze_4cc7f758/meminfo_heap.txt',
      size_bytes: 2048,
      uploaded_at_unix_ms: 1767225600000,
    };
    expect(Object.keys(sharedVector).sort()).toEqual([
      'job_id',
      'object_key',
      'plan_run_id',
      'size_bytes',
      'uploaded_at_unix_ms',
    ]);

    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries');
    expect(
      applyRealtimeDeltaPatch(qc, {
        type: 'v2.custom_artifact.uploaded',
        room: 'plan_run:8',
        payload: sharedVector,
        timestamp: '2027-01-01T00:00:00Z',
      }),
    ).toBe(true);

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.planRunCustomArtifactsAll(8),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.planRunLiveState(8),
    });
    expect(qc.getQueryState(k8Page)?.isInvalidated).toBe(true);
    expect(qc.getQueryState(k8Filtered)?.isInvalidated).toBe(true);
    expect(qc.getQueryState(k8Live)?.isInvalidated).toBe(true);
    expect(qc.getQueryState(k9Page)?.isInvalidated).toBe(false);
    expect(qc.getQueryState(k9Live)?.isInvalidated).toBe(false);

    // 回退房间名解析 plan_run_id（payload 无 plan_run_id 时按 room plan_run:9 定向失效）
    expect(
      applyRealtimeDeltaPatch(qc, {
        type: 'v2.custom_artifact.uploaded',
        room: 'plan_run:9',
        payload: {
          job_id: 102,
          object_key: 'custom-artifacts/9/jobs/102/steps/s4c-freeze_4cc7f758/dump.txt',
          size_bytes: 128,
          uploaded_at_unix_ms: 1767225601000,
        },
        timestamp: '2027-01-01T00:00:01Z',
      }),
    ).toBe(true);
    expect(qc.getQueryState(k9Page)?.isInvalidated).toBe(true);
    expect(qc.getQueryState(k9Live)?.isInvalidated).toBe(true);

    // v2.job.completed 同步失效 5B 排空产物列表
    qc.getQueryCache().find({ queryKey: k8Page })?.setState({ isInvalidated: false });
    expect(
      applyRealtimeDeltaPatch(qc, {
        type: 'v2.job.completed',
        room: 'plan_run:8',
        payload: { plan_run_id: 8, job_id: 101, terminal_status: 'COMPLETED' },
        timestamp: '2027-01-01T00:05:00Z',
      }),
    ).toBe(true);
    expect(qc.getQueryState(k8Page)?.isInvalidated).toBe(true);
  });
});
