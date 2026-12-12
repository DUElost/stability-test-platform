import { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Code2,
  Cpu,
  FileCode,
  Info,
  Layers,
  Package,
  RefreshCw,
  ShieldCheck,
  Tag,
} from 'lucide-react';
import { PageContainer, PageHeader } from '@/components/layout';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { ClickableRow } from '@/components/ui/clickable-row';
import { EmptyState, SearchEmptyState } from '@/components/ui/empty-state';
import { ErrorState } from '@/components/ui/error-state';
import { FilterSearchInput, FilterWorkbench } from '@/components/ui/filter-bar';
import { PageSkeleton } from '@/components/ui/loading-skeleton';
import { SearchableSelect, type SearchableSelectOption } from '@/components/ui/searchable-select';
import {
  Sheet,
  SheetBody,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { StateTabs } from '@/components/ui/state-tabs';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { ENTITY_LABELS } from '@/constants/entityLabels';
import { INTERACTIVE, LAYOUT, STATUS_CHIP, TEXT } from '@/design-system';
import { useAuthSession } from '@/hooks/useAuthSession';
import { useToast } from '@/hooks/useToast';
import { useUrlFilterParams } from '@/hooks/useUrlFilterState';
import { cn } from '@/lib/utils';
import { api, toApiError, type ScriptEntry, type ToolPackageFamily } from '@/utils/api';

type ScriptLibraryTab = 'scripts' | 'packages';

interface ScriptFamily {
  name: string;
  displayName: string | null;
  latest: ScriptEntry;
  versions: ScriptEntry[];
  role: string;
  specialties: string[];
  platforms: string[];
  category: string | null;
  scriptType: string;
}

const ROLE_ORDER = ['common_init', 'specialty_init', 'patrol', 'teardown', 'ops'] as const;

const ROLE_LABELS: Record<string, string> = {
  common_init: '通用前置',
  specialty_init: '专项启动',
  patrol: '周期巡检',
  teardown: '收尾与归还',
  ops: '运维 / 刷机',
};

const INFO_CHIP = 'bg-info/10 text-info';

const ROLE_CHIP_CLASS: Record<string, string> = {
  common_init: STATUS_CHIP.primary,
  specialty_init: INFO_CHIP,
  patrol: STATUS_CHIP.warning,
  teardown: STATUS_CHIP.success,
  ops: STATUS_CHIP.muted,
};

const SPECIALTY_LABELS: Record<string, string> = {
  monkey: 'Monkey',
  mtbf: 'MTBF',
  'power-cycle': '开关机',
  sleep: '休眠唤醒',
  gpu: 'GPU',
  'aging-ddr': '老化 DDR',
  flash: '刷机',
  ops: '运维诊断',
};

const PLATFORM_LABELS: Record<string, string> = {
  mtk: 'MTK',
  unisoc: '展锐 (UNISOC)',
  qcom: '高通 (QCOM)',
};

const CROSS_SPECIALTY_VALUE = '__common__';
const UNIVERSAL_PLATFORM_VALUE = '__universal__';

function compareVersionDesc(a: ScriptEntry, b: ScriptEntry): number {
  const pa = a.version.split(/[^0-9]+/).filter(Boolean).map(Number);
  const pb = b.version.split(/[^0-9]+/).filter(Boolean).map(Number);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i += 1) {
    const diff = (pb[i] ?? 0) - (pa[i] ?? 0);
    if (diff !== 0) return diff;
  }
  const cmp = b.version.localeCompare(a.version);
  return cmp !== 0 ? cmp : b.id - a.id;
}

function groupScriptFamilies(scripts: ScriptEntry[]): ScriptFamily[] {
  const byName = new Map<string, ScriptEntry[]>();
  for (const s of scripts) {
    const bucket = byName.get(s.name);
    if (bucket) bucket.push(s);
    else byName.set(s.name, [s]);
  }

  const families: ScriptFamily[] = [];
  for (const [name, entries] of byName.entries()) {
    const versions = [...entries].sort(compareVersionDesc);
    const latest = versions[0];
    const tags = latest.tags;
    families.push({
      name,
      displayName: latest.display_name ?? null,
      latest,
      versions,
      role: tags?.role || 'ops',
      specialties: tags?.specialties ?? [],
      platforms: tags?.platforms ?? [],
      category: latest.category ?? null,
      scriptType: latest.script_type,
    });
  }

  families.sort((a, b) => a.name.localeCompare(b.name));
  return families;
}

function formatSpecialtyLabel(key: string): string {
  return SPECIALTY_LABELS[key] ?? key;
}

function formatPlatformLabel(key: string): string {
  return PLATFORM_LABELS[key] ?? key.toUpperCase();
}

function shortSha(sha: string | null | undefined): string {
  if (!sha) return '—';
  return sha.length > 12 ? sha.slice(0, 12) : sha;
}

