import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { HostDetailDrawer } from './HostDetailDrawer';
import type { HostTableData } from '@/components/network/ExpandableHostTable';

const mocks = vi.hoisted(() => ({
  getCapabilities: vi.fn(),
  updatePolicy: vi.fn(),
  converge: vi.fn(),
  capStatus: vi.fn(),
  rollback: vi.fn(),
}));

vi.mock('@/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      hostCapabilities: {
        get: mocks.getCapabilities,
        updatePolicy: mocks.updatePolicy,
        converge: mocks.converge,
        status: mocks.capStatus,
        rollback: mocks.rollback,
      },
    },
  };
});

vi.mock('@/components/console/LiveConsole', () => ({
  default: ({
    consoleRunId,
    onStatusChange,
  }: {
    consoleRunId: string;
    onStatusChange?: (s: string) => void;
  }) => (
    <div data-testid={`mock-live-console-${consoleRunId}`}>
      <button type="button" onClick={() => onStatusChange?.('SUCCESS')}>
        finish
      </button>
    </div>
  ),
}));

const sampleHost: HostTableData = {
  id: 'h-drawer-1',
  name: 'Lab-53',
  ip: '192.168.15.53',
  status: 'ONLINE',
  agent_installed: true,
  agent_code_sync_status: 'matched',
  agent_capabilities: ['flash'],
  health_probe: {
    uhubctl_status: 'unavailable',
  },
};

const baseMatrix = {
  host_id: 'h-drawer-1',
  agent_capabilities: ['flash'],
  active_console_run_id: null,
  active_room: null,
  capabilities: [
    {
      capability_id: 'usb_net',
      display_name: 'USB 反向供网 (usb_net)',
      target_state: 'enabled' as const,
      convergence_stage: 'missing',
      reported: false,
      ready: false,
      policy_version: 1,
      allowed_usb_ports: ['1-1.2'],
      allowed_egresses: ['direct'],
      usbnet_max_devices: 4,
      target_version: 'usbnet/grant-v1',
      missing_items: ['stp-agent-priv', 'dnsmasq-base'],
      rollback_available: true,
      verify_pubkey_configured: true,
    },
    {
      capability_id: 'flash',
      display_name: '刷机前置环境 (flash)',
      target_state: 'enabled' as const,
      convergence_stage: 'ready',
      reported: true,
      ready: true,
      policy_version: 1,
      target_version: 'flash-prereqs-v1',
      missing_items: [],
      rollback_available: false,
      verify_pubkey_configured: true,
    },
  ],
};

function renderDrawer(onCapabilitiesUpdated = vi.fn()) {
  return render(
    <HostDetailDrawer
      host={sampleHost}
      onClose={vi.fn()}
      isAdmin
      onCapabilitiesUpdated={onCapabilitiesUpdated}
      reasonLabels={{}}
      usbKernelErrorLabels={{}}
      probeTopologyLabels={{}}
      probeVerdictLabels={{}}
      formatHeartbeatLabel={(v) => v ?? '—'}
    />,
  );
}

