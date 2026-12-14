# Monkey AEE 交付 SOP 升级：优先 B11 与中心存储 `_rounds/` 复用、差集隔离补扫

Status: implemented
Class: process

## Decision

针对 2026-12-14 P535AA 12/10 组合链（PlanRun 2176/2177 Monkey 与 2204/2205 休眠）结果收取期间暴露的控制面爆盘与重复解压事故，更新 `.claude/skills/monkey-aee-dedup-handoff/SKILL.md`：

1. **主路收敛到 B11 平台化交付**：明确执行者优先使用 `/api/v1/jira/handoff/*`（`/issue-tracker?tab=handoff`），仅在覆盖率门禁未满足或跨批次离线补差时进入离线补扫兜底。
2. **新增阶段 A2（中心存储 `_rounds/` 复用与 0 字节回退）**：离线兜底必须联合扫描 `dedup/<run>/mtk/` 与 `dedup/<run>/_rounds/*/mtk/` 下全部非 0 字节 `*_org.xls`，严格只对真实缺失差集执行阶段 B/C（实测 P535AA 2176/2177 缺失从 8,344 降至 0，2204/2205 从 394 降至 55）。
3. **补齐控制面磁盘与并发护栏**：差集 > 500 条时优先在缺失 Agent host 本地触发定向补扫；确需控制面离线补扫时必须单实例运行、预检 `/` 与独立盘余量，并优先使用 `Start-Log-Scan` v2.1.2+ 的 `--clean-dec --work-dir /mnt/stp-aee/... -w 2` 流式清理模式。

本次新写与改动的 SOP 句子已逐条按 `docs/development/writing-conventions.md`（ADR-0059）§2–§5 自查。

## Alternatives

- **仅靠人工经验记忆改用临时分批脚本，不改 Skill 文档**：否决。Skill 是所有会话默认载入的作业契约，若仍写着把全量 `.dbg` 拉回控制面跑旧版 `/home/debian13/Start-Log-Scan`，后续会话仍会重复踩坑打满 `/`。

## Verification

- 对照 `docs/development/writing-conventions.md` §5 逐项核对本次新增与改动的全部句子（推荐术语、强度词「必须/不得/建议/可以」+执行者、一步一动作、警告前置、检查步附查法、未改写存量未触碰句子）。
- 在隔离 worktree 内运行 `.venv/bin/python scripts/run_gates.py check:quick`（结果见 PR 正文）。

## Revisit

- 待 `stability_Start-Log-Scan` v2.1.2（`DUElost/automation-toolkit#44`）正式发版落地到本机 `/home/debian13/start-log-scan-releases/2.1.2/` 后，可将 SOP 阶段 C 的 `<version>` 占位替换为确切版本号并清理旧 V2.0.9 过渡说明。
