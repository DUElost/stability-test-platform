# Go Agent 侧 JobResumeRequest/Response 触发与恢复闭环（#4749 Unit 3）

Status: implemented
Class: bug-fix

## Decision

按 `#4749` 的方案及第 1 轮独立复核后的**跨单元契约修订 v1.1** 落实 Unit 3，仅修改 Go Agent 侧（零 Protobuf / backend / DB migration / 新环境变量）：

1. **活跃作业只读快照与立即 KV 刷新（`agent-go/internal/engine/engine.go`）**：
   - 新增 `ActiveJobIDs()`（升序返回当前 `activeJobs` ID）、`RefreshJobProgressKV(ctx, jobID)` 与 `RefreshAllProgressKV(ctx)`；刷新沿用 `PutJobProgress` 的 KV-only 语义并保留 `UNSPECIFIED` / 隔离 `4C` 阶段的跳过规则，不写 `STP_EVENTS`。
   - `HandleResumeResponse` 在 `granted=true` 且 `granted_execution_epoch > handle.currentEpoch()` 推进代次后，通过受 `m.mainRootCtx` 约束的异步 goroutine（计入 `m.wg`）立即刷新该作业 `KV_job_progress`，逻辑单调推进恒安全。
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
   - 新增 `Get(completionID)`（`proto.Clone` 深拷贝）与 `PromoteEpoch(oldCompletionID, expectedJobID, expectedLeaseToken, newEpoch)`：校验 `(job_id, lease_fencing_token)` 围栏；`newEpoch <= stored.execution_epoch` 原样返回 `(clone, false, nil)`；`newEpoch > stored.execution_epoch` 时生成 `comp-<job>-e<newEpoch>-l<token>`、重算 `TerminalPayloadDigest`，先 `writeAtomicFile` + `syncDir` 落新 `.pb`，再删旧 `.pb` + `syncDir` 并原子替换 `s.entries`。
   - **R3 修复**：`outbox.Open(dir)` 加载全部 `*.pb` 后立即调用 `dedupeSupersededCrashLeftovers()`：按 `(job_id, lease_fencing_token)` 分组，仅保留 `execution_epoch` 最高条目，删除所有严格低代次的崩溃遗留 `.pb` 并 `syncDir`，同时从 `s.entries` 移除；确保 `PromoteEpoch` 写完 `e2` 后、删 `e1` 前崩溃重启时 `Open` 直接返回 `Len() == 1` 且磁盘仅剩 `e2`，`Pending()` 绝不重复重投 `e1`。
4. **NATS `OnReconnect` 非阻塞恢复与 Outbox Resume 协调器（`agent-go/cmd/stp-agent/main.go`）**：
   - `reconnectCh := make(chan struct{}, 1)`；`makeReconnectCallback` 仅记录脱敏 URL 并 `signalReconnect` 做非阻塞发送，绝不阻塞 NATS 回调线程。
   - `runCtx` 下的 `wg` 协程运行 `runReconnectRecoveryLoop`：收到合并后的信号后依次 `RefreshAllProgressKV(runCtx)` → `obDisp.Notify()` → 有界 `ResumeActiveJobs(runCtx, 0, 0, 0)`；`runCtx` 取消时干净退出。
   - 新增 `outboxResumeCoordinator`（`active map[jobID|completionID]` 单飞去重 + `pending map[request_id]chan *JobResumeResponse`，计入共享 `wg`）：`buildCommandHandler` 的 `JobCompletionAck` 分支遇到 `AckRequiresResumeHandshake` 时**不调用 `ApplyAck`**，按围栏匹配 `Get` 后 `Trigger(rep)`；其他 ACK 走既有 `ApplyAck`。`JobResumeResponse` 分支先调用 `engMgr.HandleResumeResponse`，仅当返回 `engine.ErrJobNotActive` 时交给 `coordinator.HandleResponse`。
   - **R2 修复（outbox 请求身份与拒绝分级）**：每条 outbox 条目使用确定性稳定 `request_id`：`outbox-resume-<completion_id>-e<epoch>-l<lease_token>`（跨重试、触发波次与进程重启一致）；每次发布 `Nats-Msg-Id` 唯一（`resume:<requestID>:a<attempt>:<bootNonce>:<seq>`）。
   - 收到围栏匹配的 `granted=true` → `PromoteEpoch` + `obDisp.Notify()`；收到 `granted=false` 时先二次核验 `store.Get(completion_id)` 仍存在且处于 `rep.execution_epoch`：仅当 `isDefinitiveOutboxRejectReason(reason)` 为 Class 1（`job_already_terminal:*` 前缀或 `job_not_found`/`stream_state_missing`/`lease_missing`/`lease_owned_by_other`/`lease_fencing_token_mismatch`/`stream_lease_token_mismatch`/`host_mismatch`/`device_serial_mismatch`）时按原 `completion_id` + 原围栏调用 `ApplyAck(TERMINAL_ACK_STALE_EPOCH_OR_LEASE)` 安全清理死条目；Class 2 `stale_execution_epoch` 或未知原因绝不在协调器内删盘，记录 WARN 保留磁盘条目交由 outbox 正常 `JobCompletionReport / JobCompletionAck` 终态链路权威收敛。
   - 瞬态失败/超时/shutdown 保留磁盘 outbox；`buildCommandHandler` 以 variadic `commandHandlerOption` 扩展以兼容既有 9 参数测试调用点（`main_test.go` / `u3_guards_test.go` 零修改）。

