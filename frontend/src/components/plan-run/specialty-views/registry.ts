/**
 * 前端专项视图注册表 — SpecialtyViewRegistry（ADR-0079 D1 / #4467）。
 *
 * 按规范化 `specialty_key`（真源：ADR-0072 `SPECIALTY_REGISTRY`）声明式解析视图配置；
 * 未知或缺失专项键一律安全回退到 `DEFAULT_SPECIALTY_VIEW`，绝不抛错或渲染空白页。
 */

import AgingDdrDrawerSection from './aging-ddr/AgingDdrDrawerSection';
import AgingDdrSummaryCard from './aging-ddr/AgingDdrSummaryCard';
import type { SpecialtyViewConfig } from './types';

export const DEFAULT_SPECIALTY_VIEW: SpecialtyViewConfig = {
  key: 'default',
  displayName: '通用专项',
  hideEmptyCrashAndScanCards: false,
};

export const SPECIALTY_VIEW_REGISTRY: Readonly<Record<string, SpecialtyViewConfig>> = {
  'aging-ddr': {
    key: 'aging-ddr',
    displayName: 'Aging DDR',
    hideEmptyCrashAndScanCards: true,
    nonScanDeliveryHint:
      'Aging DDR 专项结果由 aging_ddr_finish 独立归档（不走 Scan-Result-GT 报表链），请在上方「Aging DDR 专项结果汇总」与单机抽屉下载 CSV / JSON 报告。',
    SummarySlot: AgingDdrSummaryCard,
    DrawerSlot: AgingDdrDrawerSection,
  },
};

/**
 * 从 PlanRun 顶层 `specialty_key` 或冻结 `plan_snapshot.plan.specialty_key` 提取规范化键。
 */
export function resolvePlanRunSpecialtyKey(run?: {
  specialty_key?: string | null;
  plan_snapshot?: { plan?: { specialty_key?: string | null } | Record<string, unknown> | null } | null;
} | null): string | null {
  const planMeta = run?.plan_snapshot?.plan as { specialty_key?: unknown } | null | undefined;
  const snapKey = typeof planMeta?.specialty_key === 'string' ? planMeta.specialty_key : null;
  const raw = run?.specialty_key ?? snapKey ?? null;
  if (!raw || typeof raw !== 'string') return null;
  const normalized = raw.trim().toLowerCase();
  return normalized || null;
}

/**
 * 按 `specialty_key` 查表获取专项视图配置；未注册或空值回退 `DEFAULT_SPECIALTY_VIEW`。
 */
export function getSpecialtyViewConfig(
  specialtyKey?: string | null,
): SpecialtyViewConfig {
  if (!specialtyKey) return DEFAULT_SPECIALTY_VIEW;
  const normalized = specialtyKey.trim().toLowerCase();
  return SPECIALTY_VIEW_REGISTRY[normalized] ?? DEFAULT_SPECIALTY_VIEW;
}
