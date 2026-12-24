# FIFO 自动合入队列高危与声明自证机械复核闸门（#4622 v1.1）

Status: implemented
Class: process

## Decision

按 `#4622` 细化实现方案 v1.1（Owner 2026-12-24 裁决确认选项 A、拆独立文档 PR 同步 `ADR-0058` v1.9、基于 v1.1 直接更新替换 draft PR `#4648`），在 FIFO 自动合入队列增加极窄机械复核闸门，同时保持 `#1783` / `#2646` 凭据边界与 `docs/governance/out-of-scope.md` 边界不变：

1. **薄 Python 判定器 + Bash 队列薄接线**：新增仅依赖 Python 3.10+ 标准库的 `scripts/ci/pr_review_gate.py`，从 stdin 接收候选 PR JSON 数组并输出结构化决策；`scripts/ci/pr-automerge-queue.sh` 在 `eligible → filtered` 过滤层单次批处理调用，并同步更新 `enable-auto-merge.yml` 与 `pr-update-branch.yml` 的 `sparse-checkout`（四文件同 PR 原子落地）。
2. **极窄双轴拦截谓词（选项 A，均不可被正文豁免）**：
   - **轴 1（静态高危路径硬闸）**：锁定 12 条高危路径/前缀（CSRF 中间件、`agent-go/internal/priv/`、`stp_agent_priv.py`、`tool_manifest.json`、`backend/alembic/versions/`、`tools/ops/wizard_`、`device_return.py`、`lease_manager.py`、队列脚本、本闸门脚本及两条队列 workflow）。优先走 `gh pr list --json files` 零额外 REST 快路径（`<100` 文件且无 `RENAMED`/`COPIED`）；超 100 文件或含重命名/复制时 fallback `gh api --paginate --slurp /pulls/{N}/files` 同时校验 `filename` 与 `previous_filename`。
   - **轴 2（PR 声明自证与显式标签）**：剥离围栏代码块与 `>` 引用行后，匹配正文独立行 `门型`（仅含 `单向门` 且不含 `双向门`，避免误杀 PR 模板占位符）、独立行 `合入前复核：必须`、`<!-- stp-require-review -->` 或 `review/required` 标签；同步在 `docs/development/ai/batch-planning.md` §4 为「必须复核」单元增补固定声明行 `合入前复核：必须`。
3. **放行判据、公开仓防线与新鲜度校准**：
   - Owner 添加 `review/verified` 标签直接放行（零 GraphQL 调用）；
   - 独立复核评论须来自维护者或协作者（`authorAssociation ∈ {OWNER, MEMBER, COLLABORATOR}`，在 `enable-auto-merge.yml` 与 `pr_review_gate.py` 双层校验），命中独立行 `结论：通过` 或 `<!-- stp-review-pass -->` / `<!-- stp-review-pass: sha=<7–40 hex> -->`，且之后不存在更新的 `结论：需修改` / `结论：退回规划者` 翻红评论（同条评论同时含通过与否决按否决处理；PR `body` 与自身提示评论不参与放行）；
   - 依据实测 GitHub GraphQL 字段自动跳过服务端 `update-branch` 合并提交（`parents.totalCount == 2 ∧ signature.isValid ∧ signature.wasSignedByGitHub ∧ signature.signer.login == "web-flow" ∧ committer.email == "noreply@github.com" ∧ ^Merge branch 'main' into `，末尾全自动 merge 时按游标向前翻页上限 5 页），并纳入 `HEAD_REF_FORCE_PUSHED_EVENT` 时间线；合法 `sha=` 绑定优先于时间戳比对；`comments(last: 50)` 不因讨论超 50 条历史评论锁死 PR。
4. **零队头阻塞、保序容错与自审防线**：
   - 确认被拦截 PR 不入 `filtered`、主动 `--disable-auto`、按 `databaseId` 走 REST PATCH 幂等更新提示评论（不使用 `--edit-last`），不阻塞后车普通 PR，不触发 `ci/queue-blocked`；
   - 只读 API 经 3 次短退避重试仍失败（`api-error-fail-closed`）或闸门脚本缺失时，严禁发/改提示评论；未挂 auto-merge 跳过，已挂 auto-merge 时保序退出 reconcile（`exit 0`），杜绝偶发 502 踢飞真队首与后车插队；
   - `enable-auto-merge.yml` 全事件统一固定 `ref: main`（防未审 PR 自审队列脚本），补同仓与非 draft 过滤，并新增 `pull_request`（`labeled`/`unlabeled`/`edited`）与强过滤 `issue_comment`（`created`/`edited`/`deleted`）秒级解封触发。

