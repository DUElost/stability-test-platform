# #4707 V2-U1：Go Agent V2 展锐 uniview 归档完整性校验、Settle 等待窗与 FlushFinal 收口

Status: implemented
Class: feature
Related: #4707, #4697, #4600, ADR-0062 (D2.5 / D8.2), ADR-0076 (D2.4 / D3)

## Decision

按 Issue `#4707` 规划定稿 v1.2（基线 `origin/main@0bf3b1adb`，已含 `#4711` V1-U1 与 `#4712` `#4697` U3 `15ba53216`）在 Go Agent V2 `agent-go/internal/logfunnel` 实现与 Python V1-U1（`backend/agent/contracts/evidence.py`、`backend/agent/aee/unisoc_reconciler.py`）语义同构的展锐 uniview 归档物理校验、有界 Settle 与 `FlushFinal` 收口：

- **跨语言同构校验器（`agent-go/internal/logfunnel/archive_validate_unisoc.go`）**：纯标准库实现 `ValidateUniviewArchive`，按 `os.Lstat` 物理类型分发（拒绝 symlink，不按 `.tar.gz` 后缀猜类型）。regular `*.tar.gz` 经 `compress/gzip` + `archive/tar` 逐成员读取并排空底层 gzip 流至 `io.EOF`（验证 CRC32/ISIZE，且经 `boundedDecompressReader` 限流 `2 * DefaultMaxPullBytes` = 1 GiB 防解压炸弹），至少 1 个非壳非零字节常规成员方判 `OK=true, Kind="tar_gz", Committed=true`；目录态（`001-...tar.gz/` 或无后缀 `001-.../`）递归跳过 symlink，排除与 Python 一致的 6 个壳文件名（`unievent_info`、`unievent_info.json`、`.stp_event_meta.json`、`exp_main.txt`、`exp_detail.txt`、`NOT_DUMPED_FILES_RECORD`）及 0 字节文件/空子目录后有效文件数 `>= 1` 方判 `OK=true, Kind="expanded_dir"`（目录名以 `.tar.gz` 结尾记 `Committed=true`）。不硬编码事件类型文件名白名单。
- **远端变更感知、基线排除与损坏归档隔离（`agent-go/internal/logfunnel/collector_unisoc.go`、`parse_unisoc.go`）**：
  - `UnisocEventMetadata` 透出原始 `KickDatetime` 供时间戳变体匹配；无匹配时拒绝错配他次归档，无时间戳且多候选时拒绝猜测。
  - `FreezeBaseline` 同步通过 `c.dev.List` 记录各基线目录已有归档名入 `baselineArchives[dirName]`（零拉取历史 dump）。
  - `pollOnceWithMode` 先探测 `unievent_info`（保持 `STA2 errno=13` 等 `PERMISSION_DENIED` 优先暴露），再经 `c.dev.List` 摘要（名称/模式/大小/mtime）拼入远端目录签名，使 `001-.../` 补写或改名为 `001-...tar.gz/`（`unievent_info` 不变）可被立即可感知；若 `dirName` 存在任何 `pendingSettle` 项则绝不因 `prevSig == remoteSig` 跳过。
  - `matchUniviewArchiveInDir` 排除 `baselineArchives[dirName] | seenArchives[dirName] | usedArchives`，按 `tar_gz` → `expanded_dir (Committed=true)` → `expanded_dir (Committed=false)` 排序；损坏 regular `.tar.gz` 绝不接收、绝不记入 `seenArchives`/`usedArchives`，同时间戳存在完整展开目录时自动回退。
  - `linkOrCopyDirContentsFiltered` 落单次发生 spool 目录时仅保留本次匹配的顶层归档项（排除基线、损坏与他次发生归档），同时继续沿用硬链优先 + 跨设备拷贝回退、`(dev, ino)` 去重计费、`CheckQuota(0)` 预检与 `Register` 拒单清理未登记目录（不写入 `.stp_event_meta.json`，零破坏 `#4697` U3 与 ADR-0076 D2.4）。
- **提交态优先 + 有界 Settle + `FlushFinal` 收口（`types.go`、`collector_mtk.go`、`collector_unisoc.go`）**：
  - 新增 `DefaultArchiveSettleWindow = 20 * time.Second` 与 `CollectorConfig.ArchiveSettleWindow`（`0` 取默认，`< 0` 禁用）；`MTKCollector` 行为不变。
  - 等待窗内仅允许 `Kind=="tar_gz"`（零等待）、`Kind=="expanded_dir" && Committed==true`（连续两拍目录指纹稳定）及无匹配归档候选的 `Reboot` 目录（零等待）提前发射；无后缀工作目录（`Committed==false`）在窗口内一律禁止提前落盘发射。
  - 混合同目录多发生时，已就绪兄弟项正常落 spool、记 `seenOccKeys` 并发射，pending 项不入 `seenOccKeys`、不将 `dirName` 记入 `dirProcessedSig`；窗口到期或 `FlushFinal`（Stage 5B）强制收口以保 Count/MTBF；`NormalbootOnly`、`len(toEmit)==0` 或键离开活动集合时清理对应 `pendingSettle`。
