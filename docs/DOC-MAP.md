# 文档地图（Documentation Map）

> **最后更新**：2026-12-21
> **文档中心**：[`README.md`](./README.md)
> **待删/归档清单**：[`DOC-RETIREMENT.md`](./DOC-RETIREMENT.md)

本页只保留三样常驻必需品：**阅读顺序**、**文档分层与权威入口**、**权威 vs 归档边界**。

> **「最后更新」头部义务〔#3003〕**：凡带该头部的事实文档，改动正文语义的提交必须同步刷新「最后更新」日期。
> 逐文件描述索引见 [`README.md`](./README.md)；ADR 全量索引见 [`adr/README.md`](./adr/README.md)；按意图检索全仓文档使用 `tools/dev/doc_search.py` 或 `doc-lookup` skill。
> 冲突时以**代码与测试**为准。概念/关系归属见 [`design/2026-semantic-ownership.md`](./design/2026-semantic-ownership.md)（Ownership Authority only）。

---

## 阅读顺序

### 新人 onboarding

```text
../README.md → ../AGENTS.md → docs/README.md
    → design/00-system-overview.md
    → development/local-development.md
    → design/01-execution-pipeline.md
    → design/07-execution-protocol.md（状态机 / abort / claim）
```

### 新功能开发

```text
prd/（或 Epic Issue）→ adr/README.md → design/
    → 代码 + 测试（见 development/testing.md）→ acceptance/
```

### 发版 / 运维

```text
operations/README.md → production-minimum-deployment-checklist.md
    → operations/agent-version-and-hot-update.md（先升 Agent 再开版本门禁）
    → preprod-drill-runbook.md → acceptance/00-platform-smoke.md
```

---

## 文档分层与核心入口

| 层级 | 位置 | 回答什么 |
|---|---|---|
| **仓库首页** | [`../README.md`](../README.md) | 是什么、怎么跑起来、文档指针 |
| **共享启动契约** | [`../AGENTS.md`](../AGENTS.md) | 总原则、跨模块硬不变量、安全红线与按需入口 |
| **Claude 入口** | [`../CLAUDE.md`](../CLAUDE.md) | symlink → `AGENTS.md`（#857；薄壳，无独立内容） |
| **需求 PRD** | [平台级 PRD](./prd/00-platform-overview.md) · [子域需求](./prd/) | 稳定性测试业务重构目标、用户旅程、成功标准、非目标 |
| **架构 ADR** | [`adr/README.md`](./adr/README.md) | 全部 ADR 现态索引、里程碑看板与编号规范（为什么这样定） |
| **技术设计** | [`design/`](./design/) | 模块、接口、数据流、执行协议与专项设计正本 |
| **验收** | [`acceptance/`](./acceptance/) | 可测通过标准与测试映射 |
| **开发** | [`development/`](./development/) | 本地环境、env 表、测试与 CI 门禁、AI 执行约定 |
| **运维** | [`operations/README.md`](./operations/README.md) | 部署、Agent 热更新、排障手册与事故复盘 |
| **执行契约** | [`development/ai/execution-contract.md`](./development/ai/execution-contract.md)（+[附录](./development/ai/execution-contract-annex.md)） | AI Execution Contract 唯一权威源（**Living v1.16**；Registry / scope / overlap / M2 云端前检） |
| **写作约定** | [`development/writing-conventions.md`](./development/writing-conventions.md) | 契约类文档与 SOP 写作约定（ADR-0059：术语、强度词、SOP 步骤） |
| **已裁定边界** | [`governance/out-of-scope.md`](./governance/out-of-scope.md) | Owner 已裁定不实施或维持现状的事项、出处与复议条件（防跨会话重复提议） |
| **语义归属索引** | [`design/2026-semantic-ownership.md`](./design/2026-semantic-ownership.md) | 跨域概念/关系归属表（Living；S15 锚点门禁） |
| **日志链路契约** | [`design/2026-device-log-chain-contract.md`](./design/2026-device-log-chain-contract.md) | 设备日志全链地图（展开见 [`2026-log-chain-global-semantics.md`](./design/2026-log-chain-global-semantics.md) 与 [`2026-scan-upload-merge-contract.md`](./design/2026-scan-upload-merge-contract.md)） |
| **V2 工作流与架构总纲** | [`design/2026-12-08-test-plan-workflow-skeleton.md`](./design/2026-12-08-test-plan-workflow-skeleton.md) | V2 六阶段测试工作流骨架、技术栈总纲与演进路线（宪章见 `ADR-0073`–`ADR-0078`） |
| **前端 UI 契约** | [`design/2026-11-23-frontend-ui-governance-contract.md`](./design/2026-11-23-frontend-ui-governance-contract.md) | 前端 UI 治理前置契约（v1.0；组件分层、防返工冻结边界与验收门槛） |
| **列表规模契约** | [`design/2026-11-24-list-pagination-and-facets-contract.md`](./design/2026-11-24-list-pagination-and-facets-contract.md) | 列表服务端分页、只读投影与 Facet 聚合契约（v1.0） |
| **变更与踩坑追溯** | [`notes/README.md`](./notes/README.md) | PR 伴随决策与 bugfix 追溯笔记（按 `doc_search.py --mode trace` 检索） |
| **评审与历史快照** | [`reviews/PROJECT_REVIEW_PLAN.md`](./reviews/PROJECT_REVIEW_PLAN.md) | 全面审查总纲与历史代码状态快照目录 `reviews/`（按 `doc_search.py --mode review` 检索） |
| **历史归档** | [`archive/`](./archive/) | 已退役/已归档快照，不新增规范（处理清单见 [`DOC-RETIREMENT.md`](./DOC-RETIREMENT.md)） |
| **任务跟踪** | GitHub Issues | 进行中需求、批次台账与审查结论 |

---

## 权威 vs 归档（逻辑检索分层）

- **L1 现行权威**：`AGENTS.md`、`adr/`（`Accepted`）、`design/`（现行正本）、`development/`、`operations/`（常驻手册）、`prd/`、`acceptance/`、`governance/`。
- **L2 变更与事故追溯**：`notes/` 与 `operations/incident-*`（记录为何如此修改、备选方案与现场复盘；引用实现结论时须与当前代码交叉核验）。
- **L3 历史快照、评审与草案**：`reviews/` 与 `design/` 中明示为「设计草案」的未定稿设计（不替代现行 `design/` 与 `adr/`，结论须对照当前代码复核）。
- **L4 归档与已取代**：`archive/`、`Superseded`/`Deprecated` ADR、已过期运维手册与 `notes/archived/`（仅考古，不作现行实现依据）。
