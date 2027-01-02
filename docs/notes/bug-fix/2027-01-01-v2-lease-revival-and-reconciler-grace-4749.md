# V2 租约过期受控复活、reconciler 120s 过载冷静期与 NATS-First 判死豁免（#4749 Unit 1）

Status: implemented
Class: bug-fix

## Decision

本单元部分修订 [2026-12-28-v2-lease-renewal-and-device-status.md](2026-12-28-v2-lease-renewal-and-device-status.md)（#4682 V2-RB-U1）中「租约已过 expires_at 一律机械拒续」的子规则，并补齐 [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md) D5 在控制面停机/冻结/重启窗口的防误杀闭环。未修订的既有不变量继续成立：正常未过期续租的 TTL（300s）、KV 新鲜窗口（150s）、客户端时钟偏斜容忍（30s）、四重围栏过滤、绝不续期 UNKNOWN 或终态作业（D5.2）、绝不调用租约释放入口（reconciler 的 `handle_job_lease_release(` 字面量保持精确 6 处）。零 Protobuf 改动、零 DB Migration、零新增环境变量。

1. **公共 NATS KV 进度新鲜度核验器（`backend/services/v2_lease_renewer.py`）**：
   - 新增模块级纯异步函数 `check_v2_job_progress_fresh(bus, *, job_id, expected_epoch, expected_lease_token, now_dt: Optional[datetime] = None, now_provider: Optional[Callable[[], datetime]] = None, progress_max_age_seconds=DEFAULT_PROGRESS_MAX_AGE_SECONDS, emitted_at_skew_ms=DEFAULT_EMITTED_AT_SKEW_MS, timeout_seconds=2.0) -> bool`。
   - **观测时间采样时点（#4777 第 1 轮复核 R1 修订）**：先执行 `get_msg`，待其返回后再确定观测时间 `obs_now`——显式传入 `now_dt` 时用 `_as_utc(now_dt)`（确定性时钟单测/回放），`now_dt is None` 时调用 `(now_provider or (lambda: datetime.now(timezone.utc)))()`。不沿用轮次起点 `now`，防止把预检排队/网络读取期间刚写入的 KV（`server_ts > 轮次起点`）误判为 `age < 0` 的未来消息；真正未来时间戳（`age < 0.0` 及 `now_ms - emitted_at_unix_ms < -emitted_at_skew_ms`）仍严格拒绝。
   - 沿用 JetStream `get_msg(f"KV_{KV_JOB_PROGRESS}", subject=f"$KV.{KV_JOB_PROGRESS}.job.{job_id}")` 直读服务端时间戳，外层包 `asyncio.wait_for(..., timeout=timeout_seconds)` 防 NATS 抖动无限挂起；过滤 `KV-Operation: DEL/PURGE`（键大小写不敏感、值大写归一）、校验 `0.0 <= (obs_now - server_ts).total_seconds() <= progress_max_age_seconds`、`ev.job_id` / `ev.execution_epoch` / `ev.lease_fencing_token` 三重匹配、`outcome != STAGE_OUTCOME_ABORTED` 与 `now_ms - emitted_at_unix_ms >= -emitted_at_skew_ms`。
   - 超时、`NotFoundError`、解析失败等一切 `Exception` fail-closed 返回 `False`；`asyncio.CancelledError` 显式 `raise` 向上透传（`renew_once` 的 Step 2 循环同样显式透传 `CancelledError`）。
   - `V2LeaseRenewer._progress_is_fresh` 委托该公共函数，传入 `expected_epoch=candidate.state_epoch`、`expected_lease_token=candidate.lease_generation`，无双份实现漂移；`renew_once(now=None)` 在生产路径下向 `_progress_is_fresh` 传 `now_dt=None, now_provider=self._now_provider`（每条 KV 读取后采样观测时间），仅当调用方显式传 `now` 时固定使用 `now_dt=_as_utc(now)`；续租写库 `expires_at` 同样以当前候选续租时刻计算。
