import { render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ComponentProps } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  fleetLiveTelemetry: vi.fn(),
  realtime: vi.fn(),
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    monitoring: {
      fleetLiveTelemetry: (...args: unknown[]) => mocks.fleetLiveTelemetry(...args),
    },
  },
}));

vi.mock('@/hooks/useRealtimeV2', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useRealtimeV2')>();
  return {
    ...actual,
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

import { V2FleetTelemetryOverlay } from './V2FleetTelemetryOverlay';
import apiClient from '@/utils/api/client';

function hostPresence(overrides: Record<string, unknown> = {}) {
  return {
    host_id: 'h1',
    present: true,
    agent_instance_id: 'inst-1',
    cpu_percent: 12.34,
    memory_percent: 45.67,
    hdd_free_gb: 120,
    active_jobs: 1,
    observed_at_unix_ms: 1_700_000_000_000,
    devices: [],
    capabilities: {
      host_id: 'h1',
      agent_version: '2.0.0',
      capabilities: ['flash', 'vbus', 'telemetry', 'log_funnel', 'extra'],
      installed_packages: [],
      flash_k_lane_limit: 2,
      priv_version: '1.0.0',
      reported_at_unix_ms: 1_700_000_000_000,
      age_seconds: 10,
      stale: false,
      vbus_slot_count: 4,
    },
    ...overrides,
  };
}

function devicePresence(overrides: Record<string, unknown> = {}) {
  return {
    serial: 'SN-A',
    host_id: 'h1',
    adb_state: 'device',
    boot_completed: true,
    product: 'P535',
    model: 'ZTE_P535',
    build_version: 'V1.2.3',
    platform: 'MTK',
    battery_level: 87,
    temperature_c: 31.5,
    data_free_mb: 2048,
    usb_path: '1-1.2',
    observed_at_unix_ms: 1_700_000_000_000,
    ...overrides,
  };
}

function fleetPayload(overrides: Record<string, unknown> = {}) {
  return {
    v2_enabled: true,
    kv_available: true,
    degraded: false,
    degraded_code: null,
    generated_at: '2026-12-22T01:00:00Z',
    hosts: [],
    devices: [],
    missing_host_ids: [],
    missing_serials: [],
    ...overrides,
  };
}

function renderOverlay(props: ComponentProps<typeof V2FleetTelemetryOverlay>) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <V2FleetTelemetryOverlay {...props} />
    </QueryClientProvider>,
  );
}

