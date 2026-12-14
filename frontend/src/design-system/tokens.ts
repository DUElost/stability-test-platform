/**
 * 设计系统 — 语义化布局 / 表面 / 排版令牌
 *
 * 与 index.css CSS 变量对齐，禁止在新代码中使用 gray-* / slate-* / blue-* 硬编码。
 * 图表与 Recharts 仍使用 design-system/colors.ts 中的 CHART_COLORS。
 */

import { cn } from '@/lib/utils';

/** 页面画布、卡片、浮层等表面 */
export const SURFACE = {
  page: 'bg-canvas',
  elevated: 'bg-card',
  overlay: 'bg-foreground/35 backdrop-blur-[2px]',
  subtle: 'bg-muted',
  header: 'bg-card/90 backdrop-blur-md',
} as const;

/**
 * 侧栏独立色阶（统一走 HSL 语义令牌，随 4 套视觉主题自适应切换）。
 * AppShell / Sidebar 走这组，勿再混用 SURFACE.elevated。
 */
export const SIDEBAR = {
  root: 'bg-sidebar text-sidebar-foreground',
  border: 'border-sidebar-border',
  accent: 'bg-sidebar-accent text-sidebar-accent-foreground',
  subtle: 'bg-sidebar-accent/60',
  active: 'bg-sidebar-active text-sidebar-active-foreground',
} as const;

/** 边框 */
export const BORDER = {
  default: 'border-border',
  subtle: 'border-border/60',
} as const;

/** 排版 */
export const TEXT = {
  heading: 'text-foreground',
  body: 'text-foreground',
  subtitle: 'text-muted-foreground',
  caption: 'text-muted-foreground',
  subtle: 'text-muted-foreground/80',
  onPrimary: 'text-primary-foreground',
  // #2027 / #4117 U1-2：错误正文统一使用 WCAG AA 6.42:1 的 --destructive-text
  destructive: 'text-destructive-text',
} as const;

/** 交互态（悬停 / 聚焦背景） */
export const INTERACTIVE = {
  hover: 'hover:bg-accent',
  hoverText: 'hover:text-foreground',
  menuItem: 'text-muted-foreground hover:bg-accent hover:text-foreground',
  iconButton: 'text-muted-foreground hover:text-foreground',
  destructiveMenu: 'text-destructive hover:bg-destructive/10',
  /** 危险图标按钮：常驻 destructive 着色（勿退回 hover 才红——密集表格里
   *  逐个试探恰是误点成因，且常驻是全站既成惯例），hover 只加底色反馈 */
  iconDanger: 'text-destructive hover:bg-destructive/10',
} as const;

/** 侧栏导航（hover / active 走独立 sidebar-active 语义色 + 左侧指示条） */
export function navLinkClass(active: boolean, collapsed?: boolean): string {
  return cn(
    'relative w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-[13px] transition-colors duration-150 group',
    active
      ? 'bg-sidebar-active text-sidebar-active-foreground font-semibold before:absolute before:left-0 before:top-1.5 before:bottom-1.5 before:w-[3px] before:rounded-r-full before:bg-sidebar-active-indicator'
      : 'text-sidebar-foreground/75 hover:bg-sidebar-accent hover:text-sidebar-accent-foreground',
    collapsed && 'justify-center px-2 gap-0',
  );
}

export function navIconClass(active: boolean): string {
  return cn(
    'w-4 h-4 shrink-0 transition-colors',
    active
      ? 'text-sidebar-active-foreground'
      : 'text-sidebar-foreground/55 group-hover:text-sidebar-accent-foreground',
  );
}

/** 下划线 Tab（OpenRouter Activity：text-xs + border-b-2） */
export function tabLinkClass(active: boolean): string {
  return cn(
    'inline-flex shrink-0 items-center border-b-2 px-4 py-2 text-xs font-medium transition-colors cursor-pointer',
    active
      ? 'border-primary text-primary'
      : 'border-transparent text-muted-foreground hover:text-accent-foreground',
  );
}

/** 区块标题色条（SectionHeader） */
export const SECTION_ACCENT = {
  primary: 'bg-primary',
  success: 'bg-success',
  warning: 'bg-warning',
  destructive: 'bg-destructive',
  muted: 'bg-muted-foreground/50',
} as const;

