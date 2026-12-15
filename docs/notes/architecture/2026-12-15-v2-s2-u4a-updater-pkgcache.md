# V2-S2-U4a: Go Agent ADR-0051 脚本包缓存、Pull 原子自更新与 30s 回滚、只读拓扑校验与预期离线策略

Status: implemented
Class: architecture
Date: 2026-12-15
Requirement: `V2-S2-u4a-updater-pkgcache`
Related ADRs: [ADR-0075](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md), [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0051](../../adr/ADR-0051-release-unit-and-content-addressing.md), [ADR-0037](../../adr/ADR-0037-agent-host-privilege-boundary.md), [ADR-0072](../../adr/ADR-0072-specialty-registry-and-plan-contract.md)

## Decision

承接 `V2-S2-U3`（`#4494`）中留待本单元收口的四项运行时生产就绪能力，在保持 `agent-go/` 与存量 `backend/agent/` 完全隔离的前提下，完成竖切 2 第四子单元 `V2-S2-U4a`（将提权二进制 `cmd/stp-agent-priv/` 独立切分为紧随其后的 `V2-S2-U4b`，确保每笔 PR 评审面清晰收敛）：

1. **`agent-go/internal/pkgcache/`（ADR-0051 / `#3169` / `artifact_store_v2.py` & `admission_v2.py` 对齐）**：
   - 新增内容寻址脚本/工具包本地缓存与 V2 `sync_packages` 处理器：`EnsurePackage` 按与控制面 `backend/services/artifact_store_v2.py::_ROLE_REQUIRED_PREFIX[ObjectRole.TOOL] = "tools/"` 严格一致的 `tools/packages/<name>/<version>.tar.gz` 经 `objstore`（`RoleTool`）按需拉取，下载后执行独立二次 SHA-256 校验（防自定义下载器遗漏校验），再通过两阶段 `#3169` 安全解包守卫与 Go `os.OpenRoot` 内核级根目录约束解包（仅放行普通文件/目录/软链并跳过 PAX 全局头，拒绝对路径、`..` 越界、驱动器前缀、重复成员、跨成员经软链前缀落盘、相对软链 `..` 逃逸、任意宿主路径绝对软链、归档伪造 `.stp-verified` 标记及单文件 256 MiB / 总量 512 MiB / 成员数 10000 上限，绝对软链仅白名单放行工具 venv 所需的系统 Python 解释器路径）；
   - 解包校验通过后在目录内原子落盘 `.stp-verified`（内容为 64 位小写 `package_sha256`）并以原子 `rename` 切换目录；`ScanInstalled` 优先读取 `.stp-verified`，消除 `V2-S2-U3` 时期目录哈希与控制面 `Script.package_sha256` 口径分叉，确保 `HostCapabilitiesSnapshot.installed_packages` 与 `backend/services/admission_v2.py` 字节级一致；
   - `cmd/stp-agent/` 仅在配置了 `PackageDownloader` 时动态广告 `pkgcache_adr0051`，收到 `sync_packages` 时按瞬态错误（`CommandNak` 带退避）与确定性校验错误（`CommandAck`）分流，并在变更或全命中时立即调用 `telPub.UpdateCapabilities(...)` 刷新 `host_capabilities` KV。
