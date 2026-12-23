# 修复 V2 Go Agent STP_COMMANDS 队头阻塞与自更新回滚缝隙（#4624 U3 / #4607 P1 #3、#6）

Status: implemented
Class: bug-fix

## Decision

落实批次 `#4624` 方案 v1.1 §3 U3 与 §4.2 U3（`#4607` P1 #3、#6），在 Linux/Go 环境先写失败单测坐实后修复：

1. **`STP_COMMANDS` 快慢路径隔离与保序（`agent-go/internal/natsclient/client.go`）**：
   - 快路径控制命令（`StageDispatch`、`AbortCommand`、`JobCompletionAck`、`JobResumeResponse`）留在消费循环内严格按流顺序同步处理，杜绝同 Job `AbortCommand` 抢跑 `StageDispatch`，并保留已有 `InProgress()` 心跳；
   - 慢路径命令（`sync_packages` 2m、`RepresentativeUploadGrant` 5m、`AgentReleaseNotice` 2m）经 `DefaultSlowCommandClassifier` 识别后交给有界 worker 池（默认 4 worker / 16 队列，可由 `CommandConsumeOptions.SlowWorkers` / `SlowQueueSize` 调整）异步执行，逐条维持独立 `InProgress()` 心跳；队列饱和时不 `Ack`，改用 `NakWithDelay(1s)` 保证快路径继续推进且慢命令可重投；
   - 关机 `ctx.Done()` 时先等待在途 `Fetch` 请求到期/收尾，再取消慢 handler 上下文并对其未完成消息一律 `Nak`（即使 handler 返回 `Ack` 也改判 `Nak`），严禁提前 `Ack` 丢消息；慢 handler 上下文用 `context.WithoutCancel(ctx)` 派生再显式取消，避免父取消瞬间与在途 pull request 竞争导致被 `Nak` 消息被陈旧 pull request 重新投递成 Ack-pending；
   - `CommandOutcome` 新增 `AfterAck` 后置回调，仅在 `CommandAck` 已应用到消息之后执行（`Nak`/`Term` 与关机覆盖为 `Nak` 的慢消息均不执行）；`AgentReleaseNotice` 成功换包后的 `requestRestart()` 改由 `AfterAck` 触发，消除慢 worker 在 `msg.Ack()` 前自取消 `cancelRun()`/`cancelSlow()` 导致已换包消息被改判 `Nak` 进而触发 `MaxDeliver=10` 轮回滚风暴的竞态。
2. **活跃任务拦截前置与提交门闩（`agent-go/cmd/stp-agent/main.go`、`agent-go/internal/updater/updater.go`）**：
   - `AgentReleaseNotice` 在调用 `updMgr.ApplyRelease()` **之前**检查 `engMgr.ActiveJobCount() > 0`；有活跃任务时调用新增的 `Manager.DeferRelease` 仅生成带明确忙碌/延后原因的 `AgentReleaseResult`（`deferred: N active job(s) running; ...`）并 `Ack`，不碰磁盘现役二进制、不写 `pending_release.json`、不触发重启，避免 `MaxDeliver` 耗尽；非法 notice 仍按原规则 fail-closed 拒绝；
   - `updater.Config.CommitGuard` / `Manager.SetCommitGuard` 在 `ApplyRelease` 完成下载与校验、进入备份 / `pending_release.json` / `os.Rename` 临界区前原子复核 `ActiveJobCount()==0` 并持有与快路径 `StageDispatch` 共用的互斥门闩：下载期间有作业进入时以 `ErrReleaseDeferred` 按 `DeferRelease` 零落盘退回（清理暂存文件、不写备份与 pending、不触发重启）并 `Ack`；提交成功后门闩保持关闭，后续并发 `StageDispatch` 以可重投 `NakWithDelay(2s)` 延后到重启后的新进程，而非在换包临界区启动注定被停机的作业。
