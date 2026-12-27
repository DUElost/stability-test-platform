import type { ReactNode } from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import HandoffWorkbench from './HandoffWorkbench';
import { api } from '@/utils/api';
import { v2Api } from '@/utils/api/v2Client';
import type { HandoffBundleOut, HandoffPreflightOut } from '@/utils/api/types';

vi.mock('@/utils/api', () => ({
  api: {
    jiraHandoff: {
      preflight: vi.fn(),
      createBundle: vi.fn(),
      listBundles: vi.fn(),
      getBundle: vi.fn(),
      exportBundle: vi.fn(),
      downloadArtifact: vi.fn(),
      artifactDownloadUrl: vi.fn(),
    },
    planRuns: {
      listPage: vi.fn().mockResolvedValue({ items: [], total: 0 }),
      getTreePlanRunIds: vi.fn(),
    },
  },
}));

vi.mock('@/utils/api/v2Client', () => ({
  v2Api: {
    delivery: {
      projection: vi.fn(),
      listFreezePackages: vi.fn().mockResolvedValue([]),
      createFreezePackage: vi.fn(),
      getFreezePackage: vi.fn(),
      listExports: vi.fn().mockResolvedValue([]),
      requestExport: vi.fn(),
      cancelExport: vi.fn(),
      freezePackageFileUrl: vi.fn(
        (packageId: string, artifactKind: string, opts?: { slice_key?: string | null }) =>
          `/api/v2/delivery/freeze-packages/${packageId}/files/${artifactKind}${opts?.slice_key ? `?slice_key=${opts.slice_key}` : ''}`,
      ),
    },
  },
}));

vi.mock('@/hooks/useAuthSession', () => ({
  useAuthSession: () => ({ data: { role: 'admin' } }),
}));

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false, staleTime: 0 }, mutations: { retry: false } },
});
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);

function makePreflight(over: Partial<HandoffPreflightOut> = {}): HandoffPreflightOut {
  return {
    platform: 'mtk',
    snapshot_cutoff: '2026-11-27T00:00:00Z',
    first_run_started_at: '2026-11-20T00:00:00Z',
    runs: [
      {
        plan_run_id: 1594,
        plan_name: 'Monkey',
        status: 'SUCCEEDED',
        partition_mode: 'CURRENT',
        started_at: '2026-11-20T00:00:00Z',
        ended_at: '2026-11-21T00:00:00Z',
        project_key: 'P1',
        jira_project_key: 'TINNO',
        hosts_expected: ['h1', 'h2'],
        hosts_with_reports: ['h1'],
        missing_hosts: ['h2'],
        unexpected_hosts: [],
        mapping_status: 'partial',
      },
    ],
    identity_gate: {
      total_org_rows: 10,
      unique_events: 0,
      keyed_rows: 0,
      compat_fallback_rows: 0,
      unbound_rows: 2,
      after_cutoff_skipped_rows: 0,
      unbound_by_reason: { missing_dle: 2 },
    },
    unbound_rows: [
      {
        plan_run_id: 1594,
        host_id: 'h1',
        report_file: 'h1_Result_org.xls',
        row_no: 3,
        serial: 'SN001',
        raw_path: '/x',
        reason: 'missing_dle',
      },
      {
        plan_run_id: 1594,
        host_id: 'h1',
        report_file: 'h1_Result_org.xls',
        row_no: 4,
        serial: 'SN002',
        raw_path: '/y',
        reason: 'cur_process_none',
      },
    ],
    builds: [{ build: 'V78', product: 'X', device_count: 1, unique_event_count: 0 }],
    gates: {
      coverage_complete: false,
      identity_degraded: true,
      blocking_issues: ['missing hosts: h2'],
      warnings: ['identity degraded'],
    },
    ...over,
  };
}

