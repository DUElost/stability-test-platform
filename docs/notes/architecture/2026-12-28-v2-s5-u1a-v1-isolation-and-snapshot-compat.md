# V2-S5 U1a：系统锚点 Plan V1 隔离、run_context 脱敏、V1 准入泵隔离与 V2 快照只读兼容

Status: implemented
Class: architecture
Date: 2026-12-28
Requirement: `V2-S5-U1a`（#4683 v1.0 / #4684）
Related ADRs: [ADR-0058](../../adr/ADR-0058-planned-batch-execution.md), [ADR-0059](../../adr/ADR-0059-contract-and-sop-writing-conventions.md), [ADR-0063](../../adr/ADR-0063-vbus-cycle-flash-without-adb.md), [ADR-0072](../../adr/ADR-0072-specialty-registry-and-plan-contract.md), [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)

- **批次 / 单元**：批次 `V2-S5`（Track B）U1a（#4683 v1.0、#4684）
- **范围**：严格限定 10 个路径（8 个后端源码文件 + 1 个隔离 PG 单测文件 + 本 Agent Note）；零新表与 Alembic 迁移、零 OpenAPI / 前端类型漂移、与 `#4682`（RB-U1 / RB-U2）零文件重叠。

## Decision

按 #4683 v1.0 形态压缩与 Gate-0 硬约束 H1 / H3 落地 U1a 底座隔离与 V2 快照只读兼容：

1. **纯叶子锚点契约（`backend/services/plan_contract.py`）**：
   - 定义 `V2_TRIGGER_ANCHOR_CREATED_BY = "system:v2_trigger_anchor"` 与辅助判断函数 `is_v2_trigger_anchor_plan(plan)`。
   - `plan_contract.py` 仅依赖 `backend.agent.contracts.specialty_registry` 与 `backend.models.script`，不引入任何服务间反向依赖，保持 `.importlinter` C1–C5 零新增违规。
2. **H1 纵深防御——`v2_dispatch_outbox` 全出口剥离（`backend/services/plan_run_catalog.py`、`backend/services/ai_assistant/tools.py`）**：
   - `plan_run_catalog._project_run_context` 在深拷贝 `PlanRun.run_context` 后立即执行 `context.pop("v2_dispatch_outbox", None)`，无论是否存在 `dispatch_state` 均不得向外部 API 响应透出内部派发缓冲，且不修改 ORM 原始字典。
   - `ai_assistant/tools._q_plan_run_detail` 在列举 `run_context` 键集合时先过滤 `"v2_dispatch_outbox"` 再截断至 20 项，同时保持挂载于锚点 `Plan` 下的 `PlanRun` 历史详情可读。
3. **H3 系统锚点 `Plan` V1 全旁路隔离（`backend/api/routes/plans.py`、`backend/api/routes/schedules.py`、`backend/services/ai_assistant/tools.py`）**：
   - `GET /api/v1/plans` 与 `ai_assistant/tools._q_list_plans` 必须使用 `or_(Plan.created_by.is_(None), Plan.created_by != V2_TRIGGER_ANCHOR_CREATED_BY)`，在分页与 `total` 计数之前排除系统锚点，同时防止 SQL `NULL` 比较导致 `created_by IS NULL` 的存量 `Plan` 被误滤。
   - `GET /api/v1/plans/{plan_id}`、`GET /api/v1/plans/{plan_id}/parameter-projection` 与 `ai_assistant/tools._q_get_plan_detail` 对系统锚点按隐藏处理（HTTP 路由返回 404，参数投影返回 `PLAN_NOT_FOUND`）；`PlanRun` 列表与详情继续直接按 `Plan.id` 读取 `Plan.name`，历史展示不受影响。
   - `PUT /api/v1/plans/{plan_id}`、`DELETE /api/v1/plans/{plan_id}`、`POST /api/v1/plans/{plan_id}/append-chain-tail`、`POST /api/v1/plans/{plan_id}/run/preview`、`POST /api/v1/plans/{plan_id}/run` 命中系统锚点时，控制面必须直接返回 HTTP 403 且 `detail.code == "SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE"`（即使请求者为管理员亦不得绕过）。
   - `plans._validate_plan_dag` 拦截 `next_plan_id` / `on_fail_plan_id` 引用系统锚点（HTTP 409 `SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE`）；`schedules._validate_plan_schedule` 拦截创建、更新及 `run-now` 绑定系统锚点（HTTP 409 `SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE`）；`ai_assistant/tools._q_preview_plan_dispatch` 显式拒绝系统锚点并返回含 `SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE` 的失败说明。
4. **V1 准入泵隔离（`backend/services/admission_pump.py`）**：
   - `claim_queued_plan_runs` 与 `_pump_admission_tick_body` 队列深度统计共用过滤条件 `func.coalesce(PlanRun.run_context["execution_engine"].astext, "") != "v2"`，保证 V1 准入泵不认领、不计入 V2 `PlanRun`，且不遗漏 `run_context IS NULL` 或未含 `execution_engine` 键的存量 V1 `PlanRun`。
