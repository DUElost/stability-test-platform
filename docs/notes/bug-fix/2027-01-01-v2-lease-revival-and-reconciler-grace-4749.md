# V2 租约过期受控复活、reconciler 120s 过载冷静期与 NATS-First 判死豁免（#4749 Unit 1）

Status: implemented
Class: bug-fix

## Decision

本单元部分修订 [2026-12-28-v2-lease-renewal-and-device-status.md](2026-12-28-v2-lease-renewal-and-device-status.md)（#4682 V2-RB-U1）中「租约已过 expires_at 一律机械拒续」的子规则，并补齐 [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md) D5 在控制面停机/冻结/重启窗口的防误杀闭环。未修订的既有不变量继续成立：正常未过期续租的 TTL（300s）、KV 新鲜窗口（150s）、客户端时钟偏斜容忍（30s）、四重围栏过滤、绝不续期 UNKNOWN 或终态作业（D5.2）、绝不调用租约释放入口（reconciler 的 `handle_job_lease_release(` 字面量保持精确 6 处）。零 Protobuf 改动、零 DB Migration、零新增环境变量。

1. **公共 NATS KV 进度新鲜度核验器（`backend/services/v2_lease_renewer.py`）**：
   - 新增模块级纯异步函数 `check_v2_job_progress_fresh(bus, *, job_id, expected_epoch, expected_lease_token, now_dt, progress_max_age_seconds=DEFAULT_PROGRESS_MAX_AGE_SECONDS, emitted_at_skew_ms=DEFAULT_EMITTED_AT_SKEW_MS, timeout_seconds=2.0) -> bool`。
   - 沿用 JetStream `get_msg(f"KV_{KV_JOB_PROGRESS}", subject=f"$KV.{KV_JOB_PROGRESS}.job.{job_id}")` 直读服务端时间戳，外层包 `asyncio.wait_for(..., timeout=timeout_seconds)` 防 NATS 抖动无限挂起；过滤 `KV-Operation: DEL/PURGE`（键大小写不敏感、值大写归一）、校验 `0.0 <= (now_dt - server_ts).total_seconds() <= progress_max_age_seconds`、`ev.job_id` / `ev.execution_epoch` / `ev.lease_fencing_token` 三重匹配、`outcome != STAGE_OUTCOME_ABORTED` 与 `now_ms - emitted_at_unix_ms >= -emitted_at_skew_ms`。
   - 超时、`NotFoundError`、解析失败等一切 `Exception` fail-closed 返回 `False`；`asyncio.CancelledError` 显式 `raise` 向上透传（`renew_once` 的 Step 2 循环同样显式透传 `CancelledError`）。
   - `V2LeaseRenewer._progress_is_fresh` 改为委托该公共函数，传入 `expected_epoch=candidate.state_epoch`、`expected_lease_token=candidate.lease_generation`，与原实现逐条等价，无双份实现漂移。
2. **打破 300s 过期死线（`V2LeaseRenewer` 受控续租复活）**：
   - `RenewalStats` 新增默认字段 `revived: int = 0`（置于末尾，4 参构造等值断言完全兼容）；复活既计入 `renewed` 总数又单独计入 `revived`。
   - `_renew_candidate` 中 `expires_at is None` 仍保守 `skipped`。当 `expires_at <= now_dt`（expired）时，锁内 I5 顺序（`JobInstance (ORDER BY id) → Device (ORDER BY id) → DeviceLease (ORDER BY id)`，均 `populate_existing=True`）复核：job 为 `PENDING/RUNNING`、lease 为 `ACTIVE` 的 `JOB` 租约且 `job_id/device_id` 匹配、`lease.lease_generation == candidate.lease_generation`、只读 `V2JobStreamState`（**不加 `FOR UPDATE`**）满足 `execution_epoch == candidate.state_epoch` 且 `lease_fencing_token == candidate.state_token` 且 `terminal_status is None`，且 Step 2 已通过 KV 新鲜度核验 → 提交 `renewed_at = now_dt`、`expires_at = now_dt + lease_ttl_seconds`，打 `v2_lease_renewer_revived_expired_lease job=%s lease=%s expired_by_s=%.1f` INFO 日志并返回 `"revived"`。未过期路径保持原行为不变。
3. **`device_lease_reconciler` 接入启动/DB 过载冷静期（`_LIVENESS_DISRUPTION_GRACE_SECONDS = 120.0`）**：
   - 顶层导入 `should_defer_liveness_check`（无新增函数内 import），在 `_reconcile_expired_leases`、`_reconcile_stale_unknown_jobs`、`device_lease_reconcile_once` 读取冷静期判定。
   - `_reconcile_expired_leases`：在孤儿租约与 D5 终态租约清理分支之后、Phase 1 / Phase 2 / V2 PENDING 分支之前统一 `defer_liveness` 短路 `continue`，因此孤儿清理与 D5 清理**继续执行**，而 `RUNNING→UNKNOWN`、`UNKNOWN→FAILED`（`unknown_grace_timeout`）与 V2 `PENDING→FAILED`（`v2_pending_lease_expired`）**全部暂缓**。每轮至多打一条汇总 INFO 日志 `reconciler_defer_liveness_expired_leases`。
   - `_reconcile_stale_unknown_jobs`：冷静期内仅跳过非 `claim_unconfirmed` 候选（预扫描与锁内各判一次），`claim_unconfirmed` 保持原逻辑立即终态化；每轮至多一条汇总 INFO 日志 `reconciler_defer_liveness_stale_unknown`。
   - `device_lease_reconcile_once`：冷静期内跳过 `_drain_remaining_rounds` 无效自续排空（INFO `reconciler_drain_skipped_liveness_grace`）。
   - `_reconcile_aborted_running_jobs`（显式人工 abort）与 `_reconcile_terminal_job_active_leases`（D5）以及 `_reconcile_unconfirmed_claims` 保持原逻辑不变、立即执行。
