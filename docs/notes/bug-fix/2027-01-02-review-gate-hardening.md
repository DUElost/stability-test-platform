# 修复 FIFO 复核闸门与队列脚本 5 处可靠性与旁路缺陷（#4763 P1-17）

Status: implemented
Class: bug-fix

## Decision

针对 `#4763` P1-17 实证定位的 FIFO 自动合入复核闸门漏洞，在 `scripts/ci/pr_review_gate.py`、`scripts/ci/pr-automerge-queue.sh`、`.github/workflows/enable-auto-merge.yml` 与 `tests/test_automerge_review_gate.py` 完成 5 处确定修复，并同步复用 GraphQL 字段常量将 `pr_review_gate.py` 维持在 1,048 行基线以内：

1. **修复行内反引号误放行**：HTML 标记提取（`stp-review-pass` / `stp-require-review`）先剥离全部行内反引号片段；结论行判定剥离含冒号或 `<` 的行内代码片段，使 `` `<!-- stp-review-pass -->` `` 与 `` `结论：通过` `` 讨论示例不再误放行，同时保留 `` - `结论`：通过 `` 既有合法格式；
2. **修复开放 PR `update-branch` 误判 `stale-review-sha`**：`fetch_pr_evidence_graphql` 同步收集位于最新真实代码提交之后的尾随 GitHub 签名 `update-branch` SHA 列表，`evaluate_review_evidence` 允许 `sha=` 绑定匹配 `code_sha` 或尾随自动同步 SHA，而任意新代码提交仍立即判 `stale-review-sha`；
3. **补齐轴 1 高危路径盲区**：将 `.github/workflows/ci.yml`、`scripts/run_gates.py`、`docs/governance/transitions.json`、`backend/core/security.py`、`backend/api/routes/auth.py`、`backend/core/database.py`、`backend/services/admission_v2.py`、`backend/services/trigger_v2.py`、`backend/services/abort_v2.py` 增补进 `HIGH_RISK_EXACT_PATHS`；
4. **消除两处 `--disable-auto` 失败双队首与硬故障静默绿灯**：`pr-automerge-queue.sh` 对等待队列改用「先撤销全部非队首 auto-merge，再挂新队首」的两段式顺序（移除 `L491` `|| true`），任一撤销失败或闸门缺失/崩溃/畸形输出/条数失配时先尽力开去重 `ci/queue-blocked` issue 再 `exit 1` 中止（瞬时 GitHub API 错误仍保序 `exit 0` 自愈）；
5. **消除 `review/verified` 新提交永久旁路（含 `draft → push → ready` 与 fail-closed）**：`enable-auto-merge.yml` 允许带 `review/verified` 的 draft `synchronize` 进入 job，并在 `synchronize` 与 `ready_for_review` 均调用 `pr_review_gate.py --revoke-verified-if-code-push` 按 `LabeledEvent` 与最新真实代码/强推时间比对新鲜度；异常与空提交节点均抛 `ApiError` 并 `return 1` 阻断后续 reconcile；
6. **同步 `tools/dev/batch_status.py`**：同步改调 `find_latest_code_commit_and_trailing_updates` 并传入 `trailing_update_shas`，保证开放 PR 观测口径与 `pr_review_gate.py` 一致。

## Alternatives

1. **在 `synchronize` 事件无条件摘除 `review/verified`**：FIFO 自动 `update-branch` 会触发 `synchronize`，无条件摘除会造成「加标签 → 自动同步 → 摘标签 → 被拦截」死循环；核验 `LabeledEvent` 时间戳与 GitHub 签名 `update-branch` 可彻底避免；
2. **把 `pr_review_gate.py` 拆为多文件模块**：`enable-auto-merge.yml` 与 `pr-update-branch.yml` 均从 `ref: main` 按精确路径做 `sparse-checkout`，单文件自包含更利于零耦合部署，去重 GraphQL 模板后行数低于 1,048 行封顶。

## Verification

- 本地确认 `scripts/ci/pr_review_gate.py` 与 `tools/dev/batch_status.py` 均在 `tools/dev/check_god_files_ceiling.py` 全仓棘轮封顶内，`bash -n scripts/ci/pr-automerge-queue.sh` 与 `enable-auto-merge.yml` YAML 解析通过；
- 本地执行 `tests/test_automerge_review_gate.py` 全部纯 Python 单元用例与 `tests/test_batch_status.py` 全量用例通过（依赖 Bash 4+ `mapfile` 的 E2E 用例于 macOS Bash 3.2 跳过，待远端 `ubuntu-latest` CI 的 `pr-repo-tests`（经 required 聚合 `pr-agent-tests`）全量运行）；
- 本地通过 `check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py`、`check_invariant_diff.py`、`check_transitions.py`、`doc_search.py --self-test`、`ruff`、`compileall`；
- 待远端 required CI 全绿并经独立复核通过后合入（本 PR 命中轴 1 自保路径，按设计须显式复核放行）。

## Revisit

- 后续若新增必须强制单审的 V2 核心状态机或部署脚本，按棘轮单调增补进 `HIGH_RISK_EXACT_PATHS` 并在 `tests/test_automerge_review_gate.py` 同步加用例。