function makeBundle(over: Partial<HandoffBundleOut> = {}): HandoffBundleOut {
  return {
    schema: 'stp.jira_handoff_manifest',
    schema_version: '1.0',
    handoff_id: 'ho-pending-1',
    status: 'PENDING_EXPORT',
    platform: 'mtk',
    created_at: '2026-11-27T01:00:00Z',
    created_by: 'tester',
    plan_run_ids: [1594, 1595],
    snapshot_cutoff: '2026-11-27T00:00:00Z',
    first_run_started_at: '2026-11-20T00:00:00Z',
    target_folder_hint: null,
    scan_tool_release: { version: '2.1.1' },
    gates: {
      coverage_complete: true,
      identity_degraded: false,
      blocking_issues: [],
      warnings: [],
    },
    identity_gate: {
      total_org_rows: 10,
      unique_events: 3,
      keyed_rows: 10,
      compat_fallback_rows: 0,
      unbound_rows: 0,
      after_cutoff_skipped_rows: 0,
      unbound_by_reason: {},
    },
    runs: [],
    unbound_rows: [],
    builds: [
      {
        build: 'V78',
        build_slug: 'V78',
        product: 'X',
        device_count: 2,
        unique_events: 3,
        issue_count: 1,
        grouped_events: 3,
        filtered_events: 0,
        filtered_by_reason: {},
        baseline_distribution: { current_only: 2, mixed: 1, baseline_only: 0 },
        artifacts: {
          preview_xls: {
            rel_path: 'V78_preview.xls',
            filename: 'V78_preview.xls',
            sha256: 'abc',
            size_bytes: 100,
          },
          review_workbook: {
            rel_path: 'V78_review.xls',
            filename: 'V78_review.xls',
            sha256: 'def',
            size_bytes: 200,
          },
        },
        issues: [
          {
            issue_index: 1,
            build: 'V78',
            count: 2,
            device_count: 2,
            device_ids: ['SN1', 'SN2'],
            source_runs: [1594],
            baseline_class: 'current_only',
            clock_fallback_count: 0,
            preview_path: '/preview',
            representative: {
              dedup_key: 'k1',
              identity_source: 'occurrence_key',
              occurrence_key: 'ok1',
              dle_id: 'd1',
              serial: 'SN1',
              entry: 'e1',
              evidence_location: 'center',
              evidence_tier: 'A',
            },
            member_dedup_keys: ['k1', 'k2'],
            form_fields: { CurProcess: 'system' },
          },
        ],
        filtered_rows: [],
        events: [],
      },
    ],
    manifest_sha256: '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
    ...over,
  };
}

function makeV2DeliveryProjection(
  executionEngine: 'v1' | 'v2' | 'mixed',
  rootPlanRunId = 1594,
) {
  return {
    root_plan_run_id: rootPlanRunId,
    plan_run_ids: [rootPlanRunId],
    execution_engine: executionEngine,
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
  };
}

