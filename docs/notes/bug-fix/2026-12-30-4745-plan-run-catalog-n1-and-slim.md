# plan_run_catalog 列表去 N+1 与列表大字段/深拷贝瘦身（#4745 Unit P0-B）

Status: implemented
Class: bug-fix

## Decision

针对 #4745 根因 2（GET /api/v1/plan-runs?limit=200 单页耗时 11–22s、30s 推高进程 RSS +1.94 GB 的重负载触发针），在仅限服务层白名单内落地修复（含第 1 轮独立复核 R1 返修），OpenAPI Schema、路由层与数据库迁移零改动：

1. **aggregate_plan_run_finishing 终态零查询短路（backend/services/plan_run_devices.py）**：
   - 函数入口先计算 active_jobs = [j for j in jobs if getattr(j, "status", None) not in terminal]（terminal 保持原有三态 COMPLETED / FAILED / ABORTED，与 models.enums.TERMINAL_JOB_STATUSES 同口径，UNKNOWN 不属终态）。
   - 当 not active_jobs 时立即返回固定五键空投影（ui_status=None、finishing_kind_counts=None、finishing_deadline_at=None、finishing_job_count=0、other_active_count=0），保证 0 次 Host 查询与 0 次 attach_finishing_trace_hints（step_trace 窗口查询）。
   - 当 active_jobs 非空时：仅按 active_jobs 的 host_id 查询 Host；新增可选关键字参数 hosts_by_id: Optional[dict[str, Host]] = None，上层传入预取字典（非 None）时不再重复查 Host；attach_finishing_trace_hints(db, active_jobs) 只对非终态 Job 执行，聚合主循环与 ui_status 判定同样只遍历 active_jobs。既有位置/关键字参数与返回键集合 100% 向后兼容。
2. **列表页消除逐 Run 的 JobInstance / Host / step_trace N+1（backend/services/plan_run_catalog.py）**：
   - 私有辅助函数 _batch_finishing_aggregates(db, runs, *, now)：对传入运行集的非终态 JobInstance（plan_run_id.in_(...) 且 status NOT IN TERMINAL_JOB_STATUSES）一次性批量查询并分组；统一预取这批 Job 涉及的全部 Host 构建 hosts_by_id，并一次性调用 attach_finishing_trace_hints(db, job_rows)；随后逐 Run 调用 aggregate_plan_run_finishing(..., hosts_by_id=hosts_by_id) 聚合（attach_finishing_trace_hints 幂等跳过已带 _finishing_trace_hints_ready 的 Job，不重复发 SQL。
   - 普通列表分支（非 want_finishing）：仅对持久化状态为 RUNNING 的 Run 传入 _batch_finishing_aggregates 计算投影；页内全为终态 PlanRun（SUCCESS / FAILED / PARTIAL_SUCCESS）时不发起任何 JobInstance 详情加载查询、Host 查询与 step_trace 查询，仅保留原有 device_counts 的 COUNT(DISTINCT device_id) 分组聚合（device_count 不变）。非 RUNNING 普通 Run 的列表项 ui_status 均为 None。
   - **want_finishing=True 分支（第 1 轮复核 R1 返修后）**：先从候选集 candidates 中过滤出持久化 RUNNING 子集 running_candidates = [pr for pr in candidates if pr.status == PlanRunStatus.RUNNING.value]，只对 running_candidates 调用 _batch_finishing_aggregates(db, running_candidates, now=now)；对非 RUNNING 候选（FAILED / SUCCESS / PARTIAL_SUCCESS / QUEUED / PRECHECK）直接取空投影字典 {}（is_finishing=False、ui_status=None，三个投影字段 finishing_kind_counts / finishing_deadline_at 亦随之均为 None）。非 RUNNING 候选能否进入 matched 完全由 B3 持久化状态多选并集保留逻辑（persisted_values 命中即 keep=True）决定；D1.15 total = len(matched) 精确计数与 skip/limit 分页口径保持原义。
