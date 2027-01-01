# V2-S6 U1：Go Agent 4C 运行时隔离进度、并发锁序、Raw 直传与 5B 有界排空

Status: implemented
Class: architecture
Date: 2027-01-01
Requirement: `V2-S6`（#4767 v1.2 / #4768）；来源构想 `#4523`
Related ADRs: [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md), [ADR-0075](../../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md), [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)

- **底座声明（ADR-0058 D13.2）**：U1 属「底座就绪（用户诉求未交付）」，合入不代表 `#4523` 闭环；整批 U1–U4 合入并在 `15.201` 同基线部署与发包后由独立面执行 L4。
- **前置基础**：延续 [`2026-12-14-v2-s2-u3-go-six-stage-engine.md`](./2026-12-14-v2-s2-u3-go-six-stage-engine.md) 与 [`2026-12-14-v2-s2-u2-go-nats-telemetry-exec-objstore.md`](./2026-12-14-v2-s2-u2-go-nats-telemetry-exec-objstore.md) 的六阶段骨架与 presigned objstore 客户端，不替代既有决定；本批只补齐 4C 隔离进度、锁序、Raw 直传与 5B 排空。
- **零侵入边界**：零新 DB 表/迁移、零 Protobuf 改动、零新增守护进程 `STP_*` 环境变量（`STP_CUSTOM_ARTIFACT_DIR` 仅为子进程 env 注入）、`engine.NewManager` 6 参签名与 `engine.EventSink` 2 方法集不变。

## Decision

1. **零签名破坏的可选注入与窄接口（`engine.go`、`custom4c.go`）**：
   - `ManagerConfig` 仅新增可选字段：`Custom4CKLaneLimit`（`<=0` 默认 2，独立于 `FlashKLaneLimit`）、`JobLogsRoot`、`Custom4CDrainTimeout`（默认 `90s`）、`Custom4CUploadTimeout`（单文件默认 `30s`）、`CustomArtifactUploader`（窄接口 `UploadFileRaw`，由 `*objstore.Client` 满足）、`Custom4CProgressSink`（窄接口 `PutJobCustom4C`，由 `*natsclient.Client` 满足）。
   - `Custom4CProgressSink` 未显式注入时对 `m.sink` 做类型断言回退；未注入 uploader 或 sink 不支持 `PutJobCustom4C` 时必须降级为安全 no-op。`cmd/stp-agent/main.go` 显式经 `ManagerConfig` 装配 `objClient`、`nc` 与 `JobLogsRoot = <StateDir>/job_logs`。
2. **`UploadFileRaw`（`objstore/client.go`）**：
   - `os.Lstat` 必须为非符号链接普通文件（拒目录/设备/FIFO），并在打开 FD 后复核 `f.Stat()` 与 `os.SameFile` 防 TOCTOU 换文件；大小必须落在 `1B..maxUploadBytes`（`Config.MaxUploadBytes` 默认 4 GiB 对齐 `stp_v2_object_store_max_upload_bytes`，同时强校验 `grant.MaxBytes`）；文件名经 `IsRawUploadCandidateName` 拒点文件与 `.tmp`/`.part`/`.new` 后缀（大小写不敏感）。
   - 64 KiB（`streamBufSize`）流式算原始 SHA-256，不落任何本机临时副本；PUT 使用 `rawCountingReader`（截断于声明大小、EOF 提前到达时返回 `ErrUploadSizeMismatch` 非 EOF 错误）并在 PUT 后复核 `counter.n == size` 与 1 字节增长探针，杜绝并发截断/膨胀或短读传输漏检。
   - MIME：`.hprof` 为 `application/octet-stream`，`.txt`/`.jsonl` 为 `text/plain; charset=utf-8`。`CompleteUpload` 传 `ZstdVerified: false`；仅当 `err == nil && res.Completion.Verified == true` 时调用方（`syncCustom4CStep`）才推进内存水位 `(size, mtime_ns)`；`Verified=false` 返回 `ErrUploadNotVerified`。水位仅存于内存，Agent 重启后清零并以同键幂等覆盖。
