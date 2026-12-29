# V2-S5 U3：/api/v2/triggers/dispatch 原子派发、按用户幂等与前端 v2Client 接线

Status: implemented
Class: architecture
Date: 2026-12-29
Requirement: `V2-S5-U3`（#4683 v1.3 / #4687）
Related ADRs: [ADR-0058](../../adr/ADR-0058-planned-batch-execution.md), [ADR-0059](../../adr/ADR-0059-contract-and-sop-writing-conventions.md), [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md), [ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)

- **批次 / 单元**：批次 `V2-S5`（Track B）U3（#4683 v1.3 / #4687）
- **范围**：严格限定 12 个路径（`backend/api/schemas/trigger_v2.py`、`backend/services/trigger_v2.py`、`backend/api/routes/trigger_v2.py`、`backend/scheduler/audit_log_cleanup.py`、`contracts/openapi/openapi.json`、`frontend/src/utils/api/generated/schema.d.ts`、`frontend/src/utils/api/v2Client.ts`、`frontend/src/utils/api/v2Client.test.ts`、`tests/test_v2_async_auth_dependencies.py`、`backend/tests/test_trigger_v2_preview.py`、`backend/tests/test_trigger_v2_dispatch.py`、本 Agent Note）；零新表与 Alembic 迁移、零改动 `frontend/src/utils/api/types.ts`、零触碰 `admission_v2.py`/`abort_v2.py`/`main.py`/`agent-go/`/`.claude/skills/`。

## Decision

按 #4683 v1.3 与 Gate-0 硬约束 H1/H3/H4 落地 `POST /api/v2/triggers/dispatch`，并同步刷新 OpenAPI/TS 与前端轻客户端：

1. **请求/响应模型（`backend/api/schemas/trigger_v2.py`）**：
   - 新增 `TriggerDispatchIn`（继承 `TriggerV2PreviewIn`，`extra="forbid"`；必填 `confirmation_fingerprint`、可选 `idempotency_key`）；
   - 新增脱敏 `TriggerDispatchOut`（`plan_run_id`/`root_plan_run_id`/`status`/`idempotent_replay`/`monitor_url`/`delivery_url`/`specialty_key`/`plan_id`/`enqueued_at`/`confirmation_fingerprint`/`idempotency_key`/`workflow_version`）；409 错误载荷只含 `code`/`message`（漂移另含 `requires_preview`），不回吐新指纹或他人 `plan_run_id`。
