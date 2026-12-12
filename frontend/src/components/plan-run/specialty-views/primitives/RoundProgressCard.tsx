/**
 * 轮次/进度型数据形态原语组件（ADR-0079 D3）。
 *
 * 面向 aging-ddr / power-cycle / sleep 等按循环轮次计量的稳定性专项，
 * 统一呈现：PASS / FAIL / INCOMPLETE / 未上报计数、满轮次达成率、
 * 轮次分布胶囊与可下载产物计数，避免每个轮次型专项重复造轮子。
 */

import type { ReactNode } from 'react';
import { CheckCircle2, FileSpreadsheet, Layers, XCircle, AlertCircle, HelpCircle } from 'lucide-react';
import { PANEL, STATUS_CHIP, TEXT } from '@/design-system';
import { cn } from '@/lib/utils';

export interface RoundProgressCardProps {
  testId?: string;
  title: string;
  subtitle?: string;
  badge?: string;
  totalDevices: number;
  passCount: number;
  failCount: number;
  incompleteCount: number;
  noResultCount: number;
  targetRounds?: number | null;
  fullRoundsCompletedCount: number;
  roundDistribution: Record<string, number>;
  artifactStats?: {
    csvCount: number;
    jsonCount: number;
  };
  footerSlot?: ReactNode;
}

function sortRoundBuckets(entries: Array<[string, number]>): Array<[string, number]> {
  return [...entries].sort(([a], [b]) => {
    if (a === '未上报') return 1;
    if (b === '未上报') return -1;
    const na = Number.parseInt(a.split('/')[0] ?? '', 10);
    const nb = Number.parseInt(b.split('/')[0] ?? '', 10);
    if (!Number.isNaN(na) && !Number.isNaN(nb) && na !== nb) {
      return nb - na;
    }
    return a.localeCompare(b);
  });
}

export default function RoundProgressCard({
  testId = 'round-progress-card',
  title,
  subtitle,
  badge,
  totalDevices,
  passCount,
  failCount,
  incompleteCount,
  noResultCount,
  targetRounds,
  fullRoundsCompletedCount,
  roundDistribution,
  artifactStats,
  footerSlot,
}: RoundProgressCardProps) {
  const sortedBuckets = sortRoundBuckets(Object.entries(roundDistribution));
  const fullRatePct =
    totalDevices > 0 ? Math.round((fullRoundsCompletedCount / totalDevices) * 100) : 0;

  return (
    <section
      data-testid={testId}
      className={cn(PANEL.root, 'overflow-hidden')}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b px-4 py-2.5">
        <div className="flex min-w-0 items-center gap-2">
          <Layers className="h-4 w-4 shrink-0 text-primary" />
          <h3 className={cn('truncate text-sm font-semibold', TEXT.heading)}>{title}</h3>
          {badge && (
            <span
              className={cn(
                'inline-flex shrink-0 items-center rounded-full px-2 py-0.5 text-[11px] font-medium',
                STATUS_CHIP.primary,
              )}
            >
              {badge}
            </span>
          )}
        </div>
        {subtitle && (
          <span className={cn('text-xs', TEXT.subtitle)}>{subtitle}</span>
        )}
      </div>

      <div className="space-y-3 p-4">
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-6">
          <StatBox
            label="PASS"
            value={passCount}
            total={totalDevices}
            icon={<CheckCircle2 className="h-3.5 w-3.5 text-success" />}
            valueClass="text-success"
            testId={`${testId}-pass`}
          />
          <StatBox
            label="FAIL"
            value={failCount}
            total={totalDevices}
            icon={<XCircle className="h-3.5 w-3.5 text-destructive-text" />}
            valueClass={failCount > 0 ? 'text-destructive-text' : TEXT.heading}
            testId={`${testId}-fail`}
          />
          <StatBox
            label="INCOMPLETE"
            value={incompleteCount}
            total={totalDevices}
            icon={<AlertCircle className="h-3.5 w-3.5 text-warning" />}
            valueClass={incompleteCount > 0 ? 'text-warning' : TEXT.heading}
            testId={`${testId}-incomplete`}
          />
          <StatBox
            label="未上报收尾"
            value={noResultCount}
            total={totalDevices}
            icon={<HelpCircle className="h-3.5 w-3.5 text-muted-foreground" />}
            valueClass={TEXT.subtitle}
            testId={`${testId}-no-result`}
          />
          <div
            data-testid={`${testId}-full-rounds`}
            className="rounded-lg border border-border/70 bg-muted/25 px-3 py-2"
          >
            <div className={cn('text-[11px]', TEXT.subtitle)}>
              {targetRounds ? `满 ${targetRounds} 轮达成` : '满轮达成'}
            </div>
            <div className={cn('mt-1 font-mono text-lg font-bold tabular-nums', TEXT.heading)}>
              {fullRoundsCompletedCount}
              <span className={cn('ml-1 text-xs font-normal', TEXT.subtitle)}>
                / {totalDevices} ({fullRatePct}%)
              </span>
            </div>
          </div>
          {artifactStats && (
            <div
              data-testid={`${testId}-artifacts`}
              className="rounded-lg border border-border/70 bg-muted/25 px-3 py-2"
            >
              <div className={cn('flex items-center gap-1 text-[11px]', TEXT.subtitle)}>
                <FileSpreadsheet className="h-3 w-3" />
                报告归档
              </div>
              <div className={cn('mt-1 flex flex-wrap items-baseline gap-x-2 font-mono text-xs font-semibold tabular-nums', TEXT.heading)}>
                <span className="whitespace-nowrap">CSV {artifactStats.csvCount}</span>
                <span className="whitespace-nowrap">JSON {artifactStats.jsonCount}</span>
              </div>
            </div>
          )}
        </div>

        {sortedBuckets.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5" data-testid={`${testId}-distribution`}>
            <span className={cn('mr-1 text-xs font-medium', TEXT.subtitle)}>轮次分布：</span>
            {sortedBuckets.map(([bucket, count]) => {
              const isFull =
                targetRounds != null && bucket === `${targetRounds}/${targetRounds}`;
              const isMissing = bucket === '未上报';
              return (
                <span
                  key={bucket}
                  className={cn(
                    'inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-mono text-[11px] font-medium',
                    isFull
                      ? STATUS_CHIP.success
                      : isMissing
                      ? STATUS_CHIP.muted
                      : STATUS_CHIP.warning,
                  )}
                >
                  <span>{bucket}</span>
                  <span className="opacity-80">×{count}</span>
                </span>
              );
            })}
          </div>
        )}

        {footerSlot}
      </div>
    </section>
  );
}

function StatBox({
  label,
  value,
  total,
  icon,
  valueClass,
  testId,
}: {
  label: string;
  value: number;
  total: number;
  icon: ReactNode;
  valueClass: string;
  testId: string;
}) {
  return (
    <div
      data-testid={testId}
      className="rounded-lg border border-border/70 bg-muted/25 px-3 py-2"
    >
      <div className={cn('flex items-center gap-1 text-[11px]', TEXT.subtitle)}>
        {icon}
        <span>{label}</span>
      </div>
      <div className={cn('mt-1 font-mono text-lg font-bold tabular-nums', valueClass)}>
        {value}
        <span className={cn('ml-1 text-xs font-normal', TEXT.subtitle)}>/{total}</span>
      </div>
    </div>
  );
}
