# B21-U5：B11 双平台展锐 15.4 Yloginfo 交付与前端 15.4 一键导出弹窗

Status: implemented
Class: feature
Batch: B21 (#4529)
Refs: #4529, #4280, #4299, ADR-0062 v2.2

## Decision

将 B11 Jira Handoff A/B 段与 `/issue-tracker` 工作台升级为 MTK + 展锐（UNISOC）双平台原生交付，并补齐前端 B 段 15.4 一键受控导出弹窗：

1. **展锐身份与表头适配（`backend/services/jira_handoff_identity.py`）**：
   - `SUPPORTED_HANDOFF_PLATFORMS = frozenset({"mtk", "unisoc"})`；
   - `_read_org_xls_rows` 针对展锐兼容 `Scan-Result-GT` 第 14 列 `DeviceCount`（从 `Detail` `Device_id:` 与 `Path` 提取真实串号，绝不误读整数 `1`）；
   - `extract_serial_and_entry` 新增展锐不可变时间戳事件目录及已知串号紧随目录识别；
   - 新增 `suggest_target_folder_name` 纯函数，按现场 `{build/product}_{MMDD}_{Specialty}{AEEinfo|Yloginfo}` 惯例生成各 Build 的建议 15.4 目录名。
2. **A 段双平台去重与预览（`backend/services/jira_handoff_builder.py` / `backend/api/schemas/jira_handoff.py`）**：
   - 展锐经隔离临时副本调用 `Scan-Result-GT -merge_files_list`，强核验 `release.json`（`tool == "scan-result-gt"`、`git_dirty is False`、semver `>= 2.0.0`）以及 `Result_MergeFiles_members.json` 的 `final_xls.sha256` 与逐行 `path`；
   - 展锐预览 Path 不含 `aee_exp` 与 `<dec_pending>`，预览表采用 `preview_Result_None_None_MonkeyAEE_SPRD_*`；
   - 预检与交付包各 Build 附带可选字段 `suggested_target_folder_name` 并同步 OpenAPI 契约与前端生成类型。
3. **B 段 15.4 Yloginfo 导出（`backend/services/jira_handoff_export.py`）**：
   - 展锐导出至 `{export_root}/{folder}/{serial}/{entry}/`（无 `aee_exp`），完全跳过 `aee_extract` / `.DEC`；
   - 终稿表单发布为 `Result_None_None_MonkeyAEE_SPRD_{ts}.xls`（同族自动备份），发布前逐条强校验厂商 Path 映射回本机导出根为非软链非空目录。
4. **前端工作台与 B 段导出弹窗（`frontend/src/utils/api/jiraHandoff.ts` / `types.ts` / `HandoffWorkbench.tsx`）**：
   - 解除展锐 `#4299` 占位拦截，MTK 与展锐共用统一 A 段预检/冻结与 B 段导出流；
   - 新增 `jiraHandoff.exportBundle` 与 `ExportTo154Dialog`（复用平台 `Dialog` 原语），自动预填各 Build 的 `suggested_target_folder_name`，支持人工修改目录名与显式选择 `create_new` / `merge_existing`，导出成功后展示回执并将包状态更新为 `EXPORTED`。

## Alternatives

- 曾考虑由前端直接按字段拼接 15.4 建议目录名；但专项类型、时区 `MMDD` 与安全字符规范化属于后端事实口径，由后端随 preflight/manifest 提供 `suggested_target_folder_name` 并在前端弹窗中允许人工复核/修改，既保单一事实源又守住人工确认边界。

## Verification

- 后端 B11 回归与新增展锐双平台测试 `backend/tests/services/test_b21_u5_unisoc_handoff.py` + 既有 6 个 B11 测试套件；
- 同步 OpenAPI 契约并通过 `tools/dev/export_openapi.py --check --require-ts --require-live`；
- 前端 Vitest（`jiraHandoff.test.ts`、`HandoffWorkbench.test.tsx`）、`tsc --noEmit`、ESLint；
- `ruff check`、`compileall`、`tools/dev/check_governance_surface.py --base origin/main` 及仓库级静态守卫。

## Revisit

- 展锐与 MTK 双平台 B11 15.4 一键导出将在 15.66 真机金丝雀验证后按实际产线反馈决定是否增加 Ngong 批次后缀模板快捷选项。