describe('V2FleetTelemetryOverlay', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.fleetLiveTelemetry.mockReset();
    mocks.realtime.mockReset();
    vi.stubEnv('VITE_V2_WS_ENABLED', '1');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('stays inactive when VITE_V2_WS_ENABLED is off (no query, no subscription)', () => {
    vi.stubEnv('VITE_V2_WS_ENABLED', '');

    const { container } = renderOverlay({ variant: 'hosts', hostIds: ['h1'] });

    expect(container).toBeEmptyDOMElement();
    expect(mocks.fleetLiveTelemetry).not.toHaveBeenCalled();
    expect(
      mocks.realtime.mock.calls.every(
        ([, options]) => (options as { enabled?: boolean })?.enabled !== true,
      ),
    ).toBe(true);
  });

  it('never issues an empty-filter request when the visible page has no identifiers', () => {
    const { container } = renderOverlay({ variant: 'devices', serials: [] });

    expect(container).toBeEmptyDOMElement();
    expect(mocks.fleetLiveTelemetry).not.toHaveBeenCalled();
    expect(
      mocks.realtime.mock.calls.every(
        ([, options]) => (options as { enabled?: boolean })?.enabled !== true,
      ),
    ).toBe(true);
  });

  it('sends only deduped visible host_ids and renders CPU/memory/HDD/capabilities', async () => {
    mocks.fleetLiveTelemetry.mockResolvedValue(
      fleetPayload({
        hosts: [
          hostPresence(),
          hostPresence({ host_id: 'h2', present: false, capabilities: null }),
        ],
      }),
    );

    renderOverlay({ variant: 'hosts', hostIds: ['h1', 'h2', 'h1', '  '] });

    const overlay = await screen.findByTestId('v2-fleet-telemetry-overlay-hosts');
    expect(mocks.fleetLiveTelemetry).toHaveBeenCalledTimes(1);
    expect(mocks.fleetLiveTelemetry.mock.calls[0][0]).toEqual({ host_ids: ['h1,h2'] });
    expect(mocks.fleetLiveTelemetry.mock.calls[0][1]).toEqual({
      paramsSerializer: { indexes: null },
    });
    expect(overlay).toHaveTextContent('本页命中 2/2');
    const hostRow = screen.getByTestId('v2-fleet-host-h1');
    expect(hostRow).toHaveTextContent('CPU 12.3%');
    expect(hostRow).toHaveTextContent('内存 45.7%');
    expect(hostRow).toHaveTextContent('HDD 余 120 GB');
    expect(hostRow).toHaveTextContent('能力 flash/vbus/telemetry/log_funnel+1');
    expect(screen.getByTestId('v2-fleet-host-h2')).toHaveTextContent('无实时快照');
    await waitFor(() =>
      expect(mocks.realtime).toHaveBeenLastCalledWith('fleet:devices', { enabled: true }),
    );
  });

  it('sends only deduped visible serials and renders device battery/temperature/data/boot', async () => {
    mocks.fleetLiveTelemetry.mockResolvedValue(
      fleetPayload({ devices: [devicePresence()] }),
    );

    renderOverlay({ variant: 'devices', serials: ['SN-A', 'SN-A', ''] });

    const overlay = await screen.findByTestId('v2-fleet-telemetry-overlay-devices');
    expect(mocks.fleetLiveTelemetry.mock.calls[0][0]).toEqual({ serials: ['SN-A'] });
    expect(mocks.fleetLiveTelemetry.mock.calls[0][1]).toEqual({
      paramsSerializer: { indexes: null },
    });
    expect(overlay).toHaveTextContent('本页命中 1/1');
    const deviceRow = screen.getByTestId('v2-fleet-device-SN-A');
    expect(deviceRow).toHaveTextContent('电量 87%');
    expect(deviceRow).toHaveTextContent('温度 31.5°C');
    expect(deviceRow).toHaveTextContent('/data 剩余 2048 MB');
    expect(deviceRow).toHaveTextContent('已启动完成');
    await waitFor(() =>
      expect(mocks.realtime).toHaveBeenLastCalledWith('fleet:devices', { enabled: true }),
    );
  });

  it('caps selectors at the backend hard limit of 200', async () => {
    mocks.fleetLiveTelemetry.mockResolvedValue(fleetPayload({ hosts: [] }));
    const hostIds = Array.from({ length: 250 }, (_, index) => `host-${index + 1}`);

    renderOverlay({ variant: 'hosts', hostIds });

    await waitFor(() => expect(mocks.fleetLiveTelemetry).toHaveBeenCalledTimes(1));
    const params = mocks.fleetLiveTelemetry.mock.calls[0][0] as { host_ids: string[] };
    const selectors = params.host_ids[0].split(',');
    expect(selectors).toHaveLength(200);
    expect(selectors[0]).toBe('host-1');
    expect(selectors[199]).toBe('host-200');
    expect(selectors).not.toContain('host-201');
  });

  it('serializes array query params as comma-separated keys without brackets via real apiClient.getUri', () => {
    const hostUri = apiClient.getUri({
      method: 'GET',
      url: '/api/v2/fleet/live-telemetry',
      params: { host_ids: ['h1,h2'] },
      paramsSerializer: { indexes: null },
    });
    expect(hostUri).toContain('/api/v2/fleet/live-telemetry?host_ids=h1,h2');
    expect(hostUri).not.toContain('[]');
    expect(hostUri).not.toContain('%5B%5D');

    const serialUri = apiClient.getUri({
      method: 'GET',
      url: '/api/v2/fleet/live-telemetry',
      params: { serials: ['SN-A,SN-B'] },
      paramsSerializer: { indexes: null },
    });
    expect(serialUri).toContain('/api/v2/fleet/live-telemetry?serials=SN-A,SN-B');
    expect(serialUri).not.toContain('[]');
    expect(serialUri).not.toContain('%5B%5D');
  });

  it('degrades quietly without red errors when kv_available=false', async () => {
    mocks.fleetLiveTelemetry.mockResolvedValue(
      fleetPayload({
        kv_available: false,
        degraded: true,
        degraded_code: 'V2_KV_UNAVAILABLE',
      }),
    );

    renderOverlay({ variant: 'devices', serials: ['SN-A'] });

    const degraded = await screen.findByTestId('v2-fleet-telemetry-degraded');
    expect(degraded).toHaveTextContent('V2 实时遥测暂不可用');
    expect(degraded).toHaveTextContent('KV 暂不可用');
    expect(screen.queryByTestId('v2-fleet-telemetry-overlay-devices')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('renders nothing and disables subscription when backend returns v2_enabled=false', async () => {
    mocks.fleetLiveTelemetry.mockResolvedValue(
      fleetPayload({
        v2_enabled: false,
        kv_available: false,
        degraded: true,
        degraded_code: 'V2_DISABLED',
      }),
    );

    const { container } = renderOverlay({ variant: 'hosts', hostIds: ['h1'] });

    await waitFor(() => expect(mocks.fleetLiveTelemetry).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(
      mocks.realtime.mock.calls.every(
        ([, options]) => (options as { enabled?: boolean })?.enabled !== true,
      ),
    ).toBe(true);
  });

  it('renders nothing on query failure', async () => {
    mocks.fleetLiveTelemetry.mockRejectedValue(new Error('network down'));

    const { container } = renderOverlay({ variant: 'devices', serials: ['SN-A'] });

    await waitFor(() => expect(mocks.fleetLiveTelemetry).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
