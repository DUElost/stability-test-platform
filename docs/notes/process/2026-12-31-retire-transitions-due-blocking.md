# 取消过渡登记簿到期阻断并移除 4 条历史 V1 过渡项（ADR-0051 v1.10 D8）

Status: implemented
Class: process
Date: 2026-12-31
Refs: #4757, ADR-0051 v1.10 D8

## Decision

依据 Owner 2026-12-31 裁决，执行两项治理减法：

1. **取消 `check_transitions.py` 的 `due` 到期红灯阻断（ADR-0051 v1.10 D8）**：
   - `tools/dev/check_transitions.py` 保留 schema lint、撤销 `evidence` 与 `active` 条目 `exit` 锚点可解析性硬校验；
   - `due < today` 的 `active` 条目改为通过 `find_overdue_warnings()` 输出 `[WARN]` 提醒，不再返回非零退出码阻断 CI，消除到期日无差别拦红所有 PR 的治理噪音；
   - 同步修订 `docs/adr/ADR-0051-release-unit-and-content-addressing.md`（升至 Accepted v1.10）、`docs/adr/README.md` 索引与看板、`scripts/run_gates.py`、`.github/workflows/ci.yml` 注释及 `tests/test_transitions_registry.py`。
2. **从 `docs/governance/transitions.json` 移除 4 条 `due=2026-12-31` 的历史 V1 过渡项**：
   - 移除 `dedup-scan-env-fallback-window`（代码已随 PR `#4673` 彻底收口）、`host-resources-digest-column`（仅历史只读兼容列，随 V2 统一清理）、`compat-reruns-auto-window`（V1 旧日志链人工回收策略，将被 V2 `ADR-0076` 取代）；
   - 将生产 `PLAN_RUN_RETENTION_DAYS=36500` 导致的 PG 明细表无界增长与有界保留恢复问题单独立项为正式治理 Issue **#4757** 后，移除 `plan-run-retention-disabled`。

## Alternatives

- **仅将 4 条到期日顺延至 `2027-06-30`**：拒绝。`dedup-scan-env-fallback-window` 已连续 3 次机械续期，到期阻断机制本身在单人双轨快速迭代期退化为形式主义噪音，不如一次取消到期阻断并将唯一有真实长期风险的保留期问题转入正式 Issue 跟踪。
- **彻底删除 `transitions.json` 与 `check_transitions.py`**：拒绝。当前仍有 4 条 V2 过渡项（`v2-dual-db-pool-shrink` 等）被 `ADR-0074` / `ADR-0078` 和 `structure_digest.py` 引用，保留只做结构与出口锚校验的轻量台账改动面最小、零破坏性。

## Verification

- `tools/dev/check_transitions.py --self-test`、默认检查、`--today 2027-01-01` 与 `--today 2028-01-01` 均退出 0（`--today 2028-01-01` 对剩余 4 条 V2 项输出 `[WARN]` 且不阻断）；
- `tools/dev/structure_digest.py --self-test`、`tools/dev/check_governance_surface.py --base origin/main`、`tools/dev/check_invariant_diff.py --base origin/main`、`tools/dev/check-internal-ip-leak.py` 全绿；
- 经 cgroup 内存保护 runner 运行 `tests/test_transitions_registry.py`、`tests/test_adr_index_status_2989.py`、`tests/test_doc_search.py`、`tests/test_offline_subset_guard.py`、`tests/test_adr0033_d0_d2_gates.py`：**27 passed**；
- `check:quick` 全部 Python/治理/OpenAPI live 门禁及 `eslint`/`tsc` 通过（worktree 无独立 `node_modules`，`knip` 与 `openapi-typescript` TS 重生校验留待 CI `lint` job 执行）。

## Revisit

若未来团队规模扩大且确实需要在固定窗口强制清理双轨代码，可在新的治理决策中以周期审计任务替代 PR 级时间炸弹阻断，而不恢复按日历日期无差别拦红所有 PR 的行为。