2. **打破 300s 过期死线（`V2LeaseRenewer` 受控续租复活）**：
   - `RenewalStats` 新增默认字段 `revived: int = 0`（置于末尾，4 参构造等值断言完全兼容）；复活既计入 `renewed` 总数又单独计入 `revived`。
   - `_renew_candidate` 中 `expires_at is None` 仍保守 `skipped`。当 `expires_at <= now_dt`（expired）时，锁内 I5 顺序（`JobInstance (ORDER BY id) → Device (ORDER BY id) → DeviceLease (ORDER BY id)`，均 `populate_existing=True`）复核：job 为 `PENDING/RUNNING`、lease 为 `ACTIVE` 的 `JOB` 租约且 `job_id/device_id` 匹配、`lease.lease_generation == candidate.lease_generation`、只读 `V2JobStreamState`（**不加 `FOR UPDATE`**）满足 `execution_epoch == candidate.state_epoch` 且 `lease_fencing_token == candidate.state_token` 且 `terminal_status is None`，且 Step 2 已通过 KV 新鲜度核验 → 提交 `renewed_at = now_dt`、`expires_at = now_dt + lease_ttl_seconds`，打 `v2_lease_renewer_revived_expired_lease job=%s lease=%s expired_by_s=%.1f` INFO 日志并返回 `"revived"`。未过期路径保持原行为不变。
3. **`device_lease_reconciler` 接入启动/DB 过载冷静期（`_LIVENESS_DISRUPTION_GRACE_SECONDS = 120.0`）**：
   - 顶层导入 `should_defer_liveness_check`（无新增函数内 import），在 `_reconcile_expired_leases`、`_reconcile_stale_unknown_jobs`、`device_lease_reconcile_once` 读取冷静期判定。
   - **冷静期实时重读（#4777 第 1 轮复核 R2 修订）**：保留入口快速判断（入口已在冷静期时跳过无谓的 NATS KV 预检与候选加锁），但绝不把入口布尔值当作整轮事实；在 `begin_nested()` 锁内每一次存活状态转换前重新调用 `should_defer_liveness_check(_LIVENESS_DISRUPTION_GRACE_SECONDS)[0]`。`_reconcile_expired_leases` 的孤儿租约与 D5 终态租约清理分支位于暂缓判断之前**继续执行**；`RUNNING→UNKNOWN`（豁免检查之后、`transition` 紧前方）、`UNKNOWN→FAILED`（释租之前，确保暂缓时租约保持 ACTIVE）、V2 `PENDING→FAILED`（释租与转换之前）均实时重读冷静期，为 `True` 即跳过保留租约。每轮至多一条汇总 INFO 日志 `reconciler_defer_liveness_expired_leases`。
   - `_reconcile_stale_unknown_jobs`：入口冷静期预扫描跳过非 `claim_unconfirmed` 候选；锁内、`unknown_grace_timeout` 释租与转换之前按实时 `should_defer_liveness_check(...)[0]` 重读，若为 `True` 则跳过；`claim_unconfirmed` 始终不受冷静期阻断立即终态化。每轮至多一条汇总 INFO 日志 `reconciler_defer_liveness_stale_unknown`。
   - `device_lease_reconcile_once`：冷静期内跳过 `_drain_remaining_rounds` 无效自续排空（INFO `reconciler_drain_skipped_liveness_grace`）。
   - `_reconcile_aborted_running_jobs`（显式人工 abort）与 `_reconcile_terminal_job_active_leases`（D5）以及 `_reconcile_unconfirmed_claims` 保持原逻辑不变、立即执行。