/** @deprecated 使用 SECTION_ACCENT 语义名；保留旧 color prop 映射 */
export const SECTION_ACCENT_LEGACY: Record<string, keyof typeof SECTION_ACCENT> = {
  blue: 'primary',
  green: 'success',
  amber: 'warning',
  red: 'destructive',
  gray: 'muted',
};

/** 页面容器 */
export const LAYOUT = {
  pagePadding: 'p-4 lg:p-8',
  pageGap: 'space-y-6',
  pageEnter: 'page-enter',
  /**
   * 页面宽度四档 —— 按**内容类型**分，不按像素分。
   * 判定树与逐页归属见 `docs/design/2026-08-21-frontend-page-shell-spec.md`。
   *
   *   ① 自管布局的面板/控制台 → bleed
   *   ② 宽数据表（≥8 列或需横向滚动）→ wide
   *   ③ 单列表单 → form
   *   否则 → content（默认档，拿不准就用它）
   *
   * 不要新增第五档。旧的六档（narrow/list/default/wide/logs/full）就是靠
   * 「这页想比那页宽 128px」繁殖出来的 —— 想加档先说清它承载什么**类型**差异。
   */
  pageWidth: {
    form: 'max-w-3xl mx-auto w-full',
    content: 'max-w-6xl mx-auto w-full',
    wide: 'w-full',
    /** 无内边距，由页面自己的面板贴边并管理滚动 */
    bleed: 'w-full',
  },
} as const;

export type PageWidth = keyof typeof LAYOUT.pageWidth;

/**
 * 阴影 — 由 CSS 主题变量统一控制卡片微层次与浮层投影（亮色柔和深度 / 暗色顶部微高光）。
 */
export const ELEVATION = {
  sm: 'shadow-[0_1px_0_0_hsl(var(--border))]',
  md: 'shadow-md',
  lg: 'shadow-lg',
  dropdown: 'shadow-[var(--shadow-popover)] border border-border',
  /** 卡片默认：读取当前视觉主题的微层次投影 */
  flat: 'shadow-[var(--shadow-card)]',
} as const;

/**
 * 仪表盘 / KPI 统计卡 — 稀疏数字优先（小号大写标签 + mono 大数字 + 可选小图标槽）。
 */
export const STAT = {
  label: 'text-[11px] font-medium uppercase tracking-[0.06em] text-muted-foreground',
  value:
    'text-2xl sm:text-[26px] font-semibold tracking-[-0.02em] text-foreground font-mono tabular-nums leading-none',
  suffix: 'text-xs text-muted-foreground font-sans font-normal',
  iconWell: 'w-8 h-8 rounded-lg flex items-center justify-center [&_svg]:w-4 [&_svg]:h-4',
  iconWellMuted: 'bg-muted text-muted-foreground',
  iconWellPrimary: 'bg-primary/10 text-primary',
  iconWellSuccess: 'bg-success/12 text-success-text',
  iconWellWarning: 'bg-warning/12 text-warning-text',
  iconWellInfo: 'bg-info/12 text-info-text',
  iconWellDestructive: 'bg-destructive/12 text-destructive-text',
} as const;

/** KPI 网格数值强调色（PlanRun 详情等，统一 WCAG AA 文字令牌） */
export const KPI_TONE = {
  default: {
    value: 'text-foreground font-bold',
    label: 'text-muted-foreground',
  },
  primary: {
    value: 'text-primary font-bold',
    label: 'text-primary/80',
  },
  success: {
    value: 'text-success-text font-bold',
    label: 'text-success-text/80',
  },
  warning: {
    value: 'text-warning-text font-bold',
    label: 'text-warning-text/80',
  },
  destructive: {
    value: 'text-destructive-text font-bold',
    label: 'text-destructive-text/80',
  },
  info: {
    value: 'text-info-text font-bold',
    label: 'text-info-text/80',
  },
} as const;

export type KpiTone = keyof typeof KPI_TONE;

/** 图表区块标题与悬浮 Tooltip 容器 */
export const CHART_SECTION = {
  title: 'text-lg font-semibold text-foreground',
  subtitle: 'text-sm font-medium text-foreground',
  icon: 'text-muted-foreground',
  tooltip:
    'surface-popover border border-border bg-popover text-popover-foreground p-2.5 text-xs tabular-nums',
} as const;

