# B11 身份解析归一化 org.xls 占位 DeviceId 与 vendor_aee_exp 路径（#4520）

Status: implemented
Class: bug-fix
Related: #4520

## Decision

在 `backend/services/jira_handoff_identity.py` 中复用共享契约 `backend/agent/contracts/scan_device_id.py` 的 `normalize_device_id()`，并将 `_AEE_EXP_ENTRY_RE` 扩展为同时匹配 `aee_exp` 与 `vendor_aee_exp`：

1. `_AEE_EXP_ENTRY_RE = re.compile(r"/([^/]+)/(?:vendor_)?aee_exp/([^/]+)(?:/|$)")`，确保 `vendor_aee_exp`（如 `KernelAPI` 异常）路径可正确提取真实设备串号，不再误把目录名 `vendor_aee_exp` 当作串号。
2. `extract_serial_and_entry()` 先经 `normalize_device_id(device_id)` 归一再用于回退；`.DEC` 回退分支遇到 `aee_exp` / `vendor_aee_exp` 目录名时上溯一层取真实串号段。
3. `collect_handoff_identity()` 行解析入口 `serial_hint = normalize_device_id(row.get("DeviceId", "")) or ""`，使工具写入的 `"None"` / `"undefined"` / `"unknown_device_id"` / `"discard_device_id"` 等已知占位值自动回退至 `parsed_serial` 与 `matched_dle.serial`，而真实非占位串号冲突仍严格阻断为 `dle_serial_mismatch`。

## Alternatives

- **仅在 L1275 比较前忽略占位 `serial`**：若不同步归一 `serial_hint` 并扩展 `_AEE_EXP_ENTRY_RE`，`vendor_aee_exp` 行在无映射兼容回退（L1335–L1341）与 `extract_serial_and_entry()` 调用方仍会产出 `"None"` 或 `"vendor_aee_exp"` 作为串号。
- **在 B11 模块内另写一套占位值常量**：与 `backend/agent/contracts/scan_device_id.py` 重复定义会产生漂移，直接复用已有共享契约（与 `shadow_merge.py` 一致）是最小且无漂移的方案。

## Verification

- 单元测试：运行 `backend/tests/services/test_jira_handoff_placeholder_device_id.py` 及既有 B11 服务套件（`test_jira_handoff_b11_u1.py`、`test_jira_handoff_b11_u3.py`、`test_jira_handoff_evidence_publication.py`、`test_jira_handoff_periodic_snapshot.py`）。
- 本地门禁：运行 `check:quick`。
- 线上实测背景：`PlanRun #2291`（`scan_round #2254`）77 行 `org.xls` 中 62 行 `KernelAPI`（`DeviceId="None"`、`vendor_aee_exp` 路径）此前全部报 `dle_serial_mismatch`，部署后可实测复验。

## Revisit

- 若上游 `start_log_scan.py` 新增其他未知 `DeviceId` 占位字面量，只需在 `backend/agent/contracts/scan_device_id.py` 的 `UNKNOWN_DEVICE_ID_VALUES` 单点补充，`shadow_merge` 与 B11 会自动同步生效。
