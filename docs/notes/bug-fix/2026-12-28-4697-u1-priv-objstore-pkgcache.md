# #4697 U1：Go Agent 提权 wrapper、bootstrap/锚点守卫、objstore 与 pkgcache 原子替换安全加固

Status: implemented
Class: bug-fix

## Decision

承接 `#4697`（规划方案 v1.1）U1（M1，`#4607` P2 #7、#9），严守 ADR-0037 D3/D6 与 §4 不变量，零新增 `STP_*` 环境变量、零 Protobuf/DB 迁移变更、零改动 `cmd/stp-agent/main.go` 与 `#4689` V1 冻结区：

1. **`stp-agent-priv` bootstrap 与提权边界硬化（`agent-go/internal/priv/`）**：
   - `DefaultRuntime().VisudoBin` 固定为 `DefaultVisudoBin = "/usr/sbin/visudo"`，`visudoCheck` 移除 `exec.LookPath("visudo")` 与缺失即返回 `nil` 的 fail-open 分支，改为校验目标为常规文件（`isRegularOrResolvedFile`）后执行 `visudo -cf`，缺失、不可执行（`ExecErr`）、非零退出或超时（`TimedOut`）一律 fail-closed 返回 `PrivError`（退出码 2 + `STP_AGENT_PRIV_ERROR`）。
   - `cmdBootstrap` 先过锚点守卫 `rejectAnchorDrift`，再在 `SudoersDir` 内以 `O_WRONLY|O_CREATE|O_EXCL` 创建 `0440` 临时候选文件写入待装 sudoers 内容，`visudo -cf <tmp>` 通过后才写 `confPath`（`atomicWrite` 0644）并 `os.Rename` 已校验候选到正式 `sudoersPath`（确保安装的正是通过校验的字节）；`defer os.Remove(tmpSudoersPath)` 在所有失败路径清理临时文件、成功 rename 后为空操作。`visudoCheck` 不再自行 `os.Remove` 入参路径。
   - 名称校验收紧为 `isValidName`（`reName` 首字符限定 `[A-Za-z0-9_]`，并显式拒绝含 `..`、前导 `-`/`.` 及 sudoers 保留字 `ALL`），覆盖 `cmdBootstrap`（`--user`/`--group`/`--service`）、`syncEnvInDir`（overrides/retired keys）与 `loadConf`（`AGENT_USER`/`AGENT_GROUP`/`SERVICE_NAME`）全部 4 处消费点，合法名称与常规环境变量键行为不变。
   - `rejectAnchorDrift` 与 `loadConf` 统一经 `openConfRegularNoFollow`（`unix.Open` 带 `O_RDONLY|O_NOFOLLOW|O_CLOEXEC` + `unix.Fstat(fd)` 检查 `S_IFREG`）+ 同一 `fd` 上 `readBoundedFD`（上限 `MaxEnvPayloadBytes` = 64 KiB）+ `parseKVConf` 解析，消除 `os.ReadFile`/`unix.Stat` 跟随软链与 stat/read 间 TOCTOU。`rejectAnchorDrift` 仅 `errors.Is(err, os.ErrNotExist)` 视作首次安装，`ELOOP`（含悬空软链）、`EACCES`、非普通文件等一律 fail-closed；`loadConf` 的属主（`ConfTrustedUID`）与 `0o022` 非可写检查均在同一 `fd` 的 `Fstat` 结果上完成。
   - 全部 5 处 root `RunCmd`（`core_cmds.go` 的 `visudo`、`rsync`、`systemctl restart` 与 `hardware_cmds.go` 的 `udevadm control --reload`、`udevadm trigger`）补齐显式最小环境 `PrivilegedCmdEnv`（`LC_ALL=C`、`PATH=/usr/sbin:/usr/bin:/sbin:/bin`，副本传入）与正 `Timeout`（分别 30s / 300s / 60s / 30s，systemctl restart 考虑 unit `TimeoutStopSec=30` 设 60s），`rsync` 的 `ExtraFiles` fd 传递与非 root `DropUID/DropGID` 保持不变。
