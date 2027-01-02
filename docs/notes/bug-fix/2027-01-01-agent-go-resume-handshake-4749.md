# Go Agent 侧 JobResumeRequest/Response 触发与恢复闭环（#4749 Unit 3）

Status: implemented
Class: bug-fix

## Decision

按 `#4749` 的方案及第 1/2 轮独立复核后的**跨单元契约修订 v1.2** 落实 Unit 3，仅修改 Go Agent 侧（零 Protobuf / backend / DB migration / 新环境变量；Unit 2 零改动）：

1. **活跃作业只读快照与立即 KV 刷新（`agent-go/internal/engine/engine.go`）**：
   - 新增 `ActiveJobIDs()`（升序返回当前 `activeJobs` ID）、`RefreshJobProgressKV(ctx, jobID)` 与 `RefreshAllProgressKV(ctx)`；刷新沿用 `PutJobProgress` 的 KV-only 语义并保留 `UNSPECIFIED` / 隔离 `4C` 阶段的跳过规则，不写 `STP_EVENTS`。
   - `HandleResumeResponse` 在 `granted=true` 且 `granted_execution_epoch > handle.currentEpoch()` 推进代次后，通过受 `m.mainRootCtx` 约束的异步 goroutine（计入 `m.wg`）立即刷新该作业 `KV_job_progress`。代次推进与 `activeJobs` 成员关系统一在 `m.mu` 下同步，保证终态落盘瞬间的 `latestEpoch` 复核不会丢失晚到授权。
   - 围栏红线保持不变：`lease_fencing_token == 0` 或与 `handle.leaseFencingToken` 不匹配的响应在代次推进与 waiter 投递之前返回 `ErrStaleFencing`。
2. **有界单飞 `ResumeActiveJob` / `ResumeActiveJobs` 与 R1 修复（`engine.go`）**：
   - 单飞状态用 `Manager` 级互斥 map `resumeInFlight[jobID]`（因严格文件白名单不含定义 `activeJobHandle` 的 `lanes.go`，未给 handle 加字段）；同一作业并发触发时仅一个握手运行，其余立即返回 `ErrResumeInFlight`、不叠加发送 `JobResumeRequest`。
   - **R1 修复**：`HandleResumeResponse` 对 `granted=false` 只投递给精确匹配的 `handle.resumeWait[request_id]`；无匹配 waiter 的迟到/旧请求拒绝一律安全忽略并经 `OnError` 记录日志，**绝不**在 `HandleResumeResponse` 内解除作业；`granted=true` 仍允许无 waiter 单调推进代次。
   - **R2 修复（请求身份）**：`Manager` 维护 per `(jobID, from_epoch)` 稳定 `request_id` 账本（`stableResumeRequestID`，含随机 nonce；同一代次内全部 `attempt=1..N` 及后续多轮 `OnReconnect` 波次复用同一 `request_id`，仅 `handle.currentEpoch()` 实际推进后下一代次分配新 ID）；`RequestResume`/`requestResumeAtEpoch` 每次发布使用唯一 `Nats-Msg-Id`（`resume:<requestID>:a<attempt>:<pubNonce>:<seq>`），避免 JetStream 2 分钟去重窗吞掉丢回包后的重试。
   - 默认 `maxAttempts=3`、`attemptTimeout=10s`、`initialBackoff=2s`（指数翻倍）；`RequestResume` 以 100ms ticker 检测作业自然结束，全过程响应 `ctx.Done()`。退避结束准备下一 attempt 前先检查 `handle.currentEpoch() > sentEpoch`：若退避期间迟到 `granted=true` 已推进代次，直接返回成功响应、不再发多余请求。
   - 明确拒绝绑定作用代次：`ResumeActiveJob` 收到匹配 `request_id` 的 `granted=false` 后先二次核验 `handle.currentEpoch() == sentEpoch`；若已推进到更新代次则忽略旧代次拒绝并返回成功；仅当同代次时调用 `applyResumeRejectedAbort`（`handle.applyAbort(force=true, skipDisarm=false, disarmTimeoutSeconds=30, operator="system:resume_rejected", reason="resume_rejected:"+reject_reason)`），取消 Stage 4、跳过 5B、执行有界 `<=30s` Stage 5A disarm 防 `#4746` 孤儿进程。同一 handle 稳定 `request_id` 下的 `stale_execution_epoch` 表示真实 `#4253` 脑裂，允许解除。
   - 瞬态发布失败 / 单次等待超时 / `ctx.Done()` 绝不触发解除；本轮耗尽预算后仅经 `OnError` 打日志，等待下次重连或终态 ACK 触发。
