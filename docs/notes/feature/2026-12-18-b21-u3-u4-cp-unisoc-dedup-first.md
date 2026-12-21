# B21-U3/U4：控制面双平台展锐 DEDUP_FIRST 准入、合并、代表发布与消费隔离

Status: implemented
Class: feature
Batch: B21 (#4529)
Refs: #4529, #4280, ADR-0062 v2.2

## Decision

在控制面实现展锐（UNISOC）与 MTK 正交隔离的 `DEDUP_FIRST` 全链路与混合运行消费隔离：

1. **正交开关组（`backend/core/settings/scheduler.py`）**：新增 `STP_DEDUP_FIRST_UNISOC_ENABLED`、`STP_DEDUP_FIRST_UNISOC_PLAN_RUN_IDS`、`STP_DEDUP_FIRST_UNISOC_ALL_RUNS`、`STP_DEDUP_FIRST_UNISOC_MIN_PLAN_RUN_ID`，与 MTK 开关组完全独立，且全量放量必须同配影子开关与正整数水位下界。
2. **入库自动上送压制（`device_log_event.py` / `agent_device_log_events.py`）**：`resolve_initial_upload_state` 新增 `suppress_auto_upload` 守卫；展锐分区已固化 `DEDUP_FIRST` 或属于获批候选时，禁止将 `UNIVIEW` 从 `LOCAL` 提升为 `UPLOAD_PENDING`（含创建与幂等更新路径）；存量/现行展锐分区保持原语义不变。
3. **双平台能力校验与准入（`agent_capabilities.py` / `partition_mode_admission.py`）**：展锐分区要求主机心跳显式携带 `unisoc_dedup_first_v1`；旧链副作用（报表 URI 与 `run_context.merge_platforms` / `legacy_scan_dispatch`）严格按平台隔离；新增 `partition_actions_at_entry` 一次短事务为运行涉及的双平台独立固化模式。
4. **双平台影子轮、成员归并与代表发布（`shadow_scan_rounds.py` / `plan_run_scan_scope.py` / `scan_membership.py` / `shadow_merge.py` / `evidence_publication.py` / `shadow_delivery.py` / `issue_fact_store.py`）**：
   - 影子轮对 `("mtk", "unisoc")` 独立推进（展锐未获批候选仅在存在已上报 `unisoc_dedup_first_v1` 能力的金丝雀主机时启动影子观测，避免对存量展锐主机产生噪声轮次）；`prepare_shadow_scan` 下发显式 `"platform"` 与对应平台串号子集；
   - `scan_membership.read_report` 兼容展锐 `*_org.xls` 第 14 列 `DeviceCount`（从 `Detail` `Device_id` 与 `*_members.json` 提取真实串号，绝不误把整数 `1` 当作串号）；`match_issues(..., platform="unisoc")` 经已验证的 `Scan-Result-GT` 包调用 `-match_issues` 并核验 `release.json`（`git_dirty == False`）；
   - `evidence_publication`、`shadow_delivery`、`delivery_download`、`compat_rerun*` 全面透传 `platform`，支持 `_MonkeyYloginfo` 证据区发布、回执复核、交付版本登记与 DLE 归档。
5. **U4 混合运行消费隔离（`saq_tasks.py` / `dedup_scan.py` / `dedup_extract.py` / `routes/dedup.py`）**：`scan_task`、`upload_task`、`_partition_targets`、`run_extract_sync`、`trigger_merge` 改为消费双平台准入结果，保障同机混部（如 MTK `CURRENT` + UNISOC `DEDUP_FIRST` 或双 `DEDUP_FIRST`）两侧互不干扰。

## Alternatives

- 曾考虑复用 `STP_DEDUP_FIRST_ENABLED` 统一控制 MTK 与 UNISOC；但生产已开启 MTK 全量放量（Option B），若共用开关会直接把全部展锐生产任务切入新链，违背金丝雀灰度与正交回滚原则，因此采用独立 `STP_DEDUP_FIRST_UNISOC_*` 开关组。

## Verification

- 刷新并校验 `tools/dev/env_inventory.py --check`（358 个读取名一致）；
- 运行新增双平台全链路测试 `backend/tests/services/test_b21_unisoc_dedup_first.py` 及既有 B8 / shadow / DLE / dedup 后端回归套件；
- 运行 `ruff check`、`compileall`、`tools/dev/check_governance_surface.py --base origin/main` 及仓库级静态守卫。

## Revisit

- 展锐全量放量前保持 `STP_DEDUP_FIRST_UNISOC_ENABLED=0` 默认值，仅在 15.66 真机金丝雀验证通过并获 Owner 批准后通过站点 env 灰度放量。
