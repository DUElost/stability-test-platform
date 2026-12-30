# #4259 收尾：host 健康探针三段短事务 + PG 会话超时护栏可观测

Status: implemented
Class: bug-fix

## Decision

按 #4259 2026-12-28 收尾方案落地两刀（与 #4694 配合，使站点可直接以
`STP_DB_IDLE_IN_TX_TIMEOUT_MS=30000` / `STP_DB_LOCK_TIMEOUT_MS=5000` 默认值上线，
无需临时放宽 env）；不修改 `shadow_merge.py`、`admission_v2.py`、Alembic 迁移、连接池
配额默认值及两个超时 env 默认值。

1. `backend/services/host_health_probe.py::probe_one_host` 拆为三段短事务（#4259：
   跨 SSH 持同步连接 50–58s 是同步池 `5+5` 被抽干的第一根针）：
   - **阶段 (a) 短读/迁移事务**：`with SessionLocal() as db:` 读 `Host` →
     `resolve_host_ssh_credentials(host, inventory_lookup=_resolve_ssh_creds)`；
     `migrated=True` 在本段会话退出前 `db.add(host); db.commit()` 落库；异常沿用
     `creds_failed` 分支；退出前提取 `host_ip`、`ssh_port`、`unbound_hubs` 纯 Python
     标量，随即关闭会话归还连接。
   - **阶段 (b) 事务外 SSH 采集**：零打开 Session / 零 DB 事务的工作面执行
     `ssh_connect` 与 `collect_round`（保留 `collect_round is collect_probe_round_via_ssh`
     时传 `skip_uhubctl=unbound_hubs > 0` 的兼容分支）；采集异常捕获为 `probe_exc` 并记
     `host_health_probe_failed`（只记 host_id 与异常类型名），`finally` 安全关闭 client。
   - **阶段 (c) 短写回事务**：新开 `SessionLocal()`，`db.query(Host).filter(Host.id == host_id)
     .with_for_update(key_share=True).first()`（PG `FOR NO KEY UPDATE`）现读最新行：
     主机已删返回 `host_not_found`；`probe_exc` 非空写 `PROBE_ERROR_VERDICT` /
     `("ssh_or_remote_failed",)`；成功则基于现读的最新 `host.extra` 重算 `active_jobs`
     与 `_agent_reasons_from_extra`，再 `reconcile_agent_health` +
     `apply_probe_result_to_extra` + 条件 `record_audit` + `commit()`。
   - `run_probe_sweep_once` 读取 `target_ids` 的会话本就在进入线程池前关闭，保持不变。
2. `55P03` / `25P03` 会话超时独立可观测：
   - `backend/core/database.py` 新增 `_classify_db_session_timeout(orig)`：经
     `_iter_exception_chain` 遍历异常链；`sqlstate == "55P03"` 且消息含 `lock timeout`
     → `"lock_timeout"`（无 sqlstate 时匹配 `canceling statement due to lock timeout`），
     同为 `55P03` 的 NOWAIT `could not obtain lock` 必须返回 `None` 不误计；
     `sqlstate == "25P03"` → `"idle_in_tx"`（无 sqlstate 时匹配
     `idle-in-transaction timeout`）；其余 `None`。
   - `_attach_db_error_metrics` 的 `_on_handle_error` 保留 `40P01` 死锁路径行为完全不变，
     命中会话超时则记 `record_db_session_timeout(engine_label, kind)` 并写
     `logger.warning("db_session_timeout_detected engine=%s kind=%s statement=%s", ...)`；
     观测自身异常仍只记 debug、不改变异常传播。
   - `backend/core/metrics.py` 新增 Counter
     `stability_db_session_timeout_total{engine, kind}`（`kind` 白名单严格限定
     `lock_timeout` / `idle_in_tx`）与 `record_db_session_timeout(engine_label, kind)`，
     遵守 `PROMETHEUS_AVAILABLE` 与「观测永不抛」纪律。
   - `deploy/prometheus/alerts-stability-platform.yml` 在 `stability-platform-database`
     组新增 `StabilityDbSessionTimeoutDetected`（`increase(stability_db_session_timeout_total[15m]) > 0`，
     `for: 5m`，aligned with `StabilityDbDeadlockDetected`），description 区分两类超时的
     排障动作与临时放宽方式；`.test.yml` 补触发与恒 0 不触发两组场景用例。

## Alternatives

- 保留单会话跨 SSH、仅把 `idle_in_transaction_session_timeout` 抬到 120s：会把全平台
  防爆护栏整体放宽来迁就一条未修路径，且 `5+5` 同步池仍会被探针占走 4–5 条；改为把
  SSH 移出事务后默认 `30000ms` 即可安全启用（#4694 的分层裁决同此）。
- 把 `55P03` 一律记为 `lock_timeout`：`FOR UPDATE NOWAIT` 同样返回 55P03，会制造
  「等锁超时风暴」的假指标并污染告警；必须叠加 `"lock timeout"` 文案过滤。
- 为两类超时各建一个 Counter：标签 `kind` 基数固定为 2，单指标更便于同一告警规则
  按 `kind` 分流排障，也避免两个近乎重复的 record helper。
- 阶段 (c) 用裸 `FOR UPDATE` 或 `FOR SHARE`：裸 `FOR UPDATE` 会阻塞子表外键
  `FOR KEY SHARE`；`FOR SHARE` 与并发父行写冲突更重；`FOR NO KEY UPDATE` 既防并发
  心跳 `host.extra` 丢更新又不阻塞子表 FK，并与此前 `admission_v2` 收口（#1473）一致。
