# /metrics 移出事件循环 + 首错 fail-fast 熔断与事件循环同步 DB 静态棘轮（#4745 Unit P0-A）

Status: implemented
Class: bug-fix

## Decision

针对 `#4745` 根因 1（`async def metrics()` 在唯一事件循环上串行执行 13 组同步 DB 刷新，sync 池触顶时单轮冻结事件循环约 24–25s）与根因 3 附带的调度器选主阻塞，落地四件事。初始白名单 9 文件；2027-01-01 Owner「方案 A」裁决正式增补 `backend/tests/realtime/test_p3_3_multi_instance.py` 为第 10 个白名单文件（仅适配 `test_with_leadership_skips_async_when_not_leader` 的异步 mock 目标），不修改 `database.py` 连接池配额或外部刷新模块。

1. `/metrics` 移出事件循环 + 单飞防堆积（`backend/api/routes/metrics.py`）：
   - `metrics` 改为同步 `def`（`verify_metrics_access` 保持 `def` 不变），Starlette/FastAPI 将其放进 worker 线程池执行，同步 DB I/O 不再占用 asyncio 事件循环。
   - docstring 保持原字面量不变（FastAPI 将 docstring 导出为 OpenAPI `description`，改 docstring 会触发 ADR-0078 `openapi-drift` 门禁）；设计说明写入函数内 `#` 注释。
   - 模块级 `_METRICS_REFRESH_LOCK`（`threading.Lock`）：`acquire(blocking=False)` 未抢到锁时打 `metrics_refresh_skipped_inflight`（INFO）并立即渲染当前内存态 `get_metrics_response()` 返回 HTTP 200，不排队占用 worker 线程或连接池。
2. 首错 `TimeoutError` / 过载 fail-fast 熔断（同在 `metrics.py`）：
   - 13 组刷新按固定顺序组织为 `(group_name, callable)` 列表在单次抓取循环中逐组执行（callable 内保留对模块全局刷新函数的直接调用，兼容既有 monkeypatch 及 `tests/test_host_health_reason_surface.py` 的 AST 生产者接线守卫）。
   - 当任一刷新组命中 `sqlalchemy.exc.TimeoutError` 或 `backend.core.exception_log.is_db_overload(exc)` 时立即中止剩余组，打结构化 warning `metrics_refresh_short_circuited failed_group=<name> skipped_groups=<count>` 并渲染内存态指标返回 HTTP 200。
   - 关键机制（不改外部刷新文件的约束；第 1 轮复核 B1 后改为 DB 代理直测）：13 个刷新函数内部均有 `except SQLAlchemyError`（或 `except Exception`）吞异常逻辑，仅在外层循环 `try/except` 抓不到被吞的 `TimeoutError`。现由 `_MetricsDbCallProxy` 透明代理传入刷新函数的 `Session`（链式 `query()` 返回的新 `Query` 亦递归代理，`__iter__` 同样观测），在每次 DB 方法调用边界捕获 `Exception`：命中 `_is_metrics_failfast_exc`（`sqlalchemy.exc.TimeoutError` 或 `is_db_overload`）时记入本次抓取局部的 `_MetricsFailfastState.exc`，随后**原样重抛**给组内既有 `except SQLAlchemyError`（含其 `rollback()` 与 warning 分支）。循环在当前组返回后检查 `state.exc` 非空即立即熔断（单轮 DB 等待 ≤ 1×`pool_timeout` + 极小开销）。
   - 非过载 SQL 异常（例如 catalog 缺列 `ProgrammingError`、SQLSTATE `42703`）不触发熔断：代理只记录过载/超时，`state.exc` 保持 `None`，沿用原语义继续执行后续组。机制不挂任何 logger handler、不使用线程局部状态，`state` 为单次抓取栈上局部对象，单飞锁在唯一 `finally` 释放；外层 `try/except` 仅作直接抛出路径兜底。熔断不依赖 `STP_LOG_LEVEL` 或任何 logger 的 `level`/`propagate`。
