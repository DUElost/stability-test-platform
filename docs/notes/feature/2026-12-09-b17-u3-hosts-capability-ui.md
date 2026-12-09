# B17-U3 主机能力列表投影、批量热更新收敛与 /hosts 前端收编

Status: proposed
Class: feature

## Decision

按 [ADR-0071](../../adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md) v1.0 与 `#4392` **v1.2**（含 `#4392#issuecomment-7549925383`）实施批次 B17 最终交付单元 **B17-U3**，打通列表只读能力投影、`batch_hot_update.py` 双轨道收敛等待与 `/hosts` 前端能力矩阵/策略编辑/受控回退/热更新预检并收编独立「刷机前置」入口：

- **批量热更新 CLI 双轨道能力收敛与退出码门禁**：在 [`backend/scripts/batch_hot_update.py`](../../../backend/scripts/batch_hot_update.py) 为 HTTP（`_hot_update_http`）与 `--direct`（`_hot_update_direct`）两条路径接入能力评估/收敛、RunConsole 终态等待（`_wait_http_capability_console` / `_wait_direct_capability_console`，等待 `capability_console_run_id` 执行完毕并在之后核对策略矩阵确认状态）及分项汇总输出（`partial_failed` / `blocked` / `pending_verify`）。存在 `partial_failed`、`blocked` 或未显式放行的 `pending_verify` 时默认返回非零退出码；提供 `--ignore-capabilities`（别名 `--code-only`）与 `--allow-pending-verify` 显式运维开关，以及 `--capability-timeout` / `--capability-poll-interval` 参数，同时保持 `seed_and_smoke.py` 对 `POST /api/v1/hosts/{id}/hot-update` 的 200 响应兼容。
- **`/hosts` 列表只读能力投影**：在 [`backend/services/host_inventory_query.py`](../../../backend/services/host_inventory_query.py) 新增纯只读批量查询 `load_host_capability_summaries`（零 DML），在 `_load_base_host_outs`、`build_host_out_readonly`、`list_hosts` 与 `_host_to_out`（[`backend/api/routes/hosts.py`](../../../backend/api/routes/hosts.py)）批量回填 `HostOut.capabilities`（按 `HOST_CAPABILITIES` 顺序填充 `usb_net` / `flash` 摘要），确保 50 台主机 `projection=list` JSON 载荷严格 `< 100 KiB` 并保留 `HostSelectionPreviewOut.flash_prereqs_count` 兼容字段。
- **前后端契约闭合**：在 [`frontend/src/utils/api/types.ts`](../../../frontend/src/utils/api/types.ts)、[`frontend/src/utils/api/hosts.ts`](../../../frontend/src/utils/api/hosts.ts) 与 [`frontend/src/utils/api/index.ts`](../../../frontend/src/utils/api/index.ts) 补齐 `HotUpdateResult` 冻结字段（`ok` / `converged` / `code_status` / `capability_status` / `capability_console_run_id` / `capability_room` / `capability_outcomes`）及 `hostCapabilities` 客户端（`get` / `updatePolicy` / `converge` / `status` / `rollback`），并在 [`tests/test_api_response_shape_contract.py`](../../../tests/test_api_response_shape_contract.py) 将 `HostCapabilitySummaryOut` / `HostCapabilityStatusOut` / `HostCapabilitiesMatrixOut` / `HostCapabilityOutcomeOut` 纳入 `_MODEL_PAIRS` 对拍守卫（同步从 `_MODEL_UNREGISTERED` 移除 `HostCapabilitiesMatrixOut` / `HostCapabilityStatusOut`）。
- **`/hosts` 能力矩阵、抽屉交互、热更新预检与旧按钮收编**：
  - 在 [`frontend/src/components/network/ExpandableHostTable.tsx`](../../../frontend/src/components/network/ExpandableHostTable.tsx) 展示每主机 `usb_net`（「供网」）与 `flash`（「刷机」）能力摘要徽标并移除行内独立「刷机前置」按钮；在 [`frontend/src/components/host/HostDetailDrawer.tsx`](../../../frontend/src/components/host/HostDetailDrawer.tsx) 承接能力矩阵明细、逐能力策略表单编辑（`PUT /capabilities/{cap_id}/policy`）、`dry_run` 预检/收敛（`POST /capabilities/converge`）、复用 `LiveConsole` 展示 `RunConsole` 执行态，以及受控配置回退（`POST /capabilities/{cap_id}/rollback`，界面明示「仅回退远端配置，不改写 DB 策略 target_state；若需停止下次收敛请同步调整策略」）。
  - 在 [`frontend/src/components/host/HostHotUpdateConfirmDialog.tsx`](../../../frontend/src/components/host/HostHotUpdateConfirmDialog.tsx)（复用 `api.networkSupply.listSessions({ host_id, source: 'manual' })`）与 [`frontend/src/pages/hosts/bulkHotUpdate.ts`](../../../frontend/src/pages/hosts/bulkHotUpdate.ts) 补齐单机/批量热更新前手动供网会话阻塞提示、`capability_console_run_id` RunConsole 终态等待、无 ID `partial_failed` / `blocked`（如 `MISSING_MANAGEMENT_CREDS`）及 `pending_verify` 明细展示；[`frontend/src/hooks/useHostOperations.ts`](../../../frontend/src/hooks/useHostOperations.ts) 与 [`frontend/src/components/host/HostOperationPanel.tsx`](../../../frontend/src/components/host/HostOperationPanel.tsx) 同步承接双路径收敛汇总状态；[`frontend/src/components/host/HostBulkActionBar.tsx`](../../../frontend/src/components/host/HostBulkActionBar.tsx) 与 [`frontend/src/pages/hosts/HostsPage.tsx`](../../../frontend/src/pages/hosts/HostsPage.tsx) 移除 `host-bulk-flash-prereqs` 按钮，收编为统一能力勾选批量收敛动作（不新建顶层页面，不恢复 `host-resources`）。

