# V2 JobResumeRequest/Response 恢复握手与 durable consumer 热升级（#4749 U2）

Status: implemented
Class: bug-fix

## Decision

按载体 `#4749` Unit 2（含 2027-01-02 跨单元契约修订 **v1.1** 返修）实施（零 Protobuf 改动、零 DB migration、零新增环境变量，仅改 `backend/services/log_funnel_v2.py` 与两份测试文件）：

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
   4. 代次与状态机分流（契约 v1.1：恢复标记写入 `job.status_reason` `Text` 列 `v2_resume_granted:<request_id>:e<old>-><new>`，并在 `V2JobStreamState.metrics_json` 持久化保留键 `_last_resume = {"request_id", "from_epoch", "granted_epoch"}` 幂等账本，零迁移）：
      - **幂等账本辅助**：`_parse_last_resume_ledger` / `_last_resume_matches` / `_with_last_resume_ledger`；写入一律构造新 dict 副本赋值（`metrics_copy = dict(metrics or {}); metrics_copy["_last_resume"] = ...; state.metrics_json = metrics_copy`）确保 JSONB 脏检测可靠落库。`ingest_job_completion` 终态结算原有的 `state.metrics_json = parsed_metrics` 自然覆盖，不残留 `_last_resume`；
      - **A 同 `request_id` 丢回包幂等重放**：`job.status == RUNNING` 且 `state_epoch > current_epoch` 且（`job.status_reason == v2_resume_granted:<rid>:e<current>-><state_epoch>` **或** `_last_resume` 精确匹配 `(request_id, from_epoch == current_epoch, granted_epoch == state_epoch)`）→ 不升代次，续租 `expires_at = max(旧值, ts + 300s)`、commit、返回 `granted=True, granted_execution_epoch=state_epoch, idempotent_replay=True`；若仅恢复标记命中（升级前已恢复的在途作业尚无账本），顺手回填 `_last_resume` 以补全覆盖二次超时的场景（不改变契约行为）；
      - **A2 极端双重超时同 `request_id` 恢复**：首次授权回包丢失超过 300s、`reconciler` 将 `RUNNING(e2)` 再翻回 `UNKNOWN(e2)` 并覆写 `job.status_reason = "lease_expired"` 后，同一合法 worker 复用同一 `(request_id, current_epoch)` 重试：`job.status == UNKNOWN` 且 `state_epoch > current_epoch` 且 `_last_resume` 精确匹配 → 严守 `ADR-0074 D5.2` 单调递增 `new_epoch = state_epoch + 1`，写 `execution_epoch` / `collector_health_seq = 0` / `updated_at`，更新 `_last_resume`（保留 `from_epoch = current_epoch`、`granted_epoch = new_epoch`），`JobStateMachine.transition(job, RUNNING, v2_resume_granted:<rid>:e<current>-><new>)`，清 `job.ended_at = None`，续租 `ts + 300s`，commit、`granted=True, granted_execution_epoch=new_epoch, idempotent_replay=False`；
      - **B 代次不匹配防脑裂（零放宽）**：**不同 `request_id`** 携带 `current_epoch != state_epoch`（无论 `job.status` 是 `RUNNING` 还是 `UNKNOWN`）均不得命中 A / A2，严格 rollback 并拒绝 `granted=False, reject_reason="stale_execution_epoch"`；
      - **C 核心 `UNKNOWN → RUNNING` 恢复**：`new_epoch = state_epoch + 1`，写 `execution_epoch`、`collector_health_seq = 0`、`updated_at`、`_last_resume = {"request_id": request_id, "from_epoch": current_epoch, "granted_epoch": new_epoch}`，`JobStateMachine.transition(job, RUNNING, "v2_resume_granted:<rid>:e<old>-><new>")`，清 `job.ended_at = None`，租约续期 `ts + 300s`（即使原租约已过期也允许），commit、`granted=True, granted_execution_epoch=new_epoch`；
      - **D 健康作业重连探活幂等**：`RUNNING` / `PENDING` 且代次匹配 → 仅顺延租约 `renewed_at = ts`、`expires_at = ts + 300s`（含原已过期情形），不改状态、不递增 epoch，commit、`granted=True, granted_execution_epoch=state_epoch`。
   5. 拒绝路径均 rollback（DB 零变更，含 `metrics_json` 账本零变更）后仍发布响应。
5. **提交/回滚后锁外发布 `JobResumeResponse`**：
   - `Envelope(schema_version=2, trace_id=f"resume-resp:{job_id}:{request_id}", emitted_at_unix_ms=now_ms, job_resume_response=JobResumeResponse(...))` 发布至 `host_command_subject(host_id, "resume_response")`（仅当 `active_bus is not None and host_id`）；
   - 沿用 `_publish_job_completion_ack` 纪律：每次发布使用唯一 `msg_id`（避免 `STP_COMMANDS` 2 分钟去重窗吞掉重投补发的响应）；NATS 瞬态失败直接上抛，由 `V2LogFunnelConsumer` 执行 `msg.nak(delay=backoff)` 重投（下次命中 Branch A / A2 / D 幂等补发响应），**绝不**伪造 `granted=false`。
