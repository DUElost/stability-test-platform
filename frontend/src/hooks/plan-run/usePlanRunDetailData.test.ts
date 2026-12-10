import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createElement, type ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { usePlanRunDetailData } from './usePlanRunDetailData';
import { planRunKeys } from '@/utils/api/queryKeys';

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  getTimeline: vi.fn(),
  getDevices: vi.fn(),
  getDevicesMinimap: vi.fn(),
  getJobDetail: vi.fn(),
  getWatcherSummary: vi.fn(),
  getChain: vi.fn(),
  getTree: vi.fn(),
  deriveChild: vi.fn(),
  attachChild: vi.fn(),
  detachChild: vi.fn(),
  retryDispatch: vi.fn(),
  jobParameterProjection: vi.fn(),
  socketOpts: { current: undefined as { enabled?: boolean } | undefined },
}));

vi.mock('@/hooks/useToast', () => ({
  useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn(), promise: vi.fn() }),
}));

vi.mock('@/hooks/useSocketIO', () => ({
  useSocketIO: (_url: string, opts?: { enabled?: boolean }) => {
    mocks.socketOpts.current = opts;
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

vi.mock('@/utils/api', () => ({
  api: {
    planRuns: {
      get: mocks.get,
      getTimeline: mocks.getTimeline,
      getDevices: mocks.getDevices,
      getDevicesMinimap: mocks.getDevicesMinimap,
      getJobDetail: mocks.getJobDetail,
      getWatcherSummary: mocks.getWatcherSummary,
      getChain: mocks.getChain,
      getTree: mocks.getTree,
      deriveChild: mocks.deriveChild,
      attachChild: mocks.attachChild,
      detachChild: mocks.detachChild,
      jobParameterProjection: mocks.jobParameterProjection,
      abort: vi.fn(),
      triggerExtract: vi.fn(),
      manualRetryJob: vi.fn(),
      manualExitJob: vi.fn(),
      retryDispatch: mocks.retryDispatch,
    },
  },
}));

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return createElement(QueryClientProvider, { client }, children);
}

const filters = {
  deviceStatusFilter: 'all' as const,
  deviceLinkFilter: 'all' as const,
  deviceHostFilter: 'all',
  watcherTimeScope: 'all' as const,
};

describe('usePlanRunDetailData (#3653 U4)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.get.mockResolvedValue({
      id: 12,
      plan_id: 7,
      status: 'RUNNING',
      parameter_projection: { layer: 'L2', context: { read_at: 't', authority: 'snap' } },
      plan_snapshot: { schema_version: 1, plan: {}, steps: [] },
    });
    mocks.getTimeline.mockResolvedValue({ plan_run_id: 12, plan_name: 'demo', stages: [] });
    mocks.getDevices.mockResolvedValue({ plan_run_id: 12, total: 0, filtered_total: 0, by_status: {}, by_host: {}, devices: [] });
    mocks.getDevicesMinimap.mockResolvedValue({
      plan_run_id: 12,
      facets: { total: 0, by_status: { all: 0 }, by_link_status: { all: 0 }, by_host: {} },
      hosts: {},
      stuck_job_ids: [],
      devices: [],
    });
    mocks.getJobDetail.mockResolvedValue({ plan_run_id: 12, job_id: 101, device_id: 11, step_trace_count: 0, artifact_count: 0 });
    mocks.getWatcherSummary.mockResolvedValue({ plan_run_id: 12 });
    mocks.getChain.mockResolvedValue({ plan_run_id: 12, items: [] });
    mocks.getTree.mockResolvedValue({
      root_plan_run_id: 12,
      request_plan_run_id: 12,
      nodes: [],
      root_errors: [],
      latest_devices: [],
    });
    mocks.jobParameterProjection.mockResolvedValue({
      layer: 'L3',
      context: {
        job_id: 101,
        device_id: 11,
        host_id: 'host-a',
        read_at: '2026-10-11T00:00:00Z',
        authority: 'job',
      },
    });
  });

  it('does not fetch L3 until a projectionJobId is selected', async () => {
    const { result } = renderHook(
      () => usePlanRunDetailData(12, { ...filters, projectionJobId: null }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.runQ.isSuccess).toBe(true));
    expect(mocks.jobParameterProjection).not.toHaveBeenCalled();
    expect(result.current.runQ.data?.parameter_projection?.layer).toBe('L2');
  });

  it('fetches L3 with planRunKeys.jobParameterProjection and does not reuse another job cache key', async () => {
    const { result, rerender } = renderHook(
      ({ jobId }: { jobId: number | null }) =>
        usePlanRunDetailData(12, { ...filters, projectionJobId: jobId }),
      { wrapper, initialProps: { jobId: 101 as number | null } },
    );

    await waitFor(() => expect(result.current.jobProjectionQ.isSuccess).toBe(true));
    expect(mocks.jobParameterProjection).toHaveBeenCalledWith(12, 101);
    expect(planRunKeys.jobParameterProjection(12, 101)).toEqual([
      'plan-run', 12, 'job-parameter-projection', 101,
    ]);
    expect(planRunKeys.jobParameterProjection(12, 202)).not.toEqual(
      planRunKeys.jobParameterProjection(12, 101),
    );
    expect(result.current.jobProjectionQ.data?.context.job_id).toBe(101);

    mocks.jobParameterProjection.mockResolvedValueOnce({
      layer: 'L3',
      context: {
        job_id: 202,
        device_id: 22,
        host_id: 'host-b',
        read_at: '2026-10-11T00:05:00Z',
        authority: 'job-b',
      },
    });
    rerender({ jobId: 202 });
    await waitFor(() => expect(result.current.jobProjectionQ.data?.context.job_id).toBe(202));
    expect(mocks.jobParameterProjection).toHaveBeenCalledWith(12, 202);
    expect(result.current.jobProjectionQ.data?.context.device_id).toBe(22);
    expect(result.current.jobProjectionQ.data?.context.host_id).toBe('host-b');
  });

  it('surfaces L3 read failures without inventing a projection', async () => {
    mocks.jobParameterProjection.mockRejectedValueOnce(new Error('boom'));
    const { result } = renderHook(
      () => usePlanRunDetailData(12, { ...filters, projectionJobId: 101 }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.jobProjectionQ.isError).toBe(true));
    expect(result.current.jobProjectionQ.data).toBeUndefined();
  });

  it('B3-3: fetches minimap in grid mode without calling getDevices, and fetches paginated getDevices in table mode', async () => {
    const { result, rerender } = renderHook(
      ({ viewMode }: { viewMode: 'grid' | 'table' }) =>
        usePlanRunDetailData(12, { ...filters, viewMode, devicePage: 1, devicePageSize: 50 }),
      { wrapper, initialProps: { viewMode: 'grid' as 'grid' | 'table' } },
    );
    await waitFor(() => expect(result.current.minimapQ.isSuccess).toBe(true));
    expect(mocks.getDevicesMinimap).toHaveBeenCalledWith(12);
    expect(mocks.getDevices).not.toHaveBeenCalled();

    rerender({ viewMode: 'table' });
    await waitFor(() => expect(result.current.devicesPageQ.isSuccess).toBe(true));
    expect(mocks.getDevices).toHaveBeenCalledWith(
      12,
      expect.objectContaining({ skip: 0, limit: 50 }),
    );
  });

  it('W2-U5: marks terminal runs as terminal and disables Socket.IO subscription automatically', async () => {
    mocks.get.mockResolvedValueOnce({
      id: 12,
      plan_id: 7,
      status: 'SUCCESS',
      parameter_projection: null,
      plan_snapshot: null,
    });
    mocks.getTree.mockResolvedValueOnce({
      root_plan_run_id: 12,
      request_plan_run_id: 12,
      planned_device_count: 1,
      passed_device_count: 1,
      failed_device_count: 0,
      recoverable_online_count: 0,
      device_log_summary: { total: 0, by_event_type: {}, representative_events: [] },
      nodes: [
        {
          plan_run_id: 12,
          plan_id: 7,
          parent_plan_run_id: null,
          root_plan_run_id: 12,
          chain_role: 'root',
          chain_index: 0,
          status: 'SUCCESS',
          run_type: 'MANUAL',
          physical_root_plan_run_id: 12,
          is_request_anchor: true,
        },
      ],
      root_errors: [],
      latest_devices: [],
    });

    const { result } = renderHook(
      () => usePlanRunDetailData(12, { ...filters, projectionJobId: null }),
      { wrapper },
    );

    await waitFor(() => expect(result.current.isTerminal).toBe(true));
    await waitFor(() => expect(result.current.treeQ.isSuccess).toBe(true));
    expect(mocks.socketOpts.current?.enabled).toBe(false);
    expect(planRunKeys.tree(12)).toEqual(['plan-runs', 'tree', 12]);
  });

  it('W2-U5 (R1-B1): retryDispatch invalidates tree immediately and resumes non-terminal state from FAILED -> QUEUED', async () => {
    mocks.get.mockResolvedValue({
      id: 12,
      plan_id: 7,
      status: 'FAILED',
      result_summary: { dispatch_failed: true },
      parameter_projection: null,
      plan_snapshot: null,
    });
    mocks.getTree.mockResolvedValue({
      root_plan_run_id: 12,
      request_plan_run_id: 12,
      planned_device_count: 1,
      passed_device_count: 0,
      failed_device_count: 0,
      recoverable_online_count: 0,
      device_log_summary: { total: 0, by_event_type: {}, representative_events: [] },
      nodes: [
        {
          plan_run_id: 12,
          plan_id: 7,
          parent_plan_run_id: null,
          root_plan_run_id: 12,
          chain_role: 'root',
          chain_index: 0,
          status: 'FAILED',
          run_type: 'MANUAL',
          physical_root_plan_run_id: 12,
          is_request_anchor: true,
        },
      ],
      root_errors: [],
      latest_devices: [],
    });
    mocks.retryDispatch.mockResolvedValue({ plan_run_id: 12, status: 'QUEUED' });

    const { result } = renderHook(
      () => usePlanRunDetailData(12, { ...filters, projectionJobId: null }),
      { wrapper },
    );

    await waitFor(() => expect(result.current.isTerminal).toBe(true));
    await waitFor(() => expect(result.current.treeQ.data?.nodes[0]?.status).toBe('FAILED'));
    const treeCallsBefore = mocks.getTree.mock.calls.length;

    // 后端重试后返回 QUEUED
    mocks.get.mockResolvedValue({
      id: 12,
      plan_id: 7,
      status: 'QUEUED',
      result_summary: null,
      parameter_projection: null,
      plan_snapshot: null,
    });
    mocks.getTree.mockResolvedValue({
      root_plan_run_id: 12,
      request_plan_run_id: 12,
      planned_device_count: 1,
      passed_device_count: 0,
      failed_device_count: 0,
      recoverable_online_count: 0,
      device_log_summary: { total: 0, by_event_type: {}, representative_events: [] },
      nodes: [
        {
          plan_run_id: 12,
          plan_id: 7,
          parent_plan_run_id: null,
          root_plan_run_id: 12,
          chain_role: 'root',
          chain_index: 0,
          status: 'QUEUED',
          run_type: 'MANUAL',
          physical_root_plan_run_id: 12,
          is_request_anchor: true,
        },
      ],
      root_errors: [],
      latest_devices: [],
    });

    await act(async () => {
      await result.current.retryDispatchMut.mutateAsync();
    });

    await waitFor(() => expect(result.current.isTerminal).toBe(false));
    await waitFor(() => expect(result.current.treeQ.data?.nodes[0]?.status).toBe('QUEUED'));
    expect(mocks.getTree.mock.calls.length).toBeGreaterThan(treeCallsBefore);
    expect(mocks.socketOpts.current?.enabled).toBe(true);
  });
});
