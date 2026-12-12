/**
 * 设备表专项扩展列装配 Hook — 插槽 2（ADR-0079 D1.4 / #4467）。
 *
 * 复用 `planRunKeys.agingDdrResults(runId)` React Query 缓存，
 * 非对应专项零网络请求并返回空扩展列。
 */

import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { planRunKeys } from '@/utils/api/queryKeys';
import {
  specialtyResultsApi,
  type AgingDdrDeviceResult,
} from '@/utils/api/specialtyResults';
import {
  AGING_DDR_TABLE_COLUMNS,
  type AgingDdrTableContext,
} from './aging-ddr/agingDdrTableColumns';
import type { SpecialtyTableColumn } from './types';

export interface ResolvedSpecialtyTableSlot {
  columns: readonly SpecialtyTableColumn[];
  context: unknown;
}

const EMPTY_SLOT: ResolvedSpecialtyTableSlot = {
  columns: [],
  context: undefined,
};

export function useSpecialtyTableSlot(
  runId: number,
  specialtyKey: string | null | undefined,
): ResolvedSpecialtyTableSlot {
  const isAgingDdr = specialtyKey?.trim().toLowerCase() === 'aging-ddr';

  const ddrQ = useQuery({
    queryKey: planRunKeys.agingDdrResults(runId),
    queryFn: () => specialtyResultsApi.getAgingDdrRunSummary(runId),
    enabled: isAgingDdr && runId > 0,
    staleTime: 15_000,
  });

  return useMemo(() => {
    if (!isAgingDdr) return EMPTY_SLOT;
    const byJobId = new Map<number, AgingDdrDeviceResult>();
    for (const dev of ddrQ.data?.devices ?? []) {
      byJobId.set(dev.job_id, dev);
    }
    const ctx: AgingDdrTableContext = { runId, byJobId };
    return {
      columns: AGING_DDR_TABLE_COLUMNS as readonly SpecialtyTableColumn[],
      context: ctx,
    };
  }, [isAgingDdr, ddrQ.data, runId]);
}
