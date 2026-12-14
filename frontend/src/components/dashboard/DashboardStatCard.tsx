import type { ReactNode, KeyboardEvent } from 'react';
import { Card } from '@/components/ui/card';
import { Skeleton } from '@/components/ui/skeleton';
import { STAT } from '@/design-system/tokens';
import { cn } from '@/lib/utils';

export interface DashboardStatCardProps {
  label: string;
  value?: ReactNode;
  suffix?: ReactNode;
  icon?: ReactNode;
  iconWellClassName?: string;
  valueClassName?: string;
  /** 仅在支持顶部色带的主题（如工业蓝图）下显露的细色带颜色类 */
  accentBarClassName?: string;
  loading?: boolean;
  onClick?: () => void;
  href?: string;
  ariaLabel?: string;
}

function StatCardShell({
  children,
  className,
  accentBarClassName,
  onClick,
  onKeyDown,
  tabIndex,
  role,
  ariaLabel,
}: {
  children: ReactNode;
  className?: string;
  accentBarClassName?: string;
  onClick?: () => void;
  onKeyDown?: (e: KeyboardEvent<HTMLDivElement>) => void;
  tabIndex?: number;
  role?: string;
  ariaLabel?: string;
}) {
  return (
    <Card
      className={cn(
        'relative overflow-hidden p-4 transition-colors',
        onClick &&
          'cursor-pointer hover:border-primary/35 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2',
        className,
      )}
      onClick={onClick}
      onKeyDown={onKeyDown}
      tabIndex={tabIndex}
      role={role}
      aria-label={ariaLabel}
    >
      {accentBarClassName && (
        <div
          aria-hidden="true"
          className={cn('pointer-events-none absolute inset-x-0 top-0', accentBarClassName)}
          style={{ height: 'var(--kpi-accent-height)' }}
        />
      )}
      {children}
    </Card>
  );
}

/**
 * 仪表盘 KPI 卡片 — 稀疏数字优先（标签 → 大数字 → 可选小图标）
 */
export function DashboardStatCard({
  label,
  value,
  suffix,
  icon,
  iconWellClassName = STAT.iconWellMuted,
  valueClassName = STAT.value,
  accentBarClassName,
  loading,
  onClick,
  ariaLabel,
}: DashboardStatCardProps) {
  const inner = (
    <div className="flex flex-col gap-2.5">
      <div className="flex items-start justify-between gap-2">
        <p className={STAT.label}>{label}</p>
        {icon && (
          <div className={cn(STAT.iconWell, iconWellClassName, 'shrink-0')}>{icon}</div>
        )}
      </div>
      <div className="flex items-baseline gap-1.5 min-h-[1.75rem]">
        {loading ? (
          <Skeleton className="h-7 w-16" />
        ) : (
          <>
            <span className={valueClassName}>{value}</span>
            {suffix != null && suffix !== '' && (
              <span className={STAT.suffix}>{suffix}</span>
            )}
          </>
        )}
      </div>
    </div>
  );

  if (onClick) {
    return (
      <StatCardShell
        accentBarClassName={accentBarClassName}
        onClick={onClick}
        tabIndex={0}
        role="button"
        ariaLabel={ariaLabel}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            onClick();
          }
        }}
      >
        {inner}
      </StatCardShell>
    );
  }

  return <StatCardShell accentBarClassName={accentBarClassName}>{inner}</StatCardShell>;
}
