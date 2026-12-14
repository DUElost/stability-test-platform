# 前端统一视觉升级与四套可选主题体系（Phase 1）

Status: implemented
Class: feature

## Decision

在接轨 Wave 1–3 前端信息架构重构（`#4388`、`#4432`、`#4447`）并严守前端 UI 治理契约（`docs/design/2026-11-23-frontend-ui-governance-contract.md`）的前提下，本轮完成 Phase 1 视觉设计系统与公共原语底座升级，并落地 4 套纯 CSS 令牌驱动的可选视觉主题（与现有浅/深/跟随系统正交，默认 `precision` 线性精密）：

1. **4 套视觉主题 + 浅/深正交切换（零业务组件分支）**：
   - `frontend/src/contexts/themePresets.ts`、`frontend/src/contexts/ThemeContext.tsx`、`frontend/index.html`：新增 `themePreset ∈ {precision, cockpit, studio, obsidian}`（持久化 `localStorage['stp.themePreset']`，默认 `precision`，挂载 `<html data-ui-theme="...">` 并在 `index.html` 防 FOUC 脚本同步初始化）。
   - `frontend/src/index.css`：定义 4 套主题 × 浅/深 = 8 组语义色板与几何/阴影变量（`--canvas`、`--radius-card`/`--radius-xl`、`--radius-badge`、`--shadow-card`、`--shadow-popover`、`--kpi-accent-height`、`--badge-bg-alpha`/`--badge-border-alpha`、统一 HSL 侧栏色阶与 `--sidebar-active-*`）；并补齐 `--success-text`、`--warning-text`、`--info-text` 三个 WCAG AA 语义文字令牌（与既有的 `#2027` `--destructive-text` 对齐）。
   - `frontend/src/components/ui/ThemeToggle.tsx`：升级为 Radix `DropdownMenu` 外观面板（上半区浅/深/跟随系统单选，下半区 4 套主题色样选择）；复用既有挂载点，零修改 `AppShell.tsx`（与在飞 PR `#4462` 零冲突）且不触碰冻结页 `SettingsPage.tsx`。
2. **全站状态徽标降噪与语义色彩统一**：
   - `frontend/src/components/ui/badge.tsx`：将实心高饱和状态块升级为「浅语义微底 + 1px 语义描边 + AA 语义文字」；`frontend/src/design-system/colors.ts` 消除 `FINISHING_BADGE_COLORS` 中的 `sky-100/sky-950` 调色板硬编码，`CHART_COLORS` 升级为 `hsl(var(--*))` 语义变量使全站 Recharts 图表随 4 主题与浅/深模式自动同步，10 个图表 Tooltip 统一消费 `CHART_SECTION.tooltip`；`STATUS_TEXT_COLORS`、`ALERT_BOX`、`STATUS_CHIP`、`KPI_TONE` 等统一消费 AA 语义文字令牌。
   - `frontend/src/design-system/contrast.test.ts`：扩展为 4 主题 × 浅/深 = 8 组色板矩阵共 156 条 WCAG AA（≥ 4.5:1）机械断言，防止后续改色退化。
   - `tools/dev/ui_review_probe.mjs`：向后兼容新增 `--themes` / `--modes` 参数（支持 `--themes all --modes light,dark` 一键 4 主题 × 双模式矩阵截屏与零溢出/高度对齐巡检，并验证 `ThemeToggle` 实机切换）。
