# UNISOC 控制面 merge 切换至 Scan-Result-GT `-merge_files_list`（#4280）

Status: implemented
Class: architecture

## Decision

依据生产实测与 `DUElost/automation-toolkit#37`，修订 ADR-0032 v1.3 D11 与 ADR-0062 v2.2 D6A，将控制面 UNISOC merge 入口从 `scan_result.py -d <staging>` 切换为已发布 `Scan-Result-GT/2026.12.01` 的 `scan_result.py -merge_files_list <listfile> -o <output_dir>`：

- 根因：`Scan-Result-GT` 的 `scan_result.py -d` 要求 `{version}/{device}/` 两层问题包目录树（Agent B2 主机汇总形态）；控制面 `dedup/{run}/unisoc/` 仅有平铺 `*_org.xls`，在平铺暂存副本上调用 `-d` 退出码为 `1`（`RC=1`）。
- 引擎与子流程（`backend/services/dedup/scan_result_gt_merge.py`、`backend/services/dedup_scan.py`）：
  - `ScanResultGtMergeEngine.build_merge_argv` 不再拷贝 `*_org.xls` 到暂存目录，而是新建 `-o` 输出隔离目录 `stp_unisoc_merge_*` 并写 UTF-8 临时 listfile `unisoc_merge_list_*.txt`，构造 `scan_result.py -merge_files_list <listfile> -o <output_dir>`（显式忽略 MTK `-side`）。
  - `ScanResultGtMergeEngine.harvest_output` 严格校验 `<output_dir>/Result_MergeFiles.xls` 存在；输入 `*_org.xls` 由 GT 只读打开，控制面不改写中心原件。
  - `_run_unisoc_merge_sync` 持 `_exclusive_merge_tool_lock(script_parent)` 串行运行子进程，在 `finally` 中删除 `listfile`，检查 `returncode != 0` 与 `merge_stderr_indicates_failure`，再复用 `_publish_merge_to_center(platform="unisoc")` → `_register_merge_artifacts` 写入 `dedup/{run}/merge/unisoc/`；仅当中心未配置且登记成功时保留 `output_dir` 作交付物，其余路径在 `finally` 清理 `output_dir`。
  - `resolve_unisoc_merge_tool()` 保持 fail-closed 校验不变（仅认 `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF=Scan-Result-GT/<version>`、`tool_manifest.json`、站点 tarball sha256、安全成员与 `.stp-verified`）。
- 路由前置门控（`backend/api/routes/dedup.py` `trigger_merge`）：按 `current` 分区平台集合区分工具检查——仅含 `unisoc` 时核验 `resolve_unisoc_merge_tool()`，不再因未配 MTK `STP_BACKEND_DEDUP_SCAN_*` 误报 `503 scan tool not configured`；纯 MTK 与未分区 legacy 行为保持不变。
- 清单（`tool_manifest.json`）：按 ADR-0051 只增不改，保留 `2026.09.23`、`2026.11.19`、`2026.11.20` 原条目不变，追加 `Scan-Result-GT/2026.12.01`（`package_sha256: 8314d4f4fa62af03017cdf7b9d503e055b44c4f3541ceed3491ae706a24dde85`，对齐 `DUElost/automation-toolkit#37` 分支 `cursor/gt-org-merge-cli-05a2` head `1eaae23` 的确定性打包结果；`python: null`，`retired: false`）。
- 文档同步：更新 ADR-0032（v1.3）、ADR-0062（v2.2）、`docs/adr/README.md`、`docs/design/2026-scan-upload-merge-contract.md`、`docs/design/2026-semantic-ownership.md`、`docs/design/2026-log-chain-global-semantics.md` 与 `backend/.env.example`。

## Alternatives

