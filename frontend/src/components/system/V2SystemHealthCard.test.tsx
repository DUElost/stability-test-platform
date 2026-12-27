import { render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  systemHealth: vi.fn(),
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    monitoring: {
      systemHealth: (...args: unknown[]) => mocks.systemHealth(...args),
    },
  },
}));

import { V2SystemHealthCard } from './V2SystemHealthCard';

function healthyComponents() {
  return {
    nats: { enabled: true, running: true, detail: {} },
    object_store: { enabled: true, running: true, detail: {} },
    log_funnel_consumer: { enabled: true, running: true, detail: {} },
    device_presence_watcher: { enabled: true, running: true, detail: {} },
    event_hub: { enabled: true, running: true, detail: {} },
    job_progress_bridge: { enabled: true, running: true, detail: {} },
  };
}

function adminHealth(overrides: Record<string, unknown> = {}) {
  return {
    v2_enabled: true,
    generated_at: '2026-12-22T01:00:00Z',
    sanitized: false,
    infrastructure: {
      nats_enabled: true,
      nats_ready: true,
      object_store_enabled: true,
      object_store_ready: true,
      nats: {
        connected: true,
        jetstream_ready: true,
        streams: 3,
        consumers: 5,
        url: 'nats://control-plane.example:4222',
      },
      object_store: {
        ready: true,
        buckets: ['stp-evidence', 'stp-logs'],
        missing_buckets: [],
        endpoint: 'https://object-store.example',
      },
    },
    components: {
      ...healthyComponents(),
      device_presence_watcher: { enabled: true, running: false, detail: {} },
    },
    delivery_exports: { in_flight: 2, pending: 1, running: 1, stale: 1 },
    ...overrides,
  };
}

function compactSanitizedHealth(): Record<string, unknown> {
  return {
    v2_enabled: true,
    generated_at: '2026-12-22T01:00:00Z',
    sanitized: true,
    infrastructure: {
      // 即使响应意外携带内部地址，compact-strip 也不得渲染。
      nats: { enabled: true, ready: true, url: 'nats://should-not-render.example:4222' },
      object_store: { enabled: true, ready: true, endpoint: 'https://should-not-render.example' },
    },
    components: healthyComponents(),
    delivery_exports: { in_flight: 1, pending: 1, running: 0, stale: 0 },
  };
}

function renderCard(mode: 'admin-detail' | 'compact-strip') {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <V2SystemHealthCard mode={mode} />
    </QueryClientProvider>,
  );
}

describe('V2SystemHealthCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.systemHealth.mockReset();
  });

  it('renders admin-detail infrastructure, consumers and export counts', async () => {
    mocks.systemHealth.mockResolvedValue(adminHealth());

    renderCard('admin-detail');

    const card = await screen.findByTestId('v2-system-health-card');
    expect(card).toHaveTextContent('V2 控制平面健康');
    expect(screen.getByTestId('v2-system-health-overall')).toHaveTextContent('降级');
    for (const label of [
      'NATS',
      'ObjectStore',
      'V2LogFunnelConsumer',
      'DevicePresenceWatcher',
      'EventHub',
      'JobProgressBridge',
    ]) {
      expect(card).toHaveTextContent(label);
    }
    expect(screen.getByTestId('v2-health-component-log_funnel_consumer')).toHaveTextContent(
      '运行中',
    );
    expect(screen.getByTestId('v2-health-component-device_presence_watcher')).toHaveTextContent(
      '未运行',
    );
    expect(screen.getByTestId('v2-system-health-infra-nats')).toHaveTextContent(
      'nats://control-plane.example:4222',
    );
    expect(screen.getByTestId('v2-system-health-infra-object-store')).toHaveTextContent(
      'https://object-store.example',
    );
    expect(screen.getByTestId('v2-system-health-exports-in-flight')).toHaveTextContent('在途 2');
    expect(screen.getByTestId('v2-system-health-exports-stale')).toHaveTextContent('僵死 1');
  });

  it('renders compact strip with server-sanitized aggregates and never leaks infrastructure URLs', async () => {
    mocks.systemHealth.mockResolvedValue(compactSanitizedHealth());

    const { container } = renderCard('compact-strip');

    const strip = await screen.findByTestId('v2-system-health-strip');
    expect(strip).toHaveTextContent('V2 控制平面正常');
    expect(strip).toHaveTextContent('消费器 6/6 运行中');
    expect(strip).toHaveTextContent('导出在途 1');
    expect(strip).toHaveTextContent('仅展示服务端脱敏汇总');
    expect(container).not.toHaveTextContent('should-not-render');
    expect(container).not.toHaveTextContent('nats://');
    expect(screen.queryByTestId('v2-system-health-card')).not.toBeInTheDocument();
  });

  it('renders nothing when v2_enabled=false (V1 zero-impact)', async () => {
    mocks.systemHealth.mockResolvedValue({
      v2_enabled: false,
      sanitized: false,
      infrastructure: {},
      components: {},
      delivery_exports: { in_flight: 0, pending: 0, running: 0, stale: 0 },
    });

    const { container } = renderCard('admin-detail');

    await waitFor(() => expect(mocks.systemHealth).toHaveBeenCalled());
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(screen.queryByTestId('v2-system-health-card')).not.toBeInTheDocument();
  });

  it('renders nothing on query failure (no red error box on V1 pages)', async () => {
    mocks.systemHealth.mockRejectedValue(new Error('404 not found'));

    const { container } = renderCard('compact-strip');

    await waitFor(() => expect(mocks.systemHealth).toHaveBeenCalled());
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
