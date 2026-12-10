# ADR-0078：V2 前端 OpenAPI 自动类型生成、原生 WS/SSE 增量推流与六阶段工作台

- 状态：**Accepted** v1.0（2026-12-09 Owner 定型保留现代 React 底座、消除手写类型与轮询债并围绕六阶段工作台重构交互，2026-12-10 正式立项定稿）
- 优先级：P1
- 目标里程碑：M8
- 日期：2026-12-10
- 版本记录：
  - v1.0（2026-12-10）：初版定稿，确立 FastAPI OpenAPI 3.1 自动生成前端 TypeScript 类型与客户端、FastAPI 原生 WebSocket/SSE 增量推送替代 `python-socketio` 与全量轮询，以及六阶段积木式工作台交互契约。
- 决策者：Owner（2026-12-09 裁决拍板）；起草：Antigravity（本地工作面）
- 标签：前端架构, OpenAPI, WebSocket, 六阶段工作台, V2宪章
- 归属域：semantic-ownership frontend-feature-expansion
- 关联：
  [`2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)（§10.2–§10.5）；
  [ADR-0006](./ADR-0006-realtime-communication-rest-plus-websocket.md)、[ADR-0013](./ADR-0013-frontend-feature-expansion.md)（实时通信与前端功能扩展，由本 ADR 在 V2 路径修订）；
  [ADR-0024](./ADR-0024-browser-session-security-hardening.md)（Web 会话安全：HttpOnly Cookie、SameSite、CSRF 与 Origin 白名单，完整继承）；
  [ADR-0073](./ADR-0073-v2-six-stage-workflow-and-execution-model.md)、[ADR-0074](./ADR-0074-v2-control-plane-async-nats-jetstream.md)、[ADR-0077](./ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)。

---

## 1. 背景

平台前端已具备现代底座（React 19 + TypeScript 5 + Vite 8 + Tailwind CSS 4 + Radix UI + TanStack Query v5 / Virtual），无需更换框架，但存在三项突出的维护与性能痛点：

1. **手写类型巨石漂移**：`frontend/src/utils/api/types.ts` 已膨胀至 3,941 行，后端 Pydantic v2 Schema 每次增改都需人工同步手写 TS 接口，维护成本高且易产生前后端字段漂移；
2. **`socket.io-client` 与重型全量轮询并存**：前端依赖 `python-socketio` 专有协议与多处 30s 周期大载荷轮询（单次可达 194 KB），既增加服务端 ASGI 挂载复杂度又限制无状态水平扩展；
3. **编排与收口体验未对齐六阶段直觉**：现行编辑页围绕三段式扁平步骤列表组织，缺少刷机/前置/启动/三轨循环/后置三分与根树三维交付态的一等视觉表达。

---

## 2. 决策

> 以下 D1–D4 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 OpenAPI 3.1 唯一源头与自动生成前端类型

1. 平台必须以 FastAPI 导出的 OpenAPI 3.1 文档（`contracts/openapi/openapi.json`）作为前后端 HTTP API 契约的唯一机器真源，使用 `openapi-typescript` 自动生成 `frontend/src/utils/api/generated/schema.d.ts` 与轻客户端 `frontend/src/utils/api/v2Client.ts`。
2. 所有新增 V2 后端端点（对象存储预签名、根任务树三维投影、六阶段 Plan、双平台 JIRA 交付等）在前端**必须**直接引用自动生成类型，不得在 `frontend/src/utils/api/types.ts` 中新增手写副本。
3. CI 质量门禁必须接入 `openapi-drift` 检查：当后端 Pydantic v2 Schema 或路由契约变更而未同步刷新 `contracts/openapi/openapi.json` 与 `schema.d.ts` 时，门禁必须失败拦截。
4. 存量 `frontend/src/utils/api/types.ts` 必须按域逐步改为重导出生成类型别名并在竖切 4 物理退役手写定义。

### D2 FastAPI 原生 WebSocket / SSE 增量推流（替代 `python-socketio`）

1. 控制面必须提供原生 WebSocket 端点 `WS /ws/v2/dashboard`（及代理兼容备选 SSE 端点 `GET /api/v2/events/stream`），底层经 `backend/realtime/event_hub.py` 订阅 NATS 主题（`stp.ui.<room>`）实现无状态多实例扇出。
2. 原生 WebSocket / SSE 握手必须完整继承 ADR-0024 与 `#904` 安全不变量：强制服务端 Origin 白名单校验与异步 HttpOnly Cookie / Bearer 鉴权，不得引入静态万能旁路或阻塞事件循环的同步 DB 鉴权调用。
3. 前端必须提供兼容 Hook `frontend/src/hooks/useRealtimeV2.ts`，直接以字段级 delta patch 更新 TanStack Query 缓存（消除 30s 全量列表重拉），同时保留既有的 401 Cookie 刷新恢复、有界指数退避重连、空闲自动断连与登出强制清理行为。
4. 过渡期内 `/socket.io/` 与 `/ws/v2/dashboard` 通过特性开关（`VITE_V2_WS_ENABLED`）并存；全部页面切入原生 WS 后（竖切 4），必须移除 `python-socketio`、`socket.io-client` 及 `socketio.ASGIApp` 包装层。

### D3 六阶段积木式工作台与分级中止交互

1. 竖切 4 前端测试方案编辑与任务详情重构必须围绕六阶段工作流（ADR-0073）1:1 视觉建模：
   - 方案编排页提供「1. 刷机（支持内置或独立级联链） / 2. 测试前置 / 3. 测试启动 / 4. 循环（4A 进程监控 + 4B 日志筛选 + 4C 自定义脚本循环） / 5. 测试后置（5A 解除 / 5B 收取 / 5C 清理）」六段式视图；
   - 根任务树详情页直观展示 `执行态 × 日志收敛态 × 交付态` 三维进度与主机日志缺口，并按后端强门禁联动「生成预览 / 导出至 15.4」按钮；
   - 强制中止弹窗必须默认执行「保留有界 30s 5A 解除（跳过 5B 收取）」，仅当用户完成显式二次强确认才发送 `skip_disarm=true`。

### D4 保留既有现代技术栈与浏览器验收红线

1. 前端必须继续保留 React 19、TypeScript、Vite、Tailwind CSS、Radix UI 与 TanStack Query/Virtual，不得引入第二套并行前端框架或重量级全局状态容器。
2. 涉及交互、布局、WebSocket 鉴权握手与下载行为的前端变更，实施者必须继续遵守 `docs/development/testing.md` §4，经隔离预览与真实浏览器（Playwright）完成验收，不得仅以 jsdom 单测替代。

---

## 3. 备选方案与权衡

- **备选 A（全量迁移前端至 Next.js / Vue / Svelte）**：不采用。现行 React 19 + Vite + TanStack 技术栈完全现代且无性能短板，重写框架只会增加巨额无收益返工。
- **备选 B（继续手工维护 `types.ts` 与 `socket.io-client`）**：不采用。3,941 行手写类型是持续维护债，`python-socketio` 阻碍控制面移除粘性会话与简化 ASGI 栈。

---

## 4. 影响与修订边界

- **修订的既有 ADR**：`ADR-0006`（实时推流由 Socket.IO 升级为 FastAPI 原生 WebSocket/SSE + NATS EventHub）、`ADR-0013`（功能模块演进至六阶段工作台与根树交付页）。
- **语义归属表升级**：`docs/design/2026-semantic-ownership.md` 中 `frontend-feature-expansion` 行由 `TBD` 正式升格为本 ADR 实锚。

---

## 5. 落地与验证

- **竖切 1（`V2-S1`）**：落地 `event_hub.py`、`ws_v2.py`、`useRealtimeV2.ts`、`export_openapi.py`、`schema.d.ts`、`v2Client.ts` 与 `openapi-drift` 门禁，并经 `ui-preview-review` 真实浏览器核验 WS 鉴权与增量推送；
- **竖切 4（`V2-S4`）**：上线六阶段工作台与根树交付页，物理移除 `socket.io-client` 与手写 `types.ts` 冗余定义。

---

## 6. 关联实现与文档

- 总纲设计：[`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)
- 前端安全基线：[ADR-0024](./ADR-0024-browser-session-security-hardening.md)
- UI 治理契约：[`docs/design/2026-11-23-frontend-ui-governance-contract.md`](../design/2026-11-23-frontend-ui-governance-contract.md)
