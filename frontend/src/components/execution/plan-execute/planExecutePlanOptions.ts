import type { Plan, PlanRun } from '@/utils/api';
import type { ReadinessDevice } from '@/utils/planExecuteReadiness';

export const GENERIC_PROJECT_FILTER = '__generic__';

export interface PlanSelectGroups {
  recent: Plan[];
  all: Plan[];
}

export interface PlanSelectFilters {
  specialtyKey?: string;
  projectKey?: string;
}

export interface SelectionProjectAttributionSummary {
  outcome: 'device_derived_ready' | 'plan_bound_match' | 'mismatch_fallback' | 'all_serial_conflict';
  isGenericPlan: boolean;
  boundProjectKey: string | null;
  derivedProjectKey: string | null;
  mappedProjectKeys: string[];
  evaluatedCount: number;
  unmappedCount: number;
  excludedSuspectCount: number;
}

function comparePlanUpdatedAtDesc(a: Plan, b: Plan): number {
  const aTs = a.updated_at ? Date.parse(a.updated_at) : 0;
  const bTs = b.updated_at ? Date.parse(b.updated_at) : 0;
  if (bTs !== aTs) return bTs - aTs;
  return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
}

/**
 * 过滤 + updated_at 倒序；「最近执行」取近期 PlanRun 去重后的前 N 个 Plan。
 * W2-U4：支持按专项（?specialty=）与项目（?project=）筛选——选中具体项目时同时展示
 * 该项目专属方案与通用方案（project_key == null，ADR-0067 v1.1 支持按设备自动推导项目预设）。
 */
export function groupPlansForSelect(
  plans: Plan[],
  recentRuns: Array<Pick<PlanRun, 'plan_id' | 'started_at' | 'id'>>,
  keyword = '',
  recentLimit = 5,
  filters?: PlanSelectFilters,
): PlanSelectGroups {
  const q = keyword.trim().toLowerCase();
  const specialtyKey = filters?.specialtyKey && filters.specialtyKey !== 'all'
    ? filters.specialtyKey.trim().toLowerCase()
    : null;
  const projectKey = filters?.projectKey && filters.projectKey !== 'all'
    ? filters.projectKey.trim()
    : null;

  const filtered = plans
    .filter((p) => {
      if (q && !p.name.toLowerCase().includes(q)) return false;
      if (specialtyKey && (p.specialty_key ?? '').trim().toLowerCase() !== specialtyKey) {
        return false;
      }
      if (projectKey) {
        if (projectKey === GENERIC_PROJECT_FILTER) {
          if (p.project_key) return false;
        } else if (p.project_key && p.project_key !== projectKey) {
          return false;
        }
      }
      return true;
    })
    .sort((a, b) => {
      if (projectKey && projectKey !== GENERIC_PROJECT_FILTER) {
        const aBound = a.project_key === projectKey ? 0 : 1;
        const bBound = b.project_key === projectKey ? 0 : 1;
        if (aBound !== bBound) return aBound - bBound;
      }
      return comparePlanUpdatedAtDesc(a, b);
    });

  const byId = new Map(filtered.map((p) => [p.id, p]));
  const recentIds: number[] = [];
  const seen = new Set<number>();
  const runsNewestFirst = [...recentRuns].sort((a, b) => {
    const aTs = a.started_at ? Date.parse(a.started_at) : 0;
    const bTs = b.started_at ? Date.parse(b.started_at) : 0;
    if (bTs !== aTs) return bTs - aTs;
    return b.id - a.id;
  });
  for (const run of runsNewestFirst) {
    if (seen.has(run.plan_id)) continue;
    if (!byId.has(run.plan_id)) continue;
    seen.add(run.plan_id);
    recentIds.push(run.plan_id);
    if (recentIds.length >= recentLimit) break;
  }

  const recent = recentIds.map((id) => byId.get(id)!);
  const recentSet = new Set(recentIds);
  const all = filtered.filter((p) => !recentSet.has(p.id));
  return { recent, all };
}

/**
 * ADR-0067 v1.1 客户端前置归属预估（仅作预览前提示，权威判定以服务端 run/preview 为准）。
 * 与服务端一致：排除 #2649 serial_suspect 设备后，按其余有效设备的 project_key 判定唯一归属或混选回退。
 */
export function summarizeSelectionProjectAttribution(
  devices: ReadinessDevice[],
  planProjectKey: string | null | undefined,
): SelectionProjectAttributionSummary | null {
  if (devices.length === 0) return null;

  const isGenericPlan = !planProjectKey;
  const boundProjectKey = planProjectKey || null;
  let excludedSuspectCount = 0;
  let unmappedCount = 0;
  const projectSet = new Set<string>();

  for (const device of devices) {
    if (device.serial_suspect) {
      excludedSuspectCount += 1;
      continue;
    }
    const key = (device.project_key ?? '').trim();
    if (!key) {
      unmappedCount += 1;
    } else {
      projectSet.add(key);
    }
  }

  const evaluatedCount = devices.length - excludedSuspectCount;
  const mappedProjectKeys = Array.from(projectSet).sort();

  if (evaluatedCount === 0) {
    return {
      outcome: 'all_serial_conflict',
      isGenericPlan,
      boundProjectKey,
      derivedProjectKey: null,
      mappedProjectKeys: [],
      evaluatedCount: 0,
      unmappedCount: 0,
      excludedSuspectCount,
    };
  }

  if (isGenericPlan) {
    if (unmappedCount === 0 && mappedProjectKeys.length === 1) {
      return {
        outcome: 'device_derived_ready',
        isGenericPlan: true,
        boundProjectKey: null,
        derivedProjectKey: mappedProjectKeys[0],
        mappedProjectKeys,
        evaluatedCount,
        unmappedCount: 0,
        excludedSuspectCount,
      };
    }
    return {
      outcome: 'mismatch_fallback',
      isGenericPlan: true,
      boundProjectKey: null,
      derivedProjectKey: null,
      mappedProjectKeys,
      evaluatedCount,
      unmappedCount,
      excludedSuspectCount,
    };
  }

  if (
    unmappedCount === 0 &&
    mappedProjectKeys.length === 1 &&
    mappedProjectKeys[0] === boundProjectKey
  ) {
    return {
      outcome: 'plan_bound_match',
      isGenericPlan: false,
      boundProjectKey,
      derivedProjectKey: null,
      mappedProjectKeys,
      evaluatedCount,
      unmappedCount: 0,
      excludedSuspectCount,
    };
  }

  return {
    outcome: 'mismatch_fallback',
    isGenericPlan: false,
    boundProjectKey,
    derivedProjectKey: null,
    mappedProjectKeys,
    evaluatedCount,
    unmappedCount,
    excludedSuspectCount,
  };
}
