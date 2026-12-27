import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/utils/api/client';
import { v2Keys } from '@/utils/api/queryKeys';
import { V2DeliveryWorkbench, type V2DeliveryWorkbenchProps } from './V2DeliveryWorkbench';

const mocks = vi.hoisted(() => ({
  projection: vi.fn(),
  listFreezePackages: vi.fn(),
  createFreezePackage: vi.fn(),
  getFreezePackage: vi.fn(),
  listExports: vi.fn(),
  cancelExport: vi.fn(),
  requestExport: vi.fn(),
  freezeFileUrl: vi.fn(
    (packageId: string, artifactKind: string, opts?: { slice_key?: string | null }) =>
      `mock-download:${packageId}:${artifactKind}:${opts?.slice_key ?? ''}`,
  ),
  realtime: vi.fn(),
  wsEnabled: true,
  authRole: 'admin',
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    delivery: {
      projection: (...args: unknown[]) => mocks.projection(...args),
      listFreezePackages: (...args: unknown[]) => mocks.listFreezePackages(...args),
      createFreezePackage: (...args: unknown[]) => mocks.createFreezePackage(...args),
      getFreezePackage: (...args: unknown[]) => mocks.getFreezePackage(...args),
      listExports: (...args: unknown[]) => mocks.listExports(...args),
      cancelExport: (...args: unknown[]) => mocks.cancelExport(...args),
      requestExport: (...args: unknown[]) => mocks.requestExport(...args),
      freezePackageFileUrl: (...args: unknown[]) =>
        mocks.freezeFileUrl(
          args[0] as string,
          args[1] as string,
          args[2] as { slice_key?: string | null } | undefined,
        ),
    },
  },
}));

