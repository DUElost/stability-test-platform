# 文档地图（Documentation Map）

> **最后更新**：2026-11-25
> **文档中心**：[`README.md`](./README.md)  
> **待删/归档清单**：[`DOC-RETIREMENT.md`](./DOC-RETIREMENT.md)

本页只保留三样常驻必需品：**阅读顺序**、**文档分层定义与登记簿**、**权威归属**。

> **「最后更新」头部义务〔#3003〕**：凡带该头部的事实文档，**改动正文语义的提交必须同步
> 刷新本页/本文的「最后更新」日期**；做不到就删掉该字段、只留 git 历史——陈旧的日期比没有
> 更坏（它是读者最廉价的时效判据）。`docs/README.md` 与 `07-execution-protocol.md` 曾长期
> 声称比自身内容旧，已于 #3003 校准并纳入本义务。
逐文件的描述型索引（设计 / 开发运维 / PRD·验收）已迁往 [hub README](./README.md)，按需查阅。
冲突时以**代码与测试**为准。  
根目录 [`../README.md`](../README.md) 保持精简；环境变量、测试禁区、执行协议细则在子文档。
概念/关系「归谁定义」见 [`design/2026-semantic-ownership.md`](./design/2026-semantic-ownership.md)（Ownership Authority **only**，非内容宪法）。

---

## 阅读顺序

### 新人 onboarding

```
../README.md → ../AGENTS.md → docs/README.md
    → design/00-system-overview.md
    → development/local-development.md
    → design/01-execution-pipeline.md
    → design/07-execution-protocol.md（状态机 / abort / claim）
```

### 新功能开发

```
prd/（或 Epic Issue）→ adr/ → design/
    → 代码 + 测试（见 development/testing.md）→ acceptance/
```

### 发版 / 运维

```
operations/README.md → production-minimum-deployment-checklist.md
    → operations/agent-version-and-hot-update.md（先升 Agent 再开版本门禁）
    → preprod-drill-runbook.md → acceptance/00-platform-smoke.md
```

---

## 文档分层

