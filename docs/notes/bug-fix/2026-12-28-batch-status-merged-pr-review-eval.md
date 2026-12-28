# 修复 batch_status.py 已合入 PR 事后补评绑定合并 SHA 导致的假过期告警

Status: implemented
Class: bug-fix

## Decision

在 `tools/dev/batch_status.py::evaluate_pr_review_status` 中为已 `MERGED` PR 增加两步精确修正（仅作用于只读观测面板，不触碰 `scripts/ci/pr_review_gate.py` 线上合入闸门，也不影响 `OPEN` PR 判定）：

1. **合入时刻合规复核（`review-pass-before-merge`）**：当 `MERGED` PR 的全量评论结果落入 `stale-review` / `stale-review-sha`（且不存在事后 `review-rejected` 翻红）时，按 `createdAt <= mergedAt` 切片复算合入瞬间的复核结论；若合入前本身已合法通过（如 PR `#4701` 合入前已绑定真实代码提交 `eb25563a72` 通过，合入 42 分钟后另有工作面补发绑定 `web-flow` 合并提交 `be85b7d1dc` 的补充确认评论），判为 `PASSED`。
2. **合入后激活前补评兼容末尾 `web-flow` 合并提交（`review-pass-merge-head-sha`）**：新增 `_trailing_web_flow_merge_oids()` 收集 commits 末尾连续的 GitHub 服务端自动 `update-branch` 合并提交；若合入后补做复核绑定了该合并提交 SHA（其下无未审新代码改动）且无翻红，同样判为 `PASSED`。
3. **保留真风险**：合入前存在未审新代码提交的 PR 仍判 `STALE`；合入前/后收到 `结论：需修改` / `结论：退回规划者` 翻红的 PR 仍优先返回 `MERGED_WITH_REJECTION`。

## Alternatives

- **对已 `MERGED` PR 一刀切丢弃 `mergedAt` 之后的全部评论**：否决——会误吞 ADR-0058 D9 的「合入后激活前补做复核通过」与「合入后发现漏洞翻红」两类真实治理信号。
- **放宽 `scripts/ci/pr_review_gate.py` 允许 `sha=` 匹配 `web-flow` 合并提交**：否决——对 `OPEN` PR 保持只认真实代码提交 SHA 是更严格的安全语义；仅在只读看板事后观测层修正 `MERGED` PR 即可，零影响线上队列。

## Verification

- `.venv/bin/python tools/dev/batch_status.py --self-test`
- `.venv/bin/python scripts/run_pytest.py tests/test_batch_status.py -q`（含 4 场景回归矩阵）
- 实网核验：`.venv/bin/python tools/dev/batch_status.py --issue 4682`（验证 `#4701` 与 `#4702` 均正确显示 `MERGED / 通过 / GREEN / -`）
- 治理与静态门禁：`ruff`、`py_compile`、`gov-surface`、`invariant-diff`、`ip-leak`

## Revisit

- 若未来实网再出现非 `web-flow` 类型的合入后补评形态，需结合真实样本补充到回归矩阵，严禁弱化真未审新代码提交与翻红检测。
