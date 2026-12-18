# B21-U2：展锐离线 S4 扫描、三条件空回执、S8 代表上传与能力上报

Status: implemented
Class: feature
Related: #4529, #4280, ADR-0062 (D2.4 / D4.8–D4.9 / D8.2 / D9.6 / §11 场景 15、17), ADR-0051

## Decision

补齐 Agent 侧展锐 `DEDUP_FIRST` 离线扫描、溢出回扫、空回执、代表性证据发布与动态能力上报全链路，并登记 `Scan-Result-GT@2.0.0`：

1. **包资产登记（ADR-0051）**：通过 `tools/dev/package_tool_asset.py` 将 `scan-result-gt/v2.0.0`（含 `release.json`）确定性打包并追加登记到 `tool_manifest.json`（`Scan-Result-GT@2.0.0`），原有已发布条目保持只增不改。
2. **D9.6 采集目录固化与双平台证据布局契约**：`folder_name.get_unisoc_log_folder_name()` 复用 MTK 同款属性规则生成 `{product}_{ver}_{MMDD}_MonkeyYloginfo` 并固化在 `uniview_events/{plan_run_id}/{collection_folder}/{serial}/{orig_dir}-{ts}[_s{seq}]/`；`contracts/evidence_layout.py` 支持双平台目录校验并强制 `_MonkeyAEEinfo` / `_MonkeyYloginfo` 与各自事件目录名严格配对，防止跨平台混配。
3. **离线 S4 扫描与三条件 `EMPTY` 门禁**：`UnisocScanRunner` 在 `fact_round_id is not None` 时全程不触碰 ADB 与 `scan_log_gt.py`，直接从本地不可变发生目录 + I2 溢出副本（按 `Scan-Result-GT` 三级目录契约挂载到 `spill_{dle_id}_{folder}/{serial}/{occ}`，保留 `rom_ram.json`/`ylog/`）组装隔离 staging，执行 `Scan-Result-GT -d <staging> --allow-empty`，上送 `*_org.xls` + `*_members.json` + `*.mapping.json`，并在 `finally` 中回收临时目录。仅当（1）工具结构化零结果证明完整、（2）无展锐 DLE 与未挂载溢出、（3）`.collection_health.json` 证实本机全部预期展锐设备采集健康三条件同时满足时，才登记 `platform="unisoc"` 的 `EMPTY` 回执。
4. **S8 代表证据上传与平台隔离调度**：`EvidenceUploader` 对展锐任务跳过 MTK `aee_extract` 解包，直接无 symlink 校验复制并回执 `VERIFIED`；`control_handler.py` 与 `ScanRunner._execute_job` 支持显式 `platform` 路由，避免混合主机上跨平台误扫；`usb_net_manager.collect_host_capability_heartbeat_fields()` 动态探针仅在 `Scan-Result-GT` 具干净 `release.json` 且中心存储可写时上报 `unisoc_dedup_first_v1`。

## Alternatives

- **方案 A（否决）：展锐影子轮仍调用 `scan_log_gt.py` 从设备在线重拉**。违背 ADR-0062「离线 S4 零 ADB」契约，且在设备重启/掉线或高负载 Monkey 期间易超时残缺。
- **方案 B（否决）：静态把 `unisoc_dedup_first_v1` 写进 `AGENT_CAPABILITIES`**。旧版 `Scan-Result-GT/2026.12.07` 主机或共享存储只读主机会被误准入，违背 ADR-0062 D2.4/D4.9 的 fail-closed 要求。

## Verification

- 在隔离 worktree 运行内存保护测试：
  - `python scripts/run_pytest.py backend/agent/tests/test_unisoc_offline_scan_dedup_first.py backend/agent/tests/test_unisoc_scan_runner.py backend/agent/tests/test_unisoc_reconciler_dedup_first.py backend/agent/tests/test_b8_g6_evidence_uploader.py backend/agent/tests/test_b8_g4_mapping.py backend/agent/tests/test_b17_u2_agent_capabilities.py backend/agent/tests/test_upload_manager.py backend/agent/tests/test_scan_runner.py backend/agent/tests/test_control_handler_736.py`
  - `python tools/dev/check_tool_manifest.py`、`ruff`、`check_governance_surface.py`、`compileall`

## Revisit

- U3 接入控制面准入与影子调度时，`shadow_scan_rounds.py` 将在 `scan_now` 中透传 `platform` 并在 `partition_mode_admission.py` 校验 `unisoc_dedup_first_v1` 能力。
