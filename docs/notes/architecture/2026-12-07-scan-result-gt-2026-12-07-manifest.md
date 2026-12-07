# 登记 `Scan-Result-GT` 新版本 `2026.12.07` 至 `tool_manifest.json`

Status: implemented
Class: architecture

## Decision

将基于 `automation-toolkit` `fb4ea4e`（含 PR #41 `kernel_crash` `dump_report.txt` 稳定 panic 指纹提取）打包发布的工具包 `/mnt/stp-aee/packages/Scan-Result-GT/2026.12.07.tar.gz`（`package_sha256`: `fae325c12784d144690412f8189192f0e7fbf358e30ceb8faa11a851aa189d05`）在 [tool_manifest.json](../../../tool_manifest.json) 中追加登记为 `Scan-Result-GT` 族条目（`script: "scan_result.py"`, `retired: false`），遵循 ADR-0051 append-only 原则保留既有条目。

## Alternatives

- **直接留在共享检出工作区未提交**：未采纳。未入库前部署或刷新环境无法校验并加载该版本。

## Verification

- 核对 `/mnt/stp-aee/packages/Scan-Result-GT/2026.12.07.tar.gz` `sha256sum` 与 `tool_manifest.json` 记录一致；
- 运行 `tools/dev/check_tool_manifest.py --base origin/main` 与 `tools/dev/check_script_packages.py`。

## Revisit

待控制面与 Agent 站点配置切换至 `Scan-Result-GT/2026.12.07` 并验证 `PlanRun 2075` 重扫合并后复查。
