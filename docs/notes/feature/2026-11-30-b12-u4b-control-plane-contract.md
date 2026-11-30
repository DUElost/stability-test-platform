# B12-U4b：未递达撤销边界 + atomic_group 派发/Schema/滚动兼容

Status: implemented
Class: feature

## Decision

落地 `#4206` v2.0 单元 **U4b**（闭合 PR `#4239` B1/B2）：

1. **已激活但确认未递达 `grant` 的可撤销边界**：扩展 `CancelPreRegistrationIn`（`grant_never_dispatched` / `script_exited` / `non_delivery_reason` + 可选 `permit_id`/`fencing_token`）；`activate_permit` 写入 `post_grant_liveness_count=0` 与 `progress_seq_at_grant`；激活后护盾心跳在 `record_guard_heartbeat_sync` 单调 `+1`。`cancel_pre_registration_sync` 对 `granted` 在 `Job → PlanRun → Device` 锁序下校验 RUNNING + fencing + 未递达证明 + 零激活后心跳/进度，全部成立才清 `finishing_guard` 并以 `cancelled_pre_registration` 关闭 `flash_integrity`；否则 `409 already_granted` / `grant_evidence_exists` / `lease_mismatch`。
2. **`atomic_group` / `skip_satisfies_delivery` 端到端承载**：`pipeline_schema.json` `$defs.step` 加可选字段且保持 `additionalProperties: false`；`PlanStepIn/Out` 与三处落库、`_assemble_lifecycle_for_validation`、`build_lifecycle_from_steps` / `build_lifecycle_from_snapshot` 统一透传（未配置不写键）。
3. **旧 Agent 滚动兼容（D5.6）**：`claim` / `RESUME` 响应副本在冻结 `negotiated_capabilities` 不含 `atomic_commit` 时剥离两字段；库内 `JobInstance.pipeline_def` 与 `plan_snapshot` 不变。

## Alternatives

- **仅靠 Agent 侧本地丢弃 granted**：控制面仍滞留 `flash_integrity` 欠账，无法闭合 `#4239` B1。
- **放宽 `additionalProperties`**：破坏旧 Agent 与校验契约；改为显式可选字段 + 响应副本剥离。

## Verification

```bash
./scripts/project_python.sh scripts/run_pytest.py \
  backend/tests/integration/test_finishing_atomic_pg_interleaving_u4_4206.py \
  backend/tests/services/test_atomic_delivery_dispatch_u4b_4206.py \
  backend/tests/core/test_pipeline_validator_contract_738.py \
  backend/tests/api/test_pipeline_templates_stages.py \
  backend/tests/services/test_plan_barrier_timeout.py \
  backend/tests/api/test_plans_api.py -q
./scripts/project_python.sh scripts/run_gates.py check:quick
```

## Revisit

- U5 rebase 后接入 `grant_never_dispatched` 取消调用与 `grant_sent` CAS；U6 模板声明 `atomic_group` 依赖本单元 schema/派发承载。
- 并行 `#4255` 亦改 `agent_recovery.py`：合入时仅需保留本单元的 `pipeline_def_for_agent` 响应剥离一行。
