# B19 W2-U2：物理设备页批量发起测试（主栏 ≤ 4 按钮）与右侧详情抽屉在跑任务及近 5 次历史

Status: implemented
Class: feature

## Decision

承接批次载体 [#4432](https://github.com/DUElost/stability-test-platform/issues/4432)（ADR-0058 Track B · Wave 2 单元 `W2-U2`，与 `W2-U1` `#4434` 及在飞 `B18-U4` `#4433` 的 `DeviceReturn*` 文件集完全隔离），在物理设备工作台补齐「选机 → 发起测试」与「单机反查在跑与近 5 次历史专项任务」闭环：

1. **底部批量操作条新增主动作「发起测试」并收口主区按钮至 `≤ 4` 个（UI 契约 §3.2）**：
   - `frontend/src/components/device/DeviceBulkActionBar.tsx` 将「发起测试」作为唯一主色（`variant="default"`）动作置于首位（全员可用，跨页选择超写上限时禁用并提示），其余 3 枚主区平铺按钮为「批量标签」「归入项目」「导出 CSV」（主区直接平铺按钮恒 `≤ 4` 个）；
   - 将原直接平铺在主区的管理员「开启 / 关闭 USB 供网」收拢进「更多操作」`DropdownMenu`（与滑动留痕、快捷跳过 OOBE、快捷设备关机、设备静音、退役等管理员批量控制动作同层归位），避免在 `1280×800` 视口折行撑高底栏；
   - `frontend/src/pages/devices/DevicesPage.tsx` 点击「发起测试」时导航至 `/execution/plan-execute?devices=<ids>`；当页面已选定单项目筛选或当页已选设备全部归属同一项目（且无未归属混入）时同步透传 `&project=<project_key>`，跨项目混选或含未归属设备时不编造 `project`。

2. **右侧 `DeviceDetailDrawer` 懒加载当前在跑任务与近 5 次历史专项任务（严守 UI 契约 §1 / §4.2 / §5.1）**：
   - 新增模块 `frontend/src/components/device/DeviceRunActivitySection.tsx` 并挂载于 `DeviceDetailDrawer.tsx`（仅在抽屉打开时挂载，零首屏列表预加载开销，完全不触碰 `B18-U4` 的 `DeviceReturnPanel` / `DeviceReturnOverrideDialog` / `deviceReturn.ts`）；
   - 当前在跑任务复用 `GET /api/v1/jobs/active-by-device`（与 `PlanExecutePage` 共用 `jobKeys.activeByDevice()` 缓存键，仅 `testing` 状态每 15s 轮询），按 `device_id` 过滤展示 `Job` 状态徽标、`abort_pending` 中止提示及 `/execution/plan-runs/:runId`、`/execution/plan-runs/:runId/logs?q=<serial>` 深链；
   - 近 5 次专项任务对接 Wave 1 `W1-U4` 新增的 `GET /api/v1/devices/{id}/runs?limit=5`（`deviceKeys.recentRuns(deviceId, 5)`），展示专项、项目/通用标记、单机冻结 `build_version`、子任务归属根树深链（`/execution/plan-runs/:rootId`）、日志深链与带归属校验的单机报告深链（`/jobs/:jobId/report?planRun=:runId`）；
   - 严格区分加载态、错误态（提供重试按钮，绝不吞成空态）与空态；抽屉底栏同步为非退役设备提供单机「发起测试」快捷入口。

## Alternatives

- **方案 B（保留 USB 供网平铺在批量条主区并直接追加「发起测试」）**：会使管理员态底部批量条平铺按钮膨胀至 6 个（+ 更多操作），直接违反前端 UI 治理契约 §3.2 第 3 条（`≤ 4` 个直接平铺按钮）并在 `1280×800` 窄屏折行。未采纳。
- **方案 C（在 `DevicesPage` 列表首屏预拉全量 `active-by-device` 供表格每行显示）**：不符合 UI 契约 §5.1 详情按需懒加载边界，且 `W2-U2` 目标定位在抽屉内反查。未采纳。

## Verification

- **前端类型、Lint、死代码与单元测试（隔离 worktree）**：
  - `npm --prefix frontend run type-check`（`tsc --noEmit && tsc --noEmit -p tsconfig.node.json`）：通过；
  - `npx --prefix frontend eslint frontend/src --max-warnings 0`：0 errors / 0 warnings；
  - `npm --prefix frontend run test -- --run`：**167 文件 / 1534 用例全绿**（含 `DeviceBulkActionBar.test.tsx` 12 passed、`DeviceDetailDrawer.test.tsx` 3 passed、`DevicesPage.test.tsx` 45 passed，覆盖主区 `≤ 4` 按钮守卫、普通用户可点「发起测试」、单项目/混项目 `?project=` 透传边界、首屏懒加载不预拉抽屉接口、抽屉在跑/近 5 次历史渲染与错误态重试）；
  - `knip --include files --dependencies`：无未引用文件或依赖。
- **静态 UI 守卫与本地门禁**：
  - `.venv/bin/python scripts/run_pytest.py tests/test_frontend_filter_workbench_guard.py tests/test_frontend_product_layout.py tests/test_frontend_bulk_selection_guard_2614.py tests/test_frontend_device_table_virtual_guard_83.py tests/test_frontend_sticky_header_opacity.py`：28 passed；
  - `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`、`check_invariant_diff.py --base origin/main`、`check_governance_surface.py --check --base origin/main`（S1–S15 / S5x）：全绿；
  - `.venv/bin/python scripts/run_gates.py check:quick`：16/16 gates PASS。
- **隔离预览栈 `stp-ui-review` 实机 Playwright 验收（UI 治理契约 §6.2）**：
  - 启动 `.venv/bin/python tools/dev/ui_review_env.py up --sha 58b48eec1a9ad24b26b2b7d67405b9738f002d79`；
  - 定向 W2-U2 Playwright 探针 **10/10 项全绿**（`failures: []`、`pageErrors: []`、`http5xx: []`）：
    - `/devices` 首屏未触发 `/api/v1/jobs/active-by-device` 与 `/api/v1/devices/*/runs` 请求；6 枚主筛选控件等高（`36px`，`delta = 0px`）；
    - `1280×800` 亮/暗双主题下批量浮条主区平铺按钮严格为 4 个（`发起测试` / `批量标签` / `归入项目` / `导出 CSV`）、USB 供网收拢在「更多操作」菜单中、`docOverflow === 0`；
    - 勾选 2 台设备点击「发起测试」跳转 `/execution/plan-execute?devices=1%2C2`；
    - 点击设备行打开右侧抽屉，懒加载请求 `/api/v1/jobs/active-by-device`（200）与 `/api/v1/devices/1/runs?limit=5`（200），实机渲染在库种子任务（`#1` `monkey` `通用方案` `排队中`）及底栏单机「发起测试」入口；`1440×900` 亮/暗双主题 `docOverflow === 0`；键盘 Tab 焦点留在抽屉内、Esc 正常关闭；
    - 快捷视图「全部设备 → 需关注 → 全部设备」往返切换通过；
    - 通过 `read_file` 人工审阅 4 张亮/暗双主题截图，布局、对比度与按钮层级无异常；
  - 验收结束后已执行 `.venv/bin/python tools/dev/ui_review_env.py down` 清理全部预览容器。

## Revisit

- `W2-U4` 落地 `PlanExecutePage` 消费 `?project=&specialty=&plan=&devices=` 后，从本页透传的 `?project=` 将自动预过滤并提示单项目日志预设命中状态（当前基线已原生消费 `?devices=`）；
- 若后续业务要求在抽屉内查看超过 5 条历史任务，可在 `DeviceRunActivitySection` 增量扩展分页或跳转 `/execution/plan-runs?q=<serial>`。
