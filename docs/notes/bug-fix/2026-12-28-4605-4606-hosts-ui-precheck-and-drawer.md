# 主机管理面批量热更新预检分片、并发限流门控与能力抽屉 409/VPN 闭环修复

Status: implemented
Class: bug-fix

关联单据：`Closes #4605`、`Refs #4606, #4611`（`#4611` 第二梯队独立单元 `T2-5b`）。
相关记录：[`2026-12-21-bulk-hot-update-rate-limit.md`](./2026-12-21-bulk-hot-update-rate-limit.md)（承接其批量热更新预检与 429 门控演进，不改写历史决定）。

## Decision

针对 `#4605 §2` 与 `#4606 #5` 暴露的前端主机运维面缺陷，在不改动后端与 `frontend/src/utils/api/types.ts` / `schema.d.ts` 的前提下，仅在前端主机页与能力抽屉范围收口：

1. **批量热更新预检按后端 `max_length=500` 分片与完整计数/文案同步（`#4605 §2`）**
   - 在 `frontend/src/pages/hosts/bulkHotUpdate.ts` 新增常量 `HOT_UPDATE_PRECHECK_CHUNK_SIZE = 500` 与纯分片函数 `chunkItems`；`frontend/src/pages/hosts/HostsPage.tsx` 的 `handleSelectedHotUpdate` 按 500 台顺序分片调用 `api.hosts.hotUpdatePrecheck`，实时推进预检进度并合并全部 `eligible` 与 `skipped`。
   - `HostsPage.tsx` 预检汇总计数与确认/零可用提示补计 `reason === 'retired'`；`BULK_HOT_UPDATE_SKIP_LABEL.manual_network_session` 与 `HostsPage.tsx` 提示文案同步为「未释放供网会话（含手动/Job 残留）」，衔接 `#4662` 对全源未释放供网会话的拦截语义。
   - 核实全仓零生产调用方后，移除 `bulkHotUpdate.ts` 中的死代码 `precheckBulkHotUpdate` 及其私有辅助函数 `mapConcurrent`、冗余类型导入，并同步清理 `bulkHotUpdate.test.ts` 中仅测试该死代码的陈旧用例。

2. **并发批量热更新限流门控追踪最晚解除时间戳（`#4605 §2`）**
   - `frontend/src/hooks/useHostOperations.ts` 的 `scheduleRateLimitWait` 改用单调解除时间戳 `rateLimitUntilMs` 与门控游标 `rateLimitCursorMs`，在同一门控 promise 的循环中持续等待直至到达最晚解除时间；当并发 worker 在已有较短门控期间收到更长 `Retry-After` 时延长门控，收到更短 `Retry-After` 时不缩短现有门控；同时兼容真实/假时钟与测试注入的不推进墙钟的 `rateLimitWaitFn`。

3. **`HostDetailDrawer` 409 `LiveConsole` 自动附着、回滚文案与 `vpn` 出口配置闭环（`#4606 #5`）**
   - `frontend/src/components/host/HostDetailDrawer.tsx` 新增 `extractConflictConsoleRunId`，统一经 `toApiError(err)` 判断 `status === 409` 并从 `details.console_run_id` / `responseData` 提取 `console_run_id`，恢复收敛与回滚 409 冲突时的 `LiveConsole` 自动附着与轮询（移除失效的 `ax?.response?.status` 读取）。
   - 更新受控回退确认框与启动提示文案，如实反映 `#4542` 后端在回退成功后按快照同步恢复对应 DB 策略与 `target_state` 的行为。
   - 勾选 `vpn` 出口时在 `usb_net` 策略编辑器内展示 `egress_profiles.vpn` 配置面板（固定网桥 `br-stpusb-vpn`，支持子网 CIDR、上游 DNS、可选上行网卡、可选 VPN 网关 IP 与 `local_dns_forward`，并回填已有策略配置），在提交前按与后端同源的 RFC 1918 `/16–/29`、单播 IPv4 及 `direct`/`vpn` 子网不重叠规则拦截缺失或非法输入，杜绝盲目提交触发 422。

涉及文件：
- `frontend/src/pages/hosts/HostsPage.tsx`
- `frontend/src/pages/hosts/bulkHotUpdate.ts`
- `frontend/src/hooks/useHostOperations.ts`
- `frontend/src/components/host/HostDetailDrawer.tsx`
- `frontend/src/pages/hosts/HostsPage.test.tsx`
- `frontend/src/pages/hosts/bulkHotUpdate.test.ts`
- `frontend/src/hooks/useHostOperations.test.ts`
- `frontend/src/components/host/HostDetailDrawer.test.tsx`

## Alternatives

- **勾选 `vpn` 时仅做提交前拦截提示、不提供表单输入**：可阻止 422，但运维人员仍无法在 UI 完成 `vpn` 出口配置；直接在抽屉内提供紧凑的 `egress_profiles.vpn` 表单并配合提交前校验，同时满足阻断 422 与可配置闭环。
- **使用 `Date.now() < rateLimitUntilMs` 轮询等待实现 `scheduleRateLimitWait`**：在单元测试注入立即 resolve 且不推进 `Date.now()` 的 `rateLimitWaitFn` 时会触发死循环；结合 `rateLimitCursorMs` 与 `Math.max(Date.now(), rateLimitCursorMs + remaining)` 可在真实时钟、假时钟与 mock 等待函数下均保持严格单调与有界终止。

## Verification

- 前端 Vitest 单测（含新增反例用例：501/1005 台分片 + `retired` 与全源供网会话汇总、并发 `Retry-After: 1s` vs `5s` 延长门控与不缩短反例、`ApiError(409)` 经 `details` 与 `responseData` 自动附着 `LiveConsole`、`vpn` 空提交拦截 / 子网重叠拦截 / 合法 `egress_profiles` 提交与既有配置回填、回滚文案更新）：
  - `cd frontend && npx vitest run`
- 前端类型、ESLint 与生产构建：
  - `cd frontend && npm run type-check`
  - `cd frontend && npx eslint --max-warnings 0 src/pages/hosts/HostsPage.tsx src/pages/hosts/bulkHotUpdate.ts src/pages/hosts/bulkHotUpdate.test.ts src/pages/hosts/HostsPage.test.tsx src/hooks/useHostOperations.ts src/hooks/useHostOperations.test.ts src/components/host/HostDetailDrawer.tsx src/components/host/HostDetailDrawer.test.tsx`
  - `cd frontend && npm run build`
- 真实浏览器（无头 Chromium + Playwright，加载本地构建产物并拦截 `/api/v1/**`）：在 `1440×900` 与 `1280×800` 双视口实测 `docOverflow === 0`、VPN 配置面板零溢出与无裁切、空提交零 PUT 拦截、合法 `egress_profiles` PUT 提交、回滚文案展示及真实 Axios 409 自动附着 `RunConsole`。
- 仓库快速门禁：
  - `./scripts/project_python.sh scripts/run_gates.py check:quick`

## Revisit

- 待 `#4683` 合入及 `#4689` Tier 2 清理窗口统一收敛 `frontend/src/utils/api/types.ts` 后，可将 `HostDetailDrawer.tsx` 内 `egress_profiles` 的局部结构类型直接对齐到 OpenAPI 生成物。
- 若后续后端将 `hot-update-precheck` 的 `manual_network_session` 枚举升级或拆分为独立 `job_network_session` 原因，届时同步补充 `BULK_HOT_UPDATE_SKIP_LABEL` 与前端分项汇总。
