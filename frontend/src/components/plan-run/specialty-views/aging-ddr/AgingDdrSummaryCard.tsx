/**
 * Aging DDR 专项摘要卡 — 插槽 1（ADR-0079 / #4467）。
 *
 * 消费 `GET /api/v1/plan-runs/{runId}/specialty-results/aging-ddr`，
 * 复用于 `RoundProgressCard` 原语，呈现实机轮次达成、PASS/FAIL/INCOMPLETE 与 CSV 报告归档数。
 */

import { useQuery } from '@tanstack/react-query';
import { Loader2 } from 'lucide-react';
import { PANEL, TEXT } from '@/design-system';
import { InlineError } from '@/components/ui/error-state';
import { planRunKeys } from '@/utils/api/queryKeys';
import { specialtyResultsApi } from '@/utils/api/specialtyResults';
import { cn } from '@/lib/utils';
import RoundProgressCard from '../primitives/RoundProgressCard';
import type { SpecialtySummarySlotProps } from '../types';

export default function AgingDdrSummaryCard({ runId }: SpecialtySummarySlotProps) {
  const q = useQuery({
    queryKey: planRunKeys.agingDdrResults(runId),
    queryFn: () => specialtyResultsApi.getAgingDdrRunSummary(runId),
    enabled: runId > 0,
    staleTime: 15_000,
  });

  if (q.isLoading) {
    return (
      <section
        data-testid="aging-ddr-summary-loading"
        className={cn(PANEL.root, 'flex items-center gap-2 px-4 py-3 text-xs', TEXT.subtitle)}
      >
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
        加载 Aging DDR 专项结果汇总…
      </section>
    );
  }

  if (q.isError || !q.data) {
    return (
      <section data-testid="aging-ddr-summary-error" className={cn(PANEL.root, 'p-3')}>
        <InlineError
          message="Aging DDR 专项结果汇总加载失败"
          onRetry={() => void q.refetch()}
        />
      </section>
    );
  }

  const data = q.data;
  const targetLabel = data.target_rounds ? `${data.target_rounds} 轮` : 'Aging DDR';

  return (
    <RoundProgressCard
      testId="aging-ddr-summary-card"
      title="Aging DDR 专项结果汇总"
      badge={targetLabel}
      subtitle="数据来源：aging_ddr_finish 结构化收尾与已登记报告产物（点选单机可在抽屉下载 CSV / JSON）"
      totalDevices={data.total_devices ?? 0}
      passCount={data.pass_count ?? 0}
      failCount={data.fail_count ?? 0}
      incompleteCount={data.incomplete_count ?? 0}
      noResultCount={data.no_result_count ?? 0}
      targetRounds={data.target_rounds}
      fullRoundsCompletedCount={data.full_rounds_completed_count ?? 0}
      roundDistribution={data.round_distribution ?? {}}
      artifactStats={{
        csvCount: data.csv_available_count ?? 0,
        jsonCount: data.json_available_count ?? 0,
      }}
    />
  );
}
