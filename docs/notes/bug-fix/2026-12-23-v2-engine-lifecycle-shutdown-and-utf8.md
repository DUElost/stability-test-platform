# 修复 Go 引擎 5A/停机/4A/刷机取消语义与 UTF-8 截断（#4607 / #4608）

Status: implemented
Class: bug-fix

## Decision

按批次 `#4624`（v1.1）§3 U2 与 §4.2 U2 的验收清单，先在 Linux/Go 环境用失败单测坐实全部缺陷，再修复
`agent-go/internal/engine/engine.go`、`lanes.go`、`actions.go` 与同包测试（不改 `cmd/stp-agent/config.go`）：

1. **Stage 5A 六值语义（#4607 P1 #1）**：在 `cancel5A()` 取消派生超时上下文**之前**采样
   `stage5ACtx.Err()`。`force=true` 或 `Shutdown()` 下未配置 5A 步骤的义务族因此落到
   `DISARM_RESULT_NOT_EXECUTED`（`no_disarm_step_configured`），真实超时/取消仍保持
   `DISARM_RESULT_INCOMPLETE`；不再把 `cancel5A()` 自己产生的 `context.Canceled` 误判为超时。
2. **停机期遥测不饿死 `ShutdownGrace`（#4607 P1 #2）**：`emitProgress`、
   `publishLaunchReceipt`、`publishCollectorHealth`（含 4B 运行与 flush 路径）与
   `publishLogOccurrence` 的同步发布上下文由独立 `context.Background()` 改为
   `eventPublishContext()`（5s 上限且派生自 `mainRootCtx`），`Shutdown()` 取消
   `mainRootCtx` 后立即中止在途 NATS 调用；Stage 5C 清理上下文由
   `context.Background()` 改为 `mainRootCtx` 派生（保留 `15s × N` 步数上限），保证
   NATS 断链 + `SIGTERM` 下进程在 `ShutdownGrace` 内到达 `outbox.EnqueueAndNotify` 落盘终态
   （ADR-0073 D5.2）。
3. **Stage 4A `check_boot_completed` 重启容忍（#4607 P1 #5）**：新增
   `ManagerConfig.BootCompletedRestartBudget`（默认 `DefaultBootCompletedRestartBudget = 1800s`，
   对齐 ADR-0072 `default_abnormal_offline_seconds`）。对非离线预期作业（`!offlineExpected`），
   隐式 boot gate 与显式 `builtin:check_boot_completed` 失败按注入 `Clock` 计时，预算内不误杀，
   超过预算才 `onFatal`；其它 4A 步骤失败仍走 `MonitorFailureThreshold` 连续失败阈值。
   Manager 增加未导出 `newTicker` 测试接缝以受控 channel 推进节拍，测试不使用 `time.Sleep`。
4. **Stage 1 刷机排队与临界区分拆（#4607 P1 #5 + ADR-0065）**：新增 Manager 级
   `flashRootCtx` 与 per-job `flashCtx` / `activeJobHandle.flashCancel`：
   - `flashLanes.Acquire(mainCtx)` 排队阶段仍由任意 `abort`（含 `force=false`）与 `Shutdown()` 立即取消；
   - 进入首个刷机步骤执行后改在 `flashCtx` 上运行，普通 `abort(force=false)` 只取消 Stages 2–4，
     刷机步骤继续跑完（剩余刷机成员步骤也继续执行），仅 `force=true` 经 `applyAbort` 取消 `flashCtx` 立即中止；
   - `Shutdown()` 在宽限内不取消正在执行的刷机临界区，宽限期满才取消 `flashRootCtx` 并记录
     `flash_integrity=INCOMPLETE` 欠账，仍经 500ms 收尾窗写入 outbox 终态报告；
   - `flash_integrity` 足迹仅在真正进入刷机临界步骤时登记，`disarmResults` 也仅在该分支内结算：
     排队取消或跳过 `init_return_check` 期间（尚未触碰硬件）的 `abort(force=false)`/`Shutdown()`
     不产生任何 `flash_integrity` 欠账，仅含 `init_return_check` 的 `parts.flash` 不再误记 `CONFIRMED`；
   - 刷机失败归类按临界区是否真实被取消判定（`flashCtx.Err() != nil || errors.Is(err, context.Canceled) ||
     res.KilledByCancel` 时记 `flashCancelled` 并落 `INCOMPLETE`），`force=false` 后自然非零退出保持
     `DISARM_RESULT_FAILED`。
   - Stage 5C 清理循环在 `cleanupCtx.Err() != nil` 时前置 `break` 并记 `cleanupDegraded`（与 5B 一致），
     避免停机时对剩余清理步骤再产生无意义的进度事件。
5. **UTF-8 安全截断（#4608 P1 #1 actions 部分）**：`truncateText` 改为按字节预算在 UTF-8 rune
   边界截断（`truncateUTF8Prefix`，参照 `exporter.truncateUTF8Runes`），保留 ASCII 与 `...`
   语义，确保 `utf8.ValidString` 为真且 `StageProgressEvent` 可被 `proto.Marshal`。