3. **Outbox 保留 `UNKNOWN` 终态、原子升代次与 R3 启动即去重（`agent-go/internal/outbox/store.go`）**：
   - 保持 `IsTerminalAckStatus` 与 `ApplyAck` 契约不变；新增 `AckRequiresResumeHandshake(ack)`，仅识别 `TERMINAL_ACK_STALE_EPOCH_OR_LEASE` + `TrimSpace(detail) ∈ {"unknown_job_requires_resume_handshake", "lease_expired"}`。
   - 新增 `Get(completionID)`（`proto.Clone` 深拷贝）、`PromoteEpoch(...)` 与 **v1.2/R4-A** `PromoteByJobFence(jobID, leaseToken, newEpoch)`（两者共用 `promoteEpochLocked` 崩溃安全逻辑：生成 `comp-<job>-e<newEpoch>-l<token>`、重算 `TerminalPayloadDigest`，先 `writeAtomicFile` + `syncDir` 落新 `.pb`，再删旧 `.pb` + `syncDir` 并原子替换 `s.entries`；`PromoteByJobFence` 选择 `(job_id, lease_fencing_token)` 匹配且 `execution_epoch < newEpoch` 的最高代次条目原子提升）。
   - **R3 修复**：`outbox.Open(dir)` 加载全部 `*.pb` 后立即调用 `dedupeSupersededCrashLeftovers()`：按 `(job_id, lease_fencing_token)` 分组仅保留最高 `execution_epoch`，删除严格低代次遗留 `.pb` + `syncDir` 并从 `s.entries` 移除，`Pending()` 不重复重投低代次报告。
4. **NATS `OnReconnect` 非阻塞恢复与 Outbox Resume 协调器（`agent-go/cmd/stp-agent/main.go`）**：
   - `reconnectCh := make(chan struct{}, 1)`；`makeReconnectCallback` 仅记录脱敏 URL 并 `signalReconnect` 非阻塞发送；`runCtx`+`wg` 协程内 `runReconnectRecoveryLoop` 依次 `RefreshAllProgressKV(runCtx)` → `obDisp.Notify()` → 有界 `ResumeActiveJobs(runCtx, 0, 0, 0)`。
   - `outboxResumeCoordinator`（per `(job_id, completion_id)` 单飞 + `pending map[request_id]chan *JobResumeResponse`，计入共享 `wg`）：`JobCompletionAck` 命中 `AckRequiresResumeHandshake` / `InterceptStaleEpochAck` 时不调 `ApplyAck`、按围栏匹配 `Get` 后 `Trigger`；`JobResumeResponse` 先交 `engMgr.HandleResumeResponse`，仅 `errors.Is(err, engine.ErrJobNotActive)` 时转交 `coordinator.HandleResponse`。
   - **R2 修复（outbox 请求身份与拒绝分级）**：无活跃交接时使用确定性稳定 `request_id` `outbox-resume-<completion_id>-e<epoch>-l<lease_token>`；每次发布 `Nats-Msg-Id` 唯一（`resume:<requestID>:a<attempt>:<bootNonce>:<seq>`）。`isDefinitiveOutboxRejectReason` 仅对 Class 1（`job_already_terminal:*` 前缀或 `job_not_found`/`stream_state_missing`/`lease_missing`/`lease_owned_by_other`/`lease_fencing_token_mismatch`/`stream_lease_token_mismatch`/`host_mismatch`/`device_serial_mismatch`）清理死条目；`stale_execution_epoch`/未知原因保留磁盘报告。
