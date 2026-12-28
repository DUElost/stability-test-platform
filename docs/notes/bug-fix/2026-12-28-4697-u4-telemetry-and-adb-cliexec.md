# U4 遥测 CPU 真实采样、KV 并发推送与 ADB CLIExec 环境隔离

Status: implemented
Class: bug-fix

## Decision

本变更收口 `#4697`（批次 V2-Hardening-P2）U4 单元（来源 `#4607` P2 #10，形态 M4），仅改动以下文件：

- `agent-go/internal/telemetry/metrics_linux.go`：`DefaultHostMetrics` 保持真实公开签名 `func(diskPath string, activeJobs func() uint32) HostMetrics` 不变（`cmd/stp-agent/main.go:483` 调用方零改动，闭合第 2 轮复核 `R2-N1` 对方案正文 `func() int` 笔误的说明）。新增包内未导出 `procStatPath`（默认 `/proc/stat`，供单测注入路径）与 `sampleCPUPercent`：在 `cpuSampleMu` 互斥保护下读取聚合行 `cpu`（`user+nice+system+idle+iowait+irq+softirq+steal` 为 total，`idle+iowait` 为 idleAll，不重复计入 guest），计算前后两次采样的差值 `CPUPercent = (deltaTotal - deltaIdle) * 100 / deltaTotal`。首次采样仅记录基线并返回 `0`；计数回绕/倒退、文件不可读或格式异常返回 `0`；结果钳制在 `[0, 100]` 且无 NaN。互斥锁覆盖路径读取、文件读取与基线更新全过程，保证并发 `-race` 安全。
- `agent-go/internal/telemetry/publisher.go`：新增 `putDeviceDeltas`，将原串行 `PutDevicePresence` 循环替换为大小为 `min(MaxProbeConcurrency, len(deltas))`（`MaxProbeConcurrency` 非正值回退 `DefaultMaxProbeConcurrency=16`）的有界 worker 池。任务分发与 worker 消费均监听 `ctx.Done()`，取消时提前退出且不再触发 `PublishCore` 边沿事件；所有 worker 完成后保持原有「先发设备 KV 再发边沿 Core 事件」的顺序。`reportError` 增加 `errMu` 串行化 `OnError` 调用（同时保护既有 `buildDeviceDeltas` 并发探测错误回调），调用方无需保证回调自身并发安全。
- `agent-go/internal/adb/shell.go`：`CLIExec` 的子进程环境由 `os.Environ()` 全量透传改为 `minimalCLIEnv()` 最小白名单（`PATH`、`HOME`、`TMPDIR`、`LC_ALL`、`LANG`；若父进程缺 `PATH` 则补 `/usr/local/bin:/usr/bin:/bin`），再交由 `withADBServerEnv` 剥离外部 `ADB_SERVER_SOCKET` / `ANDROID_ADB_SERVER_PORT` 并按 `c.Addr` 追加 `ADB_SERVER_SOCKET=tcp:<host>:<port>`（改用 `net.JoinHostPort` 以兼容 IPv6），`c.Addr` 优先级保持不变。当 `cmd.Run()` 返回非 `*exec.ExitError` 错误（二进制缺失、启动失败、取消等）时显式置 `res.ExitCode = -1`；正常非零退出仍返回 `exitErr.ExitCode()` 与 `nil` error；ctx 取消仍优先返回 `ctx.Err()`。
- 测试与说明：新增 `agent-go/internal/telemetry/metrics_linux_test.go`，并在 `publisher_test.go`、`adb_test.go` 补充反例测试；延续 [`2026-12-14-v2-s2-u1-go-agent-proto-adb.md`](../architecture/2026-12-14-v2-s2-u1-go-agent-proto-adb.md) 中「`CLIExec` 委托本地官方 `adb` 并锁定 `ADB_SERVER_SOCKET`」的契约，进一步收紧子进程环境与退出码语义。

## Alternatives

