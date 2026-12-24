# Skill invocation 分层与重型 SOP 渐进披露拆分（P0）

Status: implemented
Class: simplification

## Decision

在保留 L0 S7 frontmatter 校验（`name == 目录名` 且 `description` 非空）与全部既有运维知识的前提下，对 `.claude/skills/` 实施两项低成本结构收口：

1. **Skill `invocation` 分层（5 个显式作业流转为 `user-invoked`，13 个防御/排障/研发护栏保持 `model-invoked`）**：
   - 将 5 个纯人工显式发起的重型运维与交付 SOP 添加 `disable-model-invocation: true`，并将 `description` 精简为面向人工 `/` 补全菜单与 `doc_search.py` 摘要的单句说明：
     - `.claude/skills/control-plane-deploy/SKILL.md`
     - `.claude/skills/agent-host-onboard/SKILL.md`
     - `.claude/skills/workspace-hygiene/SKILL.md`
     - `.claude/skills/monkey-aee-dedup-handoff/SKILL.md`
     - `.claude/skills/unisoc-stability-result-collect/SKILL.md`
   - 其余 13 个高频防御护栏、排障分诊与建单前检 skill 保持 `model-invoked`，不降低自然语言场景下的自动触发安全性。
   - 实测效果：全仓 18 个 skill 的 `description` 总字节从 7,084B 降至 5,402B（-23.7%）；支持 `disable-model-invocation` 的 Harness（如 Claude Code）每轮常驻注入的 model-invoked `description` 从 7,084B 降至 4,663B（-34.2%）。

2. **两个超大 `SKILL.md` 实施同目录渐进披露拆分（零信息丢失、不改写既有章节号锚点）**：
   - `.claude/skills/control-plane-deploy/SKILL.md`（51,862B → 34,834B，-32.8%）：
     - 完整保留 `§0`、`§0.5`（阶段 A/B/C 与报告）、`§1`（含 `requirements.lock` / `--require-hashes` / `regenerate-locks` 守卫锚点）、`§1.5`、`§2`、`§3` 核心热更新流程、`§4`、`§5` 与「踩坑守卫（负向约束）」；
     - 拆出同目录 [calibration-log.md](../../../.claude/skills/control-plane-deploy/calibration-log.md) 承接 `§7` 全量历次真机校准台账；
     - 拆出同目录 [troubleshooting-and-notes.md](../../../.claude/skills/control-plane-deploy/troubleshooting-and-notes.md) 承接 `§6` 已知坑速查大表以及 `§1`/`§2`/`§3` 的历史迁移样例、带外资源偏离探针与 ADR-0051 Phase 2a/2b 灰度细节；
     - 主文 `§6`、`§7` 与对应条款保留原节号与条件指针链接。
   - `.claude/skills/monkey-aee-dedup-handoff/SKILL.md`（30,636B → 22,304B，-27.2%）：
     - 完整保留 `§0`、`§1`、`§2`（阶段 A–H 全部步骤与前置警告框）、`§3` 后置验证，并在 `§4` 保留 6 条最高危全局红线摘要；
     - 拆出同目录 [pitfalls-and-schemas.md](../../../.claude/skills/monkey-aee-dedup-handoff/pitfalls-and-schemas.md) 承接 `§4` 全量 21 条踩坑守卫与「关键数据形状」附录；
     - 拆出同目录 [scripts-guide.md](../../../.claude/skills/monkey-aee-dedup-handoff/scripts-guide.md) 承接 `scripts/` 6 个固化参考脚本清单与使用红线。

## Alternatives

- **把全部 18 个 skill 都保持 `model-invoked`、只裁剪 `description`**：否决——生产部署、主机接入、工作区清扫和长稳结果交付本身应由人显式发起，常驻进每轮模型上下文既浪费预算又增加误触发风险。
- **把排障/开跑类 skill（如 `diagnose-device-stall`、`stability-plan-launch`、`vbus-flash-ops`）也设为 `disable-model-invocation: true`**：否决——用户日常排障常只贴错误指纹或告警名（如 `saq_scan_no_artifacts`、`0e8d:2046`、`归还欠账`），失去自动发现会直接弱化防呆护栏。
- **把拆出的参考文档放到 `docs/operations/` 而非同目录 sibling 文件**：否决——同目录相对链接 `[file.md](file.md)` 在 `.claude/skills/` 与 `.agents/skills/` symlink 两条入口下天然自洽，且与技能目录共生命周期，避免新增分散在 `docs/operations/` 的孤立碎片。

## Verification

- `./scripts/project_python.sh tools/dev/check_governance_surface.py --self-test` → OK（S1–S15、S5x 红/绿双向验证）
- `./scripts/project_python.sh tools/dev/check_governance_surface.py --check --base origin/main` → OK（阻塞项全绿）
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4888 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_deploy_skill_locked_venv_3569.py tests/test_doc_search.py -q` → 16 passed
- `.claude/skills/` 相对链接全量校验 → 0 断链
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → `[OK] check:quick (19 gates)`（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）

## Revisit

- 如果某个设为 `disable-model-invocation: true` 的 skill（特别是 `monkey-aee-dedup-handoff`、`unisoc-stability-result-collect` 或 `workspace-hygiene`）在实操中因习惯自然语言发起而频繁漏触发，删除其 frontmatter 中的 `disable-model-invocation: true` 并按分支补回精炼触发词即可恢复，属低成本可逆变更。
- 后续若其他 `SKILL.md`（如 `agent-host-onboard`、`workspace-hygiene`）继续增长超过 ~20KB，沿用本次同目录渐进披露模式拆分低频分支与历史台账。