3. 异步调度选主（`backend/core/leader_election.py`、`backend/scheduler/app_scheduler.py`）：
   - 新增 `hold_scheduler_leadership_async(job_name)`：通过 `await db_mod.async_engine.connect()` 独占一条 asyncpg `AsyncConnection`（既不阻塞事件循环，也不争抢 5+5 sync 池）。豁免与 fail-closed 契约与同步版一致：`STP_SCHEDULER_LEADER_ELECTION=0` / `TESTING=1` / SQLite / 非 Postgres → `yield True`；连接或取锁异常 → `scheduler_leadership_fail_closed` warning + `yield False`；连接成功后方言非 Postgres → `yield True` 并归还连接。
   - 继承 `#703` 三项事务不变量：① `pg_try_advisory_lock` 成功后立即 `await conn.commit()`（持锁连接不停在 `idle in transaction`）；② 整个 `yield True` 期间独占该 `AsyncConnection`（用 `Connection` 而非 `Session`，避免 `Session.commit()` 归还连接）；③ 退出采用**嵌套 `try...finally`**：`finally` 内 `if acquired:` 子块负责 `pg_advisory_unlock` + `commit()`（普通 `Exception` 记 warning 后 `invalidate()`；`BaseException` 含 `asyncio.CancelledError` 先 `invalidate()` 后原样 `raise`），**外层 `finally`** 无条件执行 `await conn.close()`。这样即使 unlock 在途 I/O 被取消（`CancelledError` 属于 `BaseException`），也不会跳过同一 `finally` 体后面的 `close()` 语句。外层 `finally` 中 `await conn.close()` 只捕获 `Exception`（R2-B2 收窄）：unlock 取消路径中原取消由 `raise` 继续传播且 close 正常收尾；而在正常/未获锁退出（无原取消待传播）时，`close()` 首次收到的新 `CancelledError` 不被吞掉、原样向上传播给调用方。
   - `_with_leadership` 的 `async_guard` 改为 `async with hold_scheduler_leadership_async(job_name) as is_leader:`（顶层导入），`sync_guard` 保持同步 `hold_scheduler_leadership` 不变。函数内 import 计数净变化为 0（`async_guard` 减 1、`leader_election` 增 1），`inner-imports` 棘轮保持 602/602 无需改基线。
4. 事件循环同步 DB 静态棘轮（`tools/dev/check_sync_db_ratchet.py`）：
   - 威胁模型：防误改复发（非防刻意混淆绕过）；纯标准库 AST，适配裸 Python `lint` 门禁。
   - 形态 1：`backend/api/routes/*.py` 中任意 `ast.AsyncFunctionDef` 的参数默认值或参数类型注解（含 `Annotated`）出现 `Depends(get_db)`（支持 `Depends` / `get_db` 的 `as` 别名及属性形态）。支持形态以外的动态 `Depends(<非 Name/Attribute>)` 参数或签名内脱离 `Depends` 的裸 `get_db` 引用 fail-closed 标 `manual_classify:*`（判红交人工分类）。
   - 形态 2：`backend/scheduler/*.py` 中任意 `ast.AsyncFunctionDef` 函数体内 `ast.Name` / `ast.Attribute` 精确命中 `hold_scheduler_leadership`、`SessionLocal`、`get_db` 或 `engine.connect`（`engine` 或 `*.engine` 属性的 `connect`，不匹配 `async_engine` / `AsyncSessionLocal` / `hold_scheduler_leadership_async`）。
   - 基线 `LEGACY_ASYNC_ROUTE_SYNC_DB_ALLOWLIST` 精确登记 19 个 `(rel_path, func_name)`（只降不升，陈旧条目判红；`metrics.py::metrics` 不进基线且列入 `PERMANENT_ASYNC_ROUTE_SYNC_DB_BAN`，即使写入基线也判红）；调度器基线 `LEGACY_ASYNC_SCHEDULER_SYNC_DB_ALLOWLIST` 恒为空集。
   - 运行时语义归属：事件循环非阻塞、单飞与首错熔断由 `backend/tests/api/test_metrics_offloop_failfast_4745.py` 承担；离线调用序与选主接线由 `tests/test_leader_election.py` 承担；真 PG `asyncpg` 事务与作废连接语义由 `backend/tests/core/test_leader_election_txn.py` 承担；静态棘轮接入 `--self-test` 与 `main()`，由 CI `lint` 与 `run_gates` 的 `sync-db-ratchet` 门禁及 `tests/test_sync_db_ratchet.py` 拦截回流。

