/**
 * USB 供电档位与运行期最低电量阈值和纯函数工具（#4468 / ADR-0079 D4）。
 */

/** 主板直插标准 USB SDP 限流阈值（≤500mA 在 Aging DDR / GPU 等重负载下易净放电）。 */
export const LOW_USB_POWER_MA_THRESHOLD = 500;

/** Job 运行期最低电量预警阈值（≤15% 提示排查低电/UVLO 风险）。 */
export const LOW_MIN_BATTERY_THRESHOLD = 15;

export function isLowUsbPowerMa(currentMaxMa: number | null | undefined): boolean {
  return currentMaxMa != null && currentMaxMa > 0 && currentMaxMa <= LOW_USB_POWER_MA_THRESHOLD;
}

export function isLowMinBattery(minBatteryLevel: number | null | undefined): boolean {
  return minBatteryLevel != null && minBatteryLevel <= LOW_MIN_BATTERY_THRESHOLD;
}

export function formatUsbPowerText(
  currentMaxMa: number | null | undefined,
  powerType?: string | null,
): string {
  if (currentMaxMa == null || currentMaxMa <= 0) {
    return powerType ? powerType : '—';
  }
  const base = `${currentMaxMa}mA`;
  return powerType ? `${base} · ${powerType}` : base;
}
