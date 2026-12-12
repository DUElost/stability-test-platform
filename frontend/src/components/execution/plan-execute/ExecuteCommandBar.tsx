import { Button } from '@/components/ui/button';
import { SEGMENTED, TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';
import { Loader2 } from 'lucide-react';
import { EXECUTE_PHASES, phaseIndex, type ExecutePhase } from './types';

export interface ExecuteCommandBarSummary {
  planName?: string | null;
  selectedCount: number;
  hostCount: number;
  versionCount: number;
  versionConsistent: boolean;
  readyCount: number;
  blockedCount: number;
  showDeviceMeta: boolean;
  /** 超节点槽位将排队的选中量（增强 B4） */
  capacityOverflowCount?: number;
  /** #2599：主机记录缺失（未知≠在线）的节点数——容量核算会整体跳过它们，必须可见 */
  unknownHostCount?: number;
}

interface ExecuteCommandBarProps {
  phase: ExecutePhase;
  onPhaseChange: (phase: ExecutePhase) => void;
  summary: ExecuteCommandBarSummary;
  primaryLabel: string;
  primaryDisabled?: boolean;
  primaryLoading?: boolean;
  onPrimary: () => void;
  secondary?: React.ReactNode;
  /** 选机工作台：更紧凑，贴近 mockup command-bar */
  compact?: boolean;
  /** dispatch 长页：主 CTA 随滚动吸顶，底部核对后无需滚回顶（#357） */
  sticky?: boolean;
}

function stepChipLabel(phase: ExecutePhase, summary: ExecuteCommandBarSummary, index: number): string {
  if (phase === 'plan') {
    return summary.planName ? `${index + 1} Plan · ${summary.planName}` : `${index + 1} Plan · 未选`;
  }
  if (phase === 'select') {
    return summary.selectedCount > 0
      ? `${index + 1} 选机 · ${summary.selectedCount} 台`
      : `${index + 1} 选机`;
  }
  return `${index + 1} 发起`;
}

/**
 * 顶栏指挥条 — 对齐 mockup `.command-bar`：
 * 左：路径 step chips + 产出摘要；右：次要操作 + 主 CTA。
 */
export function ExecuteCommandBar({
  phase,
  onPhaseChange,
  summary,
  primaryLabel,
  primaryDisabled,
  primaryLoading,
  onPrimary,
  secondary,
  compact = false,
  sticky = false,
}: ExecuteCommandBarProps) {
  const currentIdx = phaseIndex(phase);

  return (
    <div
      className={cn(
        'shrink-0 rounded-lg border bg-card shadow-none',
        compact ? 'px-3 py-2.5' : 'px-4 py-3',
        sticky && 'sticky top-0 z-20',
      )}
      aria-label="执行指挥条"
      data-testid="execute-command-bar"
      data-compact={compact ? 'true' : 'false'}
    >
      <div className="grid items-center gap-3 lg:grid-cols-[minmax(0,1fr)_auto]">
        <div className="min-w-0">
          <nav
            className="flex flex-wrap items-center gap-1.5"
            aria-label="执行配置进度"
          >
            {EXECUTE_PHASES.map((step, index) => {
              const active = step.id === phase;
              const done = index < currentIdx;
              return (
                <div key={step.id} className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => onPhaseChange(step.id)}
                    aria-current={active ? 'step' : undefined}
                    className={cn(
                      'rounded-lg px-2.5 py-1 text-left text-xs transition-colors',
                      active && SEGMENTED.itemActiveStrong,
                      done && !active && 'bg-success/15 font-medium text-success-text',
                      !active && !done && 'bg-muted text-muted-foreground hover:bg-accent',
                    )}
                  >
                    {stepChipLabel(step.id, summary, index)}
                  </button>
                  {index < EXECUTE_PHASES.length - 1 && (
                    <span className={cn('text-xs', TEXT.subtitle)} aria-hidden>
                      →
                    </span>
                  )}
                </div>
              );
            })}
          </nav>

          <div className={cn('flex flex-wrap gap-1.5', compact ? 'mt-1.5' : 'mt-2')}>
            {!summary.showDeviceMeta && !summary.planName ? (
              <span className={cn('rounded-md bg-muted px-2 py-0.5 text-xs', TEXT.subtitle)}>
                选择 Plan 后显示摘要
              </span>
            ) : null}
            {summary.planName && !summary.showDeviceMeta ? (
              <span className="min-w-0 max-w-[18rem] truncate rounded-md border bg-muted/40 px-2 py-0.5 text-xs">
                Plan · {summary.planName}
              </span>
            ) : null}
            {summary.showDeviceMeta ? (
              <>
                <span className="rounded-md bg-success/15 px-2 py-0.5 text-xs font-medium text-success-text">
                  已选 {summary.selectedCount} 台 / {summary.hostCount} 节点
                </span>
                <span
                  className={cn(
                    'rounded-md px-2 py-0.5 text-xs font-medium',
                    summary.selectedCount === 0
                      ? 'bg-muted text-muted-foreground'
                      : summary.versionConsistent
                        ? 'bg-success/15 text-success-text'
                        : 'bg-warning/15 text-warning-text',
                  )}
                >
                  {/* #2385：0 台时「版本一致」恒真——空集不是「已验证一致」，与同条
                      「预检 —」一样按缺省态渲染，别把「还没选机」画成绿色通过。 */}
                  {summary.selectedCount === 0
                    ? '版本 —'
                    : `${summary.versionCount} 版本 · ${summary.versionConsistent ? '一致 ✓' : '冲突'}`}
                </span>
                <span
                  className={cn(
                    'rounded-md px-2 py-0.5 text-xs font-medium',
                    summary.blockedCount === 0 && summary.selectedCount > 0
                      ? 'bg-success/15 text-success-text'
                      : summary.selectedCount === 0
                        ? 'bg-muted text-muted-foreground'
                        : 'bg-destructive/15 text-destructive-text',
                  )}
                >
                  预检{' '}
                  {summary.selectedCount === 0
                    ? '—'
                    : summary.blockedCount === 0
                      ? '通过'
                      : `${summary.blockedCount} 阻塞`}
                </span>
                {(summary.capacityOverflowCount ?? 0) > 0 ? (
                  <span className="rounded-md bg-warning/15 px-2 py-0.5 text-xs font-medium text-warning-text">
                    {summary.capacityOverflowCount} 个节点超选
                  </span>
                ) : null}
                {(summary.unknownHostCount ?? 0) > 0 ? (
                  <span
                    className="rounded-md bg-muted px-2 py-0.5 text-xs font-medium text-muted-foreground"
                    title="主机记录还没到（缓存过旧或该主机已删除），这些节点不参与容量核算"
                  >
                    {summary.unknownHostCount} 台节点容量未知
                  </span>
                ) : null}
              </>
            ) : null}
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-end gap-2">
          {secondary}
          <Button type="button" onClick={onPrimary} disabled={primaryDisabled || primaryLoading}>
            {primaryLoading ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}
            {primaryLabel}
          </Button>
        </div>
      </div>
    </div>
  );
}
