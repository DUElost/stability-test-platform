# 新增展锐稳定性结果收取 Skill（unisoc-stability-result-collect）

Status: implemented
Class: process

## Decision

在 `.claude/skills/unisoc-stability-result-collect/SKILL.md` 固化展锐（UNISOC）稳定性专项
PlanRun 的结果收取 SOP（只读摸底 → Agent `Scan-Result-GT/2026.12.01+` 活进程核对 → abort/
终态 → 过滤 ADB 扫描上送 org → 控制面 merge → 冻结 DLE → 15.4 Yloginfo 交付），并在
`monkey-aee-dedup-handoff` 的 description / 文首标明该 skill 限 MTK `aee_exp` 路径、展锐改走
新 skill，避免平台混用。

涉及文件：

- `.claude/skills/unisoc-stability-result-collect/SKILL.md`（新增）
- `.claude/skills/monkey-aee-dedup-handoff/SKILL.md`（分流提示）
- `docs/notes/process/2026-12-02-unisoc-stability-result-collect-skill.md`

写作规范：新增与改动的 SOP 句子按 `docs/development/writing-conventions.md`（ADR-0059）书写
与自查。协议细节仍指向 `docs/design/2026-scan-upload-merge-contract.md`（ADR-0032 D11 /
ADR-0062 D6A），本 skill 不复制易变协议正文。

校准来源：2026-12-02 hang-test 实跑（13gong 多 run；15gong：`.82` Monkey 1744、`.91` 休眠 1745）。

## Alternatives

1. **只扩写 `monkey-aee-dedup-handoff`**：放弃。该 skill 的布局（`aee_exp`）、扫描工具
   （`start_log_scan`）与表单族（`MonkeyAEE_SH`）均属 MTK；塞入展锐 Yloginfo /
   `Scan-Result-GT` / 过滤 ADB 会改变触发语义并提高误触风险。
2. **只写 `docs/operations/` runbook、不建 skill**：放弃。日常由 AI 协助「结果收取 /
   上 15.4 / Ngong」时需要可自动匹配的按需 skill；runbook 可后续按需补链，本 PR 先落
   可执行 SOP。
3. **把过滤扫描脚本提交为仓库 scripts/**：延后。命令模板已在 skill 内；脚本固化等第二轮
   实跑稳定后再收。

## Verification

- `./scripts/project_python.sh tools/dev/check_governance_surface.py`（含 S7 skill
  frontmatter：`name` 与目录一致、`description` 非空；S10 Agent Note 头部）；
- 按 `docs/development/writing-conventions.md` §5 四项清单人工自查新增与改动句子；
- 2026-12-02 实跑已用本 SOP 口径完成 `.82` Monkey 与 `.91` Sleep 的 15gong 交付（本 PR
  不改运行时代码）。

## Revisit

- 若 `Scan-Result-GT` 发布高于 `2026.12.01` 且 Assert 规则变更，同步更新 skill 中的最低
  版本门禁表述；
- 若过滤 ADB / `max_workers` 模板稳定，可抽到 `scripts/` 并在 skill 改为引用；
- 若 14 天观察窗后 `stp-skill-usage` 显示强信号零调用（HOLLOW），按
  `docs/operations/README.md` §6 复评 description 触发词或与 runbook 归并。
