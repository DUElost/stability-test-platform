import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import {
  AlertTriangle,
  Boxes,
  Check,
  Copy,
  ExternalLink,
  RotateCcw,
  Search,
  Server,
  Smartphone,
  Usb,
  X,
} from 'lucide-react';
import { PageContainer, PageHeader } from '@/components/layout';
import { Button } from '@/components/ui/button';
import { useTheme } from '@/contexts/ThemeContext';
import { cn } from '@/lib/utils';
import topologyRaw from '@/features/lab-twin/config/labTopology.json';
import { LabSceneEngine } from '@/features/lab-twin/engine/LabSceneEngine';
import { TacticalMinimap } from '@/features/lab-twin/components/TacticalMinimap';
import { HubPortMatrix } from '@/features/lab-twin/components/DetailDrawer/HubPortMatrix';
import { generateMockPorts, MOCK_LINKS, MOCK_STATES } from '@/features/lab-twin/mock/mockData';
import type {
  CameraPreset,
  HostStatus,
  IntentFilter,
  LabTopologyConfig,
  PortInfo,
  RealtimeHostState,
} from '@/features/lab-twin/types/topology';

const topology = topologyRaw as unknown as LabTopologyConfig;

const PRESET_OPTIONS: ReadonlyArray<readonly [CameraPreset, string]> = [
  ['overview', '双室全景'],
  ['lab_a', '实验室 A'],
  ['lab_b', '实验室 B'],
  ['top_down', '正俯视'],
];

const INTENT_FILTERS: ReadonlyArray<readonly [IntentFilter, string]> = [
  ['all', '全部'],
  ['alert', '异常告警'],
  ['running', '运行中'],
  ['idle', '空闲'],
  ['hub_only', '仅看 Hub'],
];

const STATUS_META: Record<HostStatus, { label: string; badgeClass: string; dotClass: string }> = {
  running: {
    label: '运行中',
    badgeClass: 'border-success/40 bg-success/15 text-success',
    dotClass: 'bg-success',
  },
  idle: {
    label: '空闲',
    badgeClass: 'border-info/40 bg-info/15 text-info',
    dotClass: 'bg-info',
  },
  warning: {
    label: '链路预警',
    badgeClass: 'border-warning/40 bg-warning/15 text-warning',
    dotClass: 'bg-warning',
  },
  offline: {
    label: '离线告警',
    badgeClass: 'border-destructive/50 bg-destructive/15 text-destructive-text',
    dotClass: 'bg-destructive',
  },
};

function parseAssetRackId(assetId: string): string | null {
  const matched = topology.racks.find((r) => assetId.startsWith(`${r.id}-`));
  return matched ? matched.id : null;
}