6. **既有 `ingest_job_completion` 行为保持不变**：`UNKNOWN` 作业直接上报终态仍返回 `TERMINAL_ACK_STALE_EPOCH_OR_LEASE` + `detail="unknown_job_requires_resume_handshake"`；终态结算写入的 `metrics_json` 仅来自上报 `JobCompletionReport.metrics_json`，不残留 `_last_resume`。

## Alternatives

- **依赖 `pull_subscribe` 的 `config` 自动更新存量 consumer**：否决——`nats-py==2.17.0` 源码在 durable 存在时直接跳过 `add_consumer`，生产既有 `v2-cp-log-funnel` 将永远收不到 `resume_request`；改为显式 `consumer_info` 比对 + `add_consumer` 原地更新。
- **换新 durable consumer 名称而非原地升级**：否决——会重置已有水位与未确认积压语义、遗留旧 consumer；`filter_subjects` 原地更新在 NATS 2.15.3 实测成功且保留 `deliver_policy` / `opt_start_seq` / `replay_policy` 等不可变字段。
- **用 `_lock_or_create_job_state` 懒建 stream state**：否决——会为未知作业自动插入脏行，破坏 `stream_state_missing` 的确定性拒绝契约，且掩盖状态缺失事故。
- **新增 `resume_request_id` 列 / 迁移记录幂等键**：否决——本单元硬约束零 DB migration；`job.status_reason`（`Text`）恢复标记 + `metrics_json._last_resume`（JSONB 保留键，终态结算覆盖）足以覆盖丢回包与二次超时窗口。
- **仅依赖 `job.status_reason` 恢复标记、不落 `_last_resume` 账本**：否决——独立复核 `R1` 实证 `reconciler` 在首次授权回包丢失 >300s 后会再次把 `RUNNING(e2)` 翻为 `UNKNOWN(e2)` 并覆写 `status_reason = "lease_expired"`，仅靠标记会丢失幂等身份；`_last_resume` 在 JSONB 中跨二次超时保留至终态结算。
- **为“新 request_id 携带旧 epoch”放宽防脑裂围栏**：否决——不同 `request_id` 的旧/不匹配代次仍可能是真实 `#4253` 双 worker 脑裂；v1.1 通过要求客户端复用稳定 `request_id` 与账本绑定 `(request_id, from_epoch, granted_epoch)` 识别同一次恢复重试，不同 `request_id` 一律严格 `stale_execution_epoch`（零放宽）。
- **A2 直接把账本 `from_epoch` 更新为 `state_epoch`**：否决——契约要求 A2 保留 `from_epoch = current_epoch`，这样 `e3` 回包再次丢失后同一 `(request_id, current_epoch=e1)` 重投仍能命中 Branch A 幂等返回 `granted_execution_epoch=3`；若改写 `from_epoch` 会丢失原始恢复请求身份。
- **升代次时保持 `collector_health_seq` 单调而非归零**：否决——`ingest_collector_health` 只在 `epoch > state.execution_epoch` 时归零；resume 预先写入新 `execution_epoch` 后，若保留旧代次高水位，Agent 重连后从低 `stream_seq` 起算的新代次健康报告会被误拒 `stale_stream_seq`。归零与 `ingest_launch_receipt` 同口径；旧代次事件仍被 `_is_stale_epoch_or_lease` 的 `stale_epoch` 硬拦截，不会跨代次污染。
- **健康 `RUNNING` / `PENDING` 重连也递增 `execution_epoch`**：否决——会无谓轮换代次围栏并使在途旧代次日志/健康事件失效；探活只需续租。
- **NATS 响应发布失败时返回 `granted=false`**：否决——瞬态发布故障下伪造确定性拒绝会诱导 Unit 3 走有界 5A 解除误杀健康作业；上抛触发 JetStream 重投，利用幂等分支补发。
- **响应使用固定 `msg_id`**：否决——首次发布成功但 ACK 丢失时，2 分钟去重窗会吞掉重投补发；与 `_publish_job_completion_ack` 一致采用唯一 `msg_id`。

## Verification