- 阶段 (c) 捕获 25P03 自动重试：会掩盖仍有调用方在事务内跨 I/O 的根因；短事务 +
  独立指标/告警的反馈闭环优先。

## Verification

- 隔离库：本机为生产控制面宿主，所有 pytest 经项目 Python 入口 + `scripts/run_pytest.py`
  内存保护 runner（cgroup `memory.max=6442450944` / `MemorySwapMax=0`）并
  `env -u TEST_DATABASE_URL`，由 `conftest.py` 拉起一次性 `postgres:16` testcontainers，
  未连接生产库。
- `backend/tests/core/test_db_session_timeout_metrics.py`（新增）与
  `backend/tests/services/test_host_health_probe_2983.py` 合并运行：`50 passed`（本轮
  变更后首跑与变异恢复复跑均 `50 passed`）。新增覆盖：分类边界（55P03 lock timeout /
  NOWAIT 不误计 / 25P03 / 异常链 / 无 sqlstate 兜底 / 其他 SQLSTATE）、handler 计数与
  warning 日志、指标白名单、告警规则存在性、真实 PG async/sync `lock_timeout` 55P03 与
  sync `idle_in_transaction_session_timeout` 25P03 标签精确 +1；探针 SSH 期间连接池零
  新增 checkedout、真实 PG `idle_in_tx=200ms` 下 SSH 模拟 400ms 仍成功提交（不触发
  25P03）、并发心跳新字段保留且基于最新 `active_jobs` 计算防抖、凭据迁移在 SSH 失败时
  仍持久化、探针期间主机被删返回 `host_not_found`、阶段 (c) 实际 SQL 含
  `FOR NO KEY UPDATE`。
- 指定回归集合（同一 runner）：
  `backend/tests/test_database_config.py`、`backend/tests/core/test_db_deadlock_metrics.py`、
  `tests/test_prometheus_alerts_contract.py`、`tests/test_alert_count_claims_are_live.py`、
  `tests/test_alert_metric_producers.py`、`tests/test_site_alert_scrape_surface.py`
  合并运行：`159 passed`（本机装有 `/usr/bin/promtool`，场景层与逐条阈值漂移用例均实跑）。
- 最终编辑（把会话超时指标导入合并为一条、保持 `inner-imports` 基线）后复跑
  `test_db_session_timeout_metrics.py` + `test_db_deadlock_metrics.py` +
  `test_host_health_probe_2983.py`：`63 passed`。
- 可逆变异自证（每次以 cp 备份恢复并核对 sha256、清理对应 `.pyc`）：
  - 把阶段 (b) 前端到 SSH 的 Session 持事务跨过 400ms SSH 并在末尾 `commit`：
    `test_probe_one_host_succeeds_when_ssh_outlasts_idle_in_tx_timeout` 变红
    （`psycopg.errors.IdleInTransactionSessionTimeout: terminating connection due to
    idle-in-transaction timeout`，1 failed）；恢复后 sha256 一致且该文件 `50 passed`。
  - 去掉 `55P03` 的 `"lock timeout"` 文案过滤：`test_classify_nowait_55p03_is_not_timeout`
    与 `test_handler_does_not_count_nowait_55p03` 双双变红（2 failed）；恢复后 sha256 一致。
- `scripts/run_gates.py check:quick` 19 gates 全绿（含 `env-inventory`、`ruff`、
  `eslint`、`tsc`、`knip`、`compileall`、`layering`、`inner-imports`、`sync-db-ratchet`、
  `openapi-drift`）；`git diff --check` 通过。说明：共享主检出 `frontend/node_modules`
  滞后于 `package-lock.json`（缺 `openapi-typescript` 等，基线 `origin/main` 上 `knip`
  同样失败）；本次在 `/tmp` 按 `package-lock.json` 离线 `npm ci` 出与 lock 一致的
  依赖树并仅临时指向该 worktree 的 `frontend/node_modules` 复跑，跑完已恢复原 symlink，
  未改动共享依赖目录。

## Revisit

- 上线收益：`host_health_probe` 短事务化后，生产发版带 #4703 + #4704 + #4717 + 本单时
  可直接以默认 `30000ms` / `5000ms` 启用全平台会话护栏，无需按 #4704 Revisit 的过渡
  `STP_DB_IDLE_IN_TX_TIMEOUT_MS=0` / `120000`。
- 观察项：全平台其余存量长事务/跨 I/O 持事务路径（本单未改动，如 `shadow_merge` 等
  走 #4694）若超过 30s 会以 `25P03` 被 PG 掐断并由 `StabilityDbSessionTimeoutDetected`
  与 `db_session_timeout_detected` warning 显形；上线后按 `engine` / `kind` 与 statement
  定位调用点，合法长批任务在局部事务内 `SET LOCAL` 放宽，而非全局调高默认值。
- 指标与告警阈值复审：`lock_timeout` 默认 5000ms / `idle_in_tx` 默认 30000ms 为初始
  经验值；若稳态出现可解释的合法 `lock_timeout` 增量或大量 `idle_in_tx`，再结合
  `stability_db_pool_checkout_failures_total` 等连接池指标复审默认阈值与 `for: 5m`。
- 探针阶段 (c) 锁降级：若后续子表 `Device`/`JobInstance` 外键并发写入仍出现与 Host
  行锁相关等待，按 #1473 同一判据复查是否存在新的裸 `FOR UPDATE` 调用点。