4. **V2 判死前 NATS-First 新鲜度豁免（仅 RUNNING / V2 PENDING，绝不豁免 UNKNOWN 与终态）**：
   - `_reconcile_expired_leases(db, *, nats_bus: Optional[NatsBus] = None)` 新增可选关键字参数，全部既有位置调用方签名兼容。
   - 在任何 `begin_nested()` / `FOR UPDATE` 行锁之前：仅当 `not defer_liveness`、存在带 `job_id` 的候选且（传入 `nats_bus` 或 `is_nats_enabled() and is_nats_ready()` 解析到全局 bus）时，一次性只读批量查询 `V2JobStreamState`（`job_id IN (...)`、`terminal_status IS NULL`、`execution_epoch > 0`、`lease_fencing_token > 0`，无 `FOR UPDATE`）。无 V2 流状态或无代次匹配租约（纯 V1 场景）直接返回空字典，**零 NATS 网络调用**。
   - **候选纯值快照与合格面过滤（#4749 契约修订 v1.2，R3-A）**：只读扫描 `DeviceLease` 后立即提取不可变纯值快照 `_ExpiredLeaseCandidate(id, device_id, job_id, lease_generation)`（`@dataclass(frozen=True)`）并排序为 `ordered`，杜绝后续 `rollback` 后访问 ORM 触发 `MissingGreenlet` 惰性重载。`_precheck_v2_fresh_fences` 在只读查询中直接 `JOIN JobInstance` 过滤 `V2JobStreamState.job_id.in_(...)`、`terminal_status IS NULL` 且 `JobInstance.status IN ('PENDING', 'RUNNING')`（无 `FOR UPDATE`）；在内存中过滤 `epoch > 0 and token > 0 and lease_generation == state_token` 提取纯值元组 `targets: list[tuple[int, int, int]]`。`UNKNOWN` 与终态 V2 作业产生 **0 次** `check_v2_job_progress_fresh` / NATS KV 调用。
   - **零打开 PG 事务边界（v1.2 R3-A）**：仅当 `targets` 非空时，在发起任何 NATS I/O 之前显式 `await db.rollback()` 关闭只读 PG 事务（与 `V2LeaseRenewer._scan_candidates()` 同纪律），确保整个 NATS 预检期间 `pg_stat_activity.state != 'idle in transaction'`，不受控制面默认 `idle_in_transaction_session_timeout=30s`（#4259）掐断。纯 V1 / 无 `targets` 场景不调用 `rollback()`，保持原有 SQL 与事务路径不变。
   - **有界并发与总墙钟预算（v1.2 R3-B）**：模块常量 `_V2_PRECHECK_BUDGET_SECONDS = 5.0`（支持 `_precheck_v2_fresh_fences` 与 `_reconcile_expired_leases` 的同名 keyword-only 参数 `precheck_budget_seconds` 注入，默认参数对全部既有调用方 100% 兼容）。以 `Semaphore(16)` 限并发、`asyncio.create_task` 逐目标建任务、`asyncio.wait(tasks, timeout=precheck_budget_seconds)` 控总预算；每条候选调用 `check_v2_job_progress_fresh(..., now_dt=None)`（`get_msg` 返回后采样观测时间），收集 `fresh_v2_fences[job_id] = (epoch, token)`。
   - 锁内对 `RUNNING` 分支与 V2 `PENDING` 分支（已确认存在 `V2JobStreamState` 后）检查 `fresh_v2_fences`：命中则只读二次复核 `lease.lease_generation == verified_token` 与 `V2JobStreamState` 仍满足 `terminal_status is None`、`execution_epoch == verified_epoch`、`lease_fencing_token == verified_token`（`populate_existing=True` 防 identity map 旧值遮蔽）。复核通过则跳过判死、保留 ACTIVE 租约交 `V2LeaseRenewer` 复活，打 INFO `reconciler_v2_skipped_fresh_nats_progress device=%s job=%s epoch=%s`；复核失败则照常走原判死分支。

涉及文件（严格限于 Unit 1 白名单）：
- `backend/services/v2_lease_renewer.py`
- `backend/scheduler/device_lease_reconciler.py`
- `backend/tests/test_v2_lease_renewal_and_status.py`
- `backend/tests/scheduler/test_reconciler_v2_revival_and_grace_4749.py`（新建，含 `reset_disruption_state_for_tests()` 前后 `autouse` 清理）
- 本 Note

## Alternatives

