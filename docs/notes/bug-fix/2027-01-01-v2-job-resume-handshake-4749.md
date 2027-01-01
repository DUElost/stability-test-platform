# V2 JobResumeRequest/Response 恢复握手与 durable consumer 热升级（#4749 U2）

Status: implemented
Class: bug-fix

## Decision

按载体 `#4749` Unit 2 实施（零 Protobuf 改动、零 DB migration、零新增环境变量，仅改 `backend/services/log_funnel_v2.py` 与两份测试文件）：

1. **订阅面与存量 durable consumer 原地热升级**：
   - `FUNNEL_FILTER_SUBJECTS` 加入 `stp.events.job.*.resume_request`；
   - 新增 `_ensure_durable_consumer_filter_subjects(js, *, stream, durable, consumer_cfg)`，在 `V2LogFunnelConsumer._consume_loop` 的 `pull_subscribe` 之前调用。实测 `nats-py==2.17.0` 的 `pull_subscribe` 在 durable 已存在时直接跳过 `add_consumer` 并静默绑定旧配置（临时 `nats:2.15.3-alpine -js` 实测：旧 5 主题 consumer 再以 6 主题配置 `pull_subscribe` 后，服务端 `filter_subjects` 仍为 5 题），故必须显式 `consumer_info` 比对：
     - `consumer_info` 抛 `NotFoundError` → 不干预，交由 `pull_subscribe` 首次创建；
     - 已有 `filter_subjects` 集合与目标集合相等 → 不重复调用 `add_consumer`；
     - 不等 → 基于 `existing.config` 用 `dataclasses.replace` 保留不可变字段（`deliver_policy` / `ack_policy` / `replay_policy` / `opt_start_seq` / `opt_start_time` / `name` / `durable_name` 等），仅更新 `filter_subjects=list(consumer_cfg.filter_subjects)`、`ack_wait`、`max_deliver` 并清空单数 `filter_subject`，调用 `add_consumer` 原地热更新，打 INFO 日志 `v2_log_funnel_consumer_filter_subjects_updated`；
     - 更新失败记录 ERROR 并向上抛出，由 `_consume_loop` 退避重试，绝不静默吞错；
     - `js` 无 `consumer_info` / `add_consumer`（测试 mock）时安全跳过。
2. **`ingest_job_resume_request` 与 `JobResumeResult`**：
   - `dispatch_funnel_envelope_bytes` 新增 `kind == "job_resume_request"` → `ingest_job_resume_request(env.job_resume_request, session_factory=..., bus=..., now=...)`；
   - 返回 `JobResumeResult(granted, request_id, job_id, granted_execution_epoch, lease_fencing_token, reject_reason="", idempotent_replay=False)`；
   - 毒丸校验：`job_id <= 0`、`request_id` 去空白后为空、`current_execution_epoch <= 0`、`lease_fencing_token <= 0` 抛 `PoisonPayloadError`（consumer `term()`）。
3. **单短异步事务与全局无环锁序**（NATS I/O 全程在行锁外）：
   - 严格按 `V2JobStreamState (job_id FOR UPDATE) → JobInstance (id FOR UPDATE) → DeviceLease (device_id + ACTIVE, ORDER BY id FOR UPDATE)` 取锁，与 `ingest_job_completion` 一致；**绝不用** `_lock_or_create_job_state` 自动建脏行；
   - `stream_state_missing` / `job_not_found` 即 rollback 并确定性拒绝；
   - 目标 `host_id = req.host_id.strip() or state.host_id.strip() or job.host_id.strip()`；`state` 缺失时仅回退 `req.host_id`。
