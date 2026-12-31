# plan_run_catalog 列表去 N+1 与列表大字段/深拷贝瘦身（#4745 Unit P0-B）

Status: implemented
Class: bug-fix

## Decision

针对 #4745 根因 2（`GET /api/v1/plan-runs?limit=200` 单页耗时 11–22s、30s 推高进程 RSS +1.94 GB 的重负载触发针），在仅限服务层白名单内落地三项修复，OpenAPI Schema、路由层与数据库迁移零改动：

1. **`aggregate_plan_run_finishing` 终态零查询短路（`backend/services/plan_run_devices.py`）**：
   - 函数入口先计算 `active_jobs = [j for j in jobs if getattr(j, "status", None) not in terminal]`（`terminal` 保持原有三态 `COMPLETED` / `FAILED` / `ABORTED`，与 `models.enums.TERMINAL_JOB_STATUSES` 同口径，`UNKNOWN` 不属终态）。
   - 当 `not active_jobs` 时立即返回固定五键空投影（`ui_status=None`、`finishing_kind_counts=None`、`finishing_deadline_at=None`、`finishing_job_count=0`、`other_active_count=0`），保证 0 次 `Host` 查询与 0 次 `attach_finishing_trace_hints`（`step_trace` 窗口查询）。
   - 当 `active_jobs` 非空时：仅按 `active_jobs` 的 `host_id` 查询 `Host`；新增可选关键字参数 `hosts_by_id: Optional[dict[str, Host]] = None`，上层传入预取字典时不再重复查 `Host`；`attach_finishing_trace_hints(db, active_jobs)` 只对非终态 Job 执行，聚合主循环与 `ui_status` 判定同样只遍历 `active_jobs`。既有位置/关键字参数与返回键集合 100% 向后兼容。
2. **列表页消除逐 Run 的 `JobInstance` / `Host` / `step_trace` N+1（`backend/services/plan_run_catalog.py`）**：
   - 新增 `_batch_finishing_aggregates(db, runs, *, now)`：对候选 Run 的非终态 `JobInstance`（`plan_run_id.in_(...)` 且 `status.notin_(TERMINAL_JOB_STATUSES)`）一次性批量查询，按 `plan_run_id` 分组；统一预取这批 Job 涉及的全部 `Host` 构建 `hosts_by_id`，并一次性调用 `attach_finishing_trace_hints(db, job_rows)`；随后逐 Run 调用 `aggregate_plan_run_finishing(..., hosts_by_id=hosts_by_id)` 纯计算聚合（`attach_finishing_trace_hints` 幂等跳过已带 `_finishing_trace_hints_ready` 的 Job，因此不会重复触发 SQL）。
   - 普通列表分支（非 `want_finishing`）：只对持久化状态为 `RUNNING` 的 Run 调用 `_batch_finishing_aggregates`；当页内全部为终态 `PlanRun`（`SUCCESS` / `FAILED` / `PARTIAL_SUCCESS`）时不发起任何 `JobInstance` 详情加载查询、`Host` 查询与 `step_trace` 查询，仅保留原有 `device_counts` 的 `COUNT(DISTINCT device_id)` 分组聚合查询（`device_count` 口径不变）。
   - `want_finishing=True` 分支同样复用 `_batch_finishing_aggregates` 批量预取候选 Run 的非终态 Job / Host / StepTrace，保持 D1.15 精确 `total` 与 B3 持久化 `status` 多选并集语义不变。
3. **列表 `plan_snapshot` 延迟加载与响应瘦身**：
   - `build_plan_run_list_page` 的 `base = select(PlanRun).options(joinedload(PlanRun.project), defer(PlanRun.plan_snapshot))`。
   - `_plan_run_out` 新增仅关键字参数 `include_plan_snapshot: bool = True`，列表装配传 `include_plan_snapshot=False` 输出 `plan_snapshot=None`（条件表达式短路，绝不触碰 deferred 属性从而杜绝 ORM 逐行懒加载）。`PlanRunDetailOut.plan_snapshot` 原本即为 `Optional[dict] = None`，OpenAPI 契约零变更；`build_plan_run_detail` 走默认 `True` 继续完整返回 `pr.plan_snapshot`（已核实前端仅 `PlanRunDetailPage` 消费 `plan_snapshot`，`PlanRunListPage` 零消费，既有测试亦无一断言列表返回非空 `plan_snapshot`）。
4. **`_project_run_context` 去除无界 `deepcopy`**：
   - 顶层改 `context = dict(pr.run_context)` 后再 `context.pop("v2_dispatch_outbox", None)`；仅当 `dispatch_state` 为 `dict` 时执行 `state = dict(state); context["dispatch_state"] = state` 再写入派生字段 `deadline_at` / `stale` / `retryable`。本函数的全部写入（pop 顶层 outbox 与改 `dispatch_state` 三个标量键）均被一层浅拷贝隔离，ORM `pr.run_context` 与 DB 原值零污染（`db_session.is_modified(pr)` 保持 `False`），同时避免先深拷贝巨大 `v2_dispatch_outbox` 再丢弃的无效开销。

## Alternatives