3. **单源目录与 S3 键、IPC（`custom4c.go`、`actions.go`）**：
   - `SafeCustom4CStepKey(stepID)` 输出 `<[A-Za-z0-9_-]{1,32}前缀>_<sha256(stepID) 前8位hex>`（非安全字节替换 `_`、首尾 `_-` 裁剪、空前缀回退 `step`），防碰撞且不可路径穿越。
   - `ResolveCustom4CDir(jobLogsRoot, jobID, epoch, stepID) (string, error)` 解析 `<root>/job-<id>-epoch-<epoch>/custom_artifacts/<step_key>` 并以 `0700` 创建；root 空或 `MkdirAll` 失败时回退到 `os.TempDir()/stp-agent-job-logs`，与 `ensureJobLogDir` 的 `STP_LOG_DIR` 根回退严格一致。
   - `DefaultStepExecutor.executeScript` 仅在 `sctx.Stage == WORKFLOW_STAGE_LOOP_4C_CUSTOM` 时解析/创建并注入 `STP_CUSTOM_ARTIFACT_DIR`（覆盖层注入，环境既有同名变量不得覆盖）；非 4C 阶段不解析、不创建 `custom_artifacts` 目录、不注入且从 `childEnv` 删除任何 ambient 同名变量；Manager 同步与 5B 排空调用同一 `ResolveCustom4CDir` 共用该目录，缺目录按 0 文件静默成功。
   - S3 键固定为 `custom-artifacts/{info.PlanRunID}/jobs/{job_id}/steps/{step_key}/{rel_path}`（恒用 `info.PlanRunID`，不用 `RootPlanRunID`；`PlanRunID` 同步填入 presign/complete 请求以匹配后端 run 前缀围栏），`meta.Role = RoleCustomArtifact`。
   - `$STP_LOG_DIR/custom_4c_events.jsonl` 仅作同 `(job_id, epoch)` IPC 读入摘要 `events`，永不入 S3 桶；增量读取按字节 offset 记录、跳过无 `\n` 残末行（offset 不前进，补齐后下次读取）、文件缩小（截断）时归零重读；同时状态记录上次读取的 `os.FileInfo`，每次 `Stat` 后除 `size < offset` 外若 `!os.SameFile(prevInfo, curInfo)`（`rename` 轮换产生新 inode）也立即归零重读新文件（即使新文件字节数已大于旧 offset 也不漏首行），并对环形最近事件去重、保留最近 `<=20` 条。自愈事件产物文件 `freeze_recovery_events.jsonl` 位于产物目录内，正常入桶。
4. **4C 进度隔离与 `<=16 KiB` 共享 JSON（`engine.go`、`natsclient`）**：
   - 仅 `stage == WORKFLOW_STAGE_LOOP_4C_CUSTOM` 时 `emitProgress` 不写 `m.latestProgress[jobID]` 且不调用 `PutJobProgress`（`publishLeaseKeepalive` 额外跳过 4C 快照作纵深防御）；`STP_EVENTS` JetStream `progress` 审计 Envelope 仍照常发送。`LOOP_4B_LOG_FUNNEL` 显式脚本步与 4B 采集器行为完全不动。
   - **Stage 4 纯等待续租种子（#4767 v1.2 §2.2）**：在 Stage 4 入口（`hasStage4Work == true`、启动 Stage 4 各 goroutine 之前）先计算 `offlineExpected := IsOfflineExpected(info.SpecialtyKey, cmd.GetSteps())` 与 `enforceBootGate := m.cfg.RequireBootCompleted4A && !offlineExpected && !hasBootCompletedStep(parts.monitor4A)`；当 `duration > 0 && len(parts.monitor4A) == 0 && !enforceBootGate` 时，同步调用 1 次既有 `m.writeProgressSnapshotKVOnly` 写入 `stage=WORKFLOW_STAGE_LOOP_4A_MONITOR`、`step_id="stage-4-loop"`、`outcome=STAGE_OUTCOME_RUNNING`、`msg="stage 4 loop active"`（自动携带实时 `handle.currentEpoch()` 与 `info.LeaseFencingToken`）。该方法写 `latestProgress` 与 `KV["job.<id>"]` 但不发任何 `STP_EVENTS` 信封，供既有 `runLeaseKeepalive` 周期刷新，使只认 `job.<id>` 的 `V2LeaseRenewer` 对 4C-only 作业（如 `ops` 声明式）稳定续租；4C 单拍本身仍绝不写 `latestProgress`/`job.<id>`，`len(parts.monitor4A) > 0 || enforceBootGate` 路径零行为改变。
   - `natsclient.JobCustom4CKey(jobID)` = `job4c.<job_id>`（位于既有 `KVJobProgress` 桶，前缀 `job4c` 与 `JobProgressBridge` / 租约续租监听的 `job.*` 严格不相交）；`PutJobCustom4C(ctx, jobID, payload)` 写原始 JSON 字节并校验 `jobID > 0`、非空 payload。
   - Manager 以**每作业单一 `lockCh` 聚合锁**串行化 4C tick、同步与 KV 写（单写者语义）；`PutJobCustom4C` 在锁内用 `m.eventPublishContext()`（5s、绑定 `mainRootCtx`）写入。终态 `JobCompletionReport.metrics_json` 写入 `custom_4c`（`json.RawMessage` 内嵌对象）并保留 `custom_4c_ticks`/`custom_4c_errors`；无 4C 步骤的作业不写 `custom_4c` 键、行为与基线完全一致。
   - JSON 字段与 `#4767` v1.2 §2.3 逐字段对齐（`steps` 以原始 `step_id` 为 map 键、内嵌 `step_key`；共享向量字面值已对齐真实哈希 `s4c-freeze_4cc7f758` = `SafeCustom4CStepKey("s4c-freeze")`，测试同时断言二者相等；`last_outcome` 取 `SUCCEEDED`/`FAILED`/`TIMED_OUT`/`ABORTED`；`last_metrics` 用 `json.Number` 解析保精度）。`marshalCustom4CSummaryBounded` 在深拷贝上依次裁剪 `events`（先保证 `<=20`，再丢弃最旧）、`last_metrics`、`last_message`，每步重新 `json.Marshal` 并复检 `<=16384` 字节，最终兜底精简 envelope；严禁直接切字节，保证输出恒为合法 JSON 与合法 UTF-8。
