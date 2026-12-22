# V2-S4 U3：前端高频实时掌控面（运行监控、分级强停、控制平面健康与机队 KV 遥测叠加）

Status: implemented
Class: architecture
Date: 2026-12-22
Requirement: `V2-S4-U3`（#4576 v1.5 / #4574）
Related ADRs: [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md), [ADR-0077](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md), [ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)

- **批次 / 单元**：批次 V2-S4（Track B）U3（#4576 v1.5、#4574）
- **范围**：新增 4 个独立 V2 子组件 + 最小接线至既有入口壳；零新增路由/菜单/页面、零新建表/列、零手写 `types.ts`、零触碰 V1 `useSocketIO` / `usePlanRunDetailData.ts` / `PlanRunHero` / `PlanRunListPage`。

## Decision

按 #4576 v1.5 §1（I1/I2/I4/I6）与 §3 U3 落地，全部 V2 类型派生自 `@/utils/api/v2Client` 的 OpenAPI 生成 schema，查询键统一使用 `@/utils/api/queryKeys` 的 `v2Keys`：

1. **`V2RunMonitoringPanel.tsx`（`PlanRunDetailPage` `?section=monitoring` 插槽）**：
   - 仅在 `run_context.execution_engine` 为 `v2`/`mixed` 且当前分区为 `monitoring` 时挂载，纯 V1 Run 不挂载、不发起任何 V2 查询；
   - 消费 `v2Api.monitoring.planRunLiveState` / `planRunLogMonitor`（`v2Keys.planRunLiveState` / `planRunLogMonitor`），展示六阶段进度条与中文状态、`LaunchReceipt` 活跃实证（含 `active_pid`）、有效计时起点、各主机 `collector_health` 盲态告警横幅，以及实时去重问题摘要（真实 `occurrence_count`/`device_count`、`S/A/B` 分级计数、`issue_groups` 的 `count`/`device_count` 与代表直传状态，表格走 `@/components/ui/table`）；
   - 内置独立 `useRealtimeV2(planRunSubscription(runId))`，**不按 `isTerminal` 断连**，终态后持续订阅至日志流收敛；`v2_enabled=false` 静默返回 `null`，`kv_available=false` 以中性信息条提示降级，错误态用 `InlineError` 区分、不伪造 0 统计。
2. **`V2AbortDialogContent.tsx` + `PlanRunAbortDialog.tsx` 顶部按引擎分流**：
   - `PlanRunAbortDialog` 按 `run?.run_context?.execution_engine === 'v2'` 零 N+1 分流：V1 原样走既有 ADR-0065 finishing 弹窗逻辑（`V1PlanRunAbortDialog` 体不变），V2 挂载三档分级强停内容；自动覆盖 `PlanRunHero` 与 `PlanRunListPage` 两处调用点，两文件零改动；
   - 三档：普通优雅中止（`force=false, skip_disarm=false`）／默认强停（`force=true, skip_disarm=false, disarm_timeout_seconds=30`，保留 ≤30s 5A 解除窗口后跳 5B 收取）／高危强杀（`force=true, skip_disarm=true`，先展开独立二次确认区，必须勾选确认后方可提交，并显式警告 `MAINTENANCE` 欠账）；
   - 直调 `v2Api.planRuns.abort`，成功后失效 `v2Keys.planRunLiveState(runId)`、`planRunKeys.detail(runId)` 与 `['plan-runs-list']`，失败在弹窗内联展示且不改状态；请求进行中（`busy=true`）`handleOpenChange` 拒绝关闭、`onEscapeKeyDown` 阻止 Escape、取消按钮禁用，禁止重置 `pendingTier` 或重开后重复提交。
3. **`V2SystemHealthCard.tsx`（`admin-detail` / `compact-strip` 双模式）**：
   - 消费 `v2Api.monitoring.systemHealth()`（`v2Keys.systemHealth()`），`v2_enabled=false`、加载中或报错时静默不渲染，且仅 `v2_enabled=true` 时才启用 15s 轮询；
   - `admin-detail` 挂载于 `FileServerPage` `#panel-control-plane` 顶部只读插槽（严守 UI 治理契约 §5.2 窄授权，仅加一行挂载，不改既有 V1 存储/NFS/进程逻辑），展示 NATS / ObjectStore / `V2LogFunnelConsumer` / `DevicePresenceWatcher` / `EventHub` / `JobProgressBridge` 与导出在途/僵死计数；仅在服务端未脱敏（`sanitized=false`）时展示 URL / endpoint；
   - `compact-strip` 挂载于 `Dashboard` 顶部，仅展示服务端脱敏后的汇总条（整体状态、运行中消费器计数、导出在途/僵死），不渲染基础设施地址或原始错误，也不调用任何 admin-only 端点。
