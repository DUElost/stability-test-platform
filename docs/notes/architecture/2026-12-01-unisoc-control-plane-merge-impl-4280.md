# UNISOC 控制面 merge 切换到 Scan-Result-GT（#4280 实现批次）

Status: implemented
Class: architecture

## Decision

按 ADR-0032 v1.2 D11 与 ADR-0062 v2.1 D6A（PR #4282 已合入）落地控制面按平台选 merge 工具：

- `get_control_plane_merge_engine(platform)` 分流：`unisoc` → 新增 `ScanResultGtMergeEngine`，`mtk` 与未指定平台 → 原 `StartLogScanMergeEngine`。MTK 的 `STP_BACKEND_DEDUP_SCAN_*` `-merge_files_list` 命令、listfile 与 `merge_result/` 路径一字未动。
- UNISOC 子流程 `_run_unisoc_merge_sync`：本轮 UNISOC 分区 `*_org.xls` 逐份**拷贝**暂存到独立目录（不改写中心原件），执行已发布 Scan-Result-GT 的 `scan_result.py -d <暂存目录>`，收割本轮新产出的 xls 并归一命名为 `Result_MergeFiles.xls`，再复用既有 `_publish_merge_to_center(platform="unisoc")` → `_register_merge_artifacts` 管线。UNISOC 全程不调用 `-merge_files_list`，也不登记 MTK 产出。
- 工具解析 `resolve_unisoc_merge_tool()` 只认控制面专用键 `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF`（只接受 `Scan-Result-GT/<version>`）：`tool_manifest.json` 登记条目（`kind: tool`、未 retired）→ 站点 `packages/Scan-Result-GT/<version>.tar.gz` 整包 sha256 必须等于登记 `package_sha256`，成员不得含绝对路径/`..`/链接/设备文件 → 解到本机 `tools_cache`（`STP_TOOLS_CACHE_ROOT`，缺省 manifest 旁 `tools_cache/`）并落 `.stp-verified` 标记才执行；条目 `python: null` 用控制面解释器。本模块在控制面内自校验，不 import `backend.agent.tool_cache`（importlinter C3）。任一环失败按「工具未配置」跳过（`merge_skip_unisoc_tool_not_configured`），不回落 MTK 工具、Agent 源键或未登记源码。
- `run_merge_all_platforms_sync` 与 `CURRENT`/`DEDUP_FIRST` 分区编排不变：`CURRENT` 的 UNISOC 平台经 `platform="unisoc"` 自动走新链（D6A）；`stp.issue_match_*` 仍只管 `DEDUP_FIRST`，本 PR 不扩展。
- 契约文档 `docs/design/2026-scan-upload-merge-contract.md` 的「控制面 merge」已按分流改写；新键登记于 `backend/.env.example` 与 `docs/development/environment-variables.md`。

## Alternatives

| 选项 | 为何不选 |
|---|---|
| 控制面直接 import `backend.agent.tool_cache.resolve_packaged_tool` 复用校验 | 违反 importlinter C3（控制面不得直连 `backend.agent`，契约包以外无豁免）；改为在 `scan_result_gt_merge.py` 内按同一口径自校验（整包 sha + 安全成员 + `.stp-verified`），校验语义与 Agent 侧对齐 |
| UNISOC 未配置时回落 `STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF`（现网控制面 .env 已有该源键） | 沿 #295/#518 的 Backend/Agent 分键先例：源键是 hot-update 下发语义，控制面执行只认 `STP_BACKEND_*`；部署时需显式新增后端键，避免角色混淆被静默固化 |
| 允许 `STP_BACKEND_UNISOC_SCAN_RESULT_PYTHON/_SCRIPT` 直指工作区 `scan_result.py` | ADR-0032 D11 第 5 条：只运行已发布且校验通过的工具，不得运行未登记的工作区源码形态 |
| 把 GT 收割塞进 MTK 的 `merge_result/` 新鲜目录判定 | GT 输出在输入暂存目录内（Agent B2 同一形态），且 MTK 的 flock/快照/清扫语义绑定 `merge_result/` 共享目录；强行共用会污染 MTK 不变性，改为暂存内按「名 + mtime」收割 |
| UNISOC 终表保留 GT 原始文件名 | 下游登记 glob、Path 重写与 extract 均按 `Result_MergeFiles*.xls` 消费；归一命名保持 legacy 兼容（被禁的是 MTK 工具产出，不是文件名） |
| 顺手扩展 `stp.issue_match_*` 到 `CURRENT`、改写 PlanRun 1750 已落盘文件、动 Jira 表单生成 | #4280 明确不在本 PR 范围；历史产物不回写 |

