# V2 运行期租约围栏续期、回收隔离与设备态复位（#4682 RB-U1）

Status: implemented
Class: bug-fix

## Decision

按批次 `#4682`（V2-Runtime-Bridge，Track A）v1.1 §2.1 RB-U1 实施：

1. **Go Agent 周期保活（`agent-go/internal/engine/engine.go`）**：默认 `60s`（`LeaseKeepaliveInterval`，测试可注 `50ms`）只调用 `PutJobProgress` 刷新 `job_progress/job.<id>` KV，绝不调用 `PublishEventEnvelope` 写 `STP_EVENTS`；快照保留最近一次真实 `stage`/`step_id`/`outcome` 与当前 `execution_epoch`/`lease_fencing_token`。进入 Stage 1 K-Lane `Acquire` 之前以 `WORKFLOW_STAGE_FLASH` + `RUNNING` 写首条合法快照（空阶段直接拒写）；保活绑定独立 `keepaliveCtx`，覆盖 `force=false` 中止后的 `flashCtx`/`disarmCtx`/`collectCtx`，在 `outbox.EnqueueAndNotify` 之前停表并等待 goroutine 退出。
2. **控制面 `V2LeaseRenewer`（`backend/services/v2_lease_renewer.py`，纯异步）**：Step 1 只读扫描 `DeviceLease(ACTIVE, JOB) JOIN V2JobStreamState JOIN JobInstance(PENDING/RUNNING)` 后显式结束读事务；Step 2 在零 DB 事务/行锁下读取 NATS KV 进度：因 `.venv` 的 `nats-py==2.17.0` `KeyValue._get()` 硬编码 `created=None`，改用真实 JetStream `get_msg(f"KV_{KV_JOB_PROGRESS}", subject="$KV.job_progress.job.<id>")`（API 将 `subject` 映射为 `last_by_subj`）读取服务端 `raw_msg.time`，过滤 `KV-Operation: DEL/PURGE` 与 `NotFoundError`，验证 `0 <= now - server_ts <= 150`，并校验 `job_id`/`execution_epoch`/`lease_fencing_token`/`outcome != STAGE_OUTCOME_ABORTED` 四重围栏及 `emitted_at_unix_ms` 允许 `-30_000ms` 跨主机快偏；Step 3 写事务严格按 `JobInstance (ORDER BY id) → Device (ORDER BY id) → DeviceLease (ORDER BY id)` 加锁，绝不对 `V2JobStreamState` 加 `FOR UPDATE`，以 `populate_existing=True` 复核作业仍 `PENDING/RUNNING`（绝不续期 `UNKNOWN`）、租约 ACTIVE 未过期、代次未变后续期 `300s`；单候选/单轮异常隔离。`backend/main.py` lifespan 仅在 `is_nats_enabled() and (is_admission_v2_enabled() or is_log_funnel_v2_enabled())` 时启动，零耦合 `STP_V2_WS_ENABLED`，`_lifespan_cleanup` 在 `close_nats_bus()` 之前停止。
3. **回收隔离（`backend/scheduler/recycler.py`）**：Pass #1 PENDING 120s、Pass #2 RUNNING 900s 候选与锁内复读、Pass #2b PATROL stall（Python/SQL 两条候选路径及 `_mark_patrol_stall` CAS）统一排除存在 `V2JobStreamState` 行的 V2 作业；V1 作业无该行，行为零变化，仍在既有 `LEGACY_SYNC_DB_FILES` 基线内。
4. **V2 PENDING 过期回收与设备态复位**：
   - `backend/scheduler/device_lease_reconciler.py` Check 1 在已持 `Job → Device → Lease` 锁序内，对 `PENDING` 分支只读 `exists(V2JobStreamState.job_id == job.id)`（不加锁）：V1 保持 `skip`；V2 且租约已过期时调用 `handle_job_lease_release` → `JobStateMachine.transition(job, FAILED, "v2_pending_lease_expired")` → `job.ended_at = now` → 交 savepoint 外 `PlanAggregator.on_job_terminal`；
   - `backend/services/log_funnel_v2.py` 在 `released and not converted_to_debt` 后、`backend/services/abort_v2.py` Set A 释租后、`backend/scheduler/device_lease_reconciler.py` Check 1 非欠账释租路径（D5 终态 / Phase 2 `UNKNOWN` 超时 / V2 `PENDING` 超时），同事务复核无残留 `ACTIVE` 租约且设备仍为 `BUSY` 时，按 `telemetry_kv._derive_device_business_status(..., has_active_lease=False)` 复位 `ONLINE`/`OFFLINE`/`ERROR`；转为 `MAINTENANCE` 欠账或非 `BUSY` 不误改；
   - `backend/services/abort_v2.py` 在锁 `DeviceLease` 之前按 `Device.id ASC FOR UPDATE` 预锁本批目标设备，恢复全仓 I5 共偏序 `PlanRun → JobInstance → V2JobStreamState → Device → DeviceLease`。

## Alternatives

