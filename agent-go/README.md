# `agent-go/` — V2 Single-Binary Go Agent

独立 Go 模块，承载 V2 执行面 `stp-agent` 与窄提权二进制 `stp-agent-priv`（见 [ADR-0075](../docs/adr/ADR-0075-v2-go-agent-and-privilege-runtime.md)）。
与存量 Python Agent（`backend/agent/`）完全隔离并行共存，在通过 ADR-0075 D6 三阶真机验证门禁前不替换生产机队。

## 目录结构（竖切 2 渐进交付）

- `internal/proto/v2/`：由 `contracts/proto/agent_v2.proto` 自动生成的 Go Protobuf 强类型绑定（由 `tools/dev/gen_proto_v2.py` 与 CI `proto-drift` 门禁强制与 Python 绑定字段级零漂移）。
- `internal/adb/`：原生 ADB Server (`127.0.0.1:5037`) TCP Smart-Socket Wire Protocol 客户端（`host:version`、`host:devices-l`、自动回退断线重连的 `host:track-devices[-l]`、带 stdout/stderr/exit_code 严格分离与防截断校验的 `shell,v2`、恒定 64 KiB 内存的流式 `sync` `STAT`/`STA2`/`LIST`/`RECV`/`SEND`，以及低频命令的 `CLIExec` 委托）。

## 本地开发与验证

```bash
cd agent-go
go vet ./...
go test -race -count=1 ./...
```
