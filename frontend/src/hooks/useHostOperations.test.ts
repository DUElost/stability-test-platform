import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { useHostOperations, type HotUpdateBatchResult } from '@/hooks/useHostOperations';

vi.mock('@/utils/api', () => ({
  api: {
    agentInstall: {
      trigger: vi.fn(),
      status: vi.fn(),
      cancel: vi.fn(),
    },
    hotUpdate: {
      trigger: vi.fn(),
    },
    flashPrereqs: {
      ensure: vi.fn(),
      status: vi.fn(),
    },
    hostCapabilities: {
      get: vi.fn(),
      updatePolicy: vi.fn(),
      converge: vi.fn(),
      status: vi.fn(),
      rollback: vi.fn(),
    },
  },
}));

import { api } from '@/utils/api';

describe('useHostOperations', () => {
  beforeEach(() => {
    vi.mocked(api.agentInstall.trigger).mockReset();
    vi.mocked(api.agentInstall.status).mockReset();
    vi.mocked(api.agentInstall.cancel).mockReset();
    vi.mocked(api.hotUpdate.trigger).mockReset();
    vi.mocked(api.flashPrereqs.ensure).mockReset();
    vi.mocked(api.flashPrereqs.status).mockReset();
    vi.mocked(api.hostCapabilities.get).mockReset();
    vi.mocked(api.hostCapabilities.converge).mockReset();
    vi.mocked(api.hostCapabilities.status).mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('waits for console terminal before releasing concurrency slot', async () => {
    vi.mocked(api.agentInstall.trigger)
      .mockResolvedValueOnce({
        ok: true,
        host_id: 'a',
        log_path: '/var/log/stp/con-test.log',
        console_run_id: 'con-a',
        room: 'console:con-a',
        status: 'running',
        message: 'ok',
      })
      .mockResolvedValueOnce({
        ok: true,
        host_id: 'b',
        log_path: '/var/log/stp/con-test.log',
        console_run_id: 'con-b',
        room: 'console:con-b',
        status: 'running',
        message: 'ok',
      });

    // a finishes on 2nd poll; b finishes on 1st poll after its trigger
    vi.mocked(api.agentInstall.status)
      .mockResolvedValueOnce({
        host_id: 'a',
        log_path: '/var/log/stp/con-test.log',
        status: 'running',
        console_status: 'RUNNING',
        console_found: true,
      })
      .mockResolvedValueOnce({
        host_id: 'a',
        log_path: '/var/log/stp/con-test.log',
        status: 'succeeded',
        console_status: 'SUCCESS',
        console_found: true,
      })
      .mockResolvedValueOnce({
        host_id: 'b',
        log_path: '/var/log/stp/con-test.log',
        status: 'succeeded',
        console_status: 'SUCCESS',
        console_found: true,
      });

    const onTerminal = vi.fn();
    const { result } = renderHook(() =>
      useHostOperations({ concurrency: 1, pollMs: 10, onTerminal }),
    );

    await act(async () => {
      await result.current.startInstallBatch([
        { hostId: 'a', label: 'host-a', agentInstalled: false },
        { hostId: 'b', label: 'host-b', agentInstalled: true },
      ]);
    });

    expect(result.current.ops[0].status).toBe('success');
    expect(result.current.ops[1].status).toBe('success');
    // concurrency=1 → second trigger only after first terminal
    expect(api.agentInstall.trigger).toHaveBeenCalledTimes(2);
    const order = vi.mocked(api.agentInstall.trigger).mock.invocationCallOrder;
    const statusOrder = vi.mocked(api.agentInstall.status).mock.invocationCallOrder;
    expect(order[0]).toBeLessThan(statusOrder[0]);
    expect(order[1]).toBeGreaterThan(statusOrder[1]); // b triggered after a reached terminal
    expect(onTerminal).toHaveBeenCalledTimes(2);
  });

  it('marks failed when trigger rejects without 409 console id', async () => {
    vi.mocked(api.agentInstall.trigger).mockRejectedValueOnce({
      message: 'boom',
      response: { status: 500, data: { detail: 'server error' } },
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1, pollMs: 10 }));

    await act(async () => {
      await result.current.startInstallBatch([
        { hostId: 'x', label: 'host-x', agentInstalled: false },
      ]);
    });

    expect(result.current.ops[0].status).toBe('failed');
    expect(result.current.ops[0].error).toContain('server error');
    expect(api.agentInstall.status).not.toHaveBeenCalled();
  });

  it('attaches 409 console_run_id and waits for terminal', async () => {
    vi.mocked(api.agentInstall.trigger).mockRejectedValueOnce({
      response: {
        status: 409,
        data: {
          detail: {
            message: 'install already in progress',
            console_run_id: 'con-existing',
          },
        },
      },
    });
    vi.mocked(api.agentInstall.status).mockResolvedValueOnce({
      host_id: 'y',
      log_path: '/var/log/stp/con-test.log',
      status: 'failed',
      console_status: 'FAILED',
      console_found: true,
    });

    const onTerminal = vi.fn();
    const { result } = renderHook(() =>
      useHostOperations({ concurrency: 1, pollMs: 10, onTerminal }),
    );

    await act(async () => {
      await result.current.startInstallBatch([
        { hostId: 'y', label: 'host-y', agentInstalled: true },
      ]);
    });

    expect(result.current.ops[0].consoleRunId).toBe('con-existing');
    expect(result.current.ops[0].status).toBe('failed');
    expect(onTerminal).toHaveBeenCalledWith(
      expect.objectContaining({ hostId: 'y', ok: false, status: 'FAILED' }),
    );
  });

  it('opens panel and tracks per-host hot-update progress', async () => {
    vi.mocked(api.hotUpdate.trigger)
      .mockResolvedValueOnce({
        ok: true,
        host_id: 1,
        message: 'ok',
        deps_refreshed: true,
        code_version: 'abc1234',
      })
      .mockRejectedValueOnce({
        response: { status: 502, data: { detail: 'ssh failed' } },
      });

    const onTerminal = vi.fn();
    const onProgress = vi.fn();
    const { result } = renderHook(() =>
      useHostOperations({ concurrency: 1, onTerminal }),
    );

    const captured: { batch: HotUpdateBatchResult | null } = { batch: null };
    await act(async () => {
      captured.batch = await result.current.startHotUpdateBatch(
        [
          { hostId: 'a', label: 'host-a' },
          { hostId: 'b', label: 'host-b' },
        ],
        {
          skipped: [{ hostId: 'c', label: 'host-c', error: '存在活跃 Job' }],
          onProgress,
        },
      );
    });

    expect(result.current.panelOpen).toBe(true);
    expect(result.current.ops).toEqual(expect.arrayContaining([
      expect.objectContaining({ hostId: 'c', kind: 'hot_update', status: 'skipped' }),
      expect.objectContaining({ hostId: 'a', kind: 'hot_update', status: 'success' }),
      expect.objectContaining({ hostId: 'b', kind: 'hot_update', status: 'failed', error: 'ssh failed' }),
    ]));
    expect(captured.batch?.succeeded).toHaveLength(1);
    expect(captured.batch?.failed).toHaveLength(1);
    expect(captured.batch?.skipped).toHaveLength(1);
    expect(onProgress).toHaveBeenCalledWith(1, 2);
    expect(onProgress).toHaveBeenCalledWith(2, 2);
    expect(onTerminal).toHaveBeenCalledWith(
      expect.objectContaining({ hostId: 'a', kind: 'hot_update', ok: true }),
    );
    expect(api.hotUpdate.trigger).toHaveBeenNthCalledWith(1, 'a', { abortRunningJobs: false });
  });

  it('passes abortRunningJobs and treats 409 as skipped conflict', async () => {
    vi.mocked(api.hotUpdate.trigger).mockRejectedValueOnce({
      response: {
        status: 409,
        data: {
          detail: {
            message: 'Host has active jobs',
            active_jobs: [{ id: 1 }, { id: 2 }],
            retry_after_seconds: 12,
          },
        },
      },
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1 }));

    const captured: { batch: HotUpdateBatchResult | null } = { batch: null };
    await act(async () => {
      captured.batch = await result.current.startHotUpdateBatch([
        { hostId: 'h1', label: 'host-1', abortRunningJobs: true },
      ]);
    });

    expect(api.hotUpdate.trigger).toHaveBeenCalledWith('h1', { abortRunningJobs: true });
    expect(result.current.ops[0].status).toBe('skipped');
    expect(captured.batch?.skipped[0]).toEqual(expect.objectContaining({
      hostId: 'h1',
      httpStatus: 409,
      activeJobCount: 2,
      retryAfterSeconds: 12,
    }));
  });

  it('uses backend string detail for 409 conflicts', async () => {
    vi.mocked(api.hotUpdate.trigger).mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: 'Host is OFFLINE, hot-update requires ONLINE status' },
      },
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1 }));
    const captured: { batch: HotUpdateBatchResult | null } = { batch: null };
    await act(async () => {
      captured.batch = await result.current.startHotUpdateBatch([
        { hostId: 'h2', label: 'host-2' },
      ]);
    });

    expect(result.current.ops[0].error).toBe(
      'Host is OFFLINE, hot-update requires ONLINE status',
    );
    expect(captured.batch?.skipped[0]?.error).toBe(
      'Host is OFFLINE, hot-update requires ONLINE status',
    );
  });

  it('cancelInstall resolves null when the backend accepted the cancel', async () => {
    vi.mocked(api.agentInstall.cancel).mockResolvedValueOnce({
      ok: true,
      host_id: 'h1',
      console_run_id: 'con-1',
      canceled: true,
      status: 'canceling',
      message: 'Cancel requested; the terminal state is recorded from the console.',
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1, pollMs: 10 }));
    let ret: string | null = 'unset';
    await act(async () => {
      ret = await result.current.cancelInstall('h1');
    });

    expect(api.agentInstall.cancel).toHaveBeenCalledWith('h1');
    expect(ret).toBeNull();
  });

  it('cancelInstall gives a Chinese reason when the cancel was not initiated', async () => {
    vi.mocked(api.agentInstall.cancel).mockResolvedValueOnce({
      ok: false,
      host_id: 'h1',
      console_run_id: 'con-1',
      canceled: false,
      status: 'not_canceled',
      message: 'The run could not be canceled (already terminal).',
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1, pollMs: 10 }));
    let ret: string | null = 'unset';
    await act(async () => {
      ret = await result.current.cancelInstall('h1');
    });

    // #2255 残余：行内红字不得是后端英文 message
    expect(ret).toBe('取消未生效：该运行可能已结束，终态会自动刷新');
  });

  it('cancelInstall maps a 409 (nothing running) to a Chinese race note', async () => {
    vi.mocked(api.agentInstall.cancel).mockRejectedValueOnce({
      message: 'Request failed with status code 409',
      response: {
        status: 409,
        data: {
          detail: {
            code: 'NO_INSTALL_IN_PROGRESS',
            message: 'Host h1 has no Agent installation in progress.',
          },
        },
      },
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1, pollMs: 10 }));
    let ret: string | null = 'unset';
    await act(async () => {
      ret = await result.current.cancelInstall('h1');
    });

    expect(ret).toBe('该主机当前没有在跑的安装（可能刚结束，终态会自动刷新）');
  });

  // #2255：控制台终态回到 UI 时，取消必须是独立终态——现场验证抓到过「点了取消，UI 报失败」
  it('marks the op canceled (not failed) when the run ends CANCELED', async () => {
    vi.mocked(api.agentInstall.trigger).mockResolvedValueOnce({
      ok: true,
      host_id: 'c',
      log_path: '/var/log/stp/con-c.log',
      console_run_id: 'con-c',
      room: 'console:con-c',
      status: 'running',
      message: 'ok',
    });
    vi.mocked(api.agentInstall.status).mockResolvedValueOnce({
      host_id: 'c',
      log_path: '/var/log/stp/con-c.log',
      status: 'canceled',
      console_status: 'CANCELED',
      console_found: false,
    });

    const onTerminal = vi.fn();
    const { result } = renderHook(() =>
      useHostOperations({ concurrency: 1, pollMs: 10, onTerminal }),
    );
    await act(async () => {
      await result.current.startInstallBatch([
        { hostId: 'c', label: 'host-c', agentInstalled: true },
      ]);
    });

    expect(result.current.ops[0].status).toBe('canceled');
    expect(result.current.ops[0].error).toBeUndefined();
    expect(onTerminal).toHaveBeenCalledWith(
      expect.objectContaining({ hostId: 'c', ok: false, status: 'CANCELED' }),
    );
  });

  it('marks lost runs canceled and keeps the lifecycle note', async () => {
    vi.mocked(api.agentInstall.trigger).mockResolvedValueOnce({
      ok: true,
      host_id: 'd',
      log_path: '/var/log/stp/con-d.log',
      console_run_id: 'con-d',
      room: 'console:con-d',
      status: 'running',
      message: 'ok',
    });
    vi.mocked(api.agentInstall.status).mockResolvedValueOnce({
      host_id: 'd',
      log_path: '/var/log/stp/con-d.log',
      status: 'lost',
      console_status: null,
      console_found: false,
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1, pollMs: 10 }));
    await act(async () => {
      await result.current.startInstallBatch([
        { hostId: 'd', label: 'host-d', agentInstalled: true },
      ]);
    });

    expect(result.current.ops[0].status).toBe('canceled');
    expect(result.current.ops[0].error).toContain('运行记录已丢失');
  });

  // #3193：刷机前置批量终态与 install 批次对齐（CANCELED / lost 不得落成 failed）
  it('#3193 marks flash-prereqs canceled (not failed) when run ends CANCELED', async () => {
    vi.mocked(api.flashPrereqs.ensure).mockResolvedValueOnce({
      ok: true,
      host_id: 'f1',
      log_path: '/var/log/stp/con-f1.log',
      console_run_id: 'con-f1',
      room: 'console:con-f1',
      status: 'running',
      message: 'ok',
    });
    vi.mocked(api.flashPrereqs.status).mockResolvedValueOnce({
      host_id: 'f1',
      log_path: '/var/log/stp/con-f1.log',
      status: 'canceled',
      console_status: 'CANCELED',
      console_found: false,
    });

    const onTerminal = vi.fn();
    const { result } = renderHook(() =>
      useHostOperations({ concurrency: 1, pollMs: 10, onTerminal }),
    );
    await act(async () => {
      await result.current.startFlashPrereqsBatch([{ hostId: 'f1', label: 'host-f1' }]);
    });

    expect(result.current.ops[0].status).toBe('canceled');
    expect(result.current.ops[0].error).toBeUndefined();
    expect(onTerminal).toHaveBeenCalledWith(
      expect.objectContaining({ hostId: 'f1', kind: 'flash_prereqs', ok: false, status: 'CANCELED' }),
    );
  });

  it('#3193 marks lost flash-prereqs runs canceled and keeps lifecycle note', async () => {
    vi.mocked(api.flashPrereqs.ensure).mockResolvedValueOnce({
      ok: true,
      host_id: 'f2',
      log_path: '/var/log/stp/con-f2.log',
      console_run_id: 'con-f2',
      room: 'console:con-f2',
      status: 'running',
      message: 'ok',
    });
    vi.mocked(api.flashPrereqs.status).mockResolvedValueOnce({
      host_id: 'f2',
      log_path: '/var/log/stp/con-f2.log',
      status: 'lost',
      console_status: null,
      console_found: false,
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1, pollMs: 10 }));
    await act(async () => {
      await result.current.startFlashPrereqsBatch([{ hostId: 'f2', label: 'host-f2' }]);
    });

    expect(result.current.ops[0].status).toBe('canceled');
    expect(result.current.ops[0].error).toContain('运行记录已丢失');
  });

  it('waits for capability_console_run_id terminal status and classifies pending_verify vs no-ID blocked (B17-U3)', async () => {
    vi.mocked(api.hotUpdate.trigger)
      .mockResolvedValueOnce({
        ok: true,
        host_id: 'h-run',
        converged: false,
        code_status: 'matched',
        capability_status: 'in_progress',
        capability_console_run_id: 'con-cap-1',
        capability_room: 'console:con-cap-1',
        capability_outcomes: {
          usb_net: {
            capability_id: 'usb_net',
            target_state: 'enabled',
            status: 'in_progress',
            missing_items: [],
          },
        },
        message: 'matched',
      })
      .mockResolvedValueOnce({
        ok: true,
        host_id: 'h-noid',
        converged: false,
        code_status: 'matched',
        capability_status: 'blocked',
        capability_console_run_id: null,
        capability_outcomes: {
          usb_net: {
            capability_id: 'usb_net',
            target_state: 'enabled',
            status: 'blocked',
            error_code: 'MISSING_MANAGEMENT_CREDS',
            missing_items: ['ansible-playbook'],
          },
        },
        message: 'missing creds',
      });

    vi.mocked(api.hostCapabilities.status)
      .mockResolvedValueOnce({
        host_id: 'h-run',
        status: 'running',
        console_run_id: 'con-cap-1',
        console_status: 'RUNNING',
        console_found: true,
      })
      .mockResolvedValueOnce({
        host_id: 'h-run',
        status: 'succeeded',
        console_run_id: 'con-cap-1',
        console_status: 'SUCCESS',
        console_found: false,
      });

    vi.mocked(api.hostCapabilities.get).mockResolvedValueOnce({
      host_id: 'h-run',
      agent_capabilities: [],
      capabilities: [
        {
          capability_id: 'usb_net',
          display_name: 'usb_net',
          target_state: 'enabled',
          convergence_stage: 'pending_verify',
          reported: false,
          ready: false,
          policy_version: 1,
          missing_items: ['heartbeat_verify'],
          rollback_available: true,
          verify_pubkey_configured: true,
        },
      ],
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 1, pollMs: 10 }));
    let batchResult: HotUpdateBatchResult | null = null;
    await act(async () => {
      batchResult = await result.current.startHotUpdateBatch([
        { hostId: 'h-run', label: 'host-run' },
        { hostId: 'h-noid', label: 'host-noid' },
      ]);
    });

    expect(batchResult!.succeeded).toHaveLength(0);
    expect(batchResult!.pendingVerify).toHaveLength(1);
    expect(batchResult!.pendingVerify[0].hostId).toBe('h-run');
    expect(batchResult!.partialFailed).toHaveLength(1);
    expect(batchResult!.partialFailed[0].hostId).toBe('h-noid');
    expect(batchResult!.partialFailed[0].error).toContain('代码已对齐，主机能力未就绪');
    expect(batchResult!.partialFailed[0].error).toContain('MISSING_MANAGEMENT_CREDS');
    expect(result.current.ops.find((o) => o.hostId === 'h-run')?.status).toBe('pending_verify');
    expect(result.current.ops.find((o) => o.hostId === 'h-noid')?.status).toBe('partial_failed');
  });

  it('startCapabilityConvergeBatch runs unified converge and waits for console terminal', async () => {
    vi.mocked(api.hostCapabilities.converge).mockResolvedValueOnce({
      ok: true,
      host_id: 'c1',
      capability_status: 'in_progress',
      console_run_id: 'con-cap-c1',
      room: 'console:con-cap-c1',
      capability_outcomes: {},
    });
    vi.mocked(api.hostCapabilities.status).mockResolvedValueOnce({
      host_id: 'c1',
      status: 'canceled',
      console_run_id: 'con-cap-c1',
      console_status: 'CANCELED',
      console_found: false,
    });
    vi.mocked(api.hostCapabilities.get).mockResolvedValueOnce({
      host_id: 'c1',
      agent_capabilities: [],
      capabilities: [],
    });

    const onTerminal = vi.fn();
    const { result } = renderHook(() =>
      useHostOperations({ concurrency: 1, pollMs: 10, onTerminal }),
    );
    await act(async () => {
      await result.current.startCapabilityConvergeBatch(
        [{ hostId: 'c1', label: 'host-c1' }],
        ['usb_net', 'flash'],
      );
    });

    expect(api.hostCapabilities.converge).toHaveBeenCalledWith('c1', {
      capabilities: ['usb_net', 'flash'],
    });
    expect(result.current.ops[0].status).toBe('canceled');
    expect(onTerminal).toHaveBeenCalledWith(
      expect.objectContaining({
        hostId: 'c1',
        kind: 'capabilities_converge',
        ok: false,
        status: 'CANCELED',
      }),
    );
  });

  it('backs off and retries hot-update when hitting HTTP 429 (ApiError shape)', async () => {
    const rateLimitErr = Object.assign(
      new Error('Rate limit exceeded. Try again in 7 seconds.'),
      {
        status: 429,
        originalError: {
          response: {
            status: 429,
            headers: { 'retry-after': '7' },
            data: { detail: 'Rate limit exceeded. Try again in 7 seconds.' },
          },
        },
      },
    );
    vi.mocked(api.hotUpdate.trigger)
      .mockRejectedValueOnce(rateLimitErr)
      .mockResolvedValueOnce({
        ok: true,
        host_id: 'h1',
        message: 'ok',
      });

    const waitCalls: number[] = [];
    const onTerminal = vi.fn();
    const { result } = renderHook(() => useHostOperations({ concurrency: 1, onTerminal }));

    const captured: { batch: HotUpdateBatchResult | null } = { batch: null };
    await act(async () => {
      captured.batch = await result.current.startHotUpdateBatch(
        [{ hostId: 'h1', label: 'host-1' }],
        {
          rateLimitWaitFn: async (ms) => {
            waitCalls.push(ms);
          },
        },
      );
    });

    expect(waitCalls).toEqual([7000]);
    expect(api.hotUpdate.trigger).toHaveBeenCalledTimes(2);
    expect(captured.batch?.succeeded).toHaveLength(1);
    expect(captured.batch?.failed).toHaveLength(0);
    expect(onTerminal).toHaveBeenCalledWith(
      expect.objectContaining({ hostId: 'h1', ok: true, batchSize: 1 }),
    );
  });

  it('fails cleanly with httpStatus=429 when rate-limit retries are exhausted and handles ApiError 409', async () => {
    const rateLimitErr = Object.assign(
      new Error('Rate limit exceeded. Try again in 3 seconds.'),
      { status: 429 },
    );
    const conflictApiErr = Object.assign(new Error('Host has active jobs'), {
      status: 409,
      details: {
        message: 'Host has active jobs',
        active_jobs: [{ id: 1 }],
        retry_after_seconds: 9,
      },
    });
    vi.mocked(api.hotUpdate.trigger)
      .mockRejectedValueOnce(rateLimitErr)
      .mockRejectedValueOnce(rateLimitErr)
      .mockRejectedValueOnce(conflictApiErr);

    const waitCalls: number[] = [];
    const onTerminal = vi.fn();
    const { result } = renderHook(() => useHostOperations({ concurrency: 1, onTerminal }));

    const captured: { batch: HotUpdateBatchResult | null } = { batch: null };
    await act(async () => {
      captured.batch = await result.current.startHotUpdateBatch(
        [
          { hostId: 'h1', label: 'host-1' },
          { hostId: 'h2', label: 'host-2' },
        ],
        {
          rateLimitMaxRetries: 1,
          rateLimitWaitFn: async (ms) => {
            waitCalls.push(ms);
          },
        },
      );
    });

    expect(waitCalls.length).toBeGreaterThanOrEqual(1);
    expect(waitCalls[0]).toBe(3000);
    expect(captured.batch?.failed).toEqual([
      expect.objectContaining({
        hostId: 'h1',
        httpStatus: 429,
        error: 'Rate limit exceeded. Try again in 3 seconds.',
      }),
    ]);
    expect(captured.batch?.skipped).toEqual([
      expect.objectContaining({
        hostId: 'h2',
        httpStatus: 409,
        activeJobCount: 1,
        retryAfterSeconds: 9,
      }),
    ]);
    expect(onTerminal).toHaveBeenCalledWith(
      expect.objectContaining({ hostId: 'h1', batchSize: 2 }),
    );
  });

  it('extends rate-limit gate when a concurrent worker receives a longer Retry-After (#4605)', async () => {
    vi.useFakeTimers();

    const make429 = (seconds: number) =>
      Object.assign(new Error(`Rate limit exceeded. Try again in ${seconds} seconds.`), {
        status: 429,
        originalError: {
          response: {
            status: 429,
            headers: { 'retry-after': String(seconds) },
            data: { detail: `Rate limit exceeded. Try again in ${seconds} seconds.` },
          },
        },
      });

    let h1Calls = 0;
    let h2Calls = 0;
    let rejectH1!: (reason: unknown) => void;
    let rejectH2!: (reason: unknown) => void;

    vi.mocked(api.hotUpdate.trigger).mockImplementation((hostId) => {
      if (String(hostId) === 'h1') {
        h1Calls += 1;
        if (h1Calls === 1) {
          return new Promise((_, reject) => {
            rejectH1 = reject;
          });
        }
        return Promise.resolve({ ok: true, host_id: 'h1', message: 'ok' });
      }
      h2Calls += 1;
      if (h2Calls === 1) {
        return new Promise((_, reject) => {
          rejectH2 = reject;
        });
      }
      return Promise.resolve({ ok: true, host_id: 'h2', message: 'ok' });
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 2 }));

    let batchPromise!: Promise<HotUpdateBatchResult | null>;
    act(() => {
      batchPromise = result.current.startHotUpdateBatch([
        { hostId: 'h1', label: 'host-1' },
        { hostId: 'h2', label: 'host-2' },
      ]);
    });

    // Both concurrent workers have issued their first trigger request.
    expect(api.hotUpdate.trigger).toHaveBeenCalledTimes(2);

    // Worker 1 receives a shorter 1s Retry-After first; worker 2 concurrently receives a longer 5s Retry-After.
    await act(async () => {
      rejectH1(make429(1));
      await Promise.resolve();
      rejectH2(make429(5));
      await Promise.resolve();
    });

    // After 1s (the shorter gate), neither worker may retry yet because the gate was extended to 5s.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(api.hotUpdate.trigger).toHaveBeenCalledTimes(2);

    // Still gated just before 5s.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3999);
    });
    expect(api.hotUpdate.trigger).toHaveBeenCalledTimes(2);

    // At 5000ms total wait, both workers unblock, retry, and succeed.
    let batchResult: HotUpdateBatchResult | null = null;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
      batchResult = await batchPromise;
    });

    expect(api.hotUpdate.trigger).toHaveBeenCalledTimes(4);
    expect(batchResult!.succeeded).toHaveLength(2);
    expect(batchResult!.failed).toHaveLength(0);
  });

  it('does not shorten an active longer rate-limit gate when another worker gets a shorter Retry-After (#4605)', async () => {
    vi.useFakeTimers();

    const make429 = (seconds: number) =>
      Object.assign(new Error(`Rate limit exceeded. Try again in ${seconds} seconds.`), {
        status: 429,
        originalError: {
          response: {
            status: 429,
            headers: { 'retry-after': String(seconds) },
          },
        },
      });

    let h1Calls = 0;
    let h2Calls = 0;
    let rejectH1!: (reason: unknown) => void;
    let rejectH2!: (reason: unknown) => void;

    vi.mocked(api.hotUpdate.trigger).mockImplementation((hostId) => {
      if (String(hostId) === 'h1') {
        h1Calls += 1;
        if (h1Calls === 1) return new Promise((_, reject) => { rejectH1 = reject; });
        return Promise.resolve({ ok: true, host_id: 'h1', message: 'ok' });
      }
      h2Calls += 1;
      if (h2Calls === 1) return new Promise((_, reject) => { rejectH2 = reject; });
      return Promise.resolve({ ok: true, host_id: 'h2', message: 'ok' });
    });

    const { result } = renderHook(() => useHostOperations({ concurrency: 2 }));

    let batchPromise!: Promise<HotUpdateBatchResult | null>;
    act(() => {
      batchPromise = result.current.startHotUpdateBatch([
        { hostId: 'h1', label: 'host-1' },
        { hostId: 'h2', label: 'host-2' },
      ]);
    });

    await act(async () => {
      rejectH1(make429(5));
      await Promise.resolve();
      rejectH2(make429(1));
      await Promise.resolve();
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4999);
    });
    expect(api.hotUpdate.trigger).toHaveBeenCalledTimes(2);

    let batchResult: HotUpdateBatchResult | null = null;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
      batchResult = await batchPromise;
    });

    expect(api.hotUpdate.trigger).toHaveBeenCalledTimes(4);
    expect(batchResult!.succeeded).toHaveLength(2);
  });
});
