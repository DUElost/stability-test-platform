# V2-S2-U2: Go Agent NATS JetStream/KV、实时遥测、os/exec 脚本托管与零挂载 zstd 对象存储客户端

Status: implemented
Class: architecture
Date: 2026-12-14
Requirement: `V2-S2-u2-go-nats-telemetry-exec-objstore`
Related ADRs: [ADR-0075](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md), [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)

## Decision

在 `V2-S2-U1`（`agent-go/internal/proto/v2` 与 `agent-go/internal/adb`）之上完成竖切 2 第二个核心增量单元 `V2-S2-U2`，交付 Go Agent 所需的四项运行时基础设施包，全部与既有 `backend/agent/` 完全隔离：

1. **`agent-go/internal/natsclient/`（ADR-0074 D1 / ADR-0075 D1·D5）**：
   - 接入官方 `github.com/nats-io/nats.go v1.56.0`，逐字节对齐 `backend/services/telemetry_kv.py` 的无损 KV 键段编码（`EncodeKVSegment`/`DecodeKVSegment`）及 `device_presence` / `host_capabilities` / `job_progress` 原始 Protobuf KV 负载格式；
   - `EnsureTopology` 采用「先探测绑定已有 Stream/KV、仅在 `ErrStreamNotFound`/`ErrBucketNotFound` 时创建」策略，避免 Agent 覆盖控制面配置的 `MaxBytes`/`TTL` 或在 NATS 2.15 触发 `AllowMsgTTL` 不可禁用冲突（`err_code=10052`）；
   - `AuthConfig` 支持每主机独立 Ed25519 NKey（含 SHA-256 指纹计算）、mTLS（TLS 1.2+ 与可选自定义 CA）、`.creds` 及本地预演 token，并提供 `RedactURL` 防止凭据入日志；
   - `ConsumeHostCommands` 在 `STP_COMMANDS` 上建立无碰撞命名（含 SHA-256 短后缀）的持久化 Pull Consumer，自动识别 Protobuf `Envelope` 与 `sync_packages` JSON，对畸形毒丸消息立即 `TermWithReason`，支持 `Ack`/`NakWithDelay`/`Term` 与 `ctx` 即时取消。
2. **`agent-go/internal/telemetry/`（ADR-0074 D3 / ADR-0075 D1）**：
   - `ADBProber` 以单次批量 `shell,v2` 探测采集 `sys.boot_completed`、型号/版本/芯片平台（MTK/UNISOC/OTHER）、sysfs 优先电量/温度及 `/data` 剩余空间（零 CLI fork）；
   - `Publisher` 桥接 `adb.TrackDevices` 热插拔事件与周期保活心跳，以有界信号量并发探测设备（默认上限 16），向 `device_presence` / `host_capabilities` 写入实时快照并在拓扑结构变化时向 `stp.events.presence.host.<enc>` 发布边沿广播；当本地 ADB 断连时仅维持主机心跳而不误续已失联设备 TTL，并在重连首帧重新发出边沿事件。
3. **`agent-go/internal/execrunner/`（ADR-0075 D2 / ADR-0073 D1）**：
   - 提供标准化 `os/exec` 托管层直接执行存量 Python/Shell 脚本与原厂独立二进制（拒绝隐式 shell 拼接），支持 `0600` 临时 `STP_PARAMS_FILE` JSON 注入与自动清理、`CleanEnv` 隔离、并发安全 16 MiB 输出上限；
   - Unix 侧启用 `Setpgid: true` 进程组隔离，超时/取消时先向 `-pid` 发 `SIGTERM` 等待 `GracePeriod` 优雅收尾再升级 `SIGKILL` 并配合 `WaitDelay` 防止孙进程管道挂死，且始终优先返回 `ctx.Err()`（绝不把超时误判为退出码 0）；
   - 提供 `RunLoop` 支持阶段 4C 自定义脚本循环（`NonFatal=true` 时单次失败不中断主测试）。
