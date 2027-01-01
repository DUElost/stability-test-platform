# Go Agent 侧 JobResumeRequest/Response 触发与恢复闭环（#4749 Unit 3）

Status: implemented
Class: bug-fix

## Decision

按 `#4749` 的方案落实 Unit 3，仅修改 Go Agent 侧（零 Protobuf / backend / DB migration / 新环境变量）：

1. **活跃作业只读快照与立即 KV 刷新（`agent-go/internal/engine/engine.go`）**：
   - 新增 `ActiveJobIDs()`（升序返回当前 `activeJobs` ID）、`RefreshJobProgressKV(ctx, jobID)` 与 `RefreshAllProgressKV(ctx)`；刷新沿用 `PutJobProgress` 的 KV-only 语义并保留 `UNSPECIFIED` / 隔离 `4C` 阶段的跳过规则，不写 `STP_EVENTS`。
   - `HandleResumeResponse` 在 `granted=true` 且 `granted_execution_epoch > handle.currentEpoch()` 推进代次后，通过受 `m.mainRootCtx` 约束的异步 goroutine（计入 `m.wg`）立即刷新该作业 `KV_job_progress`，使 `V2LeaseRenewer` 立刻看到新代次。
   - 围栏红线保持不变：`lease_fencing_token == 0` 或与 `handle.leaseFencingToken` 不匹配的响应在代次推进、解除之前返回 `ErrStaleFencing`。
2. **有界单飞 `ResumeActiveJob` / `ResumeActiveJobs`（`engine.go`）**：
   - 单飞状态用 `Manager` 级互斥 map `resumeInFlight[jobID]`（因严格文件白名单不含 `lanes.go`，未给 `activeJobHandle` 加字段）；同一作业并发触发时仅一个握手运行，其余立即返回 `ErrResumeInFlight`、不叠加发送 `JobResumeRequest`。
   - 默认 `maxAttempts=3`、`attemptTimeout=10s`、`initialBackoff=2s`（指数翻倍）；每次尝试生成独立 `request_id`（`res-<job>-e<epoch>-a<attempt>-<rand>`），`RequestResume` 额外以 100ms ticker 检测作业自然结束，全过程响应 `ctx.Done()`。
   - `granted=true` 返回响应；围栏匹配的 `granted=false` 立即通过 `applyResumeRejectedAbort` 调用 `handle.applyAbort(force=true, skipDisarm=false, disarmTimeoutSeconds=30, operator="system:resume_rejected", reason="resume_rejected:"+reject_reason)`，取消 Stage 4、跳过 5B、执行有界 `<=30s` Stage 5A disarm 防 `#4746` 孤儿进程。除 `ResumeActiveJob` 收到拒绝外，`HandleResumeResponse` 对围栏匹配的 `granted=false` 也执行同一幂等解除（覆盖 waiter 已超时/未注册的迟到拒绝）。
   - 瞬态发布失败 / 单次等待超时 / `ctx.Done()` 绝不触发解除；本轮耗尽预算后仅经 `OnError` 打日志，等待下次重连或终态 ACK 触发。
3. **Outbox 保留 `UNKNOWN` 终态并原子升代次（`agent-go/internal/outbox/store.go`）**：
   - 保持 `IsTerminalAckStatus` 与 `ApplyAck` 契约不变；新增 `AckRequiresResumeHandshake(ack)`，仅识别 `TERMINAL_ACK_STALE_EPOCH_OR_LEASE` + `TrimSpace(detail) ∈ {"unknown_job_requires_resume_handshake", "lease_expired"}`。
   - 新增 `Get(completionID)`（`proto.Clone` 深拷贝）与 `PromoteEpoch(oldCompletionID, expectedJobID, expectedLeaseToken, newEpoch)`：校验 `(job_id, lease_fencing_token)` 围栏；`newEpoch <= stored.execution_epoch` 原样返回 `(clone, false, nil)`；`newEpoch > stored.execution_epoch` 时生成 `comp-<job>-e<newEpoch>-l<token>`、重算 `TerminalPayloadDigest`，先 `writeAtomicFile` + `syncDir` 落新 `.pb`，再删旧 `.pb` + `syncDir` 并原子替换 `s.entries`。崩溃遗留新旧两条同 job 报告时，高代次条目直接胜出并清理旧条目。
