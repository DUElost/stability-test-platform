import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ComponentProps } from 'react';
import DeviceOverview from './DeviceOverview';
import type { PlanRunDevicesPayload } from '@/utils/api/types';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

// #2601：组件新增了 host 查询（hostKeys.retiredList），渲染必须带 QueryClientProvider。
const HOSTS = [
  { id: 'host-101', name: 'node-a', ip: '10.0.0.1' },
  { id: 'host-202', name: null, ip: '10.0.0.2' },
];

vi.mock('@/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return { ...actual, fetchAllHosts: vi.fn(async () => HOSTS) };
});

function renderWithClient(ui: React.ReactElement) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrap = (node: React.ReactElement) => (
    <QueryClientProvider client={queryClient}>{node}</QueryClientProvider>
  );
  const result = render(wrap(ui));
  // 受控用例里的 rerender 必须带同一 provider（RTL 的 rerender 会整棵树重渲）
  return { ...result, rerender: (node: React.ReactElement) => result.rerender(wrap(node)) };
}

const fixture: PlanRunDevicesPayload = {
  plan_run_id: 12,
  total: 4,
  by_status: { all: 4, running: 2, backoff: 1, failed: 1 },
  by_host: { 'host-101': 2, 'host-202': 2 },
  devices: [
    {
      device_id: 1,
      device_serial: 'DEV-AAAA',
      device_model: 'Pixel 8',
      host_id: 'host-101',
      job_id: 3001,
      job_status: 'RUNNING',
      ui_status: 'running',
      current_stage: 'patrol',
      current_step: 'monkey_check',
      // #3350（ADR-0023 D2/D3）：快照派生的脚本身份
      current_script_name: 'monkey_test',
      current_script_version: '5.2.0',
      patrol_cycle_count: 12,
      patrol_success_cycle_count: 12,
      patrol_failed_cycle_count: 0,
      current_failure_streak: 0,
      next_retry_at: null,
      manual_action: null,
      log_signal_count: 0,
      last_heartbeat_at: '2026-05-08T12:30:00Z',
      started_at: '2026-05-08T12:00:00Z',
      ended_at: null,
    },
    {
      device_id: 2,
      device_serial: 'DEV-BBBB',
      device_model: 'Pixel 8',
      host_id: 'host-101',
      job_id: 3002,
      job_status: 'RUNNING',
      ui_status: 'backoff',
      current_stage: 'patrol',
      current_step: 'monkey_check',
      patrol_cycle_count: 12,
      patrol_success_cycle_count: 9,
      patrol_failed_cycle_count: 3,
      current_failure_streak: 4,
      next_retry_at: new Date(Date.now() + 60_000).toISOString(),
      manual_action: null,
      log_signal_count: 2,
      last_heartbeat_at: '2026-05-08T12:30:00Z',
      started_at: '2026-05-08T12:00:00Z',
      ended_at: null,
    },
    {
      device_id: 3,
      device_serial: 'DEV-CCCC',
      device_model: 'Pixel 8',
      host_id: 'host-202',
      job_id: 3003,
      job_status: 'FAILED',
      ui_status: 'failed',
      current_stage: 'failed',
      current_step: null,
      patrol_cycle_count: 5,
      patrol_success_cycle_count: 2,
      patrol_failed_cycle_count: 3,
      current_failure_streak: 0,
      next_retry_at: null,
      manual_action: null,
      log_signal_count: 5,
      last_heartbeat_at: null,
      started_at: '2026-05-08T11:00:00Z',
      ended_at: '2026-05-08T11:30:00Z',
      status_reason: 'patrol_step_failed: monkey_launch',
    },
    {
      device_id: 4,
      device_serial: 'DEV-DDDD',
      device_model: 'Pixel 8',
      host_id: 'host-202',
      job_id: 3004,
      job_status: 'RUNNING',
      ui_status: 'running',
      current_stage: 'patrol',
      current_step: 'monkey_check',
      patrol_cycle_count: 12,
      patrol_success_cycle_count: 12,
      patrol_failed_cycle_count: 0,
      current_failure_streak: 0,
      next_retry_at: null,
      manual_action: 'EXIT_REQUESTED',
      log_signal_count: 0,
      last_heartbeat_at: '2026-05-08T12:30:00Z',
      started_at: '2026-05-08T12:00:00Z',
      ended_at: null,
    },
  ],
};

// DeviceOverview defaults to the grid (minimap) view; the table that
// DeviceMatrixCard used to own now lives behind the table-view toggle.
function renderInTableView(
  props: Partial<ComponentProps<typeof DeviceOverview>> = {},
) {
  const result = renderWithClient(<DeviceOverview data={fixture} {...props} />);
  fireEvent.click(screen.getByTestId('device-overview-table-btn'));
  return result;
}