5. **R4 活跃恢复 → Outbox 生命周期交接闭环（v1.2，纯 Unit 3）**：
   - **R4-A 晚到授权承接**：`HandleResponse(resp)` 优先投递匹配的 `pending[requestID]` waiter；无匹配 waiter 且 `granted=true`（`job_id>0 && lease_fencing_token>0 && granted_execution_epoch>0`）时调用 `store.PromoteByJobFence(jobID, leaseToken, grantedEpoch)`；`changed=true` 时 `ClearHandoff(oldCompletionID)` + 日志 + `disp.Notify()`；无 waiter 且 `granted=false` 仅记日志忽略，绝不删盘。
   - **R4-B 无竞态交接**：`ManagerConfig` 新增可选钩子 `OnPrepareTerminalResumeHandoff(report, activeResumeRequestID)`、`OnCancelTerminalResumeHandoff(completionID)`、`OnFinalizeTerminalResumeHandoff(report, activeResumeRequestID, promotedEpoch)`。`runJob` 终态落盘严格按序：读取 `finalEpoch` 与 `activeResumeRequestID` → 有 `R_active` 时先在 enqueue **之前** `OnPrepare` 登记（防 `EnqueueAndNotify` 唤醒 `obDisp` 抢跑）→ `enqErr := enqueueTerminalReportWithRetry` → `enqErr != nil` 时 `OnCancel` → 落盘成功时在 `m.mu` 下复核 `latestEpoch := handle.currentEpoch()`，再释放 `activeJobs`/`bySerial`/`resumeRequests`，锁外调用 `OnFinalize`。`latestEpoch > finalEpoch` 时协调器立即 `PromoteEpoch` + `ClearHandoff` + `Notify`（即使 `activeReqID` 为空也不漏升代次）；否则 `activeReqID != ""` 时以继承的 `R_active` 触发单飞协调器（命中 Unit 2 Branch A/A2）。
   - **交接身份继承与拦截**：协调器维护 `handoffs map[completionID]outboxResumeHandoff{requestID, jobID, epoch, leaseToken}`；`RegisterHandoff` / `ClearHandoff`；`run` 选择 `request_id` 时优先使用字段匹配的 `handoffs[completionID].requestID`，无活跃交接才回退确定性 `outbox-resume-...`。`InterceptStaleEpochAck(ack)` 仅当 `TERMINAL_ACK_STALE_EPOCH_OR_LEASE + TrimSpace(detail)=="stale_epoch"` 且 `completion_id` 存在精确 `(jobID, epoch, leaseToken)` 匹配的 handoff 时返回 `true`；handler ACK 分支命中时保留报告并 `Trigger`，无交接的普通 `stale_epoch` ACK 仍走既有 `ApplyAck` 清理；普通 ACK 成功结算后也清理残留 handoff。
   - **收敛出口（防无限滞留）**：`run` 收到 `granted=true` → `PromoteEpoch` + `ClearHandoff` + `Notify`；Class 1 拒绝 → `ClearHandoff` + `ApplyAck` 安全删死条目；`stale_execution_epoch`（连继承的 `R_active` 也被拒，真实他方脑裂）→ `ClearHandoff` + WARN、本步不删盘，交由下一轮普通 `stale_epoch` ACK 权威收敛；未知拒绝原因 → WARN 保留 handoff 与磁盘；瞬态失败/超时/shutdown → 保留 handoff 与磁盘报告；`stale_epoch` 拦截要求精确围栏匹配。
   - **装配**：`RunWithOptions` 在构造 engine 之前创建 `runCtx`/`wg`/`resumeCoord`，并通过 `ManagerConfig` 三钩子接入 `RegisterHandoff`/`ClearHandoff`/`FinalizeTerminalHandoff`；`buildCommandHandler` 仍以 variadic `commandHandlerOption` 保持既有 9 参数测试调用点零修改。
   - **已知边界**：交接态与内存 nonce 只面向活体进程内活跃→outbox 窗口；若进程在未获响应时先写完 `e1` 报告又整进程崩溃重启，新进程已失去原内存 nonce，属重启后正常防脑裂围栏边界（不放宽控制面旧代次拒绝规则）。

