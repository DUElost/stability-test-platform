# #4697 U2：Stage B 导出执行器资源边界、防覆盖原子晋升与重定向凭据保护

Status: implemented
Class: bug-fix
Related: #4697, #4608, #4607

## Decision

承接批次 `#4697`（`V2-Hardening-P2` 规划方案 v1.1，第 2 轮前置独立复核通过）**U2** 单元，在独占 Scope（`agent-go/internal/exporter/`）内完成 4 项加固，零改动 `export_receipt` schema、零新增 `STP_*` 环境变量、零触碰 `main.go` 与 V1 冻结区：

1. **`ExtractTarZstdSafe` 实际唯一目录数上限（`extract.go`）**：
   - 新增 `DefaultMaxExtractedDirs = 10000` 与 `ExtractLimits.MaxDirs`（非正值回退默认）。
   - 新增 `ensureDirTracked`，对 `tar.TypeDir` 与 `tar.TypeReg`/`tar.TypeRegA` 父目录统一按组件逐层创建；通过 `seenDirs` 对共享目录去重，在调用 `dstRoot.Mkdir` 前严格拦截超出 `MaxDirs` 的新目录并返 `ErrArchiveLimitExceeded`（避免单次深层 `MkdirAll` 先落盘数万目录再报错），同时保持 `Lstat` 拒绝预置软链。
2. **`create_new` 同盘隐藏暂存、两段路径核验与防覆盖原子晋升（`runner.go`、`rename_linux.go`、`rename_other.go`）**：
   - `create_new` 目标不存在时不在 `targetDir` 预建目录，改为在 `ExportRoot` 下创建同盘隐藏暂存目录 `.stp-export-staging-<export_id>-*`，在暂存目录内完成切片代表落盘、`.DEC` 解包、最终 `.xls` 写入、切片 `export_receipt.json` 与顶层 `export_receipt_<export_id>.json` 写入；晋升前任何失败均由 `defer safeRemoveAllNoFollow(stagingDir)` 彻底清理，不在 `targetDir` 留半成品。
   - **Phase 3 两段路径核验**：`vendorPath` 仍携带最终 `targetFolder` 供 `RenderFinalXls` 写入超链接；新增 `mapFinalToWorkPath` 先校验 `vendorPath` 可合法映射回 `targetDir`，再映射到 `stagingDir` 对应路径并对照 `resolvedWorkRoot` 完成存在性与无软链核验（消除 `ErrPathUnreachable`）。
   - **防覆盖原子晋升**：晋升前 `os.Chmod(stagingDir, 0o755)` 与 `fsyncDir(stagingDir)`；Linux 通过 `rename_linux.go` 调用 `unix.Renameat2(unix.AT_FDCWD, src, unix.AT_FDCWD, dst, unix.RENAME_NOREPLACE)`，将 `EEXIST`/`ENOTEMPTY` 映射为 `ErrTargetConflict`（杜绝静默覆盖并发已存在的空 `targetDir`），仅底层文件系统返回 `ENOSYS`/`EINVAL` 时回退 `promoteDirNoReplaceFallback`（先 `os.Lstat` 确认不存在，非 `ENOENT` fail-closed，再 `os.Rename` 并将竞争 `EEXIST`/`ENOTEMPTY` 映射 `ErrTargetConflict`）。非 Linux 走 `rename_other.go` 的 `promoteDirNoReplaceFallback`。晋升成功后复核最终 `targetDir`、`export_receipt_<export_id>.json`、各切片 `.xls` / `export_receipt.json` 及全部 `verifiedLocals`。`tryResumeCompletedCreateNew` 幂等续传语义完整保留。
   - **跨平台边界（R2-N2）**：新增 `rename_{linux,other}.go` 后已验证 `GOOS=darwin go build ./internal/exporter/...` 通过；`extract.go` 既有依赖 `golang.org/x/sys/unix`（`O_NOFOLLOW`/`Flock`/`Fchmod`），因此 Unix 目标（Linux/Darwin）均可构建，Windows 不在 `stp-exporter` 运行目标内。
3. **多 `.dbg` 解包回退、取消传播与有界输出（`extract.go`）**：
   - 新增互斥保护的 `cappedBuffer` 与 `DefaultMaxAEEExtractOutputBytes = 1 MiB`，替换 `runAEEExtractTool` 中无界 `cmd.CombinedOutput()`，超时/非退出码报错与告警摘要均使用有界截断文本并记录 `output_truncated`。
   - `EnsureMTKDecExtracted` 多 `.dbg` 循环在每次迭代前与失败分支优先检查 `ctx.Err()` 并立即中止；遇 `ErrSymlinkRejected` 或发布阶段的 `ErrOverwriteRejected` 立即 fail-closed 返回；非取消的单 `.dbg` 损坏错误记录告警并继续尝试其余 `.dbg`，全部失败时聚合 `errors.Join(extractErrs...)` 与 `FindUniqueDecExpMain` 的 `ErrDecMissing` 返回。
4. **同族 HTTP 重定向凭据保护（`client.go`、`extract.go`，B-5 纳入）**：
   - 新增 `refuseRedirect`（返回 `http.ErrUseLastResponse`），对齐 `objstore/client.go`。
   - `NewControlPlaneClient` 在 `httpClient == nil` 时默认启用 `refuseRedirect`；当调用方传入 `CheckRedirect == nil` 的 `http.Client` 时浅拷贝并注入 `refuseRedirect`（不改写调用方结构体），杜绝 `X-STP-Exporter-Token` 跨主机泄漏。
   - `NewLoopbackHTTPClient` 默认启用 `refuseRedirect`，防止 loopback S3 预签名请求被重定向绕过。

