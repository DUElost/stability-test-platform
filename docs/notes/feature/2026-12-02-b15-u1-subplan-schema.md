# B15 U1：Plan/PlanRun 子计划树字段、索引收窄与快照冻结

Status: implemented
Class: feature

- **关联单**：Refs #4296
- **技术基准**：ADR-0070 v1.0（D1/D2/D4、AC5）；批次方案 #4296 v1.1 §3 U1 / §4.2 U1

## Decision

按 #4296 v1.1 U1 与 ADR-0070 落地跨单元字段契约，不提前实现 U2/U3 派生与触发逻辑：

1. **`PlanRun`**：新增 `chain_role`（六值、默认 `root`）、`target_device_scope`、`fallback_plan_triggered`；将 `uniq_plan_run_chain_child` 收窄为 `(parent_plan_run_id, plan_id, chain_role)` 且仅 `sequence`/`fallback` 参与部分唯一约束。
2. **`Plan`**：新增 `on_fail_plan_id`（自引用 FK + 非自环 CHECK + `idx_plan_on_fail_plan`）、`fallback_device_scope`（默认 `failed_only`）、`auto_merge_on_fail`（默认 false）。
3. **校验与冻结**：`plans.py` 对 `next_plan_id`/`on_fail_plan_id` 合并有向图做环路校验；删除前置同时拦截被 `on_fail_plan_id` 引用；`plan_dispatcher_core.build_plan_snapshot` 与 `plan_confirmation._PLAN_FIELDS` 冻结上述 Plan 字段。
4. **迁移**：`b15u1a2b3c4d5` 基于 `b14u1e2f3a4b`，存量按 `parent_plan_run_id IS NULL → root` / `NOT NULL → sequence` 回填。
5. **Schema 落点**：Plan CRUD Schema 仍内联于 `backend/api/routes/plans.py`（仓库无 `backend/api/schemas/plan.py`）；PlanRun 出参在 `backend/api/schemas/plan_run.py` 增补字段。
6. **前端类型最小同步（#4296 v1.2 裁定）**：仅在 `frontend/src/utils/api/types.ts` 为 `Plan` / `PlanRun` / `PlanRunTriggerResult` 补齐本次后端响应新增字段，满足 `test_api_response_shape_contract`；不改组件/client，不引入 U2 树接口类型。

## Alternatives

- **新建 `backend/api/schemas/plan.py` 并迁出 Plan Schema**：可对齐 declare 路径字面量，但会扩大无关 diff 且改变 OpenAPI component key；本单元选择就地扩展现有内联 Schema。
- **U1 同步改写 `plan_chain_trigger` 写入 `chain_role=sequence`**：属于 U3 线性链隔离范围，本单元不提前越界。
- **把 `types.ts` 整文件留给 U4**：被 #4296 v1.2 否决——与 AGENTS.md 硬不变量及同 PR 契约测试冲突。

## Verification

- 反例：`backend/tests/models/test_b15_u1_subplan_schema.py`、`backend/tests/api/test_b15_u1_plan_on_fail_dag.py`、`backend/tests/services/test_b15_u1_snapshot_freeze.py`、`backend/tests/migration/test_b15_u1_chain_role_backfill.py`
- 关联回归：`test_plan_confirmation.py`（指纹字段）、`tests/test_api_response_shape_contract.py`
- 门禁：`scripts/run_gates.py check:quick`；隔离库 `scripts/run_pytest.py`；空库 `alembic upgrade head` / `pr-migrate` 同口径

## Revisit

- U2 接树读/派生接口时，将 `plan_run_catalog` 等装配路径改为透出 DB 真值 `chain_role`（当前详情构造未改，Schema 默认 `root`）。
- U3 合入前，新建链式子 Run 若未显式写 `chain_role`，会落默认 `root`（观察项，不在本单元扩大 scope）。
- U4 继续补齐客户端与详情树 UI；`PlanCreate`/`PlanUpdate` 请求字段若前端编辑入口需要，随 U4 或后续单补。
