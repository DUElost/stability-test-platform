# 已裁定边界清单（Out of Scope / Won't Do）

> **最后更新**：2027-01-02
> **层级**：L1 现行治理权威（不设日历过期阻断门禁）

本页只记录**经 Owner 正式裁定不实施或维持现状**、且**存在被新会话或跨 Harness 反复重提风险**的事项。提出新方案、起草 ADR 或开改造单前，作者建议先核对本表；本表不是永久禁令——当某条的「复议触发条件」已满足时，作者可以在新 issue 中携带新证据重新发起裁决。

## 入账门槛

新增条目必须同时满足以下三项：

1. **有正式裁定**：存在明确的 Owner 裁决出处（Issue、PR、ADR 或 Agent Note），不得把个人猜测写入本表；
2. **有重提风险**：换会话、换 Harness 或新人接手后容易基于直觉再次提出同类方案；
3. **写明复议条件**：每条必须给出可观测的复议触发条件；没有复议条件的条目不得入表。

---

## 已裁定条目

| 主题 | 裁定结论（当前不做 / 维持现状） | 裁定出处 | 复议触发条件 |
|---|---|---|---|
| **仓库可见性** | 仓库保持公开（Public），不因内网拓扑/IP 暴露风险转 Private；内网真实主机地址由脱敏门禁 `tools/dev/check-internal-ip-leak.py` 兜底 | Owner 裁决（2026-08-29）+ `tools/dev/check-internal-ip-leak.py` | 出现脱敏门禁无法覆盖的合规/法务强制要求，或组织策略明确要求闭源 |
| **全量后端测试 PR 阻塞性** | `pr-backend-tests-informational` 观察期已结束并于 2027-01-02 从 PR 路径退役；全量后端测试与 promtool 场景层统一留在夜间 `main-ci-backstop` 与手工 `workflow_dispatch`，不进入 PR 路径也不改为 PR required check，保留人类注意力预算 | Owner 裁决 + Issue `#3572` + [`2027-01-02-ci-retire-info-backend-and-parallelize-pr-agent-tests.md`](../notes/process/2027-01-02-ci-retire-info-backend-and-parallelize-pr-agent-tests.md) | 夜间回归漏放频次显著升高且全量套件时长与稳定性达到可常驻 PR 阻塞水平 |
| **PR-Agent 角色定位** | PR-Agent 保持退役 / 非 required，不作为 PR 合入门禁（`.github/workflows/pr-agent.yml` 已移除并由 `check_pr_agent_retired` 锁定） | Owner 裁决（2026-08-30）+ [`docs/design/2026-08-governance-surface-protection.md`](../design/2026-08-governance-surface-protection.md) | 出现高信噪比、低误报且不拖慢队列的替代自动化审查方案并经 Owner 裁决启用 |
| **前端全量日志查看器** | 不在前端自建全量日志查看器；参数与配置可达性聚焦于分层投影与可解释性 | [ADR-0060](../adr/ADR-0060-plan-parameter-meaning-and-effective-values.md)（B5 / `#3653`） | 现有中心存储/文件下载与排障链路无法满足多站点一线测试员排障需求 |
| **中心术语表 `GLOSSARY.md`** | 不新建仓库级中心术语表；术语对照归各领域 owner 文档，并在写作约定中维护领域索引表 | [ADR-0059 / `writing-conventions.md`](../development/writing-conventions.md) §2.3 | 现有分布式对照表出现跨领域高发歧义且索引表无法消解 |
| **主机身份冲突代码护栏 `#4456`** | 不在控制面新增 `boot_id`/instance 翻转与心跳源 IP 代码护栏；该类事故已由退役拆除 SOP 收口（主机退役或改 IP 复用前强制拆除旧 Agent 与 `.env`） | Issue `#4456`（Closed）+ Issue `#4457` + [`docs/operations/installation.md`](../operations/installation.md)「退役拆除」 | 遵循退役拆除 SOP 后仍再次发生跨主机身份冒充事故 |
| **Skill HOLLOW 用量探测体系** | 不重建基于单 Harness 本地转录解析的 skill HOLLOW 探测脚本、systemd 定时探针、Prometheus 告警与 S7b 日历到期门禁；仅保留 L0 S7 frontmatter 结构校验 | PR `#4568` + [`docs/notes/simplification/2026-12-21-skill-hollow-system-removal.md`](../notes/simplification/2026-12-21-skill-hollow-system-removal.md) | 仓库 skill 规模显著膨胀（如 >50 个）、出现过时 skill 误导事故实证，且存在稳定的跨 Harness 统一遥测源 |
| **Unisoc 同机混部与 G3 串号边界校验** | 不为迎合现行无串号参数的 Unisoc 扫描工具而弱化 G3 串号边界硬校验；同机混部被整份拒绝记为已知限制，按 SOP 补扫/隔离主机规避 | Issue `#3884`（`#3800`） | 上游 Unisoc 扫描工具支持按串号过滤采集，或平台侧完成专用采集封装 |
| **控制面后端语言（FastAPI 业务编排层）** | 控制面业务编排层维持 Python FastAPI + 单 `asyncpg` 异步连接池（[ADR-0074](../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)），不仿照 Go Agent 整体重写为 Go 或 Rust；性能与复杂度治理聚焦迁清存量同步 DB 文件（`#517`）与按 `#4689` 退役旧代码 | Owner 裁决（2026-12-30）+ [ADR-0074](../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md) + [`2026-12-30-v2-architecture-invariants-out-of-scope.md`](../notes/process/2026-12-30-v2-architecture-invariants-out-of-scope.md) | 存量同步 DB 全部迁清且 `#4689` 退役完成后，在 150+ Host / 3,750+ Device 真实压测下异步 FastAPI CPU 仍成为已实证瓶颈；届时仍优先仅将单一极热事件消费器（如 `log_funnel_consumer`）下沉为独立 Go worker，而非整站重写控制面 |
| **前端框架栈（React 19 + Vite + TanStack）** | 前端维持 React 19 + TypeScript + Vite + Tailwind CSS + Radix UI + TanStack Query/Virtual，不更换前端框架、不引入第二套并行前端框架；前端治理聚焦页面减法（`#4742`）、OpenAPI 自动生成类型与高频实时掌控面 | Owner 裁决（2026-12-09 / 2026-12-30 重申）+ [ADR-0078](../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md) v1.1 D4 | 现有 React / Vite / TanStack 生态出现无法修复的底层停维或浏览器级硬瓶颈，且有端到端实测收益足以覆盖全站迁移成本 |
| **原厂闭源刷机协议（`SPFlashTool` / `spd_dump` 等）** | 不逆向或自研重写芯片厂商私有闭源刷机协议（如 MTK BROM/DA、UNISOC BSL/FDL 底层烧录器）；维持由 Go Agent `execrunner` 托管原厂二进制，平台侧仅负责不可变固件清单校验、端口隔离与主机级 K-Lane 互斥（`#4738` 仅收编外层编排逻辑） | Owner 裁决（2026-12-30）+ [ADR-0075](../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md) D2 + [ADR-0080](../adr/ADR-0080-unisoc-bsl-vbus-flash-branch.md) | 芯片原厂彻底停止提供或授权对应平台 Linux CLI 烧录二进制，或原厂工具存在无法通过外层封装与槽位隔离规避的致命安全/变砖缺陷 |
