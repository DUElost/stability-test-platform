import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { DeviceReturnDebtItem } from '@/utils/api/types';

const mockReturnDebts = vi.fn();
const mockReturnOverride = vi.fn();

vi.mock('@/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      devices: {
        ...actual.api.devices,
        returnDebts: (...args: unknown[]) => mockReturnDebts(...args),
        returnOverride: (...args: unknown[]) => mockReturnOverride(...args),
      },
    },
  };
});

import { DeviceReturnPanel } from './DeviceReturnPanel';

const DEBT: DeviceReturnDebtItem = {
  id: 11,
  family: 'power-cycle',
  source_kind: 'job',
  source_job_id: 9527,
  cause: 'not_executed',
  created_at: '2026-10-19T02:00:00Z',
};

function wrapper(children: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const RETURN_STATE = {
  'power-cycle': {
    state: 'debt',
    source: 'job',
    updated_at: '2026-10-19T02:00:00Z',
  },
  sleep: {
    state: 'unverified',
    source: 'override',
    updated_at: '2026-10-19T03:00:00Z',
  },
};

describe('DeviceReturnPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockReturnDebts.mockResolvedValue([DEBT]);
  });

  it('shows aggregate status, per-family state/source/time and open debts', async () => {
    render(wrapper(
      <DeviceReturnPanel deviceId={7} returnState={RETURN_STATE} isAdmin={false} />,
    ));
    expect(screen.getByTestId('device-return-summary-7')).toHaveTextContent('欠账');
    expect(screen.getByTestId('device-return-family-7-power-cycle')).toHaveTextContent('开关机');
    expect(screen.getByTestId('device-return-family-7-power-cycle')).toHaveTextContent('欠账');
    expect(screen.getByTestId('device-return-family-7-power-cycle')).toHaveTextContent('来源：job');
    expect(screen.getByTestId('device-return-family-7-power-cycle')).toHaveTextContent('更新：');
    expect(screen.getByTestId('device-return-family-7-sleep')).toHaveTextContent('未验证');
    expect(screen.getByTestId('device-return-family-7-sleep')).toHaveTextContent('来源：人工放行');
    expect(await screen.findByTestId('device-return-debt-11')).toHaveTextContent('开关机');
    expect(screen.getByTestId('device-return-debt-11')).toHaveTextContent('未执行');
    expect(screen.getByTestId('device-return-debt-11')).toHaveTextContent('来源：job #9527');
    expect(screen.getByTestId('device-return-debt-11')).toHaveTextContent('建立：');
  });

  it('shows uninitialized + empty debt state without errors (pre-activation)', async () => {
    mockReturnDebts.mockResolvedValue([]);
    render(wrapper(<DeviceReturnPanel deviceId={8} returnState={null} isAdmin={false} />));
    expect(screen.getByTestId('device-return-summary-8')).toHaveTextContent('未初始化');
    expect(screen.getByTestId('device-return-empty-8')).toHaveTextContent('暂不判定为已归还');
    expect(await screen.findByTestId('device-return-debts-empty-8')).toHaveTextContent('无未关闭条目');
  });

  it('shows unknown family/state as raw values', async () => {
    mockReturnDebts.mockResolvedValue([]);
    render(wrapper(
      <DeviceReturnPanel
        deviceId={9}
        returnState={{ 'new-family': { state: 'weird_state', source: 'new_source' } }}
        isAdmin={false}
      />,
    ));
    const row = screen.getByTestId('device-return-family-9-new-family');
    expect(row).toHaveTextContent('new-family');
    expect(row).toHaveTextContent('weird_state');
    expect(row).toHaveTextContent('来源：new_source');
  });

  it('hides the override entry for non-admin users', async () => {
    render(wrapper(<DeviceReturnPanel deviceId={7} returnState={RETURN_STATE} isAdmin={false} />));
    await screen.findByTestId('device-return-debt-11');
    expect(screen.queryByTestId('device-return-override-7')).not.toBeInTheDocument();
  });

  it('opens the admin override dialog and refreshes after a successful submit', async () => {
    mockReturnOverride.mockResolvedValue({
      device_id: 7,
      families: ['power-cycle'],
      closed_count: 1,
      debt_lease_released: true,
      open_debt_count: 0,
    });
    render(wrapper(<DeviceReturnPanel deviceId={7} returnState={RETURN_STATE} isAdmin />));
    await userEvent.click(screen.getByTestId('device-return-override-7'));
    expect(screen.getByTestId('return-override-dialog')).toBeInTheDocument();

    await userEvent.click(screen.getByLabelText('专项 开关机'));
    await userEvent.selectOptions(screen.getByLabelText('原因类别'), 'flashed');
    await userEvent.type(screen.getByLabelText('证据引用'), 'job-9527');
    await userEvent.click(screen.getByTestId('return-override-submit'));

    await waitFor(() => expect(mockReturnOverride).toHaveBeenCalledWith(7, {
      families: ['power-cycle'],
      reason_category: 'flashed',
      evidence_ref: 'job-9527',
    }));
    expect(await screen.findByTestId('return-override-result')).toHaveTextContent('已关闭 1 条欠账');
    expect(screen.getByTestId('return-override-result')).toHaveTextContent('已释放欠账租约');
    expect(screen.getByTestId('return-override-result')).toHaveTextContent('剩余 0 条');
  });

  it('renders usb_net / flash_integrity rows, aggregate badge, and capability/blocker hints', async () => {
    mockReturnDebts.mockResolvedValue([
      {
        id: 21,
        family: 'usb_net',
        source_kind: 'job',
        source_job_id: 1001,
        cause: 'failed',
        created_at: '2026-12-09T01:00:00Z',
        discharge_capability: 'auto_discharge',
        discharge_blocker_reason: null,
      },
      {
        id: 22,
        family: 'gpu',
        source_kind: 'job',
        source_job_id: 1002,
        cause: 'not_executed',
        created_at: '2026-12-09T01:05:00Z',
        discharge_capability: 'disarm_only_unverified',
        discharge_blocker_reason: 'combination_unverified',
      },
      {
        id: 23,
        family: 'flash_integrity',
        source_kind: 'job',
        source_job_id: 1003,
        cause: 'atomic_pre_register',
        created_at: '2026-12-09T01:10:00Z',
        discharge_capability: 'manual_override_only',
        discharge_blocker_reason: 'force_abort',
      },
      {
        id: 24,
        family: 'flash_integrity',
        source_kind: 'job',
        source_job_id: 1004,
        cause: 'atomic_pre_register',
        created_at: '2026-12-09T01:15:00Z',
        discharge_capability: 'remediation_flash',
        discharge_blocker_reason: null,
      },
    ]);
    render(
      wrapper(
        <DeviceReturnPanel
          deviceId={12}
          returnState={{
            'power-cycle': { state: 'returned', source: 'job' },
            sleep: { state: 'returned', source: 'job' },
            mtbf: { state: 'returned', source: 'job' },
            gpu: { state: 'debt', source: 'job' },
            monkey: { state: 'returned', source: 'job' },
            usb_net: { state: 'debt', source: 'job' },
            flash_integrity: { state: 'debt', source: 'job' },
          }}
          isAdmin={false}
        />,
      ),
    );

    expect(screen.getByTestId('device-return-summary-12')).toHaveTextContent('欠账');
    expect(screen.getByTestId('device-return-family-12-usb_net')).toHaveTextContent('USB 供网');
    expect(screen.getByTestId('device-return-family-12-flash_integrity')).toHaveTextContent('刷机完整性');

    const usbNetDebt = await screen.findByTestId('device-return-debt-21');
    expect(usbNetDebt).toHaveTextContent('USB 供网');
    expect(screen.getByTestId('device-return-debt-capability-21')).toHaveTextContent('可自动清偿');
    expect(screen.queryByTestId('device-return-debt-blocker-21')).not.toBeInTheDocument();

    const gpuDebt = screen.getByTestId('device-return-debt-22');
    expect(gpuDebt).toHaveTextContent('GPU');
    expect(screen.getByTestId('device-return-debt-capability-22')).toHaveTextContent(
      '可自动停服但机型未验证，需人工放行',
    );
    expect(screen.getByTestId('device-return-debt-blocker-22')).toHaveTextContent('阻断：机型组合未验证');

    const flashManualDebt = screen.getByTestId('device-return-debt-23');
    expect(flashManualDebt).toHaveTextContent('刷机完整性');
    expect(screen.getByTestId('device-return-debt-capability-23')).toHaveTextContent(
      '需确认无残留刷机进程后人工放行',
    );
    expect(screen.getByTestId('device-return-debt-blocker-23')).toHaveTextContent(
      '阻断：强制中止（force_abort）',
    );

    expect(screen.getByTestId('device-return-debt-capability-24')).toHaveTextContent(
      '可受控自动重刷恢复',
    );
  });

  it('passes open flash_integrity status to override dialog for D6.5 confirmation', async () => {
    mockReturnDebts.mockResolvedValue([
      {
        id: 31,
        family: 'flash_integrity',
        source_kind: 'job',
        source_job_id: 2001,
        cause: 'atomic_pre_register',
        created_at: '2026-12-09T02:00:00Z',
        discharge_capability: 'manual_override_only',
        discharge_blocker_reason: 'remediation_disabled',
      },
    ]);
    mockReturnOverride.mockResolvedValue({
      device_id: 15,
      families: ['flash_integrity'],
      closed_count: 1,
      debt_lease_released: true,
      open_debt_count: 0,
    });
    render(
      wrapper(
        <DeviceReturnPanel
          deviceId={15}
          returnState={{
            flash_integrity: { state: 'debt', source: 'job' },
          }}
          isAdmin
        />,
      ),
    );

    await screen.findByTestId('device-return-debt-31');
    await userEvent.click(screen.getByTestId('device-return-override-15'));
    await userEvent.click(screen.getByLabelText('专项 刷机完整性'));
    await userEvent.selectOptions(screen.getByLabelText('原因类别'), 'flashed');
    await userEvent.type(screen.getByLabelText('证据引用'), 'flash-job-2001');
    await userEvent.click(screen.getByTestId('return-override-flash-confirm'));
    await userEvent.click(screen.getByTestId('return-override-submit'));

    await waitFor(() =>
      expect(mockReturnOverride).toHaveBeenCalledWith(15, {
        families: ['flash_integrity'],
        reason_category: 'flashed',
        evidence_ref: 'flash-job-2001',
        confirm_no_residual_flash_process: true,
      }),
    );
  });
});