3. **自更新启动回滚闭合（`agent-go/cmd/stp-agent/main.go`、`config.go`、`agent-go/internal/updater/{updater,supervisor}.go`）**：
   - systemd 模式 `verifyStartupHealth` 改为窗口内有界指数退避重试（`250ms → 2s`，受 `ReconcilePendingOnStartup` 健康窗口约束），消除单次瞬态失败误回滚；`updMgr` 初始化前置到 `cfg.Validate()` 之前（`RunWithOptions` 与 CLI 配置校验失败路径均覆测），覆盖进程内可捕获的早期初始化失败；明示进入 `RunWithOptions` 之前的 bad ELF / SIGSEGV / `init()` panic 物理上由 `--supervise` 父进程兜底（ADR-0075 D4）；
   - 新增 `ErrPendingReleaseState` fail-closed 哨兵：`pending_release.json` 不可读/损坏时，`ReconcilePendingOnStartup` 与 `RunSupervisor`（含稳态子进程正常退出后复查路径）均返回显式错误而不是按 `nil` 放行或盲覆写二进制（损坏时 `previous_sha256` 不可得，无法满足 `restoreBackupAtomic` 校验前提）；
   - `config.go:25` 保持默认 `Version = "2.0.0-dev"`：仅当 `Version` 非空且非开发构型（非 `"dev"` 且不以 `"-dev"` 结尾）时编译期版本优先于宿主机残留 `STP_AGENT_VERSION`，开发默认构型仍保留既有环境变量覆盖行为。
4. **Agent Note 与既有架构记录**：本修复在 `docs/notes/architecture/2026-12-15-v2-s2-u4a-updater-pkgcache.md` 已记录的双模式自更新与 `Fetch(1)` 消费基础上做缺陷收口，未改变 ADR-0075 D4 / ADR-0073 D5.3 方向。

## Alternatives

- **慢命令也留在消费循环、仅缩短单条超时**：否决——2m/5m 级上传、同步与更新下载无法在不丢弃工作的前提下压进 ≤30s `AbortCommand` SLA，必须把慢路径剥离到有界异步 worker。
- **损坏 `pending_release.json` 时按 `.prev` 约定路径盲恢复**：否决——损坏元数据丢失 `previous_sha256`，盲覆写会绕过 `restoreBackupAtomic` 的 SHA-256 校验前提，违背 fail-closed；改为返回 `ErrPendingReleaseState` 让 systemd/supervisor 失败告警。
- **慢命令队列饱和时阻塞 `Fetch` 等待空位**：否决——会把队头阻塞从 handler 挪到队列，仍拖慢 `AbortCommand`；改为 `NakWithDelay` 回退。
- **在 `ApplyRelease` 内部做活跃任务检查**：否决——方案红线要求拦截必须位于替换二进制/写 `pending_release.json` 之前且可独立测试，放在 handler 调用 `ApplyRelease` 前更易证伪且不输入 updater 对 engine 的依赖。
- **`requestRestart()` 仍由慢 handler 在返回 `CommandOutcome` 前同步调用**：否决——本轮慢 worker 化后 handler 自取消消费上下文会与 `defer cancelSlow()` 竞态，已 Ack 前被覆盖为 `Nak`；改为 `AfterAck` 回调确保只在 `msg.Ack()` 之后触发。
- **仅在下载前做一次活跃任务检查**：否决——2 分钟下载期间快路径 `StageDispatch` 可并发启动作业；改为 `CommitGuard` 在提交临界区前复核并阻断并发派发，失败按 `DeferRelease` 零落盘退回。

## Verification