/** ADR-0029 P2-10：脚本被哪些项目的 Plan 使用过（在抽屉打开时懒加载）。 */
function UsageSection({ script }: { script: ScriptEntry }) {
  const usageQ = useQuery({
    queryKey: ['script-usage', script.id],
    queryFn: () => api.scripts.usage(script.id, 30),
  });
  const projects = usageQ.data?.projects ?? [];

  return (
    <div className="space-y-2 text-xs">
      <span className={cn('font-medium', TEXT.subtitle)}>
        使用统计（近 30 天 · 被哪些项目的 Plan 用过）
      </span>
      {usageQ.isLoading ? (
        <p className={TEXT.subtitle}>加载中…</p>
      ) : usageQ.isError ? (
        // #3496（B2-G8）：用量是版本退役的判断依据，失败被读成「无人使用」会误导决策。
        <div className={cn('flex items-center justify-between gap-2', TEXT.destructive)}>
          <span>使用统计加载失败，暂无法判断近 30 天使用记录。</span>
          <button
            type="button"
            onClick={() => void usageQ.refetch()}
            className="underline underline-offset-2"
          >
            重试
          </button>
        </div>
      ) : projects.length === 0 ? (
        <p className={TEXT.subtitle}>近 30 天无 Plan 使用记录</p>
      ) : (
        <div className="space-y-1.5">
          {projects.map((p) => (
            <div key={p.project_key} className="space-y-0.5 rounded-md border border-border/60 bg-muted/20 px-2.5 py-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono font-medium text-foreground">{p.project_key}</span>
                <span className={TEXT.subtitle}>
                  {p.run_count} 次 run · 成功 {p.success_count}
                </span>
                <span
                  className={cn(
                    'font-medium tabular-nums',
                    p.success_rate >= 0.8
                      ? 'text-success'
                      : p.success_rate >= 0.5
                        ? 'text-warning'
                        : TEXT.destructive,
                  )}
                >
                  {(p.success_rate * 100).toFixed(0)}%
                </span>
                {p.plan_count > 0 && (
                  <span className={TEXT.subtitle}>{p.plan_count} 个 Plan 引用</span>
                )}
              </div>
              {p.versions_used.length > 1 && (
                <div className={cn('pl-2', TEXT.subtitle)}>
                  执行版本：
                  {p.versions_used.map((v) => (
                    <span key={v.script_version} className="ml-2 font-mono">
                      v{v.script_version} ({v.run_count})
                    </span>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

interface ScriptFamilyDetailSheetProps {
  family: ScriptFamily | null;
  selectedVersion: string | null;
  onSelectVersion: (version: string) => void;
  onClose: () => void;
}

function ScriptFamilyDetailSheet({
  family,
  selectedVersion,
  onSelectVersion,
  onClose,
}: ScriptFamilyDetailSheetProps) {
  const activeScript = useMemo(() => {
    if (!family) return null;
    if (selectedVersion) {
      const matched = family.versions.find((v) => v.version === selectedVersion);
      if (matched) return matched;
    }
    return family.latest;
  }, [family, selectedVersion]);

  return (
    <Sheet open={Boolean(family)} onOpenChange={(open) => { if (!open) onClose(); }}>
      <SheetContent size="lg" data-testid="script-detail-sheet">
        {family && activeScript && (
          <>
            <SheetHeader>
              <div className="flex flex-wrap items-center gap-2 pr-8">
                <SheetTitle className="font-mono">{family.name}</SheetTitle>
                <span className={cn('rounded px-1.5 py-0.5 text-xs font-medium', ROLE_CHIP_CLASS[family.role] ?? STATUS_CHIP.muted)}>
                  {ROLE_LABELS[family.role] ?? family.role}
                </span>
                <span className={cn('rounded px-1.5 py-0.5 text-xs', STATUS_CHIP.muted)}>
                  {family.versions.length} 个活跃版本
                </span>
              </div>
              <SheetDescription>
                {family.displayName && family.displayName !== family.name
                  ? `${family.displayName} · ADR-0051 只读脚本发布单元`
                  : 'ADR-0051 只读脚本发布单元（修改代码或默认参数须登记新版本并扫描入库）'}
              </SheetDescription>
            </SheetHeader>

            <SheetBody className="space-y-5">
              <div className="flex items-start gap-2 rounded-lg border border-border/80 bg-muted/30 px-3 py-2.5 text-xs text-muted-foreground">
                <Info className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
                <span>
                  脚本发布单元遵循 ADR-0051 不可原地修改约束：更新实现或默认参数请在代码仓库登记新版本后执行目录扫描，前端不提供手动建版本入口。
                </span>
              </div>

              {/* 分类与能力 */}
              <div className="grid grid-cols-1 gap-3 rounded-lg border border-border/70 p-3 text-xs sm:grid-cols-2">
                <div>
                  <span className={TEXT.subtitle}>适用专项</span>
                  <div className="mt-1 flex flex-wrap gap-1">
                    {family.specialties.length === 0 ? (
                      <Badge variant="secondary" className="font-normal">跨专项通用</Badge>
                    ) : (
                      family.specialties.map((sp) => (
                        <Badge key={sp} variant="outline" className="font-normal">
                          {formatSpecialtyLabel(sp)}
                        </Badge>
                      ))
                    )}
                  </div>
                </div>
                <div>
                  <span className={TEXT.subtitle}>平台范围</span>
                  <div className="mt-1 flex flex-wrap gap-1">
                    {family.platforms.length === 0 ? (
                      <Badge variant="secondary" className="font-normal">全平台</Badge>
                    ) : (
                      family.platforms.map((pl) => (
                        <Badge key={pl} variant="outline" className="font-normal">
                          {formatPlatformLabel(pl)}
                        </Badge>
                      ))
                    )}
                  </div>
                </div>
                <div>
                  <span className={TEXT.subtitle}>运行位置 / 语言</span>
                  <p className="mt-1 font-medium text-foreground">
                    {family.category || '未分类'} · {family.scriptType}
                  </p>
                </div>
                <div>
                  <span className={TEXT.subtitle}>宿主能力要求</span>
                  <div className="mt-1 flex flex-wrap gap-1">
                    {activeScript.capabilities && activeScript.capabilities.length > 0 ? (
                      activeScript.capabilities.map((cap) => (
                        <span
                          key={cap}
                          className={cn('rounded px-1.5 py-0.5 font-mono text-[11px]', STATUS_CHIP.muted)}
                        >
                          {cap}
                        </span>
                      ))
                    ) : (
                      <span className={TEXT.subtitle}>无额外宿主能力声明</span>
                    )}
                  </div>
                </div>
              </div>

              {/* 版本切换 */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className={cn('text-xs font-medium', TEXT.subtitle)}>
                    活跃版本切换
                  </span>
                  <span className={cn('text-xs', TEXT.caption)}>
                    当前查看 <span className="font-mono font-medium text-foreground">v{activeScript.version}</span>
                  </span>
                </div>
                <div className="flex flex-wrap gap-1.5" role="group" aria-label="选择脚本版本">
                  {family.versions.map((ver, idx) => {
                    const selected = ver.id === activeScript.id;
                    return (
                      <button
                        key={ver.id}
                        type="button"
                        onClick={() => onSelectVersion(ver.version)}
                        aria-pressed={selected}
                        className={cn(
                          'inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 font-mono text-xs transition-colors',
                          selected
                            ? 'border-primary/50 bg-primary/10 font-medium text-primary'
                            : 'border-border bg-background text-muted-foreground hover:bg-muted/50 hover:text-foreground',
                        )}
                      >
                        <span>{ver.version}</span>
                        {idx === 0 && (
                          <span className="rounded bg-primary/15 px-1 py-0.2 font-sans text-[10px] text-primary">
                            最新
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* 当前版本元数据 */}
              <div className="space-y-2 rounded-lg border border-border/70 bg-muted/15 p-3 text-xs">
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <div>
                    <span className={TEXT.subtitle}>整包 SHA256（ADR-0051）</span>
                    <p className="mt-0.5 break-all font-mono text-[11px] text-foreground">
                      {activeScript.package_sha256 || '未登记整包（待 manifest 对齐）'}
                    </p>
                  </div>
                  <div>
                    <span className={TEXT.subtitle}>内容 SHA256</span>
                    <p className="mt-0.5 break-all font-mono text-[11px] text-foreground">
                      {activeScript.content_sha256 || '—'}
                    </p>
                  </div>
                </div>
                <div>
                  <span className={TEXT.subtitle}>发布路径</span>
                  <p className="mt-0.5 break-all font-mono text-[11px] text-foreground">
                    {activeScript.nfs_path}
                  </p>
                </div>
                {activeScript.description && (
                  <div>
                    <span className={TEXT.subtitle}>说明</span>
                    <p className="mt-0.5 text-foreground">{activeScript.description}</p>
                  </div>
                )}
              </div>

              {/* 安全参数投影（B5 U3：严禁回退渲染 raw default_params / param_schema） */}
              <div className="space-y-2 text-xs">
                {activeScript.parameter_projection ? (
                  <div>
                    <span className={cn('font-medium', TEXT.subtitle)}>安全参数 JSON</span>
                    <pre
                      className={cn(
                        'mt-1.5 max-h-72 overflow-auto rounded-lg border border-border/70 bg-muted/50 p-3 font-mono text-[11px] leading-relaxed',
                        TEXT.body,
                      )}
                    >
                      {JSON.stringify(activeScript.parameter_projection.safe_debug, null, 2)}
                    </pre>
                  </div>
                ) : (
                  <p className={TEXT.subtitle}>安全投影不可用</p>
                )}
              </div>

              {/* 近 30 天使用统计（#3496） */}
              <div className="border-t border-border/70 pt-4">
                <UsageSection script={activeScript} />
              </div>
            </SheetBody>
          </>
        )}
      </SheetContent>
    </Sheet>
  );
}

function ToolPackageDetailSheet({
  pkg,
  onClose,
}: {
  pkg: ToolPackageFamily | null;
  onClose: () => void;
}) {
  return (
    <Sheet open={Boolean(pkg)} onOpenChange={(open) => { if (!open) onClose(); }}>
      <SheetContent size="lg" data-testid="tool-package-detail-sheet">
        {pkg && (
          <>
            <SheetHeader>
              <div className="flex flex-wrap items-center gap-2 pr-8">
                <SheetTitle className="font-mono">{pkg.name}</SheetTitle>
                <span className={cn('rounded px-1.5 py-0.5 font-mono text-xs', INFO_CHIP)}>
                  kind={pkg.kind}
                </span>
                <span className={cn('rounded px-1.5 py-0.5 text-xs', STATUS_CHIP.muted)}>
                  活跃 {pkg.active_version_count} / 总计 {pkg.versions.length}
                </span>
              </div>
              <SheetDescription>
                tool_manifest.json 静态声明的外置依赖包（ADR-0051 只读）
              </SheetDescription>
            </SheetHeader>

            <SheetBody className="space-y-3">
              {pkg.versions.map((ver) => (
                <div
                  key={ver.version}
                  className={cn(
                    'space-y-2 rounded-lg border p-3 text-xs',
                    ver.retired
                      ? 'border-border/60 bg-muted/20 opacity-80'
                      : 'border-border bg-card',
                  )}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="font-mono text-sm font-semibold text-foreground">
                        {ver.version}
                      </span>
                      {pkg.latest_version === ver.version && !ver.retired && (
                        <Badge variant="success" className="text-[11px]">最新活跃</Badge>
                      )}
                      {ver.retired ? (
                        <Badge variant="secondary" className="text-[11px]">已退役</Badge>
                      ) : (
                        <Badge variant="outline" className="text-[11px]">活跃</Badge>
                      )}
                    </div>
                    {ver.python && (
                      <span className={cn('font-mono text-[11px]', TEXT.subtitle)}>
                        python: {ver.python}
                      </span>
                    )}
                  </div>
                  <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                    <div>
                      <span className={TEXT.subtitle}>入口脚本：</span>
                      <span className="font-mono text-foreground">{ver.script || '—'}</span>
                    </div>
                    <div>
                      <span className={TEXT.subtitle}>产物归档：</span>
                      <span className="break-all font-mono text-foreground">{ver.artifact || '—'}</span>
                    </div>
                  </div>
                  <div>
                    <span className={TEXT.subtitle}>整包 SHA256：</span>
                    <span className="break-all font-mono text-[11px] text-foreground">
                      {ver.package_sha256 || '—'}
                    </span>
                  </div>
                </div>
              ))}
            </SheetBody>
          </>
        )}
      </SheetContent>
    </Sheet>
  );
}

export default function ScriptManagementPage() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const sessionQ = useAuthSession();
  const isAdmin = sessionQ.data?.role === 'admin';
  const { searchParams, getString, updateParams, clearParams } = useUrlFilterParams();

  const rawTab = getString('tab', 'scripts');
  const activeTab: ScriptLibraryTab = rawTab === 'packages' ? 'packages' : 'scripts';

  // #3350（ADR-0023 D3）：`?name=&version=` 深链兼容——初始检索优先 q，缺省回退 name，
  // 且带 ?name=&version= 时自动打开该脚本族抽屉并定位至对应版本。
  const urlQ = searchParams.get('q');
  const urlLegacyName = searchParams.get('name');
  const urlLegacyVersion = searchParams.get('version');
  const search = urlQ ?? urlLegacyName ?? '';
  const roleFilter = getString('role', 'all');
  const specialtyFilter = getString('specialty', 'all');
  const platformFilter = getString('platform', 'all');
  const pkgSearch = getString('pkg_q', '');

  const [selectedFamilyName, setSelectedFamilyName] = useState<string | null>(() =>
    urlLegacyName && urlLegacyVersion ? urlLegacyName : null,
  );
  const [selectedVersion, setSelectedVersion] = useState<string | null>(() =>
    urlLegacyName && urlLegacyVersion ? urlLegacyVersion : null,
  );
  const [selectedPackageName, setSelectedPackageName] = useState<string | null>(null);

  const scriptsQ = useQuery({
    queryKey: ['scripts-active'],
    queryFn: () => api.scripts.list(true),
  });

  const toolPackagesQ = useQuery({
    queryKey: ['script-tool-packages'],
    queryFn: () => api.scripts.listToolPackages(),
    enabled: activeTab === 'packages',
  });

  const scanMut = useMutation({
    mutationFn: () => api.scripts.scan(),
    onSuccess: (result) => {
      toast.success(
        `扫描完成: 新增 ${result.created}, 跳过 ${result.skipped}, 停用 ${result.deactivated}` +
          (result.conflicts.length ? `, 冲突 ${result.conflicts.length}` : ''),
      );
      void queryClient.invalidateQueries({ queryKey: ['scripts-active'] });
      void queryClient.invalidateQueries({ queryKey: ['script-tool-packages'] });
    },
    onError: (err: unknown) => {
      const msg = err instanceof Error ? err.message : String(err);
      toast.error(`扫描失败: ${msg}`);
    },
  });

  const families = useMemo(
    () => groupScriptFamilies(scriptsQ.data ?? []),
    [scriptsQ.data],
  );

  const familyByName = useMemo(
    () => new Map(families.map((f) => [f.name, f])),
    [families],
  );

  const selectedFamily = selectedFamilyName
    ? (familyByName.get(selectedFamilyName) ?? null)
    : null;

  const roleOptions = useMemo<SearchableSelectOption[]>(() => {
    const counts = new Map<string, number>();
    for (const f of families) {
      counts.set(f.role, (counts.get(f.role) ?? 0) + 1);
    }
    const keys = new Set<string>([...ROLE_ORDER, ...counts.keys()]);
    return Array.from(keys)
      .filter((k) => (counts.get(k) ?? 0) > 0)
      .map((k) => ({
        value: k,
        label: ROLE_LABELS[k] ?? k,
        count: counts.get(k) ?? 0,
      }));
  }, [families]);

  const specialtyOptions = useMemo<SearchableSelectOption[]>(() => {
    const counts = new Map<string, number>();
    let crossCount = 0;
    for (const f of families) {
      if (f.specialties.length === 0) {
        crossCount += 1;
      } else {
        for (const sp of f.specialties) {
          counts.set(sp, (counts.get(sp) ?? 0) + 1);
        }
      }
    }
    const opts: SearchableSelectOption[] = [];
    if (crossCount > 0) {
      opts.push({ value: CROSS_SPECIALTY_VALUE, label: '跨专项通用', count: crossCount });
    }
    const knownKeys = Object.keys(SPECIALTY_LABELS);
    const ordered = [
      ...knownKeys.filter((k) => counts.has(k)),
      ...Array.from(counts.keys()).filter((k) => !knownKeys.includes(k)).sort(),
    ];
    for (const k of ordered) {
      opts.push({ value: k, label: formatSpecialtyLabel(k), count: counts.get(k) ?? 0 });
    }
    return opts;
  }, [families]);

  const platformOptions = useMemo<SearchableSelectOption[]>(() => {
    const counts = new Map<string, number>();
    let universalCount = 0;
    for (const f of families) {
      if (f.platforms.length === 0) {
        universalCount += 1;
      } else {
        for (const pl of f.platforms) {
          counts.set(pl, (counts.get(pl) ?? 0) + 1);
        }
      }
    }
    const opts: SearchableSelectOption[] = [];
    if (universalCount > 0) {
      opts.push({ value: UNIVERSAL_PLATFORM_VALUE, label: '全平台', count: universalCount });
    }
    for (const k of Array.from(counts.keys()).sort()) {
      opts.push({ value: k, label: formatPlatformLabel(k), count: counts.get(k) ?? 0 });
    }
    return opts;
  }, [families]);

  const filteredFamilies = useMemo(() => {
    const q = search.trim().toLowerCase();
    return families.filter((f) => {
      if (roleFilter !== 'all' && f.role !== roleFilter) return false;
      if (specialtyFilter === CROSS_SPECIALTY_VALUE) {
        if (f.specialties.length > 0) return false;
      } else if (specialtyFilter !== 'all' && !f.specialties.includes(specialtyFilter)) {
        return false;
      }
      if (platformFilter === UNIVERSAL_PLATFORM_VALUE) {
        if (f.platforms.length > 0) return false;
      } else if (platformFilter !== 'all' && !f.platforms.includes(platformFilter)) {
        return false;
      }
      if (!q) return true;
      return (
        f.name.toLowerCase().includes(q) ||
        (f.displayName ?? '').toLowerCase().includes(q) ||
        (f.category ?? '').toLowerCase().includes(q) ||
        f.scriptType.toLowerCase().includes(q) ||
        f.versions.some((v) => v.version.toLowerCase().includes(q)) ||
        (ROLE_LABELS[f.role] ?? f.role).toLowerCase().includes(q)
      );
    });
  }, [families, search, roleFilter, specialtyFilter, platformFilter]);

  const filteredVersionCount = useMemo(
    () => filteredFamilies.reduce((sum, f) => sum + f.versions.length, 0),
    [filteredFamilies],
  );

  const hasScriptFilter = Boolean(
    search.trim() || roleFilter !== 'all' || specialtyFilter !== 'all' || platformFilter !== 'all',
  );

  const toolPackages = useMemo(() => toolPackagesQ.data ?? [], [toolPackagesQ.data]);
  const filteredPackages = useMemo(() => {
    const q = pkgSearch.trim().toLowerCase();
    if (!q) return toolPackages;
    return toolPackages.filter(
      (pkg) =>
        pkg.name.toLowerCase().includes(q) ||
        (pkg.latest_version ?? '').toLowerCase().includes(q) ||
        pkg.versions.some(
          (v) =>
            v.version.toLowerCase().includes(q) ||
            (v.artifact ?? '').toLowerCase().includes(q) ||
            (v.script ?? '').toLowerCase().includes(q),
        ),
    );
  }, [toolPackages, pkgSearch]);

  const selectedPackage = useMemo(
    () => toolPackages.find((p) => p.name === selectedPackageName) ?? null,
    [toolPackages, selectedPackageName],
  );

  const openFamilyDetail = (family: ScriptFamily) => {
    setSelectedFamilyName(family.name);
    setSelectedVersion(family.latest.version);
  };

  return (
    <PageContainer width="content" className={LAYOUT.pageGap}>
      <ScriptFamilyDetailSheet
        family={selectedFamily}
        selectedVersion={selectedVersion}
        onSelectVersion={setSelectedVersion}
        onClose={() => {
          setSelectedFamilyName(null);
          setSelectedVersion(null);
        }}
      />

      <ToolPackageDetailSheet
        pkg={selectedPackage}
        onClose={() => setSelectedPackageName(null)}
      />

      <PageHeader
        title={ENTITY_LABELS.script}
        action={
          isAdmin ? (
            <Button
              variant="outline"
              size="sm"
              disabled={scanMut.isPending}
              onClick={() => scanMut.mutate()}
              className="shrink-0"
            >
              <RefreshCw
                className={cn('mr-1.5 h-4 w-4', scanMut.isPending && 'animate-spin')}
              />
              {scanMut.isPending ? '扫描中…' : '扫描脚本目录'}
            </Button>
          ) : undefined
        }
      />

      <StateTabs
        className="shrink-0"
        ariaLabel="脚本库分类页签"
        testId="script-library-tabs"
        activeKey={activeTab}
        onChange={(nextKey) =>
          updateParams(
            { tab: nextKey },
            { defaults: { tab: 'scripts' } },
          )
        }
        items={[
          {
            key: 'scripts',
            label: scriptsQ.data ? `测试脚本（${families.length} 族）` : '测试脚本',
            panelId: 'scripts-panel-scripts',
            testId: 'scripts-tab-scripts',
          },
          {
            key: 'packages',
            label: toolPackagesQ.data ? `依赖包（${toolPackagesQ.data.length} 族）` : '依赖包',
            panelId: 'scripts-panel-packages',
            testId: 'scripts-tab-packages',
          },
        ]}
      />

      {activeTab === 'scripts' ? (
        <div
          id="scripts-panel-scripts"
          role="tabpanel"
          className={cn('flex flex-col', LAYOUT.pageGap)}
        >
          <div className="shrink-0">
            <FilterWorkbench
              matchSummary={
                scriptsQ.data
                  ? `共 ${filteredFamilies.length} / ${families.length} 族 · ${filteredVersionCount} 个活跃版本`
                  : undefined
              }
              hasAnyActiveFilter={hasScriptFilter}
              onResetAll={() =>
                clearParams(['q', 'name', 'version', 'role', 'specialty', 'platform'])
              }
              headerLeft={
                <span className={cn('inline-flex items-center gap-1.5 text-xs', TEXT.subtitle)}>
                  <ShieldCheck className="h-3.5 w-3.5 text-primary" />
                  <span>按脚本族折叠展示 · 发布单元只读（ADR-0051）</span>
                </span>
              }
            >
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-[minmax(220px,1.5fr)_repeat(3,minmax(140px,1fr))]">
                <FilterSearchInput
                  id="script-search-input"
                  value={search}
                  onChange={(nextVal) =>
                    updateParams({ q: nextVal, name: null })
                  }
                  placeholder="搜索脚本族、名称、版本号、类型…"
                  ariaLabel="搜索测试脚本"
                  testId="script-search"
                />
                <SearchableSelect
                  value={roleFilter}
                  onChange={(nextVal) =>
                    updateParams({ role: nextVal }, { defaults: { role: 'all' } })
                  }
                  options={roleOptions}
                  allLabel="全部角色"
                  ariaLabel="按角色筛选"
                  searchable={false}
                  icon={<Layers />}
                  testId="script-filter-role"
                />
                <SearchableSelect
                  value={specialtyFilter}
                  onChange={(nextVal) =>
                    updateParams({ specialty: nextVal }, { defaults: { specialty: 'all' } })
                  }
                  options={specialtyOptions}
                  allLabel="全部专项"
                  ariaLabel="按专项筛选"
                  icon={<Tag />}
                  testId="script-filter-specialty"
                />
                <SearchableSelect
                  value={platformFilter}
                  onChange={(nextVal) =>
                    updateParams({ platform: nextVal }, { defaults: { platform: 'all' } })
                  }
                  options={platformOptions}
                  allLabel="全部平台"
                  ariaLabel="按平台筛选"
                  searchable={false}
                  icon={<Cpu />}
                  testId="script-filter-platform"
                />
              </div>
            </FilterWorkbench>
          </div>

          {scriptsQ.isLoading ? (
            <PageSkeleton>
              <PageSkeleton.Cards count={2} />
            </PageSkeleton>
          ) : scriptsQ.isError ? (
            <ErrorState
              title="加载脚本列表失败"
              description={toApiError(scriptsQ.error).message || '请检查后端服务是否正常'}
              onRetry={() => void queryClient.invalidateQueries({ queryKey: ['scripts-active'] })}
            />
          ) : filteredFamilies.length === 0 ? (
            search.trim() ? (
              <SearchEmptyState keyword={search.trim()} />
            ) : hasScriptFilter ? (
              <EmptyState
                title="没有匹配的脚本"
                description="当前角色 / 专项 / 平台筛选条件下暂无匹配脚本族"
                action={
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() =>
                      clearParams(['q', 'name', 'version', 'role', 'specialty', 'platform'])
                    }
                  >
                    重置筛选
                  </Button>
                }
                icon={<FileCode className="h-16 w-16" />}
              />
            ) : (
              <EmptyState
                title="暂无脚本"
                description="请通过脚本目录扫描入库"
                icon={<FileCode className="h-16 w-16" />}
              />
            )
          ) : (
            <div className="overflow-x-auto rounded-xl border border-border bg-card">
              <Table className="min-w-[820px]">
                <TableHeader>
                  <TableRow className="border-b bg-muted/40 text-left text-xs text-muted-foreground hover:bg-muted/40">
                    <TableHead className="h-9 px-3.5">脚本族</TableHead>
                    <TableHead className="h-9 px-3">角色</TableHead>
                    <TableHead className="h-9 px-3">适用专项</TableHead>
                    <TableHead className="h-9 px-3">平台</TableHead>
                    <TableHead className="h-9 px-3">最新版本</TableHead>
                    <TableHead className="h-9 px-3">整包 SHA</TableHead>
                    <TableHead className="h-9 px-3.5 text-right">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {filteredFamilies.map((family) => {
                    const isSelected = selectedFamily?.name === family.name;
                    return (
                      <ClickableRow
                        key={family.name}
                        role="button"
                        onClick={() => openFamilyDetail(family)}
                        className={cn(
                          'border-b last:border-0 hover:bg-muted/30',
                          isSelected && 'bg-primary/5',
                        )}
                      >
                        <TableCell className="max-w-[240px] px-3.5 py-2.5">
                          <div className="flex items-center gap-2">
                            <span className={cn('truncate font-mono text-sm font-medium', TEXT.heading)}>
                              {family.name}
                            </span>
                            {family.versions.length > 1 && (
                              <span
                                className={cn(
                                  'shrink-0 rounded px-1.5 py-0.5 text-[11px] tabular-nums',
                                  STATUS_CHIP.muted,
                                )}
                              >
                                {family.versions.length} 版本
                              </span>
                            )}
                          </div>
                          {family.displayName && family.displayName !== family.name && (
                            <span className={cn('mt-0.5 block truncate text-xs', TEXT.caption)}>
                              {family.displayName}
                            </span>
                          )}
                        </TableCell>
                        <TableCell className="px-3 py-2.5">
                          <span
                            className={cn(
                              'inline-flex whitespace-nowrap rounded px-1.5 py-0.5 text-xs font-medium',
                              ROLE_CHIP_CLASS[family.role] ?? STATUS_CHIP.muted,
                            )}
                          >
                            {ROLE_LABELS[family.role] ?? family.role}
                          </span>
                        </TableCell>
                        <TableCell className="px-3 py-2.5">
                          <div className="flex flex-wrap gap-1">
                            {family.specialties.length === 0 ? (
                              <span className={cn('text-xs', TEXT.caption)}>通用</span>
                            ) : (
                              family.specialties.map((sp) => (
                                <span
                                  key={sp}
                                  className={cn('rounded px-1.5 py-0.5 text-xs', STATUS_CHIP.muted)}
                                >
                                  {formatSpecialtyLabel(sp)}
                                </span>
                              ))
                            )}
                          </div>
                        </TableCell>
                        <TableCell className="px-3 py-2.5">
                          <div className="flex flex-wrap gap-1">
                            {family.platforms.length === 0 ? (
                              <span className={cn('text-xs', TEXT.caption)}>全平台</span>
                            ) : (
                              family.platforms.map((pl) => (
                                <span
                                  key={pl}
                                  className={cn('rounded px-1.5 py-0.5 text-xs', INFO_CHIP)}
                                >
                                  {formatPlatformLabel(pl)}
                                </span>
                              ))
                            )}
                          </div>
                        </TableCell>
                        <TableCell className="px-3 py-2.5">
                          <span
                            className={cn(
                              'inline-flex rounded px-1.5 py-0.5 font-mono text-xs',
                              STATUS_CHIP.muted,
                            )}
                          >
                            {family.latest.version}
                          </span>
                        </TableCell>
                        <TableCell
                          className={cn('px-3 py-2.5 font-mono text-xs', TEXT.caption)}
                          title={family.latest.package_sha256 ?? undefined}
                        >
                          {shortSha(family.latest.package_sha256)}
                        </TableCell>
                        <TableCell className="px-3.5 py-2.5 text-right">
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              openFamilyDetail(family);
                            }}
                            title="参数详情"
                            aria-label="参数详情"
                            aria-expanded={isSelected}
                            className={cn('rounded-md p-1.5', INTERACTIVE.iconButton)}
                          >
                            <Code2 className="h-4 w-4" />
                          </button>
                        </TableCell>
                      </ClickableRow>
                    );
                  })}
                </TableBody>
              </Table>
            </div>
          )}
        </div>
      ) : (
        <div
          id="scripts-panel-packages"
          role="tabpanel"
          className={cn('flex flex-col', LAYOUT.pageGap)}
        >
          <div className="shrink-0 flex items-start gap-2 rounded-xl border border-border/80 bg-muted/30 px-3.5 py-2.5 text-xs text-muted-foreground">
            <Package className="mt-0.5 h-4 w-4 shrink-0 text-primary" />
            <span>
              外置依赖包清单（<span className="font-mono text-foreground">kind=tool</span>）直接读取{' '}
              <span className="font-mono text-foreground">tool_manifest.json</span>（ADR-0051 只读），用于刷机与日志扫描等 Agent 宿主工具链，不写入 script 表。
            </span>
          </div>

          <div className="shrink-0">
            <FilterWorkbench
              matchSummary={
                toolPackagesQ.data
                  ? `共 ${filteredPackages.length} / ${toolPackages.length} 族`
                  : undefined
              }
              hasAnyActiveFilter={Boolean(pkgSearch.trim())}
              onResetAll={() => clearParams(['pkg_q'])}
            >
              <FilterSearchInput
                id="tool-package-search-input"
                value={pkgSearch}
                onChange={(nextVal) => updateParams({ pkg_q: nextVal })}
                placeholder="搜索依赖包名称、版本、入口脚本或产物名…"
                ariaLabel="搜索依赖包"
                testId="tool-package-search"
              />
            </FilterWorkbench>
          </div>

          {toolPackagesQ.isLoading ? (
            <PageSkeleton>
              <PageSkeleton.Cards count={2} />
            </PageSkeleton>
          ) : toolPackagesQ.isError ? (
            <ErrorState
              title="加载依赖包清单失败"
              description={toApiError(toolPackagesQ.error).message || '请检查后端服务与 tool_manifest.json 配置'}
              onRetry={() => void queryClient.invalidateQueries({ queryKey: ['script-tool-packages'] })}
            />
          ) : filteredPackages.length === 0 ? (
            pkgSearch.trim() ? (
              <SearchEmptyState keyword={pkgSearch.trim()} />
            ) : (
              <EmptyState
                title="暂无外置依赖包"
                description="tool_manifest.json 中未声明 kind=tool 依赖包"
                icon={<Package className="h-16 w-16" />}
              />
            )
          ) : (
            <div className="overflow-x-auto rounded-xl border border-border bg-card">
              <Table className="min-w-[780px]">
                <TableHeader>
                  <TableRow className="border-b bg-muted/40 text-left text-xs text-muted-foreground hover:bg-muted/40">
                    <TableHead className="h-9 px-3.5">依赖包族</TableHead>
                    <TableHead className="h-9 px-3">最新活跃版本</TableHead>
                    <TableHead className="h-9 px-3">版本数（活跃 / 总计）</TableHead>
                    <TableHead className="h-9 px-3">入口脚本 / 产物</TableHead>
                    <TableHead className="h-9 px-3">整包 SHA</TableHead>
                    <TableHead className="h-9 px-3.5 text-right">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {filteredPackages.map((pkg) => {
                    const latestEntry =
                      pkg.versions.find((v) => v.version === pkg.latest_version) ?? pkg.versions[0];
                    return (
                      <ClickableRow
                        key={pkg.name}
                        role="button"
                        onClick={() => setSelectedPackageName(pkg.name)}
                        className="border-b last:border-0 hover:bg-muted/30"
                      >
                        <TableCell className="px-3.5 py-2.5">
                          <div className="flex items-center gap-2">
                            <span className={cn('font-mono text-sm font-medium', TEXT.heading)}>
                              {pkg.name}
                            </span>
                            <span className={cn('rounded px-1.5 py-0.5 font-mono text-[11px]', INFO_CHIP)}>
                              {pkg.kind}
                            </span>
                          </div>
                        </TableCell>
                        <TableCell className="px-3 py-2.5">
                          {pkg.active_version_count > 0 && pkg.latest_version ? (
                            <span className={cn('rounded px-1.5 py-0.5 font-mono text-xs', STATUS_CHIP.success)}>
                              {pkg.latest_version}
                            </span>
                          ) : (
                            <span className={cn('rounded px-1.5 py-0.5 text-xs', STATUS_CHIP.muted)}>
                              全部已退役
                            </span>
                          )}
                        </TableCell>
                        <TableCell className={cn('px-3 py-2.5 text-xs tabular-nums', TEXT.subtitle)}>
                          {pkg.active_version_count} / {pkg.versions.length}
                        </TableCell>
                        <TableCell className={cn('max-w-[260px] truncate px-3 py-2.5 font-mono text-xs', TEXT.caption)}>
                          {latestEntry?.script || latestEntry?.artifact || '—'}
                        </TableCell>
                        <TableCell
                          className={cn('px-3 py-2.5 font-mono text-xs', TEXT.caption)}
                          title={latestEntry?.package_sha256 ?? undefined}
                        >
                          {shortSha(latestEntry?.package_sha256)}
                        </TableCell>
                        <TableCell className="px-3.5 py-2.5 text-right">
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            onClick={(e) => {
                              e.stopPropagation();
                              setSelectedPackageName(pkg.name);
                            }}
                          >
                            版本清单
                          </Button>
                        </TableCell>
                      </ClickableRow>
                    );
                  })}
                </TableBody>
              </Table>
            </div>
          )}
        </div>
      )}
    </PageContainer>
  );
}