| 层级 | 位置 | 回答什么 |
|------|------|----------|
| **仓库首页** | [`../README.md`](../README.md) | 是什么、怎么跑起来、文档指针 |
| **需求 PRD** | [`prd/`](./prd/) | 做什么、成功标准、非目标 |
| **架构 ADR** | [`adr/`](./adr/) | 为什么这样定 |
| **技术设计** | [`design/`](./design/) | 模块、接口、数据流、**执行协议** |
| **验收** | [`acceptance/`](./acceptance/) | 可测通过标准 + 测试映射 |
| **开发** | [`development/`](./development/) | 本地环境、**env 表**、测试约定 |
| **运维** | [`operations/`](./operations/) + runbook | 部署、Agent 版本、联调、监控 |
| **共享启动契约** | [`../AGENTS.md`](../AGENTS.md) | 总原则、跨模块硬不变量、安全红线与按需入口 |
| **Claude 入口** | [`../CLAUDE.md`](../CLAUDE.md) | **symlink → `AGENTS.md`**（#857；共享启动契约的 Claude harness 薄壳，无独立内容〔#3003〕） |
| **全面审查指引** | [`reviews/PROJECT_REVIEW_PLAN.md`](./reviews/PROJECT_REVIEW_PLAN.md) | 全面只读审查总纲（R01–R15 范围与入口、逐轮基线与报告模板、跨区收口）；**指引而非审查结果**，总纲建立不代表任何区域已审查完成 |
| **Living 审查** | [`reviews/STP_FIRST_PRINCIPLES_AUDIT_2026-09-25_codex.md`](./reviews/STP_FIRST_PRINCIPLES_AUDIT_2026-09-25_codex.md) | 150 host / 3750 device 与长期复利的本轮主稿；§9–§13 追加复核订正（§13 含第三轮要点转录与第四轮 2026-11-11 增量 N7–N12），缺口处置以 [#3230](https://github.com/DUElost/stability-test-platform/issues/3230) 为统一台账；审计结论不等于目标容量已验收 |
| **历史审查基线** | [`reviews/PLATFORM_FIRST_PRINCIPLES_CAPACITY_2026-09-23_ae232a3_codex.md`](./reviews/PLATFORM_FIRST_PRINCIPLES_CAPACITY_2026-09-23_ae232a3_codex.md) | 150 host / 3750 device 的容量与复利首轮基线（F01–F08）；现态及后续处置接续上方 09-25 主稿与 #3230，勿将首轮快照当生产现值 |
| **跨区收口** | [`reviews/REVIEW_CROSS_REGION_CHAIN_A_2026-09-12.md`](./reviews/REVIEW_CROSS_REGION_CHAIN_A_2026-09-12.md) | §6 链 A（执行链）六跳逐跳对证（五要素 + file:line + 既有测试盘点）、场景覆盖矩阵、缺口 G-1～G-9；**静态对证而非动态验证通过** |
| **跨区收口** | [`reviews/REVIEW_CROSS_REGION_CHAIN_B_2026-09-13.md`](./reviews/REVIEW_CROSS_REGION_CHAIN_B_2026-09-13.md) | §6 链 B（日志链）六跳逐跳对证（DLE 状态机权威 + 五要素 + file:line）、五必测场景矩阵、发现 F-B1～F-B4、缺口 G-B1～G-B5；**静态对证而非动态验证通过** |
| **Living 审查** | [`reviews/DEVICE_LOG_FLOW_REVIEW_2026-08-09.md`](./reviews/DEVICE_LOG_FLOW_REVIEW_2026-08-09.md) | 设备日志流转框架 + 缺陷/DoD/落地顺序（v3.0，阶段 0 ✅）；前一版快照 [`reviews/PROJECT_REVIEW_2026-08-09_previous.md`](./reviews/PROJECT_REVIEW_2026-08-09_previous.md) |
| **Living 审查** | [`reviews/PROJECT_TAXONOMY_REVIEW_2026-08-18.md`](./reviews/PROJECT_TAXONOMY_REVIEW_2026-08-18.md) | 多项目并存需求 + 生产数据基准 + 缺口核对 G1–G14 + 落地顺序（ADR-0029 背景分析） |
| **Living 审查** | [`reviews/MTBF_MULTI_CASE_RESEARCH_2026-08-19.md`](./reviews/MTBF_MULTI_CASE_RESEARCH_2026-08-19.md) | MTBF 多用例平台化研究（runtask.xml 实测 + 平台缺口 G1–G5 + 候选形态 A/B/C + 设计草图；[ADR-0030](./adr/ADR-0030-multi-case-suite-management.md) 背景分析，Accepted v1.10） |
| **Living 审查** | [`reviews/ADR_0029_0030_IMPLEMENTATION_REVIEW_2026-08-24_317ef8ab.md`](./reviews/ADR_0029_0030_IMPLEMENTATION_REVIEW_2026-08-24_317ef8ab.md) | ADR-0029/0030 实现综合评审（路线图 78/48、再设计建议、差距 6 项；resume `317ef8ab`） |
| **Living 审查** | [`reviews/ADR_0029_0030_IMPLEMENTATION_REVIEW_2026-08-24_245a4531.md`](./reviews/ADR_0029_0030_IMPLEMENTATION_REVIEW_2026-08-24_245a4531.md) | ADR-0029/0030 实现综合评审（落地度 ≈85%/60%、评分 8/6.5、生产库实测 + file:line 证据；resume `245a4531`） |
| **Living 审查** | [`reviews/ADR_0029_0030_IMPLEMENTATION_REVIEW_2026-08-24_unattributed.md`](./reviews/ADR_0029_0030_IMPLEMENTATION_REVIEW_2026-08-24_unattributed.md) | ADR-0029/0030 实现独立评审（快照缺口 + 排期反转 + 绑定上移；来源未署名，原 `4a7c2d91` 占位已更正） |
| **Living 审查** | [`reviews/ADR_0029_0030_IMPLEMENTATION_REVIEW_2026-08-24_fcd9fe46.md`](./reviews/ADR_0029_0030_IMPLEMENTATION_REVIEW_2026-08-24_fcd9fe46.md) | ADR-0029/0030 实现综合评审（独立核验评分 7.5/6.5、快照不变量主张、fleet 单值旋钮正确性悬崖、`plan.suite_id` 双模式绑定；resume `fcd9fe46`） |
| **Living 审查** | [`reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_claude-code.md`](./reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_claude-code.md) | Anthropic《AI-Native SDLC Playbook》× 本项目 CI/CD 与 AI 治理对照（15 维度矩阵 + 缺口 G1–G5 + P0/P1/P2 建议 + 多 agent 交叉分析指引；产出方 Claude Code） |
| **Living 审查** | [`reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_cursor.md`](./reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_cursor.md) | 同上题并行评审（六阶段成熟度 + Plan/Design 产物链缺口 +「刻意不追」清单 + 交叉分析指引；产出方 Cursor Agent / Auto） |
| **Living 审查** | [`reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_codebuddy.md`](./reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_codebuddy.md) | 同上题并行评审（原文双源交叉核对 + 独有 G6 机器可消费工件缺口 + §7 与 claude-code 版交叉比对；产出方 CodeBuddy） |
| **Living 审查** | [`reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_claude-code-2.md`](./reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_claude-code-2.md) | 同上题第二轮评审（三方交叉比对与裁决：G6 降级 P1、先拦截后赋能、gate 单点依赖论证 + DOC-MAP 引用完整性发现；产出方 Claude Code 第二轮） |
| **Living 审查** | [`reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_composer.md`](./reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_composer.md) | 同上题并行评审（六阶段成熟度 + 三层治理剖面 §4 + G1–G6 主题并表指引 + 与 claude-code-2「先拦截后赋能」对齐；产出方 Cursor Composer） |
| **Living 审查** | [`reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_synthesis.md`](./reviews/AI_NATIVE_SDLC_PLAYBOOK_COMPARISON_2026-08-26_synthesis.md) | 同上题五稿总汇（canonical C-G1–C-G7 编号映射 + 裁决固化 D1–D5 + 「刻意不追」正式采纳 + 最终行动清单 P0–P2 + 独立性折扣声明；产出方 Claude Code 综合评判轮） |
| **Living 审查** | [`reviews/TOOLKIT_INTEGRATION_FEASIBILITY_2026-08-26.md`](./reviews/TOOLKIT_INTEGRATION_FEASIBILITY_2026-08-26.md) | automation-toolkit 合入 × 平台优化七方向可行性（展锐拆两步：P2 汇总服务化先行、P1 采集 Agent 化必开 ADR 重议 #220；Jira 定位管道复用；缺口 G1–G24 + 落地顺序 + 各项 ADR 触发条件；toolkit 主张经 gh REST 对照远端复核；跟踪载体 = GitHub Projects 看板） |
| **Living 审查** | [`reviews/FRONTEND_NAV_IA_REDESIGN_2026-08-28.md`](./reviews/FRONTEND_NAV_IA_REDESIGN_2026-08-28.md) | 前端导航与布局 IA 治理方案（P1–P7 现状审计：admin 入口散落三层三处/僵尸路由/分组频次混列/页签三实现/命名不一；方案 A 保守档=平台管理组收拢+执行组重排+僵尸路由清理+页头命名对齐；v1.2/v1.3 二次演进定稿=**三级频率分层**〔一级高频常驻/二级中频折叠组/三级低频收角落（更多功能组+UserMenu 下拉）〕+默认折叠与活跃组自动展开；AI 助手 pinned 入口设计；四项开放问题已裁决〔Q2 被 v1.2 覆盖、admin 单一来源被 v1.3 撤销〕） |
| **Living 审查** | [`reviews/REVIEW_FRONTEND_NAV_IA_2026-08-28.md`](./reviews/REVIEW_FRONTEND_NAV_IA_2026-08-28.md) | 前端导航 IA 方案只读审核（P1–P7 逐条代码核验属实；四项裁决=方案 A/项目保持独立一级/pinned v1 抽屉留 v2/页头改「脚本库」；补充 HostsPage.test 断言破坏点 230/238/247） |
| **Living 审查** | [`reviews/AI_ASSISTANT_PLAN_2026-08-27.md`](./reviews/AI_ASSISTANT_PLAN_2026-08-27.md) | 平台 AI 助手实施计划（ADR-0031 配套：两阶段路线 / 四表模型 / 26 工具清单 / 14 端点 / 测试矩阵 / 部署步骤；v1.3 采纳可行性分析风险 #8=T1 统一 action+续轮） |
| **Living 审查** | [`reviews/REVIEW_ADR0031_AI_ASSISTANT_2026-08-28.md`](./reviews/REVIEW_ADR0031_AI_ASSISTANT_2026-08-28.md) | ADR-0031 只读审核（H1=RunConsole 透传生产 DATABASE_URL 须 AGENT_TEST_ENV 显式覆盖等 6 项已采纳修订） |
| **Living 审查** | [`reviews/FEASIBILITY_ANALYSIS_AI_ASSISTANT_2026-08-28.md`](./reviews/FEASIBILITY_ANALYSIS_AI_ASSISTANT_2026-08-28.md) | AI 助手可行性分析（需求×基座映射全「高」；风险 #8 SAQ timeout×T1 长任务已转化为设计约束） |
| **Living 审查** | [`reviews/FRONTEND_UI_REVIEW_2026-08-19.md`](./reviews/FRONTEND_UI_REVIEW_2026-08-19.md) | 前端界面视觉与布局审查（A 轨源码取证 + B 轨目视取证 + 第三方复核轮） |
| **Living 审查** | [`reviews/FRONTEND_UI_REVIEW_2026-08-27.md`](./reviews/FRONTEND_UI_REVIEW_2026-08-27.md) | 前端各界面全量审查（功能 / UX / a11y / 错误处理；复核轮第三方裁决） |
| **Living 审查** | [`reviews/FRONTEND_ARCHITECTURE_REVIEW_AND_ROADMAP_2026-09-01.md`](./reviews/FRONTEND_ARCHITECTURE_REVIEW_AND_ROADMAP_2026-09-01.md) | 前端架构全面只读审查与未来演进规划（健康基准/分层架构/设计令牌/通信与同步/主工作台剖析/四维演进路线） |
| **历史审查** | [`reviews/RESIDENT_CONTEXT_AUDIT_2026-08-27.md`](./reviews/RESIDENT_CONTEXT_AUDIT_2026-08-27.md) | 治理面常驻上下文首轮评估；其常驻细节保留裁决已由 2026-09-05 Harness 基线整理取代 |
| **Living 审查** | [`reviews/PLATFORM_HEALTH_REVIEW_2026-09-03.md`](./reviews/PLATFORM_HEALTH_REVIEW_2026-09-03.md) | 平台全面只读健康审查报告（核心执行健康；梳理 3 个 A 级实缺陷与 ADR-0033 在途核验；登记下一阶段 6 维风险台账） |
| **Living 审查** | [`reviews/SCRIPT_VERSION_BLOAT_ENDGAME_FEASIBILITY_2026-09-10.md`](./reviews/SCRIPT_VERSION_BLOAT_ENDGAME_FEASIBILITY_2026-09-10.md) | 脚本版本膨胀终态可行性（#735 长效机制）：复制冗余 78% 量化 + 四条路径裁决（P2 共享库不做、P1「不可变收窄至零引用退役」是唯一需新 ADR 项、P3 归 ADR-0033 D3 轨道）；**2026-09-13 后续**：§4 两项只读统计已完成、P1 已立 [ADR-0039](./adr/ADR-0039-script-version-immutability-narrowing.md)（零引用目录占版本目录行数 63.0%；零引用版本在 `plan_step` 中出现数为 0） |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_fdca41.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_fdca41.md) | 审查覆盖与修复有效性审计（R01–R15 之后的元审查；供多 Harness 综合审查）：覆盖缺口（跨区收口未启动/覆盖证据链与总纲漂移/无主候选面）+ 修复质量量化（182 PR，修复类 84% 带测试）+ 闭环脆弱点（FIFO 单车道 #1246、审批边界 #1293、清理边界 #1294）+ 待裁决项 CA-D01–CA-D07；**v1.1 附录 B**：止血盘点与组合治理（7 簇矩阵 + ADR-0017/ADR-0008 增补与新立队列协议候选，CA-D08–CA-D12） |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_b77c27-verification.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_b77c27-verification.md) | R01–R15 独立核验（同题第二意见，`IV-*` 编号，与 `CA-*` 稿并表汇聚）：R 区之外 44 条存量缺陷池（30 条零 R 关联）+ 夜间全量验证网连续两晚 failure 且不阻断合入 + 同交付物 4 条在窗 Execution 并行实证 + 对平行稿的更正（IV-X01/X02）+ 待裁决项 IV-D* |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_b77c27-confirmation.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_b77c27-confirmation.md) | 三问确认稿（第三意见，`CF-*` 编号，与 `CA-*`/`IV-*` 并表汇聚）：横切系统性断言代码级独立复核（redis 无 socket 超时/`_locks` 无淘汰/零 jitter/时钟混用/无客户端幂等——全实证）+ 9-PR 逐单测试抽样（9/9 带专项测试、人工身份、当日关单）+ backstop 红灯修复「pending 而非 verified」声明 + open issue 吞吐边际更新（243→237）+ 三稿计数口径差异说明；**§4 追加（Q4）**：止血/组合治理核验（#1028 四版本复制实锤、ruff 无 BLE/TRY、ADR-0008/0017 零覆盖、半套 ADR 链、26 治理包 issue 全 OPEN、CA/IV「吞异常是否新 ADR」载体分歧标记）；无新增待裁决项 |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_4e188e.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_4e188e.md) | 三问确认稿（Cursor `4e188e`；#1349 入库）：R01–R15 覆盖、已关闭修复与多 Harness 模式的独立核验与吞吐数据 |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_e16d6d.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_e16d6d.md) | 四问确认稿（Cursor `e16d6d`；#1349 入库，追加止血/组合治理）：退役稿引用已按「已退役」标注（断链修复见 PR #1385，去向见退役稿转正记录） |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_7d4f85-convergence.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_7d4f85-convergence.md) | **三问多源汇聚裁决**（**dsh `7d4f85`**；#1349 入库；2026-09-11 归属更正）：五稿去重与分歧裁定——Q1 裁定 IV 正确、CA 否定论被证伪；Q2 裁定可持续条件未满足；Q3 五稿一致；**当前唯一裁决层** |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_7d4f85-confirmation.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_7d4f85-confirmation.md) | 三问确认稿（dsh `7d4f85`，与汇聚稿同源会话；2026-09-11 入库）：R01–R15 之外覆盖面 / 已关闭修复有效性 / 多 Harness 模式 |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_85d793.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_85d793.md) | 退役稿转正（Codex `85d793`，独立审查）：修复有效性与组合治理——含 #901/#1123 已关闭修复的隔离反例（refresh 原子消费未前提化、取消路径互斥提前释放）、#942 契约漂移、通知幂等边界；10 个候选治理主题 + ADR 判定；建议反例转回归测试 |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_705379-synthesis.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_705379-synthesis.md) | **历史草案（恢复入库）**：R01–R15 综合裁决（会话 `705379`；原 `PROJECT_REVIEW_R01_R15_SYNTHESIS_2026-09-11.md` 在清理中丢失，恢复自 03:20:08 完整快照）；已被汇聚稿取代，留档供追溯 |
| **Living 审查** | [`reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_fdca41-audit.md`](./reviews/REVIEW_COVERAGE_AND_FIX_EFFECTIVENESS_2026-09-11_fdca41-audit.md) | **有效审查文档集审计（元审查）**：9 份文档代码级抽验/引用完整性/合规/可信度分级 + 6 条处置建议；含归属更正（汇聚稿与确认稿=dsh `7d4f85`）与计数口径警示 |
| **Living 审查** | [`reviews/PLATFORM_AUDIT_2026-09-11.md`](./reviews/PLATFORM_AUDIT_2026-09-11.md) | 平台整体只读审查（四维度并行：架构 6/10·代码质量 7.5/10·测试与 CI 8/10·需求与文档；总分 6.8/10，初基线 `ca0665c4`，合入前复检基线 `dfbeb2ef`）：**2 Critical**（同步连接池未配容量参数 / RunConsole 进程内单例未登记为扩展阻塞点）+ **9 High**（心跳超时默认值多处重复定义、`services→api.routes` 反向依赖、God-module 路由、NFS 原始日志零 TTL、HddSpill 腾退不足、`merge_task` 全失败无终态、ADR-0031 ID 冲突、ADR 状态标注碎片化、PR 门禁不覆盖控制面测试、`action_templates` 死代码）；**风险台账 R-01~R-09 复核（09-11 快照）：完整修复 0 条 / 部分缓解 2 条 / 仍存在 7 条**（⚠️ 该计数为**报告基线时点**结论，**已过期**——R-01 的 NFS 轨已于 2026-09-12 由 PR #1596 闭环、R-02 的同步池已由 #1516 闭环，故现应为 **2 / 1 / 6**（仍存在：R-03、R-05~R-09）；详见 issue #1515 的「只读审计」评论。正本 `2026-09-03-platform-risk-register.md` 只记客观事实、不含修复状态，无需同步）；**合入前逐条复检：11 条仍成立 / C-02·H-01·H-04 部分或形态变化 / H-09 已由上游 `56234cb3` 修复**；前序基线见 `PLATFORM_HEALTH_REVIEW_2026-09-03.md`（本轮为其后 815 提交复检） |
| **Living 审查** | [`reviews/PLATFORM_AUDIT_2026-09-11-SCHEDULING.md`](./reviews/PLATFORM_AUDIT_2026-09-11-SCHEDULING.md) | 上述审查批次的**处置进度盘点与剩余项排期**（实查 2026-09-12）：13 条发现中 **6 条已关闭**（C-01、C-02、H-05、H-06、H-07b、H-09）、**5 条修复在途**（H-01 #1593、H-02 #1616、H-04 #1596、H-07 #1589）、**2 条未认领**（H-03 建议暂缓至 #1616 分层门禁落地后重评；H-08 属决策项，需 owner 裁定是否引入 Merge Queue）；含逐条实查状态表 + 三轨道排期建议 + 验收清单 |
| **Living 审查** | [`reviews/PLATFORM_LEDGER_AUDIT_2026-09-15.md`](./reviews/PLATFORM_LEDGER_AUDIT_2026-09-15.md) | **台账审计报告**（只读，基线 2026-09-15）：复核 8 份 `📌 [总表]` 台账 + #910/#1737/#1035 共 162 个 issue 引用；**核心结论**——逐项挂 issue 号的台账 **8 份零假闭环**（逐项状态核验 8/8 + 源码级抽验 3 份），而**仅给汇总计数的风险表出现 2 处登记过期**（#1515 R-01/R-02「已修未回写」，已由 PR #2102/#2117 更正为 2/1/6）；含 #1515 清单 11/11 复核、R10/R07 源码级抽验、#1737 五项验收复核（审计日工作已完成未关闭；**2026-09-16 已关闭**）、#1035 自杀条款「批次未定义」疑问、**方法论 6 条**与 3 次审计自查更正；**增量**：#1522 一条 issue 建议被正确拒绝（判据应验「现象是否消除」而非「建议是否被采纳」） |
| **Living 审查** | [`reviews/OUTSIDE_OBSERVER_ASSESSMENT_2026-11-11_c4a06a107_claude.md`](./reviews/OUTSIDE_OBSERVER_ASSESSMENT_2026-11-11_c4a06a107_claude.md) | **旁观者整体评估**（只读，基线 `c4a06a107`，2026-11-11）：命题与主稿（容量/复利）不同，独立成文；优势 6 条 + 不足 8 项，新增判断两处已立单——[#3938](https://github.com/DUElost/stability-test-platform/issues/3938)（测试有效性事实缺位：刺激未发生仍记 COMPLETED，并计入 MTBF 分母）、[#3939](https://github.com/DUElost/stability-test-platform/issues/3939)（时序/并发判据：单调基底 + 可回放交错测试）；含对既往口径的 6 条订正（PR 合入数、测试构成、端点数、Python 版本声明等）；处置台账仍归 [#3230](https://github.com/DUElost/stability-test-platform/issues/3230)，不新增第二事实源 |
| **Living 审查** | [`reviews/B1_B15_AI_CODING_STRATEGY_REVIEW_2026-12-02.md`](./reviews/B1_B15_AI_CODING_STRATEGY_REVIEW_2026-12-02.md) | **B1–B15 批次交付实证复盘与 AI Coding 策略优化评审**（基线 `origin/main@82db5a826`，2026-12-02）：覆盖 15 个批次、539 个 PR、11 份流程/体验复盘单；区分三类批次成败规律并诊断「单元全绿但未有效解决原始诉求」的 5 大根因；Owner 同日裁决落地为 **ADR-0058 v1.8（D13）**（双轨分流 + 1 页 Gate-0 首审 + 垂直切片/前置 Spike + L4 真实用户入口验收与四态汇报 + `#3950–#3953` 收口）、维持 D6 不修改 FIFO 队列脚本，并批准对在途批次 B12–B15 即时纠偏 |
| **实现规格** | [`reviews/IMPLEMENTATION_SPEC_PROMPT.md`](./reviews/IMPLEMENTATION_SPEC_PROMPT.md) | 阶段 3 重构实现规格——Agent 工作提示词（产出 device-log-event implementation spec） |
| **设计** | [`design/2026-08-27-platform-ai-assistant.md`](./design/2026-08-27-platform-ai-assistant.md) | 平台 AI 助手设计（组件职责/轮次时序/动作状态机/权限隔离矩阵/安全边界/部署观测；ADR-0031 配套） |
| **架构 ADR** | [`adr/ADR-0033-tool-kit-ecosystem-integration.md`](./adr/ADR-0033-tool-kit-ecosystem-integration.md) | 外部工具统一接入契约规范与包管理解耦模型（三层宿主/Tool Contract/Manifest×DB catalog/防腐适配器/与 ADR-0032 权威分家；D0·D3 即刻生效、包存储条件落地；**落地状态：部分落地**——Phase 2 B5；Phase A D0/Contract/Jira ACL（#3005）；Phase A3 下载+#3015 + follow-ups #3028/#3013；§5.4 包存储评估 **已触发**（条件 4·多站点；Phase B 第一切片机械面已落地（v1.12，fleet 未切换）；[`2026-09-22-adr0033-package-store-multisite-trigger`](./notes/architecture/2026-09-22-adr0033-package-store-multisite-trigger.md)；实现跟踪 [#3075](https://github.com/DUElost/stability-test-platform/issues/3075)）；§5.6 **D0 可拦对象口径**=带外部资产的族（#3014 案 3A）；Accepted v1.15（v1.13：D3 措辞改采 C1 双列，由 ADR-0051 D3 裁决；D0 机械门禁改由族级 kind 登记承担，v1.14；D3 按对象拆分回写——kind=script 入 catalog、kind=tool 不建 script 行，v1.15 / #3203）；#745/#2546/#3075） |
| **架构 ADR** | [`adr/ADR-0034-multi-harness-execution-contract.md`](./adr/ADR-0034-multi-harness-execution-contract.md) | 多 Harness 并行执行契约与执行登记（选择权原则/三维状态模型/Registry 非调度器/overlap 真值表/drift gate 非 merge queue/G2 真身+薄壳/Role=元数据+扩展点（v1.7 收敛，v1.8 缺省归一化+再开启条件）/并发上限反转——移除 ≈2-3、守对象重锚在窗 Execution 规模与 reconcile 负载（v1.9）/附录 A 增补 dsh web 实测——根级基线✅+scoped 触碰动态✅、静态 patch disabled 与运行时矛盾（v1.10）/dsh web 转正回填——Registry CLI 全周期 dogfood 通过 #1256→PR #1291、0.1.5 复测一致（v1.11）/CodeBuddy CLI/IDE 分立——附录 A 原单行实为 CLI 结论、2026-09-11 人工补测 IDE 得 Q1=否/Q2=是/Q3=一次（Zcode 同形态，与 CLI 相反）、照 Cursor 先例拆两行并校正 CLI 版本 2.149.0、补 IDE 版本 4.11.3（v1.12）/执行模型收窄——退役 Mode A/B/C、Registry 只登记协调域内实施者、协调域外写入走开放 PR 检查（v1.13，ADR-0058 D10）/P2 心跳承诺退役——`last_seen` 只是最近写动作时间、`whoami`/`heartbeat` 保留为手动入口（v1.14，#3516）；M2 云端实施与对称 PR 前检（v1.15，ADR-0058 D10）/ **Accepted v1.15**；两轮八源评审综合见 `reviews/REVIEW_ADR0034_MULTI_HARNESS_2026-09-06_synthesis.md`） |
| **架构 ADR** | [`adr/ADR-0035-agent-host-identity.md`](./adr/ADR-0035-agent-host-identity.md) | Agent 主机身份与凭据体系（决策四段化：§3 当前状态=接受共享 AGENT_SECRET+威胁模型与冒充面收窄 / §4 目标形态=A 每主机凭据 / §5 迁移路径=C 注册质询+实施骨架 / §6 升级触发条件+§6.1 检测来源（信号来源/检出方/命中后第一步）；四方案对比；ADR Accepted ≠ 实施已启动；两份竞争提案合并为单一权威；R02-R01/#906；**Accepted v1.2**） |
| **架构 ADR** | [`adr/ADR-0036-notification-delivery-semantics.md`](./adr/ADR-0036-notification-delivery-semantics.md) | 通知投递语义契约（How delivery behaves：`ACCEPTED`=渠道接受请求≠DELIVERED/三态失败/强制 deadline/SAQ 唯一重试 owner+投递级幂等成对/at-least-once+每通道去重键/投递事实落 DB/同步仅限连通性测试；协议码与 retry 参数不入正文；挂起送达回执与入站契约；**Accepted v1.0（2026-09-11 定稿）**；与 ADR-0011 分工 What vs How；R11 #1117/#1120/#1122） |
| **架构 ADR** | [`adr/ADR-0037-agent-host-privilege-boundary.md`](./adr/ADR-0037-agent-host-privilege-boundary.md) | Agent 主机提权边界（单入口 wrapper `/usr/local/sbin/stp-agent-priv` + 子命令白名单/路径属主校验 + 不动 Ansible 密码 become；**Accepted v0.9**（v0.2：§1.2 勘误（存量宽 sudoers 与 flash 修复分支仍在用）+ D5 flash 链运行时提权收敛（`ensure-udev-rule`/`usb-authorized` 窄子命令 + provisioning 归位）+ §5 退役判据收严；v0.3：迁移期结束——legacy fallback 与哨兵退役、热更新 fail-closed，#2180；v0.4：**转 Accepted**——R02 评审一稿已交付（#2206/PR #2209），S1/O1/O2 已落地、S2/S3/O4 待排期；R14-F04 #1250；实现与全 fleet 迁移已落地，#2133/#2134；v0.5：§2 D2 勘误——`selftest` 是自指判据（只证 wrapper 自洽），脚本头补 `capabilities` 能力前置判据，#2319；v0.6：D7 内核日志只读子命令 `read-kernel-log`（#2957：两个整数参数 + 固定 argv + 环境清空/30s 超时/8 MiB 上限，截断即非零退出；首扫改最近 1 小时窗）；v0.7：D8 USB 切电子命令 `usb-power` 随 ADR-0063 转 Accepted 生效（#3892），§4 不变量与测试清单同步；v0.8：D9 无目标参数 `xhci-rebind` 子命令、`boot_id` 持久化熔断、`ClaimPauseGate` 与 L3 `adb offline` 同构边界生效（#2972，Owner 2026-11-23 裁定，PR #4114/#4120 合入），§4 不变量与测试清单已转正；v0.9：D10 USB 反向供网受限通道 `usbnet-*`、禁用全拒与 `usbnet-status` 暴露撤销屏障、仅按 `device_serial` 代次水位与按出口 `iat` 屏障、可执行 sysfs 校验、隔离前置两阶段提交、`usbnet-detach` 三分支与 `usbnet-teardown` 零残留关闭（#4212 / ADR-0066 D6，Owner 2026-11-28 依据 PR #4213 独立复核裁决采纳，PR #4227 已落地并转正 §4 不变量与测试清单））） |
| **架构 ADR** | [`adr/ADR-0038-host-retirement-semantics.md`](./adr/ADR-0038-host-retirement-semantics.md) | 主机退役语义（`retired_at` 生命周期真源 + reason 必填/审计 fail-closed / DELETE 与 retire 分家（Cordon 前置）/ 退役即终态 / 心跳如实记录 + 新列去重 / 14 面收口 + 派发归位 fatal + 在飞 Run 显式收敛 / 身份契约（id 判定、ip 可变）/ retire ≠ credential revoke；**Accepted v0.2（2026-09-13 定稿：9 稿评审 synthesis `reviews/REVIEW_ADR0038_2026-09-13_519e346_synthesis.md` + D-1～D-6 裁决 + 模型归属 errata）**；#796/#937 触发）；**v0.3（2026-09-25 裁决生效，§7.7）：§7 D9 设备面意图（空置/人工清空）+ UsbBlind/AdbOfflineConcentration 规则侧豁免 + D9.8 意图陈旧告警，现网实例 #3065、实施单 #3159（未实施）** |
| **架构 ADR** | [`adr/ADR-0042-settings-convergence-and-bare-read-boundary.md`](./adr/ADR-0042-settings-convergence-and-bare-read-boundary.md) | 配置读取收敛——分域 pydantic-settings 与裸读取边界（325 处裸读 / 70 处 import-time 固化的收敛判据；env 名不变 + 惰性访问 + 清单门禁联动；**Accepted**（2026-09-14 P1 试点完成：依赖+D6+调度域 21 旋钮+agent 租约域 5 旋钮；v1.2（2026-09-18）回填 P2 已落地四片、P2 未收口，#2661；v1.3（2026-09-23）D3 加 ADR-0033 §5.4 legacy 例外键终态出口豁免（ADR-0051 D7 裁决、其 Phase 4 前置））；#737） |
| **架构 ADR** | [`adr/ADR-0046-control-plane-checkout-roles.md`](./adr/ADR-0046-control-plane-checkout-roles.md) | 控制面检出的角色分离——开发工作区 vs 部署源：脚本 catalog / 主机 Agent 热更新 / 派发期补推三条路径读同一棵检出树，而该树同时是多会话开发工作区；`check-deploy-source.sh` 是「操作者自觉」级守卫（systemd 用 `ExecStartPre=-` 失败也继续）。**Superseded**（2026-09-22 由 ADR-0051 D6 接管：D1 是 / D2 退役显式 / D3 同根 / D4 部署动作推进 / D5 选 B / D6 审计落 digest；正文保留为判据与事故记录；#1987 / #2386） |
| **架构 ADR** | [`adr/ADR-0047-db-pool-and-connection-capacity.md`](./adr/ADR-0047-db-pool-and-connection-capacity.md) | 控制面 DB 连接池与 PostgreSQL `max_connections` 的容量取向（#703 第 ② 面 / #2959）：原默认两份池（sync+async 各 30+60）峰值 180 vs 可用 97。**Accepted v1.3**（v1.3 于 2026-09-25 裁决 D3/D4；v1.1 于 2026-09-23 owner 裁决 D1/D2/D5/D6；v1.2 于 2026-09-25 §4 校准回填——模拟 #3243 + 生产真机 run 556 两层证据维持 `20/20`、`reserve=8`、`2s`，门禁已实装、告警已生效）：D1 总量不变量（含 `n_instances` 与预留项）成为**启动期硬门禁**、预算不成立即拒启；D2 `pool_timeout=2s` 且槽耗尽/池超时统一对外 **503 + `Retry-After`**；D5 告警落事件侧立即触发；首轮值 sync/async 各 20+20=40、reserve=8（**已校准确认维持**）。D3 双池不合并 / D4 不引入 pgbouncer（v1.3 裁决，均带复评触发器）） |
| **架构 ADR** | [`adr/ADR-0051-release-unit-and-content-addressing.md`](./adr/ADR-0051-release-unit-and-content-addressing.md) | 发布单元与内容寻址——不可变性从源码目录移到包。**Accepted v1.9，落地未完结**：Phase 0/2a/2b/3 已落地；现站 48/48 包模式、在位缺口 0；D6 闭合（生产 env 真身落站点 `stp-releases/env.backend`，运行时不触开发检出）；Phase 1/4/5 余部与过渡退出仍待收口。详见正文状态与 [2026-09-25 生产验收](./notes/process/2026-09-25-adr0051-production-acceptance.md)。 |
| **架构 ADR** | [`adr/ADR-0052-terminal-fact-parent-aggregation-decoupling.md`](./adr/ADR-0052-terminal-fact-parent-aggregation-decoupling.md) | 终态事实与父 Run 聚合解耦——Job 事务不写父级热行（#2959 / #3244）：R523 的放大回路已由 P0（[ADR-0047](./adr/ADR-0047-db-pool-and-connection-capacity.md)：预算门禁 / 503 / 舱壁）止血，**剩余热点**是每个终态都锁并改写同一条 `plan_run`（#3243 校准：被接纳的 `/complete` p99≈1.1s、p50≈0.55s≈舱壁等待）。**Accepted v1.1**（2026-09-24 起草，2026-09-25 裁决：D1–D5 接受并开始实现；v1.1 D6 不采纳（带复议触发器）、§7 开放问题定值）：D1 终态事务移出父级聚合行（含删逐 Job `acknowledged_job_ids` 写）；D2 durable pending 标记 + 提交后唤醒（Redis 仅传输）；D3 按 `plan_run_id` 合并聚合、单 Run 单聚合者、读事实重算、at-least-once；D4 副作用在父终态提交后且幂等；D6 post_completion 独立队列（v1.1 不采纳）。**替代 ADR-0026 §6 两处**（终态事务内自增计数 / 每 Job 持父行锁），保留单一 terminalization 入口与对账 sweep；原 6 条真机门槛改为**实施验收门槛**（② 基线取真机 2.467s）。部署衔接：[`2026-09-24-capacity-p0-rollout-runbook`](./operations/2026-09-24-capacity-p0-rollout-runbook.md) |
| **执行契约** | [`development/ai/execution-contract.md`](./development/ai/execution-contract.md)（+[规范附录](./development/ai/execution-contract-annex.md)） | AI Execution Contract 唯一权威源（Registry 协议/三维状态与 transition table/scope 谓词与 overlap 判据/test_impact/字段封闭性/实现与契约先后纪律；**Living v1.16**：§3.6 M2 云端实施与对称 PR 前检 / **v1.15**：§4 收窄——P2 心跳承诺退役，`last_seen` 只表示最近写动作、STALE 仅提示久未写（v1.15，#3516）/ §3.6 执行模型收窄——退役 Mode A/B/C、协调域划界与协调域外写入纪律（ADR-0058 D10）（v1.14）/ §3.4 增「空 issue 集必须显性」（declare 输出独立 [WARN]，撤掉被忽略的行尾 hint；#2729）（v1.13）/ 契约分层——细则迁附录、正文预算收紧（v1.12）/ §2.1 命令清单以 `--help` 为准 + §3.3 `update --all`（v1.11）/ integration 缓存失效 `landed` + 僵尸候选两类对齐 + derived 归属前提（v1.10）/ 僵尸候选 `closed-unmerged`（v1.9）/ 决策实体唯一性 + 决策类必须 `--issue`（v1.8）/ 并发上限反转（v1.7）；附录承载写入协议细则、drift 豁免清单、已满足的启动判据与过渡条款、v1.1–v1.8 明细，与正文同版本演进、冲突以正文为准；ADR-0034 P0a 交付） |
| **写作约定** | [`development/writing-conventions.md`](./development/writing-conventions.md) | 契约类文档与 SOP 的写作约定（术语推荐名与限定语 / 规则句强度词 / SOP 步骤写法；只约束新写与改动的句子；ADR-0059 落地，无 CI 门禁） |
| **设计** | [`design/2026-09-external-tools-integration-and-package-architecture.md`](./design/2026-09-external-tools-integration-and-package-architecture.md) | 外部工具统一接入架构与包管理实施计划（ADR-0033 配套：协议定义与 §2.5 双轨衔接/§3.3 注册流与门禁分工/NFS 布局/Agent 缓存/去重+专项适配器/三阶段排期） |
| **设计** | [`design/2026-semantic-ownership.md`](./design/2026-semantic-ownership.md) | 跨域语义归属索引（Ownership Authority only；Accepted ADR 覆盖框架；B/C 核心能力深嵌 + A/D 编排外置；X1/X2/X3 + S15 表内判据；日志 X2 地图路由 → `2026-device-log-chain-contract`；**Living**，#2546 Closed） |
| **设计** | [`design/2026-device-log-chain-contract.md`](./design/2026-device-log-chain-contract.md) | 设备日志链路 Living Contract（全链地图 + 逻辑坐标 + Central namespace 映射；**非 ADR**；路由入口而非第五 owner；细节展开见 `2026-log-chain-global-semantics.md`；**Draft**，#2546） |
| **设计** | [`design/2026-log-chain-global-semantics.md`](./design/2026-log-chain-global-semantics.md) | 终端设备日志链全局语义汇总（阶段 / 易混概念 / X2 四层挂接 / Phase 2 A/B/C 语义前提；填 X2「缺可引用汇总」；**不新增决策**） |
| **前端契约** | [`design/2026-11-23-frontend-ui-governance-contract.md`](./design/2026-11-23-frontend-ui-governance-contract.md) | 前端 UI 治理前置契约（v1.0 Accepted，跟踪台账 [#4117](https://github.com/DUElost/stability-test-platform/issues/4117)：D1 下拉两档分层 / D2 标准 Sheet 抽屉与弹窗分工 / D4 URL 深链与页面级项目筛选 / D5 规模两阶段 / D6 AI 协同入口 / 视觉密度与状态层级 / 9 页防返工冻结边界 / 静态守卫与 B 轨验收门槛；废止 `tokens.ts` 旧 B4 全原生下拉注释） |
| **规模契约** | [`design/2026-11-24-list-pagination-and-facets-contract.md`](./design/2026-11-24-list-pagination-and-facets-contract.md) | 列表服务端分页、只读投影与 Facet 聚合契约（Accepted v1.0，承接 [#4117](https://github.com/DUElost/stability-test-platform/issues/4117) D5 Phase 2、[#496](https://github.com/DUElost/stability-test-platform/issues/496)、[#3325](https://github.com/DUElost/stability-test-platform/issues/3325)、[#83](https://github.com/DUElost/stability-test-platform/issues/83)：后台对账接管与四 GET 纯只读 / `GET /devices` 有界分页、三级作用域 Facets 与跨页 `filter_query` 预览 / `GET /hosts` 双形态冻结与独立 Facets / `GET /plan-runs/{id}/devices/minimap` 轻投影与单 Job 详情双轨分离） |
| **Sprint 快照** | [`archive/sprints/`](./archive/sprints/) | 已归档一次性任务单 |
| **跟踪** | GitHub Issues | 进行中、审查结论 |

---

## 权威 vs 归档

- **权威**：本树 `design/` · `development/` · `operations/` · `adr/` · `prd/` · `acceptance/`，及根 `AGENTS.md`（`CLAUDE.md` 为其 symlink〔#3003〕）  
- **概念/关系 owner 索引**：[`design/2026-semantic-ownership.md`](./design/2026-semantic-ownership.md)（目录粒度仍由本页承担；**不**因该索引获得「以索引为准」的内容裁决权）
- **设备日志全链地图**：[`design/2026-device-log-chain-contract.md`](./design/2026-device-log-chain-contract.md)（Living Contract；内容权威仍属 ADR-0018/0025/0028/0032 + scan-upload-merge；阶段展开见 `2026-log-chain-global-semantics.md`）
- **全面审查指引**：`reviews/PROJECT_REVIEW_PLAN.md`（分区导航与覆盖清单；不是审查结果）
- **Living 审查**：`reviews/` 其余文档（缺陷/DoD/落地顺序与轮次报告；不替代 `design/`）
- **归档**：`archive/`（不新增规范）  
- **过时处理**：见 [`DOC-RETIREMENT.md`](./DOC-RETIREMENT.md)
