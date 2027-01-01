# ADR-0078：V2 前端 OpenAPI 自动类型生成、原生 WS/SSE 增量推流与高频实时掌控面

- 状态：**Accepted** v1.2（2026-12-09 Owner 定型保留现代 React 底座与 OpenAPI/原生 WS 架构，2026-12-10 初版定稿；2026-12-21 v1.1 修订：依 `#4541` / `#4523` / `#4576` Owner 裁定，保留 ADR-0073 六阶段编排模型，摒弃重型前端编排/执行 UI 构建并明确前端高频实时掌控面，将 V1 物理退役后移至生产切量后，确立现网 V1 零影响与 `15.201` 预演边界及 `FileServerPage` 窄只读插槽授权；2027-01-01 v1.2 增补：依 Owner `8251615848` 裁定登记 D3.3 定向例外——非 admin 用户可经带 `plan_run_id` 围栏与脱敏降级的用户态 4C 产物 API 在 `V2RunMonitoringPanel` 只读查看与下载）
- 优先级：P1
- 目标里程碑：M8
- 日期：2026-12-10
- 版本记录：
  - v1.0（2026-12-10）：初版定稿，确立 FastAPI OpenAPI 3.1 自动生成前端 TypeScript 类型与客户端、FastAPI 原生 WebSocket/SSE 增量推送替代 `python-socketio` 与全量轮询，以及六阶段积木式工作台交互契约。
  - v1.1（2026-12-21）：依 Owner 2026-12-21 裁定（`#4541#issuecomment-7903519608`、`#4523#issuecomment-7903520320`、批次 `V2-S4` `#4576`）修订 D3、D1.4、D2.4 与 §5——保留 `ADR-0073` 六阶段编排模型于后端/协议/Agent/过程排障，明确摒弃高成本、低回报的重型六阶段前端编排与执行 UI 构建（原生六阶段写面触发交由 `V2-S5` 无前端 Agent API + Skill，4C 保留为 V2 独立一等切片），明确前端聚焦测试运行/分级强停/日志盲态、主机/设备/控制平面实时健康与测试结束零挂载双段交付三大高频实时掌控面；将 `python-socketio`、`socket.io-client`、`socketio.ASGIApp` 与存量手写 `types.ts` 物理退役从 `V2-S4` 后移至「整套 V2 完成并完成生产 V1→V2 切换后」的独立退役里程碑；明确现网 V1 零影响、`15.201`（原 `8.31`）预演边界及 `FileServerPage` 对 UI 治理契约 §5.2 的窄只读挂载授权。
  - v1.2（2027-01-01）：依 Owner `8251615848` 裁定（批次 `#4767` v1.2 / 子单 `#4769`），在 D3 增补第 6–11 条作为 D3.3 定向例外：允许登录态非 admin 通过带 `plan_run_id` 围栏与脱敏降级的用户态 4C 产物只读 API 获取 4C 自定义产物，并在 `V2RunMonitoringPanel` 承载 4C 只读子面板（零新增前端路由/菜单、零改 `types.ts`、非 V2 Run 零请求）。
- 决策者：Owner（2026-12-09 裁决拍板、2026-12-21 `#4541`/`#4523`/`#4576` v1.1 修订裁决）；起草：Antigravity（本地工作面）；v1.1 修订：Claude Code（批次 `V2-S4` U0）
- 标签：前端架构, OpenAPI, WebSocket, 高频实时掌控面, V2宪章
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
4. 实施者在 `V2-S4` 阶段不得向 `frontend/src/utils/api/types.ts` 追加手写类型，也不得提前删除或破坏现网 V1 消费的存量类型定义。
5. 平台必须在整套 V2 开发完成并完成生产 V1→V2 切换后的独立退役里程碑中，按域将存量 `frontend/src/utils/api/types.ts` 收敛为生成类型别名重导出并物理退役手写定义。

### D2 FastAPI 原生 WebSocket / SSE 增量推流（替代 `python-socketio`）

1. 控制面必须提供原生 WebSocket 端点 `WS /ws/v2/dashboard`（及代理兼容备选 SSE 端点 `GET /api/v2/events/stream`），底层经 `backend/realtime/event_hub.py` 订阅 NATS 主题（`stp.ui.<room>`）实现无状态多实例扇出。
2. 原生 WebSocket / SSE 握手必须完整继承 ADR-0024 与 `#904` 安全不变量：强制服务端 Origin 白名单校验与异步 HttpOnly Cookie / Bearer 鉴权，不得引入静态万能旁路或阻塞事件循环的同步 DB 鉴权调用。
3. 前端必须提供兼容 Hook `frontend/src/hooks/useRealtimeV2.ts`，直接以字段级 delta patch 更新 TanStack Query 缓存（消除 30s 全量列表重拉），同时保留既有的 401 Cookie 刷新恢复、有界指数退避重连、空闲自动断连与登出强制清理行为。
4. 过渡期内，控制面与前端必须通过特性开关（`VITE_V2_WS_ENABLED` 与后端 `STP_V2_*`）保持 `/socket.io/` 与 `/ws/v2/dashboard` 并存并确保现网 V1 零影响；实施者在 `V2-S4` 阶段不得开启现网 V1 的 `STP_V2_*` 开关，也不得改动 V1 既有的 `useSocketIO` 与 `socketio_server.py`。
5. 实施者必须在 `15.201`（原 `8.31`）预演场地完成 `V2-S4` 阶段的全部 V2 实时链路与交互验证；平台必须在整套 V2 开发完成并完成生产 V1→V2 切换后的独立退役里程碑中，物理移除 `python-socketio`、`socket.io-client` 及 `socketio.ASGIApp` 包装层。

