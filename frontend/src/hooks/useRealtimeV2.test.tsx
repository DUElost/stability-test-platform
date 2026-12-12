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
import { deviceKeys, planRunKeys } from '@/utils/api/queryKeys';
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
});