4. **严格校验顺序与确定性拒绝原因**（与 Unit 3 锁定契约逐字一致）：
   1. `state.terminal_status is not None` 或 `job.status in _TERMINAL_JOB_STATUSES` → `job_already_terminal:<job.status>`；
   2. 请求 `host_id` 非空且与 `state.host_id` / `job.host_id`（非空值）不一致 → `host_mismatch`；请求 `device_serial` 非空且 `state.device_serial` 非空且不相等 → `device_serial_mismatch`；
   3. 无 ACTIVE 租约 → `lease_missing`；租约非 `LeaseType.JOB` 或 `job_id != job.id` → `lease_owned_by_other`；`active_lease.lease_generation != lease_token` → `lease_fencing_token_mismatch`；`state.lease_fencing_token > 0` 且不等于 `lease_token` → `stream_lease_token_mismatch`；
   4. 代次与状态机分流（恢复标记写入 `job.status_reason` `Text` 列：`v2_resume_granted:<request_id>:e<old>-><new>`，零迁移）：
      - **A 同 `request_id` 重投幂等**：`job.status == RUNNING` 且 `state.execution_epoch == current_epoch + 1` 且 `job.status_reason == v2_resume_granted:<rid>:e<current>-><state_epoch>` → 续租（`expires_at = max(旧值, ts + 300s)`）、commit、返回 `granted=True, idempotent_replay=True`，绝不二次递增 epoch，绝不误判 stale；
      - **B 代次不匹配防脑裂**：`current_epoch != state.execution_epoch` → rollback、`stale_execution_epoch`；
      - **C 核心 `UNKNOWN → RUNNING` 恢复**：`new_epoch = state.execution_epoch + 1`，写 `execution_epoch`、`collector_health_seq = 0`、`updated_at`，`JobStateMachine.transition(job, RUNNING, "v2_resume_granted:<rid>:e<old>-><new>")`，清 `job.ended_at = None`，租约续期 `ts + 300s`（即使原租约已过期也允许），commit、`granted=True, granted_execution_epoch=new_epoch`；
      - **D 健康作业重连探活幂等**：`RUNNING` / `PENDING` 且代次匹配 → 仅顺延租约 `renewed_at = ts`、`expires_at = ts + 300s`（含原已过期情形），不改状态、不递增 epoch，commit、`granted=True, granted_execution_epoch=state_epoch`。
   5. 拒绝路径均 rollback（DB 零变更）后仍发布响应。
5. **提交/回滚后锁外发布 `JobResumeResponse`**：
   - `Envelope(schema_version=2, trace_id=f"resume-resp:{job_id}:{request_id}", emitted_at_unix_ms=now_ms, job_resume_response=JobResumeResponse(...))` 发布至 `host_command_subject(host_id, "resume_response")`（仅当 `active_bus is not None and host_id`）；
   - 沿用 `_publish_job_completion_ack` 纪律：每次发布使用唯一 `msg_id`（避免 `STP_COMMANDS` 2 分钟去重窗吞掉重投补发的响应）；NATS 瞬态失败直接上抛，由 `V2LogFunnelConsumer` 执行 `msg.nak(delay=backoff)` 重投（下次命中 Branch A 或 Branch D 幂等补发响应），**绝不**伪造 `granted=false`。
6. **既有 `ingest_job_completion` 行为保持不变**：`UNKNOWN` 作业直接上报终态仍返回 `TERMINAL_ACK_STALE_EPOCH_OR_LEASE` + `detail="unknown_job_requires_resume_handshake"`。

## Alternatives

- **依赖 `pull_subscribe` 的 `config` 自动更新存量 consumer**：否决——`nats-py==2.17.0` 源码在 durable 存在时直接跳过 `add_consumer`，生产既有 `v2-cp-log-funnel` 将永远收不到 `resume_request`；改为显式 `consumer_info` 比对 + `add_consumer` 原地更新。
- **换新 durable consumer 名称而非原地升级**：否决——会重置已有水位与未确认积压语义、遗留旧 consumer；`filter_subjects` 原地更新在 NATS 2.15.3 实测成功且保留 `deliver_policy` / `opt_start_seq` / `replay_policy` 等不可变字段。
- **用 `_lock_or_create_job_state` 懒建 stream state**：否决——会为未知作业自动插入脏行，破坏 `stream_state_missing` 的确定性拒绝契约，且掩盖状态缺失事故。
- **新增 `resume_request_id` 列 / 迁移记录幂等键**：否决——本单元硬约束零 DB migration；`job.status_reason`（`Text`）写入含 `request_id` 与新旧代次的恢复标记足以覆盖「提交成功但响应未送达」窗口，且 Terminal/后续转换会自然覆盖它。
- **升代次时保持 `collector_health_seq` 单调而非归零**：否决——`ingest_collector_health` 只在 `epoch > state.execution_epoch` 时归零；resume 预先写入新 `execution_epoch` 后，若保留旧代次高水位，Agent 重连后从低 `stream_seq` 起算的新代次健康报告会被误拒 `stale_stream_seq`。归零与 `ingest_launch_receipt` 同口径；旧代次事件仍被 `_is_stale_epoch_or_lease` 的 `stale_epoch` 硬拦截，不会跨代次污染。
- **健康 `RUNNING` / `PENDING` 重连也递增 `execution_epoch`**：否决——会无谓轮换代次围栏并使在途旧代次日志/健康事件失效；探活只需续租。
- **NATS 响应发布失败时返回 `granted=false`**：否决——瞬态发布故障下伪造确定性拒绝会诱导 Unit 3 走有界 5A 解除误杀健康作业；上抛触发 JetStream 重投，利用幂等分支补发。
- **响应使用固定 `msg_id`**：否决——首次发布成功但 ACK 丢失时，2 分钟去重窗会吞掉重投补发；与 `_publish_job_completion_ack` 一致采用唯一 `msg_id`。

