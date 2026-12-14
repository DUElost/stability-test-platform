import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { UsbPowerBadge, MinBatteryBadge } from './UsbPowerBadge';
import { isLowUsbPowerMa, isLowMinBattery } from './usbPower';

describe('UsbPowerBadge & MinBatteryBadge (#4468)', () => {
  it('classifies low USB power (<=500mA) vs high-current Hub ports (1500mA)', () => {
    expect(isLowUsbPowerMa(500)).toBe(true);
    expect(isLowUsbPowerMa(450)).toBe(true);
    expect(isLowUsbPowerMa(1500)).toBe(false);
    expect(isLowUsbPowerMa(null)).toBe(false);

    const { rerender } = render(<UsbPowerBadge currentMaxMa={500} powerType="USB" />);
    const badge = screen.getByTestId('usb-power-badge');
    expect(badge).toHaveAttribute('data-low-power', 'true');
    expect(badge).toHaveTextContent('500mA');
    expect(badge).toHaveTextContent('低流');

    rerender(<UsbPowerBadge currentMaxMa={1500} powerType="USB_CDP" />);
    const highBadge = screen.getByTestId('usb-power-badge');
    expect(highBadge).toHaveAttribute('data-low-power', 'false');
    expect(highBadge).toHaveTextContent('1500mA');
    expect(highBadge).not.toHaveTextContent('低流');
  });

  it('highlights low job min battery (<=15%) for UVLO diagnosis', () => {
    expect(isLowMinBattery(1)).toBe(true);
    expect(isLowMinBattery(15)).toBe(true);
    expect(isLowMinBattery(70)).toBe(false);
    expect(isLowMinBattery(null)).toBe(false);

    const { rerender } = render(
      <MinBatteryBadge minBatteryLevel={1} minBatteryAt="2026-12-11T22:28:23+08:00" />,
    );
    const low = screen.getByTestId('min-battery-badge');
    expect(low).toHaveAttribute('data-low-battery', 'true');
    expect(low).toHaveTextContent('最低 1%');

    rerender(<MinBatteryBadge minBatteryLevel={70} />);
    const ok = screen.getByTestId('min-battery-badge');
    expect(ok).toHaveAttribute('data-low-battery', 'false');
    expect(ok).toHaveTextContent('最低 70%');
  });
});