6. **R4-C 终态交接准入互斥门禁（第 3 轮复核收口，纯 `engine.go`）**：
   - `Manager` 新增 `terminalHandoff map[int64]bool`，并将 `resumeRequests` 与 `terminalHandoff` 统一置于 `m.mu` 保护（移除独立 `resumeReqMu`，锁序仅 `m.mu`，无反向加锁）。
   - `runJob` 进入终态交接/落盘入口前，在**同一次 `m.mu` 临界区**原子完成：置 `terminalHandoff[jobID] = true`（永久关停该作业后续活跃恢复准入）、读取 `finalEpoch := handle.currentEpoch()`、读取 `activeResumeRequestID := activeResumeRequestIDLocked(jobID, finalEpoch)`；解锁后才 `stopKeepalive()`、构造 `report`、有 `R_active` 时 `OnPrepareTerminalResumeHandoff`、执行 `enqueueTerminalReportWithRetry`。
   - 落盘结束（成功或耗尽失败）后在同一 `m.mu` 临界区复核 `latestEpoch := handle.currentEpoch()`、`recordHighWaterLocked(jobID, latestEpoch)`，并清理 `activeJobs` / `bySerial` / `terminalHandoff` / `resumeRequests`（成功/失败均无 map 泄漏）；锁外再按结果调用 `OnCancel` 或 `OnFinalize`。
   - `ResumeActiveJob` 入口与每一 attempt 的准入检查在同一 `m.mu` 临界区完成：校验 `activeJobs[jobID]` 身份、`!terminalHandoff[jobID]`、`handle.snapshotAbort() == nil`，读取 `sentEpoch` 并在释放 `m.mu` 前调用 `stableResumeRequestIDLocked(jobID, sentEpoch)` 分配/复用 `R_active`；任一条件不满足直接返回 `ErrJobNotActive`，不写 `resumeRequests`、不发布。对称不变式：若 `ResumeActiveJob` 先拿到 `m.mu`，其 `R_active` 必被 `runJob` 后续交接快照读到并在落盘前 `OnPrepare`；若 `runJob` 先拿到 `m.mu`，`terminalHandoff` 门禁必拦下并发 `ResumeActiveJob`（同时封闭主窗口与相邻子窗口 `(a)/(b)`）。
   - `RequestResume` 公开入口在 `m.mu` 下检查 `terminalHandoff`，并在 `requestResumeAtEpoch(..., checkHandoff=true)` 发布前再次检查；`HandleResumeResponse` 行为不变，落盘期间 `activeJobs` 仍保留，已发出的 `R_active` 晚到 `granted=true(e2)` 仍正常推进代次并被 `latestEpoch` 复核捕获。
   - 顺手对齐 `agent-go/cmd/stp-agent/main.go`：`outboxResumeCoordinator.run` 在 `PromoteEpoch` 成功但返回 `promoted == nil`（条目已被并发路径提升/结算）时显式判空、记录清晰日志并 `ClearHandoff` + `Notify`（与 `FinalizeTerminalHandoff` 一致）。

## Alternatives