/** 横幅提示（Watcher 阈值、派发门禁 stale 等） */
export const ALERT_BANNER = {
  destructive: 'border-b border-destructive/25 bg-destructive/10 text-destructive-text',
  warning: 'border-b border-warning/30 bg-warning/10 text-warning-text',
} as const;

/** 独立提示盒（全边边框）：ALERT_BANNER 是卡片顶部 border-b 横幅，独立盒子用全边 */
export const ALERT_BOX = {
  destructive: 'border border-destructive/25 bg-destructive/10 text-destructive-text',
  warning: 'border border-warning/30 bg-warning/10 text-warning-text',
  info: 'border border-info/25 bg-info/10 text-info-text',
  success: 'border border-success/25 bg-success/10 text-success-text',
} as const;

/** Watcher 异常类别左边框着色 */
export const WATCHER_CATEGORY = {
  AEE: 'border-destructive/40 bg-destructive/5',
  VENDOR_AEE: 'border-destructive/40 bg-destructive/5',
  ANR: 'border-warning/40 bg-warning/5',
  TOMBSTONE: 'border-info/40 bg-info/5',
  MOBILELOG: 'border-primary/40 bg-primary/5',
  default: 'border-border bg-muted/50',
} as const;

/** 小型状态 Chip */
export const STATUS_CHIP = {
  destructive: 'bg-destructive/10 text-destructive-text border border-destructive/20',
  warning: 'bg-warning/12 text-warning-text border border-warning/25',
  success: 'bg-success/10 text-success-text border border-success/20',
  primary: 'bg-primary/10 text-primary border border-primary/20',
  muted: 'bg-muted text-muted-foreground border border-border/60',
} as const;

/** 分段选择器（时间窗口等） */
export const SEGMENTED = {
  track: 'flex items-center gap-1 rounded-md border bg-card p-0.5 text-xs',
  item: 'rounded px-2 py-0.5 text-muted-foreground hover:bg-accent transition-colors',
  itemActive: 'rounded px-2 py-0.5 bg-primary/10 text-primary',
  toggleActive: 'bg-primary/10 text-primary',
  toggleIdle: 'text-muted-foreground hover:bg-accent hover:text-foreground',
  /** 工具条式分段（视图切换等）：active 用更强的 /15 强调 */
  itemActiveStrong: 'bg-primary/15 font-semibold text-primary',
} as const;

/** 趋势箭头着色 */
export const TREND = {
  up: 'text-destructive-text',
  down: 'text-success-text',
  flat: 'text-muted-foreground',
} as const;

export const DEDUP_STATUS_CHIP: Record<string, string> = {
  pending: STATUS_CHIP.muted,
  scanned: STATUS_CHIP.primary,
  merged: STATUS_CHIP.success,
};

/** Toast 通知变体 */
export const TOAST = {
  success: 'bg-success/10 border-success/25 text-success-text',
  error: 'bg-destructive/10 border-destructive/25 text-destructive-text',
  info: 'bg-info/10 border-info/25 text-info-text',
  dismiss: 'text-muted-foreground hover:text-foreground',
} as const;

/** AEE 风险等级 S/A/B 文字色（与 StatusBadge kind="risk" 对齐：B 为低风险 success） */
export const RISK_RATING_TEXT = {
  S: 'text-destructive-text',
  A: 'text-warning-text',
  B: 'text-success-text',
} as const;

export const SCRIPT_MATCH_ROW = {
  ok: 'bg-success/10 text-success-text',
  fail: 'bg-destructive/10 text-destructive-text',
} as const;

export function dedupActionBtnClass(variant: 'primary' | 'success'): string {
  return variant === 'primary'
    ? cn(
        'rounded border border-primary/25 bg-primary/10 px-1.5 py-0.5',
        'text-[11px] font-semibold text-primary hover:bg-primary/15 disabled:opacity-50',
      )
    : cn(
        'rounded border border-success/25 bg-success/10 px-1.5 py-0.5',
        'text-[11px] font-semibold text-success-text hover:bg-success/15 disabled:opacity-50',
      );
}

/** 卡片容器（PlanRun 详情区块） */
export const PANEL = {
  root: cn('overflow-hidden surface-card border bg-card', ELEVATION.flat),
  footer: cn('border-t bg-muted/40 px-4 py-2'),
  sectionLabel: 'text-[11px] text-muted-foreground',
} as const;