3. **列表 plan_snapshot 延迟加载与响应瘦身**：
   - build_plan_run_list_page 的查询 base 加 defer(PlanRun.plan_snapshot)。
   - _plan_run_out 新增仅关键字参数 include_plan_snapshot: bool = True，列表装配传 False 输出 plan_snapshot=None（条件表达式短路，不访问 deferred 属性，不触发逐行懒加载 SQL）。PlanRunDetailOut.plan_snapshot 原本即为 Optional[dict] = None，OpenAPI 契约零漂移；详情 build_plan_run_detail 默认 True 完整返回 pr.plan_snapshot。已核实前端仅详情页消费 plan_snapshot，列表页零消费，既有测试无一断言列表返回非空 plan_snapshot。
4. **_project_run_context 去除无界 deepcopy**：
   - 顶层改 context = dict(pr.run_context) 后 pop("v2_dispatch_outbox", None)；仅当 dispatch_state 为 dict 时执行 state = dict(state); context["dispatch_state"] = state 再写入派生字段 deadline_at / stale / retryable。本函数的全部写入均被一层浅拷贝隔离，ORM pr.run_context 与 DB 原值零污染（db_session.is_modified(pr) 为 False），同时避免深拷贝随后即被丢弃的 v2_dispatch_outbox。更深层子字典虽共享引用，但本函数及其下游 DTO 装配、序列化路径均不写嵌套字典，不触碰非阻塞观察项。

## Alternatives

- **列表同时 defer(PlanRun.run_context) 或裁剪 run_context**：否决。既有回归测试 test_plan_runs_api.py::test_list_plan_runs_includes_run_context 断言列表项返回 run_context.precheck.phase，且列表消费方（PlanRunAbortDialog、planExecuteDuplicate 等）使用 run_context；finishing 聚合也依赖 run_context 中的 abort_requested。defer 后逐行读取反而制造新的懒加载 N+1。
- **列表非 RUNNING 候选用「投影但不入 ui_status 字段」而非空投影 {}**：否决（R1 明确禁止）——对非 RUNNING 候选即使丢弃 ui_status，先跑聚合仍会发出 JobInstance 详情、Host、step_trace 查询，无法达到 (0,0,0) 零查询判据。
- **对列表 finishing 聚合引入 Redis / NATS KV 缓存**：否决——引入缓存一致性问题且业务事实不存瞬时总线，单页常数级 SQL 预取已足够。
- **顺手修改 guard_owner_valid 租约核验或路由层异步化 / Schema 删 plan_snapshot 键**：不做——超出本单元白名单或属方案明确不改的契约范围（guard_owner_valid 为复核明确列出的非阻塞保留项）。

## Verification

