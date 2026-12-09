# B15 U2：子计划派生归并接口、物理锚点保护与根树解析

Status: implemented
Class: feature

- **关联单**：Refs #4296
- **技术基准**：ADR-0070 v1.0（D3/D6、AC1/AC4）；批次方案 #4296 v1.2 §3 U2 / §4.2 U2

## Decision

按 #4296 v1.2 U2 与 ADR-0070 落地子计划写读契约，不触碰 U3 线性链/兜底触发文件，不改前端：

1. **派生**：`POST /api/v1/plan-runs/{id}/children` 支持 `catchup`/`append`；`run_type=MANUAL`；有效 `timeout_seconds` 必须 `> 0`（显式或根剩余窗）；经 `prepare_plan_run` 新建子 Run，断言父 Run `JobInstance` 计数不变。
2. **事后归并**：`POST .../attach-child` 与 `POST .../detach`（admin）；仅终态孤立叶节点；保留原 `run_type`；写审计（`action=update` + `details.op`）；零物理搬迁。
3. **物理锚点**：`evidence_publication._root_run_id`、`compat_rerun` / `compat_rerun_supply` 优先 `EvidencePublication.root_plan_run_id`；`parse_evidence_rel_path` 文档明确调用方须传冻结锚点。
4. **根树读**：`GET .../tree` 与 `GET .../tree/plan-run-ids`（拓扑序 + 物理锚点），独立子路由 `plan_run_tree.py` 挂载于 `main.py`，不增长 `plan_runs.py`。

## Alternatives

- **向 `plan_runs.py` 追加端点**：违反 God-file ceiling（505/507）；改为独立子路由。
- **扩展 `prepare_plan_run` 接受 `chain_role`**：该文件属派发核心且不在 U2 scope；派生后就地写入 `chain_role`/`target_device_scope` 并补丁快照 timeout。
- **新增专用 audit action 并改 `audit_log_cleanup.BUSINESS_ACTIONS_ALLOWLIST`**：allowlist 文件不在 scope；复用已登记 `update`，以 `details.op` 区分 derive/attach/detach。

## Verification

- 反例：`backend/tests/services/test_b15_u2_subplan_tree.py`（timeout≤0、禁原地插 Job、attach 前置/保留 run_type/detach 审计、EvidencePublication 锚点）
- 回归：`backend/tests/services/test_b8_g6_evidence_publication.py`、`backend/tests/core/test_evidence_layout.py`
- 门禁：`scripts/run_gates.py check:quick`；隔离库 `scripts/run_pytest.py`

## Revisit

- `plan_run_catalog._plan_run_out` 仍未透出 DB `chain_role`（U1 已记）；本单元写侧响应在路由层 `model_copy` 补丁真值，通用 `GET /plan-runs/{id}` 待 catalog 跟进（可随 U4 或独立小单）。
- 专用 audit action 名若产品需要可读性，另开单扩 allowlist。