2. **`agent-go/internal/updater/`（ADR-0075 D4 / `#3324` / ADR-0037 边界）**：
   - `Manager.ApplyRelease` 严格验证 `AgentReleaseNotice`（规范化 `TrimSpace` 后的 `release_id` 与 URL），对任何 `component != "stp-agent"`（包括 `stp-agent-priv`）执行 fail-closed 拒收，完整守住 ADR-0037 提权器 `root:root 0755` 不可由非特权 Agent 自改写的不变量；
   - 若磁盘存在未确认的 `pending_release.json`，直接返回 `ErrUpdateInProgress`，防止重叠发布覆盖上一已知良好 `.prev` 备份；
   - 通过无重定向、零控制面凭据的预签名流下载候选二进制至同目录临时文件（硬上限 256 MiB）、校验流内与落盘独立二次 64 位 SHA-256、`chmod 0755` + `fsync`，原子备份当前在线二进制至 `.prev` 并持久化 `pending_release.json`（`0600` + 原子 `rename` + 目录 `fsync`），随后原子 `rename` 切换目标二进制并通知守护进程优雅结束活跃作业（执行有界 5A 解除与 Outbox 落盘）后以退出码 `75`（`ExitCodeRestartForUpdate`）退出；
   - 提供双模式 30 秒健康窗口验收与自动回滚，强校验非空 `HostID`、`TargetVersion` 与回滚备份 `PreviousSHA256`（不得因空串跳过）：
     - **内置监督器模式（`stp-agent --supervise`）**：父进程为子进程注入 `STP_SUPERVISED=1`、`STP_READY_FILE` 与与有效健康窗口一致的 `STP_HEALTH_WINDOW_MS`，绝不在命令行参数泄露 NATS 凭据；子进程必须在完成 NATS 建连、拓扑校验、可选本地 ADB 探测及首次 `host_capabilities` KV 写入（`telemetry.Publisher.PublishCapabilitiesOnce`）后原子写入含精确 `pid`、`host_id` 与 `agent_version` 的 `ReadyMarker`；窗口内子进程崩溃、身份/版本不符或超时未就绪，监督器终止子进程组、核验 `.prev` SHA-256 后原子回滚并写入 `pending_result.json`（`RolledBack=true`）重启旧版；晋升写入 `pending_result.json` 或清除 `pending_release.json` 失败时绝不静默吞错；
     - **systemd 托管模式（默认无 `--supervise`）**：`updMgr` 作为启动第一步初始化，后续任一启动初始化步骤（`outbox`/`nats`/`topology`/`adb`/`objstore`/`pkgcache`/`engine`/`telemetry`）或启动健康核验（NATS、版本/HostID、可选 ADB、首次 `host_capabilities` KV）失败时均统一走 `ReconcilePendingOnStartup` 立即原子回滚至 `.prev`、写入 `pending_result.json` 并返回错误触发 systemd 重启旧版；
   - `FlushPendingResult` 在启动与周期循环中将 `pending_result.json` 以 `AgentReleaseResult` Envelope 发布到 `STP_EVENTS`（`stp.events.host.release.<enc_host>`），仅在收到 JetStream Broker 确认后清除本地持久化文件。
3. **`agent-go/internal/natsclient/`（ADR-0075 D5 最小权限拓扑与长任务续租）**：
   - 新增纯只读 `VerifyTopology(ctx)`，仅调用只读 `Stream(...)` 与 `KeyValue(...)` 校验 `STP_EVENTS`、`STP_COMMANDS` 及 `device_presence`/`host_capabilities`/`job_progress` 可访问性，绝不触发 `CreateStream`/`CreateKeyValue`；`cmd/stp-agent/` 启动与 `--health-check` 均改为优先只读验证，配合 `--readonly-topology` / `STP_NATS_READONLY_TOPOLOGY=1` 在拓扑缺失时 fail-closed，解除每主机最小权限 NKey/mTLS 凭据的权限假设；
   - `ConsumeHostCommands`（委托 `ConsumeHostCommandsWithOptions`）采用无重叠预取的单条 `Fetch(1)` 拉取循环与执行期 `msg.InProgress()` 续租心跳（默认 `AckWait=60s`、每 `20s` 续租，handler 返回前同步回收 goroutine），并在 NATS 短暂断线/Broker 重启等可恢复瞬态错误时按有界指数退避（`50ms → 2s`）保活等待重连并自动重建 Consumer Handle（仅在 `ctx` 取消、连接永久关闭或鉴权/权限错误时致命退出），兼顾防预取队头误重投与 Broker 滚动重启不停机续连。
4. **`agent-go/internal/engine/`（ADR-0072 D2.1 / ADR-0073 D2.1 & D4.1 分阶段预期离线策略）**：
   - 新增阶段感知的 `IsOfflineExpected(specialtyKey, steps)`：对显式离线专项（`power-cycle`/`aging-ddr`/`flash`）及非刷机阶段的对应步骤跳过 Stage 4A 隐式 `check_boot_completed` 门禁；同时忽略已完成前置 Stage 1 `WORKFLOW_STAGE_FLASH` 与后置 Stage 5A/5B 步骤，确保单 Plan 内置「`1.FLASH` + `3.TEST_LAUNCH(monkey/mtbf/sleep/gpu)` + `4A`」常在线专项严格保留 `sys.boot_completed=1` 门禁。

## Alternatives

