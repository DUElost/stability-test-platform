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
| **V2 早期切流与独立预演隔离边界** | 不在 V1 现网承载真实业务测试期间直接于生产主机开展 V2 早期调试切流；V2 代码合入主仓后统一收敛在 `15.201` 独立预演场验证稳跑，满足 [`00-platform-overview.md`](../prd/00-platform-overview.md) §5 MVP 过线门槛（`#4799`）后再按 3–5 台生产金丝雀主机启动渐进绞杀切流（先预演再切生产不与绞杀者模式冲突，前提是不因叠加新特性无限后移 MVP 过线门槛） | Owner 裁决（2027-01-02）+ Issue `#4799` + [`00-platform-overview.md`](../prd/00-platform-overview.md) §5 + [`2027-01-02-owner-governance-rulings-and-blindspots-ledger.md`](../notes/process/2027-01-02-owner-governance-rulings-and-blindspots-ledger.md) | `15.201` 预演通过 `#4799` MVP 验收即转入首批生产金丝雀切流；若出现 `15.201` 硬件条件永久无法覆盖的生产阻塞再另行裁决 |
| **动态混合混沌自测路线（`tools/stp_selftest/` → `#4740`）** | 不以「V1 即将退役」为由否定动态黑盒混沌自测路线；静态单测无法暴露多机并发、长跑与异常恢复下的真实业务缺陷，先在 V1 试水属于方法论验证（类比用 Monkey/MTBF 混合压测验证平台自身），其 Virtual ADB 协议内核与混沌编排经验由 `#4740` 承接至 V2 Go 多机数字孪生压测，并强制剥离对内部日志/内部表的脆弱耦合、只断言外部黑盒契约 | Owner 裁决（2027-01-02）+ Issue `#4740` + `#4763` + [`2027-01-02-owner-governance-rulings-and-blindspots-ledger.md`](../notes/process/2027-01-02-owner-governance-rulings-and-blindspots-ledger.md) | `#4740` V2 Go 多机数字孪生压测全面接管 `15.201` 回归门禁后，按 `#4689` Tier 2 随 V1 一并退役 V1 专属自测运行器外壳 |
| **存量大规模降复杂度与在途主线保护时机** | 不中途打断在途高优先主线（除非证实负收益），不在 V2 尚未启动生产切流前对即将退役的 V1 存量实施大面积重构或硬性删减配额；现阶段只执行「防止 V2 提前腐化」（全仓千行棘轮 `#4793`）、「理论正反馈最大且可量化对比的试点」与「零风险证实无引用的最小清理」（`#4798`），大块减法（`#4689` Tier 1/2、`#4742` 与同步 DB `0/77` 清账）随 V2 切流绞杀期同步推进 | Owner 裁决（2027-01-02）+ Issue `#4742` + `#4689` + `#4763` + [`2027-01-02-owner-governance-rulings-and-blindspots-ledger.md`](../notes/process/2027-01-02-owner-governance-rulings-and-blindspots-ledger.md) | `#4799` 启动首批生产金丝雀切流进入绞杀期，或 V1 存量同步 DB / 历史债直接触发新的 P0/P1 线上故障 |
| **历史知识压缩方式（`docs/notes/` 无损冷热分层）** | 压缩 `docs/notes/` 活跃上下文噪音时，只允许将超期、零活跃引用的历史 Note 原样无损 `git mv` 移入 L4 `docs/notes/archived/`（配合高价值踩坑升格 L1 契约/Runbook），不得直接删除历史经验或以有损摘要覆写原稿，确保仓库作为团队与 AI 长期记忆池的完整经验不丢失、不被曲解 | Owner 裁决（2027-01-02）+ PR `#4788` + Issue `#3782` + [`2027-01-02-owner-governance-rulings-and-blindspots-ledger.md`](../notes/process/2027-01-02-owner-governance-rulings-and-blindspots-ledger.md) | 出现安全/合规强制抹除要求，或 L4 归档体积达到显著拖慢 Git 克隆与日常工具链的实测阈值 |
| **`v1-frozen` 存量 Issue 清理时机** | 不按账龄提前批量关闭 `v1-frozen` 存量 Issue；保持 OPEN 直至 V2 合入并在 `15.201` 预演 / 生产切流中逐项证实对应跨代业务缺陷不再复现后再关闭，防止真实业务问题随 V1 提前失忆 | Owner 裁决（2027-01-02）+ Issue `#4799` + `#4689` + [`2027-01-02-owner-governance-rulings-and-blindspots-ledger.md`](../notes/process/2027-01-02-owner-governance-rulings-and-blindspots-ledger.md) | `#4799` 通过 `15.201` MVP 验收与首批生产金丝雀切流后，按台账逐批核验关闭（仍在 V2 复现的转开 V2 缺陷单） |
