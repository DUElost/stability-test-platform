# 2026-12-02: 限制 `attach_finishing_trace_hints` 预取巡检历史行数（#4306）

Status: implemented
Class: bug-fix

- **Issue**: #4306（关联 #4206 B12-U8、PR #4285）
- **Scope**: `backend/services/plan_run_devices.py`, `backend/tests/services/test_finishing_trace_hints_bounded_4306.py`

## Decision

将 `attach_finishing_trace_hints` 的全量明细查询改写为单次 `UNION ALL` 批量查询：

1. **阶段先后**：按 `(job_id, stage)` 使用 `ROW_NUMBER() OVER (PARTITION BY job_id, stage ORDER BY original_ts DESC, id DESC)` 仅取 `rn = 1`（`stage IN ('teardown', 'init', 'patrol')`、`event_type = 'STARTED'`），完整保留 U8/C12 的阶段先后与同时间戳按 `StepTrace.id` 判序语义；每个 Job 至多返回 3 行（`init` / `patrol` / `teardown` 各 1 行）。
2. **`init` 足迹族**：以 `SELECT DISTINCT job_id, step_id` 仅取 `stage = 'init'` 且 `event_type = 'STARTED'` 的去重步骤集，保留 `_footprint_families_from_init_traces` 所需的全部 `init` 足迹族，且返回行数与巡检/初始化重复次数无关。
3. **对外契约**：`attach_finishing_trace_hints` 写入的 `_finishing_teardown_started`、`_finishing_footprint_families`、`_finishing_trace_hints_ready` 与四面读入口（`aggregate_plan_run_finishing`、`build_plan_run_devices_minimap`、`build_plan_run_devices`、`build_plan_run_job_detail`）输出字段保持不变。
4. **索引决策**：暂不新增 `step_trace` 复合/部分索引。隔离 PostgreSQL 16.16 `EXPLAIN (ANALYZE, BUFFERS)`（10 Jobs × 2,000 条 `patrol` `STARTED`，共 20,010 行）实测：现有 `idx_step_trace_job` + `idx_step_trace_job_stage` 下 `Incremental Sort` + `WindowAgg` 耗时 `8.224 ms`（返回 30 行），新增部分复合索引可消去排序将耗时降至 `3.801 ms`，但 `step_trace` 为高频写入表且无显著瓶颈，收益不足以抵消写放大与迁移成本。

## Alternatives

1. **分两次独立查询（先查 `latest_stage` 再查 `distinct init`）**：语义等价，但多一次 DB 往返；`UNION ALL` 保持单次往返与原有批量查询形态。
2. **新增部分复合索引 `(job_id, stage, original_ts DESC, id DESC) WHERE event_type = 'STARTED' AND stage IN ('teardown', 'init', 'patrol')`**：可省去 `Incremental Sort`（`8.224 ms -> 3.801 ms`），但 `WindowAgg` 仍需扫描同批行且增加高频表写放大，当前不引入。

## Verification

- **基线复现（优化前，隔离 PostgreSQL）**：1 个 `PATROL_SLEEP` Job + 2,000 条 `patrol` `STARTED` → `query_count=1`, `returned_rows=[2000]`, `teardown_started=False`。
- **优化后（隔离 PostgreSQL）**：
  - 1 个 `PATROL_SLEEP` Job + 2,000 条 `patrol` `STARTED`：`query_count=1`, `returned_rows=[1]`, `teardown_started=False`（2,000 行 → 1 行）。
  - 固定 3 个 Job 与步骤集合，重复巡检历史从 50 → 500 → 2,000 增长：`query_count=1` 保持不变，返回行数恒为 `[12, 12, 12]`。
  - 同时间戳按 `StepTrace.id` 判序、历史 `teardown` 后恢复 `patrol` vs `patrol` 后进入真实 `teardown`、设备列表分页（`skip`/`limit`）与 Minimap（7 字段）等价性全部通过。
- **测试命令**：
  - `backend/tests/services/test_finishing_trace_hints_bounded_4306.py` + `backend/tests/services/test_finishing_patrol_guard_u8_4206.py`：19 passed (5.21s)
  - `backend/tests/services/test_plan_run_devices.py` + `backend/tests/services/test_finishing_projection_u2_4206.py` + `backend/tests/api/test_plan_run_b2_3_minimap_pagination_job_83.py` + `backend/tests/api/test_plan_run_stuck_alignment.py`：29 passed (9.50s)
  - `scripts/run_gates.py check:quick`：`env-inventory` OK、`ruff` All checks passed!（`eslint` 因 worktree 未安装 `node_modules` 未执行，本 PR 无前端改动）。

## Revisit

- 若生产慢查询观测到单 Run 设备数 × 巡检次数导致 `step_trace` 内部排序成为瓶颈（`> 50 ms`），可依据本次 `EXPLAIN (ANALYZE, BUFFERS)` 基线补充 `CONCURRENTLY` 部分复合索引 `(job_id, stage, original_ts DESC, id DESC) WHERE event_type = 'STARTED' AND stage IN ('teardown', 'init', 'patrol')`。