## Alternatives

- **后台定时刷新内存快照**：放弃。偏离契约要求的「`dependency_overrides[get_db]` 下 `GET /metrics` 同步断言立即刷新指标 100% 兼容」，并额外引入后台周期任务与快照新鲜度语义；后续 P2 若要改为后台快照需另立契约。
- **只靠外层循环 `try/except TimeoutError` 捕获**：不可行。13 个刷新函数内部已把 `TimeoutError` 作为 `SQLAlchemyError` 子类吞掉，外层捕获不到，正是生产现场 12×2s 刷屏的根因。
- **临时日志 Handler 截获 warning `exc_info`（首轮实现，第 1 轮复核 B1 后弃用）**：放弃。`STP_LOG_LEVEL=CRITICAL` 下 `logger.warning` 在创建 `LogRecord` 之前就被过滤，临时 handler 完全收不到异常，后 12 组继续全跑（复核探针实测 12 次调用）；子 logger `propagate=False` 同样会漏。日志级别与传播链不是数据库失败事实，首错熔断控制流不得依赖它。
- **SQLAlchemy `handle_error` 事件或全局 monkeypatch `Session.execute`**：放弃。`handle_error` 面向 DBAPI 游标异常，覆盖不到 `QueuePool` checkout 阶段直接抛出的 `TimeoutError`；全局改 `Session` 类方法会波及同进程其它并发请求线程。改用仅作用于传入本批 13 个刷新函数的透明代理，并递归包装 `query()` 返回的 `Query` 对象——链式 `.all()`/`.scalar()` 的终点方法因此也在代理的 `_call` 包装内执行，解决了「`Query` 持有原 Session 绕过外层代理」的问题。
- **在 `async_guard` 用 `asyncio.to_thread(hold_scheduler_leadership)`**：放弃。虽移出事件循环但仍争抢 5+5 sync 池并占用线程池槽位，契约明确走 `async_engine`。

- **外层 `close()` 使用 `except BaseException: pass`（上一轮为保 close 收尾引入，第 2 轮复核 R2-B2 后收窄回 `except Exception`）**：放弃。内层 unlock 取消已有 `raise` 传播原取消，但正常/未获锁退出（`yield False`、无原取消待传播）时，`close()` 回滚取锁事务期间首次收到的新 `CancelledError` 会被直接吞掉，调用方收到正常返回而非取消。处理清理取消必须区分「传播原取消期间做收尾」与「close 首次产生新取消」两个时点。

## Verification
- **第 3 轮收口（R2-B2，2027-01-01）实跑验证**（`metrics.py`、`app_scheduler.py`、`check_sync_db_ratchet.py`、`test_p3_3_multi_instance.py` 本轮字节未改）：
  - 指定 4 文件单进程隔离 PG 复跑：`./scripts/project_python.sh scripts/run_pytest.py backend/tests/core/test_leader_election_txn.py tests/test_leader_election.py backend/tests/api/test_metrics_offloop_failfast_4745.py tests/test_sync_db_ratchet.py -q -p no:cacheprovider -rs` → **59 passed, 0 skipped**（`test_leader_election_txn.py` 8、`tests/test_leader_election.py` 30、`test_metrics_offloop_failfast_4745.py` 13、`test_sync_db_ratchet.py` 8）。
  - 新增真 PG 用例 `test_async_pg_not_leader_close_cancel_propagates` 与既有 unlock 取消用例连跑 3 个独立 pytest 进程稳定性验证：每次均 **2 passed**（真默认 asyncpg 回滚在途取消，无人工延迟）。
  - **R2-B2 可逆变异**（外层 `close()` 的 `except Exception` 改回 `except BaseException`）：离线 `-k close_cancel` **2 failed**（两条新 close 取消用例红）；真 PG `-k cancel` **1 failed, 1 passed**（仅新 close-cancel 用例红，既有 unlock 取消用例保持绿）。恢复后离线 **30 passed**、真 PG **8 passed**（恢复前后清理 `__pycache__`，SHA256 核对一致）。
  - `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`，rc=0**（OpenAPI live+ts 286 路径 / 613 Schemas 零漂移、`inner-imports` 602/602、`gov-surface` 通过）。


