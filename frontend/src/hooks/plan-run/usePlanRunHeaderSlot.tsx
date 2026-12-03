import { useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowLeft, PanelLeft, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import PlanRunTabs from '@/components/plan-run/PlanRunTabs';
import { useHeaderSlotSetter } from '@/contexts/HeaderSlotContext';
import { useBackTarget } from '@/hooks/useListBackNavigation';
import { TEXT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';

interface Options {
  runId: number;
  active: 'overview' | 'logs';
  dataUpdatedAt: number;
  isAnyFetching: boolean;
  refreshAll: () => void;
  onToggleLeftPanel?: () => void;
}

/** Inject PlanRun detail toolbar into AppShell top bar (back / tabs / refresh). */
export function usePlanRunHeaderSlot({
  runId,
  active,
  dataUpdatedAt,
  isAnyFetching,
  refreshAll,
  onToggleLeftPanel,
}: Options) {
  const navigate = useNavigate();
  const { setHeaderSlot } = useHeaderSlotSetter();
  const backTarget = useBackTarget('/execution/plan-runs');

  useEffect(() => () => setHeaderSlot(null), [setHeaderSlot]);

  useEffect(() => {
    if (!runId || Number.isNaN(runId)) return;
    setHeaderSlot(
      <div className="flex w-full min-w-0 items-center gap-3">
        {onToggleLeftPanel && (
          <Button
            variant="ghost"
            size="sm"
            data-testid="plan-run-left-panel-toggle"
            onClick={onToggleLeftPanel}
            aria-label="切换状态面板"
            className="-ml-1 px-1.5 text-muted-foreground lg:hidden"
          >
            <PanelLeft className="h-4 w-4" />
          </Button>
        )}
        <Button
          variant="ghost"
          size="sm"
          onClick={() => navigate(backTarget)}
          className="-ml-2 text-xs text-muted-foreground"
        >
          <ArrowLeft className="mr-1 h-3.5 w-3.5" /> 返回执行列表
        </Button>
        <PlanRunTabs runId={runId} active={active} />
        <div className="ml-auto flex items-center gap-2">
          {/* 「数据更新于」+ 完整日期时间：区别于 run 内事件时间——终态 run 停在昨天时
              只显示时刻会被误读成「仍在更新」（GUI 评测 2026-09-14） */}
          <span className={cn('hidden text-[11px] sm:inline', TEXT.caption)}>
            数据更新于{' '}
            {dataUpdatedAt
              ? new Date(dataUpdatedAt).toLocaleString('zh-CN', { hour12: false })
              : '—'}
          </span>
          <Button
            variant="ghost"
            size="sm"
            data-testid="plan-run-refresh-btn"
            onClick={refreshAll}
            disabled={isAnyFetching}
            className="text-xs text-muted-foreground"
          >
            <RefreshCw
              className={cn('mr-1 h-3.5 w-3.5', isAnyFetching && 'animate-spin')}
            />
            刷新
          </Button>
        </div>
      </div>,
    );
  }, [
    runId,
    active,
    navigate,
    backTarget,
    setHeaderSlot,
    dataUpdatedAt,
    isAnyFetching,
    refreshAll,
    onToggleLeftPanel,
  ]);
}
