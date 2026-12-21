# 退役 skill HOLLOW 用量探测体系与 S7b event 分型复查

Status: implemented
Class: simplification

## Decision

整体退役 skill HOLLOW 用量探测体系（#2785 / #2864 / #2881 引入），保留真正起防护作用的 L0 **S7** 基础结构校验（`.claude/skills/*/SKILL.md` frontmatter `name == 目录名` 且 `description` 非空，防技能对 agent 静默不可见）。

移除清单：

- 探针与报告：`tools/dev/skill_usage_report.py`、`tools/dev/skill_usage_probe.py`；
- 治理门禁 S7b 与 `gov-skills`：`tools/dev/check_governance_surface.py` 中 `_SKILL_TYPES` / `_SKILL_EVENT_TYPE_REGISTRY` / `_skill_frontmatter_fields` / `check_skill_type_registry` 及 S7b 自测、`GATE_TO_CI_ANCHOR["gov-skills"]`；`scripts/run_gates.py` 中 `gov-skills` gate 与 `check:gov` / `FULL_EXCLUDE` 成员；
- Skill frontmatter 分型字段：`.claude/skills/agent-host-onboard/SKILL.md` 与 `.claude/skills/device-lease-release/SKILL.md` 移除 `type: event`；
- 部署与告警资产：`deploy/control-plane/systemd/stp-skill-usage.{service,timer}`、`tools/site_config/stages.py` 中 `SKILL_USAGE_TIMER_UNIT` 及安装/enable 项、`deploy/prometheus/alerts-stability-platform.yml`、`deploy/prometheus/site-alerts.yml`、`deploy/prometheus/alerts-stability-platform.test.yml` 中 `StabilitySkillUsageHollow` / `StabilitySkillUsageUntrusted` 两条规则与 4 组场景；
- 配套测试同步：删除 `tests/test_skill_usage_report.py`、`tests/test_skill_usage_probe.py`、`tests/test_skill_type_registry.py`；清理 `tests/metrics_registry.py`、`tests/test_alert_metric_producers.py`、`tests/test_site_alert_scrape_surface.py`、`tests/test_site_install.py` 中的引用；`tests/test_monitoring_asset_drift.py` 的 `<deploy-user>` 占位符测试改借 `stp-script-guard.service`、`tests/test_staleness_threshold_vs_timer_period_3106.py` 改用 `tmp_path` 合成周级 timer 夹具，保住两项通用解析守卫覆盖；
- Living 文档同步：[`docs/design/2026-08-governance-surface-protection.md`](../../design/2026-08-governance-surface-protection.md)、[`docs/design/2026-09-multi-site-installation.md`](../../design/2026-09-multi-site-installation.md)、[`docs/operations/README.md`](../../operations/README.md)、[`docs/operations/installation.md`](../../operations/installation.md)。

移除依据（2026-12-21 实测）：

1. **生产消费方长期 `broken=1`，实际防护为零**：
   宿主机 `stp-skill-usage.service` 运行于发布目录（`<deploy-root>`，当前为 `stp-releases/current`），该目录既无 `.claude/skills/` 也无 `.git/`。`skill_usage_report.py --json` 在无 skill 时输出纯文本而非 JSON，导致 `skill_usage_probe.py` JSON 解析失败并持续把 `/var/lib/prometheus/node-exporter/stp-skill-usage.prom` 写为 `stp_skill_usage_broken 1`（2026-12-21 09:30 实测仍为 `broken=1, hollow=0`）；且 `--deploy-root` 推导的 Claude 转录路径与开发仓工作目录不匹配，即便修完 JSON 输出也只会落入 `unknown=1`。
2. **`type: event` 60 天观察窗对两条在册 skill 均已失去区分意义**：
   - `device-lease-release`（首次入库 2026-08-27，真实年龄 116 天）在开发仓已有 4 次 Claude 强信号调用（最近 2026-12-08）且 `2026-12-10` 刚沉淀归还欠账分流 SOP；`is_hollow()` 只判全历史累计 `strong_calls == 0`，它在默认 `persistent` 下已永不 HOLLOW。
   - `agent-host-onboard`（首次入库 2026-08-28，真实年龄 115 天）早已超过 60 天观察窗，却仍被真实维护（`2026-12-11` 补退役拆除反链）；本机手跑报告误显 `出生 23d` 是因为工作树为 shallow clone（截断于 23 天前），直接误导了同期续期裁决（PR #4565 将其误记为「仍在 60 天观察窗内」）。
3. **本机手跑信号已多维失真且无闭环**：
   强信号只扫主工作目录的 Claude 转录，漏扫 20+ worktree 目录以及 Codex / Cursor / Antigravity 等多 Harness 使用；本机已有 5 条 `persistent` skill 长期挂 HOLLOW 而无人消费。