describe('DeviceOverview', () => {
  it('HOST 列与 HOST 筛选显示主机显示名而不是内部 host_id（#2601）', async () => {
    // 现场形态：`by_host` 的键是内部 slug（host-101），此前被直接当展示值——同一条
    // host 事实在报告页显示 IP、在这里显示 slug，被读成两台不同主机。
    renderInTableView();
    const withName = screen.getByTestId('device-row-3001');
    await waitFor(() => expect(withName).toHaveTextContent('node-a'));
    expect(withName).not.toHaveTextContent('host-101');

    // 没有 name 的主机退回 ip（不是 slug）
    const withoutName = screen.getByTestId('device-row-3003');
    await waitFor(() => expect(withoutName).toHaveTextContent('10.0.0.2'));

    const filter = screen.getByTestId('device-host-filter');
    fireEvent.click(filter);
    expect(await screen.findByRole('option', { name: /node-a/ })).toBeInTheDocument();
  });

  // #3350（ADR-0023 D3）：current_step 的脚本身份（快照派生）只在表格视图显示
  it('表格视图显示 current_step 的脚本身份，无身份时不渲染', async () => {
    renderInTableView();
    const withIdentity = screen.getByTestId('device-row-3001');
    await waitFor(() =>
      expect(within(withIdentity).getByTestId('device-script-3001')).toHaveTextContent(
        'monkey_test@5.2.0',
      ),
    );
    // 快照查不到（旧 PlanRun）→ 不渲染该行，而不是显示空壳
    const withoutIdentity = screen.getByTestId('device-row-3002');
    expect(within(withoutIdentity).queryByTestId('device-script-3002')).not.toBeInTheDocument();
  });

  it('缩略图视图保持紧凑：不渲染脚本身份且不叠加异常小红点', () => {
    renderWithClient(<DeviceOverview data={fixture} />);
    const cell = screen.getByTestId('minimap-cell-3001');
    expect(cell).not.toHaveTextContent('monkey_test');
    expect(screen.queryByTestId('minimap-signal-dot-3001')).not.toBeInTheDocument();
    expect(screen.queryByTestId('minimap-signal-dot-3002')).not.toBeInTheDocument();
    expect(screen.getByTestId('minimap-cell-3002').getAttribute('title')).toContain('异常 2');
  });

  it('defaults to grid (minimap) view and switches to table on toggle', () => {    renderWithClient(<DeviceOverview data={fixture} />);
    expect(screen.getByTestId('minimap-cell-3001')).toBeInTheDocument();
    expect(screen.queryByTestId('device-row-3001')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('device-overview-table-btn'));
    expect(screen.getByTestId('device-row-3001')).toBeInTheDocument();
    expect(screen.queryByTestId('minimap-cell-3001')).not.toBeInTheDocument();
  });

  it('renders all devices in table view with status pills + facet counts', () => {
    renderInTableView();
    expect(screen.getByTestId('device-row-3001')).toHaveTextContent('DEV-AAAA');
    expect(screen.getByTestId('device-row-3002')).toHaveTextContent('退避');
    // failure streak 4 → highlight red and shown as `× 4`
    expect(screen.getByTestId('device-row-3002')).toHaveTextContent('× 4');
    expect(screen.getByTestId('device-row-3003')).toHaveTextContent('失败');
    // exit_requested job shows "退出待执行"
    expect(screen.getByTestId('device-row-3004')).toHaveTextContent('退出待执行');
    // facet counts on filter buttons (filter bar is shared across both views)
    expect(screen.getByTestId('device-status-filter-running')).toHaveTextContent('2');
    expect(screen.getByTestId('device-status-filter-backoff')).toHaveTextContent('1');
    expect(screen.queryByTestId('device-status-filter-risk')).not.toBeInTheDocument();
  });

  it('forwards filter changes to parent', () => {
    const onStatus = vi.fn();
    const onHost = vi.fn();
    renderWithClient(
      <DeviceOverview
        data={fixture}
        onStatusFilterChange={onStatus}
        onHostFilterChange={onHost}
      />,
    );
    fireEvent.click(screen.getByTestId('device-status-filter-backoff'));
    expect(onStatus).toHaveBeenCalledWith('backoff');
    fireEvent.click(screen.getByTestId('device-host-filter'));
    fireEvent.click(screen.getByRole('option', { name: /host-202/ }));
    expect(onHost).toHaveBeenCalledWith('host-202');
  });

  it('triggers onSelectDevice when a table row is clicked', () => {
    const onSelect = vi.fn();
    renderInTableView({ onSelectDevice: onSelect });
    fireEvent.click(screen.getByTestId('device-row-3002'));
    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ job_id: 3002, ui_status: 'backoff' }),
    );
  });

  it('shows empty state when no devices', () => {
    renderWithClient(
      <DeviceOverview
        data={{
          plan_run_id: 12,
          total: 0,
          by_status: { all: 0 },
          by_host: {},
          devices: [],
        }}
      />,
    );
    expect(screen.getByText('该过滤条件下暂无设备')).toBeInTheDocument();
  });

  it('exposes status_reason as title tooltip on the status pill for failed devices', () => {
    renderInTableView();
    const failedRow = screen.getByTestId('device-row-3003');
    // pill is the first <span> with a title; assert it carries the full reason
    const pill = failedRow.querySelector('span[title]') as HTMLElement | null;
    expect(pill).not.toBeNull();
    expect(pill!.getAttribute('title')).toBe('patrol_step_failed: monkey_launch');
    // Inline truncated text should NOT be rendered (reason moved to tooltip + drawer)
    expect(failedRow).not.toHaveTextContent('patrol_step_failed: monkey_launch');
  });

  it('renders unknown status pill distinct from failed', () => {
    const data: PlanRunDevicesPayload = {
      ...fixture,
      by_status: { all: 1, unknown: 1 },
      devices: [
        {
          device_id: 9,
          device_serial: 'DEV-UNKN',
          device_model: 'Pixel 8',
          host_id: 'host-101',
          job_id: 3009,
          job_status: 'UNKNOWN',
          ui_status: 'unknown',
          current_stage: 'unknown',
          current_step: null,
          patrol_cycle_count: 3,
          patrol_success_cycle_count: 2,
          patrol_failed_cycle_count: 1,
          current_failure_streak: 0,
          next_retry_at: null,
          manual_action: null,
          log_signal_count: 0,
          last_heartbeat_at: null,
          started_at: '2026-05-08T11:00:00Z',
          ended_at: null,
          status_reason: 'lease_expired',
        },
      ],
    };
    renderInTableView({ data });
    expect(screen.getByTestId('device-row-3009')).toHaveTextContent('已断开');
    const pill = screen.getByTestId('device-row-3009').querySelector('span[title]');
    expect(pill?.getAttribute('title')).toMatch(/lease_expired/);
    expect(pill?.getAttribute('title')).toMatch(/grace/);
  });

  it('keeps a running device as 运行中 even when anomaly count is non-zero', () => {
    const data: PlanRunDevicesPayload = {
      ...fixture,
      by_status: { all: 1, running: 1 },
      devices: [
        {
          ...fixture.devices[0],
          device_id: 11,
          device_serial: 'DEV-RUN-LOG',
          job_id: 3011,
          ui_status: 'running',
          log_signal_count: 7,
        },
      ],
    };
    renderInTableView({ data });
    const row = screen.getByTestId('device-row-3011');
    expect(row).toHaveTextContent('运行中');
    expect(row).toHaveTextContent('7');
    expect(row).not.toHaveTextContent('风险');
  });

  it('shows grace countdown in wait column for unknown devices', () => {
    const data: PlanRunDevicesPayload = {
      ...fixture,
      by_status: { all: 1, unknown: 1 },
      devices: [
        {
          device_id: 9,
          device_serial: 'DEV-UNKN',
          device_model: 'Pixel 8',
          host_id: 'host-101',
          job_id: 3009,
          job_status: 'UNKNOWN',
          ui_status: 'unknown',
          current_stage: 'unknown',
          current_step: null,
          patrol_cycle_count: 3,
          patrol_success_cycle_count: 2,
          patrol_failed_cycle_count: 1,
          current_failure_streak: 0,
          next_retry_at: null,
          manual_action: null,
          log_signal_count: 0,
          last_heartbeat_at: null,
          started_at: '2026-05-08T11:00:00Z',
          ended_at: '2026-05-08T11:30:00Z',
          status_reason: 'lease_expired',
          grace_remaining_seconds: 180,
        },
      ],
    };
    renderInTableView({ data });
    expect(screen.getByTestId('device-wait-3009')).toHaveTextContent('grace 180s');
  });

  it('shows pending claim SLA in wait column', () => {
    const data: PlanRunDevicesPayload = {
      ...fixture,
      by_status: { all: 1, pending: 1 },
      devices: [
        {
          device_id: 10,
          device_serial: 'DEV-PEND',
          device_model: 'Pixel 8',
          host_id: 'host-101',
          job_id: 3010,
          job_status: 'PENDING',
          ui_status: 'pending',
          current_stage: 'pending',
          current_step: null,
          patrol_cycle_count: 0,
          patrol_success_cycle_count: 0,
          patrol_failed_cycle_count: 0,
          current_failure_streak: 0,
          next_retry_at: null,
          manual_action: null,
          log_signal_count: 0,
          last_heartbeat_at: null,
          started_at: null,
          created_at: new Date(Date.now() - 30_000).toISOString(),
          ended_at: null,
          pending_claim_remaining_seconds: 90,
        },
      ],
    };
    renderInTableView({ data });
    expect(screen.getByTestId('device-wait-3010')).toHaveTextContent('认领 90s');
  });

  it('shows 等待刷机通道 instead of 认领 0s when pending_reason is flash_lane (#4276 U4)', () => {
    const data: PlanRunDevicesPayload = {
      ...fixture,
      by_status: { all: 1, pending: 1 },
      devices: [
        {
          device_id: 11,
          device_serial: 'DEV-FLASH-Q',
          device_model: 'MTK',
          host_id: 'host-101',
          job_id: 3011,
          job_status: 'PENDING',
          ui_status: 'pending',
          job_exec_status: 'pending',
          device_link_status: 'online',
          current_stage: 'pending',
          current_step: null,
          patrol_cycle_count: 0,
          patrol_success_cycle_count: 0,
          patrol_failed_cycle_count: 0,
          current_failure_streak: 0,
          next_retry_at: null,
          manual_action: null,
          log_signal_count: 0,
          last_heartbeat_at: null,
          started_at: null,
          created_at: new Date(Date.now() - 300_000).toISOString(),
          ended_at: null,
          pending_claim_remaining_seconds: 0,
          pending_reason: 'flash_lane',
        },
      ],
    };
    renderInTableView({ data });
    expect(screen.getByTestId('device-wait-3011')).toHaveTextContent('等待刷机通道');
    expect(screen.getByTestId('device-wait-3011')).not.toHaveTextContent('认领');
    expect(within(screen.getByTestId('device-row-3011')).getAllByTitle(/等待刷机通道/)).toHaveLength(2);
  });

  it('shows finishing kind in wait column; null deadline 不渲染假倒计时 (#4206 U3)', () => {
    const data: PlanRunDevicesPayload = {
      ...fixture,
      by_status: { all: 1, finishing: 1 },
      devices: [
        {
          device_id: 12,
          device_serial: 'DEV-FIN',
          device_model: 'Pixel 8',
          host_id: 'host-101',
          job_id: 3012,
          job_status: 'RUNNING',
          ui_status: 'finishing',
          job_exec_status: 'finishing',
          device_link_status: 'online',
          current_stage: 'teardown',
          current_step: 'gpu_finish',
          patrol_cycle_count: 1,
          patrol_success_cycle_count: 1,
          patrol_failed_cycle_count: 0,
          current_failure_streak: 0,
          next_retry_at: null,
          manual_action: null,
          log_signal_count: 0,
          last_heartbeat_at: '2026-05-08T12:30:00Z',
          started_at: '2026-05-08T12:00:00Z',
          ended_at: null,
          finishing_kind: 'teardown_disarm',
          finishing_trigger: 'natural_end',
          finishing_deadline_at: null,
        },
      ],
    };
    renderInTableView({ data });
    // badge + filter chip 都会出现「收尾中」；断言徽章 data-status 与等待列即可。
    expect(document.querySelector('[data-kind="device-ui"][data-status="finishing"]')).toBeTruthy();
    expect(screen.getByTestId('device-wait-3012')).toHaveTextContent('解除配置中');
    expect(screen.getByTestId('device-wait-3012')).toHaveTextContent('自然到点');
    expect(screen.getByTestId('device-wait-3012')).not.toHaveTextContent('截止');
    expect(within(screen.getByTestId('device-row-3012')).getAllByTitle(/收尾触发：自然到点/)).toHaveLength(2);
  });

  it('ticks the finishing table cell and tooltip through expiry without a new response', () => {
    vi.useFakeTimers();
    try {
      renderInTableView({ data: {
        ...fixture,
        by_status: { all: 1, finishing: 1 },
        devices: [{
          ...fixture.devices[0],
          ui_status: 'finishing',
          job_exec_status: 'finishing',
          finishing_kind: 'atomic_commit',
          finishing_trigger: 'manual_abort',
          finishing_deadline_at: new Date(Date.now() + 2500).toISOString(),
        }],
      } });
      const waitCell = screen.getByTestId('device-wait-3001');
      const row = within(screen.getByTestId('device-row-3001'));
      expect(waitCell).toHaveTextContent('刷机临界区保护中 · 手动中止 · 截止 3s');
      expect(row.getAllByTitle(/收尾触发：手动中止.*收尾截止 3s/)).toHaveLength(2);
      act(() => { vi.advanceTimersByTime(1000); });
      expect(waitCell).toHaveTextContent('截止 2s');
      act(() => { vi.advanceTimersByTime(1500); });
      expect(waitCell).toHaveTextContent('截止 已到期');
      expect(row.getAllByTitle(/收尾触发：手动中止.*收尾截止 已到期/)).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows pending claim SLA countdown in status tooltip', () => {
    const createdAt = new Date(Date.now() - 30_000).toISOString();
    const data: PlanRunDevicesPayload = {
      ...fixture,
      by_status: { all: 1, pending: 1 },
      devices: [
        {
          device_id: 10,
          device_serial: 'DEV-PEND',
          device_model: 'Pixel 8',
          host_id: 'host-101',
          job_id: 3010,
          job_status: 'PENDING',
          ui_status: 'pending',
          current_stage: 'pending',
          current_step: null,
          patrol_cycle_count: 0,
          patrol_success_cycle_count: 0,
          patrol_failed_cycle_count: 0,
          current_failure_streak: 0,
          next_retry_at: null,
          manual_action: null,
          log_signal_count: 0,
          last_heartbeat_at: null,
          started_at: null,
          created_at: createdAt,
          ended_at: null,
        },
      ],
    };
    renderInTableView({ data });
    const pill = screen.getByTestId('device-row-3010').querySelector('span[title]');
    expect(pill?.getAttribute('title')).toMatch(/90s 内未认领/);
    expect(pill?.getAttribute('title')).toMatch(/120s SLA/);
  });

  it('selects device on Enter key (keyboard access)', () => {
    const onSelect = vi.fn();
    renderInTableView({ onSelectDevice: onSelect });
    fireEvent.keyDown(screen.getByTestId('device-row-3002'), { key: 'Enter' });
    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ job_id: 3002 }),
    );
  });

  it('respects controlled viewMode and emits onViewModeChange', () => {
    const onViewModeChange = vi.fn();
    const { rerender } = renderWithClient(
      <DeviceOverview
        data={fixture}
        viewMode="grid"
        onViewModeChange={onViewModeChange}
      />,
    );
    // controlled grid → minimap cells, no table rows
    expect(screen.getByTestId('minimap-cell-3001')).toBeInTheDocument();
    expect(screen.queryByTestId('device-row-3001')).not.toBeInTheDocument();
    // clicking table-btn emits change but does NOT self-switch (controlled)
    fireEvent.click(screen.getByTestId('device-overview-table-btn'));
    expect(onViewModeChange).toHaveBeenCalledWith('table');
    expect(screen.queryByTestId('device-row-3001')).not.toBeInTheDocument();
    // parent flips the prop → table renders
    rerender(
      <DeviceOverview
        data={fixture}
        viewMode="table"
        onViewModeChange={onViewModeChange}
      />,
    );
    expect(screen.getByTestId('device-row-3001')).toBeInTheDocument();
  });
});