- **过期复活时对 `UNKNOWN` 也允许凭 KV 复活**：放弃。违反 ADR-0074 D5.2 与 #4749 跨单元契约：已进入 `UNKNOWN` 的作业必须经 Unit 2 的 `JobResumeRequest/Response` 握手原子升代次恢复，或由 grace 超时收敛；否则控制面无法区分「从未失联的健康作业」与「已判 UNKNOWN 待交接的作业」，可能产生双 worker 并发（#4253 同型风险）。故 `V2LeaseRenewer` 与 reconciler KV 豁免均严格排除 `UNKNOWN`。
- **在 `begin_nested()` 内逐个候选查询 NATS KV 再判死**：放弃。NATS 网络 I/O 进入行锁事务会拉长 `JobInstance → Device → DeviceLease` 行锁窗口，NATS 抖动时直接放大为锁竞争与死锁风险。改为锁外只读批量查 `V2JobStreamState` + 有界并发 KV 预检 + 锁内纯 DB 只读二次复核。
- **NATS 预检期间保留调用方未结束的只读 PG 事务（初版做法，第 2 轮复核 R3 否决）**：放弃。普通 `SELECT` 虽不取 `FOR UPDATE` 行锁，但仍保持 `idle in transaction` 会话状态；NATS 挂死且候选达 `ceil(N/16)*2s > 30s`（N ≥ 241）时触发 `idle_in_transaction_session_timeout` 掐断后端，导致整轮 `expired_leases` 每拍 `PendingRollbackError`、连带停摆孤儿/D5 清理（#4259 同型）。改为纯值快照 + 预检前 `await db.rollback()` + 5s 总墙钟预算。
- **用 `asyncio.wait_for(asyncio.gather(...), timeout=budget)` 实现总预算**：放弃。外层 `wait_for` 超时会取消整个 `gather`，难以无损区分「预算前已完成且已验证为 True 的 done 结果」与「超时未完成项」，且 `CancelledError` 在内外层混用易误吞。改用 `asyncio.wait` 显式分离 `done`/`pending`：仅对预算到期时仍在 `pending` 的任务主动取消并 `gather(..., return_exceptions=True)` 收尾（fail-closed），而 `done` 中已处取消态的任务（预检内部在预算前自行抛出 `CancelledError`）清理后仍向上抛 `CancelledError`，与 R1 取消契约一致。
- **`device_lease_reconciler` 自行重写一份 KV 新鲜度解析**：放弃。与 `V2LeaseRenewer` 形成双份实现易漂移，故抽取 `check_v2_job_progress_fresh` 共用（reconciler 顶层导入，无循环依赖：`v2_lease_renewer` 仅依赖 core/models，不反向依赖 scheduler）。
- **冷静期内一并暂缓孤儿清理、D5 清理、人工 abort 与 `claim_unconfirmed`**：放弃。孤儿与已终态租约清理不会误杀在跑作业，反而能释放锁死的设备；显式人工 abort 是运维明确意图；`claim_unconfirmed` 针对从未被 Agent 确认的认领。误伤这些路径只会延长设备不可用时间。
- **在 reconciler 预检 KV 时以 `candidate.lease_generation` 作为 `expected_lease_token` 而不校验 `state.lease_fencing_token`**：放弃。预检先要求 `lease.lease_generation == state.lease_fencing_token` 再以 `state.lease_fencing_token` 核验 `ev.lease_fencing_token`，锁内同时复核 `lease.lease_generation` 与 `state.lease_fencing_token`，两侧代次任一漂移都无法通过豁免。
- **给复活新增 Prometheus 指标**：受白名单约束（禁改 `backend/core/metrics.py`）未新增指标，改用结构化 INFO 日志（`v2_lease_renewer_revived_expired_lease`、`reconciler_v2_skipped_fresh_nats_progress`）与既有 `RenewalStats` 计数承担可观测性。

## Verification

