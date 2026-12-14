# V2-S2-U1: Go Agent 模块脚手架、Protobuf 跨语言零漂移守卫与原生 ADB TCP 5037 客户端

Status: implemented
Class: architecture
Date: 2026-12-14
Requirement: `V2-S2-u1-go-agent-adb-proto`
Related ADRs: [ADR-0075](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md), [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md)

## Decision

启动 V2 架构重构竖切 2（`Batch B21`）首个增量单元，在仓库独立目录 `agent-go/` 建立 Go Agent 基础模块（与既有 `backend/agent/` 完全隔离共存），并落地三项底座能力：

1. **跨语言 Protobuf Go 绑定与三端纯标准库零漂移守卫（ADR-0075 D5）**：
   - 初始化独立模块 `agent-go/go.mod`（`go 1.26.12`，仅引入 `google.golang.org/protobuf v1.36.6`），从唯一权威源 `contracts/proto/agent_v2.proto` 生成 `agent-go/internal/proto/v2/agent_v2.pb.go`；
   - 扩展 `tools/dev/gen_proto_v2.py`：默认同步生成 Python 与 Go 绑定并登记 `GO_PB_SHA256`；在无 `protoc` / `go` / `google.protobuf` 的裸 Python CI `lint` 环境中，通过纯标准库解码 `agent_v2.pb.go` 内嵌的 `file_*_rawDesc` 二进制 `FileDescriptorProto` 并叠加 Go `package` / `enum` / `struct` `protobuf:"..."` 标签表层校验，即使人工篡改单端字段类型且伪造全部摘要也会确定性阻断；
   - 在 Go 与 Python 两侧以同一确定性 Wire 字节向量互相验证 `Envelope(JobCompletionReport)` 二进制级互通。
2. **原生 ADB Server TCP 5037 Wire Protocol 客户端（ADR-0075 D1）**：
   - 在 `agent-go/internal/adb/` 以纯 Go 标准库实现 ADB smart-socket（4 位十六进制长度前缀、`OKAY`/`FAIL` 语义分类为 `ErrDeviceNotFound`/`ErrDeviceOffline`/`ErrDeviceUnauthorized`）、`context.AfterFunc` 零 goroutine 泄漏取消绑定、`host:version`、`host:devices-l`；
   - `TrackDevices` 优先订阅 `host:track-devices-l` 并在旧版 `adb server` 返回 `FAIL` 时自动回退 `host:track-devices`，断连后按有界指数退避自动重连并输出增/删/状态翻转快照；
   - `ShellV2`/`ShellV2Stream` 严格分离 stdout/stderr/exit_code，无 `EXIT` 帧提前断开时显式返回 `ErrShellProtocolTruncated`（绝不把拔线误判为退出码 0），并内置输出上限防设备失控输出 OOM；低频复杂命令经 `CLIExec` 委托本地官方 `adb` 并锁定 `ADB_SERVER_SOCKET`；
   - `sync` 协议实现 `Stat`/`Stat64`（`STA2` 失败自动回退 `STAT`）、`List`、恒定 64 KiB 缓冲的流式 `Pull`（带实时 SHA256 与中途断连 `ErrSyncTruncated` 保护）与 `Push`。
3. **CI 接线**：
   - 在 `.github/workflows/ci.yml` 的现有 required check `pr-agent-tests` 与夜间 `backend-test` 末尾接入 SHA 锁定的 `actions/setup-go` 与 `go vet ./... && go test -race -count=1 ./...`，不改动分支保护 required check 集合且不干扰既有 Python 3.10/3.11 顺序守卫。

## Alternatives

- **在 `agent-go/` 内使用第三方 Go ADB 封装库**：放弃。社区 ADB Go 封装大多停留在旧版 `shell` v1、缺少 `shell,v2` 退出码严格分离与 `STA2`/`track-devices-l` 自动回退，且引入额外外部供应链依赖；原生协议仅约 800 行纯标准库 Go 代码，完全可控、零外部依赖。
- **仅靠 `_manifest.py` 的 SHA256 或依赖 CI 装 `protoc-gen-go` 检查 Go 契约漂移**：放弃。`lint` job 刻意保持轻量裸 Python runner，若不做纯标准库 `rawDesc` + Go struct 表层校验，则会在无编译器环境漏检人工修改或伪造摘要漂移。
- **新建独立 GitHub Actions job 跑 Go 测试**：放弃。仓库分支保护与 `check_governance_surface.py` S5 锁定既有 6 项 required checks，新建非 required job 无法阻断合入回归；复用现有 `pr-agent-tests` 即可在合入前硬拦截且增量耗时极低。

## Verification

- `go vet ./...` 与 `go test -race -v -count=1 ./...`（`agent-go/internal/adb` 真实 loopback TCP 模拟 ADB Server 全覆盖 + `agent-go/internal/proto/v2` 跨语言 Wire 互操作）；
- 裸 Python 隔离环境（`env -i PATH="/usr/bin:/bin" /usr/bin/python3`）与 `.venv/bin/python` 下运行 `tools/dev/gen_proto_v2.py --self-test` 及 `--check`；
- `.venv/bin/python scripts/run_pytest.py backend/tests/test_proto_v2_contract.py`；
- `.venv/bin/python scripts/run_gates.py check:quick`（含 `proto-drift`、`gov-surface`、`check-internal-ip-leak` 等全量快速门禁）及根 `tests/` 离线子集回归；
- **待后续单元完成项**：真实 MTK/UNISOC/Android 16 设备的 ADR-0075 D6 阶段 1 真机冒烟待 `V2-S2-U2`/`U3` 组装出可执行 `stp-agent` 二进制后在 `8.31` 预演机与测试机矩阵上执行。

## Revisit

- 后续 `V2-S2-U2`（NATS JetStream + KV 遥测 + `os/exec` 托管层 + SeaweedFS 预签名流式传输）、`V2-S2-U3`（原生六阶段状态机与落盘终态 Outbox）和 `V2-S2-U4`（Go `stp-agent-priv` + Pull 原子自更新）将直接构建在本次 `internal/proto/v2` 与 `internal/adb` 之上；
- 当 `8.31` 与实机测试矩阵执行 ADR-0075 D6 阶段 1 验证时，重点核验 OEM `adbd` 方言边界：① 旧版/定制 `adbd` 对 `shell,v2` 与 `CloseStdin` 的兼容行为；② `sync` `LIST` 32-bit 大小上限（>4 GiB 文件按需扩展 `LIS2`/`Stat64`）；③ 未烧号重复占位串号设备下 `host:transport-id:<id>` 定向路由。