// ── 连接 / 执行 双维度 ────────────────────────────────────────────────────

/** 断连设备:link=offline、job 仍 RUNNING、UNKNOWN 且处于 grace 窗口内。 */
const disconnectedFixture: PlanRunDevicesPayload = {
  plan_run_id: 12,
  total: 1,
  by_status: { all: 1, unknown: 1 },
  by_link_status: { all: 1, offline: 1 },
  by_host: { 'host-101': 1 },
  devices: [
    {
      ...fixture.devices[0],
      job_id: 4001,
      device_serial: 'DEV-OFF',
      job_status: 'UNKNOWN',
      ui_status: 'unknown',
      job_exec_status: 'unknown',
      device_link_status: 'offline',
      grace_remaining_seconds: 180,
      status_reason: 'lease_expired',
    },
  ],
};

describe('DeviceOverview — 连接/执行 双维度', () => {
  it('tooltip 同时保留连接提示与 grace 倒计时，而非只显示连接提示', () => {
    const { container } = renderWithClient(
      <DeviceOverview data={disconnectedFixture} viewMode="table" />,
    );
    const tooltips = Array.from(container.querySelectorAll('[title]'))
      .map((el) => el.getAttribute('title') ?? '');
    // 早退版本会把 grace 倒计时整个吞掉 —— 断连设备恰恰最需要它
    const combined = tooltips.find((t) => t.includes('grace 剩余 180s'));
    expect(combined).toBeDefined();
    expect(combined).toContain('请检查 USB');
  });

  it('minimap 方块按执行维度着色，连接状态拼进 label', () => {
    renderWithClient(<DeviceOverview data={disconnectedFixture} />);
    const label = screen.getByTestId('minimap-cell-4001').getAttribute('aria-label') ?? '';
    expect(label).toContain('DEV-OFF');
    expect(label).toContain('已断开');   // 执行维度 unknown
    expect(label).toContain('离线');     // 连接维度 offline
  });

  it('渲染连接维度 chip 组并把选择回传父组件', () => {
    const onLink = vi.fn();
    renderWithClient(
      <DeviceOverview data={disconnectedFixture} onLinkFilterChange={onLink} />,
    );
    expect(screen.getByTestId('device-link-filter-offline')).toHaveTextContent('1');
    fireEvent.click(screen.getByTestId('device-link-filter-offline'));
    expect(onLink).toHaveBeenCalledWith('offline');
  });

  it('后端未返回 by_link_status 时不渲染连接 chip 组', () => {
    renderWithClient(<DeviceOverview data={fixture} onLinkFilterChange={vi.fn()} />);
    expect(screen.queryByTestId('device-link-filter-offline')).not.toBeInTheDocument();
    expect(screen.getByTestId('device-status-filter-running')).toBeInTheDocument();
  });
});

