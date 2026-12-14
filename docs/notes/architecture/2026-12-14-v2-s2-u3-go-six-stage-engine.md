# V2-S2-U3: Go Agent 原生六阶段执行引擎、防崩溃终态 Outbox 与静态单二进制 stp-agent

Status: implemented
Class: architecture
Date: 2026-12-14
Requirement: `V2-S2-u3-go-six-stage-engine`
Related ADRs: [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0075](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md), [ADR-0061](../../adr/ADR-0061-device-return-contract.md), [ADR-0069](../../adr/ADR-0069-flash-pipeline-lane-scheduling.md), [ADR-0048](../../adr/ADR-0048-execution-status-semantics-v2.md)

## Decision

在 `V2-S2-U1`（原生 ADB Wire Protocol 与三端零漂移 Protobuf）与 `V2-S2-U2`（NATS JetStream/KV、实时遥测、`execrunner`、`objstore`）之上完成竖切 2 第三个核心增量单元 `V2-S2-U3`，交付可执行静态单二进制 `stp-agent` 及其原生六阶段执行引擎与防崩溃终态 Outbox，与既有 `backend/agent/` 保持完全隔离：

1. **`agent-go/internal/outbox/`（ADR-0073 D5.2 / `07-execution-protocol` §1）**：
   - `Store` 以原子临时文件（`0600`）+ `fsync` + `rename` + 目录 `fsync` 持久化 `JobCompletionReport`，并在 `Open` 启动时自动校验文件名与 `completion_id` 一致性后重加载未确认终态；
   - `ComputeTerminalPayloadDigest` 对规整排序后的权威终态字段做确定性 Protobuf 序列化并计算 SHA-256 摘要，同 `completion_id` 同摘要幂等返回、不同摘要拒绝并报 `ErrPayloadConflict`；
   - `ApplyAck` 严格校验 `job_id` / `execution_epoch` / `lease_fencing_token` 三元围栏匹配且仅接受四类终局状态（`ACCEPTED`、`IDEMPOTENT_DUPLICATE`、`STALE_EPOCH_OR_LEASE`、`PAYLOAD_CONFLICT`），对 `UNSPECIFIED` 与 `RETRYABLE_ERROR` 返回 `ErrNonTerminalAck` 并保留磁盘记录；
   - `Dispatcher` 启动即回放历史未决终态，在发送失败与等待异步 ACK 期间均采用有界指数退避（默认 `500ms → 15s`）避免空转打满 JetStream，并在新终态落盘时经 `Notify()` 即刻唤醒。
