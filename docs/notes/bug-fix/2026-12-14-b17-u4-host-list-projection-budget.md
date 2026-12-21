# B17-U4：`GET /api/v1/hosts?projection=list&limit=50` 满字段 50 台主机载荷严格收敛至 `< 100 KiB`

Status: implemented
Class: bug-fix
Refs: #4392

## Decision

依据批次 B17 规划方案 `#4392` v1.4（§2 B17-U4 与 §3 U4 反例）及 PR `#4487` 第 1 轮独立复核结论（R1 返修），在 `GET /api/v1/hosts?projection=list&limit=50` 线上 L1 验收中，50 台生产满字段主机叠加能力摘要 `capabilities`、存量废弃 `agent_resources_digest`、抽屉身份字段与全零 USB 体检子树后，未压缩响应体达到 `113,196 B`（`110.54 KiB`），超出 `102,400 B`（`100 KiB`）预算上限。

在不改动任何前端文件、`backend/models/host.py`、`backend/api/schemas/host.py` 或 `contracts/openapi/` 的前提下，仅在 `backend/services/host_inventory_query.py` 与 `backend/api/routes/hosts.py` 对 `projection == "list"` 路径实施无损收紧：

1. **剔除废弃字段与非列表抽屉专用字段**（`build_host_out_readonly(..., projection="list")`）：
   - 将 ADR-0040 D8 R4 已废弃的 `agent_resources_digest` 与仅抽屉/详情消费的 `boot_id`、`agent_instance_id`、`agent_installed_at`、`retire_alerted_at`、`agent_code_deployed_at`、`ssh_auth_type` 置 `None`；
   - `_HOST_LIST_EXTRA_SCALAR_KEYS` 收敛为列表渲染与排序所需标量 `cpu_load`、`ram_usage`（保留 `disk_usage.{usage_percent, total_gb}`），将仅 `HostDetailDrawer` 消费的 `cpu_cores`、`ram_total_gb`、`temperature`、`uptime_seconds` 留给 `GET /api/v1/hosts/{id}` 按需返回；
   - `_project_host_self_heal_for_list` 不再显式输出 `"fuse_reason": null`。
2. **省略常态全零 USB 体检子树**（`_project_host_capacity_for_list`）：
   - `usb_hub_topology` 仅在 `unbound_hubs > 0` 时输出（保留完整 3 键），常态 `unbound_hubs == 0` 省略；
   - `usb_controller_health` 仅在 5 项硬件异常计数任一 `> 0` 时输出（保留完整 5 键），常态全零省略；
   - 与前后端 `host_usb_fault_priority` / `hostUsbFaultPriority` / `buildInlineFaultChips` 判定完全等价。
3. **无损保留 `capabilities` 全量能力键**（`_project_host_capabilities_for_list`，第 1 轮复核 R1 返修）：
   - 保留与 `projection=full` 一致的全部能力键（含 `target_state="unconfigured"` / `convergence_stage="unconfigured"` 项），确保前端 `ExpandableHostTable.tsx` 原「供网:未配置 / 刷机:未配置」徽标与 tooltip 信息完全无损；
   - 仅将列表徽标不消费的 `confirmed_at` 置 `None`（详情抽屉由 `GET /api/v1/hosts/{id}/capabilities` 完整返回）。
4. **紧凑序列化 `projection=list` 响应项**（`serialize_host_out_for_list` + `list_hosts`）：
   - 对齐 `frontend/src/utils/api/types.ts::Host` 必填键集合，始终保留 `id`、`ssh_user`、`status`、`last_heartbeat`、`extra`、`mount_status`；
   - 省略值为 `None` 的可选字段及列表恒空的 `active_jobs=[]`、`active_job_count=0`，并省略 `capabilities` 条目内值为 `None` 的 `confirmed_at`；
   - 同步覆盖 `list_hosts` 的默认无筛选路径（`not has_query_extensions`）、筛选排序路径（`query_hosts_page`）与无分页参数数组兼容路径；`projection=full`（含缺省）与 `GET /api/v1/hosts/{id}` 保持全量不变，全程纯只读零 DML，且 `HostSelectionPreviewOut.flash_prereqs_count` 保持兼容。

## Alternatives

