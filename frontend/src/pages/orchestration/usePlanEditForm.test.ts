import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createElement, type ReactNode } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, api } from '@/utils/api';
import type { Plan } from '@/utils/api';
import { usePlanEditForm } from './usePlanEditForm';

const toast = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  promise: vi.fn(),
}));

vi.mock('@/hooks/useToast', () => ({
  useToast: () => toast,
}));

vi.mock('@/utils/api', async () => {
  const actual = await vi.importActual<typeof import('@/utils/api')>('@/utils/api');
  return {
    ...actual,
    fetchAllPlans: vi.fn().mockResolvedValue([]),
    api: {
      plans: {
        get: vi.fn(),
        update: vi.fn(),
        create: vi.fn(),
        list: vi.fn().mockResolvedValue({ items: [], total: 0 }),
        listSpecialties: vi.fn().mockResolvedValue([{ key: 'SPEC', display_name: '专项' }]),
        syncStandardPrestepsDraft: vi.fn(),
        parameterProjection: vi.fn().mockResolvedValue(undefined),
        draftParameterProjection: vi.fn().mockResolvedValue(undefined),
      },
      projects: { listActive: vi.fn().mockResolvedValue([]) },
      suites: { list: vi.fn().mockResolvedValue([]) },
      scripts: { list: vi.fn().mockResolvedValue([]) },
    },
  };
});

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return createElement(
    MemoryRouter,
    null,
    createElement(QueryClientProvider, { client }, children),
  );
}

const basePlan: Plan = {
  id: 42,
  name: 'U6 Plan',
  description: 'desc',
  specialty_key: 'SPEC',
  patrol_interval_seconds: 120,
  timeout_seconds: 3600,
  barrier_timeout_seconds: 600,
  barrier_max_wait_seconds: null,
  auto_archive_interval_seconds: null,
  watcher_policy: {
    enabled: true,
    on_unavailable: 'degraded',
    batch_interval_seconds: 5,
    // 未知子键保留：运行时允许，类型上用断言承载合成哨兵
    ...({ custom_keep: 'KEEP_ME' } as Record<string, unknown>),
  } as Plan['watcher_policy'],
  next_plan_id: null,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  steps: [
    {
      id: 1,
      step_key: 'step_init_1',
      script_name: 'check_device',
      script_version: '1.0.2',
      stage: 'init',
      sort_order: 0,
      timeout_seconds: 30,
      stall_seconds: null,
      retry: 0,
      enabled: true,
      params: { secret: 'RAW_FACT', nested: { token: 'KEEP' } },
    },
  ],
};