- **列表同时 `defer(PlanRun.run_context)` 或裁剪 `run_context`**：否决。既有回归测试 `test_plan_runs_api.py::test_list_plan_runs_includes_run_context` 明确断言列表项返回 `run_context["precheck"]["phase"]`（准入预检进度在列表卡片展示），且 finishing 聚合依赖 `run_context` 中的 `abort_requested` 判定解除覆盖；若 defer 后逐行读取反而会制造新的懒加载 N+1。本单元仅剥离列表不消费的大字段 `plan_snapshot` 并在 Python 侧浅拷贝丢弃 `v2_dispatch_outbox` 引用。
- **在 `aggregate_plan_run_finishing` 内对所有传入 Job 继续跑 `attach_finishing_trace_hints` 再靠循环 `continue` 跳过**：否决——这正是 #4745 现场 `step_trace` 窗口查询 N+1 的直接来源，且终态 Job 的 traces 会污染 `job_ids` 扇出。
- **把列表 finishing 聚合结果缓存到 Redis / NATS KV 或复用详情投影字段**：否决——引入瞬时态缓存一致性风险（违反「NATS / Redis 不作为业务事实存储」与列表实时性预期），且本问题用单页常数级 SQL 预取即可根治，无需新增基础设施。
- **顺手修改 `project_job_finishing` 的 `job_guard_deadline` / `guard_owner_valid` 按设备租约逐行复核查询，或修改路由层改异步引擎 / Schema 删除 `plan_snapshot` 键**：不做——均超本单元文件白名单或属方案明确不改的契约范围；通过批量预取 `Host` 与 `StepTrace` 已在白名单内消除列表 N+1 主体。

## Verification

- 前置基线（修改前 `origin/main@e4b637498`）：`./scripts/project_python.sh scripts/run_pytest.py -q backend/tests/services/test_finishing_trace_hints_bounded_4306.py backend/tests/services/test_finishing_projection_u2_4206.py backend/tests/services/test_finishing_patrol_guard_u8_4206.py backend/tests/api/test_finishing_projection_api_u2_4206.py backend/tests/test_v2_s5_v1_isolation.py backend/tests/api/test_plan_runs_api.py backend/tests/api/test_plan_run_shape_1520.py backend/tests/api/test_plan_parameter_projection_api.py` → **90 passed**（`run_pytest.py` 不加载 `.env.test`，由 conftest 启动隔离 `postgres:16` testcontainer，不触碰生产库）。
- 修改后必跑 + 扩展回归（隔离 PG testcontainer，`./scripts/project_python.sh scripts/run_pytest.py -q`）：
  - 必跑 5 文件：`test_plan_run_catalog_perf_4745.py`、`test_finishing_trace_hints_bounded_4306.py`、`test_finishing_projection_u2_4206.py`、`test_finishing_projection_api_u2_4206.py`、`test_v2_s5_v1_isolation.py` → 与扩展文件合计跑 11 文件：**249 passed**（含 `test_plan_runs_api.py`、`test_plan_run_shape_1520.py`、`test_plan_parameter_projection_api.py`、`test_project_routes.py`、`test_read_api_auth.py`、`test_finishing_patrol_guard_u8_4206.py`）；可逆变异恢复后对必跑 5 文件单独复跑 → **52 passed**。
- 新增测试覆盖（`test_plan_run_catalog_perf_4745.py` 与 `test_finishing_trace_hints_bounded_4306.py`，均用 `sqlalchemy.event.listen(engine, "before_cursor_execute", ...)` 统计真实 SQL）：
  - 全终态 Job / 空 Job 列表传入 `aggregate_plan_run_finishing` 断言 SQL 列表严格 `== []`，返回五键精确相等且 `_finishing_trace_hints_ready` 未被写入；混合 Job 传入时断言 `Host` 仅查 1 次且参数不含终态 Job 的 `host_id`、`step_trace` 仅查 1 次。
  - 25 个终态 Run（带大体积 `plan_snapshot` / `run_context` / 终态 `JobInstance` / `StepTrace`，commit 后 `expunge_all`）：列表页总 SQL ≤ 10（实测 5 条）、`limit=5` 与 `limit=200` 语句数完全相等、JobInstance 详情查询 `== 0`、`FROM host` 查询 `== 0`、`step_trace` 查询 `== 0`、所有 SQL 均不含 `plan_snapshot`、列表项 `plan_snapshot is None` 且 `device_count` 精确；`build_plan_run_detail` 与 `GET /api/v1/plan-runs/{id}` 完整返回原 `plan_snapshot`，`GET /api/v1/plan-runs` 列表 JSON 中 `plan_snapshot` 键在场且为 `null`。
  - 5 个 `RUNNING`（1 个含 2 台真实 disarm guard + 有效租约的 finishing 设备 + 1 台 COMPLETED，另 4 个普通 RUNNING/PENDING + 终态 Job）+ 15 个终态 Run：与逐 Run 旧口径 `aggregate_plan_run_finishing(全量 jobs)` 的 `ui_status` / `finishing_kind_counts` / `finishing_deadline_at` 逐一相等（并锚定 `finishing_kind_counts[teardown_disarm] == 2`、`finishing_deadline_at is not None` 防同源偏移），`FROM host` 与 `step_trace` 查询均 `== 1`（≤ 1），非终态 Job 只发 1 条带 `NOT IN` 的批量 SQL 且参数不含终态 Run ID；`status=finishing` 与 `status=["finishing", "SUCCESS"]` 并集筛选语义不变。
  - 含 `v2_dispatch_outbox` 与 `dispatch_state` 的 `run_context` 经 `_project_run_context` / 列表 / 详情与 `commit()` 后，用全新 `Session` 从 DB 重读核对 `run_context` 与 `result_summary` 逐字节等于原字典，ORM `is_modified` 为 `False`。
