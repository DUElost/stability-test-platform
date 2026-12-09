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

- 待本地 Vitest、Python 前端静态 UI 守卫、`check:quick` 与隔离 `stp-ui-review` Playwright 双视口双主题验收完成后据实回填。

## Revisit

- `W2-U4` 落地 `PlanExecutePage` 消费 `?project=&specialty=&plan=&devices=` 后，从本页透传的 `?project=` 将自动预过滤并提示单项目日志预设命中状态（当前基线已原生消费 `?devices=`）；
- 若后续业务要求在抽屉内查看超过 5 条历史任务，可在 `DeviceRunActivitySection` 增量扩展分页或跳转 `/execution/plan-runs?q=<serial>`。
