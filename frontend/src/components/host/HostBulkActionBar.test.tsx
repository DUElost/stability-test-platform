import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import HostBulkActionBar from '@/components/host/HostBulkActionBar';

describe('HostBulkActionBar', () => {
  it('renders nothing when selected=0', () => {
    const { container } = render(
      <HostBulkActionBar
        counts={{ selected: 0, firstInstall: 0, reinstall: 0, hotUpdate: 0, flashPrereqs: 0 }}
        isAdmin
        onInstall={vi.fn()}
        onClear={vi.fn()}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it('shows first-install label and enables install when eligible', () => {
    const onInstall = vi.fn();
    render(
      <HostBulkActionBar
        counts={{ selected: 3, firstInstall: 2, reinstall: 0, hotUpdate: 1, flashPrereqs: 0 }}
        isAdmin
        onInstall={onInstall}
        onClear={vi.fn()}
      />,
    );
    expect(screen.getByTestId('host-bulk-action-bar')).toHaveClass('fixed', 'bottom-4');
    const btn = screen.getByTestId('host-bulk-install');
    expect(btn).toHaveTextContent('首次安装 (2)');
    expect(btn).not.toBeDisabled();
    fireEvent.click(btn);
    expect(onInstall).toHaveBeenCalled();
  });

  it('shows mixed install label and enables safe batch hot-update', () => {
    const onHotUpdate = vi.fn();
    render(
      <HostBulkActionBar
        counts={{ selected: 5, firstInstall: 2, reinstall: 1, hotUpdate: 2, flashPrereqs: 0 }}
        isAdmin
        onInstall={vi.fn()}
        onHotUpdate={onHotUpdate}
        onClear={vi.fn()}
      />,
    );
    expect(screen.getByTestId('host-bulk-install')).toHaveTextContent('安装 Agent (3)');
    expect(screen.getByText('首次安装 2 · 重新安装 1 · 在线 2')).toBeInTheDocument();
    const hot = screen.getByTestId('host-bulk-hot-update');
    expect(hot).not.toBeDisabled();
    fireEvent.click(hot);
    expect(onHotUpdate).toHaveBeenCalledOnce();
  });

  it('enables hot update for one selected online host', () => {
    const onHotUpdate = vi.fn();
    render(
      <HostBulkActionBar
        counts={{ selected: 1, firstInstall: 0, reinstall: 0, hotUpdate: 1, flashPrereqs: 0 }}
        isAdmin
        onInstall={vi.fn()}
        onHotUpdate={onHotUpdate}
        onClear={vi.fn()}
      />,
    );

    const hot = screen.getByTestId('host-bulk-hot-update');
    expect(hot).not.toBeDisabled();
    fireEvent.click(hot);
    expect(onHotUpdate).toHaveBeenCalledOnce();
  });

  it('disables install when no installable hosts', () => {
    render(
      <HostBulkActionBar
        counts={{ selected: 2, firstInstall: 0, reinstall: 0, hotUpdate: 2, flashPrereqs: 0 }}
        isAdmin
        onInstall={vi.fn()}
        onClear={vi.fn()}
      />,
    );
    expect(screen.getByTestId('host-bulk-install')).toBeDisabled();
  });

  it('shows progress and locks conflicting actions during batch hot-update', () => {
    render(
      <HostBulkActionBar
        counts={{ selected: 3, firstInstall: 1, reinstall: 0, hotUpdate: 2, flashPrereqs: 0 }}
        isAdmin
        hotUpdatePending
        hotUpdateProgressLabel="热更新 1/2"
        onInstall={vi.fn()}
        onHotUpdate={vi.fn()}
        onDelete={vi.fn()}
        onClear={vi.fn()}
      />,
    );

    expect(screen.getByTestId('host-bulk-hot-update')).toHaveTextContent('热更新 1/2');
    expect(screen.getByTestId('host-bulk-install')).toBeDisabled();
    expect(screen.getByTestId('host-bulk-delete')).toBeDisabled();
    expect(screen.getByTestId('host-bulk-clear')).toBeDisabled();
  });

  it('calls onClear', () => {
    const onClear = vi.fn();
    render(
      <HostBulkActionBar
        counts={{ selected: 1, firstInstall: 1, reinstall: 0, hotUpdate: 0, flashPrereqs: 0 }}
        isAdmin
        onInstall={vi.fn()}
        onClear={onClear}
      />,
    );
    fireEvent.click(screen.getByTestId('host-bulk-clear'));
    expect(onClear).toHaveBeenCalled();
  });

  it('offers explicit cross-page freeze button when page selection is smaller than filteredTotal', () => {
    const onSelectAllFiltered = vi.fn();
    render(
      <HostBulkActionBar
        counts={{ selected: 50, firstInstall: 10, reinstall: 5, hotUpdate: 35, flashPrereqs: 40 }}
        isAdmin
        selectionScope="page"
        filteredTotal={120}
        onSelectAllFiltered={onSelectAllFiltered}
        onInstall={vi.fn()}
        onClear={vi.fn()}
      />,
    );

    expect(screen.getByTestId('host-bulk-scope-badge')).toHaveTextContent('仅当前页');
    const btn = screen.getByTestId('host-bulk-select-all-filtered');
    expect(btn).toHaveTextContent('选中全部筛选结果 (120)');
    fireEvent.click(btn);
    expect(onSelectAllFiltered).toHaveBeenCalledOnce();
  });

  it('shows frozen cross-page badge in all_filtered mode', () => {
    render(
      <HostBulkActionBar
        counts={{ selected: 120, firstInstall: 20, reinstall: 10, hotUpdate: 90, flashPrereqs: 100 }}
        isAdmin
        selectionScope="all_filtered"
        filteredTotal={120}
        onInstall={vi.fn()}
        onClear={vi.fn()}
      />,
    );

    expect(screen.getByTestId('host-bulk-scope-badge')).toHaveTextContent('跨页已冻结');
    expect(screen.queryByTestId('host-bulk-select-all-filtered')).not.toBeInTheDocument();
  });

  it('removes legacy standalone flash-prereqs button and renders unified capability selector', () => {
    const onConverge = vi.fn();
    render(
      <HostBulkActionBar
        counts={{
          selected: 2,
          firstInstall: 0,
          reinstall: 0,
          hotUpdate: 2,
          capabilitiesConverge: 2,
        }}
        isAdmin
        onInstall={vi.fn()}
        onHotUpdate={vi.fn()}
        onConvergeCapabilities={onConverge}
        onClear={vi.fn()}
      />,
    );

    expect(screen.queryByTestId('host-bulk-flash-prereqs')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /刷机前置/ })).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('host-bulk-cap-toggle-flash'));
    fireEvent.click(screen.getByTestId('host-bulk-capabilities-converge'));
    expect(onConverge).toHaveBeenCalledWith(['usb_net']);
  });
});