- 可逆变异自证（每次变异与恢复后均删除相关 `__pycache__/*.pyc` 防 pytest 断言重写缓存复用旧字节码；全部恢复后 `git diff` 核对源码与测试保持修复态）：
  - M1 将终态过滤放回 `Host` / `attach_finishing_trace_hints` 查询之后 → `test_finishing_trace_hints_bounded_4306.py` 2 项新用例变红（exitCode=1，`2 failed, 4 passed`）。
  - M2 去掉 `_batch_finishing_aggregates` 的批量 hints 预取与 `hosts_by_id` 复用（退回逐 Run 查 `Host` / `step_trace`）→ 混合页用例变红（exitCode=1，`1 failed, 2 passed`）。
  - M3 去掉普通列表分支的 `PlanRun.status == RUNNING` 非终态筛选 → 终态页与混合页 SQL 常数界用例同时变红（exitCode=1，`2 failed, 1 passed`）。
  - M4 去掉 `defer(PlanRun.plan_snapshot)` 与列表 `include_plan_snapshot=False` → 终态页与混合页 `plan_snapshot` 断言同时变红（exitCode=1，`2 failed, 1 passed`）。
  - M5 将 `_project_run_context` 的 `dict(...)` 浅拷贝改回原引用直改 → `test_project_run_context_shallow_copy_never_mutates_orm_or_db` 变红（exitCode=1）。

## Revisit

- **终态 Run 残留非终态 Job 时的列表 `ui_status` 变化（按方案预期）**：旧实现对 `FAILED` 终态 Run 若仍有宽限期内的 `UNKNOWN` Job 会投出 `ui_status="running"`，前端 `getPlanRunDisplayStatus` 会据此把徽标显示为 `RUNNING`（掩盖 `FAILED`）；本实现按契约对终态 Run 跳过 finishing 投影返回 `ui_status=None`，UI 回落展示持久化 `status`。同样，`QUEUED` / `PRECHECK` Run 若在准入回队后残留已物化的非终态 `PENDING` Job，列表 `ui_status` 由旧的 `"running"` 变为 `None`（徽标显示 `QUEUED` / `PRECHECK`，与 `stats` 按持久化状态计数 D1.16 一致）；`item.status` 本身始终不变。
- **大字段剩余面**：列表项 `run_context` 因列表卡片展示 precheck 进度而继续整列读取，`v2_dispatch_outbox` 字节仍在 DB 传输层随行返回（仅 Python 序列化前剥离）。若后续实测 `run_context` 列体积仍构成瓶颈，应单独立项评估专用列表列投影或 JSONB 子键投影（属 SQL/契约形态变更，不在本单元白名单）。
- **`guard_owner_valid` 租约核验查询**：对真正处于解除保护窗口且需计算 `finishing_deadline_at` 的 Job，`project_job_finishing` 仍会调用 `job_guard_deadline` → `guard_owner_valid`（`device_lease JOIN host`）做单设备租约所有权核验；这是防误标的权威安全谓词，本单元未改动。若大规模同 Run 集中进入 disarm 时该查询成为热点，需由后续单元专项设计批量预取 + 逐 Job 严格等值比对（不得放宽校验）。
- 扩展读面回归：`./scripts/project_python.sh scripts/run_pytest.py -q` 运行 `test_plan_run_script_identity_3350.py`、`test_plan_run_export.py`（api/services）、`test_plan_run_devices.py`、`test_plan_run_summary_artifacts.py`、`test_plan_run_job_detail_terminal_flags_u7_4206.py`、`test_plan_run_b2_3_minimap_pagination_job_83.py`、`test_plan_run_aggregation_endpoints.py` → **100 passed**；离线契约 `tests/test_api_response_shape_contract.py`、`tests/test_plan_run_passing_statuses_single_source.py`（`DATABASE_URL` 指本机废弃端口 + 虚拟 `JWT_SECRET_KEY`）→ **19 passed**。
- 门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick` → **[OK] check:quick (19 gates)**（ruff、compileall、layering C1–C5、inner-imports 602≤602、god-files、gov-surface S1–S15（含 S10 Agent Note）、sync-db-ratchet、openapi-drift（286 路径 / 613 Schemas 零漂移）全绿；本 worktree 的 `frontend/node_modules` 为链接主 checkout 依赖并补齐本地缺失的 `openapi-typescript` 链接的本地目录，未改任何前端 git 文件）。
- PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）在提交 draft PR 后跟踪（pending）。
