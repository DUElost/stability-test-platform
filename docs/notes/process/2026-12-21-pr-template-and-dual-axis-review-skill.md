# PR 模板补充合并风险面与批外单点双轴审查 Skill（P2）

Status: implemented
Class: process

## Decision

针对批外单点 PR 审阅的两处真实缺口实施最小增量补强（不改写 ADR-0058 既有批次复核契约）：

1. **更新 `.github/pull_request_template.md`**：
   - 在 `# Summary` 与 `## 测试` 之间新增 3 行 `## 合并风险`（**门型**：双向门 / 单向门；**爆炸半径**；**回滚路径 / 限制**），让审阅者在合并前一眼分辨可逆小改与高风险单向门变更（如 DB 迁移、不可变发布单元、协议变更）。
2. **新增 `user-invoked` 技能 `.claude/skills/pr-review-dual-axis/SKILL.md`**：
   - 设置 `disable-model-invocation: true`，**零常驻上下文负载**；
   - 明确限定用于批外单点 PR 与提交前自审，命中 ADR-0058 批次交付的 PR 必须改走 `docs/development/ai/batch-review.md`；
   - 固化三条纪律：**Spec 轴与 Standards 轴分离且不合并重排**、**功能/回归缺陷必须附运行证明（未运行标「未复现 / 候选」）**、**跳过 `check:quick` 已拦机械项并核对 `docs/governance/out-of-scope.md` 与合并风险**。

## Alternatives

- **直接改造 `docs/development/ai/batch-review.md` 把双轴/运行证明塞进批次流程**：否决——ADR-0058 v1.8 批次复核已有独立工作面、可逆变异负向证据与「未复现」标注规则，且受 ADR 治理，另立批外轻技能互不冲突。
- **把 `pr-review-dual-axis` 设为 `model-invoked`**：否决——代码审查属于用户显式发起动作，设为 `user-invoked` 避免重新增加 P0 刚压下去的常驻上下文描述税。

## Verification

- `.claude/skills/pr-review-dual-axis/SKILL.md` 相对链接校验 → 0 断链
- `./scripts/project_python.sh tools/dev/check_governance_surface.py --check --base origin/main` → OK（S1–S15、S5x 阻塞项全绿）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4899 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_doc_search.py -q` → **11 passed**
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 如果日常使用中 `## 合并风险` 出现大量空填或流于形式，复盘模板字段精简度；
- 若单点双轴审查技能在实跑中暴露出跨项目共性检查项，再按需补充至其步骤，不将其扩张为强制 CI 门禁。
