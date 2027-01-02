# Dependabot 版本更新调度从每日降频为按月（与 30d cooldown 对齐）

Status: implemented
Class: process

## Decision

将 `.github/dependabot.yml` 中 `pip`（`/backend`）、`npm`（`/frontend`）与 `github-actions`（`/`）三条生态的版本更新调度由每日凌晨（`cronjob: "0 4 * * *"`）调整为每月 1 日凌晨（`cronjob: "0 4 1 * *"`，`timezone: Asia/Shanghai`）。

动机与边界：
- 实测近 30 天内仓库产生 44 个 `dependabot[bot]` 提交（占 412 个非合并提交的 10.7%），即使已配置 `cooldown: default-days: 30`，不同依赖每天轮流跨过 30 天释放冷却窗，仍几乎每天触发新的分组版本 PR 并抢占 FIFO auto-merge 队列与 CI 资源；
- 按月调度与现有 30 天冷却策略对齐，将常规依赖更新收束为每月每生态 1 轮分组 PR；
- GitHub Dependabot 安全更新（security updates）不受 `schedule` 与 `cooldown` 约束，仍保持即时触发，不降低安全响应时效；
- 改动仅涉及 `.github/dependabot.yml` 与本 Note，与在途业务主线零冲突。

## Alternatives

1. **维持每日 cron 并继续调大 `cooldown`**：单包冷却期延长无法阻止多包错峰跨窗，仍会高频产出小批量分组 PR，治标不治本；
2. **改用 `interval: monthly` 而非 `interval: cron`**：官方 `monthly` 不支持按 `cronjob` 固定到北京时间 04:00 低峰窗口，容易落入白天开发高峰期打断队列；保持 `interval: cron` + `cronjob: "0 4 1 * *"` + `timezone: Asia/Shanghai` 改动最小且行为确定；
3. **双周调度（`0 4 1,15 * *`）**：相较按月多一倍锁文件重生成与队列扰动；既然当前已接受单包 30 天冷却，按月触发更一致，若后续节奏偏慢再随时回调至双周。

## Verification

- 本地 YAML 语法与 3 条生态 `schedule.cronjob == "0 4 1 * *"` 校验；
- 本地运行 `python3 tools/dev/check_governance_surface.py --check --base origin/main`、`python3 tools/dev/check-internal-ip-leak.py`、`python3 tools/dev/doc_search.py --self-test` 及 `scripts/run_gates.py` 适用静态门禁；
- 以本 PR 的远端 required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）全绿为准。

## Revisit

- 实施 30 天后对比 `git log --since="30 days ago" --author=dependabot --oneline | wc -l`（基线 44）与单月分组 PR 合并冲突率；
- 若出现单月积攒升级过多导致锁文件冲突难以一次消化的情况，将 `cronjob` 调整为双周 `"0 4 1,15 * *"`。