4. **`agent-go/internal/objstore/`（ADR-0076 v1.1 D1）**：
   - 严格区分控制面元数据 HTTP 客户端与直连 S3/SeaweedFS 流式传输客户端：控制面凭据（`X-Agent-Secret`）绝不外泄至预签名对象存储 URL，且预签名客户端拒绝重定向以防凭据/主机漂移；
   - 集成纯 Go `github.com/klauspost/compress/zstd v1.20.5` 实现零 CGo 的 `CompressFileZstd` / `DecompressZstd` 与 `UploadFileZstd`（流式压缩 → `presign-upload` → 定长直传 `PUT` → `complete-upload`），以及 `DownloadFile`（流式 O(64 KiB) SHA-256 核验 → `fsync` → 原子 `rename`，校验失败零残留）。

## Alternatives

- **在 `agent-go/` 内使用 CGo 绑定 `libzstd`**：放弃。CGo 会破坏单二进制静态交叉编译优势（ADR-0075 D1）；`klauspost/compress/zstd` 为纯 Go 实现、性能接近原生且零外部动态库依赖。
- **Agent 启动时调用 `CreateOrUpdateKeyValue` 强刷拓扑**：放弃。在 `8.31` NATS `v2.15.3` 实测中，当控制面已以不同参数建立 `host_capabilities` 桶时，`CreateOrUpdateKeyValue` 会触发 `err_code=10052`（`message TTL status can not be disabled`），且 Agent 本就不应覆写控制面托管的流/桶留存策略；改为存在即只读绑定、缺失才创建。
- **使用第三方 S3 SDK（如 `aws-sdk-go-v2`）在 Agent 端自行签名**：放弃。ADR-0076 D1 要求 Agent 零 S3 密钥、仅持短时效预签名 URL 直传，标准库 `net/http` 流式 `PUT`/`GET` 即可满足全部需求且极度轻量。

## Verification

- `cd agent-go && go vet ./... && go test -race -v -count=1 ./...` 与 `go test -race -count=5 ./...`：全部 6 个包（`internal/adb`、`internal/proto/v2`、`internal/natsclient`、`internal/telemetry`、`internal/execrunner`、`internal/objstore`）5/5 零竞态、零抖动通过（含内嵌 `nats-server/v2 v2.15.3` 真 JetStream/KV 集成测试、SIGTERM/SIGKILL 孙进程组回收测试及防 `X-Agent-Secret` 泄漏测试）；
- **跨主机跨语言实测（预演机 NATS JetStream + SeaweedFS 4.57）**：
  - Go `TestLiveRehearsalNATS` 实写 `host_capabilities` 与 `device_presence` KV → Python `backend/services/telemetry_kv.py::read_host_capabilities` 与 `get_fresh_v2_host_observed_at` 无损解码验证通过（0.02s），临时键已清理；
  - Python `ObjectStoreClient` 签发真实 S3 SigV4 预签名 PUT/GET URL → Go `TestLiveRehearsalPresignedZstdTransfer` 完成 2 MiB 样本纯 Go `zstd` 压缩、直传 PUT、流式 GET+SHA256 与解压逐字节比对通过（0.06s）→ Python `stat_object` 复核一致并清理临时对象；
- `.venv/bin/python scripts/run_gates.py check:quick`（19/19）与 `tools/dev/check-internal-ip-leak.py --check`：验证零泄露与治理门禁全绿；
- **待后续单元完成项**：`V2-S2-U3` 组装原生六阶段执行引擎与 `cmd/stp-agent/` 可执行入口；`V2-S2-U4` 落地 Go 版 `stp-agent-priv` 与 Pull 原子自更新；ADR-0075 D6 三阶真机验证待完整 `stp-agent` 二进制成型后执行。

## Revisit

- `V2-S2-U3` 将直接消费本单元的 `natsclient.ConsumeHostCommands`、`telemetry.Publisher`、`execrunner.Runner` 与 `objstore.Client` 组装六阶段状态机与落盘终态 Outbox；
- 待 `V2-S2-U4` 引入 `cmd/stp-agent-priv` 前，在仓库 GitHub Security / CodeQL 设置中评估启用 Go 语言扫描。
