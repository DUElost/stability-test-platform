# V2-S4 U4：V2 根任务树结果交付工作台与双段受控导出

Status: implemented
Class: architecture
Date: 2026-12-22
Requirement: `V2-S4-U4`（#4576 v1.5 / #4575）
Related ADRs: [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0077](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md), [ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)

- **批次 / 单元**：批次 V2-S4（Track B）U4（#4576 v1.5、#4575）
- **范围**：新增 2 个独立交付子组件 + 最小接线至 `PlanRunDetailPage(?section=delivery)` 与 `HandoffWorkbench` 入口壳；零新增路由/菜单/页面、零新建表/列、零向 `types.ts` 追加类型、零触碰 V1 `useSocketIO` / `v2Client.ts` / 后端代码。

## Decision

按 #4576 v1.5 §1（I1/I2/I5/I6）与 §3 U4 落地，全部 V2 类型派生自 `@/utils/api/v2Client` 的 OpenAPI 生成 schema（`Awaited<ReturnType<typeof v2Api.delivery.*>>` / `V2DeliveryExportRequestIn` 等），查询键统一使用 `@/utils/api/queryKeys` 的 `v2Keys`：

1. **`V2DeliveryWorkbench.tsx`（独立交付闭环工作台）**：
   - 消费 `v2Api.delivery.projection(runId)`（`v2Keys.deliveryProjection(runId)`）、`listFreezePackages`、`createFreezePackage`、`getFreezePackage`、`listExports`、`cancelExport` 与 `freezePackageFileUrl`；`projection.execution_engine === 'v1'` 时直接返回回退内容（不渲染 V2 面板、不下发下游查询、零误报缺口）；
   - 展示根任务树三维结束投影（执行态 × 日志收敛态 × 交付态，状态码与中文标签并列）、`platform × build_version` 切片汇总与全部缺口明细（`gaps` 表格走 `@/components/ui/table`）；
   - A 段只读冻结强门禁：`requires_gap_confirmation === true` 时必须显式勾选 `confirm_known_gaps` 才允许调用 `createFreezePackage`（提交携带 `root_plan_run_id`，请求期间禁用按钮并防重入）；冻结包 `status === 'PENDING_EXPORT'` 时以 `ALERT_BOX.warning` 醒目展示「待导出（Path 尚未校验可达，不可直接送去提单）」，并按切片提供 `preview_xls`（15 列预览 `.xls`）与 `review_workbook`（5 页签复核工作簿）白名单下载，链接地址仅来自 `v2Api.delivery.freezePackageFileUrl(packageId, artifactKind, { slice_key })`，不手拼路径；
   - 终态后持续实时跟踪：从 `@/config` 导入 `planRunSubscription`，以 **`projection.root_plan_run_id`**（而非请求子 Run ID）挂载独立 `useRealtimeV2(planRunSubscription(rootPlanRunId), { enabled: isV2WsEnabled() && (delivery_state !== 'EXPORTED' || 存在 PENDING/RUNNING 导出) })`，不受 V1 `isTerminal` 门控，持续响应 `v2.delivery.package_frozen` 与 `v2.delivery.export_status` 的缓存失效；
   - 导出历史与僵死取消逃生门：展示 `PENDING → RUNNING → SUCCEEDED / FAILED` 状态；后端取消落库的 `FAILED + error_code='cancelled_by_operator'` 明确显示为「已取消（cancelled_by_operator）」并保持冻结包 `PENDING_EXPORT` 可重新发起导出；对 `PENDING`、已过 `claim_expires_at` 的 `RUNNING`（以及 admin 的未过期 `RUNNING` 强撤 `force=true`）使用 Radix `AlertDialog` 二次确认后调用 `cancelExport`，请求 pending 期间拦截 `Escape`/`onOpenChange(false)`、禁用关闭与确认按钮并防重复提交；冻结包 `status === 'EXPORTED'` 时禁用重复 B 段导出按钮并展示终稿回执摘要（export/target/merge/vendor/receipt）。
