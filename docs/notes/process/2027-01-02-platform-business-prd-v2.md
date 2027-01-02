# 平台级业务 PRD 升级至 v2.0（专项痛点、结果标尺与 V2 15.201 MVP 过线清单）

Status: implemented
Class: process

## Decision

升级现行平台级 PRD `docs/prd/00-platform-overview.md` 至 Living v2.0，并在 `docs/development/ai/batch-planning.md`（v1.10）的 Track B Gate-0 增加 1 行轻量引用，把「稳定性测试业务」与「平台研发/批次立项」重新挂钩，不新建独立业务文档，不新增 CI 阻断：

1. **明确 Owner 裁定的三大头号痛点**：① 长跑与日志/JIRA 交付闭环；② 全链路自动化开跑与设备周转；③ 版本维度覆盖与补测决策；
2. **补齐业务主作业链与 8 类规范专项映射（ADR-0072）**：更新已陈旧的 V1 角色/能力/旅程段落，列出 `flash` / `monkey` / `mtbf` / `power-cycle` / `aging-ddr` / `sleep` / `gpu` / `ops` 的业务目标、高频痛点、有效证据与「好用」出口，并对照呈现 V1 现网与 V2 目标架构；
3. **将业务结果标尺升格进 Living PRD**：把原沉淀于 L3 历史快照 `docs/reviews/STP_BUSINESS_ASSESSMENT_2026-12-12.md` §6 的 4 项结果标尺（有效覆盖率、设备归还与周转效率、日志与交付完整率、人工介入率）与「一页需求/批次业务对照句」升格为常驻参照；
4. **划定 V2 在 `15.201` 预演场的业务 MVP 过线清单**：覆盖「刷机 + 1 个长跑日志专项（Monkey/MTBF）+ 1 个段级/重启专项（PowerCycle/Aging DDR）」在 `15.201` 连续 72h 混合稳跑零 P0 + 四类黑盒异常闭环 + 业务标尺对照 + 金丝雀回滚预案，达标即具备启动首批 3–5 台生产金丝雀灰度的决策条件，避免无限扩面推迟切流；
5. **保留既有 V1 基线标准 `PS-1`–`PS-5`** 并增补 V2 阶段标准 `PS-6`–`PS-8`，在 `batch-planning.md` Track B Gate-0 加入指向 PRD §1.1/§4 的 1 行轻引用（按 ADR-0059 写作约定标为「建议」，不新增 CI 阻断）。

## Alternatives

1. **单独新建一份《稳定性测试业务说明》**：会与既有 `docs/prd/00-platform-overview.md` §1.1 重叠分叉，造成两份 Living 业务入口并存且各自漂移；直接升级现有唯一平台级 PRD 入口维护成本最低；
2. **要求全部 8 大专项 + 4C 全部跑通才允许 V2 切流**：容易让 V2 演进滑向大爆炸重写、无限拉长三代架构并行周期；以三类代表主链 72h 混合稳跑作为 `15.201` MVP 过线门槛，兼顾生产零调试风险与绞杀者模式渐进收口；
3. **把业务标尺做成强制 PR 门禁**：日常 bugfix/底座重构强行填业务模板会增加仪式税；保持为 Living 参照 + Track B Gate-0 轻量建议即可。

## Verification

- 本地运行 `.venv/bin/python tools/dev/check_governance_surface.py --check --base origin/main`（含 S2 全树相对链接与 S10 Note 校验）、`doc_search.py --self-test`、`doc_search.py --audit`、`check-internal-ip-leak.py`、`check_invariant_diff.py --base origin/main`、`check_transitions.py`、`ruff`、`compileall`；
- 按 ADR-0059 自查 `batch-planning.md` 新增规则句（执行者「规划者」、强度词「建议」、推荐术语）；
- 待远端 required CI 全绿验收。

## Revisit

- 当 `15.201` 完成首轮 72h MVP 预演并采集到 V1 vs V2 四项业务标尺实测对照后，更新 PRD §5/§7 进展与生产金丝雀切流决策；
- 若核心稳定性专项结构或优先级发生变化（例如 4C 升为主痛点或新增规范专项），同批修订本 PRD。
