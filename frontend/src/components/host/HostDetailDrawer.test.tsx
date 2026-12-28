import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { HostDetailDrawer } from './HostDetailDrawer';
import type { HostTableData } from '@/components/network/ExpandableHostTable';
import { ApiError, type HostCapabilityStatus } from '@/utils/api';

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const mocks = vi.hoisted(() => ({
  getCapabilities: vi.fn(),
  updatePolicy: vi.fn(),
  converge: vi.fn(),
  capStatus: vi.fn(),
  rollback: vi.fn(),
  listDevicesPage: vi.fn(),
}));

vi.mock('@/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/utils/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      devices: {
        ...actual.api.devices,
        listPage: mocks.listDevicesPage,
      },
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
    mocks.listDevicesPage.mockResolvedValue({ items: [], total: 0 });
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

    await screen.findByTestId('host-cap-card-usb_net');
    const section = screen.getByTestId('host-capabilities-h-drawer-1');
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

  afterEach(() => {
    vi.useRealTimers();
  });

  it('shows accurate #4542 DB-policy sync notice for controlled rollback and attaches RunConsole', async () => {
    renderDrawer();
    await screen.findByTestId('host-cap-rollback-usb_net');

    fireEvent.click(screen.getByTestId('host-cap-rollback-usb_net'));
    const confirmBox = screen.getByTestId('host-cap-rollback-confirm-box-usb_net');
    expect(confirmBox).toHaveTextContent('同步恢复对应的 DB 策略与 target_state');
    expect(confirmBox).not.toHaveTextContent('不改写 DB 策略 target_state');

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
    expect(screen.getByTestId('host-cap-message')).toHaveTextContent('同步恢复对应的 DB 策略与 target_state');
    expect(screen.getByTestId('host-cap-message')).not.toHaveTextContent('不改写 DB 策略 target_state');
  });

  it('drops stale policy save and late load responses when switching from host A to host B', async () => {
    const hostA: HostTableData = { ...sampleHost, id: 'h-A', name: 'Host-A', ip: '192.168.15.61' };
    const hostB: HostTableData = { ...sampleHost, id: 'h-B', name: 'Host-B', ip: '192.168.15.62' };

    const usbNetA: HostCapabilityStatus = {
      ...baseMatrix.capabilities[0],
      allowed_usb_ports: ['1-1.2'],
      usbnet_max_devices: 4,
    };
    const usbNetB: HostCapabilityStatus = {
      ...baseMatrix.capabilities[0],
      target_state: 'disabled',
      convergence_stage: 'disabled_by_policy',
      ready: true,
      missing_items: [],
      allowed_usb_ports: ['2-1.1'],
      usbnet_max_devices: 2,
    };
    const matrixA = {
      ...baseMatrix,
      host_id: 'h-A',
      capabilities: [usbNetA, baseMatrix.capabilities[1]],
    };
    const matrixB = {
      ...baseMatrix,
      host_id: 'h-B',
      capabilities: [usbNetB, baseMatrix.capabilities[1]],
    };

    const lateLoadA = createDeferred<typeof matrixA>();
    const lateSaveA = createDeferred<HostCapabilityStatus>();
    const saveB = createDeferred<HostCapabilityStatus>();
    const loadB = createDeferred<typeof matrixB>();
    let aGetCalls = 0;

    mocks.getCapabilities.mockImplementation((hostId: string) => {
      if (hostId === 'h-A') {
        aGetCalls += 1;
        return aGetCalls === 1 ? Promise.resolve(matrixA) : lateLoadA.promise;
      }
      if (hostId === 'h-B') {
        return loadB.promise;
      }
      return Promise.resolve(baseMatrix);
    });
    mocks.updatePolicy.mockImplementation((hostId: string) => {
      if (hostId === 'h-A') return lateSaveA.promise;
      return saveB.promise;
    });

    const onUpdated = vi.fn();
    const { rerender } = render(
      <HostDetailDrawer
        host={hostA}
        onClose={vi.fn()}
        isAdmin
        onCapabilitiesUpdated={onUpdated}
        reasonLabels={{}}
        usbKernelErrorLabels={{}}
        probeTopologyLabels={{}}
        probeVerdictLabels={{}}
        formatHeartbeatLabel={(v) => v ?? '—'}
      />,
    );

    await screen.findByTestId('host-capabilities-h-A');
    // Start a converge dry_run / explicit reload race? Wait: click dry_run and edit+save on A.
    fireEvent.click(screen.getByTestId('host-cap-edit-usb_net'));
    fireEvent.change(screen.getByTestId('host-cap-usbnet-ports-input'), {
      target: { value: '1-9.9' },
    });
    fireEvent.click(screen.getByTestId('host-cap-save-usb_net'));
    expect(mocks.updatePolicy).toHaveBeenCalledTimes(1);

    // Switch to host B while A's save is still in-flight; B's matrix resolves first.
    rerender(
      <HostDetailDrawer
        host={hostB}
        onClose={vi.fn()}
        isAdmin
        onCapabilitiesUpdated={onUpdated}
        reasonLabels={{}}
        usbKernelErrorLabels={{}}
        probeTopologyLabels={{}}
        probeVerdictLabels={{}}
        formatHeartbeatLabel={(v) => v ?? '—'}
      />,
    );

    await act(async () => {
      loadB.resolve(matrixB);
    });

    const sectionB = await screen.findByTestId('host-capabilities-h-B');
    expect(sectionB).toHaveTextContent('按策略禁用');

    // Open B's policy editor before A's late responses arrive.
    fireEvent.click(screen.getByTestId('host-cap-edit-usb_net'));
    expect(screen.getByTestId('host-cap-usbnet-ports-input')).toHaveValue('2-1.1');

    // Late resolution of host A's updatePolicy & load must NOT overwrite B's state or close editor.
    await act(async () => {
      lateSaveA.resolve({
        ...usbNetA,
        allowed_usb_ports: ['1-9.9'],
        policy_version: 9,
      });
      lateLoadA.resolve(matrixA);
    });

    expect(screen.getByTestId('host-capabilities-h-B')).toHaveTextContent('按策略禁用');
    expect(screen.getByTestId('host-cap-usbnet-ports-input')).toHaveValue('2-1.1');
    expect(screen.queryByTestId('host-cap-message')).not.toBeInTheDocument();
    expect(onUpdated).not.toHaveBeenCalledWith('h-A');
    expect(aGetCalls).toBe(1);

    // Editing and saving on B writes B's payload, never A's ports.
    fireEvent.change(screen.getByTestId('host-cap-usbnet-ports-input'), {
      target: { value: '2-2.2' },
    });
    fireEvent.click(screen.getByTestId('host-cap-save-usb_net'));
    expect(mocks.updatePolicy).toHaveBeenLastCalledWith('h-B', 'usb_net', {
      target_state: 'disabled',
      allowed_usb_ports: ['2-2.2'],
      usbnet_max_devices: 2,
      allowed_egresses: ['direct'],
    });

    await act(async () => {
      saveB.resolve({
        ...usbNetB,
        allowed_usb_ports: ['2-2.2'],
      });
    });
    await waitFor(() => expect(onUpdated).toHaveBeenCalledWith('h-B'));
    expect(onUpdated).not.toHaveBeenCalledWith('h-A');
  });

  it('cancels in-flight polling and ignores late status/dry_run results across host switches', async () => {
    vi.useFakeTimers();
    const hostA: HostTableData = { ...sampleHost, id: 'h-poll-A', name: 'Poll-A', ip: '192.168.15.71' };
    const hostB: HostTableData = { ...sampleHost, id: 'h-poll-B', name: 'Poll-B', ip: '192.168.15.72' };

    const pollADeferred = createDeferred<{
      host_id: string;
      status: string;
      console_run_id: string;
      console_status: string;
      console_found: boolean;
    }>();
    const dryRunADeferred = createDeferred<{
      ok: boolean;
      host_id: string;
      dry_run: boolean;
      needs_converge: boolean;
      capability_status: string;
      capability_outcomes: Record<string, unknown>;
    }>();

    mocks.getCapabilities.mockImplementation((hostId: string) =>
      Promise.resolve({ ...baseMatrix, host_id: hostId }),
    );
    mocks.converge.mockImplementation((hostId: string, body: { dry_run?: boolean }) => {
      if (hostId === 'h-poll-A' && body.dry_run) {
        return dryRunADeferred.promise;
      }
      return Promise.resolve({
        ok: true,
        host_id: hostId,
        capability_status: 'in_progress',
        console_run_id: 'con-poll-A',
        room: 'console:con-poll-A',
        status: 'running',
        capability_outcomes: {},
      });
    });
    mocks.capStatus.mockImplementation((hostId: string) => {
      if (hostId === 'h-poll-A') {
        return pollADeferred.promise;
      }
      return Promise.resolve({
        host_id: hostId,
        status: 'idle',
        console_run_id: null,
        console_status: null,
        console_found: false,
      });
    });

    const onUpdated = vi.fn();
    const { rerender } = render(
      <HostDetailDrawer
        host={hostA}
        onClose={vi.fn()}
        isAdmin
        onCapabilitiesUpdated={onUpdated}
        reasonLabels={{}}
        usbKernelErrorLabels={{}}
        probeTopologyLabels={{}}
        probeVerdictLabels={{}}
        formatHeartbeatLabel={(v) => v ?? '—'}
      />,
    );

    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByTestId('host-capabilities-h-poll-A')).toBeInTheDocument();

    // 1) Start dry_run on host A and switch to host B before dry_run settles.
    fireEvent.click(screen.getByTestId('host-cap-dry-run'));
    rerender(
      <HostDetailDrawer
        host={hostB}
        onClose={vi.fn()}
        isAdmin
        onCapabilitiesUpdated={onUpdated}
        reasonLabels={{}}
        usbKernelErrorLabels={{}}
        probeTopologyLabels={{}}
        probeVerdictLabels={{}}
        formatHeartbeatLabel={(v) => v ?? '—'}
      />,
    );
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByTestId('host-capabilities-h-poll-B')).toBeInTheDocument();

    await act(async () => {
      dryRunADeferred.resolve({
        ok: true,
        host_id: 'h-poll-A',
        dry_run: true,
        needs_converge: true,
        capability_status: 'partial_failed',
        capability_outcomes: {},
      });
      await Promise.resolve();
    });
    expect(screen.queryByTestId('host-cap-dry-run-result')).not.toBeInTheDocument();

    // 2) Start RunConsole converge + polling on host B, trigger in-flight status(), then switch back to A.
    const pollBDeferred = createDeferred<{
      host_id: string;
      status: string;
      console_run_id: string;
      console_status: string;
      console_found: boolean;
    }>();
    mocks.capStatus.mockImplementation((hostId: string) => {
      if (hostId === 'h-poll-B') {
        return pollBDeferred.promise;
      }
      return pollADeferred.promise;
    });

    fireEvent.click(screen.getByTestId('host-cap-converge'));
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByTestId('mock-live-console-con-poll-A')).toBeInTheDocument();

    // Trigger first status poll tick for host B so status('h-poll-B') is in-flight.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(mocks.capStatus).toHaveBeenCalledWith('h-poll-B');

    // Switch back to host A while host B's poll is still pending.
    rerender(
      <HostDetailDrawer
        host={hostA}
        onClose={vi.fn()}
        isAdmin
        onCapabilitiesUpdated={onUpdated}
        reasonLabels={{}}
        usbKernelErrorLabels={{}}
        probeTopologyLabels={{}}
        probeVerdictLabels={{}}
        formatHeartbeatLabel={(v) => v ?? '—'}
      />,
    );
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByTestId('host-capabilities-h-poll-A')).toBeInTheDocument();

    // Resolve host B's stale poll after switch back to host A.
    await act(async () => {
      pollBDeferred.resolve({
        host_id: 'h-poll-B',
        status: 'succeeded',
        console_run_id: 'con-poll-A',
        console_status: 'SUCCESS',
        console_found: false,
      });
      await Promise.resolve();
    });

    // Host A must not show host B's action banner or invoke updates for B.
    expect(screen.queryByTestId('host-cap-message')).not.toBeInTheDocument();
    expect(screen.queryByTestId('host-cap-dry-run-result')).not.toBeInTheDocument();
    expect(onUpdated).not.toHaveBeenCalled();

    // Advancing timers must not reschedule polls for host B.
    const statusCallsBefore = mocks.capStatus.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4500);
    });
    expect(mocks.capStatus.mock.calls.length).toBe(statusCallsBefore);
  });

  it('promotes host capabilities section above USB diagnostics, deduplicates capability title, and shortens confirmed_instance_id', async () => {
    mocks.getCapabilities.mockResolvedValueOnce({
      ...baseMatrix,
      capabilities: [
        baseMatrix.capabilities[0],
        {
          ...baseMatrix.capabilities[1],
          confirmed_at: '2026-12-12T08:00:00Z',
          confirmed_instance_id: 'abcdef1234567890fedcba0987654321',
        },
      ],
    });
    renderDrawer();

    const usbNetCard = await screen.findByTestId('host-cap-card-usb_net');
    const capSection = screen.getByTestId('host-capabilities-h-drawer-1');
    const usbSection = screen.getByTestId('host-usb-diagnostics-h-drawer-1');
    expect(capSection.compareDocumentPosition(usbSection) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    expect(usbNetCard).toHaveTextContent('usb_net');
    expect(usbNetCard).toHaveTextContent('USB 反向供网');
    expect(usbNetCard).not.toHaveTextContent('(usb_net)');

    const flashCard = screen.getByTestId('host-cap-card-flash');
    expect(flashCard).toHaveTextContent('(abcdef12)');
    expect(flashCard).not.toHaveTextContent('abcdef1234567890fedcba0987654321');
    expect(flashCard.querySelector('[title*="abcdef1234567890fedcba0987654321"]')).not.toBeNull();
  });

  it('clears stale dry_run result when toggling selected capabilities or saving policy', async () => {
    renderDrawer();
    await screen.findByTestId('host-cap-card-usb_net');

    // 1) Toggling capability chip clears stale dry_run banner
    fireEvent.click(screen.getByTestId('host-cap-dry-run'));
    await waitFor(() => expect(screen.getByTestId('host-cap-dry-run-result')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('host-cap-select-flash'));
    expect(screen.queryByTestId('host-cap-dry-run-result')).not.toBeInTheDocument();

    // 2) Saving policy clears stale dry_run banner
    fireEvent.click(screen.getByTestId('host-cap-dry-run'));
    await waitFor(() => expect(screen.getByTestId('host-cap-dry-run-result')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('host-cap-edit-usb_net'));
    fireEvent.click(screen.getByTestId('host-cap-save-usb_net'));
    await waitFor(() => expect(mocks.updatePolicy).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('host-cap-dry-run-result')).not.toBeInTheDocument();
  });

  it('lazy-loads online device usb_devpath suggestions in usb_net editor and toggles ports without duplicates', async () => {
    mocks.listDevicesPage.mockResolvedValueOnce({
      total: 2,
      items: [
        {
          id: 101,
          serial: 'SER-P532-01',
          model: 'P532AA',
          host_id: 'h-drawer-1',
          status: 'ONLINE',
          last_seen: null,
          tags: [],
          extra: { usb_devpath: '1-5.4.1' },
        },
        {
          id: 102,
          serial: 'SER-P532-02',
          model: 'P532AA',
          host_id: 'h-drawer-1',
          status: 'ONLINE',
          last_seen: null,
          tags: [],
          extra: { usb_devpath: '1-5.4.2' },
        },
      ],
    });
    renderDrawer();
    await screen.findByTestId('host-cap-card-usb_net');

    expect(mocks.listDevicesPage).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('host-cap-edit-usb_net'));
    await waitFor(() =>
      expect(mocks.listDevicesPage).toHaveBeenCalledWith({
        host_id: 'h-drawer-1',
        status: 'ONLINE',
        limit: 50,
        projection: 'full',
      }),
    );

    const suggestions = await screen.findByTestId('host-cap-usbnet-port-suggestions');
    expect(suggestions).toHaveTextContent('1-5.4.1');
    expect(suggestions).toHaveTextContent('1-5.4.2');

    const port1Chip = screen.getByTestId('host-cap-usbnet-port-chip-1-5.4.1');
    expect(port1Chip).toHaveAttribute('title', 'SER-P532-01 (P532AA)');

    // Click appends port to existing '1-1.2'
    fireEvent.click(port1Chip);
    expect(screen.getByTestId('host-cap-usbnet-ports-input')).toHaveValue('1-1.2, 1-5.4.1');

    // Clicking again toggles it back off
    fireEvent.click(port1Chip);
    expect(screen.getByTestId('host-cap-usbnet-ports-input')).toHaveValue('1-1.2');
  });

  it('auto-attaches LiveConsole when converge throws ApiError(409) with details.console_run_id (#4606)', async () => {
    mocks.converge.mockRejectedValueOnce(
      new ApiError('HTTP_409', 'capability convergence already in progress', {
        status: 409,
        details: {
          message: 'capability convergence already in progress',
          console_run_id: 'rc-1',
        },
      }),
    );

    renderDrawer();
    await screen.findByTestId('host-cap-card-usb_net');

    fireEvent.click(screen.getByTestId('host-cap-converge'));

    expect(await screen.findByTestId('mock-live-console-rc-1')).toBeInTheDocument();
    expect(screen.getByTestId('host-cap-message')).toHaveTextContent('已自动附着（RunConsole rc-1）');
    expect(screen.queryByTestId('host-cap-error')).not.toBeInTheDocument();
  });

  it('auto-attaches LiveConsole when converge throws ApiError(409) carrying console_run_id in responseData.detail (#4606)', async () => {
    mocks.converge.mockRejectedValueOnce(
      new ApiError('HTTP_409', 'capability convergence already in progress', {
        status: 409,
        responseData: {
          detail: {
            message: 'capability convergence already in progress',
            console_run_id: 'rc-resp-2',
          },
        },
      }),
    );

    renderDrawer();
    await screen.findByTestId('host-cap-card-usb_net');

    fireEvent.click(screen.getByTestId('host-cap-converge'));

    expect(await screen.findByTestId('mock-live-console-rc-resp-2')).toBeInTheDocument();
  });

  it('blocks blind vpn save without egress_profiles.vpn and submits complete egress_profiles when configured (#4606)', async () => {
    renderDrawer();
    await screen.findByTestId('host-cap-card-usb_net');

    fireEvent.click(screen.getByTestId('host-cap-edit-usb_net'));
    expect(screen.queryByTestId('host-cap-usbnet-vpn-profile-panel')).not.toBeInTheDocument();

    // Toggle vpn egress on -> VPN profile configuration panel appears
    fireEvent.click(screen.getByTestId('host-cap-egress-vpn'));
    expect(screen.getByTestId('host-cap-usbnet-vpn-profile-panel')).toBeInTheDocument();

    // Saving without filling vpn profile must fail upfront without calling updatePolicy (prevents 422)
    fireEvent.click(screen.getByTestId('host-cap-save-usb_net'));
    expect(screen.getByTestId('host-cap-policy-error')).toHaveTextContent('egress_profiles.vpn');
    expect(mocks.updatePolicy).not.toHaveBeenCalled();

    // Overlapping subnet with default direct (10.200.0.0/22) is also blocked upfront
    fireEvent.change(screen.getByTestId('host-cap-vpn-subnet-input'), {
      target: { value: '10.200.1.0/24' },
    });
    fireEvent.change(screen.getByTestId('host-cap-vpn-dns-input'), {
      target: { value: '223.5.5.5' },
    });
    fireEvent.click(screen.getByTestId('host-cap-save-usb_net'));
    expect(screen.getByTestId('host-cap-policy-error')).toHaveTextContent('重叠');
    expect(mocks.updatePolicy).not.toHaveBeenCalled();

    // Valid non-overlapping VPN egress profile submits full direct + vpn egress_profiles
    fireEvent.change(screen.getByTestId('host-cap-vpn-subnet-input'), {
      target: { value: '10.200.4.0/22' },
    });
    fireEvent.change(screen.getByTestId('host-cap-vpn-dns-input'), {
      target: { value: '223.5.5.5, 223.6.6.6' },
    });
    fireEvent.change(screen.getByTestId('host-cap-vpn-uplink-input'), {
      target: { value: 'tun0' },
    });
    fireEvent.change(screen.getByTestId('host-cap-vpn-gateways-input'), {
      target: { value: '10.8.0.1' },
    });
    fireEvent.click(screen.getByTestId('host-cap-vpn-local-dns-checkbox'));
    fireEvent.click(screen.getByTestId('host-cap-save-usb_net'));

    await waitFor(() =>
      expect(mocks.updatePolicy).toHaveBeenCalledWith('h-drawer-1', 'usb_net', {
        target_state: 'enabled',
        allowed_usb_ports: ['1-1.2'],
        usbnet_max_devices: 4,
        allowed_egresses: ['direct', 'vpn'],
        egress_profiles: {
          direct: {
            bridge: 'br-stpusb-dir',
            subnet_cidr: '10.200.0.0/22',
            upstream_dns: ['223.5.5.5', '223.6.6.6'],
            uplink_iface: null,
            local_dns_forward: false,
            vpn_gateway_ips: [],
          },
          vpn: {
            bridge: 'br-stpusb-vpn',
            subnet_cidr: '10.200.4.0/22',
            upstream_dns: ['223.5.5.5', '223.6.6.6'],
            uplink_iface: 'tun0',
            local_dns_forward: true,
            vpn_gateway_ips: ['10.8.0.1'],
          },
        },
      }),
    );
  });

  it('pre-populates existing vpn egress_profiles when reopening usb_net policy editor (#4606)', async () => {
    mocks.getCapabilities.mockResolvedValueOnce({
      ...baseMatrix,
      capabilities: [
        {
          ...baseMatrix.capabilities[0],
          allowed_egresses: ['direct', 'vpn'],
          egress_profiles: {
            direct: {
              bridge: 'br-stpusb-dir',
              subnet_cidr: '10.201.0.0/22',
              upstream_dns: ['223.5.5.5'],
              uplink_iface: 'eth0',
              local_dns_forward: false,
              vpn_gateway_ips: [],
            },
            vpn: {
              bridge: 'br-stpusb-vpn',
              subnet_cidr: '10.201.4.0/22',
              upstream_dns: ['8.8.8.8'],
              uplink_iface: 'wg0',
              local_dns_forward: true,
              vpn_gateway_ips: ['10.9.0.1'],
            },
          },
        },
        baseMatrix.capabilities[1],
      ],
    });

    renderDrawer();
    await screen.findByTestId('host-cap-card-usb_net');
    fireEvent.click(screen.getByTestId('host-cap-edit-usb_net'));

    expect(screen.getByTestId('host-cap-vpn-subnet-input')).toHaveValue('10.201.4.0/22');
    expect(screen.getByTestId('host-cap-vpn-dns-input')).toHaveValue('8.8.8.8');
    expect(screen.getByTestId('host-cap-vpn-uplink-input')).toHaveValue('wg0');
    expect(screen.getByTestId('host-cap-vpn-gateways-input')).toHaveValue('10.9.0.1');
    expect(screen.getByTestId('host-cap-vpn-local-dns-checkbox')).toBeChecked();

    fireEvent.click(screen.getByTestId('host-cap-save-usb_net'));
    await waitFor(() =>
      expect(mocks.updatePolicy).toHaveBeenCalledWith(
        'h-drawer-1',
        'usb_net',
        expect.objectContaining({
          allowed_egresses: ['direct', 'vpn'],
          egress_profiles: expect.objectContaining({
            direct: expect.objectContaining({ subnet_cidr: '10.201.0.0/22', uplink_iface: 'eth0' }),
            vpn: expect.objectContaining({ subnet_cidr: '10.201.4.0/22', uplink_iface: 'wg0' }),
          }),
        }),
      ),
    );
  });
});
