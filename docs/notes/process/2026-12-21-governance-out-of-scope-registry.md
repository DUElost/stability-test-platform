# 建立仓内已裁定边界清单（docs/governance/out-of-scope.md，P1）

Status: implemented
Class: process

## Decision

在既有的 L1 治理目录 `docs/governance/` 下新增单文件清单 [`docs/governance/out-of-scope.md`](../../governance/out-of-scope.md)，并在 [`docs/DOC-MAP.md`](../../DOC-MAP.md)「文档分层与核心入口」补充一行索引指针（同步刷新「最后更新」日期）：

- **定位**：集中收录「经 Owner 正式裁定不实施或维持现状、且易被新会话/其他 Harness 反复重提」的 8 条高共识边界（仓库保持公开、`pr-backend-tests-informational` 非阻塞、PR-Agent 保持退役、不做前端全量日志查看器、不建中心术语表、不实施 `#4456` 代码护栏、不重建单源 skill HOLLOW 探测体系、不弱化 Unisoc G3 串号边界校验）；
- **结构纪律**：每条强制包含「裁定结论 · 裁定出处 · 复议触发条件」三要素，不设日历过期门禁，避免制造类似已退役 S7b 的墙钟阻断税；
- **零常驻上下文膨胀**：不写入 `AGENTS.md`（保留其 80 行常驻预算），通过 `docs/DOC-MAP.md` 与 `doc_search.py` 的 L1 自动检索按需触达。

## Alternatives

- **仿照根目录 `.out-of-scope/*.md` 一事一文件**：否决——STP 已有 `docs/governance/` 作为 L1 治理目录且现有条目仅 8 条，单表文件更利于新会话一次扫清、零碎片维护成本。
- **把已否决列表直接写进 `AGENTS.md`**：否决——会挤占 `AGENTS.md` 常驻预算，且非规划/提案类会话无需每轮加载这些历史边界。

## Verification

- `./scripts/project_python.sh tools/dev/doc_search.py "已裁定边界" --limit 3` → 命中 `docs/governance/out-of-scope.md`（L1 现行权威首位）与 `docs/DOC-MAP.md`
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_doc_search.py tests/test_transitions_registry.py -q` → **14 passed**
- `./scripts/project_python.sh tools/dev/check_governance_surface.py --check --base origin/main` → OK（S1–S15、S5x 阻塞项全绿）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4893 个文件无真实内网主机地址）
- `docs/governance/out-of-scope.md` 相对链接校验 → 0 断链
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 当条目增长超过 30 条或单表难以按领域扫读时，再评估按领域分段或拆分为子文件；
- 任一条目满足其「复议触发条件」并经 Owner 做出新裁决时，在同一变更 PR 中移除或更新该行。
