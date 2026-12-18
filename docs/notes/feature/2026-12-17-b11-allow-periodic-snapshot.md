# B11 显式支持运行中 PERIODIC 快照（allow_periodic_snapshot）

Status: implemented
Class: feature

## Decision

在 B11（`/api/v1/jira/handoff/preflight` 与 `/bundles`）新增显式可选开关 `allow_periodic_snapshot: bool = False`，使运行中的长稳任务在未进入终态 `FINAL` 轮次前也能由平台直接完成 A 段预检与表单生成（配合 `DEDUP_FIRST` 在每轮 `PERIODIC` 自动发布到 `evidence/` 的代表证据，可直接无缝走完 B 段受控导出至 15.4）：

1. **默认仍锁终态（零破坏）**：`allow_periodic_snapshot=False`（默认）时行为完全不变，`DEDUP_FIRST` 严格要求已关闭 `FINAL`（+ `SUPPLEMENT`）轮次，`CURRENT` 仅读已登记的 `PlanRunArtifact(scan_result_xls)`。
2. **显式开启时的安全语义**（`backend/services/jira_handoff_identity.py`、`jira_handoff_builder.py`）：
   - `DEDUP_FIRST`：若截止时间前已有已关闭 `FINAL` 轮，仍走 `FINAL + SUPPLEMENT`（绝不降级已终态任务）；否则选择截止时间前**最新一轮已关闭的 `PERIODIC` 轮次**（未关闭与截止后关闭轮次均排除），维持完整主机覆盖率硬门禁，输出 `snapshot_source="periodic"`、`snapshot_round_no` 及显式非终态告警。
   - `CURRENT`：若截止前无现行 `scan_result_xls` 产物，回退读取最新已关闭的影子 `PERIODIC` 轮次（`_rounds/<id>/mtk/`）供 A 段只读预检与复核工作簿生成，同时发出明确告警提示 B 段导出仍要求代表证据位于中心存储。
   - 冻结 `manifest.json`、审计详情与复核工作簿「概览」页均显式记录 `allow_periodic_snapshot` / 快照模式，防止运行中快照与终态交付混淆；旧历史 `manifest.json` 缺省解析为 `False`。
3. **契约与前端同步**：同步更新 OpenAPI 3.1（`contracts/openapi/openapi.json`）、生成类型（`frontend/src/utils/api/generated/schema.d.ts`）、`frontend/src/utils/api/types.ts` 及 `HandoffWorkbench.tsx` 显式勾选框与 `PERIODIC #N` 标识（未勾选时不改变请求载荷）。

## Alternatives

- **方案甲（合并全部历史 `PERIODIC` 轮次分片并集）**：否决。多天长稳运行会累积数十轮 `PERIODIC`，全量重读冗余 `.xls` 代价高，且可能掩盖最新轮次主机失联/缺失；读取最新一轮已关闭的 `PERIODIC` 既保持完整扫描快照语义，又不放松覆盖率门禁。
- **方案乙（默认对 `RUNNING` 任务静默放开 `PERIODIC`）**：否决。终态交付与运行中快照语义不同，必须由调用方显式勾选 opt-in 并在产物与告警中醒目标注。

## Verification

- 后端服务与 API 测试：`scripts/run_pytest.py backend/tests/services/test_jira_handoff_periodic_snapshot.py backend/tests/services/test_jira_handoff_b11_u1.py backend/tests/api/test_jira_handoff_api.py -q`
- 前端单测与静态守卫：Vitest (`HandoffWorkbench.test.tsx` + `jiraHandoff.test.ts`)、`tests/test_frontend*.py`
- OpenAPI 同步与全量静态门禁：`tools/dev/export_openapi.py --write` + `scripts/run_gates.py check:quick`

## Revisit

- 待 `DEDUP_FIRST` 在生产 MTK 放量后，结合 `HandoffWorkbench` 实机验证运行中 `PERIODIC` 快照从 A 段预检到 B 段导出 15.4 的完整耗时与告警展示效果。