- **在 `activeJobHandle` 内加 `resumeInFlight` / `resumeReqEpoch` / `resumeReqID` 字段或方法**：白名单不含定义 `activeJobHandle` 的 `lanes.go`；采用 `Manager` 级互斥 map（`resumeInFlight` 与 `resumeRequests`）实现等价语义，作业完成时清理账本。
- **每次恢复尝试生成新 `request_id`**：否决（第 1 轮 U3-R2 / U2-R1）——Unit 2 仅对同 `request_id` 的 e1→e2 重投幂等；首次授权回包丢失后新 ID 重试会被拒为 `stale_execution_epoch`，导致误解除或误删 outbox。改为稳定业务 `request_id` + 每次发布唯一 `Nats-Msg-Id`。
- **`HandleResumeResponse` 对无 waiter/迟到的 `granted=false` 也直接解除**：否决（第 1 轮 U3-R1）——旧 e1 请求 NAK 延迟重投后的拒绝会解除已成功恢复的健康 e2 作业；现在只投递给精确 waiter，拒绝判定绑定 `sentEpoch == currentEpoch`。
- **outbox 协调器收到 `stale_execution_epoch` 也 `ApplyAck` 删盘**：否决（第 1 轮 U3-R2）——磁盘删除是单向门，任何歧义拒绝都不得触发；仅 Class 1 确定不可恢复原因删盘，Class 2/未知原因保留并记录 WARN。
- **作业自然完成即丢弃未决 `R_active`、依赖 outbox 新确定性 ID 重试**：否决（第 2 轮 U3-R4）——Unit 2 已提交 `e1→e2` 时新 ID 被拒 `stale_execution_epoch`，且 `stale_epoch` ACK 会误删未结算 e1 报告；改为无竞态 handoff 继承 `R_active` + `stale_epoch` ACK 精准拦截 + 晚到 `granted=true` 按 `(job_id, lease_token)` 自动升代次。
- **在协调器内对交接期 `stale_epoch` ACK 直接删盘，或修改 Unit 2 放宽旧代次接受**：否决（v1.2 明确不改 Unit 2）——前者是单向门误删风险，后者破坏 `#4253` 防脑裂围栏；只做 Unit 3 侧承接与收敛。
- **把 resume 握手挂在固定周期轮询上**：否决——控制面恢复时间不可预测且会给健康作业叠加无谓流量；改为 NATS `OnReconnect` 事件驱动 + 终态 ACK 驱动，并用单飞与有界预算防风暴。
- **收到 `unknown_job_requires_resume_handshake` / `lease_expired` 就先删 outbox 或直接标失败**：否决——会丢失权威终态报告；必须保留磁盘条目并经握手升级代次后重投。
- **`PromoteEpoch` 先删旧文件再写新文件，或 `Open` 不做崩溃遗留去重**：否决——前者的崩溃窗口会丢终态；后者会让 `Pending()` 在重启后重复重投低代次报告；现在先写新 `.pb` + `syncDir` 再删旧 `.pb` + `syncDir`，且 `Open` 启动即按 `(job_id, lease_fencing_token)` 去重保高代次。
- **在 `OnReconnect` 回调内直接调用 `RefreshAllProgressKV` / `ResumeActiveJobs`**：否决——会阻塞 NATS 客户端回调线程；只做缓冲 1 的非阻塞信号，恢复逻辑在 `runCtx` 协程内执行。

- **只在 `ResumeActiveJob` 检查 `activeJobs` 后在锁外分配 `R_active`，或 `runJob` 删除 `activeJobs` 时盲删 `resumeRequests`**：否决（第 3 轮 U3-R4-C）——`stopKeepalive` 与磁盘 fsync/重试窗口内并发 `ResumeActiveJob` 可新分配并发布 `R_active`，随后被盲删而不进 handoff，导致 `stale_epoch` ACK 删除唯一终态报告；改为 `terminalHandoff` + `resumeRequests` 统一受 `m.mu` 保护的原子准入门禁与交接快照。

## Verification

