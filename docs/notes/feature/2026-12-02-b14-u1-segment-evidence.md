# B14-U1：段身份、持久证据接收与跑次内影子投影

Status: implemented
Class: feature

- **关联单**：Refs #4310, Refs #4263
- **技术基准**：ADR-0068 v0.2（D1–D4）与 #4263 v0.2（§2、§3、§5–§7）

## Decision

1. **共享契约 (`backend/agent/contracts/segment_evidence.py`)**：
   - 纯标准库实现，冻结 D1 封套（`schema_version=1`、`derive_segment_id(job_id, slot_key)`、`derive_trace_event_id(...)`、`compute_observation_digest(...)`）、`extract_frozen_segments_from_pipeline_def`、§5 容量编码与缺口降级（`MAX_MATERIAL_RECORD_BYTES=4096`、`MAX_MATERIALS_PER_SEGMENT=1024`、`NORMAL_MATERIAL_CAP=1008`、`MAX_PROJECTION_SUMMARY_BYTES=4096`、`PROGRESS_MERGE_WINDOW_SECONDS=3600`）及 D2–D4 确定性投影求值器 `evaluate_segment_projection`。
2. **Agent 持久记录与运行时 (`backend/agent/registry/local_db.py`、`backend/agent/segment_evidence_runtime.py`、`pipeline_engine.py`、`pipeline_runner.py`、`job_runner.py`)**：
   - `LocalDB` 经幂等 `_ensure_segment_evidence_schema()` 升级新增 `segment_instance_state`、`segment_action_intent`、`segment_observation_log` 三表，独立于 `patrol_checkpoint_store`。
   - 动作前先写 `PENDING_ACTION` 意图；崩溃恢复三窗口按 `init_completed`、可靠回读或不确定停机处理（不确定时不盲目重跑破坏性 setup）；观测序号水位与 60 分钟纯进度合并窗口均不依赖设备时钟；同键异内容在 Agent 与控制面均保留冲突双方。
3. **控制面模型、迁移、入库与影子读 (`backend/models/segment_evidence.py`、`b14u1e2f3a4b_add_segment_evidence_tables.py`、`backend/services/segment_evidence.py`、`reconciler.py`、`agent_claim.py`、`agent_recovery.py`、`cron_scheduler.py`、`segment_evidence.py` 路由)**：
   - 新增单数表 `segment_projection` 与 `segment_evidence_material`，随 `run_retention_cleanup` 一起清理。
   - 认领与恢复下发冻结 `segment_bindings` 及 `segment_watermarks`；`reconcile_step_traces` 在现有有效租约 409 门禁之后消费 `metadata.segment_evidence`，执行去重、同动作单元归并、60 分钟节流与 1024/4096B 限量。
   - 新增影子只读端点 `GET /api/v1/plan-runs/{run_id}/segment-evidence-shadow`，先全量聚合再分页，不改动既有 Job 终态、MTBF 分母或 `test_case_result`。

## Alternatives

- **不在 `StepTrace` 之外另建表，直接每次查询扫描 `step_trace` JSONB**：被否决，因普通 patrol trace 体积无界且无法在 1024 条 / 4096 B 逻辑预算内独立留存标准化复核材料与冲突记录。
- **在 `PipelineEngine` 内直接内联全部 SQLite/节流逻辑**：改为抽离 `SegmentEvidenceRuntime`，降低主引擎侵入度并便于独立单测。

## Verification

- **Agent 隔离单测** (`backend/agent/tests/test_b14_u1_segment_evidence_agent.py`)：6 passed（双静态槽位、SQLite 幂等升级与序号水位、三窗口崩溃恢复、60 分钟纯进度合并、同键异内容冲突、4095/4096/4097 UTF-8 多字节边界、409 不改写 token）。
- **控制面隔离 PostgreSQL + 关联回归** (`backend/tests/services/test_b14_u1_segment_evidence_pg.py`, `test_agent_step_status.py`, `test_test_case_result_ingest.py`)：15 passed（双槽位、重传幂等、同键异内容冲突、同动作多事件去重、token 轮换 409、缺失原件状态保留、未枚举历史 Job、宿主 ADB 未覆盖、整段反证 0 vs 局部未知、先聚合后分页、1024 配额溢出与降级、retention 清理）。
  - 隔离 PG 夹具实测（3 个段投影，其中 1 段压测至配额溢出）：`proj_rows=3`, `mat_rows=1012`, `mat_logical_bytes=439990`, `proj_rel_bytes=1146880`, `proj_idx_bytes=81920`, `mat_rel_bytes=925696`, `mat_idx_bytes=335872`。
- **AST import 边界** (`tests/test_agent_import_boundary.py`)：9 passed。
- **本地门禁** (`./scripts/project_python.sh scripts/run_gates.py check:quick`)：待复跑确认全绿。
- **远端 CI**：pending（Draft PR 打开后由 GitHub Actions 执行）。

## Revisit

- U2（#4263 §6）与 U3（#4263 §6）接入 `powercycle_*` / `aging_ddr_*` 脚本产出 `StepResult.metadata["segment_evidence"]` 及真机校准。
- U4 对接 `build_plan_run_segment_evidence_shadow` 至 PlanRun 详情与导出。
