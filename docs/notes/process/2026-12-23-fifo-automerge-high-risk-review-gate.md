# FIFO 自动合入队列高危路径机械复核闸门（#4622）

Status: implemented
Class: process

## Decision

按 #4622（承接 #4611 审计中 B21 八连零复核直合与 PR #4618 复发）在
`scripts/ci/pr-automerge-queue.sh` 的 `eligible` 过滤层增加极窄高危路径机械复核闸门，
保持 #1783 / #2646 的凭据边界不变（不扩 PAT scope、不恢复 LLM 自动审查）：

1. **清单唯一事实源**：新建 `scripts/ci/high-risk-paths.txt`，仅含 #4622 列举的 10 条
   shell glob 模式（CSRF 中间件、`agent-go/internal/priv/*`、`stp_agent_priv.py`、
   `tool_manifest.json`、Alembic `versions/*`、`tools/ops/wizard_*`、`device_return.py`、
   `lease_manager.py`、队列脚本自身与 `enable-auto-merge.yml`），后续按 #855 棘轮单调增补。
   两个执行同一队列脚本的 workflow（`enable-auto-merge.yml`、`pr-update-branch.yml`）
   的 sparse-checkout 同步加入该清单文件。
2. **放行判据兼容单人维护者仓库**：不依赖 `reviewDecision == APPROVED`；满足任一即放行：
   - 复核通过评论：正文含 `<!-- stp-review-pass -->` 或 `结论：通过`，且创建时间晚于当前
     head 提交（或评论内以 `sha=<7–40 位十六进制>` 绑定当前 head，旧提交上的复核不会放行
     新提交）；闸门自身提示评论带 `stp-high-risk-gate:` 标记，不参与放行判定；
   - Owner 人工放行标签 `review/verified`。
3. **零队头阻塞**：未放行高危 PR 与 draft / `frontend-major` 同层跳过 `filtered`（不成为
   队首、不启用 auto-merge），已误挂 `autoMergeRequest` 时立即 `--disable-auto`；其后普通
   PR 照常按 FIFO 成为队首合入。跳过时打印命中规则与原因，并下发按当前 head sha 幂等的
   提示评论；不触发 `ci/queue-blocked` 告警。
4. **Fail-closed**：读取 PR 文件列表（含 `files` 达 100 条时 REST 分页兜底）、标签、评论、
   最新提交时间任一失败，或高危清单不可读时，本轮跳过该 PR，不静默放行。
5. **文档与回归**：更新 `docs/development/repository-workflow.md`「PR 与 Merge Queue」节；
   在 `tests/test_automerge_queue_alerts.py` 增加红/绿双向离线单测（未复核高危跳过且不阻塞
   后续普通 PR、旧复核时间戳/sha 双形态失效、有效评论与标签放行、四类读取失败 fail-closed、
   提示评论幂等且不自证放行、100 条截断 REST 兜底、全部 10 条清单模式命中、普通 PR 零影响）。

威胁模型：防「多 Harness 高吞吐并行下漏做复核」的误改复发，不防刻意伪造复核标记；评论
作者身份不做账号级隔离（单人维护者仓库中各 Harness 可能共用同一 GitHub 身份）。

## Alternatives

- **硬依赖 GitHub 原生 `reviewDecision == APPROVED`**：否决。PR 作者无法对自己的 PR 提交
  `APPROVED` review，单人维护者仓库下会永久锁死高危路径合入。
- **未放行高危 PR 卡住队头**：否决。#4622 明确要求零队头阻塞；卡队头会让一个待复核 PR
  暂停其后所有普通 PR 的 FIFO 合入。
- **仅靠文档/SOP 写「必须复核」**：否决。B21 与 PR #4618 已两次证伪软约束收敛性。
- **把路径清单内联在脚本里**：否决。外置文件更易按 #855 棘轮审查增补并被单测锁定；
  sparse-checkout 依赖在两条 workflow 同步补齐。
- **由 LLM / PR-Agent 自动判定复核**：越界。`docs/governance/out-of-scope.md` 已裁定
  PR-Agent 保持退役；本闸门只做确定性机械判据。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py tests/test_automerge_queue_alerts.py -q`
  → `51 passed in 12.44s`（含 #4622 新增红/绿场景与既有 #1246/#1761/#1792/#2556/#2624/#2646 回归）
- `./scripts/project_python.sh scripts/run_pytest.py tests/ -q`
  → `2857 passed, 20 skipped in 490.29s`
- `./scripts/project_python.sh -m ruff check tests/test_automerge_queue_alerts.py` → All checks passed
- `bash -n scripts/ci/pr-automerge-queue.sh` → 通过
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → 在 `knip` 处失败：
  共享 `frontend/node_modules` 缺少 `openapi-typescript` 可执行文件（`npm run knip` 在 main
  检出同样 exit 1，非本次改动引入）。跳过该环境缺口后逐个运行剩余 quick gate：
  `compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、
  `inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、
  `sync-db-ratchet` 通过；`openapi-drift` 因同一缺失二进制失败。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、
  `pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- 若 Owner 变更放行标记/标签约定（例如改用 GitHub Review API 或新标签），同步修改
  `scripts/ci/pr-automerge-queue.sh` 常量与 `docs/development/repository-workflow.md`，
  并补对应红/绿用例。
- 若未来引入多账号复核者身份（不再共用单一 GitHub 身份）或组织要求机器校验复核者独立性，
  可在 `scan_review_traces` 增加评论作者与 PR 作者的隔离判据；当前单人维护者仓库不启用。
- 若 `gh pr list --json files` 截断上限或 REST 分页行为变化，复核
  `row_files_json` 的 100 条阈值与 `tests/test_automerge_queue_alerts.py` 的截断用例。
- 若仓库启用 GitHub Merge Queue 或更改 FIFO 队列实现，本闸门需迁移到等价入口，避免只守
  旧队列路径。