### D3 前端高频实时掌控面、分级强停与零挂载双段交付（v1.1 修订）

1. 平台必须完整保留 `ADR-0073` 六阶段编排模型（刷机 / 测试前置 / 测试启动 / 三轨循环 `4A`·`4B`·`4C` / 测试后置 `5A`·`5B`·`5C` / 测试结束）于后端 Schema、`agent_v2.proto`、Go Agent 引擎与过程观测/排障中。
2. 平台必须摒弃高成本、低回报的重型六阶段前端编排与执行界面构建，任何实施者不得新建重型六阶段前端编排或执行 UI；平台必须将原生六阶段写面触发能力交由 `V2-S5` 无前端 Agent 触发 API 与外部 Skill 承接（`#4541`），并将 `4C` 自定义脚本循环保留为 V2 独立一等切片与 `V2-S4`、`V2-S5` 解耦排期（`#4523`）。
3. 前端在 `V2-S4` 阶段必须聚焦以下三大高频实时掌控面，任何实施者不得将这些高频实时反馈退化为人工驱动 Agent 查询：
   - **测试运行中实时反馈与分级强停**：前端必须在既有专项任务详情（`/execution/plan-runs/:runId`）与专项任务列表（`/execution/plan-runs`）挂载独立 V2 子组件，实时展示六阶段进度、`LaunchReceipt`、设备日志 `collector_health` 盲态（`#3786`）与实时去重统计；前端的 V2 强制中止弹窗必须默认执行「保留有界 5–30s 5A 解除、跳过 5B 收取」，前端仅可以在用户完成显式二次强确认且 `force=true` 时发送 `skip_disarm=true`（`#4420`）。
   - **主机、设备与控制平面实时健康**：前端必须在既有主机（`/hosts`）、设备（`/devices`）、存储与控制平面（`/storage`）及首页（`/`）入口挂载独立只读 V2 子组件，实时展示 `Agent host` 在线与能力态、设备实时在线/电量温度/租约与欠账态，以及控制平面 V2 基础设施（NATS / 对象存储 / 消费器 / 导出队列）健康态；控制面必须在服务端对非 admin 角色剔除敏感拓扑地址与原始内部错误，实施者不得仅在前端隐藏。
   - **测试结束零挂载双段交付**：前端必须在既有专项任务详情交付区与结果导出入口（`/issue-tracker?tab=handoff`）挂载独立 V2 子组件，展示根任务树 `执行态 × 日志收敛态 × 交付态` 三维投影与主机日志缺口，并按后端强门禁联动 A 段只读冻结预览（`PENDING_EXPORT`）与 B 段 `stp-exporter` 受控导出至 `15.4`（`EXPORTED`）。
4. 实施者必须将上述 V2 能力以独立子组件挂载至既有入口壳，不得新增路由、页面、侧栏菜单或数据库业务表，也不得向既有大文件页面内联堆叠 V2 逻辑。
5. 针对前端 UI 治理契约（`docs/design/2026-11-23-frontend-ui-governance-contract.md` §5.2）冻结清单中的 `FileServerPage`，实施者在 `V2-S4` 阶段仅可以在其「控制平面」页签顶部插槽挂载独立只读 V2 健康子组件，不得修改该页面既有的 V1 存储、NFS 与进程管理逻辑。
6. **D3.3 定向例外（4C 自定义产物只读子面板，Owner `8251615848` 裁定）**：前端可以在既有 `V2RunMonitoringPanel`（专项任务详情 `?section=monitoring`）内挂载独立的 4C 只读子组件（如 `V2Custom4CPanel`），承载 4C 摘要、自定义产物列表与下载入口。
7. 实施者在落地上述 4C 只读子组件时不得新增前端路由、页面或侧栏菜单。
8. 控制面必须向登录态用户（含非 admin 角色）开放带 `plan_run_id` 键前缀围栏与脱敏降级保护的 `GET /api/v2/plan-runs/{plan_run_id}/custom-artifacts` 与 `GET /api/v2/plan-runs/{plan_run_id}/custom-artifacts/download-url`。
   - 第 8 条为 D3.3 的定向例外，仅开放 4C 业务指标与产物元数据/下载给非 admin 登录用户；控制面在 `system/health` 等其他健康接口对非 admin 剔除敏感拓扑地址与原始内部错误的义务保持不变。