- **裁剪纯未配置能力项（第 1 轮初版做法，复核 R1 已撤回）**：`ExpandableHostTable.tsx:1731-1735` 对 `target_state="unconfigured"` 实际渲染「供网:未配置 / 刷机:未配置」徽标，删除该项会造成列表 UI 信息回退；在完整保留两项能力键后 50 台满字段仍稳定在 `~67–68 KiB`，距 `100 KiB` 仍有 `> 32 KiB` 安全余量，无需裁剪未配置能力项。
- **新增独立 `HostListItemOut` Pydantic DTO 并修改 OpenAPI / TS 类型**：需要修改 `backend/api/schemas/host.py`、`contracts/openapi/openapi.json` 及前端类型定义，超出 B17-U4 最小收窄 scope。
- **仅剔除废弃/抽屉字段但不做 `projection=list` 可选 `null` 键紧凑序列化**：单靠置 `None` 仍会为每台主机序列化约 `400 B` 的 `"field":null` 冗余（50 台约 `20 KiB`），安全余量不足。

## Verification

- `unset TEST_DATABASE_URL && .venv/bin/python scripts/run_pytest.py backend/tests/api/test_hosts.py backend/tests/api/test_hosts_b2_2_pagination_facets_496.py backend/tests/api/test_b17_u2_host_capabilities_api.py tests/test_api_response_shape_contract.py tests/test_frontend_api_types_sync.py -q`：**101 passed**（`204.64s`，testcontainers 隔离 PG，零 DML / 零 COMMIT）：
  - 覆盖 50 台仅配 `usb_net`+25 台未配 `flash`、50 台全配双策略含 `retired_*`/`emptied_*`、50 台双未配置、以及 50 台混合三态（20 双配 / 20 单配 / 10 双未配置），验证默认无扩展路径、`projection=list` 筛选路径与无分页数组路径均严格 `< 102,400 B`、零 DML，且 `capabilities` 键集与 `projection=full` 严格一致（保留 `usb_net` 与 `flash` 含 `unconfigured` 项）。
- 实测 50 台满字段未压缩 JSON 响应体字节数（完整保留 `usb_net` + `flash` 两项能力）：
  - 50 台全配 `usb_net` + 25 台未配 `flash`（满字段）：默认路径 **`68,769 B`（`67.16 KiB`）**、筛选路径 **`68,783 B`（`67.17 KiB`）**（余量 `33,617 B`）；
  - 50 台全配双策略 `usb_net`+`flash` + 5 台 `retired` + 5 台 `emptied`（满字段）：默认路径 **`69,491 B`（`67.86 KiB`）**、筛选路径 **`69,505 B`（`67.88 KiB`）**（余量 `32,895 B`）；
  - 50 台双未配置（满字段）：默认路径 **`68,686 B`（`67.08 KiB`）**、筛选路径 **`68,700 B`（`67.09 KiB`）**（余量 `33,700 B`）；
  - 50 台混合三态（20 双配 / 20 仅配 `usb_net`+未配 `flash` / 10 双未配置）：默认路径 **`68,576 B`（`66.97 KiB`）**、筛选路径 **`68,590 B`（`66.98 KiB`）**（余量 `33,810 B`）。
- 只读前端组件验证：`npx vitest run src/components/network/ExpandableHostTable.test.tsx`：**44 passed (44)**（`2.84s`）。
- 静态门禁与空白检查：`git diff --check` 干净无输出；`ruff`、`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet`、`ip-leak`、`export_openapi.py --check` 均通过；`knip` 与 `openapi-drift --require-ts` 在本机 worktree 缺 `openapi-typescript` 标为 pending，待远端 CI `lint` 复验。
- 远端 6 项 required CI：pending，待本轮返修提交推送后观察。

## Revisit

- 本 PR 复核合入并随增量控制面部署上线后，在生产执行 `#4392` L1（实测 50 台 `GET /api/v1/hosts?projection=list&limit=50` 响应字节数 `< 102,400 B` 且未配置能力徽标无损）→ L2 → L4 闭环验收。
- 后续 ADR-0040 D8 R4 执行删列迁移移除 `Host.agent_resources_digest` 时，可同步删除 `build_host_out_readonly` 中对该废弃字段的置空行。