## Verification

- 引擎分流与 argv：`test_dedup_merge_engine.py` 重写——平台分流、MTK 引擎/门面等价、GT `-d` 暂存拷贝、收割判据（排除未触碰输入、原地改写仍算产出、无产出抛错）、门面 UNISOC 不走 MTK 能力门禁、双向 SourceGuard（MTK 模块不挂 GT CLI/UNISOC 键；GT 模块只构造 `-d`）。
- 工具解析：基于 `backend/tests/script_package_site.py` 的假站点——校验通过（含 `.stp-verified` 与缓存复用）、未配置、错族、未登记版本、sha 不符、已 retired、tarball 缺失均按预期拒收。
- 1750 同类回放：`test_run_merge_sync_unisoc_replay_keeps_assert_1_count_572` 用假已发布 GT 包（真实子进程执行 `-d` 跨两 host 归并）+ 两 host `*_org.xls`（Assert 同指纹 300+272、DeviceCount 5+4），断言终表 Assert 恰 1 条 / Count 572 / DeviceCount 9、登记 URI 为 `merge/unisoc/Result_MergeFiles.xls`、中心原件字节不变；同文件分区发布用例断言 MTK 清单不含 UNISOC 输入、GT argv 不含 `-merge_files_list`；UNISOC 未配置用例断言不触 MTK 工具解析。
- 实际运行（本检出新建 `.venv` + 隔离 PG 16 测试库 `stp_test@127.0.0.1:55432`，经 `scripts/run_pytest.py` 内存保护入口）：`test_dedup_merge_engine.py` + `test_dedup_scan_merge.py` 共 83 passed；相邻面（`test_dedup_extract.py`、`test_dedup_helpers.py`、`test_dedup_merge_round_window_3935.py`、`test_dedup_scan_endpoints.py`、`test_saq_tasks.py`、`test_saq_scan_pipeline.py`、`test_b8_4043_partition_hold.py`）152 passed。
- `check:quick` 全量通过（16 gates）：schema-at-head（无 DATABASE_URL 时 WARN 跳过）、env-inventory、ruff、eslint、tsc、knip、compileall、layering（importlinter 5 合约全 KEPT）、orphan-models、gov-surface、ai-work、god-files、inner-imports（602 ≤ 602，未上调基线）、tool-contract-fixture、tool-manifest、transitions。

## Revisit

- 生产启用前置：控制面 .env 新增 `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF=Scan-Result-GT/2026.11.20`（或届时最新已发布版本），并确认站点 `packages/` 已有对应 tarball；未配置期间 UNISOC merge 按未配置跳过（聚合层记 `no_input`），MTK 不受影响。
- 真实工具对拍：以 PlanRun 1750 同类真实输入跑已发布 Scan-Result-GT（非测试假包），核对问题数/Count/DeviceCount 与跨机回放一致（Assert 1 / 572）——通过前 #4280 不关闭。
- 后续切片：`stp.issue_match_*` 扩展到 `CURRENT` 的 legacy xls 产出（触发条件见 ADR-0062 D6A 后续切片说明）；UNISOC 暂存目录的超期残留清扫（当前仅发布后清理，失败残留靠人工/后续 sweep，与 MTK 本机中转同为待收敛项）。
- 若 Scan-Result-GT 包内出现符号链接成员（如自带 venv），本实现的安全成员判据会整包拒收——届时按包形态修订判据并补测试，不得静默放宽。
