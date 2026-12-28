# #4259 PG 会话级超时护栏与 admission_v2 PlanRun 锁收口

Status: implemented
Class: bug-fix

## Decision

按 #4259 Owner 2026-12-28 裁决（`issuecomment-8137198527`）与 #4694 分层裁决（`issuecomment-8137190107`）落地共享底座加固，只做以下两项，不混改 `host_health_probe`、`/metrics`、V1 `shadow_merge`：

1. 运行期引擎 PG 会话级超时护栏（`backend/core/database.py`）：
   - `get_async_engine_kwargs` 与 `get_sync_engine_kwargs` 为 PostgreSQL URL 默认下发 `idle_in_transaction_session_timeout=30000`（毫秒）与 `lock_timeout=5000`（毫秒）；SQLite URL 不含任何 PG `connect_args`。
   - 驱动协议分离：`asyncpg` 走 `connect_args["server_settings"]`（字符串毫秒值，与 `application_name` 同处）；`psycopg` v3 不支持 `server_settings`，改走 `connect_args["options"]` 传 libpq `-c idle_in_transaction_session_timeout=... -c lock_timeout=...`。两者均在建连时设为会话级 GUC 默认值，连接归还触发的 `rollback` 不会重置。
   - 两个受控 env 旋钮（`backend/.env.example` 与 `docs/development/environment-variables.md` 同步登记）：`STP_DB_IDLE_IN_TX_TIMEOUT_MS`（默认 `30000`）、`STP_DB_LOCK_TIMEOUT_MS`（默认 `5000`）。`0` 是合法值，向 PG 下发 `0` 以关闭对应超时（PG 语义 `0`=禁用，同时覆盖实例级非零默认）；空串、非整数、负值或大于 `2147483647`（PG `int4` GUC 上限，超限会被 PG 以 out of range 拒连）时各自独立回退默认，绝不阻断引擎建连。
   - 不改连接池容量默认配额（`async 20+10` / `sync 5+5`）；Alembic 迁移在 `backend/alembic/env.py` 用独立 `NullPool` 直连，不经上述两个 kwargs 函数，DDL 不受影响。
2. V2 准入父行锁收口（`backend/services/admission_v2.py`）：
   - `_requeue_plan_run_async`（原 L577）、`_fail_plan_run_async`（原 L614）、`_commit_admission_tx_async`（原 L850）三处 `select(PlanRun).with_for_update()` 统一改为 `.with_for_update(key_share=True)`（SQLAlchemy 的 `key_share=True` 编译为 PG `FOR NO KEY UPDATE`，不是 `FOR KEY SHARE`），并同步 L847 注释为 `FOR NO KEY UPDATE`。
   - 对齐同文件 L1193/L1291/L1425（原行号）与 #1473（`docs/notes/bug-fix/2026-09-11-planrun-lock-mode-regression-1473.md`）：状态机 CAS 仍需非键列写锁互斥，`FOR NO KEY UPDATE` 保留该互斥且不再阻塞子表外键写入的 `FOR KEY SHARE`。锁序不变量 `PlanRun → PlanRunHost → Host → Device` 严格不变（后三层行锁仍是 `FOR UPDATE`，不在本次收口范围）。

影响面：所有经 `backend.core.database` 模块级 `engine` / `async_engine` / `SessionLocal` / `AsyncSessionLocal` 建立连接的请求与后台任务获得上述会话默认值；测试或代码中显式执行 `SET`/`SET LOCAL` 仍可覆盖会话默认值（合法长批任务的显式放宽通道）。

## Alternatives