/** 表单控件 */
// D1 决议（#4117，docs/design/2026-11-23-frontend-ui-governance-contract.md §2.1）：
// 废止旧 B4「全站仅用原生 <select>」注释，改为两档分层——
// ① 筛选栏及动态/长列表（>8 项）必须使用 SearchableSelect；
// ② 表单与高级筛选中的固定短枚举（≤8 项）可以使用原生 <select> + FORM.select / selectSm。
export const FORM = {
  label: 'block text-sm font-medium text-foreground mb-1',
  hint: 'mt-1 text-xs text-muted-foreground',
  error: 'mt-1 text-sm text-destructive-text',
  input:
    'w-full px-3 py-2 border border-border rounded-md bg-background text-sm focus:outline-none focus:ring-2 focus:ring-ring transition-all',
  inputSm:
    'w-full rounded-lg border border-border py-1.5 pl-7 pr-2 text-xs bg-background focus:outline-none focus:ring-2 focus:ring-ring',
  inputInvalid: 'border-destructive/50 focus:ring-destructive/30',
  select:
    'border border-border rounded-md py-2 pl-3 pr-8 focus:outline-none focus:ring-2 focus:ring-ring bg-background text-sm min-w-[140px]',
  selectSm:
    'rounded-lg border border-border px-2 py-1.5 text-xs bg-background focus:outline-none focus:ring-2 focus:ring-ring',
  textarea:
    'w-full px-3 py-2 border border-border rounded-lg bg-background text-sm focus:outline-none focus:ring-2 focus:ring-ring font-mono',
} as const;

/** 模态框 */
export const MODAL = {
  overlay: 'fixed inset-0 z-50 flex items-center justify-center p-4 bg-foreground/50',
  panel: 'bg-card rounded-lg shadow-xl w-full max-w-md',
  panelLg: 'bg-card rounded-xl shadow-xl w-full max-w-lg mx-4 p-6',
  header: 'flex items-center justify-between px-6 py-4 border-b border-border',
  title: 'text-lg font-semibold text-foreground',
  closeButton: 'text-muted-foreground hover:text-foreground transition-colors disabled:opacity-50',
} as const;

/** 侧边列表项 */
export const LIST_ITEM = {
  base: 'w-full text-left transition-colors',
  active: 'bg-primary/10',
  idle: 'hover:bg-accent',
  divider: 'divide-y divide-border',
  sectionBorder: 'border-b border-border',
} as const;

export function listItemClass(active: boolean, extra?: string): string {
  return cn(LIST_ITEM.base, active ? LIST_ITEM.active : LIST_ITEM.idle, extra);
}

/** 日志行级别着色 */
export const LOG_LEVEL = {
  fatal: 'text-destructive font-bold bg-destructive/10',
  error: 'text-destructive',
  warn: 'text-warning',
  debug: 'text-muted-foreground',
  info: 'text-foreground',
  default: 'text-muted-foreground',
  highlight: 'rounded bg-warning/30 px-0.5 text-warning',
  rowError: 'text-destructive',
  rowWarn: 'text-warning',
  rowDefault: 'text-muted-foreground',
  tagJob: 'text-primary',
  tagStep: 'text-info',
  tagLevelOk: 'text-success',
} as const;

/** 筛选 Chip（设备总览 / 时间线事件过滤） */
export const FILTER_CHIP = {
  active: 'bg-primary/10 font-semibold text-primary',
  idle: 'text-muted-foreground hover:bg-accent',
  // 计数徽标不降透明度——/70 叠白底仅 ~2.7:1，低于 WCAG AA
  count: 'text-[11px] text-muted-foreground',
  divider: 'mx-2 h-3 w-px bg-border',
} as const;

/** 时间线事件严重度圆点 */
export const EVENT_SEVERITY_DOT = {
  ok: 'bg-success',
  info: 'bg-info',
  warn: 'bg-warning',
  err: 'bg-destructive',
} as const;

/** 时间线事件阶段 Chip */
export const EVENT_STAGE_CHIP = {
  trigger: 'border-primary/20 bg-primary/10 text-primary',
  init: 'border-info/25 bg-info/10 text-info-text',
  patrol: 'border-warning/25 bg-warning/10 text-warning-text',
  teardown: 'border-border bg-muted text-muted-foreground',
  system: 'border-border bg-muted/80 text-muted-foreground',
} as const;