2. **纯异步派发服务（`backend/services/trigger_v2.py`）**：
   - **开关门禁**：`STP_V2_*=0`（`not is_trigger_v2_enabled()`）立即返回 503 `V2_TRIGGER_DISABLED`；`skip_disarm` 与非法指纹分别返回 422 `SKIP_DISARM_FORBIDDEN` / `INVALID_CONFIRMATION_FINGERPRINT`。
   - **吸收 U2 复核 C 节**：`_V2_HOST_CAPABILITY_TOKENS` 收紧为 Go Agent 真实 V2 能力集（`v2_six_stage`/`pkgcache_adr0051`/`log_funnel_4b`/`builtin_adb_wire`/`durable_outbox`/`execrunner`/`pull_self_update`/`readonly_topology`），或 KV `agent_version.startswith("2.")`；`_check_forbidden_params` 递归拒绝任意大小写键名 `params_json`（422 `PARAMS_JSON_FORBIDDEN`）。
   - **锁序**：`Specialty(仅首次建系统锚点 Plan 时 FOR UPDATE) → Plan → TestProject → Host (ORDER BY id) → Device (ORDER BY id)`；目标主机能力 KV 在行锁前预读（`kv_preload`）注入 preview 计算，避免持锁事务内执行 NATS 网络 I/O。
   - **H4 幂等隔离 + 24h 窗**：携带非空 `idempotency_key` 时先对 `(user.id, idempotency_key)` 的 SHA-256 前 8 字节取 `pg_advisory_xact_lock(key1, key2)`，再在 24h 窗内按 `triggered_by == user.username` + `run_context.v2_trigger.triggered_by_user_id == user.id` + `idempotency_key` 查询既有 `PlanRun`。同用户同指纹零写入回放原 `plan_run_id`（`idempotent_replay=true`）；同用户异指纹返回 409 `V2_TRIGGER_IDEMPOTENCY_CONFLICT`（无指纹、无 `plan_run_id`）；跨用户不共享锁键与判重谓词，互不碰撞。**偏离说明**：`PlanRun` 无 `created_at` 列，24h 窗口以 `coalesce(enqueued_at, started_at)` 作为派发创建时刻。
   - **H3 系统锚点**：`mode="declarative"` 按专项查找 `created_by == "system:v2_trigger_anchor"` 的 0 步骤锚点 `Plan`；不存在时锁 `Specialty FOR UPDATE` 后二次复查再创建；`mode="plan_id"` 锁 `Plan FOR UPDATE` 并拦截系统锚点返回 422 `SYSTEM_V2_ANCHOR_PLAN_FORBIDDEN`。
   - **锁内复算与防双单 TOCTOU**：在 `Device (ORDER BY id) FOR UPDATE` 持锁状态下复查零活跃 `QUEUED`/`PRECHECK` `PlanRunTargetDevice`、零活跃租约/作业、零 `MAINTENANCE`/open `DeviceReturnDebt`，并以与 preview 同源的 `build_trigger_preview_async` 重算不可变确认指纹；任一不一致或设备可用性漂移均回滚并返回 409 `V2_TRIGGER_CONFIRMATION_DRIFT`（不回吐新指纹）。
   - **原子入队**：同事务创建 `PlanRun(status=QUEUED)`（`enqueued_at=now`、`root_plan_run_id` flush 后回填自身 id、`precheck_started_at=None`、`admission_attempt_id=None`——QUEUED 初态无准入尝试，Pump/Reaper 在认领时写入尝试标识）、`PlanRunHost`、`PlanRunTargetDevice`；`plan_snapshot` 沿用 U2 规范 `v2_steps`（`network_pool_id` 仅顶层单一落位，零明文密码）；`run_context` 写入 `execution_engine="v2"`、`dispatch_state`（initial queued 结构）、`v2_trigger={"confirmation_fingerprint", "idempotency_key", "triggered_by_user_id"}` 与 `dispatch_device_ids`；同事务调用 `record_audit_async` 记 `action="v2_trigger_plan_run_dispatched"`（仅安全元信息）。
3. **路由与审计白名单**：`backend/api/routes/trigger_v2.py` 新增 `POST /dispatch`（`get_async_db` + `get_current_active_user_async` + `ApiResponse[TriggerDispatchOut]`，受 `/api/v2/*` `CSRFOriginMiddleware` 保护）；`backend/scheduler/audit_log_cleanup.py::BUSINESS_ACTIONS_ALLOWLIST` 登记 `v2_trigger_plan_run_dispatched`（business 90d，过 #3017 AST 守卫）。
4. **OpenAPI / 前端轻客户端**：同 PR 运行 `tools/dev/export_openapi.py --write` 刷新 `contracts/openapi/openapi.json`（286 路径 / 613 Schemas）与 `frontend/src/utils/api/generated/schema.d.ts`；`v2Client.ts` 从生成 schema 派生 `V2Trigger*` 类型，`v2Request` 默认 `paramsSerializer: { indexes: null }`（调用方可覆盖），新增 `v2Api.triggers.{catalog,devices,preview,dispatch}`。

## Alternatives

- **复用 preview 的运行时指纹值**：不加锁复算会在并发双单下双写入；改为锁内调用同一 `build_trigger_preview_async` 重算并与请求指纹比对，保证与 preview 100% 同源的同时封死 TOCTOU。
- **在持锁事务内直接读 NATS KV**：会扩大行锁持有时间；改为行锁前预读 KV 并注入 `kv_preload`，锁内仅做纯 PG 复算。
- **把幂等键只记在 `run_context` 由应用层判重**：跨进程并发会双单；改为按 `(user.id, idempotency_key)` 哈希取 PG 事务级 advisory lock 串行化，且判重谓词同时绑定用户名与用户 ID 防跨用户碰撞/泄漏。
- **给系统锚点 Plan 建迁移或项目级锚点**：违反零迁移与每专项单锚点约束；改为首次派发时在 `Specialty FOR UPDATE` 下创建 0 步骤锚点，复用既有 `is_v2_trigger_anchor_plan` 全旁路封堵。
- **dispatch 409 返回重算后的新指纹便于客户端比对**：会泄露服务端实时意图/被用作 oracle；按 H1 严禁回吐，仅返回 `requires_preview: true` 要求重新 preview。

