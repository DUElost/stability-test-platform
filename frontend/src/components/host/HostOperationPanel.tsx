import { useMemo, useState } from 'react';
import {
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  Download,
  Loader2,
  RotateCw,
  X,
} from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import LiveConsole from '@/components/console/LiveConsole';
import type { HostOpItem } from '@/hooks/useHostOperations';
import { STATUS_CHIP, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { Button } from '@/components/ui/button';

interface Props {
  open: boolean;
  ops: HostOpItem[];
  onClose: () => void;
  onTerminalStatus: (hostId: string, status: string) => void;
  /** #2255：在跑的安装可取消（卡住时不必重启控制面）。缺省则不渲染按钮。 */
  onCancelInstall?: (hostId: string) => void;
}

const TERMINAL = new Set(['SUCCESS', 'FAILED', 'CANCELED']);

function statusChip(status: HostOpItem['status']): string {
  switch (status) {
    case 'success':
      return STATUS_CHIP.success;
    case 'partial_failed':
    case 'failed':
      return STATUS_CHIP.destructive;
    case 'pending_verify':
      return 'bg-info/10 text-info';
    case 'canceled':
      // 取消 ≠ 失败：中性色，别用红色报警
      return STATUS_CHIP.muted;
    case 'running':
    case 'pending':
      return STATUS_CHIP.warning;
    default:
      return STATUS_CHIP.muted;
  }
}

function statusLabel(status: HostOpItem['status']): string {
  switch (status) {
    case 'pending':
      return '排队';
    case 'running':
      return '进行中';
    case 'success':
      return '成功';
    case 'partial_failed':
      return '能力未就绪';
    case 'pending_verify':
      return '待核验';
    case 'failed':
      return '失败';
    case 'canceled':
      return '已取消';
    case 'skipped':
      return '跳过';
    default:
      return status;
  }
}

export default function HostOperationPanel({
  open,
  ops,
  onClose,
  onTerminalStatus,
  onCancelInstall,
}: Props) {
  /** null = 自动模式；Set（可为空）= 用户手动控制，空集表示全部折叠 */
  const [expanded, setExpanded] = useState<Set<string> | null>(null);
  /** 一旦拿到 consoleRunId 就挂载 LiveConsole，折叠仅 CSS 隐藏，避免再展开空白 */
  const [mountedConsoles, setMountedConsoles] = useState<Set<string>>(() => new Set());

  const nextMounted = new Set(mountedConsoles);
  let mountedChanged = false;
  for (const op of ops) {
    if (op.consoleRunId && !nextMounted.has(op.hostId)) {
      nextMounted.add(op.hostId);
      mountedChanged = true;
    }
  }
  if (mountedChanged) setMountedConsoles(nextMounted);

  // 新一批操作时恢复自动展开
  const opsKey = ops.map((o) => o.hostId).join(',');
  const [prevOpsKey, setPrevOpsKey] = useState(opsKey);
  if (prevOpsKey !== opsKey) {
    setPrevOpsKey(opsKey);
    setExpanded(null);
  }

  const summary = useMemo(() => {
    let running = 0;
    let success = 0;
    let partialFailed = 0;
    let pendingVerify = 0;
    let failed = 0;
    let canceled = 0;
    let skipped = 0;
    for (const op of ops) {
      if (op.status === 'pending' || op.status === 'running') running += 1;
      else if (op.status === 'success') success += 1;
      else if (op.status === 'partial_failed') partialFailed += 1;
      else if (op.status === 'pending_verify') pendingVerify += 1;
      else if (op.status === 'failed') failed += 1;
      else if (op.status === 'canceled') canceled += 1;
      else if (op.status === 'skipped') skipped += 1;
    }
    return { running, success, partialFailed, pendingVerify, failed, canceled, skipped };
  }, [ops]);

  const isHotUpdateBatch = ops.length > 0 && ops.every((op) => op.kind === 'hot_update');
  const isCapabilityBatch =
    ops.length > 0 && ops.every((op) => op.kind === 'capabilities_converge');

  const autoExpanded = useMemo(() => {
    const auto = new Set<string>();
    for (const op of ops) {
      if (op.consoleRunId && (op.status === 'running' || op.status === 'pending')) {
        auto.add(op.hostId);
      }
    }
    if (auto.size === 0) {
      const withConsole = ops.find((o) => o.consoleRunId);
      if (withConsole) auto.add(withConsole.hostId);
      else {
        const active = ops.find((o) => o.status === 'running' || o.status === 'pending');
        if (active) auto.add(active.hostId);
        else if (ops[0]) auto.add(ops[0].hostId);
      }
    }
    // 自动模式最多展开 2 个，减轻首屏压力；用户可「全部展开」
    if (auto.size > 2) {
      return new Set(Array.from(auto).slice(0, 2));
    }
    return auto;
  }, [ops]);

  const effectiveExpanded = expanded ?? autoExpanded;

  const toggle = (hostId: string) => {
    setExpanded((prev) => {
      const base = new Set(prev ?? effectiveExpanded);
      if (base.has(hostId)) base.delete(hostId);
      else base.add(hostId);
      return base; // 允许空 Set = 全部折叠
    });
  };

  const collapseAll = () => setExpanded(new Set());
  const expandAll = () => {
    setExpanded(
      new Set(
        ops
          .filter((o) => o.consoleRunId || o.status === 'running' || o.status === 'pending')
          .map((o) => o.hostId),
      ),
    );
  };

  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent
        data-testid="host-operation-panel"
        className="max-w-4xl gap-3"
        onPointerDownOutside={(e) => e.preventDefault()}
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            {isHotUpdateBatch ? (
              <RotateCw className="h-4 w-4" />
            ) : (
              <Download className="h-4 w-4" />
            )}
            {isHotUpdateBatch
              ? '热更新进度'
              : isCapabilityBatch
                ? '主机能力前置收敛进度'
                : '主机操作进度'}
          </DialogTitle>
          <DialogDescription asChild>
            <div className={cn('flex flex-wrap items-center gap-3 text-sm', TEXT.subtitle)}>
              <span>
                进行中 <b className="font-mono text-foreground">{summary.running}</b>
              </span>
              <span>
                成功 <b className="font-mono text-foreground">{summary.success}</b>
              </span>
              {summary.partialFailed > 0 && (
                <span data-testid="host-op-summary-partial-failed">
                  未就绪/阻塞 <b className="font-mono text-destructive-text">{summary.partialFailed}</b>
                </span>
              )}
              {summary.pendingVerify > 0 && (
                <span data-testid="host-op-summary-pending-verify">
                  待核验 <b className="font-mono text-info">{summary.pendingVerify}</b>
                </span>
              )}
              <span>
                失败 <b className="font-mono text-foreground">{summary.failed}</b>
              </span>
              {summary.canceled > 0 && (
                <span data-testid="host-op-summary-canceled">
                  已取消 <b className="font-mono text-foreground">{summary.canceled}</b>
                </span>
              )}
              {summary.skipped > 0 && (
                <span>
                  跳过 <b className="font-mono text-foreground">{summary.skipped}</b>
                </span>
              )}
              <span className="ml-auto flex gap-1">
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  data-testid="host-op-expand-all"
                  className="h-7 gap-1 px-2 text-xs"
                  onClick={expandAll}
                >
                  <ChevronsUpDown className="h-3.5 w-3.5" />
                  全部展开
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  data-testid="host-op-collapse-all"
                  className="h-7 gap-1 px-2 text-xs"
                  onClick={collapseAll}
                >
                  <ChevronsDownUp className="h-3.5 w-3.5" />
                  全部折叠
                </Button>
              </span>
            </div>
          </DialogDescription>
        </DialogHeader>

        <div className="max-h-[70vh] space-y-2 overflow-y-auto">
          {ops.map((op) => {
            const isOpen = effectiveExpanded.has(op.hostId);
            const shouldMount = Boolean(op.consoleRunId) && mountedConsoles.has(op.hostId);
            return (
              <div
                key={op.hostId}
                data-testid={`host-op-row-${op.hostId}`}
                className="rounded-lg border border-border"
              >
                <div className="flex items-center">
                  <button
                    type="button"
                    className="flex w-full items-center gap-2 px-3 py-2 text-left text-sm hover:bg-muted/40"
                    onClick={() => toggle(op.hostId)}
                  >
                    {isOpen ? (
                      <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                    ) : (
                      <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                    )}
                    <span className="font-medium">{op.label}</span>
                    <span className={cn('text-[11px]', TEXT.subtle)}>
                      {op.kind === 'hot_update'
                        ? '热更新'
                        : op.kind === 'capabilities_converge'
                          ? '能力前置'
                          : op.kind === 'flash_prereqs'
                            ? '刷机前置'
                            : op.kind === 'reinstall'
                              ? '重新安装'
                              : '首次安装'}
                    </span>
                    {(op.status === 'pending' || op.status === 'running') && (
                      <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
                    )}
                    <span
                      className={cn(
                        'ml-auto rounded px-1.5 py-0.5 text-[11px] font-semibold uppercase',
                        statusChip(op.status),
                      )}
                    >
                      {statusLabel(op.status)}
                    </span>
                  </button>
                  {onCancelInstall &&
                    op.kind !== 'hot_update' &&
                    op.kind !== 'capabilities_converge' &&
                    op.kind !== 'flash_prereqs' &&
                    // #2255 残余：只在**真正在跑**的行渲染取消。pending 是排队态（并发闸门
                    // 之下尚未 trigger，没有 console run），点取消必然 409——现场表现为
                    // 行内落一条英文 detail.message，像是操作失败。排队行不提供取消。
                    op.status === 'running' && (
                      <button
                        type="button"
                        data-testid={`host-op-cancel-${op.hostId}`}
                        className="mr-2 shrink-0 rounded border border-border px-2 py-0.5 text-[11px] text-muted-foreground hover:bg-muted/60"
                        onClick={() => onCancelInstall(op.hostId)}
                      >
                        取消
                      </button>
                    )}
                </div>

                {op.error && (
                  <div
                    data-testid={`host-op-error-${op.hostId}`}
                    className={cn(
                      'border-t px-3 py-1.5 text-xs',
                      op.status === 'pending_verify' ? 'text-info' : 'text-destructive',
                    )}
                  >
                    {op.error}
                  </div>
                )}

                {op.capabilityOutcomes && Object.keys(op.capabilityOutcomes).length > 0 && (
                  <div
                    data-testid={`host-op-outcomes-${op.hostId}`}
                    className="flex flex-wrap gap-1.5 border-t bg-muted/20 px-3 py-1.5 text-[11px]"
                  >
                    {Object.values(op.capabilityOutcomes).map((outcome) => (
                      <span
                        key={outcome.capability_id}
                        className={cn(
                          'inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono',
                          outcome.status === 'converged' || outcome.status === 'disabled_by_policy'
                            ? STATUS_CHIP.success
                            : outcome.status === 'pending_verify'
                              ? 'bg-info/10 text-info'
                              : outcome.status === 'in_progress' || outcome.status === 'pending_converge'
                                ? STATUS_CHIP.warning
                                : STATUS_CHIP.destructive,
                        )}
                      >
                        {outcome.capability_id}: {outcome.error_code || outcome.status}
                        {outcome.missing_items?.length
                          ? ` [${outcome.missing_items.join(', ')}]`
                          : ''}
                      </span>
                    ))}
                  </div>
                )}

                {/* 折叠用 hidden，不卸载 — 避免再展开空白 / 丢 socket */}
                {shouldMount && op.consoleRunId && (
                  <div className={cn('border-t p-2', !isOpen && 'hidden')}>
                    <LiveConsole
                      consoleRunId={op.consoleRunId}
                      height="280px"
                      onStatusChange={(st) => {
                        if (!TERMINAL.has(st)) return;
                        onTerminalStatus(op.hostId, st);
                      }}
                    />
                  </div>
                )}

                {isOpen && !op.consoleRunId && op.status === 'pending' && (
                  <div
                    className={cn(
                      'flex items-center gap-2 border-t px-3 py-6 text-xs',
                      TEXT.subtitle,
                    )}
                  >
                    排队等待…
                  </div>
                )}

                {isOpen && !op.consoleRunId && op.status === 'running' && (
                  <div
                    className={cn(
                      'flex items-center gap-2 border-t px-3 py-6 text-xs',
                      TEXT.subtitle,
                    )}
                  >
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    {op.kind === 'hot_update'
                      ? '正在热更新…'
                      : op.kind === 'capabilities_converge'
                        ? '正在收敛主机能力…'
                        : op.kind === 'flash_prereqs'
                          ? '正在补齐刷机前置…'
                          : '正在启动安装…'}
                  </div>
                )}
              </div>
            );
          })}
        </div>

        <div className="flex justify-end">
          <Button variant="outline" size="sm" onClick={onClose} className="gap-1">
            <X className="h-3.5 w-3.5" />
            关闭
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