2. **`objstore` 重定向与字节上限（`agent-go/internal/objstore/client.go`）**：
   - `cpClient` 默认 `CheckRedirect` 返回 `http.ErrUseLastResponse`（与既有 `dataClient` 一致），302 等重定向不再跟随，`doControlPlaneJSON` 将其作为非 2xx 返回 `HTTPStatusError`，杜绝自定义头 `X-Agent-Secret` 被 Go 默认重定向策略跨主机转发。调用方注入 `ControlPlaneClient` 且未设置 `CheckRedirect` 时，复制一份 client 副本设置相同 `CheckRedirect`（不原地修改调用方结构体）；调用方显式自定义 `CheckRedirect` 时尊重其策略。
   - 下载上限下沉到 `GetStream`（`DownloadFile` 与 `updater` 直接调用 `GetStream` 均自动受保护）：新增 `Config.MaxDownloadBytes`（`<= 0` 用默认 `DefaultMaxDownloadBytes = 4 GiB = 4294967296`，与控制面 `stp_v2_object_store_max_upload_bytes` 对齐），`Client.maxDownloadBytes` 保存生效值。先检查 `Content-Length > maxBytes` 提前拒绝，再经 `copyBounded` 最多向 `dst` 写入 `maxBytes` 字节后探测 1 字节判定是否超限（精确等于上限且流结束则正常通过；超限返回 `ErrObjectTooLarge`，绝不向 `dst` 写入第 `maxBytes+1` 字节）。`DownloadFile` 既有 `defer` 清理临时文件与成功后 `cleanup=false` 语义不变，超限时 `destPath` 不存在或保持原内容。
   - `DecompressZstd` 公开签名 `(ctx, src, dst) (int64, error)` 不变，委托给默认上限（4 GiB）的新增 `DecompressZstdLimited(ctx, src, dst, maxBytes)`，复用 `copyBounded` 限制解压输出字节，超限时立即中止解码并返回 `ErrObjectTooLarge`。
3. **`pkgcache` 跨平台无空窗原子替换（`cache.go`、`swap_linux.go`、`swap_other.go`）**：
   - 新增平台拆分 `swap_linux.go`（`//go:build linux`）与 `swap_other.go`（`//go:build !linux`），统一提供 `exchangeDirsAtomic(a, b string) error`。Linux 调 `unix.Renameat2(unix.AT_FDCWD, a, unix.AT_FDCWD, b, unix.RENAME_EXCHANGE)`；非 Linux 返回 `syscall.ENOSYS`。
   - `atomicSwapDir` 委托 `atomicSwapDirWith(..., exchangeDirsAtomic)`：`destDir` 不存在（首装）时仍直走 `os.Rename(tmpDir, destDir)`；`destDir` 已存在时优先走 `exchangeFn(tmpDir, destDir)` 原子交换，交换成功后因原 `destDir` 内容被换入 `tmpDir` 且调用方随后置 `cleanupExtract = false`，在 `atomicSwapDirWith` 内显式 `os.RemoveAll(tmpDir)` 清理旧目录（闭合 R2-N3），随后 `syncDir(parentDir)`。
   - 仅在交换返回 `ENOSYS` 或 `EINVAL` 时回退原两步 `backupDir` 交换（含失败尽力恢复 `destDir` 与清理 `backupDir`、`syncDir`）；非 Linux 因 `exchangeDirsAtomic` 返回 `ENOSYS` 自然走同一安全回退。其余错误（如 `EACCES`、`EXDEV`）直接报错，不盲目回退非原子窗口。`.stp-verified` 由解包后预写入并 fsync 的 `tmpDir` 原样换入，内容完整。

## Alternatives

- **保留两步 `Rename` 备份交换作为默认路径**：放弃。两次 rename 之间存在 `destDir` 短暂不存在的窗口，实测并发读者在基线单测中观测到上百次 `ENOENT`（151–657 次不等）；`RENAME_EXCHANGE` 单次系统调用原子交换彻底消除主路径窗口，保留两步交换仅作 `ENOSYS`/`EINVAL` 回退。
- **`cpClient` 跟随重定向但跨主机剥离 `X-Agent-Secret`**：放弃。控制面 `/api/v2/artifacts/*` 正常响应无重定向需求，且剥离名单容易漏掉未来新增敏感头；直接 `http.ErrUseLastResponse` 与既有 `dataClient` 策略一致且零泄露面。
- **下载/解压上限设得比 4 GiB 小或硬编码固定值**：放弃。控制面 `stp_v2_object_store_max_upload_bytes` 默认 4294967296（4 GiB），小于该值的客户端默认上限会误伤合法固件大包；因此默认对齐 4 GiB，同时给 `Config.MaxDownloadBytes` / `DecompressZstdLimited` 提供显式更小上限的覆盖入口。
- **修改 `DecompressZstd` 公开签名增加 `maxBytes` 参数**：放弃。方案要求保持公开签名兼容，采用方案允许的 `*Limited` 辅助函数承载自定义上限，原函数按 4 GiB 默认有界上限委托。
- **在 5 处 `RunCmd` 保留 `os.Environ()` 或仅传部分继承变量**：放弃。root 子进程继承调用方环境会扩大环境注入面（如 `LD_PRELOAD`、`BASH_ENV`、代理变量），最小 `LC_ALL` + `PATH` 与既有 `KernelLogEnv`/`USBPowerEnv` 收口模式一致。
- **给 `exchangeDirsAtomic` 失败全部兜底回退两步 rename**：放弃。`EACCES` 等真实权限/IO 错误若静默走两步 rename，非原子窗口反而被无原则启用；仅内核/文件系统不支持 `RENAME_EXCHANGE` 的 `ENOSYS`/`EINVAL` 允许回退。

