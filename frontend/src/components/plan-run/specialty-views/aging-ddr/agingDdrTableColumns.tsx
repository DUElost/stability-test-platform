/**
 * Aging DDR 设备表专项扩展列 — 插槽 2（ADR-0079 D1.4 / #4467）。
 *
 * 为设备表声明 3 个高价值扩展列：DDR 结论、轮次进度、CSV 报告快捷下载。
 */

import { Download } from 'lucide-react';
import { STATUS_CHIP, TEXT } from '@/design-system';
import { cn } from '@/lib/utils';
import {
  specialtyResultsApi,
  type AgingDdrDeviceResult,
} from '@/utils/api/specialtyResults';
import type { SpecialtyTableColumn } from '../types';

export interface AgingDdrTableContext {
  runId: number;
  byJobId: ReadonlyMap<number, AgingDdrDeviceResult>;
}

function statusChipCls(status: string | null | undefined): string {
  if (status === 'PASS') return STATUS_CHIP.success;
  if (status === 'FAIL') return STATUS_CHIP.destructive;
  if (status === 'INCOMPLETE') return STATUS_CHIP.warning;
  return STATUS_CHIP.muted;
}

export const AGING_DDR_TABLE_COLUMNS: readonly SpecialtyTableColumn<AgingDdrTableContext>[] = [
  {
    id: 'aging_ddr_verdict',
    header: 'DDR 结论',
    align: 'left',
    renderCell: (device, ctx) => {
      const res = ctx.byJobId.get(device.job_id);
      if (!res?.final_status) {
        return <span className={cn('text-xs', TEXT.subtitle)}>—</span>;
      }
      return (
        <span
          data-testid={`ddr-col-verdict-${device.job_id}`}
          className={cn(
            'inline-flex items-center rounded-full px-1.5 py-px font-mono text-[11px] font-semibold',
            statusChipCls(res.final_status),
          )}
        >
          {res.final_status}
        </span>
      );
    },
  },
  {
    id: 'aging_ddr_rounds',
    header: '轮次',
    align: 'right',
    renderCell: (device, ctx) => {
      const res = ctx.byJobId.get(device.job_id);
      if (!res || res.current_module_pass == null) {
        return <span className={cn('font-mono text-xs', TEXT.subtitle)}>—</span>;
      }
      const label =
        res.module_pass_count != null
          ? `${res.current_module_pass}/${res.module_pass_count}`
          : String(res.current_module_pass);
      return (
        <span
          data-testid={`ddr-col-rounds-${device.job_id}`}
          className={cn('font-mono text-xs', TEXT.body)}
        >
          {label}
        </span>
      );
    },
  },
  {
    id: 'aging_ddr_report',
    header: '报告',
    align: 'right',
    renderCell: (device, ctx) => {
      const res = ctx.byJobId.get(device.job_id);
      if (!res?.has_csv) {
        return <span className={cn('text-xs', TEXT.subtitle)}>—</span>;
      }
      return (
        <a
          href={specialtyResultsApi.agingDdrArtifactDownloadUrl(ctx.runId, device.job_id, 'csv')}
          onClick={(e) => e.stopPropagation()}
          data-testid={`ddr-col-csv-${device.job_id}`}
          className="inline-flex items-center gap-0.5 text-xs text-primary underline-offset-2 hover:underline"
          title={res.csv_filename || '下载 Aging DDR CSV 报告'}
        >
          <Download className="h-3 w-3" />
          CSV
        </a>
      );
    },
  },
];