- **在 `--supervise` 健康窗口仅调用外部 `<binary> --health-check` 子进程**：放弃。外部一次性探针即使通过，也无法证明实际在跑的候选守护进程完成了 NATS 建连与首次 `host_capabilities` KV 发布，且把 `--nats-url` 透传到探针命令行存在向 `/proc/<pid>/cmdline` 暴露凭据的风险；改为由运行中子进程在 NATS + 可选 ADB + 首次能力 KV 全部成功后原子写入绑定 `PID` 与 `AgentVersion` 的 `ReadyMarker`。
- **把 `cmd/stp-agent-priv/` 与本单元打包进同一 PR**：放弃。`stp-agent-priv` 涉及 ADR-0037 D1–D10 全部 root 提权安全白名单与 Docker 版 `tools/dev/stp_agent_priv_smoke.sh` 等价安全验证，单独切分为 `V2-S2-U4b` 可让独立复核分别聚焦于「非特权运行时闭环（`U4a`）」与「特权边界安全等价（`U4b`）」。
- **在 `pkgcache` 解压时仅信任 `PackageDownloader` 的内部 SHA-256 校验**：放弃。增加解包前独立 `verifyFileSHA256` 二次校验成本仅毫秒级，可在任何自定义下载器或未来传输层实现漏检时保持 fail-closed。

## Verification

- `cd agent-go && gofmt -w . && go vet ./... && go test -race -count=5 ./...`：全部 11 个包（`cmd/stp-agent`、`internal/adb`、`internal/engine`、`internal/execrunner`、`internal/natsclient`、`internal/objstore`、`internal/outbox`、`internal/pkgcache`、`internal/proto/v2`、`internal/telemetry`、`internal/updater`）5/5 轮零竞态、零抖动通过；覆盖：
  - `pkgcache` 缓存命中、`.stp-verified` 字节级对拍、`#3169` 7 类越界/软链穿越/重复成员拒收及工具 venv 绝对软链放行；
  - `updater` 拒收 `stp-agent-priv`、SHA 错配不改在线二进制、并发更新返回 `ErrUpdateInProgress`、systemd 模式启动健康失败回滚与 `STP_EVENTS` 回放，以及 `--supervise` 崩溃候选即刻回滚、挂起超时回滚、健康晋升与默认 `ReadyMarker` PID/版本握手；
  - `natsclient.VerifyTopology` 空库 fail-closed 且零建流/建桶、建拓扑后只读通过；
  - `engine.IsOfflineExpected` 对 `power-cycle`/`aging-ddr`/`flash` 跳过隐式 4A 启动门禁而 `monkey` 仍正常触发失败；
  - `cmd/stp-agent` 端到端集成测试：`ReadOnlyTopology=true` 守护进程收 `sync_packages` 即刻刷新 `host_capabilities` KV（精确匹配 `.stp-verified` 摘要）→ 拒收 `stp-agent-priv` 并上报 `AgentReleaseResult` → 接收合法 `stp-agent` 更新原子换包并返回 `ErrRestartForUpdate` → 重启为新版本后自动晋升并上报 `promoted`；
- 静态单二进制构建与依赖核验：`CGO_ENABLED=0 go build -ldflags="-s -w -X main.Version=2.0.0-s2u4a" -o /tmp/stp-agent-u4a ./cmd/stp-agent` 产出 13 MiB 静态链接 stripped ELF64 可执行文件，`go list` 确认生产依赖树零 `nats-server`/`testing`；
- **跨主机只读拓扑实测（预演机 NATS JetStream `v2.15.3` + 本地 ADB TCP 5037）**：编译产物执行 `--health-check --readonly-topology` 返回 `ok: true`、`nats_ok: true`、`adb_ok: true`（`adb_version: 41`），未触发任何写拓扑调用；
- 仓内门禁 `tools/dev/check-internal-ip-leak.py --check`、`tools/dev/gen_proto_v2.py --check` 与 `.venv/bin/python scripts/run_gates.py check:quick`：见 PR 提交前实测结果。

## Revisit

- 下一单元 `V2-S2-U4b` 将交付静态单二进制 Go `agent-go/cmd/stp-agent-priv/`，完整继承 ADR-0037 D1–D10 全部子命令与参数白名单并直接通过 `tools/dev/stp_agent_priv_smoke.sh` 安全烟测；
- 控制面侧发布 `AgentReleaseNotice` 编排接口与 `AgentReleaseResult` 消费落库将在后续 Slice 集成测试中与本单元 `stp-agent` 完成跨语言回滚联调；
- ADR-0075 D6 三阶真机验证门禁（阶段 1 全机型矩阵冒烟 → 阶段 2 25+ 台 24h 压测 → 阶段 3 金丝雀灰度）待 `V2-S2-U4b` 合入后统一在预演机真机矩阵执行。
