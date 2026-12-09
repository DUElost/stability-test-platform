import { useState } from 'react';
import { CheckCheck, Download, Layers, RotateCw, Trash2, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { BULK_BAR_INNER_CLASS, BULK_BAR_OUTER_CLASS } from '@/components/ui/bulk-action-bar';
import { cn } from '@/lib/utils';

export interface BulkActionCounts {
  selected: number;
  /** 从未安装且非 ONLINE → 首次安装 */
  firstInstall: number;
  /** 已安装且非 ONLINE → 重新安装 */
  reinstall: number;
  /** ONLINE → 可进入安全热更新预检 */
  hotUpdate: number;
  /** 已安装主机 → 可执行统一能力前置收敛（兼容跨页 preview 字段 flashPrereqs） */
  capabilitiesConverge?: number;
  /** @deprecated 保留仅供共享规格守卫测试类型兼容，UI 已收编为统一能力前置收敛 */
  flashPrereqs?: number;
}

const CAPABILITY_OPTIONS = [
  { id: 'usb_net', label: 'usb_net' },
  { id: 'flash', label: 'flash' },
] as const;

interface Props {
  counts: BulkActionCounts;
  isAdmin: boolean;
  /** B3-2：显式区分当前页勾选与跨页筛选冻结集合（契约 §4.8） */
  selectionScope?: 'page' | 'all_filtered';
  filteredTotal?: number;
  crossPagePreviewLoading?: boolean;
  onSelectAllFiltered?: () => void;
  installPending?: boolean;
  hotUpdatePending?: boolean;
  capabilitiesPending?: boolean;
  hotUpdateProgressLabel?: string;
  onInstall: () => void;
  onHotUpdate?: () => void;
  onConvergeCapabilities?: (capabilities: string[]) => void;
  onDelete?: () => void;
  onClear: () => void;
}

export default function HostBulkActionBar({
  counts,
  isAdmin,
  selectionScope = 'page',
  filteredTotal,
  crossPagePreviewLoading = false,
  onSelectAllFiltered,
  installPending,
  hotUpdatePending = false,
  capabilitiesPending = false,
  hotUpdateProgressLabel,
  onInstall,
  onHotUpdate,
  onConvergeCapabilities,
  onDelete,
  onClear,
}: Props) {
  const [selectedCaps, setSelectedCaps] = useState<string[]>(['usb_net', 'flash']);

  if (counts.selected === 0) return null;

  const capEligibleCount = counts.capabilitiesConverge ?? counts.flashPrereqs ?? 0;
  const installable = counts.firstInstall + counts.reinstall;
  const installLabel =
    counts.firstInstall > 0 && counts.reinstall > 0
      ? `安装 Agent (${installable})`
      : counts.reinstall > 0 && counts.firstInstall === 0
        ? `重新安装 (${counts.reinstall})`
        : `首次安装 (${counts.firstInstall})`;
  const busy = Boolean(
    installPending || hotUpdatePending || capabilitiesPending || crossPagePreviewLoading,
  );
  const canHotUpdate = counts.hotUpdate > 0 && !!onHotUpdate && !busy;
  const canConvergeCapabilities =
    capEligibleCount > 0 && selectedCaps.length > 0 && !!onConvergeCapabilities && !busy;
  const canOfferCrossPage =
    selectionScope === 'page' &&
    typeof filteredTotal === 'number' &&
    filteredTotal > counts.selected &&
    Boolean(onSelectAllFiltered);
  const hotUpdateDisabledReason = counts.hotUpdate === 0
    ? '选中的主机当前不在线，无法热更新'
    : busy
      ? '有主机运维操作正在执行'
      : '当前主机无法热更新';
  const breakdown = [
    counts.firstInstall > 0 ? `首次安装 ${counts.firstInstall}` : null,
    counts.reinstall > 0 ? `重新安装 ${counts.reinstall}` : null,
    counts.hotUpdate > 0 ? `在线 ${counts.hotUpdate}` : null,
    capEligibleCount > 0 ? `可收敛能力 ${capEligibleCount}` : null,
  ].filter(Boolean).join(' · ');

  const toggleCap = (capId: string) => {
    setSelectedCaps((prev) =>
      prev.includes(capId) ? prev.filter((c) => c !== capId) : [...prev, capId],
    );
  };

  return (
    <div
      data-testid="host-bulk-action-bar"
      aria-live="polite"
      className={BULK_BAR_OUTER_CLASS}
    >
      <div className={BULK_BAR_INNER_CLASS}>
        <div className="flex min-w-0 items-center gap-3">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-primary/10 text-primary">
            <CheckCheck className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5 text-sm font-medium text-foreground">
              <span>
                已选择 <span className="font-mono text-primary">{counts.selected}</span> 台主机
              </span>
              {selectionScope === 'all_filtered' ? (
                <span
                  data-testid="host-bulk-scope-badge"
                  className="inline-flex items-center rounded-full bg-primary/15 px-1.5 py-0.5 text-[10px] font-medium text-primary"
                >
                  跨页已冻结
                </span>
              ) : typeof filteredTotal === 'number' && filteredTotal > counts.selected ? (
                <span
                  data-testid="host-bulk-scope-badge"
                  className="inline-flex items-center rounded-full bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
                >
                  仅当前页
                </span>
              ) : null}
              {canOfferCrossPage ? (
                <button
                  type="button"
                  data-testid="host-bulk-select-all-filtered"
                  disabled={busy}
                  onClick={onSelectAllFiltered}
                  className="text-xs font-medium text-primary underline-offset-2 hover:underline disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {crossPagePreviewLoading
                    ? '冻结筛选结果中…'
                    : `选中全部筛选结果 (${filteredTotal})`}
                </button>
              ) : null}
            </div>
            <div className="truncate text-[11px] text-muted-foreground">
              {breakdown || '可执行删除或取消选择'}
            </div>
          </div>
        </div>

        <div className="hidden h-9 w-px bg-border md:block" />

        {isAdmin && (
          <div className="flex flex-1 flex-wrap items-center gap-2 sm:flex-none">
            <Button
              size="sm"
              variant="default"
              data-testid="host-bulk-install"
              disabled={installable === 0 || busy}
              title={
                installable === 0
                  ? '选中主机均已在线或无可安装目标（在线主机可单选后热更新）'
                  : undefined
              }
              onClick={onInstall}
              className="gap-1"
            >
              <Download className="h-3.5 w-3.5" />
              {installPending ? '安装中…' : installLabel}
            </Button>

            <Button
              size="sm"
              variant="outline"
              data-testid="host-bulk-hot-update"
              disabled={!canHotUpdate}
              title={canHotUpdate ? '预检并安全热更新选中的在线主机' : hotUpdateDisabledReason}
              onClick={onHotUpdate}
              className="gap-1"
            >
              <RotateCw className="h-3.5 w-3.5" />
              {hotUpdatePending
                ? (hotUpdateProgressLabel || '热更新中…')
                : `热更新${counts.hotUpdate > 1 ? ` (${counts.hotUpdate})` : ''}`}
            </Button>

            {onConvergeCapabilities && (
              <div
                data-testid="host-bulk-capability-selector"
                className="inline-flex items-center gap-1 rounded-md border border-border bg-muted/30 px-1.5 py-0.5"
              >
                {CAPABILITY_OPTIONS.map((opt) => {
                  const active = selectedCaps.includes(opt.id);
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      data-testid={`host-bulk-cap-toggle-${opt.id}`}
                      aria-pressed={active}
                      disabled={busy}
                      onClick={() => toggleCap(opt.id)}
                      className={cn(
                        'rounded px-1.5 py-0.5 font-mono text-[11px] transition-colors disabled:opacity-50',
                        active
                          ? 'bg-primary/15 font-medium text-primary'
                          : 'text-muted-foreground hover:bg-muted',
                      )}
                    >
                      {opt.label}
                    </button>
                  );
                })}
                <Button
                  size="sm"
                  variant="outline"
                  data-testid="host-bulk-capabilities-converge"
                  disabled={!canConvergeCapabilities}
                  title={
                    capEligibleCount === 0
                      ? '选中主机均未安装 Agent，无法收敛主机能力前置'
                      : selectedCaps.length === 0
                        ? '请至少选择一项主机能力'
                        : '按控制面策略统一收敛选中的主机能力前置（支持离线 SSH 可达主机）'
                  }
                  onClick={() => onConvergeCapabilities(selectedCaps)}
                  className="h-7 gap-1 px-2"
                >
                  <Layers className="h-3.5 w-3.5" />
                  {capabilitiesPending
                    ? '收敛中…'
                    : `能力收敛${capEligibleCount > 1 ? ` (${capEligibleCount})` : ''}`}
                </Button>
              </div>
            )}

            {onDelete && (
              <Button
                size="sm"
                variant="destructive"
                data-testid="host-bulk-delete"
                onClick={onDelete}
                disabled={busy}
                className="gap-1"
              >
                <Trash2 className="h-3.5 w-3.5" />
                删除{counts.selected > 1 ? ` (${counts.selected})` : ''}
              </Button>
            )}
          </div>
        )}

        <Button
          size="sm"
          variant="ghost"
          data-testid="host-bulk-clear"
          onClick={onClear}
          disabled={busy}
          className="gap-1 text-muted-foreground"
        >
          <X className="h-3.5 w-3.5" />
          取消选择
        </Button>
      </div>
    </div>
  );
}
