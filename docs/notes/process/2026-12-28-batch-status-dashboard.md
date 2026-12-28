# 新增只读批次状态四态看板 tools/dev/batch_status.py

Status: implemented
Class: process

## Decision

新增严格只读的开发观测脚本 `tools/dev/batch_status.py`（仅依赖 Python stdlib，零副作用、不修改本地 Registry、不新增持久字段或 GitHub 标签），并在 `docs/development/repository-workflow.md`「批次交付流程（ADR-0058）」节补入入口说明：

1. **单一权威复用**：直接导入 `scripts/ci/pr_review_gate.py` 的高危路径/声明自证触发、`web-flow` 自动更新分支跳过、评论身份校验与新鲜度/翻红裁决，以及 `tools/dev/queue_head_telemetry.py` 的 Required Check 口径（`SUCCESS`/`NEUTRAL`/`SKIPPED`），消除双轨解析漂移；在否决态下细判 `结论：退回规划者` 与 `结论：需修改`。
2. **单次 GraphQL 采集与精准归属**：单批次仅发 1 次 GraphQL 查询拉取交叉引用 PR、开放子单元单、提交、强推、评论与最新提交 `statusCheckRollup`；通过标题 `#<批次号>` / 批次代号 / `Refs #<批次号>` / 批次评论提及区分本批单元 PR 与外部顺带提及 PR（默认折叠外部提及）。
3. **可行动异常告警**：输出 `MERGED_WITH_REJECTION`（否决态直合）、`UNREVIEWED_MERGED`（零复核直合）、`UNREVIEWED_READY`（非 draft 未复核）、`READY_FOR_OWNER_FLIP`（复核与 CI 均绿、待 Owner 翻 ready）、`RETURN_TO_PLANNER`、`CHANGES_REQUESTED`、`REVIEW_STALE`、`CI_FAILED`、`ALL_PRS_MERGED_STILL_OPEN`、`STALE_BATCH`；支持 `--all`（最多 4 并发拉取并按号保序输出）、`--issue N`、`--json`、`--stale-days`、`--include-related` 与离线 `--self-test`。

## Alternatives

- **用 `gh pr list --search "<batch>"` 全文搜索发现关联 PR**：实测会命中正文/diff 偶发包含相同数字的无关 PR（如搜 `4683` 捞出 `#188`/`#252`）；改用 GraphQL `CROSS_REFERENCED_EVENT` 加 `classify_pr_relation()` 精准归类。
- **独立维护一套批次复核评论正则**：与 `scripts/ci/pr_review_gate.py` 存在长期漂移风险；直接复用 `pr_review_gate` 纯函数并仅在其否决分支细判「退回规划者」。
- **新增 GitHub 标签或本地持久化缓存跟踪批次状态**：违背 ADR-0058 D6 / D13 不增字段/标签原则；保持纯只读实时解释器（同 `queue_head_telemetry.py`）。

## Verification

- `.venv/bin/python tools/dev/batch_status.py --self-test`
- `.venv/bin/python scripts/run_pytest.py tests/test_batch_status.py -q`
- 实网只读冒烟：`.venv/bin/python tools/dev/batch_status.py --all` 与 `--issue 4624`
- 非前端静态与治理门禁（`ruff`、`compileall`、`gov-surface`、`inner-imports`、`ip-leak`、`invariant-diff` 等）

## Revisit

- 若未来仓库活跃开放批次超过单页 `gh issue list --limit 100` 或单批次交叉引用超过 100 个事件，可为 GraphQL `timelineItems` 补充 `endCursor` 翻页；
- 若出现按 `batch_status.py --json` 对接结构日报或自动化只读巡检的需求，可在不引入写副作用的前提下扩展聚合汇总字段。