以下命令均在独立 worktree（基于 `origin/main@c2037de06`）通过 `.venv/bin/python scripts/run_pytest.py`（cgroup 内存硬顶 6 GiB、隔离 testcontainers PostgreSQL 16 与隔离 `nats:2.15.3-alpine -js`）执行，未触碰生产库：

- **基线（改动前）**：派单要求的既有测试子集（不含尚未创建的新测试文件）→ **86 passed**（69.44s）。
- **改动后完整隔离测试集（派单原命令 9 个文件）**：
  - `backend/tests/test_v2_lease_renewal_and_status.py`（含更新后的 `test_v2_lease_renewer_rejects_fenced_or_aborted_progress`：移除 `expired_lease` 旧拒续参数，新增复活与安全负例、公共函数超时/取消/墓碑测试）
  - `backend/tests/scheduler/test_reconciler_v2_revival_and_grace_4749.py`（初版新建 10 个 test_ 函数 / 14 个收集用例；累计 R1/R2 与 v1.2 R3 新增后最终为 **17 个 test_ 函数 / 22 个收集用例**，pytest --collect-only 实测）
  - `backend/tests/scheduler/test_device_lease_reconciler.py`
  - `backend/tests/scheduler/test_reconciler_drain_lock_order_2635.py`
  - `backend/tests/scheduler/test_reconciler_renew_lock_order.py`
  - `backend/tests/scheduler/test_reconciler_stale_unknown_lock_order_2787.py`
  - `backend/tests/scheduler/test_recycler_overload_grace_4253.py`
  - `tests/test_device_return_u3_sourceguard_3728.py`
  - `tests/test_lock_order_collection_total_order.py`
  - 首轮结果：**112 passed, 0 failed**（84.86s）；可逆变异恢复与辅助代码清理后最终复跑：**112 passed, 0 failed**（83.50s）。基线 86 例 + 净增 26 例（本新文件 10 个函数 14 例；`test_v2_lease_renewal_and_status.py` 净增 12 例）= 112，计数精确吻合。
- **可逆变异自证**（每次变异后清理 `__pycache__/*.pyc` 再经 `scripts/run_pytest.py` 跑目标用例，恢复后同样清理缓存并核对两生产文件 SHA256 与变异前完全一致）：
  1. **变异 A（恢复旧 300s 机械拒续）**：将 `v2_lease_renewer.py` 中 `expired = expires_at <= now_dt` 改为 `expired = False` 并对过期 `return "skipped"` → `-k revives_expired_lease_after_300s_pause` **2 failed**（RUNNING 与 PENDING 两条复活用例全红）；恢复后通过。
  2. **变异 B（禁用 reconciler NATS-First 跳过条件）**：将 `device_lease_reconciler.py` 两处 `if job.id in fresh_v2_fences and await _recheck_fresh_v2_fence_locked(` 改为 `if False and ...` → `-k nats_first_exempts_v2_running_and_pending_then_renewer_revives` **1 failed**（复活闭环主用例红）；恢复后通过。
  3. **变异 C（禁用 expired_leases 冷静期暂缓）**：将 `if defer_liveness:` 改为 `if False and defer_liveness:` → `-k grace_defers_running_unknown_v2_pending_and_v1` **2 failed**（startup 与 overload 两条全红）；恢复后通过。
  4. **变异 D（绕过锁内二次复核）**：在 `_recheck_fresh_v2_fence_locked` 的 `verified` 非空判断后直接插入 `return True` → `-k lock_recheck_rejects_fence_changed_after_precheck` **1 failed**（TOCTOU 围栏变化负例红）；恢复后通过。
