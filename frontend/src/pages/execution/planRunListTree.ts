import type { PlanRun } from '@/utils/api/types';
import { isPlanRunTerminal } from '@/components/plan-run/planRunStatus';

export interface PlanRunListTreeChild {
  run: PlanRun;
  depth: number;
}

export type PlanRunListTreeRow =
  | {
      kind: 'root';
      run: PlanRun;
      children: PlanRunListTreeChild[];
      hasActiveChild: boolean;
      hasFailedChild: boolean;
    }
  | {
      kind: 'orphan_child';
      run: PlanRun;
      effectiveRootId: number;
    };

const LIST_CHAIN_ROLE_LABELS: Record<string, string> = {
  sequence: '顺序链',
  catchup: '补跑',
  fallback: '兜底',
  append: '追加',
  manual_attach: '事后归并',
};

/** ADR-0070 D1.3：root_plan_run_id 为空时等效为自身 id。 */
export function effectivePlanRunRootId(run: PlanRun): number {
  return run.root_plan_run_id ?? run.id;
}

/** 是否为某根任务树的子节点（兼容列表未透出 chain_role 时的双指针判据）。 */
export function isPlanRunChild(run: PlanRun): boolean {
  if (run.parent_plan_run_id != null) return true;
  if (run.root_plan_run_id != null && run.root_plan_run_id !== run.id) return true;
  return false;
}

/** 列表子行角色徽标文案：有显式非 root 角色显示对应中文，否则兜底为「子任务」。 */
export function formatListChainRoleLabel(
  role: PlanRun['chain_role'] | undefined,
  isChild: boolean,
): string | null {
  if (!isChild) return null;
  if (role && role !== 'root' && LIST_CHAIN_ROLE_LABELS[role]) {
    return LIST_CHAIN_ROLE_LABELS[role];
  }
  return '子任务';
}

function orderChildrenUnderRoot(rootId: number, children: PlanRun[]): PlanRunListTreeChild[] {
  const byParent = new Map<number, PlanRun[]>();
  const childIdSet = new Set(children.map((c) => c.id));

  for (const child of children) {
    const parentId =
      child.parent_plan_run_id != null &&
      (child.parent_plan_run_id === rootId || childIdSet.has(child.parent_plan_run_id))
        ? child.parent_plan_run_id
        : rootId;
    const bucket = byParent.get(parentId) ?? [];
    bucket.push(child);
    byParent.set(parentId, bucket);
  }

  for (const bucket of byParent.values()) {
    bucket.sort(
      (a, b) => (a.chain_index ?? 0) - (b.chain_index ?? 0) || a.id - b.id,
    );
  }

  const ordered: PlanRunListTreeChild[] = [];
  const visited = new Set<number>();

  const visit = (parentId: number, depth: number) => {
    for (const child of byParent.get(parentId) ?? []) {
      if (visited.has(child.id)) continue;
      visited.add(child.id);
      ordered.push({ run: child, depth: Math.min(depth, 4) });
      visit(child.id, depth + 1);
    }
  };

  visit(rootId, 1);

  for (const child of children) {
    if (!visited.has(child.id)) {
      visited.add(child.id);
      ordered.push({ run: child, depth: 1 });
    }
  }

  return ordered;
}

/**
 * 将当前页 PlanRun 按根任务树归组，保持首次出现顺序（最新活动靠前）。
 * 若因状态筛选或翻页导致子任务的根节点不在本页，保留为独立 `orphan_child` 行，永不隐藏。
 */
export function buildPlanRunListTreeRows(runs: PlanRun[]): PlanRunListTreeRow[] {
  const groupOrder: number[] = [];
  const membersByRoot = new Map<number, PlanRun[]>();

  for (const run of runs) {
    const rootId = effectivePlanRunRootId(run);
    if (!membersByRoot.has(rootId)) {
      groupOrder.push(rootId);
      membersByRoot.set(rootId, []);
    }
    membersByRoot.get(rootId)!.push(run);
  }

  const rows: PlanRunListTreeRow[] = [];

  for (const rootId of groupOrder) {
    const members = membersByRoot.get(rootId) ?? [];
    const rootRun =
      members.find((m) => m.id === rootId) ??
      members.find((m) => !isPlanRunChild(m));

    if (!rootRun) {
      for (const orphan of members) {
        rows.push({
          kind: 'orphan_child',
          run: orphan,
          effectiveRootId: rootId,
        });
      }
      continue;
    }

    const childRuns = members.filter((m) => m.id !== rootRun.id);
    const orderedChildren = orderChildrenUnderRoot(rootRun.id, childRuns);
    const hasActiveChild = orderedChildren.some(
      ({ run }) => !isPlanRunTerminal(run.status),
    );
    const hasFailedChild = orderedChildren.some(
      ({ run }) => run.status === 'FAILED',
    );

    rows.push({
      kind: 'root',
      run: rootRun,
      children: orderedChildren,
      hasActiveChild,
      hasFailedChild,
    });
  }

  return rows;
}
