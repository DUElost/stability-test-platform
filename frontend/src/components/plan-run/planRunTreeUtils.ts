import { STATUS_CHIP } from '@/design-system/tokens';
import { isPlanRunTerminal } from '@/components/plan-run/planRunStatus';
import type {
  PlanRunChainRole,
  PlanRunStatus,
  PlanRunTree,
  PlanRunTreeNode,
} from '@/utils/api/types';

export const CHAIN_ROLE_LABELS: Record<PlanRunChainRole, string> = {
  root: '主计划',
  sequence: '顺序链',
  catchup: '补跑',
  fallback: '兜底',
  append: '追加',
  manual_attach: '事后归并',
};

export const CHAIN_ROLE_STYLES: Record<PlanRunChainRole, string> = {
  root: STATUS_CHIP.primary,
  sequence: STATUS_CHIP.muted,
  catchup: STATUS_CHIP.warning,
  fallback: STATUS_CHIP.destructive,
  append: STATUS_CHIP.primary,
  manual_attach: STATUS_CHIP.muted,
};

const RECOVERY_BLOCKER_LABELS: Record<string, string> = {
  active_lease: '设备租约占用',
  device_offline: '设备离线',
  device_busy: '设备忙碌',
  device_unknown: '设备状态未知',
  host_offline: '主机离线',
  job_not_recoverable: '作业状态无需补跑',
  legacy_aee_scripts_disabled: '旧版 AEE 脚本已禁用',
};

export function formatRecoveryBlocker(blocker: string | null | undefined): string {
  if (!blocker) return '不可补跑';
  return RECOVERY_BLOCKER_LABELS[blocker] ?? blocker;
}

export function getTreeNodeStatusChip(status: string): string {
  const upper = status.toUpperCase();
  if (upper === 'SUCCESS') return STATUS_CHIP.success;
  if (upper === 'PARTIAL_SUCCESS') return STATUS_CHIP.warning;
  if (upper === 'FAILED') return STATUS_CHIP.destructive;
  if (upper === 'RUNNING' || upper === 'PRECHECK' || upper === 'QUEUED') {
    return STATUS_CHIP.primary;
  }
  return STATUS_CHIP.muted;
}

export function formatTreeErrorText(error: unknown): string {
  if (typeof error === 'string') return error;
  if (error == null) return '未知错误';
  try {
    return JSON.stringify(error);
  } catch {
    return String(error);
  }
}

export interface OrderedTreeNode {
  node: PlanRunTreeNode;
  depth: number;
  hasDescendants: boolean;
}

export function orderTreeNodes(nodes: PlanRunTreeNode[]): OrderedTreeNode[] {
  const byParent = new Map<number | null, PlanRunTreeNode[]>();
  const childCount = new Map<number, number>();
  for (const node of nodes) {
    const parentKey = node.parent_plan_run_id ?? null;
    const list = byParent.get(parentKey) ?? [];
    list.push(node);
    byParent.set(parentKey, list);
    if (parentKey != null) {
      childCount.set(parentKey, (childCount.get(parentKey) ?? 0) + 1);
    }
  }
  for (const list of byParent.values()) {
    list.sort((a, b) => a.chain_index - b.chain_index || a.plan_run_id - b.plan_run_id);
  }

  const result: OrderedTreeNode[] = [];
  const visited = new Set<number>();

  const visit = (node: PlanRunTreeNode, depth: number) => {
    if (visited.has(node.plan_run_id)) return;
    visited.add(node.plan_run_id);
    result.push({
      node,
      depth,
      hasDescendants: (childCount.get(node.plan_run_id) ?? 0) > 0,
    });
    for (const child of byParent.get(node.plan_run_id) ?? []) {
      visit(child, depth + 1);
    }
  };

  for (const root of byParent.get(null) ?? []) {
    visit(root, 0);
  }
  for (const node of nodes) {
    if (!visited.has(node.plan_run_id)) {
      visit(node, 0);
    }
  }
  return result;
}

export interface DetachEligibility {
  isRoot: boolean;
  canDetach: boolean;
  disabledReason?: string;
}

export function getDetachEligibility(
  node: PlanRunTreeNode,
  hasDescendants: boolean,
): DetachEligibility {
  const isRoot = node.parent_plan_run_id == null;
  const isTerminalNode = isPlanRunTerminal(node.status as PlanRunStatus);
  const canDetach =
    !isRoot &&
    node.chain_role === 'manual_attach' &&
    isTerminalNode &&
    !hasDescendants;

  const disabledReason = isRoot
    ? '根节点不可解绑'
    : node.chain_role !== 'manual_attach'
      ? '仅 manual_attach 角色支持解绑'
      : !isTerminalNode
        ? '仅终态 PlanRun 支持解绑'
        : hasDescendants
          ? '存在子节点，禁止解绑'
          : undefined;

  return { isRoot, canDetach, disabledReason };
}

export function isTreeFullyTerminal(tree: PlanRunTree | undefined): boolean {
  if (!tree?.nodes?.length) return false;
  return tree.nodes.every((n) => isPlanRunTerminal(n.status as PlanRunStatus));
}