2. **`V2DeliveryExportDialog.tsx`（B 段受控导出弹窗，Radix `Dialog`）**：
   - 自动绑定并只读展示不可变 `manifest_sha256`；操作者输入 `target_folder_name`（非空 + 路径穿越/内网 IP 校验与提示）、选择 `merge_strategy`（`create_new` / `merge_existing`）与可选 `vendor_path_prefix`，调用 `v2Api.delivery.requestExport`；
   - 后端 400/409 结构化错误（HTTP 状态、`code`、`message` 及附加字段）在弹窗内联清晰回显且保留表单；
   - 请求 `isPending` 期间拦截 `Escape`、`onInteractOutside` 与 `onOpenChange(false)`，禁用输入与按钮、阻止表单二次提交且不清零表单状态；取消/关闭后重开表单状态干净复位。
3. **双入口薄挂载（严禁向 1,104 行 `HandoffWorkbench` 或 `PlanRunDetailPage` 内联堆叠 V2 逻辑）**：
   - `PlanRunDetailPage.tsx` 仅触碰 `?section=delivery` 区块：仅当 `run_context.execution_engine` 为 `v2`/`mixed` 时在该分区挂载 `<V2DeliveryWorkbench key={id} runId={id} />`；纯 V1 Run 不挂载、零新增 V2 请求、既有 V1 卡片与单测保持不变；
   - `HandoffWorkbench.tsx` 仅在选定具体根任务（含 URL `initialRootPlanRunId` 与展开根树）后查询 `v2Api.delivery.projection(selectedRootRunId)`，`execution_engine` 为 `v2`/`mixed` 时在入口壳轻薄分流渲染 `<V2DeliveryWorkbench />`；未选定根树、`execution_engine === 'v1'` 或接口错误时回退既有 V1 工作台。
4. **测试**：新增 `V2DeliveryWorkbench.test.tsx` 与 `V2DeliveryExportDialog.test.tsx`，并扩展 `PlanRunDetailPage.test.tsx`（既有 `v2Client` mock 扩展 `delivery` 方法 + V1/V2/mixed 分流用例）与 `HandoffWorkbench.test.tsx`（V1/V2/mixed/接口错误/未选根任务分流用例）。

## Alternatives

- **把 V2 交付逻辑内联进 `HandoffWorkbench` 或 `PlanRunDetailPage`**：会把 1,104 行 / 970 行既有 V1 入口壳继续堆高并污染 V1 行为；采用独立子组件 + 入口壳按引擎分流，保持 V1 零影响。
- **前端用轮询代替实时订阅，或按 `isTerminal` 断流**：会漏掉终态后的 `v2.delivery.package_frozen` / `v2.delivery.export_status`，违背 #4576 I1；按 `projection.root_plan_run_id` 挂独立 `useRealtimeV2` 并在 `EXPORTED` 且无在途导出时才停止。
- **在 `V2DeliveryWorkbench` 中前端拼接 `/files/{kind}?slice_key=` 下载地址**：会绕过白名单契约；统一调用 `v2Api.delivery.freezePackageFileUrl`。
- **使用 `window.confirm` 或手搓模态框做取消/导出确认**：违反 UI 治理契约 §6.1；统一使用 Radix `AlertDialog` 与 `Dialog`。
- **在 `HandoffWorkbench` 对任意手工输入的 PlanRun ID 查询投影**：超出方案「选定根任务 / 展开根树」触发条件且会扩大 V1 请求面；仅在具体根任务上下文查询。

## Verification