- 用 `statement_timeout` 替代这两个超时：`statement_timeout` 限制单条 SQL 执行总时长，会误杀合法慢查询、批量更新与导出，且管不到「事务已空闲但漏提交」状态。`idle_in_transaction_session_timeout` 只在事务空闲期计时、`lock_timeout` 只限制等锁时长，均不误伤正在执行的 SQL。
- `psycopg` 传 `server_settings`（照抄 `asyncpg`）：`psycopg` v3 不接受该驱动私有参数，会在建连时报参数错误；改用 libpq 标准 `options` 并在真实 PG 上 `SHOW` 实证。
- 设 `0` 时从 `server_settings` / `options` 省略该参数：若站点 `postgresql.conf` 配了非零超时，省略只能撤销应用覆盖、关不掉实例级超时；显式向 PG 下发 `0` 才是确定性的应急回退开关。
- 三处 `PlanRun` 锁改 `FOR SHARE` 或 `FOR KEY SHARE`：`FOR SHARE` 与 `FOR NO KEY UPDATE` 互斥且仍会与父行并发写冲突；`FOR KEY SHARE` 不阻塞并发 `UPDATE`，会削弱状态机迁移的互斥串行化。
- 为迁就未修的 `host_health_probe`（跨 SSH 持事务 50–58s）直接把全局 `idle_in_transaction_session_timeout` 默认调到 120s：会放宽全平台对漏提交/跨 I/O 持事务的兜底窗口。改为默认 30s + 上线期按站点 env 旋钮过渡，终态由探针短事务化根治（见 Revisit）。

## Verification

- 隔离数据库：本机为生产控制面宿主，所有 pytest 一律经 `scripts/run_pytest.sh` / `scripts/run_pytest.py`（cgroup `memory.max` ≤6GiB、`MemorySwapMax=0` 硬顶）运行，`env -u TEST_DATABASE_URL` 强制使用 `conftest.py` 拉起的一次性 `postgres:16` testcontainers；未连接生产库。
- 派单指定测试：`backend/tests/test_database_config.py`、`backend/tests/core/test_db_application_name.py`、`backend/tests/test_admission_v2.py`、`tests/test_check_db_pool_budget.py` 合并运行通过（新增真实 PG 用例覆盖 async/sync `SHOW` 默认值/env 覆盖/`0` 禁用、行锁等待 `lock_timeout` 报 `55P03` 快速失败、idle-in-transaction 到期被掐断、`admission_v2` 三条路径持锁时并发子行外键写入不阻塞）。
- Mutation 反向自证（每次恢复后 sha256 与改前一致并清理 `__pycache__` 对应 `.pyc`）：
  - async `server_settings` 漏发 `idle_in_transaction_session_timeout`：真实 PG 测试 3 failed（默认值与覆盖值 `SHOW` 不符、到期未掐断），恢复后全绿；
  - `_timeout_env` 忽略 env 强制回默认：sync/async 两个 `lock_timeout` 用例在默认 5s（而非 env 300ms）才失败，`elapsed < 3.0s` 断言双双抓住，2 failed；
  - `admission_v2` 三处退回裸 `with_for_update()`：三个参数化路径全部干净 FAILED（子表外键写入按预期撞 `55P03`），0 teardown error，恢复后 3 passed。
- 驱动实测注记（写入测试 docstring）：`psycopg` 下一次语句直接读到 FATAL 报文得 SQLSTATE `25P03`；`asyncpg` 后台 reader 在非查询等待态收到 FATAL（无 `ReadyForQuery`）时协议层直接关连接，后续语句报 `InterfaceError`/`08003` 而非 `25P03`——async 侧测试同时用 `pg_stat_activity` 实证掐断前状态为 `idle in transaction`、到期后该后端 PID 被 PG 移除且原连接不可再用，与 sync 侧 `25P03` 共同闭环。
- required CI 测试面核查：
  - `pr-migrate-empty-db` 对应步骤：隔离空库 `alembic upgrade head`、`check_schema_sync`、`check_seed_identity` 全部 rc=0；11 个 PG 锁序并发回归文件 + 10 个静态守卫文件合并运行 `137 passed`；
  - `pr-agent-tests`：OpenAPI 3.1 `--require-live` 检查通过；根 `tests/` 离线子集（同 CI 5 个 `--ignore`）`3260 passed, 20 skipped`；`backend/agent/tests/`（`env -i` + cgroup runner）`4228 passed, 2 skipped, 1 failed`，唯一失败 `test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails` 已在同基线提交 `8a614060d` 的纯净临时 worktree 复现同样失败（本 PR 零 `backend/agent/` 改动，属宿主环境基线）；
  - `pr-typecheck`（TypeScript `type-check`）与 `pr-compileall` 均通过。