3. **公共原语统一与 5 处现存视觉/交互缺陷顺带修复**：
   - `frontend/src/layouts/Sidebar.tsx`：修复桌面折叠态 `navLinkClass(isActive)` 漏传 `collapsed` 导致的图标左偏错位，补齐清晰的左侧激活指示条与主色微底；
   - `frontend/src/components/dashboard/DashboardStatCard.tsx` 与 `frontend/src/pages/Dashboard.tsx`：修复在跑任务 KPI 卡「蓝底槽 + 橙图标」撞色、不可点击卡片误显 hover 态及可点击卡片缺少 `focus-visible` 焦点环的问题，并支持 `cockpit` 主题顶部细色带；
   - `frontend/src/components/ui/dialog.tsx`、`alert-dialog.tsx`、`sheet.tsx`、`dropdown-menu.tsx`、`Toaster.tsx`：弹窗与抽屉统一采用 `bg-popover` + `surface-popover` + `backdrop-blur-[2px]` 遮罩，修复深色模式下弹窗底色比卡片更暗的层级反挂；
   - `frontend/src/components/ui/NotificationBell.tsx`、`UserMenu.tsx`：统一顶栏 32px 按钮与 16px 图标尺度，补齐通知面板 `Escape` 键关闭、用户首字母头像与中文角色展示；
   - `frontend/src/components/ui/card.tsx`、`button.tsx`、`input.tsx`、`table.tsx`、`clickable-row.tsx`、`filter-bar.tsx`、`searchable-select.tsx`、`pagination-bar.tsx` 及 `LoginPage.tsx` / `RegisterPage.tsx`：统一画布分层、表格行焦点 `ring-inset`、等宽数字 `tabular-nums` 与认证页语义细网格背景。

## Alternatives

- **单主题锁定（只上方案 A）**：改动更少，但 Owner 确认 4 套风格各有适用场景（如大屏值守偏工业蓝图、暗房盯日志偏实验室极客）。通过纯 CSS 变量覆写承载 4 套主题，不引入组件层条件分支，布局尺寸/控件高度/状态语义完全锁定，边际维护成本极低，且由 156 条对比度单测机械兜底。
- **把主题选择器放到 `SettingsPage`**：会触碰 UI 契约 §5.2 的架构冻结页面且增加切换路径；复用顶栏与认证页已挂载的 `ThemeToggle` 实现一键预览与切换，且零改动 `AppShell.tsx`。
- **同步改造业务页面（如 `/projects`、`/scripts`、`/schedules`）**：当前主力机仍在推进 B20 PR `#4449`/`#4450` 与 V2-S1 `#4462`/`#4463`，Phase 1 聚焦设计令牌与公共原语可零冲突覆盖全站 12 页，页面级精修留待 Phase 2。

## Verification

本机（macOS）实际执行并通过的命令与结果：

- `cd frontend && npm run type-check`：通过（0 error）；
- `cd frontend && npm run lint -- --max-warnings 0`：通过（0 error / 0 warning）；
- `cd frontend && npm run knip`：通过（无未使用文件或依赖）；
- `cd frontend && npm run build`：通过，`dist/index.html` 的 `modulepreload` 核验不含 `vendor-recharts` / `vendor-xterm`；
- `cd frontend && npx vitest run`：**172 / 172** 测试文件、**1751 / 1751** 用例全部通过（含 `contrast.test.ts` 156 条、新增 `ThemeToggle.test.tsx` 与 `ThemeContext`/`Sidebar`/`NotificationBell` 回归用例）；
- 仓库静态与治理门禁（`env-inventory`、`ruff`、`compileall`、`god-files`、`ip-leak`、`pollution`、`gov-surface`、`inner-imports`、`transitions`）：全部通过；
- 6 项 UI 治理静态守卫与 sticky 表头不透明度守卫函数校验通过；
- **待 CI / 主力测试机补齐（Pending）**：
  - GitHub Actions 6 项 required checks（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`），本机 macOS 缺少 Linux cgroup v2 与 `importlinter` 环境；
  - 主力机隔离预览栈 `stp-ui-review`（`tools/dev/ui_review_env.py up --sha <SHA>`）与 Playwright 亮/暗双主题、双视口（`1440×900` / `1280×800`）实机截图核验。

## Revisit

- 待 B20（`#4449`、`#4450`）与 `#4462` 合入 `main` 后，启动 Phase 2 对核心高频业务页（`DevicesPage`、`HostsPage`、`PlanRunListPage`、`PlanRunDetailPage`、`ProjectsPage` 等）做页面级视觉精修；
- 若实机验收反馈某套主题使用率极低或出现特定页面适配问题，可在后续迭代收敛主题列表，而无需改动任何业务组件代码。