5. **V2 快照只读兼容（`backend/services/vbus_flash_admission.py`、`backend/services/plan_run_offline_policy.py`）**：
   - `is_vbus_flash_snapshot` 与 `is_vbus_flash_pipeline` 在 `workflow_version == 2` 时从 `v2_steps` 提取启用中的 Stage 1（`FLASH` / `WORKFLOW_STAGE_FLASH` / 枚举值 `1`）步骤，归一化动作与参数后复用 `backend.agent.contracts.vbus_flash.is_vbus_flash_init`（覆盖 `script:flash_firmware` 与 `script:flash_firmware_unisoc_bsl_vbus` 且 `trigger_mode == "vbus_cycle"`）。
   - `_iter_snapshot_steps` 与 `resolve_run_offline_policy` 兼容 `workflow_version == 2` 的 `v2_steps`：对齐 ADR-0073 D2.1，当单 `Plan` 同时包含 Stage 1 刷机与 Stage 4A/4B 常在线专项（支持 `EXECUTE` / `WORKFLOW_STAGE_EXECUTE` / `LOOP_4A_MONITOR` / `WORKFLOW_STAGE_LOOP_4A_MONITOR` / `4` 与 `PATROL` / `WORKFLOW_STAGE_PATROL` / `LOOP_4B_LOG_FUNNEL` / `WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL` / `5`）时，控制面不得因 Stage 1 的 `flash_*` 前缀误判为 `offline_expected=True`；纯 Stage 1 刷机（无 Stage 4A/4B）仍判 `offline_expected=True`；支持从 Stage 4B（优先）或 Stage 4A（含 `builtin:*` 步骤）的 `params.max_offline_seconds` 读取覆写阈值；存量 V1 快照路径保持零行为变化。

## Alternatives

- **在 `Plan` 表新增 `is_system_anchor` 布尔列**：违反 #4683「零新表与 Alembic 迁移」红线，且需同步改造前后端 Schema 与 OpenAPI，故不采用；复用既有 `Plan.created_by` 列与 `V2_TRIGGER_ANCHOR_CREATED_BY` 哨兵值即可在零迁移前提下完成强隔离。
- **在 `plans._raise_if_hidden_legacy_aee_plan` 内一并按 404 拦截系统锚点**：会导致 `PUT` / `DELETE` / `append-chain-tail` 返回模糊的 404 而非稳定错误码 `SYSTEM_V2_ANCHOR_PLAN_IMMUTABLE`，违背 #4683 H3 与上游调用方故障分诊需求，故拆分为只读 404 与写/运行/挂链 403/409 两套显式路径。
- **在 `plan_run_offline_policy.py` 中直接对 V1 与 V2 统一改写 Stage 1 + Patrol 混合判定**：会破坏存量 V1 测试用例与历史任务行为（`test_plan_run_offline_policy.py` 已钉住 V1 `monkey` 夹带 `init: flash_firmware` 返回 `(True, 0)`），故严格按 `workflow_version == 2` 分支隔离。

## Verification

- 隔离 PG 单测（`unset TEST_DATABASE_URL`，经 `scripts/run_pytest.py` 套 cgroup 内存硬顶）：
  - `scripts/run_pytest.py backend/tests/test_v2_s5_v1_isolation.py backend/tests/services/test_plan_run_offline_policy.py backend/tests/services/test_vbus_flash_admission_3892.py backend/tests/api/test_schedules.py backend/tests/api/test_ai_assistant_endpoints.py -q`：**133 passed**（2 warnings）。
  - `scripts/run_pytest.py backend/tests/api/test_plans_api.py backend/tests/api/test_plan_runs_api.py backend/tests/api/test_b15_u1_plan_on_fail_dag.py backend/tests/services/test_admission_queue_step4.py backend/tests/api/test_plan_parameter_projection_api.py backend/tests/api/test_adr0072_specialty_registry_w1_u2.py -q`：**147 passed**（1 warning）。
- 静态、治理与契约门禁：
  - `scripts/run_gates.py check:quick`：**19 gates 全绿**（含 `ruff`、`eslint`、`tsc`、`knip`、`compileall`、`lint-imports` C1–C5 5 kept / 0 broken、`gov-surface` S1–S15/S5x、`god-files`、`inner-imports` 602/602、`proto-drift`、`check_sync_db_ratchet.py` 77/77、`export_openapi.py --check --require-live --require-ts` 282 路径 / 587 Schemas 零漂移）。
  - `tools/dev/check-internal-ip-leak.py --check`：通过（5059 个文件无真实内网主机地址）。
  - `tools/dev/check_governance_surface.py --check --base origin/main`：通过（阻塞项 S1–S15、S5x 全绿）。

## Revisit

- 批次 `V2-S5` U2 / U3 落地 `trigger_v2.py` 锚点创建逻辑与 U1b 落地 `admission_v2.py` 原生 `workflow_version == 2` 编译后，建议在联合测试中核验 `v2_steps` 阶段字段名、动作字段名及 `PlanRun` 列表/详情端到端展示与本单元兼容解析完全一致。
- AI 助手写工具 `backend/services/ai_assistant/dispatch.py::execute_dispatch_plan_run` 不在 U1a Scope 内（当前 0 步骤锚点会在 `prepare_plan_run` 阶段因无可执行步骤失败）；后续如开放助手侧更多 V2 工具，可以视需要补充显式锚点前置校验。
