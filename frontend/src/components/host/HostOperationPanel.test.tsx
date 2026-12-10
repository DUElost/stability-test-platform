import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import HostOperationPanel from '@/components/host/HostOperationPanel';
import type { HostOpItem } from '@/hooks/useHostOperations';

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

const ops: HostOpItem[] = [
  {
    hostId: 'h1',
    label: '192.0.2.103',
    kind: 'install',
    status: 'running',
    consoleRunId: 'con-1',
  },
  {
    hostId: 'h2',
    label: '192.0.2.116',
    kind: 'reinstall',
    status: 'success',
    consoleRunId: 'con-2',
  },
];

describe('HostOperationPanel', () => {
  it('shows summary counts and op rows', () => {
    render(
      <HostOperationPanel
        open
        ops={ops}
        onClose={vi.fn()}
        onTerminalStatus={vi.fn()}
      />,
    );
    expect(screen.getByTestId('host-operation-panel')).toBeInTheDocument();
    expect(screen.getByText('192.0.2.103')).toBeInTheDocument();
    expect(screen.getByText('192.0.2.116')).toBeInTheDocument();
    expect(screen.getByText('首次安装')).toBeInTheDocument();
    expect(screen.getByText('重新安装')).toBeInTheDocument();
  });

  it('forwards LiveConsole terminal status', () => {
    const onTerminal = vi.fn();
    render(
      <HostOperationPanel
        open
        ops={ops}
        onClose={vi.fn()}
        onTerminalStatus={onTerminal}
      />,
    );
    fireEvent.click(screen.getByTestId('mock-live-console-con-1').querySelector('button')!);
    expect(onTerminal).toHaveBeenCalledWith('h1', 'SUCCESS');
  });

  it('can collapse all consoles and keep them mounted hidden', () => {
    render(
      <HostOperationPanel
        open
        ops={ops}
        onClose={vi.fn()}
        onTerminalStatus={vi.fn()}
      />,
    );
    expect(screen.getByTestId('mock-live-console-con-1')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('host-op-collapse-all'));
    // still mounted (not removed from DOM) — parent uses hidden
    expect(screen.getByTestId('mock-live-console-con-1')).toBeInTheDocument();
    const row1 = screen.getByTestId('host-op-row-h1');
    // chevron should indicate collapsed (button still there)
    expect(row1.querySelector('button')).toBeTruthy();
  });

  it('expand all shows consoles for every host with consoleRunId', () => {
    render(
      <HostOperationPanel
        open
        ops={ops}
        onClose={vi.fn()}
        onTerminalStatus={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId('host-op-collapse-all'));
    fireEvent.click(screen.getByTestId('host-op-expand-all'));
    expect(screen.getByTestId('mock-live-console-con-1')).toBeInTheDocument();
    expect(screen.getByTestId('mock-live-console-con-2')).toBeInTheDocument();
  });

  it('shows hot-update title, kind label, and skipped count', () => {
    render(
      <HostOperationPanel
        open
        ops={[
          {
            hostId: 'h4',
            label: '192.0.2.88',
            kind: 'hot_update',
            status: 'skipped',
            error: '存在活跃 Job',
          },
          {
            hostId: 'h3',
            label: '192.0.2.87',
            kind: 'hot_update',
            status: 'running',
          },
        ]}
        onClose={vi.fn()}
        onTerminalStatus={vi.fn()}
      />,
    );
    expect(screen.getByText('热更新进度')).toBeInTheDocument();
    expect(screen.getByTestId('host-op-row-h3')).toHaveTextContent('热更新');
    expect(screen.getByTestId('host-op-row-h4')).toHaveTextContent('跳过');
    expect(screen.getByText('存在活跃 Job')).toBeInTheDocument();
    expect(screen.getByText('正在热更新…')).toBeInTheDocument();
  });

  it('calls onClose', () => {
    const onClose = vi.fn();
    render(
      <HostOperationPanel
        open
        ops={ops}
        onClose={onClose}
        onTerminalStatus={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByText('关闭'));
    expect(onClose).toHaveBeenCalled();
  });

  it('renders cancel only for in-flight install/reinstall ops and forwards hostId', () => {
    const onCancel = vi.fn();
    render(
      <HostOperationPanel
        open
        ops={[
          ...ops,
          {
            hostId: 'h5',
            label: '192.0.2.90',
            kind: 'hot_update',
            status: 'running',
          },
          {
            // #2255 残余：pending 是排队态（还没有 console run）——不渲染取消
            hostId: 'h7',
            label: '192.0.2.92',
            kind: 'install',
            status: 'pending',
          },
        ]}
        onClose={vi.fn()}
        onTerminalStatus={vi.fn()}
        onCancelInstall={onCancel}
      />,
    );
    fireEvent.click(screen.getByTestId('host-op-cancel-h1'));
    expect(onCancel).toHaveBeenCalledWith('h1');
    // 已终态（success）、热更新与排队（pending）都不渲染取消
    expect(screen.queryByTestId('host-op-cancel-h2')).toBeNull();
    expect(screen.queryByTestId('host-op-cancel-h5')).toBeNull();
    expect(screen.queryByTestId('host-op-cancel-h7')).toBeNull();
  });

  it('hides every cancel button when onCancelInstall is not provided', () => {
    render(
      <HostOperationPanel
        open
        ops={ops}
        onClose={vi.fn()}
        onTerminalStatus={vi.fn()}
      />,
    );
    expect(screen.queryByTestId('host-op-cancel-h1')).toBeNull();
  });

  it('renders canceled ops as 已取消 with a neutral chip', () => {
    render(
      <HostOperationPanel
        open
        ops={[
          {
            hostId: 'h6',
            label: '192.0.2.91',
            kind: 'reinstall',
            status: 'canceled',
          },
        ]}
        onClose={vi.fn()}
        onTerminalStatus={vi.fn()}
      />,
    );
    const row = screen.getByTestId('host-op-row-h6');
    expect(row).toHaveTextContent('已取消');
    // 取消 ≠ 失败：行内 chip 用中性色，不落红色（destructive）
    const chip = within(row).getByText('已取消');
    expect(chip.className).toContain('bg-muted');
    expect(chip.className).not.toContain('destructive');
    // 汇总把取消单独计数，不计入失败
    expect(screen.getByTestId('host-op-summary-canceled')).toHaveTextContent('已取消 1');
  });

  it('renders partial_failed / pending_verify summaries and capability outcome chips (B17-U3)', () => {
    render(
      <HostOperationPanel
        open
        ops={[
          {
            hostId: 'h-block',
            label: 'host-blocked',
            kind: 'hot_update',
            status: 'partial_failed',
            error: '代码已对齐，主机能力未就绪：usb_net MISSING_MANAGEMENT_CREDS',
            capabilityOutcomes: {
              usb_net: {
                capability_id: 'usb_net',
                target_state: 'enabled',
                status: 'blocked',
                error_code: 'MISSING_MANAGEMENT_CREDS',
                missing_items: ['ansible-playbook', 'sshpass'],
              },
            },
          },
          {
            hostId: 'h-pv',
            label: 'host-pv',
            kind: 'hot_update',
            status: 'pending_verify',
            error: '代码已对齐，主机能力待心跳核验',
            consoleRunId: 'con-pv',
          },
        ]}
        onClose={vi.fn()}
        onTerminalStatus={vi.fn()}
      />,
    );

    expect(screen.getByTestId('host-op-summary-partial-failed')).toHaveTextContent('未就绪/阻塞 1');
    expect(screen.getByTestId('host-op-summary-pending-verify')).toHaveTextContent('待核验 1');
    expect(screen.getByTestId('host-op-outcomes-h-block')).toHaveTextContent(
      'usb_net: MISSING_MANAGEMENT_CREDS [ansible-playbook, sshpass]',
    );
    expect(screen.getByTestId('host-op-row-h-pv')).toHaveTextContent('待核验');
  });
});