4. **NATS `OnReconnect` 非阻塞恢复与 Outbox Resume 协调器（`agent-go/cmd/stp-agent/main.go`）**：
   - `reconnectCh := make(chan struct{}, 1)`；`makeReconnectCallback` 仅记录脱敏 URL 并 `signalReconnect` 做非阻塞发送，绝不阻塞 NATS 回调线程。
   - `runCtx` 下的 `wg` 协程运行 `runReconnectRecoveryLoop`：收到合并后的信号后依次 `RefreshAllProgressKV(runCtx)` → `obDisp.Notify()` → 有界 `ResumeActiveJobs(runCtx, 0, 0, 0)`；`runCtx` 取消时干净退出。
   - 新增 `outboxResumeCoordinator`（`active map[jobID|completionID]` 单飞去重 + `pending map[request_id]chan *JobResumeResponse`，计入共享 `wg`）：`buildCommandHandler` 的 `JobCompletionAck` 分支遇到 `AckRequiresResumeHandshake` 时**不调用 `ApplyAck`**，按围栏匹配 `Get` 后 `Trigger(rep)`；其他 ACK 走既有 `ApplyAck`。`JobResumeResponse` 分支先调用 `engMgr.HandleResumeResponse`，仅当返回 `engine.ErrJobNotActive` 时交给 `coordinator.HandleResponse`。
   - 协调器对 outbox 条目执行有界 `JobResumeRequest`（最多 3 次、指数退避、每次独立 `request_id`，发布到 `natsclient.JobEventSubject(jobID, "resume_request")`）：围栏匹配的 `granted=true` → `PromoteEpoch` + `obDisp.Notify()`；围栏匹配的 `granted=false` → 按原 `completion_id` 与原围栏调用 `ApplyAck(TERMINAL_ACK_STALE_EPOCH_OR_LEASE)` 安全清理死条目；瞬态失败/超时/shutdown 保留磁盘 outbox。
   - `buildCommandHandler` 以 variadic `commandHandlerOption` 扩展以兼容既有 9 参数测试调用点（`main_test.go` / `u3_guards_test.go` 零修改）。

## Alternatives

- **在 `activeJobHandle` 内加 `resumeInFlight atomic.Bool`**：方案允许「或互斥状态」，且白名单不允许修改定义 `activeJobHandle` 的 `lanes.go`；采用 `Manager` 级 `resumeInFlight map[int64]bool` 配合 `m.mu`，语义等价（每作业一个 active handle）。
- **granted=false 只当瞬态失败重试**：否决——Unit 2 契约保证 `granted=false` 仅为确定性拒绝（已终态/失租/旧代次），若重试不解除将留下真机孤儿进程（`#4746`）；但仅对围栏匹配的响应执行，零 token/错 token 响应仍返回 `ErrStaleFencing` 不解除。
- **把 resume 握手挂在固定周期轮询上**：否决——控制面恢复时间不可预测且会给健康作业叠加无谓流量；改为 NATS `OnReconnect` 事件驱动 + 终态 ACK 驱动，并用单飞与有界预算防风暴。
- **收到 `unknown_job_requires_resume_handshake` / `lease_expired` 就先删 outbox 或直接标失败**：否决——会丢失权威终态报告；必须保留磁盘条目并经握手升级代次后重投，只有在围栏匹配的明确拒绝后才清理死条目。
- **`PromoteEpoch` 先删旧文件再写新文件，或使用 `os.Rename` 覆盖旧 completion_id 文件**：否决——崩溃窗口会丢终态；先写新 `.pb` + `syncDir` 再删旧 `.pb` + `syncDir`，最坏崩溃后两条共存且高代次胜出。
- **在 `OnReconnect` 回调内直接调用 `RefreshAllProgressKV` / `ResumeActiveJobs`**：否决——会阻塞 NATS 客户端回调线程；只做缓冲 1 的非阻塞信号，恢复逻辑在 `runCtx` 协程内执行。

## Verification

