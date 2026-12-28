# #4694 现网 V1 止血：shadow_merge 拆短事务移出 match_issues 并降级 PlanRun 行锁

Status: implemented
Class: bug-fix
Related: #4694, #4689, #4259, #1473, #4622

## Decision

按 #4694 Owner 2026-12-28 分层裁决（issuecomment-8137190107）与 #4689 V1 冻结期现网可用性 P1 最小止血特例，只做最小两刀，不扩建 V1 架构；本模块终态出口仍随 #4689 Tier 2 在 V2 切量后整片退役。本 note 部分更新 `docs/notes/feature/2026-11-07-b8-g4-shadow-merge.md` 中 `run_shadow_merge` 单事务持锁跑完匹配再落库的事务边界描述（`merge_round` 直调契约不变）。

- **第一刀：拆短事务（`backend/services/shadow_merge.py`）**。
  - `run_shadow_merge`（生产 SAQ `shadow_merge_task` 与手动 merge 的入口）改为三段：
    (a) 短只读事务：无行锁读 `ScanRound` 并校验 `CLOSED` / 非终态 / `merge_attempts` 未超上限 / 不在 `merge_next_retry_at` 退避期，读取 `expected_set` 与既有同平台 `IssueSignature` 快照及水位 `(count, max(id))` 后 `db.commit()` 并退出 `SessionLocal()`，连接归还连接池；
    (b) 事务外：`_prepare_ingest` 读取共享盘 `read_report` 汇总分组，`build_request` 构造请求，`_match_groups` 运行 `match_issues` 并 `validate_match`（此期间不打开任何 `Session`、不持有 DB 事务/连接/advisory 锁/行锁）；
    (c) 短写事务：调 `lock_shadow_merge`（advisory lock + `PlanRun` 锁）后 `get_scan_round` 复读轮次，复核 `merge_status` 未进终态（已进入终态只补齐幂等的 `ensure_partition_publications` 与 `try_register_delivery_version`，不重写发生/代表、不递增 `merge_attempts`）、不在新退避窗口、`merge_attempts` 未漂移且签名水位未变化；在 `db.begin_nested()` 内 `_persist_ingest` 落 `IssueSignature` / `IssueOccurrence` / `IssueOccurrenceEvent` / `RepresentativeSelection`，再 `record_scan_round_merge` 与 `ensure_partition_publications` 同事务提交。`delivery_platform` 在 commit 前提取为纯字符串，`try_register_delivery_version` 在会话退出后调用。
  - 受控重匹配与有界重试：阶段 (c) 检出签名水位变化（并发合并新增了同平台签名）或 `merge_attempts` 漂移时，rollback 释放全部锁后重进阶段 (a) 重读快照、在事务外重跑 matcher；上限 `_MAX_SNAPSHOT_RETRIES = 3`。耗尽后不落陈旧匹配结果、不消耗 `merge_attempts` 重试预算，轮次保持非终态，由既有 `pending_shadow_merge_ids` sweep 再次调度（仅 `logger.warning`，不新增指标）。
  - 兼容：`merge_round(db, round_id, *, matcher=match_issues)` 签名与直调语义不变，内部经 `_ingest` 复用 `_prepare_ingest` → `list_issue_signatures`/`build_request` → `_match_groups` → `_persist_ingest`。`run_shadow_merge` 新增可选关键字参数 `matcher=None`（默认在调用时取全局 `match_issues`，传自定义 matcher 时按 `merge_round` 同规则只传 `request`），供测试注入耗时 matcher。
- **第二刀：父行锁降级（`backend/services/issue_fact_store.py` 的 `lock_shadow_merge`、`backend/services/shadow_delivery.py` 的 `register_delivery_version`）**。
  - 两处 `PlanRun.with_for_update()` 改为 `with_for_update(key_share=True)`（PG `FOR NO KEY UPDATE`，对齐 #1473）。
  - `FOR NO KEY UPDATE` 与 FK 触发的 `FOR KEY SHARE` 兼容（`job_instance` / `device_log_event` / `plan_run_artifact` 等子表写入不再等父行锁），同时仍与 `FOR NO KEY UPDATE` / `FOR UPDATE` / `FOR SHARE` 冲突：交付登记版本号分配互斥、G4 写者串行语义不变。
  - 全仓 grep 确认 `lock_shadow_merge` 仅 `run_shadow_merge` 一个生产调用点，无调用方依赖 matcher 期间持有 `PlanRun FOR UPDATE`。