- 新增/更新测试：
  - `agent-go/internal/outbox/outbox_test.go`：`AckRequiresResumeHandshake` 正反例表；`Get` 深拷贝；`PromoteEpoch(e1→e2)` 崩溃安全/重启恢复/围栏；R3 `TestStoreOpenDeduplicatesCrashLeftoverHighEpoch`、`TestStoreOpenDedupePreservesDifferentJobsAndLeaseTokens`；**R4-A** `TestStorePromoteByJobFence`（按 `(job_id, lease_token)` 选最高低代次原子提升、重算 digest、删旧写新、无匹配 no-op、其他 job/token 不受影响）。
  - `agent-go/internal/engine/resume_handshake_test.go`：既有重连授权/有界 5A/瞬态不误杀/单飞/零 token/R1 迟到旧拒/退避迟到授权/R2 稳定 ID 与丢回包幂等重放；**R4-B** `TestTerminalResumeHandoffHooksLifecycle` 三子测试：`prepare_before_enqueue_and_finalize_after_release`（校验 `prepare → enqueue → finalize` 顺序、`activeJobs` 在 finalize 前释放、`activeReqID` 透传）、`cancel_hook_when_enqueue_exhausted`（落盘失败耗尽调 `cancel` 且不调 `finalize`）、`enqueue_epoch_race_finalize_promotes_immediately`（enqueue 期间 `HandleResumeResponse(granted=e2)` 推进代次，`finalize` 收到 `promotedEpoch=2`）。
  - `agent-go/cmd/stp-agent/resume_recovery_test.go`：既有嵌入式 NATS 端到端/R2 丢回包/拒绝分级/重连矩阵；**R4** 全链 `TestR4ActiveToOutboxHandoffLostGrantStaleAckFullChain`（真实 Manager+Store+Dispatcher+handler+严格 Unit 2 模拟对端：活跃 `R_active(e1)` 提交 `e2` 但回包丢失 → 作业自然完成落盘 e1 → `stale_epoch` ACK 不删盘 → handoff 继承 `R_active` 命中 Branch A 拿 `granted=true(e2)` → `PromoteEpoch(e1→e2)` → 重投 e2 获 `ACCEPTED` → `outbox.Len()==0`、对端 `completedEpoch=2`、全部 resume 请求同 `R_active` 且 `Nats-Msg-Id` 唯一）；`TestR4LateGrantAfterActiveJobCompletedPromotesByJobFence`（natural completion 后晚到 `granted=true(e2)` 经 handler 无 pending waiter 直接 `PromoteByJobFence` + `Notify` 重投并 `ACCEPTED` 清空）；`TestR4EnqueueEpochRaceFinalizePromotesPersistedE1ToE2`（真实 store：enqueue 期间晚到 `granted=true(e2)`，`OnFinalize` 立即将落盘 `e1` 升至 `e2` 并清理 handoff）；`TestOutboxResumeHandoffStaleExecutionEpochClearsHandoffAndConverges`（继承 `R_active` 被拒 `stale_execution_epoch` → 清 handoff、保留磁盘、下一普通 `stale_epoch` ACK 收敛清空、仅 1 次请求不死循环）；`TestInterceptStaleEpochAckExactFence`（状态/`detail`/job/epoch/token/completion_id/清除后全负例）；`TestOrdinaryStaleEpochAckWithoutHandoffStillCleans`。
  - **R4-C 回归**：`agent-go/internal/engine/resume_handshake_test.go` `TestR4CResumeBlockedDuringTerminalEnqueueAdmissionGate`（作业进入 `enqueueTerminalReportWithRetry` 阻塞期且 `activeReqID==""` 时并发 `ResumeActiveJob` 立即返回 `ErrJobNotActive`，0 次请求发布、0 条 `resumeRequests` 分配/残留，报告 epoch=1 正常结算，`terminalHandoff`/`resumeRequests` 清理无泄漏）；既有 `TestTerminalResumeHandoffHooksLifecycle` 增补断言：OnPrepare 执行时 `terminalHandoff` 已关闭且 `activeResumeRequestIDLocked` 等于已发 `R_active`（先发后交接对称路径无误拦）、正常完成与落盘耗尽失败后 `terminalHandoff`/`resumeRequests`/`activeJobs` 均清理。`agent-go/cmd/stp-agent/resume_recovery_test.go` `TestR4CResumeDuringTerminalEnqueueBlockedAndReportSettles`（真实 Manager+Store+Dispatcher+handler+Unit 2 模拟对端：落盘阻塞期并发 `ResumeActiveJob` 被门禁拒绝、0 条 `JobResumeRequest`、e1 报告获 `TERMINAL_ACK_ACCEPTED(e1)`、`outbox.Len()==0`、`staleAcks==0`）。
