# 稳定性测试业务重构的开发参照

Status: implemented
Class: process

## Decision

在[平台级 PRD §1.1](../../prd/00-platform-overview.md)记录 Owner 确认的产品目标、V2 的范围和 8.31 预演边界，
从[文档地图](../../DOC-MAP.md)直接进入。把实测、工程判断与候选指标放入[日期评估](../../reviews/STP_BUSINESS_ASSESSMENT_2026-12-12.md)。
这次只更新文档，沿用现行 ADR 和批次，不改变验收门槛或部署状态。

2026-12-21 增补：把 Owner 当日 V2 业务定位与交互边界声明吸收进 PRD §1.1——V1/V2 定位差异与三条衡量标尺
（心智负担、执行效率、稳定性与结果可信度）、执行触发写面不建重型编排前端（「无前端 Agent」触发，构想见 #4541）、
平台前端聚焦运行过程反馈 / 主机设备控制平面实时情况 / 结果收取三大实时掌控能力、现网外置测试脚本经 V2 4C
自定义脚本循环轨道收口托管（扩展验收项见 #4523）。上述边界对 `ADR-0078` D3 的正式修订与代码实施另行批次决策，
本次仅更新文档。

## Alternatives

把目标只放在 V2 总纲里，会遗漏可以独立改善的选机、补测和交付体验。
把代码偏差和 GitHub 统计都写进长期 PRD，会让历史读数混入当前产品要求。

## Verification

对照 [ADR-0068](../../adr/ADR-0068-specialty-segment-evidence.md)、[ADR-0079](../../adr/ADR-0079-frontend-specialty-view-slots.md)
和[独立预演指南](../../../deploy/staging-v2/README.md)核对示例与环境边界。
在 `85edc42d4` 的隔离 PostgreSQL 16 容器复测段级证据，独立断言 4 项失败、2 项通过，适用范围见评估 §3。
文档验证覆盖 `tests/test_doc_search.py`、现行与历史分层检索、相对链接和 `check:quick`。

## Revisit

若 Owner 调整目标或预演进入下一阶段，更新 PRD 并引用新的决策依据。
`ADR-0078` D3 修订随批次定稿后，核对 PRD §1.1 的交互边界表述与 ADR 一致。
当计数、报告归属或归还路径变化时，对照原样例重新取证，把新结果留在对应批次。
