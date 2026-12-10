import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import DeviceBulkActionBar from './DeviceBulkActionBar';

const handlers = {
  onSelectAllFiltered: vi.fn(),
  onEditTags: vi.fn(),
  onCopySerials: vi.fn(),
  onExport: vi.fn(),
  onClear: vi.fn(),
};

describe('DeviceBulkActionBar', () => {
  it('renders nothing without a selection', () => {
    const { container } = render(
      <DeviceBulkActionBar
        selectedCount={0}
        filteredCount={10}
        selectedFilteredCount={0}
        {...handlers}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it('#2600：计数带分母——页选（50）与全量（546）不再同形', () => {
    render(
      <DeviceBulkActionBar
        selectedCount={50}
        filteredCount={546}
        selectedFilteredCount={50}
        {...handlers}
      />,
    );
    const bar = screen.getByTestId('device-bulk-action-bar');
    // 只报「已选择 50 台设备」时看不出还有 496 台没选——分母必须写出来
    expect(bar).toHaveTextContent('已选择 50 / 546 台设备');
    expect(screen.getByTestId('device-select-all-filtered')).toHaveTextContent(
      '选择全部筛选结果 (546)',
    );
  });

  it('#2600：已全选筛选结果时不再提示补齐入口（分母仍在）', () => {
    render(
      <DeviceBulkActionBar
        selectedCount={546}
        filteredCount={546}
        selectedFilteredCount={546}
        {...handlers}
      />,
    );
    expect(screen.getByTestId('device-bulk-action-bar')).toHaveTextContent('已选择 546 / 546 台设备');
    expect(screen.queryByTestId('device-select-all-filtered')).not.toBeInTheDocument();
  });

  it('shows contextual actions and all-filtered selection', async () => {
    const user = userEvent.setup();
    const onSelectAllFiltered = vi.fn();
    render(
      <DeviceBulkActionBar
        selectedCount={2}
        filteredCount={12}
        selectedFilteredCount={2}
        statusSummary="空闲 1 · 离线 1"
        canEditTags
        canSwipeTrail
        {...handlers}
        onSelectAllFiltered={onSelectAllFiltered}
      />,
    );

    expect(screen.getByTestId('device-bulk-action-bar')).toHaveClass('fixed', 'bottom-4');
    expect(screen.getByText('空闲 1 · 离线 1')).toBeInTheDocument();
    expect(screen.getByTestId('device-bulk-tags')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('device-select-all-filtered'));
    expect(onSelectAllFiltered).toHaveBeenCalledOnce();

    await user.click(screen.getByTestId('device-bulk-more'));
    expect(screen.getByTestId('device-bulk-swipe-trail-on')).toBeInTheDocument();
    expect(screen.getByTestId('device-bulk-swipe-trail-off')).toBeInTheDocument();
  });

  it('invokes swipe-trail callbacks for admin buttons inside more menu', async () => {
    const user = userEvent.setup();
    const onSwipeTrailOn = vi.fn();
    const onSwipeTrailOff = vi.fn();
    render(
      <DeviceBulkActionBar
        selectedCount={3}
        filteredCount={3}
        selectedFilteredCount={3}
        canSwipeTrail
        {...handlers}
        onSwipeTrailOn={onSwipeTrailOn}
        onSwipeTrailOff={onSwipeTrailOff}
      />,
    );
    await user.click(screen.getByTestId('device-bulk-more'));
    await user.click(screen.getByTestId('device-bulk-swipe-trail-on'));
    await user.click(screen.getByTestId('device-bulk-more'));
    await user.click(screen.getByTestId('device-bulk-swipe-trail-off'));
    expect(onSwipeTrailOn).toHaveBeenCalledOnce();
    expect(onSwipeTrailOff).toHaveBeenCalledOnce();
  });

  it('hides swipe-trail buttons without canSwipeTrail', async () => {
    const user = userEvent.setup();
    render(
      <DeviceBulkActionBar
        selectedCount={1}
        filteredCount={1}
        selectedFilteredCount={1}
        {...handlers}
      />,
    );
    await user.click(screen.getByTestId('device-bulk-more'));
    expect(screen.queryByTestId('device-bulk-swipe-trail-on')).not.toBeInTheDocument();
    expect(screen.queryByTestId('device-bulk-swipe-trail-off')).not.toBeInTheDocument();
    expect(screen.queryByTestId('device-bulk-skip-oobe')).not.toBeInTheDocument();
    expect(screen.queryByTestId('device-bulk-shutdown')).not.toBeInTheDocument();
    expect(screen.queryByTestId('device-bulk-silence-on')).not.toBeInTheDocument();
    expect(screen.queryByTestId('device-bulk-silence-off')).not.toBeInTheDocument();
  });

  it('renders quick skip OOBE directly below swipe-trail-off and invokes callback', async () => {
    const user = userEvent.setup();
    const onSkipOobe = vi.fn();
    render(
      <DeviceBulkActionBar
        selectedCount={2}
        filteredCount={2}
        selectedFilteredCount={2}
        canSwipeTrail
        canSkipOobe
        {...handlers}
        onSkipOobe={onSkipOobe}
      />,
    );
    await user.click(screen.getByTestId('device-bulk-more'));
    const swipeOff = screen.getByTestId('device-bulk-swipe-trail-off');
    const skipOobe = screen.getByTestId('device-bulk-skip-oobe');
    expect(skipOobe).toHaveTextContent('快捷跳过OOBE');
    // 顺序约束：「快捷跳过OOBE」紧跟在「关闭滑动留痕」下方
    expect(
      swipeOff.compareDocumentPosition(skipOobe) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    await user.click(skipOobe);
    expect(onSkipOobe).toHaveBeenCalledOnce();
  });

  it('shows pending label and disables skip OOBE item while running', async () => {
    const user = userEvent.setup();
    render(
      <DeviceBulkActionBar
        selectedCount={1}
        filteredCount={1}
        selectedFilteredCount={1}
        canSkipOobe
        skipOobePending
        {...handlers}
      />,
    );
    await user.click(screen.getByTestId('device-bulk-more'));
    const skipOobe = screen.getByTestId('device-bulk-skip-oobe');
    expect(skipOobe).toHaveTextContent('跳过中…');
    expect(skipOobe).toHaveAttribute('aria-disabled', 'true');
  });

  it('renders quick shutdown below skip OOBE and handles pending state', async () => {
    const user = userEvent.setup();
    const onShutdown = vi.fn();
    const { rerender } = render(
      <DeviceBulkActionBar
        selectedCount={2}
        filteredCount={2}
        selectedFilteredCount={2}
        canSkipOobe
        canShutdown
        {...handlers}
        onShutdown={onShutdown}
      />,
    );
    await user.click(screen.getByTestId('device-bulk-more'));
    const skipOobe = screen.getByTestId('device-bulk-skip-oobe');
    const shutdown = screen.getByTestId('device-bulk-shutdown');
    expect(shutdown).toHaveTextContent('快捷设备关机');
    expect(
      skipOobe.compareDocumentPosition(shutdown) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    await user.click(shutdown);
    expect(onShutdown).toHaveBeenCalledOnce();

    rerender(
      <DeviceBulkActionBar
        selectedCount={2}
        filteredCount={2}
        selectedFilteredCount={2}
        canSkipOobe
        canShutdown
        shutdownPending
        {...handlers}
        onShutdown={onShutdown}
      />,
    );
    await user.click(screen.getByTestId('device-bulk-more'));
    const pendingShutdown = screen.getByTestId('device-bulk-shutdown');
    expect(pendingShutdown).toHaveTextContent('关机中…');
    expect(pendingShutdown).toHaveAttribute('aria-disabled', 'true');
  });

  it('renders silence on/off below skip OOBE and invokes callbacks', async () => {
    const user = userEvent.setup();
    const onSilenceOn = vi.fn();
    const onSilenceOff = vi.fn();
    render(
      <DeviceBulkActionBar
        selectedCount={2}
        filteredCount={2}
        selectedFilteredCount={2}
        canSkipOobe
        canSilence
        {...handlers}
        onSilenceOn={onSilenceOn}
        onSilenceOff={onSilenceOff}
      />,
    );
    await user.click(screen.getByTestId('device-bulk-more'));
    const skipOobe = screen.getByTestId('device-bulk-skip-oobe');
    const silenceOn = screen.getByTestId('device-bulk-silence-on');
    const silenceOff = screen.getByTestId('device-bulk-silence-off');
    expect(silenceOn).toHaveTextContent('设备静音');
    expect(silenceOff).toHaveTextContent('取消静音');
    expect(
      skipOobe.compareDocumentPosition(silenceOn) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    await user.click(silenceOn);
    expect(onSilenceOn).toHaveBeenCalledOnce();
    await user.click(screen.getByTestId('device-bulk-more'));
    await user.click(screen.getByTestId('device-bulk-silence-off'));
    expect(onSilenceOff).toHaveBeenCalledOnce();
  });

  it('renders bulk USB-Net enable/disable items inside more menu and invokes callbacks', async () => {
    const user = userEvent.setup();
    const onEnable = vi.fn();
    const onDisable = vi.fn();
    render(
      <DeviceBulkActionBar
        selectedCount={2}
        filteredCount={2}
        selectedFilteredCount={2}
        canUsbNet
        onUsbNetEnable={onEnable}
        onUsbNetDisable={onDisable}
        {...handlers}
      />,
    );
    await user.click(screen.getByTestId('device-bulk-more'));
    const enableBtn = screen.getByTestId('device-bulk-usbnet-enable');
    const disableBtn = screen.getByTestId('device-bulk-usbnet-disable');
    expect(enableBtn).toHaveTextContent('开启 USB 供网');
    expect(disableBtn).toHaveTextContent('关闭 USB 供网');
    await user.click(enableBtn);
    await user.click(screen.getByTestId('device-bulk-more'));
    await user.click(screen.getByTestId('device-bulk-usbnet-disable'));
    expect(onEnable).toHaveBeenCalledOnce();
    expect(onDisable).toHaveBeenCalledOnce();
  });

  it('B19 W2-U2: 主区平铺按钮严格 ≤ 4 个，且普通用户可点击「发起测试」，超写上限时禁用', async () => {
    const user = userEvent.setup();
    const onLaunchTest = vi.fn();
    const { rerender } = render(
      <DeviceBulkActionBar
        selectedCount={3}
        filteredCount={10}
        selectedFilteredCount={3}
        canEditTags
        canAssignProject
        canUsbNet
        canSwipeTrail
        canSkipOobe
        canShutdown
        canSilence
        canRetire
        onLaunchTest={onLaunchTest}
        {...handlers}
      />,
    );

    const primaryContainer = screen.getByTestId('device-bulk-primary-actions');
    const flatActionButtons = Array.from(primaryContainer.querySelectorAll('button')).filter(
      (btn) => btn.getAttribute('data-testid') !== 'device-bulk-more',
    );
    expect(flatActionButtons.length).toBeLessThanOrEqual(4);
    expect(flatActionButtons.map((b) => b.getAttribute('data-testid'))).toEqual([
      'device-bulk-launch-test',
      'device-bulk-tags',
      'device-bulk-assign-project',
      'device-bulk-export',
    ]);

    // 普通用户（非 admin）同样可点击发起测试
    rerender(
      <DeviceBulkActionBar
        selectedCount={2}
        filteredCount={10}
        selectedFilteredCount={2}
        canEditTags={false}
        canAssignProject={false}
        onLaunchTest={onLaunchTest}
        {...handlers}
      />,
    );
    const launchBtn = screen.getByTestId('device-bulk-launch-test');
    expect(launchBtn).not.toBeDisabled();
    await user.click(launchBtn);
    expect(onLaunchTest).toHaveBeenCalledOnce();

    // 跨页超出单次写上限时禁用发起测试
    rerender(
      <DeviceBulkActionBar
        selectedCount={600}
        filteredCount={600}
        selectedFilteredCount={600}
        selectionScope="all_filtered"
        writeLimitExceeded
        writeMaxAllowed={500}
        onLaunchTest={onLaunchTest}
        {...handlers}
      />,
    );
    expect(screen.getByTestId('device-bulk-launch-test')).toBeDisabled();
  });

});