- 新增测试：
  - `agent-go/internal/engine/resume_handshake_test.go`：重连授权恢复（`ResumeActiveJobs` → `epoch=2`、立即 KV 刷新为 `epoch=2`、终态报告携带 `epoch=2`、`ActiveJobIDs`/`RefreshAllProgressKV`）；明确拒收触发有界 Stage 5A disarm（Stage 4 取消、5A 步骤真实执行且 `DisarmResults` 记录 monkey=CONFIRMED、跳过 5B、`activeJobs` 释放；hung 5A 在 120ms 上限内收敛为 INCOMPLETE）；瞬态超时/发布失败/`ctx.Done()` 不误杀；单飞并发仅 1 个请求；`lease_fencing_token==0`/不匹配的 `granted=false` 与零 token `granted=true` 不推进代次、不解除。
  - `agent-go/internal/outbox/outbox_test.go`：`AckRequiresResumeHandshake` 正反例表；`Get` 深拷贝；`PromoteEpoch(e1→e2)` 原子写新删旧、重算 digest、`outbox.Open` 重启恢复 `e2`、`e1→e1/e0` 不变、围栏不匹配不改盘、崩溃遗留高代次条目胜出。
  - `agent-go/cmd/stp-agent/resume_recovery_test.go`：真实嵌入式 NATS 端到端（e1 报告 → `unknown_job_requires_resume_handshake` 保留 outbox → `JobResumeRequest` → `granted(e2)` → 自动升 `e2` 重投 → `ACCEPTED(e2)` 清空 `Len()==0`）；`lease_expired` + `granted=false(lease_missing)` 安全清理且不循环；瞬态失败保留条目且单飞去重/清理内部 map；`OnReconnect` 回调非阻塞 + 连续触发合并去重 + `cancel()` 无 goroutine 泄漏。
- 已执行的命令与结果：
  - `cd agent-go && go vet ./... && go test -race -count=1 ./...`：全部包通过（含 `internal/engine`、`internal/outbox`、`cmd/stp-agent` 与既有 `engine_test.go` / `u3_guards_test.go`）。
  - 可逆变异自证：临时使 `AckRequiresResumeHandshake` 返回 `false` → `TestAckRequiresResumeHandshakeDetails` 与 `TestOutboxResumeHandshakeGrantedPromotesEpochAndReplaysToAccepted` 变红（outbox 报告被 `ApplyAck` 误删）；恢复后转绿。临时使 `applyResumeRejectedAbort` 直接返回 → `TestResumeRejectedTriggersBounded5ADisarmAndSkips5B` 两个子测试超时变红；恢复后转绿。
  - 仓库快速门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick` 在 `knip` 步失败——本机 `frontend/node_modules` 缺少 `openapi-typescript`（`node_modules/.bin/openapi-typescript` 不存在），为未改动前端时既有的本地依赖状态失败；随后独立运行其余全部门禁，除依赖同一缺失二进制的 `openapi-drift` 外全部通过（`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet`）。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- 本单元只完成 Agent 侧闭环；端到端依赖 Unit 2 的控制面 `JobResumeRequest` 消费/`JobResumeResponse` 发布与 Unit 1 的 NATS-First 续租复活，最终需在全三单元合入后由 `#4740`（`#4525` Phase 2）多机数字孪生混沌用例（控制面 `SIGSTOP` 6 分钟 + 重启）验收。
- `OnReconnect` 目前仅以 `makeReconnectCallback` / `signalReconnect` 与 `runReconnectRecoveryLoop` 单测覆盖合并去重与停机回收，尚未在自动化测试中真实断开/重启 NATS broker 触发客户端重连事件；后续可结合隔离 NATS 故障注入补一条集成用例。
- Coordinator 的瞬态失败保留 outbox 后依赖 dispatcher 周期重投 → 控制面再次回 ACK 才重新触发握手；若后续控制面在长期不可用期间不再回发 ACK，可考虑在 NATS 重连时主动扫描 outbox 待结算条目续跑 resume 握手。
- 若后续放宽文件边界允许修改 `lanes.go`，可将单飞状态收回 `activeJobHandle` 内部以减少 `Manager` 级 map 清理责任。