- **门禁实跑**：
  - `.venv/bin/python scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`，退出码 0**（含 env-inventory 373 读取名零扰动、ruff、eslint、tsc、knip、compileall、layering C1–C5、gov-surface、inner-imports 602/602、proto-drift、sync-db-ratchet、openapi-drift 288 路径/621 Schemas 零漂移；schema-at-head 因 worktree 无 `DATABASE_URL` 按设计 WARN 跳过）。注：仓库根目录与 `frontend/package.json` 均未定义 `npm run check:quick` 脚本，仓库 `check:quick` 的唯一实体是 `scripts/run_gates.py check:quick`。首次运行时 `knip` 因软链主 checkout 的陈旧 `frontend/node_modules` 缺 `openapi-typescript` 报环境性未列出二进制，按既定规程仅在本 worktree 内 `unlink` 软链后 `npm ci --prefer-offline --no-audit --no-fund`（不改 lockfile、不动主 checkout），随后 19 门全绿。
  - `.venv/bin/python tools/dev/check_sync_db_ratchet.py` → **退出码 0**（存量同步 DB 消费方 77/77，调度器事件循环同步 DB 命中 0）。
  - `.venv/bin/python tools/dev/check_inner_imports.py` → **退出码 0**（函数体内 import 602/602，未新增内嵌 import）。

### 第 1 轮独立复核返修验证（#4777 R1 / R2，2027-01-01）

针对复核评论 `issuecomment-8282118815` 证实的 R1（轮次起点 `now` 误杀预检期间新写入 KV）与 R2（入口缓存 `defer_liveness` 漏掉轮次内 overload）两项 P1 时序缺陷补测并复跑：

- **新增时序回归用例（共 9 个用例）**：
  - `backend/tests/test_v2_lease_renewal_and_status.py`：
    - `test_v2_lease_renewer_samples_obs_now_after_get_msg_returns`（RUNNING / PENDING 2 例，注入时钟模拟 `get_msg` 期间写入晚于轮次起点 80ms 的 KV）；
    - `test_v2_lease_renewer_live_nats_written_during_get_msg_is_revived`（真实 NATS：包装 `get_msg` 在读取内部才 `kv_put` 新鲜进度）；
    - `test_v2_lease_renewer_rejects_true_future_timestamps_dynamic_obs_now`（`server_ts` / `emitted_at` 2 例，验证 `now_dt=None` 动态观测下真正未来时间戳仍拒绝）。
  - `backend/tests/scheduler/test_reconciler_v2_revival_and_grace_4749.py`：
    - `test_reconciler_progress_written_during_kv_precheck_not_killed`（RUNNING / V2 PENDING 2 例，`get_msg` 回调等待 20ms 后写入 `server_ts > 轮次起点` 的新鲜 KV → 返回 `(0,0,0)`）；
    - `test_overload_during_kv_precheck_defers_liveness_but_cleans_orphan_and_d5`（KV 预检期间 `record_db_overload("pool_timeout")` 且无新鲜 KV → 返回 `(0,0,2)`，RUNNING/UNKNOWN/V2 PENDING 原状态与 ACTIVE 租约保留，孤儿与 D5 两个过期租约正常 RELEASED）；
    - `test_overload_after_stale_scan_defers_unknown_grace_keeps_claim_unconfirmed`（首条扫描 SELECT 返回后记录 overload → 返回 `failed=1`，即 `unknown_grace_timeout` 贡献 0 不终态化，`claim_unconfirmed` 正常转 FAILED）。
- **新增测试集实跑（派单 9 文件，经 `./scripts/project_python.sh scripts/run_pytest.py`）**：首轮 **121 passed**（80.64s）；四组变异恢复后最终复跑 **121 passed**（81.66s）。
- **可逆变异自证（临时编辑源文件，每次清理 `__pycache__/*.pyc`，恢复后核对两生产文件 SHA256 与变异前完全一致）**：
  1. **M-R1-renewer（恢复轮次起点固定 `now` 传入 `_progress_is_fresh`）**：`-k "samples_obs_now_after_get_msg_returns or live_nats_written_during_get_msg_is_revived"` → **3 failed**（注入时钟 2 例 + 真实 NATS 1 例全红）；恢复后通过。
  2. **M-R1-reconciler（预检恢复传轮次起点固定 `now_dt=round_now`）**：`-k progress_written_during_kv_precheck_not_killed` → **2 failed**（RUNNING 与 V2 PENDING 全红）；恢复后通过。
  3. **M-R2-expired（三处转换前实时重读恢复为入口缓存 `defer_liveness`）**：`-k overload_during_kv_precheck_defers_liveness_but_cleans_orphan_and_d5` → **1 failed**；恢复后通过。
  4. **M-R2-stale（锁内实时重读恢复为入口缓存 `defer_liveness`）**：`-k overload_after_stale_scan_defers_unknown_grace_keeps_claim_unconfirmed` → **1 failed**；恢复后通过。
