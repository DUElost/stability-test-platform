# 独立复核按门型分层减负与批次激活前真实中间件合拢冒烟

Status: implemented
Class: process

## Decision

承接 PR `#4781`（退役 PR 侧信息性全量后端测试并并行分片 `pr-agent-tests` 将必需 CI 关键路径压回 ~3.5 分钟）后，在不改变 `ADR-0058` 既定执行语义、不修改 `role-cards.md` 硬门禁、不新增 Registry 字段/标签/CI 门禁的前提下，针对近期 GitHub 实证暴露的「单 PR 重审覆盖过宽（近 30 已合入 PR 中剔除依赖单后 20/24 = 83% 走重型独立复核）、双向门模板措辞引发无谓返修、但 `#4763` 仍暴露 10 项跨 PR 接线断链与 Mock 盲区 P0」问题，把 `ADR-0058` D6「复核按风险分档」与激活前横向合拢核查具体化到现行指引与方法文档中：

1. **规划分档默认标「否」，仅高危/单向门/并发升格「必须」**（[`batch-planning.md`](../../development/ai/batch-planning.md) Living v1.9）：
   - 明确「必须复核」触发条件（`#4622` 轴 1 高危路径、单向门变更、数据丢失/安全边界、跨端并发状态机/锁序/恢复）与「默认标否」范围（只读前端展示/子组件、文档/SOP/台账整理、纯测试/脚手架补齐、单模块低风险可逆修复）；
   - 明确规划者不得仅因「属于同一批次」将双向门低风险单元顺手标为 `合入前复核：必须`，并同步 `pr-agent-tests` 分片后的 3–4 分钟拦截口径。
2. **复核强度两档化 + 去仪式化反打回纪律**（[`batch-review.md`](../../development/ai/batch-review.md) Living v1.8、[`negative-evidence.md`](../../development/ai/methods/negative-evidence.md) Living v1.2、[`.claude/skills/pr-review-dual-axis/SKILL.md`](../../../.claude/skills/pr-review-dual-axis/SKILL.md)）：
   - 深度复核（高危/单向门/并发状态机/标 `必须` 的核心 PR）保持隔离工作树 + 完整调用点清单 + 全局不变量穿透 + 可逆变异或模型检查/真实交错验证；
   - 轻量复核（确需过目的双向门单元、只读 UI、文档/台账、合入后抽查）不要求隔离工作树逐点变异，以既有自动化测试结果或事实对账作为等价负向证据；
   - 明确只有**单向门或命中高危路径**的 PR 漏填风险、低估为双向门或缺少回滚限制时才构成阻塞性「需修改」；明确可逆的双向门 PR 仅缺少模板字面措辞一律记为**非阻塞**提示，不得单独打回整轮返修。
3. **把省出的审查预算转向批次合拢真实中间件集成冒烟**（[`batch-activation-acceptance.md`](../../development/ai/methods/batch-activation-acceptance.md) Living v1.3、[`repository-workflow.md`](../../development/repository-workflow.md)）：
   - 将原 15 分钟纸面扫读升级为面向 `#4763` 实证盲区的 4 项可执行合拢核查清单：① 生产入口可达性与死代码检查（防未注册主调度的断链）；② 跨单元契约与状态口径对齐；③ 真实中间件栈跨端冒烟（CSRF / PG testcontainers / NATS JetStream / Virtual ADB 或 Go Agent，不以离线 Mock 互证替代）；④ V1↔V2 共存锁序与双源防漂移。

## Alternatives

- **修订 `ADR-0058` 升版至 v1.10 或修改 `role-cards.md` 新增硬门禁**：否决。`ADR-0058` D6 本身已确立「复核按风险分档，不是每个 PR 都复核」原则，且 D12 第 5 条要求契约卡只汇总既有门禁不新增建议项；本次属于现有规则的细化操作指引（同 `2026-12-28` PR 审查语言合流先例），不改变执行语义，避免无谓触发 S12/S15 多元文件联动。
- **修改 `scripts/ci/pr_review_gate.py` 放宽或取消高危路径机械复核闸门**：否决。近 30 PR 实测 `#4622` 机械闸门准确拦截了 3 次高危刷机/清单 PR（`#4735`、`#4754`、`#4762`），且独立复核在高危 PR 上真拦截率达 35%（7/20），以及 `#4749` 批次 3/3 拦下并发误杀与误删磁盘报告缺陷；问题不在高危闸门过严，而在低风险双向门被习惯性标成「必须复核」。
- **为合拢集成冒烟新增 PR required CI 检查或 Registry 状态字段**：否决。违反 `ADR-0058` D6 治理预算与 PR 侧 ~3–4 分钟注意力预算；合拢冒烟发生在多单元全部合入 `main` 后的激活前窗口，由独立复核/验证工作面按清单执行即可。

## Verification

- `./scripts/project_python.sh tools/dev/check_governance_surface.py --self-test && --check --base origin/main`（校验 S1–S15、S7 skill frontmatter 与全量相对链接无断链）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check`
- `./scripts/project_python.sh tools/dev/check_invariant_diff.py --base origin/main`
- `./scripts/project_python.sh -m ruff check backend/ tools/ scripts/ tests/`
- `docs/development/writing-conventions.md` §5 逐句自查（覆盖 `.claude/skills/pr-review-dual-axis/SKILL.md` 全部新增与改动句子）
- PR Required CI（`ubuntu-latest` 实跑）：`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`（含新分片架构实跑）、`pr-migrate-empty-db`。

## Revisit

- 观察未来 2 个完整批次或连续 30 个工程 PR：若低风险双向门 PR 的重审占比未从 ~83% 明显下降，或仍高频因模板字面措辞被打回，再评估在批次模板表格增加「默认否 / 升格理由」显式列；
- 若激活前横向合拢 4 项冒烟后仍在上线首周复发跨 PR 未接线死代码或中间件绕过类 P0，再评估将对应冒烟用例沉淀为夜间 `main-ci-backstop` 的固定集成回归。