## Alternatives

- **会话级 `idle_in_transaction_session_timeout` / `lock_timeout` 或改 `admission_v2.py` 锁**：按 Owner 裁决归 #4259 底座独立 PR，本单严守 scope 不改 `database.py` / `admission_v2.py`。
- **matcher 期间继续持 advisory lock 或保留单长事务只改锁模式**：未采纳——matcher 实测 60–90s，全局 advisory 锁或持续占用的 DB 连接在 60–90s 子进程期间都会造成会话积压与锁堆积；把报表读取与 matcher 移到事务外、写回阶段短事务幂等收敛才是根因消除。
- **签名漂移/耗尽直接记 `FAILED` 烧 `merge_attempts` 或按 `attempts+1` 强行覆盖**：未采纳——并发冲突不是 matcher 业务失败，烧预算会提前触发 `FAILED_FINAL`；耗尽不落库并保持 pending 最保守且不破坏幂等。
- **建设大报告拆分、分平台细粒度 advisory 锁或新指标**：违反 #4689 V1 冻结红线，明确不做。

## Verification

- 反例先行（未改生产代码的旧代码基线）：新增 8 个 `#4694` 测试全部失败（`8 failed`，约 5.6s）；其中锁测试在真实 PG 上复现 `INSERT INTO device_log_event` 因 `SELECT ... FOR KEY SHARE` 等待 `plan_run` 触发 `LockNotAvailable: canceling statement due to lock timeout`。
- 修复后真实 PG（testcontainers，经 `scripts/run_pytest.py` 内存硬顶 runner）：
  - `test_shadow_merge.py`、`test_shadow_delivery.py`、`test_issue_fact_store.py`、`test_b16_w1_u4_shadow_merge_context.py`、`test_b21_unisoc_dedup_first.py`、`test_shadow_scan_rounds.py`、`test_b8_g6_evidence_publication.py` 共 7 文件：**179 passed**。
  - 新增测试覆盖：matcher 阻塞期间无打开 Session/无新增池 checkout、advisory 可试锁成功、`PlanRun` 与 `ScanRound` `FOR UPDATE NOWAIT` 成功、`JobInstance`/`DeviceLogEvent`/`PlanRunArtifact` 写入与 `FOR KEY SHARE` 在 `lock_timeout=1500ms` 内立即提交；双线程栅栏并发 + 重复触发幂等（`merge_status=OK`、`merge_attempts=1`、无重复 `IssueOccurrence`/`RepresentativeSelection`）；事务外新增同平台签名受控重匹配并复用新签名；签名持续抖动有界收敛且不落陈旧事实；两处锁的 AST `key_share=True` 守卫与真实 PG 锁兼容/互斥矩阵。
- 反向变异自证（临时改生产代码后恢复并清理 `.pyc` 复跑）：
  - 回退两处锁为裸 `FOR UPDATE` → 恰好 4 个锁测试失败；
  - 在阶段 (b) 外围重新包一层持 `lock_shadow_merge` 的会话 → 恰好 `matcher_runs_without...` 与 `concurrent_and_repeat_idempotent` 2 个测试失败；
  - 去掉 `_signature_watermark` 漂移检测 → 恰好 2 个签名漂移/抖动测试失败。
- 门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick`（19 个门禁全绿）与 `git diff --check` 通过；注：主 checkout `frontend/node_modules` 为陈旧软链缺 `openapi-typescript`，首次 `check:quick` 因此报 knip 环境假红，在本 worktree 内 `npm ci`（526 包，不改 lockfile）对齐依赖后通过。
- 未执行（留待激活与生产验证）：未在生产库跑测试/迁移，未部署或激活；生产窗口 `stability_db_lock_waiters` / `checked_out{engine="async"}` 与 503 归零效果待 #4694 后续发版窗口验证。

## Revisit

- V2 切量完成后，`shadow_merge.py` 与 `shadow_delivery.py` 按 #4689 Tier 2 整片退役，本止血随之退出，不做二次演进。
- 若阶段 (c) 短写事务在超大轮次下事实写入耗时仍显著（不含 matcher 与报表读取），或 `shadow_delivery` 锁内 `_write_export` 写共享盘 I/O 需外移，按 #4689 冻结原则留待 V2 或另行裁决，不在本单扩展。