- **CPU 首次采样立即返回非零（读取 uptime/自旋等待一个采样间隔）**：需要阻塞 50–200ms 或引入进程启动以来累计口径，与 `HostTelemetrySnapshot` 周期心跳口径不一致且拖慢遥测。放弃，采用首拍记录基线返回 `0`、自第 2 拍起输出真实差值（与方案 §5 L0–L2「≥2 个心跳周期后核验 `cpu_percent > 0`」一致）。
- **把 `guest`/`guest_nice` 计入 total 或 idle 不含 `iowait`**：会重复计算 guest 时间或把 I/O 等待误算为 CPU 繁忙，导致百分比偏差。放弃，采用 Linux `top`/`procps` 通用口径（total 取 `user..steal`、idleAll 取 `idle+iowait`）。
- **每条 delta 起一个 goroutine 仅靠信号量限流，或不串行化 `OnError`**：前者在数百台设备热插拔时瞬时创建大量 goroutine，后者会把「调用方必须自行加锁」的隐性契约推给所有 `OnError` 实现。放弃，采用固定大小 worker 池 + `errMu` 串行回调。
- **在 `minimalCLIEnv` 中透传 `ADB_SERVER_SOCKET` 再覆盖**：保留未剥离的外部变量依赖后续顺序覆盖不如直接剥离后由 `c.Addr` 单向生成干净；白名单本身不含这两个键，`withADBServerEnv` 二次剥离作为纵深防御。

## Verification

- 先红后绿（基线 `origin/main@8570d845c`）：
  - `TestDefaultHostMetricsProcStatSnapshots`：基线第二次采样 `CPUPercent = 0, want ~60.0` 失败；修复后通过（两次注入快照差值精确为 `60.0%`）。
  - `TestPublisherDevicePresenceBoundedConcurrency`（100 台设备 × 20ms 延迟）：基线串行耗时 `2.02s`（断言 `<1s` 失败）；修复后默认并发度 `16` 实测约 `0.14s` 通过，且验证 `maxInFlight` 在 `(1, 16]` 区间内。
  - `TestCLIExecMinimalEnvAndADBServerPinning`：基线子进程看到 `SECRET=topsecret`、`EXTRA=unrelated-leak` 失败；修复后均为 `UNSET` 且 `SOCK=tcp:127.0.0.1:5099`、`PORT=UNSET`（父进程外部 `ADB_SERVER_SOCKET=tcp:127.0.0.1:9999`、`ANDROID_ADB_SERVER_PORT=9998` 被剥离/覆盖）。
  - `TestCLIExecNonExitErrorExitCodeMinusOne`：基线不存在二进制 `ExitCode = 0, want -1` 失败；修复后不存在二进制与已取消 ctx 均 `ExitCode == -1` 且 `err != nil`。
- 并发与回调安全：`TestDefaultHostMetricsConcurrentRace`（16 goroutine + 原子替换 `/proc/stat` 快照写入）与 `TestPublisherDevicePresenceOnErrorSerialized`（`OnError` 内部故意使用非原子变量并留 1ms 重叠窗口）在 `-race` 下零数据竞争通过；`TestPublisherDevicePresenceRespectsContextCancel` 验证取消后不再派发剩余任务且不发送边沿事件。
- 全量命令（在本 worktree 实际运行通过）：
  - `cd agent-go && go vet ./... && go test -race -count=1 ./...`（16/16 包全部 `ok`，含既有 `TestPublisherHotplugCapabilitiesEdgeEventAndProbeResilience` JetStream KV 端到端与 `TestCLIExecPinsADBServerSocket` / `TestCLIExecContextTimeoutGrandchildAndNonZeroExit` 回归）。
  - `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check`
  - `./scripts/project_python.sh scripts/run_gates.py check:quick`：19 道门禁全绿（首次运行 knip 因主 checkout `frontend/node_modules` 陈旧缺 `openapi-typescript` 失败；仅在本 worktree 内 `unlink` 软链后执行 `npm --prefix frontend ci --prefer-offline --no-audit --no-fund` 安装 526 包、未改 lockfile，重跑通过）。

## Revisit

- 若未来 `STP_*` 部署允许 Agent 启动参数显式指定 `procStatPath`（当前严禁新增 `STP_*` 环境变量，且 `main.go` 冻结不可改），可将包内路径变量收敛为构造函数参数；若容器内 `adb` 二进制需要额外动态库路径（如自定义 `LD_LIBRARY_PATH`），应在部署侧用 wrapper 脚本固定设置，而不是放宽 `CLIExec` 白名单。