// ── #83：表格视图行虚拟化（minimap 保留全量）────────────────────────────────
//
// jsdom 没有布局引擎（`docs/development/testing.md` §4），所以这里**不声称**证明了
// 「滚动窗口在真机上落在哪」。被测的是**结构与语义**：过阈值才进虚拟层、进层后
// 表格体只渲染窗口内的行、facets 与 minimap 的全集语义不受影响。几何常量锁在
// `deviceTableVirtual.ts`，由 `tests/test_frontend_device_table_virtual_guard_83.py` 静态守卫。
vi.mock('@tanstack/react-virtual', () => {
  const ROW = 43;
  const VIEWPORT_ROWS = 12;
  return {
    useVirtualizer: ({ count, enabled }: { count: number; enabled?: boolean }) => {
      const n = enabled === false ? count : Math.min(count, VIEWPORT_ROWS);
      const items = Array.from({ length: n }, (_, i) => ({
        key: i,
        index: i,
        start: i * ROW,
        end: (i + 1) * ROW,
        size: ROW,
        lane: 0,
      }));
      return {
        getVirtualItems: () => items,
        getTotalSize: () => count * ROW,
        scrollToIndex: vi.fn(),
      };
    },
  };
});

function manyDevices(total: number): PlanRunDevicesPayload {
  const base = fixture.devices[0];
  return {
    plan_run_id: 12,
    total,
    by_status: { all: total, running: total },
    by_host: { 'host-101': total },
    devices: Array.from({ length: total }, (_, i) => ({
      ...base,
      device_id: i + 1,
      device_serial: `DEV-${String(i + 1).padStart(4, '0')}`,
      job_id: 9000 + i,
    })),
  };
}