偏离说明（做法与方案参照实现不同之处）：4A 预算覆盖全部 `!offlineExpected` 作业的
`check_boot_completed`（含隐式 gate 与显式 builtin 步骤），而非仅按专项名枚举常在线专项；
遥测发布采用方案允许的「受停机上下文取消的有界同步超时」而非异步派发；5C 在 `Shutdown()`
开始即随 `mainRootCtx` 取消（不等待剩余宽限）。测试新增 `u2_semantics_test.go`，并按新预算
语义调整 `engine_test.go` 中两处旧 boot gate 用例的预算配置。

## Alternatives

- **遥测改为非阻塞有界异步派发**：可在 NATS 调用完全忽略 ctx 时也不阻塞状态机，但需要额外队列、
  丢事件策略与测试/停机排空协调；真实 NATS JetStream 发布遵循 context，绑定停机根上下文已满足
  `ShutdownGrace` 终态落盘不变量，故保留轻微实现复杂度更低的同步方案。
- **仅延长 4A `MonitorFailureThreshold` 次数**：仍以固定轮数而非时间预算判定，无法对齐 ADR-0072
  的 1800s 异常离线预算，也难以容忍不同监控间隔；改为注入 `Clock` 的时间预算并保留受控 ticker 接缝。
- **`cancel5A()` 后按 `cancel5A != nil` 分支猜状态**：无法区分真正的 `force_disarm_timeout` 与
  人工取消；在取消前采样 `stage5ACtx.Err()` 保留两种真实错误语义。
- **对非法 UTF-8 字节做全局替换**：超出本次多字节边界截断缺陷范围；按 rune 边界截断已使合法输入
  的截断结果恒为合法 UTF-8，且与 `exporter.truncateUTF8Runes` 语义一致。

## Verification

- 修复前红测（`cd agent-go && go test -count=1 -run 'TestU2' ./internal/engine/`）分别复现：
  5A 无步骤产出 `DISARM_RESULT_INCOMPLETE`、4 条 hung NATS/5C 停机 `Shutdown` 返回
  `context deadline exceeded`、4A 在 3 轮内提前终止/无法推进虚拟时钟、`force=false` 与 `Shutdown`
  取消刷机 ctx、`truncateText(maxLen=1)` 产出非法 UTF-8。
- 第 1 轮复核返修先红后绿：新增
  `graceful_abort_during_init_return_check_skip_leaves_no_flash_integrity_debt` 与
  `running_flash_natural_failure_after_graceful_abort_is_failed` 后，在原实现上实跑
  `cd agent-go && go test -race -count=1 -run 'TestU2Stage1FlashLaneQueueAndCriticalSectionAbort' ./internal/engine/`
  两条新子测均失败（前者对零硬件触碰的提前取消产出 `flash_integrity:DISARM_RESULT_INCOMPLETE`；
  后者对 `force=false` 后自然 `exit=1` 产出 `DISARM_RESULT_INCOMPLETE`）；修复后同一命令 7/7
  子测试通过，随后 `go vet ./...` 通过、`go test -race -count=1 ./...` 全部包 **ok**。
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → `schema-at-head` WARN
  （worktree 未配 `DATABASE_URL`），`env-inventory`/`ruff`/`eslint`/`tsc` 通过，在 `knip` 停止：
  `Unused devDependencies (1) openapi-typescript` + `Unlisted binaries (1) openapi-typescript`；
  该 worktree 的 `frontend/node_modules` 符号链接复用主检出旧安装（knip 6.44.2 且缺
  `openapi-typescript`），与 `origin/main` lock 的 knip 6.48.0 不一致，且本分支未改 frontend 文件。
  返修后复跑同一命令结果一致（仍停在 `knip`）。
- 单独续跑 `check:quick` 中 knip 之后的全部门禁：`layering`/`orphan-models`/`gov-surface`/
  `ai-work`/`god-files`/`inner-imports`/`tool-contract-fixture`/`tool-manifest`/`transitions`/
  `proto-drift`/`sync-db-ratchet` 全部通过；`openapi-drift` 因同一共享 `node_modules` 缺
  `openapi-typescript` 失败。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、
  `pr-migrate-empty-db`）。

## Revisit

- 若现场需要 5C 在 `ShutdownGrace` 内继续使用剩余宽限而非立即取消，可将 `Shutdown(ctx)` 的截止时间
  下传/记录为清理预算，替换当前 `mainRootCtx` 立即取消语义。
- 当前 4A 预算使用配置默认值 1800s，尚未解析 V2 Plan 步骤级 `max_offline_seconds` 覆写；待步骤级
  覆写契约接入时在 `runMonitor4ALoop` 合并。
- Stage 1 本次仅实现 `force=false/true` 与 `Shutdown` 的取消上下文分拆，完整 ADR-0065
  `FinishingGuard` 预登记/`critical_section` grant 协议不在 U2 范围，后续实现时需与本分拆合并。
- 遥测同步发布在无 `SIGTERM` 的 NATS 断链场景下仍可能每次阻塞至 5s 超时；若实测影响步骤节拍，
  再评估非阻塞有界派发。