- **前端定向测试 + 类型检查**：`cd frontend && npx vitest run src/components/delivery/V2DeliveryWorkbench.test.tsx src/components/delivery/V2DeliveryExportDialog.test.tsx src/components/issues/HandoffWorkbench.test.tsx src/pages/execution/PlanRunDetailPage.test.tsx src/pages/issues/IssueTrackerPage.test.tsx && npx tsc --noEmit` → **5 files / 85 tests passed**，`tsc --noEmit` 0 error；
- **改动文件 lint**：`cd frontend && npx eslint src/components/delivery/V2DeliveryWorkbench.tsx src/components/delivery/V2DeliveryWorkbench.test.tsx src/components/delivery/V2DeliveryExportDialog.tsx src/components/delivery/V2DeliveryExportDialog.test.tsx src/components/issues/HandoffWorkbench.tsx src/components/issues/HandoffWorkbench.test.tsx src/pages/execution/PlanRunDetailPage.tsx src/pages/execution/PlanRunDetailPage.test.tsx --max-warnings 0` → 通过；
- **静态守卫**：`.venv/bin/python -m pytest tests/test_frontend_filter_workbench_guard.py -q` → **8 passed**；`.venv/bin/python tools/dev/check-internal-ip-leak.py --check` → 通过（无真实内网主机地址）；
- **快速门禁**：`.venv/bin/python scripts/run_gates.py check:quick` → **19 gates 全绿**（eslint / tsc / knip / layering / sync-db-ratchet / openapi-drift / tool-manifest 等）；
- **禁改文件核对**：`git diff origin/main...HEAD -- backend/ frontend/src/utils/api/types.ts frontend/src/utils/api/v2Client.ts frontend/src/hooks/useSocketIO.ts` 为空；
- **隔离预览栈 `stp-ui-review`**（`up --sha ec158cca7`）：
  - 仓库探针 `tools/dev/ui_review_probe.mjs` 因仍指向旧路由 `/plan-runs`（当前路由为 `/execution/plan-runs`）及旧设备快捷视图控件，在等待「执行记录」时超时失败；按派单要求未修改仓内探针，改为仓外临时脚本 `/tmp/ui-review-u4-probe.mjs` 使用同款 Playwright 内核核验；
  - 在 `precision` 亮/暗双主题 × `1440×900` / `1280×800` 双视口下覆盖 `/`、`/hosts`、`/devices`、`/storage`、`/execution/plan-runs`、`/execution/plan-runs/1?section=delivery`、`/issue-tracker?tab=handoff`、`/issue-tracker?rootRun=1` 共 **32 组检查**：全部 `docOverflow === 0`、筛选控件高度差 ≤2px、设备快捷视图「全部设备 ↔ 需关注」往返通过；V1 预览全程 `v2SurfaceCount === 0` 且 V2 交付工作台未挂载（证明现网 V1 零影响与 `rootRun` 根树投影 v1 回退）；
  - 产出 32 张截图并人工审阅关键状态（`precision_{light,dark}_plan_run_delivery_{1440,1280}.png`、`precision_{light,dark}_handoff_{1440}.png`、`precision_{light,dark}_handoff_root_{1440,1280}.png`），布局与既有 V1 卡片无异常；
  - 预览验收后已运行 `.venv/bin/python tools/dev/ui_review_env.py down`，确认 `stp-ui-review` 容器/卷/网络全部移除。

## Revisit

- `stp-ui-review` 预览栈默认 `STP_V2_*=0` 且未造 V2 根任务树数据，本单元实机预览实际覆盖现网 V1 零影响、V1 回退与布局无溢出；`V2DeliveryWorkbench` / `V2DeliveryExportDialog` 在 V2 开启态（`STP_V2_*=1` + `VITE_V2_WS_ENABLED=1`）的真实浏览器视觉/交互与实时事件联调按 #4576 §5 在 `15.201` L4 验收执行。
- `tools/dev/ui_review_probe.mjs` 的路由表与设备快捷视图选择器已落后于现行路由/控件（本单元未越界修改），后续维护者应单独修复探针。
- 当前 `V2DeliveryWorkbench` 通过 `useAuthSession` 获取角色以决定是否展示 admin `force=true` 强撤选项；若后续统一由服务端下发能力标记，可替换该查询。