- 已执行的命令与结果：
  - `cd agent-go && go vet ./... && go test -race -count=1 ./...`：全部 16 个 Go 包通过（含既有 `engine_test.go` / `u3_guards_test.go` / `main_test.go` 零修改零回归）；新增 handoff 测试 `-count=3 -race` 稳定通过。
  - 可逆变异自证（R4-C）：临时去掉 `ResumeActiveJob` 入口与 attempt 准入中的 `m.terminalHandoff[jobID]` 检查 → `TestR4CResumeBlockedDuringTerminalEnqueueAdmissionGate` 与 `TestR4CResumeDuringTerminalEnqueueBlockedAndReportSettles` 均变红（`ResumeActiveJob` 返回 `context deadline exceeded` 而非 `ErrJobNotActive`）；恢复后重新全绿。
  - 可逆变异自证（第 3 轮 R4）：临时令 `InterceptStaleEpochAck` 恒 `false` → `TestR4ActiveToOutboxHandoffLostGrantStaleAckFullChain`（stale ACK 直接删盘超时）与 `TestInterceptStaleEpochAckExactFence` 变红；临时令 `requestIDFor` 恒 `false`（取消 `R_active` 继承）→ `TestOutboxResumeHandoffStaleExecutionEpochClearsHandoffAndConverges`（request_id 变确定性 ID）与全链测试（对端拒 `stale_execution_epoch` 超时）变红；临时令 `PromoteByJobFence` 直接返回空 → `TestR4LateGrantAfterActiveJobCompletedPromotesByJobFence` 与 `TestStorePromoteByJobFence` 变红；全部恢复后重新全绿。
  - 之前轮次变异证据保留：R1 无 waiter 解除恢复 → 迟到旧拒测试红；稳定 ID 每次换新 → 丢回包测试红；绕过拒绝分级对 `stale_execution_epoch` 删盘 → 保留测试红；跳过 `Open` 去重 → R3 测试红。
  - 仓库快速门禁（R4-C 返修重跑）：`./scripts/project_python.sh scripts/run_gates.py check:quick` 仍在 `tool-manifest` 步失败——`custom_freeze_recovery` / `custom_layer_leak_monitor` / `custom_memleak_monitor` 族树缺少入口文件；实测为共享工作树中来自另一并行分支会话的 ignored 残留目录 `backend/agent/scripts/custom_*/__pycache__`（`git status --ignored` 确认，本 PR 未触碰 `backend/`）。失败前的 schema/env-inventory/ruff/eslint/tsc/knip/compileall/layering/orphan-models/gov-surface/ai-work/god-files/inner-imports/tool-contract-fixture 通过；失败后的 `transitions`、`proto-drift`、`sync-db-ratchet`、`openapi-drift` 独立运行通过。未将该失败报为通过。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- 本单元只完成 Agent 侧闭环；端到端依赖 Unit 2 的控制面 `JobResumeRequest` 消费/`JobResumeResponse` 发布（v1.2 明确 Unit 2 零改动，保持其已通过复核结论）与 Unit 1 的 NATS-First 续租复活，最终需在三单元合入后由 `#4740`（`#4525` Phase 2）多机数字孪生混沌用例（控制面 `SIGSTOP` 6 分钟 + 重启）验收。
- **交接边界**：`handoffs` 与引擎稳定 `request_id` 账本均为进程内内存状态；若进程在未获响应时先写完 `e1` 报告又整进程崩溃重启，新进程失去原内存 nonce，重启后旧代次报告只能走控制面正常 `stale_epoch` ACK 清理（正常防脑裂围栏边界，不放宽接受旧代次）。
- `OnReconnect` 目前仅以 `makeReconnectCallback` / `signalReconnect` 与 `runReconnectRecoveryLoop` 单测覆盖合并去重与停机回收，尚未在自动化测试中真实断开/重启 NATS broker 触发客户端重连事件；后续可结合隔离 NATS 故障注入补一条集成用例。
- 协调器对 `stale_execution_epoch`（交接内）清 handoff 保留磁盘或未知原因保留 handoff 后，交由 outbox dispatcher 重投与控制面正常 `JobCompletionAck` 链路收敛；若控制面长期不再回 ACK，仍依赖重连/重启后重投恢复。
- 源码可双向 revert，但运行时包含**单向门副作用**：已执行的 Stage 5A 解除会提前终止真机测试且不可由 revert 恢复，已通过协调器 `ApplyAck` 删除的磁盘 outbox 报告亦无法由 revert 找回；当前已通过 waiter+代次绑定、稳定 `request_id`、Class 1 拒绝分级、`Open` 去重与活跃→outbox 交接闭环封闭误触发/误删边界。
- 若后续放宽文件边界允许修改 `lanes.go`，可将单飞状态与稳定 `request_id` 账本收回 `activeJobHandle` 内部以减少 `Manager` 级 map 清理责任。