/** 分段深色选中（异常仪表盘时间范围） */
export const SEGMENTED_DARK = {
  track: 'flex flex-wrap gap-1',
  itemActive: 'rounded-full border border-foreground bg-foreground px-2.5 py-1 text-[11px] font-semibold text-background',
  item: 'rounded-full border bg-card px-2.5 py-1 text-[11px] font-semibold text-muted-foreground hover:border-border hover:text-foreground',
} as const;

/** 仪表盘 KPI 摘要卡（与 STAT 同密度：surface-card） */
export const DASHBOARD_SUMMARY_CARD = {
  root: cn('surface-card border bg-card px-4 py-3', ELEVATION.flat),
  label: STAT.label,
  panel: cn('surface-card border bg-card p-4', ELEVATION.flat),
  sectionMuted: 'rounded-lg border bg-muted/40 p-4',
} as const;

/** 包名榜行状态 */
export const PACKAGE_ROW = {
  active: 'border-border bg-muted ring-1 ring-border',
  unknown: 'border-dashed border-border bg-muted/30 hover:bg-muted/50',
  default: 'border bg-card hover:bg-muted/50 hover:border-border',
} as const;

export function packageRankClass(index: number): string {
  if (index === 0) return 'text-warning font-bold text-sm';
  if (index === 1) return 'text-muted-foreground font-bold text-sm';
  if (index === 2) return 'text-warning/80 font-semibold';
  return 'text-muted-foreground/70';
}

/** 侧滑抽屉 */
export const DRAWER = {
  overlay: 'fixed inset-0 z-30 bg-foreground/30 backdrop-blur-sm',
  panel: 'fixed inset-y-0 right-0 z-40 flex w-full max-w-md flex-col overflow-hidden border-l bg-card shadow-2xl focus:outline-none',
  closeBtn: 'rounded-lg p-1.5 text-muted-foreground hover:bg-accent hover:text-foreground',
} as const;

/** 业务流 Stepper 阶段节点 */
export const STEPPER_STAGE = {
  done: { border: 'border-success/30', bg: 'bg-success/5', icon: 'text-success' },
  running: { border: 'border-warning/30 ring-1 ring-warning/20', bg: 'bg-warning/5', icon: 'text-warning' },
  failed: { border: 'border-destructive/30', bg: 'bg-destructive/5', icon: 'text-destructive' },
  pending: { border: 'border-border', bg: 'bg-card', icon: 'text-muted-foreground/40' },
  current: { border: 'border-primary/30', bg: 'bg-card', icon: 'text-primary' },
} as const;

/** Plan 链侧栏圆点 */
export const CHAIN_DOT = {
  pending: 'border-dashed border-border bg-card',
  running: 'border-warning bg-warning/10',
  done: 'border-success bg-success/10',
  failed: 'border-destructive bg-destructive/10',
  connector: 'bg-border',
} as const;

/** Job 实例状态 — 任务矩阵方块 */
export interface JobStatusBadgeStyle {
  cell: string;
}

export const JOB_STATUS_BADGE: Record<string, JobStatusBadgeStyle> = {
  PENDING: { cell: 'bg-muted-foreground/40 border-muted-foreground/50' },
  RUNNING: { cell: 'bg-warning border-warning' },
  COMPLETED: { cell: 'bg-success border-success' },
  FAILED: { cell: 'bg-destructive border-destructive' },
  ABORTED: { cell: 'bg-warning/80 border-warning' },
  UNKNOWN: { cell: 'bg-info border-info' },
  PENDING_TOOL: { cell: 'bg-muted border-border' },
};

export function jobStatusCellClass(status: string): string {
  return JOB_STATUS_BADGE[status]?.cell ?? 'bg-muted-foreground/30 border-border';
}

/** Step trace 事件圆点（PlanRun 矩阵抽屉） */
export const STEP_TRACE_DOT = {
  COMPLETED: 'bg-success',
  FAILED: 'bg-destructive',
  RETRIED: 'bg-warning',
  default: 'bg-primary',
} as const;

