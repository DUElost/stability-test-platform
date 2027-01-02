# 清理 #4689 Tier 0 零引用旧别名与废弃 env 样例行

Status: implemented
Class: simplification

## Decision

对减法台账 Issue #4689 的 4 项 Tier 0 候选完成全仓代码、测试、门禁与迁移边界核查后，本 PR 仅删除**100% 证实零引用且无数据库/在网节点迁移风险**的 3 处遗留代码与配置样例：

1. [`backend/agent/api_client.py`](../../../backend/agent/api_client.py)：移除 `fetch_pending_runs` 与 `update_run` 两个向后兼容别名函数（全仓 `git grep` 零活跃调用方，仅存在自身定义与历史归档设计稿文本提及）；
2. [`backend/agent/.env.example`](../../../backend/agent/.env.example)：移除文件中部残留的废弃注释样例行 `# 旧变量（仅向后兼容，不再用于并发控制）` / `# MAX_CONCURRENT_TASKS=2`（全仓代码零读取方；保留第 26 行 ADR-0026 并发模型段落中的废弃说明文字，供存量 `.env` 运维对照）。

以下 #4689 Tier 0 候选经核查**不符合零风险直删条件**，本次有意保留，避免误伤现网或制造隐性债务：

- `backend/agent/api_client.py` 中的 `complete_run`：仍被 `backend/agent/tests/test_fencing_token.py` 与 `backend/agent/tests/test_main.py` 直接调用，本次不删；
- `backend/models/plan_migration_audit.py`（`PlanMigrationAudit`）：被 [`tools/dev/check_orphan_models.py`](../../../tools/dev/check_orphan_models.py) 显式登记在 `_LEGACY_ALLOWLIST` 中，用于保持 `Base.metadata` 与 PostgreSQL 既有 `plan_migration_audit` 表对齐、防止退化为无模型幽灵表（#734），须留待未来含 `drop_table` 的 Alembic 迁移窗口再一并移除；
- `Host.agent_resources_digest`（`backend/models/host.py`）：已登记在 [`docs/governance/transitions.json`](../../governance/transitions.json)（状态 `dropped`），移除需配套 Alembic `drop_column` 与 `HostOut` API 字段契约变更，留待库表清理窗口执行；
- `backend/agent/contracts/aee_state_migration.py`：仅靠静态仓库扫描无法证实全网在役主机本地 Agent SQLite 数据库均已完成 M3 迁移，留待机群版本核验或 V1 Agent 退役时清理。

## Alternatives

- **一次性删除 #4689 Tier 0 全部 4 项**：否决。`complete_run` 仍有测试调用方，删除会破坏测试；`PlanMigrationAudit` 与 `Host.agent_resources_digest` 涉及数据库表/列与 `Base.metadata` 同步，强行删除会触发幽灵表或 schema 漂移；`aee_state_migration.py` 涉及在网 Agent 节点本地 SQLite 存量状态，缺乏现网实证前不宜静默移除。
- **连同测试迁移一并删除 `complete_run`**：否决。当前主线正并行推进 V2（#4740 等），改动 V1 Agent 既有 `test_fencing_token.py` / `test_main.py` 属于非必需扰动，收益极低，违反最小改动原则。
- **完全不动 Tier 0，等 V1 整体退役**：否决。`fetch_pending_runs`、`update_run` 与 `# MAX_CONCURRENT_TASKS=2` 已证实零引用、无运行态副作用，属于最小双向门减法，可零风险先行收口并在 #4689 留下核查结论，避免后续重复排查。

## Verification

- `.venv/bin/python -c "import backend.agent.api_client as m; assert not hasattr(m, 'fetch_pending_runs'); assert not hasattr(m, 'update_run'); assert hasattr(m, 'complete_run'); print('api_client OK')"` → `api_client OK`；
- `git grep -n "MAX_CONCURRENT_TASKS\|fetch_pending_runs\|update_run\b" backend/ tools/ scripts/ tests/ docs/development/environment-variables.md` → 仅余 `backend/agent/.env.example:26` 废弃提示与 `backend/agent/tests/test_capacity_unification.py:5` 历史注释，代码/配置样例零残留；
- `.venv/bin/python tools/dev/env_inventory.py --self-test && .venv/bin/python tools/dev/env_inventory.py --check` → 通过（373 个读取名一致）；
- `.venv/bin/python tools/dev/check_env_key_drift.py --self-test && .venv/bin/python tools/dev/check_env_key_drift.py --check` → 通过；
- `.venv/bin/python tools/dev/check_god_files_ceiling.py --self-test && .venv/bin/python tools/dev/check_god_files_ceiling.py` → 通过（1338 个手写生产/工具文件全绿）；
- `.venv/bin/python tools/dev/check_transitions.py --self-test && .venv/bin/python tools/dev/check_transitions.py` → 通过（15 条 / 4 在途一致）；
- `.venv/bin/python -m ruff check backend/ tools/ scripts/ tests/` → `All checks passed!`；
- `.venv/bin/python -m compileall -q backend/ tools/ scripts/ tests/` → 退出码 0；
- `.venv/bin/python tools/dev/check_governance_surface.py --check --base origin/main` → 通过（阻塞项全绿：S1–S15、S5x）；
- `.venv/bin/python tools/dev/check-internal-ip-leak.py` → 通过（5189 个文件无真实内网主机地址）；
- `.venv/bin/python tools/dev/check_invariant_diff.py --base origin/main` → 通过（新增行无不变量违规）；
- `.venv/bin/python tools/dev/doc_search.py --self-test` → 通过（L1–L4 分层、取代识别、过滤与排序双向验证）；
- `.venv/bin/python tools/dev/check_orphan_models.py` → 通过（无零消费方模型）；
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- 其余保留项的退出触发条件：
  1. `complete_run`：当 `backend/agent/tests/test_fencing_token.py` 与 `test_main.py` 改调 `complete_job`，或 V1 Python Agent 退役时删除；
  2. `PlanMigrationAudit` 与 `Host.agent_resources_digest`：在数据库表结构归档/清理窗口通过 Alembic 迁移（`drop_table` / `drop_column`）同步移除模型、`HostOut` 字段与 `_LEGACY_ALLOWLIST`；
  3. `aee_state_migration.py`：确认在网全部 Agent 节点本地 SQLite 均已过 M3，或 V1 Python Agent 下线时删除。
- 恢复锚点：本 PR 提交记录；若外部未纳管脚本意外依赖旧别名，可从提交历史单点还原，或直接改为调用 `fetch_pending_jobs` / `update_job`。
