# V2 竖切 1 单元 4a（U4a）：控制面非对称 DB 连接池拆分与同步 DB 静态棘轮门禁

Status: implemented
Class: architecture

## Decision

落实 [`ADR-0074`](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md) D2 第一阶段，先立降单实例 PG 连接预算 **50%（80 → 40）** 并锁死存量同步 DB 调用面、杜绝新代码回流：

1. **非对称连接池拆分（`backend/core/database.py`）**：
   - 将原同源双池（async `20+20=40` + sync `20+20=40` = `80`）拆分为独立定容的异步主池（`STP_DB_POOL_SIZE=20`、`STP_DB_MAX_OVERFLOW=10`，上限 **30**）与过渡同步池（`STP_DB_SYNC_POOL_SIZE=5`、`STP_DB_SYNC_MAX_OVERFLOW=5`，上限 **10**），共享 `STP_DB_POOL_RECYCLE=1800` 与 `STP_DB_POOL_TIMEOUT=2`；
   - 单一读数口 `pool_capacity()` 保持向后兼容并新增 `async_pool_size` / `async_max_overflow` / `async_max` / `sync_pool_size` / `sync_max_overflow` / `sync_max`，`app_total = async_max + sync_max = 40`；
   - 在 PG 97 个可用普通连接槽（`reserve=8`）下，单实例余量由 `17` 扩至 **`57`**，双实例合计 `80 + 8 ≤ 97` 即可满足预算门禁。
2. **启动预算门禁适配（`tools/dev/check_db_pool_budget.py`）**：
   - 将 `STP_DB_SYNC_POOL_SIZE` 与 `STP_DB_SYNC_MAX_OVERFLOW` 纳入 `_BUDGET_ENV_KEYS`（支持 `--env-file` 与 ambient 优先级），`evaluate()` 输出分引擎明细并保持 fail-closed 硬拦截；
   - 同步更新 `backend/.env.example` 与 `docs/development/environment-variables.md`。
3. **同步 DB 调用面静态棘轮门禁（`tools/dev/check_sync_db_ratchet.py`）**：
   - 纯 Python 标准库 AST 扫描 `backend/` 控制面生产代码（排除 `backend/tests/`、`backend/agent/`、`backend/alembic/`、`backend/core/database.py`、`backend/core/__init__.py`），冻结当前 77 个存量同步 DB 消费方至 `LEGACY_SYNC_DB_FILES`；
   - 任何新增文件引入 `SessionLocal` / `get_db` / `database.engine` / `get_sync_engine_kwargs` 或非离线脚本私建 `create_engine` 即红；任何已迁清/已删除的基线陈旧条目亦红（强制同 PR 下调基线）；
   - 接入 `scripts/run_gates.py`（`check:quick` / `check:pr` / `check:full`）与 `.github/workflows/ci.yml`（`lint` job）。

## Alternatives

- **备选 1（一次性单 PR 改完 77 个同步文件并直接删掉 `SessionLocal`）**：放弃。跨 34 个路由、23 个服务、9 个调度器、9 个运维脚本、1 个核心选主模块（`backend/core/leader_election.py`）与 1 个 SAQ 任务模块（`backend/tasks/saq_tasks.py`）的大爆炸改动评审风险极高，且与同期在途的 `#4447` UI/结果 PR 产生大面积冲突；按 ADR-0074 D2 先落非对称减半 + 静态棘轮，再分批安全清零，收益立即可兑现且零冲突。
- **备选 2（只按文件总数设棘轮上限，不锁具体文件名）**：放弃。纯计数棘轮允许「删一个旧文件、偷偷加一个新同步路由」而总数不变；精确集合双向校验（新增红 + 陈旧基线红）与 `.importlinter` 风格一致，确保只降不升。

## Verification

- 离线单测与门禁自测：`backend/tests/test_database_config.py`、`tests/test_check_db_pool_budget.py`、`tests/test_sync_db_ratchet.py`（含 `env -i` 裸环境自证与临时目录变异测试）；
- 仓库门禁：`scripts/run_gates.py check:quick`（全 18 项门禁，含新增 `sync-db-ratchet`）及 `check-internal-ip-leak.py`、`check_invariant_diff.py`、`collapse-blank-pollution.py --check`。

## Revisit

- **生产部署窗口校准注意**：[`ADR-0047`](../../adr/ADR-0047-db-pool-and-connection-capacity.md) §4 记录现网真机 run 556（48 机 / 465 作业，尚未迁清同步路由前）同步池峰值为 `11`。在 `V2-S1-U4b` 迁清高频同步路由前，若生产部署本变更且暂未开启 V2 心跳卸载，可在站点 `env.backend` 临时设 `STP_DB_SYNC_POOL_SIZE=10`（`sync=15`、`app_total=45 << 89`）作为平稳过渡，待 U4b 迁清后再回落默认 `5+5=10`；
- 后续 `V2-S1-U4b` 分批将 `LEGACY_SYNC_DB_FILES` 77 个存量文件迁至 `AsyncSessionLocal` / `get_async_db`，清零后移除运行期同步引擎并将 `DB_POOL_ENGINES` 降至 `1`（关闭 `transitions.json` 的 `v2-dual-db-pool-shrink`）。
