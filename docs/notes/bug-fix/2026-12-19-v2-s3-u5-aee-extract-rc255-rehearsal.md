# Agent Note: V2-S3-U5 预演场双真机全链路验收与 MTK `aee_extract` `rc=255` 四重产出实证对齐

Status: implemented
Class: bug-fix
Date: 2026-12-19
Related: [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)、[ADR-0077](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)、backend/agent/contracts/evidence_layout.py、backend/agent/evidence_uploader.py、agent-go/internal/exporter/extract.go

## Decision

在 V2 预演宿主机上以 **MTK（`MLD-NX2-16-261208V150`）+ UNISOC（`P532a-16-261215V217`）双真机** 串联实测 `V2-S3-U1..U4` 全链路（零挂载 SeaweedFS + NATS JetStream + Go `stp-agent` 4B 漏斗 + 控制面异步消费与 A 段冻结 + 本机 Go `stp-exporter` B 段导出 + 真实原厂 `aee_extract`）时，实机暴露了一项仅在真实 MTK `.dbg` 与原厂二进制下才会触发的边界：

- 真实 MTK 原厂 `aee_extract` 在完整解密并写出 14 MiB `*.DEC/`（含合法非空 UTF-8 `__exp_main.txt`）后仍会返回退出码 `255`（`-1`），导致 `agent-go/internal/exporter/extract.go::runAEEExtractTool` 仅按 `err != nil` 提前判失败。
- 本次按 V1 已有契约 `backend/agent/contracts/evidence_layout.py::resolve_valid_aee_extract_exp_main`（`#4199 v1.2 B11-U5 / v1.3 B11-U6`）在 Go 侧补齐 1:1 等价的四重产出实证 `resolveValidAEEExtractDecDir`：
  1. 优先校验 `<workDir>/<dbgName>.DEC` 为普通非符号链接目录，仅在 `os.ErrNotExist` 时回退校验唯一普通 `*.DEC` 目录且零 `*.DEC` 符号链接（非 `ENOENT` 错误直接收口为 `ErrDecMissing`）；
  2. 遍历整个 `*.DEC` 树拒绝任何符号链接（`ErrSymlinkRejected`），且将不可读/无权限（`chmod 000`）等非符号链接 I/O 错误统一收口为 `ErrDecMissing`（对齐 `#4199 v1.3 B11-U6`），配合不跟随符号链接的 `safeRemoveAllNoFollow` 恢复目录权限并彻底清理临时 `workDir`；
  3. 以 `O_NOFOLLOW` 流式校验 `__exp_main.txt`（64 KiB 固定缓冲、无 16 MiB 体积上限，跨块处理多字节 UTF-8），要求 `size > 0`、合法 UTF-8 且非纯空白文本；
  4. `runAEEExtractTool` 对 `runErr` 与 `verifyErr` 均以 `%w` 保留错误链确保 `rc=255` 与 `rc=0` 走同一 `classifyErrorCode` 分类；`rc != 0` 且四重实证通过时输出 `slog.Warn("aee_extract_nonzero_rc", ...)` 并按 UTF-8 rune 边界安全截断输出摘要。
- 执行语义：进程取消（`ctx.Err() != nil`）、单次调用超时（`tCtx.Err() != nil`）或非 `*exec.ExitError`（如工具缺失/无执行权限）一律立即 fail-closed；对 `rc == 0` 及非零退出码（含 MTK 原厂 `rc=255`）均统一以四重产出实证裁决——既兼容原厂 `rc=255` 满产出，也杜绝 `rc=0` 但空/乱码/符号链接半成品蒙混过关。

## Alternatives

1. **在 `runAEEExtractTool` 中特判 `exitCode == 255` 直接放行而不做四重产出校验**：不采用。`rc=255` 同样可能出现在 `.dbg` 损坏或磁盘满的真失败场景，放宽退出码必须与四重产出实证绑定，且 `rc=0` 同样不得绕过实证校验。
2. **仅要求 Agent 在上传前完成 `.dbg` 预解包，放弃 `stp-exporter` 本机补解**：不采用。ADR-0076 D4 允许过渡期原件直传并在存储宿主机按需单并发 `flock` 补解，补齐与 V1 `#4199 B11-U5` 等价的实证口径可无缝兼容真实 MTK 原厂工具。

## Verification

- **Go 单元与竞态测试**（`agent-go`）：
  - `go vet ./...` → 通过
  - `go test -race -count=5 ./internal/exporter ./cmd/stp-exporter`（含新增 5 组 `TestRunAEEExtractToolRC255AndFourFoldOutputVerification` 子用例：rc=255 满产出通过、rc=255 无产出拒收、rc=0 空白 `__exp_main.txt` 拒收、rc=0 非 UTF-8 拒收、rc=0 树内符号链接拒收）→ 5/5 全绿
  - `go test -race -count=1 ./...` → 全仓 16/16 包通过
  - `CGO_ENABLED=0 go build -trimpath ./cmd/stp-exporter` 及生产依赖图零 `nats-server`/`testing` 核验 → 通过
- **V2 预演宿主机双真机端到端全链路实测（`V2-S3-U5`）**：
  - Phase 1（未 `adb root` MTK `user` 真机）：Go `stp-agent` 实报 `COLLECTOR_HEALTH_PERMISSION_DENIED`，控制面落库 `health_alert_active=True` 并以 HTTP 409 `delivery_freeze_requires_gap_confirmation` 阻断无确认冻结（`#3786` 实机实证）；
  - Phase 2（`adb root` 后 MTK + UNISOC 双真机并行）：原生 ADB TCP 5037 遥测直写 NATS KV，双机冻结基线排除历史目录与 UNISOC `normalboot`（`#2083`），4 条发生经 PG 实时去重合并为 2 组（每组 `Count=2, DeviceCount=1`），每组仅上传 1 份代表 `.tar.zst`（MTK 2,027,091B 真 `.dbg` 归档 + UNISOC 9,188B 归档）直传同机 SeaweedFS 并通过 `stat_object` 核验 `VERIFIED`，本地 outbox 收到 `TERMINAL_ACK_ACCEPTED` 归零；
  - Phase 3（零挂载 A 段冻结，未设 `STP_AEE_NFS_ROOT`）：48.2ms 完成冻结落 `stp-evidence` 对象存储，双切片 15 列预览 `.xls` 与 5 页签复核工作簿均验签下载通过；
  - Phase 4（本机 `stp-exporter` B 段导出，修复 `rc=255` 后复跑）：6.36s 完成回环 SigV4 拉取、`os.OpenRoot`+`O_NOFOLLOW` 安全解压、调用真实 MTK `aee_extract` 解出 `db.98.JE.dbg.DEC/__exp_main.txt`（UNISOC 跳过 `aee_extract`）、回调 `render-final-xls` 写入隔离目录双份 15 列同源 `xlwt` 终稿 `.xls` 与 `export_receipt.json`，原子推进 `PENDING_EXPORT → EXPORTED`（幂等重放 200 / 换目录冲突 409 均实测通过）。
- **仓内治理与安全门禁**：`check-internal-ip-leak.py --check`、`check_governance_surface.py`、`check_invariant_diff.py`、`gen_proto_v2.py --check` → 全部通过。

## Revisit

- 竖切 3 全部代码单元（`V2-S3-U1..U4`）及预演场双真机全链路实测（`V2-S3-U5`）均已闭环；本补丁 PR 合入后即可正式转入竖切 4（`V2-S4`：前端六阶段工作台与根树交付页 UI 及 V1 遗留收敛）。
