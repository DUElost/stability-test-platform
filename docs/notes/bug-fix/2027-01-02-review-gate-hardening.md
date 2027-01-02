# 修复 FIFO 复核闸门与队列脚本 5 处可靠性与旁路缺陷（#4763 P1-17）

Status: implemented
Class: bug-fix

## Decision

针对 `#4763` P1-17 实证定位的 FIFO 自动合入复核闸门漏洞，在 `scripts/ci/pr_review_gate.py`、`scripts/ci/pr-automerge-queue.sh`、`.github/workflows/enable-auto-merge.yml` 与 `tests/test_automerge_review_gate.py` 完成 5 处确定修复，并同步复用 GraphQL 字段常量将 `pr_review_gate.py` 维持在 1,048 行基线以内：

1. **修复行内反引号误放行**：HTML 标记提取（`stp-review-pass` / `stp-require-review`）先剥离全部行内反引号片段；结论行判定剥离含冒号或 `<` 的行内代码片段，使 `` `<!-- stp-review-pass -->` `` 与 `` `结论：通过` `` 讨论示例不再误放行，同时保留 `` - `结论`：通过 `` 既有合法格式；
2. **修复开放 PR `update-branch` 误判 `stale-review-sha`**：`fetch_pr_evidence_graphql` 同步收集位于最新真实代码提交之后的尾随 GitHub 签名 `update-branch` SHA 列表，`evaluate_review_evidence` 允许 `sha=` 绑定匹配 `code_sha` 或尾随自动同步 SHA，而任意新代码提交仍立即判 `stale-review-sha`；
3. **补齐轴 1 高危路径盲区**：将 `.github/workflows/ci.yml`、`scripts/run_gates.py`、`backend/core/security.py`、`backend/api/routes/auth.py`、`backend/core/database.py`、`backend/services/admission_v2.py`、`backend/services/trigger_v2.py`、`backend/services/abort_v2.py` 增补进 `HIGH_RISK_EXACT_PATHS`；
4. **消除 `--disable-auto` 失败双队首与硬故障静默绿灯**：`pr-automerge-queue.sh` 在被拦截 PR 撤销 auto-merge 失败时立即 `exit 1` 中止，杜绝给后续 PR 重复挂 auto-merge；闸门脚本缺失、非零退出、畸形输出或条数失配等硬故障改为 `exit 1` 显性暴露（瞬时 GitHub API 错误仍保持保序 `exit 0` 自愈）；
5. **消除 `review/verified` 新提交永久旁路**：在 `enable-auto-merge.yml` 中 `pull_request: synchronize` 且带 `review/verified` 时，先经 `pr_review_gate.py --revoke-verified-if-code-push` 判定顶部提交——真实新代码推送自动摘除 `review/verified`，GitHub 签名自动 `update-branch` 保留防死循环。

## Alternatives

1. **在 `synchronize` 事件无条件摘除 `review/verified`**：FIFO 自动 `update-branch` 会触发 `synchronize`，无条件摘除会造成「加标签 → 自动同步 → 摘标签 → 被拦截」死循环；检查顶部提交是否为 GitHub 签名 `update-branch` 可彻底避免；
2. **把 `pr_review_gate.py` 拆为多文件模块**：`enable-auto-merge.yml` 与 `pr-update-branch.yml` 均从 `ref: main` 按精确路径做 `sparse-checkout`，单文件自包含更利于零耦合部署，去重 GraphQL 模板后行数已低于 1,048 行封顶。

## Verification

- 本地确认 `scripts/ci/pr_review_gate.py` 行数降至 1,033 行（≤ 1,048 基线），`bash -n scripts/ci/pr-automerge-queue.sh` 与 `enable-auto-merge.yml` YAML 解析通过；
- 本地执行 `tests/test_automerge_review_gate.py` 全部 48 项纯 Python 单元用例及尾随 `update-branch` SHA 逻辑断言通过（11 项依赖 Bash 4+ `mapfile` 的 E2E 用例于 macOS Bash 3.2 跳过，待远端 `ubuntu-latest` CI `pr-agent-tests` 全量运行）；
- 本地通过 `check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py`、`check_invariant_diff.py`、`check_transitions.py`、`doc_search.py --self-test`、`ruff`、`compileall`；
- 待远端 required CI 全绿并经独立复核通过后合入（本 PR 命中轴 1 自保路径，按设计须显式复核放行）。

## Revisit

- 后续若新增必须强制单审的 V2 核心状态机或部署脚本，按棘轮单调增补进 `HIGH_RISK_EXACT_PATHS` 并在 `tests/test_automerge_review_gate.py` 同步加用例。