- **门禁复跑**：
  - `env -u DATABASE_URL -u TEST_DATABASE_URL ./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`，退出码 0**。
  - `.venv/bin/python tools/dev/check_sync_db_ratchet.py` 与 `.venv/bin/python tools/dev/check_inner_imports.py` → **均退出码 0**（77/77、602/602）。
  - SourceGuard `handle_job_lease_release(` 字面量保持 **6 处**；白名单仍为原 5 个文件。

### 第 2 轮独立复核返修验证（契约修订 v1.2，#4777 R3）

针对第 2 轮复核评论 `issuecomment-8299548857` 证实的 R3（预检持有打开的只读 PG 事务等待 NATS I/O 触发 #4259 `idle_in_transaction_session_timeout`）与规划者契约修订 v1.2（#4749 评论 `c10`）实施修复。`v2_lease_renewer.py` 本轮无需改动（R1 修复已满足其契约）。

- **新增回归用例（4 个 `test_` 函数 / 4 个用例，均在 `test_reconciler_v2_revival_and_grace_4749.py`）**：
  1. `test_precheck_no_idle_in_transaction_under_pg_idle_timeout`：独立 `QueuePool` 引擎 + `connect_args={"server_settings": {"idle_in_transaction_session_timeout": "500"}}` 并显式 `SET`/测后 `RESET`，注入 1.0s 慢 NATS `get_msg`（期间用独立连接查 `pg_stat_activity`）+ 1 条过期 V2 RUNNING + 1 条孤儿租约 + 1 条 D5 租约 → `observed_idle_in_tx == []`、无 `PendingRollbackError`、`commit()` 成功、返回 `(1, 0, 2)`（RUNNING 按过期收敛 UNKNOWN/lease_expired，孤儿与 D5 租约 RELEASED）。
  2. `test_unknown_and_terminal_v2_jobs_make_zero_precheck_calls`：过期 V2 UNKNOWN（过宽限）与 V2 COMPLETED（D5）候选即使 KV 有新鲜进度，`check_v2_job_progress_fresh` 调用次数与 `get_msg` 次数均精确为 **0**，同时原 Phase 2 / D5 清理正常（`(0, 1, 1)`）。
  3. `test_precheck_budget_retains_done_and_cancels_pending`：1 条快路径健康 V2 + 4 条挂起慢候选（sleep 1.2s），`precheck_budget_seconds=0.15` → 总耗时 < 0.8s、快路径候选保留豁免仍 RUNNING/ACTIVE、4 条慢候选 fail-closed 收敛 UNKNOWN（`(4,0,0)`）、4 个慢子任务全部被取消清理、单条 `reconciler_v2_nats_precheck_budget_exhausted` WARNING（`total=5 checked=1 skipped=4`）。
  4. `test_precheck_outer_cancellation_propagates_and_reaps_children`：外层 `task.cancel()` 打断 `asyncio.wait` → 子任务收到取消并清理（`child_cancelled=True`），外层严格抛 `CancelledError`（`task.cancelled() is True`），无悬空子任务。
  - 本文件最终精确规模：**17 个 `test_` 函数 / 22 个收集用例**（初版 10/14 + R1/R2 3/4 + R3 4/4）。