/** 设备在线状态圆点（Plan 执行页） */
export const DEVICE_STATUS_DOT = {
  ONLINE: 'bg-success',
  OFFLINE: 'bg-muted-foreground/40',
  BUSY: 'bg-warning',
  DEGRADED: 'bg-info',
  ERROR: 'bg-destructive',
} as const;

/** Plan 编排编辑器 — 链 / 画布 / Inspector */
export const PIPELINE_EDITOR = {
  panel: 'flex flex-col h-full bg-card border-border',
  panelHeader: 'bg-muted/30 border-b border-border',
  canvasBg: 'bg-muted/40',
  card: cn('bg-card border border-border rounded-[10px]', ELEVATION.flat),
  cardInner: 'border border-border rounded-[7px] overflow-hidden bg-card',
  cardHead:
    'px-2.5 py-1.5 bg-muted/30 border-b border-border text-[11px] font-bold text-foreground flex items-center justify-between',
  inputInline:
    'border border-border rounded-[5px] bg-background text-foreground focus:outline-none focus:ring-1 focus:ring-ring',
  inputTitle:
    'bg-transparent border-0 border-b border-transparent focus:border-primary focus:outline-none placeholder:text-muted-foreground/50',
  stepSelected: 'border-primary/40 bg-primary/10 ring-2 ring-primary/10',
  stepIdle: 'border-border bg-card hover:border-border/80',
  stepIndex: 'bg-muted text-muted-foreground',
  addStepBtn:
    'text-muted-foreground border-dashed border-border hover:border-primary hover:text-primary hover:bg-primary/5',
  chainCurrent: 'bg-primary/10 border-primary/30 shadow-[inset_3px_0_0_hsl(var(--primary))]',
  chainIdle: 'border-transparent hover:bg-accent',
  iconBtn:
    'border border-border bg-card text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-40 disabled:cursor-not-allowed',
  iconBtnDanger: 'text-destructive hover:bg-destructive/10 hover:border-destructive/30',
  linkBtn:
    'text-primary bg-primary/10 border border-dashed border-primary/25 hover:bg-primary/15',
  emptyState:
    'border border-dashed border-border bg-muted/30 text-center text-xs text-muted-foreground',
} as const;

export const PIPELINE_PHASE_HEAD = {
  init: 'bg-muted text-foreground',
  patrol: 'bg-success/10 text-success-text',
  teardown: 'bg-warning/12 text-warning-text',
} as const;

/** 执行步骤树（Run 详情深色侧栏） */
export const PIPELINE_TREE_DARK = {
  phaseBtn: 'text-muted-foreground hover:bg-accent',
  runningBadge: 'bg-primary/20 text-primary',
  stepSelected: 'bg-accent text-foreground',
  stepIdle: 'text-muted-foreground hover:bg-accent/50 hover:text-foreground',
  connector: 'border-border',
  skipped: 'line-through text-muted-foreground/70',
  duration: 'text-muted-foreground',
  empty: 'text-muted-foreground',
} as const;

/** 执行全景图分组色调 */
export const PIPELINE_TIMELINE_TONE = {
  neutral: 'border-border bg-muted/50',
  patrol: 'border-success/30 bg-success/5',
  teardown: 'border-warning/30 bg-warning/5',
} as const;

/** 资源使用率着色（CPU/RAM/磁盘/电量等） */
export const RESOURCE_USAGE = {
  text: {
    critical: 'text-destructive-text',
    warning: 'text-warning-text',
    ok: 'text-success-text',
    muted: 'text-muted-foreground',
  },
  bg: {
    critical: 'bg-destructive',
    warning: 'bg-warning',
    ok: 'bg-success',
  },
} as const;

export function resourceUsageTextClass(percentage: number): string {
  if (percentage >= 90) return RESOURCE_USAGE.text.critical;
  if (percentage >= 70) return RESOURCE_USAGE.text.warning;
  return RESOURCE_USAGE.text.ok;
}

export function resourceUsageBgClass(percentage: number): string {
  if (percentage >= 90) return RESOURCE_USAGE.bg.critical;
  if (percentage >= 70) return RESOURCE_USAGE.bg.warning;
  return RESOURCE_USAGE.bg.ok;
}

/** 次要工具按钮（去重报告等） */
export const TOOL_BTN =
  'inline-flex items-center gap-1 rounded border bg-card px-2 py-1 text-xs text-muted-foreground hover:bg-muted disabled:opacity-50';
