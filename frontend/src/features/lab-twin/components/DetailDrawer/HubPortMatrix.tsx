import React from 'react';
import { cn } from '@/lib/utils';
import type { PortInfo } from '../../types/topology';

interface HubPortMatrixProps {
  ports: PortInfo[];
  selectedPortNo?: number | null;
  onSelectPort?: (port: PortInfo) => void;
}

export const HubPortMatrix: React.FC<HubPortMatrixProps> = ({
  ports,
  selectedPortNo = null,
  onSelectPort,
}) => {
  const renderBank = (title: string, slice: PortInfo[]) => {
    const onlineCount = slice.filter((p) => p.status === 'online').length;
    const offlineCount = slice.filter((p) => p.status === 'offline').length;
    return (
      <div className="rounded-lg border border-border bg-muted/40 p-3">
        <div className="mb-2 flex items-center justify-between text-xs text-muted-foreground">
          <span className="font-mono font-medium text-foreground">{title}</span>
          <span className="tabular-nums">
            在线 {onlineCount}/{slice.length}
            {offlineCount > 0 ? ` · 异常 ${offlineCount}` : ''}
          </span>
        </div>
        <div className="grid grid-cols-8 gap-1.5">
          {slice.map((p) => {
            const isSelected = selectedPortNo === p.portNo;
            return (
              <button
                key={p.portNo}
                type="button"
                onClick={() => onSelectPort?.(p)}
                title={
                  p.sn
                    ? `口 ${p.portNo}: ${p.sn}${p.specialty ? ` (${p.specialty})` : ''}`
                    : `口 ${p.portNo}: 空闲`
                }
                aria-pressed={isSelected}
                className={cn(
                  'flex h-7 items-center justify-center rounded border font-mono text-[11px] transition-colors',
                  p.status === 'online' &&
                    'border-success/40 bg-success/15 text-success hover:bg-success/25',
                  p.status === 'offline' &&
                    'animate-pulse border-destructive/60 bg-destructive/15 text-destructive-text hover:bg-destructive/25',
                  p.status === 'empty' &&
                    'border-border bg-background/70 text-muted-foreground/60 hover:bg-muted',
                  isSelected && 'ring-2 ring-primary ring-offset-1 ring-offset-background',
                )}
              >
                {p.portNo}
              </button>
            );
          })}
        </div>
      </div>
    );
  };

  if (ports.length <= 16) {
    return (
      <div className="space-y-3">
        {renderBank(`主通道 (端口 01 - ${String(ports.length).padStart(2, '0')})`, ports)}
      </div>
    );
  }

  return (
    <div className="space-y-3">
      {renderBank('CH-A (端口 01 - 16)', ports.slice(0, 16))}
      {renderBank(`CH-B (端口 17 - ${ports.length})`, ports.slice(16))}
    </div>
  );
};
