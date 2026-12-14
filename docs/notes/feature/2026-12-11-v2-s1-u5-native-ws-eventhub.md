# V2-S1-U5：FastAPI 原生 WS/SSE + NATS EventHub + `useRealtimeV2.ts`（ADR-0078 D2）

Status: implemented
Class: feature

日期：2026-12-11
关联决策：[ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)（D2）、[ADR-0024](../../adr/ADR-0024-browser-session-security-hardening.md)（会话与 Origin 安全基线）、[ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)

## Decision

落地 V2 无状态多实例 UI 实时推流通道（全部默认关闭，零影响现网 `/socket.io/` 与 V1 页面）：

1. **后端无状态扇出中枢（`backend/realtime/event_hub.py`）**：
   - 位于 `backend.realtime` 层（不依赖 `fastapi`/`starlette`/`backend.services`，遵循 `.importlinter` C1）；
   - 当 NATS 已连接时以广播模式（`queue=""`）订阅核心主题 `<prefix>.>`（默认 `stp.ui.>`），任一控制面实例发布增量事件即可零粘性扇出至全部实例；未启用 NATS 或 NATS 瞬时异常时自动降级本地扇出；
   - 房间名严格白名单（`global` / `fleet:devices` / `plan_run:<id>` / `job:<id>` / `host:<id>` / `device:<serial>` / `console:<id>`）并无损编码 NATS 主题段；单连接施加房间上限（`STP_V2_WS_MAX_ROOMS_PER_CONN=32`）与有界队列 drop-oldest 背压（`STP_V2_WS_SEND_QUEUE_SIZE=256`）。
2. **纯异步原生 WS 与代理兼容 SSE 端点（`backend/api/routes/ws_v2.py` + `backend/services/auth_session.py`）**：
   - 提供 `WS /ws/v2/dashboard` 与 `GET /api/v2/events/stream`，由 `STP_V2_WS_ENABLED`（默认 `0`）统一门控；
   - 完整继承 ADR-0024 / `#904` / `#903`：强制服务端 Origin 白名单校验（拒绝 `Origin: null` 与非白名单来源，WS 在 `accept()` 前拒握、SSE 返回 HTTP 403），纯异步 `AsyncSessionLocal` + `authenticate_token_async` 执行签名/`expected_type="access"`/exp/PK/`is_active`/`token_version` 全链路校验；不引入同步 DB 调用、不接受 `?token=` query、不设静态 `WS_TOKEN` 旁路、不在 `TESTING=1` 下放行匿名连接；
   - 保持 `backend/main.py` 的 `socketio.ASGIApp(sio_server, _fastapi_app)` 过渡共存不变量不变。
3. **前端兼容 Hook 与增量缓存补丁（`frontend/src/hooks/useRealtimeV2.ts`）**：
   - 由 `VITE_V2_WS_ENABLED`（默认 `false`）门控，与 `useSocketIO.ts` 并存；
   - 提供 `applyRealtimeDeltaPatch()` 直接按字段级 delta patch 更新 TanStack Query 缓存（`dashboard-summary` / `devices` / `plan-run` / `plan-run-devices`），继承单例引用计数、30s 空闲断连、`disconnectRealtimeV2()` 登出与 401 清理（已接入 `main.tsx` 与 `AppShell.tsx`）、有界 Cookie 刷新恢复（最多 2 次，且仅在 `ws.onopen` 成功后清零计数避免死循环）及指数退避重连。

## Alternatives

- **备选 A：在现有 `socketio_server.py` 上直接叠加 Redis Adapter 替代方案**——放弃。无法消除 `python-socketio` 专有帧协议与 `socketio.ASGIApp` 包装复杂度，也与 ADR-0078 D2 既定方向冲突。
- **备选 B：每次重连订阅 `plan_run:<id>` 时查询 PG 校验实体存在性**——放弃。V2 房间已受严格正则白名单与单连接 32 房间上限有界约束，断开立即释放空房间桶，避免重连风暴放大 PG 读压。

## Verification

- 后端单测 + 隔离 PG 16 异步鉴权/WS/SSE 测试 + `8.31` 真实 NATS 双实例扇出实测：`backend/tests/test_event_hub_and_ws_v2.py`；
- 前端 Vitest 单测：`frontend/src/hooks/useRealtimeV2.test.tsx`；
- 全套质量门禁：`scripts/run_gates.py check:quick`（含 `sync-db-ratchet`、`layering`、`inner-imports`、`env-inventory`、`gov-surface`）、`check-internal-ip-leak.py`、`check_invariant_diff.py`、`collapse-blank-pollution.py --check`。

## Revisit

- 竖切 4（`V2-S4`）将所有页面迁入 `useRealtimeV2.ts` 并开启 `STP_V2_WS_ENABLED=1` / `VITE_V2_WS_ENABLED=1` 后，物理移除 `python-socketio`、`socket.io-client` 与 `socketio.ASGIApp` 包装层，并经 `ui-preview-review` + Playwright 完成全页面真浏览器验收。
