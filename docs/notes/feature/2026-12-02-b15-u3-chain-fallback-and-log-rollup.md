# B15 U3：线性链隔离、失败兜底并行触发与子计划终态日志收齐

Status: implemented
Class: feature

- **关联单**：Refs #4296
- **技术基准**：ADR-0070 v1.0（D2/D4/D5、AC2/AC3）；批次方案 #4296 v1.2 §3 U3 / §4.2 U3；对照 U1 `origin/main@80a1c2716`

## Decision

按 #4296 v1.2 U3 与 ADR-0070 落地线性链隔离与失败兜底，不提前实现 U2 派生/挂载或 U4 前端：

1. **线性链收窄**：`plan_chain_reconciler` / `plan_chain_trigger`（含 `_chain_missing_segments`、rollback、L647–L654 既有子查询、`reconcile_chain_trigger_sync`）与 `plan_run_chain.build_plan_run_chain` 仅认 `chain_role == 'sequence'`（reconcile 同步要求 `plan_id == next_plan_id`）；catchup / manual_attach 不得吞掉 sequence 触发。
2. **显式写入 `chain_role`**：sequence / fallback 子 Run 在 `prepare_plan_run(..., commit=False)` 之后、提交前分别写 `"sequence"` / `"fallback"`（响应 U1 复核 C 项，避免默认 `root`）。
3. **并行兜底**：父终态后（`plan_run_finalization`）独立评估 `next_plan_id` 与 `on_fail_plan_id`；人工中止（`abort_requested` / `aborted_job_count > 0`）两者皆跳过；`PARTIAL_SUCCESS`（`failed_job_count > 0`）按快照 `fallback_device_scope`（默认 `failed_only`）过滤设备，空集记 `fallback_skipped` 并置 `fallback_plan_triggered` 防重、不建空 Run。
4. **reconcile 批次筛选**：`reconcile_plan_chains` 的 `on_fail_plan_id` 支线必须同时要求 `failed_job_count > 0` 与 `fallback_plan_triggered.is_(False)`，不得按 `~fallback_child_exists` 回捞已 skip / SUCCESS，以免占满 `chain_reconcile_batch_size` 饿死后续 sequence / fallback 补偿（PR #4337 第 1 轮复核）。
5. **终态日志收齐**：`should_trigger_dedup` 继续覆盖 FAILED；`saq_tasks.merge_task`（:978/:996）调用的 `run_merge_for_partitions_sync` → `run_merge_sync` 内通过 `resolve_auto_merge_allow_failed` 读取快照 `auto_merge_on_fail`，仅非人工中止 FAILED 自动放行（等价 `allow_failed=True`）。

## Alternatives

- **改 `prepare_plan_run` 增加 `chain_role` 形参**：会触碰 `plan_dispatcher_sync.py`（U2/U3 并行边界外 / 非本单元 scope）；选择在 trigger 侧提交前赋值。
- **FAILED（含 abort）也自动 fallback**：违反 ADR-0070 D4.2 / ADR-0048 人工中止断链语义；拒绝。
- **空目标不置 `fallback_plan_triggered`**：会导致 reconciler 反复空转；选择记 skip 原因并置位防重。
- **在 `saq_tasks.merge_task` 内再开 Session 算 allow_failed**：会新增函数体内 import，触及 inner-imports 棘轮只降不升；改在已有 SessionLocal 的 `run_merge_sync` 解析，调用链仍经过 :978/:996。

## Verification

- 反例：`backend/tests/services/test_b15_u3_chain_fallback_and_log_rollup.py`（人工中止不续链、PARTIAL 双触发幂等、空目标跳过、catchup 不吞 reconcile、FAILED dedup + auto_merge_on_fail、`reconcile_plan_chains` 排除 SUCCESS/`fallback_skipped` 防批次饥饿）
- 关联回归：`backend/tests/services/test_plan_chain_trigger.py`（既有子 Run fixture 补 `chain_role=sequence`）
- 门禁：`scripts/run_gates.py check:quick`；隔离库 `scripts/run_pytest.py`（内存硬顶守卫入口）

## Revisit

- U2 树读接口需同时展示 catchup / fallback / append；本单元线性 `GET .../chain` 仍只展开 root+sequence。
- 若生产仍存在 U1 合入后、U3 生效前写入的 `parent != NULL && chain_role=root` 过渡行，激活后可用一次性回填或靠新触发写入纠正；不在本单元扩大迁移 scope。