- 第 2 轮（契约 v1.1 增量，2027-01-02，隔离 PG testcontainers，本 worktree 实跑）：
  - `./scripts/project_python.sh scripts/run_pytest.py -q backend/tests/test_v2_job_resume_handshake_4749.py`：24 passed（新增 4 例：`test_resume_lost_response_same_request_id_retry_replays_via_ledger`、`test_resume_double_timeout_same_request_id_restores_next_epoch_a2`、`test_resume_different_request_id_old_epoch_strictly_rejected_after_recovery_and_unknown`、`test_resume_terminal_completion_clears_last_resume_ledger`）。
  - `./scripts/project_python.sh scripts/run_pytest.py -q backend/tests/test_v2_job_resume_handshake_4749.py backend/tests/test_log_funnel_v2.py backend/tests/test_abort_v2.py backend/tests/test_v2_lease_renewal_and_status.py tests/test_lock_order_collection_total_order.py`：**86 passed, 4 warnings in 65.97s**。
  - 可逆变异自证（均已恢复并 `grep MUTATION-CHECK` 零残留）：
    - 临时令 `_last_resume_matches` 恒返回 `False`（去掉账本匹配）：`test_resume_lost_response_same_request_id_retry_replays_via_ledger` / `test_resume_double_timeout_same_request_id_restores_next_epoch_a2` / `test_resume_terminal_completion_clears_last_resume_ledger` **3 failed**；恢复后全绿。
    - 临时在 A2 分支条件前加 `False and (...)`（去掉 A2 分支）：`test_resume_double_timeout_same_request_id_restores_next_epoch_a2` / `test_resume_terminal_completion_clears_last_resume_ledger` **2 failed**；恢复后全绿。
  - 门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick` → **19/19 gates 通过**；`tools/dev/check_sync_db_ratchet.py` → 77/77；`tools/dev/check_inner_imports.py` → 602/602；`ruff check` → All checks passed。
  - pending：第 2 轮 PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。
- 第 1 轮（初版，2027-01-01，历史记录）：
  - `./scripts/run_pytest.sh -q backend/tests/test_v2_job_resume_handshake_4749.py`：20 passed（首轮 1 failed 为测试断言 marker 多写了一个 `e`，与方案公式 `e<old>-><new>` 对齐后全绿）。
  - `./scripts/run_pytest.sh -q backend/tests/test_v2_job_resume_handshake_4749.py backend/tests/test_log_funnel_v2.py backend/tests/test_abort_v2.py backend/tests/test_v2_lease_renewal_and_status.py tests/test_lock_order_collection_total_order.py`：82 passed, 4 warnings in 66.50s。
  - 可逆变异自证：临时将 Branch A 条件改为 `if False and (...)` → 2 failed；临时删除 `_consume_loop` 中 `await _ensure_durable_consumer_filter_subjects(...)` 调用 → 1 failed；恢复后均全绿。
  - `.venv/bin/python scripts/run_gates.py check:quick`：19/19 gates 通过（首轮 `knip` 因主检出 `frontend/node_modules` 缺 `openapi-typescript` 失败，按 worktree 初始化约定在本 worktree 执行 `npm --prefix frontend ci --prefer-offline --no-audit --no-fund` 后重跑全绿；未改任何 tracked 前端文件）。
  - 真实 NATS 2.15.3 + `nats-py 2.17.0` 临时容器实测（已清理）：旧 5 主题 durable 经 `consumer_info` + `dataclasses.replace` + `add_consumer` 原地更新成功；不带该步骤的 `pull_subscribe` 确认不会更新旧 consumer。
  - 第 1 轮 PR CI：required checks 全绿；`pr-agent-tests` 首轮因无关 Go `TestCustom4CInterleave4CTickAnd5BDrain` 偶发失败，原样重跑后通过；`pr-backend-tests-informational` 通过。

## Revisit

- `_last_resume` 仅在终态结算前的 `V2JobStreamState.metrics_json` 保留（`ingest_job_completion` 以 `report.metrics_json` 覆盖，含空值置 `None`）；终态前若有其他消费方读取运行期 `metrics_json`，必须忽略保留键 `_last_resume`。若未来需要跨终态或长窗口的请求级幂等审计，应评估专用列/表。
- Branch A 在仅恢复标记命中时会回填 `_last_resume`（覆盖升级前已恢复的在途作业）；若后续移除或重命名 `job.status_reason` 标记格式，需同步复核该回填分支与 A/A2 匹配条件。
- `_last_resume` 为单槽账本：同一作业若发生新一轮 `UNKNOWN` 恢复（新的 `current_epoch`），新授权会覆盖旧账本；旧 `request_id` / 旧 `from_epoch` 的重试仍会被 Branch B 严格拒绝 `stale_execution_epoch`，这是防脑裂围栏的预期行为，不得放宽。
- `collector_health_seq = 0` 依赖 `ingest_collector_health` 既有代次校验语义；若健康报告协议改为序号全局不复位或增加字段，需复核此处的重置条件。
- durable consumer 热升级假设当前 NATS server 允许原地修改 `filter_subjects`（已在 2.15.3 验证）；若生产升级后策略拒绝或权限受限，consumer 会持续记录 `v2_log_funnel_consumer_filter_subjects_update_failed` 并退避重试，需纳入运维告警观察。
- 多控制面副本并发读改写同一 consumer 时，若部署版本携带的目标主题集合不一致，以最后写入者为准；正常滚动窗口内两份版本均包含旧 5 主题 + 新主题，收敛安全。
- `DEFAULT_LEASE_TTL_SECONDS` 直接引用 `backend/services/v2_lease_renewer.py` 常量（当前 300s）；若 Unit 1 后续将其参数化或调整，resume 续租时长随之变化，需同步复核测试断言。
- `granted=false` 的 `reject_reason` 集合是与 Unit 3 锁定的跨端契约；任何新增拒绝原因必须双端同步更新并在契约中登记。