## Alternatives

- **在 `ExtractTarZstdSafe` 中仅对 `tar.TypeDir` 计数且继续调用 `dstRoot.MkdirAll(parent)`**：弃——单条 `tar.TypeReg`（如 `d1/d2/.../d50000/f.txt`）即可绕过 `tar.TypeDir` 计数或一次性先创建全部深层目录。逐层 `ensureDirTracked` 才能严格把实际创建目录数卡在 `MaxDirs` 以内。
- **暂存目录晋升直接调用 `os.Rename(stagingDir, targetDir)`**：弃——POSIX `rename(2)` 会静默覆盖并发已存在的空 `targetDir`，破坏 `create_new` 非覆盖不变量；Linux 必须优先使用 `RENAME_NOREPLACE`。
- **只在 `NewControlPlaneClient` 为 `nil` 分支设 `CheckRedirect`**：弃——调用方传入 `&http.Client{Timeout: ...}` 或 `srv.Client()`（默认 `CheckRedirect == nil`）时仍会跟随 302 泄漏 `X-STP-Exporter-Token`。浅拷贝注入既不改写调用方对象，也确保未显式定制重定向策略的客户端默认 fail-closed。
- **在重试同 `export_id` 时主动删除所有同名 `.stp-export-staging-<export_id>-*`**：弃——若未来存在并发执行同 `export_id` 进程，主动清理其他实例的暂存目录会引入竞态；正常运行失败路径已由 `defer` 清理。

## Verification

- **先红后绿**：先新增 `agent-go/internal/exporter/u2_hardening_test.go` 覆盖 `#4697` §4.2 U2 全部 4 组反例（未实现时确认构建失败于缺失的 `DefaultMaxExtractedDirs`、`ExtractLimits.MaxDirs`、`promoteDirNoReplaceWith` 等契约符号），随后完成实现并全部转绿：
  - `TestU2ExtractMaxDirsLimit`（空目录超限、深层 `tar.TypeReg` 父目录超限、共享目录去重、非正值回退默认）；
  - `TestU2CreateNewStagingPromotionAndConflict`（中途失败清理且重试成功、Phase 3 暂存校验与晋升后路径及 `0755` 权限核验、并发预置空 `targetDir` 返 `ErrTargetConflict`、主路径 `EEXIST`/`ENOTEMPTY` 与回退路径 `ENOSYS`/`EINVAL` 覆测）；
  - `TestU2MultiDbgFallbackCancelAndBoundedOutput`（`cappedBuffer` 1 MiB 截断、5 MiB 噪声 `aee_extract` 不 OOM、首 `.dbg` 损坏回退次 `.dbg`、全损坏聚合报错、预取消与循环内取消即时中止）；
  - `TestU2HTTPClientsRefuseRedirects`（默认及调用方未配置 `CheckRedirect` 的 `ControlPlaneClient` 均拒绝 302 且零泄漏 `X-STP-Exporter-Token` 且不改写调用方对象、`NewLoopbackHTTPClient` 拒绝 302）。
- **已运行命令与结果（2026-12-28，基于 `origin/main@8570d845c`）**：
  - `cd agent-go && gofmt -l internal/exporter/ && go vet ./... && go test -race -count=1 ./... && GOOS=darwin go build ./internal/exporter/...`：17/17 Go 包 `-race` 全绿，`go vet` 通过，`GOOS=darwin` 交叉编译通过（`gofmt` 随后修复 `extract.go` 常量对齐并复核 6 个改动/新增文件 `GOFMT CLEAN`；未触碰的既有 `exporter_test.go` 保持原样）。
  - 格式化后复验 `cd agent-go && go vet ./internal/exporter/... && go test -race -count=1 -v -run TestU2 ./internal/exporter/... && GOOS=darwin go build ./internal/exporter/...`：全绿（1.094s）。
  - `check-internal-ip-leak.py --check`（使用主仓 `.venv/bin/python` 在 worktree 执行，因独立 worktree 无 `.venv` 与 `frontend/node_modules`）：通过（5095 个文件无真实内网主机地址）。
  - `scripts/run_gates.py check:quick`（使用主仓 `.venv/bin/python` 在 worktree 执行）：止于 `eslint: not found`（无 `frontend/node_modules`）；其余全部 15 项非前端 `check:quick` 门禁逐项实跑通过（`schema-at-head` 因无 `DATABASE_URL` WARN 跳过；`env-inventory`/`ruff`/`compileall`/`layering`/`orphan-models`/`gov-surface`/`ai-work`/`god-files`/`inner-imports`/`tool-contract-fixture`/`tool-manifest`/`transitions`/`proto-drift`/`sync-db-ratchet` 均绿）；`eslint`/`tsc`/`knip`/`openapi-drift` 交由 Required CI 核验。

## Revisit

- **`SIGKILL` / 宿主机掉电残留点目录（R2 C.2）**：`defer safeRemoveAllNoFollow(stagingDir)` 仅覆盖进程正常返回错误的路径；若 `stp-exporter` 在暂存阶段遭遇 `SIGKILL` 或掉电，`.stp-export-staging-<export_id>-*` 会残留在 `ExportRoot`（不影响同 `export_id` 重试成功）。后续可在存储宿主机运维巡检或维护命令中按修改时间清理过期孤儿暂存目录。
- **合并与激活边界**：本 PR 标记 `合入前复核：必须` 并保持 `draft`；合入 `main` 后仍需按 `#4697` §5 在预演机重新编译部署 `stp-exporter` 并验收 Stage B 导出链路无回归。