describe('HandoffWorkbench', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    queryClient.clear();
    (api.planRuns.listPage as ReturnType<typeof vi.fn>).mockResolvedValue({ items: [], total: 0 });
    const projectionMock = v2Api.delivery.projection as ReturnType<typeof vi.fn>;
    projectionMock.mockReset();
    projectionMock.mockResolvedValue(makeV2DeliveryProjection('v1', 1594));
    (v2Api.delivery.listFreezePackages as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (v2Api.delivery.listExports as ReturnType<typeof vi.fn>).mockResolvedValue([]);
  });

  it('B11-U2: 预填 initialPlanRunIds', () => {
    render(<HandoffWorkbench initialPlanRunIds={[1594, 1595]} />, { wrapper });
    expect(screen.getByTestId('handoff-plan-run-ids')).toHaveValue('1594, 1595');
    expect(screen.getByTestId('handoff-empty-state')).toBeInTheDocument();
  });

  it('B11-U2: coverage_complete=false 阻止生成并展示缺失主机与 unbound_rows', async () => {
    (api.jiraHandoff.preflight as ReturnType<typeof vi.fn>).mockResolvedValue(makePreflight());

    render(<HandoffWorkbench initialPlanRunIds={[1594]} />, { wrapper });
    fireEvent.click(screen.getByTestId('handoff-preflight-btn'));

    expect(await screen.findByTestId('handoff-generate-blocked')).toHaveTextContent(
      '覆盖率门禁未通过',
    );
    expect(screen.getByTestId('handoff-missing-hosts-1594')).toHaveTextContent('h2');
    expect(screen.getByTestId('handoff-unbound-rows').textContent).toContain('missing_dle');
    expect(screen.getByTestId('handoff-unbound-rows').textContent).toContain('SN001');
    expect(screen.getByTestId('handoff-generate-btn')).toBeDisabled();
    expect(api.jiraHandoff.createBundle).not.toHaveBeenCalled();
  });

  it('B11-U2: PENDING_EXPORT 醒目警示，下载触发白名单 kind', async () => {
    (api.jiraHandoff.preflight as ReturnType<typeof vi.fn>).mockResolvedValue(
      makePreflight({
        gates: {
          coverage_complete: true,
          identity_degraded: false,
          blocking_issues: [],
          warnings: [],
        },
        unbound_rows: [],
        runs: [
          {
            plan_run_id: 1594,
            plan_name: 'Monkey',
            status: 'SUCCEEDED',
            partition_mode: 'CURRENT',
            hosts_expected: ['h1'],
            hosts_with_reports: ['h1'],
            missing_hosts: [],
            unexpected_hosts: [],
            mapping_status: 'ok',
            jira_project_key: 'TINNO',
          },
        ],
      }),
    );
    (api.jiraHandoff.createBundle as ReturnType<typeof vi.fn>).mockResolvedValue(makeBundle());
    (api.jiraHandoff.downloadArtifact as ReturnType<typeof vi.fn>).mockResolvedValue({
      kind: 'manifest',
      filename: 'manifest.json',
    });

    render(<HandoffWorkbench initialPlanRunIds={[1594]} />, { wrapper });
    fireEvent.click(screen.getByTestId('handoff-preflight-btn'));
    await screen.findByTestId('handoff-coverage-gate');
    expect(screen.getByTestId('handoff-generate-btn')).toBeEnabled();

    fireEvent.click(screen.getByTestId('handoff-generate-btn'));
    const banner = await screen.findByTestId('handoff-status-pending-export');
    expect(banner.textContent).toContain('待导出（Path 尚未校验可达，不可直接送去提单）');
    expect(banner.textContent).not.toContain('终稿已发布');
    expect(screen.queryByTestId('handoff-status-exported')).toBeNull();

    fireEvent.click(screen.getByTestId('handoff-download-manifest'));
    await waitFor(() =>
      expect(api.jiraHandoff.downloadArtifact).toHaveBeenCalledWith('ho-pending-1', 'manifest', {
        build: undefined,
      }),
    );

    (api.jiraHandoff.downloadArtifact as ReturnType<typeof vi.fn>).mockResolvedValue({
      kind: 'preview_xls',
      filename: 'V78_preview.xls',
    });
    fireEvent.click(screen.getByTestId('handoff-download-preview-V78'));
    await waitFor(() =>
      expect(api.jiraHandoff.downloadArtifact).toHaveBeenCalledWith('ho-pending-1', 'preview_xls', {
        build: 'V78',
      }),
    );
  });

  it('W3-U3: initialRootPlanRunId 自动展开全树并以 root_plan_run_id 预检，修改子集后使旧预检失效并切回 plan_run_ids', async () => {
    (api.planRuns.getTreePlanRunIds as ReturnType<typeof vi.fn>).mockResolvedValue({
      root_plan_run_id: 1594,
      plan_run_ids: [1594, 1595],
      items: [
        {
          plan_run_id: 1594,
          parent_plan_run_id: null,
          chain_role: 'root',
          physical_root_plan_run_id: 1594,
        },
        {
          plan_run_id: 1595,
          parent_plan_run_id: 1594,
          chain_role: 'catchup',
          physical_root_plan_run_id: 1594,
        },
      ],
    });
    (api.jiraHandoff.preflight as ReturnType<typeof vi.fn>).mockResolvedValue(
      makePreflight({
        gates: {
          coverage_complete: true,
          identity_degraded: false,
          blocking_issues: [],
          warnings: [],
        },
        unbound_rows: [],
      }),
    );

    render(<HandoffWorkbench initialRootPlanRunId={1594} />, { wrapper });

    expect(await screen.findByTestId('handoff-expanded-tree-nodes')).toHaveTextContent('整树模式 root_plan_run_id');
    expect(screen.getByTestId('handoff-plan-run-ids')).toHaveValue('1594, 1595');

    // 未修改子集时：以 root_plan_run_id 提交预检（严格互斥，不带 plan_run_ids）
    fireEvent.click(screen.getByTestId('handoff-preflight-btn'));
    await screen.findByTestId('handoff-coverage-gate');
    expect(api.jiraHandoff.preflight).toHaveBeenCalledWith({
      root_plan_run_id: 1594,
      platform: 'mtk',
      snapshot_cutoff: null,
    });
    expect(screen.getByTestId('handoff-generate-btn')).toBeEnabled();

    // 手动微调为子集后：旧预检结果立即失效（阻止拿旧预检生成），再预检改发 plan_run_ids
    fireEvent.change(screen.getByTestId('handoff-plan-run-ids'), { target: { value: '1594' } });
    expect(screen.getByTestId('handoff-generate-btn')).toBeDisabled();
    expect(screen.getByTestId('handoff-expanded-tree-nodes')).toHaveTextContent('已手动微调为子集');

    fireEvent.click(screen.getByTestId('handoff-preflight-btn'));
    await waitFor(() =>
      expect(api.jiraHandoff.preflight).toHaveBeenLastCalledWith({
        plan_run_ids: [1594],
        platform: 'mtk',
        snapshot_cutoff: null,
      }),
    );
  });

  it('B21-U5: 切换至展锐（UNISOC）走统一双平台预检/生成并支持 B 段 15.4 一键导出弹窗', async () => {
    (api.jiraHandoff.preflight as ReturnType<typeof vi.fn>).mockResolvedValue(
      makePreflight({
        platform: 'unisoc',
        gates: {
          coverage_complete: true,
          identity_degraded: false,
          blocking_issues: [],
          warnings: [],
        },
        unbound_rows: [],
        builds: [
          {
            build: 'MLY-LX2-16-261126V361',
            product: 'MLY-LX2',
            device_count: 1,
            unique_event_count: 3,
            suggested_target_folder_name: 'MLY-LX2-16-261126V361_1218_MonkeyYloginfo',
          },
        ],
      }),
    );
    (api.jiraHandoff.createBundle as ReturnType<typeof vi.fn>).mockResolvedValue(
      makeBundle({
        handoff_id: 'hf_unisoc_1',
        platform: 'unisoc',
        builds: [
          {
            ...makeBundle().builds[0],
            build: 'MLY-LX2-16-261126V361',
            build_slug: 'MLY-LX2-16-261126V361_aabbccdd',
            product: 'MLY-LX2',
            suggested_target_folder_name: 'MLY-LX2-16-261126V361_1218_MonkeyYloginfo',
          },
        ],
      }),
    );
    (api.jiraHandoff.exportBundle as ReturnType<typeof vi.fn>).mockResolvedValue({
      schema: 'stp.jira_handoff_export_receipt',
      schema_version: '1.0',
      handoff_id: 'hf_unisoc_1',
      status: 'EXPORTED',
      exported_at: '2026-12-18T04:00:00Z',
      exported_by: 'tester',
      manifest_sha256: '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
      export_root: '/mnt/jxtinno-sonic',
      vendor_path_prefix: '/home/jxtinno/sonic_tinno',
      builds: [
        {
          build: 'MLY-LX2-16-261126V361',
          target_folder_name: 'MLY-LX2-16-261126V361_1218_MonkeyYloginfo',
          merge_strategy: 'merge_existing',
          representatives: [],
          final_xls: { filename: 'Result_None_None_MonkeyAEE_SPRD_20261218_040000.xls' },
          verified_path_count: 1,
        },
      ],
    });

    render(<HandoffWorkbench initialPlanRunIds={[1594]} />, { wrapper });
    fireEvent.click(screen.getByTestId('handoff-platform-unisoc'));
    fireEvent.click(screen.getByTestId('handoff-preflight-btn'));
    await screen.findByTestId('handoff-coverage-gate');

    expect(api.jiraHandoff.preflight).toHaveBeenCalledWith({
      plan_run_ids: [1594],
      platform: 'unisoc',
      snapshot_cutoff: null,
    });

    fireEvent.click(screen.getByTestId('handoff-generate-btn'));
    await screen.findByTestId('handoff-status-pending-export');

    // 打开 B 段 15.4 导出弹窗，验证自动预填建议目录名，切换 merge_existing 并提交
    fireEvent.click(screen.getByTestId('handoff-open-export-modal'));
    await screen.findByTestId('handoff-export-modal');
    const folderInput = screen.getByTestId(
      'handoff-export-folder-MLY-LX2-16-261126V361_aabbccdd',
    );
    expect(folderInput).toHaveValue('MLY-LX2-16-261126V361_1218_MonkeyYloginfo');

    const strategySelect = screen.getByTestId(
      'handoff-export-strategy-MLY-LX2-16-261126V361_aabbccdd',
    );
    fireEvent.change(strategySelect, { target: { value: 'merge_existing' } });
    fireEvent.click(screen.getByTestId('handoff-export-confirm-btn'));

    await waitFor(() =>
      expect(api.jiraHandoff.exportBundle).toHaveBeenCalledWith('hf_unisoc_1', {
        manifest_sha256: '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
        builds: [
          {
            build: 'MLY-LX2-16-261126V361',
            target_folder_name: 'MLY-LX2-16-261126V361_1218_MonkeyYloginfo',
            merge_strategy: 'merge_existing',
          },
        ],
      }),
    );

    expect(await screen.findByTestId('handoff-status-exported')).toBeInTheDocument();
    expect(screen.getByTestId('handoff-export-receipt')).toHaveTextContent(
      'Result_None_None_MonkeyAEE_SPRD_20261218_040000.xls',
    );
    expect(screen.queryByTestId('handoff-open-export-modal')).toBeNull();
  });

  it('显式勾选允许运行中快照时传递 allow_periodic_snapshot=true 并展示 PERIODIC 徽标', async () => {
    (api.jiraHandoff.preflight as ReturnType<typeof vi.fn>).mockResolvedValue(
      makePreflight({
        allow_periodic_snapshot: true,
        gates: {
          coverage_complete: true,
          identity_degraded: false,
          blocking_issues: [],
          warnings: ['plan_run 1594 使用已关闭的 PERIODIC 轮次(#3)作为运行中快照（非终态 FINAL 交付）'],
        },
        unbound_rows: [],
        runs: [
          {
            plan_run_id: 1594,
            plan_name: 'Monkey',
            status: 'RUNNING',
            partition_mode: 'DEDUP_FIRST',
            snapshot_source: 'periodic',
            snapshot_round_no: 3,
            hosts_expected: ['h1'],
            hosts_with_reports: ['h1'],
            missing_hosts: [],
            unexpected_hosts: [],
            mapping_status: 'complete',
            jira_project_key: 'TINNO',
          },
        ],
      }),
    );

    render(<HandoffWorkbench initialPlanRunIds={[1594]} />, { wrapper });
    const checkbox = screen.getByTestId('handoff-allow-periodic-snapshot');
    expect(checkbox).not.toBeChecked();
    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();

    fireEvent.click(screen.getByTestId('handoff-preflight-btn'));
    await screen.findByTestId('handoff-coverage-gate');
    expect(api.jiraHandoff.preflight).toHaveBeenCalledWith({
      plan_run_ids: [1594],
      platform: 'mtk',
      snapshot_cutoff: null,
      allow_periodic_snapshot: true,
    });
    expect(screen.getByTestId('handoff-periodic-badge-1594')).toHaveTextContent('PERIODIC #3');
  });

  it('U4: 根任务树投影为 v2 时在入口壳分流渲染独立 V2DeliveryWorkbench', async () => {
    (api.planRuns.getTreePlanRunIds as ReturnType<typeof vi.fn>).mockResolvedValue({
      root_plan_run_id: 1600,
      plan_run_ids: [1600, 1601],
      items: [
        {
          plan_run_id: 1600,
          parent_plan_run_id: null,
          chain_role: 'root',
          physical_root_plan_run_id: 1600,
        },
        {
          plan_run_id: 1601,
          parent_plan_run_id: 1600,
          chain_role: 'sequence',
          physical_root_plan_run_id: 1600,
        },
      ],
    });
    (v2Api.delivery.projection as ReturnType<typeof vi.fn>).mockResolvedValue(
      makeV2DeliveryProjection('v2', 1600),
    );

    render(<HandoffWorkbench initialRootPlanRunId={1600} />, { wrapper });

    expect(await screen.findByTestId('v2-delivery-workbench')).toBeInTheDocument();
    await waitFor(() =>
      expect(v2Api.delivery.projection).toHaveBeenCalledWith(1600),
    );
    expect(screen.getByTestId('handoff-workbench')).toBeInTheDocument();
    expect(screen.queryByTestId('handoff-preflight-btn')).not.toBeInTheDocument();
    expect(screen.queryByTestId('handoff-plan-run-ids')).not.toBeInTheDocument();
    expect(v2Api.delivery.listFreezePackages).toHaveBeenCalledWith({
      root_plan_run_id: 1600,
      limit: 20,
    });
  });

  it('U4: 根任务树投影为 mixed 时同样分流至 V2DeliveryWorkbench', async () => {
    (api.planRuns.getTreePlanRunIds as ReturnType<typeof vi.fn>).mockResolvedValue({
      root_plan_run_id: 1602,
      plan_run_ids: [1602],
      items: [
        {
          plan_run_id: 1602,
          parent_plan_run_id: null,
          chain_role: 'root',
          physical_root_plan_run_id: 1602,
        },
      ],
    });
    (v2Api.delivery.projection as ReturnType<typeof vi.fn>).mockResolvedValue(
      makeV2DeliveryProjection('mixed', 1602),
    );

    render(<HandoffWorkbench initialRootPlanRunId={1602} />, { wrapper });

    expect(await screen.findByTestId('v2-delivery-workbench')).toBeInTheDocument();
    await waitFor(() => expect(v2Api.delivery.projection).toHaveBeenCalledWith(1602));
  });

  it('U4: 根任务树投影为 v1 时保持原 V1 工作台且不渲染 V2 面板', async () => {
    (api.planRuns.getTreePlanRunIds as ReturnType<typeof vi.fn>).mockResolvedValue({
      root_plan_run_id: 1600,
      plan_run_ids: [1600, 1601],
      items: [
        {
          plan_run_id: 1600,
          parent_plan_run_id: null,
          chain_role: 'root',
          physical_root_plan_run_id: 1600,
        },
        {
          plan_run_id: 1601,
          parent_plan_run_id: 1600,
          chain_role: 'sequence',
          physical_root_plan_run_id: 1600,
        },
      ],
    });
    (v2Api.delivery.projection as ReturnType<typeof vi.fn>).mockResolvedValue(
      makeV2DeliveryProjection('v1', 1600),
    );

    render(<HandoffWorkbench initialRootPlanRunId={1600} />, { wrapper });

    expect(await screen.findByTestId('handoff-expanded-tree-nodes')).toHaveTextContent(
      '整树模式 root_plan_run_id',
    );
    await waitFor(() => expect(v2Api.delivery.projection).toHaveBeenCalledWith(1600));
    expect(screen.getByTestId('handoff-plan-run-ids')).toHaveValue('1600, 1601');
    expect(screen.getByTestId('handoff-preflight-btn')).toBeInTheDocument();
    expect(screen.queryByTestId('v2-delivery-workbench')).not.toBeInTheDocument();
  });

  it('U4: 交付投影接口错误时回退原 V1 工作台', async () => {
    (api.planRuns.getTreePlanRunIds as ReturnType<typeof vi.fn>).mockResolvedValue({
      root_plan_run_id: 1600,
      plan_run_ids: [1600],
      items: [
        {
          plan_run_id: 1600,
          parent_plan_run_id: null,
          chain_role: 'root',
          physical_root_plan_run_id: 1600,
        },
      ],
    });
    (v2Api.delivery.projection as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error('delivery projection unavailable'),
    );

    render(<HandoffWorkbench initialRootPlanRunId={1600} />, { wrapper });

    expect(await screen.findByTestId('handoff-expanded-tree-nodes')).toBeInTheDocument();
    await waitFor(() => expect(v2Api.delivery.projection).toHaveBeenCalledWith(1600));
    expect(screen.getByTestId('handoff-preflight-btn')).toBeInTheDocument();
    expect(screen.queryByTestId('v2-delivery-workbench')).not.toBeInTheDocument();
  });

  it('U4: 未选定根任务时不查询交付投影且保持 V1 工作台', async () => {
    render(<HandoffWorkbench initialPlanRunIds={[1594]} />, { wrapper });

    expect(screen.getByTestId('handoff-plan-run-ids')).toHaveValue('1594');
    expect(screen.getByTestId('handoff-empty-state')).toBeInTheDocument();
    await waitFor(() => expect(api.planRuns.listPage).toHaveBeenCalled());
    expect(v2Api.delivery.projection).not.toHaveBeenCalled();
    expect(screen.queryByTestId('v2-delivery-workbench')).not.toBeInTheDocument();
  });
});