## Verification

全部命令在基于 `origin/main@8570d845c` 的独立 worktree（`fix/4697-u1-priv-objstore-pkgcache`）执行；未触碰生产库、未部署、未运行真实 root bootstrap。

- **先红后绿（基线红在未改生产代码的独立 worktree 采集）**：
  - `go test -count=1 ./internal/priv/ -run 'TestU1'`：退出码 1，`TestU1DefaultRuntimeVisudoBinAbsolute`、`TestU1BootstrapVisudoMissingFailClosed`、`TestU1BootstrapVisudoRejectsAndExecErrorFailClosed`、`TestU1BootstrapHappyPathWritesAfterVisudo`、`TestU1NameValidationRejectsReservedAndUnsafe`、`TestU1SyncEnvRejectsUnsafeKeys`、`TestU1RejectAnchorDriftAndLoadConfNoFollow`、`TestU1AllFiveRootRunCmdHaveEnvAndTimeout` 全部因原缺陷行为失败。
  - `pkgcache` 并发测试 `TestU1AtomicSwapDirConcurrentReadersNoENOENT`：基线上失败，报告 `concurrent readers observed ENOENT ... times during package swap`（三次独立基线运行分别观测 151、182、657 次）。
  - `objstore` / `pkgcache` 依赖新增 API（`MaxDownloadBytes`、`DefaultMaxDownloadBytes`、`ErrObjectTooLarge`、`DecompressZstdLimited`、`exchangeDirsAtomic`、`atomicSwapDirWith`）的测试在基线上按预期编译失败（符号未定义）。
- **变异自证（mutation testing，完整仓临时 worktree 内逐项变异-跑测-恢复，共 13 项全部 KILLED）**：覆盖名称校验、visudo 缺失 fail-open、visudo 错误被忽略、锚点漂移全吞错、`O_NOFOLLOW` 移除、rsync 去 `Env/Timeout`、默认与注入 `cpClient` 去 `CheckRedirect`、`GetStream` 无界复制、`DecompressZstd` 无界复制、交换后漏删 `tmpDir`（R2-N3）、任意交换错误都回退、禁用 `RENAME_EXCHANGE` 全走两步交换，均精确触发对应测试 `--- FAIL`（非编译错误）。变异前后干净副本 `go test -race` 均绿。
- **实现后 Go 门禁**：
  - `cd agent-go && go vet ./...`：退出码 0。
  - `cd agent-go && go test -race -count=1 ./...`：退出码 0，全部 16 个包 `ok`（含 `cmd/stp-agent-priv` 与 `internal/priv` parity 契约测试）。
  - `cd agent-go && GOOS=darwin go build ./internal/pkgcache/...`：退出码 0；另验证 `GOOS=darwin go build ./internal/objstore/...` 与 `GOOS=darwin go vet ./internal/pkgcache/...`（含测试文件跨编译）均退出码 0。
- **通用仓门禁**：
  - `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check`：退出码 0（`[ip-leak] 通过：5095 个文件无真实内网主机地址`）。
  - `./scripts/project_python.sh scripts/run_gates.py check:quick`：退出码 0，`[OK] check:quick (19 gates)`。注：首次运行 `knip` 因本机主检出陈旧 `frontend/node_modules` 缺少 `package.json` 已声明的 `openapi-typescript` 而报环境性失败（本变更零前端改动）；将本 worktree 未跟踪软链 `frontend/node_modules` 指向 lockfile 字节一致且含 `openapi-typescript` 的另一 worktree `node_modules` 后重跑 19/19 全绿，主检出 `node_modules` 未做任何改动。

## Revisit

- `backupDir` 两步回退路径在 `ENOSYS`/`EINVAL` 文件系统上仍存在理论 `ENOENT` 窗口，这是内核/文件系统缺少 `RENAME_EXCHANGE` 时的固有限制；若未来目标环境普遍不支持 `RENAME_EXCHANGE` 且读侧要求绝对无空窗，需改为 fd/openat2 句柄寻址而非路径读取。
- `cmdSelftest` 仍用 `unix.Stat(rt.WrapperPath)` 对齐 V1 Python（规划方案 §8.1 已记录，留待后续统一评估）；`visudoCheck` 对 `VisudoBin` 的检查为常规文件校验，若未来需要锚定 root 属主非 group/other 可写二进制信任检查，可参照 `requireTrustedUSBNetBinary` 模式扩展。
- `objstore` 的 `Config.MaxDownloadBytes` 为 Go 结构体配置项（非环境变量），`updater` 等既有调用方仍走 4 GiB 默认；若后续特定下载场景需更小配额，可在对应调用方显式注入 `Config.MaxDownloadBytes`（本批不改 `main.go` / `updater`）。
