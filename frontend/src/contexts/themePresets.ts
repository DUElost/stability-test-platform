export type ThemePreset = 'precision' | 'cockpit' | 'studio' | 'obsidian';

export interface ThemePresetMeta {
  id: ThemePreset;
  label: string;
  description: string;
  /** 纯预览色点（仅用于主题选择器的微色样展示，不参与业务组件渲染） */
  swatches: readonly [string, string];
}

export const DEFAULT_THEME_PRESET: ThemePreset = 'precision';

export const THEME_PRESETS: readonly ThemePresetMeta[] = [
  {
    id: 'precision',
    label: '线性精密',
    description: '工程蓝 · 克制细腻（默认）',
    swatches: ['hsl(221.2 83.2% 53.3%)', 'hsl(220 27% 96%)'],
  },
  {
    id: 'cockpit',
    label: '工业蓝图',
    description: '深色侧栏 · 锐利仪器台',
    swatches: ['hsl(201 96% 36%)', 'hsl(222 47% 11%)'],
  },
  {
    id: 'studio',
    label: '静谧靛蓝',
    description: '靛蓝主色 · 柔和舒展',
    swatches: ['hsl(243 75% 56%)', 'hsl(240 20% 97%)'],
  },
  {
    id: 'obsidian',
    label: '实验室极客',
    description: '青绿信号 · 线框高信噪比',
    swatches: ['hsl(173 78% 48%)', 'hsl(220 24% 8%)'],
  },
] as const;

export const THEME_PRESET_STORAGE_KEY = 'stp.themePreset';

const VALID_THEME_PRESETS = new Set<string>(THEME_PRESETS.map((p) => p.id));

export function isThemePreset(value: unknown): value is ThemePreset {
  return typeof value === 'string' && VALID_THEME_PRESETS.has(value);
}

/** 应用视觉主题到 `<html>`：`data-ui-theme` 属性驱动纯 CSS 语义令牌切换 */
export function applyThemePreset(preset: ThemePreset): void {
  document.documentElement.dataset.uiTheme = preset;
}

export function readStoredThemePreset(): ThemePreset {
  try {
    const raw = localStorage.getItem(THEME_PRESET_STORAGE_KEY);
    if (isThemePreset(raw)) return raw;
  } catch {
    // ignore (privacy mode / SSR)
  }
  return DEFAULT_THEME_PRESET;
}
