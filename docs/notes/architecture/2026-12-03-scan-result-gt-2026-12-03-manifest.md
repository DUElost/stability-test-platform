# 登记 `Scan-Result-GT` 新版本 `2026.12.03` 至 `tool_manifest.json`

Status: implemented
Class: architecture

## Decision

将站点已发布工具包 `/mnt/stp-aee/packages/Scan-Result-GT/2026.12.03.tar.gz`（`package_sha256`: `02ff2f5b0e3556eb8ef106a5fc2afda8086ae11ca285253e58a9600b23d5ee9c`）在 [tool_manifest.json](../../../tool_manifest.json) 中追加登记为 `Scan-Result-GT` 族条目（`script: "scan_result.py"`, `retired: false`），遵循 ADR-0051 append-only 原则保留既有 `2026.12.01` 条目。

## Alternatives

- **直接留在共享检出工作区未提交**：未采纳。导致多会话共享检出变脏、阻塞 `control-plane-deploy` 阶段 A 源树检查，且未入库前重刷环境无法追溯该版本摘要。

## Verification

- 核对 `/mnt/stp-aee/packages/Scan-Result-GT/2026.12.03.tar.gz` `sha256sum` 与 `tool_manifest.json` 记录完全一致；
- 运行 `tools/dev/check_tool_manifest.py --base origin/main`、`tools/dev/check_script_packages.py` 与 `scripts/run_gates.py check:quick`。

## Revisit

待后续通过 `control-plane-deploy` 执行 `/api/v1/scripts/scan` 将 `2026.12.03` 同步到控制面注册表并决定何时淘汰旧版时复查。