## Verification

- 目标回归（隔离 PG testcontainers，本 worktree 实跑）：
  - `./scripts/run_pytest.sh -q backend/tests/test_v2_job_resume_handshake_4749.py`：20 passed（首轮 1 failed 为测试断言 marker 多写了一个 `e`，与方案公式 `e<old>-><new>` 对齐后全绿）。
  - `./scripts/run_pytest.sh -q backend/tests/test_v2_job_resume_handshake_4749.py backend/tests/test_log_funnel_v2.py`：36 passed。
  - `./scripts/run_pytest.sh -q backend/tests/test_v2_job_resume_handshake_4749.py backend/tests/test_log_funnel_v2.py backend/tests/test_abort_v2.py backend/tests/test_v2_lease_renewal_and_status.py tests/test_lock_order_collection_total_order.py`：82 passed, 4 warnings in 66.50s（含锁序全仓扫描、既有 UNKNOWN 直报终态拒收 `unknown_job_requires_resume_handshake` 保持绿）。
- 可逆变异自证：
  - 临时将 Branch A 条件改为 `if False and (...)`：`test_resume_redelivery_same_request_id_is_idempotent_after_publish_failure` 与 `test_resume_publish_failure_naks_and_redelivery_resends_granted_response` 2 failed（重投被误判 `stale_execution_epoch` 且未补发响应）；恢复后 2 passed。
  - 临时删除 `_consume_loop` 中 `await _ensure_durable_consumer_filter_subjects(...)` 调用：`test_consume_loop_hot_upgrades_filter_subjects_before_pull_subscribe` 1 failed（`add_consumer` 未被调用、`events` 顺序不符）；恢复后 1 passed，且 `grep MUTATION-CHECK` 无残留。
- 真实 NATS 2.15.3 + `nats-py 2.17.0` 临时容器实测（已清理）：旧 5 主题 durable 经 `consumer_info` + `dataclasses.replace(existing.config, filter_subjects=6 主题, ack_wait, max_deliver, filter_subject=None)` + `add_consumer` 原地更新成功，`filter_subjects` 变为 6 项且 `ack_wait` / `deliver_policy` 保持；不带该步骤的 `pull_subscribe` 确认不会更新旧 consumer。
- 门禁与静态检查：
  - `.venv/bin/python scripts/run_gates.py check:quick`：19/19 gates 通过（首轮 `knip` 因主检出 `frontend/node_modules` 缺 `openapi-typescript` 失败，按 worktree 初始化约定在本 worktree 执行 `npm --prefix frontend ci --prefer-offline --no-audit --no-fund` 后重跑全绿；未改任何 tracked 前端文件）。
  - `.venv/bin/python tools/dev/check_sync_db_ratchet.py`：通过（77/77 基线，414 控制面生产文件，零新增回流）。
  - `.venv/bin/python tools/dev/check_inner_imports.py`：通过（函数体内 import 602/602）。
  - `.venv/bin/python -m ruff check backend/services/log_funnel_v2.py backend/tests/test_log_funnel_v2.py backend/tests/test_v2_job_resume_handshake_4749.py`：All checks passed。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- `job.status_reason` 中的 `v2_resume_granted:<rid>:e<old>-><new>` 标记会在后续终态转换时被覆盖；Branch A 幂等只在「恢复提交成功 → 响应送达前」窗口有效，此窗口后同 `request_id` 重投会确定性得到 `job_already_terminal:<status>`（符合 Unit 3 契约）。若未来需要跨更久窗口的请求级幂等，需评估专用列/表。
- `collector_health_seq = 0` 依赖 `ingest_collector_health` 既有代次校验语义；若健康报告协议改为序号全局不复位或增加字段，需复核此处的重置条件。
- durable consumer 热升级假设当前 NATS server 允许原地修改 `filter_subjects`（已在 2.15.3 验证）；若生产升级后策略拒绝或权限受限，consumer 会持续记录 `v2_log_funnel_consumer_filter_subjects_update_failed` 并退避重试，需纳入运维告警观察。
- 多控制面副本并发读改写同一 consumer 时，若部署版本携带的目标主题集合不一致，以最后写入者为准；正常滚动窗口内两份版本均包含旧 5 主题 + 新主题，收敛安全。
- `DEFAULT_LEASE_TTL_SECONDS` 直接引用 `backend/services/v2_lease_renewer.py` 常量（当前 300s）；若 Unit 1 后续将其参数化或调整，resume 续租时长随之变化，需同步复核测试断言。
- `granted=false` 的 `reject_reason` 集合是与 Unit 3 锁定的跨端契约；任何新增拒绝原因必须双端同步更新并在契约中登记。
