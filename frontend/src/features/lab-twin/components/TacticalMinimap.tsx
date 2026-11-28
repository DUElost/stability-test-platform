import React from 'react';
import { cn } from '@/lib/utils';
import type { LabTopologyConfig } from '../types/topology';

interface TacticalMinimapProps {
  topology: LabTopologyConfig;
  activeRackId: string | null;
  activeSide?: 'front' | 'back';
  alertRackIds?: ReadonlySet<string>;
  onSelectRack: (rackId: string, side: 'front' | 'back') => void;
}

export const TacticalMinimap: React.FC<TacticalMinimapProps> = ({
  topology,
  activeRackId,
  activeSide = 'front',
  alertRackIds,
  onSelectRack,
}) => {
  return (
    <div className="pointer-events-auto w-80 rounded-xl border border-border bg-card/90 p-3 shadow-lg backdrop-blur">
      <div className="mb-2 flex items-center justify-between text-[11px] text-muted-foreground">
        <span className="font-semibold text-foreground">2D 平面战术小地图</span>
        <span>点击机架直达 L2</span>
      </div>
      <div className="grid grid-cols-2 gap-2 text-[11px]">
        {(['Lab-A', 'Lab-B'] as const).map((labId) => (
          <div key={labId} className="rounded-lg border border-border/80 bg-muted/40 p-2">
            <div className="mb-1.5 font-mono text-[10px] font-medium text-muted-foreground">
              {labId}
            </div>
            <div className="space-y-1.5">
              {topology.racks
                .filter((r) => r.labId === labId)
                .map((r) => {
                  const tpl = topology.templates[r.templateId];
                  const isActive = activeRackId === r.id;
                  const hasAlert = alertRackIds?.has(r.id) ?? false;
                  return (
                    <div
                      key={r.id}
                      className={cn(
                        'flex items-center justify-between rounded border px-2 py-1 transition-colors',
                        isActive
                          ? 'border-primary bg-primary/15 text-primary'
                          : hasAlert
                            ? 'border-destructive/50 bg-destructive/10 text-foreground'
                            : 'border-border bg-background/80 text-foreground',
                      )}
                    >
                      <button
                        type="button"
                        onClick={() => onSelectRack(r.id, 'front')}
                        className="flex items-center gap-1.5 whitespace-nowrap font-mono font-medium hover:text-primary"
                      >
                        {hasAlert && (
                          <span
                            aria-label="存在告警"
                            className="h-1.5 w-1.5 shrink-0 rounded-full bg-destructive"
                          />
                        )}
                        <span>
                          {r.id} {r.rotationY === 270 ? '↕' : '↔'}
                        </span>
                      </button>
                      {tpl?.doubleSided ? (
                        <div className="flex gap-1 text-[10px]">
                          <button
                            type="button"
                            onClick={() => onSelectRack(r.id, 'front')}
                            className={cn(
                              'rounded px-1.5 py-0.5 transition-colors',
                              isActive && activeSide === 'front'
                                ? 'bg-primary text-primary-foreground'
                                : 'bg-muted text-muted-foreground hover:bg-primary hover:text-primary-foreground',
                            )}
                          >
                            前
                          </button>
                          <button
                            type="button"
                            onClick={() => onSelectRack(r.id, 'back')}
                            className={cn(
                              'rounded px-1.5 py-0.5 transition-colors',
                              isActive && activeSide === 'back'
                                ? 'bg-primary text-primary-foreground'
                                : 'bg-muted text-muted-foreground hover:bg-primary hover:text-primary-foreground',
                            )}
                          >
                            后
                          </button>
                        </div>
                      ) : (
                        <span className="text-[10px] text-muted-foreground">单向</span>
                      )}
                    </div>
                  );
                })}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
};
