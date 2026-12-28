# 加固 V2 端侧日志漏斗：有界读、UNISOC 硬链复用、Spool 默认配额与默认关闭（#4697 U3）

Status: implemented
Class: bug-fix

## Decision

按批次 `#4697`（`V2-Hardening-P2` 规划方案 v1.1，第 2 轮前置独立复核通过）§3 U3 与 §4.2 U3 验收清单，执行 `#4608` P2 #7 与 #4 方案 A 收口（严守零协议变更、零新增 `STP_*` 环境变量、零修改 `agent-go/cmd/stp-agent/main.go`、零顺手触碰 `#4707` 展锐归档校验）：

1. **全部 4 组（7 处）有界文件读取**：
   - 在 `agent-go/internal/logfunnel/spool.go` 新增共享 `readFileBounded(filePath, maxBytes)`（检查常规文件、`Stat().Size()` 快判与 `io.LimitReader(f, maxBytes+1)` 双重截断防增长竞态，保留 `os.ErrNotExist`，超限返 `ErrFileTooLarge`）；
   - 覆盖 `parse_mtk.go`（`ZZ_INTERNAL` 上限 `1 MiB`、`__exp_main.txt` 上限 `4 MiB`，超限安全跳过/回退）、`parse_unisoc.go`（`unievent_info` / `unievent_info.json` 复用 `maxBaselineInfoBytes = 4 MiB`，主文件非 `ENOENT` 错误不静默回退旧 `.json`）、`collector_unisoc.go`（`readLocalUniviewInfo` 同样走 `readFileBounded` 且主文件超限不静默回退旧 `.json`）及 `spool.go`（`loadIndexLocked` 读 `spool_index.json` 上限 `64 MiB`，超限 fail-closed 报错）；
   - `agent-go/internal/logfunnel/` 生产代码中已无任何裸 `os.ReadFile` 调用。
2. **UNISOC 复用目录单 tick 零拷贝放大**：
   - `collector_unisoc.go` 将 `copyDirContents` 收敛为 `linkOrCopyDirContents`（复用 `copySingleFile`），单 tick `N>1` 条发生时首条落位后其余条目优先使用同盘硬链（`hardlinkFile = os.Link`），跨盘或硬链失败时安全回退拷贝；暂存目录使用 `os.MkdirTemp(parentDir, ".unisoc-link-*")` 并在失败时由 `defer` 清理。
3. **`SpoolManager` 强制默认配额、`(dev, ino)` 去重计费、拉取前预检与未登记目录清理（严守 ADR-0076 D2.3–D2.4）**：
   - 在 `spool.go` 定义 `DefaultSpoolMaxBytes = 20 GiB`（不触碰不在本单元 scope 内的 `types.go`）；`OpenSpool(root, retention)` 默认启用该有限正配额，`SetMaxBytes` 仅接受正值（非正值钳回 `DefaultSpoolMaxBytes`，避免静默关闭配额）；新增 `MaxBytes()` / `UsedBytes()` / `HasEntry()` / `CheckQuota(estimatedBytes)`；
   - 新增 `spool_inode_unix.go`（`//go:build unix`，基于 `syscall.Stat_t` 提取 `(dev, ino)`）与 `spool_inode_other.go`（`//go:build !unix`，安全退化为非去重按条目累计），在 `OpenSpool` 重建、`Register` 准入与 `PruneExpired` 回收全链路按常规文件 `(dev, ino)` 去重统计物理占用字节（跳过符号链接与非常规文件）；共享硬链仅在最后一条引用被回收后才释放物理字节；
   - `CheckQuota` 与 `Register` 在超配额时立即触发 `pruneExpiredLocked`（未超配额时按 `30s` 节流触发），**仅删除 `VerifiedRemote && nowMs >= RetentionUntilUnixMs` 条目，严禁删除任何已登记未核验原件**；`Register` 跳过自身 `OccurrenceKey`，且先通过 `persistEntriesLocked` 原子落盘索引再提交内存计费，避免落盘失败造成内存漂移；`pruneExpiredLocked` 若中途 `os.RemoveAll` 报错仍会落盘已成功删除的条目；
   - `collector_mtk.go` 与 `collector_unisoc.go` 在拉取设备文件进 `spoolRoot` 前调用 `CheckQuota(0)`，满盘直接返回 `COLLECTOR_HEALTH_STORAGE_FULL`（包装 `ErrSpoolStorageFull`）且不发起拉盘；拉取后 `Register` 被拒时，仅在 `!alreadyRegistered` 前提下删除本次尚未登记的目录并尝试 `os.Remove(filepath.Dir(targetDir))` 回收空 `job_<id>` 父目录，严禁误删任何既有已登记目录（覆盖 `R2-C.1` UNISOC 拷贝回退第 `k` 条拒单仅清理第 `k` 条、保留 `1..k-1`）。
4. **默认开关对齐**：
   - `agent-go/cmd/stp-agent/config.go:165`（`ParseConfig`）将 `STP_LOG_FUNNEL_ENABLED` 默认值由 `true` 改为 `false`（现网 `15.201` 已显式配置 `STP_LOG_FUNNEL_ENABLED=1` 不受影响）。

## Alternatives