- 全部 pytest 经 `./scripts/project_python.sh scripts/run_pytest.py`（cgroup v2 内存硬顶 6 GiB / swap=0）+ `.env.test`（不设 `TEST_DATABASE_URL`）隔离 testcontainers PostgreSQL 16 执行：
  - 最终合并验证（PG 隔离库单进程同跑）：全部 **12 个** `backend/tests/api/test_metrics_*.py`（11 个既有 + 新增 `test_metrics_offloop_failfast_4745.py`，B5 校准后精确计数）+ `test_db_growth_metrics_3327.py` + `test_heartbeat_timing_metrics_3219.py` + `backend/tests/core/test_leader_election_txn.py`（含 4 条异步 PG 基础用例 + 1 条 unlock 在途取消用例）+ `backend/tests/scheduler/test_leader_election.py` + `test_app_scheduler_executors.py` + `backend/tests/realtime/test_p3_3_multi_instance.py`（15 条）+ `test_script_packages_mode_3222.py` + `test_read_api_auth.py` → **164 passed, 0 skipped**。
  - 根目录离线档（CI `pr-agent-tests` 范围）：`tests/test_leader_election.py`（含 3 条新增取消清理用例，共 28 条）、`tests/test_sync_db_ratchet.py`（8 条）、`tests/test_alert_metric_producers.py`、`tests/test_host_health_reason_surface.py` → **53 passed**（`tests/test_leader_election.py` 单跑 28 passed）。
  - CRITICAL 专项：`test_metrics_offloop_failfast_4745.py` 常规跑 **13 passed**；整文件在外部环境变量 `STP_LOG_LEVEL=CRITICAL` 下实跑亦 **13 passed**（新增 5 条 CRITICAL 参数化用例：真实 `_refresh_fleet_gauges` × `pool_timeout`/`53300`、外部真实 `refresh_agent_heartbeat_timing_gauges`/`refresh_db_growth_gauges`/`refresh_device_return_debt_gauges` 在 CRITICAL 下均无后续组调用，调用计数严格为 0，且未产生 warning 日志）。
  - 真 PG unlock 取消测试（`test_async_pg_cancel_during_unlock_io_closes_and_propagates`）：使用独立 `create_async_engine`（避免跨用例跨 loop 池复用），`AsyncConnection.execute` 仅将 unlock 替换为 `SELECT pg_sleep(5), pg_advisory_unlock(:k)`，`unlock` 执行后 `0.1s` 触发 `task.cancel()`。断言 `task.cancelled() is True`、`conn.closed is True`、`conn._proxied.closed is True`、`local_engine.pool.checkedout() == 0`、`pg_locks` 该 key 持有者 `[]` 且其它会话可立即 `pg_try_advisory_lock`。真 PG 全文件单跑 **7 passed**。