5. **锁序、5B 有界排空与六条零污染（`custom4c.go`、`engine.go`）**：
   - 锁序单向：先每作业 `lockCh`（channel token 锁，支持 `ctx` 取消获取），后主机信号量 `custom4Lanes`（ctx 可取消获取、`defer` 释放）。主机信号量只包在 `execCustom4CScriptWithLane` 内的单拍 `runTrackedStep` 子进程执行期，返回后才在同一作业锁内执行本拍 `syncCustom4CStep`（S3 上传）——慢上传绝不占主机槽；作业锁覆盖「脚本执行 + 本拍产物同步」。
   - 4C 独立循环 `runCustom4CStepLoop` 保留原立即首拍、按 `interval_seconds` 与失败指数退避（上限 `max(4×base, 1s)`）语义；脚本失败计入 `errors`/`custom_4c_errors` 与退避，上传失败只计入摘要 `upload_errors`（内部 `uploadErr`），二者互不混算；循环取消时不把取消错误计入失败统计。
   - 5B 排空位于 `if skip5B { ... } else { ... }` 分支末端（严格在 Stage 4 `loopWG.Wait()` 与 `collector.FlushFinal` 之后），仅 `!skip5B` 执行；`context.WithTimeout(collectCtx, 90s)` 总预算 + 单文件上传 deadline，只遍历已落盘文件（递归 `WalkDir`、跳过隐藏目录/符号链接/点文件/`.tmp`/`.part`/`.new`/0B，按 `rel` 字典序确定性处理，每拍增量同步限 32 文件）纯上传，绝不运行脚本。
   - 排空代码不触碰 `failureStreak4A`、`terminalStatus`、`terminationReason`、`collectDegraded`、`logStreamComplete`（`finalSeq`/`finalOccCount`）、`footprints`/`disarmResults`（5A 欠账）与 `Shutdown`；所有锁获取、主机槽获取、脚本 ctx 与上传 HTTP ctx 均可被取消（`collectCtx`/`mainRootCtx` 派生），`Shutdown` 立即取消上传而不阻断 `ShutdownGrace`。

## Alternatives