describe('HostDetailDrawer capability management (B17-U3)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.getCapabilities.mockResolvedValue(baseMatrix);
    mocks.updatePolicy.mockResolvedValue({
      ...baseMatrix.capabilities[0],
      allowed_usb_ports: ['1-1.2', '1-1.3'],
      usbnet_max_devices: 8,
      policy_version: 2,
    });
    mocks.converge.mockResolvedValue({
      ok: true,
      host_id: 'h-drawer-1',
      dry_run: true,
      needs_converge: true,
      capability_status: 'in_progress',
      capability_outcomes: {
        usb_net: {
          capability_id: 'usb_net',
          target_state: 'enabled',
          status: 'pending_converge',
          error_code: null,
          missing_items: ['stp-agent-priv'],
          message: 'queued',
        },
      },
    });
    mocks.capStatus.mockResolvedValue({
      host_id: 'h-drawer-1',
      status: 'running',
      console_run_id: 'con-rb-1',
      console_status: 'RUNNING',
      console_found: true,
    });
    mocks.rollback.mockResolvedValue({
      ok: true,
      host_id: 'h-drawer-1',
      capability_id: 'usb_net',
      status: 'running',
      console_run_id: 'con-rb-1',
      room: 'console:con-rb-1',
      message: 'capability rollback started',
    });
  });

  it('renders capability matrix with target_state, reported, readiness, missing_items and removes legacy flash-prereqs copy', async () => {
    renderDrawer();

    const section = await screen.findByTestId('host-capabilities-h-drawer-1');
    expect(section).toHaveTextContent('usb_net');
    expect(section).toHaveTextContent('未补齐');
    expect(section).toHaveTextContent('心跳未上报');
    expect(screen.getByTestId('host-cap-missing-usb_net')).toHaveTextContent('stp-agent-priv');
    expect(section).toHaveTextContent('flash');
    expect(section).toHaveTextContent('已就绪');
    expect(section).toHaveTextContent('心跳已上报');
    expect(screen.queryByText(/可点刷机前置补装/)).not.toBeInTheDocument();
  });

  it('supports per-host policy editing and notifies parent on save', async () => {
    const onUpdated = vi.fn();
    renderDrawer(onUpdated);

    await screen.findByTestId('host-cap-card-usb_net');
    fireEvent.click(screen.getByTestId('host-cap-edit-usb_net'));

    fireEvent.change(screen.getByTestId('host-cap-usbnet-ports-input'), {
      target: { value: '1-1.2, 1-1.3' },
    });
    fireEvent.change(screen.getByTestId('host-cap-usbnet-max-devices-input'), {
      target: { value: '8' },
    });
    fireEvent.click(screen.getByTestId('host-cap-save-usb_net'));

    await waitFor(() =>
      expect(mocks.updatePolicy).toHaveBeenCalledWith('h-drawer-1', 'usb_net', {
        target_state: 'enabled',
        allowed_usb_ports: ['1-1.2', '1-1.3'],
        usbnet_max_devices: 8,
        allowed_egresses: ['direct'],
      }),
    );
    expect(onUpdated).toHaveBeenCalledWith('h-drawer-1');
  });

  it('supports dry_run precheck and live RunConsole convergence', async () => {
    renderDrawer();
    await screen.findByTestId('host-cap-card-usb_net');

    fireEvent.click(screen.getByTestId('host-cap-dry-run'));
    await waitFor(() => expect(screen.getByTestId('host-cap-dry-run-result')).toBeInTheDocument());
    expect(mocks.converge).toHaveBeenCalledWith('h-drawer-1', {
      capabilities: ['usb_net', 'flash'],
      dry_run: true,
    });

    mocks.converge.mockResolvedValueOnce({
      ok: true,
      host_id: 'h-drawer-1',
      capability_status: 'in_progress',
      console_run_id: 'con-conv-9',
      room: 'console:con-conv-9',
      status: 'running',
      capability_outcomes: {},
    });
    fireEvent.click(screen.getByTestId('host-cap-converge'));
    expect(await screen.findByTestId('mock-live-console-con-conv-9')).toBeInTheDocument();
  });

  it('shows explicit DB-unchanged notice for controlled rollback and attaches RunConsole', async () => {
    renderDrawer();
    await screen.findByTestId('host-cap-rollback-usb_net');

    fireEvent.click(screen.getByTestId('host-cap-rollback-usb_net'));
    const confirmBox = screen.getByTestId('host-cap-rollback-confirm-box-usb_net');
    expect(confirmBox).toHaveTextContent('仅回退远端配置，不改写 DB 策略 target_state');
    expect(confirmBox).toHaveTextContent('若需停止下次收敛请同步调整策略');

    fireEvent.change(screen.getByTestId('host-cap-rollback-reason-usb_net'), {
      target: { value: 'L4 rollback drill' },
    });
    fireEvent.click(screen.getByTestId('host-cap-rollback-submit-usb_net'));

    await waitFor(() =>
      expect(mocks.rollback).toHaveBeenCalledWith('h-drawer-1', 'usb_net', {
        reason: 'L4 rollback drill',
      }),
    );
    expect(await screen.findByTestId('mock-live-console-con-rb-1')).toBeInTheDocument();
  });
});
