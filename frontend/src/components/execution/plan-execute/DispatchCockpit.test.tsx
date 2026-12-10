import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { DispatchCockpit } from './DispatchCockpit';
import type { ParameterProjection, PlanRunPreview } from '@/utils/api/types';

const projection: ParameterProjection = {
  layer: 'L1',
  context: { read_at: '2026-10-10T00:00:00.000000Z', authority: 'test' },
  steps: [],
  plan_settings: [{
    path: ['barrier_max_wait_seconds'],
    label: '屏障硬顶',
    meaning: '未设置时沿环境变量回落',
    state: 'env_fallback',
    source: null,
    value: null,
    sensitive: false,
    is_set: false,
    fallback_chain: 'Plan → STP_BARRIER_MAX_WAIT_SECONDS → 1800',
  }],
  watcher_policy: { note: '独立策略', items: [] },
  dispatch_decisions: [{ kind: 'device_slot', state: 'pending_dispatch', factors: ['心跳槽位'] }],
  safe_debug: { steps: [], plan_settings: {}, watcher_policy: {} },
};

const fingerprint = `stp-l1-v3:${'ab'.repeat(32)}`;

function renderCockpit(extra: { confirmationStale?: boolean; preview?: PlanRunPreview | null } = {}) {
  return render(
    <DispatchCockpit
      planName="Smoke Plan"
      executableStepCount={1}
      devices={[{ id: 1, serial: 'DEV-1', status: 'ONLINE' }]}
      capacityRows={[{
        hostId: 'h1',
        hostLabel: 'h1',
        selected: 1,
        effectiveSlots: 2,
        immediate: 1,
        queued: 0,
        healthStatus: 'ONLINE',
        healthReasons: [],
      }]}
      readyCount={1}
      blockedCount={0}
      warnings={[]}
      selectedHostActiveJobs={0}
      projection={projection}
      note=""
      preview={extra.preview === undefined ? {
        plan_id: 7,
        plan_name: 'Smoke Plan',
        device_ids: [1],
        device_count: 1,
        job_count: 1,
        total_steps: 1,
        lifecycle: { init: [], teardown: [] },
        confirmation_fingerprint: fingerprint,
        parameter_projection: projection,
      } : extra.preview}
      wallClock={{ averageSeconds: null, sampleCount: 0 }}
      recentRuns={[]}
      recentRunsLoading={false}
      duplicateMatch={null}
      wifiPools={[]}
      wifiPoolId={null}
      onWifiPoolChange={vi.fn()}
      onNoteChange={vi.fn()}
      onEditPlan={vi.fn()}
      onOpenRun={vi.fn()}
      onRemoveBlocked={vi.fn()}
      confirmationStale={extra.confirmationStale}
    />,
  );
}

