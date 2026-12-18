# Agent Note: V2-S3-U1 Go Agent 单轨 4B 实时日志漏斗、本地原件保护与预签名代表直传

Status: implemented
Class: feature
Date: 2026-12-17
Related: [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)、[ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md)、[ADR-0062](../../adr/ADR-0062-device-log-dedup-before-upload.md)、`agent-go/internal/logfunnel/`

## Decision

落地竖切 3 第一单元（`V2-S3-U1`），将 `V2-S2` 预留的 `engine.LogCollector` 接口升级为生产级双平台原生 Go 端侧单轨 4B 日志漏斗与代表直传执行器（零 CGo、零 NFS/CIFS 挂载）：

1. **端侧单轨采集与严格基线冻结（`agent-go/internal/logfunnel/`）**：
   - `PlatformRoutingCollector` 在「阶段 2 完成 → 阶段 3 启动前」单次 `getprop` 探测设备平台与 `build_version`（传输/权限错误直接透传，避免瞬态 ADB 失败误把 UNISOC 路由至 MTK；仅属性为空时 fail-open 至 MTK；缺失 `build_version` 返回空串不伪造 `"unknown"`，对齐 ADR-0077 D2 `#4417`）；
   - `MTKCollector` 冻结 `/data/aee_exp/db_history` 与 `/data/vendor/aee_exp/db_history` 基线行集（根治 `#3936`/`#4033`），直接执行 `cat <path>` 消除 POSIX `[ -e ]` 对父目录 `EACCES` 静默致盲（`#3786`），按 `backend/agent/contracts/occurrence_key.py` 长度前缀 SHA-256 公式（含完整 `db_path`、原文时间戳 `aee_ts` 与 `raw_event_type`）生成发生键防止 `db.NN` 回绕与 system/vendor 槽位碰撞；4B 轮询增量 `db.*` 目录经原生 ADB 5037 `Sync` 安全递归拉取（跳过符号链接、安全备份回滚重命名），解析 `ZZ_INTERNAL` 与 `__exp_main.txt`（3 行前瞻）与 `aee_metadata.py` 1:1 对齐；
   - `UNISOCCollector` 仅扫描唯一权威根 `/data/ylog/uniview_exception`（shell 回退直调 `ls -1p` 仅收目录并真实暴露 `EACCES`），按远端 `unievent_info` 内容签名（`size+mtime+hash`）与多发生列表解析支持 `#2010` 复用目录追加新崩溃与写中竞态重试（批次内对同文件重复发生键去重），统一经 `isNotFoundError` / `isPermissionDeniedError` 识别真实 `adb.Client` 的 `os.ErrNotExist`、`os.ErrPermission` 与 `STA2` 内核 `errno=13`/`errno=1`（确保缺失目录早退、`unievent_info.json` 兼容回退及权限拒绝精确分类），并严格过滤 `#2083` 正常重启 `normalboot`；
   - 风险分级严格遵循 ADR-0045 D2/D4 与 `classify_single_event_risk_level`（无规则命中返回 `RISK_LEVEL_UNKNOWN`，绝不折叠为 `B`）；区分瞬态离线抖动（恢复在线且 `FlushFinal` 干净通过后回切 `COLLECTOR_HEALTH_OK` 与 `Complete=true`）与不可恢复丢件/持久盲态（`permanentLoss` 保持 `Complete=false`）；权限拒绝与磁盘满通过 `HealthError` / `engine.HealthStatusCarrier` 显性上报（`#3786`）。
2. **本地原件保护护栏与流式 `tar.zst` 代表直传（`spool.go` / `uploader.go`）**：
   - `SpoolManager` 持久化原子 `spool_index.json`（`0700`），且在发送 `LogOccurrenceSummary` 之前先登记本地原件目录；`PruneExpired` 严格要求 `VerifiedRemote == true && now >= RetentionUntilUnixMs`，未获远端核验的原件永不删除（ADR-0076 D2.4 / ADR-0062 I4）；
   - `RepresentativeUploader` 接入 `cmd/stp-agent` 处理 `Envelope_RepresentativeUploadGrant`：校验 `host_id`、过期时间、`ValidateObjectKey` 与 `max_bytes`（硬上限 4 GiB 防溢出），纯 Go `archive/tar` + `klauspost/compress/zstd` 打包并自校验 zstd 完整性，经 `objstore.PutStream` 无控制面凭据直传预签名 URL，成功与失败均向 `stp.events.host.upload_receipt.<enc_host>` 发布 `Envelope_RepresentativeUploadReceipt` 支撑控制面候选顺位切换。
3. **引擎 4B/5B 闭环水线加固（`agent-go/internal/engine/`）**：
   - 新增可选接口 `CollectorEmitterAware`，在 `FreezeBaseline` 前注入围栏化 `emitHealth`/`emitOcc`，保证阶段 5B `FlushFinal` 排空尾段异常时与 4B 共用单调 `stream_seq` 与计数；
   - `publishLogOccurrence` 增加有界 3 次退避重试，重试耗尽时强制将 `JobCompletionReport.LogStreamComplete` 置为 `false`（fail-closed 水线，杜绝丢摘要却误判收敛）。

## Alternatives

1. **继续在 Go Agent 内经 `os/exec` 调 Python `reconciler.py` + `unisoc_reconciler.py`**：不采用。会保留单机几十台设备下 Python 多线程/进程内存占用与拉取并发抖动，且违背 ADR-0075/ADR-0076 单二进制 Go 原生 ADB 5037 与零挂载设计目标。
2. **在 Agent 侧直接按 `signature` 丢弃重复原始目录**：不采用。跨设备全局去重视图仅控制面 PG 掌握，且主代表上传失败时需顺位切换其他候选发生；全量先落本地 HDD Spool + 仅代表经预签名直传兼顾 96%+ 流量压缩与原件可恢复性。
3. **直接修改 `engine.LogCollector` 签名增加 `FlushFinal` 回调参数**：不采用。通过可选 `CollectorEmitterAware` 接口保持既有 `NoopCollector` 与单测桩零破坏兼容。

## Verification

- `agent-go` 全量 `go vet ./...` 与 `go test -race -count=1 ./...`（含新增 `internal/logfunnel` 解析/原件保护/MTK&UNISOC 采集/真实 `adb.Client` TCP 5037 Sync 互操作测试/预签名直传测试、`internal/engine` 权限健康态与 fail-closed 水线测试、`cmd/stp-agent` 嵌入式 NATS `RepresentativeUploadGrant` 端到端测试）；
- `CGO_ENABLED=0 go build ./cmd/stp-agent` 零 CGo 静态二进制与生产依赖图检查（确认无 `nats-server` 测试依赖泄漏）；
- 仓库静态门禁：`gen_proto_v2.py --check`、`check-internal-ip-leak.py --check`、`check_governance_surface.py`、`check_transitions.py`、`ruff`、`compileall`。

## Revisit

- 竖切 3 单元 `V2-S3-U2`（控制面消费器）落地后，将在 `8.31` 真实 MTK (`MLD-NX2`) 与 UNISOC (`P532AA`) Android 16 实机上执行 `V2-S3-U5` 全链路预演，核验真实 `db_history` / `unievent_info` 拉取与 SeaweedFS 4.57 预签名 `tar.zst` 直传。
- 当 `PruneExpired` 需要后台周期调度清理已核验且超期原件时，在后续单元接入可配置周期回收协程与磁盘水位观测。
