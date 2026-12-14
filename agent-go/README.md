# `agent-go/` — V2 Single-Binary Go Agent

独立 Go 模块，承载 V2 执行面 `stp-agent` 与窄提权二进制 `stp-agent-priv`（见 [ADR-0075](../docs/adr/ADR-0075-v2-go-agent-and-privilege-runtime.md)）。
与存量 Python Agent（`backend/agent/`）完全隔离并行共存，在通过 ADR-0075 D6 三阶真机验证门禁前不替换生产机队。

## 目录结构（竖切 2 渐进交付）

- `internal/proto/v2/`：由 `contracts/proto/agent_v2.proto` 自动生成的 Go Protobuf 强类型绑定（由 `tools/dev/gen_proto_v2.py` 与 CI `proto-drift` 门禁强制与 Python 绑定字段级零漂移）。
- `internal/adb/`：原生 ADB Server (`127.0.0.1:5037`) TCP Smart-Socket Wire Protocol 客户端（`host:version`、`host:devices-l`、自动回退断线重连的 `host:track-devices[-l]`、带 stdout/stderr/exit_code 严格分离与防截断校验的 `shell,v2`、恒定 64 KiB 内存的流式 `sync` `STAT`/`STA2`/`LIST`/`RECV`/`SEND`，以及低频命令的 `CLIExec` 委托）。
- `internal/natsclient/`：基于官方 `nats.go` 的 V2 JetStream / KV 客户端，严格对齐 `backend/core/nats_bus.py` 与 `backend/services/telemetry_kv.py` 的无损 KV 键编码、原始 Protobuf KV 负载、每主机 Ed25519 NKey / mTLS 认证与 `STP_COMMANDS` 持久化消费。
- `internal/telemetry/`：衔接原生 `adb.TrackDevices` 与单次批量 `shell,v2` 设备探测，持续向 `device_presence` / `host_capabilities` KV 推送实时快照并在拓扑结构变化时广播 Presence 边沿事件（稳态零 PG 写）。
- `internal/execrunner/`：标准化 `os/exec` 托管层（`Setpgid` 进程组 `SIGTERM → GracePeriod → SIGKILL` 回收、`WaitDelay` 管道防挂死、0600 临时 `STP_PARAMS_FILE` 注入与自动清理、并发安全 16 MiB 输出上限及 4C 非致命循环），零迁移门槛运行存量 `.py`/`.sh` 脚本与原厂工具。
- `internal/objstore/`：零挂载流式 HTTP 预签名对象存储客户端（纯 Go `klauspost/compress/zstd` 压缩/解压、O(64 KiB) 流式 SHA256、控制面与 S3 凭据隔离及原子 `rename` 下载落盘）。

## 本地开发与验证

```bash
cd agent-go
go vet ./...
go test -race -count=1 ./...
```
