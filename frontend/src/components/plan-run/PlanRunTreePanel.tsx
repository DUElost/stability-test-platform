import { useMemo, useState } from 'react';
import {
  AlertTriangle,
  FileSearch,
  GitBranch,
  Link2,
  Plus,
  Unlink,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { ALERT_BANNER, PANEL, STATUS_CHIP, TEXT } from '@/design-system';
import { isPlanRunTerminal } from '@/hooks/plan-run/planRunDetailUtils';
import { cn } from '@/lib/utils';
import type {
  PlanRunAttachChildInput,
  PlanRunChainRole,
  PlanRunDeriveChildInput,
  PlanRunMinimapDevice,
  PlanRunStatus,
  PlanRunTargetDeviceScope,
  PlanRunTree,
  PlanRunTreeNode,
} from '@/utils/api/types';
import SectionHeader from './SectionHeader';

interface Props {
  currentRunId: number;
  tree?: PlanRunTree;
  isLoading?: boolean;
  isError?: boolean;
  devices?: PlanRunMinimapDevice[];
  isDeriving?: boolean;
  isAttaching?: boolean;
  isDetaching?: boolean;
  onNavigateRun: (planRunId: number) => void;
  onNavigateLogs: (planRunId: number) => void;
  onDeriveChild: (payload: PlanRunDeriveChildInput) => Promise<unknown>;
  onAttachChild: (payload: PlanRunAttachChildInput) => Promise<unknown>;
  onDetachChild: (planRunId: number) => Promise<unknown>;
}

const CHAIN_ROLE_LABELS: Record<PlanRunChainRole, string> = {
  root: '主计划',
  sequence: '顺序链',
  catchup: '补跑',
  fallback: '兜底',
  append: '追加',
  manual_attach: '事后归并',
};

const CHAIN_ROLE_STYLES: Record<PlanRunChainRole, string> = {
  root: STATUS_CHIP.primary,
  sequence: STATUS_CHIP.muted,
  catchup: STATUS_CHIP.warning,
  fallback: STATUS_CHIP.destructive,
  append: STATUS_CHIP.primary,
  manual_attach: STATUS_CHIP.muted,
};

function getRunStatusChip(status: string): string {
  const upper = status.toUpperCase();
  if (upper === 'SUCCESS') return STATUS_CHIP.success;
  if (upper === 'PARTIAL_SUCCESS') return STATUS_CHIP.warning;
  if (upper === 'FAILED') return STATUS_CHIP.destructive;
  if (upper === 'RUNNING' || upper === 'PRECHECK' || upper === 'QUEUED') {
    return STATUS_CHIP.primary;
  }
  return STATUS_CHIP.muted;
}

function formatErrorText(error: unknown): string {
  if (typeof error === 'string') return error;
  if (error == null) return '未知错误';
  try {
    return JSON.stringify(error);
  } catch {
    return String(error);
  }
}

interface OrderedTreeNode {
  node: PlanRunTreeNode;
  depth: number;
  hasDescendants: boolean;
}

function orderTreeNodes(nodes: PlanRunTreeNode[]): OrderedTreeNode[] {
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

export default function PlanRunTreePanel({
  currentRunId,
  tree,
  isLoading,
  isError,
  devices = [],
  isDeriving = false,
  isAttaching = false,
  isDetaching = false,
  onNavigateRun,
  onNavigateLogs,
  onDeriveChild,
  onAttachChild,
  onDetachChild,
}: Props) {
  const [deriveOpen, setDeriveOpen] = useState(false);
  const [deriveRole, setDeriveRole] = useState<'catchup' | 'append'>('catchup');
  const [deriveScope, setDeriveScope] = useState<PlanRunTargetDeviceScope>('failed_only');
  const [selectedDeviceIds, setSelectedDeviceIds] = useState<number[]>([]);
  const [manualDeviceIds, setManualDeviceIds] = useState('');
  const [useRootRemaining, setUseRootRemaining] = useState(true);
  const [customTimeout, setCustomTimeout] = useState('3600');
  const [deriveError, setDeriveError] = useState<string | null>(null);

  const [attachOpen, setAttachOpen] = useState(false);
  const [attachChildId, setAttachChildId] = useState('');
  const [attachError, setAttachError] = useState<string | null>(null);

  const [actionError, setActionError] = useState<string | null>(null);

  const orderedNodes = useMemo(
    () => orderTreeNodes(tree?.nodes ?? []),
    [tree?.nodes],
  );

  const failedDeviceIds = useMemo(
    () =>
      devices
        .filter((d) => {
          const s = (d.job_exec_status ?? '').toUpperCase();
          return s === 'FAILED' || s === 'ABORTED' || s === 'UNKNOWN';
        })
        .map((d) => d.device_id),
    [devices],
  );

  const openDeriveDialog = () => {
    setDeriveError(null);
    setDeriveRole('catchup');
    setDeriveScope('failed_only');
    setSelectedDeviceIds(failedDeviceIds);
    setManualDeviceIds('');
    setUseRootRemaining(true);
    setCustomTimeout('3600');
    setDeriveOpen(true);
  };

  const toggleDeviceId = (deviceId: number) => {
    setSelectedDeviceIds((prev) =>
      prev.includes(deviceId) ? prev.filter((id) => id !== deviceId) : [...prev, deviceId],
    );
  };

  const resolvedDeviceIds = useMemo(() => {
    const manual = manualDeviceIds
      .split(/[,\s]+/)
      .map((part) => Number.parseInt(part.trim(), 10))
      .filter((num) => Number.isInteger(num) && num > 0);
    return Array.from(new Set([...selectedDeviceIds, ...manual]));
  }, [selectedDeviceIds, manualDeviceIds]);

  const handleSubmitDerive = async () => {
    setDeriveError(null);
    if (resolvedDeviceIds.length === 0) {
      setDeriveError('请至少选择或输入 1 台目标设备 ID');
      return;
    }
    let timeoutSeconds: number | null = null;
    if (!useRootRemaining) {
      const parsed = Number.parseInt(customTimeout, 10);
      if (!Number.isInteger(parsed) || parsed <= 0) {
        setDeriveError('自定义超时时长必须为正整数（> 0 秒）');
        return;
      }
      timeoutSeconds = parsed;
    }
    try {
      await onDeriveChild({
        chain_role: deriveRole,
        device_ids: resolvedDeviceIds,
        target_device_scope: deriveScope,
        use_root_remaining_timeout: useRootRemaining,
        ...(timeoutSeconds != null ? { timeout_seconds: timeoutSeconds } : {}),
      });
      setDeriveOpen(false);
    } catch (err: unknown) {
      setDeriveError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleSubmitAttach = async () => {
    setAttachError(null);
    const parsed = Number.parseInt(attachChildId.trim(), 10);
    if (!Number.isInteger(parsed) || parsed <= 0) {
      setAttachError('请输入有效的子 PlanRun ID（正整数）');
      return;
    }
    if (parsed === currentRunId) {
      setAttachError('不能将当前 PlanRun 挂载到自身');
      return;
    }
    try {
      await onAttachChild({ child_plan_run_id: parsed });
      setAttachOpen(false);
      setAttachChildId('');
    } catch (err: unknown) {
      setAttachError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleDetach = async (planRunId: number) => {
    setActionError(null);
    try {
      await onDetachChild(planRunId);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <section data-testid="plan-run-tree-panel" className={cn(PANEL.root, 'space-y-3 p-3')}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <SectionHeader title="主/子 PlanRun 树" color="blue" />
          {tree && (
            <span className={cn('text-[11px]', TEXT.subtitle)}>
              根 #{tree.root_plan_run_id} · {orderedNodes.length} 个节点
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-testid="derive-child-btn"
            onClick={openDeriveDialog}
          >
            <Plus className="mr-1 h-3.5 w-3.5" />
            派生子计划
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            data-testid="attach-child-btn"
            onClick={() => {
              setAttachError(null);
              setAttachChildId('');
              setAttachOpen(true);
            }}
          >
            <Link2 className="mr-1 h-3.5 w-3.5" />
            挂载子计划
          </Button>
        </div>
      </div>

      {actionError && (
        <div
          data-testid="plan-run-tree-action-error"
          className={cn('flex items-start gap-2 rounded-lg px-2.5 py-2 text-xs', ALERT_BANNER.destructive)}
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{actionError}</span>
        </div>
      )}

      {isLoading && (
        <div className="space-y-2">
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-5/6" />
        </div>
      )}

      {isError && (
        <div className="text-xs text-destructive">根级树聚合加载失败</div>
      )}

      {!isLoading && !isError && tree && (
        <>
          {tree.root_errors.length > 0 && (
            <div
              data-testid="plan-run-tree-root-errors"
              className={cn('space-y-1 rounded-lg px-3 py-2 text-xs', ALERT_BANNER.destructive)}
            >
              <div className="flex items-center gap-1.5 font-semibold">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                <span>根级汇总报错（{tree.root_errors.length} 条）</span>
              </div>
              <ul className="space-y-0.5 pl-5 text-[11px] list-disc">
                {tree.root_errors.map((item, idx) => (
                  <li key={`${item.plan_run_id}-${idx}`}>
                    PlanRun #{item.plan_run_id}: {formatErrorText(item.error)}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {orderedNodes.length === 0 ? (
            <div className={cn('text-xs', TEXT.subtitle)}>暂无树节点</div>
          ) : (
            <div className="space-y-1.5">
              {orderedNodes.map(({ node, depth, hasDescendants }) => {
                const isRoot = node.parent_plan_run_id == null;
                const isTerminalNode = isPlanRunTerminal(node.status as PlanRunStatus);
                const canDetach =
                  !isRoot &&
                  node.chain_role === 'manual_attach' &&
                  isTerminalNode &&
                  !hasDescendants;
                const detachDisabledReason = isRoot
                  ? '根节点不可解绑'
                  : node.chain_role !== 'manual_attach'
                    ? '仅 manual_attach 角色支持解绑'
                    : !isTerminalNode
                      ? '仅终态 PlanRun 支持解绑'
                      : hasDescendants
                        ? '存在子节点，禁止解绑'
                        : undefined;

                return (
                  <div
                    key={node.plan_run_id}
                    data-testid={`tree-node-${node.plan_run_id}`}
                    style={{ marginLeft: `${Math.min(depth, 4) * 16}px` }}
                    className={cn(
                      'flex flex-wrap items-center justify-between gap-2 rounded-lg border px-2.5 py-2 text-xs',
                      node.is_request_anchor
                        ? 'border-primary/40 bg-primary/5'
                        : 'border-border bg-background/60',
                    )}
                  >
                    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                      {depth > 0 && (
                        <GitBranch className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                      )}
                      <button
                        type="button"
                        disabled={node.is_request_anchor}
                        onClick={() => onNavigateRun(node.plan_run_id)}
                        className={cn(
                          'font-semibold',
                          node.is_request_anchor
                            ? 'cursor-default text-foreground'
                            : 'cursor-pointer text-primary hover:underline',
                        )}
                      >
                        PlanRun #{node.plan_run_id}
                      </button>
                      {node.is_request_anchor && (
                        <span className={cn('rounded-full px-1.5 py-0.5 text-[10px] font-semibold', STATUS_CHIP.warning)}>
                          当前
                        </span>
                      )}
                      <span
                        data-testid={`tree-node-role-${node.plan_run_id}`}
                        className={cn(
                          'rounded-full px-1.5 py-0.5 text-[10px] font-medium',
                          CHAIN_ROLE_STYLES[node.chain_role] ?? STATUS_CHIP.muted,
                        )}
                      >
                        {CHAIN_ROLE_LABELS[node.chain_role] ?? node.chain_role}
                      </span>
                      <span
                        data-testid={`tree-node-status-${node.plan_run_id}`}
                        className={cn(
                          'rounded-full px-1.5 py-0.5 text-[10px] font-medium',
                          getRunStatusChip(node.status),
                        )}
                      >
                        {node.status}
                      </span>
                      <span className={cn('text-[11px]', TEXT.subtitle)}>
                        Scan: {node.scan_status ?? '未触发'}
                      </span>
                      <span className={cn('text-[11px]', TEXT.subtitle)}>
                        Merge: {node.merge_status ?? '未触发'}
                      </span>
                      {node.physical_root_plan_run_id !== node.root_plan_run_id && (
                        <span className={cn('text-[11px]', TEXT.subtitle)}>
                          物理锚点 #{node.physical_root_plan_run_id}
                        </span>
                      )}
                    </div>

                    <div className="flex shrink-0 items-center gap-1.5">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        data-testid={`tree-node-logs-${node.plan_run_id}`}
                        onClick={() => onNavigateLogs(node.plan_run_id)}
                      >
                        <FileSearch className="mr-1 h-3.5 w-3.5" />
                        查看日志
                      </Button>
                      {!isRoot && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          data-testid={`detach-node-${node.plan_run_id}`}
                          disabled={!canDetach || isDetaching}
                          title={detachDisabledReason}
                          onClick={() => void handleDetach(node.plan_run_id)}
                        >
                          <Unlink className="mr-1 h-3.5 w-3.5" />
                          解绑
                        </Button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}

      <Dialog open={deriveOpen} onOpenChange={setDeriveOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>派生子计划（Catch-up / Append）</DialogTitle>
            <DialogDescription>
              基于当前 PlanRun #{currentRunId} 派生独立子 PlanRun（run_type=MANUAL），不修改原 Run 的 JobInstance。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3 text-xs">
            <div className="grid grid-cols-2 gap-2">
              <label className="space-y-1">
                <span className="font-medium">子计划角色</span>
                <select
                  aria-label="子计划角色"
                  value={deriveRole}
                  onChange={(e) => setDeriveRole(e.target.value as 'catchup' | 'append')}
                  className="w-full rounded-md border border-input bg-background px-2 py-1.5 text-xs"
                >
                  <option value="catchup">catchup（掉队补跑）</option>
                  <option value="append">append（追加测试）</option>
                </select>
              </label>
              <label className="space-y-1">
                <span className="font-medium">目标设备范围</span>
                <select
                  aria-label="目标设备范围"
                  value={deriveScope}
                  onChange={(e) => setDeriveScope(e.target.value as PlanRunTargetDeviceScope)}
                  className="w-full rounded-md border border-input bg-background px-2 py-1.5 text-xs"
                >
                  <option value="failed_only">failed_only（仅失败设备）</option>
                  <option value="manual_subset">manual_subset（手工子集）</option>
                  <option value="survivors">survivors（存活设备）</option>
                  <option value="all">all（全量设备）</option>
                  <option value="succeeded_only">succeeded_only（仅成功设备）</option>
                </select>
              </label>
            </div>

            {devices.length > 0 && (
              <div className="space-y-1">
                <div className="flex items-center justify-between">
                  <span className="font-medium">选择设备（已选 {selectedDeviceIds.length} 台）</span>
                  <div className="flex gap-2">
                    <button
                      type="button"
                      className="text-primary hover:underline"
                      onClick={() => setSelectedDeviceIds(failedDeviceIds)}
                    >
                      选失败设备
                    </button>
                    <button
                      type="button"
                      className="text-primary hover:underline"
                      onClick={() => setSelectedDeviceIds(devices.map((d) => d.device_id))}
                    >
                      全选
                    </button>
                  </div>
                </div>
                <div className="max-h-28 overflow-y-auto rounded-md border border-border p-2 space-y-1">
                  {devices.map((d) => (
                    <label key={d.device_id} className="flex items-center gap-2 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={selectedDeviceIds.includes(d.device_id)}
                        onChange={() => toggleDeviceId(d.device_id)}
                      />
                      <span>
                        #{d.device_id} {d.device_serial ?? ''} ({d.job_exec_status})
                      </span>
                    </label>
                  ))}
                </div>
              </div>
            )}

            <label className="block space-y-1">
              <span className="font-medium">补充设备 ID（逗号分隔，可选）</span>
              <Input
                value={manualDeviceIds}
                onChange={(e) => setManualDeviceIds(e.target.value)}
                placeholder="例如：101, 102"
              />
            </label>

            <div className="space-y-1.5">
              <label className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={useRootRemaining}
                  onChange={(e) => setUseRootRemaining(e.target.checked)}
                />
                <span>沿用主计划剩余时长（若剩余 &lt;= 0 后端将拒绝）</span>
              </label>
              {!useRootRemaining && (
                <label className="block space-y-1">
                  <span className="font-medium">自定义超时时长（秒）</span>
                  <Input
                    type="number"
                    min={1}
                    value={customTimeout}
                    onChange={(e) => setCustomTimeout(e.target.value)}
                  />
                </label>
              )}
            </div>

            {deriveError && (
              <div
                data-testid="derive-child-error"
                className={cn('rounded-md px-2.5 py-2 text-xs', ALERT_BANNER.destructive)}
              >
                {deriveError}
              </div>
            )}
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setDeriveOpen(false)}>
              取消
            </Button>
            <Button
              type="button"
              data-testid="derive-child-submit"
              disabled={isDeriving}
              onClick={() => void handleSubmitDerive()}
            >
              {isDeriving ? '派生中…' : '确认派生'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={attachOpen} onOpenChange={setAttachOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>事后归并挂载子计划</DialogTitle>
            <DialogDescription>
              仅限终态、无子节点且尚未归属其他树的孤立 PlanRun；挂载后保留其原 run_type，不搬迁物理日志目录。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3 text-xs">
            <label className="block space-y-1">
              <span className="font-medium">待挂载 PlanRun ID</span>
              <Input
                type="number"
                min={1}
                data-testid="attach-child-id-input"
                value={attachChildId}
                onChange={(e) => setAttachChildId(e.target.value)}
                placeholder="输入孤立终态 PlanRun ID"
              />
            </label>
            {attachError && (
              <div
                data-testid="attach-child-error"
                className={cn('rounded-md px-2.5 py-2 text-xs', ALERT_BANNER.destructive)}
              >
                {attachError}
              </div>
            )}
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setAttachOpen(false)}>
              取消
            </Button>
            <Button
              type="button"
              data-testid="attach-child-submit"
              disabled={isAttaching}
              onClick={() => void handleSubmitAttach()}
            >
              {isAttaching ? '挂载中…' : '确认挂载'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  );
}