| 选项 | 为何不选 |
|---|---|
| 控制面在暂存目录人工造伪 `{version}/{device}/` 树喂 `scan_result.py -d` | 依赖 `scan_result.py` 对问题包目录结构与 `collect.py` 的耦合，且输入路径与 `Path` 列映射易失真；`automation-toolkit#37` 已提供一等公民 `-merge_files_list` 入口 |
| 不传 `-o`，让 `scan_result.py` 写共享 `<script_parent>/merge_result/<ts>/` 后再 mtime/目录快照收割 | 增加并发竞态与目录清扫负担；`-o <output_dir>` 把每次 merge 输出隔离到独立临时目录，同时仍保留 `_exclusive_merge_tool_lock` 护栏 |
| `ScanResultGtMergeEngine` 共用 MTK `StartLogScanMergeEngine` 的 `-h` 探测缓存 | `StartLogScanMergeEngine` 只面向 `start_log_scan.py` 且检查 `-side`；保持两引擎完全解耦可防止 UNISOC 误调用 MTK 工具或受其缓存污染 |
| 立即以 Ready 状态合入本 PR | `tool_manifest.json` 登记的 `2026.12.01` sha256 依赖 `DUElost/automation-toolkit#37` 合入并发布到站点 `packages/`；本 PR 保持 Draft 直到上游合并发布 |

## Verification

- 单元测试与回放（隔离 PG 测试库 `stp_test`，`./scripts/project_python.sh -m pytest`）：
  - `backend/tests/services/test_dedup_merge_engine.py`：平台路由、`ScanResultGtMergeEngine` UTF-8 listfile / `-o` 构造与 `Result_MergeFiles.xls` 收割、`SourceGuard` 双向守卫（GT 模块只构造 `-merge_files_list` + `-o` 且不含 `-d`/`-side`；MTK 模块不引用 GT 入口与 UNISOC 键）。
  - `backend/tests/services/test_scan_result_gt_merge.py`：假 `scan_result.py` 模拟真实 CLI 契约（对平铺 `*_org.xls` 传 `-d` 直接 `exit 1`，只接受 `-merge_files_list <listfile> -o <output_dir>`），验证 PlanRun 1750 3-host 回放（`37` issues / `Count=572` / `Assert=1` / `DeviceCount=9`）、临时 listfile 清理与输入 `*_org.xls` 字节不可变。
  - `backend/tests/services/test_dedup_scan_merge.py`：假 GT 包升级为真实 `-d` 拒收 + `-merge_files_list` 合并语义，验证 1750 3-host 回放、分区发布（`merge/unisoc/` vs `merge/mtk/`）、失败清理与 MTK 路径不变。
  - `backend/tests/api/test_dedup_scan_endpoints.py`：验证仅含 `unisoc` `CURRENT` 分区时，未配 MTK 工具仍放行、缺 UNISOC 工具返回 `503 unisoc merge tool not configured`。
- 仓库与清单门禁：运行 `ruff`、`compileall`、`importlinter`、`check_tool_manifest.py`（`--self-test` 与 `--base origin/main`）、`verify_tool_contract.py`、`check_governance_surface.py`、`check_inner_imports.py`、`env_inventory.py`、`check_orphan_models.py`、`check_invariant_diff.py`、`check-internal-ip-leak.py`、`collapse-blank-pollution.py`（`eslint`/frontend 依赖因当前 VM 未安装 `node_modules` 记为未在本地运行，交由 PR CI 覆检）。

## Revisit

- 本 PR 保持 **Draft**，等待 `DUElost/automation-toolkit#37` 合入 `automation-toolkit/main` 并向站点 `packages/Scan-Result-GT/2026.12.01.tar.gz` 发布验证后再转 Ready 合入。
- 生产激活条件：站点 `packages/` 存在 `Scan-Result-GT/2026.12.01.tar.gz` 且 sha256 与 `tool_manifest.json` 一致，控制面 `.env` 设置 `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF=Scan-Result-GT/2026.12.01`，并以真实 `Scan-Result-GT/2026.12.01` 对 PlanRun 1750 输入完成实机对拍后，方可关闭 `#4280`。