## Alternatives

- **在 `activeJobHandle` 内加 `resumeInFlight` / `resumeReqEpoch` / `resumeReqID` 字段或方法**：白名单不含定义 `activeJobHandle` 的 `lanes.go`；采用 `Manager` 级互斥 map（`resumeInFlight` 与 `resumeRequests`）实现等价语义，在作业完成时清理账本。
- **每次恢复尝试生成新 `request_id`**：否决（关联第 1 轮 U3-R2 / U2-R1）——Unit 2 仅对同 `request_id` 的 e1→e2 重投幂等；首次授权回包丢失后新 ID 重试会被拒为 `stale_execution_epoch`，导致误解除或误删 outbox。改为稳定业务 `request_id` + 每次发布唯一 `Nats-Msg-Id`。
- **`HandleResumeResponse` 对无 waiter/迟到的 `granted=false` 也直接解除**：否决（第 1 轮 U3-R1）——旧 e1 请求 NAK 延迟重投后的拒绝会解除已成功恢复的健康 e2 作业；现在只投递给精确 waiter，拒绝判定绑定 `sentEpoch == currentEpoch`。
- **outbox 协调器收到 `stale_execution_epoch` 也 `ApplyAck` 删盘**：否决（第 1 轮 U3-R2）——磁盘删除是单向门，任何歧义拒绝都不得触发；仅 Class 1 确定不可恢复原因删盘，Class 2/未知原因保留并记录 WARN。
- **把 resume 握手挂在固定周期轮询上**：否决——控制面恢复时间不可预测且会给健康作业叠加无谓流量；改为 NATS `OnReconnect` 事件驱动 + 终态 ACK 驱动，并用单飞与有界预算防风暴。
- **收到 `unknown_job_requires_resume_handshake` / `lease_expired` 就先删 outbox 或直接标失败**：否决——会丢失权威终态报告；必须保留磁盘条目并经握手升级代次后重投。
- **`PromoteEpoch` 先删旧文件再写新文件，或 `Open` 不做崩溃遗留去重**：否决——前者的崩溃窗口会丢终态；后者会让 `Pending()` 在重启后重复重投低代次报告；现在先写新 `.pb` + `syncDir` 再删旧 `.pb` + `syncDir`，且 `Open` 启动即按 `(job_id, lease_fencing_token)` 去重保高代次。
- **在 `OnReconnect` 回调内直接调用 `RefreshAllProgressKV` / `ResumeActiveJobs`**：否决——会阻塞 NATS 客户端回调线程；只做缓冲 1 的非阻塞信号，恢复逻辑在 `runCtx` 协程内执行。

## Verification

- 新增/更新测试：
  - `agent-go/internal/engine/resume_handshake_test.go`：重连授权恢复（`ResumeActiveJobs` → `epoch=2`、立即 KV 刷新为 `epoch=2`、终态报告携带 `epoch=2`、`ActiveJobIDs`/`RefreshAllProgressKV`）；明确拒收触发有界 Stage 5A disarm（含 hung 5A 120ms 上限收敛为 INCOMPLETE；均经真实 waiter 路径）；瞬态超时/发布失败/`ctx.Done()` 不误杀；单飞并发仅 1 个请求；零/错 token 围栏；**R1 反例** `TestLateOldEpochRejectionDoesNotAbortResumedE2Job`（e2 健康作业收到迟到旧请求拒绝不解除并正常完成 epoch=2）；`TestResumeActiveJobLateGrantDuringBackoffStopsRetries`（退避期间迟到授权推动代次后不再发请求）；`TestResumeActiveJobStableRequestIDAndUniqueMsgID`（同代次多 attempt/多波次复用 request_id、每次发布 Nats-Msg-Id 唯一、新代次换新 request_id）；**R2 对端模型** `TestResumeActiveJobLostGrantResponseIdempotentReplay`（attempt 1 提交后回包丢失，attempt 2 同 request_id 命中分支 A 升 e2 不解除）。
  - `agent-go/internal/outbox/outbox_test.go`：`AckRequiresResumeHandshake` 正反例表；`Get` 深拷贝；`PromoteEpoch(e1→e2)` 原子写新删旧、重算 digest、重启恢复 `e2`、围栏不匹配不改盘、崩溃遗留高代次条目胜出；**R3** `TestStoreOpenDeduplicatesCrashLeftoverHighEpoch`（恢复 e1/e2 双文件崩溃现场后直接 `Open` → `Len()==1`、`Pending()` 仅含 `e2`、磁盘仅剩 `e2`）与 `TestStoreOpenDedupePreservesDifferentJobsAndLeaseTokens`。
  - `agent-go/cmd/stp-agent/resume_recovery_test.go`：真实嵌入式 NATS 端到端（e1 报告 → `unknown_job_requires_resume_handshake` 保留 outbox → `JobResumeRequest` → `granted(e2)` → 自动升 `e2` 重投 → `ACCEPTED(e2)` 清空 `Len()==0`）；`lease_expired` + `granted=false(lease_missing)` 安全清理且不循环；**R2** `TestOutboxResumeLostGrantResponsePromotesEpochAndAcceptedClears`（丢回包重试同 request_id/不同 Nats-Msg-Id → `PromoteEpoch(e1→e2)` → `TERMINAL_ACK_ACCEPTED` 清空）；`TestIsDefinitiveOutboxRejectReason` 分级表；`TestOutboxResumeNonDefinitiveRejectionRetainsEntry`（`stale_execution_epoch`/未知原因保留磁盘 `Len()==1`）；`TestOutboxResumeDefinitiveRejectionCleansDeadEntry`（全部 Class 1 原因 `Len()==0` 且仅 1 次请求）；瞬态失败保留条目且单飞去重/清理内部 map；`OnReconnect` 回调非阻塞 + 连续触发合并去重 + `cancel()` 无 goroutine 泄漏。