- **把 `DefaultSpoolMaxBytes` 放到 `agent-go/internal/logfunnel/types.go`**：否决——`types.go` 不在 `#4697` v1.1 分配的 U3 独占 Scope 内；放在 `spool.go` 同样属于 `logfunnel` 包公开常量且严守零越界。
- **在非代表条目未获 `RepresentativeUploadGrant` 时按保留期强删本地原件**：否决——违反 ADR-0076 D2.4 本地原件保护护栏与 Owner 方案 A 裁决；跨端归并确认留作 `#4697` §2 `ADR-0076 v1.2` 独立提案。
- **直接截断 `ZZ_INTERNAL` / `__exp_main.txt` / `unievent_info` / `spool_index.json` 前 N 字节**：否决——截断 `spool_index.json` 会造成索引损坏或静默丢条目，截断 `unievent_info` 与既有 `limitedBytesWriter`（`collector_unisoc.go:577-582`）超限报错语义不一致；超限返回 `ErrFileTooLarge` 更安全且语义统一。
- **让 `i == 0` 在 `N>1` 发生时也从 `tmpDir` 拷贝**：未采用——按 `#4697` §3 U3 #2 首条 `replaceDirAtomically(tmpDir, dir0)` 落位后，其余 `i = 1..N-1` 直接以 `dir0` 为源硬链（失败回退拷贝），减少一次多余目录操作，且 `i == 0` `Register` 失败时同样会清理未登记 `dir0`。

## Verification

- **修前红单测（先红后绿）**：
  - `cd agent-go && go test -v -run TestParseConfigLogFunnelEnabledDefaultFalse ./cmd/stp-agent/...` → 红：`config_test.go:14: expected LogFunnelEnabled default to be false, got true`。
  - `cd agent-go && go test -count=1 ./internal/logfunnel/...` → 红（编译期）：`hardening_u3_test.go` 引用的 `readFileBounded`、`ErrFileTooLarge`、`maxMTKZZInternalBytes`、`maxMTKExpMainBytes`、`maxSpoolIndexBytes`、`SetMaxBytes` 等新契约尚未定义。
- **修后绿单测与跨平台编译**：
  - `cd .wt/fix-4697-u3-logfunnel-spool-quota/agent-go && go vet ./... && go test -race -count=1 ./... && GOOS=darwin go build ./internal/logfunnel/...` → **全部 17 个 Go 包 `ok`（exit 0），Darwin 跨平台编译通过**。
  - 专项详细输出：`go test -v -race -count=1 -run 'TestBoundedReadsPreventOOM|TestUNISOCMultiOccurrenceHardlinkSharingAndInodeDedup|TestUNISOCMultiOccurrenceCopyFallbackPartialQuotaRejection|TestSpoolDefaultQuotaAutoPruneAndADR0076D24BothCollectors' ./internal/logfunnel/...` 与 `TestParseConfigLogFunnelEnabledDefaultFalse` → **全部子用例 PASS**（覆盖全部 4 组有界读、5 条硬链共享与逐条 prune 计费、`EXDEV` 拷贝回退第 3 条拒单仅清理第 3 条、20 GiB 默认配额、自动回收过期已核验条目、ADR-0076 D2.4 零删未核验、双采集器预检拦截与孤儿目录清理、`ParseConfig` 默认 `false` 及显式 `1` / `--log-funnel` 覆写）。
  - `git grep -n "os\.ReadFile" -- agent-go/internal/logfunnel/` → 仅命中 `uploader_test.go:72`（生产代码清零）。
- **仓库门禁（在独立 worktree 中经共享 `/home/debian13/stability-test-platform/.venv/bin/python` 执行，因 worktree 无独立 `.venv` 与 `frontend/node_modules`）**：
  - `tools/dev/check-internal-ip-leak.py --check` → `[ip-leak] 通过：5095 个文件无真实内网主机地址`。
  - `scripts/run_gates.py check:quick` → 在 `eslint` 处失败（`sh: 1: eslint: not found`，worktree 未装 `frontend/node_modules`；本 PR 未改动任何前端文件）。
  - 逐项运行 `check:quick` 中全部 15 项非前端门禁（`schema-at-head` [WARN: 未配 `DATABASE_URL` 跳过]、`env-inventory`、`ruff`、`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet`）→ **`ran=15 failed=[] skipped=['eslint', 'knip', 'openapi-drift', 'tsc']`**。
- pending：PR Required CI 6/6（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）及 draft PR 独立复核。

## Revisit

- 长期 7D 长稳运行中，99%+ 非代表日志发生永不获 `RepresentativeUploadGrant`，本批方案 A 严守 ADR-0076 D2.4 绝不删未核验原件，依赖 `20 GiB` 默认配额缓冲；跨端归并确认信号需按 `#4697` §2 推进 `ADR-0076 v1.2` 独立裁决，以释放长期运行下的非代表原件。
- `main.go:381,463` 因避让 `#4682` 冻结未改，当 `STP_LOG_FUNNEL_ENABLED=false` 时 4B 采集器不启动但仍会创建空 `evidence_spool` 目录并上报 `"log_funnel_4b"` 能力（已在 `#4697` §8 #3 留档，待 `#4682` 释放后收敛）。
- `#4707` 展锐 `uniview` 写中竞态与归档完整性校验按 `#4697#issuecomment-8146430962` 排在本单元合入 `main` 后独立承接。
