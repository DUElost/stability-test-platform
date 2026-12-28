# 审查语言合流与批次角色契约卡瘦身（P2）

Status: implemented
Class: process

## Decision

在不改变 ADR-0058 既有执行语义、不新增 Registry 字段/标签/CI 门禁的前提下，对三角色审查语言、验证做法与角色契约卡实施制度收敛：

1. **`docs/development/ai/role-cards.md` 原子化瘦身（Living v1.4）**：严格遵循 ADR-0058 D12 第 5 条「只汇总既有门禁，不新增规则」，将原 v1.3 含多子规则的长复合句按执行时序拆分为每条 ≤ 1–2 行的可执行原子门禁（规划者 14 条 / 实施者 10 条 / 复核者 9 条 + D12 方案粒度 3 角色要点），把长串历史沿革与条款出处下沉至页尾「条款出处索引」表，降低中低档位模型首扫注意力稀释。保持 4 个二级节名不变，兼容所有既有派单/复核提示词引用。
2. **审查语言与 `.claude/skills/pr-review-dual-axis/SKILL.md` 合流**：
   - `docs/development/ai/batch-review.md`（Living v1.7）：保持 ADR-0058 A/B/C 与 `pr_review_gate.py` 顶层结论行机器契约不变；A 问纳入 `## 合并风险`（Merge Danger）核对，B 问纳入全局硬不变量穿透（新路由鉴权/CSRF/纯异步 DB 传递依赖/OpenAPI、跨端共享测试向量）与抑制标记嗅探，统一证据状态标注为 `[已证实]` / `[未复现-候选]`，并在 §1 明确按对象分层选择复核工作面（方案/文档走云端 Web，核心代码 PR 优先具备隔离 worktree 与测试运行时的独立本地 CLI 会话）。
   - `.claude/skills/pr-review-dual-axis/SKILL.md`：保持 `disable-model-invocation: true` 与批外单点边界，同步对齐全局硬不变量穿透检查项与 `已证实` / `未复现-候选` 证据标签。
   - `docs/development/ai/methods/{family-scan-by-source,negative-evidence}.md`（Living v1.1）：同步全局硬不变量穿透/抑制标记嗅探，并将仓库现成工具 `tools/dev/verify_device_lease_model.py` 与 `tools/stp_selftest` 收编为状态机/恢复类独立负向证据手段。
3. **规划与激活防线补强**：
   - `docs/development/ai/batch-planning.md`（Living v1.8）与 `docs/development/ai/methods/batch-activation-acceptance.md`（Living v1.2）：方案头补关联域在途 OPEN 批次核对（配合只读 `tools/dev/batch_status.py --all`）、明确无 DB 纯逻辑反例单测优先落 `tests/` 或 `backend/agent/tests/`（借现有 2 分钟 `pr-agent-tests` 事前拦截），并增补多单元批次（≥3 核心单元）激活前 15 分钟横向合拢扫读指引。

## Alternatives

- **将 `batch-review.md` 的 A/B/C 改为 Spec/Standards 双轴输出**：否决——会破坏 ADR-0058 D8/D11/D12 既定三问契约与既有复核习惯；改为保留 A/B/C 外壳与三态结论机器契约，只将合并风险核对、全局不变量穿透和统一证据标签合流进对应小节。
- **在 `role-cards.md` 新增本次收敛的建议项（如横向合拢扫读或本地 CLI 优先）**：否决——违背 ADR-0058 D12 第 5 条「契约卡只汇总既有门禁，不新增规则」；新做法保留在 `batch-review.md`、`batch-planning.md` 与 `methods/` 中，不写入硬门禁契约卡。

## Verification

- `./scripts/project_python.sh tools/dev/check_governance_surface.py --check --base origin/main`（核验 S1–S15、S7 skill frontmatter 与全量相对链接无断链）
- `./scripts/project_python.sh tools/dev/check_invariant_diff.py --base origin/main`
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py`
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_doc_search.py tests/test_governance_m7_board_3205.py -q`
- `docs/development/writing-conventions.md` §5 逐句自查（覆盖 `.claude/skills/pr-review-dual-axis/SKILL.md` 及新改句子）

## Revisit

- 若后续实证显示多单元横向合拢扫读或核心代码本地可运行复核需升格为强制闸门，须另立 ADR-0058 修订裁决后再回填 `role-cards.md`；
- 若 `role-cards.md` 后续再出现单条超 2 行的复合门禁，应在同 PR 按时序拆分为原子条，避免重新膨胀。