- 可逆变异自证（每次变异/恢复均清理 `__pycache__` 并对恢复后文件做 SHA256 一致核对）：
  1. `metrics` 改回 `async def`：运行侧 3 红（`test_metrics_endpoint_is_sync_def_off_event_loop`、`test_slow_refresh_does_not_block_event_loop_health_live`、`test_single_flight_second_concurrent_scrape_returns_immediately`）+ 静态棘轮 CLI 退出 1（点名 `backend/api/routes/metrics.py::metrics`）+ `tests/test_sync_db_ratchet.py` 真实全仓扫描绿 4 断言红（双红达成）；恢复后全绿。
  2. 去掉首错熔断短路（`if state.exc is not None` 置假，首轮变异记录）：4 个首错/过载熔断用例全红、非过载 SQL 错误继续跑 13 组的用例保持绿；恢复后全绿。
  - **第 1 轮复核返修新增 B1/B2 变异（2027-01-01，均清 `__pycache__` 且恢复后 SHA256 一致）**：
    - **B1 变异（绕过代理：`fn(proxy_db)` 改回 `fn(db)`）**：`test_metrics_offloop_failfast_4745.py` **8 failed, 5 passed**——5 条 CRITICAL 用例全部变红 + 3 条组内吞异常熔断用例变红（直接抛异常与非过载用例不受影响）；恢复后 **13 passed**。
    - **B2 变异（去掉嵌套 `try...finally` 还原平铺旧 `finally`）**：离线 `-k "Cancellation or cancel"` **2 failed**（两条 unlock 取消用例红，`body` 取消 1 条仍绿）、真 PG `-k cancel` **1 failed**（`test_async_pg_cancel_during_unlock_io_closes_and_propagates` 红）；恢复后离线 **28 passed**、真 PG **7 passed**。
  3. 单飞 `acquire(blocking=False)` 改为 `acquire(blocking=True)`：`test_single_flight_second_concurrent_scrape_returns_immediately` 红；恢复后绿。
  4. `hold_scheduler_leadership_async` 去掉取锁后 `await conn.commit()`：离线序 3 红 + 真 PG `test_async_pg_commit_before_body_keeps_lock_and_exclusive_conn` 红（抓住 `idle in transaction`）；恢复后离线 25 passed、真 PG 6 passed。
- 第二轮增补验证（2027-01-01 Owner「方案 A」白名单增补第 10 文件 `backend/tests/realtime/test_p3_3_multi_instance.py` 后实跑）：
  - `./scripts/project_python.sh scripts/run_pytest.py backend/tests/realtime/test_p3_3_multi_instance.py tests/test_leader_election.py tests/test_sync_db_ratchet.py -q` → 第二轮当时 **48 passed**（15 + 25 + 8）；本轮为 `tests/test_leader_election.py` 新增 3 条取消用例后三文件复跑 **51 passed**（15 + 28 + 8，实跑 5.70s）；`test_p3_3_multi_instance.py` 单独复跑 **15 passed**。仅改该文件的 `test_with_leadership_skips_async_when_not_leader`（`@asynccontextmanager` mock `backend.scheduler.app_scheduler.hold_scheduler_leadership_async`）及必要 import，同文件其余 14 条用例与 `app_scheduler.py` 未动。
  - `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`，rc=0**。
- 门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick` 全绿（`[OK] check:quick (19 gates)`，含 `openapi-drift` live-backend+ts-codegen 286 路径 / 613 Schemas 零漂移、`sync-db-ratchet` 19/19 + 调度器 0、`inner-imports` 602/602）；`export_openapi.py --check --require-live` 亦单独通过（286 路径 / 613 Schemas，无需改白名单外契约文件）。

## Revisit

- 存量 19 处 `LEGACY_ASYNC_ROUTE_SYNC_DB_ALLOWLIST` 路由迁到 `get_async_db`（或同步 `def`）后必须在同 PR 下调基线直至清零；严禁为图省事将新路由补进基线。
- `backend/tests/realtime/test_p3_3_multi_instance.py::test_with_leadership_skips_async_when_not_leader` 的 mock 失配已由 Owner「方案 A」裁决闭环（白名单增补第 10 文件）：`_never` 改为 `@asynccontextmanager async def` 并 patch `backend.scheduler.app_scheduler.hold_scheduler_leadership_async`，该文件 15/15 全绿（已在 PR 第二轮 commit 落地，B5 校准精确条数 15）。
- 与 Unit P0-B 联合上线验收后，按 `#4745` 过渡止血评论的终态出口把 Prometheus `scrape_interval` 回滚为 `15s` 并移除现场备份文件（属部署操作，不在本单元执行）。