2. **`agent-go/internal/engine/`（ADR-0073 D1–D6 / ADR-0061 / ADR-0069 / ADR-0048）**：
   - **完整 8 类义务族与 6 值解除判定（`obligations.go`）**：完整登记 `mtbf`、`power-cycle`、`gpu`、`monkey`、`sleep`、`aging-ddr`、`usb_net`、`flash_integrity`；在步骤**启动**瞬间保守建立足迹；`ClassifyDisarmOutcome` 强制区分 6 种机器值——退出码 0 若无设备侧回读确认一律判为 `EXECUTED_UNVERIFIED`（绝不直接视作 `CONFIRMED`），非零退出不可伪造 `CONFIRMED`，平台中断退出码（`124/125/137/143/-9/-15`）与超时/取消映射 `INCOMPLETE`，缺失 5A 步骤或操作人硬跳过映射 `NOT_EXECUTED`；
   - **原生六阶段状态机与双形态动作（`engine.go` / `actions.go` / `lanes.go` / `collector.go`）**：
     - `1.FLASH`：进入前显式跳过软件级 `init_return_check`（消除 `#4004`/`#4368`），经主机级 `FlashLanePool`（K-Lane 信号量，继承 ADR-0069）控并发，成功则标记 `flash_integrity=CONFIRMED`，失败/中止则如实上报 `FAILED`/`INCOMPLETE`；
     - `2.PRE_TEST` → **4B 基线冻结屏障** → `3.TEST_LAUNCH`：严格保证 `collector.FreezeBaseline` 发生在阶段 2 完成后与阶段 3 点火前；阶段 3 发布 `LaunchReceipt` 并在此刻锚定 `effective_duration_seconds` 倒计时（刷机与前置耗时不再侵占有效测试时长）；
     - `4A / 4B / 4C` 三轨正交并行：4A 独立维护 `failureStreak4A` 与 `sys.boot_completed=1` 门禁（`#4222`）；4B 独立流式上报带 `execution_epoch`/`lease_fencing_token` 与单调 `stream_seq` 的健康/摘要事件；4C 每个自定义脚本独立定时器与指数退避，非致命失败绝不污染 4A 或误杀主测试；
     - `5A / 5B / 5C` 三分后置与分级 `force` 中止：在进入阶段 5 前锁定权威 `terminal_status`（严格遵循 ADR-0048：后置失败只写 `teardown_status` / `disarm_results`，绝不篡改 `terminal_status`）；`force=false` 跑完整 `5A+5B`；默认 `force=true, skip_disarm=false` 立即跳过 `5B` 并把 `5A` 封顶于 `≤30s`（超时报 `INCOMPLETE`）；硬跳过 `force=true, skip_disarm=true` 跳过 `5A+5B` 并带 `skipped_by_operator=true` 报 `NOT_EXECUTED`；同步支持运行中从优雅中止向强停/硬跳过的单调升级以及过期 epoch/租约中止拒收；
     - `5B Result Collect` 失败仅标记 `collect_degraded` 与 `log_stream_complete=false`，绝不创建或污染 `disarm_results` 欠账；
     - 内置原生 Go ADB 驱动（`sync_device_time`、`check_data_free`、`check_boot_completed`、`probe_process`、`stop_process` 含停进程后强制回读核验、`noop`，全程零设备端 `awk` 依赖与零子进程 fork）及带符号链接越界防护、`0600` `STP_PARAMS_FILE` 注入与 `__STP_RESULT__:{...}` 结构化尾行解析的 `script:*` 托管执行；
     - 提供 `RequestResume` / `HandleResumeResponse` 实现 `UNKNOWN -> RUNNING` 围栏恢复握手并推进 `execution_epoch`。
3. **`agent-go/cmd/stp-agent/`（ADR-0075 D1·D4·D5）**：
   - 组装 `adb.Client`、`natsclient.Client`、`outbox.Store/Dispatcher`、`telemetry.Publisher`（实时挂接 `engine.Manager.ActiveJobCount` 与 `ScanInstalledPackages` 本地版本包摘要）与 `engine.Manager`，统一路由 `STP_COMMANDS` 下的 `StageDispatchCommand`、`AbortCommand`、`JobCompletionAck`、`JobResumeResponse` 与 `sync_packages`；
   - 提供 `--version` 与 `--health-check`（输出脱敏 JSON，面向 ADR-0075 D4 30s 健康自检窗口与 systemd 探针），支持 `SIGINT`/`SIGTERM` 优雅停机：先停消费、等待在跑作业写入磁盘 Outbox、尽力补发一次后再 `Drain()` 断开 NATS。

## Alternatives

- **在 `StageProgressEvent` 中携带作业终态，省略独立磁盘 Outbox**：放弃。ADR-0073 D5.2 与 `07-execution-protocol` §1 要求终态与租约处置必须经 `JobCompletionReport`/`JobCompletionAck` 原子闭环，缺少本地磁盘 Outbox 会导致 Agent 重启或网络闪断时永久丢终态并锁死租约。
- **在 `builtin:stop_process` 内使用设备端 `sleep 1` 串行等待杀进程**：放弃。设备端硬等无法响应 `force` 有界 5A 上下文取消且在部分旧 toybox 上对小数秒不兼容；改为 Go 侧受 `ctx.Done()` 约束的 250ms 优雅窗口 + 仅对残留 PID 升级 `SIGKILL` + 强制二次 `ps` 回读确认。
- **把 `nats-server/v2` 内嵌到守护进程二进制用于本地测试模式**：放弃。会显著膨胀静态二进制体积并引入非生产攻击面；`nats-server/v2` 严格限定于 `*_test.go`，实测 `./cmd/stp-agent` 生产依赖图零 `nats-server` / `testing` 依赖，剥离符号后静态单二进制仅 12 MiB。

