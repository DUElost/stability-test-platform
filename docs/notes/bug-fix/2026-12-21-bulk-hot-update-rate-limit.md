# 批量热更新 429 雪崩根治与 UI 限流保险丝调优

Status: implemented
Class: bug-fix

## Decision

78 台主机在 UI 执行全量安全批量热更新时，曾出现「成功 47 台、跳过 0 台、失败 31 台（`Rate limit exceeded. Try again in 31 seconds.`）」。根因是三层放大叠加上过低的默认 UI 限流桶（`300 / 60s`）：

1. **批量预检 `2N` 扇出**：前端 `precheckBulkHotUpdate` 对每台主机串行发 `GET /hosts/{id}` 与 `GET /network-supply/sessions?host_id={id}&source=manual`，78 台在预检阶段即消耗 `156` 次请求。
2. **执行期每台完成触发 `2N` 前缀重拉**：`HostsPage` 的 `onTerminal` 对每台完成的主机调用 `invalidateQueries(['hosts'])`，前缀匹配同时重拉 `GET /hosts` 与 `GET /hosts/facets`（47 台再消耗 `47 × 3 = 141` 次），叠加页面轮询在 ~29 秒内触顶 300 次。
3. **429 无退避重试 + `ApiError` 状态读取缺口**：`useHostOperations` 未对 `429 / Retry-After` 做协调退避，且 `extractHttpStatus` / `extractHotUpdateConflict` 只读原始 axios `err.response`，未兼容 `apiClient` 拦截器抛出的 `ApiError.status` / `ApiError.details` / `ApiError.originalError`。
4. **UI 限流桶阈值过紧且无法关闭**：内网单机多标签页与批量运维易触发 `300 / 60s`（5 req/s），且旧实现 `len >= max_requests` 设 `0` 会阻断全部请求。

本次按最小闭环方案同步收口两端：

1. **新增批量热更新只读预检接口 `POST /api/v1/hosts/hot-update-precheck`**（`require_admin`，`backend/services/host_inventory_query.py::precheck_hosts_for_hot_update`）：复用 `ACTIVE_JOB_STATUSES`、`MANUAL_BLOCKING_SESSION_SOURCES`、`UNRELEASED_NETWORK_SESSION_STATUSES` 与 `derive_agent_installed` 统一判据，单次 HTTP 请求 + 常数次（至多 3 次）SQL 查询完成全部目标主机预检；OpenAPI 契约与 `schema.d.ts` 按 ADR-0078 同步生成，前端客户端直接从生成类型派生。
2. **消除批量执行期逐台全前缀失效**：`HostOpTerminalEvent` 透传 `batchSize`，`HostsPage` 在多机批量热更新（`batchSize > 1`）期间跳过逐台 `invalidateQueries(hostKeys.list())`，由 10s 定时轮询与批末既有的统一刷新承担状态收敛（单机热更新行为不变）。
3. **批量热更新增加共享 `429 / Retry-After` 退避重试并兼容 `ApiError`**：`startHotUpdateBatch` 遇到 `429` 时解析 `Retry-After` 头（回退解析秒数或 5s，上限 65s），在并发 worker 间共享单次等待门闩，有界重试最多 2 次；同时修复 `extractHttpStatus` / `extractHotUpdateConflict` / `extract409ConsoleId` 对 `ApiError` 形状的兼容。
4. **UI 限流桶调整为兜底保险丝并支持 `<= 0` 关闭**：`STP_UI_RATE_LIMIT_REQUESTS` 默认值由 `300` 上调至 `3000`（50 req/s，保留对无限循环等异常风暴的保护，不误伤正常多标签与批量运维）；`RateLimiter` 与 `RateLimitMiddleware` 对 `<= 0` 明确放行且不写入 IP 跟踪表。

## Alternatives

- **仅在部署 env 调大 `STP_UI_RATE_LIMIT_REQUESTS` 不改热更新**：否决——仍保留 `78 × 2` 次预检 HTTP/DB 往返与执行期 `2N` 整页重拉，未消除请求放大本质，且 `ApiError` 下 409/429 识别缺陷仍在。
- **直接默认关闭 UI 全局限流（默认 `0`）**：暂不采用——保留 `3000/60s` 作为防前端死循环或失控脚本打满单进程 uvicorn / PG 连接池的保险丝，同时允许通过 `STP_UI_RATE_LIMIT_REQUESTS=0` 按环境显式关闭。
- **扩展 `POST /api/v1/hosts/selection-preview` 承载热更新预检**：否决——`selection-preview` 按筛选条件冻结跨页集合，而热更新预检面向用户最终勾选的精确 `host_ids`（可能来自单页手选或跨页冻结后部分取消），拆出独立只读端点职责更清晰。

## Verification

- 后端单测与 API 契约测试（经 `scripts/run_pytest.py` cgroup 内存保护，隔离 testcontainers PG）：
  - `backend/tests/test_rate_limiter.py`（含 `3000` 默认值、`<= 0` 关闭放行、中间件旁路回归）
  - `backend/tests/api/test_hosts.py`（`TestHostHotUpdatePrecheckBatch`：覆盖全部跳过原因、去重保序、403/422、常数次 SQL 断言，及既有主机测试集）
- 前端类型与单测：
  - `npm --prefix frontend run type-check`
  - `vitest`: `useHostOperations.test.ts`（含 `ApiError` 形状 429 退避重试、耗尽报错、409 识别与 `batchSize`）、`HostsPage.test.tsx`（单请求预检零 `getDetail`、多机批量不触发逐台 `listPage`/`facets` 重拉）、`bulkHotUpdate.test.ts`
- 契约与本地门禁：
  - `tools/dev/export_openapi.py --check --require-live --require-ts`
  - `tools/dev/env_inventory.py --check`
  - `scripts/run_gates.py check:quick`

## Revisit

- 其余前端 N+1 批量交互（如 `DevicesPage` 批量改标签、`HostsPage` 跨页补拉详情与批量删除）与 `PlanRunDetailPage` 门禁期 3s 多查询并行轮询仍存在请求放大空间，可在后续体验/性能专项中按同样模式合并或节流。
- `QueryProvider` 全局默认 `retry: 1` 目前对 `429` 也会立即重试一次；若后续仍观测到普通页面轮询触限放大，可单独收口为跳过 `429/4xx` 自动重试。
