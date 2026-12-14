# #4467：Aging DDR 专项结果结构化展现、受控报告下载与 ADR-0079 前端插槽注册表首个标杆落地

Status: implemented
Class: feature

## Decision

承接 `#4467` 与已合入的 `ADR-0079`（PR `#4470`），以 `aging-ddr` 为首个非崩溃型标杆专项落地「统一平台底座 + 契约化专项视图插槽（Shell + Specialty Slots）」全栈闭环，不修改已发布的 `aging_ddr_finish` Agent 脚本、零数据库迁移，同时兼容历史 PlanRun（如 `#2187/#2188/#2198/#2199`）与新入库任务：

1. **后端专项结果投影与受控下载（遵循 ADR-0078 D1）**：
   - 新增 Pydantic v2 Schema `backend/api/schemas/specialty_result.py`（`AgingDdrDeviceResultOut`、`AgingDdrRunSummaryOut`）与独立薄路由 `backend/api/routes/specialty_results.py`：
     - `GET /api/v1/plan-runs/{run_id}/specialty-results/aging-ddr`：批量读取 `aging_ddr_finish` 的 `StepTrace.output` 与已登记 `JobArtifact`，产出 PlanRun 级聚合（PASS/FAIL/INCOMPLETE/未上报、满轮达成数、轮次分布、CSV/JSON 归档计数）及单机结构化明细；
     - `GET /api/v1/plan-runs/{run_id}/jobs/{job_id}/specialty-artifacts/{kind}/download`（`kind ∈ {csv, json}`）：严格校验 `(run_id, job_id)` 归属并经 `resolve_local_artifact_path(..., must_exist=True)` 执行本地存储根白名单防穿越检查，优先读 `JobArtifact`、历史任务回退读 `StepTrace.output` 中的 `csv_uri`/`detail_uri`；
   - 在 `backend/services/reconciler.py` 的 `reconcile_step_traces` 中接入 `register_specialty_artifacts_from_traces`，新任务完成 `aging_ddr_finish` 时自动按 `(job_id, storage_uri)` 唯一键幂等登记 `aging_ddr_csv` / `aging_ddr_detail_json` 至 `job_artifact`；
   - 在 `PlanRunDetailOut` 透出冻结快照优先的 `specialty_key`（复用 `extract_frozen_specialty_key`），在 `PlanRunJobTraceItemOut` 新增有界截断字段 `has_output` 与 `output_preview`（≤2048 字符，仅在按需懒加载时间线时返回）；
   - 经 `tools/dev/export_openapi.py --write` 同步刷新 `contracts/openapi/openapi.json` 与 `frontend/src/utils/api/generated/schema.d.ts`。
2. **前端专项视图注册表与三插槽标杆落地（遵循 ADR-0079 D1–D5）**：
   - 新增强类型客户端 `frontend/src/utils/api/specialtyResults.ts`，新端点类型全部直接从 `./generated/schema` 派生；
   - 新建 `frontend/src/components/plan-run/specialty-views/` 模块：
     - `registry.ts`（`SPECIALTY_VIEW_REGISTRY` + `getSpecialtyViewConfig` + 通用默认安全回退）；
     - `primitives/RoundProgressCard.tsx`（ADR-0079 D3 轮次/进度型可复用原语）；
     - `aging-ddr/AgingDdrSummaryCard.tsx`（插槽 1：专项 KPI 与轮次分布卡）；
     - `aging-ddr/agingDdrTableColumns.tsx` + `useSpecialtyTableColumns.ts`（插槽 2：设备表扩展列「DDR 结论 / 轮次 / CSV 报告」）；
     - `aging-ddr/AgingDdrDrawerSection.tsx`（插槽 3：单机抽屉与 `RunReportPage` 专项结果摘要及 CSV/JSON 一键下载）；
     - `StepOutputPreviewToggle.tsx`（步骤时间线按需展开/收起格式化 `output_preview`）；
   - 在 `PlanRunDetailPage.tsx`、`DeviceOverview.tsx`、`DeviceDetailDrawer.tsx`、`RunReportPage.tsx` 中最小侵入挂载 3 个标准插槽；当 `hideEmptyCrashAndScanCards=true` 且 `watcherTotal === 0` 时隐藏空置 AEE 面板与不适用 Scan 链路的 `DedupReportCard` 假红警（若存在真实 UNIVIEW/AEE 异常事件则照常展示）。

## Alternatives

- **备选 1（修改 `aging_ddr_finish` Agent 脚本主动 POST 登记产物）**：放弃。按 ADR-0051 需发新脚本版本并全网推送 78+ 台 Agent，且无法回溯展示已完测的历史 PlanRun（如 `#2188/#2198/#2199`）；在控制面消费已入库的 `StepTrace.output` + 自动登记 `JobArtifact` 零发版即可同时覆盖历史与未来任务。
- **备选 2（直接在 `PlanRunDetailPage.tsx` 内联 `if (specialty === 'aging-ddr')` 判断）**：放弃。违背 `ADR-0079`，且 `PlanRunDetailPage.tsx` 已接近行数上限；抽离为 `specialty-views/` 独立目录与声明式注册表便于后续 `power-cycle`/`sleep`/`flash` 零复制复用。

## Verification

- 后端测试与 OpenAPI 零漂移：
  - `scripts/run_pytest.py backend/tests/test_specialty_result_projection.py tests/test_openapi_drift.py`（17 passed）
  - `tools/dev/export_openapi.py --check --require-live --require-ts`（266 路径 / 524 Schemas 零漂移）
- 前端测试与构建：
  - `vitest run`（5 个测试文件 / 122 passed，含新增 `specialtyViews.test.tsx` 与既有 `DeviceDetailDrawer`、`DeviceOverview`、`PlanRunDetailPage`、`RunReportPage` 回归）
  - `npm run type-check`、`npm run lint`（`--max-warnings 0`）、`npm run build` 全部通过
- 门禁：`scripts/run_gates.py check:quick`（19 项门禁全绿，含 `sync-db-ratchet`、`openapi-drift`、`proto-drift`、`knip`、`layering`、`god-files`、`gov-surface`、`tool-manifest`、`transitions`）
- 真实浏览器验收（Playwright + 本地隔离 `vite preview`，Chromium）：验证 `1440×900`、`1280×800`、`390×844` 三视口 `docOverflow === 0`、零 `pageerror`、插槽 1/2/3 渲染、表格行内 CSV 下载不误触抽屉打开、单机抽屉 CSV 下载与 `StepOutputPreviewToggle` 格式化展开，并人工审阅三张截图后微调了「报告归档」与表格末列防折行细节。
- Required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）：pending，待 PR 创建后由 GitHub Actions 执行。

## Revisit

- 后续 `power-cycle` 与 `sleep` 接入 `RoundProgressCard` 原语时，验证插槽 1/2/3 与 B14（`#4263` / ADR-0068）段级证据投影的字段收敛；
- 待 `#4468`（USB 供电能力与 Job 运行期最低电量）落地后，作为平台底座遥测直接并入 `DeviceOverview` 与 `DeviceDetailDrawer`，所有专项自动共享。
