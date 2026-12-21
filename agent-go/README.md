# `agent-go/` — V2 Single-Binary Go Agent

独立 Go 模块，承载 V2 执行面 `stp-agent` 与窄提权二进制 `stp-agent-priv`（见 [ADR-0075](../docs/adr/ADR-0075-v2-go-agent-and-privilege-runtime.md)）。
与存量 Python Agent（`backend/agent/`）完全隔离并行共存，在通过 ADR-0075 D6 三阶真机验证门禁前不替换生产机队。

## 目录结构（竖切 2 渐进交付）

- `internal/proto/v2/`：由 `contracts/proto/agent_v2.proto` 自动生成的 Go Protobuf 强类型绑定（由 `tools/dev/gen_proto_v2.py` 与 CI `proto-drift` 门禁强制与 Python 绑定字段级零漂移）。
- `internal/adb/`：原生 ADB Server (`127.0.0.1:5037`) TCP Smart-Socket Wire Protocol 客户端（`host:version`、`host:devices-l`、自动回退断线重连的 `host:track-devices[-l]`、带 stdout/stderr/exit_code 严格分离与防截断校验的 `shell,v2`、恒定 64 KiB 内存的流式 `sync` `STAT`/`STA2`/`LIST`/`RECV`/`SEND`，以及低频命令的 `CLIExec` 委托）。
- `internal/natsclient/`：基于官方 `nats.go` 的 V2 JetStream / KV 客户端，严格对齐 `backend/core/nats_bus.py` 与 `backend/services/telemetry_kv.py` 的无损 KV 键编码、原始 Protobuf KV 负载、每主机 Ed25519 NKey / mTLS 认证、最小权限只读拓扑校验 `VerifyTopology` 及无预取队头超时的单条 `Fetch(1)` + `InProgress` 续租 `STP_COMMANDS` 持久化消费。
- `internal/telemetry/`：衔接原生 `adb.TrackDevices` 与单次批量 `shell,v2` 设备探测，持续向 `device_presence` / `host_capabilities` KV 推送实时快照并在拓扑结构变化时广播 Presence 边沿事件（稳态零 PG 写）。
- `internal/execrunner/`：标准化 `os/exec` 托管层（`Setpgid` 进程组 `SIGTERM → GracePeriod → SIGKILL` 回收、`WaitDelay` 管道防挂死、0600 临时 `STP_PARAMS_FILE` 注入与自动清理、并发安全 16 MiB 输出上限及 4C 非致命循环），零迁移门槛运行存量 `.py`/`.sh` 脚本与原厂工具。
- `internal/objstore/`：零挂载流式 HTTP 预签名对象存储客户端（纯 Go `klauspost/compress/zstd` 压缩/解压、O(64 KiB) 流式 SHA256、控制面与 S3 凭据隔离及原子 `rename` 下载落盘）。
- `internal/pkgcache/`：ADR-0051 内容寻址脚本/工具包本地缓存与 V2 `sync_packages` 拉包处理器（通过 `objstore` `tool` 角色拉取与 `artifact_store_v2.py` 对齐的 `tools/packages/<name>/<version>.tar.gz`、独立二次 SHA-256 校验、与 `backend/agent/tool_cache.py` 对齐的 `#3169` 两阶段安全解压 + `os.OpenRoot` 内核根目录约束、`.stp-verified` 摘要标记读写与原子目录切换，确保 `HostCapabilitiesSnapshot.installed_packages` 与控制面 `Script.package_sha256` 字节级一致）。
- `internal/updater/`：ADR-0075 D4 Pull-based 原子自更新与 30s 健康窗口自动回滚（`#3324`）：严格拒收 `component != "stp-agent"`（守住 ADR-0037 `stp-agent-priv` root 边界）、防并发更新覆盖已知良好 `.prev` 备份、崩溃安全 `pending_release.json` / `pending_result.json` 持久化、systemd 模式启动自愈 `ReconcilePendingOnStartup`，以及内置 `--supervise` 父进程监督器（校验候选子进程真实 `ReadyMarker` PID / NATS / ADB / `host_capabilities` KV 就绪态并在崩溃或超时时自动回滚）。
- `internal/outbox/`：防崩溃本地磁盘终态 Outbox（ADR-0073 D5.2 / `07-execution-protocol` §1）：原子写入 + `fsync` + `rename` + 目录 `fsync` 持久化 `JobCompletionReport`，按确定性 `terminal_payload_digest` 做幂等与冲突校验，启动自动回放并指数退避重试直至收到围栏匹配的终局 `JobCompletionAck`（`ACCEPTED` / `IDEMPOTENT_DUPLICATE` / `STALE_EPOCH_OR_LEASE` / `PAYLOAD_CONFLICT`）。
- `internal/engine/`：V2 原生六阶段执行引擎（ADR-0073 / ADR-0061 / ADR-0069 / ADR-0048）：`1.FLASH`（跳过软件 `init_return_check` 与主机级 K-Lane 互斥）、`2.PRE_TEST`、严格位于 2→3 之间的 `4B` 基线冻结、`3.TEST_LAUNCH`（`LaunchReceipt` 活跃实证与有效时长锚点）、`4A/4B/4C` 三轨正交并行（非预期离线专项 `sys.boot_completed=1` 门禁、`power-cycle`/`aging-ddr`/`flash` 预期离线容忍与 4C 故障隔离）、`5A/5B/5C` 三分后置（8 类 `OBLIGATION_FAMILIES` 逐专项 6 值回读判定、5B 零欠账与分级 `force` 中止），以及 `UNKNOWN -> RUNNING` 围栏恢复握手。
- `internal/priv/`：ADR-0075 D3 零 CGo 提权边界核心实现，100% 继承 ADR-0037 D1–D10 全部 22 个子命令与 4 项能力标记（严格 `allow_abbrev=False` 解析器与 `selftest` 契约双向自检、逐级 `O_NOFOLLOW | O_DIRECTORY` 路径遍历与 `fwalk` 防 symlink 提权、`apply-code` `ExtraFiles` `/proc/self/fd` 非 root 降权同步、`sync-env` 控制字符拦截与退役键、`ensure-udev-rule`/`usb-authorized`/`read-kernel-log`/`usb-power`/`xhci-rebind` 及 `usbnet-*` Ed25519 验签/三项撤销屏障/`flock` 原子台账/三层防火墙与 DHCP-only `dnsmasq` 零残留关闭）。
- `cmd/stp-agent/`：零 CGo 静态单二进制 V2 Go Agent 守护进程（支持 `--version`、`--health-check`、`--readonly-topology`、`--supervise`、重启 Outbox 回放、`sync_packages` 拉包即刻刷新能力 KV、`AgentReleaseNotice` 原子切换优雅退出 75 及 `SIGINT`/`SIGTERM` 优雅停机）。
- `cmd/stp-agent-priv/`：零 CGo 静态单二进制 V2 Go 提权边界入口（仅依赖 Go stdlib 与 `golang.org/x/sys/unix`，与存量 `backend/agent/stp_agent_priv.py` 并行共存，由 `root` 独立分发、不经 `stp-agent` 自更新）。

## 本地开发与验证

```bash
cd agent-go
go vet ./...
go test -race -count=1 ./...
CGO_ENABLED=0 go build -ldflags="-s -w" -o /tmp/stp-agent ./cmd/stp-agent
CGO_ENABLED=0 go build -ldflags="-s -w" -o /tmp/stp-agent-priv ./cmd/stp-agent-priv
```