## Alternatives

- 将 `/hosts` 列表能力摘要放在前端按行懒请求 `GET /capabilities`：会引入列表 N+1 请求与首屏闪烁；改为在 `host_inventory_query.py` 与 `hosts.py::list_hosts` 通过 `load_host_capability_summaries` 批量只读加载 `HostCapabilitySummaryOut`。
- 在移除 `host-bulk-flash-prereqs` 时同步删去 `BulkActionCounts.flashPrereqs` 字段：会波及 scope 外的共享UI单测类型（`bulk-action-bar.test.tsx`）及后端 `HostSelectionPreviewOut.flash_prereqs_count` 兼容契约；改为保留可选字段向后兼容而仅在主机列表与批量栏 UI 收编按钮入口。
- 在受控配置回退弹窗中自动改写 `target_state`：违反 ADR-0071 对策略与远端动作解耦的约束；保留纯回退动作并在 UI 中显式提示操作者如需停止下次热更新再次收敛需同步调整策略。

## Verification

- 后端与前后端契约全量回归：`unset TEST_DATABASE_URL && TESTING=1 JWT_SECRET_KEY=test-secret .venv/bin/python scripts/run_pytest.py tests/test_api_response_shape_contract.py tests/test_frontend_api_types_sync.py tests/test_frontend_bulk_selection_guard_2614.py tests/test_frontend_filter_workbench_guard.py backend/tests/test_batch_hot_update.py backend/tests/test_seed_and_smoke.py backend/tests/api/test_hosts.py backend/tests/api/test_hosts_b2_2_pagination_facets_496.py backend/tests/api/test_b17_u2_host_capabilities_api.py backend/tests/services/test_host_updater.py -q`：**187 passed in 202.79s**（0 failed, 0 skipped；覆盖 `HostCapabilitySummaryOut` / `HostCapabilityStatusOut` / `HostCapabilitiesMatrixOut` / `HostCapabilityOutcomeOut` `_MODEL_PAIRS` 契约对拍、`batch_hot_update.py` 双路径退出码/开关、`seed_and_smoke.py` 兼容、`/hosts` `projection=list` < 100 KiB 与零 DML 只读回填、B17-U2 能力 API 与前端静态守卫）。
- 前端类型检查、Lint 与 Vitest 回归：`npm --prefix frontend run type-check`（0 错误）、`npx eslint --max-warnings 0 ...`（0 错误/警告）与 `npx vitest run` 11 个相关测试文件：**Test Files 11 passed (11), Tests 140 passed (140)**。
- 隔离预览（`ui-preview-review`）Playwright 实机截图核验：在 `1440x900` 与 `1280x800` 视口下核验 `/hosts` 列表能力徽标、`HostBulkActionBar`（`host-bulk-capabilities-converge` 存在且 `host-bulk-flash-prereqs` 与行内独立「刷机前置」按钮均已移除）、`HostHotUpdateConfirmDialog` 预检提示及 `HostDetailDrawer` 能力矩阵与 `usb_net` 策略编辑展开态，实测 `docOverflow=0`、无重叠/裁切、登录后 `console.error=0` / `pageerror=0`；预览栈已执行 `ui_review_env.py down` 清理销毁。
- 快速门禁：`unset DATABASE_URL && .venv/bin/python scripts/run_gates.py check:quick`：**全部门禁通过**（`schema-at-head` 因未设置 `DATABASE_URL` 按常规跳过）。

## Revisit

- 若后续引入第三方主机能力（除 `usb_net` / `flash` 外），可复用 `HostDetailDrawer` 通用策略表单渲染框架扩展配置字段，无需改动 `HotUpdateResult` 冻结响应契约。
- 当 `HostSelectionPreviewOut.flash_prereqs_count` 完成全仓调用方下线窗口后，可在独立清理 slice 中移除可选兼容字段 `BulkActionCounts.flashPrereqs`。