export default function LabTwinPage() {
  const { resolvedTheme } = useTheme();
  const [searchParams, setSearchParams] = useSearchParams();
  const containerRef = useRef<HTMLDivElement>(null);
  const engineRef = useRef<LabSceneEngine | null>(null);
  const initialThemeRef = useRef(resolvedTheme);

  const [preset, setPreset] = useState<CameraPreset>('overview');
  const [intentFilter, setIntentFilter] = useState<IntentFilter>('all');
  const [searchText, setSearchText] = useState('');
  const [activeRack, setActiveRack] = useState<{ id: string; side: 'front' | 'back' } | null>(() => {
    const rackParam = searchParams.get('rack');
    const hostParam = searchParams.get('host');
    const resolvedRack = rackParam || (hostParam ? parseAssetRackId(hostParam) : null);
    if (resolvedRack && topology.racks.some((r) => r.id === resolvedRack)) {
      const sideParam = searchParams.get('side') === 'back' ? 'back' : 'front';
      return { id: resolvedRack, side: sideParam };
    }
    return null;
  });
  const [selectedAssetId, setSelectedAssetId] = useState<string | null>(() => {
    const hostParam = searchParams.get('host');
    const rackParam = searchParams.get('rack');
    const resolvedRack = rackParam || (hostParam ? parseAssetRackId(hostParam) : null);
    if (hostParam && resolvedRack && topology.racks.some((r) => r.id === resolvedRack)) {
      return hostParam;
    }
    return null;
  });
  const initialFocusRef = useRef({ rack: activeRack, assetId: selectedAssetId });
  const [selectedPort, setSelectedPort] = useState<PortInfo | null>(null);
  const [webglError, setWebglError] = useState<string | null>(null);
  const [copiedSummary, setCopiedSummary] = useState(false);

  const mockPorts = useMemo(() => generateMockPorts(32), []);
  const stateByAssetId = useMemo(
    () => new Map<string, RealtimeHostState>(MOCK_STATES.map((s) => [s.assetId, s])),
    [],
  );

  const alertRackIds = useMemo(() => {
    const ids = new Set<string>();
    for (const s of MOCK_STATES) {
      if (s.status === 'offline' || s.status === 'warning') {
        ids.add(s.rackId);
      }
    }
    return ids;
  }, []);

  const syncUrlParams = useCallback(
    (rackId: string | null, side: 'front' | 'back', hostId: string | null) => {
      const next = new URLSearchParams();
      if (rackId) {
        next.set('rack', rackId);
        next.set('side', side);
      }
      if (hostId) {
        next.set('host', hostId);
      }
      setSearchParams(next, { replace: true });
    },
    [setSearchParams],
  );

  const focusRackAndSync = useCallback(
    (rackId: string, side: 'front' | 'back', assetId: string | null = null) => {
      setActiveRack({ id: rackId, side });
      setSelectedAssetId(assetId);
      setSelectedPort(null);
      engineRef.current?.selectAsset(assetId);
      engineRef.current?.focusRack(rackId, side, Boolean(assetId));
      syncUrlParams(rackId, side, assetId);
    },
    [syncUrlParams],
  );

  // 初始化 Three.js 引擎并读取首屏深链参数
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    let engine: LabSceneEngine | null = null;
    try {
      engine = new LabSceneEngine(
        el,
        topology,
        MOCK_LINKS,
        {
          onSelectRack: (id, side) => {
            focusRackAndSync(id, side, null);
          },
          onSelectAsset: (assetId, rackId, side) => {
            focusRackAndSync(rackId, side, assetId);
          },
        },
        initialThemeRef.current,
      );
      engine.patchRealtimeStatus(MOCK_STATES);
      engineRef.current = engine;
    } catch (err) {
      const message = err instanceof Error ? err.message : '当前浏览器环境不支持 WebGL 3D 渲染';
      queueMicrotask(() => setWebglError(message));
    }

    const { rack: initialRack, assetId: initialAssetId } = initialFocusRef.current;
    if (initialRack) {
      engine?.focusRack(initialRack.id, initialRack.side, Boolean(initialAssetId));
      if (initialAssetId) {
        engine?.selectAsset(initialAssetId);
      }
    }

    return () => {
      engine?.dispose();
      engineRef.current = null;
    };
    // 仅在挂载时初始化 WebGL 实例，主题与筛选变化走独立增量同步 effect
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 跟随 STP 全局亮/暗主题
  useEffect(() => {
    engineRef.current?.setTheme(resolvedTheme);
  }, [resolvedTheme]);

  // 意图筛选联动 3D LED 指示灯
  useEffect(() => {
    engineRef.current?.applyIntentFilter(intentFilter);
  }, [intentFilter]);

  const handlePreset = (nextPreset: CameraPreset) => {
    setPreset(nextPreset);
    setActiveRack(null);
    setSelectedAssetId(null);
    setSelectedPort(null);
    engineRef.current?.setPreset(nextPreset);
    syncUrlParams(null, 'front', null);
  };

  const toggleSide = () => {
    if (!activeRack) return;
    const nextSide = activeRack.side === 'front' ? 'back' : 'front';
    focusRackAndSync(activeRack.id, nextSide, selectedAssetId);
  };

  const closeDetailDrawer = () => {
    setSelectedAssetId(null);
    setSelectedPort(null);
    engineRef.current?.selectAsset(null);
    if (activeRack) {
      engineRef.current?.focusRack(activeRack.id, activeRack.side, false);
      syncUrlParams(activeRack.id, activeRack.side, null);
    } else {
      syncUrlParams(null, 'front', null);
    }
  };

  // 搜索匹配（机架号 / IP / 主机名 / 测试专项 / 资产 ID）
  const searchMatches = useMemo(() => {
    const q = searchText.trim().toLowerCase();
    if (!q) return [];
    const matchedStates = MOCK_STATES.filter(
      (s) =>
        s.assetId.toLowerCase().includes(q) ||
        s.rackId.toLowerCase().includes(q) ||
        s.ip.toLowerCase().includes(q) ||
        s.hostName.toLowerCase().includes(q) ||
        (s.specialty?.toLowerCase().includes(q) ?? false) ||
        (s.project?.toLowerCase().includes(q) ?? false),
    );
    return matchedStates.slice(0, 6);
  }, [searchText]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const q = searchText.trim();
    if (!q) return;

    if (searchMatches.length > 0) {
      const first = searchMatches[0]!;
      focusRackAndSync(first.rackId, first.side, first.assetId);
      setSearchText('');
      return;
    }

    const rackHit = topology.racks.find((r) => r.id.toLowerCase() === q.toLowerCase());
    if (rackHit) {
      focusRackAndSync(rackHit.id, 'front', null);
      setSearchText('');
    }
  };

  const activeRackObj = topology.racks.find((r) => r.id === activeRack?.id);
  const activeTemplate = activeRackObj ? topology.templates[activeRackObj.templateId] : undefined;
  const isDoubleSided = Boolean(activeTemplate?.doubleSided);
  const isHubSelected = Boolean(selectedAssetId?.includes('hub_32'));
  const selectedState = selectedAssetId ? stateByAssetId.get(selectedAssetId) : undefined;
  const relatedLinks = useMemo(
    () =>
      selectedAssetId
        ? MOCK_LINKS.filter((l) => l.hostId === selectedAssetId || l.hubId === selectedAssetId)
        : [],
    [selectedAssetId],
  );

  const summaryCounts = useMemo(() => {
    let alerts = 0;
    let running = 0;
    for (const s of MOCK_STATES) {
      if (s.status === 'offline' || s.status === 'warning') alerts += 1;
      if (s.status === 'running') running += 1;
    }
    return { racks: topology.racks.length, alerts, running };
  }, []);

  const handleCopyLocationSummary = async () => {
    if (!selectedAssetId) return;
    const rackLabel = activeRackObj
      ? `${activeRackObj.labId} · 机架 ${activeRackObj.id}(${activeRack?.side === 'back' ? '背面' : '正面'})`
      : '未定位机架';
    const parts = [
      rackLabel,
      `资产 ${selectedAssetId}`,
      selectedState?.hostName ? `主机 ${selectedState.hostName}` : null,
      selectedState?.ip ? `IP ${selectedState.ip}` : null,
      selectedState?.specialty ? `专项 ${selectedState.specialty}` : null,
      selectedPort?.sn ? `USB 口${selectedPort.portNo} (${selectedPort.sn})` : null,
    ].filter(Boolean);
    try {
      await navigator.clipboard?.writeText(parts.join(' | '));
      setCopiedSummary(true);
      window.setTimeout(() => setCopiedSummary(false), 1500);
    } catch {
      // ignore clipboard denial
    }
  };

  return (
    <PageContainer width="bleed" scrollable={false}>
      <PageHeader
        title="实验室 3D 视图"
        subtitle="预览原型 · 双实验室 9 座机架演示拓扑（待按现场实测规格与 Host API 对接）"
      />

      <div
        data-testid="lab-twin-viewport"
        className="relative flex-1 min-h-0 w-full overflow-hidden bg-background text-foreground"
      >
        {/* 3D 画布挂载点 */}
        <div ref={containerRef} className="h-full w-full" />

        {/* 无 WebGL 环境降级提示（单元测试 / 禁用 GPU 时仍可操作 2D 小地图与详情面板） */}
        {webglError && (
          <div
            role="status"
            className="pointer-events-none absolute inset-0 flex items-center justify-center p-6"
          >
            <div className="pointer-events-auto max-w-md rounded-xl border border-border bg-card/95 p-4 text-center shadow-lg">
              <div className="mx-auto mb-2 flex h-10 w-10 items-center justify-center rounded-full bg-warning/15 text-warning">
                <Boxes className="h-5 w-5" />
              </div>
              <div className="text-sm font-semibold text-foreground">3D 画布已降级为 2D 拓扑模式</div>
              <p className="mt-1 text-xs text-muted-foreground">
                当前环境未能初始化 WebGL（{webglError}）。你仍可通过左下角 2D 战术小地图与顶部搜索定位机架和节点。
              </p>
            </div>
          </div>
        )}

        {/* 顶部 HUD：流式两栏布局，确保 1280x800 下图例与筛选条零重叠 */}
        <div className="pointer-events-none absolute inset-x-4 top-3 z-10 flex flex-col gap-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="pointer-events-auto flex flex-wrap items-center gap-2">
              {/* 面包屑与演示标识 */}
              <div className="flex items-center gap-2 rounded-xl border border-border bg-card/90 px-3 py-1.5 text-xs shadow-sm backdrop-blur">
                <button
                  type="button"
                  onClick={() => handlePreset('overview')}
                  className="whitespace-nowrap font-medium text-foreground transition-colors hover:text-primary"
                >
                  双室全景
                </button>
                {activeRack && (
                  <>
                    <span className="text-muted-foreground">/</span>
                    <span className="whitespace-nowrap font-mono font-medium text-primary">
                      {activeRackObj?.labId} · {activeRack.id} ({activeRack.side === 'front' ? '正面' : '背面'})
                    </span>
                  </>
                )}
                <span className="ml-1 whitespace-nowrap rounded-full border border-warning/40 bg-warning/15 px-2 py-0.5 text-[10px] font-medium text-warning">
                  Mock 预览
                </span>
              </div>

              {/* 快速定位搜索框 */}
              <form onSubmit={handleSearchSubmit} className="relative">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
                <input
                  type="text"
                  value={searchText}
                  onChange={(e) => setSearchText(e.target.value)}
                  placeholder="搜机架 / IP / 专项 (如 B-4、Monkey)"
                  aria-label="搜索机架、主机 IP 或测试专项"
                  className="h-8 w-52 rounded-xl border border-border bg-card/90 pl-8 pr-7 text-xs text-foreground placeholder:text-muted-foreground shadow-sm backdrop-blur focus:border-primary focus:outline-none xl:w-64"
                />
                {searchText && (
                  <button
                    type="button"
                    onClick={() => setSearchText('')}
                    aria-label="清空搜索"
                    className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                )}

                {searchMatches.length > 0 && (
                  <div className="absolute left-0 top-9 z-30 w-72 rounded-xl border border-border bg-card/95 p-1.5 shadow-xl backdrop-blur">
                    {searchMatches.map((item) => {
                      const meta = STATUS_META[item.status];
                      return (
                        <button
                          key={item.assetId}
                          type="button"
                          onClick={() => {
                            focusRackAndSync(item.rackId, item.side, item.assetId);
                            setSearchText('');
                          }}
                          className="flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors hover:bg-muted"
                        >
                          <div className="min-w-0">
                            <div className="truncate font-mono font-medium text-foreground">
                              {item.hostName} · {item.ip}
                            </div>
                            <div className="truncate text-[11px] text-muted-foreground">
                              机架 {item.rackId}
                              {item.specialty ? ` · ${item.specialty}` : ' · 空闲'}
                            </div>
                          </div>
                          <span
                            className={cn(
                              'ml-2 shrink-0 rounded-full border px-1.5 py-0.5 text-[10px]',
                              meta.badgeClass,
                            )}
                          >
                            {meta.label}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                )}
              </form>
            </div>

            {/* 右上角机位预设 + 意图筛选 */}
            <div className="pointer-events-auto flex flex-wrap items-center justify-end gap-2">
              <div
                role="group"
                aria-label="视角预设"
                className="flex items-center gap-1 rounded-xl border border-border bg-card/90 p-1 text-xs shadow-sm backdrop-blur"
              >
                {PRESET_OPTIONS.map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => handlePreset(key)}
                    className={cn(
                      'whitespace-nowrap rounded-lg px-2.5 py-1 font-medium transition-colors',
                      !activeRack && preset === key
                        ? 'bg-primary text-primary-foreground'
                        : 'text-muted-foreground hover:bg-muted hover:text-foreground',
                    )}
                  >
                    {label}
                  </button>
                ))}
              </div>

              <div
                role="group"
                aria-label="状态筛选"
                className="flex items-center gap-1 rounded-xl border border-border bg-card/90 p-1 text-xs shadow-sm backdrop-blur"
              >
                {INTENT_FILTERS.map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setIntentFilter(key)}
                    className={cn(
                      'whitespace-nowrap rounded-lg px-2 py-1 text-[11px] font-medium transition-colors',
                      intentFilter === key
                        ? 'bg-primary/15 text-primary'
                        : 'text-muted-foreground hover:bg-muted hover:text-foreground',
                    )}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
          </div>

          {/* 紧凑图例与概览指标（流式排在顶栏下方，永不遮挡换行按钮） */}
          <div className="hidden md:flex">
            <div className="pointer-events-auto flex items-center gap-3 rounded-xl border border-border bg-card/85 px-3 py-1.5 text-[11px] text-muted-foreground shadow-sm backdrop-blur">
              <span>机架 {summaryCounts.racks}</span>
              <span className="flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-success" />
                运行 {summaryCounts.running}
              </span>
              <span className="flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-destructive" />
                异常 {summaryCounts.alerts}
              </span>
              <span className="border-l border-border pl-2 text-[10px]">
                点击机架 → L2 正反聚焦 · 再点设备 → L3 飞线与端口
              </span>
            </div>
          </div>
        </div>

        {/* L2/L3 双向机架翻转按钮 */}
        {activeRack && isDoubleSided && (
          <div className="pointer-events-none absolute inset-x-0 bottom-6 flex justify-center">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={toggleSide}
              className="pointer-events-auto gap-1.5 rounded-full border-primary/50 bg-card/95 shadow-lg backdrop-blur hover:bg-primary hover:text-primary-foreground"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              切换至{activeRack.side === 'front' ? '背面' : '正面'}视角 (180° 绕行)
            </Button>
          </div>
        )}

        {/* 左下角 2D 战术小地图 */}
        <div className="pointer-events-none absolute bottom-4 left-4">
          <TacticalMinimap
            topology={topology}
            activeRackId={activeRack?.id ?? null}
            activeSide={activeRack?.side ?? 'front'}
            alertRackIds={alertRackIds}
            onSelectRack={(id, side) => focusRackAndSync(id, side, null)}
          />
        </div>

        {/* 右侧 L3 资产详情浮动面板 */}
        {selectedAssetId && (
          <aside
            data-testid="lab-twin-detail-panel"
            aria-label="节点详情面板"
            className="pointer-events-auto absolute bottom-4 right-4 top-24 z-20 flex w-96 max-w-[calc(100%-2rem)] flex-col rounded-2xl border border-border bg-card/95 p-4 shadow-2xl backdrop-blur xl:top-16"
          >
            <div className="mb-3 flex items-start justify-between gap-2 border-b border-border pb-3">
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  {isHubSelected ? (
                    <Usb className="h-4 w-4 shrink-0 text-primary" />
                  ) : (
                    <Server className="h-4 w-4 shrink-0 text-primary" />
                  )}
                  <span className="truncate font-mono text-sm font-semibold text-foreground">
                    {selectedState?.hostName ?? selectedAssetId}
                  </span>
                </div>
                <div className="mt-0.5 truncate font-mono text-[11px] text-muted-foreground">
                  {activeRackObj
                    ? `${activeRackObj.labId} · 机架 ${activeRackObj.id} (${activeRack?.side === 'back' ? '背面' : '正面'})`
                    : selectedAssetId}
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-1">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={handleCopyLocationSummary}
                  title="复制现场定位摘要"
                  className="h-7 px-2 text-xs"
                >
                  {copiedSummary ? (
                    <>
                      <Check className="mr-1 h-3.5 w-3.5 text-success" />
                      已复制
                    </>
                  ) : (
                    <>
                      <Copy className="mr-1 h-3.5 w-3.5" />
                      定位
                    </>
                  )}
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={closeDetailDrawer}
                  aria-label="关闭详情"
                  className="h-7 w-7 p-0"
                >
                  <X className="h-4 w-4" />
                </Button>
              </div>
            </div>

            <div className="flex-1 space-y-3 overflow-y-auto text-xs">
              {/* 状态与实时专项卡片 */}
              {selectedState ? (
                <div className="space-y-2 rounded-xl border border-border bg-muted/40 p-3">
                  <div className="flex items-center justify-between">
                    <span className="font-mono text-foreground">{selectedState.ip}</span>
                    <span
                      className={cn(
                        'rounded-full border px-2 py-0.5 text-[11px] font-medium',
                        STATUS_META[selectedState.status].badgeClass,
                      )}
                    >
                      {STATUS_META[selectedState.status].label}
                    </span>
                  </div>
                  <div className="grid grid-cols-2 gap-2 pt-1 text-[11px]">
                    <div className="rounded-lg border border-border/70 bg-background/70 p-2">
                      <div className="text-muted-foreground">当前测试专项</div>
                      <div className="mt-0.5 font-medium text-foreground">
                        {selectedState.specialty ?? '当前空闲'}
                      </div>
                    </div>
                    <div className="rounded-lg border border-border/70 bg-background/70 p-2">
                      <div className="text-muted-foreground">在线设备</div>
                      <div className="mt-0.5 font-mono font-medium text-foreground tabular-nums">
                        {selectedState.onlineDevices} / {selectedState.totalDevices}
                      </div>
                    </div>
                  </div>
                  {selectedState.alertMessage && (
                    <div className="flex items-start gap-2 rounded-lg border border-destructive/40 bg-destructive/10 p-2 text-[11px] text-destructive-text">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <span>{selectedState.alertMessage}</span>
                    </div>
                  )}
                </div>
              ) : (
                <div className="rounded-xl border border-border bg-muted/40 p-3 text-muted-foreground">
                  演示槽位 <span className="font-mono text-foreground">{selectedAssetId}</span> 尚未绑定真实主机数据（后续由 Host 物理坐标字段自动映射）。
                </div>
              )}

              {/* Hub 端口矩阵或主机关联飞线说明 */}
              {isHubSelected ? (
                <div className="space-y-2">
                  <HubPortMatrix
                    ports={mockPorts}
                    selectedPortNo={selectedPort?.portNo ?? null}
                    onSelectPort={(port) => setSelectedPort(port)}
                  />
                  {selectedPort && (
                    <div className="rounded-xl border border-primary/40 bg-primary/5 p-3">
                      <div className="flex items-center justify-between">
                        <span className="flex items-center gap-1.5 font-mono font-semibold text-foreground">
                          <Smartphone className="h-3.5 w-3.5 text-primary" />
                          端口 #{selectedPort.portNo}
                        </span>
                        <span className="text-[11px] text-muted-foreground">
                          {selectedPort.status === 'online'
                            ? '在线'
                            : selectedPort.status === 'offline'
                              ? '离线异常'
                              : '空口'}
                        </span>
                      </div>
                      {selectedPort.sn ? (
                        <div className="mt-1.5 space-y-1 text-[11px] text-muted-foreground">
                          <div>
                            串号：<span className="font-mono text-foreground">{selectedPort.sn}</span>
                          </div>
                          {selectedPort.model && <div>机型：{selectedPort.model}</div>}
                          {selectedPort.specialty && <div>当前专项：{selectedPort.specialty}</div>}
                          <div className="pt-1">
                            <Link
                              to={`/devices?q=${encodeURIComponent(selectedPort.sn)}`}
                              className="inline-flex items-center gap-1 font-medium text-primary hover:underline"
                            >
                              前往物理设备页查看
                              <ExternalLink className="h-3 w-3" />
                            </Link>
                          </div>
                        </div>
                      ) : (
                        <p className="mt-1 text-[11px] text-muted-foreground">该 USB 槽位当前未插入设备。</p>
                      )}
                    </div>
                  )}
                </div>
              ) : (
                <div className="space-y-2 rounded-xl border border-border bg-muted/40 p-3">
                  <div className="font-medium text-foreground">关联 USB Hub 拓扑飞线</div>
                  {relatedLinks.length > 0 ? (
                    <div className="space-y-1.5">
                      {relatedLinks.map((link) => (
                        <button
                          key={`${link.hostId}-${link.hubId}-${link.channel}`}
                          type="button"
                          onClick={() => {
                            const hubRack = parseAssetRackId(link.hubId) ?? activeRack?.id ?? 'A-1';
                            focusRackAndSync(hubRack, activeRack?.side ?? 'front', link.hubId);
                          }}
                          className="flex w-full items-center justify-between rounded-lg border border-border bg-background/80 px-2.5 py-1.5 text-left transition-colors hover:border-primary"
                        >
                          <span className="truncate font-mono text-[11px] text-foreground">
                            {link.hubId}
                          </span>
                          <span className="ml-2 shrink-0 rounded bg-primary/15 px-1.5 py-0.5 font-mono text-[10px] text-primary">
                            {link.channel}
                          </span>
                        </button>
                      ))}
                    </div>
                  ) : (
                    <p className="text-[11px] text-muted-foreground">
                      当前节点暂未配置演示连线；接入真实拓扑后将自动高亮所属 USB Hub。
                    </p>
                  )}
                </div>
              )}

              {/* 跨页快捷跳转（双向关联入口） */}
              <div className="flex flex-wrap gap-2 pt-1">
                {selectedState?.ip && (
                  <Link
                    to={`/hosts?q=${encodeURIComponent(selectedState.ip)}`}
                    className="inline-flex items-center gap-1 rounded-lg border border-border bg-background px-2.5 py-1.5 text-[11px] font-medium text-foreground transition-colors hover:border-primary hover:text-primary"
                  >
                    <Server className="h-3.5 w-3.5" />
                    打开主机集群
                    <ExternalLink className="h-3 w-3" />
                  </Link>
                )}
                {selectedState?.planRunId && (
                  <Link
                    to={`/execution/plan-runs/${selectedState.planRunId}`}
                    className="inline-flex items-center gap-1 rounded-lg border border-border bg-background px-2.5 py-1.5 text-[11px] font-medium text-foreground transition-colors hover:border-primary hover:text-primary"
                  >
                    查看任务 #{selectedState.planRunId}
                    <ExternalLink className="h-3 w-3" />
                  </Link>
                )}
              </div>
            </div>
          </aside>
        )}
      </div>
    </PageContainer>
  );
}