describe('DeviceOverview 表格虚拟化（#83）', () => {
  function renderTableWithMany(total: number) {
    const big = manyDevices(total);
    const result = renderWithClient(<DeviceOverview data={big} />);
    fireEvent.click(screen.getByTestId('device-overview-table-btn'));
    return result;
  }

  function renderedRowCount(container: HTMLElement): number {
    return container.querySelectorAll('[data-testid^="device-row-"]').length;
  }

  it('超过阈值才进虚拟层：4 行仍走静态表格、不挂滚动容器', () => {
    const { container } = renderWithClient(<DeviceOverview data={fixture} />);
    fireEvent.click(screen.getByTestId('device-overview-table-btn'));
    expect(screen.queryByTestId('device-table-scroll')).not.toBeInTheDocument();
    expect(renderedRowCount(container)).toBe(4); // 静态路径逐行渲染，行为与改造前一致
  });

  it('500 行走虚拟层：只渲染窗口内的行，未渲染部分用两段空白垫片补回总高', () => {
    const { container } = renderTableWithMany(500);
    const scroller = screen.getByTestId('device-table-scroll');
    expect(scroller).toBeInTheDocument();
    expect(scroller.getAttribute('data-virtual')).toBe('true');
    expect(scroller.getAttribute('data-row-total')).toBe('500');
    expect(scroller.className).toMatch(/overflow-y-auto/);

    const rows = renderedRowCount(container);
    expect(rows).toBeGreaterThan(0);
    expect(rows).toBeLessThan(60); // 关键判据：DOM 行数与总数解耦（改造前 = 500）

    const spacers = Array.from(
      container.querySelectorAll<HTMLTableRowElement>('tbody > tr[aria-hidden="true"]'),
    );
    expect(spacers.length).toBeGreaterThan(0);
    // 底部垫片必须覆盖「未渲染的绝大部分行」——否则滚动条长度失真、滚到一半就到底
    const bottomPad = Math.max(
      ...spacers.map((el) => parseInt(el.style.height || '0', 10) || 0),
    );
    expect(bottomPad).toBeGreaterThan(400 * 43);
    expect(bottomPad).toBeLessThanOrEqual(500 * 43);
  });

  it('虚拟层不改 facets 口径：chip 仍显示全集总数（后端全集语义，前端不得二次统计）', () => {
    renderTableWithMany(500);
    expect(screen.getByTestId('device-status-filter-all')).toHaveTextContent('500');
    expect(screen.getByTestId('device-status-filter-running')).toHaveTextContent('500');
  });

  it('minimap 保留全量：方块阵每设备 1 节点，不跟着虚拟化（#83 的约束）', () => {
    const { container } = renderWithClient(<DeviceOverview data={manyDevices(500)} />);
    fireEvent.click(screen.getByTestId('device-overview-grid-btn'));
    expect(container.querySelectorAll('[data-testid^="minimap-cell-"]').length).toBe(500);
  });

  it('虚拟层里点行仍把设备回传给父组件（窗口内的行可点击）', () => {
    const onSelect = vi.fn();
    const big = manyDevices(500);
    renderWithClient(<DeviceOverview data={big} onSelectDevice={onSelect} />);
    fireEvent.click(screen.getByTestId('device-overview-table-btn'));
    fireEvent.click(screen.getByTestId('device-row-9000'));
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ job_id: 9000 }));
  });

  // #83 sticky 修复：虚拟层必须只有一个 scrollport。Table 原语自带的 overflow-auto
  // 包裹层若仍是滚动容器，sticky 的最近滚动祖先落在它身上（高度=内容高，永不滚动），
  // 表头钉不住——见真浏览器几何验证（tests 守卫锁的是这里的 class 语义）。
  it('虚拟层把 Table 内层包裹降为 overflow-visible（sticky 绑到外层滚动视口）', () => {
    const { container } = renderTableWithMany(500);
    const wrapper = container.querySelector<HTMLElement>(
      '[data-slot="table-scroll-container"]',
    );
    expect(wrapper).not.toBeNull();
    expect(wrapper!.className).toMatch(/overflow-visible/);
    expect(wrapper!.className).not.toMatch(/overflow-auto/);
  });

  it('静态路径保持内层 overflow-auto（原生滚动行为不变）', () => {
    const { container } = renderWithClient(<DeviceOverview data={fixture} />);
    fireEvent.click(screen.getByTestId('device-overview-table-btn'));
    const wrapper = container.querySelector<HTMLElement>(
      '[data-slot="table-scroll-container"]',
    );
    expect(wrapper).not.toBeNull();
    expect(wrapper!.className).toMatch(/overflow-auto/);
    expect(wrapper!.className).not.toMatch(/overflow-visible/);
  });
});