## Verification

- `cd agent-go && go vet ./... && go test -race -count=5 ./...`：全部 9 个包（`cmd/stp-agent`、`internal/adb`、`internal/engine`、`internal/execrunner`、`internal/natsclient`、`internal/objstore`、`internal/outbox`、`internal/proto/v2`、`internal/telemetry`）5/5 零竞态、零抖动通过；覆盖六阶段顺序与 4B 基线冻结屏障、Stage 3 时长锚点、K-Lane 并发互斥（K=2 实测并发严格 ≤2）、4C 非致命故障隔离、4A `sys.boot_completed=1` 门禁、5B 失败零欠账与不改终态、8 族 6 值解除矩阵、三档中止与过期围栏拒收、`UNKNOWN -> RUNNING` 恢复推进 epoch、磁盘 Outbox 崩溃重加载以及内嵌 `nats-server/v2` 全链路 ACK 清理；
- 静态编译与依赖核验：`CGO_ENABLED=0 go build -ldflags="-s -w -X main.Version=2.0.0-s2u3" -o /tmp/stp-agent-s2u3-test ./cmd/stp-agent` 产出 12 MiB 静态链接 stripped ELF64 可执行文件，`--version` 正常输出，`go list` 确认生产依赖树零 `nats-server`/`testing`；
- **跨主机跨语言实测（预演机 NATS JetStream `v2.15.3` + 本地 ADB TCP 5037）**：
  - 编译产物执行 `--health-check` 返回 `ok: true`、`nats_ok: true`、`adb_ok: true`（`adb_version: 41`）；
  - 启动编译态 `stp-agent` 接入预演机 NATS：Python 控制面 `agent_v2_pb2` 无损读取 Go 写入的 `host_capabilities` KV（含 `v2_six_stage` 与本地包摘要）→ Python 向 `STP_COMMANDS` 派发 `StageDispatchCommand` → Go 执行并向 `STP_EVENTS` 发布 `JobCompletionReport`（`COMPLETED`、64 位摘要）→ Python 回发 `JobCompletionAck(ACCEPTED)` → Go 磁盘 Outbox 清理归零 → `SIGTERM` 退出码 0 且日志零凭据泄露，全部临时 KV 键与消费者已清理；
- `.venv/bin/python scripts/run_gates.py check:quick` 与 `tools/dev/check-internal-ip-leak.py --check`：见 PR 提交前门禁记录；
- **待后续单元完成项**：`V2-S2-U4` 交付静态 Go `cmd/stp-agent-priv/`（继承 ADR-0037）与 Pull 原子自更新/30s 自动回滚；Slice 3 接入真实 MTK AEE / UNISOC YLog 4B 采集器实现 `engine.LogCollector` 与控制面 V2 终态/租约消费者；ADR-0075 D6 三阶真机验证待 `stp-agent` + `stp-agent-priv` 齐备后在预演机真机矩阵执行。

## Revisit

- `V2-S2-U4` 将为 `cmd/stp-agent/` 接入 `sync_packages` 预签名拉包与 `AgentReleaseNotice` Pull 原子自更新/30s 健康回滚（复用本单元 `--health-check`），并统一 `ScanInstalledPackages` 包摘要口径与控制面 `admission_v2.py` 期望的 ADR-0051 `Script.package_sha256`；
- 启用每主机最小权限 NKey/mTLS 凭据上线前（`V2-S2-U4` / 预演转灰度前），将 Agent 启动与 `--health-check` 的 `EnsureTopology` 收敛为只读校验 Stream/KV 可访问性，拓扑创建权唯一归属控制面；
- 在 ADR-0075 D6 阶段 1 真机矩阵冒烟前，为 4A `RequireBootCompleted4A` 补充按专项/步骤参数的预期离线容忍策略（对齐 `power-cycle` / `aging-ddr` 重启窗口，避免 45 秒误杀预期离线专项）；
- Slice 3 将以真实 MTK AEE / UNISOC YLog 采集器替换 `engine.NoopCollector`，并在控制面落地 `JobCompletionReport` 消费者、单事务租约/欠账处置与 `JobCompletionAck` 回发闭环。