- 门禁：`python scripts/run_gates.py check:quick` 19 道门禁全绿（含 `env-inventory`、`ruff`、`eslint`、`tsc`、`knip`、`compileall`、`layering`、`sync-db-ratchet`、`openapi-drift` 等）；`git diff --check` 通过。
- 非 required 全量 `backend/tests/`（对应 `pr-backend-tests-informational`）：本地实跑 10m54s 推进到 23%（1412 个通过点，0 failed / 0 error / 1 skipped）后主动停止（本地 docker 每用例全表 TRUNCATE 的 fsync 开销大，全量预估需 45min 以上；该套件非 required，完整全量交由 PR 的 `pr-backend-tests-informational` 在 GitHub runner 执行）。停止后已核实 testcontainers 容器与 cgroup scope 均回收；另补跑 `host_health_probe`、patrol heartbeat、recovery sync、shadow merge、issue fact store、plan confirmation 等热路径风险定向测试 122 项全部通过。

## Revisit

- **存量 `host_health_probe` 长事务影响核查（不属本 PR 修改范围）**：`backend/services/host_health_probe.py` 的 `probe_one_host` 在 `L628` 打开 `SessionLocal()` 后于 `L629` 执行 `db.get(Host, host_id)`，事务立即开启；随后跨 `ssh_connect` 与 `collect_round` 远程采集（实测约 50–58s）直到 `L725` `db.commit()` 才结束。期间 PG 后端处于 `idle in transaction`（纯 `SELECT` 不取行级排他锁，因此 `lock_timeout=5s` 基本不影响等 SSH；但 `idle_in_transaction_session_timeout=30000` 会在 SSH 采集超过 30s 时由 PG 主动掐断连接）。`run_host_health_probe_sweep` 外层 `SessionLocal`（`L778`）在进入线程池前已关闭，问题只在 worker 的 `probe_one_host`。
  - 默认 `30000` 下的表现：SSH 采集 >30s 的单机探针在 `db.commit()` 处收到 `25P03`/连接失效异常，被 sweep 的 `fut.result()` 捕获计入 `tallies["errors"]` 并记 `host_health_probe_future_failed` warning；进程不崩、连接被 PG 释放并由 SQLAlchemy 丢弃（不会继续泄漏占池），代价是该轮健康结果未落库。
  - 站点上线期临时旋钮（在 `host_health_probe` 短事务化修复上线前）：
    - 推荐临时设 `STP_DB_IDLE_IN_TX_TIMEOUT_MS=0`——只关闭 idle-in-transaction 超时，保留 `lock_timeout=5000` 的防等锁雪崩护栏（两个旋钮独立）；
    - 或临时设 `STP_DB_IDLE_IN_TX_TIMEOUT_MS=120000`（大于实测 50–58s 及探针 SSH 超时预算，如改 `host_health_probe_timeout_seconds` 需同步高于其最坏 SSH 墙钟）；
    - 极端情况下 `STP_DB_LOCK_TIMEOUT_MS` 也可单独设 `0` 关闭锁等待护栏（不建议作为常规回退，除非确认 `lock_timeout` 误伤已评审长事务）。改 env 后需重启控制面进程生效。
- 终态收敛条件：`host_health_probe` 改为「短只读事务读完凭据与 `extra` → commit/close 释放连接 → 事务外做 SSH 采集 → 新开短写事务写回」后，站点撤掉临时放宽、回到默认 `30000`。建议为 `25P03`（idle-in-tx 超时）与 `55P03`（锁超时）建立可区分于泛 500 的指标/告警归口，再按误杀观测复审默认值（均不在本 PR 混改）。