9. 前端读取 4C 自定义产物列表与获取下载地址时，必须使用第 8 条的用户态端点，不得复用 `v2Api.artifacts.presignDownload`；前端触发浏览器下载时建议以 `<a href>` 直链方式触发（由服务端 `Content-Disposition` 约束附件文件名），避免跨域脚本读取预签名 URL 内容。
10. 前端在专项任务执行引擎不是 `v2` 或 `mixed`、或后端返回 `v2_enabled=false` 时，不得发起 4C 产物列表请求；4C 子面板的接口类型必须直接引用 D1 的 OpenAPI 自动生成类型，实施者不得修改 `frontend/src/utils/api/types.ts`。
11. 实施者必须将批次 `V2-S6` U1–U3 的产物标识为「底座就绪（用户诉求未交付）」，不得将仅含 U1–U3 的状态汇报为用户 4C 诉求闭环；闭环判定必须满足 `V2-S6` U1–U4 全部生效与 `15.201` 独立 L4 验收通过。

### D4 保留既有现代技术栈与浏览器验收红线

1. 前端必须继续保留 React 19、TypeScript、Vite、Tailwind CSS、Radix UI 与 TanStack Query/Virtual，不得引入第二套并行前端框架或重量级全局状态容器。
2. 涉及交互、布局、WebSocket 鉴权握手与下载行为的前端变更，实施者必须继续遵守 `docs/development/testing.md` §4，经隔离预览与真实浏览器（Playwright）完成验收，不得仅以 jsdom 单测替代。

---

## 3. 备选方案与权衡

- **备选 A（全量迁移前端至 Next.js / Vue / Svelte）**：不采用（Owner 2026-12-09 裁定、2026-12-30 重申维持不变，详见 [`docs/governance/out-of-scope.md`](../governance/out-of-scope.md)）。现行 React 19 + Vite + TanStack 技术栈完全现代且无性能短板，重写框架只会增加巨额无收益返工；长期复利应来自页面减法（`#4742`）与 OpenAPI 自动生成类型。
- **备选 B（继续手工维护 `types.ts` 与 `socket.io-client`）**：不采用。3,941 行手写类型是持续维护债，`python-socketio` 阻碍控制面移除粘性会话与简化 ASGI 栈。

---

## 4. 影响与修订边界

- **修订的既有 ADR**：`ADR-0006`（实时推流由 Socket.IO 升级为 FastAPI 原生 WebSocket/SSE + NATS EventHub）、`ADR-0013`（前端功能模块在 V2 路径演进为高频实时掌控面与零挂载双段交付，摒弃重型前端编排/执行 UI）。
- **语义归属表升级**：`docs/design/2026-semantic-ownership.md` 中 `frontend-feature-expansion` 行由 `TBD` 正式升格为本 ADR 实锚，并于 v1.1 同步校准摘要与修订记录。
- **UI 治理契约窄授权**：`docs/design/2026-11-23-frontend-ui-governance-contract.md` §5.2 维持 `FileServerPage` 冻结定位，仅登记 `V2-S4` 在其「控制平面」页签顶部插槽挂载独立只读 V2 健康子组件的窄授权。

---

## 5. 落地与验证

- **竖切 1（`V2-S1`）**：落地 `event_hub.py`、`ws_v2.py`、`useRealtimeV2.ts`、`export_openapi.py`、`schema.d.ts`、`v2Client.ts` 与 `openapi-drift` 门禁，并经 `ui-preview-review` 真实浏览器核验 WS 鉴权与增量推送；
- **竖切 4（`V2-S4`，`#4576`）**：在既有入口壳（含 `FileServerPage` §5.2 窄只读插槽）挂载独立 V2 子组件，交付测试运行六阶段反馈与分级强停、设备日志盲态与实时去重、主机/设备/控制平面实时健康、以及零挂载 A/B 双段交付闭环；全部验证在 `15.201`（原 `8.31`）预演场地完成，保持现网 V1 零影响与既有 V1 路径完整不变；
- **竖切 5（`V2-S5`，`#4541`）与 `4C` 独立切片（`#4523`）**：`V2-S5` 交付原生六阶段无前端 Agent 触发 REST API（`preview` + 不可变确认指纹 + `dispatch` 409 防漂移）与外部 Agent Skill；`4C` 自定义脚本循环作为独立一等切片解耦推进；
- **生产切量后独立退役里程碑**：待整套 V2 开发验收完成并完成生产 V1→V2 切换后，另立独立退役里程碑物理移除 `python-socketio`、`socket.io-client`、`socketio.ASGIApp` 包装层及 `frontend/src/utils/api/types.ts` 存量手写定义。

---

## 6. 关联实现与文档

- 总纲设计：[`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)
- 前端安全基线：[ADR-0024](./ADR-0024-browser-session-security-hardening.md)
- UI 治理契约：[`docs/design/2026-11-23-frontend-ui-governance-contract.md`](../design/2026-11-23-frontend-ui-governance-contract.md)
- 已裁定维持不变边界：[`docs/governance/out-of-scope.md`](../governance/out-of-scope.md)
