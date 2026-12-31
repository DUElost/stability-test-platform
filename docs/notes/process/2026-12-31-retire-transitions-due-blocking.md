# 取消过渡登记簿到期阻断并收口 4 条历史 V1 过渡项（ADR-0051 v1.10 D8）

Status: implemented
Class: process
Date: 2026-12-31
Refs: #4757, PR #4758, ADR-0051 v1.10 D8

## Decision

依据 Owner 2026-12-31 裁决及 PR #4758 首轮复核结论，执行两项治理收口：

1. **取消 `check_transitions.py` 的 `due` 到期红灯阻断（ADR-0051 v1.10 D8，已于 PR #4758 落地）**：
   - `tools/dev/check_transitions.py` 保留 schema lint、撤销 `evidence` 与 `active` 条目 `exit` 锚点可解析性硬校验；
   - `due < today` 的 `active` 条目改为通过 `find_overdue_warnings()` 输出 `[WARN]` 提醒，不再返回非零退出码阻断 CI，消除到期日无差别拦红所有 PR 的治理噪音；
   - 同步修订 `docs/adr/ADR-0051-release-unit-and-content-addressing.md`（Accepted v1.10）、`docs/adr/README.md`、`docs/design/2026-semantic-ownership.md`、`scripts/run_gates.py`、`.github/workflows/ci.yml` 注释及 `tests/test_transitions_registry.py`。
2. **按台账 schema（`done`/`dropped` + `evidence`）将 4 条历史 V1 过渡项从在途移出，并同步所有现行文档与代码注释引用（回应 PR #4758 复核发现）**：
   - `dedup-scan-env-fallback-window` 恢复入账并标记 `status="done"`，附 `evidence` 记录 PR `#4673` 已彻底移除 `ScanRunner` / `EvidenceUploader` env 回退与 4 个退役键（余下忙碌主机热更新属常规运维，继续跟踪 `#3075`）；
   - `plan-run-retention-disabled` 恢复入账并标记 `status="dropped"`，`exit` 更新为 `issue:#4757`，附 `evidence` 记录生产 `PLAN_RUN_RETENTION_DAYS=36500` 无界增长治理已转出至独立 Issue `#4757`；
   - `host-resources-digest-column` 恢复入账并标记 `status="dropped"`，附 `evidence` 记录该列与 API 字段已于 ADR-0040 D8 R4 停写停报，保持只读兼容并在后续数据库清理/迁移压平窗口删列，不再由过渡台账主动跟踪；
   - `compat-reruns-auto-window` 恢复入账并标记 `status="dropped"`，附 `evidence` 记录 V1 `compat_reruns/` 保持人工逐笔确认回收（`backend/services/compat_rerun_retention.py`），不再计划为 V1 开自动调度窗口（撤回初版中缺乏文本依据的「将被 ADR-0076 替代」表述）；
   - 同步更新 `docs/development/environment-variables.md`、`docs/design/2026-scan-upload-merge-contract.md`、`docs/operations/agent-version-and-hot-update.md`、`docs/adr/ADR-0040-deployment-artifact-digest-protocol.md`、`backend/core/settings/scheduler.py`、`backend/storage_families.py`、`backend/.env.example`，消除悬挂引用并明确反映现态。

## Alternatives

- **在 `transitions.json` 中物理删除 4 条条目（PR #4758 初版做法）**：拒绝。首轮独立复核证实，物理删除会绕过 `done`/`dropped` 必须带 `evidence` 的 schema 审计约束，并导致多份 living 文档中的条目 ID 成为悬挂引用；改为保留条目并以 `done` / `dropped` + `evidence` 闭环，既退出 `active` 跟踪又保留完整可追溯记录。
- **保留 4 条为 `active` 并顺延 `due`**：拒绝。Owner 已明确裁决这 4 条无需继续作为在途过渡项跟踪，且 PG 保留期问题已转由正式治理 Issue `#4757` 承接。

## Verification

- `tools/dev/check_transitions.py --self-test`、默认检查、`--today 2027-01-01` 与 `--today 2028-01-01`（均退出 0，总计 15 条 / 4 条在途 V2 项，无任何 `2026-12-31` 在途项）；
- `tools/dev/env_inventory.py --self-test && --check`、`tools/dev/check_governance_surface.py --base origin/main`、`tools/dev/check_invariant_diff.py --base origin/main`、`tools/dev/check-internal-ip-leak.py`、`tools/dev/structure_digest.py --self-test`、`tools/dev/export_openapi.py --check`（live-backend）及 `check:quick` 全部 Python/治理门禁全绿（worktree 无独立 `node_modules`，前端 `eslint`/`tsc`/`knip` 与 `openapi-typescript` 留待 CI `lint` 执行；无改动任何前端文件）；
- 经 cgroup 内存保护 runner 运行 `tests/test_transitions_registry.py`、`tests/test_env_inventory.py`、`tests/test_env_example_parity.py`、`tests/test_removed_env_keys.py`、`tests/test_center_storage_families_single_source.py`、`tests/test_adr_index_status_2989.py`、`tests/test_doc_search.py`、`tests/test_offline_subset_guard.py`：**58 passed**；
- 全仓 `git grep` 复核非 `notes/reviews/archive` 文档对 4 个 id 的引用，确认全部与 `transitions.json` 中对应 `done`/`dropped` 记录及 `#4757` 一致，零悬挂引用。

## Revisit

若后续发起数据库迁移压平或正式清理 `host.agent_resources_digest` 列，可在对应迁移 PR 中删除 `backend/models/host.py`、`backend/api/schemas/host.py` 及 OpenAPI 对应字段并更新 `ADR-0040` 与本台账证据；PG 36500 天保留期治理统一在 `#4757` 推进。