describe('DispatchCockpit', () => {
  it('shows the projection, the fingerprint binding, and no planTiming copy', () => {
    renderCockpit();
    expect(screen.getByTestId('dispatch-parameter-list')).toBeInTheDocument();
    expect(screen.getByText('屏障硬顶')).toBeInTheDocument();
    expect(screen.queryByText('未设置时沿环境变量回落')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '屏障硬顶的说明' })).toBeInTheDocument();
    expect(screen.getByTestId('parameter-value')).not.toHaveTextContent('1800');
    expect(screen.getByTestId('dispatch-fingerprint-ready')).toHaveTextContent('已绑定本次预览的确认指纹');
    expect(screen.getByTestId('dispatch-fingerprint-ready')).toHaveTextContent('预览已生成并冻结 1 台设备');
    expect(screen.queryByRole('button', { name: '巡检时长说明' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '巡检周期说明' })).not.toBeInTheDocument();
    expect(screen.queryByText(fingerprint)).not.toBeInTheDocument();
  });

  it('shows the device_return_debt preview warning with serial and the required action', () => {
    renderCockpit({
      preview: {
        plan_id: 7,
        plan_name: 'Smoke Plan',
        device_ids: [3],
        device_count: 1,
        job_count: 1,
        total_steps: 1,
        lifecycle: { init: [], teardown: [] },
        confirmation_fingerprint: fingerprint,
        warnings: [{
          device_id: 3,
          serial: 'SER-DEBT-3',
          host_id: 'h1',
          code: 'device_return_debt',
          message: '设备有未关闭的归还欠账——不可派发，直至清偿或人工放行（ADR-0061 D5）',
        }],
      },
    });
    const warning = screen.getByTestId('dispatch-warning-device_return_debt-3');
    expect(warning).toHaveTextContent('SER-DEBT-3');
    expect(warning).toHaveTextContent('需清偿或人工放行后才能派发');
  });

  it('shows the confirmation-changed prompt without a frozen preview', () => {
    renderCockpit({ confirmationStale: true, preview: null });
    expect(screen.getByTestId('plan-confirmation-changed')).toHaveTextContent(
      '计划配置已变化，请重新预览并确认',
    );
    expect(screen.queryByText(/预览已生成并冻结/)).not.toBeInTheDocument();
  });

  it('shows readable fallback banner and #2649 excluded device count on skipped_device_mismatch', () => {
    renderCockpit({
      preview: {
        plan_id: 7,
        plan_name: 'Smoke Plan',
        device_ids: [1, 2, 9],
        device_count: 3,
        job_count: 2,
        total_steps: 1,
        lifecycle: { init: [], teardown: [] },
        confirmation_fingerprint: fingerprint,
        parameter_projection: projection,
        project_log_profile: {
          status: 'skipped_device_mismatch',
          project_id: 1,
          project_key: 'honor-a',
          log_profile_version: 3,
          effective_profile: {},
          evaluated_device_ids: [1, 2],
          excluded_serial_conflict_device_ids: [9],
          mismatch_summary: {
            unmapped_count: 1,
            other_project_keys: ['oppo-c'],
            other_project_device_count: 1,
          },
        },
      },
    });
    const banner = screen.getByTestId('project-log-profile-mismatch');
    expect(banner).toHaveTextContent('honor-a@v3');
    expect(banner).toHaveTextContent('未映射设备 1 台');
    expect(banner).toHaveTextContent('oppo-c');
    expect(screen.getByTestId('project-log-profile-excluded')).toHaveTextContent('device_id: 9');
  });

  it('shows device_derived source badge when generic plan auto-derives project log_profile', () => {
    renderCockpit({
      preview: {
        plan_id: 7,
        plan_name: 'Generic Monkey Plan',
        device_ids: [1, 2],
        device_count: 2,
        job_count: 2,
        total_steps: 1,
        lifecycle: { init: [], teardown: [] },
        confirmation_fingerprint: fingerprint,
        parameter_projection: projection,
        project_log_profile: {
          status: 'applied',
          resolution_source: 'device_derived',
          project_id: 11,
          project_key: 'honor-x',
          log_profile_version: 2,
          effective_profile: { aee_mode: '3', mobilelog_size_mb: 2048 },
          evaluated_device_ids: [1, 2],
          excluded_serial_conflict_device_ids: [],
          mismatch_summary: null,
        },
      },
    });
    const banner = screen.getByTestId('project-log-profile-banner');
    expect(banner).toHaveAttribute('data-status', 'applied');
    expect(banner).toHaveAttribute('data-resolution-source', 'device_derived');
    expect(screen.getByTestId('project-log-profile-source')).toHaveTextContent('来源：设备推导');
    expect(screen.getByTestId('project-log-profile-authority')).toHaveTextContent('honor-x@v2');
    const kv = screen.getByTestId('project-log-profile-effective-kv');
    expect(kv).toHaveTextContent('aee_mode=3');
    expect(kv).toHaveTextContent('mobilelog_size_mb=2048');
  });

  it('shows generic plan mismatch copy when unbound plan selects cross-project devices', () => {
    renderCockpit({
      preview: {
        plan_id: 7,
        plan_name: 'Generic Monkey Plan',
        device_ids: [1, 2],
        device_count: 2,
        job_count: 2,
        total_steps: 1,
        lifecycle: { init: [], teardown: [] },
        confirmation_fingerprint: fingerprint,
        parameter_projection: projection,
        project_log_profile: {
          status: 'skipped_device_mismatch',
          resolution_source: null,
          project_id: null,
          project_key: null,
          log_profile_version: null,
          effective_profile: {},
          evaluated_device_ids: [1, 2],
          excluded_serial_conflict_device_ids: [],
          mismatch_summary: {
            unmapped_count: 0,
            other_project_keys: ['honor-x', 'oppo-y'],
            other_project_device_count: 2,
          },
        },
      },
    });
    const banner = screen.getByTestId('project-log-profile-mismatch');
    expect(banner).toHaveTextContent('通用方案目标设备未唯一归属同一项目');
    expect(banner).toHaveTextContent('honor-x, oppo-y');
  });

  it('B19 W2-U4: 展示纯未映射回退、空预设回退、未激活回退及预览前归属预检', () => {
    const { rerender } = render(
      <DispatchCockpit
        planName="Generic Monkey Plan"
        planProjectKey={null}
        planSpecialtyLabel="MONKEY"
        planContractWarningsCount={2}
        attributionSummary={{
          outcome: 'device_derived_ready',
          isGenericPlan: true,
          boundProjectKey: null,
          derivedProjectKey: 'P525',
          mappedProjectKeys: ['P525'],
          evaluatedCount: 2,
          unmappedCount: 0,
          excludedSuspectCount: 0,
        }}
        executableStepCount={1}
        devices={[{ id: 1, serial: 'DEV-1', status: 'ONLINE', project_key: 'P525' }]}
        capacityRows={[]}
        readyCount={1}
        blockedCount={0}
        warnings={[]}
        selectedHostActiveJobs={0}
        projection={projection}
        note=""
        preview={null}
        wallClock={{ averageSeconds: null, sampleCount: 0 }}
        recentRuns={[]}
        recentRunsLoading={false}
        duplicateMatch={null}
        wifiPools={[]}
        wifiPoolId={null}
        onWifiPoolChange={vi.fn()}
        onNoteChange={vi.fn()}
        onEditPlan={vi.fn()}
        onOpenRun={vi.fn()}
        onRemoveBlocked={vi.fn()}
      />,
    );

    expect(screen.getByTestId('dispatch-prepreview-attribution')).toHaveTextContent('待预览推导：通用方案 + 单项目设备（P525）');
    expect(screen.getByTestId('dispatch-plan-contract-warnings')).toHaveTextContent('2 项标准前置软提示');

    // 预览返回 skipped_empty_profile（device_derived）后，隐藏预检卡并展示服务端权威结论
    rerender(
      <DispatchCockpit
        planName="Generic Monkey Plan"
        planProjectKey={null}
        attributionSummary={{
          outcome: 'device_derived_ready',
          isGenericPlan: true,
          boundProjectKey: null,
          derivedProjectKey: 'P525',
          mappedProjectKeys: ['P525'],
          evaluatedCount: 2,
          unmappedCount: 0,
          excludedSuspectCount: 0,
        }}
        executableStepCount={1}
        devices={[{ id: 1, serial: 'DEV-1', status: 'ONLINE', project_key: 'P525' }]}
        capacityRows={[]}
        readyCount={1}
        blockedCount={0}
        warnings={[]}
        selectedHostActiveJobs={0}
        projection={projection}
        note=""
        preview={{
          plan_id: 7,
          plan_name: 'Generic Monkey Plan',
          device_ids: [1],
          device_count: 1,
          job_count: 1,
          total_steps: 1,
          lifecycle: { init: [], teardown: [] },
          confirmation_fingerprint: fingerprint,
          parameter_projection: projection,
          project_log_profile: {
            status: 'skipped_empty_profile',
            resolution_source: 'device_derived',
            project_id: 11,
            project_key: 'P525',
            log_profile_version: 1,
            effective_profile: {},
            evaluated_device_ids: [1],
            excluded_serial_conflict_device_ids: [],
            mismatch_summary: null,
          },
        }}
        wallClock={{ averageSeconds: null, sampleCount: 0 }}
        recentRuns={[]}
        recentRunsLoading={false}
        duplicateMatch={null}
        wifiPools={[]}
        wifiPoolId={null}
        onWifiPoolChange={vi.fn()}
        onNoteChange={vi.fn()}
        onEditPlan={vi.fn()}
        onOpenRun={vi.fn()}
        onRemoveBlocked={vi.fn()}
      />,
    );

    expect(screen.queryByTestId('dispatch-prepreview-attribution')).not.toBeInTheDocument();
    const emptyBanner = screen.getByTestId('project-log-profile-banner');
    expect(emptyBanner).toHaveAttribute('data-status', 'skipped_empty_profile');
    expect(emptyBanner).toHaveTextContent('按设备推导的项目 P525 尚未配置非空日志预设键');
  });
});