## Alternatives

- **沿用 `#4648` 初版纯 Bash + `high-risk-paths.txt`**：否决。缺少轴 2 声明自证、公开仓评论身份校验、`update-branch` 跳过与翻红拦截，且在 Bash 内手写多页解析与时间比对易复发 `#1549` / `#2075` 同类缺陷。
- **首期纳入轴 3（按批次 PR 标题正则兜底）**：暂不纳入（Owner 2026-12-24 裁决选项 A）。实测近 50 PR 标题形态分散且存量低风险批次模板无豁免行，易产生噪音；先靠轴 2 固定声明行落盘，若后续复发再按 `#855` 棘轮追加。
- **同 PR 一并修订 `ADR-0058` v1.9**：否决（Owner 2026-12-24 裁决拆独立文档 PR）。`ADR-0058` 升版触发 S12 联动多份共享元文件，混入需 `workflow` scope 手工合入的代码 PR 会放大冲突面。
- **硬依赖 GitHub 原生 `reviewDecision == APPROVED` 或恢复 PR-Agent**：否决。单人维护者仓库无法自批自身 PR；`out-of-scope.md` 已裁定 PR-Agent 保持退役。

## Verification

- `bash -n scripts/ci/pr-automerge-queue.sh` → 通过（exit 0）
- `./scripts/project_python.sh -m py_compile scripts/ci/pr_review_gate.py tests/test_automerge_review_gate.py tests/test_automerge_queue_alerts.py` → 通过（exit 0）
- `./scripts/project_python.sh -m ruff check scripts/ci/pr_review_gate.py tests/test_automerge_review_gate.py tests/test_automerge_queue_alerts.py` → `All checks passed!`
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_automerge_review_gate.py tests/test_automerge_queue_alerts.py -q` → `80 passed in 11.45s`（覆盖 v1.1 第五节全部 20 项红/绿清单、第 1 轮复核新增 GraphQL `data: null`/局部 `errors` 与 bot-notice 隔离回归、workflow YAML 契约及既有 33 项告警/自愈回归）
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_automerge_review_gate.py tests/test_automerge_queue_alerts.py tests/test_approve_pending_workflow_runs.py tests/test_queue_head_telemetry_bootstrap.py tests/test_main_ci_backstop_guards.py tests/test_source_scan_anchor_ratchet.py -q` → `104 passed in 26.39s`
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → `schema-at-head`（WARN 跳过，无 `DATABASE_URL`）、`env-inventory`、`ruff`、`eslint`、`tsc` 全通过，在 `knip` 处因本机共享 `frontend/node_modules` 缺 `openapi-typescript` 失败（与本次改动无关）；随后逐项运行剩余全部静态门禁：`compileall`、`layering`（C1–C5）、`orphan-models`、`gov-surface`（S1–S15/S5x）、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet`、`ip-leak`、`invariant-diff` 全部 `[OK]` 通过。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）及上线后首个高危 PR 的真实 GitHub `issue_comment` / `labeled` 秒级解封实测。

## Revisit

- 本 PR 合入生效后，立即另开独立文档 PR 落地 `ADR-0058` v1.9 修订注及 S12 联动治理文档更新。
- 若冲刺期同时挂起 40–100 个含长正文与大量文件的 open PR，导致 `gh pr list --limit 100 --json ...,body,files` 触发 GraphQL 超时或 502，应拆出 `files` 延迟按需查询或收窄单次拉取字段。
- 若后续再出现非轴 1 业务批次 PR 漏写 `合入前复核：必须` 且零复核直合的复发，按 `#855` 棘轮评估在 `pr_review_gate.py` 追加轴 3。
- 若仓库未来启用 GitHub Web UI `Resolve conflicts`（与 `update-branch` 同具 `wasSignedByGitHub == true` 签名特征），需评估是否收紧或改用其他提交溯源判据。
- 若仓库迁移至 GitHub 原生 Merge Queue 或启用多账号独立复核身份隔离，同步调整放行判据与触发入口。
