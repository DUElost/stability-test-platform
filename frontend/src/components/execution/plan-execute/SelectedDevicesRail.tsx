import { ALERT_BOX, TEXT } from '@/design-system/tokens';
import { isLowUsbPowerMa } from '@/components/device/usbPower';
import { cn } from '@/lib/utils';
import type { ReadinessDevice } from '@/utils/planExecuteReadiness';
import type { SelectionProjectAttributionSummary } from './planExecutePlanOptions';
import type { PlanExecutePreset } from './planExecutePresets';
import { SelectedMinimap } from './SelectedMinimap';
import { SelectionPresets } from './SelectionPresets';

interface SelectedDevicesRailProps {
  devices: ReadinessDevice[];
  readinessByDeviceId: Map<number, { ready: boolean; reasons: string[] }>;
  hostMap: Map<string, { ip?: string | null; name?: string | null }>;
  highlightId?: number | null;
  attributionSummary?: SelectionProjectAttributionSummary | null;
  presets: PlanExecutePreset[];
  onLocate: (deviceId: number) => void;
  onRemove: (deviceId: number) => void;
  onCopySerials: () => void;
  onDownloadCsv: () => void;
  onSavePreset: (name: string) => void;
  onApplyPreset: (preset: PlanExecutePreset) => void;
  onDeletePreset: (presetId: string) => void;
}

/** 选机工作台右栏：已选 Minimap + 项目预设预检 + 导出 + 个人方案（对齐 mockup 三栏壳）。 */
export function SelectedDevicesRail({
  devices,
  readinessByDeviceId,
  hostMap,
  highlightId,
  attributionSummary,
  presets,
  onLocate,
  onRemove,
  onCopySerials,
  onDownloadCsv,
  onSavePreset,
  onApplyPreset,
  onDeletePreset,
}: SelectedDevicesRailProps) {
  const lowPowerDevices = devices.filter((d) => isLowUsbPowerMa(d.usb_current_max_ma));
  return (
    <aside
      className="flex h-full min-h-0 flex-col overflow-hidden rounded-lg border bg-card shadow-none"
      data-testid="selected-devices-rail"
    >
      <div className="flex items-center justify-between gap-2 border-b px-3 py-2.5">
        <span className="text-sm font-semibold">已选集</span>
        <span className="rounded-full bg-muted px-2 py-0.5 text-xs font-medium tabular-nums">
          {devices.length}
        </span>
      </div>
      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-3">
        {lowPowerDevices.length > 0 && (
          <div
            data-testid="selection-low-usb-power-warning"
            className={cn(
              'rounded-lg px-2.5 py-2 text-[11px] leading-relaxed',
              ALERT_BOX.warning,
            )}
          >
            <div className="font-semibold">
              含 {lowPowerDevices.length} 台 500mA 低流 USB 口设备
            </div>
            <p className="mt-0.5 opacity-90">
              Aging DDR / GPU 等长稳满载专项在 500mA 主板直插口易净放电触发 UVLO，建议改插 1500mA 工业 Hub 口。
            </p>
          </div>
        )}
        {attributionSummary ? (
          <div
            data-testid="selection-project-attribution"
            data-outcome={attributionSummary.outcome}
            className={cn(
              'rounded-lg px-2.5 py-2 text-[11px] leading-relaxed',
              attributionSummary.outcome === 'device_derived_ready' ||
                attributionSummary.outcome === 'plan_bound_match'
                ? ALERT_BOX.info
                : ALERT_BOX.warning,
            )}
          >
            {attributionSummary.outcome === 'device_derived_ready' ? (
              <>
                <div className="font-semibold">通用方案 · 单项目推导就绪</div>
                <p className="mt-0.5 opacity-90">
                  有效设备（{attributionSummary.evaluatedCount} 台）均归属{' '}
                  <span className="font-mono font-medium">{attributionSummary.derivedProjectKey}</span>
                  ，归属满足自动推导前置，实际预设命中以服务端预览裁决为准。
                </p>
              </>
            ) : attributionSummary.outcome === 'plan_bound_match' ? (
              <>
                <div className="font-semibold">匹配方案绑定项目</div>
                <p className="mt-0.5 opacity-90">
                  有效设备（{attributionSummary.evaluatedCount} 台）均归属{' '}
                  <span className="font-mono font-medium">{attributionSummary.boundProjectKey}</span>。
                </p>
              </>
            ) : attributionSummary.outcome === 'all_serial_conflict' ? (
              <>
                <div className="font-semibold">所选设备均为序列号冲突态</div>
                <p className="mt-0.5 opacity-90">
                  已选 {attributionSummary.excludedSuspectCount} 台均触发 #2649 冲突，无法派发，请调整选机。
                </p>
              </>
            ) : (
              <>
                <div className="font-semibold">
                  {attributionSummary.isGenericPlan ? '跨项目/未归属混选 · 将回退默认' : '含非绑定项目设备 · 将回退默认'}
                </div>
                <p className="mt-0.5 opacity-90">
                  {attributionSummary.mappedProjectKeys.length > 0
                    ? `涉及项目：${attributionSummary.mappedProjectKeys.join(', ')}`
                    : ''}
                  {attributionSummary.unmappedCount > 0
                    ? `${attributionSummary.mappedProjectKeys.length > 0 ? ' · ' : ''}未归属 ${attributionSummary.unmappedCount} 台`
                    : ''}
                  ；预览时将安全回退脚本默认与步骤覆写（skipped_device_mismatch）。
                </p>
              </>
            )}
            {attributionSummary.excludedSuspectCount > 0 &&
              attributionSummary.outcome !== 'all_serial_conflict' ? (
              <p className="mt-0.5 opacity-80">
                已排除 {attributionSummary.excludedSuspectCount} 台序列号冲突设备进行归属预判。
              </p>
            ) : null}
          </div>
        ) : null}
        <p className={cn('text-[11px] leading-4', TEXT.subtitle)}>
          点方块 = 定位高亮 · hover 右上 ✕ 才移除
        </p>
        <SelectedMinimap
          embedded
          devices={devices}
          readinessByDeviceId={readinessByDeviceId}
          hostMap={hostMap}
          highlightId={highlightId}
          onLocate={onLocate}
          onRemove={onRemove}
          onCopySerials={onCopySerials}
          onDownloadCsv={onDownloadCsv}
        />
        <SelectionPresets
          embedded
          presets={presets}
          selectedCount={devices.length}
          onSave={onSavePreset}
          onApply={onApplyPreset}
          onDelete={onDeletePreset}
        />
      </div>
    </aside>
  );
}