- **修改 `engine.EventSink` 增加 `PutJobCustom4C` 或修改 `NewManager` 参数**：会破坏范围外测试 fake（`memSink`、`keepaliveSink` 等）编译，违反显式硬约束；改用窄接口类型断言 + `ManagerConfig` 可选字段，未实现该接口的旧 sink 自动降级 no-op。
- **4C 复用 `KV["job.<id>"]` 或靠 `JobProgressBridge` 区分 stage**：`job.<id>` 会被 `publishLeaseKeepalive` 每 60s 重刷且 `V2LeaseRenewer` 以它为续租依据，4C 失败会染红 `stages.LOOP` 或提前标绿；独立键 `job4c.<id>` 与 `job.*` watcher 零交集。
- **4C-only 租约续租改走控制面 `V2LeaseRenewer` 读 `job4c.<id>` 或由 trigger preview 注入前置步骤**（复核方案备选 b/c）：扩展 U2 文件面到 `v2_lease_renewer.py` 违反本批严格 DAG 文件面约束；preview 强补前置脚本步会增加执行开销并改变声明式计划形态。v1.2 选择在 Agent Stage 4 纯等待入口用既有 `writeProgressSnapshotKVOnly` 播种一次 `LOOP_4A_MONITOR`/`stage-4-loop` 快照供 keepalive 刷新：只在 4C-only 纯等待路径触发、零 `STP_EVENTS` 放大、后端零改动，且不向 4C 单拍开放 `job.<id>` 写入。
- **主机信号量包住脚本执行+S3 上传**：慢 S3 上传会长期占用主机槽导致跨作业 4C 吞吐坍塌，且失去「慢上传不占主机槽」不变量；故严格拆分为作业锁内「执行段持主机槽 + 同步段仅持作业锁」。
- **每拍全量无差别上传或落盘持久水位**：无水位全量重传浪费带宽并放大 `stat_object` 竞态窗口；持久化水位在 Agent 崩溃后可能跳过未真正落桶的对象。内存 `(size, mtime_ns)` 水位兼顾增量与重启同键幂等覆盖（S3 PUT 本身幂等、14d TTL 桶生命周期兜底）。
- **16 KiB 超限时直接截断 `json.Marshal` 后的字节数组**：会产生半截字符串/半个多字节 rune/非法 JSON，击穿下游 Pydantic 解析；改为结构化字段逐级丢弃再 `Marshal` 复检。

## Verification

实际运行（worktree 基于 `origin/main@d6bac2cc0`）：

1. **Go 静态检查、全量竞态测试与静态构建**：
   - `cd agent-go && go vet ./...`：通过（exit 0；首轮曾报 2 处测试日志按值打印 protobuf 拷贝 `MessageState` 锁的告警，改为传指针后复跑通过）。
   - `cd agent-go && go test -race -count=1 ./...`：16 个包全部 `ok`（含 `engine` 10.33s、`cmd/stp-agent` 7.95s、`natsclient` 7.38s、`objstore` 1.49s）。
   - `cd agent-go && CGO_ENABLED=0 go build -o /tmp/stp-agent-u1 ./cmd/stp-agent`：通过；`go list -deps ./cmd/stp-agent | grep -E 'nats-server|testing'` 无匹配输出（grep exit 1，生产二进制不依赖 `nats-server`/`testing`）；随后 `rm -f /tmp/stp-agent-u1`。
   - 三组可回放交错专项复跑：`go test -race -count=10 -run 'TestCustom4CInterleave' ./internal/engine/` 通过（`TestCustom4CInterleave4CTickAnd5BDrain`、`TestCustom4CInterleaveJobLockAndHostSemaphore`、`TestCustom4CInterleave4CProgressAndKeepalive` 各重跑 10 次零竞态/零超时）。
2. **IP 泄露与仓库门禁**：
   - `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`：通过（5151 个文件无真实内网主机地址）。
   - `.venv/bin/python scripts/run_gates.py check:quick`：19 个门禁全部通过（`[OK] check:quick (19 gates)`，含 `gov-surface` S1–S15 与 S10 Agent Note 头校验）。注：首轮 worktree 软链主工作树陈旧 `node_modules` 时 `knip` 因缺 `openapi-typescript` 报红；改在本 worktree 独立 `npm ci`（删除软链本身后安装，主工作树未动）后复跑全绿。
3. **关键覆盖测试清单**：
   - `UploadFileRaw`：`TestUploadFileRawMIMEStreamingSHAAndNoTempCopy`、`TestUploadFileRawRejectsNonRegularZeroAndTempNames`、`TestUploadFileRawByteMismatchGrantCapAndVerifiedGate`。
   - NATS KV 隔离：`TestJobCustom4CKeyAndPutJobCustom4CIsolatedFromJobWildcard`（embedded NATS 上验证 `job.*` watcher 不收 `job4c.101`）。
   - 契约与不变量：`TestCustom4CZeroSignatureBreak`、`TestCustom4CSharedVectorFieldAlignment`、`TestCustom4CSummary16KiBTrimmingKeepsValidJSONAndUTF8`、`TestCustom4CWatermarkAdvancementRestartAndIPC`、`TestCustom4BExplicitScriptStillWritesProgress`、`TestCustom4CSixZeroPollutionInvariants`、`TestCustom4CDoesNotBlockShutdownGrace`。
   - 执行器与守护进程装配：`TestScriptCompatCustomArtifactDirFallbackAndSingleSource`、`TestDaemonStage4CUsesConfiguredUploaderAndNATSForIsolatedProgressE2E`。

