import { useMemo, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { FilterSearchInput } from '@/components/ui/filter-bar';
import { SearchableSelect } from '@/components/ui/searchable-select';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { cn } from '@/lib/utils';
import { SEGMENTED, TEXT } from '@/design-system/tokens';
import { Check, ChevronDown, RotateCcw, X } from 'lucide-react';
import { UNMAPPED_PROJECT_FILTER, type ActiveFilterChip } from './planExecuteFilters';
import type { DeviceViewMode } from './types';

interface DeviceFilterBarProps {
  deviceFilter: string;
  onDeviceFilterChange: (value: string) => void;
  deviceProjectFilter?: string;
  onProjectChange?: (value: string) => void;
  projectOptions?: string[];
  deviceVersionFilter: string;
  onVersionChange: (value: string) => void;
  deviceModelFilter: string;
  deviceProductFilter: string;
  onProductChange: (value: string) => void;
  productOptions: string[];
  onModelChange: (value: string) => void;
  deviceTagFilter: string[];
  onTagFilterChange: (value: string[]) => void;
  versionOptions: string[];
  modelOptions: string[];
  tagOptions: string[];
  versionChips: string[];
  modelChips: string[];
  readyOnly: boolean;
  onReadyOnlyChange: (value: boolean) => void;
  view: DeviceViewMode;
  onViewChange: (view: DeviceViewMode) => void;
  allFilteredSelected: boolean;
  filteredAvailableCount: number;
  filteredCount: number;
  onToggleAll: () => void;
  readyFilteredCount: number;
  onSelectAllReady: () => void;
  activeFilterChips: ActiveFilterChip[];
  onClearFilterChip: (chipId: ActiveFilterChip['id']) => void;
  onResetAll?: () => void;
}

/**
 * 舞台筛选条 — 对齐 mockup `.filter-bar` + `.quick-chips`。
 * 主行：视图 / 搜索 / 仅就绪 / 全选就绪；次行：快捷 chips + 激活条件。
 */
export function DeviceFilterBar({
  deviceFilter,
  onDeviceFilterChange,
  deviceProjectFilter = 'all',
  onProjectChange,
  projectOptions = [],
  deviceVersionFilter,
  onVersionChange,
  deviceModelFilter,
  deviceProductFilter,
  onProductChange,
  productOptions,
  onModelChange,
  deviceTagFilter,
  onTagFilterChange,
  versionOptions,
  modelOptions,
  tagOptions,
  versionChips,
  modelChips,
  readyOnly,
  onReadyOnlyChange,
  view,
  onViewChange,
  allFilteredSelected,
  filteredAvailableCount,
  filteredCount,
  onToggleAll,
  readyFilteredCount,
  onSelectAllReady,
  activeFilterChips,
  onClearFilterChip,
  onResetAll,
}: DeviceFilterBarProps) {
  const [tagSearch, setTagSearch] = useState('');
  const filteredTagOptions = useMemo(() => {
    const keyword = tagSearch.trim().toLowerCase();
    if (!keyword) return tagOptions;
    return tagOptions.filter((tag) => tag.toLowerCase().includes(keyword));
  }, [tagOptions, tagSearch]);

  return (
    <div className="shrink-0" data-testid="device-filter-bar">
      <div className="flex flex-wrap items-center gap-2 border-b bg-muted/40 px-3 py-2.5">
        <div className="inline-flex overflow-hidden rounded-lg border bg-card">
          <button
            type="button"
            className={cn(
              'h-8 px-3 text-xs',
              view === 'matrix' ? SEGMENTED.itemActiveStrong : 'text-muted-foreground',
            )}
            onClick={() => onViewChange('matrix')}
          >
            矩阵
          </button>
          <button
            type="button"
            className={cn(
              'h-8 border-l px-3 text-xs',
              view === 'table' ? SEGMENTED.itemActiveStrong : 'text-muted-foreground',
            )}
            onClick={() => onViewChange('table')}
          >
            表格
          </button>
        </div>

        <FilterSearchInput
          id="plan-execute-device-search"
          value={deviceFilter}
          onChange={onDeviceFilterChange}
          placeholder="搜索 serial…"
          ariaLabel="搜索 serial"
          className="w-44 sm:w-52"
        />

        <label
          className={cn(
            'inline-flex h-8 cursor-pointer select-none items-center gap-1.5 rounded-lg border bg-card px-2.5 text-xs',
            readyOnly && 'border-primary/40 bg-primary/10 text-primary',
          )}
        >
          <input
            type="checkbox"
            className="accent-primary"
            checked={readyOnly}
            onChange={(event) => onReadyOnlyChange(event.target.checked)}
          />
          仅显示就绪
        </label>

        <Button
          type="button"
          variant="outline"
          size="sm"
          className="h-8"
          onClick={onSelectAllReady}
          disabled={readyFilteredCount === 0}
        >
          全选就绪
        </Button>

        <Button type="button" variant="ghost" size="sm" className="h-8" onClick={onToggleAll}>
          {allFilteredSelected
            ? `取消全选 (${filteredAvailableCount})`
            : `全选筛选 (${filteredAvailableCount})`}
        </Button>

        <div className="ml-auto flex flex-wrap items-center gap-2">
          {onProjectChange && (
            <SearchableSelect
              value={deviceProjectFilter}
              onChange={onProjectChange}
              options={[
                ...projectOptions.map((value) => ({ value, label: value })),
                { value: UNMAPPED_PROJECT_FILTER, label: '未归属项目' },
              ]}
              allLabel="全部项目"
              searchPlaceholder="筛选项目..."
              ariaLabel="项目筛选"
              testId="plan-execute-project-filter"
              className="w-36"
            />
          )}
          <SearchableSelect
            value={deviceVersionFilter}
            onChange={onVersionChange}
            options={versionOptions.map((value) => ({ value, label: value }))}
            allLabel="全部版本"
            searchPlaceholder="筛选版本..."
            ariaLabel="版本筛选"
            testId="plan-execute-version-filter"
            className="w-[8.5rem]"
          />
          <SearchableSelect
            value={deviceModelFilter}
            onChange={onModelChange}
            options={modelOptions.map((value) => ({ value, label: value }))}
            allLabel="全部型号"
            searchPlaceholder="筛选型号..."
            ariaLabel="型号筛选"
            testId="plan-execute-model-filter"
            className="w-32"
          />
          <SearchableSelect
            value={deviceProductFilter}
            onChange={onProductChange}
            options={productOptions.map((value) => ({ value, label: value }))}
            allLabel="全部 product"
            searchPlaceholder="筛选 product..."
            ariaLabel="Product 筛选"
            testId="plan-execute-product-filter"
            className="w-48"
          />
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-9 w-28 justify-between rounded-lg bg-card px-2.5 font-normal text-xs"
              >
                <span className="truncate">
                  {deviceTagFilter.length === 0
                    ? '全部标签'
                    : deviceTagFilter.length === 1
                      ? deviceTagFilter[0]
                      : `${deviceTagFilter.length} 标签`}
                </span>
                <ChevronDown className="ml-1 h-3.5 w-3.5 shrink-0 opacity-50" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="w-52">
              <div className="p-2 pb-1" onKeyDown={(event) => event.stopPropagation()}>
                <Input
                  className="h-8 text-xs"
                  placeholder="搜索标签…"
                  value={tagSearch}
                  onChange={(event) => setTagSearch(event.target.value)}
                />
              </div>
              <DropdownMenuItem onSelect={() => { setTagSearch(''); onTagFilterChange([]); }}>
                <span className="mr-2 inline-flex w-4 justify-center">
                  {deviceTagFilter.length === 0 && <Check className="h-4 w-4" />}
                </span>
                全部标签
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              {filteredTagOptions.map((tag) => {
                const active = deviceTagFilter.includes(tag);
                return (
                  <DropdownMenuItem
                    key={tag}
                    onSelect={(event) => {
                      event.preventDefault();
                      onTagFilterChange(
                        active
                          ? deviceTagFilter.filter((t) => t !== tag)
                          : [...deviceTagFilter, tag],
                      );
                    }}
                  >
                    <span className="mr-2 inline-flex w-4 justify-center">
                      {active && <Check className="h-4 w-4" />}
                    </span>
                    <span className="truncate">{tag}</span>
                  </DropdownMenuItem>
                );
              })}
              {filteredTagOptions.length === 0 && (
                <DropdownMenuItem disabled>{tagOptions.length === 0 ? '暂无标签' : '无匹配标签'}</DropdownMenuItem>
              )}
            </DropdownMenuContent>
          </DropdownMenu>
          <span className="rounded-md bg-muted px-2 py-0.5 text-xs tabular-nums text-muted-foreground">
            筛选 {filteredCount}
          </span>
        </div>
      </div>

      {(versionChips.length > 0 || modelChips.length > 0 || activeFilterChips.length > 0) && (
        <div
          className="flex flex-wrap items-center gap-1.5 border-t px-3 py-1.5"
          data-testid="active-filter-chips"
        >
          {(versionChips.length > 0 || modelChips.length > 0) && (
            <span className={cn('self-center text-[11px]', TEXT.subtitle)}>快捷：</span>
          )}
          {versionChips.map((v) => (
            <button
              key={`v-${v}`}
              type="button"
              onClick={() => onVersionChange(deviceVersionFilter === v ? 'all' : v)}
              className={cn(
                'h-6 rounded-md border px-2 text-xs transition-colors',
                deviceVersionFilter === v
                  ? 'border-primary bg-primary/15 font-medium text-primary'
                  : 'bg-card hover:border-primary/50',
              )}
            >
              {v}
            </button>
          ))}
          {modelChips.map((m) => (
            <button
              key={`m-${m}`}
              type="button"
              onClick={() => onModelChange(deviceModelFilter === m ? 'all' : m)}
              className={cn(
                'h-6 rounded-md border px-2 text-xs transition-colors',
                deviceModelFilter === m
                  ? 'border-primary bg-primary/15 font-medium text-primary'
                  : 'bg-card hover:border-primary/50',
              )}
            >
              {m}
            </button>
          ))}
          {activeFilterChips.map((chip) => (
            <button
              key={chip.id}
              type="button"
              onClick={() => onClearFilterChip(chip.id)}
              className="inline-flex h-6 items-center gap-1 rounded-md border border-primary/25 bg-primary/10 px-2 text-xs text-primary"
              aria-label={`清除筛选 ${chip.label}`}
            >
              {chip.label}
              <X className="h-3 w-3 opacity-70" aria-hidden />
            </button>
          ))}
          {activeFilterChips.length > 0 && (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className="ml-auto h-6 gap-1 px-2 text-xs text-muted-foreground hover:text-foreground"
              onClick={() => {
                if (onResetAll) {
                  onResetAll();
                } else {
                  activeFilterChips.forEach((chip) => onClearFilterChip(chip.id));
                }
              }}
            >
              <RotateCcw className="h-3 w-3" aria-hidden />
              重置筛选
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