- **实现期两处真实测试拦截与校准记录（如实留痕）**：
  - 初版 `asyncio.wait` 代码对 `done` 中 `t.cancelled()` 直接跳过，既有测试 `test_reconciler_propagates_cancellation_from_kv_read` 立即转红（KV 层抛 `CancelledError` 被吞成 fail-closed）→ 修正为区分「预算前已取消（传播）」与「预算到期后取消 pending（fail-closed）」，复跑全绿。
  - 首版 GUC 测试用 `async_db_factory`（`NullPool`）+ `SET` 后 `commit()`，做 M1（注释 `rollback`）变异自证时发现**假绿（未转红）**：根因是 `NullPool` 在 `commit()` 时直接关闭物理连接导致会话 GUC 随之丢失。改为独立 `QueuePool` 引擎 + `server_settings` 出生即带 GUC 后，正常代码绿（1 passed）且 M1 变异立即红（1 failed，真实抛出 `PendingRollbackError`）。
- **最终实跑结果**：
  - 派单 9 文件经 `./scripts/project_python.sh scripts/run_pytest.py -q`：**125 passed, 0 failed**（99.63s；较 R1/R2 轮的 121 净增 4 例）。
  - 可逆变异（清 `__pycache__`，恢复后核对 `device_lease_reconciler.py` SHA256 与变异前一致）：
    1. **M1 注释 `await db.rollback()`**：`test_precheck_no_idle_in_transaction_under_pg_idle_timeout` **1 failed**（`sqlalchemy.exc.PendingRollbackError`）；恢复后通过。
    2. **M2 去掉 `JobInstance.status.in_(('PENDING','RUNNING'))` 过滤**：`test_unknown_and_terminal_v2_jobs_make_zero_precheck_calls` **1 failed**；恢复后通过。
    3. **M3 去掉总预算 `timeout=None`**：`test_precheck_budget_retains_done_and_cancels_pending` **1 failed**（耗时 ~1.2s 超 0.8s 且 `cancelled_slow` 为空）；恢复后通过。
  - 门禁：`env -u DATABASE_URL -u TEST_DATABASE_URL ./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`，rc=0**（Agent Note 更新后再复跑确认）；`check_sync_db_ratchet.py` 与 `check_inner_imports.py` 均 **rc=0**（77/77、602/602）；SourceGuard `handle_job_lease_release(` 保持 **6 处**；白名单仍为原 5 文件（本轮实际改 3 个文件）。

## Revisit

- **终态出口（过渡项边界）**：120s 冷静期与 NATS-First 豁免是控制面恢复窗口的数据面保护，不是永久豁免。健康作业在冷静期结束后必须由 `V2LeaseRenewer` 正常续租（过期租约走受控复活），无新鲜 KV 的作业在冷静期后第一轮正常收敛；若未来 `JobResumeRequest/Response` 握手与混沌回放（#4740 / #4525 Phase 2 SIGSTOP 6 分钟）上线，应复核「KV 新鲜但长时间无终态上报」的作业是否需要额外的最大无终态水线上限。
- **NATS 挂死下的预检容量包线（v1.2 后已收敛）**：预检已排除 `UNKNOWN` 与终态候选、在 NATS I/O 前关闭只读 PG 事务，并受 `_V2_PRECHECK_BUDGET_SECONDS = 5.0` 总预算硬顶（远小于 `reconciler_interval_seconds = 15s` 与 30s PG idle-in-tx 超时）；预算耗尽后未完成候选本轮 fail-closed（其中 RUNNING 若无锁内豁免则按过期收敛 UNKNOWN），下一轮有 5s 预算重试。非阻塞观察（第 2 轮复核项 3，未扩面）：`V2LeaseRenewer.renew_once` 存量串行循环在 N 台候选全部 KV 超时时最坏约 `N × 2s`（因其 `_scan_candidates` 已关闭事务，不触发 PG idle-in-tx 超时），如未来规模显著扩大可在容量治理另单评估并发/预算。
- **复活与 Unit 2/Unit 3 联调**：本单元合入后须与 Unit 2（后端 `JobResumeRequest` 处理）和 Unit 3（Go Agent 恢复触发）联合验证端到端闭环，尤其核对升代次后 KV 立即刷新与本续租器 `state.execution_epoch == candidate.state_epoch` 的时序配合。
