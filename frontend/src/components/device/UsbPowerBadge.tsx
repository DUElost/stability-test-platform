/**
 * 设备 USB 供电档位与 Job 运行期最低电量通用徽标组件（#4468 / ADR-0079 D4）。
 *
 * 属于平台底座级环境遥测：所有专项与设备管理页共享同一语义阈值与文案，
 * 避免事后电量回充至 70% 时掩盖长稳重负载期间的低电 UVLO 根因。
 */

import { BatteryWarning, Zap } from 'lucide-react';
import { STATUS_CHIP, TEXT } from '@/design-system';
import { cn } from '@/lib/utils';
import { formatDateTimeShort } from '@/utils/format';
import { isLowMinBattery, isLowUsbPowerMa } from './usbPower';

export function UsbPowerBadge({
  currentMaxMa,
  powerType,
  compact = false,
  testId = 'usb-power-badge',
}: {
  currentMaxMa?: number | null;
  powerType?: string | null;
  compact?: boolean;
  testId?: string;
}) {
  if (currentMaxMa == null || currentMaxMa <= 0) {
    if (compact) return null;
    return <span className={cn('text-xs', TEXT.subtitle)}>—</span>;
  }

  const low = isLowUsbPowerMa(currentMaxMa);
  const title = low
    ? `USB 供电上限 ${currentMaxMa}mA${powerType ? ` (${powerType})` : ''} — 低流端口（典型为主板直插 SDP），Aging DDR / GPU 等长稳满载易净放电触发 UVLO，建议接入 1500mA 工业 Hub 口`
    : `USB 供电上限 ${currentMaxMa}mA${powerType ? ` (${powerType})` : ''}`;

  return (
    <span
      data-testid={testId}
      data-low-power={low ? 'true' : 'false'}
      title={title}
      className={cn(
        'inline-flex items-center gap-0.5 whitespace-nowrap rounded-full font-mono font-medium',
        compact ? 'px-1.5 py-px text-[10px]' : 'px-2 py-0.5 text-[11px]',
        low ? STATUS_CHIP.warning : STATUS_CHIP.muted,
      )}
    >
      <Zap className={compact ? 'h-2.5 w-2.5 shrink-0' : 'h-3 w-3 shrink-0'} />
      <span>{currentMaxMa}mA</span>
      {!compact && powerType ? <span className="opacity-80">· {powerType}</span> : null}
      {!compact && low ? <span className="ml-0.5 font-sans font-semibold">低流</span> : null}
    </span>
  );
}

export function MinBatteryBadge({
  minBatteryLevel,
  minBatteryAt,
  compact = false,
  testId = 'min-battery-badge',
}: {
  minBatteryLevel?: number | null;
  minBatteryAt?: string | null;
  compact?: boolean;
  testId?: string;
}) {
  if (minBatteryLevel == null) {
    if (compact) return null;
    return <span className={cn('text-xs', TEXT.subtitle)}>—</span>;
  }

  const low = isLowMinBattery(minBatteryLevel);
  const timeText = minBatteryAt ? formatDateTimeShort(minBatteryAt) : null;
  const title = low
    ? `本次 Job 运行期最低电量曾跌至 ${minBatteryLevel}%${timeText ? `（${timeText}）` : ''}，存在低电/UVLO 断电风险`
    : `本次 Job 运行期最低电量 ${minBatteryLevel}%${timeText ? `（${timeText}）` : ''}`;

  return (
    <span
      data-testid={testId}
      data-low-battery={low ? 'true' : 'false'}
      title={title}
      className={cn(
        'inline-flex items-center gap-0.5 whitespace-nowrap rounded-full font-mono font-medium',
        compact ? 'px-1.5 py-px text-[10px]' : 'px-2 py-0.5 text-[11px]',
        low ? STATUS_CHIP.destructive : STATUS_CHIP.muted,
      )}
    >
      {low && <BatteryWarning className={compact ? 'h-2.5 w-2.5 shrink-0' : 'h-3 w-3 shrink-0'} />}
      <span>最低 {minBatteryLevel}%</span>
      {!compact && timeText ? (
        <span className="ml-0.5 font-normal opacity-80">· {timeText}</span>
      ) : null}
    </span>
  );
}