## Verification

- 隔离 PG + 隔离 `nats:2.15.3-alpine -js`（`env -u TEST_DATABASE_URL -u DATABASE_URL TESTING=1 .venv/bin/python scripts/run_pytest.py ...`）：
  - `backend/tests/test_trigger_v2_dispatch.py backend/tests/test_trigger_v2_preview.py backend/tests/test_audit_action_retention_guard_3017.py tests/test_v2_async_auth_dependencies.py tests/test_csrf_origin_middleware_v2.py -q`：**81 passed**。
  - `test_trigger_v2_dispatch.py` 覆盖：`STP_V2_*=0` 503；`preview → dispatch` 完整入队（`PlanRun`/`PlanRunHost`/`PlanRunTargetDevice`/`root_plan_run_id`/`enqueued_at`/系统锚点首建与二次复用/审计行/PG 零明文密码）；并发双 `dispatch` 1 路 200 + 1 路 409 `V2_TRIGGER_CONFIRMATION_DRIFT` 且零新指纹回吐；H4 跨用户同 `idempotency_key` 各自成功互不泄漏、同用户同指纹回放原 `plan_run_id` 且零写入、异指纹 409 无泄漏、超 24h 旧单不误命中；CSRF 带 Cookie 缺/恶意 Origin 403 且白名单放行；U1b C2 端到端 `dispatch` wifi 池 → `V2AdmissionPump` 预留 `RESERVED` → `abort_v2` 释放后 PG 零残留 `RESERVED` 且 `Device.status` 复原为 `ONLINE`；`plan_id` 模式使用请求 Plan 并 422 拦截系统锚点；隔离 NATS KV `agent_version=2.0.0` 能力判据。
  - `test_trigger_v2_preview.py` 更新宿主夹具为真实 V2 能力集并补正反测试（仅报 V1 `usb_net`/`flash` 主机 `host_v2_capable=False`；嵌套 `params_json` 任意大小写递归 422 且不回吐秘密）。
- 前端：`cd frontend && npx vitest run src/utils/api/v2Client.test.ts src/components/fleet/V2FleetTelemetryOverlay.test.tsx && npx tsc --noEmit`：**16 passed** + 类型检查通过。
- 契约/静态/治理门禁：
  - `tools/dev/export_openapi.py --check --require-live --require-ts`：通过（286 路径 / 613 Schemas，零漂移）。
  - `scripts/run_gates.py check:quick`：**19 gates 全绿**（含 ruff、eslint、tsc、knip、compileall、openapi-drift 等）。
  - `tools/dev/check-internal-ip-leak.py --check`：通过（5126 个文件无真实内网主机地址）。
  - `tools/dev/check_governance_surface.py --check --base origin/main`：通过（阻塞项 S1–S15、S5x 全绿）。
  - `PYTHONPATH=. .venv/bin/lint-imports --no-cache`：C1–C5 **5 kept, 0 broken**；`tools/dev/check_sync_db_ratchet.py`：**77 / 77** 零涨棘轮（V2 同步鉴权引用 0）。

## Revisit

- `15.201` L4 验收需以真实外部 Agent Skill 走通 `catalog/devices → preview → dispatch（含一次 409 漂移实测）→ V2-S4 监控/交付页 → 完结后 `Device.status` 复原且零残留 `RESERVED` 会话`；若届时发现请求体与 `TriggerV2PreviewIn` 分叉，需同步 canonical 指纹文档。
- 幂等 24h 窗目前基于 `enqueued_at`（`started_at` 回落）；若后续 `PlanRun` 增加 `created_at` 或需要跨窗审计，再评估是否改为独立字段。
- dispatch 行锁内仍会重新执行完整 preview 校验（含脚本/套件/池读取）；若后续派发吞吐成为热点，可在不改变指纹同源与锁序前提下抽取锁内最小复算子集（留待 L4 后按需重构，不扩 U3 面）。