4. **`V2FleetTelemetryOverlay.tsx`（`HostsPage` / `DevicesPage` 独立只读叠加层）**：
   - 严格只传当前可见页的 `host_ids`（`variant="hosts"`）或 `serials`（`variant="devices"`）：去重去空后截断至 200，可见页为空时不发请求；参数以单元素逗号拼接并配合调用点 `paramsSerializer: { indexes: null }` 传入（axios 生成 `?host_ids=h1,h2` / `?serials=SN-A,SN-B`，而非 FastAPI 不识别并返 422 的 `?host_ids%5B%5D=...`；后端 `_split_filters` 同时支持逗号分隔与重复参数）；
   - 仅在开启 `VITE_V2_WS_ENABLED` 且后端返回 `v2_enabled=true` 时激活查询与 `useRealtimeV2(FLEET_DEVICES_SUBSCRIPTION)` 订阅；`v2_enabled=false` 或请求失败静默不渲染、零周期轮询；`kv_available=false` 以中性灰条降级（无红框错误）；V1 行（无 V2 KV 键）不展示也不报错；
   - 主机回显实时 CPU / 内存 / HDD 剩余 / 能力；设备回显实时电量 / 温度 / `/data` 剩余 / `boot_completed`。

## Alternatives

- **在 `ExpandableHostTable` / `ExpandableDeviceTable` 内加列做行级 V2 回显**：两个表格组件不在本单元 Scope 内，且会侵入高密列表的既有渲染/排序/虚拟化逻辑；改为页级独立只读叠加条（按当前可见页 ID 命中），保持「独立子组件 + 最小接线」边界。
- **`PlanRunHero` / `PlanRunListPage` 各自分流 V2 弹窗**：会重复两处调用点且扩大改动面；把引擎分流收口在 `PlanRunAbortDialog` 顶部即可零 N+1 同时覆盖双入口，且 V1 逻辑零改动。
- **`V2SystemHealthCard` 在 V1 页面渲染加载/错误占位**：会让现网 V1 页面出现额外布局与错误框；按 #4576「V1 现网零影响」统一静默不渲染，仅在 `v2_enabled=true` 时显示。
- **机队叠加层无过滤请求或全桶扫描**：违背 #4576 I4 有界过滤硬约束，实施中在组件内强制非空 + ≤200 截断。

## Verification

- **第 2 轮返修（复核 comment 7946886405，2026-12-22）**：
  - 必修项 1：`V2FleetTelemetryOverlay.tsx` 调用 `v2Api.monitoring.fleetLiveTelemetry(queryParams, { paramsSerializer: { indexes: null } })`；`V2FleetTelemetryOverlay.test.tsx` 断言调用配置含 `paramsSerializer`、真实 `apiClient.getUri({ method: 'GET', url: '/api/v2/fleet/live-telemetry', params, paramsSerializer: { indexes: null } })` 生成 `host_ids=h1,h2` / `serials=SN-A,SN-B` 且不含 `[]` / `%5B%5D`；负向验证临时移除调用配置时 2 例变红、恢复后 9 passed。
  - 必修项 2：`V2AbortDialogContent.tsx` 在 `busy` 时 `handleOpenChange` 拒绝关闭、`onEscapeKeyDown` 阻止 Escape、取消按钮禁用并阻止点击；`V2AbortDialogContent.test.tsx` 新增「关闭重开后 `killStep`/`killAck`/`reason` 复位」与「pending 态 Escape/取消不关闭、不重置 `pendingTier`、不重复提交」用例；负向验证临时移除保护时该用例变红、恢复后 8 passed。
  - 顺手清理 4 个新增组件未被引用的 `export default`（零行为变化）。
  - 验证命令与结果：`cd frontend && npx vitest run src/components/plan-run/V2RunMonitoringPanel.test.tsx src/components/plan-run/V2AbortDialogContent.test.tsx src/components/system/V2SystemHealthCard.test.tsx src/components/fleet/V2FleetTelemetryOverlay.test.tsx src/pages/execution/PlanRunDetailPage.test.tsx src/pages/storage/FileServerPage.test.tsx src/pages/Dashboard.test.tsx && npx tsc --noEmit` → **7 files / 93 tests passed**，tsc 0 error；邻近回归（含 `PlanRunAbortDialog.test.tsx`、`HostsPage.test.tsx`、`DevicesPage.test.tsx`、`PlanRunListPage.test.tsx`、`useRealtimeV2.test.tsx`）→ **5 files / 95 tests passed**；`.venv/bin/python -m pytest tests/test_frontend_filter_workbench_guard.py -q` → **8 passed**（仓库无 `backend/tests/` 同名守卫路径，实际守卫位于根 `tests/`）；`.venv/bin/python tools/dev/check-internal-ip-leak.py --check` → 通过（4926 文件）；`.venv/bin/python scripts/run_gates.py check:quick` → **19 gates 全绿**。