4. **V2 判死前 NATS-First 新鲜度豁免（仅 RUNNING / V2 PENDING，绝不豁免 UNKNOWN 与终态）**：
   - `_reconcile_expired_leases(db, *, nats_bus: Optional[NatsBus] = None)` 新增可选关键字参数，全部既有位置调用方签名兼容。
   - 在任何 `begin_nested()` / `FOR UPDATE` 行锁之前：仅当 `not defer_liveness`、存在带 `job_id` 的候选且（传入 `nats_bus` 或 `is_nats_enabled() and is_nats_ready()` 解析到全局 bus）时，一次性只读批量查询 `V2JobStreamState`（`job_id IN (...)`、`terminal_status IS NULL`、`execution_epoch > 0`、`lease_fencing_token > 0`，无 `FOR UPDATE`）。无 V2 流状态或无代次匹配租约（纯 V1 场景）直接返回空字典，**零 NATS 网络调用**。
   - 对匹配 `lease.lease_generation == state.lease_fencing_token` 的候选，以 `asyncio.Semaphore(16)` 有界并发调用 `check_v2_job_progress_fresh`，收集 `fresh_v2_fences[job_id] = (epoch, token)`。预检阶段不持有任何 `FOR UPDATE` 行锁（纯 `SELECT`）。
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
- **`device_lease_reconciler` 自行重写一份 KV 新鲜度解析**：放弃。与 `V2LeaseRenewer` 形成双份实现易漂移，故抽取 `check_v2_job_progress_fresh` 共用（reconciler 顶层导入，无循环依赖：`v2_lease_renewer` 仅依赖 core/models，不反向依赖 scheduler）。
- **冷静期内一并暂缓孤儿清理、D5 清理、人工 abort 与 `claim_unconfirmed`**：放弃。孤儿与已终态租约清理不会误杀在跑作业，反而能释放锁死的设备；显式人工 abort 是运维明确意图；`claim_unconfirmed` 针对从未被 Agent 确认的认领。误伤这些路径只会延长设备不可用时间。
- **在 reconciler 预检 KV 时以 `candidate.lease_generation` 作为 `expected_lease_token` 而不校验 `state.lease_fencing_token`**：放弃。预检先要求 `lease.lease_generation == state.lease_fencing_token` 再以 `state.lease_fencing_token` 核验 `ev.lease_fencing_token`，锁内同时复核 `lease.lease_generation` 与 `state.lease_fencing_token`，两侧代次任一漂移都无法通过豁免。
- **给复活新增 Prometheus 指标**：受白名单约束（禁改 `backend/core/metrics.py`）未新增指标，改用结构化 INFO 日志（`v2_lease_renewer_revived_expired_lease`、`reconciler_v2_skipped_fresh_nats_progress`）与既有 `RenewalStats` 计数承担可观测性。

## Verification

以下命令均在独立 worktree（基于 `origin/main@c2037de06`）通过 `.venv/bin/python scripts/run_pytest.py`（cgroup 内存硬顶 6 GiB、隔离 testcontainers PostgreSQL 16 与隔离 `nats:2.15.3-alpine -js`）执行，未触碰生产库：

- **基线（改动前）**：派单要求的既有测试子集（不含尚未创建的新测试文件）→ **86 passed**（69.44s）。
- **改动后完整隔离测试集（派单原命令 9 个文件）**：
  - `backend/tests/test_v2_lease_renewal_and_status.py`（含更新后的 `test_v2_lease_renewer_rejects_fenced_or_aborted_progress`：移除 `expired_lease` 旧拒续参数，新增复活与安全负例、公共函数超时/取消/墓碑测试）
  - `backend/tests/scheduler/test_reconciler_v2_revival_and_grace_4749.py`（新建 14 条测试函数 / 含参数化共 19 个用例）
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

## Revisit

- **终态出口（过渡项边界）**：120s 冷静期与 NATS-First 豁免是控制面恢复窗口的数据面保护，不是永久豁免。健康作业在冷静期结束后必须由 `V2LeaseRenewer` 正常续租（过期租约走受控复活），无新鲜 KV 的作业在冷静期后第一轮正常收敛；若未来 `JobResumeRequest/Response` 握手与混沌回放（#4740 / #4525 Phase 2 SIGSTOP 6 分钟）上线，应复核「KV 新鲜但长时间无终态上报」的作业是否需要额外的最大无终态水线上限。
- **默认 `timeout_seconds=2.0` 的容量包线**：单轮 `Semaphore(16)` 下 16 倍并发、单次 2s 上限，对 350 台级候选理论最坏耗时约 `ceil(N/16) * 2s`（NATS 全部挂死时约 44s，超过 reconciler 15s 间隔但有 `_reconcile_lock` 防并发重入）。若未来 V2 在跑规模超过千台且 NATS 集群多次整体无响应，应重议预检总墙钟预算或批量 KV 读取接口。
- **复活与 Unit 2/Unit 3 联调**：本单元合入后须与 Unit 2（后端 `JobResumeRequest` 处理）和 Unit 3（Go Agent 恢复触发）联合验证端到端闭环，尤其核对升代次后 KV 立即刷新与本续租器 `state.execution_epoch == candidate.state_epoch` 的时序配合。