vi.mock('@/hooks/useRealtimeV2', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useRealtimeV2')>();
  return {
    ...actual,
    isV2WsEnabled: () => mocks.wsEnabled,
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

vi.mock('@/hooks/useAuthSession', () => ({
  useAuthSession: () => ({ data: { role: mocks.authRole } }),
}));

const ROOT_ID = 100;
const PACKAGE_ID = 'dlv_pkg_1';
const MANIFEST_SHA =
  'fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210';

function makeProjection(overrides: Record<string, unknown> = {}) {
  return {
    root_plan_run_id: ROOT_ID,
    plan_run_ids: [ROOT_ID, 101],
    execution_engine: 'v2',
    execution_state: 'SETTLED',
    log_convergence_state: 'CONVERGED',
    delivery_state: 'READY',
    requires_gap_confirmation: false,
    generated_at: '2026-12-22T01:00:00Z',
    execution: {
      runs_total: 2,
      runs_terminal: 2,
      jobs_total: 4,
      jobs_terminal: 4,
      jobs_active: 0,
      runs: [],
      active_job_ids: [],
      pending_effects_run_ids: [],
    },
    log_convergence: {
      build_version_missing_occurrence_count: 0,
      expected_hosts: ['h1', 'h2'],
      hosts_with_log_state: ['h1', 'h2'],
      missing_hosts: [],
      issue_groups_total: 2,
      jobs_total: 4,
      jobs_with_stream_state: 4,
      occurrence_count: 7,
      representative_groups_missing: 0,
      representative_groups_pending: 0,
      representative_groups_verified: 2,
      stream_converged_jobs: 4,
      slices: [
        {
          platform: 'mtk',
          build_version: 'V1.2.3',
          build_version_missing: false,
          device_count: 2,
          issue_count: 2,
          occurrence_count: 7,
        },
      ],
    },
    gaps: [],
    latest_package: null,
    ...overrides,
  };
}

function makePackage(overrides: Record<string, unknown> = {}) {
  return {
    package_id: PACKAGE_ID,
    root_plan_run_id: ROOT_ID,
    plan_run_ids: [ROOT_ID, 101],
    schema: 'stp.v2_delivery_manifest',
    schema_version: '1.0',
    manifest_sha256: MANIFEST_SHA,
    status: 'PENDING_EXPORT',
    delivery_state: 'PENDING_EXPORT',
    execution_state: 'SETTLED',
    log_convergence_state: 'CONVERGED',
    confirm_known_gaps: false,
    created_by: 'tester',
    created_at: '2026-12-22T01:10:00Z',
    exported_at: null,
    gaps: [],
    slices: [
      {
        slice_key: 'mtk__V1.2.3',
        platform: 'mtk',
        build_version: 'V1.2.3',
        build_slug: 'V1.2.3',
        build_version_missing: false,
        issue_count: 2,
        device_count: 2,
        occurrence_count: 7,
        risk_distribution: { S: 1, A: 1 },
        baseline_distribution: { current: 2 },
        issues: [],
        artifacts: {
          preview_xls: {
            filename: 'preview_Result.xls',
            rel_path: 'builds/mtk__V1.2.3/preview_Result.xls',
            sha256: 'aaaa',
            size_bytes: 100,
          },
          review_workbook: {
            filename: 'review_workbook.xls',
            rel_path: 'builds/mtk__V1.2.3/review_workbook.xls',
            sha256: 'bbbb',
            size_bytes: 200,
          },
        },
      },
    ],
    ...overrides,
  };
}

function makePackageListItem(overrides: Record<string, unknown> = {}) {
  return {
    package_id: PACKAGE_ID,
    root_plan_run_id: ROOT_ID,
    manifest_sha256: MANIFEST_SHA,
    status: 'PENDING_EXPORT',
    execution_state: 'SETTLED',
    log_convergence_state: 'CONVERGED',
    confirm_known_gaps: false,
    created_by: 'tester',
    created_at: '2026-12-22T01:10:00Z',
    exported_at: null,
    gap_count: 0,
    issue_count_total: 2,
    slice_count: 1,
    plan_run_ids: [ROOT_ID, 101],
    slices: [],
    ...overrides,
  };
}

function makeExport(overrides: Record<string, unknown> = {}) {
  return {
    export_id: 'exp_1',
    package_id: PACKAGE_ID,
    root_plan_run_id: ROOT_ID,
    manifest_sha256: MANIFEST_SHA,
    target_folder_name: 'Target_Folder_01',
    merge_strategy: 'create_new',
    vendor_path_prefix: '',
    attempt: 1,
    status: 'PENDING',
    created_at: '2026-12-22T01:20:00Z',
    started_at: null,
    completed_at: null,
    claim_expires_at: null,
    exporter_host_id: null,
    requested_by: 'tester',
    error_code: null,
    error_detail: null,
    receipt: null,
    ...overrides,
  };
}

function arrangePendingPackage(overrides: {
  projection?: Record<string, unknown>;
  pkg?: Record<string, unknown>;
  exports?: Array<Record<string, unknown>>;
} = {}) {
  const summary = makePackageListItem();
  const pkg = makePackage(overrides.pkg ?? {});
  mocks.projection.mockResolvedValue(
    makeProjection({
      delivery_state: 'PENDING_EXPORT',
      latest_package: summary,
      ...(overrides.projection ?? {}),
    }),
  );
  mocks.listFreezePackages.mockResolvedValue([summary]);
  mocks.getFreezePackage.mockResolvedValue(pkg);
  mocks.listExports.mockResolvedValue(overrides.exports ?? []);
  return { summary, pkg };
}

function renderWorkbench(props: Partial<V2DeliveryWorkbenchProps> = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 0 }, mutations: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries');
  const view = render(
    <QueryClientProvider client={queryClient}>
      <V2DeliveryWorkbench runId={200} {...props} />
    </QueryClientProvider>,
  );
  return { ...view, queryClient, invalidateSpy };
}

describe('V2DeliveryWorkbench', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.projection.mockReset();
    mocks.listFreezePackages.mockReset();
    mocks.createFreezePackage.mockReset();
    mocks.getFreezePackage.mockReset();
    mocks.listExports.mockReset();
    mocks.cancelExport.mockReset();
    mocks.requestExport.mockReset();
    mocks.freezeFileUrl.mockClear();
    mocks.realtime.mockReset();
    mocks.wsEnabled = true;
    mocks.authRole = 'admin';
    mocks.projection.mockResolvedValue(makeProjection());
    mocks.listFreezePackages.mockResolvedValue([]);
    mocks.getFreezePackage.mockResolvedValue(makePackage());
    mocks.listExports.mockResolvedValue([]);
    mocks.createFreezePackage.mockResolvedValue(makePackage());
    mocks.cancelExport.mockResolvedValue(
      makeExport({ status: 'FAILED', error_code: 'cancelled_by_operator' }),
    );
  });

  it('renders 3D projection states, slice summary, all gaps and root-tree realtime room', async () => {
    mocks.projection.mockResolvedValue(
      makeProjection({
        execution_engine: 'mixed',
        execution_state: 'RUNNING',
        log_convergence_state: 'CONVERGED_WITH_GAPS',
        delivery_state: 'NOT_READY',
        requires_gap_confirmation: true,
        gaps: [
          { scope: 'execution', code: 'active_jobs', detail: '仍有 1 个活跃作业' },
          { scope: 'log', code: 'missing_host_logs', detail: '主机 h3 无日志状态' },
        ],
      }),
    );

    renderWorkbench();

    expect(await screen.findByTestId('v2-delivery-workbench')).toBeInTheDocument();
    expect(mocks.projection).toHaveBeenCalledWith(200);
    expect(mocks.listFreezePackages).toHaveBeenCalledWith({
      root_plan_run_id: ROOT_ID,
      limit: 20,
    });
    expect(mocks.getFreezePackage).not.toHaveBeenCalled();
    expect(mocks.listExports).not.toHaveBeenCalled();

    expect(screen.getByTestId('v2-delivery-execution-state').textContent).toContain('执行中');
    expect(screen.getByTestId('v2-delivery-execution-state').textContent).toContain('RUNNING');
    expect(screen.getByTestId('v2-delivery-log-convergence-state').textContent).toContain(
      'CONVERGED_WITH_GAPS',
    );
    expect(screen.getByTestId('v2-delivery-delivery-state').textContent).toContain('NOT_READY');
    expect(screen.getByTestId('v2-delivery-slice-mtk-V1.2.3').textContent).toContain('mtk');
    expect(screen.getByTestId('v2-delivery-slice-mtk-V1.2.3').textContent).toContain('V1.2.3');
    expect(screen.getByTestId('v2-delivery-gap-0').textContent).toContain('active_jobs');
    expect(screen.getByTestId('v2-delivery-gap-0').textContent).toContain('仍有 1 个活跃作业');
    expect(screen.getByTestId('v2-delivery-gap-1').textContent).toContain('missing_host_logs');
    expect(screen.getByTestId('v2-delivery-gap-gate')).toBeInTheDocument();

    // 实时订阅：使用 projection.root_plan_run_id（100），不误用请求子 Run ID（200），
    // 且不按 isTerminal 门控（delivery_state !== EXPORTED 即启用）。
    expect(
      mocks.realtime.mock.calls.some(
        ([room, options]) => room === 'plan_run:100' && options?.enabled === true,
      ),
    ).toBe(true);
    expect(
      mocks.realtime.mock.calls.some(
        ([room, options]) => room === 'plan_run:200' && options?.enabled === true,
      ),
    ).toBe(false);

    const createBtn = screen.getByTestId('v2-delivery-create-freeze-btn');
    expect(createBtn).toBeDisabled();
    fireEvent.click(screen.getByTestId('v2-delivery-confirm-gaps'));
    expect(createBtn).toBeEnabled();
  });

  it('requires explicit confirm_known_gaps, sends root_plan_run_id and guards against reentry', async () => {
    const created = makePackage({ package_id: 'dlv_new_1' });
    let resolveCreate: ((value: unknown) => void) | null = null;
    mocks.createFreezePackage.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveCreate = resolve;
        }),
    );
    mocks.getFreezePackage.mockResolvedValue(created);
    mocks.listFreezePackages.mockResolvedValue([]);
    mocks.projection.mockResolvedValue(
      makeProjection({
        requires_gap_confirmation: true,
        gaps: [{ scope: 'log', code: 'pending_representative', detail: '代表未验证' }],
      }),
    );

    const { queryClient, invalidateSpy } = renderWorkbench();
    expect(await screen.findByTestId('v2-delivery-gap-gate')).toBeInTheDocument();

    const createBtn = screen.getByTestId('v2-delivery-create-freeze-btn');
    expect(createBtn).toBeDisabled();
    fireEvent.click(createBtn);
    expect(mocks.createFreezePackage).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('v2-delivery-confirm-gaps'));
    expect(createBtn).toBeEnabled();
    fireEvent.click(createBtn);

    await waitFor(() => expect(mocks.createFreezePackage).toHaveBeenCalledTimes(1));
    expect(mocks.createFreezePackage).toHaveBeenCalledWith({
      confirm_known_gaps: true,
      root_plan_run_id: ROOT_ID,
    });
    expect(createBtn).toBeDisabled();
    expect(createBtn).toHaveTextContent('正在冻结…');
    fireEvent.click(createBtn);
    expect(mocks.createFreezePackage).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveCreate?.(created);
      await Promise.resolve();
    });
    await waitFor(() =>
      expect(queryClient.getQueryData(v2Keys.freezePackage('dlv_new_1'))).toEqual(created),
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryProjection(ROOT_ID),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: v2Keys.freezePackagesAll() });
    await waitFor(() => expect(screen.getByTestId('v2-delivery-package-detail')).toBeInTheDocument());
  });

  it('shows inline error when freeze package creation is rejected', async () => {
    mocks.projection.mockResolvedValue(
      makeProjection({ requires_gap_confirmation: true }),
    );
    mocks.createFreezePackage.mockRejectedValueOnce(
      new ApiError('delivery_freeze_requires_gap_confirmation', '必须显式确认已知缺口', {
        status: 409,
        details: {
          code: 'delivery_freeze_requires_gap_confirmation',
          message: '必须显式确认已知缺口',
        },
      }),
    );

    renderWorkbench();
    await screen.findByTestId('v2-delivery-gap-gate');
    fireEvent.click(screen.getByTestId('v2-delivery-confirm-gaps'));
    fireEvent.click(screen.getByTestId('v2-delivery-create-freeze-btn'));

    const errorBox = await screen.findByTestId('v2-delivery-create-error');
    expect(errorBox.textContent).toContain('HTTP 409');
    expect(errorBox.textContent).toContain('delivery_freeze_requires_gap_confirmation');
    expect(errorBox.textContent).toContain('必须显式确认已知缺口');
  });

  it('marks PENDING_EXPORT with warning banner and wires whitelist downloads through freezePackageFileUrl', async () => {
    arrangePendingPackage();

    renderWorkbench();

    const banner = await screen.findByTestId('v2-delivery-package-status-pending');
    expect(banner.textContent).toContain('待导出（Path 尚未校验可达，不可直接送去提单）');
    expect(banner.textContent).toContain('PENDING_EXPORT');
    expect(banner.className).toContain('border-warning');
    expect(banner.textContent).not.toContain('终稿已发布');

    const previewLink = screen.getByTestId('v2-delivery-download-preview-mtk__V1.2.3');
    const reviewLink = screen.getByTestId('v2-delivery-download-review-mtk__V1.2.3');
    expect(mocks.freezeFileUrl).toHaveBeenCalledWith(PACKAGE_ID, 'preview_xls', {
      slice_key: 'mtk__V1.2.3',
    });
    expect(mocks.freezeFileUrl).toHaveBeenCalledWith(PACKAGE_ID, 'review_workbook', {
      slice_key: 'mtk__V1.2.3',
    });
    expect(previewLink).toHaveAttribute(
      'href',
      `mock-download:${PACKAGE_ID}:preview_xls:mtk__V1.2.3`,
    );
    expect(reviewLink).toHaveAttribute(
      'href',
      `mock-download:${PACKAGE_ID}:review_workbook:mtk__V1.2.3`,
    );
    expect(previewLink.textContent).toContain('15 列预览 .xls');
    expect(reviewLink.textContent).toContain('5 页签复核工作簿');
    expect(screen.getByTestId('v2-delivery-package-detail').textContent).toContain(MANIFEST_SHA);
    expect(screen.getByTestId('v2-delivery-open-export-btn')).toBeEnabled();
  });

  it('disables duplicate export when package is EXPORTED and shows final receipt summary', async () => {
    const summary = makePackageListItem({ status: 'EXPORTED', exported_at: '2026-12-22T02:00:00Z' });
    mocks.projection.mockResolvedValue(
      makeProjection({
        delivery_state: 'EXPORTED',
        latest_package: summary,
      }),
    );
    mocks.listFreezePackages.mockResolvedValue([summary]);
    mocks.getFreezePackage.mockResolvedValue(
      makePackage({
        status: 'EXPORTED',
        delivery_state: 'EXPORTED',
        exported_at: '2026-12-22T02:00:00Z',
      }),
    );
    mocks.listExports.mockResolvedValue([
      makeExport({
        export_id: 'exp_done',
        status: 'SUCCEEDED',
        target_folder_name: 'Final_Folder',
        merge_strategy: 'merge_existing',
        vendor_path_prefix: '/vendor/root',
        completed_at: '2026-12-22T02:00:00Z',
        receipt: { verified_slices: 1, export_root: '/mnt/share' },
      }),
    ]);

    renderWorkbench();

    const exported = await screen.findByTestId('v2-delivery-exported-receipt');
    expect(exported.className).toContain('border-success');
    expect(exported.textContent).toContain('EXPORTED');
    expect(exported.textContent).toContain('exp_done');
    expect(exported.textContent).toContain('Final_Folder');
    expect(exported.textContent).toContain('verified_slices=1');
    expect(exported.textContent).toContain('export_root=/mnt/share');
    expect(screen.getByTestId('v2-delivery-package-status-exported')).toBeInTheDocument();

    const exportBtn = screen.getByTestId('v2-delivery-open-export-btn');
    expect(exportBtn).toBeDisabled();
    expect(exportBtn).toHaveTextContent('已导出（EXPORTED）');

    await waitFor(() => expect(screen.getByTestId('v2-export-row-exp_done')).toBeInTheDocument());
    expect(
      mocks.realtime.mock.calls.some(
        ([room, options]) => room === 'plan_run:100' && options?.enabled === true,
      ),
    ).toBe(false);
  });

  it('keeps realtime subscription active after EXPORTED while a PENDING/RUNNING export exists', async () => {
    const summary = makePackageListItem({ status: 'EXPORTED' });
    mocks.projection.mockResolvedValue(
      makeProjection({ delivery_state: 'EXPORTED', latest_package: summary }),
    );
    mocks.listFreezePackages.mockResolvedValue([summary]);
    mocks.getFreezePackage.mockResolvedValue(
      makePackage({ status: 'EXPORTED', delivery_state: 'EXPORTED' }),
    );
    mocks.listExports.mockResolvedValue([
      makeExport({ export_id: 'exp_live', status: 'RUNNING', claim_expires_at: '2099-01-01T00:00:00Z' }),
    ]);

    renderWorkbench();

    await waitFor(() =>
      expect(screen.getByTestId('v2-export-status-exp_live').textContent).toContain('RUNNING'),
    );
    expect(
      mocks.realtime.mock.calls.some(
        ([room, options]) => room === 'plan_run:100' && options?.enabled === true,
      ),
    ).toBe(true);
  });

  it('renders export history statuses, identifies cancelled_by_operator, and keeps re-export available', async () => {
    arrangePendingPackage({
      exports: [
        makeExport({ export_id: 'exp_pending', status: 'PENDING' }),
        makeExport({
          export_id: 'exp_running',
          status: 'RUNNING',
          claim_expires_at: '2020-01-01T00:00:00Z',
        }),
        makeExport({ export_id: 'exp_ok', status: 'SUCCEEDED' }),
        makeExport({
          export_id: 'exp_failed',
          status: 'FAILED',
          error_code: 'storage_unreachable',
          error_detail: 'write failed',
        }),
        makeExport({
          export_id: 'exp_cancelled',
          status: 'FAILED',
          error_code: 'cancelled_by_operator',
          error_detail: 'export cancelled by operator',
        }),
      ],
    });

    renderWorkbench();

    expect(await screen.findByTestId('v2-export-status-exp_pending')).toHaveTextContent(
      'PENDING（排队中）',
    );
    expect(screen.getByTestId('v2-export-status-exp_running')).toHaveTextContent(
      'RUNNING（运行中）',
    );
    expect(screen.getByTestId('v2-export-status-exp_ok')).toHaveTextContent('SUCCEEDED（成功）');
    expect(screen.getByTestId('v2-export-status-exp_failed')).toHaveTextContent('FAILED（失败）');
    const cancelled = screen.getByTestId('v2-export-status-exp_cancelled');
    expect(cancelled).toHaveTextContent('已取消（cancelled_by_operator）');

    expect(screen.getByTestId('v2-export-cancel-exp_pending')).toBeInTheDocument();
    expect(screen.getByTestId('v2-export-cancel-exp_running')).toBeInTheDocument();
    expect(screen.queryByTestId('v2-export-cancel-exp_ok')).not.toBeInTheDocument();
    expect(screen.queryByTestId('v2-export-cancel-exp_failed')).not.toBeInTheDocument();
    expect(screen.queryByTestId('v2-export-cancel-exp_cancelled')).not.toBeInTheDocument();

    // 冻结包仍为 PENDING_EXPORT：允许重新发起导出；弹窗自动绑定只读 manifest_sha256。
    const exportBtn = screen.getByTestId('v2-delivery-open-export-btn');
    expect(exportBtn).toBeEnabled();
    fireEvent.click(exportBtn);
    expect(await screen.findByTestId('v2-delivery-export-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('v2-delivery-export-manifest-sha256')).toHaveValue(MANIFEST_SHA);
  });

  it('cancel escape hatch confirms PENDING export via AlertDialog, blocks pending close and invalidates caches', async () => {
    arrangePendingPackage({
      exports: [makeExport({ export_id: 'exp_pending', status: 'PENDING' })],
    });
    let resolveCancel: ((value: unknown) => void) | null = null;
    mocks.cancelExport.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveCancel = resolve;
        }),
    );

    const { invalidateSpy } = renderWorkbench();
    fireEvent.click(await screen.findByTestId('v2-export-cancel-exp_pending'));

    expect(await screen.findByTestId('v2-delivery-cancel-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('v2-delivery-cancel-dialog').textContent).toContain(
      'cancelled_by_operator',
    );
    expect(screen.getByTestId('v2-delivery-cancel-dialog').textContent).toContain(
      'PENDING_EXPORT',
    );
    expect(mocks.cancelExport).not.toHaveBeenCalled();

    fireEvent.change(screen.getByTestId('v2-delivery-cancel-reason'), {
      target: { value: '导出僵死回收' },
    });
    fireEvent.click(screen.getByTestId('v2-delivery-cancel-confirm'));

    await waitFor(() =>
      expect(mocks.cancelExport).toHaveBeenCalledWith('exp_pending', {
        force: false,
        reason: '导出僵死回收',
      }),
    );
    const confirm = screen.getByTestId('v2-delivery-cancel-confirm');
    const dismiss = screen.getByTestId('v2-delivery-cancel-dismiss');
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveTextContent('取消中…');
    expect(dismiss).toBeDisabled();

    fireEvent.keyDown(document, { key: 'Escape', code: 'Escape' });
    fireEvent.keyDown(screen.getByTestId('v2-delivery-cancel-dialog'), {
      key: 'Escape',
      code: 'Escape',
    });
    fireEvent.click(dismiss);
    fireEvent.click(confirm);
    expect(screen.getByTestId('v2-delivery-cancel-dialog')).toBeInTheDocument();
    expect(mocks.cancelExport).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveCancel?.(makeExport({ status: 'FAILED', error_code: 'cancelled_by_operator' }));
      await Promise.resolve();
    });
    await waitFor(() =>
      expect(screen.queryByTestId('v2-delivery-cancel-dialog')).not.toBeInTheDocument(),
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryExports(PACKAGE_ID),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.freezePackage(PACKAGE_ID),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: v2Keys.deliveryProjection(ROOT_ID),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: v2Keys.freezePackagesAll() });
  });

  it('supports admin force cancel for non-expired RUNNING and expired RUNNING without force', async () => {
    mocks.authRole = 'admin';
    arrangePendingPackage({
      exports: [
        makeExport({
          export_id: 'exp_stale',
          status: 'RUNNING',
          claim_expires_at: '2020-01-01T00:00:00Z',
        }),
        makeExport({
          export_id: 'exp_active',
          status: 'RUNNING',
          claim_expires_at: '2099-01-01T00:00:00Z',
        }),
      ],
    });

    renderWorkbench();

    fireEvent.click(await screen.findByTestId('v2-export-cancel-exp_stale'));
    expect(await screen.findByTestId('v2-delivery-cancel-force')).not.toBeChecked();
    fireEvent.click(screen.getByTestId('v2-delivery-cancel-confirm'));
    await waitFor(() =>
      expect(mocks.cancelExport).toHaveBeenCalledWith('exp_stale', {
        force: false,
        reason: null,
      }),
    );
    await waitFor(() =>
      expect(screen.queryByTestId('v2-delivery-cancel-dialog')).not.toBeInTheDocument(),
    );

    fireEvent.click(screen.getByTestId('v2-export-cancel-exp_active'));
    expect(await screen.findByTestId('v2-delivery-cancel-force')).toBeChecked();
    fireEvent.click(screen.getByTestId('v2-delivery-cancel-confirm'));
    await waitFor(() =>
      expect(mocks.cancelExport).toHaveBeenCalledWith('exp_active', {
        force: true,
        reason: null,
      }),
    );
  });

  it('hides cancel action for actively claimed RUNNING when non-admin while keeping stale cancellation', async () => {
    mocks.authRole = 'user';
    arrangePendingPackage({
      exports: [
        makeExport({
          export_id: 'exp_stale',
          status: 'RUNNING',
          claim_expires_at: '2020-01-01T00:00:00Z',
        }),
        makeExport({
          export_id: 'exp_active',
          status: 'RUNNING',
          claim_expires_at: '2099-01-01T00:00:00Z',
        }),
      ],
    });

    renderWorkbench();

    expect(await screen.findByTestId('v2-export-cancel-exp_stale')).toBeInTheDocument();
    expect(screen.queryByTestId('v2-export-cancel-exp_active')).not.toBeInTheDocument();
  });

  it('gracefully falls back on v1 projection without rendering V2 panel, gaps, or downstream calls', async () => {
    mocks.projection.mockResolvedValue(
      makeProjection({
        execution_engine: 'v1',
        gaps: [{ scope: 'log', code: 'should_not_render', detail: 'v1 不应误报' }],
      }),
    );

    renderWorkbench({ fallback: <div data-testid="v1-fallback">V1 工作台</div> });

    expect(await screen.findByTestId('v1-fallback')).toBeInTheDocument();
    expect(screen.queryByTestId('v2-delivery-workbench')).not.toBeInTheDocument();
    expect(screen.queryByTestId('v2-delivery-gaps')).not.toBeInTheDocument();
    expect(screen.queryByText('should_not_render')).not.toBeInTheDocument();
    expect(mocks.listFreezePackages).not.toHaveBeenCalled();
    expect(mocks.getFreezePackage).not.toHaveBeenCalled();
    expect(mocks.listExports).not.toHaveBeenCalled();
    expect(
      mocks.realtime.mock.calls.some(
        ([room, options]) => room === 'plan_run:100' && options?.enabled === true,
      ),
    ).toBe(false);
  });
});