- **依赖 `KeyValue.get().created` 作为新鲜度时钟**：否决——实证 `nats-py==2.17.0` 的 `KeyValue._get()` 硬编码 `created=None`，真实 NATS 下会抛错或拒续；改走 `jetstream.get_msg(...).time` 且无需修改 `nats_bus.py`。
- **在 `V2LeaseRenewer` 中 `FOR UPDATE` 锁 `V2JobStreamState` 或继续更新 `JobInstance` 执行心跳字段**：否决——前者与 `log_funnel_v2.py` 的 `V2JobStreamState → JobInstance` 锁序成环；后者会把业务进度伪装成回收活性证据；按方案在 `recycler.py` 以 `V2JobStreamState` 存在性隔离 V2 作业。
- **放宽 `emitted_at_unix_ms` 新鲜度或只靠 Agent 宿主机时间**：否决——跨主机正时钟偏置会持续误拒；服务端 `raw_msg.time` 为主、仅对 `emitted_at` 容忍 `-30_000ms` 快偏。
- **欠账租约或非 `BUSY` 设备也强制复位**：否决——会覆盖 `MAINTENANCE` 欠账语义与心跳拥有的既有状态；仅在非欠账释租且无残留 ACTIVE 租约时复位 `BUSY`。

## Verification

- `cd agent-go && go vet ./... && go test -race -count=1 ./internal/engine`：通过（含 `lease_keepalive_test.go` 的周期刷新、纯 KV 零 `STP_EVENTS`、K-Lane 排队前首快照、`force=false` 下 `flashCtx`/`disarmCtx` 续刷与终态前停表零泄漏）。
- 隔离 PG + 隔离 `nats:2.15.3-alpine -js`：`./scripts/project_python.sh scripts/run_pytest.py backend/tests/test_v2_lease_renewal_and_status.py backend/tests/test_log_funnel_v2.py backend/tests/test_abort_v2.py -q`：42 passed（含真实 NATS KV 续租、+20s 快偏、>150s/DEL/PURGE/UNKNOWN/过期租约/旧 epoch/旧 token/ABORTED/future skew 拒续、`recycle_once()` V2 PENDING/RUNNING/PATROL 存活且同龄 V1 回收、V2 PENDING 过期回收为 FAILED、`log_funnel_v2`/`abort_v2`/`reconciler` 三态复位与 `MAINTENANCE` 不误改、lifespan 在 `close_nats_bus()` 前停表）。
- 回归：`./scripts/project_python.sh scripts/run_pytest.py backend/tests/scheduler/test_device_lease_reconciler.py backend/tests/scheduler/test_recycler.py backend/tests/scheduler/test_recycler_patrol_stall_pg_query.py -q`：75 passed。
- `./scripts/project_python.sh scripts/run_gates.py check:quick`：19/19 gates 通过（含 ruff、compileall、layering C1–C5、god-files、proto-drift、sync-db-ratchet、openapi-drift；本 worktree 的 `frontend/node_modules` 链接至同版本依赖工作树）。
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check`：通过（5080 文件）；`gen_proto_v2.py --check`：零漂移；`./.venv/bin/lint-imports --no-cache`：C1–C5 5 kept / 0 broken；`tools/dev/check_sync_db_ratchet.py`：77/77 基线、零新增回流。
- Python 3.11 语法自检：`docker run --rm --user "$(id -u):$(id -g)" -v "$PWD":/w -w /w python:3.11-slim python -m compileall -q backend/services/v2_lease_renewer.py backend/services/log_funnel_v2.py backend/services/abort_v2.py backend/scheduler/recycler.py backend/scheduler/device_lease_reconciler.py backend/main.py backend/tests/test_v2_lease_renewal_and_status.py`：通过。
- SourceGuard 回归：`./scripts/project_python.sh scripts/run_pytest.py tests/test_device_return_u3_sourceguard_3728.py -q`：8 passed（V2 PENDING 新释放调用经导入别名保持既有 `handle_job_lease_release(` 锚点计数 6）。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- `device_lease_reconciler` Check 0（`ABORT_ACK_GRACE_SECONDS=60s`）与 V2 优雅中止长解除交互尚未在本单元闭合（前置复核 N3）：V2 不写 `execution_state`/`disarm_guard`/`finishing_guard`，`force=false` 中止后若 Stage 5A+5B 超过 60s，Check 0 仍可能把 V2 `RUNNING` 作业提前翻为 `UNKNOWN`，随后终态报告因 `unknown_job_requires_resume_handshake` 被拒收；需另立小单跟进。
- 若后续调整 `DeviceLease` TTL、Agent 保活周期或 NATS 与控制面时钟同步边界，需同步复核 `150s` 新鲜度窗口、`-30_000ms` 容差与 `V2LeaseRenewer` 默认 `30s` 轮询周期。
- 设备 `BUSY` 复位逻辑当前按 Scope 限制分置在 `log_funnel_v2` / `abort_v2` / `device_lease_reconciler` 三处；后续如需统一，可下沉到 `device_return` 领域服务，但应避免把欠账语义混入非欠账释租入口。