describe('usePlanEditForm U6', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.plans.get).mockResolvedValue(basePlan);
    vi.mocked(api.plans.update).mockResolvedValue({
      ...basePlan,
      updated_at: '2026-01-01T01:00:00Z',
      barrier_max_wait_seconds: 900,
    });
  });

  async function readyHook() {
    const hook = renderHook(() => usePlanEditForm(42), { wrapper });
    await waitFor(() => expect(hook.result.current.planLoading).toBe(false));
    await waitFor(() => expect(hook.result.current.name).toBe('U6 Plan'));
    return hook;
  }

  it('从真实 Plan 加载设置，不把 barrier 硬顶 null 预填成默认数字', async () => {
    const { result } = await readyHook();
    expect(result.current.barrierMaxWaitSeconds).toBeNull();
    expect(result.current.barrierTimeoutSeconds).toBe(600);
    expect(result.current.watcherPolicy).toMatchObject({
      enabled: true,
      custom_keep: 'KEEP_ME',
    });
  });

  it('CUSTOM 旧 Plan 只改硬顶可存，且保留未知 paths/required', async () => {
    const customPlan: Plan = {
      ...basePlan,
      barrier_max_wait_seconds: null,
      watcher_policy: {
        enabled: true,
        paths: { CUSTOM: ['/legacy/path'], AEE: ['/data/aee'] },
        required_categories: ['CUSTOM', 'AEE'],
        batch_interval_seconds: 5,
      } as Plan['watcher_policy'],
    };
    vi.mocked(api.plans.get).mockResolvedValue(customPlan);
    vi.mocked(api.plans.update).mockResolvedValue({
      ...customPlan,
      updated_at: '2026-01-01T01:00:00Z',
      barrier_max_wait_seconds: 900,
    });
    const { result } = await readyHook();
    await waitFor(() =>
      expect(result.current.watcherPolicy).toMatchObject({
        paths: { CUSTOM: ['/legacy/path'], AEE: ['/data/aee'] },
        required_categories: ['CUSTOM', 'AEE'],
      }),
    );
    act(() => {
      result.current.handlePlanSettingsChange({
        patrolIntervalSeconds: 120,
        timeoutSeconds: 3600,
        barrierTimeoutSeconds: 600,
        barrierMaxWaitSeconds: 900,
        autoArchiveIntervalSeconds: null,
        watcherPolicy: result.current.watcherPolicy,
      });
    });
    await act(async () => {
      await result.current.handleSave();
    });
    expect(api.plans.update).toHaveBeenCalledTimes(1);
    const payload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(payload.barrier_max_wait_seconds).toBe(900);
    // 未改 watcher：省略字段；本地草稿仍保留 CUSTOM。
    expect(payload.watcher_policy).toBeUndefined();
    expect(result.current.watcherPolicy).toMatchObject({
      paths: { CUSTOM: ['/legacy/path'], AEE: ['/data/aee'] },
      required_categories: ['CUSTOM', 'AEE'],
    });
  });

  it('切 AEE 后 CUSTOM required 保留；显式 [] 与省略/{}/区分', async () => {
    vi.mocked(api.plans.get).mockResolvedValue({
      ...basePlan,
      watcher_policy: {
        required_categories: ['CUSTOM', 'AEE'],
      } as Plan['watcher_policy'],
    });
    const { result } = await readyHook();
    act(() => {
      result.current.handlePlanSettingsChange({
        patrolIntervalSeconds: 120,
        timeoutSeconds: 3600,
        barrierTimeoutSeconds: 600,
        barrierMaxWaitSeconds: null,
        autoArchiveIntervalSeconds: null,
        watcherPolicy: {
          ...(result.current.watcherPolicy ?? {}),
          required_categories: ['CUSTOM'],
        },
      });
    });
    await act(async () => {
      await result.current.handleSave();
    });
    let payload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(payload.watcher_policy).toMatchObject({ required_categories: ['CUSTOM'] });

    vi.mocked(api.plans.update).mockClear();
    act(() => {
      result.current.handlePlanSettingsChange({
        patrolIntervalSeconds: 120,
        timeoutSeconds: 3600,
        barrierTimeoutSeconds: 600,
        barrierMaxWaitSeconds: null,
        autoArchiveIntervalSeconds: null,
        watcherPolicy: {
          ...(result.current.watcherPolicy ?? {}),
          required_categories: [],
        },
      });
    });
    await act(async () => {
      await result.current.handleSave();
    });
    payload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(payload.watcher_policy).toMatchObject({ required_categories: [] });
    expect(Array.isArray(payload.watcher_policy?.required_categories)).toBe(true);

    vi.mocked(api.plans.update).mockClear();
    act(() => {
      result.current.handlePlanSettingsChange({
        patrolIntervalSeconds: 120,
        timeoutSeconds: 3600,
        barrierTimeoutSeconds: 600,
        barrierMaxWaitSeconds: null,
        autoArchiveIntervalSeconds: null,
        watcherPolicy: {},
      });
    });
    await act(async () => {
      await result.current.handleSave();
    });
    payload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(payload.watcher_policy).toEqual({});
  });

  it('只改 Plan 设置时省略 steps，并发送 null/{} 与 expected_updated_at', async () => {
    const { result } = await readyHook();
    act(() => {
      result.current.handlePlanSettingsChange({
        patrolIntervalSeconds: result.current.patrolIntervalSeconds,
        timeoutSeconds: result.current.timeoutSeconds,
        barrierTimeoutSeconds: result.current.barrierTimeoutSeconds,
        barrierMaxWaitSeconds: 900,
        autoArchiveIntervalSeconds: null,
        watcherPolicy: {
          ...(result.current.watcherPolicy ?? {}),
          enabled: false,
        },
      });
    });
    expect(result.current.isDirty).toBe(true);

    await act(async () => {
      await result.current.handleSave();
    });

    expect(api.plans.update).toHaveBeenCalledTimes(1);
    const payload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(payload).toMatchObject({
      expected_updated_at: '2026-01-01T00:00:00Z',
      barrier_max_wait_seconds: 900,
      watcher_policy: expect.objectContaining({
        enabled: false,
        custom_keep: 'KEEP_ME',
        batch_interval_seconds: 5,
      }),
    });
    expect(payload).not.toHaveProperty('steps');
    expect(payload).not.toHaveProperty('patrol_interval_seconds');
  });

  it('清空 watcher 发送空对象；清空硬顶发送 null', async () => {
    vi.mocked(api.plans.get).mockResolvedValue({
      ...basePlan,
      barrier_max_wait_seconds: 1800,
    });
    const { result } = await readyHook();
    expect(result.current.barrierMaxWaitSeconds).toBe(1800);
    act(() => {
      result.current.handlePlanSettingsChange({
        patrolIntervalSeconds: 120,
        timeoutSeconds: 3600,
        barrierTimeoutSeconds: 600,
        barrierMaxWaitSeconds: null,
        autoArchiveIntervalSeconds: null,
        watcherPolicy: {},
      });
    });
    await act(async () => {
      await result.current.handleSave();
    });
    const payload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(payload.watcher_policy).toEqual({});
    expect(payload.barrier_max_wait_seconds).toBeNull();
  });

  it('改步骤时保留完整未改步骤 params/时序字段', async () => {
    const { result } = await readyHook();
    act(() => {
      result.current.setSelectedStepKey('step_init_1');
    });
    await waitFor(() => expect(result.current.selectedStep?.step_id).toBe('step_init_1'));
    act(() => {
      result.current.handleStepUpdate({
        ...result.current.selectedStep!,
        retry: 2,
      });
    });
    await act(async () => {
      await result.current.handleSave();
    });
    const payload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(payload.steps).toEqual([
      expect.objectContaining({
        step_key: 'step_init_1',
        retry: 2,
        params: { secret: 'RAW_FACT', nested: { token: 'KEEP' } },
        timeout_seconds: 30,
      }),
    ]);
  });

  it('409 冲突保留草稿并提示，不丢本地修改', async () => {
    vi.mocked(api.plans.update).mockRejectedValueOnce(
      new ApiError('CONFLICT', '版本冲突', {
        status: 409,
        details: { code: 'OPTIMISTIC_LOCK', message: '远端已更新' },
      }),
    );
    const { result } = await readyHook();
    act(() => {
      result.current.handlePlanSettingsChange({
        patrolIntervalSeconds: 120,
        timeoutSeconds: 3600,
        barrierTimeoutSeconds: 600,
        barrierMaxWaitSeconds: 1200,
        autoArchiveIntervalSeconds: null,
        watcherPolicy: result.current.watcherPolicy,
      });
    });
    await act(async () => {
      await result.current.handleSave();
    });
    expect(toast.error).toHaveBeenCalled();
    expect(result.current.barrierMaxWaitSeconds).toBe(1200);
    expect(result.current.isDirty).toBe(true);
  });

  it('草稿投影请求使用表单设置，而非冻结 basePlan', async () => {
    const { result } = await readyHook();
    act(() => {
      result.current.handlePlanSettingsChange({
        patrolIntervalSeconds: 120,
        timeoutSeconds: 3600,
        barrierTimeoutSeconds: 111,
        barrierMaxWaitSeconds: 222,
        autoArchiveIntervalSeconds: 333,
        watcherPolicy: { enabled: false },
      });
    });
    await waitFor(() =>
      expect(api.plans.draftParameterProjection).toHaveBeenCalledWith(
        expect.objectContaining({
          barrier_timeout_seconds: 111,
          barrier_max_wait_seconds: 222,
          auto_archive_interval_seconds: 333,
          watcher_policy: { enabled: false },
        }),
      ),
    );
  });

  it('反例 9：新建草稿切换 projectKey 发送对应 project_key，且丢弃乱序迟到的旧项目响应', async () => {
    let resolveProjA!: (val: unknown) => void;
    let resolveProjB!: (val: unknown) => void;
    let resolveCleared!: (val: unknown) => void;

    vi.mocked(api.plans.draftParameterProjection).mockImplementation((req) => {
      if (req.project_key === 'proj-a') {
        return new Promise((resolve) => { resolveProjA = resolve; }) as never;
      }
      if (req.project_key === 'proj-b') {
        return new Promise((resolve) => { resolveProjB = resolve; }) as never;
      }
      return new Promise((resolve) => { resolveCleared = resolve; }) as never;
    });

    const { result } = renderHook(() => usePlanEditForm(null), { wrapper });
    await waitFor(() => expect(result.current.planLoading).toBe(false));

    // 1) 选择项目 A（首个草稿态切换立即发出请求，暂不 resolve 模拟慢网络）
    act(() => {
      result.current.setProjectKey('proj-a');
    });
    await waitFor(() =>
      expect(api.plans.draftParameterProjection).toHaveBeenLastCalledWith(
        expect.objectContaining({ project_key: 'proj-a' }),
      ),
    );

    // 2) 在项目 A 响应尚未返回前切换到项目 B（超过 200ms 防抖发起请求）
    act(() => {
      result.current.setProjectKey('proj-b');
    });
    await waitFor(() =>
      expect(api.plans.draftParameterProjection).toHaveBeenLastCalledWith(
        expect.objectContaining({ project_key: 'proj-b' }),
      ),
    );

    // 3) 再清空项目
    act(() => {
      result.current.setProjectKey('');
    });
    await waitFor(() =>
      expect(api.plans.draftParameterProjection).toHaveBeenLastCalledWith(
        expect.objectContaining({ project_key: null }),
      ),
    );

    const makeProj = (authority: string, status: 'pending_devices' | 'skipped_unbound_plan') => ({
      layer: 'L1' as const,
      context: { read_at: '2026-11-30T00:00:00Z', authority },
      steps: [],
      plan_settings: [],
      watcher_policy: { note: '', items: [] },
      dispatch_decisions: [],
      project_log_profile: {
        status,
        project_key: status === 'pending_devices' ? authority : null,
        effective_profile: {},
        evaluated_device_ids: [],
        excluded_serial_conflict_device_ids: [],
      },
      safe_debug: { steps: [], plan_settings: {}, watcher_policy: {} },
    });

    // 最新清空态先返回 → 生效
    await act(async () => {
      resolveCleared(makeProj('unbound', 'skipped_unbound_plan'));
    });
    await waitFor(() => expect(result.current.projection?.context.authority).toBe('unbound'));

    // 过期请求 proj-a 与 proj-b 迟到返回 → 必须丢弃，不得覆盖当前空项目选择
    await act(async () => {
      resolveProjB(makeProj('proj-b', 'pending_devices'));
      resolveProjA(makeProj('proj-a', 'pending_devices'));
    });
    expect(result.current.projectKey).toBe('');
    expect(result.current.projection?.context.authority).toBe('unbound');
    expect(result.current.projection?.project_log_profile?.status).toBe('skipped_unbound_plan');
  });

  it('B19 W2-U3: 一键补齐标准前置仅更新草稿（零写库），确认保存后经 PUT 显式落库', async () => {
    vi.mocked(api.plans.listSpecialties).mockResolvedValue([
      {
        key: 'monkey',
        display_name: 'MONKEY',
        sort_order: 3,
        contract: {
          offline_expected: false,
          default_abnormal_offline_seconds: 1800,
          requires_standard_presteps: true,
          default_template: 'monkey',
          standard_presteps: [
            {
              stage: 'init',
              script_name: 'check_device',
              recommended_min_version: '1.0.2',
              default_timeout_seconds: 180,
              default_retry: 1,
              default_params: {},
            },
            {
              stage: 'init',
              script_name: 'sync_device_time',
              recommended_min_version: '1.0.1',
              default_timeout_seconds: 60,
              default_retry: 1,
              default_params: { timezone: 'Asia/Shanghai' },
            },
          ],
        },
      },
    ]);
    const monkeyPlan: Plan = {
      ...basePlan,
      specialty_key: 'monkey',
      contract_warnings: [
        {
          code: 'missing_standard_prestep',
          severity: 'warning',
          script_name: 'sync_device_time',
          stage: 'init',
          recommended_min_version: '1.0.1',
          message: '缺少 sync_device_time',
        },
      ],
    };
    vi.mocked(api.plans.get).mockResolvedValue(monkeyPlan);
    vi.mocked(api.plans.syncStandardPrestepsDraft).mockResolvedValue({
      specialty_key: 'monkey',
      applied: true,
      changed: true,
      steps: [
        {
          step_key: 'step_init_1',
          script_name: 'check_device',
          script_version: '1.0.2',
          stage: 'init',
          sort_order: 0,
          timeout_seconds: 30,
          stall_seconds: null,
          params: { secret: 'RAW_FACT', nested: { token: 'KEEP' } },
          retry: 0,
          enabled: true,
        },
        {
          step_key: 'sync_device_time',
          script_name: 'sync_device_time',
          script_version: '1.0.1',
          stage: 'init',
          sort_order: 1,
          timeout_seconds: 60,
          stall_seconds: null,
          params: { timezone: 'Asia/Shanghai' },
          retry: 1,
          enabled: true,
        },
      ],
      changes: [
        {
          action: 'added',
          script_name: 'sync_device_time',
          step_key: 'sync_device_time',
          from_version: null,
          to_version: '1.0.1',
          reason: '补齐缺失的标准前置步骤 sync_device_time@1.0.1',
        },
      ],
      contract_warnings: [],
    });
    vi.mocked(api.plans.update).mockResolvedValue({
      ...monkeyPlan,
      contract_warnings: [],
      updated_at: '2026-01-01T02:00:00Z',
    });

    const { result } = await readyHook();
    expect(result.current.contractWarnings).toHaveLength(1);
    expect(result.current.isDirty).toBe(false);

    await act(async () => {
      await result.current.handleSyncStandardPresteps();
    });

    expect(api.plans.syncStandardPrestepsDraft).toHaveBeenCalledTimes(1);
    expect(api.plans.update).not.toHaveBeenCalled();
    expect(api.plans.create).not.toHaveBeenCalled();
    expect(result.current.isDirty).toBe(true);
    expect(result.current.contractWarnings).toEqual([]);
    expect(result.current.lastPrestepSyncChanges).toHaveLength(1);
    expect(result.current.lifecycle.lifecycle.init.map((s) => s.step_id)).toEqual([
      'step_init_1',
      'sync_device_time',
    ]);

    await act(async () => {
      await result.current.handleSave();
    });

    expect(api.plans.update).toHaveBeenCalledTimes(1);
    const putPayload = vi.mocked(api.plans.update).mock.calls[0][1];
    expect(putPayload.steps?.map((s) => `${s.script_name}@${s.script_version}`)).toEqual([
      'check_device@1.0.2',
      'sync_device_time@1.0.1',
    ]);
    expect(putPayload.steps?.[0].params).toEqual({ secret: 'RAW_FACT', nested: { token: 'KEEP' } });
    expect(putPayload.steps?.[1].params).toEqual({ timezone: 'Asia/Shanghai' });
  });

  it('B19 W2-U3: 新建页 URL ?specialty=&project= 自动预填专项与项目归属', async () => {
    function prefilledWrapper({ children }: { children: ReactNode }) {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
      });
      return createElement(
        MemoryRouter,
        { initialEntries: ['/orchestration/plans/new?specialty=monkey&project=P525'] },
        createElement(QueryClientProvider, { client }, children),
      );
    }

    const { result } = renderHook(() => usePlanEditForm(null), { wrapper: prefilledWrapper });
    await waitFor(() => expect(result.current.specialtyKey).toBe('monkey'));
    expect(result.current.projectKey).toBe('P525');
  });

  it('B19 W2-U3 (R1-B1): 补齐请求在途时编辑步骤/参数或删除核心步骤，迟到响应不得覆盖最新草稿', async () => {
    const monkeyPlan: Plan = {
      ...basePlan,
      specialty_key: 'monkey',
      steps: [
        ...basePlan.steps!,
        {
          id: 2,
          step_key: 'aee_prepare',
          script_name: 'aee_prepare',
          script_version: '1.0.0',
          stage: 'init',
          sort_order: 1,
          timeout_seconds: 60,
          retry: 0,
          enabled: true,
          params: { mode: 'initial' },
        },
      ],
    };
    vi.mocked(api.plans.get).mockResolvedValue(monkeyPlan);

    let resolveSync!: (value: Awaited<ReturnType<typeof api.plans.syncStandardPrestepsDraft>>) => void;
    vi.mocked(api.plans.syncStandardPrestepsDraft).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSync = resolve;
        }),
    );

    const { result } = await readyHook();
    expect(result.current.lifecycle.lifecycle.init.map((s) => s.step_id)).toEqual([
      'step_init_1',
      'aee_prepare',
    ]);

    let pendingSync: Promise<void>;
    act(() => {
      pendingSync = result.current.handleSyncStandardPresteps();
    });
    expect(result.current.syncingPresteps).toBe(true);

    // 模拟用户在补齐响应返回前删除核心步骤 aee_prepare、修改参数并新增自定义步骤
    act(() => {
      result.current.setLifecycle({
        lifecycle: {
          ...result.current.lifecycle.lifecycle,
          init: [
            {
              ...result.current.lifecycle.lifecycle.init[0],
              params: { secret: 'USER_EDITED' },
            },
            {
              step_id: 'custom_user_step',
              action: 'script:custom_step',
              version: '1.0.0',
              timeout_seconds: 90,
              retry: 0,
              enabled: true,
              params: { flag: true },
            },
          ],
        },
      });
    });

    // 迟到响应携带旧基准（含已删除的 aee_prepare 与旧参数）返回
    await act(async () => {
      resolveSync({
        specialty_key: 'monkey',
        applied: true,
        changed: true,
        steps: [
          {
            step_key: 'step_init_1',
            script_name: 'check_device',
            script_version: '1.0.2',
            stage: 'init',
            sort_order: 0,
            timeout_seconds: 30,
            stall_seconds: null,
            params: { secret: 'RAW_FACT' },
            retry: 0,
            enabled: true,
          },
          {
            step_key: 'log_prepare',
            script_name: 'log_prepare',
            script_version: '1.2.0',
            stage: 'init',
            sort_order: 1,
            timeout_seconds: 120,
            stall_seconds: null,
            params: {},
            retry: 1,
            enabled: true,
          },
          {
            step_key: 'aee_prepare',
            script_name: 'aee_prepare',
            script_version: '1.0.0',
            stage: 'init',
            sort_order: 2,
            timeout_seconds: 60,
            stall_seconds: null,
            params: { mode: 'initial' },
            retry: 0,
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
            reason: '补齐缺失的标准前置步骤',
          },
        ],
        contract_warnings: [],
      });
      await pendingSync!;
    });

    // 迟到响应必须被忽略：新增步骤与新参数保留，已删除的 aee_prepare 与迟到 log_prepare 均不得回填
    expect(result.current.lifecycle.lifecycle.init.map((s) => s.step_id)).toEqual([
      'step_init_1',
      'custom_user_step',
    ]);
    expect(result.current.lifecycle.lifecycle.init[0].params).toEqual({ secret: 'USER_EDITED' });
    expect(result.current.lastPrestepSyncChanges).toBeNull();
    expect(result.current.syncingPresteps).toBe(false);
  });

  it('B19 W2-U3 (R1-B1): 补齐请求在途时切换专项至 flash，旧 monkey 迟到响应不得回填 log_prepare', async () => {
    vi.mocked(api.plans.get).mockResolvedValue({
      ...basePlan,
      specialty_key: 'monkey',
    });

    let resolveMonkeySync!: (
      value: Awaited<ReturnType<typeof api.plans.syncStandardPrestepsDraft>>,
    ) => void;
    vi.mocked(api.plans.syncStandardPrestepsDraft).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveMonkeySync = resolve;
        }),
    );

    const { result } = await readyHook();
    expect(result.current.specialtyKey).toBe('monkey');

    let pendingSync: Promise<void>;
    act(() => {
      pendingSync = result.current.handleSyncStandardPresteps();
    });
    expect(result.current.syncingPresteps).toBe(true);

    // 切换专项到 flash，在途状态立即解除且标记旧请求过期
    act(() => {
      result.current.setSpecialtyKey('flash');
    });
    expect(result.current.specialtyKey).toBe('flash');
    expect(result.current.syncingPresteps).toBe(false);

    await act(async () => {
      resolveMonkeySync({
        specialty_key: 'monkey',
        applied: true,
        changed: true,
        steps: [
          {
            step_key: 'step_init_1',
            script_name: 'check_device',
            script_version: '1.0.2',
            stage: 'init',
            sort_order: 0,
            timeout_seconds: 30,
            stall_seconds: null,
            params: { secret: 'RAW_FACT', nested: { token: 'KEEP' } },
            retry: 0,
            enabled: true,
          },
          {
            step_key: 'log_prepare',
            script_name: 'log_prepare',
            script_version: '1.2.0',
            stage: 'init',
            sort_order: 1,
            timeout_seconds: 120,
            stall_seconds: null,
            params: {},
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
            reason: '补齐缺失的标准前置步骤',
          },
        ],
        contract_warnings: [],
      });
      await pendingSync!;
    });

    expect(result.current.specialtyKey).toBe('flash');
    expect(result.current.lifecycle.lifecycle.init.map((s) => s.step_id)).toEqual(['step_init_1']);
    expect(result.current.lastPrestepSyncChanges).toBeNull();
  });
});
