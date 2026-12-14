# 前端核心工作台、右侧详情抽屉与执行监控卡 WCAG AA 语义色升级（Phase 2A）

Status: implemented
Class: feature

## Decision

在 Phase 1（Draft PR `#4464`）落地四套可选视觉主题与 `--success-text` / `--warning-text` / `--info-text` / `--destructive-text` WCAG AA 语义文字令牌后，本轮（Phase 2A）对 13 个零冲突的核心高频业务工作台、右侧详情抽屉及执行/监控状态卡完成系统性升级，彻底消除残留的非 AA 语义文字/图标类（`text-warning`、`text-success`、`text-info`、`text-destructive` 以及被透明度削弱对比度的 `text-destructive/60` / `text-destructive/70`），确保在 4 套主题 × 浅/深双模式下均可读且风格一致：

1. **主机工作台与详情抽屉（3 文件）**：
   - `frontend/src/components/host/HostDetailDrawer.tsx`：Agent 同步/脚本在位/挂载/内核日志通道徽标、Watcher 状态、温度告警、USB/Hub 拓扑与错误计数、uhubctl 供电状态、能力收敛提示与回退告警全部升级为 `-text` AA 令牌，并补齐温度 `tabular-nums`。
   - `frontend/src/components/network/ExpandableHostTable.tsx`：顶栏统计筛选条（在线/告警/待热更新/健康异常）、退役/降级/行内故障/USB 差值/活跃任务/能力就绪徽标、Watch 激活指示与离线重装按钮全部升级为 `-text` AA 令牌。
   - `frontend/src/components/host/HostHotUpdateConfirmDialog.tsx`：6 处状态横幅（拉取失败、手动供网阻塞、无活跃任务就绪、Abort 排空、活跃 Job 告警、强制 Abort 确认）全部升级为 `-text` AA 令牌。
2. **设备工作台、详情抽屉与归还面板（4 文件）**：
   - `frontend/src/components/device/ExpandableDeviceTable.tsx`：温度/延迟阶梯着色、`USB_PRESENCE_LABEL`、需关注筛选芯片、陈旧/建议退役徽标、USB 供网/Wi-Fi 延迟指示全部升级为 `-text` AA 令牌并补齐网络延迟 `tabular-nums`（保留 Product `truncate` + `max-w-*` 与 sticky 表头 `/95` 不透明度守卫）。
   - `frontend/src/components/device/DeviceDetailDrawer.tsx`、`frontend/src/components/device/DeviceReturnPanel.tsx`、`frontend/src/pages/devices/DevicesPage.tsx`：USB 在位与批量供网状态徽标、温/延迟着色、归还欠账/能力徽标与错误文案全部升级为 `-text` AA 令牌。
3. **PlanRun 与 PlanExecute 执行监控与派发卡（6 文件）**：
   - `frontend/src/components/plan-run/DeviceDetailDrawer.tsx`、`DispatchGateCard.tsx`、`DeviceOverview.tsx`、`DedupReportCard.tsx`：中止排空/原子组终态徽标、状态原因与 BUSY 来源、Watcher 异常明细与 Crash 产物图标、派发门禁摘要、设备列表连击/异常计数、去重四阶段与分区缺口、以及错误态图标/文案（移除 `text-destructive/60` / `text-destructive/70` 低对比写法）全部升级为 `-text` AA 令牌。
   - `frontend/src/components/execution/plan-execute/DispatchCockpit.tsx`、`ExecuteCommandBar.tsx`：预览确认指纹横幅、容量排队预估、检查单状态、VPN 出口徽标与命令条步骤/预检芯片全部升级为 `-text` AA 令牌。
4. **同步测试断言（2 文件）**：
   - 更新 `ExpandableHostTable.test.tsx` 与 `DedupReportCard.test.tsx` 中 4 处旧类名精确匹配断言为 `-text` AA 令牌。

## Alternatives

- **将 Phase 2A 并入 Phase 1 PR `#4464`**：`#4464` 已包含令牌底座、公共原语、Recharts 4 主题同步与 Playwright 巡检脚本共 40 余文件；将 13 个高频业务工作台拆成堆叠 Draft PR（依赖 `#4464`）能保持单 PR 评审边界清晰、回退粒度独立。
- **全仓一次性批量替换所有 `.tsx` 文件**：当前主力机仍在推进 B20 PR `#4449`（`pages/projects/**`）、`#4450`（`pages/scripts/**`、`pages/schedules/**`）与 V2-S1 PR `#4462` / `#4463`；Phase 2A 严格限定在零冲突工作台/抽屉组件，其余页面留待上述 PR 合入后再做 Phase 2B。

## Verification

本机（macOS，Python 3.11.18 `.venv`）实际执行并通过的命令与结果：

- `cd frontend && npm run type-check`：通过（0 error）；
- `cd frontend && npm run lint -- --max-warnings 0`：通过（0 error / 0 warning）；
- `cd frontend && npm run knip`：通过（无未使用文件或依赖）；
- `cd frontend && npm run build`：通过；
- `cd frontend && npx vitest run`：**172 / 172** 测试文件、**1751 / 1751** 用例全部通过；
- `./scripts/project_python.sh scripts/run_gates.py check:quick`：**17 / 17** 本地门禁全部通过（含 `layering`、`gov-surface`、`ip-leak`、`pollution`、`god-files`、`eslint`、`tsc`、`knip`、`ruff`、`compileall`、`ai-work` 等）；
- 静态 UI 治理守卫（`tests.test_frontend_filter_workbench_guard`、`tests.test_frontend_sticky_header_opacity` 核心守卫）：全部通过；
- **待 CI / 主力测试机补齐（Pending）**：
  - GitHub Actions 6 项 required checks（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）；
  - 主力机隔离预览栈 `stp-ui-review` 上对 `/hosts`、`/devices`、`/plan-runs` 抽屉与工作台的 4 主题 × 浅/深实机巡检。

## Revisit

- 待 Phase 1 PR `#4464` 合入 `main` 后，将本 PR rebase 至最新 `main` 并经 `stp-ui-review` 实机验收后转 Ready。
- 待主力机 B20 PR `#4449`、`#4450` 合入后，再推进 Phase 2B（覆盖剩余页面及项目/脚本/调度工作台的视觉统一）。
