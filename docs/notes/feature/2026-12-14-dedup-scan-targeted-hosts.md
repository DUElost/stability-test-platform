# 定向按主机子集触发 Dedup Scan（`host_ids`）

Status: implemented
Class: feature

## Decision

为手动触发扫描端点 `POST /api/v1/plan-runs/{run_id}/dedup/scan` 与下游 SAQ 扫描链增加可选的 `host_ids` 主机子集定向补扫能力：

1. **API 契约（`backend/api/routes/dedup.py`）**：新增可选重复查询参数 `host_ids`（`?host_ids=h1&host_ids=h2`）。省略时保持既有全池语义；传入时做去重/去空白并校验每个 `host_id` 必须属于该 PlanRun 主机集（未知或全空白返回 `400`），随后仅对子集执行 `classify_recycle_targets`（子集全离线/未获准退役时返回 `409`），并在审计 `details` 记录 `requested_host_ids`。
2. **队列去重键隔离（`backend/services/dedup_scan.py`）**：`enqueue_dedup_terminal_async()` 支持可选 `target_host_ids`，当非空时按排序去重集合的 `sha256[:8]` 在 SAQ key 后追加 `:h<8hex>` 并传入 `kwargs["target_host_ids"]`，避免定向补扫与全池扫描互相去重，同时保持同一子集重复触发幂等。
3. **Worker 精准下发与防覆写护栏（`backend/tasks/saq_tasks.py`）**：
   - `_query_hosts_for_scan()` 与 `scan_task()` 仅向 `target_host_ids` 子集下发 `scan_now` 且仅等待该子集完备性；
   - 定向补扫结果写入 `run_context.targeted_scan`，不覆盖全池 `run_context.archive` 也不翻转 `result_summary.scan_failed`；
   - 后继链始终触发 `upload_task`；仅当 PlanRun 已达终态且具备 `ended_at` 时才入队 `merge_task(include_late_hosts=True)`，将补扫主机新报表与其余主机终态窗内最新报表合并；对非终态 run 跳过自动 `merge_task`（打 warning 日志），防止单机子集覆写全池增量 merge 报表。
4. **前端客户端与 OpenAPI 契约同步**：`frontend/src/utils/api/planRuns.ts` 的 `triggerScan(runId, isFinal, hostIds?)` 支持传入 `hostIds`（经 `URLSearchParams` 序列化为重复 `host_ids` 查询参数，未传时保持原有行为），并经 `tools/dev/export_openapi.py --write` 同步刷新 `contracts/openapi/openapi.json` 与 `frontend/src/utils/api/generated/schema.d.ts`。

## Alternatives

- **新增独立 `/dedup/scan/hosts` 端点**：引入第二套鉴权、审计、退役主机判定（ADR-0038 D5）与入队返回模型，维护面加倍；复用既有 `POST /dedup/scan` 的可选查询参数 `host_ids` 可完全向后兼容。
- **定向补扫后无条件触发默认 `merge_task(include_late_hosts=False)`**：会被 `_load_org_files_for_merge` 的单轮语义截断，导致中心 `Result_MergeFiles.xls` 被单台主机报表覆写而丢失其余主机数据；因此必须仅在终态扩窗条件下传 `include_late_hosts=True`，非终态显式跳过自动 merge。

## Verification

- 后端 API 单测：`unset TEST_DATABASE_URL && JWT_SECRET_KEY=test-secret .venv/bin/python scripts/run_pytest.py backend/tests/api/test_dedup_scan_endpoints.py -q`
- 后端 SAQ 扫描链单测：`unset TEST_DATABASE_URL && JWT_SECRET_KEY=test-secret .venv/bin/python scripts/run_pytest.py backend/tests/tasks/test_saq_scan_pipeline.py -q`
- 前端类型检查与单测：`npm --prefix frontend run type-check` 与 `npx --prefix frontend vitest run src/components/plan-run/DedupReportCard.test.tsx`
- 质量门禁：`.venv/bin/python scripts/run_gates.py check:quick`（含 `openapi-drift`、`ruff`、`eslint`、`tsc`、`knip` 等 19 项）与 `tools/dev/check-internal-ip-leak.py --check -q`

## Revisit

- 后续若前端 `DedupReportCard` 需要逐主机勾选补扫按钮，可直接调用 `api.planRuns.triggerScan(runId, false, selectedHostIds)` 并展示 `run_context.targeted_scan` 进度，无需再改后端契约。
- 若未来 `DEDUP_FIRST` 分区需要按主机子集发起补充事实轮（`SUPPLEMENT`），应按 ADR-0062 在事实轮创建入口扩展主机子集参数，不绕过现有 `partition_mode_admission` 门禁。