### 第 2 轮返修验证（#4767 v1.2 / D13.5 公告 `8277177019` / 复核 `#4772#issuecomment-8276964282`）

按派单顺序实际执行（worktree `.wt/v2-s6-u1-go-4c-runtime`，分支 `feat/v2-s6-u1-go-4c-runtime`）：

1. `cd agent-go && go vet ./... && go test -race -count=1 ./...`：PASS（exit 0，16 个包全 `ok`；其中 `engine` 12.050s、`cmd/stp-agent` 7.614s、`natsclient` 4.598s）。
2. `cd agent-go && go test -race -count=5 -run 'TestCustom4OnlyStage4LeaseKeepalive|TestCustom4CIPCRenameRotationSameFileDetection|TestCustom4C5BDrainSkipVsNoSkipDiscrimination|TestCustom4CInterleave' ./internal/engine`：PASS（exit 0，9.947s，5 轮全绿零竞态）。
3. `cd agent-go && CGO_ENABLED=0 go build -o /tmp/stp-agent-u1-r2 ./cmd/stp-agent && go list -deps ./cmd/stp-agent | grep -E 'nats-server|testing' || true`：块 exit 0；另行严格核对 `go list -deps ./cmd/stp-agent | grep -E 'nats-server|testing'` 输出为空且 grep exit 1（零依赖匹配）；已 `rm -f /tmp/stp-agent-u1-r2`（exit 0）。
4. `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`：PASS（5151 个文件无真实内网主机地址）。
5. `.venv/bin/python scripts/run_gates.py check:quick`：PASS（`[OK] check:quick (19 gates)`）。
6. 变异反向验证（精确 `Edit` 改入/`-count=1` 跑测/精确 `Edit` 还原，每次还原后核对 3 个生产文件 `git diff` sha256 与改前完全一致，恢复后 `-race` 复跑转绿）：
   - `M_seed_no_stage4_seed`（去掉 Stage 4 纯等待种子条件）：`TestCustom4OnlyStage4LeaseKeepalive/ops_*` 报 `PutJobProgress got 0` 超时失败（exit 1）——精准复现第 1 轮缺陷；
   - `M4_drain_also_in_skip5B_branch`（把 `drainCustom4CArtifacts` 复制进 `if skip5B` 分支）：`TestCustom4C5BDrainSkipVsNoSkipDiscrimination/skip5B_true_even_with_live_collectCtx_never_uploads` 报 `inDrain=true drainCalls=1` 失败（exit 1）——证明已修复第 1 轮 M4 无区分力问题；
   - `M_ipc_no_samefile_check`（去掉 `!os.SameFile` 判据）：`TestCustom4CIPCRenameRotationSameFileDetection` 报期望 9 条实得 5 条失败（exit 1）；
   - `M_env_all_stages`（去掉 `STP_CUSTOM_ARTIFACT_DIR` 的 4C stage 条件）：`TestScriptCompatSharedJobLogDirAcrossSetupAndTeardownNetwork` 与 `TestScriptCompatCustomArtifactDir4COnlyAcrossStages` 报非 4C 创建 `custom_artifacts` 目录失败（exit 1）。

## Revisit

- 若 U2/U4 联调发现 `custom_4c_events.jsonl` 行格式或 `events[].event` 命名需要扩展字段（如附加 `metrics` 子对象），必须同步更新 `#4767` §2.3 共享向量、本摘要结构与 U2 `Custom4CJobSummaryOut`/`Custom4CStepSummaryOut` 后再改实现。
- 若 4C 步骤 `timeout_seconds`（生产上限 1800s）或单文件 `UploadTimeout` 在真机大 `.hprof`（100MB+）上出现常态超时，应优先基于 L4 实测调整 `ManagerConfig` 默认阈值或脚本内重试粒度，不得放宽 5B 90s 总预算与六条零污染不变量。
- 若控制面后续把 `job_progress` KV 桶 TTL 从 24h 调短至低于 4C 观测窗口，需评估 `job4c.<id>` 桶参数与 `metrics_json["custom_4c"]` 的互补合并策略（归 `#4767` U2 `monitoring_v2` 合并逻辑重议）。
