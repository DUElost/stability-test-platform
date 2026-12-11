import { Check, Monitor, Moon, Palette, Sun } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import {
  useTheme,
  type ThemePreference,
} from '@/contexts/ThemeContext';
import { THEME_PRESETS } from '@/contexts/themePresets';
import { cn } from '@/lib/utils';
import { INTERACTIVE } from '@/design-system/tokens';

const MODE_OPTIONS: readonly {
  value: ThemePreference;
  label: string;
  Icon: typeof Sun;
}[] = [
  { value: 'light', label: '浅色', Icon: Sun },
  { value: 'dark', label: '深色', Icon: Moon },
  { value: 'system', label: '跟随系统', Icon: Monitor },
] as const;

const MODE_LABEL: Record<ThemePreference, string> = {
  light: '浅色',
  dark: '深色',
  system: '跟随系统',
};

interface ThemeToggleProps {
  className?: string;
  /** 紧凑：仅图标（顶栏）；宽松：图标+文案（登录/注册页） */
  showLabel?: boolean;
}

export function ThemeToggle({ className, showLabel = false }: ThemeToggleProps) {
  const { theme, setTheme, themePreset, setThemePreset } = useTheme();
  const ModeIcon = theme === 'dark' ? Moon : theme === 'light' ? Sun : Monitor;
  const activePresetMeta =
    THEME_PRESETS.find((preset) => preset.id === themePreset) ?? THEME_PRESETS[0]!;
  const ariaLabel = `外观与主题（当前：${activePresetMeta.label} · ${MODE_LABEL[theme]}）`;

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size={showLabel ? 'sm' : 'icon'}
          aria-label={ariaLabel}
          title={ariaLabel}
          data-testid="theme-toggle-trigger"
          className={cn(
            INTERACTIVE.iconButton,
            showLabel ? 'h-8 gap-1.5 px-2.5' : 'h-8 w-8',
            className,
          )}
        >
          <ModeIcon className="h-4 w-4" />
          {showLabel ? (
            <span className="text-xs font-medium">
              {activePresetMeta.label} · {MODE_LABEL[theme]}
            </span>
          ) : null}
        </Button>
      </DropdownMenuTrigger>

      <DropdownMenuContent align="end" className="w-64 p-2">
        <DropdownMenuLabel className="px-1.5 py-1 text-[11px] font-medium uppercase tracking-wider text-muted-foreground">
          外观模式
        </DropdownMenuLabel>
        <div
          role="radiogroup"
          aria-label="外观模式"
          className="grid grid-cols-3 gap-1 rounded-lg bg-muted p-1"
        >
          {MODE_OPTIONS.map(({ value, label, Icon }) => {
            const active = theme === value;
            return (
              <button
                key={value}
                type="button"
                role="radio"
                aria-checked={active}
                onClick={() => setTheme(value)}
                className={cn(
                  'inline-flex items-center justify-center gap-1 rounded-md px-2 py-1.5 text-xs font-medium transition-all',
                  active
                    ? 'bg-card text-foreground shadow-xs'
                    : 'text-muted-foreground hover:text-foreground',
                )}
              >
                <Icon className="h-3.5 w-3.5 shrink-0" />
                <span>{label}</span>
              </button>
            );
          })}
        </div>

        <DropdownMenuSeparator className="my-2" />

        <DropdownMenuLabel className="flex items-center gap-1.5 px-1.5 py-1 text-[11px] font-medium uppercase tracking-wider text-muted-foreground">
          <Palette className="h-3 w-3" />
          <span>视觉主题</span>
        </DropdownMenuLabel>
        <div className="space-y-0.5">
          {THEME_PRESETS.map((preset) => {
            const active = themePreset === preset.id;
            return (
              <DropdownMenuItem
                key={preset.id}
                onSelect={() => setThemePreset(preset.id)}
                data-testid={`theme-preset-${preset.id}`}
                className={cn(
                  'flex cursor-pointer items-center gap-2.5 rounded-md px-2 py-2 text-xs',
                  active && 'bg-primary/10 text-primary focus:bg-primary/15 focus:text-primary',
                )}
              >
                <span className="inline-flex shrink-0 items-center -space-x-1" aria-hidden="true">
                  <span
                    className="h-3.5 w-3.5 rounded-full border border-border/80"
                    style={{ backgroundColor: preset.swatches[0] }}
                  />
                  <span
                    className="h-3.5 w-3.5 rounded-full border border-border/80"
                    style={{ backgroundColor: preset.swatches[1] }}
                  />
                </span>
                <span className="min-w-0 flex-1">
                  <span className={cn('block text-xs', active ? 'font-semibold' : 'font-medium text-foreground')}>
                    {preset.label}
                  </span>
                  <span className="block truncate text-[11px] text-muted-foreground">
                    {preset.description}
                  </span>
                </span>
                {active && <Check className="h-3.5 w-3.5 shrink-0 text-primary" />}
              </DropdownMenuItem>
            );
          })}
        </div>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

export default ThemeToggle;