- **边界约束**：零 Protobuf 变更、零新增 `STP_*` 环境变量、零触碰 `main.go` / `config.go` / `uploader.go` / `log_funnel_v2.py` 与 V1 栈。

## Alternatives

- **沿用 V1 Python 侧向 spool 写入 `.stp_event_meta.json`**：拒绝——会突破 `#4697` U3 `hardening_u3_test.go` 的 `singleDirBytes + 128` 配额断言，且 Go V2 元数据走 `LogOccurrenceSummary` 与 `spool_index.json`。
- **仅靠 `unievent_info` `Stat64` 变更检测 + 仅靠 `replaceDirAtomically(tmpDir, dir)`**：拒绝——无法感知不改 `unievent_info` 的归档补写/改名，且会把基线/损坏/兄弟发生归档一并搬入单次发生 spool 目录。
- **为 `hardening_u3_test.go` 修改配额断言或改为多拍**：拒绝——按 v1.2 §5 预检登记判据不符，仅对以单拍无 tar 夹具测硬链/配额计费的 2 个正交用例显式设置 `ArchiveSettleWindow: -1`，严禁弱化任何 U3 断言。

## Verification

- `cd agent-go && go vet ./... && go test -race -count=1 ./...`：17/17 Go 包全绿（含 `internal/logfunnel` 1.212s，零 race，零真实 `time.Sleep`；先期一次 `go vet` 提示 `archive_validate_unisoc_test.go:311` 同值常量冗余 `||`，修正后全绿）。
- 6 组必落反例单测（虚拟时钟，零真实 `time.Sleep`）：
  - `archive_validate_unisoc_test.go`：物理类型分发矩阵（目录态 `.tar.gz/`、无后缀工作目录、6 种壳文件 + 0 字节 + 空子目录 ⇒ `meta_only`、截断 gzip / 截断 tar / 坏 CRC32 / 坏 ISIZE / 尾部垃圾 ⇒ `corrupt`、仅壳 tar.gz ⇒ `meta_only`、解压上限拒绝、文件与目录内 symlink 拒绝、missing/unsupported）、候选排序（`tar_gz` → `expanded_dir committed` → `expanded_dir uncommitted`）与损坏回退、Settle 规则与默认值。
  - `collector_test.go`：`TestUNISOCCollectorB1TimingAndRegularTarImmediateEmit`、`TestUNISOCCollectorCorruptTarFallbackAndIsolation`、`TestUNISOCCollectorThrottledNoTarTimeoutAndRebootExempt`、`TestUNISOCCollectorMixedMultiOccurrenceAndFlushFinalDrain`、`TestUNISOCCollectorReusedDirBaselineArchiveIsolationAndPendingCleanup`。
  - `hardening_u3_test.go`：全量通过（仅 2 个单拍无 tar 正交测试显式置 `ArchiveSettleWindow: -1`）。
- 静态与治理门禁（隔离 worktree 无独立 `.venv` 与 `frontend/node_modules`，经主检出 `/home/debian13/stability-test-platform/.venv/bin/python` 在 worktree 根目录实跑）：
  - `tools/dev/check-internal-ip-leak.py --check`：通过（5127 个文件无真实内网主机地址）。
  - `scripts/run_gates.py check:quick`：`schema-at-head`（WARN 跳过，未配 `DATABASE_URL`）、`env-inventory`（通过，373 个读取名）、`ruff`（All checks passed）通过后止于 `eslint`（`sh: 1: eslint: not found`，隔离 worktree 无 `frontend/node_modules`；本 PR 零前端改动）。
  - 独立补跑其余非前端 quick gates：`compileall`、`check_governance_surface.py --check --base origin/main`、`ai_work.py --self-test`、`gen_proto_v2.py --check`（字段级零漂移）、`check_transitions.py`、`check_invariant_diff.py --base origin/main` 全部通过。
- PR Required CI 6/6 结果以 PR 页面最终状态为准。

## Revisit

- 待独立复核「通过」后由 Owner 转 `ready` 合入；合入后随 Go Agent V2 构建发版生效，不自动影响当前线上 V1 栈。
- 观察（非阻塞）：`pollOnceWithMode` 为每个未跳过目录增加 1 次 `c.dev.List` 摘要调用，pending 期间每拍会拉取 `tmpDir` 以观测目录内文件增长；高频率异常设备上可结合 V2 灰度指标观察 ADB 同步往返开销。
- 观察（非阻塞）：`dirObservationFingerprint` 包含目录基名，改名本身会重置一次稳定性观测（保守多等 1 拍）。
- 回滚限制：代码回滚不影响已上传的 spool 文件与远端存储，但回滚后 V2 Go Agent 对展锐非原子写出将失去 Settle 与归档完整性校验保护。
