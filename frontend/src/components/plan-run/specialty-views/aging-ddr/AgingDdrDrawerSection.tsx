/**
 * Aging DDR 单机抽屉专项详情与产物区 — 插槽 3（ADR-0079 / #4467）。
 *
 * 复用 `planRunKeys.agingDdrResults(runId)` 缓存，零额外往返展示单机的
 * 最终判定、轮次进度、`/cache/ddr_test_flag`、错误信息及受控 CSV/JSON 下载按钮。
 */

import { useQuery } from '@tanstack/react-query';
import { Download, FileJson, FileSpreadsheet, Layers } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ALERT_BOX, STATUS_CHIP, TEXT } from '@/design-system';
import { cn } from '@/lib/utils';
import { planRunKeys } from '@/utils/api/queryKeys';
import { specialtyResultsApi } from '@/utils/api/specialtyResults';
import type { SpecialtyDrawerSlotProps } from '../types';

function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || bytes <= 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function finalStatusChipClass(status: string | null | undefined): string {
  if (status === 'PASS') return STATUS_CHIP.success;
  if (status === 'FAIL') return STATUS_CHIP.destructive;
  if (status === 'INCOMPLETE') return STATUS_CHIP.warning;
  return STATUS_CHIP.muted;
}

export default function AgingDdrDrawerSection({ runId, jobId }: SpecialtyDrawerSlotProps) {
  const q = useQuery({
    queryKey: planRunKeys.agingDdrResults(runId),
    queryFn: () => specialtyResultsApi.getAgingDdrRunSummary(runId),
    enabled: runId > 0 && jobId > 0,
    staleTime: 15_000,
  });

  const item = q.data?.devices?.find((d) => d.job_id === jobId) ?? null;

  return (
    <div
      className="mt-4 rounded-lg border border-border/80 bg-muted/20 p-3"
      data-testid="aging-ddr-drawer-section"
    >
      <div className="mb-2 flex items-center justify-between gap-2">
        <span className={cn('inline-flex items-center gap-1.5 text-xs font-semibold', TEXT.heading)}>
          <Layers className="h-3.5 w-3.5 text-primary" />
          Aging DDR 专项结果与报告
        </span>
        {item?.final_status && (
          <span
            data-testid="aging-ddr-drawer-status"
            className={cn(
              'inline-flex items-center rounded-full px-2 py-0.5 font-mono text-[11px] font-semibold',
              finalStatusChipClass(item.final_status),
            )}
          >
            {item.final_status}
          </span>
        )}
      </div>

      {q.isLoading ? (
        <p className={cn('text-xs', TEXT.subtitle)}>加载 Aging DDR 结果…</p>
      ) : !item || item.source === 'none' ? (
        <p className={cn('text-xs', TEXT.subtitle)} data-testid="aging-ddr-drawer-empty">
          尚未收到该设备的 aging_ddr_finish 结构化收尾结果。
        </p>
      ) : (
        <div className="space-y-2.5 text-xs">
          <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5">
            <div>
              <dt className={cn('text-[11px]', TEXT.subtitle)}>轮次进度</dt>
              <dd className={cn('font-mono font-semibold', TEXT.heading)} data-testid="aging-ddr-drawer-rounds">
                {item.current_module_pass != null && item.module_pass_count != null
                  ? `${item.current_module_pass} / ${item.module_pass_count}`
                  : item.current_module_pass != null
                  ? String(item.current_module_pass)
                  : '—'}
              </dd>
            </div>
            <div>
              <dt className={cn('text-[11px]', TEXT.subtitle)}>报告结论</dt>
              <dd className={cn('font-mono', TEXT.body)}>
                {item.report_result || '—'}
                {item.stage_status ? ` · ${item.stage_status}` : ''}
              </dd>
            </div>
            <div>
              <dt className={cn('text-[11px]', TEXT.subtitle)}>DDR Flag</dt>
              <dd className={cn('font-mono break-all', TEXT.body)} data-testid="aging-ddr-drawer-flag">
                {item.ddr_test_flag || '（空）'}
              </dd>
            </div>
            <div>
              <dt className={cn('text-[11px]', TEXT.subtitle)}>重启计数</dt>
              <dd className={cn('font-mono', TEXT.body)}>
                {item.current_reboot_count != null ? String(item.current_reboot_count) : '—'}
              </dd>
            </div>
          </dl>

          {item.last_error && (
            <div
              data-testid="aging-ddr-drawer-error"
              className={cn('rounded border-l-4 border-destructive px-2.5 py-1.5 text-[11px] break-words', ALERT_BOX.destructive)}
            >
              {item.last_error}
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 pt-1">
            {item.has_csv ? (
              <Button variant="outline" size="sm" className="h-7 text-xs" asChild>
                <a
                  href={specialtyResultsApi.agingDdrArtifactDownloadUrl(runId, jobId, 'csv')}
                  data-testid="aging-ddr-download-csv"
                >
                  <FileSpreadsheet className="mr-1 h-3.5 w-3.5 text-success" />
                  下载 CSV 报告
                  {item.csv_bytes ? (
                    <span className={cn('ml-1 font-mono text-[10px]', TEXT.subtitle)}>
                      ({formatBytes(item.csv_bytes)})
                    </span>
                  ) : null}
                </a>
              </Button>
            ) : (
              <span className={cn('text-[11px]', TEXT.subtitle)}>无 CSV 报告</span>
            )}
            {item.has_detail_json && (
              <Button variant="outline" size="sm" className="h-7 text-xs" asChild>
                <a
                  href={specialtyResultsApi.agingDdrArtifactDownloadUrl(runId, jobId, 'json')}
                  data-testid="aging-ddr-download-json"
                >
                  <FileJson className="mr-1 h-3.5 w-3.5 text-primary" />
                  下载详情 JSON
                  <Download className="ml-1 h-3 w-3 opacity-70" />
                </a>
              </Button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