- **第 1 轮原始验证（2026-12-22）**：
- 前端定向测试：`cd frontend && npx vitest run src/components/plan-run/V2RunMonitoringPanel.test.tsx src/components/plan-run/V2AbortDialogContent.test.tsx src/components/system/V2SystemHealthCard.test.tsx src/components/fleet/V2FleetTelemetryOverlay.test.tsx src/pages/execution/PlanRunDetailPage.test.tsx src/pages/storage/FileServerPage.test.tsx src/pages/Dashboard.test.tsx` → **7 files / 90 tests passed**；`npx tsc --noEmit` → 0 error；
- 邻近回归：`npx vitest run src/components/plan-run/PlanRunAbortDialog.test.tsx src/pages/hosts/HostsPage.test.tsx src/pages/devices/DevicesPage.test.tsx src/pages/execution/PlanRunListPage.test.tsx` → **4 files / 89 tests passed**；改动文件 `npx eslint ... --max-warnings 0` → 通过；
- 静态守卫：`.venv/bin/python -m pytest tests/test_frontend_filter_workbench_guard.py -q` → **8 passed**；`.venv/bin/python tools/dev/check-internal-ip-leak.py --check` → 通过（4925 文件）；
- 门禁：`.venv/bin/python scripts/run_gates.py check:quick` → **19 gates 全绿**（eslint / tsc / knip / layering / sync-db-ratchet / openapi-drift 等）；
- 禁改文件核对：`git diff origin/main...HEAD -- frontend/src/utils/api/types.ts frontend/src/hooks/useSocketIO.ts frontend/src/hooks/plan-run/usePlanRunDetailData.ts` 为空；
- 隔离预览栈 `stp-ui-review`（`up --sha 4b1460b3af8759bfc7481c0aabb386439c151210`）：
  - 仓库探针 `node tools/dev/ui_review_probe.mjs --themes precision --modes light,dark` 因探针仍访问旧路由 `/plan-runs`（当前路由为 `/execution/plan-runs`）在等待「执行记录」时超时失败，未修改该探针（不在本单元 Scope）；
  - 以同款 Playwright 脚本对 `/`、`/hosts`、`/devices`、`/storage`、`/execution/plan-runs`、`/execution/plan-runs/1` 在 `1440×900` 与 `1280×800` × 亮/暗双主题共 24 组检查：`docOverflow === 0` 全部通过、筛选控件高度一致、设备页快捷视图往返通过、V1 预览未渲染任何 `data-testid^="v2-"` 表面（证明 V1 零影响）；产出 24 张截图并人工抽检 Dashboard / 主机 / 存储 / PlanRun 详情的亮暗截图无布局异常；
  - 预览完成后已执行 `.venv/bin/python tools/dev/ui_review_env.py down`，确认 `stp-ui-review` 容器/卷/网络全部移除。

## Revisit

- `stp-ui-review` 预览栈默认 `STP_V2_*=0` 且未启用 `VITE_V2_WS_ENABLED`，本单元实机预览实际验证的是**现网 V1 零影响与无溢出**；V2 表面在真实浏览器中的完整视觉/交互验收属于 #4576 §5 的 `15.201` L4 验收（由独立工作面开 `STP_V2_*=1` + `VITE_V2_WS_ENABLED=1` 执行）。
- `tools/dev/ui_review_probe.mjs` 路由表仍指向旧 `/plan-runs` 与旧快捷视图名称，后续维护者应单独修复探针（本单元未越界修改）。
- 机队叠加层当前按 `VITE_V2_WS_ENABLED` 特性开关整体激活（与 #4576 §3 U3「在 `v2_enabled === true` 且开启 `VITE_V2_WS_ENABLED` 时激活」口径一致）；若后续希望仅 HTTP 遥测在 WS 开关关闭时也可展示，需单独裁决该特性开关语义。
- 本轮在 `V2FleetTelemetryOverlay` 调用点修复了 axios 数组 query 序列化（`paramsSerializer: { indexes: null }`），但 U2 `v2Client.ts::v2Request` 尚无统一默认参数序列化契约；后续 U4 或任何 `/api/v2/*` 数组 query 调用方需同样注意，建议规划者评估是否在 `v2Client` 统一兜底（本单元不得修改 `v2Client.ts`）。