describe('B3-3 双视图分离：1,000 格全量 Minimap 与表格真分页', () => {
  it('Minimap 完整渲染 1,000 格、保留悬停精确异常条数、支持并集即时筛选且恢复全集', () => {
    const devices = Array.from({ length: 1000 }, (_, i) => ({
      job_id: 10000 + i,
      device_id: i + 1,
      device_serial: `SER-${String(i).padStart(4, '0')}`,
      host_id: i % 2 === 0 ? 'host-a' : 'host-b',
      job_exec_status: (i === 0 ? 'unknown' : i === 1 ? 'backoff' : 'running') as 'unknown' | 'backoff' | 'running',
      device_link_status: (i === 2 ? 'offline' : i === 3 ? 'adb_error' : 'online') as 'offline' | 'adb_error' | 'online',
      log_signal_count: i === 0 ? 7 : 0,
    }));
    const minimapData = {
      plan_run_id: 88,
      facets: {
        total: 1000,
        by_status: { all: 1000, running: 998, unknown: 1, backoff: 1 },
        by_link_status: { all: 1000, online: 998, offline: 1, adb_error: 1 },
        by_host: { 'host-a': 500, 'host-b': 500 },
      },
      hosts: { 'host-a': '机柜 A', 'host-b': '机柜 B' },
      stuck_job_ids: [],
      devices,
    };

    const { container, rerender } = renderWithClient(
      <DeviceOverview minimapData={minimapData} statusFilter="all" linkFilter="all" />,
    );
    expect(container.querySelectorAll('[data-testid^="minimap-cell-"]').length).toBe(1000);
    expect(screen.getByTestId('minimap-cell-10000')).toHaveAttribute(
      'aria-label',
      expect.stringContaining('异常 7'),
    );

    // 执行并集 lost_or_backoff → 命中 unknown(10000) + backoff(10001)
    rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <DeviceOverview minimapData={minimapData} statusFilter="lost_or_backoff" linkFilter="all" />
      </QueryClientProvider>,
    );
    expect(container.querySelectorAll('[data-testid^="minimap-cell-"]').length).toBe(2);

    // 连接异常并集 abnormal → 命中 offline(10002) + adb_error(10003)
    rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <DeviceOverview minimapData={minimapData} statusFilter="all" linkFilter="abnormal" />
      </QueryClientProvider>,
    );
    expect(container.querySelectorAll('[data-testid^="minimap-cell-"]').length).toBe(2);

    // 清空筛选恢复 1,000 格全集
    rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <DeviceOverview minimapData={minimapData} statusFilter="all" linkFilter="all" />
      </QueryClientProvider>,
    );
    expect(container.querySelectorAll('[data-testid^="minimap-cell-"]').length).toBe(1000);
  });

  it('表格视图渲染真分页栏（filtered_total / total 与 50/100/200 页容量）', () => {
    const onPageChange = vi.fn();
    const onPageSizeChange = vi.fn();
    renderWithClient(
      <DeviceOverview
        minimapData={{
          plan_run_id: 88,
          facets: {
            total: 200,
            by_status: { all: 200, running: 200 },
            by_link_status: { all: 200, online: 200 },
            by_host: { 'host-a': 200 },
          },
          hosts: { 'host-a': '机柜 A' },
          stuck_job_ids: [],
          devices: [],
        }}
        tableData={{
          ...fixture,
          total: 200,
          filtered_total: 75,
        }}
        viewMode="table"
        page={1}
        pageSize={50}
        onPageChange={onPageChange}
        onPageSizeChange={onPageSizeChange}
      />,
    );

    expect(screen.getByTestId('plan-run-devices-pagination')).toHaveTextContent(
      '第 1–4 / 匹配 75 台（总计 200 台）',
    );
    expect(screen.getByTestId('plan-run-page-indicator')).toHaveTextContent('1 / 2');

    fireEvent.click(screen.getByTestId('plan-run-next-page'));
    expect(onPageChange).toHaveBeenCalledWith(2);

    fireEvent.click(screen.getByTestId('plan-run-page-size-100'));
    expect(onPageSizeChange).toHaveBeenCalledWith(100);
  });

  it('highlights offline_failed_job_ids in red on Minimap and exposes abnormal link filter', () => {
    const onLinkFilterChange = vi.fn();
    renderWithClient(
      <DeviceOverview
        minimapData={{
          plan_run_id: 1747,
          facets: {
            total: 3,
            by_status: { all: 3, running: 2, finishing: 1 },
            by_link_status: { all: 3, online: 1, adb_error: 1, offline: 1 },
            by_host: { 'host-a': 3 },
          },
          hosts: { 'host-a': '机柜 A' },
          stuck_job_ids: [],
          offline_failed_job_ids: [210658, 210660],
          offline_expected: false,
          devices: [
            {
              job_id: 210658,
              device_id: 1288,
              device_serial: 'AUXMNX6A08000213',
              host_id: 'host-a',
              job_exec_status: 'running',
              device_link_status: 'adb_error',
              log_signal_count: 1,
            },
            {
              job_id: 210659,
              device_id: 1289,
              device_serial: 'AUXMNX6A08000214',
              host_id: 'host-a',
              job_exec_status: 'running',
              device_link_status: 'online',
              log_signal_count: 0,
            },
            {
              job_id: 210660,
              device_id: 1290,
              device_serial: 'FIN-OFFLINE',
              host_id: 'host-a',
              job_exec_status: 'finishing',
              device_link_status: 'offline',
              log_signal_count: 2,
            },
          ],
        }}
        viewMode="grid"
        onLinkFilterChange={onLinkFilterChange}
      />,
    );

    const failedCell = screen.getByTestId('minimap-cell-210658');
    expect(failedCell).toHaveAttribute('data-offline-failed', 'true');
    expect(failedCell.className).toContain('bg-destructive/90');
    expect(failedCell.getAttribute('aria-label')).toContain('长时间离线失败');

    const healthyCell = screen.getByTestId('minimap-cell-210659');
    expect(healthyCell).not.toHaveAttribute('data-offline-failed');
    expect(healthyCell.className).toContain('bg-warning');

    const finishingCell = screen.getByRole('button', { name: 'FIN-OFFLINE — 收尾中 · 离线 · 异常 2' });
    expect(finishingCell).toHaveAttribute('title', 'FIN-OFFLINE — 收尾中 · 离线 · 异常 2');
    expect(finishingCell).toHaveClass('bg-warning/70', 'border-destructive');
    expect(finishingCell).not.toHaveClass('bg-destructive/90');

    expect(screen.getByTestId('minimap-offline-failed-banner')).toHaveTextContent(
      '检测到 2 台设备长时间 ADB 离线异常',
    );
    fireEvent.click(screen.getByTestId('minimap-filter-offline-failed-btn'));
    expect(onLinkFilterChange).toHaveBeenCalledWith('abnormal');
  });

  it('does not mark offline cells red when offline_failed_job_ids is empty (e.g. power-cycle / aging DDR)', () => {
    renderWithClient(
      <DeviceOverview
        minimapData={{
          plan_run_id: 1758,
          facets: {
            total: 1,
            by_status: { all: 1, running: 1 },
            by_link_status: { all: 1, adb_error: 1 },
            by_host: { 'host-a': 1 },
          },
          hosts: { 'host-a': '机柜 A' },
          stuck_job_ids: [],
          offline_failed_job_ids: [],
          offline_expected: true,
          devices: [
            {
              job_id: 210700,
              device_id: 2300,
              device_serial: '0008NX26BE000001',
              host_id: 'host-a',
              job_exec_status: 'running',
              device_link_status: 'adb_error',
              log_signal_count: 0,
            },
          ],
        }}
        viewMode="grid"
      />,
    );

    const cell = screen.getByTestId('minimap-cell-210700');
    expect(cell).not.toHaveAttribute('data-offline-failed');
    expect(cell.className).toContain('bg-warning');
    expect(screen.queryByTestId('minimap-offline-failed-banner')).toBeNull();
  });
});