4. **日历到期阻断 `check:quick` 与 CI 带来显著负外部性**：
   S7b 的 `review_by < today` 是仓库唯一随墙钟翻页就把全仓无关 PR 与 `check:quick` 一起打红的门禁，倒逼例行续期而非真实治理收益。

部分取代（原文留档不改写）：[`docs/notes/bug-fix/2026-09-20-skill-type-registry-2864.md`](../bug-fix/2026-09-20-skill-type-registry-2864.md) 与历史 `2026-09-20..22` 围绕 `skill_usage_*` 的 bug-fix notes；设计形态与 [`2026-09-06-gov-eval-l1-removal.md`](./2026-09-06-gov-eval-l1-removal.md) 同属「保留低成本 L0 结构防线、退役高维护税且在现网失真的外围探针」。

## Alternatives

- **按 PR #4565 续期至 2027-03-21**：否决——无法解决生产探针长期 `broken=1`、shallow clone 错算年龄、60 天窗口对 115 天老低频 SOP 失效与 90 天后再次全仓打红的问题。
- **仅移除 S7b `review_by < today` 日历阻断、保留探针与 `event` 白名单**：否决——被保护的下游探针在发布树上已损坏且多 Harness 失真，留着无消费者的半成品探针与死规则会继续产生维护税与资产漂移。
- **先修好探针（支持发布树无 `.git`、聚合全 worktree 与多 Harness 转录、改写低频 SOP 豁免语义）再保留**：否决——多 Harness 各自转录格式与留存周期不可控，且本仓 skill 规模有限（<20 个），人工随运维复盘增删改远比维护一套跨 Harness 统计 + systemd + Prometheus 告警链路划算。

## Verification

- `./scripts/project_python.sh tools/dev/check_governance_surface.py --self-test` → OK（S1–S15、S5x 红/绿双向验证；S7 保留，S7b 移除）；
- `./scripts/project_python.sh tools/dev/check_governance_surface.py --check --base origin/main` → OK（阻塞项全绿）；
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4882 个文件无真实内网主机地址）；
- `./scripts/project_python.sh scripts/run_pytest.py tests/ -q --ignore=tests/test_alembic_upgrade.py --ignore=tests/test_script_seed_governance.py --ignore=tests/test_diag_readonly_role_pg.py --ignore=tests/test_seed_default_params_face_3289.py --ignore=tests/test_disarm_guard_migration_3752.py` → **2741 passed, 19 skipped**（覆盖 `test_prometheus_alerts_contract.py`、`test_alert_metric_producers.py`、`test_site_alert_scrape_surface.py`、`test_site_install.py`、`test_monitoring_asset_drift.py`、`test_staleness_threshold_vs_timer_period_3106.py`、`test_offline_subset_guard.py`、`test_guard_probe_syspath_bootstrap_2973.py` 等全部离线根测试）；
- `promtool test rules deploy/prometheus/alerts-stability-platform.test.yml` → `SUCCESS`；
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **[OK] check:quick (19 gates)**（含 `ruff`、`eslint`、`tsc`、`knip`、`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet`、`openapi-drift` 等；worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）；
- 残留引用扫描：`git grep -n -E "skill_usage|stp-skill-usage|stp_skill_usage|StabilitySkillUsage|gov-skills|S7b|check_skill_type_registry|_SKILL_EVENT_TYPE_REGISTRY|_SKILL_TYPES|HOLLOW_DAYS|type: event" -- ':!docs/notes/' ':!docs/reviews/'` → 代码、配置、规则、门禁与现行运维/安装文档零活跃残留（仅存设计文档历史修订记录、历史 rollout runbook 与退役注释）；
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- **何时考虑重建 skill 活跃度观测**：当仓库 skill 数量显著膨胀（例如 >50 个）、出现明确「过时 skill 频繁误导 agent 造成线上或研发事故」的实证，且存在稳定的跨 Harness 统一调用遥测源（而非解析单家本地转录文件）时，按需以新架构重议，不直接复活本套单源解析脚本。
- **宿主机既有遗留资产清理**（本 PR 只清理仓库与未来站点安装清单，不直接改宿主机系统态；合入并同步监控规则后在宿主机执行一次清理）：
  ```bash
  sudo systemctl disable --now stp-skill-usage.timer
  sudo rm -f /etc/systemd/system/stp-skill-usage.timer /etc/systemd/system/stp-skill-usage.service
  sudo systemctl daemon-reload
  sudo rm -f /var/lib/prometheus/node-exporter/stp-skill-usage.prom
  ```
- **恢复锚点**：本 PR 提交记录；若需单点参考旧实现可从 git 历史取回，但不得绕过上述多 Harness 与发布树约束直接恢复旧版。