- 先红后绿（修复前实测失败）：
  - `cd agent-go && go test -race -count=1 ./internal/natsclient/ ./internal/updater/ ./cmd/stp-agent/`：`TestConsumeHostCommandsSlowPathIsolationAndFastOrdering`（队头阻塞）、`TestConsumeHostCommandsShutdownNaksUnfinishedSlowCommand`（关机提前 Ack，`ackFloor=1`）、`TestSupervisorCorruptPendingReleaseFailsClosed`（吞坏状态继续拉起子进程）、`TestAgentReleaseNoticeDeferredWhileActiveJobsRunning`（活跃任务期间覆写现役二进制）、`TestSystemdStartupHealthRetriesTransientFailureAndPromotes` / `TestSystemdStartupHealthExhaustionRollsBackAfterRetries`（单次健康检查失败即回滚、无重试）、`TestSystemdConfigValidateFailureRollsBackPendingRelease`（配置校验失败不回滚）、`TestConfigVersionPrecedenceAlignsWithDefaultDevBuild`（残留 env 覆盖编译期版本）均按预期失败。
- 修复后：
  - `cd agent-go && go test -race -count=1 ./...` → 全部 16 个包通过（第 2 轮最终实跑：`cmd/stp-agent` 6.818s、`internal/natsclient` 6.924s、`internal/updater` 1.823s 等）。
  - 新增测试覆盖：受控 barrier 交错下慢 `sync_packages` 阻塞期间 `StageDispatch → AbortCommand → JobCompletionAck` 立即按序处理、慢消息跨 `AckWait` 不重投；关机后同 durable 重启立即重投且 `NumDelivered>=2`、`AckFloor.Stream==0`；活跃任务期间 `AgentReleaseNotice` 返回 `Ack` + 延后明细且磁盘无变化；瞬态 ADB 失败一次后重试晋升与耗尽窗口后回滚（ADB 桩计数 `>=2`）；损坏 `pending_release.json` 在 systemd/supervisor 两侧 `errors.Is(ErrPendingReleaseState)` fail-closed；正式版本忽略残留 `STP_AGENT_VERSION`。第 2 轮返修新增受控 barrier 测试：`TestAgentReleaseNoticeRestartRunsOnlyAfterAck`（`requestRestart` 等待 `slowCtx.Done()` 屏障，提交 `AckFloor.Stream>=1` 而非 `Nak`；反向变异为 Ack 前重启时确定性失败 `ackFloor=0 ackPending=1`）、`TestAgentReleaseNoticeDeferredWhenJobDispatchedDuringDownload`（下载 barrier 期间经快路径派发作业，断言现役二进制不变、无 `pending_release.json`/备份/暂存残留、无重启、回报延后 `AgentReleaseResult` 且两条命令均 `Ack`；去除 `CommitGuard` 变异时失败）、`TestReleaseDispatchGateSerializesCommitAndDispatch`（临界区阻断并发派发、提交后拒绝、中止后重新开放），并在 `TestDaemonSyncPackagesUpdatesCapabilitiesKVAndReleaseNoticeTriggersGracefulRestart` 断言 `ErrRestartForUpdate` 退出后 `STP_COMMANDS` 消费者 `AckFloor.Stream>=3`。
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（`schema-at-head` 因未配 `DATABASE_URL` 按契约 WARN 跳过；worktree `frontend/node_modules` 符号链接指向主检出陈旧依赖（缺 `openapi-typescript` 且 `knip=6.44.2`），本机临时指向同仓库已安装完整依赖的 worktree `node_modules` 跑绿后恢复原符号链接，未提交依赖改动；当前分支基线 `5e102c4f3` 早于 `origin/main` 新增的 `tool_manifest.json` 条目，默认以 `origin/main` 作 append-only base 会误报既有条目删除，故以 `STP_GATE_BASE_REF=$(git merge-base HEAD origin/main)` 复现 PR base 语义后 19 门全绿）。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- `15.201` 预演激活阶段需在真机 NATS JetStream 环境复核慢命令并发下载/同步与 `STP_COMMANDS` 多数命令交错下的消费行为，以及 `AgentReleaseNotice` 延后结果在控制面侧的重试/重发编排；
- 未来若新增其他分钟级 `STP_COMMANDS`，应加入 `DefaultSlowCommandClassifier` 的明确分类并评估 worker/队列上限，避免隐式留在快路径重新引入队头阻塞。