- 前置基线（修改前 origin/main@e4b637498，8 个既有测试文件）：90 passed（48.84s）。run_pytest.py 不加载 .env.test，conftest 启动隔离 postgres:16 testcontainer，不触碰生产库。
- 第 1 轮交付验证：必跑 5 文件 + 6 个关联回归文件共 11 文件 249 passed（119.17 秒）；可逆变异 M1–M5（终态过滤放回、去批量预取、去掉列表 RUNNING 过滤、去 snapshot defer 与列表 None 裁剪、去浅拷贝）全部变红并恢复，恢复后必跑 5 文件 52 passed；扩展读面 100 passed、离线形状契约 19 passed；check:quick 19 道门禁通过；第 1 轮 HEAD 8f5c37693 的 6 项 required CI 全部 SUCCESS、pr-backend-tests-informational 亦 SUCCESS（复核者评论确认）。
- 第 1 轮复核 R1/R2 定向返修验证（基于 R1 修订代码、排除非阻塞项，原 5 文件白名单内）：
  - 新增回归 test_want_finishing_union_all_terminal_runs_zero_queries_and_none_ui_status（pytest.mark.parametrize 覆盖 residual_unknown=False/True 两形态）：构造 200 个 FAILED/SUCCESS Run（各 100 条，每 Run 2 个不同 device_id 的 Job 并带 teardown/patrol 的 StepTrace），分别覆盖纯 COMPLETED 终态 Job 与残留 UNKNOWN Job 两种子形态；调用 build_plan_run_list_page(statuses=["finishing", "FAILED", "SUCCESS"], limit=200)，断言 total == len(items) == 200、Job 详情 / FROM host / step_trace 查询次数严格 (0, 0, 0)、所有项 ui_status is None（且 finishing_kind_counts 为 None、finishing_deadline_at 为 None、device_count=2、列表项 plan_snapshot is None 且所有 SQL 均不含 plan_snapshot 列、响应 run_context 不含 v2_dispatch_outbox）。
  - 既有正向断言保留并补充：statuses=["finishing", "SUCCESS"] 的既有并集断言原样保留；另增显式三值并集 statuses=["finishing", RUNNING, SUCCESS] 正向断言（5 个 RUNNING Run 全部入选且投影与旧口径一致，含 1 个 ui_status="finishing" 且 deadline 非空的真收尾 Run；5 个 SUCCESS 终态 Run 入选但 ui_status/kind_counts/deadline 均为 None；total == len(items) == 预期 ID 集大小）。
  - R1 可逆变异自证（变异与恢复后均删除相关 __pycache__/*.pyc 防 pytest 断言重写缓存复用旧字节码）：将 want_finishing 分支的批量预取入参由 running_candidates 改回全部 candidates 并直取 agg_by_id[pr.id] → 跑 test_plan_run_catalog_perf_4745.py 退出码 1（2 failed, 3 passed），精确失败于新增的两个 R1 参数化用例（pure-terminal 与 residual-unknown）；恢复源文件原字节并清缓存（脚本断言文件内容与原字节完全相等）后复跑全绿。
  - R1 变异恢复后实跑命令（均带 env -u TEST_DATABASE_URL -u DATABASE_URL JWT_SECRET_KEY=stp-test-secret 前缀，经 ./scripts/project_python.sh scripts/run_pytest.py -q）：
    - 必跑 5 文件单独复跑：test_plan_run_catalog_perf_4745.py、test_finishing_trace_hints_bounded_4306.py、test_finishing_projection_u2_4206.py、test_finishing_projection_api_u2_4206.py、test_v2_s5_v1_isolation.py → 54 passed（23.60s）。
    - 必跑 5 文件 + 关联回归共 14 文件（另含 test_plan_runs_api.py、test_plan_run_shape_1520.py、test_plan_parameter_projection_api.py、test_project_routes.py、test_read_api_auth.py、test_finishing_patrol_guard_u8_4206.py、test_atomic_ownership_u12_4206.py、test_plan_run_devices.py、test_plan_run_aggregation_endpoints.py）→ 329 passed（201.24s）。

## Revisit

- **列表非 RUNNING Run 的 ui_status 与详情接口的差异（R1 后口径）**：在普通列表与 want_finishing 多选并集列表中，非 RUNNING 候选统一不投影 finishing，ui_status=None；被持久化状态并集保留的 FAILED / SUCCESS / QUEUED / PRECHECK 候选同样 ui_status=None，UI 徽标回落持久化 status（status 字段本身不变）。这对「FAILED 终态 Run 残留宽限期 UNKNOWN Job」避免了旧实现徽标误显 RUNNING 的误导；对 QUEUED / PRECHECK 极端回队后残留 PENDING Job 的边缘情形，列表徽标同样回落持久化状态，与 stats 按持久化状态计数（D1.16）一致。**详情接口 build_plan_run_detail 未改动，仍调用 _plan_run_is_finishing_projection 保留旧聚合（可能投出 ui_status="running"），因此列表与详情在这类隔离残留态上的 ui_status 并不要求一致。**
- **大字段与峰值内存未完全闭环（沿用复核者 C 项非阻塞结论）**：want_finishing 为精确 total 仍加载全部候选 Run 行；列表项 run_context 仍整列读取（仅在 Python 侧浅拷贝剥离 v2_dispatch_outbox），非终态活跃 Job 的 pipeline_def 等字段仍随行返回，原现场 RSS 增长还需后续 P1 专项定位（不在本单元扩面）。
- **guard_owner_valid 租约核验查询保留（非阻塞）**：project_job_finishing 计算 finishing_deadline_at 时仍会经 job_guard_deadline → guard_owner_valid 对设备 lease JOIN host 做单设备所有权查询（防误标权威谓词）；故混合页消除的是 200× Host 实体预取与 step_trace 窗口 N+1，而非承诺该路径全部 SQL 绝对常数级。后续若要批量化，须另立单元保证逐 Job 等值语义且绝不放宽安全校验。
- **PR 交付状态**：PR #4764 保持 draft、合入前复核：必须，R1/R2 返修推送后待第 2 轮独立复核；ready、auto-merge 与合入均由 Owner 决定。