- 已执行的命令与结果：
  - `cd agent-go && go vet ./... && go test -race -count=1 ./...`：全部 16 个 Go 包通过（含既有 `engine_test.go` / `u3_guards_test.go` / `main_test.go` 零修改零回归）。
  - 独立复核反例复跑（将第 1 轮复核者临时测试文件复制到 `/tmp/u3verify` 的代码副本，不改仓库）：`go test -race -count=1 ./internal/engine ./internal/outbox ./cmd/stp-agent -run TestReviewer4776 -v` → 3 个反例（`TestReviewer4776LateOldRequestRejectionDoesNotAbortResumedJob`、`TestReviewer4776CrashReloadKeepsOnlyPromotedEpoch`、`TestReviewer4776LostGrantResponseMustNotDeleteCompletion`）**全部 PASS**。
  - 可逆变异自证（第 2 轮）：临时恢复 `HandleResumeResponse` 无 waiter 无条件解除 → `TestLateOldEpochRejectionDoesNotAbortResumedE2Job` 变红；临时让 `stableResumeRequestID` 每次生成新 ID → `TestResumeActiveJobLostGrantResponseIdempotentReplay` 变红；临时让协调器绕过 `isDefinitiveOutboxRejectReason` 对 `stale_execution_epoch` 删盘 → `TestOutboxResumeNonDefinitiveRejectionRetainsEntry` 两子测试变红；临时跳过 `Open` 的 `dedupeSupersededCrashLeftovers()` → `TestStoreOpenDeduplicatesCrashLeftoverHighEpoch` 变红（`reloaded.Len=2`）；全部恢复后转绿。
  - 第 1 轮可逆变异证据保留：`AckRequiresResumeHandshake` 恒 `false` → 两项 ACK 拦截测试变红；`applyResumeRejectedAbort` 直接返回 → 两子测试变红。
  - 仓库快速门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（schema-at-head、env-inventory、ruff、eslint、tsc、knip、compileall、layering、orphan-models、gov-surface、ai-work、god-files、inner-imports、tool-contract-fixture、tool-manifest、transitions、proto-drift、sync-db-ratchet、openapi-drift 全部通过）。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- 本单元只完成 Agent 侧闭环；端到端依赖 Unit 2 的控制面 `JobResumeRequest` 消费/`JobResumeResponse` 发布（含 v1.1 分支 A/A2 幂等账本）与 Unit 1 的 NATS-First 续租复活，最终需在全三单元合入后由 `#4740`（`#4525` Phase 2）多机数字孪生混沌用例（控制面 `SIGSTOP` 6 分钟 + 重启）验收。
- `OnReconnect` 目前仅以 `makeReconnectCallback` / `signalReconnect` 与 `runReconnectRecoveryLoop` 单测覆盖合并去重与停机回收，尚未在自动化测试中真实断开/重启 NATS broker 触发客户端重连事件；后续可结合隔离 NATS 故障注入补一条集成用例。
- 协调器对 `stale_execution_epoch` / 未知原因保留 outbox 后，交由 outbox dispatcher 继续重投 `JobCompletionReport` 与控制面正常 `JobCompletionAck` 链路收敛；若控制面长期不再回 ACK，仍依赖重连/重启后重投恢复。
- 源码可双向 revert，但运行时包含**单向门副作用**：已执行的 Stage 5A 解除会提前终止真机测试且不可由 revert 恢复，已通过协调器 `ApplyAck` 删除的磁盘 outbox 报告亦无法由 revert 找回；本轮已通过 waiter+代次绑定、稳定 `request_id`、Class 1 拒绝分级与 `Open` 去重封闭误触发/误删边界。
- 若后续放宽文件边界允许修改 `lanes.go`，可将单飞状态与稳定 `request_id` 账本收回 `activeJobHandle` 内部以减少 `Manager` 级 map 清理责任。
